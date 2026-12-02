"""Comprehensive state machine tests for GameModeController."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from game_mode.config import (
    AppConfig,
    AutoCloseHeavyConfig,
    BackgroundAppRule,
    GameEntry,
)
from game_mode.models import (
    ClosedAppRecord,
    FocusAssistSnapshot,
    PowerPlanInfo,
    ProcessInfo,
    SessionSnapshot,
    SwitcherState,
)
from game_mode.platform.dry_run import DryRunPlatform
from game_mode.state import StateStore
from game_mode.watcher import GameModeController


def _make_proc(pid: int, name: str, *, mem: float = 100.0, ppid: int = 1) -> ProcessInfo:
    exe = rf"C:\Apps\{name}"
    return ProcessInfo(pid=pid, ppid=ppid, name=name, exe=exe, cmdline=(exe,), memory_mb=mem)


class TestGameModeController(unittest.TestCase):
    def _build_env(
        self,
        tmpdir: str,
        *,
        cfg: AppConfig | None = None,
        initial_procs: list[ProcessInfo] | None = None,
    ) -> tuple[GameModeController, DryRunPlatform, StateStore]:
        config = cfg or AppConfig(
            exit_grace_seconds=10.0,
            relaunch_delay_seconds=0.0,
            games=[
                GameEntry(
                    name="Valorant",
                    processes=["VALORANT-Win64-Shipping.exe"],
                    keep_apps=["Discord.exe"],
                ),
                GameEntry(
                    name="CS2",
                    processes=["cs2.exe"],
                    power_plan="ultimate_performance",
                    extra_close_apps=["Telegram.exe"],
                ),
            ],
            close_apps=[
                BackgroundAppRule(process="chrome.exe", relaunch=True),
                BackgroundAppRule(process="Spotify.exe", relaunch=True),
                BackgroundAppRule(process="Slack.exe", relaunch=False),
                BackgroundAppRule(process="OneDrive.exe", relaunch=False),
            ],
        )
        store = StateStore(Path(tmpdir) / "state.json")
        platform = DryRunPlatform(processes=initial_procs or [])
        controller = GameModeController(config, platform, store, sleeper=lambda _: None)
        return controller, platform, store

    def test_full_valorant_lifecycle_activate_grace_and_revert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            desktop = [
                _make_proc(10, "chrome.exe", mem=600),
                _make_proc(11, "Spotify.exe", mem=250),
                _make_proc(12, "OneDrive.exe", mem=120),
                _make_proc(13, "Discord.exe", mem=200),
                _make_proc(14, "Slack.exe", mem=310),
            ]
            ctrl, plat, store = self._build_env(tmp, initial_procs=desktop)

            # 1. Idle tick
            self.assertEqual(ctrl.poll_once(now=0.0), SwitcherState.IDLE)
            self.assertEqual(plat.active_power_plan.name, "Balanced")
            self.assertFalse(plat.focus_assist_enabled)

            # 2. Valorant launches
            plat.set_processes(desktop + [_make_proc(99, "VALORANT-Win64-Shipping.exe", mem=3000)])
            self.assertEqual(ctrl.poll_once(now=2.0), SwitcherState.ACTIVE)
            self.assertEqual(plat.active_power_plan.name, "High performance")
            self.assertTrue(plat.focus_assist_enabled)

            # Chrome, Spotify, Slack closed; Discord kept via keep_apps; OneDrive paused without killing!
            remaining = {p.name for p in plat.list_processes()}
            self.assertEqual(remaining, {"Discord.exe", "OneDrive.exe", "VALORANT-Win64-Shipping.exe"})
            self.assertEqual([u.utility for u in plat.paused_utilities], ["onedrive"])
            self.assertIn(99, plat.boosted_pids)
            self.assertIsNotNone(store.load())

            # 3. Valorant exits -> enters PENDING_REVERT (does NOT revert early!)
            plat.set_processes([p for p in plat.list_processes() if p.pid != 99])
            self.assertEqual(ctrl.poll_once(now=50.0), SwitcherState.PENDING_REVERT)
            self.assertEqual(plat.active_power_plan.name, "High performance")
            self.assertTrue(plat.focus_assist_enabled)

            # 4. Still within 10s grace period at t=59.0
            self.assertEqual(ctrl.poll_once(now=59.0), SwitcherState.PENDING_REVERT)

            # 5. Grace period expires at t=60.0 -> reverts everything!
            self.assertEqual(ctrl.poll_once(now=60.0), SwitcherState.IDLE)
            self.assertEqual(plat.active_power_plan.name, "Balanced")
            self.assertFalse(plat.focus_assist_enabled)
            self.assertEqual(plat.resumed_utilities, ["onedrive"])
            self.assertIsNone(store.load())

            # Chrome & Spotify relaunched; Slack (relaunch=False) stays closed
            relaunched = {r.name for r in plat.relaunched_records}
            self.assertEqual(relaunched, {"chrome.exe", "Spotify.exe"})

    def test_relaunch_within_grace_period_cancels_revert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, plat, _ = self._build_env(tmp, initial_procs=[_make_proc(10, "chrome.exe")])
            plat.set_processes([_make_proc(10, "chrome.exe"), _make_proc(99, "VALORANT-Win64-Shipping.exe")])
            ctrl.poll_once(now=0.0)
            self.assertEqual(ctrl.state, SwitcherState.ACTIVE)

            # Game disappears briefly (e.g., client restart)
            plat.set_processes([])
            self.assertEqual(ctrl.poll_once(now=10.0), SwitcherState.PENDING_REVERT)

            # Game returns before grace expires
            plat.set_processes([_make_proc(100, "VALORANT-Win64-Shipping.exe")])
            self.assertEqual(ctrl.poll_once(now=15.0), SwitcherState.ACTIVE)
            self.assertEqual(plat.active_power_plan.name, "High performance")
            self.assertEqual(len(plat.relaunched_records), 0)

    def test_multi_game_transition_stays_active_until_all_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, plat, _ = self._build_env(tmp)
            plat.set_processes([_make_proc(1, "VALORANT-Win64-Shipping.exe")])
            ctrl.poll_once(now=0.0)
            self.assertEqual(ctrl.state, SwitcherState.ACTIVE)

            # User launches CS2 before closing Valorant
            plat.set_processes([_make_proc(1, "VALORANT-Win64-Shipping.exe"), _make_proc(2, "cs2.exe")])
            ctrl.poll_once(now=5.0)
            self.assertEqual(ctrl.state, SwitcherState.ACTIVE)

            # Valorant closes, CS2 still running -> stays ACTIVE
            plat.set_processes([_make_proc(2, "cs2.exe")])
            ctrl.poll_once(now=10.0)
            self.assertEqual(ctrl.state, SwitcherState.ACTIVE)
            self.assertEqual(plat.active_power_plan.name, "High performance")

            # CS2 closes -> grace then IDLE
            plat.set_processes([])
            self.assertEqual(ctrl.poll_once(now=20.0), SwitcherState.PENDING_REVERT)
            self.assertEqual(ctrl.poll_once(now=31.0), SwitcherState.IDLE)
            self.assertEqual(plat.active_power_plan.name, "Balanced")

    def test_per_game_power_plan_override_and_extra_close_apps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            procs = [
                _make_proc(10, "Telegram.exe"),
                _make_proc(20, "cs2.exe"),
            ]
            ctrl, plat, _ = self._build_env(tmp, initial_procs=procs)
            ctrl.poll_once(now=0.0)
            # CS2 overrides power_plan to ultimate_performance (duplicated automatically!) and closes Telegram
            self.assertEqual(plat.active_power_plan.name, "Ultimate Performance")
            self.assertIn("power:duplicate:Ultimate Performance", plat.action_log)
            self.assertNotIn("Telegram.exe", {p.name for p in plat.list_processes()})

    def test_auto_close_heavy_uses_aggregate_ram_and_respects_safelist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(
                exit_grace_seconds=0.0,
                relaunch_delay_seconds=0.0,
                games=[GameEntry(name="Valorant", processes=["VALORANT-Win64-Shipping.exe"])],
                close_apps=[],
                auto_close_heavy=AutoCloseHeavyConfig(
                    enabled=True,
                    memory_threshold_mb=1000.0,
                    relaunch=True,
                    safelist=["OBS64.exe"],
                ),
            )
            procs = [
                # Heavy multi-process app (600 + 550 = 1150 MB >= 1000 MB) -> should close
                _make_proc(1, "HeavyApp.exe", mem=600.0),
                _make_proc(2, "HeavyApp.exe", mem=550.0, ppid=1),
                # Light app (300 MB < 1000 MB) -> should stay open
                _make_proc(3, "Notepad.exe", mem=300.0),
                # Safelisted heavy app -> must NEVER close
                _make_proc(4, "OBS64.exe", mem=1800.0),
                # Built-in protected Windows & Vanguard processes -> must NEVER close
                _make_proc(5, "explorer.exe", mem=1500.0),
                _make_proc(6, "vgc.exe", mem=1500.0),
                # The game itself -> must NEVER close
                _make_proc(7, "VALORANT-Win64-Shipping.exe", mem=3500.0),
            ]
            ctrl, plat, _ = self._build_env(tmp, cfg=cfg, initial_procs=procs)
            ctrl.poll_once(now=0.0)

            remaining = {p.name for p in plat.list_processes()}
            self.assertNotIn("HeavyApp.exe", remaining)
            self.assertIn("Notepad.exe", remaining)
            self.assertIn("OBS64.exe", remaining)
            self.assertIn("explorer.exe", remaining)
            self.assertIn("vgc.exe", remaining)
            self.assertIn("VALORANT-Win64-Shipping.exe", remaining)

    def test_crash_recovery_reverts_stale_state_when_no_game_running(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, plat, store = self._build_env(tmp, initial_procs=[])
            # Simulate previous run left PC in High Performance + DND before crashing
            plat.active_power_plan = PowerPlanInfo("8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c", "High performance")
            plat.focus_assist_enabled = True
            store.save(
                SessionSnapshot(
                    active=True,
                    triggered_by="Valorant (VALORANT-Win64-Shipping.exe)",
                    activated_at="2026-12-01T10:00:00+00:00",
                    previous_power_plan=PowerPlanInfo("381b4222-f694-41f0-9685-ff5bb260df2e", "Balanced"),
                    applied_power_plan=plat.active_power_plan,
                    previous_focus_assist=FocusAssistSnapshot(method_used="both"),
                    closed_apps=[ClosedAppRecord(name="chrome.exe", exe=r"C:\chrome.exe", relaunch=True)],
                )
            )

            recovered = ctrl.recover_if_needed()
            self.assertTrue(recovered)
            self.assertEqual(ctrl.state, SwitcherState.IDLE)
            self.assertEqual(plat.active_power_plan.name, "Balanced")
            self.assertFalse(plat.focus_assist_enabled)
            self.assertIsNone(store.load())
            self.assertEqual([r.name for r in plat.relaunched_records], ["chrome.exe"])

    def test_crash_recovery_adopts_session_when_game_is_still_running(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, plat, store = self._build_env(
                tmp,
                initial_procs=[_make_proc(99, "VALORANT-Win64-Shipping.exe")],
            )
            plat.active_power_plan = PowerPlanInfo("8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c", "High performance")
            plat.focus_assist_enabled = True
            store.save(
                SessionSnapshot(
                    active=True,
                    triggered_by="Valorant (VALORANT-Win64-Shipping.exe)",
                    previous_power_plan=PowerPlanInfo("381b4222-f694-41f0-9685-ff5bb260df2e", "Balanced"),
                    applied_power_plan=plat.active_power_plan,
                    previous_focus_assist=FocusAssistSnapshot(method_used="both"),
                )
            )

            recovered = ctrl.recover_if_needed()
            self.assertTrue(recovered)
            self.assertEqual(ctrl.state, SwitcherState.ACTIVE)
            # Still High Performance, and retains original Balanced plan for later revert!
            self.assertEqual(plat.active_power_plan.name, "High performance")
            assert ctrl.snapshot is not None
            assert ctrl.snapshot.previous_power_plan is not None
            self.assertEqual(ctrl.snapshot.previous_power_plan.name, "Balanced")

    def test_pause_resume_and_manual_activation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, plat, _ = self._build_env(tmp, initial_procs=[_make_proc(99, "VALORANT-Win64-Shipping.exe")])
            ctrl.pause()
            self.assertEqual(ctrl.state, SwitcherState.PAUSED)
            # Poll does not activate while paused
            ctrl.poll_once(now=0.0)
            self.assertEqual(ctrl.state, SwitcherState.PAUSED)
            self.assertEqual(plat.active_power_plan.name, "Balanced")

            ctrl.resume()
            self.assertEqual(ctrl.state, SwitcherState.IDLE)

            # Manual activation stays active even if no game is running
            plat.set_processes([])
            ctrl.activate_manual()
            self.assertEqual(ctrl.state, SwitcherState.MANUAL_ACTIVE)
            self.assertEqual(plat.active_power_plan.name, "High performance")
            ctrl.poll_once(now=10.0)
            self.assertEqual(ctrl.state, SwitcherState.MANUAL_ACTIVE)

            self.assertTrue(ctrl.revert())
            self.assertEqual(ctrl.state, SwitcherState.IDLE)
            self.assertEqual(plat.active_power_plan.name, "Balanced")


if __name__ == "__main__":
    unittest.main()
