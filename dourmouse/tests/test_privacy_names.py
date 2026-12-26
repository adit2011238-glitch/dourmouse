"""Names, postcodes, places and organisations are swapped for placeholders; the local detector stays local."""

from __future__ import annotations

import json

import pytest

from dourmouse import privacy, privacy_names
from dourmouse.privacy_names import (
    DetectorUnavailable,
    LocalNameDetector,
    NonLocalDetector,
    mask_names,
)

SAMPLE = (
    "From: Priya Sharma <priya@example.org>\n"
    "Dear Rohan, please send the parcel to Flat 4, MG Road, Bengaluru - 560001.\n"
    "Priya works at Acme Technologies Ltd and studied at University of Leeds.\n"
    "Alternative: 10 Downing Street, London SW1A 2AA. Billing ZIP: 94105.\n"
    "Dr Smith will call. The count was 123456 items."
)


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    monkeypatch.delenv("DOURMOUSE_OWNER_NAMES", raising=False)
    monkeypatch.setenv("DOURMOUSE_LOCAL_NAME_DETECTOR", "0")
    monkeypatch.setattr(privacy_names, "allowlist_path", lambda: tmp_path / "none.json")


def _mask(text, **kw):
    m = privacy.PlaceholderMap()
    return mask_names(text, m, **kw), m


def test_sample_masks_names_postcodes_places_orgs():
    (out, counts), m = _mask(SAMPLE)
    for real in ("Priya Sharma", "Rohan", "Bengaluru", "560001", "SW1A 2AA", "94105", "London",
                 "Acme Technologies Ltd", "University of Leeds", "Smith"):
        assert real not in out, real
    assert {"PERSON", "POSTCODE", "PLACE", "ORG"} <= set(counts)
    assert "123456 items" in out  # a bare 6 digit number is not a PIN code
    assert m.restore_text(out) == SAMPLE or "Priya Sharma" in m.restore_text(out)


def test_restore_round_trip():
    (out, _), m = _mask("Dear Rohan, I live in Pune. Postcode: SW1A 2AA")
    assert "[PERSON_1]" in out and "[PLACE_1]" in out and "[POSTCODE_1]" in out
    assert m.restore_text(out) == "Dear Rohan, I live in Pune. Postcode: SW1A 2AA"


def test_owner_name_and_allowlist_are_not_masked(monkeypatch, tmp_path):
    monkeypatch.setenv("DOURMOUSE_OWNER_NAMES", "Adit Agrawal")
    (out, _), _ = _mask("Dear Adit, regards Adit Agrawal. Dear Rohan.")
    assert "Adit" in out and "Agrawal" in out and "Rohan" not in out
    f = tmp_path / "allow.json"
    f.write_text(json.dumps({"names": ["Pune"]}))
    monkeypatch.setattr(privacy_names, "allowlist_path", lambda: f)
    (out, _), _ = _mask("Office in Pune and Delhi")
    assert "Pune" in out and "Delhi" not in out


def test_existing_placeholders_untouched_and_ambiguous_city_needs_context():
    (out, _), _ = _mask("Mail [EMAIL_1] about Reading lists and Portland cement, then visit Austin")
    assert "[EMAIL_1]" in out
    assert "Reading lists" in out and "Portland cement" in out  # ambiguous words need place context
    assert out.endswith("[PLACE_1]")


def test_detector_refuses_non_localhost_and_cloud_model():
    for url in ("https://ollama.com", "http://192.168.1.5:11434", "http://example.com:11434",
                "http://localhost.evil.com:11434"):
        with pytest.raises(NonLocalDetector):
            LocalNameDetector(base_url=url)
    with pytest.raises(NonLocalDetector):
        LocalNameDetector(model="gemma4:31b-cloud")
    assert LocalNameDetector(base_url="http://localhost:11434").model == "qwen3:8b"


class _Resp:
    def __init__(self, items):
        self._b = json.dumps({"message": {"content": json.dumps({"items": items})}}).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._b


def test_detector_masks_what_rules_miss_and_fails_closed_for_t2():
    det = LocalNameDetector(opener=lambda req, timeout: _Resp([{"kind": "PERSON", "text": "Zygmunt Nowak"}]))
    (out, counts), _ = _mask("Ask zygmunt: Zygmunt Nowak knows", detector=det)
    assert "Zygmunt Nowak" not in out and counts.get("PERSON") == 1

    def down(req, timeout):
        raise OSError("connection refused")
    bad = LocalNameDetector(opener=down)
    with pytest.raises(DetectorUnavailable):
        _mask("Zygmunt Nowak", tier="T2", detector=bad)
    (out, _), _ = _mask("Zygmunt Nowak", tier="T1", detector=bad)  # rules only for lower tiers
    assert isinstance(out, str)


def test_gate_masks_t1_and_leaves_t0_public(monkeypatch):
    turn = privacy.TurnPrivacy(chat="t", private=False, placeholders=privacy.PlaceholderMap())
    monkeypatch.setattr(privacy, "classify", lambda *a, **k: ("T1", None))
    out = privacy.gate_tool_result("read_note", {}, "Dear Rohan, from Pune", turn=turn)
    assert "Rohan" not in out and "Pune" not in out
    monkeypatch.setattr(privacy, "classify", lambda *a, **k: ("T0", None))
    assert privacy.gate_tool_result("web_search", {}, "Dear Rohan, from Pune", turn=turn) == "Dear Rohan, from Pune"


def test_gate_fails_closed_for_t2_when_detector_down(monkeypatch):
    monkeypatch.setenv("DOURMOUSE_LOCAL_NAME_DETECTOR", "1")
    monkeypatch.setenv("DOURMOUSE_LOCAL_NAME_URL", "http://127.0.0.1:9")  # nothing listens there
    turn = privacy.TurnPrivacy(chat="t", private=False, placeholders=privacy.PlaceholderMap())
    monkeypatch.setattr(privacy, "classify", lambda *a, **k: ("T2", "mail"))
    store = privacy.PrivacyStore()
    monkeypatch.setattr(store, "consent", lambda source: "allow")
    out = privacy.gate_tool_result("read_mail", {}, "Zygmunt Nowak wrote", turn=turn, store=store)
    assert out.startswith("NOT SENT") and "Nowak" not in out


def test_chat_and_contact_titles_are_masked():
    text = ("Messages chat: Bramwell Oduya\nWhatsApp chat with Tashinga Mbeki\n"
            "Slack DM: Ileana Voss\nGroup: Flat 9 Legends\n{\"sender\": \"Quill\"}")
    (out, _), m = _mask(text)
    for real in ("Bramwell", "Tashinga", "Ileana", "Flat 9 Legends", "Quill"):
        assert real not in out, real
    assert m.restore_text(out) == text


def test_addresses_without_a_street_word():
    (out, _), _ = _mask("Or 14 Riverside Meadows. Address: 7 Kestrel Bank Cottages")
    assert "Riverside" not in out and "Kestrel" not in out


def test_detector_is_on_unless_switched_off(monkeypatch):
    monkeypatch.delenv("DOURMOUSE_LOCAL_NAME_DETECTOR")
    assert privacy_names.detector_from_env() is not None
    for off in ("0", "off", "no", "false"):
        monkeypatch.setenv("DOURMOUSE_LOCAL_NAME_DETECTOR", off)
        assert privacy_names.detector_from_env() is None


def test_bare_pin_after_a_city():
    (out, _), _ = _mask("Office: Kochi 682001")
    assert "682001" not in out and "Kochi" not in out
