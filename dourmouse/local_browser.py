"""The experimental local browser model: the small model picks each step in the open tab; the owner's usual model
takes over when it should.

Off unless the owner turns it on in Settings. The model has not passed the promotion gate, so it is allowed less than
the usual model: it opens public https pages, follows links and types into search boxes. Anything else (a button, a
form, a sensitive site, a password page) is handed over, where the normal approvals apply. Its prompts stay on this Mac.
"""
from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

BASE_MODEL = "mlx-community/Qwen3-4B-4bit"
MAX_STEPS = 12
MAX_SITES = 2
_RISKY = re.compile(r"(?i)\b(delete|remove|log ?out|sign ?(in|out|up)|log ?in|buy|pay|purchase|order|checkout|cart|send|post|"
                    r"publish|submit|confirm|accept|agree|subscribe|unsubscribe|follow|like|vote|report|block|cancel|"
                    r"download|install|upload|share|donate|book|reserve)\b")
_FAILED = ("FAILED", "REFUSED", "ERROR", "CONFIRMATION", "BROWSER")

_lock = threading.Lock()
_stop = threading.Event()
_worker: Any = None
_state: dict[str, Any] = {"running": False, "goal": "", "steps": [], "outcome": "", "reason": "", "url": ""}


def adapter_dir() -> Path:
    raw = os.environ.get("DOURMOUSE_LOCAL_BROWSER_ADAPTER", "").strip()
    return Path(raw).expanduser() if raw else Path.home() / "Documents/DOURMOUSE/models/browser-r5-4b/adapter"


def _python() -> Path:
    return Path(os.environ.get("DOURMOUSE_TRAIN_PYTHON") or Path.home() / ".dourmouse-train/bin/python")


def unavailable() -> str:
    """Why the local model cannot run here, or "" when it can."""
    if not (adapter_dir() / "adapters.safetensors").exists():
        return f"no saved model at {adapter_dir()}"
    if not _python().exists():
        return f"the MLX Python is missing ({_python()})"
    return ""


def status() -> dict[str, Any]:
    from dourmouse.config import local_browser_model_enabled

    with _lock:
        state = {**_state, "steps": list(_state["steps"])}
    return {"enabled": local_browser_model_enabled(), "unavailable": unavailable(), **state}


def _ask(prompt: str) -> str:
    global _worker
    from dourmouse.finetune import collect_v2, realtask_common

    if _worker is None or _worker.proc.poll() is not None:
        os.environ.setdefault("HF_HUB_OFFLINE", "1")  # the base model is already on disk
        _worker = realtask_common.Local(adapter_dir(), collect_v2.SYSTEM, BASE_MODEL, str(_python()))
    return _worker.ask(prompt)[0]


class _Page:
    """The browser tools, with the page read the way the model was trained to read it."""

    def url(self) -> str:
        from dourmouse import browser_agent

        async def _url() -> str:
            return str((await browser_agent._ensure_browser()).url or "")

        return browser_agent._call(_url)

    def summary(self) -> str:
        from dourmouse import browser_agent

        return browser_agent.browser_snapshot({"max_elements": 1500, "links": True})

    def act(self, name: str, args: dict[str, Any]) -> str:
        from dourmouse import browser_agent

        if name == "browser_open":
            args = {**args, "signed_in": False}  # the small model never drives the owner's signed-in Chrome
        return getattr(browser_agent, name)(args)


def _elements(summary: str) -> dict[str, tuple[str, str]]:
    from dourmouse.finetune import trace

    out = {}
    for line in summary.splitlines():
        hit = trace._ELEMENT_LINE.match(line.strip())
        if hit and hit.group(1):
            out[hit.group(1)] = (hit.group(2), hit.group(4))
    return out


