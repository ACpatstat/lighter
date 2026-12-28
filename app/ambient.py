"""Spatial Ambient Screen Sync 2.0: monitor listing + Left/Center/Right/Accent extraction."""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from .themes import RGB, lerp_rgb

try:
    import mss
    MSS_AVAILABLE = True
except Exception:  # pragma: no cover
    mss = None  # type: ignore
    MSS_AVAILABLE = False


def list_monitors() -> Dict[str, Any]:
    """List mss monitors. Index 0 = all monitors combined; 1..N = individual monitors."""
    if not MSS_AVAILABLE:
        return {"available": False, "monitors": [], "message": "mss is not installed"}
    try:
        with mss.mss() as sct:
            mons = list(sct.monitors)
    except Exception as exc:
        return {"available": False, "monitors": [], "message": f"Monitor listing failed: {exc}"}
    out: List[Dict[str, Any]] = []
    if mons:
        allm = mons[0]
        out.append({
            "index": 0,
            "width": int(allm["width"]),
            "height": int(allm["height"]),
            "left": int(allm["left"]),
            "top": int(allm["top"]),
            "primary": False,
            "label": f"All Monitors ({int(allm['width'])}x{int(allm['height'])})",
        })
    for i, m in enumerate(mons[1:], start=1):
        primary = bool(m.get("is_primary", False)) or (int(m["left"]) == 0 and int(m["top"]) == 0)
        label = f"Monitor {i} ({int(m['width'])}x{int(m['height'])}{' - Primary' if primary else ''})"
        out.append({
            "index": i,
            "width": int(m["width"]),
            "height": int(m["height"]),
            "left": int(m["left"]),
            "top": int(m["top"]),
            "primary": primary,
            "label": label,
        })
    return {"available": True, "monitors": out, "message": "ok"}


def _vibrancy(rgb: np.ndarray, boost: float) -> RGB:
    """Boost saturation and lift dim colors so dark game scenes still glow."""
    r, g, b = (float(v) / 255.0 for v in rgb)
    gray = 0.299 * r + 0.587 * g + 0.114 * b
    r = gray + (r - gray) * boost
    g = gray + (g - gray) * boost
    b = gray + (b - gray) * boost
    mx = max(r, g, b)
    if mx > 0.02:
        lift = min(1.0, max(mx, 0.35 + 0.65 * mx) / mx)
        r, g, b = r * lift, g * lift, b * lift
    return tuple(int(round(max(0.0, min(1.0, v)) * 255)) for v in (r, g, b))  # type: ignore


def _dominant(pixels: np.ndarray) -> np.ndarray:
    """Pick a representative color weighted toward saturated, bright pixels."""
    if pixels.size == 0:
        return np.zeros(3, dtype=np.float32)
    px = pixels.reshape(-1, 3).astype(np.float32)
    mx = px.max(axis=1)
    mn = px.min(axis=1)
    sat = (mx - mn) / np.maximum(mx, 1.0)
    weights = (0.15 + sat) * (0.2 + mx / 255.0)
    wsum = float(weights.sum())
    if wsum <= 0:
        return px.mean(axis=0)
    return (px * weights[:, None]).sum(axis=0) / wsum



GAME_MODE_FLOOR_ZONES: Dict[str, RGB] = {
    "left": (0, 210, 255),     # vivid electric cyan
    "center": (95, 85, 255),   # vivid electric indigo
    "right": (225, 35, 255),   # vivid magenta
    "accent": (0, 240, 195),   # vivid aqua accent
}


def vivid_floor_frame() -> List[RGB]:
    """Cohesive 8-LED bright vivid fallback frame for Game Mode when screen grab is unavailable."""
    l, c, r = GAME_MODE_FLOOR_ZONES["left"], GAME_MODE_FLOOR_ZONES["center"], GAME_MODE_FLOOR_ZONES["right"]
    return [
        l,
        lerp_rgb(l, c, 0.35),
        lerp_rgb(l, c, 0.7),
        c,
        lerp_rgb(c, r, 0.35),
        lerp_rgb(c, r, 0.7),
        r,
        GAME_MODE_FLOOR_ZONES["accent"],
    ]


def _apply_vivid_floor(rgb: RGB, floor: RGB) -> RGB:
    """Keep dark/loading scenes rich, bright, and cohesive instead of dim or muddy."""
    mx = max(rgb) / 255.0
    mn = min(rgb) / 255.0
    sat = (mx - mn) / max(mx, 1e-4)
    if mx < 0.45:
        t = max(0.0, min(1.0, (0.45 - mx) / 0.45))
        return lerp_rgb(rgb, floor, 0.25 + 0.75 * t)
    if sat < 0.16 and mx < 0.6:
        return lerp_rgb(rgb, floor, 0.45)
    return rgb


