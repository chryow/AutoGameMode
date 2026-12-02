"""Runtime path resolution for standard Python and PyInstaller frozen `.exe` builds."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path


def is_frozen() -> bool:
    """Return True when running inside a PyInstaller (or similar) frozen executable."""
    return bool(getattr(sys, "frozen", False))


def local_appdata_dir() -> Path:
    """Return the per-user application data directory (`%LOCALAPPDATA%\\AutoGameMode` on Windows)."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        if base:
            return Path(base) / "AutoGameMode"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "auto-game-mode"
    return Path.home() / ".config" / "auto-game-mode"


def is_dir_writable(directory: Path) -> bool:
    """Verify whether files can actually be created inside `directory`."""
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            prefix=".agm_probe_",
            dir=str(directory),
            delete=True,
        ):
            pass
        return True
    except OSError:
        return False


def resolve_runtime_dir() -> Path:
    """Resolve the active directory for config.json, state.json, gamemode.log, and crash.log.

    When running as a frozen `.exe`, prefer the directory containing `sys.executable`
    for portable zero-install usage; transparently fall back to `%LOCALAPPDATA%\\AutoGameMode`
    if the executable directory is read-only (e.g., `C:\\Program Files\\...`).
    """
    if is_frozen():
        exe_dir = Path(sys.executable).resolve().parent
        if is_dir_writable(exe_dir):
            return exe_dir
    return local_appdata_dir()


def default_config_path() -> Path:
    return resolve_runtime_dir() / "config.json"


def default_state_path() -> Path:
    return resolve_runtime_dir() / "state.json"


def default_log_path() -> Path:
    return resolve_runtime_dir() / "gamemode.log"


def default_crash_log_path() -> Path:
    return resolve_runtime_dir() / "crash.log"
