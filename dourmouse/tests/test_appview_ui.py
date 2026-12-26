"""Apps screen: the pure parts of the grid and of the live stage (where a click lands, which key means what)."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(not NODE, reason="node not installed")


def run(module, expr):
    code = f"import * as m from {json.dumps('file://' + str(ROOT / 'ui/assets/os' / module))};console.log(JSON.stringify({expr}))"
    return json.loads(subprocess.check_output([NODE, "--input-type=module", "-e", code], text=True))


APPS = [{"name": "Notes", "bundle_id": "com.apple.Notes"}, {"name": "Spotify", "bundle_id": "com.spotify.client"},
        {"name": "Calculator", "bundle_id": "com.apple.calculator"}, {"name": "Pages Notes Helper", "bundle_id": "x"}]


def test_search_matches_every_word_and_puts_names_that_start_with_it_first():
    out = run("screens/apps/grid.js", f"m.filterApps({json.dumps(APPS)}, 'no').map((a) => a.name)")
    assert out == ["Notes", "Pages Notes Helper"]
    assert run("screens/apps/grid.js", f"m.filterApps({json.dumps(APPS)}, 'notes helper').map((a) => a.name)") == ["Pages Notes Helper"]
    assert len(run("screens/apps/grid.js", f"m.filterApps({json.dumps(APPS)}, '  ')")) == 4


def test_the_permission_card_shows_until_screen_access_is_granted():
    assert run("screens/apps/grid.js", "m.screenCard('granted')") is None
    card = run("screens/apps/grid.js", "m.screenCard('denied')")
    assert "Screen Recording" in card["steps"] and "reopen" in card["steps"]


def test_allowed_matches_by_bundle_id_or_name():
    allowed = [{"name": "notes", "bundle_id": ""}, {"name": "x", "bundle_id": "com.spotify.client"}]
    assert run("screens/apps/grid.js", f"m.isAllowed({json.dumps(allowed)}, {json.dumps(APPS[0])})") is True
    assert run("screens/apps/grid.js", f"m.isAllowed({json.dumps(allowed)}, {json.dumps(APPS[1])})") is True
    assert run("screens/apps/grid.js", f"m.isAllowed({json.dumps(allowed)}, {json.dumps(APPS[2])})") is False
    assert run("screens/apps/grid.js", "[m.initial('  éclair'), m.initial('')]") == ["É", "?"]


def test_a_click_maps_into_the_window_and_the_black_bars_do_not():
    box = {"left": 100, "top": 50, "width": 800, "height": 400}  # a 400x400 picture sits centred, 200px bars each side
    f = lambda x, y: run("appview/stage.js", f"m.frameFraction({json.dumps(box)}, 400, 400, {x}, {y})")  # noqa: E731
    assert f(500, 250) == {"x": 0.5, "y": 0.5}
    assert f(300, 50) == {"x": 0, "y": 0} and f(700, 450) == {"x": 1, "y": 1}
    assert f(250, 250) is None and f(800, 250) is None
    assert run("appview/stage.js", f"m.frameFraction({json.dumps(box)}, 0, 0, 500, 250)") is None


def test_keys_become_text_named_keys_or_shortcuts():
    k = lambda e: run("appview/stage.js", f"m.keyRequest({json.dumps(e)})")  # noqa: E731
    assert k({"key": "7"}) == {"kind": "text", "text": "7"}
    assert k({"key": "A", "shiftKey": True}) == {"kind": "text", "text": "A"}
    assert k({"key": "Enter"}) == {"kind": "key", "key": "enter", "modifiers": []}
    assert k({"key": "c", "metaKey": True}) == {"kind": "key", "key": "c", "modifiers": ["meta"]}
    assert k({"key": "ArrowDown", "shiftKey": True}) == {"kind": "key", "key": "down", "modifiers": ["shift"]}
    assert k({"key": "Shift", "shiftKey": True}) is None and k({"key": "F5"}) is None


def test_wheel_down_scrolls_the_app_down():
    out = run("appview/stage.js", "m.wheelRequest({deltaX: 0, deltaY: 30, deltaMode: 0}, {x: .5, y: .5})")
    assert out == {"kind": "scroll", "x": 0.5, "y": 0.5, "dx": 0, "dy": -30}
