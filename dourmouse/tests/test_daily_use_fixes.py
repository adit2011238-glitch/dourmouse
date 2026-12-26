"""Daily-use bug fixes from the 2026-12-06 workday test (BUGS.md). One class per bug group."""

from __future__ import annotations

from dourmouse.tests.test_os_core import run

_IMPORTS = (
    "import { createChat } from 'core/chat.js';\n"
    "import { createApprovals } from 'core/approvals.js';\n"
    "import { createScope } from 'core/scope.js';"
)


class TestApprovalOnTheTabThatAskedB024B038:
    def test_a_quick_ask_approval_names_the_quick_tab(self, tmp_path):
        out = run(tmp_path, """
const posts = [];
const api = { post: async (p, b) => { posts.push(b); return { ok: true }; },
  stream: async (path, body, onEvent) => { onEvent({ type: 'confirmation_requested', id: 'c9', prompt: 'Send your Memory?' }); await new Promise((r) => setTimeout(r, 30)); } };
const scope = createScope({ storage: null });
const approvals = createApprovals({ api, scope });
const chat = createChat({ api, scope, approvals, threadScreens: [], storage: null });
const th = chat.thread('HOME');
const run = th.send('what is in my memory', { tabId: 'quick:abc' });
await new Promise((r) => setTimeout(r, 10));
await approvals.decide('c9', true);
R.posts = posts; R.pageTab = scope.tabId();
await run;
""", _IMPORTS)
        assert out["posts"][0]["tab_id"] == "quick:abc"
        assert out["posts"][0]["tab_id"] != out["pageTab"]


# --------------------------------------------------------------------------- #
# B-040: the goal verifier sees the whole tool output, not 300 characters
# B-020, B-035: a short network failure is retried after a pause, not fatal
# --------------------------------------------------------------------------- #

from dourmouse import goal_runtime  # noqa: E402
from dourmouse.goals import GoalStore  # noqa: E402
from dourmouse.tests import test_goal_runtime as tgr  # noqa: E402


class TestVerifierSeesTheWholeOutputB040:
    def test_a_long_news_result_reaches_the_verifier_whole(self, monkeypatch):
        headlines = "\n".join(f"{i}. Headline number {i} about the markets, filler " + "x" * 120 for i in range(1, 11))
        assert len(headlines) > 1000
        tgr._install_fake(monkeypatch, {"get news": {
            "final_text": "ten headlines",
            "events": [
                {"type": "tool_use", "name": "news", "raw_arguments": {}},
                {"type": "tool_result", "name": "news", "text": headlines},
            ],
        }})
        store = GoalStore(None)
        goal = store.create_goal("News")
        store.create_task(goal["id"], "get news")
        store.update_goal_status(goal["id"], "EXECUTING")
        tgr._runtime(store).tick()
        prompt = [c for c in tgr._FakeSession.calls if c[0].startswith(tgr._VERIFIER_PROMPT_MARKER)][0][0]
        assert "Headline number 10 about the markets" in prompt
        assert "[CUT" not in prompt

    def test_a_result_past_the_limit_is_cut_with_a_note_the_verifier_can_read(self):
        text = "a" * (goal_runtime._EVIDENCE_PER_RESULT + 500)
        out = goal_runtime._evidence_text(text)
        assert out.endswith("not shown here]") and "[CUT: 500 more characters" in out


