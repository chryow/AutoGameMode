"""Command-line interface for Auto Game-Mode Profile Switcher."""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import threading
from pathlib import Path
from typing import Sequence

from game_mode import __version__
from game_mode.config import (
    AppConfig,
    GameEntry,
    default_config_path,
    load_config,
    save_config,
)
from game_mode.logging_setup import configure_logging, install_crash_hooks
from game_mode.models import ProcessInfo
from game_mode.paths import default_crash_log_path, default_log_path, is_frozen
from game_mode.platform import create_platform_backend
from game_mode.platform.dry_run import DryRunPlatform
from game_mode.single_instance import SingleInstanceGuard
from game_mode.state import StateStore
from game_mode.watcher import GameModeController

logger = logging.getLogger(__name__)


def _configure_logging(level_name: str, log_file: str | None = None) -> None:
    target_log = log_file or str(default_log_path())
    configure_logging(
        level_name=level_name,
        log_file=target_log,
        enable_console=not is_frozen() or sys.stdout is not None,
    )


def _load_or_default(config_path: str | None) -> tuple[AppConfig, Path]:
    if config_path is not None:
        return load_config(config_path), Path(config_path)
    default_path = default_config_path()
    return load_config(None), default_path


def _cmd_init_config(args: argparse.Namespace) -> int:
    target = Path(args.output) if args.output else default_config_path()
    if target.exists() and not args.force:
        print(f"Config already exists at {target}. Pass --force to overwrite.", file=sys.stderr)
        return 1
    cfg = AppConfig()
    saved = save_config(cfg, target)
    print(f"Created default configuration at: {saved}")
    return 0


def _cmd_list_games(args: argparse.Namespace) -> int:
    cfg, cfg_path = _load_or_default(args.config)
    print(f"Configured games ({len(cfg.games)}) [config: {cfg_path}]:")
    for game in cfg.games:
        procs = ", ".join(game.processes)
        state_tag = "ON" if game.enabled else "OFF"
        extras = []
        if game.power_plan:
            extras.append(f"power={game.power_plan}")
        if game.keep_apps:
            extras.append(f"keep={','.join(game.keep_apps)}")
        if game.extra_close_apps:
            extras.append(f"extra_close={','.join(game.extra_close_apps)}")
        suffix = f" ({'; '.join(extras)})" if extras else ""
        print(f"  - [{state_tag}] {game.name}: {procs}{suffix}")
    return 0


def _cmd_add_game(args: argparse.Namespace) -> int:
    cfg, cfg_path = _load_or_default(args.config)
    existing = next(
        (g for g in cfg.games if g.name.strip().lower() == args.name.strip().lower()),
        None,
    )
    if existing is not None:
        for proc in args.process:
            if proc.lower() not in {p.lower() for p in existing.processes}:
                existing.processes.append(proc)
        if args.power_plan:
            existing.power_plan = args.power_plan
        if args.keep:
            for app in args.keep:
                if app.lower() not in {k.lower() for k in existing.keep_apps}:
                    existing.keep_apps.append(app)
        action = "Updated"
    else:
        cfg.games.append(
            GameEntry(
                name=args.name,
                processes=list(args.process),
                power_plan=args.power_plan,
                keep_apps=list(args.keep or []),
            )
        )
        action = "Added"

    saved = save_config(cfg, cfg_path)
    print(f"{action} game '{args.name}' ({', '.join(args.process)}) in {saved}")
    return 0


