"""Browser pane traces: deny list, outcome-after-the-call, refs kept, typed text as length only."""
from __future__ import annotations

import json

import pytest

from dourmouse.finetune import denylist, formatting, trace


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("DOURMOUSE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("DOURMOUSE_TRACE_SALT", "test-salt")
    monkeypatch.delenv("DOURMOUSE_FINETUNE_TRACE", raising=False)
    trace.new_task("b1")
    return tmp_path


def _lines():
    p = trace.trace_path()
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


PAGE = "URL: https://en.wikipedia.org/wiki/Moon\nTITLE: Moon\nELEMENTS:\n- e1 [a] 'Jump to content'\n- e2 [input:search] 'Search Wikipedia'\n- e3 [button] 'Search'\n"


@pytest.mark.parametrize("url", [
    "https://mail.google.com/mail/u/0/", "accounts.google.com", "https://myaccount.google.com/security", "https://app.trading212.com/",
    "https://www.hsbc.co.uk/", "https://online.mybank.com/", "https://example.com/login", "https://shop.example.com/checkout/pay",
    "http://localhost:8765/", "http://192.168.1.5/", "http://100.73.24.117:8096/", "https://dell.local/", "https://login.example.org/",
    "", "not a url", "https://web.whatsapp.com/", "https://classroom.google.com/",
])
def test_private_and_local_pages_are_denied(url):
    assert denylist.denied(url)


@pytest.mark.parametrize("url", ["https://en.wikipedia.org/wiki/Moon", "https://www.python.org", "duckduckgo.com", "https://news.ycombinator.com/"])
def test_public_pages_are_allowed(url):
    assert not denylist.denied(url)


def test_owner_extras_are_honoured(tmp_path):
    (tmp_path / "finetune").mkdir()
    (tmp_path / "finetune" / "deny_extra.txt").write_text("# mine\nmyclub.example\n")
    assert denylist.denied("https://members.myclub.example/home")
    assert not denylist.denied("https://example.org")


def test_a_denied_page_writes_nothing_at_all():
    trace.observe_browser("URL: https://mail.google.com/mail/u/0/\nTITLE: Inbox\nELEMENTS:\n- e1 [a] 'Priya Sharma'\n- e2 [button] 'Compose'\n")
    trace.browser_step("click", "e1")
    trace.browser_finish("CLICKED e1", False)
    trace.browser_step("open", "https://accounts.google.com/signin")
    trace.browser_finish("OPENED", False)
    assert _lines() == []
    assert "priya" not in json.dumps(trace._state["obs"]).lower()


def test_open_resets_the_observation_so_a_stale_page_never_labels_the_next_one():
    trace.observe_browser(PAGE)
    trace.browser_step("open", "https://mail.google.com/")
    trace.browser_finish("OPENED", False)
    trace.browser_step("click", "e1")  # no fresh page read since the denied open
    trace.browser_finish("CLICKED e1", False)
    assert _lines() == []


def test_a_step_is_written_after_the_call_with_its_real_outcome():
    trace.observe_browser(PAGE)
    trace.browser_step("click", "e1")
    assert _lines() == []  # nothing yet: the outcome is not known
    trace.browser_finish("REFUSED: element e1 is covered", False)
    trace.browser_step("click", "e3")
    trace.browser_finish("CLICKED e3 (via element id).", False)
    trace.browser_step("press", "Enter")
    trace.browser_finish("", True)
    rows = _lines()
    assert [(r["action"]["type"], r["result"]["ok"]) for r in rows] == [("click", False), ("click", True), ("key", False)]
    assert rows[1]["action"]["target"] == "e3"  # an element id stays a ref
    assert rows[1]["obs"]["elements"][2]["label"] == "Search"  # UI words stay


def test_typed_text_is_a_length_and_never_stored():
    trace.observe_browser(PAGE)
    trace.browser_step("fill", "'e2' <- (24 characters)")
    trace.browser_finish("FILLED e2", False)
    raw = trace.trace_path().read_text()
    row = json.loads(raw.splitlines()[0])
    assert row["action"] == {"type": "type_text", "target": "e2", "text_len": 24}


def test_page_labels_are_masked_and_keys_are_whitelisted():
    trace.observe_browser("URL: https://news.example.com/a\nTITLE: t\nELEMENTS:\n- e1 [a] 'Jane Doe wins the prize'\n")
    trace.browser_step("press", "hunter2")
    trace.browser_finish("PRESSED", False)
    raw = trace.trace_path().read_text()
    assert "jane doe" not in raw.lower() and "hunter2" not in raw
    assert json.loads(raw.splitlines()[0])["action"]["key"] == "other"


def test_browser_fill_example_uses_the_tool_argument_names():
    call = formatting.action_to_call("browser", {"type": "type_text", "target": "e2", "text_len": 5})
    assert call == {"name": "browser_fill", "arguments": {"target": "e2", "value": "<TEXT 5>"}}


def test_collector_sites_are_all_allowed_by_the_deny_list():
    import importlib.util
    import pathlib

    spec = importlib.util.spec_from_file_location("collect_b", pathlib.Path(__file__).resolve().parents[2] / "scripts" / "finetune_collect_browser.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert not [u for u in mod.ALLOWED_PREFIXES if denylist.denied(u)]


def test_goal_target_is_masked_like_page_labels_and_reaches_the_prompt():
    trace.observe_browser("URL: https://news.example.com/a\nTITLE: t\nELEMENTS:\n- e1 [a] 'Jane Doe wins the prize'\n")
    trace.set_goal("open_site", "Jane Doe wins the prize")
    trace.browser_step("click", "e1")
    trace.browser_finish("CLICKED e1", False)
    row = json.loads(trace.trace_path().read_text().splitlines()[0])
    assert "jane" not in json.dumps(row).lower()
    assert row["target"] == row["obs"]["elements"][0]["label"]  # same placeholder, so the model can match them
    assert "TARGET " + row["target"] in formatting.render_prompt(row["obs"], row["goal"], [], "browser", row["target"])
