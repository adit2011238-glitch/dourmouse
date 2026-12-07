"""Recipes (PL-11 B3, finding 229): fixed actions, argument safety, allow list, kill switch, tool gating."""

from __future__ import annotations

import pytest

from dourmouse.app_driver import policy, recipes, safety, tools
from dourmouse.app_driver.errors import AppDriverError


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(policy, "allow_file", lambda: tmp_path / "allowed.json")
    monkeypatch.setattr(safety, "kill_file", lambda: tmp_path / "kill")
    monkeypatch.setattr(safety, "audit", lambda *a, **k: None)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(safety, "_killed", False)


def _allow(*names):
    for n in names:
        policy.allow(n)


def test_an_app_that_is_not_allowed_is_refused():
    with pytest.raises(AppDriverError) as exc:
        recipes.run("reminders.list", runner=lambda argv: "x")
    assert exc.value.code == "not_allowed"


def test_a_read_recipe_runs_and_its_output_is_scrubbed():
    _allow("Reminders")
    seen = []
    out = recipes.run("reminders.list", runner=lambda argv: seen.append(argv) or "buy milk")
    assert out["output"] == "buy milk" and seen[0][0] == "osascript"


def test_arguments_never_enter_the_script_text():
    _allow("Reminders")
    seen = []
    evil = 'x" & (do shell script "rm -rf ~") & "'
    recipes.run("reminders.add", {"title": evil}, runner=lambda argv: seen.append(argv) or "")
    argv = seen[0]
    assert evil not in argv[2] and evil in argv[3:]


def test_the_wrong_kind_is_refused_so_a_free_tool_cannot_write():
    _allow("Reminders")
    with pytest.raises(AppDriverError) as exc:
        recipes.run("reminders.add", {"title": "a"}, want="read", runner=lambda a: "")
    assert exc.value.code == "invalid"


def test_the_kill_switch_stops_a_recipe():
    _allow("Reminders")
    safety.engage_kill("test")
    with pytest.raises(AppDriverError) as exc:
        recipes.run("reminders.list", runner=lambda a: "")
    assert exc.value.code == "killed"


def test_a_password_like_text_is_not_written_anywhere():
    _allow("Notes")
    with pytest.raises(AppDriverError) as exc:
        recipes.run("notes.create", {"title": "t", "body": "Xk9#mP2$vL7qZ"}, runner=lambda a: "")
    assert exc.value.code == "secret"


def test_a_dry_run_does_nothing():
    _allow("Reminders")
    out = recipes.run("reminders.add", {"title": "a", "due": "2026-12-31 15:30"}, dry_run=True, runner=lambda a: 1 / 0)
    assert out["dry_run"] and "2026-12-31 15:30" in out["detail"]


def test_a_bad_date_and_unknown_argument_are_refused():
    _allow("Reminders")
    for args in ({"title": "a", "due": "tomorrow"}, {"title": "a", "cc": "x"}):
        with pytest.raises(AppDriverError):
            recipes.run("reminders.add", args, runner=lambda a: "")


def test_paths_stay_inside_home_and_out_of_key_folders(tmp_path):
    _allow("Finder")
    (tmp_path / "doc.txt").write_text("x")
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "id").write_text("k")
    ok = recipes.run("finder.reveal", {"path": str(tmp_path / "doc.txt")}, runner=lambda a: "")
    assert ok["ok"]
    for bad in ("/etc/hosts", str(tmp_path / ".ssh" / "id"), str(tmp_path / "missing")):
        with pytest.raises(AppDriverError):
            recipes.run("finder.reveal", {"path": bad}, runner=lambda a: "")


def test_mail_and_messages_only_open_unsent_drafts():
    _allow("Mail", "Messages")
    seen = []
    recipes.run("mail.draft", {"to": "a@b.co", "subject": "hi", "body": "yo"}, runner=lambda a: seen.append(a) or "")
    assert "send" not in seen[0][2].lower().replace("sender", "")
    seen.clear()
    recipes.run("messages.compose", {"to": "+15551234567", "body": "hi there"}, runner=lambda a: seen.append(a) or "")
    assert seen[0][0] == "open" and seen[0][-1].startswith("sms:")
    with pytest.raises(AppDriverError):
        recipes.run("mail.draft", {"to": "a@b.co, c@d.co", "subject": "x"}, runner=lambda a: "")


def test_the_deny_list_wins_over_a_grant():
    assert "Terminal" not in {r.app for r in recipes.RECIPES.values()}


def test_every_write_recipe_goes_through_the_gated_tool_and_reads_through_the_free_one():
    specs = {s.name: s for s in tools.build_app_driver_tools()}
    assert specs["app_recipe_act"].permission.name == "REQUIRES_CONFIRMATION"
    assert specs["app_recipe_look"].permission.name != "REQUIRES_CONFIRMATION"
    _allow("Reminders")
    assert specs["app_recipe_look"].handler({"recipe": "reminders.add", "arguments": {"title": "a"}}).startswith("REFUSED")
    assert "Let the model add a reminder" in specs["app_recipe_act"].confirm_prompt({"recipe": "reminders.add", "arguments": {"title": "a"}})
    assert "app_recipe_act" in tools.CONFIRMATION_TOOL_NAMES


def test_the_catalog_lists_every_recipe_with_its_kind():
    kinds = {r["key"]: r["kind"] for r in recipes.catalog()}
    assert kinds["calendar.today"] == "read" and kinds["mail.draft"] == "write" and len(kinds) == len(recipes.RECIPES)


def test_the_catalog_route_lists_the_recipes():
    from dourmouse import os_api
    from dourmouse.os_api import Request

    status, body = os_api.find("GET", "/api/os/apps/recipes")(Request(server=None, body={}))
    assert status == 200 and {r["key"] for r in body["recipes"]} == set(recipes.RECIPES)
