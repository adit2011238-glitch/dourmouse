"""Mobile Dourmouse: pairing, the route allow list, camera eyes, and the server wiring."""

from __future__ import annotations

import base64
import http.client
import json
import threading
import types

import pytest

from dourmouse.phone import access, eyes, pairing

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64


@pytest.fixture(autouse=True)
def fresh(monkeypatch, tmp_path):
    monkeypatch.setenv("DOURMOUSE_WORKSPACE", str(tmp_path / "ws"))
    pairing._reset_for_tests()
    yield
    pairing._reset_for_tests()


def pair(name="Desk phone"):
    return pairing.finish_pairing(pairing.start_pairing()["code"], name)


# ---- pairing ---------------------------------------------------------------

def test_code_is_single_use_and_token_is_stored_hashed(tmp_path):
    code = pairing.start_pairing()["code"]
    done = pairing.finish_pairing(code, "OnePlus")
    assert done["token"] and done["name"] == "OnePlus"
    with pytest.raises(pairing.PairingError):
        pairing.finish_pairing(code, "again")
    saved = (tmp_path / "ws" / "phone_devices.json").read_text()
    assert done["token"] not in saved
    assert oct((tmp_path / "ws" / "phone_devices.json").stat().st_mode & 0o777) == "0o600"


def test_five_wrong_codes_lock_pairing_and_cancel_open_codes():
    good = pairing.start_pairing()["code"]
    for _ in range(pairing.MAX_FAILURES):
        with pytest.raises(pairing.PairingError):
            pairing.finish_pairing("000000001", "x")
    with pytest.raises(pairing.PairingError, match="too many"):
        pairing.finish_pairing(good, "x")


def test_expired_code_is_refused(monkeypatch):
    code = pairing.start_pairing()["code"]
    pairing._save_codes({pairing._hash(code): 1.0})
    with pytest.raises(pairing.PairingError):
        pairing.finish_pairing(code, "x")


def test_authenticate_revoke_and_revoke_all():
    a, b = pair("a"), pair("b")
    assert pairing.authenticate(a["token"])["name"] == "a"
    assert pairing.authenticate("nope" * 10) is None
    assert pairing.revoke(a["device_id"]) is True
    assert pairing.authenticate(a["token"]) is None
    assert pairing.authenticate(b["token"]) is not None
    assert pairing.revoke_all() == 1
    assert pairing.authenticate(b["token"]) is None
    assert pairing.list_devices() == []


def test_device_limit():
    for i in range(pairing.MAX_DEVICES):
        pair(f"p{i}")
    with pytest.raises(pairing.PairingError, match="already paired"):
        pair("one too many")


def test_audit_log_never_holds_a_token_or_code(tmp_path):
    code = pairing.start_pairing()["code"]
    done = pairing.finish_pairing(code, "x")
    log = (tmp_path / "ws" / "phone_audit.log").read_text()
    assert done["token"] not in log and code not in log and "paired" in log


# ---- allow list ------------------------------------------------------------

def test_device_token_opens_only_listed_routes():
    token = pair()["token"]
    headers = {"Authorization": f"Device {token}"}
    assert access.device_for_request(headers, "POST", "/api/chat") is not None
    assert access.device_for_request(headers, "POST", "/api/confirm") is not None
    for method, path in [("POST", "/api/settings/auto_approve"), ("POST", "/api/security/action"),
                         ("POST", "/api/phone/admin/pair/start"), ("POST", "/api/os/apps/act"),
                         ("GET", "/api/upload"), ("POST", "/api/vision/kill-switch"), ("POST", "/api/schedules")]:
        assert access.device_for_request(headers, method, path) is None, path
    assert access.device_for_request({}, "POST", "/api/chat") is None
    assert access.device_for_request({"Authorization": "Bearer " + token}, "POST", "/api/chat") is None


def test_revoked_token_stops_working_at_once():
    done = pair()
    headers = {"Authorization": f"Device {done['token']}"}
    pairing.revoke(done["device_id"])
    assert access.device_for_request(headers, "POST", "/api/chat") is None


def test_authorized_gate_admits_phone_token_from_lan_only_on_listed_routes():
    from dourmouse import webui

    token = pair()["token"]

    def handler(path, method="POST", auth=None):
        return types.SimpleNamespace(
            headers={"Authorization": auth if auth is not None else f"Device {token}"}, command=method, path=path,
            client_address=("192.168.1.50", 5555), server=types.SimpleNamespace(access_token="shared-secret-token"),
        )

    assert webui._Handler._authorized(handler("/api/chat")) is True
    assert webui._Handler._authorized(handler("/api/chat?x=1")) is True
    assert webui._Handler._authorized(handler("/api/settings/keys")) is False
    assert webui._Handler._authorized(handler("/api/chat", auth="Device wrong" + "x" * 30)) is False


# ---- eyes ------------------------------------------------------------------

