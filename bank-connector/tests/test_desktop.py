from __future__ import annotations

import os
import subprocess
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest

from easy_finance.desktop.app import localize_sync_stage, should_notify_sync_result
from easy_finance.desktop.credentials import CredentialStore
from easy_finance.desktop.settings import DesktopSettings
from easy_finance.desktop.sync_coordinator import LocalSyncCoordinator
from easy_finance.desktop.tunnel import (
    TUNNEL_EXECUTABLE_ENV,
    TunnelManager,
    child_environment,
    resolve_tunnel_executable,
)

_SYNTHETIC_BUILD_ID_1 = "easy-finance-" + "0" * 15 + "1"
_SYNTHETIC_BUILD_ID_2 = "easy-finance-" + "0" * 15 + "2"



class MemoryCredentials:
    def __init__(self) -> None:
        self.value: str | None = None

    def get_password(self, _service: str, _username: str) -> str | None:
        return self.value

    def set_password(self, _service: str, _username: str, password: str) -> None:
        self.value = password

    def delete_password(self, _service: str, _username: str) -> None:
        self.value = None


def test_credential_store_replaces_and_deletes_without_fallback_files() -> None:
    backend = MemoryCredentials()
    store = CredentialStore(backend=backend)

    store.set("restricted-key-1")
    assert store.get() == "restricted-key-1"
    store.set("restricted-key-2")
    assert store.get() == "restricted-key-2"
    store.delete()
    assert store.get() is None
    with pytest.raises(ValueError):
        store.set("")


def test_settings_store_only_local_permission_flag(tmp_path) -> None:
    settings = DesktopSettings(tmp_path / "settings.json")

    assert settings.allow_mcp_refresh_requests() is False
    settings.set_allow_mcp_refresh_requests(True)
    settings.set_ttl_seconds(600)
    assert settings.allow_mcp_refresh_requests() is True
    assert settings.ttl_seconds() == 600
    contents = settings.path.read_text(encoding="utf-8")
    assert "restricted-key" not in contents
    settings.path.write_text(
        '{"CONTROL_PLANE_API_KEY":"synthetic-secret","ttl_seconds":900}',
        encoding="utf-8",
    )
    settings.set_allow_mcp_refresh_requests(False)
    assert "synthetic-secret" not in settings.path.read_text(encoding="utf-8")


def test_desktop_sync_stages_are_localized_without_dynamic_page_text() -> None:
    assert localize_sync_stage("Opening operations through the bank interface.") == (
        "Открываю раздел операций…"
    )
    assert localize_sync_stage(
        "Navigation diagnostic (operations): targets=2; private text"
    ) == "Откройте раздел операций в Firefox; сбор продолжится автоматически."


def test_successful_sync_does_not_create_completion_notification() -> None:
    assert should_notify_sync_result({"status": "success", "capture_stopped": False}) is False
    assert should_notify_sync_result({"status": "partial"}) is True
    assert should_notify_sync_result({"status": "failed"}) is True


def test_partial_accounts_with_saved_operations_counts_as_scheduled_success() -> None:
    from easy_finance.desktop.app import _confirmed_operations_sync, _scheduled_outcome

    result: dict[str, object] = {
        "status": "partial",
        "accounts_status": "partial",
        "capture_stopped": False,
        "stop_reason": None,
        "sync_lifecycle": {
            "authorization_state": "authenticated",
            "operations_navigation_state": "reached",
            "operations_response_state": "received",
            "persistence_state": "saved",
            "browser_session_state": "closed",
        },
    }

    assert _confirmed_operations_sync(result)
    assert _scheduled_outcome(result) is True


def test_bank_failure_is_not_a_retryable_local_failure() -> None:
    from easy_finance.desktop.app import _scheduled_outcome

    result: dict[str, object] = {
        "status": "partial",
        "stop_reason": "access_denied",
        "last_error_stage": "operations_response_wait",
        "last_error_code": "browser_os_error",
        "sync_lifecycle": {
            "authorization_state": "authenticated",
            "operations_navigation_state": "reached",
        },
    }

    assert _scheduled_outcome(result) == "BLOCKED:access_denied"


