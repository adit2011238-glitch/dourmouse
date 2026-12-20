"""Plain-language browser data for the small local model (round two).

Claude writes many small public tasks, then drives the headless logged-out Chrome on them. It reads exactly what the
local model will read (``view``) and answers with one tool call. A run is kept only when the pages it visited match
the task, so the training data is made of real page text, real typed (made-up, harmless) words and actions that
worked. The 30 real-task test tasks and their pages are refused, so the test stays unseen.

    python -m dourmouse.finetune.collect_v2 tasks --out DIR [--batches N]
    python -m dourmouse.finetune.collect_v2 run --out DIR --worker I --of N [--max-usd X]
    python -m dourmouse.finetune.collect_v2 build --out DIR --data DATA_DIR
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

from . import apps, denylist, trace
from . import formatting as fmt
from . import realtask_common as common

COLLECT_MODEL = "claude-haiku-5-5"
MAX_STEPS = 6
MAX_SHOWN = 30

SYSTEM = ("You drive a web browser to finish the GOAL. Each turn reply with exactly one tool call for the next step as JSON: "
          '{"name": "...", "arguments": {...}}. Tools: browser_open {"url"}, browser_click {"target"}, '
          'browser_fill {"target", "value"}, browser_press {"key"}, done {}. If you know the public address of the page you '
          "need, open it directly with browser_open, using the usual canonical address. Use element ids from the page for "
          "clicks and typing. A link on the page shows the address it goes to: when one leads where you need, use that "
          "address instead of guessing one. Never sign in, buy, send or submit anything.")

# ── what the model reads ─────────────────────────────────────────────────────

_PRIVATE = [(re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "<EMAIL>"), (re.compile(r"(?<!\w)\+\d[\d ().-]{7,}\d"), "<PHONE>"),
            (re.compile(r"\b\d{3}[-. ]\d{3}[-. ]\d{4}\b"), "<PHONE>"), (re.compile(r"\b\d{12,}\b"), "<ID>")]
_STOP = frozenset(["the", "a", "an", "on", "in", "of", "to", "and", "or", "for", "find", "open", "page", "go", "site", "website", "article", "show", "me", "its", "it", "is", "what", "which", "who", "how", "wikipedia", "then", "both", "with", "about", "from", "that", "this"])


def scrub(text: str) -> str:
    for rx, tag in _PRIVATE:
        text = rx.sub(tag, text)
    return text


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2 and w not in _STOP}


def _link(href: str, page: str) -> str:
    """Where a link goes, short: a path on the same site, the whole address elsewhere. Long ones are left out."""
    to, here = urlsplit(href), urlsplit(page)
    if to.netloc == here.netloc:
        href = (to.path or "/") + (f"?{to.query}" if to.query else "") + (f"#{to.fragment}" if to.fragment else "")
        if to.path == here.path and to.query == here.query and to.fragment:
            href = f"#{to.fragment}"
    href = scrub(href)
    return href if len(href) <= 90 else ""


def _chrome(href: str, page: str) -> int:
    """1 for links that lead nowhere new (this page, its footnotes, wiki file and talk pages): they are listed last."""
    if not href:
        return 0
    to, here = urlsplit(href), urlsplit(page)
    same = to.netloc == here.netloc and to.path == here.path and to.query == here.query
    return int(same or bool(re.search(r"/wiki/[A-Za-z_]+:|action=", href)))


def view(goal: str, summary: str, history: list[str]) -> tuple[str, dict[str, str]]:
    """The prompt for one turn and the map from the short element ids in it back to the browser's ids."""
    url = title = text = ""
    elements: list[tuple[str, str, str]] = []
    links: dict[str, str] = {}
    lines = summary.splitlines()
    for i, raw in enumerate(lines):
        s = raw.strip()
        if s.startswith("URL:") and not url:
            url = s[4:].strip()
        elif s.startswith("TITLE:") and not title:
            title = s[6:].strip()
        elif s.startswith(("TEXT", "PAGE TEXT", "VISIBLE TEXT")) and not text:
            text = " ".join([s.split(":", 1)[-1]] + lines[i + 1:]).strip()
        else:
            hit = trace._ELEMENT_LINE.match(s)
            if hit and hit.group(1) and hit.group(4).strip():
                elements.append((hit.group(1), hit.group(2)[:12], hit.group(4).strip()[:60]))
                arrow = re.search(r" -> (https?://\S+)$", s)
                if arrow:
                    links[hit.group(1)] = arrow.group(1)
    out = [f"GOAL {goal}"] + [f"DID {h}" for h in history[-3:]]
    listed: set[tuple[str, str]] = set()  # the same link twice says nothing new and would push a different one out
    unique = []
    for e in elements:
        key = (e[2], links.get(e[0], ""))
        if not (key[1] and key in listed):
            unique.append(e)
        listed.add(key)
    elements = unique
    idmap: dict[str, str] = {}
    if not url or url == "about:blank":
        out.append("PAGE (none open)")
        return "\n".join(out), idmap
    want = _words(goal)
    ranked = sorted(range(len(elements)), key=lambda i: (-len(want & _words(elements[i][2] + " " + unquote(urlsplit(links.get(elements[i][0], "")).path))),
                                                        _chrome(links.get(elements[i][0], ""), url),
                                                        0 if re.search(r"input|search|textbox|combobox", elements[i][1]) else 1, i))
    out += [f"PAGE {scrub(url)[:200]}", f"TITLE {scrub(title)[:120]}"]
    if text:
        out.append(f"TEXT {scrub(text)[:240]}")
    out.append("ELEMENTS")
    for n, i in enumerate(sorted(ranked[:MAX_SHOWN]), 1):
        ref, role, name = elements[i]
        idmap[f"e{n}"] = ref
        to = _link(links[ref], url) if ref in links else ""
        out.append(f"  e{n} {role} {scrub(name)!r}" + (f" {to}" if to else ""))
    idmap["_page"] = url  # a path copied from a link is opened against this page
    return "\n".join(out), idmap


