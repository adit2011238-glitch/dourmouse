"""model_trace: one masked JSONL line per model call, task labels, rotation, never raises."""
from __future__ import annotations

import json

import pytest

from dourmouse import model_trace


@pytest.fixture(autouse=True)
def _tmp_path(tmp_path, monkeypatch):
    p = tmp_path / "model_trace.jsonl"
    monkeypatch.setattr(model_trace, "trace_path", lambda: p)
    return p


def _lines(p):
    return [json.loads(x) for x in p.read_text().splitlines()]


def test_line_has_required_fields(_tmp_path):
    model_trace.record_call(route="ollama", model="qwen3:8b", prompt_tokens=1200, output_tokens=40, latency_ms=812.34, label="chat")
    (d,) = _lines(_tmp_path)
    assert d["task"] == "chat" and d["route"] == "ollama" and d["model"] == "qwen3:8b"
    assert d["prompt_tokens"] == 1200 and d["output_tokens"] == 40 and d["latency_ms"] == 812.3 and d["ok"] is True
    assert "ts" in d and "step_input" not in d


def test_phone_and_browser_keep_step_and_action_but_others_do_not(_tmp_path):
    model_trace.record_call(route="r", model="m", label="phone", step_input="Settings: [3] Network", action="tap 3")
    model_trace.record_call(route="r", model="m", label="research", step_input="secret question", action="x")
    a, b = _lines(_tmp_path)
    assert a["step_input"] == "Settings: [3] Network" and a["action"] == "tap 3"
    assert "step_input" not in b and "action" not in b


def test_secrets_are_masked(_tmp_path):
    model_trace.record_call(
        route="r", model="m", label="browser",
        step_input="login password=hunter2 Bearer abc123 key sk-abcdef1234567890 " + "a" * 64,
        action="type nvapi-ABCDEFGH12345678",
    )
    (d,) = _lines(_tmp_path)
    blob = json.dumps(d)
    for leak in ("hunter2", "abc123", "sk-abcdef", "nvapi-ABCDEFGH", "a" * 40):
        assert leak not in blob
    assert "[masked]" in blob


def test_summary_is_cut_short():
    assert len(model_trace.mask("x y " * 500)) <= model_trace.SUMMARY_CHARS


def test_task_context_sets_label_and_unknown_becomes_other(_tmp_path):
    with model_trace.task("phone"):
        model_trace.record_call(route="r", model="m")
    with model_trace.task("nonsense"):
        model_trace.record_call(route="r", model="m")
    model_trace.record_call(route="r", model="m", agent="research_info")
    assert [d["task"] for d in _lines(_tmp_path)] == ["phone", "other", "research"]


def test_rotation_caps_size(_tmp_path, monkeypatch):
    monkeypatch.setattr(model_trace, "MAX_BYTES", 400)
    for _ in range(20):
        model_trace.record_call(route="r", model="m", label="chat")
    rolled = _tmp_path.with_name(_tmp_path.name + ".1")
    assert rolled.exists()
    assert _tmp_path.stat().st_size < 400 + 300


def test_write_failure_never_raises(monkeypatch):
    def boom():
        raise OSError("disk full")

    monkeypatch.setattr(model_trace, "trace_path", boom)
    model_trace.record_call(route="r", model="m")


def test_summarize_by_task(_tmp_path):
    model_trace.record_call(route="r", model="m", label="phone", prompt_tokens=100, output_tokens=10, latency_ms=100)
    model_trace.record_call(route="r", model="m", label="phone", prompt_tokens=300, output_tokens=30, latency_ms=300)
    model_trace.record_call(route="r", model="m", label="status", prompt_tokens=50, output_tokens=5, latency_ms=50)
    s = model_trace.summarize(_tmp_path)
    assert s["phone"] == {"calls": 2, "prompt_tokens": 400, "output_tokens": 40, "latency_ms": 200.0}
    assert s["status"]["calls"] == 1
