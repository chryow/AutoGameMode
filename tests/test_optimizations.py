"""Mocked unit tests for user-mode Windows performance and live-streaming optimizations."""

from __future__ import annotations

import ctypes
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from game_mode.config import (
    AppConfig,
    AutoCloseHeavyConfig,
    BackgroundAppRule,
    GameEntry,
)
from game_mode.models import (
    PausedUtilityRecord,
    ProcessInfo,
    RegistryValueSnapshot,
    SessionSnapshot,
    SwitcherState,
)
from game_mode.platform import windows as win_mod
from game_mode.platform.dry_run import DryRunPlatform
from game_mode.platform.windows import (
    ABOVE_NORMAL_PRIORITY_CLASS,
    CREATE_NO_WINDOW,
    HIGH_PRIORITY_CLASS,
    NORMAL_PRIORITY_CLASS,
    PROCESS_POWER_THROTTLING_CLASS,
    PROCESS_POWER_THROTTLING_STATE,
    PROCESS_QUERY_LIMITED_INFORMATION,
    PROCESS_SET_INFORMATION,
    PROCESS_SET_QUOTA,
    WindowsPlatform,
)
from game_mode.state import StateStore
from game_mode.watcher import GameModeController


class _FakeWinReg:
    """In-memory fake of Windows `winreg` supporting HKCU OpenKey, CreateKeyEx, Query/Set/DeleteValue."""

    HKEY_CURRENT_USER = 0x80000001
    KEY_READ = 0x20019
    KEY_SET_VALUE = 0x0002
    REG_DWORD = 4

    def __init__(self, initial: dict[tuple[str, str], int] | None = None) -> None:
        self.store: dict[tuple[str, str], int] = dict(initial or {})

    class _KeyCtx:
        def __init__(self, subkey: str) -> None:
            self.subkey = subkey

        def __enter__(self) -> _FakeWinReg._KeyCtx:
            return self

        def __exit__(self, _t: object, _v: object, _tb: object) -> None:
            return None

    def OpenKey(self, _root: int, subkey: str, _res: int = 0, _access: int = 0) -> _FakeWinReg._KeyCtx:
        return self._KeyCtx(subkey)

    def CreateKeyEx(self, _root: int, subkey: str, _res: int = 0, _access: int = 0) -> _FakeWinReg._KeyCtx:
        return self._KeyCtx(subkey)

    def QueryValueEx(self, key: _FakeWinReg._KeyCtx, value_name: str) -> tuple[int, int]:
        k = (key.subkey, value_name)
        if k not in self.store:
            raise FileNotFoundError(f"{key.subkey}\\{value_name}")
        return self.store[k], self.REG_DWORD

    def SetValueEx(
        self, key: _FakeWinReg._KeyCtx, value_name: str, _res: int, _reg_type: int, value: int
    ) -> None:
        self.store[(key.subkey, value_name)] = int(value)

    def DeleteValue(self, key: _FakeWinReg._KeyCtx, value_name: str) -> None:
        k = (key.subkey, value_name)
        if k not in self.store:
            raise FileNotFoundError(f"{key.subkey}\\{value_name}")
        del self.store[k]


