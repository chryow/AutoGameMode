"""End-to-end CLI tests for Auto Game-Mode Profile Switcher."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from game_mode.cli import main


class TestCLI(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = main(argv)
        return code, buf.getvalue()

    def test_init_add_list_remove_game(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = str(Path(tmp) / "config.json")

            code, out = self._run_cli(["init-config", "-o", cfg_path])
            self.assertEqual(code, 0)
            self.assertIn("Created default configuration", out)

            code, out = self._run_cli(
                [
                    "add-game",
                    "-c",
                    cfg_path,
                    "--name",
                    "Elden Ring",
                    "--process",
                    "eldenring.exe",
                    "--keep",
                    "Discord.exe",
                ]
            )
            self.assertEqual(code, 0)
            self.assertIn("Added game 'Elden Ring'", out)

            code, out = self._run_cli(["list-games", "-c", cfg_path])
            self.assertEqual(code, 0)
            self.assertIn("Valorant", out)
            self.assertIn("Elden Ring: eldenring.exe", out)

            code, out = self._run_cli(["remove-game", "-c", cfg_path, "--name", "Elden Ring"])
            self.assertEqual(code, 0)
            self.assertIn("Removed game 'Elden Ring'", out)

    def test_activate_status_revert_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            state_path = Path(tmp) / "state.json"
            cfg_path.write_text(json.dumps({"state_file": str(state_path)}), encoding="utf-8")

            code, _ = self._run_cli(["activate", "-c", str(cfg_path), "--dry-run"])
            self.assertEqual(code, 0)

            code, out = self._run_cli(["status", "-c", str(cfg_path), "--json"])
            self.assertEqual(code, 0)
            data = json.loads(out)
            self.assertTrue(data["active"])

            code, out = self._run_cli(["revert", "-c", str(cfg_path), "--dry-run"])
            self.assertEqual(code, 0)
            self.assertIn("reverted", out.lower())

            code, out = self._run_cli(["status", "-c", str(cfg_path), "--json"])
            self.assertEqual(code, 0)
            data = json.loads(out)
            self.assertFalse(data["active"])

    def test_simulate_command(self) -> None:
        code, out = self._run_cli(["simulate"])
        self.assertEqual(code, 0)
        self.assertIn("VALORANT-Win64-Shipping.exe", out)
        self.assertIn("High performance", out)
        self.assertIn("Balanced", out)


if __name__ == "__main__":
    unittest.main()
