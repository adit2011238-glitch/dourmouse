"""Google sign-in for the Browser page (finding 253): the two steps, no control port while the owner signs in,
loopback-only port afterwards, and a live pass against a temporary profile (skipped without Chrome)."""

from __future__ import annotations

import json
import sys
import urllib.request

import pytest

from dourmouse import chrome_profile as cp
from dourmouse.os_api import ApiError, google_signin as gs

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


def test_launch_error_becomes_api_error(monkeypatch):
    def boom(**k):
        raise cp.ChromeProfileError("Google Chrome is not installed")
    monkeypatch.setattr(cp, "launch", boom)
    with pytest.raises(ApiError):
        gs.open_signin()


def test_control_port_is_loopback_only():
    src = open(cp.__file__, encoding="utf-8").read()
    assert "--remote-debugging-address=127.0.0.1" in src
    assert "--user-data-dir=" in src  # Chrome 136+ ignores the port on the default profile


def test_routes_registered():
    from dourmouse import os_api
    assert os_api.find("GET", "/api/os/browser/google") is gs.google_state
    for tail in ("open", "connect", "quit"):
        assert os_api.find("POST", f"/api/os/browser/google/{tail}") is not None


@needs_chrome
def test_live_session_survives_the_switch_to_a_control_port(tmp_path, monkeypatch):
    monkeypatch.setenv(cp.PROFILE_ENV, str(tmp_path / "profile"))
    try:
        cp.launch(remote_control=False, headless=True)
        assert cp.live_port() is None  # nothing to attach to while the owner signs in
        assert cp.quit_chrome()
        info = cp.launch(remote_control=True, headless=True)
        assert cp.live_port() == (info["port"], info["pid"])
        ver = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{info['port']}/json/version", timeout=5).read())
        assert ver["Browser"].startswith("Chrome/")
    finally:
        cp.quit_chrome()
