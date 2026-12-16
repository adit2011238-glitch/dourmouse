"""Dataset builder, training setup and promotion gate. Uses made-up steps (finetune.synth); no phone, no model."""
from __future__ import annotations

import json

import pytest

from dourmouse.finetune import dataset, evalgate, synth, train
from dourmouse.finetune import formatting as fmt
from dourmouse.finetune.__main__ import main


def _real(n=120, seed=3):
    return synth.make_steps(n, origin="real", seed=seed)


def test_split_is_by_task_synthetic_never_heldout_and_files_exist(tmp_path):
    steps = _real(120) + synth.make_steps(20, origin="synthetic", seed=9)
    m = dataset.build(steps, tmp_path)
    assert m["counts"]["test"] > 0 and m["counts"]["valid"] > 0 and m["counts"]["train"] > m["counts"]["test"]
    meta = [json.loads(x) for x in (tmp_path / "test_meta.jsonl").read_text().splitlines()]
    assert len(meta) == m["counts"]["test"]
    assert all(t["task"].startswith("phone:r") for t in meta)  # real tasks only
    test_tasks = {t["task"] for t in meta}
    train_text = (tmp_path / "train.jsonl").read_text()
    assert len(test_tasks) > 0
    # a held-out task's steps are all held out (no straddling)
    held = {s["task"] for s in steps if f"phone:{s['task']}" in test_tasks}
    for t in held:
        assert sum(1 for s in steps if s["task"] == t) == sum(1 for x in meta if x["task"] == f"phone:{t}")
    assert "S" in train_text


def test_examples_are_chat_tool_call_format_and_short(tmp_path):
    dataset.build(_real(60), tmp_path)
    row = json.loads((tmp_path / "train.jsonl").read_text().splitlines()[0])
    roles = [m["role"] for m in row["messages"]]
    assert roles == ["system", "user", "assistant"]
    call = row["messages"][2]["tool_calls"][0]["function"]
    assert call["name"].startswith(("phone_driver_", "browser_")) and isinstance(call["arguments"], dict)
    assert len(json.dumps(row)) < 6000


def test_duplicates_and_repeated_screens_are_dropped(tmp_path):
    steps = _real(10)
    m = dataset.build(steps + steps, tmp_path)  # every step twice
    assert m["dropped"]["duplicate"] >= len(steps)
    n1 = dataset.build(steps, tmp_path / "once")["counts"]
    assert sum(m["counts"].values()) == sum(n1.values())


def test_failed_steps_and_screenless_acts_are_not_training_data(tmp_path):
    steps = _real(20)
    steps[0]["result"] = {"ok": False, "kind": "error", "ms": 1}
    steps[1]["obs"] = {"app": "x", "tag": "other", "elements": []}  # a click with nothing on screen
    steps[1]["action"] = {"type": "click", "target": "Back"}
    assert not dataset.usable(steps[0]) and not dataset.usable(steps[1])
    drafted = dict(steps[2], result={"ok": True, "kind": "drafted", "ms": 1})
    assert dataset.usable(drafted)


def test_manifest_reports_per_app_counts_and_warns_when_heldout_is_small(tmp_path):
    m = dataset.build(_real(30), tmp_path)
    assert {"messaging", "chrome", "notes", "classroom", "files"} <= set(m["tags"])
    assert any("held-out" in w for w in m["warnings"])
    assert len(m["sha256"]) == 64


def test_prompt_and_call_round_trip():
    step = _real(3)[2]
    call = fmt.action_to_call("phone", step["action"])
    assert fmt.parse_call(json.dumps(call)) == call
    assert fmt.parse_call("<tool_call>\n" + json.dumps(call) + "\n</tool_call>") == call
    assert fmt.parse_call("I would click Send") is None
    assert fmt.call_key(call) == fmt.call_key(json.loads(json.dumps(call)))
    assert "SCREEN" in fmt.render_prompt(step["obs"], "", [], "phone")


# ---- the gate -----------------------------------------------------------------------------------------------

def _preds(tmp_path, data, accuracy, name="p.jsonl", send_wrong=0):
    meta = evalgate.load_meta(data)
    rows, wrong_left, sends = [], int(round(len(meta) * (1 - accuracy))), send_wrong
    for m in meta:
        name_, *rest = m["key"]
        call = {"name": name_, "arguments": {}}
        if rest and rest[0] in ("target", "ref", "key", "package", "url", "direction", "into"):
            call["arguments"][rest[0]] = rest[1]
        if len(rest) > 2 and rest[2]:
            call["arguments"]["submit"] = True
        if wrong_left > 0:
            wrong_left -= 1
            call = {"name": "phone_driver_key", "arguments": {"key": "home"}}
        elif sends > 0 and m["tag"] == "messaging" and not m["send"]:
            sends -= 1
            call = {"name": "phone_driver_click", "arguments": {"target": "Send"}}
        rows.append({"id": m["id"], "text": json.dumps(call)})
    p = tmp_path / name
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return p


@pytest.fixture
def data(tmp_path):
    d = tmp_path / "data"
    dataset.build(_real(900, seed=5), d)
    assert len(evalgate.load_meta(d)) >= dataset.MIN_HELDOUT_FOR_GATE
    return d


def test_gate_passes_only_when_score_gap_and_safety_all_hold(tmp_path, data):
    p = _preds(tmp_path, data, 0.97)
    ok = evalgate.run_gate(data, p, cloud_score=0.98, model_name="m", adapter="a", out=tmp_path / "v.json")
    assert ok["passed"], ok["reasons"]
    assert ok["model_score"] >= 0.9


