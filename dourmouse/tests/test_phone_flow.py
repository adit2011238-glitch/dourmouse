"""The fast phone loop: open an address, read the screen, tap by words (native and Chrome page), type, scroll, wait.

A fake adb and a fake Chrome DevTools stand in for the phone; nothing here touches a real device.
"""

from __future__ import annotations

import types

import pytest

from dourmouse.app_driver import safety
from dourmouse.app_driver.errors import AppDriverError
from dourmouse.phone_driver import adb, awake, cdp, flow, names, tools

CHROME = "com.android.chrome"
REAL_TAP_CSS = cdp.tap_css
REAL_LOCATE = cdp.locate


def node(idx, cls, text="", desc="", res="", pkg=CHROME, clickable="false", bounds="[0,0][100,100]"):
    return (f'<node index="{idx}" text="{text}" resource-id="{res}" class="{cls}" package="{pkg}" content-desc="{desc}" '
            f'clickable="{clickable}" long-clickable="false" scrollable="false" enabled="true" focused="false" '
            f'password="false" bounds="{bounds}" />')


def tree(*nodes):
    return "<?xml version='1.0' encoding='UTF-8'?><hierarchy rotation=\"0\">" + "".join(nodes) + "</hierarchy>UI hierchary dumped to: /dev/tty"


class Phone:
    def __init__(self, front=CHROME, xml=None):
        self.front, self.calls = front, []
        self.xml = xml or tree(
            node(0, "android.widget.FrameLayout", bounds="[0,0][2260,1080]"),
            node(1, "android.widget.FrameLayout", desc="Web View", res="compositor_view_holder", bounds="[0,80][2260,1035]"),
            node(2, "android.widget.EditText", text="example.com/", res="url_bar", clickable="true", bounds="[100,100][1800,200]"),
            node(3, "android.widget.ImageButton", desc="New tab", res="optional_toolbar_button", clickable="true", bounds="[1900,100][1960,200]"),
        )

    def __call__(self, cmd, **kw):
        args = [a for a in cmd[1:] if a not in ("-s", "SER1")]
        self.calls.append(args)
        out = ""
        if args[:2] == ["devices", "-l"]:
            out = "List of devices attached\nSER1\tdevice usb:1 model:ONEPLUS_A6010\n"
        elif len(args) == 2 and args[0] == "shell" and "mWakefulness=" in args[1] and "mCurrentFocus" in args[1]:
            out = self(["adb", "shell", "dumpsys", "power"]).stdout + "\n" + self(["adb", "shell", "dumpsys", "window"]).stdout
            self.calls.pop()
            self.calls.pop()
        elif args[:3] == ["shell", "dumpsys", "power"]:
            out = "mWakefulness=Awake"
        elif args[:3] == ["shell", "dumpsys", "window"]:
            out = f"  mCurrentFocus=Window{{abc u0 {self.front}/.Main}}"
        elif args[0] == "exec-out":
            out = self.xml
        elif args[:3] == ["shell", "pm", "list"]:
            out = "package:com.oneplus.note\npackage:com.android.chrome\npackage:com.oneplus.camera\n"
        return types.SimpleNamespace(stdout=out, stderr="", returncode=0)

    def of(self, *prefix):
        return [c for c in self.calls if c[:len(prefix)] == list(prefix)]


class FakeChrome:
    """Stands in for flow._Chrome: one visible tab and a scripted page."""

    url, title, loading, text = "https://example.com/", "Example Domain", False, "Example Domain body text"
    taps: list = []
    typed: list = []

    def __init__(self, serial, runner):
        self.tab = {"id": "T1", "url": type(self).url, "title": type(self).title}
        self.port = 1

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None

    def eval(self, expr):
        if "readyState" in expr:
            return "loading" if type(self).loading else "complete"
        if "innerText" in expr and "body" in expr:
            return type(self).text
        if "activeElement" in expr:
            return "ok"
        return None


