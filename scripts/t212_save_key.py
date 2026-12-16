#!/usr/bin/env python3
"""Save your Trading 212 READ-ONLY API key and secret for Dourmouse. Run it yourself in Terminal:

    python scripts/t212_save_key.py

Both values are typed at hidden prompts, never printed, and stored in a private file (data/t212_monitor_credentials.json).
Make the key in the Trading 212 app (Settings > API) with read permissions only: account, portfolio, history.
Do NOT tick any orders or pies write permission.
"""
import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from dourmouse import t212_monitor  # noqa: E402


def main() -> int:
    env = (input("Account type, live or demo [live]: ").strip().lower() or "live")
    key = getpass.getpass("API key (hidden): ")
    secret = getpass.getpass("API secret (hidden): ")
    try:
        path = t212_monitor.save_credentials(key, secret, env)
    except ValueError as exc:
        print(f"Not saved: {exc}")
        return 1
    print(f"Saved to {path} (private). Checking it works...")
    print(t212_monitor.status())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
