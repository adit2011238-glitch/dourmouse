"""Finding #152: VOICE's pure helpers (node) and the source rules for the screen."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_DIR = _ROOT / "ui" / "assets" / "os" / "screens" / "voice"
_NODE = shutil.which("node")


def node(tmp_path, body):
    if _NODE is None:
        pytest.skip("node not on PATH in this environment")
    script = tmp_path / "h.mjs"
    script.write_text(f"import * as h from {(_DIR / 'helpers.js').as_uri()!r};\nconst R = {{}};\n{body}\nconsole.log(JSON.stringify(R));\n", encoding="utf-8")
    proc = subprocess.run([_NODE, str(script)], capture_output=True, text=True, timeout=30, check=False)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


class TestPlan:
    def test_open_panel_maps_to_os_screens_and_refuses_what_has_none(self, tmp_path):
        out = node(tmp_path, """
const open = (panel) => h.planFor('open ' + panel, { recognized: true, command: { action: 'open_panel', args: { panel } } });
R.mail = open('mail'); R.map = open('map'); R.chat = open('chat'); R.research = open('research');
R.globe = open('globe'); R.d3 = open('design3d'); R.odd = open('nonsense');
""")
        assert (out["mail"]["kind"], out["mail"]["slug"]) == ("navigate", "comms")
        assert out["map"]["slug"] == "atlas" and out["chat"]["slug"] == "home" and out["research"]["slug"] == "research"
        assert out["globe"]["kind"] == "refuse" and "classic console" in out["globe"]["say"]
        assert out["d3"]["kind"] == "refuse"
        assert out["odd"]["kind"] == "refuse"

    def test_search_email_close_and_unrecognised(self, tmp_path):
        out = node(tmp_path, """
const cmd = (action, args) => ({ recognized: true, command: { action, args } });
R.search = h.planFor('search for nvidia earnings', cmd('search', { query: 'nvidia earnings' }));
R.email = h.planFor('email sam saying late', cmd('email', { person: 'sam', message: 'running late' }));
R.close = h.planFor('close research', cmd('close_panel', { panel: 'research' }));
R.free = h.planFor('  what is the time ', { ok: true, recognized: false });
R.nul = h.planFor('x', null);
R.unknown = h.planFor('x', cmd('teleport', {}));
""")
        assert out["search"] == {"kind": "chat", "text": "search for nvidia earnings", "say": 'Sending "search for nvidia earnings" to the companion on HOME.'}
        assert out["email"]["text"] == "email sam: running late" and "until you approve" in out["email"]["say"]
        assert out["close"]["kind"] == "refuse"
        # F7: a phrase the parser does not know is never sent to the model as chat
        assert out["free"]["kind"] == "unknown" and "Nothing was sent" in out["free"]["say"]
        assert "text" not in out["free"]
        assert out["nul"]["kind"] == "unknown"
        assert out["unknown"]["kind"] == "refuse" and "teleport" in out["unknown"]["say"]


class TestScreenNames:
    def test_open_a_screen_by_its_registry_name_and_nothing_else(self, tmp_path):
        out = node(tmp_path, """
const screens = [{ id: 'GOALS', slug: 'goals' }, { id: 'TIMETABLE', slug: 'timetable' }];
R.goals = h.planFor('open goals', { recognized: false }, screens);
R.go = h.planFor('Go to the timetable', { recognized: false }, screens);
R.nope = h.planFor('open teleport', { recognized: false }, screens);
R.chatty = h.planFor('open goals and delete everything', { recognized: false }, screens);
R.none = h.planFor('open goals', { recognized: false });
const N = 200000; const t = Date.now();
for (const v of ['open ' + ' '.repeat(N), 'open ' + 'a'.repeat(N), 'go to ' + 'a b '.repeat(N / 4)]) h.screenFromPhrase(v, screens);
R.ms = Date.now() - t;
""")
        assert out["goals"] == {"kind": "navigate", "slug": "goals", "say": "Opening GOALS."}
        assert out["go"]["slug"] == "timetable"
        for k in ("nope", "chatty", "none"):
            assert out[k]["kind"] == "unknown"
        assert out["ms"] < 1500


class TestEngine:
    def test_engine_choice_is_honest_about_what_is_configured(self, tmp_path):
        out = node(tmp_path, """
