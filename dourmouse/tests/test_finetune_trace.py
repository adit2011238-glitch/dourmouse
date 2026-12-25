"""Fine-tuning trace collector: masks at write time, hooks phone tools and browser steps, never raises."""
from __future__ import annotations

import json
import os

import pytest

from dourmouse.finetune import apps, masking, trace
from dourmouse.phone_driver import tools


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("DOURMOUSE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("DOURMOUSE_TRACE_SALT", "test-salt")
    monkeypatch.delenv("DOURMOUSE_FINETUNE_TRACE", raising=False)
    trace.new_task("t1")
    return tmp_path


def _lines():
    p = trace.trace_path()
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def test_labels_that_are_ui_words_stay_and_private_text_is_replaced():
    m = masking.Masker(salt=b"s")
    assert m.text("Send") == "Send"
    assert m.text("Search") == "Search"
    assert m.text("Priya Sharma").startswith("<name:")
    assert m.text("priya@example.com").startswith("<email:")
    assert m.text("+91 98765 43210").startswith("<phone:")
    assert m.text("see you at 7 tonight, bring the notes").startswith("<text:")
    assert m.text("https://example.com/private/path?x=1").startswith("<url:example.com:")
    assert m.text("") == ""


def test_placeholder_is_stable_inside_a_session_and_reversible_only_in_memory():
    m = masking.Masker(salt=b"s")
    a, b = m.text("Priya Sharma"), m.text("priya sharma")
    assert a == b and "Priya" not in a
    assert m.unmask(f"click {a}") == "click Priya Sharma"
    assert masking.Masker(salt=b"other").text("Priya Sharma") != a  # salted per install


def test_phone_screen_read_then_click_writes_one_masked_step():
    info = {"package": "com.whatsapp", "url": "", "targets": [
        {"ref": "n1", "label": "Priya Sharma", "kind": "list", "visible": True},
        {"ref": "n2", "label": "meet me at the station at 6 pm tomorrow", "kind": "text", "visible": True},
        {"ref": "n3", "label": "Send", "kind": "button", "visible": True}]}
    trace.observe_phone(info)
    handler = trace.traced("phone_driver_click", lambda a: "DONE: tapped 'Priya Sharma'; the screen changed")
    assert handler({"target": "Priya Sharma"}).startswith("DONE")
    (line,) = _lines()
    raw = json.dumps(line)
    assert "Priya" not in raw and "station" not in raw and "tomorrow" not in raw
    assert line["tag"] == "messaging" and line["app"] == "com.whatsapp" and line["src"] == "phone"
    assert line["action"]["type"] == "click" and line["action"]["target"].startswith("<name:")
    assert line["result"]["ok"] is True and line["result"]["kind"] == "done"
    assert any(e["label"] == "Send" for e in line["obs"]["elements"])
    # the same name is the same placeholder in the screen and in the action: the model can learn the match
    assert line["action"]["target"] == line["obs"]["elements"][0]["label"]


def test_typed_text_is_never_stored_only_its_length():
    trace.observe_phone({"package": "com.whatsapp", "targets": []})
    h = trace.traced("phone_driver_type_text", lambda a: "DRAFTED, not sent: typed 31 characters")
    h({"text": "my secret message body here ok", "submit": True})
    (line,) = _lines()
    assert "secret" not in json.dumps(line)
    assert line["action"]["text_len"] == 30 and line["action"]["submit"] is True
    assert line["result"]["kind"] == "drafted"


def test_a_raising_tool_is_traced_as_error_and_still_raises():
    def boom(a):
        raise RuntimeError("x")

    with pytest.raises(RuntimeError):
        trace.traced("phone_driver_click", boom)({"target": "Back"})
    assert _lines()[0]["result"] == {"ok": False, "kind": "error", "ms": _lines()[0]["result"]["ms"]}


def test_reads_do_not_write_steps_and_off_switch_writes_nothing(monkeypatch):
    trace.traced("phone_driver_screen", lambda a: "PHONE SCREEN")({})
    assert _lines() == []
    monkeypatch.setenv("DOURMOUSE_FINETUNE_TRACE", "0")
    trace.traced("phone_driver_click", lambda a: "DONE")({"target": "Back"})
    assert _lines() == []


def test_every_phone_tool_is_wrapped_and_acts_have_an_action_type():
    specs = tools.build_phone_driver_tools()
    acting = {s.name for s in specs} & set(trace.PHONE_ACTIONS)
    assert {"phone_driver_click", "phone_driver_type_text", "phone_driver_open_url", "phone_driver_key"} <= acting
    assert all(s.handler.__name__ for s in specs)


def test_browser_steps_are_masked_and_snapshot_gives_the_observation():
    summary = ("URL: https://news.example.com/story/42\nTITLE: Story - priya@example.com\nELEMENTS:\n"
               "- e1 [button] 'Compose'\n- e2 [link] 'Priya Sharma: lunch tomorrow?'  (clickable)\nPAGE TEXT: body text here")
    trace.observe_browser(summary)
    trace.browser_step("click", "'Priya Sharma: lunch tomorrow?'")
    trace.browser_finish("CLICKED e2", False)
    trace.browser_step("fill", "'Search mail' <- (14 characters)")
    trace.browser_finish("FILLED", False)
    trace.browser_step("snapshot", "page state read")  # reads are not steps
    trace.browser_finish("", False)
    a, b = _lines()
    assert a["src"] == "browser" and a["app"] == "news.example.com"
    assert "Priya" not in json.dumps(a) and "lunch" not in json.dumps(a) and "body text" not in json.dumps(a)
    assert any(e["label"] == "Compose" for e in a["obs"]["elements"])
    assert b["action"]["type"] == "type_text" and b["action"]["text_len"] == 14


def test_rotation_keeps_one_generation(monkeypatch):
    monkeypatch.setattr(trace, "MAX_BYTES", 200)
    for _ in range(6):
        trace.write_step("phone", {"type": "click", "target": "Back"}, {"ok": True, "kind": "done", "ms": 1}, {"app": "x", "tag": "other", "elements": []})
    p = trace.trace_path()
    assert p.exists() and p.with_name(p.name + ".1").exists()


def test_a_write_failure_never_raises(monkeypatch):
    monkeypatch.setattr(trace, "trace_path", lambda: (_ for _ in ()).throw(OSError("disk")))
    trace.write_step("phone", {"type": "click"}, {"ok": True, "kind": "done", "ms": 1})


def test_app_tags():
    assert apps.phone_tag("com.whatsapp") == "messaging"
    assert apps.phone_tag("com.android.chrome") == "chrome"
    assert apps.phone_tag("com.google.android.apps.classroom") == "classroom"
    assert apps.phone_tag("com.oneplus.note") == "notes"
    assert apps.phone_tag("com.android.documentsui") == "files"
    assert apps.web_tag("https://classroom.google.com/c/123") == "classroom"
    assert apps.web_tag("example.org") == "web_other"


def test_a_web_app_in_chrome_is_tagged_as_that_app():
    obs = trace.phone_observation({"package": "com.android.chrome", "url": "https://classroom.google.com/h", "targets": []})
    assert obs["tag"] == "classroom" and obs["host"] == "classroom.google.com"
    assert trace.phone_observation({"package": "com.android.chrome", "url": "https://example.com/", "targets": []})["tag"] == "chrome"
