"""Recipes: named, fixed actions in Mac apps that need no clicking (PL-11, B3, finding 229).

A recipe is the safe way to do a common thing in an app: add a note, add a reminder, read today's events, play or
pause music, reveal a file, open a draft. Each one is a fixed AppleScript or a fixed ``open`` command. The model
chooses a recipe and its arguments; it never writes the script, and every argument reaches the script as data (an
``argv`` item or a command line argument), never as script text, so an argument cannot change what runs.

Rules every recipe runs under:

* the app must not be on the deny list and must be on the owner's allow list (the same check as clicking);
* the kill switch is checked before the recipe and again right before it runs;
* text arguments pass the same secret and password check as typed text;
* a recipe that only reads is ``kind="read"`` and needs no confirmation; one that changes anything is
  ``kind="write"`` and the tool that runs it asks the owner first;
* nothing here sends, deletes, pays or quits: mail and messages stop at an unsent draft the owner sends themself.

Interface driving (``driver.py``) stays the fallback for what a recipe does not cover.
"""

from __future__ import annotations

import html
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from . import policy, safety
from .errors import AppDriverError

#: Longest text a recipe takes in one argument.
MAX_TEXT = 4000
_TIMEOUT = 30
_EMAIL = re.compile(r"^[^\s@,;<>\"']{1,64}@[^\s@,;<>\"']{1,255}$")
_PHONE = re.compile(r"^\+?[0-9][0-9 ()-]{4,24}$")
_SECRET_FOLDERS = frozenset({".ssh", ".aws", ".gnupg", ".kube", "keychains", ".config"})

Runner = Callable[[list[str]], str]


@dataclass(frozen=True)
class Recipe:
    key: str
    app: str
    bundle_id: str
    kind: str  # "read" or "write"
    summary: str
    params: dict[str, str]  # name -> short description; a name ending in "?" is optional
    #: Builds the command line from checked arguments. Returns (argv, human description).
    build: Callable[[dict[str, Any]], tuple[list[str], str]]


# ---- argument checks -------------------------------------------------------------------------------------------

def _text(args: dict[str, Any], name: str, *, required: bool = True, limit: int = MAX_TEXT) -> str:
    value = args.get(name)
    if value is None or value == "":
        if required:
            raise AppDriverError("invalid", f"{name} is required.")
        return ""
    if not isinstance(value, str):
        raise AppDriverError("invalid", f"{name} must be text.")
    if "\x00" in value:
        raise AppDriverError("invalid", f"{name} has a control character in it.")
    if len(value) > limit:
        raise AppDriverError("invalid", f"{name} is limited to {limit} characters.")
    return value


def _when(args: dict[str, Any], name: str, *, required: bool) -> datetime | None:
    raw = _text(args, name, required=required, limit=40).strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    raise AppDriverError("invalid", f"{name} must look like 2026-12-31 15:30 (year-month-day hour:minute).")


def _path(args: dict[str, Any], name: str) -> str:
    raw = _text(args, name, limit=1024)
    resolved = Path(os.path.expanduser(raw)).resolve()
    home = Path.home().resolve()
    if resolved != home and home not in resolved.parents:
        raise AppDriverError("denied", "only a file or folder inside the home folder can be opened by a recipe.")
    if any(part in _SECRET_FOLDERS for part in resolved.relative_to(home).parts):
        raise AppDriverError("denied", "that path is inside a folder that holds keys or settings, so a recipe will not open it.")
    if not resolved.exists():
        raise AppDriverError("invalid", f"{raw} does not exist.")
    return str(resolved)


_DATE_SCRIPT = (
    "on makeDate(y, mo, d, h, mi)\n"
    "  set dt to current date\n"
    "  set day of dt to 1\n  set year of dt to y\n  set month of dt to mo\n  set day of dt to d\n"
    "  set hours of dt to h\n  set minutes of dt to mi\n  set seconds of dt to 0\n  return dt\nend makeDate\n"
)
_LIST_TAIL = (
    "  set AppleScript's text item delimiters to linefeed\n  if (count of out) is 0 then return \"(nothing)\"\n"
    "  return out as text\n"
)


def _osa(script: str, argv: list[str]) -> list[str]:
    return ["osascript", "-e", script, *argv]


# ---- the recipes -----------------------------------------------------------------------------------------------