def not_allowed(name: str, args: dict[str, Any], elements: dict[str, tuple[str, str]], last: str) -> str:
    """Why the small model may not take this step itself, or "" when it may."""
    from dourmouse.finetune import denylist
    from dourmouse.finetune.realtask import allowed_url

    if name == "browser_open":
        url = str(args.get("url") or "")
        if not allowed_url(url) or denylist.denied(url):
            return "that address is private or sensitive"
        return ""
    if name == "browser_press":
        return "" if last == "browser_fill" and str(args.get("key")) == "Enter" else "it wanted to press a key"
    if name not in ("browser_click", "browser_fill"):
        return "it chose a step it may not take"
    hit = elements.get(str(args.get("target") or ""))
    if hit is None:
        return "it was not sure which element to use"
    kind, label = hit
    if _RISKY.search(label):
        return "that control may change something"
    if name == "browser_click":
        return "" if kind == "a" or kind == "link" else "that needs a button, not a link"
    return "" if "search" in kind.lower() or "search" in label.lower() else "that box is not a search box"


def drive(goal: str, page: Any = None, ask: Any = None) -> None:
    """Work on the open tab until done or until something calls for the usual model. Updates ``status()``."""
    from dourmouse.finetune import collect_v2, denylist
    from dourmouse.finetune import formatting as fmt

    page, ask = page or _Page(), ask or _ask
    history: list[str] = []
    tried: set[str] = set()
    sites: set[str] = set()
    failures, last = 0, ""

    def end(outcome: str, reason: str = "") -> None:
        with _lock:
            _state.update(running=False, outcome=outcome, reason=reason)

    try:
        for step in range(MAX_STEPS):
            if _stop.is_set():
                return end("stopped")
            url = page.url()
            summary = ""
            # A private page left open before the task (the owner's own server, mail) is never read; the model starts
            # as if nothing were open. Arriving on one during the task still hands over.
            if url.startswith(("http://", "https://")) and not (step == 0 and denylist.denied(url)):
                if denylist.denied(url):
                    return end("handover", "this site is sensitive")
                sites.add((urlsplit(url).hostname or "").removeprefix("www."))
                if len(sites) > MAX_SITES:
                    return end("handover", "the task spans three or more sites")
                summary = page.summary()
                if "[input:password]" in summary:
                    return end("handover", "this page asks for a password")
                with _lock:
                    _state["url"] = url
            prompt, idmap = collect_v2.view(goal, summary, history)
            call = fmt.parse_call(ask(prompt))
            if _stop.is_set():
                return end("stopped")
            if call is None:
                return end("handover", "it gave no usable step")
            if call["name"] == "done":
                return end("done")
            real = collect_v2.real_call(call, idmap)
            key = json.dumps(real, sort_keys=True)
            if key in tried:
                return end("handover", "it started repeating itself")
            tried.add(key)
            why = not_allowed(real["name"], real["arguments"], _elements(summary), last)
            if why:
                return end("handover", why)
            try:
                out = page.act(real["name"], real["arguments"])
            except Exception as exc:  # noqa: BLE001 - counted as a failed step
                out = f"FAILED: {type(exc).__name__}"
            line = collect_v2.history_line(call, out)
            history.append(line)
            last = real["name"]
            with _lock:
                _state["steps"].append(line)
            failures = failures + 1 if out.startswith(_FAILED) else 0
            if failures >= 2:
                return end("handover", "two steps in a row failed")
        end("handover", f"not finished after {MAX_STEPS} steps")
    except Exception as exc:  # noqa: BLE001 - shown to the owner, and the usual model takes over
        end("handover", f"the local model failed ({type(exc).__name__}: {str(exc)[:120]})")


def start(goal: str, *, page: Any = None, ask: Any = None, wait: bool = False) -> str:
    """Begin a run. Returns "" or why it was not started."""
    from dourmouse.config import local_browser_model_enabled

    if not local_browser_model_enabled():
        return "the local browser model is off"
    if ask is None and unavailable():
        return unavailable()
    with _lock:
        if _state["running"]:
            return "it is already working on something"
        _state.update(running=True, goal=goal, steps=[], outcome="", reason="", url="")
    _stop.clear()
    thread = threading.Thread(target=drive, args=(goal, page, ask), daemon=True)
    thread.start()
    if wait:
        thread.join()
    return ""


def stop() -> None:
    _stop.set()
