"""Lighter v2.9: curated one-click Scenes (Work, Relax, Evening) + Favorite.

Every scene is a bright, cohesive two-color look at 100% brightness. None of them
use the breathing style (which dips toward 18%), so they never look dim.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

SCENES: List[Dict[str, Any]] = [
    {
        "id": "work",
        "name": "Work",
        "icon": "\U0001F4BC",
        "description": "Crisp ice blue and emerald, calm and steady. Bright and easy to focus with.",
        "swatches": ["#BFE9FF", "#00E676"],
        "settings": {
            "mode": "theme",
            "style": "static",
            "color1": "#BFE9FF",
            "color2": "#00E676",
            "use_custom_colors": True,
            "brightness": 100,
            "speed": 0.5,
        },
    },
    {
        "id": "relax",
        "name": "Relax",
        "icon": "\U0001F30A",
        "description": "Vivid teal and violet in a slow, smooth wave. Bright but calm.",
        "swatches": ["#00E5D0", "#B44CFF"],
        "settings": {
            "mode": "theme",
            "style": "wave",
            "color1": "#00E5D0",
            "color2": "#B44CFF",
            "use_custom_colors": True,
            "brightness": 100,
            "speed": 0.3,
        },
    },
    {
        "id": "evening",
        "name": "Evening",
        "icon": "\U0001F307",
        "description": "Warm amber and crimson in a slow, smooth wave. Warm and vivid, never dim.",
        "swatches": ["#FFB300", "#FF1744"],
        "settings": {
            "mode": "theme",
            "style": "wave",
            "color1": "#FFB300",
            "color2": "#FF1744",
            "use_custom_colors": True,
            "brightness": 100,
            "speed": 0.3,
        },
    },
]

SCENE_BY_ID: Dict[str, Dict[str, Any]] = {s["id"]: s for s in SCENES}
FAVORITE_ID = "favorite"


def normalize_scene(value: Any) -> Optional[str]:
    """'work' | 'scene:work' | 'Work' -> 'work'; 'favorite' -> 'favorite'; else None."""
    key = str(value or "").strip().lower()
    if key.startswith("scene:"):
        key = key[6:].strip()
    key = key.replace("-", "_").replace(" ", "_")
    if key in SCENE_BY_ID or key == FAVORITE_ID:
        return key
    return None


def _hex(v: Any) -> str:
    return str(v or "").strip().upper()


def _close(a: Any, b: Any, tol: float = 0.011) -> bool:
    try:
        return abs(float(a) - float(b)) <= tol
    except Exception:
        return False


def detect_active(state: Dict[str, Any]) -> Optional[str]:
    try:
        if state.get("mode") != "theme" or not state.get("use_custom_colors"):
            return None
        if int(state.get("brightness", -1)) != 100:
            return None
        colors = [_hex(c) for c in (state.get("custom_colors") or [])][:2]
        for s in SCENES:
            st = s["settings"]
            if colors == [_hex(st["color1"]), _hex(st["color2"])] and state.get("style") == st["style"]:
                if st["style"] == "static" or _close(state.get("speed"), st["speed"]):
                    return s["id"]
    except Exception:
        return None
    return None


def public_list(state: Optional[Dict[str, Any]] = None, favorite: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    active = detect_active(state) if state is not None else None
    out = []
    for s in SCENES:
        out.append({
            "id": s["id"],
            "value": "scene:" + s["id"],
            "name": s["name"],
            "icon": s["icon"],
            "description": s["description"],
            "swatches": list(s["swatches"]),
            "brightness": 100,
            "settings": dict(s["settings"]),
            "active": s["id"] == active,
        })
    fav = favorite or {}
    out.append({
        "id": FAVORITE_ID,
        "value": FAVORITE_ID,
        "name": "Favorite",
        "icon": "\u2B50",
        "description": "Your Favorite Look: " + str(fav.get("name") or "Christmas Eve"),
        "swatches": list(fav.get("swatches") or ["#FF1414", "#00E640"]),
        "brightness": None,
        "active": False,
    })
    return {"scenes": out, "active": active}


def apply(engine: Any, scene_id: str) -> Dict[str, Any]:
    sid = normalize_scene(scene_id)
    if sid is None or sid == FAVORITE_ID:
        raise KeyError(scene_id)
    scene = SCENE_BY_ID[sid]
    state = engine.update_settings(dict(scene["settings"]))
    return {"ok": True, "applied": sid, "name": scene["name"], "state": state}