def _notes_create(a: dict[str, Any]) -> tuple[list[str], str]:
    title, body = _text(a, "title", limit=300), _text(a, "body", required=False)
    page = html.escape(body).replace("\n", "<br>")
    script = (
        "on run argv\n  tell application \"Notes\" to make new note at default account "
        "with properties {name:item 1 of argv, body:\"<h1>\" & item 1 of argv & \"</h1>\" & item 2 of argv}\nend run"
    )
    return _osa(script, [html.escape(title), page]), f"add a note titled {title!r} in Notes"


def _notes_search(a: dict[str, Any]) -> tuple[list[str], str]:
    q = _text(a, "query", limit=200)
    script = (
        "on run argv\n  tell application \"Notes\"\n    set out to {}\n"
        "    repeat with n in (notes whose name contains (item 1 of argv))\n"
        "      if (count of out) < 15 then set end of out to (name of n)\n    end repeat\n  end tell\n" + _LIST_TAIL + "end run"
    )
    return _osa(script, [q]), f"list Notes titles containing {q!r}"


def _reminders_add(a: dict[str, Any]) -> tuple[list[str], str]:
    title, notes = _text(a, "title", limit=300), _text(a, "notes", required=False, limit=1000)
    due = _when(a, "due", required=False)
    if due is None:
        script = (
            "on run argv\n  tell application \"Reminders\" to make new reminder with properties "
            "{name:item 1 of argv, body:item 2 of argv}\nend run"
        )
        return _osa(script, [title, notes]), f"add a reminder {title!r} in Reminders"
    script = (
        _DATE_SCRIPT + "on run argv\n  set dt to my makeDate((item 3 of argv) as integer, (item 4 of argv) as integer, "
        "(item 5 of argv) as integer, (item 6 of argv) as integer, (item 7 of argv) as integer)\n"
        "  tell application \"Reminders\" to make new reminder with properties "
        "{name:item 1 of argv, body:item 2 of argv, due date:dt}\nend run"
    )
    parts = [str(due.year), str(due.month), str(due.day), str(due.hour), str(due.minute)]
    return _osa(script, [title, notes, *parts]), f"add a reminder {title!r} due {due:%Y-%m-%d %H:%M} in Reminders"


def _reminders_list(a: dict[str, Any]) -> tuple[list[str], str]:
    script = (
        "on run argv\n  tell application \"Reminders\"\n    set out to {}\n"
        "    repeat with r in (reminders whose completed is false)\n"
        "      if (count of out) < 25 then set end of out to (name of r)\n    end repeat\n  end tell\n" + _LIST_TAIL + "end run"
    )
    return _osa(script, []), "list open reminders"


def _calendar_today(a: dict[str, Any]) -> tuple[list[str], str]:
    script = (
        "on run argv\n  set s to current date\n  set time of s to 0\n  set e to s + 1 * days\n"
        "  tell application \"Calendar\"\n    set out to {}\n    repeat with c in calendars\n"
        "      repeat with ev in (every event of c whose start date ≥ s and start date < e)\n"
        "        if (count of out) < 30 then set end of out to ((summary of ev) & \" at \" & "
        "(time string of (start date of ev)))\n      end repeat\n    end repeat\n  end tell\n" + _LIST_TAIL + "end run"
    )
    return _osa(script, []), "list today's events in Calendar"


def _calendar_add(a: dict[str, Any]) -> tuple[list[str], str]:
    title = _text(a, "title", limit=300)
    start = _when(a, "start", required=True)
    assert start is not None
    minutes = a.get("minutes", 60)
    if isinstance(minutes, bool) or not isinstance(minutes, int) or not 5 <= minutes <= 1440:
        raise AppDriverError("invalid", "minutes must be a whole number from 5 to 1440.")
    script = (
        _DATE_SCRIPT + "on run argv\n  set st to my makeDate((item 2 of argv) as integer, (item 3 of argv) as integer, "
        "(item 4 of argv) as integer, (item 5 of argv) as integer, (item 6 of argv) as integer)\n"
        "  set en to st + ((item 7 of argv) as integer) * minutes\n"
        "  tell application \"Calendar\" to tell (first calendar whose writable is true) to "
        "make new event with properties {summary:item 1 of argv, start date:st, end date:en}\nend run"
    )
    parts = [str(start.year), str(start.month), str(start.day), str(start.hour), str(start.minute), str(minutes)]
    return _osa(script, [title, *parts]), f"add an event {title!r} at {start:%Y-%m-%d %H:%M} for {minutes} minutes in Calendar"


