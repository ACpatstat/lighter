"""Background lighting engine: Themes, Ambient Screen Sync, PC Status, Audio Reactive & Alerts."""

from __future__ import annotations

import json
import math
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional

import numpy as np

from .openrgb_bridge import OpenRGBBridge
from .telemetry import TelemetryReader
from .themes import (
    RGB,
    THEMES_BY_ID,
    hex_to_rgb,
    lerp_rgb,
    rgb_to_hex,
    sample_palette,
    scale_rgb,
)

try:
    import mss
    MSS_AVAILABLE = True
except Exception:
    mss = None  # type: ignore
    MSS_AVAILABLE = False

try:
    import pyaudiowpatch as pyaudio  # type: ignore
    AUDIO_AVAILABLE = True
except Exception:
    pyaudio = None  # type: ignore
    AUDIO_AVAILABLE = False

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.json"

ALERT_COLORS: Dict[str, RGB] = {
    "critical": (255, 30, 56),
    "warning": (255, 176, 32),
    "info": (56, 189, 248),
}


class AudioEnergyMonitor:
    """Captures Windows WASAPI loopback audio energy gracefully in the background."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._energy: float = 0.0
        self._active: bool = False
        self._status_msg: str = "Ready" if AUDIO_AVAILABLE else "Install pyaudiowpatch for WASAPI loopback"
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if not AUDIO_AVAILABLE:
            self._status_msg = "pyaudiowpatch not installed"
            return
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="LighterAudio", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._active = False

    def get_energy(self) -> float:
        with self._lock:
            return self._energy

    def status(self) -> Dict[str, Any]:
        return {
            "available": AUDIO_AVAILABLE,
            "active": self._active,
            "energy": round(self.get_energy(), 3),
            "message": self._status_msg,
        }

    def _run(self) -> None:
        p = None
        stream = None
        try:
            p = pyaudio.PyAudio()
            wasapi_info = p.get_host_api_info_by_type(pyaudio.paWASAPI)
            default_speakers = p.get_device_info_by_index(wasapi_info["defaultOutputDevice"])
            if not default_speakers.get("isLoopbackDevice", False):
                loopback = None
                for dev in p.get_loopback_device_info_generator():
                    if default_speakers["name"] in dev["name"]:
                        loopback = dev
                        break
                if loopback is None:
                    self._status_msg = "No WASAPI loopback device found"
                    return
                default_speakers = loopback

            channels = max(1, int(default_speakers.get("maxInputChannels", 2)))
            rate = int(default_speakers.get("defaultSampleRate", 48000))
            chunk = 1024
            stream = p.open(
                format=pyaudio.paInt16,
                channels=channels,
                rate=rate,
                frames_per_buffer=chunk,
                input=True,
                input_device_index=int(default_speakers["index"]),
            )
            self._active = True
            self._status_msg = f"Listening to {default_speakers['name']}"

            smooth = 0.0
            while not self._stop_event.is_set():
                data = stream.read(chunk, exception_on_overflow=False)
                samples = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
                if samples.size == 0:
                    continue
                rms = float(np.sqrt(np.mean(samples * samples)))
                # Normalize typical desktop music loudness into 0..1
                level = min(1.0, rms * 5.5)
                smooth = smooth * 0.65 + level * 0.35
                with self._lock:
                    self._energy = smooth
        except Exception as exc:
            self._active = False
            self._status_msg = f"Audio unavailable: {exc}"
        finally:
            self._active = False
            try:
                if stream is not None:
                    stream.stop_stream()
                    stream.close()
            except Exception:
                pass
            try:
                if p is not None:
                    p.terminate()
            except Exception:
                pass


class LightingEngine:
    def __init__(self, bridge: OpenRGBBridge, telemetry: TelemetryReader) -> None:
        self.bridge = bridge
        self.telemetry = telemetry
        self.audio = AudioEnergyMonitor()

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        # Core settings
        self.mode: str = "theme"  # theme | ambient | pc_status | audio
        self.theme_id: str = "cyberpunk_neon"
        self.style: str = "wave"  # static | breathing | wave | gradient
        self.custom_colors: List[str] = ["#FF2A85", "#00F0FF"]
        self.use_custom_colors: bool = False
        self.brightness: int = 85
        self.speed: float = 1.0
        self.ambient_smoothing: float = 0.35
        self.ambient_saturation: float = 1.45

        # Live runtime state
        self._preview_colors: List[str] = ["#FF2A85"] * 8
        self._ambient_prev: List[RGB] = [(0, 240, 255)] * 8

        # Alert override state
        self._alert_until: float = 0.0
        self._alert_level: str = "info"
        self._alert_message: str = ""
        self._alert_log: Deque[Dict[str, Any]] = deque(maxlen=25)

        self._load_config()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="LighterEngine", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self.audio.stop()

    def _load_config(self) -> None:
        if not CONFIG_PATH.exists():
            return
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            self.mode = str(data.get("mode", self.mode))
            self.theme_id = str(data.get("theme_id", self.theme_id))
            self.style = str(data.get("style", self.style))
            if isinstance(data.get("custom_colors"), list) and len(data["custom_colors"]) >= 2:
                self.custom_colors = [str(c) for c in data["custom_colors"][:2]]
            self.use_custom_colors = bool(data.get("use_custom_colors", self.use_custom_colors))
            self.brightness = max(0, min(100, int(data.get("brightness", self.brightness))))
            self.speed = max(0.1, min(3.0, float(data.get("speed", self.speed))))
            self.ambient_smoothing = max(0.05, min(0.95, float(data.get("ambient_smoothing", self.ambient_smoothing))))
            self.ambient_saturation = max(1.0, min(2.5, float(data.get("ambient_saturation", self.ambient_saturation))))
            if isinstance(data.get("devices_enabled"), dict):
                self.bridge.load_enabled_map(data["devices_enabled"])
        except Exception:
            pass

    def save_config(self) -> None:
        with self._lock:
            payload = {
                "mode": self.mode,
                "theme_id": self.theme_id,
                "style": self.style,
                "custom_colors": self.custom_colors,
                "use_custom_colors": self.use_custom_colors,
                "brightness": self.brightness,
                "speed": self.speed,
                "ambient_smoothing": self.ambient_smoothing,
                "ambient_saturation": self.ambient_saturation,
                "devices_enabled": self.bridge.get_enabled_map(),
            }
        try:
            CONFIG_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except Exception:
            pass

    def update_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            if "mode" in payload and payload["mode"] in ("theme", "ambient", "pc_status", "audio"):
                self.mode = payload["mode"]
                if self.mode == "audio":
                    self.audio.start()
                else:
                    self.audio.stop()

            if "theme_id" in payload and payload["theme_id"] in THEMES_BY_ID:
                self.theme_id = payload["theme_id"]
                self.use_custom_colors = False
                theme = THEMES_BY_ID[self.theme_id]
                if "style" not in payload:
                    self.style = str(theme["style"])
                if "speed" not in payload:
                    self.speed = float(theme.get("speed", 1.0))

            if "style" in payload and payload["style"] in ("static", "breathing", "wave", "gradient"):
                self.style = payload["style"]

            if "color1" in payload or "color2" in payload:
                c1 = str(payload.get("color1", self.custom_colors[0]))
                c2 = str(payload.get("color2", self.custom_colors[1]))
                self.custom_colors = [c1, c2]
                self.use_custom_colors = True

            if "use_custom_colors" in payload:
                self.use_custom_colors = bool(payload["use_custom_colors"])

            if "brightness" in payload:
                self.brightness = max(0, min(100, int(payload["brightness"])))

            if "speed" in payload:
                self.speed = max(0.1, min(3.0, float(payload["speed"])))

            if "ambient_smoothing" in payload:
                self.ambient_smoothing = max(0.05, min(0.95, float(payload["ambient_smoothing"])))

            if "ambient_saturation" in payload:
                self.ambient_saturation = max(1.0, min(2.5, float(payload["ambient_saturation"])))

        self.save_config()
        return self.get_state()

    def trigger_alert(self, level: str = "info", message: str = "Alert triggered", duration: float = 6.0) -> Dict[str, Any]:
        lvl = level.strip().lower()
        if lvl not in ALERT_COLORS:
            lvl = "info"
        dur = max(1.0, min(60.0, float(duration)))
        entry = {
            "level": lvl,
            "message": str(message or f"{lvl.title()} alert"),
            "duration": dur,
            "timestamp": time.strftime("%I:%M:%S %p"),
            "epoch": time.time(),
        }
        with self._lock:
            self._alert_level = lvl
            self._alert_message = entry["message"]
            self._alert_until = time.monotonic() + dur
            self._alert_log.appendleft(entry)
        return entry

    def get_alerts(self) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._alert_log)

    def get_state(self) -> Dict[str, Any]:
        with self._lock:
            alert_remaining = max(0.0, self._alert_until - time.monotonic())
            return {
                "mode": self.mode,
                "theme_id": self.theme_id,
                "style": self.style,
                "custom_colors": list(self.custom_colors),
                "use_custom_colors": self.use_custom_colors,
                "brightness": self.brightness,
                "speed": self.speed,
                "ambient_smoothing": self.ambient_smoothing,
                "ambient_saturation": self.ambient_saturation,
                "preview_colors": list(self._preview_colors),
                "alert_active": alert_remaining > 0.0,
                "alert_level": self._alert_level if alert_remaining > 0.0 else None,
                "alert_message": self._alert_message if alert_remaining > 0.0 else None,
                "alert_remaining_s": round(alert_remaining, 1),
                "alerts": list(self._alert_log),
                "openrgb": self.bridge.status(),
                "devices": self.bridge.list_devices(),
                "telemetry": self.telemetry.read(),
                "audio": self.audio.status(),
                "ambient_available": MSS_AVAILABLE,
            }

    def _active_palette_rgb(self) -> List[RGB]:
        if self.use_custom_colors:
            return [hex_to_rgb(c) for c in self.custom_colors]
        theme = THEMES_BY_ID.get(self.theme_id)
        if not theme:
            return [(0, 240, 255), (255, 42, 133)]
        return [hex_to_rgb(str(c)) for c in theme["colors"]]  # type: ignore

    def _compute_theme_frame(self, t: float) -> List[RGB]:
        colors = self._active_palette_rgb()
        n = 8
        if self.style == "static":
            return [sample_palette(colors, i / (n - 1)) for i in range(n)]
        if self.style == "gradient":
            return [sample_palette(colors, i / (n - 1)) for i in range(n)]
        if self.style == "breathing":
            # Smooth sine pulse between 18% and 100%, gently drifting across palette
            pulse = 0.18 + 0.82 * (0.5 + 0.5 * math.sin(t * self.speed * 2.2))
            shift = (t * self.speed * 0.08) % 1.0
            return [scale_rgb(sample_palette(colors, (i / (n - 1) + shift) % 1.0), pulse) for i in range(n)]
        # wave
        cycle = colors + [colors[0]]
        shift = (t * self.speed * 0.32) % 1.0
        return [sample_palette(cycle, (i / n + shift) % 1.0) for i in range(n)]

    def _boost_saturation(self, rgb: RGB, boost: float) -> RGB:
        r, g, b = rgb[0] / 255.0, rgb[1] / 255.0, rgb[2] / 255.0
        gray = 0.299 * r + 0.587 * g + 0.114 * b
        r = max(0.0, min(1.0, gray + (r - gray) * boost))
        g = max(0.0, min(1.0, gray + (g - gray) * boost))
        b = max(0.0, min(1.0, gray + (b - gray) * boost))
        return (int(r * 255), int(g * 255), int(b * 255))

    def _compute_ambient_frame(self, sct: Any) -> List[RGB]:
        if sct is None:
            return self._compute_theme_frame(time.monotonic())
        try:
            monitor = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            raw = sct.grab(monitor)
            arr = np.asarray(raw, dtype=np.uint8)
            # BGRA -> RGB and downsample fast via slicing
            step_y = max(1, arr.shape[0] // 27)
            step_x = max(1, arr.shape[1] // 48)
            small = arr[::step_y, ::step_x, :3][:, :, ::-1]  # RGB

            # Divide horizontally into 8 zones so keyboard left->right mirrors screen!
            zones = np.array_split(small, 8, axis=1)
            result: List[RGB] = []
            alpha = 1.0 - self.ambient_smoothing  # higher smoothing -> slower transition
            for idx, zone in enumerate(zones):
                mean_rgb = zone.mean(axis=(0, 1))
                boosted = self._boost_saturation(
                    (int(mean_rgb[0]), int(mean_rgb[1]), int(mean_rgb[2])),
                    self.ambient_saturation,
                )
                prev = self._ambient_prev[idx]
                blended = lerp_rgb(prev, boosted, alpha)
                self._ambient_prev[idx] = blended
                result.append(blended)
            return result
        except Exception:
            return list(self._ambient_prev)

    def _compute_pc_status_frame(self, t: float) -> List[RGB]:
        tel = self.telemetry.read()
        heat = float(tel.get("heat_score", 0.15))
        base = self.telemetry.heat_to_rgb(heat)
        accent = self.telemetry.heat_to_rgb(min(1.0, heat + 0.12))
        pulse = 0.78 + 0.22 * (0.5 + 0.5 * math.sin(t * (1.5 + heat * 3.0)))
        out: List[RGB] = []
        for i in range(8):
            mix = 0.5 + 0.5 * math.sin(t * 1.8 + i * 0.55)
            out.append(scale_rgb(lerp_rgb(base, accent, mix), pulse))
        return out

    def _compute_audio_frame(self, t: float) -> List[RGB]:
        colors = self._active_palette_rgb()
        energy = self.audio.get_energy()
        # Keep a gentle floor so the desk never goes pitch black between songs
        level = 0.16 + 0.84 * energy
        shift = (t * (0.18 + energy * 0.9)) % 1.0
        cycle = colors + [colors[0]]
        return [
            scale_rgb(sample_palette(cycle, (i / 8.0 + shift) % 1.0), level)
            for i in range(8)
        ]

    def _loop(self) -> None:
        sct = None
        if MSS_AVAILABLE:
            try:
                sct = mss.mss()
            except Exception:
                sct = None

        try:
            while not self._stop_event.is_set():
                t0 = time.monotonic()
                with self._lock:
                    mode = self.mode
                    brightness = self.brightness
                    alert_active = t0 < self._alert_until
                    alert_level = self._alert_level

                if alert_active:
                    base = ALERT_COLORS.get(alert_level, (56, 189, 248))
                    # Crisp 2.5 Hz alert pulse
                    flash = 0.12 + 0.88 * (0.5 + 0.5 * math.sin(t0 * 15.0))
                    frame = [scale_rgb(base, flash)] * 8
                    eff_brightness = max(brightness, 90)
                elif mode == "ambient":
                    frame = self._compute_ambient_frame(sct)
                    eff_brightness = brightness
                elif mode == "pc_status":
                    frame = self._compute_pc_status_frame(t0)
                    eff_brightness = brightness
                elif mode == "audio":
                    frame = self._compute_audio_frame(t0)
                    eff_brightness = brightness
                else:
                    frame = self._compute_theme_frame(t0)
                    eff_brightness = brightness

                # Update preview colors (reflecting brightness so UI matches hardware)
                b_scale = max(0.0, min(1.0, eff_brightness / 100.0))
                preview = [rgb_to_hex(scale_rgb(c, b_scale)) for c in frame]
                with self._lock:
                    self._preview_colors = preview

                self.bridge.apply_palette(frame, brightness_pct=eff_brightness)

                # ~16 FPS (60 ms frame budget)
                elapsed = time.monotonic() - t0
                sleep_s = max(0.015, 0.060 - elapsed)
                self._stop_event.wait(sleep_s)
        finally:
            if sct is not None:
                try:
                    sct.close()
                except Exception:
                    pass
