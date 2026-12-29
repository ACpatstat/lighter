"""Lighter FastAPI server — bound to 127.0.0.1:8742 plus this PC's Tailscale IP:8742 only (never 0.0.0.0 / LAN)."""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Rotating lighter.log (1 MB x 2 backups). pythonw.exe sets sys.stdout/sys.stderr to None,
# which crashes uvicorn's default logger; they are routed into logging instead of holding an
# open handle on lighter.log (an open handle would block rotation renames on Windows).
from .logging_setup import logging_status, redirect_missing_std_streams, setup_logging

setup_logging()
redirect_missing_std_streams()

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .ambient import list_monitors
from . import autostart
from .app_profiles import AppProfileWatcher
from .effects import LightingEngine
from .external_leds import ExternalLEDBridge
from .hotkeys import HotkeyManager
from .openrgb_bridge import OpenRGBBridge
from .presets import PresetStore
from . import presets as presets_mod
from . import quick_presets
from .scheduler import DailyScheduler
from .telemetry import TelemetryReader
from .themes import THEMES
from .usb_watcher import UsbHotplugWatcher
from . import favorite as favorite_mod
from .favorite import FavoriteStore
from .device_controls import DeviceControlStore
from .game_mode import GAME_MODE_PRESET, GameModeStore
from .recovery import AutoRecoveryWatcher
from .status_lighting import EVENTS as STATUS_EVENTS, StatusLightingManager
from . import scenes as scenes_mod
from .away_mode import AwayModeManager
from . import custom_scenes as custom_mod
from .custom_scenes import CustomSceneStore
from .scene_editor import SceneEditor
from .known_devices import KnownDeviceTracker
from .themes import THEMES_BY_ID as _DUP_THEMES_BY_ID

APP_VERSION = "3.3.0"

STATIC_DIR = Path(__file__).resolve().parent / "static"

bridge = OpenRGBBridge(host="127.0.0.1", port=6742)
telemetry = TelemetryReader(cache_seconds=0.75)
engine = LightingEngine(bridge=bridge, telemetry=telemetry)
hotkeys = HotkeyManager(apply_settings=engine.update_settings, get_state=engine.get_state)
STATE_DIR = PROJECT_ROOT / "state"
presets = PresetStore(STATE_DIR)
favorite = FavoriteStore(STATE_DIR)
external_leds = ExternalLEDBridge(STATE_DIR)
app_profiles = AppProfileWatcher(STATE_DIR, apply_settings=engine.update_settings)
engine.frame_listeners.append(external_leds.push)
device_controls = DeviceControlStore(STATE_DIR)
bridge.device_controls = device_controls
game_mode = GameModeStore(STATE_DIR)
status_lighting = StatusLightingManager(STATE_DIR, engine)
away_mode = AwayModeManager(STATE_DIR, engine, game_mode_active=lambda: game_mode.is_active())
custom_scenes = CustomSceneStore(STATE_DIR)
scene_editor = SceneEditor(engine, game_mode=game_mode)


# ------------------------------------------------------------------ v2.2: quick presets + daily schedule
SAVED_PREFIXES = ("preset:", "saved:")


def _saved_look_name(target: str) -> Optional[str]:
    # v2.4: "preset:<name>" (canonical) or legacy "saved:<name>" -> <name>; None if not a saved-look ref.
    t = str(target or "").strip()
    low = t.lower()
    for pre in SAVED_PREFIXES:
        if low.startswith(pre):
            return t[len(pre):].strip()
    return None


def _find_saved_look(name: str) -> Optional[str]:
    # Exact match first, then case-insensitive.
    if presets.get(name) is not None:
        return name
    for p in presets.list().get("presets", []):
        if str(p.get("name", "")).lower() == name.lower():
            return str(p["name"])
    return None


def _preset_display_name(target: str) -> str:
    t = str(target or "").strip()
    if t.lower().startswith("detached:"):
        return "Not linked (schedule time skipped)"
    sid = scenes_mod.normalize_scene(t)
    if sid == scenes_mod.FAVORITE_ID:
        try:
            return "Favorite (" + str(favorite_info().get("name") or "Christmas Eve") + ")"
        except Exception:
            return "Favorite"
    if sid is not None and (t.lower().startswith("scene:") or (sid in scenes_mod.SCENE_BY_ID and not _find_saved_look(t))):
        return str(scenes_mod.SCENE_BY_ID[sid]["name"])
    cid = custom_mod.custom_id_from_ref(t)
    if cid is not None:
        cs = custom_scenes.get(cid)
        return str(cs["name"]) if cs else "Deleted custom scene"
    saved = _saved_look_name(t)
    if saved is not None:
        return _find_saved_look(saved) or saved
    qid = quick_presets.normalize_id(t[6:] if t.lower().startswith("quick:") else t)
    if qid and not t.lower().startswith("theme:"):
        return str(quick_presets.QUICK_BY_ID[qid]["name"])
    if t.lower().startswith("theme:"):
        tid = t[6:]
        return str(THEMES_BY_ID.get(tid, {}).get("name", tid))
    if presets.get(t) is not None:
        return t
    if t in THEMES_BY_ID:
        return str(THEMES_BY_ID[t].get("name", t))
    return t


def _apply_saved_look(name: str) -> Dict[str, Any]:
    real = _find_saved_look(name)
    preset = presets.get(real) if real else None
    if preset is None:
        # Graceful: the saved look was deleted after the schedule was set. Leave the lights as they are.
        logging.getLogger("lighter.schedule").info("Daily Schedule: saved look '%s' no longer exists; skipped", name)
        return {"ok": False, "skipped": True, "reason": "Saved look not found: " + name}
    return engine.update_settings(PresetStore.to_settings(preset))


def _clear_game_mode_for_manual_look() -> None:
    if game_mode.is_active():
        game_mode.clear_active()
        engine.update_settings({"ambient_vivid_floor": False})


def _apply_custom_scene(cid: str) -> Dict[str, Any]:
    cs = custom_scenes.get(cid)
    if cs is None:
        # Graceful: custom scene deleted after it was scheduled/starred. Leave the lights as they are.
        logging.getLogger("lighter.scenes").info("Custom scene '%s' no longer exists; skipped", cid)
        return {"ok": False, "skipped": True, "reason": "Custom scene not found: " + cid}
    state = engine.update_settings(custom_mod.scene_settings(cs))
    return {"ok": True, "applied": "custom:" + cid, "name": cs["name"], "state": state}


def apply_schedule_target(target: str) -> Dict[str, Any]:
    if str(target or "").strip().lower().startswith("detached:"):
        return {"ok": False, "skipped": True, "reason": "This schedule time is not linked to a saved look"}
    # Apply a scene, the Favorite Look, a quick preset, a saved look ("preset:Name", "saved:Name" or bare name) or a theme.
    t = str(target or "").strip()
    low = t.lower()
    sid = scenes_mod.normalize_scene(t)
    if sid == scenes_mod.FAVORITE_ID:
        return apply_favorite()
    if sid is not None and (low.startswith("scene:") or (sid in scenes_mod.SCENE_BY_ID and not _find_saved_look(t))):
        return scenes_mod.apply(engine, sid)
    cid = custom_mod.custom_id_from_ref(t)
    if cid is not None:
        return _apply_custom_scene(cid)
    if low.startswith("quick:"):
        return quick_presets.apply(engine, t[6:])
    saved = _saved_look_name(t)
    if saved is not None:
        return _apply_saved_look(saved)
    if low.startswith("theme:"):
        tid = t[6:]
        if tid not in THEMES_BY_ID:
            raise KeyError("Theme not found: " + tid)
        return engine.update_settings({"mode": "theme", "theme_id": tid})
    if quick_presets.normalize_id(t):
        return quick_presets.apply(engine, t)
    if _find_saved_look(t):
        return _apply_saved_look(t)
    if t in THEMES_BY_ID:
        return engine.update_settings({"mode": "theme", "theme_id": t})
    raise KeyError("Unknown preset: " + t)


def validate_schedule_target(target: str) -> str:
    """Normalize a schedule target; raise ValueError if it is not a known scene, quick preset or saved look."""
    t = str(target or "").strip()
    low = t.lower()
    if low.startswith("detached:"):
        return t
    sid = scenes_mod.normalize_scene(t)
    if sid == scenes_mod.FAVORITE_ID:
        return "favorite"
    if sid is not None and (low.startswith("scene:") or (sid in scenes_mod.SCENE_BY_ID and not _find_saved_look(t))):
        return "scene:" + sid
    cid = custom_mod.custom_id_from_ref(t)
    if cid is not None:
        # A custom scene deleted after it was scheduled stays stored (shown as missing, skipped when due).
        return "scene:custom:" + cid
    if low.startswith("scene:custom"):
        raise ValueError("Unknown custom scene: " + t)
    saved = _saved_look_name(t)
    if saved is not None:
        if not saved:
            raise ValueError("Pick a saved look for this schedule time")
        real = _find_saved_look(saved)
        # A look deleted after it was scheduled stays stored (shown as missing, skipped when due).
        return "preset:" + (real or saved)
    if low.startswith("quick:"):
        t = t[6:]
    qid = quick_presets.normalize_id(t)
    if qid:
        return str(qid)
    if low.startswith("theme:") and t[6:] in THEMES_BY_ID:
        return t  # legacy theme targets stay valid
    real = _find_saved_look(t)
    if real is not None:
        return "preset:" + real
    if t in THEMES_BY_ID:
        return t
    raise ValueError("Unknown schedule preset: " + t + " (choose a Scene, your Favorite, a Quick Preset or one of Your Saved Looks)")