def real_call(call: dict[str, Any], idmap: dict[str, str]) -> dict[str, Any]:
    """The model's call with its short element id turned into the browser's id."""
    args = dict(call.get("arguments") or {})
    if "target" in args:
        args["target"] = idmap.get(str(args["target"]).strip(), str(args["target"]))
    url = str(args.get("url") or "")
    if url.startswith(("/", "#")) and idmap.get("_page"):
        args["url"] = urljoin(idmap["_page"], url)
    return {"name": call["name"], "arguments": args}


def history_line(call: dict[str, Any], out: str) -> str:
    a = call.get("arguments") or {}
    what = " ".join(str(v) for v in a.values())[:90]
    head = out.split("\n", 1)[0]
    state = "failed" if head.startswith(("FAILED", "REFUSED", "ERROR", "CONFIRMATION", "BROWSER")) else "ok"
    return f"{call['name']} {what} {state}"


# ── the tasks ────────────────────────────────────────────────────────────────

#: Pages and subjects of the 30 test tasks. Nothing that touches them may be collected.
_TEST_PAGES = re.compile(
    r"(?i)wiki/(water|properties_of_water|mount_everest|k2|canberra|hamlet|william_shakespeare|moon|lunar_distance|1896_summer_olympics|"
    r"olympic_games|gold|speed_of_light|jupiter|solar_system|planet|tea|history_of_tea|coffee|chess|rules_of_chess|europa_\(moon\)|mars|"
    r"venus|nile|amazon_river|violin|cello|nasa|alan_turing|ada_lovelace|metre|foot_\(unit\))($|[#?])"
    r"|python\.org/downloads|Array/map\b|tutorial/datastructures|example\.(com|org)|iana\.org/help/example|ebooks/(1342|42671)\b"
    r"|ycombinator\.com/newest|w3\.org/(WAI/?$|standards/webdesign/accessibility|mission/accessibility)|rust-lang\.org/(learn|$)"
    r"|^https?://(www\.)?(python\.org|nasa\.gov|w3\.org|developer\.mozilla\.org)(/en-US)?/?$")