def test_eyes_checks_the_bytes_not_the_name():
    with pytest.raises(eyes.EyesError):
        eyes.build_message(b"<html>not a photo</html>", "what?")
    msg = eyes.build_message(JPEG, "what is this")
    block = msg["message"]["content"][0]["source"]
    assert block["media_type"] == "image/jpeg" and base64.b64decode(block["data"]) == JPEG
    assert eyes.sniff_media_type(b"\x89PNG\r\n\x1a\n" + b"0" * 8) == "image/png"
    assert eyes.sniff_media_type(b"RIFF\0\0\0\0WEBPVP8 ") == "image/webp"


def test_eyes_runs_with_every_tool_off_and_returns_the_answer(monkeypatch):
    monkeypatch.setattr("dourmouse.general_roster._find_claude_cli", lambda: "/usr/bin/claude")
    seen = {}

    def runner(cmd, **kw):
        seen["cmd"], seen["input"] = cmd, kw["input"]
        out = json.dumps({"type": "result", "is_error": False, "result": "A red mug."})
        return types.SimpleNamespace(stdout='{"type":"system"}\n' + out + "\n", returncode=0)

    assert eyes.look(JPEG, "what is this", runner=runner) == "A red mug."
    cmd = seen["cmd"]
    assert cmd[cmd.index("--tools") + 1] == ""
    assert "--strict-mcp-config" in cmd and "--no-session-persistence" in cmd
    assert "what is this" in seen["input"]


def test_eyes_refuses_empty_oversize_and_model_errors(monkeypatch):
    monkeypatch.setattr("dourmouse.general_roster._find_claude_cli", lambda: "/usr/bin/claude")
    with pytest.raises(eyes.EyesError):
        eyes.look(b"")
    with pytest.raises(eyes.EyesError, match="too large"):
        eyes.look(b"\xff\xd8\xff" + b"0" * eyes.MAX_BYTES)

    def failing(cmd, **kw):
        return types.SimpleNamespace(stdout=json.dumps({"type": "result", "is_error": True, "result": "boom"}), returncode=1)

    with pytest.raises(eyes.EyesError, match="boom"):
        eyes.look(JPEG, runner=failing)


# ---- through the real server ----------------------------------------------

@pytest.fixture
def server(monkeypatch, tmp_path):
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


def call(srv, method, path, body=None, token=None):
    conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=20)
    headers = {"Authorization": f"Device {token}"} if token else {}
    conn.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    try:
        return resp.status, json.loads(raw or b"{}")
    except ValueError:
        return resp.status, raw


def test_pair_over_http_then_me_look_and_unpair(server, monkeypatch):
    status, started = call(server, "POST", "/api/phone/admin/pair/start", {})
    assert status == 200 and len(started["code"]) == 9
    status, bad = call(server, "POST", "/api/phone/pair/finish", {"code": "111111111", "name": "x"})
    assert status == 403
    status, done = call(server, "POST", "/api/phone/pair/finish", {"code": started["code"], "name": "OnePlus"})
    assert status == 200 and done["token"]
    token = done["token"]
    status, me = call(server, "GET", "/api/phone/me", token=token)
    assert status == 200 and me["device"]["name"] == "OnePlus"
    assert call(server, "GET", "/api/phone/me")[0] == 401  # no device token: not a phone
    monkeypatch.setattr(eyes, "look", lambda data, q="": "A red mug.")
    photo = base64.b64encode(JPEG).decode()
    status, seen = call(server, "POST", "/api/phone/look", {"photo_b64": photo, "question": "what"}, token=token)
    assert status == 200 and seen["answer"] == "A red mug."
    assert call(server, "POST", "/api/phone/look", {"photo_b64": "!!notbase64"}, token=token)[0] in (400, 429)
    status, listed = call(server, "GET", "/api/phone/admin/devices")
    assert [d["name"] for d in listed["devices"]] == ["OnePlus"]
    assert call(server, "POST", "/api/phone/unpair", {}, token=token)[0] == 200
    assert call(server, "GET", "/api/phone/me", token=token)[0] == 401


def test_phone_page_is_served_without_a_login(server):
    status, body = call(server, "GET", "/phone")
    assert status == 200 and b"Pair this phone" in body


def test_phone_speech_uses_the_small_cached_model_and_falls_back(monkeypatch):
    import faster_whisper

    from dourmouse import voice

    asked = []

    class Model:
        def __init__(self, name, **kw):
            asked.append((name, kw.get("local_files_only")))
            if name == "missing":
                raise OSError("not in the cache")

        def transcribe(self, *a, **k):
            return [type("S", (), {"text": " hi"})()], None

    monkeypatch.setattr(faster_whisper, "WhisperModel", Model)
    monkeypatch.setattr(voice, "_quick_models", {})
    monkeypatch.setattr(voice, "_load_whisper", lambda: Model("main"))
    monkeypatch.setenv("DOURMOUSE_VOICE", "1")
    monkeypatch.delenv("DOURMOUSE_PHONE_WHISPER_MODEL", raising=False)
    assert voice.speech_to_text(b"x", quick=True) == "hi"
    assert asked == [("tiny", True)]
    monkeypatch.setenv("DOURMOUSE_PHONE_WHISPER_MODEL", "missing")
    assert voice.speech_to_text(b"x", quick=True) == "hi"
    assert asked[-1] == ("main", None)
