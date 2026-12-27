import io
import json
import tarfile
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from easy_finance.desktop import mcp_connection_guard
from easy_finance.desktop import tunnel as tunnel_module
from easy_finance.desktop.mcp_connection_guard import (
    ControlPlaneObservation,
    McpConnectionGuard,
)
from easy_finance.desktop.settings import DesktopSettings
from easy_finance.desktop.sync_scheduler import AutonomousSyncScheduler


class FakeTunnel:
    def __init__(self) -> None:
        self.starts = 0
        self.stops = 0
        self.process = None

    def start(self, *, cancel=None):
        self.starts += 1
        return SimpleNamespace(status="ready", ready=True, reused_existing=False)

    def stop_for_region(self):
        self.stops += 1
        return True

    def stop(self):
        self.stops += 1
        return True

    def current_instance_matches(self, _started):
        return True

    def stop_orphaned_profile(self):
        return False

    def port_open(self):
        return True


def successful_poll() -> ControlPlaneObservation:
    return ControlPlaneObservation(
        runtime_started_epoch=100, last_success_epoch=100,
        component_status="ok", component_state="polling", consecutive_failures=0,
        last_attempt_epoch=100, snapshot_epoch=100, schema_version=1,
    )


def test_regional_block_persists_and_does_not_stop_scheduler(tmp_path: Path) -> None:
    tunnel = FakeTunnel()
    runs = []
    scheduler = AutonomousSyncScheduler(
        sync_action=lambda: runs.append(True) or True,
        access_allowed=lambda: True, interval_seconds=60, clock=lambda: 100,
    )
    state = tmp_path / "guard.json"
    guard = McpConnectionGuard(tunnel, state, enabled=lambda: True,
                               inspect=lambda: ControlPlaneObservation(403, True, None))
    guard.check()
    assert guard.blocked and tunnel.stops == 1
    scheduler.run_due(now=160)
    assert runs == [True]
    restored = McpConnectionGuard(tunnel, state, enabled=lambda: True,
                                  inspect=lambda: ControlPlaneObservation(403, True, None))
    restored.start()
    assert restored.blocked and tunnel.starts == 0


def test_manual_retry_requires_fresh_control_plane_success(tmp_path: Path) -> None:
    tunnel = FakeTunnel()
    observation = ControlPlaneObservation(403, True, None)
    guard = McpConnectionGuard(tunnel, tmp_path / "guard.json", enabled=lambda: True,
                               inspect=lambda: observation, clock=lambda: 100.0)
    guard.check()
    assert not guard.retry(timeout=0)
    assert tunnel.starts == 1 and guard.blocked
    observation = ControlPlaneObservation(403, True, 101.0)
    assert not guard.retry(timeout=0) and guard.blocked
    observation = successful_poll()
    assert guard.retry(timeout=0)
    assert tunnel.starts == 3 and not guard.blocked


def test_retry_rejects_stale_unknown_and_foreign_poll(tmp_path: Path) -> None:
    tunnel = FakeTunnel()
    observation = ControlPlaneObservation(403, True, None)
    guard = McpConnectionGuard(tunnel, tmp_path / "guard.json", enabled=lambda: True,
                               inspect=lambda: observation, clock=lambda: 100.0)
    guard.check()
    for candidate in (
        ControlPlaneObservation(200, False, 99, 100.5),
        ControlPlaneObservation(None, False, 101, 100.5),
        ControlPlaneObservation(403, True, 101, 100.5),
        ControlPlaneObservation(200, False, 101, 90),
        replace(successful_poll(), last_success_epoch=99),
        replace(successful_poll(), http_status=403, regional=True),
        replace(successful_poll(), component_status="unknown"),
        replace(successful_poll(), consecutive_failures=1),
        replace(successful_poll(), failure_category="http_error"),
        replace(successful_poll(), snapshot_epoch=89),
        replace(successful_poll(), schema_version=2),
    ):
        observation = candidate
        assert not guard.retry(timeout=0)
        assert guard.blocked
    tunnel.current_instance_matches = lambda _started: False
    observation = successful_poll()
    assert not guard.retry(timeout=0)


