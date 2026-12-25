"""Lighter v2.2 built-in one-click Quick Presets (Focus, Gaming, Warm Night, Movie, Off)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

QUICK_PRESETS: List[Dict[str, Any]] = [
    {
        "id": "focus",
        "name": "Focus",
        "icon": "\U0001F4D6",
        "description": "Clean soft white, steady and calm. Great for coding and reading.",
        "swatches": ["#F4F7FF", "#DCE8FF"],
        "settings": {
            "mode": "theme",
            "style": "static",
            "color1": "#F4F7FF",
            "color2": "#DCE8FF",
            "use_custom_colors": True,
            "brightness": 70,
        },
    },
    {
        "id": "gaming",
        "name": "Gaming",
        "icon": "\U0001F3AE",
        "description": "Spatial Screen Sync follows your game colors across your lights, vivid and bright.",
        "swatches": ["#FF2A85", "#7B2CBF", "#00F0FF"],
        "settings": {
            "mode": "ambient",
            "ambient_spatial": True,
            "ambient_vibrancy": 1.7,
            "ambient_smoothing": 0.35,
            "brightness": 100,
        },
    },
    {
        "id": "warm_night",
        "name": "Warm Night / Dim",
        "icon": "\U0001F56F\uFE0F",
        "description": "Warm amber candlelight, slowly breathing and dim. Easy on the eyes at night.",
        "swatches": ["#FF8A3D", "#FFB36B"],
        "settings": {
            "mode": "theme",
            "style": "breathing",
            "color1": "#FF8A3D",
            "color2": "#FFB36B",
            "use_custom_colors": True,
            "speed": 0.25,
            "brightness": 25,
        },
    },
    {
        "id": "movie",
        "name": "Movie",
        "icon": "\U0001F3AC",
        "description": "Smooth, gentle Screen Sync at a lower brightness, so the room follows the movie.",
        "swatches": ["#1E293B", "#475569", "#94A3B8"],
        "settings": {
            "mode": "ambient",
            "ambient_spatial": True,
            "ambient_vibrancy": 1.3,
            "ambient_smoothing": 0.75,
            "brightness": 45,
        },
    },
    {
        "id": "off",
        "name": "Off",
        "icon": "\u23FB\uFE0F",
        "description": "Stealth Off. Turns every synced light off.",
        "swatches": ["#000000", "#111827"],
        "settings": {
            "mode": "theme",
            "theme_id": "stealth_off",
            "brightness": 0,
        },
    },
]

QUICK_BY_ID: Dict[str, Dict[str, Any]] = {p["id"]: p for p in QUICK_PRESETS}

_ALIASES = {
    "warm night": "warm_night", "warmnight": "warm_night", "night": "warm_night", "dim": "warm_night",
    "warm_night_dim": "warm_night", "warm-night": "warm_night",
    "stealth_off": "off", "stealth off": "off",
}


def normalize_id(preset_id: Any) -> Optional[str]:
    key = str(preset_id or "").strip().lower()
    if key in QUICK_BY_ID:
        return key
    return _ALIASES.get(key)


def public_list(state: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    active = detect_active(state) if state is not None else None
    out = []
    for p in QUICK_PRESETS:
        out.append({
            "id": p["id"],
            "name": p["name"],
            "icon": p["icon"],
            "description": p["description"],
            "swatches": list(p["swatches"]),
            "settings": dict(p["settings"]),
            "active": p["id"] == active,
        })
    return {"quick_presets": out, "active": active}


def _hex(v: Any) -> str:
    return str(v or "").strip().upper()


def _close(a: Any, b: Any, tol: float = 0.011) -> bool:
    try:
        return abs(float(a) - float(b)) <= tol
    except Exception:
        return False


def detect_active(state: Dict[str, Any]) -> Optional[str]:
    # Return the quick preset id that matches the current lighting state, or None.
    try:
        mode = state.get("mode")
        brightness = int(state.get("brightness", -1))
        if mode == "theme":
            if state.get("theme_id") == "stealth_off" and not state.get("use_custom_colors") and brightness == 0:
                return "off"
            if state.get("use_custom_colors"):
                colors = [_hex(c) for c in (state.get("custom_colors") or [])][:2]
                if colors == ["#F4F7FF", "#DCE8FF"] and state.get("style") == "static" and brightness == 70:
                    return "focus"
                if (colors == ["#FF8A3D", "#FFB36B"] and state.get("style") == "breathing"
                        and brightness == 25 and _close(state.get("speed"), 0.25)):
                    return "warm_night"
        elif mode == "ambient" and state.get("ambient_spatial", True):
            vib = state.get("ambient_vibrancy")
            if brightness == 100 and _close(vib, 1.7):
                return "gaming"
            if brightness == 45 and _close(vib, 1.3):
                return "movie"
    except Exception:
        return None
    return None


def apply(engine: Any, preset_id: str) -> Dict[str, Any]:
    pid = normalize_id(preset_id)
    if pid is None:
        raise KeyError(preset_id)
    preset = QUICK_BY_ID[pid]
    state = engine.update_settings(dict(preset["settings"]))
    return {"ok": True, "applied": pid, "name": preset["name"], "state": state}
