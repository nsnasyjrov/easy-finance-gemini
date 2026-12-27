"""Bounded, non-sensitive desktop lifecycle diagnostics."""

from __future__ import annotations

import json
import math
import os
import re
from datetime import UTC, datetime
from pathlib import Path

_PHASES = {"started", "ready", "exited", "startup_failed"}
_REASONS = {
    "startup_complete", "startup_exception", "duplicate_instance",
    "credential_setup_cancelled", "user_requested", "mainloop_returned",
}
_BUILD_ID = re.compile(r"^easy-finance-[a-f0-9]{16}$")


def record_runtime_event(
    path: Path,
    *,
    phase: str,
    build_id: str,
    elapsed_ms: float | None = None,
    reason: str | None = None,
) -> None:
    """Append one allowlisted lifecycle event, retaining only the latest 32."""
    if phase not in _PHASES or not _BUILD_ID.fullmatch(build_id):
        return
    event: dict[str, object] = {
        "phase": phase,
        "timestamp": datetime.now(UTC).isoformat(),
        "pid": os.getpid(),
        "build_id": build_id,
        "reason": reason if reason in _REASONS else None,
    }
    if (
        isinstance(elapsed_ms, (int, float)) and not isinstance(elapsed_ms, bool)
        and math.isfinite(elapsed_ms) and elapsed_ms >= 0
    ):
        event["elapsed_ms"] = round(float(elapsed_ms), 3)

    try:
        content = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        content = {}
    events = content.get("events", []) if isinstance(content, dict) else []
    if not isinstance(events, list):
        events = []
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        json.dump({"events": [*events[-31:], event]}, stream, separators=(",", ":"))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
