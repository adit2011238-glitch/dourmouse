"""Apps screen engine: scanning installed apps, picking a window, mapping and validating input (pure parts)."""
import plistlib

import pytest

from dourmouse import appview as av


def make_app(root, name, **info):
    contents = root / f"{name}.app" / "Contents"
    contents.mkdir(parents=True)
    (contents / "Info.plist").write_bytes(plistlib.dumps({"CFBundleName": name, "CFBundleIdentifier": f"com.test.{name.lower()}", **info}))


def test_scan_lists_user_apps_sorted_one_folder_deep_without_helpers_or_repeats(tmp_path):
    a, b = tmp_path / "A", tmp_path / "B"
    (a / "Utilities").mkdir(parents=True)
    b.mkdir()
    make_app(a, "Notes")
    make_app(a / "Utilities", "Terminal")
    make_app(a, "Agent", LSUIElement=True)
    make_app(a, "Daemon", LSBackgroundOnly=True)
    make_app(b, "Notes")  # same bundle id as the one in A: listed once
    make_app(b, "Calculator", CFBundleDisplayName="Calc")
    (a / "Broken.app" / "Contents").mkdir(parents=True)  # no Info.plist
    (a / "Garbled.app" / "Contents").mkdir(parents=True)
    (a / "Garbled.app" / "Contents" / "Info.plist").write_text("<?xml version=\"1.0\"?>\n<plist><dict><key>x</key>\n&bad;\n")
    apps = av.scan_apps([str(a), str(b), str(tmp_path / "missing")])
    assert [x["name"] for x in apps] == ["Calc", "Notes", "Terminal"]
    assert apps[1]["path"].startswith(str(a)) and apps[1]["bundle_id"] == "com.test.notes"


def row(pid, num, x, y, w, h, layer=0, on=True, name=""):
    return {"kCGWindowOwnerPID": pid, "kCGWindowNumber": num, "kCGWindowLayer": layer, "kCGWindowIsOnscreen": on,
            "kCGWindowName": name, "kCGWindowBounds": {"X": x, "Y": y, "Width": w, "Height": h}}


def test_pick_window_takes_the_biggest_normal_window_of_that_app():
    rows = [row(5, 1, 0, 0, 30, 20), row(5, 2, 10, 10, 800, 600, name="Doc"), row(5, 3, 0, 0, 2000, 40, layer=25),
            row(5, 4, 0, 0, 900, 900, on=False), row(6, 9, 0, 0, 3000, 3000), row(5, 5, 50, 50, 500, 300)]
    w = av.pick_window(rows, 5)
    assert w["window_id"] == 2 and w["title"] == "Doc" and (w["width"], w["height"]) == (800, 600)
    assert av.pick_window(rows, 77) is None


def test_to_global_maps_fractions_into_the_window_and_clamps():
    win = {"x": 100, "y": 50, "width": 400, "height": 200}
    assert av.to_global(win, 0.5, 0.5) == (300, 150)
    assert av.to_global(win, -3, 9) == (100, 250)
    with pytest.raises(av.AppViewError):
        av.to_global(win, "x", 0)
    with pytest.raises(av.AppViewError):
        av.to_global(win, float("nan"), 0)


def test_parse_input_accepts_real_requests_and_rejects_bad_ones():
    c = av.parse_input({"kind": "click", "x": 0.2, "y": 0.9, "count": 2})
    assert c["fx"] == 0.2 and c["fy"] == 0.9 and c["count"] == 2 and c["button"] == "left"
    assert av.parse_input({"kind": "scroll", "x": .5, "y": .5, "dy": -99999})["dy"] == -2000
    k = av.parse_input({"kind": "key", "key": "C", "modifiers": ["meta", "meta"]})
    assert k["key"] == "c" and k["modifiers"] == ["meta"]
    assert av.parse_input({"kind": "text", "text": "x" * 900})["text"] == "x" * av.MAX_TEXT
    for bad in ({"kind": "nope"}, {"kind": "click", "x": 0, "y": 0, "button": "middle"}, {"kind": "key", "key": "bogus"},
                {"kind": "key", "key": "a", "modifiers": ["super"]}, {"kind": "text", "text": ""}, {"kind": "scroll", "x": 0, "y": 0, "dy": "a"}):
        with pytest.raises(av.AppViewError):
            av.parse_input(bad)


def test_every_named_key_and_character_has_a_code():
    assert av.KEY_CODES["enter"] == 36 and av._char_code("c") == 8 and av._char_code("1") == 18
    with pytest.raises(av.AppViewError):
        av._char_code("é")


def test_route_only_opens_apps_the_scan_lists(monkeypatch):
    from dourmouse.os_api import ApiError, Request
    from dourmouse.os_api import appview as route

    monkeypatch.setattr(av, "scan_apps", lambda *a: [{"name": "Notes", "bundle_id": "x", "path": "/Applications/Notes.app"}])
    called = []
    monkeypatch.setattr(av, "launch", lambda path, bid: called.append(path) or {"pid": 9, "window": {"window_id": 1}})
    with pytest.raises(ApiError) as e:
        route.open_app(Request(server=None, body={"path": "/bin/sh"}))
    assert e.value.status == 404 and not called
    status, body = route.open_app(Request(server=None, body={"path": "/Applications/Notes.app"}))
    assert status == 200 and body["pid"] == 9 and called == ["/Applications/Notes.app"]


def test_pid_by_path_reads_the_process_table_not_the_cached_workspace_list(monkeypatch):
    import subprocess

    from dourmouse import appview

    table = "  101 /usr/bin/other\n  4242 /System/Applications/Notes.app/Contents/MacOS/Notes -flag\n"

    class Done:
        stdout = table

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: Done())
    assert appview.pid_by_path("/System/Applications/Notes.app") == 4242
    assert appview.pid_by_path("/System/Applications/Mail.app") is None
    assert appview.pid_by_path("") is None
