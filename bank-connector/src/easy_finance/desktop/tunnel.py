"""Windowless tunnel-client process lifecycle and loopback-only health checks."""

from __future__ import annotations

import http.client
import os
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import psutil

TUNNEL_EXECUTABLE_ENV = "EASY_FINANCE_TUNNEL_EXECUTABLE"
TUNNEL_PROFILE = "easy-finance"
TUNNEL_ADMIN_HOST = "127.0.0.1"
TUNNEL_ADMIN_PORT = 8080
STARTUP_TIMEOUT_SECONDS = 30
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)


def resolve_tunnel_executable(
    environ: Mapping[str, str] | None = None, *, home: Path | None = None,
) -> Path | None:
    """Resolve a local, explicitly configured executable; never search PATH or cwd."""
    source = os.environ if environ is None else environ
    configured = source.get(TUNNEL_EXECUTABLE_ENV, "").strip()
    if configured:
        candidate = Path(configured)
    else:
        candidate = (home if home is not None else Path.home()) / (
            "Documents/chore/tunnel-client.exe"
        )
    # A bad explicit setting must not silently launch a different binary.
    if (
        not candidate.is_absolute()
        or candidate.name.casefold() != "tunnel-client.exe"
        or str(candidate).startswith(("\\\\", "//"))
        or "\x00" in str(candidate)
    ):
        return None
    return candidate


@dataclass(frozen=True)
class TunnelState:
    status: str
    health_ok: bool
    ready: bool
    reused_existing: bool = False


def probe_tunnel_path(
    path: str,
    *,
    host: str = TUNNEL_ADMIN_HOST,
    port: int = TUNNEL_ADMIN_PORT,
    timeout: float = 1.0,
) -> bool:
    """GET one fixed local path; HTTP redirects are not followed."""
    if host != "127.0.0.1" or path not in {"/healthz", "/readyz"}:
        return False
    connection = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        connection.request("GET", path, headers={"Connection": "close"})
        response = connection.getresponse()
        return response.status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def loopback_port_open(host: str = TUNNEL_ADMIN_HOST, port: int = TUNNEL_ADMIN_PORT) -> bool:
    if host != "127.0.0.1":
        return False
    try:
        with socket.create_connection((host, port), timeout=0.2):
            return True
    except OSError:
        return False


def child_environment(api_key: str, environ: dict[str, str] | None = None) -> dict[str, str]:
    """Build a minimal environment; only the tunnel child receives the API key."""
    source = os.environ if environ is None else environ
    allowed = (
        "SYSTEMROOT", "WINDIR", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP",
        "EASY_FINANCE_DATA_DIR", "EASY_FINANCE_DB_PATH",
    )
    environment = {name: source[name] for name in allowed if name in source}
    environment["CONTROL_PLANE_API_KEY"] = api_key
    return environment