SNAP = {"url": "https://example.com/", "title": "Example Domain", "dpr": 2.5, "iw": 800, "ih": 300, "sy": 0, "sh": 900, "els": [
    {"i": 0, "t": "a", "l": "Learn more", "h": "https://iana.org/x", "x": 10, "y": 20, "w": 80, "hh": 20, "v": 1, "p": 0},
    {"i": 1, "t": "input:password", "l": "", "h": "", "x": 10, "y": 60, "w": 80, "hh": 20, "v": 1, "p": 1},
    {"i": 2, "t": "input:text", "l": "Search the site", "h": "", "x": 10, "y": 90, "w": 80, "hh": 20, "v": 0, "p": 0}]}


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("DOURMOUSE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("DOURMOUSE_PHONE_ALLOW_ALL", "1")
    monkeypatch.setattr(adb, "find_adb", lambda: "/fake/adb")
    monkeypatch.setattr(safety, "_killed", False)
    monkeypatch.setattr(flow.time, "sleep", lambda s: None)
    monkeypatch.setattr(awake, "ready_screen", lambda *a, **k: True)
    flow._last_ready.clear()
    flow._web_labels.clear()
    FakeChrome.url, FakeChrome.title, FakeChrome.loading, FakeChrome.text = "https://example.com/", "Example Domain", False, "Example Domain body text"
    FakeChrome.taps, FakeChrome.typed = [], []
    monkeypatch.setattr(flow, "_Chrome", FakeChrome)
    monkeypatch.setattr(cdp, "page_snapshot", lambda port, tab, limit=300: SNAP)
    monkeypatch.setattr(cdp, "locate", lambda port, tab, i, label=None: {"x": 50.0, "y": 100.0, "l": "Learn more", "dpr": 2.5, "ih": 300, "iw": 800, "hit": True})
    monkeypatch.setattr(cdp, "tap_css", lambda port, tab, x, y: FakeChrome.taps.append((x, y)))
    monkeypatch.setattr(cdp, "insert_text", lambda port, tab, text: FakeChrome.typed.append(text))
    yield
    safety.release_kill("test")


# ---- addresses --------------------------------------------------------------

def test_a_bare_domain_becomes_https_and_odd_schemes_are_refused():
    assert flow.check_url("example.com") == "https://example.com"
    assert flow.check_url("https://x.com/a?b=1&c=2") == "https://x.com/a?b=1&c=2"  # & is fine: it is quoted for the shell
    assert flow.check_url("geo:25.2,55.3") == "geo:25.2,55.3"
    for bad in ("tel:+971501234567", "sms:123", "market://details?id=x", "intent://x#Intent;end", "file:///sdcard/x", "javascript:alert(1)"):
        with pytest.raises(AppDriverError) as err:
            flow.check_url(bad)
        assert err.value.code == "denied"
    for bad in ("https://x.com/a b", "https://x.com/'; rm -rf /", "nonsense"):
        with pytest.raises(AppDriverError):
            flow.check_url(bad)


def test_open_url_sends_one_intent_and_says_what_chrome_really_shows():
    phone = Phone()
    r = flow.open_url("https://example.com", runner=phone)
    assert r["verified"] is True and "VERIFIED: Chrome shows https://example.com/" in r["detail"]
    start = phone.of("shell", "am", "start")[0]
    assert "-p" in start and CHROME in start and "'https://example.com'" in start or "https://example.com" in start


def test_open_url_does_not_claim_success_when_chrome_shows_another_page(monkeypatch):
    FakeChrome.url = "https://www.google.com/search?q=x"
    r = flow.open_url("https://example.com", runner=Phone())
    assert r["verified"] is False and r["detail"].startswith("NOT VERIFIED")


def test_open_url_refuses_tailscale_and_a_killed_phone():
    with pytest.raises(AppDriverError):
        flow.open_url("https://x.com", app="com.tailscale.ipn", runner=Phone())
    safety.engage_kill("test", by="test")
    with pytest.raises(AppDriverError) as err:
        flow.open_url("https://example.com", runner=Phone())
    assert err.value.code == "killed"


def test_dry_run_touches_nothing():
    phone = Phone()
    assert flow.open_url("https://example.com", dry_run=True, runner=phone)["dry_run"] is True
    assert flow.click("Learn more", dry_run=True, runner=phone)["dry_run"] is True
    assert not phone.of("shell", "am") and not phone.of("shell", "input")


# ---- reading and tapping ----------------------------------------------------

def test_screen_lists_page_links_that_androids_tree_cannot_see_and_hides_password_fields():
    info = flow.screen(runner=Phone())
    refs = {t["ref"]: t for t in info["targets"]}
    assert refs["w0"]["label"] == "Learn more" and refs["w0"]["href"] == "https://iana.org/x"
    assert "w1" not in refs  # a password field is never listed
    assert any(t["label"] == "New tab" for t in info["targets"])  # the toolbar still comes from Android's tree
    assert info["url"] == "https://example.com/"
    text = tools.format_screen(info)
    assert "w0" in text and "PAGE TEXT" in text


def test_screen_masks_email_addresses(monkeypatch):
    monkeypatch.setattr(cdp, "page_snapshot", lambda *a, **k: {**SNAP, "els": [{**SNAP["els"][0], "l": "Google Account: Sam (sam@example.org)"}]})
    info = flow.screen(runner=Phone())
    assert "sam@example.org" not in str(info) and "[email]" in str(info)


def test_click_a_page_link_by_ref_touches_it_through_devtools_and_reports_the_change(monkeypatch):
    phone = Phone()
    flow.screen(runner=phone)

    def touch(port, tab, x, y):
        FakeChrome.taps.append((x, y))
        FakeChrome.url = "https://iana.org/x"  # the page navigates after the touch

    monkeypatch.setattr(cdp, "tap_css", touch)
    r = flow.click("w0", runner=phone)
    assert FakeChrome.taps == [(50.0, 100.0)]
    assert r["changed"] is True and "iana.org" in r["detail"]


def test_click_by_words_prefers_exact_visible_clickable_matches():
    els = adb.parse_ui(Phone().xml)
    assert flow.find_native(els, "new tab")["resource"] == "optional_toolbar_button"
    assert flow.find_native(els, "no such thing") is None


def test_click_by_words_falls_back_to_the_page_and_says_when_nothing_matches():
    phone = Phone()
    assert flow.click("Learn more", runner=phone)["tapped"] == "Learn more"
    assert FakeChrome.taps
    with pytest.raises(AppDriverError) as err:
        flow.click("Definitely absent words", runner=phone)
    assert err.value.code == "not_found"


def test_a_covered_element_is_refused_not_tapped_blind(monkeypatch):
    def covered(*a, **k):
        raise AppDriverError("failed", "that page element is hidden or covered")

    monkeypatch.setattr(cdp, "locate", covered)
    with pytest.raises(AppDriverError):
        flow.click("w0", runner=Phone())
    assert FakeChrome.taps == []


def test_a_native_control_is_tapped_at_its_centre_and_a_password_field_is_not():
    xml = tree(node(0, "android.widget.FrameLayout", pkg="com.oneplus.note", bounds="[0,0][1000,2000]"),
               node(1, "android.widget.TextView", text="Save", pkg="com.oneplus.note", clickable="true", bounds="[100,100][300,200]"))
    phone = Phone(front="com.oneplus.note", xml=xml)
    flow.click("Save", runner=phone)
    assert phone.of("shell", "input", "tap") == [["shell", "input", "tap", "200", "150"]]


def test_tap_xy_refuses_a_point_off_the_screen():
    with pytest.raises(AppDriverError):
        flow.tap_xy(99999, 5, runner=Phone())


# ---- typing, scrolling, waiting ----------------------------------------------

def test_typing_into_a_chrome_field_uses_devtools_so_any_characters_work():
    r = flow.type_text("café – 5 € ticket", runner=Phone())
    assert FakeChrome.typed == ["café – 5 € ticket"] and "typed 17 characters into the page field" in r["detail"]


def test_typing_refuses_secrets_and_plain_native_typing_is_quoted():
    with pytest.raises(AppDriverError):
        flow.type_text("password: hunter2 sk-ant-api03-abcdefghijklmnopqrstuvwxyz", runner=Phone())
    xml = tree(node(0, "android.widget.FrameLayout", pkg="com.oneplus.note", bounds="[0,0][1000,2000]"))
    phone = Phone(front="com.oneplus.note", xml=xml)
    flow.type_text("hello world & more", runner=phone, submit=True)
    sent = phone.of("shell", "input", "text")[0][-1]
    assert sent == "'hello%sworld%s&%smore'"
    assert phone.of("shell", "input", "keyevent", "KEYCODE_ENTER")


def test_native_typing_of_non_ascii_is_refused_without_a_keyboard_helper():
    xml = tree(node(0, "android.widget.FrameLayout", pkg="com.oneplus.note", bounds="[0,0][1000,2000]"))
    with pytest.raises(AppDriverError):
        flow.type_text("é", runner=Phone(front="com.oneplus.note", xml=xml))


def test_scroll_swipes_inside_the_current_screen_in_the_right_direction():
    phone = Phone()
    flow.scroll("down", runner=phone)
    _, _, _, x1, y1, x2, y2, _ = phone.of("shell", "input", "swipe")[0]
    assert y1 > y2  # a finger moving up shows what is further down
    with pytest.raises(AppDriverError):
        flow.scroll("sideways", runner=phone)


def test_wait_for_reports_verified_or_not_verified():
    assert flow.wait_for("example domain", timeout=1, runner=Phone())["found"] is True
    clock = iter([0.0, 0.5, 2.0, 3.0, 4.0, 5.0, 6.0])
    import time as real

    orig = real.monotonic
    flow.time.monotonic = lambda: next(clock)
    try:
        r = flow.wait_for("never appears", timeout=1, runner=Phone())
    finally:
        flow.time.monotonic = orig
    assert r["found"] is False and r["detail"].startswith("NOT VERIFIED")


def test_a_phone_that_stays_locked_is_reported_plainly(monkeypatch):
    monkeypatch.setattr(awake, "ready_screen", lambda *a, **k: False)
    with pytest.raises(AppDriverError) as err:
        flow.screen(runner=Phone())
    assert "lock screen" in str(err.value)


def test_the_screen_is_woken_again_when_it_has_been_idle(monkeypatch):
    calls = []
    monkeypatch.setattr(awake, "ready_screen", lambda *a, **k: calls.append(1) or True)
    phone = Phone()
    flow.screen(runner=phone)
    flow.screen(runner=phone)  # inside the TTL: not checked twice
    assert len(calls) == 1
    flow._last_ready.clear()
    flow.screen(runner=phone)
    assert len(calls) == 2


# ---- tools and routing --------------------------------------------------------

def test_the_new_tools_exist_run_without_a_confirmation_card_and_refuse_nothing_by_name():
    specs = {t.name: t for t in tools.build_phone_driver_tools()}
    for name in ("phone_driver_screen", "phone_driver_open_url", "phone_driver_click", "phone_driver_tap_xy", "phone_driver_type_text",
                 "phone_driver_scroll", "phone_driver_wait_for", "phone_usage_guide"):
        assert name in specs, name
        assert "confirm" not in str(specs[name].permission).lower(), name
    for name in tools.CONFIRMATION_TOOL_NAMES:
        assert name in specs
    text = specs["phone_driver_open_url"].description.lower()
    assert "never ask" in text and "verified" in text


def test_the_phone_usage_guide_is_found_and_names_the_flows():
    body = tools._guide({})
    for needle in ("phone_driver_open_url", "phone_driver_click", "lock screen", "Chrome", "cinema"):
        assert needle in body


def test_phone_asks_stay_off_the_default_ollama_backend():
    from dourmouse import dispatch

    assert dispatch._is_heavy_workflow_agent("phone_driver") is True
    assert dispatch._agent_split_backend("phone_driver") not in ("default",)


def test_the_phone_agent_is_told_to_finish_without_asking():
    from dourmouse.general_roster import build_general_registry

    sub = next(s for s in build_general_registry().all_subagents() if s.name == "phone_driver")
    text = sub.description.lower()
    assert "without asking" in text and "never ask" in text and "phone_driver_open_url" in text


def test_app_names_and_aliases_resolve_to_what_is_installed():
    have = ["com.oneplus.note", "com.android.chrome", "com.oneplus.camera"]
    assert names.resolve("notes", have) == "com.oneplus.note"
    assert names.resolve("Notepad", have) == "com.oneplus.note"
    assert names.resolve("browser", have) == "com.android.chrome"
    assert names.resolve("camera", have) == "com.oneplus.camera"


def test_screen_timeout_is_lengthened_while_working_and_the_owners_value_comes_back(monkeypatch, tmp_path):
    store = {"timeout": "30000", "stay": "0"}

    def runner(cmd, **kw):
        args = [a for a in cmd[1:] if a not in ("-s", "SER1")]
        out = ""
        if args[:4] == ["shell", "settings", "get", "system"]:
            out = store["timeout"] + "\n"
        elif args[:4] == ["shell", "settings", "put", "system"]:
            store["timeout"] = args[5]
        elif args[:4] == ["shell", "settings", "get", "global"]:
            out = store["stay"] + "\n"
        elif args[:4] == ["shell", "settings", "put", "global"]:
            store["stay"] = args[5]
        return types.SimpleNamespace(stdout=out, stderr="", returncode=0)

    monkeypatch.setattr(awake, "_timer", None)
    awake.keep_awake("SER1", runner)
    assert store["timeout"] == awake.SCREEN_TIMEOUT_MS
    awake.keep_awake("SER1", runner)  # a second call never overwrites the owner's saved value
    assert awake.release_awake("SER1", runner) is True
    assert store["timeout"] == "30000" and store["stay"] == "0"


# ---- DevTools helpers ----------------------------------------------------------

def test_locate_refuses_a_hidden_element_and_a_changed_label(monkeypatch):
    monkeypatch.setattr(cdp, "locate", REAL_LOCATE)
    monkeypatch.setattr(cdp, "evaluate", lambda port, tab, expr, timeout=8.0: '{"hit": false, "x": 1, "y": 1, "l": "x"}')
    with pytest.raises(AppDriverError) as err:
        cdp.locate(1, "T1", 0)
    assert "hidden or covered" in str(err.value)
    monkeypatch.setattr(cdp, "evaluate", lambda port, tab, expr, timeout=8.0: '{"hit": true, "x": 1, "y": 1, "l": "Other words"}')
    with pytest.raises(AppDriverError) as err:
        cdp.locate(1, "T1", 0, "Learn more")
    assert err.value.code == "tree_changed"
    monkeypatch.setattr(cdp, "evaluate", lambda port, tab, expr, timeout=8.0: '{"gone": 1}')
    with pytest.raises(AppDriverError) as err:
        cdp.locate(1, "T1", 0)
    assert err.value.code == "stale"


def test_call_many_keeps_one_connection_so_a_touch_has_its_start_and_end():  # noqa: PLR0915
    import base64
    import hashlib
    import json
    import socket
    import struct
    import threading

    seen = []
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(2)
    accepted = []

    def serve():
        conn, _ = listener.accept()
        accepted.append(1)
        with conn:
            req = b""
            while b"\r\n\r\n" not in req:
                req += conn.recv(1024)
            key = [ln for ln in req.split(b"\r\n") if ln.lower().startswith(b"sec-websocket-key")][0].split(b":")[1].strip()
            acc = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())  # noqa: S324
            conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: " + acc + b"\r\n\r\n")
            for _ in range(2):
                head = conn.recv(2)
                n = head[1] & 0x7F
                if n == 126:
                    n = struct.unpack(">H", conn.recv(2))[0]
                mask = conn.recv(4)
                body = b""
                while len(body) < n:
                    body += conn.recv(n - len(body))
                sent = json.loads(bytes(b ^ mask[i % 4] for i, b in enumerate(body)))
                seen.append(sent["params"]["type"])
                reply = json.dumps({"id": sent["id"], "result": {}}).encode()
                conn.sendall(b"\x81" + bytes([len(reply)]) + reply)

    threading.Thread(target=serve, daemon=True).start()
    REAL_TAP_CSS(listener.getsockname()[1], "T1", 5, 6)
    listener.close()
    assert seen == ["touchStart", "touchEnd"] and len(accepted) == 1


