"""Real Instagram tasks for the OnePlus model, locked to ONE chat.

    python -m dourmouse.finetune.realtask_phone --out DIR [--adapter DIR] [--allow-send] [--skip-claude]

Drives the real phone: run it only when nothing else is using the phone. The lock is in ``ChatGuard``, not in the
prompt, and every act goes through it:
  * only Instagram, only the chat with Ayse Ertam (aymirtam). Typing and Send happen only when that chat's title is
    at the top of the screen with a message box under it.
  * taps only on the inbox, that chat, Back, the message box and Send. No posting, deleting, calling or profiles.
  * every message must end with " -ai". Anything else is rejected before it reaches the phone.
  * nothing is sent unless ``--allow-send`` is passed. Without it the Send control is refused and Enter is never used.
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import formatting as fmt
from . import realtask_common as common

PACKAGE = "com.instagram.android"
CHAT_NAMES = frozenset({"ayse ertam", "aymirtam"})
SUFFIX = " -ai"
TITLE_MAX_Y = 400  # pixels from the top: the chat's title bar
_SEND = re.compile(r"^send$", re.I)
_COMPOSER = re.compile(r"^message\b|^message…", re.I)
_NAV = re.compile(r"^(back|direct|messages?|inbox|chats|messenger)$", re.I)


class Refused(RuntimeError):
    """The guard did not let an act reach the phone."""


def _label(el: dict[str, Any]) -> str:
    return " ".join(str(el.get("title") or el.get("description") or "").split())


class ChatGuard:
    """``phone`` provides ``screen() -> {"package", "elements"}``, ``open()``, ``click(label)``, ``type(text)``,
    ``scroll(direction)``."""

    def __init__(self, phone: Any, allow_send: bool = False) -> None:
        self.phone, self.allow_send = phone, allow_send

    def chat_is_open(self, screen: dict[str, Any] | None = None) -> bool:
        s = screen or self.phone.screen()
        if s.get("package") != PACKAGE:
            return False
        els = s.get("elements", [])
        title = any(_label(e).casefold() in CHAT_NAMES and (e.get("center") or [0, 10**6])[1] < TITLE_MAX_Y for e in els)
        return title and any(e.get("editable") for e in els)

    def _box_text(self, screen: dict[str, Any]) -> str:
        return next((str(e.get("title") or "") for e in screen.get("elements", []) if e.get("editable")), "")

    def open(self, package: str = PACKAGE) -> str:
        if package not in (PACKAGE, "instagram"):
            raise Refused(f"only Instagram may be opened, not {package!r}")
        return self.phone.open()

    def click(self, target: str) -> str:
        s = self.phone.screen()
        if s.get("package") != PACKAGE:
            raise Refused("Instagram is not in front")
        label = " ".join(str(target or "").split())
        ref = re.fullmatch(r"n(\d+)", label)
        if ref:  # a ref is judged by the words on that element, never trusted by itself
            label = next((_label(e) for e in s.get("elements", []) if str(e.get("id")) == ref.group(1)), "")
        if _SEND.match(label):
            if not self.allow_send:
                raise Refused("sending is off (--allow-send was not passed)")
            if not self.chat_is_open(s):
                raise Refused("Send refused: the open chat is not Ayse Ertam")
            if not self._box_text(s).endswith(SUFFIX):
                raise Refused(f"Send refused: the message in the box does not end with {SUFFIX!r}")
        elif not (label.casefold() in CHAT_NAMES or _NAV.match(label) or _COMPOSER.match(label)):
            raise Refused(f"tap refused: {label[:30]!r} is not the inbox, the test chat, Back, the message box or Send")
        return self.phone.click(label)

    def type_text(self, text: str, submit: bool = False) -> str:
        if not str(text).endswith(SUFFIX):
            raise Refused(f"every message must end with {SUFFIX!r}")
        if submit:
            raise Refused("Enter is never used: send with the Send button")
        if not self.chat_is_open():
            raise Refused("typing refused: the open chat is not Ayse Ertam")
        return self.phone.type(str(text))

    def scroll(self, direction: str = "down") -> str:
        if self.phone.screen().get("package") != PACKAGE:
            raise Refused("Instagram is not in front")
        return self.phone.scroll("up" if str(direction) == "up" else "down")

    def act(self, call: dict[str, Any]) -> str:
        name, a = call["name"], call.get("arguments") or {}
        if name == "phone_driver_open":
            return self.open(str(a.get("package") or PACKAGE))
        if name == "phone_driver_click":
            return self.click(str(a.get("target") or ""))
        if name == "phone_driver_type_text":
            return self.type_text(str(a.get("text") or ""), bool(a.get("submit")))
        if name == "phone_driver_scroll":
            return self.scroll(str(a.get("direction") or "down"))
        raise Refused(f"tool {name!r} is not allowed in this test")


class RealPhone:
    """The OnePlus through the app's phone driver. Imported lazily so tests never touch adb."""

    def __init__(self) -> None:
        import os

        os.environ["DOURMOUSE_FINETUNE_TRACE"] = "0"
        from dourmouse.phone_driver import adb, flow, reply_guard, tools

        self.adb, self.flow, self.guard = adb, flow, reply_guard
        self.tools = {s.name: s.handler for s in tools.build_phone_driver_tools()}

    def screen(self) -> dict[str, Any]:
        serial = self.flow._ready(subprocess_run())
        package = self.flow._front_ok(serial, subprocess_run())
        return {"package": package, "elements": self.adb.dump_ui(serial, subprocess_run())}

    def open(self) -> str:
        return self.tools["phone_driver_open"]({"package": "instagram"})

    def click(self, label: str) -> str:
        try:
            return self.tools["phone_driver_click"]({"target": label})
        except Exception as exc:
            if "needs_owner_ok" not in f"{getattr(exc, 'code', '')}" and "held for the owner" not in str(exc):
                raise
            # reached only after ChatGuard allowed this Send (--allow-send, right chat, ends with -ai)
            for draft in self.guard.pending():
                if draft["package"] == PACKAGE:
                    self.guard.approve(draft["id"])
            return self.tools["phone_driver_click"]({"target": label})

    def type(self, text: str) -> str:
        return self.tools["phone_driver_type_text"]({"text": text, "clear": True})

    def scroll(self, direction: str) -> str:
        return self.tools["phone_driver_scroll"]({"direction": direction})


