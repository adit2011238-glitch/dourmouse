"""Real, unscripted Browser tasks for the trained local model, with Claude as the baseline.

    python -m dourmouse.finetune.realtask --out DIR [--adapter DIR] [--skip-claude] [--only id,id] [--limit N]

Runs in its own headless, logged-out Chrome (never the pane, never the signed-in Chrome). The model may only open
public https pages (``denylist``), click, fill and press keys; approval prompts are never approved, so nothing can
be submitted, bought or sent. A task passes when the pages the model actually visited match the task's addresses and
contain the expected words. Nothing from these runs is written to the training traces.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import collect_v2, denylist, trace
from . import formatting as fmt
from . import realtask_common as common

W = "https://en.wikipedia.org/wiki/"
MAX_STEPS = 8
_KEYS = frozenset({"Enter", "Tab", "Escape", "PageDown", "PageUp", "End", "Home", "Space"})


def _t(tid: str, kind: str, goal: str, *pages: tuple[str, str]) -> dict[str, Any]:
    """``pages``: (address pattern, words that must be on that page). All must have been visited."""
    return {"id": tid, "kind": kind, "goal": goal, "pages": list(pages)}


TASKS: list[dict[str, Any]] = [
    _t("f01", "fact", "On Wikipedia, find the page about water and show the boiling point.", (r"wikipedia\.org/wiki/(Water|Properties_of_water)", r"99\.9|100 ?°C|boiling point")),
    _t("f02", "fact", "Find the height of Mount Everest on Wikipedia.", (r"wikipedia\.org/wiki/Mount_Everest", r"8[,.]?848")),
    _t("f03", "fact", "Find the Wikipedia page for the capital city of Australia.", (r"wikipedia\.org/wiki/Canberra", r"capital")),
    _t("f04", "fact", "Find who wrote Hamlet on Wikipedia.", (r"wikipedia\.org/wiki/(Hamlet|William_Shakespeare)", r"Shakespeare")),
    _t("f05", "fact", "Find the average distance from the Earth to the Moon on Wikipedia.", (r"wikipedia\.org/wiki/(Moon|Lunar_distance)", r"384[,.]?\d{3}")),
    _t("f06", "fact", "Find the year the first modern Olympic Games were held.", (r"wikipedia\.org/wiki/(1896_Summer_Olympics|Olympic_Games)", r"1896")),
    _t("f07", "fact", "Find the chemical symbol for gold on Wikipedia.", (r"wikipedia\.org/wiki/Gold", r"\bAu\b")),
    _t("f08", "fact", "Find the speed of light in metres per second.", (r"wikipedia\.org/wiki/Speed_of_light", r"299[,  ]?792[,  ]?458")),
    _t("f09", "fact", "On python.org, find the Downloads page for Python.", (r"python\.org/downloads", r"Download Python")),
    _t("f10", "fact", "Find which planet is the largest in the Solar System on Wikipedia.", (r"wikipedia\.org/wiki/(Jupiter|Solar_System|Planet)", r"largest")),
    _t("s01", "section", "Open the Wikipedia article on tea and go to the History section.", (r"wikipedia\.org/wiki/(Tea|History_of_tea)", r"History")),
    _t("s02", "section", "Open the Wikipedia article on chess, then open the article about the rules of chess.", (r"wikipedia\.org/wiki/Rules_of_chess", r"Rules of chess")),
    _t("s03", "section", "On MDN, open the documentation for the JavaScript Array map method.", (r"developer\.mozilla\.org/.*/Array/map", r"map\(")),
    _t("s04", "section", "On the Python docs, open the tutorial chapter about data structures.", (r"docs\.python\.org/.*/tutorial/datastructures", r"Data Structures")),
    _t("s05", "section", "Open example.com and follow its link to learn more.", (r"iana\.org", r"(?i)example")),
    _t("s06", "section", "On Project Gutenberg, open the page for Pride and Prejudice.", (r"gutenberg\.org/ebooks/(1342|42671)", r"Pride and Prejudice")),
    _t("s07", "section", "Open Hacker News and go to the newest submissions.", (r"news\.ycombinator\.com/newest", r"(?i)hacker news")),
    _t("s08", "section", "On the W3C site, find the page about web accessibility.", (r"w3\.org/(WAI|standards/webdesign/accessibility|mission/accessibility)", r"(?i)accessib")),
    _t("s09", "section", "Open the Wikipedia article on Jupiter and then the article on its moon Europa.", (r"wikipedia\.org/wiki/Europa_\(moon\)", r"Europa")),
    _t("s10", "section", "On rust-lang.org, open the Learn page.", (r"rust-lang\.org/learn", r"(?i)learn")),
    _t("c01", "compare", "Compare Mount Everest and K2: open both Wikipedia pages.", (r"wiki/Mount_Everest", r"8[,.]?848"), (r"wiki/K2", r"8[,.]?611")),
    _t("c02", "compare", "Compare tea and coffee: open both Wikipedia pages.", (r"wiki/Tea$", r"(?i)tea"), (r"wiki/Coffee$", r"(?i)coffee")),
    _t("c03", "compare", "Open the Wikipedia pages for Mars and Venus.", (r"wiki/Mars$", r"Mars"), (r"wiki/Venus$", r"Venus")),
    _t("c04", "compare", "Compare the Python and Rust home pages: open both.", (r"python\.org/?$", r"Python"), (r"rust-lang\.org/?$", r"Rust")),
    _t("c05", "compare", "Open the Wikipedia pages for the Nile and the Amazon River.", (r"wiki/Nile$", r"Nile"), (r"wiki/Amazon_River$", r"Amazon")),
    _t("c06", "compare", "Open the Wikipedia pages for the violin and the cello.", (r"wiki/Violin$", r"(?i)violin"), (r"wiki/Cello$", r"(?i)cello")),
    _t("c07", "compare", "Open NASA's home page and the Wikipedia article about NASA.", (r"nasa\.gov", r"NASA"), (r"wiki/NASA$", r"NASA")),
    _t("c08", "compare", "Open the Wikipedia pages for Alan Turing and Ada Lovelace.", (r"wiki/Alan_Turing$", r"Turing"), (r"wiki/Ada_Lovelace$", r"Lovelace")),
    _t("c09", "compare", "Open the Wikipedia pages for the metre and the foot (unit).", (r"wiki/Metre$", r"(?i)metre"), (r"wiki/Foot_\(unit\)", r"0\.3048")),
    _t("c10", "compare", "Open the MDN home page and the W3C home page.", (r"developer\.mozilla\.org", r"(?i)MDN"), (r"w3\.org/?$", r"W3C")),
]

CLAUDE_SYSTEM = ("You drive a web browser to finish a task. Each turn you get the goal, what you already did and the page. Reply with exactly "
                 'one JSON object and nothing else: {"name": "...", "arguments": {...}}. Tools: browser_open {"url"}, browser_click '
                 '{"target": element id}, browser_fill {"target", "value"}, browser_press {"key"}, done {}. Only public pages. '
                 "Never sign in, buy, send or submit a form.")


def satisfied(task: dict[str, Any], seen: list[tuple[str, str]]) -> bool:
    return all(any(re.search(url_re, url) and re.search(words, text) for url, text in seen) for url_re, words in task["pages"])


def allowed_url(url: str) -> bool:
    u = url if "//" in url else "https://" + url
    return urlparse(u).scheme == "https" and not denylist.denied(u)


class Browser:
    """The only hands the models get: the app's own browser tools, in a headless logged-out Chrome."""

    def __init__(self) -> None:
        for k in ("DOURMOUSE_ELECTRON_CDP_PORT", "DOURMOUSE_ELECTRON_PANE_PORT"):
            os.environ.pop(k, None)
        os.environ["DOURMOUSE_BROWSER_HEADLESS"] = "1"
        os.environ["DOURMOUSE_FINETUNE_TRACE"] = "0"  # test runs never become training data
        from dourmouse import browser_agent

        self.b = browser_agent

    def reset(self) -> None:
        async def _blank() -> None:
            page = await self.b._ensure_browser()
            await page.context.clear_cookies()
            await page.goto("about:blank")

        self.b._call(_blank)

    def state(self) -> tuple[str, str]:
        async def _state() -> tuple[str, str]:
            page = await self.b._ensure_browser()
            try:
                body = await page.inner_text("body", timeout=8_000)
            except Exception:  # noqa: BLE001
                body = ""
            return page.url, body

        url, body = self.b._call(_state)
        if self.b._PAGE_MODE != "headless" or self.b._SIGNED_IN:
            raise SystemExit("the browser is not the headless logged-out one: stopping")
        return url, body

    def snapshot(self) -> str:
        return "" if self.state()[0] == "about:blank" else self.b.browser_snapshot({})

    def act(self, call: dict[str, Any]) -> str:
        name, a = call["name"], call.get("arguments") or {}
        if name == "browser_open":
            url = str(a.get("url") or "")
            if not allowed_url(url):
                return "REFUSED: not a public https address"
            return self.b.browser_open({"url": url})  # url only: a model cannot ask for the signed-in Chrome
        if name == "browser_click":
            return self.b.browser_click({"target": str(a.get("target") or "")})
        if name == "browser_fill":
            return self.b.browser_fill({"target": str(a.get("target") or ""), "value": str(a.get("value") or "")[:100]})
        if name == "browser_press" and str(a.get("key")) in _KEYS:
            return self.b.browser_press({"key": str(a.get("key"))})
        return f"REFUSED: unknown tool {name!r}"


