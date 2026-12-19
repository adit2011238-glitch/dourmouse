"""One JSONL line per model call, so cost can be split by task type.

Why: ``usage.json`` only holds running totals, and ``logs/perf.log`` has no token counts or task label, so
"which task spends the money" could not be answered. Each line here has a timestamp, a task label
(phone, browser, status, chat, research, other), the route and model, prompt and output tokens, latency,
and, for phone and browser steps, a short summary of the step input and the action chosen.

Never stored: screenshots, raw prompts, tool results, or anything that looks like a secret (tokens, keys,
passwords, long hex or base64 runs are masked). Summaries are cut to a short length.

File: ``<user_config_dir>/model_trace.jsonl``. When it passes ``MAX_BYTES`` it rotates to ``.1`` (one
generation kept), so the total on disk stays under about twice the cap. A write failure never breaks a call.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import os
import re
import threading
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LABELS = ("phone", "browser", "status", "chat", "research", "other")
MAX_BYTES = 5 * 1024 * 1024
SUMMARY_CHARS = 300

_LOCK = threading.Lock()
_LABEL: contextvars.ContextVar[str] = contextvars.ContextVar("model_trace_label", default="other")

_SECRET_PATTERNS = (
    re.compile(r"(?i)\b(bearer|token|api[_-]?key|apikey|password|passwd|secret|authorization)\b\s*[:=]?\s*\S+"),
    re.compile(r"\b(sk|pk|ghp|gho|xox[a-z]|AIza|nvapi)[-_A-Za-z0-9]{8,}"),
    re.compile(r"\b[A-Fa-f0-9]{32,}\b"),
    re.compile(r"\b[A-Za-z0-9_\-+/=]{40,}\b"),
)


def mask(text: Any, limit: int = SUMMARY_CHARS) -> str:
    """Return ``text`` as one short line with secret-looking runs replaced by ``[masked]``."""
    s = " ".join(str(text if text is not None else "").split())
    for pat in _SECRET_PATTERNS:
        s = pat.sub("[masked]", s)
    return s[:limit]


def _normalise_label(label: str | None) -> str:
    return label if label in LABELS else "other"


def current_label() -> str:
    return _LABEL.get()


@contextlib.contextmanager
def task(label: str) -> Iterator[None]:
    """Label every model call made inside the block (per thread or async task)."""
    token = _LABEL.set(_normalise_label(label))
    try:
        yield
    finally:
        _LABEL.reset(token)


def infer_label(agent: str | None) -> str:
    """Best-effort label from an agent name, used only when no explicit ``task`` block is active."""
    a = (agent or "").lower()
    if "phone" in a:
        return "phone"
    if "browser" in a:
        return "browser"
    if any(k in a for k in ("status", "report", "briefing", "morning", "monitor")):
        return "status"
    if any(k in a for k in ("research", "news", "world", "globe")):
        return "research"
    if a in ("orchestrator", "chat", "companion", "general"):
        return "chat"
    return "other"


def trace_path() -> Path:
    from dourmouse.config import user_config_dir

    return user_config_dir() / "model_trace.jsonl"


def _rotate_if_needed(path: Path) -> None:
    try:
        if path.exists() and path.stat().st_size >= MAX_BYTES:
            os.replace(path, path.with_name(path.name + ".1"))
    except OSError:
        pass


def record_call(
    *,
    route: str,
    model: str,
    prompt_tokens: int | None = None,
    output_tokens: int | None = None,
    latency_ms: float | None = None,
    ok: bool = True,
    label: str | None = None,
    agent: str | None = None,
    step_input: str | None = None,
    action: str | None = None,
    cost_usd: float | None = None,
) -> None:
    """Append one trace line. Never raises."""
    try:
        chosen = label if label in LABELS else (_LABEL.get() if _LABEL.get() != "other" else infer_label(agent))
        line: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "task": chosen,
            "route": mask(route, 40),
            "model": mask(model, 80),
            "prompt_tokens": prompt_tokens,
            "output_tokens": output_tokens,
            "latency_ms": None if latency_ms is None else round(float(latency_ms), 1),
            "ok": bool(ok),
        }
        if cost_usd is not None:
            line["cost_usd"] = round(float(cost_usd), 6)
        if chosen in ("phone", "browser"):
            line["step_input"] = mask(step_input)
            line["action"] = mask(action)
        text = json.dumps(line, ensure_ascii=False) + "\n"
        path = trace_path()
        with _LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            _rotate_if_needed(path)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(text)
    except Exception:  # noqa: BLE001 - tracing must never break a model call
        pass


def summarize(path: Path | None = None) -> dict[str, dict[str, float]]:
    """Per task: calls, prompt tokens, output tokens, mean latency ms. For the cost report."""
    p = path or trace_path()
    out: dict[str, dict[str, float]] = {}
    for fname in (p.with_name(p.name + ".1"), p):
        try:
            lines = fname.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for raw in lines:
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            t = out.setdefault(str(d.get("task", "other")), {"calls": 0, "prompt_tokens": 0, "output_tokens": 0, "latency_ms": 0.0})
            t["calls"] += 1
            t["prompt_tokens"] += d.get("prompt_tokens") or 0
            t["output_tokens"] += d.get("output_tokens") or 0
            t["latency_ms"] += d.get("latency_ms") or 0.0
    for t in out.values():
        t["latency_ms"] = round(t["latency_ms"] / t["calls"], 1) if t["calls"] else 0.0
    return out

