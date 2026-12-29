"""Lighter v2.9 smoke test: curated Scenes (Work / Relax / Evening / Favorite, 100% brightness,
bright cohesive palettes), plain-English Time-of-Day Scene Scheduler (rows CRUD, off by default,
v2.2 file migration, next-event summary, scene targets), Idle Away Mode (default off, idle
threshold transitions with mocked idle time, smooth ease, instant restore, Game Mode interplay,
Status Lighting flash during Away returns to the correct state), version 2.9.0 and UI."""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
STATE = ROOT / "state"
CONFIG = ROOT / "config.json"
results = []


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
                             "game_mode.json", "recovery.jsonl", "status_lighting.json", "away_mode.json")] + [CONFIG]
before = {p: snapshot(p) for p in FILES}


def hex_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def lum(c):
    return max(c)


# ------------------------------------------------------------------ unit: scenes
from app import scenes  # noqa: E402
from app.away_mode import AwayModeManager  # noqa: E402
from app.effects import LightingEngine  # noqa: E402
from app.scheduler import DailyScheduler  # noqa: E402

for s in scenes.SCENES:
    st = s["settings"]
    cols = [hex_rgb(st["color1"]), hex_rgb(st["color2"])]
    check("scene %s is 100%% brightness" % s["id"], st["brightness"] == 100, st["brightness"])
    check("scene %s uses a steady/wave style (never dimming breathing)" % s["id"], st["style"] in ("static", "wave"), st["style"])
    check("scene %s palette is bright and cohesive (2 vivid colors)" % s["id"],
          len(cols) == 2 and all(lum(c) >= 200 for c in cols), cols)
check("scene ids are work/relax/evening", [s["id"] for s in scenes.SCENES] == ["work", "relax", "evening"])
pub = scenes.public_list()
check("public scene list includes Favorite", any(x["id"] == "favorite" for x in pub["scenes"]))

# ------------------------------------------------------------------ unit: away render
class DummyBridge:
    device_controls = None

    def get_enabled_map(self):
        return {}

    def apply_palette(self, *a, **k):
        pass

    def status(self):
        return {}

    def list_devices(self):
        return []


class DummyTelemetry:
    def read(self):
        return {}


eng = LightingEngine(bridge=DummyBridge(), telemetry=DummyTelemetry())
eng.update_settings({"mode": "theme", "theme_id": "christmas_eve", "use_custom_colors": False,
                     "style": "wave", "brightness": 100, "speed": 0.45})
cfg_before = CONFIG.read_bytes() if CONFIG.exists() else None
base = [(255, 20, 20)] * 8
t = time.monotonic()
f, dp, b = eng._apply_away(base, None, 100, t)
check("away render idle: untouched when not away", f == base and b == 100, (f[:1], b))
eng.set_away(True)
levels = []
bright = []
for i in range(1, 70):
    f, dp, b = eng._apply_away(base, None, 100, t + i * 0.06)
    levels.append(eng.away_state()["level"])
    bright.append(b)