def schedule_options() -> Dict[str, Any]:
    quick = [{"id": p["id"], "value": p["id"], "name": p["name"]} for p in quick_presets.QUICK_PRESETS]
    looks = [{"name": p["name"], "value": "preset:" + p["name"]} for p in presets.list().get("presets", [])]
    scenes = [{"id": s["id"], "value": "scene:" + s["id"], "name": s["name"]} for s in scenes_mod.SCENES]
    for cs in custom_scenes.list():
        scenes.append({"id": "custom:" + cs["id"], "value": "scene:custom:" + cs["id"], "name": cs["name"], "custom": True})
    scenes.append({"id": "favorite", "value": "favorite", "name": "Favorite"})
    themes = [{"id": t.get("id"), "value": "theme:" + str(t.get("id")), "name": t.get("name")} for t in THEMES]
    return {"quick_presets": quick, "saved_looks": looks, "scenes": scenes, "themes": themes}


def schedule_target_missing(target: str) -> bool:
    t = str(target or "").strip()
    low = t.lower()
    if low.startswith("detached:"):
        return False
    sid = scenes_mod.normalize_scene(t)
    if sid is not None and (sid == scenes_mod.FAVORITE_ID or low.startswith("scene:")
                            or (sid in scenes_mod.SCENE_BY_ID and not _find_saved_look(t))):
        return False
    cid = custom_mod.custom_id_from_ref(t)
    if cid is not None:
        return custom_scenes.get(cid) is None
    saved = _saved_look_name(t)
    if saved is not None:
        return _find_saved_look(saved) is None
    if low.startswith("theme:"):
        return t[6:] not in _DUP_THEMES_BY_ID
    if low.startswith("quick:"):
        return not bool(quick_presets.normalize_id(t[6:]))
    if quick_presets.normalize_id(t) or _find_saved_look(t) or t in _DUP_THEMES_BY_ID:
        return False
    return True


def schedule_target_warning(rule: Dict[str, Any]) -> Optional[str]:
    t = str(rule.get("preset") or "")
    if t.lower().startswith("detached:"):
        return "This time is not linked to a saved look. Pick a scene or look to use this time."
    if t == "favorite" and rule.get("fallback_from"):
        return "The scene '%s' was deleted. This time uses your Favorite Look instead." % rule["fallback_from"]
    if schedule_target_missing(t):
        return "This scene or saved look is no longer available. This time will use your Favorite Look instead."
    return None


def apply_scheduled_row(target: str) -> Dict[str, Any]:
    if str(target or "").strip().lower().startswith("detached:"):
        return apply_schedule_target(target)
    if schedule_target_missing(target):
        logging.getLogger("lighter.schedule").info("Daily Schedule: '%s' is missing; using Favorite", target)
        return apply_favorite()
    result = apply_schedule_target(target)
    if isinstance(result, dict) and result.get("skipped"):
        return apply_favorite()
    return result


from .themes import THEMES_BY_ID  # noqa: E402

scheduler = DailyScheduler(
    STATE_DIR,
    apply_target=apply_scheduled_row,
    preset_name=_preset_display_name,
    validate_target=validate_schedule_target,
    options=schedule_options,
)

from .scene_history import SceneHistory  # noqa: E402
scene_history = SceneHistory(sys.modules[__name__])

_usb_log = logging.getLogger("lighter.usb_watcher")


def _usb_hotplug_rescan(added: set) -> None:
    """USB hot-plug: reconnect/rescan OpenRGB (same routine as the Rescan button) and
    re-apply Direct mode + the active lighting on the next engine frame."""
    before = len(bridge.list_devices())
    ok = bridge.connect(auto_launch=True)
    bridge.reapply_direct_mode()
    after = bridge.list_devices()
    _usb_log.info(
        "USB hot-plug rescan done: connected=%s devices %d -> %d (%s)",
        ok, before, len(after), ", ".join(d.get("name", "?") for d in after),
    )


usb_watcher = UsbHotplugWatcher(on_rescan=_usb_hotplug_rescan)

_rec_log = logging.getLogger("lighter.recovery")


def _recovery_get_health() -> Dict[str, Any]:
    st = bridge.status()
    return {
        "connected": bool(st.get("connected")),
        "devices": bridge.list_devices(),
    }


def _recovery_reapply_look() -> str:
    """Re-apply the active look (or Alan's Favorite Look if active look is missing/empty)."""
    try:
        st = engine.get_state()
        mode = str(st.get("mode") or "")
        if mode in ("theme", "ambient", "pc_status", "audio", "music"):
            # Re-push current settings so the engine immediately renders and syncs
            engine.update_settings({"mode": mode, "brightness": int(st.get("brightness", 100))})
            return _preview_label(engine.get_state()) or mode
    except Exception as exc:
        _rec_log.warning("Active look re-apply failed, falling back to Favorite Look: %s", exc)
    fav = _apply_favorite_look()
    return str(fav.get("name") or favorite_mod.DEFAULT_FAVORITE_NAME)


def _run_auto_recovery(reason: str) -> Dict[str, Any]:
    connected = bridge.connect(auto_launch=True)
    bridge.reapply_direct_mode()
    time.sleep(0.25)
    devices = bridge.list_devices()
    enabled = [d for d in devices if d.get("enabled", True)]
    direct = [d for d in enabled if d.get("direct_ready") and not d.get("error")]
    is_conn = bool(bridge.status().get("connected"))
    restored_look = _recovery_reapply_look()
    return {
        "ok": bool(connected and is_conn and len(devices) > 0 and len(direct) == len(enabled)),
        "devices_after": len(devices),
        "direct_count": len(direct),
        "restored_look": restored_look,
    }


recovery_watcher = AutoRecoveryWatcher(
    state_dir=STATE_DIR,
    get_health=_recovery_get_health,
    recover_fn=_run_auto_recovery,
)