class TestTransientFailuresAreRetriedB020B035:
    def test_connection_refused_waits_and_does_not_burn_every_attempt_at_once(self, monkeypatch):
        tgr._install_fake(monkeypatch, {"read paper": {"raises": "ConnectionRefusedError: [Errno 61] Connection refused"}})
        store = GoalStore(None)
        goal = store.create_goal("Research")
        task = store.create_task(goal["id"], "read paper", max_attempts=3)
        store.update_goal_status(goal["id"], "EXECUTING")
        runtime = tgr._runtime(store)
        for _ in range(5):
            runtime.tick()
        assert store.get_task(task["id"])["status"] == "RETRYING"
        assert store.get_task(task["id"])["attempt_count"] == 1, "the pause held the retries back"
        assert store.get_goal(goal["id"])["status"] == "EXECUTING"

    def test_a_blip_that_clears_lets_the_goal_finish(self, monkeypatch):
        monkeypatch.setattr(goal_runtime, "_TRANSIENT_BACKOFF_SECONDS", (0.0,))
        n = {"calls": 0}

        def flaky():
            n["calls"] += 1
            return {"raises": "RemoteDisconnected: Remote end closed connection without response"} if n["calls"] < 3 else {"final_text": "ok"}

        tgr._install_fake(monkeypatch, {"flaky": flaky})
        store = GoalStore(None)
        goal = store.create_goal("Blip")
        store.create_task(goal["id"], "flaky", max_attempts=3)
        store.update_goal_status(goal["id"], "EXECUTING")
        runtime = tgr._runtime(store)
        for _ in range(4):
            runtime.tick()
        assert store.get_goal(goal["id"])["status"] == "COMPLETED"

    def test_a_network_failure_gets_extra_attempts_then_still_ends(self, monkeypatch):
        monkeypatch.setattr(goal_runtime, "_TRANSIENT_BACKOFF_SECONDS", (0.0,))
        tgr._install_fake(monkeypatch, {"down": {"raises": "timed out"}})
        store = GoalStore(None)
        goal = store.create_goal("Down")
        task = store.create_task(goal["id"], "down", max_attempts=2)
        store.update_goal_status(goal["id"], "EXECUTING")
        runtime = tgr._runtime(store)
        for _ in range(12):
            runtime.tick()
        assert store.get_task(task["id"])["attempt_count"] == 2 + goal_runtime._TRANSIENT_EXTRA_ATTEMPTS
        assert store.get_goal(goal["id"])["status"] == "BLOCKED"

    def test_a_permanent_failure_is_not_given_extra_attempts(self, monkeypatch):
        tgr._install_fake(monkeypatch, {"gone": {"raises": "HTTP Error 404: Not Found"}})
        store = GoalStore(None)
        goal = store.create_goal("Gone")
        task = store.create_task(goal["id"], "gone", max_attempts=2)
        store.update_goal_status(goal["id"], "EXECUTING")
        runtime = tgr._runtime(store)
        for _ in range(6):
            runtime.tick()
        assert store.get_task(task["id"])["attempt_count"] == 2
        assert store.get_goal(goal["id"])["status"] == "BLOCKED"


# --------------------------------------------------------------------------- #
# B-001, B-015: a refused backend falls back to Claude CLI, then Gemini
# --------------------------------------------------------------------------- #

import io  # noqa: E402
import urllib.error  # noqa: E402

import pytest  # noqa: E402

from dourmouse import dispatch  # noqa: E402


def _http_402() -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://ollama.com/api/chat", 402, "Payment Required", {}, io.BytesIO(b"{}"))


class _Refusing:
    def __init__(self, exc):
        self.calls = 0
        outer = self

        class _C:
            def create(self, **kw):
                outer.calls += 1
                raise exc

        self.chat = type("_Chat", (), {"completions": _C()})()


class _Answering:
    def __init__(self, text):
        self.calls = []
        outer = self

        class _C:
            def create(self, **kw):
                outer.calls.append(kw)
                msg = dispatch._OllamaMessage(text, None)
                return dispatch._OllamaResponse(msg)

        self.chat = type("_Chat", (), {"completions": _C()})()


def _call(client, **extra):
    dispatch.reset_backend_health()
    return dispatch._call_with_retry_inner_impl(
        client, model="gpt-oss:20b", messages=[{"role": "user", "content": "hi"}], tools=[], config=None, **extra
    )


