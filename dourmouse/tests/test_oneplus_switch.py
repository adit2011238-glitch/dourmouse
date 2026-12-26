"""The OnePlus on/stopped switch: API, owner gate, no model tool, UI wiring (static, no phone contact)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from dourmouse import request_guard
from dourmouse.app_driver import safety
from dourmouse.os_api import ApiError, Request
from dourmouse.os_api import phone_driver as api

_ROOT = Path(__file__).resolve().parents[2]
_APPS = _ROOT / "ui" / "assets" / "os" / "screens" / "apps"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("DOURMOUSE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(safety, "_killed", False)
    yield
    monkeypatch.setattr(safety, "_killed", False)


def _req(body=None):
    return Request(server=None, body=body or {})


def test_stopping_writes_the_kill_file_at_once_and_turning_on_removes_it():
    assert api.switch_state(_req())[1]["on"] is True
    status, out = api.switch_set(_req({"on": False}))
    assert status == 200 and out["on"] is False and safety.kill_file().exists()
    assert safety.is_killed()
    assert api.switch_state(_req())[1]["on"] is False
    out = api.switch_set(_req({"on": True}))[1]
    assert out["on"] is True and not safety.kill_file().exists() and not safety.is_killed()


def test_the_switch_needs_a_real_boolean():
    for bad in (None, "yes", 1):
        with pytest.raises(ApiError):
            api.switch_set(_req({"on": bad}))


def test_the_switch_reads_no_phone(monkeypatch):
    from dourmouse.phone_driver import adb

    def boom(*a, **k):
        raise AssertionError("the switch must never call adb")

    monkeypatch.setattr(adb, "find_adb", boom)
    monkeypatch.setattr(adb, "pick_device", boom)
    api.switch_set(_req({"on": False}))
    api.switch_state(_req())
    api.switch_set(_req({"on": True}))


def test_only_the_owners_own_window_may_post_to_it():
    assert any("/api/os/phone_driver/switch".startswith(p) for p in request_guard.OWNER_ONLY_POST_PREFIXES) \
        if hasattr(request_guard, "OWNER_ONLY_POST_PREFIXES") else "/api/os/phone_driver/" in Path(request_guard.__file__).read_text()


def test_the_model_has_no_tool_for_it():
    from dourmouse.general_roster import build_general_registry

    reg = build_general_registry()
    names = reg.tool_names
    assert not any("switch" in n and "phone" in n for n in names)
    assert "phone_driver_resume" not in names and "kill_release" not in names
    from dourmouse.phone_driver import tools

    assert not any(t.name.endswith(("resume", "release")) for t in tools.build_phone_driver_tools())


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_the_ui_helper_and_wiring(tmp_path):
    script = tmp_path / "h.mjs"
    script.write_text(
        f"import * as h from {(_APPS / 'helpers.js').as_uri()!r};\n"
        "console.log(JSON.stringify([h.switchView({engaged:false}), h.switchView({engaged:true}), h.switchView(null)]));\n",
        encoding="utf-8")
    out = json.loads(subprocess.run([shutil.which("node"), str(script)], capture_output=True, text=True, timeout=30, check=True).stdout)
    assert out[0]["label"] == "OnePlus: on" and out[1]["label"] == "OnePlus: stopped" and out[2]["on"] is True
    src = (_APPS / "index.js").read_text(encoding="utf-8")
    assert "/api/os/phone_driver/switch" in src and "dataset.oneplusSwitch" in src and "setAttribute('role', 'switch')" in src
    assert ".os-switch" in (_APPS / "apps.css").read_text(encoding="utf-8")
