"""Lighter v2.2 optional Daily Schedule (v2.9: plain-English Time-of-Day Scene Scheduler).

Persisted to state/schedule.json. OFF by default, so it never changes the lights
until the user turns it on. A lightweight background thread checks local system
time about every 15 seconds and applies a rule's preset at most once per
minute-slot per day.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional



logger = logging.getLogger("lighter.schedule")

CHECK_INTERVAL_S = 15.0
# If Lighter was not running exactly at the scheduled minute (e.g. PC asleep),
# still run the rule if it is noticed within this many minutes. Never runs old slots.
CATCH_UP_MINUTES = 0
TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")

DEFAULT_RULES: List[Dict[str, Any]] = [
    {"id": "morning_focus", "time": "08:00", "preset": "focus", "label": "Morning Focus", "enabled": True},
    {"id": "night_dim", "time": "22:00", "preset": "warm_night", "label": "Night Auto-Dim", "enabled": True},
    {"id": "bedtime_off", "time": "00:30", "preset": "off", "label": "Bedtime Off", "enabled": True},
]


def normalize_time(value: Any) -> str:
    s = str(value or "").strip()
    m = TIME_RE.match(s)
    if not m:
        raise ValueError("Time must look like HH:MM (24-hour), for example 22:00")
    return "%02d:%02d" % (int(m.group(1)), int(m.group(2)))


def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def friendly_time(hhmm: str) -> str:
    h, m = (int(x) for x in hhmm.split(":"))
    suffix = "AM" if h < 12 else "PM"
    h12 = h % 12 or 12
    return "%d:%02d %s" % (h12, m, suffix)


class DailyScheduler:
    def __init__(
        self,
        state_dir: Path,
        apply_target: Callable[[str], Dict[str, Any]],
        preset_name: Optional[Callable[[str], str]] = None,
        interval: float = CHECK_INTERVAL_S,
        validate_target: Optional[Callable[[str], str]] = None,
        options: Optional[Callable[[], Dict[str, Any]]] = None,
    ) -> None:
        self.path = Path(state_dir) / "schedule.json"
        self.apply_target = apply_target
        self.paused = None  # v3.0: optional callable; paused while the scene editor is open
        self.preset_name = preset_name or (lambda p: p)
        self.interval = float(interval)
        # v2.4: optional validator (normalizes + rejects unknown targets) and option lists for the UI.
        self.validate_target = validate_target
        self.options = options
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.enabled = False
        self.rules: List[Dict[str, Any]] = [dict(r) for r in DEFAULT_RULES]
        self.last_triggered: Optional[Dict[str, Any]] = None
        self._fired: Dict[str, str] = {}  # rule id -> "YYYY-MM-DD HH:MM" slot already fired
        self._load()

    # ------------------------------------------------------------- persistence
    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8-sig") or "{}")
        except Exception:
            logger.warning("Could not read %s; using defaults (schedule off)", self.path)
            return
        if not isinstance(data, dict):
            return
        self.enabled = bool(data.get("enabled", False))
        if isinstance(data.get("rules"), list):
            rules = []
            for raw in data["rules"]:
                rule = self._clean_rule(raw, strict=False)
                if rule:
                    rules.append(rule)
            self.rules = rules
        if isinstance(data.get("last_triggered"), dict):
            self.last_triggered = data["last_triggered"]
        if isinstance(data.get("fired"), dict):
            self._fired = {str(k): str(v) for k, v in data["fired"].items()}

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": 2,
                "enabled": self.enabled,
                "rules": self.rules,
                "last_triggered": self.last_triggered,
                "fired": self._fired,
            }
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except Exception as exc:
            logger.warning("Could not save schedule: %s", exc)

    def _clean_rule(self, raw: Any, strict: bool = True) -> Optional[Dict[str, Any]]:
        if not isinstance(raw, dict):
            if strict:
                raise ValueError("Each schedule rule must be an object")
            return None
        try:
            t = normalize_time(raw.get("time"))
        except ValueError:
            if strict:
                raise
            return None
        preset = str(raw.get("preset", raw.get("target", raw.get("scene", ""))) or "").strip()
        if not preset:
            if strict:
                raise ValueError("Each schedule rule needs a preset")
            return None
        if self.validate_target is not None:
            try:
                preset = self.validate_target(preset)
            except ValueError:
                if strict:
                    raise
                # Keep a stored rule whose saved look was deleted; it is skipped gracefully when due.
        rid = str(raw.get("id") or "").strip()[:40] or uuid.uuid4().hex[:8]
        label = str(raw.get("label") or "").strip()[:40]
        return {
            "id": rid,
            "time": t,
            "preset": preset[:80],
            "label": self.preset_name(preset) if (not label or label.startswith(("scene:", "preset:", "saved:", "theme:", "quick:"))) else label,
            "enabled": bool(raw.get("enabled", True)),
        }

    # ------------------------------------------------------------- queries
    def _next_run(self, now: datetime) -> Optional[Dict[str, Any]]:
        best = None
        for rule in self.rules:
            if not rule.get("enabled", True):
                continue
            mins = _minutes(rule["time"])
            candidate = now.replace(hour=mins // 60, minute=mins % 60, second=0, microsecond=0)
            if candidate <= now.replace(second=0, microsecond=0):
                candidate += timedelta(days=1)
            if best is None or candidate < best[0]:
                best = (candidate, rule)
        if best is None:
            return None
        when, rule = best
        day = "Today" if when.date() == now.date() else "Tomorrow"
        name = self.preset_name(rule["preset"])
        label = rule.get("label") or name
        if label.startswith(("preset:", "saved:")):
            label = name
        return {
            "rule_id": rule["id"],
            "time": rule["time"],
            "preset": rule["preset"],
            "preset_name": name,
            "label": label,
            "at": when.isoformat(timespec="minutes"),
            "in_minutes": int((when - now).total_seconds() // 60),
            "human": "%s at %s \u2192 %s" % (day, friendly_time(rule["time"]), label),
        }

    def status(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        now = now or datetime.now()
        with self._lock:
            rules = []
            for r in self.rules:
                rules.append({**r, "preset_name": self.preset_name(r["preset"]), "time_friendly": friendly_time(r["time"])})
            nxt = self._next_run(now)
            if not self.enabled:
                next_text = "Schedule is off"
                if nxt:
                    next_text += " (would run " + nxt["human"][0].lower() + nxt["human"][1:] + ")"
                summary = "Off — turn on to switch scenes automatically"
            elif nxt:
                next_text = "Next: " + nxt["human"]
                when = "" if nxt["human"].startswith("Today") else " tomorrow"
                summary = "Next: %s at %s%s" % (nxt["label"], friendly_time(nxt["time"]), when)
            else:
                next_text = "No schedule times are turned on"
                summary = "On — add a time below to switch scenes automatically"
            out = {
                "enabled": self.enabled,
                "rules": rules,
                "rows": [
                    {
                        "id": r["id"],
                        "time": r["time"],
                        "time_friendly": r["time_friendly"],
                        "target": r["preset"],
                        "name": r["preset_name"],
                        "enabled": r["enabled"],
                        "text": "At %s → %s" % (r["time_friendly"], r["preset_name"]),
                    }
                    for r in rules
                ],
                "next_run": nxt,
                "next_text": next_text,
                "summary": summary,
                "schema_version": 2,
                "last_triggered": dict(self.last_triggered) if self.last_triggered else None,
                "running": bool(self._thread and self._thread.is_alive()),
                "local_time": now.strftime("%Y-%m-%d %H:%M"),
                "check_interval_s": self.interval,
            }
            if self.options is not None:
                try:
                    out.update(self.options())
                except Exception as exc:
                    logger.warning("Could not list schedule options: %s", exc)
            return out

    # ------------------------------------------------------------- updates
    def update(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            if payload.get("enabled") is not None:
                self.enabled = bool(payload["enabled"])
            if payload.get("rules") is None and payload.get("rows") is not None:
                payload = dict(payload)
                payload["rules"] = [
                    ({**r, "preset": r.get("preset", r.get("target"))} if isinstance(r, dict) else r)
                    for r in (payload["rows"] if isinstance(payload["rows"], list) else [payload["rows"]])
                ]
            if payload.get("rules") is not None:
                if not isinstance(payload["rules"], list):
                    raise ValueError("rules must be a list")
                new_rules = []
                seen = set()
                for raw in payload["rules"]:
                    rule = self._clean_rule(raw, strict=True)
                    if rule["id"] in seen:
                        rule["id"] = uuid.uuid4().hex[:8]
                    seen.add(rule["id"])
                    new_rules.append(rule)
                self.rules = new_rules
            if payload.get("add"):
                rule = self._clean_rule(payload["add"], strict=True)
                if any(r["id"] == rule["id"] for r in self.rules):
                    rule["id"] = uuid.uuid4().hex[:8]
                self.rules.append(rule)
            if payload.get("update"):
                upd = payload["update"]
                if not isinstance(upd, dict) or not upd.get("id"):
                    raise ValueError("update needs a rule id")
                for i, r in enumerate(self.rules):
                    if r["id"] == str(upd["id"]):
                        merged = {**r, **{k: v for k, v in upd.items() if v is not None}}
                        self.rules[i] = self._clean_rule(merged, strict=True)
                        break
                else:
                    raise KeyError(str(upd["id"]))
            if payload.get("remove"):
                rid = str(payload["remove"])
                before = len(self.rules)
                self.rules = [r for r in self.rules if r["id"] != rid and r["time"] != rid]
                if len(self.rules) == before:
                    raise KeyError(rid)
            self._save()
        return self.status()

    # ------------------------------------------------------------- triggering
    def check(self, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        # Fire any due rule once. Returns the list of triggered entries.
        now = now or datetime.now()
        due: List[Dict[str, Any]] = []
        if self.paused is not None:
            try:
                if self.paused():
                    return []
            except Exception:
                pass
        due: List[Dict[str, Any]] = []
        with self._lock:
            if not self.enabled:
                return []
            now_min = now.hour * 60 + now.minute
            for rule in self.rules:
                if not rule.get("enabled", True):
                    continue
                slot_min = _minutes(rule["time"])
                # minutes since the slot, allowing wrap past midnight
                delta = (now_min - slot_min) % (24 * 60)
                if delta > CATCH_UP_MINUTES:
                    continue
                slot_dt = now - timedelta(minutes=delta)
                slot_key = slot_dt.strftime("%Y-%m-%d ") + rule["time"]
                if self._fired.get(rule["id"]) == slot_key:
                    continue
                self._fired[rule["id"]] = slot_key
                due.append(dict(rule))
            if due:
                self._save()
        fired = []
        for rule in due:
            entry: Dict[str, Any] = {
                "rule_id": rule["id"],
                "time": rule["time"],
                "preset": rule["preset"],
                "preset_name": self.preset_name(rule["preset"]),
                "label": rule.get("label"),
                "at": now.isoformat(timespec="seconds"),
                "when": now.strftime("%a %I:%M %p").replace(" 0", " "),
            }
            try:
                self.apply_target(rule["preset"])
                entry["ok"] = True
                logger.info("Daily Schedule: %s -> %s", rule["time"], rule["preset"])
            except Exception as exc:
                entry["ok"] = False
                entry["error"] = str(exc)
                logger.warning("Daily Schedule rule %s failed: %s", rule["id"], exc)
            fired.append(entry)
        if fired:
            with self._lock:
                self.last_triggered = fired[-1]
                self._save()
        return fired

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.check()
            except Exception as exc:
                logger.warning("Daily Schedule check error: %s", exc)
            self._stop.wait(self.interval)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="LighterDailySchedule", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