class TestBackendFallbackB001B015:
    def test_a_402_is_recognised_as_a_refusal_not_a_blip(self):
        assert dispatch._backend_unavailable(_http_402())
        assert dispatch._backend_unavailable(RuntimeError("HTTPError 402: Payment Required"))
        assert not dispatch._backend_unavailable(RuntimeError("boom"))
        assert not dispatch._is_transient_error(_http_402())

    def test_claude_answers_when_ollama_says_402(self, monkeypatch):
        claude = _Answering("from claude")
        monkeypatch.delenv("DOURMOUSE_FALLBACK_DISABLED", raising=False)
        monkeypatch.setenv("DOURMOUSE_ORCHESTRATOR_MODE", "split")
        monkeypatch.setattr("dourmouse.code_backends.claude_cli_signed_in", lambda **k: True)
        monkeypatch.setattr(dispatch, "_new_claude_fallback_client", lambda: claude)
        calls = []
        out = _call(_Refusing(_http_402()), call_log=calls)
        assert out.choices[0].message.content == "from claude"
        assert out.choices[0].message.dourmouse_backend_fallback["backend"] == "Claude CLI"
        assert calls[-1]["attempt"] == "backend_fallback" and "402" in calls[-1]["reason"]

    def test_gemini_answers_when_claude_mode_is_off(self, monkeypatch):
        gemini = _Answering("from gemini")
        monkeypatch.delenv("DOURMOUSE_FALLBACK_DISABLED", raising=False)
        monkeypatch.setenv("DOURMOUSE_ORCHESTRATOR_MODE", "off")  # Claude mode off: Claude is never used
        monkeypatch.setattr("dourmouse.gemini_backend.gemini_configured", lambda: True)
        monkeypatch.setattr(dispatch, "_new_gemini_fallback_client", lambda: gemini)
        out = _call(_Refusing(_http_402()))
        assert out.choices[0].message.content == "from gemini"
        assert out.choices[0].message.dourmouse_backend_fallback["backend"] == "Gemini"

    def test_a_plain_sentence_is_raised_when_nothing_else_is_available(self, monkeypatch):
        monkeypatch.delenv("DOURMOUSE_FALLBACK_DISABLED", raising=False)
        monkeypatch.setenv("DOURMOUSE_ORCHESTRATOR_MODE", "off")
        monkeypatch.setattr("dourmouse.gemini_backend.gemini_configured", lambda: False)
        with pytest.raises(dispatch.BackendUnavailableError) as err:
            _call(_Refusing(_http_402()))
        assert "no credit" in str(err.value) and "HTTP Error" not in str(err.value) and "402" not in str(err.value)

    def test_a_failed_claude_falls_through_to_gemini(self, monkeypatch):
        failing = _Answering("CLAUDE ORCHESTRATOR (reported honestly): not signed in")
        gemini = _Answering("from gemini")
        monkeypatch.delenv("DOURMOUSE_FALLBACK_DISABLED", raising=False)
        monkeypatch.setenv("DOURMOUSE_ORCHESTRATOR_MODE", "split")
        monkeypatch.setattr("dourmouse.code_backends.claude_cli_signed_in", lambda **k: True)
        monkeypatch.setattr(dispatch, "_new_claude_fallback_client", lambda: failing)
        monkeypatch.setattr("dourmouse.gemini_backend.gemini_configured", lambda: True)
        monkeypatch.setattr(dispatch, "_new_gemini_fallback_client", lambda: gemini)
        out = _call(_Refusing(_http_402()))
        assert out.choices[0].message.content == "from gemini"

    def test_the_test_suite_switch_turns_the_fallback_off(self, monkeypatch):
        monkeypatch.setenv("DOURMOUSE_FALLBACK_DISABLED", "1")
        assert dispatch._fallback_backends(object()) == []


# --------------------------------------------------------------------------- #
# B-039: a window that cannot draw the proxied page says so
# --------------------------------------------------------------------------- #

from pathlib import Path  # noqa: E402

from dourmouse import browser_pane  # noqa: E402

