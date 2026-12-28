"""Lighter v2.6 smoke test: per-device brightness/mute, Lighting Health summary, OpenRGB reconnect,
v2.5/v2.4/v2.3 regression."""
import json
import os
import subprocess
import sys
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


FILES = [STATE / "presets.json", STATE / "favorite.json", STATE / "schedule.json",
         STATE / "device_controls.json", CONFIG]
before = {p: snapshot(p) for p in FILES}

# ------------------------------------------------------------------ unit: render scaling in the bridge
from app.device_controls import DeviceControlStore  # noqa: E402
from app import openrgb_bridge as ob  # noqa: E402


class FakeColor:
    def __init__(self, r, g, b):
        self.rgb = (r, g, b)


class FakeDev:
    def __init__(self, name, n=4):
        self.name = name
        self.leds = [None] * n
        self.sent = []

    def set_colors(self, cols, fast=False):
        self.sent.append([tuple(c.rgb) for c in cols])

    def set_color(self, c, fast=False):
        self.sent.append([tuple(c.rgb)])


def unit_render_test():
    import tempfile
    tmp = Path(tempfile.mkdtemp())
    store = DeviceControlStore(tmp)
    br = ob.OpenRGBBridge()
    br.device_controls = store
    devs = [FakeDev("Dev A"), FakeDev("Dev B"), FakeDev("Dev C", n=1)]
    br._client = type("C", (), {"devices": devs})()
    br._connected = True
    br._try_enable_direct_mode = lambda idx, dev: None
    saved = ob.RGBColor, ob.is_port_open
    ob.RGBColor = FakeColor
    ob.is_port_open = lambda *a, **k: True
    palette = [(200, 100, 50)] * 4

    def frame():
        for d in devs:
            d.sent.clear()
        br._last_frame_sig = None
        br._last_send_t = 0.0
        br.apply_palette(palette, brightness_pct=100)
        return [d.sent[-1] if d.sent else None for d in devs]

    try:
        base = frame()
        check("unit: default all devices full brightness", all(f and all(c == (200, 100, 50) for c in f) for f in base), base)
        store.set("Dev B", brightness=50)
        f = frame()
        check("unit: 50% scales only that device to half RGB", f[1] and all(c == (100, 50, 25) for c in f[1]), f[1])
        check("unit: other devices untouched at 100%", f[0] == base[0] and f[2] == base[2], (f[0], f[2]))
        store.set("Dev A", muted=True)
        f = frame()
        check("unit: muted device gets (0,0,0)", f[0] and all(c == (0, 0, 0) for c in f[0]), f[0])
        check("unit: single-LED device untouched", f[2] == base[2], f[2])
        store.set("Dev C", brightness=25)
        f = frame()
        check("unit: single-LED device 25% scaled", f[2] and f[2][0] == (50, 25, 12) or f[2][0] == (50, 25, 13), f[2])
        store.reset()
        f = frame()
        check("unit: reset restores all devices", f == base, f)
        # signature includes controls: changing a control forces a resend even for identical frames
        br._last_frame_sig = None
        br.apply_palette(palette, brightness_pct=100)
        for d in devs:
            d.sent.clear()
        br.apply_palette(palette, brightness_pct=100)
        store.set("Dev A", brightness=10)
        br._last_send_t = 0.0
        br.apply_palette(palette, brightness_pct=100)
        check("unit: control change re-sends static frame", bool(devs[0].sent) and devs[0].sent[-1][0] == (20, 10, 5), devs[0].sent)
    finally:
        ob.RGBColor, ob.is_port_open = saved


unit_render_test()

# ------------------------------------------------------------------ HTTP
PORT = int(os.environ.get("LIGHTER_SMOKE_PORT", "8798"))
proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
                        cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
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


def ver(v):
    try:
        return tuple(int(x) for x in str(v).split("."))
    except Exception:
        return (0,)