class TestGameAndStreamingPriority(unittest.TestCase):
    """Verify HIGH priority for games, ABOVE_NORMAL for OBS/TikTok LIVE Studio, and anti-cheat skipping."""

    def test_boost_and_restore_game_priority_skips_vgc_and_protected(self) -> None:
        platform = object.__new__(WindowsPlatform)
        captured_throttle_states: list[tuple[int, int, int, int]] = []

        fake_kernel32 = mock.MagicMock()
        fake_kernel32.OpenProcess.side_effect = lambda access, inherit, pid: 10000 + pid
        fake_kernel32.SetPriorityClass.return_value = 1

        def _capture_set_proc_info(handle: int, info_class: int, ptr: object, size: int) -> int:
            state = ctypes.cast(ptr, ctypes.POINTER(PROCESS_POWER_THROTTLING_STATE)).contents
            captured_throttle_states.append((info_class, state.Version, state.ControlMask, state.StateMask))
            self.assertEqual(size, ctypes.sizeof(PROCESS_POWER_THROTTLING_STATE))
            return 1

        fake_kernel32.SetProcessInformation.side_effect = _capture_set_proc_info
        fake_windll = SimpleNamespace(kernel32=fake_kernel32)

        procs = [
            ProcessInfo(pid=4242, name="VALORANT-Win64-Shipping.exe"),
            ProcessInfo(pid=777, name="vgc.exe"),
            ProcessInfo(pid=888, name="EasyAntiCheat.exe"),
        ]

        with mock.patch.object(win_mod.ctypes, "windll", fake_windll, create=True):
            boosted = platform.boost_game_processes(procs)

        # Only Valorant PID boosted; vgc.exe and EasyAntiCheat.exe never opened!
        self.assertEqual(boosted, [4242])
        expected_access = PROCESS_SET_INFORMATION | PROCESS_QUERY_LIMITED_INFORMATION
        fake_kernel32.OpenProcess.assert_called_once_with(expected_access, False, 4242)
        fake_kernel32.SetPriorityClass.assert_called_once_with(14242, HIGH_PRIORITY_CLASS)
        self.assertEqual(captured_throttle_states, [(PROCESS_POWER_THROTTLING_CLASS, 1, 0x1, 0x0)])
        fake_kernel32.CloseHandle.assert_called_once_with(14242)

        # Now verify revert restores NORMAL_PRIORITY_CLASS and clears ControlMask/StateMask
        fake_kernel32.reset_mock()
        captured_throttle_states.clear()
        with mock.patch.object(win_mod.ctypes, "windll", fake_windll, create=True):
            restored = platform.restore_game_processes([4242])

        self.assertEqual(restored, [4242])
        fake_kernel32.OpenProcess.assert_called_once_with(expected_access, False, 4242)
        fake_kernel32.SetPriorityClass.assert_called_once_with(14242, NORMAL_PRIORITY_CLASS)
        self.assertEqual(captured_throttle_states, [(PROCESS_POWER_THROTTLING_CLASS, 1, 0x0, 0x0)])
        fake_kernel32.CloseHandle.assert_called_once_with(14242)

    def test_streaming_copilots_get_above_normal_while_valorant_gets_high_priority(self) -> None:
        platform = object.__new__(WindowsPlatform)
        priority_calls: dict[int, int] = {}
        throttle_calls: dict[int, tuple[int, int, int, int]] = {}

        fake_kernel32 = mock.MagicMock()
        fake_kernel32.OpenProcess.side_effect = lambda access, inherit, pid: 10000 + pid

        def _record_priority(handle: int, prio: int) -> int:
            priority_calls[handle - 10000] = prio
            return 1

        def _record_throttle(handle: int, info_class: int, ptr: object, size: int) -> int:
            state = ctypes.cast(ptr, ctypes.POINTER(PROCESS_POWER_THROTTLING_STATE)).contents
            throttle_calls[handle - 10000] = (info_class, state.Version, state.ControlMask, state.StateMask)
            return 1

        fake_kernel32.SetPriorityClass.side_effect = _record_priority
        fake_kernel32.SetProcessInformation.side_effect = _record_throttle
        fake_windll = SimpleNamespace(kernel32=fake_kernel32)

        game_procs = [ProcessInfo(pid=9001, name="VALORANT-Win64-Shipping.exe")]
        stream_procs = [
            ProcessInfo(pid=9002, name="obs64.exe"),
            ProcessInfo(pid=9003, name="TikTok LIVE Studio.exe"),
        ]

        with mock.patch.object(win_mod.ctypes, "windll", fake_windll, create=True):
            boosted_games = platform.boost_game_processes(game_procs)
            boosted_stream = platform.boost_streaming_processes(stream_procs)

        self.assertEqual(boosted_games, [9001])
        self.assertEqual(boosted_stream, [9002, 9003])

        # Valorant -> HIGH (0x80), OBS & TikTok LIVE Studio -> ABOVE_NORMAL (0x8000)
        self.assertEqual(priority_calls[9001], HIGH_PRIORITY_CLASS)
        self.assertEqual(priority_calls[9002], ABOVE_NORMAL_PRIORITY_CLASS)
        self.assertEqual(priority_calls[9003], ABOVE_NORMAL_PRIORITY_CLASS)
        self.assertEqual(HIGH_PRIORITY_CLASS, 0x00000080)
        self.assertEqual(ABOVE_NORMAL_PRIORITY_CLASS, 0x00008000)

        # All three have EcoQoS throttling disabled (ControlMask=0x1, StateMask=0x0)
        for pid in (9001, 9002, 9003):
            self.assertEqual(throttle_calls[pid], (PROCESS_POWER_THROTTLING_CLASS, 1, 0x1, 0x0))

        # Revert restores NORMAL priority and clears throttling on both game & streaming PIDs
        priority_calls.clear()
        throttle_calls.clear()
        with mock.patch.object(win_mod.ctypes, "windll", fake_windll, create=True):
            restored = platform.restore_game_processes([9001, 9002, 9003])

        self.assertEqual(restored, [9001, 9002, 9003])
        for pid in (9001, 9002, 9003):
            self.assertEqual(priority_calls[pid], NORMAL_PRIORITY_CLASS)
            self.assertEqual(throttle_calls[pid], (PROCESS_POWER_THROTTLING_CLASS, 1, 0x0, 0x0))

    def test_controller_boosts_game_and_streaming_pids_including_mid_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(
                exit_grace_seconds=0.0,
                relaunch_delay_seconds=0.0,
                state_file=str(Path(tmp) / "state.json"),
                games=[
                    GameEntry(name="Valorant", processes=["VALORANT-Win64-Shipping.exe"]),
                    GameEntry(name="CS2", processes=["cs2.exe"]),
                ],
                close_apps=[],
            )
            val_proc = ProcessInfo(pid=1111, name="VALORANT-Win64-Shipping.exe")
            obs_proc = ProcessInfo(pid=3333, name="obs64.exe")
            tiktok_proc = ProcessInfo(pid=4444, name="TikTok LIVE Studio.exe")
            cs2_proc = ProcessInfo(pid=2222, name="cs2.exe")

            plat = DryRunPlatform(processes=[val_proc, obs_proc])
            store = StateStore(cfg.state_file)
            ctrl = GameModeController(cfg, plat, store, sleeper=lambda _: None)

            ctrl.poll_once(now=0.0)
            self.assertEqual(plat.boosted_pids, {1111})
            self.assertEqual(plat.boosted_streaming_pids, {3333})

            # Second game + TikTok LIVE Studio launch mid-session -> both boosted!
            plat.set_processes([val_proc, obs_proc, cs2_proc, tiktok_proc])
            ctrl.poll_once(now=2.0)
            self.assertEqual(plat.boosted_pids, {1111, 2222})
            self.assertEqual(plat.boosted_streaming_pids, {3333, 4444})
            persisted = store.load()
            assert persisted is not None
            self.assertEqual(persisted.boosted_game_pids, [1111, 2222])
            self.assertEqual(persisted.boosted_streaming_pids, [3333, 4444])

            # Manual revert while all apps still running restores all PIDs
            ctrl.revert(delay_relaunch=False)
            self.assertEqual(plat.boosted_pids, set())
            self.assertEqual(plat.boosted_streaming_pids, set())
            for pid in (1111, 2222, 3333, 4444):
                self.assertIn(f"priority:restore:{pid}", plat.action_log)


