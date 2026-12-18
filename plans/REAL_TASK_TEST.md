# Real-task test for the local models

## Browser (built, baseline run 2026-12-18)
30 unscripted public-web tasks (10 find a fact, 10 open a section, 10 open two pages to compare) in a headless logged-out Chrome. Pass means the pages the model visited match the task's addresses and words.

    python -m dourmouse.finetune.realtask --out DIR --adapter ADAPTER_DIR

- Claude (claude-sonnet-5-5) baseline: **29/30 (97%)**, 42 steps, 238 s, $0.23. The one failure was a reply that was not a tool call.
- The local model therefore needs **at least 27/30** (90% of Claude), as well as 90% on the scripted held-out steps. `gate --real DIR/results.json` enforces both.
- No trained adapter exists yet, so the local model has not been run.
- Expect it to fail at first: it was trained on masked page labels with a named TARGET per step, and these tasks give only a goal. `--local-view raw` shows how much masking costs.
- The Claude baseline sees only a goal and the page, one JSON tool call per turn, the same hands as the local model.

## OnePlus Instagram (built and unit-tested, NOT run on the phone)

    python -m dourmouse.finetune.realtask_phone --out DIR --adapter ADAPTER_DIR [--allow-send]

Locked in code to Instagram and the one chat with Ayse Ertam: other chats and apps refused, every message must end with ` -ai`, Enter never used, sending off without `--allow-send`, no posting or deleting. Run only when nothing else is driving the phone. 4 tasks (3 without sending); the phone model does not exist yet.
