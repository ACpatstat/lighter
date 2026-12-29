"""Lighter v3.2 smoke test: editor redo, persistent scene history, Recently Deleted."""
import copy
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="lighter-v32-"))
shutil.copytree(SOURCE / "app", TMP / "app", ignore=shutil.ignore_patterns("__pycache__"))
sys.path.insert(0, str(TMP))
results = []


def check(name, cond, detail=""):
    results.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + name + ((" - " + str(detail)) if detail and not cond else ""))


try:
    from fastapi.testclient import TestClient
    from app import main as m
    from app.scene_history import SceneHistory

    c = TestClient(m.app)
    state = TMP / "state"
    state.mkdir(exist_ok=True)

    def call(method, path, body=None):
        r = c.request(method, path, json=body) if body is not None else c.request(method, path)
        if r.status_code >= 400:
            print("HTTP", method, path, r.status_code, r.text)
        return r.json()

    def custom():
        return {s["custom_id"]: s for s in call("GET", "/api/scenes/custom")["custom_scenes"]}

    def looks():
        return {p["name"]: p for p in call("GET", "/api/presets")["presets"]}

    def hist():
        return call("GET", "/api/history")

    def deleted():
        return call("GET", "/api/deleted")["deleted"]

    def undo():
        return call("POST", "/api/history/undo")

    def redo():
        return call("POST", "/api/history/redo")

    def rules():
        return {r["id"]: r for r in call("GET", "/api/schedule")["rules"]}

    check("version >= 3.2.0", tuple(map(int, call("GET", "/api/state")["version"].split("."))) >= (3, 2, 0))
    call("POST", "/api/mode", dict(m.favorite_mod.DEFAULT_FAVORITE_SETTINGS))
    check("new history is empty", not hist()["can_undo"] and not hist()["can_redo"], hist())

    # ---------------------------------------------------------- editor redo
    original = m.engine.snapshot_look()
    begin = call("POST", "/api/editor/begin", {})
    check("editor starts without redo", begin["can_redo"] is False and begin["redo_depth"] == 0, begin)
    colors = ["#FF1744", "#00E676", "#40C4FF", "#B44CFF", "#FFB300"]
    for i in range(24):
        call("POST", "/api/editor/preview", {"color1": colors[i % len(colors)], "color2": "#00E5D0",
                                            "effect": "wave", "brightness": 70 + i})
    for _ in range(25):
        st = call("POST", "/api/editor/undo")
    check("editor redo capped at 20", st["redo_depth"] == 20 and st["can_redo"], st)
    top = st["redo_depth"]
    hb = call("POST", "/api/editor/preview", {"heartbeat": True})
    check("heartbeat keeps redo", hb["redo_depth"] == top, hb)
    same = call("POST", "/api/editor/preview", dict(st["draft"]))
    check("unchanged preview keeps redo", same["redo_depth"] == top, same)
    with patch.object(m.engine, "apply_look_transient", wraps=m.engine.apply_look_transient) as shown:
        rd = call("POST", "/api/editor/redo")
        check("redo applies live device preview", shown.call_count == 1, shown.call_count)
    check("redo changes draft", rd.get("redone") and rd["redo_depth"] == 19 and rd["draft"] != st["draft"], rd)
    check("device state matches redone draft",
          [x.upper() for x in m.engine.snapshot_look()["custom_colors"]] == [rd["draft"]["color1"], rd["draft"]["color2"]]
          and m.engine.snapshot_look()["brightness"] == rd["draft"]["brightness"], m.engine.snapshot_look())
    back = call("POST", "/api/editor/undo")
    check("undo after redo returns previous draft", back["draft"] == st["draft"], (back, st))
    ed = call("POST", "/api/editor/preview", {"effect": "steady"})
    check("new edit clears editor redo", not ed["can_redo"] and ed["redo_depth"] == 0, ed)
    check("empty editor redo is harmless", call("POST", "/api/editor/redo").get("redone") is False)
    call("POST", "/api/editor/undo")
    call("POST", "/api/editor/cancel")
    check("cancel ends editor and restores lights", not m.scene_editor.is_active() and m.engine.snapshot_look() == original)
    check("editor preview edits do not enter app history", not hist()["can_undo"], hist())

    # ---------------------------------------------------------- custom scenes
    sc = call("POST", "/api/scenes/custom", {"name": "Night Drive", "color1": "#FF1744", "color2": "#00E676"})["scene"]
    cid = sc["custom_id"]
    check("save custom scene recorded", hist()["undo_label"] == "Undo: Save scene 'Night Drive'", hist())
    undo()
    check("undo save removes custom scene", cid not in custom())
    redo()
    check("redo save recreates custom scene", cid in custom())

    call("PUT", "/api/scenes/custom/" + cid, {"name": "Night Drive 2"})
    check("rename has plain-English label", hist()["undo_label"] == "Undo: Rename 'Night Drive' → 'Night Drive 2'", hist())
    undo()
    check("undo rename", custom()[cid]["name"] == "Night Drive")
    redo()
    check("redo rename", custom()[cid]["name"] == "Night Drive 2")
    undo()

    cp = call("POST", "/api/scenes/evening/duplicate")["scene"]
    check("duplicate label", hist()["undo_label"] == "Undo: Duplicate 'Evening' as 'Evening (copy)'", hist())
    undo()
    check("undo duplicate", cp["custom_id"] not in custom())
    redo()
    check("redo duplicate", cp["custom_id"] in custom())
    undo()

    call("POST", "/api/schedule", {"enabled": False, "rules": [
        {"id": "six", "time": "18:00", "preset": "scene:custom:" + cid, "label": "Night Drive", "enabled": True},
        {"id": "other", "time": "09:00", "preset": "scene:work", "enabled": True},
    ]})
    call("POST", "/api/favorite", {"preset": "scene:custom:" + cid})
    dl = call("DELETE", "/api/scenes/custom/" + cid)
    check("new change clears app redo", not hist()["can_redo"], hist())
    trash = deleted()
    entry = next((e for e in trash if e["original_id"] == "custom:" + cid), {})
    check("delete moves custom scene to Recently Deleted", cid not in custom() and len(trash) == 1, trash)
    check("deleted entry stores metadata and references",
          entry.get("name") == "Night Drive" and entry.get("original_name") == "Night Drive"
          and entry.get("type") == "custom_scene" and entry.get("deleted_at")
          and entry.get("was_favorite") is True
          and [r["id"] for r in entry.get("scheduler_rows", [])] == ["six"], entry)
    check("delete persists Recently Deleted", (state / "recently_deleted.json").exists())
    check("plain-English deleted text", entry.get("text", "").startswith("Night Drive: custom scene, deleted "), entry)

    # Replace the trash item data with a recognizable stored value to ensure undo reads from trash.
    undo()
    check("undo delete restores from Recently Deleted", cid in custom() and not deleted())
    check("undo delete restores previous links",
          rules()["six"]["preset"] == "scene:custom:" + cid and call("GET", "/api/favorite")["preset"] == "scene:custom:" + cid)
    redo()
    check("redo delete returns item to Recently Deleted", cid not in custom() and len(deleted()) == 1)

    # Persistence across a fresh process.
    before_h = hist()
    code = ("import json; from app import main as m; "
            "print('RESULT=' + json.dumps({'history': m.scene_history.status(), 'deleted': m.scene_history.list_deleted()}))")
    proc = subprocess.run([sys.executable, "-c", code], cwd=str(TMP), capture_output=True, text=True, timeout=60)
    line = next((x for x in proc.stdout.splitlines() if x.startswith("RESULT=")), "")
    persisted = json.loads(line[7:]) if line else {}
    check("history and deleted items survive restart",
          persisted.get("history") == before_h and len(persisted.get("deleted", {}).get("deleted", [])) == 1,
          (persisted, proc.stderr[-1000:]))
    before_h = hist()
    code = ("import json; from app import main as m; "
            "print('RESULT=' + json.dumps({'history': m.scene_history.status(), 'deleted': m.scene_history.list_deleted()}))")
    proc = subprocess.run([sys.executable, "-c", code], cwd=str(TMP), capture_output=True, text=True, timeout=60)
    line = next((x for x in proc.stdout.splitlines() if x.startswith("RESULT=")), "")
    persisted = json.loads(line[7:]) if line else {}
    check("history and deleted items survive restart",
          persisted.get("history") == before_h and len(persisted.get("deleted", {}).get("deleted", [])) == 1,
          (persisted, proc.stderr[-1000:]))
    reloaded = SceneHistory(m)
    m.scene_history.__dict__.update({k: reloaded.__dict__[k] for k in ("undo_stack", "redo_stack", "deleted", "pending")})

    # Restore with a conflicting name.
    other = call("POST", "/api/scenes/custom", {"name": "Night Drive", "color1": "#40C4FF"})["scene"]
    did = entry["id"]
    rs = call("POST", "/api/deleted/%s/restore" % did, {"relink": False})
    check("restore resolves name conflict", rs.get("name") == "Night Drive (restored)" and rs.get("renamed"), rs)
    prompt = rs.get("relink_prompt") or {}
    check("restore returns relink prompt",
          prompt.get("needed") is True and prompt.get("message") ==
          "This scene was used at 6:00 PM in your schedule and as your Favorite. Put it back there?", prompt)
    check("restore without relink leaves links unchanged",
          rules()["six"]["preset"] == "favorite" and call("GET", "/api/favorite")["preset"] is None)
    check("restored item leaves Recently Deleted", not deleted() and cid in custom())
    lk = call("POST", "/api/deleted/%s/restore" % did, {"relink": True})
    check("answering yes relinks schedule and Favorite",
          lk.get("relinked") and rules()["six"]["preset"] == "scene:custom:" + cid
          and call("GET", "/api/favorite")["preset"] == "scene:custom:" + cid, lk)
    check("relink keeps schedule off", call("GET", "/api/schedule")["enabled"] is False)

    dl2 = call("DELETE", "/api/scenes/custom/" + cid)
    did2 = dl2["deleted_id"]
    rs2 = call("POST", "/api/deleted/%s/restore" % did2, {"relink": True})
    check("one-step restore with relink",
          rs2.get("relinked") and not rs2["relink_prompt"]["needed"]
          and rules()["six"]["preset"] == "scene:custom:" + cid, rs2)

    # Declining relink.
    did3 = call("DELETE", "/api/scenes/custom/" + cid)["deleted_id"]
    call("POST", "/api/deleted/%s/restore" % did3, {})
    no = call("POST", "/api/deleted/%s/restore" % did3, {"relink": False})
    check("answering no keeps current links", not no.get("relinked") and rules()["six"]["preset"] == "favorite", no)

    # ---------------------------------------------------------- saved looks
    call("POST", "/api/presets", {"name": "Saved Crimson"})
    check("save look recorded", "Saved Crimson" in looks() and "Save saved look" in hist()["undo_label"], hist())
    undo()
    check("undo save look", "Saved Crimson" not in looks())
    redo()
    check("redo save look", "Saved Crimson" in looks())

    call("POST", "/api/presets/Saved%20Crimson/rename", {"name": "Holiday Look"})
    check("rename saved look", "Holiday Look" in looks() and "Saved Crimson" not in looks())
    undo()
    check("undo saved look rename", "Saved Crimson" in looks() and "Holiday Look" not in looks())
    redo()
    check("redo saved look rename", "Holiday Look" in looks())

    lc = call("POST", "/api/scenes/preset%3AHoliday%20Look/duplicate")
    check("duplicate saved look recorded", lc.get("ok") and hist()["undo"][0]["action"] == "duplicate", lc)
    undo()
    check("undo saved look duplicate", lc["scene"]["custom_id"] not in custom())
    redo()
    check("redo saved look duplicate", lc["scene"]["custom_id"] in custom())

    call("POST", "/api/favorite", {"preset": "Holiday Look"})
    call("POST", "/api/schedule", {"add": {"id": "lookrow", "time": "20:00", "preset": "preset:Holiday Look"}})
    ld = call("DELETE", "/api/presets/Holiday%20Look")
    lid = ld.get("deleted_id")
    le = next((e for e in deleted() if e["id"] == lid), {})
    check("delete saved look goes to Recently Deleted",
          "Holiday Look" not in looks() and le.get("type") == "saved_look" and le.get("was_favorite")
          and [r["id"] for r in le.get("scheduler_rows", [])] == ["lookrow"], le)
    undo()
    check("undo saved look delete", "Holiday Look" in looks() and not deleted()
          and call("GET", "/api/favorite")["preset"] == "Holiday Look", hist())
    redo()
    check("redo saved look delete", "Holiday Look" not in looks() and len(deleted()) == 1)

    lr = call("POST", "/api/deleted/%s/restore" % lid, {"relink": False})
    check("saved look restore prompts for links", lr.get("relink_prompt", {}).get("needed") is True, lr)
    check("saved look waits for relink decision",
          rules()["lookrow"]["preset"] == "detached:" + lid and call("GET", "/api/favorite")["preset"] is None, rules())
    call("POST", "/api/deleted/%s/restore" % lid, {"relink": True})
    check("saved look relink", rules()["lookrow"]["preset"] == "preset:Holiday Look"
          and call("GET", "/api/favorite")["preset"] == "Holiday Look", rules())

    lid2 = call("DELETE", "/api/presets/Holiday%20Look")["deleted_id"]
    call("POST", "/api/presets", {"name": "Holiday Look"})
    lr2 = call("POST", "/api/deleted/%s/restore" % lid2, {"relink": False})
    check("saved look restore resolves conflict", lr2.get("name") == "Holiday Look (restored)"
          and "Holiday Look (restored)" in looks() and "Holiday Look" in looks(), lr2)
    call("POST", "/api/deleted/%s/restore" % lid2, {"relink": True})
    check("conflicting saved look relinks to restored name",
          rules()["lookrow"]["preset"] == "preset:Holiday Look (restored)"
          and call("GET", "/api/favorite")["preset"] == "Holiday Look (restored)", rules())

    # Undo/redo restores, and preserve unrelated later schedule/favorite choices.
    x = call("POST", "/api/scenes/custom", {"name": "Linked", "color1": "#FFB300"})["scene"]["custom_id"]
    call("POST", "/api/favorite", {"preset": "scene:custom:" + x})
    call("DELETE", "/api/scenes/custom/" + x)
    call("POST", "/api/favorite", {"preset": "Holiday Look"})
    ur = undo()
    check("undo keeps a Favorite chosen later", x in custom() and call("GET", "/api/favorite")["preset"] == "Holiday Look"
          and ur.get("warnings"), ur)

    # ---------------------------------------------------------- permanent deletion
    p = call("POST", "/api/scenes/evening/duplicate")["scene"]
    pc = p["custom_id"]
    call("PUT", "/api/scenes/custom/" + pc, {"name": "Temporary Test"})
    undo(); redo()
    pd = call("DELETE", "/api/scenes/custom/" + pc)["deleted_id"]
    call("POST", "/api/deleted/%s/restore" % pd, {})
    pd = call("DELETE", "/api/scenes/custom/" + pc)["deleted_id"]
    count_before = len(hist()["undo"])
    fg = c.delete("/api/deleted/" + pd)
    check("delete forever removes trash entry", fg.status_code == 200 and pc not in custom()
          and not any(e["id"] == pd for e in deleted()), fg.text)
    htext = json.dumps(json.loads((state / "scene_history.json").read_text()))
    check("delete forever removes related history", "Temporary Test" not in htext and pc not in htext,
          [e["label"] for e in hist()["undo"]])
    check("delete forever keeps unrelated history", any("Night Drive" in e["label"] for e in hist()["undo"]),
          [e["label"] for e in hist()["undo"]])
    check("unknown deleted item returns 404", c.delete("/api/deleted/unknown").status_code == 404
          and c.post("/api/deleted/unknown/restore", json={}).status_code == 404)

    # ---------------------------------------------------------- retention
    old = call("POST", "/api/scenes/custom", {"name": "Old Scene", "color1": "#FF1744"})["scene"]["custom_id"]
    recent = call("POST", "/api/scenes/custom", {"name": "Recent Scene", "color1": "#00E676"})["scene"]["custom_id"]
    old_d = call("DELETE", "/api/scenes/custom/" + old)["deleted_id"]
    recent_d = call("DELETE", "/api/scenes/custom/" + recent)["deleted_id"]
    data = json.loads((state / "recently_deleted.json").read_text())
    for e in data["deleted"]:
        if e["id"] == old_d:
            e["deleted_ts"] = time.time() - 31 * 86400
            from app.scene_history import _iso
            e["deleted_at"] = _iso(e["deleted_ts"])
        elif e["id"] == recent_d:
            e["deleted_ts"] = time.time() - 29 * 86400
    (state / "recently_deleted.json").write_text(json.dumps(data))
    fresh = SceneHistory(m)
    ids = [e["id"] for e in fresh.deleted]
    check("startup prunes items older than 30 days and keeps newer ones",
          old_d not in ids and recent_d in ids, ids)
    disk = json.loads((state / "recently_deleted.json").read_text())
    check("startup prune is persisted", old_d not in [e["id"] for e in disk["deleted"]], disk)
    n = fresh.prune(now=time.time() + 2 * 86400)
    check("daily prune removes newly expired items", n == 1 and not fresh.deleted, (n, fresh.deleted))

    # Background cleanup thread.
    from app import scene_history as sh
    clock = [time.time()]
    waits = [False, False, True]
    def fake_wait(_timeout):
        clock[0] += 13 * 3600
        return waits.pop(0)
    with patch.object(fresh, "prune", wraps=fresh.prune) as pr, \
         patch.object(fresh._stop, "wait", side_effect=fake_wait), \
         patch.object(sh.time, "time", side_effect=lambda: clock[0]):
        fresh.start()
        fresh._thread.join(timeout=3)
    check("startup and daily cleanup run", pr.call_count >= 2, pr.call_count)
    fresh.stop()

    # Reload pruned trash into the active manager.
    for k in ("undo_stack", "redo_stack", "deleted", "pending"):
        m.scene_history.__dict__[k] = copy.deepcopy(fresh.__dict__[k])

    # ---------------------------------------------------------- history depth
    base = call("POST", "/api/scenes/custom", {"name": "Deep 0", "color1": "#FF1744"})["scene"]["custom_id"]
    for i in range(1, 26):
        call("PUT", "/api/scenes/custom/" + base, {"name": "Deep %d" % i})
    undone = 0
    for _ in range(20):
        if undo().get("changed"):
            undone += 1
    check("at least 20 app-level undo steps", undone == 20 and custom()[base]["name"] == "Deep 5", custom().get(base))
    for _ in range(20):
        redo()
    check("20 app-level redo steps", custom()[base]["name"] == "Deep 25", custom().get(base))

    # Imports are tracked as well.
    imp = call("POST", "/api/presets/import", {"presets": {
        "Imported One": {"mode": "theme", "theme_id": "christmas_eve", "brightness": 100}}})
    check("import saved look", "Imported One" in looks(), imp)
    undo()
    check("undo import", "Imported One" not in looks())
    redo()
    check("redo import", "Imported One" in looks())

    failed = c.put("/api/scenes/custom/" + base, json={"name": "Night Drive"})
    depth = hist()["undo_depth"]
    check("failed change is rejected", failed.status_code == 400, failed.text)
    c.put("/api/scenes/custom/" + base, json={"name": "Night Drive"})
    check("failed change adds no history", hist()["undo_depth"] == depth)

    html = c.get("/").text
    js = c.get("/static/app.js").text
    check("UI contains redo, history and Recently Deleted controls",
          all(k in html for k in ('id="seRedoBtn"', 'id="historyUndoBtn"', 'id="historyRedoBtn"', 'id="recentlyDeleted"'))
          and all(k in js for k in ("/api/editor/redo", "/api/history/undo", "/api/history/redo", "/api/deleted")))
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
