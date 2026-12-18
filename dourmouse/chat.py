"""Conversational front end (Claude-Cowork-style) for the General Dispatch Agent.

Turn a single-shot dispatch into a persistent, multi-turn conversation:
- ChatSession keeps the full OpenAI-format message list (system + history) so
  the NVIDIA model has context across turns — the same tool loop from
  dispatch.py, but the caller owns the message list.
- Every turn is persisted as a JSONL audit record under
  <workspace>/sessions/<timestamp>.jsonl, and the full message state is
  snapshotted to <same>.messages.json so a session can be RESUMED later
  (reference-project style state persistence, adapted).
- The REPL (`python -m dourmouse.chat`) is the Cowork-like terminal:
  type prompts, get answers, approve/decline confirmation-gated tools with
  y/N. One-shot mode: `python -m dourmouse.chat "prompt"`.

All anti-fabrication rules apply unchanged (Rules 2.1/2.2/2.9): gated tools
need the human gate, unconfigured backends report NOT CONFIGURED, and the
assistant never claims to have sent/executed anything the transcript didn't
show.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from dourmouse.config import NvidiaConfig, workspace_dir
from dourmouse.dispatch import (
    DispatchRegistry,
    JobTracker,
    run_dispatch_messages,
    system_message,
)
from dourmouse.governance import BudgetTracker, DlpFilter, RbacPolicy
from dourmouse.learn import learn_enabled, recall_block, take_recalled_ids
from dourmouse.memory_store import MemoryStore

# Delay general_roster import so chat.py stays importable for engine tests
# without pulling in every tool backend.


def _default_sessions_dir() -> Path:
    root = workspace_dir()
    sessions = root / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    return sessions


def _helper_sessions_dir() -> Path:
    """Where throwaway helper sessions (tool-less summariser, stage, verifier
    calls) keep their ledgers: a sub-folder, so ``most_recent_session_file``
    (which only looks at the top level) can never restore one of them as the
    user's conversation (finding P4-21)."""
    helpers = _default_sessions_dir() / "helpers"
    helpers.mkdir(parents=True, exist_ok=True)
    return helpers


#: Throwaway helper sessions write a ledger and a snapshot each; nothing else deletes them. Keep the
#: newest ones for a while and prune the rest (W1R-11). The owner's own conversations live one folder
#: up and are never touched.
_HELPER_KEEP_MAX = 500
_HELPER_KEEP_DAYS = 14.0
_HELPER_PRUNE_EVERY = 600.0
_HELPER_PRUNE_AT = 0.0  # monotonic time of the last prune; 0 = not yet this run
_HELPER_PRUNE_LOCK = threading.Lock()
_HELPER_SUFFIXES = (".messages.json.corrupt", ".messages.json", ".jsonl")


def _prune_helper_sessions(directory: Path) -> int:
    """Delete helper session files that are older than the age limit or beyond the count limit, a
    ledger and its snapshot together. Runs at most once per interval per process. Returns the number
    of sessions removed."""
    global _HELPER_PRUNE_AT
    with _HELPER_PRUNE_LOCK:
        now = time.monotonic()
        if _HELPER_PRUNE_AT and now - _HELPER_PRUNE_AT < _HELPER_PRUNE_EVERY:
            return 0
        _HELPER_PRUNE_AT = now
    groups: dict[str, list[Path]] = {}
    for f in directory.glob("session_*"):
        suffix = next((x for x in _HELPER_SUFFIXES if f.name.endswith(x)), None)
        if suffix is not None and f.is_file():
            groups.setdefault(f.name[: -len(suffix)], []).append(f)

    def newest(files: list[Path]) -> float:
        times = []
        for f in files:
            try:
                times.append(f.stat().st_mtime)
            except OSError:
                continue  # already gone
        return max(times, default=0.0)

    ranked = sorted(groups.values(), key=newest, reverse=True)
    cutoff = time.time() - _HELPER_KEEP_DAYS * 86400
    removed = 0
    failed: list[str] = []
    for index, files in enumerate(ranked):
        if index < _HELPER_KEEP_MAX and newest(files) >= cutoff:
            continue
        for f in files:
            try:
                f.unlink()
            except FileNotFoundError:
                continue
            except OSError as exc:
                failed.append(f"{f.name}: {exc}")
        removed += 1
    if failed:
        from dourmouse import obs

        obs.log_error(source="chat", kind="helper_prune_failed", what="could not remove old helper sessions",
                      detail="; ".join(failed[:5]))
    return removed


def _new_session_name() -> str:
    """A ledger name that is unique even for two sessions started in the same
    second (the timestamp alone has one-second resolution)."""
    return f"session_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}.jsonl"


def tab_session_file(tab_id: str) -> Path:
    """The one ledger of a tab's conversation, the same after a restart."""
    digest = hashlib.sha256(tab_id.encode("utf-8", "replace")).hexdigest()[:20]
    return _default_sessions_dir() / f"session_tab_{digest}.jsonl"


