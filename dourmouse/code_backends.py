"""Multi-backend coding dispatch (v2.4).

Three preloaded coding subagents — ``code_nvidia``, ``code_deepseek``,
``code_claude`` — each route a REAL coding task through a specific LLM
backend:

- ``nvidia`` — NVIDIA NIM (OpenAI-compatible), using the same
  ``NVIDIA_API_KEY`` / ``NVIDIA_BASE_URL`` / ``NVIDIA_MODEL`` the
  orchestrator itself runs on.
- ``deepseek`` — DeepSeek (OpenAI-compatible). Prefers the Freebuff free
  tier env (``FREEBUFF_DEEPSEEK_API_KEY`` / ``_BASE_URL`` / ``_MODEL``) and
  falls back to plain ``DEEPSEEK_API_KEY`` / ``DEEPSEEK_BASE_URL`` /
  ``DEEPSEEK_MODEL``. With neither set, falls back to the user's
  ``NVIDIA_API_KEY`` (NVIDIA NIM hosts DeepSeek models — the user runs
  solo with only an NVIDIA key). Honestly NOT CONFIGURED only when no
  key of any kind is set.
- ``claude`` — the user's real Claude Code CLI (``claude -p``), the same
  honest subprocess pattern as the dev_coding ``claude_code`` tool. Real
  conversation continuity across repeated calls: the first call for a given
  ``cwd`` mints a session id (``--session-id``) and every later call for
  that same ``cwd`` resumes it (``--resume``) — see the "CODE-screen Claude
  CLI session continuity" block below for what was actually broken before
  this and how the fix was verified live.
- ``codex`` — the user's real Codex CLI (``codex exec``, their ChatGPT
  login), falling back to the OpenAI-compatible API when only a
  ``CODEX_API_KEY`` / ``OPENAI_API_KEY`` is available. CLI-first because
  that is exactly what the CODEX connection status probe measures.
- ``qwen`` / ``glm`` / ``kimi`` — cheap/free-tier Chinese-lab
  OpenAI-compatible backends (Alibaba Qwen, Zhipu GLM, Moonshot Kimi),
  resolved by ``dourmouse.cn_backends.load_backend`` — see that module
  for per-provider env vars and free-tier caveats. First step toward a
  "team of subagents" spread across many providers.

Every path returns REAL output or an honest error (Rules 2.1 / 2.2): a
missing key/CLI is NOT CONFIGURED, an API/CLI failure surfaces the real
error, and no result is ever fabricated. Secrets come only from env vars
(Rule 2.6). The data path is deterministic code — the model generates, the
agent/orchestrator decides how to apply.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any, Callable

from dourmouse.config import (
    NVIDIA_DEFAULT_BASE_URL,
    load_nvidia_config,
    load_ollama_config,
    user_config_dir,
)

_DEEPSEEK_DEFAULT_BASE_URL = "https://api.deepseek.com/v1"
_DEEPSEEK_DEFAULT_MODEL = "deepseek-chat"
# v5.1: the NVIDIA NIM DeepSeek model used when the user has an NVIDIA key
# but no DeepSeek key. Overridable via DEEPSEEK_NVIDIA_MODEL. Verified live
# on the user's key (integrate.api.nvidia.com/v1/models).
_DEEPSEEK_NVIDIA_MODEL = "deepseek-ai/deepseek-v4-flash-0731"
# Chars of a CLI backend's output handed back to the caller (tail-kept —
# see _run_claude / _run_codex / stream_claude).
#
# v13.7 (2026-09-03, user directive "maximize context windows of
# everything"): was 6_000, which made this the outlier in its own repo —
# general_roster.py caps the SAME two CLIs at 20_000 (_CLAUDE_OUTPUT_CAP /
# _CODEX_OUTPUT_CAP), and sandbox.py and system_access.py both use 20_000
# for command output. So identical Claude output arrived truncated to a
# third of its length depending only on which module called it. Aligned on
# the house 20_000.
#
# This is affordable now specifically because of the window change made in
# the same pass: dispatch._MAX_LLM_TOKENS's arithmetic budgets 5,000 est
# tokens for one full-size in-flight tool result against the 32,768 window,
# and 20_000 chars is exactly that 5,000 by the repo's chars/4 convention.
# Older copies of the same result are cut again by
# dispatch._MAX_TOOL_RESULT_CHARS, so this does not compound across turns.
_OUTPUT_CAP = 20_000

# -- CODE-screen Claude CLI session continuity ------------------------------ #
# Every ``code_claude`` call used to shell out to a brand-new `claude -p`
# process with zero memory of any previous call — verified live: two
# back-to-back run_code_task("claude", ...) calls, the second asking "what
# variable name did I just ask you to remember?", got "No variable given.
# This first message." The installed CLI (2.1.250) genuinely supports
# resuming a specific conversation across separate invocations though —
# `claude --help` documents `-r/--resume <session_id>` and
# `--session-id <uuid>` (assign an id up front), and a live round-trip
# (`claude -p ... --session-id <uuid>` then `claude -p ... --resume <uuid>`
# in a fresh process) genuinely recalled a fact from the first call. This
# threads that real session id through repeated calls so a CODE-screen
# conversation with Claude Code feels like ONE conversation, the same way
# talking to the CLI directly is one conversation.
#
# Keyed by cwd, not globally: the CODE screen's tool defaults every call to
# the same _PROJECT_ROOT cwd (see _make_code_tool), so in practice this is
# one running conversation per project directory — which also matches how
# Claude Code itself organizes sessions per project. A lock guards the dict
# because webui.py's ThreadingHTTPServer and all_hands.py can both reach
# run_code_task("claude", ...) concurrently.
_CLAUDE_SESSIONS: dict[str, str] = {}
_CLAUDE_SESSIONS_LOCK = threading.Lock()
# Real, live-caught bug (2026-09-14): _CLAUDE_SESSIONS_LOCK only ever
# guarded the dict read/write, not the actual `claude -p` subprocess call
# that follows -- so two overlapping requests for the SAME session_key
# (e.g. a background caller and the user's own tab both mid-turn on the
# same tab/cwd) could both read the same tracked --resume id and both
# launch a real `claude` subprocess against it at once. The CLI's own
# local session store is not safe for that: the second process failed
# live with "Error: Session ID <id> is already in use.", surfaced to the
# user as a hard-failed "hey". One lock per session_key (created lazily,
# never removed -- the key space is small and bounded by open tabs/cwds)
# serializes the mint-or-resume-plus-run sequence per key while leaving
# DIFFERENT keys free to run fully in parallel, preserving the whole
# point of per-tab session isolation.
_CLAUDE_SESSION_RUN_LOCKS: dict[str, threading.Lock] = {}
# Exact substring of the CLI's real stderr (verified live above) when a
# tracked session id no longer resolves to a real conversation — e.g. the
# user pruned their local Claude Code session history out from under us.
_CLAUDE_NO_SESSION_ERR = "No conversation found with session ID"
# Exact substring of the CLI's real stderr when a --resume/--session-id
# targets a session another `claude` process currently has open (see the
# lock comment above for the real, live-reproduced cause). Kept as a
# belt-and-suspenders retry trigger alongside the lock, in case a stale
# id is ever left "in use" by something outside our own lock's reach
# (e.g. the user running `claude --resume <id>` by hand on the host).
_CLAUDE_SESSION_IN_USE_ERR = "is already in use"
# Real wording, live-caught in Claude's own successful (exit 0) stdout, of
# ITS OWN MCP client failing to connect to the dourmouse bridge for that
# turn — see the retry site's own comment for the full diagnosis. Matches
# both "MCP server failed to connect" and the literal "CONNECTION_CLOSED"
# code Claude reports, case-insensitively — real wording could vary
# slightly between CLI versions, this is deliberately not pinned to one
# exact sentence.
_CLAUDE_MCP_CONNECTION_FAILED_RE = re.compile(
    r"MCP server (failed to connect|.*disconnect)|CONNECTION_CLOSED", re.IGNORECASE
)

# -- MCP bridge wiring (v13) ------------------------------------------------ #
# Gives every `claude` invocation from this module (code_claude, and any
# other run_code_task("claude", ...) caller) REAL, live access to Dourmouse's
# own tool registry via --mcp-config, not just its own generic bash/file
# tools. See mcp_bridge.py's own module docstring for the full rationale and
# the excluded-tool-name list (delegate_*/code_*/claude_code/codex_code —
# recursion risk, never exposed). Verified live on this machine: a manual
# `claude -p ... --mcp-config <path> --allowedTools "mcp__dourmouse__*"`
# call genuinely invoked the real list_tasks/world_pulse tools and returned
# real data, and the wildcard allowedTools pattern (rather than one flag per
# tool name) was confirmed live to actually match.
# v5.21 (live-reproduced): --strict-mcp-config is REQUIRED here, not
# optional hardening. Without it the CLI also loads the user's own
# claude.ai connectors on top of ours, and Claude preferred those: asked
# for the latest email it called mcp__claude_ai_Gmail__search_threads and
# came back with "Gmail auth insufficient scope. Need reauthorize
# connector" -- which is exactly the "Dourmouse can't access my Google
# Workspace" symptom the user reported. Dourmouse's OWN gmail_search was
# working the entire time and returning real inbox rows; it was simply
# never reached. --allowedTools alone did not prevent this, because it
# gates which tools may run, not which MCP servers get loaded and offered.
#
# With the flag, exactly one Gmail path exists on this route: Dourmouse's
# own, which authenticates through the credentials in local_secrets.py
# rather than through a claude.ai connector the user would have to
# re-authorise separately.
# Finding #157: --permission-mode bypassPermissions means Claude Code's OWN Bash,
# Write and Edit would run with no approval and no secret scrubbing; --allowedTools
# only adds to what is allowed. This turns them off for the chat backend, so every
# action goes through Dourmouse's gated tools.
#: R5-1: the CLI's own file readers are denied too. Anything Claude reads with Read, Glob, Grep or LS
#: goes to Anthropic without passing the privacy gate (.env, ~/.ssh, any document), so in front mode the
#: only way to touch the disk is through Dourmouse's own gated tools. ToolSearch stays: it loads the
#: bridge's tools. The claude_code tool keeps the native tools (the owner approves each call), see
#: general_roster._claude_code_mcp_args, which drops this whole list.
#: Finding #181: only names the installed CLI knows. The CLI exits 1 ("Permission deny rule ... matches no
#: known tool") on a name it does not know, which broke Claude front mode entirely when MultiEdit, NotebookRead,
#: LS, SlashCommand and REPL were listed. Do not add a name without checking it against `claude` first.
_DISALLOWED_NATIVE_TOOLS = "Bash,Write,Edit,NotebookEdit,WebFetch,WebSearch," + (
    "PowerShell,Read,Glob,Grep,Task,Agent,TodoWrite,Skill,Monitor,"
    "EnterWorktree,ExitWorktree"
)
_MCP_ALLOWED_TOOLS = "mcp__dourmouse__*"

#: Phase J: told to a CODE chat once per session so it knows the shared desk
#: exists. The tools themselves are already exposed by mcp_bridge (which
#: guarantees them, see mcp_bridge.missing_shared_desk_tools); the hint is
#: only awareness, which is what was missing.
_SHARED_DESK_HINT = (
    "SHARED DESK (available from this chat via mcp__dourmouse__<name>): "
    "open_browser_pane or browser_open to show or drive a web page, "
    "bookmark_add, bookmark_list and bookmark_open for the Browser panel's bookmarks, "
    "open_file_preview to show a pdf, image, audio, video, txt, md, csv, json "
    "or source file in the app's pane, and player_play, player_pause, "
    "player_seek, player_now_playing for the media player, library_find or library_play for the Dell media server. "
    "The player tools report NOT CONFIRMED, since the player does not answer back."
)

# Real, live-caught bug (2026-09-14): this machine has the "caveman"
# Claude Code plugin enabled GLOBALLY in the user-level
# ~/.claude/settings.json ("enabledPlugins": {"caveman@caveman": true}),
# not scoped to any one project. Every claude -p subprocess Dourmouse
# spawns inherits that same global config, so a real user-facing reply
# (forwarding an email, summarizing news) came back in caveman's own
# dropped-article, dropped-conjugation telegraphic style ("Trump reject
# tech boss call for AI slowdown") -- not truncation, not a Dourmouse
# prompt, a leaked plugin. --settings accepts additional JSON that
# overrides just this one key for just this one subprocess, without
# touching the user's own global settings and without disabling hooks,
# MCP, or the keychain-based auth _cli_env's own docstring says this CLI
# depends on (ruled out --bare for exactly that reason: its own --help
# text says OAuth/keychain are never read in bare mode).
_SETTINGS_OVERRIDE_ARGS = (
    "--settings", '{"enabledPlugins":{"caveman@caveman":false}}',
)
_mcp_config_path_cache: str | None = None
_mcp_config_lock = threading.Lock()
_log = logging.getLogger(__name__)

#: Must match mcp_bridge.py's own _TOOLCALL_LOG_ENV_VAR literally -- kept as
#: a separate local constant (not imported) for the same reason
#: _ensure_mcp_config_path's own mcp_bridge import is lazy: this module
#: must not gain a module-load-time dependency on a sibling that itself
#: imports dispatch.py's internals.
_MCP_TOOLCALL_LOG_ENV_VAR = "DOURMOUSE_MCP_TOOLCALL_LOG"


def _ensure_mcp_config_path() -> str:
    """Return the path to a real, up-to-date --mcp-config JSON, writing it
    once per process (cached) rather than once per call — the file's
    content only depends on sys.executable, which never changes mid-run.
    Lives in user_config_dir(), the same per-user, survives-updates
    location every other piece of Dourmouse config uses (config.py's own
    user_env_path) — never beside the package, which is read-only in a
    frozen build."""
    global _mcp_config_path_cache
    with _mcp_config_lock:
        if _mcp_config_path_cache is not None:
            return _mcp_config_path_cache
        from dourmouse.mcp_bridge import build_mcp_config_file

        path = user_config_dir() / "mcp-config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        build_mcp_config_file(path)
        _mcp_config_path_cache = str(path)
        return _mcp_config_path_cache


def _claude_tool_args() -> tuple[list[str], bool]:
    """The tool-scoping args for every `claude` run, and whether the
    Dourmouse MCP bridge is wired in.

    Finding P3-8: these were all built inside one try block together with
    _ensure_mcp_config_path(), so any failure there dropped the native-tool
    deny list too while --permission-mode bypassPermissions stayed on, and
    the CLI then ran its own Bash/Write/Edit ungated. The deny list,
    --strict-mcp-config (no claude.ai connectors) and the plugin override do
    not depend on the config file, so they are always passed; only the
    bridge itself is dropped when its config cannot be prepared, and that is
    logged rather than silent."""
    fixed = [
        "--strict-mcp-config",
        "--disallowedTools", _DISALLOWED_NATIVE_TOOLS,
        # SEC2-2: never load project or local settings (.claude/settings.json and
        # settings.local.json in the folder the CLI runs in), whose hooks would run
        # shell commands with no approval. The owner's own user settings still apply.
        "--setting-sources", "user",
        *_SETTINGS_OVERRIDE_ARGS,
    ]
    try:
        config_path = _ensure_mcp_config_path()
    except Exception as exc:  # noqa: BLE001 - any failure leaves Claude without the bridge, never ungated
        _log.warning(
            "claude: Dourmouse MCP config could not be prepared (%s: %s); this run has no "
            "Dourmouse tools, and the native Bash/Write/Edit deny list still applies.",
            type(exc).__name__, exc,
        )
        return fixed, False
    return ["--mcp-config", config_path, "--allowedTools", _MCP_ALLOWED_TOOLS, *fixed], True


def _first_turn_task(task: str, session_args: list[str]) -> str:
    """Prepend the once-per-session briefing (orchestrator preamble and the
    shared-desk hint) when, and only when, this run starts a new session.

    Finding P3-12: the gate used to be "is a session id recorded for this
    key", but the id is recorded before the first run, so a first run that
    failed left a recorded id, and the fresh session started after the
    later "No conversation found" retry never got the briefing. Keying it on
    the --session-id the run actually uses follows the real session.
    Finding P3-10: the streaming CODE chat now gets the desk hint too."""
    if "--session-id" not in session_args:
        return task
    try:
        from dourmouse.model_context import claude_orchestrator_preamble

        task = f"{claude_orchestrator_preamble()}\n\n---\n\n{task}"
    except Exception:  # noqa: BLE001 - a briefing must never break a turn
        pass
    return f"{_SHARED_DESK_HINT}\n\n---\n\n{task}"


def _toolcall_log_size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _scratch_cwd(cwd: str | None) -> str | None:
    """R5-1: the folder the Claude CLI process runs in. An empty scratch folder under the workspace, never the
    project root, so a native file tool that slipped past the deny list finds nothing. The logical ``cwd`` still
    names the session. A caller with no cwd keeps none."""
    if cwd is None:
        return None
    try:
        from dourmouse.config import workspace_dir

        path = workspace_dir() / "claude_scratch"
        path.mkdir(parents=True, exist_ok=True)
        return str(path)
    except OSError as exc:
        raise RuntimeError(f"could not prepare the scratch folder for the claude CLI: {exc}") from exc


def _claude_session_key(cwd: str | None, tab: str | None = None) -> str:
    """The key a Claude conversation is tracked under.

    Includes the tab id, and that is the point. Before this, every tab in
    the app shared one key (the working directory), so they shared ONE
    Claude session: two tabs used in parallel interleaved their turns into
    the same conversation, and an answer meant for one could surface in the
    other. Tabs are meant to be independent workspaces, so each gets its own
    session id and its own history.

    A caller that passes no tab keeps the old single-session behaviour,
    which is what non-UI callers (tools, scheduled jobs) actually want.
    """
    base = cwd or "."
    tab = (tab or "").strip()
    return f"{base}::{tab}" if tab else base


def _claude_session_args(key: str, *, fresh: bool = False) -> list[str]:
    """Return the CLI args that continue (or, on ``fresh``, restart) the
    Claude conversation tracked for ``key``. Never guesses a session id that
    wasn't actually handed back by a real ``claude`` invocation — the first
    call for a key mints one via ``--session-id`` and every later call
    resumes that exact id via ``--resume``."""
    # R5-9: a session that already holds results this chat may no longer send (Private mode was turned on, or a
    # source it read went to NEVER) is dropped, so Claude's own resumed history cannot replay them.
    from dourmouse import privacy

    if not fresh and privacy.session_must_restart():
        fresh = True
    with _CLAUDE_SESSIONS_LOCK:
        session_id = None if fresh else _CLAUDE_SESSIONS.get(key)
        if session_id is None:
            session_id = str(uuid.uuid4())
            _CLAUDE_SESSIONS[key] = session_id
            return ["--session-id", session_id]
        return ["--resume", session_id]


def _forget_claude_session(key: str) -> None:
    with _CLAUDE_SESSIONS_LOCK:
        _CLAUDE_SESSIONS.pop(key, None)


def _claude_session_run_lock(key: str) -> threading.Lock:
    """The lock that serializes real `claude` subprocess runs for one
    session key. See _CLAUDE_SESSION_RUN_LOCKS's own comment for why this
    exists. Creating it is itself guarded by _CLAUDE_SESSIONS_LOCK so two
    callers can never race into two different Lock objects for the same
    key."""
    with _CLAUDE_SESSIONS_LOCK:
        lock = _CLAUDE_SESSION_RUN_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _CLAUDE_SESSION_RUN_LOCKS[key] = lock
        return lock


_CODING_SYSTEM = (
    "You are a coding agent inside the Dourmouse dispatch system. "
    "Write correct, tested code for the task. Return only the code and a "
    "brief explanation. Never claim work was done that wasn't."
)

# Response cap for the API (non-CLI) coding backends — see
# ``_run_openai_compat``, which serves ollama / nvidia / deepseek / codex /
# qwen / glm / kimi.
#
# v13.7 (2026-09-03, user directive "maximize context windows of
# everything"): was a bare 4000 inline. Two reasons that was too small:
#   * A real coding task ("write module X plus its tests") routinely
#     exceeds 4000 tokens of OUTPUT, and this function has no continuation
#     path — whatever the cap cuts is simply lost.
#   * Every model this routes to is reasoning-capable, and this repo's
#     recurring landmine is that such a model spends the cap on reasoning
#     inside ``content`` BEFORE the answer starts (see dispatch.py's
#     _DEFAULT_MAX_TOKENS comment for the three separate times that bug has
#     been fixed here). The ``enable_thinking: False`` extra_body below only
#     covers the keyless/Ollama case, and dispatch.py has measured that even
#     that flag is ignored on Ollama's OpenAI-compat endpoint.
#
# 8000 and not higher, deliberately: this one constant is sent to several
# providers, and a max_tokens ABOVE a provider's own per-response ceiling is
# a hard 400, not a soft clamp — so the constant has to sit at or under the
# lowest ceiling in the set, which is DeepSeek's documented 8192 for
# deepseek-chat. NOT VERIFIED LIVE in this change: no API call was made
# against any of these providers here; that 8192 figure is from DeepSeek's
# published limit, not a measurement taken on this machine. A deployment
# that only ever uses higher-ceiling backends (NVIDIA NIM, Codex) can raise
# it with DOURMOUSE_CODE_MAX_TOKENS rather than editing this.
_CODE_MAX_TOKENS = 8000
_CODE_MAX_TOKENS_ENV = "DOURMOUSE_CODE_MAX_TOKENS"


def _code_max_tokens() -> int:
    """Coding-backend response cap, honouring the env override.

    Floors at 512 — below that the cap cannot fit even a short function
    plus the reasoning preamble these models emit first, which is the exact
    failure the constant above exists to avoid.
    """
    raw = os.environ.get(_CODE_MAX_TOKENS_ENV, "").strip()
    if raw:
        try:
            return max(512, int(raw))
        except ValueError:
            pass
    return _CODE_MAX_TOKENS


def load_backend(backend: str) -> tuple[str, str, str]:
    """Resolve (base_url, api_key, model) for an OpenAI-compatible backend.

    Raises RuntimeError('NOT CONFIGURED: ...') when the backend cannot be
    used — never falls back to a fabricated result.
    """
    name = (backend or "").strip().lower()
    if name == "nvidia":
        try:
            cfg = load_nvidia_config()
        except ValueError as exc:
            raise RuntimeError(f"NOT CONFIGURED: {exc}") from exc
        return cfg.base_url, cfg.api_key, cfg.model
    if name == "ollama":
        # v4.0 local backend: keyless, OpenAI-compatible, zero API spend.
        cfg = load_ollama_config()
        return cfg.base_url, cfg.api_key, cfg.model
    if name in ("deepseek", "freebuff", "free_deepseek"):
        key = os.environ.get("FREEBUFF_DEEPSEEK_API_KEY", "").strip()
        base = os.environ.get("FREEBUFF_DEEPSEEK_BASE_URL", "").strip()
        model = os.environ.get("FREEBUFF_DEEPSEEK_MODEL", "").strip()
        if not key:
            key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
            base = base or os.environ.get("DEEPSEEK_BASE_URL", "").strip()
            model = model or os.environ.get("DEEPSEEK_MODEL", "").strip()
        if not key:
            # v5.1: no DeepSeek-specific key, but the user DOES have an
            # NVIDIA key (NVIDIA NIM hosts DeepSeek models). Route the
            # deepseek backend through NVIDIA with a DeepSeek model id —
            # DEEPSEEK_NVIDIA_MODEL overrides the default.
            nvidia_key = os.environ.get("NVIDIA_API_KEY", "").strip()
            if nvidia_key:
                return (
                    os.environ.get("NVIDIA_BASE_URL", "").strip()
                    or NVIDIA_DEFAULT_BASE_URL,
                    nvidia_key,
                    os.environ.get("DEEPSEEK_NVIDIA_MODEL", "").strip()
                    or _DEEPSEEK_NVIDIA_MODEL,
                )
            raise RuntimeError(
                "NOT CONFIGURED: the DeepSeek coding backend needs "
                "FREEBUFF_DEEPSEEK_API_KEY (Freebuff free tier), "
                "DEEPSEEK_API_KEY, or NVIDIA_API_KEY (NVIDIA NIM hosts "
                "DeepSeek models) in .env. Nothing was run."
            )
        return base or _DEEPSEEK_DEFAULT_BASE_URL, key, model or _DEEPSEEK_DEFAULT_MODEL
    if name in ("codex", "openai_codex"):
        # v5.0: OpenAI Codex — OpenAI-compatible endpoint. Key from
        # CODEX_API_KEY (preferred) or OPENAI_API_KEY; model env-overridable.
        # v8.7: this is the API path only. ``run_code_task`` prefers the
        # user's real Codex CLI (their ChatGPT login) and only lands here as
        # a fallback, so the error names BOTH routes — the connections probe
        # reports on the CLI, and an error naming only the key read as a
        # contradiction of a green status light.
        key = os.environ.get("CODEX_API_KEY", "").strip()
        if not key:
            key = os.environ.get("OPENAI_API_KEY", "").strip()
        if not key:
            raise RuntimeError(
                # ASCII only: these surface on a Windows console, where a
                # non-ASCII dash renders as a replacement char.
                "NOT CONFIGURED: Codex needs EITHER the Codex CLI signed in "
                "(npm i -g @openai/codex, then 'codex login' - this is what "
                "the CODEX connection status checks) OR CODEX_API_KEY / "
                "OPENAI_API_KEY in .env. Nothing was run."
            )
        base = os.environ.get(
            "CODEX_BASE_URL", "https://api.openai.com/v1"
        ).strip()
        model = os.environ.get("CODEX_MODEL", "gpt-5-codex").strip()
        return base, key, model
    if name in ("qwen", "dashscope", "glm", "zhipu", "z.ai", "zai", "kimi", "moonshot"):
        # Chinese-lab OpenAI-compatible backends live in their own module
        # (kept out of this file to avoid a China-specific block growing
        # here) but return the same (base_url, api_key, model) contract, so
        # _run_openai_compat below runs them exactly like nvidia/deepseek.
        from dourmouse.cn_backends import load_backend as _load_cn_backend

        return _load_cn_backend(name)
    raise RuntimeError(
        f"ERROR: unknown code backend {backend!r} — use 'ollama', 'nvidia', "
        "'deepseek', 'codex', 'claude', 'qwen', 'glm' or 'kimi'."
    )


# -- injectable for tests (no network in the suite) ------------------------ #

def _openai_client_factory(base_url: str, api_key: str) -> Any:
    from openai import OpenAI

    # Keyless local backends (Ollama) carry an empty key by design; the SDK
    # rejects empty strings but Ollama ignores the value (reviewer-caught).
    return OpenAI(api_key=api_key or "local-keyless", base_url=base_url)


def _run_openai_compat(
    base_url: str,
    api_key: str,
    model: str,
    task: str,
    timeout: int,
) -> str:
    # Reference the module global at CALL time (never bind it as a default
    # parameter): tests monkeypatch the module attribute, and a def-time
    # default would capture the original and ignore the patch.
    client = _openai_client_factory(base_url, api_key)
    from dourmouse import privacy

    privacy.record_egress(backend=privacy.backend_for_base_url(base_url), model=model, text=task,
                          origin="code_backend")
    # Keyless => Ollama: thinking models consume the budget on reasoning before
    # content; disable for a direct answer. NVIDIA ignores the option.
    extra_body = {"enable_thinking": False} if not api_key else None
    try:
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": _CODING_SYSTEM},
                {"role": "user", "content": task},
            ],
            timeout=timeout,
            # Module global read at CALL time, same reason as the
            # _openai_client_factory note above.
            max_tokens=_code_max_tokens(),
            extra_body=extra_body,
        )
    except Exception as exc:  # openai raises many exception types
        raise RuntimeError(f"{model} API call failed: {exc}") from exc
    text = ""
    if resp and getattr(resp, "choices", None) and resp.choices:
        text = (resp.choices[0].message.content or "").strip()
    if not text:
        raise RuntimeError(f"{model} returned an empty response (honest).")
    return text


def _inject_shared_context(task: str) -> str:
    """v8.31: the CLI-shelled-out backends (Claude Code CLI, Codex CLI)
    don't speak the ToolSpec protocol — unlike every other subagent, whose
    LLM call gets ``query_shared_memory`` as a real callable tool
    (general_roster.py's ``_query_shared_memory_tool``), a shelled-out CLI
    process can only ever see what is in its ``task`` argv string. This
    injects real retrieved shared-memory context into that string BEFORE
    the subprocess runs, mirroring ``dispatch._append_memory_context``'s
    own prepend-onto-the-last-user-turn pattern (front of the text, not
    buried mid-prompt — the same reason that function gives for why a
    short instruction on the user turn is followed more reliably than one
    in a system prompt).

    Swallows any lookup failure and returns ``task`` UNCHANGED — an
    observer/retrieval helper must never break the task it is enriching,
    same rule ``dispatch._maybe_ingest_memory`` and
    ``shared_rag.merged_search`` itself already follow. When shared memory
    is NOT_CONFIGURED on this machine (neither ``DOURMOUSE_GLOBAL_MEMORY``
    nor ``DOURMOUSE_SPATIAL_VAULT_PATH`` set — the common case today),
    ``merged_search`` honestly finds no source to consult and this
    injects nothing: no placeholder, no fabricated context.
    """
    # PRIV: shared memory is the owner's Memory source. It is added to a task
    # that leaves for Anthropic or OpenAI only when the owner allowed Memory
    # and Private mode is off; this path never asks.
    from dourmouse import privacy

    if not privacy.auto_injection_allowed("memory"):
        return task
    try:
        from dourmouse.shared_rag import format_merged_result, merged_search

        result = merged_search(task, top_k=5)
    except Exception:  # noqa: BLE001 - injection must never break the task
        return task
    if not result.hits:
        return task
    context_block = format_merged_result(task, result)
    return f"{context_block}\n\n{task}"


def _run_claude_once(
    cli: str, task: str, session_args: list[str], *, cwd: str | None, timeout: int,
    toolcall_log_path: str | None = None,
) -> subprocess.CompletedProcess[str]:
    # A broken MCP config never stops coding from working: Claude runs
    # without Dourmouse tool access for this one call, and its own native
    # Bash/Write/Edit stay disabled either way (finding P3-8).
    mcp_args, bridge_wired = _claude_tool_args()
    env = _cli_env(cli)
    if toolcall_log_path and bridge_wired:
        # Real tool calls this invocation makes through the dourmouse MCP
        # bridge land in mcp_bridge.py's own subprocess -- a SEPARATE OS
        # process this `claude` binary spawns via --mcp-config, invisible
        # to dispatch.py's normal transcript bookkeeping otherwise (see
        # ClaudeCliClient._create's own comment in dispatch.py for the real
        # bug this closes: grounded-mode read tool_calls=None, unconditionally,
        # on every claude_cli completion, and treated a genuinely tool-backed
        # answer as if it were guessed). Only set when mcp_args is non-empty
        # -- a broken/missing MCP config above already means no bridge
        # subprocess will exist to read this var at all. A fresh path per
        # call (never the cached, shared mcp-config.json itself) is enough:
        # verified live (2026-09-19) that this real CLI inherits its own
        # process env into a spawned MCP server and merges the config's own
        # "env" dict on top rather than replacing it.
        env[_MCP_TOOLCALL_LOG_ENV_VAR] = toolcall_log_path
    # PRIV: the bridge gates Dourmouse tool results with this chat's Private
    # mode and placeholder map (handed over in a 0600 temp file for this one
    # call, read back and removed after it), and the request is recorded.
    from dourmouse import privacy

    privacy_env, privacy_map = privacy.bridge_handoff("claude_cli") if bridge_wired else ({}, None)
    env.update(privacy_env)
    privacy.record_egress(backend="claude_cli", model="claude", text=task, origin="claude_cli")
    try:
        return subprocess.run(
            # The task goes on stdin, never argv (finding #088): on Windows the
            # npm-installed CLI is a .cmd shim run through cmd.exe, whose 8191-char
            # limit and newline handling broke every first turn (the orchestrator
            # preamble alone is ~16.5 KB), and Linux caps one argument at 128 KB.
            [
                cli, "-p", "--permission-mode", "bypassPermissions",
                *session_args, *mcp_args,
            ],
            cwd=_scratch_cwd(cwd),
            env=env,
            input=task,
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"claude timed out after {timeout}s and was stopped; nothing finished in that time. Ask again with a smaller step, or raise DOURMOUSE_CLAUDE_TIMEOUT.") from None
    except OSError as exc:
        raise RuntimeError(f"could not run the claude CLI: {exc}") from exc
    finally:
        if privacy_map is not None:
            privacy.bridge_collect(privacy_map)


_SIGNIN_CACHE: dict[str, Any] = {"at": 0.0, "value": None}


def claude_cli_signed_in(*, ttl: float = 60.0) -> bool | None:
    """Whether the Claude CLI is signed in: True, False, or None when it cannot be told (CLI missing or
    `claude auth status` unreadable). Cached for ``ttl`` seconds. Finding #183 (owner test): with the CLI
    installed but signed out, every HOME turn failed with "NOT SIGNED IN" because Claude front mode is the
    default; the caller now falls back to the configured cloud backend instead."""
    import time

    now = time.monotonic()
    if _SIGNIN_CACHE["value"] is not None and now - _SIGNIN_CACHE["at"] < ttl:
        return _SIGNIN_CACHE["value"][0]
    result: bool | None = None
    try:
        from dourmouse.general_roster import _find_claude_cli

        cli = _find_claude_cli()
        if cli:
            # The same environment `claude -p` gets (finding #191): a leaked ANTHROPIC_API_KEY made this say
            # loggedIn true for a CLI that has no login of its own.
            proc = subprocess.run(  # noqa: S603 - the owner's own CLI, fixed argv
                [cli, "auth", "status"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8, check=False, stdin=subprocess.DEVNULL,
                env=_cli_env(cli),
            )
            data = json.loads(proc.stdout or "{}")
            if isinstance(data, dict) and isinstance(data.get("loggedIn"), bool):
                result = data["loggedIn"]
    except (OSError, ValueError, subprocess.SubprocessError):
        result = None
    _SIGNIN_CACHE["at"], _SIGNIN_CACHE["value"] = now, (result,)
    return result


#: The variables that decide WHICH account and WHICH model a `claude` process talks to. Finding #191 (owner test,
#: live): Dourmouse started from a shell whose Claude Code is pointed at another provider (ANTHROPIC_BASE_URL
#: at an Ollama or DeepSeek gateway, a placeholder ANTHROPIC_API_KEY, ANTHROPIC_DEFAULT_*_MODEL set to
#: "deepseek-r1:14b[1m]") passed all of it to every `claude` it ran. The CLI then ignored the owner's own
#: sign-in and each Claude-front turn answered "claude exited 1: [claude-code:unrecognized_model] ... Invalid
#: API key". The same variables made `claude auth status` say loggedIn true (authMethod api_key), which
#: defeated the signed-out fallback of finding #183. Dourmouse's Claude CLI backend is the owner's own Claude
#: sign-in and nothing else, so none of these reach the child. CLAUDE_CODE_OAUTH_TOKEN is not listed on
#: purpose: it is a way of signing in, not of routing somewhere else.
_CLAUDE_ROUTING_ENV = (
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_SMALL_FAST_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
)


def _cli_env(cli: str | None = None) -> dict[str, str]:
    """The environment to hand a coding CLI child process.

    Starts from a full copy of this process's own environment -- that
    inheritance is the whole point, and must not be narrowed. The Claude
    Code CLI resolves the user's subscription session itself, natively:
    from the macOS Keychain under the service name "Claude Code-credentials",
    or from ~/.claude/.credentials.json on Linux and Windows. Nothing here
    reads, injects, copies or logs a token; stripping the environment (or
    passing a hand-built one) is what would break that lookup, so we don't.

    The one thing taken out is _CLAUDE_ROUTING_ENV: those variables do not
    support the sign-in, they replace it (finding #191). Only the copy
    loses them; this process's own environment is left as it was.

    What IS added is PATH. A macOS app launched from the Dock or via `open`
    does not inherit the user's shell PATH: the dourmouse2.app server
    process was measured running with exactly

        PATH=/usr/bin:/bin:/usr/sbin:/sbin

    which contains neither ~/.local/bin (where `claude` actually lives on
    this machine) nor any Node install. So the binary could not be found,
    and even once found by absolute path it would have failed to run,
    because `claude` is a Node program that needs `node` on PATH. The
    directory the CLI itself was resolved from goes first, since a CLI's
    siblings are the most likely place its own helpers live.
    """
    env = dict(os.environ)
    for name in _CLAUDE_ROUTING_ENV:
        env.pop(name, None)

    extra: list[str] = []
    if cli:
        extra.append(str(Path(cli).resolve().parent))
    home_dirs = ("~/.local/bin", "~/.claude/local", "~/bin")
    # POSIX system dirs only off Windows (finding #088): there Path("/usr/bin")
    # became "D:\\usr\\bin" and put junk entries on the child's PATH.
    system_dirs = () if os.name == "nt" else ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin")
    for d in home_dirs + system_dirs:
        extra.append(str(Path(d).expanduser()))

    nvm = Path("~/.nvm/versions/node").expanduser()
    if nvm.is_dir():
        try:
            for version_dir in sorted(nvm.iterdir(), reverse=True):
                bin_dir = version_dir / "bin"
                if bin_dir.is_dir():
                    extra.append(str(bin_dir))
                    break  # the newest install is enough; don't stack them all
        except OSError:
            pass

    seen: set[str] = set()
    ordered: list[str] = []
    for part in extra + (env.get("PATH", "") or "").split(os.pathsep):
        if part and part not in seen:
            seen.add(part)
            ordered.append(part)
    env["PATH"] = os.pathsep.join(ordered)
    return env


def _run_claude(
    task: str, *, cwd: str | None, timeout: int, tab: str | None = None,
    toolcall_log_path: str | None = None,
) -> str:
    # Lazy import: code_backends must not import general_roster at module
    # load time (general_roster imports code_backends for the new tools).
    from dourmouse.general_roster import _find_claude_cli

    cli = _find_claude_cli()
    if cli is None:
        raise RuntimeError(
            "NOT CONFIGURED: the Claude Code CLI ('claude') was not found on "
            "PATH. Install it (npm i -g @anthropic-ai/claude-code) or set "
            "CLAUDE_CODE_CLI=/absolute/path/to/claude in .env. Nothing was run."
        )
    timeout = max(1, min(int(timeout), 600))
    # Real, live-reproduced bug (2026-09-12 production-testing sweep): this
    # function backs ClaudeCliClient — the TOP-LEVEL orchestrator brain used
    # whenever Claude Front Mode is on — and until now it called
    # _claude_session_key(cwd) with NO tab, exactly the "old single-session
    # behaviour" _claude_session_key's own docstring says is meant ONLY for
    # non-UI callers (tools, scheduled jobs). Every tab's top-level
    # Claude-front conversation therefore shared ONE real Claude CLI session
    # for the whole process's lifetime — the identical cross-tab bleeding
    # bug commit 24d6a7c fixed for the explicit code_claude TOOL path, just
    # never carried over to this newer sibling. Live-caught: a brand-new
    # tab's first-ever turn came back with bizarre, contextually-impossible
    # text ("told you five times", "Dourmouse down") lifted straight out of
    # a totally unrelated concurrent conversation sharing the same session.
    # This also means the capability preamble below (same fix the streaming
    # code_claude path already had) never fired for the orchestrator path
    # either, since _CLAUDE_SESSIONS already had an entry from whichever
    # unrelated conversation got there first — separately confirmed live: a
    # plain "bring Chrome to the front" answered "No tool here for that (no
    # dourmouse, no OS control tool available)" even though that tool is
    # real and working.
    session_key = _claude_session_key(cwd, tab)

    # Tell the model what it is and what it has, once per session (see
    # _first_turn_task, and the streaming code_claude path's own comment
    # for the full "the models don't know what tools they can use" history).
    #
    # The MCP retry below needs to know whether the bridge served any tool
    # call in the first attempt, so a tool-call log is always kept for this
    # run: the caller's, or a private temp file removed afterwards.
    own_log: str | None = None
    if toolcall_log_path is None:
        own_log = os.path.join(
            tempfile.gettempdir(), f"dourmouse-claude-toolcalls-{uuid.uuid4().hex}.ndjson"
        )
        log_path = own_log
    else:
        log_path = toolcall_log_path
    try:
        with _claude_session_run_lock(session_key):
            session_args = _claude_session_args(session_key)
            log_size_before = _toolcall_log_size(log_path)
            proc = _run_claude_once(
                cli, _first_turn_task(task, session_args), session_args, cwd=cwd,
                timeout=timeout, toolcall_log_path=log_path,
            )
            err = (proc.stderr or "").strip()
            if proc.returncode != 0 and "--resume" in session_args and (
                _CLAUDE_NO_SESSION_ERR in err or _CLAUDE_SESSION_IN_USE_ERR in err
            ):
                # Our tracked session id no longer resolves to a real conversation
                # (e.g. the user pruned Claude Code's local session history out from
                # under us), or the CLI reports it already in use — never keep
                # retrying a dead/stuck id forever. Forget it and start one honest
                # fresh conversation instead of hard-failing the whole task over
                # bookkeeping the caller can't see or fix.
                _forget_claude_session(session_key)
                session_args = _claude_session_args(session_key)
                log_size_before = _toolcall_log_size(log_path)
                proc = _run_claude_once(
                    cli, _first_turn_task(task, session_args), session_args, cwd=cwd,
                    timeout=timeout, toolcall_log_path=log_path,
                )
                err = (proc.stderr or "").strip()
            out = (proc.stdout or "").strip()
            # Real, live-reproduced issue (production-testing sweep, 2026-09-12):
            # `claude -p` can exit 0 with real stdout that is CLAUDE ITSELF
            # reporting its own MCP client failed to connect to the dourmouse
            # bridge this turn ("Dourmouse MCP server failed to connect
            # (CONNECTION_CLOSED). Can't access the `activate_app` tool...").
            # The bridge itself was isolated as healthy, so this reads as the
            # CLI's own MCP subprocess occasionally flaking on startup; one
            # honest retry gives it a fresh chance to connect. Capped at one.
            #
            # Finding P3-11: the retry used to repeat the exact same args, so
            # a first turn re-sent --session-id for a session the first
            # attempt had just created (the CLI refuses that as "already in
            # use"), and any answer that merely quoted those words re-ran a
            # turn whose tool calls had already happened. The retry now
            # resumes that session, and is skipped when the bridge logged a
            # tool call in the first attempt (it evidently connected).
            if (
                proc.returncode == 0
                and _CLAUDE_MCP_CONNECTION_FAILED_RE.search(out)
                and _toolcall_log_size(log_path) == log_size_before
            ):
                resume_args = ["--resume", session_args[1]]
                proc = _run_claude_once(
                    cli, task, resume_args, cwd=cwd, timeout=timeout,
                    toolcall_log_path=log_path,
                )
                err = (proc.stderr or "").strip()
                out = (proc.stdout or "").strip()
    finally:
        if own_log is not None:
            # missing_ok: the bridge never wrote one (no tool calls)
            Path(own_log).unlink(missing_ok=True)
    if proc.returncode != 0:
        # v8.7: `claude -p` exits 1 with an EMPTY stderr when the CLI is
        # installed but not signed in — the single most likely failure here,
        # and "exited 1: (no stderr)" tells the user nothing actionable.
        # Name the probable cause without asserting it: on Windows the login
        # lives in the Credential Manager, so we cannot confirm it from here.
        if not err:
            raise RuntimeError(
                "claude exited 1 with no error output. The most likely cause "
                "is that the CLI is installed but NOT SIGNED IN - run "
                "'claude' on the host machine and complete /login, then "
                "retry. (Sign-in cannot be verified from here: Windows keeps "
                "it in the Credential Manager.)"
            )
        raise RuntimeError(f"claude exited {proc.returncode}: {err[-2000:]}")
    if not out:
        raise RuntimeError("claude returned no output (honest).")
    return out[-_OUTPUT_CAP:]


# v13.2: real-time passthrough (explicit user request — "I only want to be
# talking to claude directly", "same thought tokens", "exact same experience
# as ... the terminal"). ``_run_claude`` above blocks on subprocess.run
# until the ENTIRE `claude -p` call finishes, then hands the whole answer
# to Dourmouse's OWN orchestrator LLM as one opaque tool_result string for
# it to read and re-narrate — that is a different model paraphrasing
# Claude's output after the fact, not "talking to Claude directly", and it
# throws away every live signal (text tokens as they're generated, the
# extended-thinking trace, each real tool call) until the whole run is
# already over.
#
# `claude -p --output-format stream-json --include-partial-messages` emits
# the CLI's real internal event stream as NDJSON while it runs — verified
# live on this machine: `stream_event` wraps the same Anthropic Messages
# API streaming shape (message_start/content_block_start/
# content_block_delta/content_block_stop/message_delta/message_stop) used
# everywhere else in this codebase for a live token feed, so
# content_block_delta.delta.text_delta.text IS the real per-token answer,
# content_block_delta.delta.thinking_delta.thinking IS the real reasoning
# trace, and a content_block_start with content_block.type=="tool_use" IS
# a real tool call Claude itself is making — not narrated, not summarized,
# the actual thing. webui.py wires this directly into the SAME SSE event
# vocabulary (assistant_delta/thinking_delta/tool_use/tool_result) the rest
# of the UI already renders, bypassing run_dispatch_messages and the
# Dourmouse system/roster prompt entirely for this one toolchain.
#
# --permission-mode bypassPermissions (v13.5, explicit user request: "give
# claude default approval for all mcps, i want the exact same way claude is
# used in terminal or on claude desktop within dourmouse, no skimping no
# difference at all"): this used to be acceptEdits, which only auto-approved
# file edits/writes and left Bash and every other tool category asking a
# permission question this headless subprocess has no TTY to answer, so
# those calls just silently failed or hung — the actual "skimping" the user
# was reporting. bypassPermissions is the real flag `claude --help` documents
# for "Bypass all permission checks" — the same trust level the user already
# operates at when running `claude` directly in their own terminal, so a
# CODE-screen task now gets the identical real tool access a terminal
# session would. This does NOT touch the separate, structural mcp_bridge.py
# exclusion list (delegate_task/code_*/claude_code/codex_code) — that guard
# exists to stop Claude recursively re-invoking itself/Dourmouse's own
# orchestration loop through the MCP bridge, a real infinite-loop/cost risk
# unrelated to file-edit approval, and stays in place.
def _tool_result_content_to_text(content: Any) -> str:
    """A tool_result 'content' field from Claude Code's own stream-json is
    a string OR a list of content blocks (real shapes seen live: {"type":
    "text", "text": ...} and {"type": "tool_reference", "tool_name": ...}
    -- an internal bookkeeping block, not documented Anthropic API output).

    Real, live-reproduced bug (2026-09-13): anything not a plain string
    fell straight to json.dumps(content) -- the CODE screen's own
    transcript showed raw ``[{"type": "text", "text": "WEB SEARCH
    RESULTS..."}]`` blobs and bare ``[{"type": "tool_reference", ...}]``
    dumps as if they were the model's own words. Extracts just the
    human-readable text a person actually asked for; anything genuinely
    unrecognized degrades to a short honest placeholder instead of a raw
    JSON dump, so a future block type this function doesn't know about
    yet still can't leak engine internals onto a user-facing screen.
    """
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return "" if content is None else f"[{type(content).__name__} tool result content]"
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
        elif btype == "tool_reference":
            parts.append(f"[used tool: {block.get('tool_name', '?')}]")
        elif btype:
            parts.append(f"[{btype} content]")
    return "\n".join(parts)


def stream_claude(
    task: str,
    *,
    cwd: str | None,
    timeout: int,
    tab: str | None = None,
    on_delta: Callable[[str], None],
    on_thinking: Callable[[str], None] | None = None,
    on_tool_use: Callable[[str, str], None] | None = None,
    on_tool_result: Callable[[str], None] | None = None,
    on_usage: Callable[[dict[str, Any]], None] | None = None,
) -> str:
    """Stream one real ``claude -p`` run live; returns the final result text
    (the CLI's own ``type:"result"`` ``result`` field — the same string
    ``_run_claude`` returns, so a caller only wanting the final text can
    treat this as a drop-in). Same session continuity (``--session-id``/
    ``--resume``) and MCP tool wiring as ``_run_claude``; same honest
    NOT CONFIGURED / real-error contract (Rule 2.2) — nothing here ever
    fabricates a result.

    ``on_tool_use(name, raw_arguments_json)`` fires TWICE per tool call:
    once with empty arguments the instant Claude starts the call (so the
    UI can show "USING <tool>" immediately, matching how it feels watching
    the terminal), and once more with the complete arguments once Claude
    finishes emitting them. ``on_tool_result(text)`` fires when Claude's
    own tool execution reports back (a ``role: user`` message carrying a
    ``tool_result`` content block — Claude runs its OWN tools directly;
    this is Dourmouse OBSERVING that, never re-executing anything).
    """
    from dourmouse.general_roster import _find_claude_cli

    cli = _find_claude_cli()
    if cli is None:
        raise RuntimeError(
            "NOT CONFIGURED: the Claude Code CLI ('claude') was not found on "
            "PATH. Install it (npm i -g @anthropic-ai/claude-code) or set "
            "CLAUDE_CODE_CLI=/absolute/path/to/claude in .env. Nothing was run."
        )
    timeout = max(1, min(int(timeout), 600))
    session_key = _claude_session_key(cwd, tab)

    # Tell the model what it is and what it has, once per session.
    #
    # Reported by the user: "the models don't know what tools or agents they
    # can use". That was literally true. MCP tools are discoverable but not
    # announced, so every turn opened with a ToolSearch round trip before any
    # work could start -- and sometimes ended with the model concluding it had
    # no relevant tool when it plainly did. Google Drive was reachable for
    # weeks by an agent that never knew to look.
    #
    # Prepended to the FIRST prompt of a session only. The CLI is invoked with
    # --session-id on the first call for a working directory and --resume
    # after, so it holds the conversation itself; re-sending a ~2,300-token
    # briefing every turn would be paid for every turn and would tell the
    # model nothing it had not already been told.
    # The briefing is added per run by _first_turn_task, which keys it on the
    # --session-id the run actually uses (findings P3-10, P3-12).
    mcp_args, _bridge_wired = _claude_tool_args()
    # PRIV: the bridge gates Dourmouse tool results for this chat (Private
    # mode, placeholders), the request is recorded, and placeholders in the
    # streamed reply are shown to the owner as the real values.
    from dourmouse import privacy

    privacy_env, privacy_map = privacy.bridge_handoff("claude_cli") if _bridge_wired else ({}, None)
    privacy_mapping = privacy.mapping_for_current_chat()
    restorer = privacy.StreamRestorer(privacy_mapping, on_delta) if on_delta is not None else None
    if restorer is not None:
        on_delta = restorer.feed
    cli_env = _cli_env(cli)
    cli_env.update(privacy_env)

    def _run_once(session_args: list[str]) -> tuple[int | None, str, str, bool]:
        run_task = _first_turn_task(task, session_args)
        privacy.record_egress(backend="claude_cli", model="claude", text=run_task, origin="claude_cli_stream")
        proc = subprocess.Popen(
            # The task goes on stdin, never argv (finding #088): on Windows the
            # npm-installed CLI is a .cmd shim run through cmd.exe, whose 8191-char
            # limit and newline handling broke every first turn (the orchestrator
            # preamble alone is ~16.5 KB), and Linux caps one argument at 128 KB.
            [
                cli, "-p", "--output-format", "stream-json",
                "--include-partial-messages", "--verbose",
                "--permission-mode", "bypassPermissions",
                *session_args, *mcp_args,
            ],
            cwd=_scratch_cwd(cwd),
            env=cli_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            bufsize=1,
        )
        # claude reads the whole prompt before it writes anything, so writing
        # it all up front cannot deadlock against a full stdout pipe.
        try:
            assert proc.stdin is not None
            proc.stdin.write(run_task)
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass  # the CLI died at startup; its exit code and stderr say why
        stopped = threading.Event()
        timed_out = threading.Event()

        def _watchdog() -> None:
            if not stopped.wait(timeout):
                # Finding P3-9: remember WHY the process died, so a timeout
                # is not reported as "exited with no error output".
                timed_out.set()
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001 - best-effort kill
                    pass

        # Finding P3-13: drain stderr while stdout streams. Reading it only
        # after stdout hit EOF let a CLI that wrote more than a pipe buffer
        # to stderr block forever, until the watchdog killed it.
        stderr_parts: list[str] = []

        def _drain_stderr() -> None:
            try:
                if proc.stderr:
                    stderr_parts.append(proc.stderr.read() or "")
            except (OSError, ValueError):
                pass  # the pipe closed under us after a kill; the exit code says why

        watchdog = threading.Thread(target=_watchdog, daemon=True)
        watchdog.start()
        stderr_reader = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_reader.start()
        final_result = ""
        # Per content_block index: the tool's name (known at block start)
        # and its input_json_delta fragments, joined once the block closes.
        tool_name_by_index: dict[int, str] = {}
        tool_args_by_index: dict[int, list[str]] = {}
        try:
            for raw_line in proc.stdout or []:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                etype = ev.get("type")
                if etype == "stream_event":
                    inner = ev.get("event") or {}
                    itype = inner.get("type")
                    if itype == "content_block_start":
                        block = inner.get("content_block") or {}
                        if block.get("type") == "tool_use":
                            idx = inner.get("index")
                            name = block.get("name") or "tool"
                            tool_name_by_index[idx] = name
                            tool_args_by_index[idx] = []
                            if on_tool_use:
                                on_tool_use(name, "")
                    elif itype == "content_block_delta":
                        delta = inner.get("delta") or {}
                        dtype = delta.get("type")
                        if dtype == "text_delta" and delta.get("text"):
                            on_delta(delta["text"])
                        elif dtype == "thinking_delta" and on_thinking and delta.get("thinking"):
                            on_thinking(delta["thinking"])
                        elif dtype == "input_json_delta":
                            idx = inner.get("index")
                            tool_args_by_index.setdefault(idx, []).append(
                                delta.get("partial_json", "")
                            )
                    elif itype == "content_block_stop":
                        idx = inner.get("index")
                        if idx in tool_name_by_index and on_tool_use:
                            on_tool_use(
                                tool_name_by_index[idx],
                                "".join(tool_args_by_index.get(idx, [])),
                            )
                elif etype == "user" and on_tool_result:
                    for block in (ev.get("message") or {}).get("content") or []:
                        if block.get("type") != "tool_result":
                            continue
                        text = _tool_result_content_to_text(block.get("content"))
                        on_tool_result((text or "")[:2000])
                elif etype == "result":
                    final_result = ev.get("result") or ""
                    if on_usage:
                        # v13.6: real usage bar ("how much usage you have
                        # used on claude") -- the CLI's own real result
                        # event, live-verified this session (a real `claude
                        # -p` call), carries genuine cost/token accounting
                        # (total_cost_usd, usage.input_tokens/output_tokens/
                        # cache_*) that used to be discarded here (only
                        # .result text was kept). Never fabricated: any
                        # field missing from a real response is simply
                        # absent from this dict, not zero-filled.
                        raw_usage = ev.get("usage") or {}
                        usage_out: dict[str, Any] = {}
                        if isinstance(ev.get("total_cost_usd"), (int, float)):
                            usage_out["cost_usd"] = float(ev["total_cost_usd"])
                        for field in (
                            "input_tokens", "output_tokens",
                            "cache_creation_input_tokens", "cache_read_input_tokens",
                        ):
                            value = raw_usage.get(field)
                            if isinstance(value, int):
                                usage_out[field] = value
                        if usage_out:
                            try:
                                on_usage(usage_out)
                            except Exception:  # noqa: BLE001 - a usage-tracking failure must never break the real reply
                                pass
        finally:
            stopped.set()
            try:
                proc.wait(timeout=2)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        stderr_reader.join(timeout=5)
        return proc.returncode, final_result, "".join(stderr_parts), timed_out.is_set()

    try:
        with _claude_session_run_lock(session_key):
            session_args = _claude_session_args(session_key)
            returncode, final_result, err, timed_out = _run_once(session_args)
            if not timed_out and returncode != 0 and "--resume" in session_args and (
                _CLAUDE_NO_SESSION_ERR in err or _CLAUDE_SESSION_IN_USE_ERR in err
            ):
                _forget_claude_session(session_key)
                session_args = _claude_session_args(session_key)
                returncode, final_result, err, timed_out = _run_once(session_args)
    finally:
        if privacy_map is not None:
            privacy.bridge_collect(privacy_map)
        if restorer is not None:
            restorer.finish()
    final_result = privacy_mapping.restore_text(final_result)
    err = err.strip()
    if timed_out:
        raise RuntimeError(
            f"claude timed out after {timeout}s and was stopped; any text already "
            "shown for this turn is partial."
        )
    if returncode != 0:
        if not err:
            raise RuntimeError(
                "claude exited 1 with no error output. The most likely cause "
                "is that the CLI is installed but NOT SIGNED IN - run "
                "'claude' on the host machine and complete /login, then "
                "retry."
            )
        raise RuntimeError(f"claude exited {returncode}: {err[-2000:]}")
    if not final_result:
        raise RuntimeError("claude returned no output (honest).")
    return final_result[-_OUTPUT_CAP:]


#: R5-2: the permission profile Codex front mode runs under. ``:minimal`` is Codex's own set of system paths a
#: command needs to start; the only other readable folder is the empty scratch folder. Nothing under the home
#: folder (.env, ~/.ssh, documents) can be read. Checked with `codex sandbox` (no model call) on codex-cli 0.144.
_CODEX_PROFILE = "dourmouse_front"


def _codex_front_args(scratch: str, bridge_env: dict[str, str]) -> list[str]:
    """The ``-c`` overrides for one Codex front-mode run: the deny-by-default profile, and the bridge's
    per-call privacy environment (``mcp_servers.dourmouse.env`` merges into the registered server's env)."""
    import json as _json

    fs = "{" + f'":minimal"="read",{_json.dumps(scratch)}="read"' + "}"
    args = [
        "-c", f'default_permissions="{_CODEX_PROFILE}"',
        "-c", f"permissions.{_CODEX_PROFILE}.filesystem={fs}",
    ]
    for key, value in bridge_env.items():
        args += ["-c", f"mcp_servers.dourmouse.env.{key}={_json.dumps(value)}"]
    return args


def _run_codex(task: str, *, cwd: str | None, timeout: int) -> str:
    """Run a coding task through the user's real Codex CLI (headless).

    v8.7: ``code_codex`` previously went straight to the OpenAI API, while
    the CODEX connection probe reports on the CLI + ~/.codex/auth.json. The
    two disagreed, so a user who ran ``codex login`` saw a green light and
    still got "needs CODEX_API_KEY". The CLI is now the primary path — the
    same thing the status light actually measures — and the API key remains
    a fallback for users who have one. Mirrors ``_run_claude``: real output
    or an honest error, never a fabricated result.
    """
    from dourmouse.general_roster import _find_codex_cli

    cli = _find_codex_cli()
    if cli is None:
        # No CLI: fall back to the API path, which raises its own honest
        # NOT CONFIGURED naming both routes when no key is set either.
        base_url, api_key, model = load_backend("codex")
        return _run_openai_compat(base_url, api_key, model, task, timeout)
    try:
        from dourmouse.mcp_bridge import ensure_codex_mcp_registered

        ensure_codex_mcp_registered(cli)
    except Exception:  # noqa: BLE001 - best-effort, same reasoning as the
        # Claude MCP wiring above: a registration failure must never break
        # a coding task that doesn't even need Dourmouse's own tools.
        pass
    timeout = max(1, min(int(timeout), 600))
    from dourmouse import privacy

    privacy.record_egress(backend="codex_cli", model="codex", text=task, origin="codex_cli")
    # R5-2: Codex runs under a permission profile that can read nothing but an empty scratch folder
    # (its own shell and file reads reach OpenAI without passing the privacy gate), and its Dourmouse
    # bridge is handed this chat's Private flag and placeholder map for this one call.
    scratch = _scratch_cwd(cwd or ".")
    privacy_env, privacy_map = privacy.bridge_handoff("codex_cli")
    try:
        proc = subprocess.run(
            # The task goes on stdin, never argv (finding #088): on Windows the
            # npm-installed CLI is a .cmd shim run through cmd.exe, whose 8191-char
            # limit and newline handling broke every first turn (the orchestrator
            # preamble alone is ~16.5 KB), and Linux caps one argument at 128 KB.
            [cli, "exec", *_codex_front_args(str(scratch), privacy_env), "-", "--skip-git-repo-check"],
            cwd=scratch,
            input=task,
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"codex timed out after {timeout}s (task still running).") from None
    except OSError as exc:
        raise RuntimeError(f"could not run the codex CLI: {exc}") from exc
    finally:
        privacy.bridge_collect(privacy_map, backend="codex_cli")
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if proc.returncode != 0:
        detail = err[-2000:] or "(no stderr)"
        lowered = (err + out).lower()
        if "login" in lowered or "auth" in lowered or not err:
            raise RuntimeError(
                f"codex exited {proc.returncode}: {detail} — if this is an "
                "auth failure, run 'codex login' on the host machine and "
                "retry."
            )
        raise RuntimeError(f"codex exited {proc.returncode}: {detail}")
    if not out:
        raise RuntimeError("codex returned no output (honest).")
    return out[-_OUTPUT_CAP:]


def run_code_task(
    backend: str,
    task: str,
    *,
    cwd: str | None = None,
    timeout: int = 120,
    tab: str | None = None,
    toolcall_log_path: str | None = None,
) -> str:
    """Run a coding task through the chosen backend; returns REAL output.

    Raises RuntimeError on any configuration or execution failure — the
    caller surfaces it honestly, never as fabricated code.

    ``tab`` (optional) identifies the calling conversation for the "claude"
    backend's own per-tab session isolation (see _claude_session_key) —
    omit it only for a genuine non-UI caller (a tool, a scheduled job) that
    really does want the single shared legacy session.

    ``toolcall_log_path`` (optional, "claude" backend only -- silently
    ignored by every other backend, none of which route through the
    dourmouse MCP bridge): a fresh, caller-owned file path. Any REAL tool
    call this run makes through the bridge gets appended there as it
    happens (see mcp_bridge.py's own _log_toolcall); the caller reads it
    back after this returns. See ClaudeCliClient._create in dispatch.py
    for the real bug this exists to let that caller fix.
    """
    task = (task or "").strip()
    if not task:
        raise RuntimeError("run_code_task requires a non-empty 'task'.")
    name = (backend or "").strip().lower()
    # R5-6: the task is model-written and may quote what this request read; it goes only to the request's own
    # backend once a sensitive source has been read.
    from dourmouse import privacy

    if name == "claude":
        target = "claude_cli"
    elif name in ("codex", "openai_codex"):
        target = "codex_cli"
    else:
        try:
            target = privacy.backend_for_base_url(load_backend(name)[0])
        except RuntimeError:
            target = name  # not configured: the run below reports that; nothing is sent
    refusal = privacy.forward_refusal(target)
    if refusal is not None:
        raise RuntimeError(refusal)
    if name == "claude":
        # v8.31: inject real shared-memory context before the CLI ever
        # sees the task — see _inject_shared_context's own docstring for
        # why this is scoped to the CLI-shelled-out backends only.
        return _run_claude(
            _inject_shared_context(task), cwd=cwd, timeout=timeout, tab=tab,
            toolcall_log_path=toolcall_log_path,
        )
    if name in ("codex", "openai_codex"):
        # v8.7: CLI first (what the CODEX status light measures), API key
        # only as a fallback — see _run_codex. v8.31: same shared-memory
        # injection as the claude branch above, before either the CLI or
        # its API fallback runs.
        return _run_codex(_inject_shared_context(task), cwd=cwd, timeout=timeout)
    base_url, api_key, model = load_backend(name)
    return _run_openai_compat(base_url, api_key, model, task, timeout)