const on = { stt: 'faster-whisper', whisper_model: 'base' }, off = { stt: 'not-configured' };
R.server = h.chooseEngine(on, { mic: true, speechRecognition: true });
R.browser = h.chooseEngine(off, { mic: true, speechRecognition: true });
R.serverNoMic = h.chooseEngine(on, { mic: false, speechRecognition: true });
R.none = h.chooseEngine(off, { mic: true, speechRecognition: false });
R.nullVoice = h.chooseEngine(null, { mic: false, speechRecognition: false });
R.wake = [h.wakewordTag(null), h.wakewordTag({ enabled: false }), h.wakewordTag({ enabled: true, inference_engine: 'not-configured', capture_engine: 'installed' }), h.wakewordTag({ enabled: true, inference_engine: 'installed', capture_engine: 'installed' })];
R.b64 = [h.stripDataUrl('data:audio/webm;base64,QUJD'), h.stripDataUrl('nope'), h.stripDataUrl('')];
""")
        assert out["server"]["id"] == "server" and "base" in out["server"]["label"]
        assert out["browser"]["id"] == "browser" and "not configured" in out["browser"]["note"]
        assert out["serverNoMic"]["id"] == "browser"
        assert out["none"]["ok"] is False and "Typed commands still work" in out["none"]["note"]
        assert out["nullVoice"]["id"] == "none"
        assert [w["text"] for w in out["wake"]] == ["unknown", "off", "on, missing parts", "enabled"]
        assert out["b64"] == ["QUJD", "", ""]


class TestSource:
    def _src(self):
        return {p.name: p.read_text(encoding="utf-8") for p in _DIR.rglob("*") if p.suffix in {".js", ".css"}}

    def test_no_mockup_sample_text_is_left_and_wakeword_is_not_hardcoded(self):
        text = self._src()["index.js"]
        assert "not configured" not in text, "the wakeword tag must come from the server read"
        assert "open mail" not in text and "running late" not in text

    def test_a_phrase_the_parser_does_not_know_goes_to_the_model_only_when_the_owner_presses_the_chip(self):
        src = self._src()["index.js"]
        assert "SEND TO HOME" in src and "sendText: plan.kind === 'unknown' ? heard : ''" in src
        assert "async function sendToHome(r)" in src
        # the only chat.send calls: the parser's own search or email plans, the chip, and a SPOKEN turn
        assert src.count("ctx.chat.send(") == 3

    def test_every_utterance_goes_through_the_servers_parser(self):
        text = self._src()["index.js"]
        assert "/api/voice/command" in text and "/api/os/voice/info" in text and "/api/voice'" in text
        assert not re.search(r"\bfetch\s*\(", text)

    def test_the_recording_is_bounded_and_the_microphone_is_released(self):
        text = self._src()["index.js"]
        assert "MAX_RECORD_S" in text and "getTracks().forEach((t) => t.stop())" in text
        assert "ctx.every(1000" in text

    def test_every_control_has_a_spec_sentence(self):
        text = self._src()["index.js"]
        assert text.count("data-spec=") >= 2 and "spec: 'Starts capture" in text


class TestPushToTalk:
    def test_a_spoken_unknown_phrase_goes_to_chat_but_a_typed_one_still_does_not(self, tmp_path):
        out = node(tmp_path, """
const none = { ok: true, recognized: false };
R.spoken = h.planFor('what is on my calendar', none, [], { spoken: true });
R.typed = h.planFor('what is on my calendar', none, []);
R.nav = h.planFor('open goals', none, [{ id: 'GOALS', slug: 'goals' }], { spoken: true });
""")
        assert out["spoken"]["kind"] == "chat" and out["spoken"]["text"] == "what is on my calendar"
        assert out["typed"]["kind"] == "unknown" and "text" not in out["typed"]
        assert out["nav"]["kind"] == "navigate"

    def test_a_spoken_yes_never_approves_or_reaches_chat(self, tmp_path):
        out = node(tmp_path, """
R.a = ['yes', 'Send it.', 'go ahead', 'yes do it'].map((t) => h.planFor(t, { ok: true, recognized: false }, [], { spoken: true }));
R.typed = h.planFor('yes', { ok: true, recognized: false }, []);
""")
        assert all(p["kind"] == "refuse" and "text" not in p and "does not approve" in p["say"] for p in out["a"])
        assert out["typed"]["kind"] == "unknown"

    def test_hold_key_rules(self, tmp_path):
        out = node(tmp_path, """
R.def = h.pttKeyCode(undefined); R.bad = h.pttKeyCode('KeyA'); R.ok = h.pttKeyCode('F13');
R.press = h.isHoldKey({ code: 'AltRight', repeat: false }, 'AltRight');
R.repeat = h.isHoldKey({ code: 'AltRight', repeat: true }, 'AltRight');
R.other = h.isHoldKey({ code: 'AltLeft' }, 'AltRight');
R.typing = h.typingTarget({ tagName: 'INPUT' }); R.btn = h.typingTarget({ tagName: 'BUTTON' });
R.tap = h.holdWasReal(1000, 1100); R.hold = h.holdWasReal(1000, 1500);
""")
        assert out["def"] == "AltRight" and out["bad"] == "AltRight" and out["ok"] == "F13"
        assert out["press"] is True and out["repeat"] is False and out["other"] is False
        assert out["typing"] is True and out["btn"] is False
        assert out["tap"] is False and out["hold"] is True

    def test_only_a_finished_reply_is_spoken(self, tmp_path):
        out = node(tmp_path, """
R.done = h.speakableReply({ status: 'done', reply: ' Hello there ' });
R.err = h.speakableReply({ status: 'error', reply: 'partial' });
R.stopped = h.speakableReply({ status: 'stopped', reply: 'x' });
R.none = h.speakableReply(null);
R.wait = h.turnNote({ status: 'waiting' });
""")
        assert out["done"] == "Hello there" and out["err"] == "" and out["stopped"] == "" and out["none"] == ""
        assert "spoken yes does not count" in out["wait"]

    def test_screen_wiring(self):
        src = {p.name: p.read_text(encoding="utf-8") for p in _DIR.rglob("*") if p.suffix == ".js"}["index.js"]
        # hold button, Space on it, global hold key bound to the screen's own signal, release on blur
        assert "pointerdown" in src and "ev.key === ' '" in src and "{ signal: ctx.signal }" in src
        assert "addEventListener('blur', holdEnd" in src
        # local speech only, reply through the server route, barge-in on every new press
        assert "/api/os/voice/speak" in src and "stopSpeaking();\n      st.holding = true" in src
        # transcription stays local and the existing route is the only one used
        assert "/api/os/voice/transcribe" in src and not re.search(r"\bfetch\s*\(", src)
