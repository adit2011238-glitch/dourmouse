"""The signed-in Chrome mirror: input translation and the WebSocket framing (no Chrome needed)."""

import pytest

from dourmouse.os_api import ApiError, chrome_mirror as cm


def test_mouse_click_becomes_press_with_button():
    (method, p), = cm.build_input({"kind": "mouse", "type": "down", "x": 10, "y": 20, "button": 0})
    assert method == "Input.dispatchMouseEvent" and p["type"] == "mousePressed" and p["button"] == "left" and p["clickCount"] == 1


def test_mouse_move_has_no_button():
    (_, p), = cm.build_input({"kind": "mouse", "type": "move", "x": 1, "y": 2})
    assert p["type"] == "mouseMoved" and p["button"] == "none" and p["clickCount"] == 0


def test_wheel_and_text_and_nav():
    (_, p), = cm.build_input({"kind": "wheel", "x": 5, "y": 6, "dy": 120})
    assert p["type"] == "mouseWheel" and p["deltaY"] == 120
    assert cm.build_input({"kind": "text", "text": "hi"}) == [("Input.insertText", {"text": "hi"})]
    assert cm.build_input({"kind": "nav", "action": "url", "url": "https://mail.google.com"})[0][0] == "Page.navigate"


def test_key_with_ctrl_sends_no_text():
    (_, p), = cm.build_input({"kind": "key", "type": "down", "key": "a", "text": "a", "ctrl": True})
    assert "text" not in p and p["modifiers"] == 2
    (_, p), = cm.build_input({"kind": "key", "type": "down", "key": "a", "text": "a"})
    assert p["text"] == "a"


@pytest.mark.parametrize("body", [
    {"kind": "nav", "action": "url", "url": "file:///etc/passwd"},
    {"kind": "nav", "action": "url", "url": "javascript:alert(1)"},
    {"kind": "mouse", "type": "wiggle"},
    {"kind": "nope"},
    {"kind": "text", "text": ""},
])
def test_refuses_bad_input(body):
    with pytest.raises(ApiError):
        cm.build_input(body)


def test_frame_roundtrip_through_a_socket_pair():
    import socket
    a, b = socket.socketpair()
    try:
        frame = cm.encode_frame('{"id":1}')
        assert frame[0] == 0x81 and frame[1] & 0x80  # client frames are masked
        # a server frame (unmasked) is read back whole, including the 126-length form
        text = "x" * 300
        b.sendall(bytes([0x81, 126]) + len(text).to_bytes(2, "big") + text.encode())
        assert cm.read_message(a) == text
    finally:
        a.close()
        b.close()


def test_frame_route_refuses_when_chrome_has_no_control_port(monkeypatch):
    monkeypatch.setattr(cm.chrome_profile, "live_port", lambda *a, **k: None)
    with pytest.raises(ApiError) as e:
        cm.frame()
    assert e.value.status == 409


def test_new_tab_uses_put_because_chrome_refuses_get(monkeypatch):
    """Chrome 111+ answers /json/new only to PUT; a GET got 405 and the new tab never opened."""
    from dourmouse.os_api import chrome_mirror as m

    seen = []
    monkeypatch.setattr(m, "_port", lambda: 1234)
    monkeypatch.setattr(m, "_http", lambda port, path, method="GET": seen.append((path, method)) or {})
    assert m.send_input({"kind": "tab", "action": "new"}) == {"ok": True}
    assert seen == [("/json/new?about:blank", "PUT")]


def test_a_chrome_with_no_tab_gets_one_instead_of_an_error(monkeypatch):
    from dourmouse.os_api import chrome_mirror as m

    shown = [[], [{"id": "T1", "type": "page", "url": "about:blank", "title": ""}]]
    made = []
    monkeypatch.setattr(m, "pages", lambda port: shown.pop(0) if len(shown) > 1 else shown[0])
    monkeypatch.setattr(m, "_http", lambda port, path, method="GET": made.append((path, method)) or {})
    monkeypatch.setattr(m, "_Session", lambda port, target: type("S", (), {"port": port, "target": target, "close": lambda self: None})())
    monkeypatch.setattr(m, "_SESSION", None)
    _sess, tabs = m._session(1234, None)
    assert made == [("/json/new?about:blank", "PUT")] and tabs[0]["id"] == "T1"


def test_browser_open_in_its_own_window_asks_the_shell_for_the_display(monkeypatch):
    from dourmouse import browser_agent as b

    sent = []
    monkeypatch.setattr(b, "_electron_pane_configured", lambda: (1, 2))
    monkeypatch.setattr(b, "_pane_bridge_json", lambda port, path, body: sent.append((port, path, body)) or (200, {"ok": True}))
    out = b.browser_open({"url": "https://example.com", "display": "other", "signed_in": False})
    assert sent == [(2, "/window", {"url": "https://example.com", "display": "other", "fullscreen": False})]
    assert out.startswith("OPENED") and "other" in out
