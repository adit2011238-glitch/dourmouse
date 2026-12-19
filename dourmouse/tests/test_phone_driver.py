"""Phone app driving: deny list, allow list, stale screens, secrets, kill switch, audit. A fake adb stands in for the phone."""

from __future__ import annotations

import types

import pytest

from dourmouse.app_driver import safety
from dourmouse.app_driver.errors import AppDriverError
from dourmouse.phone_driver import adb, driver, policy, tools, wireless

CHROME = "com.android.chrome"


def node(idx, cls, text="", desc="", res="", pkg=CHROME, clickable="false", password="false", bounds="[0,0][100,100]"):
    return (f'<node index="{idx}" text="{text}" resource-id="{res}" class="{cls}" package="{pkg}" content-desc="{desc}" '
            f'clickable="{clickable}" long-clickable="false" scrollable="false" enabled="true" focused="false" '
            f'password="{password}" bounds="{bounds}" />')


def tree(*nodes):
    return "<?xml version='1.0' encoding='UTF-8'?><hierarchy rotation=\"0\">" + "".join(nodes) + "</hierarchy>UI hierchary dumped to: /dev/tty"


class Phone:
    """Answers the few adb commands the driver uses and records every input it is asked to send."""

    def __init__(self, front=CHROME, awake=True, xml=None, state="device"):
        self.front, self.awake, self.state, self.calls = front, awake, state, []
        self.xml = xml or tree(
            node(0, "android.widget.Button", text="Search", res="com.android.chrome:id/search", clickable="true", bounds="[0,0][200,100]"),
            node(1, "android.widget.EditText", text="", res="com.android.chrome:id/url_bar", bounds="[0,100][400,200]"),
            node(2, "android.widget.EditText", text="hunter2", res="com.android.chrome:id/pw", password="true", bounds="[0,200][400,300]"),
        )

    def __call__(self, cmd, **kw):
        args = [a for a in cmd[1:] if a not in ("-s", "SER1")]
        self.calls.append(args)
        out = ""
        if args[:2] == ["devices", "-l"]:
            out = f"List of devices attached\nSER1\t{self.state} usb:1 model:ONEPLUS_A6010\n"
        elif len(args) == 2 and args[0] == "shell" and "mWakefulness=" in args[1] and "mCurrentFocus" in args[1]:
            out = self(["adb", "shell", "dumpsys", "power"]).stdout + "\n" + self(["adb", "shell", "dumpsys", "window"]).stdout
            self.calls.pop()
            self.calls.pop()
        elif args[:3] == ["shell", "dumpsys", "power"]:
            out = f"mWakefulness={'Awake' if self.awake else 'Dozing'}"
        elif args[:3] == ["shell", "dumpsys", "window"]:
            out = f"  mCurrentFocus=Window{{abc u0 {self.front}/.Main}}" if self.front else ""
        elif args[0] == "exec-out":
            out = self.xml
        return types.SimpleNamespace(stdout=out, stderr="", returncode=0)

    def inputs(self):
        return [c for c in self.calls if c[:2] in (["shell", "input"], ["shell", "monkey"])]


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("DOURMOUSE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(adb, "find_adb", lambda: "/fake/adb")
    monkeypatch.delenv("DOURMOUSE_PHONE_SERIAL", raising=False)
    monkeypatch.setattr(safety, "_killed", False)
    monkeypatch.setenv("DOURMOUSE_PHONE_ALLOW_ALL", "0")  # these tests cover the owner-only allow list
    monkeypatch.setattr(driver.time, "sleep", lambda s: None)
    driver._snapshots.clear()
    yield
    safety.release_kill("test")


def code_of(fn, *a, **k):
    with pytest.raises(AppDriverError) as exc:
        fn(*a, **k)
    return exc.value.code


# ---- policy ----------------------------------------------------------------

def test_nothing_is_allowed_by_default_and_the_deny_list_cannot_be_allowed():
    assert policy.list_allowed() == []
    assert code_of(policy.check_drivable, CHROME) == "not_allowed"
    for pkg in ("com.android.settings", "com.termux", "com.bitwarden.mobile", "com.android.vending", "org.keepassdroid", "com.some.bank.app"):
        assert code_of(policy.allow, pkg) == "denied", pkg
    assert code_of(policy.allow, "not a package") == "invalid"


def test_allow_timed_grant_expires_and_standing_stays_standing(monkeypatch):
    policy.allow(CHROME)
    policy.allow(CHROME, minutes=5)  # does not turn a standing grant into a timed one
    assert "expires_at" not in policy.list_allowed()[0]
    policy.allow("com.example.notes", minutes=1)
    assert policy.is_allowed("com.example.notes")
    entries = policy._read()
    for e in entries:
        if e["package"] == "com.example.notes":
            e["expires_at"] = 1.0
    policy._write(entries)
    assert not policy.is_allowed("com.example.notes") and policy.is_allowed(CHROME)
    for bad in (0, 481, float("nan"), "x"):
        assert code_of(policy.allow, "com.example.x", minutes=bad) == "invalid"


def test_unreadable_allow_file_means_nothing_is_allowed():
    policy.allow(CHROME)
    policy.allow_file().write_text("{not json")
    assert code_of(policy.is_allowed, CHROME) == "failed"


# ---- snapshot --------------------------------------------------------------

def test_snapshot_needs_an_allowed_app_in_front_and_never_reads_password_text():
    phone = Phone()
    assert code_of(driver.snapshot, runner=phone) == "not_allowed"
    policy.allow(CHROME)
    snap = driver.snapshot(runner=phone)
    assert snap["package"] == CHROME and snap["count"] == 3
    pw = snap["elements"][2]
    assert pw["secure"] and pw["title"] == ""  # "hunter2" was never copied out of the tree
    assert "hunter2" not in tools.format_snapshot(snap)


def test_snapshot_refuses_denied_front_app_screen_off_and_foreign_window():
    policy.allow(CHROME)
    assert code_of(driver.snapshot, runner=Phone(front="com.android.settings")) == "denied"
    assert code_of(driver.snapshot, runner=Phone(awake=False)) == "not_running"
    over = Phone(xml=tree(node(0, "android.widget.Button", text="ok"), node(1, "android.widget.Button", text="Turn off", pkg="com.android.settings")))
    assert code_of(driver.snapshot, runner=over) == "denied"


def test_phone_states_are_reported_honestly():
    assert code_of(driver.snapshot, runner=Phone(state="unauthorized")) == "not_trusted"
    assert code_of(driver.snapshot, runner=Phone(state="offline")) == "unavailable"
    two = Phone()
    two.__class__ = type("Two", (Phone,), {"__call__": lambda s, c, **k: types.SimpleNamespace(
        stdout="List of devices attached\nA\tdevice\nB\tdevice\n", stderr="", returncode=0)})
    assert code_of(adb.pick_device, two) == "invalid"


# ---- acts ------------------------------------------------------------------

def snap_of(phone):
    policy.allow(CHROME)
    return driver.snapshot(runner=phone)["snapshot_id"]


def test_tap_sends_the_centre_of_the_element_and_is_audited():
    phone = Phone()
    sid = snap_of(phone)
    result = driver.act(sid, "0", "tap", runner=phone)
    assert result["dry_run"] is False
    assert ["shell", "input", "tap", "100", "50"] in phone.calls
    assert any(r["action"] == "phone.tap" for r in safety.recent_actions())


def test_dry_run_touches_nothing():
    phone = Phone()
    sid = snap_of(phone)
    assert driver.act(sid, "0", "tap", dry_run=True, runner=phone)["dry_run"] is True
    assert phone.inputs() == []


def test_stale_screen_and_changed_app_are_refused():
    phone = Phone()
    sid = snap_of(phone)
    phone.xml = tree(node(0, "android.widget.Button", text="Different", clickable="true", bounds="[0,0][200,100]"))
    assert code_of(driver.act, sid, "0", "tap", runner=phone) == "tree_changed"
    phone2 = Phone()
    sid2 = snap_of(phone2)
    phone2.front = "com.example.other"
    assert code_of(driver.act, sid2, "0", "tap", runner=phone2) in ("not_allowed", "not_frontmost")
    assert phone2.inputs() == []
    assert code_of(driver.act, "p999", "0", "tap", runner=Phone()) == "stale"


def test_denied_app_after_a_tap_is_refused_on_the_next_act():
    phone = Phone()
    sid = snap_of(phone)
    phone.front = "com.android.settings"  # a tap opened Settings
    assert code_of(driver.act, sid, "0", "tap", runner=phone) == "denied"
    assert phone.inputs() == []


def test_typing_refuses_password_fields_secrets_and_non_ascii_and_types_plain_text():
    phone = Phone()
    sid = snap_of(phone)
    assert code_of(driver.act, sid, "2", "type", text="hello", runner=phone) == "secret"
    assert code_of(driver.act, sid, "1", "type", text="Zx9$kLm2pQ7!", runner=phone) == "secret"
    assert code_of(driver.act, sid, "1", "type", text="héllo", runner=phone) == "invalid"
    assert code_of(driver.act, sid, "0", "type", text="hello", runner=phone) == "invalid"  # a button, not a field
    driver.act(sid, "1", "type", text="best pizza near me", runner=phone)
    assert ["shell", "input", "text", "best%spizza%snear%sme"] in phone.calls


def test_typing_quotes_shell_characters():
    phone = Phone()
    adb.input_text("SER1", "a;rm -rf /", runner=phone)
    assert phone.calls[-1][-1] == "'a;rm%s-rf%s/'"


def test_kill_switch_stops_everything_before_the_phone_is_touched():
    phone = Phone()
    sid = snap_of(phone)
    safety.engage_kill("test", by="test")
    for call in (lambda: driver.act(sid, "0", "tap", runner=phone), lambda: driver.snapshot(runner=phone),
                 lambda: driver.press_key("back", runner=phone), lambda: driver.open_app(CHROME, runner=phone)):
        assert code_of(call) == "killed"
    assert phone.inputs() == []


def test_keys_and_open_app_follow_the_same_rules():
    phone = Phone()
    policy.allow(CHROME)
    assert code_of(driver.press_key, "power", runner=phone) == "invalid"
    driver.press_key("back", runner=phone)
    assert ["shell", "input", "keyevent", "KEYCODE_BACK"] in phone.calls
    assert code_of(driver.open_app, "com.android.settings", runner=phone) == "denied"
    assert code_of(driver.open_app, "com.example.unlisted", runner=phone) == "not_allowed"
    phone.front = CHROME
    driver.open_app(CHROME, runner=phone)
    assert any(c[:2] == ["shell", "monkey"] and CHROME in c for c in phone.calls)
    phone.front = "net.oneplus.launcher"  # the app never came to the front (not installed, or locked)
    assert code_of(driver.open_app, CHROME, runner=phone) == "failed"
    asleep = Phone(awake=False, front="")
    assert driver.press_key("wake", runner=asleep)["dry_run"] is False
    assert ["shell", "input", "keyevent", "KEYCODE_WAKEUP"] in asleep.calls


# ---- tools -----------------------------------------------------------------

def test_every_act_tool_asks_the_owner_and_no_tool_can_allow_or_resume():
    from dourmouse.dispatch import Permission

    specs = {s.name: s for s in tools.build_phone_driver_tools()}
    for name in tools.CONFIRMATION_TOOL_NAMES:
        assert specs[name].permission == Permission.REQUIRES_CONFIRMATION, name
    assert specs["phone_driver_snapshot"].permission != Permission.REQUIRES_CONFIRMATION
    assert not [n for n in specs if "allow" in n or "resume" in n]
    assert "tap" in specs["phone_driver_tap"].confirm_prompt({"snapshot_id": "p1", "element_id": "0"}).lower()


def test_tool_text_says_refused_not_crashed():
    out = tools._guard(lambda a: driver.snapshot(runner=Phone()))({})
    assert out.startswith("REFUSED")


def test_parse_ui_survives_junk_and_caps_size():
    assert code_of(adb.parse_ui, "garbage") == "failed"
    many = tree(*(node(i, "android.view.View") for i in range(adb.MAX_ELEMENTS + 50)))
    assert len(adb.parse_ui(many)) == adb.MAX_ELEMENTS


# ---- look (screenshot described in words) ------------------------------------

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20 + b"IEND" + b"\0" * 4


class PhoneWithShots(Phone):
    def __call__(self, cmd, **kw):
        if "screencap" in cmd:
            self.calls.append(["exec-out", "screencap"])
            return types.SimpleNamespace(stdout=PNG, stderr=b"", returncode=0)
        return super().__call__(cmd, **kw)


def test_look_describes_an_allowed_screen_and_scrubs_the_answer():
    policy.allow(CHROME)
    seen = {}

    def describe(data, q):
        seen["png"], seen["q"] = data, q
        return "Chrome home. Key sk-ant-api03-" + "a" * 40

    out = driver.look("what is showing?", runner=PhoneWithShots(), describe_fn=describe)
    assert seen["png"] == PNG and seen["q"] == "what is showing?"
    assert "sk-ant-api03" not in out and "Chrome home" in out


def test_look_follows_the_same_gate_as_a_snapshot():
    assert code_of(driver.look, runner=PhoneWithShots(), describe_fn=lambda d, q: "x") == "not_allowed"
    policy.allow(CHROME)
    assert code_of(driver.look, runner=PhoneWithShots(front="com.android.settings"), describe_fn=lambda d, q: "x") == "denied"
    assert code_of(driver.look, runner=PhoneWithShots(awake=False), describe_fn=lambda d, q: "x") == "not_running"
    safety.engage_kill("t", by="t")
    assert code_of(driver.look, runner=PhoneWithShots(), describe_fn=lambda d, q: "x") == "killed"


def test_truncated_screenshot_is_refused(monkeypatch):
    monkeypatch.setattr(adb.time, "sleep", lambda s: None)

    class Bad(PhoneWithShots):
        def __call__(self, cmd, **kw):
            if "screencap" in cmd:
                return types.SimpleNamespace(stdout=b"\x89PNG\r\n\x1a\nhalf", stderr=b"", returncode=0)
            return super().__call__(cmd, **kw)

    assert code_of(adb.screenshot_png, "SER1", Bad()) == "failed"


# ---- without the cable ------------------------------------------------------

class NetworkPhone(Phone):
    """No cable: appears only after ``adb connect``."""

    ADDRESS = "100.90.1.2:5555"

    def __init__(self, **kw):
        super().__init__(**kw)
        self.connected, self.envs = False, []

    def __call__(self, cmd, **kw):
        self.envs.append(kw.get("env", {}).get("ANDROID_ADB_SERVER_PORT"))
        args = list(cmd[1:])
        if args[:1] == ["connect"]:
            self.connected = True
            self.calls.append(args)
            return types.SimpleNamespace(stdout="connected", stderr="", returncode=0)
        if args[:2] == ["devices", "-l"]:
            line = f"{self.ADDRESS}\tdevice model:ONEPLUS_A6010\n" if self.connected else ""
            return types.SimpleNamespace(stdout="List of devices attached\n" + line, stderr="", returncode=0)
        return super().__call__(cmd, **kw)


def test_only_private_and_tailscale_addresses_are_accepted():
    for ok in ("100.64.0.1:5555", "192.168.1.9:5555", "10.0.0.2:5555"):
        assert wireless.check_address(ok) == ok
    for bad in ("8.8.8.8:5555", "100.128.0.1:5555", "phone.example.com:5555", "192.168.1.9", "192.168.1.9:0"):
        with pytest.raises(AppDriverError):
            wireless.check_address(bad)


def test_an_unplugged_phone_is_connected_at_its_saved_address(monkeypatch):
    monkeypatch.setattr(adb.time, "sleep", lambda s: None)
    wireless.save(NetworkPhone.ADDRESS)
    phone = NetworkPhone()
    assert adb.pick_device(phone) == NetworkPhone.ADDRESS
    assert ["connect", NetworkPhone.ADDRESS] in phone.calls
    assert set(phone.envs) == {wireless.SERVER_PORT}


def test_without_setup_nothing_is_dialled_and_a_tampered_address_is_ignored(monkeypatch):
    monkeypatch.setattr(adb.time, "sleep", lambda s: None)
    wireless.config_file().parent.mkdir(parents=True)
    wireless.config_file().write_text('{"address": "8.8.8.8:5555"}')
    phone = NetworkPhone()
    assert code_of(adb.pick_device, phone) == "unavailable"
    assert not [c for c in phone.calls if c[:1] == ["connect"]]


def test_setup_needs_the_cable_and_prefers_the_tailscale_address():
    class Plugged(Phone):
        def __call__(self, cmd, **kw):
            args = [a for a in cmd[1:] if a not in ("-s", "SER1")]
            if args[:3] == ["shell", "ip", "-4"]:
                out = "1: lo    inet 127.0.0.1/8\n9: wlan0    inet 192.168.1.20/24 brd\n12: tun0    inet 100.90.1.2/32 scope"
                return types.SimpleNamespace(stdout=out, stderr="", returncode=0)
            return super().__call__(cmd, **kw)

    phone = Plugged()
    assert wireless.setup(phone) == "100.90.1.2:5555"
    assert ["tcpip", "5555"] in phone.calls
    assert wireless.saved_address() == "100.90.1.2:5555"


# ---- allow every app by default (2026-12-15) --------------------------------

def test_every_app_is_allowed_by_default_except_tailscale(monkeypatch):
    monkeypatch.delenv("DOURMOUSE_PHONE_ALLOW_ALL", raising=False)
    for pkg in (CHROME, "com.oneplus.camera", "com.instagram.android", "com.android.settings", "com.android.vending",
                "com.google.android.apps.walletnfcrel", "com.termux", "com.bitwarden.mobile", "com.some.bank.app"):
        policy.check_drivable(pkg)  # owner's typed yes of 2026-12-15: the wide deny list is off
    for pkg in ("com.tailscale.ipn", "com.tailscale.ipn.android", "com.example.tailscale.helper"):
        assert code_of(policy.check_drivable, pkg) == "denied", pkg


def test_the_wide_deny_list_returns_when_allow_all_is_off(monkeypatch):
    monkeypatch.setenv("DOURMOUSE_PHONE_ALLOW_ALL", "0")
    for pkg in ("com.android.settings", "com.termux", "com.bitwarden.mobile", "com.tailscale.ipn"):
        assert code_of(policy.check_drivable, pkg) == "denied", pkg


def test_no_timed_grants_in_allow_all_mode(monkeypatch):
    monkeypatch.delenv("DOURMOUSE_PHONE_ALLOW_ALL", raising=False)
    policy.allow("com.example.notes", minutes=1)
    assert policy.is_allowed("com.example.notes")
    assert all("expires_at" not in e for e in policy._read())
    assert policy.list_allowed()[0]["package"] == "*"


def test_the_kill_switch_still_stops_everything(monkeypatch):
    monkeypatch.delenv("DOURMOUSE_PHONE_ALLOW_ALL", raising=False)
    safety.engage_kill("test", by="test")
    try:
        assert code_of(driver.snapshot, runner=Phone()) == "killed"
    finally:
        safety.release_kill("test")


def test_adb_always_uses_our_own_server_port_even_before_wireless_setup(monkeypatch):
    """Finding 249: the cable path used the default adb server (port 5037), which Splashtop XDisplay's older adb owns
    and which a newer adb kills and restarts, dropping the phone."""
    monkeypatch.setattr(wireless, "saved_address", lambda: None)
    assert adb._env()["env"]["ANDROID_ADB_SERVER_PORT"] == wireless.SERVER_PORT
