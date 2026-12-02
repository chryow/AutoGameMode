# Auto Game-Mode Profile Switcher (Windows 10/11)

Automatically optimizes Windows when a configured game (like **Valorant**, **Counter-Strike 2**, **League of Legends**, **Apex Legends**, etc.) launches—and cleanly restores everything when the game exits.

## What It Does

1. **Watches for Game Processes**
   - Polls running processes for your configured games (e.g., `VALORANT-Win64-Shipping.exe`, `cs2.exe`).
   - Supports **multi-game sessions** (stays active if you switch directly from one watched game to another) and **per-game overrides** (e.g., keep `Discord.exe` open for Valorant, or use `ultimate_performance` for a specific game).
   - Built-in **exit grace period** (default `10s`) prevents thrashing if a game briefly restarts or hands off from a launcher.

2. **Switches Windows Power Plan**
   - Captures your exact current power plan via `powercfg /getactivescheme`.
   - Switches to **High Performance** (or **Ultimate Performance**, custom plan name, or raw GUID).
   - If High/Ultimate Performance is hidden on a Windows 11 Modern Standby laptop, automatically attempts `powercfg /duplicatescheme <GUID>`.
   - Restores your exact previous power plan on exit.

3. **Enables Focus Assist / Do Not Disturb (DND)**
   - Uses a dual-layer approach (configurable via `focus_assist.method`: `"both"`, `"wnf"`, or `"registry"`):
     - **WNF (`ntdll.dll`)**: Triggers `WNF_SHEL_QUIET_MOMENT_SHELL_MODE_CHANGED` (`0x0D83063EA3BF5075`), resetting briefly then activating fullscreen/game Focus Assist.
     - **Registry fallback**: Temporarily sets `HKCU\Software\Microsoft\Windows\CurrentVersion\Notifications\Settings\NOC_GLOBAL_SETTING_TOASTS_ENABLED = 0` and broadcasts `WM_SETTINGCHANGE`.
   - Captures and restores your exact previous WNF and registry state when the game closes.

4. **Closes Heavy Background Apps (and Relaunches Them)**
   - Sends a graceful `WM_CLOSE` to application windows first, waiting for `graceful_timeout_seconds` before optionally escalating to `terminate`/`kill`.
   - Smartly selects the **root/main process** for multi-process Chromium/Electron apps (Chrome, Edge, Slack, Spotify) rather than `--type=renderer` helper subprocesses so relaunching works cleanly.
   - Optional **memory-threshold auto-close** (`auto_close_heavy.enabled`) sums RSS across all processes of an app and protects critical Windows system services + anti-cheat processes (`vgc.exe`, `vgtray.exe`, `EasyAntiCheat.exe`, etc.).

5. **User-Mode Windows Performance Optimizations (Zero Admin Rights, Anti-Cheat & Live-Stream Safe)**
   - **Game & Streaming Co-Pilot Priority + Anti-Power Throttling (`boost_game_priority`, `streaming_apps`, `voice_apps`)**:
     - Sets active watched game PIDs (and newly spawned game PIDs mid-session) to `HIGH_PRIORITY_CLASS` (`0x00000080`, never `REALTIME`) with Windows EcoQoS efficiency throttling disabled (`ProcessPowerThrottling`), strictly skipping `PROTECTED_SYSTEM_PROCESSES` (`vgc.exe`, `EasyAntiCheat.exe`, etc.).
     - Sets running live-streaming co-pilots (`obs64.exe`, `obs32.exe`, `TikTok LIVE Studio.exe`, `MediaSDK_Server.exe`) to `ABOVE_NORMAL_PRIORITY_CLASS` (`0x00008000`) with EcoQoS disabled—above background OS noise (`NORMAL`) while strictly below the game (`HIGH`).
     - Automatically protects `streaming_apps` and `voice_apps` (`Discord.exe`, `DiscordPTB.exe`, `DiscordCanary.exe`) from `close_apps`, `auto_close_heavy`, and `EmptyWorkingSet` so live audio/video buffers are never closed or paged out mid-stream. Restores `NORMAL_PRIORITY_CLASS` and default throttling on revert.
   - **Graceful Pause Without Killing (`pause_background_utilities`)**: Detects **Wallpaper Engine** (`wallpaper32.exe` / `wallpaper64.exe` → `-control pause` / `-control play`) and **OneDrive** (`OneDrive.exe` → `/pause` / `/resume`), pausing GPU/disk activity silently with `CREATE_NO_WINDOW` and resuming cleanly on revert or crash recovery.
   - **Disable Silent Game DVR, DWM Transparency & Game Bar Overlay (`disable_background_recording`)**: Snapshots and sets `HKCU\Software\Microsoft\GameBar\AutoGameModeEnabled=1`, `UseNexusForGameBarEnabled=0`, `HKCU\Software\Microsoft\Windows\CurrentVersion\GameDVR\AppCaptureEnabled=0`, `HKCU\System\GameConfigStore\HistoricalCaptureEnabled=0`, and `HKCU\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize\EnableTransparency=0` (eliminating DWM blur overhead in Windowed Fullscreen), restoring exact original values (or deleting newly created values) on revert and crash recovery.
   - **One-Shot Working Set RAM Trim (`trim_background_ram`)**: Calls `psapi.EmptyWorkingSet` once per activation on non-protected, non-game, non-streaming/voice user processes to reclaim idle physical RAM without closing apps.

