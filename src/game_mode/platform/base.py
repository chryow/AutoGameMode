"""Abstract platform interface for Auto Game-Mode Profile Switcher."""

from __future__ import annotations

from abc import ABC, abstractmethod

from game_mode.config import FocusAssistConfig, PowerConfig
from game_mode.models import (
    ClosedAppRecord,
    FocusAssistSnapshot,
    PowerPlanInfo,
    ProcessInfo,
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
