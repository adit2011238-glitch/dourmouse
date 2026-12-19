"""Time real everyday tasks on the paired phone, step by step. Read-only except Notes (writes a test note) and Camera
(opens it; never takes a photo here). Usage: python scripts/phone_bench.py [label] [--only name,name]
Writes bench_<label>.json next to the evidence folder and prints a table. Needs the phone connected and unlocked."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dourmouse.phone_driver import adb, driver, flow  # noqa: E402

OUT = Path.home() / "Documents" / "DOURMOUSE" / "EVIDENCE" / "phone_driver_2026-12-16"
ROWS: list[tuple[str, str, float, str]] = []


def step(task: str, name: str, fn):
    started = time.perf_counter()
    try:
        out = fn()
        note = str(out)[:90] if out is not None else ""
    except Exception as exc:  # noqa: BLE001 - a failed step is a result
        note = f"FAILED: {str(exc)[:80]}"
    ROWS.append((task, name, round(time.perf_counter() - started, 2), note))
    print(f"  {task:10s} {name:34s} {ROWS[-1][2]:6.2f}s  {note[:70]}", flush=True)


def task_search():
    step("search", "search_web + read results", lambda: len(driver.search_web("weather in Dubai today")["results"]))
    sc = {}

    def read():
        sc.update(flow.screen())
        return len(sc["targets"])

    step("search", "screen (page links)", read)
    pick = next((t for t in sc.get("targets", []) if t["ref"].startswith("w") and t.get("href", "").startswith("http")
                 and "google." not in t["href"].split("/")[2] and t["label"].count(" ") > 2), None)
    if pick:
        step("search", "click first organic result", lambda: flow.click(pick["ref"])["detail"])


def task_site():
    step("site", "open_url example.com", lambda: flow.open_url("https://example.com")["detail"])
    step("site", "click 'Learn more'", lambda: flow.click("Learn more")["detail"])


def task_booking():
    step("booking", "open_url Roxy Avengers page", lambda: flow.open_url("https://www.theroxycinemas.com/en/movie/avengers-doomsday-0")["detail"])
    step("booking", "click showtime 11:40", lambda: flow.click("11:40")["detail"])
    step("booking", "click Quick Book", lambda: flow.click("Quick book")["detail"])


def task_notes():
    step("notes", "open Notes", lambda: driver.open_app("notes")["detail"])
    step("notes", "type_text into Content", lambda: flow.type_text("Dourmouse speed test note", into="Content")["detail"])
    step("notes", "back (close keyboard)", lambda: driver.press_key("back")["detail"])


def task_camera():
    step("camera", "open Camera", lambda: driver.open_app("camera")["detail"])
    step("camera", "screen (controls)", lambda: len(flow.screen()["targets"]))


def task_apps():
    for name in ("chrome", "notes", "camera", "chrome"):
        step("apps", f"switch to {name}", lambda n=name: driver.open_app(n)["detail"])
    step("apps", "home", lambda: driver.press_key("home")["detail"])


TASKS = {"search": task_search, "site": task_site, "booking": task_booking, "notes": task_notes, "camera": task_camera, "apps": task_apps}


def main() -> None:
    label = next((a for a in sys.argv[1:] if not a.startswith("--")), "run")
    only = next((a.split("=", 1)[1] for a in sys.argv[1:] if a.startswith("--only=")), "")
    names = [n for n in TASKS if not only or n in only.split(",")]
    started = time.perf_counter()
    print(f"phone bench '{label}': {', '.join(names)}")
    step("setup", "pick device", lambda: adb.pick_device())
    for n in names:
        TASKS[n]()
    total = round(time.perf_counter() - started, 1)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"bench_{label}.json").write_text(json.dumps({"label": label, "total_s": total, "rows": ROWS}, indent=1), encoding="utf-8")
    print(f"total {total}s -> {OUT / f'bench_{label}.json'}")


if __name__ == "__main__":
    main()
