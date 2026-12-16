"""Cable-free reconnect after a reboot, and the reversible debloat. A fake phone and real local sockets."""

from __future__ import annotations

import socket
import types

import pytest

from dourmouse.phone_driver import adb, debloat, policy, wireless

HOST, SERIAL = "100.90.1.2", "abc123"


def reply(stdout="", code=0):
    return types.SimpleNamespace(stdout=stdout, stderr="", returncode=code)


class Rebooted:
    """adbd listens only on ``port``, as after a restart with Wireless debugging on."""

    def __init__(self, port, serial=SERIAL):
        self.port, self.serial, self.calls, self.connected = port, serial, [], set()

    def __call__(self, cmd, **kw):
        args = list(cmd[1:])
        if args[:1] == ["-s"]:
            args = args[2:]
        self.calls.append(args)
        if args[0] == "connect":
            if args[1] == f"{HOST}:{self.port}":
                self.connected.add(args[1])
                return reply(f"connected to {args[1]}\n")
            return reply(f"failed to connect to {args[1]}\n")
        if args[:2] == ["devices", "-l"]:
            return reply("List of devices attached\n" + "".join(f"{a}\tdevice model:A6010\n" for a in self.connected))
        if args[:3] == ["shell", "getprop", "ro.serialno"]:
            return reply(self.serial + "\n")
        if args[0] == "disconnect":
            self.connected.discard(args[1])
            return reply("disconnected\n")
        return reply("", 1)


def test_the_phone_is_found_on_its_new_port_after_a_reboot():
    wireless.save(f"{HOST}:5555", SERIAL)
    assert wireless.reconnect(Rebooted(41237), scan=lambda host: [39999, 41237]) == f"{HOST}:41237"
    assert wireless.saved_address() == f"{HOST}:41237"


def test_pick_device_uses_the_new_port(monkeypatch):
    monkeypatch.setattr(adb.time, "sleep", lambda s: None)
    monkeypatch.setattr(wireless.reconnect, "__defaults__", (None, lambda host: [41237]))
    wireless.save(f"{HOST}:5555", SERIAL)
    phone = Rebooted(41237)
    assert adb.pick_device(phone) == f"{HOST}:41237"


def test_one_phone_seen_twice_is_still_one_phone(monkeypatch):
    monkeypatch.setattr(adb.time, "sleep", lambda s: None)
    wireless.save(f"{HOST}:5555", SERIAL)

    class Twice(Rebooted):
        def __call__(self, cmd, **kw):
            if list(cmd[1:3]) == ["devices", "-l"]:
                return reply("List of devices attached\nCABLE\tdevice\n192.168.1.9:5555\tdevice\n")
            return super().__call__(cmd, **kw)

    assert adb.pick_device(Twice(1)) == "CABLE"


def test_another_device_at_that_address_is_dropped():
    wireless.save(f"{HOST}:5555", SERIAL)
    stranger = Rebooted(41237, serial="other")
    assert wireless.reconnect(stranger, scan=lambda host: [41237]) == ""
    assert not stranger.connected
    assert wireless.saved_address() == f"{HOST}:5555"


def test_without_a_saved_serial_no_other_port_is_tried():
    wireless.save(f"{HOST}:5555")
    scanned = []
    assert wireless.reconnect(Rebooted(41237), scan=lambda host: scanned.append(host) or [41237]) == ""
    assert not scanned


def test_a_failed_search_is_not_repeated_at_once():
    wireless.save(f"{HOST}:5555", SERIAL)
    searches = []
    for _ in range(3):
        wireless.reconnect(Rebooted(1), scan=lambda host: searches.append(host) or [])
    assert len(searches) == 1


def test_the_port_scan_finds_a_real_listener():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(64)
        port = server.getsockname()[1]
        assert wireless.open_ports("127.0.0.1", range(port - 20, port + 20)).count(port) == 1


def test_a_silent_phone_is_not_scanned(monkeypatch):
    probed = []
    monkeypatch.setattr(wireless, "_probe", lambda host, port: probed.append(port) or "silent")
    assert wireless.open_ports(HOST) == []
    assert probed == [wireless.PORT]


class Bloated:
    def __init__(self, installed):
        self.installed, self.gone = set(installed), set()

    def __call__(self, cmd, **kw):
        args = list(cmd[1:])[2:]
        if args[:4] == ["shell", "pm", "list", "packages"]:
            return reply("".join(f"package:{p}\n" for p in self.installed))
        if args[:3] == ["shell", "pm", "uninstall"]:
            self.installed.discard(args[-1])
            self.gone.add(args[-1])
            return reply("Success\n")
        if args[:4] == ["shell", "cmd", "package", "install-existing"]:
            self.installed.add(args[-1])
            return reply(f"Package {args[-1]} installed for user: 0\n")
        return reply("", 1)


KEEP = ["com.android.vending", "com.google.android.gms", "com.android.chrome", "com.oneplus.camera",
        "com.google.android.dialer", "com.tailscale.ipn"]


