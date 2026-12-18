"""``python -m dourmouse.finetune <command>``: collect, build, train, gate, archive.

  coverage [--packages FILE | --live]   every app vs its real task count and playbook (--live asks adb, read-only; never while the phone is being driven)
  stats                      what the collector has written so far (no content shown)
  build   --out DIR [--src browser]  build train/valid/test from the traces (--extra FILE.jsonl, --synthetic N for a pipeline smoke test)
  train   --data DIR --out DIR [--model ID] [--iters N] [--dry-run] [--force]
  predict --data DIR --model ID [--adapter DIR] --out FILE      run the model over the held-out steps
  gate    --data DIR --preds FILE (--cloud-preds FILE | --cloud-score X) [--promote]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import coverage, dataset, evalgate, synth
from . import train as trainer


def _stats() -> int:
    paths = dataset.default_inputs()
    steps = dataset.read_steps(paths)
    by: dict[str, int] = {}
    for s in steps:
        by[f"{s.get('src')}:{s.get('tag')}"] = by.get(f"{s.get('src')}:{s.get('tag')}", 0) + 1
    print(json.dumps({"files": [str(p) for p in paths], "steps": len(steps), "tasks": len({s.get('task') for s in steps}), "by_app": by}, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="dourmouse.finetune", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("stats")
    c = sub.add_parser("coverage")
    c.add_argument("--packages", type=Path)
    c.add_argument("--live", action="store_true")
    b = sub.add_parser("build")
    b.add_argument("--out", required=True, type=Path)
    b.add_argument("--extra", action="append", default=[], type=Path)
    b.add_argument("--src", choices=["phone", "browser"], help="keep only steps from this source (the Browser model uses browser)")
    b.add_argument("--synthetic", type=int, default=0, help="add N made-up tasks (origin synthetic, train only) to smoke-test the pipeline")
    t = sub.add_parser("train")
    t.add_argument("--data", required=True, type=Path)
    t.add_argument("--out", required=True, type=Path)
    t.add_argument("--model")
    t.add_argument("--iters", type=int)
    t.add_argument("--python")
    t.add_argument("--dry-run", action="store_true")
    t.add_argument("--force", action="store_true")
    p = sub.add_parser("predict")
    p.add_argument("--data", required=True, type=Path)
    p.add_argument("--model", required=True)
    p.add_argument("--adapter")
    p.add_argument("--out", required=True, type=Path)
    g = sub.add_parser("gate")
    g.add_argument("--data", required=True, type=Path)
    g.add_argument("--preds", required=True, type=Path)
    g.add_argument("--cloud-preds", type=Path)
    g.add_argument("--cloud-score", type=float)
    g.add_argument("--model", default="")
    g.add_argument("--adapter", default="")
    g.add_argument("--promote", action="store_true")
    g.add_argument("--real", type=Path, help="results.json from dourmouse.finetune.realtask (needed for a Browser model)")
    a = ap.parse_args(argv)
    if a.cmd == "stats":
        return _stats()
    if a.cmd == "coverage":
        pk = coverage.load_package_file(a.packages) if a.packages else (coverage.live_packages() if a.live else [])
        print(coverage.render(coverage.report(pk, dataset.read_steps(dataset.default_inputs()))))
        return 0
    if a.cmd == "build":
        steps = dataset.read_steps([*dataset.default_inputs(), *a.extra])
        if a.src:
            steps = [x for x in steps if x.get("src") == a.src]
        if a.src == "browser":  # steps written before the target field existed carry no instruction to learn from
            steps = [x for x in steps if "target" in x]
        if a.synthetic:
            steps += synth.make_steps(a.synthetic)
        print(json.dumps(dataset.build(steps, a.out), indent=2))
        return 0
    if a.cmd == "train":
        r = trainer.train(a.data, a.out, model=a.model, iters=a.iters, python=a.python, force=a.force, dry_run=a.dry_run)
        print(json.dumps(r, indent=2))
        return 0 if r["ok"] else 2
    if a.cmd == "predict":
        evalgate.generate_predictions(a.model, a.adapter, a.data, a.out)
        print(f"wrote {a.out}")
        return 0
    v = evalgate.run_gate(a.data, a.preds, cloud_preds=a.cloud_preds, cloud_score=a.cloud_score, model_name=a.model,
                          adapter=a.adapter, promote=a.promote, real_results=a.real)
    print(json.dumps(v, indent=2))
    return 0 if v["passed"] else 3


if __name__ == "__main__":
    sys.exit(main())
