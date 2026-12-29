"""Lighter v3.0: Custom Scene Editor storage + bright-floor / clash checks.

Custom scenes are saved to state/custom_scenes.json (runtime user state, git-ignored).
Every custom scene is kept bright and vivid:
  * brightness has a floor of 60% (MIN_BRIGHTNESS)
  * colors whose HSV value or saturation is too low are lifted automatically
    ("Brightened to stay vivid")
  * two-color pairs are checked for muddy blends, near-identical low-contrast
    pairs and dull picks; problems produce a plain-English warning plus a
    suggested fix swatch. Warnings never block saving.

Scene ids are "custom:<hex>"; schedule / favorite references use
"scene:custom:<hex>".
"""

from __future__ import annotations

import colorsys
import json
import re
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

MIN_BRIGHTNESS = 60
MAX_SCENES = 40
MAX_NAME = 40
MIN_SAT = 0.62
MIN_VAL = 0.80
LIFTED_SAT = 0.85
LIFTED_VAL = 1.0

SWATCHES: List[Dict[str, str]] = [
    {"name": "Crimson", "hex": "#FF1744"},
    {"name": "Emerald", "hex": "#00E676"},
    {"name": "Ice Blue", "hex": "#40C4FF"},
    {"name": "Teal", "hex": "#00E5D0"},
    {"name": "Violet", "hex": "#B44CFF"},
    {"name": "Amber", "hex": "#FFB300"},
    {"name": "Magenta", "hex": "#FF2BD6"},
    {"name": "Gold", "hex": "#FFD600"},
]

HEX_RE = re.compile(r"^#?[0-9a-fA-F]{6}$")
ID_RE = re.compile(r"^[0-9a-f]{6,16}$")


# ------------------------------------------------------------------ colors
def normalize_hex(value: Any) -> str:
    s = str(value or "").strip()
    if not HEX_RE.match(s):
        raise ValueError("Colors must look like #RRGGBB, for example #FF1744")
    if not s.startswith("#"):
        s = "#" + s
    return s.upper()


def _rgb(h: str) -> Tuple[float, float, float]:
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))  # type: ignore[return-value]


def _hex(rgb: Tuple[float, float, float]) -> str:
    return "#" + "".join("%02X" % max(0, min(255, int(round(c * 255.0)))) for c in rgb)


def hsv_of(h: str) -> Tuple[float, float, float]:
    return colorsys.rgb_to_hsv(*_rgb(h))


def lift_color(value: Any) -> Tuple[str, bool]:
    """Return (bright vivid hex, was_lifted)."""
    h = normalize_hex(value)
    hue, sat, val = hsv_of(h)
    lifted = False
    if sat < MIN_SAT:
        sat = LIFTED_SAT
        lifted = True
    if val < MIN_VAL:
        val = LIFTED_VAL
        lifted = True
    if not lifted:
        return h, False
    return _hex(colorsys.hsv_to_rgb(hue, sat, val)), True


def hue_distance(a: str, b: str) -> float:
    ha = hsv_of(a)[0] * 360.0
    hb = hsv_of(b)[0] * 360.0
    d = abs(ha - hb) % 360.0
    return min(d, 360.0 - d)


def _mid_saturation(a: str, b: str) -> float:
    ra, rb = _rgb(a), _rgb(b)
    mid = tuple((x + y) / 2.0 for x, y in zip(ra, rb))
    return colorsys.rgb_to_hsv(*mid)[1]


def _rgb_distance(a: str, b: str) -> float:
    ra, rb = _rgb(a), _rgb(b)
    return sum((x - y) ** 2 for x, y in zip(ra, rb)) ** 0.5


def suggest_partner(color1: str) -> Dict[str, str]:
    """Pick a bright swatch that blends cleanly with color1 (hue gap 30-140 deg)."""
    best = None
    for sw in SWATCHES:
        d = hue_distance(color1, sw["hex"])
        if d < 25:
            continue
        mid_s = _mid_saturation(color1, sw["hex"])
        # prefer clean blends, then a lively but not opposite gap (~60-120 deg)
        score = mid_s * 2.0 - abs(d - 90.0) / 180.0
        if best is None or score > best[0]:
            best = (score, sw)
    sw = best[1] if best else SWATCHES[1]
    return {"name": sw["name"], "hex": sw["hex"], "label": "Try " + sw["name"].lower() + " instead"}


