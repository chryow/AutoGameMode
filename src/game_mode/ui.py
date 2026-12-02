"""On-demand lightweight dark-mode Control Center UI using standard-library tkinter/ttk.

Runs as a short-lived subprocess opened from the tray menu (or `game-mode ui`) so the
background watcher stays 100% headless with zero UI memory overhead during gameplay.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from game_mode import __version__
from game_mode.config import (
    AppConfig,
    BackgroundAppRule,
    GameEntry,
    default_config_path,
    load_config,
    save_config,
)
from game_mode.paths import default_log_path, resolve_runtime_dir
from game_mode.platform import create_platform_backend
from game_mode.preflight import (
    AuditFinding,
    is_safe_settings_uri,
    list_user_startup_items,
    run_preflight_audit,
)
from game_mode.presets import apply_preset
from game_mode.single_instance import SingleInstanceGuard
from game_mode.startup import is_startup_enabled, set_startup_enabled
from game_mode.state import StateStore
from game_mode.watcher import GameModeController

logger = logging.getLogger(__name__)

UI_MUTEX_NAME = r"Local\AutoGameMode_UI_SingleInstance"

# Dark slate theme palette
BG_ROOT = "#0B1120"
BG_CARD = "#111827"
BG_ELEVATED = "#1E293B"
BORDER = "#334155"
FG_PRIMARY = "#F8FAFC"
FG_MUTED = "#94A3B8"
ACCENT = "#10B981"
ACCENT_HOVER = "#059669"
BLUE = "#38BDF8"
AMBER = "#F59E0B"
RED = "#EF4444"


def _open_settings_uri(uri: str) -> None:
    """Open an allowlisted Windows ms-settings: URI safely."""
    if sys.platform != "win32" or not is_safe_settings_uri(uri):
        return
    try:
        os.startfile(uri)  # type: ignore[attr-defined]  # noqa: S606
    except OSError as exc:
        logger.debug("Failed to open Windows Settings URI %s: %s", uri, exc)


def _open_folder(folder: Path) -> None:
    if not folder.exists() or not folder.is_dir():
        return
    resolved = str(folder.resolve())
    if sys.platform == "win32":
        os.startfile(resolved)  # type: ignore[attr-defined]  # noqa: S606
    else:
        opener = shutil.which("xdg-open")
        if opener:
            subprocess.Popen([opener, resolved])  # noqa: S603


def _read_log_tail(log_path: Path, max_lines: int = 160) -> str:
    if not log_path.exists() or log_path.is_symlink():
        return f"(No log file yet at {log_path})"
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(lines[-max_lines:]) if lines else "(Log file is empty)"
    except OSError as exc:
        return f"(Could not read log file: {exc})"


def _list_running_user_exes() -> list[tuple[str, float]]:
    """Return deduplicated `(exe_name, aggregate_ram_mb)` sorted by RAM descending."""
    try:
        import psutil
    except ImportError:
        return []

    totals: dict[str, tuple[str, float]] = {}
    for proc in psutil.process_iter(["name", "memory_info"]):
        try:
            name = str(proc.info.get("name") or "").strip()
            if not name:
                continue
            mem = proc.info.get("memory_info")
            mb = (mem.rss / (1024 * 1024)) if mem else 0.0
            key = name.lower()
            prev = totals.get(key)
            if prev is None:
                totals[key] = (name, mb)
            else:
                totals[key] = (prev[0], prev[1] + mb)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return sorted(totals.values(), key=lambda item: item[1], reverse=True)


def run_control_center(config_path: Path | None = None, *, dry_run: bool = False) -> int:
    """Launch the on-demand AutoGameMode Control Center window."""
    try:
        import tkinter as tk
        from tkinter import messagebox, simpledialog, ttk
    except ImportError as exc:
        raise RuntimeError(f"tkinter is required for the Control Center UI: {exc}") from exc

    with SingleInstanceGuard(UI_MUTEX_NAME) as acquired:
        if not acquired:
            logger.info("[INFO] Control Center UI is already open.")
            return 0

        resolved_cfg_path = config_path or default_config_path()
        if resolved_cfg_path.exists():
            cfg = load_config(resolved_cfg_path)
        else:
            cfg = AppConfig()
            save_config(cfg, resolved_cfg_path)

        root = tk.Tk()
        root.title(f"AutoGameMode Control Center v{__version__}")
        root.geometry("920x660")
        root.minsize(800, 560)
        root.configure(bg=BG_ROOT)

        # Configure ttk dark theme
        style = ttk.Style(root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure(".", background=BG_ROOT, foreground=FG_PRIMARY, font=("Segoe UI", 10))
        style.configure("TFrame", background=BG_ROOT)
        style.configure("Card.TFrame", background=BG_CARD, relief="flat")
        style.configure("TLabel", background=BG_ROOT, foreground=FG_PRIMARY)
        style.configure("Card.TLabel", background=BG_CARD, foreground=FG_PRIMARY)
        style.configure("Muted.TLabel", background=BG_CARD, foreground=FG_MUTED, font=("Segoe UI", 9))
        style.configure("Mono.TLabel", background=BG_CARD, foreground=BLUE, font=("Consolas", 8))
        style.configure("TNotebook", background=BG_ROOT, borderwidth=0)
        style.configure(
            "TNotebook.Tab",
            background=BG_ELEVATED,
            foreground=FG_MUTED,
            padding=(14, 7),
            font=("Segoe UI", 10, "bold"),
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", BG_CARD)],
            foreground=[("selected", FG_PRIMARY)],
        )
        style.configure(
            "TCheckbutton",
            background=BG_CARD,
            foreground=FG_PRIMARY,
            font=("Segoe UI", 10, "bold"),
        )
        style.map("TCheckbutton", background=[("active", BG_CARD)])
        style.configure(
            "Accent.TButton",
            background=ACCENT,
            foreground="#042F2E",
            padding=(12, 6),
            font=("Segoe UI", 10, "bold"),
            borderwidth=0,
        )
        style.map("Accent.TButton", background=[("active", ACCENT_HOVER)])
        style.configure(
            "Secondary.TButton",
            background=BG_ELEVATED,
            foreground=FG_PRIMARY,
            padding=(10, 5),
            borderwidth=0,
        )
        style.map("Secondary.TButton", background=[("active", BORDER)])
        style.configure(
            "Danger.TButton",
            background=RED,
            foreground=FG_PRIMARY,
            padding=(10, 5),
            font=("Segoe UI", 9, "bold"),
            borderwidth=0,
        )

        # Mutable working config reference
        state_holder: dict[str, Any] = {"cfg": cfg}
        feedback_var = tk.StringVar(value=f"Config: {resolved_cfg_path}")
        status_pill_var = tk.StringVar(value="IDLE")

        # ------------------------------------------------------------------
        # Header Bar
        # ------------------------------------------------------------------
        header = tk.Frame(root, bg=BG_CARD, padx=16, pady=12)
        header.pack(fill="x", padx=12, pady=(12, 6))

        left_hdr = tk.Frame(header, bg=BG_CARD)
        left_hdr.pack(side="left", fill="x", expand=True)
        tk.Label(
            left_hdr,
            text=f"AutoGameMode v{__version__}",
            bg=BG_CARD,
            fg=FG_PRIMARY,
            font=("Segoe UI", 14, "bold"),
        ).pack(anchor="w")
        tk.Label(
            left_hdr,
            text="Transparent, 100% reversible Windows performance switcher • Zero background UI overhead",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Segoe UI", 9),
        ).pack(anchor="w")

        right_hdr = tk.Frame(header, bg=BG_CARD)
        right_hdr.pack(side="right")

        status_badge = tk.Label(
            right_hdr,
            textvariable=status_pill_var,
            bg=BG_ELEVATED,
            fg=FG_MUTED,
            padx=10,
            pady=4,
            font=("Segoe UI", 9, "bold"),
        )
        status_badge.pack(side="right", padx=(8, 0))

        # Preset quick buttons
        preset_bar = tk.Frame(root, bg=BG_ROOT, padx=12)
        preset_bar.pack(fill="x", pady=(0, 6))
        tk.Label(
            preset_bar,
            text="Presets:",
            bg=BG_ROOT,
            fg=FG_MUTED,
            font=("Segoe UI", 9, "bold"),
        ).pack(side="left", padx=(4, 8))

        def _apply_preset_click(name: str) -> None:
            try:
                state_holder["cfg"] = apply_preset(state_holder["cfg"], name)
                _sync_ui_from_config()
                feedback_var.set(f"Applied preset '{name}' — click 'Save & Apply Live' to persist.")
            except Exception as exc:
                messagebox.showerror("Preset Error", str(exc))

        for label, key in (
            ("Desktop Max", "desktop_max"),
            ("Streaming Safe (OBS/TikTok/Discord)", "streaming_safe"),
            ("Laptop Cool (No High Perf Heat)", "laptop_cool"),
        ):
            ttk.Button(
                preset_bar,
                text=label,
                style="Secondary.TButton",
                command=lambda k=key: _apply_preset_click(k),
            ).pack(side="left", padx=4)

        # ------------------------------------------------------------------
        # Main Tabbed Notebook
        # ------------------------------------------------------------------
        notebook = ttk.Notebook(root)
        notebook.pack(fill="both", expand=True, padx=12, pady=4)

        # ==================================================================
        # TAB 1: GAMES & APPS
        # ==================================================================
        tab_games = ttk.Frame(notebook)
        notebook.add(tab_games, text="  Games & Apps  ")

        games_split = tk.Frame(tab_games, bg=BG_ROOT)
        games_split.pack(fill="both", expand=True, padx=8, pady=8)

        # Left pane: Watched games
        left_games = tk.Frame(games_split, bg=BG_CARD, padx=12, pady=10)
        left_games.pack(side="left", fill="both", expand=True, padx=(0, 6))

        tk.Label(
            left_games,
            text="Watched Games (double-click to toggle ON/OFF)",
            bg=BG_CARD,
            fg=FG_PRIMARY,
            font=("Segoe UI", 10, "bold"),
        ).pack(anchor="w", pady=(0, 6))

        games_listbox = tk.Listbox(
            left_games,
            bg=BG_ELEVATED,
            fg=FG_PRIMARY,
            selectbackground=ACCENT,
            selectforeground="#042F2E",
            borderwidth=0,
            highlightthickness=1,
            highlightbackground=BORDER,
            font=("Consolas", 10),
        )
        games_listbox.pack(fill="both", expand=True)

        def _refresh_games_list() -> None:
            games_listbox.delete(0, tk.END)
            for g in state_holder["cfg"].games:
                badge = "[ON ] " if g.enabled else "[OFF] "
                games_listbox.insert(tk.END, f"{badge}{g.name}  ({', '.join(g.processes)})")

        def _toggle_selected_game(_event: Any = None) -> None:
            sel = games_listbox.curselection()
            if not sel:
                return
            idx = int(sel[0])
            game = state_holder["cfg"].games[idx]
            game.enabled = not game.enabled
            _refresh_games_list()
            games_listbox.selection_set(idx)
            feedback_var.set(f"{game.name}: {'ON' if game.enabled else 'OFF'} (unsaved)")

        games_listbox.bind("<Double-Button-1>", _toggle_selected_game)

        def _open_running_picker(target_kind: str) -> None:
            procs = _list_running_user_exes()
            picker = tk.Toplevel(root)
            picker.title(
                "Pick Running Game Process" if target_kind == "game" else "Pick Running App to Close"
            )
            picker.geometry("460x420")
            picker.configure(bg=BG_CARD)
            picker.transient(root)

            tk.Label(
                picker,
                text="Currently running processes (sorted by RAM):",
                bg=BG_CARD,
                fg=FG_PRIMARY,
                font=("Segoe UI", 10, "bold"),
            ).pack(anchor="w", padx=12, pady=(10, 6))

            lb = tk.Listbox(
                picker,
                bg=BG_ELEVATED,
                fg=FG_PRIMARY,
                selectbackground=ACCENT,
                selectforeground="#042F2E",
                font=("Consolas", 10),
                borderwidth=0,
            )
            lb.pack(fill="both", expand=True, padx=12, pady=4)
            for name, mb in procs:
                lb.insert(tk.END, f"{name:<36} {mb:7.1f} MB")

            def _confirm() -> None:
                sel = lb.curselection()
                if not sel:
                    return
                proc_name = procs[int(sel[0])][0]
                if target_kind == "game":
                    display_name = simpledialog.askstring(
                        "Game Name",
                        f"Display name for {proc_name}:",
                        initialvalue=Path(proc_name).stem,
                        parent=picker,
                    )
                    if display_name and display_name.strip():
                        state_holder["cfg"].games.append(
                            GameEntry(
                                name=display_name.strip(),
                                processes=[proc_name],
                                enabled=True,
                                keep_apps=["Discord.exe", "SmartDownloads.exe", "AudioProfileSwitcher.exe"],
                            )
                        )
                        _refresh_games_list()
                        feedback_var.set(f"Added game '{display_name.strip()}' ({proc_name}) (unsaved)")
                else:
                    if proc_name.lower() not in {r.normalized_process for r in state_holder["cfg"].close_apps}:
                        state_holder["cfg"].close_apps.append(
                            BackgroundAppRule(process=proc_name, relaunch=True)
                        )
                        _refresh_close_apps_list()
                        feedback_var.set(f"Added '{proc_name}' to close_apps (unsaved)")
                picker.destroy()

            ttk.Button(picker, text="Add Selected", style="Accent.TButton", command=_confirm).pack(
                pady=10
            )

        def _add_custom_game() -> None:
            name = simpledialog.askstring("Add Game", "Game display name (e.g. Valorant):", parent=root)
            if not name or not name.strip():
                return
            proc = simpledialog.askstring(
                "Game Executable",
                f"Process name for {name.strip()} (e.g. VALORANT-Win64-Shipping.exe):",
                parent=root,
            )
            if not proc or not proc.strip():
                return
            state_holder["cfg"].games.append(
                GameEntry(
                    name=name.strip(),
                    processes=[p.strip() for p in proc.split(",") if p.strip()],
                    enabled=True,
                    keep_apps=["Discord.exe", "SmartDownloads.exe", "AudioProfileSwitcher.exe"],
                )
            )
            _refresh_games_list()
            feedback_var.set(f"Added '{name.strip()}' (unsaved)")

        def _remove_selected_game() -> None:
            sel = games_listbox.curselection()
            if not sel:
                return
            removed = state_holder["cfg"].games.pop(int(sel[0]))
            _refresh_games_list()
            feedback_var.set(f"Removed '{removed.name}' (unsaved)")

        g_btns = tk.Frame(left_games, bg=BG_CARD)
        g_btns.pack(fill="x", pady=(8, 0))
        ttk.Button(g_btns, text="Toggle ON/OFF", style="Secondary.TButton", command=_toggle_selected_game).pack(
            side="left", padx=(0, 4)
        )
        ttk.Button(
            g_btns,
            text="Pick Running...",
            style="Secondary.TButton",
            command=lambda: _open_running_picker("game"),
        ).pack(side="left", padx=4)
        ttk.Button(g_btns, text="+ Custom", style="Secondary.TButton", command=_add_custom_game).pack(
            side="left", padx=4
        )
        ttk.Button(g_btns, text="Remove", style="Secondary.TButton", command=_remove_selected_game).pack(
            side="right"
        )

        # Right pane: Close apps & protected streaming/voice apps
        right_apps = tk.Frame(games_split, bg=BG_CARD, padx=12, pady=10)
        right_apps.pack(side="right", fill="both", expand=True, padx=(6, 0))

        tk.Label(
            right_apps,
            text="Background Apps Closed During Gaming (relaunch on exit)",
            bg=BG_CARD,
            fg=FG_PRIMARY,
            font=("Segoe UI", 10, "bold"),
        ).pack(anchor="w", pady=(0, 6))

        close_listbox = tk.Listbox(
            right_apps,
            height=9,
            bg=BG_ELEVATED,
            fg=FG_PRIMARY,
            selectbackground=ACCENT,
            selectforeground="#042F2E",
            borderwidth=0,
            highlightthickness=1,
            highlightbackground=BORDER,
            font=("Consolas", 10),
        )
        close_listbox.pack(fill="both", expand=True)

        def _refresh_close_apps_list() -> None:
            close_listbox.delete(0, tk.END)
            for rule in state_holder["cfg"].close_apps:
                tag = "relaunch" if rule.relaunch else "stay closed"
                close_listbox.insert(tk.END, f"{rule.process}  ({tag})")

        def _remove_close_app() -> None:
            sel = close_listbox.curselection()
            if not sel:
                return
            removed = state_holder["cfg"].close_apps.pop(int(sel[0]))
            _refresh_close_apps_list()
            feedback_var.set(f"Removed '{removed.process}' from close_apps (unsaved)")

        c_btns = tk.Frame(right_apps, bg=BG_CARD)
        c_btns.pack(fill="x", pady=(6, 10))
        ttk.Button(
            c_btns,
            text="Pick Running App...",
            style="Secondary.TButton",
            command=lambda: _open_running_picker("close"),
        ).pack(side="left")
        ttk.Button(c_btns, text="Remove", style="Secondary.TButton", command=_remove_close_app).pack(
            side="right"
        )

        tk.Label(
            right_apps,
            text="Streaming Co-Pilots (ABOVE_NORMAL priority, never closed/trimmed):",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Segoe UI", 9, "bold"),
        ).pack(anchor="w")
        streaming_var = tk.StringVar()
        tk.Entry(
            right_apps,
            textvariable=streaming_var,
            bg=BG_ELEVATED,
            fg=FG_PRIMARY,
            insertbackground=FG_PRIMARY,
            relief="flat",
            font=("Consolas", 9),
        ).pack(fill="x", pady=(2, 8), ipady=4)

        tk.Label(
            right_apps,
            text="Voice Apps (protected from closing & RAM trim):",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Segoe UI", 9, "bold"),
        ).pack(anchor="w")
        voice_var = tk.StringVar()
        tk.Entry(
            right_apps,
            textvariable=voice_var,
            bg=BG_ELEVATED,
            fg=FG_PRIMARY,
            insertbackground=FG_PRIMARY,
            relief="flat",
            font=("Consolas", 9),
        ).pack(fill="x", pady=(2, 2), ipady=4)

        # ==================================================================
        # TAB 2: TRANSPARENT SESSION TWEAKS
        # ==================================================================
        tab_tweaks = ttk.Frame(notebook)
        notebook.add(tab_tweaks, text="  Transparent Tweaks  ")

        tweaks_card = tk.Frame(tab_tweaks, bg=BG_CARD, padx=16, pady=12)
        tweaks_card.pack(fill="both", expand=True, padx=8, pady=8)

        tk.Label(
            tweaks_card,
            text="Every toggle below is temporary, user-mode (no admin), and auto-reverted when your game exits.",
            bg=BG_CARD,
            fg=ACCENT,
            font=("Segoe UI", 9, "bold"),
        ).pack(anchor="w", pady=(0, 8))

        power_enabled_var = tk.BooleanVar()
        power_plan_var = tk.StringVar()
        focus_enabled_var = tk.BooleanVar()
        focus_method_var = tk.StringVar()
        boost_prio_var = tk.BooleanVar()
        pause_utils_var = tk.BooleanVar()
        disable_dvr_var = tk.BooleanVar()
        trim_ram_var = tk.BooleanVar()
        auto_heavy_var = tk.BooleanVar()
        auto_heavy_mb_var = tk.StringVar()
        exit_grace_var = tk.StringVar()
        startup_var = tk.BooleanVar(value=is_startup_enabled())

        def _add_tweak_row(
            parent: tk.Widget,
            var: tk.BooleanVar,
            title: str,
            mechanism: str,
            *,
            extra_widget: Any = None,
        ) -> None:
            row = tk.Frame(parent, bg=BG_CARD)
            row.pack(fill="x", pady=4)
            top = tk.Frame(row, bg=BG_CARD)
            top.pack(fill="x")
            ttk.Checkbutton(top, text=title, variable=var).pack(side="left")
            if extra_widget is not None:
                extra_widget(top)
            tk.Label(
                row,
                text=f"    Under the hood: {mechanism}",
                bg=BG_CARD,
                fg=BLUE,
                font=("Consolas", 8),
            ).pack(anchor="w")

        _add_tweak_row(
            tweaks_card,
            power_enabled_var,
            "Switch Windows Power Plan (turn OFF on hot laptops)",
            r"%SystemRoot%\System32\powercfg.exe /setactive <GUID>  -> restores exact prior plan",
            extra_widget=lambda p: ttk.Combobox(
                p,
                textvariable=power_plan_var,
                values=["high_performance", "ultimate_performance", "balanced"],
                width=22,
                state="readonly",
            ).pack(side="right"),
        )
        _add_tweak_row(
            tweaks_card,
            focus_enabled_var,
            "Enable Focus Assist / Do Not Disturb",
            r"ntdll WNF_SHEL_QUIET_MOMENT + HKCU\...\Notifications\NOC_GLOBAL_SETTING_TOASTS_ENABLED",
            extra_widget=lambda p: ttk.Combobox(
                p,
                textvariable=focus_method_var,
                values=["both", "wnf", "registry"],
                width=12,
                state="readonly",
            ).pack(side="right"),
        )
        _add_tweak_row(
            tweaks_card,
            boost_prio_var,
            "Boost Game Priority (HIGH) & Streaming Co-Pilots (ABOVE_NORMAL) + Anti-EcoQoS",
            "SetPriorityClass + SetProcessInformation(ProcessPowerThrottling=0) | skips Vanguard/EAC",
        )
        _add_tweak_row(
            tweaks_card,
            pause_utils_var,
            "Pause Wallpaper Engine & OneDrive Without Killing Them",
            "wallpaper64.exe -control pause/play  |  OneDrive.exe /pause /resume (CREATE_NO_WINDOW)",
        )
        _add_tweak_row(
            tweaks_card,
            disable_dvr_var,
            "Disable Silent Game DVR, Game Bar Overlay & DWM Transparency",
            r"HKCU GameBar/GameDVR/GameConfigStore + Themes\Personalize\EnableTransparency=0",
        )
        _add_tweak_row(
            tweaks_card,
            trim_ram_var,
            "One-Shot Working Set RAM Trim on Idle Background Apps",
            "psapi.EmptyWorkingSet once per session | skips games, Discord, OBS, TikTok, Vanguard",
        )
        _add_tweak_row(
            tweaks_card,
            auto_heavy_var,
            "Auto-Close Non-Safelisted Heavy RAM Apps Above Threshold (MB)",
            "Closes aggregate-RAM hogs outside PROTECTED_SYSTEM_PROCESSES + streaming/voice safelist",
            extra_widget=lambda p: tk.Entry(
                p,
                textvariable=auto_heavy_mb_var,
                width=8,
                bg=BG_ELEVATED,
                fg=FG_PRIMARY,
                insertbackground=FG_PRIMARY,
                relief="flat",
                font=("Consolas", 9),
            ).pack(side="right"),
        )

        # Timing + Start with Windows footer
        misc_row = tk.Frame(tweaks_card, bg=BG_CARD)
        misc_row.pack(fill="x", pady=(10, 0))
        tk.Label(
            misc_row,
            text="Exit grace period (seconds):",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Segoe UI", 9),
        ).pack(side="left")
        tk.Entry(
            misc_row,
            textvariable=exit_grace_var,
            width=7,
            bg=BG_ELEVATED,
            fg=FG_PRIMARY,
            insertbackground=FG_PRIMARY,
            relief="flat",
            font=("Consolas", 9),
        ).pack(side="left", padx=(6, 20))

        def _on_startup_checkbox() -> None:
            ok = set_startup_enabled(startup_var.get(), config_path=resolved_cfg_path)
            if not ok:
                startup_var.set(is_startup_enabled())
            else:
                feedback_var.set(
                    f"Start with Windows {'enabled' if startup_var.get() else 'disabled'}."
                )

        ttk.Checkbutton(
            misc_row,
            text="Start silently with Windows (HKCU Run)",
            variable=startup_var,
            command=_on_startup_checkbox,
        ).pack(side="right")

        # ==================================================================
        # TAB 3: PRE-FLIGHT PC AUDIT (READ-ONLY)
        # ==================================================================
        tab_audit = ttk.Frame(notebook)
        notebook.add(tab_audit, text="  Pre-Flight PC Audit  ")

        audit_top = tk.Frame(tab_audit, bg=BG_ROOT, padx=8, pady=6)
        audit_top.pack(fill="x")
        tk.Label(
            audit_top,
            text="100% read-only diagnostics for real FPS bottlenecks (Hz, RAM/XMP, GPU, HAGS, Thermals, Startup)",
            bg=BG_ROOT,
            fg=FG_MUTED,
            font=("Segoe UI", 9),
        ).pack(side="left")

        audit_container = tk.Frame(tab_audit, bg=BG_CARD, padx=12, pady=10)
        audit_container.pack(fill="both", expand=True, padx=8, pady=(0, 8))

        def _render_audit_findings(findings: list[AuditFinding], startup_items: list[tuple[str, str]]) -> None:
            for child in audit_container.winfo_children():
                child.destroy()

            color_map = {"ok": ACCENT, "warn": AMBER, "info": BLUE}
            for item in findings:
                card = tk.Frame(audit_container, bg=BG_ELEVATED, padx=10, pady=7)
                card.pack(fill="x", pady=3)
                hdr = tk.Frame(card, bg=BG_ELEVATED)
                hdr.pack(fill="x")
                tk.Label(
                    hdr,
                    text=f"[{item.status.upper()}]",
                    bg=BG_ELEVATED,
                    fg=color_map.get(item.status, FG_MUTED),
                    font=("Consolas", 9, "bold"),
                ).pack(side="left", padx=(0, 8))
                tk.Label(
                    hdr,
                    text=f"{item.category}: {item.title}",
                    bg=BG_ELEVATED,
                    fg=FG_PRIMARY,
                    font=("Segoe UI", 9, "bold"),
                ).pack(side="left")
                if item.settings_uri and sys.platform == "win32" and is_safe_settings_uri(item.settings_uri):
                    ttk.Button(
                        hdr,
                        text="Open Windows Settings",
                        style="Secondary.TButton",
                        command=lambda u=item.settings_uri: _open_settings_uri(u),
                    ).pack(side="right")

                tk.Label(
                    card,
                    text=item.summary,
                    bg=BG_ELEVATED,
                    fg=FG_PRIMARY,
                    font=("Segoe UI", 9),
                    wraplength=800,
                    justify="left",
                ).pack(anchor="w", pady=(2, 0))
                if item.recommendation:
                    tk.Label(
                        card,
                        text=f"Tip: {item.recommendation}",
                        bg=BG_ELEVATED,
                        fg=FG_MUTED,
                        font=("Segoe UI", 8),
                        wraplength=800,
                        justify="left",
                    ).pack(anchor="w")

            if startup_items:
                names_preview = ", ".join(name for name, _ in startup_items[:12])
                tk.Label(
                    audit_container,
                    text=f"HKCU Startup Apps ({len(startup_items)}): {names_preview}",
                    bg=BG_CARD,
                    fg=FG_MUTED,
                    font=("Consolas", 8),
                    wraplength=840,
                    justify="left",
                ).pack(anchor="w", pady=(8, 0))

        def _run_audit_async() -> None:
            for child in audit_container.winfo_children():
                child.destroy()
            tk.Label(
                audit_container,
                text="Running read-only hardware & Windows audit...",
                bg=BG_CARD,
                fg=FG_MUTED,
            ).pack(anchor="w")

            def _worker() -> None:
                findings = run_preflight_audit(state_holder["cfg"])
                items = list_user_startup_items()
                root.after(0, lambda: _render_audit_findings(findings, items))

            threading.Thread(target=_worker, daemon=True).start()

        ttk.Button(audit_top, text="Re-Scan PC", style="Secondary.TButton", command=_run_audit_async).pack(
            side="right"
        )

        # ==================================================================
        # TAB 4: LIVE LOG & EMERGENCY REVERT
        # ==================================================================
        tab_log = ttk.Frame(notebook)
        notebook.add(tab_log, text="  Live Log & Revert  ")

        log_top = tk.Frame(tab_log, bg=BG_CARD, padx=12, pady=10)
        log_top.pack(fill="x", padx=8, pady=(8, 4))

        snap_var = tk.StringVar(value="Active session: None (IDLE)")
        tk.Label(
            log_top,
            textvariable=snap_var,
            bg=BG_CARD,
            fg=FG_PRIMARY,
            font=("Consolas", 9),
            justify="left",
        ).pack(side="left", fill="x", expand=True)

        def _run_manual_action(action: str) -> None:
            try:
                backend = create_platform_backend(dry_run=dry_run or sys.platform != "win32")
                ctrl = GameModeController(state_holder["cfg"], backend, config_path=resolved_cfg_path)
                if action == "activate":
                    snap = ctrl.activate_manual()
                    feedback_var.set(f"Activated Game Mode ({snap.triggered_by}).")
                else:
                    reverted = ctrl.revert(delay_relaunch=False)
                    feedback_var.set(
                        "Reverted Game Mode and restored previous settings."
                        if reverted
                        else "Game Mode was already IDLE."
                    )
                _refresh_live_status()
            except Exception as exc:
                messagebox.showerror("Action Failed", str(exc))

        act_btns = tk.Frame(log_top, bg=BG_CARD)
        act_btns.pack(side="right")
        ttk.Button(
            act_btns,
            text="Activate Now",
            style="Accent.TButton",
            command=lambda: _run_manual_action("activate"),
        ).pack(side="left", padx=4)
        ttk.Button(
            act_btns,
            text="Revert Everything Now",
            style="Danger.TButton",
            command=lambda: _run_manual_action("revert"),
        ).pack(side="left", padx=4)
        ttk.Button(
            act_btns,
            text="Open Folder",
            style="Secondary.TButton",
            command=lambda: _open_folder(resolve_runtime_dir()),
        ).pack(side="left", padx=4)

        log_text = tk.Text(
            tab_log,
            bg=BG_ELEVATED,
            fg=FG_PRIMARY,
            insertbackground=FG_PRIMARY,
            font=("Consolas", 9),
            borderwidth=0,
            wrap="none",
        )
        log_text.pack(fill="both", expand=True, padx=8, pady=(4, 8))

        # ------------------------------------------------------------------
        # Bottom Save Bar
        # ------------------------------------------------------------------
        footer = tk.Frame(root, bg=BG_CARD, padx=14, pady=10)
        footer.pack(fill="x", padx=12, pady=(4, 12))

        tk.Label(
            footer,
            textvariable=feedback_var,
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Segoe UI", 9),
        ).pack(side="left", fill="x", expand=True)

        def _sync_ui_from_config() -> None:
            c: AppConfig = state_holder["cfg"]
            _refresh_games_list()
            _refresh_close_apps_list()
            streaming_var.set(", ".join(c.streaming_apps))
            voice_var.set(", ".join(c.voice_apps))
            power_enabled_var.set(c.power.enabled)
            power_plan_var.set(c.power.target_plan)
            focus_enabled_var.set(c.focus_assist.enabled)
            focus_method_var.set(c.focus_assist.method)
            boost_prio_var.set(c.boost_game_priority)
            pause_utils_var.set(c.pause_background_utilities)
            disable_dvr_var.set(c.disable_background_recording)
            trim_ram_var.set(c.trim_background_ram)
            auto_heavy_var.set(c.auto_close_heavy.enabled)
            auto_heavy_mb_var.set(str(int(c.auto_close_heavy.memory_threshold_mb)))
            exit_grace_var.set(str(c.exit_grace_seconds))

        def _save_and_apply() -> None:
            c: AppConfig = state_holder["cfg"]
            try:
                c.power.enabled = power_enabled_var.get()
                c.power.target_plan = power_plan_var.get()
                c.focus_assist.enabled = focus_enabled_var.get()
                c.focus_assist.method = focus_method_var.get()
                c.boost_game_priority = boost_prio_var.get()
                c.pause_background_utilities = pause_utils_var.get()
                c.disable_background_recording = disable_dvr_var.get()
                c.trim_background_ram = trim_ram_var.get()
                c.auto_close_heavy.enabled = auto_heavy_var.get()
                c.auto_close_heavy.memory_threshold_mb = float(auto_heavy_mb_var.get())
                c.exit_grace_seconds = float(exit_grace_var.get())
                c.streaming_apps = [s.strip() for s in streaming_var.get().split(",") if s.strip()]
                c.voice_apps = [v.strip() for v in voice_var.get().split(",") if v.strip()]
                saved = save_config(c, resolved_cfg_path)
                feedback_var.set(f"Saved to {saved} — background watcher will live-reload automatically!")
            except Exception as exc:
                messagebox.showerror("Invalid Configuration", str(exc))

        ttk.Button(
            footer,
            text="Save & Apply Live",
            style="Accent.TButton",
            command=_save_and_apply,
        ).pack(side="right")

        def _refresh_live_status() -> None:
            c: AppConfig = state_holder["cfg"]
            snap = StateStore(c.state_file).load()
            if snap and snap.active:
                status_pill_var.set(f"ACTIVE: {snap.triggered_by}")
                status_badge.configure(bg=ACCENT, fg="#042F2E")
                details = [f"Trigger: {snap.triggered_by}"]
                if snap.applied_power_plan and snap.previous_power_plan:
                    details.append(
                        f"Power: {snap.applied_power_plan.name} (revert -> {snap.previous_power_plan.name})"
                    )
                if snap.boosted_game_pids:
                    details.append(f"Boosted Game PIDs: {snap.boosted_game_pids}")
                if snap.boosted_streaming_pids:
                    details.append(f"Boosted Stream PIDs: {snap.boosted_streaming_pids}")
                if snap.paused_utilities:
                    details.append(f"Paused: {[u.utility for u in snap.paused_utilities]}")
                if snap.closed_apps:
                    details.append(f"Closed: {[a.name for a in snap.closed_apps]}")
                snap_var.set(" | ".join(details))
            else:
                status_pill_var.set("IDLE (Watching)")
                status_badge.configure(bg=BG_ELEVATED, fg=FG_MUTED)
                snap_var.set("Active session: None (IDLE — all Windows settings normal)")

            log_file = Path(c.log_file) if c.log_file else default_log_path()
            tail = _read_log_tail(log_file)
            log_text.configure(state="normal")
            log_text.delete("1.0", tk.END)
            log_text.insert(tk.END, tail)
            log_text.see(tk.END)
            log_text.configure(state="disabled")

        def _periodic_refresh() -> None:
            _refresh_live_status()
            root.after(2000, _periodic_refresh)

        _sync_ui_from_config()
        _run_audit_async()
        _periodic_refresh()
        root.mainloop()
        return 0
