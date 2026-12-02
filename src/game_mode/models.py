"""Core data models for Auto Game-Mode Profile Switcher."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class SwitcherState(str, Enum):
    """High-level lifecycle state of the Game-Mode controller."""

    IDLE = "idle"
    ACTIVE = "active"
    PENDING_REVERT = "pending_revert"
    MANUAL_ACTIVE = "manual_active"
    PAUSED = "paused"


@dataclass(frozen=True)
class ProcessInfo:
    """Snapshot of a running OS process."""

    pid: int
    name: str
    exe: str | None = None
    cmdline: tuple[str, ...] = ()
    cwd: str | None = None
    memory_mb: float = 0.0
    ppid: int | None = None

    @property
    def normalized_name(self) -> str:
        return self.name.strip().lower()


@dataclass(frozen=True)
class PowerPlanInfo:
    """Represents a Windows power scheme."""

    guid: str
    name: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PowerPlanInfo:
        return cls(guid=str(data["guid"]), name=str(data["name"]))


@dataclass(frozen=True)
class FocusAssistSnapshot:
    """Captured Windows Focus Assist / Do Not Disturb state before modification."""

    wnf_quiet_moment: int | None = None
    wnf_active_profile: int | None = None
    toasts_enabled_existed: bool = False
    toasts_enabled_value: int | None = None
    method_used: str = "both"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FocusAssistSnapshot:
        return cls(
            wnf_quiet_moment=data.get("wnf_quiet_moment"),
            wnf_active_profile=data.get("wnf_active_profile"),
            toasts_enabled_existed=bool(data.get("toasts_enabled_existed", False)),
            toasts_enabled_value=data.get("toasts_enabled_value"),
            method_used=str(data.get("method_used", "both")),
        )


@dataclass(frozen=True)
class PausedUtilityRecord:
    """Tracks a background utility paused gracefully (e.g., Wallpaper Engine, OneDrive)."""

    utility: str
    process_name: str
    exe: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PausedUtilityRecord:
        return cls(
            utility=str(data["utility"]),
            process_name=str(data["process_name"]),
            exe=str(data["exe"]),
        )


@dataclass(frozen=True)
class RegistryValueSnapshot:
    """Captured HKCU DWORD registry value prior to modification."""

    subkey: str
    value_name: str
    existed: bool
    previous_value: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RegistryValueSnapshot:
        prev = data.get("previous_value")
        return cls(
            subkey=str(data["subkey"]),
            value_name=str(data["value_name"]),
            existed=bool(data.get("existed", False)),
            previous_value=int(prev) if prev is not None else None,
        )


@dataclass
class ClosedAppRecord:
    """Tracks an application closed by Game Mode so it can optionally be relaunched."""

    name: str
    exe: str | None = None
    cmdline: list[str] = field(default_factory=list)
    cwd: str | None = None
    relaunch: bool = True
    closed_pids: list[int] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ClosedAppRecord:
        return cls(
            name=str(data["name"]),
            exe=data.get("exe"),
            cmdline=[str(arg) for arg in data.get("cmdline", [])],
            cwd=data.get("cwd"),
            relaunch=bool(data.get("relaunch", True)),
            closed_pids=[int(pid) for pid in data.get("closed_pids", [])],
        )


@dataclass
class SessionSnapshot:
    """Persisted snapshot of pre-game system settings for reliable revert & crash recovery."""

    active: bool
    triggered_by: str
    game_processes: list[str] = field(default_factory=list)
    activated_at: str = ""
    manual: bool = False
    previous_power_plan: PowerPlanInfo | None = None
    applied_power_plan: PowerPlanInfo | None = None
    previous_focus_assist: FocusAssistSnapshot | None = None
    closed_apps: list[ClosedAppRecord] = field(default_factory=list)
    boosted_game_pids: list[int] = field(default_factory=list)
    boosted_streaming_pids: list[int] = field(default_factory=list)
    paused_utilities: list[PausedUtilityRecord] = field(default_factory=list)
    previous_game_dvr: list[RegistryValueSnapshot] = field(default_factory=list)
    trimmed_process_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "triggered_by": self.triggered_by,
            "game_processes": list(self.game_processes),
            "activated_at": self.activated_at,
            "manual": self.manual,
            "previous_power_plan": (
                self.previous_power_plan.to_dict() if self.previous_power_plan else None
            ),
            "applied_power_plan": (
                self.applied_power_plan.to_dict() if self.applied_power_plan else None
            ),
            "previous_focus_assist": (
                self.previous_focus_assist.to_dict() if self.previous_focus_assist else None
            ),
            "closed_apps": [app.to_dict() for app in self.closed_apps],
            "boosted_game_pids": [int(pid) for pid in self.boosted_game_pids],
            "boosted_streaming_pids": [int(pid) for pid in self.boosted_streaming_pids],
            "paused_utilities": [u.to_dict() for u in self.paused_utilities],
            "previous_game_dvr": [r.to_dict() for r in self.previous_game_dvr],
            "trimmed_process_count": int(self.trimmed_process_count),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SessionSnapshot:
        prev_power = data.get("previous_power_plan")
        app_power = data.get("applied_power_plan")
        prev_focus = data.get("previous_focus_assist")
        return cls(
            active=bool(data.get("active", False)),
            triggered_by=str(data.get("triggered_by", "")),
            game_processes=[str(p) for p in data.get("game_processes", [])],
            activated_at=str(data.get("activated_at", "")),
            manual=bool(data.get("manual", False)),
            previous_power_plan=PowerPlanInfo.from_dict(prev_power) if prev_power else None,
            applied_power_plan=PowerPlanInfo.from_dict(app_power) if app_power else None,
            previous_focus_assist=(
                FocusAssistSnapshot.from_dict(prev_focus) if prev_focus else None
            ),
            closed_apps=[ClosedAppRecord.from_dict(a) for a in data.get("closed_apps", [])],
            boosted_game_pids=[int(pid) for pid in data.get("boosted_game_pids", [])],
            boosted_streaming_pids=[int(pid) for pid in data.get("boosted_streaming_pids", [])],
            paused_utilities=[
                PausedUtilityRecord.from_dict(u) for u in data.get("paused_utilities", [])
            ],
            previous_game_dvr=[
                RegistryValueSnapshot.from_dict(r) for r in data.get("previous_game_dvr", [])
            ],
            trimmed_process_count=int(data.get("trimmed_process_count", 0)),
        )
