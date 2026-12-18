"""Step trace collector: one masked JSONL line per phone or browser step.

A step is (what the model saw, the action it chose, what happened). Everything private is masked before the line
is written (``masking``): there is no raw store and no later scrub. Kept: app id, action type, element roles,
coordinates, outcome. Never kept: message text, names, numbers, emails, page text, typed text (only its length).

File: ``<user_config_dir>/finetune/steps.jsonl``, rotated at ``MAX_BYTES`` to ``steps.jsonl.1`` (one generation).
Hooks: ``traced`` wraps the phone tool handlers (see ``phone_driver.tools``), ``browser_step`` is called by the
browser agent's step log. A write failure never breaks a driver call. Off with ``DOURMOUSE_FINETUNE_TRACE=0``.
"""

from __future__ import annotations

import contextvars
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from . import apps, denylist
from .masking import Masker

SCHEMA_VERSION = 1
MAX_BYTES = 20 * 1024 * 1024
MAX_ELEMENTS = 40

_LOCK = threading.RLock()
_GOAL: contextvars.ContextVar[str] = contextvars.ContextVar("finetune_goal", default="")
_TARGET: contextvars.ContextVar[str] = contextvars.ContextVar("finetune_target", default="")
_state: dict[str, Any] = {"masker": None, "obs": {}, "task": None, "step": 0}

#: phone tool name -> action type recorded
PHONE_ACTIONS = {
    "phone_driver_open": "open_app", "phone_driver_open_url": "open_url", "phone_driver_search": "search",
    "phone_driver_click": "click", "phone_driver_tap_xy": "tap_xy", "phone_driver_type_text": "type_text",
    "phone_driver_scroll": "scroll", "phone_driver_wait_for": "wait_for", "phone_driver_tap": "tap",
    "phone_driver_type": "type", "phone_driver_swipe": "swipe", "phone_driver_key": "key",
}
_SAFE_KEYS = frozenset("Enter Tab Escape Backspace Delete Space ArrowDown ArrowUp ArrowLeft ArrowRight PageDown PageUp Home End".split())
BROWSER_KINDS = {"open": "open_url", "click": "click", "fill": "type_text", "fill_form": "fill_form",
                 "select": "select", "press": "key", "show_source": "open_url"}


def enabled() -> bool:
    return os.environ.get("DOURMOUSE_FINETUNE_TRACE", "1").strip().lower() not in ("0", "false", "no", "off")


def trace_path() -> Path:
    from dourmouse.config import user_config_dir

    return user_config_dir() / "finetune" / "steps.jsonl"


def set_goal(label: str, target: str = "") -> contextvars.Token:
    """A short goal label for the steps that follow ('send_reply', 'read_notes'). Masked like any text.

    ``target`` is what the next act is aimed at (an address, a link's label, a key). It is masked the same way as page
    labels, so a link named in the goal gets the same placeholder as that link on the screen and the model can match
    them. Key names from a fixed list are kept as they are."""
    _TARGET.set(str(target or "")[:200])
    return _GOAL.set(str(label or "")[:60])


def new_task(task_id: str | None = None) -> str:
    """Start a new task: fresh placeholder map and step counter. Called when a driving session begins."""
    with _LOCK:
        _state.update(masker=Masker(), obs={}, task=task_id or uuid.uuid4().hex[:8], step=0)
        _state.pop("pending_browser", None)
    return str(_state["task"])


def masker() -> Masker:
    """The live masker: inference masks what the model reads with it and unmasks what the model answers."""
    with _LOCK:
        if _state["masker"] is None:
            new_task()
        return _state["masker"]


def _host(url: str) -> str:
    u = str(url or "").strip()
    return (urlparse(u if "//" in u else "//" + u).netloc or "")[:60]


# ---- observation summaries ---------------------------------------------------------------------------------

def phone_observation(info: dict[str, Any]) -> dict[str, Any]:
    """From ``flow.screen`` output ({package, targets, url}) or a snapshot ({package, elements})."""
    m = masker()
    package = str(info.get("package") or "")
    els: list[dict[str, Any]] = []
    for t in info.get("targets", [])[:MAX_ELEMENTS]:
        els.append({"ref": t.get("ref", ""), "role": str(t.get("kind", ""))[:24], "label": m.text(t.get("label")),
                    "visible": bool(t.get("visible", True))})
    for e in info.get("elements", []):
        if len(els) >= MAX_ELEMENTS:
            break
        if not (e.get("clickable") or e.get("editable") or e.get("scrollable") or e.get("title") or e.get("description")):
            continue
        els.append({"ref": f"n{e.get('id', '')}", "role": str(e.get("role", ""))[:40], "res": m.resource(e.get("resource")),
                    "label": m.text(e.get("title") or e.get("description")), "click": bool(e.get("clickable")),
                    "edit": bool(e.get("editable")), "xy": list(e.get("center") or [])[:2]})
    obs: dict[str, Any] = {"app": package, "tag": apps.phone_tag(package), "elements": els}
    if info.get("url"):
        obs["host"] = _host(str(info["url"]))
        obs["page_tag"] = apps.web_tag(str(info["url"]))
        if obs["tag"] == "chrome" and obs["page_tag"] in ("classroom", "mail", "messaging", "docs", "video"):
            obs["tag"] = obs["page_tag"]  # a web app inside Chrome is tagged as that app
    return obs