def test_schema_v1_success_without_http_status(monkeypatch, tmp_path: Path) -> None:
    health = {
        "schema_version": 1,
        "snapshot_at": "1970-01-01T00:01:40Z",
        "runtime": {"started_at": "1970-01-01T00:01:40Z"},
        "components": {"control-plane": {
            "status": "ok", "state": "polling",
            "details": {
                "last_attempt": "1970-01-01T00:01:40Z",
                "last_success": "1970-01-01T00:01:40Z",
                "consecutive_failures": 0, "http_status": None,
            },
        }},
    }
    monkeypatch.setattr(mcp_connection_guard, "_local_get", lambda *_: json.dumps(health).encode())
    observation = mcp_connection_guard.inspect_control_plane()
    assert observation.successful_poll_since(100, 100)
    tunnel = FakeTunnel()
    guard = McpConnectionGuard(
        tunnel, tmp_path / "guard.json", enabled=lambda: True,
        inspect=lambda: observation, clock=lambda: 100,
    )
    guard._save(True)
    assert guard.retry(timeout=0) and not guard.blocked
    del health["components"]["control-plane"]["details"]["http_status"]
    assert mcp_connection_guard.inspect_control_plane().successful_poll_since(100, 100)
    health["components"]["control-plane"]["status"] = "unknown"
    assert not mcp_connection_guard.inspect_control_plane().successful_poll_since(100, 100)


def test_failed_stop_can_recover_by_observing_owned_child(tmp_path: Path) -> None:
    tunnel = FakeTunnel()
    tunnel.process = SimpleNamespace(poll=lambda: None)
    observation = replace(
        successful_poll(), runtime_started_epoch=90, last_success_epoch=100,
    )
    guard = McpConnectionGuard(
        tunnel, tmp_path / "guard.json", enabled=lambda: True,
        inspect=lambda: observation, clock=lambda: 100,
    )
    guard._save(True)
    guard.stop_failed = True
    assert guard.retry(timeout=0)
    assert not guard.blocked and not guard.stop_failed
    assert tunnel.starts == 0 and tunnel.stops == 0


def test_monitor_recovers_after_network_returns_without_desktop_restart(tmp_path: Path) -> None:
    tunnel = FakeTunnel()
    now = [100.0]
    observation = ControlPlaneObservation(403, True, last_attempt_epoch=100)
    guard = McpConnectionGuard(
        tunnel, tmp_path / "guard.json", enabled=lambda: True,
        inspect=lambda: observation, clock=lambda: now[0],
    )
    guard.check()
    assert guard.blocked
    guard.stop_failed = True
    now[0] = 110
    observation = replace(successful_poll(), last_success_epoch=99, snapshot_epoch=110)
    guard.check()
    assert guard.blocked
    tunnel.current_instance_matches = lambda _started: False
    observation = replace(successful_poll(), last_success_epoch=110,
                          last_attempt_epoch=110, snapshot_epoch=110)
    guard.check()
    assert guard.blocked
    tunnel.current_instance_matches = lambda _started: True
    guard.check()
    assert not guard.blocked and not guard.stop_failed
    assert guard.external_status == "available"
    assert tunnel.starts == 0 and tunnel.stops == 1
    assert json.loads(guard.path.read_text())["reason"] is None


def test_retry_waits_past_previous_instance_rejection(tmp_path: Path, monkeypatch) -> None:
    tunnel = FakeTunnel()
    now = [100.0]
    stale = ControlPlaneObservation(
        403, True, runtime_started_epoch=90, last_attempt_epoch=99,
    )
    guard = McpConnectionGuard(
        tunnel, tmp_path / "guard.json", enabled=lambda: True,
        inspect=lambda: stale if now[0] == 100 else replace(
            successful_poll(), runtime_started_epoch=100, last_success_epoch=now[0],
            last_attempt_epoch=now[0], snapshot_epoch=now[0],
        ),
        clock=lambda: now[0],
    )
    guard._save(True)

    def advance(_seconds):
        now[0] += 1
        return False

    monkeypatch.setattr(guard._cancel, "wait", advance)
    assert guard.retry(timeout=5)
    assert tunnel.starts == 1 and tunnel.stops == 0 and not guard.blocked


