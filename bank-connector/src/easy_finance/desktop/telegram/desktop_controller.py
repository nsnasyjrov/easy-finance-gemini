"""Desktop composition for the Telegram worker, owner pairing and secure storage."""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from aiogram import Dispatcher
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from easy_finance.account_targets import PRIORITY_ACCOUNTS
from easy_finance.desktop.credentials import CredentialPurpose, CredentialStore
from easy_finance.desktop.settings import DesktopSettings
from easy_finance.desktop.sync_coordinator import LocalSyncCoordinator
from easy_finance.desktop.sync_scheduler import SyncMode
from easy_finance.desktop.telegram.activity import (
    TelegramEventReason,
    TelegramEventStatus,
    TelegramEventType,
    emit_telegram_event,
)
from easy_finance.desktop.telegram.aiogram_adapter import run_aiogram_worker, send_bank_auth_message
from easy_finance.desktop.telegram.delivery import deliver_notification
from easy_finance.desktop.telegram.desktop_adapter import TelegramActivityJournalRecorder
from easy_finance.desktop.telegram.errors import ApiError, ApiErrorKind
from easy_finance.desktop.telegram.finance import OperationNotice, TelegramFinanceReader
from easy_finance.desktop.telegram.handlers import (
    OperationalStatusProvider,
    TelegramCommandService,
    build_router,
)
from easy_finance.desktop.telegram.instance import WindowsTokenMutex
from easy_finance.desktop.telegram.notification_store import NotificationStore, SyncDelivery
from easy_finance.desktop.telegram.notifications import (
    NOTIFICATION_MESSAGES,
    NotificationKind,
    in_quiet_hours,
    operation_notification,
)
from easy_finance.desktop.telegram.pairing import PairingManager
from easy_finance.desktop.telegram.priority_accounts import (
    PriorityBalanceNotice,
    priority_balance_notice,
    resolve_priority_account_ids,
)
from easy_finance.desktop.telegram.runtime import (
    Runner,
    TelegramState,
    TelegramWorker,
    TokenLock,
)
from easy_finance.storage.repository import SQLiteRepository


