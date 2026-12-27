"""Windows token-scoped named mutex for cross-process polling exclusion."""

from __future__ import annotations

import ctypes
import hashlib
import os
import threading
from ctypes import wintypes


def token_mutex_name(token: str) -> str:
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:32]
    return f"Local\\EasyFinance.Telegram.{digest}"


class WindowsTokenMutex:
    def __init__(self) -> None:
        self._handle: int | None = None
        self._lock = threading.Lock()

    def acquire(self, token: str) -> bool:
        if os.name != "nt":
            raise RuntimeError("Telegram single-instance mutex requires Windows")
        with self._lock:
            if self._handle is not None:
                return False
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
            kernel32.CreateMutexW.restype = wintypes.HANDLE
            kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
            kernel32.WaitForSingleObject.restype = wintypes.DWORD
            kernel32.ReleaseMutex.argtypes = (wintypes.HANDLE,)
            kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
            handle = kernel32.CreateMutexW(None, False, token_mutex_name(token))
            if not handle:
                raise OSError(ctypes.get_last_error(), "could not create Telegram mutex")
            wait_result = kernel32.WaitForSingleObject(handle, 0)
            if wait_result not in (0x00000000, 0x00000080):  # WAIT_OBJECT_0/WAIT_ABANDONED
                kernel32.CloseHandle(handle)
                return False
            self._handle = int(handle)
            return True

    def release(self) -> None:
        with self._lock:
            handle = self._handle
            self._handle = None
            if handle is None or os.name != "nt":
                return
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.ReleaseMutex(wintypes.HANDLE(handle))
            kernel32.CloseHandle(wintypes.HANDLE(handle))
