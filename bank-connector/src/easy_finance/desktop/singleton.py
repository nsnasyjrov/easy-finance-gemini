"""Windows named-mutex guard for the desktop launcher."""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes

ERROR_ALREADY_EXISTS = 183
MUTEX_NAME = r"Local\EasyFinance.DesktopLauncher"


class WindowsSingleton:
    def __init__(self, name: str = MUTEX_NAME) -> None:
        if os.name != "nt":
            raise RuntimeError("desktop launcher requires Windows")
        self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel.CreateMutexW.argtypes = [
            ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR,
        ]
        self._kernel.CreateMutexW.restype = wintypes.HANDLE
        self._kernel.ReleaseMutex.argtypes = [wintypes.HANDLE]
        self._kernel.ReleaseMutex.restype = wintypes.BOOL
        self._kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self._kernel.CloseHandle.restype = wintypes.BOOL
        self._handle: wintypes.HANDLE | None = None
        self.name = name

    def acquire(self) -> bool:
        ctypes.set_last_error(0)
        handle = self._kernel.CreateMutexW(None, True, self.name)
        if not handle:
            raise OSError(ctypes.get_last_error(), "could not acquire launcher mutex")
        self._handle = handle
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            self._kernel.CloseHandle(handle)
            self._handle = None
            return False
        return True

    def release(self) -> None:
        if self._handle is None:
            return
        self._kernel.ReleaseMutex(self._handle)
        self._kernel.CloseHandle(self._handle)
        self._handle = None

    def __enter__(self) -> WindowsSingleton:
        if not self.acquire():
            raise RuntimeError("launcher already running")
        return self

    def __exit__(self, *args: object) -> None:
        self.release()
