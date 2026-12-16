"""What was said from a paired iPhone, kept on the Mac so the laptop app can show the same conversation.

One file in the workspace, keyed by the paired device id: the words the person typed, the answer, and the
approvals asked and answered, each with a time. Never a pairing token, a Face ID unlock or a passkey. Bounded:
the newest ``MAX_ENTRIES`` per phone, each text cut at ``MAX_TEXT`` characters.
"""

from __future__ import annotations

import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any

MAX_ENTRIES = 300
MAX_TEXT = 8000
MAX_DEVICES = 20
TAB_PREFIX = "iphone-"

_lock = threading.Lock()
_HINT = re.compile(r"^\(Use the (Mac|OnePlus) for this\.\)\s*", re.IGNORECASE)


def device_of_tab(tab_id: str) -> str:
    """The paired device id behind a chat tab named ``iphone-<id>``, else ''."""
    tab = (tab_id or "").strip()
    return tab[len(TAB_PREFIX):] if tab.startswith(TAB_PREFIX) and len(tab) > len(TAB_PREFIX) else ""


def split_hint(prompt: str) -> tuple[str, str]:
    """(text without the "(Use the Mac for this.)" prefix, 'Mac' | 'OnePlus' | 'Both')."""
    match = _HINT.match(prompt or "")
    if not match:
        return (prompt or "").strip(), "Both"
    return prompt[match.end():].strip(), match.group(1).capitalize() if match.group(1).lower() == "mac" else "OnePlus"


def _path() -> Path:
    from dourmouse.config import workspace_dir

    return Path(workspace_dir()) / "phone_chat.json"


def _load() -> dict[str, list[dict[str, Any]]]:
    from dourmouse.state_file import load_json_or_aside

    value, _note = load_json_or_aside(_path(), dict)
    return value if isinstance(value, dict) else {}


def _save(data: dict[str, list[dict[str, Any]]]) -> None:
    import json

    from dourmouse.state_file import atomic_write_text

    atomic_write_text(_path(), json.dumps(data), mode=0o600)


def _next_rev(rows: list[dict[str, Any]]) -> int:
    """Every add and every update gets a higher number, so a phone asking "since N" also hears about a reply
    that grew after it last looked."""
    return max((int(r.get("rev", 0)) for r in rows), default=0) + 1


def _clip(text: Any) -> str:
    text = str(text or "")
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "…"


def add(device_id: str, role: str, text: str, *, via: str = "iPhone", target: str = "", **extra: Any) -> str:
    """Append one entry and return its id. role: me | ai | approval | answer."""
    if not device_id:
        return ""
    entry = {"id": uuid.uuid4().hex[:12], "at": time.time(), "role": role, "text": _clip(text), "via": via}
    if target:
        entry["target"] = target
    for key, value in extra.items():
        if value not in (None, ""):
            entry[key] = _clip(value) if isinstance(value, str) else value
    with _lock:
        data = _load()
        rows = data.setdefault(device_id, [])
        entry["rev"] = _next_rev(rows)
        rows.append(entry)
        del rows[:-MAX_ENTRIES]
        while len(data) > MAX_DEVICES:
            data.pop(next(iter(data)))
        _save(data)
    return str(entry["id"])


def update(device_id: str, entry_id: str, text: str, **extra: Any) -> None:
    """Replace the text of an entry (a reply that is still streaming)."""
    if not (device_id and entry_id):
        return
    with _lock:
        data = _load()
        for row in reversed(data.get(device_id, [])):
            if row.get("id") == entry_id:
                row["text"] = _clip(text)
                row["rev"] = _next_rev(data[device_id])
                row.update({k: v for k, v in extra.items() if v is not None})
                _save(data)
                return


def read(device_id: str = "") -> dict[str, Any]:
    """Entries per phone, plus each phone's name from the pairing list."""
    from dourmouse.phone import pairing

    names = {d["id"]: d.get("name", "iPhone") for d in pairing.list_devices()}
    with _lock:
        data = _load()
    phones = []
    for dev, rows in data.items():
        if device_id and dev != device_id:
            continue
        if dev not in names and not rows:
            continue
        phones.append({
            "device": dev, "name": names.get(dev, "iPhone (unpaired)"), "paired": dev in names,
            "entries": rows,
        })
    phones.sort(key=lambda p: (p["entries"][-1]["at"] if p["entries"] else 0), reverse=True)
    return {"ok": True, "phones": phones, "now": time.time()}


def read_own(device_id: str, since: int = 0) -> dict[str, Any]:
    """One phone's own entries newer than ``since`` (a rev), for that phone's page. The id comes from the caller's
    device token, never from a request field."""
    with _lock:
        rows = [dict(r, rev=int(r.get("rev") or n)) for n, r in enumerate(_load().get(device_id, []), 1)]
    return {"ok": True, "entries": [r for r in rows if r["rev"] > since], "rev": max((r["rev"] for r in rows), default=0)}
