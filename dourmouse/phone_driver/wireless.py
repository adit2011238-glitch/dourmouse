"""Driving the phone without a cable, over a private network (Tailscale, or home Wi-Fi).

``python -m dourmouse.phone_driver.wireless setup`` is run once by the owner with the phone plugged in. It switches
the phone's adb to TCP and remembers its private address. From then on ``adb.py`` connects to that address when no
cable is there. Only private and Tailscale (100.64.0.0/10) addresses are accepted, so nothing here can point adb at
the open internet. The phone forgets TCP mode when it reboots: plug it in and run ``setup`` again.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import sys
from pathlib import Path

from dourmouse.app_driver.errors import AppDriverError

PORT = 5555
# Our own adb server for the cable-free case: another program's older adb server on the default port
# restarts and drops connections. A network phone needs no USB claim, so a second server is safe.
SERVER_PORT = "5038"
_PRIVATE = [ipaddress.ip_network(n) for n in ("100.64.0.0/10", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
_TAILNET = _PRIVATE[0]


def config_file() -> Path:
    from dourmouse.config import user_config_dir

    return user_config_dir() / "phone_driver" / "network.json"


def check_address(address: str) -> str:
    """``ip:port`` on a private or Tailscale network, or a refusal."""
    host, _, port = (address or "").strip().rpartition(":")
    try:
        ip = ipaddress.ip_address(host)
        number = int(port)
    except ValueError as exc:
        raise AppDriverError("invalid", "the phone address must look like 100.x.y.z:5555") from exc
    if not any(ip in net for net in _PRIVATE) or not 0 < number < 65536:
        raise AppDriverError("blocked", "only a private-network or Tailscale phone address is allowed")
    return f"{ip}:{number}"


def saved_address() -> str:
    """The phone's saved address, or "" when cable-free use was never set up (or the file is unusable)."""
    try:
        data = json.loads(config_file().read_text(encoding="utf-8"))
        return check_address(str(data["address"]))
    except (OSError, ValueError, KeyError, TypeError, AppDriverError):
        return ""


def save(address: str) -> str:
    address = check_address(address)
    path = config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"address": address}), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return address


def phone_address(serial: str, runner=None) -> str:
    """The phone's Tailscale address if it has one, else its Wi-Fi address (home network only)."""
    from dourmouse.phone_driver import adb

    kw = {} if runner is None else {"runner": runner}
    out = adb.run(["shell", "ip", "-4", "-o", "addr", "show"], serial=serial, **kw)
    found = [(m.group(1), ipaddress.ip_address(m.group(2))) for m in re.finditer(r"^\d+:\s+(\S+)\s+inet (\d+\.\d+\.\d+\.\d+)", out, re.M)]
    for _, ip in found:
        if ip in _TAILNET:
            return f"{ip}:{PORT}"
    for name, ip in found:
        if name.startswith("wlan") and any(ip in net for net in _PRIVATE):
            return f"{ip}:{PORT}"
    raise AppDriverError("unavailable", "the phone has no Tailscale or Wi-Fi address: join it to Wi-Fi or turn Tailscale on")


def setup(runner=None) -> str:
    """With the phone on the cable: switch its adb to TCP and remember the address."""
    from dourmouse.phone_driver import adb

    kw = {} if runner is None else {"runner": runner}
    usb = [d["serial"] for d in adb.devices(**kw) if d["state"] == "device" and ":" not in d["serial"]]
    if len(usb) != 1:
        raise AppDriverError("unavailable", "plug in exactly one phone by USB, with USB debugging on, then run setup again")
    address = phone_address(usb[0], runner)
    adb.run(["tcpip", str(PORT)], serial=usb[0], **kw)
    return save(address)


def off(runner=None) -> None:
    """Forget the address and, when the phone is reachable, put its adb back to USB only."""
    from dourmouse.phone_driver import adb

    kw = {} if runner is None else {"runner": runner}
    try:
        adb.run(["usb"], serial=adb.pick_device(**kw), **kw)
    finally:
        config_file().unlink(missing_ok=True)


def main(argv: list[str]) -> int:
    command = argv[0] if argv else "status"
    try:
        if command == "setup":
            address = setup()
            print(f"Saved {address}. You can unplug the phone.")
            if ipaddress.ip_address(address.rsplit(":", 1)[0]) not in _TAILNET:
                print("That is a home Wi-Fi address. For use away from home, turn Tailscale on the phone and run setup again.")
        elif command == "off":
            off()
            print("Cable-free use is off.")
        elif command == "status":
            print(saved_address() or "not set up")
        else:
            print("usage: python -m dourmouse.phone_driver.wireless setup|status|off")
            return 2
    except AppDriverError as exc:
        print(f"Failed: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
