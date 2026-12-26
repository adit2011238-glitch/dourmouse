"""ntfy alerts and approval buttons for the paired iPhone: config safety, what is sent, and the one-use signed answer."""

from __future__ import annotations

import http.client
import json
import threading
import time

import pytest

from dourmouse.phone import ntfy_notify as nt
from dourmouse.phone import pairing, transcript

TOPIC = nt.new_topic()
PHONE = "https://mac.tail1234.ts.net"


@pytest.fixture(autouse=True)
def fresh(monkeypatch, tmp_path):
    monkeypatch.setenv("DOURMOUSE_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("DOURMOUSE_CONFIG_DIR", str(tmp_path / "cfg"))
    for name in (nt.ENV_URL, nt.ENV_TOPIC, nt.ENV_TOKEN, nt.ENV_USER, nt.ENV_PASSWORD, nt.ENV_PHONE_URL,
                 nt.ENV_HIDE_TEXT, nt.ENV_APPROVE, nt.ENV_ALLOW_ANON):
        monkeypatch.delenv(name, raising=False)
    pairing._reset_for_tests()
    nt._reset_for_tests()
    yield
    nt._reset_for_tests()


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv(nt.ENV_URL, "http://100.73.24.117:8095")
    monkeypatch.setenv(nt.ENV_TOPIC, TOPIC)
    monkeypatch.setenv(nt.ENV_TOKEN, "tk_secretsecretsecretsecretsecret")
    monkeypatch.setenv(nt.ENV_PHONE_URL, PHONE)


@pytest.fixture
def sent(monkeypatch):
    """Capture what would be POSTed to ntfy, run publishes inline."""
    calls: list[dict] = []

    def fake_post(url, data, headers, timeout):
        calls.append({"url": url, "body": json.loads(data), "headers": headers})
        return 200

    monkeypatch.setattr(nt, "_http_post", fake_post)
    monkeypatch.setattr(nt, "_background", lambda fn, *a: fn(*a))
    return calls


def pair(name="iPhone"):
    return pairing.finish_pairing(pairing.start_pairing()["code"], name)


def offer(device, confirm_id="confirm-1", prompt="Create the file notes.txt?", tool="write_file"):
    cfg = nt.load_config()
    return nt.build_approval_payload(cfg, device, f"iphone-{device}", confirm_id, prompt, tool)


def button(payload, label):
    return next((a for a in payload["actions"] if a["label"] == label), None)


# ---- configuration ----------------------------------------------------------------------------------------------

def test_nothing_is_sent_until_it_is_set_up(sent):
    assert nt.load_config() is None
    assert nt.publish({"message": "x"}) is False
    nt.attention_added({"title": "Something needs you"})
    assert sent == []


def test_a_topic_is_long_random_and_valid():
    a, b = nt.new_topic(), nt.new_topic()
    assert a != b and len(a) >= 24 and nt._TOPIC.match(a)


def test_a_weak_topic_or_missing_login_disables_it(monkeypatch, configured):
    monkeypatch.setenv(nt.ENV_TOPIC, "alerts")
    assert nt.load_config() is None
    monkeypatch.setenv(nt.ENV_TOPIC, TOPIC)
    monkeypatch.delenv(nt.ENV_TOKEN)
    assert nt.load_config() is None  # no login: alerts are not sent to a server without one
    monkeypatch.setenv(nt.ENV_ALLOW_ANON, "1")
    assert nt.load_config() is not None


def test_plain_http_only_to_the_tailnet(monkeypatch, configured):
    for bad in ("http://192.168.1.50:8095", "http://ntfy.example.com", "ftp://100.73.24.117"):
        monkeypatch.setenv(nt.ENV_URL, bad)
        assert nt.load_config() is None, bad
    for good in ("http://100.73.24.117:8095", "https://ntfy.example.com", "http://dell.tail1.ts.net:8095"):
        monkeypatch.setenv(nt.ENV_URL, good)
        assert nt.load_config() is not None, good


def test_an_insecure_phone_link_is_dropped_so_no_buttons_point_at_it(monkeypatch, configured):
    monkeypatch.setenv(nt.ENV_PHONE_URL, "http://example.com")
    assert nt.load_config().phone_url == ""


def test_login_is_sent_as_bearer_or_basic_and_never_in_the_body(monkeypatch, configured, sent):
    assert nt.publish({"message": "hi"}) is True
    assert sent[0]["headers"]["Authorization"] == "Bearer tk_secretsecretsecretsecretsecret"
    assert sent[0]["url"] == "http://100.73.24.117:8095/" and sent[0]["body"]["topic"] == TOPIC
    assert "tk_secret" not in json.dumps(sent[0]["body"])
    monkeypatch.delenv(nt.ENV_TOKEN)
    monkeypatch.setenv(nt.ENV_USER, "adit")
    monkeypatch.setenv(nt.ENV_PASSWORD, "pw")
    nt.publish({"message": "hi"})
    assert sent[1]["headers"]["Authorization"].startswith("Basic ")


def test_a_failed_publish_never_raises_and_hides_the_login(monkeypatch, configured, caplog):
    def boom(*a):
        raise OSError("connection refused: tk_secretsecretsecretsecretsecret")

    monkeypatch.setattr(nt, "_http_post", boom)
    assert nt.publish({"message": "x"}) is False
    assert "tk_secret" not in nt.last_error and "tk_secret" not in caplog.text


# ---- needs-you alerts -------------------------------------------------------------------------------------------

def test_a_needs_you_alert_uses_only_the_feeds_own_lock_screen_text(configured, sent):
    nt.attention_added({"title": "Something needs you", "body": ""})
    msg = sent[0]["body"]
    assert msg["message"] == "Something needs you" and msg["click"] == PHONE + "/iphone" and "actions" not in msg


def test_the_feed_hook_sends_needs_you_but_not_approvals_or_other_kinds(configured, sent, monkeypatch, tmp_path):
    from dourmouse.attention import AttentionStore

    store = AttentionStore(tmp_path / "att")
    store.add("needs_you", "Sign in to the bank", source="mail", dedupe_key="a1")
    store.add("needs_you", "A step needs your approval", source="approvals", dedupe_key="approval:c1")
    store.add("finished", "Report ready", source="system")
    assert [c["body"]["message"] for c in sent] == ["Something needs you"]  # mail is private: fixed sentence only


# ---- approval buttons -------------------------------------------------------------------------------------------

def test_an_approval_gets_approve_deny_and_open_with_signed_bodies_and_no_device_token(configured):
    done = pair()
    payload = offer(done["device_id"])
    assert payload["message"] == "Create the file notes.txt?" and payload["priority"] == 5
    assert [a["label"] for a in payload["actions"]] == ["Approve", "Deny", "Open"] and len(payload["actions"]) <= 3
    approve = button(payload, "Approve")
    assert approve["action"] == "http" and approve["url"] == PHONE + nt.ANSWER_PATH and approve["clear"] is True
    body = json.loads(approve["body"])
    assert body["decision"] == "approve" and body["id"] == "confirm-1" and body["device"] == done["device_id"]
    flat = json.dumps(payload)
    assert done["token"] not in flat and "Device " not in flat and "Authorization" not in flat


def test_key_like_text_in_the_prompt_is_hidden(configured):
    done = pair()
    payload = offer(done["device_id"], prompt="Run with key sk-abcdefghijklmnop1234 now?")
    assert "sk-abcdef" not in payload["message"] and "[hidden]" in payload["message"]


def test_hide_text_gives_no_approve_button(monkeypatch, configured):
    monkeypatch.setenv(nt.ENV_HIDE_TEXT, "1")
    payload = offer(pair()["device_id"], prompt="Send the secret plan to Bob?")
    assert "secret plan" not in payload["message"]
    assert button(payload, "Approve") is None and button(payload, "Deny") and button(payload, "Open")


@pytest.mark.parametrize("tool,prompt", [
    ("place_order", "Do it?"), ("browser_click", "Buy 10 shares on Trading 212?"), ("t212_submit", "Submit?"),
    ("write_file", "Sell all stocks?"),
])
def test_a_trading_step_can_never_be_approved_from_ntfy(configured, tool, prompt):
    done = pair()
    payload = offer(done["device_id"], tool=tool, prompt=prompt)
    assert button(payload, "Approve") is None and "inside Dourmouse" in payload["message"]
    # and the server refuses an approve for it even with a hand-made, correctly signed body
    exp = int(time.time()) + 60
    sig = nt.sign(done["device_id"], "confirm-1", "approve", exp)
    with pytest.raises(nt.NtfyRefused):
        nt.verify_answer(done["device_id"], "confirm-1", "approve", exp, sig)


def test_approve_scope_low_and_off(monkeypatch, configured):
    done = pair()
    monkeypatch.setenv(nt.ENV_APPROVE, "off")
    assert button(offer(done["device_id"]), "Approve") is None
    monkeypatch.setenv(nt.ENV_APPROVE, "low")
    assert button(offer(done["device_id"], tool="no_such_tool_xyz"), "Approve") is None
    from dourmouse.ask_panel import LOW_RISK_TOOLS

    assert button(offer(done["device_id"], confirm_id="c2", tool=sorted(LOW_RISK_TOOLS)[0]), "Approve") is not None


def test_without_a_phone_link_there_are_no_buttons(monkeypatch, configured):
    monkeypatch.delenv(nt.ENV_PHONE_URL)
    assert offer(pair()["device_id"])["actions"] == []


def test_only_a_paired_iphone_tab_is_announced(configured, sent):
    done = pair()
    nt.approval_requested("c1", "Create notes.txt?", "write_file", "")  # the Mac's own chat
    nt.approval_requested("c2", "Create notes.txt?", "write_file", "iphone-nosuchdevice")
    nt.approval_requested("c3", "Create notes.txt?", "write_file", f"iphone-{done['device_id']}")
    assert len(sent) == 1 and sent[0]["body"]["title"] == "Dourmouse needs approval"


# ---- the signed answer ------------------------------------------------------------------------------------------

def good(done, decision="approve", confirm_id="confirm-1"):
    payload = offer(done["device_id"], confirm_id=confirm_id)
    return json.loads(button(payload, "Approve" if decision == "approve" else "Deny")["body"])


def test_a_valid_answer_is_accepted_until_used(configured):
    done = pair()
    body = good(done)
    got = nt.verify_answer(body["device"], body["id"], body["decision"], body["exp"], body["sig"])
    assert got["tab"] == f"iphone-{done['device_id']}"
    nt.mark_used(body["device"], body["id"])
    with pytest.raises(nt.NtfyRefused):
        nt.verify_answer(body["device"], body["id"], body["decision"], body["exp"], body["sig"])


def test_each_way_to_forge_an_answer_is_refused(configured):
    done = pair()
    other = pair("second")
    body = good(done)
    args = (body["device"], body["id"], body["decision"], body["exp"], body["sig"])
    for change in (
        {1: "confirm-2"},                      # another approval
        {2: "deny"},                           # signature was for approve
        {3: body["exp"] + 1},                  # changed expiry
        {4: body["sig"][:-1] + ("0" if body["sig"][-1] != "0" else "1")},
        {4: ""}, {2: "maybe"}, {0: other["device_id"]},  # empty sig, unknown decision, another phone's id
    ):
        a = list(args)
        for i, v in change.items():
            a[i] = v
        with pytest.raises(nt.NtfyRefused):
            nt.verify_answer(*a)
    nt._failures.clear()
    nt._locked_until = 0.0  # seven forgeries tripped the lockout, which is the point of the next test
    assert nt.verify_answer(*args)  # the genuine one still works


def test_an_expired_answer_is_refused(configured):
    done = pair()
    body = good(done)
    with pytest.raises(nt.NtfyRefused):
        nt.verify_answer(body["device"], body["id"], body["decision"], body["exp"], body["sig"], now=body["exp"] + 1)


def test_a_revoked_phone_cannot_answer(configured):
    done = pair()
    body = good(done)
    pairing.revoke(done["device_id"])
    with pytest.raises(nt.NtfyRefused):
        nt.verify_answer(body["device"], body["id"], body["decision"], body["exp"], body["sig"])


def test_a_settled_approval_stops_accepting_buttons(configured):
    done = pair()
    body = good(done)
    nt.approval_settled(body["id"])
    with pytest.raises(nt.NtfyRefused):
        nt.verify_answer(body["device"], body["id"], body["decision"], body["exp"], body["sig"])


def test_repeated_bad_answers_lock_for_a_minute_even_for_a_good_one(configured):
    done = pair()
    body = good(done)
    for _ in range(nt.MAX_FAILURES):
        with pytest.raises(nt.NtfyRefused):
            nt.verify_answer(done["device_id"], "confirm-1", "approve", body["exp"], "bad")
    with pytest.raises(nt.NtfyRefused, match="wait a minute"):
        nt.verify_answer(body["device"], body["id"], body["decision"], body["exp"], body["sig"])


def test_the_signing_key_is_not_the_token_and_differs_per_phone(configured):
    a, b = pair("a"), pair("b")
    exp = int(time.time()) + 60
    assert nt.sign(a["device_id"], "c", "approve", exp) != nt.sign(b["device_id"], "c", "approve", exp)
    assert a["token"] not in nt.sign(a["device_id"], "c", "approve", exp)


# ---- over http: the real route and the real gate -----------------------------------------------------------------

@pytest.fixture
def server(monkeypatch, tmp_path):
    from dourmouse.general_roster import build_general_registry
    from dourmouse.webui import run_server

    srv = run_server(build_general_registry(), port=0, client=None, config=None)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=2)


