"""Core Game-Mode state machine, process watcher, live config reloader, and optimization orchestrator."""

from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from game_mode.config import AppConfig, BackgroundAppRule, GameEntry, load_config
from game_mode.models import (
    ClosedAppRecord,
    PausedUtilityRecord,
    ProcessInfo,
    RegistryValueSnapshot,
    SessionSnapshot,
    SwitcherState,
)
from game_mode.platform.base import PlatformBackend
from game_mode.state import StateStore

logger = logging.getLogger(__name__)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class GameModeController:
    """Watches for configured games, applies Game Mode optimizations, reloads config live, and reverts cleanly."""

    def __init__(
        self,
        config: AppConfig,
        platform: PlatformBackend,
        state_store: StateStore | None = None,
        *,
        config_path: str | Path | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        on_state_change: Callable[[SwitcherState, SessionSnapshot | None], None] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.config = config
        self.platform = platform
        self.state_store = state_store or StateStore(config.state_file)
        self._config_path: Path | None = Path(config_path) if config_path is not None else None
        self._config_sig: tuple[int, int] | None = self._read_config_signature()
        self._clock = clock
        self._sleeper = sleeper
        self._on_state_change = on_state_change

        self._state: SwitcherState = SwitcherState.IDLE
        self._snapshot: SessionSnapshot | None = None
        self._exit_detected_at: float | None = None
        self._active_games: list[GameEntry] = []

    @property
    def state(self) -> SwitcherState:
        with self._lock:
            return self._state

    @property
    def snapshot(self) -> SessionSnapshot | None:
        with self._lock:
            return self._snapshot

    @property
    def active_games(self) -> list[GameEntry]:
        with self._lock:
            return list(self._active_games)

    def _set_state(self, new_state: SwitcherState) -> None:
        changed = self._state != new_state
        self._state = new_state
        if changed and self._on_state_change is not None:
            try:
                self._on_state_change(new_state, self._snapshot)
            except Exception as exc:
                logger.debug("State change callback raised an error: %s", exc)

    # ------------------------------------------------------------------
    # Live Config Reload (mtime-tracked, resilient to malformed JSON)
    # ------------------------------------------------------------------
    def _read_config_signature(self) -> tuple[int, int] | None:
        if self._config_path is None:
            return None
        try:
            stat = self._config_path.stat()
            return (stat.st_mtime_ns, stat.st_size)
        except OSError:
            return None

    def _maybe_reload_config_locked(self) -> bool:
        """Check if config.json changed on disk; reload if valid or retain last good config on error."""
        if self._config_path is None:
            return False

        current_sig = self._read_config_signature()
        if current_sig is None or current_sig == self._config_sig:
            return False

        # Advance signature immediately so a broken edit logs once instead of spamming every tick
        self._config_sig = current_sig
        try:
            new_config = load_config(self._config_path)
            self.config = new_config
            logger.info(
                "[INFO] Live-reloaded config from %s (%d game(s), %d close_apps rule(s)).",
                self._config_path,
                len(new_config.games),
                len(new_config.close_apps),
            )
            return True
        except Exception as exc:
            logger.error(
                "[ERROR] Failed to live-reload config %s (%s); retaining last known good configuration.",
                self._config_path,
                exc,
            )
            return False

    # ------------------------------------------------------------------
    # Startup Crash Recovery
    # ------------------------------------------------------------------
    def recover_if_needed(self) -> bool:
        """Inspect persisted state on startup; adopt if game is still running or revert if stale.

        Returns True if a dirty snapshot was recovered (reverted or adopted).
        """
        with self._lock:
            persisted = self.state_store.load()
            if persisted is None or not persisted.active:
                return False

            if persisted.manual:
                logger.info(
                    "[INFO] Crash recovery: adopting persisted manual Game Mode session (activated at %s).",
                    persisted.activated_at,
                )
                self._snapshot = persisted
                self._set_state(SwitcherState.MANUAL_ACTIVE)
                return True

            processes = self.platform.list_processes()
            matched_games, _, _ = self._detect_running_games(processes)
            if matched_games:
                logger.info(
                    "[INFO] Crash recovery: adopting active Game Mode session; game(s) still running: %s",
                    ", ".join(g.name for g in matched_games),
                )
                self._snapshot = persisted
                self._active_games = matched_games
                self._set_state(SwitcherState.ACTIVE)
                return True

            logger.warning(
                "[REVERT] Crash recovery: un-reverted Game Mode state from %s (%s) found with no game running. Reverting...",
                persisted.activated_at or "previous session",
                persisted.triggered_by,
            )
            self._snapshot = persisted
            self._revert_locked(delay_relaunch=False)
            return True

    # ------------------------------------------------------------------
    # Matching & Profile Resolution Helpers
    # ------------------------------------------------------------------
    def _detect_running_games(
        self, processes: list[ProcessInfo]
    ) -> tuple[list[GameEntry], list[str], list[ProcessInfo]]:
        by_norm: dict[str, list[ProcessInfo]] = defaultdict(list)
        for proc in processes:
            norm = proc.normalized_name
            if norm:
                by_norm[norm].append(proc)

        matched_games: list[GameEntry] = []
        matched_proc_names: list[str] = []
        matched_procs: list[ProcessInfo] = []
        seen_pids: set[int] = set()

        for game in self.config.games:
            if not game.enabled:
                continue
            hits = [p for p in game.processes if p.strip().lower() in by_norm]
            if hits:
                matched_games.append(game)
                matched_proc_names.extend(hits)
                for hit_name in hits:
                    for proc in by_norm[hit_name.strip().lower()]:
                        if proc.pid not in seen_pids:
                            seen_pids.add(proc.pid)
                            matched_procs.append(proc)

        return matched_games, matched_proc_names, matched_procs

    def _all_watched_game_names(self) -> set[str]:
        names: set[str] = set()
        for game in self.config.games:
            names.update(game.normalized_processes())
        return names

    def _resolve_power_target(self, games: list[GameEntry]) -> str:
        for game in games:
            if game.power_plan:
                return game.power_plan
        return self.config.power.target_plan

    def _detect_streaming_processes(self, processes: list[ProcessInfo]) -> list[ProcessInfo]:
        streaming_names = self.config.normalized_streaming_apps()
        if not streaming_names:
            return []
        return [p for p in processes if p.normalized_name in streaming_names]

    def _select_apps_to_close(
        self,
        processes: list[ProcessInfo],
        games: list[GameEntry],
        *,
        paused_process_names: set[str] | None = None,
    ) -> list[tuple[str, list[ProcessInfo], BackgroundAppRule]]:
        """Determine which running background apps should be closed for the active game(s)."""
        by_name: dict[str, list[ProcessInfo]] = defaultdict(list)
        display_names: dict[str, str] = {}
        for proc in processes:
            norm = proc.normalized_name
            if not norm:
                continue
            by_name[norm].append(proc)
            display_names.setdefault(norm, proc.name)

        # Never close watched games, paused background utilities, live streaming/voice apps,
        # or apps kept by an active game
        keep_set: set[str] = (
            set(paused_process_names or set()) | self.config.protected_realtime_apps()
        )
        for game in self.config.games:
            keep_set.update(game.normalized_processes())
        for game in games:
            for kept in game.keep_apps:
                if kept.strip():
                    keep_set.add(kept.strip().lower())

        selected: list[tuple[str, list[ProcessInfo], BackgroundAppRule]] = []
        seen_norm: set[str] = set()

        # 1. Explicit global close_apps rules
        for rule in self.config.close_apps:
            norm = rule.normalized_process
            if norm in keep_set or norm in seen_norm:
                continue
            procs = by_name.get(norm)
            if procs:
                selected.append((rule.process, procs, rule))
                seen_norm.add(norm)

        # 2. Per-game extra_close_apps
        for game in games:
            for extra in game.extra_close_apps:
                norm = extra.strip().lower()
                if not norm or norm in keep_set or norm in seen_norm:
                    continue
                procs = by_name.get(norm)
                if procs:
                    rule = BackgroundAppRule(process=extra, relaunch=True)
                    selected.append((extra, procs, rule))
                    seen_norm.add(norm)

        # 3. Opt-in auto_close_heavy by aggregate RSS memory
        if self.config.auto_close_heavy.enabled:
            safelist = self.config.effective_safelist() | keep_set
            threshold = self.config.auto_close_heavy.memory_threshold_mb
            # Sort heaviest apps first for deterministic behavior
            candidates = sorted(
                by_name.items(),
                key=lambda kv: sum(p.memory_mb for p in kv[1]),
                reverse=True,
            )
            for norm, procs in candidates:
                if norm in safelist or norm in seen_norm:
                    continue
                total_mb = sum(p.memory_mb for p in procs)
                if total_mb >= threshold:
                    disp = display_names[norm]
                    rule = BackgroundAppRule(
                        process=disp,
                        relaunch=self.config.auto_close_heavy.relaunch,
                    )
                    logger.info(
                        "[ENTER] Auto-detected heavy background app %s (%.1f MB >= %.1f MB threshold)",
                        disp,
                        total_mb,
                        threshold,
                    )
                    selected.append((disp, procs, rule))
                    seen_norm.add(norm)

        return selected

    def _boost_new_active_procs_locked(
        self,
        matched_game_procs: list[ProcessInfo],
        all_processes: list[ProcessInfo],
    ) -> None:
        """Boost any newly spawned watched game PIDs (HIGH) and streaming co-pilot PIDs (ABOVE_NORMAL)."""
        if not self.config.boost_game_priority or self._snapshot is None:
            return
        updated = False

        if matched_game_procs:
            already_game = set(self._snapshot.boosted_game_pids)
            new_game_procs = [p for p in matched_game_procs if p.pid not in already_game]
            if new_game_procs:
                newly_boosted = self.platform.boost_game_processes(new_game_procs)
                if newly_boosted:
                    self._snapshot.boosted_game_pids.extend(newly_boosted)
                    updated = True

        streaming_procs = self._detect_streaming_processes(all_processes)
        if streaming_procs:
            already_stream = set(self._snapshot.boosted_streaming_pids) | set(
                self._snapshot.boosted_game_pids
            )
            new_stream_procs = [p for p in streaming_procs if p.pid not in already_stream]
            if new_stream_procs:
                newly_stream = self.platform.boost_streaming_processes(new_stream_procs)
                if newly_stream:
                    self._snapshot.boosted_streaming_pids.extend(newly_stream)
                    updated = True

        if updated:
            self.state_store.save(self._snapshot)

    # ------------------------------------------------------------------
    # Activation & Revert
    # ------------------------------------------------------------------
    def _activate_locked(
        self,
        *,
        triggered_by: str,
        games: list[GameEntry],
        game_processes: list[str],
        matched_game_procs: list[ProcessInfo],
        processes: list[ProcessInfo],
        manual: bool,
    ) -> SessionSnapshot:
        logger.info("[ENTER] Activating Game Mode (trigger: %s)", triggered_by)

        previous_power = None
        applied_power = None
        if self.config.power.enabled:
            previous_power = self.platform.get_active_power_plan()
            target_plan = self._resolve_power_target(games)
            applied_power = self.platform.set_power_plan(target_plan, self.config.power)
            logger.info(
                "[ENTER] Power plan transition: %s -> %s",
                previous_power.name if previous_power else "unknown",
                applied_power.name if applied_power else f"failed ({target_plan})",
            )

        previous_focus = None
        if self.config.focus_assist.enabled:
            previous_focus = self.platform.enable_focus_assist(self.config.focus_assist)
            logger.info(
                "[ENTER] Focus Assist / DND enabled (method=%s, wnf_mode=%s)",
                self.config.focus_assist.method,
                self.config.focus_assist.wnf_mode,
            )

        # 3. Disable silent background Game DVR, DWM transparency & Game Bar overlay
        previous_game_dvr: list[RegistryValueSnapshot] = []
        if self.config.disable_background_recording:
            previous_game_dvr = self.platform.configure_game_dvr()

        # 2. Pause GPU & disk-heavy background utilities without killing them
        paused_utilities: list[PausedUtilityRecord] = []
        paused_proc_names: set[str] = set()
        if self.config.pause_background_utilities:
            paused_utilities = self.platform.pause_background_utilities(processes)
            paused_proc_names = {u.process_name.strip().lower() for u in paused_utilities}

        # Close configured/heavy background apps (skipping paused utilities & streaming/voice apps)
        closed_records: list[ClosedAppRecord] = []
        closed_pids: set[int] = set()
        for app_name, app_procs, rule in self._select_apps_to_close(
            processes,
            games,
            paused_process_names=paused_proc_names,
        ):
            record = self.platform.close_application(
                app_name,
                app_procs,
                graceful_timeout=rule.graceful_timeout_seconds,
                force_kill=rule.force_kill,
                relaunch=rule.relaunch,
            )
            if record is not None:
                closed_records.append(record)
                closed_pids.update(record.closed_pids)
                logger.info(
                    "[ENTER] Closed background app: %s (%d pid(s), relaunch=%s)",
                    record.name,
                    len(record.closed_pids),
                    record.relaunch,
                )

        # 1. Boost watched game PIDs (HIGH) & live streaming co-pilot PIDs (ABOVE_NORMAL) + EcoQoS off
        boosted_pids: list[int] = []
        boosted_streaming_pids: list[int] = []
        if self.config.boost_game_priority:
            if matched_game_procs:
                boosted_pids = self.platform.boost_game_processes(matched_game_procs)
            streaming_procs = [
                p
                for p in self._detect_streaming_processes(processes)
                if p.pid not in set(boosted_pids)
            ]
            if streaming_procs:
                boosted_streaming_pids = self.platform.boost_streaming_processes(streaming_procs)

        # 4. One-shot Working Set RAM trim (skipping games, protected system apps, and streaming/voice apps)
        trimmed_count = 0
        if self.config.trim_background_ram:
            remaining_procs = [p for p in processes if p.pid not in closed_pids]
            realtime_names = self.config.protected_realtime_apps()
            skip_pids = {p.pid for p in matched_game_procs} | {
                p.pid for p in remaining_procs if p.normalized_name in realtime_names
            }
            trimmed_count = self.platform.trim_background_ram(
                remaining_procs,
                skip_pids=skip_pids,
                skip_names=self._all_watched_game_names() | realtime_names,
            )

        snapshot = SessionSnapshot(
            active=True,
            triggered_by=triggered_by,
            game_processes=list(game_processes),
            activated_at=_utc_now_iso(),
            manual=manual,
            previous_power_plan=previous_power,
            applied_power_plan=applied_power,
            previous_focus_assist=previous_focus,
            closed_apps=closed_records,
            boosted_game_pids=boosted_pids,
            boosted_streaming_pids=boosted_streaming_pids,
            paused_utilities=paused_utilities,
            previous_game_dvr=previous_game_dvr,
            trimmed_process_count=trimmed_count,
        )
        self._snapshot = snapshot
        self._active_games = list(games)
        self._exit_detected_at = None
        self.state_store.save(snapshot)
        self._set_state(SwitcherState.MANUAL_ACTIVE if manual else SwitcherState.ACTIVE)
        return snapshot

    def _revert_locked(self, *, delay_relaunch: bool = True) -> bool:
        snapshot = self._snapshot
        if snapshot is None:
            # Also check disk in case a separate CLI invocation activated Game Mode
            disk_snapshot = self.state_store.load()
            if disk_snapshot is None or not disk_snapshot.active:
                self._set_state(SwitcherState.IDLE)
                return False
            snapshot = disk_snapshot

        logger.info("[REVERT] Reverting Game Mode (was triggered by: %s)", snapshot.triggered_by)

        all_boosted_pids = list(
            dict.fromkeys([*snapshot.boosted_game_pids, *snapshot.boosted_streaming_pids])
        )
        if all_boosted_pids:
            restored_pids = self.platform.restore_game_processes(all_boosted_pids)
            if restored_pids:
                logger.info(
                    "[REVERT] Restored NORMAL priority/throttling on %d running process(es).",
                    len(restored_pids),
                )

        if snapshot.previous_game_dvr:
            ok = self.platform.restore_game_dvr(snapshot.previous_game_dvr)
            logger.info("[REVERT] GameBar/GameDVR/DWM registry restore: %s", "OK" if ok else "failed")

        if snapshot.previous_power_plan is not None:
            ok = self.platform.restore_power_plan(snapshot.previous_power_plan)
            logger.info(
                "[REVERT] Power plan restore (%s): %s",
                snapshot.previous_power_plan.name,
                "OK" if ok else "failed",
            )

        if snapshot.previous_focus_assist is not None:
            ok = self.platform.restore_focus_assist(snapshot.previous_focus_assist)
            logger.info("[REVERT] Focus Assist / DND restore: %s", "OK" if ok else "failed")

        if snapshot.paused_utilities:
            resumed = self.platform.resume_background_utilities(snapshot.paused_utilities)
            logger.info(
                "[REVERT] Resumed %d/%d paused background utilit(y/ies): %s",
                len(resumed),
                len(snapshot.paused_utilities),
                ", ".join(resumed) if resumed else "none",
            )

        apps_to_relaunch = [a for a in snapshot.closed_apps if a.relaunch]
        if apps_to_relaunch:
            if delay_relaunch and self.config.relaunch_delay_seconds > 0:
                self._sleeper(self.config.relaunch_delay_seconds)
            for record in apps_to_relaunch:
                ok = self.platform.relaunch_application(record)
                logger.info(
                    "[REVERT] Relaunch %s: %s",
                    record.name,
                    "OK" if ok else "failed",
                )

        self._snapshot = None
        self._active_games = []
        self._exit_detected_at = None
        self.state_store.clear()
        if self._state != SwitcherState.PAUSED:
            self._set_state(SwitcherState.IDLE)
        return True

    # ------------------------------------------------------------------
    # Public Controls & Poll Loop
    # ------------------------------------------------------------------
    def activate_manual(self, game_name: str | None = None) -> SessionSnapshot:
        """Manually activate Game Mode immediately (using optional named game profile)."""
        with self._lock:
            if self._snapshot is not None and self._snapshot.active:
                logger.info("[INFO] Game Mode is already active (%s).", self._snapshot.triggered_by)
                return self._snapshot

            selected_games: list[GameEntry] = []
            if game_name:
                for g in self.config.games:
                    if g.name.strip().lower() == game_name.strip().lower():
                        selected_games = [g]
                        break
                if not selected_games:
                    raise ValueError(f"Unknown game profile: {game_name!r}")

            processes = self.platform.list_processes()
            _, matched_proc_names, matched_game_procs = self._detect_running_games(processes)
            trigger = f"manual ({selected_games[0].name})" if selected_games else "manual"
            return self._activate_locked(
                triggered_by=trigger,
                games=selected_games,
                game_processes=matched_proc_names,
                matched_game_procs=matched_game_procs,
                processes=processes,
                manual=True,
            )

    def revert(self, *, delay_relaunch: bool = True) -> bool:
        """Revert active Game Mode (if active in memory or persisted on disk)."""
        with self._lock:
            return self._revert_locked(delay_relaunch=delay_relaunch)

    def pause(self) -> None:
        """Pause automatic watching (does not touch an already-active manual session)."""
        with self._lock:
            if self._state == SwitcherState.ACTIVE or self._state == SwitcherState.PENDING_REVERT:
                self._revert_locked(delay_relaunch=False)
            self._set_state(SwitcherState.PAUSED)
            logger.info("[INFO] Auto-watch paused.")

    def resume(self) -> None:
        """Resume automatic watching."""
        with self._lock:
            if self._state == SwitcherState.PAUSED:
                self._set_state(SwitcherState.IDLE)
                logger.info("[INFO] Auto-watch resumed.")

    def reload_config(self, new_config: AppConfig) -> None:
        """Hot-swap the configuration safely."""
        new_config.validate()
        with self._lock:
            self.config = new_config
            self._config_sig = self._read_config_signature()
            logger.info(
                "[INFO] Reloaded configuration (%d games, %d close_apps rules).",
                len(new_config.games),
                len(new_config.close_apps),
            )

    def toggle_game_enabled(self, game_name: str, *, persist_path: Path | None = None) -> bool | None:
        """Toggle a configured game's `enabled` state and persist config.json if available.

        Returns the new enabled boolean, or None if the game name was not found.
        """
        from game_mode.config import save_config

        with self._lock:
            target = next(
                (g for g in self.config.games if g.name.strip().lower() == game_name.strip().lower()),
                None,
            )
            if target is None:
                return None
            target.enabled = not target.enabled
            new_val = target.enabled
            target_path = persist_path or self._config_path
            if target_path is not None:
                try:
                    save_config(self.config, target_path)
                    self._config_sig = self._read_config_signature()
                except Exception as exc:
                    logger.error("[ERROR] Failed to persist game toggle to %s: %s", target_path, exc)
            logger.info("[INFO] Watched game '%s' %s.", target.name, "enabled" if new_val else "disabled")
            return new_val

    def poll_once(self, now: float | None = None) -> SwitcherState:
        """Execute a single watcher tick (including live config reload check) and return state."""
        current_time = self._clock() if now is None else now
        with self._lock:
            self._maybe_reload_config_locked()

            if self._state in {SwitcherState.PAUSED, SwitcherState.MANUAL_ACTIVE}:
                return self._state

            processes = self.platform.list_processes()
            matched_games, matched_proc_names, matched_game_procs = self._detect_running_games(
                processes
            )

            if self._state == SwitcherState.IDLE:
                if matched_games:
                    label = ", ".join(g.name for g in matched_games)
                    trigger = f"{label} ({', '.join(matched_proc_names)})"
                    logger.info("[ENTER] Detected game launch: %s", trigger)
                    self._activate_locked(
                        triggered_by=trigger,
                        games=matched_games,
                        game_processes=matched_proc_names,
                        matched_game_procs=matched_game_procs,
                        processes=processes,
                        manual=False,
                    )
                return self._state

            if self._state == SwitcherState.ACTIVE:
                if matched_games:
                    # Keep tracking currently running games & boost any newly appeared game/streaming PIDs
                    self._active_games = matched_games
                    if self._snapshot is not None:
                        self._snapshot.game_processes = list(matched_proc_names)
                    self._boost_new_active_procs_locked(matched_game_procs, processes)
                    return self._state

                # All watched games exited
                if self.config.exit_grace_seconds <= 0:
                    logger.info("[EXIT] Watched game exited; reverting immediately.")
                    self._revert_locked()
                else:
                    self._exit_detected_at = current_time
                    self._set_state(SwitcherState.PENDING_REVERT)
                    logger.info(
                        "[EXIT] Watched game exited; waiting %.1fs grace period before reverting...",
                        self.config.exit_grace_seconds,
                    )
                return self._state

            if self._state == SwitcherState.PENDING_REVERT:
                if matched_games:
                    logger.info(
                        "[ENTER] Watched game resumed during grace period (%s); staying in Game Mode.",
                        ", ".join(g.name for g in matched_games),
                    )
                    self._active_games = matched_games
                    self._exit_detected_at = None
                    self._set_state(SwitcherState.ACTIVE)
                    self._boost_new_active_procs_locked(matched_game_procs, processes)
                    return self._state

                if self._exit_detected_at is None:
                    self._exit_detected_at = current_time
                elapsed = current_time - self._exit_detected_at
                if elapsed >= self.config.exit_grace_seconds:
                    logger.info("[EXIT] Grace period elapsed (%.1fs); starting revert.", elapsed)
                    self._revert_locked()
                return self._state

            return self._state

    def run_forever(self, stop_event: threading.Event | None = None) -> None:
        """Run the polling loop until stop_event is set or KeyboardInterrupt is received."""
        event = stop_event or threading.Event()
        self.recover_if_needed()
        logger.info(
            "[INFO] Watching %d game profile(s) every %.1fs (exit grace: %.1fs)...",
            len(self.config.games),
            self.config.poll_interval_seconds,
            self.config.exit_grace_seconds,
        )
        try:
            while not event.is_set():
                try:
                    self.poll_once()
                except Exception as exc:
                    logger.exception("[ERROR] Error during watcher poll tick: %s", exc)
                event.wait(self.config.poll_interval_seconds)
        except KeyboardInterrupt:
            logger.info("[INFO] Interrupted by user.")
        finally:
            if self.config.revert_on_exit and self._snapshot is not None and self._snapshot.active:
                logger.info("[REVERT] Reverting active Game Mode before shutdown...")
                try:
                    self.revert(delay_relaunch=False)
                except Exception as exc:
                    logger.exception("[ERROR] Failed to revert during shutdown: %s", exc)
