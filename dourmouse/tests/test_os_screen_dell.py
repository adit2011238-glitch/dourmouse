"""The Dell library: status and share routes, the screen's pure helpers, and its place in the Library."""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
from pathlib import Path

import pytest

from dourmouse import os_api
from dourmouse.os_api import ApiError, Request, dell

_OS = Path(__file__).resolve().parents[2] / "ui" / "assets" / "os"
_NODE = shutil.which("node")


@pytest.fixture
def listener(monkeypatch):
    """A real local port standing in for one service; every other port is closed."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    port = sock.getsockname()[1]
    monkeypatch.setenv("DOURMOUSE_DELL_HOST", "127.0.0.1")
    monkeypatch.setattr(dell, "SERVICES", (("films", port), ("books", 1)))
    monkeypatch.setattr(dell, "SMB_PORT", 1)
    yield port
    sock.close()


def test_routes_are_registered():
    assert os_api.find("GET", "/api/os/dell/status").__qualname__ == "status"
    assert os_api.find("POST", "/api/os/dell/open-share").__qualname__ == "open_share"


def test_status_reports_each_service_from_a_real_connection(listener):
    code, body = dell.status(Request(server=None))
    assert code == 200 and body["reachable"] is True
    assert [(s["id"], s["up"]) for s in body["services"]] == [("films", True), ("books", False)]
    assert body["services"][0]["url"] == f"http://127.0.0.1:{listener}/"
    assert body["files"]["up"] is False
    assert body["files"]["shares"][0]["url"] == "smb://127.0.0.1/media"


def test_status_says_unreachable_when_nothing_answers(monkeypatch):
    monkeypatch.setattr(dell, "_listening", lambda host, port: False)
    assert dell.status(Request(server=None))[1]["reachable"] is False


def test_default_host_is_the_tailnet_address(monkeypatch):
    monkeypatch.delenv("DOURMOUSE_DELL_HOST", raising=False)
    assert dell.dell_host() == "100.73.24.117"


@pytest.mark.parametrize("share", ["", "etc", "media/../x", "smb://evil/share"])
def test_only_the_two_known_shares_open(share, monkeypatch):
    monkeypatch.setattr(dell.subprocess, "run", lambda *a, **k: pytest.fail("must not run"))
    with pytest.raises(ApiError) as err:
        dell.open_share(Request(server=None, body={"share": share}))
    assert err.value.status == 400


def test_open_share_hands_finder_a_fixed_address(monkeypatch):
    seen = []
    monkeypatch.delenv("DOURMOUSE_DELL_HOST", raising=False)
    monkeypatch.setattr(dell.sys, "platform", "darwin")
    monkeypatch.setattr(dell, "_listening", lambda host, port: True)
    monkeypatch.setattr(dell.subprocess, "run", lambda args, **k: seen.append(args) or subprocess.CompletedProcess(args, 0, "", ""))
    assert dell.open_share(Request(server=None, body={"share": "mac-archive"}))[0] == 200
    assert seen == [["/usr/bin/open", "smb://100.73.24.117/mac-archive"]]


def test_open_share_refuses_when_the_dell_is_off(monkeypatch):
    monkeypatch.setattr(dell.sys, "platform", "darwin")
    monkeypatch.setattr(dell, "_listening", lambda host, port: False)
    with pytest.raises(ApiError) as err:
        dell.open_share(Request(server=None, body={"share": "media"}))
    assert err.value.status == 503


@pytest.mark.skipif(_NODE is None, reason="node not on PATH")
def test_helpers_and_registry(tmp_path):
    script = tmp_path / "probe.mjs"
    script.write_text(
        f"import * as h from {(_OS / 'screens' / 'dell' / 'helpers.js').as_uri()!r};\n"
        f"import * as reg from {(_OS / 'core' / 'registry.js').as_uri()!r};\n"
        "const tabs = [{id: 1, url: 'https://example.com/'}, {id: 2, url: 'http://d:8096/web/'}, {id: 3, url: '', loading: true}];\n"
        "const s = {reachable: true, services: [{id: 'films', up: true}, {id: 'books', up: false}], files: {up: true}};\n"
        "console.log(JSON.stringify({\n"
        "  place: reg.placeOf('DELL').id, first: reg.placeBySlug('library').views[0], tab: h.tabId('nonsense'),\n"
        "  onServer: h.findPaneTab({tabs}, 'http://d:8096/', 99), stillLoading: h.findPaneTab({tabs}, 'http://d:8083/', 3),\n"
        "  none: h.findPaneTab({tabs}, 'http://d:8083/', 1),\n"
        "  lines: [h.statusLine(null, 'films'), h.statusLine({reachable: false}, 'films'), h.statusLine(s, 'films'), h.statusLine(s, 'books'), h.statusLine(s, 'files')],\n"
        "}));\n",
        encoding="utf-8",
    )
    proc = subprocess.run([_NODE, str(script)], capture_output=True, text=True, timeout=30, check=False)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert (out["place"], out["first"], out["tab"]) == ("LIBRARY", "DELL", "films")
    assert (out["onServer"], out["stillLoading"], out["none"]) == (2, 3, None)
    assert out["lines"] == ["Checking the Dell", "Dell not reachable", "Dell connected", "Dell connected, this service is off", "Dell connected"]
