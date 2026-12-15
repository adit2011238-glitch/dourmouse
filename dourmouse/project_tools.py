"""Model tools for Dourmouse's OWN Projects (projects_store). These are the projects in the app's Projects screen.
Freebuff Desktop is a separate app with its own projects; its tools are named freebuff_* and are never the answer to
"my project" in Dourmouse."""

from __future__ import annotations

import re
from typing import Any

from dourmouse.projects_store import get_project_store


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(w) > 1}


def find_project(query: str, projects: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """(best match, candidates). A match needs one clear winner: exact name, name contained in the query (or the
    query in the name), else the best word overlap with name and goal. A tie returns no match and the tied list."""
    q = (query or "").strip().lower()
    if not q:
        return None, []
    for p in projects:
        if p["name"].strip().lower() == q:
            return p, [p]
    named = [p for p in projects if p["name"].strip().lower() in q]  # the query spells out a project's name
    if named:
        longest = max(len(p["name"]) for p in named)
        top = [p for p in named if len(p["name"]) == longest]
        return (top[0], top) if len(top) == 1 else (None, top)
    inside = [p for p in projects if q in p["name"].strip().lower()]  # the query is part of project names
    if inside:
        return (inside[0], inside) if len(inside) == 1 else (None, inside)
    qw = _words(q)
    scored = sorted(((len(qw & _words(f"{p['name']} {p.get('goal', '')}")), p) for p in projects), key=lambda x: -x[0])
    scored = [(s, p) for s, p in scored if s > 0]
    if not scored:
        return None, []
    best = scored[0][0]
    top = [p for s, p in scored if s == best]
    return (top[0], top) if len(top) == 1 else (None, top)


def _list(arguments: dict[str, Any]) -> str:
    rows = get_project_store().list(query=str(arguments.get("query") or ""))
    if not rows:
        return "DOURMOUSE PROJECTS: none found."
    return "DOURMOUSE PROJECTS:\n" + "\n".join(
        f"- {p['name']} (id {p['id']}){': ' + p['goal'][:100] if p.get('goal') else ''}" for p in rows[:50])


def _add_context(arguments: dict[str, Any]) -> str:
    text = str(arguments.get("text") or "").strip()
    if not text:
        return "ERROR: project_add_context requires 'text'."
    store = get_project_store()
    projects = store.list()
    ref = str(arguments.get("project") or "")
    byid = next((p for p in projects if p["id"] == ref), None)
    best, cands = (byid, [byid]) if byid else find_project(ref, projects)
    if best is None:
        if cands:
            return ("NOT SAVED: several Dourmouse projects match '" + ref + "': "
                    + ", ".join(p["name"] for p in cands[:6]) + ". Ask the owner which one.")
        names = ", ".join(p["name"] for p in projects[:10]) or "none yet"
        return f"NOT SAVED: no Dourmouse project matches '{ref}'. Existing projects: {names}."
    note = store.remember(best["id"], text)
    return f"SAVED to Dourmouse project '{best['name']}' as project memory (note {note['id']}). It is searched with the project's files."


def _get(arguments: dict[str, Any]) -> str:
    store = get_project_store()
    best, cands = find_project(str(arguments.get("project") or ""), store.list())
    if best is None:
        return "NOT FOUND: " + (", ".join(p["name"] for p in cands[:6]) if cands else "no matching Dourmouse project.")
    d = store.get(best["id"])
    return f"PROJECT {d['name']} (id {d['id']})\nGoal: {d.get('goal', '')}\nInstructions: {str(d.get('instructions', ''))[:1500]}"


def build_project_tool_specs() -> list[Any]:
    from dourmouse.dispatch import Permission, ToolSpec

    def spec(name, desc, props, required, handler):
        return ToolSpec(name=name, description=desc, handler=handler, permission=Permission.REGULAR,
                        parameters={"type": "object", "properties": props, "required": required})

    return [
        spec("project_list", "List the owner's DOURMOUSE Projects (the Projects screen in this app), optionally filtered by a word. "
             "Use this for any request about 'my project' or 'a project in Dourmouse'. Not Freebuff.",
             {"query": {"type": "string"}}, [], _list),
        spec("project_get", "Read one Dourmouse project's goal and instructions by name.",
             {"project": {"type": "string"}}, ["project"], _get),
        spec("project_add_context", "Add a context paragraph to a Dourmouse project. 'project' is its name "
             "(best match) or id. If several projects match, nothing is added and the candidates are returned: ask the owner.",
             {"project": {"type": "string"}, "text": {"type": "string", "description": "the context paragraph"}},
             ["project", "text"], _add_context),
    ]
