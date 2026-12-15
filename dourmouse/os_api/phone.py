"""Backend for Mobile Dourmouse (the paired phone).

Owner routes, from the Mac (the owner gate covers ``/api/phone/admin/``):

* ``POST /api/phone/admin/pair/start``: a one-time pairing code and the addresses the phone can open.
* ``GET  /api/phone/admin/devices``: the paired phones.
* ``POST /api/phone/admin/revoke {id}`` and ``/revoke_all``.
* ``GET  /api/phone/admin/transcript[?device=ID]``: what was said from each phone, for the iPhone screen on the Mac.
  Not in the phone's allowed list, so a phone token cannot read it (``phone/access.py``).

Phone routes (the phone's own ``Authorization: Device <token>`` opens exactly the list in ``phone/access.py``):

* ``POST /api/phone/pair/finish {code, name}``: no login, trades the code for a device token.
* ``GET  /api/phone/me``, ``POST /api/phone/unpair``.
* ``POST /api/phone/passkey/begin {purpose}``, ``/register``, ``/login``, ``/api/phone/lock``: Face ID (see phone/passkey.py).
* ``POST /api/phone/look {photo_b64, question}``: camera eyes, answers about the photo in plain words.
"""

from __future__ import annotations

import base64
import binascii
import threading
import time
from typing import Any

from dourmouse.phone import eyes, pairing, passkey, transcript

from . import ApiError, Request, route

_LOOK_GAP_SECONDS = 3.0
_last_look: dict[str, float] = {}
_look_lock = threading.Lock()


def _device_id(req: Request) -> str:
    user = req.user or ""
    if not user.startswith("phone:"):
        raise ApiError(401, "this needs a paired phone")
    return user[len("phone:"):]


def _is_loopback(host: str) -> bool:
    return host in ("127.0.0.1", "::1", "localhost", "")


@route("POST", "/api/phone/admin/pair/start")
def pair_start(req: Request) -> tuple[int, dict[str, Any]]:
    from dourmouse import mobile_link

    started = pairing.start_pairing()
    address = req.server.server_address
    host, port = (address[0], int(address[1])) if isinstance(address, tuple) else ("", 0)
    found = mobile_link.detect_addresses()
    urls = [f"http://{ip}:{port}/phone" for ip in found.get("lan", [])]
    return 200, {
        "ok": True, **started, "urls": urls, "port": port,
        "reachable_from_phone": not _is_loopback(str(host)),
        "note": "" if not _is_loopback(str(host)) else
        "Dourmouse is listening on this Mac only. Run python -m dourmouse.mobile_link once, then restart Dourmouse, so a phone can reach it.",
    }


@route("GET", "/api/phone/admin/devices")
def devices(req: Request) -> tuple[int, dict[str, Any]]:
    return 200, {"ok": True, "devices": pairing.list_devices()}


@route("POST", "/api/phone/admin/revoke")
def revoke(req: Request) -> tuple[int, dict[str, Any]]:
    device_id = str(req.body.get("id") or "").strip()
    if not device_id:
        raise ApiError(400, "id is required")
    if not pairing.revoke(device_id):
        raise ApiError(404, "no such phone")
    return 200, {"ok": True}


@route("POST", "/api/phone/admin/revoke_all")
def revoke_all(req: Request) -> tuple[int, dict[str, Any]]:
    return 200, {"ok": True, "revoked": pairing.revoke_all()}


@route("POST", "/api/phone/pair/finish")
def pair_finish(req: Request) -> tuple[int, dict[str, Any]]:
    try:
        done = pairing.finish_pairing(str(req.body.get("code") or ""), str(req.body.get("name") or ""))
    except pairing.PairingError as exc:
        raise ApiError(403, str(exc)) from exc
    return 200, {"ok": True, **done}


@route("GET", "/api/phone/me")
def me(req: Request) -> tuple[int, dict[str, Any]]:
    device_id = _device_id(req)
    mine = next((d for d in pairing.list_devices() if d["id"] == device_id), None)
    if mine is not None:
        mine = {**mine, "passkey": passkey.has_passkey(device_id)}
    return 200, {"ok": True, "device": mine}