_BROWSER_JS = Path(__file__).resolve().parents[2] / "ui" / "assets" / "os" / "screens" / "browser" / "index.js"


class TestBlankProxiedPageIsExplainedB039:
    def test_every_proxied_page_carries_the_load_ping(self):
        url = browser_pane.load_ping_url("http://127.0.0.1:8797", "https://a.test/x?y=1")
        out = browser_pane.add_load_ping(b"<html><body>hi</body></html>", url)
        assert out.startswith(b"<html>") and b"new Image().src=" in out
        assert b"/api/browser-pane/ping?url=https%3A%2F%2Fa.test%2Fx%3Fy%3D1" in out

    def test_a_refusal_page_carries_it_too(self):
        page = browser_pane._honest_proxy_error_page("http://10.0.0.1/", "private address")
        assert b"browser-pane/ping" in browser_pane.add_load_ping(page, browser_pane.load_ping_url("http://h:1", "http://10.0.0.1/"))

    def test_the_screen_waits_for_the_ping_event_and_explains_a_missing_one(self):
        src = _BROWSER_JS.read_text(encoding="utf-8")
        assert "ctx.events.on('browser_proxy_loaded', onFramePing)" in src and "explainBlankFrame" in src
        assert "window.addEventListener" not in src

    def test_the_note_route_reports_the_servers_reason_and_refuses_non_http(self, monkeypatch):
        from dourmouse.os_api import Request
        from dourmouse.os_api import browser as os_browser

        monkeypatch.setattr(
            browser_pane, "fetch_and_rewrite_for_proxy",
            lambda url: {"ok": False, "reason": "private address", "body": b""},
        )
        status, body = os_browser.proxy_note(Request(server=None, body={"url": "http://10.0.0.1/"}))
        assert status == 200 and body == {"ok": False, "reason": "private address"}
        status, body = os_browser.proxy_note(Request(server=None, body={"url": "file:///etc/passwd"}))
        assert body["ok"] is False and "http" in body["reason"]


# --------------------------------------------------------------------------- #
# B-036: no "Set the native shell to os?" card
# --------------------------------------------------------------------------- #

_SETTINGS_JS = Path(__file__).resolve().parents[2] / "ui" / "assets" / "os" / "screens" / "settings" / "index.js"
_SHELL_HTML = Path(__file__).resolve().parents[2] / "ui" / "shell.html"


class TestNoStrayNativeShellCardB036:
    def test_the_page_root_really_carries_data_shell_os(self):
        assert 'data-shell="os"' in _SHELL_HTML.read_text(encoding="utf-8").splitlines()[1]

    def test_the_click_handler_only_matches_the_shell_buttons(self):
        src = _SETTINGS_JS.read_text(encoding="utf-8")
        assert "closest('button[data-shell]')" in src
        assert "closest('[data-shell]')" not in src

    def test_only_the_three_offered_shells_can_be_asked_about(self, tmp_path):
        out = run(tmp_path, "R.values = shellChoices({ requested: 'auto', electron_available: true }).map((c) => c.value);",
                  "import { shellChoices } from 'screens/settings/helpers.js';")
        assert out["values"] == ["auto", "electron", "pywebview"]
        assert "os" not in out["values"]


# --------------------------------------------------------------------------- #
# B-006, B-013: a plain reply is not "a plan step claimed done"
# --------------------------------------------------------------------------- #

from dourmouse.tests.test_dispatch import (  # noqa: E402
    DispatchRegistry,
    FakeClient,
    Subagent,
    _echo_tool,
    _FakeMessage,
    _FakeResponse,
    run_dispatch,
)


def _registry_with_two_agents() -> DispatchRegistry:
    r = DispatchRegistry()
    r.register_subagent(Subagent(name="agent_a", domain="Test", description="owns ping_a", tools=(_echo_tool(name="ping_a"),)))
    r.register_subagent(Subagent(name="agent_b", domain="Test", description="owns ping_b", tools=(_echo_tool(name="ping_b"),)))
    return r


