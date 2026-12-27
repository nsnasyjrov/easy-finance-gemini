"""Per-user Windows startup registration for the tray application."""

from __future__ import annotations

import re
import sys
from pathlib import Path, PureWindowsPath
from typing import cast

_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_APPROVED_KEY = (
    r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
)
_VALUE_NAME = "EasyFinance"
_RUNTIME_DIRECTORY = re.compile(r"easy-finance-[a-f0-9]{16}", re.IGNORECASE)
_LEGACY_MODULE_ARGUMENTS = "-m easy_finance.desktop.app"


def gui_launcher_path() -> str:
    """Return this installed runtime's GUI script, never the Python interpreter."""
    return str(Path(sys.prefix) / "Scripts" / "easy-finance-desktop.exe")


def _command(executable: str) -> str:
    return f'"{executable}"'


def _read_run_value(winreg: object) -> object | None:
    try:
        key = winreg.OpenKey(  # type: ignore[attr-defined]
            winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_QUERY_VALUE  # type: ignore[attr-defined]
        )
        value, _kind = winreg.QueryValueEx(key, _VALUE_NAME)  # type: ignore[attr-defined]
    except FileNotFoundError:
        return None
    return cast(object, value)


def _is_managed_command(value: object) -> bool:
    if not isinstance(value, str):
        return False
    match = re.fullmatch(r'"(?P<executable>[^"]+)"(?P<arguments>.*)', value.strip())
    if match is None:
        return False
    path = PureWindowsPath(match.group("executable"))
    arguments = match.group("arguments").strip()
    parts = [part.casefold() for part in path.parts]
    if len(parts) < 3 or parts[-2] != "scripts":
        return False
    runtime_root = parts[-3]
    if runtime_root != ".venv" and _RUNTIME_DIRECTORY.fullmatch(runtime_root) is None:
        return False
    if path.name.casefold() == "easy-finance-desktop.exe":
        return not arguments
    if path.name.casefold() in {"python.exe", "pythonw.exe"}:
        return arguments == _LEGACY_MODULE_ARGUMENTS
    return False


def _startup_approved(winreg: object) -> bool:
    try:
        key = winreg.OpenKey(  # type: ignore[attr-defined]
            winreg.HKEY_CURRENT_USER,  # type: ignore[attr-defined]
            _APPROVED_KEY,
            0,
            winreg.KEY_QUERY_VALUE,  # type: ignore[attr-defined]
        )
        value, kind = winreg.QueryValueEx(key, _VALUE_NAME)  # type: ignore[attr-defined]
    except FileNotFoundError:
        # Windows treats a Run value without an approval record as enabled.
        return True
    if kind != winreg.REG_BINARY or not isinstance(value, (bytes, bytearray)):  # type: ignore[attr-defined]
        return False
    if len(value) < 4:
        return False
    state = int.from_bytes(value[:4], "little")
    return state in {2, 6}


def _delete_approved_value(winreg: object) -> None:
    try:
        key = winreg.OpenKey(  # type: ignore[attr-defined]
            winreg.HKEY_CURRENT_USER,  # type: ignore[attr-defined]
            _APPROVED_KEY,
            0,
            winreg.KEY_SET_VALUE,  # type: ignore[attr-defined]
        )
        winreg.DeleteValue(key, _VALUE_NAME)  # type: ignore[attr-defined]
    except FileNotFoundError:
        return


def is_autostart_enabled(*, executable: str | None = None) -> bool:
    import winreg

    value = _read_run_value(winreg)
    if not isinstance(value, str) or value.casefold() != _command(
        executable or gui_launcher_path()
    ).casefold():
        return False
    return _startup_approved(winreg)


def refresh_autostart_registration(*, executable: str | None = None) -> bool:
    """Update an existing Easy Finance registration, preserving the user's choice."""
    import winreg

    current = _read_run_value(winreg)
    if not _is_managed_command(current):
        return False
    desired = _command(executable or gui_launcher_path())
    if current != desired:
        key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, _RUN_KEY)
        winreg.SetValueEx(key, _VALUE_NAME, 0, winreg.REG_SZ, desired)
    return True


def configure_autostart(enabled: bool, *, executable: str | None = None) -> None:
    """Set or remove only Easy Finance's own HKCU startup values."""
    import winreg

    if enabled:
        current = _read_run_value(winreg)
        if current is not None and not _is_managed_command(current):
            raise RuntimeError("The EasyFinance startup value is owned by another command.")
        key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, _RUN_KEY)
        winreg.SetValueEx(
            key,
            _VALUE_NAME,
            0,
            winreg.REG_SZ,
            _command(executable or gui_launcher_path()),
        )
        # An explicit in-app opt-in overrides a prior Windows Startup-app block.
        _delete_approved_value(winreg)
        return

    current = _read_run_value(winreg)
    if current is not None and not _is_managed_command(current):
        return
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE)
        winreg.DeleteValue(key, _VALUE_NAME)
    except FileNotFoundError:
        pass
    _delete_approved_value(winreg)
