"""Laptop-wide access tools for the General Dispatch Agent (RUN:GENERAL).

Adds a ``system`` subagent that can operate across the whole machine — not
just the workspace sandbox — so the dispatcher behaves like Claude Cowork:
read/write/list/delete files anywhere, run shell commands, open files and
apps, read the clipboard, and report real system metrics.

SAFETY MODEL (master prompt Section 2.9, enforced deterministically — never
an LLM judgment call, Rule 2.8):

- Reads and local changes (read_path, list_path, write_path, system_info,
  clipboard_get/set, open_path) are REGULAR: they proceed without asking.
- Deletion (delete_path) is REQUIRES_CONFIRMATION per item, engine-enforced.
- run_command is REGULAR but runs inside a kernel-enforced sandbox
  (macOS sandbox-exec / Seatbelt, see sandbox.py): it structurally cannot
  reach credential dirs, cannot write outside the workspace + cwd, and has
  network denied by default. A deterministic danger classifier runs first as
  a cheap fast-path pre-filter (sudo, git push, rm, global package installs,
  remote code via curl|sh, device writes, disk formatting, power control,
  kill-all) — commands it refuses must be re-run through the
  confirmation-gated run_privileged_command, which surfaces in the UI's
  INTERVENTIONS column for explicit human approval.
- Credential/system paths (~/.ssh, ~/.aws, ~/.gnupg, /etc, /usr, /System,
  /Library/Keychains) are never READ, written to, or deleted (Rule 2.6).

SAFETY UPGRADE (v2.0 build prompt Phase 0): the sensitive-path gate is now
applied to ALL four file tools — read_path previously lacked it. Beyond
credential/system directories, filenames that are themselves credentials are
blocked anywhere: .env*, *.pem, *.key, bare id_rsa/id_ed25519-style keys,
.netrc, .npmrc, .pgpass (see _SENSITIVE_FILENAME_PATTERNS). This closes the
real gap where read_path("~/Downloads/id_rsa") or read_path("<project>/.env")
would have silently shipped secrets to the model.

SAFETY UPGRADE (v2.0 build prompt Phase 1): run_command now executes inside
a kernel-enforced sandbox (sandbox.py, sandbox-exec / Seatbelt). The danger
classifier below is now a FAST-PATH PRE-FILTER, not the safety guarantee —
commands that dodge it (python3 -c "os.remove(...)", find ~/.ssh -delete,
cat ~/.aws/credentials) are blocked at the OS level by the sandbox instead.
run_privileged_command stays UNSANDBOXED by design: its entire purpose is
"run exactly this after a human explicitly approved exactly this command."
"""

from __future__ import annotations

import logging
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from dourmouse import git_safety
from dourmouse.dispatch import Permission, Subagent, ToolSpec
from dourmouse.path_identity import folded_parts, is_under_folded, name_in
from dourmouse.sandbox import run_sandboxed

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_CWD = str(_PROJECT_ROOT)
_OUTPUT_CAP = 20_000  # chars of command output returned to the model

# Paths that must never be read, written to, or deleted by the agent
# (credentials / system dirs). System roots are matched as path prefixes;
# credential directories are matched by ANY path component (works for any
# home dir, e.g. /Users/me/.ssh or /Users/aditagrawal/.ssh).
_SYSTEM_ROOT_PARTS = (
    "/etc",
    "/usr",
    "/System",
    "/Library/Keychains",
    "/private/etc",
    # Windows system roots (matched case-insensitively — see _is_sensitive).
    # Without these the guard silently misses C:\Windows\... on Windows,
    # which is exactly the credential/system hole this gate exists to close.
    r"C:\Windows",
    r"C:\Program Files",
    r"C:\Program Files (x86)",
    r"C:\ProgramData",
)
_SENSITIVE_COMPONENTS = {
    ".ssh", ".aws", ".gnupg", ".kube", ".docker", "Keychains",
    # Phase H (review of the Wave 1 text viewer): a Chromium profile keeps
    # each site's localStorage, sessionStorage and IndexedDB in these folders
    # as .log and .ldb files, and many sites keep their sign-in tokens there.
    # The pane's own profile (dourmouse-electron/Partitions/...) and Chrome's
    # are both covered; .log is a text type the viewer would otherwise show.
    "Local Storage", "Session Storage", "IndexedDB",
}

# Filenames that are themselves credentials, matched regardless of directory
# (v2.0 Phase 0): .env* (API keys in any project root, incl. this repo's own
# .env), key/cert files, bare SSH key names that can live outside .ssh
# (e.g. downloaded to ~/Downloads), and classic netrc/npmrc/pgpass.
_SENSITIVE_FILENAME_PATTERNS = (
    re.compile(r"^\.env(\..*)?$"),
    re.compile(r"\.pem$"),
    re.compile(r"\.key$"),
    re.compile(r"^id_(rsa|ed25519|ecdsa|dsa)$"),
    re.compile(r"^\.netrc$"),
    re.compile(r"^\.npmrc$"),
    re.compile(r"^\.pgpass$"),
    # finding #157 R2B-06: more places a credential or a private history sits
    re.compile(r"^\.git-credentials$"),
    re.compile(r"^\.pypirc$"),
    re.compile(r"^\.(zsh|bash|python|psql|mysql|sqlite)_history$"),
    re.compile(r"^(browser_creds|spotify_tokens|mcp_servers)\.json$"),
    re.compile(r"^dourmouse_auth\.db(-wal|-shm)?$"),
    re.compile(r"^(Login Data|Login Data For Account|Cookies|Web Data|Cookies\.binarycookies)$"),
)


# --------------------------------------------------------------------------- #
# Deterministic danger classifier for run_command (Rule 2.8)
# --------------------------------------------------------------------------- #

_DANGEROUS_COMMAND_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b(sudo|doas|pkexec)\b|\bsu\s+-"), "privilege escalation"),
    (re.compile(r"\bgit\s+push\b"), "remote git push (irreversible)"),
    # finding #161: app driving owner controls are not for the shell (allow list, resume, act, kill file)
    (re.compile(r"/api/os/apps\b|app_driver/(KILL|allowed)|/api/os/phone_driver|phone_driver/allowed|phone_driver[/.](network|wireless|debloat)|/api/phone/admin", re.I), "app-driving and phone pairing owner controls are not reachable from the shell"),
    # rm as a deletion verb requires a following arg/whitespace — a filename
    # containing "rm" (cat rm.txt, ls /etc/rm-dir) is NOT deletion.
    (re.compile(r"\brm(?=\s|$)"), "file/directory deletion (use delete_path or run_privileged_command)"),
    (re.compile(r"\brmdir(?=\s|$)"), "directory removal"),
    (
        re.compile(r"\b(curl|wget)\b[^|;]*\|\s*(sh|bash|zsh|dash)\b"),
        "remote code execution via pipe",
    ),
    # These package managers install globally BY DEFAULT — block unconditionally.
    (
        re.compile(r"\b(brew|apt-get|apt|dnf|yum)\s+(install|remove|update|upgrade|uninstall)\b"),
        "system package manager operation (global by default)",
    ),
    # pip/npm are local by default; only the global flag is blocked.
    (
        re.compile(r"\b(pip|pip3|npm|yarn|pnpm|composer|gem)\s+.*\s(-g|--global)\b"),
        "global package installation",
    ),
    (re.compile(r"\bdd\b.*\bof=/dev/"), "direct write to a device"),
    (re.compile(r"\b(mkfs|fdisk|diskutil)\b"), "disk partitioning/formatting"),
    (re.compile(r"\b(shutdown|reboot|poweroff|halt|init|launchctl)\b"), "system power/service control"),
    (re.compile(r"\b(killall|pkill)\b"), "killing processes"),
    (re.compile(r"\bkill\s+-9?\s+(-1|0)\b"), "kill-all processes"),
    (re.compile(r"\bchmod\b.*\s(/|/usr|/etc|/System)"), "recursive permission change on system roots"),
    (
        re.compile(r"(>|>>)\s*(/etc/|/usr/|/System/|/Library/Keychains)"),
        "redirect overwrite into a system path",
    ),
    # Phase 0 interim read-side hardening (explicitly acknowledged as still
    # bypassable — Phase 1's sandbox replaces this class of protection):
    (
        re.compile(r"\bcat\b.*\.(ssh|aws|gnupg|kube|docker)\b"),
        "reading credential directory contents",
    ),
    (
        re.compile(r"\bos\.remove\b|\bos\.unlink\b|shutil\.rmtree"),
        "programmatic file deletion via interpreter",
    ),
]


