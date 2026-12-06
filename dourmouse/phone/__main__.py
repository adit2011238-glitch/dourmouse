"""``python -m dourmouse.phone pair | list | revoke ID | revoke-all``

``pair`` prints a one-time code and the addresses the phone can open, with a QR when ``segno`` is installed.
The code is the only thing that lets a phone in; it works once, for five minutes.
"""

from __future__ import annotations

import sys

from dourmouse import mobile_link
from dourmouse.phone import pairing


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "pair"
    if cmd == "pair":
        started = pairing.start_pairing()
        found = mobile_link.detect_addresses()
        port = mobile_link._DEFAULT_PORT
        urls = [f"http://{ip}:{port}/phone" for ip in found.get("lan", [])]
        print(f"\nPairing code: {started['code']}   (works once, for {started['expires_in'] // 60} minutes)\n")
        if not urls:
            print("No Wi-Fi address found on this Mac, so a phone cannot reach it. Join the same Wi-Fi first.")
        for url in urls:
            print("On the phone, open:", url)
            qr = mobile_link.qr_ascii(url)
            if qr:
                print(qr)
        print("\nIf Dourmouse only listens on this Mac, run `python -m dourmouse.mobile_link` once and restart it.")
        return 0
    if cmd == "list":
        devices = pairing.list_devices()
        for d in devices:
            print(f"{d['id']}  {d['name']}")
        if not devices:
            print("No phones paired.")
        return 0
    if cmd == "revoke" and len(argv) == 2:
        print("revoked" if pairing.revoke(argv[1]) else "no such phone")
        return 0
    if cmd == "revoke-all":
        print(f"revoked {pairing.revoke_all()} phone(s)")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