_TEST_WORDS = re.compile(
    r"(?i)\b(everest|k2|canberra|hamlet|shakespeare|lunar distance|olympic|chemical symbol for gold|speed of light|largest planet|"
    r"boiling point of water|rules of chess|europa|pride and prejudice|alan turing|ada lovelace|violin|cello|amazon river|the nile)\b")


#: One real address for every page the test can accept, so a task's address *pattern* is checked too.
_TEST_URLS = [f"https://en.wikipedia.org/wiki/{p}" for p in ["Water", "Properties_of_water", "Mount_Everest", "K2", "Canberra", "Hamlet", "William_Shakespeare", "Moon", "Lunar_distance", "1896_Summer_Olympics", "Olympic_Games", "Gold", "Speed_of_light", "Jupiter", "Solar_System", "Planet", "Tea", "History_of_tea", "Coffee", "Chess", "Rules_of_chess", "Europa_(moon)", "Mars", "Venus", "Nile", "Amazon_River", "Violin", "Cello", "NASA", "Alan_Turing", "Ada_Lovelace", "Metre", "Foot_(unit)"]] + [
    "https://www.python.org/downloads/", "https://developer.mozilla.org/en-US/docs/Web/JavaScript/Reference/Global_Objects/Array/map",
    "https://docs.python.org/3/tutorial/datastructures.html", "https://www.iana.org/help/example-domains", "https://example.com/",
    "https://www.gutenberg.org/ebooks/1342", "https://news.ycombinator.com/newest", "https://www.w3.org/WAI/",
    "https://www.rust-lang.org/learn", "https://www.rust-lang.org/", "https://www.python.org/", "https://www.nasa.gov/",
    "https://www.w3.org/", "https://developer.mozilla.org/en-US/"]


def test_page(url: str) -> bool:
    """True when an address that was really visited belongs to a test task."""
    return bool(_TEST_PAGES.search(unquote(url)))


def touches_test(spec: dict[str, Any]) -> bool:
    if _TEST_WORDS.search(spec["goal"]) or (spec.get("start") and test_page(spec["start"])):
        return True
    for pattern, _ in spec["pages"]:
        try:
            if any(re.search(pattern, u, re.I) for u in _TEST_URLS):
                return True
        except re.error:
            return True
    return False


THEMES = [
    "Wikipedia: find one fact about an animal", "Wikipedia: find one fact about a country or its capital", "Wikipedia: find one fact about a scientist or inventor",
    "Wikipedia: find one fact about a book or its author", "Wikipedia: find one fact about a chemical element", "Wikipedia: find one fact about a mountain, river or lake",
    "Wikipedia: find one fact about a historical event and its year", "Wikipedia: find one fact about a planet moon, star or spacecraft",
    "Wikipedia: open an article and show one of its sections", "Wikipedia: open one article, then a closely related article",
    "Wikipedia: compare two things, open both articles (instruments, foods, cities, languages, sports)", "Wikipedia: compare two people, open both articles",
    "Wikipedia: article about a film, painting, composer or building", "Wikipedia: article about an everyday object, food, sport or technology",
    "MDN: open the reference page of a JavaScript method, CSS property or HTML element", "Python docs: open a standard library module page or tutorial chapter",
    "Project Gutenberg: open a classic book's page (give the ebook number)", "PyPI: open the project page of a well known Python package",
    "home or section pages of well known open projects (rust-lang.org, go.dev, nodejs.org, kernel.org, gnu.org, sqlite.org, git-scm.com, ruby-lang.org)",
    "Hacker News, IANA, W3C, python.org, NASA section pages (not their front page)", "arXiv, IETF RFC datatracker or rfc-editor: open a well known paper or RFC",
    "search box: the goal asks to search a site (Wikipedia or MDN) for something and open the result",
    "follow links: start at a named public page and follow one link on it to another page",
]