def test_only_pre_navigation_browser_start_failure_can_retry_later() -> None:
    from easy_finance.desktop.app import _scheduled_outcome

    result: dict[str, object] = {
        "status": "partial",
        "stop_reason": "browser_error",
        "last_error_stage": "launch_firefox_context",
        "last_error_code": "browser_os_error",
        "sync_lifecycle": {
            "authorization_state": "not_checked",
            "operations_navigation_state": "not_started",
        },
    }

    assert _scheduled_outcome(result) == "RETRY_TRANSIENT:browser_os_error"
    assert (
        _scheduled_outcome({**result, "last_error_stage": "operations_navigation"})
        == "RETRY_TRANSIENT:browser_os_error"
    )
    assert (
        _scheduled_outcome({**result, "last_error_code": "unexpected_response"})
        == "RETRY_TRANSIENT:unexpected_response"
    )


def test_runtime_diagnostics_records_only_safe_lifecycle_fields(tmp_path) -> None:
    from easy_finance.desktop.runtime_diagnostics import record_runtime_event

    path = tmp_path / "runtime.json"
    record_runtime_event(
        path,
        phase="ready",
        build_id=f'{_SYNTHETIC_BUILD_ID_1}',
        elapsed_ms=432.1,
        reason="startup_complete",
    )
    events = __import__("json").loads(path.read_text(encoding="utf-8"))["events"]

    assert events[0]["phase"] == "ready"
    assert events[0]["build_id"] == f'{_SYNTHETIC_BUILD_ID_1}'
    assert events[0]["elapsed_ms"] == 432.1
    assert "credential" not in str(events).casefold()


def test_managed_autostart_uses_only_easy_finance_run_value(monkeypatch) -> None:
    import sys
    import tomllib
    from pathlib import Path

    from easy_finance.desktop.autostart import (
        configure_autostart,
        is_autostart_enabled,
    )

    class FakeRegistry:
        HKEY_CURRENT_USER = "HKCU"
        KEY_QUERY_VALUE = 1
        KEY_SET_VALUE = 2
        REG_SZ = 1
        REG_BINARY = 3

        def __init__(self) -> None:
            self.values: dict[tuple[str, str], object] = {}

        def CreateKey(self, _root: str, path: str) -> str:
            return path

        def OpenKey(self, _root: str, path: str, _reserved: int, _access: int) -> str:
            return path

        def SetValueEx(
            self, key: str, name: str, _reserved: int, _kind: int, value: object
        ) -> None:
            self.values[(key, name)] = value

        def QueryValueEx(self, key: str, name: str) -> tuple[object, int]:
            try:
                value = self.values[(key, name)]
            except KeyError:
                raise FileNotFoundError(name) from None
            kind = self.REG_BINARY if isinstance(value, bytes) else self.REG_SZ
            return value, kind

        def DeleteValue(self, key: str, name: str) -> None:
            try:
                del self.values[(key, name)]
            except KeyError:
                raise FileNotFoundError(name) from None

    registry = FakeRegistry()
    monkeypatch.setitem(sys.modules, "winreg", registry)
    run_key = r"Software\Microsoft\Windows\CurrentVersion\Run"
    approved_key = (
        r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
    )
    executable = (
        'X:\\Sandbox\\ExampleUser\\AppData\\Local\\Programs\\EasyFinance\\runtimes\\'
        f'{_SYNTHETIC_BUILD_ID_1}\\Scripts\\easy-finance-desktop.exe'
    )
    registry.values[(run_key, "AnotherApp")] = '"X:\\AnotherApp.exe"'
    registry.values[(approved_key, "EasyFinance")] = bytes([3, 0, 0, 0]) + bytes(8)

    configure_autostart(True, executable=executable)
    assert is_autostart_enabled(executable=executable) is True
    assert registry.values[(run_key, "EasyFinance")] == f'"{executable}"'
    assert (approved_key, "EasyFinance") not in registry.values
    assert "-m easy_finance.desktop.app" not in registry.values[(run_key, "EasyFinance")]
    project = tomllib.loads(
        Path(__file__).parents[1].joinpath("pyproject.toml").read_text(encoding="utf-8")
    )
    assert project["project"]["gui-scripts"]["easy-finance-desktop"] == (
        "easy_finance.desktop.app:main"
    )
    configure_autostart(False, executable=executable)
    assert registry.values == {(run_key, "AnotherApp"): '"X:\\AnotherApp.exe"'}


