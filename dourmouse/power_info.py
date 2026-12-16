"""Battery and power source, read natively (no shell command, no model-chosen arguments)."""

from __future__ import annotations

import re
import subprocess
import sys


def battery_lines() -> list[str]:
    """``BATTERY: 87%, discharging, 3:12 remaining`` and ``POWER SOURCE: Battery Power`` on a Mac; a plain
    sentence when the machine has no battery or the reading is unavailable."""
    if sys.platform != "darwin":
        return ["BATTERY: not available on this platform."]
    try:
        out = subprocess.run(["/usr/bin/pmset", "-g", "batt"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return ["BATTERY: could not be read."]
    return parse_pmset(out)


def parse_pmset(out: str) -> list[str]:
    source = re.search(r"Now drawing from '([^']+)'", out)
    lines = [f"POWER SOURCE: {source.group(1)}"] if source else []
    m = re.search(r"(\d{1,3})%;\s*([^;]+?);\s*(\(no estimate\)|[\d:]+ remaining|\S[^;]*?)?(?:\s+present|$)", out)
    if not m:
        lines.append("BATTERY: none found (a desktop Mac, or the reading is unavailable).")
        return lines
    pct, state, rest = m.group(1), m.group(2).strip(), (m.group(3) or "").strip()
    time_left = rest if "remaining" in rest or "estimate" in rest else ""
    lines.append(f"BATTERY: {pct}%, {state}" + (f", {time_left}" if time_left else ""))
    return lines


def with_battery(handler):
    """A system_info handler that also reports the battery."""
    def wrapped(arguments):
        return handler(arguments) + "\n" + "\n".join(battery_lines())

    return wrapped
