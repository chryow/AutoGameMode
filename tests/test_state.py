"""Tests for atomic StateStore persistence and corrupt file handling."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from game_mode.models import (
    ClosedAppRecord,
    FocusAssistSnapshot,
    PowerPlanInfo,
    SessionSnapshot,
)
from game_mode.state import StateStore


class TestStateStore(unittest.TestCase):
    def test_save_load_and_clear_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "nested" / "state.json")
            self.assertIsNone(store.load())

            snap = SessionSnapshot(
                active=True,
                triggered_by="Valorant (VALORANT-Win64-Shipping.exe)",
                game_processes=["VALORANT-Win64-Shipping.exe"],
                activated_at="2026-12-01T12:00:00+00:00",
                manual=False,
                previous_power_plan=PowerPlanInfo("381b4222-f694-41f0-9685-ff5bb260df2e", "Balanced"),
                applied_power_plan=PowerPlanInfo("8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c", "High performance"),
                previous_focus_assist=FocusAssistSnapshot(
                    wnf_quiet_moment=0,
                    wnf_active_profile=0,
                    toasts_enabled_existed=True,
                    toasts_enabled_value=1,
                    method_used="both",
                ),
                closed_apps=[
                    ClosedAppRecord(
                        name="chrome.exe",
                        exe=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                        cmdline=[r"C:\Program Files\Google\Chrome\Application\chrome.exe"],
                        relaunch=True,
                        closed_pids=[100, 101],
                    )
                ],
            )
            store.save(snap)

            loaded = store.load()
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertTrue(loaded.active)
            self.assertEqual(loaded.triggered_by, snap.triggered_by)
            self.assertEqual(loaded.previous_power_plan, snap.previous_power_plan)
            self.assertEqual(loaded.previous_focus_assist, snap.previous_focus_assist)
            self.assertEqual(len(loaded.closed_apps), 1)
            self.assertEqual(loaded.closed_apps[0].closed_pids, [100, 101])

            store.clear()
            self.assertIsNone(store.load())
            # Clearing an already-missing file should not raise
            store.clear()

    def test_corrupt_json_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text("{not valid json", encoding="utf-8")
            store = StateStore(path)
            self.assertIsNone(store.load())


if __name__ == "__main__":
    unittest.main()