def test_autostart_launcher_tracks_current_versioned_runtime(monkeypatch, tmp_path) -> None:
    import sys

    from easy_finance.desktop.autostart import gui_launcher_path

    monkeypatch.setattr(sys, "prefix", str(tmp_path))

    assert gui_launcher_path() == str(tmp_path / "Scripts" / "easy-finance-desktop.exe")


def test_autostart_migrates_legacy_runtime_command_and_respects_windows_disable(
    monkeypatch,
) -> None:
    import sys

    from easy_finance.desktop.autostart import (
        is_autostart_enabled,
        refresh_autostart_registration,
    )

    class FakeRegistry:
        HKEY_CURRENT_USER = "HKCU"
        KEY_QUERY_VALUE = 1
        KEY_SET_VALUE = 2
        REG_SZ = 1
        REG_BINARY = 3

        def __init__(self) -> None:
            self.values: dict[tuple[str, str], object] = {}

        def CreateKey(self, _root: str, path: str) -> str:
            return path

        def OpenKey(self, _root: str, path: str, _reserved: int, _access: int) -> str:
            return path

        def SetValueEx(self, key: str, name: str, _reserved: int, _kind: int, value: object):
            self.values[(key, name)] = value

        def QueryValueEx(self, key: str, name: str) -> tuple[object, int]:
            try:
                value = self.values[(key, name)]
            except KeyError:
                raise FileNotFoundError(name) from None
            return value, self.REG_BINARY if isinstance(value, bytes) else self.REG_SZ

        def DeleteValue(self, key: str, name: str) -> None:
            del self.values[(key, name)]

    registry = FakeRegistry()
    monkeypatch.setitem(sys.modules, "winreg", registry)
    run_key = r"Software\Microsoft\Windows\CurrentVersion\Run"
    approved_key = (
        r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
    )
    legacy = (
        '"X:\\Sandbox\\ExampleUser\\AppData\\Local\\Programs\\EasyFinance\\runtimes\\'
        f'{_SYNTHETIC_BUILD_ID_2}\\Scripts\\pythonw.exe" '
        "-m easy_finance.desktop.app"
    )
    current = (
        'X:\\Sandbox\\ExampleUser\\AppData\\Local\\Programs\\EasyFinance\\runtimes\\'
        f'{_SYNTHETIC_BUILD_ID_1}\\Scripts\\easy-finance-desktop.exe'
    )
    startup_approved_disabled = bytes([3, 0, 0, 0]) + bytes(8)
    registry.values[(run_key, "EasyFinance")] = legacy
    registry.values[(approved_key, "EasyFinance")] = startup_approved_disabled

    assert refresh_autostart_registration(executable=current) is True
    assert registry.values[(run_key, "EasyFinance")] == f'"{current}"'
    assert registry.values[(approved_key, "EasyFinance")] == startup_approved_disabled
    assert is_autostart_enabled(executable=current) is False
    del registry.values[(approved_key, "EasyFinance")]
    assert is_autostart_enabled(executable=current) is True
    registry.values[(approved_key, "EasyFinance")] = bytes([2, 0, 0, 0]) + bytes(8)
    assert is_autostart_enabled(executable=current) is True
    registry.values[(approved_key, "EasyFinance")] = bytes([7, 0, 0, 0]) + bytes(8)
    assert is_autostart_enabled(executable=current) is False


def test_autostart_migration_does_not_enable_an_unregistered_app(monkeypatch) -> None:
    import sys

    from easy_finance.desktop.autostart import refresh_autostart_registration

    class FakeRegistry:
        HKEY_CURRENT_USER = "HKCU"
        KEY_QUERY_VALUE = 1
        KEY_SET_VALUE = 2
        REG_SZ = 1
        REG_BINARY = 3

        def OpenKey(self, _root: str, path: str, _reserved: int, _access: int) -> str:
            return path

        def QueryValueEx(self, _key: str, name: str) -> tuple[object, int]:
            raise FileNotFoundError(name)

    registry = FakeRegistry()
    monkeypatch.setitem(sys.modules, "winreg", registry)
    assert refresh_autostart_registration(
        executable=f'X:\\runtimes\\{_SYNTHETIC_BUILD_ID_1}\\Scripts\\easy-finance-desktop.exe'
    ) is False


