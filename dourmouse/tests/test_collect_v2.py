"""Round-two data: what the local model reads, and the wall between training tasks and the test tasks."""
import json

from dourmouse.finetune import collect_v2 as c
from dourmouse.finetune.realtask import TASKS

SUMMARY = ("URL: https://en.wikipedia.org/wiki/Axolotl\nTITLE: Axolotl - Wikipedia\nSNAPSHOT: #1.\nELEMENTS:\n"
           "- e90 [a] 'Donate'\n- e91 [a] 'Regeneration'\nPAGE TEXT: write to someone@example.org about the 299 792 458 m/s")


def test_view_numbers_elements_and_maps_them_back():
    prompt, idmap = c.view("show regeneration of the axolotl", SUMMARY, [])
    assert "someone@example.org" not in prompt and "<EMAIL>" in prompt and "299 792 458" in prompt
    short = next(k for k, v in idmap.items() if v == "e91")
    assert c.real_call({"name": "browser_click", "arguments": {"target": short}}, idmap)["arguments"]["target"] == "e91"


def test_every_test_task_is_refused_as_training():
    for t in TASKS:
        assert c.touches_test({"goal": t["goal"], "pages": t["pages"]}), t["id"]
    for url, _ in [("https://en.wikipedia.org/wiki/Mount_Everest", 0), ("https://news.ycombinator.com/newest", 0)]:
        assert c.test_page(url)
    assert not c.touches_test({"goal": "what do axolotls eat", "pages": [(r"wikipedia\.org/wiki/Axolotl$", "worm")]})


def test_build_keeps_successful_runs_only(tmp_path):
    row = {"goal": "g", "prompt": "GOAL g\nPAGE (none open)", "page": "https://en.wikipedia.org/wiki/Axolotl",
           "call": {"name": "browser_open", "arguments": {"url": "https://en.wikipedia.org/wiki/Axolotl"}}}
    lines = [{"goal_key": f"g{i}", "ok": i % 5 != 0, "cost": 0, "rows": [dict(row, prompt=f"GOAL g{i}")]} for i in range(200)]
    (tmp_path / "traj_w0.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
    m = c.build(tmp_path, tmp_path / "data")
    assert sum(m["counts"].values()) == 160 and m["counts"]["test"] > 0
