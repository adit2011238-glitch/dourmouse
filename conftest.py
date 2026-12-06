"""Repo-root fixtures — the LLM-backend half of Rule 2.1 (hermetic).

Both test trees already isolate the workspace and the neural store, but
nothing isolated the INFERENCE BACKEND. Because the suite imports the real
config, a developer machine with a populated ``.env`` and a running Ollama
sent real completions from tests that meant to use a fake client. Symptoms,
all observed live on 2026-08-14 before this file existed:

* ``test_builds_client_from_env_config_when_none_injected`` asserted
  ``final_text == "ok"`` and got ``"Hello! How can I assist you today?"`` —
  a genuine model reply.
* Several dispatch/chat tests raised StopIteration because the real model
  answered without calling a tool, so no ``tool_result`` was ever recorded.
* The full run took 6m13s and reported 17 failures. Hermetically the SAME
  tree is 2m41s and green — the failures were environmental, not defects.

That made the suite's pass count a property of the developer's machine,
which is exactly what a release gate must never be. Neutralising the
backend here keeps every test deterministic on any machine, CI included.

Opt out for a deliberate live-backend run:

    DOURMOUSE_TEST_LIVE_BACKEND=1 pytest ...
"""

from __future__ import annotations

import os

import pytest


@pytest.fixture(autouse=True)
def _llm_backend_isolated(monkeypatch):
    if os.environ.get("DOURMOUSE_TEST_LIVE_BACKEND", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    ):
        return
    # No backend selected, and any code path that ignores that and dials out
    # anyway hits a closed port instead of the real daemon — it fails fast
    # and loudly rather than silently succeeding against a live model.
    monkeypatch.setenv("DOURMOUSE_LLM_BACKEND", "none")
    monkeypatch.setenv("OLLAMA_HOST", "127.0.0.1:1")
    monkeypatch.setenv("DOURMOUSE_SERVER_URL", "")
    # Disable backend fallback in tests — tests expect the config they set up,
    # not a fallback decision. Production code still gets fallback in load_llm_config_with_fallback().
    monkeypatch.setenv("DOURMOUSE_FALLBACK_DISABLED", "1")
    # v13 (real gap this same isolation was supposed to close, live-caught):
    # config.is_configured() checks NVIDIA_API_KEY BEFORE it ever looks at
    # DOURMOUSE_LLM_BACKEND — this fixture neutralized the backend
    # selection above but never touched that key, so a developer .env with
    # a real NVIDIA_API_KEY set (this repo's own for most of this project's
    # life) made is_configured() return True in every test regardless,
    # exactly the "developer machine's real .env leaking into the test
    # suite" failure mode this file's own docstring describes. Surfaced the
    # moment that key was removed: 3 tests that render "/" started getting
    # a real 302-to-/setup instead of 200, because they had never actually
    # been testing the CONFIGURED path — they were testing whatever this
    # machine's real credentials happened to leave is_configured() as.
    for _key in ("NVIDIA_API_KEY", "DEEPSEEK_API_KEY", "FREEBUFF_DEEPSEEK_API_KEY", "CODEX_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(_key, raising=False)


# ---- tests that need something a hosted CI runner does not have (finding 217) -------------------------------------
# Each is skipped with the reason named, and only when the thing is really missing, so a developer's Mac runs them all.

_NEEDS_SEATBELT = (
    "test_nodes.py::TestComputeRole", "test_nodes.py::test_every_job_records_the_environment_it_ran_on",
    "test_research_experiments.py", "test_research_hypotheses.py::test_a_designed_experiment_runs",
    "test_research_hypotheses.py::test_without_a_null_value", "test_fix_FI2_pipeline.py::test_design_and_run_ignores",
    "test_general_roster.py::TestDevCoding::test_run_python_", "test_general_roster.py::TestComputeIsThisMac",
)
_NEEDS_AUDIO = ("test_wakeword.py::TestCapabilityProbes", "test_wakeword.py::TestListenerMicGate", "test_wakeword.py::TestWakeFiring", "test_wakeword.py::TestLaunch")
_NEEDS_INSTALLED_HELPER = ("test_security_lockdown.py::TestHelperOnlyWritesBlocks::test_install_location_is_root_owned",
                           "test_security_lockdown.py::TestAppEnforcer::test_a_blocked_app_is_closed")


def _audio_available() -> bool:
    try:
        import sounddevice

        sounddevice.query_devices()
        return True
    except Exception:  # noqa: BLE001 - any failure to open the audio layer means no audio here
        return False


def pytest_collection_modifyitems(config, items):  # noqa: ARG001
    import shutil

    missing: list[tuple[tuple[str, ...], pytest.MarkDecorator]] = []
    if shutil.which("sandbox-exec") is None:
        missing.append((_NEEDS_SEATBELT, pytest.mark.skip(reason="needs macOS sandbox-exec (Seatbelt), which this machine lacks")))
    if not os.path.exists("/Library/PrivilegedHelperTools"):
        missing.append((_NEEDS_INSTALLED_HELPER, pytest.mark.skip(reason="needs the installed privileged helper of a real Mac")))
    if any(any(k in it.nodeid for k in _NEEDS_AUDIO) for it in items) and not _audio_available():
        missing.append((_NEEDS_AUDIO, pytest.mark.skip(reason="needs an audio device, which this machine lacks")))
    for item in items:
        for keys, mark in missing:
            if any(k in item.nodeid for k in keys):
                item.add_marker(mark)
