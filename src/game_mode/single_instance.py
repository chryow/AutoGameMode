"""Windows single-instance named mutex guard (safe no-op on non-Windows platforms)."""

from __future__ import annotations

import ctypes
import logging
import sys
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_MUTEX_NAME = r"Local\AutoGameMode_SingleInstance"
ERROR_ALREADY_EXISTS = 183


class SingleInstanceGuard:
    """Prevents multiple Auto Game-Mode watcher instances from conflicting over Windows settings."""

    def __init__(self, mutex_name: str = DEFAULT_MUTEX_NAME) -> None:
        self.mutex_name = mutex_name
        self._handle: Any = None
        self.acquired: bool = False

    def acquire(self) -> bool:
        """Acquire the named mutex. Returns False if another instance already holds it."""
        if sys.platform != "win32":
            self.acquired = True
            return True

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, self.mutex_name)
        last_error = kernel32.GetLastError()

        if not handle:
            logger.warning(
                "[ERROR] CreateMutexW(%s) returned NULL (error=%s); proceeding cautiously.",
                self.mutex_name,
                last_error,
            )
            self.acquired = True
            return True

        if last_error == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            self._handle = None
            self.acquired = False
            logger.info(
                "[INFO] Another Auto Game-Mode instance is already running (mutex: %s).",
                self.mutex_name,
            )
            return False

        self._handle = handle
        self.acquired = True
        return True

    def release(self) -> None:
        """Release and close the Windows mutex handle if held."""
        if self._handle and sys.platform == "win32":
            try:
                ctypes.windll.kernel32.CloseHandle(self._handle)
            except Exception as exc:
                logger.debug("CloseHandle failed while releasing mutex: %s", exc)
        self._handle = None
        self.acquired = False

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        self.release()
