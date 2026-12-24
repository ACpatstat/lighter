"""Lighter FastAPI server — strictly bound to 127.0.0.1:8742."""

from __future__ import annotations

import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, Optional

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
from .openrgb_bridge import OpenRGBBridge
from .telemetry import TelemetryReader
from .themes import THEMES

STATIC_DIR = Path(__file__).resolve().parent / "static"

bridge = OpenRGBBridge(host="127.0.0.1", port=6742)
telemetry = TelemetryReader(cache_seconds=0.75)
engine = LightingEngine(bridge=bridge, telemetry=telemetry)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    bridge.connect(auto_launch=False)
    if engine.mode == "audio":
        engine.audio.start()
    engine.start()
    try:
        yield
    finally:
        engine.stop()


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
