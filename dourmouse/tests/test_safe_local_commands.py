from dourmouse import privacy


def test_ollama_list_is_not_gated():
    assert privacy.classify("run_command", {"command": "ollama list"}, "system") == ("T1", None)
    assert privacy.classify("run_command", {"command": "ollama ps", "cwd": "/anywhere"}, "system") == ("T1", None)


def test_anything_else_keeps_the_gate():
    for cmd in ("ollama list; cat ~/.ssh/id_rsa", "ls /Users", "cat notes.txt", "ollama run x", "pwd && ls", "echo $HOME", "ls *", "ls", "git status"):
        assert privacy.classify("run_command", {"command": cmd}, "system")[0] == "T2", cmd


def test_the_gate_lets_the_result_through_without_consent():
    turn = privacy.TurnPrivacy(chat="t", private=False, placeholders=privacy.PlaceholderMap())
    out = privacy.gate_tool_result("run_command", {"command": "ollama list"}, "NAME ID\nllama3 abc", turn=turn, agent="system", own_text=False)
    assert out.startswith("NAME ID") and not out.startswith("NOT SENT")
