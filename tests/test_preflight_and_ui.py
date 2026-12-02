"""Tests for read-only pre-flight PC auditor, presets, UI helpers, and audit CLI."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from game_mode.cli import main as cli_main
from game_mode.config import AppConfig, save_config
from game_mode.preflight import (
    ALLOWED_SETTINGS_URIS,
    AuditFinding,
    analyze_battery_thermal,
    analyze_display_refresh,
    analyze_gpu_info,
    analyze_memory_modules,
    analyze_windows_gaming_state,
    is_safe_settings_uri,
)
from game_mode.presets import PRESET_DESCRIPTIONS, apply_preset
from game_mode.ui import _read_log_tail


class PreflightAnalyzerTests(unittest.TestCase):
    def test_display_refresh_warns_when_below_max(self) -> None:
        finding = analyze_display_refresh(2560, 1440, 60, 165)
        self.assertEqual(finding.status, "warn")
        self.assertIn("60 Hz", finding.summary)
        self.assertIn("165 Hz", finding.summary)
        self.assertEqual(finding.settings_uri, "ms-settings:display")

    def test_display_refresh_ok_when_at_max(self) -> None:
        finding = analyze_display_refresh(1920, 1080, 240, 240)
        self.assertEqual(finding.status, "ok")
        self.assertIn("240 Hz", finding.summary)

    def test_display_refresh_info_when_unavailable(self) -> None:
        finding = analyze_display_refresh(0, 0, 0, 0)
        self.assertEqual(finding.status, "info")

    def test_memory_ddr5_base_jedec_warns(self) -> None:
        modules = [
            {"ConfiguredClockSpeed": 4800, "SMBIOSMemoryType": 34},
            {"ConfiguredClockSpeed": 4800, "SMBIOSMemoryType": 34},
        ]
        finding = analyze_memory_modules(modules, 32.0)
        self.assertEqual(finding.status, "warn")
        self.assertIn("4800 MT/s", finding.summary)
        self.assertIn("XMP/EXPO", finding.recommendation)

    def test_memory_ddr4_base_jedec_warns(self) -> None:
        modules = [
            {"ConfiguredClockSpeed": 2133, "SMBIOSMemoryType": 26},
            {"ConfiguredClockSpeed": 2133, "SMBIOSMemoryType": 26},
        ]
        finding = analyze_memory_modules(modules, 16.0)
        self.assertEqual(finding.status, "warn")
        self.assertIn("2133 MT/s", finding.summary)
        self.assertIn("XMP/DOCP", finding.recommendation)

    def test_memory_ddr5_6000_dual_channel_ok(self) -> None:
        modules = [
            {"ConfiguredClockSpeed": 6000, "SMBIOSMemoryType": 34},
            {"ConfiguredClockSpeed": 6000, "SMBIOSMemoryType": 34},
        ]
        finding = analyze_memory_modules(modules, 32.0)
        self.assertEqual(finding.status, "ok")
        self.assertIn("6000 MT/s", finding.summary)

    def test_memory_single_channel_warns(self) -> None:
        modules = [{"ConfiguredClockSpeed": 6000, "SMBIOSMemoryType": 34}]
        finding = analyze_memory_modules(modules, 16.0)
        self.assertEqual(finding.status, "warn")
        self.assertIn("single-channel", finding.summary.lower())

    def test_memory_under_16gb_warns(self) -> None:
        modules = [{"ConfiguredClockSpeed": 3200, "SMBIOSMemoryType": 26}]
        finding = analyze_memory_modules(modules, 8.0)
        self.assertEqual(finding.status, "warn")
        self.assertIn("under 16 GB", finding.summary)

    def test_gpu_intel_arc_recommends_rebar_and_quicksync(self) -> None:
        gpus = [
            {"Name": "AMD Radeon(TM) Graphics", "DriverVersion": "31.0.0.1"},
            {"Name": "Intel(R) Arc(TM) B580 Graphics", "DriverVersion": "32.0.101.6647"},
        ]
        finding = analyze_gpu_info(gpus)
        self.assertEqual(finding.status, "info")
        self.assertIn("Arc", finding.title)
        self.assertIn("B580", finding.summary)
        self.assertIn("Resizable BAR", finding.recommendation)
        self.assertIn("QuickSync", finding.recommendation)

    def test_gpu_nvidia_rtx_ok(self) -> None:
        gpus = [{"Name": "NVIDIA GeForce RTX 4070", "DriverVersion": "32.0.15.6636"}]
        finding = analyze_gpu_info(gpus)
        self.assertEqual(finding.status, "ok")
        self.assertIn("RTX 4070", finding.summary)

    def test_windows_gaming_state_warns_when_dvr_on_and_suppression_off(self) -> None:
        cfg = AppConfig(disable_background_recording=False)
        findings = analyze_windows_gaming_state(
            hags_mode=2,
            game_mode_enabled=1,
            game_dvr_enabled=1,
            transparency_enabled=1,
            config=cfg,
        )
        self.assertEqual(len(findings), 2)
        self.assertEqual(findings[0].status, "ok")  # HAGS
        self.assertEqual(findings[1].status, "warn")  # Game DVR

    def test_windows_gaming_state_ok_when_suppression_on(self) -> None:
        cfg = AppConfig(disable_background_recording=True)
        findings = analyze_windows_gaming_state(
            hags_mode=1,
            game_mode_enabled=1,
            game_dvr_enabled=1,
            transparency_enabled=1,
            config=cfg,
        )
        self.assertEqual(len(findings), 2)
        self.assertEqual(findings[0].status, "info")  # HAGS disabled
        self.assertEqual(findings[1].status, "ok")
        self.assertIn("auto-disabled during games", findings[1].summary)

    def test_battery_thermal_laptop_warns_with_high_perf_and_ok_when_cool(self) -> None:
        cfg_hot = AppConfig()
        cfg_hot.power.enabled = True
        cfg_hot.power.target_plan = "high_performance"
        warn_finding = analyze_battery_thermal(True, cfg_hot)
        self.assertEqual(warn_finding.status, "warn")
        self.assertIn("Laptop Cool", warn_finding.recommendation)

        cfg_cool = apply_preset(cfg_hot, "laptop_cool")
        ok_finding = analyze_battery_thermal(True, cfg_cool)
        self.assertEqual(ok_finding.status, "ok")

        desktop_finding = analyze_battery_thermal(False, cfg_hot)
        self.assertEqual(desktop_finding.status, "ok")
        self.assertIn("Desktop", desktop_finding.title)

    def test_settings_uri_allowlist_blocks_arbitrary_uris(self) -> None:
        for uri in ALLOWED_SETTINGS_URIS:
            self.assertTrue(is_safe_settings_uri(uri))
        for bad in (
            None,
            "",
            "https://example.com",
            "cmd.exe",
            "ms-settings:windowsupdate",
            "ms-settings:display && calc.exe",
        ):
            self.assertFalse(is_safe_settings_uri(bad))


class PresetTests(unittest.TestCase):
    def test_desktop_max_preset(self) -> None:
        cfg = AppConfig()
        cfg.power.enabled = False
        cfg.trim_background_ram = False
        updated = apply_preset(cfg, "desktop_max")
        self.assertTrue(updated.power.enabled)
        self.assertEqual(updated.power.target_plan, "high_performance")
        self.assertTrue(updated.boost_game_priority)
        self.assertTrue(updated.pause_background_utilities)
        self.assertTrue(updated.disable_background_recording)
        self.assertTrue(updated.trim_background_ram)
        # Original config must not be mutated in place
        self.assertFalse(cfg.power.enabled)

    def test_streaming_safe_preset_restores_protected_streaming_and_voice_apps(self) -> None:
        cfg = AppConfig(streaming_apps=[], voice_apps=[])
        updated = apply_preset(cfg, "streaming_safe")
        self.assertIn("obs64.exe", updated.normalized_streaming_apps())
        self.assertIn("tiktok live studio.exe", updated.normalized_streaming_apps())
        self.assertIn("discord.exe", updated.normalized_voice_apps())

    def test_laptop_cool_preset_disables_high_perf_plan_only(self) -> None:
        cfg = AppConfig()
        updated = apply_preset(cfg, "laptop_cool")
        self.assertFalse(updated.power.enabled)
        self.assertTrue(updated.focus_assist.enabled)
        self.assertTrue(updated.boost_game_priority)
        self.assertTrue(updated.pause_background_utilities)
        self.assertTrue(updated.disable_background_recording)
        self.assertTrue(updated.trim_background_ram)

    def test_unknown_preset_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            apply_preset(AppConfig(), "nonexistent_preset")
        self.assertEqual(set(PRESET_DESCRIPTIONS.keys()), {"desktop_max", "streaming_safe", "laptop_cool"})


class CliAuditAndUiHelperTests(unittest.TestCase):
    def test_cli_audit_json_and_text_outputs(self) -> None:
        sample_findings = [
            AuditFinding(
                category="Display",
                title="Monitor Refresh Rate",
                status="ok",
                summary="1920x1080 @ 165 Hz (maximum supported).",
                settings_uri="ms-settings:display",
            ),
            AuditFinding(
                category="Memory",
                title="System RAM & XMP/EXPO",
                status="warn",
                summary="32 GB DDR5 running at 4800 MT/s (2 stick(s)).",
                recommendation="Enable EXPO in BIOS.",
            ),
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "config.json"
            save_config(AppConfig(), cfg_path)

            with patch("game_mode.preflight.run_preflight_audit", return_value=sample_findings):
                buf_json = io.StringIO()
                with redirect_stdout(buf_json):
                    rc = cli_main(["audit", "--config", str(cfg_path), "--json"])
                self.assertEqual(rc, 0)
                parsed = json.loads(buf_json.getvalue())
                self.assertEqual(len(parsed), 2)
                self.assertEqual(parsed[0]["status"], "ok")
                self.assertEqual(parsed[1]["category"], "Memory")

                buf_text = io.StringIO()
                with redirect_stdout(buf_text):
                    rc_text = cli_main(["audit", "--config", str(cfg_path)])
                self.assertEqual(rc_text, 0)
                text_out = buf_text.getvalue()
                self.assertIn("Pre-Flight PC Audit", text_out)
                self.assertIn("Enable EXPO in BIOS", text_out)

    def test_read_log_tail_handles_missing_and_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            log_file = Path(tmpdir) / "gamemode.log"
            self.assertIn("No log file yet", _read_log_tail(log_file))

            log_file.write_text("\n".join(f"line-{i}" for i in range(10)), encoding="utf-8")
            tail = _read_log_tail(log_file, max_lines=3)
            self.assertEqual(tail, "line-7\nline-8\nline-9")


if __name__ == "__main__":
    unittest.main()
