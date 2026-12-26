"""Mirror of the signed-in Dourmouse Chrome inside the Browser page.

Google refuses sign-in inside an embedded browser, so the signed-in session lives in a real Chrome (the Dourmouse
Chrome, ``chrome_profile.py``). This module lets the Browser page show that Chrome and drive it without a second
window: it reads frames over the DevTools protocol (``Page.captureScreenshot``) and forwards the owner's mouse, wheel
and keyboard back (``Input.dispatch*``). Nothing is rendered by Dourmouse itself, so Google still sees plain Chrome.

Only the control port that ``chrome_profile.live_port`` has verified is ever used, and only on 127.0.0.1. When Chrome
is not open with its control port the routes answer 409 with a plain reason; nothing is started here.

Routes (owner only, like the rest of ``/api/os/``):

* ``GET  /api/os/browser/mirror``: one frame (base64 JPEG), the page size, the tabs.
* ``POST /api/os/browser/mirror/input``: ``{"kind": "mouse"|"wheel"|"key"|"text"|"nav"|"tab", ...}``.

The WebSocket client below is a few dozen lines of stdlib so the app gains no dependency.
"""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import threading
import urllib.error
import urllib.request
from typing import Any

from dourmouse import chrome_profile

from . import ApiError, Request, route

_TIMEOUT = 8.0
_LOCK = threading.Lock()
_SESSION: "_Session | None" = None

_MOUSE_TYPES = {"down": "mousePressed", "up": "mouseReleased", "move": "mouseMoved"}
_BUTTONS = {0: "left", 1: "middle", 2: "right"}


class MirrorError(Exception):
    pass


# ---- a minimal client WebSocket (RFC 6455), text frames only ----------------------------------------------


def _mask(data: bytes, key: bytes) -> bytes:
    return bytes(b ^ key[i % 4] for i, b in enumerate(data))


def encode_frame(text: str) -> bytes:
    """A masked client text frame carrying ``text``."""
    payload = text.encode("utf-8")
    head = bytearray([0x81])
    n = len(payload)
    if n < 126:
        head.append(0x80 | n)
    elif n < 65536:
        head.append(0x80 | 126)
        head += struct.pack(">H", n)
    else:
        head.append(0x80 | 127)
        head += struct.pack(">Q", n)
    key = os.urandom(4)
    return bytes(head) + key + _mask(payload, key)


def _read_exact(sock: socket.socket, n: int) -> bytes:
    out = bytearray()
    while len(out) < n:
        chunk = sock.recv(n - len(out))
        if not chunk:
            raise MirrorError("Chrome closed the control connection.")
        out += chunk
    return bytes(out)


def read_message(sock: socket.socket) -> str:
    """The next complete text message (continuation frames joined; pings answered by ignoring)."""
    parts: list[bytes] = []
    while True:
        b1, b2 = _read_exact(sock, 2)
        opcode = b1 & 0x0F
        fin = bool(b1 & 0x80)
        n = b2 & 0x7F
        if n == 126:
            n = struct.unpack(">H", _read_exact(sock, 2))[0]
        elif n == 127:
            n = struct.unpack(">Q", _read_exact(sock, 8))[0]
        data = _read_exact(sock, n)  # server frames are never masked
        if opcode == 0x8:
            raise MirrorError("Chrome closed the control connection.")
        if opcode in (0x9, 0xA):
            continue
        parts.append(data)
        if fin:
            return b"".join(parts).decode("utf-8", errors="replace")