def test_autostart_migration_does_not_rewrite_unrecognized_run_command(monkeypatch) -> None:
    import sys

    from easy_finance.desktop.autostart import (
        configure_autostart,
        refresh_autostart_registration,
    )

    class FakeRegistry:
        HKEY_CURRENT_USER = "HKCU"
        KEY_QUERY_VALUE = 1
        KEY_SET_VALUE = 2
        REG_SZ = 1

        def __init__(self) -> None:
            self.values = {
                (r"Software\Microsoft\Windows\CurrentVersion\Run", "EasyFinance"):
                    '"X:\\OtherVendor\\startup.exe"'
            }

        def OpenKey(self, _root: str, path: str, _reserved: int, _access: int) -> str:
            return path

        def QueryValueEx(self, key: str, name: str) -> tuple[object, int]:
            return self.values[(key, name)], self.REG_SZ

    registry = FakeRegistry()
    before = dict(registry.values)
    monkeypatch.setitem(sys.modules, "winreg", registry)

    assert refresh_autostart_registration(
        executable=(
            'X:\\Sandbox\\ExampleUser\\AppData\\Local\\Programs\\EasyFinance\\runtimes\\'
            f'{_SYNTHETIC_BUILD_ID_1}\\Scripts\\easy-finance-desktop.exe'
        )
    ) is False
    configure_autostart(
        False,
        executable=(
            'X:\\Sandbox\\ExampleUser\\AppData\\Local\\Programs\\EasyFinance\\runtimes\\'
            f'{_SYNTHETIC_BUILD_ID_1}\\Scripts\\easy-finance-desktop.exe'
        ),
    )
    assert registry.values == before


def test_desktop_gui_entrypoint_runs_main_and_refreshes_existing_autostart(
    tmp_path, monkeypatch
) -> None:
    import tomllib
    from pathlib import Path

    from easy_finance.desktop import app as desktop_app

    calls: list[str] = []
    events: list[dict[str, object]] = []

    class Singleton:
        def acquire(self) -> bool:
            calls.append("mutex-acquired")
            return True

        def release(self) -> None:
            calls.append("mutex-released")

    class Root:
        pass

    class Application:
        def __init__(self, _root: Root) -> None:
            calls.append("application-created")

        def start(self) -> None:
            calls.append("application-started")

        def close(self, *, reason: str) -> None:
            calls.append(f"application-closed:{reason}")

    monkeypatch.setattr(desktop_app, "database_path", lambda: tmp_path / "finance.sqlite3")
    monkeypatch.setattr(desktop_app, "WindowsSingleton", Singleton)
    monkeypatch.setattr(
        desktop_app,
        "refresh_autostart_registration",
        lambda: calls.append("refresh"),
    )
    monkeypatch.setattr(
        desktop_app, "record_runtime_event", lambda _path, **event: events.append(event)
    )
    monkeypatch.setattr(desktop_app, "Tk", Root)
    monkeypatch.setattr(desktop_app, "DesktopApplication", Application)

    pyproject = tomllib.loads(
        Path(__file__).parents[1].joinpath("pyproject.toml").read_text(encoding="utf-8")
    )
    assert pyproject["project"]["gui-scripts"]["easy-finance-desktop"] == (
        "easy_finance.desktop.app:main"
    )
    desktop_app.main()

    assert calls == [
        "mutex-acquired",
        "refresh",
        "application-created",
        "application-started",
        "application-closed:mainloop_returned",
        "mutex-released",
    ]
    assert [event["phase"] for event in events] == ["started"]


