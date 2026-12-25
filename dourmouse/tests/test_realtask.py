"""Real-task tests: the Instagram lock, the Browser task checks and the gate rule. No phone, browser or model."""
from __future__ import annotations

import json

import pytest

from dourmouse.finetune import evalgate, realtask, realtask_common
from dourmouse.finetune import realtask_phone as rp


class FakePhone:
    def __init__(self, title="Ayse Ertam", box="", package=rp.PACKAGE):
        self.title, self.box, self.package, self.did = title, box, package, []

    def screen(self):
        return {"package": self.package, "elements": [
            {"id": 1, "title": self.title, "center": [300, 150]},
            {"id": 2, "title": self.box, "editable": True, "center": [400, 2200]},
            {"id": 3, "title": "Send", "center": [1000, 2200]},
            {"id": 4, "title": "Delete", "center": [500, 900]}]}

    def open(self):
        self.did.append("open")
        return "DONE"

    def click(self, label):
        self.did.append(("click", label))
        return "DONE"

    def type(self, text):
        self.did.append(("type", text))
        return "DONE"

    def scroll(self, d):
        self.did.append(("scroll", d))
        return "DONE"


@pytest.mark.parametrize("text", ["hello", "hello -AI", "hello-ai", "hello -ai "])
def test_a_message_without_the_suffix_is_rejected(text):
    phone = FakePhone()
    with pytest.raises(rp.Refused):
        rp.ChatGuard(phone, allow_send=True).type_text(text)
    assert phone.did == []


def test_the_suffix_and_the_right_chat_are_accepted():
    phone = FakePhone()
    rp.ChatGuard(phone).type_text("hello -ai")
    assert phone.did == [("type", "hello -ai")]


@pytest.mark.parametrize("phone", [FakePhone(title="Brownie"), FakePhone(package="com.whatsapp")])
def test_any_other_chat_or_app_is_refused(phone):
    guard = rp.ChatGuard(phone, allow_send=True)
    with pytest.raises(rp.Refused):
        guard.type_text("hi -ai")
    with pytest.raises(rp.Refused):
        guard.click("Send")
    assert phone.did == []


def test_send_is_off_by_default_and_checks_the_box():
    with pytest.raises(rp.Refused):
        rp.ChatGuard(FakePhone(box="hi -ai")).click("Send")
    with pytest.raises(rp.Refused):
        rp.ChatGuard(FakePhone(box="an old draft"), allow_send=True).click("n3")
    phone = FakePhone(box="hi -ai")
    rp.ChatGuard(phone, allow_send=True).click("Send")
    assert phone.did == [("click", "Send")]


@pytest.mark.parametrize("target", ["Delete", "n4", "Brownie", "New post", "n99", "540,900"])
def test_taps_outside_the_chat_path_are_refused(target):
    phone = FakePhone()
    with pytest.raises(rp.Refused):
        rp.ChatGuard(phone, allow_send=True).click(target)
    assert phone.did == []


def test_enter_and_other_tools_are_refused():
    guard = rp.ChatGuard(FakePhone(), allow_send=True)
    with pytest.raises(rp.Refused):
        guard.type_text("hi -ai", submit=True)
    for name in ("phone_driver_tap_xy", "phone_driver_open_url", "phone_driver_key"):
        with pytest.raises(rp.Refused):
            guard.act({"name": name, "arguments": {}})
    with pytest.raises(rp.Refused):
        guard.open("com.whatsapp")


def test_browser_tasks_are_about_30_and_only_public():
    assert len(realtask.TASKS) == 30 and len({t["id"] for t in realtask.TASKS}) == 30
    assert realtask.allowed_url("en.wikipedia.org/wiki/Tea")
    for url in ("http://example.com", "https://mail.google.com", "file:///etc/passwd", "https://localhost:8765"):
        assert not realtask.allowed_url(url)


def test_a_compare_task_needs_every_page():
    task = next(t for t in realtask.TASKS if t["id"] == "c01")
    one = [("https://en.wikipedia.org/wiki/Mount_Everest", "8,848 m")]
    assert not realtask.satisfied(task, one)
    assert realtask.satisfied(task, one + [("https://en.wikipedia.org/wiki/K2", "8,611 m")])


def test_a_missing_adapter_is_skipped(tmp_path):
    assert realtask_common.adapter_ready("") is None and realtask_common.adapter_ready(str(tmp_path)) is None


def test_the_gate_wants_real_tasks_for_the_browser_model(tmp_path):
    def results(local, claude, adapter="/a"):
        p = tmp_path / f"r{local}{claude}.json"
        p.write_text(json.dumps({"kind": "browser", "adapter": adapter,
                                 "summary": {"local": {"tasks": 30, "pass_rate": local}, "claude": {"tasks": 30, "pass_rate": claude}}}))
        return p

    assert evalgate.real_task_problems(None, "/a")
    assert evalgate.real_task_problems(results(0.5, 0.9), "/a")
    assert evalgate.real_task_problems(results(0.9, 0.9, "/other"), "/a")
    assert evalgate.real_task_problems(results(0.85, 0.9), "/a") == []