6. **Windows Hardening & Zero-Install `.exe` Support**
   - **No Console Flashes**: Every Windows subprocess call (`powercfg`, utility pause/resume, app relaunch) uses `CREATE_NO_WINDOW` (`0x08000000`) so fullscreen games never alt-tab or flicker.
   - **Single-Instance Guard**: Uses Windows named mutex `Local\AutoGameMode_SingleInstance` so launching a second instance exits cleanly without fighting over power plans or `state.json`.
   - **Live Config Reload**: Watches `config.json`'s modification time inside the poll loop—edits take effect immediately, and malformed JSON logs an `[ERROR]` while safely retaining the last valid config.
   - **Protected Tray & Peripheral Safelist**: `SmartDownloads.exe`, `AudioProfileSwitcher.exe`, anti-cheat services (`vgc.exe`, `EasyAntiCheat.exe`), and common audio/peripheral utilities (`VoiceMeeter`, `LGHUB`, `iCUE`, `RazerSynapse`, `StreamDeck`, `RTSS`, etc.) are protected from `auto_close_heavy`.
   - **Blind-Debugging Logs**: Writes rotating transition logs (`[INFO]`, `[ENTER]`, `[EXIT]`, `[REVERT]`, `[ERROR]`) to `gamemode.log` (512 KB max, 1 backup) and captures uncaught main/background thread exceptions to `crash.log`.
   - **Portable Frozen `.exe`**: Double-clicking `AutoGameMode-win-x64.exe` automatically creates `config.json` next to the `.exe` (falling back to `%LOCALAPPDATA%\AutoGameMode` if read-only) and starts silently in the system tray.

7. **Crash & Reboot Safe**
   - Persists the complete pre-game snapshot (power plan, Focus Assist, Game DVR registry values, paused utilities, boosted PIDs, and closed apps) atomically to `state.json`. If your PC crashes or the watcher restarts after a game exits, it automatically reverts any stale Game Mode settings on startup.

8. **On-Demand Control Center UI & Read-Only Pre-Flight PC Audit (Zero Background Overhead)**
   - **Zero UI Overhead While Gaming**: The background tray watcher stays 100% headless (`~0%` CPU, no Electron/WebView). Clicking **Open Control Center...** in the tray menu (or running `game-mode ui`) launches a lightweight standard-library `tkinter`/`ttk` window in a short-lived child process that frees 100% of its memory as soon as you close it.
   - **Curated One-Click Presets**: Switch cleanly between **Desktop Max**, **Streaming Safe (OBS / TikTok LIVE Studio + Discord)**, and **Laptop Cool (No High Perf Heat)**—edits save immediately to `config.json` and hot-reload into the watcher.
   - **Games & Live Process Picker**: Toggle watched games on/off (`Valorant`, `Apex Legends`, `KovaaK's`, `CS2`, `LoL`, `Overwatch 2`, `Fortnite`), add custom games or close-and-relaunch apps directly from a **Pick Running...** live process picker (no Task Manager hunting), and manage protected `streaming_apps` and `voice_apps`.
   - **Transparent Tweaks**: Every switch shows both what it does and the exact Windows API or `HKCU` registry key underneath—plus a **Start with Windows** toggle (`HKCU\...\Run`).
   - **Read-Only Pre-Flight PC Audit (`game-mode audit`)**: Checks the real factors that affect FPS and frame-time stability—Monitor Refresh Rate (`EnumDisplaySettingsW`), RAM speed & XMP/EXPO (`Win32_PhysicalMemory`), GPU & Intel Arc ReBAR reminder (`Win32_VideoController`), Windows HAGS / Game Mode / Game DVR / Transparency, laptop battery/thermal guidance, and HKCU startup items—with one-click allowlisted `ms-settings:` shortcuts and zero hidden tweaks.