def test_desktop_gui_entrypoint_refuses_a_second_instance(tmp_path, monkeypatch) -> None:
    from easy_finance.desktop import app as desktop_app

    events: list[dict[str, object]] = []

    class ExistingInstance:
        def acquire(self) -> bool:
            return False

        def release(self) -> None:
            pytest.fail("a duplicate instance must not release another process mutex")

    monkeypatch.setattr(desktop_app, "database_path", lambda: tmp_path / "finance.sqlite3")
    monkeypatch.setattr(desktop_app, "WindowsSingleton", ExistingInstance)
    monkeypatch.setattr(desktop_app, "Tk", lambda: pytest.fail("duplicate created a GUI root"))
    monkeypatch.setattr(
        desktop_app, "record_runtime_event", lambda _path, **event: events.append(event)
    )

    desktop_app.main()

    assert events[0]["reason"] == "duplicate_instance"
    assert len(events) == 1


def test_tunnel_receives_key_only_in_child_environment_and_reuses_ready_process(
    tmp_path,
) -> None:
    executable = tmp_path / "tunnel-client.exe"
    executable.write_bytes(b"synthetic executable marker")
    started: list[dict[str, Any]] = []
    is_ready = False

    class Process:
        def poll(self) -> None:
            return None

        def send_signal(self, _signal: int) -> None:
            pass

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def terminate(self) -> None:
            pass

        def kill(self) -> None:
            pass

    def fake_popen(args: list[str], **kwargs: Any) -> Process:
        started.append({"args": args, **kwargs})
        return Process()

    def fake_probe(path: str) -> bool:
        nonlocal is_ready
        if started:
            is_ready = True
        return is_ready

    manager = TunnelManager(
        executable=executable,
        key_provider=lambda: "synthetic-key",
        popen=fake_popen,
        probe=fake_probe,
        port_open=lambda: False,
        startup_timeout=1,
    )

    state = manager.start()

    assert state.status == "ready"
    assert started[0]["args"] == [str(executable), "run", "--profile", "easy-finance"]
    assert "synthetic-key" not in started[0]["args"]
    assert started[0]["env"]["CONTROL_PLANE_API_KEY"] == "synthetic-key"
    assert started[0]["stdout"] == subprocess.DEVNULL
    assert started[0]["stderr"] == subprocess.DEVNULL
    manager.stop()

    calls: list[int] = []
    reused = TunnelManager(
        executable=executable,
        key_provider=lambda: None,
        popen=lambda *_args, **_kwargs: calls.append(1),
        probe=lambda _path: True,
        port_open=lambda: True,
    )
    assert reused.start().reused_existing is True
    assert calls == []


def test_tunnel_timeout_and_port_conflict_fail_without_retry_or_duplicate(tmp_path) -> None:
    executable = tmp_path / "tunnel-client.exe"
    executable.touch()
    times = iter((0.0, 0.3, 0.6, 0.9, 1.2))
    starts: list[bool] = []

    class Process:
        signalled = False

        def poll(self) -> int | None:
            return 0 if self.signalled else None

        def send_signal(self, _signal: int) -> None:
            self.signalled = True

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def terminate(self) -> None:
            self.signalled = True

        def kill(self) -> None:
            pass

    process = Process()

    def fake_popen(*_args: Any, **_kwargs: Any) -> Process:
        starts.append(True)
        return process

    manager = TunnelManager(
        executable=executable,
        key_provider=lambda: "key",
        popen=fake_popen,
        probe=lambda _path: False,
        port_open=lambda: False,
        clock=lambda: next(times, 1.3),
        sleep=lambda _delay: None,
        startup_timeout=1,
    )
    assert manager.start().status == "startup_timeout"
    assert starts == [True]
    assert process.signalled is True

    conflict = TunnelManager(
        executable=executable,
        key_provider=lambda: "key",
        popen=fake_popen,
        probe=lambda _path: False,
        port_open=lambda: True,
    )
    assert conflict.start().status == "port_conflict_or_not_ready"
    assert len(starts) == 1


def test_tunnel_executable_defaults_to_current_home(tmp_path) -> None:
    assert resolve_tunnel_executable({}, home=tmp_path) == (
        tmp_path / "Documents" / "chore" / "tunnel-client.exe"
    )


