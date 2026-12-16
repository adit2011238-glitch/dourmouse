"""Everything that talks to ``adb``. A ``runner`` argument makes it testable without a phone.

The phone must be plugged in by USB (or paired for wireless debugging) and have USB debugging on and this Mac
authorised. Nothing here installs anything on the phone: it uses ``uiautomator dump``, ``input`` and ``am``, which
Android ships.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from typing import Any

from dourmouse.app_driver.errors import AppDriverError
from dourmouse.phone_driver import wireless

TIMEOUT = 25
_SERIAL_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")
_BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
MAX_ELEMENTS = 400

Runner = Callable[..., Any]


def find_adb() -> str | None:
    return os.environ.get("DOURMOUSE_ADB") or shutil.which("adb") or next(
        (p for p in ("/opt/homebrew/bin/adb", "/usr/local/bin/adb") if os.path.exists(p)), None)


def _env() -> dict[str, Any]:
    """Extra subprocess arguments: the phone is always driven through our own adb server, never the default one on
    port 5037. Another program (Splashtop XDisplay bundles adb 1.0.40) can own that port, and an adb of another
    version kills and restarts it, which drops the phone link mid-task."""
    return {"env": {**os.environ, "ANDROID_ADB_SERVER_PORT": wireless.SERVER_PORT}}


def run(args: list[str], *, serial: str | None = None, timeout: int = TIMEOUT, runner: Runner = subprocess.run, _retry: int = 3, lenient: bool = False) -> str:
    adb = find_adb()
    if adb is None:
        raise AppDriverError("unavailable", "adb is not installed on this Mac (brew install android-platform-tools).")
    cmd = [adb] + (["-s", serial] if serial else []) + args
    try:
        proc = runner(cmd, capture_output=True, text=True, timeout=timeout, check=False, **_env())
    except subprocess.TimeoutExpired as exc:
        raise AppDriverError("failed", "the phone did not answer in time") from exc
    except OSError as exc:
        raise AppDriverError("unavailable", f"could not run adb: {exc}") from exc
    out = proc.stdout or ""
    if proc.returncode != 0 and lenient and out.strip():
        return out  # dumpsys sometimes exits non-zero while still printing what was asked for
    if proc.returncode != 0:
        err = (proc.stderr or out).strip().splitlines()[-1:] or ["adb failed"]
        if any(w in err[0] for w in ("no devices", "offline", "device not found", "not found")):
            forget_device()
        if _retry > 1 and any(w in err[0] for w in ("no devices", "daemon", "offline", "closed", "adb failed", "device not found")):
            # another program on this Mac restarts adb with a different version every few seconds, which drops a call
            time.sleep(1.5)
            return run(args, serial=serial, timeout=timeout, runner=runner, _retry=_retry - 1, lenient=lenient)
        raise AppDriverError("failed", f"adb: {err[0][:200]}")
    return out


def screenshot_png(serial: str, runner: Runner = subprocess.run) -> bytes:
    """One PNG of the phone screen. ``screencap`` can come back truncated while adb restarts, so the PNG end marker is checked."""
    adb = find_adb()
    if adb is None:
        raise AppDriverError("unavailable", "adb is not installed on this Mac (brew install android-platform-tools).")
    for _ in range(3):
        try:
            proc = runner([adb, "-s", serial, "exec-out", "screencap", "-p"], capture_output=True, timeout=TIMEOUT, check=False, **_env())
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise AppDriverError("failed", f"the screenshot failed: {exc}") from exc
        data = proc.stdout or b""
        if data.startswith(b"\x89PNG\r\n\x1a\n") and data[-8:-4] == b"IEND":
            return data
        time.sleep(1.0)
    raise AppDriverError("failed", "the phone returned no usable screenshot")


def devices(runner: Runner = subprocess.run) -> list[dict[str, str]]:
    found = _devices_once(runner)
    if not found:
        # a client and server of different adb versions restart the server and the first answer can be empty
        time.sleep(1.5)
        found = _devices_once(runner)
    return found


def _devices_once(runner: Runner) -> list[dict[str, str]]:
    out = run(["devices", "-l"], runner=runner)
    found = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and not line.startswith("*"):
            model = next((p.split(":", 1)[1] for p in parts[2:] if p.startswith("model:")), "")
            found.append({"serial": parts[0], "state": parts[1], "model": model})
    return found


_DEVICE_TTL = 30.0
_device_cache: tuple[str, float] | None = None


def forget_device() -> None:
    """Drop the remembered phone (after a failure that says the link may have changed)."""
    global _device_cache
    _device_cache = None


def pick_device(runner: Runner = subprocess.run) -> str:
    """The one ready phone, or a clear refusal. The answer is remembered for 30 seconds on the real adb, because
    asking ``adb devices`` (and, when the link dropped, reconnecting) took 0.5 to 8 s on every call."""
    global _device_cache
    if runner is subprocess.run and _device_cache and time.monotonic() - _device_cache[1] < _DEVICE_TTL:
        return _device_cache[0]
    serial = _pick_device(runner)
    if runner is subprocess.run:
        _device_cache = (serial, time.monotonic())
    return serial


def _pick_device(runner: Runner) -> str:
    want = os.environ.get("DOURMOUSE_PHONE_SERIAL", "").strip()
    found = devices(runner)
    ready = [d for d in found if d["state"] == "device" and (not want or d["serial"] == want)]
    address = wireless.saved_address()
    if address and not ready and (not want or want == address):
        address = wireless.reconnect(runner) or address
        found = devices(runner)
        ready = [d for d in found if d["state"] == "device" and (not want or d["serial"] == want)]
    if len(ready) > 1 and any(d["serial"] == address for d in ready):
        ready = [d for d in ready if d["serial"] == address]  # the same phone, seen on the cable and the network
    elif len(ready) > 1 and address and not want:
        # the same phone can also be there on a cable and on an older network address
        ids = {run(["shell", "getprop", "ro.serialno"], serial=d["serial"], runner=runner, lenient=True).strip() for d in ready}
        if len(ids) == 1 and "" not in ids:
            ready = ready[:1]
    if len(ready) == 1:
        if not _SERIAL_RE.match(ready[0]["serial"]):
            raise AppDriverError("failed", "the phone reported an unusable serial number")
        return ready[0]["serial"]
    if len(ready) > 1:
        raise AppDriverError("invalid", "more than one phone is connected; set DOURMOUSE_PHONE_SERIAL to the one to use")
    states = {d["state"] for d in found}
    if "unauthorized" in states:
        raise AppDriverError("not_trusted", "the phone has not trusted this Mac: unlock it and tap Allow on the USB debugging prompt.")
    if found:
        raise AppDriverError("unavailable", f"the phone is {found[0]['state']}, not ready")
    if address:
        raise AppDriverError("unavailable", f"the phone did not answer at {address}: check Tailscale is on for both. After a phone restart, switch on Wireless debugging (same Wi-Fi), or plug it in and run wireless setup again.")
    raise AppDriverError("unavailable", "no phone is connected: plug it in and turn on USB debugging.")


def check_package(package: str) -> str:
    package = (package or "").strip()
    if not _PACKAGE_RE.match(package) or len(package) > 200:
        raise AppDriverError("invalid", f"{package[:60]!r} is not an Android package name like com.android.chrome")
    return package


def screen_on(serial: str, runner: Runner = subprocess.run) -> bool:
    out = run(["shell", "dumpsys", "power"], serial=serial, runner=runner, lenient=True)
    return "mWakefulness=Awake" in out


def foreground_package(serial: str, runner: Runner = subprocess.run) -> str:
    """The package that has focus now ('' when none is readable, e.g. the screen is off)."""
    out = run(["shell", "dumpsys", "window"], serial=serial, runner=runner, lenient=True)
    for key in ("mCurrentFocus", "mFocusedApp"):
        for line in out.splitlines():
            if key in line:
                m = re.search(r"\b([a-z][a-z0-9_]*(?:\.[A-Za-z0-9_]+)+)/", line)
                if m:
                    return m.group(1)
    return ""


_STATE_CMD = ("dumpsys power | grep -m1 mWakefulness=; dumpsys window | grep -E "
              "'mCurrentFocus|mFocusedApp|isKeyguardShowing|mShowingLockscreen|mDreamingLockscreen|isStatusBarKeyguard'")
_KEYGUARD_RE = re.compile(r"(isKeyguardShowing|mShowingLockscreen|mDreamingLockscreen|isStatusBarKeyguard)=true")


def parse_state(out: str) -> dict[str, Any]:
    package = ""
    for key in ("mCurrentFocus", "mFocusedApp"):
        for line in out.splitlines():
            if key in line:
                m = re.search(r"\b([a-z][a-z0-9_]*(?:\.[A-Za-z0-9_]+)+)/", line)
                if m:
                    package = m.group(1)
                    break
        if package:
            break
    keyguard = bool(_KEYGUARD_RE.search(out) or re.search(r"mCurrentFocus=.*(Keyguard|Bouncer)", out))
    return {"awake": "mWakefulness=Awake" in out, "keyguard": keyguard, "package": package}


def state(serial: str, runner: Runner = subprocess.run) -> dict[str, Any]:
    """Screen on, lock screen showing and the app in front, from ONE adb call (three calls took about 0.5 s)."""
    return parse_state(run(["shell", _STATE_CMD], serial=serial, runner=runner, lenient=True))


def screen_size(serial: str, runner: Runner = subprocess.run) -> tuple[int, int]:
    m = re.search(r"(\d+)x(\d+)", run(["shell", "wm", "size"], serial=serial, runner=runner))
    return (int(m.group(1)), int(m.group(2))) if m else (1080, 1920)


def parse_ui(xml_text: str) -> list[dict[str, Any]]:
    """Flatten a ``uiautomator dump`` into elements. Nothing here is read from a password field's text."""
    start = xml_text.find("<?xml")
    if start < 0:
        start = xml_text.find("<hierarchy")
    if start < 0:
        raise AppDriverError("failed", "the phone returned no screen tree")
    end = xml_text.rfind("</hierarchy>")
    body = xml_text[start:end + len("</hierarchy>")] if end >= 0 else xml_text[start:]
    if "<!DOCTYPE" in body or "<!ENTITY" in body:  # uiautomator never writes these; refusing them closes entity-expansion tricks
        raise AppDriverError("failed", "the phone's screen tree held unexpected markup and was not read")
    try:
        root = ET.fromstring(body)  # noqa: S314 - DOCTYPE and ENTITY were refused just above, so no entity can expand
    except ET.ParseError as exc:
        raise AppDriverError("failed", "the phone's screen tree could not be read") from exc
    elements: list[dict[str, Any]] = []

    def walk(node: ET.Element, depth: int) -> None:
        a = node.attrib
        m = _BOUNDS_RE.match(a.get("bounds", ""))
        if node.tag == "node" and m and len(elements) < MAX_ELEMENTS:
            x1, y1, x2, y2 = (int(g) for g in m.groups())
            secure = a.get("password") == "true"
            label = a.get("text", "") if not secure else ""
            el = {
                "id": str(len(elements)), "depth": depth, "package": a.get("package", ""),
                "role": a.get("class", "").rsplit(".", 1)[-1], "resource": a.get("resource-id", "").rsplit("/", 1)[-1],
                "title": label, "description": a.get("content-desc", ""), "secure": secure,
                "clickable": a.get("clickable") == "true" or a.get("long-clickable") == "true",
                "editable": a.get("class", "").endswith("EditText"), "scrollable": a.get("scrollable") == "true",
                "enabled": a.get("enabled") != "false", "focused": a.get("focused") == "true",
                "bounds": (x1, y1, x2, y2), "center": ((x1 + x2) // 2, (y1 + y2) // 2),
            }
            elements.append(el)
        for child in node:
            walk(child, depth + 1)

    walk(root, 0)
    return elements


def dump_ui(serial: str, runner: Runner = subprocess.run) -> list[dict[str, Any]]:
    return parse_ui(run(["exec-out", "uiautomator", "dump", "/dev/tty"], serial=serial, runner=runner))


def tap(serial: str, x: int, y: int, runner: Runner = subprocess.run) -> None:
    run(["shell", "input", "tap", str(int(x)), str(int(y))], serial=serial, runner=runner)


def swipe(serial: str, x1: int, y1: int, x2: int, y2: int, ms: int = 300, runner: Runner = subprocess.run) -> None:
    run(["shell", "input", "swipe", *(str(int(v)) for v in (x1, y1, x2, y2, ms))], serial=serial, runner=runner)


def wake(serial: str, runner: Runner = subprocess.run) -> None:
    """Wake the screen and ask Android to drop the lock screen. A trusted (Smart Lock) phone opens; a locked one stays on its lock screen."""
    keyevent(serial, "KEYCODE_WAKEUP", runner)
    run(["shell", "wm", "dismiss-keyguard"], serial=serial, runner=runner, lenient=True)


def keyevent(serial: str, key: str, runner: Runner = subprocess.run) -> None:
    run(["shell", "input", "keyevent", key], serial=serial, runner=runner)


def input_text(serial: str, text: str, runner: Runner = subprocess.run) -> None:
    """``input text`` takes ASCII only, with %s for a space. Anything else is refused, not mangled."""
    if not text.isascii() or not text.isprintable():
        raise AppDriverError("invalid", "only plain ASCII text can be typed into a phone this way")
    run(["shell", "input", "text", shlex.quote(text.replace(" ", "%s"))], serial=serial, runner=runner)


def launch(serial: str, package: str, runner: Runner = subprocess.run) -> None:
    package = check_package(package)
    # monkey exits non-zero on some phones even when the app starts, so the caller checks what is in front instead
    run(["shell", "monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1", ">/dev/null", "2>&1;", "true"],
        serial=serial, runner=runner)


def view_url(serial: str, url: str, package: str, runner: Runner = subprocess.run) -> None:
    """Open an https address in one app with a single intent."""
    package = check_package(package)
    if not url.startswith("https://") or any(c in url for c in " \n\r'\"`$\\;|&<>"):
        raise AppDriverError("invalid", "only a plain https address can be opened")
    extra = ["--es", "com.android.browser.application_id", "dourmouse"] if package == "com.android.chrome" else []
    # the application id makes Chrome reuse the one tab Dourmouse opened instead of adding a tab per search
    run(["shell", "am", "start", "-a", "android.intent.action.VIEW", "-d", shlex.quote(url), "-p", package, *extra], serial=serial, runner=runner)


def third_party_packages(serial: str, runner: Runner = subprocess.run) -> list[str]:
    out = run(["shell", "pm", "list", "packages", "-3"], serial=serial, runner=runner)
    return sorted(line.split(":", 1)[1].strip() for line in out.splitlines() if line.startswith("package:"))
