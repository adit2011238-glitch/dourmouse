#!/usr/bin/env python3
"""code_brown: remove two named Instagram chats from the phone DM list, fast.

  code_brown_script.py          real run: presses Remove only after the dialog is verified
  code_brown_script.py --dry    stops at the Remove dialog and presses Back instead (tests)

Rules: exact list-name match only; skips absent or duplicated names; never opens a chat;
the phone is not restarted. Checks use the uiautomator2 helper on the phone (about 0.2s
per screen check); taps are plain `input` commands.

The two chat names and the phone address come from a local, untracked config file (see
code_brown.example.json). No environment override for the names, so this can never act
on any other chat.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

IG = "com.instagram.android"
DEFAULT_CONFIG = Path.home() / "Documents" / "DOURMOUSE" / ".code_brown.json"
T0 = time.time()


def now() -> float:
    return round(time.time() - T0, 2)


def load_config() -> tuple[list[str], str]:
    path = Path(os.environ.get("DOURMOUSE_CODE_BROWN_CONFIG") or DEFAULT_CONFIG)
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
        names = [n for n in cfg["chat_names"] if n][:2]
        host = str(cfg["phone_host"])
        if not names or not host:
            raise ValueError("chat_names and phone_host must not be empty")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"code brown config missing or invalid ({path}): {exc}")
        sys.exit(4)
    return names, host


def find_serial(host: str) -> str | None:
    out = subprocess.run(
        ["adb", "devices"], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False
    ).stdout
    m = re.search(r"(%s:\d+)\tdevice" % re.escape(host), out)
    return m.group(1) if m else None


def attr(node: str, key: str) -> str:
    m = re.search(r' %s="([^"]*)"' % key, node)
    return m.group(1) if m else ""


def nodes(xml: str) -> list[str]:
    return re.findall(r"<node [^>]*>", xml)


def bounds(node: str) -> list[int]:
    return [int(v) for v in re.findall(r"\d+", attr(node, "bounds"))]


def chat_rows(xml: str) -> list[tuple[str, int]]:
    """(name, y1) of chat-name TextViews: x0 == 252, skipping the preview line under each name."""
    found = sorted(
        (bounds(n)[1], attr(n, "text"))
        for n in nodes(xml)
        if attr(n, "class").endswith("TextView") and attr(n, "text") and bounds(n)[0] == 252
    )
    out: list[tuple[str, int]] = []
    last = -999
    for y, text in found:
        if out and y - last < 100:
            continue
        out.append((text, y))
        last = y
    return out


class Phone:
    def __init__(self, device: Any) -> None:
        self.device = device

    def sh(self, cmd: str) -> Any:
        result = self.device.shell(cmd, timeout=20)  # run exactly once
        return getattr(result, "output", result)

    def wait_for(self, pred: Any, timeout: float) -> str | None:
        end = time.time() + timeout
        while time.time() < end:
            xml = self.device.dump_hierarchy()
            if pred(xml):
                return xml
        return None

    def tap(self, box: list[int]) -> None:
        self.sh(f"input tap {(box[0] + box[2]) // 2} {(box[1] + box[3]) // 2}")

    def back(self) -> None:
        self.sh("input keyevent 4")


def delete_button(xml: str) -> list[int] | None:
    found = None
    for n in nodes(xml):
        if attr(n, "text") == "Delete" and "context_menu_item_label" in n:
            found = bounds(n)
    return found


def remove_button(xml: str) -> list[int] | None:
    """Bounds of Remove, only when the whole confirm dialog is exactly the expected one."""
    primary = cancel = None
    head = primary_text = cancel_text = ""
    for n in nodes(xml):
        if "igds_alert_dialog_primary_button" in n:
            primary, primary_text = bounds(n), attr(n, "text")
        if "igds_alert_dialog_cancel_button" in n:
            cancel, cancel_text = bounds(n), attr(n, "text")
        if "igds_alert_dialog_headline" in n:
            head = attr(n, "text")
    if not primary or not cancel:
        return None
    good = (
        head == "Remove this chat from your inbox?"
        and primary_text == "Remove"
        and cancel_text == "Cancel"
        and primary[3] <= cancel[1] + 1
    )
    return primary if good else None


def menu_is_for(xml: str, name: str) -> bool:
    """The long-press menu header (context_menu_item_sub_label) must be exactly this chat's name."""
    return any(attr(n, "text") == name and "context_menu_item_sub_label" in n for n in nodes(xml))


def remove_chat(phone: Phone, name: str, y1: int, dry: bool) -> str:
    py = y1 + 46
    phone.sh(f"input swipe 600 {py} 600 {py} 800")
    xml = phone.wait_for(lambda x: "context_menu_item_label" in x, 3)
    menu = delete_button(xml) if xml else None
    if not xml or not menu or not menu_is_for(xml, name):
        phone.back()
        return f"ABORT_NOMENU {name}"
    phone.tap(menu)
    xml = phone.wait_for(lambda x: "igds_alert_dialog_primary_button" in x, 3)
    button = remove_button(xml) if xml else None
    if not button:
        phone.back()
        return f"ABORT_DIALOG {name}"
    if dry:
        phone.back()
        return f"DRYRUN_AT_REMOVE_DIALOG_OK {name} (Back pressed, Remove not pressed)"
    phone.tap(button)
    gone = phone.wait_for(
        lambda x: "igds_alert_dialog_primary_button" not in x and name not in [n for n, _ in chat_rows(x)], 4
    )
    return f"REMOVED {name}" if gone else f"REMOVE_PRESSED_BUT_STILL_LISTED {name}"


def main(argv: list[str]) -> int:
    names, host = load_config()
    dry = "--dry" in argv
    os.environ.setdefault("ANDROID_ADB_SERVER_PORT", "5038")
    os.environ.setdefault("U2_APK_PATH", "/data/local/tmp/dmhelper.apk")
    serial = find_serial(host)
    if not serial:
        print("phone not reachable over adb; nothing done")
        return 2

    import uiautomator2 as u2

    phone = Phone(u2.connect(serial))
    phone.sh(f"am start -a android.intent.action.VIEW -d instagram://direct-inbox -p {IG} >/dev/null 2>&1")
    xml = phone.wait_for(lambda x: len(chat_rows(x)) >= 2, 12)
    if not xml:
        print("inbox not ready; nothing done")
        phone.sh(f"am force-stop {IG}")
        return 3
    rows = chat_rows(xml)
    print(f"[{now()}s] inbox ready, {len(rows)} rows visible")

    report: list[str] = []
    targets: list[tuple[int, str]] = []
    for name in names:
        ys = [y for n, y in rows if n == name]
        if not ys:
            report.append(f"SKIP_ABSENT {name}")
        elif len(ys) > 1:
            report.append(f"SKIP_DUPLICATE {name}")
        else:
            targets.append((ys[0], name))
    for y1, name in sorted(targets, reverse=True):  # lower rows first so upper rows do not move
        report.append(remove_chat(phone, name, y1, dry))
        print(f"[{now()}s] {report[-1]}")
    phone.sh(f"am force-stop {IG}")
    print("\n".join(report))
    print(f"ELAPSED_SECONDS {now()} (mode={'dry' if dry else 'real'})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
