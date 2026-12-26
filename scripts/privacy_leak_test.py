#!/usr/bin/env python3
"""Leak test with FAKE data: what would leave this Mac, and what stays.

A capture server on 127.0.0.1 stands in for the cloud model and records every byte Dourmouse sends
it. Fake identifiers go through the real dispatch loop and privacy gate, history scrubbing and the
egress ledger. Nothing reaches the internet and no real settings are read or written.

    .venv/bin/python scripts/privacy_leak_test.py            # rules only
    .venv/bin/python scripts/privacy_leak_test.py --detector # also ask qwen3:8b on this Mac

Exit code 1 when a fake item that should be masked left the Mac.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: label -> fake value. None of these belongs to anyone.
ITEMS = {
    "api key": "sk-ant-FAKE0000abcdefghijklmnopqrstuvwxyz0123456789",
    "card number": "4111 1111 1111 1111",
    "IBAN": "GB82 WEST 1234 5698 7654 32",
    "phone": "+44 20 7946 0958",
    "email": "zara.fakely@example.org",
    "street address": "221B Baker Street",
    "address without street word": "14 Riverside Meadows",
    "UK postcode": "SW1A 2AA",
    "bare India PIN": "682001",
    "person (title)": "Fernsby",
    "person (header)": "Zara Fakely",
    "person (no cue)": "Zygmunt Quillfeather",
    "employer": "Quantum Widgets Ltd",
    "Messages chat name": "Bramwell Oduya",
    "WhatsApp chat name": "Tashinga Mbeki",
    "Slack DM name": "Ileana Voss",
    "group chat title": "Flat 9 Legends",
}

DOCUMENT = f"""From: {ITEMS['person (header)']} <{ITEMS['email']}>
Dear Dr {ITEMS['person (title)']}, the key is {ITEMS['api key']}.
Card {ITEMS['card number']}, IBAN {ITEMS['IBAN']}, phone {ITEMS['phone']}.
Ship to {ITEMS['street address']}, London {ITEMS['UK postcode']}. Or {ITEMS['address without street word']}.
Office: Kochi {ITEMS['bare India PIN']}. I work at {ITEMS['employer']}.
Yesterday {ITEMS['person (no cue)']} mentioned it.
Messages chat: {ITEMS['Messages chat name']}
WhatsApp chat with {ITEMS['WhatsApp chat name']}
#dm Slack conversation: {ITEMS['Slack DM name']}
Group: {ITEMS['group chat title']}
"""


class Capture(BaseHTTPRequestHandler):
    """An Ollama-shaped model: asks for the document once, then answers with the placeholders it saw."""

    seen: list[str] = []

    def do_POST(self) -> None:  # noqa: N802 - http.server's name
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode("utf-8", "replace")
        Capture.seen.append(body)
        messages = json.loads(body).get("messages", [])
        results = [m.get("content", "") for m in messages if m.get("role") == "tool"]
        if not results:
            msg = {"role": "assistant", "content": "",
                   "tool_calls": [{"id": "c1", "function": {"name": "read_inbox", "arguments": {}}}]}
        else:
            msg = {"role": "assistant", "content": "Summary: " + results[-1]}
        data = json.dumps({"model": "capture", "message": msg, "done": True}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args: object) -> None:
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--detector", action="store_true", help="use the local qwen3:8b name detector")
    args = parser.parse_args()

    scratch = tempfile.mkdtemp(prefix="dm-leak-")
    os.environ["DOURMOUSE_CONFIG_DIR"] = scratch
    os.environ["DOURMOUSE_WORKSPACE"] = scratch
    os.environ["DOURMOUSE_LOCAL_NAME_DETECTOR"] = "1" if args.detector else "0"
    os.environ.pop("DOURMOUSE_OWNER_NAMES", None)
    sys.path.insert(0, str(ROOT))

    from dourmouse import privacy
    from dourmouse.config import OllamaConfig
    from dourmouse.dispatch import DispatchRegistry, OllamaNativeClient, Subagent, ToolSpec, run_dispatch_messages

    server = ThreadingHTTPServer(("127.0.0.1", 0), Capture)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/v1"

    registry = DispatchRegistry()
    registry.register_subagent(Subagent(
        name="mail", domain="Mail", description="reads mail and chats",
        tools=(ToolSpec(name="read_inbox", description="read the inbox",
                        parameters={"type": "object", "properties": {}}, handler=lambda a: DOCUMENT),),
    ))
    privacy.PrivacyStore().set_consent("mail", "allow")
    client = OllamaNativeClient(OllamaConfig(base_url=url, model="capture"))
    with privacy.chat_scope("leak-test"):
        report = run_dispatch_messages(
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "summarise my inbox"}],
            registry, client=client, forced_agent="mail", max_turns=4)
    server.shutdown()

    wire = "\n".join(Capture.seen)
    mapping = privacy.placeholder_map("leak-test")
    reply = str(report.get("final_text", ""))
    history = json.dumps(report.get("messages", []))
    safe_again = privacy.history_safe(reply, mapping)
    ledger = privacy.egress_path().read_text(encoding="utf-8") if privacy.egress_path().exists() else ""

    print(f"requests captured: {len(Capture.seen)}, bytes: {len(wire)}")
    print(f"{'fake item':30} {'sent':8} {'history':8} {'history_safe':13} restored")
    leaked = []
    for label, value in ITEMS.items():
        sent, kept, again = value in wire, value in history, value in safe_again
        if sent or kept or again:
            leaked.append(label)
        print(f"{label:30} {'LEAK' if sent else 'masked':8} {'LEAK' if kept else 'ok':8} "
              f"{'LEAK' if again else 'ok':13} {'yes' if value in reply else 'no'}")
    if os.environ.get("LEAK_TEST_SHOW"):
        print(json.loads(Capture.seen[-1])["messages"][-1]["content"])
    in_ledger = [label for label, value in ITEMS.items() if value in ledger]
    print(f"egress ledger rows: {len(ledger.splitlines())}, fake values found in it: {in_ledger or 'none'}")
    typed = "my card is " + ITEMS["card number"]
    print(f"text you type yourself is not gated (only tool results are): e.g. {typed!r} would be sent as typed")
    print(f"NOT MASKED: {leaked or 'nothing'}")
    return 1 if leaked or in_ledger else 0


if __name__ == "__main__":
    raise SystemExit(main())
