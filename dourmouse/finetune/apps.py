"""Per-app tags for the dataset: which package or site is which kind of app. Used to split, balance and report."""

from __future__ import annotations

from urllib.parse import urlparse

#: tag -> package fragments. First match wins, so order matters.
PHONE_TAGS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("messaging", ("whatsapp", "messaging", "mms", "telegram", "signal", "messenger", "instagram", "snapchat", "discord", "slack", "sms")),
    ("chrome", ("com.android.chrome", "org.chromium", "com.chrome")),
    ("classroom", ("classroom",)),
    ("notes", ("note", "keep", "onenote", "evernote")),
    ("files", ("documentsui", "files", "filemanager", "fileexplorer")),
    ("camera", ("camera", "gallery", "photos")),
    ("mail", ("com.google.android.gm", "mail", "outlook")),
    ("maps", ("maps",)),
    ("media", ("youtube", "spotify", "music", "netflix", "video")),
)

WEB_TAGS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("classroom", ("classroom.google.com",)),
    ("messaging", ("web.whatsapp.com", "web.telegram.org", "discord.com", "slack.com")),
    ("mail", ("mail.google.com", "outlook.", "gmail.")),
    ("docs", ("docs.google.com", "drive.google.com", "notion.so")),
    ("video", ("youtube.com", "youtu.be")),
    ("search", ("google.com", "duckduckgo.com", "bing.com")),
)

#: Tags whose sends reach a real person: the reply guard and the dataset both treat these specially.
PEOPLE_TAGS = frozenset({"messaging", "mail"})


def phone_tag(package: str | None) -> str:
    p = (package or "").lower()
    for tag, frags in PHONE_TAGS:
        if any(f in p for f in frags):
            return tag
    return "other"


def web_tag(url_or_host: str | None) -> str:
    raw = (url_or_host or "").lower()
    host = urlparse(raw if "//" in raw else "//" + raw).netloc or raw
    for tag, frags in WEB_TAGS:
        if any(f in host for f in frags):
            return tag
    return "web_other"
