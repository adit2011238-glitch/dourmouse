from dourmouse import power_info, privacy
from dourmouse.general_roster import build_general_registry


def test_parse_discharging_with_time():
    out = power_info.parse_pmset("Now drawing from 'Battery Power'\n -InternalBattery-0 (id=1)\t64%; discharging; 3:12 remaining present: true")
    assert out == ["POWER SOURCE: Battery Power", "BATTERY: 64%, discharging, 3:12 remaining"]


def test_parse_charging_no_estimate_and_no_battery():
    assert power_info.parse_pmset("Now drawing from 'AC Power'\n -InternalBattery-0 (id=1)\t80%; charging; (no estimate) present: true")[1] == "BATTERY: 80%, charging, (no estimate)"
    assert "none found" in power_info.parse_pmset("Now drawing from 'AC Power'")[1]


def test_system_info_reports_battery_without_a_shell_command(monkeypatch):
    monkeypatch.setattr(power_info, "battery_lines", lambda: ["POWER SOURCE: AC Power", "BATTERY: 100%, charged"])
    spec = next(t for t in build_general_registry().get_subagent("system").tools if t.name == "system_info")
    assert "battery" in spec.description
    assert "BATTERY: 100%, charged" in spec.handler({})


def test_withheld_messages_never_send_the_owner_to_settings():
    for msg in (privacy._not_sent_consent("files"), privacy._not_sent_private("files")):
        assert msg.startswith("NOT SENT") and "Do not tell them to change a setting" in msg
        assert "SETTINGS" not in msg
