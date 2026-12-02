"""Abstract platform interface for Auto Game-Mode Profile Switcher."""

from __future__ import annotations

from abc import ABC, abstractmethod

from game_mode.config import FocusAssistConfig, PowerConfig
from game_mode.models import (
    ClosedAppRecord,
    FocusAssistSnapshot,
    PausedUtilityRecord,
    PowerPlanInfo,
    ProcessInfo,
    RegistryValueSnapshot,
)


class PlatformBackend(ABC):
    """OS abstraction allowing Windows implementation and dry-run/test backends."""

    @abstractmethod
    def list_processes(self) -> list[ProcessInfo]:
        """Return currently running processes."""

    @abstractmethod
    def get_active_power_plan(self) -> PowerPlanInfo | None:
        """Return the currently active Windows power plan, if available."""

    @abstractmethod
    def list_power_plans(self) -> list[PowerPlanInfo]:
        """Return available Windows power plans."""

    @abstractmethod
    def set_power_plan(
        self,
        target: str,
        power_config: PowerConfig | None = None,
    ) -> PowerPlanInfo | None:
        """Activate a power plan by alias ('high_performance', 'ultimate_performance'),
        friendly name, or GUID. Returns the activated plan info."""

    @abstractmethod
    def restore_power_plan(self, plan: PowerPlanInfo) -> bool:
        """Restore a previously saved power plan."""

    @abstractmethod
    def enable_focus_assist(self, config: FocusAssistConfig) -> FocusAssistSnapshot:
        """Capture current Focus Assist / DND settings and enable Do Not Disturb."""

    @abstractmethod
    def restore_focus_assist(self, snapshot: FocusAssistSnapshot) -> bool:
        """Restore Focus Assist / DND to the captured snapshot."""

    @abstractmethod
    def close_application(
        self,
        process_name: str,
        processes: list[ProcessInfo],
        *,
        graceful_timeout: float = 5.0,
        force_kill: bool = True,
        relaunch: bool = True,
    ) -> ClosedAppRecord | None:
        """Close all processes belonging to an application and return a record for relaunch."""

    @abstractmethod
    def relaunch_application(self, record: ClosedAppRecord) -> bool:
        """Relaunch a previously closed application."""

    @abstractmethod
    def boost_game_processes(self, processes: list[ProcessInfo]) -> list[int]:
        """Raise game process priority to HIGH and disable EcoQoS power throttling.
        Returns the list of boosted PIDs."""

    @abstractmethod
    def boost_streaming_processes(self, processes: list[ProcessInfo]) -> list[int]:
        """Raise live streaming co-pilot process priority to ABOVE_NORMAL and disable EcoQoS.
        Returns the list of boosted PIDs."""

    @abstractmethod
    def restore_game_processes(self, pids: list[int]) -> list[int]:
        """Restore NORMAL priority and clear power throttling on still-running PIDs.
        Returns the list of restored PIDs."""

    @abstractmethod
    def pause_background_utilities(
        self, processes: list[ProcessInfo]
    ) -> list[PausedUtilityRecord]:
        """Gracefully pause GPU/disk-heavy utilities (e.g., Wallpaper Engine, OneDrive)
        without terminating them."""

    @abstractmethod
    def resume_background_utilities(self, records: list[PausedUtilityRecord]) -> list[str]:
        """Resume previously paused background utilities. Returns resumed utility names."""

    @abstractmethod
    def configure_game_dvr(self) -> list[RegistryValueSnapshot]:
        """Snapshot and disable silent background Game DVR while enabling Windows Game Mode."""

    @abstractmethod
    def restore_game_dvr(self, snapshots: list[RegistryValueSnapshot]) -> bool:
        """Restore captured GameBar / GameDVR / GameConfigStore registry values."""

    @abstractmethod
    def trim_background_ram(
        self,
        processes: list[ProcessInfo],
        *,
        skip_pids: set[int],
        skip_names: set[str],
    ) -> int:
        """Perform a one-shot working set trim on non-protected, non-game user processes.
        Returns the number of trimmed processes."""
