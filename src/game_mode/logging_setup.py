"""Blind-debugging logging setup: rotating transition log (gamemode.log) and global crash logger (crash.log)."""

from __future__ import annotations

import logging
import os
import sys
import threading
import traceback
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import TracebackType
from typing import Any

from game_mode.paths import default_crash_log_path, default_log_path

DEFAULT_LOG_MAX_BYTES = 512 * 1024  # 512 KB
DEFAULT_LOG_BACKUP_COUNT = 1

_crash_log_lock = threading.Lock()
_orig_sys_excepthook = sys.excepthook
_orig_threading_excepthook = getattr(threading, "excepthook", None)


def append_crash_report(
    exc_type: type[BaseException],
    exc_value: BaseException,
    exc_tb: TracebackType | None,
    *,
    crash_log_path: Path | None = None,
    thread_name: str | None = None,
) -> Path:
    """Append a timestamped full traceback to `crash.log` safely."""
    target = crash_log_path or default_crash_log_path()
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    header = f"=== CRASH {timestamp}"
    if thread_name:
        header += f" (thread: {thread_name})"
    header += " ==="
    tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    entry = f"{header}\n{tb_text}\n"

    with _crash_log_lock:
        try:
            if target.is_symlink():
                return target
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("a", encoding="utf-8") as fh:
                fh.write(entry)
                fh.flush()
            if os.name == "posix":
                os.chmod(target, 0o600)
        except OSError:
            pass
    return target


def install_crash_hooks(crash_log_path: str | Path | None = None) -> Path:
    """Hook `sys.excepthook` and `threading.excepthook` to log unhandled crashes to `crash.log`."""
    resolved = Path(crash_log_path) if crash_log_path else default_crash_log_path()

    def _sys_hook(
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_tb: TracebackType | None,
    ) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            if sys.stderr is not None:
                _orig_sys_excepthook(exc_type, exc_value, exc_tb)
            return
        append_crash_report(exc_type, exc_value, exc_tb, crash_log_path=resolved, thread_name="MainThread")
        logging.getLogger("game_mode").error(
            "[ERROR] Unhandled exception recorded to %s: %s", resolved, exc_value
        )
        if sys.stderr is not None:
            _orig_sys_excepthook(exc_type, exc_value, exc_tb)

    def _thread_hook(args: Any) -> None:
        if issubclass(args.exc_type, KeyboardInterrupt):
            return
        t_name = getattr(args.thread, "name", "unknown") if args.thread else "unknown"
        append_crash_report(
            args.exc_type,
            args.exc_value,
            args.exc_traceback,
            crash_log_path=resolved,
            thread_name=t_name,
        )
        logging.getLogger("game_mode").error(
            "[ERROR] Unhandled thread exception (%s) recorded to %s: %s",
            t_name,
            resolved,
            args.exc_value,
        )
        if sys.stderr is not None and _orig_threading_excepthook is not None:
            _orig_threading_excepthook(args)

    sys.excepthook = _sys_hook
    threading.excepthook = _thread_hook
    return resolved


def configure_logging(
    level_name: str = "INFO",
    log_file: str | Path | None = None,
    *,
    enable_console: bool = True,
    max_bytes: int = DEFAULT_LOG_MAX_BYTES,
    backup_count: int = DEFAULT_LOG_BACKUP_COUNT,
) -> Path | None:
    """Configure root logging with a thread-safe RotatingFileHandler (gamemode.log) and optional console output."""
    level = getattr(logging, level_name.upper(), logging.INFO)
    handlers: list[logging.Handler] = []

    if enable_console and sys.stdout is not None:
        handlers.append(logging.StreamHandler(sys.stdout))

    candidate_log = Path(log_file) if log_file else default_log_path()
    resolved_log: Path | None = None
    try:
        if not candidate_log.is_symlink():
            candidate_log.parent.mkdir(parents=True, exist_ok=True)
            rotating = RotatingFileHandler(
                str(candidate_log),
                maxBytes=max_bytes,
                backupCount=backup_count,
                encoding="utf-8",
            )
            handlers.append(rotating)
            resolved_log = candidate_log
    except OSError:
        resolved_log = None

    if not handlers:
        handlers.append(logging.NullHandler())

    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
        force=True,
    )
    return resolved_log
