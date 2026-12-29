"""Lighter v3.2: persistent app-level undo/redo and 30-day Recently Deleted."""

from __future__ import annotations

import copy
import functools
import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import HTTPException

from . import custom_scenes as custom_mod
from . import scenes as scenes_mod
from . import quick_presets
from .scheduler import friendly_time, migrate_history_rule

log = logging.getLogger("lighter.scene_history")

HISTORY_LIMIT = 30
RETENTION_DAYS = 30
RETENTION_S = RETENTION_DAYS * 86400
COLLECTIONS = ("custom", "presets", "rules", "deleted", "pending")


def _copy(v: Any) -> Any:
    return copy.deepcopy(v)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def _timestamp(entry: Dict[str, Any]) -> float:
    if isinstance(entry.get("deleted_ts"), (int, float)):
        return float(entry["deleted_ts"])
    try:
        d = datetime.fromisoformat(str(entry.get("deleted_at")).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.astimezone()
        return d.timestamp()
    except Exception:
        return time.time()


def relative_time(ts: float, now: Optional[float] = None) -> str:
    seconds = max(0, int((time.time() if now is None else now) - ts))
    if seconds < 60:
        return "just now"
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size:
            n = seconds // size
            return "%d %s%s ago" % (n, unit, "" if n == 1 else "s")
    return "just now"


def _read(path: Path, default: Dict[str, Any]) -> Dict[str, Any]:
    if not path.exists():
        return _copy(default)
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig") or "{}")
        if isinstance(data, dict):
            return data
    except Exception as exc:
        log.warning("Could not read %s: %s", path.name, exc)
    # Preserve an unreadable file instead of silently overwriting user data.
    try:
        backup = path.with_name(path.name + ".corrupt-" + str(int(time.time())))
        path.replace(backup)
    except OSError:
        pass
    return _copy(default)


def _write(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    for attempt in range(5):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.05)


def _join(items: List[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    if len(items) == 2:
        return items[0] + " and " + items[1]
    return ", ".join(items[:-1]) + " and " + items[-1]


class SceneHistory:
    def __init__(self, main: Any) -> None:
        self.m = main
        self.lock = threading.RLock()
        state_dir = Path(main.STATE_DIR)
        self.history_path = state_dir / "scene_history.json"
        self.deleted_path = state_dir / "recently_deleted.json"
        h = _read(self.history_path, {"undo": [], "redo": []})
        self.undo_stack: List[Dict[str, Any]] = [e for e in h.get("undo", []) if isinstance(e, dict)][-HISTORY_LIMIT:]
        self.redo_stack: List[Dict[str, Any]] = [e for e in h.get("redo", []) if isinstance(e, dict)][-HISTORY_LIMIT:]
        d = _read(self.deleted_path, {"deleted": [], "pending_relinks": {}})
        self.deleted: List[Dict[str, Any]] = [e for e in d.get("deleted", []) if isinstance(e, dict) and e.get("id")]
        # Preserve undo/redo recorded before the v3.3 schedule migration.
        for entry in self.undo_stack + self.redo_stack:
            changes = entry.get("changes") or {}
            for ch in changes.get("rules", []) if isinstance(changes, dict) else []:
                for side in ("before", "after"):
                    migrate_history_rule(ch.get(side))
        pending = d.get("pending_relinks", {})
        self.pending: Dict[str, Dict[str, Any]] = pending if isinstance(pending, dict) else {}
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.prune()

    # ---------------------------------------------------------- persistence
    def save_history(self) -> None:
        _write(self.history_path, {"undo": self.undo_stack, "redo": self.redo_stack})

    def save_deleted(self) -> None:
        _write(self.deleted_path, {"deleted": self.deleted, "pending_relinks": self.pending})

    def snapshot(self) -> Dict[str, Any]:
        m = self.m
        with m.presets._lock:
            saved = _copy(m.presets._presets)
        with m.scheduler._lock:
            rules = {str(r["id"]): _copy(r) for r in m.scheduler.rules}
        return {
            "custom": {s["id"]: _copy(s) for s in m.custom_scenes.list()},
            "presets": saved,
            "rules": rules,
            "deleted": {d["id"]: _copy(d) for d in self.deleted},
            "pending": _copy(self.pending),
            "favorite": m.favorite.get(),
        }

    def write_snapshot(self, before: Dict[str, Any], after: Dict[str, Any]) -> None:
        m = self.m
        if before["deleted"] != after["deleted"] or before["pending"] != after["pending"]:
            # Write trash first when items are being removed, so data is never lost.
            self.deleted = list(_copy(after["deleted"]).values())
            self.pending = _copy(after["pending"])
            self.save_deleted()
        if list(before["custom"].items()) != list(after["custom"].items()):
            with m.custom_scenes._lock:
                m.custom_scenes._scenes = list(_copy(after["custom"]).values())
                m.custom_scenes._save()
        if list(before["presets"].items()) != list(after["presets"].items()):
            with m.presets._lock:
                m.presets._presets = _copy(after["presets"])
                m.presets._save()
        if list(before["rules"].items()) != list(after["rules"].items()):
            with m.scheduler._lock:
                m.scheduler.rules = list(_copy(after["rules"]).values())
                m.scheduler._save()
        if before["favorite"] != after["favorite"]:
            m.favorite.set(after["favorite"])

    # ---------------------------------------------------------- references
    def target_matches(self, target: Any, kind: str, key: str) -> bool:
        t = str(target or "").strip()
        low = t.lower()
        sid = scenes_mod.normalize_scene(t)
        if sid == scenes_mod.FAVORITE_ID:
            return False
        cid = custom_mod.custom_id_from_ref(t)
        if kind == "custom_scene":
            return cid == key
        if cid is not None:
            return False
        if sid is not None and (low.startswith("scene:") or
                                (sid in scenes_mod.SCENE_BY_ID and not self.m._find_saved_look(t))):
            return False
        saved = self.m._saved_look_name(t)
        if saved is not None:
            real = self.m._find_saved_look(saved) or saved
            return real.lower() == key.lower()
        if low.startswith(("quick:", "theme:", "detached:")):
            return False
        if quick_presets.normalize_id(t):
            return False
        real = self.m._find_saved_look(t)
        return real is not None and real.lower() == key.lower()

    @staticmethod
    def canonical(kind: str, key: str) -> str:
        return ("scene:custom:" + key) if kind == "custom_scene" else ("preset:" + key)

    @staticmethod
    def favorite_value(kind: str, key: str) -> str:
        return ("scene:custom:" + key) if kind == "custom_scene" else key

    # ---------------------------------------------------------- trash
    def stash(self, kind: str, key: str) -> Optional[Dict[str, Any]]:
        """Save an item to Recently Deleted before it is removed."""
        with self.lock:
            self.prune()
            snap = self.snapshot()
            coll = snap["custom"] if kind == "custom_scene" else snap["presets"]
            if key not in coll:
                return None
            data = _copy(coll[key])
            name = data["name"] if kind == "custom_scene" else key
            fav = snap["favorite"]
            was_favorite = False
            if fav:
                if kind == "custom_scene":
                    was_favorite = str(fav).lower() == "scene:custom:" + key
                else:
                    was_favorite = (custom_mod.custom_id_from_ref(fav) is None and
                                    (self.m._find_saved_look(str(fav)) or str(fav)).lower() == key.lower())
            rows = []
            for i, (rid, r) in enumerate(snap["rules"].items()):
                if self.target_matches(r.get("preset"), kind, key):
                    row = _copy(r)
                    row["position"] = i
                    rows.append(row)
            now = time.time()
            entry = {
                "id": uuid.uuid4().hex[:12],
                "original_id": ("custom:" + key) if kind == "custom_scene" else key,
                "key": key,
                "original_name": name,
                "name": name,
                "type": kind,
                "deleted_at": _iso(now),
                "deleted_ts": now,
                "data": data,
                "position": list(coll).index(key),
                "scheduler_rows": rows,
                "was_favorite": was_favorite,
                "favorite": fav if was_favorite else None,
            }
            self.deleted.append(entry)
            # An earlier restore prompt for this item is no longer relevant.
            for pid in list(self.pending):
                p = self.pending[pid]
                if p.get("type") == kind and p.get("restored_key") == key:
                    self.pending.pop(pid, None)
            self.save_deleted()
            return entry

    def finish_stash(self, entry: Optional[Dict[str, Any]]) -> None:
        if not entry:
            return
        with self.lock:
            current = {str(r["id"]): dict(r) for r in self.m.scheduler.rules}
            for row in entry["scheduler_rows"]:
                r = current.get(str(row["id"]))
                if r is not None:
                    row["fallback"] = {"preset": r.get("preset"), "label": r.get("label", "")}
            self.save_deleted()

    def _expire(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        now = time.time() if now is None else now
        return [e for e in self.deleted if now - _timestamp(e) > RETENTION_S]

    def prune(self, now: Optional[float] = None) -> int:
        with self.lock:
            expired = self._expire(now)
            if not expired:
                return 0
            self._purge(expired)
            return len(expired)

    def _purge(self, entries: List[Dict[str, Any]]) -> None:
        ids = {e["id"] for e in entries}
        self.deleted = [e for e in self.deleted if e["id"] not in ids]
        for i in ids:
            self.pending.pop(i, None)
        self.save_deleted()
        changed = False
        for e in entries:
            changed = self._forget_history(e) or changed
        if changed:
            self.save_history()

    def _forget_history(self, trash: Dict[str, Any]) -> bool:
        """Permanently deleted items cannot come back through undo or redo."""
        kind = trash["type"]
        coll = "custom" if kind == "custom_scene" else "presets"
        timeline = self.undo_stack + list(reversed(self.redo_stack))
        trash_ids = {trash["id"]}
        start = None
        for i, entry in enumerate(timeline):
            if any(ch["key"] == trash["id"] for ch in entry.get("changes", {}).get("deleted", [])):
                start = i
        if start is None:
            return False

        live: Optional[str] = None
        remove_ids = set()
        changed = False

        for idx in range(start, -1, -1):
            entry = timeline[idx]
            changes = entry.get("changes", {})
            keys = set()
            stop = False
            relevant = False
            deleted_changes = changes.get("deleted", [])

            # Walk back across a deletion into a tracked trash entry.
            deletion = next((ch for ch in deleted_changes
                             if ch["key"] in trash_ids and ch.get("after") is not None), None)
            if deletion is not None:
                live = deletion["after"].get("key")
                keys.add(live)
                relevant = True
            elif live is not None:
                restoration = next((tid for tid, rk in (entry.get("restored") or {}).items() if rk == live), None)
                # Distinguish custom scenes and saved looks if their identifiers happen to match.
                if restoration is not None:
                    t = next((ch.get("before") for ch in deleted_changes if ch["key"] == restoration), None)
                    if not t or t.get("type") != kind:
                        restoration = None

                item = next((ch for ch in changes.get(coll, []) if ch["key"] == live), None)
                if restoration is not None:
                    keys.add(live)
                    trash_ids.add(restoration)
                    live = None
                    relevant = True
                elif coll == "presets" and entry.get("action") == "rename" and item is not None and item.get("after") is not None:
                    old = next((ch["key"] for ch in changes.get(coll, []) if ch.get("before") is not None), live)
                    keys.update({live, old})
                    live = old
                    relevant = True
                elif item is not None:
                    keys.add(live)
                    relevant = True
                    if item.get("before") is None:
                        stop = True
                elif entry.get("action") == "relink":
                    for pc in changes.get("pending", []):
                        for side in (pc.get("before"), pc.get("after")):
                            if side and side.get("type") == kind and side.get("restored_key") == live:
                                relevant = True

            if not relevant:
                continue

            others = [
                ch for c in ("custom", "presets") for ch in changes.get(c, [])
                if not (c == coll and ch["key"] in keys)
            ]
            changed = True
            if not others:
                remove_ids.add(entry["id"])
            else:
                changes[coll] = [ch for ch in changes.get(coll, []) if ch["key"] not in keys]
                refs = set(keys)
                for k in keys:
                    refs.update({self.canonical(kind, k), self.favorite_value(kind, k)})
                changes["rules"] = [
                    ch for ch in changes.get("rules", [])
                    if not any(side and side.get("preset") in refs for side in (ch.get("before"), ch.get("after")))
                ]
                fav = changes.get("favorite")
                if fav and any(fav.get(side) in refs for side in ("before", "after")):
                    changes.pop("favorite", None)
            if stop:
                break

        # Remove later pending redo actions that would restore this item.
        later_live = None
        for entry in timeline[start + 1:]:
            changes = entry.get("changes", {})
            if any(ch["key"] in trash_ids for ch in changes.get("deleted", [])):
                remove_ids.add(entry["id"])
                changed = True
                for tid, rk in (entry.get("restored") or {}).items():
                    if tid in trash_ids:
                        later_live = rk
            elif later_live is not None and any(ch["key"] == later_live for ch in changes.get(coll, [])):
                remove_ids.add(entry["id"])
                for ch in changes.get("deleted", []):
                    if ch.get("after"):
                        # Stop following unrelated items; this branch is only for redo history.
                        pass

        self.undo_stack = [e for e in self.undo_stack if e["id"] not in remove_ids]
        self.redo_stack = [e for e in self.redo_stack if e["id"] not in remove_ids]
        return changed

    def delete_forever(self, deleted_id: str) -> Dict[str, Any]:
        with self.lock:
            entry = next((e for e in self.deleted if e["id"] == deleted_id), None)
            if entry is None:
                raise HTTPException(status_code=404, detail="This item is no longer in Recently Deleted")
            self._purge([entry])
            return {"ok": True, "deleted_forever": deleted_id, "name": entry["name"],
                    **self.list_deleted(), "history": self.status()}

    def start(self) -> None:
        self.prune()
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()

        def loop() -> None:
            last = time.time()
            while not self._stop.wait(3600):
                try:
                    # Wall clock also accounts for time spent in Windows sleep.
                    if time.time() - last >= 86400 or time.time() < last:
                        self.prune()
                        last = time.time()
                except Exception as exc:
                    log.warning("Recently Deleted cleanup failed: %s", exc)

        self._thread = threading.Thread(target=loop, name="LighterDeletedCleanup", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    @staticmethod
    def prompt_for(entry: Dict[str, Any]) -> Dict[str, Any]:
        rows = entry.get("scheduler_rows") or []
        fav = bool(entry.get("was_favorite"))
        needed = bool(rows or fav)
        noun = "scene" if entry.get("type") == "custom_scene" else "saved look"
        parts = []
        times = []
        for r in rows:
            try:
                t = friendly_time(r["time"])
            except Exception:
                t = str(r.get("time", ""))
            if t not in times:
                times.append(t)
        if times:
            parts.append("at " + _join(times) + " in your schedule")
        if fav:
            parts.append("as your Favorite")
        message = ("This " + noun + " was used " + " and ".join(parts) + ". Put it back there?") if needed else ""
        return {"needed": needed, "message": message, "scheduler_rows": _copy(rows), "favorite": fav}

    def public_deleted(self, e: Dict[str, Any]) -> Dict[str, Any]:
        out = _copy(e)
        ts = _timestamp(e)
        kind = "custom scene" if e.get("type") == "custom_scene" else "saved look"
        ago = relative_time(ts)
        out["deleted_ago"] = ago
        out["text"] = "%s: %s, deleted %s" % (e.get("name"), kind, ago)
        out["expires_at"] = _iso(ts + RETENTION_S)
        out["days_remaining"] = max(0, int((ts + RETENTION_S - time.time() + 86399) // 86400))
        out["relink_prompt"] = self.prompt_for(e)
        return out

    def list_deleted(self) -> Dict[str, Any]:
        with self.lock:
            self.prune()
            items = [self.public_deleted(e) for e in sorted(self.deleted, key=_timestamp, reverse=True)]
            return {"deleted": items, "count": len(items), "retention_days": RETENTION_DAYS}

    # ---------------------------------------------------------- restore
    def _unique_name(self, coll: Dict[str, Any], kind: str, name: str, except_key: Optional[str] = None) -> str:
        if kind == "custom_scene":
            names = {str(v.get("name", "")).lower() for k, v in coll.items() if k != except_key}
        else:
            names = {str(k).lower() for k in coll if k != except_key}
        if name.lower() not in names:
            return name
        n = 1
        while True:
            suffix = " (restored)" if n == 1 else " (restored) %d" % n
            candidate = name[: 40 - len(suffix)].rstrip() + suffix
            if candidate.lower() not in names:
                return candidate
            n += 1

    def _apply_relink(self, snap: Dict[str, Any], entry: Dict[str, Any], restored_key: str,
                      detached: Optional[str] = None) -> Dict[str, Any]:
        kind = entry["type"]
        restored_rows: List[str] = []
        skipped: List[str] = []
        target = self.canonical(kind, restored_key)
        new_name = snap["custom"][restored_key]["name"] if kind == "custom_scene" else restored_key
        for row in entry.get("scheduler_rows") or []:
            rid = str(row["id"])
            original = {k: _copy(row[k]) for k in ("id", "time", "preset", "label", "enabled", "days") if k in row}
            migrate_history_rule(original)
            if restored_key != entry["key"]:
                original["preset"] = target
            if original.get("label") in (entry.get("name"), "", None):
                original["label"] = new_name
            current = snap["rules"].get(rid)
            if current is None:
                rules = list(snap["rules"].items())
                pos = min(max(0, int(row.get("position", len(rules)))), len(rules))
                rules.insert(pos, (rid, original))
                snap["rules"] = dict(rules)
                restored_rows.append(rid)
                continue
            fallback = row.get("fallback") or {}
            cur_target = str(current.get("preset", ""))
            allowed = {str(fallback.get("preset", ""))}
            if detached:
                allowed.add(detached)
            if cur_target == target or (cur_target in allowed):
                updated = dict(current)
                updated["preset"] = original.get("preset", target)
                updated.pop("fallback_from", None)
                # Keep a label the user changed after deletion.
                if current.get("label", "") == fallback.get("label", "") or (detached and cur_target == detached):
                    updated["label"] = original.get("label", new_name)
                snap["rules"][rid] = updated
                restored_rows.append(rid)
            else:
                skipped.append(rid)
        fav_restored = False
        if entry.get("was_favorite"):
            snap["favorite"] = self.favorite_value(kind, restored_key)
            fav_restored = True
        warnings = []
        if skipped:
            warnings.append("Some schedule times were changed after this item was deleted, so those newer choices were kept.")
        return {"scheduler_rows": restored_rows, "favorite": fav_restored, "skipped_rows": skipped, "warnings": warnings}

    def restore(self, deleted_id: str, relink: Optional[bool] = None, decision: bool = False) -> Dict[str, Any]:
        """Restore an item. A second call answers the relink question for an already restored item."""
        with self.lock:
            self.prune()
            if deleted_id in self.pending and not any(e["id"] == deleted_id for e in self.deleted):
                return self._resolve_pending(deleted_id, bool(relink))
            entry = next((e for e in self.deleted if e["id"] == deleted_id), None)
            if entry is None:
                raise HTTPException(status_code=404, detail="This item is no longer in Recently Deleted")
            entry = _copy(entry)
            before = self.snapshot()
            after = _copy(before)
            kind = entry["type"]
            key = entry["key"]
            name = entry["name"]
            data = _copy(entry["data"])
            if kind == "custom_scene":
                coll = after["custom"]
                if len(coll) >= custom_mod.MAX_SCENES:
                    raise HTTPException(status_code=400, detail="You already have %d custom scenes. Delete one to restore this scene." % custom_mod.MAX_SCENES)
                new_name = self._unique_name(coll, kind, name)
                new_key = key
                if new_key in coll:
                    new_key = uuid.uuid4().hex[:8]
                    while new_key in coll:
                        new_key = uuid.uuid4().hex[:8]
                data["id"] = new_key
                data["name"] = new_name
            else:
                coll = after["presets"]
                new_name = self._unique_name(coll, kind, name)
                new_key = new_name
            items = list(coll.items())
            pos = min(max(0, int(entry.get("position", len(items)))), len(items))
            items.insert(pos, (new_key, data))
            after["custom" if kind == "custom_scene" else "presets"] = dict(items)
            after["deleted"].pop(deleted_id, None)

            prompt = self.prompt_for(entry)
            relinked = {"scheduler_rows": [], "favorite": False, "skipped_rows": [], "warnings": []}
            detached = None

            # Deleted saved looks leave their schedule rows behind (and skip them).
            # Keep those rows unlinked until the user agrees to relink.
            if kind == "saved_look" and not relink:
                detached = "detached:" + deleted_id
                used_detached = False
                for row in entry.get("scheduler_rows") or []:
                    rid = str(row["id"])
                    cur = after["rules"].get(rid)
                    if cur is None:
                        continue
                    fallback = row.get("fallback") or {}
                    if new_key == key and cur.get("preset") == fallback.get("preset"):
                        cur = dict(cur)
                        cur["preset"] = detached
                        cur["label"] = name
                        after["rules"][rid] = cur
                        used_detached = True
                if not used_detached:
                    detached = None

            if relink and prompt["needed"]:
                relinked = self._apply_relink(after, entry, new_key)
            elif prompt["needed"]:
                after["pending"][deleted_id] = {
                    "entry": entry, "type": kind, "restored_key": new_key,
                    "detached": detached, "created": time.time(),
                }

            self.write_snapshot(before, after)
            actual = self.snapshot()
            self.record("restore", before, actual, {"restored": {deleted_id: new_key}},
                        label="Restore '%s'" % new_name)
            item = custom_mod.CustomSceneStore.public(data) if kind == "custom_scene" else {"name": new_key, **data}
            return {
                "ok": True,
                "restored": item,
                "type": kind,
                "name": new_name,
                "renamed": new_name != name,
                "deleted_id": deleted_id,
                "relinked": bool(relink and prompt["needed"]),
                "relink_result": relinked,
                "relink_prompt": dict(prompt, needed=bool(prompt["needed"] and not relink)),
                "warnings": relinked.get("warnings", []),
                "history": self.status(),
            }

    def _resolve_pending(self, deleted_id: str, relink: bool) -> Dict[str, Any]:
        p = _copy(self.pending[deleted_id])
        before = self.snapshot()
        after = _copy(before)
        after["pending"].pop(deleted_id, None)
        kind, key = p["type"], p["restored_key"]
        coll = after["custom"] if kind == "custom_scene" else after["presets"]
        result = {"scheduler_rows": [], "favorite": False, "skipped_rows": [], "warnings": []}
        if relink:
            if key not in coll:
                raise HTTPException(status_code=409, detail="The restored item no longer exists")
            result = self._apply_relink(after, p["entry"], key, p.get("detached"))
        self.write_snapshot(before, after)
        if relink:
            name = coll[key]["name"] if kind == "custom_scene" else key
            self.record("relink", before, self.snapshot(), {}, label="Put back schedule and Favorite links for '%s'" % name)
        return {"ok": True, "deleted_id": deleted_id, "relinked": bool(relink),
                "relink_result": result, "warnings": result["warnings"], "history": self.status()}

    # ---------------------------------------------------------- history
    def record(self, action: str, before: Dict[str, Any], after: Dict[str, Any],
               meta: Optional[Dict[str, Any]] = None, label: Optional[str] = None) -> None:
        changes: Dict[str, Any] = {}
        for c in COLLECTIONS:
            b, a = before[c], after[c]
            diff = []
            for key in list(dict.fromkeys(list(b.keys()) + list(a.keys()))):
                hb, ha = key in b, key in a
                if hb != ha or (hb and b[key] != a[key]):
                    diff.append({
                        "key": key,
                        "before": _copy(b.get(key)) if hb else None,
                        "after": _copy(a.get(key)) if ha else None,
                        "before_index": list(b).index(key) if hb else None,
                        "after_index": list(a).index(key) if ha else None,
                    })
            if diff:
                changes[c] = diff
        if before["favorite"] != after["favorite"]:
            changes["favorite"] = {"before": before["favorite"], "after": after["favorite"]}
        if not any(c in changes for c in ("custom", "presets")) and action != "relink":
            return
        if not changes:
            return
        if label is None:
            label = self._label(action, changes, meta or {})
        if action == "relink":
            pass
        entry = {
            "id": uuid.uuid4().hex[:12],
            "action": action,
            "label": label,
            "at": _iso(time.time()),
            "changes": changes,
            "restored": _copy((meta or {}).get("restored") or {}),
        }
        self.undo_stack.append(entry)
        self.undo_stack = self.undo_stack[-HISTORY_LIMIT:]
        self.redo_stack = []
        self.save_history()

    def _label(self, action: str, changes: Dict[str, Any], meta: Dict[str, Any]) -> str:
        if meta.get("label"):
            return str(meta["label"])
        custom = changes.get("custom", [])
        saved = changes.get("presets", [])
        if action == "import":
            n = len(saved)
            return "Import %d saved look%s" % (n, "" if n == 1 else "s")
        if custom:
            ch = custom[0]
            b, a = ch.get("before"), ch.get("after")
            name = (a or b or {}).get("name", "scene")
            noun = "scene"
        elif saved:
            ch = saved[0]
            b, a = ch.get("before"), ch.get("after")
            name = ch["key"]
            noun = "saved look"
        else:
            return action.title()
        if action == "duplicate":
            source = meta.get("source")
            return "Duplicate '%s' as '%s'" % (source, name) if source else "Duplicate '%s'" % name
        if action == "delete":
            return "Delete %s '%s'" % (noun, name) if noun == "saved look" else "Delete '%s'" % name
        if action in ("update", "save", "rename"):
            if b is not None and a is not None and custom:
                if b.get("name") != a.get("name"):
                    other_b = {k: v for k, v in b.items() if k != "name"}
                    other_a = {k: v for k, v in a.items() if k != "name"}
                    if other_b == other_a:
                        return "Rename '%s' → '%s'" % (b["name"], a["name"])
                return "Edit scene '%s'" % name
            if b is not None and a is not None:
                return "Update saved look '%s'" % name
            return "Save %s '%s'" % (noun, name)
        return "%s '%s'" % (action.title(), name)

    def track(self, action: str):
        def decorator(fn):
            @functools.wraps(fn)
            def wrapper(*args, **kwargs):
                return self.run_tracked(action, fn, args, kwargs)
            return wrapper
        return decorator

    def run_tracked(self, action: str, fn: Any, args: Any, kwargs: Any) -> Any:
        with self.lock:
            before = self.snapshot()
            meta: Dict[str, Any] = {}
            if action == "duplicate":
                source = kwargs.get("scene_id", args[0] if args else "")
                try:
                    meta["source"] = self.m._resolve_duplicate_source(source)[0]
                except Exception:
                    pass
            error = None
            result = None
            try:
                result = fn(*args, **kwargs)
            except Exception as exc:
                error = exc
            after = self.snapshot()
            self.record(action, before, after, meta)
            if error is not None:
                raise error
            if isinstance(result, dict) and action == "delete":
                added = [k for k in after["deleted"] if k not in before["deleted"]]
                if added:
                    result["deleted_id"] = added[0]
                    result["recently_deleted"] = self.public_deleted(after["deleted"][added[0]])
            return result

    def status(self) -> Dict[str, Any]:
        with self.lock:
            def pub(e: Dict[str, Any]) -> Dict[str, Any]:
                return {k: e.get(k) for k in ("id", "action", "label", "at")} | {
                    "undo_label": "Undo: " + str(e.get("label", "")),
                    "redo_label": "Redo: " + str(e.get("label", "")),
                }
            u = self.undo_stack[-1] if self.undo_stack else None
            r = self.redo_stack[-1] if self.redo_stack else None
            return {
                "can_undo": bool(u),
                "can_redo": bool(r),
                "undo_label": ("Undo: " + u["label"]) if u else "Undo",
                "redo_label": ("Redo: " + r["label"]) if r else "Redo",
                "undo_depth": len(self.undo_stack),
                "redo_depth": len(self.redo_stack),
                "limit": HISTORY_LIMIT,
                "undo": [pub(e) for e in reversed(self.undo_stack)],
                "redo": [pub(e) for e in reversed(self.redo_stack)],
            }

    @staticmethod
    def _insert(coll: Dict[str, Any], key: str, value: Any, index: Optional[int]) -> Dict[str, Any]:
        if key in coll:
            out = dict(coll)
            out[key] = _copy(value)
            return out
        items = list(coll.items())
        pos = len(items) if index is None else min(max(0, int(index)), len(items))
        items.insert(pos, (key, _copy(value)))
        return dict(items)

    def step(self, direction: str) -> Dict[str, Any]:
        with self.lock:
            self.prune()
            source, dest = (self.undo_stack, self.redo_stack) if direction == "undo" else (self.redo_stack, self.undo_stack)
            if not source:
                return {"ok": True, "changed": False, "warnings": [], "history": self.status()}
            entry = source[-1]
            frm, to = ("after", "before") if direction == "undo" else ("before", "after")
            changes = _copy(entry.get("changes", {}))
            before = self.snapshot()
            after = _copy(before)
            warnings: List[str] = []

            # Restore deleted items from the Recently Deleted record itself.
            from_trash: Dict[str, Dict[str, Any]] = {}
            for ch in changes.get("deleted", []):
                old, new = ch.get(frm), ch.get(to)
                if old is not None and new is None:
                    tid = ch["key"]
                    live_trash = before["deleted"].get(tid)
                    if live_trash is None:
                        raise HTTPException(status_code=409, detail="This item is no longer in Recently Deleted, so this change can't be undone.")
                    from_trash[tid] = live_trash

            remaps: List[Dict[str, str]] = []
            for c, kind in (("custom", "custom_scene"), ("presets", "saved_look")):
                item_changes = changes.get(c, [])
                # Remove items first, freeing names for renames.
                for ch in sorted(item_changes, key=lambda x: x.get(to) is not None):
                    key = ch["key"]
                    expected, target = ch.get(frm), ch.get(to)
                    current = after[c].get(key)
                    trash = None
                    if expected is None and target is not None:
                        for tid, t in from_trash.items():
                            restored_key = (entry.get("restored") or {}).get(tid)
                            if t.get("type") != kind:
                                continue
                            if t.get("key") == key and (restored_key is None or restored_key == key):
                                trash = t
                                break
                            if restored_key == key:
                                trash = t
                                break
                        if trash is not None:
                            if restored_key := (entry.get("restored") or {}).get(trash["id"]):
                                if restored_key != trash.get("key"):
                                    # Previously restored under a different name; keep that recorded version.
                                    pass
                                else:
                                    target = _copy(trash["data"])
                            else:
                                target = _copy(trash["data"])

                    if current != expected:
                        # A saved look being restored may conflict with a newly created look.
                        if not (c == "presets" and expected is None and target is not None and current is not None):
                            name = key if c == "presets" else str((current or expected or target or {}).get("name", key))
                            raise HTTPException(status_code=409, detail="'%s' has changed since then. This change can't be %s safely." %
                                                (name, "undone" if direction == "undo" else "redone"))

                    if target is None:
                        after[c].pop(key, None)
                        continue

                    target = _copy(target)
                    new_key = key
                    if c == "custom":
                        desired = str(target.get("name", ""))
                        if current is None or str(current.get("name", "")).lower() != desired.lower():
                            unique = self._unique_name(after[c], kind, desired, except_key=key)
                            if unique != desired:
                                target["name"] = unique
                                warnings.append("Restored as '%s' because another scene already uses '%s'." % (unique, desired))
                    else:
                        if expected is None and current is not None or (
                            expected is None and any(k.lower() == key.lower() for k in after[c])
                        ):
                            new_key = self._unique_name(after[c], kind, key)
                            warnings.append("Restored as '%s' because another saved look already uses '%s'." % (new_key, key))
                            remaps.append({"kind": kind, "old": key, "new": new_key, "name": new_key})
                    after[c][key] = after[c].get(key) if key in after[c] else None
                    if key in after[c] and after[c][key] is None:
                        after[c].pop(key)
                    after[c] = self._insert(after[c], new_key, target, ch.get(to + "_index"))

                if c == "custom" and len(after[c]) > custom_mod.MAX_SCENES and len(after[c]) > len(before[c]):
                    raise HTTPException(status_code=400, detail="You already have %d custom scenes. Delete one and try again." % custom_mod.MAX_SCENES)

            for ch in changes.get("rules", []):
                key = ch["key"]
                expected, target = ch.get(frm), _copy(ch.get(to))
                for rm in remaps:
                    if target and target.get("preset") in (self.canonical(rm["kind"], rm["old"]), rm["old"]):
                        target["preset"] = self.canonical(rm["kind"], rm["new"])
                        target["label"] = rm["name"]
                if after["rules"].get(key) == expected:
                    if target is None:
                        after["rules"].pop(key, None)
                    else:
                        after["rules"] = self._insert(after["rules"], key, target, ch.get(to + "_index"))
                elif after["rules"].get(key) != target:
                    warnings.append("A schedule time was changed later, so its newer setting was kept.")

            if "favorite" in changes:
                fav = changes["favorite"]
                expected, target = fav.get(frm), fav.get(to)
                for rm in remaps:
                    if target is not None and str(target).lower() == self.favorite_value(rm["kind"], rm["old"]).lower():
                        target = self.favorite_value(rm["kind"], rm["new"])
                if after["favorite"] == expected:
                    after["favorite"] = target
                elif after["favorite"] != target:
                    warnings.append("Your Favorite was changed later, so your newer Favorite was kept.")

            for c in ("deleted", "pending"):
                for ch in changes.get(c, []):
                    key = ch["key"]
                    target = ch.get(to)
                    if target is None:
                        after[c].pop(key, None)
                    else:
                        after[c] = self._insert(after[c], key, target, ch.get(to + "_index"))

            # If history removes an item by undoing its creation or redoing its deletion,
            # make sure no pending relink points at a missing item.
            self.write_snapshot(before, after)
            source.pop()
            dest.append(entry)
            self.save_history()
            return {
                "ok": True,
                "changed": True,
                "action": entry.get("action"),
                "label": entry.get("label"),
                "warnings": warnings,
                "history": self.status(),
            }

    # ---------------------------------------------------------- saved-look rename
    def rename_saved(self, name: str, new_name: Any) -> Dict[str, Any]:
        with self.lock:
            m = self.m
            real = m._find_saved_look(name)
            if real is None:
                raise HTTPException(status_code=404, detail="Saved look not found: " + str(name))
            clean = " ".join(str(new_name or "").split())
            if not clean:
                raise HTTPException(status_code=400, detail="Please give your saved look a name")
            if len(clean) > 40:
                raise HTTPException(status_code=400, detail="Saved look name is too long (max 40 characters)")
            before = self.snapshot()
            if clean == real:
                return {"ok": True, "name": real, **m._decorate_presets(m.presets.list())}
            if any(k.lower() == clean.lower() and k != real for k in before["presets"]):
                raise HTTPException(status_code=400, detail='You already have a saved look named "' + clean + '". Pick another name.')
            matching = [rid for rid, r in before["rules"].items() if self.target_matches(r.get("preset"), "saved_look", real)]
            after = _copy(before)
            after["presets"] = {(clean if k == real else k): v for k, v in before["presets"].items()}
            for rid in matching:
                r = after["rules"][rid]
                r["preset"] = "preset:" + clean
                if r.get("label") in ("", real, None):
                    r["label"] = clean
            fav = before["favorite"]
            if fav and custom_mod.custom_id_from_ref(fav) is None and str(fav).lower() == real.lower():
                after["favorite"] = clean
            for p in after["pending"].values():
                if p.get("type") == "saved_look" and p.get("restored_key") == real:
                    p["restored_key"] = clean
            self.write_snapshot(before, after)
            self.record("rename", before, self.snapshot(), {}, label="Rename '%s' → '%s'" % (real, clean))
            return {"ok": True, "name": clean, "old_name": real, **m._decorate_presets(m.presets.list())}
