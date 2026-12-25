"""Smoke test: rotating lighter.log + USB hot-plug watcher (run from repo root)."""
import logging
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.logging_setup import BACKUP_COUNT, MAX_BYTES, LoggingStream, setup_logging  # noqa: E402
from app import usb_watcher as uw  # noqa: E402

results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + ((" - " + str(detail)) if detail else ""))


# ---------------------------------------------------------------- log rotation
tmp = Path(tempfile.mkdtemp(prefix="lighter-logtest-"))
log = tmp / "lighter.log"
root = logging.getLogger()
for h in list(root.handlers):
    root.removeHandler(h)
h = setup_logging(log)
check("handler is RotatingFileHandler 1MB x2", h.maxBytes == 1_000_000 and h.backupCount == 2,
      f"maxBytes={h.maxBytes} backupCount={h.backupCount}")
lg = logging.getLogger("uvicorn.error")
line = "x" * 900
for i in range(4000):  # ~3.7 MB of log lines
    lg.info("%05d %s", i, line)
for hl in root.handlers:
    hl.flush()
files = sorted(p.name for p in tmp.iterdir())
check("rotation created lighter.log, .1, .2", files == ["lighter.log", "lighter.log.1", "lighter.log.2"], files)
check("no 3rd backup kept", not (tmp / "lighter.log.3").exists())
sizes = {p.name: p.stat().st_size for p in tmp.iterdir()}
check("each file <= ~1 MB", all(v <= MAX_BYTES + 2000 for v in sizes.values()), sizes)
tail = (tmp / "lighter.log").read_text(encoding="utf-8").strip().splitlines()[-1]
check("newest lines are in lighter.log", "03999" in tail, tail[:40])
# pythonw simulation: stdout None -> LoggingStream routed into rotating log, no handle on file
saved = sys.stdout
sys.stdout = None
from app.logging_setup import redirect_missing_std_streams  # noqa: E402
redirect_missing_std_streams()
print("hello from pythonw stdout")
sys.stdout.flush()
is_stream = isinstance(sys.stdout, LoggingStream)
sys.stdout = saved
for hl in root.handlers:
    hl.flush()
check("pythonw stdout routed through logging (no open handle on lighter.log)",
      is_stream and "hello from pythonw stdout" in (tmp / "lighter.log").read_text(encoding="utf-8"))

# ---------------------------------------------------------------- USB watcher
check("VID filter matches LG USB", uw.is_rgb_usb_id(r"USB\VID_043E&PID_9A8A\0001"))
check("VID filter matches Razer HID", uw.is_rgb_usb_id(r"HID\VID_1532&PID_0904&MI_01\7&abc"))
check("VID filter ignores non-RGB VID", not uw.is_rgb_usb_id(r"USB\VID_8087&PID_0026\5&1"))
check("VID filter ignores non USB/HID enumerator", not uw.is_rgb_usb_id(r"PCI\VEN_10DE&DEV_2204"))
check("non-Windows default is unsupported on this box" if os.name != "nt" else "Windows supported",
      uw.UsbHotplugWatcher(lambda a: None).supported == (os.name == "nt"))
noop = uw.UsbHotplugWatcher(lambda a: None, supported=False)
check("unsupported watcher start() is a no-op", noop.start() is False and noop.poll_once() is None)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


BASE = {r"USB\VID_0B05&PID_18F3\9876543210", r"HID\VID_1E71&PID_2007\7&1F09B849&0&0000"}
LG = r"USB\VID_043E&PID_9A8A\MONITOR"
MOUSE = r"USB\VID_1532&PID_007A\TURRET"
OTHER = r"USB\VID_8087&PID_0026\HUB"

state = {"ids": set(BASE)}
fired = []
clk = Clock()
w = uw.UsbHotplugWatcher(lambda added: fired.append(set(added)), snapshot_fn=lambda: uw.filter_rgb_ids(state["ids"]),
                         supported=True, clock=clk, debounce=3.0, cooldown=15.0)
w.poll_once()
check("initial baseline does not fire", not fired and w.known_rgb_usb_count == 2, w.known_rgb_usb_count)

state["ids"] = BASE | {OTHER}
clk.t += 8
w.poll_once()
clk.t += 5
w.poll_once()
check("non-RGB VID arrival ignored", not fired and not w.status()["pending"])

state["ids"] = BASE | {LG}
clk.t += 8
w.poll_once()
check("new LG id -> pending, not fired immediately", not fired and w.status()["pending"])
clk.t += 2
w.poll_once()
check("debounce: no rescan before 3 s", not fired)
clk.t += 1.5
w.poll_once()
check("rescan fires after ~3 s debounce", len(fired) == 1 and LG in fired[0], fired)
check("status counters updated", w.rescans_triggered == 1 and w.last_rescan is not None, w.status()["last_rescan"])

# removal does not fire; re-plug within cooldown waits for cooldown
state["ids"] = set(BASE)
clk.t += 8
w.poll_once()
check("device removal does not trigger rescan", len(fired) == 1)
state["ids"] = BASE | {MOUSE}
clk.t += 2
w.poll_once()
clk.t += 3.5
w.poll_once()
check("cooldown: re-plug soon after a rescan is held", len(fired) == 1 and w.status()["pending"])
clk.t += 12
w.poll_once()
check("cooldown: held rescan fires once cooldown (15 s) passed", len(fired) == 2 and MOUSE in fired[1], fired)

st = w.status()
check("status has required keys", all(k in st for k in ("enabled", "supported", "known_rgb_usb_count", "rescans_triggered", "last_rescan")), st)

# ---------------------------------------------------------------- app import + /api/state
try:
    from fastapi.testclient import TestClient
    import app.main as m

    with TestClient(m.app) as c:
        r = c.get("/api/state").json()
        uwst = r.get("usb_watcher", {})
        check("/api/state exposes usb_watcher", all(k in uwst for k in ("enabled", "supported", "known_rgb_usb_count", "rescans_triggered", "last_rescan")), uwst)
        check("/api/state logging shows rotating handler", r.get("logging", {}).get("rotating") is True, r.get("logging"))
        check("tailscale fields still present", "tailscale_url" in r)
    check("watcher stopped on shutdown", not m.usb_watcher.running)
except Exception as exc:
    check("app import + /api/state", False, repr(exc))

failed = [n for n, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed")
sys.exit(1 if failed else 0)
