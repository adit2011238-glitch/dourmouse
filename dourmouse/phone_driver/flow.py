"""Fast observe-act helpers for the phone: open an address, read the screen, tap by words, type, scroll, wait.

The model should use the phone the way the owner does, in few calls. So every function here:

* wakes and unlocks the screen first when it has been idle for a few seconds (the phone sleeps after 30 seconds),
* is gated like every other phone act (kill switch, ready phone, app allowed, typed text not a secret),
* reports what it SAW afterwards ("VERIFIED" or "NOT VERIFIED"), never what it hoped happened.

Chrome keeps web content out of Android's control tree, so on a Chrome page the page itself is read and tapped over
Chrome's DevTools socket (``cdp``): links, buttons and fields with their text and position. Tapping still goes
through ``input tap`` at the real screen position, so it is the same touch a finger makes. When DevTools cannot be
reached the screen is described from a screenshot (``driver.look``).
"""

from __future__ import annotations

import re
import shlex
import subprocess
import time
from typing import Any
from urllib.parse import urlparse

from dourmouse.app_driver import safety
from dourmouse.app_driver.errors import AppDriverError

from . import adb, awake, cdp, policy, reply_guard

CHROME = "com.android.chrome"
ACTOR = "model"
READY_TTL = 4.0
MAX_TEXT = 4000
#: Schemes that start a call, a text, an install or hand the phone a file or script: refused.
#: Everything else (https, http, geo, mailto, maps, youtube...) just opens the app that handles it.
BLOCKED_SCHEMES = frozenset({"tel", "sms", "smsto", "mms", "mmsto", "market", "intent", "file", "content", "javascript", "data",
                             "package", "android-app", "adb", "sip", "voicemail", "ussd", "tailscale"})
_SCHEME_RE = re.compile(r"^([a-z][a-z0-9+.-]{1,20}):", re.I)
Runner = Any

_last_ready: dict[str, float] = {}
_web_labels: dict[str, dict[int, str]] = {}


def _prep(serial: str, runner: Runner, *, force: bool = False) -> None:
    """Screen on and unlocked before an act. Cheap when it was checked a moment ago."""
    safety.require_not_killed()
    if not force and time.monotonic() - _last_ready.get(serial, 0.0) < READY_TTL:
        return
    if not awake.ready_screen(serial, runner):
        raise AppDriverError("not_running", "the phone is on its lock screen and Smart Lock did not open it. The owner must unlock it once; then ask again.")
    _last_ready[serial] = time.monotonic()


def _ready(runner: Runner) -> str:
    safety.require_not_killed()
    return adb.pick_device(runner)


def _front_ok(serial: str, runner: Runner) -> str:
    package = adb.foreground_package(serial, runner)
    policy.check_drivable(package)
    return package


_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def _scrub(text: str) -> str:
    """DLP scrub, plus any email address masked: page chrome shows the owner's account address and it goes to a cloud model."""
    return _EMAIL_RE.sub("[email]", safety.scrub(text) or "")


class _Chrome:
    """DevTools access to the visible Chrome tab; ``tab`` is None when Chrome has no page DevTools can reach."""

    def __init__(self, serial: str, runner: Runner) -> None:
        self.serial, self.runner = serial, runner
        self._cm: Any = None
        self.port = 0
        self.tab: dict[str, Any] | None = None

    def __enter__(self) -> "_Chrome":
        self._cm = cdp.forwarded(self.serial, None if self.runner is subprocess.run else self.runner)
        self.port = self._cm.__enter__()
        try:
            self.tab = cdp.active_tab(self.port)
        except AppDriverError:
            self.tab = None
        return self

    def __exit__(self, *exc: Any) -> None:
        self._cm.__exit__(*exc)

    def eval(self, expr: str) -> Any:
        if not self.tab:
            raise AppDriverError("failed", "Chrome on the phone has no page open that DevTools can read")
        return cdp.evaluate(self.port, self.tab["id"], expr)


def _native_lines(elements: list[dict[str, Any]], limit: int = 40) -> list[str]:
    seen: list[str] = []
    for el in elements:
        for text in (el["title"], el["description"]):
            text = _scrub(text).strip()
            if text and text not in seen:
                seen.append(text[:120])
    return seen[:limit]