def test_tunnel_executable_explicit_path_is_not_searched(tmp_path) -> None:
    configured = tmp_path / "trusted installation" / "tunnel-client.exe"
    assert resolve_tunnel_executable(
        {TUNNEL_EXECUTABLE_ENV: str(configured)}, home=tmp_path
    ) == configured
    assert resolve_tunnel_executable(
        {TUNNEL_EXECUTABLE_ENV: "tunnel-client.exe"}, home=tmp_path
    ) is None
    assert resolve_tunnel_executable(
        {TUNNEL_EXECUTABLE_ENV: str(tmp_path / "other.exe")}, home=tmp_path
    ) is None


def test_invalid_config_does_not_read_key_or_launch(monkeypatch) -> None:
    monkeypatch.setenv(TUNNEL_EXECUTABLE_ENV, "tunnel-client.exe")

    def unexpected(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("invalid configuration must not access the key or launch a process")

    manager = TunnelManager(
        key_provider=unexpected, popen=unexpected,
        probe=lambda _path: False, port_open=lambda: False,
    )
    assert manager.start().status == "executable_invalid"


def test_missing_configured_executable_does_not_fall_back(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(TUNNEL_EXECUTABLE_ENV, str(tmp_path / "tunnel-client.exe"))

    def unexpected(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("missing executable must not access the key or launch a process")

    manager = TunnelManager(
        key_provider=unexpected, popen=unexpected,
        probe=lambda _path: False, port_open=lambda: False,
    )
    assert manager.start().status == "executable_missing"


def test_child_environment_is_allowlisted() -> None:
    environment = child_environment(
        "synthetic-key",
        {
            "SYSTEMROOT": "X:\\Windows",
            "PATH": "must-not-be-inherited",
            "UNRELATED_SECRET": "must-not-be-inherited",
        },
    )
    assert environment == {
        "SYSTEMROOT": "X:\\Windows",
        "CONTROL_PLANE_API_KEY": "synthetic-key",
    }


@pytest.mark.skipif(os.name != "nt", reason="requires a real Windows named mutex")
def test_windows_named_mutex_prevents_a_second_launcher() -> None:
    from easy_finance.desktop.singleton import WindowsSingleton

    name = rf"Local\EasyFinance.Test.{uuid4()}"
    first = WindowsSingleton(name)
    second = WindowsSingleton(name)
    try:
        assert first.acquire() is True
        assert second.acquire() is False
    finally:
        first.release()
        second.release()


def test_coordinator_ttl_singleflight_rate_limit_and_local_approval(tmp_path) -> None:
    now = datetime(2026, 12, 3, 12, tzinfo=UTC).timestamp()
    coordinator = LocalSyncCoordinator(
        tmp_path / "coord.json", ttl_seconds=300, cooldown_seconds=300, clock=lambda: now
    )
    state = coordinator.status(last_sync_at=datetime.fromtimestamp(now - 301, UTC))
    assert state["refresh_due"] is True
    assert state["ttl_seconds"] == 300

    request = coordinator.request_from_mcp(locally_enabled=True)
    assert request == {
        "accepted": True,
        "state": "awaiting_local_confirmation",
        "automatic_bank_sync_enabled": True,
        "request_id": request["request_id"],
    }
    request_id = str(request["request_id"])
    assert coordinator.refresh_status(request_id)["state"] == "awaiting_local_confirmation"
    assert coordinator.begin_manual_refresh() is False
    from easy_finance.desktop.access_manager import AccessManager

    access = AccessManager(coordinator)
    access.grant()
    assert coordinator.begin_manual_refresh(
        approve_mcp_request=True, expected_access_id=access.status().grant_id,
    ) is True
    assert coordinator.begin_manual_refresh() is False
    coordinator.finish_manual_refresh(
        {
            "stop_reason": "session_expired",
            "last_error_code": "session_expired",
            "last_error_stage": "authorization",
            "last_error_message": "Bearer synthetic-secret",
        },
        failed=True,
    )
    assert coordinator.refresh_status(request_id)["state"] == "auth_required"
    final = coordinator.status(last_sync_at=None)
    assert final["manual_authorization_required"] is True
    assert final["automatic_bank_sync_enabled"] is True
    assert final["last_error_code"] == "session_expired"
    assert final["last_error_stage"] == "authorization"
    assert "last_error_message" not in final
    assert final["last_attempt_at"] is not None
    assert (
        coordinator.request_from_mcp(locally_enabled=False)["state"]
        == "local_permission_disabled"
    )
    assert coordinator.request_from_mcp(locally_enabled=True)["state"] == "rate_limited"


def test_coordinator_persists_only_allowlisted_stage_diagnostics_and_build_identity(
    tmp_path,
) -> None:
    coordinator = LocalSyncCoordinator(tmp_path / "diagnostics.json")
    assert coordinator.begin_manual_refresh()
    coordinator.finish_manual_refresh({
        "sync_lifecycle": {"authorization_state": "authenticated"},
        "stage_events": [
            {
                "name": "AUTHORIZED_UI_DETECTED",
                "timestamp": datetime.now(UTC).isoformat(),
                "result": "success",
                "reason": None,
                "secret": "must-not-persist",
            },
            {
                "name": "UNSAFE_EVENT",
                "timestamp": datetime.now(UTC).isoformat(),
                "result": "success",
                "reason": None,
            },
        ],
        "runtime_build": {
            "package_version": "0.1.0",
            "source_version": "0.1.0+source.abcd",
            "build_id": "easy-finance-abcd",
            "source_hash": "a" * 64,
            "unsafe": "must-not-persist",
        },
        "performance_timings_ms": {
            "data_normalization": 12.5,
            "sqlite_transaction": 3.25,
            "unsafe_secret": 999,
            "invalid": float("nan"),
        },
    })

    state = coordinator.status(last_sync_at=None)

    assert [event["name"] for event in state["last_sync_stage_events"]] == [
        "AUTHORIZED_UI_DETECTED"
    ]
    assert "secret" not in state["last_sync_stage_events"][0]
    assert state["last_sync_build_info"]["source_hash"] == "a" * 64
    assert "unsafe" not in state["last_sync_build_info"]
    assert state["last_sync_performance_timings_ms"] == {
        "data_normalization": 12.5,
        "sqlite_transaction": 3.25,
    }


def test_coordinator_allows_only_one_concurrent_manual_session(tmp_path) -> None:
    state_path = tmp_path / "coord.json"
    coordinator_a = LocalSyncCoordinator(state_path)
    coordinator_b = LocalSyncCoordinator(state_path)

    assert coordinator_a.begin_manual_refresh() is True
    assert coordinator_b.begin_manual_refresh() is False


def test_scheduled_refresh_atomically_requires_current_local_access(tmp_path) -> None:
    import os

    from easy_finance.desktop.sync_coordinator import _process_start_time

    monotonic_now = 100.0
    coordinator = LocalSyncCoordinator(
        tmp_path / "coord.json", clock=lambda: 1_000.0,
        monotonic_clock=lambda: monotonic_now,
    )
    coordinator.set_access_control_enabled(True)
    coordinator.set_access(
        os.getpid(), 2_000.0, "AUTHORIZED", _process_start_time(os.getpid()),
        200.0, access_id="grant-1",
    )

    assert coordinator.begin_scheduled_refresh(expected_access_id="grant-1") is True

    coordinator.finish_manual_refresh({}, failed=False)
    coordinator.set_access(
        os.getpid(), 2_000.0, "AUTHORIZED", _process_start_time(os.getpid()),
        200.0, access_id="grant-2",
    )
    assert coordinator.begin_scheduled_refresh(expected_access_id="grant-1") is False

    coordinator.set_access(
        os.getpid(), 2_000.0, "AUTHORIZED", _process_start_time(os.getpid()),
        monotonic_now, access_id="grant-2",
    )
    assert coordinator.begin_scheduled_refresh(expected_access_id="grant-2") is False


def test_mcp_approval_keeps_request_pending_when_grant_changed(tmp_path) -> None:
    coordinator = LocalSyncCoordinator(tmp_path / "coord.json")
    coordinator.set_access_control_enabled(True)
    request = coordinator.request_from_mcp(locally_enabled=True)
    assert request["accepted"] is True

    assert coordinator.begin_manual_refresh(
        approve_mcp_request=True, expected_access_id="stale-grant",
    ) is False

    state = coordinator.status(last_sync_at=None)
    assert state["pending_mcp_request"] is True
    assert state["in_progress"] is False


def test_sync_finalization_runs_even_when_resource_monitor_fails(monkeypatch, tmp_path) -> None:
    from threading import Event
    from types import SimpleNamespace

    from easy_finance.desktop import app as desktop_app

    class BrokenMonitor:
        def start(self) -> None:
            pass

        def stop(self):
            raise RuntimeError("synthetic monitor failure")

    coordinator = LocalSyncCoordinator(tmp_path / "coord.json")
    assert coordinator.begin_manual_refresh()
    app = object.__new__(desktop_app.DesktopApplication)
    app.database = tmp_path / "unused.sqlite3"
    app.coordinator = coordinator
    app._sync_result = None
    app._sync_completed = Event()
    app.access = SimpleNamespace(mark_auth_required=lambda **_kwargs: None)
    app.scheduler = SimpleNamespace(
        require_auth=lambda: None, clear_auth_required=lambda: None, clear_blocked=lambda: None
    )
    app._on_ui = lambda callback: None
    app._notify = lambda *_args, **_kwargs: None
    monkeypatch.setattr(desktop_app, "SyncResourceMonitor", BrokenMonitor)
    monkeypatch.setattr(
        "easy_finance.services.tbank_capture.capture_with_browser",
        lambda **_kwargs: {"capture_stopped": True, "stop_reason": "browser_error"},
    )

    app._run_manual_sync()

    assert coordinator.status(last_sync_at=None)["in_progress"] is False
    assert app._sync_completed.is_set()


def test_coordinator_clears_state_after_owner_process_exits(tmp_path) -> None:
    coordinator = LocalSyncCoordinator(tmp_path / "coord.json")
    coordinator.state_path.write_text(
        '{"sync_state":"running","in_progress":true,"owner_pid":99999999}',
        encoding="utf-8",
    )

    state = coordinator.status(last_sync_at=None)

    assert state["in_progress"] is False
    assert state["sync_state"] == "abandoned_after_process_exit"


def test_empty_partial_refresh_does_not_claim_data_updated() -> None:
    from easy_finance.desktop.app import DesktopApplication

    message = DesktopApplication._completion_message({
        "status": "partial", "accounts": 0, "operations_received_this_sync": 0,
        "stop_reason": "auth_required",
    })
    assert "Данные не получены" in message
    assert "частично" not in message


@pytest.mark.parametrize("code", ["auth_required", "pin_required"])
def test_coordinator_keeps_bank_authorization_diagnostics(tmp_path, code) -> None:
    coordinator = LocalSyncCoordinator(tmp_path / "state.json")
    assert coordinator.begin_manual_refresh()
    coordinator.finish_manual_refresh({
        "stop_reason": code, "last_error_code": code,
        "last_error_stage": "authorization_form_detection",
        "sync_lifecycle": {"authorization_state": "authentication_required"},
    }, failed=True)
    state = coordinator.status(last_sync_at=None)
    assert state["last_error_code"] == code
    assert state["last_error_stage"] == "authorization_form_detection"
    assert state["last_sync_lifecycle"]["authorization_state"] == "authentication_required"
    assert state["manual_authorization_required"] is True


def test_valid_empty_response_is_distinct_from_no_response() -> None:
    from easy_finance.desktop.app import DesktopApplication

    assert "частично" in DesktopApplication._completion_message({
        "status": "partial", "accounts": 0, "operations_received_this_sync": 0,
        "operations_response_received": True,
    })


def test_local_access_is_enabled_until_explicitly_disabled(tmp_path) -> None:
    from easy_finance.desktop.settings import DesktopSettings

    settings = DesktopSettings(tmp_path / "settings.json")
    assert settings.access_control_enabled() is True
    settings.set_access_control_enabled(False)
    assert settings.access_control_enabled() is False
    settings.path.write_text("{", encoding="utf-8")
    assert settings.access_control_enabled() is True
