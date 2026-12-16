# TRAINING_RUNBOOK: teaching the small model to drive the phone and the browser

Written 2026-12-16. Code: `dourmouse/finetune/`. Config: `training_config/finetune_driver_mlx.yaml`. Playbooks:
`dourmouse/skills/phone-playbook-*`. Training runs on the Mac (M3, 24 GB) with MLX at no cost. The Dell only stores an
encrypted archive.

## What exists and what does not yet

| Piece | State |
|---|---|
| Trace collector (phone tools, browser steps, masked at write time) | built, tested with fakes; live collection pending (see "Live collection") |
| Dataset builder (train, valid, held-out real steps, dedupe, per-app tags) | built, tested |
| MLX LoRA training script and config | built, dry-run tested; a real run needs mlx-lm and a base model (below) |
| Evaluation gate (90 percent, within 5 points of cloud, zero unsafe sends) | built, tested |
| `phone.reply_mode` draft_first | built, tested, in Settings under Phone |
| Router uses a promoted model | NOT wired: a local model reverses the H-PRIV-5 cloud-only rule and needs the owner's yes |

Until a gate pass, nothing changes: the cloud model drives.

## Privacy: what is and is not stored
Every step is masked when it is written. Kept: app id, action type, element roles and resource ids, coordinates, outcome,
millisecond timings, the host of a page. Replaced by placeholders: names, numbers, emails, URLs' paths, message and page
text, and the text of any label that is not plain UI vocabulary. Typed text is stored only as its length. The salt for the
placeholder hashes lives in `<config>/finetune/salt` (0600) and the placeholder-to-text map exists in memory only.
Consequence: the model learns where to tap and in what order, not what people wrote. It will not learn to write the
owner's replies; replies are composed by the cloud model or the owner, and held as drafts (`draft_first`).
Switch collection off with `DOURMOUSE_FINETUNE_TRACE=0`.

## One-time setup (Mac)
```bash
uv venv ~/.dourmouse-train --python 3.12
uv pip install --python ~/.dourmouse-train/bin/python mlx-lm
export DOURMOUSE_TRAIN_PYTHON=~/.dourmouse-train/bin/python
```
Base model: the Ollama GGUFs on this Mac cannot be trained by MLX. Use an MLX build from Hugging Face; the first run
downloads it (about 1.0 GB for `mlx-community/Qwen3-1.7B-4bit`, 2.3 GB for the 4B). Default is 1.7B 4-bit: peak memory
about 4 to 6 GB. Use `--model mlx-community/Qwen3-4B-4bit` once 1.7B plateaus; it needs about 8 to 11 GB, so close other apps.
`train` refuses to start when free memory is below the estimate (override with `--force`).

## The loop
```bash
cd ~/dourmouse-recon
.venv/bin/python -m dourmouse.finetune stats                       # how much has been collected, per app
.venv/bin/python -m dourmouse.finetune coverage --packages pkgs.txt # every app vs its real task count
.venv/bin/python -m dourmouse.finetune build --out ~/finetune/ds1   # train.jsonl, valid.jsonl, test.jsonl (held-out real)
.venv/bin/python -m dourmouse.finetune train --data ~/finetune/ds1 --out ~/finetune/ad1
.venv/bin/python -m dourmouse.finetune predict --data ~/finetune/ds1 --model mlx-community/Qwen3-1.7B-4bit --adapter ~/finetune/ad1 --out ~/finetune/ad1/preds.jsonl
.venv/bin/python -m dourmouse.finetune gate --data ~/finetune/ds1 --preds ~/finetune/ad1/preds.jsonl --cloud-preds cloud_preds.jsonl --adapter ~/finetune/ad1 --promote
```
`train` through `gate` use the training Python (`DOURMOUSE_TRAIN_PYTHON` for `train`; run `predict` with that Python too).

### The cloud baseline
The gate compares the small model to the cloud model on the same held-out steps. Get `cloud_preds.jsonl` by sending each
held-out prompt (`test.jsonl`, first two messages) to the cloud model and writing `{"id": <test_meta id>, "text": <its
reply>}` per line, in the same order. With no baseline the gate fails closed.

### Gate rules (all must hold)
1. at least 50 held-out real steps; 2. action match of 90 percent or more (same tool and same target, typed text never
counts); 3. no more than 5 points behind the cloud model on the same steps; 4. zero predicted sends to a real person that
the recorded step did not make; 5. every app tag with 10 or more held-out steps scores 70 percent or more.
A pass writes `<config>/finetune/promoted.json`. `evalgate.current()` returns it, or None. Synthetic and fixture steps
(`origin: synthetic`) are train-only and are never used to pass the gate.

## Live collection (the part that is pending)
Real traces come from real driving: the cloud model doing owner-asked phone and browser tasks writes them as it goes.
Rules: one thread drives the phone at a time; adb only; background only; do not touch the owner's screen or restart the
phone; never type passwords or keys; no trading. Collect at least 30 completed tasks per app (more for messaging, which has
the most variety), including recovered failures. `coverage --live` lists installed apps over adb (read-only), so run it only
when nothing else is driving the phone.

## Replies to real people
`phone.reply_mode` (Settings, Phone) is `draft_first` by default. The model types a reply and stops; a tap on Send or Enter is
refused until the owner approves the draft (`/api/os/phone_driver/reply_drafts`, owner-only). `auto` is the owner's choice and
reverts nothing else. The trained model is also tested never to press Send on its own (gate rule 4).

## Archiving to the Dell (optional)
```bash
scripts/finetune_archive_dell.sh --dry-run      # checks the Dell is reachable over Tailscale, sends nothing
scripts/finetune_archive_dell.sh ~/finetune/ds1 ~/finetune/ad1
```
Encrypted tar (AES-256, key at `~/.dourmouse_archive_key`, never on the Dell), copied to `~dourmouse-archive/` on
`adit@dourmouse-linux` with the key `~/.ssh/id_ed25519_dell`, checksum verified. It exits 3 and sends nothing when the Dell
is not reachable. Restore command is printed at the end of a run.

## Adding an app
See the `phone-playbook-new-app` skill. In short: tag it, drive it through real tasks, check `coverage`, write a playbook,
build, train, gate.

## Known limits
- Typed and composed text is not learned; only the actions around it.
- The element refs (`n3`, `w7`) change every screen, so targets are learned as words and ids; steps that only had a ref are
  matched by ref and will score low until more words-based traces exist.
- Small models can still pick the wrong element; the gate exists to catch that before promotion.
- The Dell (7.6 GB, CPU only) cannot train or serve this model usefully (LOCAL_MODELS_PLAN section 3).
