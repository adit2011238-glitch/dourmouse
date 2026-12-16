"""phone.reply_mode: replies to real people are drafted and wait for the owner's OK (draft_first, the default)."""
from __future__ import annotations

import pytest

from dourmouse import config, settings_registry
from dourmouse.app_driver.errors import AppDriverError
from dourmouse.phone_driver import driver, flow, reply_guard, tools
from dourmouse.tests.test_phone_flow import Phone, isolated, node, tree  # noqa: F401  (fixture reused)

WA = "com.whatsapp"
CHAT = tree(node(0, "android.widget.FrameLayout", pkg=WA, bounds="[0,0][1000,2000]"),
            node(1, "android.widget.EditText", text="", res="com.whatsapp:id/entry", pkg=WA, clickable="true", bounds="[0,1800][800,1900]"),
            node(2, "android.widget.ImageButton", desc="Send", res="com.whatsapp:id/send", pkg=WA, clickable="true", bounds="[800,1800][1000,1900]"))
NOTES = tree(node(0, "android.widget.FrameLayout", pkg="com.oneplus.note", bounds="[0,0][1000,2000]"),
             node(1, "android.widget.TextView", text="Send", pkg="com.oneplus.note", clickable="true", bounds="[100,100][300,200]"))


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv(config.PHONE_REPLY_MODE_KEY, raising=False)
    monkeypatch.setattr(config, "_read_user_config_file", lambda: {})
    reply_guard.reset()
    yield
    reply_guard.reset()


def test_default_is_draft_first_and_unknown_values_fall_back_to_it(monkeypatch):
    assert config.phone_reply_mode() == "draft_first"
    monkeypatch.setenv(config.PHONE_REPLY_MODE_KEY, "yolo")
    assert config.phone_reply_mode() == "draft_first"
    monkeypatch.setenv(config.PHONE_REPLY_MODE_KEY, "auto")
    assert config.phone_reply_mode() == "auto"


def test_typing_a_reply_with_enter_types_it_but_does_not_press_enter():
    phone = Phone(front=WA, xml=CHAT)
    r = flow.type_text("on my way", submit=True, runner=phone)
    assert r["drafted"] and r["detail"].startswith("DRAFTED, not sent")
    assert phone.of("shell", "input", "text") and not phone.of("shell", "input", "keyevent", "KEYCODE_ENTER")
    assert reply_guard.pending()[0]["package"] == WA and reply_guard.pending()[0]["chars"] == 9
    assert "on my way" not in str(reply_guard.pending())  # the draft text is never kept here


def test_the_tool_says_drafted_not_done(monkeypatch):
    phone = Phone(front=WA, xml=CHAT)
    real = flow.type_text
    monkeypatch.setattr(flow, "type_text", lambda text, **kw: real(text, runner=phone, **{k: v for k, v in kw.items() if k != "runner"}))
    out = tools._type_text({"text": "ok", "submit": True})
    assert out.startswith("DRAFTED") and "DONE" not in out


def test_tapping_send_is_refused_and_registers_one_draft():
    phone = Phone(front=WA, xml=CHAT)
    for _ in range(2):
        with pytest.raises(AppDriverError) as e:
            flow.click("Send", runner=phone)
        assert e.value.code == "needs_owner_ok" and "NOT sent" in str(e.value)
    assert not phone.of("shell", "input", "tap")
    assert len(reply_guard.pending()) == 1


def test_enter_key_is_held_in_a_chat_app():
    phone = Phone(front=WA, xml=CHAT)
    with pytest.raises(AppDriverError) as e:
        driver.press_key("enter", runner=phone)
    assert e.value.code == "needs_owner_ok"
    assert not phone.of("shell", "input", "keyevent", "KEYCODE_ENTER")


def test_owner_approval_allows_exactly_one_send(monkeypatch):
    phone = Phone(front=WA, xml=CHAT)
    with pytest.raises(AppDriverError):
        flow.click("Send", runner=phone)
    d = reply_guard.pending()[0]
    assert reply_guard.approve(d["id"])["send_allowed_for_seconds"] == reply_guard.GRANT_SECONDS
    flow.click("Send", runner=phone)  # the approved one goes through
    assert phone.of("shell", "input", "tap")
    with pytest.raises(AppDriverError):  # and the next is held again
        flow.click("Send", runner=phone)


def test_an_expired_approval_does_not_send(monkeypatch):
    phone = Phone(front=WA, xml=CHAT)
    with pytest.raises(AppDriverError):
        flow.click("Send", runner=phone)
    reply_guard.approve(reply_guard.pending()[0]["id"])
    reply_guard._grants[WA] = 0.0
    with pytest.raises(AppDriverError):
        flow.click("Send", runner=phone)


def test_discard_and_unknown_ids():
    phone = Phone(front=WA, xml=CHAT)
    with pytest.raises(AppDriverError):
        flow.click("Send", runner=phone)
    did = reply_guard.pending()[0]["id"]
    assert reply_guard.discard(did)["discarded"] and reply_guard.pending() == []
    with pytest.raises(AppDriverError):
        reply_guard.approve(did)
    with pytest.raises(AppDriverError):
        reply_guard.approve("d999")


def test_auto_mode_sends_like_before(monkeypatch):
    monkeypatch.setenv(config.PHONE_REPLY_MODE_KEY, "auto")
    phone = Phone(front=WA, xml=CHAT)
    flow.click("Send", runner=phone)
    r = flow.type_text("hi", submit=True, runner=phone)
    assert not r.get("drafted") and phone.of("shell", "input", "keyevent", "KEYCODE_ENTER")
    assert reply_guard.pending() == []


def test_apps_that_do_not_reach_people_are_not_held():
    phone = Phone(front="com.oneplus.note", xml=NOTES)
    flow.click("Send", runner=phone)  # a "Send" word in Notes is not a message to a person
    r = flow.type_text("shopping list", submit=True, runner=phone)
    assert not r.get("drafted")


def test_send_control_detection():
    assert reply_guard.is_send_control("Send") and reply_guard.is_send_control("Reply") and reply_guard.is_send_control(None, "com.x:id/send")
    assert not reply_guard.is_send_control("Search") and not reply_guard.is_send_control(None, "com.x:id/sender_name")


def test_the_setting_is_listed_validated_and_live(monkeypatch, tmp_path):
    monkeypatch.setenv("DOURMOUSE_CONFIG_DIR", str(tmp_path))
    f = {x["key"]: x for x in settings_registry.feature_settings()}["DOURMOUSE_PHONE_REPLY_MODE"]
    assert f["value"] == "draft_first" and f["kind"] == "choice" and f["restart_required"] is False
    with pytest.raises(ValueError):
        settings_registry.save_feature("DOURMOUSE_PHONE_REPLY_MODE", "whenever")
    settings_registry.save_feature("DOURMOUSE_PHONE_REPLY_MODE", "auto")
    assert config.phone_reply_mode() == "auto"
    monkeypatch.delenv("DOURMOUSE_PHONE_REPLY_MODE")


def test_the_owner_routes_list_approve_and_discard_and_are_owner_only():
    from dourmouse import request_guard
    from dourmouse.os_api import phone_driver as api

    assert request_guard.is_owner_route("POST", "/api/os/phone_driver/reply_drafts/approve")
    phone = Phone(front=WA, xml=CHAT)
    with pytest.raises(AppDriverError):
        flow.click("Send", runner=phone)
    listing = api.reply_drafts(None)[1]
    assert listing["mode"] == "draft_first" and len(listing["drafts"]) == 1
    class Req:
        body = {"id": listing["drafts"][0]["id"]}
    assert api.reply_approve(Req())[1]["ok"]
