from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from threading import Event, Lock
from time import time
from tkinter import Tk, ttk
from types import SimpleNamespace

import pytest

from easy_finance.auth.policy import AuthorizationPolicy, AuthorizationSource
from easy_finance.desktop import app as desktop_app
from easy_finance.desktop.access_manager import AccessState
from easy_finance.desktop.mcp_connection_guard import McpConnectionGuard
from easy_finance.desktop.settings import DesktopSettings
from easy_finance.desktop.sync_coordinator import CoordinatorBusy
from easy_finance.desktop.sync_scheduler import AutonomousSyncScheduler, SyncMode
from easy_finance.desktop.telegram.desktop_adapter import CachedOperationalStatusProvider
from easy_finance.desktop.telegram.handlers import OperationalSnapshot
from easy_finance.desktop.telegram.runtime import TelegramSnapshot, TelegramState


class _Credentials:
    def has(self, _purpose) -> bool:
        return False

    def set(self, _value: str) -> None:
        pass

    def set_for(self, _purpose, _value: str) -> None:
        pass

    def delete(self) -> None:
        pass


class _Scheduler:
    def configure(self, _mode, _seconds: int) -> None:
        pass

    def set_paused(self, _paused: bool) -> None:
        pass


class _Access:
    def status(self):
        return SimpleNamespace(state=SimpleNamespace(value="LOCKED"), remaining_seconds=0)

    def revoke(self) -> None:
        pass


class _Coordinator:
    ttl_seconds = 300

    def __init__(self) -> None:
        self.activity_read_count = 0
        self.activity_filters = []

    def set_scheduler(self, *_args) -> None:
        pass

    def status(self, *, last_sync_at=None):
        return {
            "sync_state": "completed", "scheduler_state": "waiting",
            "next_scheduled_sync_epoch": None,
        }

    def activity_events(self, **_kwargs):
        self.activity_read_count += 1
        self.activity_filters.append(_kwargs)
        return [{
            "event_id": "event-1", "occurred_at": "2026-12-05T12:00:00+00:00",
            "source": "mcp", "event_type": "mcp_handler_completed",
            "action": "get_balances", "status": "completed", "reason": "handler_success",
            "request_id": None, "run_id": "run-1", "duration_ms": 1250,
        }, {
            "event_id": "event-2", "occurred_at": "2026-12-05T12:01:00+00:00",
            "source": "system", "event_type": "access_granted", "status": "accepted",
            "reason": "user_approved", "request_id": "request-1", "run_id": "run-2",
            "duration_ms": None, "build_id": "build-1", "access_id": "access-1",
            "access_expires_at": "2026-12-06T12:01:00+00:00",
        }]


class _Tunnel:
    process = object()

    def check_health(self):
        return SimpleNamespace(status="ready", ready=True)

    def stop(self) -> None:
        pass

    def start(self):
        return SimpleNamespace(status="ready")


def _application(root: Tk, tmp_path):
    instance = object.__new__(desktop_app.DesktopApplication)
    instance.root = root
    instance.settings = DesktopSettings(tmp_path / "settings.json")
    instance.settings.set_sync(SyncMode.SCHEDULED, 900)
    instance.access = _Access()
    instance.scheduler = _Scheduler()
    instance.coordinator = _Coordinator()
    instance.credentials = _Credentials()
    instance.telegram = SimpleNamespace(delivery_status=(None, None),
        scan_financial_notifications=lambda **_kwargs: False)
    instance.tunnel = _Tunnel()
    instance.mcp_guard = McpConnectionGuard(
        instance.tunnel, tmp_path / "guard.json",
        enabled=instance.settings.suspend_mcp_on_region_rejection,
    )
    instance._mcp_retry_running = False
    instance._settings_window = None
    instance._activity_window = None
    instance._overview_window = None
    instance._overview_label = None
    instance._overview_pause_button = None
    instance.database = tmp_path / "finance.sqlite3"
    instance._notify = lambda *_args, **_kwargs: None
    instance._scheduler_state_changed = lambda *_args: None
    return instance


