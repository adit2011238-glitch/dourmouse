"""Which phone apps the model may drive: a hard deny list and an owner-only allow list.

Every package starts NOT allowed. The owner adds one through ``POST /api/os/phone_driver/allow`` (owner gate); the
model has no tool that can. The deny list is code: a package on it can never be allowed, and a hand-written entry
for it is still refused at act time. A grant may be timed and then ends by itself, like the Mac driver's.

Why these are denied: Settings, the package installer, the permission controller and the system UI shade can change
what the phone trusts or turn security off. Play Store spends money and installs apps. Terminal apps run commands.
Password managers, authenticators and wallets hold secrets. Dourmouse's own phone page (a browser tab) is not
denied by package, but the page is a Chrome tab, so allow Chrome only when you mean to.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from dourmouse.app_driver.errors import AppDriverError

from .adb import check_package

MAX_GRANT_MINUTES = 480
_lock = threading.RLock()

DENIED_PACKAGES = frozenset({
    "com.android.settings", "com.oneplus.setting", "com.oneplus.opbackup", "com.android.systemui",
    "com.android.packageinstaller", "com.google.android.packageinstaller", "com.android.permissioncontroller",
    "com.google.android.permissioncontroller", "com.android.vending", "org.fdroid.fdroid", "com.aurora.store",
    "com.android.shell", "com.android.providers.settings", "com.android.certinstaller", "com.android.keychain",
    "com.google.android.apps.walletnfcrel", "com.google.android.apps.nbu.paisa.user", "com.google.android.gms",
    "com.termux", "com.termux.api", "com.termux.styling", "com.termux.widget", "com.termux.boot",
    "com.google.android.apps.authenticator2", "com.android.chrome.settings",
})

#: A package containing any of these is refused whatever its exact name.
DENIED_FRAGMENTS = (
    "password", "passwd", "authenticator", "keepass", "bitwarden", "onepassword", "1password", "lastpass",
    "dashlane", "otp", "2fa", "wallet", "bank", "vault", "settings", "terminal", "shell", "adb",
)


def deny_reason(package: str) -> str | None:
    folded = (package or "").strip().casefold()
    if folded in DENIED_PACKAGES:
        return f"{package} is on the hard deny list"
    for fragment in DENIED_FRAGMENTS:
        if fragment in folded:
            return f"{package} looks like a {fragment} app, which is on the hard deny list"
    return None


def allow_file() -> Path:
    from dourmouse.config import user_config_dir

    return user_config_dir() / "phone_driver" / "allowed_packages.json"


def _read() -> list[dict[str, Any]]:
    path = allow_file()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        raise AppDriverError("failed", f"the phone allow list at {path} could not be read ({exc}); nothing is allowed until it is fixed") from exc
    apps = data.get("apps") if isinstance(data, dict) else None
    return [a for a in apps if isinstance(a, dict) and a.get("package")] if isinstance(apps, list) else []


def _write(apps: list[dict[str, Any]]) -> None:
    path = allow_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"version": 1, "apps": apps}, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _expired(entry: dict[str, Any]) -> bool:
    if entry.get("expires_at") is None:
        return False
    try:
        return float(entry["expires_at"]) <= time.time()
    except (TypeError, ValueError):
        return True


def list_allowed() -> list[dict[str, Any]]:
    with _lock:
        now = time.time()
        out = []
        for e in _read():
            if _expired(e):
                continue
            item = dict(e)
            if item.get("expires_at") is not None:
                item["seconds_left"] = max(0, int(float(item["expires_at"]) - now))
            out.append(item)
        return out


def is_allowed(package: str) -> bool:
    folded = (package or "").strip().casefold()
    return any(str(e["package"]).casefold() == folded for e in list_allowed())


def check_drivable(package: str) -> None:
    if not package:
        raise AppDriverError("not_running", "no app is in front on the phone (is the screen off?).")
    reason = deny_reason(package)
    if reason:
        raise AppDriverError("denied", f"{package} can never be driven: {reason}.")
    if not is_allowed(package):
        raise AppDriverError("not_allowed", f"{package} is not on the phone allow list. Only the owner can allow an app; the model cannot.")


def allow(package: str, label: str = "", by: str = "", minutes: float | None = None) -> dict[str, Any]:
    package = check_package(package)
    reason = deny_reason(package)
    if reason:
        raise AppDriverError("denied", f"{package} cannot be allowed: {reason}.")
    expires_at = None
    if minutes is not None:
        try:
            length = float(minutes)
        except (TypeError, ValueError):
            raise AppDriverError("invalid", "minutes must be a number") from None
        if not 1 <= length <= MAX_GRANT_MINUTES:
            raise AppDriverError("invalid", f"a grant lasts between 1 and {MAX_GRANT_MINUTES} minutes")
        expires_at = time.time() + length * 60
    with _lock:
        apps = [e for e in _read() if not _expired(e)]
        entry = next((e for e in apps if str(e["package"]).casefold() == package.casefold()), None)
        if entry is None:
            entry = {"package": package, "label": (label or "")[:60], "added_at": time.time(), "added_by": by or "owner"}
            if expires_at is not None:
                entry["expires_at"] = expires_at
            apps.append(entry)
        elif entry.get("expires_at") is not None and expires_at is not None:
            entry["expires_at"] = expires_at  # a timed grant is renewed; a standing one never becomes timed or the reverse
        _write(apps)
        return dict(entry)


def disallow(package: str) -> bool:
    with _lock:
        apps = _read()
        keep = [e for e in apps if str(e["package"]).casefold() != (package or "").strip().casefold()]
        if len(keep) == len(apps):
            return False
        _write(keep)
        return True
