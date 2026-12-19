"""The learn-by-doing cycle keeps Claude's steps after the model loops, and never the model's own failed steps."""
from dourmouse.finetune import learn


class FakeBrowser:
    class b:  # noqa: N801
        @staticmethod
        def browser_snapshot(_):
            return f"URL: {FakeBrowser.url}\nTITLE: t\n"

    url = "about:blank"

    def reset(self):
        FakeBrowser.url = "about:blank"

    def state(self):
        return FakeBrowser.url, "axolotl eats worms"

    def act(self, call):
        FakeBrowser.url = call["arguments"]["url"]
        return "OPENED"


class Says:
    def __init__(self, url):
        self.url = url

    def ask(self, _):
        return '{"name": "browser_open", "arguments": {"url": "%s"}}' % self.url, 0.0


def test_claude_takes_over_on_a_loop_and_only_its_steps_are_kept():
    spec = {"goal": "what do axolotls eat", "pages": [(r"wiki/Axolotl$", "worms")]}
    row = learn.one_task(FakeBrowser(), Says("https://en.wikipedia.org/wiki/Salamander"), Says("https://en.wikipedia.org/wiki/Axolotl"), spec)
    assert row["ok"] and row["by"] == "claude"
    assert [r["call"]["arguments"]["url"] for r in row["rows"]] == ["https://en.wikipedia.org/wiki/Axolotl"]
    assert "DID browser_open https://en.wikipedia.org/wiki/Salamander ok" in row["rows"][0]["prompt"]
