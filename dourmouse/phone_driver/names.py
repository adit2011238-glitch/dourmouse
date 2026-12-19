"""Turn an app name (or a wrong guess at a package) into the package that is installed on the phone.

The model says "camera" or com.android.camera; this OnePlus has com.oneplus.camera. The choice is made from the
phone's own installed package list, so a guess that is not installed can never be launched by accident.
"""

from __future__ import annotations

import re
import subprocess
from typing import Any, Callable

from dourmouse.app_driver.errors import AppDriverError

Runner = Callable[..., Any]

#: App families, best first. The OnePlus package leads: this phone is a OnePlus 6T.
FAMILIES: dict[str, tuple[str, ...]] = {
    "camera": ("com.oneplus.camera", "com.android.camera2", "com.android.camera", "com.google.android.GoogleCamera"),
    "gallery": ("com.oneplus.gallery", "com.google.android.apps.photos", "com.android.gallery3d"),
    "clock": ("com.oneplus.deskclock", "com.google.android.deskclock", "com.android.deskclock"),
    "calculator": ("com.oneplus.calculator", "com.google.android.calculator", "com.android.calculator2"),
    "notes": ("com.oneplus.note", "com.google.android.keep", "com.samsung.android.app.notes"),
    "chrome": ("com.android.chrome", "com.chrome.beta", "org.mozilla.firefox"),
    "youtube": ("com.google.android.youtube",),
    "maps": ("com.google.android.apps.maps",),
    "gmail": ("com.google.android.gm",),
    "messages": ("com.google.android.apps.messaging", "com.oneplus.mms", "com.android.mms"),
    "phone": ("com.google.android.dialer", "com.android.dialer", "com.oneplus.dialer"),
    "contacts": ("com.google.android.contacts", "com.android.contacts", "com.oneplus.contacts"),
    "files": ("com.oneplus.filemanager", "com.google.android.apps.nbu.files", "com.android.documentsui"),
    "whatsapp": ("com.whatsapp",),
    "calendar": ("com.google.android.calendar", "com.oneplus.calendar", "com.android.calendar"),
}
#: Other words people use for the same app.
ALIASES = {"note": "notes", "notepad": "notes", "keep": "notes", "browser": "chrome", "web": "chrome", "googlechrome": "chrome",
           "yt": "youtube", "map": "maps", "googlemaps": "maps", "mail": "gmail", "email": "gmail", "sms": "messages",
           "messaging": "messages", "text": "messages", "dialer": "phone", "photos": "gallery", "photo": "gallery",
           "filemanager": "files", "filesapp": "files", "alarm": "clock", "calc": "calculator"}

_WORD = re.compile(r"[^a-z0-9]+")


def _family_of(raw: str) -> str | None:
    key = _WORD.sub("", raw.lower())
    key = ALIASES.get(key, key)
    if key in FAMILIES:
        return key
    for name, members in FAMILIES.items():
        if raw in members:
            return name
    return None


def needs_resolving(raw: str) -> bool:
    """True for an app name ("camera") or a package that belongs to a known family (com.android.camera)."""
    raw = (raw or "").strip()
    return bool(raw) and ("." not in raw or _family_of(raw) is not None)


def installed_packages(serial: str, runner: Runner = subprocess.run) -> list[str]:
    from dourmouse.phone_driver import adb

    out = adb.run(["shell", "pm", "list", "packages"], serial=serial, runner=runner)
    return sorted(line.split(":", 1)[1].strip() for line in out.splitlines() if line.startswith("package:"))


def resolve(raw: str, installed: list[str]) -> str:
    """The installed package for ``raw``; an AppDriverError that names what is installed when there is none."""
    raw = (raw or "").strip()
    have = set(installed)
    family = _family_of(raw)
    if family is not None:
        for pkg in FAMILIES[family]:
            if pkg in have:
                return pkg
    if "." in raw:
        return raw  # not a known family, or none installed: the caller's own checks and the launch say what is wrong
    if "." not in raw and raw:
        key = _WORD.sub("", raw.lower())
        hits = [p for p in installed if key and key in _WORD.sub("", p.lower())]
        hits.sort(key=lambda p: (0 if "oneplus" in p else 1, len(p)))
        if len(hits) == 1 or (hits and "oneplus" in hits[0]):
            return hits[0]
        if hits:
            raise AppDriverError("invalid", f"{raw!r} matches several apps on the phone: {', '.join(hits[:6])}. Use one package name.")
    raise AppDriverError("invalid", f"no installed app on the phone matches {raw!r}")
