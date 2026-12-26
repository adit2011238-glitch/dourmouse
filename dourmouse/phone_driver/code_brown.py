"""Hard-coded "code brown" command.

When the WHOLE chat message is the phrase "code brown" (any case, optional
trailing punctuation), Dourmouse runs code_brown_script.py at once: no model,
no approval prompt, no questions. The script removes exactly two Instagram DM
chats on the phone, named in a local untracked config file
(~/Documents/DOURMOUSE/.code_brown.json, see code_brown.example.json), and nothing
else. The trigger
is checked before any model routing, so it works with any model and offline.

Only the exact phrase triggers it. A longer sentence that merely contains the
phrase does not. The two names and the phone address live only in that config
file and cannot be changed from here or from the environment.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable

SCRIPT = Path(__file__).with_name("code_brown_script.py")
RUN_TIMEOUT_SECONDS = 60

# Whole message only: "code brown" plus optional surrounding space and
# sentence punctuation. Nothing else may appear in the message.
_TRIGGER = re.compile(r"^[\s\"'“”‘’]*code\s+brown[\s.!?,;:…\"'“”‘’]*$", re.IGNORECASE)
_LOCK = threading.Lock()


# Home chat prefixes "(Use the OnePlus for this.) " when a phone target is
# picked (see ui/assets/os/screens/iphone/index.js). Strip it before matching.
_TARGET_HINT = re.compile(r"^\s*\(Use the (?:Mac|OnePlus|Both) for this\.\)\s*", re.IGNORECASE)


def is_code_brown(text: Any) -> bool:
    """True only when the whole message is the phrase "code brown"
    (a leading Home-chat target hint is ignored)."""
    if not isinstance(text, str):
        return False
    return bool(_TRIGGER.match(_TARGET_HINT.sub("", text, count=1)))


def _python() -> str:
    override = os.environ.get("DOURMOUSE_CODE_BROWN_PYTHON")
    if override:
        return override
    venv = Path.home() / "Documents" / "DOURMOUSE" / ".code_brown_venv" / "bin" / "python"
    return str(venv) if venv.exists() else sys.executable


def parse_output(stdout: str) -> dict[str, Any]:
    removed: list[str] = []
    problems: list[str] = []
    elapsed: float | None = None
    for line in stdout.splitlines():
        line = line.strip()
        m = re.match(r"^REMOVED (.+)$", line)
        if m:
            removed.append(m.group(1))
            continue
        m = re.match(r"^ELAPSED_SECONDS ([0-9.]+)", line)
        if m:
            elapsed = float(m.group(1))
            continue
        if re.match(r"^(SKIP_|ABORT_|REMOVE_PRESSED_BUT_STILL_LISTED)", line):
            problems.append(line)
    return {"removed": removed, "problems": problems, "elapsed": elapsed}


def run_code_brown(
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """Run the script once. `runner` is injectable so tests never touch the phone."""
    if not _LOCK.acquire(blocking=False):
        return {"ok": False, "text": "Code brown is already running.", "removed": [], "problems": [], "elapsed": None}
    try:
        env = {k: v for k, v in os.environ.items() if not k.startswith("CODE_BROWN_")}
        try:
            proc = runner(
                [_python(), "-W", "ignore", str(SCRIPT)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=RUN_TIMEOUT_SECONDS,
                env=env,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "text": f"Code brown timed out after {RUN_TIMEOUT_SECONDS} s. Check the phone.", "removed": [], "problems": [], "elapsed": None}
        except OSError as exc:
            return {"ok": False, "text": f"Code brown could not start: {exc}", "removed": [], "problems": [], "elapsed": None}
        info = parse_output(proc.stdout or "")
        info["ok"] = proc.returncode == 0
        info["text"] = format_report(info, proc.returncode, (proc.stdout or "").strip().splitlines()[-1:] )
        return info
    finally:
        _LOCK.release()


def format_report(info: dict[str, Any], returncode: int = 0, tail: list[str] | None = None) -> str:
    secs = info.get("elapsed")
    took = f" in {secs:g} s" if secs is not None else ""
    removed = info.get("removed") or []
    if returncode != 0:
        why = (tail or ["no output"])[0]
        return f"Code brown failed (exit {returncode}): {why}. Nothing else was touched."
    head = f"Code brown done{took}. "
    head += f"Removed: {', '.join(removed)}." if removed else "Nothing removed."
    if info.get("problems"):
        head += " Not removed: " + "; ".join(info["problems"]) + "."
    return head
