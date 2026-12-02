"""Windows per-user logon startup toggle via HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

from game_mode.paths import is_frozen

logger = logging.getLogger(__name__)

RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE_NAME = "AutoGameMode"


def build_startup_command(config_path: Path | None = None) -> str:
    """Build the command string stored in HKCU\\...\\Run for silent logon launch."""
    exe = Path(sys.executable).resolve()
    exe_str = str(exe)
    if any(ch in exe_str for ch in ('"', "\r", "\n", "\x00")):
        raise ValueError(f"Unsafe executable path for startup entry: {exe_str!r}")

    if is_frozen():
        return f'"{exe_str}"'

    # Prefer windowless pythonw.exe when running from Python source on Windows
    pythonw = exe.with_name("pythonw.exe")
    launcher_exe = str(pythonw) if (sys.platform == "win32" and pythonw.is_file()) else exe_str
    parts = [f'"{launcher_exe}"', "-m", "game_mode", "run", "--tray"]
    if config_path is not None:
        cfg_str = str(config_path.resolve())
        if any(ch in cfg_str for ch in ('"', "\r", "\n", "\x00")):
            raise ValueError(f"Unsafe config path for startup entry: {cfg_str!r}")
        parts.extend(["--config", f'"{cfg_str}"'])
    return " ".join(parts)


def is_startup_enabled() -> bool:
    """Return True if AutoGameMode is registered in the current user's Windows Run key."""
    if sys.platform != "win32":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, RUN_VALUE_NAME)
            return bool(str(val).strip())
    except FileNotFoundError:
        return False
    except OSError as exc:
        logger.debug("Could not read Windows startup registry key: %s", exc)
        return False


def set_startup_enabled(enabled: bool, config_path: Path | None = None) -> bool:
    """Enable or disable Windows logon auto-start for the current user (no admin rights required)."""
    if sys.platform != "win32":
        logger.info("[INFO] Start with Windows is only supported on Windows.")
        return False
    import winreg

    try:
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER,
            RUN_REG_PATH,
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            if enabled:
                cmd = build_startup_command(config_path)
                winreg.SetValueEx(key, RUN_VALUE_NAME, 0, winreg.REG_SZ, cmd)
                logger.info("[INFO] Enabled Start with Windows (%s)", cmd)
            else:
                try:
                    winreg.DeleteValue(key, RUN_VALUE_NAME)
                except FileNotFoundError:
                    pass
                logger.info("[INFO] Disabled Start with Windows.")
        return True
    except (OSError, ValueError) as exc:
        logger.error("[ERROR] Failed to update Start with Windows setting: %s", exc)
        return False