known_devices = KnownDeviceTracker(
    state_dir=STATE_DIR,
    recovery_log=recovery_watcher.log,
    get_inventory=bridge.device_inventory,
    rescan=bridge.readonly_rescan,
    project_root=PROJECT_ROOT,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if os.name == "nt":
        try:
            from .openrgb_logs import prune_openrgb_logs
            res = prune_openrgb_logs(keep=3)
            if res.get("deleted"):
                logging.getLogger("lighter").info("Pruned %d old OpenRGB logs", len(res["deleted"]))
        except Exception:
            pass
    bridge.connect(auto_launch=True)
    bridge.start_watchdog()
    if engine.mode == "audio":
        engine.audio.start()
    engine.start()
    start_syswatch_watcher()
    hotkeys.start()
    external_leds.start()
    app_profiles.start()
    scheduler.start()
    usb_watcher.start()
    recovery_watcher.start()
    status_lighting.start()
    away_mode.start()
    scene_editor.start()
    known_devices.start()
    scene_history.start()
    try:
        yield
    finally:
        scene_history.stop()
        known_devices.stop()
        scene_editor.stop()
        away_mode.stop()
        status_lighting.stop()
        recovery_watcher.stop()
        usb_watcher.stop()
        scheduler.stop()
        app_profiles.stop()
        external_leds.stop()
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
                    prev = syswatch_status.get("file_alert")
                    if not isinstance(prev, dict) or prev != data:
                        # Only stamp "seen" time when the file content actually changes.
                        syswatch_status["file_alert_seen_epoch"] = time.time()
                    syswatch_status["file_alert"] = dict(data)
                    alert_id = data.get("alert_id", data.get("id"))
                    alert_id = None if alert_id is None else str(alert_id)
                    if first:
                        # Baseline: don't re-flash an alert that existed before Lighter started.
                        seen_id = alert_id
                        first = False
                        status_lighting.baseline_syswatch_file(data)
                    elif alert_id is not None and alert_id != seen_id:
                        seen_id = alert_id
                        severity = str(data.get("severity", data.get("level", ""))).strip().lower()
                        if severity in ("critical", "error", "warning"):
                            # v2.8: bright crimson-and-amber status pulse (shared dedupe with the API poller).
                            if status_lighting.note_syswatch_alert(data, source="syswatch-file"):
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


app = FastAPI(title="Lighter", version=APP_VERSION, lifespan=lifespan)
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
    ambient_monitor: Optional[int] = Field(default=None, ge=0, le=16)
    ambient_vibrancy: Optional[float] = Field(default=None, ge=1.0, le=2.5)
    ambient_spatial: Optional[bool] = None
    audio_band_split: Optional[bool] = None
    audio_device: Optional[Union[str, int]] = None
    audio_sensitivity: Optional[float] = Field(default=None, ge=0.5, le=3.0)


class PresetSave(BaseModel):
    name: str


class AutoProfilesUpdate(BaseModel):
    enabled: Optional[bool] = None
    rules: Optional[List[Dict[str, Any]]] = None
    add: Optional[Dict[str, Any]] = None
    remove: Optional[str] = None


class ExternalLEDAdd(BaseModel):
    kind: str = "wled"
    ip: str
    name: str = ""
    protocol: str = "json"


class DeviceToggle(BaseModel):
    enabled: bool


class AlertRequest(BaseModel):
    level: str = "info"
    message: str = "Alert triggered"
    duration: float = Field(default=6.0, ge=1.0, le=60.0)


class AutoStartUpdate(BaseModel):
    enabled: bool


# v2.1: most recent alert received through POST /api/alert (shown on the SysWatch Alerts card)
_api_alert_lock = threading.Lock()
_last_api_alert: Dict[str, Any] = {}


@app.get("/")
def index() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/api/health")
def health() -> Dict[str, Any]:
    return {
        "ok": True,
        "app": "Lighter",
        "version": APP_VERSION,
        "openrgb": bridge.status(),
        "syswatch_watcher": syswatch_status,
    }


@app.get("/api/state")
def get_state() -> Dict[str, Any]:
    state = dict(engine.get_state())
    try:
        from .remote_bind import get_remote_status

        remote = get_remote_status()
    except Exception:
        remote = {"local_url": "http://127.0.0.1:8742", "tailscale_url": None, "tailscale_bound": False}
    state["tailscale_url"] = remote.get("tailscale_url")
    state["remote"] = remote
    # v2.2: live status strip fields (same payload locally and over Tailscale)
    devices = state.get("devices") or []
    total = len(devices)
    ready = sum(1 for d in devices if d.get("direct_ready") and not d.get("error"))
    synced = sum(1 for d in devices if d.get("enabled", True))
    orgb = state.get("openrgb") or {}
    if orgb.get("connected") and total:
        rgb_label = "%d/%d RGB Ready" % (ready, total)
    elif orgb.get("connected"):
        rgb_label = "0 RGB devices"
    else:
        rgb_label = "Preview Mode"
    active_qp = quick_presets.detect_active(state)
    state["rgb_status"] = {
        "ready": ready,
        "total": total,
        "synced": synced,
        "label": rgb_label,
        "openrgb_connected": bool(orgb.get("connected")),
        "openrgb_label": ("OpenRGB connected" if orgb.get("connected") else "OpenRGB offline (Preview Mode)"),
    }
    state["active_quick_preset"] = active_qp
    state["active_quick_preset_name"] = (
        str(quick_presets.QUICK_BY_ID[active_qp]["name"]) if active_qp else None
    )
    state["version"] = APP_VERSION
    # v2.5: live color preview + favorite look
    try:
        state["preview"] = build_preview(state)
    except Exception:
        state["preview"] = {"colors": list(state.get("preview_colors") or []), "style": state.get("style"),
                            "mode": state.get("mode"), "brightness": state.get("brightness"),
                            "speed": state.get("speed"), "label": ""}
    try:
        state["favorite"] = favorite_info()
    except Exception:
        state["favorite"] = None
    state["game_mode"] = game_mode.state_summary()
    try:
        state["active_scene"] = _detect_active_scene(state)
    except Exception:
        state["active_scene"] = None
    try:
        state["scene_editor"] = {"active": scene_editor.is_active()}
    except Exception:
        state["scene_editor"] = None
    try:
        state["away_mode"] = away_mode.state_summary()
    except Exception:
        state["away_mode"] = None
    try:
        sch = scheduler.status()
        state["schedule"] = {"enabled": sch.get("enabled"), "summary": sch.get("summary"), "next_run": sch.get("next_run"),
                                 "next": sch.get("next"), "skip": sch.get("skip")}
    except Exception:
        state["schedule"] = None
    state["recovery"] = recovery_watcher.status(recent_limit=3)
    state["usb_watcher"] = usb_watcher.status()
    state["logging"] = logging_status()
    return state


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


# ------------------------------------------------------------------ v2.4: one-click Re-Sync All Lights
@app.post("/api/devices/resync")
def resync_devices() -> Dict[str, Any]:
    """Full OpenRGB reconnect/rescan, Direct mode on every enabled device, then re-apply the active lighting."""
    bridge.connect(auto_launch=True)
    bridge.reapply_direct_mode()
    # The engine loop runs ~16 FPS; give it a moment to resend the active mode/theme/colors.
    time.sleep(0.25)
    devices = bridge.list_devices()
    enabled = [d for d in devices if d.get("enabled", True)]
    direct = [d for d in enabled if d.get("direct_ready") and not d.get("error")]
    st = engine.get_state()
    return {
        "ok": bool(bridge.status().get("connected")),
        "device_count": len(devices),
        "enabled_count": len(enabled),
        "direct_count": len(direct),
        "devices": devices,
        "openrgb": bridge.status(),
        "active": {"mode": st.get("mode"), "theme_id": st.get("theme_id"), "style": st.get("style"),
                   "brightness": st.get("brightness")},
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
    if game_mode.is_active():
        game_mode.clear_active()
        payload.setdefault("ambient_vivid_floor", False)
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
    with _api_alert_lock:
        _last_api_alert.clear()
        _last_api_alert.update({
            "category": "alert",
            "severity": entry["level"],
            "detail": entry["message"],
            "suggested_color": _alert_hex(entry["level"]),
            "timestamp": entry["timestamp"],
            "epoch": entry["epoch"],
            "source": "api/alert",
        })
    return {"ok": True, "alert": entry}


@app.get("/api/alerts")
def get_alerts() -> Dict[str, Any]:
    return {"alerts": engine.get_alerts()}


# ------------------------------------------------------------------ v2: monitors
@app.get("/api/monitors")
def get_monitors() -> Dict[str, Any]:
    return list_monitors()


# ------------------------------------------------------------------ v2: presets
def _decorate_presets(data: Dict[str, Any]) -> Dict[str, Any]:
    # v2.3: add display-only fields (subtitle, swatches, active). Existing fields are unchanged.
    try:
        state = engine.get_state()
    except Exception:
        state = {}
    active_name = None
    for p in data.get("presets", []):
        p.update(presets_mod.describe(p))
        p["active"] = bool(state) and presets_mod.matches_state(p, state)
        if p["active"] and active_name is None:
            active_name = p.get("name")
    for p in data.get("presets", []):
        p["active"] = p.get("name") == active_name
    data["active"] = active_name
    # v2.5: mark the starred favorite look (display only)
    try:
        fav = _favorite_saved_name()
    except Exception:
        fav = None
    for p in data.get("presets", []):
        p["favorite"] = fav is not None and p.get("name") == fav
    data["favorite"] = fav
    return data


@app.get("/api/presets")
def get_presets() -> Dict[str, Any]:
    return _decorate_presets(presets.list())


@app.post("/api/presets")
@scene_history.track("save")
def save_preset(body: PresetSave) -> Dict[str, Any]:
    try:
        saved = presets.save_from_state(body.name, engine.get_state())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "preset": saved, **_decorate_presets(presets.list())}


@app.post("/api/presets/{name}/apply")
def apply_preset(name: str) -> Dict[str, Any]:
    preset = presets.get(name)
    if preset is None:
        raise HTTPException(status_code=404, detail="Preset not found")
    state = engine.update_settings(PresetStore.to_settings(preset))
    return {"ok": True, "applied": name, "state": state}


@app.delete("/api/presets/{name}")
@scene_history.track("delete")
def delete_preset(name: str) -> Dict[str, Any]:
    trash = scene_history.stash("saved_look", name)
    ok = presets.delete(name)
    if ok:
        # v2.5: deleting the starred look falls back to the default Christmas Eve favorite.
        favorite.clear_if(name)
    scene_history.finish_stash(trash)
    return {"ok": ok, **_decorate_presets(presets.list())}


# ------------------------------------------------------------------ v2.5: live color preview


def _preview_label(state: Dict[str, Any]) -> str:
    mode = state.get("mode")
    if state.get("alert_active"):
        return "Alert Flash"
    if mode == "theme":
        if state.get("theme_id") == "stealth_off" and not state.get("use_custom_colors"):
            return "Stealth Off"
        if state.get("use_custom_colors"):
            name = "Custom Colors"
        else:
            tid = str(state.get("theme_id") or "")
            name = str(THEMES_BY_ID.get(tid, {}).get("name", tid) or "Theme")
        style = str(state.get("style") or "wave")
        return name + " \u00b7 " + style.replace("_", " ").title()
    if mode == "ambient":
        if game_mode.is_active():
            return "Game Mode \u00b7 Vivid Screen Sync"
        return "Screen Sync" + (" \u00b7 Spatial" if state.get("ambient_spatial", True) else "")
    if mode == "pc_status":
        tel = state.get("telemetry") or {}
        return "PC Status" + (" \u00b7 " + str(tel.get("status_label")) if tel.get("status_label") else "")
    if mode in ("audio", "music"):
        return "Audio Reactive" + (" \u00b7 Band-Split" if state.get("audio_band_split") else "")
    return str(mode or "")


def build_preview(state: Dict[str, Any]) -> Dict[str, Any]:
    colors = [str(c).upper() for c in (state.get("preview_colors") or []) if c]
    mode = state.get("mode")
    stealth = (mode == "theme" and state.get("theme_id") == "stealth_off" and not state.get("use_custom_colors"))
    brightness = state.get("brightness")
    if stealth or brightness == 0:
        if not colors or stealth:
            colors = ["#000000"] * max(8, len(colors))
    if not colors:
        colors = ["#FF1414", "#00E640"]
    audio = state.get("audio") or {}
    energy = None
    if mode in ("audio", "music"):
        try:
            energy = round(float(audio.get("energy") or 0.0), 3)
        except Exception:
            energy = 0.0
    return {
        "colors": colors,
        "style": state.get("style"),
        "mode": mode,
        "brightness": brightness,
        "speed": state.get("speed"),
        "label": _preview_label(state),
        "stealth_off": bool(stealth or brightness == 0),
        "alert_active": bool(state.get("alert_active")),
        "energy": energy,
    }


# ------------------------------------------------------------------ v2.5: favorite look
def _favorite_custom_scene() -> Optional[Dict[str, Any]]:
    """Starred custom scene (favorite stored as 'scene:custom:<id>') if it still exists."""
    starred = favorite.get()
    cid = custom_mod.custom_id_from_ref(starred) if starred else None
    return custom_scenes.get(cid) if cid else None


def _favorite_saved_name() -> Optional[str]:
    """Starred saved look name if it still exists, else None (default favorite)."""
    starred = favorite.get()
    if not starred:
        return None
    if custom_mod.custom_id_from_ref(starred) is not None:
        if _favorite_custom_scene() is None:
            favorite.set(None)
        return None
    real = _find_saved_look(starred)
    if real is None:
        # Starred look disappeared (e.g. presets.json edited by hand): clean up and fall back.
        favorite.set(None)
        return None
    return real


def favorite_info() -> Dict[str, Any]:
    cs = _favorite_custom_scene()
    if cs is not None:
        pub = custom_mod.CustomSceneStore.public(cs)
        return {
            "preset": "scene:custom:" + cs["id"],
            "name": cs["name"],
            "is_default": False,
            "is_custom_scene": True,
            "subtitle": pub["description"].replace("Your custom scene: ", "Custom scene \u00b7 ").capitalize(),
            "swatches": pub["swatches"],
            "default_name": favorite_mod.DEFAULT_FAVORITE_NAME,
        }
    real = _favorite_saved_name()
    if real is not None:
        look = presets.get(real) or {}
        desc = presets_mod.describe(look)
        return {
            "preset": real,
            "name": real,
            "is_default": False,
            "subtitle": desc.get("subtitle", ""),
            "swatches": desc.get("swatches", []),
            "default_name": favorite_mod.DEFAULT_FAVORITE_NAME,
        }
    return {
        "preset": None,
        "name": favorite_mod.DEFAULT_FAVORITE_NAME,
        "is_default": True,
        "subtitle": "Crimson & Emerald \u00b7 Wave \u00b7 100%",
        "swatches": list(favorite_mod.DEFAULT_FAVORITE_SWATCHES),
        "default_name": favorite_mod.DEFAULT_FAVORITE_NAME,
    }


class FavoriteUpdate(BaseModel):
    preset: Optional[str] = None


@app.get("/api/favorite")
def get_favorite() -> Dict[str, Any]:
    return favorite_info()


@app.post("/api/favorite")
def set_favorite(body: FavoriteUpdate) -> Dict[str, Any]:
    name = (body.preset or "").strip()
    if not name or name.lower() == "default":
        favorite.set(None)
        return {"ok": True, **favorite_info()}
    cid = custom_mod.custom_id_from_ref(name)
    if cid is not None:
        if custom_scenes.get(cid) is None:
            raise HTTPException(status_code=404, detail="Custom scene not found: " + name)
        favorite.set("scene:custom:" + cid)
        return {"ok": True, **favorite_info()}
    saved = _saved_look_name(name)
    if saved is not None:
        name = saved
    real = _find_saved_look(name)
    if real is None and name.lower() in ("christmas eve", "christmas_eve"):
        favorite.set(None)
        return {"ok": True, **favorite_info()}
    if real is None:
        raise HTTPException(status_code=404, detail="Saved look not found: " + name)
    favorite.set(real)
    return {"ok": True, **favorite_info()}


@app.post("/api/favorite/apply")
def apply_favorite() -> Dict[str, Any]:
    cs = _favorite_custom_scene()
    if cs is not None:
        state = engine.update_settings(custom_mod.scene_settings(cs))
        return {"ok": True, "applied": cs["name"], "source": "custom_scene", "favorite": favorite_info(), "state": state}
    real = _favorite_saved_name()
    if real is not None:
        look = presets.get(real)
        if look is not None:
            state = engine.update_settings(PresetStore.to_settings(look))
            return {"ok": True, "applied": real, "source": "saved", "favorite": favorite_info(), "state": state}
    state = engine.update_settings(dict(favorite_mod.DEFAULT_FAVORITE_SETTINGS))
    return {"ok": True, "applied": favorite_mod.DEFAULT_FAVORITE_NAME, "source": "default",
            "favorite": favorite_info(), "state": state}


# ------------------------------------------------------------------ v2.5: export / import saved looks
@app.get("/api/presets/export")
def export_presets() -> Response:
    payload = {
        "version": APP_VERSION,
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "favorite": _favorite_saved_name(),
        "presets": presets_mod.export_map(presets),
    }
    return Response(
        content=json.dumps(payload, indent=2),
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="lighter-looks.json"'},
    )


def _bad_import(msg: str) -> JSONResponse:
    return JSONResponse(status_code=400, content={"ok": False, "detail": msg})


@app.post("/api/presets/import")
async def import_presets(request: Request):
    raw = await request.body()
    if len(raw) > 1_000_000:
        return _bad_import("That file is too large to be a Lighter looks backup")
    try:
        data = json.loads(raw.decode("utf-8-sig") or "null")
    except Exception:
        return _bad_import("That file is not valid JSON")
    if not isinstance(data, dict):
        return _bad_import("Expected a Lighter looks backup (a JSON object)")

    fav_present = False
    fav_value: Any = None
    if "presets" in data and isinstance(data.get("presets"), (dict, list)):
        src = data["presets"]
        fav_present = "favorite" in data
        fav_value = data.get("favorite")
    elif "presets" in data:
        return _bad_import("'presets' must be an object of saved looks")
    else:
        src = data

    entries: List[Any] = []
    if isinstance(src, dict):
        entries = list(src.items())
    elif isinstance(src, list):
        for item in src:
            if not isinstance(item, dict) or "name" not in item:
                return _bad_import("Each saved look in the list needs a name")
            entries.append((item.get("name"), {k: v for k, v in item.items() if k != "name"}))
    else:
        return _bad_import("Saved looks must be a JSON object")
    if len(entries) > 500:
        return _bad_import("Too many saved looks in one file (max 500)")

    clean: Dict[str, Dict[str, Any]] = {}
    try:
        for name, look in entries:
            if isinstance(look, dict):
                look = {k: v for k, v in look.items() if k != "name"}
            clean_look = presets_mod.validate_import_look(name, look)
            clean[str(name).strip()] = clean_look
    except ValueError as exc:
        return _bad_import(str(exc))

    def _apply_import():
        presets_mod.merge_looks(presets, clean)

        if fav_present:
            if fav_value is None or (isinstance(fav_value, str) and not fav_value.strip()):
                favorite.set(None)
            elif isinstance(fav_value, str):
                real = _find_saved_look(fav_value.strip())
                if real is not None:
                    favorite.set(real)
            elif isinstance(fav_value, dict) and isinstance(fav_value.get("preset"), str):
                real = _find_saved_look(fav_value["preset"].strip())
                if real is not None:
                    favorite.set(real)

    scene_history.run_tracked("import", _apply_import, (), {})

    total = len(presets.list().get("presets", []))
    return {
        "ok": True,
        "imported_count": len(clean),
        "total_count": total,
        "names": list(clean.keys()),
        "favorite": _favorite_saved_name(),
        **_decorate_presets(presets.list()),
    }


# ------------------------------------------------------------------ v2: auto profiles
@app.get("/api/auto-profiles")
def get_auto_profiles() -> Dict[str, Any]:
    return app_profiles.status()


@app.post("/api/auto-profiles")
def update_auto_profiles(body: AutoProfilesUpdate) -> Dict[str, Any]:
    return app_profiles.update(body.model_dump(exclude_none=True))


# ------------------------------------------------------------------ v2: external LEDs
@app.get("/api/external-leds")
def get_external_leds() -> Dict[str, Any]:
    return external_leds.list()


@app.post("/api/external-leds")
def add_external_led(body: ExternalLEDAdd) -> Dict[str, Any]:
    try:
        dev = external_leds.add(body.kind, body.ip, body.name, body.protocol)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "device": dev, **external_leds.list()}


