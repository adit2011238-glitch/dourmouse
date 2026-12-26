"""Kokoro local voice: engine order, WAV output, fallback to the Mac voice."""
from __future__ import annotations

import sys
import types
import wave
import io

import pytest

from dourmouse import voice as voice_module


@pytest.fixture
def fake_kokoro(monkeypatch):
    np = pytest.importorskip("numpy")
    mod = types.ModuleType("kokoro")

    class KPipeline:
        def __init__(self, lang_code="a"):
            pass

        def __call__(self, text, voice="af_heart"):
            yield ("g", "p", np.zeros(2400, dtype="float32"))

    mod.KPipeline = KPipeline
    monkeypatch.setitem(sys.modules, "kokoro", mod)
    monkeypatch.setenv("DOURMOUSE_VOICE", "1")
    monkeypatch.setattr(voice_module, "_kokoro_pipeline", None)
    return mod


def test_kokoro_wins_and_returns_wav(fake_kokoro):
    assert voice_module.tts_engine() == "kokoro"
    data = voice_module.text_to_speech("hello there")
    with wave.open(io.BytesIO(data)) as w:
        assert w.getframerate() == 24000 and w.getnchannels() == 1


def test_kokoro_failure_falls_back_to_say(fake_kokoro, monkeypatch):
    def boom(_t):
        raise voice_module.VoiceNotConfiguredError("kokoro failed: x")
    monkeypatch.setattr(voice_module, "_kokoro_speak", boom)
    monkeypatch.setattr(voice_module.shutil, "which", lambda _c: "/usr/bin/say")
    monkeypatch.setattr(voice_module, "_say_speak", lambda _t: b"SAYWAV")
    assert voice_module.text_to_speech("hi") == b"SAYWAV"


def test_without_kokoro_say_still_works(monkeypatch):
    monkeypatch.setitem(sys.modules, "kokoro", None)
    monkeypatch.setitem(sys.modules, "piper", None)
    monkeypatch.setenv("DOURMOUSE_VOICE", "1")
    monkeypatch.setattr(voice_module.shutil, "which", lambda _c: "/usr/bin/say")
    assert voice_module.tts_engine() == "say"