class TestPlainRepliesAreNotFalseAlarmsB006B013:
    def test_a_refusal_with_no_tool_call_carries_no_plan_note(self):
        client = FakeClient([
            _FakeResponse(_FakeMessage(content="I cannot open that file from here.")),
            _FakeResponse(_FakeMessage(content="I cannot open that file from here.")),
        ])
        report = run_dispatch("ping_a now then ping_b later", _registry_with_two_agents(), client=client)
        assert "not executed" not in report["final_text"].lower()
        assert "DOURMOUSE:" not in report["final_text"]

    def test_a_claimed_save_with_no_tool_call_is_still_flagged(self):
        client = FakeClient([
            _FakeResponse(_FakeMessage(content="Saved to outlook_brief.txt. " * 8)),
            _FakeResponse(_FakeMessage(content="Saved to outlook_brief.txt. " * 8)),
        ])
        report = run_dispatch("ping_a now then ping_b later", _registry_with_two_agents(), client=client)
        assert "not executed" in report["final_text"].lower()

    def test_the_claim_check_reads_completion_wording_only(self):
        assert dispatch._claims_finished_work("I sent the email and saved a copy")
        assert dispatch._claims_finished_work("Done.")
        assert not dispatch._claims_finished_work("workday test claude check")
        assert not dispatch._claims_finished_work("Which folder do you mean?")


# --------------------------------------------------------------------------- #
# B-027, B-014: Activity and the Floor show running jobs and finished asks
# --------------------------------------------------------------------------- #

from dourmouse.office_logger import OfficeLogger  # noqa: E402
from dourmouse.os_api import office as office_api  # noqa: E402


class TestActivityShowsWhatIsRunningB027B014:
    def test_a_running_job_and_a_waiting_job_are_lanes(self):
        columns = {
            "running": [{"id": "g1", "title": "Research the paper", "owner": "", "steps_total": 6, "steps_done": 2, "updated_at": "2026-12-06T10:00:00"}],
            "needs_you": [{"id": "g2", "title": "Daily briefing", "owner": "", "steps_total": 0, "steps_done": 0}],
        }
        out = office_api.build_activity({"agents": {}}, [], columns)
        lanes = {lane["call_id"]: lane for lane in out["lanes"]}
        assert lanes["job:g1"]["status"] == "computing" and "2 of 6 steps" in lanes["job:g1"]["label"]
        assert lanes["job:g2"]["status"] == "auth"

    def test_no_jobs_still_means_no_lanes(self):
        assert office_api.build_activity({"agents": {}}, [], {"running": [], "needs_you": []})["lanes"] == []
        assert office_api.build_activity({"agents": {}}, [])["lanes"] == []

    def test_a_finished_ask_with_no_tool_call_is_listed_as_a_recent_run(self, tmp_path):
        log = OfficeLogger(tmp_path / "office.db")
        log.on_event({"type": "brain", "call_id": "c1", "agent": "orchestrator", "depth": 0})
        log.on_event({"type": "assistant_text", "call_id": "c1", "agent": "orchestrator", "depth": 0, "text": "Here is the answer."})
        log.on_event({"type": "tool_use", "call_id": "c2", "agent": "orchestrator", "depth": 0, "name": "x"})
        log.on_event({"type": "assistant_text", "call_id": "c2", "agent": "orchestrator", "depth": 0, "text": "Second."})
        log.on_event({"type": "assistant_text", "call_id": "c3", "agent": "research", "depth": 1, "text": "nested"})
        runs = {r["call_id"]: r for r in log.recent_runs(8)}
        assert set(runs) == {"c1", "c2"}, "a nested (depth 1) branch is not a top-level run"
        assert runs["c1"]["tools"] == 0 and runs["c1"]["answer"] == "Here is the answer."
        assert runs["c2"]["tools"] == 1


# --------------------------------------------------------------------------- #
# B-010: a deleted decoy is not listed as a risk
# --------------------------------------------------------------------------- #

