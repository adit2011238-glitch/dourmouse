"""App name to installed package, with a stub phone only (no adb, no phone contact)."""

from __future__ import annotations

import types

import pytest

from dourmouse.app_driver import safety
from dourmouse.app_driver.errors import AppDriverError
from dourmouse.phone_driver import adb, driver, names, policy

INSTALLED = ["com.android.chrome", "com.oneplus.camera", "com.oneplus.gallery", "com.google.android.apps.photos"]


def test_camera_name_and_wrong_guess_both_resolve_to_the_oneplus_camera():
    assert names.resolve("camera", INSTALLED) == "com.oneplus.camera"
    assert names.resolve("Camera", INSTALLED) == "com.oneplus.camera"
    assert names.resolve("com.android.camera", INSTALLED) == "com.oneplus.camera"


def test_falls_back_when_the_oneplus_one_is_not_installed():
    assert names.resolve("camera", ["com.android.camera2"]) == "com.android.camera2"


def test_unknown_name_is_refused_and_unknown_package_passes_through():
    with pytest.raises(AppDriverError):
        names.resolve("hologram", INSTALLED)
    assert names.resolve("com.example.app", INSTALLED) == "com.example.app"
    assert not names.needs_resolving("com.example.app") and names.needs_resolving("camera")


class Phone:
    def __init__(self):
        self.calls = []
        self.front = "com.android.chrome"

    def __call__(self, cmd, **kw):
        args = [a for a in cmd[1:] if a not in ("-s", "SER1")]
        self.calls.append(args)
        out = ""
        if args[:2] == ["devices", "-l"]:
            out = "List of devices attached\nSER1\tdevice usb:1 model:ONEPLUS_A6010\n"
        elif args[:3] == ["shell", "dumpsys", "power"]:
            out = "mWakefulness=Awake"
        elif args[:3] == ["shell", "dumpsys", "window"]:
            out = f"  mCurrentFocus=Window{{abc u0 {self.front}/.Main}}"
        elif args[:4] == ["shell", "pm", "list", "packages"]:
            out = "".join(f"package:{p}\n" for p in INSTALLED)
        elif args[:2] == ["shell", "monkey"]:
            self.front = args[3]
        return types.SimpleNamespace(stdout=out, stderr="", returncode=0)


def test_open_app_launches_the_oneplus_camera_when_asked_for_camera(monkeypatch, tmp_path):
    monkeypatch.setenv("DOURMOUSE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(adb, "find_adb", lambda: "/fake/adb")
    monkeypatch.setattr(safety, "_killed", False)
    monkeypatch.setattr(driver.time, "sleep", lambda s: None)
    monkeypatch.setenv("DOURMOUSE_PHONE_ALLOW_ALL", "1")
    phone = Phone()
    for asked in ("camera", "com.android.camera"):
        phone.front = "com.android.chrome"
        out = driver.open_app(asked, runner=phone)
        assert "com.oneplus.camera" in out["detail"]
    assert any(c[:2] == ["shell", "monkey"] and "com.oneplus.camera" in c for c in phone.calls)
    assert not any("com.android.camera" in " ".join(c) and c[:2] == ["shell", "monkey"] for c in phone.calls)
