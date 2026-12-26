"""Driving the phone without a cable, over a private network (Tailscale, or home Wi-Fi).

``python -m dourmouse.phone_driver.wireless setup`` is run once by the owner with the phone plugged in. It switches
the phone's adb to TCP and remembers its private address. From then on ``adb.py`` connects to that address when no
cable is there. Only private and Tailscale (100.64.0.0/10) addresses are accepted, so nothing here can point adb at
the open internet.

A reboot closes TCP mode. No cable is needed if Android 11's Wireless debugging is on: it picks a new random port
each time, so :func:`reconnect` looks for that port on the saved phone address and checks the hardware serial
before using it. ``pair`` is for a phone that does not already trust this Mac: the owner types the code.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from dourmouse.app_driver.errors import AppDriverError

PORT = 5555
# Our own adb server for the cable-free case: another program's older adb server on the default port
# restarts and drops connections. A network phone needs no USB claim, so a second server is safe.
SERVER_PORT = "5038"
_PRIVATE = [ipaddress.ip_network(n) for n in ("100.64.0.0/10", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
_TAILNET = _PRIVATE[0]
#: Where Android puts the Wireless debugging port.
SCAN_PORTS = range(32768, 61000)
SCAN_WORKERS = 200  # Linux hands out ports 32768-60999; macOS allows 256 open files by default
RESCAN_AFTER = 60.0  # status is asked often, so an unreachable phone is not searched on every call
_scanned: dict[tuple[str, str], float] = {}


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


def _saved() -> dict[str, str]:
    try:
        data = json.loads(config_file().read_text(encoding="utf-8"))
        return {"address": check_address(str(data["address"])), "serial": str(data.get("serial") or "")}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, AppDriverError):
        return {}


def saved_address() -> str:
    """The phone's saved address, or "" when cable-free use was never set up (or the file is unusable)."""
    return _saved().get("address", "")


def save(address: str, serial: str = "") -> str:
    address = check_address(address)
    path = config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"address": address, "serial": serial}), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return address


def _probe(host: str, port: int, timeout: float = 2.0) -> str:
    """"open", "closed" (the phone answered) or "silent" (nothing came back)."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return "open"
    except ConnectionRefusedError:
        return "closed"
    except OSError:
        return "silent"


def open_ports(host: str, ports=SCAN_PORTS) -> list[int]:
    """Listening ports on the phone. A phone that does not answer at all is not scanned."""
    if _probe(host, PORT) == "silent":
        return []
    with ThreadPoolExecutor(max_workers=SCAN_WORKERS) as pool:
        states = pool.map(lambda p: (p, _probe(host, p)), ports)
        return [p for p, state in states if state == "open"]


def _is_our_phone(address: str, serial: str, runner) -> bool:
    from dourmouse.phone_driver import adb

    try:
        out = adb.run(["connect", address], runner=runner, lenient=True)
        if "connected to" not in out:
            return False
        found = adb.run(["shell", "getprop", "ro.serialno"], serial=address, runner=runner, _retry=1).strip()
    except AppDriverError:
        return False
    if serial and found != serial:
        adb.run(["disconnect", address], runner=runner, lenient=True)
        return False
    return True


def reconnect(runner=subprocess.run, scan=open_ports) -> str:
    """Connect to the phone without a cable: the saved port first, then wherever Wireless debugging moved to.

    Returns the address now connected, or "" when the phone could not be reached.
    """
    saved = _saved()
    if not saved:
        return ""
    address, serial = saved["address"], saved["serial"]
    if _is_our_phone(address, serial, runner):
        return address
    if not serial:  # an address saved without a serial cannot be checked, so no other port is trusted
        return ""
    host = address.rsplit(":", 1)[0]
    key = (str(config_file()), host)
    if time.monotonic() - _scanned.get(key, -RESCAN_AFTER) < RESCAN_AFTER:
        return ""
    _scanned[key] = time.monotonic()
    for port in scan(host):
        candidate = f"{host}:{port}"
        if candidate != address and _is_our_phone(candidate, serial, runner):
            return save(candidate, serial)
    return ""


def pair(address: str) -> int:
    """Pair with the code the phone shows under Wireless debugging. adb asks the owner for it; it is never stored."""
    from dourmouse.phone_driver import adb

    binary = adb.find_adb()
    if binary is None:
        raise AppDriverError("unavailable", "adb is not installed on this Mac (brew install android-platform-tools).")
    env = {**os.environ, "ANDROID_ADB_SERVER_PORT": SERVER_PORT}
    return subprocess.run([binary, "pair", check_address(address)], env=env, check=False).returncode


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
    serial = adb.run(["shell", "getprop", "ro.serialno"], serial=usb[0], **kw).strip()
    # keep Android from putting Tailscale to sleep when the screen is off; harmless if it is not installed yet
    adb.run(["shell", "cmd", "deviceidle", "whitelist", "+com.tailscale.ipn"], serial=usb[0], lenient=True, **kw)
    adb.run(["tcpip", str(PORT)], serial=usb[0], **kw)
    return save(address, serial)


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
        elif command == "pair":
            if len(argv) != 2:
                print("usage: python -m dourmouse.phone_driver.wireless pair IP:PORT")
                return 2
            return pair(argv[1])
        elif command == "connect":
            found = reconnect()
            print(f"Connected at {found}." if found else "Could not reach the phone.")
            return 0 if found else 1
        elif command == "status":
            print(saved_address() or "not set up")
        else:
            print("usage: python -m dourmouse.phone_driver.wireless setup|connect|pair|status|off")
            return 2
    except AppDriverError as exc:
        print(f"Failed: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
