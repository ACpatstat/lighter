"""Lighter v2.6: per-device quick brightness & mute overrides.

Stored in ``state/device_controls.json`` keyed by ``device_name`` (never by index, so a
re-ordered device list can never scramble settings). Every device defaults to
``brightness: 100`` and ``muted: False``; only real overrides are written to disk, so a
clean file means every device is at 100% and unmuted.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Dict, Optional

DEFAULT_BRIGHTNESS = 100
DEFAULT_MUTED = False


def clamp_brightness(value: Any) -> int:
    try:
        v = int(round(float(value)))
    except (TypeError, ValueError):
        raise ValueError("brightness must be a number between 0 and 100")
    return max(0, min(100, v))


class DeviceControlStore:
    def __init__(self, state_dir: Path) -> None:
        self.path = Path(state_dir) / "device_controls.json"
        self._lock = threading.RLock()
        self._controls: Dict[str, Dict[str, Any]] = {}
        self.load()

    # ------------------------------------------------------------------ persistence
    def load(self) -> None:
        with self._lock:
            data: Any = {}
            try:
                if self.path.exists():
                    data = json.loads(self.path.read_text(encoding="utf-8-sig") or "{}")
            except Exception:
                data = {}
            raw = data.get("controls", data) if isinstance(data, dict) else {}
            clean: Dict[str, Dict[str, Any]] = {}
            if isinstance(raw, dict):
                for name, ctl in raw.items():
                    if not isinstance(ctl, dict) or not str(name).strip():
                        continue
                    try:
                        b = clamp_brightness(ctl.get("brightness", DEFAULT_BRIGHTNESS))
                    except ValueError:
                        b = DEFAULT_BRIGHTNESS
                    m = bool(ctl.get("muted", DEFAULT_MUTED))
                    if b != DEFAULT_BRIGHTNESS or m != DEFAULT_MUTED:
                        clean[str(name)] = {"brightness": b, "muted": m}
            self._controls = clean

    def _save_unlocked(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({"controls": self._controls}, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception:
            pass

    # ------------------------------------------------------------------ queries
    def get(self, device_name: str) -> Dict[str, Any]:
        with self._lock:
            ctl = self._controls.get(str(device_name))
            if not ctl:
                return {"brightness": DEFAULT_BRIGHTNESS, "muted": DEFAULT_MUTED}
            return {"brightness": int(ctl.get("brightness", DEFAULT_BRIGHTNESS)),
                    "muted": bool(ctl.get("muted", DEFAULT_MUTED))}

    def factor(self, device_name: str) -> float:
        """Multiplier for this device's rendered RGB: 0.0 when muted, else brightness/100."""
        ctl = self.get(device_name)
        if ctl["muted"]:
            return 0.0
        return max(0.0, min(1.0, ctl["brightness"] / 100.0))

    def overrides(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self._controls.items()}

    def has_overrides(self) -> bool:
        with self._lock:
            return bool(self._controls)

    def signature(self) -> tuple:
        with self._lock:
            return tuple(sorted((k, int(v["brightness"]), bool(v["muted"])) for k, v in self._controls.items()))

    def snapshot(self, device_names: Optional[list] = None) -> Dict[str, Any]:
        controls: Dict[str, Dict[str, Any]] = {}
        for name in device_names or []:
            controls[str(name)] = self.get(str(name))
        for name, ctl in self.overrides().items():
            controls.setdefault(name, dict(ctl))
        return {"controls": controls, "has_overrides": self.has_overrides()}

    # ------------------------------------------------------------------ updates
    def set(self, device_name: str, brightness: Any = None, muted: Any = None) -> Dict[str, Any]:
        name = str(device_name or "").strip()
        if not name:
            raise ValueError("device_name is required")
        with self._lock:
            cur = self.get(name)
            if brightness is not None:
                cur["brightness"] = clamp_brightness(brightness)
            if muted is not None:
                cur["muted"] = bool(muted)
            if cur["brightness"] == DEFAULT_BRIGHTNESS and cur["muted"] == DEFAULT_MUTED:
                self._controls.pop(name, None)
            else:
                self._controls[name] = {"brightness": int(cur["brightness"]), "muted": bool(cur["muted"])}
            self._save_unlocked()
            return dict(cur)

    def reset(self) -> None:
        with self._lock:
            self._controls = {}
            self._save_unlocked()
