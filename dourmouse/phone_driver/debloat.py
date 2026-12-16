"""Remove unneeded OnePlus and Google apps from the spare phone, reversibly. Owner command, never a model tool.

``python -m dourmouse.phone_driver.debloat plan`` lists what is installed and would go; ``apply`` removes it;
``restore`` puts everything back. Removal is ``pm uninstall -k --user 0``: the system copy and the app's data stay
on the phone, and ``cmd package install-existing`` brings it back. Only the names in :data:`CANDIDATES` can ever be
removed. Phone, messages, contacts, camera, gallery, keyboard, browser, maps, Google services and the Play Store
are not on it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from dourmouse.app_driver.errors import AppDriverError
from dourmouse.phone_driver import adb

CANDIDATES: dict[str, str] = {
    "com.facebook.katana": "Facebook",
    "com.facebook.appmanager": "Facebook background installer",
    "com.facebook.services": "Facebook background service",
    "com.facebook.system": "Facebook preload",
    "com.netflix.mediaclient": "Netflix",
    "com.netflix.partner.activation": "Netflix preload",
    "com.oneplus.bbs": "OnePlus Community",
    "net.oneplus.forums": "OnePlus forums",
    "com.oneplus.membership": "Red Cable Club",
    "com.oneplus.brickmode": "Zen Mode",
    "com.oneplus.gamespace": "Game Space",
    "net.oneplus.weather": "OnePlus Weather",
    "net.oneplus.odm": "OnePlus usage reporting",
    "com.oneplus.opbugreportlite": "OnePlus bug reporting",
    "com.google.android.apps.youtube.music": "YouTube Music",
    "com.google.android.videos": "Google TV",
    "com.google.android.apps.tachyon": "Google Meet (Duo)",
    "com.google.android.apps.magazines": "Google News",
    "com.google.android.apps.podcasts": "Google Podcasts",
    "com.google.android.apps.subscriptions.red": "Google One",
    "com.google.android.apps.docs": "Google Drive",
}


def record_file() -> Path:
    from dourmouse.config import user_config_dir

    return user_config_dir() / "phone_driver" / "debloated.json"


def removed() -> list[str]:
    try:
        data = json.loads(record_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [p for p in data if p in CANDIDATES] if isinstance(data, list) else []


def _record(packages: list[str]) -> None:
    path = record_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(sorted(set(packages))), encoding="utf-8")
    os.replace(tmp, path)


def plan(serial: str, runner=subprocess.run) -> list[str]:
    out = adb.run(["shell", "pm", "list", "packages", "--user", "0"], serial=serial, runner=runner)
    installed = {line.split(":", 1)[1].strip() for line in out.splitlines() if line.startswith("package:")}
    return [p for p in CANDIDATES if p in installed]


def apply(serial: str, runner=subprocess.run) -> tuple[list[str], dict[str, str]]:
    """Remove every installed candidate. Returns what went and why anything did not."""
    done: list[str] = []
    failed: dict[str, str] = {}
    for package in plan(serial, runner):
        _record(removed() + [package])  # written first, so an interrupted run can still be restored
        try:
            out = adb.run(["shell", "pm", "uninstall", "-k", "--user", "0", package], serial=serial, runner=runner, lenient=True)
        except AppDriverError as exc:
            failed[package] = str(exc)
            continue
        if "Success" in out:
            done.append(package)
        else:
            failed[package] = out.strip()[:200] or "no answer"
    return done, failed


def restore(serial: str, runner=subprocess.run) -> list[str]:
    """Put removed apps back. Returns the ones that could not be restored; they stay on the record."""
    left = []
    for package in removed():
        try:
            out = adb.run(["shell", "cmd", "package", "install-existing", "--user", "0", package], serial=serial, runner=runner)
        except AppDriverError:
            out = ""
        if "installed for user" not in out:
            left.append(package)
    _record(left)
    return left


def main(argv: list[str]) -> int:
    command = argv[0] if argv else "plan"
    if command not in ("plan", "apply", "restore"):
        print("usage: python -m dourmouse.phone_driver.debloat plan|apply|restore")
        return 2
    try:
        serial = adb.pick_device()
        if command == "plan":
            found = plan(serial)
            for package in found:
                print(f"{CANDIDATES[package]}  ({package})")
            print(f"{len(found)} app(s) would be removed.")
        elif command == "apply":
            done, failed = apply(serial)
            print(f"Removed {len(done)} app(s): {', '.join(CANDIDATES[p] for p in done) or 'none'}.")
            for package, why in failed.items():
                print(f"Kept {CANDIDATES[package]}: {why}")
            return 1 if failed else 0
        else:
            left = restore(serial)
            print(f"Could not restore: {', '.join(left)}" if left else "Restored.")
            return 1 if left else 0
    except AppDriverError as exc:
        print(f"Failed: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