def post(srv, path, body):
    conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=20)
    conn.request("POST", path, body=json.dumps(body))
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    return resp.status, json.loads(raw or b"{}")


def test_the_route_resolves_the_waiting_approval_once_with_no_login(configured, server):
    done = pair()
    tab = f"iphone-{done['device_id']}"
    answers = []
    server.confirm_resolvers_by_tab[tab] = lambda cid, ok: answers.append((cid, ok)) or True
    body = good(done, "deny")
    status, out = post(server, nt.ANSWER_PATH, body)
    assert status == 200 and out == {"ok": True, "approved": False} and answers == [("confirm-1", False)]
    rows = transcript._load()[done["device_id"]]
    assert rows[-1]["role"] == "answer" and rows[-1]["text"] == "Denied" and rows[-1]["via"] == "ntfy"
    assert post(server, nt.ANSWER_PATH, body)[0] == 403  # one use
    assert answers == [("confirm-1", False)]


def test_the_route_refuses_forgeries_and_a_missing_chat(configured, server):
    done = pair()
    body = good(done)
    assert post(server, nt.ANSWER_PATH, {**body, "sig": "0" * 64})[0] == 403
    assert post(server, nt.ANSWER_PATH, {})[0] == 403
    status, out = post(server, nt.ANSWER_PATH, body)  # signed fine, but no chat is waiting
    assert status == 409 and "no longer waiting" in out["error"]


