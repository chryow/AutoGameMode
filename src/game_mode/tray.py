"""Optional Windows System Tray UI powered by pystray and Pillow."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from game_mode.config import load_config
from game_mode.models import SessionSnapshot, SwitcherState
from game_mode.startup import is_startup_enabled, set_startup_enabled
from game_mode.watcher import GameModeController

logger = logging.getLogger(__name__)

# Help PyInstaller bundle the Windows tray backend statically with `--onefile`
if sys.platform == "win32":
    try:
        import pystray._win32  # noqa: F401
    except Exception as exc:
        logger.debug("Optional pystray._win32 static hint skipped: %s", exc)


def _create_icon_image(state: SwitcherState) -> Any:
    """Render a crisp 64x64 status icon badge for the system tray."""
    from PIL import Image, ImageDraw

    palette = {
        SwitcherState.IDLE: ("#475569", "#94A3B8"),           # Slate gray
        SwitcherState.ACTIVE: ("#10B981", "#A7F3D0"),         # Emerald green
        SwitcherState.MANUAL_ACTIVE: ("#3B82F6", "#BFDBFE"),  # Electric blue
        SwitcherState.PENDING_REVERT: ("#F59E0B", "#FDE68A"), # Amber
        SwitcherState.PAUSED: ("#6B7280", "#E5E7EB"),         # Muted gray
    }
    bg_color, fg_color = palette.get(state, ("#475569", "#94A3B8"))

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    # Outer rounded badge
    draw.ellipse((4, 4, 60, 60), fill=bg_color)
    # Inner gamepad/bolt emblem
    draw.polygon([(34, 14), (20, 35), (31, 35), (28, 50), (44, 29), (33, 29)], fill=fg_color)
    return img


def _format_tooltip(state: SwitcherState, snapshot: SessionSnapshot | None) -> str:
    if state == SwitcherState.ACTIVE and snapshot:
        return f"Auto Game-Mode: ACTIVE ({snapshot.triggered_by})"
    if state == SwitcherState.MANUAL_ACTIVE:
        return "Auto Game-Mode: ACTIVE (Manual)"
    if state == SwitcherState.PENDING_REVERT:
        return "Auto Game-Mode: Reverting soon..."
    if state == SwitcherState.PAUSED:
        return "Auto Game-Mode: Paused"
    return "Auto Game-Mode: Watching"


def run_tray_app(controller: GameModeController, config_path: Path | None) -> None:
    """Launch the system tray icon alongside the background watcher thread."""
    try:
        import pystray
    except ImportError as exc:
        raise RuntimeError(
            "System tray mode requires `pystray` and `Pillow`. "
            "Install with: pip install pystray Pillow"
        ) from exc

    stop_event = threading.Event()
    icon_holder: dict[str, Any] = {}

    def _refresh_icon(state: SwitcherState, snapshot: SessionSnapshot | None) -> None:
        icon = icon_holder.get("icon")
        if icon is None:
            return
        try:
            icon.icon = _create_icon_image(state)
            icon.title = _format_tooltip(state, snapshot)
            icon.update_menu()
        except Exception as exc:
            logger.debug("Tray icon update error: %s", exc)

    controller._on_state_change = _refresh_icon

    def _toggle_manual(_icon: Any, _item: Any) -> None:
        if controller.state in {SwitcherState.ACTIVE, SwitcherState.MANUAL_ACTIVE, SwitcherState.PENDING_REVERT}:
            controller.revert(delay_relaunch=False)
        else:
            controller.activate_manual()

    def _toggle_pause(_icon: Any, _item: Any) -> None:
        if controller.state == SwitcherState.PAUSED:
            controller.resume()
        else:
            controller.pause()

    def _toggle_startup(icon: Any, _item: Any) -> None:
        set_startup_enabled(not is_startup_enabled(), config_path=config_path)
        try:
            icon.update_menu()
        except Exception as exc:
            logger.debug("Tray menu refresh after startup toggle failed: %s", exc)

    def _make_game_toggle_handler(name: str) -> Any:
        def _handler(icon: Any, _item: Any) -> None:
            controller.toggle_game_enabled(name, persist_path=config_path)
            try:
                icon.update_menu()
            except Exception as exc:
                logger.debug("Tray menu refresh after game toggle failed: %s", exc)

        return _handler

    def _make_game_checked(name: str) -> Any:
        def _checked(_item: Any) -> bool:
            for g in controller.config.games:
                if g.name == name:
                    return g.enabled
            return False

        return _checked

    def _build_games_submenu() -> Any:
        items = [
            pystray.MenuItem(
                game.name,
                _make_game_toggle_handler(game.name),
                checked=_make_game_checked(game.name),
            )
            for game in controller.config.games
        ]
        if not items:
            items = [pystray.MenuItem("(No games configured)", lambda _i, _m: None, enabled=False)]
        return items

    def _reload_cfg(icon: Any, _item: Any) -> None:
        try:
            cfg = load_config(config_path)
            controller.reload_config(cfg)
            icon.update_menu()
        except Exception as exc:
            logger.error("Failed to reload config: %s", exc)

    def _open_cfg(_icon: Any, _item: Any) -> None:
        if config_path is None or not config_path.exists():
            return
        if config_path.is_symlink() or not config_path.is_file() or config_path.suffix.lower() != ".json":
            logger.warning("[ERROR] Refusing to open unsafe config path: %s", config_path)
            return
        resolved = str(config_path.resolve())
        if sys.platform == "win32":
            os.startfile(resolved)  # type: ignore[attr-defined]  # noqa: S606
        else:
            opener = shutil.which("xdg-open")
            if opener:
                subprocess.Popen([opener, resolved])  # noqa: S603

    ui_proc_holder: dict[str, Any] = {"proc": None}

    def _open_control_center(_icon: Any, _item: Any) -> None:
        from game_mode.paths import is_frozen
        from game_mode.platform.windows import _subprocess_creation_flags

        existing = ui_proc_holder.get("proc")
        if existing is not None and existing.poll() is None:
            return

        if is_frozen():
            cmd = [str(Path(sys.executable).resolve()), "ui"]
        else:
            cmd = [str(Path(sys.executable).resolve()), "-m", "game_mode", "ui"]
        if config_path is not None:
            cmd.extend(["--config", str(config_path.resolve())])

        try:
            ui_proc_holder["proc"] = subprocess.Popen(  # noqa: S603
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_subprocess_creation_flags(),
            )
        except OSError as exc:
            logger.error("[ERROR] Failed to launch Control Center UI: %s", exc)

    def _quit(icon: Any, _item: Any) -> None:
        stop_event.set()
        icon.stop()

    def _status_text(_item: Any) -> str:
        return _format_tooltip(controller.state, controller.snapshot)

    def _toggle_label(_item: Any) -> str:
        if controller.state in {SwitcherState.ACTIVE, SwitcherState.MANUAL_ACTIVE, SwitcherState.PENDING_REVERT}:
            return "Revert Game Mode Now"
        return "Activate Game Mode Now"

    def _pause_label(_item: Any) -> str:
        return "Resume Auto-Watch" if controller.state == SwitcherState.PAUSED else "Pause Auto-Watch"

    menu = pystray.Menu(
        pystray.MenuItem(_status_text, lambda _i, _m: None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Open Control Center...", _open_control_center, default=True),
        pystray.MenuItem(_toggle_label, _toggle_manual),
        pystray.MenuItem(_pause_label, _toggle_pause),
        pystray.MenuItem("Watched Games", pystray.Menu(_build_games_submenu)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(
            "Start with Windows",
            _toggle_startup,
            checked=lambda _item: is_startup_enabled(),
            enabled=sys.platform == "win32",
        ),
        pystray.MenuItem("Reload Config", _reload_cfg),
        pystray.MenuItem(
            "Open Config File",
            _open_cfg,
            enabled=lambda _i: config_path is not None and config_path.exists(),
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Revert & Quit", _quit),
    )

    icon = pystray.Icon(
        "auto-game-mode",
        _create_icon_image(controller.state),
        _format_tooltip(controller.state, controller.snapshot),
        menu,
    )
    icon_holder["icon"] = icon

    watcher_thread = threading.Thread(
        target=controller.run_forever,
        args=(stop_event,),
        name="game-mode-watcher",
        daemon=True,
    )
    watcher_thread.start()

    try:
        icon.run()
    finally:
        stop_event.set()
        watcher_thread.join(timeout=5.0)
