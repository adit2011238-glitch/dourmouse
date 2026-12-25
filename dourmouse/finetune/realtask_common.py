"""Model runners shared by the real-task tests: the trained local model and Claude as the baseline.

Both get the same system prompt shape and the same observation, and both must answer with one JSON tool call.
Claude runs through the ``claude`` command with no tools of its own, so only the harness can act.
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from . import formatting as fmt

CLAUDE_MODEL = "claude-sonnet-5-5"  # a full id: an alias can be remapped by ANTHROPIC_DEFAULT_*_MODEL
BASE_MODEL = "mlx-community/Qwen3-1.7B-4bit"

_WORKER = """
import json, sys
from mlx_lm import generate, load
model, tok = load(sys.argv[1], adapter_path=sys.argv[2])
for line in sys.stdin:
    messages = json.loads(line)
    prompt = tok.apply_chat_template(messages, add_generation_prompt=True, tokenize=False)
    text = generate(model, tok, prompt=prompt, max_tokens=120, verbose=False)
    print("@@" + json.dumps(text), flush=True)
"""


class Claude:
    name = "claude"

    def __init__(self, system: str, model: str = CLAUDE_MODEL) -> None:
        self.system, self.model = system, model

    def ask(self, prompt: str) -> tuple[str, float]:
        cmd = ["claude", "-p", "--output-format", "json", "--model", self.model, "--setting-sources", "", "--tools", "",
               "--strict-mcp-config", "--system-prompt", self.system]
        r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8", timeout=120, cwd=tempfile.gettempdir())
        data = json.loads(r.stdout)
        last = data[-1] if isinstance(data, list) else data
        if last.get("is_error"):
            raise RuntimeError(f"claude failed: {str(last.get('result'))[:200]}")
        return str(last.get("result") or ""), float(last.get("total_cost_usd") or 0.0)


class Local:
    name = "local"

    def __init__(self, adapter: Path, system: str, model: str = BASE_MODEL, python: str | None = None) -> None:
        py = python or os.environ.get("DOURMOUSE_TRAIN_PYTHON") or str(Path.home() / ".dourmouse-train/bin/python")
        self.system = system
        self.proc = subprocess.Popen([py, "-c", _WORKER, model, str(adapter)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")

    def ask(self, prompt: str) -> tuple[str, float]:
        assert self.proc.stdin and self.proc.stdout
        self.proc.stdin.write(json.dumps([{"role": "system", "content": self.system}, {"role": "user", "content": prompt}]) + "\n")
        self.proc.stdin.flush()
        for line in self.proc.stdout:
            if line.startswith("@@"):
                return json.loads(line[2:]), 0.0
        raise RuntimeError("the local model worker stopped")

    def close(self) -> None:
        self.proc.kill()


def adapter_ready(adapter: str | None) -> Path | None:
    """The adapter folder, or None when there is no trained model to test yet."""
    if not adapter:
        return None
    p = Path(adapter).expanduser()
    return p if (p / "adapters.safetensors").exists() else None


def parse(text: str) -> dict[str, Any] | None:
    return fmt.parse_call(text)


def summarise(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    passed = sum(1 for r in rows if r["passed"])
    return {"tasks": n, "passed": passed, "pass_rate": round(passed / n, 4) if n else 0.0,
            "steps": sum(r["steps"] for r in rows), "seconds": round(sum(r["seconds"] for r in rows), 1),
            "cost_usd": round(sum(r["cost_usd"] for r in rows), 4)}


def write_results(out: Path, kind: str, runs: dict[str, list[dict[str, Any]]], adapter: str) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    summary = {name: summarise(rows) for name, rows in runs.items()}
    data = {"kind": kind, "adapter": adapter, "summary": summary, "tasks": runs}
    path = out / "results.json"
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    lines = [f"# Real-task test ({kind})", ""]
    for name, s in summary.items():
        lines.append(f"- {name}: {s['passed']}/{s['tasks']} passed ({s['pass_rate']:.0%}), {s['steps']} steps, {s['seconds']:.0f} s, ${s['cost_usd']:.2f}")
    if "local" in summary and "claude" in summary and summary["claude"]["pass_rate"]:
        ratio = summary["local"]["pass_rate"] / summary["claude"]["pass_rate"]
        lines.append(f"- local is {ratio:.0%} of Claude's pass rate (the gate needs 90%)")
    if "local" not in summary:
        lines.append("- local model not tested: no trained adapter")
    fails = [f"  - {name} {r['id']}: {r['why']}" for name, rows in runs.items() for r in rows if not r["passed"]]
    if fails:
        lines += ["", "Failures:", *fails]
    (out / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path
