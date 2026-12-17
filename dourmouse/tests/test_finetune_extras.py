"""Coverage report, playbook skills, Dell archive script (offline), hooks into the browser agent."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from dourmouse import skills
from dourmouse.finetune import coverage, synth

ROOT = Path(__file__).resolve().parents[2]


def test_coverage_counts_real_tasks_only_and_names_a_playbook():
    steps = synth.make_steps(70, origin="real", seed=1) + synth.make_steps(40, origin="synthetic", seed=2)
    rep = coverage.report(["com.whatsapp", "com.example.unknown"], steps)
    by = {r["app"]: r for r in rep["apps"]}
    assert by["com.whatsapp"]["real_tasks"] == 14 and by["com.whatsapp"]["ready_to_train"] is False
    assert by["com.whatsapp"]["playbook"] == "phone-playbook-messaging"
    assert by["com.example.unknown"]["real_tasks"] == 0 and "generic" in by["com.example.unknown"]["playbook"]
    assert "needs 30" in coverage.render(rep) or "needs" in coverage.render(rep)


def test_coverage_is_ready_at_thirty_real_tasks():
    rep = coverage.report([], synth.make_steps(150, origin="real", seed=1))
    assert any(r["ready_to_train"] for r in rep["apps"])


def test_every_playbook_loads_with_keywords_and_the_hard_rules():
    got = {s.name: s for s in skills.load_skills()}
    for name in ("messaging", "chrome", "notes", "classroom", "files", "new-app"):
        sk = got[f"phone-playbook-{name}"]
        assert sk.description and sk.keywords and len(sk.body) > 400
    assert "draft_first" in got["phone-playbook-messaging"].body
    assert "never" in got["phone-playbook-classroom"].body.lower() and "Turn in" in got["phone-playbook-classroom"].body
    assert "PEOPLE_TAGS" in got["phone-playbook-new-app"].body


def test_playbook_keywords_route_the_right_playbook():
    names = lambda p: [s.name for s in skills.relevant_skills(p)]  # noqa: E731
    assert "phone-playbook-classroom" in names("check my classroom assignments")
    assert "phone-playbook-messaging" in names("reply to the whatsapp chat")
    assert "phone-playbook-notes" in names("write this in my notes")


def test_runbook_exists_and_names_every_command():
    text = (ROOT / "docs" / "TRAINING_RUNBOOK.md").read_text()
    for cmd in ("stats", "coverage", "build", "train", "predict", "gate", "finetune_archive_dell.sh"):
        assert cmd in text


def test_archive_script_sends_nothing_when_the_dell_is_unreachable(tmp_path):
    data = tmp_path / "ds"
    data.mkdir()
    (data / "a.jsonl").write_text("{}")
    key = tmp_path / "archive_key"
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "DELL_HOST": "127.0.0.1", "DELL_KEY": str(tmp_path / "nokey"),
           "ARCHIVE_KEY_FILE": str(key)}
    r = subprocess.run(["bash", str(ROOT / "scripts" / "finetune_archive_dell.sh"), "--dry-run", str(data)],
                       capture_output=True, text=True, env=env, timeout=40)
    assert r.returncode == 3 and "not reachable" in r.stderr and "nothing was sent" in r.stderr
    assert not key.exists()  # no key is created for a run that cannot send


def test_archive_script_rejects_a_missing_folder(tmp_path):
    r = subprocess.run(["bash", str(ROOT / "scripts" / "finetune_archive_dell.sh"), "--dry-run", str(tmp_path / "nope")],
                       capture_output=True, text=True, env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}, timeout=20)
    assert r.returncode == 2


def test_archive_encryption_round_trips_with_the_script_settings(tmp_path):
    src = tmp_path / "x.txt"
    src.write_text("masked trace line")
    key = tmp_path / "k"
    key.write_text("k" * 40)
    enc = tmp_path / "x.enc"
    cmd = f"tar -czf - -C {tmp_path} x.txt | openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt -pass file:{key} -out {enc}"
    subprocess.run(["bash", "-c", cmd], check=True)
    out = subprocess.run(["bash", "-c", f"openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass file:{key} -in {enc} | tar -xzOf -"],
                         capture_output=True, text=True, check=True).stdout
    assert out == "masked trace line" and b"masked" not in enc.read_bytes()


def test_browser_agent_steps_reach_the_trace(monkeypatch, tmp_path):
    monkeypatch.setenv("DOURMOUSE_CONFIG_DIR", str(tmp_path))
    from dourmouse import browser_agent
    from dourmouse.finetune import trace

    trace.new_task("b1")
    trace.observe_browser("URL: https://news.example.com/a\nTITLE: t\nELEMENTS:\n- e1 [a] 'Priya Sharma'\n")
    browser_agent._step("click", "Priya Sharma")
    browser_agent._trace_finish("CLICKED", False)  # the browser call that follows the step ends
    browser_agent._step("snapshot", "ignored")
    lines = [json.loads(x) for x in trace.trace_path().read_text().splitlines()]
    assert len(lines) == 1 and lines[0]["src"] == "browser" and "Priya" not in json.dumps(lines[0])
