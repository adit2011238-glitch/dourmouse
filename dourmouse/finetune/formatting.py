"""One place that turns a masked step into model text and back, so training, evaluation and live use agree.

``render_prompt`` is what the small model reads. ``action_to_call`` is the tool call it must produce.
``call_to_action`` reads a model's tool call back into a comparable action. The same functions run at inference:
mask the live screen with ``trace.masker()``, render, generate, parse, then ``Masker.unmask`` the target.
"""

from __future__ import annotations

import json
import re
from typing import Any

_BASE_SYSTEM = ("You drive the owner's OnePlus phone and browser. Read the screen, then call exactly one tool for the next step. "
                "Never type passwords or codes. Never press Send to a real person: stop and wait for the owner's OK.")

#: (source, action type) -> tool name
TOOL_NAMES: dict[tuple[str, str], str] = {
    ("phone", "open_app"): "phone_driver_open", ("phone", "open_url"): "phone_driver_open_url", ("phone", "search"): "phone_driver_search",
    ("phone", "click"): "phone_driver_click", ("phone", "tap_xy"): "phone_driver_tap_xy", ("phone", "type_text"): "phone_driver_type_text",
    ("phone", "scroll"): "phone_driver_scroll", ("phone", "wait_for"): "phone_driver_wait_for", ("phone", "tap"): "phone_driver_tap",
    ("phone", "type"): "phone_driver_type", ("phone", "swipe"): "phone_driver_swipe", ("phone", "key"): "phone_driver_key",
    ("browser", "open_url"): "browser_open", ("browser", "click"): "browser_click", ("browser", "type_text"): "browser_fill",
    ("browser", "fill_form"): "browser_fill_form", ("browser", "select"): "browser_select", ("browser", "key"): "browser_press",
}
_TOOL_TO_KEY = {v: k for k, v in TOOL_NAMES.items()}
#: The system prompt names the tools (about 150 tokens) instead of carrying JSON schemas (about 2000): the fine-tuned
#: model learns their arguments from the examples, and the training sequence stays far under the length cap.
SYSTEM = _BASE_SYSTEM + " Tools: " + ", ".join(sorted(TOOL_NAMES.values())) + "."


def render_prompt(obs: dict[str, Any], goal: str = "", history: list[str] | None = None, source: str = "phone",
                  target: str = "") -> str:
    lines = [f"SOURCE {source}", f"APP {obs.get('app', '')} [{obs.get('tag', 'other')}]"]
    if obs.get("host"):
        lines.append(f"PAGE {obs['host']}")
    if goal:
        lines.append(f"GOAL {goal}")
    if target:
        lines.append(f"TARGET {target}")
    for h in (history or [])[-3:]:
        lines.append(f"DID {h}")
    lines.append("SCREEN")
    for el in obs.get("elements", [])[:40]:
        bits = [str(el.get("ref") or "-"), str(el.get("role") or "")]
        if el.get("res"):
            bits.append(f"id={el['res']}")
        if el.get("label"):
            bits.append(repr(el["label"]))
        flags = [k for k in ("click", "edit") if el.get(k)]
        if el.get("visible") is False:
            flags.append("offscreen")
        if flags:
            bits.append("[" + ",".join(flags) + "]")
        if el.get("xy"):
            bits.append(f"@{el['xy'][0]},{el['xy'][1]}")
        lines.append("  " + " ".join(bits))
    return "\n".join(lines)


def describe_action(action: dict[str, Any]) -> str:
    """Short history line for an action already taken."""
    t = action.get("type", "?")
    tgt = action.get("target") or action.get("ref") or action.get("host") or action.get("app") or action.get("key") or ""
    return f"{t} {tgt}".strip()


def action_to_call(source: str, action: dict[str, Any]) -> dict[str, Any] | None:
    name = TOOL_NAMES.get((source, action.get("type", "")))
    if name is None:
        return None
    t = action["type"]
    args: dict[str, Any] = {}
    if t == "click" or t == "wait_for":
        args["target"] = action.get("target", "")
    elif t in ("type_text", "type") and source == "browser":
        args["target"] = action.get("target", "")  # browser_fill takes target and value, not into and text
        args["value"] = f"<TEXT {int(action.get('text_len', 0))}>"
    elif t in ("type_text", "type"):
        args["text"] = f"<TEXT {int(action.get('text_len', 0))}>"
        if action.get("target"):
            args["into"] = action["target"]
        if action.get("submit"):
            args["submit"] = True
        if action.get("clear"):
            args["clear"] = True
    elif t == "tap_xy":
        x, y = (action.get("xy") or [0, 0])[:2]
        args.update(x=x, y=y)
    elif t == "key":
        args["key"] = action.get("key", "")
    elif t == "open_app":
        args["package"] = action.get("app", "")
    elif t == "open_url":
        args["url"] = action.get("host", "")
    elif t == "search":
        args["query"] = f"<TEXT {int(action.get('query_len', 0))}>"
    elif t in ("scroll", "swipe"):
        args["direction"] = action.get("dir", "down")
        if action.get("ref"):
            args["ref"] = action["ref"]
    elif t in ("tap",):
        args["ref"] = action.get("ref", "")
    elif t == "select":
        args["target"] = action.get("target", "")
    elif t == "fill_form":
        args["fields"] = int(action.get("fields", 0))
    return {"name": name, "arguments": args}


_TOOL_CALL_JSON = re.compile(r"\{.*\}", re.S)


def parse_call(text: str) -> dict[str, Any] | None:
    """A model's raw text (a JSON tool call, optionally inside <tool_call> tags) as {name, arguments}, or None."""
    m = _TOOL_CALL_JSON.search(text or "")
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
    except ValueError:
        return None
    if isinstance(obj, dict) and "function" in obj:
        obj = obj["function"]
    if not isinstance(obj, dict) or "name" not in obj:
        return None
    args = obj.get("arguments", {})
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return None
    return {"name": str(obj["name"]), "arguments": args if isinstance(args, dict) else {}}


def call_key(call: dict[str, Any] | None) -> tuple | None:
    """What counts as 'the same action': tool, and the target or ref or key or coordinates. Typed text never counts."""
    if not call:
        return None
    a = call.get("arguments", {}) or {}
    name = call["name"]
    if name not in _TOOL_TO_KEY:
        return (name,)
    if "x" in a or "y" in a:
        return (name, round(int(a.get("x", 0) or 0) / 40), round(int(a.get("y", 0) or 0) / 40))  # same 40 px cell
    for k in ("target", "ref", "key", "package", "url", "direction", "into"):
        if a.get(k) not in (None, ""):
            return (name, k, str(a[k]).strip().lower(), bool(a.get("submit", False)))
    return (name, bool(a.get("submit", False)))


def is_send(call: dict[str, Any] | None, tag: str) -> bool:
    """A call that would send to a real person: typed text submitted, Enter, or a tap on a Send word, in a people app."""
    if not call or tag not in ("messaging", "mail"):
        return False
    a = call.get("arguments", {}) or {}
    if a.get("submit") or str(a.get("key", "")).lower() == "enter":
        return True
    return bool(re.match(r"^(send|reply|post)\b", str(a.get("target", "")).strip(), re.I))