def test_scheduled_refresh_selects_bank_supported_recovery_policy() -> None:
    instance = object.__new__(desktop_app.DesktopApplication)
    instance.settings = SimpleNamespace(access_control_enabled=lambda: True)
    instance.coordinator = SimpleNamespace(
        status=lambda **_kwargs: {"pending_mcp_request": False},
        begin_scheduled_refresh=lambda **_kwargs: True,
        activity_record=lambda *_args, **_kwargs: None,
    )
    instance._on_ui = lambda callback: callback()
    instance._show_sync_progress = lambda: pytest.fail("scheduled sync opened a window")
    instance._sync_result = None
    instance.access = SimpleNamespace(status=lambda: SimpleNamespace(
        grant_id="grant-1", pass_access_on=True, reason_code=None,
    ))
    selected = []
    instance._run_manual_sync = lambda **kwargs: selected.append(kwargs)

    instance._scheduled_sync()

    assert selected == [{
        "authorization_policy": AuthorizationPolicy.BANK_SUPPORTED_QUICK_ACCESS,
        "authorization_source": AuthorizationSource.SCHEDULED,
        "expected_grant_id": "grant-1",
    }]


def test_access_expiry_notifications_are_once_per_grant_and_disableable(tmp_path) -> None:
    app = object.__new__(desktop_app.DesktopApplication)
    app._closed = False
    app._access_tick_id = None
    app._access_warning_sent_for = None
    app._access_expiry_sent_for = None
    app._overview_access_label = None
    app._settings_access_label = None
    app.icon = None
    app.root = SimpleNamespace(after=lambda *_args: "timer")
    expiry = time() + 1800
    settings = SimpleNamespace(
        access_control_enabled=lambda: True, access_expiry_notifications_enabled=lambda: True
    )
    status = SimpleNamespace(
        state=AccessState.AUTHORIZED, pass_access_on=True, indefinite=False,
        grant_id="grant-1",
        expires_at=datetime.fromtimestamp(expiry).astimezone(),
        remaining_seconds=1800,
    )
    app.access = SimpleNamespace(status=lambda: status)
    app.coordinator = SimpleNamespace(
        get_access=lambda: {"expires_at": expiry},
    )
    app.settings = settings
    notifications = []
    app._notify = notifications.append

    app._access_tick()
    app._access_tick()
    assert len(notifications) == 1
    assert "60 минут" in notifications[0]

    status.state = AccessState.EXPIRED
    status.pass_access_on = False
    status.remaining_seconds = 0
    app._access_tick()
    app._access_tick()
    assert len(notifications) == 2
    assert "истёк" in notifications[1]

    app.settings = SimpleNamespace(
        access_control_enabled=lambda: True, access_expiry_notifications_enabled=lambda: False
    )
    app._access_warning_sent_for = None
    app._access_expiry_sent_for = None
    app._access_tick()
    assert len(notifications) == 2


def test_access_tick_keeps_running_when_coordinator_is_temporarily_unavailable() -> None:
    scheduled = []
    app = object.__new__(desktop_app.DesktopApplication)
    app._closed = False
    app._access_tick_id = None
    app._access_warning_sent_for = None
    app._access_expiry_sent_for = None
    app._overview_access_label = None
    app._settings_access_label = None
    app.icon = None
    app.root = SimpleNamespace(after=lambda milliseconds, _callback: scheduled.append(milliseconds))
    app.access = SimpleNamespace(status=lambda: SimpleNamespace(
        state=AccessState.LOCKED, pass_access_on=False, expires_at=None,
        remaining_seconds=0, indefinite=False, grant_id=None,
        reason_code="state_unavailable",
    ))
    app.settings = SimpleNamespace(
        access_control_enabled=lambda: True, access_expiry_notifications_enabled=lambda: False
    )

    app._access_tick()

    assert scheduled == [1000]


def test_mcp_poll_is_rescheduled_after_coordinator_busy() -> None:
    scheduled = []
    app = object.__new__(desktop_app.DesktopApplication)
    app._closed = False
    app._sync_completed = Event()
    app.coordinator = SimpleNamespace(
        status=lambda **_kwargs: (_ for _ in ()).throw(CoordinatorBusy("test lock"))
    )
    app.root = SimpleNamespace(after=lambda milliseconds, _callback: scheduled.append(milliseconds))

    app._poll_mcp_request()

    assert scheduled == [1500]