def observe(serial: str, runner: Runner = subprocess.run, *, with_text: bool = True) -> dict[str, Any]:
    """What is on the phone now: app, and for Chrome the page address, title and text; otherwise the screen's words."""
    st = adb.state(serial, runner)  # one adb call for screen and app in front
    package = st["package"]
    info: dict[str, Any] = {"package": package, "screen_on": st["awake"]}
    if not package:
        return info
    if package == CHROME:
        try:
            with _Chrome(serial, runner) as ch:
                if ch.tab:
                    info["url"] = ch.tab.get("url", "")
                    info["title"] = _scrub(ch.tab.get("title", ""))
                    page = ch.eval("({s:document.readyState,t:document.body?document.body.innerText.slice(0,%d):''})" % MAX_TEXT)
                    if not isinstance(page, dict):  # older fakes and odd pages answer with a bare value
                        page = {"s": page, "t": ""}
                    info["loading"] = page.get("s") == "loading"
                    if with_text:
                        info["text"] = _scrub(str(page.get("t") or "")[:MAX_TEXT])
                    return info
        except AppDriverError as exc:
            info["devtools_problem"] = str(exc)
    try:
        policy.check_drivable(package)
        elements = adb.dump_ui(serial, runner)
        info["lines"] = _native_lines(elements)
        if package == CHROME:
            bar = next((e for e in elements if e["resource"] == "url_bar"), None)
            if bar:
                info["url"] = bar["title"]
    except AppDriverError as exc:
        info["problem"] = str(exc)
    return info


# --------------------------------------------------------------------------- open an address / app

def check_url(url: str) -> str:
    url = (url or "").strip()
    if "://" not in url and "." in url and " " not in url and not url.startswith(("/", "geo:", "mailto:")):
        url = "https://" + url  # a person types "example.com"
    m = _SCHEME_RE.match(url)
    if not m:
        raise AppDriverError("invalid", "that is not an address: it needs a scheme, like https://example.com")
    scheme = m.group(1).lower()
    if scheme in BLOCKED_SCHEMES:
        raise AppDriverError("denied", f"{scheme}: addresses are not opened (they start calls, texts, installs or hand over files)")
    if len(url) > 2000 or any(c in url for c in " \t\r\n'\"`$\\<>") or not url.isprintable():
        raise AppDriverError("invalid", "the address has characters that cannot be sent to the phone safely; percent-encode them")
    return url


def open_url(url: str, *, app: str | None = None, dry_run: bool = False, actor: str = ACTOR, runner: Runner = subprocess.run) -> dict[str, Any]:
    """Open an address in Chrome (or the app named) with one intent, then say what is showing."""
    from . import names

    url = check_url(url)
    scheme = _SCHEME_RE.match(url).group(1).lower()  # type: ignore[union-attr]
    package = CHROME if scheme in ("http", "https") and not app else None
    serial = _ready(runner)
    if app:
        package = adb.check_package(names.resolve(app, names.installed_packages(serial, runner)) if names.needs_resolving(app) else app)
    if package:
        policy.check_drivable(package)
    if dry_run:
        return {"dry_run": True, "detail": f"DRY RUN, nothing done: would open {url} on the phone"}
    _prep(serial, runner, force=True)
    safety.begin_action(f"phone:{package or scheme}", "open_url")
    try:
        cmd = ["shell", "am", "start", "-a", "android.intent.action.VIEW", "-d", shlex.quote(url)] + (["-p", package] if package else [])
        adb.run(cmd, serial=serial, runner=runner)
        seen = _wait_loaded(serial, runner, url, package)
    finally:
        safety.end_action()
    safety.audit("executed", "phone.open_url", {"url": url[:120]}, actor)
    return {"dry_run": False, "url": url, "seen": seen, **_verdict_for_url(url, seen)}


def _same_page(want: str, got: str) -> bool:
    try:
        a, b = urlparse(want), urlparse(got or "")
    except ValueError:
        return False
    host_a, host_b = (a.hostname or "").removeprefix("www."), (b.hostname or "").removeprefix("www.")
    return bool(host_a) and host_a == host_b


def _wait_loaded(serial: str, runner: Runner, url: str, package: str | None, tries: int = 10) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    for i in range(tries):
        time.sleep(0.8 if i else 0.6)
        if not adb.screen_on(serial, runner):  # slept mid-load: wake and keep going
            _prep(serial, runner, force=True)
            continue
        seen = observe(serial, runner)
        front = seen.get("package", "")
        if package and front != package:
            continue
        if front and not package:
            policy.check_drivable(front)
        if package == CHROME and (not _same_page(url, seen.get("url", "")) or seen.get("loading")):
            continue
        if package == CHROME or seen.get("lines") or seen.get("text"):
            return seen
    return seen


