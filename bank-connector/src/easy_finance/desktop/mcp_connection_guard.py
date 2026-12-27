"""Suspend the local Tunnel on an explicit regional rejection from the control plane."""

from __future__ import annotations

import gzip
import http.client
import io
import json
import os
import tarfile
import threading
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from easy_finance.desktop.tunnel import TunnelManager, TunnelState

REGION_REASON = "unsupported_country_region_territory"
MAX_EXPANDED_LOG_BYTES = 8 * 1024 * 1024
MAX_POLL_EVIDENCE_AGE_SECONDS = 120
REGION_MESSAGE = "MCP отключён. Проверьте VPN и переподключите MCP"
AUTO_RECOVERY_DELAY_SECONDS = 30 * 60


@dataclass(frozen=True)
class ControlPlaneObservation:
    http_status: int | None = None
    regional: bool = False
    last_success_epoch: float | None = None
    runtime_started_epoch: float | None = None
    component_status: str | None = None
    component_state: str | None = None
    consecutive_failures: int | None = None
    failure_category: str | None = None
    last_attempt_epoch: float | None = None
    snapshot_epoch: float | None = None
    schema_version: int | None = None

    def successful_poll_since(self, since: float, now: float, *, existing: bool = False) -> bool:
        """Validate schema v1 poll evidence, including omitted HTTP status on success."""
        started = self.runtime_started_epoch
        success = self.last_success_epoch
        attempt = self.last_attempt_epoch
        snapshot = self.snapshot_epoch
        return (
            self.schema_version == 1
            and self.component_status == "ok"
            and self.component_state in {"idle", "polling", "backpressured"}
            and type(self.consecutive_failures) is int and self.consecutive_failures == 0
            and self.failure_category in (None, "")
            and (self.http_status is None or 200 <= self.http_status < 300)
            and not self.regional
            and started is not None and (existing or started >= since)
            and success is not None and success >= max(started, since)
            and snapshot is not None and 0 <= now - snapshot <= 10
            and attempt is not None and started <= attempt <= snapshot
            and success <= snapshot and 0 <= snapshot - success <= MAX_POLL_EVIDENCE_AGE_SECONDS
        )


def _expanded_logs(archive: bytes) -> bytes:
    """Bound the entire decompressed tar, including non-log members and headers."""
    with gzip.GzipFile(fileobj=io.BytesIO(archive)) as compressed:
        expanded = compressed.read(MAX_EXPANDED_LOG_BYTES + 1)
    return expanded if len(expanded) <= MAX_EXPANDED_LOG_BYTES else b""


def _local_get(path: str, limit: int) -> bytes:
    connection = http.client.HTTPConnection("127.0.0.1", 8080, timeout=2)
    try:
        connection.request("GET", path, headers={"Connection": "close"})
        response = connection.getresponse()
        if response.status != 200:
            return b""
        body = response.read(limit + 1)
        return body if len(body) <= limit else b""
    finally:
        connection.close()


