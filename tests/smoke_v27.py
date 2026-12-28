"""Lighter v2.7 smoke test: Auto-Recovery Watcher (sleep/wake, disconnect, device drop,
cooldown/backoff, 50-entry recovery.jsonl cap), vivid Game Mode fallback floor,
Game Mode ON / double-ON / Back to Normal / Favorite fallback, and v2.7 HTTP/UI checks."""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
STATE = ROOT / "state"
CONFIG = ROOT / "config.json"
results = []


def ver_at_least(v, want):
    try:
        return tuple(int(x) for x in str(v).split(".")) >= want
    except Exception:
        return False


def check(name, cond, detail=""):
    results.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + name + ((" - " + str(detail)) if detail else ""))


def snapshot(p):
    return p.read_bytes() if p.exists() else None


def restore(p, data):
    if data is None:
        if p.exists():
            p.unlink()
    else:
        p.write_bytes(data)


FILES = [
    STATE / "presets.json",
    STATE / "favorite.json",
    STATE / "schedule.json",
    STATE / "device_controls.json",
    STATE / "game_mode.json",
    STATE / "recovery.jsonl",
    CONFIG,
]
before = {p: snapshot(p) for p in FILES}

# ------------------------------------------------------------------ unit: Auto-Recovery Watcher
from app.recovery import AutoRecoveryWatcher, MAX_RECOVERY_LOG_ENTRIES, RecoveryLog  # noqa: E402
from app.ambient import GAME_MODE_FLOOR_ZONES, _apply_vivid_floor, vivid_floor_frame  # noqa: E402


def unit_recovery_tests():
    tmp = Path(tempfile.mkdtemp())
    clock = {"wall": 1000.0, "mono": 100.0}
    sleeps = []
    health_state = {
        "connected": True,
        "devices": [{"name": f"Dev {i}", "enabled": True, "direct_ready": True} for i in range(9)],
    }
    recover_calls = []
    recover_ok = {"val": True}

    def recover_fn(reason):
        recover_calls.append(reason)
        return {
            "ok": recover_ok["val"],
            "devices_after": 9 if recover_ok["val"] else 0,
            "direct_count": 9 if recover_ok["val"] else 0,
            "restored_look": "Christmas Eve · Wave",
        }

    w = AutoRecoveryWatcher(
        state_dir=tmp,
        get_health=lambda: dict(health_state),
        recover_fn=recover_fn,
        poll_interval=5.0,
        sleep_jump_seconds=20.0,
        wake_settle_seconds=3.0,
        drop_debounce_seconds=3.0,
        cooldown_seconds=25.0,
        wall_clock=lambda: clock["wall"],
        mono_clock=lambda: clock["mono"],
        sleep_fn=lambda s: sleeps.append(s),
    )

    # Initial healthy tick sets baseline = 9
    ev = w.tick()
    check("unit: healthy tick establishes baseline=9", ev is None and w.status()["baseline_devices"] == 9, w.status()["baseline_devices"])

    # 1. Sleep/wake jump (> 20s wall jump vs 5s mono)
    clock["wall"] += 120.0
    clock["mono"] += 5.0
    ev = w.tick()
    check("unit: sleep/wake jump triggers recovery", ev is not None and ev["reason"] == "sleep_wake" and ev["ok"] is True, ev)
    check("unit: sleep/wake waited 3s settle", sleeps == [3.0], sleeps)
    check("unit: recovery.jsonl written", (tmp / "recovery.jsonl").exists() and w.status()["events_count"] == 1)

    # 2. Simulated disconnect: debounce (3s) + cooldown (25s)
    health_state["connected"] = False
    health_state["devices"] = []
    # Advance 5s (still within 25s cooldown of sleep_wake) -> first seen at mono=110
    clock["wall"] += 5.0
    clock["mono"] += 5.0
    check("unit: disconnect first seen debounces", w.tick() is None)
    # Advance 4s (past 3s debounce, still within 25s cooldown) -> blocked by cooldown
    clock["wall"] += 4.0
    clock["mono"] += 4.0
    check("unit: cooldown prevents thrashing", w.tick() is None and len(recover_calls) == 1, len(recover_calls))
    # Advance past 25s cooldown
    clock["wall"] += 22.0
    clock["mono"] += 22.0
    ev = w.tick()
    check("unit: disconnect triggers recovery after cooldown", ev is not None and ev["reason"] == "openrgb_disconnect" and ev["devices_before"] == 0 and ev["devices_after"] == 9, ev)

    # 3. Simulated device drop (9 -> 7) + exponential backoff on failure
    recover_ok["val"] = False
    health_state["connected"] = True
    health_state["devices"] = [{"name": f"Dev {i}", "enabled": True, "direct_ready": True} for i in range(7)]
    clock["wall"] += 30.0
    clock["mono"] += 30.0
    check("unit: device drop debounces on first tick", w.tick() is None)
    clock["wall"] += 4.0
    clock["mono"] += 4.0
    ev = w.tick()
    check("unit: device drop triggers recovery", ev is not None and ev["reason"] == "device_drop" and ev["ok"] is False, ev)
    # Backoff should now be 50s (25 * 2^1): at +30s should still be blocked!
    clock["wall"] += 30.0
    clock["mono"] += 30.0
    w.tick()  # records first seen
    clock["wall"] += 5.0
    clock["mono"] += 5.0
    check("unit: exponential backoff blocks at 35s after failure", w.tick() is None and len(recover_calls) == 3, len(recover_calls))

    # 4. Cap at 50 entries
    rl = RecoveryLog(tmp / "cap_test.jsonl", max_entries=MAX_RECOVERY_LOG_ENTRIES)
    for i in range(75):
        rl.append({
            "reason": f"test_{i}",
            "devices_before": 8,
            "devices_after": 9,
            "direct_count": 9,
            "restored_look": "Christmas Eve",
            "ok": True,
        })
    rows = rl.read_all()
    check("unit: recovery.jsonl capped cleanly at 50 entries",
          len(rows) == 50 and rows[0]["reason"] == "test_25" and rows[-1]["reason"] == "test_74",
          (len(rows), rows[0]["reason"], rows[-1]["reason"]))

    # 5. Vivid fallback floor keeps dark/black loading screen bright & cohesive
    dark_lifted = _apply_vivid_floor((0, 0, 0), GAME_MODE_FLOOR_ZONES["left"])
    check("unit: vivid floor lifts pure black to bright vivid color", max(dark_lifted) >= 200, dark_lifted)
    frame = vivid_floor_frame()
    check("unit: vivid_floor_frame has 8 bright cohesive LEDs", len(frame) == 8 and all(max(c) >= 200 for c in frame), frame[:2])


