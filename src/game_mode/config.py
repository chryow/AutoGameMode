"""Configuration schema, defaults, validation, and JSON persistence."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from game_mode.paths import (
    default_config_path,
    default_state_path,
    resolve_runtime_dir,
)

# Built-in safelist of critical Windows system, driver, launcher, anti-cheat,
# peripheral, and user tray utility processes that must NEVER be closed by auto_close_heavy.
PROTECTED_SYSTEM_PROCESSES: frozenset[str] = frozenset(
    {
        "system",
        "system idle process",
        "registry",
        "memory compression",
        "smss.exe",
        "csrss.exe",
        "wininit.exe",
        "winlogon.exe",
        "services.exe",
        "lsass.exe",
        "lsaiso.exe",
        "svchost.exe",
        "fontdrvhost.exe",
        "dwm.exe",
        "explorer.exe",
        "sihost.exe",
        "taskhostw.exe",
        "ctfmon.exe",
        "conhost.exe",
        "dllhost.exe",
        "runtimebroker.exe",
        "searchindexer.exe",
        "shellexperiencehost.exe",
        "startmenuexperiencehost.exe",
        "textinputhost.exe",
        "securityhealthservice.exe",
        "securityhealthsystray.exe",
        "msmpeng.exe",
        "nissrv.exe",
        "audiodg.exe",
        "spoolsv.exe",
        "wlanext.exe",
        "wudfhost.exe",
        "dashost.exe",
        "ntoskrnl.exe",
        "nvcontainer.exe",
        "nvdisplay.container.exe",
        "amdrsserv.exe",
        "radeonsoftware.exe",
        "intelgraphicssoftware.exe",
        "arccontrol.exe",
        "arccontrolassist.exe",
        "oneapp.igcc.winservice.exe",
        "igfxem.exe",
        "igfxtray.exe",
        # Anti-cheat and game runtimes (e.g. Riot Vanguard, EasyAntiCheat, BattlEye, Steam)
        "vgc.exe",
        "vgtray.exe",
        "riotclientservices.exe",
        "riotclientux.exe",
        "easyanticheat.exe",
        "easyanticheat_eos.exe",
        "beservice.exe",
        "bedaisy.sys",
        "steam.exe",
        "steamservice.exe",
        "steamwebhelper.exe",
        "epicgameslauncher.exe",
        "battle.net.exe",
        # User tray utilities, audio managers, and gaming peripheral suites
        "smartdownloads.exe",
        "audioprofileswitcher.exe",
        "voicemeeter.exe",
        "voicemeeterpro.exe",
        "voicemeeter8.exe",
        "voicemeeter8x64.exe",
        "equalizerapo.exe",
        "peace.exe",
        "wavelink.exe",
        "lghub.exe",
        "lghub_agent.exe",
        "lghub_updater.exe",
        "razersynapse.exe",
        "razercentral.exe",
        "razerappengine.exe",
        "icue.exe",
        "steelseriesgg.exe",
        "steelseriesprism.exe",
        "steelseriessonar.exe",
        "streamdeck.exe",
        "elgatostreamdeck.exe",
        "rtss.exe",
        "msiafterburner.exe",
        "powertoys.exe",
        "autohotkey.exe",
        "autohotkey64.exe",
        "autohotkeyu64.exe",
        # Python / switcher itself
        "python.exe",
        "pythonw.exe",
        "python3.exe",
        "game-mode.exe",
        "autogamemode-win-x64.exe",
    }
)


def default_data_dir() -> Path:
    """Return the runtime directory for config, state, and log files."""
    return resolve_runtime_dir()


@dataclass
class PowerConfig:
    """Controls Windows power plan switching."""

    enabled: bool = True
    target_plan: str = "high_performance"
    create_if_missing: bool = True


@dataclass
class FocusAssistConfig:
    """Controls Windows Focus Assist / Do Not Disturb activation."""

    enabled: bool = True
    # "wnf", "registry", or "both"
    method: str = "both"
    # "fullscreen" (value 2) or "game" (value 1)
    wnf_mode: str = "fullscreen"


@dataclass
class GameEntry:
    """A watched game and optional per-game profile overrides."""

    name: str
    processes: list[str]
    enabled: bool = True
    power_plan: str | None = None
    extra_close_apps: list[str] = field(default_factory=list)
    keep_apps: list[str] = field(default_factory=list)

    def normalized_processes(self) -> set[str]:
        return {p.strip().lower() for p in self.processes if p.strip()}


@dataclass
class BackgroundAppRule:
    """Rule for closing (and optionally relaunching) a heavy background application."""

    process: str
    relaunch: bool = True
    graceful_timeout_seconds: float = 5.0
    force_kill: bool = True

    @property
    def normalized_process(self) -> str:
        return self.process.strip().lower()


DEFAULT_STREAMING_APPS: tuple[str, ...] = (
    "obs64.exe",
    "obs32.exe",
    "TikTok LIVE Studio.exe",
    "MediaSDK_Server.exe",
)

DEFAULT_VOICE_APPS: tuple[str, ...] = (
    "Discord.exe",
    "DiscordPTB.exe",
    "DiscordCanary.exe",
)

DEFAULT_HEAVY_SAFELIST: tuple[str, ...] = (
    "Discord.exe",
    "OBS64.exe",
    "SmartDownloads.exe",
    "AudioProfileSwitcher.exe",
)


@dataclass
class AutoCloseHeavyConfig:
    """Opt-in automatic closure of non-safelisted processes exceeding a memory threshold."""

    enabled: bool = False
    memory_threshold_mb: float = 1024.0
    relaunch: bool = True
    safelist: list[str] = field(default_factory=lambda: list(DEFAULT_HEAVY_SAFELIST))


def default_games() -> list[GameEntry]:
    base_keep = ["SmartDownloads.exe", "AudioProfileSwitcher.exe"]
    return [
        GameEntry(
            name="Valorant",
            processes=["VALORANT-Win64-Shipping.exe"],
            enabled=True,
            keep_apps=["Discord.exe", *base_keep],
        ),
        GameEntry(
            name="Apex Legends",
            processes=["r5apex.exe", "r5apex_dx12.exe"],
            enabled=True,
            keep_apps=["Discord.exe", *base_keep],
        ),
        GameEntry(
            name="KovaaK's",
            processes=["FPSAimTrainer-Win64-Shipping.exe"],
            enabled=True,
            keep_apps=["Discord.exe", *base_keep],
        ),
        GameEntry(
            name="Counter-Strike 2",
            processes=["cs2.exe"],
            enabled=False,
            keep_apps=list(base_keep),
        ),
        GameEntry(
            name="League of Legends",
            processes=["League of Legends.exe"],
            enabled=False,
            keep_apps=list(base_keep),
        ),
        GameEntry(
            name="Overwatch 2",
            processes=["Overwatch.exe"],
            enabled=False,
            keep_apps=list(base_keep),
        ),
        GameEntry(
            name="Fortnite",
            processes=["FortniteClient-Win64-Shipping.exe"],
            enabled=False,
            keep_apps=list(base_keep),
        ),
    ]


def default_close_apps() -> list[BackgroundAppRule]:
    return [
        BackgroundAppRule(process="chrome.exe", relaunch=True, graceful_timeout_seconds=5.0),
        BackgroundAppRule(process="msedge.exe", relaunch=True, graceful_timeout_seconds=5.0),
        BackgroundAppRule(process="Spotify.exe", relaunch=True, graceful_timeout_seconds=4.0),
        BackgroundAppRule(process="Slack.exe", relaunch=True, graceful_timeout_seconds=4.0),
        BackgroundAppRule(process="ms-teams.exe", relaunch=True, graceful_timeout_seconds=4.0),
        BackgroundAppRule(
            process="OneDrive.exe", relaunch=True, graceful_timeout_seconds=4.0, force_kill=False
        ),
        BackgroundAppRule(process="wallpaper64.exe", relaunch=True, graceful_timeout_seconds=3.0),
    ]


@dataclass
class AppConfig:
    """Top-level configuration for Auto Game-Mode Profile Switcher."""

    poll_interval_seconds: float = 2.0
    exit_grace_seconds: float = 10.0
    relaunch_delay_seconds: float = 1.5
    revert_on_exit: bool = True
    boost_game_priority: bool = True
    pause_background_utilities: bool = True
    disable_background_recording: bool = True
    trim_background_ram: bool = True
    streaming_apps: list[str] = field(default_factory=lambda: list(DEFAULT_STREAMING_APPS))
    voice_apps: list[str] = field(default_factory=lambda: list(DEFAULT_VOICE_APPS))
    state_file: str = field(default_factory=lambda: str(default_state_path()))
    log_level: str = "INFO"
    log_file: str | None = None
    power: PowerConfig = field(default_factory=PowerConfig)
    focus_assist: FocusAssistConfig = field(default_factory=FocusAssistConfig)
    games: list[GameEntry] = field(default_factory=default_games)
    close_apps: list[BackgroundAppRule] = field(default_factory=default_close_apps)
    auto_close_heavy: AutoCloseHeavyConfig = field(default_factory=AutoCloseHeavyConfig)

    def validate(self) -> None:
        """Validate configuration invariants and raise ValueError on invalid input."""
        if self.poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be > 0")
        if self.exit_grace_seconds < 0:
            raise ValueError("exit_grace_seconds must be >= 0")
        if self.relaunch_delay_seconds < 0:
            raise ValueError("relaunch_delay_seconds must be >= 0")
        if self.focus_assist.method not in {"wnf", "registry", "both"}:
            raise ValueError(
                f"focus_assist.method must be 'wnf', 'registry', or 'both', got {self.focus_assist.method!r}"
            )
        if self.focus_assist.wnf_mode not in {"fullscreen", "game"}:
            raise ValueError(
                f"focus_assist.wnf_mode must be 'fullscreen' or 'game', got {self.focus_assist.wnf_mode!r}"
            )
        if self.auto_close_heavy.memory_threshold_mb <= 0:
            raise ValueError("auto_close_heavy.memory_threshold_mb must be > 0")
        for game in self.games:
            if not game.name.strip():
                raise ValueError("Every game entry must have a non-empty name")
            if not any(p.strip() for p in game.processes):
                raise ValueError(f"Game {game.name!r} must specify at least one process name")
        if "\x00" in self.state_file:
            raise ValueError("state_file must not contain null bytes")
        if self.log_file is not None and "\x00" in self.log_file:
            raise ValueError("log_file must not contain null bytes")
        for app in self.close_apps:
            if not app.process.strip():
                raise ValueError("Every close_apps rule must specify a process name")
            if app.graceful_timeout_seconds < 0:
                raise ValueError(f"graceful_timeout_seconds for {app.process!r} must be >= 0")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> AppConfig:
        power_raw = raw.get("power", {})
        focus_raw = raw.get("focus_assist", {})
        heavy_raw = raw.get("auto_close_heavy", {})

        games_raw = raw.get("games")
        games = (
            [
                GameEntry(
                    name=str(g["name"]),
                    processes=[str(p) for p in g.get("processes", [])],
                    enabled=bool(g.get("enabled", True)),
                    power_plan=g.get("power_plan"),
                    extra_close_apps=[str(a) for a in g.get("extra_close_apps", [])],
                    keep_apps=[str(a) for a in g.get("keep_apps", [])],
                )
                for g in games_raw
            ]
            if games_raw is not None
            else default_games()
        )

        close_apps_raw = raw.get("close_apps")
        close_apps = (
            [
                BackgroundAppRule(
                    process=str(a["process"]) if isinstance(a, dict) else str(a),
                    relaunch=bool(a.get("relaunch", True)) if isinstance(a, dict) else True,
                    graceful_timeout_seconds=float(a.get("graceful_timeout_seconds", 5.0))
                    if isinstance(a, dict)
                    else 5.0,
                    force_kill=bool(a.get("force_kill", True)) if isinstance(a, dict) else True,
                )
                for a in close_apps_raw
            ]
            if close_apps_raw is not None
            else default_close_apps()
        )

        cfg = cls(
            poll_interval_seconds=float(raw.get("poll_interval_seconds", 2.0)),
            exit_grace_seconds=float(raw.get("exit_grace_seconds", 10.0)),
            relaunch_delay_seconds=float(raw.get("relaunch_delay_seconds", 1.5)),
            revert_on_exit=bool(raw.get("revert_on_exit", True)),
            boost_game_priority=bool(raw.get("boost_game_priority", True)),
            pause_background_utilities=bool(raw.get("pause_background_utilities", True)),
            disable_background_recording=bool(raw.get("disable_background_recording", True)),
            trim_background_ram=bool(raw.get("trim_background_ram", True)),
            streaming_apps=[
                str(s) for s in raw.get("streaming_apps", list(DEFAULT_STREAMING_APPS))
            ],
            voice_apps=[
                str(v) for v in raw.get("voice_apps", list(DEFAULT_VOICE_APPS))
            ],
            state_file=str(raw.get("state_file") or default_state_path()),
            log_level=str(raw.get("log_level", "INFO")).upper(),
            log_file=raw.get("log_file"),
            power=PowerConfig(
                enabled=bool(power_raw.get("enabled", True)),
                target_plan=str(power_raw.get("target_plan", "high_performance")),
                create_if_missing=bool(power_raw.get("create_if_missing", True)),
            ),
            focus_assist=FocusAssistConfig(
                enabled=bool(focus_raw.get("enabled", True)),
                method=str(focus_raw.get("method", "both")).lower(),
                wnf_mode=str(focus_raw.get("wnf_mode", "fullscreen")).lower(),
            ),
            games=games,
            close_apps=close_apps,
            auto_close_heavy=AutoCloseHeavyConfig(
                enabled=bool(heavy_raw.get("enabled", False)),
                memory_threshold_mb=float(heavy_raw.get("memory_threshold_mb", 1024.0)),
                relaunch=bool(heavy_raw.get("relaunch", True)),
                safelist=[str(s) for s in heavy_raw.get("safelist", list(DEFAULT_HEAVY_SAFELIST))],
            ),
        )
        cfg.validate()
        return cfg

    def normalized_streaming_apps(self) -> set[str]:
        return {s.strip().lower() for s in self.streaming_apps if s.strip()}

    def normalized_voice_apps(self) -> set[str]:
        return {v.strip().lower() for v in self.voice_apps if v.strip()}

    def protected_realtime_apps(self) -> set[str]:
        """Return normalized names of live streaming & voice apps that must never be closed or trimmed."""
        return self.normalized_streaming_apps() | self.normalized_voice_apps()

    def effective_safelist(self) -> set[str]:
        """Return normalized process names that auto_close_heavy must never touch."""
        safe = set(PROTECTED_SYSTEM_PROCESSES) | self.protected_realtime_apps()
        for item in self.auto_close_heavy.safelist:
            if item.strip():
                safe.add(item.strip().lower())
        for game in self.games:
            safe.update(game.normalized_processes())
        return safe


def load_config(path: str | Path | None = None) -> AppConfig:
    """Load AppConfig from JSON file, or return defaults if path doesn't exist."""
    target = Path(path) if path is not None else default_config_path()
    if not target.exists():
        if path is not None:
            raise FileNotFoundError(f"Configuration file not found: {target}")
        return AppConfig()
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Configuration file must contain a JSON object: {target}")
    return AppConfig.from_dict(data)


def save_config(config: AppConfig, path: str | Path | None = None) -> Path:
    """Write AppConfig to JSON atomically with symlink protection."""
    config.validate()
    target = Path(path) if path is not None else default_config_path()
    if target.is_symlink():
        raise ValueError(f"Refusing to overwrite symlinked config file: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    if tmp.is_symlink():
        raise ValueError(f"Refusing to write to symlinked temporary config file: {tmp}")
    tmp.write_text(json.dumps(config.to_dict(), indent=2) + "\n", encoding="utf-8")
    if os.name == "posix":
        os.chmod(tmp, 0o600)
    os.replace(tmp, target)
    return target
