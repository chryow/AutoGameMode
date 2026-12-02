"""Mocked unit tests for Windows safety hardening, live reload, blind-debugging logs, and frozen launcher."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from game_mode import launcher, logging_setup, paths, single_instance
from game_mode.config import (
    AppConfig,
    AutoCloseHeavyConfig,
    GameEntry,
    save_config,
)
from game_mode.models import ClosedAppRecord, ProcessInfo, SwitcherState
from game_mode.platform.dry_run import DryRunPlatform
from game_mode.platform.windows import (
    CREATE_NO_WINDOW,
    WindowsPlatform,
    pick_primary_launch_process,
)
from game_mode.state import StateStore
from game_mode.watcher import GameModeController


class TestWindowsSubprocessFlags(unittest.TestCase):
    """Verify CREATE_NO_WINDOW (0x08000000) is passed to every Windows subprocess call."""

    def test_powercfg_passes_create_no_window_on_windows(self) -> None:
        fake_result = subprocess.CompletedProcess(
            args=["powercfg", "/getactivescheme"],
            returncode=0,
            stdout="Power Scheme GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (Balanced)\n",
            stderr="",
        )
        # Instantiate WindowsPlatform without executing Windows-only __init__ checks
        platform = object.__new__(WindowsPlatform)

        with (
            mock.patch.object(sys, "platform", "win32"),
            mock.patch("subprocess.run", return_value=fake_result) as mock_run,
        ):
            plan = platform.get_active_power_plan()

        self.assertIsNotNone(plan)
        assert plan is not None
        self.assertEqual(plan.name, "Balanced")
        mock_run.assert_called_once()
        _, kwargs = mock_run.call_args
        self.assertEqual(kwargs["creationflags"], 0x08000000)
        self.assertEqual(kwargs["creationflags"], CREATE_NO_WINDOW)

    def test_powercfg_setactive_and_list_pass_create_no_window_on_windows(self) -> None:
        list_out = (
            "Power Scheme GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (Balanced) *\n"
            "Power Scheme GUID: 8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c  (High performance)\n"
        )
        side_effects = [
            subprocess.CompletedProcess(["powercfg", "/list"], 0, list_out, ""),
            subprocess.CompletedProcess(["powercfg", "/setactive", "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"], 0, "", ""),
        ]
        platform = object.__new__(WindowsPlatform)

        with (
            mock.patch.object(sys, "platform", "win32"),
            mock.patch("subprocess.run", side_effect=side_effects) as mock_run,
        ):
            applied = platform.set_power_plan("high_performance")

        self.assertIsNotNone(applied)
        self.assertEqual(mock_run.call_count, 2)
        for call in mock_run.call_args_list:
            self.assertEqual(call.kwargs["creationflags"], 0x08000000)

    def test_relaunch_application_passes_create_no_window_on_windows(self) -> None:
        platform = object.__new__(WindowsPlatform)
        record = ClosedAppRecord(
            name="Spotify.exe",
            exe=r"C:\Users\Player\AppData\Roaming\Spotify\Spotify.exe",
            cmdline=[r"C:\Users\Player\AppData\Roaming\Spotify\Spotify.exe"],
            relaunch=True,
        )

        with (
            mock.patch.object(sys, "platform", "win32"),
            mock.patch("os.path.isfile", return_value=True),
            mock.patch("os.path.islink", return_value=False),
            mock.patch.object(platform, "list_processes", return_value=[]),
            mock.patch("subprocess.Popen") as mock_popen,
        ):
            ok = platform.relaunch_application(record)

        self.assertTrue(ok)
        mock_popen.assert_called_once()
        flags = mock_popen.call_args.kwargs["creationflags"]
        self.assertTrue(flags & 0x08000000, f"Expected CREATE_NO_WINDOW bit set in 0x{flags:X}")


class TestSingleInstanceGuard(unittest.TestCase):
    """Verify Windows named mutex behavior and safe non-Windows no-op."""

    def test_windows_mutex_first_and_duplicate_instance(self) -> None:
        fake_kernel32 = mock.MagicMock()
        fake_kernel32.CreateMutexW.return_value = 4242
        fake_kernel32.GetLastError.return_value = 0

        fake_windll = SimpleNamespace(kernel32=fake_kernel32)
        with (
            mock.patch.object(sys, "platform", "win32"),
            mock.patch.object(single_instance.ctypes, "windll", fake_windll, create=True),
        ):
            guard = single_instance.SingleInstanceGuard()
            self.assertTrue(guard.acquire())
            fake_kernel32.CreateMutexW.assert_called_once_with(
                None, False, r"Local\AutoGameMode_SingleInstance"
            )
            guard.release()
            fake_kernel32.CloseHandle.assert_called_once_with(4242)

            # Second instance gets ERROR_ALREADY_EXISTS (183)
            fake_kernel32.reset_mock()
            fake_kernel32.CreateMutexW.return_value = 9999
            fake_kernel32.GetLastError.return_value = 183
            guard2 = single_instance.SingleInstanceGuard()
            self.assertFalse(guard2.acquire())
            fake_kernel32.CloseHandle.assert_called_once_with(9999)

    def test_non_windows_is_safe_noop(self) -> None:
        with mock.patch.object(sys, "platform", "linux"):
            with single_instance.SingleInstanceGuard() as acquired:
                self.assertTrue(acquired)


class TestLiveConfigReloadAndCorruptState(unittest.TestCase):
    """Verify live config.json mtime reload, malformed JSON resilience, and corrupt state recovery."""

    def test_live_config_reload_updates_on_valid_edit_and_retains_on_malformed_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            state_path = Path(tmp) / "state.json"

            initial_cfg = AppConfig(
                exit_grace_seconds=10.0,
                state_file=str(state_path),
                games=[GameEntry(name="Valorant", processes=["VALORANT-Win64-Shipping.exe"])],
            )
            save_config(initial_cfg, cfg_path)

            platform = DryRunPlatform(processes=[])
            ctrl = GameModeController(
                initial_cfg,
                platform,
                StateStore(state_path),
                config_path=cfg_path,
                sleeper=lambda _: None,
            )

            # 1. Valid edit on disk (bump mtime to guarantee change on coarse filesystems)
            updated_cfg = AppConfig(
                exit_grace_seconds=25.0,
                state_file=str(state_path),
                games=[
                    GameEntry(name="Valorant", processes=["VALORANT-Win64-Shipping.exe"]),
                    GameEntry(name="Elden Ring", processes=["eldenring.exe"]),
                ],
            )
            save_config(updated_cfg, cfg_path)
            st = cfg_path.stat()
            os.utime(cfg_path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))

            ctrl.poll_once(now=1.0)
            self.assertEqual(ctrl.config.exit_grace_seconds, 25.0)
            self.assertEqual([g.name for g in ctrl.config.games], ["Valorant", "Elden Ring"])

            # 2. Malformed JSON edit on disk -> logs ERROR and retains last known good config
            cfg_path.write_text("{ malformed json !!!", encoding="utf-8")
            st2 = cfg_path.stat()
            os.utime(cfg_path, ns=(st2.st_atime_ns, st2.st_mtime_ns + 4_000_000_000))

            with self.assertLogs("game_mode.watcher", level="ERROR") as log_ctx:
                ctrl.poll_once(now=2.0)

            self.assertTrue(any("[ERROR]" in msg for msg in log_ctx.output))
            self.assertEqual(ctrl.config.exit_grace_seconds, 25.0)
            self.assertEqual([g.name for g in ctrl.config.games], ["Valorant", "Elden Ring"])

            # 3. Invalid schema (negative exit_grace_seconds) -> logs ERROR and retains valid config
            cfg_path.write_text('{"exit_grace_seconds": -5}', encoding="utf-8")
            st3 = cfg_path.stat()
            os.utime(cfg_path, ns=(st3.st_atime_ns, st3.st_mtime_ns + 6_000_000_000))

            with self.assertLogs("game_mode.watcher", level="ERROR"):
                ctrl.poll_once(now=3.0)

            self.assertEqual(ctrl.config.exit_grace_seconds, 25.0)

    def test_corrupted_state_json_recovers_cleanly_on_startup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            state_path.write_text("<<<CORRUPTED STATE FILE>>>\x00\x01", encoding="utf-8")

            store = StateStore(state_path)
            self.assertIsNone(store.load())

            cfg = AppConfig(state_file=str(state_path))
            platform = DryRunPlatform(processes=[])
            ctrl = GameModeController(cfg, platform, store, sleeper=lambda _: None)

            # Startup crash recovery must not crash and leaves switcher cleanly IDLE
            self.assertFalse(ctrl.recover_if_needed())
            self.assertEqual(ctrl.state, SwitcherState.IDLE)


class TestSafelistAndProcessSelection(unittest.TestCase):
    """Verify protected tray utilities and primary process selection."""

    def test_smartdownloads_and_audioprofileswitcher_protected_from_auto_close_heavy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(
                exit_grace_seconds=0.0,
                relaunch_delay_seconds=0.0,
                state_file=str(Path(tmp) / "state.json"),
                games=[GameEntry(name="Valorant", processes=["VALORANT-Win64-Shipping.exe"])],
                close_apps=[],
                auto_close_heavy=AutoCloseHeavyConfig(
                    enabled=True,
                    memory_threshold_mb=500.0,
                    relaunch=True,
                    # Even with an empty custom safelist, built-in protection must hold!
                    safelist=[],
                ),
            )
            procs = [
                ProcessInfo(pid=1, name="SmartDownloads.exe", exe=r"C:\Tools\SmartDownloads.exe", memory_mb=1500.0),
                ProcessInfo(
                    pid=2,
                    name="AudioProfileSwitcher.exe",
                    exe=r"C:\Tools\AudioProfileSwitcher.exe",
                    memory_mb=1500.0,
                ),
                ProcessInfo(pid=3, name="MemoryHog.exe", exe=r"C:\Apps\MemoryHog.exe", memory_mb=1500.0),
                ProcessInfo(
                    pid=4,
                    name="VALORANT-Win64-Shipping.exe",
                    exe=r"C:\Riot Games\VALORANT-Win64-Shipping.exe",
                    memory_mb=3200.0,
                ),
            ]
            platform = DryRunPlatform(processes=procs)
            ctrl = GameModeController(cfg, platform, StateStore(cfg.state_file), sleeper=lambda _: None)
            ctrl.poll_once(now=0.0)

            remaining = {p.name for p in platform.list_processes()}
            self.assertIn("SmartDownloads.exe", remaining)
            self.assertIn("AudioProfileSwitcher.exe", remaining)
            self.assertIn("VALORANT-Win64-Shipping.exe", remaining)
            self.assertNotIn("MemoryHog.exe", remaining)

    def test_pick_primary_launch_process_ignores_renderer_and_helper_children(self) -> None:
        edge_exe = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
        procs = [
            ProcessInfo(pid=501, ppid=500, name="msedge.exe", exe=edge_exe, cmdline=(edge_exe, "--type=renderer")),
            ProcessInfo(pid=502, ppid=500, name="msedge.exe", exe=edge_exe, cmdline=(edge_exe, "--type=gpu-process")),
            ProcessInfo(pid=503, ppid=500, name="msedge.exe", exe=edge_exe, cmdline=(edge_exe, "--type=utility")),
            ProcessInfo(pid=500, ppid=10, name="msedge.exe", exe=edge_exe, cmdline=(edge_exe,)),
        ]
        primary = pick_primary_launch_process(procs)
        self.assertIsNotNone(primary)
        assert primary is not None
        self.assertEqual(primary.pid, 500)
        self.assertEqual(primary.cmdline, (edge_exe,))


class TestFrozenPathsLoggingAndLauncher(unittest.TestCase):
    """Verify frozen-exe path handling, crash.log hooks, rotating gamemode.log, and launcher."""

    def test_frozen_runtime_dir_prefers_exe_dir_and_falls_back_when_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            exe_dir = Path(tmp) / "portable"
            exe_dir.mkdir()
            fake_exe = exe_dir / "AutoGameMode-win-x64.exe"
            fake_exe.write_bytes(b"")
            fallback_dir = Path(tmp) / "localappdata" / "AutoGameMode"

            with (
                mock.patch.object(sys, "frozen", True, create=True),
                mock.patch.object(sys, "executable", str(fake_exe)),
                mock.patch.object(paths, "local_appdata_dir", return_value=fallback_dir),
            ):
                # Writable exe dir -> resolved next to .exe
                self.assertEqual(paths.resolve_runtime_dir(), exe_dir.resolve())

                # Read-only exe dir -> transparent fallback to LocalAppData
                with mock.patch.object(paths, "is_dir_writable", return_value=False):
                    self.assertEqual(paths.resolve_runtime_dir(), fallback_dir)

    def test_rotating_gamemode_log_and_crash_hooks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "gamemode.log"
            crash_path = Path(tmp) / "crash.log"

            configured = logging_setup.configure_logging(
                "INFO",
                log_path,
                enable_console=False,
                max_bytes=512 * 1024,
                backup_count=1,
            )
            self.assertEqual(configured, log_path)

            test_logger = logging.getLogger("game_mode.test")
            test_logger.info("[ENTER] Test game detected")
            test_logger.info("[REVERT] Restored power plan")
            for h in logging.getLogger().handlers:
                h.flush()

            content = log_path.read_text(encoding="utf-8")
            self.assertIn("[ENTER] Test game detected", content)
            self.assertIn("[REVERT] Restored power plan", content)

            # Verify crash report appends timestamped full traceback
            orig_sys_hook = sys.excepthook
            orig_thread_hook = threading.excepthook
            try:
                logging_setup.install_crash_hooks(crash_path)
                try:
                    raise RuntimeError("simulated fatal boom")
                except RuntimeError:
                    exc_type, exc_val, exc_tb = sys.exc_info()
                    assert exc_type is not None and exc_val is not None
                    with mock.patch.object(sys, "stderr", None):
                        sys.excepthook(exc_type, exc_val, exc_tb)

                crash_text = crash_path.read_text(encoding="utf-8")
                self.assertIn("=== CRASH", crash_text)
                self.assertIn("RuntimeError: simulated fatal boom", crash_text)
            finally:
                sys.excepthook = orig_sys_hook
                threading.excepthook = orig_thread_hook
                logging.basicConfig(handlers=[logging.NullHandler()], force=True)

    def test_launcher_auto_inits_config_and_invokes_run_tray(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime_dir = Path(tmp)
            cfg_path = runtime_dir / "config.json"

            with (
                mock.patch.object(paths, "resolve_runtime_dir", return_value=runtime_dir),
                mock.patch.object(launcher, "default_config_path", return_value=cfg_path),
                mock.patch.object(launcher, "default_state_path", return_value=runtime_dir / "state.json"),
                mock.patch.object(launcher, "default_log_path", return_value=runtime_dir / "gamemode.log"),
                mock.patch.object(launcher, "default_crash_log_path", return_value=runtime_dir / "crash.log"),
                mock.patch.object(launcher, "install_crash_hooks"),
                mock.patch.object(launcher, "configure_logging"),
                mock.patch.object(launcher, "cli_main", return_value=0) as mock_cli,
            ):
                rc = launcher.launch([])

            self.assertEqual(rc, 0)
            self.assertTrue(cfg_path.exists())
            mock_cli.assert_called_once_with(["run", "--tray", "--config", str(cfg_path)])


if __name__ == "__main__":
    unittest.main()
