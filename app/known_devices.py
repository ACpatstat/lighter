"""Lighter v3.1: read-only tracking of known RGB devices and missing-device help."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from . import usb_watcher

log = logging.getLogger("lighter.known_devices")

LG_ID = "lg-27gn950-b"
LG_NAME = "LG 27GN950-B Monitor"
LG_VID_PID = "043E:9A8A"
_USB_RE = re.compile(r"VID[_:]?([0-9A-F]{4})[&_\-]PID[_:]?([0-9A-F]{4})", re.I)
_LG_RE = re.compile(r"27GN950|043E:9A8A|VID_043E&PID_9A8A", re.I)
_LOG_TIME = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")


def extract_vid_pid(*values: Any) -> Optional[str]:
    for value in values:
        s = str(value or "")
        if re.fullmatch(r"[0-9A-Fa-f]{4}:[0-9A-Fa-f]{4}", s):
            return s.upper()
        m = _USB_RE.search(s)
        if m:
            return (m.group(1) + ":" + m.group(2)).upper()
    return None


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def parse_time(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.astimezone()
        return d
    except Exception:
        return None


def central(d: datetime) -> datetime:
    try:
        from zoneinfo import ZoneInfo
        return d.astimezone(ZoneInfo("America/Chicago"))
    except Exception:
        # Windows Python may not ship the IANA time-zone database.
        u = d.astimezone(timezone.utc)
        march = datetime(u.year, 3, 8, 8, tzinfo=timezone.utc)
        start = march + timedelta(days=(6 - march.weekday()) % 7)
        nov = datetime(u.year, 11, 1, 7, tzinfo=timezone.utc)
        end = nov + timedelta(days=(6 - nov.weekday()) % 7)
        return u.astimezone(timezone(timedelta(hours=-5 if start <= u < end else -6)))


def describe_last_seen(value: Any, now: float) -> str:
    d = parse_time(value)
    if d is None:
        return "Last seen: time unknown"
    secs = max(0, int(now - d.timestamp()))
    if secs < 60:
        rel = "just now"
    else:
        for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
            if secs >= size:
                n = secs // size
                rel = "%d %s%s ago" % (n, unit, "" if n == 1 else "s")
                break
    c = central(d)
    hour = c.hour % 12 or 12
    local = "%s %d, %d:%02d %s CT" % (c.strftime("%b"), c.day, hour, c.minute, "AM" if c.hour < 12 else "PM")
    return "Last seen %s (%s)" % (rel, local)


def _identity(name: str, vid_pid: Optional[str]) -> str:
    if vid_pid == LG_VID_PID or "27GN950" in name.upper():
        return LG_ID
    return "dev-" + hashlib.sha1(name.strip().lower().encode("utf-8")).hexdigest()[:10]


class KnownDeviceTracker:
    def __init__(
        self,
        state_dir: Path,
        recovery_log: Any,
        get_inventory: Callable[[], Dict[str, Any]],
        *,
        rescan: Optional[Callable[[], Dict[str, Any]]] = None,
        project_root: Optional[Path] = None,
        usb_snapshot: Optional[Callable[[], Iterable[str]]] = None,
        debounce_seconds: float = 6.0,
        poll_interval: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.path = Path(state_dir) / "known_devices.json"
        self.recovery_log = recovery_log
        self.get_inventory = get_inventory
        self.rescan = rescan
        self.project_root = Path(project_root) if project_root else Path(state_dir).parent
        self.usb_snapshot = usb_snapshot
        self.debounce_seconds = float(debounce_seconds)
        self.poll_interval = float(poll_interval)
        self.clock = clock
        self.wall_clock = wall_clock
        self._lock = threading.RLock()
        self._check_lock = threading.Lock()
        self._devices: Dict[str, Dict[str, Any]] = {}
        self._pending: Dict[str, float] = {}
        self._loaded = False
        self._last_save = 0.0
        self._dirty = False
        self._usb: Optional[set] = None
        self._last_check: Optional[str] = None
        self._connected = False
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.last_error: Optional[str] = None

    # ------------------------------------------------------------ persistence
    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "devices": list(self._devices.values())}
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)
        self._last_save = self.clock()
        self._dirty = False

    def _historical_lg(self) -> Optional[str]:
        found: List[datetime] = []
        now = self.wall_clock()
        try:
            rows = self.recovery_log.read_all()
        except Exception:
            rows = []
        for row in rows:
            text = " ".join(str(row.get(k) or "") for k in ("device", "vid_pid", "name", "detail"))
            if _LG_RE.search(text):
                d = parse_time(row.get("last_seen") if row.get("event") == "device_missing" else row.get("timestamp"))
                if d:
                    found.append(d)
        logs = [self.project_root / "lighter.log"] + sorted(self.project_root.glob("lighter.log.*"))
        for p in logs:
            try:
                if not p.is_file():
                    continue
                with p.open("r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if not _LG_RE.search(line):
                            continue
                        # Our own transition messages mention devices even after they disappear.
                        if "lighter.known_devices" in line or "uvicorn.access" in line:
                            continue
                        m = _LOG_TIME.match(line)
                        if m:
                            d = parse_time(m.group(1))
                            if d:
                                found.append(d)
            except OSError:
                continue
        found = [d for d in found if d.timestamp() <= now + 60]
        if not found:
            return None
        return max(found, key=lambda d: d.timestamp()).astimezone().isoformat(timespec="seconds")

    def _load(self) -> None:
        if self._loaded:
            return
        seeded = False
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8-sig"))
                items = data.get("devices", []) if isinstance(data, dict) else data
                for it in items or []:
                    if isinstance(it, dict) and it.get("id") and it.get("name"):
                        self._devices[str(it["id"])] = dict(it)
            except Exception as exc:
                # Preserve an unreadable file for recovery before rebuilding it.
                backup = self.path.with_name("known_devices.corrupt-%d.json" % int(self.wall_clock()))
                try:
                    self.path.replace(backup)
                except OSError:
                    pass
                log.warning("Could not read known devices: %s", exc)
                seeded = True
        else:
            seeded = True
        if seeded:
            seen = self._historical_lg()
            if seen:
                self._devices[LG_ID] = {
                    "id": LG_ID, "name": LG_NAME, "vendor": "LG", "vid_pid": LG_VID_PID,
                    "type": "Monitor", "last_seen": seen, "status": "present",
                }
            self._dirty = True
        self._loaded = True
        if seeded:
            self._save_needed = True

    # ------------------------------------------------------------ observation
    def _event(self, event: str, d: Dict[str, Any], present_count: int) -> None:
        entry = {
            "timestamp": iso(self.wall_clock()),
            "event": event,
            "device": d["name"],
            "vid_pid": d.get("vid_pid"),
            "last_seen": d.get("last_seen"),
            "reason": event,
            "devices_before": present_count,
            "devices_after": present_count,
            "direct_count": self._direct_count,
            "restored_look": "",
            "ok": event == "device_back",
        }
        self.recovery_log.append(entry)
        log.info("%s: %s (%s), last seen %s", event, d["name"], d.get("vid_pid") or "unknown USB ID", d.get("last_seen"))

    _direct_count = 0
    _save_needed = False

    def tick(self, inventory: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        with self._lock:
            self._load()
            if inventory is None:
                inventory = self.get_inventory()
            now_m = self.clock()
            now_w = self.wall_clock()
            now_iso = iso(now_w)
            self._connected = bool(inventory.get("connected"))
            current = list(inventory.get("devices") or []) if self._connected else []
            self._direct_count = sum(1 for d in current if d.get("direct_ready") and not d.get("error"))

            present: Dict[str, Dict[str, Any]] = {}
            counts: Dict[str, int] = {}
            for dev in current:
                name = str(dev.get("name") or "").strip()
                if not name:
                    continue
                vp = extract_vid_pid(dev.get("vid_pid"), dev.get("location"))
                base = _identity(name, vp)
                counts[base] = counts.get(base, 0) + 1
                key = base if counts[base] == 1 else "%s-%d" % (base, counts[base])
                present[key] = dict(dev, _vid_pid=vp)

            for key, dev in present.items():
                vp = dev.get("_vid_pid")
                if key == LG_ID and not vp:
                    vp = LG_VID_PID
                known = self._devices.get(key)
                if known is None:
                    self._devices[key] = {
                        "id": key,
                        "name": str(dev["name"]),
                        "vendor": str(dev.get("vendor") or ""),
                        "vid_pid": vp,
                        "type": str(dev.get("type") or ""),
                        "last_seen": now_iso,
                        "status": "present",
                    }
                    self._save_needed = True
                    continue
                self._pending_update(key, known, True, now_m, dev, len(present))
                known["last_seen"] = now_iso
                self._dirty = True
                for field, val in (("vendor", dev.get("vendor")), ("vid_pid", vp)):
                    if val and known.get(field) != val:
                        known[field] = str(val)
                        self._save_needed = True

            for key, known in list(self._devices.items()):
                if key not in present:
                    self._pending_update(key, known, False, now_m, None, len(present))

            if self._save_needed or (self._dirty and now_m - self._last_save >= 60):
                self._save()
                self._save_needed = False
            return self._status_unlocked()

    def _pending_update(self, key: str, known: Dict[str, Any], is_present: bool, now_m: float,
                        dev: Optional[Dict[str, Any]], count: int) -> None:
        target = "present" if is_present else "missing"
        if known.get("status", "present") == target:
            self._pending.pop(key, None)
            return
        since = self._pending.setdefault(key, now_m)
        if now_m - since < self.debounce_seconds:
            return
        self._pending.pop(key, None)
        known["status"] = target
        if is_present:
            known["last_seen"] = iso(self.wall_clock())
        self._event("device_back" if is_present else "device_missing", known, count)
        self._save_needed = True

    def _public(self, d: Dict[str, Any]) -> Dict[str, Any]:
        out = copy.deepcopy(d)
        now = self.wall_clock()
        out["last_seen_text"] = describe_last_seen(d.get("last_seen"), now)
        monitor = d.get("id") == LG_ID or "monitor" in (str(d.get("name", "")) + " " + str(d.get("type", ""))).lower()
        if monitor:
            steps = [
                "Check or reseat the monitor's USB upstream cable to the PC (the HDMI or DisplayPort cable alone does not carry RGB lighting data).",
                "Wake the monitor. If its lights still don't appear, turn the monitor off, wait a few seconds, and turn it back on.",
                "Click Re-Sync All Lights, or click Check Again below.",
            ]
        else:
            steps = [
                "Check or reseat this device's USB cable (for an internal device, check that its cable is firmly connected).",
                "Wake the device, or power-cycle it by turning it off and back on.",
                "Click Re-Sync All Lights, or click Check Again below.",
            ]
        out["steps"] = steps
        out["message"] = "%s was connected before, but Lighter can't find it right now." % d["name"]
        vp = d.get("vid_pid")
        if self._usb is None or not vp:
            out["usb_present"] = None
        else:
            out["usb_present"] = vp in self._usb
        return out

    def _status_unlocked(self) -> Dict[str, Any]:
        known = [self._public(d) for d in self._devices.values()]
        missing = [d for d in known if d.get("status") == "missing"]
        return {
            "ok": True,
            "missing": missing,
            "missing_count": len(missing),
            "known": known,
            "known_count": len(known),
            "pending": list(self._pending.keys()),
            "openrgb_connected": self._connected,
            "debounce_seconds": self.debounce_seconds,
            "last_checked": self._last_check,
            "read_only": True,
            "error": self.last_error,
        }

    def status(self, refresh: bool = True) -> Dict[str, Any]:
        with self._lock:
            if refresh:
                return self.tick()
            return self._status_unlocked()

    def check_again(self) -> Dict[str, Any]:
        """Refresh OpenRGB's device list and read Windows USB presence; change no settings."""
        with self._check_lock:
            errors: List[str] = []
            inventory = None
            usb: Optional[set] = None
            try:
                if self.usb_snapshot is not None:
                    ids = self.usb_snapshot()
                    usb = {v for v in (extract_vid_pid(i) for i in ids) if v}
                elif os.name == "nt":
                    ids = usb_watcher.list_present_device_ids()
                    usb = {v for v in (
                        extract_vid_pid(i) for i in ids if str(i).upper().startswith(("USB\\", "HID\\"))
                    ) if v}
            except Exception as exc:
                errors.append("Windows USB check failed: %s" % exc)
            try:
                inventory = self.rescan() if self.rescan is not None else self.get_inventory()
                if inventory.get("error"):
                    errors.append(str(inventory["error"]))
            except Exception as exc:
                errors.append("OpenRGB check failed: %s" % exc)
            with self._lock:
                self._usb = usb
                self._last_check = iso(self.wall_clock())
                self.last_error = "; ".join(errors) or None
                out = self.tick(inventory) if inventory is not None else self.status(refresh=False)
                out["check_ok"] = not errors
                out["usb_checked"] = usb is not None
                out["usb_present_ids"] = sorted(usb) if usb is not None else []
                if out["pending"]:
                    out["message"] = "Check finished. A device change was detected; the list will update in a few seconds."
                elif out["missing_count"]:
                    out["message"] = "Check finished. %d device%s still missing." % (
                        out["missing_count"], " is" if out["missing_count"] == 1 else "s are")
                else:
                    out["message"] = "Check finished. All known RGB devices are connected."
                return out

    def forget(self, body: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            self._load()
            ref = str(body.get("id") or body.get("device") or body.get("name") or body.get("vid_pid") or "").strip()
            if not ref:
                raise ValueError("Choose a device to forget")
            key = None
            for k, d in self._devices.items():
                if k == ref:
                    key = k
                    break
            if key is None:
                for k, d in self._devices.items():
                    if ref.lower() in [str(d.get(f) or "").lower() for f in ("name", "vid_pid") if d.get(f)]:
                        key = k
                        break
            if key is None:
                raise KeyError(ref)
            gone = self._devices.pop(key)
            self._pending.pop(key, None)
            try:
                self._save()
            except Exception:
                self._devices[key] = gone
                raise
            out = self._status_unlocked()
            out["forgotten"] = {"id": key, "name": gone["name"]}
            return out

    # ------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="LighterKnownDevices", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=3)
        with self._lock:
            if self._loaded and (self._dirty or self._save_needed):
                try:
                    self._save()
                    self._save_needed = False
                except Exception as exc:
                    log.warning("Could not save known devices: %s", exc)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:
                log.warning("Known-device check failed: %s", exc)
            self._stop.wait(self.poll_interval)
