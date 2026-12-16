"""Snapshot and act on the phone. Every act passes, in order: kill switch, ready phone, the app in front is allowed
(and not denied), the screen tree still matches the snapshot the model reasoned about, the typed text is not a
secret. Then it is audited. Same shape as ``app_driver.driver`` on the Mac."""

from __future__ import annotations

import itertools
import subprocess
import threading
import time
from typing import Any

from dourmouse.app_driver import safety
from dourmouse.app_driver.errors import AppDriverError

from . import adb, policy, reply_guard

SNAPSHOT_TTL = 60.0
KEYS = {"back": "KEYCODE_BACK", "home": "KEYCODE_HOME", "enter": "KEYCODE_ENTER", "wake": "KEYCODE_WAKEUP",
        "recent": "KEYCODE_APP_SWITCH", "delete": "KEYCODE_DEL", "tab": "KEYCODE_TAB", "search": "KEYCODE_SEARCH"}
#: "home" and "recent" leave the app that was checked, so they are allowed only with an allowed app in front.

_lock = threading.RLock()
_snapshots: dict[str, dict[str, Any]] = {}
_counter = itertools.count(1)
Runner = Any


def _ready(runner: Runner) -> str:
    safety.require_not_killed()
    return adb.pick_device(runner)


def status(runner: Runner = subprocess.run) -> dict[str, Any]:
    info: dict[str, Any] = {"adb": adb.find_adb() is not None, "kill": safety.kill_info(), "allowed": policy.list_allowed()}
    try:
        serial = adb.pick_device(runner)
        info.update(ready=True, serial=serial, screen_on=adb.screen_on(serial, runner), foreground=adb.foreground_package(serial, runner))
    except AppDriverError as exc:
        info.update(ready=False, problem=str(exc))
    return info


def battery(runner: Runner = subprocess.run) -> dict[str, Any]:
    """Read-only: level, charging and temperature from ``dumpsys battery``."""
    from dourmouse.phone_driver import awake

    return awake.battery(_ready(runner), runner)


def _awake(serial: str, runner: Runner) -> None:
    """Before a phone action: screen on, lock screen dismissed (Smart Lock permitting), stay awake while charging."""
    from dourmouse.phone_driver import awake

    awake.ready_screen(serial, runner)


def _front(serial: str, runner: Runner) -> str:
    package = adb.foreground_package(serial, runner)
    policy.check_drivable(package)
    return package


def snapshot(*, actor: str = "model", runner: Runner = subprocess.run) -> dict[str, Any]:
    serial = _ready(runner)
    from dourmouse.phone_driver import awake

    if not awake.ready_screen(serial, runner):  # wakes, unlocks (Smart Lock permitting) and keeps the screen on
        raise AppDriverError("not_running", "the phone is on its lock screen and Smart Lock did not open it. The owner must unlock it once; then ask again.")
    package = _front(serial, runner)
    elements = adb.dump_ui(serial, runner)
    for el in elements:
        el["title"] = safety.scrub(el["title"]) or ""
        el["description"] = safety.scrub(el["description"]) or ""
    # the tree can hold a window of another package (a permission dialog): refuse to hand it over as this app's
    foreign = sorted({e["package"] for e in elements if e["package"] and e["package"] != package})
    for other in foreign:
        if (policy.deny_reason(other) or not policy.is_allowed(other)) and other != "android":
            raise AppDriverError("denied", f"a window from {other} is on screen over {package}; it is not allowed, so nothing is read.")
    snap_id = f"p{next(_counter)}"
    with _lock:
        for k in [k for k, v in _snapshots.items() if time.time() - v["at"] > SNAPSHOT_TTL]:
            del _snapshots[k]
        _snapshots[snap_id] = {"at": time.time(), "serial": serial, "package": package, "elements": {e["id"]: e for e in elements}}
    safety.audit("executed", "phone.snapshot", {"package": package}, actor)
    return {"snapshot_id": snap_id, "package": package, "elements": elements, "count": len(elements)}