def _verdict_for_url(url: str, seen: dict[str, Any]) -> dict[str, Any]:
    front = seen.get("package", "")
    ok = _same_page(url, seen.get("url", "")) if front == CHROME else bool(front)
    if ok and seen.get("screen_on", True):
        what = f"{front} is in front"
        if seen.get("url"):
            what = f"Chrome shows {seen['url']} titled {seen.get('title', '')!r}"
        return {"verified": True, "detail": f"VERIFIED: {what}"}
    return {"verified": False, "detail": f"NOT VERIFIED: asked to open {url}, but the phone shows {seen.get('url') or front or 'nothing readable'}"}


# --------------------------------------------------------------------------- read the screen

def screen(*, actor: str = ACTOR, runner: Runner = subprocess.run, limit: int = 60) -> dict[str, Any]:
    """The whole screen in one call: app, page address and title, text, and numbered things to tap.

    ``targets`` are ``{"ref": "n3" | "w7", "label", "kind", "visible"}``: ``n`` is a control from Android's tree,
    ``w`` a link or field in the Chrome page. Pass the ref (or the words) to ``click``.
    """
    serial = _ready(runner)
    _prep(serial, runner)
    package = _front_ok(serial, runner)
    elements = adb.dump_ui(serial, runner)
    for el in elements:
        el["title"], el["description"] = _scrub(el["title"]), _scrub(el["description"])
    info: dict[str, Any] = {"package": package, "targets": [], "text": "", "url": "", "title": ""}
    for el in elements:
        if (el["clickable"] or el["editable"]) and (el["title"] or el["description"] or el["resource"]):
            info["targets"].append({"ref": f"n{el['id']}", "label": (el["title"] or el["description"] or el["resource"])[:80],
                                    "kind": "field" if el["editable"] else el["role"], "visible": True})
    if package == CHROME:
        try:
            with _Chrome(serial, runner) as ch:
                snap = cdp.page_snapshot(ch.port, ch.tab["id"]) if ch.tab else None
                if snap:
                    info["url"], info["title"] = snap["url"], _scrub(snap.get("title", ""))
                    _web_labels[serial] = {e["i"]: e["l"] for e in snap["els"]}
                    for e in snap["els"]:
                        if not e["p"]:
                            info["targets"].append({"ref": f"w{e['i']}", "label": _scrub(e["l"]) or e["h"][:60], "kind": e["t"],
                                                    "visible": bool(e["v"]), "href": e["h"]})
                    info["text"] = _scrub((ch.eval("document.body?document.body.innerText:''") or "")[:MAX_TEXT])
                    info["scroll"] = f"{snap['sy']} of {snap['sh']} css px"
        except AppDriverError as exc:
            info["devtools_problem"] = str(exc)
    else:
        info["text"] = "\n".join(_native_lines(elements, 80))
    info["targets"] = info["targets"][:limit * 3]
    safety.audit("executed", "phone.screen", {"package": package}, actor)
    return info


# --------------------------------------------------------------------------- tap

def _display(serial: str, runner: Runner) -> tuple[int, int]:
    """Current screen size in pixels, rotation included (``wm size`` reports the upright size)."""
    tree = adb.dump_ui(serial, runner)
    if tree:
        _x1, _y1, x2, y2 = tree[0]["bounds"]
        if x2 > 0 and y2 > 0:
            return x2, y2
    return adb.screen_size(serial, runner)


def _web_origin(serial: str, runner: Runner, ih_px: float) -> tuple[int, int]:
    """Top-left of the page in screen pixels: Chrome's web view fills the window, and the page is as tall as innerHeight."""
    tree = adb.dump_ui(serial, runner)
    view = next((e for e in tree if e["description"] == "Web View" or e["resource"] == "compositor_view_holder"), None)
    if view is None:
        raise AppDriverError("failed", "could not find the page area on the phone screen")
    x1, _y1, _x2, y2 = view["bounds"]
    return x1, int(y2 - ih_px)


