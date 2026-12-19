"""Build the mlx-lm training set from masked step traces.

Input: ``steps.jsonl`` (and ``.1``) from ``trace``, plus any extra JSONL of the same shape (synthetic or recorded
fixtures carry ``"origin": "synthetic"``).
Output directory, the layout ``mlx_lm.lora --data`` reads:
  ``train.jsonl``   chat/tool-call examples ({"messages": [system, user, assistant with tool_calls]})
  ``valid.jsonl``   validation for the training loss
  ``test.jsonl``    HELD-OUT REAL steps, never trained on: the promotion gate scores against this
  ``test_meta.jsonl`` per held-out line: id, app tag, the step's ground-truth call key, source
  ``manifest.json`` counts per split and app tag, schema, a content hash, warnings

Splits are by TASK, not by step, so a task's steps never straddle train and test. Synthetic steps only ever go to
train. A step becomes an example only when it succeeded (or was a held draft) and has a screen to read.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable

from . import formatting as fmt

HELDOUT_PCT = 15
VALID_PCT = 10
MAX_SAME_PROMPT = 3
MIN_HELDOUT_FOR_GATE = 50
NO_SCREEN_OK = {"open_app", "open_url", "search"}


def read_steps(paths: Iterable[Path]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for p in paths:
        try:
            lines = Path(p).read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for raw in lines:
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            if isinstance(d, dict) and d.get("v") == 1 and isinstance(d.get("action"), dict):
                out.append(d)
    return out


def usable(step: dict[str, Any]) -> bool:
    res = step.get("result") or {}
    if not (res.get("ok") or res.get("kind") == "drafted"):
        return False
    t = step["action"].get("type")
    if fmt.action_to_call(step.get("src", "phone"), step["action"]) is None:
        return False
    return bool((step.get("obs") or {}).get("elements")) or t in NO_SCREEN_OK


def _bucket(task: str) -> int:
    return int(hashlib.sha256(("split:" + task).encode()).hexdigest()[:8], 16) % 100


def split_of(task: str, origin: str) -> str:
    if origin != "real":
        return "train"
    b = _bucket(task)
    if b < HELDOUT_PCT:
        return "test"
    if b < HELDOUT_PCT + VALID_PCT:
        return "valid"
    return "train"


def to_example(step: dict[str, Any], history: list[str]) -> dict[str, Any] | None:
    call = fmt.action_to_call(step.get("src", "phone"), step["action"])
    if call is None:
        return None
    prompt = fmt.render_prompt(step.get("obs") or {}, step.get("goal", ""), history, step.get("src", "phone"), step.get("target", ""))
    return {"messages": [{"role": "system", "content": fmt.SYSTEM}, {"role": "user", "content": prompt},
                         {"role": "assistant", "content": "", "tool_calls": [{"type": "function", "function": call}]}]}


def build(steps: list[dict[str, Any]], out_dir: Path) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    by_task: dict[str, list[dict[str, Any]]] = defaultdict(list)
    dropped: Counter[str] = Counter()
    seen_records: set[str] = set()
    unique: list[dict[str, Any]] = []
    for s in steps:  # the same record twice (a file read twice, a rotation overlap) is one step
        rec = json.dumps(s, sort_keys=True)
        if rec in seen_records:
            dropped["duplicate"] += 1
            continue
        seen_records.add(rec)
        unique.append(s)
    steps = unique
    for s in steps:
        by_task[f"{s.get('src', 'phone')}:{s.get('task', '')}"].append(s)
    rows: dict[str, list[dict[str, Any]]] = {"train": [], "valid": [], "test": []}
    meta: list[dict[str, Any]] = []
    seen: set[str] = set()
    prompt_count: Counter[str] = Counter()
    for task, items in sorted(by_task.items()):
        items.sort(key=lambda s: s.get("step", 0))
        history: list[str] = []
        for s in items:
            if not usable(s):
                dropped["unusable"] += 1
                history.append(fmt.describe_action(s["action"]))
                continue
            ex = to_example(s, history)
            history.append(fmt.describe_action(s["action"]))
            if ex is None:
                dropped["no_tool"] += 1
                continue
            key = hashlib.sha256(json.dumps(ex["messages"], sort_keys=True).encode()).hexdigest()
            if key in seen:
                dropped["duplicate"] += 1
                continue
            seen.add(key)
            pkey = hashlib.sha256(ex["messages"][1]["content"].encode()).hexdigest()
            split = split_of(task, s.get("origin", "real"))
            if split == "train":
                prompt_count[pkey] += 1
                if prompt_count[pkey] > MAX_SAME_PROMPT:  # the same screen again and again teaches nothing new
                    dropped["over_repeated"] += 1
                    continue
            rows[split].append(ex)
            if split == "test":
                call = ex["messages"][2]["tool_calls"][0]["function"]
                meta.append({"id": key[:12], "tag": s.get("tag", "other"), "src": s.get("src", "phone"), "task": task,
                             "key": list(fmt.call_key(call) or ()), "send": fmt.is_send(call, s.get("tag", "other"))})
    if not rows["valid"] and len(rows["train"]) >= 10:  # no real validation yet: hold out every 10th made-up example
        rows["valid"] = rows["train"][9::10]
        rows["train"] = [r for i, r in enumerate(rows["train"]) if i % 10 != 9]
    for name, items in rows.items():
        (out_dir / f"{name}.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in items), encoding="utf-8")
    (out_dir / "test_meta.jsonl").write_text("".join(json.dumps(m, ensure_ascii=False) + "\n" for m in meta), encoding="utf-8")
    tag_counts: dict[str, dict[str, int]] = {}
    for s in steps:
        if usable(s):
            c = tag_counts.setdefault(s.get("tag", "other"), {"steps": 0, "tasks": 0})
            c["steps"] += 1
    for tag in tag_counts:
        tag_counts[tag]["tasks"] = len({k for k, v in by_task.items() if any(x.get("tag") == tag for x in v)})
    warnings = []
    if len(rows["test"]) < MIN_HELDOUT_FOR_GATE:
        warnings.append(f"held-out set has {len(rows['test'])} real steps; the promotion gate needs {MIN_HELDOUT_FOR_GATE}. Collect more real traces.")
    if not rows["train"]:
        warnings.append("no training examples.")
    digest = hashlib.sha256()
    for name in ("train", "valid", "test"):
        digest.update((out_dir / f"{name}.jsonl").read_bytes())
    manifest = {"schema": 1, "counts": {k: len(v) for k, v in rows.items()}, "tags": tag_counts, "dropped": dict(dropped),
                "origins": dict(Counter(s.get("origin", "real") for s in steps)), "sha256": digest.hexdigest(), "warnings": warnings}
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def default_inputs() -> list[Path]:
    from .trace import trace_path

    p = trace_path()
    return [p.with_name(p.name + ".1"), p]
