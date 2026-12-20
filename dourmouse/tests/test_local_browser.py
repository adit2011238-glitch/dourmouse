"""The experimental local browser model: off by default, allowed little, and hands over when it should."""
import pytest

from dourmouse import config
from dourmouse import local_browser as lb


class Page:
    def __init__(self, summary="", url="about:blank", out="OPENED"):
        self._url, self._summary, self.out, self.acted = url, summary, out, []

    def url(self):
        return self._url

    def summary(self):
        return self._summary

    def act(self, name, args):
        self.acted.append((name, args))
        if name == "browser_open":
            self._url = args["url"]
        return self.out


def says(*replies):
    it = iter(replies)
    return lambda _prompt: next(it)


def open_(url):
    return '{"name": "browser_open", "arguments": {"url": "%s"}}' % url


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setattr(config, "local_browser_model_enabled", lambda: True)


def run(page, *replies):
    assert lb.start("find the thing", page=page, ask=says(*replies), wait=True) == ""
    return lb.status()


def test_off_by_default_nothing_runs(tmp_path, monkeypatch):
    monkeypatch.setenv("DOURMOUSE_CONFIG_DIR", str(tmp_path))
    assert config.local_browser_model_enabled() is False
    assert lb.start("x", ask=says()) == "the local browser model is off"


def test_it_opens_a_public_page_and_finishes(on):
    page = Page()
    state = run(page, open_("https://en.wikipedia.org/wiki/Axolotl"), '{"name": "done", "arguments": {}}')
    assert state["outcome"] == "done" and page.acted[0][0] == "browser_open"


def test_a_repeat_hands_over(on):
    url = "https://en.wikipedia.org/wiki/Axolotl"
    state = run(Page(), open_(url), open_(url))
    assert state["outcome"] == "handover" and "repeating" in state["reason"]


def test_two_failures_hand_over(on):
    state = run(Page(out="FAILED: no"), open_("https://a.example.org/1"), open_("https://a.example.org/2"))
    assert state["reason"] == "two steps in a row failed"


def test_a_button_or_a_password_page_is_not_touched(on):
    page = Page("URL: x\n- e4 [button] 'Delete account'\n", "https://example.org/settings")
    state = run(page, '{"name": "browser_click", "arguments": {"target": "e1"}}')
    assert state["outcome"] == "handover" and page.acted == []
    page = Page("URL: x\n- e4 [input:password] 'Password'\n", "https://example.org/a")
    assert run(page)["reason"] == "this page asks for a password" and page.acted == []


def test_only_links_and_search_boxes():
    els = {"e1": ("a", "History"), "e2": ("button", "History"), "e3": ("input:search", "Search"), "e4": ("input", "Your name"), "e5": ("a", "Sign out")}
    assert lb.not_allowed("browser_click", {"target": "e1"}, els, "") == ""
    assert lb.not_allowed("browser_click", {"target": "e2"}, els, "")
    assert lb.not_allowed("browser_click", {"target": "e5"}, els, "")
    assert lb.not_allowed("browser_fill", {"target": "e3", "value": "owls"}, els, "") == ""
    assert lb.not_allowed("browser_fill", {"target": "e4", "value": "x"}, els, "")
    assert lb.not_allowed("browser_press", {"key": "Enter"}, els, "browser_open")


def test_a_private_page_left_open_is_not_read_and_does_not_block_a_new_search(on):
    page = Page("URL: x\n- e1 [a] 'Films'\n", "http://100.73.24.117:8096/web/")
    page.summary = lambda: (_ for _ in ()).throw(AssertionError("the private page was read")) if "100." in page.url() else "URL: y\n"
    state = run(page, open_("https://en.wikipedia.org/wiki/United_Arab_Emirates"), '{"name": "done", "arguments": {}}')
    assert state["outcome"] == "done"