def _tap_web(serial: str, index: int, runner: Runner) -> dict[str, Any]:
    """Tap page element ``index`` of the last page read: scroll it to the middle, then touch it where it now is.

    The touch goes in through DevTools in page coordinates, so it lands on the element wherever Chrome's toolbar is.
    If DevTools refuses the touch, the same spot is tapped with ``input tap`` using the screen position.
    """
    with _Chrome(serial, runner) as ch:
        if not ch.tab:
            raise AppDriverError("failed", "Chrome on the phone has no page open that DevTools can read")
        cdp.locate(ch.port, ch.tab["id"], index, _web_labels.get(serial, {}).get(index))  # same element as shown? scrolls it in
        time.sleep(0.45)  # the scroll and any toolbar movement settle
        loc = cdp.locate(ch.port, ch.tab["id"], index, None)
        try:
            cdp.tap_css(ch.port, ch.tab["id"], float(loc["x"]), float(loc["y"]))
            return {"label": loc.get("l", ""), "at": (loc["x"], loc["y"]), "via": "devtools"}
        except AppDriverError:
            pass
    dpr = float(loc["dpr"])
    ox, oy = _web_origin(serial, runner, float(loc["ih"]) * dpr)
    x, y = int(ox + float(loc["x"]) * dpr), int(oy + float(loc["y"]) * dpr)
    adb.tap(serial, x, y, runner)
    return {"label": loc.get("l", ""), "at": (x, y), "via": "adb"}


def _norm(s: str) -> str:
    return " ".join((s or "").lower().split())


def find_native(elements: list[dict[str, Any]], text: str, resource: str | None = None) -> dict[str, Any] | None:
    """Best control for these words: exact text or description first, then contained, then resource id. Clickable beats not."""
    want = _norm(text)
    best: tuple[int, dict[str, Any]] | None = None
    for el in elements:
        if not el["enabled"] or el["secure"]:
            continue
        rank = None
        labels = [_norm(el["title"]), _norm(el["description"])]
        if resource and el["resource"] == resource:
            rank = 0
        elif want and want in labels:
            rank = 1
        elif want and any(want in lab for lab in labels if lab):
            rank = 2
        elif want and el["resource"] and want == el["resource"].lower():
            rank = 3
        if rank is None:
            continue
        score = rank * 2 + (0 if el["clickable"] or el["editable"] else 1)
        if best is None or score < best[0]:
            best = (score, el)
    return best[1] if best else None


def click(ref_or_text: str, *, actor: str = ACTOR, dry_run: bool = False, runner: Runner = subprocess.run) -> dict[str, Any]:
    """Tap by words, or by a ``ref`` from ``screen`` (n3 for a control, w7 for a page link or field)."""
    target = (ref_or_text or "").strip()
    if not target:
        raise AppDriverError("invalid", "say what to tap: the words on it, or a ref like w7")
    serial = _ready(runner)
    _prep(serial, runner)
    package = _front_ok(serial, runner)
    if dry_run:
        return {"dry_run": True, "detail": f"DRY RUN, nothing done: would tap {target!r} in {package} on the phone"}
    before = observe(serial, runner, with_text=False)
    m = re.fullmatch(r"([nw])(\d+)", target)
    safety.begin_action(f"phone:{package}", "click")
    try:
        if m and m.group(1) == "w":
            label = _tap_web(serial, int(m.group(2)), runner)["label"]
        else:
            elements = adb.dump_ui(serial, runner)
            el = next((e for e in elements if e["id"] == m.group(2)), None) if m else find_native(elements, target)
            if el is None and package == CHROME and not m:
                label = _tap_by_page_text(serial, target, runner)["label"]
            elif el is None:
                raise AppDriverError("not_found", f"nothing on the phone screen says {target!r}: call phone_driver_screen to see what is there, or scroll.")
            else:
                if el["secure"]:
                    raise AppDriverError("denied", "that is a password field and is not tapped by the model")
                reply_guard.check_tap(package, el["title"] or el["description"], el["resource"])  # a held Send raises
                adb.tap(serial, el["center"][0], el["center"][1], runner)
                label = el["title"] or el["description"] or el["resource"]
        time.sleep(0.9)
    finally:
        safety.end_action()
    after = observe(serial, runner, with_text=False)
    key = lambda o: (o.get("url"), o.get("package"), o.get("title"))  # noqa: E731
    for _ in range(4):  # a page takes a moment to start loading, and a link may open a new tab with no readable address yet
        if package != CHROME or (after.get("url") and not after.get("loading") and key(after) != key(before)):
            break
        time.sleep(0.8)
        after = observe(serial, runner, with_text=False)
    safety.audit("executed", "phone.click", {"package": package, "target": target[:60]}, actor)
    changed = key(before) != key(after)
    now = after.get("url") or after.get("package") or "nothing readable"
    label = _scrub(label)[:80]
    return {"dry_run": False, "tapped": label, "changed": changed, "now": after,
            "detail": f"tapped {label!r}; " + (f"the screen changed, now {now}" if changed else "the address and app did not change (a menu or button may still have opened: read the screen)")}


