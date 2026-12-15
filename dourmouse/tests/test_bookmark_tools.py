"""The AI's bookmark tools talk to the app's bookmark API; a tiny fake server stands in for it."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from dourmouse import bookmark_tools as bt


class _Fake(BaseHTTPRequestHandler):
    marks: list[dict] = []
    opened: list[str] = []

    def log_message(self, *a):  # noqa: D401
        pass

    def _send(self, obj, code=200):
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/api/os/browser/bookmarks":
            self._send({"ok": True, "bookmarks": _Fake.marks})
        elif self.path == "/api/os/browser/tabs":
            self._send({"ok": True, "active": 2, "tabs": [{"id": 1, "url": "https://a.com", "title": "A"}, {"id": 2, "url": "https://news.example.org/x", "title": "Example News"}]})
        else:
            self._send({"ok": False}, 404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.path == "/api/os/browser/bookmarks/add":
            if any(m["url"] == body["url"] for m in _Fake.marks):
                self._send({"ok": True, "added": False})
            else:
                _Fake.marks.append({"id": str(len(_Fake.marks)), "url": body["url"], "title": body.get("title") or ""})
                self._send({"ok": True, "added": True})
        elif self.path == "/api/browser-pane/open":
            _Fake.opened.append(body["url"])
            self._send({"ok": True})
        else:
            self._send({"ok": False}, 404)


@pytest.fixture()
def server(monkeypatch):
    _Fake.marks, _Fake.opened = [], []
    srv = HTTPServer(("127.0.0.1", 0), _Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("DOURMOUSE_UI_PORT", str(srv.server_port))
    yield _Fake
    srv.shutdown()


def test_add_uses_current_tab_then_reports_duplicate(server):
    assert bt.bookmark_add_tool({}).startswith("BOOKMARKED: Example News: https://news.example.org/x")
    assert server.marks[0]["title"] == "Example News"
    assert bt.bookmark_add_tool({}).startswith("ALREADY BOOKMARKED")


def test_add_refuses_non_http(server):
    assert bt.bookmark_add_tool({"url": "file:///etc/passwd"}).startswith("REFUSED")
    assert server.marks == []


def test_list_and_filter(server):
    assert bt.bookmark_list_tool({}) == "NO BOOKMARKS saved yet."
    bt.bookmark_add_tool({"url": "https://github.com", "title": "GitHub"})
    bt.bookmark_add_tool({"url": "https://docs.python.org", "title": "Python docs"})
    assert "2 BOOKMARK(S)" in bt.bookmark_list_tool({})
    out = bt.bookmark_list_tool({"query": "python"})
    assert "Python docs" in out and "GitHub" not in out


def test_open_by_name_and_ambiguity(server):
    bt.bookmark_add_tool({"url": "https://github.com", "title": "GitHub"})
    bt.bookmark_add_tool({"url": "https://github.io/docs", "title": "GitHub pages"})
    assert bt.bookmark_open_tool({"name": "nothing"}).startswith("NO BOOKMARK")
    assert bt.bookmark_open_tool({"name": "git"}).startswith("MORE THAN ONE")
    assert server.opened == []
    assert bt.bookmark_open_tool({"name": "GitHub"}).startswith("OPENED BOOKMARK")
    assert server.opened == ["https://github.com"]


def test_unreachable_app_is_reported(monkeypatch):
    monkeypatch.setenv("DOURMOUSE_UI_PORT", "1")
    assert bt.bookmark_list_tool({}).startswith("ERROR: bookmark_list failed")
