"""Synthetic masked steps for tests and for smoke-testing the pipeline offline. Flagged ``origin: synthetic`` by
default, so they only ever land in train. Tests pass ``origin="real"`` to exercise the held-out split. These are
made-up screens, not recordings, and are never to be presented as real data."""

from __future__ import annotations

import random
from typing import Any

from . import apps

_SCREENS: dict[str, tuple[str, list[tuple[str, str, str]], list[dict[str, Any]]]] = {
    # tag: (package, elements [(role, res, label)], plans [{action}] for a task in that app)
    "messaging": ("com.whatsapp", [("button", "menuitem_search", "Search"), ("edit", "entry", ""), ("button", "send", "Send"), ("list", "conversations_row", "<name:{h}>")],
                  [{"type": "click", "target": "<name:{h}>"}, {"type": "type_text", "text_len": 18, "submit": False}, {"type": "click", "target": "Send"}]),
    "chrome": ("com.android.chrome", [("edit", "url_bar", "<url:example.com:{h}>"), ("button", "tab_switcher_button", "Tabs"), ("link", "", "<text:20c:{h}>")],
               [{"type": "open_url", "host": "example.com"}, {"type": "click", "target": "<text:20c:{h}>"}, {"type": "scroll", "dir": "down"}]),
    "notes": ("com.oneplus.note", [("button", "add", "New note"), ("edit", "content", ""), ("button", "save", "Save")],
              [{"type": "click", "target": "New note"}, {"type": "type_text", "text_len": 40, "submit": False}, {"type": "click", "target": "Save"}]),
    "classroom": ("com.google.android.apps.classroom", [("tab", "tab_stream", "Stream"), ("tab", "tab_classwork", "Classwork"), ("button", "", "<text:30c:{h}>")],
                  [{"type": "click", "target": "Classwork"}, {"type": "click", "target": "<text:30c:{h}>"}]),
    "files": ("com.android.documentsui", [("button", "", "Downloads"), ("button", "", "Images"), ("list", "item", "<text:12c:{h}>")],
              [{"type": "click", "target": "Downloads"}, {"type": "click", "target": "<text:12c:{h}>"}]),
}


def make_steps(n_tasks: int, *, origin: str = "synthetic", seed: int = 1, tags: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
    rnd = random.Random(seed)
    chosen = tags or tuple(_SCREENS)
    out: list[dict[str, Any]] = []
    for i in range(n_tasks):
        tag = chosen[i % len(chosen)]
        pkg, els, plan = _SCREENS[tag]
        task = f"{origin[:1]}{seed}t{i}"
        for step, action in enumerate(plan, 1):
            h = f"{rnd.randrange(16 ** 4):04x}"
            elements = [{"ref": f"n{j}", "role": role, "res": res, "label": label.replace("{h}", h), "click": role != "edit", "edit": role == "edit"}
                        for j, (role, res, label) in enumerate(els)]
            act = {k: (v.replace("{h}", h) if isinstance(v, str) else v) for k, v in action.items()}
            out.append({"v": 1, "origin": origin, "ts": "2026-12-16T00:00:00+00:00", "src": "phone", "task": task, "step": step, "goal": "",
                        "app": pkg, "tag": apps.phone_tag(pkg), "obs": {"app": pkg, "tag": apps.phone_tag(pkg), "elements": elements},
                        "action": act, "result": {"ok": True, "kind": "done", "ms": 400}})
    return out
