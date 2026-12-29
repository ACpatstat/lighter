"""Lighter v3.0 smoke test: Custom Scene Editor (create / rename / edit / delete, bright floor
lifting, clash warning on a muddy pair, custom scene in scheduler options + scenes list,
Favorite Look = custom scene, Away Mode glow in a custom scene's own palette, scheduler
fallback when a scheduled custom scene is deleted), live preview + undo (10+ steps) + cancel +
commit, auto-cancel timeout, Status Lighting flash returning to a custom scene, version 3.0.0, UI."""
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
                             "game_mode.json", "recovery.jsonl", "status_lighting.json", "away_mode.json",
                             "custom_scenes.json")] + [CONFIG]
before = {p: snapshot(p) for p in FILES}

FAV = {"mode": "theme", "theme_id": "christmas_eve", "use_custom_colors": False, "style": "wave",
       "brightness": 100, "speed": 0.45}


def hex_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def look_of(s):
    return {k: s.get(k) for k in ("mode", "theme_id", "style", "custom_colors", "use_custom_colors", "brightness", "speed")}


# ------------------------------------------------------------------ unit: color checks
from app import custom_scenes as cs  # noqa: E402
from app.effects import LightingEngine  # noqa: E402

a = cs.analyze("#808080", "#333333", 20)
check("bright floor: dull gray colors are lifted to vivid", a["brightened"] and a["color1"] != "#808080"
      and cs.hsv_of(a["color1"])[1] >= cs.MIN_SAT and cs.hsv_of(a["color1"])[2] >= cs.MIN_VAL, a["color1"])
check("bright floor: brightness 20 raised to 60", a["brightness"] == 60, a["brightness"])
check("bright floor message says 'Brightened to stay vivid'", a["brightened_message"] == "Brightened to stay vivid")
a = cs.analyze("#550000", None, 100)
check("bright floor: dark crimson lifted", a["brightened"] and cs.hsv_of(a["color1"])[2] >= cs.MIN_VAL, a["color1"])
a = cs.analyze("#FF1744", "#00E676", 100)
check("bright vivid picks are not changed", not a["brightened"] and a["color1"] == "#FF1744" and a["color2"] == "#00E676", a)
check("crimson + emerald (Alan's favorite pair) gives no clash warning", not a["clash"], a["warnings"])
a = cs.analyze("#FF0000", "#00FFFF", 100)
check("clash warning on a muddy pair (red + cyan)", a["clash"] and any(w["kind"] == "muddy" for w in a["warnings"]), a["warnings"])
check("muddy pair gets a suggested fix swatch", bool(a["suggestion"]) and a["suggestion"]["label"].startswith("Try "), a["suggestion"])
a = cs.analyze("#FF1744", "#FF2040", 100)
check("near-identical pair warns about low contrast", any(w["kind"] == "low_contrast" for w in a["warnings"]), a["warnings"])
a = cs.analyze("#FFB300", "#FF1744", 100)
check("Evening amber + crimson pair is fine", not a["warnings"], a["warnings"])
check("8 bright cohesive swatches", len(cs.SWATCHES) == 8 and all(max(hex_rgb(s["hex"])) >= 200 for s in cs.SWATCHES))
check("custom ref parsing", cs.custom_id_from_ref("scene:custom:abc123") == "abc123"
      and cs.custom_id_from_ref("custom:abc123") == "abc123" and cs.custom_id_from_ref("scene:work") is None)

tmpstore = cs.CustomSceneStore(Path(tempfile.mkdtemp()))
sc, info = tmpstore.create({"name": "Unit", "color1": "#404040", "color2": "#00FFFF", "brightness": 10, "effect": "steady"})
check("store create lifts dull color + brightness floor and persists",
      sc["brightness"] == 60 and sc["effect"] == "steady" and tmpstore.path.exists() and info["brightened"], sc)
try:
    tmpstore.create({"name": "unit"})
    dup = False
except ValueError:
    dup = True
check("duplicate scene name rejected", dup)

