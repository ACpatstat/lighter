"""Lighter FastAPI server — strictly bound to 127.0.0.1:8742."""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, Optional, Union

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# pythonw.exe on Windows sets sys.stdout and sys.stderr to None, which crashes uvicorn's default logger.
if sys.stdout is None or sys.stderr is None:
    _log_file = open(PROJECT_ROOT / "lighter.log", "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = _log_file
    if sys.stderr is None:
        sys.stderr = _log_file

import uvicorn
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .effects import LightingEngine
from .hotkeys import HotkeyManager
from .openrgb_bridge import OpenRGBBridge
from .telemetry import TelemetryReader
from .themes import THEMES

STATIC_DIR = Path(__file__).resolve().parent / "static"

bridge = OpenRGBBridge(host="127.0.0.1", port=6742)
telemetry = TelemetryReader(cache_seconds=0.75)
engine = LightingEngine(bridge=bridge, telemetry=telemetry)
hotkeys = HotkeyManager(apply_settings=engine.update_settings, get_state=engine.get_state)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    bridge.connect(auto_launch=True)
    bridge.start_watchdog()
    if engine.mode == "audio":
        engine.audio.start()
    engine.start()
    start_syswatch_watcher()
    hotkeys.start()
    try:
        yield
    finally:
        hotkeys.stop()
        _syswatch_stop.set()
        bridge.stop_watchdog()
        engine.stop()


# ---------------------------------------------------------------------------
# SysWatch v3 local alert watcher: polls latest-alert.json every 2 seconds and
# flashes the lights on new critical/error/warning alerts. The previous theme
# resumes automatically when the alert duration expires.
# ---------------------------------------------------------------------------
SYSWATCH_ALERT_PATH = Path(
    os.environ.get("SYSWATCH_ALERT_FILE", r"C:\Users\donta\AI-Apps\syswatch\state\latest-alert.json")
)
_syswatch_stop = threading.Event()
_syswatch_thread: Optional[threading.Thread] = None
syswatch_status: Dict[str, Any] = {"running": False, "file": str(SYSWATCH_ALERT_PATH), "last_alert_id": None, "handled": 0}


def _syswatch_loop() -> None:
    seen_id: Optional[str] = None
    first = True
    syswatch_status["running"] = True
    while not _syswatch_stop.is_set():
        try:
            if SYSWATCH_ALERT_PATH.exists():
                try:
                    data = json.loads(SYSWATCH_ALERT_PATH.read_text(encoding="utf-8-sig") or "{}")
                except Exception:
                    data = None  # mid-write; retry next poll
                if isinstance(data, dict):
                    alert_id = data.get("alert_id", data.get("id"))
                    alert_id = None if alert_id is None else str(alert_id)
                    if first:
                        # Baseline: don't re-flash an alert that existed before Lighter started.
                        seen_id = alert_id
                        first = False
                    elif alert_id is not None and alert_id != seen_id:
                        seen_id = alert_id
                        severity = str(data.get("severity", data.get("level", ""))).strip().lower()
                        if severity in ("critical", "error", "warning"):
                            level = "warning" if severity == "warning" else "critical"
                            parts = [str(data.get(k)).strip() for k in ("title", "detail", "action") if data.get(k)]
                            message = " - ".join(parts) or f"SysWatch {severity} alert"
                            try:
                                duration = float(data.get("duration", 10.0))
                            except Exception:
                                duration = 10.0
                            engine.trigger_alert(level=level, message=message, duration=duration)
                            syswatch_status["handled"] = int(syswatch_status["handled"]) + 1
                    syswatch_status["last_alert_id"] = seen_id
            else:
                first = False
        except Exception as exc:
            syswatch_status["last_error"] = str(exc)
        _syswatch_stop.wait(2.0)
    syswatch_status["running"] = False


def start_syswatch_watcher() -> None:
    global _syswatch_thread
    if _syswatch_thread and _syswatch_thread.is_alive():
        return
    _syswatch_stop.clear()
    _syswatch_thread = threading.Thread(target=_syswatch_loop, name="LighterSysWatch", daemon=True)
    _syswatch_thread.start()


app = FastAPI(title="Lighter", version="1.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class ModeUpdate(BaseModel):
    mode: Optional[str] = None
    theme_id: Optional[str] = None
    style: Optional[str] = None
    color1: Optional[str] = None
    color2: Optional[str] = None
    use_custom_colors: Optional[bool] = None
    brightness: Optional[int] = Field(default=None, ge=0, le=100)
    speed: Optional[float] = Field(default=None, ge=0.1, le=3.0)
    ambient_smoothing: Optional[float] = Field(default=None, ge=0.05, le=0.95)
    ambient_saturation: Optional[float] = Field(default=None, ge=1.0, le=2.5)
    audio_device: Optional[Union[str, int]] = None
    audio_sensitivity: Optional[float] = Field(default=None, ge=0.5, le=3.0)


class DeviceToggle(BaseModel):
    enabled: bool


class AlertRequest(BaseModel):
    level: str = "info"
    message: str = "Alert triggered"
    duration: float = Field(default=6.0, ge=1.0, le=60.0)


@app.get("/")
def index() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/api/health")
def health() -> Dict[str, Any]:
    return {
        "ok": True,
        "app": "Lighter",
        "version": "1.0.0",
        "openrgb": bridge.status(),
        "syswatch_watcher": syswatch_status,
    }


@app.get("/api/state")
def get_state() -> Dict[str, Any]:
    return engine.get_state()


@app.get("/api/themes")
def get_themes() -> Dict[str, Any]:
    return {"themes": THEMES}


@app.get("/api/devices")
def get_devices() -> Dict[str, Any]:
    return {
        "openrgb": bridge.status(),
        "devices": bridge.list_devices(),
    }


@app.post("/api/devices/rescan")
def rescan_devices(auto_launch: bool = True) -> Dict[str, Any]:
    bridge.connect(auto_launch=auto_launch)
    return {
        "openrgb": bridge.status(),
        "devices": bridge.list_devices(),
    }


@app.post("/api/devices/{device_id}/toggle")
def toggle_device(device_id: int, body: DeviceToggle) -> Dict[str, Any]:
    enabled = bridge.set_device_enabled(device_id, body.enabled)
    engine.save_config()
    return {"id": device_id, "enabled": enabled, "devices": bridge.list_devices()}


@app.post("/api/openrgb/launch")
def launch_openrgb() -> Dict[str, Any]:
    launch_res = bridge.launch_openrgb_server(wait_seconds=8.0)
    bridge.connect(auto_launch=False)
    return {
        "launch": launch_res,
        "openrgb": bridge.status(),
        "devices": bridge.list_devices(),
    }


@app.post("/api/mode")
def update_mode(body: ModeUpdate) -> Dict[str, Any]:
    payload = body.model_dump(exclude_none=True)
    return engine.update_settings(payload)


@app.get("/api/audio/devices")
def get_audio_devices() -> Dict[str, Any]:
    return engine.audio.devices_info()


@app.get("/api/hotkeys")
def get_hotkeys() -> Dict[str, Any]:
    return hotkeys.status()


@app.get("/api/telemetry")
def get_telemetry() -> Dict[str, Any]:
    return telemetry.read()


@app.post("/api/alert")
def post_alert(body: AlertRequest) -> Dict[str, Any]:
    entry = engine.trigger_alert(level=body.level, message=body.message, duration=body.duration)
    return {"ok": True, "alert": entry}


@app.get("/api/alerts")
def get_alerts() -> Dict[str, Any]:
    return {"alerts": engine.get_alerts()}


def run() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    uvicorn.run(app, host="127.0.0.1", port=8742, log_config=None)


if __name__ == "__main__":
    run()