DC = STATE / "device_controls.json"
try:
    for _ in range(60):
        try:
            req("/api/health")
            break
        except Exception:
            time.sleep(0.5)

    code, st = req("/api/state")
    check("/api/state version >= 2.6.0", ver(st.get("version")) >= (2, 6, 0), st.get("version"))
    check("/api/health version >= 2.6.0", ver(req("/api/health")[1].get("version")) >= (2, 6, 0))

    # ---------------- per-device controls
    req("/api/devices/controls/reset", "POST", {})
    code, c = req("/api/devices/controls")
    check("GET /api/devices/controls clean default", code == 200 and c.get("has_overrides") is False
          and all(v == {"brightness": 100, "muted": False} for v in c.get("controls", {}).values()), c)

    code, c = req("/api/devices/controls", "POST", {"device_name": "Smoke Device A", "brightness": 50})
    check("POST brightness 50 saved", code == 200 and c["controls"].get("Smoke Device A") == {"brightness": 50, "muted": False}
          and c.get("has_overrides") is True, c.get("controls"))
    code, c = req("/api/devices/controls", "POST", {"device_name": "Smoke Device B", "muted": True})
    check("POST mute saved (brightness stays 100)", c["controls"].get("Smoke Device B") == {"brightness": 100, "muted": True}, c.get("controls"))
    code, c = req("/api/devices/controls", "POST", {"device_name": "Smoke Device C", "brightness": 250})
    check("brightness clamped to 100 (no override stored)", code == 200 and c.get("updated") == {"brightness": 100, "muted": False}
          and "Smoke Device C" not in c["controls"], (code, c.get("updated"), c.get("controls")))
    code, c = req("/api/devices/controls", "POST", {"device_name": "Smoke Device C", "brightness": -20})
    check("brightness clamped to 0", c["controls"].get("Smoke Device C") == {"brightness": 0, "muted": False}, c.get("controls"))
    code, c = req("/api/devices/controls", "POST", {"device_name": "   ", "brightness": 10})
    check("empty device_name rejected", code == 400, code)
    disk = json.loads(DC.read_text(encoding="utf-8")) if DC.exists() else {}
    check("persisted in state/device_controls.json keyed by device_name",
          disk.get("controls", {}).get("Smoke Device A") == {"brightness": 50, "muted": False}
          and disk.get("controls", {}).get("Smoke Device B", {}).get("muted") is True, disk)
    # survives reload
    reloaded = DeviceControlStore(STATE)
    check("persistence survives reload", reloaded.get("Smoke Device A")["brightness"] == 50 and reloaded.get("Smoke Device B")["muted"])

    for path in ("/api/devices", "/api/state"):
        body = req(path)[1]
        devs = body.get("devices") or []
        check("%s devices carry brightness+muted" % path, all("brightness" in d and "muted" in d for d in devs), len(devs))
    code, rs = req("/api/devices/resync", "POST", {})
    check("/api/devices/resync devices carry brightness+muted",
          code == 200 and all("brightness" in d and "muted" in d for d in rs.get("devices") or []), code)

    code, c = req("/api/devices/controls/reset", "POST", {})
    check("POST /api/devices/controls/reset clears overrides", code == 200 and c.get("has_overrides") is False
          and all(v == {"brightness": 100, "muted": False} for v in c.get("controls", {}).values()), c)
    disk = json.loads(DC.read_text(encoding="utf-8")) if DC.exists() else {"controls": {}}
    check("device_controls.json clean after reset", not disk.get("controls"), disk)

    # ---------------- health summary + reconnect
    code, h = req("/api/health/summary")
    ids = [x.get("id") for x in h.get("checks", [])]
    check("GET /api/health/summary shape", code == 200 and h.get("status") in ("healthy", "attention")
          and ver(h.get("version")) >= (2, 6, 0) and all(all(k in x for k in ("id", "label", "ok", "detail")) for x in h.get("checks", [])), h)
    check("health summary covers all 5 checks", all(k in ids for k in ("openrgb", "tailscale", "autostart", "hotkeys", "usb_watcher")), ids)
    code, rc = req("/api/openrgb/reconnect", "POST", {})
    check("POST /api/openrgb/reconnect shape", code == 200 and all(k in rc for k in ("ok", "connected", "device_count", "direct_count")), rc)

    html = raw("/")
    js = raw("/static/app.js")
    check("UI has Lighting Health button + popover", "healthBtn" in html and "healthPopover" in html and "Reconnect OpenRGB" in html)
    check("UI has per-device controls + Reset All 100%", "resetDeviceControlsBtn" in html and "dev-bright" in js and "dev-mute-btn" in js)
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
r = subprocess.run([sys.executable, str(ROOT / "tests" / "smoke_v25.py")], cwd=str(ROOT), env=env,
                   capture_output=True, text=True)
for line in r.stdout.splitlines():
    print("  [v2.5] " + line)
check("existing v2.5 + v2.4 + v2.3 smoke tests pass", r.returncode == 0, r.stderr[-800:])
for p, data in before.items():
    restore(p, data)

print("%d/%d passed" % (sum(results), len(results)))
sys.exit(0 if all(results) else 1)
