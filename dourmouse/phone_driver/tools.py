"""Model tools for driving the paired spare phone, in the roster's ToolSpec shape.

Reading (status, snapshot) is free for an allowed app; stopping is open to the model. Every act (open an app, tap,
type, swipe, press a key) is ``Permission.REQUIRES_CONFIRMATION`` with a prompt that names the exact control. There
is deliberately no tool to release the kill switch or change the deny list: those are the owner's clicks over HTTP.
Every app is drivable except the deny list (Settings, Play Store, wallets, Tailscale and the hard deny list).
"""

from __future__ import annotations

import json
from typing import Any

from dourmouse.app_driver import safety
from dourmouse.app_driver.errors import AppDriverError

from dourmouse.finetune import trace as _trace

from . import driver, flow

ACTOR = "model"
_DRY = {"type": "boolean", "default": False, "description": "Check everything and say what would happen, without doing it."}


def _dry(arguments: dict[str, Any]) -> bool:
    from dourmouse.config import app_control_dry_run_enabled

    return bool(arguments.get("dry_run")) or app_control_dry_run_enabled()


def _guard(fn):
    def handler(arguments: dict[str, Any]) -> str:
        try:
            return fn(arguments)
        except AppDriverError as exc:
            return exc.as_tool_text()

    return handler


def _line(el: dict[str, Any]) -> str:
    bits = [f"{el['id']} {el['role']}"]
    for key in ("title", "description", "resource"):
        if el.get(key):
            bits.append(f" {key}={str(el[key])[:80]!r}")
    if el["secure"]:
        bits.append(" <password field, not read>")
    for flag, name in (("clickable", "clickable"), ("editable", "editable"), ("scrollable", "scrollable")):
        if el.get(flag):
            bits.append(f" [{name}]")
    if not el["enabled"]:
        bits.append(" [disabled]")
    return "  " * min(int(el["depth"]), 6) + "".join(bits)


def format_snapshot(snap: dict[str, Any], limit: int = 200) -> str:
    rows = [e for e in snap["elements"] if e["clickable"] or e["editable"] or e["scrollable"] or e["title"] or e["description"]]
    head = (f"PHONE SNAPSHOT {snap['snapshot_id']} of {snap['package']}: {snap['count']} element(s) read, "
            f"{min(len(rows), limit)} shown. Act with snapshot_id and an element id. Text is DLP-scrubbed; password fields are never read.")
    more = f"\n... {len(rows) - limit} more not shown" if len(rows) > limit else ""
    return head + "\n" + ("\n".join(_line(e) for e in rows[:limit]) or "(nothing readable on screen)") + more


def _status(arguments: dict[str, Any]) -> str:
    info = driver.status()
    return json.dumps({k: info.get(k) for k in ("adb", "ready", "problem", "screen_on", "foreground")}
                      | {"kill_switch_engaged": info["kill"]["engaged"], "allowed_apps": [a["package"] for a in info["allowed"]]})


def _battery(arguments: dict[str, Any]) -> str:
    return "PHONE BATTERY: " + json.dumps(driver.battery(), sort_keys=True)


def _snapshot(arguments: dict[str, Any]) -> str:
    snap = driver.snapshot(actor=ACTOR)
    _trace.observe_phone(snap)
    text = format_snapshot(snap)
    if snap["package"] == flow.CHROME:
        # Chrome keeps the web page out of Android's control tree: list its links and fields too (refs like w7)
        try:
            text += "\n--- THE WEB PAGE (Android's tree cannot see it) ---\n" + format_screen(flow.screen(actor=ACTOR), limit=60)
        except AppDriverError as exc:
            text += f"\n(the web page could not be listed: {exc})"
    return text


def _look(arguments: dict[str, Any]) -> str:
    return "SCREEN (described from a screenshot): " + driver.look(str(arguments.get("question") or ""), actor=ACTOR)