#: Extra themes for the step kinds round one did badly: second steps, link following, searching, inferred pages.
FOCUS_THEMES = [
    "compare two or three things by opening each of their pages (Wikipedia articles: animals, cities, foods, sports, tools, people)",
    "compare the home pages or documentation pages of two open projects or organisations",
    "follow links: open a named Wikipedia article, then open a related article by clicking a link on it (set start to the first article)",
    "follow links: start at a public home page and click through to a named section such as Documentation, Downloads, About, News or Learn",
    "search then open: find a book on Project Gutenberg by title when its number is not known (set start to https://www.gutenberg.org/)",
    "search then open: use a site's own search (Wikipedia, MDN, PyPI, Python docs) and open the matching result (set start to the site)",
    "the answer is a different page than the one named: e.g. the capital city of a country, the author of a book, the inventor of a thing; "
    "the needed page is the answer's Wikipedia article",
    "Python docs: open a specific tutorial chapter or library page, starting from https://docs.python.org/3/",
    "home page of a well known organisation or project, asked by name only",
]

_GEN = ("Write {n} different small web browsing tasks on this theme: {theme}. Each must be doable on public pages with no login. "
        "Use a wide spread of subjects, including less famous ones, and very different phrasings (commands, questions, casual). "
        "Do not use any of these subjects: water, Mount Everest, K2, Canberra, Hamlet, Shakespeare, the Moon, Olympics, gold, speed of light, "
        "Jupiter, Europa, the solar system, planets, tea, coffee, chess, Mars, Venus, the Nile, the Amazon, violin, cello, NASA's home page, "
        "Turing, Lovelace, metre, foot, Pride and Prejudice, Array map, Python downloads, the Python data structures chapter, example.com, "
        "Hacker News newest, W3C accessibility, the Rust learn page. Reply with only a JSON array. Each item: "
        '{{"goal": "plain words, no web address unless the task starts from a named page", '
        '"pages": [["regex that the address of a needed page matches, e.g. wikipedia\\\\.org/wiki/Giraffe$", "short regex of words that page surely contains"]], '
        '"start": ""}}. One item in pages per page that must be visited. Set "start" to a full https address only for follow-link or search-box tasks.')


def make_tasks(out: Path, batches: int, n: int, model: str, themes: list[str] = THEMES) -> None:
    claude = common.Claude("You write web test tasks. Reply with JSON only.", model)
    path = out / "tasks.jsonl"
    seen = {json.loads(x)["goal"].lower() for x in path.read_text().splitlines()} if path.exists() else set()
    jobs = [themes[i % len(themes)] for i in range(batches)]

    def one(job: tuple[int, str]) -> tuple[list[dict[str, Any]], float]:
        i, theme = job
        try:
            text, cost = claude.ask(_GEN.format(n=n, theme=theme) + f" Variation {i}: pick subjects starting around the letter {'ABCDEFGHIJKLMNOPRSTW'[i % 20]}.")
            return json.loads(text[text.index("["):text.rindex("]") + 1]), cost
        except Exception as exc:  # noqa: BLE001 - one bad batch is skipped
            print("batch failed:", type(exc).__name__, str(exc)[:120], flush=True)
            return [], 0.0

    total = 0.0
    with ThreadPoolExecutor(6) as pool, path.open("a", encoding="utf-8") as fh:
        for items, cost in pool.map(one, enumerate(jobs)):
            total += cost
            for it in items:
                try:
                    spec: dict[str, Any] = {"goal": str(it["goal"])[:200], "pages": [(str(a), str(b)) for a, b in it["pages"]][:3],
                            "start": str(it.get("start") or "")}
                    for a, b in spec["pages"]:
                        re.compile(a), re.compile(b)
                except Exception:  # noqa: BLE001
                    continue
                if spec["goal"].lower() in seen or not spec["pages"] or touches_test(spec):
                    continue
                seen.add(spec["goal"].lower())
                fh.write(json.dumps(spec) + "\n")
    (out / f"cost_tasks_{int(time.time())}.txt").write_text(f"{total:.4f}\n")
    print(f"tasks: {len(seen)}  cost ${total:.3f}", flush=True)


# ── collecting ───────────────────────────────────────────────────────────────


def stop_file() -> Path:
    from dourmouse.config import user_config_dir

    return user_config_dir() / "finetune" / "STOP"


