"""Lighter v2.7: One-Click Game Mode + Back to Normal look snapshot & restore.

Game Mode activates a bright, vivid, cohesive Spatial Ambient Screen Sync look:
  mode: "ambient", ambient_spatial: True, ambient_monitor: 0,
  ambient_vibrancy: 1.8, ambient_vivid_floor: True, brightness: 100

Enabling Game Mode snapshots the current look once (double-enabling never overwrites
the real previous look). Turning Game Mode off ("Back to Normal") restores that exact
previous look, or falls back to Alan's Favorite Look (bright crimson-and-emerald
Christmas Eve wave at 100%) if no snapshot exists.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Dict, Optional

from .themes import THEMES_BY_ID

GAME_MODE_PRESET: Dict[str, Any] = {
    "mode": "ambient",
    "ambient_spatial": True,
    "ambient_monitor": 0,
    "ambient_vibrancy": 1.8,
    "ambient_vivid_floor": True,
    "brightness": 100,
}

SNAPSHOT_KEYS = (
    "mode",
    "theme_id",
    "custom_colors",
    "use_custom_colors",
    "style",
    "brightness",
    "speed",
    "ambient_spatial",
    "ambient_monitor",
    "ambient_vibrancy",
    "ambient_smoothing",
    "ambient_saturation",
    "audio_sensitivity",
    "audio_smoothing",
    "audio_band_split",
    "audio_device",
)


def snapshot_look(state: Dict[str, Any]) -> Dict[str, Any]:
    """Extract the restorable look fields from an engine state dict."""
    snap: Dict[str, Any] = {}
    for k in SNAPSHOT_KEYS:
        if k in state and state[k] is not None:
            v = state[k]
            snap[k] = list(v) if isinstance(v, list) else v
    # Also include theme alias for clarity/compatibility
    if "theme_id" in snap:
        snap["theme"] = snap["theme_id"]
    snap["ambient_vivid_floor"] = False
    return snap


def describe_look(look: Optional[Dict[str, Any]]) -> Optional[str]:
    """Short human-friendly name for a snapshotted look (for 'Restore <Name>')."""
    if not isinstance(look, dict) or not look:
        return None
    mode = str(look.get("mode") or "theme")
    if mode == "theme":
        if look.get("use_custom_colors"):
            return "Custom Colors"
        tid = str(look.get("theme_id") or look.get("theme") or "")
        theme = THEMES_BY_ID.get(tid)
        if theme:
            return str(theme.get("name") or tid)
        return tid.replace("_", " ").title() if tid else "Previous Look"
    if mode == "ambient":
        return "Screen Sync"
    if mode in ("audio", "music"):
        return "Audio Reactive"
    if mode == "pc_status":
        return "PC Status"
    return mode.replace("_", " ").title()


class GameModeStore:
    """Persists Game Mode active state + previous_look snapshot in state/game_mode.json."""

    def __init__(self, state_dir: Path) -> None:
        self.path = Path(state_dir) / "game_mode.json"
        self._lock = threading.RLock()
        self._active: bool = False
        self._previous_look: Optional[Dict[str, Any]] = None
        self._load()

    def _load(self) -> None:
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._active = bool(data.get("active", False))
                    prev = data.get("previous_look")
                    self._previous_look = dict(prev) if isinstance(prev, dict) and prev else None
        except Exception:
            self._active = False
            self._previous_look = None

    def _save(self) -> None:
        payload = {"active": self._active, "previous_look": self._previous_look}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except Exception:
            try:
                self.path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            except Exception:
                pass

    def is_active(self) -> bool:
        with self._lock:
            return bool(self._active)

    def get_previous_look(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            return dict(self._previous_look) if self._previous_look else None

    def activate(self, current_state: Dict[str, Any]) -> Dict[str, Any]:
        """Enable Game Mode, snapshotting current_state ONLY if not already active."""
        with self._lock:
            if not self._active:
                self._previous_look = snapshot_look(current_state)
            self._active = True
            self._save()
            return self.status()

    def deactivate(self) -> Optional[Dict[str, Any]]:
        """Disable Game Mode and return the snapshotted previous_look (or None)."""
        with self._lock:
            prev = dict(self._previous_look) if self._previous_look else None
            self._active = False
            self._save()
            return prev

    def clear_active(self) -> None:
        """Mark Game Mode inactive when the user manually picks another look/mode."""
        with self._lock:
            if self._active:
                self._active = False
                self._save()

    def status(self) -> Dict[str, Any]:
        with self._lock:
            prev = dict(self._previous_look) if self._previous_look else None
            return {
                "active": bool(self._active),
                "previous_look": prev,
                "previous_label": describe_look(prev),
                "preset": dict(GAME_MODE_PRESET),
            }

    def state_summary(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "active": bool(self._active),
                "previous_label": describe_look(self._previous_look),
            }
