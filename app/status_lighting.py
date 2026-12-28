"""Lighter v2.8: Event-Reactive Status Lighting (local-only, zero cloud).

Watches two local events and briefly lights the keyboard/PC RGB in a bright,
cohesive way, then hands back to the active look with a smooth blend:

* syswatch_alert - SysWatch Live Watch / alert. Polls SysWatch's local API
  (http://127.0.0.1:8750/api/status -> latest_alert) and falls back to
  the SysWatch latest-alert.json file. Deduplicated by
  alert id / timestamp so each new alert fires once. Bright crimson-and-amber pulse.
* hub_sync - Master Hub GitHub sync success. Polls the Hub's local API
  (http://127.0.0.1:8090/api/git-status) plus, as a read-only local hint, the
  .git/FETCH_HEAD modification times of the Hub's repos (a sync contacts GitHub
  and refreshes them). Also accepts instant pushes on the localhost-only trigger
  endpoint. Bright emerald-green confirmation flash.

Only 127.0.0.1 is ever contacted, with a strict socket timeout. Per-event
On/Off toggles persist to state/status_lighting.json.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.request
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

log = logging.getLogger("lighter")

POLL_INTERVAL_S = 4.5
HTTP_TIMEOUT_S = 0.8
COALESCE_S = 6.0  # a poll that notices the same sync just pushed via trigger is ignored
RECENT_MAX = 20

SYSWATCH_BASE = os.environ.get("LIGHTER_SYSWATCH_URL", "http://127.0.0.1:8750").rstrip("/")
HUB_BASE = os.environ.get("LIGHTER_HUB_URL", "http://127.0.0.1:8090").rstrip("/")
SYSWATCH_ALERT_FILE = Path(
    os.environ.get("SYSWATCH_ALERT_FILE", "C:\\Users\\donta\\AI-Apps\\syswatch\\state\\latest-alert.json")
)
HUB_REPOS_DIR = Path(os.environ.get("LIGHTER_HUB_REPOS_DIR", "C:\\Users\\donta\\AI-Apps"))

EVENTS: Dict[str, Dict[str, Any]] = {
    "syswatch_alert": {
        "label": "SysWatch Live Watch Alert",
        "description": "When SysWatch spots a problem, your lights pulse bright crimson and amber, then go back to your look.",
        "effect": "crimson_amber_pulse",
        "duration_s": 3.5,
    },
    "hub_sync": {
        "label": "Master Hub GitHub Sync",
        "description": "When Master Hub finishes syncing with GitHub, your lights flash bright emerald green, then go back to your look.",
        "effect": "emerald_flash",
        "duration_s": 2.5,
    },
}

_ALERT_SEVERITIES = ("critical", "error", "warning")


def _local_only(url: str) -> bool:
    return url.startswith("http://127.0.0.1:")


def _get_json(url: str, timeout: float = HTTP_TIMEOUT_S) -> Optional[Any]:
    """GET a localhost JSON endpoint. Returns None on any failure (never raises)."""
    if not _local_only(url):
        return None
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            raw = resp.read(4_000_000)
        return json.loads(raw.decode("utf-8-sig") or "null")
    except Exception:
        return None


def _read_json_file(path: Path) -> Optional[Any]:
    try:
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8-sig") or "null")
    except Exception:
        return None  # mid-write or unreadable; retry next poll


def _alert_key(alert: Dict[str, Any]) -> Optional[str]:
    for k in ("alert_id", "id"):
        if alert.get(k) not in (None, ""):
            return "id:" + str(alert.get(k))
    for k in ("timestamp", "time", "created_at", "epoch"):
        if alert.get(k) not in (None, ""):
            return "ts:" + str(alert.get(k))
    return None


def _alert_detail(alert: Dict[str, Any]) -> str:
    parts = [str(alert.get(k)).strip() for k in ("title", "detail", "message", "action") if alert.get(k)]
    sev = str(alert.get("severity", alert.get("level", "")) or "").strip()
    return (" - ".join(parts)[:240]) or ("SysWatch " + sev + " alert").strip()


def _now_label(epoch: Optional[float] = None) -> str:
    return time.strftime("%I:%M:%S %p", time.localtime(epoch if epoch is not None else time.time())).lstrip("0")


class StatusLightingManager:
    def __init__(self, state_dir: Path, engine: Any, poll_interval: float = POLL_INTERVAL_S) -> None:
        self.state_dir = Path(state_dir)
        self.path = self.state_dir / "status_lighting.json"
        self.engine = engine
        self.poll_interval = float(poll_interval)
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._enabled: Dict[str, bool] = {k: True for k in EVENTS}
        self._master_enabled = True
        self._stats: Dict[str, Dict[str, Any]] = {
            k: {"last_triggered": None, "last_triggered_epoch": None, "trigger_count": 0,
                "reachable": False, "source": None, "last_detail": None}
            for k in EVENTS
        }
        self._recent: Deque[Dict[str, Any]] = deque(maxlen=RECENT_MAX)
        self._sw_seen: Optional[set] = None  # None until baseline
        self._hub_repo_state: Optional[Dict[str, Tuple[Any, ...]]] = None
        self._hub_fetch_mtimes: Optional[Dict[str, float]] = None
        self._hub_explicit: Optional[str] = None
        self._hub_baselined = False
        self._load()

    # ------------------------------------------------------------------ persistence
    def _load(self) -> None:
        data = _read_json_file(self.path)
        if not isinstance(data, dict):
            return
        if isinstance(data.get("enabled"), bool):
            self._master_enabled = bool(data["enabled"])
        ev = data.get("events")
        if isinstance(ev, dict):
            for k in EVENTS:
                v = ev.get(k)
                if isinstance(v, dict) and isinstance(v.get("enabled"), bool):
                    self._enabled[k] = bool(v["enabled"])
                elif isinstance(v, bool):
                    self._enabled[k] = v
        stats = data.get("stats")
        if isinstance(stats, dict):
            for k in EVENTS:
                s = stats.get(k)
                if isinstance(s, dict):
                    self._stats[k]["last_triggered"] = s.get("last_triggered")
                    self._stats[k]["last_triggered_epoch"] = s.get("last_triggered_epoch")
                    try:
                        self._stats[k]["trigger_count"] = int(s.get("trigger_count") or 0)
                    except Exception:
                        pass
        recent = data.get("recent_events")
        if isinstance(recent, list):
            for r in recent[-RECENT_MAX:]:
                if isinstance(r, dict):
                    self._recent.append(r)

    def _save(self) -> None:
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            payload = {
                "enabled": self._master_enabled,
                "events": {k: {"enabled": self._enabled[k]} for k in EVENTS},
                "stats": {
                    k: {
                        "last_triggered": self._stats[k]["last_triggered"],
                        "last_triggered_epoch": self._stats[k]["last_triggered_epoch"],
                        "trigger_count": self._stats[k]["trigger_count"],
                    }
                    for k in EVENTS
                },
                "recent_events": list(self._recent),
            }
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception as exc:
            log.warning("Status lighting: could not save settings: %s", exc)

    # ------------------------------------------------------------------ settings
    def is_event_enabled(self, event: str) -> bool:
        with self._lock:
            return bool(self._master_enabled and self._enabled.get(event, False))

    def update(self, body: Dict[str, Any]) -> Dict[str, Any]:
        """Accepts {enabled}, {events: {name: bool|{enabled: bool}}}, or {name: bool}."""
        body = body if isinstance(body, dict) else {}
        with self._lock:
            if isinstance(body.get("enabled"), bool):
                self._master_enabled = bool(body["enabled"])
            candidates: Dict[str, Any] = {}
            if isinstance(body.get("events"), dict):
                candidates.update(body["events"])
            for k in EVENTS:
                if k in body:
                    candidates[k] = body[k]
            for k, v in candidates.items():
                if k not in EVENTS:
                    continue
                if isinstance(v, dict):
                    v = v.get("enabled")
                if isinstance(v, bool):
                    self._enabled[k] = v
            self._save()
        return self.snapshot()

    # ------------------------------------------------------------------ firing
    def fire(self, event: str, detail: str = "", source: str = "manual", test: bool = False) -> Dict[str, Any]:
        if event not in EVENTS:
            return {"ok": False, "error": "unknown_event", "event": event, "known_events": list(EVENTS)}
        spec = EVENTS[event]
        if not test and not self.is_event_enabled(event):
            with self._lock:
                self._recent.append({
                    "event": event, "detail": str(detail or "")[:240], "source": source,
                    "epoch": time.time(), "time": _now_label(), "result": "skipped_disabled",
                })
                self._save()
            return {"ok": True, "event": event, "fired": False, "reason": "disabled", "enabled": False}
        before: Dict[str, Any] = {}
        try:
            before = self.engine.get_state()
        except Exception:
            pass
        result = "played"
        try:
            result = self.engine.trigger_status_effect(spec["effect"], float(spec["duration_s"]))
        except Exception as exc:
            log.warning("Status lighting: effect failed: %s", exc)
            result = "error"
        now = time.time()
        with self._lock:
            st = self._stats[event]
            if not test:
                st["trigger_count"] = int(st.get("trigger_count") or 0) + 1
            st["last_triggered"] = _now_label(now)
            st["last_triggered_epoch"] = now
            st["last_detail"] = str(detail or "")[:240]
            self._recent.append({
                "event": event, "detail": str(detail or "")[:240], "source": source,
                "epoch": now, "time": _now_label(now), "result": "test" if test else result,
            })
            self._save()
        log.info("Status lighting: %s %s (%s) -> %s", event, "test" if test else "triggered", source, result)
        return {
            "ok": True,
            "event": event,
            "fired": result != "error",
            "result": result,
            "test": bool(test),
            "effect": spec["effect"],
            "duration_s": spec["duration_s"],
            "restores_to": {"mode": before.get("mode"), "theme_id": before.get("theme_id"),
                            "style": before.get("style"), "brightness": before.get("brightness")},
        }

    # ------------------------------------------------------------------ snapshot
    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            events = {}
            for k, spec in EVENTS.items():
                st = self._stats[k]
                en = bool(self._master_enabled and self._enabled[k])
                if not en:
                    status = "Off"
                elif st.get("last_triggered"):
                    status = "Last triggered " + str(st["last_triggered"])
                elif st.get("reachable"):
                    status = "Ready"
                else:
                    status = "Waiting for local service"
                events[k] = {
                    "enabled": en,
                    "label": spec["label"],
                    "description": spec["description"],
                    "source": st.get("source"),
                    "reachable": bool(st.get("reachable")),
                    "last_triggered": st.get("last_triggered"),
                    "last_triggered_epoch": st.get("last_triggered_epoch"),
                    "trigger_count": int(st.get("trigger_count") or 0),
                    "last_detail": st.get("last_detail"),
                    "status": status,
                    "effect": spec["effect"],
                    "duration_s": spec["duration_s"],
                }
            active = None
            try:
                active = self.engine.status_effect_state()
            except Exception:
                active = None
            return {
                "enabled": bool(self._master_enabled),
                "running": bool(self._thread and self._thread.is_alive()),
                "local_only": True,
                "poll_interval_s": self.poll_interval,
                "events": events,
                "recent_events": list(self._recent)[::-1],
                "active_effect": active,
                "settings_path": str(self.path),
            }

    # ------------------------------------------------------------------ polling
    def poll_syswatch(self) -> Optional[Dict[str, Any]]:
        """Check SysWatch once. Returns the new alert dict if a new alert was seen."""
        alert: Optional[Dict[str, Any]] = None
        source = None
        reachable = False
        data = _get_json(SYSWATCH_BASE + "/api/status")
        if isinstance(data, dict):
            reachable = True
            la = data.get("latest_alert")
            if not isinstance(la, dict) and isinstance(data.get("status"), dict):
                la = data["status"].get("latest_alert")
            if isinstance(la, dict) and la:
                alert = la
                source = "syswatch-api"
        if alert is None:
            fa = _read_json_file(SYSWATCH_ALERT_FILE)
            if isinstance(fa, dict) and fa:
                alert = fa
                source = "syswatch-file"
                reachable = True
            elif SYSWATCH_ALERT_FILE.exists():
                reachable = True
        with self._lock:
            self._stats["syswatch_alert"]["reachable"] = reachable
            if source:
                self._stats["syswatch_alert"]["source"] = source
            elif not self._stats["syswatch_alert"].get("source"):
                self._stats["syswatch_alert"]["source"] = "syswatch-api"
        if alert is None:
            if self._sw_seen is None and reachable:
                self._sw_seen = set()
            return None
        key = _alert_key(alert)
        if key is None:
            return None
        with self._lock:
            if self._sw_seen is None:
                # Baseline: never flash an alert that already existed before Lighter started.
                self._sw_seen = {key}
                return None
            if key in self._sw_seen:
                return None
            self._sw_seen.add(key)
            if len(self._sw_seen) > 200:
                self._sw_seen = set(list(self._sw_seen)[-100:]) | {key}
        sev = str(alert.get("severity", alert.get("level", "")) or "").strip().lower()
        tags = json.dumps({k: alert.get(k) for k in ("category", "source", "type", "kind", "rule")}).lower()
        if sev and sev not in _ALERT_SEVERITIES and "rule" not in tags:
            return None
        return {"key": key, "detail": _alert_detail(alert), "source": source or "syswatch"}

    def baseline_syswatch_file(self, alert: Dict[str, Any]) -> None:
        """Legacy watcher baseline: remember the alert that existed at startup without flashing."""
        key = _alert_key(alert) if isinstance(alert, dict) else None
        with self._lock:
            if self._sw_seen is None:
                self._sw_seen = set()
            if key:
                self._sw_seen.add(key)

    def note_syswatch_alert(self, alert: Dict[str, Any], source: str = "syswatch-file") -> bool:
        """Called by the legacy 2-second file watcher so both watchers share one dedupe set."""
        if not isinstance(alert, dict):
            return False
        key = _alert_key(alert)
        if key is None:
            return False
        with self._lock:
            if self._sw_seen is None:
                self._sw_seen = set()
            if key in self._sw_seen:
                return False
            self._sw_seen.add(key)
        self.fire("syswatch_alert", detail=_alert_detail(alert), source=source)
        return True

    def _hub_fetch_snapshot(self) -> Dict[str, float]:
        out: Dict[str, float] = {}
        try:
            root = HUB_REPOS_DIR
            if not root.exists():
                return out
            cands = [root] + [p for p in root.iterdir() if p.is_dir()]
            for repo in cands:
                fh = repo / ".git" / "FETCH_HEAD"
                try:
                    if fh.is_file():
                        out[repo.name] = fh.stat().st_mtime
                except Exception:
                    pass
        except Exception:
            pass
        return out

    def poll_hub(self) -> Optional[Dict[str, Any]]:
        data = _get_json(HUB_BASE + "/api/git-status")
        reachable = isinstance(data, dict)
        if not reachable:
            reachable = isinstance(_get_json(HUB_BASE + "/api/status"), dict)
            data = None
        with self._lock:
            self._stats["hub_sync"]["reachable"] = reachable
            if reachable or not self._stats["hub_sync"].get("source"):
                self._stats["hub_sync"]["source"] = "hub-api"
        if not reachable:
            return None

        repo_state: Dict[str, Tuple[Any, ...]] = {}
        explicit: Optional[str] = None
        if isinstance(data, dict):
            for r in data.get("repos") or []:
                if isinstance(r, dict):
                    name = str(r.get("name") or r.get("path") or "")
                    repo_state[name] = (r.get("status"), r.get("ahead"), r.get("behind"), r.get("uncommitted"))
            for k in ("last_sync", "lastSync", "last_sync_at", "last_git_sync"):
                v = data.get(k)
                if isinstance(v, dict):
                    v = v.get("timestamp") or v.get("id") or v.get("commit") or v.get("time")
                if v not in (None, ""):
                    explicit = "explicit:" + str(v)
                    break

        fetch = self._hub_fetch_snapshot()
        if not self._hub_baselined:
            # Baseline on first successful contact: never fire for syncs that happened before startup.
            self._hub_repo_state = repo_state
            self._hub_fetch_mtimes = fetch
            self._hub_explicit = explicit
            self._hub_baselined = True
            return None

        reasons: List[str] = []
        prev = self._hub_repo_state or {}
        for name, cur in repo_state.items():
            old = prev.get(name)
            if old is None:
                continue
            was_synced = str(old[0] or "").lower() == "synced"
            now_synced = str(cur[0] or "").lower() == "synced"
            if now_synced and not was_synced:
                reasons.append(name + " synced")
                continue
            try:
                if old[1] is not None and cur[1] is not None and int(old[1]) > 0 and int(cur[1]) == 0:
                    reasons.append(name + " pushed")
                    continue
            except Exception:
                pass
            try:
                if old[2] is not None and cur[2] is not None and int(cur[2]) < int(old[2]):
                    reasons.append(name + " pulled")
                    continue
            except Exception:
                pass
            try:
                if old[3] is not None and cur[3] is not None and int(old[3]) > 0 and int(cur[3]) == 0 and now_synced:
                    reasons.append(name + " saved to GitHub")
            except Exception:
                pass
        if repo_state:
            self._hub_repo_state = repo_state

        prev_fetch = self._hub_fetch_mtimes or {}
        fetched = [n for n, m in fetch.items() if n in prev_fetch and m > prev_fetch[n] + 0.5]
        if fetch:
            merged = dict(prev_fetch)
            merged.update(fetch)
            self._hub_fetch_mtimes = merged
        if fetched:
            reasons.append("GitHub contacted for " + ", ".join(sorted(fetched))[:160])

        if explicit is not None and self._hub_explicit is not None and explicit != self._hub_explicit:
            reasons.append("Hub reported a sync")
        if explicit is not None:
            self._hub_explicit = explicit

        if not reasons:
            return None
        errored = [n for n, cur in repo_state.items()
                   if "error" in str(cur[0] or "").lower() or "conflict" in str(cur[0] or "").lower()]
        if errored:
            return None
        return {"detail": "Master Hub GitHub sync: " + "; ".join(reasons)[:220], "source": "hub-api"}

    def poll_once(self) -> List[str]:
        fired: List[str] = []
        try:
            sw = self.poll_syswatch()
            if sw:
                res = self.fire("syswatch_alert", detail=sw["detail"], source=sw["source"])
                if res.get("fired"):
                    fired.append("syswatch_alert")
        except Exception as exc:
            log.debug("Status lighting syswatch poll error: %s", exc)
        try:
            hub = self.poll_hub()
            if hub:
                with self._lock:
                    recent = list(self._recent)
                pushed_recently = any(
                    r.get("event") == "hub_sync" and r.get("source") == "trigger"
                    and (time.time() - float(r.get("epoch") or 0)) < COALESCE_S
                    for r in recent
                )
                if not pushed_recently:
                    res = self.fire("hub_sync", detail=hub["detail"], source=hub["source"])
                    if res.get("fired"):
                        fired.append("hub_sync")
        except Exception as exc:
            log.debug("Status lighting hub poll error: %s", exc)
        return fired

    def _loop(self) -> None:
        self._stop.wait(1.0)
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception:
                pass
            self._stop.wait(self.poll_interval)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="LighterStatusLighting", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t and t.is_alive():
            t.join(timeout=2.0)