def test_reconnect_without_guard_restarts_only_owned_tunnel(tmp_path: Path) -> None:
    tunnel = FakeTunnel()
    tunnel.owns_live_process = lambda: True
    observation = successful_poll()
    guard = McpConnectionGuard(
        tunnel, tmp_path / "guard.json", enabled=lambda: False,
        inspect=lambda: observation, clock=lambda: 100,
    )
    assert not guard.blocked
    assert guard.retry(reconnect=True, timeout=0)
    assert tunnel.starts == 1 and tunnel.stops == 1


def test_reconnect_refuses_unowned_tunnel(tmp_path: Path) -> None:
    tunnel = FakeTunnel()
    tunnel.owns_live_process = lambda: False
    guard = McpConnectionGuard(tunnel, tmp_path / "guard.json", enabled=lambda: False)
    assert not guard.retry(reconnect=True, timeout=0)
    assert guard.last_retry_reason == "tunnel_not_owned"
    assert tunnel.starts == 0 and tunnel.stops == 0


def test_orphan_listener_requires_matching_profile_executable_and_missing_parent(
    tmp_path: Path, monkeypatch,
) -> None:
    executable = tmp_path / "tunnel-client.exe"
    manager = tunnel_module.TunnelManager(executable=executable, key_provider=lambda: None)
    calls = []

    class Process:
        def create_time(self):
            return 100

        def exe(self):
            return str(executable)

        def cmdline(self):
            return [str(executable), "run", "--profile", "easy-finance"]

        def ppid(self):
            return 456

        def is_running(self):
            return True

        def terminate(self):
            calls.append("terminate")

        def wait(self, timeout):
            calls.append("wait")

    process = Process()
    listener = SimpleNamespace(
        pid=123, status=tunnel_module.psutil.CONN_LISTEN,
        laddr=SimpleNamespace(ip="127.0.0.1", port=8080),
    )
    monkeypatch.setattr(tunnel_module.psutil, "net_connections", lambda **_: [listener])
    parent_exists = True

    def lookup(pid):
        if pid == 123:
            return process
        if parent_exists:
            return SimpleNamespace(create_time=lambda: 90)
        raise tunnel_module.psutil.NoSuchProcess(pid)

    monkeypatch.setattr(tunnel_module.psutil, "Process", lookup)
    monkeypatch.setattr(manager, "_port_open", lambda: False)
    assert not manager.stop_orphaned_profile()
    parent_exists = False
    process.cmdline = lambda: [str(executable), "run", "--profile", "other"]
    assert not manager.stop_orphaned_profile()
    process.cmdline = lambda: [str(executable), "run", "--profile", "easy-finance"]
    process.exe = lambda: str(tmp_path / "other.exe")
    assert not manager.stop_orphaned_profile()
    process.exe = lambda: str(executable)
    assert manager.stop_orphaned_profile()
    assert calls == ["terminate", "wait"]


def test_reconnect_requires_fresh_owned_poll(tmp_path: Path) -> None:
    tunnel = FakeTunnel()
    tunnel.owns_live_process = lambda: True
    observation = replace(successful_poll(), last_success_epoch=99)
    guard = McpConnectionGuard(
        tunnel, tmp_path / "guard.json", enabled=lambda: False,
        inspect=lambda: observation, clock=lambda: 100,
    )
    assert not guard.retry(reconnect=True, timeout=0)
    assert guard.last_retry_reason == "control_plane_poll_timeout"
    assert tunnel.starts == 1 and tunnel.stops == 2
    assert not guard.blocked


def test_orphan_reconnect_preserves_local_access_and_telegram(tmp_path: Path) -> None:
    from easy_finance.desktop.sync_coordinator import LocalSyncCoordinator

    coordinator = LocalSyncCoordinator(tmp_path / "state.json")
    coordinator.set_access(123, None, "AUTHORIZED", 1.0, indefinite=True, access_id="synthetic")
    settings = DesktopSettings(tmp_path / "settings.json")
    settings.set_telegram_enabled(True)
    settings.set_telegram_owner_binding(7, 70)
    before = [path.read_bytes() for path in (coordinator.state_path, settings.path)]
    tunnel = FakeTunnel()
    tunnel.owns_live_process = lambda: False
    tunnel.stop_orphaned_profile = lambda: True
    guard = McpConnectionGuard(
        tunnel, tmp_path / "guard.json", enabled=lambda: False,
        inspect=successful_poll, clock=lambda: 100,
    )
    assert guard.retry(reconnect=True, timeout=0)
    assert before == [path.read_bytes() for path in (coordinator.state_path, settings.path)]