@app.post("/api/external-leds/discover")
def discover_external_leds() -> Dict[str, Any]:
    return external_leds.discover()


@app.delete("/api/external-leds/{dev_id}")
def delete_external_led(dev_id: str) -> Dict[str, Any]:
    return {"ok": external_leds.remove(dev_id), **external_leds.list()}


@app.post("/api/external-leds/{dev_id}/toggle")
def toggle_external_led(dev_id: str) -> Dict[str, Any]:
    dev = external_leds.toggle(dev_id)
    if dev is None:
        raise HTTPException(status_code=404, detail="Device not found")
    return {"ok": True, "device": dev, **external_leds.list()}


@app.post("/api/external-leds/{dev_id}/test")
def test_external_led(dev_id: str) -> Dict[str, Any]:
    return external_leds.test(dev_id)


# ------------------------------------------------------------------ v2.1: auto-start with Windows
@app.get("/api/autostart")
def get_autostart() -> Dict[str, Any]:
    return autostart.status()


@app.post("/api/autostart")
def set_autostart(body: AutoStartUpdate) -> Dict[str, Any]:
    return autostart.set_enabled(body.enabled)


# ------------------------------------------------------------------ v2.1: SysWatch alerts card
_ALERT_HEX = {"critical": "#FF1E38", "error": "#FF1E38", "warning": "#FFB020", "info": "#38BDF8", "test": "#FF8C00"}


def _alert_hex(level: Any) -> str:
    return _ALERT_HEX.get(str(level or "").strip().lower(), "#38BDF8")