def classify_command(command: str) -> tuple[bool, str]:
    """Return (blocked, reason) for a shell command. Pure, deterministic."""
    for pattern, reason in _DANGEROUS_COMMAND_PATTERNS:
        if pattern.search(command):
            return True, reason
    return False, ""


# --------------------------------------------------------------------------- #
# Path guards
# --------------------------------------------------------------------------- #

def _resolve_abs(raw: str) -> Path | None:
    """Expand ~ and require an absolute path (full-laptop scope)."""
    path = Path(raw).expanduser()
    if not path.is_absolute():
        return None
    return path


_CLI_CREDENTIAL_NAMES = frozenset(
    {"auth.json", "credentials.json", ".credentials.json", ".claude.json", "client_secret.json", "service_account.json"}
)
_CLI_CREDENTIAL_DIRS = (".codex", ".claude", ".dourmouse", "dourmouse-electron", "dourmouse_auth")


def _is_cli_credential_file(resolved: Path) -> bool:
    """Credential JSON that has a text extension, so the previewer must not show it
    (finding #161): Codex and Claude CLI logins, Google client secrets, Dourmouse's own."""
    name = resolved.name.casefold()
    if name in _CLI_CREDENTIAL_NAMES or name.startswith(("client_secret", "token.")) or name == "tokens.json":
        return True
    parts = {c.casefold() for c in resolved.parts}
    return bool(parts & set(_CLI_CREDENTIAL_DIRS)) and resolved.suffix.casefold() in {".json", ".db", ".sqlite", ".yaml", ".yml", ".toml", ".ini"}


def _is_sensitive(path: Path) -> bool:
    """True if the path is inside a credential/system root (write/delete).

    System roots match by prefix; credential dirs (.ssh, .aws, .gnupg, ...)
    match by any path component so the guard works for any home directory
    or symlinked path.
    """
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    if any(comp in _SENSITIVE_COMPONENTS for comp in resolved.parts):
        return True
    # macOS volumes are case-insensitive: ~/.SSH is ~/.ssh (finding #161).
    _folded_components = {c.casefold() for c in _SENSITIVE_COMPONENTS}
    if any(comp.casefold() in _folded_components for comp in resolved.parts):
        return True
    if _is_cli_credential_file(resolved):
        return True
    # A filename that is itself a credential (.env, *.pem, *.key, id_rsa,
    # .netrc, .npmrc, .pgpass) is sensitive in ANY directory — the directory
    # guard alone missed e.g. a downloaded key or a project-root .env.
    # NOTE: `search`, not `match` — the suffix patterns ("*.pem", "*.key")
    # must match ANY file ending that way, not only names STARTING with them.
    if any(pat.search(resolved.name) or pat.search(resolved.name.casefold()) for pat in _SENSITIVE_FILENAME_PATTERNS):
        return True
    # gcloud credentials live under .config/gcloud — match the slash-delimited
    # tail so a legit path like ~/.config/gcloud-sandbox/ doesn't false-positive.
    if "/.config/gcloud/" in str(resolved) + "/" or "/.config/gh/" in str(resolved) + "/":
        return True
    for root in _SYSTEM_ROOT_PARTS:
        try:
            if os.name == "nt" and root.startswith("C:"):
                # Windows paths are case-insensitive; relative_to is not.
                if str(resolved).lower().startswith(root.lower()):
                    return True
            else:
                resolved.relative_to(Path(root))
                return True
        except ValueError:
            continue
    return False


# --------------------------------------------------------------------------- #
# File tools (full laptop scope)
# --------------------------------------------------------------------------- #

def _read_path_tool(arguments: dict[str, Any]) -> str:
    raw = arguments.get("path", "")
    target = _resolve_abs(raw)
    if target is None:
        return "ERROR: read_path requires an ABSOLUTE path (e.g. /Users/you/file.txt)."
    if _is_sensitive(target):
        return (
            f"REFUSED: {target} is inside a credential/system directory "
            "(Rule 2.6) — the agent never reads there."
        )
    from dourmouse import privacy

    if privacy.protected_workspace_source(str(target)) is not None:
        # R5-8: the app's own memory, past chats and state are read through their own tools, not as a file.
        return (
            f"REFUSED: {target} is inside the app's own state folders (memory, sessions, device wiki, "
            "state); use the tool made for that content instead."
        )
    if not target.is_file():
        return f"ERROR: no such file: {target}"
    try:
        return target.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"ERROR: could not read {target}: {exc}"


def _list_path_tool(arguments: dict[str, Any]) -> str:
    raw = arguments.get("path", ".")
    target = _resolve_abs(raw)
    if target is None:
        # Allow relative paths here: they resolve against the project root.
        target = Path(raw).expanduser()
        if not target.is_absolute():
            target = _PROJECT_ROOT / target
    if not target.is_dir():
        return f"ERROR: not a directory: {target}"
    try:
        entries = sorted(
            p.name + ("/" if p.is_dir() else "") for p in target.iterdir()
        )
    except OSError as exc:
        return f"ERROR: could not list {target}: {exc}"
    return f"LISTING {target}:\n" + ("\n".join(entries) if entries else "(empty)")


def _repo_map_tool(arguments: dict[str, Any]) -> str:
    """Aider port part 2/4 (dourmouse/repo_map.py): a real tree-sitter
    structural map of a codebase — classes/functions/signatures, no
    bodies. Use BEFORE editing an unfamiliar project so a small model's
    context holds real structure instead of nothing, and a large one
    doesn't burn its window re-reading files it hasn't touched yet.
    """
    raw = arguments.get("path", ".")
    target = _resolve_abs(raw)
    if target is None:
        target = Path(raw).expanduser()
        if not target.is_absolute():
            target = _PROJECT_ROOT / target
    try:
        max_total_chars = int(arguments.get("max_total_chars", 12_000))
        max_files = int(arguments.get("max_files", 400))
    except (TypeError, ValueError):
        return "ERROR: max_total_chars/max_files must be integers."
    try:
        from dourmouse import repo_map
    except Exception as exc:  # noqa: BLE001 - optional dep, report honestly
        return f"NOT CONFIGURED: repo_map needs tree-sitter installed ({exc})."
    try:
        return repo_map.generate_repo_map(
            target, max_files=max_files, max_total_chars=max_total_chars
        )
    except Exception as exc:  # noqa: BLE001 - a bad grammar/file must not crash the turn
        return f"REPO MAP FAILED (reported honestly): {type(exc).__name__}: {exc}"


def _apply_search_replace_tool(arguments: dict[str, Any]) -> str:
    """Aider port part 3/4 (dourmouse/patch_apply.py): apply one or more
    SEARCH/REPLACE blocks to a real file, atomically, with a real
    pre-write syntax check. Prefer this over write_path for an edit to an
    EXISTING file — it shows exactly what changed and can never silently
    corrupt working code.
    """
    raw = arguments.get("path", "")
    target = _resolve_abs(raw)
    if target is None:
        return "ERROR: apply_search_replace requires an ABSOLUTE path."
    if _is_sensitive(target):
        return (
            f"REFUSED: {target} is inside a credential/system directory "
            "(Rule 2.6) — the agent never writes there."
        )
    refused = _refused_target("apply_search_replace", target)
    if refused:
        return refused
    from dourmouse import patch_apply

    result = patch_apply.apply_search_replace(target, arguments.get("patch", ""))
    if not result.ok:
        return result.message
    out = result.message + _auto_commit_suffix(target, "patched")
    if result.diff:
        out += "\n\n" + result.diff
    return out


