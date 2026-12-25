"""Lightweight USB hot-plug / reconnect auto-rescan watcher for Lighter.

On Windows it snapshots the *present* device IDs through cfgmgr32.dll
(CM_Get_Device_ID_List_SizeW / CM_Get_Device_ID_ListW with
CM_GETIDLIST_FILTER_PRESENT) in-process via ctypes - no subprocess, no admin.
Only USB / HID device IDs from known RGB vendors are kept.

When a matching device ID appears that was not in the previous snapshot (for
example the LG monitor's USB link waking up, or a mouse being plugged in), the
watcher waits a short debounce so enumeration can settle, then asks Lighter to
reconnect/rescan OpenRGB and re-apply Direct mode + the active lighting. A
cooldown stops a flaky cable from thrashing OpenRGB. The first snapshot is only
a baseline and never triggers a rescan. On non-Windows systems it is a no-op.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from typing import Any, Callable, Dict, Iterable, Optional, Set

logger = logging.getLogger("lighter.usb_watcher")

RGB_VENDOR_IDS: Dict[str, str] = {
    "043E": "LG",
    "1532": "Razer",
    "0B05": "ASUS",
    "1E71": "NZXT",
    "1B1C": "Corsair",
    "046D": "Logitech",
    "1038": "SteelSeries",
}

POLL_INTERVAL_S = 8.0
DEBOUNCE_S = 3.0
COOLDOWN_S = 15.0

CM_GETIDLIST_FILTER_PRESENT = 0x00000100
CR_SUCCESS = 0

_VID_RE = re.compile(r"VID_([0-9A-F]{4})", re.IGNORECASE)
_USB_HID_PREFIXES = ("USB\\", "HID\\")


def is_rgb_usb_id(device_id: str) -> bool:
    up = str(device_id or "").upper()
    if not up.startswith(_USB_HID_PREFIXES):
        return False
    m = _VID_RE.search(up)
    return bool(m and m.group(1).upper() in RGB_VENDOR_IDS)


def filter_rgb_ids(ids: Iterable[str]) -> Set[str]:
    return {str(i).upper() for i in ids if is_rgb_usb_id(i)}


def list_present_device_ids() -> Set[str]:
    """All present PnP device instance IDs (Windows, in-process ctypes)."""
    import ctypes
    from ctypes import wintypes

    cfgmgr32 = ctypes.WinDLL("cfgmgr32")
    size_fn = cfgmgr32.CM_Get_Device_ID_List_SizeW
    size_fn.argtypes = [ctypes.POINTER(wintypes.ULONG), wintypes.LPCWSTR, wintypes.ULONG]
    size_fn.restype = wintypes.DWORD
    list_fn = cfgmgr32.CM_Get_Device_ID_ListW
    list_fn.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.ULONG, wintypes.ULONG]
    list_fn.restype = wintypes.DWORD

    for _ in range(4):  # the list can grow between the size and list calls
        length = wintypes.ULONG(0)
        rc = size_fn(ctypes.byref(length), None, CM_GETIDLIST_FILTER_PRESENT)
        if rc != CR_SUCCESS:
            raise OSError("CM_Get_Device_ID_List_SizeW failed: CR=%s" % rc)
        buf = ctypes.create_unicode_buffer(max(1, int(length.value)) + 1)
        rc = list_fn(None, buf, len(buf), CM_GETIDLIST_FILTER_PRESENT)
        if rc == CR_SUCCESS:
            raw = buf[: len(buf)]
            return {s for s in raw.split("\x00") if s}
        if rc != 0x1A:  # CR_BUFFER_SMALL
            raise OSError("CM_Get_Device_ID_ListW failed: CR=%s" % rc)
    raise OSError("CM_Get_Device_ID_ListW: buffer kept changing")


def snapshot_rgb_usb_ids() -> Set[str]:
    return filter_rgb_ids(list_present_device_ids())


class UsbHotplugWatcher:
    def __init__(
        self,
        on_rescan: Callable[[Set[str]], Any],
        snapshot_fn: Optional[Callable[[], Set[str]]] = None,
        supported: Optional[bool] = None,
        poll_interval: float = POLL_INTERVAL_S,
        debounce: float = DEBOUNCE_S,
        cooldown: float = COOLDOWN_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.on_rescan = on_rescan
        self.supported = (os.name == "nt") if supported is None else bool(supported)
        self.snapshot_fn = snapshot_fn or snapshot_rgb_usb_ids
        self.poll_interval = float(poll_interval)
        self.debounce = float(debounce)
        self.cooldown = float(cooldown)
        self.clock = clock
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._prev: Optional[Set[str]] = None
        self._pending_since: Optional[float] = None
        self._pending_added: Set[str] = set()
        self._last_rescan_mono: Optional[float] = None
        self.enabled = True
        self.known_rgb_usb_count = 0
        self.rescans_triggered = 0
        self.last_rescan: Optional[str] = None
        self.last_rescan_reason: Optional[str] = None
        self.last_added: list = []
        self.last_error: Optional[str] = None
        self.polls = 0

    # ------------------------------------------------------------ lifecycle
    def start(self) -> bool:
        if not self.supported or not self.enabled:
            return False
        if self._thread and self._thread.is_alive():
            return True
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="LighterUsbHotplugWatcher", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=3.0)

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def _loop(self) -> None:
        logger.info("USB hot-plug watcher started (poll %.0fs, debounce %.0fs, cooldown %.0fs)",
                    self.poll_interval, self.debounce, self.cooldown)
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception as exc:  # never kill the thread
                self.last_error = "%s: %s" % (type(exc).__name__, exc)
                logger.warning("USB watcher poll failed: %s", self.last_error)
            # While a rescan is pending, check more often so the debounce is accurate.
            wait = 1.0 if self._pending_since is not None else self.poll_interval
            self._stop.wait(wait)
        logger.info("USB hot-plug watcher stopped")

    # ------------------------------------------------------------ detection
    def poll_once(self, now: Optional[float] = None) -> Optional[str]:
        """Take one snapshot and advance the state machine. Returns 'rescan' if a rescan ran."""
        if not self.supported or not self.enabled:
            return None
        now = self.clock() if now is None else now
        try:
            current = {str(i).upper() for i in self.snapshot_fn()}
            self.last_error = None
        except Exception as exc:
            self.last_error = "%s: %s" % (type(exc).__name__, exc)
            return None
        fire = False
        added_for_fire: Set[str] = set()
        with self._lock:
            self.polls += 1
            self.known_rgb_usb_count = len(current)
            if self._prev is None:
                self._prev = current  # baseline: never fires
                return None
            added = current - self._prev
            self._prev = current
            if added:
                self._pending_added |= added
                if self._pending_since is None:
                    self._pending_since = now
                    logger.info("USB hot-plug: new RGB device id(s): %s", ", ".join(sorted(added)))
            if self._pending_since is not None and (now - self._pending_since) >= self.debounce:
                in_cooldown = (
                    self._last_rescan_mono is not None and (now - self._last_rescan_mono) < self.cooldown
                )
                if not in_cooldown:
                    fire = True
                    added_for_fire = set(self._pending_added)
                    self._pending_since = None
                    self._pending_added = set()
                    self._last_rescan_mono = now
        if not fire:
            return None
        self._run_rescan(added_for_fire)
        return "rescan"

    def _run_rescan(self, added: Set[str]) -> None:
        self.rescans_triggered += 1
        self.last_rescan = time.strftime("%Y-%m-%dT%H:%M:%S%z") or time.strftime("%Y-%m-%dT%H:%M:%S")
        self.last_added = sorted(added)
        self.last_rescan_reason = "new USB/HID RGB device: " + ", ".join(sorted(added))
        logger.info("USB hot-plug auto-rescan #%d (%s)", self.rescans_triggered, self.last_rescan_reason)
        try:
            self.on_rescan(added)
        except Exception as exc:
            self.last_error = "rescan: %s: %s" % (type(exc).__name__, exc)
            logger.warning("USB hot-plug rescan failed: %s", self.last_error)

    # ------------------------------------------------------------ status
    def status(self) -> Dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "supported": bool(self.supported),
            "running": self.running,
            "known_rgb_usb_count": int(self.known_rgb_usb_count),
            "rescans_triggered": int(self.rescans_triggered),
            "last_rescan": self.last_rescan,
            "last_rescan_reason": self.last_rescan_reason,
            "last_added": list(self.last_added),
            "pending": self._pending_since is not None,
            "poll_interval_s": self.poll_interval,
            "debounce_s": self.debounce,
            "cooldown_s": self.cooldown,
            "vendors": dict(RGB_VENDOR_IDS),
            "last_error": self.last_error,
        }
