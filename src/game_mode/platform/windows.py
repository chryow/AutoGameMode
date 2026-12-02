"""Windows 10/11 platform backend: powercfg, Focus Assist (WNF + Registry), and Win32 process control."""

from __future__ import annotations

import ctypes
import logging
import os
import re
import subprocess
import sys
import time
from typing import Any

from game_mode.config import FocusAssistConfig, PowerConfig
from game_mode.models import (
    ClosedAppRecord,
    FocusAssistSnapshot,
    PowerPlanInfo,
    ProcessInfo,
)
from game_mode.platform.base import PlatformBackend

logger = logging.getLogger(__name__)

# Well-known Windows power scheme GUIDs
POWER_PLAN_ALIASES: dict[str, tuple[str, str]] = {
    "balanced": ("381b4222-f694-41f0-9685-ff5bb260df2e", "Balanced"),
    "high_performance": ("8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c", "High performance"),
    "high performance": ("8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c", "High performance"),
    "power_saver": ("a1841308-3541-4fab-bc81-f71556f20b4a", "Power saver"),
    "power saver": ("a1841308-3541-4fab-bc81-f71556f20b4a", "Power saver"),
    "ultimate_performance": ("e9a42b02-d5df-448d-aa00-03f14749eb61", "Ultimate Performance"),
    "ultimate performance": ("e9a42b02-d5df-448d-aa00-03f14749eb61", "Ultimate Performance"),
}

GUID_RE = re.compile(
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
)
PLAN_LINE_RE = re.compile(
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\s*\(([^)]+)\)"
)

# Windows Notification Facility (WNF) state IDs for Focus Assist / Quiet Hours
WNF_SHEL_QUIET_MOMENT_SHELL_MODE_CHANGED = 0x0D83063EA3BF5075
WNF_SHEL_QUIETHOURS_ACTIVE_PROFILE_CHANGED = 0x0D83063EA3BF1C75

WNF_MODE_VALUES: dict[str, int] = {
    "off": 0,
    "game": 1,
    "fullscreen": 2,
}

NOTIFICATIONS_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Notifications\Settings"
TOASTS_ENABLED_VALUE = "NOC_GLOBAL_SETTING_TOASTS_ENABLED"

# Command-line substrings that indicate a Chromium/Electron helper subprocess rather than the main app
CHILD_HELPER_ARG_MARKERS = (
    "--type=renderer",
    "--type=gpu-process",
    "--type=utility",
    "--type=crashpad-handler",
    "--type=ppapi",
    "--type=zygote",
    "--type=broker",
    "--utility-sub-type=",
)


def parse_powercfg_scheme(output: str) -> PowerPlanInfo | None:
    """Parse a power scheme GUID and friendly name from `powercfg` output (locale-agnostic)."""
    match = PLAN_LINE_RE.search(output)
    if match:
        return PowerPlanInfo(guid=match.group(1).lower(), name=match.group(2).strip())
    guid_match = GUID_RE.search(output)
    if guid_match:
        guid = guid_match.group(1).lower()
        return PowerPlanInfo(guid=guid, name=guid)
    return None


def parse_powercfg_list(output: str) -> list[PowerPlanInfo]:
    """Parse all available power plans from `powercfg /list` output (locale-agnostic)."""
    plans: list[PowerPlanInfo] = []
    seen: set[str] = set()
    for line in output.splitlines():
        plan = parse_powercfg_scheme(line)
        if plan and plan.guid not in seen:
            seen.add(plan.guid)
            plans.append(plan)
    return plans


def resolve_power_plan_target(
    target: str,
    available_plans: list[PowerPlanInfo],
) -> tuple[PowerPlanInfo | None, str | None]:
    """Resolve a target alias, GUID, or friendly name against available power plans.

    Returns (matched_plan, well_known_guid_to_duplicate_if_missing).
    """
    cleaned = target.strip()
    lower = cleaned.lower()

    alias_entry = POWER_PLAN_ALIASES.get(lower)
    desired_guid = alias_entry[0] if alias_entry else None
    desired_name = alias_entry[1].lower() if alias_entry else lower

    if GUID_RE.fullmatch(cleaned):
        desired_guid = lower

    # 1. Exact GUID match in available plans
    if desired_guid:
        for plan in available_plans:
            if plan.guid.lower() == desired_guid:
                return plan, desired_guid

    # 2. Exact friendly name match (case-insensitive)
    for plan in available_plans:
        if plan.name.strip().lower() == desired_name:
            return plan, desired_guid

    # 3. Partial friendly name match (e.g. "High performance" matches "High Performance (Custom)")
    for plan in available_plans:
        if desired_name in plan.name.strip().lower():
            return plan, desired_guid

    return None, desired_guid


