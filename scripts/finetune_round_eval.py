#!/usr/bin/env python
"""Score one round-two adapter: held-out steps (local and Claude), then the 30 real tasks, then the gate.

    python scripts/finetune_round_eval.py --data DATA --adapter ADAPTER --out OUT --baseline claude_results.json
Never promotes. Claude's held-out answers are cached by prompt, so a later round does not pay for them twice.
"""
import argparse
import hashlib
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from dourmouse.finetune import collect_v2, evalgate, realtask
from dourmouse.finetune import realtask_common as common


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    for name in ("data", "adapter", "out", "baseline"):
        ap.add_argument(f"--{name}", required=True, type=Path)
    ap.add_argument("--base-model", default=common.BASE_MODEL)
    ap.add_argument("--no-claude-heldout", action="store_true", help="Claude unavailable: no cloud baseline, the gate fails closed")
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    rows = [json.loads(x) for x in (a.data / "test.jsonl").read_text(encoding="utf-8").splitlines()]
    meta = evalgate.load_meta(a.data)

    local = common.Local(a.adapter, collect_v2.SYSTEM, a.base_model)
    with (a.out / "local_preds.jsonl").open("w") as fh:
        for m, r in zip(meta, rows):
            fh.write(json.dumps({"id": m["id"], "text": local.ask(r["messages"][1]["content"])[0]}) + "\n")
    local.close()

    cache_path = a.data.parent / "claude_heldout_cache.json"
    cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    claude = common.Claude(collect_v2.SYSTEM, collect_v2.COLLECT_MODEL)

    def one(row):
        prompt = row["messages"][1]["content"]
        key = hashlib.sha256(prompt.encode()).hexdigest()
        if key not in cache:
            try:
                cache[key] = claude.ask(prompt)
            except Exception:  # noqa: BLE001 - counts as a wrong answer, not cached
                return "", 0.0
        return cache[key][0], cache[key][1]

    with ThreadPoolExecutor(6) as pool:
        answers = [] if a.no_claude_heldout else list(pool.map(one, rows))
    cache_path.write_text(json.dumps(cache))
    cloud_preds = None if a.no_claude_heldout else a.out / "claude_preds.jsonl"
    with (a.out / "claude_preds.jsonl").open("w") as fh:
        for m, (text, _) in zip(meta, answers):
            fh.write(json.dumps({"id": m["id"], "text": text}) + "\n")

    realtask.main(["--out", str(a.out), "--adapter", str(a.adapter), "--base-model", a.base_model, "--skip-claude", "--local-view", "v2", "--baseline", str(a.baseline)])
    verdict = evalgate.run_gate(a.data, a.out / "local_preds.jsonl", cloud_preds=cloud_preds, adapter=str(a.adapter),
                                real_results=a.out / "results.json", out=a.out / "promotion.json", promote=False)
    by_tool: dict[str, list[int]] = {}
    preds = evalgate.load_preds(a.out / "local_preds.jsonl")
    wrong = []
    for m, r in zip(meta, rows):
        call = collect_v2.fmt.parse_call(preds[m["id"]])
        ok = call is not None and list(collect_v2.fmt.call_key(call) or ()) == m["key"]
        t = by_tool.setdefault(m["key"][0], [0, 0])
        t[0] += ok
        t[1] += 1
        if not ok:
            wrong.append({"goal": m["task"], "want": m["key"], "got": preds[m["id"]][:200]})
    (a.out / "wrong.json").write_text(json.dumps(wrong, indent=1))
    print("heldout", round(verdict["model_score"], 3), "claude", "not measured" if verdict["cloud_score"] is None else round(verdict["cloud_score"], 3), "n", verdict["n"], "by tool", by_tool,
          "claude heldout usd", round(sum(c for _, c in answers), 3))
    print("gate passed:", verdict["passed"], verdict["reasons"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