def _tap_by_page_text(serial: str, text: str, runner: Runner) -> dict[str, Any]:
    with _Chrome(serial, runner) as ch:
        if not ch.tab:
            raise AppDriverError("not_found", f"nothing on the phone screen says {text!r}")
        snap = cdp.page_snapshot(ch.port, ch.tab["id"], limit=3000)
    _web_labels[serial] = {e["i"]: e["l"] for e in snap["els"]}
    want = _norm(text)
    for pred in (lambda e: _norm(e["l"]) == want, lambda e: want in _norm(e["l"]), lambda e: want in e["h"].lower()):
        pool = [e for e in snap["els"] if pred(e) and not e["p"]]
        pool.sort(key=lambda e: (not e["v"], e["y"]))
        if pool:
            return _tap_web(serial, pool[0]["i"], runner)
    raise AppDriverError("not_found", f"no link, button or field on the page says {text!r}: call phone_driver_screen, or scroll for more.")


def tap_xy(x: int, y: int, *, actor: str = ACTOR, runner: Runner = subprocess.run) -> dict[str, Any]:
    serial = _ready(runner)
    _prep(serial, runner)
    package = _front_ok(serial, runner)
    w, h = _display(serial, runner)
    if not (0 <= int(x) < w and 0 <= int(y) < h):
        raise AppDriverError("invalid", f"that point is off the {w}x{h} screen")
    safety.begin_action(f"phone:{package}", "tap_xy")
    try:
        adb.tap(serial, int(x), int(y), runner)
        time.sleep(0.7)
    finally:
        safety.end_action()
    safety.audit("executed", "phone.tap_xy", {"package": package}, actor)
    after = observe(serial, runner, with_text=False)
    return {"detail": f"tapped ({int(x)}, {int(y)}); now {after.get('url') or after.get('package') or 'nothing readable'}", "now": after}


# --------------------------------------------------------------------------- type

def type_text(text: str, *, into: str | None = None, submit: bool = False, clear: bool = False, actor: str = ACTOR,
              dry_run: bool = False, runner: Runner = subprocess.run) -> dict[str, Any]:
    """Type into the field that has focus (tapping ``into`` first when given). On a Chrome page the page's own field
    is filled through DevTools, so any characters work; elsewhere ``input text`` types plain ASCII."""
    if text is None or text == "":
        raise AppDriverError("invalid", "text is required")
    if len(text) > 2000:
        raise AppDriverError("invalid", "text is too long (2000 characters at most)")
    safety.check_typed_text(text, {"secure": False, "title": into or "", "description": "", "placeholder": ""})
    serial = _ready(runner)
    _prep(serial, runner)
    package = _front_ok(serial, runner)
    if dry_run:
        return {"dry_run": True, "detail": f"DRY RUN, nothing done: would type {text[:40]!r} on the phone"}
    if into:
        click(into, actor=actor, runner=runner)
        time.sleep(0.5)
    safety.begin_action(f"phone:{package}", "type")
    where = "the focused field"
    try:
        done = False
        if package == CHROME:
            try:
                with _Chrome(serial, runner) as ch:
                    state = ch.eval("(function(){var a=document.activeElement;return a&&(a.tagName==='INPUT'||a.tagName==='TEXTAREA'||a.isContentEditable)"
                                    "?(a.type==='password'?'password':'ok'):'none'})()") if ch.tab else "none"
                    if state == "password":
                        raise AppDriverError("denied", "the focused field is a password field and is not typed into by the model")
                    if state == "ok":
                        if clear:
                            ch.eval("(function(){var a=document.activeElement;if(a.select)a.select();})()")
                        cdp.insert_text(ch.port, ch.tab["id"], text)  # type: ignore[index]
                        done, where = True, "the page field"
            except AppDriverError as exc:
                if exc.code == "denied":
                    raise
        if not done:
            if clear:
                adb.run(["shell", "input", "keyevent", "KEYCODE_MOVE_END"] + ["KEYCODE_DEL"] * 60, serial=serial, runner=runner)
            _type_native(serial, text, runner)
        draft = reply_guard.hold_submit(package, len(text)) if submit else None
        if submit and draft is None:
            time.sleep(0.2)
            adb.keyevent(serial, "KEYCODE_ENTER", runner)
            time.sleep(0.9)
    finally:
        safety.end_action()
    safety.audit("executed", "phone.type_text", {"package": package, "chars": len(text), "drafted": bool(draft)}, actor)
    if draft:
        return {"dry_run": False, "drafted": True, "draft": draft, "now": observe(serial, runner),
                "detail": f"DRAFTED, not sent: typed {len(text)} characters into {where} and did NOT press Enter. Reply mode is draft_first, so "
                          f"this reply waits for the owner's OK (draft {draft['id']} in {package}). Tell the owner it is waiting, then stop."}
    after = observe(serial, runner)
    hay = after.get("text", "") + after.get("url", "") + " ".join(after.get("lines", []))
    shown = text[:30] in hay
    note = "" if shown or submit else "; the text is not visible in what the screen reports (a field the page does not echo): read the screen to check"
    return {"dry_run": False, "detail": f"typed {len(text)} characters into {where}" + ("; pressed Enter" if submit else "") + note, "now": after}