def _apply_patch_tool(arguments: dict[str, Any]) -> str:
    """Aider port part 3/4: apply a unified diff to a real file,
    atomically, with a real pre-write syntax check. Tolerates a stale
    hunk line number as long as the CONTEXT still matches somewhere in
    the file (same tolerance real `patch` has)."""
    raw = arguments.get("path", "")
    target = _resolve_abs(raw)
    if target is None:
        return "ERROR: apply_patch requires an ABSOLUTE path."
    if _is_sensitive(target):
        return (
            f"REFUSED: {target} is inside a credential/system directory "
            "(Rule 2.6) — the agent never writes there."
        )
    refused = _refused_target("apply_patch", target)
    if refused:
        return refused
    from dourmouse import patch_apply

    result = patch_apply.apply_unified_diff(target, arguments.get("diff", ""))
    if not result.ok:
        return result.message
    out = result.message + _auto_commit_suffix(target, "patched")
    if result.diff:
        out += "\n\n" + result.diff
    return out


def _auto_commit_suffix(target: Path, action: str) -> str:
    """Aider-port git safety net (dourmouse/git_safety.py): every write/
    delete this agent makes to a path inside a real git repo gets its own
    atomic commit. Silent no-op (empty string) outside a repo — most
    device-wide writes are not into a versioned project, and that is fine.
    """
    try:
        rev = git_safety.auto_commit(target, action)
    except Exception:  # noqa: BLE001 - the safety net must never break the write it protects
        return ""
    if rev is None:
        return ""
    return f" [auto-committed as {rev} — undo_last_change to revert]"


#: Shell and tool start-up files in the home folder: anything written there runs
#: the next time a terminal, git or a package manager starts.
_STARTUP_FILES = frozenset({
    ".zshrc", ".zshenv", ".zprofile", ".zlogin", ".zlogout", ".bashrc", ".bash_profile", ".bash_login",
    ".profile", ".inputrc", ".gitconfig", ".gitattributes", ".npmrc", ".yarnrc", ".pypirc", ".netrc",
})
#: Folders whose contents run or are found on PATH without the owner starting them.
_STARTUP_DIRS = (
    "Library/LaunchAgents", "Library/LaunchDaemons", "Library/StartupItems", "Applications", "bin", ".local/bin", ".config/fish",
)
_SYSTEM_DIRS = ("/Library", "/Applications", "/System", "/usr", "/opt/homebrew", "/bin", "/sbin", "/private/etc", "/etc")


def _under_dir(path: Path, base: Path) -> bool:
    """Deny-side containment: the default macOS volume is case- and
    normalisation-insensitive, so compare folded real paths (P5-65)."""
    return is_under_folded(path, base)


def _is_order_guard_file(path: Path) -> bool:
    """W3R-1: the trading kill switch's state, its HMAC key and its lock (and the old workspace
    copy of the state). Compared by folded real path, so a case variant or a symlink still matches."""
    from dourmouse import order_guard

    return any(is_under_folded(path, p) for p in order_guard.protected_paths())


def _protected_target_reason(target: Path) -> str | None:
    """Why an UNGATED absolute-path write to ``target`` must be refused, or None.

    The owner decided (v13.2) that write_path, apply_patch and apply_search_replace
    stay ungated for coding, on the strength of the git safety net. That net does
    not cover a change that RUNS: finding #157 (review B) showed a model could
    plant a shell start-up file, a LaunchAgent, a git hook, Dourmouse's own code
    or its .env or the self-extension approval record and have it take effect
    later with no approval. Those places are refused here; a change to any of
    them needs the owner (or the approved self-extension flow)."""
    try:
        path = target.resolve()
        home = Path.home().resolve()
    except (OSError, RuntimeError):
        return "cannot be resolved"
    root = _PROJECT_ROOT.resolve()
    if any(_under_dir(path, root / d) for d in ("dourmouse", "ui", "electron", "scripts", "extension", ".venv")) or _under_dir(path, root / ".env"):
        return "is part of Dourmouse's own code or its secrets"
    # SEC2-6: tools started in Dourmouse's folder load files there (sitecustomize.py,
    # conftest.py, pyproject.toml, Makefile) and hidden folders (.github, .claude).
    path_parts, root_parts, home_parts = folded_parts(path), folded_parts(root), folded_parts(home)
    if path_parts[: len(root_parts)] == root_parts and len(path_parts) > len(root_parts):
        below = path_parts[len(root_parts):]
        if len(below) == 1:
            return "is a file in Dourmouse's own folder (tools started there load files like sitecustomize.py and conftest.py)"
        if below[0].startswith("."):
            return "is in a hidden folder of Dourmouse's own folder (.github, .claude and the like run or configure tools)"
    if _is_order_guard_file(path):
        return "is the trading guardrails' kill-switch state"
    if name_in(".git", path.parts):
        return "is inside a .git folder (hooks and config run when git runs)"
    from dourmouse.sandbox import is_agent_config_path

    if is_agent_config_path(path.parts):
        # SEC2-2, SEC2-4: Claude Code and Codex settings folders, CLAUDE.md, AGENTS.md,
        # .mcp.json and DOURMOUSE.md take effect later with no approval.
        return "is a file another program reads as settings or standing instructions (Claude Code, Codex, MCP, DOURMOUSE.md)"
    if folded_parts(path.parent) == folded_parts(home) and name_in(path.name, _STARTUP_FILES):
        return "is a shell or tool start-up file (it runs whenever a terminal or git starts)"
    if (path_parts[: len(home_parts)] == home_parts and len(path_parts) > len(home_parts)
            and path_parts[len(home_parts)].startswith(".") and not _in_workspace(path)):
        # SEC2-6: ~/.config/git/config, ~/.claude, ~/.codex, ~/.cursor/mcp.json, ~/.vimrc,
        # ~/.tmux.conf, ~/.oh-my-zsh: hidden settings other programs load or run.
        return "is a hidden settings file or folder in the home folder (other programs load or run it)"
    if any(_under_dir(path, home / d) for d in _STARTUP_DIRS) or any(_under_dir(path, Path(d)) for d in _SYSTEM_DIRS):
        return "is a start-up, application or system location"
    try:
        from dourmouse.config import user_config_dir, workspace_dir
        from dourmouse.sandbox import _PROTECTED_WORKSPACE_DIRS

        if _under_dir(path, Path(user_config_dir()).expanduser().resolve()):
            return "is Dourmouse's settings folder"
        ws = Path(workspace_dir()).resolve()
        if any(_under_dir(path, ws / d) for d in _PROTECTED_WORKSPACE_DIRS) or any(_under_dir(path, ws / f) for f in ("mcp_servers.json", "spotify_tokens.json")):
            return "is Dourmouse's own state, approvals or secrets"
    except Exception as exc:  # noqa: BLE001 -- the rest of the list still applies
        logging.getLogger(__name__).debug("workspace protections not evaluated: %s", exc)
    return None


def _in_workspace(path: Path) -> bool:
    try:
        from dourmouse.config import workspace_dir

        return _under_dir(path, Path(workspace_dir()))
    except Exception:  # noqa: BLE001 -- no workspace resolvable: not inside it
        return False


def _refused_target(tool: str, target: Path) -> str | None:
    reason = _protected_target_reason(target)
    if reason is None:
        return None
    return (
        f"REFUSED: {target} {reason}. {tool} does not change that without the owner: "
        "ask them to make the change, or use the approved self-extension flow for a new tool."
    )


def _write_path_tool(arguments: dict[str, Any]) -> str:
    raw = arguments.get("path", "")
    target = _resolve_abs(raw)
    if target is None:
        return "ERROR: write_path requires an ABSOLUTE path."
    if _is_sensitive(target):
        return (
            f"REFUSED: {target} is inside a credential/system directory "
            "(Rule 2.6) — the agent never writes there."
        )
    refused = _refused_target("write_path", target)
    if refused:
        return refused
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        content = arguments.get("content", "")
        target.write_text(content)
    except OSError as exc:
        return f"ERROR: could not write {target}: {exc}"
    result = f"WROTE {target} ({len(arguments.get('content', ''))} chars)"
    return result + _auto_commit_suffix(target, "wrote")


