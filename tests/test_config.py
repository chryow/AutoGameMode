"""Tests for configuration loading, defaults, validation, and serialization."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from game_mode.config import (
    AppConfig,
    BackgroundAppRule,
    GameEntry,
    load_config,
    save_config,
)


class TestConfig(unittest.TestCase):
    def test_defaults_are_valid_and_include_valorant(self) -> None:
        cfg = AppConfig()
        cfg.validate()
        valorant = next((g for g in cfg.games if g.name == "Valorant"), None)
        self.assertIsNotNone(valorant)
        assert valorant is not None
        self.assertIn("valorant-win64-shipping.exe", valorant.normalized_processes())
        self.assertFalse(cfg.auto_close_heavy.enabled)

    def test_save_and_load_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            cfg = AppConfig(
                poll_interval_seconds=1.5,
                exit_grace_seconds=12.0,
                games=[
                    GameEntry(
                        name="Valorant",
                        processes=["VALORANT-Win64-Shipping.exe"],
                        power_plan="ultimate_performance",
                        extra_close_apps=["obs64.exe"],
                        keep_apps=["Discord.exe"],
                    )
                ],
                close_apps=[
                    BackgroundAppRule(
                        process="chrome.exe",
                        relaunch=False,
                        graceful_timeout_seconds=3.0,
                        force_kill=False,
                    )
                ],
            )
            save_config(cfg, path)
            loaded = load_config(path)
            self.assertEqual(loaded.poll_interval_seconds, 1.5)
            self.assertEqual(loaded.exit_grace_seconds, 12.0)
            self.assertEqual(len(loaded.games), 1)
            self.assertEqual(loaded.games[0].power_plan, "ultimate_performance")
            self.assertEqual(loaded.games[0].keep_apps, ["Discord.exe"])
            self.assertEqual(loaded.close_apps[0].relaunch, False)
            self.assertEqual(loaded.close_apps[0].force_kill, False)

    def test_example_config_file_is_valid(self) -> None:
        example_path = Path(__file__).resolve().parents[1] / "config.example.json"
        cfg = load_config(example_path)
        cfg.validate()
        self.assertGreaterEqual(len(cfg.games), 5)

    def test_validation_rejects_bad_values(self) -> None:
        with self.assertRaises(ValueError):
            AppConfig(poll_interval_seconds=0).validate()
        with self.assertRaises(ValueError):
            AppConfig(exit_grace_seconds=-1).validate()
        cfg = AppConfig()
        cfg.focus_assist.method = "invalid"
        with self.assertRaises(ValueError):
            cfg.validate()
        cfg2 = AppConfig()
        cfg2.focus_assist.wnf_mode = "invalid"
        with self.assertRaises(ValueError):
            cfg2.validate()
        cfg3 = AppConfig(games=[GameEntry(name="Empty", processes=[])])
        with self.assertRaises(ValueError):
            cfg3.validate()

    def test_effective_safelist_protects_vanguard_and_watched_games(self) -> None:
        cfg = AppConfig()
        safelist = cfg.effective_safelist()
        self.assertIn("vgc.exe", safelist)
        self.assertIn("explorer.exe", safelist)
        self.assertIn("valorant-win64-shipping.exe", safelist)
        self.assertIn("discord.exe", safelist)

    def test_load_missing_explicit_path_raises(self) -> None:
        with self.assertRaises(FileNotFoundError):
            load_config("/tmp/nonexistent-auto-game-mode-config-9999.json")

    def test_shorthand_string_close_apps_supported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cfg.json"
            path.write_text(json.dumps({"close_apps": ["chrome.exe", "Spotify.exe"]}), encoding="utf-8")
            cfg = load_config(path)
            self.assertEqual([a.process for a in cfg.close_apps], ["chrome.exe", "Spotify.exe"])
            self.assertTrue(all(a.relaunch for a in cfg.close_apps))


if __name__ == "__main__":
    unittest.main()
