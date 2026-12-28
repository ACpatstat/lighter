"""Lighter v2.4 smoke test: device resync endpoint, saved looks in the Daily Schedule, v2.3 regression."""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
STATE = ROOT / "state"
results = []


def check(name, cond, detail=""):
    results.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + name + ((" - " + str(detail)) if detail else ""))


def snapshot(name):
    p = STATE / name
    return p.read_bytes() if p.exists() else None


def restore(name, data):
    p = STATE / name
    if data is None:
        if p.exists():
            p.unlink()
    else:
        p.write_bytes(data)


before_files = {n: snapshot(n) for n in ("presets.json", "schedule.json", "config.json")}

PORT = int(os.environ.get("LIGHTER_SMOKE_PORT", "8798"))
proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
                        cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
base = f"http://127.0.0.1:{PORT}"


def req(path, method="GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(base + path, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def raw(path):
    with urllib.request.urlopen(base + path, timeout=10) as resp:
        return resp.read().decode()


LOOK = "V24 Smoke Look"
try:
    for _ in range(60):
        try:
            req("/api/health")
            break
        except Exception:
            time.sleep(0.5)

    st = req("/api/state")[1]
    check("/api/state version 2.4.0", tuple(map(int, str(st.get("version")).split("."))) >= (2, 4, 0), st.get("version"))
    html = raw("/")
    js = raw("/static/app.js")
    check("UI has Connected RGB Devices card + Re-Sync All Lights button",
          "Connected RGB Devices" in html and 'id="resyncAllBtn"' in html and 'id="deviceStrip"' in html)
    check("UI JS renders optgroups Quick Presets / Your Saved Looks",
          'optgroup label="Quick Presets"' in js and 'optgroup label="Your Saved Looks"' in js)

    # ---- resync
    code, rs = req("/api/devices/resync", "POST", {})
    check("POST /api/devices/resync returns 200", code == 200, code)
    check("resync payload has ok/device_count/direct_count/devices",
          all(k in rs for k in ("ok", "device_count", "direct_count", "devices")) and isinstance(rs.get("devices"), list),
          {k: rs.get(k) for k in ("ok", "device_count", "direct_count")})
    code, _ = req("/api/devices/rescan", "POST", {})
    check("existing /api/devices/rescan still works", code == 200, code)

    # ---- schedule defaults
    code, sch = req("/api/schedule")
    orig_rules = [{k: r[k] for k in ("id", "time", "preset", "label", "enabled") if k in r} for r in sch["rules"]]
    orig_enabled = sch["enabled"]
    check("schedule enabled false by default (or unchanged)", isinstance(orig_enabled, bool), orig_enabled)
    check("GET /api/schedule lists quick_presets + saved_looks",
          len(sch.get("quick_presets", [])) == 5 and isinstance(sch.get("saved_looks"), list),
          [q["id"] for q in sch.get("quick_presets", [])])

    # ---- save a look and assign preset:<name>
    look = {"mode": "theme", "theme_id": "christmas_eve", "use_custom_colors": True, "color1": "#123456",
            "color2": "#ABCDEF", "style": "breathing", "brightness": 42, "speed": 0.8}
    req("/api/mode", "POST", look)
    req("/api/presets", "POST", {"name": LOOK})
    sch = req("/api/schedule")[1]
    check("saved look appears in schedule options as preset:<name>",
          any(o["value"] == "preset:" + LOOK for o in sch.get("saved_looks", [])), sch.get("saved_looks"))

    # Deterministic timing: the scheduler fires a rule only during its exact minute, so if the
    # current minute is nearly over, wait for the next one before scheduling "now".
    if datetime.now().second > 30:
        time.sleep(61 - datetime.now().second)
    now_hm = datetime.now().strftime("%H:%M")
    rules = orig_rules + [{"id": "v24_smoke", "time": now_hm, "preset": "preset:" + LOOK, "enabled": True}]
    code, sch = req("/api/schedule", "POST", {"rules": rules})
    rule = next((r for r in sch.get("rules", []) if r["id"] == "v24_smoke"), None)
    check("POST /api/schedule accepts preset:<saved look>", code == 200 and rule and rule["preset"] == "preset:" + LOOK,
          (code, rule))
    check("rule preset_name is friendly (no prefix)", rule and rule.get("preset_name") == LOOK, rule and rule.get("preset_name"))

    # make our rule the next one: disable others temporarily
    only = [{"id": "v24_smoke", "time": now_hm, "preset": "preset:" + LOOK, "enabled": True}]
    sch = req("/api/schedule", "POST", {"rules": only})[1]
    nxt = sch.get("next_run") or {}
    check("next_run shows friendly look name", nxt.get("preset_name") == LOOK and LOOK in nxt.get("human", "")
          and "preset:" not in nxt.get("human", "") and "preset:" not in sch.get("next_text", ""),
          (nxt.get("human"), sch.get("next_text")))

    code, bad = req("/api/schedule", "POST", {"add": {"time": "10:00", "preset": "not_a_real_preset_xyz"}})
    check("unknown schedule target rejected with 400", code == 400, (code, bad))
    code, okq = req("/api/schedule", "POST", {"add": {"id": "v24_q", "time": "10:00", "preset": "gaming"}})
    check("quick preset still accepted", code == 200 and any(r["preset"] == "gaming" for r in okq["rules"]), code)
    code, okl = req("/api/schedule", "POST", {"add": {"id": "v24_l", "time": "11:00", "preset": "saved:" + LOOK}})
    legacy = next((r for r in okl.get("rules", []) if r["id"] == "v24_l"), None)
    check("legacy saved:<name> accepted and normalized to preset:<name>",
          code == 200 and legacy and legacy["preset"] == "preset:" + LOOK, legacy)

    # ---- scheduler applies the saved look when triggered
    req("/api/quick-presets/focus/apply", "POST", {})
    s = req("/api/state")[1]
    check("switched away before trigger", s["brightness"] != 42 or s["style"] != "breathing")
    req("/api/schedule", "POST", {"rules": only, "enabled": True})
    applied = False
    for _ in range(45):
        time.sleep(1)
        sch = req("/api/schedule")[1]
        lt = sch.get("last_triggered") or {}
        if lt.get("rule_id") == "v24_smoke":
            break
    s = req("/api/state")[1]
    applied = (s["mode"] == "theme" and s["style"] == "breathing" and s["brightness"] == 42
               and [c.upper() for c in s["custom_colors"][:2]] == ["#123456", "#ABCDEF"])
    lt = sch.get("last_triggered") or {}
    check("scheduler triggered saved-look rule", lt.get("rule_id") == "v24_smoke" and lt.get("ok") is True, lt)
    check("scheduler applied the saved look", applied,
          {k: s.get(k) for k in ("mode", "style", "brightness", "custom_colors")})
    check("last_triggered preset_name friendly", lt.get("preset_name") == LOOK, lt.get("preset_name"))
    req("/api/schedule", "POST", {"enabled": False})

    # ---- delete the look: graceful
    req("/api/presets/" + LOOK.replace(" ", "%20"), "DELETE")
    code, sch = req("/api/schedule")
    rule = next((r for r in sch.get("rules", []) if r["id"] == "v24_smoke"), None)
    check("GET /api/schedule fine after saved look deleted", code == 200 and rule is not None, code)
    check("deleted look shows friendly name without prefix", rule and rule.get("preset_name") == LOOK, rule)
    code, sch2 = req("/api/schedule", "POST", {"rules": only})
    check("re-saving schedule that references deleted look does not fail", code == 200, (code, sch2))
    code, st2 = req("/api/state")
    check("server healthy after deleted look", code == 200 and tuple(map(int, str(st2.get("version")).split("."))) >= (2, 4, 0))

    from app.main import apply_schedule_target  # noqa: E402
    res = apply_schedule_target("preset:" + LOOK)
    check("applying deleted saved look is skipped gracefully", isinstance(res, dict) and res.get("skipped") is True, res)

    # ---- cleanup
    req("/api/schedule", "POST", {"rules": orig_rules, "enabled": orig_enabled})
    sch = req("/api/schedule")[1]
    check("schedule restored", [r["preset"] for r in sch["rules"]] == [r["preset"] for r in orig_rules]
          and sch["enabled"] == orig_enabled)
finally:
    proc.terminate()
    try:
        proc.wait(5)
    except Exception:
        proc.kill()
    for n, data in before_files.items():
        restore(n, data)

# ---- v2.3 regression
env = dict(os.environ, LIGHTER_SMOKE_PORT=str(PORT + 1))
r = subprocess.run([sys.executable, str(ROOT / "tests" / "smoke_v23.py")], cwd=str(ROOT), env=env,
                   capture_output=True, text=True)
for line in r.stdout.splitlines():
    print("  [v2.3] " + line)
check("existing v2.3 smoke tests pass", r.returncode == 0, r.stderr[-500:])
for n, data in before_files.items():
    restore(n, data)

print(f"{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
