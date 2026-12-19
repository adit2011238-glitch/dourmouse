# Browser model: data and training status (2026-12-18)

- **Data**: 1,800 scripted tasks, 4,939 browser steps (4,637 ok), five headless workers, public pages only, finished 2026-12-17 18:15 UTC. Goals: search_and_open 1,738 steps, read_page 1,415, open_site 825, fill_form 633, compare_sites 328. All 19 hosts pass the deny list; no emails or URLs in the dataset. Steps now carry a TARGET (the link, key or address the act is aimed at, masked like page labels), so each step is learnable.
- **Dataset** (browser only): 2,135 train, 312 valid, 421 held-out (gate needs 50). 305 steps unusable (failed or refused), 1,766 duplicates dropped.
- **Training ready**: `mlx-lm` in `~/.dourmouse-train`, Qwen3 1.7B 4-bit cached. Two short runs (6 and 20 iterations) started and printed loss (val 6.37 to 2.43). Peak memory not measured; the Mac was busy, so speed numbers are pessimistic.
- **One command** (Mac free, nothing heavy open): `scripts/finetune_browser_train.sh` (add `--iters 20` for a quick check). Output goes to `~/Library/Application Support/Dourmouse/finetune/browser/`.
- **Not started**: full training waits for Adit saying the Mac is free.
- **Gaps**: no model-driven browser steps yet, so held-out is scripted only (flatters the score). Search steps on pages with no usable box were skipped, so search is the thinnest tag. After training: `predict`, then `gate` against a cloud score; promotion also needs Adit's yes on H-PRIV-5.
