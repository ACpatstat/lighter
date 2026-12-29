"""Lighter v3.2 browser test using an isolated local server and mocked OpenRGB devices.

Run: python tests/browser_v32.py
Requires Node and Playwright (NODE_PATH / PLAYWRIGHT_MODULE may point to an installation).
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

SOURCE = Path(__file__).resolve().parent.parent


def serve(root, port):
    sys.path.insert(0, str(root))
    from types import SimpleNamespace
    from app import openrgb_bridge as ob

    class Device:
        def __init__(self, name, kind):
            self.name = name
            self.type = SimpleNamespace(name=kind)
            self.leds = [0, 1, 2, 3]
            self.zones = [0]
            self.modes = [SimpleNamespace(name="Direct", id=0)]
            self.active_mode = 0
            self.metadata = SimpleNamespace(vendor="Mock", location="MOCK:" + kind)
            self.colors = []

        def set_mode(self, mode):
            self.active_mode = mode.id

        def set_color(self, color, fast=True):
            self.colors = [color]

        def set_colors(self, colors, fast=True):
            self.colors = list(colors)

    devices = [Device("Mock Keyboard", "KEYBOARD"), Device("Mock PC", "MOTHERBOARD")]
    client = SimpleNamespace(devices=devices, update=lambda: None, disconnect=lambda: None)

    ob.OpenRGBClient = lambda *a, **k: client
    ob.is_port_open = lambda *a, **k: True
    ob.OpenRGBBridge.launch_openrgb_server = lambda self, *a, **k: (_ for _ in ()).throw(RuntimeError("mock only"))
    ob.OpenRGBBridge.start_watchdog = lambda self: None

    from app import main as m
    from app.effects import LightingEngine
    import uvicorn

    @m.app.get("/api/test-mock")
    def mock_state():
        out = []
        for d in devices:
            out.append({"name": d.name, "colors": [
                [int(c.red), int(c.green), int(c.blue)] for c in d.colors
            ]})
        return {"devices": out, "look": m.engine.snapshot_look()}

    # Keep other local services out of this isolated test.
    m.start_syswatch_watcher = lambda: None
    m.status_lighting.start = lambda: None
    uvicorn.run(m.app, host="127.0.0.1", port=port, log_level="warning")


def main():
    tmp = Path(tempfile.mkdtemp(prefix="lighter-browser-v32-"))
    proc = None
    try:
        shutil.copytree(SOURCE / "app", tmp / "app", ignore=shutil.ignore_patterns("__pycache__"))
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        log = open(tmp / "server-output.txt", "w+")
        proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--serve", str(tmp), str(port)],
                                cwd=str(tmp), stdout=log, stderr=subprocess.STDOUT)
        base = "http://127.0.0.1:%d" % port
        for _ in range(100):
            if proc.poll() is not None:
                raise RuntimeError("Test server exited")
            try:
                urllib.request.urlopen(base + "/api/health", timeout=1).close()
                break
            except Exception:
                time.sleep(0.2)
        else:
            raise RuntimeError("Test server did not start")
        env = dict(os.environ)
        env["LIGHTER_TEST_URL"] = base
        env.setdefault("LIGHTER_SCREENSHOT", str(tmp / "browser.png"))
        result = subprocess.run(["node", str(SOURCE / "tests" / "browser_v32.cjs")], env=env, timeout=120)
        if result.returncode:
            log.flush()
            log.seek(0)
            print(log.read()[-6000:])
        return result.returncode
    except Exception:
        if proc is not None:
            log.flush()
            log.seek(0)
            print(log.read()[-6000:])
        raise
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--serve":
        serve(Path(sys.argv[2]), int(sys.argv[3]))
    else:
        sys.exit(main())
