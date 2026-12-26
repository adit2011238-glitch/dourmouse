"""Backend for the Apps screen: every installed Mac app, launch one, find its window, send input to it.

The engine is dourmouse/appview.py. Input comes from the owner's own clicks and keys in the Apps screen, so it
goes straight through; what the AI may do in an app is still decided by the app_driver allow list.
"""

from __future__ import annotations

from typing import Any

from . import ApiError, Request, route


def _call(fn, *args: Any):
    from dourmouse import appview

    try:
        return fn(*args)
    except appview.AppViewError as exc:
        raise ApiError(exc.status, str(exc)) from exc


def _pid(req: Request) -> int:
    raw = req.body.get("pid") if req.body else req.arg("pid")
    try:
        pid = int(str(raw))
    except (TypeError, ValueError):
        raise ApiError(400, "pid is required") from None
    if pid <= 1:
        raise ApiError(400, "pid is required")
    return pid


@route("GET", "/api/os/appview/apps")
def apps(_req: Request) -> tuple[int, dict[str, Any]]:
    from dourmouse import appview

    return 200, {"ok": True, "apps": appview.scan_apps()}


@route("POST", "/api/os/appview/icons")
def icons(req: Request) -> tuple[int, dict[str, Any]]:
    """Body {paths}: the icon of each listed app (only paths the scan lists), as PNG data URLs."""
    from dourmouse import appview

    wanted = req.body.get("paths")
    if not isinstance(wanted, list):
        raise ApiError(400, "paths must be a list")
    known = {a["path"] for a in appview.scan_apps()}
    return 200, {"ok": True, "icons": {p: appview.icon_data_url(p) for p in wanted[:200] if p in known}}


@route("POST", "/api/os/appview/open")
def open_app(req: Request) -> tuple[int, dict[str, Any]]:
    """Body {path, bundle_id?}: launch if closed, wait for the window. Only a path the scan lists is accepted."""
    from dourmouse import appview

    path = str(req.body.get("path") or "")
    known = {a["path"]: a for a in appview.scan_apps()}
    if path not in known:
        raise ApiError(404, "That app is not installed here")
    res = _call(appview.launch, path, known[path]["bundle_id"])
    return 200, {"ok": True, **res, "name": known[path]["name"]}


@route("GET", "/api/os/appview/window")
def window(req: Request) -> tuple[int, dict[str, Any]]:
    from dourmouse import appview

    win = _call(appview.find_window, _pid(req))
    if not win:
        raise ApiError(409, "The app's window is gone")
    return 200, {"ok": True, "window": win}


@route("POST", "/api/os/appview/input")
def send_input(req: Request) -> tuple[int, dict[str, Any]]:
    from dourmouse import appview

    cleaned = _call(appview.parse_input, req.body)
    return 200, _call(appview.send_input, _pid(req), cleaned)