def test_failed_stop_never_stops_or_unblocks_foreign_or_stale_child(tmp_path: Path) -> None:
    tunnel = FakeTunnel()
    tunnel.process = SimpleNamespace(poll=lambda: None)
    observation = replace(successful_poll(), runtime_started_epoch=90, last_success_epoch=99)
    guard = McpConnectionGuard(
        tunnel, tmp_path / "guard.json", enabled=lambda: True,
        inspect=lambda: observation, clock=lambda: 100,
    )
    guard._save(True)
    guard.stop_failed = True
    assert not guard.retry(timeout=0)
    observation = replace(observation, last_success_epoch=100, http_status=403, regional=True)
    assert not guard.retry(timeout=0)
    tunnel.current_instance_matches = lambda _started: False
    observation = replace(successful_poll(), runtime_started_epoch=90)
    assert not guard.retry(timeout=0)
    assert guard.blocked and guard.stop_failed
    assert tunnel.starts == 0 and tunnel.stops == 0


def test_region_stop_never_terminates_preexisting_matching_profile(tmp_path: Path) -> None:
    manager = tunnel_module.TunnelManager(
        executable=tmp_path / "tunnel-client.exe", key_provider=lambda: None,
        port_open=lambda: True,
    )
    assert not manager.stop_for_region()


def test_windowless_owned_child_stop_uses_process_handle(tmp_path: Path, monkeypatch) -> None:
    class Child:
        exited = False

        def poll(self):
            return 0 if self.exited else None

        def terminate(self):
            self.exited = True

        def wait(self, timeout):
            return self.poll()

    manager = tunnel_module.TunnelManager(
        executable=tmp_path / "tunnel-client.exe", key_provider=lambda: None,
        port_open=lambda: False,
    )
    child = Child()
    manager._process = child
    manager._owns_process = True
    monkeypatch.setattr(tunnel_module, "os", SimpleNamespace(name="nt"))
    assert manager.stop_for_region()
    assert child.exited and manager.process is None


def test_shutdown_cancels_retry_without_unblocking(tmp_path: Path) -> None:
    tunnel = FakeTunnel()
    entered = threading.Event()
    release = threading.Event()
    def inspect():
        if tunnel.starts:
            entered.set()
            release.wait(2)
            return ControlPlaneObservation(200, False, 101, 100.5)
        return ControlPlaneObservation(403, True, None)
    guard = McpConnectionGuard(tunnel, tmp_path / "guard.json", enabled=lambda: True,
                               inspect=inspect, clock=lambda: 100.0)
    guard.check()
    results = []
    worker = threading.Thread(target=lambda: results.append(guard.retry(timeout=0)))
    worker.start()
    assert entered.wait(2)
    assert not guard.check()
    guard.closing.set()
    release.set()
    worker.join(2)
    assert results == [False] and guard.blocked
    guard.close()


def test_region_stop_never_terminates_foreign_listener(tmp_path: Path, monkeypatch) -> None:
    executable = tmp_path / "tunnel-client.exe"
    terminated = []
    foreign = SimpleNamespace(
        exe=lambda: str(executable),
        cmdline=lambda: [str(executable), "run", "--profile", "other-profile"],
        terminate=lambda: terminated.append(True),
    )
    monkeypatch.setattr(tunnel_module.psutil, "process_iter", lambda: [foreign])
    manager = tunnel_module.TunnelManager(
        executable=executable, key_provider=lambda: None, port_open=lambda: True,
    )
    assert not manager.stop_for_region()
    assert manager.stop()
    assert not terminated


def test_restart_does_not_start_after_failed_stop(tmp_path: Path) -> None:
    tunnel = FakeTunnel()
    tunnel.stop = lambda: False
    guard = McpConnectionGuard(tunnel, tmp_path / "guard.json", enabled=lambda: True)
    assert guard.restart().status == "stop_failed"
    assert guard.stop_failed and tunnel.starts == 0