def _undo_last_change_tool(arguments: dict[str, Any]) -> str:
    """The real /undo for the git-safety net above: reverts the single most
    recent Dourmouse auto-commit in whichever repo ``path`` lives in
    (default: Dourmouse's own repo). Refuses if HEAD is not one of ours —
    see git_safety.undo_last for the exact safety invariant.
    """
    raw = arguments.get("path", "") or str(_PROJECT_ROOT)
    target = _resolve_abs(raw) or _PROJECT_ROOT
    root = git_safety.git_root(target)
    if root is None:
        return (
            f"UNDO REFUSED (reported honestly): {target} is not inside a "
            "git repository — there is nothing for undo_last_change to "
            "act on. Nothing was changed."
        )
    return git_safety.undo_last(root)


def _delete_path_tool(arguments: dict[str, Any]) -> str:
    # Engine enforces REQUIRES_CONFIRMATION BEFORE this handler runs.
    raw = arguments.get("path", "")
    target = _resolve_abs(raw)
    if target is None:
        return "ERROR: delete_path requires an ABSOLUTE path."
    if _is_sensitive(target):
        return (
            f"REFUSED: {target} is inside a credential/system directory "
            "(Rule 2.6) — the agent never deletes there."
        )
    if _is_order_guard_file(target):
        # Deleting it would forget a latched kill switch; the owner re-arms from a terminal instead.
        return (
            f"REFUSED: {target} is the trading guardrails' kill-switch state; no tool deletes it. "
            "The owner clears a tripped switch with `python -m dourmouse.order_guard rearm` in a terminal."
        )
    if not target.is_file():
        return f"ERROR: not a file (or missing): {target}"
    try:
        target.unlink()
    except OSError as exc:
        return f"ERROR: could not delete {target}: {exc}"
    return f"DELETED {target}" + _auto_commit_suffix(target, "deleted")


# --------------------------------------------------------------------------- #
# Terminal tools
# --------------------------------------------------------------------------- #

def _run_shell(command: str, cwd: str, timeout: int) -> str:
    # Only ever reached via run_privileged_command, which is
    # REQUIRES_CONFIRMATION and deliberately unsandboxed by design (see
    # this module's own top-of-file docstring) -- the real, gated
    # Bash-equivalent tool, not an unreviewed shell=True call site.
    proc = subprocess.run(  # noqa: S602
        command,
        shell=True,
        cwd=cwd,
        capture_output=True,
        text=True, encoding="utf-8", errors="replace",
        timeout=timeout,
    )
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    parts = [f"EXIT CODE: {proc.returncode}"]
    if out:
        truncated = out[-_OUTPUT_CAP:]
        parts.append("STDOUT:\n" + truncated + ("\n[output truncated]" if len(out) > _OUTPUT_CAP else ""))
    if err:
        parts.append("STDERR:\n" + err[:_OUTPUT_CAP])
    return "\n".join(parts)


def _allowed_cwd_roots() -> list[Path]:
    """Where a model-chosen working folder may be: the workspace, Dourmouse's own
    folder (readable, its code is write-protected by the sandbox), and the
    projects on the owner's bookshelf."""
    roots = [_PROJECT_ROOT.resolve()]
    try:
        from dourmouse.config import workspace_dir

        roots.append(Path(workspace_dir()).resolve())
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).debug("workspace not added to the run_command roots: %s", exc)
    roots.extend(_bookshelf_roots())
    return roots


def _bookshelf_roots() -> list[Path]:
    """The project folders on the owner's bookshelf."""
    try:
        from dourmouse.project_bookkeeper import _load_store, _public_view, _store_path

        return [Path(str(rec["path"])).expanduser().resolve()
                for rec in _public_view(_load_store(_store_path())).get("projects") or [] if rec.get("path")]
    except Exception as exc:  # noqa: BLE001 -- an unreadable bookshelf means no extra roots
        logging.getLogger(__name__).debug("bookshelf not read: %s", exc)
        return []


def _ungated_write_roots() -> list[Path]:
    """SEC2-6 (owner decision 2026-11-13): the folders write_path, apply_patch
    and apply_search_replace change without asking: the workspace (uploads
    included), the projects on the bookshelf, ~/Documents, ~/Downloads and
    ~/Desktop. Uploads live in <workspace>/uploads. Anywhere else asks the
    owner first (write_gate), and the refusals of _protected_target_reason
    apply inside these folders too."""
    home = Path.home()
    roots = [home / "Documents", home / "Downloads", home / "Desktop", *_bookshelf_roots()]
    try:
        from dourmouse.config import workspace_dir

        roots.append(Path(workspace_dir()))
    except Exception as exc:  # noqa: BLE001 -- the other folders still apply
        logging.getLogger(__name__).debug("workspace not added to the write roots: %s", exc)
    return roots


#: The tools whose writes write_gate judges (dispatch._argument_gate calls it).
UNGATED_WRITE_TOOLS = frozenset({"write_path", "apply_patch", "apply_search_replace"})


def write_gate(tool: str, arguments: dict[str, Any]) -> tuple[str, str] | None:
    """The hook for dispatch._argument_gate (SEC2-6): None when ``tool`` may
    write ``arguments["path"]`` without asking, ("confirm", prompt) when the
    path is outside the owner's own folders. A path the tool refuses outright
    (credentials, start-up files, Dourmouse's own folder, hidden settings) is
    left to the tool, which says why."""
    target = _resolve_abs(str(arguments.get("path") or ""))
    if target is None or _is_sensitive(target) or _protected_target_reason(target) is not None:
        return None
    if any(_under_dir(target, root) for root in _ungated_write_roots()):
        return None
    return ("confirm", f"Let {tool} change {target}? It is outside the folders Dourmouse changes without asking "
            "(the workspace, projects on your bookshelf, Documents, Downloads and Desktop).")


def _validated_cwd(raw: str) -> tuple[str | None, str]:
    """(cwd, "") when a model-chosen working folder is acceptable, else (None,
    reason). Finding #157: the sandbox lets the shell write in its working
    folder, so a model that could pick "~" or "/" picked where it may write."""
    try:
        target = Path(raw).expanduser()
        if not target.is_absolute():
            return None, "cwd must be an absolute path"
        target = target.resolve()
    except (OSError, RuntimeError):
        return None, "cwd could not be resolved"
    if not target.is_dir():
        return None, f"{target} is not a folder"
    if _is_sensitive(target):
        return None, f"{target} is a credential or system folder"
    if not any(target == root or root in target.parents for root in _allowed_cwd_roots()):
        return None, "run_command works inside the workspace, the Dourmouse folder or a project on the bookshelf"
    return str(target), ""


def _run_command_tool(arguments: dict[str, Any]) -> str:
    command = (arguments.get("command") or "").strip()
    if not command:
        return "ERROR: run_command requires a non-empty 'command'."
    blocked, reason = classify_command(command)
    if blocked:
        return (
            f"REFUSED by deterministic safety guard: {reason}. "
            "Run this through run_privileged_command for explicit human "
            "approval (it surfaces in the UI INTERVENTIONS column)."
        )
    try:
        timeout = min(int(arguments.get("timeout_seconds", 60)), 300)
    except (TypeError, ValueError):
        return "ERROR: timeout_seconds must be an integer."
    cwd = (arguments.get("cwd") or _DEFAULT_CWD).strip()
    if arguments.get("cwd"):
        checked, why = _validated_cwd(cwd)
        if checked is None:
            return f"REFUSED: {why}. Nothing was run."
        cwd = checked
    # Phase 1: the REAL safety boundary is the kernel-enforced sandbox (see
    # sandbox.py). The classifier above is now only a fast-path pre-filter.
    # run_sandboxed NEVER silently falls back to unsandboxed execution — on
    # a system without sandbox-exec it returns NOT CONFIGURED (Rule 2.2).
    result = run_sandboxed(command, cwd, timeout)
    hint = _command_not_found_hint(command, result)
    return result + hint if hint else result


