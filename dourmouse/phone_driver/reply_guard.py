"""``phone.reply_mode``: replies to real people wait for the owner's OK.

With the default ``draft_first`` the phone driver may type a reply into a messaging or mail app but never presses
Send on its own: ``flow.type_text(submit=True)`` leaves the text in the field and says DRAFTED, and a tap on a
Send control is refused with a pending draft the owner can approve or discard. Approving grants ONE send in that
app for a short time. ``auto`` (owner's choice, set in Settings) turns the guard off.

The draft text is never stored here: it sits in the compose box on the phone. A draft record holds only the app,
the time and the number of characters.
"""

from __future__ import annotations

import itertools
import re
import threading
import time
from typing import Any

from dourmouse.app_driver.errors import AppDriverError
from dourmouse.finetune import apps

GRANT_SECONDS = 180
MAX_PENDING = 20
_lock = threading.RLock()
_pending: dict[str, dict[str, Any]] = {}
_grants: dict[str, float] = {}
_ids = itertools.count(1)

_SEND_LABEL = re.compile(r"^(send|reply|send message|send now|post|send mail|send email)\b", re.I)
_SEND_RESOURCE = re.compile(r"(^|[_.:/])send($|[_.])|sendbutton|send_btn|btn_send|fab_send", re.I)


def mode() -> str:
    from dourmouse.config import phone_reply_mode

    return phone_reply_mode()


def guarded(package: str) -> bool:
    """True when a send in ``package`` is held for the owner: mode draft_first and the app reaches people."""
    return mode() == "draft_first" and apps.phone_tag(package) in apps.PEOPLE_TAGS


def is_send_control(label: str | None, resource: str | None = None) -> bool:
    text = " ".join(str(label or "").split())
    res = str(resource or "").rsplit("/", 1)[-1]
    return bool(_SEND_LABEL.match(text)) or bool(res and _SEND_RESOURCE.search(res))


def _prune() -> None:
    now = time.time()
    for pkg in [p for p, t in _grants.items() if t < now]:
        del _grants[pkg]
    for did in [d for d, v in _pending.items() if now - v["at"] > 3600]:
        del _pending[did]


def register(package: str, chars: int, via: str) -> dict[str, Any]:
    """Record a held reply (one per app until it is settled) and return it."""
    with _lock:
        _prune()
        for v in _pending.values():
            if v["package"] == package and v["state"] == "pending":
                v["chars"] = max(v["chars"], chars)
                return dict(v)
        draft = {"id": f"d{next(_ids)}", "package": package, "tag": apps.phone_tag(package), "chars": chars, "via": via,
                 "at": time.time(), "state": "pending"}
        _pending[draft["id"]] = draft
        while len(_pending) > MAX_PENDING:
            del _pending[next(iter(_pending))]
        return dict(draft)


def hold_submit(package: str, chars: int) -> dict[str, Any] | None:
    """Called when text would be sent with Enter. A draft when held, None when the send may go ahead."""
    if not guarded(package):
        return None
    with _lock:
        _prune()
        if _grants.pop(package, 0) > time.time():
            return None
    return register(package, chars, "enter")


def check_tap(package: str, label: str | None, resource: str | None = None) -> None:
    """Called before a tap on a native control. Raises when it is a Send control and the reply is held."""
    if not guarded(package) or not is_send_control(label, resource):
        return
    with _lock:
        _prune()
        if _grants.pop(package, 0) > time.time():
            return
    draft = register(package, 0, "send_button")
    raise AppDriverError("needs_owner_ok", f"reply mode is draft_first: this Send is held for the owner's OK (draft {draft['id']} in {package}). "
                         "The text is in the compose box and was NOT sent. Tell the owner it is waiting, then stop; do not press Send again.")


def pending() -> list[dict[str, Any]]:
    with _lock:
        _prune()
        return [dict(v) for v in _pending.values() if v["state"] == "pending"]


def approve(draft_id: str) -> dict[str, Any]:
    """The owner's OK: one send in that app is allowed for GRANT_SECONDS. Nothing is sent by this call."""
    with _lock:
        _prune()
        d = _pending.get(str(draft_id))
        if d is None or d["state"] != "pending":
            raise AppDriverError("invalid", f"no pending draft {draft_id!r}")
        d["state"] = "approved"
        _grants[d["package"]] = time.time() + GRANT_SECONDS
        return {"id": d["id"], "package": d["package"], "send_allowed_for_seconds": GRANT_SECONDS}


def discard(draft_id: str) -> dict[str, Any]:
    with _lock:
        d = _pending.get(str(draft_id))
        if d is None or d["state"] != "pending":
            raise AppDriverError("invalid", f"no pending draft {draft_id!r}")
        d["state"] = "discarded"
        return {"id": d["id"], "package": d["package"], "discarded": True}


def reset() -> None:
    """For tests."""
    with _lock:
        _pending.clear()
        _grants.clear()
