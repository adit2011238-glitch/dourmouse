"""Apps screen engine: list every installed Mac app, launch one, find its window, and send the owner's clicks,
scrolls and keys to it.

The Apps screen shows the app's live window inside Dourmouse (Electron captures it) and sends the owner's input
back here. Everything that decides something is a plain function so it is unit-tested without a Mac; the
Quartz and AppKit calls are thin and load lazily. Sending input needs the Accessibility permission, the same one
app driving uses.
"""

from __future__ import annotations

import contextlib
import plistlib
import subprocess
import time
from pathlib import Path
from typing import Any

APP_DIRS = ("/Applications", "/System/Applications", "~/Applications")
MIN_WINDOW = 80  # a window smaller than this in either direction is a helper, not the app
MAX_TEXT = 500

# macOS virtual key codes for the keys a person presses that are not text.
KEY_CODES = {
    "enter": 36, "return": 36, "tab": 48, "space": 49, "backspace": 51, "delete": 117, "escape": 53,
    "left": 123, "right": 124, "down": 125, "up": 126, "home": 115, "end": 119, "pageup": 116, "pagedown": 121,
}
MODIFIERS = ("shift", "control", "alt", "meta")


class AppViewError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


# ---- pure parts -----------------------------------------------------------------------------------------------

def read_app(bundle: Path) -> dict[str, Any] | None:
    """One .app folder to {name, bundle_id, path}, or None for a background-only helper or an unreadable one."""
    try:
        with (bundle / "Contents" / "Info.plist").open("rb") as fh:
            info = plistlib.load(fh)
    except Exception:  # noqa: BLE001 - one unreadable or malformed Info.plist (expat errors included) hides that app only
        return None
    if not isinstance(info, dict) or info.get("LSUIElement") in (True, 1, "1") or info.get("LSBackgroundOnly") in (True, 1, "1"):
        return None
    name = str(info.get("CFBundleDisplayName") or info.get("CFBundleName") or bundle.stem).strip() or bundle.stem
    return {"name": name, "bundle_id": str(info.get("CFBundleIdentifier") or ""), "path": str(bundle)}


def scan_apps(dirs: tuple[str, ...] | list[str] = APP_DIRS) -> list[dict[str, Any]]:
    """Every user-facing app in the folders, one level of subfolder deep (Utilities), sorted by name, no repeats."""
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for raw in dirs:
        root = Path(raw).expanduser()
        try:
            entries = sorted(root.iterdir())
        except OSError:
            continue
        candidates: list[Path] = []
        for e in entries:
            if e.suffix == ".app":
                candidates.append(e)
            elif e.is_dir() and not e.name.startswith("."):
                with contextlib.suppress(OSError):
                    candidates.extend(sorted(s for s in e.iterdir() if s.suffix == ".app"))
        for bundle in candidates:
            app = read_app(bundle)
            if not app:
                continue
            key = app["bundle_id"] or app["path"]
            if key in seen:
                continue
            seen.add(key)
            out.append(app)
    return sorted(out, key=lambda a: a["name"].lower())


def pick_window(windows: list[dict[str, Any]], pid: int) -> dict[str, Any] | None:
    """The app's main window from CGWindowListCopyWindowInfo rows: normal layer, on screen, big enough; the largest
    wins (the list is front to back, so a tie goes to the front one)."""
    best: dict[str, Any] | None = None
    best_area = 0.0
    for w in windows:
        if int(w.get("kCGWindowOwnerPID", -1)) != int(pid) or int(w.get("kCGWindowLayer", 1)) != 0:
            continue
        if not w.get("kCGWindowIsOnscreen", True):
            continue
        b = w.get("kCGWindowBounds") or {}
        width, height = float(b.get("Width", 0)), float(b.get("Height", 0))
        if width < MIN_WINDOW or height < MIN_WINDOW:
            continue
        if width * height > best_area:
            best_area = width * height
            best = {"window_id": int(w["kCGWindowNumber"]), "title": str(w.get("kCGWindowName") or ""),
                    "x": float(b.get("X", 0)), "y": float(b.get("Y", 0)), "width": width, "height": height}
    return best


def clamp01(value: Any) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise AppViewError(400, "position must be a number") from None
    if v != v:  # NaN
        raise AppViewError(400, "position must be a number")
    return min(1.0, max(0.0, v))


def to_global(win: dict[str, Any], fx: Any, fy: Any) -> tuple[float, float]:
    """A spot inside the window as fractions (0 to 1, from the top left) to the screen point macOS expects."""
    return win["x"] + clamp01(fx) * win["width"], win["y"] + clamp01(fy) * win["height"]


