"""Tests for Windows powercfg parsing, plan resolution, and primary process selection."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from game_mode.models import PowerPlanInfo, ProcessInfo
from game_mode.platform.windows import (
    WNF_SHEL_QUIET_MOMENT_SHELL_MODE_CHANGED,
    WNF_SHEL_QUIETHOURS_ACTIVE_PROFILE_CHANGED,
    build_relaunch_command,
    parse_powercfg_list,
    parse_powercfg_scheme,
    pick_primary_launch_process,
    resolve_power_plan_target,
)


class TestWindowsParsing(unittest.TestCase):
    def test_parse_english_and_localized_powercfg_active_scheme(self) -> None:
        en = "Power Scheme GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (Balanced)\n"
        plan = parse_powercfg_scheme(en)
        self.assertEqual(
            plan,
            PowerPlanInfo("381b4222-f694-41f0-9685-ff5bb260df2e", "Balanced"),
        )

        # German / Japanese localized Windows output
        de = "GUID des Energieschemas: 8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c  (Höchstleistung)\n"
        plan_de = parse_powercfg_scheme(de)
        self.assertEqual(
            plan_de,
            PowerPlanInfo("8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c", "Höchstleistung"),
        )

    def test_parse_powercfg_list(self) -> None:
        output = """
Existing Power Schemes (* Active)
-----------------------------------
Power Scheme GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (Balanced) *
Power Scheme GUID: 8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c  (High performance)
Power Scheme GUID: a1841308-3541-4fab-bc81-f71556f20b4a  (Power saver)
"""
        plans = parse_powercfg_list(output)
        self.assertEqual(len(plans), 3)
        self.assertEqual(plans[0].name, "Balanced")
        self.assertEqual(plans[1].guid, "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c")

    def test_resolve_power_plan_target_by_alias_name_and_guid(self) -> None:
        plans = [
            PowerPlanInfo("381b4222-f694-41f0-9685-ff5bb260df2e", "Balanced"),
            PowerPlanInfo("8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c", "High performance"),
            PowerPlanInfo("11111111-2222-3333-4444-555555555555", "AMD Ryzen High Performance"),
        ]
        matched, dup = resolve_power_plan_target("high_performance", plans)
        self.assertEqual(matched, plans[1])
        self.assertEqual(dup, "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c")

        # Missing Ultimate Performance returns duplicate GUID for powercfg /duplicatescheme
        matched_ult, dup_ult = resolve_power_plan_target("ultimate_performance", plans)
        self.assertIsNone(matched_ult)
        self.assertEqual(dup_ult, "e9a42b02-d5df-448d-aa00-03f14749eb61")

        # Custom plan by friendly name
        matched_custom, _ = resolve_power_plan_target("AMD Ryzen High Performance", plans)
        self.assertEqual(matched_custom, plans[2])

        # Custom plan by raw GUID
        matched_guid, _ = resolve_power_plan_target("11111111-2222-3333-4444-555555555555", plans)
        self.assertEqual(matched_guid, plans[2])

    def test_pick_primary_launch_process_skips_chromium_helpers(self) -> None:
        chrome_exe = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
        procs = [
            ProcessInfo(
                pid=2002,
                ppid=2000,
                name="chrome.exe",
                exe=chrome_exe,
                cmdline=(chrome_exe, "--type=renderer", "--lang=en-US"),
                memory_mb=320.0,
            ),
            ProcessInfo(
                pid=2003,
                ppid=2000,
                name="chrome.exe",
                exe=chrome_exe,
                cmdline=(chrome_exe, "--type=gpu-process"),
                memory_mb=250.0,
            ),
            ProcessInfo(
                pid=2000,
                ppid=500,
                name="chrome.exe",
                exe=chrome_exe,
                cmdline=(chrome_exe, "--profile-directory=Default"),
                memory_mb=180.0,
            ),
        ]
        primary = pick_primary_launch_process(procs)
        self.assertIsNotNone(primary)
        assert primary is not None
        self.assertEqual(primary.pid, 2000)
        self.assertEqual(build_relaunch_command(primary), [chrome_exe, "--profile-directory=Default"])

    def test_build_relaunch_command_falls_back_to_exe_if_only_helper_captured(self) -> None:
        exe = r"C:\Apps\Slack\slack.exe"
        helper = ProcessInfo(pid=10, name="slack.exe", exe=exe, cmdline=(exe, "--type=utility"))
        self.assertEqual(build_relaunch_command(helper), [exe])

    def test_wnf_state_constants(self) -> None:
        self.assertEqual(WNF_SHEL_QUIET_MOMENT_SHELL_MODE_CHANGED, 0x0D83063EA3BF5075)
        self.assertEqual(WNF_SHEL_QUIETHOURS_ACTIVE_PROFILE_CHANGED, 0x0D83063EA3BF1C75)


if __name__ == "__main__":
    unittest.main()
