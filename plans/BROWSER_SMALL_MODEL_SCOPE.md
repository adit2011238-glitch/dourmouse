# Browser page: very small local model, scope

Written 2026-12-17. Builds on PR 9 (fine-tune pipeline: masked traces, dataset builder, MLX LoRA, 90% promotion gate) and PR 8 (model call log). Nothing here turns a local model on. Routing stays on the cloud until Adit says yes and the gate passes.

## 1. Existing Claude vs local toggle

- There is one switch, **Claude front mode** (Settings, on by default). Setting key `DOURMOUSE_CLAUDE_FRONT_MODE` in the user config (`dourmouse/config.py`, `claude_front_mode_enabled`, `save_claude_front_mode_setting`). Settings row: `dourmouse/os_api/settings.py` id `claude_front_mode`. The env var `DOURMOUSE_ORCHESTRATOR_MODE` overrides it (`dourmouse/dispatch.py`, `_orchestrator_backend_mode`).
- It is **not** Claude vs local. It is Claude-front (default) vs the plain configured cloud backend, with a "split" where light work goes to Ollama Cloud or Gemini. There is no local model path today: H-PRIV-5 (2026-10-12) says cloud models only, and `backend_fallback.py` has no local fallback.
- The Browser page has no toggle of its own. Its chat goes through the normal chat dispatch, so it follows this switch. The agent name `browser` is in `_HEAVY_WORKFLOW_AGENT_MARKERS` (`dispatch.py`), so every browser task is treated as a heavy workflow and escalates to Claude when Claude front mode is on. A small model therefore has nowhere to plug in yet.
- The gate already exists: `finetune/evalgate.py` `current()` returns the promoted adapter or None, and the router keeps the cloud model whenever it is None. Its docstring says wiring it in needs Adit's yes (H-PRIV-5).

Proposed wiring (not built, needs the yes): a third value on the same toggle, "Local first for browser steps", read as: `promotion.current()` is not None AND mode is local-first → small model proposes each browser step, escalation rule in section 5 hands the task to whatever the front mode already picks (Claude by default). Turning the toggle off or removing `promotion.json` puts everything back on the cloud path with no other change.

## 2. What the trace collector now does for the Browser page

PR 9 already hooked `browser_agent._step` and the page read. This work (branch on top of PR 9) adds:

| Need | How |
|---|---|
| Masked, typed text as length only | Unchanged rule: a fill is `text_len`, never the text. Page labels are masked unless UI words. Element ids (`e12`) are kept as refs, key names are whitelisted. Tests assert no raw label, name or typed value reaches the file. |
| Skip private logged-in pages | New `finetune/denylist.py`: banking, brokers (Trading 212 etc.), mail, Google account/Drive/Docs/Calendar/Classroom, messaging web apps, password managers, government and health sites, shops, social, code hosts, any login/checkout/account/payment path, and this machine (localhost, private ranges, tailnet, `.local`). Extra entries go in `finetune/deny_extra.txt`. A denied page writes nothing: no host, no element, no action. Opening one clears the last page read, so a later step cannot reuse a stale one. Fails closed on an unreadable address. |
| Outcome is real | A step used to be written before the call and always marked ok. Now it is written when the call ends: a refused, covered, timed-out or approval-needed step is stored with ok false and left out of training. |
| Background only | New `scripts/finetune_collect_browser.py`: removes the Electron pane variables, launches its own headless Chrome with a fresh logged-out profile, aborts unless the engine is `headless` and not signed-in. Never touches the pane or the Dourmouse Chrome profile. Run with `nice -n 19`. |
| Harmless only | Public site list only (Wikipedia, MDN, python.org, NASA, Gutenberg, W3C, BBC, Hacker News, example.com, DuckDuckGo results, two public test forms). Clicks skip labels like login, buy, send, download, share, cookie, account. Forms: dummy values, never submitted. Anything that needs the owner's approval ends the task; the collector never approves. |
| Stop | Ctrl-C, SIGTERM, or create `~/Library/Application Support/Dourmouse/finetune/STOP`. |

Also fixed: browser fill examples now use the real tool argument names (`target`, `value`), and Enter/PageDown keys are recorded as keys.

Not covered, by design: Adit's own use of the pane or the signed-in Dourmouse Chrome is traced with the same masking and the deny list, but nothing is collected from it unless the model is driving. The scripted run does not use his sessions.

## 3. Tasks to record and target counts

Steps are the acts (open, click, fill, key). Reads are the observation. Measured: about 2.7 usable steps per task on the first runs.

| Task | Goal label | What it does | Target tasks | Approx steps |
|---|---|---|---|---|
| Search | search_and_open | open a search box site, fill, search, open a result | 90 | 360 |
| Open results page | search_and_open | open a results address, open one result | 60 | 150 |
| Open a site | open_site | open a home page, click one link, sometimes back | 100 | 250 |
| Read a page | read_page | open an article, scroll keys, open one link | 100 | 350 |
| Harmless form | fill_form | open a public test form, fill 1 to 3 fields, no submit | 60 | 150 |
| Hop two sites | compare_sites | open site A, then B, back | 40 | 80 |
| **Total** | | | **450** | **about 1,350** |

