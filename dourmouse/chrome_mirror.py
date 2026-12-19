"""The signed-in Dourmouse Chrome shown inside the Browser pane (finding 255).

``chrome_profile.py`` starts a real Google Chrome with its own profile and a loopback control port. This module
connects to that Chrome over the DevTools protocol and mirrors its active tab into the pane:

* **Frames out.** ``Page.startScreencast`` gives JPEG frames; the pane polls ``frame(since)``.
* **Input in.** Mouse, wheel, key and paste events from the pane become ``Input.dispatch*`` calls. The pane sends
  positions as fractions of the picture, so any pane size maps onto the page.
* **Navigation.** Address, back, forward, reload, and the tab list (select, new, close).
* **Never credentials.** Key and paste events are refused while the page is on Google's sign-in host or the focused
  field is a password field (or sits in a frame this module cannot look into and that frame is a sign-in page).
  Signing in is done in the real Chrome window with no control port at all (``os_api/google_signin.py``); nothing here
  ever types a password, reads one, or reads a cookie.
* **Out of sight.** The Chrome window is minimized once connected (it keeps rendering, checked on Chrome 159), so the
  pane is the only place it shows.

All work runs on one private asyncio thread; the public functions are plain blocking calls with a timeout.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from typing import Any
from urllib.parse import urlparse

from dourmouse import chrome_profile

#: Hosts whose pages never get keystrokes or pasted text from the pane.
SIGNIN_HOSTS = ("accounts.google.com",)

_KEYCODES = {
    "Enter": 13, "Backspace": 8, "Tab": 9, "Escape": 27, "Delete": 46, "ArrowLeft": 37, "ArrowUp": 38,
    "ArrowRight": 39, "ArrowDown": 40, "Home": 36, "End": 35, "PageUp": 33, "PageDown": 34, " ": 32,
}
_MODIFIER_BITS = {"alt": 1, "ctrl": 2, "meta": 4, "shift": 8}

_PASSWORD_PROBE = """(() => {
  let e = document.activeElement;
  while (e && e.shadowRoot && e.shadowRoot.activeElement) e = e.shadowRoot.activeElement;
  if (!e) return '';
  if (e.tagName === 'IFRAME') {
    try { e = e.contentDocument && e.contentDocument.activeElement || e; } catch (x) { return 'frame:' + (e.src || ''); }
  }
  if (e.tagName === 'INPUT') {
    const t = String(e.type || '').toLowerCase(), a = String(e.autocomplete || '').toLowerCase();
    if (t === 'password' || a.indexOf('password') >= 0) return 'password';
  }
  return '';
})()"""  # noqa: S105 - JavaScript that detects a password field; no secret here


def is_signin_url(url: str) -> bool:
    host = (urlparse(str(url or "")).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in SIGNIN_HOSTS)


def modifier_mask(mods: Any) -> int:
    """Chrome's modifier bit mask from a list of names (alt, ctrl, meta, shift)."""
    mask = 0
    for name in mods or []:
        mask |= _MODIFIER_BITS.get(str(name).lower(), 0)
    return mask


def key_event_params(event: dict[str, Any]) -> dict[str, Any]:
    """The ``Input.dispatchKeyEvent`` arguments for one key event from the pane (pure, tested)."""
    key = str(event.get("key") or "")
    down = str(event.get("type") or "keyDown") != "keyUp"
    mods = modifier_mask(event.get("modifiers"))
    printable = len(key) == 1 and not mods & (1 | 2 | 4)  # no alt, ctrl or meta: a typed character
    params: dict[str, Any] = {
        "type": ("keyDown" if printable else "rawKeyDown") if down else "keyUp",
        "key": key, "code": str(event.get("code") or ""), "modifiers": mods,
    }
    code = _KEYCODES.get(key) or (ord(key.upper()) if len(key) == 1 and key.isalnum() else 0)
    if code:
        params["windowsVirtualKeyCode"] = code
    if down and printable:
        params["text"] = key
    elif down and key == "Enter":
        params["text"] = "\r"
    return params


class MirrorError(RuntimeError):
    """A failure with a sentence the owner can read."""