@route("POST", "/api/phone/unpair")
def unpair(req: Request) -> tuple[int, dict[str, Any]]:
    pairing.revoke(_device_id(req))
    return 200, {"ok": True}


@route("POST", "/api/phone/look")
def look(req: Request) -> tuple[int, dict[str, Any]]:
    device_id = _device_id(req)
    with _look_lock:
        now = time.monotonic()
        if now - _last_look.get(device_id, -1e9) < _LOOK_GAP_SECONDS:
            raise ApiError(429, "one photo at a time, wait a moment")
        _last_look[device_id] = now
    try:
        data = base64.b64decode(str(req.body.get("photo_b64") or ""), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ApiError(400, "the photo did not arrive intact") from exc
    try:
        answer = eyes.look(data, str(req.body.get("question") or ""))
    except eyes.EyesError as exc:
        raise ApiError(422, str(exc)) from exc
    pairing.audit("look", device=device_id, bytes=len(data))
    return 200, {"ok": True, "answer": answer}


def _rp_id(req: Request) -> str:
    """The https host name the phone opened, without a port. A passkey is tied to it."""
    host = (req.host or "").strip().lower()
    host = host[1:].split("]")[0] if host.startswith("[") else host.split(":")[0]
    if not host or host.replace(".", "").isdigit():
        raise ApiError(400, "open Dourmouse at its https name (tailscale serve), not at an IP address; Face ID needs it")
    return host


def _passkey_call(func, *args):
    try:
        return func(*args)
    except passkey.PasskeyError as exc:
        pairing.audit("passkey_refused", reason=str(exc))
        raise ApiError(403, str(exc)) from exc
    except ImportError as exc:
        raise ApiError(503, "Face ID needs the cryptography package on the Mac; run pip install cryptography") from exc


@route("POST", "/api/phone/passkey/begin")
def passkey_begin(req: Request) -> tuple[int, dict[str, Any]]:
    device_id = _device_id(req)
    rp_id = _rp_id(req)  # refuse an IP-address host before issuing a challenge
    out = _passkey_call(passkey.begin, device_id, str(req.body.get("purpose") or ""))
    if req.body.get("purpose") == "register":
        out.update(user_id=device_id)
    return 200, {"ok": True, **out, "rp_id": rp_id}


@route("POST", "/api/phone/passkey/register")
def passkey_register(req: Request) -> tuple[int, dict[str, Any]]:
    device_id = _device_id(req)
    body = req.body
    _passkey_call(passkey.finish_register, device_id, _rp_id(req),
                  str(body.get("client_data_json") or ""), str(body.get("attestation_object") or ""))
    pairing.audit("passkey_registered", device=device_id)
    return 200, {"ok": True}


@route("POST", "/api/phone/passkey/login")
def passkey_login(req: Request) -> tuple[int, dict[str, Any]]:
    device_id = _device_id(req)
    body = req.body
    unlock = _passkey_call(passkey.finish_login, device_id, _rp_id(req), str(body.get("credential_id") or ""),
                           str(body.get("client_data_json") or ""), str(body.get("authenticator_data") or ""),
                           str(body.get("signature") or ""))
    pairing.audit("unlocked", device=device_id)
    return 200, {"ok": True, "unlock": unlock, "valid_for": passkey.UNLOCK_SECONDS}


@route("POST", "/api/phone/lock")
def phone_lock(req: Request) -> tuple[int, dict[str, Any]]:
    passkey.lock(_device_id(req))
    return 200, {"ok": True}


@route("GET", "/api/phone/admin/transcript")
def phone_transcript(req: Request) -> tuple[int, dict[str, Any]]:
    if (req.user or "").startswith("phone:"):
        raise ApiError(403, "the conversation is for the Mac")
    return 200, transcript.read(req.arg("device").strip())


@route("GET", "/api/phone/transcript")
def phone_own_transcript(req: Request) -> tuple[int, dict[str, Any]]:
    """This phone's conversation (device id from its token). There is no way to ask for another phone's."""
    try:
        since = int(req.arg("since") or 0)
    except ValueError:
        since = 0
    return 200, transcript.read_own(_device_id(req), max(since, 0))