def test_debloat_removes_only_listed_apps_and_restores_them():
    phone = Bloated([*KEEP, "com.facebook.katana", "net.oneplus.odm"])
    done, failed = debloat.apply("S", phone)
    assert sorted(done) == ["com.facebook.katana", "net.oneplus.odm"] and not failed
    assert set(KEEP) <= phone.installed
    assert debloat.restore("S", phone) == []
    assert "com.facebook.katana" in phone.installed and debloat.removed() == []


def test_no_essential_app_is_a_candidate():
    assert not set(KEEP) & set(debloat.CANDIDATES)
    assert not set(debloat.CANDIDATES) & (policy.DENIED_PACKAGES - {"com.oneplus.opbackup"})


@pytest.mark.parametrize("path", ["phone_driver/debloat.py", "python -m dourmouse.phone_driver.debloat apply"])
def test_the_shell_cannot_reach_the_debloat_command(path):
    from dourmouse.system_access import _DANGEROUS_COMMAND_PATTERNS

    assert any(rx.search(path) for rx, _ in _DANGEROUS_COMMAND_PATTERNS)


# ---- searching in Chrome with one intent -----------------------------------

from dourmouse.app_driver import safety  # noqa: E402
from dourmouse.app_driver.errors import AppDriverError  # noqa: E402
from dourmouse.tests.test_phone_driver import CHROME, Phone, code_of, node, tree  # noqa: E402


class SearchPhone(Phone):
    def __init__(self, **kw):
        kw.setdefault("xml", tree(
            node(9, "android.widget.EditText", res="com.android.chrome:id/url_bar", text="google.com/search?q=how"),
            node(0, "android.widget.TextView", text="Smart Lock keeps your phone unlocked when it is trusted"),
            node(1, "android.widget.TextView", text="Extend Unlock on newer versions of Android"),
            node(2, "android.widget.TextView", text="Google Support: set up Smart Lock on Android"),
            node(3, "android.widget.TextView", text="People also ask: how long does Smart Lock last"),
            node(4, "android.widget.TextView", text="sk-ant-api03-" + "a" * 40 + " leaked key text"),
        ))
        super().__init__(**kw)


@pytest.fixture
def chrome_allowed(monkeypatch, tmp_path):
    from dourmouse.phone_driver import driver

    monkeypatch.setenv("DOURMOUSE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(adb, "find_adb", lambda: "/fake/adb")
    monkeypatch.setattr(driver.time, "sleep", lambda s: None)
    monkeypatch.setattr(safety, "_killed", False)
    policy.allow(CHROME)
    yield driver
    safety.release_kill("test")


def test_search_is_one_intent_and_returns_the_scrubbed_page_text(chrome_allowed):
    phone = SearchPhone()
    out = chrome_allowed.search_web("how does smart lock work", runner=phone)
    start = [c for c in phone.calls if c[:3] == ["shell", "am", "start"]]
    assert len(start) == 1 and "'https://www.google.com/search?q=how+does+smart+lock+work'" in start[0]
    assert ["-p", CHROME] == start[0][-5:-3] and start[0][-3:] == ["--es", "com.android.browser.application_id", "dourmouse"]  # one reused tab
    assert any("Smart Lock keeps" in line for line in out["results"])
    assert not any("sk-ant-api03" in line for line in out["results"])
    assert not phone.inputs()  # no taps and no typing


def test_search_refuses_secrets_missing_grants_kill_switch_and_odd_queries(chrome_allowed, monkeypatch):
    assert code_of(chrome_allowed.search_web, "my key sk-ant-api03-" + "a" * 40, runner=SearchPhone()) == "secret"
    assert code_of(chrome_allowed.search_web, "", runner=SearchPhone()) == "invalid"
    assert code_of(chrome_allowed.search_web, "x" * 201, runner=SearchPhone()) == "invalid"
    assert code_of(chrome_allowed.search_web, "ok", runner=SearchPhone(awake=False)) == "not_running"  # would not wake
    monkeypatch.setenv("DOURMOUSE_PHONE_ALLOW_ALL", "0")  # the allow list applies when allow-all is off
    policy.disallow(CHROME)
    phone = SearchPhone()
    assert code_of(chrome_allowed.search_web, "ok", runner=phone) == "not_allowed"
    assert not [c for c in phone.calls if c[:3] == ["shell", "am", "start"]]
    policy.allow(CHROME)
    monkeypatch.delenv("DOURMOUSE_PHONE_ALLOW_ALL")
    safety.engage_kill("t", by="t")
    assert code_of(chrome_allowed.search_web, "ok", runner=SearchPhone()) == "killed"


def test_search_dry_run_touches_nothing_and_urls_are_checked(chrome_allowed):
    phone = SearchPhone()
    assert chrome_allowed.search_web("hello", dry_run=True, runner=phone)["dry_run"]
    assert not [c for c in phone.calls if c[:3] == ["shell", "am", "start"]]
    for bad in ("http://x.com", "https://x.com/a b", "https://x.com/;reboot"):
        with pytest.raises(AppDriverError):
            adb.view_url("SER1", bad, CHROME, phone)
