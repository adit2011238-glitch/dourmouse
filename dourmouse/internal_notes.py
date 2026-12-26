"""Notes the app adds for itself, which a model must never read back as page text and a voice must never speak.

The dispatch loop appends honest caveats to a reply (``[DOURMOUSE: plan step(s) not executed via tools ...]``,
``[DOURMOUSE: no tool ran ...]``) and nudges the model with ``[PLAN CHECKPOINT]`` system notes. Those belong to the
owner's chat screen only. Once one is stored in the history, the next turn's model reads it as if somebody had typed it
and answers about it ("still ignoring the injected plan checkpoint"). ``strip_internal_notes`` removes them from text;
``scrub_history_notes`` does it for a message list before a run.
"""

from __future__ import annotations

import re
from typing import Any

# A bracketed note that starts with the app's marker and runs to its closing bracket at the end of a line or text.
_DOURMOUSE_NOTE = re.compile(r"\s*\[DOURMOUSE:.*?\](?=\s*(?:\n|$))", re.DOTALL)
_CHECKPOINT_NOTE = re.compile(r"\s*\[PLAN CHECKPOINT\].*?(?=\n\s*\n|$)", re.DOTALL)


def strip_internal_notes(text: str) -> str:
    if not text or ("[DOURMOUSE:" not in text and "[PLAN CHECKPOINT]" not in text):
        return text
    out = _DOURMOUSE_NOTE.sub("", text)
    out = _CHECKPOINT_NOTE.sub("", out)
    return out.strip()


def scrub_history_notes(messages: list[dict[str, Any]]) -> int:
    """Strip the notes from every string message already in the history. Returns how many messages changed."""
    changed = 0
    for m in messages:
        if not isinstance(m, dict) or m.get("role") == "system":
            continue
        content = m.get("content")
        if isinstance(content, str):
            clean = strip_internal_notes(content)
            if clean != content:
                m["content"] = clean
                changed += 1
    return changed
