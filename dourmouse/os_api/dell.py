"""Backend for the Dell library screen: is the home server reachable, and open one of its shares.

The Dell is reached over Tailscale only. ``status`` makes plain TCP connections to the four web services and
sends nothing, so no sign-in is involved. The two Samba shares cannot be shown inside a web page, so
``open-share`` asks Finder to mount one; macOS asks for the password itself and Dourmouse never sees it.
The request names a share from a fixed list, never an address.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from . import ApiError, Request, route

DEFAULT_HOST = "100.73.24.117"
SERVICES = (("films", 8096), ("audiobooks", 13378), ("books", 8083), ("wikipedia", 8080))
SHARES = ("media", "mac-archive")
SMB_PORT = 445
TIMEOUT_SECONDS = 1.5


def dell_host() -> str:
    return os.environ.get("DOURMOUSE_DELL_HOST", "").strip() or DEFAULT_HOST


def _listening(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=TIMEOUT_SECONDS):
            return True
    except OSError:
        return False


@route("GET", "/api/os/dell/status")
def status(_req: Request) -> tuple[int, dict[str, Any]]:
    host = dell_host()
    ports = [port for _, port in SERVICES] + [SMB_PORT]
    with ThreadPoolExecutor(max_workers=len(ports)) as pool:
        up = list(pool.map(lambda port: _listening(host, port), ports))
    services = [
        {"id": name, "url": f"http://{host}:{port}/", "up": ok}
        for (name, port), ok in zip(SERVICES, up, strict=False)  # up also ends with the SMB port
    ]
    return 200, {
        "ok": True,
        "host": host,
        "reachable": any(up),
        "services": services,
        "files": {"up": up[-1], "shares": [{"name": s, "url": f"smb://{host}/{s}"} for s in SHARES]},
    }


@route("POST", "/api/os/dell/open-share")
def open_share(req: Request) -> tuple[int, dict[str, Any]]:
    share = str(req.body.get("share") or "")
    if share not in SHARES:
        raise ApiError(400, "unknown share")
    if sys.platform != "darwin":
        raise ApiError(400, "opening a share needs macOS")
    host = dell_host()
    if not _listening(host, SMB_PORT):
        raise ApiError(503, "the Dell is not reachable")
    done = subprocess.run(["/usr/bin/open", f"smb://{host}/{share}"], capture_output=True, text=True, encoding="utf-8", timeout=15, check=False)
    if done.returncode != 0:
        raise ApiError(502, done.stderr.strip() or "Finder could not open the share")
    return 200, {"ok": True, "share": share}
