"""Google sign-in for the Browser page (finding 253): the two steps, no control port while the owner signs in,
loopback-only port afterwards, and a live pass against a temporary profile (skipped without Chrome)."""

from __future__ import annotations

import json
import sys
import urllib.request

import pytest

from dourmouse import chrome_profile as cp
from dourmouse.os_api import ApiError
from dourmouse.os_api import google_signin as gs

needs_chrome = pytest.mark.skipif(cp.chrome_binary() is None or sys.platform == "win32", reason="needs Google Chrome and lsof")


def _status(**kw):
    base = {"installed": True, "running": False, "control_port": 0, "google_account": "", "password_saving": "off",
            "last_error": "", "profile_dir": "/p"}
    base.update(kw)
    return base


@pytest.mark.parametrize("kw,step", [
    ({"installed": False}, "install"),
    ({}, "open"),
    ({"running": True}, "signing_in"),
    ({"running": True, "control_port": 5555}, "ready"),
])
def test_state_steps(monkeypatch, kw, step):
    monkeypatch.setattr(cp, "status", lambda attached=False: _status(**kw))
    assert gs.state()["step"] == step


def test_open_starts_without_control_port(monkeypatch):
    seen = {}
    monkeypatch.setattr(cp, "launch", lambda **k: seen.update(k) or {"pid": 1, "port": 0})
    monkeypatch.setattr(cp, "status", lambda attached=False: _status(running=True))
    assert gs.open_signin()["step"] == "signing_in"
    assert seen["remote_control"] is False and seen["url"] == cp.SIGNIN_URL


def test_connect_restarts_with_port(monkeypatch):
    calls = []
    monkeypatch.setattr(cp, "lock_pid", lambda folder=None: 9)
    monkeypatch.setattr(cp, "live_port", lambda folder=None: None)
    monkeypatch.setattr(cp, "quit_chrome", lambda **k: calls.append("quit") or True)
    monkeypatch.setattr(cp, "launch", lambda **k: calls.append(("launch", k["remote_control"])) or {"pid": 2, "port": 5})
    monkeypatch.setattr(cp, "status", lambda attached=False: _status(running=True, control_port=5))
    assert gs.connect()["step"] == "ready"
    assert calls == ["quit", ("launch", True)]


def test_connect_reports_a_chrome_that_will_not_close(monkeypatch):
    monkeypatch.setattr(cp, "lock_pid", lambda folder=None: 9)
    monkeypatch.setattr(cp, "live_port", lambda folder=None: None)
    monkeypatch.setattr(cp, "quit_chrome", lambda **k: False)
    with pytest.raises(ApiError):
        gs.connect()


def test_close_fails_loudly_when_chrome_stays_open(monkeypatch):
    launched = []
    monkeypatch.setattr(cp, "quit_chrome", lambda **k: False)
    monkeypatch.setattr(cp, "launch", lambda **k: launched.append(k) or {})
    with pytest.raises(ApiError):
        gs.close()
    assert launched == []


def test_close_clears_the_agents_signed_in_selection(monkeypatch):
    from dourmouse import browser_agent as ba
    seen = []
    monkeypatch.setattr(ba, "_select_engine", lambda signed_in: seen.append(signed_in))
    monkeypatch.setattr(cp, "quit_chrome", lambda **k: True)
    monkeypatch.setattr(cp, "status", lambda attached=False: _status())
    assert gs.close()["step"] == "open"
    assert seen == [False]


def test_actions_are_owner_only():
    from dourmouse import request_guard
    for tail in ("open", "connect", "quit"):
        assert request_guard.is_owner_route("POST", f"/api/os/browser/google/{tail}")


def test_actions_run_one_at_a_time(monkeypatch):
    import threading
    import time
    inside, worst = [0], [0]

    def slow_launch(**k):
        inside[0] += 1
        worst[0] = max(worst[0], inside[0])
        time.sleep(0.05)
        inside[0] -= 1
        return {"pid": 1, "port": 0}
    monkeypatch.setattr(cp, "launch", slow_launch)
    monkeypatch.setattr(cp, "status", lambda attached=False: _status(running=True))
    threads = [threading.Thread(target=gs.open_signin) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert worst[0] == 1


def test_launch_error_becomes_api_error(monkeypatch):
    def boom(**k):
        raise cp.ChromeProfileError("Google Chrome is not installed")
    monkeypatch.setattr(cp, "launch", boom)
    with pytest.raises(ApiError):
        gs.open_signin()


def test_control_port_is_loopback_only():
    from pathlib import Path
    src = Path(cp.__file__).read_text(encoding="utf-8")
    assert "--remote-debugging-address=127.0.0.1" in src
    assert "--user-data-dir=" in src  # Chrome 136+ ignores the port on the default profile


def test_routes_registered():
    from dourmouse import os_api
    assert os_api.find("GET", "/api/os/browser/google") is gs.google_state
    for tail in ("open", "connect", "quit"):
        assert os_api.find("POST", f"/api/os/browser/google/{tail}") is not None


@needs_chrome
def test_live_session_survives_the_switch_to_a_control_port(tmp_path, monkeypatch):
    import asyncio
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, HTTPServer

    hits: list[int] = []

    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(1)
            self.send_response(200)
            self.send_header("Set-Cookie", "dm_login=kept; Max-Age=86400; Path=/")
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}/"
    monkeypatch.setenv(cp.PROFILE_ENV, str(tmp_path / "profile"))
    try:
        cp.launch(remote_control=False, headless=True, url=url)
        assert cp.live_port() is None  # nothing to attach to while the owner signs in
        deadline = time.monotonic() + 20
        while not hits and time.monotonic() < deadline:  # a slow runner may not have loaded the page yet
            time.sleep(0.2)
        if not hits:
            pytest.skip("Chrome did not load the local page in time on this machine")
        time.sleep(4)  # Chrome writes its cookie store shortly after the page sets a cookie
        assert cp.quit_chrome()
        info = cp.launch(remote_control=True, headless=True)
        assert cp.live_port() == (info["port"], info["pid"])
        ver = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{info['port']}/json/version", timeout=5).read())
        assert ver["Browser"].startswith("Chrome/")

        async def cookies():
            from playwright.async_api import async_playwright
            async with async_playwright() as p:
                browser = await cp.attach(p)
                return await browser.contexts[0].cookies(url)
        jar = asyncio.run(cookies())
        assert any(c["name"] == "dm_login" and c["value"] == "kept" for c in jar)
    finally:
        cp.quit_chrome()
        srv.shutdown()