---

## Quick Start (Windows)

### Option A: Zero-Install `.exe` (GitHub Releases / Actions)
Download `AutoGameMode-win-x64.exe` (and verify against `SHA256SUMS.txt`) from Releases or the **Build Windows Executable** workflow artifact, place it in any writable folder, and double-click it. It creates `config.json` alongside the `.exe`, logs transitions to `gamemode.log`, and runs quietly in your system tray. Right-click (or double-click) the tray icon to open the **Control Center**, toggle **Watched Games**, or enable **Start with Windows**.

### Option B: Python Source Install

```powershell
# 1. Install the package (include [tray] for the Windows system tray icon)
pip install -e ".[tray]"

# 2. Generate a config file in %LOCALAPPDATA%\AutoGameMode\config.json
game-mode init-config

# 3. Run a read-only hardware & Windows pre-flight audit, or open the Control Center UI
game-mode audit
game-mode ui

# 4. Preview safely without changing Windows settings
game-mode simulate
game-mode run --dry-run

# 5. Run live (console mode or system tray mode)
game-mode run
game-mode run --tray
```

### Build `.exe` Locally

```powershell
pip install ".[tray]" pyinstaller
pyinstaller --onefile --noconsole --name AutoGameMode-win-x64 src/game_mode/launcher.py
```

### Start Automatically with Windows

- **Easiest (zero admin rights):** Right-click the tray icon → toggle **Start with Windows** (or toggle it inside **Control Center → Transparent Tweaks**), which manages `HKCU\Software\Microsoft\Windows\CurrentVersion\Run\AutoGameMode`.
- **Optional Task Scheduler scripts (Python source install):**

```powershell
# Registers a silent Task Scheduler logon task using pythonw.exe --tray
.\scripts\install_startup.ps1

# Remove startup task later
.\scripts\uninstall_startup.ps1
```

---

## CLI Commands

| Command | Description |
| --- | --- |
| `game-mode run [--tray] [--dry-run] [-c PATH]` | Start watching for configured games continuously |
| `game-mode ui [--dry-run] [-c PATH]` | Open the on-demand Control Center settings & audit UI |
| `game-mode audit [--json] [-c PATH]` | Run read-only hardware & Windows gaming pre-flight checks |
| `game-mode status [--json]` | Show whether Game Mode is currently active and what will be reverted |
| `game-mode activate [--game NAME] [--dry-run]` | Manually activate Game Mode immediately |
| `game-mode revert [--dry-run]` | Manually revert an active Game Mode session |
| `game-mode init-config [-o PATH] [--force]` | Create a default `config.json` |
| `game-mode list-games` | List configured watched games and per-game overrides |
| `game-mode add-game --name "Valorant" --process VALORANT-Win64-Shipping.exe --keep Discord.exe` | Add or update a watched game |
| `game-mode remove-game --name "Valorant"` | Remove a watched game |
| `game-mode simulate` | Run a safe end-to-end simulation of a Valorant session (works on any OS) |

---

## Configuration (`config.json`)

See [`config.example.json`](config.example.json) for a full example. Key sections:

- **`power`**: `enabled`, `target_plan` (`"high_performance"`, `"ultimate_performance"`, `"balanced"`, custom name, or GUID), `create_if_missing`.
- **`focus_assist`**: `enabled`, `method` (`"both"`, `"wnf"`, `"registry"`), `wnf_mode` (`"fullscreen"` or `"game"`).
  - *Tip*: For WNF Focus Assist on Windows 10/11, ensure **Settings → System → Notifications → Turn on do not disturb automatically → When I'm using an app in full-screen mode** (or **When playing a game**) is enabled. Even if disabled, `"method": "both"` suppresses toast banners via the HKCU notification setting.
- **`games`**: List of games with `name`, `processes`, and optional `power_plan`, `extra_close_apps`, and `keep_apps`.
  - *Valorant note*: Watch `VALORANT-Win64-Shipping.exe` (the actual game engine), not just `VALORANT.exe` (the launcher stub).
- **`close_apps`**: Explicit background apps to close (`process`, `relaunch`, `graceful_timeout_seconds`, `force_kill`).
- **`auto_close_heavy`**: Opt-in (`enabled: false` by default) automatic closure for any non-safelisted app exceeding `memory_threshold_mb` aggregate RAM.

---

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```
