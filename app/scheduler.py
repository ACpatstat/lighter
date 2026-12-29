"""Lighter v2.2 optional Daily Schedule (v2.9: plain-English Time-of-Day Scene Scheduler).
v3.3: days of the week per row, next occurrence and persistent one-time skip.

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
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("lighter.schedule")

CHECK_INTERVAL_S = 15.0
# Only run during the scheduled minute. Never runs old slots.
CATCH_UP_MINUTES = 0
TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
ALL_DAYS = list(range(7))  # Monday = 0 ... Sunday = 6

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
    return "%d:%02d %s" % (h % 12 or 12, m, suffix)


def normalize_days(value: Any) -> List[int]:
    if isinstance(value, str):
        groups = {
            "daily": ALL_DAYS, "every day": ALL_DAYS, "everyday": ALL_DAYS, "all": ALL_DAYS,
            "weekdays": list(range(5)), "weekends": [5, 6],
        }
        key = value.strip().lower()
        if key in groups:
            return list(groups[key])
        raise ValueError("Days must be a list of days from Monday to Sunday")
    if not isinstance(value, (list, tuple)):
        raise ValueError("Days must be a list of days from Monday to Sunday")
    out = set()
    for d in value:
        if isinstance(d, int) and not isinstance(d, bool) and 0 <= d <= 6:
            out.add(d)
            continue
        if isinstance(d, str):
            k = d.strip().lower()
            matches = [i for i, n in enumerate(DAY_NAMES) if k in (n.lower(), n[:3].lower(), str(i))]
            if matches:
                out.add(matches[0])
                continue
        raise ValueError("Unknown day: " + str(d))
    return sorted(out)


def days_text(days: List[int]) -> str:
    days = sorted(days)
    if days == ALL_DAYS:
        return "Every day"
    if days == list(range(5)):
        return "Weekdays"
    if days == [5, 6]:
        return "Weekends"
    if not days:
        return "No days selected"
    return ", ".join(DAY_NAMES[d][:3] for d in days)


def migrate_history_rule(rule: Any) -> Any:
    """Add v3.3 defaults to schedule rows stored in older undo/delete history."""
    if isinstance(rule, dict) and "time" in rule and "preset" in rule:
        rule.setdefault("days", list(ALL_DAYS))
        rule.setdefault("enabled", True)
    return rule


def _as_bool(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("false", "0", "off", "no", "")
    return bool(value)


class DailyScheduler:
    def __init__(
        self,
        state_dir: Path,
        apply_target: Callable[[str], Dict[str, Any]],
        preset_name: Optional[Callable[[str], str]] = None,
        interval: float = CHECK_INTERVAL_S,
        validate_target: Optional[Callable[[str], str]] = None,
        options: Optional[Callable[[], Dict[str, Any]]] = None,
        clock: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.path = Path(state_dir) / "schedule.json"
        self.apply_target = apply_target
        self.clock = clock or datetime.now
        self.paused = None  # v3.0: optional callable; paused while the scene editor is open
        self.priority: Optional[Callable[[], Optional[str]]] = None
        self.target_warning: Optional[Callable[[Dict[str, Any]], Optional[str]]] = None
        self.preset_name = preset_name or (lambda p: p)
        self.interval = float(interval)
        self.validate_target = validate_target
        self.options = options
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.enabled = False
        self.rules: List[Dict[str, Any]] = [{**r, "days": list(ALL_DAYS)} for r in DEFAULT_RULES]
        self.last_triggered: Optional[Dict[str, Any]] = None
        self._fired: Dict[str, str] = {}
        self._fired_more: Dict[str, List[str]] = {}
        self.skip: Optional[Dict[str, Any]] = None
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
        if isinstance(data, list):
            data = {"enabled": False, "rules": data}
        if not isinstance(data, dict):
            return
        self.enabled = _as_bool(data.get("enabled", False), False)
        source = None
        for key in ("rules", "rows", "slots"):
            if isinstance(data.get(key), (list, dict)):
                source = data[key]
                break
        if source is None:
            timed = {k: v for k, v in data.items() if TIME_RE.match(str(k))}
            if timed:
                source = timed
        if source is not None:
            if isinstance(source, dict):
                items = []
                for k, v in source.items():
                    item = dict(v) if isinstance(v, dict) else {"preset": v}
                    if TIME_RE.match(str(k)):
                        item.setdefault("time", str(k))
                    else:
                        item.setdefault("id", str(k))
                    items.append(item)
                source = items
            rules = []
            seen = set()
            for i, raw in enumerate(source):
                if isinstance(raw, dict) and not raw.get("id"):
                    raw = {**raw, "id": "legacy_%d" % (i + 1)}
                rule = self._clean_rule(raw, strict=False)
                if rule:
                    while rule["id"] in seen:
                        rule["id"] = uuid.uuid4().hex[:8]
                    seen.add(rule["id"])
                    rules.append(rule)
            self.rules = rules
        if isinstance(data.get("last_triggered"), dict):
            self.last_triggered = data["last_triggered"]
        if isinstance(data.get("fired"), dict):
            self._fired = {str(k): str(v) for k, v in data["fired"].items()}
        if isinstance(data.get("fired_occurrences"), dict):
            for k, v in data["fired_occurrences"].items():
                if isinstance(v, list):
                    self._fired_more[str(k)] = [str(x) for x in v][-10:]
        sk = data.get("skip")
        if isinstance(sk, dict) and sk.get("rule_id") and sk.get("at"):
            self.skip = dict(sk)
        if data.get("version") != 3:
            self._save()
        self._expire_skip(self.clock())

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            for r in self.rules:
                migrate_history_rule(r)
            payload = {
                "version": 3,
                "enabled": self.enabled,
                "rules": self.rules,
                "last_triggered": self.last_triggered,
                "fired": self._fired,
                "fired_occurrences": self._fired_more,
                "skip": self.skip,
            }
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except Exception as exc:
            logger.warning("Could not save schedule: %s", exc)

    def _clean_rule(self, raw: Any, strict: bool = True, keep_existing: bool = True) -> Optional[Dict[str, Any]]:
        if not isinstance(raw, dict):
            if strict:
                raise ValueError("Each schedule rule must be an object")
            return None
        try:
            t = normalize_time(raw.get("time", raw.get("at")))
        except ValueError:
            if strict:
                raise
            return None
        preset = str(raw.get("preset") or raw.get("target") or raw.get("scene") or "").strip()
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
                # Keep a stored rule whose saved look was deleted.
        rid = str(raw.get("id") or "").strip()[:40] or uuid.uuid4().hex[:8]
        label = str(raw.get("label") or "").strip()[:40]
        previous = None
        if strict and keep_existing:
            previous = next((r for r in self.rules if r["id"] == rid), None)
        day_value = raw.get("days", raw.get("weekdays"))
        if day_value is None and previous is not None:
            # Older API clients that omit days must not reset an existing row.
            day_value = previous.get("days")
        try:
            days = list(ALL_DAYS) if day_value is None else normalize_days(day_value)
        except ValueError:
            if strict:
                raise
            days = []
        enabled = raw.get("enabled", previous.get("enabled", True) if previous is not None else True)
        result: Dict[str, Any] = {
            "id": rid,
            "time": t,
            "preset": preset[:80],
            "label": self.preset_name(preset) if (not label or label.startswith(("scene:", "preset:", "saved:", "theme:", "quick:"))) else label,
            "enabled": _as_bool(enabled, True),
            "days": days,
        }
        fallback = raw.get("fallback_from")
        if fallback is None and previous is not None:
            fallback = previous.get("fallback_from")
        if fallback and preset == "favorite":
            result["fallback_from"] = str(fallback)[:40]
        return result

    # ------------------------------------------------------------- queries
    def _warning(self, rule: Dict[str, Any]) -> Optional[str]:
        if self.target_warning is not None:
            try:
                return self.target_warning(rule)
            except Exception as exc:
                logger.warning("Could not check schedule target: %s", exc)
        return None

    def _display_name(self, rule: Dict[str, Any]) -> str:
        preset = str(rule["preset"])
        name = self.preset_name(preset)
        if preset == "favorite" and rule.get("fallback_from"):
            return "Favorite"
        if self._warning(rule) and not preset.lower().startswith("detached:"):
            return "Favorite"
        if preset == "favorite":
            return "Favorite"
        # Use the current name for scenes and saved looks so renames are reflected.
        if preset.lower().startswith(("scene:", "preset:", "saved:")):
            return name
        label = rule.get("label") or name
        return name if label.startswith(("preset:", "saved:")) else label

    @staticmethod
    def _key(rid: str, at: str) -> str:
        return str(rid) + "@" + at

    def _expire_skip(self, now: datetime) -> None:
        if not self.skip:
            return
        try:
            at = datetime.strptime(str(self.skip["at"]), "%Y-%m-%d %H:%M")
            rid = str(self.skip["rule_id"])
            rule = next((r for r in self.rules if r["id"] == rid), None)
            expired = now >= at + timedelta(minutes=1)
            if rule is None or rule["time"] != at.strftime("%H:%M") or at.weekday() not in rule.get("days", ALL_DAYS):
                expired = True
        except (KeyError, ValueError, TypeError):
            expired = True
        if expired:
            self.skip = None
            self._save()

    def _is_skipped(self, rid: str, slot: str) -> bool:
        return bool(self.skip and self.skip.get("key") == self._key(rid, slot))

    def _was_fired(self, rid: str, slot: str) -> bool:
        return self._fired.get(rid) == slot or slot in self._fired_more.get(rid, [])

    def _mark_fired(self, rid: str, slot: str) -> None:
        self._fired[rid] = slot
        items = [x for x in self._fired_more.get(rid, []) if x != slot]
        self._fired_more[rid] = (items + [slot])[-10:]

    @staticmethod
    def _day(when: datetime, now: datetime) -> str:
        offset = (when.date() - now.date()).days
        return "today" if offset == 0 else "tomorrow" if offset == 1 else DAY_NAMES[when.weekday()]

    def _next_run(self, now: datetime, exclude_skipped: bool = True,
                  allow_current: bool = False) -> Optional[Dict[str, Any]]:
        best = None
        current = now.replace(second=0, microsecond=0)
        for rule in self.rules:
            if not rule.get("enabled", True):
                continue
            days = rule.get("days", ALL_DAYS)
            if not days:
                continue
            mins = _minutes(rule["time"])
            for offset in range(15):
                candidate = (now + timedelta(days=offset)).replace(
                    hour=mins // 60, minute=mins % 60, second=0, microsecond=0)
                if candidate.weekday() not in days or candidate < current:
                    continue
                slot = candidate.strftime("%Y-%m-%d %H:%M")
                if candidate == current and (not allow_current or self._was_fired(rule["id"], slot)):
                    continue
                if exclude_skipped and self._is_skipped(rule["id"], slot):
                    continue
                if best is None or candidate < best[0]:
                    best = (candidate, rule)
                break
        if best is None:
            return None
        when, rule = best
        day = self._day(when, now)
        name = self.preset_name(rule["preset"])
        label = self._display_name(rule)
        slot = when.strftime("%Y-%m-%d %H:%M")
        description = "%s at %s %s" % (label, friendly_time(rule["time"]), day)
        return {
            "rule_id": rule["id"],
            "time": rule["time"],
            "date": when.strftime("%Y-%m-%d"),
            "days": list(rule.get("days", ALL_DAYS)),
            "preset": rule["preset"],
            "preset_name": name,
            "label": label,
            "at": when.isoformat(timespec="minutes"),
            "key": self._key(rule["id"], slot),
            "in_minutes": int((when - now).total_seconds() // 60),
            "day": day,
            "description": description,
            "text": "Next: " + description,
            "human": "%s at %s \u2192 %s" % (day[0].upper() + day[1:], friendly_time(rule["time"]), label),
        }

    def _pause_reason(self) -> Optional[str]:
        try:
            if self.paused is not None and self.paused():
                return "Custom Scene Editor"
        except Exception:
            pass
        try:
            if self.priority is not None:
                return self.priority()
        except Exception:
            pass
        return None

    def status(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        now = now or self.clock()
        with self._lock:
            self._expire_skip(now)
            rules = []
            for r in self.rules:
                days = list(r.get("days", ALL_DAYS))
                warnings = []
                if not days:
                    warnings.append("Pick at least one day")
                warning = self._warning(r)
                if warning:
                    warnings.append(warning)
                rules.append({
                    **r, "days": days, "enabled": bool(r.get("enabled", True)),
                    "preset_name": self.preset_name(r["preset"]),
                    "time_friendly": friendly_time(r["time"]),
                    "days_text": days_text(days),
                    "warnings": warnings,
                    "warning": "; ".join(warnings) if warnings else None,
                    "target_warning": warning,
                })
            nxt = self._next_run(now)
            skipped = None
            if self.skip:
                skipped = dict(self.skip)
                at = datetime.strptime(skipped["at"], "%Y-%m-%d %H:%M")
                rule = next((r for r in self.rules if r["id"] == skipped["rule_id"]), None)
                label = self._display_name(rule) if rule else skipped.get("label", "")
                skipped["label"] = label
                skipped["text"] = "Skipping %s at %s %s" % (label, friendly_time(at.strftime("%H:%M")), self._day(at, now))
            if not self.enabled:
                next_text = "Schedule is off"
                summary = "Schedule is off \u2014 turn on to switch scenes automatically"
            elif nxt:
                next_text = "Next: " + nxt["human"]
                summary = nxt["text"]
            else:
                next_text = "No schedule times are turned on"
                summary = "Nothing scheduled"
            pause = self._pause_reason()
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
                        "days": r["days"],
                        "days_text": r["days_text"],
                        "warnings": r["warnings"],
                        "text": "At %s \u2192 %s" % (r["time_friendly"], r["preset_name"]),
                    }
                    for r in rules
                ],
                "next_run": nxt,
                "next": {**(nxt if self.enabled and nxt else {}), "text": summary,
                         "enabled": self.enabled, "paused_by": pause},
                "next_text": next_text,
                "summary": summary,
                "skip": skipped,
                "paused_by": pause,
                "schema_version": 3,
                "last_triggered": dict(self.last_triggered) if self.last_triggered else None,
                "running": bool(self._thread and self._thread.is_alive()),
                "local_time": now.strftime("%Y-%m-%d %H:%M"),
                "check_interval_s": self.interval,
            }
            if self.options is not None:
                try:
                    for k, v in self.options().items():
                        if k not in out or k in ("quick_presets", "saved_looks", "scenes", "themes"):
                            out[k] = v
                except Exception as exc:
                    logger.warning("Could not list schedule options: %s", exc)
            return out

    # ------------------------------------------------------------- skipping
    def skip_next(self, expected_key: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            now = self.clock()
            self._expire_skip(now)
            if not self.enabled:
                raise ValueError("Turn on the schedule before skipping a time")
            if self.skip:
                return self.status(now)  # only one pending skip; repeated clicks are harmless
            nxt = self._next_run(now)
            if nxt is None:
                raise ValueError("Nothing scheduled to skip")
            if expected_key and expected_key != nxt["key"]:
                # The UI may have displayed a future event just as another minute began.
                raise ValueError("The schedule changed. Check the next time and try again.")
            at = nxt["at"].replace("T", " ")
            self.skip = {
                "key": self._key(nxt["rule_id"], at),
                "rule_id": nxt["rule_id"],
                "date": nxt["date"],
                "time": nxt["time"],
                "at": at,
                "label": nxt["label"],
            }
            self._save()
        return self.status()

    def unskip(self) -> Dict[str, Any]:
        with self._lock:
            self.skip = None
            self._save()
        return self.status()

    def preview(self, rules: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Calculate next-up text for unsaved UI edits without saving or changing the lights."""
        with self._lock:
            cleaned = []
            existing = {r["id"]: r for r in self.rules}
            seen = set()
            for i, raw in enumerate(rules):
                if not isinstance(raw, dict):
                    continue
                try:
                    item = dict(raw)
                    item["time"] = normalize_time(item.get("time"))
                    preset = str(item.get("preset") or item.get("target") or "").strip()
                    if not preset:
                        continue
                    old = existing.get(str(item.get("id") or ""))
                    rid = str(item.get("id") or "draft_%d" % i)
                    while rid in seen:
                        rid += "_"
                    seen.add(rid)
                    day_value = item.get("days")
                    clean = {
                        "id": rid, "time": item["time"], "preset": preset,
                        "label": self.preset_name(preset),
                        "enabled": _as_bool(item.get("enabled", True), True),
                        "days": list(ALL_DAYS) if day_value is None else normalize_days(day_value),
                    }
                    if old and old.get("preset") == preset:
                        clean["label"] = old.get("label") or clean["label"]
                        if old.get("fallback_from"):
                            clean["fallback_from"] = old["fallback_from"]
                    cleaned.append(clean)
                except ValueError:
                    continue
            saved = (self.rules, self.skip)
            try:
                self._save = lambda: None  # type: ignore[method-assign]
                self.rules = cleaned
                return self.status()
            finally:
                self.rules = saved[0]
                self.skip = saved[1]
                del self._save

    # ------------------------------------------------------------- updates
    def update(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            if payload.get("enabled") is not None:
                self.enabled = bool(payload["enabled"])
            if payload.get("rules") is None:
                alias = payload.get("rows") if payload.get("rows") is not None else payload.get("slots")
                if alias is not None:
                    payload = dict(payload)
                    payload["rules"] = [
                        ({**r, "preset": r.get("preset") or r.get("target") or r.get("scene")} if isinstance(r, dict) else r)
                        for r in (alias if isinstance(alias, list) else [alias])
                    ]
            if payload.get("rules") is not None:
                if not isinstance(payload["rules"], list):
                    raise ValueError("rules must be a list")
                new_rules = []
                seen = set()
                for raw in payload["rules"]:
                    rule = self._clean_rule(raw, strict=True)
                    if rule["id"] in seen:
                        while rule["id"] in seen:
                            rule["id"] = uuid.uuid4().hex[:8]
                        duplicate = True
                    seen.add(rule["id"])
                    new_rules.append(rule)
                self.rules = new_rules
            if payload.get("add"):
                rule = self._clean_rule(payload["add"], strict=True, keep_existing=False)
                while any(r["id"] == rule["id"] for r in self.rules):
                    rule["id"] = uuid.uuid4().hex[:8]
                self.rules.append(rule)
            if payload.get("update"):
                upd = payload["update"]
                if not isinstance(upd, dict) or not upd.get("id"):
                    raise ValueError("update needs a rule id")
                for i, r in enumerate(self.rules):
                    if r["id"] == str(upd["id"]):
                        merged = {**r, **{k: v for k, v in upd.items() if v is not None}}
                        if "preset" not in upd and (upd.get("target") or upd.get("scene")):
                            merged["preset"] = upd.get("target") or upd.get("scene")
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
            self._expire_skip(self.clock())
            self._save()
        return self.status()

    # ------------------------------------------------------------- triggering
    def check(self, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        # Fire any due rule once. Returns the list of triggered entries.
        now = now or self.clock()
        pause = self._pause_reason()
        due: List[Dict[str, Any]] = []
        with self._lock:
            self._expire_skip(now)
            if not self.enabled or pause:
                return []
            now_min = now.hour * 60 + now.minute
            changed = False
            for rule in self.rules:
                if not rule.get("enabled", True):
                    continue
                if now.weekday() not in rule.get("days", ALL_DAYS):
                    continue
                delta = (now_min - _minutes(rule["time"])) % (24 * 60)
                if delta > CATCH_UP_MINUTES:
                    continue
                slot_key = now.strftime("%Y-%m-%d ") + rule["time"]
                if self._was_fired(rule["id"], slot_key):
                    continue
                self._mark_fired(rule["id"], slot_key)
                changed = True
                if self._is_skipped(rule["id"], slot_key):
                    logger.info("Daily Schedule: skipped %s -> %s", rule["time"], rule["preset"])
                    self.skip = None
                    continue
                due.append(dict(rule))
            if changed:
                self._save()
        fired = []
        for rule in due:
            # Recheck in case a higher-priority mode started in the meantime.
            if self._pause_reason():
                break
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
