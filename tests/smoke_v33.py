"""Lighter v3.3 smoke test: weekday schedule, next-up text, persistent skip and migration."""
import json
import shutil
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="lighter-v33-"))
shutil.copytree(SOURCE / "app", TMP / "app", ignore=shutil.ignore_patterns("__pycache__"))
sys.path.insert(0, str(TMP))
results = []


def check(name, cond, detail=""):
    results.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + name + ((" - " + str(detail)) if not cond and detail != "" else ""))


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 28, 7, 0)  # Monday

    def __call__(self):
        return self.now

    def set(self, value):
        self.now = datetime.fromisoformat(value) if isinstance(value, str) else value
        return self.now


try:
    from fastapi.testclient import TestClient
    from app import main as m
    from app.scheduler import DailyScheduler
    from app.scene_history import SceneHistory

    c = TestClient(m.app)
    clock = Clock()
    applied = []

    def folder():
        return Path(tempfile.mkdtemp(dir=str(TMP)))

    def unit(data=None):
        d = folder()
        if data is not None:
            (d / "schedule.json").write_text(json.dumps(data), encoding="utf-8")
        applied.clear()
        sch = DailyScheduler(d, apply_target=lambda x: applied.append(x),
                             preset_name=lambda x: {"scene:work": "Work", "scene:relax": "Relax",
                                                    "scene:evening": "Evening"}.get(x, x),
                             clock=clock)
        return sch, d

    def disk(d):
        return json.loads((d / "schedule.json").read_text(encoding="utf-8"))

    check("version >= 3.3.0", tuple(map(int, c.get("/api/state").json()["version"].split("."))) >= (3, 3, 0))
    clock.set("2026-12-28 07:00")
    fresh, d = unit()
    check("new schedule is off by default", fresh.status()["enabled"] is False)
    check("off text", fresh.status()["next"]["text"] == "Schedule is off — turn on to switch scenes automatically")

    legacy = {
        "version": 2, "enabled": False,
        "rules": [
            {"id": "a", "time": "08:00", "preset": "scene:work", "label": "Work"},
            {"id": "b", "time": "18:00", "preset": "scene:evening", "label": "Evening", "enabled": True},
            {"id": "c", "time": "21:00", "preset": "scene:relax", "label": "Relax", "enabled": False},
        ],
        "last_triggered": None, "fired": {},
    }
    sch, d = unit(legacy)
    saved = disk(d)
    check("legacy migration persists every day", saved["version"] == 3 and
          all(r["days"] == list(range(7)) for r in saved["rules"]), saved)
    check("legacy rows default to enabled", [r["enabled"] for r in saved["rules"]] == [True, True, False], saved)
    check("legacy master off preserved", saved["enabled"] is False)
    check("legacy scenes and times preserved",
          [(r["time"], r["preset"]) for r in saved["rules"]] ==
          [("08:00", "scene:work"), ("18:00", "scene:evening"), ("21:00", "scene:relax")])
    sch, _ = unit({"enabled": True, "slots": [
        {"time": "08:00", "target": "scene:work"},
        {"time": "18:00", "scene": "scene:evening"}]})
    check("legacy slots migrate and enabled master stays on",
          sch.enabled and len(sch.rules) == 2 and sch.rules[1]["preset"] == "scene:evening"
          and all(r["enabled"] and r["days"] == list(range(7)) for r in sch.rules), sch.rules)
    sch, _ = unit({"enabled": False, "slots": {"08:00": "scene:work", "18:00": "scene:evening"}})
    check("legacy slot mapping migrates", [r["time"] for r in sch.rules] == ["08:00", "18:00"] and not sch.enabled)

    sch, d = unit({"enabled": False, "rules": []})
    st = sch.update({"rows": [
        {"id": "wd", "time": "08:00", "target": "scene:work", "days": [0, 1, 2, 3, 4]},
        {"id": "we", "time": "09:00", "target": "scene:relax", "days": ["sat", "sun"]},
        {"id": "off", "time": "10:00", "target": "scene:evening", "days": list(range(7)), "enabled": False},
        {"id": "none", "time": "11:00", "target": "scene:evening", "days": []},
    ]})
    check("zero-day row warns", "Pick at least one day" in st["rules"][3]["warnings"], st["rules"][3])
    clock.set("2026-12-28 08:00")
    check("master off prevents firing", sch.check() == [] and not applied)
    sch.update({"enabled": True})
    for day in range(7):
        for hour in (8, 9, 10, 11):
            clock.set(datetime(2026, 12, 28 + 0, hour, 0) + timedelta(days=day))
            sch.check()
            sch.check()
    check("weekday and weekend filtering, disabled and no-day rows, once per occurrence",
          applied == ["scene:work"] * 5 + ["scene:relax"] * 2, applied)

    clock.set("2026-12-28 07:00")
    sch, d = unit({"enabled": True, "rules": [
        {"id": "e", "time": "18:00", "preset": "scene:evening"},
        {"id": "w", "time": "08:00", "preset": "scene:work", "days": [1]},
    ]})
    check("next today", sch.status()["next"]["text"] == "Next: Evening at 6:00 PM today", sch.status()["next"])
    clock.set("2026-12-28 19:00")
    check("next tomorrow", sch.status()["next"]["text"] == "Next: Work at 8:00 AM tomorrow", sch.status()["next"])
    sch.update({"update": {"id": "w", "enabled": False}})
    sch.update({"update": {"id": "e", "preset": "scene:relax", "label": "Relax", "time": "21:00", "days": [4]}})
    check("next named weekday", sch.status()["next"]["text"] == "Next: Relax at 9:00 PM Friday", sch.status()["next"])
    sch.update({"update": {"id": "e", "enabled": False}})
    check("nothing scheduled when rows off", sch.status()["next"]["text"] == "Nothing scheduled")
    sch.update({"update": {"id": "e", "enabled": True, "days": []}})
    check("nothing scheduled when no days", sch.status()["next"]["text"] == "Nothing scheduled")
    sch.update({"enabled": False})
    check("master off text overrides", sch.status()["summary"].startswith("Schedule is off"))

    # Unsaved preview does not persist.
    before = (d / "schedule.json").read_bytes()
    sch.preview([{"time": "12:00", "preset": "scene:work", "days": [0]}])
    check("preview does not save", (d / "schedule.json").read_bytes() == before and sch.rules[0]["id"] == "e")

    # Skip, unskip, persistence and expiration.
    clock.set("2026-12-28 12:00")
    sch, d = unit({"enabled": True, "rules": [
        {"id": "e", "time": "18:00", "preset": "scene:evening"},
        {"id": "w", "time": "19:00", "preset": "scene:work"},
    ]})
    st = sch.skip_next()
    check("skip shows state", st["skip"]["text"] == "Skipping Evening at 6:00 PM today", st["skip"])
    check("skip advances next", st["next"]["text"] == "Next: Work at 7:00 PM today", st["next"])
    check("skip keyed to occurrence and persisted", disk(d)["skip"]["key"] == "e@2026-12-28 18:00", disk(d))
    sch = DailyScheduler(d, apply_target=lambda x: applied.append(x), clock=clock)
    check("skip survives restart", sch.status()["skip"]["key"] == "e@2026-12-28 18:00")
    st = sch.unskip()
    check("unskip restores next", st["skip"] is None and st["next"]["rule_id"] == "e" and disk(d)["skip"] is None)
    sch.skip_next()
    clock.set("2026-12-28 18:00:10")
    check("skipped occurrence does not fire", sch.check() == [] and not applied, applied)
    clock.set("2026-12-28 18:00:40")
    check("skipped occurrence stays skipped", sch.check() == [] and not applied and sch.status()["skip"] is None)
    clock.set("2026-12-28 19:00")
    sch.check()
    check("schedule resumes after skip", applied == ["scene:work"], applied)
    clock.set("2026-12-29 18:00")
    sch.check()
    check("same row fires next day", applied == ["scene:work", "scene:evening"], applied)
    clock.set("2026-12-29 18:01")
    sch.skip_next()
    clock.set("2026-12-29 20:00")
    sch.check()
    check("skip expires after occurrence passes even if scheduler missed it",
          sch.status()["skip"] is None and disk(d)["skip"] is None)

    # Changing an edited row invalidates its specific skip.
    clock.set("2026-12-30 12:00")
    sch.skip_next()
    sch.update({"update": {"id": "e", "time": "18:30"}})
    check("changing skipped time clears that skip", sch.status()["skip"] is None)

    # Old clients omitting days preserve existing day selection.
    sch.update({"rules": [{"id": r["id"], "time": r["time"], "preset": r["preset"]} for r in sch.rules]})
    before_days = sch.rules[0]["days"]
    sch.update({"update": {"id": "e", "days": [5, 6]}})
    st = sch.update({"rows": [{"id": "e", "time": "18:30", "target": "scene:evening"}]})
    check("old API clients preserve days", st["rules"][0]["days"] == [5, 6], st["rules"])
    st = sch.status()
    check("old API fields remain", all(k in st for k in ("enabled", "rules", "rows", "next_run", "next_text",
                                                          "summary", "last_triggered")))
    try:
        sch.update({"update": {"id": "e", "days": [9]}})
        bad = False
    except ValueError:
        bad = True
    check("invalid days rejected", bad)

    # ---------------------------------------------------------- HTTP + real lighting integration
    def call(method, path, body=None):
        r = c.request(method, path, json=body) if body is not None else c.request(method, path)
        if r.status_code >= 400:
            print("HTTP", method, path, r.status_code, r.text)
        return r.json()

    m.scheduler.clock = clock
    clock.set("2026-12-28 12:00")
    call("POST", "/api/mode", dict(m.favorite_mod.DEFAULT_FAVORITE_SETTINGS))
    favorite_look = m.engine.snapshot_look()
    sc = call("POST", "/api/scenes/custom", {"name": "Ocean", "color1": "#00E5D0", "color2": "#B44CFF"})["scene"]
    cid = sc["custom_id"]
    m.scenes_mod.apply(m.engine, "work")
    call("POST", "/api/presets", {"name": "Holiday Look"})
    m.scenes_mod.apply(m.engine, "work")
    work_look = m.engine.snapshot_look()

    st = call("POST", "/api/schedule", {"enabled": True, "rules": [
        {"id": "custom", "time": "18:00", "preset": "scene:custom:" + cid, "days": [0, 2, 4]},
        {"id": "look", "time": "19:00", "preset": "preset:Holiday Look", "days": [5, 6]},
        {"id": "evening", "time": "20:00", "preset": "scene:evening"},
    ]})
    check("HTTP exposes days and enabled", st["rules"][0]["days"] == [0, 2, 4] and st["rows"][0]["enabled"] is True, st)
    st = call("POST", "/api/schedule/skip-next")
    check("HTTP skip-next", st.get("skip", {}).get("rule_id") == "custom", st)
    check("HTTP next endpoint", call("GET", "/api/schedule/next")["next"]["rule_id"] == "evening")
    st = call("POST", "/api/schedule/unskip")
    check("HTTP unskip", st.get("skip") is None)

    call("DELETE", "/api/scenes/custom/" + cid)
    st = call("GET", "/api/schedule")
    row = st["rules"][0]
    check("deleted custom scene falls back to Favorite with warning",
          row["preset"] == "favorite" and "Favorite" in (row["warning"] or "") and row["days"] == [0, 2, 4], row)
    check("other rows keep days after deletion", st["rules"][1]["days"] == [5, 6])

    call("DELETE", "/api/presets/Holiday%20Look")
    st = call("GET", "/api/schedule")
    check("deleted saved look warns", bool(st["rules"][1]["warning"]), st["rules"][1])
    clock.set("2027-01-02 19:00")  # Saturday
    m.scenes_mod.apply(m.engine, "work")
    fired = m.scheduler.check()
    actual = m.engine.snapshot_look()
    check("deleted saved look applies Favorite", fired and fired[0]["ok"]
          and actual["theme_id"] == "christmas_eve" and not actual["use_custom_colors"]
          and actual["style"] == "wave" and actual["brightness"] == 100,
          (fired, actual))

    # Restore the saved look and relink it, preserving its days.
    trash = call("GET", "/api/deleted")["deleted"]
    check("deleted items retained", len(trash) >= 2, trash)

    # Priorities.
    clock.set("2026-12-28 20:00")
    m.scenes_mod.apply(m.engine, "work")
    call("POST", "/api/editor/begin", {})
    before_edit = m.engine.snapshot_look()
    editor_fired = m.scheduler.check()
    editor_after = m.engine.snapshot_look()
    check("editor pauses scheduler", editor_fired == [] and editor_after == before_edit, (editor_fired, before_edit, editor_after))
    call("POST", "/api/editor/cancel")

    call("POST", "/api/game-mode", {"enabled": True})
    game_look = m.engine.snapshot_look()
    check("Game Mode pauses scheduler", m.scheduler.check() == [] and m.game_mode.is_active()
          and m.engine.snapshot_look() == game_look, m.engine.snapshot_look())
    check("Game Mode is reported as pause reason", call("GET", "/api/schedule")["paused_by"] == "Game Mode")
    call("POST", "/api/editor/begin", {})
    check("editor has highest priority", call("GET", "/api/schedule")["paused_by"] == "Custom Scene Editor")
    call("POST", "/api/editor/cancel")
    call("POST", "/api/game-mode", {"enabled": False})

    m.away_mode.active = True
    m.engine.set_away(True)
    away_look = m.engine.snapshot_look()
    check("Away Mode pauses scheduler", m.scheduler.check() == [] and m.engine.snapshot_look() == away_look)
    event = next(iter(m.STATUS_EVENTS))
    flash = m.status_lighting.fire(event, test=True)
    check("Status Lighting does not change underlying look", m.engine.snapshot_look() == away_look, flash)
    m.away_mode.active = False
    m.engine.set_away(False)

    fired = m.scheduler.check()
    m.scenes_mod.apply(m.engine, "evening")
    evening = m.engine.snapshot_look()
    check("schedule resumes after higher priorities end within the minute", len(fired) == 1, fired)
    m.scenes_mod.apply(m.engine, "work")
    clock.set("2026-12-28 20:00:30")
    check("no repeated firing after restart",
          DailyScheduler(m.STATE_DIR, apply_target=lambda x: applied.append(x), clock=clock).check() == [])
    m.status_lighting.fire(event, test=True)
    check("status flash leaves underlying scene unchanged", m.engine.snapshot_look() == work_look)

    call("POST", "/api/schedule", {"enabled": False})
    clock.set("2026-12-29 20:00")
    check("master switch overrides enabled rows", m.scheduler.check() == [])
    r = c.post("/api/schedule/skip-next")
    check("cannot skip while master is off", r.status_code == 400)

    # Older undo history remains compatible after migration.
    old = m.scene_history
    hist_data = json.loads(old.history_path.read_text()) if old.history_path.exists() else {"undo": [], "redo": []}
    for stack in ("undo", "redo"):
        for entry in hist_data.get(stack, []):
            for ch in entry.get("changes", {}).get("rules", []):
                for side in ("before", "after"):
                    if isinstance(ch.get(side), dict):
                        ch[side].pop("days", None)
    old.history_path.write_text(json.dumps(hist_data))
    loaded = SceneHistory(m)
    migrated = [ch[side] for stack in (loaded.undo_stack, loaded.redo_stack) for entry in stack
                for ch in entry.get("changes", {}).get("rules", []) for side in ("before", "after")
                if isinstance(ch.get(side), dict)]
    check("older undo history gains days", migrated and all("days" in r for r in migrated), migrated)

    html = c.get("/").text
    js = c.get("/static/app.js").text
    check("UI contains day controls, next line and skip controls",
          all(k in html for k in ('id="scheduleSkipBtn"', 'id="scheduleUnskipBtn"', 'id="scheduleNext"'))
          and "Weekdays" in js and "Weekends" in js and "Pick at least one day" in js)
except Exception:
    import traceback
    traceback.print_exc()
    results.append(False)
finally:
    shutil.rmtree(TMP, ignore_errors=True)

passed = sum(results)
print("SUMMARY: %d/%d passed" % (passed, len(results)))
sys.exit(0 if results and passed == len(results) else 1)
