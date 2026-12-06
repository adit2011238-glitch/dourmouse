"""PL-11 B2 (finding 218): timed grants on the app allow list."""

from __future__ import annotations

import time

import pytest

from dourmouse.app_driver import AppDriverError, policy


@pytest.fixture()
def lst(tmp_path, monkeypatch):
    monkeypatch.setattr(policy, "allow_file", lambda: tmp_path / "allowed_apps.json")
    return tmp_path


def test_a_standing_entry_has_no_expiry(lst):
    entry = policy.allow("TextEdit", "com.apple.TextEdit")
    assert "expires_at" not in entry and policy.is_allowed("TextEdit", "com.apple.TextEdit")
    assert "seconds_left" not in policy.list_allowed()[0]


def test_a_timed_grant_works_then_stops_by_itself(lst, monkeypatch):
    entry = policy.allow("Notes", "com.apple.Notes", minutes=10)
    assert 590 < entry["expires_at"] - time.time() <= 600
    assert policy.is_allowed("Notes", "com.apple.Notes")
    assert 0 < policy.list_allowed()[0]["seconds_left"] <= 600
    real = time.time
    monkeypatch.setattr(policy.time, "time", lambda: real() + 11 * 60)
    assert not policy.is_allowed("Notes", "com.apple.Notes") and policy.list_allowed() == []
    with pytest.raises(AppDriverError, match="not on the allow list"):
        policy.check_drivable("Notes", "com.apple.Notes", None)


def test_granting_again_renews_a_timed_grant_and_never_makes_a_standing_one_timed(lst):
    first = policy.allow("Notes", "com.apple.Notes", minutes=1)
    renewed = policy.allow("Notes", "com.apple.Notes", minutes=30)
    assert renewed["expires_at"] > first["expires_at"] + 25 * 60
    policy.allow("Mail", "com.apple.mail")
    again = policy.allow("Mail", "com.apple.mail", minutes=5)
    assert "expires_at" not in again


def test_bad_lengths_are_refused(lst):
    for bad in (0, -5, 9999, "soon", float("nan")):
        with pytest.raises(AppDriverError):
            policy.allow("Notes", "com.apple.Notes", minutes=bad)
    assert policy.list_allowed() == []


def test_an_unreadable_expiry_is_no_grant(lst):
    policy._write([{"name": "Notes", "bundle_id": "com.apple.Notes", "expires_at": "tomorrow"}])
    assert not policy.is_allowed("Notes", "com.apple.Notes")


def test_a_denied_app_cannot_get_a_timed_grant_either(lst):
    with pytest.raises(AppDriverError, match="cannot be allowed"):
        policy.allow("Terminal", "com.apple.Terminal", minutes=5)