def _normalize_file_alert(data: Dict[str, Any]) -> Dict[str, Any]:
    severity = str(data.get("severity", data.get("level", "info")) or "info").strip().lower()
    parts = [str(data.get(k)).strip() for k in ("title", "detail", "message", "action") if data.get(k)]
    epoch = None
    for k in ("epoch", "timestamp_epoch", "time_epoch", "ts"):
        try:
            if data.get(k) is not None:
                epoch = float(data.get(k))
                break
        except Exception:
            pass
    timestamp = data.get("timestamp", data.get("time", data.get("created_at")))
    if epoch is None and isinstance(timestamp, str):
        try:
            from datetime import datetime

            epoch = datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp()
        except Exception:
            epoch = None
    if timestamp is None and epoch is not None:
        timestamp = time.strftime("%I:%M:%S %p", time.localtime(epoch))
    return {
        "id": data.get("alert_id", data.get("id")),
        "category": str(data.get("category", data.get("type", data.get("kind", "system"))) or "system"),
        "severity": severity,
        "detail": " - ".join(parts) or f"SysWatch {severity} alert",
        "suggested_color": str(data.get("suggested_color", data.get("color")) or _alert_hex(severity)),
        "timestamp": None if timestamp is None else str(timestamp),
        "epoch": epoch if epoch is not None else syswatch_status.get("file_alert_seen_epoch"),
        "source": "syswatch-file",
    }


@app.get("/api/syswatch/status")
def syswatch_alert_status() -> Dict[str, Any]:
    file_exists = False
    file_alert: Optional[Dict[str, Any]] = None
    file_error: Optional[str] = None
    try:
        file_exists = SYSWATCH_ALERT_PATH.exists()
        if file_exists:
            raw = json.loads(SYSWATCH_ALERT_PATH.read_text(encoding="utf-8-sig") or "{}")
            if isinstance(raw, dict) and raw:
                file_alert = _normalize_file_alert(raw)
    except Exception as exc:
        file_error = str(exc)
    with _api_alert_lock:
        api_alert = dict(_last_api_alert) if _last_api_alert else None

    candidates = [a for a in (file_alert, api_alert) if a]
    last_alert = None
    if candidates:
        last_alert = dict(max(candidates, key=lambda a: float(a.get("epoch") or 0.0)))

    state = engine.get_state()
    return {
        "connected": bool(syswatch_status.get("running")) and (file_exists or api_alert is not None),
        "watcher_running": bool(syswatch_status.get("running")),
        "file_exists": file_exists,
        "file": str(SYSWATCH_ALERT_PATH),
        "file_error": file_error,
        "last_alert": last_alert,
        "handled_from_file": int(syswatch_status.get("handled", 0) or 0),
        "alert_active": bool(state.get("alert_active")),
        "alert_remaining_s": state.get("alert_remaining_s", 0),
        "message": None if last_alert else "Listening for SysWatch alerts — no alerts yet",
    }


@app.post("/api/syswatch/test")
def syswatch_test_flash() -> Dict[str, Any]:
    before = engine.get_state()
    entry = engine.trigger_alert(level="test", message="SysWatch test flash", duration=2.0, color=(255, 140, 0))
    alert = {
        "category": "test",
        "severity": "info",
        "detail": "SysWatch ↔ Lighter test flash",
        "suggested_color": "#FF8C00",
        "timestamp": entry["timestamp"],
        "epoch": entry["epoch"],
        "source": "lighter-ui",
    }
    with _api_alert_lock:
        _last_api_alert.clear()
        _last_api_alert.update(alert)
    return {
        "ok": True,
        "alert": alert,
        "duration_s": 2.0,
        "restores_to": {"mode": before.get("mode"), "theme_id": before.get("theme_id"), "style": before.get("style")},
    }



# ------------------------------------------------------------------ v2.2: one-click quick presets
@app.get("/api/quick-presets")
def get_quick_presets() -> Dict[str, Any]:
    return quick_presets.public_list(engine.get_state())


@app.post("/api/quick-presets/{preset_id}/apply")
def apply_quick_preset(preset_id: str) -> Dict[str, Any]:
    try:
        res = quick_presets.apply(engine, preset_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Quick preset not found")
    res["active"] = quick_presets.detect_active(engine.get_state())
    return res


# ------------------------------------------------------------------ v2.2: optional daily schedule (off by default)
class ScheduleUpdate(BaseModel):
    enabled: Optional[bool] = None
    rules: Optional[List[Dict[str, Any]]] = None
    rows: Optional[List[Dict[str, Any]]] = None
    slots: Optional[List[Dict[str, Any]]] = None
    add: Optional[Dict[str, Any]] = None
    update: Optional[Dict[str, Any]] = None
    remove: Optional[str] = None


@app.get("/api/schedule")
def get_schedule() -> Dict[str, Any]:
    return scheduler.status()


class ScheduleSkip(BaseModel):
    key: Optional[str] = None


class SchedulePreview(BaseModel):
    rules: List[Dict[str, Any]]


@app.get("/api/schedule/next")
def get_schedule_next() -> Dict[str, Any]:
    st = scheduler.status()
    return {"enabled": st["enabled"], "next": st["next"], "next_run": st["next_run"],
            "summary": st["summary"], "skip": st["skip"], "paused_by": st["paused_by"]}


@app.post("/api/schedule/skip-next")
def skip_next_schedule(body: Optional[ScheduleSkip] = None) -> Dict[str, Any]:
    try:
        return scheduler.skip_next(body.key if body else None)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/schedule/unskip")
def unskip_schedule() -> Dict[str, Any]:
    return scheduler.unskip()


@app.post("/api/schedule/preview")
def preview_schedule(body: SchedulePreview) -> Dict[str, Any]:
    return scheduler.preview(body.rules)


@app.post("/api/schedule")
def update_schedule(body: ScheduleUpdate) -> Dict[str, Any]:
    try:
        return scheduler.update(body.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Schedule rule not found: " + str(exc).strip("'"))


# ------------------------------------------------------------------ v2.6: per-device quick brightness & mute
class DeviceControlUpdate(BaseModel):
    device_name: str
    brightness: Optional[float] = None
    muted: Optional[bool] = None


def _device_names() -> List[str]:
    try:
        return [str(d.get("name")) for d in bridge.list_devices()]
    except Exception:
        return []


def _controls_payload() -> Dict[str, Any]:
    out = device_controls.snapshot(_device_names())
    out["devices"] = bridge.list_devices()
    return out


@app.get("/api/devices/controls")
def get_device_controls() -> Dict[str, Any]:
    return _controls_payload()


@app.post("/api/devices/controls")
def set_device_control(body: DeviceControlUpdate) -> Dict[str, Any]:
    try:
        updated = device_controls.set(body.device_name, brightness=body.brightness, muted=body.muted)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    bridge.controls_changed()  # engine re-sends the active look with the new per-device scaling
    out = _controls_payload()
    out["ok"] = True
    out["device_name"] = body.device_name.strip()
    out["updated"] = updated
    return out


@app.post("/api/devices/controls/reset")
def reset_device_controls() -> Dict[str, Any]:
    device_controls.reset()
    bridge.controls_changed()
    out = _controls_payload()
    out["ok"] = True
    return out


# ------------------------------------------------------------------ v2.6: plain-English Lighting Health
def _listening_ports_8742() -> List[str]:
    """Local addresses currently listening on TCP 8742 (best effort; [] if it cannot be checked)."""
    addrs: List[str] = []
    try:
        if os.name == "nt":
            import subprocess as _sp
            out = _sp.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, timeout=8,
                          creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0)).stdout
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 4 and parts[0].upper() == "TCP" and parts[3].upper() == "LISTENING":
                    host, _, port = parts[1].rpartition(":")
                    if port == "8742":
                        addrs.append(host.strip("[]"))
        else:
            for proc_file, fam in (("/proc/net/tcp", 4), ("/proc/net/tcp6", 6)):
                try:
                    lines = Path(proc_file).read_text().splitlines()[1:]
                except Exception:
                    continue
                for line in lines:
                    parts = line.split()
                    if len(parts) < 4 or parts[3] != "0A":
                        continue
                    ip_hex, port_hex = parts[1].split(":")
                    if int(port_hex, 16) != 8742:
                        continue
                    if fam == 4:
                        b = bytes.fromhex(ip_hex)
                        addrs.append(".".join(str(x) for x in reversed(b)))
                    else:
                        addrs.append("::" if ip_hex == "0" * 32 else "ipv6:" + ip_hex)
    except Exception:
        return []
    return sorted(set(addrs))


