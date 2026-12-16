"""Which apps the small model could drive yet: every installed package against its trace count and playbook.

``report`` takes the package list as an argument (tests, or a file from an earlier run). ``live_packages`` asks adb for
the third-party packages: a read-only ``pm list packages`` that does not touch the screen, and it must not run while
another thread is driving the phone.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import apps, dataset

#: Real tasks an app needs before it is worth training on (the gate still decides promotion).
MIN_TASKS = 30
#: tag -> playbook skill name
PLAYBOOKS = {"messaging": "phone-playbook-messaging", "chrome": "phone-playbook-chrome", "notes": "phone-playbook-notes",
             "classroom": "phone-playbook-classroom", "files": "phone-playbook-files"}


def live_packages() -> list[str]:
    from dourmouse.phone_driver import adb

    return list(adb.third_party_packages(adb.pick_device()))


def report(packages: list[str], steps: list[dict[str, Any]]) -> dict[str, Any]:
    tasks: dict[str, set[str]] = {}
    nsteps: dict[str, int] = {}
    web_hosts = {str(s.get("app", "")) for s in steps if s.get("src") == "browser"}
    for s in steps:
        if s.get("origin", "real") != "real" or not dataset.usable(s):
            continue
        app = str(s.get("app", ""))
        tasks.setdefault(app, set()).add(f"{s.get('src')}:{s.get('task')}")
        nsteps[app] = nsteps.get(app, 0) + 1
    rows = []
    for pkg in sorted(set(packages) | set(tasks)):
        tag = apps.web_tag(pkg) if pkg in web_hosts else apps.phone_tag(pkg)
        n = len(tasks.get(pkg, ()))
        playbook = PLAYBOOKS.get(tag)
        rows.append({"app": pkg, "tag": tag, "real_tasks": n, "real_steps": nsteps.get(pkg, 0), "playbook": playbook or "generic (phone-playbook-new-app)",
                     "ready_to_train": n >= MIN_TASKS, "needs": max(0, MIN_TASKS - n)})
    return {"min_tasks": MIN_TASKS, "apps": rows, "ready": sum(r["ready_to_train"] for r in rows), "total": len(rows)}


def render(rep: dict[str, Any]) -> str:
    out = [f"{rep['ready']} of {rep['total']} apps have {rep['min_tasks']}+ real tasks", ""]
    for r in sorted(rep["apps"], key=lambda r: (-r["real_tasks"], r["app"])):
        out.append(f"{'READY ' if r['ready_to_train'] else 'needs ' + str(r['needs']):>9}  {r['real_tasks']:>3} tasks  {r['tag']:<10} {r['app']}  [{r['playbook']}]")
    return "\n".join(out)


def load_package_file(path: Path) -> list[str]:
    return [x.strip().removeprefix("package:") for x in Path(path).read_text(encoding="utf-8").splitlines() if x.strip()]
