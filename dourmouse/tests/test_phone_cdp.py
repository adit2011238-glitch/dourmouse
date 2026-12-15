"""Reading a phone Chrome tab through DevTools: a tiny local server stands in for Chrome."""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import threading
import types

import pytest

from dourmouse.app_driver.errors import AppDriverError
from dourmouse.phone_driver import adb, cdp

GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _serve(listener, text):
    conn, _ = listener.accept()
    with conn:
        req = b""
        while b"\r\n\r\n" not in req:
            req += conn.recv(1024)
        key = [ln for ln in req.split(b"\r\n") if ln.lower().startswith(b"sec-websocket-key")][0].split(b":")[1].strip()
        accept = base64.b64encode(hashlib.sha1(key + GUID).digest())  # noqa: S324
        conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n")
        head = conn.recv(2)
        n = head[1] & 0x7F
        if n == 126:
            n = struct.unpack(">H", conn.recv(2))[0]
        mask = conn.recv(4)
        body = b""
        while len(body) < n:
            body += conn.recv(n - len(body))
        sent = json.loads(bytes(b ^ mask[i % 4] for i, b in enumerate(body)))
        assert sent["method"] == "Runtime.evaluate"
        reply = json.dumps({"id": sent["id"], "result": {"result": {"type": "string", "value": text}}}).encode()
        frame = b"\x81" + (bytes([len(reply)]) if len(reply) < 126 else b"\x7e" + struct.pack(">H", len(reply)) if len(reply) < 65536 else b"\x7f" + struct.pack(">Q", len(reply)))
        conn.sendall(frame + reply)


@pytest.mark.parametrize("text", ["short answer", "line\n" * 400])
def test_page_text_is_read_over_the_devtools_socket(text):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    threading.Thread(target=_serve, args=(listener, text), daemon=True).start()
    assert cdp.page_text(listener.getsockname()[1], "ABC123") == text
    listener.close()


def test_a_tab_id_that_is_not_plain_is_refused():
    with pytest.raises(AppDriverError):
        cdp.evaluate(1, "../../etc", "1")
    with pytest.raises(AppDriverError):
        cdp.close_tab(1, "a/b")


def test_the_forward_is_removed_even_when_the_read_fails(monkeypatch):
    calls = []

    def runner(cmd, **kw):
        calls.append(cmd[1:])
        return types.SimpleNamespace(stdout="54321\n" if "tcp:0" in cmd else "", stderr="", returncode=0)

    monkeypatch.setattr(adb, "find_adb", lambda: "/fake/adb")
    with pytest.raises(RuntimeError), cdp.forwarded("SER1", runner) as port:
        assert port == 54321
        raise RuntimeError("read failed")
    assert ["-s", "SER1", "forward", "--remove", "tcp:54321"] in calls


def test_google_page_text_loses_its_menu_chips_and_source_counts():
    from dourmouse.phone_driver.driver import clean_results

    text = "AI Mode\nAll\nImages\nVideos\nSearch Results\nAI Overview\nMars has two moons.\n \n+2\nMars has two moons.\nPhobos and Deimos\n"
    assert clean_results(text) == ["AI Overview", "Mars has two moons.", "Phobos and Deimos"]
