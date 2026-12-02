"""Read-only Windows hardware & gaming configuration pre-flight auditor.

Checks real FPS/latency factors (monitor refresh rate, RAM speed/XMP, GPU & ReBAR,
Windows HAGS/Game Mode/Game DVR, laptop thermal profile, and HKCU startup items)
without making any hidden or permanent system modifications.
"""

from __future__ import annotations

import ctypes
import json
import logging
import ntpath
import os
import subprocess
import sys
from dataclasses import asdict, dataclass
from typing import Any

from game_mode.config import AppConfig
from game_mode.platform.windows import _subprocess_creation_flags

logger = logging.getLogger(__name__)

# Strict allowlist of official Windows Settings URIs that the UI may open
ALLOWED_SETTINGS_URIS: frozenset[str] = frozenset(
    {
        "ms-settings:display",
        "ms-settings:display-advancedgraphics",
        "ms-settings:gaming-gamemode",
        "ms-settings:gaming-gamedvr",
        "ms-settings:appsfeatures-app",
        "ms-settings:startupapps",
        "ms-settings:powersleep",
        "ms-settings:notifications",
    }
)


@dataclass(frozen=True)
class AuditFinding:
    """Single read-only pre-flight diagnostic result."""

    category: str
    title: str
    status: str  # "ok", "warn", "info"
    summary: str
    recommendation: str = ""
    settings_uri: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def is_safe_settings_uri(uri: str | None) -> bool:
    """Verify a Windows Settings URI is in the explicit allowlist."""
    return bool(uri and uri in ALLOWED_SETTINGS_URIS)


