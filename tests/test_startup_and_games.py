"""Tests for Windows startup HKCU Run toggle, game enable/disable toggles, KovaaK's/Apex/Valorant defaults, and Intel Arc safelist."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from game_mode import startup
from game_mode.config import PROTECTED_SYSTEM_PROCESSES, AppConfig, load_config, save_config
from game_mode.models import ProcessInfo, SwitcherState
from game_mode.platform.dry_run import DryRunPlatform
from game_mode.state import StateStore
from game_mode.watcher import GameModeController


class _FakeRunWinReg:
    HKEY_CURRENT_USER = 0x80000001
    KEY_READ = 0x20019
    KEY_SET_VALUE = 0x0002
    REG_SZ = 1

    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    class _Ctx:
        def __init__(self, subkey: str) -> None:
            self.subkey = subkey

        def __enter__(self) -> _FakeRunWinReg._Ctx:
            return self

        def __exit__(self, _t: object, _v: object, _tb: object) -> None:
            return None

    def OpenKey(self, _root: int, subkey: str, _res: int = 0, _access: int = 0) -> _FakeRunWinReg._Ctx:
        return self._Ctx(subkey)

    def CreateKeyEx(self, _root: int, subkey: str, _res: int = 0, _access: int = 0) -> _FakeRunWinReg._Ctx:
        return self._Ctx(subkey)

    def QueryValueEx(self, key: _FakeRunWinReg._Ctx, name: str) -> tuple[str, int]:
        k = (key.subkey, name)
        if k not in self.values:
            raise FileNotFoundError(name)
        return self.values[k], self.REG_SZ

    def SetValueEx(self, key: _FakeRunWinReg._Ctx, name: str, _res: int, _reg_type: int, value: str) -> None:
        self.values[(key.subkey, name)] = str(value)

    def DeleteValue(self, key: _FakeRunWinReg._Ctx, name: str) -> None:
        k = (key.subkey, name)
        if k not in self.values:
            raise FileNotFoundError(name)
        del self.values[k]


class TestStartupToggle(unittest.TestCase):
    def test_windows_hkcu_run_enable_and_disable_frozen_exe(self) -> None:
        fake_reg = _FakeRunWinReg()
        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = Path(tmp) / "AutoGameMode-win-x64.exe"
            fake_exe.write_bytes(b"")

            with (
                mock.patch.object(sys, "platform", "win32"),
                mock.patch.object(sys, "frozen", True, create=True),
                mock.patch.object(sys, "executable", str(fake_exe)),
                mock.patch.dict(sys.modules, {"winreg": fake_reg}),
            ):
                self.assertFalse(startup.is_startup_enabled())
                self.assertTrue(startup.set_startup_enabled(True))
                self.assertTrue(startup.is_startup_enabled())
                stored = fake_reg.values[(startup.RUN_REG_PATH, startup.RUN_VALUE_NAME)]
                self.assertEqual(stored, f'"{fake_exe.resolve()}"')

                self.assertTrue(startup.set_startup_enabled(False))
                self.assertFalse(startup.is_startup_enabled())
                # Second disable is idempotent
                self.assertTrue(startup.set_startup_enabled(False))

    def test_non_windows_startup_is_safe_noop(self) -> None:
        with mock.patch.object(sys, "platform", "linux"):
            self.assertFalse(startup.is_startup_enabled())
            self.assertFalse(startup.set_startup_enabled(True))


class TestGameDefaultsAndToggles(unittest.TestCase):
    def test_default_games_enable_valorant_apex_kovaaks_and_keep_others_optional(self) -> None:
        cfg = AppConfig()
        enabled = {g.name for g in cfg.games if g.enabled}
        disabled = {g.name for g in cfg.games if not g.enabled}

        self.assertEqual(enabled, {"Valorant", "Apex Legends", "KovaaK's"})
        self.assertIn("Counter-Strike 2", disabled)
        self.assertIn("League of Legends", disabled)
        self.assertIn("Overwatch 2", disabled)
        self.assertIn("Fortnite", disabled)

        kovaaks = next(g for g in cfg.games if g.name == "KovaaK's")
        self.assertIn("fpsaimtrainer-win64-shipping.exe", kovaaks.normalized_processes())

    def test_intel_arc_processes_are_protected(self) -> None:
        self.assertIn("intelgraphicssoftware.exe", PROTECTED_SYSTEM_PROCESSES)
        self.assertIn("arccontrol.exe", PROTECTED_SYSTEM_PROCESSES)
        self.assertIn("arccontrolassist.exe", PROTECTED_SYSTEM_PROCESSES)

    def test_disabled_game_does_not_trigger_until_toggled_on(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            state_path = Path(tmp) / "state.json"
            cfg = AppConfig(exit_grace_seconds=0.0, relaunch_delay_seconds=0.0, state_file=str(state_path))
            save_config(cfg, cfg_path)

            # CS2 is disabled by default -> should remain IDLE
            plat = DryRunPlatform(processes=[ProcessInfo(pid=501, name="cs2.exe")])
            ctrl = GameModeController(
                cfg,
                plat,
                StateStore(state_path),
                config_path=cfg_path,
                sleeper=lambda _: None,
            )
            self.assertEqual(ctrl.poll_once(now=0.0), SwitcherState.IDLE)

            # Toggle CS2 on -> persists to config.json and activates on next poll!
            self.assertTrue(ctrl.toggle_game_enabled("Counter-Strike 2"))
            reloaded = load_config(cfg_path)
            cs2 = next(g for g in reloaded.games if g.name == "Counter-Strike 2")
            self.assertTrue(cs2.enabled)

            self.assertEqual(ctrl.poll_once(now=2.0), SwitcherState.ACTIVE)

    def test_kovaaks_triggers_game_mode_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cfg = AppConfig(exit_grace_seconds=0.0, relaunch_delay_seconds=0.0, state_file=str(state_path))
            plat = DryRunPlatform(
                processes=[ProcessInfo(pid=808, name="FPSAimTrainer-Win64-Shipping.exe")]
            )
            ctrl = GameModeController(cfg, plat, StateStore(state_path), sleeper=lambda _: None)
            self.assertEqual(ctrl.poll_once(now=0.0), SwitcherState.ACTIVE)
            self.assertIn(808, plat.boosted_pids)


if __name__ == "__main__":
    unittest.main()
