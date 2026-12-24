"""Saved lighting presets persisted to state/presets.json."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

PRESET_KEYS = (
    "mode", "theme_id", "style", "custom_colors", "use_custom_colors", "brightness", "speed",
    "ambient_smoothing", "ambient_saturation", "ambient_monitor", "ambient_vibrancy", "ambient_spatial",
    "audio_device", "audio_sensitivity", "audio_band_split",
)


class PresetStore:
    def __init__(self, state_dir: Path) -> None:
        self.path = Path(state_dir) / "presets.json"
        self._lock = threading.RLock()
        self._presets: Dict[str, Dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._presets = {str(k): v for k, v in data.items() if isinstance(v, dict)}
        except Exception:
            self._presets = {}

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self._presets, indent=2), encoding="utf-8")
        except Exception:
            pass

    def list(self) -> Dict[str, Any]:
        with self._lock:
            return {"presets": [{"name": k, **v} for k, v in self._presets.items()]}

    def save_from_state(self, name: str, state: Dict[str, Any]) -> Dict[str, Any]:
        name = (name or "").strip()[:40]
        if not name:
            raise ValueError("Preset name is required")
        snap = {k: state.get(k) for k in PRESET_KEYS if k in state}
        snap["saved_at"] = time.strftime("%Y-%m-%d %I:%M %p")
        with self._lock:
            self._presets[name] = snap
            self._save()
        return {"name": name, **snap}

    def get(self, name: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            p = self._presets.get(name)
            return dict(p) if p else None

    def delete(self, name: str) -> bool:
        with self._lock:
            if name in self._presets:
                del self._presets[name]
                self._save()
                return True
            return False

    @staticmethod
    def to_settings(preset: Dict[str, Any]) -> Dict[str, Any]:
        out = {k: preset[k] for k in PRESET_KEYS if k in preset and preset[k] is not None}
        colors = out.pop("custom_colors", None)
        if out.get("use_custom_colors") and isinstance(colors, list) and len(colors) >= 2:
            out["color1"], out["color2"] = str(colors[0]), str(colors[1])
        return out