def most_recent_session_file(sessions_dir: Path | None = None) -> Path | None:
    """The most recently written ``session_*.jsonl`` ledger, or None when
    none exist yet (a genuinely fresh workspace, or the directory was wiped).

    This is what makes a conversation survive a full process RESTART, not
    just a browser reload -- ``run_server``'s own ``session_file`` docstring
    (v8.31) already documented exactly this usage ("passes the same path
    back in ... the most recent workspace/sessions/*.jsonl"), but no caller
    ever actually did it until now: every real launch (desktop.py,
    serve_forever) minted a brand-new empty session on every single
    restart, silently discarding the plumbing this function fulfills.

    Compares real mtimes rather than trusting filename sort order — the
    filename timestamp has only second resolution and, more importantly,
    an operator-supplied ``session_file`` (test harnesses, a manually named
    ledger) need not follow the ``session_<timestamp>.jsonl`` pattern at
    all, so sorting by name would silently misorder or skip those.
    """
    d = sessions_dir or _default_sessions_dir()
    # A tab's own ledger (tab_session_file) is never the default conversation.
    candidates = [p for p in d.glob("session_*.jsonl") if p.is_file() and not p.name.startswith("session_tab_")]
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


class ChatSession:
    """A persistent multi-turn conversation against a DispatchRegistry.

    ``messages`` is the authoritative OpenAI-format history (system first).
    ``ask()`` appends the user turn, runs the tool loop (which appends the
    assistant's reply and any tool exchanges in place), persists an audit
    record + state snapshot, and returns the dispatch report.
    """

    def __init__(
        self,
        registry: DispatchRegistry,
        session_file: Path | None = None,
        client: Any | None = None,
        config: NvidiaConfig | None = None,
        confirmation_gate: Callable[[str], bool] | None = None,
        job_tracker: JobTracker | None = None,
        cost_budget: BudgetTracker | None = None,
        dlp: DlpFilter | None = None,
        rbac: RbacPolicy | None = None,
        memory: MemoryStore | None = None,
        ephemeral: bool | None = None,
    ) -> None:
        self.registry = registry
        # v2.9 Store & Learn: ``memory`` is the long-term store the learning
        # loop reads/writes. None (default) disables learning entirely so
        # engine tests and non-learning callers behave exactly as before.
        self.memory = memory
        self._base_system = system_message(registry)
        self.messages: list[dict[str, Any]] = [
            {"role": "system", "content": self._base_system}
        ]
        self.client = client
        self.config = config
        self.confirmation_gate = confirmation_gate
        self.job_tracker = job_tracker or JobTracker()
        # Institutional governance, owned at SESSION level so a conversation's
        # budget/dlp/role persist across every turn (spec: cost-capping and
        # role-based access control are session-scoped, not per-request).
        self.cost_budget = cost_budget or BudgetTracker()
        self.dlp = dlp if dlp is not None else DlpFilter()
        self.rbac = rbac if rbac is not None else RbacPolicy()
        # Per-conversation role switches (Phase A3), each audited as a
        # role_changes event in the ledger.
        self.role_changes: list[dict[str, Any]] = []
        self._prev_hash: str | None = None
        # The system/recall/skill blocks added for ONE turn, tracked by
        # identity so the next turn can drop them (finding P4-14).
        self._turn_blocks: list[dict[str, Any]] = []
        self._recalled_ids: list[int] = []
        self._memory_event: dict[str, Any] | None = None
        #: Set when a corrupt state snapshot was replaced by a rebuild.
        self.state_recovery: str | None = None
        self._recovery_announced = False
        if session_file is None:
            # A ChatSession over a registry with no tools cannot be the
            # user's conversation: it is a one-shot helper (wiki summary,
            # research stage, goal check). ``ephemeral=True/False`` overrides.
            if ephemeral is None:
                ephemeral = not registry.tool_names
            directory = _helper_sessions_dir() if ephemeral else _default_sessions_dir()
            if ephemeral:
                _prune_helper_sessions(directory)
            session_file = directory / _new_session_name()
        self.session_file = Path(session_file)
        self._state_file = self.session_file.with_suffix(".messages.json")
        self._turn_count = 0
        self._load_state()
        self._prev_hash = _last_record_hash(self.session_file)
        # Domain H piece 4 (deterministic hooks): the "session" hook pair.
        # Start fires here, unconditionally -- every ChatSession, resumed or
        # fresh, is a real session starting from this process's point of
        # view. See close()'s own docstring for the honest limitation on
        # the stop half.
        from dourmouse.hooks import run_session_start_hooks

        run_session_start_hooks(self.session_file.stem)

    def close(self) -> None:
        """Fire the session-stop hook (Domain H piece 4).

        Honest limitation, named not hidden: webui.py's server path keeps
        ONE ``ChatSession`` alive for the whole process's lifetime (many
        HTTP turns share it, not one session per request), so nothing there
        calls this today -- process exit IS that session's real end, with
        no hook point to attach to. The REPL (``python -m dourmouse.chat``)
        is the one real caller, in its own shutdown path. Safe to call more
        than once (each call just re-fires the stop hooks); safe to never
        call at all (matches every existing caller's current behavior).
        """
        from dourmouse.hooks import run_session_stop_hooks

        run_session_stop_hooks(self.session_file.stem)

    # ------------------------------------------------------------------ #
    # Conversation
    # ------------------------------------------------------------------ #

    def ask(
        self,
        prompt: str,
        max_turns: int = 8,
        event_sink: Callable[[dict[str, Any]], None] | None = None,
        model: str | None = None,
        voice: bool = False,
        display_text: str | None = None,
        screen: str = "HOME",
        forced_agent: str | None = None,
        should_stop: Callable[[], bool] | None = None,
        force_plain_dispatch: bool = False,
    ) -> dict[str, Any]:
        """Send one user turn; returns the dispatch report.

        The report's ``messages`` key is THIS session's updated history.
        ``event_sink`` streams each transcript event as it is produced so a
        UI can show tool activity live. ``model`` (v3.1) overrides the model
        for THIS turn only — e.g. a focus_agent route runs that agent's own
        NVIDIA model. None uses the session default. ``voice`` (v8.18) marks
        THIS turn as arriving on the voice channel — the caller (webui's
        /api/chat) sets it when the request came from the speak-and-listen
        UI, not the typed one, so the reply is shaped to be spoken instead
        of read. Defaults False, so an existing caller that never passes it
        gets the unchanged text-channel behavior.

        v13: ``prompt`` is what the MODEL sees — for a focus_agent route,
        webui.py wraps it in a "[ROUTING DIRECTIVE] ..." instruction before
        it ever reaches here, and that wrapped text used to be the ONLY copy
        persisted, so a reloaded page's session-restore showed the raw
        internal instruction to the user verbatim instead of what they
        actually typed. ``display_text`` is the ORIGINAL, unwrapped user
        text — persisted alongside ``prompt`` purely for restore/UI display;
        it never touches ``self.messages`` or the model. Falls back to
        ``prompt`` when the caller doesn't have a separate display form
        (e.g. no focus_agent was pinned, so the two are identical anyway).
        ``should_stop`` (v13.5, the "stop/directive bug" fix): an optional
        real cancellation check, threaded straight through to
        dispatch.run_dispatch_messages — see that function's own docstring
        paragraph for the full diagnosis and why this exists.
        ``screen`` (v13) is which console screen the turn was asked from
        (HOME/RESEARCH/CODE/...) — persisted so restore can put a turn back
        on the thread it actually belongs to instead of flattening every
        screen's conversation onto HOME.

        ``forced_agent`` (v13): a real bug fixed here, live-caught through
        an actual directive against the CODE screen's "docs" toolchain —
        webui.py wraps a focus_agent turn's prompt into a "[ROUTING
        DIRECTIVE] Complete this task using ONLY the '<agent>' subagent..."
        sentence, but this method never threaded a REAL forced_agent
        through to dispatch.py's own run_dispatch_messages(forced_agent=...)
        — the ONE mechanism dispatch.py already built specifically to
        bypass build_plan()'s comma-splitting fallback (its own docstring
        names this exact failure mode: a task description with commas gets
        cut into nonsense fragments routed to the WRONG agents). Every
        focus_agent-pinned request from ANY screen's toolchain picker was
        relying purely on the wrapped SENTENCE being read correctly by the
        model — live-reproduced: a 4-sentence slideshow request with real
        commas in it got split into 3 fragments routed to 'tasks',
        'worldmonitor', and 'docs' instead of running as one directive on
        'docs'. forced_agent now makes the routing decision authoritative
        at the dispatch level, not just a hopeful sentence in the prompt.

        ``force_plain_dispatch`` (Phase 5, bounded autonomous multi-step
        execution): passed straight through to dispatch.py's own
        run_dispatch_messages parameter of the same name — see its
        docstring for the full reasoning. Default False, zero behavior
        change for every existing caller.
        """
        prompt = prompt.strip()
        if not prompt:
            raise ValueError("ask() requires a non-empty prompt")
        display_text = (display_text or prompt).strip()
        # The whole budget envelope is per request-tree, not per session:
        # restart calls, cost AND the clock at the start of every turn.
        # Without this, a long-lived session crosses the 40-call/$1 caps and
        # then rejects EVERY new directive with BUDGET EXHAUSTED — the web
        # UI's single long-lived ChatSession bricks permanently (observed
        # live: the app stopped answering anything after ~14 directives).
        self.cost_budget.reset_run()
        # Last turn's recall and skill blocks were for THAT turn's prompt.
        self._drop_turn_blocks()
        self._recalled_ids = []
        self._memory_event = None
        self.messages.append({"role": "user", "content": prompt})
        # v2.9 Store & Learn: before each turn, deterministically recall the
        # stored knowledge most relevant to THIS prompt and inject it into the
        # system message, so the model actually uses what it learned from past
        # sessions. No matches -> the base system message is left exactly as
        # is (never a stale recall block from a previous turn).
        from dourmouse import privacy as _privacy

        # R5-3: stored notes, imported history summaries and earlier answers are the
        # owner's Memory. Added without a tool call, so it follows the same rule as
        # the other automatic blocks: Memory allowed and Private mode off, never asks.
        if self.memory is not None and learn_enabled() and _privacy.auto_injection_allowed("memory"):
            block = recall_block(self.memory, prompt)
            if block:
                # PRIV (H-PRIV-4): past turns are T1 (the owner's own
                # conversation), but the replies the store learned from show
                # real values, so identifiers are swapped for this chat's
                # placeholders before the block reaches a cloud model.
                from dourmouse import privacy
                from dourmouse.governance import PiiRedactor

                try:
                    block, _ = PiiRedactor(privacy.owner_emails()).redact(
                        block, privacy.placeholder_map(privacy.current_chat() or self.session_file.stem)
                    )
                except privacy.PlaceholderMapFull:
                    block = ""  # R5-13: more identifiers than the map keeps; the block is left out, not sent raw
                # KV-cache stability (v4.2 speed): messages[0] stays the
                # immutable base prompt, so the stable prefix (system +
                # history) is reused between turns instead of re-prefilling
                # from scratch whenever recall fires. The recalled context is
                # injected as its OWN trailing system message, just before
                # the new directive — the model reads it as context, and the
                # bounded window in dispatch.py always keeps it.
                if block:
                    # PL-06 (SEC2-10): stored text is data, so it travels as a fenced user-role block, never as a
                    # system message that a stored sentence could pose as.
                    recall_msg = {"role": "user", "content": block}
                    self.messages.insert(-1, recall_msg)
                    self._turn_blocks.append(recall_msg)
                    self._recalled_ids = take_recalled_ids()
                    if self._recalled_ids and hasattr(self.memory, "record_uses") and isinstance(self.memory, MemoryStore):
                        try:
                            self.memory.record_uses(self._recalled_ids, self.session_file.stem, self._turn_count + 1)
                            # "Why did you say that": ids only, no memory text. Streamed to the screen now and kept
                            # in the ledger record so a reloaded thread can still ask.
                            self._memory_event = {"type": "memory_used", "count": len(self._recalled_ids),
                                                  "session": self.session_file.stem, "turn": self._turn_count + 1}
                            if event_sink is not None:
                                event_sink(self._memory_event)
                        except Exception:  # noqa: BLE001 - counting uses must never break a turn
                            pass
        # Domain H piece 3 (Skills-as-modular-capability-packages): same
        # trailing-system-message pattern as the memory recall block just
        # above, for the same reason (KV-cache stability: messages[0] never
        # changes). A skill is spliced in ONLY when this turn's own text is
        # relevant to it (dourmouse.skills.skill_context_block's real
        # keyword-overlap check) -- never concatenated into the always-on
        # system prompt, which is the whole point of this piece.
        from dourmouse.skills import skill_context_block

        skill_block = skill_context_block(prompt)
        if skill_block:
            skill_msg = {"role": "system", "content": skill_block}
            self.messages.insert(-1, skill_msg)
            self._turn_blocks.append(skill_msg)
        started = time.monotonic()
        report: dict[str, Any] = {"final_text": "", "transcript": []}
        try:
            report = run_dispatch_messages(
                self.messages,
                self.registry,
                max_turns=max_turns,
                client=self.client,
                config=self.config,
                confirmation_gate=self.confirmation_gate,
                event_sink=event_sink,
                job_tracker=self.job_tracker,
                cost_budget=self.cost_budget,
                dlp=self.dlp,
                rbac=self.rbac,
                model=model,
                voice=voice,
                forced_agent=forced_agent,
                should_stop=should_stop,
                force_plain_dispatch=force_plain_dispatch,
                # v5.6 neural orchestration: every top-level turn feeds the
                # neural orchestrator (delayed import — a disabled gate is a
                # no-op, and the sink can never break the turn).
                experience_sink=self._neuro_sink,
                session_stem=self.session_file.stem,
            )
        except Exception:
            # Keep the history well-formed even on API failure (mirrors the
            # max_turns fix in dispatch.py): a bare "user" tail would make the
            # next turn send consecutive user messages, which some
            # OpenAI-compatible backends reject.
            self.messages.append({"role": "assistant", "content": ""})
            raise
        finally:
            # Persist even when the API call raises, so a resumed session
            # never silently loses the turn that was already in memory.
            self._turn_count += 1
            if self._memory_event and isinstance(report, dict):
                report["transcript"] = [self._memory_event, *report.get("transcript", [])]
            elapsed_ms = round((time.monotonic() - started) * 1000, 1)
            try:
                self._persist(prompt, report, elapsed_ms, display_text=display_text, screen=screen)
            except OSError as exc:
                # STRESS1-10: a full disk (or a read-only volume) used to replace the finished
                # answer with an error from inside this finally block. The answer is returned
                # and the report says it was not saved, so the screen can show both.
                if isinstance(report, dict):
                    report["persist_warning"] = f"The answer was not saved to the session history: {exc}"
            # v2.9 Store & Learn: auto-ingest the completed turn into the
            # long-term store (idempotent upsert). Only when the turn actually
            # completed with an answer — we never learn from a failed turn
            # with an empty final_text. A store that breaks mid-run must not
            # take down the conversation.
            if (
                self.memory is not None
                and learn_enabled()
                and report.get("final_text")
            ):
                try:
                    self.memory.ingest_session_file(self.session_file)
                except Exception:
                    pass  # a broken store must never break the conversation
        # Domain H piece 4 (deterministic hooks): the "Stop" hook -- fires
        # once this turn genuinely produced a report, mirroring Claude
        # Code's own Stop hook (the agent finished responding). Pure
        # observer, same fail-open discipline as every other hook here.
        from dourmouse.hooks import run_stop_hooks

        run_stop_hooks(report)
        if self.state_recovery and not self._recovery_announced:
            # The reply that follows a rebuilt snapshot says so (finding W1R-11): tool exchanges from
            # before are gone, and the model has no memory of them. Shown once, not saved to the
            # ledger or the history, so it never becomes part of what the model is told.
            self._recovery_announced = True
            report["state_recovery"] = self.state_recovery
            report["final_text"] = (
                "Note: the saved state of this conversation was damaged, so I rebuilt it from the log. "
                "Your earlier messages and my replies are back, but what the tools returned in them is not, "
                "so ask again if you need one of those results.\n\n" + str(report.get("final_text") or "")
            )
        return report

    # ------------------------------------------------------------------ #
    # Neural orchestration (v5.6) — learn from every turn's outcome
    # ------------------------------------------------------------------ #

    def _neuro_sink(self, record: dict[str, Any]) -> None:
        """Feed one finished turn to the neural orchestrator.

        The full roster is passed as the vocabulary hint so the routing
        head always covers every registered agent, not only those seen in
        data. A disabled gate or a raising store is a no-op — learning
        must never affect the conversation.
        """
        from dourmouse.orch_net import log_experience

        names = [s.name for s in self.registry.all_subagents()]
        log_experience(record, agent_names=names)

    def _drop_turn_blocks(self) -> None:
        """Remove the per-turn recall and skill system messages added by the
        previous ask(), matched by object identity (finding P4-14)."""
        if not self._turn_blocks:
            return
        dead = {id(m) for m in self._turn_blocks}
        self.messages = [m for m in self.messages if id(m) not in dead]
        self._turn_blocks = []

    def history(self) -> list[dict[str, Any]]:
        """Read-only view of the OpenAI-format conversation history."""
        return list(self.messages)

    # ------------------------------------------------------------------ #
    # Per-conversation RBAC (Phase A3)
    # ------------------------------------------------------------------ #

    def set_role(self, role: str) -> dict[str, Any]:
        """Switch this conversation's RBAC role, audited as an event.

        Applies from the NEXT turn onward (the in-flight turn keeps its
        original role — atomicity, no mid-turn privilege change). Invalid
        roles raise loudly; the attempted switch is NOT recorded.
        """
        policy = RbacPolicy(role)  # raises ValueError on unknown role
        previous = self.rbac.role
        self.rbac = policy
        self.role_changes.append(
            {
                "at": datetime.now().isoformat(timespec="seconds"),
                "from": previous,
                "role": role,
            }
        )
        return policy.snapshot()

    # ------------------------------------------------------------------ #
    # Persistence
    # ------------------------------------------------------------------ #

    def _load_state(self) -> None:
        """Resume prior message state if this session file was used before.

        The registry may have grown new tools since the snapshot was taken, so
        the CURRENT system message (persona + roster) is re-injected while the
        conversational history is kept.
        """
        if not self._state_file.exists():
            return
        try:
            loaded = json.loads(self._state_file.read_text(encoding="utf-8"))
            if not isinstance(loaded, list):
                raise ValueError("the snapshot is not a message list")
        except (ValueError, OSError) as exc:
            loaded = self._recover_state(exc)
        if loaded and loaded[0].get("role") == "system":
            loaded[0] = {"role": "system", "content": system_message(self.registry)}
            # Keep _base_system in sync so recall rebuilds from the CURRENT
            # roster, never from a recalled snapshot.
            self._base_system = loaded[0]["content"]
        # v4.2: drop stale recall blocks persisted by OLDER turns — recall is
        # re-injected fresh (as its own trailing system message) on the next
        # ask(), so a resumed session must not carry recalled facts from
        # turns ago. messages[0] is the freshly re-injected base above and is
        # never a recall block, so this only removes the trailing ones.
        def _turn_block(m: dict[str, Any]) -> bool:
            text = str(m.get("content") or "")
            if m.get("role") == "system":
                return "REMEMBERED CONTEXT" in text or text.startswith("[SKILL:")
            return m.get("role") == "user" and text.lstrip().startswith("=== REMEMBERED CONTEXT")

        loaded = [m for m in loaded if not _turn_block(m)]
        self.messages = loaded
        self._turn_count = sum(1 for m in self.messages if m["role"] == "user")

    def _recover_state(self, exc: Exception) -> list[dict[str, Any]]:
        """A truncated or unreadable snapshot (a kill mid-write) must not stop
        chat from starting. Keep the bad file aside, rebuild the plain
        user/assistant history from the hash-chained ledger (tool exchanges
        are not in the ledger and are lost), and say so (finding P4-15)."""
        from dourmouse import obs

        rebuilt: list[dict[str, Any]] = [{"role": "system", "content": self._base_system}]
        try:
            for line in self.session_file.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                rec = json.loads(line)
                if rec.get("kind") == "slash":
                    continue
                if rec.get("user"):
                    rebuilt.append({"role": "user", "content": rec["user"]})
                    rebuilt.append({"role": "assistant", "content": rec.get("final_text") or ""})
        except (OSError, ValueError):
            pass  # no readable ledger: start from the system message alone
        try:
            self._state_file.replace(self._state_file.with_name(self._state_file.name + ".corrupt"))
        except OSError:
            pass  # leaving it in place is harmless: the next persist overwrites it
        turns = sum(1 for m in rebuilt if m["role"] == "user")
        self.state_recovery = f"session state was unreadable ({exc}); rebuilt {turns} turn(s) from the ledger"
        obs.log_error(
            source="chat", kind="state_recovered", what="session snapshot unreadable",
            detail=f"{self._state_file}: {self.state_recovery}",
        )
        return rebuilt

    def _persist(
        self,
        prompt: str,
        report: dict[str, Any],
        elapsed_ms: float,
        display_text: str | None = None,
        screen: str = "HOME",
    ) -> None:
        """Append one hash-chained, tamper-evident audit record (spec:
        immutable audit trail & logging).

        Each record carries the SHA-256 of the previous record (``prev_hash``)
        plus its own ``hash`` over all fields except ``hash`` itself, so any
        edit to any past record breaks every subsequent link — detectable with
        ``verify_session_audit()``. Also records wall-clock latency and every
        human intervention (confirmation requested/resolved) from the turn.

        ``user`` stays the exact text the model saw (unchanged — anything
        reading this ledger as ground truth for what was SENT must keep
        seeing that). ``display_text``/``screen`` are new (v13), additive
        fields purely for UI restore; a record without them (anything
        persisted before this change) just means restore falls back to
        ``user`` and "HOME", same as it always did.
        """
        self.session_file.parent.mkdir(parents=True, exist_ok=True)
        interventions = [
            e
            for e in report.get("transcript", [])
            if e.get("type") in ("confirmation_requested", "confirmation_resolved")
        ]
        record: dict[str, Any] = {
            "turn": self._turn_count,
            "timestamp": datetime.now().isoformat(),
            "elapsed_ms": elapsed_ms,
            "user": prompt,
            "display_text": display_text or prompt,
            "screen": screen or "HOME",
            "final_text": report.get("final_text", ""),
            "interventions": interventions,
            "role_changes": list(self.role_changes),
            "memory_ids": list(getattr(self, "_recalled_ids", []) or []),
            "transcript": report.get("transcript", []),
            "prev_hash": self._prev_hash,
        }
        from dourmouse.dispatch import take_answering_backend

        _answered_by = take_answering_backend()
        if _answered_by:
            record["answered_by"] = _answered_by
        record["hash"] = _record_hash(record)
        lead = ""
        try:  # STRESS1-10: a torn last line (a write cut off mid-record) must not swallow the next one
            if self.session_file.exists() and self.session_file.stat().st_size:
                with self.session_file.open("rb") as probe:
                    probe.seek(-1, os.SEEK_END)
                    lead = "" if probe.read(1) == b"\n" else "\n"
        except OSError:
            lead = ""
        with self.session_file.open("a", encoding="utf-8") as fh:
            if lead:
                fh.write(lead)
            # default=str: the hash above was computed with it, so the bytes
            # written must be the bytes hashed, and an odd transcript value
            # must not raise from inside ask()'s finally block (P4-15).
            fh.write(json.dumps(record, default=str) + "\n")
        self._prev_hash = record["hash"]
        # Snapshot the full message state for resumability. Written to a
        # temp file and renamed so a kill mid-write cannot leave truncated
        # JSON behind.
        tmp_state = self._state_file.with_name(self._state_file.name + ".tmp")
        tmp_state.write_text(json.dumps(self.messages, default=str), encoding="utf-8")
        os.replace(tmp_state, self._state_file)
        # Backlog item 3 slice — auto-save chat to RAG. Runs from the SAME
        # persist path used by both ask() and record_slash(), so every
        # completed exchange (typed or slash-command) is covered.
        self._autosave_chat_to_rag(record)

    def _autosave_chat_to_rag(self, record: dict[str, Any]) -> None:
        """Index one completed user+assistant exchange into the long-term
        store under its own "chat_history" source.

        Also gated on ``learn_enabled()`` (the master "Store & Learn"
        switch) — real fix, caught by a pre-existing test this feature
        broke: a user who disables Store & Learn reasonably expects
        NOTHING to be stored about them, not "the other ingestion path
        stops but chat history keeps getting written anyway." Reuses
        ``remember()``'s content_hash dedup (76a779a): a resumed session
        replaying an already-persisted turn re-derives the SAME (source,
        title), so the upsert overwrites the existing row in place instead
        of inserting a new one — a replayed turn yields zero new rows.
        Also gated behind ``DOURMOUSE_AUTOSAVE_CHAT_RAG`` (default enabled)
        as its own, separate one-line kill switch for turning this OFF
        while leaving ordinary Store & Learn recall on; unset, "1", "true",
        "yes", "on" all mean enabled, anything in the falsy set below
        disables it. A broken/unavailable store must never break the
        conversation, so failures here are swallowed.
        """
        if self.memory is None or not learn_enabled():
            return
        flag = os.environ.get("DOURMOUSE_AUTOSAVE_CHAT_RAG", "1").strip().lower()
        if flag in ("0", "false", "no", "off"):
            return
        user = (record.get("user") or "").strip()
        answer = (record.get("final_text") or "").strip()
        if not user or not answer:
            return  # nothing worth indexing from a failed/empty turn
        body = f"USER: {user}\nASSISTANT: {answer}"
        title = f"{self.session_file.stem}/{record.get('turn', '?')}"
        try:
            self.memory.remember("chat_history", title, body)
        except Exception:
            pass  # a broken store must never break the conversation

    def record_slash(self, prompt: str, final_text: str,
                     tools: list[str] | None = None,
                     screen: str = "HOME", elapsed_ms: float = 0.0) -> None:
        """v5.22.9: audit a slash-command run (they bypass ``ask()``).

        Slash commands (/claude, /codex, /all, ...) execute their own
        backends instead of the LLM dispatch loop, so they never reach
        ``_persist`` — without this, the session audit would silently skip
        them (a gap the live E2E sweep found). The record keeps the same
        hash-chained shape, marked ``kind: "slash"`` so the ledger stays
        tamper-evident and verifiable.

        v13.2: ``screen``/``elapsed_ms`` added for the CODE screen's direct
        Claude-passthrough path (webui.py's stream_claude wiring), which
        also bypasses ``ask()`` — same gap, same fix. Both default to the
        original behavior (HOME, 0.0) so every existing caller is
        unaffected.
        """
        transcript = [
            {"type": "tool_use", "name": t, "raw_arguments": "{}"}
            for t in (tools or [])
        ]
        # Increment BEFORE _persist so the audit record's "turn" matches
        # ask()'s ordering (v199) — the persisted record numbers this turn,
        # not the previous one.
        self._turn_count += 1
        self._persist(
            prompt,
            {"final_text": final_text, "transcript": transcript},
            elapsed_ms=elapsed_ms,
            screen=screen,
        )