def analyze(color1: Any, color2: Any = None, brightness: Any = None) -> Dict[str, Any]:
    """Lift dull colors and check the pair. Never raises for valid hex colors."""
    raw1 = normalize_hex(color1)
    two = color2 is not None and str(color2).strip() != ""
    raw2 = normalize_hex(color2) if two else raw1
    c1, l1 = lift_color(raw1)
    c2, l2 = lift_color(raw2)
    brightened = bool(l1 or (two and l2))

    b = 100
    if brightness is not None:
        try:
            b = int(round(float(brightness)))
        except Exception:
            raise ValueError("Brightness must be a number from 60 to 100")
    b_lifted = b < MIN_BRIGHTNESS
    b = max(MIN_BRIGHTNESS, min(100, b))

    warnings: List[Dict[str, Any]] = []
    suggestion: Optional[Dict[str, str]] = None
    dull = [n for n, raw in (("first", raw1), ("second", raw2 if two else raw1)) if hsv_of(raw)[1] < 0.35 or hsv_of(raw)[2] < 0.45]
    if dull:
        warnings.append({
            "kind": "dull",
            "message": "Your " + " and ".join(dull) + " color looks dull or grayish. It was brightened to stay vivid.",
        })
    if two and c1 != c2:
        d = hue_distance(c1, c2)
        mid_s = _mid_saturation(c1, c2)
        if d >= 120.0 and mid_s < 0.20:
            warnings.append({
                "kind": "muddy",
                "message": "These two colors blend through a muddy, brownish middle. Pick colors that sit closer together on the color wheel.",
            })
            suggestion = suggest_partner(c1)
        elif d < 14.0 and _rgb_distance(c1, c2) < 0.22:
            warnings.append({
                "kind": "low_contrast",
                "message": "These two colors are almost the same, so a wave between them will hardly show. Pick a second color that stands out more.",
            })
            suggestion = suggest_partner(c1)
    if b_lifted:
        warnings.append({
            "kind": "brightness_floor",
            "message": "Brightness was raised to %d%% so your scene stays bright." % MIN_BRIGHTNESS,
        })
    return {
        "color1": c1,
        "color2": c2,
        "two_colors": two,
        "brightness": b,
        "brightened": brightened,
        "brightened_message": "Brightened to stay vivid" if brightened else "",
        "warnings": warnings,
        "clash": any(w["kind"] in ("muddy", "low_contrast") for w in warnings),
        "suggestion": suggestion,
        "original": {"color1": raw1, "color2": raw2 if two else None},
    }


# ------------------------------------------------------------------ scene helpers
def custom_id_from_ref(value: Any) -> Optional[str]:
    """'custom:abc123' | 'scene:custom:abc123' | 'CUSTOM:ABC123' -> 'abc123'; else None."""
    key = str(value or "").strip().lower()
    if key.startswith("scene:"):
        key = key[6:].strip()
    if not key.startswith("custom:"):
        return None
    cid = key[7:].strip()
    return cid if ID_RE.match(cid) else None


def scene_settings(scene: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "mode": "theme",
        "style": "wave" if scene.get("effect") == "wave" else "static",
        "color1": scene["color1"],
        "color2": scene["color2"],
        "use_custom_colors": True,
        "brightness": int(scene.get("brightness", 100)),
        "speed": float(scene.get("speed", 0.4)),
    }


def _norm_effect(value: Any) -> str:
    s = str(value or "wave").strip().lower().replace("-", " ").replace("_", " ")
    if s in ("steady", "static", "solid"):
        return "steady"
    if s in ("wave", "smooth wave", "smooth"):
        return "wave"
    raise ValueError("Effect must be Steady or Smooth Wave")


def _norm_speed(value: Any, default: float = 0.4) -> float:
    if value is None:
        return default
    try:
        v = float(value)
    except Exception:
        raise ValueError("Wave speed must be a number")
    return round(max(0.1, min(2.0, v)), 2)


def _norm_name(value: Any) -> str:
    s = " ".join(str(value or "").split())
    if not s:
        raise ValueError("Please give your scene a name")
    return s[:MAX_NAME]


