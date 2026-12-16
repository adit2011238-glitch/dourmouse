---
name: phone-playbook-new-app
description: How to teach the small model a new phone or web app: collect masked traces, check coverage, build the dataset, train a LoRA on the Mac, pass the gate, write the app's playbook.
keywords: new app, train, trained, fine-tune, finetune, playbook, traces, teach, learn app
---
# Adding an app (phone or web) to the small driving model

Every app is handled the same way. The model only learns apps it has traces for; until it is promoted, the cloud model
does the driving, so nothing breaks while you collect.

1. **Tag it.** Add the package (or site host) to `dourmouse/finetune/apps.py` if it is not already caught by a tag. Apps that
   reach people (messaging, mail) must be in `PEOPLE_TAGS`, so replies stay drafts.
2. **Collect traces by doing real tasks.** Drive the app through the normal tools (cloud model or owner-asked tasks). Every
   phone tool call and browser step is written, masked, to `finetune/steps.jsonl`. Aim for 30 or more completed tasks per
   app with different goals, including failures that were recovered from. One thread drives the phone at a time.
3. **Check coverage.** `python -m dourmouse.finetune coverage` lists every installed app, its tag, how many real tasks it has
   and whether it has a playbook. Apps under the threshold stay on the cloud model.
4. **Write the playbook.** Copy a sibling `phone-playbook-*/SKILL.md`: routes (3 to 6 steps each), hard stops, traps. Mark routes
   "not yet confirmed" until traces pass the gate.
5. **Build, train, gate.** See TRAINING_RUNBOOK: `build`, `train`, `predict`, `gate`. The gate needs 90 percent on held-out real
   steps, within 5 points of the cloud model, zero unsafe sends, and 70 percent on each app with 10 or more held-out steps.
6. **Promote.** Only a passing gate writes `promoted.json`. A router reads `finetune.evalgate.current()`; with none, it keeps
   the cloud model.

Never type passwords, codes or keys during collection. Never collect from a screen showing a bank, wallet, authenticator or
password manager: those packages are on the deny list and are not driven.