class TestPauseResumeBackgroundUtilities(unittest.TestCase):
    """Wallpaper Engine & OneDrive pause/resume with CREATE_NO_WINDOW + crash recovery."""

    def test_wallpaper_engine_and_onedrive_pause_resume_use_create_no_window(self) -> None:
        platform = object.__new__(WindowsPlatform)
        wp_exe = r"C:\Program Files (x86)\Steam\steamapps\common\wallpaper_engine\wallpaper64.exe"
        od_exe = r"C:\Users\Player\AppData\Local\Microsoft\OneDrive\OneDrive.exe"
        procs = [
            ProcessInfo(pid=301, name="wallpaper64.exe", exe=wp_exe),
            ProcessInfo(pid=302, name="OneDrive.exe", exe=od_exe),
        ]
        ok_res = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

        with (
            mock.patch.object(sys, "platform", "win32"),
            mock.patch("os.path.isfile", return_value=True),
            mock.patch("os.path.islink", return_value=False),
            mock.patch("subprocess.run", return_value=ok_res) as mock_run,
        ):
            paused = platform.pause_background_utilities(procs)

        self.assertEqual(len(paused), 2)
        self.assertEqual(
            paused[0],
            PausedUtilityRecord(utility="wallpaper_engine", process_name="wallpaper64.exe", exe=wp_exe),
        )
        self.assertEqual(
            paused[1],
            PausedUtilityRecord(utility="onedrive", process_name="OneDrive.exe", exe=od_exe),
        )
        self.assertEqual(mock_run.call_count, 2)
        self.assertEqual(mock_run.call_args_list[0].args[0], [wp_exe, "-control", "pause"])
        self.assertEqual(mock_run.call_args_list[0].kwargs["creationflags"], CREATE_NO_WINDOW)
        self.assertEqual(mock_run.call_args_list[1].args[0], [od_exe, "/pause"])
        self.assertEqual(mock_run.call_args_list[1].kwargs["creationflags"], CREATE_NO_WINDOW)

        # Verify resume calls with CREATE_NO_WINDOW
        with (
            mock.patch.object(sys, "platform", "win32"),
            mock.patch("os.path.isfile", return_value=True),
            mock.patch("os.path.islink", return_value=False),
            mock.patch("subprocess.run", return_value=ok_res) as mock_run_resume,
        ):
            resumed = platform.resume_background_utilities(paused)

        self.assertEqual(resumed, ["wallpaper_engine", "onedrive"])
        self.assertEqual(mock_run_resume.call_args_list[0].args[0], [wp_exe, "-control", "play"])
        self.assertEqual(mock_run_resume.call_args_list[0].kwargs["creationflags"], CREATE_NO_WINDOW)
        self.assertEqual(mock_run_resume.call_args_list[1].args[0], [od_exe, "/resume"])
        self.assertEqual(mock_run_resume.call_args_list[1].kwargs["creationflags"], CREATE_NO_WINDOW)

    def test_paused_utilities_survive_state_json_crash_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            store = StateStore(state_path)
            store.save(
                SessionSnapshot(
                    active=True,
                    triggered_by="Valorant (VALORANT-Win64-Shipping.exe)",
                    activated_at="2026-12-01T20:00:00+00:00",
                    paused_utilities=[
                        PausedUtilityRecord(
                            utility="wallpaper_engine",
                            process_name="wallpaper64.exe",
                            exe=r"C:\Tools\wallpaper64.exe",
                        ),
                        PausedUtilityRecord(
                            utility="onedrive",
                            process_name="OneDrive.exe",
                            exe=r"C:\Tools\OneDrive.exe",
                        ),
                    ],
                )
            )
            cfg = AppConfig(state_file=str(state_path))
            plat = DryRunPlatform(processes=[])
            ctrl = GameModeController(cfg, plat, store, sleeper=lambda _: None)

            self.assertTrue(ctrl.recover_if_needed())
            self.assertEqual(ctrl.state, SwitcherState.IDLE)
            self.assertEqual(plat.resumed_utilities, ["wallpaper_engine", "onedrive"])
            self.assertIsNone(store.load())