@app.get("/api/health/summary")
def health_summary() -> Dict[str, Any]:
    checks: List[Dict[str, Any]] = []

    # 1. OpenRGB & RGB devices
    try:
        st = bridge.status()
        devices = bridge.list_devices()
        total = len(devices)
        direct = sum(1 for d in devices if d.get("direct_ready") and not d.get("error"))
        connected = bool(st.get("connected"))
        ok = connected and total > 0 and direct == total
        if not connected:
            detail = "OpenRGB is not connected. Click Reconnect OpenRGB."
        elif total == 0:
            detail = "OpenRGB is connected but no RGB devices were found. Click Re-Sync All Lights."
        elif ok:
            detail = "OpenRGB connected - %d/%d RGB devices synced in Direct mode" % (direct, total)
        else:
            detail = "OpenRGB connected - only %d/%d RGB devices in Direct mode. Click Re-Sync All Lights." % (direct, total)
    except Exception as exc:
        ok, detail = False, "Could not check OpenRGB: %s" % exc
    checks.append({"id": "openrgb", "label": "OpenRGB & RGB Devices", "ok": bool(ok), "detail": detail})

    # 2. Tailscale remote bind
    try:
        from .remote_bind import get_remote_status
        remote = get_remote_status()
    except Exception:
        remote = {}
    listeners = _listening_ports_8742()
    public = [a for a in listeners if not (a == "127.0.0.1" or a.startswith("100.") or a.startswith("::1"))]
    ts_ip = remote.get("tailscale_ip")
    ts_bound = bool(remote.get("tailscale_bound"))
    if public:
        ok = False
        detail = "Lighter is reachable on a public/LAN address (%s). It should only listen on this PC and Tailscale." % ", ".join(public)
    elif ts_bound and ts_ip:
        ok = True
        detail = "Private: 127.0.0.1:8742 + %s:8742 (Tailscale only, no public LAN)" % ts_ip
    else:
        ok = False
        detail = "Listening on 127.0.0.1:8742 only - Tailscale remote is not attached yet" + (
            " (%s)" % remote.get("last_error") if remote.get("last_error") else "")
    checks.append({"id": "tailscale", "label": "Tailscale Remote Bind", "ok": bool(ok), "detail": detail,
                   "listeners": listeners})

    # 3. Auto-Start
    try:
        a = autostart.status()
        on = bool(a.get("enabled"))
        detail = "On - Lighter starts with Windows" if on else "Off - Lighter will not start with Windows"
        if not a.get("supported", True):
            detail = "Off (Auto-Start is only available on Windows)"
        ok = on
    except Exception as exc:
        ok, detail = False, "Could not check Auto-Start: %s" % exc
    checks.append({"id": "autostart", "label": "Auto-Start with Windows", "ok": bool(ok), "detail": detail})

    # 4. Global hotkeys
    try:
        h = hotkeys.status()
        reg, tot = int(h.get("registered_count", 0)), int(h.get("total", 0))
        ok = tot > 0 and reg == tot
        detail = "%d/%d active" % (reg, tot)
        if not h.get("supported", True):
            detail += " (global hotkeys are only available on Windows)"
    except Exception as exc:
        ok, detail = False, "Could not check hotkeys: %s" % exc
    checks.append({"id": "hotkeys", "label": "Global Hotkeys", "ok": bool(ok), "detail": detail})

    # 5. USB hot-plug watcher
    try:
        u = usb_watcher.status()
        running = bool(u.get("running"))
        ok = running
        detail = ("Active - watching %d RGB USB devices for plug/unplug" % int(u.get("known_rgb_usb_count", 0))
                  if running else "Not running - USB plug/unplug will not auto-rescan")
    except Exception as exc:
        ok, detail = False, "Could not check the USB watcher: %s" % exc
    checks.append({"id": "usb_watcher", "label": "USB Hot-Plug Watcher", "ok": bool(ok), "detail": detail})

    # 6. Auto-Recovery Watcher (v2.7)
    try:
        rec = recovery_watcher.status(recent_limit=3)
        ok = bool(rec.get("running"))
        ev_n = int(rec.get("events_count", 0))
        if ok:
            detail = (
                "Active - watching for sleep/wake and drops (%d %s logged)"
                % (ev_n, "recovery" if ev_n == 1 else "recoveries")
                if ev_n else "Active - no drops, all lights steady"
            )
        else:
            detail = "Not running - sleep/wake auto-recovery is paused"
    except Exception as exc:
        ok, detail, rec = False, "Could not check auto-recovery: %s" % exc, {}
    checks.append({"id": "recovery", "label": "Auto-Recovery Watcher", "ok": bool(ok), "detail": detail})

    # 7. Known devices missing from OpenRGB (v3.1)
    try:
        missing_info = known_devices.status()
        missing = missing_info["missing"]
    except Exception:
        missing = []
    if missing:
        missing_detail = "; ".join("%s - %s" % (d["name"], d["last_seen_text"]) for d in missing)
        missing_detail += ". See Connected RGB Devices for steps to reconnect."
    else:
        missing_detail = "No known RGB devices are missing"
    checks.append({"id": "missing_devices", "label": "Missing RGB Devices", "ok": not missing,
                   "detail": missing_detail})

    healthy = all(c["ok"] for c in checks)
    return {
        "status": "healthy" if healthy else "attention",
        "version": APP_VERSION,
        "summary": ("Everything looks good - all lighting checks passed." if healthy
                    else "Some lighting checks need attention - see the list below."),
        "checks": checks,
        "recovery": rec,
        "missing_devices": missing,
        "missing_device_count": len(missing),
    }


@app.post("/api/openrgb/reconnect")
def reconnect_openrgb() -> Dict[str, Any]:
    """Safe OpenRGB SDK reconnect + Direct mode re-sync; the engine re-applies the active look."""
    connected = bridge.connect(auto_launch=True)
    bridge.reapply_direct_mode()
    time.sleep(0.25)
    devices = bridge.list_devices()
    direct = [d for d in devices if d.get("direct_ready") and not d.get("error")]
    is_conn = bool(bridge.status().get("connected"))
    return {
        "ok": bool(connected and is_conn),
        "connected": is_conn,
        "device_count": len(devices),
        "direct_count": len(direct),
        "devices": devices,
    }


# ------------------------------------------------------------------ v2.7: Auto-Recovery log & Game Mode
@app.get("/api/recovery/log")
def get_recovery_log() -> Dict[str, Any]:
    return recovery_watcher.status(recent_limit=10)


class GameModeUpdate(BaseModel):
    enabled: bool


def _set_game_mode(enabled: bool) -> Dict[str, Any]:
    if enabled:
        current = engine.get_state()
        gm = game_mode.activate(current)
        engine.update_settings(dict(GAME_MODE_PRESET))
        return {"ok": True, **gm, "state": get_state()}
    prev = game_mode.deactivate()
    if prev:
        restore_payload = dict(prev)
        restore_payload.pop("theme", None)
        restore_payload["ambient_vivid_floor"] = False
        engine.update_settings(restore_payload)
        restored = "previous_look"
    else:
        _apply_favorite_look()
        restored = "favorite"
    gm = game_mode.status()
    return {"ok": True, **gm, "restored": restored, "state": get_state()}


@app.get("/api/game-mode")
def get_game_mode() -> Dict[str, Any]:
    return game_mode.status()


@app.post("/api/game-mode")
def update_game_mode(body: GameModeUpdate) -> Dict[str, Any]:
    return _set_game_mode(bool(body.enabled))


@app.post("/api/game-mode/toggle")
def toggle_game_mode() -> Dict[str, Any]:
    return _set_game_mode(not game_mode.is_active())


def run() -> None:
    setup_logging()
    redirect_missing_std_streams()
    if sys.stderr is not None and getattr(sys.stderr, "isatty", lambda: False)():
        # Interactive console: also mirror logs to the terminal.
        if not any(type(h) is logging.StreamHandler for h in logging.getLogger().handlers):
            logging.getLogger().addHandler(logging.StreamHandler())
    logging.getLogger("lighter").info("Lighter starting (rotating log: %s)", logging_status())
    from .remote_bind import serve

    serve()


if __name__ == "__main__":
    run()

# ------------------------------------------------------------------ v2.8: Status Lighting
class StatusLightingUpdate(BaseModel):
    enabled: Optional[bool] = None
    events: Optional[Dict[str, Any]] = None
    syswatch_alert: Optional[Any] = None
    hub_sync: Optional[Any] = None


class StatusLightingEvent(BaseModel):
    event: str
    detail: Optional[str] = None


def _status_event_name(value: Any) -> str:
    return str(value or "").strip().lower()


@app.get("/api/status-lighting")
def get_status_lighting() -> Dict[str, Any]:
    return status_lighting.snapshot()


@app.post("/api/status-lighting")
async def set_status_lighting(request: Request) -> Dict[str, Any]:
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    return status_lighting.update(body)


@app.post("/api/status-lighting/test")
async def test_status_lighting(request: Request) -> Dict[str, Any]:
    try:
        body = await request.json()
    except Exception:
        body = {}
    event = _status_event_name((body or {}).get("event") if isinstance(body, dict) else "")
    if event not in STATUS_EVENTS:
        raise HTTPException(status_code=400, detail="event must be syswatch_alert or hub_sync")
    # Test previews always play, even if the event toggle is Off, so Alan can try them safely.
    return status_lighting.fire(event, detail="Test preview", source="lighter-ui", test=True)


