"""Lighter v2.5: starred Favorite Look, persisted to state/favorite.json.

The default favorite (nothing starred, or the starred look was deleted) is Alan's
bright, smooth crimson-and-emerald Christmas Eve wave:
theme christmas_eve, #FF1414 / #00E640, wave, 100% brightness, speed 0.45.

Kept in its own file so state/presets.json stays a plain {name: look} map for
existing readers and smoke tests.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Dict, Optional

DEFAULT_FAVORITE_NAME = "Christmas Eve"
DEFAULT_FAVORITE_SETTINGS: Dict[str, Any] = {
    "mode": "theme",
    "theme_id": "christmas_eve",
    "use_custom_colors": False,
    "style": "wave",
    "brightness": 100,
    "speed": 0.45,
}
DEFAULT_FAVORITE_SWATCHES = ["#FF1414", "#00E640"]


class FavoriteStore:
    def __init__(self, state_dir: Path) -> None:
        self.path = Path(state_dir) / "favorite.json"
        self._lock = threading.RLock()
        self._preset: Optional[str] = None
        self._load()

    def _load(self) -> None:
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    p = data.get("preset")
                    self._preset = str(p).strip() if isinstance(p, str) and p.strip() else None
                elif isinstance(data, str) and data.strip():
                    self._preset = data.strip()
        except Exception:
            self._preset = None

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({"preset": self._preset}, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except Exception:
            try:
                self.path.write_text(json.dumps({"preset": self._preset}, indent=2), encoding="utf-8")
            except Exception:
                pass

    def get(self) -> Optional[str]:
        with self._lock:
            return self._preset

    def set(self, name: Optional[str]) -> Optional[str]:
        with self._lock:
            self._preset = str(name).strip() if isinstance(name, str) and name.strip() else None
            self._save()
            return self._preset

    def clear_if(self, name: str) -> bool:
        """Forget the star when the starred look is deleted (case-insensitive)."""
        with self._lock:
            if self._preset and self._preset.lower() == str(name or "").lower():
                self._preset = None
                self._save()
                return True
            return False
