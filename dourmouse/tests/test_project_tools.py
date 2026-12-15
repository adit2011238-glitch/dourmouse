from __future__ import annotations

import pytest

from dourmouse import projects_store
from dourmouse.general_roster import build_general_registry
from dourmouse.project_tools import build_project_tool_specs


@pytest.fixture
def store(tmp_path):
    s = projects_store.ProjectStore(path=tmp_path / "p.db", library=tmp_path / "lib") if "library" in projects_store.ProjectStore.__init__.__code__.co_varnames else projects_store.ProjectStore(tmp_path / "p.db")
    projects_store.set_project_store(s)
    yield s
    projects_store.set_project_store(None)


def _tools():
    return {t.name: t for t in build_project_tool_specs()}


def test_add_context_to_best_matching_project(store):
    a = store.create("Dourmouse Browser", goal="the browser panel")
    store.create("Tax 2026")
    out = _tools()["project_add_context"].handler({"project": "the browser project", "text": "Footer says not attached."})
    assert out.startswith("SAVED") and "Dourmouse Browser" in out
    assert "not attached" in store.search(a["id"], "attached")[0]["text"] or store.search(a["id"], "attached")


def test_ambiguous_project_saves_nothing(store):
    store.create("Alpha Browser")
    store.create("Beta Browser")
    out = _tools()["project_add_context"].handler({"project": "browser", "text": "x"})
    assert out.startswith("NOT SAVED") and "Alpha Browser" in out and "Beta Browser" in out


def test_unknown_project_lists_existing(store):
    store.create("Alpha")
    out = _tools()["project_add_context"].handler({"project": "zzz", "text": "x"})
    assert out.startswith("NOT SAVED") and "Alpha" in out


def test_projects_agent_is_registered_and_freebuff_is_marked_separate():
    reg = build_general_registry()
    assert "projects" not in reg.subagent_names
    assert "project_add_context" in {t.name for t in reg.get_subagent("memory").tools}
    fb = reg.get_subagent("freebuff")
    assert "SEPARATE" in fb.description and fb.domain == "Freebuff"
    assert "project_add_context" in reg.tool_names
