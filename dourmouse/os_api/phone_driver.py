"""Owner routes for phone app driving (the model has no way to reach these).

* ``GET  /api/os/phone_driver/status``: phone ready, screen, app in front, allowed apps, kill switch.
* ``GET  /api/os/phone_driver/packages``: third-party apps installed on the phone (names only), to pick from.
* ``POST /api/os/phone_driver/allow {package, label, minutes}`` and ``/disallow {package}``: owner-gated.
* ``GET /api/os/phone_driver/reply_drafts`` and ``POST .../approve|discard {id}``: replies held by ``phone.reply_mode``
  draft_first. Approving allows one send in that app for a few minutes; it sends nothing itself.
* ``GET|POST /api/os/phone_driver/switch {on}``: the OnePlus on/stopped switch (the kill switch); no phone is read.
"""

from __future__ import annotations

from typing import Any

from dourmouse.app_driver.errors import AppDriverError
from dourmouse.phone_driver import adb, driver, policy, reply_guard

from . import ApiError, Request, route


def _fail(exc: AppDriverError) -> ApiError:
    return ApiError(exc.http_status, str(exc))


@route("GET", "/api/os/phone_driver/status")
def status(req: Request) -> tuple[int, dict[str, Any]]:
    return 200, {"ok": True, **driver.status(), "denied_fragments": list(policy.DENIED_FRAGMENTS)}


@route("GET", "/api/os/phone_driver/packages")
def packages(req: Request) -> tuple[int, dict[str, Any]]:
    try:
        names = adb.third_party_packages(adb.pick_device())
    except AppDriverError as exc:
        raise _fail(exc) from exc
    return 200, {"ok": True, "packages": [{"package": n, "denied": policy.deny_reason(n)} for n in names]}


@route("POST", "/api/os/phone_driver/allow")
def allow(req: Request) -> tuple[int, dict[str, Any]]:
    try:
        entry = policy.allow(str(req.body.get("package") or ""), str(req.body.get("label") or ""), by="owner",
                             minutes=req.body.get("minutes"))
    except AppDriverError as exc:
        raise _fail(exc) from exc
    return 200, {"ok": True, "entry": entry}


@route("POST", "/api/os/phone_driver/disallow")
def disallow(req: Request) -> tuple[int, dict[str, Any]]:
    return 200, {"ok": True, "removed": policy.disallow(str(req.body.get("package") or ""))}


@route("GET", "/api/os/phone_driver/switch")
def switch_state(req: Request) -> tuple[int, dict[str, Any]]:
    """The OnePlus on/stopped switch. It is the one app-driving kill switch, so it reads no phone (no adb)."""
    from dourmouse.app_driver import safety

    kill = safety.kill_info()
    return 200, {"ok": True, "on": not kill["engaged"], "kill": kill}


@route("POST", "/api/os/phone_driver/switch")
def switch_set(req: Request) -> tuple[int, dict[str, Any]]:
    """``{on: false}`` writes the KILL file at once (OnePlus and Mac app driving stop); ``{on: true}`` removes it.
    Owner-only (the /api/os/phone_driver/ prefix needs the owner's own window); the model has no tool for it."""
    from dourmouse.app_driver import safety

    on = req.body.get("on")
    if not isinstance(on, bool):
        raise ApiError(400, "on must be true or false")
    try:
        kill = safety.release_kill(by="owner (OnePlus switch)") if on else safety.engage_kill("stopped from the OnePlus switch", by="owner (OnePlus switch)")
    except AppDriverError as exc:
        raise _fail(exc) from exc
    return 200, {"ok": True, "on": not kill["engaged"], "kill": kill}


@route("GET", "/api/os/phone_driver/reply_drafts")
def reply_drafts(req: Request) -> tuple[int, dict[str, Any]]:
    return 200, {"ok": True, "mode": reply_guard.mode(), "drafts": reply_guard.pending()}


@route("POST", "/api/os/phone_driver/reply_drafts/approve")
def reply_approve(req: Request) -> tuple[int, dict[str, Any]]:
    try:
        return 200, {"ok": True, **reply_guard.approve(str(req.body.get("id") or ""))}
    except AppDriverError as exc:
        raise _fail(exc) from exc


@route("POST", "/api/os/phone_driver/reply_drafts/discard")
def reply_discard(req: Request) -> tuple[int, dict[str, Any]]:
    try:
        return 200, {"ok": True, **reply_guard.discard(str(req.body.get("id") or ""))}
    except AppDriverError as exc:
        raise _fail(exc) from exc