def _music_now(a: dict[str, Any]) -> tuple[list[str], str]:
    script = (
        "on run argv\n  tell application \"Music\"\n    if player state is stopped then return \"Nothing is playing.\"\n"
        "    return (name of current track) & \" by \" & (artist of current track) & \" (\" & (player state as text) & \")\"\n"
        "  end tell\nend run"
    )
    return _osa(script, []), "read what Music is playing"


def _music_toggle(a: dict[str, Any]) -> tuple[list[str], str]:
    return _osa("on run argv\n  tell application \"Music\" to playpause\nend run", []), "play or pause Music"


def _music_next(a: dict[str, Any]) -> tuple[list[str], str]:
    return _osa("on run argv\n  tell application \"Music\" to next track\nend run", []), "skip to the next track in Music"


def _finder_reveal(a: dict[str, Any]) -> tuple[list[str], str]:
    target = _path(a, "path")
    return ["open", "-R", "--", target], f"show {target} in Finder"


def _preview_open(a: dict[str, Any]) -> tuple[list[str], str]:
    target = _path(a, "path")
    return ["open", "-a", "Preview", "--", target], f"open {target} in Preview"


def _mail_draft(a: dict[str, Any]) -> tuple[list[str], str]:
    to, subject, body = _text(a, "to", limit=254).strip(), _text(a, "subject", limit=300), _text(a, "body", required=False)
    if not _EMAIL.match(to):
        raise AppDriverError("invalid", "to must be one plain email address.")
    script = (
        "on run argv\n  tell application \"Mail\"\n"
        "    set m to make new outgoing message with properties {subject:item 2 of argv, content:item 3 of argv, visible:true}\n"
        "    tell m to make new to recipient at end of to recipients with properties {address:item 1 of argv}\n"
        "  end tell\nend run"
    )
    return _osa(script, [to, subject, body]), f"open an UNSENT draft to {to} titled {subject!r} in Mail (the owner sends it)"


def _messages_compose(a: dict[str, Any]) -> tuple[list[str], str]:
    to, body = _text(a, "to", limit=254).strip(), _text(a, "body", required=False, limit=1000)
    if not (_EMAIL.match(to) or _PHONE.match(to)):
        raise AppDriverError("invalid", "to must be one phone number or one email address.")
    from urllib.parse import quote

    return ["open", "--", f"sms:{quote(to, safe='+@')}&body={quote(body, safe='')}"], f"open a Messages compose window to {to} with the text filled in, NOT sent (the owner sends it)"


RECIPES: dict[str, Recipe] = {r.key: r for r in (
    Recipe("notes.create", "Notes", "com.apple.Notes", "write", "Add a note.", {"title": "note title", "body?": "note text"}, _notes_create),
    Recipe("notes.search", "Notes", "com.apple.Notes", "read", "List note titles containing some text.", {"query": "text in the title"}, _notes_search),
    Recipe("reminders.add", "Reminders", "com.apple.reminders", "write", "Add a reminder, with an optional due time.", {"title": "what to remember", "notes?": "extra text", "due?": "2026-12-31 15:30"}, _reminders_add),
    Recipe("reminders.list", "Reminders", "com.apple.reminders", "read", "List open reminders.", {}, _reminders_list),
    Recipe("calendar.today", "Calendar", "com.apple.iCal", "read", "List today's events.", {}, _calendar_today),
    Recipe("calendar.add", "Calendar", "com.apple.iCal", "write", "Add an event.", {"title": "event title", "start": "2026-12-31 15:30", "minutes?": "length, default 60"}, _calendar_add),
    Recipe("music.now_playing", "Music", "com.apple.Music", "read", "Say what is playing.", {}, _music_now),
    Recipe("music.play_pause", "Music", "com.apple.Music", "write", "Play or pause.", {}, _music_toggle),
    Recipe("music.next", "Music", "com.apple.Music", "write", "Skip to the next track.", {}, _music_next),
    Recipe("finder.reveal", "Finder", "com.apple.finder", "write", "Show a file or folder in Finder.", {"path": "a path inside the home folder"}, _finder_reveal),
    Recipe("preview.open", "Preview", "com.apple.Preview", "write", "Open a file in Preview.", {"path": "a path inside the home folder"}, _preview_open),
    Recipe("mail.draft", "Mail", "com.apple.mail", "write", "Open an unsent draft. Never sends.", {"to": "one email address", "subject": "subject", "body?": "text"}, _mail_draft),
    Recipe("messages.compose", "Messages", "com.apple.MobileSMS", "write", "Open a compose window with the text filled in. Never sends.", {"to": "one phone number or email", "body?": "text"}, _messages_compose),
)}


