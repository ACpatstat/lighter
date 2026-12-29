"""Lighter v3.0: Custom Scene Editor live preview session with undo + cancel.

A session starts with POST /api/editor/begin, which snapshots the current look
(and whether Game Mode was on). Previews (POST /api/editor/preview) change the
lights in memory only - config.json is never written while editing - and each
distinct preview pushes the previous draft onto an undo stack (UNDO_DEPTH steps).

The session ends by:
  * commit  - keep the previewed look as the active look (saved to config.json)
  * cancel  - restore exactly the look from before editing started
  * timeout - if no preview/heartbeat arrives for TIMEOUT_S seconds (page closed
              or reloaded without saving), cancel automatically.

While a session is open the scheduler, Away Mode and app auto-profiles are paused
so they cannot fight the preview. Status Lighting flashes still play on top.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from .custom_scenes import analyze

log = logging.getLogger("lighter.editor")

UNDO_DEPTH = 20
DEFAULT_TIMEOUT_S = 60.0


def _timeout_from_env() -> float:
    try:
        v = float(os.environ.get("LIGHTER_EDITOR_TIMEOUT_S", DEFAULT_TIMEOUT_S))
        return max(1.0, min(600.0, v))
    except Exception:
        return DEFAULT_TIMEOUT_S


def _draft_key(d: Dict[str, Any]) -> tuple:
    return (d["color1"], d["color2"], d["effect"], d["speed"], d["brightness"])


class SceneEditor:
    def __init__(
        self,
        engine: Any,
        game_mode: Any = None,
        timeout_s: Optional[float] = None,
        on_end: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.engine = engine
        self.game_mode = game_mode
        self.timeout_s = float(timeout_s) if timeout_s is not None else _timeout_from_env()
        self.on_end = on_end
        self._lock = threading.RLock()
        self.active = False
        self.session_id: Optional[str] = None
        self.snapshot: Optional[Dict[str, Any]] = None
        self.game_mode_was_active = False
        self.draft: Optional[Dict[str, Any]] = None
        self.undo_stack: List[Dict[str, Any]] = []
        self.redo_stack: List[Dict[str, Any]] = []
        self.last_touch = 0.0
        self.started_at = 0.0
        self.last_end: Optional[Dict[str, Any]] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------ helpers
    def is_active(self) -> bool:
        with self._lock:
            return bool(self.active)

    def _touch(self) -> None:
        self.last_touch = time.monotonic()

    def _draft_from_payload(self, payload: Dict[str, Any], base: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        payload = payload if isinstance(payload, dict) else {}
        base = base or {}
        c1 = payload.get("color1", base.get("color1", "#FF1744"))
        if "color2" in payload:
            c2 = payload.get("color2")
        elif "two_colors" in payload and not payload.get("two_colors"):
            c2 = None
        else:
            c2 = base.get("color2")
        if c2 is None or str(c2).strip() == "":
            c2 = c1
        info = analyze(c1, c2, payload.get("brightness", base.get("brightness", 100)))
        eff_raw = str(payload.get("effect", base.get("effect", "wave")) or "wave").strip().lower()
        effect = "steady" if eff_raw in ("steady", "static", "solid") else "wave"
        try:
            speed = float(payload.get("speed", base.get("speed", 0.4)))
        except Exception:
            speed = 0.4
        speed = round(max(0.1, min(2.0, speed)), 2)
        return {
            "color1": info["color1"],
            "color2": info["color2"],
            "effect": effect,
            "speed": speed,
            "brightness": info["brightness"],
            "analysis": info,
        }

    def _show(self, draft: Dict[str, Any]) -> None:
        self.engine.apply_look_transient({
            "mode": "theme",
            "style": "wave" if draft["effect"] == "wave" else "static",
            "color1": draft["color1"],
            "color2": draft["color2"],
            "use_custom_colors": True,
            "brightness": int(draft["brightness"]),
            "speed": float(draft["speed"]),
        })

    def _restore_snapshot(self) -> None:
        if self.snapshot is not None:
            self.engine.apply_look_transient(dict(self.snapshot))
            # Make sure the saved config matches the restored look exactly.
            try:
                self.engine.save_config()
            except Exception:
                pass
        # Game Mode flag is left as it was (preview never clears it), so nothing to restore.

    def _public_draft(self, d: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if d is None:
            return None
        return {k: d[k] for k in ("color1", "color2", "effect", "speed", "brightness")}

    def status(self) -> Dict[str, Any]:
        with self._lock:
            idle = (time.monotonic() - self.last_touch) if self.active else None
            return {
                "active": bool(self.active),
                "session_id": self.session_id,
                "draft": self._public_draft(self.draft),
                "analysis": (self.draft or {}).get("analysis"),
                "undo_depth": len(self.undo_stack),
                "can_undo": bool(self.undo_stack),
                "undo_limit": UNDO_DEPTH,
                "redo_depth": len(self.redo_stack),
                "can_redo": bool(self.redo_stack),
                "redo_limit": UNDO_DEPTH,
                "timeout_s": self.timeout_s,
                "seconds_until_auto_cancel": None if idle is None else round(max(0.0, self.timeout_s - idle), 1),
                "snapshot": dict(self.snapshot) if self.snapshot else None,
                "last_end": self.last_end,
            }

    # ------------------------------------------------------------ session
    def begin(self, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        payload = payload or {}
        with self._lock:
            if self.active:
                # Re-opening (e.g. page reload) keeps the original snapshot so Cancel
                # still returns to the look from before editing first started.
                self._touch()
                out = self.status()
                out["resumed"] = True
                return out
            self.snapshot = self.engine.snapshot_look()
            self.game_mode_was_active = False
            if self.game_mode is not None:
                try:
                    self.game_mode_was_active = bool(self.game_mode.is_active())
                except Exception:
                    self.game_mode_was_active = False
            self.undo_stack = []
            self.redo_stack = []
            self.session_id = "%x" % int(time.time() * 1000)
            self.started_at = time.monotonic()
            self._touch()
            self.active = True
            if payload.get("color1"):
                self.draft = self._draft_from_payload(payload, None)
            else:
                snap = self.snapshot
                cols = list(snap.get("custom_colors") or ["#FF1744", "#00E676"])
                if snap.get("mode") == "theme" and snap.get("use_custom_colors"):
                    seed = {"color1": cols[0], "color2": cols[1],
                            "effect": "steady" if snap.get("style") == "static" else "wave",
                            "speed": snap.get("speed", 0.4),
                            "brightness": max(60, int(snap.get("brightness", 100)))}
                else:
                    seed = {"color1": "#FF1744", "color2": "#00E676", "effect": "wave", "speed": 0.45, "brightness": 100}
                self.draft = self._draft_from_payload(seed, None)
            self._show(self.draft)
            log.info("Scene editor opened (snapshot saved)")
            out = self.status()
            out["resumed"] = False
            return out

    def preview(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            if not self.active:
                self.begin({})
            self._touch()
            if payload and payload.get("heartbeat") and not any(
                k in payload for k in ("color1", "color2", "effect", "speed", "brightness")
            ):
                return self.status()
            new = self._draft_from_payload(payload or {}, self.draft)
            if self.draft is not None and _draft_key(new) != _draft_key(self.draft):
                self.undo_stack.append(dict(self.draft))
                self.redo_stack = []
                if len(self.undo_stack) > UNDO_DEPTH:
                    self.undo_stack = self.undo_stack[-UNDO_DEPTH:]
            self.draft = new
            self._show(new)
            return self.status()

    def heartbeat(self) -> Dict[str, Any]:
        with self._lock:
            if self.active:
                self._touch()
            return self.status()

    def undo(self) -> Dict[str, Any]:
        with self._lock:
            if not self.active:
                out = self.status()
                out["undone"] = False
                return out
            self._touch()
            if not self.undo_stack:
                out = self.status()
                out["undone"] = False
                return out
            prev = self.undo_stack.pop()
            if self.draft is not None:
                self.redo_stack.append(dict(self.draft))
                self.redo_stack = self.redo_stack[-UNDO_DEPTH:]
            self.draft = prev
            self._show(prev)
            out = self.status()
            out["undone"] = True
            return out

    def redo(self) -> Dict[str, Any]:
        with self._lock:
            if not self.active or not self.redo_stack:
                out = self.status()
                out["redone"] = False
                return out
            self._touch()
            nxt = self.redo_stack.pop()
            if self.draft is not None:
                self.undo_stack.append(dict(self.draft))
                self.undo_stack = self.undo_stack[-UNDO_DEPTH:]
            self.draft = nxt
            self._show(nxt)
            out = self.status()
            out["redone"] = True
            return out

    def _end(self, reason: str) -> None:
        self.active = False
        self.session_id = None
        self.undo_stack = []
        self.redo_stack = []
        self.last_end = {"reason": reason, "at": time.strftime("%I:%M:%S %p")}
        self.draft = None
        self.snapshot = None
        self.game_mode_was_active = False
        if self.on_end:
            try:
                self.on_end(reason)
            except Exception:
                pass

    def cancel(self, reason: str = "cancel") -> Dict[str, Any]:
        with self._lock:
            if not self.active:
                return {"ok": True, "cancelled": False, "active": False, "reason": "no editor session"}
            self._restore_snapshot()
            self._end(reason)
            log.info("Scene editor %s: restored the look from before editing", reason)
            return {"ok": True, "cancelled": True, "active": False, "reason": reason}

    def commit(self) -> Dict[str, Any]:
        with self._lock:
            if not self.active:
                return {"ok": True, "committed": False, "active": False, "reason": "no editor session"}
            draft = dict(self.draft or {})
            if self.game_mode is not None and self.game_mode_was_active:
                try:
                    self.game_mode.clear_active()
                    self.engine.apply_look_transient({"ambient_vivid_floor": False})
                except Exception:
                    pass
            self.engine.save_config()
            self._end("commit")
            return {"ok": True, "committed": True, "active": False, "draft": self._public_draft(draft) if draft else None}

    def check_timeout(self) -> bool:
        with self._lock:
            if self.active and (time.monotonic() - self.last_touch) >= self.timeout_s:
                self._restore_snapshot()
                self._end("timeout")
                log.info("Scene editor auto-cancelled after %.0fs without activity; look restored", self.timeout_s)
                return True
            return False

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.check_timeout()
            except Exception as exc:
                log.warning("Scene editor timeout check failed: %s", exc)
            self._stop.wait(1.0)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="LighterSceneEditor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            if self.active:
                self._restore_snapshot()
                self._end("shutdown")