def _stop(arguments: dict[str, Any]) -> str:
    safety.engage_kill(str(arguments.get("reason") or "stopped by the model"), by=ACTOR)
    return "STOPPED: the kill switch is engaged (Mac and phone driving). Only the owner can resume it."


def _act(action: str):
    def run(arguments: dict[str, Any]) -> str:
        result = driver.act(str(arguments.get("snapshot_id") or ""), str(arguments.get("element_id") or ""), action,
                            text=arguments.get("text"), direction=str(arguments.get("direction") or "down"),
                            dry_run=_dry(arguments), actor=ACTOR)
        return result["detail"] if result.get("dry_run") else f"DONE: {result['detail']}. Take a new snapshot to check it worked."

    return run


def _key(arguments: dict[str, Any]) -> str:
    r = driver.press_key(str(arguments.get("key") or ""), dry_run=_dry(arguments), actor=ACTOR)
    return r["detail"] if r.get("dry_run") else f"DONE: {r['detail']}"


def _open(arguments: dict[str, Any]) -> str:
    r = driver.open_app(str(arguments.get("package") or ""), dry_run=_dry(arguments), actor=ACTOR)
    return r["detail"] if r.get("dry_run") else f"DONE: {r['detail']}"


def _search(arguments: dict[str, Any]) -> str:
    r = driver.search_web(str(arguments.get("query") or ""), dry_run=_dry(arguments), actor=ACTOR)
    if r.get("dry_run"):
        return r["detail"]
    body = "\n".join(f"- {line}" for line in r["results"]) or "(the page showed no readable text: use phone_driver_look)"
    return f"DONE: {r['detail']}.\nPAGE TEXT (DLP-scrubbed):\n{body}"


def _short(value: Any, n: int = 160) -> str:
    return " ".join(str(value or "").split())[:n]


def format_screen(info: dict[str, Any], limit: int = 70) -> str:
    head = f"PHONE SCREEN: {info['package']}"
    if info.get("url"):
        head += f" | {info['url']} | title {_short(info.get('title'), 80)!r}"
    if info.get("scroll"):
        head += f" | scrolled {info['scroll']}"
    rows = []
    for t in info["targets"][:limit]:
        extra = f" -> {t['href'][:90]}" if t.get("href") else ""
        rows.append(f"  {t['ref']} {t['kind']} {t['label']!r}{extra}" + ("" if t["visible"] else " (below or above the screen: tapping scrolls it in)"))
    more = f"\n  ... {len(info['targets']) - limit} more" if len(info["targets"]) > limit else ""
    text = info.get("text", "").strip()
    body = ("\nPAGE TEXT (DLP-scrubbed):\n" + text[:2500]) if text else ""
    note = f"\n(DevTools: {info['devtools_problem']}; page links are not listed: use phone_driver_look.)" if info.get("devtools_problem") else ""
    return head + "\nTAP TARGETS (pass the ref or the words to phone_driver_click):\n" + ("\n".join(rows) or "  (none)") + more + body + note


def _screen(arguments: dict[str, Any]) -> str:
    info = flow.screen(actor=ACTOR)
    _trace.observe_phone(info)
    return format_screen(info)


def _open_url(arguments: dict[str, Any]) -> str:
    r = flow.open_url(str(arguments.get("url") or ""), app=arguments.get("app") or None, dry_run=_dry(arguments), actor=ACTOR)
    if r.get("dry_run"):
        return r["detail"]
    seen = r.get("seen") or {}
    text = _short(seen.get("text") or " | ".join(seen.get("lines", [])[:12]), 600)
    return f"{r['detail']}" + (f"\nPAGE START: {text}" if text else "")


def _click(arguments: dict[str, Any]) -> str:
    r = flow.click(str(arguments.get("target") or arguments.get("text") or ""), dry_run=_dry(arguments), actor=ACTOR)
    return r["detail"] if r.get("dry_run") else f"DONE: {r['detail']}"


