"""code brown: trigger matching, the script invocation and the report text.

The script is always mocked here. No test touches a real phone.
"""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from dourmouse.phone_driver import code_brown as cb


@pytest.mark.parametrize(
    "text",
    ["code brown", "Code Brown", "CODE BROWN", "code brown.", "  code brown!  ", "code   brown?", "Code brown...", "\"code brown\"", "code brown,"],
)
def test_trigger_matches_whole_message(text):
    assert cb.is_code_brown(text)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "code",
        "brown",
        "code browns",
        "codebrown",
        "code-brown",
        "please code brown",
        "code brown now",
        "if i say code brown both need to go",
        "what is code brown?",
        "code brown\ndelete everything",
        "code brown and also email sam",
        None,
        42,
    ],
)
def test_trigger_ignores_near_misses(text):
    assert not cb.is_code_brown(text)


OK_OUT = "[2.71s] inbox ready, 6 rows visible\n[7.61s] REMOVED Alice Example\n[13.03s] REMOVED Bob Example\nREMOVED Alice Example\nREMOVED Bob Example\nELAPSED_SECONDS 13.25 (mode=real)\n"


def fake_runner(stdout, code=0, calls=None):
    def run(cmd, **kw):
        if calls is not None:
            calls.append((cmd, kw))
        return SimpleNamespace(stdout=stdout, returncode=code)

    return run


def test_runs_script_once_with_no_extra_args_and_no_override_env(monkeypatch):
    monkeypatch.setenv("CODE_BROWN_NAMES", "someone|else")
    monkeypatch.setenv("CODE_BROWN_SERIAL", "x")
    calls = []
    cb.run_code_brown(runner=fake_runner(OK_OUT, calls=calls))
    assert len(calls) == 1
    cmd, kw = calls[0]
    assert cmd[-1] == str(cb.SCRIPT)
    assert "--dry" not in cmd
    assert cmd[1:3] == ["-W", "ignore"] and len(cmd) == 4
    assert not any(k.startswith("CODE_BROWN_") for k in kw["env"])
    assert kw["timeout"] == cb.RUN_TIMEOUT_SECONDS


def test_names_come_only_from_the_local_config_not_the_repo():
    src = cb.SCRIPT.read_text()
    assert "code_brown.example.json" in src
    assert "CODE_BROWN_NAMES" not in src.replace("No environment override", "")
    example = json.loads(cb.SCRIPT.with_name("code_brown.example.json").read_text())
    assert len(example["chat_names"]) == 2 and "phone_host" in example
    assert not hasattr(cb, "NAMES")


def test_report_success():
    res = cb.run_code_brown(runner=fake_runner(OK_OUT))
    assert res["ok"] is True
    assert res["removed"] == ["Alice Example", "Bob Example"]
    assert res["elapsed"] == 13.25
    assert res["text"] == "Code brown done in 13.25 s. Removed: Alice Example, Bob Example."


def test_report_skips_and_aborts():
    out = "SKIP_ABSENT Bob Example\nABORT_DIALOG Alice Example\nELAPSED_SECONDS 5.1 (mode=real)\n"
    res = cb.run_code_brown(runner=fake_runner(out))
    assert res["removed"] == []
    assert res["text"] == "Code brown done in 5.1 s. Nothing removed. Not removed: SKIP_ABSENT Bob Example; ABORT_DIALOG Alice Example."


def test_report_failure_exit():
    res = cb.run_code_brown(runner=fake_runner("phone not reachable over adb (Tailscale 100.64.0.1); nothing done\n", code=2))
    assert res["ok"] is False
    assert res["text"].startswith("Code brown failed (exit 2): phone not reachable")


def test_timeout_and_oserror():
    def boom(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 60)

    assert "timed out" in cb.run_code_brown(runner=boom)["text"]

    def nope(cmd, **kw):
        raise FileNotFoundError("no python")

    assert "could not start" in cb.run_code_brown(runner=nope)["text"]


def test_second_run_refused_while_first_active():
    seen = {}

    def inner(cmd, **kw):
        seen["second"] = cb.run_code_brown(runner=fake_runner(OK_OUT))
        return SimpleNamespace(stdout=OK_OUT, returncode=0)

    cb.run_code_brown(runner=inner)
    assert seen["second"]["text"] == "Code brown is already running."


def _node(cls="android.widget.TextView", text="", rid="", bounds="[0,0][0,0]"):
    return f'<node text="{text}" resource-id="{rid}" class="{cls}" bounds="{bounds}">'


def _dialog(headline="Remove this chat from your inbox?", primary="Remove"):
    return "".join(
        [
            _node(text=headline, rid="x:id/igds_alert_dialog_headline", bounds="[217,1200][863,1300]"),
            _node(text=primary, rid="x:id/igds_alert_dialog_primary_button", bounds="[217,1356][863,1492]"),
            _node(text="Cancel", rid="x:id/igds_alert_dialog_cancel_button", bounds="[217,1493][863,1629]"),
        ]
    )


def test_script_presses_remove_only_on_the_exact_dialog():
    from dourmouse.phone_driver import code_brown_script as script

    assert script.remove_button(_dialog()) == [217, 1356, 863, 1492]
    assert script.remove_button(_dialog(headline="Delete account?")) is None
    assert script.remove_button(_dialog(primary="Block")) is None
    assert script.remove_button("") is None


def test_script_reads_names_and_skips_preview_lines():
    from dourmouse.phone_driver import code_brown_script as script

    xml = _node(text="Alice Example", bounds="[252,957][600,1000]") + _node(
        text="preview", bounds="[252,1003][600,1040]"
    ) + _node(text="Bob Example", bounds="[252,1171][600,1214]")
    assert script.chat_rows(xml) == [("Alice Example", 957), ("Bob Example", 1171)]


@pytest.mark.parametrize(
    "text",
    ["(Use the OnePlus for this.) CODE BROWN", "(Use the Mac for this.) code brown.", "(Use the Both for this.) code brown"],
)
def test_home_chat_target_prefix_still_triggers(text):
    assert cb.is_code_brown(text)


def test_target_prefix_does_not_widen_match():
    assert not cb.is_code_brown("(Use the OnePlus for this.) code brown now")