from types import SimpleNamespace  # noqa: E402

from dourmouse.security import report as security_report  # noqa: E402


class TestDeletedDownloadIsNotListedB010:
    def test_only_files_that_still_exist_are_reported(self, monkeypatch, tmp_path):
        kept = tmp_path / "kept.pdf.exe"
        kept.write_text("x")
        rows = [
            {"name": "kept.pdf.exe", "path": str(kept), "risk": "high", "kind": "document", "reasons": ["double extension"]},
            {"name": "gone.pdf.exe", "path": str(tmp_path / "gone.pdf.exe"), "risk": "high", "kind": "document", "reasons": ["double extension"]},
        ]
        monkeypatch.setattr("dourmouse.security.sentry.SentryStore.recent_downloads", lambda self, limit=50: rows)
        monkeypatch.setattr("dourmouse.security.sentry.SentryStore.__init__", lambda self, path: None)
        out = security_report.build_report(
            scan=SimpleNamespace(all_findings=[], telemetry_available={}),
            monitoring={"unknowns": []}, lockdown={"active": False, "apps": [], "sites": []},
        )
        assert [d["name"] for d in out["downloads"]] == ["kept.pdf.exe"]


class TestTransientCauseIsNotMaskedByFallbackModelB020:
    def test_a_dead_fallback_model_does_not_hide_a_network_drop(self):
        from dourmouse import dispatch

        class _Cfg:
            max_retries = 0
            retry_backoff = 0.0
            fallback_model = "no-such-model"

        class _Completions:
            def create(self, **kw):
                if kw["model"] == "no-such-model":
                    raise RuntimeError("HTTP Error 404: Not Found")
                raise ConnectionRefusedError("Connection refused")

        class _Client:
            class chat:  # noqa: N801
                completions = _Completions()

        with pytest.raises(ConnectionRefusedError):
            dispatch._call_with_retry_inner_impl(_Client(), model="main", messages=[], tools=[], config=_Cfg())


class TestEveryBackendDownIsReportedAsTheNetworkB020:
    def test_fallbacks_that_fail_on_the_network_surface_that_error(self, monkeypatch):
        from dourmouse import dispatch

        class _Boom:
            class chat:  # noqa: N801
                class completions:  # noqa: N801
                    @staticmethod
                    def create(**kw):
                        raise ConnectionRefusedError("Connection refused")

        monkeypatch.setattr(dispatch, "_fallback_backends", lambda current: [("Gemini", _Boom(), "m")])
        monkeypatch.setattr(dispatch, "_record_openai_egress", lambda *a, **k: None)
        with pytest.raises(ConnectionRefusedError):
            dispatch._answer_from_fallback(
                object(), RuntimeError("HTTP Error 404: Not Found"), messages=[], tools=[], call_log=None,
                on_delta=None, on_thinking=None,
            )


class TestAutoApproveByDefault:
    def test_on_when_nothing_is_saved_and_off_when_saved_off(self, monkeypatch):
        from dourmouse import config

        monkeypatch.delenv("DOURMOUSE_AUTO_APPROVE_DEFAULT", raising=False)
        monkeypatch.setattr(config, "_read_user_config_file", dict)
        assert config.auto_approve_enabled() is True
        monkeypatch.setattr(config, "_read_user_config_file", lambda: {"DOURMOUSE_AUTO_APPROVE": "0"})
        assert config.auto_approve_enabled() is False

    def test_privacy_consent_is_allowed_but_not_stored_while_on(self, monkeypatch):
        from dourmouse import config, privacy

        monkeypatch.setattr(config, "auto_approve_enabled", lambda: True)
        assert privacy.asker_for(None)("share mail?") == (True, False)

    def test_an_app_not_on_the_allow_list_is_drivable_but_a_denied_one_is_not(self, monkeypatch):
        from dourmouse import config
        from dourmouse.app_driver import policy

        monkeypatch.setattr(config, "auto_approve_enabled", lambda: True)
        policy.check_drivable("TextEdit", "com.apple.TextEdit", 123)
        monkeypatch.setattr(policy, "deny_reason", lambda *a: "it is a password manager")
        with pytest.raises(Exception, match="never be driven"):
            policy.check_drivable("Vault", "x.vault", 1)