_ELEMENT_LINE = re.compile(r"""^-\s+(?:(e\d+)\s+)?\[([^\]]+)\]\s+(['"])(.*?)\3""")


def browser_observation(summary: str) -> dict[str, Any]:
    """From the browser agent's page summary text: the page host and element lines only, labels masked."""
    m = masker()
    els: list[dict[str, Any]] = []
    host = ""
    for line in str(summary or "").splitlines():
        s = line.strip()
        if not host and s.lower().startswith(("url:", "page:")):
            address = s.split(":", 1)[1].strip()
            if denylist.denied(address):
                return {"app": "", "tag": "denied", "denied": True, "elements": []}  # nothing of a private page is kept
            host = _host(address)
            continue
        hit = _ELEMENT_LINE.match(s)
        if hit and len(els) < MAX_ELEMENTS:
            els.append({"ref": hit.group(1) or "", "role": hit.group(2).lower()[:24], "label": m.text(hit.group(4))})
    return {"app": host or "web", "tag": apps.web_tag(host), "elements": els}


def note_observation(source: str, obs: dict[str, Any]) -> None:
    with _LOCK:
        _state["obs"][source] = obs


def observe_phone(info: dict[str, Any]) -> None:
    try:
        if enabled():
            note_observation("phone", phone_observation(info))
    except Exception:  # noqa: BLE001 - collecting must never break a driver call
        pass


def observe_browser(summary: str) -> None:
    try:
        if enabled():
            note_observation("browser", browser_observation(summary))
    except Exception:  # noqa: BLE001
        pass


# ---- writing -----------------------------------------------------------------------------------------------

def _rotate(path: Path) -> None:
    try:
        if path.exists() and path.stat().st_size >= MAX_BYTES:
            os.replace(path, path.with_name(path.name + ".1"))
    except OSError:
        pass


def _goal_target(m: Masker) -> str:
    t = _TARGET.get()
    if not t:
        return ""
    return t if t in _SAFE_KEYS or _REF.match(t) else m.text(t)


def _browser_step_denied(action: dict[str, Any], observation: dict[str, Any] | None) -> bool:
    """A browser step on a deny-listed page, or one that opens a deny-listed address, is dropped whole. A page whose
    address was never seen (no observation yet) is dropped too: the deny list cannot vouch for it."""
    obs = observation if observation is not None else _state["obs"].get("browser") or {}
    if obs.get("denied"):
        return True
    if action.get("type") == "open_url":
        return denylist.denied(str(action.get("host") or ""))
    return not obs.get("app")


def write_step(source: str, action: dict[str, Any], result: dict[str, Any], observation: dict[str, Any] | None = None,
               origin: str = "real") -> None:
    """Append one step. ``action`` and ``result`` must already be free of raw text; ``observation`` is masked."""
    if not enabled():
        return
    try:
        with _LOCK:
            if source == "browser" and _browser_step_denied(action, observation):
                return
            m = masker()
            _state["step"] += 1
            obs = observation if observation is not None else _state["obs"].get(source) or {}
            line = {"v": SCHEMA_VERSION, "origin": origin, "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "src": source,
                    "task": _state["task"], "step": _state["step"], "goal": m.text(_GOAL.get()) if _GOAL.get() else "", "target": _goal_target(m),
                    "app": obs.get("app", action.get("app", "")), "tag": obs.get("tag", "other"),
                    "obs": obs, "action": action, "result": result}
            text = json.dumps(line, ensure_ascii=False, separators=(",", ":")) + "\n"
            path = trace_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            _rotate(path)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(text)
    except Exception:  # noqa: BLE001 - collecting must never break a driver call
        pass


def _action_from_args(kind: str, args: dict[str, Any]) -> dict[str, Any]:
    m = masker()
    a: dict[str, Any] = {"type": kind}
    if kind == "click":
        a["target"] = m.text(args.get("target") or args.get("text"))
    elif kind == "wait_for":
        a["target"] = m.text(args.get("text"))
    elif kind in ("type_text", "type"):
        a["text_len"] = len(str(args.get("text") or ""))
        a["submit"] = bool(args.get("submit"))
        a["clear"] = bool(args.get("clear"))
        if args.get("into"):
            a["target"] = m.text(args.get("into"))
    elif kind == "tap_xy":
        a["xy"] = [args.get("x"), args.get("y")]
    elif kind == "key":
        a["key"] = str(args.get("key") or "")[:12]
    elif kind == "open_app":
        a["app"] = str(args.get("package") or "")[:80]
    elif kind == "open_url":
        a["host"] = _host(str(args.get("url") or ""))
        if args.get("app"):
            a["app"] = str(args.get("app"))[:80]
    elif kind == "search":
        a["query_len"] = len(str(args.get("query") or ""))
    if kind in ("tap", "swipe", "type") and args.get("element_id") is not None:
        a["ref"] = f"n{args.get('element_id')}"
    if kind in ("scroll", "swipe"):
        a["dir"] = str(args.get("direction") or "down")[:5]
    return a