def look(question: str = "", *, actor: str = "model", runner: Runner = subprocess.run, describe_fn=None) -> str:
    from dourmouse.phone_driver import awake

    """Describe the phone screen in words from a screenshot, for what the control tree cannot show (images, canvas,
    web views). Same gate as a snapshot: an allowed app in front, screen on. The image goes to the Claude CLI with
    tools off (``phone.eyes``) and is not stored."""
    serial = _ready(runner)
    if not awake.ready_screen(serial, runner):
        raise AppDriverError("not_running", "the phone is on its lock screen and Smart Lock did not open it. The owner must unlock it once; then ask again.")
    package = _front(serial, runner)
    png = adb.screenshot_png(serial, runner)
    if adb.foreground_package(serial, runner) != package:
        raise AppDriverError("not_frontmost", "the app in front changed while the screenshot was taken; try again.")
    if describe_fn is None:
        from dourmouse.phone import eyes

        def describe_fn(data: bytes, q: str) -> str:
            try:
                return eyes.look(data, q or "Describe what is on this phone screen: the app, the main controls and any text. Three sentences at most.")
            except eyes.EyesError as exc:
                raise AppDriverError("failed", str(exc)) from exc
    started = time.perf_counter()
    answer = safety.scrub(describe_fn(png, question)) or ""
    try:
        from dourmouse import model_trace

        model_trace.record_call(
            route="phone_look", model="screenshot_describer", label="phone",
            latency_ms=(time.perf_counter() - started) * 1000.0,
            step_input=f"{package}: {question or 'describe screen'}", action=f"described {len(answer)} chars",
        )
    except Exception:  # noqa: BLE001 - tracing must never break the phone driver
        pass
    safety.audit("executed", "phone.look", {"package": package}, actor)
    return answer


def _sig(el: dict[str, Any]) -> tuple:
    return (el["role"], el["resource"], el["title"], el["description"], el["bounds"])


def _resolve(snapshot_id: str, element_id: str, serial: str, runner: Runner) -> tuple[dict[str, Any], dict[str, Any]]:
    with _lock:
        snap = _snapshots.get(snapshot_id)
    if snap is None or time.time() - snap["at"] > SNAPSHOT_TTL:
        raise AppDriverError("stale", "that snapshot is too old or unknown: take a new phone_driver_snapshot.")
    if snap["serial"] != serial:
        raise AppDriverError("stale", "the connected phone changed since that snapshot; take a new one.")
    package = _front(serial, runner)
    if package != snap["package"]:
        raise AppDriverError("not_frontmost", f"{package} is in front now, not {snap['package']}: take a new snapshot.")
    old = snap["elements"].get(str(element_id))
    if old is None:
        raise AppDriverError("invalid", f"no element {element_id!r} in that snapshot")
    fresh = adb.dump_ui(serial, runner)
    match = next((e for e in fresh if _sig(e) == _sig(old)), None)
    if match is None:
        raise AppDriverError("tree_changed", "the screen changed since the snapshot (that control moved or went): take a new snapshot.")
    return snap, match


def describe(snapshot_id: str, element_id: str) -> str:
    with _lock:
        snap = _snapshots.get(snapshot_id)
    el = snap["elements"].get(str(element_id)) if snap else None
    if snap is None or not el:
        return f"element {element_id} of {snapshot_id} (unknown or expired)"
    label = el["title"] or el["description"] or el["resource"] or el["role"]
    return f"{label[:60]!r} ({el['role']}) in {snap['package']} on the phone"


def act(snapshot_id: str, element_id: str, action: str, *, text: str | None = None, direction: str = "down",
        dry_run: bool = False, actor: str = "model", runner: Runner = subprocess.run) -> dict[str, Any]:
    if action not in ("tap", "type", "swipe"):
        raise AppDriverError("invalid", f"unknown action {action!r}")
    serial = _ready(runner)
    snap, el = _resolve(snapshot_id, element_id, serial, runner)
    if action == "type":
        if text is None or text == "":
            raise AppDriverError("invalid", "text is required")
        safety.check_typed_text(text, {"secure": el["secure"], "title": el["title"], "description": el["description"],
                                       "placeholder": el["resource"]})
        if not el["editable"]:
            raise AppDriverError("invalid", "that element is not a text field")
    detail = {"tap": f"tap {describe(snapshot_id, element_id)}", "type": f"type into {describe(snapshot_id, element_id)}",
              "swipe": f"swipe {direction} on {describe(snapshot_id, element_id)}"}[action]
    if dry_run:
        return {"dry_run": True, "detail": f"DRY RUN, nothing done: would {detail}"}
    safety.require_not_killed()
    safety.begin_action(f"phone:{snap['package']}", action)
    try:
        x, y = el["center"]
        if action == "tap":
            reply_guard.check_tap(snap["package"], el["title"] or el["description"], el["resource"])  # a held Send raises
            adb.tap(serial, x, y, runner)
        elif action == "type":
            adb.tap(serial, x, y, runner)
            time.sleep(0.3)
            adb.input_text(serial, text or "", runner)
        else:
            x1, y1, x2, y2 = el["bounds"]
            w, h = max(1, x2 - x1), max(1, y2 - y1)
            moves = {"down": (x, y1 + int(h * .75), x, y1 + int(h * .25)), "up": (x, y1 + int(h * .25), x, y1 + int(h * .75)),
                     "left": (x1 + int(w * .25), y, x1 + int(w * .75), y), "right": (x1 + int(w * .75), y, x1 + int(w * .25), y)}
            if direction not in moves:
                raise AppDriverError("invalid", "direction is up, down, left or right")
            adb.swipe(serial, *moves[direction], runner=runner)
    finally:
        safety.end_action()
    safety.audit("executed", f"phone.{action}", {"package": snap["package"], "element": str(element_id)}, actor)
    return {"dry_run": False, "detail": detail}


