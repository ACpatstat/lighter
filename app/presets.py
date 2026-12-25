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



# ------------------------------------------------------------------ v2.5: export / import saved looks
_VALID_MODES = ("theme", "ambient", "pc_status", "audio")
_NUM_RANGES = {
    "brightness": (0, 100),
    "speed": (0.1, 3.0),
    "ambient_smoothing": (0.05, 0.95),
    "ambient_saturation": (1.0, 2.5),
    "ambient_vibrancy": (1.0, 2.5),
    "audio_sensitivity": (0.5, 3.0),
    "ambient_monitor": (0, 16),
}
_BOOL_KEYS = ("use_custom_colors", "ambient_spatial", "audio_band_split")


def _is_hex(v: Any) -> bool:
    import re
    return isinstance(v, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", v.strip()) is not None


def validate_import_look(name: Any, look: Any) -> Dict[str, Any]:
    """Validate one imported look; return a clean dict of known keys. Raise ValueError if invalid."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Every saved look needs a name")
    clean_name = name.strip()
    if len(clean_name) > 40:
        raise ValueError("Saved look name is too long (max 40 characters): " + clean_name[:40])
    if not isinstance(look, dict):
        raise ValueError("Saved look '" + clean_name + "' must be an object")
    out: Dict[str, Any] = {}
    for k in PRESET_KEYS:
        if k not in look or look[k] is None:
            continue
        v = look[k]
        if k == "mode":
            if v not in _VALID_MODES:
                raise ValueError("Saved look '" + clean_name + "' has an unknown mode: " + str(v))
            out[k] = v
        elif k == "theme_id":
            if not isinstance(v, str) or v not in THEMES_BY_ID:
                raise ValueError("Saved look '" + clean_name + "' has an unknown theme: " + str(v))
            out[k] = v
        elif k == "style":
            from .effects import STYLES
            if v not in STYLES:
                raise ValueError("Saved look '" + clean_name + "' has an unknown style: " + str(v))
            out[k] = v
        elif k == "custom_colors":
            if not isinstance(v, list) or not (1 <= len(v) <= 8) or not all(_is_hex(c) for c in v):
                raise ValueError("Saved look '" + clean_name + "' has invalid custom_colors")
            cols = [str(c).strip().upper() for c in v]
            out[k] = cols[:2] if len(cols) >= 2 else [cols[0], cols[0]]
        elif k in _BOOL_KEYS:
            if not isinstance(v, bool):
                raise ValueError("Saved look '" + clean_name + "' has a non-true/false value for " + k)
            out[k] = v
        elif k in _NUM_RANGES:
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise ValueError("Saved look '" + clean_name + "' has a non-numeric value for " + k)
            lo, hi = _NUM_RANGES[k]
            if not (lo <= float(v) <= hi):
                raise ValueError("Saved look '" + clean_name + "' has " + k + " out of range")
            out[k] = int(round(float(v))) if k in ("brightness", "ambient_monitor") else float(v)
        elif k == "audio_device":
            if isinstance(v, bool) or not isinstance(v, (str, int)):
                raise ValueError("Saved look '" + clean_name + "' has an invalid audio_device")
            out[k] = v
    # Display-only fields from GET /api/presets (subtitle, swatches, active, name) are ignored.
    if "saved_at" in look and isinstance(look["saved_at"], str):
        out["saved_at"] = look["saved_at"][:40]
    if "mode" not in out:
        out["mode"] = "theme"
    return out


def export_map(store: "PresetStore") -> Dict[str, Dict[str, Any]]:
    with store._lock:
        return {k: dict(v) for k, v in store._presets.items()}


def merge_looks(store: "PresetStore", looks: Dict[str, Dict[str, Any]]) -> None:
    with store._lock:
        for name, look in looks.items():
            store._presets[name] = dict(look)
        store._save()