# --------------------------------------------------------------------------- #
# Tamper-evident audit ledger (spec: immutable audit trail & logging)
# --------------------------------------------------------------------------- #

def _record_hash(record: dict[str, Any]) -> str:
    """SHA-256 of a record's canonical JSON, excluding its own ``hash`` field."""
    payload = json.dumps(
        {k: v for k, v in record.items() if k != "hash"},
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _last_record_hash(session_file: Path) -> str | None:
    """The ``hash`` of the last record in an existing session file, or None."""
    if not session_file.is_file():
        return None
    last_hash: str | None = None
    try:
        for line in session_file.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            if rec.get("hash"):
                last_hash = rec["hash"]
    except (json.JSONDecodeError, OSError):
        return None
    return last_hash


def export_audit(session_file: Path | str, out_path: Path | str) -> tuple[bool, list[str]]:
    """Export a session ledger to a validated, ordered copy (Phase A2).

    Verifies the hash chain first; if the ledger is intact, writes every
    record to ``out_path`` in original order. Returns ``(ok, errors)`` — a
    tampered ledger is NOT exported (never propagate possibly-altered data
    to a compliance store).
    """
    ok, errors = verify_session_audit(session_file)
    if not ok:
        return False, errors
    src = Path(session_file)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    records = [ln for ln in src.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    with out.open("w", encoding="utf-8") as fh:
        for line in records:
            fh.write(line + "\n")
    return True, []


def verify_session_audit(session_file: Path | str) -> tuple[bool, list[str]]:
    """Verify a session JSONL is unbroken (hash chain intact).

    Returns ``(ok, errors)`` where ``errors`` lists every tampered or
    out-of-order record. This is the compliance check: any edit to any past
    record, or a reordered/duplicated/removed record, is detected.
    """
    path = Path(session_file)
    if not path.is_file():
        return False, [f"no session file: {path}"]
    errors: list[str] = []
    prev_hash: str | None = None
    records = 0
    for lineno, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        if not line.strip():
            continue
        records += 1
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as exc:
            errors.append(f"line {lineno}: not valid JSON: {exc}")
            continue
        actual = _record_hash(rec)
        if rec.get("hash") != actual:
            errors.append(f"line {lineno}: hash mismatch (record was edited)")
        if rec.get("prev_hash") != prev_hash:
            errors.append(
                f"line {lineno}: prev_hash broken (record missing/reordered/edited)"
            )
        prev_hash = rec.get("hash")
    if records == 0:
        return False, ["empty session file"]
    return not errors, errors


# --------------------------------------------------------------------------- #
# REPL
# --------------------------------------------------------------------------- #

def _print_turn(report: dict[str, Any]) -> None:
    for entry in report.get("transcript", []):
        if entry["type"] == "tool_use":
            print(f"  🛠  tool: {entry['name']}({entry['raw_arguments']})")
        elif entry["type"] == "tool_result":
            preview = entry["text"][:200].replace("\n", " ")
            print(f"  ↳ result: {preview}")
    print(f"  🤖 {report.get('final_text', '')}")


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    import argparse

    from dourmouse.dispatch import _cli_confirmation_gate
    from dourmouse.general_roster import build_general_registry

    parser = argparse.ArgumentParser(
        prog="atlas-dourmouse chat",
        description="Cowork-style conversational front end for the General Dispatch Agent.",
    )
    parser.add_argument(
        "prompt", nargs="*", help="one-shot prompt; omit to enter the REPL"
    )
    parser.add_argument(
        "--session",
        default=None,
        help="session file path (default: <workspace>/sessions/session_<ts>.jsonl)",
    )
    parser.add_argument(
        "--verify",
        metavar="SESSION",
        default=None,
        help="verify a session ledger's hash chain (Phase A2); exit 0 ok / 1 broken",
    )
    parser.add_argument(
        "--export",
        nargs=2,
        metavar=("SESSION", "OUT"),
        default=None,
        help="export a VERIFIED session ledger to a file (Phase A2)",
    )
    args = parser.parse_args(argv)

    from dourmouse.chat import export_audit, verify_session_audit

    if args.verify is not None:
        ok, errors = verify_session_audit(args.verify)
        print(f"LEDGER: {args.verify}")
        if ok:
            print("STATUS: VERIFIED — hash chain intact (tamper-evident).")
            return 0
        print("STATUS: TAMPERED — chain broken:")
        for e in errors:
            print(f"  ! {e}")
        return 1

    if args.export is not None:
        ok, errors = export_audit(args.export[0], args.export[1])
        if ok:
            print(f"EXPORTED verified ledger to: {args.export[1]}")
            return 0
        print("EXPORT REFUSED — ledger did not verify:")
        for e in errors:
            print(f"  ! {e}")
        return 1

    registry = build_general_registry()
    session = ChatSession(
        registry,
        session_file=Path(args.session) if args.session else None,
        confirmation_gate=_cli_confirmation_gate,
    )
    print(f"Session file: {session.session_file}")
    print("Available subagents:")
    print(registry.describe_roster())

    if args.prompt:
        report = session.ask(" ".join(args.prompt))
        _print_turn(report)
        session.close()
        return 0

    print("\nType a request, or: exit/quit to leave.")
    while True:
        try:
            user_input = input("\nyou> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nbye")
            session.close()
            return 0
        if user_input.lower() in {"exit", "quit"}:
            print("bye")
            session.close()
            return 0
        if not user_input:
            continue
        report = session.ask(user_input)
        _print_turn(report)


if __name__ == "__main__":
    sys.exit(main())
