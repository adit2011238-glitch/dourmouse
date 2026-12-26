"""Kokoro-82M text-to-speech worker. Runs in its OWN venv (Python < 3.13), never imported by the app.

Kokoro 0.9.x cannot be installed on Python 3.13+, but the app's venv follows the newest Python. So the app
starts this file with the sidecar venv's interpreter and talks to it over stdin/stdout, one JSON object per
line: ``{"text": ..., "voice": ...}`` in, ``{"ok": true, "wav": <base64 16-bit mono WAV>}`` or
``{"ok": false, "error": ...}`` out. Only the Python standard library plus numpy and kokoro are used.
"""

from __future__ import annotations

import base64
import io
import json
import sys
import wave


def _speak(pipe, np, text: str, voice: str) -> bytes:
    chunks = []
    for _gs, _ps, audio in pipe(text, voice=voice):
        if audio is not None:
            chunks.append(np.asarray(audio, dtype="float32").reshape(-1))
    if not chunks:
        raise RuntimeError("kokoro produced no audio")
    pcm = (np.clip(np.concatenate(chunks), -1.0, 1.0) * 32767).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def main() -> int:
    out = sys.stdout
    sys.stdout = sys.stderr  # libraries (spaCy's first-run model download) print; only protocol lines use `out`
    try:
        import numpy as np
        from kokoro import KPipeline

        pipe = KPipeline(lang_code="a")
    except Exception as exc:  # reported once, then the app falls back to piper / say
        out.write(json.dumps({"ok": False, "error": f"kokoro failed to start: {exc}"}) + "\n")
        out.flush()
        return 1
    out.write(json.dumps({"ok": True, "ready": True}) + "\n")
    out.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            wav = _speak(pipe, np, str(req["text"]), str(req.get("voice") or "af_heart"))
            out.write(json.dumps({"ok": True, "wav": base64.b64encode(wav).decode()}) + "\n")
        except Exception as exc:
            out.write(json.dumps({"ok": False, "error": str(exc)[:300]}) + "\n")
        out.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