def test_current_instance_requires_owned_listener_and_fresh_runtime(
    tmp_path: Path, monkeypatch,
) -> None:
    manager = tunnel_module.TunnelManager(
        executable=tmp_path / "tunnel-client.exe", key_provider=lambda: None,
    )
    manager._process = SimpleNamespace(pid=123, poll=lambda: None)
    manager._owns_process = True
    listener = SimpleNamespace(
        status=tunnel_module.psutil.CONN_LISTEN,
        laddr=SimpleNamespace(ip="127.0.0.1", port=manager.port),
    )
    process = SimpleNamespace(create_time=lambda: 100.0, net_connections=lambda **_: [listener])
    monkeypatch.setattr(tunnel_module.psutil, "Process", lambda _pid: process)
    assert manager.current_instance_matches(101)
    assert not manager.current_instance_matches(90)
    listener.laddr.port += 1
    assert not manager.current_instance_matches(101)
    manager._owns_process = False
    assert not manager.current_instance_matches(101)


def test_disabled_guard_and_429_do_not_block(tmp_path: Path) -> None:
    tunnel = FakeTunnel()
    enabled = False
    observation = ControlPlaneObservation(403, True, None)
    guard = McpConnectionGuard(tunnel, tmp_path / "guard.json", enabled=lambda: enabled,
                               inspect=lambda: observation)
    guard.check()
    guard.start()
    assert not guard.blocked and tunnel.stops == 0 and tunnel.starts == 1
    enabled = True
    observation = ControlPlaneObservation(429, False, None)
    guard.check()
    assert not guard.blocked and tunnel.stops == 0
    assert guard.external_status == "rate_limited"


def test_region_setting_defaults_on_and_survives_other_settings(tmp_path: Path) -> None:
    settings = DesktopSettings(tmp_path / "settings.json")
    assert settings.suspend_mcp_on_region_rejection()
    settings._set_values(suspend_mcp_on_region_rejection=False)
    settings.set_telegram_enabled(True)
    assert not DesktopSettings(settings.path).suspend_mcp_on_region_rejection()


def test_control_plane_requires_matching_structured_regional_error(monkeypatch) -> None:
    health = {"components": {"control-plane": {"details": {
        "http_status": 403, "last_attempt": "2026-12-20T11:46:40Z",
    }}}}
    row = {"time": "2026-12-20T14:46:40+03:00", "attrs": {
        "component": "controlplane", "status_code": 403,
        "error_code": "unsupported_country_region_territory",
    }}

    def archive() -> bytes:
        payload = json.dumps(row).encode() + b"\n"
        result = io.BytesIO()
        with tarfile.open(fileobj=result, mode="w:gz") as tar:
            item = tarfile.TarInfo("tunnel-client.logs.ndjson")
            item.size = len(payload)
            tar.addfile(item, io.BytesIO(payload))
        return result.getvalue()

    monkeypatch.setattr(mcp_connection_guard, "_local_get", lambda path, _limit: (
        json.dumps(health).encode() if path.startswith("/health?") else archive()
    ))
    assert mcp_connection_guard.inspect_control_plane().regional
    row["attrs"]["error_code"] = "other_forbidden"
    assert not mcp_connection_guard.inspect_control_plane().regional
    health["components"]["control-plane"]["details"]["http_status"] = 429
    assert not mcp_connection_guard.inspect_control_plane().regional


def test_oversized_expanded_archive_is_rejected(monkeypatch) -> None:
    payload = json.dumps({"time": "2026-12-20T11:46:40Z", "attrs": {
        "component": "controlplane", "status_code": 403,
        "error_code": "unsupported_country_region_territory",
    }}).encode() + b"\n"
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        for name, content in (("logs.ndjson", payload), ("padding", b"x" * (9 * 1024 * 1024))):
            member = tarfile.TarInfo(name)
            member.size = len(content)
            tar.addfile(member, io.BytesIO(content))
    health = {"components": {"control-plane": {"details": {
        "http_status": 403, "last_attempt": "2026-12-20T11:46:40Z",
    }}}}
    monkeypatch.setattr(mcp_connection_guard, "_local_get", lambda path, _limit: (
        json.dumps(health).encode() if path.startswith("/health?") else data.getvalue()
    ))
    assert not mcp_connection_guard.inspect_control_plane().regional
