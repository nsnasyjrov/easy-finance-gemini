"""Build and source identity loaded once when the application process starts."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path


@dataclass(frozen=True)
class BuildInfo:
    package_version: str
    source_version: str
    build_id: str
    source_hash: str


def _source_digest(package_root: Path) -> str:
    digest = hashlib.sha256()
    files = sorted(package_root.rglob("*.py"))
    for path in files:
        if "__pycache__" in path.parts:
            continue
        relative = path.relative_to(package_root).as_posix().encode("utf-8")
        digest.update(len(relative).to_bytes(4, "big"))
        digest.update(relative)
        content = path.read_bytes()
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return digest.hexdigest()


def _load_build_info() -> BuildInfo:
    try:
        package_version = version("easy-finance-connector")
    except PackageNotFoundError:
        package_version = "unknown"
    source_digest = _source_digest(Path(__file__).parent)
    return BuildInfo(
        package_version=package_version,
        source_version=f"{package_version}+source.{source_digest[:12]}",
        build_id=f"easy-finance-{source_digest[:16]}",
        source_hash=source_digest,
    )


_BUILD_INFO = _load_build_info()


def get_build_info() -> BuildInfo:
    """Return the immutable version identity captured at process startup."""
    return _BUILD_INFO