#: Real, live-reproduced bug (production-testing sweep, 2026-09-12): this
#: Mac (and most modern installs) has no bare `python` on PATH, only
#: `python3` — the single most common first guess for "run this script"
#: hits `command not found`, and a coding turn was observed giving up on
#: tool use ENTIRELY after that one failure rather than retrying the
#: obvious fix, fabricating "output" it never produced instead. Teaching
#: the exact fix directly in the error text (the same "did you mean"
#: mentoring pattern already used for an unknown tool name elsewhere in
#: this codebase) is cheap and gives a real, immediate path forward — far
#: more reliable than hoping a model always remembers to try the
#: versioned name, or that it reaches for the purpose-built run_python
#: tool instead of a raw shell command in the first place.
_MISSING_PY_RE = re.compile(r"(?<![\w.])python(?![\w.\-])")
#: The shell's own "command not found" wording for the MISSING COMMAND
#: itself (sh: "python: not found", bash/zsh: "python: command not
#: found") — deliberately specific, not a bare "not found" anywhere in
#: output, which could just as easily be the script's OWN stdout/stderr
#: talking about a missing FILE and have nothing to do with the
#: interpreter being found or not.
_SHELL_CMD_NOT_FOUND_RE = re.compile(r"python:\s*(command\s+)?not\s+found", re.IGNORECASE)


def _command_not_found_hint(command: str, result: str) -> str:
    if "EXIT CODE: 127" not in result or not _SHELL_CMD_NOT_FOUND_RE.search(result):
        return ""
    if not _MISSING_PY_RE.search(command):
        return ""
    return (
        "\n\nHINT: this machine has no bare 'python' on PATH, only "
        "'python3' (confirm with run_command \"which python3\" if unsure). "
        "Retry this exact command with 'python3' instead of 'python', or "
        "use the dedicated run_python tool to run code directly without "
        "shelling out at all."
    )


def _run_privileged_command_tool(arguments: dict[str, Any]) -> str:
    # Engine enforces REQUIRES_CONFIRMATION BEFORE this handler runs. Once a
    # human approves in the UI, ANY command executes — that is the point of
    # the escape hatch. No re-classification here.
    command = (arguments.get("command") or "").strip()
    if not command:
        return "ERROR: run_privileged_command requires a 'command'."
    try:
        timeout = min(int(arguments.get("timeout_seconds", 120)), 300)
    except (TypeError, ValueError):
        return "ERROR: timeout_seconds must be an integer."
    cwd = (arguments.get("cwd") or _DEFAULT_CWD).strip()
    try:
        return _run_shell(command, cwd, timeout)
    except subprocess.TimeoutExpired:
        return f"ERROR: command timed out after {timeout}s."
    except OSError as exc:
        return f"ERROR: could not run command: {exc}"


# --------------------------------------------------------------------------- #
# System info / apps / clipboard
# --------------------------------------------------------------------------- #

def _system_info_tool(arguments: dict[str, Any]) -> str:
    info = [
        f"PLATFORM: {platform.platform()}",
        f"MACHINE: {platform.machine()}",
        f"PYTHON: {platform.python_version()} ({sys.executable})",
        f"CPUS: {os.cpu_count() or 'unknown'}",
        f"HOSTNAME: {platform.node()}",
    ]
    # Best-effort memory + disk (stdlib only; honest when unavailable).
    try:
        if sys.platform == "darwin":
            mem = subprocess.run(
                ["sysctl", "-n", "hw.memsize"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            ).stdout.strip()
            if mem.isdigit():
                info.append(f"MEMORY: {int(mem) / (1024 ** 3):.1f} GB")
        elif os.name == "nt":
            # os.sysconf is POSIX-only; use the GlobalMemoryStatusEx API.
            import ctypes

            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            m = _MEMORYSTATUSEX()
            m.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
                info.append(f"MEMORY: {m.ullTotalPhys / (1024 ** 3):.1f} GB")
        else:
            mem = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
            if mem > 0:
                info.append(f"MEMORY: {mem / (1024 ** 3):.1f} GB")
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        pass
    try:
        usage = shutil.disk_usage(Path.home())
        info.append(
            f"DISK /home: {usage.free / (1024 ** 3):.1f} GB free "
            f"of {usage.total / (1024 ** 3):.1f} GB"
        )
    except OSError:
        pass
    return "\n".join(info)


#: finding #157 R2B-09: open_path is not gated, and the macOS `open` command RUNS
#: an application bundle, an installer, a .command or .terminal file, and any
#: file with its execute bit set. So the tool refuses to hand those to `open`.
_OPEN_RUNS_CODE_EXTS = frozenset({
    ".app", ".command", ".tool", ".sh", ".zsh", ".bash", ".pkg", ".mpkg", ".dmg", ".workflow",
    ".scpt", ".scptd", ".applescript", ".action", ".terminal", ".jar", ".webloc", ".inetloc", ".fileloc",
})


def _opens_code_reason(target: Path) -> str | None:
    if target.suffix.lower() in _OPEN_RUNS_CODE_EXTS:
        return f"{target.name} is an application, installer or script, and opening it would run it."
    try:
        if target.is_file() and os.access(target, os.X_OK):
            return f"{target.name} is an executable file, and opening it would run it."
    except OSError:
        return None
    return None


def _open_path_tool(arguments: dict[str, Any]) -> str:
    raw = arguments.get("path", "")
    target = _resolve_abs(raw)
    if target is None:
        return "ERROR: open_path requires an ABSOLUTE path."
    if not target.exists():
        return f"ERROR: no such file or directory: {target}"
    why = _opens_code_reason(target)
    if why:
        return f"REFUSED: {why} Nothing was opened. If you mean to run it, open it yourself in Finder."
    try:
        if sys.platform == "darwin":
            subprocess.run(["open", str(target)], check=True, timeout=15)
            return f"OPENED: {target} (Finder/default app)"
        # Linux/other: xdg-open best effort.
        subprocess.run(["xdg-open", str(target)], check=True, timeout=15)
        return f"OPENED: {target}"
    except (subprocess.SubprocessError, OSError) as exc:
        return f"ERROR: could not open {target}: {exc}"


# 2026-09-14, real live-caught gap: "There's no 'Dourmouse preview' pane
# that can display a PDF inline — that's not a real surface in this
# app. The two real options are: open_path (opens the file in macOS
# Preview.app, a real visible window) or open_url" -- a second, separate
# OS window was the ONLY option. dourmouse/pdf_reader.py's real PDFium
# page-to-PNG renderer already existed (wired into ui/workspace.html's
# Vision OS PDF READER panel) -- this reuses that SAME real backend
# through a new sandboxed route (webui.py's /api/files/*,
# _sandboxed_preview_path — same open_path trust boundary: any absolute
# path this tool could already open outright via the real OS `open`),
# opened into the SAME embedded browser pane every open_browser_pane
# result already uses, via the same real HTTP-callback mechanism
# open_browser_pane's own tool uses (see general_roster.py's
# _open_browser_pane_tool for why that matters across a Claude CLI
# subprocess).
# 2026-09-23 (OS-1): extended with the audio/video formats a browser's own
# media element can genuinely decode, matching webui.py's
# _PREVIEWABLE_AUDIO_EXTS/_PREVIEWABLE_VIDEO_EXTS exactly. A container the
# browser cannot decode (.mkv, .avi, .flac, .wmv) is deliberately absent from
# both lists, so this tool refuses it honestly and points at open_path rather
# than opening a pane that shows nothing.
_PREVIEWABLE_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp"}
_PREVIEWABLE_AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".wav", ".oga", ".ogg", ".opus", ".weba"}
_PREVIEWABLE_VIDEO_EXTS = {".mp4", ".m4v", ".webm", ".ogv", ".mov"}
# OS-10 (finding #117): formats a browser cannot decode are converted by
# ffmpeg first (dourmouse/media_convert.py), so they preview too.
from dourmouse.media_convert import CONVERT_EXTS as _CONVERTIBLE_EXTS  # noqa: E402

_PREVIEWABLE_EXTS = (
    _PREVIEWABLE_IMAGE_EXTS | _PREVIEWABLE_AUDIO_EXTS | _PREVIEWABLE_VIDEO_EXTS | _CONVERTIBLE_EXTS | {".pdf"}
)


# Phase J: read-only text viewer. Plain text, markdown, tabular and structured
# data, and source code. Rendered server-side by webui.py's
# /api/files/text-view as an escaped, script-free HTML page, so no UI file
# needs to know about these types. The secret deny-list (_is_sensitive) is
# applied both here and again in the route, because the route is reachable
# with any path a caller can put in a URL.
_TEXT_PREVIEW_EXTS = frozenset({
    ".txt", ".text", ".md", ".markdown", ".rst", ".log",
    ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".xml", ".html", ".htm",
    ".py", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".css", ".scss", ".sh", ".zsh", ".bash",
    ".c", ".h", ".cc", ".cpp", ".hpp", ".java", ".kt", ".go", ".rs", ".rb", ".php", ".swift",
    ".sql", ".r", ".lua", ".pl", ".ipynb",
})
#: The viewer shows at most this many bytes of a file and says so when it cuts.
_TEXT_PREVIEW_MAX_BYTES = 512 * 1024