def press_key(key: str, *, dry_run: bool = False, actor: str = "model", runner: Runner = subprocess.run) -> dict[str, Any]:
    name = KEYS.get((key or "").strip().lower())
    if name is None:
        raise AppDriverError("invalid", f"key is one of: {', '.join(sorted(KEYS))}")
    serial = _ready(runner)
    if name != "KEYCODE_WAKEUP":
        front = _front(serial, runner)
        if name == "KEYCODE_ENTER" and not dry_run:
            held = reply_guard.hold_submit(front, 0)  # Enter sends in a chat app: held while the mode is draft_first
            if held:
                raise AppDriverError("needs_owner_ok", f"reply mode is draft_first: Enter would send in {front}, so it is held for the owner's OK "
                                     f"(draft {held['id']}). Nothing was sent. Tell the owner it is waiting, then stop.")
    elif adb.screen_on(serial, runner):
        return {"dry_run": dry_run, "detail": "the phone screen is already on"}
    if dry_run:
        return {"dry_run": True, "detail": f"DRY RUN, nothing done: would press {key} on the phone"}
    safety.begin_action("phone", f"key {key}")
    try:
        if name == "KEYCODE_WAKEUP":
            adb.wake(serial, runner)
        else:
            adb.keyevent(serial, name, runner)
    finally:
        safety.end_action()
    safety.audit("executed", "phone.key", {"key": key}, actor)
    return {"dry_run": False, "detail": f"pressed {key} on the phone"}


def open_app(package: str, *, dry_run: bool = False, actor: str = "model", runner: Runner = subprocess.run) -> dict[str, Any]:
    from dourmouse.phone_driver import names

    if names.needs_resolving(package):
        # an app name ("camera") or a wrong guess (com.android.camera): pick what is installed, OnePlus first
        serial = _ready(runner)
        package = names.resolve(package, names.installed_packages(serial, runner))
    package = adb.check_package(package)
    policy.check_drivable(package)  # denied or not allowed: refused before the phone is touched
    serial = _ready(runner)
    if dry_run:
        return {"dry_run": True, "detail": f"DRY RUN, nothing done: would open {package} on the phone"}
    _awake(serial, runner)  # opening was approved: wake the screen and keep it awake
    if not adb.screen_on(serial, runner):
        raise AppDriverError("not_running", "the phone screen is off and did not wake; wake it first (phone_driver_key wake).")
    safety.begin_action(f"phone:{package}", "open")
    try:
        adb.launch(serial, package, runner)
        for _ in range(8):
            if adb.foreground_package(serial, runner) == package:
                break
            time.sleep(1.0)
        else:
            raise AppDriverError("failed", f"{package} did not come to the front: it may not be installed, or the phone is locked.")
    finally:
        safety.end_action()
    safety.audit("executed", "phone.open", {"package": package}, actor)
    return {"dry_run": False, "detail": f"opened {package} on the phone"}


CHROME = "com.android.chrome"
SEARCH_URL = "https://www.google.com/search?q="
MAX_QUERY = 200


