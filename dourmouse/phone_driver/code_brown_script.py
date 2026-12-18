#!/usr/bin/env python3
"""code_brown: remove two named Instagram chats from the phone DM list, fast.

  code_brown.sh            real run: presses Remove only after the dialog is verified
  code_brown.sh --dry      stops at the Remove dialog and presses Back instead (tests)

Rules: exact list-name match only; skips absent or duplicated names; never opens a chat; the phone is not restarted.
Checks use the uiautomator2 helper on the phone (about 0.2s per screen check); taps are plain `input` commands.
"""
import json, os, re, subprocess, sys, time

# The two chat names and the phone address come from a local, untracked config file
# (see code_brown.example.json). No environment override for the names, so this can never
# act on any other chat.
CONFIG = os.environ.get("DOURMOUSE_CODE_BROWN_CONFIG") or os.path.expanduser("~/Documents/DOURMOUSE/.code_brown.json")
try:
    _cfg = json.load(open(CONFIG))
    NAMES = [n for n in _cfg["chat_names"] if n][:2]
    PHONE_HOST = _cfg["phone_host"]
    assert NAMES and PHONE_HOST
except Exception as exc:
    print(f"code brown config missing or invalid ({CONFIG}): {exc}"); sys.exit(4)
DRY = "--dry" in sys.argv
IG = "com.instagram.android"
os.environ.setdefault("ANDROID_ADB_SERVER_PORT", "5038")
os.environ.setdefault("U2_APK_PATH", "/data/local/tmp/dmhelper.apk")
T0 = time.time()
def now(): return round(time.time() - T0, 2)

def find_serial():
    out = subprocess.run(["adb", "devices"], capture_output=True, text=True).stdout
    m = re.search(r"(%s:\d+)\tdevice" % re.escape(PHONE_HOST), out)
    return m.group(1) if m else None

serial = find_serial()
if not serial:
    print("phone not reachable over adb; nothing done"); sys.exit(2)
import uiautomator2 as u2
d = u2.connect(serial)

def sh(cmd):
    r = d.shell(cmd, timeout=20)          # run exactly once
    return getattr(r, 'output', r)
def dump(): return d.dump_hierarchy()
def attr(n, a):
    m = re.search(r' %s="([^"]*)"' % a, n); return m.group(1) if m else ""
def nodes(x): return re.findall(r"<node [^>]*>", x)
def bounds(n): return list(map(int, re.findall(r"\d+", attr(n, "bounds"))))

def chat_rows(x):
    """(name, y1) of chat-name TextViews: x0 == 252, skipping the preview line under each name."""
    tv = sorted([(bounds(n)[1], attr(n, "text")) for n in nodes(x)
                 if attr(n, "class").endswith("TextView") and attr(n, "text") and bounds(n)[0] == 252])
    out, last = [], -999
    for y, t in tv:
        if out and y - last < 100: continue
        out.append((t, y)); last = y
    return out

def wait_for(pred, timeout):
    end = time.time() + timeout; x = ""
    while time.time() < end:
        x = dump()
        if pred(x): return x
    return None

def tap(x, y): sh(f"input tap {x} {y}")
def back(): sh("input keyevent 4")

report = []
sh(f"am start -a android.intent.action.VIEW -d instagram://direct-inbox -p {IG} >/dev/null 2>&1")
x = wait_for(lambda x: len(chat_rows(x)) >= 2, 12)
if not x:
    print("inbox not ready; nothing done"); sh(f"am force-stop {IG}"); sys.exit(3)
rows = chat_rows(x)
print(f"[{now()}s] inbox ready, {len(rows)} rows visible")
targets = []
for name in NAMES:
    ys = [y for n, y in rows if n == name]
    if not ys: report.append(f"SKIP_ABSENT {name}")
    elif len(ys) > 1: report.append(f"SKIP_DUPLICATE {name}")
    else: targets.append((ys[0], name))
for y1, name in sorted(targets, reverse=True):          # lower rows first so upper rows do not move
    py = y1 + 46
    sh(f"input swipe 600 {py} 600 {py} 800")
    x = wait_for(lambda x: "context_menu_item_label" in x, 3)
    mb = None
    if x:
        for n in nodes(x):
            if attr(n, "text") == "Delete" and "context_menu_item_label" in n: mb = bounds(n)
        still = (name, y1) in chat_rows(x)
    if not x or not mb or not still:
        back(); report.append(f"ABORT_NOMENU {name}"); continue
    tap((mb[0] + mb[2]) // 2, (mb[1] + mb[3]) // 2)
    x = wait_for(lambda x: "igds_alert_dialog_primary_button" in x, 3)
    ok = False
    if x:
        pb = cb = None; head = ptxt = ctxt = ""
        for n in nodes(x):
            if "igds_alert_dialog_primary_button" in n: pb, ptxt = bounds(n), attr(n, "text")
            if "igds_alert_dialog_cancel_button" in n: cb, ctxt = bounds(n), attr(n, "text")
            if "igds_alert_dialog_headline" in n: head = attr(n, "text")
        ok = bool(pb and cb and head == "Remove this chat from your inbox?" and ptxt == "Remove" and ctxt == "Cancel" and pb[3] <= cb[1] + 1)
    if not ok:
        back(); report.append(f"ABORT_DIALOG {name}"); continue
    if DRY:
        back(); report.append(f"DRYRUN_AT_REMOVE_DIALOG_OK {name} (Back pressed, Remove not pressed)")
    else:
        tap((pb[0] + pb[2]) // 2, (pb[1] + pb[3]) // 2)
        x = wait_for(lambda x: "igds_alert_dialog_primary_button" not in x and name not in [n for n, _ in chat_rows(x)], 4)
        report.append(f"REMOVED {name}" if x else f"REMOVE_PRESSED_BUT_STILL_LISTED {name}")
    print(f"[{now()}s] {report[-1]}")
sh(f"am force-stop {IG}")
print("\n".join(report)); print(f"ELAPSED_SECONDS {now()} (mode={'dry' if DRY else 'real'})")
