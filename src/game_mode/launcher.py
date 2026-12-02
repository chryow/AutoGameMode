"""PyInstaller frozen `.exe` entry point.

Double-clicking the compiled executable with no arguments automatically initializes
`config.json` if missing, installs global crash logging (`crash.log`) and rotating
transition logging (`gamemode.log`), hardens the Windows DLL search path, enforces
the single-instance Windows mutex, and launches `run --tray` silently.

Passing CLI arguments (e.g., `AutoGameMode-win-x64.exe status`) delegates directly
to the full CLI.
"""

from __future__ import annotations

import logging
import sys
from typing import Sequence

from game_mode.cli import main as cli_main
from game_mode.config import AppConfig, save_config
from game_mode.logging_setup import configure_logging, install_crash_hooks
from game_mode.paths import (
    default_config_path,
    default_crash_log_path,
    default_log_path,
    default_state_path,
    is_frozen,
)
from game_mode.platform.windows import harden_dll_search_path

logger = logging.getLogger(__name__)

# Help PyInstaller discover tray, UI (tkinter), and pre-flight modules statically
try:
    import tkinter  # noqa: F401
    import tkinter.messagebox  # noqa: F401
    import tkinter.simpledialog  # noqa: F401
    import tkinter.ttk  # noqa: F401

    import game_mode.preflight  # noqa: F401
    import game_mode.tray  # noqa: F401
    import game_mode.ui  # noqa: F401
except Exception as exc:
    logger.debug("Optional tray/UI module import skipped at module load: %s", exc)


def launch(argv: Sequence[str] | None = None) -> int:
    """Entry point for frozen `.exe` and direct launcher invocation."""
    args = list(sys.argv[1:] if argv is None else argv)

    # Restrict Windows DLL search path before loading non-KnownDLLs
    harden_dll_search_path()

    # Always install global crash hooks first so early startup failures hit crash.log
    install_crash_hooks(default_crash_log_path())

    if args:
        return cli_main(args)

    cfg_path = default_config_path()
    if not cfg_path.exists():
        cfg = AppConfig(
            state_file=str(default_state_path()),
            log_file=str(default_log_path()),
        )
        save_config(cfg, cfg_path)

    configure_logging("INFO", default_log_path(), enable_console=not is_frozen())
    logger.info("[INFO] Launcher starting tray watcher (config: %s)", cfg_path)
    return cli_main(["run", "--tray", "--config", str(cfg_path)])


if __name__ == "__main__":
    raise SystemExit(launch())