class TelegramDesktopController:
    """The Desktop-owned control plane; it never exposes Tk to Telegram workers."""

    def __init__(
        self,
        *,
        settings: DesktopSettings,
        credentials: CredentialStore,
        coordinator: LocalSyncCoordinator,
        status_provider: OperationalStatusProvider,
        database: Path | None = None,
        runner: Runner | None = None,
        token_lock: TokenLock | None = None,
        sync_preferences: Callable[[], tuple[SyncMode, int, bool]] | None = None,
        set_sync_preferences: Callable[[SyncMode, int], None] | None = None,
        set_sync_paused: Callable[[bool], None] | None = None,
        request_sync: Callable[[], bool] | None = None,
    ) -> None:
        self.settings = settings
        self.credentials = credentials
        self.coordinator = coordinator
        self.status_provider = status_provider
        self._database = database
        self._delivery_store = NotificationStore(coordinator.activity_path)
        self._delivery_lock = threading.Lock()
        self._delivery_thread: threading.Thread | None = None
        self._delivery_recovered = False
        self._last_scan = float("-inf")
        self.delivery_status: tuple[float | None, str | None] = (None, None)
        self.activity_recorder = TelegramActivityJournalRecorder(coordinator)
        self._notification_stop = threading.Event()
        self._notification_cancel = threading.Event()
        self._notification_lock = threading.Lock()
        self._notification_thread: threading.Thread | None = None
        self._notification_kind: NotificationKind | None = None
        self._last_sync_suppression: tuple[int, TelegramEventReason] | None = None
        self._identity_lock = threading.Lock()
        self._observed_bot_id: int | None = None
        self._last_priority_diagnostic: tuple[str | None, tuple[str, ...]] | None = None
        binding = settings.telegram_owner_binding()
        self.pairing = PairingManager(
            owner_id=binding[0] if binding else None,
            owner_bot_id=binding[1] if binding else None,
            persist_owner=settings.set_telegram_owner_binding,
        )
        self.dispatcher = Dispatcher()
        self.dispatcher.include_router(
            build_router(
                TelegramCommandService(
                    pairing=self.pairing,
                    status_provider=status_provider,
                    activity_recorder=self.activity_recorder,
                    preferences=self._preferences_text,
                    notification_states=lambda: tuple(
                        (kind, settings.telegram_notification_enabled(kind))
                        for kind in NotificationKind
                    ),
                    set_notification=settings.set_telegram_notification_enabled,
                    sync_preferences=sync_preferences,
                    set_sync_preferences=set_sync_preferences,
                    set_sync_paused=set_sync_paused,
                    request_sync=request_sync,
                    priority_account_ids=self._priority_callback_account_ids,
                    finance=TelegramFinanceReader(
                        database, timezone=lambda: settings.telegram_preferences()[3]
                    )
                    if database is not None
                    else None,
                )
            )
        )

        def default_runner(
            token: str,
            stop: threading.Event,
            publish: Callable[[TelegramState, datetime | None, str | None], None],
        ) -> None:
            run_aiogram_worker(
                token,
                stop,
                self.dispatcher,
                publish,
                on_bot_identity=self._observe_bot_identity,
            )

        self.worker = TelegramWorker(
            token_provider=lambda: credentials.get_for(CredentialPurpose.TELEGRAM_BOT_TOKEN),
            runner=runner or default_runner,
            token_lock=token_lock or WindowsTokenMutex(),
            enabled=settings.telegram_enabled(),
            owner_bound=binding is not None,
            activity_recorder=self.activity_recorder,
        )

    def _preferences_text(self) -> str:
        threshold, start, end, zone = self.settings.telegram_preferences()
        return (
            f"Бот · {'включён' if self.settings.telegram_enabled() else 'выключен'}\n"
            f"Порог · {threshold} в валюте операции\n"
            f"Тихие часы · {start + '–' + end if start else 'выключены'}\n"
            f"Часовой пояс · {zone}"
        )

    def scan_financial_notifications(self, *, test: bool = False) -> bool:
        """Schedule local scanning and bounded delivery outside the UI thread."""
        with self._delivery_lock:
            if self._notification_stop.is_set() or (
                self._delivery_thread is not None and self._delivery_thread.is_alive()
            ):
                return False
            now = time.monotonic()
            if not test and now - self._last_scan < 30:
                return False
            if test and not self.can_notify_bank_auth():
                return False
            self._last_scan = now
            self._delivery_thread = threading.Thread(
                target=lambda: self._deliver_financial_notifications(test=test),
                name="EasyFinanceTelegramDelivery",
                daemon=True,
            )
            self._delivery_thread.start()
            return True

    def _deliver_financial_notifications(self, *, test: bool) -> None:
        try:
            store = self._delivery_store
            self._ensure_delivery_recovered()
            binding = self.settings.telegram_owner_binding()
            threshold, start, end, zone = self.settings.telegram_preferences()
            if not self.settings.telegram_enabled():
                binding = None
            if test:
                if binding is not None and self.can_notify_bank_auth():
                    self._send_test_notification(binding)
                return
            if self._database is None:
                return
            operations = (
                TelegramFinanceReader(self._database, timezone=zone).operations() if binding else ()
            )

            def enabled(operation: OperationNotice) -> bool:
                kind = operation_notification(operation.kind)
                return bool(
                    operation.notifiable
                    and kind
                    and self.settings.telegram_notification_enabled(kind)
                    and operation.amount >= Decimal(threshold)
                )

            candidates = store.observe(binding, operations, now=time.time(), enabled=enabled)
            balance_event: str | None = None
            if binding is not None:
                try:
                    state = self.coordinator.status(last_sync_at=None)
                    sync_id, notice, _ = self._priority_balance_state(state)
                    if sync_id is not None:
                        balance_event, _ = store.observe_balance(
                            binding, sync_id=sync_id, fingerprint=notice.fingerprint,
                            enabled=self.settings.telegram_notification_enabled(NotificationKind.BALANCE),
                            now=time.time(),
                        )
                except Exception:
                    # Balance reporting must never interrupt operation delivery.
                    pass
            self.delivery_status = store.status()
            if binding is None or not self.can_notify_bank_auth():
                return
            if in_quiet_hours(datetime.now(UTC), start, end, zone):
                return
            token = self.credentials.get_for(CredentialPurpose.TELEGRAM_BOT_TOKEN)
            if not token:
                return
            for delivery in store.pending_sync(binding, now=time.time()):
                if self._deliver_sync_event(binding, delivery, token) == "pending":
                    return
            if balance_event:
                run_id = store.balance_run_id(binding, balance_event)
                if run_id and not store.has_sync_delivery(binding, run_id):
                    bindings = self._priority_callback_account_ids()
                    notice = self._notice_for_run(run_id, bindings, {})
                    def balance_cancelled() -> bool:
                        return (
                            self._notification_stop.is_set()
                            or self.settings.telegram_owner_binding() != binding
                            or not self.can_notify_bank_auth()
                            or not self.settings.telegram_notification_enabled(
                                NotificationKind.BALANCE
                            )
                            or self._priority_callback_account_ids() != bindings
                        )
                    if not balance_cancelled() and store.claim(binding, balance_event):
                        if self._send_ledger_message(
                            binding, balance_event, token, notice.text, balance_cancelled,
                            reply_markup=self._priority_keyboard(),
                        ) == "pending":
                            return
            for event, operation in candidates.items():

                def cancelled(operation: OperationNotice = operation) -> bool:
                    return (
                        self._notification_stop.is_set()
                        or self.settings.telegram_owner_binding() != binding
                        or not self.can_notify_bank_auth()
                        or not enabled(operation)
                    )

                if cancelled() or not store.claim(binding, event):
                    continue
                if self._send_ledger_message(
                    binding, event, token,
                    operation.notification_text(now=datetime.now(UTC), timezone=zone), cancelled
                ) == "pending":
                    break
        except Exception:
            # Local storage or Telegram failures must never affect sync or Tk.
            self.delivery_status = (None, "failed")

    def _ensure_delivery_recovered(self) -> None:
        with self._delivery_lock:
            if not self._delivery_recovered:
                self._delivery_store.recover_interrupted()
                self._delivery_recovered = True

    def _priority_callback_account_ids(self) -> dict[str, str]:
        """Revalidate saved IDs against current local identities before disclosing operations."""
        if self._database is None:
            return {}
        configured = self.settings.telegram_priority_account_ids()
        try:
            accounts = SQLiteRepository(self._database, read_only=True).list_accounts()
        except (OSError, sqlite3.Error):
            return {}
        resolution = resolve_priority_account_ids(accounts, configured)
        return {
            key: account_id
            for key, account_id in resolution.account_ids.items()
            if configured.get(key) == account_id
        }

    def _priority_bindings(self) -> tuple[dict[str, str], dict[str, str]]:
        if self._database is None:
            return {}, {}
        accounts = SQLiteRepository(self._database, read_only=True).list_accounts()
        configured = self.settings.telegram_priority_account_ids()
        resolution = resolve_priority_account_ids(accounts, configured)
        for key, account_id in resolution.account_ids.items():
            if key not in configured:
                self.settings.bind_telegram_priority_account(key, account_id)
        # Another process may have bound an account while we were resolving it.
        resolution = resolve_priority_account_ids(
            accounts, self.settings.telegram_priority_account_ids()
        )
        return resolution.account_ids, resolution.reasons

    def rebind_priority_account(self, key: str) -> bool:
        """Explicit local user action. Ambiguous or absent accounts cannot be bound."""
        if self._database is None or key not in {target.key for target in PRIORITY_ACCOUNTS}:
            return False
        accounts = SQLiteRepository(self._database, read_only=True).list_accounts()
        resolution = resolve_priority_account_ids(accounts, {})
        if key not in resolution.account_ids:
            return False
        self.settings.bind_telegram_priority_account(key, resolution.account_ids[key], replace=True)
        return True

    def _notice_for_run(
        self, sync_id: str | None, bindings: dict[str, str], reasons: dict[str, str],
    ) -> PriorityBalanceNotice:
        rows: list[dict[str, object]] = []
        incomplete = False
        if sync_id and self._database is not None:
            snapshot = SQLiteRepository(
                self._database, read_only=True
            ).balance_rows_for_sync(sync_id)
            if snapshot is not None:
                all_rows, incomplete = snapshot
                wanted = set(bindings.values())
                rows = [row for row in all_rows if row.get("account_id") in wanted]
        return priority_balance_notice(
            rows, bindings, reasons, other_accounts_incomplete=incomplete
        )

    def _verified_sync_notice(
        self, delivery: SyncDelivery, run_id: str | None
    ) -> tuple[PriorityBalanceNotice | None, str]:
        """Render the captured balance block, or explain why it cannot be confirmed."""
        if not PRIORITY_ACCOUNTS:
            return None, "binding_unconfirmed"
        try:
            current = self._priority_callback_account_ids()
            if any(current.get(key) != value for key, value in delivery.bindings.items()):
                return None, "binding_unconfirmed"
            notice = self._notice_for_run(run_id, delivery.bindings, delivery.reasons)
        except (OSError, sqlite3.Error, ValueError):
            return None, "snapshot_unavailable"
        if hashlib.sha256(notice.text.encode()).hexdigest() != delivery.digest:
            return None, "snapshot_mismatch"
        return notice, "ok"

    def _legacy_sync_notice(
        self, binding: tuple[int, int], delivery: SyncDelivery
    ) -> PriorityBalanceNotice | None:
        """Prove that a legacy ``run_id`` names the stored snapshot the notice captured."""
        try:
            if (
                self._database is None
                or SQLiteRepository(
                    self._database, read_only=True
                ).balance_rows_for_sync(delivery.run_id) is None
                or self._delivery_store.balance_attempted(binding, delivery.run_id)
            ):
                return None
        except (OSError, sqlite3.Error):
            return None
        return self._verified_sync_notice(delivery, delivery.run_id)[0]

    def _priority_balance_state(
        self, state: dict[str, object]
    ) -> tuple[str | None, PriorityBalanceNotice, NotificationKind | None]:
        if not PRIORITY_ACCOUNTS:
            return None, PriorityBalanceNotice("", None, ()), None
        bindings, reasons = self._priority_bindings()
        outcome = state.get("last_sync_outcome")
        sync_kind = (
            NotificationKind.SYNC_SUCCESS if outcome == "success"
            else NotificationKind.SYNC_FAILED if outcome in {"partial", "failed", "auth_required"}
            else None
        )
        value = state.get("last_balance_sync_id")
        sync_id = (
            value if isinstance(value, str) and outcome in {"success", "partial"}
            and not state.get("in_progress") else None
        )
        notice = self._notice_for_run(sync_id, bindings, reasons)
        if notice.reasons:
            marker = (sync_id, notice.reasons)
            if marker != self._last_priority_diagnostic:
                self._last_priority_diagnostic = marker
                for reason in notice.reasons:
                    self.coordinator.activity_record(
                        "telegram_balance_data_incomplete", "telegram", "partial",
                        run_id=sync_id, reason=reason,
                    )
        return sync_id, notice, sync_kind

    @staticmethod
    def _priority_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=f"Операции: {target.name}",
                        callback_data=f"v1:p:{target.key}",
                    )
                    for target in PRIORITY_ACCOUNTS
                ]
            ]
        )

    def _deliver_sync_event(
        self, binding: tuple[int, int], delivery: SyncDelivery, token: str,
        cancel: threading.Event | None = None,
    ) -> str:
        store = self._delivery_store
        kind = NotificationKind(delivery.kind)
        def cancelled() -> bool:
            return (
                (cancel is not None and cancel.is_set())
                or self._notification_stop.is_set()
                or self.settings.telegram_owner_binding() != binding
                or not self.can_notify_bank_auth()
                or not self.settings.telegram_notification_enabled(kind)
            )
        if self._notification_stop.is_set() or not self.can_notify_bank_auth():
            return "pending"
        if self.settings.telegram_owner_binding() != binding:
            return "cancelled"
        if cancelled():
            if store.claim(binding, delivery.event):
                store.finish(binding, delivery.event, state="cancelled", reason="disabled",
                             now=time.time())
            return "cancelled"
        if not store.claim(binding, delivery.event):
            return "cancelled"
        text = delivery.text
        keyboard = None
        balance_run_id = delivery.balance_run_id
        if delivery.with_balance and self.settings.telegram_notification_enabled(
            NotificationKind.BALANCE
        ):
            if delivery.legacy_balance:
                notice = self._legacy_sync_notice(binding, delivery)
                if notice is None:
                    store.drop_legacy_balance(binding, delivery.event)
                else:
                    balance_run_id = delivery.run_id
            else:
                notice, reason = self._verified_sync_notice(delivery, balance_run_id)
                if notice is None:
                    store.finish(binding, delivery.event, state="cancelled", reason=reason,
                                 now=time.time())
                    self.delivery_status = store.status()
                    return "cancelled"
            if notice is not None:
                text += "\n\n" + notice.text
                keyboard = self._priority_keyboard()
        result = self._send_ledger_message(
            binding, delivery.event, token, text, cancelled, reply_markup=keyboard,
        )
        store.settle_balance_for_sync(binding, balance_run_id, result)
        return result

    def _send_ledger_message(
        self, binding: tuple[int, int], event: str, token: str, text: str,
        cancelled: Callable[[], bool],
        *, reply_markup: InlineKeyboardMarkup | None = None,
    ) -> str:
        """Finish a claimed delivery without retrying an ambiguous send."""
        store = self._delivery_store
        state, reason, delay = "unknown", "unknown", 0.0
        try:
            sent = asyncio.run(
                asyncio.wait_for(
                    send_bank_auth_message(
                        token,
                        binding[0],
                        binding[1],
                        text,
                        cancelled=cancelled,
                        **({"reply_markup": reply_markup} if reply_markup is not None else {}),
                    ),
                    timeout=15,
                )
            )
            if sent:
                state, reason = "sent", "ok"
        except ApiError as error:
            if (
                error.kind is ApiErrorKind.RATE_LIMITED
                and isinstance(error.retry_after, int)
                and not isinstance(error.retry_after, bool)
                and 0 <= error.retry_after <= 3600
            ):
                state, reason, delay = "pending", "rate_limited", float(error.retry_after)
            elif error.kind in {ApiErrorKind.NETWORK, ApiErrorKind.SERVER}:
                # The adapter raises these only before send_message (get_me).
                state, reason, delay = (
                    "pending",
                    (
                        "network_error"
                        if error.kind is ApiErrorKind.NETWORK
                        else "server_error"
                    ),
                    30.0,
                )
        except Exception:
            pass  # The server may have accepted the send.
        store.finish(
            binding, event, state=state, reason=reason, now=time.time(), delay=delay
        )
        self.delivery_status = store.status()
        emit_telegram_event(
            self.activity_recorder,
            TelegramEventType.NOTIFICATION_SENT
            if state == "sent"
            else TelegramEventType.NOTIFICATION_FAILED,
            TelegramEventStatus.SUCCESS if state == "sent" else TelegramEventStatus.FAILED,
        )
        return state

    def _send_test_notification(self, binding: tuple[int, int]) -> None:
        token = self.credentials.get_for(CredentialPurpose.TELEGRAM_BOT_TOKEN)
        if not token:
            return
        try:
            sent = asyncio.run(
                asyncio.wait_for(
                    send_bank_auth_message(
                        token,
                        binding[0],
                        binding[1],
                        "Проверка уведомлений Easy Finance.",
                        cancelled=lambda: (
                            self._notification_stop.is_set()
                            or self.settings.telegram_owner_binding() != binding
                            or not self.can_notify_bank_auth()
                        ),
                    ),
                    timeout=15,
                )
            )
        except Exception:
            sent = False
        self.delivery_status = (time.time(), None) if sent else (None, "unknown")
        self._record_delivery_result(binding, sent=sent)
        emit_telegram_event(
            self.activity_recorder,
            TelegramEventType.NOTIFICATION_SENT if sent else TelegramEventType.NOTIFICATION_FAILED,
            TelegramEventStatus.SUCCESS if sent else TelegramEventStatus.FAILED,
        )

    def _record_delivery_result(self, binding: tuple[int, int], *, sent: bool) -> None:
        try:
            if self.settings.telegram_owner_binding() == binding:
                self._delivery_store.record_result(binding, sent=sent, now=time.time())
                self.delivery_status = self._delivery_store.status()
        except Exception:
            pass

    def can_notify_bank_auth(self) -> bool:
        return self._can_notify_with_binding(self.settings.telegram_owner_binding())

    def _can_notify_with_binding(self, binding: tuple[int, int] | None) -> bool:
        snapshot = self.worker.snapshot()
        with self._identity_lock:
            observed = self._observed_bot_id
        return bool(
            not self._notification_stop.is_set()
            and snapshot.is_healthy()
            and binding is not None
            and observed is not None
            and binding[1] == observed
            and self.pairing.owner_id == binding[0]
            and self.pairing.owner_bot_id == observed
        )

    def cancel_bank_auth_notification(self) -> None:
        with self._notification_lock:
            if self._notification_kind is NotificationKind.BANK_AUTH:
                self._notification_cancel.set()

    def cancel_notifications(self) -> None:
        with self._notification_lock:
            self._notification_cancel.set()

    def queue_bank_auth_notification(self, episode: str) -> bool:
        return self.queue_notification(NotificationKind.BANK_AUTH, bank_auth_episode=episode)

    def _sync_suppression_reason(self, kind: NotificationKind) -> TelegramEventReason | None:
        if (
            not self.settings.telegram_enabled()
            or not self.settings.telegram_notification_enabled(kind)
        ):
            return TelegramEventReason.DISABLED
        if self.settings.telegram_owner_binding() is None:
            return TelegramEventReason.OWNER_UNBOUND
        if not self.worker.snapshot().is_healthy():
            return TelegramEventReason.WORKER_UNAVAILABLE
        if not self.can_notify_bank_auth():
            return TelegramEventReason.ACCESS_UNAVAILABLE
        _, start, end, zone = self.settings.telegram_preferences()
        if in_quiet_hours(datetime.now(UTC), start, end, zone):
            return TelegramEventReason.QUIET_HOURS
        if self._notification_thread and self._notification_thread.is_alive():
            return TelegramEventReason.WORKER_UNAVAILABLE
        return None

    def _record_sync_suppression(self, reason: TelegramEventReason, key: int | None) -> None:
        marker = (key, reason) if key is not None else None
        if marker is not None and marker == self._last_sync_suppression:
            return
        self._last_sync_suppression = marker
        emit_telegram_event(
            self.activity_recorder, TelegramEventType.SYNC_NOTIFICATION,
            TelegramEventStatus.SUPPRESSED, reason=reason,
        )

    def queue_notification(
        self, kind: NotificationKind, *, text: str | None = None,
        notification_key: int | None = None, sync_run_id: str | None = None,
        balance_sync_id: str | None = None, bank_auth_episode: str | None = None,
        new_sync_state: bool = False, sync_outcome: str | None = None,
    ) -> bool:
        """Never perform network I/O on the UI or scheduler thread.

        ``sync_run_id`` is the local run that identifies this event. Balances are
        read only for ``balance_sync_id``, the stored persistence run; without it
        the notice is delivered without any balance block.
        """
        with self._notification_lock:
            if kind is NotificationKind.BANK_AUTH and (
                not bank_auth_episode
                or not self.coordinator.is_current_bank_auth_episode(bank_auth_episode)
            ):
                return False
            sync = kind in {NotificationKind.SYNC_SUCCESS, NotificationKind.SYNC_FAILED}
            if sync:
                reason = self._sync_suppression_reason(kind)
                if reason is not None:
                    self._record_sync_suppression(reason, notification_key)
                    return False
            _, start, end, zone = self.settings.telegram_preferences()
            if (
                not self.settings.telegram_notification_enabled(kind)
                or not self.can_notify_bank_auth()
                or in_quiet_hours(datetime.now(UTC), start, end, zone)
            ):
                if sync:
                    self._record_sync_suppression(
                        self._sync_suppression_reason(kind)
                        or TelegramEventReason.ACCESS_UNAVAILABLE,
                        notification_key,
                    )
                return False
            if self._notification_thread and self._notification_thread.is_alive():
                if sync:
                    self._record_sync_suppression(
                        TelegramEventReason.WORKER_UNAVAILABLE, notification_key,
                    )
                return False
            binding = self.settings.telegram_owner_binding()
            if binding is None:
                if sync:
                    self._record_sync_suppression(
                        TelegramEventReason.OWNER_UNBOUND, notification_key,
                    )
                return False

            event_to_deliver: str | None = None
            if sync and sync_run_id and self._database is not None:
                try:
                    self._ensure_delivery_recovered()
                    store = self._delivery_store
                    store.observe(binding, (), now=time.time(), enabled=lambda _: False)
                    with_balance = (
                        bool(PRIORITY_ACCOUNTS)
                        and balance_sync_id is not None
                        and self.settings.telegram_notification_enabled(
                            NotificationKind.BALANCE
                        )
                    )
                    bindings, reasons = self._priority_bindings() if with_balance else ({}, {})
                    notice = (
                        self._notice_for_run(balance_sync_id, bindings, reasons)
                        if with_balance else None
                    )
                    digest = hashlib.sha256(notice.text.encode()).hexdigest() if notice else None
                    event_to_deliver = store.enqueue_sync(
                        binding, run_id=sync_run_id, kind=kind.value,
                        text=text or NOTIFICATION_MESSAGES[kind], bindings=bindings,
                        reasons=reasons, digest=digest, with_balance=with_balance,
                        balance_run_id=balance_sync_id, new_state=new_sync_state,
                        sync_outcome=sync_outcome,
                    )
                    if event_to_deliver is None:
                        return True
                    # Advance the balance baseline only for the current completed run.
                    # Rendering and retries always use the explicitly captured run ID.
                    if notice is not None:
                        current = self.coordinator.status(last_sync_at=None)
                        if (current.get("last_balance_sync_id") == balance_sync_id
                                and not current.get("in_progress")):
                            store.observe_balance(binding, sync_id=balance_sync_id,
                                                  fingerprint=notice.fingerprint, enabled=True,
                                                  now=time.time())
                except (OSError, sqlite3.Error, ValueError):
                    return False

            cancel = threading.Event()
            self._notification_cancel = cancel
            self._notification_kind = kind
            ready = threading.Event()

            def deliver() -> None:
                ready.wait()
                sent = False
                try:
                    notification_text = text or NOTIFICATION_MESSAGES[kind]
                    self._ensure_delivery_recovered()
                    token = self.credentials.get_for(CredentialPurpose.TELEGRAM_BOT_TOKEN)
                    if event_to_deliver is not None:
                        if token:
                            pending = self._delivery_store.pending_sync(binding, now=time.time())
                            for delivery in pending:
                                if delivery.event == event_to_deliver:
                                    sent = self._deliver_sync_event(
                                        binding, delivery, token, cancel
                                    ) == "sent"
                                    break
                    elif token and self.can_notify_bank_auth():
                        def cancelled() -> bool:
                            current_binding = self.settings.telegram_owner_binding()
                            if (
                                cancel.is_set() or self._notification_stop.is_set()
                                or current_binding != binding
                                or not self.settings.telegram_notification_enabled(kind)
                                or not self._can_notify_with_binding(current_binding)
                            ):
                                return True
                            if kind is NotificationKind.BANK_AUTH:
                                # The UI poll may not have observed recovery yet. Check the
                                # exact episode again immediately before transport sends.
                                return not (
                                    bank_auth_episode
                                    and self.coordinator.is_current_bank_auth_episode(
                                        bank_auth_episode
                                    )
                                )
                            return False
                        async def send() -> bool:
                            return await send_bank_auth_message(
                                token, binding[0], binding[1], notification_text,
                                cancelled=cancelled,
                            )
                        sent = asyncio.run(asyncio.wait_for(
                            deliver_notification(send, cancelled=cancelled), timeout=25,
                        ))
                except Exception:
                    pass
                if event_to_deliver is None:
                    self._record_delivery_result(binding, sent=sent)
                if sync:
                    emit_telegram_event(
                        self.activity_recorder, TelegramEventType.SYNC_NOTIFICATION,
                        TelegramEventStatus.SENT if sent else TelegramEventStatus.FAILED,
                    )
                event_type = (
                    (
                        TelegramEventType.BANK_AUTH_SENT
                        if sent
                        else TelegramEventType.BANK_AUTH_FAILED
                    )
                    if kind is NotificationKind.BANK_AUTH
                    else (
                        TelegramEventType.NOTIFICATION_SENT
                        if sent
                        else TelegramEventType.NOTIFICATION_FAILED
                    )
                )
                emit_telegram_event(
                    self.activity_recorder,
                    event_type,
                    TelegramEventStatus.SUCCESS if sent else TelegramEventStatus.FAILED,
                    reason={
                        NotificationKind.SYNC_FAILED: TelegramEventReason.SYNC_FAILED_NOTIFICATION,
                        NotificationKind.SYNC_SUCCESS: (
                            TelegramEventReason.SYNC_SUCCESS_NOTIFICATION
                        ),
                    }.get(kind),
                )

            self._notification_thread = threading.Thread(
                target=deliver,
                name="EasyFinanceBankAuthNotification",
                daemon=True,
            )
            try:
                self._notification_thread.start()
            except RuntimeError:
                self._notification_thread = None
                if sync:
                    emit_telegram_event(
                        self.activity_recorder, TelegramEventType.SYNC_NOTIFICATION,
                        TelegramEventStatus.FAILED,
                    )
                return False
            try:
                if sync:
                    self._last_sync_suppression = None
                    emit_telegram_event(
                        self.activity_recorder, TelegramEventType.SYNC_NOTIFICATION,
                        TelegramEventStatus.QUEUED,
                    )
            finally:
                ready.set()
            return True

    def start_with_desktop(self) -> bool:
        if not self.settings.telegram_enabled():
            return False
        return self.worker.set_enabled(True)

    def set_enabled(self, enabled: bool) -> bool:
        self.settings.set_telegram_enabled(enabled)
        if not enabled:
            self.pairing.on_restart()
        result = self.worker.set_enabled(enabled)
        self.worker.set_owner_bound(self.pairing.owner_id is not None)
        return result

    def restart(self) -> bool:
        if not self.settings.telegram_enabled():
            return False
        return self.worker.restart()

    def shutdown(self, *, timeout: float = 5.0) -> bool:
        self._notification_stop.set()
        self.cancel_notifications()
        self.pairing.on_restart()
        deadline = time.monotonic() + timeout
        stopped = self.worker.stop(timeout=timeout)
        for thread in (self._notification_thread, self._delivery_thread):
            if thread is not None and thread.is_alive():
                thread.join(timeout=max(0.0, deadline - time.monotonic()))
                stopped = stopped and not thread.is_alive()
        return stopped

    def request_shutdown(self) -> None:
        """Signal graceful polling cancellation without joining the worker."""
        self._notification_stop.set()
        self.cancel_notifications()
        self.worker.request_stop()

    def replace_token(self, token: str, *, timeout: float = 5.0) -> bool:
        if not self.worker.stop(timeout=timeout):
            raise RuntimeError("telegram_shutdown_incomplete")
        self.pairing.on_token_rotation()
        try:
            self.credentials.set_for(CredentialPurpose.TELEGRAM_BOT_TOKEN, token)
        except Exception:
            if self.settings.telegram_enabled():
                self.worker.start()
            raise RuntimeError("telegram_credential_store_unavailable") from None
        self.worker.set_owner_bound(self.pairing.owner_id is not None)
        return self.worker.start() if self.settings.telegram_enabled() else True

    def delete_token(self, *, timeout: float = 5.0) -> bool:
        if not self.worker.stop(timeout=timeout):
            raise RuntimeError("telegram_shutdown_incomplete")
        self.pairing.on_token_rotation()
        try:
            self.credentials.delete_for(CredentialPurpose.TELEGRAM_BOT_TOKEN)
        except Exception:
            raise RuntimeError("telegram_credential_store_unavailable") from None
        return self.worker.start() if self.settings.telegram_enabled() else True

    def issue_pairing(self) -> str | None:
        return self.pairing.issue()

    def confirm_pairing(self) -> bool:
        user_id = self.pairing.pending_user_id
        if user_id is None:
            return False
        try:
            confirmed = self.pairing.confirm(user_id)
        except Exception:
            self.pairing.cancel()
            self.worker.set_owner_bound(False)
            raise RuntimeError("telegram_owner_store_unavailable") from None
        self.worker.set_owner_bound(self.pairing.owner_id is not None)
        if confirmed:
            emit_telegram_event(
                self.activity_recorder,
                TelegramEventType.PAIRING_ACCEPTED,
                TelegramEventStatus.SUCCESS,
            )
        return confirmed

    def cancel_pairing(self) -> None:
        self.pairing.cancel()

    def unbind_owner(self) -> bool:
        self.cancel_notifications()
        try:
            self.pairing.unbind()
        except Exception:
            raise RuntimeError("telegram_owner_store_unavailable") from None
        self.worker.set_owner_bound(False)
        emit_telegram_event(
            self.activity_recorder,
            TelegramEventType.PAIRING_REJECTED,
            TelegramEventStatus.REJECTED,
            reason=TelegramEventReason.OWNER_UNBOUND,
        )
        return True

    def reconcile_bot_identity(self) -> bool:
        with self._identity_lock:
            bot_id = self._observed_bot_id
        if bot_id is None:
            return self.pairing.retry_binding_persistence()
        self.pairing.owner_id_for_bot(bot_id)
        persisted = self.pairing.retry_binding_persistence()
        self.worker.set_owner_bound(self.pairing.owner_id is not None)
        return persisted

    def _observe_bot_identity(self, bot_id: int) -> None:
        if isinstance(bot_id, bool) or not isinstance(bot_id, int) or bot_id < 1:
            return
        with self._identity_lock:
            self._observed_bot_id = bot_id