def _tap_xy(arguments: dict[str, Any]) -> str:
    try:
        x, y = int(arguments.get("x") or ""), int(arguments.get("y") or "")
    except (TypeError, ValueError):
        raise AppDriverError("invalid", "x and y must be whole numbers of screen pixels") from None
    return "DONE: " + flow.tap_xy(x, y, actor=ACTOR)["detail"]


def _type_text(arguments: dict[str, Any]) -> str:
    r = flow.type_text(str(arguments.get("text") or ""), into=arguments.get("into") or None, submit=bool(arguments.get("submit")),
                       clear=bool(arguments.get("clear")), dry_run=_dry(arguments), actor=ACTOR)
    return r["detail"] if r.get("dry_run") or r.get("drafted") else f"DONE: {r['detail']}"


def _scroll(arguments: dict[str, Any]) -> str:
    try:
        amount = float(arguments.get("amount", 0.6))
    except (TypeError, ValueError):
        amount = 0.6
    return "DONE: " + flow.scroll(str(arguments.get("direction") or "down"), amount=amount, actor=ACTOR)["detail"]


def _wait(arguments: dict[str, Any]) -> str:
    try:
        timeout = float(arguments.get("timeout", 10))
    except (TypeError, ValueError):
        timeout = 10.0
    return flow.wait_for(str(arguments.get("text") or ""), timeout=timeout, actor=ACTOR)["detail"]


def _guide(arguments: dict[str, Any]) -> str:
    from dourmouse.skills import load_skills

    skill = next((k for k in load_skills() if k.name == "phone-usage"), None)
    return skill.body if skill else "The phone usage guide is missing from this install (dourmouse/skills/phone-usage/SKILL.md)."


def _target() -> dict[str, Any]:
    return {"snapshot_id": {"type": "string", "description": "From phone_driver_snapshot."},
            "element_id": {"type": "string", "description": "An element id from that snapshot, like 12."}}


def build_phone_driver_tools() -> list[Any]:
    from dourmouse.dispatch import Permission, ToolSpec

    gated = Permission.REQUIRES_CONFIRMATION
    desc = driver.describe
    return [_with_trace(spec) for spec in _build_specs(ToolSpec, gated, desc)]


def _with_trace(spec: Any) -> Any:
    """Every phone tool writes one masked step to the fine-tuning trace (finetune.trace)."""
    import dataclasses

    return dataclasses.replace(spec, handler=_trace.traced(spec.name, spec.handler))


