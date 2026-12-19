"""MLX LoRA training for the driving model, on this Mac (M3, 24 GB). Not on the Dell, which only stores archives.

``train`` checks the dataset and free memory, writes the run config (the repo template with ``data`` and
``adapter_path`` filled in) next to the adapter, and runs ``python -m mlx_lm lora --config``. mlx-lm is imported
only by that child process, so this module loads (and is tested) without it. Install it once, in its own
environment:  uv venv ~/.dourmouse-train --python 3.12 && uv pip install --python ~/.dourmouse-train/bin/python mlx-lm
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

TEMPLATE = Path(__file__).resolve().parents[2] / "training_config" / "finetune_driver_mlx.yaml"
#: Rough peak memory by base size, GB, for the template settings. Used only to refuse a run that cannot fit.
NEED_GB = {"0.6b": 3.0, "1.7b": 6.0, "4b": 11.0, "8b": 18.0}
MIN_TRAIN_EXAMPLES = 30


def free_memory_gb() -> float | None:
    """Free plus inactive plus speculative pages on macOS (what a new process can get), or None if unknown."""
    try:
        out = subprocess.run(["vm_stat"], capture_output=True, text=True, encoding="utf-8", timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    size = re.search(r"page size of (\d+) bytes", out)
    pages = 0
    for key in ("Pages free", "Pages inactive", "Pages speculative"):
        m = re.search(rf"{key}:\s+(\d+)", out)
        pages += int(m.group(1)) if m else 0
    return pages * (int(size.group(1)) if size else 16384) / 1024 ** 3 if pages else None


def need_gb(model: str) -> float:
    m = re.search(r"(\d+(?:\.\d+)?)b", model.lower())
    return NEED_GB.get(f"{m.group(1)}b", 18.0) if m else 11.0


def write_config(data_dir: Path, adapter_dir: Path, *, model: str | None = None, iters: int | None = None,
                 template: Path = TEMPLATE) -> Path:
    """The template with this run's paths (and optional model and iteration overrides) as a plain YAML file."""
    lines = []
    for raw in template.read_text(encoding="utf-8").splitlines():
        key = raw.split(":", 1)[0].strip()
        if raw.startswith(("data:", "adapter_path:")):
            continue
        if model and key == "model" and not raw.startswith(" "):
            raw = f"model: {model}"
        if iters and key == "iters" and not raw.startswith(" "):
            raw = f"iters: {iters}"
        lines.append(raw)
    lines += [f"data: {data_dir}", f"adapter_path: {adapter_dir}"]
    adapter_dir.mkdir(parents=True, exist_ok=True)
    cfg = adapter_dir / "run_config.yaml"
    cfg.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return cfg


def preflight(data_dir: Path, model: str, force: bool = False) -> list[str]:
    """Reasons not to start. Empty list means go."""
    problems: list[str] = []
    try:
        manifest = json.loads((data_dir / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [f"{data_dir} has no manifest.json: build the dataset first (python -m dourmouse.finetune build)"]
    if manifest["counts"].get("train", 0) < MIN_TRAIN_EXAMPLES:
        problems.append(f"only {manifest['counts'].get('train', 0)} training examples; need {MIN_TRAIN_EXAMPLES}. Collect more traces.")
    free = free_memory_gb()
    need = need_gb(model)
    if free is not None and free < need and not force:
        problems.append(f"{free:.1f} GB free, {model} needs about {need:.0f} GB: close other apps, pick a smaller base, or pass --force")
    return problems


def train(data_dir: Path, adapter_dir: Path, *, model: str | None = None, iters: int | None = None, python: str | None = None,
          force: bool = False, dry_run: bool = False) -> dict[str, Any]:
    base = model or re.search(r"^model:\s*(\S+)", TEMPLATE.read_text(encoding="utf-8"), re.M).group(1)  # type: ignore[union-attr]
    problems = preflight(data_dir, base, force)
    if problems:
        return {"ok": False, "problems": problems}
    cfg = write_config(data_dir, adapter_dir, model=base, iters=iters)
    cmd = [python or os.environ.get("DOURMOUSE_TRAIN_PYTHON") or sys.executable, "-m", "mlx_lm", "lora", "--config", str(cfg)]
    if dry_run:
        return {"ok": True, "dry_run": True, "command": cmd, "config": str(cfg), "model": base}
    log = adapter_dir / "train.log"
    with open(log, "w", encoding="utf-8") as fh:
        proc = subprocess.run(cmd, stdout=fh, stderr=subprocess.STDOUT, env={**os.environ, "PYTHONUNBUFFERED": "1"})
    return {"ok": proc.returncode == 0, "returncode": proc.returncode, "log": str(log), "config": str(cfg), "model": base,
            "adapter": str(adapter_dir)}