def _resolve_powershell_exe() -> str:
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    return ntpath.join(system_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")


def _run_powershell_json(command: str, *, timeout: float = 8.0) -> Any:
    """Execute a read-only PowerShell CIM query with CREATE_NO_WINDOW and parse JSON."""
    if sys.platform != "win32":
        return None
    ps_exe = _resolve_powershell_exe()
    try:
        res = subprocess.run(  # noqa: S603
            [ps_exe, "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            creationflags=_subprocess_creation_flags(),
        )
        if res.returncode != 0 or not res.stdout.strip():
            return None
        return json.loads(res.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        logger.debug("Read-only PowerShell audit query failed: %s", exc)
        return None


# ------------------------------------------------------------------
# Pure Analysis Functions (100% unit-testable on Linux & Windows)
# ------------------------------------------------------------------
def analyze_display_refresh(
    current_width: int,
    current_height: int,
    current_hz: int,
    max_supported_hz: int,
) -> AuditFinding:
    """Evaluate whether the primary monitor is running at its maximum refresh rate."""
    if current_hz <= 0 or max_supported_hz <= 0:
        return AuditFinding(
            category="Display",
            title="Monitor Refresh Rate",
            status="info",
            summary="Could not read display refresh rate.",
            recommendation="Verify your monitor is set to its maximum Hz in Windows Display Settings.",
            settings_uri="ms-settings:display",
        )

    if current_hz < max_supported_hz:
        return AuditFinding(
            category="Display",
            title="Monitor Refresh Rate",
            status="warn",
            summary=(
                f"{current_width}x{current_height} is running at {current_hz} Hz, "
                f"but your monitor supports {max_supported_hz} Hz."
            ),
            recommendation=f"Switch to {max_supported_hz} Hz in Windows Advanced Display settings.",
            settings_uri="ms-settings:display",
        )

    return AuditFinding(
        category="Display",
        title="Monitor Refresh Rate",
        status="ok",
        summary=f"{current_width}x{current_height} @ {current_hz} Hz (maximum supported).",
        settings_uri="ms-settings:display",
    )


def analyze_memory_modules(modules: list[dict[str, Any]], total_ram_gb: float) -> AuditFinding:
    """Evaluate total RAM capacity and whether DDR4/DDR5 appears stuck at base JEDEC speed."""
    speeds = [
        int(m.get("ConfiguredClockSpeed") or m.get("Speed") or 0)
        for m in modules
        if (m.get("ConfiguredClockSpeed") or m.get("Speed"))
    ]
    mem_types = {int(m.get("SMBIOSMemoryType") or 0) for m in modules}
    dimm_count = len(modules)
    min_speed = min(speeds) if speeds else 0

    # SMBIOSMemoryType: 26 = DDR4, 34 = DDR5
    is_ddr5 = 34 in mem_types or min_speed >= 4800
    is_ddr4 = 26 in mem_types or (2133 <= min_speed < 4800)

    if total_ram_gb > 0 and total_ram_gb < 15.0:
        speed_note = f" @ {min_speed} MT/s" if min_speed else ""
        return AuditFinding(
            category="Memory",
            title="System RAM & XMP/EXPO",
            status="warn",
            summary=f"{total_ram_gb:.1f} GB RAM detected{speed_note} (under 16 GB).",
            recommendation="Keep heavy background app closing and RAM trimming enabled to prevent OOM stutters.",
        )

    if min_speed:
        if is_ddr5 and min_speed <= 4800:
            return AuditFinding(
                category="Memory",
                title="System RAM & XMP/EXPO",
                status="warn",
                summary=f"{total_ram_gb:.0f} GB DDR5 running at {min_speed} MT/s ({dimm_count} stick(s)).",
                recommendation="4800 MT/s is base DDR5 JEDEC speed — verify XMP/EXPO is enabled in BIOS if your kit is rated higher.",
            )
        if is_ddr4 and not is_ddr5 and min_speed <= 2400:
            return AuditFinding(
                category="Memory",
                title="System RAM & XMP/EXPO",
                status="warn",
                summary=f"{total_ram_gb:.0f} GB DDR4 running at {min_speed} MT/s ({dimm_count} stick(s)).",
                recommendation="2133–2400 MT/s is base DDR4 JEDEC speed — check XMP/DOCP in BIOS for a free FPS boost.",
            )
        if dimm_count == 1:
            return AuditFinding(
                category="Memory",
                title="System RAM & XMP/EXPO",
                status="warn",
                summary=f"{total_ram_gb:.0f} GB @ {min_speed} MT/s (single-channel: 1 stick).",
                recommendation="Single-channel RAM limits CPU-bound FPS in esports titles.",
            )
        return AuditFinding(
            category="Memory",
            title="System RAM & XMP/EXPO",
            status="ok",
            summary=f"{total_ram_gb:.0f} GB @ {min_speed} MT/s ({dimm_count} stick(s)).",
        )

    return AuditFinding(
        category="Memory",
        title="System RAM & XMP/EXPO",
        status="info",
        summary=f"{total_ram_gb:.1f} GB total RAM (memory clock speed unavailable).",
        recommendation="Confirm XMP/EXPO speed in Task Manager → Performance → Memory.",
    )


def analyze_gpu_info(gpus: list[dict[str, Any]]) -> AuditFinding:
    """Identify primary GPU(s) and surface vendor-specific recommendations (e.g. Intel Arc ReBAR)."""
    names = [str(g.get("Name") or "").strip() for g in gpus if g.get("Name")]
    if not names:
        return AuditFinding(
            category="GPU",
            title="Graphics Adapter",
            status="info",
            summary="No GPU adapter details reported.",
        )

    joined_lower = " ".join(names).lower()
    primary = gpus[0]
    for g in gpus:
        n = str(g.get("Name") or "").lower()
        if any(k in n for k in ("arc", "rtx", "gtx", "radeon rx")):
            primary = g
            break

    gpu_name = str(primary.get("Name") or names[0])
    driver_ver = str(primary.get("DriverVersion") or "unknown")

    if "arc" in joined_lower:
        return AuditFinding(
            category="GPU",
            title="Graphics Adapter (Intel Arc)",
            status="info",
            summary=f"{gpu_name} (driver {driver_ver}).",
            recommendation=(
                "Confirm Resizable BAR is Enabled in Intel Graphics Software, keep Arc drivers current, "
                "and use QuickSync (QSV) in OBS / TikTok LIVE Studio."
            ),
            settings_uri="ms-settings:display-advancedgraphics",
        )

    return AuditFinding(
        category="GPU",
        title="Graphics Adapter",
        status="ok",
        summary=f"{gpu_name} (driver {driver_ver}).",
        recommendation="Ensure NVIDIA Reflex / AMD Anti-Lag is enabled in-game.",
        settings_uri="ms-settings:display-advancedgraphics",
    )


def analyze_windows_gaming_state(
    *,
    hags_mode: int | None,
    game_mode_enabled: int | None,
    game_dvr_enabled: int | None,
    transparency_enabled: int | None,
    config: AppConfig,
) -> list[AuditFinding]:
    """Analyze Windows HAGS, Game Mode, Game DVR, and DWM transparency settings."""
    findings: list[AuditFinding] = []

    if hags_mode == 2:
        findings.append(
            AuditFinding(
                category="Windows",
                title="Hardware-Accelerated GPU Scheduling (HAGS)",
                status="ok",
                summary="Enabled (HwSchMode=2).",
                settings_uri="ms-settings:display-advancedgraphics",
            )
        )
    elif hags_mode == 1:
        findings.append(
            AuditFinding(
                category="Windows",
                title="Hardware-Accelerated GPU Scheduling (HAGS)",
                status="info",
                summary="Disabled (HwSchMode=1).",
                recommendation="Optional: enabling HAGS can lower latency on modern GPUs (requires reboot).",
                settings_uri="ms-settings:display-advancedgraphics",
            )
        )
    else:
        findings.append(
            AuditFinding(
                category="Windows",
                title="Hardware-Accelerated GPU Scheduling (HAGS)",
                status="info",
                summary="Default / not explicitly set.",
                settings_uri="ms-settings:display-advancedgraphics",
            )
        )

    if game_dvr_enabled == 1 and not config.disable_background_recording:
        findings.append(
            AuditFinding(
                category="Windows",
                title="Background Game DVR & Transparency",
                status="warn",
                summary="Windows background Game DVR is ON and AutoGameMode suppression is disabled.",
                recommendation="Enable 'Disable Game DVR & DWM Transparency' in Tweaks so it auto-disables while gaming.",
                settings_uri="ms-settings:gaming-gamedvr",
            )
        )
    else:
        dvr_label = "auto-disabled during games" if config.disable_background_recording else "already off"
        gm_label = "ON" if game_mode_enabled in (None, 1) else "OFF (auto-enabled during games)"
        trans_label = "ON" if transparency_enabled in (None, 1) else "OFF"
        findings.append(
            AuditFinding(
                category="Windows",
                title="Game Mode, Game DVR & Transparency",
                status="ok",
                summary=f"Game Mode: {gm_label} | Game DVR: {dvr_label} | Desktop Transparency: {trans_label}.",
                settings_uri="ms-settings:gaming-gamemode",
            )
        )

    return findings


def analyze_battery_thermal(has_battery: bool, config: AppConfig) -> AuditFinding:
    """Detect laptop chassis and surface thermal guidance for High Performance power plan."""
    if has_battery:
        if config.power.enabled and config.power.target_plan.lower() in {
            "high_performance",
            "high performance",
            "ultimate_performance",
            "ultimate performance",
        }:
            return AuditFinding(
                category="Thermals",
                title="Laptop Power & Thermal Guidance",
                status="warn",
                summary="Battery detected (laptop) with High/Ultimate Performance switching enabled.",
                recommendation=(
                    "If your laptop runs above 90°C or thermal-throttles in games, apply the "
                    "'Laptop Cool' preset (disables High Performance while keeping RAM/app/DVR tweaks)."
                ),
                settings_uri="ms-settings:powersleep",
            )
        return AuditFinding(
            category="Thermals",
            title="Laptop Power & Thermal Guidance",
            status="ok",
            summary="Battery detected; power plan switching is tuned conservatively.",
            settings_uri="ms-settings:powersleep",
        )

    return AuditFinding(
        category="Thermals",
        title="Desktop Power Profile",
        status="ok",
        summary="Desktop chassis detected (no battery) — High/Ultimate Performance is ideal.",
        settings_uri="ms-settings:powersleep",
    )


# ------------------------------------------------------------------
# Live Windows Collectors
# ------------------------------------------------------------------
def _collect_display_refresh_windows() -> tuple[int, int, int, int]:
    """Query current & maximum supported Hz on the primary Windows monitor via EnumDisplaySettingsW."""
    if sys.platform != "win32":
        return (0, 0, 0, 0)

    class DEVMODEW(ctypes.Structure):
        _fields_ = [
            ("dmDeviceName", ctypes.c_wchar * 32),
            ("dmSpecVersion", ctypes.c_uint16),
            ("dmDriverVersion", ctypes.c_uint16),
            ("dmSize", ctypes.c_uint16),
            ("dmDriverExtra", ctypes.c_uint16),
            ("dmFields", ctypes.c_uint32),
            ("dmPositionX", ctypes.c_int32),
            ("dmPositionY", ctypes.c_int32),
            ("dmDisplayOrientation", ctypes.c_uint32),
            ("dmDisplayFixedOutput", ctypes.c_uint32),
            ("dmColor", ctypes.c_int16),
            ("dmDuplex", ctypes.c_int16),
            ("dmYResolution", ctypes.c_int16),
            ("dmTTOption", ctypes.c_int16),
            ("dmCollate", ctypes.c_int16),
            ("dmFormName", ctypes.c_wchar * 32),
            ("dmLogPixels", ctypes.c_uint16),
            ("dmBitsPerPel", ctypes.c_uint32),
            ("dmPelsWidth", ctypes.c_uint32),
            ("dmPelsHeight", ctypes.c_uint32),
            ("dmDisplayFlags", ctypes.c_uint32),
            ("dmDisplayFrequency", ctypes.c_uint32),
            ("dmICMMethod", ctypes.c_uint32),
            ("dmICMIntent", ctypes.c_uint32),
            ("dmMediaType", ctypes.c_uint32),
            ("dmDitherType", ctypes.c_uint32),
            ("dmReserved1", ctypes.c_uint32),
            ("dmReserved2", ctypes.c_uint32),
            ("dmPanningWidth", ctypes.c_uint32),
            ("dmPanningHeight", ctypes.c_uint32),
        ]

    try:
        user32 = ctypes.windll.user32
        ENUM_CURRENT_SETTINGS = 0xFFFFFFFF
        current = DEVMODEW()
        current.dmSize = ctypes.sizeof(DEVMODEW)
        if not user32.EnumDisplaySettingsW(None, ENUM_CURRENT_SETTINGS, ctypes.byref(current)):
            return (0, 0, 0, 0)

        w, h, cur_hz = int(current.dmPelsWidth), int(current.dmPelsHeight), int(current.dmDisplayFrequency)
        max_hz = cur_hz
        mode = DEVMODEW()
        mode.dmSize = ctypes.sizeof(DEVMODEW)
        idx = 0
        while idx < 512 and user32.EnumDisplaySettingsW(None, idx, ctypes.byref(mode)):
            if int(mode.dmPelsWidth) == w and int(mode.dmPelsHeight) == h:
                freq = int(mode.dmDisplayFrequency)
                if freq > max_hz:
                    max_hz = freq
            idx += 1
        return (w, h, cur_hz, max_hz)
    except Exception as exc:
        logger.debug("Display refresh enumeration failed: %s", exc)
        return (0, 0, 0, 0)


def _read_reg_dword(root_name: str, subkey: str, value_name: str) -> int | None:
    if sys.platform != "win32":
        return None
    import winreg

    root = winreg.HKEY_LOCAL_MACHINE if root_name == "HKLM" else winreg.HKEY_CURRENT_USER
    try:
        with winreg.OpenKey(root, subkey, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, value_name)
            return int(val)
    except OSError:
        return None


def list_user_startup_items() -> list[tuple[str, str]]:
    """Return `(name, command)` pairs from the current user's Windows Run registry key."""
    if sys.platform != "win32":
        return []
    import winreg

    items: list[tuple[str, str]] = []
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0,
            winreg.KEY_READ,
        ) as key:
            idx = 0
            while True:
                try:
                    name, val, _ = winreg.EnumValue(key, idx)
                    items.append((str(name), str(val)))
                    idx += 1
                except OSError:
                    break
    except OSError as exc:
        logger.debug("Could not enumerate HKCU Run startup items: %s", exc)
    return sorted(items, key=lambda pair: pair[0].lower())


def run_preflight_audit(config: AppConfig) -> list[AuditFinding]:
    """Run all read-only hardware and Windows gaming pre-flight checks."""
    findings: list[AuditFinding] = []

    # 1. Display Hz
    w, h, cur_hz, max_hz = _collect_display_refresh_windows()
    findings.append(analyze_display_refresh(w, h, cur_hz, max_hz))

    # 2. System RAM & XMP/EXPO
    total_gb = 0.0
    has_battery = False
    try:
        import psutil

        total_gb = psutil.virtual_memory().total / (1024**3)
        has_battery = psutil.sensors_battery() is not None
    except Exception as exc:
        logger.debug("psutil memory/battery probe unavailable: %s", exc)

    mem_raw = _run_powershell_json(
        "Get-CimInstance Win32_PhysicalMemory | "
        "Select-Object Capacity,ConfiguredClockSpeed,Speed,SMBIOSMemoryType | ConvertTo-Json -Compress"
    )
    mem_modules: list[dict[str, Any]] = []
    if isinstance(mem_raw, dict):
        mem_modules = [mem_raw]
    elif isinstance(mem_raw, list):
        mem_modules = [m for m in mem_raw if isinstance(m, dict)]
    findings.append(analyze_memory_modules(mem_modules, total_gb))

    # 3. GPU
    gpu_raw = _run_powershell_json(
        "Get-CimInstance Win32_VideoController | "
        "Select-Object Name,DriverVersion,AdapterRAM | ConvertTo-Json -Compress"
    )
    gpus: list[dict[str, Any]] = []
    if isinstance(gpu_raw, dict):
        gpus = [gpu_raw]
    elif isinstance(gpu_raw, list):
        gpus = [g for g in gpu_raw if isinstance(g, dict)]
    findings.append(analyze_gpu_info(gpus))

    # 4. Windows HAGS / Game Mode / Game DVR / Transparency
    findings.extend(
        analyze_windows_gaming_state(
            hags_mode=_read_reg_dword(
                "HKLM", r"SYSTEM\CurrentControlSet\Control\GraphicsDrivers", "HwSchMode"
            ),
            game_mode_enabled=_read_reg_dword(
                "HKCU", r"Software\Microsoft\GameBar", "AutoGameModeEnabled"
            ),
            game_dvr_enabled=_read_reg_dword(
                "HKCU", r"Software\Microsoft\Windows\CurrentVersion\GameDVR", "AppCaptureEnabled"
            ),
            transparency_enabled=_read_reg_dword(
                "HKCU",
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
                "EnableTransparency",
            ),
            config=config,
        )
    )

    # 5. Battery / Laptop Thermal Guidance
    findings.append(analyze_battery_thermal(has_battery, config))

    # 6. User Startup Items Audit
    startup_items = list_user_startup_items()
    if len(startup_items) >= 8:
        findings.append(
            AuditFinding(
                category="Startup",
                title="User Logon Startup Apps",
                status="warn",
                summary=f"{len(startup_items)} apps registered in HKCU\\...\\Run.",
                recommendation="Disable unused startup apps in Windows Startup Apps to cut boot & idle background load.",
                settings_uri="ms-settings:startupapps",
            )
        )
    else:
        findings.append(
            AuditFinding(
                category="Startup",
                title="User Logon Startup Apps",
                status="ok" if startup_items else "info",
                summary=(
                    f"{len(startup_items)} app(s) registered in HKCU\\...\\Run."
                    if sys.platform == "win32"
                    else "Windows startup audit runs on Windows 10/11."
                ),
                settings_uri="ms-settings:startupapps",
            )
        )

    return findings
