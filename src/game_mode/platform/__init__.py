"""Platform backend factory."""

from __future__ import annotations

import sys

from game_mode.platform.base import PlatformBackend
from game_mode.platform.dry_run import DryRunPlatform
from game_mode.platform.windows import WindowsPlatform


def create_platform_backend(*, dry_run: bool = False) -> PlatformBackend:
    """Create the appropriate platform backend for the current OS / mode."""
    if dry_run:
        return DryRunPlatform()
    if sys.platform == "win32":
        return WindowsPlatform()
    raise RuntimeError(
        "Auto Game-Mode Profile Switcher targets Windows 10/11. "
        "Pass --dry-run (or use `game-mode simulate`) to test on Linux/macOS."
    )


__all__ = ["PlatformBackend", "WindowsPlatform", "DryRunPlatform", "create_platform_backend"]
