"""Lighter v2.9: optional Idle Away Mode.

OFF by default. When enabled, Lighter watches how long the PC has had no mouse or
keyboard input (Win32 GetLastInputInfo via ctypes - no admin rights, no hooks).
After the configured idle time (default 10 minutes, 1-120) the lights smoothly ease
(~3 s) to a steady, cohesive low glow (~28%) in the active look's own colors. The
moment input resumes, the full look and brightness come straight back.

The dimming is render-only (LightingEngine.set_away): the saved look and brightness
in config.json are never touched. Away Mode pauses while Game Mode is active, and
v2.8 Status Lighting flashes still play bright on top (they are blended after the
away glow in the engine loop).

Settings persist to state/away_mode.json. On non-Windows hosts it reports
supported: false and never dims.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

log = logging.getLogger("lighter.away")

DEFAULT_IDLE_MINUTES = 10
MIN_IDLE_MINUTES = 1
MAX_IDLE_MINUTES = 120
POLL_INTERVAL_S = 2.5
AWAY_GLOW_PCT = 28
EASE_SECONDS = 3.0


def is_supported() -> bool:
    return os.name == "nt" or sys.platform.startswith("win")


def read_idle_seconds() -> Optional[float]:
    """Seconds since the last keyboard/mouse input, or None if unavailable."""
    if not is_supported():
        return None
    try:
        import ctypes

        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

        info = LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):  # type: ignore[attr-defined]
            return None
        tick = ctypes.windll.kernel32.GetTickCount()  # type: ignore[attr-defined]
        idle_ms = (int(tick) - int(info.dwTime)) & 0xFFFFFFFF
        return idle_ms / 1000.0
    except Exception:
        return None


def _clamp_minutes(value: Any) -> int:
    try:
        m = int(round(float(value)))
    except Exception:
        raise ValueError("Idle minutes must be a number from 1 to 120")
    if m < MIN_IDLE_MINUTES or m > MAX_IDLE_MINUTES:
        raise ValueError("Idle minutes must be between 1 and 120")
    return m


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "on", "yes", "enabled")
    return bool(value)


class AwayModeManager:
    def __init__(
        self,
        state_dir: Path,
        engine: Any,
        game_mode_active: Optional[Callable[[], bool]] = None,
        idle_reader: Optional[Callable[[], Optional[float]]] = None,
        editor_active: Optional[Callable[[], bool]] = None,
        supported: Optional[bool] = None,
        poll_interval: float = POLL_INTERVAL_S,
    ) -> None:
        self.path = Path(state_dir) / "away_mode.json"
        self.engine = engine
        self.game_mode_active = game_mode_active or (lambda: False)
        self.idle_reader = idle_reader or read_idle_seconds
        self.editor_active = editor_active or (lambda: False)
        self.supported = is_supported() if supported is None else bool(supported)
        self.poll_interval = float(poll_interval)
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.enabled = False
        self.idle_minutes = DEFAULT_IDLE_MINUTES
        self.active = False
        self.idle_seconds: Optional[float] = None
        self.paused_for_game_mode = False
        self.paused_for_editor = False
        self._load()

    # ------------------------------------------------------------- persistence
    def _load(self) -> None:
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8-sig") or "{}")
                if isinstance(data, dict):
                    self.enabled = _as_bool(data.get("enabled", False))
                    try:
                        self.idle_minutes = _clamp_minutes(data.get("idle_minutes", DEFAULT_IDLE_MINUTES))
                    except ValueError:
                        self.idle_minutes = DEFAULT_IDLE_MINUTES
        except Exception:
            self.enabled = False
            self.idle_minutes = DEFAULT_IDLE_MINUTES

    def _save(self) -> None:
        payload = {"enabled": self.enabled, "idle_minutes": self.idle_minutes}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except Exception as exc:
            log.warning("Could not save away mode settings: %s", exc)

    # ------------------------------------------------------------- engine link
    def _set_engine_away(self, active: bool) -> None:
        fn = getattr(self.engine, "set_away", None)
        if callable(fn):
            try:
                fn(bool(active))
            except Exception as exc:
                log.warning("Away mode render toggle failed: %s", exc)

    def _leave(self) -> None:
        if self.active:
            self.active = False
            self._set_engine_away(False)
            log.info("Away Mode: input resumed, full look restored")

    # ------------------------------------------------------------- polling
    def poll_once(self) -> Dict[str, Any]:
        with self._lock:
            idle = None
            try:
                idle = self.idle_reader()
            except Exception:
                idle = None
            self.idle_seconds = None if idle is None else float(idle)
            gm = False
            try:
                gm = bool(self.game_mode_active())
            except Exception:
                gm = False
            self.paused_for_game_mode = bool(self.enabled and gm)
            ed = False
            try:
                ed = bool(self.editor_active())
            except Exception:
                ed = False
            self.paused_for_editor = bool(self.enabled and ed)
            if not self.enabled or not self.supported or idle is None or gm or ed:
                self._leave()
                return self.status()
            threshold = self.idle_minutes * 60.0
            if float(idle) >= threshold:
                if not self.active:
                    self.active = True
                    self._set_engine_away(True)
                    log.info("Away Mode: idle %.0fs >= %.0fs, easing to low glow", float(idle), threshold)
            else:
                self._leave()
            return self.status()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                log.warning("Away Mode poll error: %s", exc)
            self._stop.wait(self.poll_interval)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="LighterAwayMode", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            self._leave()

    # ------------------------------------------------------------- API
    def update(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        payload = payload if isinstance(payload, dict) else {}
        with self._lock:
            if payload.get("idle_minutes") is not None:
                self.idle_minutes = _clamp_minutes(payload["idle_minutes"])
            if payload.get("enabled") is not None:
                self.enabled = _as_bool(payload["enabled"])
            self._save()
        return self.poll_once()

    def status_text(self) -> str:
        if not self.enabled:
            return "Off"
        if not self.supported:
            return "Not available on this computer"
        if self.paused_for_game_mode:
            return "Paused while Game Mode is on"
        if getattr(self, "paused_for_editor", False):
            return "Paused while the Scene Editor is open"
        if self.active:
            return "Away \u2014 will restore on input"
        mins = self.idle_minutes
        return "Watching \u2014 dims after %d min idle" % mins

    def status(self) -> Dict[str, Any]:
        with self._lock:
            level = None
            fn = getattr(self.engine, "away_state", None)
            if callable(fn):
                try:
                    level = fn()
                except Exception:
                    level = None
            return {
                "enabled": bool(self.enabled),
                "idle_minutes": int(self.idle_minutes),
                "default_idle_minutes": DEFAULT_IDLE_MINUTES,
                "min_idle_minutes": MIN_IDLE_MINUTES,
                "max_idle_minutes": MAX_IDLE_MINUTES,
                "active": bool(self.active),
                "idle_seconds": None if self.idle_seconds is None else round(self.idle_seconds, 1),
                "supported": bool(self.supported),
                "paused_for_game_mode": bool(self.paused_for_game_mode),
                "glow_brightness": AWAY_GLOW_PCT,
                "ease_seconds": EASE_SECONDS,
                "render": level,
                "status_text": self.status_text(),
                "running": bool(self._thread and self._thread.is_alive()),
            }

    def state_summary(self) -> Dict[str, Any]:
        s = self.status()
        return {k: s[k] for k in ("enabled", "idle_minutes", "active", "idle_seconds", "supported",
                                  "paused_for_game_mode", "status_text")}
