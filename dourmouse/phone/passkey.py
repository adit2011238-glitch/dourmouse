"""Face ID for a paired phone, through a passkey (WebAuthn) held by the iPhone's Secure Enclave.

Why: the device token from pairing sits in the phone's storage, and approvals are off, so whoever holds an unlocked
phone could drive the Mac. A passkey makes iOS ask for Face ID before the phone can prove it is the paired one.

Flow, per paired device:
1. ``begin(device_id, "register")`` gives a challenge; the page calls ``navigator.credentials.create`` (Face ID);
   ``finish_register`` stores the public key. One passkey per device, and a second registration is refused.
2. Each time the app opens, ``begin(device_id, "login")`` gives a challenge; the page calls
   ``navigator.credentials.get`` (Face ID); ``finish_login`` checks the signature and returns an unlock token.
3. ``unlocked(device_id, token)`` is what ``access.py`` asks on every call. The unlock lasts ``UNLOCK_SECONDS`` after
   the last use, then Face ID is asked again.

Only ES256 (P-256) keys with user verification are accepted, which is what iOS makes. The check follows the WebAuthn
rules: challenge, origin, rp id hash, user present, user verified, signature over authData plus the client data hash.
State lives in ``<workspace>/phone_passkeys.json`` (mode 600). Public keys only; nothing secret is stored.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import struct
import threading
import time
from pathlib import Path
from typing import Any

CHALLENGE_TTL_SECONDS = 120
UNLOCK_SECONDS = 15 * 60
MAX_UNLOCKS_PER_DEVICE = 4

_lock = threading.RLock()
_challenges: dict[str, tuple[str, str, float]] = {}  # challenge -> (device_id, purpose, expires)
_unlocks: dict[str, tuple[str, float]] = {}  # sha256(token) -> (device_id, last_used)


class PasskeyError(Exception):
    """A plain-words reason the passkey step was refused."""


# ---- tiny CBOR reader (enough for WebAuthn: ints, bytes, text, arrays, maps) ----

def _cbor(data: bytes, pos: int = 0, depth: int = 0) -> tuple[Any, int]:
    if depth > 8 or pos >= len(data):
        raise PasskeyError("the passkey data is malformed")
    first = data[pos]
    major, info = first >> 5, first & 0x1F
    pos += 1
    if info < 24:
        arg = info
    elif info in (24, 25, 26, 27):
        size = 1 << (info - 24)
        if pos + size > len(data):
            raise PasskeyError("the passkey data is malformed")
        arg = int.from_bytes(data[pos:pos + size], "big")
        pos += size
    else:
        raise PasskeyError("the passkey data uses a form that is not accepted")
    if major == 0:
        return arg, pos
    if major == 1:
        return -1 - arg, pos
    if major in (2, 3):
        if pos + arg > len(data):
            raise PasskeyError("the passkey data is malformed")
        raw = data[pos:pos + arg]
        return (raw if major == 2 else raw.decode("utf-8", "replace")), pos + arg
    if major == 4:
        if arg > 64:
            raise PasskeyError("the passkey data is malformed")
        items = []
        for _ in range(arg):
            item, pos = _cbor(data, pos, depth + 1)
            items.append(item)
        return items, pos
    if major == 5:
        if arg > 64:
            raise PasskeyError("the passkey data is malformed")
        out: dict[Any, Any] = {}
        for _ in range(arg):
            key, pos = _cbor(data, pos, depth + 1)
            value, pos = _cbor(data, pos, depth + 1)
            out[key] = value
        return out, pos
    raise PasskeyError("the passkey data uses a form that is not accepted")


def _b64u_decode(value: str) -> bytes:
    value = str(value or "")
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


# ---- storage ----

def _path() -> Path:
    from . import pairing

    return pairing._dir() / "phone_passkeys.json"


def _load() -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(_path().read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(data: dict[str, dict[str, Any]]) -> None:
    from dourmouse.state_file import atomic_write_text

    atomic_write_text(_path(), json.dumps(data, indent=2), mode=0o600)


def has_passkey(device_id: str) -> bool:
    with _lock:
        return str(device_id) in _load()


def forget(device_id: str) -> None:
    with _lock:
        data = _load()
        if data.pop(str(device_id), None) is not None:
            _save(data)
        for key in [k for k, (dev, _) in _unlocks.items() if dev == device_id]:
            _unlocks.pop(key, None)


# ---- challenges ----

def begin(device_id: str, purpose: str) -> dict[str, Any]:
    if purpose not in ("register", "login"):
        raise PasskeyError("unknown passkey step")
    with _lock:
        have = has_passkey(device_id)
        if purpose == "register" and have:
            raise PasskeyError("this phone already has a Face ID passkey; unpair it to start over")
        if purpose == "login" and not have:
            raise PasskeyError("this phone has no Face ID passkey yet")
        now = time.time()
        for key in [k for k, (_, _, exp) in _challenges.items() if exp < now]:
            _challenges.pop(key, None)
        challenge = _b64u(secrets.token_bytes(32))
        _challenges[challenge] = (device_id, purpose, now + CHALLENGE_TTL_SECONDS)
    out: dict[str, Any] = {"challenge": challenge}
    if purpose == "login":
        out["credential_id"] = _load()[str(device_id)]["credential_id"]
    return out


def _take_challenge(challenge: str, device_id: str, purpose: str) -> None:
    with _lock:
        entry = _challenges.pop(challenge, None)
    if entry is None or entry[0] != device_id or entry[1] != purpose or entry[2] < time.time():
        raise PasskeyError("that Face ID request expired, try again")


def _client_data(raw: bytes, expected_type: str, device_id: str, purpose: str, rp_id: str) -> None:
    try:
        client = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise PasskeyError("the Face ID answer was malformed") from exc
    if client.get("type") != expected_type:
        raise PasskeyError("the Face ID answer was for something else")
    # The challenge is used up first, so a wrong answer cannot be retried against the same challenge.
    _take_challenge(str(client.get("challenge") or ""), device_id, purpose)
    if client.get("origin") != f"https://{rp_id}":
        raise PasskeyError("the Face ID answer came from the wrong address, open Dourmouse at its https address")


def _auth_data(auth: bytes, rp_id: str) -> tuple[int, int]:
    if len(auth) < 37:
        raise PasskeyError("the Face ID answer was malformed")
    if not hmac.compare_digest(auth[:32], hashlib.sha256(rp_id.encode()).digest()):
        raise PasskeyError("the Face ID answer was for a different site")
    flags = auth[32]
    if not flags & 0x01:
        raise PasskeyError("Face ID was not confirmed")
    if not flags & 0x04:
        raise PasskeyError("Face ID was skipped; the passkey must be used with Face ID")
    return flags, struct.unpack(">I", auth[33:37])[0]


# ---- register ----

def finish_register(device_id: str, rp_id: str, client_data_json: str, attestation_object: str) -> None:
    from cryptography.hazmat.primitives.asymmetric import ec

    raw_client = _b64u_decode(client_data_json)
    _client_data(raw_client, "webauthn.create", device_id, "register", rp_id)
    attestation, _ = _cbor(_b64u_decode(attestation_object))
    if not isinstance(attestation, dict) or not isinstance(attestation.get("authData"), bytes):
        raise PasskeyError("the Face ID answer was malformed")
    auth = attestation["authData"]
    flags, _count = _auth_data(auth, rp_id)
    if not flags & 0x40 or len(auth) < 55:
        raise PasskeyError("the phone did not send a passkey")
    cred_len = int.from_bytes(auth[53:55], "big")
    credential_id = auth[55:55 + cred_len]
    key, _ = _cbor(auth, 55 + cred_len)
    if not (isinstance(key, dict) and key.get(1) == 2 and key.get(3) == -7 and key.get(-1) == 1):
        raise PasskeyError("only P-256 passkeys are accepted")
    x, y = key.get(-2), key.get(-3)
    if not (isinstance(x, bytes) and isinstance(y, bytes) and len(x) == 32 and len(y) == 32):
        raise PasskeyError("the passkey key was malformed")
    try:
        ec.EllipticCurvePublicNumbers(int.from_bytes(x, "big"), int.from_bytes(y, "big"), ec.SECP256R1()).public_key()
    except ValueError as exc:
        raise PasskeyError("the passkey key was not valid") from exc
    with _lock:
        data = _load()
        if str(device_id) in data:
            raise PasskeyError("this phone already has a Face ID passkey")
        data[str(device_id)] = {
            "credential_id": _b64u(credential_id), "x": _b64u(x), "y": _b64u(y),
            "sign_count": 0, "created": time.time(),
        }
        _save(data)


# ---- login ----

def finish_login(device_id: str, rp_id: str, credential_id: str, client_data_json: str,
                 authenticator_data: str, signature: str) -> str:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec

    with _lock:
        record = _load().get(str(device_id))
    if record is None:
        raise PasskeyError("this phone has no Face ID passkey yet")
    if not hmac.compare_digest(str(record["credential_id"]), str(credential_id or "")):
        raise PasskeyError("that is not this phone's passkey")
    raw_client = _b64u_decode(client_data_json)
    _client_data(raw_client, "webauthn.get", device_id, "login", rp_id)
    auth = _b64u_decode(authenticator_data)
    _flags, count = _auth_data(auth, rp_id)
    pub = ec.EllipticCurvePublicNumbers(
        int.from_bytes(_b64u_decode(record["x"]), "big"), int.from_bytes(_b64u_decode(record["y"]), "big"),
        ec.SECP256R1()).public_key()
    try:
        pub.verify(_b64u_decode(signature), auth + hashlib.sha256(raw_client).digest(), ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, ValueError) as exc:
        raise PasskeyError("Face ID could not be verified") from exc
    with _lock:
        data = _load()
        stored = int(data[str(device_id)].get("sign_count", 0))
        if count and stored and count <= stored:
            raise PasskeyError("this passkey looks copied, so it was refused")
        data[str(device_id)]["sign_count"] = max(count, stored)
        _save(data)
        token = secrets.token_urlsafe(32)
        mine = sorted((v[1], k) for k, v in _unlocks.items() if v[0] == device_id)
        for _, old in mine[:max(0, len(mine) - MAX_UNLOCKS_PER_DEVICE + 1)]:
            _unlocks.pop(old, None)
        _unlocks[hashlib.sha256(token.encode()).hexdigest()] = (device_id, time.time())
    return token


def unlocked(device_id: str, token: str) -> bool:
    """True when ``token`` is a live Face ID unlock for ``device_id``. Using it extends it."""
    token = str(token or "")
    if not 20 <= len(token) <= 128:
        return False
    key = hashlib.sha256(token.encode()).hexdigest()
    with _lock:
        entry = _unlocks.get(key)
        if entry is None or entry[0] != device_id:
            return False
        if time.time() - entry[1] > UNLOCK_SECONDS:
            _unlocks.pop(key, None)
            return False
        _unlocks[key] = (device_id, time.time())
    return True


def lock(device_id: str) -> None:
    """Forget every unlock for this phone, so Face ID is asked again."""
    with _lock:
        for key in [k for k, (dev, _) in _unlocks.items() if dev == device_id]:
            _unlocks.pop(key, None)


def _reset_for_tests() -> None:
    with _lock:
        _challenges.clear()
        _unlocks.clear()