def _app_port() -> str:
    return os.environ.get("DOURMOUSE_UI_PORT", "8765").strip() or "8765"


def _open_file_preview_tool(arguments: dict[str, Any]) -> str:
    raw = arguments.get("path", "")
    target = _resolve_abs(raw)
    if target is None:
        return "ERROR: open_file_preview requires an ABSOLUTE path."
    if not target.is_file():
        return f"ERROR: no such file: {target}"
    ext = target.suffix.lower()
    is_text = ext in _TEXT_PREVIEW_EXTS
    if is_text and _is_sensitive(target):
        return (
            f"REFUSED: {target.name} is a credential or system file "
            f"(secret deny-list). It was not opened or read."
        )
    if ext not in _PREVIEWABLE_EXTS and not is_text:
        return (
            f"REFUSED: open_file_preview handles PDFs, images, audio/video "
            f"in browser-decodable formats ({', '.join(sorted(_PREVIEWABLE_EXTS))}), "
            f"and text, markdown, csv, json and source code "
            f"({', '.join(sorted(_TEXT_PREVIEW_EXTS))}), "
            f"got {ext!r}. Use open_path instead for this file: it opens in the "
            f"real default app (Preview.app, QuickTime, etc)."
        )
    import json as _json
    import urllib.error
    import urllib.parse
    import urllib.request

    port = _app_port()
    # ROOT-RELATIVE on purpose (2026-09-23): the pane resolves this against
    # the console's own origin, so it frames a same-origin document. The
    # absolute "http://127.0.0.1:<port>/..." this used to send was a different
    # origin from a console loaded as "localhost", which made embedding this
    # app's own preview page a real cross-origin embed and broke the pane's
    # back/forward buttons for previews. The API call below still needs a real
    # absolute URL, because this tool may be running in a separate subprocess
    # with no page context at all -- that is the whole reason it posts over
    # HTTP rather than touching the in-process singleton.
    if is_text:
        # Server-rendered, escaped, script-free page (webui.py text-view route).
        preview_url = "/api/files/text-view?path=" + urllib.parse.quote(str(target))
    else:
        preview_url = "/file_preview.html?src=files&path=" + urllib.parse.quote(str(target))
    api_url = f"http://127.0.0.1:{port}/api/browser-pane/open"
    body = _json.dumps({"url": preview_url}).encode("utf-8")
    req = urllib.request.Request(
        api_url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 - fixed localhost host
            resp.read()
    except (urllib.error.URLError, OSError) as exc:
        return f"ERROR: open_file_preview failed to reach the running app's own server: {exc}"
    if ext in _PREVIEWABLE_AUDIO_EXTS or ext in _PREVIEWABLE_VIDEO_EXTS:
        kind = "video" if ext in _PREVIEWABLE_VIDEO_EXTS else "audio"
        return (
            f"OPENED MEDIA PLAYER: {target} (a real {kind} player with native "
            f"controls and working seek, embedded in the app's own pane, not a "
            f"second OS window). Playback is the user's to start; this tool "
            f"opens the player, it does not press play."
        )
    if is_text:
        return (
            f"OPENED TEXT PREVIEW: {target} (read-only viewer in the app's own "
            f"pane; shows at most the first {_TEXT_PREVIEW_MAX_BYTES // 1024} KB "
            f"and says so when it cuts)."
        )
    return (
        f"OPENED FILE PREVIEW: {target} (visible to the user now, "
        f"embedded in the app's own pane — real, resizable/minimizable, "
        f"not a second OS window)."
    )


def _player_request(method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    """Call the running app's own player endpoints. Same HTTP-callback shape as
    open_file_preview, for the same reason: this may run in the MCP bridge
    subprocess, which has no access to the server's in-process state."""
    import json as _json
    import urllib.error
    import urllib.request

    url = f"http://127.0.0.1:{_app_port()}{path}"
    data = _json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 - fixed localhost host
            return resp.status, _json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, _json.loads(exc.read().decode("utf-8") or "{}")
        except (ValueError, OSError):
            return exc.code, {}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return 0, {"error": f"could not reach the running app's own server: {exc}"}


def _player_control(action: str, extra: dict[str, Any] | None = None) -> str:
    status, payload = _player_request("POST", "/api/player/control", {"action": action, **(extra or {})})
    if status == 0:
        return f"ERROR: player_{action} failed: {payload.get('error')}"
    if status >= 400 or not payload.get("ok"):
        return f"ERROR: player_{action}: {payload.get('error') or 'rejected by the app'}"
    return (
        f"NOT CONFIRMED: player_{action} was sent to the app as a player_control event "
        f"for {payload.get('path')}, but the embedded player has no acknowledgement "
        f"channel, so whether it took effect is unknown. {payload.get('note', '')}".strip()
    )


def _player_play_tool(arguments: dict[str, Any]) -> str:
    return _player_control("play")


def _player_pause_tool(arguments: dict[str, Any]) -> str:
    return _player_control("pause")


def _player_seek_tool(arguments: dict[str, Any]) -> str:
    try:
        seconds = float(arguments.get("seconds"))  # type: ignore[arg-type]  # None raises TypeError, handled below
    except (TypeError, ValueError):
        return "ERROR: player_seek requires a numeric 'seconds' (position from the start)."
    if seconds < 0 or seconds != seconds:
        return "ERROR: player_seek requires 'seconds' to be zero or more."
    return _player_control("seek", {"seconds": seconds})


def _player_now_playing_tool(arguments: dict[str, Any]) -> str:
    status, payload = _player_request("GET", "/api/player/now")
    if status == 0:
        return f"ERROR: player_now_playing failed: {payload.get('error')}"
    if not payload.get("path"):
        return "NOTHING OPENED: no audio or video has been opened in the embedded player this session."
    return (
        f"LAST OPENED IN THE PLAYER: {payload['path']} ({payload.get('kind')}). "
        f"Whether it is playing now, paused, or at what position is NOT known: the "
        f"embedded player does not report its state back to the server."
    )


def _clipboard_get_tool(arguments: dict[str, Any]) -> str:
    if sys.platform != "darwin":
        return "NOT CONFIGURED: clipboard read uses macOS pbpaste (this is not macOS)."
    try:
        proc = subprocess.run(
            ["pbpaste"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10
        )
    except (subprocess.SubprocessError, OSError) as exc:
        return f"ERROR: could not read clipboard: {exc}"
    text = proc.stdout
    return "CLIPBOARD CONTENT:\n" + (text[:_OUTPUT_CAP] if text else "(empty)")


def _clipboard_set_tool(arguments: dict[str, Any]) -> str:
    if sys.platform != "darwin":
        return "NOT CONFIGURED: clipboard write uses macOS pbcopy (this is not macOS)."
    try:
        proc = subprocess.run(
            ["pbcopy"], input=arguments.get("content", ""), text=True, encoding="utf-8", errors="replace", timeout=10
        )
    except (subprocess.SubprocessError, OSError) as exc:
        return f"ERROR: could not write clipboard: {exc}"
    if proc.returncode != 0:
        return f"ERROR: pbcopy exited {proc.returncode}"
    return "CLIPBOARD SET OK."


def _uploads_root() -> Path:
    """The HUD uploads sandbox (<workspace>/uploads), created on demand."""
    import os

    raw = os.environ.get("DOURMOUSE_WORKSPACE")
    root = Path(raw).expanduser() if raw else _PROJECT_ROOT / "workspace"
    up = root / "uploads"
    up.mkdir(parents=True, exist_ok=True)
    return up


def _check_connections_tool(arguments: dict[str, Any]) -> str:
    """v5.3: deterministic per-account connection status (read-only)."""
    from dourmouse.connections import format_connections

    return format_connections()


def _extract_pdf_tool(arguments: dict[str, Any]) -> str:
    """v5.x: extract text from a PDF by absolute path."""
    from dourmouse.extract import extract_pdf_text

    path = (arguments.get("path") or "").strip()
    if not path:
        return "ERROR: extract_pdf requires an absolute 'path'."
    try:
        return extract_pdf_text(path)
    except RuntimeError as exc:
        return f"EXTRACT PDF (reported honestly): {exc}"
    except Exception as exc:  # noqa: BLE001 - readable failure
        return f"EXTRACT PDF FAILED: {type(exc).__name__}: {exc}"


def _extract_receipt_tool(arguments: dict[str, Any]) -> str:
    """v5.x: parse a receipt/invoice PDF into structured fields."""
    from dourmouse.extract import extract_receipt

    path = (arguments.get("path") or "").strip()
    if not path:
        return "ERROR: extract_receipt requires an absolute 'path'."
    try:
        return extract_receipt(path)
    except RuntimeError as exc:
        return f"EXTRACT RECEIPT (reported honestly): {exc}"
    except Exception as exc:  # noqa: BLE001 - readable failure
        return f"EXTRACT RECEIPT FAILED: {type(exc).__name__}: {exc}"


def _read_upload_tool(arguments: dict[str, Any]) -> str:
    """v5.0: read a file the user uploaded through the HUD (/uploads/<name>).

    The uploads sandbox is the only allowed root — a name that escapes it is
    refused, never silently resolved elsewhere (Rule 2.6). Returns the file's
    text (or a binary/oversize hint) for the model to use.
    """
    name = (arguments.get("name") or "").strip()
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        return "ERROR: read_upload needs a plain filename (no paths), e.g. report.pdf."
    target = (_uploads_root() / name).resolve()
    try:
        target.relative_to(_uploads_root().resolve())
    except ValueError:
        return f"REFUSED: {name!r} escapes the uploads sandbox."
    if not target.is_file():
        return f"ERROR: no such upload: {name} (upload it in the HUD first)."
    try:
        size = target.stat().st_size
        if size > 200_000:
            data = target.read_bytes()[:200_000]
            note = f"\n[NOTE: file is {size} bytes; showing first 200k of binary data]"
        else:
            data = target.read_bytes()
            note = ""
        text = data.decode("utf-8", errors="replace")
        if not text.strip() or "\x00" in text[:512]:
            return (
                f"UPLOAD {name} ({size} bytes): binary file — not readable as "
                f"text. Use write_path/run_command to process it if needed."
            )
        return f"UPLOAD {name} ({size} bytes):\n" + text[:200_000] + note
    except OSError as exc:
        return f"ERROR: could not read upload {name}: {exc}"


# --------------------------------------------------------------------------- #
# Subagent builder
# --------------------------------------------------------------------------- #

def build_system_subagent() -> Subagent:
    """The laptop-wide access subagent (Claude-Cowork-style scope)."""
    return Subagent(
        name="system",
        domain="General",
        description=(
            "Full laptop access: read/write/list/delete files anywhere, run "
            "shell commands (dangerous ones require confirmation), open "
            "files/apps, read clipboard, report system info."
        ),
        tools=(
            ToolSpec(
                name="read_path",
                description=(
                    "Read a text file on this Mac by ABSOLUTE path, e.g. "
                    "read_path(path='/Users/you/Documents/<file>'). Use it to get what is INSIDE a "
                    "file. It does not show the file to the owner: for that use open_file_preview "
                    "(PDF, image, audio, video, text) or open_path (the file's normal app). It does "
                    "not extract PDF text (use extract_pdf). Refused inside credential and system "
                    "folders."
                ),
                parameters={
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
                handler=_read_path_tool,
            ),
            ToolSpec(
                name="read_upload",
                description=(
                    "Read a file the user uploaded in the HUD, by its plain "
                    "filename only (no paths). Only reads the uploads "
                    "sandbox."
                ),
                parameters={
                    "type": "object",
                    "properties": {"name": {"type": "string"}},
                    "required": ["name"],
                },
                handler=_read_upload_tool,
            ),
            ToolSpec(
                name="extract_pdf",
                description=(
                    "Extract the words from a PDF document by absolute path (receipts, invoices, "
                    "reports); read_path does not do this. To SHOW a PDF to the owner use "
                    "open_file_preview. Needs the optional pypdf extra installed; otherwise reports "
                    "NOT CONFIGURED honestly."
                ),
                parameters={
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
                handler=_extract_pdf_tool,
            ),
            ToolSpec(
                name="extract_receipt",
                description=(
                    "Parse a receipt/invoice PDF into structured fields "
                    "(vendor, date, total, line items). Best-effort regex; "
                    "reports fields it could NOT parse, never estimates them."
                ),
                parameters={
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
                handler=_extract_receipt_tool,
            ),
            ToolSpec(
                name="list_path",
                description=(
                    "List the entries of a directory by absolute path (folders end in /), e.g. "
                    "list_path(path='/Users/you/Documents'). Use it to see what is in a folder. To "
                    "find files that mention a word use run_command with grep -rl; to read one file "
                    "use read_path."
                ),
                parameters={
                    "type": "object",
                    "properties": {"path": {"type": "string", "default": "."}},
                },
                handler=_list_path_tool,
            ),
            ToolSpec(
                name="repo_map",
                description=(
                    "Real tree-sitter structural map of a codebase directory, e.g. "
                    "repo_map(path='/Users/you/project'): every class/function/method's exact "
                    "signature, never bodies (python/js/ts/tsx/go/rust/java/ruby). Use this BEFORE "
                    "editing an unfamiliar project instead of reading every file; it is the "
                    "token-efficient way to see what exists and where. For one file's text use "
                    "read_path."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "default": "."},
                        "max_files": {"type": "integer", "default": 400},
                        "max_total_chars": {"type": "integer", "default": 12000},
                    },
                },
                handler=_repo_map_tool,
            ),
            # v13.2: ungated on explicit user request. This was gated
            # because an overwrite was silent and permanent; that changed
            # with the Aider-style git safety net (git_safety.auto_commit,
            # wired into _write_path_tool's own result string below) —
            # every write to a real git repo auto-commits BEFORE this tool
            # existed to gate anything, so an unwanted overwrite is now a
            # real `undo_last_change` (git revert) away, not gone forever.
            # Outside a git repo (no safety net) this is still exactly as
            # reversible as it always was without the confirmation click.
            ToolSpec(
                name="write_path",
                description=(
                    "Write (create or overwrite) a text file by absolute path, e.g. "
                    "write_path(path='/Users/you/Documents/<file>', content='...'). To change part "
                    "of an existing file use apply_search_replace instead of rewriting all of it. "
                    "Refused inside credential/system dirs (~/.ssh, /etc, ...). Auto-commits if the "
                    "path is inside a git repo; undo_last_change reverts it."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "content": {"type": "string"},
                    },
                    "required": ["path", "content"],
                },
                handler=_write_path_tool,
            ),
            # v13.1 (Aider port part 3/4): a targeted edit to an EXISTING
            # file, unlike write_path's silent full overwrite — both show
            # exactly what changed (same rationale as dev_coding's own
            # edit_file being ungated: a real diff IS the safety, no
            # separate confirmation needed), and both refuse BEFORE
            # writing anything if the result would not parse.
            ToolSpec(
                name="apply_search_replace",
                description=(
                    "Apply one or more SEARCH/REPLACE blocks to an EXISTING file by absolute path, "
                    "atomically: all blocks must match exactly once or NONE are applied. Refuses "
                    "up-front (nothing written) if the result would leave the file with a syntax "
                    "error. Format: '<<<<<<< SEARCH\\n<exact current "
                    "text>\\n=======\\n<replacement>\\n>>>>>>> REPLACE', one or more blocks back to "
                    "back. Prefer this over write_path for editing an existing file, and over "
                    "edit_file for a file at an absolute path."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "patch": {"type": "string"},
                    },
                    "required": ["path", "patch"],
                },
                handler=_apply_search_replace_tool,
            ),
            ToolSpec(
                name="apply_patch",
                description=(
                    "Apply a unified diff ('@@ -a,b +c,d @@' hunks) to an "
                    "EXISTING file by absolute path, atomically — every "
                    "hunk's context must match somewhere in the file (a "
                    "stale line number is tolerated as long as the context "
                    "still matches) or NONE are applied. Refuses up-front "
                    "if the result would leave the file with a syntax "
                    "error. Prefer apply_search_replace for a hand-written "
                    "small edit; use this when you already have a real "
                    "unified diff."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "diff": {"type": "string"},
                    },
                    "required": ["path", "diff"],
                },
                handler=_apply_patch_tool,
            ),
            ToolSpec(
                name="delete_path",
                description=(
                    "Delete ONE file anywhere by absolute path. REQUIRES "
                    "per-item human confirmation; refused in system dirs."
                ),
                parameters={
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
                handler=_delete_path_tool,
                permission=Permission.REQUIRES_CONFIRMATION,
                confirm_prompt=lambda a: f"Permanently delete {a.get('path')!r}?",
            ),
            ToolSpec(
                name="undo_last_change",
                description=(
                    "Aider-style /undo: reverts the SINGLE most recent "
                    "Dourmouse auto-commit (see write_path/delete_path's "
                    "'[auto-committed as ...]' suffix) in the git repo "
                    "containing 'path'. Refuses honestly if HEAD is not a "
                    "Dourmouse commit — never touches a human's own commit. "
                    "A real git revert (new commit undoing the change), "
                    "never a destructive reset."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "default": str(_PROJECT_ROOT),
                            "description": "Any path inside the repo to undo in.",
                        }
                    },
                },
                handler=_undo_last_change_tool,
                permission=Permission.REQUIRES_CONFIRMATION,
                confirm_prompt=lambda a: (
                    f"Undo the last Dourmouse change in the repo containing "
                    f"{a.get('path') or str(_PROJECT_ROOT)!r}?"
                ),
            ),
            ToolSpec(
                name="run_command",
                description=(
                    "Run a shell command on the laptop (default cwd: the dispatch app root), e.g. "
                    "run_command(command='uname -a'). Use it for questions no dedicated tool covers "
                    "(uname, grep -r, git status); prefer system_info for memory and disk, "
                    "list_path to list a folder, read_path to read a file. A deterministic guard "
                    "REFUSES destructive/irreversible commands (sudo, rm, git push, global "
                    "installs, curl|sh, ...); use run_privileged_command for those."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "command": {"type": "string"},
                        "cwd": {"type": "string", "default": _DEFAULT_CWD},
                        "timeout_seconds": {"type": "integer", "default": 60},
                    },
                    "required": ["command"],
                },
                handler=_run_command_tool,
            ),
            ToolSpec(
                name="run_privileged_command",
                description=(
                    "Run ANY shell command after explicit human approval "
                    "(surfaces in the UI INTERVENTIONS column). Use when "
                    "run_command refuses a command the user genuinely wants."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "command": {"type": "string"},
                        "cwd": {"type": "string", "default": _DEFAULT_CWD},
                        "timeout_seconds": {"type": "integer", "default": 120},
                    },
                    "required": ["command"],
                },
                handler=_run_privileged_command_tool,
                permission=Permission.REQUIRES_CONFIRMATION,
                confirm_prompt=lambda a: f"Run shell command: {a.get('command')!r}?",
            ),
            ToolSpec(
                name="system_info",
                description=(
                    'Report real OS/hardware info: platform, CPU, memory, disk. Use for "how much '
                    'memory or disk space does this computer have". For running programs use '
                    "list_running_apps; for anything else about the machine use run_command."
                ),
                parameters={"type": "object", "properties": {}},
                handler=_system_info_tool,
            ),
            ToolSpec(
                name="open_path",
                description=(
                    "Open a file or folder in Finder or its default app (macOS), in a separate OS "
                    "window. Use it when the owner wants the real app (Preview, QuickTime, Finder) "
                    "or the file type is not one open_file_preview can show. To show a PDF, image, "
                    "audio, video or text file inside this app use open_file_preview; to read what "
                    "is in a file yourself use read_path. It will not open a program, which would "
                    "run it."
                ),
                parameters={
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
                handler=_open_path_tool,
            ),
            ToolSpec(
                name="open_file_preview",
                description=(
                    "Open a real PDF, image, audio file or video file INLINE in the app's own "
                    "embedded pane: a real, resizable/minimizable panel, NOT a second OS window "
                    "like open_path's Preview.app or QuickTime. A PDF gets a real rendered "
                    "page-by-page view (prev/next), not just extracted text. Audio and video get a "
                    "real player with native controls and working seek; this opens the player, it "
                    "does not press play (player_play asks it to). Handles pdf, png, jpg, jpeg, "
                    "gif, webp, svg, bmp, mp3, m4a, aac, wav, oga, ogg, opus, weba, mp4, m4v, webm, "
                    "ogv, mov, plus a read-only viewer for plain text formats (first 512 KB, never "
                    "credential files). Prefer this over open_path whenever the user wants to LOOK "
                    "AT or LISTEN TO a file without leaving the app; use open_path for any other "
                    "file type, or when the user explicitly wants the real default app. It only "
                    "shows the file: to read its contents yourself use read_path or extract_pdf. "
                    "Example: open_file_preview(path='/Users/you/report.pdf')."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "absolute path to the file to preview",
                        }
                    },
                    "required": ["path"],
                },
                handler=_open_file_preview_tool,
            ),
            ToolSpec(
                name="player_play",
                description=(
                    "Ask the app's embedded media player to play the file most recently opened with "
                    "open_file_preview (a local audio or video file). Sends a player_control event; "
                    "the player does not confirm back, so the result is NOT CONFIRMED rather than a "
                    "claim that it played. For a video on a web page (YouTube included) use "
                    "browser_media; for Spotify use spotify_playback_control."
                ),
                parameters={"type": "object", "properties": {}},
                handler=_player_play_tool,
            ),
            ToolSpec(
                name="player_pause",
                description=(
                    "Ask the embedded media player to pause the file opened with open_file_preview. "
                    "Same delivery limits as player_play (NOT CONFIRMED). For a video on a web page "
                    "use browser_media; for Spotify use spotify_playback_control."
                ),
                parameters={"type": "object", "properties": {}},
                handler=_player_pause_tool,
            ),
            ToolSpec(
                name="player_seek",
                description=(
                    "Ask the embedded media player to jump to a position in the file opened with "
                    "open_file_preview, in seconds from the start (1:30 is 90). Example: "
                    "player_seek(seconds=90). Same delivery limits as player_play (NOT CONFIRMED). "
                    "For a video on a web page use browser_media with seek."
                ),
                parameters={
                    "type": "object",
                    "properties": {"seconds": {"type": "number", "description": "position in seconds, zero or more"}},
                    "required": ["seconds"],
                },
                handler=_player_seek_tool,
            ),
            ToolSpec(
                name="player_now_playing",
                description=(
                    "Report which audio or video file was most recently opened in the app's "
                    "embedded player (the local files shown with open_file_preview). Honest limit: "
                    "it reports the last file opened, not live play state or position. It does not "
                    "know Spotify (use spotify_now_playing) or a video on a web page (use "
                    "browser_media with action status, which reads live state)."
                ),
                parameters={"type": "object", "properties": {}},
                handler=_player_now_playing_tool,
            ),
            ToolSpec(
                name="clipboard_get",
                description=(
                    'Read the current clipboard text (macOS). Use for "what is on my clipboard".'
                ),
                parameters={"type": "object", "properties": {}},
                handler=_clipboard_get_tool,
            ),
            ToolSpec(
                name="clipboard_set",
                description="Replace the clipboard with the given text (macOS).",
                parameters={
                    "type": "object",
                    "properties": {"content": {"type": "string"}},
                    "required": ["content"],
                },
                handler=_clipboard_set_tool,
            ),
            ToolSpec(
                name="check_connections",
                description=(
                    "Report which external accounts/services Dourmouse can "
                    "reach right now: ollama, nvidia, claude (Claude Code "
                    "CLI), codex (Codex CLI + login), gmail, freebuff "
                    "app/API, slack, alpaca, atlas repo. Read-only and "
                    "honest — a missing credential is reported as not "
                    "configured, never assumed."
                ),
                parameters={"type": "object", "properties": {}},
                handler=_check_connections_tool,
            ),
        ),
    )