def _cmd_remove_game(args: argparse.Namespace) -> int:
    cfg, cfg_path = _load_or_default(args.config)
    before = len(cfg.games)
    cfg.games = [g for g in cfg.games if g.name.strip().lower() != args.name.strip().lower()]
    if len(cfg.games) == before:
        print(f"Game '{args.name}' not found in configuration.", file=sys.stderr)
        return 1
    saved = save_config(cfg, cfg_path)
    print(f"Removed game '{args.name}' from {saved}")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    cfg, cfg_path = _load_or_default(args.config)
    store = StateStore(cfg.state_file)
    snap = store.load()

    payload = {
        "active": bool(snap and snap.active),
        "config_path": str(cfg_path),
        "state_file": str(store.path),
        "snapshot": snap.to_dict() if snap else None,
    }

    if args.json:
        print(json.dumps(payload, indent=2))
        return 0

    if snap and snap.active:
        print(f"Status: ACTIVE (trigger: {snap.triggered_by})")
        print(f"  Activated at:   {snap.activated_at}")
        if snap.previous_power_plan and snap.applied_power_plan:
            print(
                f"  Power plan:     {snap.applied_power_plan.name} "
                f"(will revert to: {snap.previous_power_plan.name})"
            )
        if snap.previous_focus_assist:
            print(f"  Focus Assist:   Enabled (method: {snap.previous_focus_assist.method_used})")
        if snap.boosted_game_pids:
            print(f"  Boosted PIDs:   {', '.join(str(p) for p in snap.boosted_game_pids)} (HIGH + EcoQoS off)")
        if snap.boosted_streaming_pids:
            print(
                f"  Streaming PIDs: {', '.join(str(p) for p in snap.boosted_streaming_pids)} "
                "(ABOVE_NORMAL + EcoQoS off)"
            )
        if snap.paused_utilities:
            print(f"  Paused apps:    {', '.join(u.utility for u in snap.paused_utilities)}")
        if snap.previous_game_dvr:
            print("  Game DVR:       Background recording disabled; Windows Game Mode enabled")
        if snap.trimmed_process_count:
            print(f"  RAM trimmed:    {snap.trimmed_process_count} background process(es)")
        if snap.closed_apps:
            names = ", ".join(
                f"{a.name}{'*' if a.relaunch else ''}" for a in snap.closed_apps
            )
            print(f"  Closed apps:    {names} (* = will relaunch)")
    else:
        print("Status: IDLE (Game Mode is not currently active)")
        print(f"  Watched games:  {len(cfg.games)}")
        print(f"  Close rules:    {len(cfg.close_apps)}")
        print(f"  State file:     {store.path}")
    return 0


def _cmd_activate(args: argparse.Namespace) -> int:
    cfg, cfg_path = _load_or_default(args.config)
    _configure_logging(args.log_level or cfg.log_level, cfg.log_file)
    backend = create_platform_backend(dry_run=args.dry_run)
    controller = GameModeController(cfg, backend, config_path=cfg_path)
    snap = controller.activate_manual(game_name=args.game)
    print(f"Game Mode activated ({snap.triggered_by}).")
    return 0


def _cmd_revert(args: argparse.Namespace) -> int:
    cfg, cfg_path = _load_or_default(args.config)
    _configure_logging(args.log_level or cfg.log_level, cfg.log_file)
    backend = create_platform_backend(dry_run=args.dry_run)
    controller = GameModeController(cfg, backend, config_path=cfg_path)
    reverted = controller.revert(delay_relaunch=False)
    if reverted:
        print("Game Mode reverted and previous settings restored.")
    else:
        print("Game Mode was not active; nothing to revert.")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    cfg, cfg_path = _load_or_default(args.config)
    _configure_logging(args.log_level or cfg.log_level, cfg.log_file)

    with SingleInstanceGuard() as acquired:
        if not acquired:
            logger.info("[INFO] Exiting cleanly because another instance is already active.")
            return 0

        backend = create_platform_backend(dry_run=args.dry_run)
        controller = GameModeController(cfg, backend, config_path=cfg_path)

        if args.tray:
            from game_mode.tray import run_tray_app

            run_tray_app(controller, cfg_path if cfg_path.exists() else None)
            return 0

        stop_event = threading.Event()

        def _handle_signal(_signum: int, _frame: object) -> None:
            logger.info("[INFO] Shutdown signal received; stopping watcher...")
            stop_event.set()

        signal.signal(signal.SIGINT, _handle_signal)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _handle_signal)

        controller.run_forever(stop_event=stop_event)
        return 0


def _cmd_ui(args: argparse.Namespace) -> int:
    from game_mode.ui import run_control_center

    cfg_path = Path(args.config) if args.config else default_config_path()
    return run_control_center(cfg_path, dry_run=args.dry_run)


