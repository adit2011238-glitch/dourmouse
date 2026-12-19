"""Google sign-in for the Browser page (finding 253).

Google refuses sign-in inside any embedded browser, so the Browser page cannot hold the owner's Google login itself.
The login lives in the Dourmouse Chrome instead (``chrome_profile.py``): a real Google Chrome with its own profile
folder, never the owner's everyday profile. Two steps, so Google never sees an automation port while the owner types:

1. **Sign in.** Chrome opens on Google's sign-in page with no control port at all. The owner types their own
   password. Dourmouse types nothing and reads nothing.
2. **Connect the AI.** Chrome is closed cleanly (the session cookies stay in the profile) and opened again with its
   control port on 127.0.0.1 only, so the browser tools can attach and use the signed-in session.

Routes (owner only, like the rest of ``/api/os/``):

* ``GET  /api/os/browser/google``: where the owner is in those steps.
* ``POST /api/os/browser/google/open``: step 1.
* ``POST /api/os/browser/google/connect``: step 2.
* ``POST /api/os/browser/google/quit``: close the Dourmouse Chrome.

Security: the control port is bound to 127.0.0.1 (``--remote-debugging-address``) and the profile is trusted only when
the process that owns the port is the Chrome holding that profile's lock. Any program running as the owner on this Mac
can still reach a local control port, so the port exists only after "Connect the AI" and goes away on "Close".
"""

from __future__ import annotations

import contextlib
import threading
from typing import Any

from dourmouse import chrome_keeper, chrome_mirror, chrome_profile

from . import ApiError, Request, route

_LOCK = threading.Lock()


def state() -> dict[str, Any]:
    """The step the owner is on: ``install``, ``open``, ``signing_in`` or ``ready``."""
    st = chrome_profile.status()
    if not st.get("installed"):
        step = "install"
    elif not st.get("running"):
        step = "open"
    elif not st.get("control_port"):
        step = "signing_in"
    else:
        step = "ready"
    return {
        "ok": True,
        "step": step,
        "account": st.get("google_account", ""),
        "password_saving": st.get("password_saving", "unknown"),
        "last_error": st.get("last_error", ""),
        "profile_dir": st.get("profile_dir", ""),
        "keeper": chrome_keeper.enabled(),
        "port_open": bool(st.get("control_port")),
    }


def open_signin() -> dict[str, Any]:
    """Chrome on Google's sign-in page, no control port. A Chrome that is already open is left as it is."""
    with _LOCK:
        chrome_keeper.KEEPER.hold_for_signin()
        try:
            if chrome_profile.live_port() is not None:  # sign-in never happens with a control port open
                with contextlib.suppress(Exception):
                    chrome_mirror.MIRROR.stop()
                if not chrome_profile.quit_chrome():
                    raise ApiError(409, "The Dourmouse Chrome did not close in time, so sign-in did not start.")
            chrome_profile.launch(remote_control=False, url=chrome_profile.SIGNIN_URL)
        except chrome_profile.ChromeProfileError as exc:
            raise ApiError(409, str(exc)) from exc
    return state()


def connect() -> dict[str, Any]:
    """Close Chrome cleanly and open it again with the local control port; the profile keeps the sign-in."""
    with _LOCK:
        try:
            running_plain = chrome_profile.lock_pid() is not None and chrome_profile.live_port() is None
            if running_plain and not chrome_profile.quit_chrome():
                raise ApiError(409, "The Dourmouse Chrome did not close in time, so the AI was not connected.")
            with contextlib.suppress(Exception):
                chrome_mirror.MIRROR.stop()
            info = chrome_profile.launch(remote_control=True)
            chrome_keeper.KEEPER._owned_pid = int(info.get("pid") or 0)
            chrome_keeper.KEEPER.release()
        except chrome_profile.ChromeProfileError as exc:
            raise ApiError(409, str(exc)) from exc
    return state()


def _forget_signed_in_selection() -> None:
    """The browser tools stop acting in the signed-in Chrome once it is closed."""
    with contextlib.suppress(Exception):  # closing Chrome must not fail on the agent's bookkeeping
        from dourmouse import browser_agent
        browser_agent._select_engine(False)


def close() -> dict[str, Any]:
    with _LOCK:
        chrome_keeper.KEEPER.hold_closed()
        with contextlib.suppress(Exception):
            chrome_mirror.MIRROR.stop()
        _forget_signed_in_selection()
        try:
            gone = chrome_profile.quit_chrome()
        except chrome_profile.ChromeProfileError as exc:
            raise ApiError(409, str(exc)) from exc
        if not gone:
            raise ApiError(409, "The Dourmouse Chrome did not close in time.")
    return state()


@route("GET", "/api/os/browser/google")
def google_state(req: Request) -> tuple[int, dict[str, Any]]:
    return 200, state()


@route("POST", "/api/os/browser/google/open")
def google_open(req: Request) -> tuple[int, dict[str, Any]]:
    return 200, open_signin()


@route("POST", "/api/os/browser/google/connect")
def google_connect(req: Request) -> tuple[int, dict[str, Any]]:
    return 200, connect()


@route("POST", "/api/os/browser/google/quit")
def google_quit(req: Request) -> tuple[int, dict[str, Any]]:
    return 200, close()
