"""Find a title in the Dell media Library and play it in Dourmouse.

The Dell (Tailscale name dourmouse-linux) runs Jellyfin on port 8096. Finding a title uses, in order:

1. Jellyfin's own search, when ``DOURMOUSE_JELLYFIN_KEY`` is set in the environment (an API key the owner made; it is
   sent as a header and never printed or returned).
2. A read-only listing of the media folders over SSH with the Mac's own Dell key (``~/.ssh/id_ed25519_dell``). The
   command is fixed; the title is only matched here, in Python, never sent to the Dell.

Playing opens Jellyfin's web player in the Browser pane on the search for the best match, so the owner's own Jellyfin
sign-in applies and no password or key is handled. A title that is not in the Library is said plainly, with the closest
names, and nothing is opened.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import subprocess
import time
import urllib.parse
import urllib.request
from typing import Any

from dourmouse.os_api.dell import dell_host

JELLYFIN_PORT = 8096
MEDIA_ROOTS = ("Movies", "TV", "Documentaries", "Courses", "Music", "Audiobooks")
_SSH_KEY = os.path.expanduser("~/.ssh/id_ed25519_dell")
_VIDEO_EXT = (".mkv", ".mp4", ".avi", ".m4v", ".mov", ".webm", ".mp3", ".flac", ".m4a", ".ogg", ".opus")
_cache: dict[str, Any] = {"at": 0.0, "titles": []}
_CACHE_SECONDS = 60.0


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", str(text).lower()).strip()


_SIDECAR = re.compile(r"\.(json|nfo|srt|vtt|jpg|jpeg|png|gif|txt|zip|csv|xml|md5|log|part|db)$", re.IGNORECASE)
_LEAD_VERB = re.compile(r"^(?:please\s+)?(?:play|watch|put on|start|open|find|show me)\s+(?:the\s+(?:movie|film|show)\s+)?", re.IGNORECASE)


def _clean_title(name: str) -> str:
    base = os.path.splitext(name)[0] if name.lower().endswith(_VIDEO_EXT) else name
    return re.sub(r"\s+", " ", base).strip()


def _ssh_titles() -> list[str]:
    """Names of the folders and files two levels under each media root, read only."""
    if not os.path.exists(_SSH_KEY):
        return []
    remote = "cd /srv/media 2>/dev/null && find " + " ".join(MEDIA_ROOTS) + " -mindepth 1 -maxdepth 2 2>/dev/null"
    try:
        done = subprocess.run(
            ["ssh", "-i", _SSH_KEY, "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", "-o", "StrictHostKeyChecking=accept-new",
             f"adit@{dell_host()}", remote],
            capture_output=True, text=True, encoding="utf-8", timeout=20, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if done.returncode != 0:
        return []
    seen: list[str] = []
    for line in done.stdout.splitlines():
        parts = line.strip().split("/")
        if len(parts) < 2:
            continue
        if _SIDECAR.search(parts[-1]):
            continue
        name = _clean_title(parts[-1])
        if name and name not in seen and not name.startswith("."):
            seen.append(name)
    return seen


def _jellyfin_titles(query: str) -> list[str] | None:
    key = os.environ.get("DOURMOUSE_JELLYFIN_KEY", "").strip()
    if not key:
        return None
    url = f"http://{dell_host()}:{JELLYFIN_PORT}/Items?" + urllib.parse.urlencode(
        {"searchTerm": query, "Recursive": "true", "Limit": "20", "IncludeItemTypes": "Movie,Series,Episode,Audio,MusicAlbum,AudioBook"}
    )
    req = urllib.request.Request(url, headers={"X-Emby-Token": key})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:  # noqa: S310 - the Dell's own Jellyfin
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - any failure falls back to the listing
        return None
    return [str(i.get("Name") or "") for i in data.get("Items", []) if i.get("Name")]


def all_titles() -> list[str]:
    now = time.monotonic()
    if _cache["titles"] and now - float(_cache["at"]) < _CACHE_SECONDS:
        return list(_cache["titles"])
    titles = _ssh_titles()
    if titles:
        _cache.update(at=now, titles=titles)
    return titles


def _score(query: str, title: str) -> float:
    q, t = _norm(query), _norm(title)
    if not q or not t:
        return 0.0
    if q == t:
        return 1.0
    qw, tw = set(q.split()), set(t.split())
    contained = 0.9 if (q in t or t in q) and len(q) >= 4 else 0.0
    overlap = len(qw & tw) / len(qw) if qw else 0.0
    ratio = difflib.SequenceMatcher(None, q, t).ratio()
    return max(contained, 0.85 * overlap if overlap >= 0.75 else 0.0, ratio)


def find(query: str, limit: int = 5) -> dict[str, Any]:
    """``{"ok", "matches": [title...], "exact": bool, "reachable": bool}``. A match scores 0.6 or more."""
    query = _LEAD_VERB.sub("", (query or "").strip()).strip()
    if not query:
        return {"ok": False, "matches": [], "exact": False, "reachable": True, "error": "no title given"}
    jf = _jellyfin_titles(query)
    pool = jf if jf else all_titles()
    if not pool:
        return {"ok": False, "matches": [], "exact": False, "reachable": False,
                "error": "the Dell Library is not reachable (is it on, and is Tailscale up?)"}
    scored = sorted(((_score(query, t), t) for t in pool), key=lambda p: -p[0])
    good = [t for s, t in scored if s >= 0.6][:limit]
    closest = [t for _, t in scored[:3]]
    return {"ok": True, "matches": good, "closest": closest, "exact": bool(good) and _norm(good[0]) == _norm(query), "reachable": True}


def player_url(title: str) -> str:
    q = urllib.parse.quote(title)
    return f"http://{dell_host()}:{JELLYFIN_PORT}/web/index.html#!/search.html?query={q}"


def _open_in_pane(url: str) -> str | None:
    """Ask the running app to show the page. None on success, else a readable reason."""
    port = os.environ.get("DOURMOUSE_UI_PORT", "8765").strip() or "8765"
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/browser-pane/open",
        data=json.dumps({"url": url}).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 - fixed localhost host
            resp.read()
    except Exception as exc:  # noqa: BLE001
        return f"could not reach the app's own server: {exc}"
    return None


def find_tool(arguments: dict[str, Any]) -> str:
    res = find(str(arguments.get("query") or arguments.get("title") or ""))
    if not res["ok"]:
        return f"LIBRARY NOT AVAILABLE: {res.get('error')}"
    if res["matches"]:
        return "FOUND in the Dell Library: " + "; ".join(res["matches"])
    return "NOT IN THE LIBRARY. Closest names: " + "; ".join(res.get("closest") or []) + ". Do not claim it can be played."


def play_tool(arguments: dict[str, Any]) -> str:
    wanted = str(arguments.get("title") or arguments.get("query") or "").strip()
    res = find(wanted)
    if not res["ok"]:
        return f"LIBRARY NOT AVAILABLE: {res.get('error')}"
    if not res["matches"]:
        return f"NOT IN THE LIBRARY: '{wanted}'. Closest names: " + "; ".join(res.get("closest") or []) + ". Nothing was opened."
    title = res["matches"][0]
    failed = _open_in_pane(player_url(title))
    if failed:
        return f"FOUND '{title}' but could not open the player: {failed}"
    return f"PLAYING: opened '{title}' in the Jellyfin player in the Browser pane (press play on the title if it does not start by itself)."
