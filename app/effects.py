"""Background lighting engine: Themes, Ambient Screen Sync, PC Status, Audio Reactive & Alerts."""

from __future__ import annotations

import json
import math
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

import numpy as np

from .ambient import SpatialAmbient, device_zone_palette, vivid_floor_frame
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
STYLES = ("static", "breathing", "wave", "gradient", "aurora", "comet")

ALERT_COLORS: Dict[str, RGB] = {
    "critical": (255, 30, 56),
    "warning": (255, 176, 32),
    "info": (56, 189, 248),
    "test": (255, 140, 0),  # amber #FF8C00 - SysWatch test flash (v2.1)
}


class AudioEnergyMonitor:
    """WASAPI loopback capture with device selection, FFT bands, beat detection and rolling AGC.

    Why this exists: the old engine used a fixed "rms * 5.5" scale, so loud music that
    arrives quiet on the loopback (low app/Windows volume, quiet masters) showed ~6%.
    This version normalizes against a rolling peak (AGC) so playing music always spans
    a full 0-100% reactive range, while silence stays near 0%.

    Capture uses callback streams: WASAPI loopback delivers no frames at all while an
    endpoint is idle, so blocking reads would hang. All loopback endpoints are opened,
    which lets "auto" follow the Windows default and fall back to whichever endpoint is
    actually playing audio.
    """

    NOISE_FLOOR = 0.0015      # RMS below this (-56 dBFS) counts as silence
    PEAK_FLOOR = 0.004        # minimum AGC reference so tiny signals are not blown up
    PEAK_TAU_S = 3.5          # rolling peak decay time constant (~3-4 s)
    DEVICE_REFRESH_S = 3.0
    SILENCE_HOLD_S = 1.5      # auto fallback only after the default has been quiet this long

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._energy: float = 0.0
        self._raw_rms: float = 0.0
        self._bands: Dict[str, float] = {"bass": 0.0, "mid": 0.0, "high": 0.0}
        self._beat: float = 0.0
        self._beat_count: int = 0
        self._active: bool = False
        self._status_msg: str = "Ready" if AUDIO_AVAILABLE else "Install pyaudiowpatch for WASAPI loopback"
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self.selection: str = "auto"        # "auto" | device index | device name
        self.sensitivity: float = 1.5       # 0.5 .. 3.0
        self._devices: List[Dict[str, Any]] = []
        self._default_index: Optional[int] = None
        self._default_name: str = ""
        self._active_index: Optional[int] = None
        self._active_name: str = ""
        self._active_reason: str = ""

    # ---------------------------------------------------------------- lifecycle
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
        with self._lock:
            self._energy = 0.0
            self._beat = 0.0
            self._bands = {"bass": 0.0, "mid": 0.0, "high": 0.0}

    def configure(self, selection: Optional[str] = None, sensitivity: Optional[float] = None) -> None:
        with self._lock:
            if selection is not None:
                sel = str(selection).strip()
                self.selection = sel if sel else "auto"
            if sensitivity is not None:
                self.sensitivity = max(0.5, min(3.0, float(sensitivity)))

    # ---------------------------------------------------------------- readouts
    def get_energy(self) -> float:
        with self._lock:
            return self._energy

    def snapshot(self) -> Dict[str, float]:
        with self._lock:
            return {
                "energy": self._energy,
                "bass": self._bands["bass"],
                "mid": self._bands["mid"],
                "high": self._bands["high"],
                "beat": self._beat,
            }

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "available": AUDIO_AVAILABLE,
                "active": self._active,
                "energy": round(self._energy, 3),
                "energy_pct": int(round(self._energy * 100)),
                "raw_rms": round(self._raw_rms, 5),
                "bass": round(self._bands["bass"], 3),
                "mid": round(self._bands["mid"], 3),
                "high": round(self._bands["high"], 3),
                "beat": round(self._beat, 3),
                "beat_count": self._beat_count,
                "selection": self.selection,
                "sensitivity": round(self.sensitivity, 2),
                "device": self._active_name,
                "device_index": self._active_index,
                "device_reason": self._active_reason,
                "default_device": self._default_name,
                "default_device_index": self._default_index,
                "message": self._status_msg,
            }

    @staticmethod
    def list_devices() -> Dict[str, Any]:
        """Enumerate WASAPI loopback endpoints and Windows' default playback loopback."""
        if not AUDIO_AVAILABLE:
            return {"available": False, "default_index": None, "default_name": "", "devices": [],
                    "message": "pyaudiowpatch not installed"}
        p = None
        try:
            p = pyaudio.PyAudio()
            default_index, default_name = AudioEnergyMonitor._default_loopback(p)
            devices = []
            for dev in p.get_loopback_device_info_generator():
                idx = int(dev["index"])
                devices.append({
                    "index": idx,
                    "name": str(dev["name"]),
                    "channels": int(dev.get("maxInputChannels", 2)),
                    "sample_rate": int(dev.get("defaultSampleRate", 48000)),
                    "is_default": idx == default_index,
                })
            return {"available": True, "default_index": default_index, "default_name": default_name,
                    "devices": devices, "message": "ok"}
        except Exception as exc:
            return {"available": True, "default_index": None, "default_name": "", "devices": [],
                    "message": f"Audio device listing failed: {exc}"}
        finally:
            try:
                if p is not None:
                    p.terminate()
            except Exception:
                pass

    def devices_info(self) -> Dict[str, Any]:
        info = self.list_devices()
        st = self.status()
        info.update({
            "selection": st["selection"],
            "active_device": st["device"],
            "active_device_index": st["device_index"],
            "active_reason": st["device_reason"],
            "listening": st["active"],
        })
        return info

    @staticmethod
    def _default_loopback(p: Any) -> tuple:
        # pyaudiowpatch helper: the loopback twin of Windows' current default playback device.
        try:
            d = p.get_default_wasapi_loopback()
            if d:
                return int(d["index"]), str(d["name"])
        except Exception:
            pass
        try:
            wasapi = p.get_host_api_info_by_type(pyaudio.paWASAPI)
            out = p.get_device_info_by_index(wasapi["defaultOutputDevice"])
            if out.get("isLoopbackDevice", False):
                return int(out["index"]), str(out["name"])
            for dev in p.get_loopback_device_info_generator():
                if out["name"] in dev["name"]:
                    return int(dev["index"]), str(dev["name"])
        except Exception:
            pass
        return None, ""

    # ---------------------------------------------------------------- capture
    def _run(self) -> None:
        p = None
        streams: Dict[int, Any] = {}
        latest: Dict[int, Any] = {}
        last_data: Dict[int, float] = {}
        latest_lock = threading.Lock()
        try:
            p = pyaudio.PyAudio()

            def make_cb(idx: int):
                def cb(in_data, frame_count, time_info, status):
                    with latest_lock:
                        latest[idx] = in_data
                        last_data[idx] = time.monotonic()
                    return (None, pyaudio.paContinue)
                return cb

            def close_all() -> None:
                for s in list(streams.values()):
                    try:
                        s.stop_stream()
                        s.close()
                    except Exception:
                        pass
                streams.clear()

            channels: Dict[int, int] = {}
            rates: Dict[int, int] = {}
            names: Dict[int, str] = {}
            last_refresh = 0.0
            default_quiet_since: Optional[float] = None
            fallback_index: Optional[int] = None

            # AGC + envelope state
            peak = self.PEAK_FLOOR
            band_peak = {"bass": self.PEAK_FLOOR, "mid": self.PEAK_FLOOR, "high": self.PEAK_FLOOR}
            env = 0.0
            band_env = {"bass": 0.0, "mid": 0.0, "high": 0.0}
            bass_hist: Deque[float] = deque(maxlen=43)  # ~1 s at 23 ms hops
            beat_env = 0.0
            last_beat_t = 0.0
            prev_t = time.monotonic()
            windows: Dict[int, Any] = {}

            while not self._stop_event.is_set():
                now = time.monotonic()

                # ---- refresh device list / reopen streams when endpoints change
                if now - last_refresh >= self.DEVICE_REFRESH_S or not streams:
                    last_refresh = now
                    try:
                        default_index, default_name = self._default_loopback(p)
                        devs = list(p.get_loopback_device_info_generator())
                    except Exception:
                        default_index, default_name, devs = None, "", []
                    current_ids = {int(d["index"]) for d in devs}
                    if current_ids != set(streams.keys()) or default_index != self._default_index:
                        close_all()
                        for d in devs:
                            idx = int(d["index"])
                            ch = max(1, int(d.get("maxInputChannels", 2)))
                            rate = int(d.get("defaultSampleRate", 48000))
                            try:
                                s = p.open(format=pyaudio.paInt16, channels=ch, rate=rate,
                                           frames_per_buffer=1024, input=True,
                                           input_device_index=idx, stream_callback=make_cb(idx))
                                streams[idx] = s
                                channels[idx] = ch
                                rates[idx] = rate
                                names[idx] = str(d["name"])
                            except Exception:
                                continue
                        with latest_lock:
                            for k in list(latest.keys()):
                                if k not in streams:
                                    latest.pop(k, None)
                                    last_data.pop(k, None)
                    with self._lock:
                        self._default_index = default_index
                        self._default_name = default_name
                        self._devices = [{"index": int(d["index"]), "name": str(d["name"])} for d in devs]
                        selection = self.selection
                        sensitivity = self.sensitivity
                    self._active = bool(streams)
                    if not streams:
                        self._status_msg = "No WASAPI loopback device could be opened"

                # ---- gather the most recent audio block per endpoint
                with latest_lock:
                    blocks = dict(latest)
                    stamps = dict(last_data)
                    latest.clear()

                mono: Dict[int, Any] = {}
                rms: Dict[int, float] = {}
                for idx in streams:
                    fresh = (now - stamps.get(idx, 0.0)) < 0.25
                    data = blocks.get(idx)
                    if not fresh or data is None:
                        rms[idx] = 0.0
                        continue
                    x = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
                    ch = channels.get(idx, 2)
                    if ch > 1 and x.size >= ch:
                        x = x[: (x.size // ch) * ch].reshape(-1, ch).mean(axis=1)
                    mono[idx] = x
                    rms[idx] = float(np.sqrt(np.mean(x * x))) if x.size else 0.0

                # ---- choose which endpoint to listen to
                chosen: Optional[int] = None
                reason = ""
                if selection != "auto":
                    for idx in streams:
                        if str(idx) == selection or names.get(idx, "") == selection:
                            chosen = idx
                            reason = "selected"
                            break
                    if chosen is None:
                        # name match ignoring the " [Loopback]" suffix differences
                        for idx in streams:
                            if selection.lower() in names.get(idx, "").lower():
                                chosen = idx
                                reason = "selected"
                                break
                    if chosen is None:
                        reason = "selected device not found; using Windows default"
                if chosen is None:
                    default_index = self._default_index
                    if default_index in streams:
                        chosen = default_index
                        if reason == "":
                            reason = "Windows default"
                    elif streams:
                        chosen = next(iter(streams))
                        reason = reason or "first available loopback"
                    # Auto fallback: default is silent but another endpoint is playing.
                    if selection == "auto" and chosen is not None:
                        if rms.get(chosen, 0.0) >= self.NOISE_FLOOR:
                            default_quiet_since = None
                            fallback_index = None
                        else:
                            if default_quiet_since is None:
                                default_quiet_since = now
                            others = [(rms.get(i, 0.0), i) for i in streams if i != chosen]
                            loud = max(others) if others else (0.0, None)
                            if fallback_index is not None and rms.get(fallback_index, 0.0) >= self.NOISE_FLOOR:
                                chosen = fallback_index
                                reason = "Windows default is silent; following the endpoint playing audio"
                            elif now - default_quiet_since >= self.SILENCE_HOLD_S and loud[0] >= self.NOISE_FLOOR:
                                fallback_index = loud[1]
                                chosen = fallback_index
                                reason = "Windows default is silent; following the endpoint playing audio"

                x = mono.get(chosen) if chosen is not None else None
                level_rms = rms.get(chosen, 0.0) if chosen is not None else 0.0

                dt = max(0.005, min(0.2, now - prev_t))
                prev_t = now

                # ---- FFT bands
                bass_raw = mid_raw = high_raw = 0.0
                if x is not None and x.size >= 64:
                    n = int(x.size)
                    win = windows.get(n)
                    if win is None:
                        win = np.hanning(n).astype(np.float32)
                        windows[n] = win
                    spec = np.abs(np.fft.rfft(x * win)) * (2.0 / max(1.0, float(np.sum(win))))
                    freqs = np.fft.rfftfreq(n, d=1.0 / float(rates.get(chosen, 48000)))

                    def band(lo: float, hi: float) -> float:
                        m = (freqs >= lo) & (freqs < hi)
                        if not np.any(m):
                            return 0.0
                        return float(np.sqrt(np.sum(spec[m] ** 2)) / math.sqrt(2.0))

                    bass_raw = band(20.0, 250.0)
                    mid_raw = band(250.0, 2000.0)
                    high_raw = band(2000.0, 12000.0)

                # ---- rolling AGC: fast rise, slow decay (~3.5 s)
                decay = math.exp(-dt / self.PEAK_TAU_S)
                drive = max(level_rms, bass_raw * 0.8)
                peak = drive if drive > peak else max(self.PEAK_FLOOR, peak * decay)

                def agc(value: float, ref: float) -> float:
                    if value < self.NOISE_FLOOR or ref <= 0.0:
                        return 0.0
                    norm = min(1.0, value / ref)
                    # sensitivity 1.5 -> exponent 0.67 (lifts musical mids); 0.5 -> 2.0 (gentler)
                    shaped = norm ** (1.0 / max(0.5, sensitivity))
                    # soft gate just above the noise floor to keep silence at 0
                    gate = min(1.0, max(0.0, (value - self.NOISE_FLOOR) / (self.NOISE_FLOOR * 2.0)))
                    return max(0.0, min(1.0, shaped * gate))

                target = agc(drive, peak)
                for key, raw in (("bass", bass_raw), ("mid", mid_raw), ("high", high_raw)):
                    bp = band_peak[key]
                    band_peak[key] = raw if raw > bp else max(self.PEAK_FLOOR, bp * decay)
                    bt = agc(raw, band_peak[key])
                    # fast attack, musical decay
                    a = 0.75 if bt > band_env[key] else 0.22
                    band_env[key] = band_env[key] + (bt - band_env[key]) * a

                a = 0.8 if target > env else 0.2
                env = env + (target - env) * a

                # ---- beat detection on bass energy
                bass_hist.append(bass_raw)
                beat_hit = False
                if len(bass_hist) >= 12 and bass_raw > self.NOISE_FLOOR:
                    avg = float(sum(bass_hist)) / len(bass_hist)
                    if bass_raw > avg * 1.35 and (now - last_beat_t) > 0.16 and band_env["bass"] > 0.25:
                        beat_hit = True
                        last_beat_t = now
                beat_env = 1.0 if beat_hit else beat_env * math.exp(-dt / 0.22)

                with self._lock:
                    self._energy = env
                    self._raw_rms = level_rms
                    self._bands = dict(band_env)
                    self._beat = beat_env
                    if beat_hit:
                        self._beat_count += 1
                    self._active_index = chosen
                    self._active_name = names.get(chosen, "") if chosen is not None else ""
                    self._active_reason = reason
                    if streams:
                        label = self._active_name.replace(" [Loopback]", "")
                        prefix = "Auto -> " if selection == "auto" else ""
                        self._status_msg = f"Listening to {prefix}{label}" if label else "Waiting for audio device"

                self._stop_event.wait(0.023)
        except Exception as exc:
            self._active = False
            self._status_msg = f"Audio unavailable: {exc}"
        finally:
            self._active = False
            try:
                for s in list(streams.values()):
                    try:
                        s.stop_stream()
                        s.close()
                    except Exception:
                        pass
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
        self.audio_device: str = "auto"
        self.audio_sensitivity: float = 1.5
        self.audio_band_split: bool = True
        self.ambient_monitor: int = 0
        self.ambient_vibrancy: float = 1.5
        self.ambient_spatial: bool = True
        self.ambient_vivid_floor: bool = False

        # Live runtime state
        self._preview_colors: List[str] = ["#FF2A85"] * 8
        self._ambient_prev: List[RGB] = [(0, 240, 255)] * 8
        self._audio_level: float = 0.12
        self._audio_bands: Dict[str, float] = {"bass": 0.0, "mid": 0.0, "high": 0.0}
        self._audio_beat: float = 0.0
        self.spatial = SpatialAmbient()
        self._spatial_zones: Dict[str, str] = {}
        self.frame_listeners: List[Any] = []

        # Alert override state
        self._alert_until: float = 0.0
        self._alert_color_override: Optional[RGB] = None
        self._alert_level: str = "info"
        self._alert_message: str = ""
        self._alert_log: Deque[Dict[str, Any]] = deque(maxlen=25)
        # v2.8 status lighting overlay (bright pulse/flash, then smooth blend back)
        self._status_fx: Optional[Dict[str, Any]] = None
        self._status_queue: Deque[Dict[str, Any]] = deque()
        # v2.9 Away Mode: render-only dim (never changes/saves self.brightness or the look)
        self._away_on: bool = False
        self._away_level: float = 0.0  # 0 = full look, 1 = fully eased to the away glow
        self._away_last_t: Optional[float] = None

        self._load_config()
        self.audio.configure(selection=self.audio_device, sensitivity=self.audio_sensitivity)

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
            self.audio_device = str(data.get("audio_device", self.audio_device) or "auto")
            self.audio_sensitivity = max(0.5, min(3.0, float(data.get("audio_sensitivity", self.audio_sensitivity))))
            self.audio_band_split = bool(data.get("audio_band_split", self.audio_band_split))
            self.ambient_monitor = max(0, int(data.get("ambient_monitor", self.ambient_monitor)))
            self.ambient_vibrancy = max(1.0, min(2.5, float(data.get("ambient_vibrancy", self.ambient_vibrancy))))
            self.ambient_spatial = bool(data.get("ambient_spatial", self.ambient_spatial))
            if self.style not in STYLES:
                self.style = "wave"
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
                "audio_device": self.audio_device,
                "audio_sensitivity": self.audio_sensitivity,
                "audio_band_split": self.audio_band_split,
                "ambient_monitor": self.ambient_monitor,
                "ambient_vibrancy": self.ambient_vibrancy,
                "ambient_spatial": self.ambient_spatial,
                "ambient_vivid_floor": self.ambient_vivid_floor,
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

            if "style" in payload and payload["style"] in STYLES:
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

            if "audio_device" in payload:
                sel = str(payload["audio_device"]).strip()
                self.audio_device = sel if sel else "auto"
            if "audio_sensitivity" in payload:
                self.audio_sensitivity = max(0.5, min(3.0, float(payload["audio_sensitivity"])))
            if "audio_device" in payload or "audio_sensitivity" in payload:
                self.audio.configure(selection=self.audio_device, sensitivity=self.audio_sensitivity)
            if "audio_band_split" in payload:
                self.audio_band_split = bool(payload["audio_band_split"])
            if "ambient_monitor" in payload:
                self.ambient_monitor = max(0, int(payload["ambient_monitor"]))
            if "ambient_vibrancy" in payload:
                self.ambient_vibrancy = max(1.0, min(2.5, float(payload["ambient_vibrancy"])))
            if "ambient_spatial" in payload:
                self.ambient_spatial = bool(payload["ambient_spatial"])
            if "ambient_vivid_floor" in payload:
                self.ambient_vivid_floor = bool(payload["ambient_vivid_floor"])

        self.save_config()
        return self.get_state()

    def trigger_alert(self, level: str = "info", message: str = "Alert triggered", duration: float = 6.0,
                      color: Optional[RGB] = None) -> Dict[str, Any]:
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
            self._alert_color_override = tuple(color) if color is not None else None
            self._alert_log.appendleft(entry)
        return entry

    # ---------------------------------------------------------- v2.8 status lighting
    STATUS_EFFECTS = {
        "crimson_amber_pulse": {"duration": 3.5, "hold": 0.72},
        "emerald_flash": {"duration": 2.5, "hold": 0.68},
    }

    def trigger_status_effect(self, effect: str, duration: Optional[float] = None) -> str:
        """Queue or start a bright status overlay. Returns played | queued | coalesced."""
        spec = self.STATUS_EFFECTS.get(effect)
        if not spec:
            raise ValueError("unknown status effect")
        dur = float(duration if duration is not None else spec["duration"])
        dur = max(1.0, min(8.0, dur))
        now = time.monotonic()
        with self._lock:
            cur = self._status_fx
            if cur and now < cur["until"]:
                if cur["effect"] == effect:
                    return "coalesced"
                if any(q["effect"] == effect for q in self._status_queue):
                    return "coalesced"
                if len(self._status_queue) >= 2:
                    return "coalesced"
                self._status_queue.append({"effect": effect, "duration": dur, "hold": spec["hold"]})
                return "queued"
            self._status_fx = {
                "effect": effect,
                "start": now,
                "until": now + dur,
                "duration": dur,
                "hold": spec["hold"],
            }
            return "played"

    def status_effect_state(self) -> Dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            cur = self._status_fx
            active = bool(cur and now < cur["until"])
            return {
                "active": active,
                "effect": cur["effect"] if active else None,
                "remaining_s": round(max(0.0, cur["until"] - now), 2) if active else 0.0,
                "queued": [q["effect"] for q in self._status_queue],
            }

    def _status_frame(self, effect: str, t0: float, start: float) -> List[RGB]:
        elapsed = max(0.0, t0 - start)
        if effect == "emerald_flash":
            # Two bright confirmation pulses, never dropping below ~82% intensity.
            pulse = 0.88 + 0.12 * (0.5 + 0.5 * math.sin(elapsed * 2.0 * math.pi * 1.6))
            base = (0, 230, 118)
            return [scale_rgb(base, pulse)] * 8
        # Crimson-and-amber: a cohesive wave between two vivid colors, floor ~80%.
        crimson = (255, 23, 68)
        amber = (255, 176, 0)
        out: List[RGB] = []
        for i in range(8):
            phase = 0.5 + 0.5 * math.sin(elapsed * 2.0 * math.pi * 1.15 - i * 0.55)
            col = lerp_rgb(crimson, amber, phase)
            intensity = 0.88 + 0.12 * (0.5 + 0.5 * math.sin(elapsed * 2.0 * math.pi * 1.15))
            out.append(scale_rgb(col, intensity))
        return out

    def _apply_status_overlay(
        self,
        frame: List[RGB],
        device_palettes: Optional[Dict[int, List[RGB]]],
        brightness: int,
        t0: float,
    ) -> Tuple[List[RGB], Optional[Dict[int, List[RGB]]], int]:
        with self._lock:
            cur = self._status_fx
            if cur and t0 >= cur["until"]:
                if self._status_queue:
                    nxt = self._status_queue.popleft()
                    cur = {
                        "effect": nxt["effect"],
                        "start": t0,
                        "until": t0 + nxt["duration"],
                        "duration": nxt["duration"],
                        "hold": nxt["hold"],
                    }
                    self._status_fx = cur
                else:
                    self._status_fx = None
                    cur = None
            fx = dict(cur) if cur else None
        if not fx:
            return frame, device_palettes, brightness
        status = self._status_frame(fx["effect"], t0, fx["start"])
        progress = (t0 - fx["start"]) / max(0.001, fx["duration"])
        hold = float(fx["hold"])
        if progress <= hold:
            mix = 1.0
        else:
            u = min(1.0, (progress - hold) / max(0.001, 1.0 - hold))
            # smoothstep so the return is gentle, not a snap
            mix = 1.0 - (u * u * (3.0 - 2.0 * u))
        if not frame:
            frame = [(0, 0, 0)] * 8
        blended = [lerp_rgb(frame[i % len(frame)], status[i % len(status)], mix) for i in range(max(len(frame), 8))]
        blended_dev = None
        if device_palettes and mix < 1.0:
            blended_dev = {}
            for did, cols in device_palettes.items():
                blended_dev[did] = [
                    lerp_rgb(c, status[i % len(status)], mix) for i, c in enumerate(cols)
                ]
        elif device_palettes and mix >= 1.0:
            blended_dev = None
        eff_b = int(round(brightness + (100 - brightness) * mix))
        eff_b = max(brightness, min(100, eff_b))
        if mix >= 0.999:
            eff_b = 100
        return blended, blended_dev, eff_b

    # ---------------------------------------------------------- v2.9 away mode
    AWAY_GLOW_PCT = 28
    AWAY_EASE_S = 3.0

    def set_away(self, active: bool) -> None:
        """Enter (smooth ~3 s ease) or leave (instant) the Away glow. Render-only."""
        with self._lock:
            active = bool(active)
            if not active and self._away_on:
                self._away_level = 0.0  # instant restore: no lingering dim
            self._away_on = active

    def away_state(self) -> Dict[str, Any]:
        with self._lock:
            return {"on": bool(self._away_on), "level": round(self._away_level, 3)}

    def _apply_away(
        self,
        frame: List[RGB],
        device_palettes: Optional[Dict[int, List[RGB]]],
        brightness: int,
        t0: float,
    ) -> Tuple[List[RGB], Optional[Dict[int, List[RGB]]], int]:
        with self._lock:
            on = self._away_on
            level = self._away_level
            last = self._away_last_t
            dt = 0.06 if last is None else max(0.0, min(0.5, t0 - last))
            self._away_last_t = t0
            if on:
                level = min(1.0, level + dt / self.AWAY_EASE_S)
            else:
                level = 0.0
            self._away_level = level
            palette = self._active_palette_rgb()
        if level <= 0.0:
            return frame, device_palettes, brightness
        eased = level * level * (3.0 - 2.0 * level)  # smoothstep
        n = max(len(frame), 8)
        if not palette:
            palette = [(255, 20, 20), (0, 230, 64)]
        cycle = list(palette) + [palette[0]]
        # Steady cohesive gradient of the active look's own colors (no animation, no randomness).
        steady = [sample_palette(cycle, i / float(max(1, n - 1))) for i in range(n)]
        if not frame:
            frame = list(steady)
        out = [lerp_rgb(frame[i % len(frame)], steady[i], eased) for i in range(n)]
        out_dev = None
        if device_palettes:
            out_dev = {}
            for did, cols in device_palettes.items():
                out_dev[did] = [lerp_rgb(c, steady[i % n], eased) for i, c in enumerate(cols)]
        glow = min(int(brightness), self.AWAY_GLOW_PCT) if brightness > 0 else 0
        eff_b = int(round(brightness + (glow - brightness) * eased))
        return out, out_dev, eff_b

    # ---------------------------------------------------------- v3.0 scene editor preview
    LOOK_KEYS = (
        "mode", "theme_id", "style", "custom_colors", "use_custom_colors", "brightness", "speed",
        "ambient_smoothing", "ambient_saturation", "audio_device", "audio_sensitivity", "audio_band_split",
        "ambient_monitor", "ambient_vibrancy", "ambient_spatial", "ambient_vivid_floor",
    )

    def snapshot_look(self) -> Dict[str, Any]:
        """Copy of every look setting (used by the scene editor to restore exactly)."""
        with self._lock:
            snap: Dict[str, Any] = {}
            for k in self.LOOK_KEYS:
                v = getattr(self, k)
                snap[k] = list(v) if isinstance(v, list) else v
            return snap

    def apply_look_transient(self, payload: Dict[str, Any]) -> None:
        """Apply look settings in memory only (never writes config.json)."""
        with self._lock:
            if "mode" in payload and payload["mode"] in ("theme", "ambient", "pc_status", "audio"):
                self.mode = payload["mode"]
                if self.mode == "audio":
                    self.audio.start()
                else:
                    self.audio.stop()
            if "theme_id" in payload and payload["theme_id"] in THEMES_BY_ID:
                self.theme_id = payload["theme_id"]
            if "style" in payload and payload["style"] in STYLES:
                self.style = payload["style"]
            if "custom_colors" in payload and isinstance(payload["custom_colors"], list) and len(payload["custom_colors"]) >= 2:
                self.custom_colors = [str(c) for c in payload["custom_colors"][:2]]
            if "color1" in payload or "color2" in payload:
                c1 = str(payload.get("color1", self.custom_colors[0]))
                c2 = str(payload.get("color2", self.custom_colors[1]))
                self.custom_colors = [c1, c2]
            if "use_custom_colors" in payload:
                self.use_custom_colors = bool(payload["use_custom_colors"])
            if "brightness" in payload:
                self.brightness = max(0, min(100, int(payload["brightness"])))
            if "speed" in payload:
                self.speed = max(0.1, min(3.0, float(payload["speed"])))
            for k in ("ambient_smoothing", "ambient_saturation", "audio_sensitivity", "ambient_vibrancy"):
                if k in payload:
                    setattr(self, k, payload[k])
            if "audio_device" in payload:
                self.audio_device = payload["audio_device"]
            for k in ("audio_band_split", "ambient_spatial", "ambient_vivid_floor"):
                if k in payload:
                    setattr(self, k, bool(payload[k]))
            if "ambient_monitor" in payload:
                self.ambient_monitor = int(payload["ambient_monitor"])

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
                "audio_device": self.audio_device,
                "audio_sensitivity": self.audio_sensitivity,
                "audio_band_split": self.audio_band_split,
                "ambient_monitor": self.ambient_monitor,
                "ambient_vibrancy": self.ambient_vibrancy,
                "ambient_spatial": self.ambient_spatial,
                "ambient_vivid_floor": self.ambient_vivid_floor,
                "ambient_zones": dict(self._spatial_zones),
                "styles": list(STYLES),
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
        if self.style == "aurora":
            return self._aurora_palette(t, colors, n)
        if self.style == "comet":
            return self._comet_palette(t, colors, n)
        # wave
        cycle = colors + [colors[0]]
        shift = (t * self.speed * 0.32) % 1.0
        return [sample_palette(cycle, (i / n + shift) % 1.0) for i in range(n)]

    def _aurora_stops(self, colors: List[RGB]) -> List[RGB]:
        aurora = [(0, 255, 170), (0, 190, 255), (150, 70, 255)]
        if self.use_custom_colors or len(colors) >= 3:
            base = list(colors[:3])
        else:
            base = [colors[0], lerp_rgb(colors[0], colors[-1], 0.5), colors[-1]]
        # Blend theme colors toward northern-lights hues so every theme gets a lush aurora.
        return [lerp_rgb(b, a, 0.45) for b, a in zip(base, aurora)]

    def _aurora_palette(self, t: float, colors: List[RGB], n: int, offset: float = 0.0) -> List[RGB]:
        stops = self._aurora_stops(colors)
        cycle = stops + [stops[0]]
        drift = (t * self.speed * 0.07 + offset) % 1.0
        out: List[RGB] = []
        for i in range(n):
            shimmer = 0.72 + 0.28 * (0.5 + 0.5 * math.sin(t * self.speed * 0.9 + i * 0.7 + offset * 6.0))
            curtain = math.sin(t * self.speed * 0.35 + i * 0.45)
            pos = (i / float(n) + drift + 0.08 * curtain) % 1.0
            out.append(scale_rgb(sample_palette(cycle, pos), shimmer))
        return out

    def _comet_palette(self, t: float, colors: List[RGB], n: int, phase: float = 0.0) -> List[RGB]:
        head_color = lerp_rgb(colors[-1], (255, 255, 255), 0.55)
        tail_color = colors[0]
        travel = (t * self.speed * 0.45 + phase) % 1.0
        out: List[RGB] = []
        for i in range(n):
            x = i / float(max(1, n - 1))
            d = (travel - x) % 1.0  # distance behind the comet head
            glow = math.exp(-d * 5.5) if d < 0.6 else 0.0
            base = scale_rgb(sample_palette(colors + [colors[0]], (x + t * 0.02) % 1.0), 0.07)
            col = lerp_rgb(base, lerp_rgb(tail_color, head_color, min(1.0, glow * 1.2)), min(1.0, glow))
            out.append(col)
        return out

    def _boost_saturation(self, rgb: RGB, boost: float) -> RGB:
        r, g, b = rgb[0] / 255.0, rgb[1] / 255.0, rgb[2] / 255.0
        gray = 0.299 * r + 0.587 * g + 0.114 * b
        r = max(0.0, min(1.0, gray + (r - gray) * boost))
        g = max(0.0, min(1.0, gray + (g - gray) * boost))
        b = max(0.0, min(1.0, gray + (b - gray) * boost))
        return (int(r * 255), int(g * 255), int(b * 255))

    def _compute_ambient_frame(self, sct: Any) -> List[RGB]:
        if sct is None:
            if self.ambient_vivid_floor:
                return vivid_floor_frame()
            return self._compute_theme_frame(time.monotonic())
        try:
            mons = sct.monitors
            sel = int(self.ambient_monitor)
            if sel <= 0 or sel >= len(mons):
                sel = 1 if len(mons) > 1 else 0
            monitor = mons[sel]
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

    def _smooth_audio(self, current: float, target: float, attack: float = 0.7, release: float = 0.16) -> float:
        alpha = attack if target > current else release
        return current + (target - current) * alpha

    def _compute_audio_frame(self, t: float) -> List[RGB]:
        """Audio Reactive: bass hits surge brightness, beats flash, mids/highs ripple color."""
        colors = self._active_palette_rgb()
        snap = self.audio.snapshot()
        energy = snap["energy"]
        bass = snap["bass"]
        mid = snap["mid"]
        high = snap["high"]
        beat = snap["beat"]

        # Overall level: gentle floor between songs, strong punch from bass + beats
        drive = max(energy, bass * 0.95)
        target = 0.10 + 0.62 * drive + 0.20 * bass * drive + 0.28 * beat
        target = max(0.0, min(1.0, target))
        self._audio_level = self._smooth_audio(self._audio_level, target, attack=0.72, release=0.14)
        self._audio_bands["bass"] = self._smooth_audio(self._audio_bands["bass"], bass, 0.75, 0.15)
        self._audio_bands["mid"] = self._smooth_audio(self._audio_bands["mid"], mid, 0.6, 0.18)
        self._audio_bands["high"] = self._smooth_audio(self._audio_bands["high"], high, 0.6, 0.2)
        self._audio_beat = max(beat, self._audio_beat * 0.75)

        lvl = self._audio_level
        b = self._audio_bands["bass"]
        m = self._audio_bands["mid"]
        h = self._audio_bands["high"]
        bt = self._audio_beat

        n = 8
        cycle = colors + [colors[0]]
        # Mids drive the color flow speed; highs add shimmer ripples
        shift = (t * self.speed * (0.10 + 0.55 * m)) % 1.0
        bright_accent = lerp_rgb(colors[-1], (255, 255, 255), 0.35 + 0.4 * bt)

        out: List[RGB] = []
        for i in range(n):
            pos = (i / float(n) + shift) % 1.0
            base = sample_palette(cycle, pos)
            # Ripple travelling outward from the center on highs
            ripple = 0.5 + 0.5 * math.sin(t * (4.0 + 10.0 * h) - abs(i - (n - 1) / 2.0) * 1.1)
            local = lvl * (0.86 + 0.14 * ripple * (0.3 + 0.7 * h))
            # Bass surge: whole rig blooms, strongest toward the middle of the keyboard
            center = 1.0 - abs(i - (n - 1) / 2.0) / ((n - 1) / 2.0)
            local = local + 0.22 * b * b * (0.5 + 0.5 * center)
            local = max(0.0, min(1.0, local))
            col = scale_rgb(base, local)
            # Beat flash: blend toward a bright accent on each detected kick
            if bt > 0.05:
                col = lerp_rgb(col, scale_rgb(bright_accent, min(1.0, 0.55 + 0.45 * lvl)), min(0.7, bt * 0.7))
            out.append(col)
        return out


    # ------------------------------------------------------------ v2 helpers
    @staticmethod
    def _device_text(d: Dict[str, Any]) -> str:
        return (str(d.get("type", "")) + " " + str(d.get("name", ""))).lower()

    def _is_chassis(self, d: Dict[str, Any]) -> bool:
        text = self._device_text(d)
        return any(k in text for k in ("gpu", "motherboard", "dram", "cooler", "kraken", "nzxt", "ledstrip", "smart device"))

    def _spatial_ambient(self, sct: Any) -> tuple:
        """Return (preview frame, per-device palettes or None)."""
        if not self.ambient_spatial:
            return self._compute_ambient_frame(sct), None
        res = self.spatial.capture(sct, self.ambient_monitor, self.ambient_vibrancy, self.ambient_smoothing, vivid_floor=self.ambient_vivid_floor)
        if res is None:
            return self._compute_ambient_frame(sct), None
        z = res["zones"]
        with self._lock:
            self._spatial_zones = {k: rgb_to_hex(v) for k, v in z.items()}
        preview = [z["left"], z["left"], z["center"], z["center"], z["right"], z["right"], z["accent"], z["accent"]]
        per_dev: Dict[int, List[RGB]] = {}
        for order, d in enumerate(self.bridge.list_devices()):
            per_dev[int(d["id"])] = device_zone_palette(d, z, order)
        return preview, per_dev

    def _band_split_audio(self, frame: List[RGB], t: float) -> Optional[Dict[int, List[RGB]]]:
        if not self.audio_band_split:
            return None
        colors = self._active_palette_rgb()
        bass = self._audio_bands["bass"]
        mid = self._audio_bands["mid"]
        high = self._audio_bands["high"]
        beat = self._audio_beat
        n = 8
        per_dev: Dict[int, List[RGB]] = {}
        for d in self.bridge.list_devices():
            pal: List[RGB] = []
            if self._is_chassis(d):
                # Chassis pulses with the bass: deep theme color swelling on kicks.
                lvl = min(1.0, 0.08 + 0.92 * bass + 0.35 * beat)
                base = colors[0]
                punch = lerp_rgb(base, (255, 255, 255), 0.45 * beat)
                pal = [scale_rgb(lerp_rgb(base, punch, i / (n - 1) * 0.5), lvl) for i in range(n)]
            else:
                # Peripherals shimmer with mids & highs.
                shimmer_lvl = min(1.0, 0.10 + 0.55 * mid + 0.35 * high + 0.35 * beat)
                shift = (t * (0.15 + 0.9 * high)) % 1.0
                cycle = colors + [colors[0]]
                for i in range(n):
                    ripple = 0.5 + 0.5 * math.sin(i * 0.9 - t * (3.0 + 9.0 * high))
                    c = sample_palette(cycle, (i / n + shift) % 1.0)
                    c = lerp_rgb(c, colors[-1], 0.5 * high * ripple)
                    pal.append(scale_rgb(c, min(1.0, shimmer_lvl * (0.8 + 0.2 * ripple))))
            if beat > 0.05:
                flash = scale_rgb(lerp_rgb(colors[-1], (255, 255, 255), 0.6), min(1.0, 0.5 + 0.5 * self._audio_level))
                pal = [lerp_rgb(c, flash, min(0.75, beat * 0.75)) for c in pal]
            per_dev[int(d["id"])] = pal
        return per_dev

    def _comet_devices(self, t: float) -> Optional[Dict[int, List[RGB]]]:
        devices = self.bridge.list_devices()
        if len(devices) < 2:
            return None
        colors = self._active_palette_rgb()
        n = len(devices)
        travel = (t * self.speed * 0.35) % 1.0
        head = lerp_rgb(colors[-1], (255, 255, 255), 0.6)
        per_dev: Dict[int, List[RGB]] = {}
        for j, d in enumerate(devices):
            x = j / float(n)
            dist = (travel - x) % 1.0
            glow = math.exp(-dist * 6.0) if dist < 0.7 else 0.0
            base = scale_rgb(sample_palette(colors + [colors[0]], x), 0.08)
            col = lerp_rgb(base, lerp_rgb(colors[0], head, glow), min(1.0, glow))
            # small tail gradient across the device's own LEDs
            per_dev[int(d["id"])] = [lerp_rgb(col, base, 0.35 * (i / 7.0) * (1.0 - glow)) for i in range(8)]
        return per_dev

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
                    alert_color_override = self._alert_color_override

                device_palettes: Optional[Dict[int, List[RGB]]] = None
                if alert_active:
                    base = alert_color_override or ALERT_COLORS.get(alert_level, (56, 189, 248))
                    # Crisp 2.5 Hz alert pulse
                    flash = 0.12 + 0.88 * (0.5 + 0.5 * math.sin(t0 * 15.0))
                    frame = [scale_rgb(base, flash)] * 8
                    eff_brightness = max(brightness, 90)
                elif mode == "ambient":
                    frame, device_palettes = self._spatial_ambient(sct)
                    eff_brightness = brightness
                elif mode == "pc_status":
                    frame = self._compute_pc_status_frame(t0)
                    eff_brightness = brightness
                elif mode == "audio":
                    frame = self._compute_audio_frame(t0)
                    device_palettes = self._band_split_audio(frame, t0)
                    eff_brightness = brightness
                else:
                    frame = self._compute_theme_frame(t0)
                    if self.style == "comet":
                        device_palettes = self._comet_devices(t0)
                    eff_brightness = brightness

                frame, device_palettes, eff_brightness = self._apply_away(
                    frame, device_palettes, eff_brightness, t0
                )

                frame, device_palettes, eff_brightness = self._apply_status_overlay(
                    frame, device_palettes, eff_brightness, t0
                )

                # Update preview colors (reflecting brightness so UI matches hardware)
                b_scale = max(0.0, min(1.0, eff_brightness / 100.0))
                preview = [rgb_to_hex(scale_rgb(c, b_scale)) for c in frame]
                with self._lock:
                    self._preview_colors = preview

                self.bridge.apply_palette(frame, brightness_pct=eff_brightness, device_palettes=device_palettes)

                if self.frame_listeners:
                    src = frame if frame else [(0, 0, 0)]
                    avg = tuple(int(sum(c[k] for c in src) / len(src)) for k in range(3))
                    for listener in list(self.frame_listeners):
                        try:
                            listener(avg, eff_brightness)
                        except Exception:
                            pass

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
