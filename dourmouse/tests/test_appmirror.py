"""Mirror any Mac app window into a Dourmouse window: pure helpers tested in node."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(not NODE, reason="node not installed")

D = [{"id": 7, "internal": True, "workArea": {"x": 0, "y": 25, "width": 1512, "height": 900}},
     {"id": 9, "internal": False, "workArea": {"x": 1512, "y": 0, "width": 2560, "height": 1400}}]
SRC = [{"id": "window:1:0", "name": "Notes"}, {"id": "window:2:0", "name": "Dourmouse"}, {"id": "window:3:0", "name": "  "},
       {"id": "window:1:0", "name": "Notes"}, {"id": "window:4:0", "name": "Doc - Pages"}]


def run(expr):
    code = f"const m=require({json.dumps(str(ROOT / 'electron/appmirror.js'))});console.log(JSON.stringify({expr}))"
    return json.loads(subprocess.check_output([NODE, "-e", code], text=True))


def test_clean_sources_drops_own_blank_and_duplicate_windows():
    out = run(f"m.cleanSources({json.dumps(SRC)})")
    assert [s["id"] for s in out] == ["window:1:0", "window:4:0"]
    assert out[1]["app"] == "Pages" and out[0]["app"] == "Notes"


def test_permission_card_only_when_not_granted():
    assert run("m.permissionCard('granted')") is None
    card = run("m.permissionCard('denied')")
    assert "Screen Recording" in card["help"] and "quit and reopen" in card["help"]


def test_plan_places_on_the_chosen_display():
    srcs = run(f"m.cleanSources({json.dumps(SRC)})")
    plan = run(f"m.planMirror({{source:'window:1:0',display:'external'}},{json.dumps(srcs)},{json.dumps(D)},7)")
    assert plan["ok"] and plan["display"] == 9 and plan["bounds"]["x"] >= 1512
    gone = run(f"m.planMirror({{source:'nope'}},{json.dumps(srcs)},{json.dumps(D)},7)")
    assert not gone["ok"]


def test_mirror_page_escapes_the_title_and_cannot_break_out_of_the_script():
    page = run("m.mirrorPage({id:'window:1:0</script><b>',title:'<b>x</b>'})")
    assert "<title>&lt;b&gt;x&lt;/b&gt;</title>" in page
    assert page.count("</script>") == 1 and "\\u003c/script>" in page
