"""AI tools for the Browser panel's bookmarks: add, list, open.

The bookmarks themselves live in the Electron app (one JSON file per browser profile) and are
served by ``/api/os/browser/bookmarks``. These tools call that API on the running server, the same
way ``open_browser_pane`` does, so they work from the Claude CLI's separate tool process too.

Removing a bookmark is deliberately not a tool: ``/api/os/browser/bookmarks/remove`` is an
owner-only route, so the owner deletes with the x on the bookmarks bar.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

_TIMEOUT = 10
_MAX_SHOWN = 100


def _base() -> str:
    port = os.environ.get("DOURMOUSE_UI_PORT", "8765").strip() or "8765"
    return f"http://127.0.0.1:{port}"


def _call(method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(_base() + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:  # noqa: S310 - fixed localhost host
            out = json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read() or b"{}").get("error") or ""
        except ValueError:
            detail = ""
        raise RuntimeError(detail or f"the app answered HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise RuntimeError(f"could not reach the running app: {exc}") from exc
    if not isinstance(out, dict):
        raise RuntimeError("the app sent an unexpected answer")
    return out


def _is_http(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname)


def _all() -> list[dict[str, Any]]:
    got = _call("GET", "/api/os/browser/bookmarks").get("bookmarks")
    return [b for b in got if isinstance(b, dict) and isinstance(b.get("url"), str)] if isinstance(got, list) else []


def _current_tab() -> tuple[str, str]:
    """(url, title) of the tab the owner is looking at, or ('', '')."""
    data = _call("GET", "/api/os/browser/tabs")
    active = data.get("active")
    for tab in data.get("tabs") or []:
        if isinstance(tab, dict) and tab.get("id") == active:
            return str(tab.get("url") or ""), str(tab.get("title") or "")
    return "", ""


def find_bookmark(items: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    """Bookmarks matching ``query``: an exact address or title first, else every title or
    address containing all of the words, case-insensitively."""
    q = query.strip().lower()
    if not q:
        return []
    exact = [b for b in items if b["url"].lower() == q or str(b.get("title") or "").lower() == q]
    if exact:
        return exact
    words = q.split()
    return [b for b in items if all(w in (str(b.get("title") or "") + " " + b["url"]).lower() for w in words)]


def _line(b: dict[str, Any]) -> str:
    title = str(b.get("title") or "").strip()
    return f"{title}: {b['url']}" if title else str(b["url"])


def bookmark_add_tool(arguments: dict[str, Any]) -> str:
    url = str(arguments.get("url") or "").strip()
    title = str(arguments.get("title") or "").strip()
    try:
        if not url:
            url, tab_title = _current_tab()
            title = title or tab_title
            if not url:
                return "ERROR: no page is open in the Browser panel, so give bookmark_add a url."
        if not _is_http(url):
            return f"REFUSED: only http or https pages can be bookmarked, not {url!r}."
        out = _call("POST", "/api/os/browser/bookmarks/add", {"url": url, "title": title})
    except RuntimeError as exc:
        return f"ERROR: bookmark_add failed: {exc}"
    if out.get("added") is False:
        return f"ALREADY BOOKMARKED: {url}"
    return f"BOOKMARKED: {title + ': ' if title else ''}{url} (it is on the bookmarks bar now)."


def bookmark_list_tool(arguments: dict[str, Any]) -> str:
    query = str(arguments.get("query") or "").strip()
    try:
        items = _all()
    except RuntimeError as exc:
        return f"ERROR: bookmark_list failed: {exc}"
    if query:
        items = find_bookmark(items, query)
    if not items:
        return f"NO BOOKMARKS match {query!r}." if query else "NO BOOKMARKS saved yet."
    shown = items[:_MAX_SHOWN]
    more = f"\n(and {len(items) - len(shown)} more)" if len(items) > len(shown) else ""
    return f"{len(items)} BOOKMARK(S):\n" + "\n".join("- " + _line(b) for b in shown) + more


def bookmark_open_tool(arguments: dict[str, Any]) -> str:
    query = str(arguments.get("name") or arguments.get("query") or arguments.get("url") or "").strip()
    if not query:
        return "ERROR: bookmark_open requires a 'name' (part of the bookmark's title or address)."
    try:
        hits = find_bookmark(_all(), query)
        if not hits:
            return f"NO BOOKMARK matches {query!r}. Use bookmark_list to see what is saved."
        if len(hits) > 1:
            return f"MORE THAN ONE bookmark matches {query!r}; ask which one:\n" + "\n".join("- " + _line(b) for b in hits[:10])
        target = hits[0]["url"]
        if not _is_http(target):
            return f"REFUSED: {target!r} is not an http or https address."
        _call("POST", "/api/browser-pane/open", {"url": target})
    except RuntimeError as exc:
        return f"ERROR: bookmark_open failed: {exc}"
    return f"OPENED BOOKMARK: {_line(hits[0])} (visible in the Browser panel now)."
