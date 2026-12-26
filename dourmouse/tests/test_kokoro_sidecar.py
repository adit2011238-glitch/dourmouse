"""Kokoro runs in a sidecar venv when the app's own Python is too new for it (finding: CI and the Mac venv are 3.14)."""

import base64
import os
import stat
import sys
from pathlib import Path

import pytest

from dourmouse import voice

FAKE = """#!{py}
import base64, json, sys
print(json.dumps({{"ok": True, "ready": True}}), flush=True)
for line in sys.stdin:
    req = json.loads(line)
    if req["text"] == "boom":
        print(json.dumps({{"ok": False, "error": "no audio"}}), flush=True)
    else:
        print(json.dumps({{"ok": True, "wav": base64.b64encode(b"RIFF-" + req["voice"].encode()).decode()}}), flush=True)
"""


@pytest.fixture()
def sidecar(tmp_path, monkeypatch):
    if sys.platform == "win32":
        pytest.skip("the fake interpreter is a POSIX script")
    root = tmp_path / "kokoro-venv"
    (root / "bin").mkdir(parents=True)
    (root / "lib" / "python3.12" / "site-packages" / "kokoro").mkdir(parents=True)
    py = root / "bin" / "python"
    py.write_text(FAKE.format(py=sys.executable))
    py.chmod(py.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("DOURMOUSE_KOKORO_PYTHON", str(py))
    monkeypatch.setattr(voice, "_kokoro_proc", None)
    yield str(py)
    proc = voice._kokoro_proc
    if proc is not None:
        proc.kill()


def test_sidecar_is_found_only_when_kokoro_is_installed_in_it(sidecar, tmp_path, monkeypatch):
    assert voice.kokoro_sidecar_python() == sidecar
    monkeypatch.setenv("DOURMOUSE_KOKORO_PYTHON", str(tmp_path / "nope" / "python"))
    assert voice.kokoro_sidecar_python() is None


def test_sidecar_round_trip_and_error(sidecar):
    wav = voice._kokoro_sidecar_speak("hello", sidecar)
    assert wav == b"RIFF-" + voice.kokoro_voice().encode()
    again = voice._kokoro_sidecar_speak("hello again", sidecar)  # the same worker answers
    assert again == wav
    with pytest.raises(voice.VoiceNotConfiguredError, match="no audio"):
        voice._kokoro_sidecar_speak("boom", sidecar)


def test_worker_file_is_standard_library_plus_kokoro_only():
    src = Path(voice.__file__).with_name("kokoro_worker.py").read_text(encoding="utf-8")
    assert "import dourmouse" not in src and "from dourmouse" not in src
    assert base64 and os
