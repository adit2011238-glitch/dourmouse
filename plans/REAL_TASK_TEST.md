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

## First trained adapter (2026-12-18): failed
Adapter `adapter-20261218-1720` (600 iterations, 69 minutes, validation loss 0.054).

- Real tasks: **0/30** (Claude 29/30). Scripted held-out: **0.675** (gate 0.90); search tag 0.38 (floor 0.70). Gate failed. Nothing promoted.
- The harness is not the cause: on training-shaped prompts the adapter answers in the right format and often exactly.
- Cause: the training prompts are not the real ones. They carry a masked goal label plus a TARGET line, masked page labels, and typed text as `<TEXT n>`. A plain-language goal is new to it (it invents element names and arguments), and it could not type real words even when right.
- Next version needs plain-language goals, unmasked public page labels, the real made-up query text and real page choices (recorded from Claude doing public tasks), not scripted ones. More iterations on this data will not help.

## Round two: plain-language data (19 December 2026)

Data: `collect_v2` had Claude (the small model) write public tasks and drive the headless logged-out Chrome on them,
keeping only runs that reached the right pages. 3,776 successful tasks, about $2.65. The 30 test tasks and their
pages were kept out. The model reads a shorter view (`--local-view v2`).

| Run | Training | 30 test tasks | 30 fresh tasks | Held-out steps |
|---|---|---|---|---|
| Claude | none | 29 | 25 | not measured (see below) |
| Round 1 | 1,101 tasks, 1,500 steps | 10 | 15 | 68.5% |
| Round 2 | 3,776 tasks, 6,000 steps | 19 | 21 | 69.0% |
| Round 3 | round 2 plus 3,000 steps, more "done" rows | 12 | 13 | 72.1% |

The gate needs 27 of the 30 and 90% of held-out steps. No round passed, so nothing was promoted or switched on.

- Round 2 is the best adapter (`finetune/browser/adapter-v2r2`).
- Main faults: it reopens the same page until it runs out of steps, or guesses an address it cannot know (book
  numbers). Adding many more "done" examples in round 3 made it stop too early instead.
- The 30 test tasks guided which data was added after round 1, so the fresh set is the fairer number. It was written
  by Claude and its pages were never trained on.
- Claude's held-out score for rounds 2 and 3 is missing: the Claude command line could not sign in, so those answers
  came back empty. The held-out gate fails on the model's own score regardless.
- Ideas not tried: have the harness refuse an identical repeated step; hand over to Claude when the local model
  loops; teach site search in place of guessed addresses; correct the model's own failed runs with Claude.

### Round 4: a bigger base model (Qwen3 4B)

Same held-out steps as round 2, training data with the fixes listed in `BROWSER_SMALL_MODEL_SCOPE.md` (7,075 examples,
2,400 steps, about 4 hours on the M3).

| | 30 test tasks | 30 fresh tasks | Held-out steps |
|---|---|---|---|
| Claude | 29 | 25 | not measured |
| Qwen3 4B | 27 | 22 | 68.3% |

The real-task part of the gate is met for the first time (27 of 30 is 93% of Claude). The held-out part is not (68% against
90%), so nothing was promoted or switched on. On fresh tasks the model reaches 88% of Claude.

The held-out score counts only an exact match with the one action Claude happened to record. It missed 78 of 114 "done"
steps, which cost nothing in the real tasks because a run ends when the right pages are reached. Changing the gate is the
owner's decision; it has not been changed.

### After round 4: one learn-by-doing cycle, and refusing repeated steps

| | 30 test tasks | 30 fresh tasks | Held-out steps |
|---|---|---|---|
| Claude | 29 | 25 | 88.6% |
| Qwen3 4B, round 4 | 27 | 22 | 68.3% |
| Plus one learn-by-doing cycle (1,000 new tasks, 600 steps) | 26 | 21 | 69.5% |
| Round 4 with `--no-repeat` (a step already tried is refused) | 25 | 23 | not affected |

Neither change helped: differences of one or two tasks are noise between runs. Round 4 stays the best adapter and nothing
is switched on. Claude's own held-out score (88.6%) is below the 90% gate, which the owner has chosen to keep.
The cycle cost about $0.54.

### Round 5: the view shows where each link goes

The model's page view now lists each link's address. The 4,014 tasks that had worked before were collected again with
that view (3,750 worked; 6,538 training examples), and the 4B was trained from scratch on them (2,400 steps).

| | 30 test tasks | 30 fresh tasks | Held-out steps |
|---|---|---|---|
| Claude | 29 | 25 | 88.7% (new held-out set) |
| Qwen3 4B, round 4 | 27 | 22 | 68.3% (old set) |
| Qwen3 4B, round 5 | 28 | 24 | 74.5% (new set) |

Best so far. Both real-task sets now pass (97% and 96% of Claude). The held-out gate still fails (74.5% against 90%, and
14 points behind Claude, limit 5), so nothing was promoted or switched on. The held-out sets differ in format, so 68.3%
and 74.5% are not a like-for-like comparison. All six fresh-set misses were the model saying
"done" before reaching the needed pages. The round cost about $2.2.

### Round 6: more multi-page examples, trained on top of round 5

Started from a copy of the round 5 adapter and trained 1,200 more steps (learning rate 2e-5 falling to 8e-6) on 14,246
examples: multi-page tasks counted three times, "done" examples cut to 10% of the data. The held-out set is the same
one round 5 used, so the numbers compare. The round cost no new Claude spend (its answers were cached).

| | 30 test tasks | 30 fresh tasks | Held-out steps |
|---|---|---|---|
| Claude | 29 | 25 | 88.7% |
| Qwen3 4B, round 5 | 28 | 24 | 74.5% |
| Qwen3 4B, round 6 | 30 | 23 | 65.9% |

Not better. Held-out fell 8.6 points, mostly because "done" is now rarely right (18 of 120) after the model saw far fewer
of them. The 30 of 30 on the test tasks should not be trusted: the extra copies of multi-page tasks make memorising
likely, so the fresh set (23, one below round 5) is the fair comparison. Round 5 stays the best adapter. The held-out
gate fails (65.9% against 90%, 22.7 points behind Claude, limit 5, and the web_other floor of 70%), so nothing was
promoted or switched on.

## Round 7 (2026-12-25)

Resumed from round 5, done_share 0.5, no multi-page boost, 900 iters. Held-out set unchanged (910 steps).

| | 30 real | 30 fresh | held-out |
|---|---|---|---|
| Claude | 29 | 25 | 88.7% |
| Round 5 (saved best) | 28 | 24 | 74.5% |
| Round 7 | 25 | 20 | 71.3% |

Not better than round 5 on any score. Both gates fail. Nothing promoted; the model stays off. Round 5 stays the saved best.