def one_run(browser: Any, claude: Any, spec: dict[str, Any]) -> tuple[list[dict[str, Any]], bool, float]:
    from .realtask import satisfied

    rows: list[dict[str, Any]] = []
    history: list[str] = []
    seen: list[tuple[str, str]] = []
    cost = 0.0
    browser.reset()
    goal = spec["goal"]
    if spec.get("start"):
        if f"{spec['start']}" not in goal:
            goal = f"{goal} (start at {spec['start']})"
    for _ in range(MAX_STEPS):
        summary = "" if browser.state()[0] == "about:blank" else browser.b.browser_snapshot({"max_elements": 1500, "links": True})
        prompt, idmap = view(goal, summary, history)
        text, c = claude.ask(prompt)
        cost += c
        call = fmt.parse_call(text)
        if call is None or call["name"] == "done":
            return rows, False, cost
        try:
            res = browser.act(real_call(call, idmap))
        except Exception as exc:  # noqa: BLE001
            res = f"FAILED: {type(exc).__name__}"
        line = history_line(call, res)
        history.append(line)
        url, body = browser.state()
        if url != "about:blank" and denylist.denied(url):
            return rows, False, cost
        if line.endswith(" ok"):
            rows.append({"goal": goal, "prompt": prompt, "call": call, "page": url})
        seen.append((url, body))
        if satisfied(spec, seen):
            final, _ = view(goal, browser.b.browser_snapshot({"max_elements": 1500, "links": True}), history)
            rows.append({"goal": goal, "prompt": final, "call": {"name": "done", "arguments": {}}, "page": url, "final": True})
            return rows, True, cost
    return rows, False, cost


def run(out: Path, worker: int, of: int, max_usd: float, model: str) -> None:
    from .realtask import Browser

    specs = [json.loads(x) for x in (out / "tasks.jsonl").read_text().splitlines()]
    path = out / f"traj_w{worker}.jsonl"
    done = {json.loads(x)["goal_key"] for x in path.read_text().splitlines()} if path.exists() else set()
    claude, browser = common.Claude(SYSTEM, model), Browser()
    spent, errors = 0.0, 0
    for i, spec in enumerate(specs):
        if i % of != worker or spec["goal"] in done or touches_test(spec):
            continue
        if stop_file().exists() or spent >= max_usd or errors >= 15:
            break
        try:
            rows, ok, cost = one_run(browser, claude, spec)
            errors = 0
        except SystemExit:
            raise
        except Exception as exc:  # noqa: BLE001
            rows, ok, cost, errors = [], False, 0.0, errors + 1
            print("task failed:", type(exc).__name__, str(exc)[:150], flush=True)
        spent += cost
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"goal_key": spec["goal"], "ok": ok, "cost": round(cost, 5), "rows": rows if ok else []}) + "\n")
        print(worker, i, "ok" if ok else "fail", len(rows), f"spent ${spent:.3f}", flush=True)


# ── the dataset ──────────────────────────────────────────────────────────────


#: Addresses that end in an arbitrary catalogue number cannot be worked out from a task, so a small model that sees them
#: learns to invent numbers. Claude knows them; training leaves those opens out.
_UNGUESSABLE = re.compile(r"/ebooks/\d+/?$|/abs/\d{4}\.\d+|/\d{6,}/?$")


