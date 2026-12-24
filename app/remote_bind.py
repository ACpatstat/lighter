"""Lighter remote access over Tailscale.

Lighter itself always listens on 127.0.0.1:8742 only. This module adds a second
listener bound ONLY to this PC's Tailscale IPv4 (100.64.0.0/10, CGNAT range) on
port 8742, served by the same uvicorn server. It never binds 0.0.0.0 or a LAN /
Wi-Fi address. If Tailscale is not up yet (e.g. at boot), a background watcher
keeps checking and attaches the Tailscale listener as soon as the address
appears, and re-attaches if the Tailscale IP changes.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import shutil
import socket
import subprocess
import threading
from typing import Any, Dict, List, Optional

import uvicorn

logger = logging.getLogger("lighter.remote")

PORT = 8742
LOCAL_HOST = "127.0.0.1"
TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")
WATCH_INTERVAL_S = 10.0

_lock = threading.Lock()
remote_status: Dict[str, Any] = {
    "local_url": "http://127.0.0.1:8742",
    "tailscale_ip": None,
    "tailscale_url": None,
    "tailscale_bound": False,
    "last_error": None,
}


def is_tailscale_ipv4(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip.strip())
    except ValueError:
        return False
    return addr.version == 4 and addr in TAILSCALE_NET


def _tailscale_exe_candidates() -> List[str]:
    cands: List[str] = []
    found = shutil.which("tailscale")
    if found:
        cands.append(found)
    if os.name == "nt":
        for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
            if base:
                cands.append(os.path.join(base, "Tailscale", "tailscale.exe"))
    else:
        cands += ["/usr/bin/tailscale", "/usr/local/bin/tailscale"]
    return cands


def _run(cmd: List[str], timeout: float = 5.0) -> str:
    kwargs: Dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kwargs)
    except Exception:
        return ""
    return out.stdout or ""


def _windows_tailscale_adapter_ips() -> List[str]:
    # Parse ipconfig output and return IPv4 addresses on adapters named Tailscale.
    text = _run(["ipconfig"])
    ips: List[str] = []
    in_ts = False
    for raw in text.splitlines():
        line = raw.rstrip()
        if line and not line[0].isspace():
            in_ts = "tailscale" in line.lower()
            continue
        if in_ts and "IPv4" in line and ":" in line:
            ip = line.split(":")[-1].strip()
            if is_tailscale_ipv4(ip):
                ips.append(ip)
    return ips


def _local_ipv4s() -> List[str]:
    ips: List[str] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    return ips


def detect_tailscale_ipv4() -> Optional[str]:
    # Return this machine's Tailscale IPv4, or None if Tailscale is not up.
    for exe in _tailscale_exe_candidates():
        if not os.path.exists(exe) and not shutil.which(exe):
            continue
        for line in _run([exe, "ip", "-4"]).splitlines():
            ip = line.strip()
            if is_tailscale_ipv4(ip):
                return ip
    if os.name == "nt":
        ips = _windows_tailscale_adapter_ips()
        if ips:
            return ips[0]
    for ip in _local_ipv4s():
        if is_tailscale_ipv4(ip):
            return ip
    return None


def make_listen_socket(host: str, port: int = PORT) -> socket.socket:
    if host != LOCAL_HOST and not is_tailscale_ipv4(host):
        raise ValueError(
            "Refusing to bind Lighter to %r: only 127.0.0.1 or a Tailscale 100.64.0.0/10 address is allowed" % (host,)
        )
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
        sock.listen(2048)
    except OSError:
        sock.close()
        raise
    sock.set_inheritable(True)
    return sock


def get_remote_status() -> Dict[str, Any]:
    with _lock:
        return dict(remote_status)


class TailscaleAwareServer(uvicorn.Server):
    # uvicorn.Server that can attach an extra listener on the Tailscale IP later.

    def __init__(self, config: uvicorn.Config, initial_ts_ip: Optional[str] = None) -> None:
        super().__init__(config)
        self._ts_ip: Optional[str] = initial_ts_ip
        self._ts_server: Optional[Any] = None
        self._ts_sock: Optional[socket.socket] = None
        self._watch_task: Optional[asyncio.Task] = None
        self._initial_pending = initial_ts_ip is not None

    def _protocol_factory(self, _loop: Optional[asyncio.AbstractEventLoop] = None) -> asyncio.Protocol:
        return self.config.http_protocol_class(  # type: ignore[call-arg]
            config=self.config,
            server_state=self.server_state,
            app_state=self.lifespan.state,
            _loop=_loop,
        )

    async def _attach(self, ip: str) -> None:
        sock = make_listen_socket(ip, PORT)
        loop = asyncio.get_running_loop()
        try:
            server = await loop.create_server(
                self._protocol_factory, sock=sock, ssl=self.config.ssl, backlog=self.config.backlog
            )
        except Exception:
            sock.close()
            raise
        self.servers.append(server)
        self._ts_server, self._ts_sock, self._ts_ip = server, sock, ip
        with _lock:
            remote_status.update(
                tailscale_ip=ip, tailscale_url="http://%s:%s" % (ip, PORT), tailscale_bound=True, last_error=None
            )
        logger.info("Lighter remote listening on Tailscale http://%s:%s", ip, PORT)

    async def _detach(self) -> None:
        if self._ts_server is not None:
            self._ts_server.close()
            try:
                self.servers.remove(self._ts_server)
            except ValueError:
                pass
        if self._ts_sock is not None:
            try:
                self._ts_sock.close()
            except Exception:
                pass
        self._ts_server = self._ts_sock = None
        self._ts_ip = None
        with _lock:
            remote_status.update(tailscale_ip=None, tailscale_url=None, tailscale_bound=False)

    def _adopt_initial(self, sockets: Optional[List[socket.socket]]) -> None:
        # The Tailscale socket passed to run() is already served by uvicorn; track it
        # so the watcher can notice if that address later disappears or changes.
        if not self._initial_pending or not sockets:
            return
        self._initial_pending = False
        for sock, srv in zip(sockets, getattr(self, "servers", [])):
            try:
                host = sock.getsockname()[0]
            except Exception:
                continue
            if host == self._ts_ip:
                self._ts_server, self._ts_sock = srv, sock
                return
        self._ts_ip = None

    async def _check_once(self) -> None:
        ip = await asyncio.to_thread(detect_tailscale_ipv4)
        if ip == self._ts_ip:
            return
        if self._ts_ip is not None:
            await self._detach()
        if ip is None:
            return
        try:
            await self._attach(ip)
        except OSError as exc:
            with _lock:
                remote_status.update(tailscale_ip=ip, tailscale_url=None, tailscale_bound=False, last_error=str(exc))
            logger.warning("Could not bind Lighter to Tailscale %s:%s: %s", ip, PORT, exc)

    async def _watch(self) -> None:
        while not self.should_exit:
            await asyncio.sleep(WATCH_INTERVAL_S)
            if self.should_exit:
                break
            try:
                await self._check_once()
            except Exception as exc:  # never let the watcher kill the server
                logger.warning("Tailscale watcher error: %s", exc)

    async def startup(self, sockets: Optional[List[socket.socket]] = None) -> None:
        await super().startup(sockets=sockets)
        if self.started:
            self._adopt_initial(sockets)
            self._watch_task = asyncio.create_task(self._watch())

    async def shutdown(self, sockets: Optional[List[socket.socket]] = None) -> None:
        if self._watch_task is not None:
            self._watch_task.cancel()
        if self._ts_server is not None and sockets and self._ts_sock in sockets:
            # initial socket is closed by uvicorn itself
            self._ts_server = None
        await self._detach()
        await super().shutdown(sockets=sockets)


def serve() -> None:
    # Run Lighter on 127.0.0.1:8742 plus the Tailscale IP:8742 when available.
    from .main import app as fastapi_app

    config = uvicorn.Config(fastapi_app, host=LOCAL_HOST, port=PORT, log_config=None)
    sockets: List[socket.socket] = [make_listen_socket(LOCAL_HOST, PORT)]
    ts_ip = detect_tailscale_ipv4()
    if ts_ip:
        try:
            sockets.append(make_listen_socket(ts_ip, PORT))
        except OSError as exc:
            with _lock:
                remote_status.update(tailscale_ip=ts_ip, tailscale_bound=False, last_error=str(exc))
            logger.warning("Tailscale bind %s:%s failed at startup (%s); continuing on loopback only", ts_ip, PORT, exc)
            ts_ip = None
    if ts_ip:
        with _lock:
            remote_status.update(
                tailscale_ip=ts_ip, tailscale_url="http://%s:%s" % (ts_ip, PORT), tailscale_bound=True, last_error=None
            )
    server = TailscaleAwareServer(config, initial_ts_ip=ts_ip)
    server.run(sockets=sockets)