def _type_native(serial: str, text: str, runner: Runner) -> None:
    if text.isascii() and text.isprintable():
        adb.input_text(serial, text, runner)
        return
    ime = adb.run(["shell", "ime", "list", "-s"], serial=serial, runner=runner, lenient=True)
    if "com.android.adbkeyboard" not in ime:
        raise AppDriverError("invalid", "only plain ASCII can be typed into a native app field; other characters work in a Chrome page field")
    adb.run(["shell", "am", "broadcast", "-a", "ADB_INPUT_TEXT", "--es", "msg", shlex.quote(text)], serial=serial, runner=runner)


# --------------------------------------------------------------------------- scroll, wait, evidence

def scroll(direction: str = "down", *, amount: float = 0.6, actor: str = ACTOR, runner: Runner = subprocess.run) -> dict[str, Any]:
    """Scroll the screen as a finger does. ``down`` shows what is further down the page."""
    if direction not in ("down", "up", "left", "right"):
        raise AppDriverError("invalid", "direction is up, down, left or right")
    serial = _ready(runner)
    _prep(serial, runner)
    package = _front_ok(serial, runner)
    w, h = _display(serial, runner)
    amount = max(0.1, min(0.9, float(amount)))
    cx, cy = w // 2, h // 2
    dy, dx = int(h * amount / 2), int(w * amount / 2)
    moves = {"down": (cx, cy + dy, cx, cy - dy), "up": (cx, cy - dy, cx, cy + dy),
             "right": (cx + dx, cy, cx - dx, cy), "left": (cx - dx, cy, cx + dx, cy)}
    safety.begin_action(f"phone:{package}", "scroll")
    try:
        adb.swipe(serial, *moves[direction], ms=350, runner=runner)
        time.sleep(0.5)
    finally:
        safety.end_action()
    safety.audit("executed", "phone.scroll", {"package": package, "direction": direction}, actor)
    return {"detail": f"scrolled {direction} in {package}"}


def wait_for(text: str, *, timeout: float = 10.0, actor: str = ACTOR, runner: Runner = subprocess.run) -> dict[str, Any]:
    """Wait until words show on the phone screen (the page text, for Chrome), up to ``timeout`` seconds."""
    want = _norm(text)
    if not want:
        raise AppDriverError("invalid", "say what to wait for")
    timeout = max(1.0, min(60.0, float(timeout)))
    serial = _ready(runner)
    started = time.monotonic()
    while True:
        _prep(serial, runner)
        _front_ok(serial, runner)
        seen = observe(serial, runner)
        hay = _norm(" ".join([seen.get("text", ""), seen.get("title", ""), seen.get("url", ""), *seen.get("lines", [])]))
        if want in hay:
            return {"found": True, "detail": f"VERIFIED: {text!r} is on the phone screen after {time.monotonic() - started:.1f}s", "now": seen}
        if time.monotonic() - started >= timeout:
            return {"found": False, "detail": f"NOT VERIFIED: {text!r} did not appear within {timeout:.0f}s; the phone shows {seen.get('url') or seen.get('package') or 'nothing readable'}", "now": seen}
        time.sleep(0.8)


def save_screenshot(path: str, *, runner: Runner = subprocess.run) -> str:
    """Write a PNG of the phone screen to ``path`` (evidence for the owner; the model reads screens with ``look``)."""
    serial = _ready(runner)
    _prep(serial, runner)
    _front_ok(serial, runner)
    with open(path, "wb") as fh:
        fh.write(adb.screenshot_png(serial, runner))
    return path