def parse_input(body: dict[str, Any]) -> dict[str, Any]:
    """Validate one input request; returns the cleaned request. kinds: click, move, drag, scroll, key, text."""
    kind = str(body.get("kind") or "")
    if kind not in ("click", "move", "down", "up", "drag", "scroll", "key", "text"):
        raise AppViewError(400, f"unknown input kind: {kind or 'none'}")
    out: dict[str, Any] = {"kind": kind}
    if kind in ("click", "move", "down", "up", "drag", "scroll"):
        out["fx"], out["fy"] = clamp01(body.get("x")), clamp01(body.get("y"))
    if kind in ("click", "down", "up", "drag"):
        button = str(body.get("button") or "left")
        if button not in ("left", "right"):
            raise AppViewError(400, "button must be left or right")
        out["button"] = button
        out["count"] = 2 if body.get("count") == 2 else 1
    if kind == "scroll":
        try:
            out["dx"], out["dy"] = int(body.get("dx") or 0), int(body.get("dy") or 0)
        except (TypeError, ValueError):
            raise AppViewError(400, "scroll amounts must be whole numbers") from None
        out["dx"], out["dy"] = max(-2000, min(2000, out["dx"])), max(-2000, min(2000, out["dy"]))
    mods = body.get("modifiers") or []
    if not isinstance(mods, list) or any(m not in MODIFIERS for m in mods):
        raise AppViewError(400, "modifiers must be a list of shift, control, alt, meta")
    out["modifiers"] = sorted(set(mods))
    if kind == "key":
        key = str(body.get("key") or "").lower()
        if key not in KEY_CODES and len(key) != 1:
            raise AppViewError(400, f"unknown key: {key or 'none'}")
        out["key"] = key
    if kind == "text":
        text = body.get("text")
        if not isinstance(text, str) or not text:
            raise AppViewError(400, "text must be a non-empty string")
        out["text"] = text[:MAX_TEXT]
    return out


# ---- macOS parts ----------------------------------------------------------------------------------------------

def _quartz():
    try:
        import Quartz
    except ImportError as exc:  # pragma: no cover - only without pyobjc
        raise AppViewError(503, "This needs the Mac app (pyobjc is missing)") from exc
    return Quartz


_ICONS: dict[tuple[str, float], str] = {}


def icon_data_url(path: str, size: int = 128) -> str:
    """The app's real Finder icon (asset-catalog icons included) as a PNG data URL, or "" when it cannot be read."""
    import base64

    try:
        mtime = Path(path).stat().st_mtime
    except OSError:
        return ""
    key = (path, mtime)
    if key in _ICONS:
        return _ICONS[key]
    out = ""
    try:
        from AppKit import (
            NSBitmapImageFileTypePNG,
            NSBitmapImageRep,
            NSCompositingOperationSourceOver,
            NSDeviceRGBColorSpace,
            NSGraphicsContext,
            NSWorkspace,
        )

        img = NSWorkspace.sharedWorkspace().iconForFile_(path)
        rep = NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(
            None, size, size, 8, 4, True, False, NSDeviceRGBColorSpace, 0, 0)
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.setCurrentContext_(NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep))
        img.drawInRect_fromRect_operation_fraction_(((0, 0), (size, size)), ((0, 0), img.size()), NSCompositingOperationSourceOver, 1.0)
        NSGraphicsContext.restoreGraphicsState()
        data = rep.representationUsingType_properties_(NSBitmapImageFileTypePNG, {})
        out = "data:image/png;base64," + base64.b64encode(bytes(data)).decode("ascii")
    except Exception:  # noqa: BLE001 - a missing icon is a letter tile, never an error
        out = ""
    _ICONS[key] = out
    return out


def list_windows() -> list[dict[str, Any]]:
    Q = _quartz()
    rows = Q.CGWindowListCopyWindowInfo(Q.kCGWindowListOptionOnScreenOnly | Q.kCGWindowListExcludeDesktopElements, Q.kCGNullWindowID)
    return [dict(r) for r in (rows or [])]


def find_window(pid: int) -> dict[str, Any] | None:
    return pick_window(list_windows(), pid)


def pid_by_path(path: str) -> int | None:
    """Pid of the process running out of this .app bundle, from the process table.

    NSWorkspace.runningApplications is cached per run loop and goes stale in a
    long-lived server process that has none, so a freshly opened app is never seen.
    """
    if not path:
        return None
    root = path.rstrip("/") + "/Contents/MacOS/"
    try:
        out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        pid_s, _, cmd = line.strip().partition(" ")
        if cmd.startswith(root) and pid_s.isdigit():
            return int(pid_s)
    return None


def pid_for(bundle_id: str, path: str = "") -> int | None:
    found = pid_by_path(path)
    if found:
        return found
    from AppKit import NSWorkspace
    for app in NSWorkspace.sharedWorkspace().runningApplications():
        if app.activationPolicy() != 0:
            continue
        if bundle_id and str(app.bundleIdentifier() or "") == bundle_id:
            return int(app.processIdentifier())
        if path and app.bundleURL() is not None and str(app.bundleURL().path()).rstrip("/") == path.rstrip("/"):
            return int(app.processIdentifier())
    return None


