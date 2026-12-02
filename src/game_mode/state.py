"""Atomic state persistence for Game Mode crash/reboot recovery."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from game_mode.models import SessionSnapshot

logger = logging.getLogger(__name__)


class StateStore:
    """Reads and writes the active Game Mode snapshot atomically to disk."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> SessionSnapshot | None:
        """Load the persisted snapshot, returning None if missing or unreadable."""
        if not self.path.exists():
            return None
        if self.path.is_symlink():
            logger.warning("[ERROR] Refusing to read symlinked state file: %s", self.path)
            return None
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                logger.warning("State file %s did not contain a JSON object; ignoring.", self.path)
                return None
            return SessionSnapshot.from_dict(raw)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.warning("Failed to parse state file %s: %s", self.path, exc)
            return None

    def save(self, snapshot: SessionSnapshot) -> None:
        """Atomically persist the snapshot to disk with symlink checks and owner-only permissions."""
        if self.path.is_symlink():
            raise ValueError(f"Refusing to overwrite symlinked state file: {self.path}")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        if tmp_path.is_symlink():
            raise ValueError(f"Refusing to write to symlinked temporary state file: {tmp_path}")
        payload = json.dumps(snapshot.to_dict(), indent=2) + "\n"
        tmp_path.write_text(payload, encoding="utf-8")
        if os.name == "posix":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, self.path)

    def clear(self) -> None:
        """Delete the state file if it exists."""
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