class _Session:
    """One WebSocket to one page of the Dourmouse Chrome. Calls are serialised by the module lock."""

    def __init__(self, port: int, target: str) -> None:
        self.port = port
        self.target = target
        self._id = 0
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=_TIMEOUT)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(
            (f"GET /devtools/page/{target} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
             f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(1024)
            if not chunk:
                raise MirrorError("Chrome refused the control connection.")
            head += chunk
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise MirrorError("Chrome refused the control connection.")

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._id += 1
        mid = self._id
        self.sock.sendall(encode_frame(json.dumps({"id": mid, "method": method, "params": params or {}})))
        while True:
            msg = json.loads(read_message(self.sock))
            if msg.get("id") == mid:  # events and other replies are skipped
                if "error" in msg:
                    raise MirrorError(str(msg["error"].get("message", "Chrome refused the command.")))
                return msg.get("result", {})

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def _http(port: int, path: str, method: str = "GET") -> Any:
    """Chrome 111+ answers ``/json/new`` only to PUT (a GET gets 405), which is why a new tab never opened."""
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            body = resp.read()
    except (urllib.error.URLError, OSError) as exc:
        raise MirrorError("The Dourmouse Chrome did not answer on its control port.") from exc
    try:
        return json.loads(body)
    except ValueError:
        return body.decode("utf-8", errors="replace")


def pages(port: int) -> list[dict[str, Any]]:
    """The real tabs, front-most first (Chrome lists them most recently used first)."""
    return [t for t in _http(port, "/json/list") if t.get("type") == "page" and not str(t.get("url", "")).startswith("devtools://")]


def _port() -> int:
    live = chrome_profile.live_port()
    if live is None:
        raise ApiError(409, "The Dourmouse Chrome is not open with its control port. Use Connect the AI first.")
    return live[0]


def _session(port: int, target: str | None) -> tuple["_Session", list[dict[str, Any]]]:
    """The session for ``target`` (default: the front-most tab), reconnecting when the tab or port changed."""
    global _SESSION
    tabs = pages(port)
    if not tabs:  # a Chrome with no window open: open a blank tab instead of showing an error
        _http(port, "/json/new?about:blank", "PUT")
        tabs = pages(port)
    if not tabs:
        raise ApiError(409, "The Dourmouse Chrome has no tab open.")
    wanted = target if target and any(t["id"] == target for t in tabs) else tabs[0]["id"]
    if _SESSION is not None and (_SESSION.port != port or _SESSION.target != wanted):
        _SESSION.close()
        _SESSION = None
    if _SESSION is None:
        _SESSION = _Session(port, wanted)
    return _SESSION, tabs


def _drop() -> None:
    global _SESSION
    if _SESSION is not None:
        _SESSION.close()
        _SESSION = None


def _tabs_model(tabs: list[dict[str, Any]], active: str) -> list[dict[str, Any]]:
    return [{"id": t["id"], "title": str(t.get("title", ""))[:120], "url": str(t.get("url", "")), "active": t["id"] == active}
            for t in tabs]


def frame(target: str | None = None) -> dict[str, Any]:
    port = _port()
    with _LOCK:
        try:
            sess, tabs = _session(port, target)
            shot = sess.call("Page.captureScreenshot", {"format": "jpeg", "quality": 60, "fromSurface": True})
            metrics = sess.call("Page.getLayoutMetrics")
        except (MirrorError, OSError) as exc:
            _drop()
            raise ApiError(409, str(exc) or "The Dourmouse Chrome did not answer.") from exc
    vp = metrics.get("cssVisualViewport") or metrics.get("visualViewport") or {}
    return {"ok": True, "image": shot.get("data", ""), "width": vp.get("clientWidth", 0), "height": vp.get("clientHeight", 0),
            "tabs": _tabs_model(tabs, sess.target), "target": sess.target}


def _num(body: dict[str, Any], key: str, default: float = 0.0) -> float:
    try:
        return float(body.get(key, default))
    except (TypeError, ValueError):
        return default


def _modifiers(body: dict[str, Any]) -> int:
    return (1 if body.get("alt") else 0) | (2 if body.get("ctrl") else 0) | (4 if body.get("meta") else 0) | (8 if body.get("shift") else 0)


def build_input(body: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """The DevTools commands for one input message, or raises ApiError. Pure, so it is testable."""
    kind = str(body.get("kind", ""))
    mods = _modifiers(body)
    if kind == "mouse":
        mtype = _MOUSE_TYPES.get(str(body.get("type", "")))
        if mtype is None:
            raise ApiError(400, "mouse type must be down, up or move")
        button = _BUTTONS.get(int(_num(body, "button")), "left")
        return [("Input.dispatchMouseEvent", {"type": mtype, "x": _num(body, "x"), "y": _num(body, "y"), "button": button if mtype != "mouseMoved" else "none",
                                             "clickCount": 1 if mtype != "mouseMoved" else 0, "modifiers": mods})]
    if kind == "wheel":
        return [("Input.dispatchMouseEvent", {"type": "mouseWheel", "x": _num(body, "x"), "y": _num(body, "y"),
                                             "deltaX": _num(body, "dx"), "deltaY": _num(body, "dy"), "modifiers": mods})]
    if kind == "key":
        ktype = {"down": "keyDown", "up": "keyUp"}.get(str(body.get("type", "")))
        if ktype is None:
            raise ApiError(400, "key type must be down or up")
        text = str(body.get("text", ""))
        params: dict[str, Any] = {"type": ktype if not text or ktype == "keyUp" else "keyDown", "key": str(body.get("key", ""))[:32],
                                  "code": str(body.get("code", ""))[:32], "modifiers": mods,
                                  "windowsVirtualKeyCode": int(_num(body, "keyCode"))}
        if text and ktype == "keyDown" and not (mods & 6):
            params["text"] = text[:8]
        return [("Input.dispatchKeyEvent", params)]
    if kind == "text":
        text = str(body.get("text", ""))
        if not text:
            raise ApiError(400, "text is empty")
        return [("Input.insertText", {"text": text[:4000]})]
    if kind == "nav":
        action = str(body.get("action", ""))
        if action == "url":
            url = str(body.get("url", "")).strip()
            if not url.lower().startswith(("http://", "https://")):
                raise ApiError(400, "only http and https addresses open here")
            return [("Page.navigate", {"url": url})]
        if action in ("back", "forward"):
            return [("Runtime.evaluate", {"expression": f"history.{action}()"})]
        if action == "reload":
            return [("Page.reload", {})]
        raise ApiError(400, "nav action must be url, back, forward or reload")
    raise ApiError(400, "kind must be mouse, wheel, key, text, nav or tab")


def send_input(body: dict[str, Any]) -> dict[str, Any]:
    port = _port()
    if str(body.get("kind", "")) == "tab":
        with _LOCK:
            action = str(body.get("action", ""))
            tid = str(body.get("id", ""))
            try:
                if action == "new":
                    _http(port, "/json/new?about:blank", "PUT")
                elif action in ("activate", "close") and any(t["id"] == tid for t in pages(port)):
                    _http(port, f"/json/{'activate' if action == 'activate' else 'close'}/{tid}")
                else:
                    raise ApiError(400, "tab action must be new, activate or close, with a real tab id")
            except MirrorError as exc:
                raise ApiError(409, str(exc)) from exc
            if action != "new":
                _drop()
        return {"ok": True}
    commands = build_input(body)
    with _LOCK:
        try:
            sess, _tabs = _session(port, str(body.get("target") or "") or None)
            for method, params in commands:
                sess.call(method, params)
        except (MirrorError, OSError) as exc:
            _drop()
            raise ApiError(409, str(exc) or "The Dourmouse Chrome did not answer.") from exc
    return {"ok": True}


@route("GET", "/api/os/browser/mirror")
def mirror_frame(req: Request) -> tuple[int, dict[str, Any]]:
    return 200, frame(req.arg("target") or None)


@route("POST", "/api/os/browser/mirror/input")
def mirror_input(req: Request) -> tuple[int, dict[str, Any]]:
    return 200, send_input(req.body)
