"""Apps screen: which display a tab's own window opens on (pure helpers tested in node)."""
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


def run(expr):
    code = f"const w=require({json.dumps(str(ROOT / 'electron/appview.js'))});console.log(JSON.stringify({expr}))"
    return json.loads(subprocess.check_output([NODE, "-e", code], text=True))


def test_laptop_and_monitor_pick_the_right_display():
    assert run(f"w.pickDisplay({json.dumps(D)},7,'monitor').id") == 9
    assert run(f"w.pickDisplay({json.dumps(D)},9,'laptop').id") == 7
    assert run(f"w.pickDisplay({json.dumps(D)},7,'next',7).id") == 9
    assert run(f"w.pickDisplay({json.dumps(D)},7,2).id") == 9
    assert run(f"w.pickDisplay({json.dumps(D)},7,'bogus').id") == 7


def test_only_the_laptop_screen_means_monitor_falls_back_to_it():
    one = json.dumps(D[:1])
    assert run(f"w.pickDisplay({one},7,'monitor').id") == 7
    assert run("w.pickDisplay([],7,'monitor')") is None


def test_popout_is_centred_on_the_chosen_display_and_needs_a_real_pid():
    p = run(f"w.planPopout({{pid:812,title:'Notes',display:'monitor'}},{json.dumps(D)},7)")
    assert p["ok"] and p["display"] == 9 and p["bounds"] == {"x": 1512 + 730, "y": 320, "width": 1100, "height": 760}
    small = run(f"w.planPopout({{pid:5,display:'laptop'}},{json.dumps([{'id': 1, 'internal': True, 'workArea': {'x': 0, 'y': 0, 'width': 800, 'height': 600}}])},1)")
    assert small["bounds"]["width"] == 800 and small["bounds"]["height"] == 600
    for bad in ("{pid:'../x'}", "{pid:0}", "{pid:1.5}", "{}"):
        assert run(f"w.planPopout({bad},{json.dumps(D)},7).ok") is False
