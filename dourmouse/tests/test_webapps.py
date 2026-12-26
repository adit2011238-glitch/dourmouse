"""Apps pane embedded web apps (Spotify) and display placement: pure helpers tested in node."""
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
    code = f"const w=require({json.dumps(str(ROOT / 'electron/webapps.js'))});console.log(JSON.stringify({expr}))"
    return json.loads(subprocess.check_output([NODE, "-e", code], text=True))


def test_external_and_laptop_pick():
    assert run(f"w.pickDisplay({json.dumps(D)},7,'external').id") == 9
    assert run(f"w.pickDisplay({json.dumps(D)},9,'laptop').id") == 7
    assert run(f"w.pickDisplay({json.dumps(D)},7,'next',7).id") == 9
    assert run(f"w.pickDisplay({json.dumps(D)},7,2).id") == 9
    assert run(f"w.pickDisplay({json.dumps(D)},7,'bogus').id") == 7


def test_external_missing_falls_back():
    one = json.dumps(D[:1])
    assert run(f"w.pickDisplay({one},7,'external').id") == 7


def test_window_plan_lands_inside_chosen_display():
    p = run(f"w.planOpen({{id:'spotify',target:'window',display:'external'}},{json.dumps(D)},7)")
    b = p["bounds"]
    assert p["display"] == 9 and b["x"] >= 1512 and b["x"] + b["width"] <= 1512 + 2560


def test_pane_plan_and_unknown_app():
    assert run(f"w.planOpen({{id:'spotify'}},{json.dumps(D)},7).target") == "pane"
    assert run(f"w.planOpen({{id:'nope'}},{json.dumps(D)},7).ok") is False


def test_host_allowlist():
    assert run("w.hostAllowed('spotify','https://open.spotify.com/x')")
    assert not run("w.hostAllowed('spotify','http://open.spotify.com/')")
    assert not run("w.hostAllowed('spotify','https://evilspotify.com/')")


def test_voice_plan_puts_main_on_monitor_and_orb_on_laptop():
    p = run(f"w.planVoice({json.dumps(D)},9)")
    assert p["orb"] == 7 and p["main"] == 9
    one = run(f"w.planVoice({json.dumps(D[:1])},7)")
    assert one["orb"] == 7 and one["main"] is None
