"""Keep-awake, lock screen wake and battery, with a stub phone (no adb, no phone contact)."""

from __future__ import annotations

import types

import pytest

from dourmouse.app_driver import safety
from dourmouse.phone_driver import adb, awake, driver

BATTERY = """Current Battery Service state:
  AC powered: false
  USB powered: true
  Wireless powered: false
  status: 2
  health: 2
  present: true
  level: 87
  temperature: 312
"""


class Phone:
    def __init__(self, locked=False, awake_=True, stay="0"):
        self.calls, self.locked, self.awake, self.stay = [], locked, awake_, stay

    def __call__(self, cmd, **kw):
        args = [a for a in cmd[1:] if a not in ("-s", "SER1")]
        self.calls.append(args)
        out = ""
        if args[:2] == ["devices", "-l"]:
            out = "List of devices attached\nSER1\tdevice usb:1 model:ONEPLUS_A6010\n"
        elif len(args) == 2 and args[0] == "shell" and "mWakefulness=" in args[1] and "mCurrentFocus" in args[1]:
            out = self(["adb", "shell", "dumpsys", "power"]).stdout + "\n" + self(["adb", "shell", "dumpsys", "window"]).stdout
            self.calls.pop()
            self.calls.pop()
        elif args[:3] == ["shell", "dumpsys", "power"]:
            out = f"mWakefulness={'Awake' if self.awake else 'Dozing'}"
        elif args[:3] == ["shell", "dumpsys", "window"]:
            out = "isKeyguardShowing=true" if self.locked else "mCurrentFocus=Window{a u0 com.android.chrome/.Main}"
        elif args[:3] == ["shell", "dumpsys", "battery"]:
            out = BATTERY
        elif args[:4] == ["shell", "settings", "get", "global"]:
            out = self.stay + "\n"
        elif args[:4] == ["shell", "settings", "put", "global"]:
            self.stay = args[5]
        elif args[:3] == ["shell", "input", "keyevent"] and args[3] == "KEYCODE_WAKEUP":
            self.awake = True
        elif args[:3] == ["shell", "wm", "dismiss-keyguard"]:
            self.locked = False
        return types.SimpleNamespace(stdout=out, stderr="", returncode=0)


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("DOURMOUSE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(adb, "find_adb", lambda: "/fake/adb")
    monkeypatch.setattr(safety, "_killed", False)
    monkeypatch.setattr(awake, "_timer", None)
    yield
    if awake._timer is not None:
        awake._timer.cancel()
        awake._timer = None


def test_battery_is_parsed_read_only():
    out = driver.battery(runner=Phone())
    assert out == {"level_percent": 87, "status": "charging", "charging": True, "plugged": ["USB"], "temperature_c": 31.2, "health": "good"}


def test_ready_screen_wakes_and_dismisses_the_keyguard_then_keeps_awake():
    phone = Phone(locked=True, awake_=False, stay="0")
    assert awake.ready_screen("SER1", phone, sleep=lambda s: None) is True
    assert phone.stay == "7"  # stays on while charging
    assert ["shell", "wm", "dismiss-keyguard"] in phone.calls


def test_the_owners_setting_comes_back_and_a_second_call_never_overwrites_it():
    phone = Phone(stay="2")
    awake.keep_awake("SER1", phone)
    awake.keep_awake("SER1", phone)
    assert phone.stay == "7"
    assert awake.release_awake("SER1", phone) is True
    assert phone.stay == "2"
    assert awake.release_awake("SER1", phone) is False


def test_it_never_touches_security_settings():
    phone = Phone(locked=True, awake_=False)
    awake.ready_screen("SER1", phone, sleep=lambda s: None)
    awake.release_awake("SER1", phone)
    text = " ".join(" ".join(c) for c in phone.calls)
    for banned in ("lockscreen", "locksettings", "set-pin", "set-password", "smartlock", "secure "):
        assert banned not in text


def test_the_battery_tool_is_registered_read_only():
    from dourmouse.phone_driver import tools

    spec = next(t for t in tools.build_phone_driver_tools() if t.name == "phone_battery")
    assert "confirm" not in str(getattr(spec, "permission", "")).lower()


def test_search_refuses_plainly_when_the_phone_stays_on_the_lock_screen(monkeypatch):
    from dourmouse.app_driver.errors import AppDriverError
    from dourmouse.phone_driver import policy

    monkeypatch.setenv("DOURMOUSE_PHONE_ALLOW_ALL", "1")
    monkeypatch.setattr(driver.time, "sleep", lambda s: None)
    phone = Phone(locked=True, awake_=True)
    monkeypatch.setattr(awake, "ready_screen", lambda *a, **k: True)
    orig = phone.__call__

    def stubborn(cmd, **kw):
        res = orig(cmd, **kw)
        phone.locked = True
        return res

    with pytest.raises(AppDriverError) as err:
        driver.search_web("weather in london", runner=stubborn)
    assert "lock screen" in str(err.value) and "Unlock it once" in str(err.value)
    assert not any(c[:2] == ["shell", "am"] for c in phone.calls)  # nothing was launched
