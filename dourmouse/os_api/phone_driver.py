"""Owner routes for phone app driving (the model has no way to reach these).

* ``GET  /api/os/phone_driver/status``: phone ready, screen, app in front, allowed apps, kill switch.
* ``GET  /api/os/phone_driver/packages``: third-party apps installed on the phone (names only), to pick from.
* ``POST /api/os/phone_driver/allow {package, label, minutes}`` and ``/disallow {package}``: owner-gated.
"""

from __future__ import annotations

from typing import Any

from dourmouse.app_driver.errors import AppDriverError
from dourmouse.phone_driver import adb, driver, policy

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
