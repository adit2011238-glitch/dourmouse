"""Collect masked traces for the desktop Browser page by driving a SEPARATE headless Chrome, never the owner's tab.

Safe by construction (all four are checked, not assumed):
  * background only: the Electron pane variables are removed before the browser module loads, so it launches its own
    headless Chrome with a fresh, logged-out profile. Nothing opens on screen, the pane and the signed-in Dourmouse
    Chrome are never touched. The run aborts if the engine is anything but ``headless``.
  * public pages only: every address must be on SITES below AND pass ``denylist.denied`` (banking, mail, Google
    account, brokers, logins, local and tailnet addresses). A page that redirects onto a denied address ends the task.
  * harmless acts only: open, read, search, click links, back, scroll keys, and fill forms with dummy values. It never
    submits a form, never presses Enter in a form (only in a search box), never signs in, buys, sends or downloads.
  * masked: steps go through ``finetune.trace`` (typed text is recorded as its length only).

    nice -n 19 .venv/bin/python scripts/finetune_collect_browser.py --tasks 100 [--kinds search_site,read_page] [--log out.json]

Stop at any time with Ctrl-C, SIGTERM, or by creating ``<user_config_dir>/finetune/STOP`` (or the file named by
``DOURMOUSE_STOP_FILE``). To run several workers at once give each its own ``DOURMOUSE_CONFIG_DIR`` and the same
``DOURMOUSE_TRACE_SALT``, then pass their steps files to ``python -m dourmouse.finetune build --extra``.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import signal
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

for _k in ("DOURMOUSE_ELECTRON_CDP_PORT", "DOURMOUSE_ELECTRON_PANE_PORT"):  # never the owner's pane
    os.environ.pop(_k, None)
os.environ["DOURMOUSE_BROWSER_HEADLESS"] = "1"

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dourmouse import browser_agent as B  # noqa: E402
from dourmouse.finetune import denylist, trace  # noqa: E402

#: Public, logged-out pages. kind -> start addresses.
ARTICLES = [f"https://en.wikipedia.org/wiki/{t}" for t in (
    "Moon", "Tea", "Bicycle", "Mount_Everest", "Jupiter", "Chess", "Coffee", "Volcano", "Octopus", "Printing_press",
    "Lighthouse", "Glacier", "Honey", "Bridge", "Telescope", "Violin", "Rainforest", "Compass", "Saturn", "Clock")]
HOMES = ["https://example.com", "https://www.python.org", "https://developer.mozilla.org", "https://www.nasa.gov",
         "https://www.gutenberg.org", "https://www.w3.org", "https://news.ycombinator.com", "https://www.bbc.com/news",
         "https://en.wikipedia.org", "https://www.wikipedia.org", "https://commons.wikimedia.org", "https://archive.org",
         "https://www.openstreetmap.org", "https://stackoverflow.com", "https://www.rust-lang.org", "https://go.dev"]
FORMS = ["https://httpbin.org/forms/post", "https://www.selenium.dev/selenium/web/web-form.html"]
QUERIES = ["boiling point of water", "how tall is Mount Everest", "capital of Australia", "tea brewing time", "moon distance from earth",
           "chess opening basics", "who wrote Hamlet", "how many days in a leap year", "python list sort example", "history of the bicycle",
           "largest volcano", "how do lighthouses work", "what is a glacier", "speed of sound", "how honey is made"]
DUMMY = ["Test Person", "tester@example.com", "555 0100", "scratch note", "hello", "sample text"]

#: Never click a link or button whose label says one of these.
AVOID = re.compile(r"(?i)\b(log ?in|sign ?(in|up)|register|subscribe|donate|buy|shop|cart|checkout|pay|download|install|share|submit|"
                   r"send|delete|remove|account|contact|upload|create account|accept all|reject all|cookie|privacy|terms)\b")
ELEMENT = re.compile(r"""^-\s+(e\d+)\s+\[([^\]]+)\]\s+(['"])(.*?)\3""", re.M)
TASKS: dict[str, "callable"] = {}
LOG: list[dict] = []
_STOP = False
STOP_FILE = trace.trace_path().parent / "STOP"


class Abort(Exception):
    pass


def _sig(*_a) -> None:
    global _STOP
    _STOP = True


def pause(lo: float = 1.2, hi: float = 2.8) -> None:
    time.sleep(random.uniform(lo, hi))


def check_stop() -> None:
    extra = os.environ.get("DOURMOUSE_STOP_FILE", "")
    if _STOP or STOP_FILE.exists() or (extra and Path(extra).exists()):
        raise SystemExit("stop requested")


def call(fn, **args) -> str:
    check_stop()
    out = fn(args)
    low = out.lower()
    if low.startswith(("confirmation required",)):
        raise Abort("needs the owner's approval: not approved by the collector")
    if low.startswith(("error", "refused", "browser launch failed", "browser context failed", "not configured")):
        raise Abort(out[:120])
    return out


def snap() -> tuple[str, list[tuple[str, str, str]], str]:
    """(raw summary, [(ref, role, label)], page address). Aborts when the page is not allowed or the engine is not headless."""
    out = call(B.browser_snapshot)
    if B._PAGE_MODE != "headless" or B._SIGNED_IN:
        raise SystemExit(f"engine is {B._PAGE_MODE!r}, signed_in={B._SIGNED_IN}: this collector must use the headless Chrome only")
    m = re.search(r"^URL:\s*(\S+)", out, re.M)
    url = m.group(1) if m else ""
    if denylist.denied(url):
        raise Abort("landed on a denied page")
    return out, [(a, b.lower(), d) for a, b, _q, d in ELEMENT.findall(out)], url


GOAL = ""


def aim(target: str) -> None:
    """Say what the next act is aimed at. The goal text is masked like page labels, so a link named here gets the same
    placeholder as that link on the screen."""
    trace.set_goal(GOAL, target)


def pick(els, roles: tuple[str, ...], rng: random.Random) -> tuple[str, str] | None:
    cands = [(r, label) for r, role, label in els if role.split(":")[0] in roles and label and 2 < len(label) < 60 and not AVOID.search(label)
             and not label.startswith("/") and "unlabeled" not in label]
    return rng.choice(cands) if cands else None


def click_some(els, roles: tuple[str, ...], rng: random.Random, tries: int = 3) -> bool:
    """Click one link or button. A covered or refused element is skipped (its failed step is traced as failed)."""
    for _ in range(tries):
        hit = pick(els, roles, rng)
        if not hit:
            return False
        r, label = hit
        try:
            aim(label)
            call(B.browser_click, target=r)
            pause(2.0, 3.5)
            return True
        except Abort:
            raise
        except SystemExit:
            raise
        except Exception:  # noqa: BLE001 - covered, stale or refused: try another one
            els = [e for e in els if e[0] != r]
    return False


def box(els) -> tuple[str, str] | None:
    for r, role, label in els:
        if role in ("input:search", "input:text", "textarea") or "search" in label.lower() and role.startswith("input"):
            return r, label
    return None


def task(kind: str):
    def deco(fn):
        TASKS[kind] = fn
        return fn
    return deco


def start(kind: str, goal: str, url: str) -> None:
    if not url.startswith("https://") or denylist.denied(url) or not any(url.startswith(s) for s in ALLOWED_PREFIXES):
        raise Abort(f"address not allowed: {urlparse(url).netloc}")
    global GOAL
    GOAL = goal
    trace.new_task()
    aim(url)
    call(B.browser_open, url=url)
    pause()


@task("search_site")
def search_site(rng: random.Random) -> None:
    start("search_site", "search_and_open", rng.choice(["https://en.wikipedia.org", "https://www.wikipedia.org", "https://duckduckgo.com", "https://developer.mozilla.org"]))
    _, els, _ = snap()
    found = box(els)
    if not found:
        raise Abort("no search box")
    aim(found[1])
    call(B.browser_fill, target=found[0], value=rng.choice(QUERIES))
    pause(0.5, 1.2)
    _, els, _ = snap()
    button = next((r for r, role, label in els if role == "button" and label.strip().lower() == "search"), None)
    if button:
        aim("Search")
        call(B.browser_click, target=button)
    else:
        aim("Enter")
        call(B.browser_press, key="Enter")
    pause(2.0, 3.5)
    _, els, _ = snap()
    if click_some(els, ("a",), rng):
        snap()


@task("search_query")
def search_query(rng: random.Random) -> None:
    """The model opens a results page directly (a search address), then reads it and opens one result."""
    q = rng.choice(QUERIES).replace(" ", "+")
    start("search_query", "search_and_open", "https://duckduckgo.com/?q=" + q)
    _, els, _ = snap()
    if click_some(els, ("a",), rng):
        snap()


@task("open_site")
def open_site(rng: random.Random) -> None:
    start("open_site", "open_site", rng.choice(HOMES))
    _, els, _ = snap()
    if click_some(els, ("a", "button"), rng):
        snap()
        if rng.random() < 0.5:
            call(B.browser_back)
            pause()
            snap()


@task("read_page")
def read_page(rng: random.Random) -> None:
    start("read_page", "read_page", rng.choice(ARTICLES))
    snap()
    for _ in range(rng.choice([1, 2, 3])):
        key = rng.choice(["PageDown", "PageDown", "End", "Space"])
        aim(key)
        call(B.browser_press, key=key)
        pause(0.8, 1.6)
        _, els, _ = snap()
    if rng.random() < 0.6:
        if click_some(els, ("a",), rng):
            snap()


@task("fill_form")
def fill_form(rng: random.Random) -> None:
    start("fill_form", "fill_form", rng.choice(FORMS))
    _, els, _ = snap()
    fields = [(r, label) for r, role, label in els if role in ("input:text", "input:email", "input:tel", "textarea") and label]
    for ref, label in fields[: rng.choice([1, 2, 3])]:
        aim(label)
        call(B.browser_fill, target=ref, value=rng.choice(DUMMY))  # fill only; the form is never submitted
        pause(0.4, 1.0)
    snap()


@task("hop_two_sites")
def hop_two_sites(rng: random.Random) -> None:
    a, b = rng.sample(HOMES, 2)
    start("hop_two_sites", "compare_sites", a)
    snap()
    aim(b)
    call(B.browser_open, url=b)
    pause()
    snap()
    call(B.browser_back)
    pause()
    snap()


ALLOWED_PREFIXES = tuple(sorted(set(ARTICLES + HOMES + FORMS + ["https://duckduckgo.com"])))
PLAN = {"search_site": 90, "search_query": 60, "open_site": 100, "read_page": 100, "fill_form": 60, "hop_two_sites": 40}  # = 450 tasks, see the scope doc


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tasks", type=int, default=20, help="tasks to run, split by PLAN weights")
    ap.add_argument("--kinds", default=",".join(TASKS))
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--max-minutes", type=float, default=0)
    ap.add_argument("--log", default="")
    ap.add_argument("--dry-run", action="store_true", help="print the plan and the deny-list check, open nothing")
    a = ap.parse_args()
    kinds = [k for k in a.kinds.split(",") if k in TASKS]
    rng = random.Random(a.seed)
    sched = rng.choices(kinds, weights=[PLAN[k] for k in kinds], k=a.tasks)
    if a.dry_run:
        bad = [u for u in ALLOWED_PREFIXES if denylist.denied(u)]
        print(json.dumps({"tasks": {k: sched.count(k) for k in kinds}, "addresses": len(ALLOWED_PREFIXES), "denied_addresses": bad}, indent=1))
        return 1 if bad else 0
    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)
    t_end = time.time() + a.max_minutes * 60 if a.max_minutes else None
    try:
        for kind in sched:
            if t_end and time.time() > t_end:
                break
            t0 = time.time()
            ok, err = True, ""
            try:
                TASKS[kind](rng)
            except Abort as exc:
                ok, err = False, str(exc)
            except SystemExit:
                raise
            except Exception as exc:  # noqa: BLE001
                ok, err = False, f"{type(exc).__name__}: {exc}"[:160]
            LOG.append({"kind": kind, "ok": ok, "err": err, "s": round(time.time() - t0, 1)})
            print(kind, "ok" if ok else f"FAIL {err}", flush=True)
            pause(1.0, 2.0)
    except SystemExit as exc:
        print("STOPPED:", exc, flush=True)
    finally:
        try:
            async def _close() -> None:
                await B._close_headless_browser()

            B._call(_close)
        except Exception:  # noqa: BLE001
            pass
        if a.log:
            Path(a.log).write_text(json.dumps(LOG, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
