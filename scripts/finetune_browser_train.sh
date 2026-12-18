#!/bin/bash
# Build the Browser-page dataset and run the MLX LoRA training. Run it only when the Mac is free (nothing else heavy).
#   scripts/finetune_browser_train.sh            full run (600 iterations, 1.7B 4-bit base)
#   scripts/finetune_browser_train.sh --iters 20 a few iterations to check it starts (the output dir is a throwaway)
# Needs ~/.dourmouse-train (uv venv with mlx-lm) and the base model cached. Never run on the Dell.
set -euo pipefail
cd "$(dirname "$0")/.."
OUT="${DOURMOUSE_TRAIN_OUT:-$HOME/Library/Application Support/Dourmouse/finetune/browser}"
STAMP=$(date +%Y%m%d-%H%M)
PY="${DOURMOUSE_APP_PYTHON:-.venv/bin/python}"
[ -x "$PY" ] || PY="$HOME/dourmouse-recon/.venv/bin/python"   # a clean copy of the branch has no .venv of its own
export DOURMOUSE_TRAIN_PYTHON="${DOURMOUSE_TRAIN_PYTHON:-$HOME/.dourmouse-train/bin/python}"
mkdir -p "$OUT"
"$PY" -m dourmouse.finetune build --src browser --out "$OUT/data-$STAMP"
exec "$PY" -m dourmouse.finetune train --data "$OUT/data-$STAMP" --out "$OUT/adapter-$STAMP" "$@"