unit_recovery_tests()

# ------------------------------------------------------------------ HTTP tests
PORT = int(os.environ.get("LIGHTER_SMOKE_PORT", "8799"))
proc = subprocess.Popen(
    [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
    cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
)
base = "http://127.0.0.1:%d" % PORT


def req(path, method="GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(base + path, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=40) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode() or "{}")
        except Exception:
            payload = {}
        return e.code, payload


def raw(path):
    with urllib.request.urlopen(base + path, timeout=10) as resp:
        return resp.read().decode()


try:
    for _ in range(60):
        try:
            req("/api/health")
            break
        except Exception:
            time.sleep(0.5)

    code, st = req("/api/state")
    check("/api/state version >= 2.8.0", code == 200 and ver_at_least(st.get("version"), (2, 8, 0)), st.get("version"))
    check("/api/health version >= 2.8.0", ver_at_least(req("/api/health")[1].get("version"), (2, 8, 0)))

    # ---------------- Recovery endpoints & health summary
    code, rec = req("/api/recovery/log")
    check("GET /api/recovery/log shape & running",
          code == 200 and rec.get("running") is True
          and all(k in rec for k in ("running", "events_count", "recent_events", "last_recovery", "baseline_devices", "log_path")),
          rec)

    code, hs = req("/api/health/summary")
    ids = [c["id"] for c in hs.get("checks", [])]
    check("GET /api/health/summary >= v2.8.0 + recovery check",
          code == 200 and ver_at_least(hs.get("version"), (2, 8, 0)) and "recovery" in ids and isinstance(hs.get("recovery"), dict),
          (hs.get("version"), ids))

    # ---------------- Game Mode ON -> double-ON -> Back to Normal
    # Start from a distinct known look (e.g. spurs_fiesta / breathing / 77% brightness)
    req("/api/mode", "POST", {"mode": "theme", "theme_id": "spurs_fiesta", "use_custom_colors": False, "style": "breathing", "brightness": 77, "speed": 0.8})

    code, gm_on = req("/api/game-mode", "POST", {"enabled": True})
    st_on = gm_on.get("state") or {}
    check("Game Mode ON activates 100% Spatial Ambient @ 1.8x vibrancy + vivid floor",
          code == 200 and gm_on.get("active") is True
          and st_on.get("mode") == "ambient"
          and st_on.get("ambient_spatial") is True
          and st_on.get("ambient_monitor") == 0
          and abs(float(st_on.get("ambient_vibrancy", 0)) - 1.8) < 0.01
          and st_on.get("ambient_vivid_floor") is True
          and st_on.get("brightness") == 100
          and (st_on.get("game_mode") or {}).get("active") is True,
          {k: st_on.get(k) for k in ("mode", "ambient_spatial", "ambient_monitor", "ambient_vibrancy", "ambient_vivid_floor", "brightness", "game_mode")})

    prev_snap = gm_on.get("previous_look") or {}
    check("Game Mode ON snapshotted previous look",
          prev_snap.get("mode") == "theme" and prev_snap.get("theme_id") == "spurs_fiesta" and prev_snap.get("brightness") == 77,
          prev_snap)

    # Double-ON must NOT overwrite previous_look with ambient!
    code, gm_on2 = req("/api/game-mode", "POST", {"enabled": True})
    check("Double-ON preserves original previous_look snapshot",
          code == 200 and (gm_on2.get("previous_look") or {}).get("theme_id") == "spurs_fiesta"
          and (gm_on2.get("previous_look") or {}).get("brightness") == 77,
          gm_on2.get("previous_look"))

    # Back to Normal restores previous_look cleanly
    code, gm_off = req("/api/game-mode", "POST", {"enabled": False})
    st_off = gm_off.get("state") or {}
    check("Back to Normal restores previous look",
          code == 200 and gm_off.get("active") is False and gm_off.get("restored") == "previous_look"
          and st_off.get("mode") == "theme" and st_off.get("theme_id") == "spurs_fiesta"
          and st_off.get("style") == "breathing" and st_off.get("brightness") == 77
          and st_off.get("ambient_vivid_floor") is False
          and (st_off.get("game_mode") or {}).get("active") is False,
          {k: st_off.get(k) for k in ("mode", "theme_id", "style", "brightness", "ambient_vivid_floor", "game_mode")})

    # Fallback to Favorite Look when no snapshot exists (test via GameModeStore directly + fresh state)
    from app.game_mode import GameModeStore  # noqa: E402
    tmp_gm = Path(tempfile.mkdtemp())
    gms = GameModeStore(tmp_gm)
    check("unit: empty GameModeStore deactivate returns None (triggers Favorite fallback)", gms.deactivate() is None)

    # Toggle endpoint works
    code, tog1 = req("/api/game-mode/toggle", "POST", {})
    code2, tog2 = req("/api/game-mode/toggle", "POST", {})
    check("POST /api/game-mode/toggle enables then disables cleanly",
          code == 200 and tog1.get("active") is True and code2 == 200 and tog2.get("active") is False,
          (tog1.get("active"), tog2.get("active")))

    # UI serves v2.7 elements
    html = raw("/")
    js = raw("/static/app.js")
    css = raw("/static/styles.css")
    check("UI serves Game Mode button + Recovery log list",
          all(k in html for k in ('id="gameModeBtn"', 'id="healthRecoveryList"', 'id="gameModePill"'))
          and "v27ToggleGameMode" in js and "v27RenderRecovery" in js
          and ".btn-gamemode" in css)

finally:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()
    for p, data in before.items():
        restore(p, data)

passed = sum(results)
print("SUMMARY: %d/%d passed" % (passed, len(results)))
sys.exit(0 if passed == len(results) else 1)