def _cmd_audit(args: argparse.Namespace) -> int:
    from game_mode.preflight import run_preflight_audit

    cfg, _ = _load_or_default(args.config)
    findings = run_preflight_audit(cfg)
    if args.json:
        print(json.dumps([f.to_dict() for f in findings], indent=2))
        return 0
    print("=== AutoGameMode Pre-Flight PC Audit (Read-Only) ===")
    for item in findings:
        print(f"[{item.status.upper():4s}] {item.category} - {item.title}: {item.summary}")
        if item.recommendation:
            print(f"       Tip: {item.recommendation}")
    return 0


def _cmd_simulate(args: argparse.Namespace) -> int:
    """Demonstrate the complete Valorant launch -> Game Mode -> exit -> revert lifecycle."""
    cfg, _ = _load_or_default(args.config)
    cfg.exit_grace_seconds = 5.0
    cfg.relaunch_delay_seconds = 0.0
    _configure_logging("INFO")

    desktop_procs = [
        ProcessInfo(
            pid=101,
            ppid=1,
            name="chrome.exe",
            exe=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            cmdline=(r"C:\Program Files\Google\Chrome\Application\chrome.exe",),
            memory_mb=620.0,
        ),
        ProcessInfo(
            pid=102,
            ppid=101,
            name="chrome.exe",
            exe=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            cmdline=(
                r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                "--type=renderer",
            ),
            memory_mb=480.0,
        ),
        ProcessInfo(
            pid=201,
            ppid=1,
            name="Spotify.exe",
            exe=r"C:\Users\Player\AppData\Roaming\Spotify\Spotify.exe",
            cmdline=(r"C:\Users\Player\AppData\Roaming\Spotify\Spotify.exe",),
            memory_mb=310.0,
        ),
        ProcessInfo(
            pid=301,
            ppid=1,
            name="Discord.exe",
            exe=r"C:\Users\Player\AppData\Local\Discord\Discord.exe",
            cmdline=(r"C:\Users\Player\AppData\Local\Discord\Discord.exe",),
            memory_mb=240.0,
        ),
    ]
    valorant_proc = ProcessInfo(
        pid=999,
        ppid=1,
        name="VALORANT-Win64-Shipping.exe",
        exe=r"C:\Riot Games\VALORANT\live\ShooterGame\Binaries\Win64\VALORANT-Win64-Shipping.exe",
        memory_mb=2800.0,
    )

    sim_platform = DryRunPlatform(processes=desktop_procs)
    import tempfile

    with tempfile.TemporaryDirectory(prefix="auto-game-mode-sim-") as tmpdir:
        store = StateStore(Path(tmpdir) / "state.json")
        controller = GameModeController(cfg, sim_platform, store, sleeper=lambda _: None)

        print("=== Step 1: Idle desktop (Chrome, Spotify, Discord running) ===")
        controller.poll_once(now=0.0)
        print(f"State: {controller.state.value} | Power: {sim_platform.active_power_plan.name} | DND: {sim_platform.focus_assist_enabled}")

        print("\n=== Step 2: Valorant launches (VALORANT-Win64-Shipping.exe) ===")
        sim_platform.set_processes(desktop_procs + [valorant_proc])
        controller.poll_once(now=2.0)
        running_after_launch = [p.name for p in sim_platform.list_processes()]
        print(f"State: {controller.state.value} | Power: {sim_platform.active_power_plan.name} | DND: {sim_platform.focus_assist_enabled}")
        print(f"Remaining processes: {running_after_launch} (Discord kept per Valorant profile!)")

        print("\n=== Step 3: Valorant exits (entering 5s grace period) ===")
        sim_platform.set_processes([p for p in sim_platform.list_processes() if p.pid != 999])
        controller.poll_once(now=100.0)
        print(f"State: {controller.state.value} | Power: {sim_platform.active_power_plan.name} | DND: {sim_platform.focus_assist_enabled}")

        print("\n=== Step 4: Grace period elapses -> Reverting everything ===")
        controller.poll_once(now=106.0)
        running_after_revert = [p.name for p in sim_platform.list_processes()]
        print(f"State: {controller.state.value} | Power: {sim_platform.active_power_plan.name} | DND: {sim_platform.focus_assist_enabled}")
        print(f"Running processes after revert: {running_after_revert}")
        print(f"Actions performed: {sim_platform.action_log}")

    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="game-mode",
        description="Windows Auto Game-Mode Profile Switcher",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    # run
    p_run = sub.add_parser("run", help="Start watching for game processes continuously.")
    p_run.add_argument("-c", "--config", help="Path to config.json")
    p_run.add_argument("--dry-run", action="store_true", help="Log actions without mutating Windows settings.")
    p_run.add_argument("--tray", action="store_true", help="Run with a Windows System Tray icon.")
    p_run.add_argument("--log-level", choices=["DEBUG", "INFO", "WARNING", "ERROR"], help="Override log level.")
    p_run.set_defaults(func=_cmd_run)

    # status
    p_status = sub.add_parser("status", help="Show current Game Mode status.")
    p_status.add_argument("-c", "--config", help="Path to config.json")
    p_status.add_argument("--json", action="store_true", help="Output status as JSON.")
    p_status.set_defaults(func=_cmd_status)

    # activate
    p_act = sub.add_parser("activate", help="Manually activate Game Mode now.")
    p_act.add_argument("-c", "--config", help="Path to config.json")
    p_act.add_argument("--game", help="Optional configured game profile name to apply.")
    p_act.add_argument("--dry-run", action="store_true", help="Simulate activation without changing OS settings.")
    p_act.add_argument("--log-level", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    p_act.set_defaults(func=_cmd_activate)

    # revert
    p_rev = sub.add_parser("revert", help="Manually revert an active Game Mode session.")
    p_rev.add_argument("-c", "--config", help="Path to config.json")
    p_rev.add_argument("--dry-run", action="store_true", help="Simulate revert without changing OS settings.")
    p_rev.add_argument("--log-level", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    p_rev.set_defaults(func=_cmd_revert)

    # init-config
    p_init = sub.add_parser("init-config", help="Generate a default config.json file.")
    p_init.add_argument("-o", "--output", help="Destination path for config.json")
    p_init.add_argument("-f", "--force", action="store_true", help="Overwrite existing config file.")
    p_init.set_defaults(func=_cmd_init_config)

    # list-games
    p_list = sub.add_parser("list-games", help="List configured watched games.")
    p_list.add_argument("-c", "--config", help="Path to config.json")
    p_list.set_defaults(func=_cmd_list_games)

    # add-game
    p_add = sub.add_parser("add-game", help="Add or update a watched game in config.json.")
    p_add.add_argument("-c", "--config", help="Path to config.json")
    p_add.add_argument("--name", required=True, help="Display name (e.g., 'Valorant')")
    p_add.add_argument(
        "--process",
        required=True,
        action="append",
        help="Game executable name (repeatable, e.g., VALORANT-Win64-Shipping.exe)",
    )
    p_add.add_argument("--power-plan", help="Optional per-game power plan override.")
    p_add.add_argument("--keep", action="append", help="Background app to keep open for this game (repeatable).")
    p_add.set_defaults(func=_cmd_add_game)

    # remove-game
    p_rm = sub.add_parser("remove-game", help="Remove a watched game from config.json.")
    p_rm.add_argument("-c", "--config", help="Path to config.json")
    p_rm.add_argument("--name", required=True, help="Display name of the game to remove.")
    p_rm.set_defaults(func=_cmd_remove_game)

    # ui
    p_ui = sub.add_parser("ui", help="Open the on-demand Control Center settings & audit UI.")
    p_ui.add_argument("-c", "--config", help="Path to config.json")
    p_ui.add_argument("--dry-run", action="store_true", help="Run manual actions in dry-run mode.")
    p_ui.set_defaults(func=_cmd_ui)

    # audit
    p_audit = sub.add_parser("audit", help="Run read-only hardware & Windows gaming pre-flight checks.")
    p_audit.add_argument("-c", "--config", help="Path to config.json")
    p_audit.add_argument("--json", action="store_true", help="Output audit findings as JSON.")
    p_audit.set_defaults(func=_cmd_audit)

    # simulate
    p_sim = sub.add_parser("simulate", help="Run a safe dry-run simulation of a Valorant session.")
    p_sim.add_argument("-c", "--config", help="Path to config.json")
    p_sim.set_defaults(func=_cmd_simulate)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    install_crash_hooks(default_crash_log_path())
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        logger.error("[ERROR] CLI command failed: %s", exc)
        if sys.stderr is not None:
            print(f"Error: {exc}", file=sys.stderr)
        return 1
