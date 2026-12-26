"""Lighter v2.5 smoke test: live preview payload, favorite look, export/import looks, v2.4/v2.3 regression."""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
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


FILES = [STATE / "presets.json", STATE / "favorite.json", STATE / "schedule.json", CONFIG]
before = {p: snapshot(p) for p in FILES}
# Start from a clean favorite so the default is tested deterministically.
if (STATE / "favorite.json").exists():
    (STATE / "favorite.json").unlink()

PORT = int(os.environ.get("LIGHTER_SMOKE_PORT", "8796"))
proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
                        cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
base = "http://127.0.0.1:%d" % PORT


def req(path, method="GET", body=None, raw_body=None):
    if raw_body is not None:
        data = raw_body
    else:
        data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(base + path, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}"), dict(resp.headers)
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode() or "{}")
        except Exception:
            payload = {}
        return e.code, payload, dict(e.headers)


def raw(path):
    with urllib.request.urlopen(base + path, timeout=10) as resp:
        return resp.read().decode()


def is_christmas(s):
    return (s.get("mode") == "theme" and s.get("theme_id") == "christmas_eve" and not s.get("use_custom_colors")
            and s.get("style") == "wave" and int(s.get("brightness", -1)) == 100
            and abs(float(s.get("speed", 0)) - 0.45) < 0.011)


def preview_ok(pv):
    return (isinstance(pv, dict) and isinstance(pv.get("colors"), list) and len(pv["colors"]) >= 2
            and all(isinstance(c, str) and c.startswith("#") and len(c) == 7 for c in pv["colors"])
            and all(k in pv for k in ("style", "mode", "brightness", "speed", "label")))