mid = bright[len(bright) // 4]
check("away ease is gradual (~3 s), not a snap", 100 > mid > 28, mid)
check("away glow settles at ~25-30% steady", 25 <= bright[-1] <= 30, bright[-1])
f, dp, b = eng._apply_away(base, None, 100, t + 5.0)
steady_a = f
f, dp, b = eng._apply_away([(0, 230, 64)] * 8, None, 100, t + 5.5)
check("away glow is steady (same frame regardless of animation phase)", f == steady_a, (f[:2], steady_a[:2]))
check("away glow keeps the active look's palette (crimson/emerald family)",
      all((c[0] > c[1] and c[0] > c[2]) or (c[1] > c[0] and c[1] > c[2]) for c in f), f[:4])
# Status lighting on top of away glow stays bright
eng.trigger_status_effect("emerald_flash")
f2, dp2, b2 = eng._apply_status_overlay(f, None, b, time.monotonic())
check("status flash during away is bright (brightness lifted toward 100)", b2 >= 95, b2)
eng._status_fx = None
eng._status_queue.clear()
eng.set_away(False)
f, dp, b = eng._apply_away(base, None, 100, t + 6.0)
check("leaving away restores instantly (no lingering dim)", f == base and b == 100 and eng.away_state()["level"] == 0.0, b)
check("away never changes saved brightness", eng.brightness == 100, eng.brightness)
check("away never writes config.json", (CONFIG.read_bytes() if CONFIG.exists() else None) == cfg_before)

# ------------------------------------------------------------------ unit: away manager
class FakeEngine:
    def __init__(self):
        self.away = False
        self.calls = []

    def set_away(self, active):
        self.away = bool(active)
        self.calls.append(bool(active))

    def away_state(self):
        return {"on": self.away, "level": 1.0 if self.away else 0.0}


tmp = Path(tempfile.mkdtemp())
idle = {"v": 5.0}
gm = {"v": False}
fe = FakeEngine()
m = AwayModeManager(tmp, fe, game_mode_active=lambda: gm["v"], idle_reader=lambda: idle["v"], supported=True)
st = m.poll_once()
check("away mode default off", st["enabled"] is False and st["active"] is False and st["idle_minutes"] == 10, st)
check("away mode default status text 'Off'", st["status_text"] == "Off", st["status_text"])
idle["v"] = 3600.0
st = m.poll_once()
check("disabled away mode never dims even when idle", st["active"] is False and fe.away is False)

st = m.update({"enabled": True})
check("enabled + idle past 10 min -> away", st["active"] is True and fe.away is True, st)
check("away status text", st["status_text"] == "Away \u2014 will restore on input".encode().decode("unicode_escape")
      or st["status_text"].startswith("Away"), st["status_text"])
disk = json.loads((tmp / "away_mode.json").read_text())
check("away settings persisted", disk == {"enabled": True, "idle_minutes": 10}, disk)
idle["v"] = 0.5
st = m.poll_once()
check("input resumes -> instant restore", st["active"] is False and fe.away is False, st)
check("watching status text", st["status_text"].startswith("Watching"), st["status_text"])

st = m.update({"idle_minutes": 2})
idle["v"] = 119.0
check("custom threshold: 119 s < 2 min -> not away", m.poll_once()["active"] is False)
idle["v"] = 120.0
check("custom threshold: 120 s >= 2 min -> away", m.poll_once()["active"] is True)
for bad in (0, 121, "abc"):
    try:
        m.update({"idle_minutes": bad})
        check("invalid idle_minutes %r rejected" % bad, False)
    except ValueError:
        check("invalid idle_minutes %r rejected" % bad, True)
check("invalid value did not change idle_minutes", m.idle_minutes == 2, m.idle_minutes)

# Game Mode interplay
gm["v"] = True
st = m.poll_once()
check("Game Mode active -> away skipped and restored", st["active"] is False and fe.away is False
      and st["paused_for_game_mode"] is True, st)
gm["v"] = False
st = m.poll_once()
check("after Game Mode ends, still-idle PC goes away again", st["active"] is True and fe.away is True, st)
st = m.update({"enabled": False})
check("turning away mode off restores immediately", st["active"] is False and fe.away is False, st)

m2 = AwayModeManager(tmp, FakeEngine(), idle_reader=lambda: 9999.0, supported=True)
check("away settings reload from disk (enabled false, 2 min)", m2.enabled is False and m2.idle_minutes == 2)

fe3 = FakeEngine()
m3 = AwayModeManager(Path(tempfile.mkdtemp()), fe3, idle_reader=lambda: None, supported=False)
st = m3.update({"enabled": True})
check("unsupported platform reports supported false and never dims",
      st["supported"] is False and st["active"] is False and fe3.away is False, st)

# ------------------------------------------------------------------ unit: scheduler migration + summary
tmp2 = Path(tempfile.mkdtemp())
(tmp2 / "schedule.json").write_text(json.dumps({
    "enabled": False,
    "rules": [
        {"id": "morning_focus", "time": "08:00", "preset": "focus", "label": "Morning Focus", "enabled": True},
        {"id": "legacy", "time": "21:30", "preset": "saved:My Look", "label": "", "enabled": True},
    ],
    "last_triggered": None,
    "fired": {},
}))
applied = []


def vt(x):
    x = str(x)
    if x.lower().startswith("saved:"):
        return "preset:" + x[6:]
    if x in ("work", "relax", "evening") or x.startswith("scene:"):
        return "scene:" + x.replace("scene:", "")
    return x


sch = DailyScheduler(tmp2, apply_target=lambda x: applied.append(x), validate_target=vt,
                     preset_name=lambda x: {"scene:evening": "Evening"}.get(x, x.replace("preset:", "")))
stt = sch.status(datetime(2026, 12, 28, 12, 0))
check("migration keeps v2.2 rules", [r["id"] for r in stt["rules"]] == ["morning_focus", "legacy"], stt["rules"])
check("migration normalizes legacy saved: to preset:", stt["rules"][1]["preset"] == "preset:My Look", stt["rules"][1])
check("migrated schedule stays off", stt["enabled"] is False)
check("off summary is plain English", stt["summary"] == "Schedule is off \u2014 turn on to switch scenes automatically", stt["summary"])
check("rows expose plain-English text", stt["rows"][0]["text"] == "At 8:00 AM \u2192 Morning Focus"
      or stt["rows"][0]["text"].startswith("At 8:00 AM"), stt["rows"][0])

stt = sch.update({"rows": [{"id": "a", "time": "08:00", "target": "scene:work"},
                           {"id": "b", "time": "18:00", "target": "evening"}]})
check("rows alias accepted (target key)", [r["preset"] for r in stt["rules"]] == ["scene:work", "scene:evening"], stt["rules"])
stt = sch.update({"enabled": True})
s_noon = sch.status(datetime(2026, 12, 28, 12, 0))
check("on summary: Next: Evening at 6:00 PM", s_noon["summary"] == "Next: Evening at 6:00 PM today", s_noon["summary"])
s_night = sch.status(datetime(2026, 12, 28, 23, 0))
check("on summary after last row points to tomorrow", s_night["summary"].startswith("Next: ") and "8:00 AM" in s_night["summary"],
      s_night["summary"])
fired = sch.check(datetime(2026, 12, 28, 18, 0))
check("scene row fires at its time", applied == ["scene:evening"] and fired and fired[0]["ok"], (applied, fired))
stt = sch.update({"remove": "a"})
check("remove row", [r["id"] for r in stt["rules"]] == ["b"], stt["rules"])
stt = sch.update({"add": {"time": "7:05", "preset": "relax"}})
check("add row normalizes time + scene", any(r["time"] == "07:05" and r["preset"] == "scene:relax" for r in stt["rules"]))
saved = json.loads((tmp2 / "schedule.json").read_text())
check("saved schedule keeps enabled flag + rules", saved["enabled"] is True and len(saved["rules"]) == 2, saved)

fresh = DailyScheduler(Path(tempfile.mkdtemp()), apply_target=lambda x: None)
check("brand-new schedule is off by default", fresh.status()["enabled"] is False)

# ------------------------------------------------------------------ HTTP tests
PORT = int(os.environ.get("LIGHTER_SMOKE_PORT", "8799"))
proc = subprocess.Popen(
    [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
    cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
)
base_url = "http://127.0.0.1:%d" % PORT


def req(path, method="GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(base_url + path, data=data, method=method, headers={"Content-Type": "application/json"})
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
    with urllib.request.urlopen(base_url + path, timeout=10) as resp:
        return resp.read().decode()


FAV = {"mode": "theme", "theme_id": "christmas_eve", "use_custom_colors": False, "style": "wave",
       "brightness": 100, "speed": 0.45}

try:
    for _ in range(60):
        try:
            req("/api/health")
            break
        except Exception:
            time.sleep(0.5)

    code, st = req("/api/state")
    check("/api/state version >= 2.9.0", code == 200 and tuple(map(int, str(st.get("version")).split("."))) >= (2, 9, 0), st.get("version"))
    check("/api/state includes away_mode + schedule summary",
          isinstance(st.get("away_mode"), dict) and isinstance(st.get("schedule"), dict) and "summary" in st["schedule"],
          (st.get("away_mode"), st.get("schedule")))

    # ---- scenes
    code, sc = req("/api/scenes")
    ids = [x["id"] for x in sc.get("scenes", [])]
    check("GET /api/scenes lists Work/Relax/Evening (+Favorite)",
          code == 200 and ids[:3] == ["work", "relax", "evening"] and "favorite" in ids, ids)
    for sid in ("work", "relax", "evening"):
        code, r = req("/api/scenes/apply", "POST", {"scene": sid})
        s = r.get("state") or {}
        cols = [hex_rgb(c) for c in s.get("custom_colors", [])]
        want = scenes.SCENE_BY_ID[sid]["settings"]
        check("apply scene %s -> 100%% brightness, scene palette" % sid,
              code == 200 and s.get("brightness") == 100 and s.get("mode") == "theme" and s.get("use_custom_colors")
              and [c.upper() for c in s.get("custom_colors", [])] == [want["color1"], want["color2"]]
              and s.get("style") == want["style"] and r.get("active") == sid,
              {k: s.get(k) for k in ("brightness", "custom_colors", "style")})
        time.sleep(0.4)
        prev = [hex_rgb(c) for c in (req("/api/state")[1].get("preview_colors") or [])]
        check("scene %s renders bright (no dim LEDs in preview)" % sid,
              bool(prev) and min(lum(c) for c in prev) >= 120, prev[:4])
    code, r = req("/api/scenes/evening/apply", "POST", {})
    check("POST /api/scenes/{id}/apply works", code == 200 and r.get("scene") == "evening", code)
    code, r = req("/api/scenes/apply", "POST", {"scene": "favorite"})
    s = r.get("state") or {}
    check("apply scene favorite restores Favorite Look at 100%",
          code == 200 and s.get("brightness") == 100 and (s.get("theme_id") == "christmas_eve" or r.get("source") == "saved"),
          {k: s.get(k) for k in ("theme_id", "brightness")})
    code, r = req("/api/scenes/apply", "POST", {"scene": "nope"})
    check("unknown scene -> 404", code == 404, code)

    # Game Mode cleared by applying a scene
    req("/api/game-mode", "POST", {"enabled": True})
    req("/api/scenes/apply", "POST", {"scene": "work"})
    gmst = req("/api/game-mode")[1]
    check("applying a scene leaves Game Mode", gmst.get("active") is False, gmst.get("active"))

    # ---- scheduler
    code, sch = req("/api/schedule")
    orig_rules = [{k: r[k] for k in ("id", "time", "preset", "label", "enabled") if k in r} for r in sch["rules"]]
    orig_enabled = sch["enabled"]
    check("schedule has scenes + themes options",
          [x["value"] for x in sch.get("scenes", [])] == ["scene:work", "scene:relax", "scene:evening", "favorite"]
          and len(sch.get("themes", [])) > 0, sch.get("scenes"))
    code, sch = req("/api/schedule", "POST", {"rules": [
        {"id": "v29a", "time": "08:00", "preset": "scene:work"},
        {"id": "v29b", "time": "18:00", "preset": "evening"},
        {"id": "v29c", "time": "22:00", "preset": "favorite"},
    ], "enabled": False})
    rows = sch.get("rows", [])
    check("scheduler rows CRUD: set 3 rows with scenes/favorite",
          code == 200 and [r["target"] for r in rows] == ["scene:work", "scene:relax", "scene:evening"][:0] + ["scene:work", "scene:evening", "favorite"],
          [r.get("target") for r in rows])
    check("rows read plain English", rows and rows[1]["text"] == "At 6:00 PM \u2192 Evening", rows[1]["text"] if rows else None)
    check("schedule off summary", sch.get("enabled") is False and sch.get("summary") == "Schedule is off \u2014 turn on to switch scenes automatically",
          sch.get("summary"))
    code, sch = req("/api/schedule", "POST", {"enabled": True})
    check("schedule on summary starts with Next:", str(sch.get("summary", "")).startswith("Next: "), sch.get("summary"))
    req("/api/schedule", "POST", {"enabled": False})
    code, sch = req("/api/schedule", "POST", {"add": {"time": "13:00", "preset": "relax"}})
    check("add row", code == 200 and len(sch["rules"]) == 4, len(sch.get("rules", [])))
    code, sch = req("/api/schedule", "POST", {"remove": "v29c"})
    check("remove row", code == 200 and all(r["id"] != "v29c" for r in sch["rules"]), code)
    code, sch = req("/api/schedule", "POST", {"update": {"id": "v29a", "preset": "scene:relax"}})
    check("update row target", code == 200 and any(r["id"] == "v29a" and r["preset"] == "scene:relax" for r in sch["rules"]))
    themes = sch.get("themes") or []
    if themes:
        code, sch = req("/api/schedule", "POST", {"add": {"time": "14:00", "preset": themes[0]["value"]}})
        check("theme target accepted", code == 200, code)

    # scene fires via scheduler
    if datetime.now().second > 30:
        time.sleep(61 - datetime.now().second)
    now_hm = datetime.now().strftime("%H:%M")
    req("/api/favorite/apply", "POST", {})
    req("/api/schedule", "POST", {"rules": [{"id": "v29fire", "time": now_hm, "preset": "scene:evening"}], "enabled": True})
    lt = {}
    for _ in range(40):
        time.sleep(1)
        lt = req("/api/schedule")[1].get("last_triggered") or {}
        if lt.get("rule_id") == "v29fire":
            break
    s = req("/api/state")[1]
    check("scheduler applied Evening scene", lt.get("rule_id") == "v29fire" and lt.get("ok") is True
          and [c.upper() for c in s.get("custom_colors", [])] == ["#FFB300", "#FF1744"] and s.get("brightness") == 100,
          (lt, s.get("custom_colors"), s.get("brightness")))
    req("/api/schedule", "POST", {"rules": orig_rules, "enabled": orig_enabled})
    sch = req("/api/schedule")[1]
    check("schedule restored (and not left enabled)", sch["enabled"] == orig_enabled, sch["enabled"])

    # ---- away mode API
    code, aw = req("/api/away-mode")
    check("GET /api/away-mode default off", code == 200 and aw.get("enabled") is False and aw.get("idle_minutes") == 10
          and all(k in aw for k in ("active", "idle_seconds", "supported")), aw)
    code, aw = req("/api/away-mode", "POST", {"idle_minutes": 15})
    disk = json.loads((STATE / "away_mode.json").read_text()) if (STATE / "away_mode.json").exists() else {}
    check("POST /api/away-mode sets idle minutes + persists, stays off",
          code == 200 and aw.get("idle_minutes") == 15 and aw.get("enabled") is False and disk.get("idle_minutes") == 15, (aw, disk))
    code, aw = req("/api/away-mode", "POST", {"idle_minutes": 500})
    check("POST /api/away-mode rejects out-of-range minutes", code == 400, code)
    code, aw = req("/api/away-mode", "POST", {"idle_minutes": 10})
    st = req("/api/state")[1]
    check("/api/state away_mode enabled false", (st.get("away_mode") or {}).get("enabled") is False, st.get("away_mode"))

    # ---- status lighting still healthy
    req("/api/mode", "POST", FAV)
    code, t = req("/api/status-lighting/test", "POST", {"event": "hub_sync"})
    check("Status Lighting Test preview still plays", code == 200 and t.get("ok", True) is not False, t)
    time.sleep(float(t.get("duration_s") or 2.5) + 1.0)
    s = req("/api/state")[1]
    check("Status Lighting returns to Christmas Eve wave at 100%",
          s.get("theme_id") == "christmas_eve" and s.get("brightness") == 100, (s.get("theme_id"), s.get("brightness")))

    html = raw("/")
    js = raw("/static/app.js")
    check("UI has Scenes buttons", 'id="sceneGrid"' in html and "/api/scenes/apply" in js)
    check("UI has plain-English scheduler", "Time-of-Day Scene Scheduler" in html and 'optgroup label="Scenes"' in js
          and "sched-word" in js)
    check("UI has Away Mode card", all(k in html for k in ('id="awayModeCard"', 'id="awayModeToggle"', 'id="awayIdleMinutes"',
                                                          'id="awayModeStatus"')) and "/api/away-mode" in js)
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
