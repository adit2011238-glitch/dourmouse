"""Local web UI server for the General Dispatch Agent (RUN:GENERAL).

A stdlib-only ThreadingHTTPServer (no Flask/Django) that serves the DOURMOUSE
HUD front end (ui/index.html) and exposes:

- GET  /                  -> ui/index.html
- GET  /assets/<file>     -> static files under ui/assets/
- GET  /api/roster        -> JSON description of subagents + tools + tiers
- GET  /api/repo          -> Project Memory: repo-fact count, last-scan meta,
                             newest facts; with ?q= an FTS5 search scoped to
                             source='repo' (v4.1 P6+)
- POST /api/repo/scan     -> idempotent re-index of the ATLAS repo (v4.1 P6+)
- GET  /api/atlas         -> ATLAS quant-engine panel: real repo status, FX
                             bootstrap progress, newest report, last run (v5.4)
- POST /api/atlas/run     -> start one managed ATLAS command (fx-daily, ...)
                             single-flight (v5.4)
- GET  /api/sessions      -> list session audit files under workspace/sessions
- GET  /api/deeplink      -> allow-listed workspace navigation from a
                             dourmouse:// deep link (v5.19, token-gated
                             off-loopback; 302 to the validated SPA route)
- GET  /api/version       -> secure self-update surface: current version +
                             latest from the signed latest.json feed, hash-
                             verified artifact (v5.19; honest configured:false)
- POST /api/chat          -> SSE stream: runs ChatSession.ask() and streams
                             transcript events live (tool_use, tool_result,
                             assistant_text, confirmation_requested, done)
- POST /api/confirm       -> resolves a pending confirmation by id

The confirmation gate is the interesting part: when a tool requires human
confirmation, the loop blocks on a threading.Event keyed by a generated id,
emits a confirmation_requested SSE event, and the browser POSTs /api/confirm
with {id, approved} to resume. This keeps Rule 2.8 (deterministic gating) and
Section 2.9 (requires-confirmation -> human approves) intact over HTTP.

Binds to 127.0.0.1 only. Secrets stay in .env; nothing is logged in full.
"""

from __future__ import annotations

import contextlib
import hmac
import json
import logging
import mimetypes
import os
import queue
import re
import secrets
import select
import socket
import sys
import threading
import time
import traceback
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from dourmouse import request_guard
from dourmouse.http_server import DourmouseHTTPServer


def _log_traceback(tag: str) -> None:
    """Write the active exception's traceback to stderr (captured by the
    launchd runner into /tmp/dourmouse-ui.log) so an unexpected request
    failure is diagnosable instead of a bare 500."""
    print(f"[webui] {tag}", file=sys.stderr, flush=True)
    traceback.print_exc(file=sys.stderr)

from dourmouse.backend_fallback import load_llm_config_with_fallback
from dourmouse.chat import ChatSession
from dourmouse.config import (
    NvidiaConfig,
    OllamaConfig,
    OmniRouteConfig,
)
from dourmouse.dispatch import DispatchRegistry, JobTracker
from dourmouse.governance import RbacPolicy
from dourmouse.learn import learn_enabled, open_default_store, record_feedback
from dourmouse.live_runtime import LiveRuntime, live_enabled
from dourmouse.memory_store import MemoryStore, RemoteMemoryStoreUnavailable
from dourmouse.message_bus import BROADCAST, MessageBus, get_message_bus
from dourmouse.planner import find_agents_for_query  # re-exported for callers

_DEFAULT_ROLE = "operator"


def _load_role() -> RbacPolicy:
    """Institutional RBAC role from env (DOURMOUSE_ROLE): operator / readonly.
    Any unknown value raises loudly at startup rather than silently running
    with a weaker policy than the operator intended."""
    role = __import__("os").environ.get("DOURMOUSE_ROLE", _DEFAULT_ROLE).strip()
    try:
        return RbacPolicy(role)
    except ValueError as exc:
        raise ValueError(f"DOURMOUSE_ROLE invalid: {exc}") from exc


_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_UI_DIR = _PROJECT_ROOT / "ui"
_DEFAULT_PORT = int(__import__("os").environ.get("DOURMOUSE_UI_PORT", "8765"))

_MAX_AUDIO_BYTES = 50_000_000  # POST /api/speech body cap (50 MB, P7)

# v5.0 file upload: raw-body POST /api/upload?name=<file>, capped size,
# sandboxed under <workspace>/uploads/. Served back at /uploads/<name>.
_MAX_UPLOAD_BYTES = 50_000_000
_UPLOAD_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,120}$")


def _uploads_root() -> Path:
    """<workspace>/uploads, created on demand (deterministic, Rule 2.8)."""
    import os

    raw = os.environ.get("DOURMOUSE_WORKSPACE")
    root = Path(raw).expanduser() if raw else _PROJECT_ROOT / "workspace"
    up = root / "uploads"
    up.mkdir(parents=True, exist_ok=True)
    return up


def _sandboxed_upload_path(rel: str) -> Path | None:
    """The SAME whitelist+resolve+relative_to sandbox check the
    /uploads/<name> handler already does, factored out so every new
    reader (v13.5: /api/pdf/*) reuses one real, already-proven-safe
    implementation instead of re-deriving it. Returns None (never
    raises) for anything outside the uploads root or failing the name
    whitelist — the caller decides how to report that honestly."""
    if not _UPLOAD_NAME_RE.match(rel):
        return None
    root = _uploads_root()
    target = (root / rel).resolve()
    try:
        target.relative_to(root.resolve())
    except ValueError:
        return None
    return target if target.is_file() else None


# 2026-09-14, real live-caught gap: "There's no 'Dourmouse preview' pane
# that can display a PDF inline" (a real user complaint, mid-session) --
# open_path's own only real option was shelling out to macOS `open`
# (Preview.app, a second, separate window), and study.html's own
# preview pane could only ever show extracted TEXT (read_study_file),
# losing every image/diagram/annotation in what this folder's real
# content mostly is: scanned-image textbook PDFs (see study_agent.py's
# own read_study_file docstring). dourmouse/pdf_reader.py's real
# PDFium-backed page-to-PNG renderer already existed and already worked
# (wired into ui/workspace.html's Vision OS PDF READER panel) --
# nothing new needed there, just two more sandboxing paths onto the
# SAME real functions: one for an arbitrary already-open_path-trusted
# absolute path (_sandboxed_preview_path, below), one for the study
# folder (study_agent._resolve_within_root, already real and tested).
_PREVIEWABLE_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp"}

# 2026-09-23 (OS-1, the embedded media player): audio/video playback did not
# exist anywhere in this product -- the only <audio>/<video> elements in any
# ui/*.html were TTS output and a webcam gesture feed, and Spotify is
# remote-control only (it drives the user's own separate Connect device, this
# app never receives audio bytes). See docs/ENGINEERING_AUDIT.md finding #075.
# These two sets are the formats a browser's own native media element can
# genuinely decode; a container it cannot (.mkv, .avi, .flac, .wmv) is
# deliberately NOT listed, because listing it would produce a silently blank
# player rather than an honest "this format cannot be played here" -- exactly
# the fabrication this codebase refuses everywhere else. _MEDIA_CONTENT_TYPES
# below is explicit for the same reason: mimetypes.guess_type() is
# registry-dependent and returns None for several of these on a stock macOS
# Python, which would make the browser refuse to play a file it can actually
# decode.
_PREVIEWABLE_AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".wav", ".oga", ".ogg", ".opus", ".weba"}
_PREVIEWABLE_VIDEO_EXTS = {".mp4", ".m4v", ".webm", ".ogv", ".mov"}
_PREVIEWABLE_MEDIA_EXTS = _PREVIEWABLE_AUDIO_EXTS | _PREVIEWABLE_VIDEO_EXTS

_MEDIA_CONTENT_TYPES = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".wav": "audio/wav",
    ".oga": "audio/ogg",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".weba": "audio/webm",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".ogv": "video/ogg",
    ".mov": "video/quicktime",
}

# Chunk size for streaming a media body. Deliberately not read_bytes(): a real
# video file is routinely hundreds of megabytes and this server is a stdlib
# ThreadingHTTPServer, so reading a whole file into memory per request is a
# real way to kill it.
_MEDIA_CHUNK = 256 * 1024

# OS-10 (finding #117): everything else ffmpeg can read is converted first
# (remux when only the container is wrong) and then played by the same
# byte-range player; see dourmouse/media_convert.py.
from dourmouse.media_convert import CONVERT_EXTS as _CONVERTIBLE_MEDIA_EXTS  # noqa: E402

_PREVIEWABLE_EXTS = _PREVIEWABLE_IMAGE_EXTS | _PREVIEWABLE_MEDIA_EXTS | _CONVERTIBLE_MEDIA_EXTS | {".pdf"}


def _parse_byte_range(header: str | None, size: int) -> tuple[int, int] | None | str:
    """Parse one HTTP Range header against a real file size.

    Returns (start, end) inclusive for a satisfiable single range, None when
    there is no range to honour (absent header, a syntax this deliberately
    does not support, or a zero-length file -- all of which mean "send the
    whole body, 200"), and the string "unsatisfiable" for a syntactically
    valid range that falls entirely outside the file, which RFC 9110 requires
    be answered with 416 rather than silently clamped.

    Multi-range requests ("bytes=0-99,200-299") are deliberately NOT
    supported: honouring them means a multipart/byteranges body, no media
    element in any browser asks for one, and quietly serving only the first
    range would be a wrong answer dressed as a right one. They fall back to a
    full 200, which is explicitly allowed.
    """
    if not header or size <= 0:
        return None
    header = header.strip()
    if not header.lower().startswith("bytes="):
        return None
    spec = header[6:].strip()
    if "," in spec:
        return None
    if "-" not in spec:
        return None
    raw_start, _, raw_end = spec.partition("-")
    raw_start, raw_end = raw_start.strip(), raw_end.strip()
    try:
        if not raw_start:
            # "bytes=-500" -- the LAST 500 bytes.
            if not raw_end:
                return None
            suffix = int(raw_end)
            if suffix <= 0:
                return "unsatisfiable"
            start = max(0, size - suffix)
            end = size - 1
        else:
            start = int(raw_start)
            end = int(raw_end) if raw_end else size - 1
    except ValueError:
        return None
    if start < 0:
        return None
    # ORDER MATTERS, and getting it wrong is a real bug this had: the
    # past-the-end check has to run BEFORE the inverted-range check. For an
    # open-ended "bytes=99999999-" against a small file, `end` is computed as
    # size-1, which is LESS than start, so an `end < start` test placed first
    # classifies a genuinely unsatisfiable range as merely malformed and
    # answers 200 with the whole file. Caught live against a real 1.4MB MP4
    # (the unit tests only exercised a CLOSED range past the end, where
    # end >= start held and the bug was invisible).
    if start >= size:
        return "unsatisfiable"
    if end < start:
        return None
    return start, min(end, size - 1)


def _sandboxed_preview_path(raw: str) -> Path | None:
    """An absolute path, real and previewable (image or PDF) -- the SAME
    trust boundary open_path already has (any absolute path the user or
    the LLM already named in a real tool call), not a wider one: this
    only ever returns READ-ONLY bytes of a file that tool could already
    open outright via the real OS `open` command. No root restriction
    (there is none to apply -- unlike the uploads/study sandboxes, this
    path is deliberately allowed to point anywhere on disk, exactly like
    open_path itself), but a real extension allowlist and existence
    check, same honesty convention as every other sandboxed reader here:
    returns None (never raises) for anything outside that -- the caller
    reports it plainly."""
    if not raw:
        return None
    try:
        target = Path(raw).expanduser().resolve()
    except (OSError, RuntimeError):
        return None
    if not target.is_absolute() or not target.is_file():
        return None
    if target.suffix.lower() not in _PREVIEWABLE_EXTS:
        return None
    return target


# Phase J (shared desk). A read-only text/markdown/csv/json/code viewer and a
# small server-side record of what the media player was last asked to open.
# The viewer is rendered here as an escaped, script-free HTML page so it needs
# no change to any ui/*.html file; _harden_file_response adds a CSP sandbox.
_TEXT_VIEW_MAX_BYTES = 512 * 1024
_TEXT_VIEW_CSV_MAX_ROWS = 500


def _text_view_path(raw: str) -> Path | None:
    """Absolute, existing, text-previewable file that is NOT on the secret
    deny-list; None for anything else. The deny-list is checked again here
    (not only in the tool) because this route takes any path from a URL."""
    from dourmouse.system_access import _TEXT_PREVIEW_EXTS, _is_sensitive

    if not raw:
        return None
    try:
        target = Path(raw).expanduser().resolve()
    except (OSError, RuntimeError):
        return None
    if not target.is_absolute() or not target.is_file():
        return None
    if target.suffix.lower() not in _TEXT_PREVIEW_EXTS or _is_sensitive(target):
        return None
    return target


def _render_text_view(target: Path) -> bytes:
    """The viewer page for one text file. Reads at most _TEXT_VIEW_MAX_BYTES,
    refuses binary content, and says plainly when it cut the file short."""
    import csv as _csv
    import html as _html
    import io as _io

    size = target.stat().st_size
    with target.open("rb") as fh:
        chunk = fh.read(_TEXT_VIEW_MAX_BYTES)
    truncated = size > len(chunk)
    ext = target.suffix.lower()
    if b"\x00" in chunk:
        body = "<p class=note>This file looks binary, so it is not shown as text.</p>"
    else:
        text = chunk.decode("utf-8", errors="replace")
        body = ""
        if ext in (".csv", ".tsv"):
            try:
                reader = _csv.reader(_io.StringIO(text), delimiter="\t" if ext == ".tsv" else ",")
                rows = []
                for row in reader:
                    rows.append(row)
                    if len(rows) > _TEXT_VIEW_CSV_MAX_ROWS:
                        truncated = True
                        rows.pop()
                        break
                head, rest = (rows[0], rows[1:]) if rows else ([], [])
                body = "<table><thead><tr>" + "".join(f"<th>{_html.escape(c)}</th>" for c in head) + "</tr></thead><tbody>"
                body += "".join("<tr>" + "".join(f"<td>{_html.escape(c)}</td>" for c in r) + "</tr>" for r in rest)
                body += "</tbody></table>"
            except _csv.Error:
                body = ""
        if not body:
            if ext == ".json" and not truncated:
                with contextlib.suppress(ValueError):
                    text = json.dumps(json.loads(text), indent=2, ensure_ascii=False)
            body = f"<pre>{_html.escape(text)}</pre>"
    note = ""
    if truncated:
        note = (f"<p class=note>Showing only the first part of this file ({size:,} bytes on disk; "
                f"limit {_TEXT_VIEW_MAX_BYTES // 1024} KB or {_TEXT_VIEW_CSV_MAX_ROWS} table rows).</p>")
    page = (
        "<!doctype html><html><head><meta charset=utf-8>"
        f"<title>{_html.escape(target.name)}</title>"
        "<style>:root{color-scheme:light dark}body{font:13px/1.5 ui-monospace,Menlo,monospace;margin:12px}"
        "h1{font:600 13px system-ui;margin:0 0 8px;opacity:.7}pre{white-space:pre-wrap;word-break:break-word;margin:0}"
        "table{border-collapse:collapse}th,td{border:1px solid #8884;padding:2px 8px;text-align:left}"
        ".note{opacity:.7;font-family:system-ui}</style></head><body>"
        f"<h1>{_html.escape(str(target))}</h1>{note}{body}</body></html>"
    )
    return page.encode("utf-8")


#: What the embedded player was last asked to open (set by the browser-pane
#: open route, read by /api/player/now). The player lives in a sandboxed
#: iframe and reports nothing back, so this is "last opened", not play state.
_PLAYER_STATE: dict[str, Any] = {"path": "", "kind": "", "opened_at": 0.0, "last_command": None}
_PLAYER_LOCK = threading.Lock()


def _record_player_open(pane_url: str) -> None:
    """If a pane-open URL is a media file preview, remember it."""
    try:
        parsed = urllib.parse.urlparse(pane_url)
        if parsed.path != "/file_preview.html":
            return
        raw = (urllib.parse.parse_qs(parsed.query).get("path") or [""])[0]
        ext = Path(raw).suffix.lower()
    except (ValueError, OSError):
        return
    if ext in _PREVIEWABLE_AUDIO_EXTS:
        kind = "audio"
    elif ext in _PREVIEWABLE_VIDEO_EXTS or ext in _CONVERTIBLE_MEDIA_EXTS:
        kind = "video"
    else:
        return
    with _PLAYER_LOCK:
        _PLAYER_STATE.update(path=raw, kind=kind, opened_at=time.time(), last_command=None)


# Time a human has to approve/decline a gated action before it auto-declines.
_CONFIRM_TIMEOUT_SECONDS = 300.0

# Phase H, R2B-07: the full arguments of each confirmation that is waiting,
# under a random id that the confirmation_requested event carries.
_CONFIRM_DETAILS: dict[str, dict[str, Any]] = {}
_CONFIRM_DETAILS_LOCK = threading.Lock()
_CONFIRM_DETAILS_MAX_CHARS = 1_000_000


def _store_confirmation_details(details: dict[str, Any] | None) -> str:
    if not details:
        return ""
    try:
        arguments = json.dumps(details.get("arguments"), ensure_ascii=False, indent=2, default=str)
    except (TypeError, ValueError):
        arguments = str(details.get("arguments"))
    truncated = len(arguments) > _CONFIRM_DETAILS_MAX_CHARS
    details_id = secrets.token_hex(12)
    with _CONFIRM_DETAILS_LOCK:
        _CONFIRM_DETAILS[details_id] = {
            "tool": str(details.get("tool") or ""),
            "arguments": arguments[:_CONFIRM_DETAILS_MAX_CHARS],
            "characters": len(arguments),
            "truncated": truncated,
        }
    return details_id


def _drop_confirmation_details(details_id: str) -> None:
    if details_id:
        with _CONFIRM_DETAILS_LOCK:
            _CONFIRM_DETAILS.pop(details_id, None)


def confirmation_details(details_id: str) -> dict[str, Any] | None:
    """The full arguments of a confirmation that is still waiting, or None."""
    with _CONFIRM_DETAILS_LOCK:
        found = _CONFIRM_DETAILS.get(details_id)
        return dict(found) if found else None

# Phase 5 (bounded autonomous multi-step execution): the real ceiling for an
# opt-in "Autonomous Project" turn (body.autonomous=true), vs. the ordinary
# max_turns=8 every other chat turn is still capped at. Deliberately layered
# UNDER the existing governance.BudgetLimits ceiling (max_calls=40) rather
# than instead of it — that real, already-enforced cost/wall-time governor
# stays the actual outer bound regardless of this number, so this only needs
# to be "enough real steps for a genuine multi-step project", not itself a
# safety limit.
_AUTONOMOUS_MAX_TURNS = 24


class _PendingConfirmation:
    __slots__ = ("confirm_id", "prompt_text", "_event", "_approved", "answered", "kind", "window_gone")

    def __init__(self, confirm_id: str, prompt_text: str) -> None:
        self.confirm_id = confirm_id
        self.prompt_text = prompt_text
        self._event = threading.Event()
        self._approved = False
        # PRIV: False when the card closed without the owner answering (no
        # window to show it in, a timeout): a consent question then stores nothing.
        self.answered = False
        #: "privacy_consent" for a consent question: only a click answers it (R5-20)
        self.kind = "action"
        #: True when the card was declined because the window that showed it had gone (plan 1.8 tells the owner)
        self.window_gone = False

    def resolve(self, approved: bool, answered: bool = True) -> None:
        self._approved = approved
        self.answered = answered
        self._event.set()

    def wait(self, should_stop: Callable[[], bool] | None = None) -> bool:
        """Block until the owner answers, the timeout passes, or the window that asked has gone.
        STRESS1-2 (2026-10-27): this used to be one 300 s wait that ignored a closed window, while
        the chat thread held the session lock, so closing the window with a card open froze every
        other chat for five minutes per gated call. A card nobody can see is a decline."""
        deadline = time.monotonic() + _CONFIRM_TIMEOUT_SECONDS
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if self._event.wait(min(1.0, remaining)):
                return self._approved
            if should_stop is not None:
                try:
                    gone = bool(should_stop())
                except Exception:  # noqa: BLE001 - a broken probe must never approve or hang a card
                    gone = False
                if gone:
                    self.answered = False
                    self.window_gone = True
                    self._approved = False
                    return False
        return self._approved


class WebConfirmationGate:
    """Human-in-the-loop confirmation gate backed by the web UI.

    ``__call__(prompt_text)`` blocks until the browser resolves the pending
    confirmation via ``resolve(id, approved)``. Used as the
    ``confirmation_gate`` for ChatSession.

    ONE shared gate instance lives on the server; ``set_emit`` swaps which
    SSE stream its events go to. Chat requests are serialized by
    ``session_lock`` so at most one confirmation can be pending at a time,
    which also makes the single ``confirm_resolver`` unambiguous.
    """

    def __init__(self, emit: Callable[[dict[str, Any]], None]) -> None:
        self.set_emit(emit)
        self._pending: dict[str, _PendingConfirmation] = {}
        self._lock = threading.Lock()
        self._next_id = 0
        # Phase 5: set per-turn by _handle_chat_authed right alongside
        # set_emit, so a gate fired during an autonomous-mode turn can tell
        # the UI that approving it lets the run continue automatically
        # (copy only — the pause/resume mechanism itself is unchanged and
        # already real). False is the correct default for every other
        # caller of this one shared gate instance (e.g. hands_free's own
        # session.ask call never sets this).
        self.autonomous = False

    def set_emit(self, emit: Callable[[dict[str, Any]], None]) -> None:
        self._emit = emit
        self._should_stop = None  # the next set_should_stop call (same turn) installs the window probe

    def set_should_stop(self, probe: Callable[[], bool] | None) -> None:
        """STRESS1-2: a predicate that is True once the window that is showing a card has gone."""
        self._should_stop = probe

    def __call__(self, prompt_text: str) -> bool:
        # 2026-09-14 (live-caught, user-directed): a real, explicit,
        # off-by-default Settings toggle to skip every confirmation
        # gate outright — checked first, before the pending-confirmation
        # machinery below even runs, so an auto-approved call never
        # emits a confirmation_requested event at all (an honest bypass,
        # not a fake auto-click on a box the UI never shows). Read fresh
        # from disk every call, same live-without-restart contract every
        # other setting in config.py already has.
        from dourmouse.config import auto_approve_enabled

        if auto_approve_enabled():
            return True
        with self._lock:
            self._next_id += 1
            confirm_id = f"confirm-{self._next_id}"
            pending = _PendingConfirmation(confirm_id, prompt_text)
            self._pending[confirm_id] = pending
        # Phase H, R2B-07: keep the full arguments behind this prompt, which
        # may show only an excerpt of a long one, so the approval card can
        # offer every character (GET /api/confirm/details?details_id=...).
        from dourmouse.dispatch import current_confirmation_details

        details = current_confirmation_details()
        details_id = _store_confirmation_details(details)
        # Plan 4.9: the Ask panel answers low-risk approvals itself and sends the rest to the app.
        from dourmouse.ask_panel import approval_risk

        tool_name = str((details or {}).get("tool") or "")
        event = {
            "type": "confirmation_requested",
            "id": confirm_id,
            "prompt": prompt_text,
            "autonomous": self.autonomous,
            "tool": tool_name,
            "risk": approval_risk(tool_name),
        }
        if details_id:
            event["details_id"] = details_id
        from dourmouse import attention

        attention.approval_requested(confirm_id)
        try:
            self._emit(event)
            approved = pending.wait(getattr(self, "_should_stop", None))
        finally:
            _drop_confirmation_details(details_id)
        with self._lock:
            self._pending.pop(confirm_id, None)
        attention.approval_settled(confirm_id, pending.answered, pending.window_gone, approved)
        return approved

    def ask_owner(self, prompt_text: str) -> bool | None:
        """PRIV: a privacy consent card. Unlike ``__call__`` it is never
        answered by auto approve (that switch skips action cards; sharing a
        source with a cloud model is the owner's own choice). Returns None
        when nobody answered (no window, hands-free voice, a timeout), so the
        caller stores nothing."""
        with self._lock:
            self._next_id += 1
            confirm_id = f"confirm-{self._next_id}"
            pending = _PendingConfirmation(confirm_id, prompt_text)
            pending.kind = "privacy_consent"
            self._pending[confirm_id] = pending
        event = {
            "type": "confirmation_requested",
            "id": confirm_id,
            "prompt": prompt_text,
            "kind": "privacy_consent",
            "autonomous": self.autonomous,
        }
        try:
            self._emit(event)
            approved = pending.wait(getattr(self, "_should_stop", None))
        finally:
            with self._lock:
                self._pending.pop(confirm_id, None)
        return approved if pending.answered else None

    def resolve(self, confirm_id: str, approved: bool, answered: bool = True) -> bool:
        with self._lock:
            pending = self._pending.get(confirm_id)
        if pending is None:
            return False
        pending.resolve(approved, answered=answered)
        return True

    def pending_items(self) -> list[tuple[str, str]]:
        """[(confirm_id, prompt_text), ...] for every confirmation still
        awaiting a response — used by the "just say send" chat intercept to
        decide whether a short affirm phrase is unambiguous."""
        with self._lock:
            return [(p.confirm_id, p.prompt_text) for p in self._pending.values() if p.kind != "privacy_consent"]

    def consent_pending(self) -> bool:
        """True while a privacy consent card waits for its click. A typed "yes" never answers it (R5-20)."""
        with self._lock:
            return any(p.kind == "privacy_consent" for p in self._pending.values())


def _decline_confirmations(gate: "WebConfirmationGate") -> Callable[[dict[str, Any]], None]:
    """An emit function for a turn with no window attached (hands-free voice).

    A gated tool would otherwise emit ``confirmation_requested`` into nothing
    and block for ``_CONFIRM_TIMEOUT_SECONDS`` while holding the session lock,
    freezing typed chat too. Nobody can approve it, so decline at once; the
    model then tells the user it could not do that without approval (FW A-23)."""

    def emit(event: dict[str, Any]) -> None:
        if event.get("type") == "confirmation_requested":
            # A consent card nobody saw is not a "no" (PRIV): nothing is stored.
            gate.resolve(str(event.get("id") or ""), False,
                         answered=event.get("kind") != "privacy_consent")

    return emit


# "Just say send": a short, exact imperative affirm phrase resolves a single
# pending confirmation instead of starting a normal chat turn. Matched only
# as a WHOLE (trimmed, case-insensitive) message — never as a substring of a
# longer sentence — so ordinary chat like "let's go ahead and refactor this"
# is never mistaken for an approval.
_IMPERATIVE_AFFIRM_PHRASES = frozenset(
    {
        "yes",
        "y",
        "yeah",
        "yep",
        "confirm",
        "confirmed",
        "approve",
        "approved",
        "send",
        "send it",
        "go",
        "go ahead",
        "do it",
        "do it now",
        "send now",
        "yes send",
        "yes send it",
        "yes go ahead",
        "yes do it",
        "ok send it",
        "ok go ahead",
        "okay send it",
        "confirm it",
    }
)

_TRAILING_PUNCT_RE = re.compile(r"[!.\s]+$")
_WHITESPACE_RE = re.compile(r"\s+")


def _normalize_affirm_text(text: str) -> str:
    normalized = (text or "").strip().lower()
    normalized = _TRAILING_PUNCT_RE.sub("", normalized).strip()
    return _WHITESPACE_RE.sub(" ", normalized)


def _is_imperative_affirm(text: str) -> bool:
    """True only for an exact (whole-message) match against the curated
    affirm-phrase set — deliberately not a substring/regex-search test, so a
    phrase embedded in a longer sentence never false-triggers."""
    return _normalize_affirm_text(text) in _IMPERATIVE_AFFIRM_PHRASES


class ActivityTracker:
    """Per-subagent live activity tracker for the Agent Map window.

    A pure observer: fed from the same event_sink the chat SSE uses, and
    NEVER affects dispatch (a raising tracker is swallowed). Tracks each
    subagent's status (idle / computing / auth), its last tool activity,
    and a bounded recent feed so the map can show "what that agent is
    doing" right now.
    """

    _MAX_FEED = 30

    def __init__(self, registry: DispatchRegistry) -> None:
        self._lock = threading.Lock()
        self._tool_to_agent: dict[str, str] = {}
        for sub in registry.all_subagents():
            for tool in sub.tools:
                self._tool_to_agent[tool.name] = sub.name
        self._status: dict[str, str] = {
            sub.name: "idle" for sub in registry.all_subagents()
        }
        self._last: dict[str, dict[str, Any] | None] = {
            sub.name: None for sub in registry.all_subagents()
        }
        self._feed: dict[str, list[dict[str, Any]]] = {
            sub.name: [] for sub in registry.all_subagents()
        }
        # Finding #067/#073: real per-call_id activity, closing the known,
        # named gap ("ActivityTracker's live status collision for two
        # independent delegate_task calls to the same agent") -- see
        # _record's own comment at the tool_use/tool_result branches and
        # concurrent_call_ids' docstring for the honest scope of this fix.
        self._active_call_ids: dict[str, dict[str, float]] = {
            sub.name: {} for sub in registry.all_subagents()
        }
        # Phase 4 (live orchestration view): delegate_parallel's own
        # per-branch progress, keyed by run_id (general_roster.py's
        # _build_delegate_parallel_tool generates one per top-level call).
        # A genuinely different kind of state than _status/_last/_feed
        # above (per-RUN, not per-agent) — see _record_fanout's own
        # docstring for why it's tracked separately rather than folded
        # into _record.
        self._fanouts: dict[str, dict[str, Any]] = {}
        self._broadcast: Any = None

    def set_broadcast(self, fn: Any) -> None:
        """Wire a real push channel (v13.6, item 7's own flagged SSE gap:
        "the current implementation polls a snapshot every 2s, not a
        genuine SSE event stream"). ``fn`` is ``server.events_broadcast
        .broadcast`` — the SAME real fan-out hub `/api/events` already
        uses for Freebuff/all_hands/state_change events (nothing new
        server-side, just a new real event TYPE on the existing bus).
        Optional: with no broadcaster wired, ActivityTracker behaves
        exactly as before (poll-only via /api/activity), never breaks."""
        self._broadcast = fn

    def on_event(self, entry: dict[str, Any]) -> None:
        """Observer hook — swallow everything so dispatch never breaks."""
        try:
            if entry.get("type") == "delegate_parallel_branch":
                # A branch's own target agent's status is ALREADY updated
                # correctly by the ordinary tool_use/tool_result case in
                # _record below (that nested run's own tool calls flow
                # through this SAME event_sink) — this event carries the
                # fan-out's OWN shape on top (which branch, index/total,
                # per-branch model), tracked and broadcast separately.
                run_id = self._record_fanout(entry)
                if run_id is not None and self._broadcast is not None:
                    self._broadcast_fanout(run_id)
                return
            changed = self._record(entry)
            if changed and self._broadcast is not None:
                self._broadcast_changed(changed)
        except Exception:
            pass  # an observer must never break dispatch

    def _record_fanout(self, entry: dict[str, Any]) -> str | None:
        """Phase 4: applies one delegate_parallel_branch event to
        self._fanouts. Returns the run_id touched (for the caller to
        broadcast), or None for an event with no run_id (an older-shaped
        event, or a non-delegate_parallel emitter reusing this event type
        — nothing to track without one)."""
        run_id = entry.get("run_id")
        index = entry.get("index")
        if not run_id or index is None:
            return None
        with self._lock:
            run = self._fanouts.setdefault(run_id, {"total": 0, "branches": {}})
            if entry.get("total"):
                run["total"] = entry["total"]
            run["branches"][index] = {
                "agent": entry.get("agent"),
                "model": entry.get("model"),
                "backend": entry.get("backend"),
                "local": entry.get("local"),
                "phase": entry.get("phase"),
                "task": entry.get("task"),
                "ok": entry.get("ok"),
                "error": entry.get("error"),
                "elapsed_s": entry.get("elapsed_s"),
            }
        return run_id

    def _broadcast_fanout(self, run_id: str) -> None:
        """Push the run's current branch state over the existing SSE hub
        as a new delegate_fanout event type (same hub all_hands.py's own
        "allhands" event type already shares, see set_broadcast's own
        docstring) — a genuinely new small event type, not overloading
        agent_activity's shape. Once every branch has reported a "result"
        phase, this run is over: the final broadcast still carries the
        full branch state plus finished:true (so the frontend can render
        the completed fan-out once), and the run is cleared from
        self._fanouts right after so the board never shows a stale
        finished fan-out."""
        with self._lock:
            run = self._fanouts.get(run_id)
            if run is None:
                return
            total = run["total"]
            branches = dict(run["branches"])
            finished = bool(total) and len(branches) >= total and all(
                b.get("phase") == "result" for b in branches.values()
            )
            if finished:
                del self._fanouts[run_id]
        try:
            self._broadcast(
                {
                    "type": "delegate_fanout",
                    "run_id": run_id,
                    "total": total,
                    "finished": finished,
                    "branches": branches,
                }
            )
        except Exception:
            pass  # a broken/disconnected broadcaster must never take dispatch down

    def _broadcast_changed(self, changed: set[str]) -> None:
        """Push a real, compact delta (only the agents that actually
        changed, not a full snapshot) over the existing SSE hub. Wrapped
        so a broken/disconnected broadcaster can never take dispatch
        down — same discipline as on_event's own outer try/except."""
        with self._lock:
            payload = {
                "type": "agent_activity",
                "agents": {
                    # Finding #126 (A3): how many runs this agent has live
                    # right now, so the office desk can say so.
                    name: {"status": self._status[name], "last": self._last[name],
                           "concurrent": len(self._prune_call_ids_locked(name))}
                    for name in changed
                },
            }
        try:
            self._broadcast(payload)
        except Exception:
            pass  # a broken/disconnected broadcaster must never take dispatch down

    def _agent_for(self, entry: dict[str, Any]) -> str | None:
        return self._tool_to_agent.get(entry.get("name", ""))

    def _record(self, entry: dict[str, Any]) -> set[str]:
        """Applies one event to internal state; returns the set of agent
        names whose status/last actually changed (v13.6, used to drive a
        real SSE push — see set_broadcast). Empty set means nothing
        broadcast-worthy happened (e.g. an event for an unmapped tool)."""
        etype = entry.get("type")
        changed: set[str] = set()
        with self._lock:
            if etype == "tool_use":
                agent = self._agent_for(entry)
                if agent is None:
                    return changed
                changed.add(agent)
                call_id = entry.get("call_id")
                self._status[agent] = "computing"
                self._last[agent] = {
                    "tool": entry.get("name"),
                    "args": (entry.get("raw_arguments") or "")[:400],
                    "result": "",
                    "at": datetime.now().isoformat(timespec="seconds"),
                    # Finding #073: the real per-run identity (finding #067)
                    # this "last" snapshot belongs to -- what makes the
                    # tool_result branch below able to tell a genuinely
                    # concurrent second call apart from this one, instead
                    # of silently overwriting/misattributing its result.
                    "call_id": call_id,
                }
                if call_id:
                    self._active_call_ids[agent][call_id] = time.time()
                self._feed[agent].append(
                    {
                        "type": "tool_use",
                        "tool": entry.get("name"),
                        "args": (entry.get("raw_arguments") or "")[:400],
                        "at": datetime.now().isoformat(timespec="seconds"),
                        "call_id": call_id,
                    }
                )
                self._trim(agent)
            elif etype == "tool_result":
                agent = self._agent_for(entry)
                if agent is None:
                    return changed
                changed.add(agent)
                call_id = entry.get("call_id")
                if call_id:
                    self._active_call_ids[agent][call_id] = time.time()
                last = self._last[agent]
                # Finding #073 (the real fix for the known flaw: two
                # independent delegate_task calls to the same agent running
                # concurrently used to stomp each other's shared "last"
                # entry): only attribute this result to "last" when it
                # genuinely belongs to the call currently occupying that
                # slot. A tool_result with no call_id at all (an untagged
                # emitter, kept for backward compatibility) still applies
                # unconditionally, same as before this fix. A result for a
                # call_id that has since been superseded by a newer one in
                # the slot is real, correct data -- it still reaches the
                # feed below -- just no longer misrepresented as this
                # agent's CURRENT activity.
                if last is not None and (not call_id or last.get("call_id") == call_id):
                    last["result"] = (entry.get("text") or "")[:400]
                self._feed[agent].append(
                    {
                        "type": "tool_result",
                        "tool": entry.get("name"),
                        "text": (entry.get("text") or "")[:400],
                        "at": datetime.now().isoformat(timespec="seconds"),
                        "call_id": call_id,
                    }
                )
                self._trim(agent)
            elif etype == "confirmation_requested":
                # Flag the currently-computing agent as awaiting auth.
                for agent, status in self._status.items():
                    if status == "computing":
                        self._status[agent] = "auth"
                        changed.add(agent)
                        self._feed[agent].append(
                            {
                                "type": "auth",
                                "prompt": (entry.get("prompt") or "")[:400],
                                "at": datetime.now().isoformat(timespec="seconds"),
                            }
                        )
                        break
            elif etype == "live":
                # v2.8: always-on poll loop activity. Maps the feed tool to
                # its agent and records a LIVE line — the text is the REAL
                # handler output (or an honest poll-failure error), so the
                # window shows genuine current activity, never a stub.
                agent = self._agent_for(entry)
                if agent is None:
                    return changed
                # A poll must never clobber a mid-chat computing/auth state:
                # only idle/live agents return to their always-on LIVE status.
                if self._status[agent] not in ("idle", "live"):
                    return changed
                changed.add(agent)
                self._status[agent] = "live"
                self._last[agent] = {
                    "tool": entry.get("name"),
                    "args": (entry.get("raw_arguments") or "")[:400],
                    "result": "",
                    "at": datetime.now().isoformat(timespec="seconds"),
                }
                self._feed[agent].append(
                    {
                        "type": "live",
                        "tool": entry.get("name"),
                        "text": (entry.get("text") or "")[:400],
                        "at": datetime.now().isoformat(timespec="seconds"),
                    }
                )
                self._trim(agent)
            elif etype in ("done", "error"):
                # A run terminal event returns COMPUTING/AUTH agents to idle.
                # LIVE agents keep their always-on status — their poll loop
                # is independent of chat runs (v2.8).
                for agent in self._status:
                    if self._status[agent] in ("computing", "auth"):
                        self._status[agent] = "idle"
                        changed.add(agent)
        return changed

    def _trim(self, agent: str) -> None:
        feed = self._feed[agent]
        if len(feed) > self._MAX_FEED:
            del feed[: len(feed) - self._MAX_FEED]

    #: How long a call_id counts as "still probably active" once its last
    #: real tool_use/tool_result was seen (finding #073). A heuristic, not
    #: a precise lifecycle signal -- this codebase has no reliable
    #: per-call_id "this run just finished" event today (the "done"/"error"
    #: branch above only fires for a whole top-level run, not one branch),
    #: so recency is what stands in for it. Named honestly, not claimed
    #: exact.
    _CONCURRENT_WINDOW_S = 60.0

    def _prune_call_ids_locked(self, agent: str) -> list[str]:
        """Real call_ids that have touched ``agent`` within the last
        ``_CONCURRENT_WINDOW_S`` seconds -- 0 or 1 is the normal case; 2+
        means genuinely concurrent activity on the same agent (the exact
        scenario the known flaw named: two independent delegate_task calls
        to the same agent at once). Prunes stale entries as a side effect,
        same as this codebase's other read-time-pruned stores. Caller must
        already hold ``self._lock`` (``self._lock`` is a plain, non-
        reentrant ``threading.Lock``)."""
        now = time.time()
        ids = self._active_call_ids.get(agent)
        if not ids:
            return []
        stale = [cid for cid, seen in ids.items() if now - seen > self._CONCURRENT_WINDOW_S]
        for cid in stale:
            del ids[cid]
        return list(ids)

    def concurrent_call_ids(self, agent: str) -> list[str]:
        """Public, lock-acquiring wrapper around ``_prune_call_ids_locked``
        for callers outside this class."""
        with self._lock:
            return self._prune_call_ids_locked(agent)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "agents": {
                    name: {
                        "status": self._status[name],
                        "last": self._last[name],
                        "feed": list(self._feed[name]),
                        "concurrent_call_ids": self._prune_call_ids_locked(name),
                    }
                    for name in self._status
                },
                # Phase 4: any fan-out still in flight when a client loads
                # the initial snapshot (e.g. opening ORCHESTRATION mid-run)
                # — finished runs are already gone from self._fanouts (see
                # _broadcast_fanout), so this is exactly "what's active
                # right now", the same real-state contract "agents" above
                # already has.
                "fanouts": {
                    run_id: {"total": run["total"], "branches": dict(run["branches"])}
                    for run_id, run in self._fanouts.items()
                },
            }


def _focus_routing_directive(focus_agent: str) -> str:
    """The sentence a pinned chat screen puts in front of the owner's prompt.

    Pinned means this agent's own tools, plus the shared desk, plus the two ways
    to reach a DIFFERENT agent (finding #189). Without naming the peer tools
    here, a model that follows "never another subagent's tools" to the letter
    would refuse to ask another agent even though the tool is on its list."""
    if focus_agent == "browser":
        # The Browser page's own chat: the owner has the same reach in the browser that the agent has. Naming the
        # tools stops a model from reading the shared-desk list as "display and media tools only".
        return (
            "[ROUTING DIRECTIVE] This is the Browser page. You have the FULL browser toolset and no restriction on "
            "what you may do in the browser, with the same access the owner has: browser_open, browser_snapshot "
            "(read the page), browser_extract, browser_click, browser_fill, browser_fill_form, browser_type, "
            "browser_press, browser_select, browser_submit, browser_wait, browser_back, browser_screenshot, "
            "browser_media, browser_signin, open_browser_pane and the tab tools. Read the page with browser_snapshot "
            "or browser_extract before saying you cannot see it, and use the signed-in Chrome when it is connected. "
            "Actions that send, post, pay or change an account still ask the owner first. You may also use "
            "open_file_preview, player_* and the peer tools ask_agent and list_agents."
        )
    return (
        f"[ROUTING DIRECTIVE] You may ONLY use the '{focus_agent}' subagent's tools for this, "
        "never another subagent's tools, except the shared desk tools (open_browser_pane, "
        "browser_open, open_file_preview, player_play, player_pause, player_seek, "
        "player_now_playing), which every chat screen may use to open a page, open a file, or "
        "drive the media player, and the two peer tools ask_agent and list_agents, which every "
        "chat screen may use to hand one job to a DIFFERENT agent (list_agents shows who does "
        "what; on the Claude CLI use list_agents and delegate_to_models with one task that names "
        "the agent). Never ask your own agent. If you already know the answer, answer directly; "
        "only call a tool for live/current data, something you're unsure of, or when the user "
        "explicitly asks you to look something up or take an action."
    )


class AttentionQueue:
    """v13: cross-screen "needs attention" feed.

    Real gap this closes, found live: a fabricated no-tool RESEARCH answer,
    a NOT CONFIGURED tool, or a timed-out CLI call each land quietly in one
    turn's own reply text — nothing surfaces them anywhere else, so a caveat
    on turn 4 of a scrolled-past CODE conversation is invisible unless the
    user happens to scroll back and read that exact reply carefully. This is
    a pure observer, fed from the same event_sink every chat turn already
    emits (see webui.py's ``sink()`` closure) — it NEVER affects dispatch,
    matching ActivityTracker's own established convention just above.
    In-memory only, bounded, process-lifetime — restarting the server
    clears it, same tradeoff ActivityTracker already accepts.
    """

    _MAX_ITEMS = 50

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: list[dict[str, Any]] = []
        self._next_id = 1
        self._acknowledged_screens: set[str] = set()

    def _add(self, kind: str, summary: str, screen: str, detail: str = "") -> None:
        with self._lock:
            item = {
                "id": self._next_id,
                "at": datetime.now().isoformat(timespec="seconds"),
                "kind": kind,
                "summary": summary[:400],
                "screen": screen or "HOME",
                "detail": detail[:2000],
                "dismissed": False,
            }
            self._next_id += 1
            self._items.append(item)
            if len(self._items) > self._MAX_ITEMS:
                del self._items[: len(self._items) - self._MAX_ITEMS]

    def on_event(self, entry: dict[str, Any], screen: str = "HOME") -> None:
        """Observer hook — swallow everything so a bug here can never break
        a real chat turn (Rule: an observer must never affect execution)."""
        try:
            self._record(entry, screen)
        except Exception:
            pass  # an observer must never break a real chat turn

    def _record(self, entry: dict[str, Any], screen: str) -> None:
        etype = entry.get("type")
        if etype == "tool_result":
            text = entry.get("text") or ""
            name = entry.get("name") or "tool"
            if text.startswith("NOT CONFIGURED:"):
                self._add("not_configured", f"{name}: {text[len('NOT CONFIGURED:'):].strip()}", screen, text)
            elif text.startswith("ERROR:"):
                self._add("tool_error", f"{name}: {text[len('ERROR:'):].strip()}", screen, text)
            elif "timed out" in text.lower():
                self._add("timeout", f"{name} timed out", screen, text)
        elif etype == "error":
            self._add("error", str(entry.get("message") or "an error occurred"), screen)
        elif etype == "budget_exhausted":
            self._add("budget_exhausted", str(entry.get("reason") or "tool budget exhausted"), screen)
        elif etype == "done":
            final_text = entry.get("final_text") or ""
            if "Grounded Mode was on" in final_text:
                self._add(
                    "ungrounded_answer",
                    "Answered with zero tool calls despite Grounded Mode being on",
                    screen,
                    final_text,
                )
            elif "[DOURMOUSE: plan step(s) not executed via tools" in final_text or "Not run with tools: " in final_text:
                self._add(
                    "incomplete_plan",
                    "A plan step was claimed done without ever calling its tool",
                    screen,
                    final_text,
                )

    def snapshot(self, include_dismissed: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._items)
        if not include_dismissed:
            items = [i for i in items if not i["dismissed"]]
        return list(reversed(items))  # newest first

    def dismiss(self, item_id: int, acknowledge: bool = False) -> bool:
        """Mark one item dismissed. ``acknowledge=True`` (v14, user-
        directed, 2026-09-11 — the still-open half of the Grounded Mode
        noise problem: the project-seed fix only ever covered ONE
        specific false-positive pattern) additionally teaches the
        system, for an ``ungrounded_answer`` item specifically, that
        THIS screen's zero-tool answers are fine — see
        acknowledge_grounded_noise's own docstring for the real
        mechanism this drives. A plain dismiss (acknowledge=False, the
        default, unchanged from before) only ever clears this one UI
        card; the exact same pattern fires again next turn."""
        with self._lock:
            for item in self._items:
                if item["id"] == item_id:
                    item["dismissed"] = True
                    if acknowledge and item["kind"] == "ungrounded_answer":
                        self._acknowledge_locked(item["screen"])
                    return True
        return False

    # v14 (user-directed, 2026-09-11): real, live-observed gap — the
    # project-chat seed's own [GROUNDED MODE EXEMPT] marker fixes ONE
    # specific pattern (a project meta-question answered from its own
    # seed), but Grounded Mode has no general way to learn "this screen
    # genuinely doesn't need a tool for this kind of question" — every
    # OTHER correct zero-tool answer gets re-flagged every single turn,
    # forever, with DISMISS only ever clearing that one card. In-memory,
    # process-lifetime (same tradeoff this whole class already accepts
    # for its own item list) — a real acknowledgment, not a fabricated
    # "smart" heuristic guessing when a tool was actually needed.
    def _acknowledge_locked(self, screen: str) -> None:
        self._acknowledged_screens.add(screen or "HOME")

    def acknowledge_grounded_noise(self, screen: str) -> None:
        """Directly teach the system a screen's zero-tool answers are
        fine, independent of dismissing any specific item — used by
        /api/attention/acknowledge-screen for a screen with no current
        attention card to dismiss (e.g. acknowledging ahead of time)."""
        with self._lock:
            self._acknowledge_locked(screen)

    def is_grounded_noise_acknowledged(self, screen: str) -> bool:
        with self._lock:
            return (screen or "HOME") in self._acknowledged_screens

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


class _SSEStream:
    """Wraps a response for Server-Sent-Events writes (thread-safe)."""

    def __init__(self, wfile) -> None:
        self._wfile = wfile
        self._lock = threading.Lock()
        # v13.5 "stop/directive bug" fix: this used to be a bare `pass` —
        # a real fact (the client's socket is gone, which is exactly what
        # STOP's ctrl.abort() produces) was detected and then silently
        # thrown away, so the dispatch loop upstream had no way to learn
        # the user had cancelled and kept running to completion regardless
        # (see dispatch.run_dispatch_messages' should_stop docstring for
        # the full diagnosis). Now recorded so should_stop() below can
        # answer honestly.
        self.client_gone = False

    def emit(self, payload: dict[str, Any]) -> None:
        data = json.dumps(payload, default=str)
        with self._lock:
            try:
                self._wfile.write(f"data: {data}\n\n".encode("utf-8"))
                self._wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                self.client_gone = True  # client went away; loop continues harmlessly,
                # but should_stop() can now see it and end the dispatch run early

    #: Events waiting for one slow /api/events client. A client that stops reading (a
    #: sleeping laptop, a hidden window, a hung renderer) must never hold up the agent
    #: thread that produced the event (stress finding ST-1, 2026-10-27: one non-reading
    #: client blocked a broadcast for the whole 60 s socket timeout, then stayed
    #: registered so every later event stalled again). Past this many waiting events the
    #: newest are dropped for that client only.
    _OUTBOX_CAP = 1000

    def offer(self, payload: dict[str, Any]) -> bool:
        """Queue one event for this client without ever blocking the caller. A writer
        thread (started on first use) does the actual socket write, so only that thread
        waits on a slow client. False when the event was dropped (queue full, or the
        client is gone)."""
        if self.client_gone:
            return False
        outbox = getattr(self, "_outbox", None)
        if outbox is None:
            with self._lock:
                outbox = getattr(self, "_outbox", None)
                if outbox is None:
                    self._outbox = outbox = queue.Queue(maxsize=self._OUTBOX_CAP)
                    self.dropped = 0
                    threading.Thread(target=self._pump, args=(outbox,), name="sse-pump", daemon=True).start()
        try:
            outbox.put_nowait(payload)
            return True
        except queue.Full:
            self.dropped = getattr(self, "dropped", 0) + 1
            return False

    def _pump(self, outbox: "queue.Queue[Any]") -> None:
        while True:
            item = outbox.get()
            if item is None:  # close() sentinel
                return
            try:
                self.emit(item)
            except OSError:  # includes the socket timeout of a client that stopped reading
                self.client_gone = True
            if self.client_gone:
                return

    def close(self) -> None:
        """Stop the writer thread (the handler calls this when the client is unregistered)."""
        self.client_gone = True
        outbox = getattr(self, "_outbox", None)
        if outbox is not None:
            try:
                outbox.put_nowait(None)
            except queue.Full:
                pass

    def ping(self) -> bool:
        """Write an SSE comment so the connection is never idle. False when
        the client is gone (the write failed), True otherwise."""
        with self._lock:
            try:
                self._wfile.write(b": ping\n\n")
                self._wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                self.client_gone = True
                return False
        return True

    def should_stop(self) -> bool:
        """The real cancellation predicate threaded into
        dispatch.run_dispatch_messages — see this class's own client_gone
        comment and that function's should_stop docstring paragraph."""
        return self.client_gone


def _connection_alive(conn: Any) -> bool:
    """False once the peer has closed this connection. A zero-timeout peek: nothing is read from
    the stream, and an open idle socket (no data waiting) is alive."""
    try:
        readable, _, _ = select.select([conn], [], [], 0)
        if not readable:
            return True
        return bool(conn.recv(1, socket.MSG_PEEK))  # b"" means the peer closed
    except (OSError, ValueError):
        return False


#: How often an idle /api/events stream is pinged. Must stay well under
#: _Handler.timeout so the socket is never idle long enough to be dropped.
_SSE_KEEPALIVE_SECONDS = 15.0

#: COMMAND CENTER (finding #186): the one currently-live events_hub, set by
#: run_server right after it creates one. dispatch.py's _emit_event reads
#: this through a lazy import (dispatch.py must never import webui.py at
#: module level -- webui.py already imports dispatch.py) to fan every real
#: dispatch event -- thinking_delta included, not just status -- out to
#: EVERY connected /api/events client as a new "agent_trace" event, tagged
#: with the real agent and call_id _emit_event already attaches. This is
#: additive and independent of ActivityTracker (status only) and of the
#: per-request SSE stream (only reaches the ONE browser tab that started
#: that turn): a background goal, routine, or a chat on a tab nobody is
#: watching becomes visible here too, which neither of those could do. A
#: raising or missing hub is a no-op (same "a pure observer must never
#: break dispatch" rule _emit_event's own docstring already states), and
#: this module attribute is always read fresh, never cached, so a test's
#: hermetic run_server() (which never touches this at all) is unaffected.
_LIVE_EVENTS_HUB: Any = None


class _SSEBroadcast:
    """Fan-out hub for server-push events (v5.9 Freebuff live activity).

    The HUD keeps a long-lived GET /api/events connection; anything the
    watcher (or other background sources) emit is written to EVERY
    connected stream. Register/unregister are cheap and thread-safe, and a
    dead client is dropped on its next failed write.
    """

    def __init__(self) -> None:
        self._clients: list[_SSEStream] = []
        self._lock = threading.Lock()

    def register(self, stream: _SSEStream) -> None:
        with self._lock:
            self._clients.append(stream)

    def unregister(self, stream: _SSEStream) -> None:
        with self._lock:
            try:
                self._clients.remove(stream)
            except ValueError:
                pass

    def broadcast(self, payload: dict[str, Any]) -> None:
        with self._lock:
            clients = list(self._clients)
        # emit() swallows write errors internally; clients that went away
        # are dropped when their handler's finally unregisters them.
        for c in clients:
            offer = getattr(c, "offer", None)
            if offer is not None:
                offer(payload)  # never blocks the producing (agent) thread, see _SSEStream.offer
            else:
                c.emit(payload)
        dead = [c for c in clients if getattr(c, "client_gone", False)]
        if dead:  # a client whose writer gave up (timeout or broken pipe) leaves the hub now
            with self._lock:
                self._clients = [c for c in self._clients if c not in dead]


def _security_posture(
    findings: list[dict[str, Any]], result: Any, downloads: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """Finding #110: the dashboard's posture by area, from the sentry's last
    scan; the monitoring area uses the latest saved report's indicators, and
    is UNKNOWN until a report has been made."""
    from dourmouse.security import report as _report

    latest = _report.latest_saved()
    monitoring = latest.get("monitoring") if latest else None
    # T-8: downloads are assessed as they arrive, not by the scan, so the area
    # is "checked" once any download has been assessed (the full report does the same).
    available = {**result.telemetry_available, "downloads_assessed": bool(downloads)}
    return _report.posture(findings, available, monitoring)


def _resolve_server_config(config: Any | None) -> Any | None:
    """v3.1: the real serving paths (serve_forever, desktop.launch) call
    run_server with config=None, which would leave server.config None and
    silently disable per-agent models (DOURMOUSE_MODEL_<AGENT>) for focus_agent
    routes and the roster UI. Resolve the config here so the feature works
    in production. v4.0: uses the unified ``load_llm_config()`` resolver, so
    the default deployment is Ollama (local) whenever it answers, with an
    honest NVIDIA fallback. A missing key is honestly left as None (chat
    still fails loudly per-call) — never a silent stub."""
    if config is not None:
        return config
    try:
        return load_llm_config_with_fallback()
    except ValueError:
        return None


def _backend_label(config: Any | None) -> str:
    """The active backend name for the UI (v4.0): 'ollama' | 'omniroute' |
    'nvidia'.

    Deterministic (Rule 2.8): Ollama/OmniRoute config objects carry keyless
    markers (empty api_key + localhost base) — resolved by type, never a
    guess. Returns 'default' honestly when no config is attached (tests).
    """
    if config is None:
        return "default"
    if isinstance(config, OllamaConfig):
        return "ollama"
    if isinstance(config, OmniRouteConfig):
        return "omniroute"
    return "nvidia"


def _system_telemetry() -> dict:
    """Real host telemetry for the HUD header + metrics micro-bars.

    Rule 2.2: real numbers or an honest ``unavailable`` — never simulated.
    ``psutil`` is a project dependency (report.py uses it); if it is missing
    for any reason the HUD shows "—" instead of fabricated values.
    """
    try:
        import os
        import platform

        import psutil  # type: ignore[import-not-found]
        mem = psutil.virtual_memory()
        return {
            "host": platform.node(),
            "mem_used_gb": round(mem.used / (1024 ** 3), 2),
            "mem_total_gb": round(mem.total / (1024 ** 3), 2),
            "mem_pct": round(mem.percent, 1),
            "cpu_pct": round(psutil.cpu_percent(interval=0.1), 1),
            # os.getloadavg() is Unix-only; on Windows it raises AttributeError
            # and took the WHOLE telemetry payload down with it — host, memory
            # and CPU were all discarded over one optional field. Load average
            # is simply absent there rather than fatal.
            **(
                {"load": [round(x, 2) for x in os.getloadavg()]}
                if hasattr(os, "getloadavg")
                else {}
            ),
            "at": datetime.now().isoformat(timespec="seconds"),
        }
    except Exception as exc:  # honest degradation (Rule 2.2)
        return {"unavailable": True, "detail": f"{type(exc).__name__}: {exc}"}


def _effective_model(config: Any | None, agent: str) -> str:
    """v3.1: the NVIDIA model a subagent runs on, for the roster/agent UI.

    Deterministic (Rule 2.8): resolved from the loaded config's per-agent
    map, else the default model, else an honest 'default' label when no
    config is attached (tests). Never fabricated.
    """
    if config is not None and hasattr(config, "model_for_agent"):
        return config.model_for_agent(agent)
    return "default"


# --------------------------------------------------------------------------- #
# world-monitor-expansion (UX pass item 5) — server-side warm cache for
# COMMS (Gmail inbox listing) and WORLD (world_pulse), refreshed on a
# background interval so the UI reads a warm cache instantly instead of
# paying a live IMAP/feed round trip on every screen open. Mirrors
# the (since retired, #113) compute-node health warmer: module-level
# lock + Event + Thread, an idempotent start_*(), a stop_*() that joins,
# a loop that swallows every exception (a warmer crash must never take
# the app down) and refreshes at TTL/2 (a full window of margin before
# the cache would otherwise go stale) via Event.wait() so a stop is
# honoured immediately instead of after a full interval.
# --------------------------------------------------------------------------- #

def _world_pulse_ttl() -> float:
    """Same env var + default as world_pulse.py's own (private) _ttl() —
    duplicated rather than imported so this stays a read of world_pulse's
    PUBLIC contract (its TTL is documented, stable env-var behavior) and
    never reaches into its internals."""
    try:
        return float(os.environ.get("DOURMOUSE_WORLD_PULSE_TTL", "120"))
    except ValueError:
        return 120.0


_world_pulse_warmer_thread: threading.Thread | None = None
_world_pulse_warmer_stop = threading.Event()
_world_pulse_warmer_lock = threading.Lock()


def start_world_pulse_warmer() -> bool:
    """Background thread that keeps world_pulse's own cache warm.

    world_pulse.world_pulse_snapshot() already caches (default 120s TTL,
    DOURMOUSE_WORLD_PULSE_TTL) — see its module docstring's own real
    rate-limit awareness (Yahoo 429s, ECB's keyless/unthrottled endpoint,
    etc.) for why that TTL exists — but until now that cache only ever
    refreshed lazily, on whichever request happened to arrive after it
    went stale, so THAT request paid the full multi-source fetch cost
    (world_pulse.py's own ThreadPoolExecutor across every configured
    source). This warmer proactively refreshes at TTL/2 = 60s by default
    so the WORLD screen and /api/worldmap always read an already-warm
    cache — 60s is a real, deliberate choice: it stays well inside
    world_pulse's own 120s TTL window (never lets the cache actually go
    stale between passes, the same margin start_health_warmer() uses),
    while not re-hitting every upstream feed source more often than the
    120s TTL was already judged safe for (Yahoo's documented rate limits
    among them) — the interval tracks whatever DOURMOUSE_WORLD_PULSE_TTL
    is set to, not a second, independently-drifting constant.

    Idempotent; returns True if a thread is running when it returns.
    Opt out with DOURMOUSE_WORLD_PULSE_WARMER=0.
    """
    if os.environ.get("DOURMOUSE_WORLD_PULSE_WARMER", "1").strip().lower() in (
        "0", "false", "no", "off",
    ):
        return False
    global _world_pulse_warmer_thread
    with _world_pulse_warmer_lock:
        if _world_pulse_warmer_thread is not None and _world_pulse_warmer_thread.is_alive():
            return True
        _world_pulse_warmer_stop.clear()

        def _loop() -> None:
            from dourmouse.world_pulse import world_pulse_snapshot

            while not _world_pulse_warmer_stop.is_set():
                try:
                    world_pulse_snapshot(force=True)
                except Exception:  # noqa: BLE001,S110 - a warmer must never crash the app
                    pass
                _world_pulse_warmer_stop.wait(max(_world_pulse_ttl() / 2.0, 1.0))

        _world_pulse_warmer_thread = threading.Thread(
            target=_loop, name="dourmouse-world-pulse-warmer", daemon=True
        )
        _world_pulse_warmer_thread.start()
        return True


def stop_world_pulse_warmer(timeout: float = 2.0) -> None:
    global _world_pulse_warmer_thread
    _world_pulse_warmer_stop.set()
    with _world_pulse_warmer_lock:
        thread = _world_pulse_warmer_thread
        _world_pulse_warmer_thread = None
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)


def _gmail_inbox_ttl() -> float:
    try:
        return float(os.environ.get("DOURMOUSE_GMAIL_INBOX_TTL", "180"))
    except ValueError:
        return 180.0


def _gmail_inbox_max_results() -> int:
    try:
        return int(os.environ.get("DOURMOUSE_GMAIL_INBOX_MAX", "25"))
    except ValueError:
        return 25


#: The warm cache itself — one entry, the "" query "recent inbox" view
#: /api/gmail/search's own handler already special-cases (see google_
#: services.gmail_search's own "empty query browses the most recent
#: messages" docstring). A REAL user search (any non-empty q) always
#: bypasses this cache entirely and hits Gmail live — caching an
#: arbitrary search query would be a much bigger, riskier feature
#: (unbounded cache growth, staleness on a query someone expects fresh
#: results from) that item 5 never asked for; only the listing COMMS
#: shows on open needs to feel instant.
_gmail_inbox_cache_lock = threading.Lock()
_gmail_inbox_cache: dict[str, Any] = {"at": 0.0, "max_results": None, "payload": None}


def _fetch_gmail_inbox_payload(max_results: int) -> dict[str, Any]:
    """The real (uncached) "" query listing, shaped exactly like
    /api/gmail/search's own JSON contract below. Never raises — every
    failure (NOT CONFIGURED, IMAP down, ...) is gmail_search's own honest
    text, reported through the same {"ok": False, "error": ...} shape the
    live endpoint already uses."""
    from dourmouse.google_services import gmail_search

    try:
        raw = gmail_search("", max_results)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    rows = []
    for line in raw.splitlines():
        m = re.match(r"^- \[(.*?)\] from (.*?) \| (.*?) \(uid (.+)\)$", line)
        if m:
            rows.append({
                "date": m.group(1), "from": m.group(2),
                "subject": m.group(3), "id": m.group(4),
            })
    return {"ok": True, "rows": rows, "raw": raw if not rows else None}


def _gmail_inbox_cache_get(max_results: int) -> dict[str, Any] | None:
    """The warm cache's payload if present, fresh, and for the SAME
    max_results the caller actually wants — else None. Never fetches: a
    None here means the caller is on a genuine cold start (nothing has
    warmed this yet) and must do its own one-off live fetch."""
    now = time.monotonic()
    with _gmail_inbox_cache_lock:
        c = _gmail_inbox_cache
        if (
            c["payload"] is not None
            and c["max_results"] == max_results
            and (now - c["at"]) < _gmail_inbox_ttl()
        ):
            return c["payload"]
    return None


def _gmail_inbox_cache_refresh(max_results: int) -> dict[str, Any]:
    """Always does the real (uncached) fetch and stores the result as the
    new warm-cache entry. Called by the warmer loop on its interval, and
    also by a request that hit a genuine cold start (see the endpoint
    below) so that ONE unlucky first request still gets a real answer
    instead of an empty cache forever."""
    payload = _fetch_gmail_inbox_payload(max_results)
    with _gmail_inbox_cache_lock:
        _gmail_inbox_cache["at"] = time.monotonic()
        _gmail_inbox_cache["max_results"] = max_results
        _gmail_inbox_cache["payload"] = payload
    return payload


_gmail_warmer_thread: threading.Thread | None = None
_gmail_warmer_stop = threading.Event()
_gmail_warmer_lock = threading.Lock()


def start_gmail_inbox_warmer() -> bool:
    """Background thread that keeps the COMMS "recent inbox" listing warm.

    gmail_search() has no cache of its own — every call opens a fresh
    IMAP connection and logs in (see google_services._imap()), which is
    real per-call cost AND the kind of frequent-login pattern mail
    providers rate-limit/flag if hammered. 180s (DOURMOUSE_GMAIL_INBOX_TTL)
    is the deliberate choice here: an inbox listing is far less time-
    critical than world_pulse's hazard data (a new email landing 1-2
    minutes before the cache catches up is a non-event, unlike a storm
    / conflict update), so the interval leans toward fewer IMAP logins
    rather than toward freshness — refreshed at half that (90s), the
    same TTL/2 margin convention as every other warmer here, so a request
    is never the one that hits an expired entry and pays the live cost.

    A REAL search (any non-empty query) is never affected by this warmer
    or its cache — see _gmail_inbox_cache's own docstring.

    Idempotent; returns True if a thread is running when it returns.
    Opt out with DOURMOUSE_GMAIL_WARMER=0 — also silently a no-op when
    Gmail itself isn't configured (gmail_configured() checks the address
    + app password are set), so a fresh install with no mail account
    connected never opens a socket or logs a spurious failure.
    """
    if os.environ.get("DOURMOUSE_GMAIL_WARMER", "1").strip().lower() in (
        "0", "false", "no", "off",
    ):
        return False
    from dourmouse.google_services import gmail_configured

    if not gmail_configured():
        return False
    global _gmail_warmer_thread
    with _gmail_warmer_lock:
        if _gmail_warmer_thread is not None and _gmail_warmer_thread.is_alive():
            return True
        _gmail_warmer_stop.clear()

        def _loop() -> None:
            while not _gmail_warmer_stop.is_set():
                try:
                    _gmail_inbox_cache_refresh(_gmail_inbox_max_results())
                except Exception:  # noqa: BLE001,S110 - a warmer must never crash the app
                    pass
                _gmail_warmer_stop.wait(max(_gmail_inbox_ttl() / 2.0, 1.0))

        _gmail_warmer_thread = threading.Thread(
            target=_loop, name="dourmouse-gmail-inbox-warmer", daemon=True
        )
        _gmail_warmer_thread.start()
        return True


def stop_gmail_inbox_warmer(timeout: float = 2.0) -> None:
    global _gmail_warmer_thread
    _gmail_warmer_stop.set()
    with _gmail_warmer_lock:
        thread = _gmail_warmer_thread
        _gmail_warmer_thread = None
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)


def build_roster_payload(
    registry: DispatchRegistry, config: Any | None = None
) -> dict[str, Any]:
    subagents = []
    for subagent in sorted(registry.all_subagents(), key=lambda s: s.name):
        tools = []
        for tool in subagent.tools:
            tools.append(
                {
                    "name": tool.name,
                    "permission": tool.permission.value,
                    "description": tool.description.split(".")[0][:120],
                }
            )
        subagents.append(
            {
                "name": subagent.name,
                "domain": subagent.domain,
                "description": subagent.description,
                "model": _effective_model(config, subagent.name),
                "tools": tools,
            }
        )
    return {"subagents": subagents}


def build_link_topology(registry: DispatchRegistry) -> dict[str, Any]:
    """Neural-link topology for the Agent Map (v2.3).

    Nodes are every subagent; edges are the REAL relationships the engine
    supports:

    - ``delegate``: the orchestrator can spawn a nested run on every agent
      (self-dispatch, depth/budget bounded) — the dispatch paths.
    - ``memory``: the memory subagent is the shared-truth hub every agent can
      read/write (Both domain) — the neural "links".
    - ``peer``: agents in the same domain cluster (General / Live) form a
      working group.

    Deterministic (Rule 2.8) — pure registry structure, no LLM judgment.
    """
    agents = sorted(registry.all_subagents(), key=lambda s: s.name)
    names = [a.name for a in agents]
    nodes = [
        {
            "name": a.name,
            "domain": a.domain,
            "description": a.description,
            "tool_count": len(a.tools),
        }
        for a in agents
    ]
    edges: list[dict[str, str]] = []
    for name in names:
        if name == "orchestrator":
            continue
        edges.append({"source": "orchestrator", "target": name, "kind": "delegate"})
    for name in names:
        if name in ("memory", "orchestrator"):
            continue
        edges.append({"source": "memory", "target": name, "kind": "memory"})
    # Peer edges within the same domain cluster (undirected: one row each).
    by_domain: dict[str, list[str]] = {}
    for a in agents:
        by_domain.setdefault(a.domain, []).append(a.name)
    for _domain, group in by_domain.items():
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                if group[j] != "orchestrator":
                    edges.append({"source": group[i], "target": group[j], "kind": "peer"})
    return {"nodes": nodes, "edges": edges}


_SETUP_STATUS_CACHE_ENV = "DOURMOUSE_SETUP_CACHE_TTL"
_SETUP_STATUS_DEFAULT_TTL = 20.0  # seconds
_setup_status_cache: dict[str, Any] = {"server": None, "at": 0.0, "result": None}
_setup_status_cache_lock = threading.Lock()


def _setup_status_cache_ttl() -> float:
    try:
        return float(os.environ.get(_SETUP_STATUS_CACHE_ENV, str(_SETUP_STATUS_DEFAULT_TTL)))
    except ValueError:
        return _SETUP_STATUS_DEFAULT_TTL


def build_setup_status(server) -> dict[str, Any]:
    """v13.5 (live-diagnosed, real bug — "it didn't load properly in
    preview"): a real GET /api/setup on this exact machine measured
    15.4s. build_setup_status() (the uncached implementation below) makes
    several real, synchronous network/subprocess probes with no caching
    of its own — the compute-node health probe (a LAN probe then; retired
    in #113), `claude --version`
    (subprocess, up to a real 10s timeout), and a macOS Keychain lookup
    (subprocess, up to 5s). Each individual probe already has its own
    documented, deliberately-short timeout (world_pulse_status's own
    docstring already fixed the identical class of bug for ITS probe,
    calling this exact endpoint "a panel whose entire purpose is a quick
    capability checklist") — but nothing wrapped the WHOLE function, so
    every poll paid the full cold cost again regardless.

    Cached here by (server identity, time) — NOT a bare time-only cache:
    keying on server identity too means two DIFFERENT server objects (as
    every test in this suite constructs, e.g. test_atlas_cli.py's own
    direct call) never share a stale result, while the ONE real
    long-lived server this endpoint actually serves in production gets
    real caching across repeated polls. Default TTL 20s
    (DOURMOUSE_SETUP_CACHE_TTL to override) — the checklist doesn't
    change meaningfully faster than that in practice.

    v14 (found live via this session's own test suite, real bug): keyed
    on the raw ``id(server)`` integer, this cache slot is vulnerable to
    CPython's own id-reuse guarantee — id() is only unique among objects
    ALIVE at the same time, and once a short-lived server (e.g. a test's
    own throwaway fixture) is garbage collected, a later, completely
    different server object can be allocated at that exact same address
    and get served the first one's STALE result, the cache having no way
    to tell them apart. Reproduced directly: two back-to-back tests each
    building their own tiny server namespace, the second silently
    inheriting the first's cached value once the first went out of scope.
    Fixed by holding a real reference to the server object itself (``is``
    identity, not a raw address) — the cache slot keeping the OLD server
    alive is exactly what prevents Python from ever reusing its address
    for a new one while a cache entry for it could still be live.
    """
    ttl = _setup_status_cache_ttl()
    now = time.monotonic()
    with _setup_status_cache_lock:
        if (
            _setup_status_cache["server"] is server
            and (now - _setup_status_cache["at"]) < ttl
        ):
            return _setup_status_cache["result"]
    result = _build_setup_status_uncached(server)
    with _setup_status_cache_lock:
        _setup_status_cache.update(server=server, at=now, result=result)
    return result


def _build_setup_status_uncached(server) -> dict[str, Any]:
    """The real, honest capability checklist for the SETUP panel (Rule
    2.2) — every entry reports configured True/False + a one-line fix,
    never fabricates a capability. See build_setup_status() above for the
    caching wrapper (and the real 15.4s-load bug it fixes) around this.
    """
    import os

    items: dict[str, dict[str, Any]] = {}
    cfg = getattr(server, "config", None)
    items["llm_backend"] = {
        "configured": cfg is not None,
        "detail": (
            f"{_backend_label(cfg)} · {cfg.model}"
            if cfg is not None
            else "no backend config"
        ),
        "hint": "DOURMOUSE_LLM_BACKEND=ollama|omniroute|nvidia in .env",
    }
    # Finding #113: compute runs on this Mac; the Dell node is retired.
    from dourmouse.compute_local import compute_status

    items["compute"] = {"configured": True, "detail": compute_status()["detail"], "hint": ""}
    # v5.27: the SELF-HOSTED world monitor (World Pulse).
    try:
        from dourmouse.world_pulse import world_pulse_status

        wp = world_pulse_status()
        items["world_pulse"] = {
            "configured": wp.get("configured", False),
            "detail": (
                f"{wp.get('sources_up', 0)}/{wp.get('sources_total', 0)} sources · "
                f"pulse {wp.get('pulse_score')} {wp.get('pulse_label')}"
                if wp.get("online")
                else "all sources offline"
            ),
            "hint": "self-hosted keyless monitor — no key needed",
        }
    except Exception:  # noqa: BLE001 -- a broken import never blocks setup
        items["world_pulse"] = {
            "configured": False,
            "detail": "world_pulse module unavailable",
            "hint": "",
        }
    try:
        from dourmouse.voice import voice_status

        vs = voice_status()
        items["voice"] = {
            "configured": bool(vs.get("enabled")),
            "detail": vs.get("stt", "") + " / " + vs.get("tts", ""),
            "hint": "DOURMOUSE_VOICE=1 (+ whisper/piper models)",
        }
    except Exception:  # noqa: BLE001 -- a broken voice import never blocks setup
        items["voice"] = {"configured": False, "detail": "voice module error", "hint": ""}
    items["codex"] = {
        "configured": bool(os.environ.get("CODEX_API_KEY") or os.environ.get("OPENAI_API_KEY")),
        "detail": "key " + ("present" if os.environ.get("CODEX_API_KEY") or os.environ.get("OPENAI_API_KEY") else "MISSING"),
        "hint": "CODEX_API_KEY in .env",
    }
    items["deepseek"] = {
        "configured": bool(
            os.environ.get("FREEBUFF_DEEPSEEK_API_KEY")
            or os.environ.get("DEEPSEEK_API_KEY")
            # v5.1: no DeepSeek key needed — NVIDIA NIM hosts DeepSeek
            # models, so the user's NVIDIA_API_KEY powers this backend too.
            or os.environ.get("NVIDIA_API_KEY")
        ),
        "detail": "key " + (
            "present"
            if os.environ.get("FREEBUFF_DEEPSEEK_API_KEY")
            or os.environ.get("DEEPSEEK_API_KEY")
            or os.environ.get("NVIDIA_API_KEY")
            else "MISSING"
        ),
        "hint": "DEEPSEEK_API_KEY / FREEBUFF_DEEPSEEK_API_KEY, or reuse NVIDIA_API_KEY",
    }
    try:
        from dourmouse.general_roster import _find_claude_cli

        cli = _find_claude_cli()
        items["claude"] = {
            "configured": cli is not None,
            "detail": f"CLI: {cli}" if cli else "claude CLI not on PATH",
            "hint": "npm i -g @anthropic-ai/claude-code",
        }
    except Exception:  # noqa: BLE001
        items["claude"] = {"configured": False, "detail": "check error", "hint": ""}
    try:
        # v5.3: the Codex CLI (ChatGPT login) and Freebuff Desktop status.
        from dourmouse.connections import check_connections

        conn = check_connections()
        items["codex_cli"] = {
            "configured": conn["codex"]["ok"],
            "detail": conn["codex"]["detail"],
            "hint": conn["codex"]["hint"],
        }
        items["freebuff"] = {
            "configured": conn["freebuff"]["ok"],
            "detail": conn["freebuff"]["detail"],
            "hint": conn["freebuff"]["hint"],
        }
        # v5.4: the ATLAS bridge row (repo + venv present and usable).
        items["atlas"] = {
            "configured": conn["atlas"]["ok"],
            "detail": conn["atlas"]["detail"],
            "hint": conn["atlas"]["hint"],
        }
    except Exception:  # noqa: BLE001 -- a broken probe never kills setup
        items["codex_cli"] = {"configured": False, "detail": "check error", "hint": ""}
        items["freebuff"] = {"configured": False, "detail": "check error", "hint": ""}
        items["atlas"] = {"configured": False, "detail": "check error", "hint": ""}
    try:
        from dourmouse.google_services import gmail_configured
        from dourmouse.google_services import status as gmail_status

        items["gmail"] = {
            "configured": gmail_configured(),
            "detail": gmail_status()["detail"],
            "hint": gmail_status()["hint"],
        }
    except Exception:  # noqa: BLE001
        items["gmail"] = {"configured": False, "detail": "google module error", "hint": ""}
    try:
        from dourmouse.spotify_services import status as spotify_status

        sst = spotify_status()
        items["spotify"] = {
            "configured": bool(sst.get("linked")),
            "detail": sst.get("detail", "not linked"),
            "hint": sst.get("hint", "developer.spotify.com -> Client ID + spotify_login"),
        }
    except Exception:  # noqa: BLE001
        items["spotify"] = {"configured": False, "detail": "spotify module error", "hint": ""}
    items["upload"] = {
        "configured": True,
        "detail": str(_uploads_root()),
        "hint": "drop files in the HUD",
    }
    mem = getattr(server, "memory", None)
    mem_ok = mem is not None and learn_enabled()
    mem_count = 0
    mem_slow = False
    if mem_ok:
        # v13.5 (live-diagnosed, real bug): mem.count() is fast for a local
        # MemoryStore but a REAL, un-cached network call for a
        # RemoteMemoryStore (a real remote RAG host, up to its own 15s
        # timeout — memory_store.py's own default) — measured live at
        # 15.6s on the very first /api/setup poll after a fresh start,
        # exactly the "SETUP panel whose entire purpose is a quick
        # checklist" problem world_pulse_status's own docstring already
        # names for a different probe. build_setup_status's own cache
        # above fixes every poll AFTER the first; this bounds the first
        # one too — a real background thread with a short real wait
        # (2s), falling back to an honest "checking…" instead of blocking
        # the whole request on the store's full internal timeout. The
        # count still gets the real remote answer eventually (the thread
        # keeps running even after this function gives up waiting on it);
        # this just stops one slow remote host from making the FIRST
        # setup-panel view of a session look hung.
        result: dict[str, Any] = {}

        def _count_in_background() -> None:
            try:
                result["count"] = mem.count()
            except Exception as exc:  # noqa: BLE001 -- a broken store must not kill setup
                result["error"] = exc

        t = threading.Thread(target=_count_in_background, daemon=True)
        t.start()
        t.join(timeout=2.0)
        if "count" in result:
            mem_count = result["count"]
        else:
            mem_slow = True  # either still running, or it raised -- either way, no real number yet
    items["memory"] = {
        "configured": mem_ok,
        "detail": ("checking… (remote store slow to answer)" if mem_slow else f"{mem_count} facts") if mem_ok else "off",
        "hint": "DOURMOUSE_LEARN=1 + FTS5 store",
    }
    if cfg is not None and hasattr(cfg, "model_for_agent"):
        items["orchestrator_model"] = {
            "configured": True,
            "detail": cfg.model_for_agent("orchestrator"),
            "hint": "ollama pull <that model> on a fresh device",
        }
    items["live"] = {
        "configured": getattr(server, "live_runtime", None) is not None,
        "detail": "poll loops running" if getattr(server, "live_runtime", None) else "off",
        "hint": "DOURMOUSE_LIVE=1",
    }
    return {"items": items}


def _bootstrap_neuro() -> None:
    """v5.6: background bootstrap of the neural orchestrator.

    Replays workspace/sessions/*.jsonl into experiences and auto-retrains
    when enough exist. Runs in a daemon thread at serve time; a raising
    store must never affect serving.
    """
    try:
        from dourmouse.orch_net import bootstrap_from_sessions

        bootstrap_from_sessions()
    except Exception:  # noqa: BLE001
        pass


def _safe_asset_path(rel: str) -> Path | None:
    target = (_UI_DIR / rel).resolve()
    try:
        target.relative_to(_UI_DIR.resolve())
    except ValueError:
        return None
    return target if target.is_file() else None


def _phone_user(headers: Any, method: str, path: str) -> str | None:
    from dourmouse.phone import access as phone_access

    return phone_access.user_label(headers, method, path)


_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]", "0.0.0.0"})  # noqa: S104 - a comparison set, not a bind call
# Host-header validation before any value is rendered into the pairing page:
# hostname / IPv4 / bracketed IPv6 only — rejects header-injection outright.

def _phone_recorder(tab_id: str, prompt: str, via: str):
    """For a chat turn on an iPhone tab, keep the words, the reply and the approvals asked so the laptop can show them.

    Returns a function fed every event of the turn. For any other tab it does nothing. It never raises: a failure
    to write the history must not break the chat.
    """
    from dourmouse.phone import transcript

    device = transcript.device_of_tab(tab_id)
    if not device:
        return lambda _entry: None
    try:
        text, target = transcript.split_hint(prompt)
        transcript.add(device, "me", text, via=via, target=target)
        state = {"id": "", "text": "", "last": 0.0}
    except Exception:  # noqa: BLE001
        return lambda _entry: None

    def record(entry: dict[str, Any]) -> None:
        try:
            kind = entry.get("type")
            if kind == "confirmation_requested":
                transcript.add(device, "approval", str(entry.get("prompt") or "Dourmouse wants to do something."),
                               via="Mac", risk=str(entry.get("risk") or ""), approval=str(entry.get("id") or "")[:64])
            elif kind in ("assistant_delta", "assistant_text", "done"):
                if kind == "assistant_delta":
                    state["text"] += str(entry.get("text") or "")
                elif kind == "assistant_text":
                    state["text"] = str(entry.get("text") or "")
                elif not state["text"]:
                    state["text"] = str(entry.get("final_text") or "")
                if not state["text"]:
                    return
                if not state["id"]:
                    state["id"] = transcript.add(device, "ai", state["text"], via="Mac", live=True)
                    state["last"] = time.monotonic()
                elif kind != "assistant_delta" or time.monotonic() - state["last"] > 0.7:
                    transcript.update(device, state["id"], state["text"], live=kind == "assistant_delta")
                    state["last"] = time.monotonic()
        except Exception:  # noqa: BLE001 - history is a convenience, never a reason to fail a turn
            pass

    return record

_SAFE_HOST_RE = re.compile(r"^(?:[A-Za-z0-9._-]+|\[[0-9A-Fa-f:]+\])$")

#: Abandoned Google OAuth flows (user started login, never completed consent)
#: are pruned after this long — one dict entry per attempt, never a leak.
_OAUTH_PENDING_TTL_SECONDS = 600.0


#: FW A-20: the server-minted secret that binds a system-browser sign-in to
#: the browser that started it.
_CLAIM_COOKIE = "dourmouse_claim"

#: Binds an in-app (non-bridge) Google sign-in to the browser that started it,
#: so a callback finished in a different browser cannot sign it in. Lax, not
#: Strict: Google's redirect back is a cross-site top-level navigation.
_OAUTH_BIND_COOKIE = "dourmouse_oauth_bind"


def _cookie_from(header: str, name: str) -> str:
    """The value of one cookie from a Cookie header, or ''."""
    for part in (header or "").split(";"):
        key, _, value = part.strip().partition("=")
        if key == name:
            return value.strip()
    return ""


def _host_name_of(host_header: str) -> str:
    """The lower-cased host name of a Host header (port dropped; cookies are
    shared across ports of one host), or '' when absent or malformed."""
    value = (host_header or "").strip().lower()
    if value.startswith("["):
        return value[1:].partition("]")[0]
    return value.partition(":")[0]


def _pending_created_ts(pending: dict[str, Any] | None) -> float | None:
    """Unix timestamp of an OAuth pending entry's creation, or None when
    absent/unparseable (treated as stale by the pruner)."""
    raw = (pending or {}).get("created")
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw).timestamp()
    except ValueError:
        return None


def _phone_url_host(hostname: str) -> str:
    """A safe non-loopback host from the Host header, or '' to skip it."""
    host = (hostname or "").strip()
    if not host or host in _LOOPBACK_HOSTS:
        return ""
    if not _SAFE_HOST_RE.match(host):
        return ""
    return host


def _qr_svg(url: str) -> str:
    """A real scannable QR for ``url`` as an inline SVG, or '' honestly.

    Uses segno (pure-Python, zero native deps) when installed; without it
    returns an empty string and the pairing page shows the URL text only —
    never a fake/unscannable QR (Rule 2.2)."""
    try:
        import segno
    except ImportError:
        return ""
    try:
        qr = segno.make(url, error="m")
        return qr.svg_data_uri(scale=4, dark="#4FC3F7", light="rgba(0,0,0,0)")
    except Exception:  # noqa: BLE001 -- a broken QR must never break the page
        return ""


#: Cache + in-flight registry for GET /api/vision/status dependency probes
#: (overlay's pywebview, tray's pystray+Pillow, wakeword's openwakeword +
#: sounddevice). These are real import probes, not fabricated — but real,
#: once per PROCESS is enough: whether a package is installed cannot change
#: while this server is running, and importing ``openwakeword`` (its ONNX
#: runtime) genuinely took several seconds to over ten in this sandbox on
#: first import — probing it fresh, and synchronously, on every poll would
#: turn an honest status endpoint into a multi-second (or worse) stall.
#: Each probe runs on its own daemon thread the first time it's needed;
#: ``_vision_dependency_status`` waits only up to a shared time budget and
#: reports None (never a fabricated True/False) if the probe is still
#: genuinely unresolved when the budget runs out — the thread keeps running
#: in the background and every request after it gets the real cached answer.
_VISION_DEPENDENCY_CACHE: dict[str, bool] = {}
_VISION_PROBE_THREADS: dict[str, threading.Thread] = {}
_VISION_PROBE_LOCK = threading.Lock()


def _vision_dependency_start(key: str, probe: Callable[[], Any]) -> None:
    """Kick off (or no-op if already resolved/running) a background probe."""
    if key in _VISION_DEPENDENCY_CACHE:
        return
    with _VISION_PROBE_LOCK:
        if key in _VISION_DEPENDENCY_CACHE or key in _VISION_PROBE_THREADS:
            return

        def _run() -> None:
            try:
                probe()
                _VISION_DEPENDENCY_CACHE[key] = True
            except Exception:  # noqa: BLE001 -- any probe failure reads as "not available"
                _VISION_DEPENDENCY_CACHE[key] = False

        thread = threading.Thread(
            target=_run, daemon=True, name=f"dourmouse-vision-probe-{key}"
        )
        _VISION_PROBE_THREADS[key] = thread
        thread.start()


def _vision_dependency_status(key: str, deadline: float) -> bool | None:
    """The real answer if it's known; otherwise waits until ``deadline``
    (a ``time.monotonic()`` value shared across this request's several
    probes, so N probes cost at most one time budget, not N of them) and
    returns None — an honest "still checking", not a guess — if the probe
    hasn't resolved by then."""
    if key in _VISION_DEPENDENCY_CACHE:
        return _VISION_DEPENDENCY_CACHE[key]
    thread = _VISION_PROBE_THREADS.get(key)
    if thread is not None:
        thread.join(timeout=max(0.0, deadline - time.monotonic()))
    return _VISION_DEPENDENCY_CACHE.get(key)


# Finding #142: the biggest request body the server will read: larger than the
# 50 MB upload cap so uploads are unaffected, small enough that one request
# cannot hold a thread and memory for a gigabyte.
_MAX_BODY_BYTES = 64 * 1024 * 1024


# -- phase H, A9: the login cookie and the login throttle --------------------- #

_LOGIN_COOKIE_TTL_S = 30 * 24 * 3600
_LOGIN_FAILURE_WINDOW_S = 300.0
_LOGIN_FAILURE_LIMIT = 5
_LOGIN_FAILURE_DELAY_S = 0.25
_LOGIN_FAILURES_LOCK = threading.Lock()


def _login_cookie_mac(token: str, payload: str) -> str:
    import hashlib

    return hmac.new(token.encode("utf-8"), f"dourmouse-login:{payload}".encode(), hashlib.sha256).hexdigest()


def _login_cookie_value(token: str, now: float | None = None) -> str:
    """A signed, expiring session value for the dourmouse_session cookie:
    ``v1.<expiry>.<nonce>.<hmac>``. It proves the holder logged in with the
    token without containing the token, and it stops working when the token
    changes or the expiry passes."""
    expiry = int((time.time() if now is None else now) + _LOGIN_COOKIE_TTL_S)
    payload = f"v1.{expiry}.{secrets.token_hex(12)}"
    return f"{payload}.{_login_cookie_mac(token, payload)}"


def _login_cookie_ok(token: str, value: str, now: float | None = None) -> bool:
    parts = (value or "").strip().split(".")
    if not token or len(parts) != 4 or parts[0] != "v1" or not (parts[1].isascii() and parts[1].isdigit()):
        return False
    if int(parts[1]) < (time.time() if now is None else now):
        return False
    expected = _login_cookie_mac(token, ".".join(parts[:3]))
    return hmac.compare_digest(parts[3].encode("utf-8", "replace"), expected.encode("ascii"))


def _login_failures(server: Any) -> dict[str, list[float]]:
    failures = getattr(server, "login_failures", None)
    if failures is None:
        failures = {}
        server.login_failures = failures
    return failures


def _login_lockout_remaining(server: Any, ip: str) -> float:
    """Seconds this address must wait before it may try the token again."""
    now = time.monotonic()
    with _LOGIN_FAILURES_LOCK:
        failures = _login_failures(server)
        recent = [t for t in failures.get(ip, []) if now - t < _LOGIN_FAILURE_WINDOW_S]
        failures[ip] = recent
        if len(recent) < _LOGIN_FAILURE_LIMIT:
            return 0.0
        return max(0.0, _LOGIN_FAILURE_WINDOW_S - (now - recent[0]))


def _record_login_failure(server: Any, ip: str) -> None:
    with _LOGIN_FAILURES_LOCK:
        _login_failures(server).setdefault(ip, []).append(time.monotonic())


# -- phase H, A5: the per-launch owner secret --------------------------------- #

def _read_owner_secret_from_stdin(timeout: float = 5.0) -> str | None:
    """One line from standard input, written by the app's launcher (Electron
    main.js) when it starts this server. Never from the environment or a file:
    the environment is inherited by every command the model runs and a file is
    something the model's tools might read. Standard input is then pointed at
    /dev/null so no child process inherits the pipe."""
    import select

    try:
        fd = sys.stdin.fileno() if sys.stdin is not None else -1
    except (AttributeError, OSError, ValueError):
        return None
    if fd < 0:
        return None
    data = b""
    deadline = time.monotonic() + timeout
    try:
        while b"\n" not in data and len(data) < 1024:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                break
            chunk = os.read(fd, 1024 - len(data))
            if not chunk:
                break
            data += chunk
    except (OSError, ValueError):
        return None
    finally:
        with contextlib.suppress(OSError):
            devnull = os.open(os.devnull, os.O_RDONLY)
            os.dup2(devnull, fd)
            os.close(devnull)
    line = data.decode("ascii", "replace").split("\n", 1)[0].strip()
    return line or None


def _configure_owner_gate(server: Any, owner_secret: str | None) -> None:
    """Decide whether owner-only routes need the per-launch secret.

    Enforced when a valid secret is passed in (tests, an in-process launcher)
    or when ``DOURMOUSE_OWNER_GATE=stdin`` (or 1) and the launcher writes one
    line to this process's standard input. Anything else leaves the gate off,
    which is the behaviour before phase H: a launcher that cannot hand the
    secret to the app window must not lock the owner out of approvals."""
    mode = os.environ.get(request_guard.OWNER_GATE_ENV, "").strip().lower()
    secret = owner_secret
    problem = ""
    if secret is None and mode in ("1", "stdin", "on", "true", "yes"):
        secret = _read_owner_secret_from_stdin()
        if secret is None:
            problem = (f"{request_guard.OWNER_GATE_ENV} is set but no owner secret arrived on standard input")
    if secret is not None and not request_guard.valid_owner_secret(secret):
        problem = "the owner secret is not 32 to 256 URL-safe characters"
        secret = None
    server.owner_secret = secret or ""
    if secret:
        # PRIV T3: the owner secret is never sent to a model, whatever reads it.
        from dourmouse import privacy

        privacy.register_never_send(secret)
    server.owner_gate_enforced = secret is not None
    if secret is not None:
        server.owner_gate_state = "enforced: owner-only routes need the app window's per-launch secret"
    elif problem:
        server.owner_gate_state = f"off ({problem}); owner-only routes accept any local request"
        print(f"WARNING: owner gate {server.owner_gate_state}", file=sys.stderr)
    else:
        server.owner_gate_state = (f"off ({request_guard.OWNER_GATE_ENV} is not set); "
                                   "owner-only routes accept any local request")


class _Handler(BaseHTTPRequestHandler):
    server_version = "AtlasDourmouseWebUI/0.1"

    # finding #157 N2: a client that connects and then says nothing (or stops
    # reading mid-response) held a handler thread for ever. Every blocking
    # socket read or write now gives up after this many idle seconds. It is not
    # a limit on how long a request may take: a handler that is busy computing
    # touches no socket, so a long model turn or scan is not cut short.
    timeout = 60

    def log_message(self, fmt, *args):  # quieter logs
        pass

    # 2026-09-23, found on a real Electron cold boot (finding #077): a client
    # that goes away mid-response raised an unhandled BrokenPipeError out of
    # do_GET, and socketserver printed a ~25-line traceback to stderr for it.
    # That is not an error: this server's own UI polls /api/activity on a
    # timer, and any reload, navigation or window close aborts an in-flight
    # poll. The traceback is pure noise, and noise that routinely buries real
    # errors is an operability bug, not a cosmetic one.
    #
    # This codebase already treats a vanished client as ordinary in the two
    # places that stream (the SSE emitter sets client_gone; _send_media_file
    # returns quietly), so this generalizes that ESTABLISHED convention to
    # every ordinary route instead of adding a third opinion. Deliberately
    # narrow: only these two exceptions, only here, and close_connection is
    # set so the server tears the socket down rather than trying to reuse it.
    # Any other exception still propagates and is still logged loudly.
    def parse_request(self) -> bool:
        """After the headers are read: a request that a reverse proxy on this Mac forwarded is not a loopback client.

        ``tailscale serve`` (the https address the iPhone uses) connects from 127.0.0.1 and adds
        ``Tailscale-User-Login`` / ``X-Forwarded-For``. Without this, every iPhone request would look like the
        owner's own app and skip the login. A header only ever makes a request stricter: a local program that
        forges one just loses its loopback exemption.
        """
        ok = super().parse_request()
        self._via_proxy = False
        if ok and self.client_address and self.client_address[0] in ("127.0.0.1", "::1", "localhost"):
            forwarded = (self.headers.get("X-Forwarded-For", "") or "").split(",")[0].strip()
            if forwarded or self.headers.get("Tailscale-User-Login") is not None \
                    or self.headers.get("X-Forwarded-Host") is not None:
                self._via_proxy = True
                self.client_address = (forwarded or "100.100.100.100", self.client_address[1], *self.client_address[2:])
        return ok

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    # -- v4.0 auth gate (multi-device, spec Phase 9) ---------------------- #

    def _authorized(self) -> bool:
        """True when this request may proceed.

        - No DOURMOUSE_ACCESS_TOKEN configured → everything allowed (loopback
          posture, unchanged).
        - Loopback client (127.0.0.1 / ::1 / localhost) → allowed (the
          desktop app and local chat stay token-free — zero config change).
        - Otherwise: Bearer header OR dourmouse_session cookie must match the
          configured token. Constant-time comparison (no timing side
          channel), Rule 2.6 (token from env, never logged).
        - v5.15: a valid Google user session (dourmouse_user_session cookie)
          also authorizes — anyone who signed in with their own Google
          account gets this server's access on the same terms.
        """
        import hmac

        token = getattr(self.server, "access_token", "") or ""
        if not token and not getattr(self, "_via_proxy", False):
            return True
        host = (self.client_address[0] if self.client_address else "") or ""
        if host in ("127.0.0.1", "::1", "localhost"):
            return True
        # Mobile Dourmouse: a paired phone's own token opens only the routes in phone/access.py.
        if (self.headers.get("Authorization", "") or "").startswith("Device "):
            from dourmouse.phone import access as phone_access

            path = urllib.parse.urlparse(getattr(self, "path", "") or "").path
            if phone_access.device_for_request(self.headers, getattr(self, "command", "") or "", path) is not None:
                return True
        auth = self.headers.get("Authorization", "")
        if token and auth.startswith("Bearer ") and hmac.compare_digest(auth[7:].strip().encode("utf-8", "replace"), token.encode("utf-8")):
            return True
        cookie = self.headers.get("Cookie", "")
        for part in cookie.split(";"):
            name, _, value = part.strip().partition("=")
            if name == "dourmouse_session" and token and (
                # Phase H, A9: /api/login now issues a signed session value
                # instead of the token itself. A cookie that still holds the
                # raw token (set before this change) keeps working.
                hmac.compare_digest(value.encode("utf-8", "replace"), token.encode("utf-8"))
                or _login_cookie_ok(token, value)
            ):
                return True
            if name == "dourmouse_user_session" and self._session_user() is not None:
                return True
        return False

    # -- phase H, A5: owner-only routes ------------------------------------ #

    def _is_owner(self) -> bool:
        """True when this request may use an owner-only route
        (request_guard.OWNER_ONLY_POST and its prefixes).

        A client on another device has already shown the access token (or a
        Google session) to get past ``_authorized``: that is the owner on
        another device. On this machine the login is skipped, so when the
        owner gate is enforced the request must carry the per-launch owner
        secret (cookie or header) that only the app window holds. When the
        gate is not enforced (no secret was handed over at launch) every
        loopback request counts, which is the behaviour before phase H."""
        ip = (self.client_address[0] if self.client_address else "") or ""
        if not request_guard.is_loopback(ip):
            return self._authorized()
        if not getattr(self.server, "owner_gate_enforced", False):
            return True
        return request_guard.owner_proof_matches(self.headers, getattr(self.server, "owner_secret", "") or "")

    def _owner_gate(self, path: str) -> bool:
        """False, after answering 403, when an owner-only route is called by
        something that cannot prove it is the owner's app window."""
        if not request_guard.is_owner_route(self.command, path) or _Handler._is_owner(self):
            return True
        self._send_json(
            {
                "ok": False,
                "error": "owner only",
                "detail": (
                    "this action can only be taken from the Dourmouse app window; a page in "
                    "the browser pane, a script or another program cannot take it"
                ),
            },
            status=403,
        )
        return False

    def _session_user(self) -> str | None:
        """The logged-in Google user (email) for this request, or None."""
        store = getattr(self.server, "auth", None)
        if store is None:
            return None
        cookie = self.headers.get("Cookie", "")
        for part in cookie.split(";"):
            name, _, value = part.strip().partition("=")
            if name == "dourmouse_user_session":
                return store.session_email(value.strip())
        return None

    # -- finding #135: requests driven by a web page, not by the app ------- #

    def _os_api(self, method: str, parsed: urllib.parse.ParseResult) -> bool:
        """Serve a route the OS shell's screens registered in dourmouse/os_api/.
        Runs after the auth gate and the request guard. True when it answered."""
        from dourmouse import os_api

        handler = os_api.find(method, parsed.path)
        if handler is None:
            return False
        request = os_api.Request(
            server=self.server, query=urllib.parse.parse_qs(parsed.query),
            body=self._read_json_body() if method == "POST" else {},
            user=self._session_user() or _phone_user(self.headers, method, parsed.path),
            host=self.headers.get("Host", "") or "",
        )
        try:
            status, payload = handler(request)
        except os_api.ApiError as exc:
            status, payload = exc.status, {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 -- an honest 500 with the reason, never a fake success
            status, payload = 500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        self._send_json(payload, status=status)
        return True

    def _server_port(self) -> int:
        address = self.server.server_address
        return int(address[1]) if isinstance(address, tuple) else 0

    def _guard(self) -> bool:
        """False, after answering 403, when the request is a web page's doing.

        A loopback client skips the access token, and a page open in the
        owner's browser reaches 127.0.0.1 like any local program. The Host
        header (DNS rebinding) and, for writes, Origin and Sec-Fetch-Site
        (cross-site forgery) are what tell the two apart. See request_guard.
        """
        ip = (self.client_address[0] if self.client_address else "") or ""
        reason = request_guard.check(
            self.command, self.headers, ip, self._server_port(), request_guard.extra_allowed_hosts()
        )
        if reason is None:
            # Finding #142: a request body is bounded before anything reads it. A
            # client that announces gigabytes used to make the server wait for
            # them, one thread per request; a garbage length raised a 500.
            try:
                announced = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                self._send_json({"error": "bad Content-Length"}, status=400)
                self.close_connection = True
                return False
            if announced < 0 or announced > _MAX_BODY_BYTES:
                self._send_json({"error": "request body too large", "limit": _MAX_BODY_BYTES}, status=413)
                self.close_connection = True
                return False
            return True
        self._send_json({"error": "forbidden", "detail": reason}, status=403)
        return False

    def _cors_allowed(self) -> bool:
        """The preview routes answer with a wildcard CORS header so the
        sandboxed preview frame can read them. A cross-origin caller therefore
        needs the per-launch token the app put in that frame's page; any other
        page cannot read a file off this disk."""
        if not request_guard.is_cross_origin(self.headers, self._server_port(), request_guard.extra_allowed_hosts()):
            return True
        token = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("pt", [""])[0]
        expected = getattr(self.server, "preview_token", "") or ""
        return bool(expected) and hmac.compare_digest(token, expected)

    def _send_unauthorized(self) -> None:
        """401 for APIs, a redirect to /login for page navigations."""
        if self.path.startswith("/api/"):
            self._send_json({"error": "unauthorized"}, status=401)
            return
        if getattr(self, "_via_proxy", False):
            self._send_iphone_hint()
            return
        self.send_response(302)
        self.send_header("Location", "/login")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send_iphone_hint(self) -> None:
        """A page request that came through the tailscale serve proxy and is not for the iPhone app: say where to go.

        Without this such a request was sent to /login and its Google button, whose redirect URI Google rejects.
        """
        host = (self.headers.get("Host", "") or "").split(":")[0]
        host = host if _SAFE_HOST_RE.match(host or "") else ""
        url = f"https://{host}/iphone" if host else "/iphone"
        body = (
            '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>Dourmouse</title><body style="font:17px -apple-system,sans-serif;padding:2em">'
            f'<p>Open <a href="{url}">{url}</a> on your iPhone.</p></body>'
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    # -- plumbing --------------------------------------------------------- #

    def _send_json(self, payload: dict[str, Any], status: int = 200,
                   headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    # 2026-09-15, real live-caught bug (reported twice live, both times
    # for a REAL, existing file that a direct curl call to the exact
    # same route succeeded on immediately): ui/file_preview.html's own
    # fetch() calls run from INSIDE the embedded browser pane's
    # sandboxed iframe (sandbox="allow-scripts allow-forms allow-popups"
    # -- allow-same-origin deliberately dropped, see console.html's own
    # comment on the real sandbox-escape combo that closes). Without
    # allow-same-origin the framed document's origin is OPAQUE ("null"),
    # so the browser treats file_preview.html's own fetch() calls back
    # to this exact server as cross-origin and enforces real CORS on
    # them -- blocked outright, with no Access-Control-Allow-Origin
    # response header to satisfy it. From file_preview.html's own JS
    # this is indistinguishable from the server being unreachable (a
    # rejected fetch() promise), which is exactly the honest "Could not
    # reach the preview server" message its own .catch() showed --
    # confirmed live: curl and a direct top-level navigation to the
    # identical URL both succeeded every time; only the SANDBOXED-
    # IFRAME fetch failed. Real fix: these specific routes are already
    # read-only and already sandboxed by real trust boundaries
    # (_sandboxed_preview_path/_resolve_within_root) — safe to opt in to
    # CORS explicitly rather than changing the iframe's own security
    # sandbox to fix a symptom instead of the cause.
    def _send_json_cors(self, payload: dict[str, Any], status: int = 200) -> None:
        if not self._cors_allowed():
            self._send_json({"error": "forbidden"}, status=403)
            return
        self._send_json(payload, status=status, headers={"Access-Control-Allow-Origin": "*"})

    def _send_bytes_cors(self, body: bytes, content_type: str, status: int = 200) -> None:
        if not self._cors_allowed():
            self._send_json({"error": "forbidden"}, status=403)
            return
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self._harden_file_response(content_type)
        self.end_headers()
        self.wfile.write(body)

    def _harden_file_response(self, content_type: str) -> None:
        """Finding #157: a file the owner or a model put on disk is served with
        its own type. Opened as a page, an SVG (or HTML) would run its script as
        the app's origin with full API access. nosniff always; a CSP sandbox for
        the types that can carry script. Images shown in <img> are unaffected."""
        self.send_header("X-Content-Type-Options", "nosniff")
        if content_type.split(";")[0].strip().lower() in ("image/svg+xml", "text/html", "application/xhtml+xml", "text/xml", "application/xml"):
            self.send_header("Content-Security-Policy", "sandbox")

    def _send_error_cors(self, status: int, message: str) -> None:
        self._send_bytes_cors(message.encode("utf-8"), "text/plain; charset=utf-8", status=status)

    # 2026-09-23 (OS-1, the embedded media player). Separate from
    # _send_bytes_cors deliberately: that one takes a body already in memory,
    # which is correct for a rendered PDF page but is exactly the wrong shape
    # for a video file. This streams from disk in chunks and speaks real HTTP
    # range semantics, which are not optional for media -- without a 206 and
    # an Accept-Ranges header a <video> element cannot seek at all, and Safari
    # refuses to begin playback of a ranged-media URL that answers 200.
    def _send_media_file(self, target: Path, content_type: str) -> None:
        if not self._cors_allowed():
            self._send_json({"error": "forbidden"}, status=403)
            return
        try:
            size = target.stat().st_size
        except OSError as exc:
            self._send_error_cors(404, f"could not stat media file: {exc}")
            return

        parsed_range = _parse_byte_range(self.headers.get("Range"), size)

        if parsed_range == "unsatisfiable":
            # RFC 9110: a valid range entirely past the end is a real 416,
            # with the real size so the client can correct itself.
            body = b"requested range not satisfiable"
            self.send_response(416)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)
            return

        if isinstance(parsed_range, tuple):
            start, end = parsed_range
            status, length = 206, end - start + 1
        else:
            start, end = 0, max(0, size - 1)
            status, length = 200, size

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self._harden_file_response(content_type)
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        # Media is a real file on disk, not a computed view, so unlike every
        # other route here it is genuinely cacheable. The pane's own URLs
        # already carry a cache-busting timestamp when they need one.
        self.send_header("Cache-Control", "private, max-age=3600")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Expose-Headers", "Content-Range, Accept-Ranges, Content-Length")
        self.end_headers()

        # There is no do_HEAD on this handler today, so this guard is
        # currently unreachable. It stays because adding one later without it
        # would mean sending a body on a HEAD response -- a real protocol
        # violation, and a very easy one to miss.
        if self.command == "HEAD" or length <= 0:
            return

        # A media element seeking, pausing or being closed mid-stream aborts
        # the connection, which surfaces here as a broken pipe. That is
        # ordinary, expected client behaviour for media, not a server error,
        # so it is swallowed rather than logged as a failure -- but ONLY these
        # specific connection errors are, never a read error on the file
        # itself, which is a real problem and must propagate.
        remaining = length
        try:
            with target.open("rb") as handle:
                handle.seek(start)
                while remaining > 0:
                    chunk = handle.read(min(_MEDIA_CHUNK, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            return

    def _read_json_body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        length = max(0, min(length, _MAX_BODY_BYTES))  # _guard already refused anything larger
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw or b"{}")
        except (ValueError, RecursionError):  # JSONDecodeError and UnicodeDecodeError are ValueErrors; so is an over-long integer
            return {}
        # a JSON list or string broke about 26 routes that call .get() on it
        return data if isinstance(data, dict) else {}

    # -- routes ----------------------------------------------------------- #

    def _safely(self, handler) -> None:
        """Finding #157: an unexpected error in a handler answers a plain 500
        with no path or exception text (it used to drop the connection with a
        stack trace on stderr, and some os_api answers carried the exception
        message). Errors that mean the client went away are left alone."""
        try:
            handler()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            raise
        except Exception:  # noqa: BLE001 -- logged with its traceback, answered without detail
            logging.getLogger(__name__).exception("unhandled error in %s %s", self.command, self.path.split("?")[0])
            with contextlib.suppress(OSError):
                self._send_json({"ok": False, "error": "internal error"}, status=500)

    def do_GET(self):  # noqa: N802
        self._safely(self._do_GET)

    def do_POST(self):  # noqa: N802
        self._safely(self._do_POST)

    def _do_GET(self):  # noqa: N802
        if not self._guard():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/login":
            # v4.0: the token-login page is reachable WITHOUT auth.
            self._serve_static("login.html")
            return
        if path == "/iphone":
            # The iPhone's page (Home Screen web app over Tailscale https). Served without a login so a fresh
            # phone can pair; every call it makes carries its device token and, after Face ID, its unlock.
            self._serve_static("iphone.html")
            return
        if path == "/mobile":
            # v5.13: the phone-pairing page is reachable WITHOUT auth (a
            # fresh phone must be able to land on it before it has the
            # token). Renders the real connection status + scannable QR
            # codes server-side.
            self._handle_mobile_page()
            return
        if path == "/voice":
            # v5.x: minimal voice-command interface (ui/voice.html) — like
            # /mobile, served pre-auth so a fresh device can land on it;
            # its API calls (status/STT/TTS/chat) still respect the token
            # gate and it points the operator to /login when needed.
            self._serve_static("voice.html")
            return
        if path == "/hud":
            # v5.x: Stark MK. Zero HUD (ui/hud.html) — the tactical command
            # surface. Served pre-auth like /voice; its API calls respect
            # the token gate and it points the operator to /login when
            # needed.
            self._serve_static("hud.html")
            return
        if path == "/api/auth/status":
            # v5.15: Google login status — pre-auth so the login page can
            # decide whether to show the sign-in button (honest, Rule 2.2).
            self._handle_auth_status()
            return
        if path in ("/api/auth/google/start", "/api/auth/google/callback") and getattr(self, "_via_proxy", False):
            # A phone behind the https proxy never signs in with Google; Google rejects its redirect URI anyway.
            self._send_iphone_hint()
            return
        if path == "/api/auth/google/start":
            # v5.15: kick off the Google OAuth dance (redirect to Google).
            self._handle_google_start()
            return
        if path == "/api/auth/google/callback":
            # v5.15: Google redirects here with ?code&state after consent.
            self._handle_google_callback()
            return
        if path == "/api/auth/me":
            # v5.15: who am I (null when not signed in with Google). Placed
            # PRE-gate (reviewer-caught): it only reveals the request's own
            # identity — a signed-out client must get {"me": null}, not 401.
            self._handle_auth_me()
            return
        if path == "/api/auth/claim":
            # v5.22.11: system-browser sign-in bridge — adopt the session a
            # real-browser consent parked under our claim code. PRE-gate like
            # status: it only unlocks a session the caller's own code owns.
            self._handle_auth_claim()
            return
        if not self._authorized():
            self._send_unauthorized()
            return
        if self._os_api("GET", parsed):
            return
        if path == "/api/confirm/details":
            # Phase H, R2B-07: everything behind an approval prompt, for a
            # "show all" view. Only while that confirmation is waiting.
            found = confirmation_details((urllib.parse.parse_qs(parsed.query).get("details_id") or [""])[0])
            if found is None:
                self._send_json({"ok": False, "error": "no such confirmation is waiting"}, status=404)
            else:
                self._send_json({"ok": True, **found})
            return
        if path == "/api/security/owner-gate":
            # Phase H, A5: is the owner gate on, and does THIS request hold the
            # owner secret? Never returns the secret.
            self._send_json({
                "ok": True,
                "enforced": bool(getattr(self.server, "owner_gate_enforced", False)),
                "state": getattr(self.server, "owner_gate_state", ""),
                "owner": self._is_owner(),
            })
            return
        if path in ("/setup", "/setup.html"):
            # v8.9: first-run setup. Served without a session for the same
            # reason the setup POSTs are — a fresh install has no config to
            # authenticate against yet.
            self._serve_static("setup.html")
            return
        if path in ("/", "/console", "/console.html"):
            # v8.9: an install with no working backend goes to setup instead
            # of a console that looks alive and answers nothing. That silent
            # dead-end is exactly what a packaged build hits, because the
            # bundle deliberately ships no .env.
            try:
                from dourmouse.config import is_configured

                if not is_configured():
                    self.send_response(302)
                    self.send_header("Location", "/setup")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            except Exception:  # noqa: BLE001 - never block the UI on this check
                pass
            # v8.7 — the console is now the default surface: nine screens
            # over the existing endpoints, with a code-toolchain picker and
            # a voice mode that surfaces live tool activity. The HUD is
            # unchanged and still served at /hud (and /index.html), so
            # nothing was removed — only the default landing changed.
            # Findings #148 and #154: "/" serves the OS shell (the swap). Set
            # DOURMOUSE_DEFAULT_SHELL=console to get the classic console at "/"
            # again; /console and /console.html always serve the console.
            if path == "/" and os.environ.get("DOURMOUSE_DEFAULT_SHELL", "os").strip().lower() != "console":
                self._serve_static("shell.html")
            else:
                self._serve_static("console.html")
        elif path in ("/dispatch", "/index.html"):
            # v8.7: the HUD, unchanged. It keeps /index.html because the
            # deeplink redirect targets that path — the hash router that
            # serves #/atlas, #/world, #/portfolio etc lives ONLY here
            # (console.html has no hash routing), so deeplinks must not be
            # pointed at "/" now that "/" is the console.
            self._serve_static("index.html")
        elif path in ("/os", "/os.html", "/app", "/app.html"):
            # OS-9 (finding #121): two of the five overlapping home screens
            # are retired into the console (their one unique piece, the
            # command palette, now lives there as the Cmd+K launcher). Old
            # links and bookmarks land on the console instead of a 404.
            self.send_response(302)
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path in ("/study", "/study.html"):
            # backlog #9: the Study tab — chat scoped to the "study"
            # subagent (real, read-only access to the user's study folder).
            self._serve_static("study.html")
        elif path in ("/shell", "/shell.html"):
            # Finding #143 (OS shell redesign): the real OS shell, reachable
            # beside the console until the deliberate swap. Modules under
            # /assets/os/ are served by the ordinary asset rule.
            self._serve_static("shell.html")
        elif path in ("/ask", "/ask.html"):
            # Plan 4.9 (PL-04): the Ask panel, the small always-on-top window opened from any app by a
            # global shortcut. Same origin and same auth gate as the shell; Electron loads it.
            self._serve_static("ask.html")
        elif path in ("/portfolio", "/portfolio.html"):
            # Trading 212 monitor view: read-only, no inline script (same CSP as the Ask panel).
            self._serve_static("portfolio.html")
        elif path == "/api/t212/portfolio":
            # Read-only. Never returns the key; a missing or failing key is a plain message, not a crash.
            from dourmouse import t212_monitor

            if not t212_monitor.configured():
                self._send_json({"configured": False, "message": t212_monitor.status()["how"]})
            else:
                try:
                    self._send_json({"configured": True, **t212_monitor.read_portfolio(), "settings": t212_monitor.get_settings()})
                except RuntimeError as exc:
                    self._send_json({"configured": True, "error": str(exc)}, status=502)
        elif path in ("/os_mockup", "/os_mockup.html"):
            # 2026-09-23 (finding #080): the OS shell design mockup, served
            # for review before any of it is wired into a live surface.
            # Read-only and self-contained: it fetches nothing and writes
            # nothing, and every figure on it is a real observed value
            # hardcoded as text, never a live call.
            self._serve_static("os_mockup.html")
        elif path in ("/file_preview", "/file_preview.html"):
            # 2026-09-14: the missing in-app preview surface for PDFs/
            # images (open_file_preview tool, study.html's own preview
            # pane) — see /api/files/* and /api/study/* routes above for
            # the real backend this renders.
            self._serve_static("file_preview.html")
        elif path in ("/map", "/map.html"):
            self._serve_static("map.html")
        elif path in ("/workspace", "/workspace.html"):
            # world-monitor-expansion: the Vision floating multi-window
            # workspace (item 1 of the task) — real draggable/resizable
            # panels (Gmail/companion chat/research/world map), hand-
            # gesture window control, and voice commands. A new file
            # (ui/workspace.html) rather than folding into console.html's
            # already-370KB single script, matching how ui/index.html (the
            # HUD) already sits alongside it as its own page.
            self._serve_static("workspace.html")
        elif path in ("/atlas-lab", "/atlas-lab.html"):
            # v5.22.6: the dedicated ATLAS window — a second DOURMOUSE that
            # is ONLY the strategy lab (live GitHub-synced leaderboard).
            self._serve_static("atlas_lab.html")
        elif path in ("/all-hands", "/all-hands.html"):
            # v5.22.9: the dedicated ALL HANDS window — one goal, every
            # resource (Claude/Codex/ChatGPT/DeepSeek/web) in parallel.
            self._serve_static("all_hands.html")
        elif path in ("/design-system", "/design-system.html"):
            # The live reference for ui/assets/dourmouse-ui.css: every
            # component rendered at once, so a change to the shared design
            # system can be eyeballed in one place instead of hunting for a
            # screen that happens to use the control being changed.
            self._serve_static("design-system.html")
        elif path.startswith("/agent/"):
            # v2.7: each agent gets its own LIVE window (/agent/<name>).
            agent_name = urllib.parse.unquote(path[len("/agent/"):]).strip("/")
            if agent_name not in self.server.registry.subagent_names:
                self.send_error(404, "no such agent")
            else:
                self._serve_static("agent.html")
        elif path.startswith("/api/agent/"):
            agent_name = urllib.parse.unquote(path[len("/api/agent/"):]).strip("/")
            self._handle_agent_api(agent_name)
        elif path.startswith("/assets/"):
            # v5.22.3 fix: the URL prefix is /assets/<file> but the files
            # live at ui/assets/<file> — re-add the directory before serving
            # (a latent bug: every /assets/* request used to 404).
            self._serve_static("assets/" + path[len("/assets/"):])
        elif path == "/ui/spotify_widget.css":
            self._serve_static("spotify_widget.css")
        elif path == "/ui/spotify_widget.js":
            self._serve_static("spotify_widget.js")
        elif path == "/sw.js":
            # v5.20: the offline-shell service worker (desktop portfolio
            # Phase 5). Real JS content type; no-store keeps the SW script
            # re-validating per the browser's own update rules.
            self._serve_static("sw.js")
        elif path == "/manifest.json":
            # v5.22.3: the PWA web manifest — lets a phone install
            # DourMouse as a standalone app (own icon, full screen).
            self._serve_static("manifest.json")
        elif path == "/api/roster":
            self._send_json(
                build_roster_payload(self.server.registry, self.server.config)
            )
        elif path == "/api/links":
            self._send_json(build_link_topology(self.server.registry))
        elif path == "/api/activity":
            self._send_json(self.server.tracker.snapshot())
        elif path == "/api/tasks":
            # v5.x: read-only task list for the HUD — same store the tasks
            # agent uses (workspace/tasks.json), so the dashboard and the
            # agent never diverge.
            from dourmouse.live_feeds import list_tasks

            try:
                tasks = list_tasks(include_done=True)
            except RuntimeError as exc:
                # P4-32: a task file that cannot be read is reported, not a bare 500 and not an empty
                # list passed off as "no tasks". The file itself is left untouched.
                self._send_json({"tasks": [], "active": 0, "total": 0, "error": str(exc)[:300]})
                return
            self._send_json(
                {
                    "tasks": tasks,
                    "active": sum(1 for t in tasks if not t.get("done")),
                    "total": len(tasks),
                }
            )
        elif path == "/api/events":
            # v5.9: server-push fan-out — the HUD's long-lived SSE connection
            # for live Freebuff thread activity. Anything broadcast (watcher
            # events, etc.) is written to every connected client; the stream
            # stays open until the client disconnects.
            self._handle_events()
        elif path == "/api/selfimprove":
            # v4.0 Phase 13: honest self-review digest over real bus traffic.
            from dourmouse.self_improve import build_daily_digest

            self._send_json(build_daily_digest(self.server.registry))
        elif path == "/api/find_agent":
            qs = urllib.parse.parse_qs(parsed.query)
            query = (qs.get("q") or [""])[0].strip()
            limit_raw = (qs.get("limit") or ["3"])[0]
            try:
                limit = int(limit_raw)
            except ValueError:
                limit = 3
            self._send_json(
                {"query": query, "matches": find_agents_for_query(self.server.registry, query, limit)}
            )
        elif path == "/api/sessions":
            self._send_json(self.server.list_sessions())
        elif path == "/api/sessions/recent":
            self._send_json(self.server.list_recent_sessions())
        elif path == "/api/session/current":
            # v8.31: reload-survival groundwork. The live ChatSession
            # already persists every turn to workspace/sessions/<id>.jsonl
            # (chat.py's _persist, hash-chained); nothing ever read it back
            # for the UI, so a browser reload always rebuilt a blank thread
            # even though the SAME session id kept showing in the footer.
            # This is that missing read path — the CURRENT session's full
            # turn-by-turn transcript, straight off the ledger this server
            # is already writing.
            result = self.server.get_session_transcript(None)
            self._send_json(result, status=200 if result.get("ok") else 404)
        elif path.startswith("/api/session/"):
            # Same shape, for any past session by id (the "name" field
            # /api/sessions already lists, minus the .jsonl suffix) — lets a
            # future "reopen this old thread" UI reuse the identical path.
            session_id = urllib.parse.unquote(path[len("/api/session/"):])
            result = self.server.get_session_transcript(session_id)
            self._send_json(result, status=200 if result.get("ok") else 404)
        elif path == "/api/jobs":
            self._send_json(
                {"jobs": self.server.jobs.snapshot(), "count": self.server.jobs.count()}
            )
        elif path == "/api/attention":
            # v13: the cross-screen "needs attention" feed — see
            # AttentionQueue's own docstring for the gap this closes.
            items = self.server.attention.snapshot()
            self._send_json({"items": items, "count": len(items)})
        elif path == "/api/news":
            # v13: the NEWS screen's catch-up read on page load — live
            # updates after that arrive over GET /api/events (the same
            # broadcast hub the HUD already uses), which is what
            # dourmouse.news_stream.NewsStreamWatcher pushes onto when
            # news_stream=True. Honest empty state when the watcher never
            # started (news_stream=False — every test server, by design).
            watcher = getattr(self.server, "news_watcher", None)
            if watcher is None:
                self._send_json({"items": [], "status": None, "running": False})
            else:
                qs = urllib.parse.parse_qs(parsed.query)
                try:
                    limit = int(qs.get("limit", ["50"])[0])
                except ValueError:
                    limit = 50
                important_only = qs.get("important", ["0"])[0] in ("1", "true")
                items = watcher.recent(limit=limit, important_only=important_only)
                self._send_json({"items": items, "status": watcher.status(), "running": True})
        elif path == "/api/budget":
            self._send_json(
                {
                    "budget": self.server.session.cost_budget.snapshot(),
                    "rbac": self.server.session.rbac.snapshot(),
                }
            )
        elif path == "/api/backend":
            # v4.0: which LLM backend is live + the effective default model.
            cfg = self.server.config
            self._send_json(
                {
                    "backend": _backend_label(cfg),
                    "model": cfg.model if cfg is not None else None,
                    "base_url": cfg.base_url if cfg is not None else None,
                }
            )
        elif path == "/api/telemetry":
            # v5.22.14: real host telemetry (mem/cpu/load) — replaces the
            # previously SIMULATED MEM_LOAD + metrics micro-bars (audit fix).
            self._send_json(_system_telemetry())
        elif path == "/api/settings/orchestrator-model":
            # world-monitor-expansion: backend half of the orchestrator
            # model picker — a Settings UI agent calls this to build the
            # picker. See config.py's persisted-setting section for the
            # storage design and _orchestrator_backend_catalog for how
            # "configured" is determined (real probes/env checks only).
            try:
                self._handle_orchestrator_model_get()
            except Exception as exc:  # noqa: BLE001 - a settings read must never 500
                self._send_json({"current": None, "backends": [], "error": str(exc)[:200]})
        elif path == "/api/settings/grounded-mode":
            # v13: backend half of the Grounded Mode toggle — off by
            # default, see config.grounded_mode_enabled's own docstring for
            # the live bug this exists to catch.
            try:
                from dourmouse.config import grounded_mode_enabled

                self._send_json({"enabled": grounded_mode_enabled()})
            except Exception as exc:  # noqa: BLE001 - a settings read must never 500
                self._send_json({"enabled": False, "error": str(exc)[:200]})
        elif path == "/api/settings/features":
            # OS-8.3 (finding #120): every background switch, with its value.
            from dourmouse.settings_registry import feature_settings

            self._send_json({"features": feature_settings()})
        elif path == "/api/settings/auto-approve":
            # 2026-09-14: backend half of the "skip confirmations" toggle
            # — off by default, see config.auto_approve_enabled's own
            # docstring for the real gap this exists to work around.
            try:
                from dourmouse.config import auto_approve_enabled

                self._send_json({"enabled": auto_approve_enabled()})
            except Exception as exc:  # noqa: BLE001 - a settings read must never 500
                self._send_json({"enabled": False, "error": str(exc)[:200]})
        elif path == "/api/settings/app-control-dry-run":
            # v14 (user-directed, 2026-09-08): backend half of the App
            # Control Dry Run toggle — off by default, same real
            # confirmation-still-required-either-way pattern as Grounded
            # Mode above. See config.app_control_dry_run_enabled's own
            # docstring.
            try:
                from dourmouse.config import app_control_dry_run_enabled

                self._send_json({"enabled": app_control_dry_run_enabled()})
            except Exception as exc:  # noqa: BLE001 - a settings read must never 500
                self._send_json({"enabled": False, "error": str(exc)[:200]})
        elif path == "/api/settings/api-keys":
            # v14 (user-directed, 2026-09-12): "commercial, for other
            # people to use" — BYOK (bring your own key) Settings UI
            # backend. Real Rule-2.6 discipline: the key VALUE never
            # comes back out over this GET — only whether one is set —
            # matching this app's own established NOT CONFIGURED honesty
            # pattern rather than echoing a secret back to whatever
            # rendered the page. See config.BYOK_API_KEY_NAMES's own
            # docstring for why this is one generic path, not two.
            try:
                from dourmouse.config import BYOK_API_KEY_NAMES, api_key_setting

                self._send_json(
                    {name: bool(api_key_setting(name)) for name in BYOK_API_KEY_NAMES}
                )
            except Exception as exc:  # noqa: BLE001 - a settings read must never 500
                self._send_json({"error": str(exc)[:200]})
        elif path == "/api/settings/claude-front-mode":
            # backend half of the Claude-front-mode toggle — ON by
            # default (the user's own explicit ask), see
            # config.claude_front_mode_enabled's own docstring.
            try:
                from dourmouse.config import claude_front_mode_enabled

                self._send_json({"enabled": claude_front_mode_enabled()})
            except Exception as exc:  # noqa: BLE001 - a settings read must never 500
                self._send_json({"enabled": True, "error": str(exc)[:200]})
        elif path == "/api/settings/google-full-scopes":
            # backend half of the Google full-scopes toggle — OFF by
            # default (Google's restricted scopes 500 on an unverified
            # app), see config.google_oauth_full_scopes_enabled's own
            # docstring.
            try:
                from dourmouse.config import google_oauth_full_scopes_enabled

                self._send_json({"enabled": google_oauth_full_scopes_enabled()})
            except Exception as exc:  # noqa: BLE001 - a settings read must never 500
                self._send_json({"enabled": False, "error": str(exc)[:200]})
        elif path == "/api/setup/status":
            # v8.9 first-run setup. Every field is a REAL probe (is Ollama
            # actually answering, is a key actually present) — setup must
            # never report a backend as ready because it is merely named.
            try:
                from dourmouse.firstrun import setup_status

                self._send_json(setup_status())
            except Exception as exc:  # noqa: BLE001 - setup must never 500
                self._send_json({"configured": False, "error": str(exc)[:200]})
        elif path == "/api/worldmap":
            # v8.9: locatable world-monitor items for the map screen. Reads
            # the cached world_pulse snapshot, so hitting this does not add
            # load on the upstream feeds. Never raises: a total failure is
            # reported as empty layers with the real reason attached.
            try:
                from dourmouse.world_pulse import world_pulse_geo

                self._send_json(world_pulse_geo())
            except Exception as exc:  # noqa: BLE001 - honest, never a 500
                self._send_json({
                    "layers": {}, "counts": {}, "unmappable": {},
                    "error": str(exc)[:200],
                })
        elif path == "/api/world/history/range":
            # v8.20 time scrubber: the timestamps of real recorded snapshots
            # within the last N hours (default 24), for a UI slider to
            # populate its stops from. Never a 500 — an empty/missing
            # history store just means the slider has nothing yet.
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                hours = float((qs.get("hours") or ["24"])[0])
            except ValueError:
                hours = 24.0
            try:
                from dourmouse.world_pulse_history import history_range

                self._send_json({"range": history_range(hours)})
            except Exception as exc:  # noqa: BLE001 - honest, never a 500
                self._send_json({"range": [], "error": str(exc)[:200]})
        elif path == "/api/world/history":
            # v8.20 time scrubber: the real recorded snapshot nearest
            # `minutes_ago`. `found: false` (not a fabricated snapshot) when
            # nothing has been recorded that far back yet.
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                minutes_ago = float((qs.get("minutes_ago") or ["0"])[0])
            except ValueError:
                minutes_ago = 0.0
            try:
                from dourmouse.world_pulse_history import history_at

                snap = history_at(minutes_ago)
                self._send_json({"found": snap is not None, "snapshot": snap})
            except Exception as exc:  # noqa: BLE001 - honest, never a 500
                self._send_json({"found": False, "snapshot": None, "error": str(exc)[:200]})
        elif path == "/api/world/regions":
            # v8.20 watch regions: list persisted regions (CRUD create is
            # POST /api/world/regions, delete is POST
            # /api/world/regions/delete — this server has no do_DELETE).
            try:
                from dourmouse.world_watch_regions import list_regions

                self._send_json({"regions": list_regions()})
            except Exception as exc:  # noqa: BLE001 - honest, never a 500
                self._send_json({"regions": [], "error": str(exc)[:200]})
        elif path == "/api/world/regions/hits":
            # v8.20 watch regions: which real, currently-located items fall
            # inside each persisted region right now.
            try:
                from dourmouse.world_pulse import world_pulse_geo
                from dourmouse.world_watch_regions import check_region_hits

                self._send_json({"hits": check_region_hits(world_pulse_geo())})
            except Exception as exc:  # noqa: BLE001 - honest, never a 500
                self._send_json({"hits": {}, "error": str(exc)[:200]})
        elif path == "/api/world/correlations":
            # v8.20: cross-layer proximity pairs from the current snapshot.
            qs = urllib.parse.parse_qs(parsed.query)
            threshold_km = None
            if qs.get("threshold_km"):
                try:
                    threshold_km = float(qs["threshold_km"][0])
                except ValueError:
                    threshold_km = None
            try:
                from dourmouse.world_correlation import find_correlations
                from dourmouse.world_pulse import world_pulse_geo

                self._send_json({"correlations": find_correlations(world_pulse_geo(), threshold_km)})
            except Exception as exc:  # noqa: BLE001 - honest, never a 500
                self._send_json({"correlations": [], "error": str(exc)[:200]})
        elif path == "/api/world/brief":
            # v8.20: the deterministic "what happened" overnight brief.
            try:
                from dourmouse.world_brief import generate_brief
                from dourmouse.world_pulse import world_pulse_snapshot

                self._send_json(generate_brief(world_pulse_snapshot()))
            except Exception as exc:  # noqa: BLE001 - honest, never a 500
                self._send_json({
                    "text": "Brief unavailable right now.", "mode": "template",
                    "error": str(exc)[:200],
                })
        elif path == "/api/memory":
            self._handle_memory_api()
        elif path == "/api/hands_free/status":
            # v13.4: real, LIVE status of the hands-free loop this server
            # actually started (or honestly didn't) at boot — see
            # run_server()'s own hands-free wiring. Not the same thing as
            # wakeword_status()'s dependency-capability check above (that
            # reports what COULD run; this reports what actually IS
            # running right now), a real "listening" indicator the UI can
            # poll.
            status = dict(getattr(self.server, "hands_free_status", {"enabled": False, "reason": "not started"}))
            controller = getattr(self.server, "hands_free", None)
            status["running"] = bool(controller and controller.running)
            self._send_json(status)
        elif path == "/api/memory/search":
            # v13.4: real remote read for the shared RAG database, explicit
            # user request ("move the actual rag to [the desktop], that
            # machine has more storage") -- the desktop keeps owning the
            # real SQLite file locally on its own disk (zero network-
            # SQLite risk, a real, documented corruption hazard over SMB/
            # network shares); the Mac's dourmouse.memory_store.
            # RemoteMemoryStore calls this over the network instead of
            # opening the file directly. Same real FTS5 search this
            # server already runs locally -- not a second implementation.
            self._handle_memory_remote_search()
        elif path == "/api/profile":
            # v8.14: the one-time working-style profile — status for SETTINGS.
            self._handle_profile_status()
        elif path == "/api/repo":
            # v4.1 (P6+): Project Memory — repo index status, last scan,
            # recent facts, and ?q= search (all scoped to source='repo').
            self._handle_repo_api()
        elif path == "/api/projects/imported":
            # v8.30: real projects discovered from Claude Code's and Codex
            # CLI's own on-disk session history — a source for the PROJECTS
            # bookshelf alongside its existing manual (localStorage) shelf.
            # Read-only against both tools' data; never raises (see
            # dourmouse/project_import.py for the on-disk formats).
            from dourmouse.project_import import get_imported_projects

            self._send_json(get_imported_projects())
        elif path == "/api/projects/bookkeeper":
            # world-monitor-expansion: the persisted project bookkeeper —
            # real per-project name/context/last-activity, layered on top
            # of /api/projects/imported above and incrementally refreshed
            # (see dourmouse/project_bookkeeper.py). A plain GET here is a
            # cheap file read, not a rescan; POST
            # /api/projects/bookkeeper/refresh forces one.
            from dourmouse.project_bookkeeper import get_bookkeeper

            try:
                self._send_json(get_bookkeeper())
            except Exception as exc:  # noqa: BLE001 - honest, never a 500
                self._send_json({
                    "last_refreshed": None, "projects": [], "error": str(exc)[:200],
                })
        elif path == "/api/messages":
            self._handle_messages_api()
        elif path == "/api/voice":
            # v4.1 (P7): honest voice capability report for the HUD.
            from dourmouse.voice import voice_status

            self._send_json(voice_status())
        elif path == "/api/setup":
            # v5.0: capability checklist for the SETUP panel (honest, Rule 2.2).
            self._send_json(build_setup_status(self.server))
        elif path == "/api/connections":
            # v5.3: deterministic per-account connection status (honest).
            from dourmouse.connections import check_connections

            self._send_json(check_connections())
        elif path == "/api/study/status":
            # backlog #9: honest existence check for the Study tab's real
            # resource folder — never claim it's there when it isn't.
            from dourmouse.study_agent import study_folder_status

            self._send_json(study_folder_status())
        elif path == "/api/study/files":
            # v14 (user-directed, 2026-09-08): backlog #9's Study tab
            # NEVER actually got a UI screen — study_agent.py's real
            # list/read functions existed and were chat-tool-reachable
            # only, with just this one status check ever wired to HTTP.
            # Real, direct calls (no LLM round trip) for a fast file
            # browser, same as any other data panel in this app.
            qs = urllib.parse.parse_qs(parsed.query)
            rel_path = (qs.get("path") or [""])[0]
            from dourmouse.study_agent import StudyPathError, list_study_files

            try:
                self._send_json({"ok": True, **list_study_files(rel_path)})
            except StudyPathError as exc:
                self._send_json({"ok": False, "error": str(exc)})
        elif path == "/api/study/read":
            qs = urllib.parse.parse_qs(parsed.query)
            rel_path = (qs.get("path") or [""])[0]
            from dourmouse.study_agent import StudyPathError, read_study_file

            if not rel_path:
                self._send_json({"ok": False, "error": "path is required"})
            else:
                try:
                    self._send_json({"ok": True, **read_study_file(rel_path)})
                except StudyPathError as exc:
                    self._send_json({"ok": False, "error": str(exc)})
        elif path == "/api/browser/status":
            # v5.25: browser-agent engine/state (never launches Chrome here).
            from dourmouse.browser_agent import browser_status

            self._send_json(browser_status())
        elif path == "/api/browser-pane/check":
            # Real bug found live-testing the embedded browser pane
            # (backlog #8): the frontend's only signal that a site
            # refuses to be framed was the iframe's own `load` event,
            # which fires regardless of X-Frame-Options/CSP blocking the
            # actual render -- the pane just went permanently blank with
            # no fallback ever shown. openBrowserPane() now calls this
            # BEFORE committing to the iframe; see browser_pane.py's
            # check_frameable() for the real header check and why every
            # branch stays honest rather than guessing.
            from dourmouse.browser_pane import check_frameable

            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            url = (qs.get("url") or [""])[0]
            if not url.lower().startswith(("http://", "https://")):
                self._send_json({"frameable": False, "reason": "not an http(s) URL", "checked": True})
                return
            self._send_json(check_frameable(url))
        elif path == "/api/browser-pane/proxy":
            self._handle_browser_pane_proxy()
        elif path == "/api/browser-pane/ping":
            # B-039: a proxied page says it was drawn; the console hears it as an event.
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            hub = getattr(self.server, "events_broadcast", None)
            if hub is not None:
                hub.broadcast({"type": "browser_proxy_loaded", "url": (qs.get("url") or [""])[0][:2000]})
            self.send_response(204)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
        elif path == "/api/vision/status":
            # world-monitor-expansion: honest status roll-up for the Vision
            # family (overlay/tray/wakeword/vision_bridge/proactive) — see
            # _handle_vision_status for what's real vs honestly unknown.
            self._handle_vision_status()
        elif path == "/api/browser/activity":
            # v5.25: the browser agent's activity ring buffer.
            from dourmouse.browser_agent import browser_activity

            qs = urllib.parse.parse_qs(parsed.query)
            try:
                limit = int((qs.get("limit") or ["50"])[0])
            except ValueError:
                limit = 50
            self._send_json({"activity": browser_activity(limit)})
        elif path == "/api/browser/screenshot":
            # v5.25: serve the latest browser-agent screenshot as PNG.
            from dourmouse.browser_agent import latest_screenshot

            qs = urllib.parse.parse_qs(parsed.query)
            name = (qs.get("name") or ["latest"])[0]
            shot = latest_screenshot(name)
            if shot is None:
                # Real, live-reproduced bug (Electron migration Stage E
                # testing, 2026-09-13): BaseHTTPRequestHandler.send_error's
                # message becomes the HTTP status line's reason phrase,
                # which the stdlib encodes as latin-1 (RFC 7230's
                # historical ISO-8859-1 status-line convention) — the
                # em-dash here is outside that range and raised a real
                # UnicodeEncodeError, crashing this one request's handler
                # thread (non-fatal to the server overall, but a broken
                # response every time this honest 404 fires). Plain ASCII
                # only in any send_error message from here on.
                self.send_error(404, "no browser screenshot yet - ask the agent to take one")
                return
            try:
                body = shot.read_bytes()
            except OSError:
                self.send_error(404, "screenshot unreadable")
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/images/generated":
            # 2026-09-14, user-directed: "give it the ability to ...
            # generate ... images." Serves a real generate_image() output
            # (dourmouse/image_gen.py) — same shape as the screenshot
            # route right above, sandboxed via resolve_generated_image
            # rather than a bare character allowlist (a generated
            # filename carries a real extension, unlike a screenshot's
            # fixed .png).
            from dourmouse.image_gen import resolve_generated_image

            qs = urllib.parse.parse_qs(parsed.query)
            name = (qs.get("name") or [""])[0]
            img = resolve_generated_image(name)
            if img is None:
                self.send_error(404, "no such generated image")
                return
            try:
                body = img.read_bytes()
            except OSError:
                self.send_error(404, "generated image unreadable")
                return
            mime = {
                "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
                "webp": "image/webp", "gif": "image/gif",
            }.get(img.suffix.lstrip(".").lower(), "application/octet-stream")
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/email/identity":
            # v5.25: Dourmouse's own mail identity (name, own address, SMTP).
            from dourmouse.email_identity import identity_status

            self._send_json(identity_status())
        elif path == "/api/gmail/search":
            # v8.29: COMMS is a real Gmail inbox now, not a general chat
            # dump — this calls the EXACT SAME gmail_search() the mail
            # agent's tool uses, completely unmodified, and reshapes its
            # already-real "- [date] from X | subject (uid N)" text rows
            # into JSON so the UI can render an actual message list. No LLM
            # anywhere in this path: a read-only inbox listing doesn't need
            # one, so there is no inference latency and nothing to
            # hallucinate. Deliberately read-only and un-gated, matching
            # gmail_search's own Permission.REGULAR tier — it was never
            # behind a confirmation gate as a tool either. Sending stays
            # off this endpoint entirely: gmail_send is
            # REQUIRES_CONFIRMATION, so compose+send goes through the
            # normal /api/chat + confirmation-gate flow, never a raw
            # bypass here.
            import re

            from dourmouse.google_services import gmail_search

            qs = urllib.parse.parse_qs(parsed.query)
            query = (qs.get("q") or [""])[0]
            try:
                max_results = int((qs.get("max_results") or ["20"])[0])
            except ValueError:
                max_results = 20
            # world-monitor-expansion (UX pass item 5): the "" query — the
            # "recent inbox" view COMMS opens with — reads the warm cache
            # start_gmail_inbox_warmer() keeps refreshed in the background
            # instead of paying a live IMAP round trip on every screen
            # open. A REAL search (non-empty q) always goes straight to
            # gmail_search live, below, exactly as before — caching an
            # arbitrary query was never what this item asked for. A cache
            # miss here means a genuine cold start (server just booted,
            # the warmer hasn't completed its first pass, or the warmer
            # is disabled/unconfigured) — _gmail_inbox_cache_refresh does
            # the SAME real fetch inline, once, and warms the cache for
            # every request after it.
            if not query.strip():
                cached = _gmail_inbox_cache_get(max_results)
                self._send_json(cached if cached is not None else _gmail_inbox_cache_refresh(max_results))
                return
            try:
                raw = gmail_search(query, max_results)
            except Exception as exc:  # noqa: BLE001 - IMAP/OAuth failures, reported honestly
                self._send_json({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
            else:
                rows = []
                for line in raw.splitlines():
                    m = re.match(r"^- \[(.*?)\] from (.*?) \| (.*?) \(uid (.+)\)$", line)
                    if m:
                        rows.append({
                            "date": m.group(1), "from": m.group(2),
                            "subject": m.group(3), "id": m.group(4),
                        })
                # Not every real response is a row list — "inbox is empty",
                # a NOT CONFIGURED message, or a re-auth prompt are all
                # legitimate non-row outcomes reported honestly to the UI,
                # not treated as errors.
                self._send_json({"ok": True, "rows": rows, "raw": raw if not rows else None})
        elif path == "/api/gmail/read":
            # v8.29: same discipline as /api/gmail/search — calls the real,
            # unmodified gmail_read(), read-only, no LLM, no gate (matches
            # the tool's own Permission.REGULAR tier).
            from dourmouse.google_services import gmail_read

            qs = urllib.parse.parse_qs(parsed.query)
            message_id = (qs.get("id") or [""])[0]
            if not message_id:
                self._send_json({"ok": False, "error": "id is required"})
            else:
                try:
                    text = gmail_read(message_id)
                except Exception as exc:  # noqa: BLE001
                    self._send_json({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                else:
                    self._send_json({"ok": True, "text": text})
        elif path == "/api/server":
            # Finding #113: the compute node is this Mac (the LAN Dell running
            # a 1.7B model is retired: owner's Mac-only, large-cloud-only
            # decisions). Same shape the console already reads.
            from dourmouse.compute_local import compute_status

            self._send_json(compute_status())
        elif path == "/api/world/pulse":
            # v5.27: the SELF-HOSTED world monitor (World Pulse) snapshot.
            from dourmouse.world_pulse import world_pulse_snapshot

            self._send_json(world_pulse_snapshot())
        elif path == "/api/world/sources":
            # v5.27: per-source health of the self-hosted monitor.
            from dourmouse.world_pulse import world_pulse_status

            self._send_json(world_pulse_status())
        elif path == "/api/atlas":
            # v5.4: ATLAS quant-engine panel — real telemetry + last run.
            from dourmouse.atlas.atlas_cli import atlas_panel_snapshot

            self._send_json(atlas_panel_snapshot())
        elif path == "/api/atlas-lab":
            # v5.22.1: ATLAS LAB — LLM backtesting + strategy catalog.
            from dourmouse.atlas.atlas_lab import get_state

            state = get_state()
            self._send_json({
                "ok": True,
                "strategy_count": len(state.strategies),
                "last_sync": state.last_sync,
                "sync_error": state.sync_error,
                "version": state.version,
                "backtest_queue": len(state.backtest_requests),
            })
        elif path == "/api/atlas-lab/strategies":
            from dourmouse.atlas.atlas_lab import list_strategies

            self._send_json({"ok": True, "strategies": list_strategies()})
        elif path == "/api/atlas-lab/leaderboard":
            # v5.22.6: best→worst ranked strategies for the Atlas window.
            from dourmouse.atlas.atlas_lab import leaderboard

            self._send_json({"ok": True, "leaderboard": leaderboard()})
        elif path == "/api/allhands":
            # v5.22.9: all All-Hands runs (newest first) for the window.
            from dourmouse.all_hands import default_runner

            self._send_json({"ok": True, "runs": default_runner().all_runs()})
        elif path.startswith("/api/allhands/"):
            # v5.22.9: ONE All-Hands run's live snapshot.
            from dourmouse.all_hands import default_runner

            run_id = urllib.parse.unquote(path[len("/api/allhands/"):])
            snap = default_runner().snapshot(run_id)
            if snap is None:
                self._send_json({"ok": False, "error": "run not found"}, status=404)
            else:
                self._send_json({"ok": True, "run": snap})
        elif path == "/api/atlas-lab/reports":
            from dourmouse.atlas.atlas_lab import get_reports

            self._send_json({"ok": True, "reports": get_reports()})
        elif path == "/api/atlas-lab/backtest":
            from dourmouse.atlas.atlas_lab import list_backtests

            self._send_json({"ok": True, "backtests": list_backtests()})
        elif path.startswith("/api/atlas-lab/backtest/"):
            from dourmouse.atlas.atlas_lab import get_backtest_status

            req_id = path[len("/api/atlas-lab/backtest/"):]
            result = get_backtest_status(req_id)
            if result is None:
                self._send_json({"ok": False, "error": "backtest not found"}, status=404)
            else:
                self._send_json({"ok": True, "backtest": result})
        elif path.startswith("/api/atlas-lab/strategies/"):
            from dourmouse.atlas.atlas_lab import get_strategy_detail

            strategy_id = path[len("/api/atlas-lab/strategies/"):]
            detail = get_strategy_detail(strategy_id)
            if detail is None:
                self._send_json({"ok": False, "error": "strategy not found"}, status=404)
            else:
                self._send_json({"ok": True, "strategy": detail})
        elif path == "/api/atlas-lab/proposals":
            # v8.16: strategy-proposal review queue (LLM-authored code,
            # human-gated — see atlas_proposals.py module docstring).
            from dourmouse.atlas.atlas_proposals import list_proposals

            qs = urllib.parse.parse_qs(parsed.query)
            status = (qs.get("status") or [None])[0]
            self._send_json({"ok": True, "proposals": list_proposals(status=status)})
        elif path.startswith("/api/atlas-lab/proposals/"):
            from dourmouse.atlas.atlas_proposals import get_proposal

            proposal_id = path[len("/api/atlas-lab/proposals/"):]
            proposal = get_proposal(proposal_id)
            if proposal is None:
                self._send_json({"ok": False, "error": "proposal not found"}, status=404)
            else:
                self._send_json({"ok": True, "proposal": proposal})
        elif path == "/api/atlas-lab/runs":
            from dourmouse.atlas.atlas_proposals import list_runs

            qs = urllib.parse.parse_qs(parsed.query)
            proposal_id = (qs.get("proposal_id") or [None])[0]
            self._send_json({"ok": True, "runs": list_runs(proposal_id=proposal_id)})
        elif path.startswith("/api/atlas-lab/runs/"):
            from dourmouse.atlas.atlas_proposals import get_run

            run_id = path[len("/api/atlas-lab/runs/"):]
            run = get_run(run_id)
            if run is None:
                self._send_json({"ok": False, "error": "run not found"}, status=404)
            else:
                self._send_json({"ok": True, "run": run})
        elif path == "/api/atlas-lab/generator/status":
            from dourmouse.atlas import atlas_generator as gen

            self._send_json({
                "ok": True,
                "interval_seconds": gen._GENERATOR_INTERVAL_SECONDS,
                "max_pending": gen._MAX_PENDING_GENERATED,
                "pending_generated_count": gen._pending_generated_count(),
            })
        elif path == "/api/freebuff":
            # v5.5: Freebuff Desktop panel — account, projects, threads.
            from dourmouse.freebuff_bridge import freebuff_panel_snapshot

            self._send_json(freebuff_panel_snapshot())
        elif path == "/api/neuro":
            # v5.6: Neural Orchestrator panel — honest learning state.
            from dourmouse.orch_net import status as neuro_status

            self._send_json(neuro_status())
        elif path == "/api/spotify":
            # v5.7: Spotify panel — config/linked state + now playing.
            from dourmouse.spotify_services import status as ss_status

            payload = ss_status()
            if payload.get("linked"):
                try:
                    from dourmouse.spotify_services import now_playing

                    payload["now_playing"] = now_playing()
                except Exception:  # noqa: BLE001 - honest panel, never crash
                    payload["now_playing"] = "SPOTIFY: playback read failed."
            self._send_json(payload)
        elif path == "/api/artifacts":
            # v5.8: published artifacts (markdown / table / series) for the
            # renderer panel. Optional ?id= returns one record; /clear (POST)
            # wipes the session store. Real store data, never fabricated.
            qs = urllib.parse.parse_qs(parsed.query)
            aid = (qs.get("id") or [""])[0].strip()
            store = getattr(self.server, "artifacts", None)
            if store is None:
                from dourmouse.artifacts import default_store

                store = default_store()
            if aid:
                record = store.get(aid)
                if record is None:
                    self._send_json({"error": f"no such artifact: {aid}"}, status=404)
                else:
                    self._send_json({"artifact": record})
                return
            self._send_json({"artifacts": store.list()})
        elif path == "/api/goals":
            # Phase 2 (docs/GODSPEED_ROADMAP.md): read-only inspection of the
            # persistent autonomous Goal/Task runtime. ?id=<goal_id> returns
            # one goal's full snapshot (tasks + real event history); no id
            # lists every goal, optionally filtered by ?status=. Write
            # actions (cancel/pause/approve) go through the goals subagent's
            # tools today — dedicated POST endpoints are real, tracked
            # Phase 3 UI work, not built speculatively ahead of that UI.
            from dourmouse.goals import get_goal_store

            qs = urllib.parse.parse_qs(parsed.query)
            gid = (qs.get("id") or [""])[0].strip()
            store = get_goal_store()
            if gid:
                snap = store.goal_snapshot(gid)
                if snap is None:
                    self._send_json({"error": f"no such goal: {gid}"}, status=404)
                else:
                    self._send_json({"goal": snap})
                return
            status = (qs.get("status") or [""])[0].strip().upper() or None
            self._send_json({"goals": store.list_goals(status=status)})
        elif path == "/api/security_dashboard":
            # Domain I dashboard UI (docs/COMMERCIAL_GRADE_MASTER_
            # REQUIREMENTS.md section 11, item 6, the last-scoped Domain I
            # piece after the sentry itself was proven real -- "after the
            # sentry itself is real and tested"). Reads the REAL, already-
            # computed state SentryRuntime's own background tick produced
            # (server.security_sentry.last_result) -- never triggers a
            # fresh scan on every dashboard load, since a real scan shells
            # out to several real system commands per call (sentry.py's
            # own documented cost). No runtime tick has landed yet (server
            # just started, or DOURMOUSE_SECURITY_SENTRY_LOOP=0) is an
            # honest "no scan yet" response, never a fabricated zero-risk
            # snapshot.
            from dourmouse.security.sentry import SentryStore
            from dourmouse.security.sentry import default_db as _sentry_default_db

            runtime = getattr(self.server, "security_sentry", None)
            result = runtime.last_result if runtime else None
            store = SentryStore(_sentry_default_db())
            by_severity = {"high": 0, "med": 0, "low": 0}
            findings_payload: list[dict[str, Any]] = []
            if result is not None:
                for f in result.all_findings:
                    by_severity[f.severity] = by_severity.get(f.severity, 0) + 1
                    findings_payload.append({
                        "fingerprint": f.fingerprint, "kind": f.kind, "severity": f.severity,
                        "title": f.title, "detail": f.detail,
                        "recommended_action": f.recommended_action,
                        "is_new": f in result.new_findings,
                    })
            # T-8: a risky download is a finding too (the watcher assesses it, the scan does not).
            recent_downloads = store.recent_downloads(20)
            for d in recent_downloads:
                if d.get("risk") not in ("high", "med"):
                    continue
                by_severity[d["risk"]] = by_severity.get(d["risk"], 0) + 1
                findings_payload.append({
                    "fingerprint": f"download:{str(d.get('sha256', ''))[:16]}", "kind": "risky_download",
                    "severity": d["risk"], "title": f"{d.get('kind', 'file')} {d.get('name', '')}".strip(),
                    "detail": "; ".join(d.get("reasons") or []),
                    "recommended_action": "Do not open it until you know what it is.", "is_new": False,
                })
            incidents = store.list_incidents()
            incidents_by_status = {"OPEN": 0, "INVESTIGATING": 0, "RESOLVED": 0, "ACCEPTED_RISK": 0}
            for inc in incidents:
                incidents_by_status[inc["status"]] = incidents_by_status.get(inc["status"], 0) + 1
            self._send_json({
                "scanned": result is not None,
                "last_scan_at": runtime.last_scan_at if runtime else None,
                "tick_count": runtime.tick_count if runtime else 0,
                # SEC3-9: a sentry that cannot scan says so instead of looking quiet.
                "consecutive_failed_scans": runtime.consecutive_failed_scans if runtime else 0,
                "last_scan_error": runtime.last_scan_error if runtime else None,
                "risk_score": result.risk_score if result else 0.0,
                "findings_by_severity": by_severity,
                "findings": findings_payload,
                "known_device_count": len(store.get_known_device_keys()),
                "incidents_by_status": incidents_by_status,
                "telemetry_available": result.telemetry_available if result else {},
                # Finding #110: posture by area (spec item 25: never one magic
                # number); the monitoring area comes from the latest report.
                "posture": _security_posture(findings_payload, result, recent_downloads) if result else [],
            })
        elif path == "/api/device_wiki":
            # Domain E, step 6: read-only inspection of the device wiki's
            # real persisted state (dourmouse/device_wiki/) -- the same
            # "already-tested backend, first HTTP surface over it, nothing
            # new logically" shape as /api/goals and /api/schedules.
            # ?status=SUMMARIZED|UNSUMMARIZED|MISSING filters; ?path=<exact
            # real path> returns one entry. Scans/writes go through the
            # device_wiki subagent's own chat tools -- this route never
            # triggers a real scan itself, matching /api/goals's own
            # "read-only inspection, writes go through chat tools" note.
            from dourmouse.device_wiki.store import WikiStore, default_db
            from dourmouse.device_wiki.walker import configured_roots

            qs = urllib.parse.parse_qs(parsed.query)
            wiki_path = (qs.get("path") or [""])[0].strip()
            store = WikiStore(default_db())
            if wiki_path:
                entry = store.get(wiki_path)
                if entry is None:
                    self._send_json({"error": f"no such wiki entry: {wiki_path}"}, status=404)
                else:
                    self._send_json({"entry": vars(entry)})
                return
            status = (qs.get("status") or [""])[0].strip().upper() or None
            entries = store.list_all(status=status)
            self._send_json({
                "entries": [vars(e) for e in entries],
                "configured_roots": [str(r) for r in configured_roots()],
            })
        elif path == "/api/office_log":
            # Findings #066-067: read-only inspection of the real,
            # persistent message_bus + delegate_parallel fan-out log, plus
            # the real per-agent/per-call_id dispatch event log -- the
            # durable backing for an on-demand activity/transcript view
            # that survives a server restart (message_bus itself does not).
            # ?kind=messages (default), ?kind=fanouts, or ?kind=events;
            # ?run_id=<id> scopes fanout events to one delegate_parallel
            # run; ?agent=<name> and/or ?call_id=<id> scope events to one
            # agent's whole history and/or one exact run; ?limit=<n>
            # (default 100, capped at 1000 for messages/fanouts, 2000 for
            # events).
            office_log = getattr(self.server, "office_log", None)
            if office_log is None:
                self._send_json({"error": "office_log not configured"}, status=404)
                return
            if (urllib.parse.parse_qs(parsed.query).get("meeting") or [""])[0]:
                # Finding #123 (A1): one multi-agent run as a single conversation.
                run = urllib.parse.parse_qs(parsed.query)["meeting"][0]
                self._send_json(office_log.meeting(run))
                return
            if (urllib.parse.parse_qs(parsed.query).get("meetings") or [""])[0] == "1":
                self._send_json({"meetings": office_log.recent_meetings()})
                return
            qs = urllib.parse.parse_qs(parsed.query)
            kind = (qs.get("kind") or ["messages"])[0].strip().lower()
            try:
                limit = int(qs.get("limit", ["100"])[0])
            except ValueError:
                limit = 100
            if kind == "fanouts":
                run_id = (qs.get("run_id") or [""])[0].strip() or None
                self._send_json({"fanout_events": office_log.recent_fanout_events(limit=limit, run_id=run_id)})
            elif kind == "events":
                # Finding #067: the real, on-demand transcript -- ?agent=
                # and/or ?call_id= scope it; oldest-first (a transcript
                # reads top-to-bottom, unlike the other feeds here).
                agent = (qs.get("agent") or [""])[0].strip() or None
                call_id = (qs.get("call_id") or [""])[0].strip() or None
                self._send_json({"events": office_log.transcript(agent=agent, call_id=call_id, limit=limit)})
            else:
                self._send_json({"messages": office_log.recent_messages(limit=limit)})
        elif path == "/api/audit":
            # 2026-09-18: the founding spec's own explicit audit-trail
            # requirement ("the user should be able to inspect what the
            # assistant actually did") answered globally, not per-goal --
            # goal_snapshot() above already exposed one goal's own event
            # history; this is the cross-goal view over the exact same
            # real data (goals.GoalStore.all_events / export_events_
            # markdown), never a second logging system. ?goal_id=<id>
            # scopes to one goal; ?since=<ISO-8601 timestamp, matching
            # goal_events' own stored "at" format> scopes by time;
            # ?format=markdown returns a real, human-readable report
            # instead of raw JSON events.
            from dourmouse.goals import get_goal_store

            qs = urllib.parse.parse_qs(parsed.query)
            gid = (qs.get("goal_id") or [""])[0].strip() or None
            fmt = (qs.get("format") or [""])[0].strip().lower()
            since = (qs.get("since") or [""])[0].strip() or None
            try:
                limit = int(qs.get("limit", ["500"])[0])
            except ValueError:
                limit = 500
            store = get_goal_store()
            if fmt == "markdown":
                self._send_json({
                    "markdown": store.export_events_markdown(goal_id=gid, since=since, limit=limit),
                })
                return
            events = store.goal_events(gid, limit=limit) if gid else store.all_events(since=since, limit=limit)
            self._send_json({"events": events})
        elif path == "/api/schedules":
            # 2026-09-18: the TIMETABLE screen's read half (docs/
            # COMMERCIAL_GRADE_MASTER_REQUIREMENTS.md Domain C) -- the
            # store (schedules.py) and the chat-facing tools
            # (schedule_recurring/list_schedules/cancel_schedule,
            # general_roster.py) already existed and were already tested;
            # this route is the first HTTP surface over the same real
            # data, nothing new logically. describe_spec/describe_next_run
            # computed server-side so the UI never re-derives schedule
            # date-math in JS.
            from dourmouse import schedules as schedules_module

            store = schedules_module.Schedules()
            out = []
            for entry in store.list():
                out.append({
                    **entry,
                    "schedule_description": schedules_module.describe_spec(entry.get("spec") or {}),
                    "next_run": schedules_module.describe_next_run(entry),
                })
            self._send_json({"schedules": out})
        elif path == "/api/self_extensions":
            # 2026-09-18 (Domain D): read-only listing/detail over
            # self_extensions.SelfExtensions -- the human review surface
            # for a draft agent_smith wrote. ?id= returns one draft's FULL
            # source (handler_source/test_source) so a human can actually
            # read the real code before approving, not just metadata.
            from dourmouse.self_extensions import SelfExtensions

            qs = urllib.parse.parse_qs(parsed.query)
            ext_id = (qs.get("id") or [""])[0].strip()
            store = SelfExtensions()
            if ext_id:
                entry = store.get(ext_id)
                if entry is None:
                    self._send_json({"error": f"no such draft: {ext_id}"}, status=404)
                else:
                    self._send_json({"draft": entry})
                return
            status_filter = (qs.get("status") or [""])[0].strip().upper() or None
            self._send_json({"drafts": store.list(status=status_filter)})
        elif path == "/api/security":
            # Phase 4 (docs/GODSPEED_ROADMAP.md): read-only real network/host
            # security telemetry. No write endpoint here on purpose -- this
            # subsystem is observation-only in this pass (see
            # dourmouse/security/tools.py's own docstring).
            from dourmouse.security.platform_adapter import get_system_security_state

            self._send_json(get_system_security_state())
        elif path == "/api/security/lockdown":
            # MS-13 (finding #103): blocklist, state, and what is really blocked now.
            from dourmouse.security import lockdown

            self._send_json(lockdown.status())
        elif path == "/api/security/monitoring":
            # MS-5 (finding #102): "am I being monitored?" indicators.
            from dourmouse.security.monitoring import analyze

            self._send_json(analyze())
        elif path == "/api/security/report":
            # MS-7 (finding #105): the latest saved report. Read-only: a GET
            # can be fired by any web page, so building (host probes) and
            # saving (a file write) lives behind the owner-only POST
            # /api/security/action {"action": "report"} instead (FW A-19).
            from dourmouse.security import report as _report

            self._send_json({"report": _report.latest_saved()})
        elif path == "/api/security/analyst":
            # MS-9 (finding #107): the analyst's most recent explanation.
            from dourmouse.security import analyst as _analyst

            self._send_json({"analysis": _analyst.latest()})
        elif path == "/api/security/quarantine":
            # MS-8 (finding #106): what is in quarantine (restorable).
            from dourmouse.security import response as _response

            self._send_json({"items": _response.list_quarantine()})
        elif path == "/api/alerts":
            # Finding #119: the notification center, history included.
            store = self._state()
            owner = self._state_owner()
            history = (urllib.parse.parse_qs(parsed.query).get("history") or [""])[0] == "1"
            from dourmouse.state_store import ALERT_KINDS

            self._send_json({"alerts": store.alerts(owner, include_dismissed=history)[:200],
                             "muted": store.muted_sources(owner), "sources": sorted(ALERT_KINDS)})
        elif path == "/api/security/lockdown/rules":
            # Finding #141: what the browser extension enforces (URL-path
            # blocks). Read-only and rebuilt from the blocklist on every call,
            # so the extension always applies the current lockdown state. The
            # extension sends no token: like every route here, a loopback
            # caller is trusted and the Host guard keeps web pages out.
            from dourmouse.security.extension_rules import rules_payload
            from dourmouse.security.lockdown import Blocklist

            self._send_json(rules_payload(Blocklist.load()))
        elif path == "/api/research/graph":
            # R8 (finding #129): the research graph for the RESEARCH screen;
            # ?question=<id> returns one question in full.
            from dourmouse.research_graph import view as _rview
            from dourmouse.research_graph.store import GraphStore
            from dourmouse.research_graph.store import default_db as _graph_db

            qs = urllib.parse.parse_qs(parsed.query)
            store = GraphStore(_graph_db())
            qid = (qs.get("question") or [""])[0]
            try:
                self._send_json(_rview.question_detail(store, qid) if qid else _rview.overview(store))
            except KeyError as exc:
                self._send_json({"error": str(exc)}, status=404)
        elif path == "/api/events/log":
            # R6 (finding #128): the append-only event log, read by cursor.
            qs = urllib.parse.parse_qs(parsed.query)
            log = getattr(self.server, "office_log", None)
            try:
                since = int((qs.get("since") or ["0"])[0])
            except ValueError:
                since = 0
            events = log.events_since(since, (qs.get("kind") or [""])[0], 500) if log is not None else []
            self._send_json({"events": events, "next": events[-1]["seq"] if events else since})
        elif path == "/api/standing":
            # Finding #114: what the standing agents did without being asked.
            rt = getattr(self.server, "standing_agents", None)
            self._send_json({"running": rt is not None, "agents": rt.status() if rt is not None else []})
        elif path == "/api/librarian":
            # Finding #115: the librarian's index and its (unapplied) proposals.
            from dourmouse.librarian import get_librarian

            lib = get_librarian()
            self._send_json({"stats": lib.stats(), "proposals": [
                {**p, "moves": p["moves"][:50], "move_count": len(p["moves"])} for p in lib.proposals()]})
        elif path == "/api/security/privacy":
            # Finding #112: whether privacy mode is on.
            from dourmouse.security.privacy import privacy_mode

            self._send_json({"privacy_mode": privacy_mode()})
        elif path == "/api/security/network":
            # MS-10 (finding #108): the network the watcher sees right now.
            watcher = getattr(self.server, "netwatch", None)
            ident = watcher.current if watcher is not None else None
            self._send_json({"watching": watcher is not None, "identity": ident,
                             "changes": watcher.changes if watcher is not None else 0})
        elif path == "/api/security/downloads":
            # MS-4 (finding #101): the latest Downloads assessments.
            from dourmouse.security.sentry import SentryStore, default_db

            self._send_json({"downloads": SentryStore(default_db()).recent_downloads(50)})
        elif path == "/api/state":
            # v5.14 Phase R0: the cross-device state snapshot — watchlist,
            # alerts inbox, prefs, recent activity, per-device workspaces.
            # One server, one source of truth, every device reads it.
            # v5.17: scoped to THIS request's owner — a signed-in Google user
            # sees only their own data (+ shared/system alerts); signed-out
            # clients see the shared bucket. The browser's session cookie
            # rides along on the same-origin fetch automatically.
            store = getattr(self.server, "state", None)
            if store is None:
                from dourmouse.state_store import StateStore

                store = StateStore()
            from dourmouse.state_store import SHARED_OWNER

            me = self._session_user()
            # v5.20: the offline service worker caches ONLY shared-scope
            # snapshots (X-Dourmouse-Scope: shared) — a signed-in user's
            # personal data must never be persisted in the SW cache, where
            # every client of this origin could replay it offline.
            self._send_json(
                {**store.snapshot(me or SHARED_OWNER), "me": me},
                headers={"X-Dourmouse-Scope": "shared" if me is None else "personal"},
            )
        elif path == "/api/palette":
            # v5.14 Phase R0: the command-centre index — destinations,
            # agents, and commands. Same data powers the desktop ⌘K overlay
            # and the mobile ⚡ sheet; natural-language queries can later
            # search the same index.
            self._send_json(self._build_palette())
        elif path == "/api/deeplink":
            # v5.19: deep-link navigation (dourmouse://atlas/research/...).
            # The strict allow-list parser lives SERVER-side so every
            # platform shares one gate; the response is a 302 to the
            # validated SPA hash route (or JSON with ?format=json for
            # programmatic clients). Sits AFTER the auth gate above, so it
            # is token-gated off-loopback exactly like every other API.
            self._handle_deeplink(parsed)
        elif path == "/api/version":
            # v5.19: secure self-update surface — the current version plus
            # the latest release from the signed feed (hash-verified
            # artifact). Cached server-side (6h TTL), so the HUD never
            # blocks on the network repeatedly; unset feed honestly reports
            # configured:false and never fabricates a version.
            from dourmouse.updates import check_for_updates

            self._send_json(check_for_updates().as_dict())
        elif path == "/api/mt5":
            # v8.3: MT5 paper-broker panel — subprocess-bounded snapshot so
            # the HUD poll can never hang on the terminal.
            from dourmouse.mt5_ops import mt5_panel_snapshot

            self._send_json(mt5_panel_snapshot())
        elif path == "/api/tv":
            # v8.4: TradingView bridge panel — legs, webhook URL, recent
            # signals (honest: reports configured=False without a secret).
            from dourmouse.tradingview_ops import tv_panel_snapshot

            self._send_json(tv_panel_snapshot())
        elif path == "/api/files":
            # v5.0: list uploaded files (name, size, age) newest first.
            try:
                files = []
                for f in sorted(_uploads_root().glob("*")):
                    # v13.5 (live-caught, real bug): this project (and the
                    # workspace/uploads dir it lives under) sits on an
                    # ExFAT-formatted external volume — macOS synthesizes a
                    # real "._<name>" AppleDouble sidecar file the moment
                    # ANY file is written there (no native xattr support on
                    # ExFAT). Confirmed live: uploading edge_report.pdf via
                    # a real curl POST produced BOTH edge_report.pdf AND a
                    # real "._edge_report.pdf" sitting right next to it,
                    # and this listing showed both as if they were two real
                    # uploads — the sidecar is unopenable junk, not a
                    # second file the user ever chose. Skip dotfiles.
                    if f.name.startswith("."):
                        continue
                    if f.is_file():
                        files.append(
                            {
                                "name": f.name,
                                "size": f.stat().st_size,
                                "modified": datetime.fromtimestamp(
                                    f.stat().st_mtime
                                ).isoformat(timespec="seconds"),
                            }
                        )
                self._send_json({"files": files})
            except OSError as exc:
                self._send_json({"files": [], "error": str(exc)}, status=500)
        elif path.startswith("/uploads/"):
            # v5.0: serve an uploaded file back (sandboxed to the uploads root).
            rel = urllib.parse.unquote(path[len("/uploads/"):])
            if not _UPLOAD_NAME_RE.match(rel):
                self.send_error(400, "bad upload name")
                return
            target = (_uploads_root() / rel).resolve()
            try:
                target.relative_to(_uploads_root().resolve())
            except ValueError:
                self.send_error(400, "bad upload name")
                return
            if not target.is_file():
                self.send_error(404, "no such upload")
                return
            body = target.read_bytes()
            self.send_response(200)
            self.send_header(
                "Content-Type",
                "application/octet-stream",
            )
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/pdf/info":
            # v13.5, Vision OS "GPU-accelerated technical document reader"
            # (dourmouse/pdf_reader.py — real PDFium, see that module's own
            # docstring for what's real vs explicitly not built/Marker).
            # Sandboxed to the uploads root, SAME whitelist+resolve+
            # relative_to pattern as the /uploads/ handler right above.
            from dourmouse.pdf_reader import pdf_info

            qs = urllib.parse.parse_qs(parsed.query)
            name = (qs.get("name") or [""])[0].strip()
            target = _sandboxed_upload_path(name)
            if target is None:
                self._send_json({"ok": False, "error": "bad file name"}, status=400)
                return
            self._send_json(pdf_info(target))
        elif path == "/api/pdf/text":
            from dourmouse.pdf_reader import page_text

            qs = urllib.parse.parse_qs(parsed.query)
            name = (qs.get("name") or [""])[0].strip()
            target = _sandboxed_upload_path(name)
            if target is None:
                self._send_json({"text": "", "error": "bad file name"}, status=400)
                return
            try:
                page = int((qs.get("page") or ["0"])[0])
            except ValueError:
                self._send_json({"text": "", "error": "bad page number"}, status=400)
                return
            self._send_json({"text": page_text(target, page)})
        elif path == "/api/pdf/page.png":
            from dourmouse.pdf_reader import render_page_png

            qs = urllib.parse.parse_qs(parsed.query)
            name = (qs.get("name") or [""])[0].strip()
            target = _sandboxed_upload_path(name)
            if target is None:
                self.send_error(400, "bad file name")
                return
            try:
                page = int((qs.get("page") or ["0"])[0])
            except ValueError:
                self.send_error(400, "bad page number")
                return
            try:
                png_bytes = render_page_png(target, page)
            except RuntimeError as exc:
                self.send_error(404, str(exc))
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(png_bytes)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(png_bytes)
        elif path == "/api/files/pdf-info":
            # 2026-09-14 (real file-preview panel): the general,
            # arbitrary-absolute-path counterpart to /api/pdf/info above
            # -- same real pdf_reader.pdf_info(), a real
            # open_path-trust-level sandbox (_sandboxed_preview_path)
            # instead of the uploads-only one. CORS-explicit (see
            # _send_json_cors's own docstring): fetched from INSIDE the
            # sandboxed pane iframe, whose opaque origin makes this a
            # real cross-origin request as far as the browser is
            # concerned, even though it's this exact same server.
            from dourmouse.pdf_reader import pdf_info

            qs = urllib.parse.parse_qs(parsed.query)
            target = _sandboxed_preview_path((qs.get("path") or [""])[0])
            if target is None or target.suffix.lower() != ".pdf":
                self._send_json_cors({"ok": False, "error": "bad or missing pdf path"}, status=400)
                return
            self._send_json_cors({"ok": True, **pdf_info(target)})
        elif path == "/api/files/pdf-page.png":
            from dourmouse.pdf_reader import render_page_png

            qs = urllib.parse.parse_qs(parsed.query)
            target = _sandboxed_preview_path((qs.get("path") or [""])[0])
            if target is None or target.suffix.lower() != ".pdf":
                self._send_error_cors(400, "bad or missing pdf path")
                return
            try:
                page = int((qs.get("page") or ["0"])[0])
            except ValueError:
                self._send_error_cors(400, "bad page number")
                return
            try:
                png_bytes = render_page_png(target, page)
            except RuntimeError as exc:
                self._send_error_cors(404, str(exc))
                return
            self._send_bytes_cors(png_bytes, "image/png")
        elif path == "/api/files/image":
            # Raw image bytes for an arbitrary already-open_path-trusted
            # path -- no page rendering needed, just serve the file.
            qs = urllib.parse.parse_qs(parsed.query)
            target = _sandboxed_preview_path((qs.get("path") or [""])[0])
            if target is None or target.suffix.lower() not in _PREVIEWABLE_IMAGE_EXTS:
                self._send_error_cors(400, "bad or missing image path")
                return
            content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            self._send_bytes_cors(target.read_bytes(), content_type)
        elif path == "/api/files/text-view":
            # Phase J: read-only viewer for txt/md/csv/json/code. Secret
            # files are refused here, not just in the tool.
            qs = urllib.parse.parse_qs(parsed.query)
            target = _text_view_path((qs.get("path") or [""])[0])
            if target is None:
                self._send_error_cors(400, "bad, missing, unsupported or protected text path")
                return
            self._send_bytes_cors(_render_text_view(target), "text/html; charset=utf-8")
        elif path == "/api/player/now":
            with _PLAYER_LOCK:
                self._send_json({"ok": True, **{k: _PLAYER_STATE[k] for k in ("path", "kind", "opened_at", "last_command")}})
        elif path == "/api/files/media":
            # 2026-09-23 (OS-1). The audio/video counterpart to
            # /api/files/image above: same _sandboxed_preview_path trust
            # boundary (an absolute path open_path could already hand to the
            # real OS `open`), but streamed with real byte-range support
            # instead of read into memory -- see _send_media_file for why
            # that is a requirement rather than an optimisation for media.
            qs = urllib.parse.parse_qs(parsed.query)
            target = _sandboxed_preview_path((qs.get("path") or [""])[0])
            if target is not None and target.suffix.lower() in _CONVERTIBLE_MEDIA_EXTS:
                from dourmouse.media_convert import ensure_playable

                job = ensure_playable(target)
                if job["state"] == "ready":
                    self._send_media_file(Path(job["path"]), job["content_type"])
                else:  # converting (202, poll /api/files/media-status) or failed (415)
                    self._send_json_cors(job, status=202 if job["state"] == "converting" else 415)
                return
            if target is None or target.suffix.lower() not in _PREVIEWABLE_MEDIA_EXTS:
                self._send_error_cors(400, "bad or missing media path")
                return
            self._send_media_file(target, _MEDIA_CONTENT_TYPES[target.suffix.lower()])
        elif path == "/api/files/media-status":
            # OS-10 (finding #117): conversion progress for the player.
            from dourmouse.media_convert import ensure_playable, sidecar_subtitles

            qs = urllib.parse.parse_qs(parsed.query)
            target = _sandboxed_preview_path((qs.get("path") or [""])[0])
            if target is None:
                self._send_json_cors({"state": "failed", "error": "bad or missing media path"}, status=400)
                return
            job = ({"state": "ready", "route": "native"} if target.suffix.lower() in _PREVIEWABLE_MEDIA_EXTS
                   else ensure_playable(target))
            job.pop("path", None)
            job.pop("pid", None)
            job["subtitles"] = [{"label": s["label"], "url": "/api/files/subtitle.vtt?path=" + urllib.parse.quote(s["path"])}
                                for s in sidecar_subtitles(target)]
            self._send_json_cors(job)
        elif path == "/api/files/subtitle.vtt":
            # A sidecar .srt/.vtt next to a media file, served as WebVTT.
            from dourmouse.media_convert import subtitle_vtt

            qs = urllib.parse.parse_qs(parsed.query)
            raw = (qs.get("path") or [""])[0]
            try:
                sub = Path(raw).expanduser().resolve()
            except (OSError, RuntimeError):
                sub = None
            if sub is None or sub.suffix.lower() not in (".srt", ".vtt") or not sub.is_file():
                self._send_error_cors(400, "bad or missing subtitle path")
                return
            self._send_bytes_cors(subtitle_vtt(sub).encode("utf-8"), "text/vtt; charset=utf-8")
        elif path == "/api/study/pdf-info":
            # Same real preview mechanism, sandboxed to the study folder
            # (study_agent._resolve_within_root, already real and
            # tested) instead of an arbitrary absolute path -- for
            # study.html's own preview pane, whose real content is
            # mostly scanned-image PDFs (see study_agent.py's own
            # read_study_file docstring for why text extraction alone
            # was never enough here). CORS-explicit, same reason as
            # /api/files/pdf-info above.
            from dourmouse.pdf_reader import pdf_info
            from dourmouse.study_agent import StudyPathError, _resolve_within_root

            qs = urllib.parse.parse_qs(parsed.query)
            rel_path = (qs.get("path") or [""])[0]
            try:
                target = _resolve_within_root(rel_path)
            except StudyPathError as exc:
                self._send_json_cors({"ok": False, "error": str(exc)}, status=400)
                return
            if not target.is_file() or target.suffix.lower() != ".pdf":
                self._send_json_cors({"ok": False, "error": f"not a PDF file: {rel_path!r}"}, status=400)
                return
            self._send_json_cors({"ok": True, **pdf_info(target)})
        elif path == "/api/study/pdf-page.png":
            from dourmouse.pdf_reader import render_page_png
            from dourmouse.study_agent import StudyPathError, _resolve_within_root

            qs = urllib.parse.parse_qs(parsed.query)
            rel_path = (qs.get("path") or [""])[0]
            try:
                target = _resolve_within_root(rel_path)
            except StudyPathError as exc:
                self._send_error_cors(400, str(exc))
                return
            if not target.is_file() or target.suffix.lower() != ".pdf":
                self._send_error_cors(400, f"not a PDF file: {rel_path!r}")
                return
            try:
                page = int((qs.get("page") or ["0"])[0])
            except ValueError:
                self._send_error_cors(400, "bad page number")
                return
            try:
                png_bytes = render_page_png(target, page)
            except RuntimeError as exc:
                self._send_error_cors(404, str(exc))
                return
            self._send_bytes_cors(png_bytes, "image/png")
        elif path == "/api/study/image":
            from dourmouse.study_agent import StudyPathError, _resolve_within_root

            qs = urllib.parse.parse_qs(parsed.query)
            rel_path = (qs.get("path") or [""])[0]
            try:
                target = _resolve_within_root(rel_path)
            except StudyPathError as exc:
                self._send_error_cors(400, str(exc))
                return
            if not target.is_file() or target.suffix.lower() not in _PREVIEWABLE_IMAGE_EXTS:
                self._send_error_cors(400, f"not an image file: {rel_path!r}")
                return
            content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            self._send_bytes_cors(target.read_bytes(), content_type)
        elif path == "/api/gdelt/graph":
            # v13.6, Vision OS "real-time global event ingestion + kinetic
            # knowledge graph" (dourmouse/gdelt_graph.py — real GDELT GKG
            # 2.1, see that module's own docstring for scope). Read-only
            # snapshot of the shared, continuously-updated graph — never
            # blocks on a live fetch, always returns whatever the
            # background poller has already ingested (honestly empty
            # right after boot until its first cycle completes).
            from dourmouse.gdelt_graph import get_graph

            qs = urllib.parse.parse_qs(parsed.query)
            try:
                limit = int((qs.get("limit") or ["150"])[0])
            except ValueError:
                limit = 150
            self._send_json(get_graph().snapshot(limit_nodes=limit))
        elif path == "/api/gdelt/status":
            from dourmouse.gdelt_graph import graph_status

            self._send_json(graph_status())
        elif path == "/api/git/log":
            # v13.6, Vision OS item 9's safe subset — real, read-only
            # history of DOURMOUSE'S OWN repo (never arbitrary user
            # files, never a mutating git call — see git_timetravel.py's
            # own docstring for the deliberate scope boundary).
            from dourmouse.git_timetravel import log as git_log

            qs = urllib.parse.parse_qs(parsed.query)
            try:
                limit = int((qs.get("limit") or ["50"])[0])
            except ValueError:
                limit = 50
            file_filter = (qs.get("path") or [""])[0].strip() or None
            self._send_json(git_log(_PROJECT_ROOT, limit=limit, path=file_filter))
        elif path == "/api/git/diff":
            from dourmouse.git_timetravel import diff as git_diff

            qs = urllib.parse.parse_qs(parsed.query)
            commit_hash = (qs.get("hash") or [""])[0].strip()
            self._send_json(git_diff(_PROJECT_ROOT, commit_hash))
        elif path == "/api/git/changed_files":
            from dourmouse.git_timetravel import changed_files as git_changed_files

            qs = urllib.parse.parse_qs(parsed.query)
            commit_hash = (qs.get("hash") or [""])[0].strip()
            self._send_json(git_changed_files(_PROJECT_ROOT, commit_hash))
        elif path == "/api/git/file_at":
            from dourmouse.git_timetravel import file_at as git_file_at

            qs = urllib.parse.parse_qs(parsed.query)
            commit_hash = (qs.get("hash") or [""])[0].strip()
            file_path = (qs.get("path") or [""])[0].strip()
            self._send_json(git_file_at(_PROJECT_ROOT, commit_hash, file_path))
        elif path == "/api/semantic/graph":
            # v13.6, Vision OS item 2 ("Qdrant + Ollama embeddings,
            # semantic-proximity gravity clustering physics") —
            # dourmouse/semantic_graph.py, real local Qdrant + the
            # existing Ollama embedding cache, applied to the real
            # memory store. server.memory can be a RemoteMemoryStore
            # (no local fact_embeddings cache to build against) —
            # reported honestly rather than attempted.
            from dourmouse.semantic_graph import build_semantic_graph

            if not isinstance(self.server.memory, MemoryStore):
                self._send_json({
                    "ok": False, "nodes": [], "edges": [],
                    "error": "NOT CONFIGURED: semantic clustering needs a local memory store (this server is using a remote one)",
                })
                return
            self._send_json(build_semantic_graph(self.server.memory, _uploads_root().parent))
        elif path == "/api/semantic/status":
            from dourmouse.memory_embed import embed_enabled
            from dourmouse.semantic_graph import semantic_graph_available

            self._send_json({
                "qdrant_available": semantic_graph_available(),
                "embed_enabled": embed_enabled(),
                "local_memory_store": isinstance(self.server.memory, MemoryStore),
            })
        elif path == "/api/usage":
            # v13.6: real, persisted Claude + Ollama usage totals — see
            # dourmouse/usage_tracker.py's own docstring for exactly
            # what's real (Claude: real cost+tokens from the CLI's own
            # result event) vs. honestly not attempted (a fabricated
            # Ollama dollar figure).
            from dourmouse.usage_tracker import get_totals

            self._send_json(get_totals())
        elif path == "/api/speech":
            # v4.1 (P7): GET = local TTS, returns audio/wav bytes.
            qs = urllib.parse.parse_qs(parsed.query)
            text = (qs.get("text") or [""])[0].strip()
            if not text:
                self._send_json(
                    {"configured": True, "error": "missing ?text= parameter"},
                    status=400,
                )
                return
            from dourmouse.voice import VoiceNotConfiguredError, text_to_speech

            try:
                wav = text_to_speech(text)
            except VoiceNotConfiguredError as exc:
                self._send_json({"configured": False, "error": f"NOT CONFIGURED: {exc}"})
                return
            except ValueError as exc:
                self._send_json({"configured": True, "error": str(exc)}, status=400)
                return
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(wav)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(wav)
        else:
            self.send_error(404, "not found")

    def _do_POST(self):  # noqa: N802
        if not self._guard():
            return
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/login":
            # v4.0: token exchange — sets the dourmouse_session cookie.
            self._handle_login()
            return
        if parsed.path == "/api/phone/pair/finish":
            # Mobile Dourmouse: a phone with a one-time code has no token yet. The code is the credential.
            if not self._os_api("POST", parsed):
                self._send_json({"ok": False, "error": "phone pairing is unavailable"}, status=503)
            return
        if parsed.path == "/api/auth/logout":
            # v5.15: end the Google user session (pre-auth so a signed-out
            # client can always clear its cookie).
            self._handle_auth_logout()
            return
        if parsed.path.startswith("/api/setup/"):
            # v8.9 first-run setup. PRE-auth by necessity: on a fresh install
            # there is no configuration yet, so requiring a session here would
            # lock the user out of the screen that exists to configure them.
            # Bounded by design — the handler writes only an ALLOWLISTED set
            # of config keys, and the server binds loopback only.
            # Finding #157: "only loopback" stopped being true (a network bind
            # with an access token is a supported mode), and these routes
            # rewrite the config file. The login applies here too: the desktop
            # app is a loopback client and stays open, a network client needs
            # the token.
            if not self._authorized():
                self._send_unauthorized()
                return
            if not _Handler._owner_gate(self, parsed.path):
                return
            self._handle_setup(parsed.path)
            return
        if not self._authorized():
            self._send_unauthorized()
            return
        # Phase H, A5: approvals, settings, the app-driving allow list and the
        # security switches need the app window's per-launch secret when the
        # owner gate is enforced. Checked before any handler, os_api included.
        # (Called through the class so a stand-in handler that borrows
        # _do_POST, as some tests use, needs nothing more.)
        if not _Handler._owner_gate(self, parsed.path):
            return
        if self._os_api("POST", parsed):
            return
        if parsed.path == "/api/deeplink":
            # v5.20: programmatic deep-link navigation (the desktop shell's
            # already-running path): allow-list parsed server-side, then a
            # validated `navigate` SSE broadcast so the open window routes
            # without a browser. Never executes anything.
            self._handle_deeplink_post()
        elif parsed.path == "/api/chat":
            self._handle_chat()
        elif parsed.path == "/api/confirm":
            self._handle_confirm()
        elif parsed.path == "/api/messages":
            self._handle_messages_post()
        elif parsed.path == "/api/security/action":
            # Finding #109: the console's security actions (lockdown, response
            # actions, report, diagnose). The page confirms before each one.
            from dourmouse.security.web_actions import handle_action

            body = self._read_json_body()
            if body.get("action") == "scan":
                # Needs this server's own sentry, so it is handled here (#110).
                sentry = getattr(self.server, "security_sentry", None)
                if sentry is None:
                    self._send_json({"ok": False, "error": "the security sentry is not running"})
                else:
                    scanned = sentry.run_one_tick_now("manual")
                    self._send_json({"ok": True, "findings": len(scanned.all_findings),
                                     "new": len(scanned.new_findings)})
            else:
                self._send_json(handle_action(body))
        elif parsed.path == "/api/attention/dismiss":
            body = self._read_json_body()
            try:
                item_id = int(body.get("id"))
            except (TypeError, ValueError):
                self._send_json({"ok": False, "detail": "id must be an integer"})
            else:
                # v14 (user-directed, 2026-09-11): acknowledge=true also
                # teaches the system this screen's zero-tool answers are
                # fine — see AttentionQueue.dismiss's own docstring.
                acknowledge = bool(body.get("acknowledge"))
                ok = self.server.attention.dismiss(item_id, acknowledge=acknowledge)
                self._send_json({"ok": ok})
        elif parsed.path == "/api/role":
            self._handle_role()
        elif parsed.path == "/api/settings/orchestrator-model":
            # world-monitor-expansion: persists the orchestrator's chosen
            # model (see config.save_orchestrator_model_setting). Behind
            # the normal auth gate above, unlike /api/setup/* — this is a
            # post-first-run settings change, not the bootstrap flow.
            self._handle_orchestrator_model_post()
        elif parsed.path == "/api/settings/grounded-mode":
            # v13: persists the Grounded Mode toggle (see
            # config.save_grounded_mode_setting). Same post-first-run
            # settings-change auth posture as the orchestrator-model POST.
            self._handle_grounded_mode_post()
        elif parsed.path == "/api/settings/features":
            # OS-8.3 (finding #120): save one background switch.
            from dourmouse.settings_registry import save_feature

            body = self._read_json_body()
            try:
                self._send_json(save_feature(str(body.get("key") or ""), body.get("value")))
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)
        elif parsed.path == "/api/settings/auto-approve":
            # 2026-09-14: persists the "skip confirmations" toggle (see
            # config.save_auto_approve_setting). Same post-first-run
            # settings-change auth posture as the orchestrator-model POST.
            self._handle_auto_approve_post()
        elif parsed.path == "/api/settings/app-control-dry-run":
            # v14 (user-directed, 2026-09-08): persists the App Control
            # Dry Run toggle (see config.save_app_control_dry_run_setting).
            self._handle_app_control_dry_run_post()
        elif parsed.path == "/api/settings/api-keys":
            # v14 (user-directed, 2026-09-12): persists one BYOK API key
            # (see config.save_api_key_setting).
            self._handle_api_keys_post()
        elif parsed.path == "/api/settings/claude-front-mode":
            # persists the Claude-front-mode toggle (see
            # config.save_claude_front_mode_setting). Same post-first-run
            # settings-change auth posture as the orchestrator-model POST.
            self._handle_claude_front_mode_post()
        elif parsed.path == "/api/settings/google-full-scopes":
            # persists the Google full-scopes toggle (see
            # config.save_google_oauth_full_scopes_setting) — real,
            # discoverable Settings-panel replacement for what used to be
            # a silent .env edit + restart.
            self._handle_google_full_scopes_post()
        elif parsed.path == "/api/vision/kill-switch":
            # world-monitor-expansion: a REAL toggle for dourmouse/tray.py's
            # privacy kill switch, reachable from the browser console even
            # when the native tray icon process isn't running — writes the
            # exact same shared state file every module in the Vision family
            # reads (dourmouse.tray.load_state/save_state), so a flip here
            # is honored everywhere, not a second competing notion of state.
            self._handle_vision_kill_switch_post()
        elif parsed.path == "/api/voice/command":
            # world-monitor-expansion: parses one utterance against the
            # Vision workspace's bounded voice-command grammar (see
            # dourmouse/voice_commands.py). Read-only/stateless — never
            # performs the action itself.
            self._handle_voice_command_post()
        elif parsed.path == "/api/feedback":
            self._handle_feedback()
        elif parsed.path == "/api/speech":
            # v4.1 (P7): POST = local STT; raw audio bytes in the body.
            self._handle_speech_stt()
        elif parsed.path == "/api/repo/scan":
            # v4.1 (P6+): re-index the ATLAS repo (idempotent) + persist meta.
            self._handle_repo_scan()
        elif parsed.path == "/api/upload":
            # v5.0: raw-body file upload into the sandboxed uploads root.
            self._handle_upload()
        elif parsed.path == "/api/browser-pane/open":
            # 2026-09-14, real live-caught bug: open_browser_pane
            # (general_roster.py) used to post directly to
            # get_browser_pane_requests(), a module-level singleton --
            # correct only when the caller runs in THIS process. Claude
            # CLI tool calls run inside a freshly-spawned MCP bridge
            # subprocess (mcp_bridge.py) or code_backends.py's own
            # subprocess, each with its OWN separate Python process and
            # therefore its OWN separate, unwired singleton -- the event
            # was created and immediately dropped on the floor (zero
            # observers), while the tool's own return text unconditionally
            # claimed success. Confirmed live: two real attempts through
            # Claude CLI never produced a real "browser_pane_open" SSE
            # event, verified by capturing the actual /api/events stream
            # while background agent_activity events came through fine on
            # the same connection.
            #
            # Real fix: the tool now makes a real HTTP call back to THIS
            # server instead of touching the singleton directly, so it
            # works identically whether the caller is in-process (Ollama's
            # own tool-calling loop) or a genuinely separate subprocess
            # (Claude CLI / Codex) -- one code path for both, no
            # process-detection branching.
            body = self._read_json_body()
            url = (body.get("url") or "").strip()
            # 2026-09-23 (OS-1): a ROOT-RELATIVE path is now accepted alongside
            # a full http(s) URL, and is the right shape for this app's own
            # pages. open_file_preview used to hand the pane an absolute
            # "http://127.0.0.1:<port>/file_preview.html?..." even though the
            # pane lives in a page the user may have loaded as "localhost" --
            # two different origins to a browser, which made framing our own
            # page a genuine cross-origin embed for no reason. A relative URL
            # resolves against the console's own origin, so the pane frames a
            # same-origin document: no opaque origin, and the pane's own
            # back/forward buttons (which its code already notes cannot reach
            # cross-origin history) start working for previews.
            #
            # "//host/path" is deliberately refused: it looks relative but is
            # protocol-relative, i.e. a DIFFERENT origin, and treating it as
            # same-origin would be exactly the kind of quiet mistake this
            # check exists to prevent.
            is_relative = url.startswith("/") and not url.startswith("//")
            if not is_relative and not url.lower().startswith(("http://", "https://")):
                self._send_json(
                    {"ok": False, "error": "url must be a real http(s) URL or a root-relative path"},
                    status=400,
                )
                return
            # self.server.browser_pane_requests, not a fresh
            # get_browser_pane_requests() call -- run_server() wires the
            # SAME instance here at startup (defaulting to the global
            # singleton when no explicit one was injected), and tests
            # inject their own instance via run_server's own
            # browser_pane_requests= parameter. Calling the bare getter
            # here would bypass that injection and silently talk to a
            # different, non-test instance.
            self.server.browser_pane_requests.request_open(url)
            _record_player_open(url)
            self._send_json({"ok": True})
        elif parsed.path == "/api/player/control":
            # Phase J: player_play / player_pause / player_seek. Broadcast as a
            # player_control event over the same SSE hub as browser_pane_open.
            # No ui page listens for it yet and the sandboxed player cannot
            # acknowledge, so this reports what was SENT, never that it played.
            body = self._read_json_body()
            action = str(body.get("action") or "").strip().lower()
            if action not in ("play", "pause", "seek"):
                self._send_json({"ok": False, "error": "action must be play, pause or seek"}, status=400)
                return
            event: dict[str, Any] = {"type": "player_control", "action": action}
            if action == "seek":
                try:
                    seconds = float(body.get("seconds"))
                except (TypeError, ValueError):
                    seconds = -1.0
                if not (seconds >= 0 and seconds < 1e9):
                    self._send_json({"ok": False, "error": "seek needs 'seconds' >= 0"}, status=400)
                    return
                event["seconds"] = seconds
            with _PLAYER_LOCK:
                path_now = _PLAYER_STATE["path"]
                if not path_now:
                    self._send_json(
                        {"ok": False, "error": "nothing is open in the player; open a file with open_file_preview first"},
                        status=409,
                    )
                    return
                _PLAYER_STATE["last_command"] = {k: v for k, v in event.items() if k != "type"}
            event["path"] = path_now
            hub = getattr(self.server, "events_broadcast", None)
            if hub is not None:
                hub.broadcast(event)
            self._send_json({
                "ok": True, "path": path_now,
                "note": "The console page has no player_control listener yet, so the player may not react.",
            })
        elif parsed.path == "/api/rag/upload":
            # v13.4: real user request — "a page where files can be
            # uploaded to the shared rag database". Same raw-body upload
            # contract as /api/upload (name query param, size cap, sandbox
            # write), then ADDITIONALLY extracts real text and remembers
            # it into the shared MemoryStore — reusing bulk_ingest.py's
            # own extraction (one extractor, not a second one for the
            # manual-upload path vs the bulk laptop/Drive scan).
            self._handle_rag_upload()
        elif parsed.path == "/api/tasks":
            # v5.x: HUD task intake — deterministic CRUD into the same
            # workspace/tasks.json the tasks agent owns.
            body = self._read_json_body()
            title = (body.get("title") or "").strip()
            if not title:
                self._send_json({"ok": False, "error": "title is required"}, status=400)
                return
            from dourmouse.live_feeds import add_task

            try:
                task = add_task(title)
            except RuntimeError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)
                return
            self._send_json({"ok": True, "task": task})
        elif parsed.path == "/api/projects/bookkeeper/refresh":
            # world-monitor-expansion: force the incremental refresh
            # described in dourmouse/project_bookkeeper.py — real work
            # only for projects whose last_active moved since the last
            # persisted checkpoint; everything else is served from the
            # persisted record as-is.
            from dourmouse.project_bookkeeper import refresh as refresh_bookkeeper

            try:
                self._send_json({"ok": True, **refresh_bookkeeper()})
            except Exception as exc:  # noqa: BLE001 - honest, never a 500
                self._send_json({"ok": False, "error": str(exc)[:200]}, status=500)
        elif parsed.path == "/api/projects/create":
            # v13.4: real create on the PROJECTS bookshelf, explicit user
            # request. Same deterministic-CRUD shape as /api/world/regions
            # above — no LLM in this path, real validation errors come
            # back as 400 with the honest reason.
            body = self._read_json_body()
            from dourmouse.project_bookkeeper import create_project

            try:
                # path is now optional (backlog #10) — create_project()
                # auto-creates a real directory under the user's
                # Documents folder when omitted.
                record = create_project(
                    name=body.get("name") or "",
                    path=body.get("path") or "",
                    description=body.get("description") or "",
                )
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)
                return
            self._send_json({"ok": True, "project": record})
        elif parsed.path == "/api/projects/open":
            # backlog #10: "the projects can't be opened" — the real,
            # missing write path. See project_bookkeeper.open_project's
            # own docstring for the honest scope note (validates + bumps
            # last_active; does not yet route into a dedicated workspace
            # view).
            body = self._read_json_body()
            from dourmouse.project_bookkeeper import open_project

            try:
                record = open_project(path=body.get("path") or "")
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)
                return
            self._send_json({"ok": True, "project": record})
        elif parsed.path == "/api/projects/delete":
            # POST, not DELETE — this server implements do_GET/do_POST
            # only, matching every other mutating action in this file
            # (see /api/world/regions/delete's own comment).  "Delete"
            # here means stop tracking on the bookshelf — see
            # project_bookkeeper.delete_project's own docstring for why
            # this never touches the real directory or its session files.
            body = self._read_json_body()
            path = (body.get("path") or "").strip()
            if not path:
                self._send_json({"ok": False, "error": "path is required"}, status=400)
                return
            from dourmouse.project_bookkeeper import delete_project

            removed = delete_project(path)
            self._send_json({"ok": True, "removed": removed})
        elif parsed.path == "/api/world/regions":
            # v8.20 watch regions: create. Same deterministic-CRUD shape as
            # /api/tasks above — no LLM in this path, real validation errors
            # come back as 400 with the honest reason, never silently
            # clamped or guessed.
            body = self._read_json_body()
            from dourmouse.world_watch_regions import add_region

            try:
                region = add_region(
                    name=(body.get("name") or "").strip(),
                    min_lat=body.get("min_lat"), max_lat=body.get("max_lat"),
                    min_lon=body.get("min_lon"), max_lon=body.get("max_lon"),
                )
            except (ValueError, TypeError) as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)
                return
            except RuntimeError as exc:  # the region file cannot be read: nothing was changed
                self._send_json({"ok": False, "error": str(exc)}, status=409)
                return
            self._send_json({"ok": True, "region": region})
        elif parsed.path == "/api/world/regions/delete":
            # v8.20 watch regions: delete. POST, not DELETE — this server
            # implements do_GET/do_POST only, matching every other mutating
            # action in this file.
            body = self._read_json_body()
            region_id = (body.get("id") or "").strip()
            if not region_id:
                self._send_json({"ok": False, "error": "id is required"}, status=400)
                return
            from dourmouse.world_watch_regions import delete_region

            try:
                deleted = delete_region(region_id)
            except RuntimeError as exc:  # the region file cannot be read: nothing was changed
                self._send_json({"ok": False, "error": str(exc)}, status=409)
                return
            self._send_json({"ok": True, "deleted": deleted})
        elif parsed.path == "/api/push-notify":
            # v8.2: external watchers (tools/watch_dourmouse.py) surface a
            # real event into the AGENT COMMS bus — e.g. an upstream push
            # to the dourmouse repo. Loopback-facing; the watcher runs on
            # 127.0.0.1. Real event, never fabricated (Rule 2.1).
            self._handle_push_notify()
        elif parsed.path == "/api/tv-webhook":
            # v8.4: TradingView alert webhook — TradingView POSTs alert
            # messages here (form-encoded payload= OR raw JSON). Parses,
            # validates the TV_WEBHOOK_SECRET when configured, persists to
            # workspace/tv_signals.jsonl and broadcasts to the COMMS bus.
            self._handle_tv_webhook()
        elif parsed.path == "/api/atlas/run":
            # v5.4: start one managed ATLAS command (single-flight).
            self._handle_atlas_run()
        elif parsed.path == "/api/atlas-lab/sync":
            # v5.22.1: force a GitHub sync of the strategy lab.
            from dourmouse.atlas.atlas_lab import sync

            result = sync()
            self._send_json(result)
        elif parsed.path == "/api/allhands":
            # v5.22.9: start an All-Hands run from the window / HUD button.
            from dourmouse.all_hands import start_all_hands

            body = self._read_json_body()
            goal = (body.get("goal") or "").strip()
            if not goal:
                self._send_json({"ok": False, "error": "goal is required"}, status=400)
                return
            run_id = start_all_hands(goal, owner=self._session_user())
            self._send_json({"ok": True, "run_id": run_id})
        elif parsed.path == "/api/atlas-lab/backtest":
            # v5.22.1: submit a prompt-driven backtest.
            from dourmouse.atlas.atlas_lab import submit_backtest

            body = self._read_json_body()
            prompt = (body.get("prompt") or "").strip()
            if not prompt:
                self._send_json({"ok": False, "error": "prompt is required"}, status=400)
                return
            pair = (body.get("pair") or "").strip() or "EURUSD"  # an unposted pair defers to the prompt (finding #181)
            try:
                result = submit_backtest(prompt, pair=pair)
                self._send_json({"ok": True, **result})
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=500)
        elif parsed.path == "/api/atlas-lab/proposals":
            # v8.16: idea -> LLM-authored strategy code, queued for review.
            # Synchronous (the LLM call is the only latency, ~5-30s — same
            # order as any chat response, no background thread needed).
            from dourmouse.atlas.atlas_proposals import propose_from_idea

            body = self._read_json_body()
            prompt = (body.get("prompt") or "").strip()
            if not prompt:
                self._send_json({"ok": False, "error": "prompt is required"}, status=400)
                return
            source = (body.get("source") or "chat").strip()
            try:
                proposal = propose_from_idea(prompt, source=source)
                self._send_json({"ok": True, "proposal": proposal})
            except (RuntimeError, ValueError) as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=500)
        elif parsed.path.startswith("/api/atlas-lab/proposals/") and parsed.path.endswith("/approve"):
            # Execution can take up to 90s (sandboxed subprocess) — this
            # returns a "running" placeholder immediately; poll
            # /api/atlas-lab/runs/<id> for the real result.
            from dourmouse.atlas.atlas_proposals import approve_and_run_async

            proposal_id = parsed.path[len("/api/atlas-lab/proposals/"):-len("/approve")]
            body = self._read_json_body()
            target = (body.get("target") or "local").strip()
            try:
                run = approve_and_run_async(proposal_id, target=target)
                self._send_json({"ok": True, "run": run})
            except KeyError:
                self._send_json({"ok": False, "error": "proposal not found"}, status=404)
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)
        elif parsed.path.startswith("/api/atlas-lab/proposals/") and parsed.path.endswith("/reject"):
            from dourmouse.atlas.atlas_proposals import reject_proposal

            proposal_id = parsed.path[len("/api/atlas-lab/proposals/"):-len("/reject")]
            body = self._read_json_body()
            reason = (body.get("reason") or "").strip()
            result = reject_proposal(proposal_id, reason=reason)
            if result is None:
                self._send_json({"ok": False, "error": "proposal not found"}, status=404)
            else:
                self._send_json({"ok": True, "proposal": result})
        elif parsed.path == "/api/atlas-lab/generator/run-now":
            # v8.16: manual trigger — same 2-LLM-call latency as any chat
            # idea, so synchronous is fine (matches propose_from_idea's own
            # HTTP handler above).
            from dourmouse.atlas import atlas_generator as gen

            try:
                proposal = gen.generate_and_propose()
                if proposal is None:
                    self._send_json({
                        "ok": True, "skipped": True,
                        "reason": f"already {gen._MAX_PENDING_GENERATED} generator "
                                  "proposals pending review — review some first",
                    })
                else:
                    self._send_json({"ok": True, "skipped": False, "proposal": proposal})
            except (RuntimeError, ValueError) as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=500)
        elif parsed.path == "/api/neuro/train":
            # v5.6: force a background retrain of the neural orchestrator.
            self._handle_neuro_train()
        elif parsed.path == "/api/history/import":
            # v8.13: pull Claude Code + Codex CLI session history into memory.
            self._handle_history_import()
        elif parsed.path == "/api/memory/remember":
            # v13.4: the write half of the remote RAG contract — see
            # GET /api/memory/search's route comment above.
            self._handle_memory_remote_remember()
        elif parsed.path == "/api/profile/generate":
            # v8.14: the one-time working-style profile.
            self._handle_profile_generate()
        elif parsed.path == "/api/spotify/login":
            # v5.7: start the one-time Spotify account linking (background).
            from dourmouse.spotify_services import spotify_login

            message = spotify_login(background=True)
            self._send_json({"ok": True, "message": message})
        elif parsed.path == "/api/spotify/search":
            # v5.21 HUD music section: structured track search (the user
            # clicks a row to play). Real API rows, never fabricated.
            from dourmouse.spotify_services import search_tracks_data

            payload = self._read_json_body()
            if not isinstance(payload, dict):
                payload = {}
            query = str(payload.get("query") or "")
            limit = payload.get("limit") or 8
            try:
                results = search_tracks_data(query, limit)
            except (RuntimeError, ValueError) as error:
                self._send_json({"ok": False, "error": str(error)})
                return
            self._send_json({"ok": True, "results": results})
        elif parsed.path == "/api/spotify/play":
            # v5.21 HUD music section: play a track/playlist URI. The panel
            # button click IS the human approval (Rule 2.9) — the roster's
            # confirmation gate guards the agent path, not the user's own
            # click.
            from dourmouse.spotify_services import play_uri

            payload = self._read_json_body()
            if not isinstance(payload, dict):
                payload = {}
            uri = str(payload.get("uri") or "")
            try:
                message = play_uri(uri)
            except (RuntimeError, ValueError) as error:
                self._send_json({"ok": False, "message": str(error)})
                return
            self._send_json({"ok": not message.startswith("ERROR"), "message": message})
        elif parsed.path == "/api/spotify/playlists":
            # v5.21 HUD music section: the user's playlists, each playable.
            from dourmouse.spotify_services import playlists_data

            try:
                playlists = playlists_data()
            except (RuntimeError, ValueError) as error:
                self._send_json({"ok": False, "error": str(error)})
                return
            self._send_json({"ok": True, "playlists": playlists})
        elif parsed.path == "/api/spotify/recent":
            # v5.21 HUD music section: recently played, each row playable.
            from dourmouse.spotify_services import recently_played_data

            try:
                recent = recently_played_data()
            except (RuntimeError, ValueError) as error:
                self._send_json({"ok": False, "error": str(error)})
                return
            self._send_json({"ok": True, "recent": recent})
        elif parsed.path == "/api/spotify/top":
            # v5.21 HUD music section: most-played tracks, each playable.
            from dourmouse.spotify_services import top_tracks_data

            payload = self._read_json_body()
            if not isinstance(payload, dict):
                payload = {}
            time_range = str(payload.get("time_range") or "medium_term")
            try:
                top = top_tracks_data(time_range=time_range)
            except (RuntimeError, ValueError) as error:
                self._send_json({"ok": False, "error": str(error)})
                return
            self._send_json({"ok": True, "top": top})
        elif parsed.path == "/api/spotify/control":
            # v5.21 HUD music section: next/previous/pause/resume. Same
            # human-click contract as /api/spotify/play.
            from dourmouse.spotify_services import playback_control

            payload = self._read_json_body()
            if not isinstance(payload, dict):
                payload = {}
            action = str(payload.get("action") or "")
            try:
                message = playback_control(action)
            except (RuntimeError, ValueError) as error:
                self._send_json({"ok": False, "message": str(error)})
                return
            self._send_json({"ok": not message.startswith("ERROR"), "message": message})
        elif parsed.path == "/api/artifacts/clear":
            # v5.8: wipe the session artifact store (a fresh renderer slate).
            store = getattr(self.server, "artifacts", None)
            if store is None:
                from dourmouse.artifacts import default_store

                store = default_store()
            cleared = store.clear()
            self._send_json({"ok": True, "cleared": cleared})
        elif parsed.path == "/api/state/watchlist":
            # v5.14 Phase R0: star/unstar a symbol. Writes the ONE store and
            # broadcasts a state_change over SSE so every connected device
            # (desktop, phone, tablet) updates live.
            self._handle_state_watchlist()
        elif parsed.path == "/api/state/alerts":
            # v5.14 Phase R0: dismiss / mute / unmute / prioritize alerts.
            self._handle_state_alerts()
        elif parsed.path == "/api/state/prefs":
            # v5.14 Phase R0: set one preference (last-write-wins).
            self._handle_state_prefs()
        elif parsed.path == "/api/state/workspace":
            # v5.14 Phase R0: record where THIS device left off (resume).
            self._handle_state_workspace()
        elif parsed.path == "/api/goals/cancel":
            # 2026-09-18: the GOALS screen (console.html) is the first real
            # write action on the Goal/Task runtime exposed over HTTP --
            # /api/goals (finding, docs/GODSPEED_ROADMAP.md Phase 2) was
            # read-only on purpose, deferring write endpoints until real UI
            # needed them. cancel_goal (goals.py) already existed, already
            # tested (test_goals.py), and is safe against a task mid-flight
            # (the worker checks goal status before starting any task) --
            # this route is a thin, direct call to it, not new logic.
            from dourmouse.goals import get_goal_store

            body = self._read_json_body()
            goal_id = str(body.get("id") or "").strip()
            if not goal_id:
                self._send_json({"ok": False, "error": "id is required"}, status=400)
                return
            ok = get_goal_store().cancel_goal(goal_id)
            self._send_json({"ok": ok})
        elif parsed.path == "/api/goals/tasks/approve":
            # 2026-09-18 (finding #029, acceptance test 7): the resumable
            # per-task approval ticket -- GoalStore.resolve_task_approval
            # is the only place this ever gets resolved, and this route is
            # the only way to reach it. No chat tool exists for this, same
            # human-only posture as /api/self_extensions/approve.
            from dourmouse.goals import get_goal_store

            body = self._read_json_body()
            task_id = str(body.get("task_id") or "").strip()
            if not task_id:
                self._send_json({"ok": False, "error": "task_id is required"}, status=400)
                return
            approved = bool(body.get("approved"))
            reason = str(body.get("reason") or "").strip()
            ok = get_goal_store().resolve_task_approval(task_id, approved, reason)
            self._send_json({"ok": ok})
        elif parsed.path == "/api/schedules/toggle":
            # 2026-09-18: the TIMETABLE screen's PAUSE/RESUME action --
            # Schedules.set_enabled (schedules.py), new this same change,
            # tested in test_schedules.py including that a paused entry is
            # genuinely skipped by the real runner, not just cosmetically
            # flagged.
            from dourmouse import schedules as schedules_module

            body = self._read_json_body()
            schedule_id = str(body.get("id") or "").strip()
            if not schedule_id:
                self._send_json({"ok": False, "error": "id is required"}, status=400)
                return
            ok = schedules_module.Schedules().set_enabled(schedule_id, bool(body.get("enabled")))
            self._send_json({"ok": ok})
        elif parsed.path == "/api/schedules/update":
            # 2026-09-18 (Domain C acceptance test 4): "editing a routine's
            # schedule from the UI actually reschedules the real underlying
            # job." Schedules.update_spec re-parses schedule_text through
            # the exact same parse_schedule() the create path already
            # validates with -- an honest ValueError (bad text, or no such
            # schedule) becomes a clean 400, never a raw 500.
            from dourmouse import schedules as schedules_module

            body = self._read_json_body()
            schedule_id = str(body.get("id") or "").strip()
            schedule_text = str(body.get("schedule_text") or "").strip()
            if not schedule_id or not schedule_text:
                self._send_json({"ok": False, "error": "id and schedule_text are required"}, status=400)
                return
            try:
                updated = schedules_module.Schedules().update_spec(schedule_id, schedule_text)
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)
                return
            self._send_json({"ok": True, "schedule": updated})
        elif parsed.path == "/api/schedules/remove":
            # 2026-09-18: the TIMETABLE screen's DELETE action -- a thin
            # route over Schedules.remove, already existed, already used
            # by the cancel_schedule chat tool (general_roster.py), and
            # already tested.
            from dourmouse import schedules as schedules_module

            body = self._read_json_body()
            schedule_id = str(body.get("id") or "").strip()
            if not schedule_id:
                self._send_json({"ok": False, "error": "id is required"}, status=400)
                return
            ok = schedules_module.Schedules().remove(schedule_id)
            self._send_json({"ok": ok})
        elif parsed.path == "/api/self_extensions/approve":
            # 2026-09-18 (Domain D): THE approval gate -- the only place in
            # this entire codebase a self-extension draft can become a
            # real, forced-REQUIRES_CONFIRMATION tool. Reachable only from
            # a human clicking APPROVE in the UI, same auth posture as
            # every other write route in this handler (do_POST's own
            # _authorized() check above); there is no equivalent chat tool
            # anywhere in general_roster.py, on purpose -- the model can
            # draft, never approve its own or anyone else's draft.
            from dourmouse.self_extensions import approve as approve_extension

            body = self._read_json_body()
            ext_id = str(body.get("id") or "").strip()
            if not ext_id:
                self._send_json({"ok": False, "error": "id is required"}, status=400)
                return
            self._send_json(approve_extension(ext_id))
        elif parsed.path == "/api/self_extensions/reject":
            from dourmouse.self_extensions import reject as reject_extension

            body = self._read_json_body()
            ext_id = str(body.get("id") or "").strip()
            if not ext_id:
                self._send_json({"ok": False, "error": "id is required"}, status=400)
                return
            reason = str(body.get("reason") or "").strip()
            self._send_json(reject_extension(ext_id, reason=reason))
        else:
            self.send_error(404, "not found")

    # -- implementations -------------------------------------------------- #

    def _handle_speech_stt(self) -> None:
        """v4.1 (P7): POST /api/speech — local STT of raw audio bytes.

        Returns {"configured": true, "text": ...} on success, or an honest
        {"configured": false, "error": "NOT CONFIGURED: ..."} when the gate
        is off or the engine/model is unavailable (Rule 2.2). Body size is
        capped and a malformed Content-Length never crashes the handler."""
        raw_len = self.headers.get("Content-Length", "0") or "0"
        try:
            length = int(raw_len)
        except (TypeError, ValueError):
            self._send_json(
                {"configured": True, "error": "invalid Content-Length"},
                status=400,
            )
            return
        if length < 0 or length > _MAX_AUDIO_BYTES:
            self._send_json(
                {"configured": True, "error": f"audio body too large (max {_MAX_AUDIO_BYTES} bytes)"},
                status=400,
            )
            return
        audio = self.rfile.read(length) if length else b""
        if not audio:
            self._send_json(
                {"configured": True, "error": "no audio data in request body"},
                status=400,
            )
            return
        from dourmouse.voice import VoiceNotConfiguredError, speech_to_text

        # a paired phone's short commands go to the small fast model
        from_phone = (self.headers.get("Authorization", "") or "").startswith("Device ")
        try:
            text = speech_to_text(audio, quick=True) if from_phone else speech_to_text(audio)
        except VoiceNotConfiguredError as exc:
            self._send_json({"configured": False, "error": f"NOT CONFIGURED: {exc}"})
            return
        except ValueError as exc:
            self._send_json({"configured": True, "error": str(exc)}, status=400)
            return
        if not text:
            # honest: whisper ran but heard nothing (VAD silence)
            self._send_json(
                {"configured": True, "text": "", "error": "no speech detected in the audio"}
            )
            return
        self._send_json({"configured": True, "text": text})

    def _handle_upload(self) -> None:
        """v5.0: POST /api/upload?name=<file> — raw file bytes into uploads.

        Sandboxed to <workspace>/uploads/ with a strict name whitelist and a
        hard size cap; reports REAL errors (Rule 2.2). Returns the file name
        and its absolute path so the model can read it via ``read_upload``.
        """
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        name = (qs.get("name") or [""])[0].strip()
        raw_len = self.headers.get("Content-Length", "0") or "0"
        try:
            length = int(raw_len)
        except (TypeError, ValueError):
            self._send_json({"ok": False, "error": "invalid Content-Length"}, status=400)
            return
        if length < 0 or length > _MAX_UPLOAD_BYTES:
            self._send_json(
                {"ok": False, "error": f"upload too large (max {_MAX_UPLOAD_BYTES} bytes)"},
                status=400,
            )
            return
        if not _UPLOAD_NAME_RE.match(name):
            # Drain the request body before responding: Windows closes a
            # socket holding unread received data via RST, so the client
            # would see a connection reset instead of this 400. Bounded by
            # the size cap checked above.
            try:
                self.rfile.read(length)
            except OSError:
                pass
            self._send_json(
                {
                    "ok": False,
                    "error": (
                        "filename must be 1-120 chars of letters/digits/"
                        "dot/underscore/dash (no paths)"
                    ),
                },
                status=400,
            )
            return
        data = self.rfile.read(length) if length else b""
        if not data:
            self._send_json({"ok": False, "error": "empty upload body"}, status=400)
            return
        if len(data) < length:
            # ST-4 (2026-10-27): a client that goes away part-way used to leave the bytes that did
            # arrive in the uploads folder as if they were the whole file
            self._send_json({"ok": False, "error": "the upload was cut off before it finished; nothing was saved"}, status=400)
            self.close_connection = True
            return
        try:
            root = _uploads_root()
            target = (root / name).resolve()
            target.relative_to(root.resolve())  # sandbox re-check
            with open(target, "wb") as fh:
                fh.write(data)
        except OSError as exc:
            self._send_json({"ok": False, "error": f"upload failed: {exc}"}, status=500)
            return
        self._send_json(
            {"ok": True, "name": name, "size": len(data), "path": str(target)}
        )

    def _handle_rag_upload(self) -> None:
        """v13.4: POST /api/rag/upload?name=<file> — raw file bytes,
        written into the sandboxed uploads root (same contract as
        /api/upload above: name whitelist, size cap, Windows-safe drain-
        before-400), then indexed for real into the shared RAG database
        (dourmouse/memory_store.py) via bulk_ingest.py's own text
        extraction — the same extractor the bulk laptop/Drive scans use,
        not a second, competing implementation. Honest when a file has no
        extractable text (an image, a binary) — the file is still saved,
        but the response says plainly that nothing was indexed, never a
        fabricated success.
        """
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        name = (qs.get("name") or [""])[0].strip()
        raw_len = self.headers.get("Content-Length", "0") or "0"
        try:
            length = int(raw_len)
        except (TypeError, ValueError):
            self._send_json({"ok": False, "error": "invalid Content-Length"}, status=400)
            return
        if length < 0 or length > _MAX_UPLOAD_BYTES:
            self._send_json(
                {"ok": False, "error": f"upload too large (max {_MAX_UPLOAD_BYTES} bytes)"},
                status=400,
            )
            return
        if not _UPLOAD_NAME_RE.match(name):
            try:
                self.rfile.read(length)
            except OSError:
                pass
            self._send_json(
                {
                    "ok": False,
                    "error": (
                        "filename must be 1-120 chars of letters/digits/"
                        "dot/underscore/dash (no paths)"
                    ),
                },
                status=400,
            )
            return
        data = self.rfile.read(length) if length else b""
        if not data:
            self._send_json({"ok": False, "error": "empty upload body"}, status=400)
            return
        if len(data) < length:
            # ST-4 (2026-10-27): a client that goes away part-way used to leave the bytes that did
            # arrive in the uploads folder as if they were the whole file
            self._send_json({"ok": False, "error": "the upload was cut off before it finished; nothing was saved"}, status=400)
            self.close_connection = True
            return
        try:
            root = _uploads_root()
            target = (root / name).resolve()
            target.relative_to(root.resolve())  # sandbox re-check
            with open(target, "wb") as fh:
                fh.write(data)
        except OSError as exc:
            self._send_json({"ok": False, "error": f"upload failed: {exc}"}, status=500)
            return

        from dourmouse.bulk_ingest import _extract_local_text
        from dourmouse.general_roster import _open_memory_store

        try:
            text = _extract_local_text(target)
        except Exception as exc:  # noqa: BLE001 — a bad file must still report the real save
            self._send_json(
                {"ok": True, "name": name, "size": len(data), "path": str(target),
                 "indexed": False, "index_error": f"{type(exc).__name__}: {exc}"}
            )
            return
        if text is None or not text.strip():
            self._send_json(
                {"ok": True, "name": name, "size": len(data), "path": str(target),
                 "indexed": False, "reason": "no extractable text (image/binary/empty file)"}
            )
            return
        store = _open_memory_store()
        if isinstance(store, Exception):
            self._send_json(
                {"ok": True, "name": name, "size": len(data), "path": str(target),
                 "indexed": False, "index_error": str(store)}
            )
            return
        store.remember("manual_upload", str(target), text[:200_000])
        self._send_json(
            {"ok": True, "name": name, "size": len(data), "path": str(target),
             "indexed": True, "indexed_chars": min(len(text), 200_000)}
        )

    def _handle_push_notify(self) -> None:
        """v8.2: POST /api/push-notify — external event into the COMMS bus.

        Body: {"from", "subject", "body"}. Posts a REAL broadcast message
        to the inter-agent bus so the HUD's AGENT COMMS panel shows it
        immediately. Used by tools/watch_dourmouse.py to surface upstream
        pushes. Sender name is sanitized; body is capped by the bus itself.
        Never fabricated — the watcher only sends events it actually saw.
        """
        try:
            body = self._read_json_body()
        except Exception as exc:  # noqa: BLE001 -- honest malformed-body failure
            self._send_json({"ok": False, "error": f"bad body: {exc}"}, status=400)
            return
        sender = str(body.get("from") or "watchdog").strip()[:40] or "watchdog"
        subject = str(body.get("subject") or "EXTERNAL EVENT").strip()[:200]
        text = str(body.get("body") or "").strip()
        if not text:
            self._send_json({"ok": False, "error": "body is required"}, status=400)
            return
        bus = getattr(self.server, "bus", None) or get_message_bus()
        from dourmouse.message_bus import BROADCAST

        bus.post(sender, BROADCAST, subject, text)
        self._send_json({"ok": True, "from": sender, "subject": subject})

    def _handle_tv_webhook(self) -> None:
        """v8.4: POST /api/tv-webhook — TradingView alert webhook.

        Reads the RAW body (TradingView sends form-encoded ``payload=`` by
        default, or raw JSON), hands it to tradingview_ops.handle_tv_webhook
        for parse/validate/persist/broadcast, and answers 200 to stop
        TradingView retrying. Caps the body at 256 KB."""
        from dourmouse.tradingview_ops import handle_tv_webhook, webhook_secret

        if not webhook_secret() and os.environ.get("TV_WEBHOOK_ALLOW_OPEN", "").strip() != "1":
            # Same rule as the standalone listener (tv_webhook_server refuses to start without a secret):
            # a tunnel that forwards to this loopback server would otherwise let anyone inject signals
            # into the paper log and the agent bus. TV_WEBHOOK_ALLOW_OPEN=1 is the explicit opt-out.
            self._send_json(
                {
                    "ok": False,
                    "error": "TV_WEBHOOK_SECRET is not set, so the TradingView webhook is closed",
                    "fix": "set TV_WEBHOOK_SECRET in the config file (and put the same value in the alert "
                           "message), or set TV_WEBHOOK_ALLOW_OPEN=1 for a loopback-only test",
                },
                status=403,
            )
            return
        raw_len = self.headers.get("Content-Length", "0") or "0"
        try:
            length = int(raw_len)
        except (TypeError, ValueError):
            self._send_json({"ok": False, "error": "invalid Content-Length"},
                            status=400)
            return
        if length < 0 or length > 256 * 1024:
            self._send_json({"ok": False, "error": "webhook body too large"},
                            status=400)
            return
        body = self.rfile.read(length) if length else b""
        ctype = self.headers.get("Content-Type", "") or ""
        bus = getattr(self.server, "bus", None) or get_message_bus()
        result = handle_tv_webhook(body, ctype, bus=bus)
        self._send_json(result, status=200 if result.get("ok") else 400)

    def _handle_agent_api(self, name: str) -> None:
        """v2.7: focused live snapshot for ONE agent window.

        Returns the agent's identity + toolkit plus its live status/last
        activity/feed (from the ActivityTracker). 404 for unknown agents.
        """
        sub = None
        for s in self.server.registry.all_subagents():
            if s.name == name:
                sub = s
                break
        if sub is None:
            self._send_json({"error": f"no such agent: {name}"}, status=404)
            return
        snap = self.server.tracker.snapshot().get("agents", {}).get(name, {})
        # v3.0: this agent's inter-agent inbox + unread count (real bus data).
        bus = getattr(self.server, "bus", None) or get_message_bus()
        inbox: list[dict] = []
        unread = 0
        inbox_error = None
        try:
            inbox = bus.inbox(name, limit=20)
            # v3.0: opening an agent's window / selecting it on the map READS
            # its inbox — those messages are marked read FOR THAT AGENT (a
            # broadcast stays unread for everyone else until it reads it), so
            # badges clear for the reader without clearing other agents'.
            for m in inbox:
                bus.mark_read(m["id"], name)
                m["read"] = True
            unread = bus.unread_count(name)
        except Exception as exc:  # noqa: BLE001 - a bus bug must surface, not read as an empty inbox
            inbox_error = str(exc)[:200]
        self._send_json(
            {
                "agent": {
                    "name": sub.name,
                    "domain": sub.domain,
                    "description": sub.description,
                    "model": _effective_model(
                        getattr(self.server, "config", None), sub.name
                    ),
                    "tools": [
                        {
                            "name": t.name,
                            "permission": t.permission.value,
                            "description": t.description.split(".")[0][:120],
                        }
                        for t in sub.tools
                    ],
                },
                "status": snap.get("status", "idle"),
                "last": snap.get("last"),
                "feed": snap.get("feed", []),
                "inbox": inbox,
                "unread": unread,
                "inbox_error": inbox_error,
            }
        )

    def _serve_static(self, rel: str) -> None:
        target = _safe_asset_path(rel)
        if target is None:
            self.send_error(404, "not found")
            return
        # v5.13: web-app manifests and app icons need REAL content types or
        # install-to-home-screen silently degrades (manifest ignored, icon
        # unused) even though the bytes are served.
        ctype = {
            ".html": "text/html",
            ".css": "text/css",
            ".js": "application/javascript",
            ".mjs": "application/javascript",  # v5.23: MediaPipe vision bundle (self-hosted)
            ".wasm": "application/wasm",       # v5.23: MediaPipe vision WASM
            ".webmanifest": "application/manifest+json",
            ".json": "application/json",
            ".png": "image/png",
            ".svg": "image/svg+xml",
            ".ico": "image/x-icon",
            ".wav": "audio/wav",
            ".woff2": "font/woff2",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
        }.get(Path(rel).suffix, "application/octet-stream")
        body = target.read_bytes()
        # Finding #135: the preview frame is sandboxed (its origin is opaque),
        # so its reads are cross-origin and need the per-launch token. Only a
        # same-origin load of this page (the app's own frame or window) is
        # given the token; a page on another site that frames this one gets an
        # empty string and can read nothing.
        if rel == "file_preview.html":
            same_origin = not request_guard.is_cross_origin(
                self.headers, self._server_port(), request_guard.extra_allowed_hosts()
            )
            token = (getattr(self.server, "preview_token", "") or "") if same_origin else ""
            body = body.replace(b"__DM_PREVIEW_TOKEN__", token.encode("ascii"))
        # v8.2 — the [ATLAS TERMINAL] button opens the streamlit terminal;
        # its port is configurable via DOURMOUSE_ATLAS_TERMINAL_PORT (default
        # 8511, the start_atlas_ui.sh default). Injected at serve time so the
        # button never hardcodes a stale port.
        if rel == "index.html":
            port = os.environ.get("DOURMOUSE_ATLAS_TERMINAL_PORT", "8511").strip() or "8511"
            marker = b"<script>"
            inject = (
                b"<script>window.__ATLAS_TERMINAL_PORT__='"
                + port.encode()
                + b"';</script>\n<script>"
            )
            if marker in body:
                body = body.replace(marker, inject, 1)
        # v13.x — backlog item 8: the floating Spotify widget appears on
        # every screen EXCEPT the pre-auth login/setup pages (the designer
        # lane's retheme) and index.html/hud.html/console.html, which already
        # ship their own inline Spotify controls (index.html's #spotifypanel,
        # hud.html's /api/spotify polling, console.html's inline controls) —
        # injecting the floating widget there would double it up. One
        # injection point here instead of hand-adding <link>/<script> tags to
        # every other HTML file. Guarded by a file-exists check so this
        # commit lands safely even if ui/spotify_widget.css/.js are ever
        # removed — injection is silently skipped, never an error.
        if ctype == "text/html" and rel not in (
            "login.html",
            "setup.html",
            "index.html",
            "hud.html",
            "console.html",
            "shell.html",
            "ask.html",
            "portfolio.html",
            "iphone.html",
        ):
            widget_css = _UI_DIR / "spotify_widget.css"
            widget_js = _UI_DIR / "spotify_widget.js"
            if widget_css.exists() and widget_js.exists():
                widget_tags = (
                    b'<link rel="stylesheet" href="/ui/spotify_widget.css">'
                    b'<script defer src="/ui/spotify_widget.js"></script>'
                )
                idx = body.rfind(b"</body>")
                if idx != -1:
                    body = body[:idx] + widget_tags + body[idx:]
        # v13.x — backlog item 6: startup animation + a real claude/codex/
        # Google sign-in check on the app's default landing page only
        # (console.html — pre-auth login/setup pages have their own real
        # sign-in UI already, checking there would be redundant). Same
        # guarded, file-exists-checked injection pattern as the widget
        # above.
        if rel == "console.html":
            startup_js = _UI_DIR / "assets" / "startup_check.js"
            if startup_js.exists():
                startup_tag = b'<script defer src="/assets/startup_check.js"></script>'
                idx = body.rfind(b"</body>")
                if idx != -1:
                    body = body[:idx] + startup_tag + body[idx:]
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if rel in ("shell.html", "ask.html", "portfolio.html"):
            # Finding #143: the shell has no inline script, so scripts may come
            # only from this origin. The page can approve actions (POST
            # /api/confirm), so a script injected through an email subject or a
            # headline would be a way to approve the attacker's own request;
            # frame-ancestors keeps it from being framed and clicked. Styles
            # allow inline because the design uses style attributes.
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; object-src 'none'; base-uri 'none'; "
                "frame-ancestors 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
                "connect-src 'self'; font-src 'self'; media-src 'self' blob:",
            )
            self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _handle_browser_pane_proxy(self) -> None:
        """GET /api/browser-pane/proxy?url=<target> — the real fix for
        "most sites refuse to be framed" (not just check_frameable()'s
        honest detection of it): fetches the page server-side and injects
        a <base> tag so its own relative links/assets still resolve, then
        serves it from OUR origin with none of the original blocking
        headers. See browser_pane.fetch_and_rewrite_for_proxy() for the
        real mechanics and the limitations this is honest about (no
        cookies, only the exact requested URL, HTML only).

        Deliberately always 200s with a real HTML body, even on failure
        (an honest in-page error message + working direct link) — the
        iframe's `load` event is trustworthy here because this endpoint
        controls the whole response, unlike the direct-embed path this
        exists to work around.
        """
        from dourmouse.browser_pane import fetch_and_rewrite_for_proxy

        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        url = (qs.get("url") or [""])[0]
        if not url.lower().startswith(("http://", "https://")):
            body = f'<!doctype html><body>Refused: not an http(s) URL: {url!r}</body>'.encode("utf-8")
        else:
            result = fetch_and_rewrite_for_proxy(url)
            body = result["body"]
        from dourmouse.browser_pane import add_load_ping, load_ping_url

        host = self.headers.get("Host") or ""
        if url.lower().startswith(("http://", "https://")) and re.fullmatch(r"[A-Za-z0-9.\-\[\]:]{1,260}", host):
            body = add_load_ping(body, load_ping_url(f"http://{host}", url))
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # The whole point of this endpoint: no framing-blocking header of
        # ours goes out here (no X-Frame-Options, no frame-ancestors).
        # Absence is the correct way to allow framing (there is no valid
        # "allow everyone" value for X-Frame-Options -- ALLOW-FROM is
        # deprecated/unsupported and an unrecognized value risks the
        # opposite of what's intended).
        #
        # Finding #139: what it serves is somebody else's page, from OUR
        # origin. A CSP sandbox gives that page an opaque origin even when it
        # is opened as a top-level page rather than inside the console's
        # sandboxed frame, so its scripts can never act as the app.
        self.send_header("Content-Security-Policy", "sandbox allow-scripts allow-forms allow-popups")
        self.end_headers()
        self.wfile.write(body)

    def _session_gate_lock_for_tab(self, tab_id: str) -> tuple[Any, Any, threading.Lock]:
        """backlog #4/#7 (per-tab agents): each browser TAB gets its own
        real ChatSession (own conversation history/context) — a real
        distinct "agent" per tab, the user's own explicit ask. Purely
        additive: an empty/missing ``tab_id`` (every caller that predates
        this feature, and every endpoint this wasn't threaded into)
        resolves to EXACTLY ``self.server.session``/``.gate``/
        ``.session_lock`` — the same single shared objects as before this
        method existed, zero behavior change for anyone not opting in.

        A genuinely isolated gate/lock per tab, not just a separate
        ChatSession sharing the old shared gate — a half-measure there
        (same gate, different conversation) would let tab A's pending
        confirmation collide with tab B's, worse than not isolating at
        all. RBAC is deliberately NOT split per tab: it's a real
        per-USER concept (one signed-in person, one role), not a
        per-conversation one — splitting it would let two tabs drift to
        different roles for the same person, which is the actual bug a
        naive full split would introduce.
        """
        tab_id = (tab_id or "").strip()
        if not tab_id:
            return self.server.session, self.server.gate, self.server.session_lock
        with self.server.tab_state_lock:
            session = self.server.sessions_by_tab.get(tab_id)
            if session is None:
                # plan 1.5: a quick ask from Home (tab "quick:<id>") is not kept. Its ledger goes to the pruned
                # helper folder and nothing from it is learned into long-term memory.
                quick = tab_id.startswith("quick:")
                from dourmouse.chat import tab_session_file
                session = ChatSession(
                    self.server.registry,
                    # An independent thread per tab. The same tab gets the same file after a restart, so a follow-up
                    # question still has the conversation (B-042).
                    session_file=None if quick else tab_session_file(tab_id),
                    client=self.server.client,
                    config=self.server.config,
                    job_tracker=self.server.jobs,
                    rbac=self.server.session.rbac,  # shared — see docstring above
                    memory=None if quick else self.server.memory,
                    ephemeral=True if quick else None,
                )
                # world-monitor-expansion ("make projects open their own
                # chat like Claude Desktop's Projects"): a tab_id that IS a
                # real project's (see project_bookkeeper.project_tab_id)
                # gets a real system message seeded before its first turn —
                # the project's real absolute path and captured context,
                # with an explicit instruction to treat that path as the
                # working directory for file/coding operations this
                # conversation. Reusing the plain-English system-prompt
                # channel (rather than threading a new cwd parameter through
                # every coding tool) is deliberate: it is what actually
                # makes "the model knows exactly what to do" true for this,
                # same mechanism as every other agent-scoping instruction in
                # system_message() (dourmouse/agent_prompts.py) — one real
                # channel, not two competing ones. A tab_id that ISN'T a
                # real project's (stale, forged, or just an ordinary browser
                # tab) is left alone — find_project_by_tab_id returns None,
                # honestly, never a guess.
                from dourmouse.project_bookkeeper import find_project_by_tab_id

                try:
                    project = find_project_by_tab_id(tab_id)
                except Exception:  # noqa: BLE001 - a bookkeeper read must never break chat
                    project = None
                if project is not None:
                    name = project.get("name") or project.get("path")
                    context = (project.get("context") or "").strip()
                    seed = (
                        f"You are working inside the project \"{name}\" at the real "
                        f"absolute path {project['path']}. Your file tools (read_file, "
                        f"write_file, list_files, run_python) already work inside this "
                        f"folder for this conversation: pass paths RELATIVE to it. "
                        f"Never use the Dourmouse app's own source directory. This is "
                        f"real work in the user's actual project, the same as opening "
                        f"it in an IDE.\n\n"
                        f"If asked what project this is (or anything answerable from "
                        f"the name/path/context right here), answer directly from "
                        f"THIS message — no tool call needed, and none of your "
                        f"tools can tell you anything truer than what you already "
                        f"know from this message. In particular: this project is "
                        f"UNRELATED to Freebuff (a separate app with its own, "
                        f"different projects) — never call freebuff_projects, "
                        f"freebuff_status, or any other freebuff_* tool for a "
                        f"question about the project you are already in.\n\n"
                        # v14: a real, live-caught Grounded Mode false positive —
                        # answering the exact meta-question above (correctly,
                        # zero tool calls, straight from this seed) got flagged
                        # "unverified" for the user. This literal marker is
                        # dispatch.py's own deterministic, non-inferred signal
                        # that a zero-tool answer HERE is legitimately grounded
                        # in real context already in this conversation, not a
                        # skipped-grounding mistake — see _run_dispatch_loop's
                        # own comment on grounded_exempt.
                        f"[GROUNDED MODE EXEMPT]"
                    )
                    if context:
                        seed += f"\n\nWhat's known about this project so far: {context}"
                    session.messages.append({"role": "system", "content": seed})
                elif tab_id.startswith("pj:"):
                    # plan 1.4: a thread of a Projects-store project (tab "pj:<project id>:<thread id>") starts with that
                    # project's own instructions, agents and file names. Only this project's store is read, and an id
                    # that is not a real project is left alone, like the bookkeeper branch above.
                    try:
                        from dourmouse.projects_store import get_project_store

                        session.messages.append({"role": "system", "content": get_project_store().context_for(tab_id.split(":")[1])})
                    except Exception:  # noqa: BLE001 - a project read must never break chat
                        pass
                gate = WebConfirmationGate(lambda _e: None)
                lock = threading.Lock()
                self.server.sessions_by_tab[tab_id] = session
                self.server.gates_by_tab[tab_id] = gate
                self.server.locks_by_tab[tab_id] = lock
            return session, self.server.gates_by_tab[tab_id], self.server.locks_by_tab[tab_id]

    def _handle_chat(self) -> None:
        # v5.15: bind the logged-in Google user to THIS request thread so the
        # agent tools (gmail_search/read/send, calendar) act on the signed-in
        # user's account. ThreadingHTTPServer is one thread per request, so the
        # thread-local dies with the request — no cross-user leakage.
        from dourmouse import google_auth

        google_auth.set_current_user(self._session_user())
        # Reviewer-caught: the thread-local MUST be cleared even on the early
        # returns below — one future refactor to a shared-thread server and
        # a leaked user would route user A's chat into user B's account.
        from dourmouse import project_scope

        try:
            return self._handle_chat_authed()
        finally:
            google_auth.set_current_user(None)
            project_scope.leave()  # finding #118: never leak a project into the next request
            from dourmouse import privacy

            privacy.leave_chat()  # PRIV: never leak a chat's Private mode into the next request

    def _handle_chat_authed(self) -> None:
        """The authorized half of /api/chat (user bound; thread-local cleared
        by the caller's finally)."""
        body = self._read_json_body()
        prompt = body.get("prompt")
        prompt = prompt.strip() if isinstance(prompt, str) else ""
        if not prompt:
            self._send_json({"error": "prompt is required"}, status=400)
            return
        # backlog #7: which tab's own ChatSession/gate/lock this turn runs
        # against. Empty (the default — every pre-existing client) means
        # exactly the old single shared session; see
        # _session_gate_lock_for_tab's own docstring.
        tab_id = (body.get("tab_id") or "").strip()
        from dourmouse.phone import access as phone_access, transcript as phone_transcript

        who = phone_access.user_label(self.headers, self.command, self.path.split("?")[0]) or ""
        if who.startswith("phone:") and phone_transcript.device_of_tab(tab_id) not in ("", who[len("phone:"):]):
            self._send_json({"error": "that conversation belongs to another phone"}, status=403)
            return
        # PRIV: this tab is the chat whose Private mode and placeholder map
        # the turn uses ("default" for the shared session).
        from dourmouse import privacy

        privacy.enter_chat(tab_id)
        # OS-6 (finding #118): a project's tab works inside the project's
        # own folder for this whole turn (file and coding tools included).
        if tab_id:
            from dourmouse import project_scope
            from dourmouse.project_bookkeeper import find_project_by_tab_id

            try:
                project_scope.enter(find_project_by_tab_id(tab_id))
            except Exception:  # noqa: BLE001 - a bookkeeper read must never break chat
                project_scope.enter(None)
        # Phase 5 (bounded autonomous multi-step execution): a real, explicit,
        # off-by-default opt-in — console.html's composer toggle sends this
        # only when the user turned it on for this specific turn. Missing/
        # falsy (every existing caller: index.html, voice.html, sendMail's
        # own focus_agent="mail" fetch, etc.) is the unchanged default.
        autonomous = bool(body.get("autonomous"))
        # 2026-09-14, real live-caught bug: console.html's "AUTO — OLLAMA /
        # LOCAL AGENT" picker used to only mean "don't force focus_agent
        # to code_claude" -- it never actually forced Ollama. Whenever
        # Claude Front Mode is on (the server default), a plain HOME turn
        # with AUTO picked and no focus_agent still fell through
        # _agent_split_backend's own "claude by default" case, so an
        # already-configured, working Ollama Cloud key sat completely
        # unused despite the label and the user's explicit choice. The
        # frontend now sends force_backend:"ollama" precisely for that
        # case (AUTO picked, no focus_agent already forcing a route);
        # honoured here the same way `autonomous` already forces plain
        # dispatch, so this machine's own configured Ollama backend
        # (local daemon, or Ollama Cloud when a key is set) genuinely runs.
        force_backend = (body.get("force_backend") or "").strip().lower()
        force_ollama = force_backend == "ollama"
        # 2026-09-14, user-directed: a real third DIRECTIVE VIA option,
        # FreeLLMAPI (github.com/tashfeenahmed/freellmapi) — a self-hosted,
        # OpenAI-compatible router the user runs locally that aggregates
        # ~34 providers' free tiers behind one endpoint. Unlike Ollama
        # (already the session's own ambient backend, so force_ollama only
        # needs to bypass Claude Front Mode) this is a genuinely DIFFERENT
        # backend the session was never built against — the actual
        # client/config swap for this turn happens right before
        # session.ask() below, restored in the same finally block that
        # already restores confirmation_gate.
        force_freellmapi = force_backend == "freellmapi"
        # v8.18: voice/text response split. The speak-and-listen UI
        # (ui/voice.html) marks its /api/chat calls with voice: true because
        # it transcribes the request and speaks the reply back with zero
        # human review in between; the typed UI (ui/index.html) never sends
        # this, including its own mic button, which only fills the text box
        # for the user to read/edit/send like any typed message. Missing or
        # falsy defaults to the existing text-channel behavior.
        voice_channel = bool(body.get("voice"))
        # Captured before any focus_agent routing-directive wrapping below,
        # so the "just say send" intercept sees exactly what the user typed.
        raw_prompt = prompt
        # v13: which console screen this directive was sent from (HOME,
        # CODE, RESEARCH, ...) — the frontend now sends this so a reload's
        # session-restore can put the turn back on its own thread instead of
        # flattening every screen's conversation onto HOME (see chat.py's
        # ask()/_persist() docstrings for the other half of this fix).
        # Missing/blank from an older client build degrades to HOME, which
        # is that client's only real thread anyway.
        screen = (body.get("screen") or "HOME").strip() or "HOME"
        focus_agent = (body.get("focus_agent") or "").strip()
        if focus_agent and focus_agent not in self.server.registry.subagent_names:
            self._send_json(
                {"error": f"unknown subagent: {focus_agent!r}"}, status=400
            )
            return
        # v3.1 per-agent models: a focus_agent route runs on THAT agent's
        # configured NVIDIA model (DOURMOUSE_MODEL_<AGENT>), so e.g. a coding
        # agent can use a coding-tuned model while research uses another.
        model_override = None
        # v13.2: CLAUDE CODE toolchain talks to the real CLI DIRECTLY —
        # explicit user request ("I only want to be talking to claude
        # directly when doing so"). The ROUTING DIRECTIVE wrapper below and
        # Dourmouse's whole orchestrator/roster prompt are for the OTHER
        # subagents, whose "tools" are Dourmouse ToolSpecs the orchestrator
        # LLM calls; code_claude's only "tool" is a real, separate program
        # with its own real reasoning — wrapping its prompt in routing
        # prose a different model would have needed, and then running it
        # through THAT model's tool loop, is not talking to Claude at all.
        # See _handle_code_claude_passthrough for the real streamed path.
        if focus_agent and focus_agent != "code_claude":
            # v13.1 (live-reproduced): the old phrasing ("using ONLY the
            # ... subagent and its tools") read as an instruction to
            # actually CALL tools, not just a scope restriction — a plain
            # factual question ("what is retrograde motion") looped
            # web_search/fetch_url 8 times and burned the whole tool
            # budget instead of just answering from what the model
            # already knows. The scope restriction stays; added the
            # answer-directly-when-you-can escape hatch.
            prompt = f"{_focus_routing_directive(focus_agent)} TASK: {prompt}"
            if self.server.config is not None:
                # The focus agent's own model on the configured backend. PRIV
                # (2026-10-12): no per-agent local swap any more; the privacy
                # gate protects a sensitive agent's content on any backend.
                model_override = self.server.config.model_for_agent(focus_agent)

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        stream = _SSEStream(self.wfile)

        phone_record = _phone_recorder(tab_id, raw_prompt, via="iPhone" if getattr(self, "_via_proxy", False) else "Mac")

        def sink(entry: dict[str, Any]) -> None:
            stream.emit(entry)
            self.server.tracker.on_event(entry)
            self.server.attention.on_event(entry, screen=screen)
            office_log = getattr(self.server, "office_log", None)
            if office_log is not None:
                office_log.on_event(entry)
            phone_record(entry)

        # "code brown": the exact whole-message phrase runs the hard-coded
        # phone script at once, before any model routing, approval prompt or
        # session lock, so it works with any model and offline. Owner only;
        # anyone else's message falls through as ordinary chat.
        from dourmouse.phone_driver import code_brown as _code_brown

        if _code_brown.is_code_brown(raw_prompt) and self._is_owner():
            result = _code_brown.run_code_brown()
            sink({"type": "assistant_text", "text": result["text"]})
            sink({"type": "done", "final_text": result["text"]})
            self.close_connection = True
            return

        # ONE shared gate per server (or, with a real tab_id, one per tab —
        # see _session_gate_lock_for_tab). The wiring (emit swap + resolver)
        # and the run must be atomic under the resolved lock so a
        # concurrent request can never steal this gate's emit or resolver
        # mid-flight.
        session, gate, session_lock = self._session_gate_lock_for_tab(tab_id)
        # force_freellmapi: the client/config swap for THIS turn happens
        # below, inside session_lock and only on the branch that calls
        # session.ask, restored in the same try/finally (FW A-16: it used
        # to happen before the lock and the early returns never restored it).
        report: dict[str, Any] | None = None
        error_msg: str | None = None
        # v5.8: during THIS request the artifact store streams live
        # "artifact" SSE events into the same stream as everything else, so
        # publish_artifact calls render in the HUD the instant they happen.
        artifacts_store = getattr(self.server, "artifacts", None)
        if artifacts_store is not None:
            artifacts_store.set_sink(stream.emit)
        # v13.2: CLAUDE CODE toolchain — direct, live-streamed passthrough
        # to the real CLI. Runs without session_lock/gate, same rationale
        # as the slash-command path right below: this is a real SEPARATE
        # program with its own tool permissions (--permission-mode
        # bypassPermissions in stream_claude, v13.5 — full terminal parity,
        # see code_backends.py's own comment), never Dourmouse's own
        # confirmation_gate/orchestrator loop.
        if focus_agent == "code_claude":
            try:
                self._handle_code_claude_passthrough(raw_prompt, screen, sink, session, session_lock)
            finally:
                if artifacts_store is not None:
                    artifacts_store.set_sink(None)
            self.close_connection = True
            return
        # v5.22.9: slash commands (/all /claude /codex /chatgpt /freebuff) and
        # the "use all resources" All-Hands goal route through the SAME SSE
        # stream as normal chat — assistant_text chunks + a terminal done — so
        # every client renders them identically, and the ALL HANDS window
        # opens when a run starts. Runs without the session lock (no gate).
        from dourmouse import all_hands

        slash = all_hands.parse_slash(prompt)
        if slash is not None or all_hands.detect_all_hands(prompt):
            try:
                self._handle_slash_chat(prompt, slash, stream, sink)
            finally:
                if artifacts_store is not None:
                    artifacts_store.set_sink(None)
            # Prompt SSE termination exactly like the normal chat path
            # (reviewer-caught: the early return must close the stream).
            self.close_connection = True
            return

        # "Just say send": a short imperative affirm phrase (e.g. "send it",
        # "go ahead") resolves a pending confirmation instead of starting a
        # normal chat turn. Runs OUTSIDE session_lock and BEFORE acquiring
        # it deliberately — the thread that's actually waiting on the
        # confirmation is blocked holding session_lock for the duration of
        # its session.ask() call, so taking the lock here would deadlock
        # against the very confirmation we're trying to resolve.
        # Phase H, A5: resolving an approval is owner-only (like /api/confirm),
        # so a request that cannot prove it is the owner's window sends its
        # "yes" as an ordinary message instead of approving anything.
        if _is_imperative_affirm(raw_prompt) and self._is_owner():
            pending = gate.pending_items()
            if not pending and gate.consent_pending():
                # R5-20: a privacy consent card is answered by clicking it, never by a stray "yes".
                sink({"type": "done", "final_text": (
                    "A privacy question is waiting for your click on its card (Allow or Do not send). "
                    "A typed yes does not answer it.")})
                self.close_connection = True
                return
            if len(pending) == 1:
                confirm_id, prompt_text = pending[0]
                ok = self._resolve_confirmation(confirm_id, True, tab_id=tab_id)
                final_text = (
                    f"Approved: {prompt_text}"
                    if ok
                    else "That confirmation is no longer pending."
                )
                sink(
                    {
                        "type": "confirmation_resolved",
                        "id": confirm_id,
                        "approved": True,
                        "ok": ok,
                    }
                )
                sink({"type": "done", "final_text": final_text})
                self.close_connection = True
                return
            if len(pending) > 1:
                # More than one pending confirmation — never guess which one
                # "send it" means. List them briefly and let the user pick.
                listing = "; ".join(f"{cid} — {txt}" for cid, txt in pending)
                final_text = (
                    "Multiple confirmations are pending, so I won't guess "
                    f"which one you mean: {listing}"
                )
                sink({"type": "assistant_text", "text": final_text})
                sink({"type": "done", "final_text": final_text})
                self.close_connection = True
                return
            # Zero pending confirmations — this is ordinary chat content
            # (e.g. the user really did just type "yes" or "go ahead" as a
            # conversational reply), so fall through to the normal turn.

        with session_lock:
            previous_gate = session.confirmation_gate
            previous_client = session.client
            previous_config = session.config
            gate.set_emit(stream.emit)
            gate.set_should_stop(lambda: stream.should_stop() or not _connection_alive(self.connection))
            gate.autonomous = autonomous
            session.confirmation_gate = gate
            if tab_id:
                self.server.confirm_resolvers_by_tab[tab_id] = gate.resolve
            else:
                self.server.confirm_resolver = gate.resolve
            # v14 (user-directed, 2026-09-11): the still-open half of the
            # Grounded Mode noise problem — the project-seed's own
            # [GROUNDED MODE EXEMPT] marker only ever covered ONE
            # specific pattern; every OTHER correct zero-tool answer on
            # a screen re-flagged forever with no way to teach the
            # system otherwise. If the user has explicitly acknowledged
            # THIS screen (see AttentionQueue.dismiss's own
            # acknowledge=True path), inject the same real marker fresh
            # for this turn — same mechanism dispatch.py already trusts
            # deterministically (Rule 2.8, never an LLM judgment of its
            # own groundedness), just driven by an explicit human
            # decision instead of a hardcoded seed. Appended HERE
            # (before session.ask() runs its own self.messages.append
            # of the new user turn, as ITS first step) so this lands
            # right before that new turn once it's added — the same net
            # position recall_block's own insert(-1, ...) achieves from
            # inside ask() itself, just reached from the other side of
            # the call.
            attention = getattr(self.server, "attention", None)
            if attention is not None and attention.is_grounded_noise_acknowledged(screen):
                session.messages.append({"role": "system", "content": "[GROUNDED MODE EXEMPT]"})
            try:
                if force_freellmapi:
                    # A real client/config built against the user's own local
                    # FreeLLMAPI instance, for this turn only.
                    from openai import OpenAI

                    from dourmouse.config import load_freellmapi_config

                    freellmapi_cfg = load_freellmapi_config()
                    session.config = freellmapi_cfg
                    session.client = OpenAI(
                        api_key=freellmapi_cfg.api_key or "no-key-configured",
                        base_url=freellmapi_cfg.base_url,
                    )
                report = session.ask(
                    prompt,
                    # Phase 5: an autonomous-mode turn gets a real, larger
                    # turn ceiling (still layered under the existing
                    # governance.BudgetLimits max_calls=40 outer bound —
                    # see _AUTONOMOUS_MAX_TURNS's own comment) and
                    # force_plain_dispatch=True so a REQUIRES_CONFIRMATION
                    # tool stays reachable/pausable for the whole run
                    # instead of being silently refused by Claude Front
                    # Mode's own confirmation_gate=None (mcp_bridge.py).
                    max_turns=_AUTONOMOUS_MAX_TURNS if autonomous else 8,
                    event_sink=sink,
                    model=model_override,
                    voice=voice_channel,
                    display_text=raw_prompt,
                    screen=screen,
                    # v13: a real bug fixed here, live-caught through an
                    # actual directive against the CODE screen's "docs"
                    # toolchain — this used to rely PURELY on the wrapped
                    # "[ROUTING DIRECTIVE]..." sentence above being read
                    # correctly by the model, never on the real forced_agent
                    # mechanism dispatch.py already built to bypass
                    # build_plan()'s comma-splitting fallback. Live-
                    # reproduced: a slideshow request with real commas in
                    # it got split into 3 fragments routed to the wrong
                    # agents. `focus_agent` is already validated above
                    # against the real subagent_names, so passing it
                    # straight through is safe.
                    forced_agent=focus_agent or None,
                    should_stop=stream.should_stop,
                    force_plain_dispatch=autonomous or force_ollama or force_freellmapi,
                )
            except Exception as exc:  # surface real failures to the UI
                error_msg = str(exc)
            finally:
                session.confirmation_gate = previous_gate
                session.client = previous_client
                session.config = previous_config
                # Defensive: this gate instance is shared across every
                # caller (including hands_free's own session.ask, which
                # never touches .autonomous at all) — never leave a stale
                # True sitting on it for the NEXT unrelated call to
                # silently inherit.
                gate.autonomous = False
                if tab_id:
                    self.server.confirm_resolvers_by_tab.pop(tab_id, None)
                else:
                    self.server.confirm_resolver = None
                gate.set_emit(lambda _e: None)
                if artifacts_store is not None:
                    artifacts_store.set_sink(None)

        # Emit the terminal event AFTER the lock is released so a queued
        # second request can immediately start its own run. It rides the
        # sink (stream.emit happens inside sink) so the ActivityTracker also
        # resets computing/auth agents to idle promptly — a live agent used
        # in a chat returns to its always-on [LIVE] state on the next poll
        # (v2.8), instead of showing "computing" indefinitely on the map.
        if error_msg is not None:
            sink({"type": "error", "message": error_msg})
            # Real, live-reproduced bug (full-day feature sweep,
            # 2026-09-12): an unhandled exception this deep (observed: a
            # raw urllib.error.HTTPError — "429 Too Many Requests" —
            # escaping all the way up from a cloud backend call under
            # concurrent load) used to end the turn with ONLY this "error"
            # event and no "done" at all. console.html's own lastError
            # fallback (see its "error" case comment) exists PRECISELY to
            # turn a raw error like this into a real, visible reply instead
            # of a bare "No reply." — but it only runs when a turn actually
            # ends, i.e. on "done", which never arrived here. The result
            # was worse than the bug that fallback was built to fix: not a
            # misleading "No reply.", but nothing shown at all — a
            # permanently blank/stuck-looking bubble. The Claude-streaming
            # sibling path a few lines below this one already gets this
            # right (`final_text = f"ERROR: {exc}"`, both events sent);
            # this makes the main dispatch path do the same.
            sink({"type": "assistant_text", "text": f"ERROR: {error_msg}"})
            sink({"type": "done", "final_text": f"ERROR: {error_msg}", "transcript": []})
            # ChatSession.ask() appends the user's turn to self.messages as
            # its very first step, before any network call — an exception
            # this deep leaves it dangling with no reply, so the NEXT turn
            # would send the model two consecutive user messages in a row.
            # Keep history well-formed the same way the forced-synthesis
            # and Claude-streaming paths already do.
            try:
                session.messages.append({"role": "assistant", "content": f"ERROR: {error_msg}"})
            except Exception:  # noqa: BLE001 - history bookkeeping must never break the response
                pass
        elif report is not None:
            sink(
                {
                    "type": "done",
                    "final_text": report.get("final_text", ""),
                    "transcript": report.get("transcript", []),
                }
            )
        # Terminate the SSE response after done/error so the client gets EOF
        # instead of hanging on keep-alive.
        self.close_connection = True

    def _handle_slash_chat(self, prompt: str, slash, stream, sink) -> None:
        """v5.22.9: route a slash command / All-Hands goal through the same
        SSE stream as normal chat (assistant_text chunks + done).

        ``slash`` is ``(cmd, text)`` from all_hands.parse_slash, or None
        when the prompt matched the "use all resources" natural-language
        detector (then it becomes an /all run). The ALL HANDS window opens
        on the ``allhands_started`` event the HUD listens for. Runs without
        the session lock — no confirmation gate involved.
        """
        from dourmouse import all_hands

        if slash is not None:
            cmd, text = slash
        else:
            cmd, text = "all", prompt
        sink({"type": "brain", "model": f"slash:{cmd}", "escalated": False})
        try:
            result = all_hands.run_slash(cmd, text, owner=self._session_user())
        except Exception as exc:  # noqa: BLE001 -- surface the real failure
            result = {"ok": False, "text": f"ERROR: {exc}"}
        final = str(result.get("text") or "")
        if result.get("run_id"):
            # The dedicated ALL HANDS window opens on this event.
            sink({"type": "allhands_started", "run_id": result["run_id"]})
        sink({"type": "assistant_text", "text": final})
        sink({"type": "done", "final_text": final})
        # v5.22.9 (sweep-found): slash runs bypass ask() so they were never
        # audited — record them in the same hash-chained session ledger.
        try:
            session = getattr(self.server, "session", None)
            if session is not None and hasattr(session, "record_slash"):
                tools = [f"slash:{cmd}"]
                if result.get("run_id"):
                    tools.append("allhands:" + str(result["run_id"]))
                session.record_slash(prompt, final, tools=tools)
        except Exception:  # noqa: BLE001 -- an audit failure never breaks chat
            pass

    def _handle_code_claude_passthrough(self, prompt: str, screen: str, sink, session, session_lock) -> None:
        """v13.2: the CODE screen's CLAUDE CODE toolchain, talking to the
        real Claude Code CLI directly and LIVE — explicit user request
        ("I only want to be talking to claude directly when doing so",
        "same thought tokens", "exact same experience as ... the
        terminal"). code_backends.stream_claude does the real work (see
        its own module docstring for the event-translation detail); this
        just wires its callbacks onto the SAME sink/SSE vocabulary every
        other screen already renders (assistant_delta/thinking_delta/
        tool_use/tool_result/done) — a real, no-adapter drop-in, not a new
        client-side rendering path.

        No confirmation_gate here (same as _handle_slash_chat right
        above): this is a real separate program with its OWN tool
        permissions, never Dourmouse's orchestrator loop or roster prompt.

        ``session``/``session_lock`` (2026-09-15, real live-reported bug:
        "when models switch then the model it switches to doesn't have
        the memory of the chat, it continues with its own thread"): the
        real cause was TWO separate bugs stacked on each other. First,
        this handler used to look up ``self.server.session`` directly
        instead of the caller's already-correctly-resolved PER-TAB
        session (_session_gate_lock_for_tab) — a multi-tab conversation's
        own audit trail (record_slash below) was silently written against
        the wrong, global session. Second, and the real reason switching
        DIRECTIVE VIA away from CLAUDE lost context entirely: a Claude-CLI
        turn never appended anything to ``session.messages`` at all (only
        to the separate audit ledger via record_slash, which the NEXT
        turn's dispatch loop never reads) — Ollama/FreeLLMAPI build their
        own turn's context purely from ``session.messages``, so a turn
        answered by Claude was completely invisible to whichever backend
        was picked next, and vice versa (a Claude CLI turn started fresh
        with no memory of what Ollama had just answered, since Claude's
        own session continuity is a SEPARATE thing — code_backends' own
        per-tab CLI session file, keyed by ``screen``/tab, never touched
        by ``session.messages`` either). Appending this turn's real
        exchange to the shared ``session.messages`` below closes the
        "switch AWAY from Claude" half of that gap: whatever backend
        answers next sees it. The reverse direction (an Ollama-answered
        turn's own memory reaching a LATER Claude CLI turn) is handled
        right below, by prefixing a short recap of session.messages onto
        what Claude CLI actually sees — Claude's own CLI session state
        isn't a Python list this process can just append to, so this is
        the one real mechanism available: tell it what it may have
        missed, in the prompt itself. Worst case (Claude already knows a
        recapped exchange via its own --resume continuity) is harmless
        redundancy, not a correctness bug; the alternative (say nothing)
        is the actual live-reported bug this whole fix exists for.
        """
        import time

        from dourmouse import code_backends
        from dourmouse.general_roster import _PROJECT_ROOT

        start = time.perf_counter()
        sink({"type": "brain", "model": "claude-code-cli", "local": False})
        final_text = ""

        # Build the recap BEFORE anything appends this turn's own
        # exchange to session.messages (right after stream_claude
        # returns, below) — otherwise the current prompt would recap
        # itself. Last 3 exchanges (6 messages) is deliberately small:
        # enough to bridge a real backend switch, not so much it crowds
        # out Claude's own --resume continuity or the actual request.
        claude_prompt = prompt
        try:
            if session is not None and hasattr(session, "messages"):
                from dourmouse import privacy

                # R5-9, R5-10: what Private mode or a NEVER no longer allows leaves the history first, and the
                # recap is swapped for placeholders like any other text that goes to a cloud model.
                with session_lock:
                    privacy.scrub_history(
                        session.messages, private=privacy.PrivacyStore().private_for(privacy.current_chat() or "default"))
                    history = [m for m in session.messages if m.get("role") in ("user", "assistant")]
                recent = history[-6:]
                if recent:
                    recap_map = privacy.mapping_for_current_chat()
                    lines = [
                        f"{m['role'].upper()}: {privacy.history_safe(str(m.get('content', ''))[:1000], recap_map)}"
                        for m in recent
                    ]
                    claude_prompt = (
                        "[Recent conversation on this device, possibly answered by a "
                        "different backend you have no memory of — for context only, "
                        "not part of this request unless relevant]\n"
                        + "\n".join(lines)
                        + f"\n\n[Current request]: {prompt}"
                    )
        except Exception:  # noqa: BLE001 -- a recap failure must never block the real turn
            claude_prompt = prompt

        def _on_claude_usage(usage: dict[str, Any]) -> None:
            # v13.6: real usage bar -- persist AND emit live so a
            # connected client can show this turn's real cost the
            # instant it's known, not just via a separately-polled
            # /api/usage total.
            from dourmouse.usage_tracker import record_claude_usage

            record_claude_usage(usage)
            sink({"type": "usage", "backend": "claude", **usage})

        try:
            final_text = code_backends.stream_claude(
                claude_prompt,
                cwd=str(_PROJECT_ROOT),
                timeout=300,
                # Each tab is its own workspace, so each gets its own Claude
                # session. Without this every tab shared one conversation:
                # two used in parallel interleaved their turns, and an answer
                # meant for one could surface in the other.
                tab=screen,
                on_delta=lambda text: sink({"type": "assistant_delta", "text": text}),
                on_thinking=lambda text: sink({"type": "thinking_delta", "text": text}),
                on_tool_use=lambda name, args: sink(
                    {"type": "tool_use", "name": name, "raw_arguments": args}
                ),
                on_tool_result=lambda text: sink(
                    {"type": "tool_result", "name": "claude", "text": text}
                ),
                on_usage=_on_claude_usage,
            )
        except Exception as exc:  # noqa: BLE001 -- surface the real failure, never fabricate
            sink({"type": "error", "message": str(exc)})
            final_text = f"ERROR: {exc}"
        else:
            sink({"type": "assistant_text", "text": final_text})
            sink({"type": "done", "final_text": final_text})
        # Bypasses session.ask() same as the slash-command path above —
        # same audit gap, same fix.
        try:
            if session is not None and hasattr(session, "record_slash"):
                session.record_slash(
                    prompt, final_text, tools=["code_claude"], screen=screen,
                    elapsed_ms=(time.perf_counter() - start) * 1000.0,
                )
        except Exception:  # noqa: BLE001 -- an audit failure never breaks chat
            pass
        # 2026-09-15, real fix for the cross-backend memory gap (see this
        # method's own docstring): a later Ollama/FreeLLMAPI-answered turn
        # on this SAME tab builds its context purely from
        # session.messages, which a Claude-CLI turn never touched before
        # this. Appended under the same per-tab lock ask() itself uses for
        # every other backend's own append, so a concurrent turn on this
        # tab can never interleave with it mid-write.
        try:
            if session is not None and hasattr(session, "messages"):
                from dourmouse import privacy

                # R5-10: the owner saw the real values; the model's history keeps placeholders, as in the
                # dispatch loop. The answer carries the sources Claude read through the bridge (R5-9).
                kept: dict[str, Any] = {"role": "assistant",
                        "content": privacy.history_safe(final_text, privacy.mapping_for_current_chat())}
                if privacy.chat_sources():
                    kept[privacy.PRIV_TAG] = privacy.chat_sources()
                with session_lock:
                    session.messages.append({"role": "user", "content": prompt})
                    session.messages.append(kept)
        except Exception:  # noqa: BLE001 -- a memory-sync failure never breaks chat
            pass

    def _handle_events(self) -> None:
        """v5.9: long-lived server-push SSE for the HUD feed.

        Registers this response's stream on the server's broadcast hub, then
        blocks reading the request body until the client disconnects (the
        loop ends on EOF/ConnectionReset; ``finally`` unregisters the
        stream). The broadcast hub pushes watcher events from its own
        thread while this handler simply holds the connection open.
        """
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        stream = _SSEStream(self.wfile)
        hub = getattr(self.server, "events_broadcast", None)
        if hub is None:
            # No hub (tests / unusual server) — emit nothing, close cleanly.
            self.close_connection = True
            return
        hub.register(stream)
        # Late subscriber honesty: the watcher emitted its "online/offline"
        # event at CONNECT time, before this browser attached — replay the
        # current status so the HUD always knows the watch state.
        watcher = getattr(self.server, "freebuff_watcher", None)
        if watcher is not None:
            state = "online" if watcher.online else "offline"
            stream.emit(
                {
                    "type": "freebuff_watch",
                    "state": state,
                    "detail": "" if watcher.online else "app unreachable",
                }
            )
        try:
            while True:
                try:
                    readable, _, _ = select.select([self.connection], [], [], _SSE_KEEPALIVE_SECONDS)
                    if readable:
                        if not self.connection.recv(1024):
                            break
                    elif not stream.ping():
                        break
                except (ConnectionResetError, OSError, ValueError):
                    break
        finally:
            hub.unregister(stream)
            stream.close()
            self.close_connection = True

    def _resolve_confirmation(self, confirm_id: str, approved: bool, tab_id: str = "") -> bool:
        """Resolve a pending confirmation via the shared (or, with a real
        tab_id, per-tab — backlog #7) gate resolver.

        The gate lives on the active chat request thread; ``confirm_resolver``
        is the handle to reach it. This is the ONE path that resolves a
        confirmation — both the UI-click POST /api/confirm handler and the
        "just say send" chat intercept call through here so approval logic
        never forks. An empty tab_id resolves to the same shared
        ``self.server.confirm_resolver`` as before this method took a
        tab_id at all.
        """
        tab_id = (tab_id or "").strip()
        if tab_id:
            resolver = self.server.confirm_resolvers_by_tab.get(tab_id)
        else:
            resolver = getattr(self.server, "confirm_resolver", None)
        if resolver is None:
            return False
        return resolver(confirm_id, approved)

    def _handle_confirm(self) -> None:
        body = self._read_json_body()
        confirm_id = body.get("id") or ""
        approved = bool(body.get("approved"))
        tab_id = (body.get("tab_id") or "").strip()
        has_resolver = (
            tab_id in self.server.confirm_resolvers_by_tab
            if tab_id
            else getattr(self.server, "confirm_resolver", None) is not None
        )
        if not has_resolver:
            self._send_json({"ok": False, "error": "no active chat"}, status=409)
            return
        ok = self._resolve_confirmation(confirm_id, approved, tab_id=tab_id)
        if ok:
            from dourmouse.phone import transcript

            phone_dev = transcript.device_of_tab(tab_id)
            if phone_dev:
                transcript.add(phone_dev, "answer", "Approved" if approved else "Denied",
                               via="iPhone" if getattr(self, "_via_proxy", False) else "Mac", approval=str(confirm_id)[:64])
        self._send_json({"ok": ok, "id": confirm_id, "approved": approved})

    def _handle_login(self) -> None:
        """POST /api/login — exchange the token for a session cookie.

        Body: {"token": "..."}. On success sets HttpOnly dourmouse_session
        cookie (SameSite=Strict, Path=/) and returns ok. On failure 401.
        When no token is configured (loopback posture) returns ok:False with
        enabled:False so a stray login page can't confuse anyone.
        """
        token = getattr(self.server, "access_token", "") or ""
        body = self._read_json_body()
        provided = body.get("token")
        provided = provided.strip() if isinstance(provided, str) else ""
        if not token:
            self._send_json({"ok": False, "enabled": False})
            return
        # Phase H, A9: a client that keeps guessing is slowed and then refused
        # for a while (per address), instead of being allowed unlimited tries.
        ip = (self.client_address[0] if self.client_address else "") or ""
        wait = _login_lockout_remaining(self.server, ip)
        if wait > 0:
            self._send_json(
                {"ok": False, "error": "too many failed attempts", "retry_after": int(wait) + 1},
                status=429,
                headers={"Retry-After": str(int(wait) + 1)},
            )
            return
        if not provided or not hmac.compare_digest(provided.encode("utf-8", "replace"), token.encode("utf-8")):
            _record_login_failure(self.server, ip)
            time.sleep(_LOGIN_FAILURE_DELAY_S)
            self._send_json({"ok": False, "error": "invalid token"}, status=401)
            return
        # Phase H, A9: the cookie holds a signed, expiring session value, not
        # the access token itself, so whoever reads a cookie jar does not get
        # the permanent token. Changing the token signs every session out.
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header(
            "Set-Cookie",
            f"dourmouse_session={_login_cookie_value(token)}; Path=/; HttpOnly; SameSite=Strict; "
            f"Max-Age={_LOGIN_COOKIE_TTL_S}",
        )
        self.send_header("Content-Length", str(len(b'{"ok": true}')))
        self.end_headers()
        self.wfile.write(b'{"ok": true}')

    # -- v5.15: Google OAuth login (per-user identity) -------------------- #

    def _google_redirect_uri(self) -> str:
        """The callback URL for THIS request's Host header.

        Loopback (http://127.0.0.1:<port>/api/auth/google/callback) works as-is
        with Google OAuth. Non-loopback deployments must either serve https or
        register the exact http redirect in Google Cloud Console — the Host
        header is sanitized (hostname / IPv4 / bracketed IPv6 only) so it can
        never inject a path or header (same guard as the pairing page).

        The Host header's PORT is honored when present and sane (reviewer-
        caught: behind a proxy the external port differs from server_port, and
        sending the wrong port makes Google reject with redirect_uri_mismatch).

        DOURMOUSE_OAUTH_REDIRECT_BASE overrides all of it. This matters
        because Google only accepts plain-http redirects on loopback: reach
        this server over a VPN address (e.g. a Tailscale 100.x IP) and the
        derived URI is non-loopback http, which Google rejects outright with
        "Error 400: invalid_request" — before the user ever sees a consent
        screen. Pinning the registered loopback URI here lets sign-in work
        from any host, provided the browser can still reach that loopback
        address (an SSH tunnel, or a browser on the server itself).
        """
        pinned = os.environ.get("DOURMOUSE_OAUTH_REDIRECT_BASE", "").strip()
        if pinned:
            return pinned.rstrip("/") + "/api/auth/google/callback"

        host_header = self.headers.get("Host", "") or ""
        host, port = host_header, None
        # "host:port" splits on the LAST colon; bracketed IPv6 "[::1]:8765"
        # is safe because the brackets group the colons.
        has_unbracketed_port = ":" in host_header and not host_header.startswith("[")
        has_bracketed_port = host_header.startswith("[") and "]:" in host_header
        if has_unbracketed_port or has_bracketed_port:
            host, _, port = host_header.rpartition(":")
        if not _SAFE_HOST_RE.match(host or "") or "/" in host:
            host, port = "127.0.0.1", None
        if port is None or not port.isdigit() or not (1 <= int(port) <= 65535):
            port = str(self.server.server_port)
        return f"http://{host}:{port}/api/auth/google/callback"

    def _handle_auth_status(self) -> None:
        """GET /api/auth/status — honest Google-login readiness + who I am."""
        from dourmouse.google_auth import status as google_status

        payload = google_status()
        payload["me"] = self._session_user()
        payload["token_gate"] = bool(getattr(self.server, "access_token", ""))
        self._send_json(payload)

    def _prune_oauth_pending(self) -> None:
        """Drop abandoned OAuth flows older than the TTL (reviewer-caught:
        a user who never completes consent would otherwise leak one dict
        entry per attempt forever). Entries without a parseable ``created``
        (legacy/planted) are treated as stale too. Also prunes the
        system-browser claim slots (v5.22.11) — same TTL, same discipline.
        Caller holds oauth_lock; the claim slots are pruned under claim_lock
        (lock order: oauth_lock then claim_lock, never the reverse)."""
        cutoff = datetime.now().timestamp() - _OAUTH_PENDING_TTL_SECONDS
        stale = [
            state
            for state, pending in self.server.oauth_pending.items()
            if _pending_created_ts(pending) is None
            or _pending_created_ts(pending) < cutoff
        ]
        for state in stale:
            self.server.oauth_pending.pop(state, None)
        claims = getattr(self.server, "claim_pending", {})
        with getattr(self.server, "claim_lock", threading.Lock()):
            stale_claims = [
                code
                for code, claim in claims.items()
                if _pending_created_ts(claim) is None
                or _pending_created_ts(claim) < cutoff
            ]
            for code in stale_claims:
                claims.pop(code, None)

    def _handle_google_start(self) -> None:
        """GET /api/auth/google/start[?claim=1] — 302 to Google consent (PKCE).

        v5.22.11: a ``claim`` parameter asks for the system-browser bridge.
        Google refuses sign-in inside the desktop app's embedded WebKit
        webview, so the consent page opens in the user's REAL browser, the
        callback parks the completed session, and the webview adopts it via
        GET /api/auth/claim. Without ``claim`` the flow is unchanged (plain
        in-app redirect).

        FW A-20: the claim secret is minted HERE, never taken from the
        request (the value of ``claim`` is ignored; only its presence counts).
        It reaches only the requesting browser, as an HttpOnly cookie scoped
        to /api/auth, so only that browser can redeem the parked session."""
        import secrets

        from dourmouse import google_auth

        if not google_auth.google_configured():
            self._send_json(
                {"ok": False, "error": "Google OAuth NOT CONFIGURED — see /api/auth/status"},
                status=400,
            )
            return
        # Refuse early on a redirect URI Google is guaranteed to reject, and
        # say why. Sending the user to a consent screen that dead-ends on
        # "Error 400: invalid_request" is the worst version of this failure:
        # the cause (reached the server over a non-loopback address) is
        # nowhere in the message Google shows.
        redirect_uri = self._google_redirect_uri()
        host = urllib.parse.urlparse(redirect_uri).hostname or ""
        if not (host in ("127.0.0.1", "::1", "localhost") or redirect_uri.startswith("https://")):
            self._send_json(
                {
                    "ok": False,
                    "error": (
                        f"Google will reject this sign-in: the redirect URI is "
                        f"{redirect_uri!r}, and Google only accepts plain http "
                        "redirects on loopback (127.0.0.1 / localhost)."
                    ),
                    "fix": (
                        "Reach Dourmouse on http://127.0.0.1:<port> to sign in "
                        "(an SSH tunnel works: "
                        "ssh -N -L 8765:127.0.0.1:8765 <user>@<host>), or set "
                        "DOURMOUSE_OAUTH_REDIRECT_BASE=http://127.0.0.1:8765 "
                        "to always use the URI registered in Google Cloud Console."
                    ),
                    "redirect_uri": redirect_uri,
                },
                status=400,
            )
            return

        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        # The caller may ask for the bridge but never picks its code (A-20).
        claim = secrets.token_urlsafe(32) if "claim" in qs else None
        # W2R-1: the bind cookie is host-only, so it must be set by the host the
        # callback will land on. When DOURMOUSE_OAUTH_REDIRECT_BASE pins the
        # callback elsewhere (loopback behind a tunnel while the page was opened
        # on a Tailscale address), hand the browser over to that host first and
        # start the flow there. The target is the operator's own pinned base,
        # never a request value; "handoff" only stops a second hop.
        if not claim and "handoff" not in qs:
            callback = urllib.parse.urlparse(redirect_uri)
            asked = _host_name_of(self.headers.get("Host", ""))
            if asked and asked != (callback.hostname or "").lower():
                self.send_response(302)
                # Same base as the callback URI (a pinned base may carry a path prefix), "start" for "callback".
                start_url = redirect_uri[: -len("callback")] + "start?handoff=1"
                self.send_header("Location", start_url)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        # The in-app flow finishes in the browser that started it; bind it.
        bind = None if claim else secrets.token_urlsafe(32)
        state = secrets.token_urlsafe(24)
        verifier, challenge = google_auth.new_pkce()
        redirect_uri = self._google_redirect_uri()
        with self.server.oauth_lock:
            self._prune_oauth_pending()
            self.server.oauth_pending[state] = {
                "verifier": verifier,
                "redirect_uri": redirect_uri,
                "redirect_to": "/",
                "claim": claim,
                "bind": bind,
                "created": datetime.now().isoformat(),
            }
        # Real friction, live-caught (2026-09-13): authorization_url's own
        # default forces Google's FULL permission-grant screen on every
        # single login, even the hundredth, for an account that already
        # granted everything -- most "Sign in with X" buttons only do
        # that once. Can't check "does THIS identity already have a
        # refresh token" before Google even tells us who's signing in,
        # but CAN check "has this install ever completed a real Google
        # connection before" -- on a fresh install, force the full
        # consent screen (guarantees the refresh_token this app's own
        # long-lived-session feature depends on); once at least one real
        # connection exists, ask Google for account-picker only, letting
        # Google itself decide whether re-consent is actually needed —
        # its normal behavior for a return visit with unchanged scopes.
        _store = google_auth.auth_store()
        prompt = "select_account" if (_store is not None and _store.all_user_emails()) else "consent"
        url = google_auth.authorization_url(redirect_uri, state, challenge, prompt=prompt)
        # finding #181 (U1-9): the sign-in pages ask for the consent URL as JSON so a fetch does not
        # follow the redirect cross-origin (the browser rejects that) and the page can hand the URL
        # to the system browser itself; the claim cookie is still set on this response.
        as_json = (qs.get("format") or [""])[0].lower() == "json"
        if as_json:
            payload = json.dumps({"ok": True, "url": url}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
        else:
            self.send_response(302)
            self.send_header("Location", url)
        if claim:
            self.send_header(
                "Set-Cookie",
                f"{_CLAIM_COOKIE}={claim}; Path=/api/auth; HttpOnly; SameSite=Strict; "
                f"Max-Age={int(_OAUTH_PENDING_TTL_SECONDS)}",
            )
        if bind:
            self.send_header(
                "Set-Cookie",
                f"{_OAUTH_BIND_COOKIE}={bind}; Path=/api/auth; HttpOnly; SameSite=Lax; "
                f"Max-Age={int(_OAUTH_PENDING_TTL_SECONDS)}",
            )
        self.send_header("Cache-Control", "no-store")
        if as_json:
            self.end_headers()
            self.wfile.write(payload)
            return
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _handle_google_callback(self) -> None:
        """GET /api/auth/google/callback?code=..&state=.. — exchange, verify,
        create a user session, redirect to /."""
        from dourmouse import google_auth

        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        code = (qs.get("code") or [""])[0].strip()
        state = (qs.get("state") or [""])[0].strip()
        with self.server.oauth_lock:
            self._prune_oauth_pending()
            pending = self.server.oauth_pending.pop(state, None)
        if pending is None:
            self._send_json(
                {"ok": False, "error": "OAuth state missing/expired — start the login again"},
                status=400,
            )
            return
        bind = pending.get("bind")
        if bind and not hmac.compare_digest(
            _cookie_from(self.headers.get("Cookie", ""), _OAUTH_BIND_COOKIE).encode("utf-8", "replace"),
            str(bind).encode("utf-8", "replace"),
        ):
            # Finished in a different browser than the one that started it:
            # someone else's sign-in link. The state is already spent.
            self._send_json(
                {
                    "ok": False,
                    "error": (
                        "this sign-in was not started in this browser. Go back to the Dourmouse app, "
                        "press Sign in with Google there, and approve it in the browser it opens."
                    ),
                },
                status=400,
            )
            return
        error = (qs.get("error") or [""])[0].strip()
        if error:
            # Google refused consent (access_denied / server error) — the
            # state is consumed (single-use); send the user home with a
            # friendly reason instead of a raw Google 502.
            self.send_response(302)
            self.send_header("Location", "/login?reason=denied")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        try:
            tokens = google_auth.exchange_code(
                code, pending["redirect_uri"], pending["verifier"]
            )
            identity = google_auth.verify_id_token(str(tokens.get("id_token") or ""))
        except RuntimeError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=502)
            return
        # v5.22.13: the post-exchange half must NEVER surface as a bare 500.
        # Any unexpected failure here is logged to stderr (captured by the
        # launchd runner) and returned as a readable 502 JSON — Rule 2.2
        # (honest error, not a raw traceback page).
        try:
            email = identity["email"]
            store = self.server.auth
            if not store.login_allowed(email):
                # finding #157 A3: no session and no stored tokens for a stranger's account
                logging.getLogger(__name__).warning(
                    "google sign-in refused for %s: not this install's account and not on DOURMOUSE_ALLOWED_EMAILS", email
                )
                self.send_response(302)
                self.send_header("Location", "/login?reason=not_allowed")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            store.upsert_user(
                email,
                tokens,
                name=identity.get("name", ""),
                picture=identity.get("picture", ""),
                sub=identity.get("sub", ""),
            )
            sid = store.create_session(email, identity.get("name", ""), identity.get("picture", ""))
            claim = pending.get("claim")
            if claim:
                # v5.22.11: system-browser bridge — the consent page ran in the
                # user's REAL browser (Google blocks WebKit webviews). Park the
                # session under the single-use claim code; the app's webview
                # adopts it via /api/auth/claim and lands on /. The browser is
                # sent to a plain "you can close this tab" page.
                with self.server.claim_lock:
                    self.server.claim_pending[claim] = {
                        "sid": sid,
                        "email": email,
                        "name": identity.get("name", ""),
                        "picture": identity.get("picture", ""),
                        "created": datetime.now().isoformat(),
                    }
                self.send_response(302)
                self.send_header("Location", "/login?claimed=1")
            else:
                self.send_response(302)
                self.send_header("Location", pending.get("redirect_to") or "/")
                # Secure is intentionally omitted: the server is plain HTTP on
                # loopback/LAN (browsers ignore Secure from http:// anyway). If
                # DourMouse is ever served over HTTPS, add Secure here AND on
                # the logout cookie below — HttpOnly + SameSite=Strict already
                # apply.
                self.send_header(
                    "Set-Cookie",
                    f"dourmouse_user_session={sid}; Path=/; HttpOnly; SameSite=Strict; "
                    f"Max-Age={google_auth.session_ttl_seconds()}",
                )
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
        except Exception as exc:  # noqa: BLE001 - log + honest 502, never a bare 500
            _log_traceback(f"google callback post-exchange failed: {exc}")
            self._send_json(
                {"ok": False, "error": f"GOOGLE AUTH: session creation failed: {exc}"},
                status=502,
            )

    def _handle_auth_me(self) -> None:
        """GET /api/auth/me — the signed-in identity, or null."""
        email = self._session_user()
        if email is None:
            self._send_json({"me": None})
            return
        profile = self.server.auth.user_profile(email)
        self._send_json({"me": profile})

    def _handle_auth_claim(self) -> None:
        """GET /api/auth/claim — adopt a system-browser session (v5.22.11).

        The consent page runs in the user's REAL browser (Google blocks
        embedded WebKit webviews); when the callback parks the session, the
        app's webview polls here and lands signed in. FW A-20: the secret is
        the server-minted ``dourmouse_claim`` cookie the start route set on
        THIS browser, never a request parameter, so a party that merely
        knows or chose a value cannot redeem. Single use, and expires with
        the OAuth TTL. Pre-auth (like /api/auth/status) because the caller
        has no session yet; the cookie is the proof, plus the owner proof
        when the owner gate is enforced."""
        from dourmouse import google_auth

        # The poll comes from the app window, which holds the owner secret.
        # Without this, whoever started a flow in their own browser could get
        # the owner to consent and redeem the owner's session with their own
        # claim cookie.
        if not self._is_owner():
            self._send_json({"ok": False, "error": "owner only"}, status=403)
            return
        code = _cookie_from(self.headers.get("Cookie", ""), _CLAIM_COOKIE)
        if not code:
            self._send_json({"ok": False, "error": "claim cookie required"}, status=400)
            return
        with self.server.oauth_lock:
            self._prune_oauth_pending()
        with self.server.claim_lock:
            # Spent whether or not it turns out to be stale: one redemption ever.
            claim = self.server.claim_pending.pop(code, None)
        if claim is not None:
            ts = _pending_created_ts(claim)
            if ts is None or ts < datetime.now().timestamp() - _OAUTH_PENDING_TTL_SECONDS:
                claim = None
        if claim is None:
            self._send_json(
                {"ok": False, "error": "claim unknown/expired - start the login again"},
                status=404,
            )
            return
        sid = claim["sid"]
        # Same cookie contract as the in-app callback: HttpOnly, SameSite,
        # same long lifetime. The claim cookie is spent, so clear it.
        self._send_json(
            {"ok": True, "me": {
                "email": claim["email"],
                "name": claim.get("name", ""),
                "picture": claim.get("picture", ""),
            }},
            headers={
                "Set-Cookie": (
                    f"dourmouse_user_session={sid}; Path=/; HttpOnly; SameSite=Strict; "
                    f"Max-Age={google_auth.session_ttl_seconds()}"
                ),
            },
        )

    def _handle_auth_logout(self) -> None:
        """POST /api/auth/logout — end the user session + clear the cookie.

        Also best-effort REVOKES the user's Google refresh token so a stolen
        token cannot outlive the logout (reviewer-caught dead code: the
        revoke helper now has a caller). Failures never block logout.
        """
        from dourmouse import google_auth

        store = getattr(self.server, "auth", None)
        email = self._session_user()
        if store is not None and email is not None:
            try:
                refresh = store.user_tokens(email).get("refresh_token")
                if refresh:
                    google_auth.revoke_token(str(refresh))
            except Exception:  # noqa: BLE001,S110 - best-effort, logout must not fail
                pass
        cookie = self.headers.get("Cookie", "")
        for part in cookie.split(";"):
            name, _, value = part.strip().partition("=")
            if name == "dourmouse_user_session" and store is not None:
                store.delete_session(value.strip())
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        # Same caveat as the login cookie: Secure belongs here too once the
        # server can be served over HTTPS (plain-HTTP loopback today).
        self.send_header(
            "Set-Cookie",
            "dourmouse_user_session=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0",
        )
        self.send_header("Content-Length", str(len(b'{"ok": true}')))
        self.end_headers()
        self.wfile.write(b'{"ok": true}')

    def _handle_mobile_page(self) -> None:
        """v5.13: GET /mobile — phone-pairing page with real QR codes.

        Server-rendered from ui/mobile.html: fills the connection status
        (access token configured + non-loopback binding?), the phone-
        reachable URLs (LAN + Tailscale via mobile_link.detect_addresses)
        each with a REAL scannable QR (segno svg_data_uri — honest: if
        segno is missing the QR block is omitted, never faked), and the
        steps. Reached without auth so a fresh phone can land on it.
        """
        from dourmouse import mobile_link

        token = getattr(self.server, "access_token", "") or ""
        # Phase H, A9: the page lists this Mac's LAN and Tailscale addresses.
        # The Mac itself (loopback) and a signed-in client may see them; a
        # client on the network that has not shown the token is sent to the
        # login page instead. The QR codes are meant to be read off the Mac's
        # own screen, so pairing a fresh phone is unchanged.
        ip = (self.client_address[0] if self.client_address else "") or ""
        if token and not request_guard.is_loopback(ip) and not self._authorized():
            self._send_unauthorized()
            return
        addrs = mobile_link.detect_addresses()
        # The port the phone is actually hitting comes from the Host header
        # (or the default). QR encodes the LOGIN page — the token entry the
        # phone needs first.
        host_header = (self.headers.get("Host") or "").strip()
        port = _DEFAULT_PORT
        hostname = host_header
        if ":" in host_header:
            maybe_host, maybe_port = host_header.rsplit(":", 1)
            if maybe_port.isdigit():
                port = int(maybe_port)
                hostname = maybe_host
        # The URL the phone actually used (Host header), validated, so the QR
        # always points back at itself — works for Tailscale DNS names, LAN
        # IPs, and router hostnames alike, not just the detected addresses.
        self_host = _phone_url_host(hostname)

        if token:
            status = (
                "<span class='ok'>REMOTE ACCESS: CONFIGURED</span><br>"
                "Token gate active — non-loopback clients must present the "
                "token (constant-time check, cookie session)."
            )
        else:
            status = (
                "<span class='warn'>REMOTE ACCESS: NOT CONFIGURED</span><br>"
                "No DOURMOUSE_ACCESS_TOKEN on the server — the phone cannot "
                "authenticate. On your Mac run:<br>"
                "<div class='cmd'>python -m dourmouse.mobile_link</div>"
            )

        qr_urls: list[str] = []
        for ip in addrs["lan"]:
            qr_urls.append(
                f"<div class='urlrow'>"
                f"<div class='qr'>{_qr_svg(mobile_link.pairing_url(ip, port))}</div>"
                f"<div class='meta'><div class='label'>LAN // SAME WI-FI</div>"
                f"<div class='url'>{mobile_link.pairing_url(ip, port)}</div>"
                f"<div class='note'>open in Safari — or scan with the Camera app</div>"
                f"</div></div>"
            )
        for ip in addrs["tailscale"]:
            qr_urls.append(
                f"<div class='urlrow'>"
                f"<div class='qr'>{_qr_svg(mobile_link.pairing_url(ip, port))}</div>"
                f"<div class='meta'><div class='label'>TAILSCALE // ANYWHERE</div>"
                f"<div class='url'>{mobile_link.pairing_url(ip, port)}</div>"
                f"<div class='note'>phone needs the Tailscale app on the same tailnet</div>"
                f"</div></div>"
            )
        primary: list[str] = []
        if self_host and self_host not in addrs["lan"] and self_host not in addrs["tailscale"]:
            # A phone that reached /mobile via a host the machine's own
            # detection did not list (Tailscale DNS name, router hostname):
            # lead with the URL it is ALREADY on, so the QR is self-consistent.
            self_url = f"http://{self_host}:{port}/login"
            primary.append(
                f"<div class='urlrow'>"
                f"<div class='qr'>{_qr_svg(self_url)}</div>"
                f"<div class='meta'><div class='label'>THIS DEVICE // the URL you opened</div>"
                f"<div class='url'>{self_url}</div>"
                f"<div class='note'>scan to go straight to the access gate</div>"
                f"</div></div>"
            )
        urls_html = "".join(primary + qr_urls) if (primary or qr_urls) else (
            "<span class='bad'>NO PHONE-REACHABLE ADDRESS FOUND</span><br>"
            "This Mac has no private IPv4 (Wi-Fi/Ethernet) and no Tailscale "
            "interface. On the Mac: join Wi-Fi or run 'tailscale up'."
        )

        template = (_UI_DIR / "mobile.html").read_text(encoding="utf-8")
        body = (
            template.replace("{{STATUS}}", status)
            .replace("{{URLS}}", urls_html)
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body.encode("utf-8"))))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body.encode("utf-8"))

    def _handle_setup(self, path: str) -> None:
        """v8.9 first-run setup endpoints.

        Three actions, all bounded: validate a key against the real API,
        probe a node, and save an ALLOWLISTED set of config values. Nothing
        here can execute a tool or read arbitrary files, which is why it is
        safe to expose before a session exists.
        """
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            body = json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, OSError):
            self._send_json({"ok": False, "detail": "malformed request"}, status=400)
            return
        try:
            from dourmouse import firstrun

            if path == "/api/setup/validate-key":
                self._send_json(firstrun.validate_nvidia_key(body.get("api_key", "")))
            elif path == "/api/setup/probe-node":
                self._send_json(firstrun.probe_node(body.get("url", "")))
            elif path == "/api/setup/save":
                self._send_json(firstrun.save_config(body.get("values") or {}))
            elif path == "/api/setup/restart":
                self._send_json(firstrun.restart_app())
            else:
                self._send_json({"ok": False, "detail": "unknown setup action"}, status=404)
        except Exception as exc:  # noqa: BLE001 - setup must never 500
            self._send_json({"ok": False, "detail": str(exc)[:200]}, status=200)

    # -- world-monitor-expansion: orchestrator model setting -------------- #
    #
    # Backend half of a Settings UI picker being built separately (another
    # agent), for "which model does the top-level orchestrator run on".
    # GET returns the current effective value plus a real availability
    # catalog; POST persists a choice via config.save_orchestrator_model_
    # setting, which config.model_for_agent("orchestrator") then reads back
    # fresh from disk on the orchestrator's next turn (see config.py's own
    # docstring for the full precedence: env override > persisted setting >
    # built-in default > plain default model).

    def _orchestrator_backend_catalog(self) -> list[dict[str, Any]]:
        """Real availability of every backend the orchestrator-model
        setting can point at: the 3 core system backends load_llm_config()
        already chooses among (nvidia/ollama/omniroute), plus the wider
        coding-family menu code_backends.py / cn_backends.py already wire
        up for the code_* agents (deepseek/qwen/glm/kimi/codex/claude) —
        surfaced here too since a user may reasonably want the orchestrator
        itself pointed at one of them.

        Every entry is a REAL probe or a REAL env-var check (Rule 2.2) — a
        backend with no key/CLI/reachable server reports configured=False
        WITH the real reason, never omitted and never guessed.
        """
        from dourmouse import code_backends
        from dourmouse import config as cfg_mod

        entries: list[dict[str, Any]] = []

        nvidia_key = bool(os.environ.get("NVIDIA_API_KEY", "").strip())
        entries.append({
            "name": "nvidia",
            "configured": nvidia_key,
            "model": os.environ.get("NVIDIA_MODEL", "").strip() or cfg_mod.NVIDIA_DEFAULT_MODEL,
            "detail": "NVIDIA_API_KEY set" if nvidia_key else "NVIDIA_API_KEY not set",
        })
        try:
            ollama_ok = cfg_mod.ollama_available(timeout=0.75)
        except Exception:  # noqa: BLE001 - a probe must never break the endpoint
            ollama_ok = False
        entries.append({
            "name": "ollama",
            "configured": ollama_ok,
            "model": os.environ.get("OLLAMA_MODEL", "").strip() or cfg_mod.OLLAMA_DEFAULT_MODEL,
            "detail": "local server answered" if ollama_ok
                      else "local Ollama server not reachable at 127.0.0.1:11434",
        })
        try:
            omni_ok = cfg_mod.omniroute_available(timeout=0.75)
        except Exception:  # noqa: BLE001 - a probe must never break the endpoint
            omni_ok = False
        entries.append({
            "name": "omniroute",
            "configured": omni_ok,
            "model": os.environ.get("OMNIROUTE_MODEL", "").strip() or cfg_mod.OMNIROUTE_DEFAULT_MODEL,
            "detail": "gateway answered" if omni_ok else "OmniRoute gateway not reachable",
        })

        for name in ("deepseek", "qwen", "glm", "kimi", "codex"):
            try:
                _base, _key, model = code_backends.load_backend(name)
                entries.append({"name": name, "configured": True, "model": model, "detail": "configured"})
            except RuntimeError as exc:
                entries.append({"name": name, "configured": False, "model": "", "detail": str(exc)[:200]})

        # claude: routed via the CLI, not load_backend() — code_backends.py
        # has no "claude" branch (_run_claude shells out directly). Probe
        # the CLI the same way run_code_task's claude path does.
        try:
            from dourmouse.general_roster import _find_claude_cli

            cli = _find_claude_cli()
            entries.append({
                "name": "claude",
                "configured": cli is not None,
                "model": "",
                "detail": ("Claude Code CLI found on PATH" if cli is not None
                           else "Claude Code CLI ('claude') not found on PATH"),
            })
        except Exception as exc:  # noqa: BLE001 - a probe must never break the endpoint
            entries.append({"name": "claude", "configured": False, "model": "", "detail": str(exc)[:200]})

        return entries

    def _resolve_orchestrator_backend_model(self, backend: str) -> tuple[bool, str, str]:
        """(configured, model, detail) for one backend name from the SAME
        catalog _orchestrator_backend_catalog builds — used by the POST
        handler to resolve a {"backend": "<name>"} choice server-side."""
        name = (backend or "").strip().lower()
        for entry in self._orchestrator_backend_catalog():
            if entry["name"] == name:
                return bool(entry["configured"]), str(entry["model"]), str(entry["detail"])
        return False, "", f"unknown backend {backend!r}"

    def _active_llm_backend_name(self) -> str:
        """The REAL, currently-active backend identity ('nvidia'/'ollama'/
        'omniroute'/''), read from the actual resolved config object on
        self.server.config rather than re-deriving DOURMOUSE_LLM_BACKEND's
        'auto' resolution logic a second time (that logic already ran once,
        in config.load_llm_config(), to build self.server.config — asking
        again here could disagree with it, e.g. if Ollama's reachability
        changed between the two checks). Empty string when the server has
        no config object (a state config.py's own callers already handle
        by degrading, never guessing) — deliberately not a default guess.
        """
        from dourmouse import config as cfg_mod

        cfg = getattr(self.server, "config", None)
        if isinstance(cfg, cfg_mod.NvidiaConfig):
            return "nvidia"
        if isinstance(cfg, cfg_mod.OllamaConfig):
            return "ollama"
        if isinstance(cfg, cfg_mod.OmniRouteConfig):
            return "omniroute"
        return ""

    def _handle_orchestrator_model_get(self) -> None:
        """GET /api/settings/orchestrator-model."""
        from dourmouse import config as cfg_mod

        persisted = cfg_mod.orchestrator_model_setting()
        persisted_backend = cfg_mod.orchestrator_backend_setting()
        env_override = os.environ.get("DOURMOUSE_MODEL_ORCHESTRATOR", "").strip()
        # Real bug fixed here: a persisted model with no matching backend
        # tag (or a backend tag that isn't the CURRENTLY ACTIVE one) is
        # never actually applied by model_for_agent — reporting it as
        # "persisted"/active would be a lie the UI can't tell apart from a
        # setting that genuinely took effect. Report it honestly instead.
        active_backend = self._active_llm_backend_name()
        persisted_is_live = bool(persisted) and persisted_backend == active_backend
        if env_override:
            current, source = env_override, "env_override"
        elif persisted_is_live:
            current, source = persisted, "persisted"
        else:
            cfg = self.server.config
            active_model = (
                cfg.model_for_agent("orchestrator")
                if active_backend and cfg is not None and hasattr(cfg, "model_for_agent")
                else None
            )
            if active_model:
                # The orchestrator runs on the ACTIVE backend's model; a key
                # for another backend that is not in use does not change it
                # (FW A-22).
                current = active_model
                source = "default_nvidia" if active_backend == "nvidia" else "default_active_backend"
            elif os.environ.get("NVIDIA_API_KEY", "").strip():
                # No backend resolved yet AND an NVIDIA key is configured ->
                # default to that backend's model.
                current = os.environ.get("NVIDIA_MODEL", "").strip() or cfg_mod.NVIDIA_DEFAULT_MODEL
                source = "default_nvidia"
            else:
                current = (
                    cfg.model_for_agent("orchestrator")
                    if cfg is not None and hasattr(cfg, "model_for_agent")
                    else None
                )
                source = "default_active_backend"
        self._send_json({
            "current": current,
            "source": source,
            "persisted": persisted or None,
            "persisted_backend": persisted_backend or None,
            "active_backend": active_backend or None,
            "persisted_is_live": persisted_is_live,
            "backends": self._orchestrator_backend_catalog(),
        })

    def _handle_orchestrator_model_post(self) -> None:
        """POST /api/settings/orchestrator-model.

        Body is either ``{"backend": "<name>"}`` (resolved server-side to
        that backend's real current model, via the same catalog GET
        returns) or ``{"model": "<raw model id>"}`` (a manual override for
        a specific model id the catalog doesn't enumerate, e.g. a different
        NVIDIA NIM model). Saving does NOT require the backend to already
        be configured — the setting may point at something the user hasn't
        finished setting up yet; the response says so honestly via
        ``configured`` instead of blocking the save (degrade honestly,
        never crash — same rule every backend loader in this file follows).
        """
        from dourmouse import config as cfg_mod

        body = self._read_json_body()
        model = str(body.get("model") or "").strip()
        backend = str(body.get("backend") or "").strip().lower()
        configured: bool | None = None
        # Real bug fixed here: the catalog GET also lists deepseek/qwen/
        # glm/kimi/codex/claude — real backends, but reached through
        # code_backends.py/cn_backends.py for the CODE screen's OWN
        # toolchain picker, a totally separate dispatch path from the
        # orchestrator's config.model_for_agent(). Picking one of them
        # HERE used to silently persist a value that model_for_agent could
        # never apply to any of NvidiaConfig/OllamaConfig/OmniRouteConfig —
        # a save that reported success but changed nothing. Refuse it
        # honestly instead of accepting an impossible choice.
        _CORE_ORCHESTRATOR_BACKENDS = {"nvidia", "ollama", "omniroute"}
        if backend and backend not in _CORE_ORCHESTRATOR_BACKENDS:
            catalog_names = {e["name"] for e in self._orchestrator_backend_catalog()}
            if backend in catalog_names:
                self._send_json({
                    "ok": False,
                    "detail": (
                        f"{backend!r} can't be the orchestrator's model — it's reached "
                        "through the CODE screen's own toolchain picker, not this "
                        "setting. The orchestrator (the routing brain behind every "
                        "screen) only runs on nvidia, ollama, or omniroute."
                    ),
                })
            else:
                self._send_json({"ok": False, "detail": f"unknown backend {backend!r}"})
            return
        if not model and backend:
            configured, model, detail = self._resolve_orchestrator_backend_model(backend)
            if not model:
                self._send_json({"ok": False, "detail": detail})
                return
        if not model:
            self._send_json({"ok": False, "detail": "provide either 'backend' or 'model'"})
            return
        # A raw model-id override (no backend) can't be safety-checked
        # against any backend, so it's persisted un-tagged — see
        # save_orchestrator_model_setting's own docstring for why an
        # untagged value is never auto-applied by model_for_agent.
        result = cfg_mod.save_orchestrator_model_setting(model, backend=backend)
        if configured is not None:
            result["configured"] = configured
        self._send_json(result)

    def _handle_grounded_mode_post(self) -> None:
        """POST /api/settings/grounded-mode. Body: {"enabled": bool}."""
        from dourmouse import config as cfg_mod

        body = self._read_json_body()
        enabled = bool(body.get("enabled"))
        result = cfg_mod.save_grounded_mode_setting(enabled)
        self._send_json(result)

    def _handle_auto_approve_post(self) -> None:
        """POST /api/settings/auto-approve. Body: {"enabled": bool}."""
        from dourmouse import config as cfg_mod

        body = self._read_json_body()
        enabled = bool(body.get("enabled"))
        result = cfg_mod.save_auto_approve_setting(enabled)
        self._send_json(result)

    def _handle_app_control_dry_run_post(self) -> None:
        """POST /api/settings/app-control-dry-run. Body: {"enabled": bool}."""
        from dourmouse import config as cfg_mod

        body = self._read_json_body()
        enabled = bool(body.get("enabled"))
        result = cfg_mod.save_app_control_dry_run_setting(enabled)
        self._send_json(result)

    def _handle_api_keys_post(self) -> None:
        """POST /api/settings/api-keys. Body: {"name": "OLLAMA_API_KEY"|
        "GEMINI_API_KEY", "value": "..."}. An empty value clears the key —
        see config.save_api_key_setting's own docstring."""
        from dourmouse import config as cfg_mod

        body = self._read_json_body()
        name = str(body.get("name") or "").strip()
        value = str(body.get("value") or "")
        result = cfg_mod.save_api_key_setting(name, value)
        self._send_json(result)

    def _handle_claude_front_mode_post(self) -> None:
        """POST /api/settings/claude-front-mode. Body: {"enabled": bool}."""
        from dourmouse import config as cfg_mod

        body = self._read_json_body()
        enabled = bool(body.get("enabled"))
        result = cfg_mod.save_claude_front_mode_setting(enabled)
        self._send_json(result)

    def _handle_google_full_scopes_post(self) -> None:
        """POST /api/settings/google-full-scopes. Body: {"enabled": bool}."""
        from dourmouse import config as cfg_mod

        body = self._read_json_body()
        enabled = bool(body.get("enabled"))
        result = cfg_mod.save_google_oauth_full_scopes_setting(enabled)
        self._send_json(result)

    def _handle_memory_api(self) -> None:
        """v2.9: honest Store & Learn stats for the dashboard.

        ``active`` means the learning loop is on AND a store is attached
        (DOURMOUSE_LEARN=0 or a missing FTS5 build -> inactive). ``count`` is
        the REAL number of stored facts — evidence, not a stub.
        """
        store = self.server.memory
        active = store is not None and learn_enabled()
        count = 0
        count_error: str | None = None
        if active:
            try:
                count = store.count()
            except Exception as exc:  # noqa: BLE001 - honest, see count_error below
                # Real bug found live-testing decision 5's remote-memory
                # setup: a RemoteMemoryStore that can't reach its machine
                # used to fall through to count=0 here, indistinguishable
                # from "checked, genuinely zero facts" -- exactly the kind
                # of silent-lie /api/memory/search was already fixed to
                # avoid (see its own comment above). count stays 0 for
                # existing callers that only read it as a number; count_error
                # tells anyone who checks that 0 here means "couldn't ask",
                # not "asked, got zero".
                count = 0
                count_error = str(exc)
        payload = {
            "active": active,
            "count": count,
            "gate": (
                "DOURMOUSE_LEARN=0 disables the learning loop"
                if not active
                else "learning loop on"
            ),
        }
        if count_error is not None:
            payload["count_error"] = count_error
        # v14 (user-directed, 2026-09-08): when the store is a
        # LocalFallbackMemoryStore, count() above just genuinely
        # exercised the remote (or fell back), so its own honest
        # last_used_local_fallback/last_remote_error are accurate for
        # THIS request -- never presenting local-fallback results as if
        # they came from the shared remote store (see that class's own
        # docstring for why this signal exists at all).
        from dourmouse.memory_store import LocalFallbackMemoryStore

        if isinstance(store, LocalFallbackMemoryStore):
            payload["store_kind"] = "local_fallback" if store.last_used_local_fallback else "remote"
            payload["remote_reachable"] = not store.last_used_local_fallback
            if store.last_remote_error:
                payload["remote_error"] = store.last_remote_error
        self._send_json(payload)

    def _handle_memory_remote_search(self) -> None:
        """GET /api/memory/search?q=<query>&limit=<n>&source=<optional> —
        the read half of the remote RAG contract (see the route comment
        above). Runs the exact same MemoryStore.search() this server
        already uses locally; a remote Mac's RemoteMemoryStore just calls
        this instead of opening the SQLite file itself."""
        if self.server.memory is None:
            self._send_json(
                {"ok": False, "error": "long-term memory is not configured on this machine"},
                status=409,
            )
            return
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        query = (qs.get("q") or [""])[0]
        source = (qs.get("source") or [None])[0]
        try:
            limit = int((qs.get("limit") or ["10"])[0])
        except ValueError:
            limit = 10
        try:
            hits = self.server.memory.search(query, limit=limit, source=source)
        except RemoteMemoryStoreUnavailable as exc:
            # A machine configured with DOURMOUSE_MEMORY_REMOTE_URL asks
            # ANOTHER machine for its memory. When that machine is off or
            # off-network, this is a dependency being down, not this
            # server erroring -- 503 says so, and says it in a way a
            # human reading the UI can act on. Previously this fell into
            # the generic handler below and surfaced as a bare 500 with a
            # urllib traceback string, which told the user nothing about
            # what to actually do.
            self._send_json(
                {
                    "ok": False,
                    "error": str(exc),
                    "hint": (
                        "This machine is configured to keep its memory on another "
                        "machine (DOURMOUSE_MEMORY_REMOTE_URL in .env). Start "
                        "Dourmouse there, or unset that variable to use this "
                        "machine's own local memory store instead."
                    ),
                },
                status=503,
            )
            return
        except Exception as exc:  # noqa: BLE001 - honest, never a 500 the caller can't parse
            self._send_json({"ok": False, "error": str(exc)}, status=500)
            return
        self._send_json({"ok": True, "hits": hits})

    def _handle_memory_remote_remember(self) -> None:
        """POST /api/memory/remember — the write half of the remote RAG
        contract. Body: {"source", "title", "body"}. Same real
        MemoryStore.remember() this server already uses for its own
        remember/recall tools -- one real store, local calls and remote
        calls both land in it the same way."""
        if self.server.memory is None:
            self._send_json(
                {"ok": False, "error": "long-term memory is not configured on this machine"},
                status=409,
            )
            return
        body = self._read_json_body()
        try:
            result = self.server.memory.remember(
                source=str(body.get("source") or ""),
                title=str(body.get("title") or ""),
                body=str(body.get("body") or ""),
            )
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)
            return
        except RemoteMemoryStoreUnavailable as exc:
            # Same reasoning as the search half: a remote dependency being
            # down is a 503 with an actionable message, not this server
            # erroring with a urllib traceback the user cannot act on.
            self._send_json(
                {
                    "ok": False,
                    "error": str(exc),
                    "hint": (
                        "This machine is configured to keep its memory on another machine "
                        "(DOURMOUSE_MEMORY_REMOTE_URL in .env). Start Dourmouse "
                        "there, or unset that variable to use this machine's own "
                        "local memory store instead."
                    ),
                },
                status=503,
            )
            return
        except Exception as exc:  # noqa: BLE001
            self._send_json({"ok": False, "error": str(exc)}, status=500)
            return
        self._send_json({"ok": True, "result": result})

    def _handle_history_import(self) -> None:
        """v8.13: POST /api/history/import — pull Claude Code + Codex CLI
        session history into long-term memory (roadmap item 4).

        Synchronous, not backgrounded like /api/neuro/train: verified live
        against the user's real 81-session/116MB history, the whole import
        (both sources) completes in ~3s — well inside one HTTP request, and
        a synchronous result is simpler to show honestly than a poll loop
        for something this fast. Runs against ``self.server.memory`` (the
        SAME store the rest of Store & Learn uses), so an import shows up
        in /api/memory's count and in recall immediately, no restart.
        """
        if self.server.memory is None:
            self._send_json(
                {"ok": False, "error": "long-term memory is not configured "
                 "(DOURMOUSE_LEARN=0, or SQLite FTS5 unavailable on this build)"},
                status=409,
            )
            return
        from dourmouse.history_import import import_all_history

        try:
            result = import_all_history(self.server.memory)
        except RemoteMemoryStoreUnavailable as exc:
            # Importing history writes into the memory store, so with a
            # remote store configured and unreachable this is a downed
            # dependency (503), not this server failing (500).
            self._send_json(
                {
                    "ok": False,
                    "error": str(exc),
                    "hint": (
                        "This machine is configured to keep its memory on another "
                        "machine (DOURMOUSE_MEMORY_REMOTE_URL in .env). Start "
                        "Dourmouse there, or unset that variable to import into "
                        "this machine's own local memory store instead."
                    ),
                },
                status=503,
            )
            return
        except Exception as exc:  # honest failure surface (Rule 2.2)
            self._send_json({"ok": False, "error": str(exc)}, status=500)
            return
        # A source that exists but could not be read (a changed Codex schema, a locked database) is
        # surfaced, not left to look like "nothing to import".
        warnings = []
        codex_error = (result.get("codex") or {}).get("error")
        if codex_error:
            warnings.append(f"Codex: {codex_error}")
        self._send_json({"ok": True, **result, "warnings": warnings})

    def _handle_profile_status(self) -> None:
        """v8.14: GET /api/profile — honest status for the SETTINGS panel.

        ``exists`` gates the UI: the button only offers to generate once,
        matching the explicit "once, at setup" spec on
        dourmouse.personality_profile (never on a schedule, never
        silently regenerated).
        """
        from dourmouse.personality_profile import PROFILE_SOURCE, PROFILE_TITLE, has_profile

        if self.server.memory is None:
            self._send_json({"exists": False, "profile": None})
            return
        # Live bug this guard exists for: against a RemoteMemoryStore this
        # raised AttributeError ('object has no attribute get') and the
        # connection was dropped outright -- curl reported HTTP 000, not a
        # 500, so the failure did not even look like a failure. The store
        # interface itself is fixed in memory_store.py; this reports the
        # remaining honest cases (remote unreachable, or an operation the
        # remote API genuinely cannot serve) as real JSON instead of
        # taking the endpoint down.
        try:
            exists = has_profile(self.server.memory)
            profile = None
            if exists:
                fact = self.server.memory.get(PROFILE_SOURCE, PROFILE_TITLE)
                profile = fact["body"] if fact else None
        except Exception as exc:
            self._send_json({
                "exists": False,
                "profile": None,
                "error": f"{type(exc).__name__}: {exc}",
            })
            return
        self._send_json({"exists": exists, "profile": profile})

    def _handle_profile_generate(self) -> None:
        """v8.14: POST /api/profile/generate — the one-time working-style
        profile (roadmap: "should only be done once at the beginning of
        setup"). Synchronous: one LLM call, same real-time budget as any
        other chat turn this server already makes.
        """
        if self.server.memory is None:
            self._send_json(
                {"ok": False, "error": "long-term memory is not configured "
                 "(DOURMOUSE_LEARN=0, or SQLite FTS5 unavailable on this build)"},
                status=409,
            )
            return
        from dourmouse.personality_profile import generate_profile

        try:
            result = generate_profile(
                self.server.memory, client=self.server.client, config=self.server.config
            )
        except Exception as exc:  # honest failure surface (Rule 2.2)
            self._send_json({"ok": False, "error": str(exc)}, status=500)
            return
        self._send_json({"ok": True, **result})

    def _handle_neuro_train(self) -> None:
        """v5.6: POST /api/neuro/train — force a background retrain.

        Single-flight: if a trainer is already running it honestly reports
        that instead of queueing. Returns ok even when the retrain is
        async — the panel polls GET /api/neuro for the result.
        """
        from dourmouse.orch_net import retrain_now

        names = [s.name for s in self.server.registry.all_subagents()]
        if retrain_now(names):
            self._send_json({"ok": True, "training": True})
        else:
            self._send_json(
                {
                    "ok": False,
                    "error": "a retrain is already running, or DOURMOUSE_NET is off",
                },
                status=409,
            )

    def _handle_feedback(self) -> None:
        """v2.9: operator 👍/👎 rating of the last completed turn.

        Stored as a 'feedback' fact in the long-term store so recall surfaces
        it and the model learns what the operator liked. v5.6: the SAME
        rating is the neural orchestrator's reward signal (sample-weight
        reweight + background retrain). Honest errors: no store -> 409, bad
        rating -> 400, nothing fabricated.
        """
        body = self._read_json_body()
        rating = (body.get("rating") or "").strip()
        # v5.6: apply the rating to the neural store FIRST (independent of
        # the memory store — the NN learns even when recall is off). A
        # raising neural store must never break feedback.
        if rating in ("good", "bad"):
            try:
                from dourmouse.orch_net import apply_feedback as _neuro_feedback

                stem = Path(self.server.session.session_file).stem
                _neuro_feedback(stem, rating)
            except Exception:
                pass  # a raising neural store must never break feedback
        store = self.server.memory
        if store is None or not learn_enabled():
            self._send_json(
                {
                    "ok": False,
                    "error": (
                        "memory disabled (DOURMOUSE_LEARN=0 or no store) — "
                        "feedback not stored"
                    ),
                },
                status=409,
            )
            return
        try:
            msg = record_feedback(
                store, self.server.session.session_file, rating
            )
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)
            return
        if msg.startswith("ERROR"):
            # No completed turn to rate — honest failure, not ok=True noise.
            self._send_json({"ok": False, "error": msg}, status=404)
            return
        self._send_json({"ok": True, "message": msg})

    def _handle_repo_api(self) -> None:
        """v4.1 (P6+): GET /api/repo — Project Memory panel data.

        With ``?q=`` runs an FTS5 search scoped to repo facts; without it
        returns the honest status: fact count, last-scan meta (sidecar JSON),
        and the newest indexed facts. Memory disabled -> NOT CONFIGURED with
        the exact reason, never a fabricated zero.
        """
        from dourmouse.learn import learn_enabled
        from dourmouse.repo_index import (
            load_scan_meta,
            repo_facts,
            repo_search,
            repo_status,
        )

        store = self.server.memory
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        query = (qs.get("q") or [""])[0].strip()
        if store is None or not learn_enabled():
            self._send_json(
                {
                    "configured": False,
                    "error": (
                        "memory disabled (DOURMOUSE_LEARN=0 or no store) — "
                        "the repo index is NOT CONFIGURED"
                    ),
                }
            )
            return
        try:
            if query:
                self._send_json(
                    {
                        "configured": True,
                        "query": query,
                        "hits": repo_search(store, query, limit=10),
                    }
                )
                return
            status = repo_status(store)
            self._send_json(
                {
                    "configured": True,
                    "facts": status["facts"],
                    "last_scan": load_scan_meta(store),
                    "recent": repo_facts(store, limit=12),
                }
            )
        except Exception as exc:  # noqa: BLE001 -- honest 500, never crash the connection
            self._send_json({"configured": True, "error": str(exc)}, status=500)

    def _handle_vision_status(self) -> None:
        """world-monitor-expansion: GET /api/vision/status — an honest
        status roll-up for the Vision family: dourmouse/overlay.py,
        dourmouse/tray.py, dourmouse/wakeword.py, dourmouse/vision_bridge.py,
        dourmouse/proactive.py.

        The load-bearing honesty fact this endpoint must not paper over:
        THIS process (webui.py, what a browser talks to) does not itself
        start overlay.py, tray.py, or wakeword.py — they are standalone
        ``python -m dourmouse.<module>`` processes (or, for proactive.py
        only, wired into dourmouse.desktop's NATIVE launcher, not this one).
        So "is it actually running right now" is genuinely unobservable from
        a stateless HTTP request for three of the five, and each field below
        says exactly that instead of guessing. Two fields ARE real live
        reads: the kill-switch state (a shared on-disk file every module in
        this family reads) and the vision-bridge reachability (a real
        loopback HTTP probe, same one ui/index.html's browser poller makes).
        """
        from dourmouse.desktop import _import_webview
        from dourmouse.tray import _import_pystray
        from dourmouse.tray import load_state as _load_kill_switch_state
        from dourmouse.wakeword import (
            _capture_available,
            _inference_available,
            wakeword_enabled,
            wakeword_model,
            wakeword_threshold,
        )

        kill_switch = _load_kill_switch_state()

        def _require_inference() -> None:
            if not _inference_available():
                raise RuntimeError("openwakeword not installed")

        def _require_capture() -> None:
            if not _capture_available():
                raise RuntimeError("sounddevice not installed")

        # Kick off every dependency probe concurrently (each a no-op after
        # its first call, ever, in this process — see
        # _vision_dependency_start) and wait for at most ONE shared time
        # budget total, not one per probe — openwakeword's first import
        # alone can take several seconds in this sandbox, and four
        # sequential waits would make that four times worse.
        _vision_dependency_start("overlay_webview", _import_webview)
        _vision_dependency_start("tray_pystray", _import_pystray)
        _vision_dependency_start("wakeword_inference", _require_inference)
        _vision_dependency_start("wakeword_capture", _require_capture)
        _deadline = time.monotonic() + 1.2
        overlay_dependency_ok = _vision_dependency_status("overlay_webview", _deadline)
        tray_dependency_ok = _vision_dependency_status("tray_pystray", _deadline)
        inference_ok = _vision_dependency_status("wakeword_inference", _deadline)
        capture_ok = _vision_dependency_status("wakeword_capture", _deadline)

        def _tri(value: bool | None) -> Any:
            return value if value is not None else "checking — retry shortly"

        # overlay.py: no started-here wiring and no process registry
        # anywhere records whether `python -m dourmouse.overlay` is live —
        # honest "unknown", not a guess. The one thing we CAN check is
        # whether its one real dependency is installed.
        overlay = {
            "dependency_installed": _tri(overlay_dependency_ok),
            "running": "unknown",
            "note": (
                "always-on-top status window; not started by this web "
                "server or by the native desktop launcher — only runs when "
                "someone launches `.venv/bin/python -m dourmouse.overlay` "
                "in a live desktop session. Whether it's on screen right "
                "now cannot be determined from an HTTP request."
            ),
        }

        # tray.py: same shape as overlay — the kill-switch STATE it owns is
        # real (above); whether the tray icon PROCESS is alive is not
        # observable here.
        tray = {
            "dependency_installed": _tri(tray_dependency_ok),
            "running": "unknown",
            "kill_switch": {
                "mic_enabled": kill_switch.mic_enabled,
                "camera_enabled": kill_switch.camera_enabled,
                "updated_at": kill_switch.updated_at or None,
            },
            "note": (
                "the kill-switch state above is real — it's the same "
                "on-disk file every reader in this family shares. Whether "
                "the tray icon process itself is running (`.venv/bin/"
                "python -m dourmouse.tray`) is not observable from here."
            ),
        }

        # wakeword.py: same honest shape as wakeword.wakeword_status().
        # Nothing in this repo auto-starts a WakeWordListener, so
        # "listening" is unknown by the same logic as overlay/tray above.
        wakeword = {
            "enabled": wakeword_enabled(),
            "inference_engine": (
                "openwakeword" if inference_ok else "checking" if inference_ok is None
                else "not-configured"
            ),
            "capture_engine": (
                "sounddevice" if capture_ok else "checking" if capture_ok is None
                else "not-configured"
            ),
            "model": wakeword_model(),
            "threshold": wakeword_threshold(),
        }
        wakeword["listening"] = "unknown"
        wakeword["note"] = (
            "wake-word detection itself (openWakeWord ONNX inference on "
            "synthetic frames) is genuinely verified in this sandbox; the "
            "CONTINUOUS MICROPHONE CAPTURE loop is not — every sample "
            "sounddevice returned here was silence, the signature of a "
            "process never granted real macOS microphone (TCC) permission. "
            "Confirming a real spoken wake word fires needs a live desktop "
            "session with mic permission actually granted."
        )

        # vision_bridge.py: a REAL loopback probe, not a guess — the exact
        # request ui/index.html's browser-side poller makes.
        from dourmouse.vision_bridge import bridge_port

        port = bridge_port()
        vb_reachable = False
        vb_state: dict[str, Any] | None = None
        vb_error = None
        try:
            import urllib.error
            import urllib.request

            req_url = f"http://127.0.0.1:{port}/api/vision-state"
            with urllib.request.urlopen(req_url, timeout=0.5) as resp:  # noqa: S310 -- loopback only
                vb_state = json.loads(resp.read().decode("utf-8"))
                vb_reachable = True
        except (OSError, ValueError, urllib.error.URLError) as exc:
            vb_error = str(exc)
        vision_bridge = {
            "configured_port": port,
            "reachable": vb_reachable,
            "state": vb_state,
            "error": None if vb_reachable else (
                vb_error or "no vision bridge reachable on this port"
            ),
            "note": (
                "started by dourmouse/tray.py alongside its tray icon "
                "(TrayApp.run -> _start_vision_bridge), not by this web "
                "server. reachable=false most often just means tray.py "
                "isn't running right now, matching this bridge's own "
                "documented fail-open default."
            ),
        }

        # proactive.py: the allowlist itself is real and static; whether it
        # is actually WIRED to interrupt depends on running inside
        # dourmouse.desktop's native launcher (not this browser-facing
        # server) with its own SSE hub and env gate, both checkable here.
        from dourmouse.proactive import ALLOWED_ALERT_KINDS

        proactive_env_enabled = os.environ.get("DOURMOUSE_PROACTIVE_SURFACE", "1") != "0"
        events_hub = getattr(self.server, "events_broadcast", None)
        proactive = {
            "allowed_alert_kinds": list(ALLOWED_ALERT_KINDS),
            "env_enabled": proactive_env_enabled,
            "events_hub_present": events_hub is not None,
            "wired": "unknown — only true inside a live native desktop "
                     "session (dourmouse.desktop), never in this browser-"
                     "facing web server",
            "note": (
                "of the three allowed kinds, only \"system\" has a real "
                "add_alert(...) call site in this codebase today (the "
                "ATLAS-run-started handler); \"world\" and \"atlas\" are "
                "wired and ready but nothing currently produces them."
            ),
        }

        self._send_json(
            {
                "kill_switch": {
                    "mic_enabled": kill_switch.mic_enabled,
                    "camera_enabled": kill_switch.camera_enabled,
                    "updated_at": kill_switch.updated_at or None,
                },
                "overlay": overlay,
                "tray": tray,
                "wakeword": wakeword,
                "vision_bridge": vision_bridge,
                "proactive": proactive,
            }
        )

    def _handle_vision_kill_switch_post(self) -> None:
        """world-monitor-expansion: POST /api/vision/kill-switch.

        Body: ``{"action": "kill_all"}`` (both off, no confirmation — the
        exact same one-call semantics as tray.KillSwitch.kill_all(), which
        is what TrayApp's own "Kill camera + mic NOW" menu item calls) or
        ``{"action": "set_mic", "enabled": bool}`` / ``{"action":
        "set_camera", "enabled": bool}``.

        This calls dourmouse.tray.KillSwitch directly — the SAME class the
        native tray icon uses — so a flip from the browser writes the exact
        shared state file every module in this family reads, and is honored
        everywhere, whether or not the tray icon process happens to be
        running. Unknown/malformed actions are rejected 400, never silently
        ignored.
        """
        from dourmouse.tray import KillSwitch

        body = self._read_json_body()
        action = str(body.get("action") or "").strip()
        ks = KillSwitch()
        if action == "kill_all":
            state = ks.kill_all()
        elif action == "set_mic":
            state = ks.set_mic(bool(body.get("enabled")))
        elif action == "set_camera":
            state = ks.set_camera(bool(body.get("enabled")))
        else:
            self._send_json(
                {"ok": False, "error": "action must be one of: kill_all, set_mic, set_camera"},
                status=400,
            )
            return
        self._send_json(
            {
                "ok": True,
                "kill_switch": {
                    "mic_enabled": state.mic_enabled,
                    "camera_enabled": state.camera_enabled,
                    "updated_at": state.updated_at or None,
                },
            }
        )

    def _handle_voice_command_post(self) -> None:
        """world-monitor-expansion: POST /api/voice/command — the ONE real
        place dourmouse.voice_commands.parse_voice_command runs, so
        ui/workspace.html's browser JS never re-implements the grammar
        client-side. Body: {"text": "<utterance>"}. Deterministic parse,
        never an LLM call (Rule 2.8) — this endpoint only recognizes and
        structures the fixed 4-command grammar; it does not itself perform
        any action. {"ok": true, "recognized": false} (not a 400) when the
        text is real but doesn't match the grammar — the caller's own
        honest fallback (route it to the companion agent as ordinary chat)
        is a normal outcome, not an error."""
        from dourmouse.voice_commands import parse_voice_command

        body = self._read_json_body()
        text = str(body.get("text") or "")
        cmd = parse_voice_command(text)
        if cmd is None:
            self._send_json({"ok": True, "recognized": False})
            return
        self._send_json({"ok": True, "recognized": True, "command": cmd.to_dict()})

    def _handle_atlas_run(self) -> None:
        """v5.4: POST /api/atlas/run — start one managed ATLAS command.

        Body: {"command": "fx-daily" | "fx-refresh" | "fx-verify" |
        "fx-universe" | "health" | "version" | "fx-daily-no-refresh"}.
        Single-flight: a run already in progress is honestly refused (409),
        never queued. The command's real progress/result is polled via
        GET /api/atlas (last_run). Unknown commands are rejected 400.
        """
        from dourmouse.atlas.atlas_cli import atlas_run_manager

        body = self._read_json_body()
        command = (body.get("command") or "").strip()
        try:
            started = atlas_run_manager.launch(command)
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)
            return
        if not started:
            self._send_json(
                {
                    "ok": False,
                    "error": "an ATLAS command is already running (single-flight) — wait or poll /api/atlas",
                },
                status=409,
            )
            return
        # v5.14 Phase R0: a started ATLAS run is a SYSTEM alert in the
        # DOURMOUSE ALERTS inbox, fanned out live over the SSE hub.
        store = getattr(self.server, "state", None)
        if store is not None:
            try:
                store.add_alert(
                    kind="system",
                    title=f"ATLAS run started: {command}",
                    detail="managed run · progress via #/atlas",
                    link="#/atlas",
                )
                # owner '*' — a system alert, visible to everyone; the
                # broadcast marks it shared so every client refreshes.
                from dourmouse.state_store import SHARED_OWNER as _SHARED

                self._state_changed("alerts", owner=_SHARED)
            except Exception:  # noqa: BLE001 - an alert must never fail the run launch
                pass
        self._send_json({"ok": True, "command": command, "running": True})

    # -- v5.14 Phase R0: cross-device state (one store, SSE fan-out) ------ #

    def _state(self) -> Any:
        store = getattr(self.server, "state", None)
        if store is None:
            from dourmouse.state_store import StateStore

            store = StateStore()
        return store

    def _state_owner(self) -> str:
        """The data scope for THIS request (v5.17): the signed-in Google
        user's email, or the shared bucket when nobody is signed in. Every
        state read/write passes this so two signed-in people on one server
        never see each other's watchlist / alerts / prefs / workspace."""
        from dourmouse.state_store import SHARED_OWNER

        return self._session_user() or SHARED_OWNER

    def _state_changed(self, section: str, owner: str, **payload: Any) -> None:
        """Broadcast a state_change over the SSE hub so every connected
        device (desktop / phone / tablet) refreshes the affected section
        live — the cheapest reliable realtime there is (spec §9).

        v5.17: the broadcast carries the ACTING OWNER so clients can ignore
        other users' events (the metadata must not cross the wire to another
        signed-in person — reviewer-caught). The refetch itself is always
        scoped by each client's own session cookie."""
        hub = getattr(self.server, "events_broadcast", None)
        if hub is not None:
            hub.broadcast(
                {"type": "state_change", "section": section,
                 "owner": owner, **payload}
            )

    def _handle_state_watchlist(self) -> None:
        """POST /api/state/watchlist — body: {action: add|remove, symbol, name?}."""
        body = self._read_json_body()
        action = (body.get("action") or "").strip().lower()
        symbol = (body.get("symbol") or "").strip()
        owner = self._state_owner()
        store = self._state()
        removed = False
        try:
            if action == "add":
                store.add_watch(symbol, name=body.get("name") or "",
                                source=body.get("source") or "desktop",
                                owner=owner)
            elif action == "remove":
                removed = store.remove_watch(symbol, owner=owner)
            else:
                self._send_json(
                    {"ok": False, "error": f"unknown action {action!r} (add|remove)"},
                    status=400,
                )
                return
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)
            return
        self._state_changed("watchlist", owner=owner, symbol=symbol, action=action)
        self._send_json({"ok": True, "removed": removed,
                         "watchlist": store.watchlist(owner)})

    def _handle_state_alerts(self) -> None:
        """POST /api/state/alerts — actions: dismiss {id}, mute {kind},
        unmute {kind}, priority {id, priority}."""
        body = self._read_json_body()
        action = (body.get("action") or "").strip().lower()
        owner = self._state_owner()
        store = self._state()
        # Honest result (Rule 2.2): a dismiss/priority of an unknown id is
        # NOT silently reported as success — the caller sees the bool.
        # v5.17: dismissing/reprioritizing ANOTHER user's alert is refused
        # (ownership-guarded UPDATE in the store).
        changed = True
        try:
            if action == "dismiss":
                changed = store.dismiss_alert(int(body.get("id") or 0), owner=owner)
            elif action == "mute":
                store.mute(body.get("kind") or "", owner=owner)
            elif action == "unmute":
                store.unmute(body.get("kind") or "", owner=owner)
            elif action == "priority":
                changed = store.set_priority(int(body.get("id") or 0),
                                             int(body.get("priority") or 0),
                                             owner=owner)
            else:
                self._send_json(
                    {"ok": False,
                     "error": f"unknown action {action!r} (dismiss|mute|unmute|priority)"},
                    status=400,
                )
                return
        except (ValueError, TypeError) as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)
            return
        self._state_changed("alerts", owner=owner, action=action)
        self._send_json({"ok": changed, "alerts": store.alerts(owner),
                         "muted": store.muted_sources(owner)})

    def _handle_state_prefs(self) -> None:
        """POST /api/state/prefs — body: {key, value} (last-write-wins),
        scoped to the request's owner (v5.17)."""
        body = self._read_json_body()
        owner = self._state_owner()
        store = self._state()
        try:
            store.set_pref(body.get("key") or "", body.get("value"), owner=owner)
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)
            return
        self._state_changed("prefs", owner=owner, key=body.get("key") or "")
        self._send_json({"ok": True, "prefs": store.prefs(owner)})

    def _handle_state_workspace(self) -> None:
        """POST /api/state/workspace — body: {device, workspace}: where THIS
        device left off, for the optional resume banner (spec §8), scoped to
        the request's owner (v5.17 — resume is personal, not cross-user)."""
        body = self._read_json_body()
        owner = self._state_owner()
        store = self._state()
        try:
            record = store.set_workspace(body.get("device") or "",
                                         body.get("workspace") or "",
                                         owner=owner)
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)
            return
        self._state_changed("workspace", owner=owner, device=record["device"])
        self._send_json({"ok": True, "workspaces": store.workspaces(owner)})

    def _build_palette(self) -> dict[str, Any]:
        """The command-centre index (spec §16): every destination, every
        agent, and the common commands — one source for ⌘K and the mobile ⚡
        sheet. Deterministic; never fabricated (Rule 2.8)."""
        destinations = [
            {"id": "home", "label": "Home", "href": "#/"},
            {"id": "atlas", "label": "Open ATLAS", "href": "#/atlas"},
            {"id": "world", "label": "Open World Monitor", "href": "#/world"},
            {"id": "portfolio", "label": "Show portfolio", "href": "#/portfolio"},
            {"id": "markets", "label": "Open Markets", "href": "#/markets"},
            {"id": "intelligence", "label": "Open Intelligence", "href": "#/intelligence"},
            {"id": "alerts", "label": "Show my alerts", "href": "#/alerts"},
            {"id": "settings", "label": "Open Settings", "href": "#/settings"},
        ]
        agents = []
        try:
            for name in sorted(self.server.registry.subagent_names):
                agents.append({"name": name, "label": f"Find agent: {name}",
                               "href": f"/agent/{name}"})
        except Exception:  # noqa: BLE001 - a broken roster never kills the palette
            agents = []
        commands = [
            {"id": "fx-daily", "label": "Run fx-daily", "action": "run-fx-daily"},
            {"id": "fx-refresh", "label": "Run fx-refresh", "action": "run-fx-refresh"},
        ]
        return {"destinations": destinations, "agents": agents,
                "commands": commands}

    def _handle_deeplink_post(self) -> None:
        """v5.20: POST /api/deeplink — body {to: <target>}. Same allow-list
        gate as the GET route, but instead of a 302 it broadcasts a
        validated ``navigate`` SSE event over the hub so EVERY open window
        (the desktop shell's webview, a phone on /mobile, another browser
        tab) routes to the workspace live — the already-running-app path for
        ``dourmouse://`` deep links. Only allow-list hrefs are ever
        broadcast; a hostile ``to`` is a plain 400, never executed.
        """
        from dourmouse.deeplink import parse_deeplink

        body = self._read_json_body()
        parsed_target = parse_deeplink((body.get("to") or "").strip())
        if not parsed_target["ok"]:
            self._send_json({"ok": False, "error": parsed_target["reason"]},
                            status=400)
            return
        self._state_changed_navigate(parsed_target["href"])
        self._send_json({"ok": True, "href": parsed_target["href"]})

    def _state_changed_navigate(self, href: str) -> None:
        """Broadcast a validated navigation to every connected window. The
        href comes from the allow-list parser, so only [A-Za-z0-9_/-#] ever
        reaches the clients' location.hash (never executed)."""
        hub = getattr(self.server, "events_broadcast", None)
        if hub is not None:
            hub.broadcast({"type": "navigate", "href": href})

    def _handle_deeplink(self, parsed) -> None:
        """v5.19: GET /api/deeplink?to=<target>[&format=json] — allow-listed
        navigation. ``to`` accepts ``dourmouse://atlas/research/example``,
        ``atlas``, or ``atlas/research``. The parser drops anything off the
        allow-list with an honest reason (never executed — no shell, no
        paths, no arbitrary URLs). Returns a 302 to the validated SPA hash
        route so a browser or webview click lands in the workspace;
        ``format=json`` returns the parsed target for programmatic clients
        (the desktop shell uses it to drive its own router).
        """
        from dourmouse.deeplink import parse_deeplink

        qs = urllib.parse.parse_qs(parsed.query)
        target = (qs.get("to") or [""])[0].strip()
        parsed_target = parse_deeplink(target)
        if not parsed_target["ok"]:
            self._send_json(
                {"ok": False, "error": parsed_target["reason"]}, status=400
            )
            return
        if (qs.get("format") or [""])[0].strip() == "json":
            self._send_json({"ok": True, **parsed_target})
            return
        # Location MUST resolve to the SPA root, not back onto /api/deeplink
        # (a fragment-only Location resolves against the REQUEST uri and would
        # loop forever). v8.7: this targets "/index.html" EXPLICITLY rather
        # than "/" — the hash router that handles #/atlas, #/world, etc lives
        # only in the HUD, and "/" now serves the console (no hash routing),
        # so a bare "/" would silently drop every deeplink on the home screen.
        self.send_response(302)
        self.send_header("Location", "/index.html" + parsed_target["href"])
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _handle_repo_scan(self) -> None:
        """v4.1 (P6+): POST /api/repo/scan — idempotent re-index of ATLAS.

        Runs the same deterministic scan_repo as the atlas_repo_scan tool
        against ATLAS_REPO_PATH, persists the summary to the sidecar meta,
        and returns it. Honest errors: memory off -> 409, unset/invalid repo
        path -> NOT CONFIGURED, scan failure -> 500 with the real reason.
        """
        from dourmouse.atlas.atlas_ops import AtlasNotConfiguredError, get_atlas_repo_path
        from dourmouse.learn import learn_enabled
        from dourmouse.repo_index import save_scan_meta, scan_repo

        store = self.server.memory
        if store is None or not learn_enabled():
            self._send_json(
                {
                    "ok": False,
                    "error": (
                        "memory disabled (DOURMOUSE_LEARN=0 or no store) — "
                        "the repo index is NOT CONFIGURED"
                    ),
                },
                status=409,
            )
            return
        try:
            root = get_atlas_repo_path()
        except AtlasNotConfiguredError as exc:
            self._send_json(
                {"ok": False, "error": f"NOT CONFIGURED — {exc}"}, status=409
            )
            return
        try:
            stats = scan_repo(store, root)
            save_scan_meta(store, stats, root)
        except Exception as exc:  # noqa: BLE001 -- honest 500, never crash the connection
            self._send_json({"ok": False, "error": str(exc)}, status=500)
            return
        self._send_json({"ok": True, "root": str(root), "stats": stats})

    def _handle_messages_api(self) -> None:
        """v3.0/3.2: inter-agent bus traffic for the COMMS panels.

        Real messages from the bus (Rule 2.1 — the bodies are whatever the
        agents actually posted), newest first, plus per-agent unread counts
        so the UI can badge inboxes.

        v3.2 optional ``?since=msg-<N>``: return ONLY messages newer than
        that id so the map can poll cheaply and animate each new message as
        it arrives (a pulse on the neural graph). Unread counts are ALWAYS
        absolute — computed from the whole bus, never the filtered window.
        """
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        limit_raw = (qs.get("limit") or ["30"])[0]
        try:
            limit = max(1, min(int(limit_raw), 200))
        except ValueError:
            limit = 30
        since_num = 0
        since_raw = (qs.get("since") or [""])[0].strip()
        m = re.match(r"^(?:msg-)?(\d+)$", since_raw)
        if m:
            since_num = int(m.group(1))
        bus = getattr(self.server, "bus", None) or get_message_bus()
        messages = []
        for msg in bus.snapshot(limit):
            mid = re.match(r"^msg-(\d+)$", str(msg.get("id", "")))
            if mid and int(mid.group(1)) > since_num:
                messages.append(msg)
        unread = {}
        for sub in self.server.registry.all_subagents():
            try:
                unread[sub.name] = bus.unread_count(sub.name)
            except Exception:
                unread[sub.name] = 0
        self._send_json(
            {
                "messages": messages,
                "unread": unread,
                "count": bus.count(),
            }
        )

    def _handle_messages_post(self) -> None:
        """Let the human post into the agent-to-agent bus directly — the
        real "optionally join" half of the human-viewable agent chat
        surface (the GET side, /api/messages, already existed and already
        renders on map.html/index.html; this is the missing write path).
        ``from`` defaults to "human" — the one identity no real subagent
        ever uses (checked: no roster name is literally "human") — so a
        person's own messages are never confused with an agent's."""
        body = self._read_json_body()
        to_agent = str(body.get("to") or BROADCAST).strip()[:80] or BROADCAST
        text = str(body.get("body") or "").strip()
        if not text:
            self._send_json({"ok": False, "detail": "body must be non-empty"})
            return
        subject = str(body.get("subject") or "").strip()[:200]
        bus = getattr(self.server, "bus", None) or get_message_bus()
        message = bus.post("human", to_agent, subject, text)
        self._send_json({"ok": True, "message": message})

    def _handle_role(self) -> None:
        """Phase A3: switch THIS conversation's RBAC role (audited).

        Elevation gate: a conversation may never switch to a role MORE
        permissive than the app-level DOURMOUSE_ROLE. A readonly deployment
        cannot self-elevate to operator through the UI — the app role is the
        ceiling (defense in depth on top of RbacPolicy enforcement)."""
        body = self._read_json_body()
        role = (body.get("role") or "").strip()
        if not role:
            self._send_json({"error": "role is required"}, status=400)
            return
        # Validate the name first so a garbage role gets a 400, not a 403.
        try:
            RbacPolicy(role)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=400)
            return
        app_role = getattr(self.server, "app_role", "operator")
        if app_role != "operator" and role != "readonly":
            self._send_json(
                {
                    "error": (
                        f"REFUSED: role {role!r} would exceed the app-level "
                        f"role {app_role!r}. Nothing was changed."
                    )
                },
                status=403,
            )
            return
        # Serialize with chat so a role never changes mid-turn.
        with self.server.session_lock:
            snapshot = self.server.session.set_role(role)
        self._send_json({"ok": True, "rbac": snapshot})


def run_server(
    registry: DispatchRegistry,
    *,
    host: str = "127.0.0.1",
    port: int = _DEFAULT_PORT,
    client: Any | None = None,
    config: NvidiaConfig | None = None,
    live_polling: bool = False,
    memory: MemoryStore | None = None,
    bus: MessageBus | None = None,
    reporting: bool = False,
    neuro: bool = False,
    artifacts=None,
    freebuff_events: bool = False,
    news_stream: bool = False,
    news_stream_poll_interval: float | None = None,
    state=None,
    auth=None,
    session_file: Path | str | None = None,
    browser_pane_requests: Any | None = None,
    office_log: Any | None = None,
    owner_secret: str | None = None,
) -> ThreadingHTTPServer:
    """Start the UI server. Returns the running ThreadingHTTPServer.

    ``owner_secret`` (phase H, A5): when given (32 to 256 URL-safe
    characters), owner-only routes need it as the ``dourmouse_owner`` cookie
    or the ``X-Dourmouse-Owner`` header. When None, the launcher may hand one
    over on standard input (``DOURMOUSE_OWNER_GATE=stdin``); otherwise the
    gate stays off. See ``_configure_owner_gate``.

    ``session_file`` (v8.31): which on-disk session ledger the server's
    live ``ChatSession`` writes to and resumes from. None (default,
    unchanged) mints a fresh ``session_<timestamp>.jsonl`` every call, same
    as before this parameter existed — every existing caller (desktop.py,
    the test suite) is unaffected. A caller that wants a conversation to
    survive a process RESTART, not just a browser reload, passes the same
    path back in (e.g. the most recent ``workspace/sessions/*.jsonl``);
    ChatSession.__init__ already knows how to resume one (``_load_state``)
    — this just gives run_server a way to hand it one.

    ``live_polling`` (v2.8): when True (and DOURMOUSE_LIVE is not disabled),
    an always-on LiveRuntime is started against the server's own tracker,
    so the preloaded news/markets/mail/tasks agents poll their real feeds
    continuously and their windows show live activity without any prompt.
    Tests keep it False (default) so the suite never touches the network.

    ``memory`` (v2.9): the long-term store for the Store & Learn loop. None
    (default) means NO learning — hermetic tests never touch a real store.
    The real serving paths (serve_forever, desktop.launch) explicitly open
    the default store and pass it in.

    ``bus`` (v3.0): the inter-agent message bus. None uses the process
    singleton so tools/live-runtime/UI share one channel; tests pass a fresh
    bus. When ``memory`` is set, bus posts are mirrored to the store.

    ``reporting`` (v4.0): when True (and DOURMOUSE_REPORT is not disabled), a
    DailyReporter thread posts the morning briefing to the bus + tracker at
    DOURMOUSE_REPORT_TIME (default 08:30). Tests keep it False (default).

    ``freebuff_events`` (v5.9): when True, a background watcher consumes the
    Freebuff app's /api/events SSE stream and broadcasts live thread
    activity (turn started/finished, created, status change) to every HUD
    connected via GET /api/events. Tests keep it False (default) so the
    suite never touches the Freebuff app.

    ``news_stream`` (v13): when True, a background NewsStreamWatcher polls
    real disaster/conflict/news feeds (dourmouse.news_stream, reusing
    world_pulse.py's own already-proven fetchers) on a fixed interval and
    broadcasts every new item to the same GET /api/events hub — the
    backend half of "our own customizable news mile app within Dourmouse
    that updates without us having to prompt" (verbatim from the task that
    motivated this). Tests keep it False (default) so the suite never
    touches the network.
    """

    def _list_sessions() -> dict[str, Any]:
        import os

        raw = os.environ.get("DOURMOUSE_WORKSPACE")
        root = Path(raw).expanduser() if raw else _PROJECT_ROOT / "workspace"
        sessions_dir = root / "sessions"
        if not sessions_dir.is_dir():
            return {"sessions": []}
        files = sorted(sessions_dir.glob("*.jsonl"), reverse=True)[:20]
        return {
            "sessions": [
                {
                    "name": f.name,
                    "path": str(f),
                    "size": f.stat().st_size,
                }
                for f in files
            ]
        }

    def _list_recent_sessions() -> dict[str, Any]:
        """Recent sessions with one-line summaries (v2.0 Phase 2.3).

        Surfaces REAL data already on disk (workspace/sessions/*.jsonl): the
        first user message + last assistant final_text per session, so the
        dashboard shows "what was I doing" instead of a blank console. Each
        record in the JSONL is one turn; the first record's ``user`` and the
        last record's ``final_text`` give the one-line summary.
        """
        import os

        raw = os.environ.get("DOURMOUSE_WORKSPACE")
        root = Path(raw).expanduser() if raw else _PROJECT_ROOT / "workspace"
        sessions_dir = root / "sessions"
        if not sessions_dir.is_dir():
            return {"sessions": []}
        files = sorted(sessions_dir.glob("*.jsonl"), reverse=True)[:10]
        out = []
        for f in files:
            first_user = ""
            last_answer = ""
            try:
                for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
                    if not line.strip():
                        continue
                    rec = json.loads(line)
                    if not first_user:
                        first_user = (rec.get("user") or "").strip()
                    if rec.get("final_text"):
                        last_answer = (rec.get("final_text") or "").strip()
            except (json.JSONDecodeError, OSError):
                continue
            out.append(
                {
                    "name": f.name,
                    "first_user": first_user[:140],
                    "last_answer": last_answer[:140],
                    "turns": f.stat().st_size and sum(
                        1 for ln in f.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()
                    ),
                }
            )
        return {"sessions": out}

    _SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")

    def _get_session_transcript(session_id: str | None) -> dict[str, Any]:
        """Full turn-by-turn transcript for one session (reload survival).

        ``session_id`` None means "whichever session this server process is
        currently running" — ``server.session`` is the live ``ChatSession``,
        already durably appending one hash-chained record per turn to
        ``session_file`` (chat.py's ``_persist``, unchanged). A page reload
        keeps the same server process (same footer SESSION id, confirmed
        live), so the live object's own ``session_file`` IS the reload
        target — no directory scan, no guessing which file is "current".

        A concrete ``session_id`` is any past session's file stem (exactly
        what /api/sessions already lists as ``name`` minus ``.jsonl``),
        read the same way, for a future "reopen an old thread" UI.

        Reuses the existing ledger format wholesale (no new storage, no
        second persistence path) — each returned "turn" is one JSONL record
        as chat.py already writes it: ``user`` text, ``final_text`` reply,
        and the raw ``transcript`` of tool_use/tool_result/assistant_text
        events from that turn, which is exactly what the console's own
        addYou()/addReply()/act() already know how to render live.
        """
        import os

        if session_id is None:
            target = Path(server.session.session_file)
        else:
            if not _SESSION_ID_RE.match(session_id):
                return {"ok": False, "error": "invalid session id"}
            raw = os.environ.get("DOURMOUSE_WORKSPACE")
            root = Path(raw).expanduser() if raw else _PROJECT_ROOT / "workspace"
            sessions_dir = (root / "sessions").resolve()
            candidate = (sessions_dir / f"{session_id}.jsonl").resolve()
            # Defense in depth beyond the regex above: the resolved path
            # must stay inside sessions_dir (session_id is untrusted
            # request input reaching straight into a filesystem path).
            if sessions_dir != candidate.parent:
                return {"ok": False, "error": "invalid session id"}
            target = candidate
        if not target.is_file():
            return {"ok": False, "error": "session not found", "id": target.stem}
        turns: list[dict[str, Any]] = []
        try:
            for line in target.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                rec = json.loads(line)
                turns.append(
                    {
                        "turn": rec.get("turn"),
                        "timestamp": rec.get("timestamp"),
                        "elapsed_ms": rec.get("elapsed_ms"),
                        "user": rec.get("user", ""),
                        # v13: the raw, unwrapped text the user actually typed
                        # (rec.get("user") is what the MODEL saw — for a
                        # focus_agent turn that's the internal "[ROUTING
                        # DIRECTIVE] ..." wrapper, which used to leak straight
                        # into the restored transcript). Older records predate
                        # this field entirely; fall back to "user" so they
                        # still restore exactly as before.
                        "display_text": rec.get("display_text") or rec.get("user", ""),
                        # v13: which console screen this turn belongs to, so
                        # restore can put it back on its own thread instead of
                        # flattening every screen onto HOME. Older records
                        # predate this too; default HOME matches their only
                        # actual behavior before per-screen restore existed.
                        "screen": rec.get("screen") or "HOME",
                        "final_text": rec.get("final_text", ""),
                        "transcript": rec.get("transcript", []),
                        "interventions": rec.get("interventions", []),
                    }
                )
        except (json.JSONDecodeError, OSError) as exc:
            return {"ok": False, "error": f"could not read session: {exc}", "id": target.stem}
        return {"ok": True, "id": target.stem, "turns": turns}

    # Validate configuration BEFORE any side effect: an invalid DOURMOUSE_ROLE
    # must fail loudly before a socket is ever bound (institutional: no
    # partially-initialized service).
    rbac = _load_role()

    # v4.0: resolve the access token ONCE at serve time (never per request —
    # deterministic, Rule 2.8). The desktop app on loopback stays exempt.
    from dourmouse.config import access_token

    access = access_token()
    if access and host not in ("127.0.0.1", "localhost", "::1"):
        print(
            f"DOURMOUSE: binding to {host} with DOURMOUSE_ACCESS_TOKEN set — "
            "remote clients must present the token (Bearer or cookie)."
        )
    elif not access and host not in ("127.0.0.1", "localhost", "::1"):
        # v5.32: REFUSE to bind instead of warning. An empty token makes
        # _authorized() return True for every request, so a network-bound
        # server with no token hands the full agent surface — Gmail, the
        # filesystem, run_command — to anyone who can reach the port. The old
        # behaviour printed this warning and started anyway, which means the
        # one deployment that most needs the token (a LAN server) was the one
        # where a scrolled-past log line was the only defence.
        #
        # The escape hatch is deliberately explicit and ugly: no operator sets
        # it by accident, and it appears in `ps`/task manager for anyone
        # auditing the box.
        if os.environ.get(
            "DOURMOUSE_ALLOW_INSECURE_BIND", ""
        ).strip().lower() not in ("1", "true", "yes", "on"):
            raise RuntimeError(
                f"refusing to bind to {host} without DOURMOUSE_ACCESS_TOKEN: "
                "every route would be open to anyone who can reach this port "
                "(mail, files, shell). Set DOURMOUSE_ACCESS_TOKEN to a long "
                "random value, or bind to 127.0.0.1 for local-only use. "
                "To override anyway (NOT recommended, e.g. an isolated test "
                "network), set DOURMOUSE_ALLOW_INSECURE_BIND=1."
            )
        print(
            f"WARNING: binding to {host} with NO DOURMOUSE_ACCESS_TOKEN and "
            "DOURMOUSE_ALLOW_INSECURE_BIND=1 — every route on this port is "
            "unauthenticated. Anyone who can reach it can drive mail, files "
            "and shell."
        )

    server = DourmouseHTTPServer((host, port), _Handler)
    # Fixed app-level role: the ceiling every conversation-level switch is
    # measured against (see _handle_role elevation gate).
    server.app_role = rbac.role
    server.access_token = access  # v4.0: auth gate (empty = loopback-only)
    server.preview_token = secrets.token_urlsafe(24)  # finding #135: see _cors_allowed
    _configure_owner_gate(server, owner_secret)  # phase H, A5
    server.registry = registry
    server.client = client
    server.config = config
    # v4.0: expose the resolved backend label so the UI can show which brain
    # is live (ollama/nvidia/default) without re-resolving per request.
    server.backend_label = _backend_label(config)
    server.tracker = ActivityTracker(registry)
    server.attention = AttentionQueue()
    # v13.5 (Vision OS checklist item 6, contextual chimes): wired here
    # rather than at JobTracker's own default so it stays testable/
    # injectable (test_dispatch.py's JobTracker tests construct their own
    # instances with no chime_fn at all) and so a broken chimes.py import
    # can never take down server startup (try/except, same discipline as
    # every other optional-feature wiring in this function — see the
    # hands_free block above).
    try:
        from dourmouse.chimes import announce_job_result

        server.jobs = JobTracker(chime_fn=announce_job_result)
    except Exception:
        server.jobs = JobTracker()
    server.memory = memory  # v2.9: long-term store for the learning loop
    # v3.0: the inter-agent message bus. Defaults to the process singleton so
    # the messenger tools, the live runtime, and the UI share ONE channel;
    # tests pass an explicit fresh bus for isolation. When a memory store is
    # attached, posted messages are mirrored into long-term memory (source
    # "bus") so the system LEARNS from inter-agent traffic too.
    server.bus = bus if bus is not None else get_message_bus()
    if memory is not None:
        def _mirror_to_memory(msg: dict) -> None:
            try:
                memory.remember(
                    source="bus",
                    title=f"{msg.get('from', '?')}->{msg.get('to', '*')} {msg.get('subject', '')[:120]}",
                    body=msg.get("body", "")[:1200],
                )
            except Exception:
                pass  # a broken memory mirror never breaks the bus

        server.bus.on_post(_mirror_to_memory)

    # Finding #066: a real, persistent, workspace-relative log of message_bus
    # traffic and delegate_parallel fan-out lifecycle events -- closes the
    # "message_bus dies on restart" gap. Defaults to the process-wide
    # default_db() like every other real store here; tests pass an isolated
    # instance the same way they already do for bus/state.
    if office_log is None:
        from dourmouse.db_recovery import open_with_recovery
        from dourmouse.office_logger import OfficeLogger
        from dourmouse.office_logger import default_db as _office_db

        # Finding #140: history must never stop the app from starting.
        office_log = open_with_recovery(OfficeLogger, _office_db(), "office log")
    server.office_log = office_log
    server.bus.on_post(server.office_log.log_message)
    # R6 (finding #128): every research-graph change lands in the append-only
    # event log. The observer list is process-wide, so a newer server replaces
    # an older one's observer instead of stacking beside it.
    from dourmouse.research_graph import store as _graph_store

    def _graph_event(event: dict[str, Any]) -> None:
        office_log.append_event(event["kind"], event["type"], event["id"], event["by"], event)

    setattr(_graph_event, "_dourmouse_server_observer", True)  # noqa: B010 -- marker read just below
    _graph_store._observers[:] = [o for o in _graph_store._observers
                                  if not getattr(o, "_dourmouse_server_observer", False)]
    _graph_store.add_observer(_graph_event)
    # R7 (finding #133): every proposed tool call and what the runtime did
    # with it (denied / declined / executed / failed) goes to the same log.
    from dourmouse import execution_policy as _execution_policy

    _execution_policy.set_action_sink(office_log.append_event)

    def _notify_direct_message(msg: dict) -> None:
        """Finding #065 (notification gap): message_bus had no proactive
        surface -- a direct message sat until something explicitly called
        read_agent_inbox. Real signal only (honesty-gating, same principle
        as the reference office project's work-claim gate): a DIRECT
        message is a deliberate one-to-one handoff an agent chose to send,
        so it becomes a real DOURMOUSE alert (SSE-broadcast live, same path
        ATLAS run-started alerts use, which is what the desktop app's
        DesktopNotifier already watches). A BROADCAST is routine data-plane
        traffic (e.g. news's live feed) and is never surfaced as if it were
        urgent.
        """
        if msg.get("to") == BROADCAST:
            return
        store = getattr(server, "state", None)
        if store is None:
            return
        try:
            from dourmouse.state_store import SHARED_OWNER

            store.add_alert(
                kind="agent",
                title=f"{msg.get('from', '?')} -> {msg.get('to', '?')}: "
                      f"{msg.get('subject', '') or '(no subject)'}",
                detail=msg.get("body", ""),
                link="#/office",
                owner=SHARED_OWNER,
            )
            hub = getattr(server, "events_broadcast", None)
            if hub is not None:
                hub.broadcast({"type": "state_change", "section": "alerts", "owner": SHARED_OWNER})
        except Exception:
            pass  # an observer must never break the bus (see on_post)

    server.bus.on_post(_notify_direct_message)
    server.list_sessions = _list_sessions
    server.list_recent_sessions = _list_recent_sessions
    server.get_session_transcript = _get_session_transcript
    # v5.8: the artifact renderer store. Defaults to the process singleton
    # (tools publish into the same store the HUD reads); tests pass a fresh
    # one for isolation, exactly like bus/memory.
    if artifacts is None:
        from dourmouse.artifacts import default_store

        artifacts = default_store()
    server.artifacts = artifacts
    # v5.14 Phase R0: the cross-device state store (watchlists, alerts,
    # prefs, recent activity, per-device last workspace). The server is the
    # single source of truth — every device reads and writes this one store.
    # Tests pass a fresh store (in-memory) for isolation, like bus/artifacts.
    if state is None:
        from dourmouse.state_store import default_store as default_state_store

        state = default_state_store()
    server.state = state
    # v5.15: Google OAuth login — per-user identity + sessions. Tests pass a
    # fresh in-memory AuthStore; the serving path persists under workspace/auth.
    if auth is None:
        from dourmouse.google_auth import default_auth_store

        auth = default_auth_store()
    server.auth = auth
    # v5.15: bind the store so the agent tools resolve per-user tokens from
    # the REAL mounted store (not a throwaway).
    from dourmouse.google_auth import bind_auth_store

    bind_auth_store(auth)
    server.oauth_pending: dict[str, dict[str, Any]] = {}
    server.oauth_lock = threading.Lock()
    # v5.22.11: system-browser sign-in bridge. Google refuses sign-in inside
    # embedded WebKit webviews ("this browser or app may not be secure"), so
    # the desktop app opens the consent page in the user's REAL browser; the
    # completed session is parked here under a single-use claim code and the
    # app adopts it via GET /api/auth/claim. Same TTL discipline as
    # oauth_pending (pruned together).
    server.claim_pending: dict[str, dict[str, Any]] = {}
    server.claim_lock = threading.Lock()
    server.confirm_resolver = None  # set per-chat via gate resolver closure
    server.session = ChatSession(
        registry,
        session_file=Path(session_file) if session_file is not None else None,
        client=client,
        config=config,
        job_tracker=server.jobs,
        rbac=rbac,
        memory=memory,
    )
    server.session_lock = threading.Lock()
    server.gate = WebConfirmationGate(lambda _e: None)  # shared; emit swapped per request
    # backlog #7 (per-tab agents): additive per-tab state, lazily populated
    # by _session_gate_lock_for_tab. Every existing caller (no tab_id sent)
    # is completely untouched — these dicts simply stay empty for them.
    server.sessions_by_tab: dict[str, ChatSession] = {}
    server.gates_by_tab: dict[str, WebConfirmationGate] = {}
    server.locks_by_tab: dict[str, threading.Lock] = {}
    server.confirm_resolvers_by_tab: dict[str, Any] = {}
    server.tab_state_lock = threading.Lock()
    server.daemon_threads = True
    # v2.8: always-on live agent loops (news/markets/mail/tasks/rnd). The
    # runtime emits into the SAME tracker the agent windows poll, so live
    # activity is visible immediately. Env-gated: DOURMOUSE_LIVE=0 disables.
    server.live_runtime: LiveRuntime | None = None
    if live_polling and live_enabled():
        server.live_runtime = LiveRuntime(registry, server.tracker, bus=server.bus)
        server.live_runtime.start()
    # v5.x: user-defined recurring workflows ("do this every Monday"). The
    # runner executes workspace/schedules.jsonl entries when they come due.
    from dourmouse.schedules import SchedulerRunner

    server.scheduler_runner: SchedulerRunner | None = None
    if live_polling and live_enabled():
        server.scheduler_runner = SchedulerRunner(registry, server.tracker, bus=server.bus)
        server.scheduler_runner.start()
    # world-monitor-expansion (UX pass item 5): warm server-side caches for
    # COMMS (Gmail inbox listing) and WORLD (world_pulse), started at BOOT
    # rather than lazily on first screen visit, so both feel instant by the
    # time a user opens the console. Gated on BOTH ``reporting`` (the flag
    # start_health_warmer() and the other real-serving-path-only threads
    # use, just below) AND live_polling/live_enabled() (the same gate
    # LiveRuntime/SchedulerRunner use just above) — neither alone is
    # narrow enough: test_live_runtime.py calls run_server(live_polling=
    # True) with reporting at its False default (live_polling alone would
    # have opened a REAL IMAP connection / hit live world_pulse sources in
    # that test — caught live: it left a real warmer thread running that
    # then starved a later test of its OWN, monkeypatched thread because
    # start_*_warmer() is idempotent), and test_reporter_wired_via_
    # run_server calls run_server(reporting=True) with live_polling at its
    # False default (reporting alone would have opened them there). Only
    # the real serving path (serve_forever) sets both True by default.
    if reporting and live_polling and live_enabled():
        start_world_pulse_warmer()
        start_gmail_inbox_warmer()
        # v13.6: same real-network-in-a-background-thread gate as the two
        # warmers above, for the same reason — GDELT ingestion opens real
        # sockets to data.gdeltproject.org and must never do so from a
        # test's default run_server() call.
        from dourmouse.gdelt_graph import start_gdelt_graph_poller

        start_gdelt_graph_poller()
    # v4.0: proactive daily briefing (automation engine). Env-gated by
    # DOURMOUSE_REPORT (default on); tests opt out via reporting=False.
    from dourmouse.report import DailyReporter

    # v5.6: neural orchestrator — the real serving path bootstraps the net
    # from session history in the background (never blocks startup). Tests
    # keep neuro=False so the suite stays hermetic.
    server.neuro = neuro
    # v5.9: Freebuff live-activity fan-out. The hub is ALWAYS present (so
    # GET /api/events works everywhere); the watcher that feeds it only runs
    # when freebuff_events=True — tests keep it off so nothing touches the
    # Freebuff app. The watcher emits into the hub, the hub pushes to every
    # connected HUD stream.
    events_hub = _SSEBroadcast()
    server.events_broadcast = events_hub
    # Plan 1.8: items raised by runtimes (jobs, the confirmation gate) reach every open window through this hub.
    from dourmouse import attention as _attention

    _attention.get_attention_store().bind_hub(events_hub)
    # COMMAND CENTER (#186): see _LIVE_EVENTS_HUB's own module-level comment.
    global _LIVE_EVENTS_HUB
    _LIVE_EVENTS_HUB = events_hub
    # F2: the shell's "Model is driving" strip follows the app_driver indicator on this hub.
    from dourmouse.os_api import apps as _apps_api

    _apps_api.bind_indicator_hub(events_hub)
    # v13.6: real push for the agent-swarm graph (Vision OS item 7's own
    # flagged gap — "the current implementation polls a snapshot every
    # 2s, not a genuine SSE event stream"). ActivityTracker now emits a
    # real "agent_activity" event on this SAME existing hub every time an
    # agent's status actually changes — no new endpoint, no new
    # infrastructure, just a new event type on the fan-out that already
    # serves /api/events. A poll-based consumer (the workspace.html Agent
    # Map, or a native shell that hasn't wired an SSE client yet) is
    # completely unaffected; this is additive.
    server.tracker.set_broadcast(server.events_broadcast.broadcast)
    # backlog #8: the embedded browser pane's trigger. open_browser_pane
    # (general_roster.py) has no server reference — same reason
    # message_bus's on_post bridge exists above — so it posts to a
    # module-level singleton (dourmouse/browser_pane.py) instead; this
    # observer rebroadcasts it on the SAME real hud/console hub, one more
    # `data.type` case for a frontend that's already listening.
    from dourmouse.browser_pane import get_browser_pane_requests

    server.browser_pane_requests = (
        browser_pane_requests if browser_pane_requests is not None else get_browser_pane_requests()
    )
    server.browser_pane_requests.on_request(server.events_broadcast.broadcast)
    # Phase 2 (docs/GODSPEED_ROADMAP.md): the persistent autonomous Goal/Task
    # runtime. Default ON since 2026-09-18 (opt-OUT via
    # DOURMOUSE_GOAL_RUNTIME=0) -- see goal_runtime_enabled's own docstring
    # for the real bug the old opt-in default was causing: create_goal is
    # registered unconditionally, so with the worker never started, a
    # "successful" create_goal call could silently do nothing forever.
    from dourmouse.goal_runtime import GoalRuntime, goal_runtime_enabled
    from dourmouse.goals import get_goal_store

    server.goal_runtime: GoalRuntime | None = None
    if goal_runtime_enabled():
        server.goal_runtime = GoalRuntime(
            get_goal_store(), registry, bus=server.bus,
            state_store=server.state, events_broadcast=server.events_broadcast,
        )
        server.goal_runtime.start()
    # Domain I (docs/COMMERCIAL_GRADE_MASTER_REQUIREMENTS.md): the
    # continuously-running security sentry -- same real daemon-thread shape
    # as GoalRuntime just above, same default-ON/opt-out convention. Real
    # telemetry, real deterministic scoring, a real persisted alert on a
    # genuinely new HIGH finding, every real interval, with zero user action
    # needed -- not a chat-only, ask-and-it-checks tool.
    from dourmouse.security.sentry import SentryRuntime, sentry_runtime_enabled

    server.security_sentry: SentryRuntime | None = None
    if sentry_runtime_enabled():
        server.security_sentry = SentryRuntime()
        server.security_sentry.start()
    # MS-4 (finding #101): every file that lands in ~/Downloads is assessed
    # (type by bytes, origin, signature, Gatekeeper, known tricks) and a risky
    # one becomes a sentry finding; each assessment is also pushed live.
    from dourmouse.security.downloads import DownloadsWatcher, downloads_watch_enabled, handle_new_file
    from dourmouse.security.sentry import SentryStore as _SentryStore
    from dourmouse.security.sentry import default_db as _sentry_db

    def _alert(kind: str, title: str, detail: str, severity: str) -> None:
        """Finding #119: background events land in the notification center
        (and so in the macOS notification the desktop shell fires)."""
        import contextlib

        with contextlib.suppress(Exception):  # an alert must never break its producer
            server.state.add_alert(kind=kind, title=title[:160], detail=detail[:400], severity=severity)
            events_hub.broadcast({"type": "state_change", "section": "alerts"})

    downloads_watch: DownloadsWatcher | None = None
    if downloads_watch_enabled():
        _dl_store = _SentryStore(_sentry_db())

        def _on_download(path: Path) -> None:
            import dataclasses

            a = handle_new_file(path, _dl_store, time.time())
            events_hub.broadcast({"type": "security_download", "assessment": dataclasses.asdict(a)})
            if a.risk in ("high", "med"):
                _alert("security", f"Risky download: {a.name}", "; ".join(a.reasons)[:400], a.risk)

        downloads_watch = DownloadsWatcher(on_file=_on_download)
        downloads_watch.start()
    setattr(server, "downloads_watch", downloads_watch)  # noqa: B010 -- read back in serve_forever's shutdown
    # MS-13 (finding #103): the lockdown app enforcer. Idle unless a lockdown
    # is on; then it closes blocklisted apps the moment they launch.
    from dourmouse.security.lockdown import AppEnforcer, lockdown_enforcer_enabled

    lockdown_enforcer: AppEnforcer | None = None
    if lockdown_enforcer_enabled():
        lockdown_enforcer = AppEnforcer()
        lockdown_enforcer.start()
    setattr(server, "lockdown_enforcer", lockdown_enforcer)  # noqa: B010 -- read back in serve_forever's shutdown
    # MS-10 (finding #108): every scan is pushed live; the analyst (MS-9,
    # finding #107) wakes on new findings; a network change scans at once.
    from dourmouse.security import netwatch as _netwatch

    netwatch: _netwatch.NetworkWatcher | None = None
    sentry_rt: SentryRuntime | None = getattr(server, "security_sentry", None)
    if sentry_rt is not None:
        sentry_rt.add_listener(lambda result, why: events_hub.broadcast(_netwatch.scan_event(result, why)))
        # R6 (finding #128): each scan is also a durable event.
        def _log_scan(result: Any, why: str) -> None:
            office_log.append_event("security.scan", "scan", why, "sentry", _netwatch.scan_event(result, why))

        sentry_rt.add_listener(_log_scan)
        if _netwatch.analyst_enabled():
            from dourmouse.security.analyst import Analyst
            from dourmouse.security.lockdown import notify_user

            _analyst = Analyst(notify=notify_user)

            def _analyze(result: Any, why: str) -> None:
                def run() -> None:
                    out = _analyst.on_scan(result)
                    if out is not None:
                        events_hub.broadcast({"type": "security_analysis", "analysis": out})
                        if out.get("ok"):
                            _alert("security", "Security analyst: " + out["summary"],
                                   "Worry: " + str(out.get("worry")), str(out.get("alert_severity") or "med"))
                threading.Thread(target=run, daemon=True, name="dourmouse-security-analyst").start()

            sentry_rt.add_listener(_analyze)
        if _netwatch.netwatch_enabled():
            def _on_network_change(before: Any, now: Any) -> None:
                events_hub.broadcast({"type": "security_network_change", "from": _netwatch.describe(before)
                                      if before else None, "to": _netwatch.describe(now)})
                threading.Thread(target=sentry_rt.run_one_tick_now, args=("network_change",), daemon=True,
                                 name="dourmouse-netchange-scan").start()

            netwatch = _netwatch.NetworkWatcher(on_change=_on_network_change)
            netwatch.start()
    setattr(server, "netwatch", netwatch)  # noqa: B010 -- read back in serve_forever's shutdown and /api/security/network
    # INFRA-1 (finding #114): agents that run without prompting. The first
    # tenant is the file librarian (OS-5, finding #115): it indexes, answers
    # other agents on the bus, and proposes tidying; it never moves a file
    # on its own.
    from dourmouse.standing_agents import StandingRuntime, standing_agents_enabled

    standing: StandingRuntime | None = None
    if standing_agents_enabled():
        from dourmouse.librarian import get_librarian, librarian_enabled

        standing = StandingRuntime(getattr(server, "bus", None) or get_message_bus(),
                                   log=getattr(server, "office_log", None))
        standing.attach_event_log(office_log)  # R6: agents can wake on event kinds
        if librarian_enabled():
            _lib = get_librarian()
            _lib.on_new_proposals = lambda props: _alert(
                "files", "The librarian has " + "; ".join(p["title"] for p in props)[:140],
                "Suggestions only: nothing moves until you approve it (ask for librarian_proposals).", "low")
            standing.register(_lib)
        standing.start()
    setattr(server, "standing_agents", standing)  # noqa: B010 -- read back in shutdown and /api/standing
    # v5.22.9: All-Hands runs broadcast their progress on the SAME hub the
    # HUD and the dedicated window listen to (live per-brain cards).
    from dourmouse import all_hands

    all_hands.bind_events_hub(server.events_broadcast)
    # v5.22.14: the ATLAS strategy lab also broadcasts sync events on the same
    # hub — the HUD shows the leaderboard updating live without any refresh.
    from dourmouse.atlas import atlas_lab

    atlas_lab.bind_events_hub(server.events_broadcast)
    # Start the auto-sync loop at boot so strategies from the GitHub repo
    # (valerygordon200-byte/atlas-strategy-lab) flow in with zero user steps
    # even if nobody opens the ATLAS window. Gated behind ``reporting`` so
    # tests (which default to reporting=False) never touch the real git repo
    # or filesystem.
    if reporting:
        atlas_lab.start_auto_sync()
        # v8.16: the autonomous idea generator — same reporting gate as
        # auto-sync above, for the same reason (tests never want a
        # background LLM loop touching the real proposal store).
        from dourmouse.atlas import atlas_generator

        atlas_generator.start_idea_generator()
    server.freebuff_watcher = None
    if freebuff_events:
        from dourmouse.freebuff_events import FreebuffEventWatcher

        server.freebuff_watcher = FreebuffEventWatcher(
            server.events_broadcast.broadcast
        )
        server.freebuff_watcher.start()
    server.news_watcher = None
    if news_stream:
        from dourmouse.news_stream import NewsStreamWatcher

        watcher_kwargs: dict[str, Any] = {}
        if news_stream_poll_interval is not None:
            # Test seam only — the real serving path never sets this, so
            # production always gets NewsStreamWatcher's own real default.
            watcher_kwargs["poll_interval"] = news_stream_poll_interval
        server.news_watcher = NewsStreamWatcher(
            server.events_broadcast.broadcast, **watcher_kwargs
        )
        server.news_watcher.start()
    if neuro:
        try:
            from dourmouse.orch_net import orch_enabled

            if orch_enabled():
                threading.Thread(
                    target=_bootstrap_neuro, daemon=True, name="neuro-bootstrap"
                ).start()
        except Exception:  # noqa: BLE001, S110 - bootstrap must never block serving
            pass
    server.daily_reporter: DailyReporter | None = None
    if reporting:
        from dourmouse.report import schedule_brief_on_open

        server.daily_reporter = DailyReporter(registry, server.tracker, server.bus)
        server.daily_reporter.start()
        # v5.22.13: the daily briefing fires ~15s after the app opens (not
        # just at the scheduled time) — headlines, unread mail, market
        # movers and the ATLAS strategy report land on the feed immediately.
        # Env-gated by DOURMOUSE_BRIEF_ON_OPEN (default on).
        server.brief_on_open_thread = schedule_brief_on_open(server.daily_reporter)
    # v13.4: hands-free conversational loop — real user request ("a
    # conversational llm you can talk to without pressing buttons").
    # Self-gated by DOURMOUSE_HANDS_FREE (HandsFreeController.start()
    # itself checks it and refuses honestly, same pattern wakeword.py's
    # own env gate already uses) rather than a run_server() parameter, so
    # a plain env-var flip is enough to turn this on/off — no code
    # change, matching every other opt-in capability flag in this file.
    # Attempted unconditionally; a real failure (missing dependency, no
    # mic permission, DOURMOUSE_HANDS_FREE off) is reported honestly on
    # server.hands_free_status and never crashes the server itself.
    server.hands_free: Any = None
    server.hands_free_status = {"enabled": False, "reason": "not attempted"}
    try:
        from dourmouse.hands_free import HandsFreeController, hands_free_enabled

        if hands_free_enabled():
            def _hands_free_dispatch(heard_text: str) -> str:
                # The SAME real dispatch path a typed/voice-button message
                # already goes through (_handle_chat_authed's own
                # session.ask() call, same session_lock) — never a second,
                # competing implementation. voice=True shapes the reply
                # for being SPOKEN (dispatch.py's own voice/text response
                # split — short, no markdown structure), screen="HANDS_FREE"
                # so a session-restore can tell this thread apart from the
                # typed HOME conversation.
                gate = server.gate
                with server.session_lock:
                    # No window shows an approval card for a spoken turn, so
                    # anything that needs one is declined at once (A-23).
                    gate.set_emit(_decline_confirmations(gate))
                    server.session.confirmation_gate = gate
                    server.confirm_resolver = gate.resolve
                    try:
                        report = server.session.ask(
                            heard_text, max_turns=8, voice=True, screen="HANDS_FREE",
                        )
                    finally:
                        server.confirm_resolver = None
                        gate.set_emit(lambda _e: None)
                return report.get("final_text") or "I didn't get a reply for that."

            server.hands_free = HandsFreeController(dispatch_fn=_hands_free_dispatch)
            ok, reason = server.hands_free.start()
            server.hands_free_status = {"enabled": ok, "reason": reason}
        else:
            server.hands_free_status = {
                "enabled": False,
                "reason": "DOURMOUSE_HANDS_FREE is off — set DOURMOUSE_HANDS_FREE=1 to enable.",
            }
    except Exception as exc:  # noqa: BLE001 - a hands-free startup failure must never take down the server
        server.hands_free_status = {"enabled": False, "reason": f"startup failed: {exc}"}
    return server


class RunMarker:
    """Phase I2: tells the next start whether the last run ended cleanly.

    One small file in the workspace, held under an advisory lock for as long as
    the server runs. An empty file means the last run stopped on purpose. A file
    that still says ``running`` or ``crashed`` while nothing holds the lock means
    the last run was killed, crashed or lost power. The kernel drops the lock the
    moment the process is gone for any reason (including SIGKILL), so there is no
    process-id guessing and no stale marker from a recycled id. Without ``fcntl``
    (Windows) the marker is simply off.
    """

    NAME = "server_running.json"

    def __init__(self, path: Path | str | None = None) -> None:
        if path is None:
            from dourmouse.config import workspace_dir

            path = workspace_dir() / self.NAME
        self.path = Path(path)
        self._fd: int | None = None

    def arm(self) -> dict[str, Any] | None:
        """Take the lock and write ``running``. Returns the record of an earlier
        run that ended without shutting down, or None. When another live server
        holds the lock, returns None and arms nothing."""
        try:
            import fcntl
        except ImportError:
            return None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            return None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return None
        previous: dict[str, Any] | None = None
        try:
            raw = os.read(fd, 8192).decode("utf-8", "replace").strip()
            if raw:
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and parsed.get("state") in ("running", "crashed"):
                    previous = parsed
        except (OSError, ValueError):
            previous = {"state": "running", "started": "", "reason": "the marker file was unreadable"}
        self._fd = fd
        self._write({"state": "running", "pid": os.getpid(), "started": datetime.now().isoformat(timespec="seconds")})
        return previous

    def _write(self, record: dict[str, Any]) -> None:
        if self._fd is None:
            return
        data = json.dumps(record).encode("utf-8")
        with contextlib.suppress(OSError):
            os.ftruncate(self._fd, 0)
            os.lseek(self._fd, 0, os.SEEK_SET)
            os.write(self._fd, data)
            os.fsync(self._fd)

    def _release(self) -> None:
        if self._fd is not None:
            with contextlib.suppress(OSError):
                os.close(self._fd)
            self._fd = None

    def clean(self) -> None:
        """The run is ending on purpose: empty the file and let go of the lock."""
        if self._fd is None:
            return
        with contextlib.suppress(OSError):
            os.ftruncate(self._fd, 0)
        self._release()

    def crashed(self, reason: str) -> None:
        """The run is ending because of an error: say so, with the reason."""
        if self._fd is None:
            return
        self._write({"state": "crashed", "pid": os.getpid(), "reason": str(reason)[:300],
                     "ended": datetime.now().isoformat(timespec="seconds")})
        self._release()


def _report_previous_crash(server: Any, record: dict[str, Any]) -> bool:
    """Phase I2: the one-time notice that the last server run ended unexpectedly.
    It goes through the alerts store, so the console's Notification Centre shows
    it and the desktop shell raises its native notification, like every other
    alert. Returns whether an alert was stored."""
    store = getattr(server, "state", None)
    if store is None:
        return False
    started = str(record.get("started") or "an earlier time").replace("T", " ")
    reason = str(record.get("reason") or "").strip()
    detail = f"The server that started at {started} ended without shutting down cleanly"
    detail += f" ({reason})." if reason else "."
    detail += " It was started again."
    log_path = os.environ.get("DOURMOUSE_SERVER_LOG", "").strip()
    if log_path:
        detail += f" Log: {log_path}"
    try:
        from dourmouse.state_store import SHARED_OWNER

        store.add_alert(kind="system", title="Dourmouse stopped unexpectedly and was restarted",
                        detail=detail, severity="med", owner=SHARED_OWNER)
        hub = getattr(server, "events_broadcast", None)
        if hub is not None:
            hub.broadcast({"type": "state_change", "section": "alerts", "owner": SHARED_OWNER})
    except Exception:  # noqa: BLE001 - a notice must never stop the server from serving
        return False
    print(f"PREVIOUS RUN ENDED UNCLEANLY: {detail}")
    return True


def _install_clean_stop_handlers(marker: RunMarker) -> None:
    """SIGTERM and SIGHUP are a deliberate stop (the desktop shell sends SIGTERM when
    it quits or replaces a leftover server): clear the marker, then die exactly as
    before by re-raising the signal with the default action. Only possible from
    the main thread; elsewhere (a test thread) it is skipped."""
    import signal

    def _stop(signum: int, _frame: Any) -> None:
        marker.clean()
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        with contextlib.suppress(ValueError, OSError):  # ValueError: not the main thread
            signal.signal(sig, _stop)


def serve_forever(
    registry: DispatchRegistry,
    *,
    host: str | None = None,
    port: int = _DEFAULT_PORT,
    client: Any | None = None,
    config: NvidiaConfig | None = None,
    live_polling: bool = True,
    memory: MemoryStore | None = None,
    reporting: bool = True,
) -> None:
    """Blocking entry point: run the UI server until Ctrl+C.

    ``live_polling`` defaults ON here (the real serving path) so the always-
    on agent loops run in production; run_server keeps it off by default for
    hermetic tests. DOURMOUSE_LIVE=0 still disables it (see live_runtime).

    ``memory`` (v2.9): when None, the default long-term store is opened so
    the Store & Learn loop runs in the real serving path (DOURMOUSE_LEARN=0 or
    a missing FTS5 build honestly disables it — see learn.open_default_store).

    ``host`` (v4.0): None resolves DOURMOUSE_HOST env (default 127.0.0.1) so
    the app binds where the operator says, with the auth warning above.
    """
    from dourmouse.chat import most_recent_session_file
    from dourmouse.config import bind_host

    if host is None:
        host = bind_host()
    if memory is None:
        memory = open_default_store()
    # v3.1: resolve the config so server.config is set and per-agent models
    # (DOURMOUSE_MODEL_<AGENT>) actually apply in the real app (reviewer-caught:
    # passing None left the focus_agent override and roster labels inert).
    config = _resolve_server_config(config)
    server = run_server(
        registry,
        host=host,
        port=port,
        client=client,
        config=config,
        live_polling=live_polling,
        memory=memory,
        reporting=reporting,
        # v5.6: the real serving path learns — bootstrap from session history.
        neuro=True,
        # v5.9: the real serving path surfaces live Freebuff thread activity.
        freebuff_events=True,
        # v13: the real serving path runs the forever-refreshing news feed.
        news_stream=True,
        # v13.10: resume the most recent conversation across a process
        # restart — see desktop.launch's identical fix and chat.py's
        # most_recent_session_file docstring for the full history.
        session_file=most_recent_session_file(),
    )
    # Phase I2: the server is bound, so this process owns the workspace. Learn whether
    # the last run ended cleanly (and say so once), then mark this run as live.
    run_marker = RunMarker()
    previous_run = run_marker.arm()
    _install_clean_stop_handlers(run_marker)
    if previous_run is not None:
        _report_previous_crash(server, previous_run)
    print(f"Dourmouse UI running at http://{host}:{port}")
    print(f"Registry: {', '.join(sorted(registry.subagent_names))}")
    # A configured model that was never pulled fails as a bare "404 page not
    # found" on every request that routes to it, which reads as a network
    # fault rather than a missing model. Say it once, at startup, where it is
    # actionable — a silent mismatch cost a working fast lane for weeks.
    try:
        from dourmouse import config as _cfg
        from dourmouse.model_check import check_configured_models

        _report = check_configured_models(
            {
                "fast lane": _cfg.fast_lane_model(),
                "local": os.environ.get("OLLAMA_MODEL", "").strip(),
            }
        )
        if _report["missing"]:
            print(f"MODELS: {_report['detail']}")
            for _label, _name in _report["missing"].items():
                print(f"  fix: ollama pull {_name}   ({_label})")
    except Exception:  # noqa: BLE001 - a diagnostic must never block startup
        pass
    if server.live_runtime is not None:
        print(f"Live polling: {server.live_runtime.poll_count} scheduled poll loop(s) running")
    if server.daily_reporter is not None and server.daily_reporter.running:
        print("Daily report: scheduled (DOURMOUSE_REPORT_TIME)")
    if server.memory is not None and learn_enabled():
        # v13.5 (live-reproduced, real crash — "it didn't load properly"):
        # server.memory can be a RemoteMemoryStore (DOURMOUSE_MEMORY_REMOTE_URL
        # set, see general_roster._open_memory_store's own remote-first
        # check) whose .count() genuinely RAISES RemoteMemoryStoreUnavailable
        # when the remote machine is unreachable — unlike the local
        # MemoryStore.count(), which never raises. This one line had no
        # try/except while the diagnostic block right above it does (same
        # "a diagnostic must never block startup" rule) — a single dead
        # remote RAG host at boot time took down the ENTIRE server before
        # it ever started listening. Confirmed live: a fresh process died
        # here with RemoteMemoryStoreUnavailable the moment the configured
        # remote host (this session's own desktop RAG migration) was
        # slow/unreachable at startup.
        #
        # v13.5: also bounded to a real short wait (2s), same reasoning as
        # build_setup_status's own memory-count fix right above this
        # function — a slow (not just dead) remote host still has a real
        # 15s timeout to pay before this try/except catches it, and this
        # banner print runs BEFORE the server's accept loop starts, so a
        # slow remote host was making every real client connection attempt
        # during that window fail outright, not just "load slowly".
        _mem_result: dict[str, Any] = {}

        def _startup_mem_count() -> None:
            try:
                _mem_result["count"] = server.memory.count()
            except Exception as exc:  # noqa: BLE001 - a diagnostic must never block startup
                _mem_result["error"] = exc

        _mem_thread = threading.Thread(target=_startup_mem_count, daemon=True)
        _mem_thread.start()
        _mem_thread.join(timeout=2.0)
        if "count" in _mem_result:
            print(f"Store & Learn: {_mem_result['count']} fact(s) in long-term memory")
        elif "error" in _mem_result:
            print(f"Store & Learn: fact count unavailable ({_mem_result['error']})")
        else:
            print("Store & Learn: fact count still loading (remote store slow to answer) — continuing startup")
    try:
        from dourmouse.orch_net import status as _neuro_status

        ns = _neuro_status()
        print(
            f"Neural orchestrator: "
            f"{'ACTIVE (blending)' if ns['active'] else 'learning' if ns['enabled'] else 'off'} — "
            f"{ns['experience_count']} experience(s)"
        )
    except Exception:  # noqa: BLE001, S110 - a broken neuro import never blocks serving
        print("Neural orchestrator: off")
    ended_on_purpose = False
    try:
        server.serve_forever()
        ended_on_purpose = True
    except KeyboardInterrupt:
        ended_on_purpose = True
    except SystemExit as exc:
        ended_on_purpose = exc.code in (None, 0)
        if not ended_on_purpose:
            run_marker.crashed(f"exit code {exc.code}")
        raise
    except BaseException as exc:
        run_marker.crashed(f"{type(exc).__name__}: {exc}")
        raise
    finally:
        if ended_on_purpose:
            run_marker.clean()
        if server.live_runtime is not None:
            server.live_runtime.stop()
        if server.scheduler_runner is not None:
            server.scheduler_runner.stop()
        if server.goal_runtime is not None:
            server.goal_runtime.stop()
        if server.security_sentry is not None:
            server.security_sentry.stop()
        for attr in ("downloads_watch", "lockdown_enforcer", "netwatch", "standing_agents"):
            runner = getattr(server, attr, None)
            if runner is not None:
                runner.stop()
        if server.daily_reporter is not None:
            server.daily_reporter.stop()
        if server.freebuff_watcher is not None:
            server.freebuff_watcher.stop()
        if server.news_watcher is not None:
            server.news_watcher.stop()
        if server.memory is not None:
            server.memory.close()
        server.server_close()


if __name__ == "__main__":
    # Phase I2: a hard crash of the interpreter (a segfault in a native library) leaves a
    # Python traceback of every thread in the server log instead of nothing.
    import faulthandler

    with contextlib.suppress(Exception):
        faulthandler.enable()
    from dourmouse.general_roster import build_general_registry

    serve_forever(build_general_registry())
