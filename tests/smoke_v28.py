"""Lighter v2.8 smoke test: Status Lighting (per-event toggles + persistence, safe Test
previews for syswatch_alert / hub_sync with smooth return, localhost-only trigger with 403
for non-localhost, disabled-event respect, poller dedupe + startup baseline, graceful
offline handling), version 2.8.0 and UI elements."""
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


FILES = [STATE / n for n in ("presets.json", "favorite.json", "schedule.json", "device_controls.json",
                             "game_mode.json", "recovery.jsonl", "status_lighting.json")] + [CONFIG]
before = {p: snapshot(p) for p in FILES}

# ------------------------------------------------------------------ unit tests
from app import status_lighting as sl  # noqa: E402
from app.effects import LightingEngine  # noqa: E402


class FakeEngine:
    def __init__(self):
        self.calls = []

    def get_state(self):
        return {"mode": "theme", "theme_id": "christmas_eve", "style": "wave", "brightness": 100}

    def trigger_status_effect(self, effect, duration):
        self.calls.append((effect, duration))
        return "played"

    def status_effect_state(self):
        return {"active": False, "effect": None, "remaining_s": 0.0, "queued": []}


def unit_tests():
    tmp = Path(tempfile.mkdtemp())
    alert_file = tmp / "latest-alert.json"
    repos = tmp / "repos"
    (repos / "appA" / ".git").mkdir(parents=True)
    os.environ["SYSWATCH_ALERT_FILE"] = str(alert_file)
    os.environ["LIGHTER_HUB_REPOS_DIR"] = str(repos)
    # Point both services at closed local ports -> offline handling
    sl.SYSWATCH_BASE = "http://127.0.0.1:1"
    sl.HUB_BASE = "http://127.0.0.1:1"
    sl.SYSWATCH_ALERT_FILE = alert_file
    sl.HUB_REPOS_DIR = repos

    eng = FakeEngine()
    m = sl.StatusLightingManager(tmp, eng)

    # Offline: no exceptions, nothing fired
    err = None
    try:
        t0 = time.time()
        fired = m.poll_once()
        dt = time.time() - t0
    except Exception as exc:  # pragma: no cover
        err = exc
        fired, dt = None, 0
    snap = m.snapshot()
    check("unit: offline local ports -> no exception, nothing fired", err is None and fired == [], (err, fired))
    check("unit: offline poll returns quickly (strict timeout)", dt < 4.0, round(dt, 2))
    check("unit: offline -> reachable False + 'Waiting for local service'",
          snap["events"]["syswatch_alert"]["reachable"] is False
          and snap["events"]["hub_sync"]["status"] == "Waiting for local service", snap["events"])

    # Non-local URL refused
    check("unit: non-127.0.0.1 URL is never contacted", sl._get_json("http://example.com/") is None)

    # SysWatch file fallback baseline + dedupe
    alert_file.write_text(json.dumps({"alert_id": "A1", "severity": "warning", "detail": "old"}), encoding="utf-8")
    m.poll_once()
    check("unit: syswatch startup baseline does not fire", eng.calls == [], eng.calls)
    m.poll_once()
    check("unit: unchanged syswatch alert does not re-fire", eng.calls == [], eng.calls)
    alert_file.write_text(json.dumps({"alert_id": "A2", "severity": "critical", "detail": "new problem"}), encoding="utf-8")
    m.poll_once()
    check("unit: new syswatch alert fires crimson-amber pulse once",
          eng.calls == [("crimson_amber_pulse", 3.5)], eng.calls)
    m.poll_once()
    m.poll_once()
    check("unit: repeated polls of same new alert do not re-fire", len(eng.calls) == 1, eng.calls)
    check("unit: legacy watcher shares dedupe (same alert id ignored)",
          m.note_syswatch_alert({"alert_id": "A2", "severity": "critical"}) is False and len(eng.calls) == 1)
    check("unit: legacy watcher new alert fires via manager",
          m.note_syswatch_alert({"alert_id": "A3", "severity": "warning"}) is True and len(eng.calls) == 2)

    # Hub FETCH_HEAD change detection
    fh = repos / "appA" / ".git" / "FETCH_HEAD"
    fh.write_text("x")
    m._hub_baselined = False
    # Hub is offline, so poll_hub returns None; simulate reachable hub by stubbing _get_json
    orig = sl._get_json
    hub_payload = {"repos": [{"name": "appA", "status": "Synced", "ahead": 0, "behind": 0, "uncommitted": 0}]}
    sl._get_json = lambda url, timeout=0.8: hub_payload if "8090" in url or url.startswith(sl.HUB_BASE) else None
    sl.HUB_BASE = "http://127.0.0.1:8090"
    try:
        m.poll_hub()
        check("unit: hub baseline does not fire", m.poll_hub() is None)
        now = time.time() + 5
        os.utime(fh, (now, now))
        ev = m.poll_hub()
        check("unit: hub sync (FETCH_HEAD refreshed) detected", ev is not None and "appA" in ev["detail"], ev)
        check("unit: unchanged hub state does not re-fire", m.poll_hub() is None)
        hub_payload["repos"][0]["status"] = "Local changes"
        hub_payload["repos"][0]["uncommitted"] = 2
        m.poll_hub()
        hub_payload["repos"][0]["status"] = "Synced"
        hub_payload["repos"][0]["uncommitted"] = 0
        ev2 = m.poll_hub()
        check("unit: repo becoming Synced detected as sync success", ev2 is not None, ev2)
    finally:
        sl._get_json = orig

    # Toggle persistence
    m.update({"events": {"hub_sync": {"enabled": False}}})
    saved = json.loads((tmp / "status_lighting.json").read_text())
    m2 = sl.StatusLightingManager(tmp, FakeEngine())
    check("unit: per-event toggle persists to state/status_lighting.json",
          saved["events"]["hub_sync"]["enabled"] is False and m2.snapshot()["events"]["hub_sync"]["enabled"] is False
          and m2.snapshot()["events"]["syswatch_alert"]["enabled"] is True, saved.get("events"))
    r = m.fire("hub_sync", source="trigger")
    check("unit: disabled event does not fire on trigger", r.get("fired") is False and r.get("reason") == "disabled", r)
    r = m.fire("hub_sync", source="lighter-ui", test=True)
    check("unit: Test preview still plays when event is Off", r.get("fired") is True, r)

    # Engine overlay: bright, queued, smooth end
    class B:
        def status(self):
            return {}
    e = LightingEngine.__new__(LightingEngine)
    import threading
    from collections import deque
    e._lock = threading.RLock()
    e._status_fx = None
    e._status_queue = deque()
    r1 = e.trigger_status_effect("crimson_amber_pulse", 3.5)
    r2 = e.trigger_status_effect("crimson_amber_pulse", 3.5)
    r3 = e.trigger_status_effect("emerald_flash", 2.5)
    check("unit: engine coalesces repeats and queues a different event",
          (r1, r2, r3) == ("played", "coalesced", "queued"), (r1, r2, r3))
    mins = []
    for eff in ("crimson_amber_pulse", "emerald_flash"):
        for k in range(40):
            fr = e._status_frame(eff, k * 0.08, 0.0)
            mins.append(min(max(c) for c in fr))
    check("unit: status frames stay bright (>= 200 peak channel on every LED)", min(mins) >= 200, min(mins))
    base = [(10, 200, 90)] * 8
    e._status_fx["until"] = time.monotonic() - 0.01  # finished
    f, dp, b = e._apply_status_overlay(base, None, 100, time.monotonic())
    check("unit: finished effect hands back to active look (queued emerald starts next)",
          e._status_fx is not None and e._status_fx["effect"] == "emerald_flash", e._status_fx)
    e._status_fx["until"] = time.monotonic() - 0.01
    f, dp, b = e._apply_status_overlay(base, None, 100, time.monotonic())
    check("unit: after queue drains the active look is untouched", f == base and e._status_fx is None, (f[:1], e._status_fx))


