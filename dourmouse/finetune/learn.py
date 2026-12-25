"""One learn-by-doing cycle: the current adapter tries new tasks, Claude takes over where it goes wrong.

    python -m dourmouse.finetune.learn --tasks tasks.jsonl --adapter DIR --out DIR [--base-model M] [--max-usd 2]

The local model drives the hidden, logged-out browser. A run that reaches the right pages (checked by the task's
address and words, never by the model saying "done") is kept as it is. When the model repeats itself, stops early or
runs out of its turns, Claude carries on from that exact state; only Claude's steps are kept, and only if the task
then succeeds. So training sees the states the model really gets into, labelled with what should have happened.
Nothing is trained or promoted here: ``collect_v2 build`` mixes these runs with the older data (the replay).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import collect_v2 as c
from . import denylist
from . import formatting as fmt
from . import realtask_common as common

LOCAL_TURNS = 4
CLAUDE_TURNS = 4


def _turn(browser: Any, runner: Any, goal: str, history: list[str]) -> tuple[str, dict[str, Any] | None, float]:
    summary = "" if browser.state()[0] == "about:blank" else browser.b.browser_snapshot({"max_elements": 1500, "links": True})
    prompt, idmap = c.view(goal, summary, history)
    text, cost = runner.ask(prompt)
    call = fmt.parse_call(text)
    return prompt, (None if call is None else {"short": call, "real": c.real_call(call, idmap)}), cost


def one_task(browser: Any, local: Any, claude: Any, spec: dict[str, Any]) -> dict[str, Any]:
    from .realtask import satisfied

    goal = spec["goal"] if not spec.get("start") or spec["start"] in spec["goal"] else f"{spec['goal']} (start at {spec['start']})"
    history: list[str] = []
    seen: list[tuple[str, str]] = []
    rows: list[dict[str, Any]] = []
    tried: list[str] = []
    cost, who = 0.0, "local"
    browser.reset()
    turns = 0
    while True:
        runner = local if who == "local" else claude
        prompt, call, spent = _turn(browser, runner, goal, history)
        cost += spent
        turns += 1
        stuck = call is None or call["short"]["name"] == "done"
        if call is not None and not stuck:
            key = json.dumps(call["real"], sort_keys=True)
            stuck = who == "local" and key in tried  # the same step again: a loop
            tried.append(key)
        if call is not None and not stuck:
            try:
                res = browser.act(call["real"])
            except Exception as exc:  # noqa: BLE001 - shown to the model on its next turn
                res = f"FAILED: {type(exc).__name__}"
            line = c.history_line(call["short"], res)
            history.append(line)
            url, body = browser.state()
            if url != "about:blank" and denylist.denied(url):
                break
            if line.endswith(" ok"):
                rows.append({"goal": goal, "prompt": prompt, "call": call["short"], "page": url})
            seen.append((url, body))
            if satisfied(spec, seen):
                return {"goal_key": spec["goal"], "ok": True, "by": who, "cost": round(cost, 5), "rows": rows}
        if who == "local" and (stuck or turns >= LOCAL_TURNS):
            who, rows, turns = "claude", [], 0  # the model's own failed steps are never training data
        elif who == "claude" and (stuck or turns >= CLAUDE_TURNS):
            break
    return {"goal_key": spec["goal"], "ok": False, "by": who, "cost": round(cost, 5), "rows": []}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="dourmouse.finetune.learn")
    ap.add_argument("--tasks", required=True, type=Path)
    ap.add_argument("--adapter", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--base-model", default=common.BASE_MODEL)
    ap.add_argument("--max-usd", type=float, default=2.0)
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args(argv)
    from .realtask import Browser

    a.out.mkdir(parents=True, exist_ok=True)
    path = a.out / "traj_w0.jsonl"
    done = {json.loads(x)["goal_key"] for x in path.read_text().splitlines()} if path.exists() else set()
    specs = [json.loads(x) for x in a.tasks.read_text().splitlines()][: a.limit or None]
    local, claude, browser = common.Local(a.adapter, c.SYSTEM, a.base_model), common.Claude(c.SYSTEM, c.COLLECT_MODEL), Browser()
    spent, errors, counts = 0.0, 0, {"local": 0, "claude": 0, "failed": 0}
    for spec in specs:
        if spec["goal"] in done or c.touches_test(spec):
            continue
        if c.stop_file().exists() or spent >= a.max_usd or errors >= 15:
            break
        try:
            row = one_task(browser, local, claude, spec)
            errors = 0
        except SystemExit:
            raise
        except Exception as exc:  # noqa: BLE001
            errors += 1
            print("task failed:", type(exc).__name__, str(exc)[:150], flush=True)
            continue
        spent += row["cost"]
        counts[row["by"] if row["ok"] else "failed"] += 1
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
        print(counts, f"spent ${spent:.3f}", flush=True)
    local.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
