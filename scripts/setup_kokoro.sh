#!/bin/bash
# Kokoro voice needs Python < 3.13, but the app venv follows the newest Python. This builds its own small venv.
# The app finds it by itself: ~/Library/Application Support/Dourmouse/kokoro-venv (or DOURMOUSE_KOKORO_PYTHON).
set -euo pipefail
DIR="$HOME/Library/Application Support/Dourmouse/kokoro-venv"
PY="$(command -v python3.12 || command -v python3.11 || true)"
[ -n "$PY" ] || { echo "Install Python 3.12 first: brew install python@3.12"; exit 1; }
command -v espeak-ng >/dev/null || brew install espeak-ng
"$PY" -m venv "$DIR"
"$DIR/bin/pip" install -q "kokoro==0.9.4" "torch==2.8.0"
echo "Kokoro ready. Restart Dourmouse."
