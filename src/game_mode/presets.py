"""Curated, transparent configuration presets for AutoGameMode."""

from __future__ import annotations

from copy import deepcopy

from game_mode.config import (
    DEFAULT_STREAMING_APPS,
    DEFAULT_VOICE_APPS,
    AppConfig,
)

PRESET_DESCRIPTIONS: dict[str, str] = {
    "desktop_max": (
        "Desktop Max Performance: High Performance power plan, HIGH game priority + anti-EcoQoS, "
        "Focus Assist, Game DVR & DWM transparency off, Wallpaper Engine/OneDrive paused, RAM trim on."
    ),
    "streaming_safe": (
        "Streaming Safe (OBS / TikTok LIVE Studio + Discord): Full game optimizations while protecting "
        "Discord/OBS/TikTok from closing & RAM trimming and boosting streaming apps to ABOVE_NORMAL."
    ),
    "laptop_cool": (
        "Laptop Cool Mode: Keeps High Performance power plan OFF to avoid extra CPU heat/thermal "
        "throttling, while keeping app closing, Wallpaper Engine/OneDrive pause, Game DVR off, and RAM trim ON."
    ),
}


def apply_preset(config: AppConfig, preset_name: str) -> AppConfig:
    """Return a new validated AppConfig with the named preset applied."""
    key = preset_name.strip().lower()
    if key not in PRESET_DESCRIPTIONS:
        raise ValueError(f"Unknown preset: {preset_name!r}. Choose from: {', '.join(PRESET_DESCRIPTIONS)}")

    updated = deepcopy(config)

    if key == "desktop_max":
        updated.power.enabled = True
        updated.power.target_plan = "high_performance"
        updated.focus_assist.enabled = True
        updated.boost_game_priority = True
        updated.pause_background_utilities = True
        updated.disable_background_recording = True
        updated.trim_background_ram = True
    elif key == "streaming_safe":
        updated.power.enabled = True
        updated.power.target_plan = "high_performance"
        updated.focus_assist.enabled = True
        updated.boost_game_priority = True
        updated.pause_background_utilities = True
        updated.disable_background_recording = True
        updated.trim_background_ram = True
        for app in DEFAULT_STREAMING_APPS:
            if app.lower() not in updated.normalized_streaming_apps():
                updated.streaming_apps.append(app)
        for app in DEFAULT_VOICE_APPS:
            if app.lower() not in updated.normalized_voice_apps():
                updated.voice_apps.append(app)
    elif key == "laptop_cool":
        updated.power.enabled = False
        updated.focus_assist.enabled = True
        updated.boost_game_priority = True
        updated.pause_background_utilities = True
        updated.disable_background_recording = True
        updated.trim_background_ram = True

    updated.validate()
    return updated
