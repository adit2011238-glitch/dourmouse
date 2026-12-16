"""Keep the phone awake and unlocked while the model works, and read its battery. Nothing here touches a security
setting, a PIN or Smart Lock: it only sets "stay awake while charging" (restored after a pause) and asks Android to
dismiss a keyguard that Smart Lock already trusts.
"""

from __future__ import annotations

import json
import re
import subprocess
import threading
from typing import Any, Callable

from dourmouse.app_driver.errors import AppDriverError

from . import adb

Runner = Callable[..., Any]

SCREEN_TIMEOUT_MS = "600000"  # 10 minutes while the model works; the owner's own value is put back with the stay-awake setting
STAY_ON_ALL = "7"  # 1 AC, 2 USB, 4 wireless charging
IDLE_RESTORE_S = 120.0
_lock = threading.RLock()
_timer: threading.Timer | None = None


def _state_file():
    from dourmouse.config import user_config_dir

    return user_config_dir() / "phone_driver" / "stay_on.json"


def _read_saved() -> str | None:
    try:
        return str(json.loads(_state_file().read_text(encoding="utf-8")).get("original"))
    except (OSError, ValueError):
        return None


def _get_setting(serial: str, runner: Runner) -> str:
    out = adb.run(["shell", "settings", "get", "global", "stay_on_while_plugged_in"], serial=serial, runner=runner, lenient=True).strip()
    return out if out.isdigit() else "0"


def _get_timeout(serial: str, runner: Runner) -> str | None:
    out = adb.run(["shell", "settings", "get", "system", "screen_off_timeout"], serial=serial, runner=runner, lenient=True).strip()
    return out if out.isdigit() else None


def _put_timeout(serial: str, value: str, runner: Runner) -> None:
    if value.isdigit():
        adb.run(["shell", "settings", "put", "system", "screen_off_timeout", value], serial=serial, runner=runner, lenient=True)


def _put_setting(serial: str, value: str, runner: Runner) -> None:
    if value.isdigit():
        adb.run(["shell", "settings", "put", "global", "stay_on_while_plugged_in", value], serial=serial, runner=runner, lenient=True)


def keep_awake(serial: str, runner: Runner = subprocess.run, *, idle_s: float = IDLE_RESTORE_S) -> None:
    """Stay awake while plugged in, and put the owner's setting back after ``idle_s`` seconds without phone work."""
    global _timer
    with _lock:
        saved = _read_saved()
        if saved is None:  # first call: remember what the owner had
            saved = _get_setting(serial, runner)
            path = _state_file()
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps({"original": saved, "serial": serial, "timeout": _get_timeout(serial, runner)}), encoding="utf-8")
            except OSError:
                pass
            _put_setting(serial, STAY_ON_ALL, runner)
            # An unplugged phone ignores stay-awake and sleeps after 30 s mid-task: lengthen the timeout until the work is idle.
            _put_timeout(serial, SCREEN_TIMEOUT_MS, runner)
        if _timer is not None:
            _timer.cancel()
        _timer = threading.Timer(idle_s, release_awake, args=(serial, runner))
        _timer.daemon = True
        _timer.start()


def _read_saved_timeout() -> str | None:
    try:
        value = json.loads(_state_file().read_text(encoding="utf-8")).get("timeout")
    except (OSError, ValueError):
        return None
    return str(value) if value else None


def release_awake(serial: str, runner: Runner = subprocess.run) -> bool:
    """Restore the owner's own stay-awake setting. True when something was restored."""
    global _timer
    with _lock:
        if _timer is not None:
            _timer.cancel()
            _timer = None
        saved = _read_saved()
        if saved is None:
            return False
        timeout = _read_saved_timeout()
        try:
            _put_setting(serial, saved, runner)
            if timeout:
                _put_timeout(serial, timeout, runner)
        except AppDriverError:
            return False
        try:
            _state_file().unlink(missing_ok=True)
        except OSError:
            pass
        return True


def keyguard_showing(serial: str, runner: Runner = subprocess.run) -> bool:
    out = adb.run(["shell", "dumpsys", "window"], serial=serial, runner=runner, lenient=True)
    return bool(re.search(r"(isKeyguardShowing|mShowingLockscreen|mDreamingLockscreen|isStatusBarKeyguard)=true", out)
                or re.search(r"mCurrentFocus=.*(Keyguard|Bouncer)", out))


def ready_screen(serial: str, runner: Runner = subprocess.run, *, sleep: Callable[[float], None] | None = None) -> bool:
    """Make sure the screen is on and not on the lock screen; keep it that way. True when the phone is usable."""
    import time

    nap = sleep or time.sleep
    keep_awake(serial, runner)
    for _ in range(2):
        st = adb.state(serial, runner)  # one call: screen, lock screen, app in front
        if st["awake"] and not st["keyguard"]:
            return True
        adb.wake(serial, runner)  # wakes and asks Android to dismiss the keyguard; Smart Lock decides whether it opens
        nap(0.6)
    st = adb.state(serial, runner)
    return st["awake"] and not st["keyguard"]


def parse_battery(text: str) -> dict[str, Any]:
    vals = {m.group(1).strip().lower(): m.group(2).strip() for m in re.finditer(r"^\s*([A-Za-z ]+):\s*(.+)$", text or "", re.M)}
    try:
        level = int(vals["level"])
    except (KeyError, ValueError):
        raise AppDriverError("failed", "the phone did not report a battery level") from None
    status = {"2": "charging", "3": "discharging", "4": "not charging", "5": "full"}.get(vals.get("status", ""), "unknown")
    plugged = [name for key, name in (("ac powered", "AC"), ("usb powered", "USB"), ("wireless powered", "wireless")) if vals.get(key) == "true"]
    out: dict[str, Any] = {"level_percent": level, "status": status, "charging": status in ("charging", "full") or bool(plugged), "plugged": plugged}
    if vals.get("temperature", "").lstrip("-").isdigit():
        out["temperature_c"] = round(int(vals["temperature"]) / 10, 1)
    health = {"2": "good", "3": "overheat", "4": "dead", "5": "over voltage", "7": "cold"}.get(vals.get("health", ""))
    if health:
        out["health"] = health
    return out


def battery(serial: str, runner: Runner = subprocess.run) -> dict[str, Any]:
    return parse_battery(adb.run(["shell", "dumpsys", "battery"], serial=serial, runner=runner))
