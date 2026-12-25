"""Lighter v2.3 smoke test: OpenRGB log pruning, --loglevel 1 in launch paths, saved looks round-trip."""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app.openrgb_logs import prune_openrgb_logs  # noqa: E402

results = []


def check(name, cond, detail=""):
    results.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + name + ((" - " + str(detail)) if detail else ""))


# ---- log pruning
d = Path(tempfile.mkdtemp(prefix="orgb-logs-"))
now = time.time()
for i in range(6):
    f = d / f"OpenRGB_2026122{i}_120000.log"
    f.write_text("x" * 10)
    os.utime(f, (now - i * 3600, now - i * 3600))
(d / "notes.txt").write_text("keep me")
res = prune_openrgb_logs(d, keep=3)
left = sorted(p.name for p in d.glob("*.log"))
check("prune keeps newest 3 logs", left == ["OpenRGB_20261220_120000.log", "OpenRGB_20261221_120000.log", "OpenRGB_20261222_120000.log"], left)
check("prune deleted 3 older logs", len(res["deleted"]) == 3, res["deleted"])
check("prune leaves non-.log files alone", (d / "notes.txt").exists())
res2 = prune_openrgb_logs(d, keep=3)
check("prune idempotent when <= 3", res2["deleted"] == [] and len(list(d.glob("*.log"))) == 3)
check("prune missing dir is safe", prune_openrgb_logs(d / "nope")["found"] == 0)

# ---- loglevel in every launch path
for rel in ["restart_and_sync.ps1", "launch_lighter.bat", "app/openrgb_bridge.py"]:
    txt = (ROOT / rel).read_text(encoding="utf-8")
    launches = [ln for ln in txt.splitlines() if ("OpenRGB.exe" in ln or "$OpenRgb " in ln) and ("--server" in ln)]
    if rel == "app/openrgb_bridge.py":
        launches = [ln for ln in txt.splitlines() if '"--server"' in ln]
    ok = bool(launches) and all(re.search(r'--loglevel"?,?\s*"?1', ln) for ln in launches)
    check(f"--loglevel 1 on OpenRGB launch in {rel}", ok, launches)
ps = (ROOT / "restart_and_sync.ps1").read_text()
check("restart_and_sync.ps1 prunes to latest 3", "Remove-OldOpenRgbLogs" in ps and "Select-Object -Skip $Keep" in ps and "[int]$Keep = 3" in ps)
check("launch_lighter.vbs delegates to launch_lighter.bat", "launch_lighter.bat" in (ROOT / "launch_lighter.vbs").read_text())

# ---- server round trip
PORT = int(os.environ.get("LIGHTER_SMOKE_PORT", "8799"))
env = dict(os.environ)
proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
                        cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
base = f"http://127.0.0.1:{PORT}"


def req(path, method="GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(base + path, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=10) as resp:
        return json.loads(resp.read().decode())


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
    st = req("/api/state")
    check("/api/state version >= 2.3.0", tuple(map(int, str(st.get("version")).split("."))) >= (2, 3, 0), st.get("version"))
    check("/api/health version >= 2.3.0", tuple(map(int, str(req("/api/health").get("version")).split("."))) >= (2, 3, 0))
    html = raw("/")
    check("GET / serves Save Current Look UI", "Save Current Look" in html and "Your Saved Looks" in html
          and "Name this look (e.g. Late Night Chill)" in html and html.count('id="presetName"') == 1)

    before = req("/api/presets")
    check("GET /api/presets backward compatible shape", isinstance(before.get("presets"), list))

    look = {"mode": "theme", "theme_id": "christmas_eve", "use_custom_colors": True, "color1": "#123456",
            "color2": "#ABCDEF", "style": "breathing", "brightness": 42, "speed": 0.8}
    req("/api/mode", "POST", look)
    saved = req("/api/presets", "POST", {"name": "Late Night Chill"})
    names = [p["name"] for p in saved["presets"]]
    check("save look", "Late Night Chill" in names, names)
    p = next(p for p in saved["presets"] if p["name"] == "Late Night Chill")
    check("saved look has swatches + subtitle", len(p.get("swatches", [])) == 2 and bool(p.get("subtitle")),
          (p.get("swatches"), p.get("subtitle")))
    check("saved look marked active right after save", p.get("active") is True)

    req("/api/quick-presets/focus/apply", "POST", {})
    mid = next(p for p in req("/api/presets")["presets"] if p["name"] == "Late Night Chill")
    check("look not active after switching away", mid.get("active") is False)

    ap = req("/api/presets/Late%20Night%20Chill/apply", "POST", {})
    s = req("/api/state")
    ok = (s["mode"] == "theme" and s["style"] == "breathing" and s["brightness"] == 42
          and abs(float(s["speed"]) - 0.8) < 0.01 and s["use_custom_colors"]
          and [c.upper() for c in s["custom_colors"][:2]] == ["#123456", "#ABCDEF"])
    check("apply restores mode/style/colors/brightness/speed", ok,
          {k: s.get(k) for k in ("mode", "style", "brightness", "speed", "custom_colors", "use_custom_colors")})

    # theme-based look (no custom colors)
    req("/api/mode", "POST", {"mode": "theme", "theme_id": "spurs_fiesta", "use_custom_colors": False, "style": "wave", "brightness": 90})
    req("/api/presets", "POST", {"name": "Spurs Wave"})
    req("/api/quick-presets/movie/apply", "POST", {})
    req("/api/presets/Spurs%20Wave/apply", "POST", {})
    s = req("/api/state")
    check("apply restores theme look", s["mode"] == "theme" and s["theme_id"] == "spurs_fiesta" and not s["use_custom_colors"]
          and s["style"] == "wave" and s["brightness"] == 90, {k: s.get(k) for k in ("mode", "theme_id", "style", "brightness")})
    sp = next(p for p in req("/api/presets")["presets"] if p["name"] == "Spurs Wave")
    check("theme look swatches from theme palette", [c.upper() for c in sp["swatches"]] == ["#00B2A9", "#EF426F"], sp["swatches"])

    dl = req("/api/presets/Late%20Night%20Chill", "DELETE")
    dl = req("/api/presets/Spurs%20Wave", "DELETE")
    names = [p["name"] for p in dl["presets"]]
    check("delete looks", "Late Night Chill" not in names and "Spurs Wave" not in names
          and names == [p["name"] for p in before["presets"]], names)
finally:
    proc.terminate()
    try:
        proc.wait(5)
    except Exception:
        proc.kill()

print(f"{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
