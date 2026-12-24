"""External LEDs bridge: WLED (JSON API / UDP DRGB) and Govee LAN (UDP).

All network sends happen on a background thread so an offline strip can never block
the lighting loop. Sends are throttled to ~14 FPS with short socket timeouts.
"""

from __future__ import annotations

import json
import socket
import threading
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

RGB = Tuple[int, int, int]

WLED_UDP_PORT = 21324
GOVEE_SCAN_ADDR = ("239.255.255.250", 4001)
GOVEE_LISTEN_PORT = 4002
GOVEE_CONTROL_PORT = 4003
SEND_INTERVAL_S = 1.0 / 14.0
NET_TIMEOUT_S = 0.35


class ExternalLEDBridge:
    def __init__(self, state_dir: Path) -> None:
        self.path = Path(state_dir) / "external_leds.json"
        self._lock = threading.RLock()
        self._devices: List[Dict[str, Any]] = []
        self._status: Dict[str, Dict[str, Any]] = {}
        self._latest: Optional[Tuple[RGB, int]] = None
        self._last_sent: Dict[str, Tuple[RGB, int]] = {}
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._load()

    # ------------------------------------------------------------- persistence
    def _load(self) -> None:
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    self._devices = [d for d in data if isinstance(d, dict) and d.get("ip")]
        except Exception:
            self._devices = []

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self._devices, indent=2), encoding="utf-8")
        except Exception:
            pass

    # ------------------------------------------------------------- lifecycle
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="LighterExternalLEDs", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def push(self, rgb: RGB, brightness_pct: int) -> None:
        """Called from the lighting loop; just stores the latest color (non-blocking)."""
        with self._lock:
            self._latest = (tuple(int(max(0, min(255, c))) for c in rgb), int(brightness_pct))  # type: ignore

    # ------------------------------------------------------------- CRUD
    def list(self) -> Dict[str, Any]:
        with self._lock:
            out = []
            for d in self._devices:
                st = self._status.get(d["id"], {})
                out.append({**d, "online": st.get("online"), "last_error": st.get("error"),
                            "last_sent": st.get("last_sent")})
            return {"devices": out, "count": len(out)}

    def add(self, kind: str, ip: str, name: str = "", protocol: str = "json") -> Dict[str, Any]:
        kind = (kind or "wled").strip().lower()
        if kind not in ("wled", "govee"):
            raise ValueError("kind must be 'wled' or 'govee'")
        ip = (ip or "").strip()
        if not ip:
            raise ValueError("ip is required")
        protocol = (protocol or "json").strip().lower()
        if protocol not in ("json", "udp"):
            protocol = "json"
        with self._lock:
            for d in self._devices:
                if d["ip"] == ip and d["kind"] == kind:
                    return d
            dev = {
                "id": uuid.uuid4().hex[:8],
                "kind": kind,
                "ip": ip,
                "name": (name or "").strip() or f"{'WLED' if kind == 'wled' else 'Govee'} {ip}",
                "protocol": protocol if kind == "wled" else "udp",
                "enabled": True,
            }
            self._devices.append(dev)
            self._save()
            return dev

    def remove(self, dev_id: str) -> bool:
        with self._lock:
            before = len(self._devices)
            self._devices = [d for d in self._devices if d["id"] != dev_id]
            self._status.pop(dev_id, None)
            self._save()
            return len(self._devices) != before

    def toggle(self, dev_id: str, enabled: Optional[bool] = None) -> Optional[Dict[str, Any]]:
        with self._lock:
            for d in self._devices:
                if d["id"] == dev_id:
                    d["enabled"] = (not d.get("enabled", True)) if enabled is None else bool(enabled)
                    self._save()
                    return d
        return None

    def test(self, dev_id: str) -> Dict[str, Any]:
        with self._lock:
            dev = next((dict(d) for d in self._devices if d["id"] == dev_id), None)
        if dev is None:
            return {"ok": False, "error": "not found"}
        ok, err = self._send(dev, (255, 180, 40), 100)
        time.sleep(0.4)
        with self._lock:
            latest = self._latest
        if latest:
            self._send(dev, latest[0], latest[1])
        return {"ok": ok, "error": err}

    # ------------------------------------------------------------- discovery
    def discover(self, timeout: float = 2.0) -> Dict[str, Any]:
        found: List[Dict[str, Any]] = []
        found.extend(self._discover_govee(timeout))
        found.extend(self._discover_wled(timeout))
        return {"found": found, "count": len(found)}

    @staticmethod
    def _discover_govee(timeout: float) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("", GOVEE_LISTEN_PORT))
            except OSError:
                sock.bind(("", 0))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                            socket.inet_aton(GOVEE_SCAN_ADDR[0]) + socket.inet_aton("0.0.0.0"))
            sock.settimeout(0.4)
            msg = json.dumps({"msg": {"cmd": "scan", "data": {"account_topic": "reserve"}}}).encode()
            sock.sendto(msg, GOVEE_SCAN_ADDR)
            deadline = time.monotonic() + timeout
            seen = set()
            while time.monotonic() < deadline:
                try:
                    data, addr = sock.recvfrom(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    info = json.loads(data.decode("utf-8", "ignore")).get("msg", {}).get("data", {})
                except Exception:
                    info = {}
                ip = str(info.get("ip") or addr[0])
                if ip in seen or "cmd" in info:
                    continue
                seen.add(ip)
                results.append({"kind": "govee", "ip": ip,
                                "name": f"Govee {info.get('sku', '')} {ip}".replace("  ", " "),
                                "sku": info.get("sku")})
        except Exception:
            pass
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
        return results

    @staticmethod
    def _discover_wled(timeout: float) -> List[Dict[str, Any]]:
        """Resolve the common mDNS name wled.local (full subnet scans are intentionally avoided)."""
        results: List[Dict[str, Any]] = []
        try:
            socket.setdefaulttimeout(min(1.0, timeout))
            for host in ("wled.local",):
                try:
                    ip = socket.gethostbyname(host)
                    import ipaddress
                    addr = ipaddress.ip_address(ip)
                    nets = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16")]
                    if not any(addr in n for n in nets):
                        continue  # ignore DNS sinkholes / fake answers for wled.local
                    results.append({"kind": "wled", "ip": ip, "name": f"WLED {host}"})
                except Exception:
                    continue
        finally:
            socket.setdefaulttimeout(None)
        return results

    # ------------------------------------------------------------- sending
    def _loop(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                latest = self._latest
                devices = [dict(d) for d in self._devices if d.get("enabled", True)]
            if latest is not None:
                for dev in devices:
                    if self._last_sent.get(dev["id"]) == latest:
                        continue
                    ok, err = self._send(dev, latest[0], latest[1])
                    with self._lock:
                        self._status[dev["id"]] = {"online": ok, "error": err,
                                                   "last_sent": time.strftime("%I:%M:%S %p")}
                    if ok:
                        self._last_sent[dev["id"]] = latest
                    else:
                        # back off briefly on failures by remembering attempt time only
                        self._last_sent[dev["id"]] = latest
            self._stop.wait(SEND_INTERVAL_S)

    @staticmethod
    def _send(dev: Dict[str, Any], rgb: RGB, brightness_pct: int) -> Tuple[bool, Optional[str]]:
        scale = max(0.0, min(1.0, brightness_pct / 100.0))
        try:
            if dev["kind"] == "wled":
                if dev.get("protocol") == "udp":
                    ExternalLEDBridge._send_wled_udp(dev["ip"], rgb, scale)
                else:
                    ExternalLEDBridge._send_wled_json(dev["ip"], rgb, scale)
            else:
                ExternalLEDBridge._send_govee(dev["ip"], rgb, brightness_pct)
            return True, None
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"

    @staticmethod
    def _send_wled_json(ip: str, rgb: RGB, scale: float) -> None:
        body = json.dumps({
            "on": scale > 0,
            "bri": int(round(scale * 255)),
            "transition": 0,
            "lor": 1,  # realtime override: live colors win until the stream pauses
            "seg": [{"col": [[int(rgb[0]), int(rgb[1]), int(rgb[2])]]}],
        }).encode()
        req = urllib.request.Request(f"http://{ip}/json/state", data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=NET_TIMEOUT_S) as resp:
            resp.read(64)

    @staticmethod
    def _send_wled_udp(ip: str, rgb: RGB, scale: float, leds: int = 1) -> None:
        # DRGB protocol: [2, timeout_seconds, R, G, B, ...]
        r, g, b = (int(round(c * scale)) for c in rgb)
        packet = bytes([2, 2]) + bytes([r, g, b]) * max(1, leds)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(NET_TIMEOUT_S)
            s.sendto(packet, (ip, WLED_UDP_PORT))

    @staticmethod
    def _send_govee(ip: str, rgb: RGB, brightness_pct: int) -> None:
        color = {"msg": {"cmd": "colorwc", "data": {"color": {"r": int(rgb[0]), "g": int(rgb[1]), "b": int(rgb[2])},
                                                    "colorTemInKelvin": 0}}}
        bri = {"msg": {"cmd": "brightness", "data": {"value": int(max(0, min(100, brightness_pct)))}}}
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(NET_TIMEOUT_S)
            s.sendto(json.dumps(color).encode(), (ip, GOVEE_CONTROL_PORT))
            s.sendto(json.dumps(bri).encode(), (ip, GOVEE_CONTROL_PORT))