unit_tests()

# ------------------------------------------------------------------ HTTP tests
PORT = int(os.environ.get("LIGHTER_SMOKE_PORT", "8798"))
env = dict(os.environ)
proc = subprocess.Popen(
    [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
    cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env,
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


def preview_peak():
    st = req("/api/state")[1]
    cols = st.get("preview_colors") or []
    out = []
    for c in cols:
        c = c.lstrip("#")
        out.append(tuple(int(c[i:i + 2], 16) for i in (0, 2, 4)))
    return out


try:
    for _ in range(60):
        try:
            req("/api/health")
            break
        except Exception:
            time.sleep(0.5)

    code, st = req("/api/state")
    check("/api/state version >= 2.8.0", code == 200 and ver_at_least(st.get("version"), (2, 8, 0)), st.get("version"))

    req("/api/mode", "POST", {"mode": "theme", "theme_id": "christmas_eve", "use_custom_colors": False,
                              "style": "wave", "brightness": 100, "speed": 0.45})

    code, s = req("/api/status-lighting")
    ev = s.get("events") or {}
    keys_ok = all(all(k in (ev.get(n) or {}) for k in ("enabled", "label", "description", "source", "reachable",
                                                         "last_triggered", "trigger_count"))
                  for n in ("syswatch_alert", "hub_sync"))
    check("GET /api/status-lighting shape", code == 200 and "enabled" in s and keys_ok and "recent_events" in s, s)

    code, s = req("/api/status-lighting", "POST", {"events": {"syswatch_alert": {"enabled": False}}})
    disk = json.loads((STATE / "status_lighting.json").read_text()) if (STATE / "status_lighting.json").exists() else {}
    check("POST /api/status-lighting turns syswatch_alert Off + persists",
          code == 200 and s["events"]["syswatch_alert"]["enabled"] is False
          and s["events"]["hub_sync"]["enabled"] is True
          and disk.get("events", {}).get("syswatch_alert", {}).get("enabled") is False, disk.get("events"))
    code, s = req("/api/status-lighting", "POST", {"hub_sync": False})
    check("POST /api/status-lighting accepts flat {hub_sync: false}", s["events"]["hub_sync"]["enabled"] is False)
    code, s = req("/api/status-lighting", "POST", {"events": {"syswatch_alert": True, "hub_sync": {"enabled": True}}})
    check("POST /api/status-lighting turns both back On",
          s["events"]["syswatch_alert"]["enabled"] is True and s["events"]["hub_sync"]["enabled"] is True)

    # Trigger from localhost
    code, t = req("/api/status-lighting/trigger", "POST", {"event": "hub_sync", "detail": "smoke"})
    check("POST /api/status-lighting/trigger from 127.0.0.1 accepted",
          code == 200 and t.get("ok") is True and t.get("fired") is True, t)
    time.sleep(3.2)

    # Non-localhost rejected (TestClient reports host 'testclient')
    try:
        from fastapi.testclient import TestClient
        from app.main import app as fastapi_app
        c = TestClient(fastapi_app)
        r = c.post("/api/status-lighting/trigger", json={"event": "hub_sync"})
        check("POST /api/status-lighting/trigger from non-localhost -> 403", r.status_code == 403, r.status_code)
        r2 = c.post("/api/status-lighting/trigger", json={"event": "hub_sync"})
        c2 = TestClient(fastapi_app, client=("127.0.0.1", 50000))
        r3 = c2.post("/api/status-lighting/trigger", json={"event": "syswatch_alert", "detail": "local"})
        check("TestClient localhost trigger accepted", r3.status_code == 200 and r3.json().get("fired") is True, r3.status_code)
        time.sleep(4.2)
    except Exception as exc:
        check("non-localhost trigger test ran", False, exc)

    # Disabled respected by trigger
    req("/api/status-lighting", "POST", {"events": {"hub_sync": {"enabled": False}}})
    code, t = req("/api/status-lighting/trigger", "POST", {"event": "hub_sync", "detail": "disabled"})
    fx = req("/api/status-lighting")[1].get("active_effect") or {}
    check("trigger respects enabled: false (no flash)",
          code == 200 and t.get("fired") is False and t.get("reason") == "disabled" and not fx.get("active"), (t, fx))
    req("/api/status-lighting", "POST", {"events": {"hub_sync": {"enabled": True}}})

    code, t = req("/api/status-lighting/trigger", "POST", {"event": "nope"})
    check("trigger unknown event -> 400", code == 400, code)

    # Test previews: bright + smooth return
    for evname, want in (("syswatch_alert", "crimson_amber_pulse"), ("hub_sync", "emerald_flash")):
        code, t = req("/api/status-lighting/test", "POST", {"event": evname})
        time.sleep(0.6)
        cols = preview_peak()
        bright = bool(cols) and min(max(c) for c in cols) >= 150
        fx = req("/api/status-lighting")[1].get("active_effect") or {}
        check("POST /api/status-lighting/test %s plays %s" % (evname, want),
              code == 200 and t.get("effect") == want and fx.get("active") is True, (t.get("effect"), fx))
        check("test %s is bright (no dim flash)" % evname, bright, cols[:3])
        if evname == "hub_sync" and cols:
            green = sum(1 for c in cols if c[1] > c[0] and c[1] > c[2])
            check("hub_sync test is emerald green", green >= max(1, len(cols) // 2), cols[:4])
        time.sleep(float(t.get("duration_s") or 3.5) + 0.8)
        fx = req("/api/status-lighting")[1].get("active_effect") or {}
        st = req("/api/state")[1]
        check("test %s smoothly returns to active look" % evname,
              not fx.get("active") and st.get("theme_id") == "christmas_eve" and st.get("brightness") == 100
              and not st.get("alert_active"), (fx, st.get("theme_id"), st.get("brightness")))

    # Backward compatibility
    code, sw = req("/api/syswatch/status")
    check("GET /api/syswatch/status still works", code == 200 and "connected" in sw, code)
    code, swt = req("/api/syswatch/test", "POST", {})
    check("POST /api/syswatch/test still works", code == 200 and swt.get("ok") is True, code)
    time.sleep(2.4)

    html = raw("/")
    js = raw("/static/app.js")
    check("UI serves Status Lighting card with toggles + Test buttons",
          all(k in html for k in ('Status Lighting', 'id="statusSyswatchToggle"', 'id="statusHubToggle"',
                                  'id="statusSyswatchTest"', 'id="statusHubTest"', 'Local-only'))
          and "v28LoadStatus" in js and 'id="syswatchTestBtn"' in html)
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
