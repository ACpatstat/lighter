"""Native Windows global hotkeys for Lighter.

Uses only Python's built-in `ctypes` and the standard Win32 `RegisterHotKey`
API (user32.dll). No keyboard hooks, no DLL injection, no polling of key state,
so it is lightweight and safe alongside games and anti-cheat systems.

Registered shortcuts (Ctrl+Alt + key):
  Ctrl+Alt+1  Ambient Screen Sync
  Ctrl+Alt+2  Audio / Music Reactive
  Ctrl+Alt+3  Live PC Status
  Ctrl+Alt+4  Christmas Eve bright wave
  Ctrl+Alt+5  Next curated theme
  Ctrl+Alt+0  Stealth Off

On non-Windows systems this module is a graceful no-op.
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
from typing import Any, Callable, Dict, List, Optional

from .themes import THEMES, THEMES_BY_ID

log = logging.getLogger("lighter.hotkeys")

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
PM_NOREMOVE = 0x0000

IS_WINDOWS = sys.platform == "win32"

# Ordered list of shortcuts. "vk" is the virtual-key code of the digit key.
HOTKEY_DEFS: List[Dict[str, Any]] = [
    {"id": 1, "combo": "Ctrl+Alt+1", "key": "1", "vk": 0x31, "action": "ambient",
     "label": "Ambient Screen Sync (match game / screen colors)"},
    {"id": 2, "combo": "Ctrl+Alt+2", "key": "2", "vk": 0x32, "action": "audio",
     "label": "Audio / Music Reactive"},
    {"id": 3, "combo": "Ctrl+Alt+3", "key": "3", "vk": 0x33, "action": "pc_status",
     "label": "Live PC Status (CPU/GPU temps)"},
    {"id": 4, "combo": "Ctrl+Alt+4", "key": "4", "vk": 0x34, "action": "christmas_eve",
     "label": "Christmas Eve bright wave"},
    {"id": 5, "combo": "Ctrl+Alt+6", "key": "5", "vk": 0x36, "action": "next_theme",
     "label": "Next curated theme"},
    {"id": 6, "combo": "Ctrl+Alt+0", "key": "0", "vk": 0x30, "action": "stealth_off",
     "label": "Stealth Off (all lights blackout)"},
]


class HotkeyManager:
    """Registers global hotkeys on a dedicated daemon thread running a Win32 message loop."""

    def __init__(self, apply_settings: Callable[[Dict[str, Any]], Any], get_state: Callable[[], Dict[str, Any]]) -> None:
        self._apply = apply_settings
        self._get_state = get_state
        self._thread: Optional[threading.Thread] = None
        self._thread_id: Optional[int] = None
        self._ready = threading.Event()
        self._lock = threading.Lock()
        self._status: Dict[int, Dict[str, Any]] = {}
        self._running = False
        self._last_error: Optional[str] = None
        self._press_count = 0
        self._last_pressed: Optional[str] = None

    # ------------------------------------------------------------------ actions
    def _cycle_theme_ids(self) -> List[str]:
        return [str(t["id"]) for t in THEMES if str(t["id"]) != "stealth_off"]

    def _payload_for(self, action: str) -> Dict[str, Any]:
        if action == "ambient":
            return {"mode": "ambient"}
        if action == "audio":
            return {"mode": "audio"}
        if action == "pc_status":
            return {"mode": "pc_status"}
        if action == "christmas_eve":
            return {
                "mode": "theme",
                "theme_id": "christmas_eve",
                "use_custom_colors": False,
                "style": "wave",
                "brightness": 100,
                "speed": 0.45,
            }
        if action == "stealth_off":
            return {
                "mode": "theme",
                "theme_id": "stealth_off",
                "use_custom_colors": False,
                "style": "static",
                "brightness": 0,
            }
        if action == "next_theme":
            ids = self._cycle_theme_ids()
            current = None
            try:
                st = self._get_state() or {}
                if st.get("mode") == "theme" and not st.get("use_custom_colors"):
                    current = st.get("theme_id")
            except Exception:
                current = None
            if current in ids:
                nxt = ids[(ids.index(current) + 1) % len(ids)]
            else:
                nxt = ids[0]
            theme = THEMES_BY_ID.get(nxt, {})
            return {
                "mode": "theme",
                "theme_id": nxt,
                "use_custom_colors": False,
                "style": str(theme.get("style", "wave")),
                "brightness": 100,
            }
        raise ValueError(f"Unknown hotkey action: {action}")

    def _handle(self, hotkey_id: int) -> None:
        hk = next((h for h in HOTKEY_DEFS if h["id"] == hotkey_id), None)
        if hk is None:
            return
        try:
            payload = self._payload_for(str(hk["action"]))
            self._apply(payload)
            with self._lock:
                self._press_count += 1
                self._last_pressed = str(hk["combo"])
            log.info("Hotkey %s -> %s", hk["combo"], payload)
        except Exception as exc:  # never let a bad action kill the hotkey loop
            log.exception("Hotkey %s failed: %s", hk["combo"], exc)
            with self._lock:
                self._last_error = f"{hk['combo']}: {exc}"

    # ---------------------------------------------------------------- lifecycle
    def start(self) -> None:
        if not IS_WINDOWS:
            log.info("Global hotkeys are Windows-only; skipping on %s", sys.platform)
            return
        if self._thread and self._thread.is_alive():
            return
        self._ready.clear()
        self._thread = threading.Thread(target=self._run, name="LighterHotkeys", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=5.0)

    def stop(self) -> None:
        if not IS_WINDOWS:
            return
        tid = self._thread_id
        if tid is not None:
            try:
                ctypes.windll.user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread:
            self._thread.join(timeout=3.0)
        self._running = False

    def _run(self) -> None:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        user32.RegisterHotKey.restype = wintypes.BOOL
        user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.UnregisterHotKey.restype = wintypes.BOOL
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        user32.GetMessageW.restype = ctypes.c_int
        user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
        user32.PeekMessageW.restype = wintypes.BOOL

        registered: List[int] = []
        try:
            self._thread_id = int(kernel32.GetCurrentThreadId())
            # Force creation of this thread's message queue so stop() can post WM_QUIT reliably.
            msg = wintypes.MSG()
            user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_NOREMOVE)

            mods = MOD_CONTROL | MOD_ALT | MOD_NOREPEAT
            for hk in HOTKEY_DEFS:
                ok = bool(user32.RegisterHotKey(None, int(hk["id"]), mods, int(hk["vk"])))
                err = None if ok else int(kernel32.GetLastError())
                with self._lock:
                    self._status[int(hk["id"])] = {
                        "registered": ok,
                        "error": None if ok else f"RegisterHotKey failed (WinError {err}); shortcut may be used by another app",
                    }
                if ok:
                    registered.append(int(hk["id"]))
            self._running = True
            self._ready.set()

            while True:
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret == 0 or ret == -1:  # WM_QUIT or error
                    break
                if msg.message == WM_HOTKEY:
                    self._handle(int(msg.wParam))
        except Exception as exc:
            log.exception("Hotkey thread error: %s", exc)
            with self._lock:
                self._last_error = str(exc)
        finally:
            for hid in registered:
                try:
                    user32.UnregisterHotKey(None, hid)
                except Exception:
                    pass
            self._running = False
            self._thread_id = None
            self._ready.set()

    # ------------------------------------------------------------------- status
    def status(self) -> Dict[str, Any]:
        with self._lock:
            items = []
            for hk in HOTKEY_DEFS:
                st = self._status.get(int(hk["id"]), {})
                items.append({
                    "combo": hk["combo"],
                    "label": hk["label"],
                    "action": hk["action"],
                    "registered": bool(st.get("registered", False)),
                    "error": st.get("error") if IS_WINDOWS else "Global hotkeys are only available on Windows",
                })
            reg = sum(1 for i in items if i["registered"])
            return {
                "supported": IS_WINDOWS,
                "running": bool(self._running),
                "backend": "Win32 RegisterHotKey (ctypes)",
                "registered_count": reg,
                "total": len(items),
                "all_registered": reg == len(items),
                "press_count": self._press_count,
                "last_pressed": self._last_pressed,
                "last_error": self._last_error,
                "hotkeys": items,
            }