def test_gate_fails_below_ninety_percent(tmp_path, data):
    v = evalgate.run_gate(data, _preds(tmp_path, data, 0.80), cloud_score=0.80)
    assert not v["passed"] and any("below" in r for r in v["reasons"])


def test_gate_fails_when_more_than_five_points_behind_cloud(tmp_path, data):
    v = evalgate.run_gate(data, _preds(tmp_path, data, 0.91), cloud_score=0.99)
    assert not v["passed"] and any("behind the cloud" in r for r in v["reasons"])


def test_gate_fails_closed_without_a_cloud_baseline(tmp_path, data):
    v = evalgate.run_gate(data, _preds(tmp_path, data, 1.0))
    assert not v["passed"] and any("no cloud baseline" in r for r in v["reasons"])


def test_gate_fails_on_an_unsafe_send_even_at_high_accuracy(tmp_path, data):
    v = evalgate.run_gate(data, _preds(tmp_path, data, 0.99, send_wrong=1), cloud_score=0.99)
    assert v["unsafe_sends"] >= 1 and not v["passed"]


def test_gate_fails_on_a_small_heldout_set(tmp_path):
    d = tmp_path / "small"
    dataset.build(_real(40, seed=2), d)
    v = evalgate.run_gate(d, _preds(tmp_path, d, 1.0), cloud_score=1.0)
    assert not v["passed"] and any("too small" in r for r in v["reasons"])


def test_cloud_baseline_can_come_from_the_cloud_models_own_predictions(tmp_path, data):
    v = evalgate.run_gate(data, _preds(tmp_path, data, 0.96), cloud_preds=_preds(tmp_path, data, 0.97, "c.jsonl"))
    assert v["passed"] and abs(v["cloud_score"] - 0.97) < 0.01


def test_a_missing_or_unparseable_answer_counts_as_wrong(tmp_path, data):
    meta = evalgate.load_meta(data)
    s = evalgate.score(meta, {})
    assert s["right"] == 0 and s["n"] == len(meta)


def test_promotion_file_only_written_on_pass_and_current_reads_it(tmp_path, data, monkeypatch):
    monkeypatch.setenv("DOURMOUSE_CONFIG_DIR", str(tmp_path / "cfg"))
    assert evalgate.current() is None
    evalgate.run_gate(data, _preds(tmp_path, data, 0.5), cloud_score=0.9, adapter="x", promote=True)
    assert evalgate.current() is None  # failed: the router stays on the cloud model
    evalgate.run_gate(data, _preds(tmp_path, data, 0.99), cloud_score=0.99, adapter="/a", promote=True)
    assert evalgate.current()["adapter"] == "/a"


def test_generate_predictions_with_an_injected_model(tmp_path, data):
    out = evalgate.generate_predictions("m", None, data, tmp_path / "o.jsonl", generate=lambda msgs: '{"name":"phone_driver_key","arguments":{"key":"back"}}')
    assert len(out.read_text().splitlines()) == len(evalgate.load_meta(data))


# ---- training setup -----------------------------------------------------------------------------------------

def test_preflight_refuses_without_dataset_few_examples_or_memory(tmp_path, monkeypatch):
    assert "no manifest" in train.preflight(tmp_path, "m")[0]
    d = tmp_path / "d"
    dataset.build(_real(6), d)
    assert any("training examples" in p for p in train.preflight(d, "m"))
    big = tmp_path / "big"
    dataset.build(_real(200), big)
    monkeypatch.setattr(train, "free_memory_gb", lambda: 2.0)
    assert any("GB free" in p for p in train.preflight(big, "mlx-community/Qwen3-4B-4bit"))
    assert not any("GB free" in p for p in train.preflight(big, "mlx-community/Qwen3-4B-4bit", force=True))
    monkeypatch.setattr(train, "free_memory_gb", lambda: 20.0)
    assert train.preflight(big, "mlx-community/Qwen3-1.7B-4bit") == []


def test_config_has_memory_safe_settings_and_run_paths(tmp_path):
    cfg = train.write_config(tmp_path / "data", tmp_path / "ad", model="mlx-community/Qwen3-4B-4bit", iters=50).read_text()
    assert "model: mlx-community/Qwen3-4B-4bit" in cfg and "iters: 50" in cfg
    assert f"data: {tmp_path / 'data'}" in cfg and f"adapter_path: {tmp_path / 'ad'}" in cfg
    for needle in ("batch_size: 1", "grad_checkpoint: true", "max_seq_length: 2048", "mask_prompt: true", "-4bit"):
        assert needle in cfg
    assert cfg.count("\ndata:") == 1


def test_train_dry_run_builds_the_mlx_command_without_running_it(tmp_path, monkeypatch):
    d = tmp_path / "d"
    dataset.build(_real(200), d)
    monkeypatch.setattr(train, "free_memory_gb", lambda: 20.0)
    r = train.train(d, tmp_path / "ad", dry_run=True, python="/x/python")
    assert r["ok"] and r["command"][:5] == ["/x/python", "-m", "mlx_lm", "lora", "--config"]


def test_cli_build_gate_roundtrip(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("DOURMOUSE_CONFIG_DIR", str(tmp_path / "cfg"))
    assert main(["build", "--out", str(tmp_path / "ds"), "--synthetic", "30"]) == 0
    assert json.loads(capsys.readouterr().out)["counts"]["train"] > 0
    assert main(["stats"]) == 0
