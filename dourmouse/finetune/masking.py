"""Mask private text at write time. Keep what a driving model needs: action type, element roles, app id,
coordinates, outcome. Replace what identifies a person or carries message content.

Rule: a label is kept only when it is UI vocabulary (Send, Search, Back, ...) or a resource id. Anything else
(names, message bodies, numbers, emails, addresses, page text) becomes a placeholder like ``<name:3f9a>`` or
``<text:42c:81bd>``. The hash is salted per install and cut to 4 hex characters, so the same string gets the
same placeholder inside one step (the model can learn "tap the element whose label matches the one I just
read") but it cannot be reversed, and short hashes collide on purpose across the whole history.

At inference the SAME masker is applied to what the model reads, and ``Masker.unmask`` turns a placeholder
the model names back into the real label, from an in-memory map that is never written to disk.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
from pathlib import Path

#: Words that are app chrome, not private content. Lower case. A label is vocabulary when every word is here.
UI_VOCAB = frozenset("""
a about accept add all allow alarm and app apps archive attach attachment audio back backup battery block bookmark
browse call calls camera cancel capture cart chat chats check clear close compose confirm contact contacts continue
copy create dark data decline delete details dial discard dismiss do done download downloads draft drafts edit
email enter file files filter find folder forward from gallery go google group groups help history home image
images inbox info install join keep keyboard later learn less link list load location mail maps mark media menu
message messages more mute my navigate new next no not note notes notification notifications now off ok on open
options page paste pause pay photo photos pin play please post preview previous print profile read recent
recents record refresh reload remind remove rename reply report reset restore retry save scan search see select
send sent settings share show sign skip snooze sort spam star start status stop submit subject suggestions
swipe switch tab tabs take tap text the this time to today trash try turn type undo unmute unread up update upload
use video view voice wifi with yes you your classroom assignment assignments class classes stream people todo
turned in assigned missing submit unsubmit mark done attach add create work grade grades comment comments
fill form site sites compare article link links result results
""".split())

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_URL = re.compile(r"(?i)\b(?:https?://|www\.)\S+")
_PHONE = re.compile(r"(?<!\w)\+?\d[\d\s().-]{6,}\d")
_NUM = re.compile(r"\d")
_WORD = re.compile(r"[A-Za-z']+")
_RESOURCE_ID = re.compile(r"^[a-z][\w.]*(?::id/)?[\w./]*$")


def _salt() -> bytes:
    env = os.environ.get("DOURMOUSE_TRACE_SALT")
    if env:
        return env.encode()
    try:
        from dourmouse.config import user_config_dir

        path: Path = user_config_dir() / "finetune" / "salt"
        if path.exists():
            return path.read_bytes()
        path.parent.mkdir(parents=True, exist_ok=True)
        data = secrets.token_hex(16).encode()
        path.write_bytes(data)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return data
    except OSError:
        return b"dourmouse-fallback-salt"


def _h(text: str, salt: bytes) -> str:
    return hashlib.sha256(salt + text.strip().lower().encode("utf-8", "ignore")).hexdigest()[:4]


def is_vocab(text: str) -> bool:
    words = [w.lower() for w in _WORD.findall(text)]
    if not words or len(words) > 4 or _NUM.search(text):
        return False
    return all(w in UI_VOCAB for w in words)


class Masker:
    """Stateful per session: remembers placeholder -> real text so the model's answer can be unmasked."""

    def __init__(self, salt: bytes | None = None) -> None:
        self.salt = salt if salt is not None else _salt()
        self._reverse: dict[str, str] = {}

    def text(self, value: str | None) -> str:
        s = " ".join(str(value or "").split())
        if not s:
            return ""
        if is_vocab(s):
            return s
        if _EMAIL.fullmatch(s) or _EMAIL.search(s):
            kind = "email"
        elif _URL.search(s):
            kind = "url"
        elif _PHONE.fullmatch(s):
            kind = "phone"
        elif _NUM.search(s) and not _WORD.search(s):
            kind = "num"
        elif len(s.split()) <= 2 and all(w.isalpha() for w in s.split()):
            kind = "name"
        else:
            kind = "text"
        digest = _h(s, self.salt)
        tag = f"<{kind}:{digest}>" if kind in ("email", "phone", "name", "num") else f"<{kind}:{min(len(s), 999)}c:{digest}>"
        if kind == "url":
            host = re.sub(r"(?i)^(?:https?://)?(?:www\.)?", "", _URL.search(s).group(0)).split("/")[0].split("?")[0]  # type: ignore[union-attr]
            tag = f"<url:{host[:40]}:{digest}>" if re.fullmatch(r"[\w.-]+", host) else tag
        self._reverse.setdefault(tag, s)
        return tag

    def resource(self, rid: str | None) -> str:
        """Resource ids are developer names (``send``, ``url_bar``); kept when they look like one."""
        r = (rid or "").strip()
        r = r.rsplit("/", 1)[-1]
        return r if r and len(r) <= 60 and _RESOURCE_ID.match(r) else ""

    def unmask(self, value: str) -> str:
        out = value
        for tag, real in self._reverse.items():
            out = out.replace(tag, real)
        return out


def assert_no_raw(line: str, forbidden: list[str]) -> bool:
    """Test helper and last-line check: True when none of ``forbidden`` appears in the written line."""
    low = line.lower()
    return not any(f and f.lower() in low for f in forbidden)
