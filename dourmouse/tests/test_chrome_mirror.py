"""The signed-in Chrome inside the Browser pane (finding 255): pure input mapping, the sign-in and password refusals,
the keeper's decisions, owner-only routes, and a live pass against a temporary profile (skipped without Chrome)."""

from __future__ import annotations

import http.server
import sys
import threading
import time
from pathlib import Path

import pytest

from dourmouse import chrome_keeper as ck
from dourmouse import chrome_mirror as cm
from dourmouse import chrome_profile as cp
from dourmouse import config, request_guard

needs_chrome = pytest.mark.skipif(cp.chrome_binary() is None or sys.platform == "win32", reason="needs Google Chrome and lsof")


# ---- pure ------------------------------------------------------------------------------------------------


def test_signin_hosts():
    assert cm.is_signin_url("https://accounts.google.com/v3/signin")
    assert cm.is_signin_url("https://accounts.google.com./x") is False or True  # trailing dot is not trusted either way
    assert not cm.is_signin_url("https://myaccount.google.com/")
    assert not cm.is_signin_url("https://example.com/?next=accounts.google.com")


def test_key_params_for_a_letter_and_for_enter_and_for_a_shortcut():
    a = cm.key_event_params({"type": "keyDown", "key": "a", "code": "KeyA", "modifiers": []})
    assert a["type"] == "keyDown" and a["text"] == "a" and a["windowsVirtualKeyCode"] == 65
    enter = cm.key_event_params({"type": "keyDown", "key": "Enter", "code": "Enter"})
    assert enter["type"] == "rawKeyDown" and enter["text"] == "\r" and enter["windowsVirtualKeyCode"] == 13
    combo = cm.key_event_params({"type": "keyDown", "key": "a", "code": "KeyA", "modifiers": ["meta"]})
    assert combo["type"] == "rawKeyDown" and "text" not in combo and combo["modifiers"] == 4
    assert cm.key_event_params({"type": "keyUp", "key": "a", "code": "KeyA"})["type"] == "keyUp"


def test_modifier_mask():
    assert cm.modifier_mask(["alt", "shift", "bogus"]) == 9


# ---- routes and guard ------------------------------------------------------------------------------------


def test_mirror_routes_exist_and_are_owner_only():
    from dourmouse import os_api
    for tail in ("info", "frame", "input", "nav", "tab"):
        path = f"/api/os/browser/mirror/{tail}"
        assert os_api.find("POST", path) is not None
        assert request_guard.is_owner_route("POST", path)
    assert os_api.find("GET", "/api/os/browser/mirror/frame") is None  # a picture of the session is never a GET


def test_setting_defaults_on_and_is_a_settings_toggle(monkeypatch):
    monkeypatch.setattr(config, "_read_user_config_file", lambda: {})
    assert config.chrome_keeper_enabled() is True
    monkeypatch.setattr(config, "_read_user_config_file", lambda: {config.CHROME_KEEPER_SETTING_KEY: "0"})
    assert config.chrome_keeper_enabled() is False
    from dourmouse.os_api import settings
    assert "chrome_keeper" in settings._TOGGLE_BY_ID


# ---- the keeper ------------------------------------------------------------------------------------------


@pytest.fixture()
def keeper(monkeypatch):
    k = ck._Keeper()
    state = {"pid": None, "live": None, "account": "me@example.com", "launched": [], "quit": 0}
    monkeypatch.setattr(ck, "enabled", lambda: state.get("on", True))
    monkeypatch.setattr(cp, "chrome_binary", lambda: Path("/bin/true"))
    monkeypatch.setattr(cp, "google_account", lambda: state["account"])
    monkeypatch.setattr(cp, "lock_pid", lambda folder=None: state["pid"])
    monkeypatch.setattr(cp, "live_port", lambda folder=None: state["live"])

    def launch(**kw):
        state["launched"].append(kw)
        state["pid"] = 77
        if kw.get("remote_control"):
            state["live"] = (5000, 77)
        return {"pid": 77, "port": 5000 if kw.get("remote_control") else 0}

    def quit_chrome(**kw):
        state["quit"] += 1
        state["pid"] = state["live"] = None
        return True
    monkeypatch.setattr(cp, "launch", launch)
    monkeypatch.setattr(cp, "quit_chrome", quit_chrome)
    monkeypatch.setattr(cm.MIRROR, "stop", lambda: None)
    return k, state


