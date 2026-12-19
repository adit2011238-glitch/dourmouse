# Local AI: decision page (2026-12-18)

1. **Recommend yes** to a narrow local exception to the cloud-only rule: (a) masking names on the Mac before text goes out, (b) browser steps, only after the gate passes. No local chat model and no silent local fallback. Reason: (a) lets less personal data leave the Mac; (b) saves cloud calls, though the saving is unproven.
2. **Cloud keeps** planning, chat, research, summaries, routing, vision and code. Local summaries and local routing: not proposed (no evidence a small model does them well enough).
3. **Tonight:** train the browser model with `scripts/finetune_browser_train.sh`, Mac otherwise idle, about 1 to 1.5 hours (estimate from a 20-step run on a busy Mac, unverified).
4. **Honest limit:** the training data is scripted and each step is told its target, so the model learns "find this thing and act on it", not how to choose. It cannot replace Claude on open tasks yet.

| Job | Model and place | Built | Not built |
|---|---|---|---|
| Browser steps | Qwen3 1.7B 4-bit, Mac (about 1.7 GB loaded) | Traces (1,800 tasks, 4,939 steps), dataset, trainer, 90% gate (PR 9, 11; drafts) | Full training, routing, escalation to Claude, held-out test on real steps, cloud baseline score |
| Night training | MLX LoRA, Mac (4 to 6 GB, unverified) | Installed; short runs worked | Scheduled night run |
| Masking before cloud | Rules; optional qwen3:8b through Ollama, Mac only (about 5.6 GB) | Secrets and emails, phones, cards, IDs, addresses are in the app now. Names, postcodes, places, organisations: PR 2 (draft, not merged, 208 tests reported by its author) | PR 2 merge; detector is off by default; no check of how many names it misses; typed messages appear not to get name masking (unverified) |
| Dell | No model work. Media, backups, at most one-line status text | Benchmarked: untrained 1.7B got 0 of 5 phone taps right | nothing planned |

**Memory (24 GB Mac):** 1.7B and 8b together are about 7.3 GB and fit. Training plus the 8b masker fits on paper (about 12 GB) but they share the GPU, so do not run both. The 8b is slow (about 4 tokens a second on a busy Mac), so masking a long page could add tens of seconds (estimate).

**The rule, as recorded:** `HARD_RULES.md` was not found on this Mac or in any branch. H-PRIV-5 is a ledger item; the audit says "local-model fallbacks remain (...) H-PRIV-5, to be removed, owner recommended yes", and finding 180 removed them on 2026-10-13. The code comment reads "cloud models only, H-PRIV-5".

**If yes, code changes:** record the exception in the audit and the Settings note; turn on `DOURMOUSE_LOCAL_NAME_DETECTOR` after PR 2 merges (when on and Ollama is down, sensitive results are held back, not sent); add "local first for browser steps" to the Claude front mode switch, off by default, used only when `promotion.json` passes. `backend_fallback.py` and the retry paths stay cloud only.

**Before training:** the script is only on branch `claude/project-thread-hnrk3z`, and the checkout holds other threads' uncommitted work, so either that is committed first or I run it from a copy of the branch. Already in place: `mlx-lm` (`~/.dourmouse-train`), the base model, the traces. Promotion still needs the gate and Adit's yes.