def _epoch(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except ValueError:
        return None


def inspect_control_plane() -> ControlPlaneObservation:
    """Read loopback diagnostics only. A bare 403 is insufficient to suspend."""
    try:
        health = json.loads(_local_get("/health?details=true", 128 * 1024))
        component = health["components"]["control-plane"]
        details = component["details"]
        status = details.get("http_status")
        success = _epoch(details.get("last_success"))
        runtime_started = _epoch(health.get("runtime", {}).get("started_at"))
        attempt = _epoch(details.get("last_attempt"))
        regional = False
        if status == 403 and attempt is not None:
            archive = _local_get("/api/logs/export?minutes=1", 4 * 1024 * 1024)
            expanded = _expanded_logs(archive)
            if not expanded:
                return ControlPlaneObservation()
            with tarfile.open(fileobj=io.BytesIO(expanded), mode="r:") as logs:
                for index, member in enumerate(logs):
                    if index >= 32 or member.size > MAX_EXPANDED_LOG_BYTES:
                        return ControlPlaneObservation()
                    if not member.name.endswith("logs.ndjson"):
                        continue
                    stream = logs.extractfile(member)
                    if stream is None:
                        continue
                    while line := stream.readline(65537):
                        if len(line) > 65536:
                            return ControlPlaneObservation()
                        try:
                            row = json.loads(line)
                            attrs = row.get("attrs", {})
                            observed = _epoch(row.get("time"))
                            if (
                                isinstance(attrs, dict)
                                and attrs.get("component") == "controlplane"
                                and str(attrs.get("status_code")) == "403"
                                and attrs.get("error_code") == REGION_REASON
                                and observed is not None
                                and abs(observed - attempt) <= 60
                            ):
                                regional = True
                        except (ValueError, AttributeError):
                            continue
        failures = details.get("consecutive_failures")
        category = details.get("failure_category")
        schema = health.get("schema_version")
        # A malformed status must never be treated as the omitted success status.
        if status is not None and (type(status) is not int):
            return ControlPlaneObservation()
        return ControlPlaneObservation(
            status, regional, success, runtime_started,
            component.get("status"), component.get("state"),
            failures if type(failures) is int else None,
            category if isinstance(category, str) or category is None else "invalid",
            attempt, _epoch(health.get("snapshot_at")),
            schema if type(schema) is int else None,
        )
    except (
        OSError, EOFError, ValueError, KeyError, TypeError, AttributeError,
        tarfile.TarError, zlib.error, http.client.HTTPException,
    ):
        return ControlPlaneObservation()


class McpConnectionGuard:
    """Only an explicit regional rejection persists a block. Retries are user initiated."""

    def __init__(
        self,
        tunnel: TunnelManager,
        state_path: Path,
        *,
        enabled: Callable[[], bool],
        inspect: Callable[[], ControlPlaneObservation] = inspect_control_plane,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.tunnel = tunnel
        self.path = state_path
        self.enabled = enabled
        self.inspect = inspect
        self.clock = clock
        self._lock = threading.Lock()
        self.closing = threading.Event()
        self._cancel = threading.Event()
        self.stop_failed = False
        self.last_retry_reason = "connection_check_failed"
        self._blocked_since = self.clock()
        self._auto_recovery_attempted = False
        self.last_observation = ControlPlaneObservation()
        try:
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self._blocked = isinstance(saved, dict) and saved.get("reason") == REGION_REASON
            if self._blocked:
                since = saved.get("blocked_since")
                if isinstance(since, (int, float)) and 0 < since <= self.clock():
                    self._blocked_since = since
                self._auto_recovery_attempted = saved.get("auto_recovery_attempted") is True
        except (OSError, ValueError):
            self._blocked = False

    @property
    def blocked(self) -> bool:
        return self._blocked and self.enabled()

    @property
    def external_status(self) -> str:
        if self.blocked:
            return "region_blocked"
        code = self.last_observation.http_status
        if code == 429:
            return "rate_limited"
        if code == 403:
            return "forbidden"
        observation = self.last_observation
        if observation.consecutive_failures is not None and observation.consecutive_failures > 0:
            return "disconnected"
        if observation.runtime_started_epoch is not None and observation.successful_poll_since(
            observation.runtime_started_epoch, self.clock()
        ):
            return "available"
        return "unknown"

    def _save(self, blocked: bool) -> None:
        self._blocked = blocked
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_suffix(self.path.suffix + ".tmp")
            temp.write_text(json.dumps({
                "reason": REGION_REASON if blocked else None,
                "blocked_since": self._blocked_since if blocked else None,
                "auto_recovery_attempted": self._auto_recovery_attempted if blocked else False,
            }), "utf-8")
            os.replace(temp, self.path)
        except OSError:
            # Keep the in-memory block even when persistence is unavailable.
            pass

    def start(self) -> TunnelState:
        with self._lock:
            if self.closing.is_set() or self._cancel.is_set():
                return TunnelState("stopped", False, False)
            if self.blocked:
                self.stop_failed = not self.tunnel.stop_for_region()
                return TunnelState("region_blocked", False, False)
            return self.tunnel.start(cancel=self._cancel)

    def check(self) -> bool:
        """Return true on a new block. Never wait behind a manual connection attempt."""
        if not self._lock.acquire(blocking=False):
            return False
        try:
            if self.closing.is_set() or self._cancel.is_set():
                return False
            observation = self.inspect()
            if self.closing.is_set() or self._cancel.is_set():
                return False
            self.last_observation = observation
            if self.blocked and observation.runtime_started_epoch is not None:
                if (
                    observation.successful_poll_since(
                        self._blocked_since, self.clock(), existing=True,
                    )
                    and self.tunnel.current_instance_matches(observation.runtime_started_epoch)
                ):
                    if self.blocked:
                        self._save(False)
                    self.stop_failed = False
                    return False
            if self.enabled() and observation.http_status == 403 and observation.regional:
                if self.blocked:
                    if observation.last_attempt_epoch is not None:
                        self._blocked_since = max(
                            self._blocked_since, observation.last_attempt_epoch,
                        )
                    if self.stop_failed:
                        self.stop_failed = not self.tunnel.stop_for_region()
                    return False
                self._blocked_since = self.clock()
                self._auto_recovery_attempted = False
                self._save(True)
                self.stop_failed = not self.tunnel.stop_for_region()
                return True
            return False
        finally:
            self._lock.release()

    def recover_if_due(self) -> bool | None:
        """Permit one delayed recovery attempt per regional rejection episode."""
        with self._lock:
            if (
                not self.blocked or self.closing.is_set() or self._cancel.is_set()
                or self._auto_recovery_attempted
                or self.clock() - self._blocked_since < AUTO_RECOVERY_DELAY_SECONDS
            ):
                return None
            self._auto_recovery_attempted = True
            self._save(True)
        return self.retry()

    def retry(self, *, timeout: float = 40, reconnect: bool = False) -> bool:
        """Start once and require a new successful control-plane poll before unblocking."""
        with self._lock:
            self.last_retry_reason = "connection_check_failed"
            if (
                (not self.blocked and not reconnect)
                or self.closing.is_set() or self._cancel.is_set()
            ):
                return False
            if reconnect:
                # A pre-existing listener must pass the orphan profile checks.
                if not self.tunnel.owns_live_process():
                    if self.tunnel.port_open() and not self.tunnel.stop_orphaned_profile():
                        self.last_retry_reason = "tunnel_not_owned"
                        return False
                elif not self.tunnel.stop():
                    self.last_retry_reason = "tunnel_stop_failed"
                    return False
            started = self.clock()
            # A failed stop may leave our child alive. Observe it without restarting it.
            child = self.tunnel.process
            existing = (
                not reconnect and self.stop_failed and child is not None and child.poll() is None
            )
            if not existing:
                state = self.tunnel.start(cancel=self._cancel)
                if not state.ready or state.reused_existing:
                    self.last_retry_reason = "tunnel_start_failed"
                    self.stop_failed = state.reused_existing or not self.tunnel.stop()
                    return False
            # Startup can consume most of the timeout before the first poll.
            deadline = self.clock() + timeout
            while True:
                observation = self.inspect()
                self.last_observation = observation
                if self._cancel.is_set() or self.closing.is_set():
                    self.last_retry_reason = "connection_check_cancelled"
                    break
                if (
                    observation.successful_poll_since(started, self.clock(), existing=existing)
                    and observation.runtime_started_epoch is not None
                    and self.tunnel.current_instance_matches(observation.runtime_started_epoch)
                ):
                    if self.blocked:
                        self._save(False)
                    self.stop_failed = False
                    self.last_retry_reason = "connection_check_succeeded"
                    return True
                # The listener may still expose a previous instance's snapshot.
                # Only a rejection from this instance ends the recovery attempt.
                current_rejection = (
                    observation.http_status == 403 and observation.regional
                    and observation.last_attempt_epoch is not None
                    and observation.last_attempt_epoch >= started
                    and observation.runtime_started_epoch is not None
                    and self.tunnel.current_instance_matches(observation.runtime_started_epoch)
                )
                if self.closing.is_set() or current_rejection:
                    if current_rejection:
                        self.last_retry_reason = "unsupported_country_region_territory"
                    if current_rejection and self.enabled():
                        self._save(True)
                        self._blocked_since = self.clock()
                    break
                if self.clock() >= deadline:
                    self.last_retry_reason = "control_plane_poll_timeout"
                    break
                self._cancel.wait(min(1, max(0, deadline - self.clock())))
            if not existing:
                self.stop_failed = not self.tunnel.stop()
            return False

    def stop(self) -> bool:
        """Cancel an in-flight retry before stopping our own child."""
        self._cancel.set()
        with self._lock:
            self.stop_failed = not self.tunnel.stop()
            if not self.closing.is_set():
                self._cancel.clear()
            return not self.stop_failed

    def close(self) -> None:
        self.closing.set()
        self.stop()

    def restart(self) -> TunnelState:
        if not self.stop():
            return TunnelState("stop_failed", False, False)
        return self.start()

    def resume_when_disabled(self) -> TunnelState:
        """The owner explicitly disabled regional suspension."""
        with self._lock:
            if self.enabled() or self.closing.is_set() or self._cancel.is_set():
                return TunnelState("region_blocked", False, False)
            self._save(False)
            self.stop_failed = False
            return self.tunnel.start(cancel=self._cancel)