def pick_primary_launch_process(processes: list[ProcessInfo]) -> ProcessInfo | None:
    """Select the root/main process from a group sharing the same executable name.

    For multi-process apps (Chrome, Edge, Slack, Spotify, Discord), child renderer/GPU
    processes contain flags like `--type=renderer` and should not be used to relaunch
    the app. This function prefers processes whose parent is NOT in the group and whose
    command line does not include helper markers.
    """
    if not processes:
        return None

    pids = {p.pid for p in processes}

    def _is_helper(proc: ProcessInfo) -> bool:
        joined = " ".join(proc.cmdline).lower()
        return any(marker in joined for marker in CHILD_HELPER_ARG_MARKERS)

    def _score(proc: ProcessInfo) -> tuple[int, int, int, int]:
        has_exe = 0 if proc.exe else 1
        is_helper = 1 if _is_helper(proc) else 0
        has_same_name_parent = 1 if (proc.ppid is not None and proc.ppid in pids) else 0
        arg_count = len(proc.cmdline)
        return (has_exe, is_helper, has_same_name_parent, arg_count)

    return min(processes, key=_score)


def build_relaunch_command(proc: ProcessInfo) -> list[str]:
    """Build a clean command line to relaunch a closed application."""
    if proc.cmdline:
        joined = " ".join(proc.cmdline).lower()
        if not any(marker in joined for marker in CHILD_HELPER_ARG_MARKERS):
            return list(proc.cmdline)
    if proc.exe:
        return [proc.exe]
    return []


CREATE_NO_WINDOW = 0x08000000


def _subprocess_creation_flags() -> int:
    """Return CREATE_NO_WINDOW (0x08000000) on Windows to prevent CMD flashes."""
    if sys.platform == "win32":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", CREATE_NO_WINDOW))
    return 0


