"""Desktop composition for the Telegram worker, owner pairing and secure storage."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from datetime import datetime

from aiogram import Dispatcher

from easy_finance.desktop.bank_auth_notifications import BANK_AUTH_MESSAGE
from easy_finance.desktop.credentials import CredentialPurpose, CredentialStore
from easy_finance.desktop.settings import DesktopSettings
from easy_finance.desktop.sync_coordinator import LocalSyncCoordinator
from easy_finance.desktop.telegram.activity import (
    TelegramEventReason,
    TelegramEventStatus,
    TelegramEventType,
    emit_telegram_event,
)
from easy_finance.desktop.telegram.aiogram_adapter import run_aiogram_worker, send_bank_auth_message
from easy_finance.desktop.telegram.desktop_adapter import TelegramActivityJournalRecorder
from easy_finance.desktop.telegram.handlers import (
    OperationalStatusProvider,
    TelegramCommandService,
    build_router,
)
from easy_finance.desktop.telegram.instance import WindowsTokenMutex
from easy_finance.desktop.telegram.pairing import PairingManager
from easy_finance.desktop.telegram.runtime import (
    Runner,
    TelegramState,
    TelegramWorker,
    TokenLock,
)


class TelegramDesktopController:
    """The Desktop-owned control plane; it never exposes Tk to Telegram workers."""

    def __init__(
        self,
        *,
        settings: DesktopSettings,
        credentials: CredentialStore,
        coordinator: LocalSyncCoordinator,
        status_provider: OperationalStatusProvider,
        runner: Runner | None = None,
        token_lock: TokenLock | None = None,
    ) -> None:
        self.settings = settings
        self.credentials = credentials
        self.coordinator = coordinator
        self.status_provider = status_provider
        self.activity_recorder = TelegramActivityJournalRecorder(coordinator)
        self._notification_stop = threading.Event()
        self._notification_cancel = threading.Event()
        self._notification_lock = threading.Lock()
        self._notification_thread: threading.Thread | None = None
        self._identity_lock = threading.Lock()
        self._observed_bot_id: int | None = None
        binding = settings.telegram_owner_binding()
        self.pairing = PairingManager(
            owner_id=binding[0] if binding else None,
            owner_bot_id=binding[1] if binding else None,
            persist_owner=settings.set_telegram_owner_binding,
        )
        self.dispatcher = Dispatcher()
        self.dispatcher.include_router(
            build_router(TelegramCommandService(
                pairing=self.pairing,
                status_provider=status_provider,
                activity_recorder=self.activity_recorder,
            ))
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

    def can_notify_bank_auth(self) -> bool:
        with self._identity_lock:
            observed = self._observed_bot_id
        binding = self.settings.telegram_owner_binding()
        return bool(
            not self._notification_stop.is_set()
            and self.settings.telegram_enabled()
            and self.worker.snapshot().is_healthy()
            and binding is not None
            and observed is not None
            and binding[1] == observed
            and self.pairing.owner_id == binding[0]
            and self.pairing.owner_bot_id == observed
        )

    def cancel_bank_auth_notification(self) -> None:
        with self._notification_lock:
            self._notification_cancel.set()

    def queue_bank_auth_notification(self, episode: str) -> bool:
        """Queue without network I/O on the UI thread."""
        with self._notification_lock:
            if not self.can_notify_bank_auth() or not self.coordinator.is_current_bank_auth_episode(
                episode
            ):
                return False
            if self._notification_thread and self._notification_thread.is_alive():
                return False
            binding = self.settings.telegram_owner_binding()
            if binding is None:
                return False
            cancel = threading.Event()
            self._notification_cancel = cancel

            def deliver() -> None:
                sent = False
                try:
                    token = self.credentials.get_for(CredentialPurpose.TELEGRAM_BOT_TOKEN)
                    if token:
                        def cancelled() -> bool:
                            return bool(
                                cancel.is_set() or self._notification_stop.is_set()
                                or self.settings.telegram_owner_binding() != binding
                                or not self.can_notify_bank_auth()
                                or not self.coordinator.is_current_bank_auth_episode(episode)
                            )

                        sent = asyncio.run(send_bank_auth_message(
                            token, binding[0], binding[1], BANK_AUTH_MESSAGE, cancelled=cancelled,
                        ))
                except Exception:
                    pass
                emit_telegram_event(
                    self.activity_recorder,
                    (
                        TelegramEventType.BANK_AUTH_SENT
                        if sent
                        else TelegramEventType.BANK_AUTH_FAILED
                    ),
                    TelegramEventStatus.SUCCESS if sent else TelegramEventStatus.FAILED,
                )

            self._notification_thread = threading.Thread(
                target=deliver, name="EasyFinanceBankAuthNotification", daemon=True,
            )
            self._notification_thread.start()
            return True

    def start_with_desktop(self) -> bool:
        if not self.settings.telegram_enabled():
            return False
        return self.worker.set_enabled(True)

    def set_enabled(self, enabled: bool) -> bool:
        self.settings.set_telegram_enabled(enabled)
        if not enabled:
            self.cancel_bank_auth_notification()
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
        self.cancel_bank_auth_notification()
        self.pairing.on_restart()
        return self.worker.stop(timeout=timeout)

    def request_shutdown(self) -> None:
        """Signal graceful polling cancellation without joining the worker."""
        self._notification_stop.set()
        self.cancel_bank_auth_notification()
        self.worker.request_stop()

    def replace_token(self, token: str, *, timeout: float = 5.0) -> bool:
        self.cancel_bank_auth_notification()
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
        self.cancel_bank_auth_notification()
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
        self.cancel_bank_auth_notification()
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
