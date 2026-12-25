"""Saved lighting presets persisted to state/presets.json."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from .themes import THEMES_BY_ID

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


# ------------------------------------------------------------------ v2.3: beginner-friendly display info
_MODE_LABELS = {
    "theme": "Themes",
    "ambient": "Screen Sync",
    "audio": "Audio Reactive",
    "music": "Audio Reactive",
    "telemetry": "System Telemetry",
    "system": "System Telemetry",
}

_MODE_SWATCHES = {
    "ambient": ["#00F0FF", "#FF2A85"],
    "audio": ["#7B2CBF", "#00E640"],
    "music": ["#7B2CBF", "#00E640"],
    "telemetry": ["#22C55E", "#F59E0B"],
    "system": ["#22C55E", "#F59E0B"],
}


def _pretty(v: Any) -> str:
    return str(v or "").replace("_", " ").replace("-", " ").strip().title()


def describe(preset: Dict[str, Any]) -> Dict[str, Any]:
    """Return {subtitle, swatches} for a saved look (display only, never persisted)."""
    mode = str(preset.get("mode") or "theme")
    parts: List[str] = []
    swatches: List[str] = []
    if mode == "theme":
        if preset.get("use_custom_colors") and isinstance(preset.get("custom_colors"), list):
            swatches = [str(c) for c in preset["custom_colors"] if c][:2]
            parts.append("Custom Colors")
        else:
            tid = str(preset.get("theme_id") or "")
            theme = THEMES_BY_ID.get(tid) or {}
            swatches = [str(c) for c in (theme.get("colors") or [])][:2]
            parts.append(str(theme.get("name") or _pretty(tid) or "Theme"))
        if preset.get("style"):
            parts.append(_pretty(preset.get("style")))
    else:
        parts.append(_MODE_LABELS.get(mode, _pretty(mode)))
        if mode == "ambient" and preset.get("ambient_spatial", True):
            parts.append("Spatial")
        if mode in ("audio", "music") and preset.get("audio_band_split"):
            parts.append("Band-Split")
        swatches = list(_MODE_SWATCHES.get(mode, ["#00F0FF", "#7B2CBF"]))
    if preset.get("brightness") is not None:
        try:
            parts.append(str(int(round(float(preset["brightness"])))) + "%")
        except Exception:
            pass
    while len(swatches) < 2:
        swatches.append(swatches[0] if swatches else "#94A3B8")
    return {"subtitle": " · ".join(p for p in parts if p), "swatches": swatches[:2]}


def _norm(v: Any) -> Any:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return round(float(v), 2)
    if isinstance(v, str) and v.startswith("#"):
        return v.upper()
    if isinstance(v, list):
        return [_norm(x) for x in v]
    return v


def matches_state(preset: Dict[str, Any], state: Dict[str, Any]) -> bool:
    """True when the current lighting matches this saved look (for the active highlight)."""
    try:
        keys = [k for k in PRESET_KEYS if k in preset and preset[k] is not None and k in state]
        if "mode" not in keys:
            return False
        for k in keys:
            a, b = preset[k], state.get(k)
            if k == "custom_colors":
                if not preset.get("use_custom_colors"):
                    continue
                a, b = list(a or [])[:2], list(b or [])[:2]
            if k in ("theme_id", "style") and preset.get("mode") != "theme":
                continue
            if _norm(a) != _norm(b):
                return False
        return True
    except Exception:
        return False