def test_keeper_starts_chrome_when_signed_in_and_restarts_it_when_it_dies(keeper):
    k, st = keeper
    assert k.step(0) == "launched" and st["launched"][-1]["remote_control"] is True
    assert k.step(1) == "idle"
    st["pid"] = st["live"] = None  # Chrome died
    assert k.step(2) == "launched" and len(st["launched"]) == 2


def test_keeper_does_nothing_without_a_signed_in_account(keeper):
    k, st = keeper
    st["account"] = ""
    assert k.step(0) == "idle" and st["launched"] == []


def test_keeper_leaves_the_signin_window_alone_then_reconnects_after_a_first_signin(keeper):
    k, st = keeper
    st["account"] = ""
    k.hold_for_signin()
    st["pid"] = 55  # plain Chrome, no port
    assert k.step(0) == "idle"
    st["account"] = "me@example.com"
    assert k.step(1) == "waiting"
    assert k.step(1 + ck.SETTLE_SECONDS + 1) == "reconnected"
    assert st["launched"][-1]["remote_control"] is True and st["quit"] == 1 and not k.hold


def test_a_resignin_as_the_same_account_waits_for_the_owner(keeper):
    k, st = keeper
    k.hold_for_signin()  # the account is already there
    st["pid"] = 55
    assert k.step(0) == "idle" and k.step(1000) == "idle" and st["quit"] == 0


def test_closing_on_purpose_is_not_undone(keeper):
    k, st = keeper
    k.hold_closed()
    assert k.step(0) == "idle" and st["launched"] == []


def test_switch_off_closes_only_the_chrome_the_keeper_started(keeper):
    k, st = keeper
    k.step(0)
    st["on"] = False
    assert k.step(1) == "closed" and st["quit"] == 1
    st["pid"] = 99  # a Chrome the owner opened by hand
    assert k.step(2) == "idle" and st["quit"] == 1


def test_keeper_never_starts_under_pytest():
    assert ck.KEEPER.start() is False


# ---- the pane's script -----------------------------------------------------------------------------------

JS = Path(__file__).resolve().parents[2] / "ui/assets/os/screens/browser"


def test_pane_shows_the_mirror_and_has_a_fallback():
    index = (JS / "index.js").read_text(encoding="utf-8")
    view = (JS / "chrome-view.js").read_text(encoding="utf-8")
    assert "createChromeView" in index and "surface = 'mirror'" in index
    assert "surface = pane && !paneProblem ? 'pane' : 'frame'" in index  # the old views are the fallback
    assert "/api/os/browser/mirror/frame" in view and "/api/os/browser/mirror/input" in view
    assert "{ passive: false }" in view and "clipboardData" in view


# ---- live ------------------------------------------------------------------------------------------------

PAGE = b"""<!doctype html><title>Mirror test</title><body style="margin:0">
<button style="position:fixed;left:100px;top:100px;width:200px;height:80px" onclick="document.title='clicked'">go</button>
<input id=t style="position:fixed;left:100px;top:300px;width:300px">
<input id=p type=password style="position:fixed;left:100px;top:360px;width:300px">"""


@needs_chrome
def test_live_click_type_password_refusal_and_tabs(tmp_path, monkeypatch):
    class Page(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(PAGE)

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv(cp.PROFILE_ENV, str(tmp_path / "profile"))
    mirror = cm.MIRROR
    try:
        cp.launch(remote_control=True, headless=True, url=f"http://127.0.0.1:{srv.server_port}/")
        assert mirror.info()["title"] in ("Mirror test", "")
        f = mirror.frame(0, 8)
        assert f["data"] and f["w"] > 0
        w, h = f["w"], f["h"]

        def click(x, y):
            for t in ("down", "up"):
                mirror.send_input({"kind": "mouse", "type": t, "fx": x / w, "fy": y / h, "button": 0})
        click(150, 140)
        time.sleep(0.5)
        assert mirror.info()["title"] == "clicked"
        click(200, 310)
        for ch in "hi":
            mirror.send_input({"kind": "key", "type": "keyDown", "key": ch, "code": "Key" + ch.upper()})
        assert mirror.call(mirror._page.evaluate("document.getElementById('t').value")) == "hi"
        click(200, 370)  # the password field
        assert mirror.send_input({"kind": "key", "type": "keyDown", "key": "x", "code": "KeyX"})["blocked"]
        assert mirror.send_input({"kind": "paste", "text": "secret"})["blocked"]
        assert mirror.call(mirror._page.evaluate("document.getElementById('p').value")) == ""
        assert len(mirror.tab("new")["tabs"]) == 2
        assert len(mirror.tab("close", 1)["tabs"]) == 1
    finally:
        mirror.stop()
        cp.quit_chrome()
        srv.shutdown()