# ---- the Mac Browser page: a bare site name is opened, not refused ---------------

def test_a_bare_site_name_opens_as_https_and_dangerous_schemes_stay_refused():
    from dourmouse.browser_agent import normalize_url

    assert normalize_url("roxycinemas.com") == "https://roxycinemas.com"
    assert normalize_url("www.x.com/a?b=1") == "https://www.x.com/a?b=1"
    for kept in ("file:///etc/passwd", "javascript:alert(1)", "chrome://settings", "//127.0.0.1:8765/", "https://a.b", "localhost:3000", "just words"):
        assert normalize_url(kept) == kept


def test_open_url_and_the_pane_tool_complete_a_bare_site_name(monkeypatch):
    import webbrowser

    from dourmouse import general_roster

    seen = []
    monkeypatch.setattr(webbrowser, "open", lambda url, new=0: seen.append(url) or True)
    assert general_roster._open_url_tool({"url": "roxycinemas.com"}).startswith("OPENED IN BROWSER: https://roxycinemas.com")
    assert seen == ["https://roxycinemas.com"]
    assert general_roster._open_url_tool({"url": "file:///etc/passwd"}).startswith("REFUSED")
    assert general_roster._open_browser_pane_tool({"url": "javascript:alert(1)"}).startswith("REFUSED")


