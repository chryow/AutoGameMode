"""Windows 10/11 platform backend: powercfg, Focus Assist (WNF + Registry), and Win32 process control."""

from __future__ import annotations

import ctypes
import logging
import ntpath
import os
import re
import subprocess
import sys
import time
from typing import Any

from game_mode.config import (
    DEFAULT_STREAMING_APPS,
    DEFAULT_VOICE_APPS,
    PROTECTED_SYSTEM_PROCESSES,
    FocusAssistConfig,
    PowerConfig,
)
from game_mode.models import (
    ClosedAppRecord,
    FocusAssistSnapshot,
    PausedUtilityRecord,
    PowerPlanInfo,
    ProcessInfo,
    RegistryValueSnapshot,
)
from game_mode.platform.base import PlatformBackend

logger = logging.getLogger(__name__)

# Win32 process priority, EcoQoS power throttling, and working set trim constants
PROCESS_SET_QUOTA = 0x0100
PROCESS_SET_INFORMATION = 0x0200
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
HIGH_PRIORITY_CLASS = 0x00000080
ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000
NORMAL_PRIORITY_CLASS = 0x00000020
PROCESS_POWER_THROTTLING_CLASS = 4
PROCESS_POWER_THROTTLING_CURRENT_VERSION = 1
PROCESS_POWER_THROTTLING_EXECUTION_SPEED = 0x1


class PROCESS_POWER_THROTTLING_STATE(ctypes.Structure):
    """Win32 PROCESS_POWER_THROTTLING_STATE for SetProcessInformation(ProcessPowerThrottling)."""

    _fields_ = [
        ("Version", ctypes.c_uint32),
        ("ControlMask", ctypes.c_uint32),
        ("StateMask", ctypes.c_uint32),
    ]


# Utilities that support clean CLI pause/resume without terminating the process
PAUSABLE_UTILITIES: dict[str, tuple[str, tuple[str, ...], tuple[str, ...]]] = {
    "wallpaper32.exe": ("wallpaper_engine", ("-control", "pause"), ("-control", "play")),
    "wallpaper64.exe": ("wallpaper_engine", ("-control", "pause"), ("-control", "play")),
    "onedrive.exe": ("onedrive", ("/pause",), ("/resume",)),
}

UTILITY_RESUME_ARGS: dict[str, tuple[str, ...]] = {
    "wallpaper_engine": ("-control", "play"),
    "onedrive": ("/resume",),
}

UTILITY_ALLOWED_EXES: dict[str, frozenset[str]] = {
    "wallpaper_engine": frozenset({"wallpaper32.exe", "wallpaper64.exe"}),
    "onedrive": frozenset({"onedrive.exe"}),
}

LOAD_LIBRARY_SEARCH_SYSTEM32 = 0x00000800
WIN_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")

