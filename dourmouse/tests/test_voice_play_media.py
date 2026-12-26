"""Voice: internal notes never reach the model or the speaker, and 'play X' finds and opens a Library title."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from dourmouse import dell_library
from dourmouse.internal_notes import scrub_history_notes, strip_internal_notes

NOTE = "[DOURMOUSE: plan step(s) not executed via tools — STEP 2/2 (security): check it]"
ROOT = Path(__file__).resolve().parents[2]


def test_strip_removes_the_caveat_and_keeps_the_answer():
    assert strip_internal_notes("Playing Sintel.\n\n" + NOTE) == "Playing Sintel."
    assert strip_internal_notes("Hi.\n\n[DOURMOUSE: no tool ran for this reply, so nothing was re-checked.]\n") == "Hi."
    assert strip_internal_notes("plain") == "plain"


def test_history_is_scrubbed_before_the_model_reads_it_but_system_notes_stay():
    msgs = [
        {"role": "assistant", "content": "Done.\n\n" + NOTE},
        {"role": "user", "content": "play it"},
        {"role": "system", "content": "[PLAN CHECKPOINT] keep"},
    ]
    assert scrub_history_notes(msgs) == 1
    assert msgs[0]["content"] == "Done."
    assert msgs[2]["content"].startswith("[PLAN CHECKPOINT]")


@pytest.mark.skipif(not shutil.which("node"), reason="node missing")
def test_voice_helper_strips_internals_before_speech():
    code = (
        "import {speakableReply, stripInternals} from './ui/assets/os/screens/voice/helpers.js';"
        "console.log(JSON.stringify([speakableReply({status:'done', reply:'Playing Sintel.\\n\\n" + NOTE.replace("'", "") + "'}),"
        "stripInternals('Ok.\\n\\n[PLAN CHECKPOINT] The following plan step(s) have not been executed')]));"
    )
    out = subprocess.run(["node", "--input-type=module", "-e", code], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == ["Playing Sintel.", "Ok."]


@pytest.fixture
def library(monkeypatch):
    monkeypatch.delenv("DOURMOUSE_JELLYFIN_KEY", raising=False)
    monkeypatch.setattr(dell_library, "all_titles", lambda: ["Sintel (2010)", "Night of the Living Dead", "Big Buck Bunny (2008)"])


def test_find_matches_a_title_with_a_spoken_verb(library):
    assert dell_library.find("play night of the living dead")["matches"] == ["Night of the Living Dead"]
    assert dell_library.find("sintel")["matches"] == ["Sintel (2010)"]


def test_missing_title_is_said_plainly_and_opens_nothing(library, monkeypatch):
    opened = []
    monkeypatch.setattr(dell_library, "_open_in_pane", lambda url: opened.append(url))
    out = dell_library.play_tool({"title": "Before Sunset"})
    assert out.startswith("NOT IN THE LIBRARY") and not opened


def test_play_opens_the_jellyfin_player_in_the_pane(library, monkeypatch):
    opened = []
    monkeypatch.setattr(dell_library, "_open_in_pane", lambda url: opened.append(url))
    out = dell_library.play_tool({"title": "Sintel"})
    assert out.startswith("PLAYING") and "Sintel (2010)" in out
    assert opened and ":8096/web/" in opened[0] and "Sintel%20%282010%29" in opened[0]


def test_jellyfin_key_is_never_in_a_result(monkeypatch):
    monkeypatch.setenv("DOURMOUSE_JELLYFIN_KEY", "SECRETKEY123")
    monkeypatch.setattr(dell_library, "_jellyfin_titles", lambda q: ["Sintel"])
    assert "SECRETKEY123" not in dell_library.find_tool({"query": "sintel"})


def test_tools_are_in_the_roster_and_the_shared_desk():
    from dourmouse import dispatch

    assert "library_play" in dispatch.SHARED_DESK_TOOLS and "library_find" in dispatch.SHARED_DESK_TOOLS
    src = (ROOT / "dourmouse" / "general_roster.py").read_text()
    assert 'name="library_play"' in src and 'name="library_find"' in src