def build(out: Path, data: Path, done_share: float = 0.2, multi_boost: int = 1) -> dict[str, Any]:
    trajs = [json.loads(x) for p in sorted(out.glob("traj_w*.jsonl")) for x in p.read_text().splitlines()]
    splits: dict[str, list[str]] = {"train": [], "valid": [], "test": []}
    meta: list[str] = []
    seen: set[str] = set()
    fixes = {"unguessable_opens_dropped": 0, "click_type_rows_6x": 0, "later_opens_3x": 0, "duplicates_dropped": 0}
    fresh = out / "fresh_tasks.json"  # a second, unseen test set: its pages never become training data
    held = [re.compile(p, re.I) for t in json.loads(fresh.read_text()) for p, _ in t["pages"]] if fresh.exists() else []
    for t in trajs:
        if not t["ok"]:
            continue
        key = t["goal_key"]
        if _TEST_WORDS.search(key) or any(test_page(r.get("page", "")) or any(h.search(r.get("page", "")) for h in held) for r in t["rows"]):
            continue
        h = int(hashlib.sha256(key.encode()).hexdigest(), 16)
        part = "test" if h % 100 < 15 else "valid" if h % 100 < 22 else "train"
        several = len({r.get("page") for r in t["rows"]}) > 1  # the task needs more than one page: not done at the first
        for n, row in enumerate(t["rows"]):
            if row.get("final") and h % 1000 >= done_share * 1000:
                continue
            call = row["call"]
            sig = hashlib.sha256((row["prompt"] + json.dumps(call)).encode()).hexdigest()
            if sig in seen:
                fixes["duplicates_dropped"] += 1
                continue
            seen.add(sig)
            example = {"messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": row["prompt"]},
                                    {"role": "assistant", "content": "", "tool_calls": [{"type": "function", "function": {
                                        "name": call["name"], "arguments": call.get("arguments") or {}}}]}]}
            # second steps, clicks and typing are rare next to first opens, so training sees them three times
            later = part == "train" and call["name"] != "done" and (call["name"] != "browser_open" or "\nDID " in row["prompt"])
            if part == "train" and call["name"] == "browser_open" and _UNGUESSABLE.search(str((call.get("arguments") or {}).get("url", ""))) \
                    and urlsplit(str(call["arguments"]["url"])).path not in row["prompt"]:
                fixes["unguessable_opens_dropped"] += 1
                continue
            times = 1
            if later:
                times = 3 if call["name"] == "browser_open" else 6
                fixes["later_opens_3x" if times == 3 else "click_type_rows_6x"] += 1
            if several and part == "train" and call["name"] != "done":
                times *= multi_boost
            splits[part] += [json.dumps(example, ensure_ascii=False)] * times
            if part == "test":
                host = re.sub(r"^https?://([^/]+).*", r"\1", row.get("page") or "")
                meta.append(json.dumps({"id": f"{h % 10 ** 10}-{n}", "tag": apps.web_tag(host), "src": "browser", "task": key,
                                        "key": list(fmt.call_key(call) or ()), "send": False}))
    random.Random(7).shuffle(splits["train"])
    data.mkdir(parents=True, exist_ok=True)
    for name, rows in splits.items():
        (data / f"{name}.jsonl").write_text("".join(r + "\n" for r in rows), encoding="utf-8")
    (data / "test_meta.jsonl").write_text("".join(m + "\n" for m in meta), encoding="utf-8")
    manifest = {"counts": {k: len(v) for k, v in splits.items()}, "tasks": sum(1 for t in trajs if t["ok"]), "tried": len(trajs),
                "sha256": hashlib.sha256("".join(splits["train"]).encode()).hexdigest(),
                "cost_usd": round(sum(t.get("cost", 0) for t in trajs), 4), "fixes": fixes}
    (data / "manifest.json").write_text(json.dumps(manifest, indent=2))
    return manifest


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="dourmouse.finetune.collect_v2")
    ap.add_argument("mode", choices=["tasks", "run", "build"])
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--data", type=Path)
    ap.add_argument("--batches", type=int, default=46)
    ap.add_argument("--per-batch", type=int, default=30)
    ap.add_argument("--worker", type=int, default=0)
    ap.add_argument("--of", type=int, default=1)
    ap.add_argument("--max-usd", type=float, default=2.0)
    ap.add_argument("--model", default=COLLECT_MODEL)
    ap.add_argument("--focus", action="store_true", help="write tasks for the step kinds the first round did badly")
    a = ap.parse_args(argv)
    a.out.mkdir(parents=True, exist_ok=True)
    if a.mode == "tasks":
        make_tasks(a.out, a.batches, a.per_batch, a.model, FOCUS_THEMES if a.focus else THEMES)
    elif a.mode == "run":
        run(a.out, a.worker, a.of, a.max_usd, a.model)
    else:
        print(json.dumps(build(a.out, a.data or a.out / "data"), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
