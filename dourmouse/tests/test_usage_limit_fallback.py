"""Claude CLI usage limit: Gemini answers, Claude is skipped for 30 minutes, then tried again."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from dourmouse import dispatch


class _Answering:
    def __init__(self, text):
        self.text = text
        self.calls = 0
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.calls += 1
        msg = SimpleNamespace(content=self.text, tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


class _Limited:
    """Stands in for ClaudeCliClient (same class name drives the backend label)."""

    def __init__(self, exc):
        self.exc = exc
        self.calls = 0
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.calls += 1
        raise self.exc


_Limited.__name__ = "ClaudeCliClient"


def _gemini_on(monkeypatch, gemini):
    monkeypatch.delenv("DOURMOUSE_FALLBACK_DISABLED", raising=False)
    monkeypatch.setenv("DOURMOUSE_ORCHESTRATOR_MODE", "split")
    monkeypatch.setattr("dourmouse.gemini_backend.gemini_configured", lambda: True)
    monkeypatch.setattr(dispatch, "_new_gemini_fallback_client", lambda: gemini)


def _call(client, calls=None):
    return dispatch._call_with_retry_inner_impl(
        client, model="claude-sonnet-5 (CLI)", messages=[{"role": "user", "content": "hi"}], tools=[], config=None,
        call_log=calls,
    )


@pytest.mark.parametrize("text", [
    "You've hit your usage limit. Resets at 5pm", "Claude usage limit reached|1760000000", "HTTP 429 too many requests",
    "rate limit exceeded",
])
def test_detector_catches_limit_wording(text):
    assert dispatch._is_usage_limit_text(text)


def test_detector_ignores_ordinary_errors():
    assert not dispatch._is_usage_limit_text("not signed in")
    assert not dispatch._is_usage_limit_text("file 14290 not found")


def test_claude_cli_raises_usage_limit_instead_of_answer_text(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("Claude usage limit reached, resets at 5pm")

    monkeypatch.setattr("dourmouse.code_backends.run_code_task", boom)
    client = dispatch.ClaudeCliClient(tab="t")
    with pytest.raises(dispatch.UsageLimitError):
        client.chat.completions.create(model="m", messages=[{"role": "user", "content": "hi"}], tools=[])


def test_claude_cli_other_errors_stay_honest_text(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("CLI not signed in")

    monkeypatch.setattr("dourmouse.code_backends.run_code_task", boom)
    client = dispatch.ClaudeCliClient(tab="t")
    out = client.chat.completions.create(model="m", messages=[{"role": "user", "content": "hi"}], tools=[])
    assert out.choices[0].message.content.startswith("CLAUDE ORCHESTRATOR (reported honestly)")


@pytest.mark.parametrize("exc", [
    dispatch.UsageLimitError("usage limit reached"), dispatch.UsageLimitError("HTTP Error 429: too many requests"),
])
def test_gemini_answers_sets_badge_and_claude_is_skipped_then_retried(monkeypatch, exc):
    dispatch.reset_backend_health()
    gemini = _Answering("from gemini")
    _gemini_on(monkeypatch, gemini)
    claude = _Limited(exc)
    calls: list = []
    out = _call(claude, calls)
    msg = out.choices[0].message
    assert msg.content == "from gemini"
    assert msg.dourmouse_backend_fallback["backend"] == "Gemini"
    assert msg.dourmouse_backend_fallback["reason"] == "Claude CLI usage limit"
    assert claude.calls == 1

    # inside the 30 minute cooldown Claude is not called again
    out = _call(claude)
    assert out.choices[0].message.content == "from gemini" and claude.calls == 1
    assert out.choices[0].message.dourmouse_backend_fallback["backend"] == "Gemini"

    # after the cooldown Claude is tried again
    label = dispatch._backend_label(claude)
    until, why = dispatch._dead_backends[label]
    assert until - time.monotonic() > 1700 and why == "it hit its usage limit"
    dispatch._dead_backends[label] = (time.monotonic() - 1, why)
    _call(claude)
    assert claude.calls == 2
    dispatch.reset_backend_health()


def test_other_refusals_keep_the_ten_minute_cooldown(monkeypatch):
    dispatch.reset_backend_health()
    dispatch._mark_backend_dead(object(), RuntimeError("HTTP Error 402"), "X")
    assert 500 < dispatch._dead_backends["X"][0] - time.monotonic() <= 600
    dispatch.reset_backend_health()


def test_plain_reason_and_unavailable():
    exc = dispatch.UsageLimitError("x")
    assert dispatch._backend_unavailable(exc)
    assert dispatch._plain_reason(exc) == "it hit its usage limit"
