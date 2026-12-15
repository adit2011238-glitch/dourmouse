"""Face ID passkey for a paired phone: registration, login, and what the route gate does with it."""

from __future__ import annotations

import base64
import hashlib
import json
import struct

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from dourmouse.phone import access, pairing, passkey

RP = "mac.tail1234.ts.net"


def b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def cbor(value) -> bytes:
    def head(major: int, n: int) -> bytes:
        if n < 24:
            return bytes([major << 5 | n])
        if n < 256:
            return bytes([major << 5 | 24, n])
        return bytes([major << 5 | 25]) + n.to_bytes(2, "big")

    if isinstance(value, bool):
        raise TypeError
    if isinstance(value, int):
        return head(0, value) if value >= 0 else head(1, -1 - value)
    if isinstance(value, bytes):
        return head(2, len(value)) + value
    if isinstance(value, str):
        raw = value.encode()
        return head(3, len(raw)) + raw
    if isinstance(value, dict):
        return head(5, len(value)) + b"".join(cbor(k) + cbor(v) for k, v in value.items())
    raise TypeError(type(value))


class Phone:
    """A stand-in for the iPhone's Secure Enclave."""

    def __init__(self) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred = b"cred-id-0123456789"
        self.count = 0

    def _client(self, kind: str, challenge: str, origin: str | None = None) -> bytes:
        return json.dumps({"type": kind, "challenge": challenge, "origin": origin or f"https://{RP}"}).encode()

    def register(self, challenge: str, *, flags: int = 0x45, origin: str | None = None) -> tuple[str, str]:
        nums = self.key.public_key().public_numbers()
        cose = cbor({1: 2, 3: -7, -1: 1, -2: nums.x.to_bytes(32, "big"), -3: nums.y.to_bytes(32, "big")})
        auth = (hashlib.sha256(RP.encode()).digest() + bytes([flags]) + struct.pack(">I", 0) + b"\0" * 16
                + len(self.cred).to_bytes(2, "big") + self.cred + cose)
        obj = cbor({"fmt": "none", "attStmt": {}, "authData": auth})
        return b64u(self._client("webauthn.create", challenge, origin)), b64u(obj)

    def login(self, challenge: str, *, flags: int = 0x05, origin: str | None = None, bump: bool = True) -> dict:
        if bump:
            self.count += 1
        auth = hashlib.sha256(RP.encode()).digest() + bytes([flags]) + struct.pack(">I", self.count)
        client = self._client("webauthn.get", challenge, origin)
        sig = self.key.sign(auth + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return {"credential_id": b64u(self.cred), "client_data_json": b64u(client),
                "authenticator_data": b64u(auth), "signature": b64u(sig)}


@pytest.fixture(autouse=True)
def fresh(monkeypatch, tmp_path):
    monkeypatch.setenv("DOURMOUSE_WORKSPACE", str(tmp_path / "ws"))
    pairing._reset_for_tests()
    passkey._reset_for_tests()
    yield
    pairing._reset_for_tests()
    passkey._reset_for_tests()


def paired():
    done = pairing.finish_pairing(pairing.start_pairing()["code"], "iPhone")
    return done["device_id"], done["token"]


def enrol(device_id: str, phone: Phone) -> None:
    chal = passkey.begin(device_id, "register")["challenge"]
    passkey.finish_register(device_id, RP, *phone.register(chal))


def unlock(device_id: str, phone: Phone) -> str:
    chal = passkey.begin(device_id, "login")["challenge"]
    return passkey.finish_login(device_id, RP, **phone.login(chal))


def test_register_then_login_gives_an_unlock():
    dev, _ = paired()
    phone = Phone()
    enrol(dev, phone)
    assert passkey.has_passkey(dev)
    token = unlock(dev, phone)
    assert passkey.unlocked(dev, token)
    assert not passkey.unlocked("someone-else", token)


def test_second_registration_is_refused():
    dev, _ = paired()
    enrol(dev, Phone())
    with pytest.raises(passkey.PasskeyError, match="already"):
        passkey.begin(dev, "register")


def test_login_without_passkey_is_refused():
    dev, _ = paired()
    with pytest.raises(passkey.PasskeyError):
        passkey.begin(dev, "login")


@pytest.mark.parametrize("flags", [0x41, 0x44])  # user not present, user not verified (no Face ID)
def test_registration_needs_face_id_and_presence(flags):
    dev, _ = paired()
    chal = passkey.begin(dev, "register")["challenge"]
    with pytest.raises(passkey.PasskeyError):
        passkey.finish_register(dev, RP, *Phone().register(chal, flags=flags))


def test_login_without_user_verification_is_refused():
    dev, _ = paired()
    phone = Phone()
    enrol(dev, phone)
    chal = passkey.begin(dev, "login")["challenge"]
    with pytest.raises(passkey.PasskeyError, match="Face ID"):
        passkey.finish_login(dev, RP, **phone.login(chal, flags=0x01))


def test_wrong_origin_challenge_reuse_and_other_key_are_refused():
    dev, _ = paired()
    phone = Phone()
    enrol(dev, phone)
    chal = passkey.begin(dev, "login")["challenge"]
    with pytest.raises(passkey.PasskeyError):
        passkey.finish_login(dev, RP, **phone.login(chal, origin="https://evil.example"))
    # the challenge was used up by the failed try, so even a right answer now is refused
    with pytest.raises(passkey.PasskeyError, match="expired"):
        passkey.finish_login(dev, RP, **phone.login(chal))
    chal = passkey.begin(dev, "login")["challenge"]
    thief = Phone()
    with pytest.raises(passkey.PasskeyError, match="verified"):
        passkey.finish_login(dev, RP, **thief.login(chal))


def test_copied_passkey_with_a_stale_counter_is_refused():
    dev, _ = paired()
    phone = Phone()
    enrol(dev, phone)
    unlock(dev, phone)
    unlock(dev, phone)
    phone.count = 1
    chal = passkey.begin(dev, "login")["challenge"]
    with pytest.raises(passkey.PasskeyError, match="copied"):
        passkey.finish_login(dev, RP, **phone.login(chal, bump=False))


def test_unlock_expires(monkeypatch):
    dev, _ = paired()
    phone = Phone()
    enrol(dev, phone)
    token = unlock(dev, phone)
    real = passkey.time.time
    monkeypatch.setattr(passkey.time, "time", lambda: real() + passkey.UNLOCK_SECONDS + 5)
    assert not passkey.unlocked(dev, token)


def test_gate_a_phone_with_a_passkey_needs_the_unlock_header():
    dev, token = paired()
    headers = {"Authorization": f"Device {token}"}
    assert access.device_for_request(headers, "POST", "/api/chat")  # no passkey yet: unchanged behaviour
    phone = Phone()
    enrol(dev, phone)
    assert access.device_for_request(headers, "POST", "/api/chat") is None
    assert access.device_for_request(headers, "POST", "/api/confirm") is None
    assert access.device_for_request(headers, "GET", "/api/phone/me")  # a locked phone can still say who it is
    assert access.device_for_request(headers, "POST", "/api/phone/passkey/login")
    unlocked = {**headers, "X-Unlock": unlock(dev, phone)}
    for method, path in (("POST", "/api/chat"), ("POST", "/api/confirm"), ("GET", "/api/attention"),
                         ("GET", "/api/confirm/details")):
        assert access.device_for_request(unlocked, method, path)
    assert access.device_for_request(unlocked, "POST", "/api/settings/auto_approve") is None
    passkey.lock(dev)
    assert access.device_for_request(unlocked, "POST", "/api/chat") is None


# ---- through the real server, the way tailscale serve reaches it ----------------

@pytest.fixture
def server(monkeypatch, tmp_path):
    import threading

    monkeypatch.setenv("DOURMOUSE_CONFIG_DIR", str(tmp_path / "cfg"))
    from dourmouse.general_roster import build_general_registry
    from dourmouse.webui import run_server

    srv = run_server(build_general_registry(), port=0, client=None, config=None)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=2)