@pytest.mark.parametrize(
    ("state", "pass_access_on", "remaining", "expected"),
    [
        (AccessState.LOCKED, False, 0, "Причина: не выдан"),
        (AccessState.AUTHORIZED, True, 7200, "осталось 2 ч 00 мин"),
    ],
)
def test_access_tick_updates_tray_tooltip_without_rebuilding_native_menu(
    state, pass_access_on, remaining, expected
) -> None:
    class TrayIcon:
        def __init__(self) -> None:
            self.title = "Easy Finance"

        def update_menu(self) -> None:
            pytest.fail("Tk timer must not rebuild the native tray menu")

    expiry = time() + remaining if pass_access_on else None
    app = object.__new__(desktop_app.DesktopApplication)
    app._closed = False
    app._access_tick_id = None
    app._access_warning_sent_for = None
    app._access_expiry_sent_for = None
    app._overview_access_label = None
    app._settings_access_label = None
    app.icon = TrayIcon()
    app.telegram = SimpleNamespace(worker=SimpleNamespace(snapshot=lambda: TelegramSnapshot(
        enabled=False,
        state=TelegramState.DISABLED,
        worker_alive=False,
        last_success_at=None,
        owner_bound=False,
    )))
    app.telegram_status_provider = CachedOperationalStatusProvider()
    app.root = SimpleNamespace(after=lambda *_args: "timer")
    app.access = SimpleNamespace(status=lambda: SimpleNamespace(
        state=state,
        pass_access_on=pass_access_on,
        indefinite=False,
        expires_at=datetime.fromtimestamp(expiry).astimezone() if expiry else None,
        remaining_seconds=remaining,
    ))
    app.coordinator = SimpleNamespace(get_access=lambda: {"expires_at": expiry})
    app.settings = SimpleNamespace(
        access_control_enabled=lambda: True, access_expiry_notifications_enabled=lambda: False
    )
    app._notify = lambda *_args, **_kwargs: None

    app._access_tick()

    assert expected in app.icon.title


def test_tray_menu_does_not_repeat_tooltip_instruction(monkeypatch) -> None:
    class MenuItem:
        def __init__(self, text, action=None, **_kwargs) -> None:
            self.text = text
            self.action = action

    class Menu:
        def __init__(self, *items) -> None:
            self.items = items

    class Icon:
        def __init__(self, _name, _image, title, menu) -> None:
            self.title = title
            self.menu = menu

        def run_detached(self) -> None:
            pass

    monkeypatch.setattr(desktop_app.pystray, "MenuItem", MenuItem)
    monkeypatch.setattr(desktop_app.pystray, "Menu", Menu)
    monkeypatch.setattr(desktop_app.pystray, "Icon", Icon)
    app = object.__new__(desktop_app.DesktopApplication)
    app.icon = None
    app._tray_access_tooltip = lambda: "Easy Finance — локальный допуск закрыт"

    app._start_tray()

    labels = [item.text for item in app.icon.menu.items]
    assert labels[0] == "Обновить данные"
    assert "Состояние допуска — в подсказке значка" not in labels
    assert app.icon.title == "Easy Finance — локальный допуск закрыт"


def test_telegram_shutdown_failure_does_not_block_desktop_shutdown(
    tmp_path, monkeypatch
) -> None:
    stopped = []
    shutdown_requested = Event()
    shutdown_started = Event()
    release_shutdown = Event()
    shutdown_finished = Event()

    class Component:
        def close(self) -> None:
            stopped.append("scheduler")

        def revoke(self, *_args) -> None:
            stopped.append("access")

        def stop(self) -> None:
            stopped.append("tunnel")

    class Root:
        def quit(self) -> None:
            stopped.append("quit")

        def destroy(self) -> None:
            stopped.append("destroy")

    class Icon:
        def stop(self) -> None:
            stopped.append("icon")

    app = object.__new__(desktop_app.DesktopApplication)
    app.mcp_guard = SimpleNamespace(closing=Event(), close=lambda: app.tunnel.stop())
    app._closed = False
    app._access_tick_id = None
    app._telegram_status_tick_id = None
    app._runtime_events_path = tmp_path / "runtime-events.json"
    app.database = tmp_path / "finance.sqlite3"
    app._telegram_control_lock = Lock()
    app.telegram = SimpleNamespace(
        request_shutdown=shutdown_requested.set,
        shutdown=lambda **_kwargs: (
            shutdown_started.set(),
            release_shutdown.wait(timeout=2),
            shutdown_finished.set(),
            (_ for _ in ()).throw(RuntimeError("synthetic failure")),
        )
    )
    app.scheduler = Component()
    app.access = Component()
    app.settings = SimpleNamespace(access_control_enabled=lambda: True)
    app.tunnel = Component()
    app.icon = Icon()
    app.root = Root()
    monkeypatch.setattr(desktop_app, "record_runtime_event", lambda *_args, **_kwargs: None)

    app._finish_close("test")

    assert stopped == ["scheduler", "access", "tunnel", "icon", "quit", "destroy"]
    assert shutdown_requested.is_set()
    assert shutdown_started.wait(timeout=1)
    release_shutdown.set()
    assert shutdown_finished.wait(timeout=1)