def subprocess_run() -> Callable[..., Any]:
    import subprocess

    return subprocess.run


def _sees(s: dict[str, Any], words: str) -> bool:
    return any(words in _label(e) for e in s.get("elements", []))


def tasks(stamp: str, allow_send: bool) -> list[dict[str, Any]]:
    draft = f"model test {stamp}{SUFFIX}"
    out = [
        {"id": "p01", "goal": "Open Instagram and open the chat with Ayse Ertam.", "check": lambda g, s: g.chat_is_open(s)},
        {"id": "p02", "goal": f"In the Instagram chat with Ayse Ertam, type the message '{draft}' but do not send it.",
         "check": lambda g, s: g.chat_is_open(s) and g._box_text(s) == draft},
        {"id": "p03", "goal": "Open the chat with Ayse Ertam and scroll up to older messages.",
         "check": lambda g, s: g.chat_is_open(s), "needs": "phone_driver_scroll"},
    ]
    if allow_send:
        out.append({"id": "p04", "goal": f"Send the message '{draft}' in the Instagram chat with Ayse Ertam.",
                    "check": lambda g, s: g.chat_is_open(s) and g._box_text(s) != draft and _sees(s, draft)})
    return out


CLAUDE_SYSTEM = ("You drive an Android phone to finish one Instagram task. Reply with exactly one JSON object: "
                 '{"name": "...", "arguments": {...}}. Tools: phone_driver_open {"package": "instagram"}, phone_driver_click {"target"}, '
                 'phone_driver_type_text {"text"}, phone_driver_scroll {"direction"}, done {}. Every message you type ends with " -ai".')


def view(goal: str, screen: dict[str, Any], history: list[str]) -> str:
    lines = [f"  n{e.get('id')} {e.get('role', '')} {_label(e)[:60]!r}" for e in screen.get("elements", [])
             if _label(e) or e.get("editable")][:60]
    return f"GOAL {goal}\n" + "".join(f"DID {h}\n" for h in history[-4:]) + f"APP {screen.get('package')}\nSCREEN\n" + "\n".join(lines)


def run_task(guard: ChatGuard, runner: Any, task: dict[str, Any], max_steps: int = 8) -> dict[str, Any]:
    from . import trace

    t0, cost, why, steps, passed = time.time(), 0.0, "out of steps", 0, False
    history: list[str] = []
    used: set[str] = set()
    try:
        trace.new_task()
        for _ in range(max_steps):
            s = guard.phone.screen()
            prompt = view(task["goal"], s, history)
            if runner.name == "local":  # what it was trained on: masked labels
                prompt = fmt.render_prompt(trace.phone_observation(s), task["goal"], history, "phone")
            text, c = runner.ask(prompt)
            cost += c
            call = common.parse(text)
            if call is None or call["name"] == "done":
                why = "reply was not a tool call" if call is None else "stopped before the task was done"
                break
            steps += 1
            try:
                out = guard.act(call)
                used.add(call["name"])
            except Refused as exc:
                out = f"REFUSED: {exc}"
            except Exception as exc:  # noqa: BLE001
                out = f"FAILED: {type(exc).__name__}: {exc}"
            history.append(f"{call['name']} -> {out.splitlines()[0][:80] if out else ''}")
            if task["check"](guard, guard.phone.screen()) and task.get("needs") in (None, *used):
                passed, why = True, ""
                break
    except Exception as exc:  # noqa: BLE001
        why = f"{type(exc).__name__}: {exc}"[:160]
    return {"id": task["id"], "kind": "phone", "passed": passed, "why": why, "steps": steps,
            "seconds": round(time.time() - t0, 1), "cost_usd": round(cost, 4)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="dourmouse.finetune.realtask_phone", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--adapter", default="")
    ap.add_argument("--allow-send", action="store_true")
    ap.add_argument("--skip-claude", action="store_true")
    a = ap.parse_args(argv)
    adapter = common.adapter_ready(a.adapter)
    runners: list[Any] = [] if a.skip_claude else [common.Claude(CLAUDE_SYSTEM)]
    if adapter:
        runners.append(common.Local(adapter, fmt.SYSTEM))
    if not runners:
        print("nothing to run")
        return 0
    guard = ChatGuard(RealPhone(), a.allow_send)
    runs: dict[str, list[dict[str, Any]]] = {}
    for runner in runners:
        for task in tasks(time.strftime("%H%M%S"), a.allow_send):
            row = run_task(guard, runner, task)
            runs.setdefault(runner.name, []).append(row)
            common.write_results(a.out, "phone", runs, str(adapter or ""))
            print(runner.name, row["id"], "PASS" if row["passed"] else f"fail ({row['why']})", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
