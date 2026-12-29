"""Lighter v2.7: Auto-Recovery Watcher after sleep/wake or OpenRGB/device drops.

Watches every ~5 seconds for:
  1. Sleep / wake resume: wall-clock vs monotonic-clock jump > 20 seconds -> waits ~3s
     for USB/OpenRGB to settle, then reconnects OpenRGB, re-applies Direct mode, and
     restores the active look (falling back to Alan's Favorite Look if needed).
  2. OpenRGB disconnect or device drop: if OpenRGB disconnects or enabled Direct-ready
     devices drop below the established healthy baseline -> debounces (~3s) and runs
     safe recovery with cooldown (25s base) + exponential backoff on repeated failures
     so it never thrashes.

Every recovery event is appended to state/recovery.jsonl (JSON Lines, capped at the
latest 50 entries) and logged concisely to lighter.log for both Lighter UI and SysWatch.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

MAX_RECOVERY_LOG_ENTRIES = 50
_log = logging.getLogger("lighter.recovery")


def _iso_now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class RecoveryLog:
    """Thread-safe JSONL store capped at the latest MAX_RECOVERY_LOG_ENTRIES rows."""

    def __init__(self, path: Path, max_entries: int = MAX_RECOVERY_LOG_ENTRIES) -> None:
        self.path = Path(path)
        self.max_entries = max(1, int(max_entries))
        self._lock = threading.RLock()

    def read_all(self) -> List[Dict[str, Any]]:
        with self._lock:
            if not self.path.exists():
                return []
            rows: List[Dict[str, Any]] = []
            try:
                for raw in self.path.read_text(encoding="utf-8").splitlines():
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                        if isinstance(obj, dict):
                            rows.append(obj)
                    except Exception:
                        continue
            except Exception:
                return []
            return rows[-self.max_entries:]

    def append(self, event: Dict[str, Any]) -> Dict[str, Any]:
        entry = {
            "timestamp": str(event.get("timestamp") or _iso_now()),
            "reason": str(event.get("reason") or "unknown"),
            "devices_before": int(event.get("devices_before", 0)),
            "devices_after": int(event.get("devices_after", 0)),
            "direct_count": int(event.get("direct_count", 0)),
            "restored_look": str(event.get("restored_look") or ""),
            "ok": bool(event.get("ok", False)),
        }
        if event.get("event") in ("device_missing", "device_back"):
            for key in ("event", "device", "vid_pid", "last_seen"):
                entry[key] = event.get(key)
        with self._lock:
            rows = self.read_all()
            rows.append(entry)
            if len(rows) > self.max_entries:
                rows = rows[-self.max_entries:]
            self.path.parent.mkdir(parents=True, exist_ok=True)
            text = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n"
            tmp = self.path.with_suffix(".jsonl.tmp")
            try:
                tmp.write_text(text, encoding="utf-8")
                tmp.replace(self.path)
            except Exception:
                try:
                    self.path.write_text(text, encoding="utf-8")
                except Exception:
                    pass
        return entry


class AutoRecoveryWatcher:
    """Lightweight background watcher for sleep/wake and OpenRGB/device drops."""

    def __init__(
        self,
        state_dir: Path,
        get_health: Callable[[], Dict[str, Any]],
        recover_fn: Callable[[str], Dict[str, Any]],
        *,
        poll_interval: float = 5.0,
        sleep_jump_seconds: float = 20.0,
        wake_settle_seconds: float = 3.0,
        drop_debounce_seconds: float = 3.0,
        cooldown_seconds: float = 25.0,
        max_cooldown_seconds: float = 300.0,
        max_log_entries: int = MAX_RECOVERY_LOG_ENTRIES,
        wall_clock: Callable[[], float] = time.time,
        mono_clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.log = RecoveryLog(Path(state_dir) / "recovery.jsonl", max_entries=max_log_entries)
        self._get_health = get_health
        self._recover_fn = recover_fn
        self.poll_interval = float(poll_interval)
        self.sleep_jump_seconds = float(sleep_jump_seconds)
        self.wake_settle_seconds = float(wake_settle_seconds)
        self.drop_debounce_seconds = float(drop_debounce_seconds)
        self.cooldown_seconds = float(cooldown_seconds)
        self.max_cooldown_seconds = float(max_cooldown_seconds)
        self._wall_clock = wall_clock
        self._mono_clock = mono_clock
        self._sleep_fn = sleep_fn

        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._running = False

        self._last_wall = float(self._wall_clock())
        self._last_mono = float(self._mono_clock())
        self._ever_connected = False
        self._baseline_devices = 0
        self._drop_first_seen_mono: Optional[float] = None
        self._last_recovery_mono: Optional[float] = None
        self._last_recovery_wall: Optional[float] = None
        self._consecutive_failures = 0
        self._in_recovery = False

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._last_wall = float(self._wall_clock())
            self._last_mono = float(self._mono_clock())
            self._running = True
            self._thread = threading.Thread(target=self._loop, name="LighterAutoRecovery", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            self._running = False

    def _effective_cooldown(self) -> float:
        return min(self.max_cooldown_seconds, self.cooldown_seconds * (2 ** self._consecutive_failures))

    @staticmethod
    def _count_devices(health: Dict[str, Any]) -> tuple:
        connected = bool(health.get("connected"))
        devices = health.get("devices") or []
        total = len(devices)
        enabled = [d for d in devices if d.get("enabled", True)]
        direct = sum(1 for d in enabled if d.get("direct_ready") and not d.get("error"))
        return connected, total, len(enabled), direct

    def _run_recovery(self, reason: str, devices_before: int, now_mono: float, now_wall: float) -> Dict[str, Any]:
        with self._lock:
            self._in_recovery = True
        try:
            res = self._recover_fn(reason) or {}
            ok = bool(res.get("ok", False))
            devices_after = int(res.get("devices_after", 0))
            direct_count = int(res.get("direct_count", 0))
            restored_look = str(res.get("restored_look") or "")
        except Exception as exc:
            _log.warning("Auto-recovery (%s) raised error: %s", reason, exc)
            ok = False
            devices_after = devices_before
            direct_count = 0
            restored_look = ""
        finally:
            with self._lock:
                self._in_recovery = False
                self._last_recovery_mono = float(self._mono_clock())
                self._last_recovery_wall = float(self._wall_clock())
                self._drop_first_seen_mono = None
                if ok:
                    self._consecutive_failures = 0
                    if direct_count > self._baseline_devices:
                        self._baseline_devices = direct_count
                    elif reason == "device_drop" and 0 < direct_count < self._baseline_devices and direct_count == devices_before:
                        # Missing device is physically offline (e.g. monitor standby/unplugged);
                        # re-settle baseline to current healthy count so we don't loop every 25s.
                        # Baseline automatically rises again when the device reconnects.
                        self._baseline_devices = direct_count
                    if devices_after > 0:
                        self._ever_connected = True
                else:
                    self._consecutive_failures += 1

        entry = self.log.append({
            "timestamp": _iso_now(),
            "reason": reason,
            "devices_before": devices_before,
            "devices_after": devices_after,
            "direct_count": direct_count,
            "restored_look": restored_look,
            "ok": ok,
        })
        _log.info(
            "Auto-recovery [%s]: ok=%s devices %d -> %d (direct=%d) look=%s",
            reason, ok, devices_before, devices_after, direct_count, restored_look or "-",
        )
        return entry

    def tick(self) -> Optional[Dict[str, Any]]:
        """Run one check cycle. Returns the logged recovery event if recovery ran, else None."""
        now_wall = float(self._wall_clock())
        now_mono = float(self._mono_clock())
        with self._lock:
            wall_dt = now_wall - self._last_wall
            mono_dt = now_mono - self._last_mono
            self._last_wall = now_wall
            self._last_mono = now_mono

        clock_jump = wall_dt - mono_dt

        try:
            health = self._get_health() or {}
        except Exception as exc:
            _log.debug("Auto-recovery health probe failed: %s", exc)
            health = {"connected": False, "devices": []}

        connected, total, enabled_count, direct_count = self._count_devices(health)

        # 1. Sleep / wake resume detection (wall clock jumped ahead of monotonic clock by > 20s)
        if clock_jump > self.sleep_jump_seconds:
            with self._lock:
                cd = self._effective_cooldown()
                too_soon = (
                    self._last_recovery_wall is not None
                    and (now_wall - self._last_recovery_wall) < cd
                )
            if not too_soon:
                _log.info("Sleep/wake detected (clock jump %.1fs) — settling %.1fs before recovery",
                          clock_jump, self.wake_settle_seconds)
                if self.wake_settle_seconds > 0:
                    self._sleep_fn(self.wake_settle_seconds)
                return self._run_recovery("sleep_wake", direct_count if connected else 0, now_mono, now_wall)
            return None

        # 2. Update healthy baseline when connected and all enabled devices are in Direct mode
        with self._lock:
            if connected:
                self._ever_connected = True
                if direct_count > self._baseline_devices:
                    self._baseline_devices = direct_count
            baseline = self._baseline_devices
            ever_connected = self._ever_connected

        # 3. Check for OpenRGB disconnect or device drop below healthy baseline
        drop_reason: Optional[str] = None
        if not connected and (ever_connected or baseline > 0):
            drop_reason = "openrgb_disconnect"
        elif connected and baseline > 0 and (direct_count < baseline or total < baseline):
            drop_reason = "device_drop"

        if not drop_reason:
            with self._lock:
                self._drop_first_seen_mono = None
            return None

        # Debounce (~3s) and enforce cooldown + exponential backoff
        with self._lock:
            if self._drop_first_seen_mono is None:
                self._drop_first_seen_mono = now_mono
                if self.drop_debounce_seconds > 0:
                    return None
            if (now_mono - self._drop_first_seen_mono) < self.drop_debounce_seconds:
                return None
            cd = self._effective_cooldown()
            if self._last_recovery_mono is not None and (now_mono - self._last_recovery_mono) < cd:
                return None

        return self._run_recovery(drop_reason, direct_count if connected else 0, now_mono, now_wall)

    def _loop(self) -> None:
        while not self._stop.wait(self.poll_interval):
            try:
                self.tick()
            except Exception as exc:
                _log.debug("Auto-recovery tick error: %s", exc)

    def status(self, recent_limit: int = 10) -> Dict[str, Any]:
        rows = self.log.read_all()
        newest_first = list(reversed(rows))
        with self._lock:
            running = bool(self._running and self._thread and self._thread.is_alive())
            baseline = int(self._baseline_devices)
        return {
            "running": running,
            "events_count": len(rows),
            "recent_events": newest_first[: max(1, int(recent_limit))],
            "last_recovery": newest_first[0] if newest_first else None,
            "baseline_devices": baseline,
            "log_path": str(self.log.path),
        }