class SpatialAmbient:
    """Captures a monitor and extracts smoothed Left / Center / Right / Accent colors."""

    ZONES = ("left", "center", "right", "accent")

    def __init__(self) -> None:
        self._prev: Dict[str, RGB] = {z: (0, 240, 255) for z in self.ZONES}
        self._prev_strips: List[RGB] = [(0, 240, 255)] * 8
        self._last_t: Optional[float] = None
        self.last_zones: Dict[str, RGB] = dict(self._prev)

    def _alpha(self, smoothing: float) -> float:
        now = time.monotonic()
        dt = 0.06 if self._last_t is None else max(0.005, min(0.5, now - self._last_t))
        self._last_t = now
        # smoothing 0.05..0.95 -> time constant ~150..250 ms baseline, scaled by the slider
        tau = 0.15 + 0.10 * max(0.0, min(1.0, (smoothing - 0.05) / 0.9))
        tau *= 0.6 + 1.2 * smoothing  # keep the user's smoothing slider meaningful
        return 1.0 - float(np.exp(-dt / max(0.05, tau)))

    def capture(self, sct: Any, monitor_index: int, vibrancy: float, smoothing: float, vivid_floor: bool = False) -> Optional[Dict[str, Any]]:
        if sct is None:
            return None
        try:
            mons = sct.monitors
            idx = int(monitor_index)
            if idx < 0 or idx >= len(mons):
                idx = 1 if len(mons) > 1 else 0
            if idx == 0 and len(mons) > 1:
                # "0 = all/primary": prefer the primary monitor for spatial zones so
                # side monitors (chat, browser) don't wash out the game colors.
                idx = next((i for i, m in enumerate(mons[1:], start=1)
                            if m.get("is_primary") or (int(m["left"]) == 0 and int(m["top"]) == 0)), 1)
            raw = sct.grab(mons[idx])
            arr = np.asarray(raw, dtype=np.uint8)
            step_y = max(1, arr.shape[0] // 36)
            step_x = max(1, arr.shape[1] // 64)
            small = arr[::step_y, ::step_x, :3][:, :, ::-1]  # BGRA -> RGB
        except Exception:
            return None

        w = small.shape[1]
        thirds = [small[:, : w // 3], small[:, w // 3: 2 * w // 3], small[:, 2 * w // 3:]]
        alpha = self._alpha(smoothing)
        zones: Dict[str, RGB] = {}
        for name, part in zip(("left", "center", "right"), thirds):
            target = _vibrancy(_dominant(part), vibrancy)
            if vivid_floor:
                target = _apply_vivid_floor(target, GAME_MODE_FLOOR_ZONES[name])
            zones[name] = lerp_rgb(self._prev[name], target, alpha)
            self._prev[name] = zones[name]
        accent_target = _vibrancy(_dominant(small), min(2.5, vibrancy * 1.1))
        if vivid_floor:
            accent_target = _apply_vivid_floor(accent_target, GAME_MODE_FLOOR_ZONES["accent"])
        zones["accent"] = lerp_rgb(self._prev["accent"], accent_target, alpha)
        self._prev["accent"] = zones["accent"]

        floor_strip = vivid_floor_frame()
        strips: List[RGB] = []
        for i, part in enumerate(np.array_split(small, 8, axis=1)):
            target = _vibrancy(_dominant(part), vibrancy)
            if vivid_floor:
                target = _apply_vivid_floor(target, floor_strip[i])
            blended = lerp_rgb(self._prev_strips[i], target, alpha)
            self._prev_strips[i] = blended
            strips.append(blended)

        self.last_zones = dict(zones)
        return {"zones": zones, "strips": strips, "monitor": idx}


def device_zone_palette(device: Dict[str, Any], zones: Dict[str, RGB], order_hint: int = 0) -> List[RGB]:
    """Map one RGB device onto spatial screen zones."""
    text = (str(device.get("type", "")) + " " + str(device.get("name", ""))).lower()
    left, center, right, accent = zones["left"], zones["center"], zones["right"], zones["accent"]
    if "keyboard" in text:
        return [left, lerp_rgb(left, center, 0.5), center, lerp_rgb(center, right, 0.5), right]
    if "mouse" in text or "gamepad" in text:
        return [right, lerp_rgb(right, accent, 0.4)]
    if "headset" in text:
        return [accent]
    if "gpu" in text:
        return [center, lerp_rgb(center, accent, 0.35)]
    if "motherboard" in text:
        return [left, center, right]
    if "dram" in text or "memory" in text:
        return [center]
    if "monitor" in text:
        return [left, center, right]
    if "cooler" in text or "kraken" in text:
        return [accent, center]
    if "ledstrip" in text or "nzxt" in text or "strip" in text:
        return [left, accent, right]
    cycle = [left, center, right]
    return [cycle[order_hint % 3]]