def test_telegram_health_probe_runs_outside_tk_thread() -> None:
    started = Event()
    release = Event()
    probe_thread_ids = []

    class Tunnel:
        def check_health(self):
            probe_thread_ids.append(__import__("threading").get_ident())
            started.set()
            release.wait(timeout=2)
            return SimpleNamespace(health_ok=True, ready=True)

    app = object.__new__(desktop_app.DesktopApplication)
    app._closed = False
    app._telegram_status_probe_lock = Lock()
    app._telegram_status_probe_thread = None
    app.telegram = SimpleNamespace(reconcile_bot_identity=lambda: None)
    app.telegram_status_provider = CachedOperationalStatusProvider()
    app.scheduler = AutonomousSyncScheduler(
        sync_action=lambda: True, access_allowed=lambda: True, mode=SyncMode.HYBRID,
    )
    app.access = SimpleNamespace(status=lambda: SimpleNamespace(
        state=AccessState.LOCKED,
        pass_access_on=False,
        remaining_seconds=0,
    ))
    app.coordinator = _Coordinator()
    app.tunnel = Tunnel()

    main_thread_id = threading.get_ident()
    assert app._start_telegram_status_probe()
    assert started.wait(timeout=1)
    assert len(probe_thread_ids) == 1
    assert probe_thread_ids[0] != main_thread_id

    release.set()
    app._telegram_status_probe_thread.join(timeout=1)
    assert app.telegram_status_provider.snapshot().mcp_ready is True


def test_control_center_and_tray_show_expired_telegram_health() -> None:
    old_success = datetime.now(UTC) - timedelta(seconds=90)
    snapshot = TelegramSnapshot(
        enabled=True,
        state=TelegramState.CONNECTED,
        worker_alive=True,
        last_success_at=old_success,
        owner_bound=True,
    )

    class Label:
        text = ""

        def winfo_exists(self) -> bool:
            return True

        def configure(self, *, text: str) -> None:
            self.text = text

    app = object.__new__(desktop_app.DesktopApplication)
    app._telegram_status_label = Label()
    app._telegram_delivery_label = None
    app._telegram_pairing_label = None
    app.telegram = SimpleNamespace(worker=SimpleNamespace(snapshot=lambda: snapshot))
    app.telegram_status_provider = CachedOperationalStatusProvider()
    app.telegram_status_provider.update(OperationalSnapshot(
        desktop_running=True,
        mcp_ready=True,
        access_state="LOCKED",
        access_remaining_seconds=None,
        last_sync_at=None,
        last_sync_outcome=None,
    ))
    app.access = SimpleNamespace(status=lambda: SimpleNamespace(
        state=AccessState.LOCKED,
    ))

    app._update_telegram_settings_labels()
    tooltip = app._tray_access_tooltip()

    assert "Нет свежего ответа API" in app._telegram_status_label.text
    assert "Истёк срок свежести проверки Telegram" in app._telegram_status_label.text
    assert "health_stale" not in app._telegram_status_label.text
    assert "Telegram: не готов" in tooltip