class WindowsPlatform(PlatformBackend):
    """Concrete Windows 10/11 implementation using powercfg, ntdll WNF, winreg, and psutil."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError(
                "WindowsPlatform can only run on Windows. Use --dry-run or `simulate` on non-Windows OS."
            )
        try:
            import psutil  # noqa: F401
        except ImportError as exc:
            raise RuntimeError(
                "psutil is required for Windows process monitoring. Install with: pip install psutil"
            ) from exc

    # ------------------------------------------------------------------
    # Power Plan Management (powercfg)
    # ------------------------------------------------------------------
    def _run_powercfg(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["powercfg", *args],
            capture_output=True,
            text=True,
            check=False,
            creationflags=_subprocess_creation_flags(),
        )

    def get_active_power_plan(self) -> PowerPlanInfo | None:
        result = self._run_powercfg(["/getactivescheme"])
        if result.returncode != 0:
            logger.error("powercfg /getactivescheme failed: %s", result.stderr.strip())
            return None
        return parse_powercfg_scheme(result.stdout)

    def list_power_plans(self) -> list[PowerPlanInfo]:
        result = self._run_powercfg(["/list"])
        if result.returncode != 0:
            logger.error("powercfg /list failed: %s", result.stderr.strip())
            return []
        return parse_powercfg_list(result.stdout)

    def set_power_plan(
        self,
        target: str,
        power_config: PowerConfig | None = None,
    ) -> PowerPlanInfo | None:
        plans = self.list_power_plans()
        matched, duplicate_guid = resolve_power_plan_target(target, plans)

        create_if_missing = power_config.create_if_missing if power_config else True
        if matched is None and duplicate_guid and create_if_missing:
            logger.info(
                "Power plan %r not listed; attempting `powercfg /duplicatescheme %s`.",
                target,
                duplicate_guid,
            )
            dup = self._run_powercfg(["/duplicatescheme", duplicate_guid])
            if dup.returncode == 0:
                matched = parse_powercfg_scheme(dup.stdout)
            else:
                logger.warning(
                    "Could not duplicate power scheme %s: %s",
                    duplicate_guid,
                    dup.stderr.strip() or dup.stdout.strip(),
                )

        if matched is None:
            logger.error(
                "Power plan %r could not be found among available plans: %s",
                target,
                [p.name for p in plans],
            )
            return None

        res = self._run_powercfg(["/setactive", matched.guid])
        if res.returncode != 0:
            logger.error(
                "[ERROR] Failed to activate power plan %s (%s): %s",
                matched.name,
                matched.guid,
                res.stderr.strip() or res.stdout.strip(),
            )
            return None

        logger.info("[ENTER] Activated power plan: %s (%s)", matched.name, matched.guid)
        return matched

    def restore_power_plan(self, plan: PowerPlanInfo) -> bool:
        res = self._run_powercfg(["/setactive", plan.guid])
        if res.returncode != 0:
            logger.error(
                "[ERROR] Failed to restore power plan %s (%s): %s",
                plan.name,
                plan.guid,
                res.stderr.strip() or res.stdout.strip(),
            )
            return False
        logger.info("[REVERT] Restored power plan: %s (%s)", plan.name, plan.guid)
        return True

    # ------------------------------------------------------------------
    # Focus Assist / Do Not Disturb (ntdll WNF + HKCU Registry fallback)
    # ------------------------------------------------------------------
    def _query_wnf_dword(self, state_id: int) -> int | None:
        try:
            ntdll = ctypes.WinDLL("ntdll")
            nt_query = ntdll.NtQueryWnfStateData
            nt_query.argtypes = [
                ctypes.POINTER(ctypes.c_uint64),
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_uint32),
            ]
            nt_query.restype = ctypes.c_long

            state_name = ctypes.c_uint64(state_id)
            change_stamp = ctypes.c_uint32(0)
            buf = ctypes.c_uint32(0)
            buf_size = ctypes.c_uint32(ctypes.sizeof(buf))

            status = nt_query(
                ctypes.byref(state_name),
                None,
                None,
                ctypes.byref(change_stamp),
                ctypes.byref(buf),
                ctypes.byref(buf_size),
            )
            if status == 0 and buf_size.value >= 4:
                return int(buf.value)
            logger.debug("NtQueryWnfStateData(0x%X) returned status=0x%X", state_id, status & 0xFFFFFFFF)
        except Exception as exc:
            logger.debug("Failed to query WNF state 0x%X: %s", state_id, exc)
        return None

    def _update_wnf_dword(self, state_id: int, value: int) -> bool:
        try:
            ntdll = ctypes.WinDLL("ntdll")
            nt_update = ntdll.NtUpdateWnfStateData
            nt_update.argtypes = [
                ctypes.POINTER(ctypes.c_uint64),
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.c_uint32,
            ]
            nt_update.restype = ctypes.c_long

            state_name = ctypes.c_uint64(state_id)
            buf = ctypes.c_uint32(value)

            status = nt_update(
                ctypes.byref(state_name),
                ctypes.byref(buf),
                ctypes.sizeof(buf),
                None,
                None,
                0,
                0,
            )
            if status == 0:
                return True
            logger.warning(
                "NtUpdateWnfStateData(0x%X, %d) failed with NTSTATUS 0x%08X",
                state_id,
                value,
                status & 0xFFFFFFFF,
            )
        except Exception as exc:
            logger.warning("Failed to update WNF state 0x%X: %s", state_id, exc)
        return False

    def _read_toasts_registry(self) -> tuple[bool, int | None]:
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, NOTIFICATIONS_REG_PATH, 0, winreg.KEY_READ) as key:
                val, _ = winreg.QueryValueEx(key, TOASTS_ENABLED_VALUE)
                return True, int(val)
        except FileNotFoundError:
            return False, None
        except OSError as exc:
            logger.warning("Could not read notification registry key: %s", exc)
            return False, None

    def _write_toasts_registry(self, value: int | None, delete: bool = False) -> bool:
        import winreg

        try:
            with winreg.CreateKeyEx(
                winreg.HKEY_CURRENT_USER,
                NOTIFICATIONS_REG_PATH,
                0,
                winreg.KEY_SET_VALUE,
            ) as key:
                if delete:
                    try:
                        winreg.DeleteValue(key, TOASTS_ENABLED_VALUE)
                    except FileNotFoundError:
                        pass
                else:
                    assert value is not None
                    winreg.SetValueEx(key, TOASTS_ENABLED_VALUE, 0, winreg.REG_DWORD, int(value))
            self._broadcast_setting_change()
            return True
        except OSError as exc:
            logger.warning("Could not write notification registry key: %s", exc)
            return False

    def _broadcast_setting_change(self) -> None:
        try:
            HWND_BROADCAST = 0xFFFF
            WM_SETTINGCHANGE = 0x001A
            SMTO_ABORTIFHUNG = 0x0002
            result = ctypes.c_size_t(0)
            ctypes.windll.user32.SendMessageTimeoutW(
                HWND_BROADCAST,
                WM_SETTINGCHANGE,
                0,
                "Policy",
                SMTO_ABORTIFHUNG,
                1000,
                ctypes.byref(result),
            )
        except Exception:
            pass

    def enable_focus_assist(self, config: FocusAssistConfig) -> FocusAssistSnapshot:
        wnf_quiet = self._query_wnf_dword(WNF_SHEL_QUIET_MOMENT_SHELL_MODE_CHANGED)
        wnf_profile = self._query_wnf_dword(WNF_SHEL_QUIETHOURS_ACTIVE_PROFILE_CHANGED)
        reg_existed, reg_value = self._read_toasts_registry()

        snapshot = FocusAssistSnapshot(
            wnf_quiet_moment=wnf_quiet,
            wnf_active_profile=wnf_profile,
            toasts_enabled_existed=reg_existed,
            toasts_enabled_value=reg_value,
            method_used=config.method,
        )

        if config.method in {"wnf", "both"}:
            mode_val = WNF_MODE_VALUES.get(config.wnf_mode, 2)
            # Windows Focus Assist WNF transitions reliably when reset to 0 briefly first
            self._update_wnf_dword(WNF_SHEL_QUIET_MOMENT_SHELL_MODE_CHANGED, 0)
            time.sleep(0.05)
            ok = self._update_wnf_dword(WNF_SHEL_QUIET_MOMENT_SHELL_MODE_CHANGED, mode_val)
            logger.info(
                "[ENTER] Focus Assist WNF trigger (%s=%d): %s",
                config.wnf_mode,
                mode_val,
                "OK" if ok else "failed",
            )

        if config.method in {"registry", "both"}:
            ok = self._write_toasts_registry(0, delete=False)
            logger.info("[ENTER] Notification toasts registry suppression: %s", "OK" if ok else "failed")

        return snapshot

    def restore_focus_assist(self, snapshot: FocusAssistSnapshot) -> bool:
        success = True

        if snapshot.method_used in {"wnf", "both"}:
            target_val = snapshot.wnf_quiet_moment if snapshot.wnf_quiet_moment is not None else 0
            ok = self._update_wnf_dword(WNF_SHEL_QUIET_MOMENT_SHELL_MODE_CHANGED, target_val)
            logger.info("[REVERT] Restored Focus Assist WNF state to %d: %s", target_val, "OK" if ok else "failed")
            success = success and ok

        if snapshot.method_used in {"registry", "both"}:
            if snapshot.toasts_enabled_existed and snapshot.toasts_enabled_value is not None:
                ok = self._write_toasts_registry(snapshot.toasts_enabled_value, delete=False)
            else:
                ok = self._write_toasts_registry(None, delete=True)
            logger.info("[REVERT] Restored notification toasts registry state: %s", "OK" if ok else "failed")
            success = success and ok

        return success

    # ------------------------------------------------------------------
    # Process Inspection, Graceful Close & Detached Relaunch
    # ------------------------------------------------------------------
    def list_processes(self) -> list[ProcessInfo]:
        import psutil

        result: list[ProcessInfo] = []
        attrs = ["pid", "ppid", "name", "exe", "cmdline", "cwd", "memory_info"]
        for proc in psutil.process_iter(attrs=attrs):
            try:
                info = proc.info
                name = info.get("name") or ""
                if not name:
                    continue
                mem_info = info.get("memory_info")
                mem_mb = (mem_info.rss / (1024 * 1024)) if mem_info else 0.0
                cmdline_raw = info.get("cmdline") or []
                result.append(
                    ProcessInfo(
                        pid=int(info["pid"]),
                        ppid=int(info["ppid"]) if info.get("ppid") is not None else None,
                        name=name,
                        exe=info.get("exe"),
                        cmdline=tuple(str(x) for x in cmdline_raw),
                        cwd=info.get("cwd"),
                        memory_mb=mem_mb,
                    )
                )
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
        return result

    def _send_wm_close_to_pids(self, target_pids: set[int]) -> int:
        """Send WM_CLOSE to all visible/top-level windows owned by target_pids."""
        WM_CLOSE = 0x0010
        user32 = ctypes.windll.user32
        sent_count = 0

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _callback(hwnd: Any, _lparam: Any) -> bool:
            nonlocal sent_count
            pid = ctypes.c_ulong(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in target_pids:
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
                sent_count += 1
            return True

        cb = WNDENUMPROC(_callback)
        user32.EnumWindows(cb, 0)
        return sent_count

    def close_application(
        self,
        process_name: str,
        processes: list[ProcessInfo],
        *,
        graceful_timeout: float = 5.0,
        force_kill: bool = True,
        relaunch: bool = True,
    ) -> ClosedAppRecord | None:
        import psutil

        if not processes:
            return None

        primary = pick_primary_launch_process(processes)
        relaunch_cmd = build_relaunch_command(primary) if primary else []

        target_pids = {p.pid for p in processes if p.pid != os.getpid()}
        if not target_pids:
            return None

        ps_procs: list[psutil.Process] = []
        for pid in target_pids:
            try:
                ps_procs.append(psutil.Process(pid))
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        if not ps_procs:
            return None

        # Step 1: Request graceful close via WM_CLOSE
        try:
            self._send_wm_close_to_pids(target_pids)
        except Exception as exc:
            logger.debug("WM_CLOSE failed for %s: %s", process_name, exc)

        gone, alive = psutil.wait_procs(ps_procs, timeout=graceful_timeout)

        # Step 2: Escalate to terminate -> kill if configured
        if alive and force_kill:
            for proc in alive:
                try:
                    proc.terminate()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            gone2, alive2 = psutil.wait_procs(alive, timeout=2.0)
            gone.extend(gone2)
            for proc in alive2:
                try:
                    proc.kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            gone3, alive3 = psutil.wait_procs(alive2, timeout=2.0)
            gone.extend(gone3)
            if alive3:
                logger.warning(
                    "Some processes for %s could not be terminated: %s",
                    process_name,
                    [p.pid for p in alive3],
                )

        closed_pids = [p.pid for p in gone]
        if not closed_pids:
            return None

        logger.info("Closed %s (%d process(es))", process_name, len(closed_pids))
        return ClosedAppRecord(
            name=process_name,
            exe=primary.exe if primary else None,
            cmdline=relaunch_cmd,
            cwd=primary.cwd if primary else None,
            relaunch=relaunch,
            closed_pids=closed_pids,
        )

    def relaunch_application(self, record: ClosedAppRecord) -> bool:
        if not record.relaunch:
            return False

        cmd = list(record.cmdline) if record.cmdline else ([record.exe] if record.exe else [])
        if not cmd:
            logger.warning("No executable path recorded to relaunch %s", record.name)
            return False

        # Skip if already running again (e.g., user reopened it manually)
        running_names = {p.normalized_name for p in self.list_processes()}
        if record.name.strip().lower() in running_names:
            logger.info("Skipping relaunch of %s (already running).", record.name)
            return True

        # Use CREATE_NO_WINDOW (0x08000000) + CREATE_NEW_PROCESS_GROUP instead of
        # DETACHED_PROCESS (Windows ignores CREATE_NO_WINDOW when combined with DETACHED_PROCESS).
        flags = 0
        if sys.platform == "win32":
            flags = _subprocess_creation_flags() | int(
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            )
        cwd = record.cwd if (record.cwd and os.path.isdir(record.cwd)) else None

        try:
            subprocess.Popen(
                cmd,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                creationflags=flags,
            )
            logger.info("[REVERT] Relaunched %s (%s)", record.name, cmd[0])
            return True
        except OSError as exc:
            logger.error("[ERROR] Failed to relaunch %s (%s): %s", record.name, cmd, exc)
            return False
