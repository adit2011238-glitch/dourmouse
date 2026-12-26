# Playbook: privacy leak test

Proves what would leave the Mac, using fake data only. A capture server on 127.0.0.1 stands in for the
cloud model and records every byte.

    .venv/bin/python scripts/privacy_leak_test.py              # rules only
    .venv/bin/python scripts/privacy_leak_test.py --detector   # rules plus qwen3:8b on this Mac
    LEAK_TEST_SHOW=1 .venv/bin/python scripts/privacy_leak_test.py --detector   # print what was sent

Exit code 0: nothing that should be masked left. Re-run after any change to `privacy.py`,
`privacy_names.py`, `governance.py` or the dispatch loop.

Known limits:
- A name with no title, header or label is only caught by the local detector (rules alone miss it).
- Only tool results are gated. Text you type yourself is sent as typed.
- The detector is on by default (`DOURMOUSE_LOCAL_NAME_DETECTOR=0` turns it off). If Ollama or
  `qwen3:8b` is not available, sensitive (T2/T3) results are not sent; other results use the rules.
- It is slow on this Mac: tens of seconds for a result of a few hundred words.