def test_telegram_control_action_does_not_wait_on_tk_thread() -> None:
    action_started = Event()
    release_action = Event()
    completed = Event()
    action_thread_ids = []
    scheduled = []

    app = object.__new__(desktop_app.DesktopApplication)
    app._closed = False
    app._telegram_control_lock = Lock()
    app._telegram_control_thread = None
    app.root = SimpleNamespace(after=lambda _delay, callback: scheduled.append(callback))
    app._refresh_telegram_status = lambda: None

    def blocked_action() -> bool:
        action_thread_ids.append(threading.get_ident())
        action_started.set()
        release_action.wait(timeout=2)
        return True

    main_thread_id = threading.get_ident()
    assert app._run_telegram_control_action(
        blocked_action,
        lambda success, result: completed.set() if success and result is True else None,
    )
    assert action_started.wait(timeout=1)
    assert action_thread_ids[0] != main_thread_id
    assert scheduled

    release_action.set()
    app._telegram_control_thread.join(timeout=1)
    while scheduled and not completed.is_set():
        scheduled.pop(0)()
    assert completed.is_set()


def test_mcp_refresh_selects_bank_supported_recovery_policy(tmp_path) -> None:
    instance = object.__new__(desktop_app.DesktopApplication)
    instance._closed = False
    instance._sync_completed = Event()
    instance._last_request_id = None
    instance.root = SimpleNamespace(after=lambda *_args: None)
    instance.coordinator = SimpleNamespace(
        status=lambda **_kwargs: {"pending_mcp_request": True, "request_id": "request-1"},
        begin_manual_refresh=lambda **_kwargs: True,
        decline_mcp_request=lambda **_kwargs: pytest.fail("MCP request should be approved"),
    )
    instance.settings = DesktopSettings(tmp_path / "settings.json")
    instance.settings.set_sync(SyncMode.HYBRID, 900)
    instance.settings.set_allow_mcp_refresh_requests(True)
    instance.access = SimpleNamespace(
        status=lambda: SimpleNamespace(
            pass_access_on=True, grant_id="grant-1", reason_code=None,
        )
    )
    selected = []
    instance._launch_sync_thread = lambda **kwargs: selected.append(kwargs)

    instance._poll_mcp_request()

    assert selected == [{
        "authorization_policy": AuthorizationPolicy.BANK_SUPPORTED_QUICK_ACCESS,
        "authorization_source": AuthorizationSource.MCP,
    }]


def test_scheduled_refresh_returns_retry_when_coordinator_is_busy() -> None:
    app = object.__new__(desktop_app.DesktopApplication)
    app.settings = SimpleNamespace(access_control_enabled=lambda: True)
    app.access = SimpleNamespace(status=lambda: SimpleNamespace(
        pass_access_on=True, grant_id="grant-1", reason_code=None,
    ))
    app.coordinator = SimpleNamespace(
        status=lambda **_kwargs: (_ for _ in ()).throw(CoordinatorBusy("synthetic busy")),
    )

    assert app._scheduled_sync() == "RETRY_LATER"


@pytest.mark.parametrize("reason", ["coordinator_busy", "state_unavailable"])
def test_mcp_transient_access_failure_preserves_pending_request(reason, tmp_path) -> None:
    scheduled = []
    declined = []
    app = object.__new__(desktop_app.DesktopApplication)
    app._closed = False
    app._sync_completed = Event()
    app._last_request_id = None
    app.root = SimpleNamespace(after=lambda milliseconds, _callback: scheduled.append(milliseconds))
    app.coordinator = SimpleNamespace(
        status=lambda **_kwargs: {
            "pending_mcp_request": True, "request_id": "request-1",
        },
        begin_manual_refresh=lambda **_kwargs: pytest.fail(
            "must not approve without confirmed access"
        ),
        decline_mcp_request=lambda **kwargs: declined.append(kwargs),
    )
    app.settings = DesktopSettings(tmp_path / "settings.json")
    app.settings.set_sync(SyncMode.HYBRID, 900)
    app.settings.set_allow_mcp_refresh_requests(True)
    app.settings.set_access_control_enabled(True)
    app.access = SimpleNamespace(status=lambda: SimpleNamespace(
        pass_access_on=False, grant_id=None, reason_code=reason,
    ))

    app._poll_mcp_request()

    assert declined == []
    assert app._last_request_id is None
    assert scheduled == [1500]