class TunnelManager:
    def __init__(
        self,
        *,
        executable: Path | None = None,
        profile: str = TUNNEL_PROFILE,
        port: int = TUNNEL_ADMIN_PORT,
        key_provider: Callable[[], str | None],
        popen: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
        probe: Callable[[str], bool] | None = None,
        port_open: Callable[[], bool] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        startup_timeout: float = STARTUP_TIMEOUT_SECONDS,
    ) -> None:
        self.executable = executable if executable is not None else resolve_tunnel_executable()
        self.profile = profile
        self.port = port
        self._key_provider = key_provider
        self._popen = popen
        self._probe = probe or (
            lambda path: probe_tunnel_path(path, port=self.port)
        )
        self._port_open = port_open or (lambda: loopback_port_open(port=self.port))
        self._sleep = sleep
        self._clock = clock
        self._startup_timeout = startup_timeout
        self._process: subprocess.Popen[bytes] | None = None
        self._owns_process = False

    def check_health(self) -> TunnelState:
        health_ok = self._probe("/healthz")
        ready = self._probe("/readyz")
        status = "ready" if health_ok and ready else "not_ready"
        return TunnelState(status, health_ok, ready, reused_existing=self._process is None)

    @property
    def process(self) -> subprocess.Popen[bytes] | None:
        return self._process

    def owns_live_process(self) -> bool:
        return self._owns_process and self._process is not None and self._process.poll() is None

    def port_open(self) -> bool:
        return self._port_open()

    def orphaned_profile_listener(self) -> psutil.Process | None:
        """Find a unique orphan of the configured Tunnel executable and profile."""
        if (
            self.profile != TUNNEL_PROFILE or self.executable is None
            or not self.executable.is_absolute()
        ):
            return None
        try:
            listeners = {
                connection.pid
                for connection in psutil.net_connections(kind="tcp")
                if connection.status == psutil.CONN_LISTEN and connection.laddr
                and connection.laddr.ip == TUNNEL_ADMIN_HOST and connection.laddr.port == self.port
            }
            if len(listeners) != 1 or None in listeners:
                return None
            pid = next(iter(listeners))
            if pid is None:
                return None
            process = psutil.Process(pid)
            created = process.create_time()
            if (
                Path(process.exe()).resolve() != self.executable.resolve()
                or process.cmdline()[1:] != ["run", "--profile", self.profile]
            ):
                return None
            parent_pid = process.ppid()
            if parent_pid <= 0:
                return None
            try:
                parent = psutil.Process(parent_pid)
                if parent.create_time() <= created:
                    return None
            except psutil.NoSuchProcess:
                pass
            # psutil checks PID reuse when signaling a Process object.
            if not process.is_running() or process.create_time() != created:
                return None
            return process
        except (OSError, psutil.Error):
            return None

    def stop_orphaned_profile(self) -> bool:
        """Stop a verified orphan once, with a bounded wait."""
        process = self.orphaned_profile_listener()
        if process is None:
            return False
        try:
            process.terminate()
            process.wait(timeout=5)
            return not self._port_open()
        except (OSError, psutil.Error):
            return False

    def start(self, *, cancel: threading.Event | None = None) -> TunnelState:
        if cancel is not None and cancel.is_set():
            return TunnelState("stopped", False, False)
        health_ok = self._probe("/healthz")
        ready = self._probe("/readyz")
        if health_ok and ready:
            if self._owns_process and self._process is not None:
                if self._process.poll() is None:
                    return TunnelState("ready", True, True)
                self._process = None
            self._owns_process = False
            return TunnelState("ready", True, True, reused_existing=True)
        if self._port_open():
            return TunnelState("port_conflict_or_not_ready", health_ok, ready)
        executable = self.executable
        if executable is None:
            return TunnelState("executable_invalid", False, False)
        if not executable.is_absolute() or not executable.is_file():
            return TunnelState("executable_missing", False, False)
        api_key = self._key_provider()
        if not api_key:
            return TunnelState("api_key_required", False, False)

        self._process = self._popen(
            [str(executable), "run", "--profile", self.profile],
            cwd=str(executable.parent),
            env=child_environment(api_key),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
            close_fds=True,
        )
        self._owns_process = True
        deadline = self._clock() + self._startup_timeout
        while self._clock() < deadline:
            if cancel is not None and cancel.is_set():
                self.stop()
                return TunnelState("stopped", False, False)
            if self._process.poll() is not None:
                self._process = None
                self._owns_process = False
                return TunnelState("process_exited", False, False)
            health_ok = self._probe("/healthz")
            ready = self._probe("/readyz")
            if health_ok and ready:
                return TunnelState("ready", True, True)
            self._sleep(0.25)
        self.stop()
        return TunnelState("startup_timeout", health_ok, ready)

    def open_local_panel(self, opener: Callable[[str], bool]) -> bool:
        parsed = urlsplit(f"http://{TUNNEL_ADMIN_HOST}:{self.port}/ui")
        if parsed.hostname != "127.0.0.1" or parsed.scheme != "http":
            return False
        return opener(parsed.geturl())

    def current_instance_matches(self, runtime_started: float) -> bool:
        """Bind the health snapshot to the child we started and its listening socket."""
        child = self._process
        if not self._owns_process or child is None or child.poll() is not None:
            return False
        try:
            process = psutil.Process(child.pid)
            created = process.create_time()
            if not created - 1 <= runtime_started <= created + 10:
                return False
            return any(
                c.status == psutil.CONN_LISTEN and c.laddr
                and c.laddr.ip == TUNNEL_ADMIN_HOST and c.laddr.port == self.port
                for c in process.net_connections(kind="tcp")
            ) and child.poll() is None
        except (OSError, psutil.Error):
            return False

    def stop_for_region(self) -> bool:
        """Stop only a child started by this manager. Never terminate a reused listener."""
        return self.stop() and not self._port_open()

    def stop(self, timeout: float = 5.0) -> bool:
        process = self._process
        if not self._owns_process or process is None:
            return True
        try:
            if process.poll() is None:
                # The windowless Desktop and child do not share a console.
                process.terminate()
                try:
                    process.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    try:
                        process.wait(timeout=timeout)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=timeout)
        except (OSError, subprocess.TimeoutExpired):
            return False
        if process.poll() is not None:
            self._process = None
            self._owns_process = False
            return True
        return False
