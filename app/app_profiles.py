"""Optional Auto-App / Game Profile Switcher.

Watches the foreground window's process every ~2 s (Windows only; safe no-op elsewhere)
and applies a lighting rule when the foreground app changes. OFF by default.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

try:
    import psutil
except Exception:  # pragma: no cover
    psutil = None  # type: ignore

DEFAULT_RULES: List[Dict[str, Any]] = [
    {"exe": "Spotify.exe", "label": "Audio Reactive", "settings": {"mode": "audio"}},
    {"exe": "cs2.exe", "label": "Ambient Screen Sync", "settings": {"mode": "ambient"}},
    {"exe": "VALORANT-Win64-Shipping.exe", "label": "Ambient Screen Sync", "settings": {"mode": "ambient"}},
    {"exe": "Cyberpunk2077.exe", "label": "Ambient Screen Sync", "settings": {"mode": "ambient"}},
    {"exe": "GTA5.exe", "label": "Ambient Screen Sync", "settings": {"mode": "ambient"}},
    {"exe": "RocketLeague.exe", "label": "Ambient Screen Sync", "settings": {"mode": "ambient"}},
    {"exe": "eldenring.exe", "label": "Ambient Screen Sync", "settings": {"mode": "ambient"}},
    {"exe": "bf2042.exe", "label": "Ambient Screen Sync", "settings": {"mode": "ambient"}},
    {"exe": "cod.exe", "label": "Ambient Screen Sync", "settings": {"mode": "ambient"}},
    {"exe": "Code.exe", "label": "Clean White focus",
     "settings": {"mode": "theme", "theme_id": "clean_white", "style": "static", "brightness": 80}},
    {"exe": "Cursor.exe", "label": "Clean White focus",
     "settings": {"mode": "theme", "theme_id": "clean_white", "style": "static", "brightness": 80}},
]

ALLOWED_MODES = ("theme", "ambient", "pc_status", "audio")


def foreground_exe() -> Optional[str]:
    if sys.platform != "win32" or psutil is None:
        return None
    try:
        import ctypes
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return None
        return psutil.Process(pid.value).name()
    except Exception:
        return None


class AppProfileWatcher:
    def __init__(self, state_dir: Path, apply_settings: Callable[[Dict[str, Any]], Any]) -> None:
        self.path = Path(state_dir) / "auto_profiles.json"
        self._apply = apply_settings
        self._lock = threading.RLock()
        self.enabled = False
        self.rules: List[Dict[str, Any]] = [dict(r) for r in DEFAULT_RULES]
        self.current_exe: Optional[str] = None
        self.last_applied: Optional[Dict[str, Any]] = None
        self._last_matched_exe: Optional[str] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._load()

    def _load(self) -> None:
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                self.enabled = bool(data.get("enabled", False))
                if isinstance(data.get("rules"), list):
                    self.rules = [r for r in data["rules"] if isinstance(r, dict) and r.get("exe")]
        except Exception:
            pass

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps({"enabled": self.enabled, "rules": self.rules}, indent=2), encoding="utf-8")
        except Exception:
            pass

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="LighterAppProfiles", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.enabled,
                "supported": sys.platform == "win32",
                "rules": list(self.rules),
                "current_exe": self.current_exe,
                "last_applied": self.last_applied,
            }

    def update(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            if "enabled" in payload and payload["enabled"] is not None:
                self.enabled = bool(payload["enabled"])
                self._last_matched_exe = None
            if isinstance(payload.get("rules"), list):
                self.rules = [self._clean_rule(r) for r in payload["rules"] if isinstance(r, dict) and r.get("exe")]
            if isinstance(payload.get("add"), dict) and payload["add"].get("exe"):
                rule = self._clean_rule(payload["add"])
                self.rules = [r for r in self.rules if r["exe"].lower() != rule["exe"].lower()] + [rule]
            if payload.get("remove"):
                target = str(payload["remove"]).lower()
                self.rules = [r for r in self.rules if str(r.get("exe", "")).lower() != target]
            self._save()
        return self.status()

    @staticmethod
    def _clean_rule(r: Dict[str, Any]) -> Dict[str, Any]:
        exe = str(r.get("exe", "")).strip()
        if exe and not exe.lower().endswith(".exe"):
            exe += ".exe"
        settings = r.get("settings") if isinstance(r.get("settings"), dict) else None
        if settings is None:
            mode = str(r.get("mode", "ambient"))
            settings = {"mode": mode if mode in ALLOWED_MODES else "ambient"}
            if settings["mode"] == "theme":
                settings["theme_id"] = str(r.get("theme_id", "clean_white"))
        if settings.get("mode") not in ALLOWED_MODES:
            settings["mode"] = "ambient"
        label = str(r.get("label") or settings.get("mode", "")).strip()
        return {"exe": exe, "label": label, "settings": settings}

    def check_once(self, exe: Optional[str]) -> Optional[Dict[str, Any]]:
        """Apply a rule if enabled and the foreground exe changed to a matching rule."""
        pause = getattr(self, "paused", None)
        if pause is not None:
            try:
                if pause():
                    return None
            except Exception:
                pass
        with self._lock:
            self.current_exe = exe
            if not self.enabled or not exe:
                return None
            if exe.lower() == (self._last_matched_exe or "").lower():
                return None
            rule = next((r for r in self.rules if str(r.get("exe", "")).lower() == exe.lower()), None)
            self._last_matched_exe = exe
        if rule is None:
            return None
        try:
            self._apply(dict(rule.get("settings") or {}))
            with self._lock:
                self.last_applied = {"exe": exe, "label": rule.get("label"), "at": time.strftime("%I:%M:%S %p")}
        except Exception:
            pass
        return rule

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                if self.enabled:
                    self.check_once(foreground_exe())
            except Exception:
                pass
            self._stop.wait(2.0)