def launch(path: str, bundle_id: str = "", wait: float = 8.0) -> dict[str, Any]:
    """Open the app if it is closed, bring it forward, and wait for its window. Returns {pid, window}."""
    app_path = Path(path)
    if app_path.suffix != ".app" or not app_path.is_dir():
        raise AppViewError(404, "That app is not installed here")
    subprocess.run(["open", "-a", str(app_path)], check=False, capture_output=True, timeout=15)
    deadline = time.monotonic() + wait
    pid = None
    while time.monotonic() < deadline:
        pid = pid_for(bundle_id, str(app_path))
        if pid:
            win = find_window(pid)
            if win:
                return {"pid": pid, "window": win}
        time.sleep(0.25)
    if pid:
        raise AppViewError(409, "The app is open but has no window yet. Open one in the app, then try again")
    raise AppViewError(504, "The app did not start")


def _trusted() -> bool:
    try:
        import ApplicationServices as AS
        return bool(AS.AXIsProcessTrusted())
    except Exception:  # noqa: BLE001 - a probe answers, it never crashes the caller
        return False


def _post(pid: int, event: Any) -> None:
    _quartz().CGEventPostToPid(pid, event)


def _flags(mods: list[str]) -> int:
    Q = _quartz()
    table = {"shift": Q.kCGEventFlagMaskShift, "control": Q.kCGEventFlagMaskControl, "alt": Q.kCGEventFlagMaskAlternate, "meta": Q.kCGEventFlagMaskCommand}
    flags = 0
    for m in mods:
        flags |= table[m]
    return flags


def send_input(pid: int, req: dict[str, Any]) -> dict[str, Any]:
    """Deliver one validated input request to the app's process. Needs Accessibility."""
    Q = _quartz()
    if not _trusted():
        raise AppViewError(503, "Allow Dourmouse in System Settings > Privacy & Security > Accessibility, then reopen it")
    win = find_window(pid)
    if not win:
        raise AppViewError(409, "The app's window is gone")
    kind = req["kind"]
    flags = _flags(req["modifiers"])
    if kind in ("click", "move", "down", "up", "drag", "scroll"):
        x, y = to_global(win, req["fx"], req["fy"])
        pt = (x, y)
    if kind in ("click", "down", "up", "drag"):
        left = req["button"] == "left"
        btn = Q.kCGMouseButtonLeft if left else Q.kCGMouseButtonRight
        down_t = Q.kCGEventLeftMouseDown if left else Q.kCGEventRightMouseDown
        up_t = Q.kCGEventLeftMouseUp if left else Q.kCGEventRightMouseUp
        drag_t = Q.kCGEventLeftMouseDragged if left else Q.kCGEventRightMouseDragged
        steps = {"click": [down_t, up_t], "down": [down_t], "up": [up_t], "drag": [drag_t]}[kind]
        for n in range(req["count"] if kind == "click" else 1):
            for t in steps:
                ev = Q.CGEventCreateMouseEvent(None, t, pt, btn)
                Q.CGEventSetIntegerValueField(ev, Q.kCGMouseEventClickState, n + 1)
                Q.CGEventSetFlags(ev, flags)
                _post(pid, ev)
    elif kind == "move":
        _post(pid, Q.CGEventCreateMouseEvent(None, Q.kCGEventMouseMoved, pt, Q.kCGMouseButtonLeft))
    elif kind == "scroll":
        _post(pid, Q.CGEventCreateMouseEvent(None, Q.kCGEventMouseMoved, pt, Q.kCGMouseButtonLeft))
        ev = Q.CGEventCreateScrollWheelEvent(None, Q.kCGScrollEventUnitPixel, 2, req["dy"], req["dx"])
        Q.CGEventSetFlags(ev, flags)
        _post(pid, ev)
    elif kind == "key":
        key = req["key"]
        code = KEY_CODES.get(key)
        if code is None:
            code = _char_code(key)
        for down in (True, False):
            ev = Q.CGEventCreateKeyboardEvent(None, code, down)
            Q.CGEventSetFlags(ev, flags)
            _post(pid, ev)
    elif kind == "text":
        for ch in req["text"]:
            for down in (True, False):
                ev = Q.CGEventCreateKeyboardEvent(None, 0, down)
                Q.CGEventKeyboardSetUnicodeString(ev, len(ch), ch)
                _post(pid, ev)
    return {"ok": True, "window": win}


# US layout virtual key codes for single characters (shortcuts like meta+c need a real code, not unicode text).
_CHAR_CODES = dict(zip("asdfhgzxcvbqweryt", [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 11, 12, 13, 14, 15, 16, 17], strict=True))
_CHAR_CODES.update({"1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25, "7": 26, "-": 27, "8": 28, "0": 29,
                    "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42,
                    ",": 43, "/": 44, "n": 45, "m": 46, ".": 47, "`": 50})


def _char_code(ch: str) -> int:
    code = _CHAR_CODES.get(ch)
    if code is None:
        raise AppViewError(400, f"cannot press {ch!r} as a key; type it as text")
    return code