class CustomSceneStore:
    def __init__(self, state_dir: Path) -> None:
        self.path = Path(state_dir) / "custom_scenes.json"
        self._lock = threading.RLock()
        self._scenes: List[Dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8-sig") or "{}")
                items = data.get("scenes") if isinstance(data, dict) else data
                out = []
                for it in items or []:
                    if not isinstance(it, dict):
                        continue
                    cid = str(it.get("id") or "").lower()
                    if not ID_RE.match(cid):
                        continue
                    try:
                        c1, _ = lift_color(it.get("color1"))
                        c2, _ = lift_color(it.get("color2") or it.get("color1"))
                        out.append({
                            "id": cid,
                            "name": _norm_name(it.get("name")),
                            "color1": c1,
                            "color2": c2,
                            "effect": _norm_effect(it.get("effect")),
                            "speed": _norm_speed(it.get("speed")),
                            "brightness": max(MIN_BRIGHTNESS, min(100, int(it.get("brightness", 100)))),
                        })
                    except Exception:
                        continue
                self._scenes = out
        except Exception:
            self._scenes = []

    def _save(self) -> None:
        payload = {"scenes": self._scenes}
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

    # -------------------------------------------------------------- queries
    def list(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(s) for s in self._scenes]

    def get(self, cid: str) -> Optional[Dict[str, Any]]:
        cid = str(cid or "").lower()
        with self._lock:
            for s in self._scenes:
                if s["id"] == cid:
                    return dict(s)
        return None

    def find_by_name(self, name: str) -> Optional[Dict[str, Any]]:
        low = str(name or "").strip().lower()
        with self._lock:
            for s in self._scenes:
                if s["name"].lower() == low:
                    return dict(s)
        return None

    def _name_taken(self, name: str, except_id: Optional[str] = None) -> bool:
        low = name.lower()
        return any(s["name"].lower() == low and s["id"] != except_id for s in self._scenes)

    # -------------------------------------------------------------- edits
    def _build(self, payload: Dict[str, Any], base: Optional[Dict[str, Any]] = None) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        base = base or {}
        name = _norm_name(payload.get("name", base.get("name")))
        c1 = payload.get("color1", base.get("color1", "#FF1744"))
        if "color2" in payload:
            c2 = payload.get("color2")
        else:
            c2 = base.get("color2", c1)
        if c2 is None or str(c2).strip() == "":
            c2 = c1
        info = analyze(c1, c2, payload.get("brightness", base.get("brightness", 100)))
        effect = _norm_effect(payload.get("effect", base.get("effect", "wave")))
        speed = _norm_speed(payload.get("speed", base.get("speed", 0.4)))
        scene = {
            "name": name,
            "color1": info["color1"],
            "color2": info["color2"] if info["two_colors"] else info["color1"],
            "effect": effect,
            "speed": speed,
            "brightness": info["brightness"],
        }
        return scene, info

    def create(self, payload: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        with self._lock:
            if len(self._scenes) >= MAX_SCENES:
                raise ValueError("You already have %d custom scenes. Delete one to add another." % MAX_SCENES)
            scene, info = self._build(payload or {})
            if self._name_taken(scene["name"]):
                raise ValueError("You already have a scene named \"" + scene["name"] + "\". Pick another name.")
            scene["id"] = uuid.uuid4().hex[:8]
            self._scenes.append(scene)
            self._save()
            return dict(scene), info

    def duplicate(self, name: str, payload: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Atomically create a uniquely named copy, preserving the suffix within MAX_NAME."""
        with self._lock:
            base = " ".join(str(name or "Scene").split()) or "Scene"
            n = 1
            while True:
                suffix = " (copy)" if n == 1 else " (copy) %d" % n
                candidate = base[: MAX_NAME - len(suffix)].rstrip() + suffix
                if not self._name_taken(candidate):
                    break
                n += 1
            return self.create(dict(payload, name=candidate))

    def update(self, cid: str, payload: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        cid = str(cid or "").lower()
        with self._lock:
            idx = next((i for i, s in enumerate(self._scenes) if s["id"] == cid), None)
            if idx is None:
                raise KeyError(cid)
            scene, info = self._build(payload or {}, self._scenes[idx])
            if self._name_taken(scene["name"], except_id=cid):
                raise ValueError("You already have a scene named \"" + scene["name"] + "\". Pick another name.")
            scene["id"] = cid
            self._scenes[idx] = scene
            self._save()
            return dict(scene), info

    def delete(self, cid: str) -> Optional[Dict[str, Any]]:
        cid = str(cid or "").lower()
        with self._lock:
            for i, s in enumerate(self._scenes):
                if s["id"] == cid:
                    gone = self._scenes.pop(i)
                    self._save()
                    return dict(gone)
        return None

    # -------------------------------------------------------------- public
    @staticmethod
    def public(scene: Dict[str, Any], active: bool = False) -> Dict[str, Any]:
        eff = "Smooth Wave" if scene.get("effect") == "wave" else "Steady"
        sw = [scene["color1"]] if scene["color1"] == scene["color2"] else [scene["color1"], scene["color2"]]
        return {
            "id": "custom:" + scene["id"],
            "custom_id": scene["id"],
            "custom": True,
            "value": "scene:custom:" + scene["id"],
            "name": scene["name"],
            "icon": "\U0001F3A8",
            "description": "Your custom scene: " + eff.lower() + ", " + str(scene.get("brightness", 100)) + "% brightness.",
            "swatches": sw,
            "color1": scene["color1"],
            "color2": scene["color2"],
            "effect": scene.get("effect", "wave"),
            "speed": scene.get("speed", 0.4),
            "brightness": int(scene.get("brightness", 100)),
            "settings": scene_settings(scene),
            "active": bool(active),
        }
