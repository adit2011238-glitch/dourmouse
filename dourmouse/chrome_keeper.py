"""Keeps the signed-in Dourmouse Chrome running for the Browser pane (finding 255).

Once the owner has signed in to Google in the Dourmouse Chrome, Dourmouse starts that Chrome by itself (profile
folder, loopback control port, window minimized by ``chrome_mirror``), restarts it if it dies, and closes it when
Dourmouse quits. The switch ``DOURMOUSE_CHROME_KEEPER`` (Settings, Browser pane) turns all of it off; off is the
safe fallback and the Browser pane goes back to its own embedded view.

What it never does while the owner is signing in: the sign-in step runs in a real Chrome window with no control port
(``hold``), and the keeper leaves that window alone. It reconnects only when the Google account first appears in the
profile after a sign-in that started from nothing (a re-sign-in as the same account waits for the owner's click).

Security trade-off, stated plainly: while the control port is open, any program running as this macOS user can drive
that Chrome and the signed-in Google session. The port is on 127.0.0.1 only, is chosen at random each start, and the
switch removes it.
"""

from __future__ import annotations

import atexit
import contextlib
import os
import sys
import threading
from typing import Any

from dourmouse import chrome_profile

POLL_SECONDS = 4.0
#: Seconds the account must stay in the profile before a plain sign-in window is reconnected.
SETTLE_SECONDS = 12.0


def enabled() -> bool:
    from dourmouse import config

    try:
        return bool(config.chrome_keeper_enabled())
    except Exception:  # noqa: BLE001 - an unreadable setting means the safe default, on
        return True


class _Keeper:
    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self.hold = False  # the owner is signing in, or closed Chrome on purpose
        self._baseline_account = ""
        self._seen_since = 0.0
        self.last_error = ""
        self._owned_pid = 0  # the Chrome this keeper started: the only one it closes when the switch goes off

    # ---- states the routes set -------------------------------------------------------------------------

    def hold_for_signin(self) -> None:
        with self._lock:
            self.hold = True
            self._baseline_account = chrome_profile.google_account()
            self._seen_since = 0.0

    def hold_closed(self) -> None:
        with self._lock:
            self.hold = True
            self._baseline_account = "closed"

    def release(self) -> None:
        with self._lock:
            self.hold = False
            self._baseline_account = ""
            self._seen_since = 0.0

    # ---- the loop --------------------------------------------------------------------------------------

    def step(self, now: float) -> str:
        """One check; returns what it did (for tests): ``idle``, ``launched``, ``reconnected`` or ``waiting``."""
        if chrome_profile.chrome_binary() is None:
            return "idle"
        if not enabled():
            return self._switched_off()
        account = chrome_profile.google_account()
        pid = chrome_profile.lock_pid()
        live = chrome_profile.live_port() if pid is not None else None
        with self._lock:
            if self.hold:
                plain_open = pid is not None and live is None
                if plain_open and account and self._baseline_account == "":
                    self._seen_since = self._seen_since or now
                    if now - self._seen_since >= SETTLE_SECONDS:
                        self._reconnect()
                        return "reconnected"
                    return "waiting"
                return "idle"
            if pid is None and account:
                try:
                    info = chrome_profile.launch(remote_control=True)
                except chrome_profile.ChromeProfileError as exc:
                    self.last_error = str(exc)
                    return "idle"
                self._owned_pid = int(info.get("pid") or 0)
                self.last_error = ""
                return "launched"
        return "idle"

    def _switched_off(self) -> str:
        """The switch is off: close the Chrome this keeper started (never one the owner opened by hand)."""
        pid = chrome_profile.lock_pid()
        if self._owned_pid and pid == self._owned_pid:
            from dourmouse.chrome_mirror import MIRROR

            with contextlib.suppress(Exception):
                MIRROR.stop()
            with contextlib.suppress(Exception):
                chrome_profile.quit_chrome(wait=8)
            self._owned_pid = 0
            return "closed"
        return "idle"

    def _reconnect(self) -> None:
        from dourmouse.chrome_mirror import MIRROR

        with contextlib.suppress(Exception):
            MIRROR.stop()
        try:
            chrome_profile.quit_chrome()
            info = chrome_profile.launch(remote_control=True)
            self._owned_pid = int(info.get("pid") or 0)
            self.release()
        except chrome_profile.ChromeProfileError as exc:
            self.last_error = str(exc)

    def _run(self) -> None:
        import time

        while not self._stop.wait(POLL_SECONDS):
            try:
                self.step(time.monotonic())
            except Exception as exc:  # noqa: BLE001 - the keeper must outlive any one bad poll
                self.last_error = f"{type(exc).__name__}: {exc}"

    def start(self) -> bool:
        if "pytest" in sys.modules or os.environ.get("DOURMOUSE_CHROME_KEEPER_OFF") == "1":
            return False
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return True
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="dourmouse-chrome-keeper", daemon=True)
            self._thread.start()
        atexit.register(self.shutdown)
        return True

    def shutdown(self) -> None:
        """Dourmouse is quitting: stop the loop, drop the mirror, close the Chrome it started."""
        self._stop.set()
        from dourmouse.chrome_mirror import MIRROR

        with contextlib.suppress(Exception):
            MIRROR.stop()
        if self._owned_pid and chrome_profile.lock_pid() == self._owned_pid:
            with contextlib.suppress(Exception):
                chrome_profile.quit_chrome(wait=8)

    def status(self) -> dict[str, Any]:
        return {"enabled": enabled(), "hold": self.hold, "last_error": self.last_error}


KEEPER = _Keeper()
