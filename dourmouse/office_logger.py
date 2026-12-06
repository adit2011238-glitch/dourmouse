"""Persistent, append-only log of real inter-agent traffic (finding #066,
extended by #067 -- "agent ecosystem" Real Pieces #1 and #2).

Three real event streams get a durable home here, closing both the
"message_bus dies on restart" gap AND the "no full chain-of-thought replay"
gap named repeatedly across the agent-ecosystem design review:

- every real ``message_bus`` post (from ``on_post``, exactly like the
  existing memory mirror in ``webui.py`` -- same observer, same swallow-
  exceptions discipline)
- every real ``delegate_parallel`` branch lifecycle event (``start``/
  ``result``, from the same ``event_sink`` the chat SSE and ActivityTracker
  already consume)
- every real per-run dispatch event (finding #067: ``dispatch.py``'s
  ``_emit_event`` now additively tags ``tool_use``/``tool_result``/
  ``thinking_delta``/``assistant_delta``/``assistant_text``/``brain``
  entries with the REAL calling agent -- ``DispatchContext.forced_agent``,
  or ``"orchestrator"`` for the untargeted top-level turn -- and a real,
  per-run ``call_id`` that tells apart two concurrent runs against the same
  agent, something ``forced_agent`` alone cannot do). This is what makes an
  on-demand transcript viewer real instead of scripted demo content: query
  by ``agent`` or by ``call_id`` and get back that run's own real events,
  in order.

Honest scope limit, not silently skipped: this stores the real event
STREAM (tool calls, reasoning deltas, text) per agent/call_id -- it does not
itself reconstruct a formatted "conversation" (grouping deltas into whole
messages, resolving a meeting's several concurrent call_ids into one
timeline) -- that assembly is a read-side/UI concern layered on top of this
real, ordered, durable data.

Same one-connection-per-operation, WAL-mode, workspace-relative default_db()
discipline as every other real store in this codebase (device_wiki/store.py,
research_pipeline/store.py, sentry.py's SentryStore).
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from dourmouse.config import workspace_dir


def default_db() -> Path:
    """Resolved on every call, never at import time (finding #084): an
    import-time constant froze whatever DOURMOUSE_WORKSPACE was when the
    module was first imported, which let the test suite write into the
    real workspace."""
    return workspace_dir() / "office" / "office_log.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    bus_id      TEXT NOT NULL,
    from_agent  TEXT NOT NULL,
    to_agent    TEXT NOT NULL,
    subject     TEXT NOT NULL DEFAULT '',
    body        TEXT NOT NULL DEFAULT '',
    ts          REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_ts ON messages(ts);

CREATE TABLE IF NOT EXISTS fanout_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT NOT NULL,
    phase       TEXT NOT NULL,
    branch_index INTEGER,
    total       INTEGER,
    agent       TEXT NOT NULL DEFAULT '',
    ok          INTEGER,
    error       TEXT NOT NULL DEFAULT '',
    elapsed_s   REAL,
    ts          REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fanout_run ON fanout_events(run_id);
CREATE INDEX IF NOT EXISTS idx_fanout_ts ON fanout_events(ts);

CREATE TABLE IF NOT EXISTS agent_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    agent       TEXT NOT NULL,
    call_id     TEXT NOT NULL,
    depth       INTEGER,
    type        TEXT NOT NULL,
    name        TEXT NOT NULL DEFAULT '',
    text        TEXT NOT NULL DEFAULT '',
    ts          REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_events_agent ON agent_events(agent);
CREATE INDEX IF NOT EXISTS idx_agent_events_call ON agent_events(call_id);
CREATE INDEX IF NOT EXISTS idx_agent_events_ts ON agent_events(ts);

-- R6 (finding #128): the append-only event log. One row per state change
-- anywhere that matters (the research graph, security scans), read by
-- cursor (seq) so a consumer never misses or double-reads an event.
CREATE TABLE IF NOT EXISTS events (
    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           REAL NOT NULL,
    kind         TEXT NOT NULL,
    subject_type TEXT NOT NULL DEFAULT '',
    subject_id   TEXT NOT NULL DEFAULT '',
    actor        TEXT NOT NULL DEFAULT '',
    payload      TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_events_kind ON events(kind);
"""

#: Finding #067: which dispatch.py event types carry real per-agent
#: reasoning/activity worth persisting for an on-demand transcript.
#: Deliberately excludes fanout lifecycle events (already handled by
#: fanout_events above) and low-signal control events (e.g. "stop").
_AGENT_EVENT_TYPES = frozenset({
    "tool_use", "tool_result", "thinking_delta", "assistant_delta",
    "assistant_text", "brain",
})

#: Per-row text cap -- generous enough for a real tool result or a full
#: assistant_text, small enough that one runaway entry can never blow up
#: the log (same discipline message_bus.post's own 1200-char body cap uses).
_MAX_EVENT_TEXT = 4000

#: Streamed token types that are joined into chunks before they are logged (STRESS1-12).
_DELTA_TYPES = frozenset({"thinking_delta", "assistant_delta"})
_DELTA_FLUSH_CHARS = 1500
_DELTA_FLUSH_SECONDS = 0.5


class OfficeLogger:
    """Thread-safe, append-only SQLite log. A pure observer, same contract
    as ``message_bus.on_post``/``ActivityTracker.on_event``: a raising
    write must never break the real bus post or the real chat turn it came
    from, so every public write method swallows its own exceptions."""

    def __init__(self, path: str | Path | None = None) -> None:
        self._path = Path(path) if path is not None else default_db()
        self._lock = threading.Lock()
        self._delta_lock = threading.Lock()
        self._deltas: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self._conn() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)
        self._migrate()

    def _conn(self) -> sqlite3.Connection:
        return sqlite3.connect(str(self._path), timeout=30.0)

    # -- writes ------------------------------------------------------------ #

    def log_message(self, msg: dict[str, Any]) -> None:
        """Observer for ``message_bus.on_post`` -- ``msg`` is the exact dict
        ``MessageBus.post`` returns/passes to its observers."""
        try:
            with self._lock, self._conn() as conn:
                conn.execute(
                    "INSERT INTO messages (bus_id, from_agent, to_agent, subject, body, ts) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        str(msg.get("id", "")),
                        str(msg.get("from", "")),
                        str(msg.get("to", "")),
                        str(msg.get("subject", "")),
                        str(msg.get("body", "")),
                        time.time(),
                    ),
                )
                conn.commit()
        except Exception:
            pass  # an observer must never break the bus (see on_post)

    def on_event(self, entry: dict[str, Any]) -> None:
        """Observer for the chat ``event_sink``. ``delegate_parallel_branch``
        events go to ``fanout_events``; the real-agent-tagged types in
        ``_AGENT_EVENT_TYPES`` (finding #067) go to ``agent_events``, but
        only once actually tagged with a real ``call_id`` (an untagged
        event, e.g. from a caller that never passed ``ctx`` to
        ``_emit_event``, has nothing reliable to key on and is skipped
        rather than logged under a fabricated identity). Everything else is
        a no-op."""
        try:
            etype = entry.get("type")
            if etype == "delegate_parallel_branch":
                self._log_fanout(entry)
            elif etype in _AGENT_EVENT_TYPES and entry.get("call_id"):
                if etype in _DELTA_TYPES:
                    self._buffer_delta(entry)  # STRESS1-12: one row per chunk, not per token
                else:
                    self._flush_deltas()  # every waiting buffer goes first, so rows stay in event order across runs
                    self._log_agent_event(entry)
        except Exception:
            pass  # an observer must never break a real chat turn

    # Streaming deltas arrive one token at a time. Writing one committed row per token put a
    # disk sync on the dispatch thread between every token and filled the table with millions
    # of one-word rows (stress finding STRESS1-12, 2026-10-27). They are now joined per
    # (agent, call_id, type) and written as one row when the chunk is big enough, old enough,
    # when another kind of event arrives for the same run, or when somebody reads.
    def _buffer_delta(self, entry: dict[str, Any]) -> None:
        key = (str(entry.get("agent", "")), str(entry.get("call_id", "")), str(entry.get("type", "")))
        now = time.monotonic()
        with self._delta_lock:
            buf = self._deltas.setdefault(key, {"text": "", "since": now, "depth": entry.get("depth")})
            buf["text"] += str(entry.get("text") or "")
            ready = len(buf["text"]) >= _DELTA_FLUSH_CHARS or now - buf["since"] >= _DELTA_FLUSH_SECONDS
        if ready:
            self._flush_deltas(key[1])

    def _flush_deltas(self, call_id: str | None = None) -> None:
        with self._delta_lock:
            keys = [k for k in self._deltas if call_id is None or k[1] == call_id]
            taken = [(k, self._deltas.pop(k)) for k in keys]
        for (agent, cid, etype), buf in taken:
            text = buf["text"]
            if not text:
                continue
            for i in range(0, len(text), _MAX_EVENT_TEXT):  # the per-row cap still applies
                self._log_agent_event({"agent": agent, "call_id": cid, "type": etype,
                                       "depth": buf.get("depth"), "text": text[i:i + _MAX_EVENT_TEXT]})

    def _migrate(self) -> None:
        """Finding #123: fan-out rows carry the branch's call_id (to join its
        transcript), the caller's, and the branch's task. Older logs gain
        the columns in place; their existing rows simply have them empty."""
        with self._lock, self._conn() as conn:
            have = {r[1] for r in conn.execute("PRAGMA table_info(fanout_events)")}
            for col in ("call_id", "parent_call_id", "task"):
                if col not in have:
                    conn.execute(f"ALTER TABLE fanout_events ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
            conn.commit()

    def _log_fanout(self, entry: dict[str, Any]) -> None:
        with self._lock, self._conn() as conn:
            conn.execute(
                "INSERT INTO fanout_events "
                "(run_id, phase, branch_index, total, agent, ok, error, elapsed_s, ts, call_id, parent_call_id, task) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(entry.get("run_id", "")),
                    str(entry.get("phase", "")),
                    entry.get("index"),
                    entry.get("total"),
                    str(entry.get("agent", "")),
                    None if entry.get("ok") is None else int(bool(entry.get("ok"))),
                    str(entry.get("error", "")),
                    entry.get("elapsed_s"),
                    time.time(),
                    str(entry.get("call_id", "")),
                    str(entry.get("parent_call_id", "")),
                    str(entry.get("task", ""))[:2000],
                ),
            )
            conn.commit()

    def _log_agent_event(self, entry: dict[str, Any]) -> None:
        text = str(entry.get("text") or "")[:_MAX_EVENT_TEXT]
        with self._lock, self._conn() as conn:
            conn.execute(
                "INSERT INTO agent_events (agent, call_id, depth, type, name, text, ts) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    str(entry.get("agent", "")),
                    str(entry.get("call_id", "")),
                    entry.get("depth"),
                    str(entry.get("type", "")),
                    str(entry.get("name", "")),
                    text,
                    time.time(),
                ),
            )
            conn.commit()

    # -- reads ------------------------------------------------------------- #

    def recent_messages(self, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 1000))
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT bus_id, from_agent, to_agent, subject, body, ts "
                "FROM messages ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {"id": r[0], "from": r[1], "to": r[2], "subject": r[3], "body": r[4], "ts": r[5]}
            for r in rows
        ]

    def recent_fanout_events(self, limit: int = 100, run_id: str | None = None) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 1000))
        with self._lock, self._conn() as conn:
            if run_id:
                rows = conn.execute(
                    "SELECT run_id, phase, branch_index, total, agent, ok, error, elapsed_s, ts "
                    "FROM fanout_events WHERE run_id=? ORDER BY id DESC LIMIT ?",
                    (run_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT run_id, phase, branch_index, total, agent, ok, error, elapsed_s, ts "
                    "FROM fanout_events ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [
            {
                "run_id": r[0], "phase": r[1], "index": r[2], "total": r[3], "agent": r[4],
                "ok": None if r[5] is None else bool(r[5]), "error": r[6], "elapsed_s": r[7], "ts": r[8],
            }
            for r in rows
        ]

    # -- R6 (finding #128): the event log ------------------------------------ #

    def add_listener(self, fn: Any) -> None:
        """Called with each appended event (e.g. to wake a standing agent)."""
        self._listeners = [*getattr(self, "_listeners", []), fn]

    def append_event(self, kind: str, subject_type: str = "", subject_id: str = "", actor: str = "",
                     payload: dict[str, Any] | None = None) -> int:
        body = json.dumps(payload or {}, sort_keys=True, default=str)[:8000]
        with self._lock, self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO events (ts, kind, subject_type, subject_id, actor, payload) VALUES (?, ?, ?, ?, ?, ?)",
                (time.time(), kind, subject_type, subject_id, actor, body),
            )
            conn.commit()
            seq = int(cur.lastrowid or 0)
        event = {"seq": seq, "kind": kind, "subject_type": subject_type, "subject_id": subject_id, "actor": actor}
        for fn in list(getattr(self, "_listeners", [])):
            with contextlib.suppress(Exception):  # a listener must never break the log
                fn(event)
        return seq

    def events_since(self, seq: int = 0, kind_prefix: str = "", limit: int = 200) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 2000))
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT seq, ts, kind, subject_type, subject_id, actor, payload FROM events "
                "WHERE seq > ? AND kind LIKE ? ORDER BY seq ASC LIMIT ?",
                (int(seq), kind_prefix.replace("%", "") + "%", limit),
            ).fetchall()
        return [{"seq": r[0], "ts": r[1], "kind": r[2], "subject_type": r[3], "subject_id": r[4],
                 "actor": r[5], "payload": json.loads(r[6] or "{}")} for r in rows]

    def events_since_time(self, since_ts: float, kind_prefix: str = "", limit: int = 5000) -> list[dict[str, Any]]:
        """Events at or after ``since_ts`` (epoch seconds), oldest first; for day counts (finding 208)."""
        limit = max(1, min(int(limit), 20000))
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT seq, ts, kind, subject_type, subject_id, actor, payload FROM events "
                "WHERE ts >= ? AND kind LIKE ? ORDER BY seq ASC LIMIT ?",
                (float(since_ts), kind_prefix.replace("%", "") + "%", limit),
            ).fetchall()
        return [{"seq": r[0], "ts": r[1], "kind": r[2], "subject_type": r[3], "subject_id": r[4],
                 "actor": r[5], "payload": json.loads(r[6] or "{}")} for r in rows]

    def recent_meetings(self, limit: int = 30) -> list[dict[str, Any]]:
        """Finding #123 (A1): recent multi-agent runs, newest first."""
        limit = max(1, min(int(limit), 200))
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT run_id, MIN(ts), MAX(ts), GROUP_CONCAT(DISTINCT agent), MAX(total), "
                "SUM(CASE WHEN phase='result' AND ok=1 THEN 1 ELSE 0 END), "
                "SUM(CASE WHEN phase='result' THEN 1 ELSE 0 END) "
                "FROM fanout_events GROUP BY run_id ORDER BY MAX(id) DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [{"run_id": r[0], "started": r[1], "ended": r[2], "agents": sorted((r[3] or "").split(",")),
                 "branches": r[4], "succeeded": r[5], "finished": r[6]} for r in rows]

    def meeting(self, run_id: str, max_lines: int = 600) -> dict[str, Any]:
        """Finding #123 (A1): one fan-out "meeting" as a single readable
        conversation. Each branch's events (joined by the call_id the branch
        announced) are merged in time order, streamed deltas are folded into
        whole lines, and each branch's task and outcome frame its part."""
        self._flush_deltas()  # tokens still waiting in a buffer belong in the conversation
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT phase, branch_index, agent, ok, error, elapsed_s, ts, call_id, parent_call_id, task "
                "FROM fanout_events WHERE run_id=? ORDER BY id ASC", (run_id,),
            ).fetchall()
            branches: dict[str, dict[str, Any]] = {}
            for phase, idx, agent, ok, error, elapsed, ts, cid, parent, task in rows:
                b = branches.setdefault(cid or f"branch-{idx}", {"index": idx, "agent": agent, "call_id": cid,
                                                               "parent_call_id": parent, "task": "", "started": ts})
                if phase == "start":
                    b["task"], b["started"] = task, ts
                else:
                    b.update(ok=None if ok is None else bool(ok), error=error, elapsed_s=elapsed, ended=ts)
            ids = [c for c in branches if c and not c.startswith("branch-")]
            marks = ",".join("?" * len(ids))  # placeholders only; every value is bound
            query = "SELECT agent, call_id, type, name, text, ts FROM agent_events WHERE call_id IN (" + marks + ") ORDER BY id ASC"  # noqa: S608
            events = conn.execute(query, ids).fetchall() if ids else []
        lines: list[dict[str, Any]] = []
        for b in sorted(branches.values(), key=lambda x: x["started"] or 0):
            lines.append({"agent": b["agent"], "call_id": b["call_id"], "kind": "task", "text": b["task"],
                          "ts": b["started"]})
        last_by_call: dict[str, dict[str, Any]] = {}
        for agent, cid, typ, name, text, ts in events:
            kind = {"assistant_delta": "says", "assistant_text": "says", "thinking_delta": "thinks",
                    "tool_use": "uses", "tool_result": "gets", "brain": "brain"}.get(typ, typ)
            last = last_by_call.get(cid)
            if last and kind in ("says", "thinks") and last["kind"] == kind:
                last["text"] += text  # fold this branch's stream of deltas into one line
                continue
            line = {"agent": agent, "call_id": cid, "kind": kind,
                    "text": (name + ": " if name and kind in ("uses", "gets") else "") + text, "ts": ts}
            lines.append(line)
            last_by_call[cid] = line
        for b in branches.values():
            if "ended" in b:
                lines.append({"agent": b["agent"], "call_id": b["call_id"], "kind": "done",
                              "text": ("finished" if b.get("ok") else "failed: " + (b.get("error") or "")) +
                                      (f" in {b['elapsed_s']}s" if b.get("elapsed_s") is not None else ""),
                              "ts": b["ended"]})
        lines.sort(key=lambda x: x["ts"] or 0)
        return {"run_id": run_id, "branches": sorted(branches.values(), key=lambda x: x["index"] or 0),
                "lines": lines[:max_lines], "truncated": len(lines) > max_lines}

    def recent_runs(self, limit: int = 8) -> list[dict[str, Any]]:
        """B-014: the latest top-level runs (a Home ask, a chat turn), newest first, each with the agent that
        answered, how many tools it called and the start of its answer. An ask answered without any agent tool
        used to leave Activity and the Floor looking as if nothing had happened."""
        self._flush_deltas()
        limit = max(1, min(int(limit), 50))
        with self._lock, self._conn() as conn:
            heads = conn.execute(
                "SELECT call_id, MIN(agent), MAX(ts) AS ended FROM agent_events "
                "WHERE (depth IS NULL OR depth = 0) AND call_id != '' GROUP BY call_id ORDER BY ended DESC LIMIT ?",
                (limit,),
            ).fetchall()
            out = []
            for call_id, agent, ended in heads:
                tools = conn.execute(
                    "SELECT COUNT(*) FROM agent_events WHERE call_id=? AND type='tool_use'", (call_id,)
                ).fetchone()[0]
                last = conn.execute(
                    "SELECT text FROM agent_events WHERE call_id=? AND type IN ('assistant_text','assistant_delta') "
                    "AND text != '' ORDER BY id DESC LIMIT 1", (call_id,)
                ).fetchone()
                out.append({"call_id": call_id, "agent": agent, "at": ended, "tools": tools,
                            "answer": (last[0] if last else "")[:160]})
        return out

    def transcript(
        self, *, agent: str | None = None, call_id: str | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        """Finding #067: the real, on-demand transcript a viewer would
        render -- every persisted dispatch event for one agent (its whole
        history across runs) or one exact ``call_id`` (one specific run),
        OLDEST FIRST (a transcript reads top-to-bottom, unlike the other
        "recent" methods here which are newest-first activity feeds)."""
        self._flush_deltas(call_id or None)  # a reader sees tokens still waiting in a buffer
        limit = max(1, min(int(limit), 2000))
        clauses: list[str] = []
        params: list[Any] = []
        if agent:
            clauses.append("agent=?")
            params.append(agent)
        if call_id:
            clauses.append("call_id=?")
            params.append(call_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                f"SELECT agent, call_id, depth, type, name, text, ts FROM agent_events "
                f"{where} ORDER BY id ASC LIMIT ?",
                (*params, limit),
            ).fetchall()
        return [
            {"agent": r[0], "call_id": r[1], "depth": r[2], "type": r[3], "name": r[4], "text": r[5], "ts": r[6]}
            for r in rows
        ]