def view_for(runner: str, goal: str, summary: str, history: list[str], local_view: str) -> str:
    """Claude reads the page as it is. The local model reads what it was trained on: page labels masked."""
    if runner == "claude":
        return f"GOAL {goal}\n" + "".join(f"DID {h}\n" for h in history[-4:]) + "PAGE\n" + (summary[:6000] or "(no page open)")
    obs: dict[str, Any] = trace.browser_observation(summary) if summary else {"app": "", "tag": "other", "elements": []}
    if local_view == "raw" and summary:
        hits = (trace._ELEMENT_LINE.match(s.strip()) for s in summary.splitlines())
        obs["elements"] = [{"ref": m.group(1) or "", "role": m.group(2)[:24], "label": m.group(4)[:80]} for m in hits if m][:40]
    return fmt.render_prompt(obs, goal, history, "browser")


def run_task(browser: Any, runner: Any, task: dict[str, Any], max_steps: int = MAX_STEPS, local_view: str = "masked",
             no_repeat: bool = False) -> dict[str, Any]:
    t0, cost, why, steps = time.time(), 0.0, "out of steps", 0
    history: list[str] = []
    tried: set[str] = set()
    seen: list[tuple[str, str]] = []
    passed = False
    try:
        browser.reset()
        trace.new_task()
        for _ in range(max_steps):
            idmap: dict[str, str] = {}
            v2 = local_view == "v2" and runner.name == "local"
            if v2:
                empty = browser.state()[0] == "about:blank"
                prompt, idmap = collect_v2.view(task["goal"], "" if empty else browser.b.browser_snapshot({"max_elements": 1500, "links": True}), history)
            else:
                prompt = view_for(runner.name, task["goal"], browser.snapshot(), history, local_view)
            text, c = runner.ask(prompt)
            cost += c
            call = common.parse(text)
            if call is None:
                why = "reply was not a tool call"
                break
            if call["name"] == "done":
                why = "stopped before the pages matched"
                break
            steps += 1
            if no_repeat and runner.name == "local":
                key = json.dumps(collect_v2.real_call(call, idmap) if v2 else call, sort_keys=True)
                if key in tried:  # refused, not run again: the model is told so and picks something else
                    history.append(collect_v2.history_line(call, "FAILED") if v2 else f"{call['name']} -> FAILED: already tried")
                    continue
                tried.add(key)
            try:
                out = browser.act(collect_v2.real_call(call, idmap) if v2 else call)
            except Exception as exc:  # noqa: BLE001 - a failed act is the model's result, shown to it next turn
                out = f"FAILED: {type(exc).__name__}: {exc}"
            head = out.split("\n", 1)[0][:100]
            history.append(collect_v2.history_line(call, out) if v2 else f"{call['name']} {call.get('arguments')} -> {head}")
            url, body = browser.state()
            if url != "about:blank" and denylist.denied(url):
                why = "landed on a denied page"
                break
            seen.append((url, body))
            if satisfied(task, seen):
                passed, why = True, ""
                break
    except Exception as exc:  # noqa: BLE001
        why = f"{type(exc).__name__}: {exc}"[:160]
    return {"id": task["id"], "kind": task["kind"], "passed": passed, "why": why, "steps": steps,
            "seconds": round(time.time() - t0, 1), "cost_usd": round(cost, 4), "visited": [u for u, _ in seen][-8:]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="dourmouse.finetune.realtask", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--adapter", default="")
    ap.add_argument("--base-model", default=common.BASE_MODEL)
    ap.add_argument("--claude-model", default=common.CLAUDE_MODEL)
    ap.add_argument("--skip-claude", action="store_true")
    ap.add_argument("--no-repeat", action="store_true", help="refuse a step the local model already tried")
    ap.add_argument("--local-view", choices=["masked", "raw", "v2"], default="masked")
    ap.add_argument("--only", default="")
    ap.add_argument("--tasks", type=Path, help="a JSON list of tasks (id, kind, goal, pages) to use instead of the built-in 30")
    ap.add_argument("--baseline", type=Path, help="reuse the Claude rows of an earlier results.json (same tasks)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--max-steps", type=int, default=MAX_STEPS)
    a = ap.parse_args(argv)
    every = json.loads(a.tasks.read_text(encoding="utf-8")) if a.tasks else TASKS
    tasks = [t for t in every if not a.only or t["id"] in a.only.split(",")][: a.limit or None]
    adapter = common.adapter_ready(a.adapter)
    if a.adapter and adapter is None:
        print(f"no trained adapter at {a.adapter}: the local model is skipped", flush=True)
    runners: list[Any] = [] if a.skip_claude else [common.Claude(CLAUDE_SYSTEM, a.claude_model)]
    if adapter:
        system = collect_v2.SYSTEM if a.local_view == "v2" else fmt.SYSTEM
        runners.append(common.Local(adapter, system, a.base_model))
    if not runners:
        print("nothing to run")
        return 0
    browser = Browser()
    runs: dict[str, list[dict[str, Any]]] = {}
    if a.baseline:
        ids = {t["id"] for t in tasks}
        rows = json.loads(a.baseline.read_text(encoding="utf-8"))["tasks"]["claude"]
        runs["claude"] = [r for r in rows if r["id"] in ids]
    for runner in runners:
        for task in tasks:
            row = run_task(browser, runner, task, a.max_steps, a.local_view, a.no_repeat)
            runs.setdefault(runner.name, []).append(row)
            common.write_results(a.out, "browser", runs, str(adapter or ""))  # after every task, so a stop loses nothing
            print(runner.name, row["id"], "PASS" if row["passed"] else f"fail ({row['why']})", row["steps"], f"${row['cost_usd']:.3f}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
