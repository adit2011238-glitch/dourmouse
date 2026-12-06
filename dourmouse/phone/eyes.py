"""Camera eyes: one photo from the phone and a question, answered from the photo.

The photo goes to the Claude CLI as an image block with every tool turned off, so the model can look and answer but
cannot read files or run anything. Nothing is stored: the bytes live in memory for this one call. Formats and size
are checked from the bytes, not from the name the phone sent.

``--setting-sources project`` run from ``/tmp`` loads none of the owner's user settings, so their hooks and output
styles (which can make replies terse or odd) do not shape what the phone speaks aloud. The login still works.
"""

from __future__ import annotations

import base64
import json
import subprocess
import tempfile

MAX_BYTES = 8 * 1024 * 1024
TIMEOUT_SECONDS = 90
DEFAULT_QUESTION = "What is this? Answer in one or two short sentences I can hear spoken aloud."
_STYLE = " Reply in plain spoken sentences, no markdown, no lists, at most three sentences."


class EyesError(Exception):
    """A refusal or failure with a message safe to show the phone."""


def sniff_media_type(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def build_message(data: bytes, question: str) -> dict:
    media = sniff_media_type(data)
    if media is None:
        raise EyesError("that is not a JPEG, PNG or WebP photo")
    q = " ".join(str(question or "").split())[:500] or DEFAULT_QUESTION
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "image", "source": {"type": "base64", "media_type": media, "data": base64.b64encode(data).decode("ascii")}},
        {"type": "text", "text": q + _STYLE},
    ]}}


def parse_result(stdout: str) -> str:
    for line in reversed(stdout.splitlines()):
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("type") == "result":
            if obj.get("is_error"):
                raise EyesError(str(obj.get("result") or "the model could not answer")[:200])
            return str(obj.get("result") or "").strip()
    return ""


def look(data: bytes, question: str = "", *, runner=subprocess.run) -> str:
    """Answer ``question`` about the photo. ``runner`` is injectable for tests."""
    if not data:
        raise EyesError("no photo arrived")
    if len(data) > MAX_BYTES:
        raise EyesError(f"photo is too large (max {MAX_BYTES // (1024 * 1024)} MB)")
    message = build_message(data, question)
    from dourmouse.code_backends import _cli_env
    from dourmouse.general_roster import _find_claude_cli

    cli = _find_claude_cli()
    if cli is None:
        raise EyesError("NOT CONFIGURED: the Claude Code CLI was not found, so Dourmouse cannot look at photos")
    cmd = [cli, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
           "--tools", "", "--setting-sources", "project", "--strict-mcp-config", "--no-session-persistence"]
    try:
        proc = runner(cmd, input=json.dumps(message) + "\n", capture_output=True, text=True,
                      timeout=TIMEOUT_SECONDS, cwd=tempfile.gettempdir(), env=_cli_env(cli), check=False)
    except subprocess.TimeoutExpired as exc:
        raise EyesError("looking took too long, try again") from exc
    except OSError as exc:
        raise EyesError(f"could not start the Claude CLI: {exc}") from exc
    text = parse_result(proc.stdout or "")
    if not text:
        raise EyesError("Dourmouse looked but got no answer")
    return text
