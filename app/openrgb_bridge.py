"""OpenRGB SDK bridge with auto-launch, device-stabilization wait, Direct mode,
per-device fault isolation, auto-reconnect and safe update rate."""

from __future__ import annotations

import json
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

# Rate limiting: animated frames are capped at ~20 FPS; identical (static) frames
# are re-sent at most once per STATIC_REFRESH_S so hardware stays in sync
# without flooding OpenRGB's SDK server.
MIN_FRAME_INTERVAL_S = 0.05
STATIC_REFRESH_S = 1.0
DIRECT_REASSERT_S = 30.0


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


def suppress_openrgb_dialogs() -> None:
    """Make sure OpenRGB's settings silence startup dialogs and keep it alive minimized."""
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return
    cfg_dir = Path(appdata) / "OpenRGB"
    cfg_path = cfg_dir / "OpenRGB.json"
    wanted = {
        "disable_admin_warning": True,
        "disable_i2c_warning": True,
        "minimize_on_close": True,
        "start_minimized": True,
    }
    try:
        data: Dict[str, Any] = {}
        if cfg_path.exists():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8-sig") or "{}")
            except Exception:
                data = {}
        if not isinstance(data, dict):
            data = {}

        def find_section(obj: Any, key: str) -> Optional[Dict[str, Any]]:
            if isinstance(obj, dict):
                if key in obj and isinstance(obj.get(key), bool):
                    return obj
                for v in obj.values():
                    hit = find_section(v, key)
                    if hit is not None:
                        return hit
            return None

        changed = False
        for k, v in wanted.items():
            holder = find_section(data, k)
            if holder is not None:
                if holder[k] is not v:
                    holder[k] = v
                    changed = True
            else:
                ui = data.get("UserInterface")
                if not isinstance(ui, dict):
                    ui = {}
                    data["UserInterface"] = ui
                ui[k] = v
                changed = True
        if changed or not cfg_path.exists():
            cfg_dir.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(json.dumps(data, indent=4), encoding="utf-8")
    except Exception:
        pass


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
        self._device_errors: Dict[int, str] = {}
        self._openrgb_exe: Optional[str] = find_openrgb_executable()
        self._last_frame_sig: Optional[Tuple[Any, ...]] = None
        self._last_send_t: float = 0.0
        self._last_direct_t: float = 0.0
        self._devices_updated: int = 0
        self._watchdog_stop = threading.Event()
        self._watchdog: Optional[threading.Thread] = None
        # v2.6: per-device brightness/mute overrides (DeviceControlStore), keyed by device name
        self.device_controls: Any = None

    # ------------------------------------------------------------------ launch
    def launch_openrgb_server(self, wait_seconds: float = 10.0) -> Dict[str, Any]:
        if is_port_open(self.host, self.port):
            return {"launched": False, "already_running": True, "path": self._openrgb_exe}
        self._openrgb_exe = find_openrgb_executable()
        if not self._openrgb_exe:
            return {"launched": False, "already_running": False, "error": "OpenRGB.exe not found"}
        suppress_openrgb_dialogs()
        try:
            creationflags = 0x08000000 | 0x00000008 if os.name == "nt" else 0  # CREATE_NO_WINDOW | DETACHED_PROCESS
            subprocess.Popen(
                [self._openrgb_exe, "--server", "--startminimized", "--noautoconnect", "--loglevel", "1"],
                cwd=str(Path(self._openrgb_exe).parent),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                creationflags=creationflags,
            )
        except Exception as exc:
            return {"launched": False, "already_running": False, "error": str(exc)}

        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            if is_port_open(self.host, self.port, timeout=0.35):
                return {"launched": True, "already_running": False, "path": self._openrgb_exe, "port_ready": True}
            time.sleep(0.35)
        return {"launched": True, "already_running": False, "path": self._openrgb_exe, "port_ready": False}

    # ----------------------------------------------------------------- connect
    def _devices_unlocked(self) -> List[Tuple[int, Any]]:
        """(original index, device) pairs, skipping slots not yet populated."""
        if not self._client:
            return []
        return [(i, d) for i, d in enumerate(getattr(self._client, "devices", []) or []) if d is not None]

    def _wait_for_devices_unlocked(self, max_wait: float = 12.0, stable_for: float = 2.0) -> int:
        """Poll until the device list stops growing for stable_for seconds (detection takes ~7 s)."""
        start = time.monotonic()
        last_count = -1
        last_change = start
        while True:
            try:
                self._client.update()
            except Exception:
                pass
            count = len(self._devices_unlocked())
            now = time.monotonic()
            if count != last_count:
                last_count = count
                last_change = now
            elif count > 0 and (now - last_change) >= stable_for:
                break
            if now - start >= max_wait:
                break
            time.sleep(0.4)
        return len(self._devices_unlocked())

    def connect(self, auto_launch: bool = False) -> bool:
        with self._lock:
            if not OPENRGB_LIB_AVAILABLE:
                self._connected = False
                self._last_error = "openrgb-python is not installed"
                return False

            if auto_launch and not is_port_open(self.host, self.port):
                self.launch_openrgb_server(wait_seconds=10.0)

            self._disconnect_unlocked()
            try:
                self._client = OpenRGBClient(address=self.host, port=self.port, name="Lighter")
                self._wait_for_devices_unlocked()
                self._connected = True
                self._last_error = None
                self._direct_ready.clear()
                self._device_errors.clear()
                self._last_frame_sig = None
                for idx, dev in self._devices_unlocked():
                    if idx not in self._enabled_map:
                        self._enabled_map[idx] = True
                    self._try_enable_direct_mode(idx, dev)
                self._last_direct_t = time.monotonic()
                return True
            except Exception as exc:
                self._client = None
                self._connected = False
                self._last_error = f"OpenRGB connect failed: {exc}"
                return False

    def _disconnect_unlocked(self) -> None:
        if self._client is not None:
            try:
                self._client.disconnect()
            except Exception:
                pass
        self._client = None
        self._connected = False

    def _refresh_devices_unlocked(self) -> None:
        """Pick up devices that appeared after we connected (late detection)."""
        try:
            before = {idx for idx, _ in self._devices_unlocked()}
            self._client.update()
            devices = self._devices_unlocked()
            if {idx for idx, _ in devices} != before:
                for idx, dev in devices:
                    if idx not in before:
                        self._enabled_map.setdefault(idx, True)
                        self._try_enable_direct_mode(idx, dev)
                self._last_frame_sig = None
        except Exception:
            pass

    def _try_enable_direct_mode(self, idx: int, dev: Any) -> None:
        """Put a device into Direct mode (fallback Static/Custom) so it leaves hardware rainbow."""
        try:
            modes = list(getattr(dev, "modes", []) or [])
            chosen = None
            for wanted in ("direct", "static", "custom"):
                for mode in modes:
                    if str(getattr(mode, "name", "")).strip().lower() == wanted:
                        chosen = mode
                        break
                if chosen is not None:
                    break
            if chosen is None:
                return
            active = getattr(dev, "active_mode", None)
            if active is not None and getattr(chosen, "id", None) == active and idx in self._direct_ready:
                return
            dev.set_mode(chosen)
            self._direct_ready.add(idx)
        except Exception as exc:
            self._device_errors[idx] = f"mode: {exc}"

    def reapply_direct_mode(self) -> int:
        """Force every connected device back into Direct mode and resend the next frame."""
        with self._lock:
            if not self._connected or not self._client:
                return 0
            self._direct_ready.clear()
            count = 0
            for idx, dev in self._devices_unlocked():
                self._enabled_map.setdefault(idx, True)
                self._try_enable_direct_mode(idx, dev)
                count += 1
            self._last_direct_t = time.monotonic()
            self._last_frame_sig = None  # engine re-sends the active lighting on its next frame
            return count

    # ---------------------------------------------------------------- watchdog
    def start_watchdog(self) -> None:
        if self._watchdog and self._watchdog.is_alive():
            return
        self._watchdog_stop.clear()
        self._watchdog = threading.Thread(target=self._watchdog_loop, name="LighterOpenRGBWatchdog", daemon=True)
        self._watchdog.start()

    def stop_watchdog(self) -> None:
        self._watchdog_stop.set()

    def _watchdog_loop(self) -> None:
        tick = 0
        while not self._watchdog_stop.wait(2.0):
            tick += 1
            try:
                with self._lock:
                    healthy = self._connected and self._client is not None and is_port_open(self.host, self.port, 0.4)
                    if healthy:
                        if tick % 3 == 0:
                            self._refresh_devices_unlocked()
                        continue
                    self._connected = False
                # Reconnect outside nothing: connect() takes the lock itself.
                self.connect(auto_launch=True)
            except Exception as exc:
                self._last_error = f"watchdog: {exc}"

    # ------------------------------------------------------------------ status
    def status(self) -> Dict[str, Any]:
        with self._lock:
            device_count = len(self._devices_unlocked()) if self._connected else 0
            return {
                "connected": self._connected,
                "preview_mode": (not self._connected) or (device_count == 0),
                "device_count": device_count,
                "devices_updated": self._devices_updated,
                "host": self.host,
                "port": self.port,
                "openrgb_path": self._openrgb_exe or find_openrgb_executable(),
                "last_error": self._last_error,
                "device_errors": {str(k): v for k, v in self._device_errors.items()},
            }

    def list_devices(self) -> List[Dict[str, Any]]:
        with self._lock:
            if not self._connected or not self._client:
                return []
            result: List[Dict[str, Any]] = []
            for idx, dev in self._devices_unlocked():
                dev_type = getattr(dev, "type", None)
                type_name = getattr(dev_type, "name", str(dev_type or "UNKNOWN")).title()
                leds = getattr(dev, "leds", []) or []
                zones = getattr(dev, "zones", []) or []
                modes = getattr(dev, "modes", []) or []
                active = getattr(dev, "active_mode", None)
                active_name = None
                try:
                    if isinstance(active, int) and 0 <= active < len(modes):
                        active_name = str(getattr(modes[active], "name", ""))
                except Exception:
                    pass
                dev_name = str(getattr(dev, "name", f"Device {idx}"))
                ctl = self._control_for(dev_name)
                result.append(
                    {
                        "id": idx,
                        "name": dev_name,
                        "brightness": ctl["brightness"],
                        "muted": ctl["muted"],
                        "type": type_name,
                        "led_count": len(leds),
                        "zone_count": len(zones),
                        "enabled": self._enabled_map.get(idx, True),
                        "active_mode": active_name,
                        "direct_ready": idx in self._direct_ready,
                        "error": self._device_errors.get(idx),
                    }
                )
            return result

    def device_inventory(self) -> Dict[str, Any]:
        """Cached device list enriched with read-only hardware metadata."""
        with self._lock:
            connected = bool(self._connected and self._client)
            devices = self.list_devices()
            raw = {idx: dev for idx, dev in self._devices_unlocked()} if connected else {}
            for d in devices:
                meta = getattr(raw.get(d["id"]), "metadata", None)
                if meta is not None:
                    d["vendor"] = str(getattr(meta, "vendor", "") or "")
                    d["location"] = str(getattr(meta, "location", "") or "")
            return {"connected": connected, "devices": devices}

    def readonly_rescan(self) -> Dict[str, Any]:
        """Read OpenRGB's current device list without launching it or changing lighting modes."""
        with self._lock:
            if not OPENRGB_LIB_AVAILABLE:
                return {"connected": False, "devices": [], "error": "openrgb-python is not installed"}
            if not is_port_open(self.host, self.port, 0.5):
                return {"connected": False, "devices": [], "error": "OpenRGB is not running"}
            fresh = None
            try:
                # A separate client leaves the active lighting connection untouched if the read fails.
                fresh = OpenRGBClient(address=self.host, port=self.port, name="Lighter Check Again")
                fresh.update()
                old_devices = self._devices_unlocked() if self._connected else []
                old_ready = {}
                old_errors = {}
                for idx, dev in old_devices:
                    name = str(getattr(dev, "name", ""))
                    old_ready.setdefault(name, idx in self._direct_ready)
                    if idx in self._device_errors:
                        old_errors.setdefault(name, self._device_errors[idx])
                if self._connected and self._client:
                    self._client.update()
                else:
                    self._client = fresh
                    fresh = None
                    self._connected = True
                    self._last_error = None
                ready = set()
                errors = {}
                for idx, dev in self._devices_unlocked():
                    name = str(getattr(dev, "name", ""))
                    if name in old_ready:
                        if old_ready[name]:
                            ready.add(idx)
                    else:
                        modes = list(getattr(dev, "modes", []) or [])
                        active = getattr(dev, "active_mode", None)
                        if isinstance(active, int) and 0 <= active < len(modes):
                            if str(getattr(modes[active], "name", "")).lower() == "direct":
                                ready.add(idx)
                    if idx not in self._enabled_map:
                        self._enabled_map[idx] = True
                    if name in old_errors:
                        errors[idx] = old_errors[name]
                self._direct_ready = ready
                self._device_errors = errors
                self._last_frame_sig = None
                return self.device_inventory()
            except Exception as exc:
                out = self.device_inventory()
                out["error"] = "OpenRGB check failed: %s" % exc
                return out
            finally:
                if fresh is not None:
                    try:
                        fresh.disconnect()
                    except Exception:
                        pass

    def _control_for(self, dev_name: str) -> Dict[str, Any]:
        store = self.device_controls
        if store is None:
            return {"brightness": 100, "muted": False}
        try:
            return store.get(dev_name)
        except Exception:
            return {"brightness": 100, "muted": False}

    def _device_factor(self, dev: Any, idx: int) -> float:
        store = self.device_controls
        if store is None:
            return 1.0
        try:
            return float(store.factor(str(getattr(dev, "name", f"Device {idx}"))))
        except Exception:
            return 1.0

    def controls_changed(self) -> None:
        """Force the next engine frame to be resent (per-device brightness/mute changed)."""
        with self._lock:
            self._last_frame_sig = None

    def set_device_enabled(self, device_id: int, enabled: bool) -> bool:
        with self._lock:
            self._enabled_map[device_id] = bool(enabled)
            self._last_frame_sig = None
            if not enabled and self._connected and self._client:
                try:
                    for idx, dev in self._devices_unlocked():
                        if idx == device_id:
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

    # ------------------------------------------------------------------ colors
    def apply_palette(self, palette: List[RGB], brightness_pct: int = 100,
                      device_palettes: Optional[Dict[int, List[RGB]]] = None) -> None:
        """Apply a list of RGB colors across all enabled OpenRGB devices."""
        if not palette:
            return
        scale = max(0.0, min(1.0, brightness_pct / 100.0))
        scaled = [tuple(scale_rgb(c, scale)) for c in palette]

        with self._lock:
            if not self._connected or not self._client:
                return
            now = time.monotonic()
            devices = self._devices_unlocked()
            ctl_sig = None
            if self.device_controls is not None:
                try:
                    ctl_sig = self.device_controls.signature()
                except Exception:
                    ctl_sig = None
            sig = (tuple(scaled), len(devices), tuple(sorted(self._enabled_map.items())),
                   tuple(sorted((k, tuple(v)) for k, v in device_palettes.items())) if device_palettes else None,
                   ctl_sig)
            since = now - self._last_send_t
            if sig == self._last_frame_sig:
                if since < STATIC_REFRESH_S:
                    return
            elif since < MIN_FRAME_INTERVAL_S:
                return

            if now - self._last_direct_t >= DIRECT_REASSERT_S:
                for idx, dev in devices:
                    if self._enabled_map.get(idx, True):
                        self._try_enable_direct_mode(idx, dev)
                self._last_direct_t = now

            updated = 0
            conn_broken = False
            for idx, dev in devices:
                if not self._enabled_map.get(idx, True):
                    continue
                try:
                    leds = getattr(dev, "leds", []) or []
                    n_leds = len(leds)
                    dev_scaled = scaled
                    per_device = False
                    if device_palettes and idx in device_palettes and device_palettes[idx]:
                        dev_scaled = [tuple(scale_rgb(c, scale)) for c in device_palettes[idx]]
                        per_device = True
                    # v2.6: per-device brightness / mute (muted -> black, else scale by brightness/100)
                    dev_factor = self._device_factor(dev, idx)
                    if dev_factor < 1.0:
                        dev_scaled = [tuple(scale_rgb(c, dev_factor)) for c in dev_scaled]
                    if n_leds == 1 or len(dev_scaled) == 1:
                        c = dev_scaled[0] if per_device else dev_scaled[idx % len(dev_scaled)]
                        dev.set_color(RGBColor(c[0], c[1], c[2]), fast=True)
                    else:
                        led_colors = []
                        p_len = len(dev_scaled)
                        for i in range(n_leds):
                            pos = (i / max(1, n_leds - 1)) * (p_len - 1)
                            lo = int(pos)
                            hi = min(p_len - 1, lo + 1)
                            frac = pos - lo
                            c0, c1 = dev_scaled[lo], dev_scaled[hi]
                            r = int(round(c0[0] + (c1[0] - c0[0]) * frac))
                            g = int(round(c0[1] + (c1[1] - c0[1]) * frac))
                            b = int(round(c0[2] + (c1[2] - c0[2]) * frac))
                            led_colors.append(RGBColor(r, g, b))
                        try:
                            dev.set_colors(led_colors, fast=True)
                        except (IndexError, ValueError, AssertionError):
                            c = dev_scaled[0] if dev_factor < 1.0 else scaled[0]
                            dev.set_color(RGBColor(c[0], c[1], c[2]), fast=True)
                    updated += 1
                    self._device_errors.pop(idx, None)
                except Exception as exc:
                    # One quirky device (wireless mouse, monitor, ...) must not break the rest.
                    self._device_errors[idx] = f"update: {type(exc).__name__}: {exc}"
                    if not is_port_open(self.host, self.port, 0.3) or not getattr(getattr(self._client, "comms", None), "connected", True):
                        conn_broken = True
                        break

            self._devices_updated = updated
            self._last_send_t = now
            self._last_frame_sig = sig
            if conn_broken:
                self._last_error = "OpenRGB connection lost; watchdog will reconnect"
                self._disconnect_unlocked()
            elif updated > 0 or not devices:
                self._last_error = None
