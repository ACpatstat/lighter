"""Curated color themes and color math helpers for Lighter."""

from __future__ import annotations
from typing import Dict, List, Tuple

RGB = Tuple[int, int, int]


def hex_to_rgb(hex_color: str) -> RGB:
    s = hex_color.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) != 6:
        return (0, 240, 255)
    try:
        return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
    except ValueError:
        return (0, 240, 255)


def rgb_to_hex(rgb: RGB) -> str:
    r, g, b = (max(0, min(255, int(c))) for c in rgb)
    return f"#{r:02X}{g:02X}{b:02X}"


def lerp_rgb(a: RGB, b: RGB, t: float) -> RGB:
    t = max(0.0, min(1.0, float(t)))
    return (
        int(round(a[0] + (b[0] - a[0]) * t)),
        int(round(a[1] + (b[1] - a[1]) * t)),
        int(round(a[2] + (b[2] - a[2]) * t)),
    )


def scale_rgb(rgb: RGB, factor: float) -> RGB:
    f = max(0.0, min(1.0, float(factor)))
    return (
        int(round(rgb[0] * f)),
        int(round(rgb[1] * f)),
        int(round(rgb[2] * f)),
    )


def sample_palette(colors: List[RGB], t: float) -> RGB:
    """Sample smoothly along a list of RGB colors for t in [0, 1]."""
    if not colors:
        return (0, 0, 0)
    if len(colors) == 1:
        return colors[0]
    t = t % 1.0
    scaled = t * (len(colors) - 1)
    idx = int(scaled)
    frac = scaled - idx
    if idx >= len(colors) - 1:
        return colors[-1]
    return lerp_rgb(colors[idx], colors[idx + 1], frac)


THEMES: List[Dict[str, object]] = [
    {
        "id": "cyberpunk_neon",
        "name": "Cyberpunk Neon",
        "subtitle": "Hot magenta & electric cyan",
        "style": "wave",
        "colors": ["#FF2A85", "#7B2CBF", "#00F0FF"],
        "speed": 1.0,
    },
    {
        "id": "spurs_fiesta",
        "name": "Spurs Fiesta",
        "subtitle": "San Antonio teal, pink & orange",
        "style": "wave",
        "colors": ["#00B2A9", "#EF426F", "#FF8200"],
        "speed": 0.9,
    },
    {
        "id": "chivas_rojo",
        "name": "Chivas Rojo",
        "subtitle": "Guadalajara crimson, white & navy",
        "style": "breathing",
        "colors": ["#CE1126", "#F8FAFC", "#002D62"],
        "speed": 0.85,
    },
    {
        "id": "texans_steel",
        "name": "Texans Steel",
        "subtitle": "Deep steel blue & battle red",
        "style": "breathing",
        "colors": ["#0A3D62", "#C8102E"],
        "speed": 0.8,
    },
    {
        "id": "spacex_launch",
        "name": "SpaceX Night Launch",
        "subtitle": "Raptor ignition flame & orbital blue",
        "style": "gradient",
        "colors": ["#FF5A1F", "#F59E0B", "#2563EB"],
        "speed": 1.1,
    },
    {
        "id": "shoegaze_dusk",
        "name": "Shoegaze Dusk",
        "subtitle": "Dreamy violet & rose haze",
        "style": "breathing",
        "colors": ["#8B5CF6", "#F472B6", "#38BDF8"],
        "speed": 0.55,
    },
    {
        "id": "christmas_eve",
        "name": "Christmas Eve",
        "subtitle": "Deep pine green, rich crimson & warm gold",
        "style": "breathing",
        "colors": ["#0F5132", "#B91C1C", "#F59E0B"],
        "speed": 0.65,
    },
    {
        "id": "clean_white",
        "name": "Clean White",
        "subtitle": "Crisp studio daylight",
        "style": "static",
        "colors": ["#F8FAFC", "#E2E8F0"],
        "speed": 0.5,
    },
    {
        "id": "stealth_off",
        "name": "Stealth Off",
        "subtitle": "Blackout all RGB LEDs",
        "style": "static",
        "colors": ["#000000", "#000000"],
        "speed": 0.5,
    },
]

THEMES_BY_ID: Dict[str, Dict[str, object]] = {str(t["id"]): t for t in THEMES}
