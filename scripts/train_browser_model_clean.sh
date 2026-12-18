#!/bin/bash
# Train the Browser model from a clean copy of the branch, without touching the checkout or its uncommitted work.
#   train_browser_model_clean.sh             full run (only when the Mac is free)
#   train_browser_model_clean.sh --iters 20  quick start check
# Reads the branch from the local repository (fetch first if you want newer work). Extra arguments go to training.
set -euo pipefail
REPO="${DOURMOUSE_REPO:-$HOME/dourmouse-recon}"
REF="${DOURMOUSE_TRAIN_REF:-origin/claude/project-thread-hnrk3z}"
COPY="$(mktemp -d "${TMPDIR:-/tmp}/dourmouse-train.XXXXXX")"
git -C "$REPO" archive "$REF" | tar -x -C "$COPY"
export DOURMOUSE_APP_PYTHON="${DOURMOUSE_APP_PYTHON:-$REPO/.venv/bin/python}"
exec "$COPY/scripts/finetune_browser_train.sh" "$@"
