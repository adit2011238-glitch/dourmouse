"""Per-phone pairing for Mobile Dourmouse.

Why not the shared access token: it opens every route to whoever holds it, and a phone is the device most likely to
be lost. Here each phone gets its own token, shown once, stored only as a hash, with a name, and revocable on its own.

Flow:
1. The owner (on the Mac) starts pairing: ``start_pairing()`` returns a 9 digit code valid for 5 minutes, one use.
2. The phone sends the code and a name to ``finish_pairing()``. Five wrong codes in a row cancel every open code and
   lock pairing for a minute, so the code cannot be guessed across the network.
3. The phone keeps the returned token and sends it as ``Authorization: Device <token>``. ``authenticate()`` finds the
   device by the token's SHA-256, in constant time over the stored hashes.
4. ``revoke(id)`` or ``revoke_all()`` ends access at once. Every pairing, refusal and revoke is written to an audit log.

State lives in ``<workspace>/phone_devices.json`` (mode 600) and ``phone_audit.log``. Open codes are kept as hashes in ``phone_codes.json`` so the command line and the server share them.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import threading
import time
from pathlib import Path
from typing import Any

CODE_TTL_SECONDS = 300
MAX_FAILURES = 5
LOCKOUT_SECONDS = 60
MAX_DEVICES = 8
NAME_MAX = 40

_lock = threading.RLock()
_failures = 0
_locked_until = 0.0


class PairingError(Exception):
    """A refusal with a message safe to show the phone."""


def _dir() -> Path:
    from dourmouse.config import workspace_dir

    return Path(workspace_dir())


def _devices_path() -> Path:
    return _dir() / "phone_devices.json"


def _audit_path() -> Path:
    return _dir() / "phone_audit.log"


def _codes_path() -> Path:
    return _dir() / "phone_codes.json"


def _load_codes() -> dict[str, float]:
    """Open codes as {sha256(code): expiry epoch}, expired ones dropped. A file, so the command line and the
    server (two processes) share them; only hashes are kept."""
    from dourmouse.state_file import load_json_or_aside

    value, _note = load_json_or_aside(_codes_path(), dict)
    now = time.time()
    return {h: float(exp) for h, exp in (value or {}).items() if float(exp) > now}


def _save_codes(codes: dict[str, float]) -> None:
    from dourmouse.state_file import atomic_write_text

    atomic_write_text(_codes_path(), json.dumps(codes), mode=0o600)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def audit(event: str, **fields: Any) -> None:
    """Append one line. Never raises, and never receives a token or a code."""
    try:
        line = json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": event, **fields}, sort_keys=True)
        path = _audit_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def _load() -> list[dict[str, Any]]:
    from dourmouse.state_file import load_json_or_aside

    value, _note = load_json_or_aside(_devices_path(), list)
    return value or []


def _save(devices: list[dict[str, Any]]) -> None:
    from dourmouse.state_file import atomic_write_text

    atomic_write_text(_devices_path(), json.dumps(devices, indent=2), mode=0o600)


def start_pairing() -> dict[str, Any]:
    """A fresh one-time code. Older unused codes stay valid until they expire."""
    with _lock:
        codes = _load_codes()
        code = f"{secrets.randbelow(10**9):09d}"
        codes[_hash(code)] = time.time() + CODE_TTL_SECONDS
        _save_codes(codes)
    audit("pairing_started")
    return {"code": code, "expires_in": CODE_TTL_SECONDS}


def finish_pairing(code: str, name: str) -> dict[str, Any]:
    """Trade a valid code for a device token. Raises PairingError otherwise."""
    global _failures, _locked_until
    code = "".join(ch for ch in str(code or "") if ch.isdigit())
    name = " ".join(str(name or "").split())[:NAME_MAX] or "Phone"
    with _lock:
        now = time.monotonic()
        if now < _locked_until:
            audit("pairing_refused", reason="locked")
            raise PairingError("too many wrong codes, wait a minute and start pairing again on the Mac")
        codes = _load_codes()
        digest = _hash(code)
        match = next((h for h in codes if hmac.compare_digest(h, digest)), None)
        if match is None or len(code) != 9:
            _failures += 1
            audit("pairing_refused", reason="bad_code", failures=_failures)
            if _failures >= MAX_FAILURES:
                _save_codes({})
                _failures = 0
                _locked_until = now + LOCKOUT_SECONDS
                audit("pairing_locked")
            raise PairingError("that code is wrong or has expired")
        del codes[match]
        _save_codes(codes)
        _failures = 0
        devices = _load()
        if sum(1 for d in devices if not d.get("revoked")) >= MAX_DEVICES:
            audit("pairing_refused", reason="too_many_devices")
            raise PairingError(f"{MAX_DEVICES} phones are already paired; revoke one on the Mac first")
        token = secrets.token_urlsafe(32)
        device = {
            "id": secrets.token_hex(4), "name": name, "token_hash": _hash(token),
            "created": time.time(), "last_seen": 0.0, "revoked": False,
        }
        devices.append(device)
        _save(devices)
    audit("paired", device=device["id"], name=name)
    return {"device_id": device["id"], "token": token, "name": name}


def authenticate(token: str) -> dict[str, Any] | None:
    """The public record of the live device holding ``token``, or None."""
    token = str(token or "").strip()
    if not 20 <= len(token) <= 128:
        return None
    digest = _hash(token)
    with _lock:
        found = None
        for d in _load():
            if hmac.compare_digest(str(d.get("token_hash", "")), digest) and not d.get("revoked"):
                found = d
        if found is None:
            return None
        if time.time() - float(found.get("last_seen") or 0) > 60:
            devices = _load()
            for d in devices:
                if d.get("id") == found["id"]:
                    d["last_seen"] = time.time()
            try:
                _save(devices)
            except OSError:
                pass
    return _public(found)


def _public(d: dict[str, Any]) -> dict[str, Any]:
    return {k: d.get(k) for k in ("id", "name", "created", "last_seen", "revoked")}


def list_devices() -> list[dict[str, Any]]:
    with _lock:
        return [_public(d) for d in _load() if not d.get("revoked")]


def revoke(device_id: str) -> bool:
    with _lock:
        devices = _load()
        hit = False
        for d in devices:
            if d.get("id") == device_id and not d.get("revoked"):
                d["revoked"] = True
                hit = True
        if hit:
            _save(devices)
    if hit:
        audit("revoked", device=device_id)
    return hit


def revoke_all() -> int:
    with _lock:
        devices = _load()
        n = 0
        for d in devices:
            if not d.get("revoked"):
                d["revoked"] = True
                n += 1
        if n:
            _save(devices)
        _save_codes({})
    audit("revoked_all", count=n)
    return n


def _reset_for_tests() -> None:
    global _failures, _locked_until
    with _lock:
        _failures = 0
        _locked_until = 0.0