def search_web(query: str, *, dry_run: bool = False, actor: str = "model", runner: Runner = subprocess.run) -> dict[str, Any]:
    """Search Google in Chrome on the phone with one intent, then read the results.

    Tapping the address bar and typing takes about ten phone calls and breaks when another tab or a prompt is in the
    way. One ``am start`` with the search address is a single call. Same gate as any act: Chrome must be allowed, the
    screen on, and the query must not look like a password or key. The page text is scrubbed like a snapshot.
    """
    from urllib.parse import quote_plus

    query = " ".join((query or "").split())
    if not query or len(query) > MAX_QUERY:
        raise AppDriverError("invalid", f"the search must be 1 to {MAX_QUERY} characters")
    safety.check_typed_text(query, None)
    policy.check_drivable(CHROME)
    serial = _ready(runner)
    if dry_run:
        return {"dry_run": True, "detail": f"DRY RUN, nothing done: would search Google for {query!r} in Chrome on the phone", "results": []}
    _awake(serial, runner)  # the search itself was approved; Smart Lock opens a trusted phone
    if not adb.screen_on(serial, runner):
        raise AppDriverError("not_running", "the phone screen is off and did not wake.")
    from dourmouse.phone_driver import awake as _aw

    if _aw.keyguard_showing(serial, runner):
        # Seen live 2026-12-16: the page loads hidden behind the lock screen and Chrome times out. Never bypass the lock.
        raise AppDriverError("not_running", "the phone is on its lock screen and Smart Lock did not open it. Unlock it once, then ask again.")
    safety.begin_action(f"phone:{CHROME}", "search")
    try:
        adb.view_url(serial, SEARCH_URL + quote_plus(query), CHROME, runner)
        lines = _read_results(serial, runner)
    finally:
        safety.end_action()
    safety.audit("executed", "phone.search", {"query": query[:80]}, actor)
    return {"dry_run": False, "detail": f"searched Google for {query!r} in Chrome on the phone", "results": lines}


def _read_results(serial: str, runner: Runner) -> list[str]:
    """The results page text. Chrome's DevTools socket gives it in about a second; when that is not reachable the
    control tree is read, and failing that a screenshot is described."""
    from dourmouse.phone_driver import cdp

    why = ""
    try:
        text = _devtools_text(serial, runner, cdp)
    except AppDriverError as exc:
        text, why = "", str(exc)
    if text:
        return cdp.clean_results(safety.scrub(text) or "")
    lines: list[str] = []
    for _ in range(8):
        time.sleep(1.5)
        if not adb.screen_on(serial, runner):  # the phone sleeps after 30 seconds; the search is still in progress
            adb.wake(serial, runner)
            continue
        if adb.foreground_package(serial, runner) != CHROME:
            continue
        tree = adb.dump_ui(serial, runner)
        if any(e["resource"] == "url_bar" and "google.com/search" in (e["title"] + e["description"]) for e in tree):
            lines = _page_lines(tree)
            break
    else:
        from dourmouse.phone_driver import awake

        front = adb.foreground_package(serial, runner) or "nothing readable"
        state = "on the lock screen" if awake.keyguard_showing(serial, runner) else f"showing {front}"
        raise AppDriverError("failed", f"Chrome did not show the search results: the phone is {state}"
                                       + (f" (DevTools: {why})" if why else "") + ".")
    if len(lines) < 4:  # Chrome keeps web content out of the control tree: read the screenshot instead
        png = adb.screenshot_png(serial, runner)
        from dourmouse.phone import eyes

        try:
            lines = [safety.scrub(eyes.look(png, "Read this Google results page: first the answer or AI overview text if there is one, then each visible result as a title and a few words, one per line. No other text.")) or ""]
        except eyes.EyesError as exc:
            raise AppDriverError("failed", str(exc)) from exc
    return lines


def _devtools_text(serial: str, runner: Runner, cdp) -> str:
    """Wait for the search tab Dourmouse just opened and read its text. The tab is left open."""
    with cdp.forwarded(serial, None if runner is subprocess.run else runner) as port:
        for _ in range(10):
            mine = [t for t in cdp.tabs(port) if "google.com/search" in t.get("url", "")]
            if mine:
                tab = mine[0]
                text = cdp.page_text(port, tab["id"])
                if text.lstrip().startswith(("This site can’t be reached", "This site can't be reached")):
                    raise AppDriverError("failed", "Chrome on the phone could not reach Google (" + " ".join(text.split())[:120] + ").")
                if len(text) > 300:
                    return text  # the tab stays open: the owner may want to read the page too
            time.sleep(0.8)
    return ""



def _page_lines(elements: list[dict[str, Any]], limit: int = 25) -> list[str]:
    seen: list[str] = []
    for el in elements:
        for text in (el["title"], el["description"]):
            text = safety.scrub(text) or ""
            if len(text) >= 12 and text not in seen and "search?q=" not in text:
                seen.append(text[:160])
    return seen[:limit]
