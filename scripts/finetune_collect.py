"""Collect real masked traces by driving the phone through harmless, read-only tasks (owner-approved run).

Uses the same traced phone tools the model uses, so every act writes one masked step (finetune.trace). Never sends,
deletes, buys or changes settings; types only search words and scratch-note text; stops on a lock screen or the kill
switch. Run only when nothing else is driving the phone.

    .venv/bin/python scripts/finetune_collect.py --per-app 30 [--only chrome,notes,files,messaging,classroom]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dourmouse.finetune import trace  # noqa: E402
from dourmouse.phone_driver import tools  # noqa: E402

SITES = ["example.com", "https://en.wikipedia.org/wiki/Moon", "https://en.wikipedia.org/wiki/Tea", "https://en.wikipedia.org/wiki/Bicycle",
         "https://en.wikipedia.org/wiki/Mount_Everest", "https://www.bbc.com/news", "https://news.ycombinator.com", "https://www.python.org",
         "https://developer.mozilla.org", "https://www.nasa.gov", "https://en.wikipedia.org/wiki/Jupiter", "https://www.gutenberg.org",
         "https://en.wikipedia.org/wiki/Chess", "https://www.w3.org", "https://en.wikipedia.org/wiki/Coffee"]
QUERIES = ["weather in Dubai", "how tall is Mount Everest", "python list sort example", "boiling point of water", "who wrote Hamlet",
           "capital of Australia", "tea brewing time", "moon distance from earth", "chess opening basics", "how many days in a leap year"]
FOLDERS = ["Downloads", "Images", "Documents", "Audio", "Videos", "Recent"]
NOTE_TEXT = ["trace scratch note", "scratch test list", "test note one", "sample text for tracing", "temp scratch"]
REF = re.compile(r"\b([wn]\d+)\b")
LOG: list[dict] = []
H = {s.name: s.handler for s in tools.build_phone_driver_tools()}


def call(name: str, **args) -> str:
    out = H[name](args)
    low = out.lower()
    if "lock screen" in low:
        raise SystemExit("phone is locked: stopping")
    if "kill switch" in low and "engaged" in low:
        raise SystemExit("kill switch engaged: stopping")
    return out


def first_ref(screen_text: str, kind: str = "w") -> str | None:
    for m in REF.finditer(screen_text):
        if m.group(1).startswith(kind):
            return m.group(1)
    return None


def task(app: str, goal: str, fn) -> None:
    trace.new_task()
    trace.set_goal(goal)
    t0 = time.time()
    ok, err = True, ""
    try:
        fn()
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        ok, err = False, f"{type(exc).__name__}: {exc}"[:160]
    try:
        call("phone_driver_key", key="home")
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001
        pass
    LOG.append({"app": app, "goal": goal, "ok": ok, "err": err, "s": round(time.time() - t0, 1)})
    print(app, goal, "ok" if ok else f"FAIL {err}", flush=True)


def chrome(i: int) -> None:
    kind = i % 3
    if kind == 0:
        site = SITES[i % len(SITES)]
        task("chrome", "read_page", lambda: (call("phone_driver_open_url", url=site), call("phone_driver_screen"), call("phone_driver_scroll", direction="down")))
    elif kind == 1:
        q = QUERIES[i % len(QUERIES)]

        def go():
            call("phone_driver_search", query=q)
            ref = first_ref(call("phone_driver_screen"))
            if ref:
                call("phone_driver_click", target=ref)
                call("phone_driver_screen")
        task("chrome", "search_and_open", go)
    else:
        site = SITES[(i * 2) % len(SITES)]
        task("chrome", "open_and_wait", lambda: (call("phone_driver_open_url", url=site), call("phone_driver_wait_for", text="the", timeout=8), call("phone_driver_screen"), call("phone_driver_scroll", direction="down", amount=0.5), call("phone_driver_scroll", direction="up", amount=0.5)))


def notes(i: int) -> None:
    if i % 4 == 0:
        text = NOTE_TEXT[(i // 4) % len(NOTE_TEXT)] + f" {i}"

        def go():
            call("phone_driver_open", package="notes")
            call("phone_driver_screen")
            for cand in ("New note", "Add", "Create", "+"):
                if call("phone_driver_click", target=cand).startswith("DONE"):
                    break
            call("phone_driver_screen")
            call("phone_driver_type_text", text=text)
            call("phone_driver_screen")
        task("notes", "create_scratch_note", go)
    else:
        def go():
            call("phone_driver_open", package="notes")
            call("phone_driver_screen")
            call("phone_driver_scroll", direction="down")
            call("phone_driver_screen")
        task("notes", "browse_notes", go)


def files(i: int) -> None:
    folder = FOLDERS[i % len(FOLDERS)]

    def go():
        call("phone_driver_open", package="files")
        call("phone_driver_screen")
        call("phone_driver_click", target=folder)
        call("phone_driver_screen")
        call("phone_driver_scroll", direction="down")
        call("phone_driver_key", key="back")
    task("files", f"browse_{folder.lower()}", go)


def messaging(i: int) -> None:
    def go():
        call("phone_driver_open", package="instagram")
        call("phone_driver_screen")
        call("phone_driver_scroll", direction="down")
        call("phone_driver_screen")
    task("messaging", "browse_social_app", go)


def classroom(i: int) -> None:
    def go():
        call("phone_driver_open_url", url="https://classroom.google.com")
        call("phone_driver_screen")
        call("phone_driver_scroll", direction="down")
    task("classroom", "open_classroom", go)


RUN = {"chrome": chrome, "notes": notes, "files": files, "messaging": messaging, "classroom": classroom}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-app", type=int, default=30)
    ap.add_argument("--only", default=",".join(RUN))
    ap.add_argument("--log", default="")
    a = ap.parse_args()
    try:
        for i in range(a.per_app):
            for name in a.only.split(","):
                RUN[name](i)
    except SystemExit as exc:
        print("STOPPED:", exc, flush=True)
    finally:
        if a.log:
            Path(a.log).write_text(json.dumps(LOG, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