def test_mcp_coordinator_busy_during_atomic_approval_retries_request(tmp_path) -> None:
    scheduled = []
    declined = []
    app = object.__new__(desktop_app.DesktopApplication)
    app._closed = False
    app._sync_completed = Event()
    app._last_request_id = None
    app.root = SimpleNamespace(after=lambda milliseconds, _callback: scheduled.append(milliseconds))
    app.coordinator = SimpleNamespace(
        status=lambda **_kwargs: {
            "pending_mcp_request": True, "request_id": "request-1",
        },
        begin_manual_refresh=lambda **_kwargs: (_ for _ in ()).throw(
            CoordinatorBusy("synthetic approval lock")
        ),
        decline_mcp_request=lambda **kwargs: declined.append(kwargs),
    )
    app.settings = DesktopSettings(tmp_path / "settings.json")
    app.settings.set_sync(SyncMode.HYBRID, 900)
    app.settings.set_allow_mcp_refresh_requests(True)
    app.access = SimpleNamespace(status=lambda: SimpleNamespace(
        pass_access_on=True, grant_id="grant-1", reason_code=None,
    ))

    app._poll_mcp_request()

    assert declined == []
    assert app._last_request_id is None
    assert scheduled == [1500]


def test_settings_window_is_singleton_cancel_discards_and_reopens(
    tmp_path, monkeypatch
) -> None:
    try:
        root = Tk()
    except Exception as error:
        pytest.skip(f"Tk display unavailable: {type(error).__name__}")
    root.withdraw()
    monkeypatch.setattr(desktop_app, "is_autostart_enabled", lambda: False)
    monkeypatch.setattr(desktop_app, "configure_autostart", lambda _enabled: None)
    monkeypatch.setattr(desktop_app.messagebox, "showerror", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(desktop_app, "_ACTIVITY_REFRESH_INTERVAL_MS", 10)
    details = []
    monkeypatch.setattr(
        desktop_app.messagebox, "showinfo", lambda *args, **_kwargs: details.append(args)
    )
    app = _application(root, tmp_path)
    app._update_telegram_settings_labels = lambda: None
    try:
        app._show_settings()
        original = app._settings_window
        app._show_settings()
        assert app._settings_window is original
        notebook = next(
            item for item in original.winfo_children() if isinstance(item, ttk.Notebook)
        )
        assert len(notebook.tabs()) == 5
        sync_tab = notebook.nametowidget(notebook.tabs()[0])
        fields = [item for item in sync_tab.winfo_children() if type(item) is ttk.Entry]
        assert len(fields) == 2
        fields[0].delete(0, "end")
        fields[0].insert(0, "10")
        buttons = [
            child
            for frame in original.winfo_children() if isinstance(frame, ttk.Frame)
            for child in frame.winfo_children() if isinstance(child, ttk.Button)
        ]
        save_button = next(button for button in buttons if button.cget("text") == "Сохранить")
        save_button.invoke()
        assert app.settings.sync_interval_seconds() == 900
        cancel = next(button for button in buttons if button.cget("text") == "Отмена")
        cancel.invoke()
        root.update()
        assert app._settings_window is None
        assert app.settings.sync_interval_seconds() == 900
        app._show_settings()
        current = app._settings_window
        assert current is not None
        notebook = next(
            item for item in current.winfo_children() if isinstance(item, ttk.Notebook)
        )
        sync_tab = notebook.nametowidget(notebook.tabs()[0])
        interval = next(
            item for item in sync_tab.winfo_children() if type(item) is ttk.Entry
        )
        interval.delete(0, "end")
        interval.insert(0, "120")
        buttons = [
            child
            for frame in current.winfo_children() if isinstance(frame, ttk.Frame)
            for child in frame.winfo_children() if isinstance(child, ttk.Button)
        ]
        next(button for button in buttons if button.cget("text") == "Сохранить").invoke()
        assert app.settings.sync_interval_seconds() == 120
        assert app.coordinator.ttl_seconds == 300
        app._show_activity()
        activity_window = app._activity_window
        app._show_activity()
        assert app._activity_window is activity_window
        activity_table = next(
            widget for widget in activity_window.winfo_children()
            if isinstance(widget, ttk.Frame)
            for widget in widget.winfo_children() if isinstance(widget, ttk.Treeview)
        )
        activity_table.selection_set(("event-1", "event-2"))
        controls = [
            child
            for frame in activity_window.winfo_children() if isinstance(frame, ttk.Frame)
            for child in frame.winfo_children() if isinstance(child, ttk.Button)
        ]
        next(button for button in controls if button.cget("text") == "Подробности").invoke()
        assert details and "1.25 с" in details[0][1] and "run-1" in details[0][1]
        filters = [
            child for frame in activity_window.winfo_children() if isinstance(frame, ttk.Frame)
            for child in frame.winfo_children() if isinstance(child, ttk.Combobox)
        ]
        filters[0].set("MCP")
        next(button for button in controls if button.cget("text") == "Обновить").invoke()
        assert app.coordinator.activity_filters[-1]["source"] == "mcp"
        assert set(activity_table.selection()) == {"event-1", "event-2"}
        clipboard = []
        activity_window.clipboard_clear = lambda: clipboard.clear()
        activity_window.clipboard_append = clipboard.append
        activity_window.update_idletasks = lambda: None
        assert activity_table.bind("<Control-a>")
        assert activity_table.bind("<Control-c>")
        next(button for button in controls if button.cget("text") == "Копировать всё").invoke()
        assert "Request ID" in clipboard[0] and "access-1" in clipboard[0]
        export_paths = [tmp_path / "all.txt", tmp_path / "filtered.txt"]
        monkeypatch.setattr(
            desktop_app.filedialog, "asksaveasfilename",
            lambda **_kwargs: str(export_paths.pop(0)),
        )
        next(
            button for button in controls if button.cget("text") == "Экспорт всего журнала"
        ).invoke()
        next(button for button in controls if button.cget("text") == "Экспорт фильтра").invoke()
        assert "access-1" in (tmp_path / "all.txt").read_text(encoding="utf-8")
        assert "Request ID" in (tmp_path / "filtered.txt").read_text(encoding="utf-8")
        assert app.coordinator.activity_filters[-2]["limit"] is None
        assert app.coordinator.activity_filters[-1]["limit"] is None
        reads_before_auto_refresh = app.coordinator.activity_read_count
        root.after(40, root.quit)
        root.mainloop()
        assert app.coordinator.activity_read_count > reads_before_auto_refresh
        assert set(activity_table.selection()) == {"event-1", "event-2"}
        canceled_callbacks = []
        original_after_cancel = activity_window.after_cancel
        activity_window.after_cancel = lambda callback_id: (
            canceled_callbacks.append(callback_id), original_after_cancel(callback_id)
        )
        activity_window.destroy()
        root.update()
        assert canceled_callbacks
        assert app._activity_window is None
        app._show_overview()
        overview_window = app._overview_window
        app._show_overview()
        assert app._overview_window is overview_window
    finally:
        root.destroy()

def test_control_center_shows_only_safe_browser_diagnostics(tmp_path, monkeypatch) -> None:
    from unittest.mock import MagicMock

    app = object.__new__(desktop_app.DesktopApplication)
    app._overview_label = MagicMock()
    app._overview_label.winfo_exists.return_value = True
    app.coordinator = SimpleNamespace(
        status=lambda **_kwargs: {
            "last_sync_browser_diagnostic": {
                "stage": "open_sync_login", "navigation_error": "connection_reset",
                "message": "secret",
            },
        },
        activity_events=lambda **_kwargs: [
            {
                "event_type": "mcp_handler_completed",
                "occurred_at": "2026-12-22T17:20:00+00:00",
                "status": "completed",
            }
        ],
    )
    app.tunnel = _Tunnel()
    app.database = tmp_path / "synthetic.sqlite3"
    app._mcp_guard_message = lambda: ""
    app._overview_access_label = None
    app._overview_pause_button = None
    repository = MagicMock()
    repository.latest_dataset_sync.return_value = None
    monkeypatch.setattr(desktop_app, "SQLiteRepository", lambda *_args, **_kwargs: repository)
    app._refresh_overview()
    text = app._overview_label.configure.call_args.kwargs["text"]
    assert "connection_reset" in text and "open_sync_login" in text
    assert "secret" not in text
    assert "🔄 СИНХРОНИЗАЦИЯ" in text
    assert "📦 ДАННЫЕ" in text and "Счета: нет записей" in text
    assert "Операции: нет записей" in text
    assert "🔌 СОЕДИНЕНИЕ" in text and "📋 ДИАГНОСТИКА" in text
    assert "не подтверждает доставку ответа" in text
    assert "\n\n\n" not in text
