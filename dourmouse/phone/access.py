"""What a paired phone may call.

``webui._Handler._authorized`` asks ``device_for_request`` first. A request that carries a live device token passes
only for the exact routes below; any other route stays under the normal rules (which a phone does not meet, because
it has no shared access token). So a paired phone can talk, listen, approve a pending approval and read the Today
board, and it cannot open Settings, change the mic or camera switches, run schedules, drive apps or read files.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

#: (method, path) pairs a device token opens.
ALLOWED: frozenset[tuple[str, str]] = frozenset({
    ("POST", "/api/chat"),           # a spoken or typed request; approvals come back inside this stream
    ("POST", "/api/confirm"),        # answer an approval card
    ("GET", "/api/speech"),          # text to speech (the reply, spoken)
    ("POST", "/api/speech"),         # speech to text (the phone's recording)
    ("GET", "/api/os/today"),        # the Today board and Needs you
    ("GET", "/api/phone/me"),
    ("POST", "/api/phone/look"),     # camera eyes: photo plus question
    ("POST", "/api/phone/unpair"),   # the phone leaves on its own
})

_PREFIX = "Device "


def token_from_headers(headers: Mapping[str, str] | Any) -> str:
    value = headers.get("Authorization", "") or ""
    return value[len(_PREFIX):].strip() if value.startswith(_PREFIX) else ""


def device_for_request(headers: Any, method: str, path: str) -> dict[str, Any] | None:
    """The device record when ``method path`` is on the list and the token is live, else None."""
    if (method.upper(), path) not in ALLOWED:
        return None
    token = token_from_headers(headers)
    if not token:
        return None
    from . import pairing

    return pairing.authenticate(token)


def user_label(headers: Any, method: str, path: str) -> str | None:
    """``phone:<id>`` for a live device on an allowed route, for the os_api Request's ``user``."""
    device = device_for_request(headers, method, path)
    return f"phone:{device['id']}" if device else None
