"""OpenRGB SDK bridge with auto-launch and graceful Preview Mode fallback."""

from __future__ import annotations

import os
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .themes import RGB, scale_rgb

try:
    from openrgb import OpenRGBClient
    from openrgb.utils import RGBColor
    OPENRGB_LIB_AVAILABLE = True
except Exception:
    OpenRGBClient = None  # type: ignore
    RGBColor = None  # type: ignore
    OPENRGB_LIB_AVAILABLE = False

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def find_openrgb_executable() -> Optional[str]:
    candidates = [
        PROJECT_ROOT / "vendor" / "OpenRGB" / "OpenRGB.exe",
        Path(r"C:\Program Files\OpenRGB\OpenRGB.exe"),
        Path(r"C:\Program Files (x86)\OpenRGB\OpenRGB.exe"),
    ]
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(Path(local_app_data) / "Programs" / "OpenRGB" / "OpenRGB.exe")
    for c in candidates:
        if c.exists():
            return str(c)
    vendor_dir = PROJECT_ROOT / "vendor"
    if vendor_dir.exists():
        for match in vendor_dir.rglob("OpenRGB.exe"):
            return str(match)
    return None


def is_port_open(host: str = "127.0.0.1", port: int = 6742, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class OpenRGBBridge:
    def __init__(self, host: str = "127.0.0.1", port: int = 6742) -> None:
        self.host = host
        self.port = port
        self._lock = threading.RLock()
        self._client: Any = None
        self._connected: bool = False
        self._last_error: Optional[str] = None
        self._enabled_map: Dict[int, bool] = {}
        self._direct_ready: set[int] = set()
        self._openrgb_exe: Optional[str] = find_openrgb_executable()

    def launch_openrgb_server(self, wait_seconds: float = 8.0) -> Dict[str, Any]:
        if is_port_open(self.host, self.port):
            return {"launched": False, "already_running": True, "path": self._openrgb_exe}
        self._openrgb_exe = find_openrgb_executable()
        if not self._openrgb_exe:
            return {"launched": False, "already_running": False, "error": "OpenRGB.exe not found"}
        try:
            creationflags = 0x08000000 | 0x00000008 if os.name == "nt" else 0
            subprocess.Popen(
                [self._openrgb_exe, "--server", "--startminimized"],
                cwd=str(Path(self._openrgb_exe).parent),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )
        except Exception as exc:
            return {"launched": False, "already_running": False, "error": str(exc)}

        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            if is_port_open(self.host, self.port, timeout=0.35):
                return {"launched": True, "already_running": False, "path": self._openrgb_exe}
            time.sleep(0.35)
        return {"launched": True, "already_running": False, "path": self._openrgb_exe, "port_ready": False}

    def connect(self, auto_launch: bool = False) -> bool:
        with self._lock:
            if not OPENRGB_LIB_AVAILABLE:
                self._connected = False
                self._last_error = "openrgb-python is not installed"
                return False

            if auto_launch and not is_port_open(self.host, self.port):
                self.launch_openrgb_server(wait_seconds=6.0)

            self._disconnect_unlocked()
            try:
                self._client = OpenRGBClient(address=self.host, port=self.port, name="Lighter")
                self._connected = True
                self._last_error = None
                self._direct_ready.clear()
                for idx, dev in enumerate(self._client.devices):
                    if idx not in self._enabled_map:
                        self._enabled_map[idx] = True
                    self._try_enable_direct_mode(idx, dev)
                return True
            except Exception as exc:
                self._client = None
                self._connected = False
                self._last_error = str(exc)
                return False

    def _disconnect_unlocked(self) -> None:
        if self._client is not None:
            try:
                self._client.disconnect()
            except Exception:
                pass
        self._client = None
        self._connected = False

    def _try_enable_direct_mode(self, idx: int, dev: Any) -> None:
        try:
            modes = getattr(dev, "modes", []) or []
            for mode in modes:
                if str(getattr(mode, "name", "")).strip().lower() == "direct":
                    dev.set_mode(mode)
                    self._direct_ready.add(idx)
                    return
            for mode in modes:
                if str(getattr(mode, "name", "")).strip().lower() in ("static", "custom"):
                    dev.set_mode(mode)
                    self._direct_ready.add(idx)
                    return
        except Exception:
            pass

    def status(self) -> Dict[str, Any]:
        with self._lock:
            device_count = len(self._client.devices) if (self._connected and self._client) else 0
            return {
                "connected": self._connected,
                "preview_mode": (not self._connected) or (device_count == 0),
                "device_count": device_count,
                "host": self.host,
                "port": self.port,
                "openrgb_path": self._openrgb_exe or find_openrgb_executable(),
                "last_error": self._last_error,
            }

    def list_devices(self) -> List[Dict[str, Any]]:
        with self._lock:
            if not self._connected or not self._client:
                return []
            result: List[Dict[str, Any]] = []
            for idx, dev in enumerate(self._client.devices):
                dev_type = getattr(dev, "type", None)
                type_name = getattr(dev_type, "name", str(dev_type or "UNKNOWN")).title()
                leds = getattr(dev, "leds", []) or []
                zones = getattr(dev, "zones", []) or []
                result.append(
                    {
                        "id": idx,
                        "name": str(getattr(dev, "name", f"Device {idx}")),
                        "type": type_name,
                        "led_count": len(leds),
                        "zone_count": len(zones),
                        "enabled": self._enabled_map.get(idx, True),
                    }
                )
            return result

    def set_device_enabled(self, device_id: int, enabled: bool) -> bool:
        with self._lock:
            self._enabled_map[device_id] = bool(enabled)
            if not enabled and self._connected and self._client:
                try:
                    if 0 <= device_id < len(self._client.devices):
                        dev = self._client.devices[device_id]
                        dev.set_color(RGBColor(0, 0, 0), fast=True)
                except Exception:
                    pass
            return self._enabled_map[device_id]

    def get_enabled_map(self) -> Dict[str, bool]:
        with self._lock:
            return {str(k): v for k, v in self._enabled_map.items()}

    def load_enabled_map(self, data: Dict[str, bool]) -> None:
        with self._lock:
            for k, v in (data or {}).items():
                try:
                    self._enabled_map[int(k)] = bool(v)
                except ValueError:
                    pass

    def apply_palette(self, palette: List[RGB], brightness_pct: int = 100) -> None:
        """Apply a list of RGB colors across all enabled OpenRGB devices."""
        if not palette:
            return
        scale = max(0.0, min(1.0, brightness_pct / 100.0))
        scaled = [scale_rgb(c, scale) for c in palette]

        with self._lock:
            if not self._connected or not self._client:
                return
            try:
                devices = self._client.devices
                for idx, dev in enumerate(devices):
                    if not self._enabled_map.get(idx, True):
                        continue
                    leds = getattr(dev, "leds", []) or []
                    n_leds = len(leds)
                    if n_leds <= 1 or len(scaled) == 1:
                        c = scaled[idx % len(scaled)]
                        dev.set_color(RGBColor(c[0], c[1], c[2]), fast=True)
                    else:
                        # Distribute palette smoothly across the device's LEDs
                        led_colors = []
                        p_len = len(scaled)
                        for i in range(n_leds):
                            pos = (i / max(1, n_leds - 1)) * (p_len - 1)
                            lo = int(pos)
                            hi = min(p_len - 1, lo + 1)
                            frac = pos - lo
                            c0, c1 = scaled[lo], scaled[hi]
                            r = int(round(c0[0] + (c1[0] - c0[0]) * frac))
                            g = int(round(c0[1] + (c1[1] - c0[1]) * frac))
                            b = int(round(c0[2] + (c1[2] - c0[2]) * frac))
                            led_colors.append(RGBColor(r, g, b))
                        try:
                            dev.set_colors(led_colors, fast=True)
                        except Exception:
                            c = scaled[0]
                            dev.set_color(RGBColor(c[0], c[1], c[2]), fast=True)
            except Exception as exc:
                self._last_error = f"OpenRGB update failed: {exc}"
                self._connected = False