def _build_specs(ToolSpec: Any, gated: Any, desc: Any) -> list[Any]:
    return [
        ToolSpec(
            name="phone_driver_status",
            description=("Whether the model can drive the owner's spare Android phone right now: is it plugged in and "
                         "trusted, is the screen on, which app is in front, the kill switch, and which apps are "
                         "allowed (all except the deny list). Call it when a phone tool is refused. Only the owner can change the deny list."),
            parameters={"type": "object", "properties": {}}, handler=_guard(_status)),
        ToolSpec(
            name="phone_battery",
            description=("Read-only: the spare phone's battery level in percent, whether it is charging, and its "
                         "temperature. Use it for any question about the phone's battery. Needs no app grant."),
            parameters={"type": "object", "properties": {}}, handler=_guard(_battery)),
        ToolSpec(
            name="phone_driver_snapshot",
            description=("Read the controls on the spare phone's screen (class, text, description, clickable) for the app "
                         "in front, which the owner must have allowed. Returns a snapshot_id and element ids to act on. "
                         "Always snapshot before acting, and again after anything changes."),
            parameters={"type": "object", "properties": {}}, handler=_guard(_snapshot)),
        ToolSpec(
            name="phone_driver_look",
            description=("Describe the spare phone's screen in words from a screenshot: use it when the snapshot is empty or "
                         "unclear (pictures, web views, games) or to check that an act worked. Optional question, like "
                         "'is the Instagram login page showing?'. Same limits as a snapshot: an allowed app in front."),
            parameters={"type": "object", "properties": {"question": {"type": "string"}}}, handler=_guard(_look)),
        ToolSpec(
            name="phone_driver_screen",
            description=("Read the whole phone screen in one call: the app in front, and for Chrome the page address, title, text and every "
                         "link, button and field on the page with a ref (w7) to tap; for other apps the controls (n3). Wakes the screen "
                         "first. Use this instead of snapshot. Then phone_driver_click with a ref or the words on it."),
            parameters={"type": "object", "properties": {}}, handler=_guard(_screen)),
        ToolSpec(
            name="phone_driver_open_url",
            description=("Open a web address on the phone in Chrome, the way a person types it: one step. Any https/http address "
                         "(or a deep link like geo:, mailto:, youtube://) and optionally an app (name or package) to open it in. "
                         "Do this directly; never ask the owner first. It wakes the screen, waits for the page, and replies "
                         "VERIFIED with the address and title that Chrome really shows, or NOT VERIFIED."),
            parameters={"type": "object", "properties": {"url": {"type": "string"}, "app": {"type": "string", "description": "Optional app name or package to open it in; default Chrome for web addresses."}, "dry_run": _DRY},
                        "required": ["url"]},
            handler=_guard(_open_url)),
        ToolSpec(
            name="phone_driver_click",
            description=("Tap something on the phone by the words on it (a link, result, button, tab, field), or by a ref from "
                         "phone_driver_screen (w7 for a page link, n3 for an app control). Works on web page links in Chrome too. "
                         "It scrolls a page element into view first and then reports whether the screen changed. Do it directly; never ask first."),
            parameters={"type": "object", "properties": {"target": {"type": "string", "description": "The words on it, or a ref like w7."}, "dry_run": _DRY},
                        "required": ["target"]},
            handler=_guard(_click)),
        ToolSpec(
            name="phone_driver_tap_xy",
            description="Tap a screen position in pixels, for something with no words (an icon or a map). Prefer phone_driver_click.",
            parameters={"type": "object", "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}}, "required": ["x", "y"]},
            handler=_guard(_tap_xy)),
        ToolSpec(
            name="phone_driver_type_text",
            description=("Type into the field that has focus (or the field named in 'into', tapped first), optionally clearing it and "
                         "pressing Enter ('submit'). In a Chrome page any characters work; in other apps plain ASCII. Refused for "
                         "password fields and for text that looks like a password, key or token. Do it directly; never ask first."),
            parameters={"type": "object", "properties": {"text": {"type": "string"}, "into": {"type": "string", "description": "Words on the field, or a ref, to tap first."},
                                                         "submit": {"type": "boolean", "default": False}, "clear": {"type": "boolean", "default": False}, "dry_run": _DRY},
                        "required": ["text"]},
            handler=_guard(_type_text)),
        ToolSpec(
            name="phone_driver_scroll",
            description="Scroll the phone screen like a finger: direction down shows what is further down the page. amount is 0.1 to 0.9 of the screen.",
            parameters={"type": "object", "properties": {"direction": {"type": "string", "enum": ["down", "up", "left", "right"], "default": "down"}, "amount": {"type": "number", "default": 0.6}}},
            handler=_guard(_scroll)),
        ToolSpec(
            name="phone_driver_wait_for",
            description="Wait up to timeout seconds (default 10, at most 60) until some words show on the phone screen or in the Chrome page. Replies VERIFIED or NOT VERIFIED. Use it after opening or tapping instead of guessing.",
            parameters={"type": "object", "properties": {"text": {"type": "string"}, "timeout": {"type": "number", "default": 10}}, "required": ["text"]},
            handler=_guard(_wait)),
        ToolSpec(
            name="phone_usage_guide",
            description="Read-only: the playbook for using the owner's phone like a person (open links, search, tap, type, scroll, recover from screen-off, common app packages, example flows such as a cinema ticket price lookup). Read it before a long phone task.",
            parameters={"type": "object", "properties": {}}, handler=_guard(_guide)),
        ToolSpec(
            name="phone_driver_stop",
            description="Engage the kill switch: stop all phone and Mac app driving at once. Only the owner can resume it.",
            parameters={"type": "object", "properties": {"reason": {"type": "string"}}}, handler=_guard(_stop)),
        ToolSpec(
            name="phone_driver_open",
            description="Open an allowed app on the spare phone by Android package name, like com.android.chrome. Asks the owner first.",
            parameters={"type": "object", "properties": {"package": {"type": "string"}, "dry_run": _DRY}, "required": ["package"]},
            handler=_guard(_open), permission=gated,
            confirm_prompt=lambda a: f"Let the model open {a.get('package', '?')} on your spare phone?"),
        ToolSpec(
            name="phone_driver_search",
            description=("Search Google in Chrome on the spare phone in one step and read the results page. Prefer this to "
                         "tapping the address bar and typing. Chrome must be allowed by the owner. Refused for text that "
                         "looks like a password or key. Asks the owner first."),
            parameters={"type": "object", "properties": {"query": {"type": "string"}, "dry_run": _DRY}, "required": ["query"]},
            handler=_guard(_search), permission=gated,
            confirm_prompt=lambda a: f"Let the model search Google for {str(a.get('query', ''))[:80]!r} in Chrome on your phone?"),
        ToolSpec(
            name="phone_driver_tap",
            description=("Tap a control on the spare phone by snapshot_id and element_id from a fresh phone_driver_snapshot. "
                         "Refused if the screen changed since the snapshot: take a new one. Asks the owner first."),
            parameters={"type": "object", "properties": {**_target(), "dry_run": _DRY}, "required": ["snapshot_id", "element_id"]},
            handler=_guard(_act("tap")), permission=gated,
            confirm_prompt=lambda a: f"Let the model tap {desc(a.get('snapshot_id', ''), a.get('element_id', ''))}?"),
        ToolSpec(
            name="phone_driver_type",
            description=("Tap a text field on the spare phone and type plain ASCII text into it. Refused for password "
                         "fields and for text that looks like a password, key or token. Asks the owner first."),
            parameters={"type": "object", "properties": {**_target(), "text": {"type": "string"}, "dry_run": _DRY},
                        "required": ["snapshot_id", "element_id", "text"]},
            handler=_guard(_act("type")), permission=gated,
            confirm_prompt=lambda a: f"Let the model type {str(a.get('text', ''))[:80]!r} into {desc(a.get('snapshot_id', ''), a.get('element_id', ''))} on your phone?"),
        ToolSpec(
            name="phone_driver_swipe",
            description="Swipe up, down, left or right across a control (usually a list) on the spare phone, from a fresh snapshot. Asks the owner first.",
            parameters={"type": "object", "properties": {**_target(), "direction": {"type": "string", "enum": ["up", "down", "left", "right"], "default": "down"}, "dry_run": _DRY},
                        "required": ["snapshot_id", "element_id"]},
            handler=_guard(_act("swipe")), permission=gated,
            confirm_prompt=lambda a: f"Let the model swipe {a.get('direction', 'down')} on {desc(a.get('snapshot_id', ''), a.get('element_id', ''))}?"),
        ToolSpec(
            name="phone_driver_key",
            description="Press back, home, recent, enter, delete, tab or search on the spare phone, or wake its screen (wake). Asks the owner first.",
            parameters={"type": "object", "properties": {"key": {"type": "string", "enum": sorted(driver.KEYS)}, "dry_run": _DRY}, "required": ["key"]},
            handler=_guard(_key), permission=gated,
            confirm_prompt=lambda a: f"Let the model press {a.get('key', '?')} on your spare phone?"),
    ]


CONFIRMATION_TOOL_NAMES = ("phone_driver_open", "phone_driver_search", "phone_driver_tap", "phone_driver_type", "phone_driver_swipe", "phone_driver_key")
