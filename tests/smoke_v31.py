"""Lighter v3.1 smoke test: Duplicate Scenes and read-only Missing Device Helper."""
import copy
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parent.parent
# Run against an isolated copy so the test never changes a user's runtime state.
TMP = Path(tempfile.mkdtemp(prefix="lighter-v31-"))
shutil.copytree(SOURCE / "app", TMP / "app", ignore=shutil.ignore_patterns("__pycache__"))
sys.path.insert(0, str(TMP))
results = []


def check(name, cond, detail=""):
    results.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + name + ((" - " + str(detail)) if detail and not cond else ""))


try:
    from fastapi.testclient import TestClient
    from app import main as m
    from app.known_devices import KnownDeviceTracker, LG_ID
    from app.recovery import RecoveryLog

    client = TestClient(m.app)
    state = TMP / "state"
    state.mkdir(exist_ok=True)

    version = client.get("/api/state").json().get("version")
    check("version >= 3.1.0", tuple(map(int, version.split("."))) >= (3, 1, 0), version)

    def editor_data(sc):
        return {k: sc[k] for k in ("color1", "color2", "effect", "brightness", "speed")}

    client.post("/api/mode", json=dict(m.favorite_mod.DEFAULT_FAVORITE_SETTINGS))
    original = m.engine.snapshot_look()
    builtins = client.get("/api/scenes").json()["scenes"]
    copies = {}
    for sc in builtins:
        r = client.post("/api/scenes/%s/duplicate" % sc["id"])
        check("duplicate built-in " + sc["id"], r.status_code == 200, r.text)
        if r.status_code == 200:
            c = r.json()["scene"]
            copies[sc["id"]] = c
            check("built-in copy name " + sc["id"], c["name"] == sc["name"] + " (copy)", c)
            check("built-in copy is bright " + sc["id"],
                  c["brightness"] >= 60 and c["effect"] in ("steady", "wave")
                  and all(m.custom_mod.hsv_of(c[k])[2] >= .8 for k in ("color1", "color2")), c)
    check("duplication API alone preserves lights", m.engine.snapshot_look() == original)
    if "work" in copies:
        check("Work maps to steady", copies["work"]["effect"] == "steady")
    if "favorite" in copies:
        check("Favorite keeps crimson and emerald",
              [copies["favorite"]["color1"], copies["favorite"]["color2"]] == ["#FF1414", "#00E640"])

    ev = copies["evening"]
    r2 = client.post("/api/scenes/evening/duplicate").json()["scene"]
    r3 = client.post("/api/scenes/scene:evening/duplicate").json()["scene"]
    check("unique copy names", [r2["name"], r3["name"]] == ["Evening (copy) 2", "Evening (copy) 3"],
          [r2["name"], r3["name"]])

    mine = client.post("/api/scenes/custom", json={
        "name": "My Single", "color1": "#B44CFF", "color2": "#B44CFF",
        "effect": "steady", "brightness": 85, "speed": .7}).json()["scene"]
    ca = client.post("/api/scenes/%s/duplicate" % mine["id"])
    cb = client.post("/api/scenes/%s/duplicate" % mine["custom_id"])
    check("duplicate custom scene by prefixed and bare id", ca.status_code == 200 and cb.status_code == 200,
          (ca.text, cb.text))
    custom_copy = ca.json()["scene"]
    check("custom copy preserves settings and has new id",
          editor_data(custom_copy) == editor_data(mine) and custom_copy["id"] != mine["id"]
          and custom_copy["name"] == "My Single (copy)", custom_copy)
    check("custom scene prefix scene:custom:", client.post(
        "/api/scenes/scene:%s/duplicate" % mine["id"]).status_code == 200)
    long = client.post("/api/scenes/custom", json={"name": "L" * 40, "color1": "#FFB300"}).json()["scene"]
    la = client.post("/api/scenes/%s/duplicate" % long["id"]).json()["scene"]
    lb = client.post("/api/scenes/%s/duplicate" % long["id"]).json()["scene"]
    check("long names keep unique copy suffix", len(lb["name"]) <= 40 and la["name"].endswith(" (copy)")
          and lb["name"].endswith(" (copy) 2"), (la["name"], lb["name"]))

    client.post("/api/presets", json={"name": "Saved/Look"})
    saved_before = copy.deepcopy(m.presets.list())
    sp = client.post("/api/scenes/preset:Saved%2FLook/duplicate")
    check("duplicate saved look", sp.status_code == 200 and sp.json()["scene"]["name"] == "Saved/Look (copy)", sp.text)
    check("saved look remains unchanged", saved_before == m.presets.list())
    off = client.post("/api/scenes/quick:off/duplicate").json().get("scene", {})
    check("dim or off preset becomes a bright copy",
          off.get("brightness", 0) >= 60 and off.get("color1") in ("#FF1414", "#FF1744"), off)
    client.post("/api/favorite", json={"preset": "scene:" + mine["id"]})
    fav = client.post("/api/scenes/favorite/duplicate").json()["scene"]
    check("Favorite copy follows starred custom scene", fav["color1"] == mine["color1"] and fav["effect"] == "steady", fav)
    client.post("/api/favorite", json={"preset": "default"})
    check("unknown scene returns 404", client.post("/api/scenes/does-not-exist/duplicate").status_code == 404)

    opts = json.dumps(client.get("/api/schedule").json())
    check("copied scene available to scheduler", ev["id"] in opts, opts[:300])

    before = m.engine.snapshot_look()
    b = client.post("/api/editor/begin", json=editor_data(ev))
    check("open copy in editor", b.status_code == 200 and b.json()["active"]
          and b.json()["draft"]["color1"] == ev["color1"], b.text)
    client.post("/api/editor/preview", json={"brightness": 75})
    un = client.post("/api/editor/undo").json()
    check("undo copied scene edit", un["draft"]["brightness"] == ev["brightness"], un)
    client.post("/api/editor/cancel")
    check("cancel copied scene restores lights", m.engine.snapshot_look() == before)
    client.post("/api/editor/begin", json=editor_data(ev))
    upd = client.put("/api/scenes/custom/" + ev["custom_id"], json={"name": "Edited Evening", "brightness": 90})
    client.post("/api/editor/preview", json={"brightness": 90})
    com = client.post("/api/editor/commit").json()
    check("commit edited copy", upd.status_code == 200 and com.get("committed")
          and int(m.engine.get_state()["brightness"]) == 90
          and m.custom_scenes.get(ev["custom_id"])["name"] == "Edited Evening", (upd.text, com))
    check("original built-in unchanged", m.scenes_mod.SCENE_BY_ID["evening"]["settings"]["color1"] == "#FFB300")

    # ---------------------------------------------------------- device inventory
    clock = {"m": 100.0, "w": time.time()}

    def advance(n):
        clock["m"] += n
        clock["w"] += n

    keyboard = {"name": "Razer Huntsman V2", "vendor": "Razer", "type": "Keyboard",
                "location": r"HID: \?HID#VID_1532&PID_026C&MI_03#ABC", "direct_ready": True}
    lg = {"name": "LG 27GN950-B Monitor", "vendor": "LG", "type": "Monitor",
          "vid_pid": "043E:9A8A", "direct_ready": True}
    inv = {"connected": True, "devices": [keyboard]}
    scans = []

    tracking = TMP / "tracking"
    tracking.mkdir()
    historical = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(clock["w"] - 3600))
    (tracking / "lighter.log").write_text(
        historical + ",000 [INFO] lighter.usb_watcher: rescan done (Razer Huntsman V2, LG 27GN950-B Monitor)" + chr(10)
    )
    rlog = RecoveryLog(tracking / "state" / "recovery.jsonl")

    def rescan():
        scans.append(True)
        return copy.deepcopy(inv)

    def make():
        return KnownDeviceTracker(tracking / "state", rlog, lambda: copy.deepcopy(inv),
                                  rescan=rescan, project_root=tracking, debounce_seconds=6,
                                  usb_snapshot=lambda: ["USB" + chr(92) + "VID_1532&PID_026C"],
                                  clock=lambda: clock["m"], wall_clock=lambda: clock["w"])

    tr = make()
    m.known_devices = tr
    m.recovery_watcher.log = rlog

    d = client.get("/api/devices/missing").json()
    check("seed persists current devices and historical LG",
          tr.path.exists() and {x["name"] for x in d["known"]} == {keyboard["name"], lg["name"]}, d)
    kb = next(x for x in d["known"] if x["name"] == keyboard["name"])
    check("persist vendor, VID:PID and last seen",
          kb["vendor"] == "Razer" and kb["vid_pid"] == "1532:026C" and bool(kb["last_seen"]), kb)
    check("missing device starts debounced", d["missing_count"] == 0 and not rlog.read_all(), d)
    advance(3)
    inv["devices"] = [keyboard, lg]
    client.get("/api/devices/missing")
    inv["devices"] = [keyboard]
    client.get("/api/devices/missing")
    advance(5)
    d = client.get("/api/devices/missing").json()
    check("brief blip does not log or show missing", d["missing_count"] == 0 and not rlog.read_all(), d)
    advance(2)
    d = client.get("/api/devices/missing").json()
    check("missing card data for known absent device",
          d["missing_count"] == 1 and d["missing"][0]["id"] == LG_ID
          and d["missing"][0]["last_seen_text"].startswith("Last seen ")
          and " CT)" in d["missing"][0]["last_seen_text"]
          and "USB upstream cable" in " ".join(d["missing"][0]["steps"]), d)
    rows = rlog.read_all()
    check("device_missing logged", len(rows) == 1 and rows[0]["event"] == "device_missing"
          and rows[0]["device"] == lg["name"] and rows[0]["vid_pid"] == "043E:9A8A"
          and all(rows[0].get(k) for k in ("timestamp", "last_seen")), rows)
    for _ in range(5):
        advance(10)
        client.get("/api/devices/missing")
    check("no repeated missing logs", len(rlog.read_all()) == 1)

    tr = make()
    m.known_devices = tr
    d = client.get("/api/devices/missing").json()
    check("missing state persists across restart without repeat", d["missing_count"] == 1 and len(rlog.read_all()) == 1)

    h = client.get("/api/health/summary").json()
    check("health summary includes missing device",
          h.get("missing_device_count") == 1 and h["missing_devices"][0]["vid_pid"] == "043E:9A8A"
          and any(c["id"] == "missing_devices" and not c["ok"] for c in h["checks"]), h)

    lights = m.engine.snapshot_look()
    c = client.post("/api/devices/check-again")
    cd = c.json()
    check("check again reads OpenRGB and USB", c.status_code == 200 and len(scans) == 1
          and cd.get("read_only") and cd.get("usb_checked")
          and cd["missing"][0]["usb_present"] is False and cd["usb_present_ids"] == ["1532:026C"], cd)
    check("check again preserves lighting", m.engine.snapshot_look() == lights)

    inv["devices"] = [keyboard, lg]
    cd = client.post("/api/devices/check-again").json()
    check("returning device is debounced", cd["missing_count"] == 1 and len(rlog.read_all()) == 1, cd)
    advance(6)
    d = client.get("/api/devices/missing").json()
    rows = rlog.read_all()
    check("device_back logged and card removed", d["missing_count"] == 0
          and len(rows) == 2 and rows[-1]["event"] == "device_back", (d, rows))

    for i in range(30):
        for devices in ([keyboard], [keyboard, lg]):
            inv["devices"] = devices
            tr.tick()
            advance(7)
            tr.tick()
    lines = rlog.path.read_text().splitlines()
    check("recovery log remains capped at 50", len(lines) == 50, len(lines))
    rlog.append({"reason": "device_drop", "ok": True})
    check("later recovery writes preserve transition fields",
          len(rlog.read_all()) == 50 and rlog.read_all()[-2].get("event") == "device_back")

    inv["devices"] = [keyboard]
    tr.tick()
    advance(7)
    tr.tick()
    f = client.post("/api/devices/forget", json={"id": LG_ID})
    check("forget removes missing device", f.status_code == 200 and f.json()["missing_count"] == 0, f.text)
    tr = make()
    m.known_devices = tr
    d = client.get("/api/devices/missing").json()
    advance(20)
    d = client.get("/api/devices/missing").json()
    check("forgotten device stays forgotten after restart",
          d["missing_count"] == 0 and all(x["id"] != LG_ID for x in d["known"]), d)
    check("forget unknown returns 404", client.post("/api/devices/forget", json={"id": "nope"}).status_code == 404)
    check("forget requires a device", client.post("/api/devices/forget", json={}).status_code == 400)
    h = client.get("/api/health/summary").json()
    check("health summary clears forgotten device", h.get("missing_device_count") == 0)

    empty = TMP / "empty"
    er = KnownDeviceTracker(empty / "state", RecoveryLog(empty / "state" / "recovery.jsonl"),
                            lambda: {"connected": True, "devices": [keyboard]}, project_root=empty)
    check("LG not seeded without history", [x["name"] for x in er.tick()["known"]] == [keyboard["name"]])

    # Bridge rescan must only read from OpenRGB.
    from types import SimpleNamespace
    from app import openrgb_bridge as ob

    class FakeClient:
        def __init__(self, **kwargs):
            self.devices = [SimpleNamespace(
                name="LG 27GN950-B Monitor", type=SimpleNamespace(name="MONITOR"), leds=[], zones=[],
                modes=[SimpleNamespace(name="Direct", id=0)], active_mode=0,
                metadata=SimpleNamespace(vendor="LG", location="HID: VID_043E&PID_9A8A"))]
        def update(self):
            pass
        def disconnect(self):
            pass

    with patch.object(ob, "OPENRGB_LIB_AVAILABLE", True), patch.object(ob, "OpenRGBClient", FakeClient),          patch.object(ob, "is_port_open", return_value=True):
        br = ob.OpenRGBBridge()
        with patch.object(br, "launch_openrgb_server", side_effect=AssertionError("launched")),              patch.object(br, "_try_enable_direct_mode", side_effect=AssertionError("changed mode")):
            out = br.readonly_rescan()
    check("bridge check is read-only and extracts metadata",
          out["connected"] and out["devices"][0]["vendor"] == "LG" and not out.get("error"), out)

    html = client.get("/").text
    js = client.get("/static/app.js").text
    check("UI has duplicate buttons for scenes and saved looks",
          all(k in js for k in ("v31DecorateBuiltinScenes", "v31DecorateQuickPresets", '"preset:"',
                                "/duplicate", "openSceneEditor(res.scene)")))
    check("UI has missing device card and health section",
          all(k in html for k in ('id="missingDevices"', 'id="healthMissingSection"'))
          and all(k in js for k in ("Check Again", "Forget this device", "/api/devices/check-again",
                                    "/api/devices/forget", "America/Chicago")))
    ignore = (SOURCE / ".gitignore").read_text()
    check("runtime files remain git-ignored", "state/" in ignore and "lighter.log*" in ignore)
except Exception:
    import traceback
    traceback.print_exc()
    results.append(False)
finally:
    shutil.rmtree(TMP, ignore_errors=True)

passed = sum(results)
print("SUMMARY: %d/%d passed" % (passed, len(results)))
sys.exit(0 if results and passed == len(results) else 1)
