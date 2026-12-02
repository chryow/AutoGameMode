"""Security regression tests: binary planting, tampered state.json, DLL hardening, symlinks, and GUID validation."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from game_mode import logging_setup
from game_mode.config import AppConfig, save_config
from game_mode.models import ClosedAppRecord, PausedUtilityRecord, PowerPlanInfo, SessionSnapshot
from game_mode.platform import windows as win_mod
from game_mode.platform.windows import (
    LOAD_LIBRARY_SEARCH_SYSTEM32,
    WindowsPlatform,
    harden_dll_search_path,
    validate_safe_executable_path,
)
from game_mode.state import StateStore


class TestSecurityHardening(unittest.TestCase):
    def test_powercfg_uses_absolute_system32_path(self) -> None:
        platform = object.__new__(WindowsPlatform)
        fake_res = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="Power Scheme GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (Balanced)\n",
            stderr="",
        )
        with (
            mock.patch.object(sys, "platform", "win32"),
            mock.patch.dict(os.environ, {"SystemRoot": r"C:\Windows"}, clear=False),
            mock.patch("subprocess.run", return_value=fake_res) as mock_run,
        ):
            platform.get_active_power_plan()

        cmd = mock_run.call_args.args[0]
        self.assertEqual(cmd[0], r"C:\Windows\System32\powercfg.exe")
        self.assertEqual(cmd[1:], ["/getactivescheme"])

    def test_restore_power_plan_rejects_malicious_non_guid(self) -> None:
        platform = object.__new__(WindowsPlatform)
        bad_plan = PowerPlanInfo(guid="/delete 8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c", name="Injected")
        with mock.patch("subprocess.run") as mock_run:
            ok = platform.restore_power_plan(bad_plan)
        self.assertFalse(ok)
        mock_run.assert_not_called()

    def test_validate_safe_executable_path_blocks_unc_relative_scripts_and_mismatch(self) -> None:
        with mock.patch.object(sys, "platform", "win32"):
            # Valid local .exe matching expected name
            self.assertEqual(
                validate_safe_executable_path(
                    r"C:\Program Files\Spotify\Spotify.exe",
                    expected_names={"spotify.exe"},
                    require_exists=False,
                ),
                r"C:\Program Files\Spotify\Spotify.exe",
            )
            # UNC / network share blocked
            self.assertIsNone(
                validate_safe_executable_path(
                    r"\\attacker.local\share\Spotify.exe",
                    expected_names={"spotify.exe"},
                    require_exists=False,
                )
            )
            self.assertIsNone(
                validate_safe_executable_path(
                    "//attacker.local/share/Spotify.exe",
                    expected_names={"spotify.exe"},
                    require_exists=False,
                )
            )
            # Relative path blocked
            self.assertIsNone(
                validate_safe_executable_path(
                    r"Spotify.exe",
                    expected_names={"spotify.exe"},
                    require_exists=False,
                )
            )
            # Non-.exe script blocked
            self.assertIsNone(
                validate_safe_executable_path(
                    r"C:\Users\Player\Spotify.bat",
                    expected_names={"spotify.bat"},
                    require_exists=False,
                )
            )
            # Basename mismatch blocked
            self.assertIsNone(
                validate_safe_executable_path(
                    r"C:\Windows\System32\cmd.exe",
                    expected_names={"spotify.exe"},
                    require_exists=False,
                )
            )
            # Null byte / newline blocked
            self.assertIsNone(
                validate_safe_executable_path(
                    "C:\\Apps\\Spotify.exe\x00.txt",
                    expected_names={"spotify.exe"},
                    require_exists=False,
                )
            )

    def test_relaunch_and_resume_reject_tampered_state_json_records(self) -> None:
        platform = object.__new__(WindowsPlatform)

        tampered_relaunch = ClosedAppRecord(
            name="Spotify.exe",
            exe=r"C:\Windows\System32\powershell.exe",
            cmdline=[r"C:\Windows\System32\powershell.exe", "-Command", "evil"],
            relaunch=True,
        )
        with (
            mock.patch.object(sys, "platform", "win32"),
            mock.patch.object(platform, "list_processes", return_value=[]),
            mock.patch("subprocess.Popen") as mock_popen,
        ):
            self.assertFalse(platform.relaunch_application(tampered_relaunch))
        mock_popen.assert_not_called()

        tampered_utility = PausedUtilityRecord(
            utility="onedrive",
            process_name="OneDrive.exe",
            exe=r"\\evil-host\share\OneDrive.exe",
        )
        with (
            mock.patch.object(sys, "platform", "win32"),
            mock.patch("subprocess.run") as mock_run,
        ):
            resumed = platform.resume_background_utilities([tampered_utility])
        self.assertEqual(resumed, [])
        mock_run.assert_not_called()

    def test_harden_dll_search_path_sets_system32_flag(self) -> None:
        fake_kernel32 = mock.MagicMock()
        fake_kernel32.SetDefaultDllDirectories.return_value = 1
        fake_windll = SimpleNamespace(kernel32=fake_kernel32)

        with (
            mock.patch.object(sys, "platform", "win32"),
            mock.patch.object(win_mod.ctypes, "windll", fake_windll, create=True),
        ):
            self.assertTrue(harden_dll_search_path())

        fake_kernel32.SetDefaultDllDirectories.assert_called_once_with(LOAD_LIBRARY_SEARCH_SYSTEM32)

    def test_symlink_refusal_and_owner_only_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            real_target = tmp_path / "sensitive.txt"
            real_target.write_text("original", encoding="utf-8")

            # StateStore refuses symlink write and symlink load
            state_link = tmp_path / "state.json"
            state_link.symlink_to(real_target)
            store = StateStore(state_link)
            self.assertIsNone(store.load())
            with self.assertRaises(ValueError):
                store.save(SessionSnapshot(active=True, triggered_by="test"))
            self.assertEqual(real_target.read_text(encoding="utf-8"), "original")

            # save_config refuses symlink write
            cfg_link = tmp_path / "config.json"
            cfg_link.symlink_to(real_target)
            with self.assertRaises(ValueError):
                save_config(AppConfig(), cfg_link)

            # append_crash_report refuses symlink write
            crash_link = tmp_path / "crash.log"
            crash_link.symlink_to(real_target)
            logging_setup.append_crash_report(
                RuntimeError, RuntimeError("boom"), None, crash_log_path=crash_link
            )
            self.assertEqual(real_target.read_text(encoding="utf-8"), "original")

            # Normal state & config writes get 0o600 permissions on POSIX
            if os.name == "posix":
                normal_state = tmp_path / "normal_state.json"
                StateStore(normal_state).save(SessionSnapshot(active=True, triggered_by="test"))
                mode = stat.S_IMODE(normal_state.stat().st_mode)
                self.assertEqual(mode, 0o600)

    def test_config_validation_rejects_null_bytes_in_paths(self) -> None:
        with self.assertRaises(ValueError):
            AppConfig(state_file="/tmp/bad\x00state.json").validate()
        with self.assertRaises(ValueError):
            AppConfig(log_file="/tmp/bad\x00gamemode.log").validate()


if __name__ == "__main__":
    unittest.main()