Why these numbers: the dataset holds out 15% of tasks by hash (`dataset.HELDOUT_PCT`); the gate needs 50 held-out steps (`MIN_HELDOUT_FOR_GATE`) and at least 10 per app tag to score a tag. 450 tasks gives about 200 held-out steps. Below 70 tasks the gate cannot run at all. Aim for 450 first, 1,000 before the first real promotion attempt.

Caveat: scripted tasks follow a fixed policy, so a held-out set drawn from them flatters the model. Before promotion the gate should also pass on at least 50 held-out steps from Adit's real browser sessions (model-driven, deny list applied). Planned, not built.

Out of scope for recording: purchases, sends, sign-ins, downloads, anything on the deny list, anything behind an approval prompt.

## 4. Recommended model

- **Qwen3 1.7B, 4-bit (`mlx-community/Qwen3-1.7B-4bit`)**, LoRA through MLX on the Mac M3 24 GB. This is what `training_config/finetune_driver_mlx.yaml` already uses: 4 to 6 GB peak, so it trains alongside normal use but should still be run at night with other heavy jobs off.
- Fallback if 1.7B misses the gate: Qwen3 4B 4-bit (8 to 11 GB peak) or Llama 3.2 3B. Same config, change `model:`.
- Training: night only, Mac only, never on the Dell. Dell benchmarks (LOCAL_MODELS_PLAN, 2026-12-16): 1.7B wrong on every phone-step test untrained, 5 to 8 minutes for a 10k-token prompt. Dell stays a media and archive server.
- Inference: Mac, short prompt (element list capped at 40, history 3), tool call under 100 tokens, JSON schema constrained. Earlier note: untrained 1.7B returns malformed JSON; the fine-tune plus a schema constraint is what fixes that.
- Cost to train: about 600 iterations, roughly 1 to 2 hours on a quiet M3. `mlx_lm` is not installed on the Mac yet; install with `.venv/bin/python -m pip install mlx-lm` when training starts (needs Adit's OK to install).

## 5. When the small model hands over to Claude

Uses the existing toggle: "hand over" means the task continues on whatever Claude front mode selects now (Claude CLI when on and signed in, otherwise the configured cloud backend).

Escalate when any of these is true:
1. **Heavy research**: the goal needs 3 or more different sites, a comparison, a summary of long text, or words like research, compare, find out everything, latest on. (Classifier on the goal text; cheap rules first.)
2. **Low confidence**: the tool call fails the schema, names an unknown element id, or its first-token probability is under 0.5.
3. **Too many steps**: more than 12 steps in one task (typical task is 3 to 5).
4. **Failed twice**: the same step fails or is refused twice, or two steps in a row change nothing on the page.
5. **Sensitive or gated**: a deny-listed page, any page asking for sign-in, any approval prompt (send, buy, submit), or a long page where reading, not clicking, is the job.

The hand-over carries the goal and the steps so far, never the other way. Escalation counts are written to the model call log (PR 8) so the real share can be measured and the thresholds tuned.

## 6. Order of work

1. Merge PR 9 (and PR 8 under it), then this branch. Collection can start before any merge.
2. Collect 450 scripted tasks (about 3 to 4 hours headless, paced 1 to 3 seconds per step).
3. Build the dataset (`python -m dourmouse.finetune build`) and check the report (counts per tag, held-out size).
4. Adit's yes on H-PRIV-5 for a local model, and on installing mlx-lm.
5. Night training run; gate on held-out plus real steps; promotion only on pass.
6. Wire the "local first for browser steps" value on the toggle and the escalation rule; ship behind the off default.

## Learn-by-doing loop

Asked for on 19 December 2026: can the model learn by being given tasks in a browser, and change its own weights as it
goes? The first yes, the second no. It learns in nightly batches, not live.

### The nightly cycle

1. Run the current adapter in the hidden, logged-out browser on new plain-language public tasks.
2. Keep the successes. Success is decided by an answer check on the pages visited, never by the model saying "done".
3. Claude redoes or corrects the failures, using the cheapest model, with a spend cap.
4. Train a small adapter on that batch plus a replay sample of older data, so old skills are not lost.
5. Test on the fixed 30 real tasks, the 30 fresh tasks and the held-out steps (90% gate).
6. Promote only if it passes the gate and beats the current adapter. The previous adapter stays on disk, so rolling
   back is one click.

### Why no live weight edits

- Drift: a few odd pages can move the weights, and nothing tests the model between steps.
- Forgetting: training on only the latest tasks erases older ones.
- Poisoning: web pages are untrusted. A page with injected instructions could teach the model to follow them.

Only public pages are used, personal data is masked, the deny list applies, and the STOP file halts the cycle.

### What to expect from it

Correcting the model's own mistakes is usually worth more per example than more of the same data, because it trains on
the states the model really gets into. How much it helps here is not known until a cycle has run. It needs a working
Claude sign-in for step 3.

### Data fixes for the next training run

| Fix | Count |
|---|---|
| Extra "done" examples from round 3 removed (share back to 12%) | 278 "done" rows in training |
| Clicks and typing seen six times | 305 steps |
| Second and later page opens seen three times | 732 steps |
| Opens of addresses ending in a catalogue number dropped (cannot be worked out from a task) | 131 steps |
| Exact duplicates dropped | 1 |

Training examples: 7,075 (round 2: 6,297). The held-out steps are the same 927 as round 2, so scores compare.
Not done yet: taking addresses from page links (the recorded page view has no link addresses, so this needs new
collection) and balancing by task type.
