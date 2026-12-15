"""Read a page in the phone's Chrome through Chrome's DevTools socket, with no browser library and no model call.

Chrome hides web content from Android's control tree, so a screenshot used to be described by a model (slow, and it
loses text). The DevTools socket gives the page text itself in about a second. It is reached with
``adb forward tcp:0 localabstract:chrome_devtools_remote``, which picks a free port on this Mac and is removed again
afterwards. Only the tab the caller names is read, and only its text, never its cookies, storage or network.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import socket
import struct
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import Any

from dourmouse.app_driver.errors import AppDriverError
from dourmouse.phone_driver import adb

SOCKET_NAME = "chrome_devtools_remote"
MAX_TEXT = 60_000


@contextlib.contextmanager
def forwarded(serial: str, runner: Any = None) -> Iterator[int]:
    """A free Mac port that reaches Chrome's DevTools socket on the phone, removed on exit."""
    kw = {} if runner is None else {"runner": runner}
    out = adb.run(["forward", "tcp:0", f"localabstract:{SOCKET_NAME}"], serial=serial, **kw).strip().splitlines()
    try:
        port = int(out[-1])
    except (ValueError, IndexError) as exc:
        raise AppDriverError("failed", "adb did not give a DevTools port") from exc
    try:
        yield port
    finally:
        with contextlib.suppress(AppDriverError):
            adb.run(["forward", "--remove", f"tcp:{port}"], serial=serial, **kw)


def tabs(port: int, timeout: float = 5.0) -> list[dict[str, Any]]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=timeout) as resp:  # noqa: S310
            data = json.load(resp)
    except (OSError, ValueError, urllib.error.URLError) as exc:
        raise AppDriverError("failed", f"Chrome's DevTools did not answer: {exc}") from exc
    return [t for t in data if t.get("type") == "page"]


def close_tab(port: int, tab_id: str) -> None:
    if not tab_id.isalnum():
        raise AppDriverError("invalid", "unusable tab id")
    with contextlib.suppress(OSError, urllib.error.URLError):
        urllib.request.urlopen(f"http://127.0.0.1:{port}/json/close/{tab_id}", timeout=5).read()  # noqa: S310


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise AppDriverError("failed", "the DevTools connection closed")
        buf += chunk
    return buf


def _send(sock: socket.socket, text: str) -> None:
    payload = text.encode()
    mask = os.urandom(4)
    n = len(payload)
    head = b"\x81" + (bytes([0x80 | n]) if n < 126 else b"\xfe" + struct.pack(">H", n) if n < 65536 else b"\xff" + struct.pack(">Q", n))
    sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))


def _recv(sock: socket.socket, limit: int = 4_000_000) -> str:
    data = b""
    while True:
        b1, b2 = _recv_exact(sock, 2)
        n = b2 & 0x7F
        if n == 126:
            n = struct.unpack(">H", _recv_exact(sock, 2))[0]
        elif n == 127:
            n = struct.unpack(">Q", _recv_exact(sock, 8))[0]
        if n > limit:
            raise AppDriverError("failed", "the page answer was too large")
        body = _recv_exact(sock, n)
        opcode = b1 & 0x0F
        if opcode in (8,):
            raise AppDriverError("failed", "the DevTools connection was closed")
        if opcode in (9, 10):
            continue
        data += body
        if b1 & 0x80:
            return data.decode("utf-8", "replace")


def evaluate(port: int, tab_id: str, expression: str, timeout: float = 8.0) -> Any:
    """Run one read-only expression in the tab and return its value."""
    if not tab_id.isalnum():
        raise AppDriverError("invalid", "unusable tab id")
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    except OSError as exc:
        raise AppDriverError("failed", f"could not reach Chrome's DevTools: {exc}") from exc
    with sock:
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall((f"GET /devtools/page/{tab_id} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            head += _recv_exact(sock, 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise AppDriverError("failed", "Chrome refused the DevTools connection")
        _send(sock, json.dumps({"id": 1, "method": "Runtime.evaluate", "params": {"expression": expression, "returnByValue": True}}))
        for _ in range(50):
            msg = json.loads(_recv(sock))
            if msg.get("id") == 1:
                result = msg.get("result", {})
                if "exceptionDetails" in result:
                    raise AppDriverError("failed", "the page could not be read")
                return result.get("result", {}).get("value")
    raise AppDriverError("failed", "no answer from the page")


def page_text(port: int, tab_id: str) -> str:
    text = evaluate(port, tab_id, "document.body ? document.body.innerText : ''")
    return text[:MAX_TEXT] if isinstance(text, str) else ""


_CHROME_NOISE = {"ai mode", "all", "images", "videos", "news", "forums", "shopping", "short videos", "books", "web", "maps",
                 "flights", "finance", "search tools", "feedback", "search results", "more", "sign in", "settings", "tools"}


def clean_results(text: str, limit: int = 80) -> list[str]:
    """Google page text without its menu chips ("All", "Images"), source counts ("+2") and blank or repeated lines."""
    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.lower() in _CHROME_NOISE or re.fullmatch(r"\+\d+", line) or line in lines:
            continue
        lines.append(line[:200])
    return lines[:limit]