@app.post("/api/status-lighting/trigger")
async def trigger_status_lighting(request: Request) -> Any:
    host = request.client.host if request.client else ""
    if host not in ("127.0.0.1", "::1", "localhost"):
        return JSONResponse({"ok": False, "error": "localhost_only"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    event = _status_event_name(body.get("event"))
    if event not in STATUS_EVENTS:
        raise HTTPException(status_code=400, detail="event must be syswatch_alert or hub_sync")
    detail = str(body.get("detail") or "")
    return status_lighting.fire(event, detail=detail, source="trigger")



# ------------------------------------------------------------------ v2.9: curated scenes
class SceneApply(BaseModel):
    scene: str


def _apply_scene(scene: str) -> Dict[str, Any]:
    cid = custom_mod.custom_id_from_ref(scene)
    if cid is not None:
        if custom_scenes.get(cid) is None:
            raise HTTPException(status_code=404, detail="Scene not found: " + str(scene))
        _clear_game_mode_for_manual_look()
        res = _apply_custom_scene(cid)
        res["scene"] = "custom:" + cid
        res["active"] = _detect_active_scene(engine.get_state())
        res["state"] = get_state()
        return res
    sid = scenes_mod.normalize_scene(scene)
    if sid is None:
        raise HTTPException(status_code=404, detail="Scene not found: " + str(scene))
    _clear_game_mode_for_manual_look()
    if sid == scenes_mod.FAVORITE_ID:
        res = apply_favorite()
        res["scene"] = "favorite"
    else:
        res = scenes_mod.apply(engine, sid)
        res["scene"] = sid
    res["active"] = _detect_active_scene(engine.get_state())
    res["state"] = get_state()
    return res


def _detect_active_scene(state: Dict[str, Any]) -> Optional[str]:
    sid = scenes_mod.detect_active(state)
    if sid:
        return sid
    try:
        if state.get("mode") != "theme" or not state.get("use_custom_colors"):
            return None
        colors = [str(c).strip().upper() for c in (state.get("custom_colors") or [])][:2]
        for cs in custom_scenes.list():
            st = custom_mod.scene_settings(cs)
            if int(state.get("brightness", -1)) != int(st["brightness"]):
                continue
            if colors == [st["color1"].upper(), st["color2"].upper()] and state.get("style") == st["style"]:
                if st["style"] == "static" or abs(float(state.get("speed", 0)) - float(st["speed"])) <= 0.011:
                    return "custom:" + cs["id"]
    except Exception:
        return None
    return None


def _scenes_payload() -> Dict[str, Any]:
    try:
        fav = favorite_info()
    except Exception:
        fav = None
    st = engine.get_state()
    data = scenes_mod.public_list(st, fav)
    active = _detect_active_scene(st)
    customs = [custom_mod.CustomSceneStore.public(cs, active == "custom:" + cs["id"]) for cs in custom_scenes.list()]
    fav_ref = (fav or {}).get("preset")
    for c in customs:
        c["favorite"] = fav_ref == c["value"]
    # custom scenes sit before the Favorite button
    built = data["scenes"]
    data["scenes"] = built[:-1] + customs + built[-1:] if built and built[-1]["id"] == "favorite" else built + customs
    data["custom_scenes"] = customs
    data["active"] = active
    data["swatches"] = list(custom_mod.SWATCHES)
    data["min_brightness"] = custom_mod.MIN_BRIGHTNESS
    data["editor"] = scene_editor.status()
    return data


@app.get("/api/scenes")
def get_scenes() -> Dict[str, Any]:
    return _scenes_payload()


@app.post("/api/scenes/apply")
def apply_scene(body: SceneApply) -> Dict[str, Any]:
    return _apply_scene(body.scene)


@app.post("/api/scenes/{scene_id}/apply")
def apply_scene_by_id(scene_id: str) -> Dict[str, Any]:
    return _apply_scene(scene_id)


# ------------------------------------------------------------------ v2.9: idle Away Mode (off by default)
class AwayModeUpdate(BaseModel):
    enabled: Optional[bool] = None
    idle_minutes: Optional[float] = None


@app.get("/api/away-mode")
def get_away_mode() -> Dict[str, Any]:
    return away_mode.poll_once()


@app.post("/api/away-mode")
def update_away_mode(body: AwayModeUpdate) -> Dict[str, Any]:
    try:
        return away_mode.update(body.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ------------------------------------------------------------------ v3.0: custom scenes + scene editor
scheduler.paused = scene_editor.is_active
app_profiles.paused = scene_editor.is_active


def _schedule_priority() -> Optional[str]:
    if game_mode.is_active():
        return "Game Mode"
    if away_mode.active:
        return "Away Mode"
    return None


scheduler.priority = _schedule_priority
scheduler.target_warning = schedule_target_warning
away_mode.editor_active = scene_editor.is_active


class CustomSceneBody(BaseModel):
    name: Optional[str] = None
    color1: Optional[str] = None
    color2: Optional[str] = None
    effect: Optional[str] = None
    speed: Optional[float] = None
    brightness: Optional[float] = None


class SceneCheckBody(BaseModel):
    color1: Optional[str] = None
    color2: Optional[str] = None
    brightness: Optional[float] = None


class EditorPreviewBody(BaseModel):
    color1: Optional[str] = None
    color2: Optional[str] = None
    two_colors: Optional[bool] = None
    effect: Optional[str] = None
    speed: Optional[float] = None
    brightness: Optional[float] = None
    heartbeat: Optional[bool] = None


def _schedule_rows_using(cid: str) -> List[Dict[str, Any]]:
    ref = "scene:custom:" + cid
    try:
        return [r for r in scheduler.status().get("rules", []) if str(r.get("preset", "")).lower() == ref]
    except Exception:
        return []


@app.post("/api/scenes/check")
def check_scene_colors(body: SceneCheckBody) -> Dict[str, Any]:
    try:
        return custom_mod.analyze(body.color1 or "#FF1744", body.color2, body.brightness)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/scenes/custom")
def list_custom_scenes() -> Dict[str, Any]:
    return {"custom_scenes": [custom_mod.CustomSceneStore.public(cs) for cs in custom_scenes.list()],
            "swatches": list(custom_mod.SWATCHES), "min_brightness": custom_mod.MIN_BRIGHTNESS}


@app.post("/api/scenes/custom")
@scene_history.track("save")
def create_custom_scene(body: CustomSceneBody) -> Dict[str, Any]:
    try:
        scene, info = custom_scenes.create(body.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "scene": custom_mod.CustomSceneStore.public(scene), "analysis": info,
            "warnings": info["warnings"], "scenes": _scenes_payload()["scenes"]}


@app.put("/api/scenes/custom/{scene_id}")
@scene_history.track("update")
def update_custom_scene(scene_id: str, body: CustomSceneBody) -> Dict[str, Any]:
    cid = custom_mod.custom_id_from_ref(scene_id) or scene_id.lower()
    try:
        scene, info = custom_scenes.update(cid, body.model_dump(exclude_none=True))
    except KeyError:
        raise HTTPException(status_code=404, detail="Custom scene not found: " + scene_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "scene": custom_mod.CustomSceneStore.public(scene), "analysis": info,
            "warnings": info["warnings"], "scenes": _scenes_payload()["scenes"]}


@app.delete("/api/scenes/custom/{scene_id}")
@scene_history.track("delete")
def delete_custom_scene(scene_id: str) -> Dict[str, Any]:
    cid = custom_mod.custom_id_from_ref(scene_id) or scene_id.lower()
    used = _schedule_rows_using(cid)
    was_favorite = (favorite.get() or "").lower() == "scene:custom:" + cid
    trash = scene_history.stash("custom_scene", cid)
    gone = custom_scenes.delete(cid)
    if gone is None:
        raise HTTPException(status_code=404, detail="Custom scene not found: " + scene_id)
    warnings: List[str] = []
    fallback_rows: List[str] = []
    if used:
        rules = []
        for r in scheduler.status().get("rules", []):
            item = {k: r[k] for k in ("id", "time", "preset", "label", "enabled", "days", "fallback_from") if k in r}
            if str(item.get("preset", "")).lower() == "scene:custom:" + cid:
                item["preset"] = "favorite"
                item["label"] = ""
                item["fallback_from"] = str(gone.get("name") or "Custom scene")
                fallback_rows.append(str(r.get("time")))
            rules.append(item)
        try:
            scheduler.update({"rules": rules})
            warnings.append("Your schedule used \u201c" + gone["name"] + "\u201d at " + ", ".join(fallback_rows)
                            + ". Those times now use your Favorite Look instead.")
        except Exception as exc:
            warnings.append("Schedule fallback failed: " + str(exc))
    fav_cleared = False
    if was_favorite:
        favorite.set(None)
        fav_cleared = True
        warnings.append("\u201c" + gone["name"] + "\u201d was your Favorite Look, so Favorite is back to Christmas Eve.")
    scene_history.finish_stash(trash)
    return {"ok": True, "deleted": "custom:" + cid, "name": gone["name"], "warnings": warnings,
            "schedule_fallback_rows": fallback_rows, "favorite_reset": fav_cleared,
            "scenes": _scenes_payload()["scenes"]}


@app.get("/api/editor")
def editor_status() -> Dict[str, Any]:
    return scene_editor.status()


@app.post("/api/editor/begin")
async def editor_begin(request: Request) -> Dict[str, Any]:
    try:
        body = await request.json()
    except Exception:
        body = {}
    return scene_editor.begin(body if isinstance(body, dict) else {})


@app.post("/api/editor/preview")
async def editor_preview(request: Request) -> Dict[str, Any]:
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body if isinstance(body, dict) else {}
    try:
        return scene_editor.preview(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/editor/heartbeat")
def editor_heartbeat() -> Dict[str, Any]:
    return scene_editor.heartbeat()


@app.post("/api/editor/undo")
def editor_undo() -> Dict[str, Any]:
    return scene_editor.undo()


@app.post("/api/editor/cancel")
def editor_cancel() -> Dict[str, Any]:
    res = scene_editor.cancel("cancel")
    res["state"] = get_state()
    return res


@app.post("/api/editor/commit")
def editor_commit() -> Dict[str, Any]:
    res = scene_editor.commit()
    res["state"] = get_state()
    return res


# ------------------------------------------------------------------ v3.1: duplicate scenes + missing device helper
def _neutral_or_invalid(color: Any) -> bool:
    try:
        h = custom_mod.normalize_hex(color)
    except ValueError:
        return True
    hue, sat, val = custom_mod.hsv_of(h)
    return sat < 0.15 or val < 0.08


def _editor_mapping(data: Dict[str, Any], fallback_swatches: Optional[List[str]] = None) -> Dict[str, Any]:
    """Map any scene or saved look into the bright 1-2 color editor model."""
    if "effect" in data and data.get("color1"):
        colors = [data.get("color1"), data.get("color2") or data.get("color1")]
    elif data.get("mode", "theme") not in ("theme", None):
        colors = list(fallback_swatches or [])
    elif data.get("color1"):
        colors = [data.get("color1"), data.get("color2") or data.get("color1")]
    elif data.get("use_custom_colors") and data.get("custom_colors"):
        colors = list(data.get("custom_colors") or [])
    else:
        theme = _DUP_THEMES_BY_ID.get(str(data.get("theme_id") or "")) or {}
        colors = list(theme.get("colors") or fallback_swatches or [])

    style = data.get("effect") or data.get("style") or "wave"
    if data.get("mode") in ("ambient", "audio", "music", "telemetry", "system", "pc_status"):
        style = "wave"
    valid = []
    for c in colors[:2]:
        try:
            valid.append(custom_mod.normalize_hex(c))
        except ValueError:
            continue
    vivid = [custom_mod.lift_color(c)[0] for c in valid if not _neutral_or_invalid(c)]
    if not vivid:
        vivid = list(favorite_mod.DEFAULT_FAVORITE_SWATCHES)
    elif len(vivid) == 1 and len(valid) > 1:
        vivid.append(custom_mod.suggest_partner(vivid[0])["hex"])
    c1 = vivid[0]
    c2 = vivid[1] if len(vivid) > 1 else c1
    try:
        brightness = float(data.get("brightness") if data.get("brightness") is not None else 100)
        if brightness != brightness or brightness in (float("inf"), float("-inf")):
            brightness = 100
    except (TypeError, ValueError):
        brightness = 100
    brightness = max(custom_mod.MIN_BRIGHTNESS, min(100, int(round(brightness))))
    try:
        speed = float(data.get("speed") if data.get("speed") is not None else 0.4)
        if speed != speed or speed in (float("inf"), float("-inf")):
            speed = 0.4
    except (TypeError, ValueError):
        speed = 0.4
    return {
        "color1": c1,
        "color2": c2,
        "effect": "steady" if str(style).lower() in ("static", "steady", "solid") else "wave",
        "brightness": brightness,
        "speed": max(0.1, min(2.0, speed)),
    }


def _duplicate_saved(name: str) -> Tuple[str, Dict[str, Any]]:
    real = _find_saved_look(name)
    if real is None:
        raise HTTPException(status_code=404, detail="Saved look not found: " + name)
    look = presets.get(real) or {}
    return real, _editor_mapping(look, presets_mod.describe(look).get("swatches"))


def _duplicate_custom(cid: str) -> Tuple[str, Dict[str, Any]]:
    item = custom_scenes.get(cid)
    if item is None:
        raise HTTPException(status_code=404, detail="Custom scene not found: " + cid)
    return str(item["name"]), _editor_mapping(item)


def _quick_mapping(qid: str) -> Tuple[str, Dict[str, Any]]:
    q = quick_presets.QUICK_BY_ID[qid]
    return str(q["name"]), _editor_mapping(dict(q["settings"]), list(q.get("swatches") or []))


def _theme_mapping(tid: str) -> Tuple[str, Dict[str, Any]]:
    theme = _DUP_THEMES_BY_ID[tid]
    return str(theme["name"]), _editor_mapping({
        "mode": "theme", "theme_id": tid, "style": theme.get("style", "wave"),
        "speed": theme.get("speed", 0.4), "brightness": 100,
    })


def _resolve_duplicate_source(scene_id: str) -> Tuple[str, Dict[str, Any]]:
    ref = str(scene_id or "").strip()
    low = ref.lower()
    sid = scenes_mod.normalize_scene(ref)
    if sid == scenes_mod.FAVORITE_ID:
        fc = _favorite_custom_scene()
        if fc is not None:
            _, mapped = _duplicate_custom(fc["id"])
            return "Favorite", mapped
        fs = _favorite_saved_name()
        if fs is not None:
            _, mapped = _duplicate_saved(fs)
            return "Favorite", mapped
        return "Favorite", _editor_mapping(dict(favorite_mod.DEFAULT_FAVORITE_SETTINGS),
                                           list(favorite_mod.DEFAULT_FAVORITE_SWATCHES))
    if sid is not None:
        sc = scenes_mod.SCENE_BY_ID[sid]
        return str(sc["name"]), _editor_mapping(dict(sc["settings"]), list(sc.get("swatches") or []))
    if low.startswith("scene:custom:"):
        ref = ref[len("scene:"):]
        low = ref.lower()
    if low.startswith("custom:"):
        cid = custom_mod.custom_id_from_ref(ref)
        if cid is None:
            raise HTTPException(status_code=404, detail="Scene not found: " + str(scene_id))
        return _duplicate_custom(cid)
    saved = _saved_look_name(ref)
    if saved is not None:
        return _duplicate_saved(saved)
    if low.startswith("quick:"):
        qid = quick_presets.normalize_id(ref[6:])
        if qid:
            return _quick_mapping(qid)
        raise HTTPException(status_code=404, detail="Quick preset not found: " + ref[6:])
    if low.startswith("theme:"):
        tid = ref[6:]
        if tid in _DUP_THEMES_BY_ID:
            return _theme_mapping(tid)
        raise HTTPException(status_code=404, detail="Theme not found: " + tid)
    if custom_mod.ID_RE.match(low) and custom_scenes.get(low) is not None:
        return _duplicate_custom(low)
    found = custom_scenes.find_by_name(ref)
    if found is not None:
        return _duplicate_custom(found["id"])
    if _find_saved_look(ref):
        return _duplicate_saved(ref)
    qid = quick_presets.normalize_id(ref[6:] if low.startswith("scene:") else ref)
    if qid:
        return _quick_mapping(qid)
    raise HTTPException(status_code=404, detail="Scene not found: " + str(scene_id))


@app.post("/api/scenes/{scene_id:path}/duplicate")
@scene_history.track("duplicate")
def duplicate_scene(scene_id: str) -> Dict[str, Any]:
    """Create an editable copy. The UI opens it in the editor; this request alone doesn't change lights."""
    name, mapped = _resolve_duplicate_source(scene_id)
    try:
        scene, info = custom_scenes.duplicate(name, mapped)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    pub = custom_mod.CustomSceneStore.public(scene)
    return {
        "ok": True,
        "scene": pub,
        "source": scene_id,
        "open_editor": True,
        "analysis": info,
        "warnings": info["warnings"],
        "scenes": _scenes_payload()["scenes"],
    }


@app.get("/api/devices/missing")
def get_missing_devices() -> Dict[str, Any]:
    return known_devices.status()


@app.post("/api/devices/check-again")
def check_devices_again() -> Dict[str, Any]:
    return known_devices.check_again()


@app.post("/api/devices/forget")
async def forget_missing_device(request: Request) -> Dict[str, Any]:
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Expected a JSON object with the device id")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Expected a JSON object with the device id")
    try:
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(known_devices.forget, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except KeyError:
        raise HTTPException(status_code=404, detail="Known device not found")


# ------------------------------------------------------------------ v3.2: redo, app-level history, Recently Deleted
async def _v32_json(request: Request) -> Dict[str, Any]:
    raw = await request.body()
    if not raw.strip():
        return {}
    try:
        body = json.loads(raw.decode("utf-8-sig"))
    except Exception:
        raise HTTPException(status_code=400, detail="Expected a JSON object")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Expected a JSON object")
    return body


@app.post("/api/editor/redo")
def editor_redo() -> Dict[str, Any]:
    return scene_editor.redo()


@app.get("/api/history")
def get_scene_history() -> Dict[str, Any]:
    return scene_history.status()


@app.post("/api/history/undo")
def undo_scene_history() -> Dict[str, Any]:
    return scene_history.step("undo")


@app.post("/api/history/redo")
def redo_scene_history() -> Dict[str, Any]:
    return scene_history.step("redo")


@app.get("/api/deleted")
def get_recently_deleted() -> Dict[str, Any]:
    return scene_history.list_deleted()


@app.post("/api/deleted/{deleted_id}/restore")
async def restore_deleted(deleted_id: str, request: Request) -> Dict[str, Any]:
    body = await _v32_json(request)
    relink = body.get("relink", False)
    if not isinstance(relink, bool):
        raise HTTPException(status_code=400, detail="relink must be true or false")
    from starlette.concurrency import run_in_threadpool
    return await run_in_threadpool(scene_history.restore, deleted_id, relink)


@app.delete("/api/deleted/{deleted_id}")
def delete_deleted_forever(deleted_id: str) -> Dict[str, Any]:
    return scene_history.delete_forever(deleted_id)


@app.post("/api/presets/{name}/rename")
async def rename_saved_look(name: str, request: Request) -> Dict[str, Any]:
    body = await _v32_json(request)
    from starlette.concurrency import run_in_threadpool
    return await run_in_threadpool(scene_history.rename_saved, name, body.get("name"))


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> Response:
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
           '<circle cx="16" cy="16" r="14" fill="#FF1744"/>'
           '<path d="M16 2a14 14 0 0 1 0 28z" fill="#00E676"/></svg>')
    return Response(content=svg, media_type="image/svg+xml")