# HKCU Game Mode / Game DVR / Game Bar / DWM Transparency DWORD targets:
# (subkey, value_name, desired_game_mode_value)
GAME_DVR_TARGETS: tuple[tuple[str, str, int], ...] = (
    (r"Software\Microsoft\GameBar", "AutoGameModeEnabled", 1),
    (r"Software\Microsoft\GameBar", "UseNexusForGameBarEnabled", 0),
    (r"Software\Microsoft\Windows\CurrentVersion\GameDVR", "AppCaptureEnabled", 0),
    (r"System\GameConfigStore", "HistoricalCaptureEnabled", 0),
    (r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize", "EnableTransparency", 0),
)

DEFAULT_REALTIME_PROTECTED_NAMES: frozenset[str] = frozenset(
    {n.strip().lower() for n in (*DEFAULT_STREAMING_APPS, *DEFAULT_VOICE_APPS)}
)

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


def harden_dll_search_path() -> bool:
    """Restrict Windows DLL search path to System32 to mitigate DLL sideloading (CWE-427)."""
    if sys.platform != "win32":
        return False
    try:
        return bool(ctypes.windll.kernel32.SetDefaultDllDirectories(LOAD_LIBRARY_SEARCH_SYSTEM32))
    except Exception as exc:
        logger.debug("SetDefaultDllDirectories unavailable or failed: %s", exc)
        return False


def _resolve_powercfg_exe() -> str:
    """Resolve powercfg.exe via SystemRoot\\System32 to prevent CWD binary planting (CWE-426)."""
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    return ntpath.join(system_root, "System32", "powercfg.exe")


def validate_safe_executable_path(
    exe_path: str | None,
    *,
    expected_names: set[str] | frozenset[str] | None = None,
    require_exists: bool | None = None,
) -> str | None:
    """Validate that an executable path is a safe, local, absolute binary before execution.

    Blocks relative paths, UNC/network shares, null bytes/newlines, non-.exe scripts on
    Windows, symlink targets, and basename mismatches against tampered `state.json` records.
    """
    if not exe_path or not isinstance(exe_path, str):
        return None
    cleaned = exe_path.strip()
    if not cleaned or any(ch in cleaned for ch in ("\x00", "\r", "\n")):
        return None
    # Reject UNC / network / extended device paths
    if cleaned.startswith(("\\\\", "//")):
        return None

    is_win_path = bool(WIN_DRIVE_PATH_RE.match(cleaned))
    if sys.platform == "win32":
        if not is_win_path:
            return None
        basename = ntpath.basename(cleaned).lower()
        if not basename.endswith(".exe"):
            return None
    else:
        if is_win_path:
            basename = ntpath.basename(cleaned).lower()
            if not basename.endswith(".exe"):
                return None
        elif os.path.isabs(cleaned):
            basename = os.path.basename(cleaned).lower()
        else:
            return None

    if not basename:
        return None

    if expected_names is not None:
        allowed = {n.strip().lower() for n in expected_names if n.strip()}
        if basename not in allowed:
            return None

    check_fs = (os.name == "nt") if require_exists is None else require_exists
    if check_fs:
        if os.path.islink(cleaned) or not os.path.isfile(cleaned):
            return None

    return cleaned


class WindowsPlatform(PlatformBackend):
    """Concrete Windows 10/11 implementation using powercfg, ntdll WNF, winreg, and psutil."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError(
                "WindowsPlatform can only run on Windows. Use --dry-run or `simulate` on non-Windows OS."
            )
        harden_dll_search_path()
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
        powercfg_exe = _resolve_powercfg_exe()
        return subprocess.run(  # noqa: S603
            [powercfg_exe, *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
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
            if not GUID_RE.fullmatch(duplicate_guid):
                logger.error("[ERROR] Refusing invalid power scheme GUID: %r", duplicate_guid)
                return None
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

        if matched is None or not GUID_RE.fullmatch(matched.guid):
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
        if not GUID_RE.fullmatch(plan.guid):
            logger.error("[ERROR] Refusing to restore invalid power plan GUID: %r", plan.guid)
            return False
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
                    if value is None:
                        return False
                    winreg.SetValueEx(key, TOASTS_ENABLED_VALUE, 0, winreg.REG_DWORD, int(value))
            self._broadcast_setting_change()
            return True
        except OSError as exc:
            logger.warning("Could not write notification registry key: %s", exc)
            return False

    def _broadcast_setting_change(self, area: str = "Policy") -> None:
        try:
            HWND_BROADCAST = 0xFFFF
            WM_SETTINGCHANGE = 0x001A
            SMTO_ABORTIFHUNG = 0x0002
            result = ctypes.c_size_t(0)
            ctypes.windll.user32.SendMessageTimeoutW(
                HWND_BROADCAST,
                WM_SETTINGCHANGE,
                0,
                area,
                SMTO_ABORTIFHUNG,
                1000,
                ctypes.byref(result),
            )
        except Exception as exc:
            logger.debug("WM_SETTINGCHANGE broadcast (%s) skipped/failed: %s", area, exc)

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

        raw_cmd = list(record.cmdline) if record.cmdline else ([record.exe] if record.exe else [])
        if not raw_cmd:
            logger.warning("No executable path recorded to relaunch %s", record.name)
            return False

        expected = {record.name.strip().lower()} if record.name.strip() else None
        safe_exe = validate_safe_executable_path(raw_cmd[0], expected_names=expected)
        if safe_exe is None:
            logger.error(
                "[ERROR] Refusing to relaunch %s with untrusted executable path: %r",
                record.name,
                raw_cmd[0],
            )
            return False

        # Reject arguments containing null bytes
        if any("\x00" in arg for arg in raw_cmd[1:]):
            logger.error("[ERROR] Refusing to relaunch %s with malformed arguments.", record.name)
            return False

        cmd = [safe_exe, *raw_cmd[1:]]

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
        cwd = record.cwd if (record.cwd and not os.path.islink(record.cwd) and os.path.isdir(record.cwd)) else None

        try:
            subprocess.Popen(  # noqa: S603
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

    # ------------------------------------------------------------------
    # 1. Game & Streaming Co-Pilot Process Priority & Anti-Power Throttling
    # ------------------------------------------------------------------
    def _boost_processes_with_priority(
        self,
        processes: list[ProcessInfo],
        *,
        priority_class: int,
        priority_label: str,
        role_label: str,
    ) -> list[int]:
        boosted: list[int] = []
        seen_pids: set[int] = set()
        my_pid = os.getpid()
        kernel32 = ctypes.windll.kernel32
        access = PROCESS_SET_INFORMATION | PROCESS_QUERY_LIMITED_INFORMATION

        for proc in processes:
            if proc.pid in seen_pids or proc.pid == my_pid or proc.pid <= 4:
                continue
            if proc.normalized_name in PROTECTED_SYSTEM_PROCESSES:
                logger.debug(
                    "Skipping priority boost for protected process %s (pid=%d).",
                    proc.name,
                    proc.pid,
                )
                continue
            seen_pids.add(proc.pid)

            handle = kernel32.OpenProcess(access, False, proc.pid)
            if not handle:
                logger.debug("OpenProcess denied/failed for %s %s (pid=%d).", role_label, proc.name, proc.pid)
                continue
            try:
                prio_ok = bool(kernel32.SetPriorityClass(handle, priority_class))
                throttle = PROCESS_POWER_THROTTLING_STATE(
                    Version=PROCESS_POWER_THROTTLING_CURRENT_VERSION,
                    ControlMask=PROCESS_POWER_THROTTLING_EXECUTION_SPEED,
                    StateMask=0x0,
                )
                throttle_ok = bool(
                    kernel32.SetProcessInformation(
                        handle,
                        PROCESS_POWER_THROTTLING_CLASS,
                        ctypes.byref(throttle),
                        ctypes.sizeof(throttle),
                    )
                )
                if prio_ok or throttle_ok:
                    boosted.append(proc.pid)
                    logger.info(
                        "[ENTER] Boosted %s process %s (pid=%d, priority=%s=%s, ecoqos_disabled=%s)",
                        role_label,
                        proc.name,
                        proc.pid,
                        priority_label,
                        prio_ok,
                        throttle_ok,
                    )
            except Exception as exc:
                logger.warning(
                    "[ERROR] Failed to boost %s process %s (pid=%d): %s",
                    role_label,
                    proc.name,
                    proc.pid,
                    exc,
                )
            finally:
                kernel32.CloseHandle(handle)

        return boosted

    def boost_game_processes(self, processes: list[ProcessInfo]) -> list[int]:
        """Set watched game PIDs to HIGH_PRIORITY_CLASS and disable EcoQoS throttling."""
        return self._boost_processes_with_priority(
            processes,
            priority_class=HIGH_PRIORITY_CLASS,
            priority_label="HIGH",
            role_label="game",
        )

    def boost_streaming_processes(self, processes: list[ProcessInfo]) -> list[int]:
        """Set live streaming co-pilot PIDs to ABOVE_NORMAL_PRIORITY_CLASS and disable EcoQoS."""
        return self._boost_processes_with_priority(
            processes,
            priority_class=ABOVE_NORMAL_PRIORITY_CLASS,
            priority_label="ABOVE_NORMAL",
            role_label="streaming",
        )

    def restore_game_processes(self, pids: list[int]) -> list[int]:
        """Restore NORMAL_PRIORITY_CLASS and clear EcoQoS mask on still-running boosted PIDs."""
        restored: list[int] = []
        if not pids:
            return restored

        kernel32 = ctypes.windll.kernel32
        access = PROCESS_SET_INFORMATION | PROCESS_QUERY_LIMITED_INFORMATION

        for pid in dict.fromkeys(pids):
            if pid <= 4:
                continue
            handle = kernel32.OpenProcess(access, False, pid)
            if not handle:
                # Expected when game has already exited
                continue
            try:
                prio_ok = bool(kernel32.SetPriorityClass(handle, NORMAL_PRIORITY_CLASS))
                throttle = PROCESS_POWER_THROTTLING_STATE(
                    Version=PROCESS_POWER_THROTTLING_CURRENT_VERSION,
                    ControlMask=0x0,
                    StateMask=0x0,
                )
                throttle_ok = bool(
                    kernel32.SetProcessInformation(
                        handle,
                        PROCESS_POWER_THROTTLING_CLASS,
                        ctypes.byref(throttle),
                        ctypes.sizeof(throttle),
                    )
                )
                if prio_ok or throttle_ok:
                    restored.append(pid)
                    logger.info(
                        "[REVERT] Restored game process priority/throttling (pid=%d, normal=%s, throttle_cleared=%s)",
                        pid,
                        prio_ok,
                        throttle_ok,
                    )
            except Exception as exc:
                logger.warning("[ERROR] Failed to restore priority for pid=%d: %s", pid, exc)
            finally:
                kernel32.CloseHandle(handle)

        return restored

    # ------------------------------------------------------------------
    # 2. Pause/Resume GPU & Disk-Heavy Utilities (Wallpaper Engine, OneDrive)
    # ------------------------------------------------------------------
    def pause_background_utilities(
        self, processes: list[ProcessInfo]
    ) -> list[PausedUtilityRecord]:
        paused: list[PausedUtilityRecord] = []
        handled_utilities: set[str] = set()

        for proc in processes:
            spec = PAUSABLE_UTILITIES.get(proc.normalized_name)
            if spec is None:
                continue
            utility_id, pause_args, _resume_args = spec
            if utility_id in handled_utilities:
                continue
            allowed_exes = UTILITY_ALLOWED_EXES.get(utility_id)
            safe_exe = validate_safe_executable_path(proc.exe, expected_names=allowed_exes)
            if safe_exe is None:
                logger.warning(
                    "[ERROR] Refusing to pause %s with untrusted executable path: %r",
                    utility_id,
                    proc.exe,
                )
                continue

            cmd = [safe_exe, *pause_args]
            try:
                res = subprocess.run(  # noqa: S603
                    cmd,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10,
                    creationflags=_subprocess_creation_flags(),
                )
                if res.returncode == 0:
                    record = PausedUtilityRecord(
                        utility=utility_id,
                        process_name=proc.name,
                        exe=safe_exe,
                    )
                    paused.append(record)
                    handled_utilities.add(utility_id)
                    logger.info("[ENTER] Paused background utility %s (%s)", utility_id, safe_exe)
                else:
                    logger.warning(
                        "Utility pause command %s exited with code %d: %s",
                        cmd,
                        res.returncode,
                        res.stderr.strip() or res.stdout.strip(),
                    )
            except (OSError, subprocess.SubprocessError) as exc:
                logger.warning("[ERROR] Failed to pause %s (%s): %s", utility_id, cmd, exc)

        return paused

    def resume_background_utilities(self, records: list[PausedUtilityRecord]) -> list[str]:
        resumed: list[str] = []
        for record in records:
            resume_args = UTILITY_RESUME_ARGS.get(record.utility)
            allowed_exes = UTILITY_ALLOWED_EXES.get(record.utility)
            if not resume_args or not allowed_exes:
                continue
            safe_exe = validate_safe_executable_path(record.exe, expected_names=allowed_exes)
            if safe_exe is None:
                logger.error(
                    "[ERROR] Refusing to resume %s with untrusted executable path: %r",
                    record.utility,
                    record.exe,
                )
                continue
            cmd = [safe_exe, *resume_args]
            try:
                res = subprocess.run(  # noqa: S603
                    cmd,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10,
                    creationflags=_subprocess_creation_flags(),
                )
                if res.returncode == 0:
                    resumed.append(record.utility)
                    logger.info("[REVERT] Resumed background utility %s (%s)", record.utility, safe_exe)
                else:
                    logger.warning(
                        "Utility resume command %s exited with code %d: %s",
                        cmd,
                        res.returncode,
                        res.stderr.strip() or res.stdout.strip(),
                    )
            except (OSError, subprocess.SubprocessError) as exc:
                logger.warning("[ERROR] Failed to resume %s (%s): %s", record.utility, cmd, exc)
        return resumed

    # ------------------------------------------------------------------
    # 3. Disable Silent Background Game DVR & Force Windows Game Mode (HKCU)
    # ------------------------------------------------------------------
    def _read_hkcu_dword(self, subkey: str, value_name: str) -> tuple[bool, int | None]:
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as key:
                val, _ = winreg.QueryValueEx(key, value_name)
                return True, int(val)
        except FileNotFoundError:
            return False, None
        except OSError as exc:
            logger.warning("Could not read HKCU\\%s\\%s: %s", subkey, value_name, exc)
            return False, None

    def _write_hkcu_dword(
        self,
        subkey: str,
        value_name: str,
        value: int | None,
        *,
        delete: bool = False,
    ) -> bool:
        import winreg

        try:
            with winreg.CreateKeyEx(
                winreg.HKEY_CURRENT_USER,
                subkey,
                0,
                winreg.KEY_SET_VALUE,
            ) as key:
                if delete:
                    try:
                        winreg.DeleteValue(key, value_name)
                    except FileNotFoundError:
                        pass
                else:
                    if value is None:
                        return False
                    winreg.SetValueEx(key, value_name, 0, winreg.REG_DWORD, int(value))
            return True
        except OSError as exc:
            logger.warning("Could not write HKCU\\%s\\%s: %s", subkey, value_name, exc)
            return False

    def configure_game_dvr(self) -> list[RegistryValueSnapshot]:
        snapshots: list[RegistryValueSnapshot] = []
        for subkey, value_name, target_value in GAME_DVR_TARGETS:
            existed, prev_val = self._read_hkcu_dword(subkey, value_name)
            snapshots.append(
                RegistryValueSnapshot(
                    subkey=subkey,
                    value_name=value_name,
                    existed=existed,
                    previous_value=prev_val,
                )
            )
            ok = self._write_hkcu_dword(subkey, value_name, target_value, delete=False)
            logger.info(
                "[ENTER] Set HKCU\\%s\\%s=%d (was %s): %s",
                subkey,
                value_name,
                target_value,
                prev_val if existed else "<absent>",
                "OK" if ok else "failed",
            )
        self._broadcast_setting_change("ImmersiveColorSet")
        return snapshots

    def restore_game_dvr(self, snapshots: list[RegistryValueSnapshot]) -> bool:
        all_ok = True
        for snap in snapshots:
            if snap.existed and snap.previous_value is not None:
                ok = self._write_hkcu_dword(
                    snap.subkey,
                    snap.value_name,
                    snap.previous_value,
                    delete=False,
                )
                logger.info(
                    "[REVERT] Restored HKCU\\%s\\%s=%d: %s",
                    snap.subkey,
                    snap.value_name,
                    snap.previous_value,
                    "OK" if ok else "failed",
                )
            else:
                ok = self._write_hkcu_dword(
                    snap.subkey,
                    snap.value_name,
                    None,
                    delete=True,
                )
                logger.info(
                    "[REVERT] Deleted previously absent HKCU\\%s\\%s: %s",
                    snap.subkey,
                    snap.value_name,
                    "OK" if ok else "failed",
                )
            all_ok = all_ok and ok
        if snapshots:
            self._broadcast_setting_change("ImmersiveColorSet")
        return all_ok

    # ------------------------------------------------------------------
    # 4. One-Shot Working Set RAM Trim (psapi.EmptyWorkingSet)
    # ------------------------------------------------------------------
    def trim_background_ram(
        self,
        processes: list[ProcessInfo],
        *,
        skip_pids: set[int],
        skip_names: set[str],
    ) -> int:
        kernel32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        access = PROCESS_SET_QUOTA | PROCESS_QUERY_LIMITED_INFORMATION
        protected_names = (
            PROTECTED_SYSTEM_PROCESSES
            | DEFAULT_REALTIME_PROTECTED_NAMES
            | {n.strip().lower() for n in skip_names if n.strip()}
        )
        my_pid = os.getpid()

        trimmed = 0
        seen_pids: set[int] = set()
        for proc in processes:
            if (
                proc.pid in seen_pids
                or proc.pid == my_pid
                or proc.pid <= 4
                or proc.pid in skip_pids
                or proc.normalized_name in protected_names
            ):
                continue
            seen_pids.add(proc.pid)

            handle = kernel32.OpenProcess(access, False, proc.pid)
            if not handle:
                # Silently ignore AccessDenied for elevated/system processes
                continue
            try:
                if psapi.EmptyWorkingSet(handle):
                    trimmed += 1
            except Exception as exc:
                logger.debug("EmptyWorkingSet failed for %s (pid=%d): %s", proc.name, proc.pid, exc)
            finally:
                kernel32.CloseHandle(handle)

        logger.info("[ENTER] Trimmed working set RAM on %d background process(es).", trimmed)
        return trimmed