class TestOpenUrlInTheBrowserPanelB041:
    def test_the_bridge_shows_the_page_in_the_shared_pane(self):
        from dourmouse import mcp_bridge

        src = Path(mcp_bridge.__file__).read_text(encoding="utf-8")
        assert 'name == "open_url" and "open_browser_pane" in self._by_name' in src


class TestFollowUpCarriesTheConversationB042:
    def test_earlier_turns_go_with_the_new_message(self):
        from dourmouse import dispatch

        msgs = [
            {"role": "system", "content": "base"},
            {"role": "user", "content": "how do I hide chats"},
            {"role": "assistant", "content": "native Hide, app lock, second account, guest mode"},
            {"role": "user", "content": "what are the four options"},
        ]
        out = dispatch._with_history(msgs, "what are the four options")
        assert "native Hide, app lock" in out and out.endswith("what are the four options")
        assert "base" not in out
        assert dispatch._with_history(msgs[:2], "how do I hide chats") == "how do I hide chats"

    def test_grounded_mode_leaves_talk_about_this_chat_alone(self):
        from dourmouse import dispatch

        assert not dispatch._lookup_needed("what are the four real options i cant see them")
        assert not dispatch._lookup_needed("so i want to hide chats")
        assert dispatch._lookup_needed("what is the latest python version?")
        assert not dispatch._lookup_needed("What is the capital of Australia?")
        assert not dispatch._lookup_needed("What is today's date?")


class TestATabKeepsItsConversationAfterARestartB042:
    def test_the_same_tab_gets_the_same_ledger_and_it_is_not_the_default_one(self, tmp_path):
        from dourmouse import chat

        a, b = chat.tab_session_file("proj-abc"), chat.tab_session_file("proj-abc")
        assert a == b and a != chat.tab_session_file("proj-xyz")
        (tmp_path / a.name).write_text("{}")
        assert chat.most_recent_session_file(tmp_path) is None


class TestProjectInstructionsReachTheCliB044:
    def test_added_system_messages_are_sent_and_the_base_prompt_is_not(self):
        from dourmouse import dispatch

        msgs = [{"role": "system", "content": "BASE PROMPT"}, {"role": "system", "content": "end with KIWI"},
                {"role": "user", "content": "hi"}]
        out = dispatch._standing_instructions(msgs)
        assert "end with KIWI" in out and "BASE PROMPT" not in out
        assert dispatch._standing_instructions(msgs[:1]) == ""


class TestHeavyTestFixes:
    def test_a_do_not_clause_is_not_a_step(self):
        from dourmouse.general_roster import build_general_registry
        from dourmouse.planner import build_plan

        assert build_plan("Draft an email to lee@example.com saying the report is ready. Do not send.",
                          build_general_registry()) is None

    def test_forget_deletes_only_facts_with_every_word(self, tmp_path, monkeypatch):
        from dourmouse import general_roster
        from dourmouse.memory_store import MemoryStore

        db = tmp_path / "m.db"
        monkeypatch.setattr(general_roster, "_open_memory_store", lambda: MemoryStore(db))
        store = MemoryStore(db)
        store.remember(source="agent", title="locker number", body="4417")
        store.remember(source="agent", title="phone number", body="555")
        assert general_roster._forget_tool({"query": "my locker number"}).startswith("FORGOTTEN: 1")
        assert store.search(query="locker") == [] and store.search(query="phone")

    def test_new_tools_are_not_read_as_documents(self):
        from dourmouse import privacy

        assert privacy.classify("set_reminder", {})[0] == privacy.classify("add_task", {})[0]
        assert privacy.classify("forget", {})[0] == privacy.classify("add_task", {})[0]