def catalog() -> list[dict[str, Any]]:
    """What the Apps screen and the model are told: every recipe, whether it is read-only, and what it needs."""
    allowed = {str(e.get("name") or "").casefold() for e in policy.list_allowed()}
    return [
        {"key": r.key, "app": r.app, "kind": r.kind, "summary": r.summary, "params": dict(r.params),
         "app_allowed": r.app.casefold() in allowed, "always_asks": r.kind == "write"}
        for r in RECIPES.values()
    ]


def _run(argv: list[str]) -> str:
    if sys.platform != "darwin":
        raise AppDriverError("unavailable", "recipes only run on macOS.")
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=_TIMEOUT, check=False)
    except subprocess.TimeoutExpired as exc:
        raise AppDriverError("failed", f"the app did not answer within {_TIMEOUT} seconds.") from exc
    except OSError as exc:
        raise AppDriverError("failed", f"could not start {argv[0]}: {exc}") from exc
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()
        if "1743" in err or "not authorized" in err.lower():
            raise AppDriverError("not_trusted", "Automation permission for this app is missing. Grant it in System Settings, Privacy & Security, Automation, then retry.")
        raise AppDriverError("failed", f"{argv[0]} failed: {err[:300] or 'no detail'}")
    return (proc.stdout or "").strip()


def run(key: str, arguments: dict[str, Any] | None = None, *, want: str | None = None, dry_run: bool = False,
        actor: str = "model", runner: Runner | None = None) -> dict[str, Any]:
    """Run one recipe. ``want`` is ``"read"`` or ``"write"`` when the caller only allows that kind."""
    arguments = dict(arguments or {})
    audit_args = {"recipe": key, **{k: (v if k in ("path", "to", "start", "due", "minutes") else f"<{len(str(v))} chars>") for k, v in arguments.items()}}
    app = "?"
    try:
        safety.require_not_killed()
        recipe = RECIPES.get(str(key or "").strip())
        if recipe is None:
            raise AppDriverError("invalid", f"no recipe named {key!r}. Known: {', '.join(sorted(RECIPES))}.")
        app = recipe.app
        if want and recipe.kind != want:
            raise AppDriverError("invalid", f"{recipe.key} is a {recipe.kind} recipe; use the {recipe.kind} tool for it.")
        unknown = set(arguments) - {p.rstrip("?") for p in recipe.params}
        if unknown:
            raise AppDriverError("invalid", f"{recipe.key} does not take {', '.join(sorted(unknown))}.")
        policy.check_drivable(recipe.app, recipe.bundle_id, None)
        for name, value in arguments.items():
            if isinstance(value, str) and name not in ("path", "to", "start", "due"):
                safety.check_typed_text(value, None)
        argv, what = recipe.build(arguments)
        if dry_run:
            safety.audit("executed", recipe.key, audit_args, actor, app=app, dry_run=True)
            return {"ok": True, "dry_run": True, "recipe": recipe.key, "app": app, "detail": f"DRY RUN: would {what}. Checks passed; nothing was done."}
        safety.begin_action(app, recipe.key)
        try:
            safety.require_not_killed()
            out = (runner or _run)(argv)
        finally:
            safety.end_action()
    except AppDriverError as exc:
        safety.audit("denied" if exc.is_refusal else "failed", str(key), audit_args, actor, app=app, reason=exc.code)
        raise
    out = safety.scrub(out) or ""
    safety.audit("executed", recipe.key, audit_args, actor, app=app, output_chars=len(out))
    return {"ok": True, "recipe": recipe.key, "app": app, "kind": recipe.kind, "detail": what, "output": out[:4000]}