LOOK_A = "V25 Smoke Look A"
LOOK_B = "V25 Smoke Look B"
try:
    for _ in range(60):
        try:
            req("/api/health")
            break
        except Exception:
            time.sleep(0.5)

    # ---------------- preview across modes
    code, st, _ = req("/api/state")
    check("/api/state version 2.5.0", tuple(map(int, str(st.get("version")).split("."))) >= (2, 5, 0), st.get("version"))
    check("/api/health version 2.5.0", tuple(map(int, str(req("/api/health")[1].get("version")).split("."))) >= (2, 5, 0))

    req("/api/mode", "POST", {"mode": "theme", "theme_id": "christmas_eve", "use_custom_colors": False,
                              "style": "wave", "brightness": 100, "speed": 0.45})
    time.sleep(0.4)
    st = req("/api/state")[1]
    pv = st.get("preview")
    check("preview payload present in theme mode", preview_ok(pv), pv)
    check("preview theme label mentions Christmas Eve + Wave",
          pv and "Christmas Eve" in pv.get("label", "") and "Wave" in pv.get("label", ""), pv and pv.get("label"))
    cols = [c.upper() for c in (pv or {}).get("colors", [])]
    check("preview theme colors are lit (not all black)", any(c != "#000000" for c in cols), cols)
    check("preview_colors still present (backward compatible)", isinstance(st.get("preview_colors"), list))

    req("/api/quick-presets/off/apply", "POST", {})
    time.sleep(0.4)
    pv = req("/api/state")[1].get("preview")
    check("preview stealth off is a dark bar", preview_ok(pv) and pv.get("stealth_off") is True
          and all(c.upper() == "#000000" for c in pv["colors"]) and "Stealth Off" in pv.get("label", ""), pv)

    for mode, want in (("ambient", "Screen Sync"), ("audio", "Audio Reactive"), ("pc_status", "PC Status")):
        req("/api/mode", "POST", {"mode": mode, "brightness": 80})
        time.sleep(0.6)
        pv = req("/api/state")[1].get("preview")
        check("preview payload in %s mode" % mode,
              preview_ok(pv) and pv.get("mode") == mode and want in pv.get("label", ""), pv)

    html = raw("/")
    js = raw("/static/app.js")
    check("UI has Live Color Preview canvas", 'id="livePreviewCanvas"' in html and "Live Color Preview" in html)
    check("UI has Back to Favorite Look button", 'id="favoriteApplyBtn"' in html and "Back to Favorite Look" in html)
    check("UI has Export/Import Looks buttons + file input",
          'id="exportLooksBtn"' in html and 'id="importLooksBtn"' in html
          and 'id="importLooksFile"' in html and 'accept=".json' in html)
    check("UI JS animates preview + stars looks", "requestAnimationFrame(v25Draw)" in js and "look-star" in js)

    # ---------------- favorite: default
    code, fav, _ = req("/api/favorite")
    check("GET /api/favorite default is Christmas Eve", code == 200 and fav.get("is_default") is True
          and fav.get("preset") is None and fav.get("name") == "Christmas Eve", fav)
    req("/api/quick-presets/focus/apply", "POST", {})
    code, res, _ = req("/api/favorite/apply", "POST", {})
    st = req("/api/state")[1]
    check("POST /api/favorite/apply default -> 200", code == 200 and res.get("ok") is True and res.get("source") == "default", (code, res.get("source")))
    check("default favorite applies Christmas Eve wave at 100% speed 0.45", is_christmas(st),
          {k: st.get(k) for k in ("mode", "theme_id", "style", "brightness", "speed", "use_custom_colors")})
    check("/api/state includes favorite info", isinstance(st.get("favorite"), dict) and st["favorite"].get("is_default") is True)

    # ---------------- star a custom look
    req("/api/mode", "POST", {"mode": "theme", "theme_id": "christmas_eve", "use_custom_colors": True,
                              "color1": "#123456", "color2": "#ABCDEF", "style": "breathing", "brightness": 42, "speed": 0.8})
    req("/api/presets", "POST", {"name": LOOK_A})
    code, fav, _ = req("/api/favorite", "POST", {"preset": LOOK_A})
    check("POST /api/favorite stars a saved look", code == 200 and fav.get("preset") == LOOK_A and fav.get("is_default") is False, fav)
    pr = req("/api/presets")[1]
    a = next((p for p in pr["presets"] if p["name"] == LOOK_A), None)
    check("GET /api/presets marks starred look favorite", a is not None and a.get("favorite") is True and pr.get("favorite") == LOOK_A,
          (a and a.get("favorite"), pr.get("favorite")))
    check("favorite.json persisted separately", (STATE / "favorite.json").exists()
          and json.loads((STATE / "favorite.json").read_text()).get("preset") == LOOK_A)
    disk = json.loads((STATE / "presets.json").read_text() or "{}")
    check("presets.json stays a plain name->look map", isinstance(disk, dict) and LOOK_A in disk
          and all(isinstance(v, dict) for v in disk.values()) and "favorite" not in disk, list(disk.keys()))

    req("/api/quick-presets/focus/apply", "POST", {})
    code, res, _ = req("/api/favorite/apply", "POST", {})
    st = req("/api/state")[1]
    ok = (st["mode"] == "theme" and st["style"] == "breathing" and st["brightness"] == 42 and st["use_custom_colors"]
          and [c.upper() for c in st["custom_colors"][:2]] == ["#123456", "#ABCDEF"])
    check("apply starred favorite restores the custom look", code == 200 and res.get("source") == "saved" and ok,
          {k: st.get(k) for k in ("mode", "style", "brightness", "custom_colors")})

    code, bad, _ = req("/api/favorite", "POST", {"preset": "No Such Look XYZ"})
    check("starring unknown look returns 404", code == 404, code)
    check("unknown star leaves favorite unchanged", req("/api/favorite")[1].get("preset") == LOOK_A)

    # ---------------- delete starred look -> fallback
    code, _, _ = req("/api/presets/" + LOOK_A.replace(" ", "%20"), "DELETE")
    fav = req("/api/favorite")[1]
    check("deleting starred look falls back to default favorite", fav.get("is_default") is True and fav.get("preset") is None, fav)
    req("/api/quick-presets/focus/apply", "POST", {})
    code, res, _ = req("/api/favorite/apply", "POST", {})
    st = req("/api/state")[1]
    check("after deleting starred look, favorite apply = Christmas Eve wave 100%", code == 200 and is_christmas(st),
          {k: st.get(k) for k in ("mode", "theme_id", "style", "brightness", "speed")})

    # star then unstar
    req("/api/presets", "POST", {"name": LOOK_A})
    req("/api/favorite", "POST", {"preset": LOOK_A})
    fav = req("/api/favorite", "POST", {"preset": None})[1]
    check("POST /api/favorite null resets to default", fav.get("is_default") is True, fav)

    # ---------------- export
    # Re-save LOOK_A from its own settings (it was re-saved from the Christmas Eve state above).
    req("/api/mode", "POST", {"mode": "theme", "theme_id": "christmas_eve", "use_custom_colors": True,
                              "color1": "#123456", "color2": "#ABCDEF", "style": "breathing", "brightness": 42, "speed": 0.8})
    req("/api/presets", "POST", {"name": LOOK_A})
    req("/api/favorite", "POST", {"preset": LOOK_A})
    code, exp, hdrs = req("/api/presets/export")
    cd = hdrs.get("Content-Disposition") or hdrs.get("content-disposition") or ""
    check("GET /api/presets/export 200", code == 200, code)
    check("export Content-Disposition attachment lighter-looks.json", "attachment" in cd and 'filename="lighter-looks.json"' in cd, cd)
    check("export shape version/exported_at/favorite/presets",
          tuple(map(int, str(exp.get("version")).split("."))) >= (2, 5, 0) and exp.get("exported_at") and exp.get("favorite") == LOOK_A
          and isinstance(exp.get("presets"), dict) and LOOK_A in exp["presets"], {k: exp.get(k) for k in ("version", "favorite")})

    # ---------------- import round trip
    req("/api/presets/" + LOOK_A.replace(" ", "%20"), "DELETE")
    names_before = [p["name"] for p in req("/api/presets")[1]["presets"]]
    code, imp, _ = req("/api/presets/import", "POST", exp)
    names_after = [p["name"] for p in req("/api/presets")[1]["presets"]]
    check("import exported JSON restores looks", code == 200 and imp.get("ok") is True and LOOK_A in names_after
          and imp.get("imported_count") == len(exp["presets"]) and imp.get("total_count") == len(names_after), (code, imp.get("imported_count")))
    check("import restores favorite", imp.get("favorite") == LOOK_A and req("/api/favorite")[1].get("preset") == LOOK_A, imp.get("favorite"))
    req("/api/quick-presets/focus/apply", "POST", {})
    req("/api/presets/" + LOOK_A.replace(" ", "%20") + "/apply", "POST", {})
    st = req("/api/state")[1]
    check("imported look applies with same settings", st["style"] == "breathing" and st["brightness"] == 42
          and [c.upper() for c in st["custom_colors"][:2]] == ["#123456", "#ABCDEF"],
          {k: st.get(k) for k in ("style", "brightness", "custom_colors")})

    # plain map import merges, keeps existing
    plain = {LOOK_B: {"mode": "theme", "theme_id": "spurs_fiesta", "style": "wave", "brightness": 77, "use_custom_colors": False}}
    code, imp, _ = req("/api/presets/import", "POST", plain)
    names_after = [p["name"] for p in req("/api/presets")[1]["presets"]]
    check("plain {name: look} import merges and preserves existing looks",
          code == 200 and imp.get("imported_count") == 1 and LOOK_B in names_after and LOOK_A in names_after
          and all(n in names_after for n in names_before), names_after)
    check("plain import without favorite leaves favorite unchanged", req("/api/favorite")[1].get("preset") == LOOK_A)

    # list-form export of GET /api/presets also accepted
    listed = {"presets": [{"name": "V25 List Look", "mode": "ambient", "brightness": 60, "subtitle": "x", "swatches": ["#000000"]}]}
    code, imp, _ = req("/api/presets/import", "POST", listed)
    check("list-form presets import accepted", code == 200 and "V25 List Look" in [p["name"] for p in req("/api/presets")[1]["presets"]], code)

    # invalid imports
    code, bad, _ = req("/api/presets/import", "POST", raw_body=b"{not json")
    check("invalid JSON import -> 400", code == 400, code)
    code, bad, _ = req("/api/presets/import", "POST", raw_body=b"[1,2,3]")
    check("non-object JSON import -> 400", code == 400, code)
    code, bad, _ = req("/api/presets/import", "POST", {"presets": "nope"})
    check("presets not an object -> 400", code == 400, code)
    code, bad, _ = req("/api/presets/import", "POST", {"Bad Look": {"mode": "disco"}})
    check("unknown mode -> 400", code == 400, (code, bad))
    code, bad, _ = req("/api/presets/import", "POST", {"Bad Colors": {"mode": "theme", "custom_colors": ["red", "blue"]}})
    check("invalid colors -> 400", code == 400, code)
    code, bad, _ = req("/api/presets/import", "POST", {"Not A Dict": 5})
    check("look that is not an object -> 400", code == 400, code)
    code, bad, _ = req("/api/presets/import", "POST", {"Out Of Range": {"brightness": 500}})
    check("brightness out of range -> 400", code == 400, code)
    names_final = [p["name"] for p in req("/api/presets")[1]["presets"]]
    check("rejected imports did not change saved looks",
          not any(n in names_final for n in ("Bad Look", "Bad Colors", "Not A Dict", "Out Of Range")), names_final)

    # invalid favorite in import ignored
    code, imp, _ = req("/api/presets/import", "POST", {"presets": {}, "favorite": "Ghost Look"})
    check("import with unknown favorite ignored safely", code == 200 and req("/api/favorite")[1].get("preset") == LOOK_A, code)

    # cleanup temp looks
    for n in (LOOK_A, LOOK_B, "V25 List Look"):
        req("/api/presets/" + n.replace(" ", "%20"), "DELETE")
    req("/api/favorite", "POST", {"preset": None})
    names_clean = [p["name"] for p in req("/api/presets")[1]["presets"]]
    check("temp looks cleaned up", names_clean == names_before, (names_clean, names_before))
finally:
    proc.terminate()
    try:
        proc.wait(5)
    except Exception:
        proc.kill()
    for p, data in before.items():
        restore(p, data)

# ---------------- regression
env = dict(os.environ, LIGHTER_SMOKE_PORT=str(PORT + 1))
r = subprocess.run([sys.executable, str(ROOT / "tests" / "smoke_v24.py")], cwd=str(ROOT), env=env,
                   capture_output=True, text=True)
for line in r.stdout.splitlines():
    print("  [v2.4] " + line)
check("existing v2.4 + v2.3 smoke tests pass", r.returncode == 0, r.stderr[-800:])
for p, data in before.items():
    restore(p, data)

print("%d/%d passed" % (sum(results), len(results)))
sys.exit(0 if all(results) else 1)
