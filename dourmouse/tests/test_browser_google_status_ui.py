"""The Browser page tells the owner the next Google sign-in step without a manual refresh (finding 254)."""

from __future__ import annotations

from pathlib import Path

SRC = (Path(__file__).resolve().parents[2] / "ui/assets/os/screens/browser/index.js").read_text(encoding="utf-8")


def test_state_is_polled_and_the_timer_is_cleared():
    assert "setInterval(" in SRC and "refreshGoogle()" in SRC
    assert "clearInterval(googleTimer)" in SRC
    assert "startGooglePoll();" in SRC


def test_messages_name_the_next_step_and_the_account():
    assert "Click Connect the AI" in SRC
    assert "Connected. The AI can use your Google session" in SRC
    assert "d.account" in SRC


def test_connect_is_the_primary_button_while_signing_in():
    assert "kind: googleStep === 'signing_in' ? 'primary' : ''" in SRC