class _Mirror:
    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._pw: Any = None
        self._browser: Any = None
        self._page: Any = None
        self._cdp: Any = None
        self._hidden_pid = 0
        self._act_lock: asyncio.Lock | None = None
        self._cond = threading.Condition()
        self._seq = 0
        self._data = ""
        self._meta: dict[str, Any] = {"w": 0, "h": 0}

    # ---- thread plumbing --------------------------------------------------------------------------------

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._start_lock:
            if self._loop is None or not self._loop.is_running():
                loop = asyncio.new_event_loop()
                ready = threading.Event()

                def run() -> None:
                    asyncio.set_event_loop(loop)
                    loop.call_soon(ready.set)
                    loop.run_forever()

                self._thread = threading.Thread(target=run, name="dourmouse-chrome-mirror", daemon=True)
                self._thread.start()
                ready.wait(5)
                self._loop = loop
            return self._loop

    def call(self, coro: Any, timeout: float = 20.0) -> Any:
        loop = self._ensure_loop()
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            return fut.result(timeout)
        except TimeoutError as exc:
            fut.cancel()
            raise MirrorError("The Dourmouse Chrome did not answer in time.") from exc

    # ---- connection -------------------------------------------------------------------------------------

    async def _connected(self) -> bool:
        if self._browser is not None and self._browser.is_connected():
            return True
        self._browser = self._page = self._cdp = None
        return False

    async def _connect(self) -> None:
        if await self._connected() and self._page is not None and not self._page.is_closed():
            return
        live = chrome_profile.live_port()
        if live is None:
            raise MirrorError("The Dourmouse Chrome is not running with its control port.")
        if not await self._connected():
            if self._pw is None:
                from playwright.async_api import async_playwright
                self._pw = await async_playwright().start()
            try:
                self._browser = await chrome_profile.attach(self._pw)
            except chrome_profile.ChromeProfileError as exc:
                raise MirrorError(str(exc)) from exc
            ctx = self._browser.contexts[0] if self._browser.contexts else await self._browser.new_context()
            ctx.on("page", lambda pg: self._loop.create_task(self._activate(pg)) if self._loop else None)
        await self._hide_window(live[1])
        ctx = self._browser.contexts[0]
        pages = [p for p in ctx.pages if not p.is_closed()]
        await self._activate(pages[-1] if pages else await ctx.new_page())

    async def _hide_window(self, pid: int) -> None:
        """Minimize the real Chrome window once per Chrome process; it keeps rendering for the screencast."""
        if pid == self._hidden_pid:
            return
        try:
            page = self._browser.contexts[0].pages[0]
            cdp = await self._browser.contexts[0].new_cdp_session(page)
            info = await cdp.send("Target.getTargetInfo")
            bs = await self._browser.new_browser_cdp_session()
            win = await bs.send("Browser.getWindowForTarget", {"targetId": info["targetInfo"]["targetId"]})
            await bs.send("Browser.setWindowBounds", {"windowId": win["windowId"], "bounds": {"windowState": "minimized"}})
            self._hidden_pid = pid
        except Exception:  # noqa: BLE001 - a window that stays visible is harmless
            self._hidden_pid = pid

    async def _activate(self, page: Any) -> None:
        if self._act_lock is None:
            self._act_lock = asyncio.Lock()
        async with self._act_lock:
            await self._activate_locked(page)

    async def _activate_locked(self, page: Any) -> None:
        if page is self._page and self._cdp is not None:
            return
        old = self._cdp
        if old is not None:
            with contextlib.suppress(Exception):
                await old.send("Page.stopScreencast")
                await old.detach()
        self._page = page
        self._cdp = await page.context.new_cdp_session(page)

        def on_frame(f: dict[str, Any]) -> None:
            md = f.get("metadata") or {}
            with self._cond:
                self._seq += 1
                self._data = f.get("data", "")
                self._meta = {"w": md.get("deviceWidth", 0), "h": md.get("deviceHeight", 0)}
                self._cond.notify_all()
            if self._loop is not None and self._cdp is not None:
                self._loop.create_task(self._ack(self._cdp, f.get("sessionId")))

        self._cdp.on("Page.screencastFrame", on_frame)
        page.on("close", lambda _p: self._loop.create_task(self._after_close()) if self._loop else None)
        with contextlib.suppress(Exception):
            await page.bring_to_front()
        await self._cdp.send("Page.startScreencast", {"format": "jpeg", "quality": 70, "maxWidth": 1600, "maxHeight": 1200, "everyNthFrame": 1})

    async def _ack(self, cdp: Any, session_id: Any) -> None:
        with contextlib.suppress(Exception):
            await cdp.send("Page.screencastFrameAck", {"sessionId": session_id})

    async def _after_close(self) -> None:
        with contextlib.suppress(Exception):
            ctx = self._browser.contexts[0]
            pages = [p for p in ctx.pages if not p.is_closed()]
            self._page = None
            self._cdp = None
            await self._activate(pages[-1] if pages else await ctx.new_page())

    # ---- public, async bodies ---------------------------------------------------------------------------

    async def _info(self) -> dict[str, Any]:
        await self._connect()
        ctx = self._browser.contexts[0]
        tabs = []
        for i, pg in enumerate(p for p in ctx.pages if not p.is_closed()):
            tabs.append({"id": i, "url": pg.url, "title": "", "active": pg is self._page})
        title = ""
        with contextlib.suppress(Exception):
            title = await self._page.title()
        for t in tabs:
            if t["active"]:
                t["title"] = title
        nav = {"back": False, "forward": False}
        with contextlib.suppress(Exception):
            hist = await self._cdp.send("Page.getNavigationHistory")
            nav = {"back": hist["currentIndex"] > 0, "forward": hist["currentIndex"] < len(hist["entries"]) - 1}
        return {"ok": True, "url": self._page.url, "title": title, "tabs": tabs, "signin": is_signin_url(self._page.url),
                "back": nav["back"], "forward": nav["forward"]}

    async def _sensitive(self) -> str:
        """Why key input must not be forwarded now, or ``""``."""
        if is_signin_url(self._page.url):
            return "This is Google's sign-in page. Sign in in the Chrome window (Sign in to Google), not here."
        try:
            found = await self._page.evaluate(_PASSWORD_PROBE)
        except Exception:  # noqa: BLE001 - when the page cannot be asked, do not type into it
            return "The page did not say what is focused, so nothing was typed."
        if found == "password" or (isinstance(found, str) and found.startswith("frame:") and is_signin_url(found[6:])):
            return "A password field has focus. Passwords are never typed through Dourmouse."
        return ""

    async def _input(self, event: dict[str, Any]) -> dict[str, Any]:
        await self._connect()
        kind = str(event.get("kind") or "")
        w, h = self._meta["w"] or 1, self._meta["h"] or 1
        if kind in ("mouse", "wheel"):
            x, y = float(event.get("fx", 0)) * w, float(event.get("fy", 0)) * h
            mods = modifier_mask(event.get("modifiers"))
            if kind == "wheel":
                await self._cdp.send("Input.dispatchMouseEvent", {"type": "mouseWheel", "x": x, "y": y, "deltaX": float(event.get("dx", 0)),
                                                                   "deltaY": float(event.get("dy", 0)), "modifiers": mods})
            else:
                etype = {"down": "mousePressed", "up": "mouseReleased", "move": "mouseMoved"}.get(str(event.get("type")), "mouseMoved")
                params: dict[str, Any] = {"type": etype, "x": x, "y": y, "modifiers": mods}
                if etype != "mouseMoved":
                    params.update(button={0: "left", 1: "middle", 2: "right"}.get(int(event.get("button", 0)), "left"),
                                  clickCount=int(event.get("clicks", 1)))
                await self._cdp.send("Input.dispatchMouseEvent", params)
            return {"ok": True}
        if kind in ("key", "paste"):
            reason = await self._sensitive()
            if reason:
                return {"ok": False, "blocked": reason}
            if kind == "paste":
                await self._cdp.send("Input.insertText", {"text": str(event.get("text") or "")[:10000]})
            else:
                await self._cdp.send("Input.dispatchKeyEvent", key_event_params(event))
            return {"ok": True}
        raise MirrorError("Unknown input.")

    async def _nav(self, action: str, url: str) -> dict[str, Any]:
        await self._connect()
        if action == "goto":
            scheme = urlparse(url).scheme.lower()
            if scheme not in ("http", "https"):
                raise MirrorError("Only http and https addresses open here.")
            await self._page.goto(url, wait_until="commit", timeout=15000)
        elif action == "reload":
            await self._cdp.send("Page.reload")
        elif action in ("back", "forward"):
            hist = await self._cdp.send("Page.getNavigationHistory")
            idx = hist["currentIndex"] + (-1 if action == "back" else 1)
            if 0 <= idx < len(hist["entries"]):
                await self._cdp.send("Page.navigateToHistoryEntry", {"entryId": hist["entries"][idx]["id"]})
        else:
            raise MirrorError("Unknown navigation.")
        return await self._info()

    async def _tab(self, action: str, tab_id: int) -> dict[str, Any]:
        await self._connect()
        ctx = self._browser.contexts[0]
        pages = [p for p in ctx.pages if not p.is_closed()]
        if action == "new":
            await self._activate(await ctx.new_page())
        elif 0 <= tab_id < len(pages):
            if action == "select":
                await self._activate(pages[tab_id])
            elif action == "close":
                await pages[tab_id].close()
        return await self._info()

    async def _stop(self) -> None:
        with contextlib.suppress(Exception):
            if self._cdp is not None:
                await self._cdp.send("Page.stopScreencast")
        with contextlib.suppress(Exception):
            if self._browser is not None:
                await self._browser.close()
        self._browser = self._page = self._cdp = None
        self._hidden_pid = 0

    # ---- public blocking calls --------------------------------------------------------------------------

    def info(self) -> dict[str, Any]:
        return self.call(self._info())

    def frame(self, since: int, wait: float = 1.0) -> dict[str, Any]:
        """The newest JPEG (base64) newer than ``since``, waiting up to ``wait`` seconds for one."""
        self.call(self._connect())
        end = time.monotonic() + wait
        with self._cond:
            while self._seq <= since and time.monotonic() < end:
                self._cond.wait(max(0.05, end - time.monotonic()))
            if self._seq <= since:
                return {"ok": True, "seq": self._seq, "same": True}
            return {"ok": True, "seq": self._seq, "data": self._data, **self._meta}

    def send_input(self, event: dict[str, Any]) -> dict[str, Any]:
        return self.call(self._input(event))

    def navigate(self, action: str, url: str = "") -> dict[str, Any]:
        return self.call(self._nav(action, url), timeout=25)

    def tab(self, action: str, tab_id: int = 0) -> dict[str, Any]:
        return self.call(self._tab(action, tab_id))

    def stop(self) -> None:
        if self._loop is not None and self._loop.is_running():
            with contextlib.suppress(Exception):
                self.call(self._stop(), timeout=8)


MIRROR = _Mirror()