class TestGameDVRAndDWMTransparencyRegistry(unittest.TestCase):
    """GameBar / GameDVR / GameConfigStore / DWM EnableTransparency snapshot, restore & crash recovery."""

    def test_registry_snapshots_restores_and_deletes_previously_absent_values(self) -> None:
        fake_reg = _FakeWinReg(
            initial={
                (r"Software\Microsoft\GameBar", "AutoGameModeEnabled"): 0,
                (r"Software\Microsoft\Windows\CurrentVersion\GameDVR", "AppCaptureEnabled"): 1,
                (r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize", "EnableTransparency"): 1,
                # Intentionally absent prior to activation:
                # - Software\Microsoft\GameBar\UseNexusForGameBarEnabled
                # - System\GameConfigStore\HistoricalCaptureEnabled
            }
        )
        platform = object.__new__(WindowsPlatform)

        with mock.patch.dict(sys.modules, {"winreg": fake_reg}):
            snapshots = platform.configure_game_dvr()

            # Verify all 5 target game-mode values written
            self.assertEqual(fake_reg.store[(r"Software\Microsoft\GameBar", "AutoGameModeEnabled")], 1)
            self.assertEqual(fake_reg.store[(r"Software\Microsoft\GameBar", "UseNexusForGameBarEnabled")], 0)
            self.assertEqual(
                fake_reg.store[(r"Software\Microsoft\Windows\CurrentVersion\GameDVR", "AppCaptureEnabled")],
                0,
            )
            self.assertEqual(
                fake_reg.store[(r"System\GameConfigStore", "HistoricalCaptureEnabled")],
                0,
            )
            self.assertEqual(
                fake_reg.store[
                    (r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize", "EnableTransparency")
                ],
                0,
            )

            # Verify snapshots recorded existence & original values accurately
            self.assertEqual(
                snapshots,
                [
                    RegistryValueSnapshot(r"Software\Microsoft\GameBar", "AutoGameModeEnabled", True, 0),
                    RegistryValueSnapshot(
                        r"Software\Microsoft\GameBar", "UseNexusForGameBarEnabled", False, None
                    ),
                    RegistryValueSnapshot(
                        r"Software\Microsoft\Windows\CurrentVersion\GameDVR",
                        "AppCaptureEnabled",
                        True,
                        1,
                    ),
                    RegistryValueSnapshot(
                        r"System\GameConfigStore",
                        "HistoricalCaptureEnabled",
                        False,
                        None,
                    ),
                    RegistryValueSnapshot(
                        r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
                        "EnableTransparency",
                        True,
                        1,
                    ),
                ],
            )

            # Restore and confirm original values restored AND absent values deleted!
            ok = platform.restore_game_dvr(snapshots)
            self.assertTrue(ok)
            self.assertEqual(fake_reg.store[(r"Software\Microsoft\GameBar", "AutoGameModeEnabled")], 0)
            self.assertEqual(
                fake_reg.store[(r"Software\Microsoft\Windows\CurrentVersion\GameDVR", "AppCaptureEnabled")],
                1,
            )
            self.assertEqual(
                fake_reg.store[
                    (r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize", "EnableTransparency")
                ],
                1,
            )
            self.assertNotIn((r"Software\Microsoft\GameBar", "UseNexusForGameBarEnabled"), fake_reg.store)
            self.assertNotIn((r"System\GameConfigStore", "HistoricalCaptureEnabled"), fake_reg.store)

    def test_transparency_and_gamebar_overlay_survive_crash_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            store = StateStore(state_path)

            # Simulate crashed session where EnableTransparency & UseNexusForGameBarEnabled were set to 0
            plat = DryRunPlatform(
                processes=[],
                initial_game_dvr_registry={
                    (r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize", "EnableTransparency"): 0,
                    (r"Software\Microsoft\GameBar", "UseNexusForGameBarEnabled"): 0,
                },
            )
            store.save(
                SessionSnapshot(
                    active=True,
                    triggered_by="Valorant (VALORANT-Win64-Shipping.exe)",
                    previous_game_dvr=[
                        RegistryValueSnapshot(
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
                            "EnableTransparency",
                            True,
                            1,
                        ),
                        RegistryValueSnapshot(
                            r"Software\Microsoft\GameBar",
                            "UseNexusForGameBarEnabled",
                            False,
                            None,
                        ),
                    ],
                )
            )
            cfg = AppConfig(state_file=str(state_path))
            ctrl = GameModeController(cfg, plat, store, sleeper=lambda _: None)

            self.assertTrue(ctrl.recover_if_needed())
            self.assertEqual(
                plat.game_dvr_registry[
                    (r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize", "EnableTransparency")
                ],
                1,
            )
            self.assertNotIn((r"Software\Microsoft\GameBar", "UseNexusForGameBarEnabled"), plat.game_dvr_registry)


class TestWorkingSetRamTrimAndStreamingProtection(unittest.TestCase):
    """EmptyWorkingSet & auto_close_heavy skip Discord, OBS, TikTok LIVE Studio, games & system procs."""

    def test_empty_working_set_skips_games_protected_and_streaming_voice_apps(self) -> None:
        platform = object.__new__(WindowsPlatform)
        opened_pids: list[int] = []
        trimmed_handles: list[int] = []

        fake_kernel32 = mock.MagicMock()

        def _fake_open(access: int, inherit: bool, pid: int) -> int:
            self.assertEqual(access, PROCESS_SET_QUOTA | PROCESS_QUERY_LIMITED_INFORMATION)
            self.assertFalse(inherit)
            opened_pids.append(pid)
            if pid == 600:
                return 0  # AccessDenied
            return 20000 + pid

        fake_kernel32.OpenProcess.side_effect = _fake_open
        fake_psapi = mock.MagicMock()
        fake_psapi.EmptyWorkingSet.side_effect = lambda h: (trimmed_handles.append(h), 1)[1]
        fake_windll = SimpleNamespace(kernel32=fake_kernel32, psapi=fake_psapi)

        procs = [
            ProcessInfo(pid=100, name="VALORANT-Win64-Shipping.exe"),  # watched game -> SKIP
            ProcessInfo(pid=200, name="vgc.exe"),                       # anti-cheat -> SKIP
            ProcessInfo(pid=201, name="EasyAntiCheat.exe"),             # anti-cheat -> SKIP
            ProcessInfo(pid=202, name="explorer.exe"),                  # Windows shell -> SKIP
            ProcessInfo(pid=203, name="SmartDownloads.exe"),            # protected tray util -> SKIP
            ProcessInfo(pid=204, name="AudioProfileSwitcher.exe"),      # protected tray util -> SKIP
            ProcessInfo(pid=300, name="Discord.exe"),                   # voice app -> SKIP
            ProcessInfo(pid=301, name="obs64.exe"),                     # streaming app -> SKIP
            ProcessInfo(pid=302, name="TikTok LIVE Studio.exe"),        # streaming app -> SKIP
            ProcessInfo(pid=500, name="CalculatorApp.exe"),             # user background app -> TRIM
            ProcessInfo(pid=501, name="Notepad.exe"),                   # user background app -> TRIM
            ProcessInfo(pid=600, name="ElevatedTool.exe"),              # AccessDenied -> ignore gracefully
        ]

        with mock.patch.object(win_mod.ctypes, "windll", fake_windll, create=True):
            count = platform.trim_background_ram(
                procs,
                skip_pids={100},
                skip_names={"valorant-win64-shipping.exe"},
            )

        self.assertEqual(count, 2)
        self.assertEqual(opened_pids, [500, 501, 600])
        self.assertEqual(trimmed_handles, [20500, 20501])
        self.assertEqual(fake_kernel32.CloseHandle.call_count, 2)

    def test_discord_obs_tiktok_protected_from_close_apps_auto_close_heavy_and_ram_trim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(
                exit_grace_seconds=0.0,
                relaunch_delay_seconds=0.0,
                state_file=str(Path(tmp) / "state.json"),
                games=[GameEntry(name="Valorant", processes=["VALORANT-Win64-Shipping.exe"])],
                # Even if accidentally listed in close_apps or exceeding heavy RAM threshold,
                # streaming_apps & voice_apps MUST stay protected!
                close_apps=[
                    BackgroundAppRule(process="Discord.exe", relaunch=True),
                    BackgroundAppRule(process="obs64.exe", relaunch=True),
                    BackgroundAppRule(process="chrome.exe", relaunch=True),
                ],
                auto_close_heavy=AutoCloseHeavyConfig(
                    enabled=True,
                    memory_threshold_mb=500.0,
                    relaunch=True,
                    safelist=[],
                ),
            )
            procs = [
                ProcessInfo(pid=10, name="Discord.exe", exe=r"C:\Discord\Discord.exe", memory_mb=1200.0),
                ProcessInfo(pid=11, name="obs64.exe", exe=r"C:\OBS\obs64.exe", memory_mb=1800.0),
                ProcessInfo(
                    pid=12,
                    name="TikTok LIVE Studio.exe",
                    exe=r"C:\TikTok\TikTok LIVE Studio.exe",
                    memory_mb=1600.0,
                ),
                ProcessInfo(pid=13, name="chrome.exe", exe=r"C:\Chrome\chrome.exe", memory_mb=900.0),
                ProcessInfo(pid=14, name="MemoryHog.exe", exe=r"C:\Hog\MemoryHog.exe", memory_mb=1400.0),
                ProcessInfo(pid=15, name="Notepad.exe", exe=r"C:\Windows\notepad.exe", memory_mb=40.0),
                ProcessInfo(
                    pid=99,
                    name="VALORANT-Win64-Shipping.exe",
                    exe=r"C:\Riot\VALORANT-Win64-Shipping.exe",
                    memory_mb=3200.0,
                ),
            ]
            plat = DryRunPlatform(processes=procs)
            ctrl = GameModeController(cfg, plat, StateStore(cfg.state_file), sleeper=lambda _: None)
            ctrl.poll_once(now=0.0)

            remaining = {p.name for p in plat.list_processes()}
            # Discord, OBS, TikTok LIVE Studio stay open; Chrome & MemoryHog closed
            self.assertIn("Discord.exe", remaining)
            self.assertIn("obs64.exe", remaining)
            self.assertIn("TikTok LIVE Studio.exe", remaining)
            self.assertNotIn("chrome.exe", remaining)
            self.assertNotIn("MemoryHog.exe", remaining)

            # EmptyWorkingSet only trimmed Notepad (pid 15) — skipped Discord (10), OBS (11), TikTok (12), Valorant (99)
            self.assertEqual(plat.trimmed_pids, [15])
            # OBS & TikTok LIVE Studio received streaming boost; Valorant received game boost
            self.assertEqual(plat.boosted_pids, {99})
            self.assertEqual(plat.boosted_streaming_pids, {11, 12})


if __name__ == "__main__":
    unittest.main()
