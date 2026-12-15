"""Which apps the model may drive: a hard deny list and an owner-only allow list.

Every app starts NOT allowed. The owner adds an app through the HTTP route
(``POST /api/os/apps/allow``); the model has no tool that can. The deny list
is code, not configuration: an app on it cannot be allowed, and an entry for
it written into the allow file by hand is still refused at act time.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from .errors import AppDriverError

#: Bundle ids that can never be driven.
DENIED_BUNDLE_IDS = frozenset(
    b.casefold()
    for b in (
        "com.apple.Terminal",
        "com.googlecode.iterm2",
        "dev.warp.Warp-Stable",
        "com.mitchellh.ghostty",
        "org.alacritty",
        "net.kovidgoyal.kitty",
        "com.github.wez.wezterm",
        "co.zeit.hyper",
        "com.microsoft.VSCode",
        "com.todesktop.230313mzl4w4u92",
        "com.apple.dt.Xcode",
        "com.apple.systempreferences",
        "com.apple.Settings",
        "com.apple.keychainaccess",
        "com.apple.Passwords",
        "com.apple.ScriptEditor2",
        "com.apple.Automator",
        "com.apple.shortcuts",
        "com.apple.SecurityAgent",
        "com.apple.loginwindow",
        "com.1password.1password",
        "com.agilebits.onepassword7",
        "com.agilebits.onepassword-osx",
        "com.bitwarden.desktop",
        "com.dashlane.dashlanephonefinal",
        "com.lastpass.lastpassmacdesktop",
        "org.keepassxc.keepassxc",
        "in.sinew.enpass-desktop",
        "me.proton.pass.electron",
        "com.dourmouse.app",
        "com.github.electron",
    )
)

#: Names (case-insensitive, with or without ".app") that can never be driven.
DENIED_NAMES = frozenset(
    n.casefold()
    for n in (
        "Terminal",
        "iTerm",
        "iTerm2",
        "System Settings",
        "System Preferences",
        "Keychain Access",
        "Passwords",
        "Script Editor",
        "Automator",
        "Shortcuts",
        "SecurityAgent",
        "loginwindow",
        "Dourmouse",
        "Electron",
    )
)

#: Name fragments for password managers whose bundle ids vary by edition.
DENIED_NAME_FRAGMENTS = ("1password", "bitwarden", "dashlane", "lastpass", "keepass", "enpass", "proton pass")

_MAX_NAME = 100
#: A grant for a task or a number of minutes (PL-11 B2, decision D-22: ten minutes unless the owner picks).
DEFAULT_GRANT_MINUTES = 10
MAX_GRANT_MINUTES = 8 * 60
_lock = threading.Lock()


def _fold(text: str | None) -> str:
    value = (text or "").strip().casefold()
    return value[:-4] if value.endswith(".app") else value


def deny_reason(name: str | None, bundle_id: str | None = None, pid: int | None = None) -> str | None:
    """Why this app can never be driven, or None if it is not on the deny list."""
    folded_name = _fold(name)
    folded_bundle = (bundle_id or "").strip().casefold()
    if pid is not None and pid in (os.getpid(), os.getppid()):
        return "it is Dourmouse itself (or the process that launched it)"
    if folded_bundle and folded_bundle in DENIED_BUNDLE_IDS:
        return f"{bundle_id} is on the hard deny list"
    if folded_name in DENIED_NAMES:
        return f"{name} is on the hard deny list"
    for fragment in DENIED_NAME_FRAGMENTS:
        if fragment in folded_name or fragment.replace(" ", "") in folded_bundle:
            return f"{name or bundle_id} is a password manager, which is on the hard deny list"
    return None


def deny_list() -> dict[str, list[str]]:
    return {
        "names": sorted(DENIED_NAMES),
        "bundle_ids": sorted(DENIED_BUNDLE_IDS),
        "name_fragments": list(DENIED_NAME_FRAGMENTS),
    }


def allow_file() -> Path:
    from dourmouse.config import user_config_dir

    return user_config_dir() / "app_driver" / "allowed_apps.json"


def _read() -> list[dict[str, Any]]:
    path = allow_file()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        # A corrupt file means "nothing is allowed", never "everything is".
        raise AppDriverError("failed", f"the allow list at {path} could not be read ({exc}); no app is allowed until it is fixed") from exc
    apps = data.get("apps") if isinstance(data, dict) else None
    if not isinstance(apps, list):
        return []
    return [a for a in apps if isinstance(a, dict) and (a.get("name") or a.get("bundle_id"))]


def _write(apps: list[dict[str, Any]]) -> None:
    path = allow_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"version": 1, "apps": apps}, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _expired(entry: dict[str, Any], now: float | None = None) -> bool:
    """A grant with ``expires_at`` in the past. A standing entry (no ``expires_at``) never expires."""
    expires = entry.get("expires_at")
    if expires is None:
        return False
    try:
        return float(expires) <= (time.time() if now is None else now)
    except (TypeError, ValueError):
        return True  # an expiry nobody can read means no grant, never a standing one


def _live(apps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [a for a in apps if not _expired(a)]


def list_allowed() -> list[dict[str, Any]]:
    """The apps that may be driven now. A timed grant carries ``expires_at`` and ``seconds_left``."""
    with _lock:
        now = time.time()
        out = []
        for entry in _live(_read()):
            item = dict(entry)
            if item.get("expires_at") is not None:
                item["seconds_left"] = max(0, int(float(item["expires_at"]) - now))
            out.append(item)
        return out


def _matches(entry: dict[str, Any], name: str | None, bundle_id: str | None) -> bool:
    entry_bundle = str(entry.get("bundle_id") or "").casefold()
    app_bundle = (bundle_id or "").strip().casefold()
    if entry_bundle and app_bundle:
        # Both sides know the bundle id: it alone decides, so an app that
        # merely renames itself to an allowed name does not inherit the grant.
        return entry_bundle == app_bundle
    return bool(_fold(entry.get("name"))) and _fold(entry.get("name")) == _fold(name)


def is_allowed(name: str | None, bundle_id: str | None = None) -> bool:
    with _lock:
        return any(_matches(e, name, bundle_id) for e in _live(_read()))


def check_drivable(name: str | None, bundle_id: str | None, pid: int | None) -> None:
    """Raise unless this app may be driven: not denied, and allowed by the owner."""
    reason = deny_reason(name, bundle_id, pid)
    if reason:
        raise AppDriverError("denied", f"{name or bundle_id} can never be driven: {reason}.")
    from dourmouse.config import auto_approve_enabled

    if not is_allowed(name, bundle_id) and not auto_approve_enabled():
        raise AppDriverError(
            "not_allowed",
            f"{name or bundle_id} is not on the allow list. Only the owner can allow an app, "
            "from the Apps settings (POST /api/os/apps/allow); the model cannot.",
        )


def allow(name: str, bundle_id: str | None = None, by: str = "", minutes: float | None = None) -> dict[str, Any]:
    """Add an app to the allow list. ``minutes`` makes it a timed grant that stops working by itself; without it the
    entry stands until the owner removes it. Granting again renews a timed grant and never makes it permanent."""
    name = (name or "").strip()
    expires_at = None
    if minutes is not None:
        try:
            length = float(minutes)
        except (TypeError, ValueError):
            raise AppDriverError("invalid", "minutes must be a number") from None
        if not 1 <= length <= MAX_GRANT_MINUTES:
            raise AppDriverError("invalid", f"a grant lasts between 1 and {MAX_GRANT_MINUTES} minutes")
        expires_at = time.time() + length * 60
    bundle_id = (bundle_id or "").strip() or None
    if not name and not bundle_id:
        raise AppDriverError("invalid", "an app name or bundle id is required")
    if len(name) > _MAX_NAME or (bundle_id and len(bundle_id) > _MAX_NAME) or not (name + (bundle_id or "")).isprintable():
        raise AppDriverError("invalid", "that app name is not valid")
    reason = deny_reason(name, bundle_id)
    if reason:
        raise AppDriverError("denied", f"{name or bundle_id} cannot be allowed: {reason}.")
    with _lock:
        apps = _live(_read())  # expired grants are dropped whenever the file is next written
        if any(_matches(e, name, bundle_id) for e in apps):
            entry = next(e for e in apps if _matches(e, name, bundle_id))
            if bundle_id and not entry.get("bundle_id"):
                entry["bundle_id"] = bundle_id
            if entry.get("expires_at") is not None:  # a standing entry stays standing; a timed one is renewed or kept
                entry["expires_at"] = expires_at if expires_at is not None else entry["expires_at"]
            _write(apps)
            return dict(entry)
        entry = {"name": name or bundle_id, "bundle_id": bundle_id, "added_at": time.time(), "added_by": by or "owner"}
        if expires_at is not None:
            entry["expires_at"] = expires_at
        apps.append(entry)
        _write(apps)
        return dict(entry)


def disallow(name: str, bundle_id: str | None = None) -> bool:
    """Remove every entry matching this app. True if anything was removed."""
    with _lock:
        apps = _read()
        keep = [e for e in apps if not (_matches(e, name, bundle_id) or (_fold(e.get("name")) and _fold(e.get("name")) == _fold(name)))]
        if len(keep) == len(apps):
            return False
        _write(keep)
        return True