def test_the_gate_announces_an_iphone_approval_and_its_button_unblocks_it(configured, server, sent):
    from dourmouse.webui import WebConfirmationGate

    done = pair()
    tab = f"iphone-{done['device_id']}"
    events: list[dict] = []
    gate = WebConfirmationGate(events.append)
    gate.tab_id = tab
    server.confirm_resolvers_by_tab[tab] = gate.resolve
    result: list[bool] = []
    worker = threading.Thread(target=lambda: result.append(gate("Create the file notes.txt?")), daemon=True)
    worker.start()
    deadline = time.time() + 5
    while not sent and time.time() < deadline:
        time.sleep(0.02)
    assert sent, "no ntfy alert was published"
    msg = sent[0]["body"]
    approve = json.loads(button(msg, "Approve")["body"])
    assert approve["id"] == events[0]["id"]
    assert post(server, nt.ANSWER_PATH, approve)[0] == 200
    worker.join(timeout=5)
    assert result == [True]


def test_the_mac_chat_is_not_announced(configured, sent):
    from dourmouse.webui import WebConfirmationGate

    gate = WebConfirmationGate(lambda e: None)
    t = threading.Thread(target=lambda: gate("Create notes.txt?"), daemon=True)
    t.start()
    time.sleep(0.3)
    assert sent == []
    gate.resolve("confirm-1", False)
    t.join(timeout=3)
