"""Dry-run and simulated platform backend for safe testing on any OS."""

from __future__ import annotations

import logging
from typing import Callable

from game_mode.config import FocusAssistConfig, PowerConfig
from game_mode.models import (
    ClosedAppRecord,
    FocusAssistSnapshot,
    PowerPlanInfo,
    ProcessInfo,
)
from game_mode.platform.base import PlatformBackend
from game_mode.platform.windows import (
    POWER_PLAN_ALIASES,
    build_relaunch_command,
    pick_primary_launch_process,
    resolve_power_plan_target,
)

logger = logging.getLogger(__name__)


class DryRunPlatform(PlatformBackend):
    """Non-destructive backend that simulates Windows power plans, Focus Assist, and processes.

    Can either inspect real OS processes (via psutil if available) or run with an injected
    in-memory process list for deterministic testing and `game-mode simulate`.
    """

    def __init__(
        self,
        *,
        initial_power_plan: PowerPlanInfo | None = None,
        available_plans: list[PowerPlanInfo] | None = None,
        processes: list[ProcessInfo] | None = None,
        process_provider: Callable[[], list[ProcessInfo]] | None = None,
        initial_focus_assist: FocusAssistSnapshot | None = None,
    ) -> None:
        self.available_plans: list[PowerPlanInfo] = (
            list(available_plans)
            if available_plans is not None
            else [
                PowerPlanInfo("381b4222-f694-41f0-9685-ff5bb260df2e", "Balanced"),
                PowerPlanInfo("8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c", "High performance"),
                PowerPlanInfo("a1841308-3541-4fab-bc81-f71556f20b4a", "Power saver"),
            ]
        )
        self.active_power_plan: PowerPlanInfo = (
            initial_power_plan or self.available_plans[0]
        )
        self.focus_assist_enabled: bool = False
        self.focus_assist_state: FocusAssistSnapshot = (
            initial_focus_assist
            or FocusAssistSnapshot(
                wnf_quiet_moment=0,
                wnf_active_profile=0,
                toasts_enabled_existed=True,
                toasts_enabled_value=1,
                method_used="both",
            )
        )
        self._processes: list[ProcessInfo] | None = list(processes) if processes is not None else None
        self._process_provider = process_provider
        self.action_log: list[str] = []
        self.relaunched_records: list[ClosedAppRecord] = []

    def set_processes(self, processes: list[ProcessInfo]) -> None:
        """Replace the in-memory process table (useful for tests & simulation)."""
        self._processes = list(processes)

    def list_processes(self) -> list[ProcessInfo]:
        if self._process_provider is not None:
            return list(self._process_provider())
        if self._processes is not None:
            return list(self._processes)
        # Fallback to live psutil inspection if available
        try:
            import psutil

            out: list[ProcessInfo] = []
            for proc in psutil.process_iter(["pid", "ppid", "name", "exe", "cmdline", "cwd", "memory_info"]):
                try:
                    info = proc.info
                    mem = info.get("memory_info")
                    out.append(
                        ProcessInfo(
                            pid=int(info["pid"]),
                            ppid=int(info["ppid"]) if info.get("ppid") is not None else None,
                            name=str(info.get("name") or ""),
                            exe=info.get("exe"),
                            cmdline=tuple(str(x) for x in (info.get("cmdline") or [])),
                            cwd=info.get("cwd"),
                            memory_mb=(mem.rss / (1024 * 1024)) if mem else 0.0,
                        )
                    )
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                    continue
            return out
        except ImportError:
            return []

    def get_active_power_plan(self) -> PowerPlanInfo | None:
        return self.active_power_plan

    def list_power_plans(self) -> list[PowerPlanInfo]:
        return list(self.available_plans)

    def set_power_plan(
        self,
        target: str,
        power_config: PowerConfig | None = None,
    ) -> PowerPlanInfo | None:
        matched, dup_guid = resolve_power_plan_target(target, self.available_plans)
        create_if_missing = power_config.create_if_missing if power_config else True

        if matched is None and dup_guid and create_if_missing:
            alias = POWER_PLAN_ALIASES.get(target.strip().lower())
            name = alias[1] if alias else target
            matched = PowerPlanInfo(guid=dup_guid, name=name)
            self.available_plans.append(matched)
            self.action_log.append(f"power:duplicate:{matched.name}")

        if matched is None:
            logger.warning("[DRY-RUN] Power plan %r not found.", target)
            return None

        self.active_power_plan = matched
        self.action_log.append(f"power:set:{matched.name}")
        logger.info("[DRY-RUN] Switched power plan to %s (%s)", matched.name, matched.guid)
        return matched

    def restore_power_plan(self, plan: PowerPlanInfo) -> bool:
        self.active_power_plan = plan
        self.action_log.append(f"power:restore:{plan.name}")
        logger.info("[DRY-RUN] Restored power plan to %s (%s)", plan.name, plan.guid)
        return True

    def enable_focus_assist(self, config: FocusAssistConfig) -> FocusAssistSnapshot:
        captured = FocusAssistSnapshot(
            wnf_quiet_moment=self.focus_assist_state.wnf_quiet_moment,
            wnf_active_profile=self.focus_assist_state.wnf_active_profile,
            toasts_enabled_existed=self.focus_assist_state.toasts_enabled_existed,
            toasts_enabled_value=self.focus_assist_state.toasts_enabled_value,
            method_used=config.method,
        )
        self.focus_assist_enabled = True
        self.action_log.append(f"focus_assist:enable:{config.method}:{config.wnf_mode}")
        logger.info(
            "[DRY-RUN] Enabled Focus Assist / DND (method=%s, wnf_mode=%s)",
            config.method,
            config.wnf_mode,
        )
        return captured

    def restore_focus_assist(self, snapshot: FocusAssistSnapshot) -> bool:
        self.focus_assist_enabled = False
        self.focus_assist_state = snapshot
        self.action_log.append(f"focus_assist:restore:{snapshot.method_used}")
        logger.info("[DRY-RUN] Restored Focus Assist / DND to previous state.")
        return True

    def close_application(
        self,
        process_name: str,
        processes: list[ProcessInfo],
        *,
        graceful_timeout: float = 5.0,
        force_kill: bool = True,
        relaunch: bool = True,
    ) -> ClosedAppRecord | None:
        if not processes:
            return None
        primary = pick_primary_launch_process(processes)
        cmdline = build_relaunch_command(primary) if primary else []
        pids = [p.pid for p in processes]

        if self._processes is not None:
            pid_set = set(pids)
            self._processes = [p for p in self._processes if p.pid not in pid_set]

        self.action_log.append(f"app:close:{process_name}")
        logger.info(
            "[DRY-RUN] Closed %s (%d process(es), relaunch=%s)",
            process_name,
            len(pids),
            relaunch,
        )
        return ClosedAppRecord(
            name=process_name,
            exe=primary.exe if primary else None,
            cmdline=cmdline,
            cwd=primary.cwd if primary else None,
            relaunch=relaunch,
            closed_pids=pids,
        )

    def relaunch_application(self, record: ClosedAppRecord) -> bool:
        if not record.relaunch:
            return False
        if not (record.cmdline or record.exe):
            return False

        # Skip if already present in simulated process list
        if self._processes is not None:
            if any(p.normalized_name == record.name.strip().lower() for p in self._processes):
                self.action_log.append(f"app:relaunch_skipped_running:{record.name}")
                return True
            next_pid = max((p.pid for p in self._processes), default=1000) + 1
            self._processes.append(
                ProcessInfo(
                    pid=next_pid,
                    name=record.name,
                    exe=record.exe,
                    cmdline=tuple(record.cmdline),
                    cwd=record.cwd,
                    memory_mb=150.0,
                )
            )

        self.relaunched_records.append(record)
        self.action_log.append(f"app:relaunch:{record.name}")
        logger.info("[DRY-RUN] Relaunched %s", record.name)
        return True