# ------------------------------------------------------------------ unit: away glow uses the custom scene's palette
class DummyBridge:
    device_controls = None

    def get_enabled_map(self):
        return {}

    def apply_palette(self, *a, **k):
        pass


try:
    eng = LightingEngine(bridge=DummyBridge(), telemetry=None)
    eng.apply_look_transient({"mode": "theme", "style": "static", "color1": "#40C4FF", "color2": "#B44CFF",
                              "use_custom_colors": True, "brightness": 100})
    pal = eng._active_palette_rgb()
    check("Away Mode palette follows the custom scene colors", pal == [(64, 196, 255), (180, 76, 255)], pal)
    snap = eng.snapshot_look()
    eng.apply_look_transient({"color1": "#FFD600", "brightness": 70})
    eng.apply_look_transient(snap)
    check("snapshot/restore of look settings is exact", eng.snapshot_look() == snap)
except Exception as exc:
    check("engine unit checks", False, exc)

# ------------------------------------------------------------------ HTTP tests
PORT = int(os.environ.get("LIGHTER_SMOKE_PORT", "8798"))
env = dict(os.environ, LIGHTER_EDITOR_TIMEOUT_S="4")
proc = subprocess.Popen(
    [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
    cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env,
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


try:
    for _ in range(60):
        try:
            req("/api/health")
            break
        except Exception:
            time.sleep(0.5)

    code, st = req("/api/state")
    check("/api/state version >= 3.0.0", code == 200 and tuple(map(int, str(st.get("version")).split("."))) >= (3, 0, 0), st.get("version"))
    req("/api/mode", "POST", FAV)
    sched0 = req("/api/schedule")[1]
    orig_rules = [{k: r[k] for k in ("id", "time", "preset", "label", "enabled") if k in r} for r in sched0["rules"]]
    orig_enabled = sched0["enabled"]
    fav0 = req("/api/favorite")[1]

    # ---- create
    code, r = req("/api/scenes/custom", "POST", {"name": "V30 Temp", "color1": "#40C4FF", "color2": "#B44CFF",
                                                 "effect": "wave", "speed": 0.35, "brightness": 100})
    scene = r.get("scene") or {}
    cid = scene.get("custom_id")
    check("POST /api/scenes/custom creates a scene", code == 200 and cid and scene.get("id") == "custom:" + cid
          and scene.get("value") == "scene:custom:" + cid, r)
    check("custom_scenes.json written", (STATE / "custom_scenes.json").exists())
    code, r = req("/api/scenes/custom", "POST", {"name": "V30 Dull", "color1": "#777777", "color2": "#40C4FF", "brightness": 15})
    dull = r.get("scene") or {}
    check("create lifts dull color and brightness floor",
          code == 200 and dull.get("brightness") == 60 and (r.get("analysis") or {}).get("brightened") is True, r.get("scene"))
    code, r = req("/api/scenes/custom", "POST", {"name": "V30 Muddy", "color1": "#FF0000", "color2": "#00FFFF"})
    check("create with muddy pair still saves (warn only) and returns clash warning",
          code == 200 and (r.get("analysis") or {}).get("clash") is True and len(r.get("warnings") or []) >= 1, r.get("warnings"))
    code, r = req("/api/scenes/check", "POST", {"color1": "#FF0000", "color2": "#00FFFF"})
    check("POST /api/scenes/check reports muddy clash", code == 200 and r.get("clash") is True, r)
    code, r = req("/api/scenes/custom", "POST", {"name": "v30 temp"})
    check("duplicate name -> 400", code == 400, code)
    code, r = req("/api/scenes/custom", "POST", {"color1": "#FF0000"})
    check("missing name -> 400", code == 400, code)

    # ---- listed in scenes
    code, scl = req("/api/scenes")
    ids = [x["id"] for x in scl.get("scenes", [])]
    check("GET /api/scenes includes custom scenes (before Favorite)",
          "custom:" + cid in ids and ids.index("custom:" + cid) < ids.index("favorite") and ids[:3] == ["work", "relax", "evening"], ids)
    check("GET /api/scenes exposes swatches + min brightness", len(scl.get("swatches") or []) == 8 and scl.get("min_brightness") == 60)

    # ---- apply custom scene
    code, r = req("/api/scenes/apply", "POST", {"scene": "custom:" + cid})
    s = r.get("state") or {}
    check("apply custom scene -> its colors, wave, 100%",
          code == 200 and [c.upper() for c in s.get("custom_colors", [])] == ["#40C4FF", "#B44CFF"] and s.get("style") == "wave"
          and s.get("brightness") == 100 and r.get("active") == "custom:" + cid, {k: s.get(k) for k in ("custom_colors", "style", "brightness")})
    code, r = req("/api/scenes/custom:" + cid + "/apply", "POST", {})
    check("POST /api/scenes/custom:{id}/apply works", code == 200, code)

    # ---- scheduler options + target
    sch = req("/api/schedule")[1]
    check("scheduler options include scene:custom:<id>",
          any(x.get("value") == "scene:custom:" + cid for x in sch.get("scenes", [])), sch.get("scenes"))
    code, sch = req("/api/schedule", "POST", {"rules": [{"id": "v30a", "time": "19:00", "preset": "scene:custom:" + cid}], "enabled": False})
    rows = sch.get("rows", [])
    check("scheduler accepts custom scene row with plain-English text",
          code == 200 and rows and rows[0]["target"] == "scene:custom:" + cid and "V30 Temp" in rows[0]["text"], rows)

    # ---- favorite = custom scene
    code, f = req("/api/favorite", "POST", {"preset": "scene:custom:" + cid})
    check("custom scene can be starred as Favorite Look", code == 200 and f.get("preset") == "scene:custom:" + cid, f)
    req("/api/mode", "POST", FAV)
    code, f = req("/api/favorite/apply", "POST", {})
    s = req("/api/state")[1]
    check("Favorite Look applies the starred custom scene",
          code == 200 and f.get("source") == "custom_scene" and [c.upper() for c in s.get("custom_colors", [])] == ["#40C4FF", "#B44CFF"], f)
    req("/api/favorite", "POST", {"preset": fav0.get("preset")})

    # ---- rename / edit
    code, r = req("/api/scenes/custom/" + cid, "PUT", {"name": "V30 Renamed"})
    check("PUT renames custom scene", code == 200 and (r.get("scene") or {}).get("name") == "V30 Renamed", r.get("scene"))
    sch = req("/api/schedule")[1]
    check("renamed scene shows new name in scheduler row", sch.get("rows") and "V30 Renamed" in sch["rows"][0]["text"], sch.get("rows"))
    code, r = req("/api/scenes/custom/" + cid, "PUT", {"effect": "steady", "brightness": 80})
    scn = r.get("scene") or {}
    check("PUT edits effect/brightness, keeps colors", code == 200 and scn.get("effect") == "steady" and scn.get("brightness") == 80
          and scn.get("color1") == "#40C4FF", scn)
    code, r = req("/api/scenes/custom/deadbeef", "PUT", {"name": "x"})
    check("PUT unknown -> 404", code == 404, code)
    req("/api/scenes/custom/" + cid, "PUT", {"effect": "wave", "brightness": 100})

    # ---- Status Lighting flash returns to custom scene
    req("/api/scenes/apply", "POST", {"scene": "custom:" + cid})
    code, t = req("/api/status-lighting/test", "POST", {"event": "hub_sync"})
    check("Status Lighting test plays over custom scene", code == 200 and t.get("ok", True) is not False, t)
    time.sleep(float(t.get("duration_s") or 2.5) + 1.2)
    s = req("/api/state")[1]
    check("Status Lighting flash returns to the custom scene",
          [c.upper() for c in s.get("custom_colors", [])] == ["#40C4FF", "#B44CFF"] and s.get("brightness") == 100
          and s.get("active_scene") == "custom:" + cid, (s.get("custom_colors"), s.get("active_scene")))

    # ---- Away Mode with custom scene (still off; glow uses scene palette - unit checked above)
    aw = req("/api/away-mode")[1]
    check("Away Mode still off", aw.get("enabled") is False, aw.get("enabled"))

    # ---- editor: begin / preview / undo / cancel
    req("/api/mode", "POST", FAV)
    time.sleep(0.3)
    pre = look_of(req("/api/state")[1])
    cfg_pre = CONFIG.read_bytes() if CONFIG.exists() else None
    code, b = req("/api/editor/begin", "POST", {})
    check("POST /api/editor/begin snapshots current look", code == 200 and b.get("active") and (b.get("snapshot") or {}).get("theme_id") == "christmas_eve", b.get("snapshot"))
    check("undo disabled at start (empty stack)", b.get("can_undo") is False and b.get("undo_depth") == 0, b.get("undo_depth"))
    palette = ["#FF1744", "#00E676", "#40C4FF", "#00E5D0", "#B44CFF", "#FFB300", "#FF2BD6", "#FFD600",
               "#FF1744", "#40C4FF", "#B44CFF", "#00E676", "#FFB300"]
    last = None
    for i, col in enumerate(palette):
        code, last = req("/api/editor/preview", "POST", {"color1": col, "color2": "#00E676" if col != "#00E676" else "#FF1744",
                                                          "effect": "wave", "speed": 0.4, "brightness": 100})
        time.sleep(0.05)
    s = req("/api/state")[1]
    check("preview applies to the live look (devices + preview bar)",
          s.get("use_custom_colors") and s.get("custom_colors", [""])[0].upper() == palette[-1], s.get("custom_colors"))
    check("preview does not persist to config.json", (CONFIG.read_bytes() if CONFIG.exists() else None) == cfg_pre)
    check("undo stack holds 10+ steps", last.get("undo_depth", 0) >= 10 and last.get("can_undo") is True, last.get("undo_depth"))
    check("undo limit >= 10", last.get("undo_limit", 0) >= 10, last.get("undo_limit"))
    code, u = req("/api/editor/undo", "POST", {})
    d = u.get("draft") or {}
    check("undo restores previous preview step", u.get("undone") and d.get("color1") == palette[-2], d)
    for _ in range(30):
        code, u = req("/api/editor/undo", "POST", {})
        if not u.get("can_undo"):
            break
    check("undo empties stack and then reports nothing to undo", u.get("can_undo") is False, (u.get("undo_depth"), u.get("undone")))
    # scheduler paused while editing
    code, c = req("/api/editor/cancel", "POST", {})
    s = look_of(req("/api/state")[1])
    check("cancel restores exactly the look from before editing", c.get("cancelled") and s == pre, (s, pre))
    check("cancel leaves config.json as before", (CONFIG.read_bytes() if CONFIG.exists() else None) == cfg_pre)

    # ---- commit keeps preview
    req("/api/editor/begin", "POST", {})
    req("/api/editor/preview", "POST", {"color1": "#FFB300", "color2": "#FF1744", "effect": "steady", "brightness": 90})
    code, c = req("/api/editor/commit", "POST", {})
    s = req("/api/state")[1]
    cfg = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
    check("commit keeps the previewed look and saves it",
          c.get("committed") and [x.upper() for x in s.get("custom_colors", [])] == ["#FFB300", "#FF1744"]
          and s.get("style") == "static" and s.get("brightness") == 90
          and [x.upper() for x in cfg.get("custom_colors", [])] == ["#FFB300", "#FF1744"], (s.get("custom_colors"), cfg.get("custom_colors")))
    check("editor inactive after commit", req("/api/editor")[1].get("active") is False)
    code, c = req("/api/editor/cancel", "POST", {})
    check("cancel with no session is a harmless no-op", code == 200 and c.get("cancelled") is False, c)

    # ---- preview brightness floor
    req("/api/mode", "POST", FAV)
    req("/api/editor/begin", "POST", {})
    code, p = req("/api/editor/preview", "POST", {"color1": "#505050", "brightness": 5})
    d = p.get("draft") or {}
    check("preview enforces bright floor (brightness >= 60, dull color lifted)",
          d.get("brightness") == 60 and (p.get("analysis") or {}).get("brightened") is True, d)

    # ---- auto-cancel timeout (4 s in this test)
    code, c = req("/api/editor/cancel", "POST", {})
    pre = look_of(req("/api/state")[1])
    req("/api/editor/begin", "POST", {})
    req("/api/editor/preview", "POST", {"color1": "#FF2BD6", "color2": "#40C4FF"})
    time.sleep(6.5)
    e = req("/api/editor")[1]
    s = look_of(req("/api/state")[1])
    check("auto-cancel after timeout restores pre-edit look",
          e.get("active") is False and (e.get("last_end") or {}).get("reason") == "timeout" and s == pre, (e.get("last_end"), s, pre))

    # heartbeat keeps session alive
    req("/api/editor/begin", "POST", {})
    for _ in range(3):
        time.sleep(2)
        req("/api/editor/heartbeat", "POST", {})
    check("heartbeat keeps the editor session open past the timeout", req("/api/editor")[1].get("active") is True)
    req("/api/editor/cancel", "POST", {})

    # ---- delete with scheduler fallback
    req("/api/favorite", "POST", {"preset": "scene:custom:" + cid})
    code, r = req("/api/scenes/custom/" + cid, "DELETE")
    check("DELETE removes custom scene", code == 200 and r.get("deleted") == "custom:" + cid, r)
    check("delete warns about scheduler rows and falls back to Favorite",
          r.get("schedule_fallback_rows") == ["19:00"] and any("Favorite" in w for w in r.get("warnings", [])), r.get("warnings"))
    sch = req("/api/schedule")[1]
    check("scheduler row now uses Favorite", sch.get("rules") and sch["rules"][0]["preset"] == "favorite", sch.get("rules"))
    check("favorite reset to default after deleting starred custom scene",
          r.get("favorite_reset") is True and req("/api/favorite")[1].get("is_default") is True)
    code, r = req("/api/scenes/custom/" + cid, "DELETE")
    check("DELETE unknown -> 404", code == 404, code)
    for extra in (dull.get("custom_id"), ((req("/api/scenes/custom")[1].get("custom_scenes") or [{}])[0]).get("custom_id")):
        pass
    for x in req("/api/scenes/custom")[1].get("custom_scenes", []):
        if str(x.get("name", "")).startswith("V30"):
            req("/api/scenes/custom/" + x["custom_id"], "DELETE")
    left = [x for x in req("/api/scenes/custom")[1].get("custom_scenes", []) if str(x.get("name", "")).startswith("V30")]
    check("no temporary v3.0 scenes left behind", not left, left)

    # restore schedule / favorite / look
    req("/api/schedule", "POST", {"rules": orig_rules, "enabled": orig_enabled})
    req("/api/favorite", "POST", {"preset": fav0.get("preset")})
    req("/api/mode", "POST", FAV)
    sch = req("/api/schedule")[1]
    check("schedule restored (enabled unchanged)", sch.get("enabled") == orig_enabled, sch.get("enabled"))

    html = raw("/")
    js = raw("/static/app.js")
    check("UI has Custom Scene Editor", all(k in html for k in ('id="sceneEditor"', 'id="seColor1"', 'id="seColor2"', 'id="seUndoBtn"',
                                                                 'id="seCancelBtn"', 'id="seSaveBtn"', 'id="seBrightness"', 'id="sceneEditorOpenBtn"')))
    check("UI wires preview/undo/cancel/commit", all(k in js for k in ("/api/editor/preview", "/api/editor/undo", "/api/editor/cancel",
                                                                       "/api/editor/commit", "/api/editor/begin", "sendBeacon")))
    check("UI scheduler lists custom scenes", "v30Custom" in js)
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