def _result_from_text(text: str, elapsed_ms: float, raised: bool) -> dict[str, Any]:
    head = str(text or "").lstrip()[:40].upper()
    if raised:
        kind, ok = "error", False
    elif head.startswith("DONE"):
        kind, ok = "done", True
    elif head.startswith("VERIFIED"):
        kind, ok = "verified", True
    elif head.startswith("NOT VERIFIED"):
        kind, ok = "not_verified", False
    elif head.startswith("DRAFTED"):
        kind, ok = "drafted", True
    elif head.startswith("STOPPED"):
        kind, ok = "stopped", False
    elif head.startswith(("REFUSED", "DENIED")):
        kind, ok = "refused", False
    else:
        kind, ok = "other", not head.startswith(("ERROR", "FAILED", "INVALID", "NOT "))
    return {"ok": ok, "kind": kind, "ms": round(elapsed_ms)}


def traced(name: str, handler: Callable[[dict[str, Any]], str]) -> Callable[[dict[str, Any]], str]:
    """Wrap a phone tool handler: screen and snapshot reads update the last observation, acts write one step."""
    kind = PHONE_ACTIONS.get(name)

    def run(arguments: dict[str, Any]) -> str:
        started = time.perf_counter()
        text, raised = "", True
        try:
            text = handler(arguments)
            raised = False
            return text
        finally:
            if kind:
                write_step("phone", _action_from_args(kind, arguments or {}),
                           _result_from_text(text, (time.perf_counter() - started) * 1000.0, raised))

    run.__name__ = getattr(handler, "__name__", name)
    return run


_BAD_BROWSER_HEAD = ("ERROR", "REFUSED", "BROWSER", "FAILED", "CONFIRMATION REQUIRED", "NOT ", "INVALID", "TIMEOUT")


def browser_finish(text: str, raised: bool) -> None:
    """End of the browser call that followed ``browser_step``: write the step. A refused, failed or timed-out call is
    written with ok false (the dataset leaves those out), never as a success."""
    with _LOCK:
        pending = _state.pop("pending_browser", None)
    if not pending:
        return
    action, t0 = pending
    head = str(text or "").lstrip()[:40].upper()
    ok = not raised and not head.startswith(_BAD_BROWSER_HEAD)
    kind = "error" if raised else ("failed" if not ok else "done")
    write_step("browser", action, {"ok": ok, "kind": kind, "ms": round((time.perf_counter() - t0) * 1000.0)})


_REF = re.compile(r"^e\d{1,5}$")


def _target(m: Masker, raw: str) -> str:
    """An element id from the page read (e12) is a ref the model also sees: kept as is. Any other target is masked text."""
    t = str(raw or "").strip("'\" ")
    return t if _REF.match(t) else m.text(t)


def browser_step(kind: str, text: str) -> None:
    """Called from the browser agent's step log with its kind and one-line text. Targets and values are masked."""
    action_type = BROWSER_KINDS.get(kind)
    if action_type is None:
        return
    try:
        m = masker()
        t = str(text or "")
        action: dict[str, Any] = {"type": action_type}
        if kind in ("open", "show_source"):
            address = t.split(" ")[0]
            with _LOCK:  # a new page: the last observation no longer describes it, so a fresh read is needed
                _state["obs"].pop("browser", None)
                if denylist.denied(address):
                    _state["obs"]["browser"] = {"app": "", "tag": "denied", "denied": True, "elements": []}
                    return
            action["host"] = _host(address)
        elif kind == "fill":
            target, _, rest = t.partition(" <- ")
            action["target"] = _target(m, target)
            n = re.search(r"(\d+) characters", rest)
            action["text_len"] = int(n.group(1)) if n else 0
        elif kind == "fill_form":
            n = re.match(r"\s*(\d+)", t)
            action["fields"] = int(n.group(1)) if n else 0
        elif kind == "press":
            key = t.strip()
            action["key"] = key if key in _SAFE_KEYS else "other"  # a key name is not private; typed text never comes through here
        else:
            action["target"] = _target(m, t.split(" <- ")[0])
        with _LOCK:  # written by browser_finish when the call ends, with its real outcome
            _state["pending_browser"] = (action, time.perf_counter())
    except Exception:  # noqa: BLE001
        pass
