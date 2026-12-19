"""Routes for the signed-in Chrome shown in the Browser pane (finding 255). All are POST and owner-only: a frame is
a picture of the owner's signed-in session, and input drives it.

* ``POST /api/os/browser/mirror/info``: address, title, tabs, back and forward.
* ``POST /api/os/browser/mirror/frame {since}``: the newest picture, waiting up to a second for one.
* ``POST /api/os/browser/mirror/input``: mouse, wheel, key and paste (keys are refused on sign-in pages and password fields).
* ``POST /api/os/browser/mirror/nav {action, url}``: goto, back, forward, reload.
* ``POST /api/os/browser/mirror/tab {action, id}``: select, new, close.
"""

from __future__ import annotations

from typing import Any

from dourmouse.chrome_mirror import MIRROR, MirrorError

from . import ApiError, Request, route


def _run(fn: Any, *args: Any) -> tuple[int, dict[str, Any]]:
    try:
        return 200, fn(*args)
    except MirrorError as exc:
        raise ApiError(409, str(exc)) from exc


@route("POST", "/api/os/browser/mirror/info")
def mirror_info(req: Request) -> tuple[int, dict[str, Any]]:
    return _run(MIRROR.info)


@route("POST", "/api/os/browser/mirror/frame")
def mirror_frame(req: Request) -> tuple[int, dict[str, Any]]:
    try:
        since = int(req.body.get("since") or 0)
    except (TypeError, ValueError):
        raise ApiError(400, "since must be a number") from None
    return _run(MIRROR.frame, since)


@route("POST", "/api/os/browser/mirror/input")
def mirror_input(req: Request) -> tuple[int, dict[str, Any]]:
    return _run(MIRROR.send_input, req.body)


@route("POST", "/api/os/browser/mirror/nav")
def mirror_nav(req: Request) -> tuple[int, dict[str, Any]]:
    return _run(MIRROR.navigate, str(req.body.get("action") or ""), str(req.body.get("url") or ""))


@route("POST", "/api/os/browser/mirror/tab")
def mirror_tab(req: Request) -> tuple[int, dict[str, Any]]:
    try:
        tab_id = int(req.body.get("id") or 0)
    except (TypeError, ValueError):
        raise ApiError(400, "id must be a number") from None
    return _run(MIRROR.tab, str(req.body.get("action") or ""), tab_id)