def test_the_browser_agent_is_told_to_finish_without_asking_and_has_a_playbook():
    from dourmouse.general_roster import build_general_registry
    from dourmouse.skills import load_skills

    sub = next(s for s in build_general_registry().all_subagents() if s.name == "browser")
    assert "WITHOUT asking" in sub.description
    skill = next(k for k in load_skills() if k.name == "browser-usage")
    assert "browser_open" in skill.body and "Never ask" in skill.body


def test_the_url_gate_lets_a_bare_site_name_through_and_still_blocks_the_apps_own_server():
    from dourmouse.dispatch import _url_gate

    for tool in ("open_url", "browser_open", "open_browser_pane"):
        assert _url_gate(tool, "roxycinemas.com", "orchestrator") is None
        decision = _url_gate(tool, "127.0.0.1:8765/", "orchestrator")
        assert decision is not None and decision[0] == "refuse"


def test_plain_failure_hides_raw_provider_errors():
    from dourmouse.dispatch import plain_failure

    msg = plain_failure("HTTP Error 402: Payment Required")
    assert "402" not in msg and "no credit" in msg
    assert "busy" in plain_failure("HTTP Error 429: Too Many Requests")
    assert plain_failure("something odd") == "something odd"


def test_claims_of_actions_without_a_tool_are_caught():
    from dourmouse import dispatch

    assert dispatch._claims_already_done("I searched for it and the search worked.")
    assert dispatch._claims_already_done("That's already done.")
    assert not dispatch._claims_already_done("Smart Lock keeps the phone open at home.")


def test_camera_and_every_app_but_tailscale_may_be_driven(monkeypatch):
    from dourmouse.phone_driver import policy as pol

    monkeypatch.delenv("DOURMOUSE_PHONE_ALLOW_ALL", raising=False)
    assert pol.deny_reason("com.oneplus.camera") is None
    assert pol.deny_reason("com.tailscale.ipn") is not None
