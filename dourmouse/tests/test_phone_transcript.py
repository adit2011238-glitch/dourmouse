"""The iPhone conversation kept on the Mac: what is stored, who can read it, and that no secret lands in it."""

from __future__ import annotations

import json
import threading

import pytest

from dourmouse.phone import access, pairing, transcript


@pytest.fixture(autouse=True)
def _workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("DOURMOUSE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr("dourmouse.config.workspace_dir", lambda: tmp_path)
    pairing._reset_for_tests()


def test_hint_prefix_is_stripped_and_labelled():
    assert transcript.split_hint("(Use the Mac for this.) hello") == ("hello", "Mac")
    assert transcript.split_hint("(Use the OnePlus for this.) open maps") == ("open maps", "OnePlus")
    assert transcript.split_hint("hello") == ("hello", "Both")


def test_only_iphone_tabs_have_a_device():
    assert transcript.device_of_tab("iphone-abc123") == "abc123"
    assert transcript.device_of_tab("iphone-") == ""
    assert transcript.device_of_tab("quick:1") == ""
    assert transcript.device_of_tab("") == ""


def test_entries_are_kept_in_order_and_bounded():
    for i in range(transcript.MAX_ENTRIES + 20):
        transcript.add("dev1", "me", f"m{i}")
    rows = transcript._load()["dev1"]
    assert len(rows) == transcript.MAX_ENTRIES and rows[-1]["text"] == f"m{transcript.MAX_ENTRIES + 19}"
    transcript.add("dev1", "ai", "x" * (transcript.MAX_TEXT * 2))
    assert len(transcript._load()["dev1"][-1]["text"]) <= transcript.MAX_TEXT + 1


def test_a_streaming_reply_is_updated_in_place():
    entry = transcript.add("dev1", "ai", "Hel", live=True)
    transcript.update("dev1", entry, "Hello there", live=False)
    rows = transcript._load()["dev1"]
    assert len(rows) == 1 and rows[0]["text"] == "Hello there" and rows[0]["live"] is False


def test_read_names_the_phone_from_pairing():
    started = pairing.start_pairing()
    done = pairing.finish_pairing(started["code"], "Adit's iPhone")
    transcript.add(done["device_id"], "me", "hi")
    phones = transcript.read()["phones"]
    assert phones and phones[0]["name"] == "Adit's iPhone" and phones[0]["paired"] is True


def test_the_phone_cannot_read_it_and_no_token_is_stored():
    assert ("GET", "/api/phone/admin/transcript") not in access.ALLOWED
    transcript.add("dev1", "me", "hello")
    assert "token" not in json.dumps(transcript._load()).lower()


def test_concurrent_adds_do_not_lose_entries():
    threads = [threading.Thread(target=lambda n=n: transcript.add("dev1", "me", str(n))) for n in range(15)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(transcript._load()["dev1"]) == 15


def test_the_chat_recorder_keeps_words_reply_and_approval():
    from dourmouse.webui import _phone_recorder

    record = _phone_recorder("iphone-dev9", "(Use the Mac for this.) lock the screen", via="iPhone")
    record({"type": "assistant_delta", "text": "Locking"})
    record({"type": "confirmation_requested", "id": "c1", "prompt": "Lock the Mac?", "risk": "low"})
    record({"type": "assistant_text", "text": "Locking the Mac now."})
    record({"type": "done", "final_text": "Locking the Mac now."})
    rows = transcript._load()["dev9"]
    roles = [r["role"] for r in rows]
    assert roles[0] == "me" and rows[0]["text"] == "lock the screen" and rows[0]["target"] == "Mac"
    ai = [r for r in rows if r["role"] == "ai"]
    assert "approval" in roles and len(ai) == 1 and ai[0]["text"] == "Locking the Mac now." and ai[0]["live"] is False


def test_other_tabs_are_not_recorded():
    from dourmouse.webui import _phone_recorder

    _phone_recorder("quick:1", "hello", via="Mac")({"type": "assistant_text", "text": "hi"})
    assert transcript._load() == {}


def test_a_phone_cannot_write_into_another_phones_conversation(tmp_path, monkeypatch):
    import threading

    from dourmouse.general_roster import build_general_registry
    from dourmouse.tests.test_phone_passkey import call
    from dourmouse.webui import run_server

    srv = run_server(build_general_registry(), port=0, client=None, config=None)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        started = call(srv, "POST", "/api/phone/admin/pair/start", {})[1]
        done = call(srv, "POST", "/api/phone/pair/finish", {"code": started["code"], "name": "iPhone"})[1]
        auth = {"Authorization": f"Device {done['token']}"}
        proxied = {**auth, "Tailscale-User-Login": "adit@example.com", "X-Forwarded-For": "100.64.0.9", "Host": "x.ts.net"}
        status, _ = call(srv, "POST", "/api/chat", {"prompt": "hi", "tab_id": "iphone-someoneelse"}, headers=auth)
        assert status == 403
        assert call(srv, "GET", "/api/phone/admin/transcript", headers=proxied)[0] in (401, 403)
        assert call(srv, "GET", "/api/phone/admin/transcript")[0] == 200  # the Mac itself
    finally:
        srv.shutdown()
        srv.server_close()


def test_a_phone_reads_only_its_own_conversation_by_rev():
    first = transcript.add("devA", "me", "one")
    transcript.add("devB", "me", "someone else's")
    transcript.add("devA", "ai", "two", live=True)
    got = transcript.read_own("devA", 0)
    assert [r["text"] for r in got["entries"]] == ["one", "two"] and got["rev"] == 2
    assert transcript.read_own("devA", 2)["entries"] == []
    reply = [r for r in got["entries"] if r["role"] == "ai"][0]["id"]
    transcript.update("devA", reply, "two and more", live=False)  # a reply that kept growing is sent again
    again = transcript.read_own("devA", 2)
    assert [r["text"] for r in again["entries"]] == ["two and more"] and again["rev"] == 3
    assert first and transcript.read_own("nobody", 0) == {"ok": True, "entries": [], "rev": 0}


def test_phone_transcript_route_uses_the_token_not_a_parameter():
    import threading

    from dourmouse.general_roster import build_general_registry
    from dourmouse.tests.test_phone_passkey import call
    from dourmouse.webui import run_server

    srv = run_server(build_general_registry(), port=0, client=None, config=None)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        ids = []
        for name in ("A", "B"):
            started = call(srv, "POST", "/api/phone/admin/pair/start", {})[1]
            ids.append(call(srv, "POST", "/api/phone/pair/finish", {"code": started["code"], "name": name})[1])
        transcript.add(ids[0]["device_id"], "me", "from A")
        transcript.add(ids[1]["device_id"], "me", "from B")
        via = {"Tailscale-User-Login": "adit@example.com", "X-Forwarded-For": "100.64.0.9", "Host": "x.ts.net"}
        auth_a = {**via, "Authorization": f"Device {ids[0]['token']}"}
        status, body = call(srv, "GET", f"/api/phone/transcript?since=0&device={ids[1]['device_id']}", headers=auth_a)
        assert status == 200 and [e["text"] for e in body["entries"]] == ["from A"]
        assert call(srv, "GET", "/api/phone/transcript", headers=via)[0] == 401  # no token
        assert call(srv, "GET", "/api/phone/admin/transcript", headers=auth_a)[0] in (401, 403)
    finally:
        srv.shutdown()
        srv.server_close()