def call(srv, method, path, body=None, headers=None):
    import http.client

    conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=20)
    conn.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers or {})
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    try:
        return resp.status, json.loads(raw or b"{}")
    except ValueError:
        return resp.status, raw


def test_a_request_forwarded_by_tailscale_serve_is_not_treated_as_the_owner(server):
    """tailscale serve connects from 127.0.0.1; the forwarding headers must take the loopback pass away."""
    assert call(server, "GET", "/api/attention")[0] == 200  # the app on this Mac: unchanged
    proxied = {"Tailscale-User-Login": "adit@example.com", "X-Forwarded-For": "100.64.0.9", "Host": RP}
    assert call(server, "GET", "/api/attention", headers=proxied)[0] == 401
    assert call(server, "GET", "/api/attention", headers={**proxied, "Authorization": "Bearer "})[0] == 401
    assert call(server, "GET", "/api/attention", headers={**proxied, "Cookie": "dourmouse_session="})[0] == 401
    assert call(server, "POST", "/api/settings/auto_approve", {}, headers=proxied)[0] in (401, 403)


def test_a_paired_iphone_through_the_proxy_needs_face_id_for_everything_but_unlocking(server):
    started = call(server, "POST", "/api/phone/admin/pair/start", {})[1]
    done = call(server, "POST", "/api/phone/pair/finish", {"code": started["code"], "name": "iPhone"})[1]
    base = {"Tailscale-User-Login": "adit@example.com", "X-Forwarded-For": "100.64.0.9", "Host": RP,
            "Authorization": f"Device {done['token']}"}
    assert call(server, "GET", "/api/attention", headers=base)[0] == 200  # no passkey yet: token alone works
    phone = Phone()
    status, begun = call(server, "POST", "/api/phone/passkey/begin", {"purpose": "register"}, headers=base)
    assert status == 200 and begun["rp_id"] == RP
    client, att = phone.register(begun["challenge"])
    assert call(server, "POST", "/api/phone/passkey/register",
                {"client_data_json": client, "attestation_object": att}, headers=base)[0] == 200
    assert call(server, "GET", "/api/attention", headers=base)[0] == 401  # now locked
    status, begun = call(server, "POST", "/api/phone/passkey/begin", {"purpose": "login"}, headers=base)
    status, got = call(server, "POST", "/api/phone/passkey/login", phone.login(begun["challenge"]), headers=base)
    assert status == 200 and got["unlock"]
    assert call(server, "GET", "/api/attention", headers={**base, "X-Unlock": got["unlock"]})[0] == 200
    assert call(server, "GET", "/api/phone/me", headers=base)[1]["device"]["passkey"] is True


def test_face_id_refuses_an_ip_address_host(server):
    started = call(server, "POST", "/api/phone/admin/pair/start", {})[1]
    done = call(server, "POST", "/api/phone/pair/finish", {"code": started["code"], "name": "iPhone"})[1]
    headers = {"Authorization": f"Device {done['token']}", "Host": "100.84.156.49:8765"}
    assert call(server, "POST", "/api/phone/passkey/begin", {"purpose": "register"}, headers=headers)[0] in (400, 403)  # refused either way


def test_a_proxied_page_visit_gets_the_iphone_hint_not_google_sign_in(server):
    proxied = {"Tailscale-User-Login": "adit@example.com", "X-Forwarded-For": "100.64.0.9", "Host": RP}
    for path in ("/", "/api/auth/google/start"):
        status, body = call(server, "GET", path, headers=proxied)
        assert status == 200 and f"https://{RP}/iphone".encode() in body
    assert call(server, "GET", "/iphone", headers=proxied)[0] == 200
