"""Gemini embeddings for the wiki and memory RAG, with names masked first.

Rule (security decision 2026-12-18): nothing leaves the Mac unmasked. Text is
passed through ``privacy_names.mask_names`` (names, places, postcodes, orgs)
before it is sent. If the masker cannot be loaded, nothing is sent and the
caller gets ``None``, so recall falls back to keyword search. Never raises.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from dourmouse.config import GEMINI_DEFAULT_BASE_URL
from dourmouse.gemini_backend import _api_key

EMBED_MODEL = "gemini-embedding-001"
DIMENSIONS = 768
_BATCH = 100
Transport = Callable[[str, dict[str, Any], str], dict[str, Any]]


class _Placeholders:
    """Stable placeholders within one call; the real values are never stored."""

    def __init__(self) -> None:
        self._seen: dict[tuple[str, str], str] = {}

    def placeholder(self, kind: str, value: str) -> str:
        key = (kind, value)
        if key not in self._seen:
            self._seen[key] = f"[{kind}_{len(self._seen) + 1}]"
        return self._seen[key]


_API_KEY_LIKE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|nvapi-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{30,}|gh[pousr]_[A-Za-z0-9]{30,}"
    r"|xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})")


def default_mask() -> Callable[[str], str] | None:
    """The name masker, or None when it is not available (then nothing is sent)."""
    try:
        from dourmouse.privacy_names import mask_names
    except ImportError:
        return None
    mapping = _Placeholders()
    try:
        from dourmouse.local_masker import Masker

        patterns = Masker()  # emails, phones, card numbers, IBANs, IPs and secrets: names alone are not enough
    except ImportError:
        return None  # no pattern masker: send nothing rather than send emails and card numbers

    def mask(text: str) -> str:
        text = _API_KEY_LIKE.sub("[SECRET]", patterns.mask(text))
        return mask_names(text, mapping, tier="T1")[0]

    return mask


def _post(url: str, body: dict[str, Any], key: str) -> dict[str, Any]:
    req = urllib.request.Request(  # noqa: S310 - https Gemini endpoint
        url, data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "x-goog-api-key": key})
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
        return json.loads(resp.read().decode())


def embed_texts(texts: list[str], *, query: bool = False, mask: Callable[[str], str] | None = None,
                transport: Transport | None = None) -> list[list[float]] | None:
    """Vectors aligned with ``texts``, or None (no key, no masker, or the call failed)."""
    clean = [t for t in (texts or []) if isinstance(t, str) and t]
    if not clean:
        return []
    key = _api_key()
    mask = mask or default_mask()
    if not key or mask is None:
        return None
    url = f"{GEMINI_DEFAULT_BASE_URL.rstrip('/')}/models/{EMBED_MODEL}:batchEmbedContents"
    task = "RETRIEVAL_QUERY" if query else "RETRIEVAL_DOCUMENT"
    out: list[list[float]] = []
    try:
        masked = [mask(t[:8000]) for t in clean]
        for i in range(0, len(masked), _BATCH):
            body = {"requests": [{"model": f"models/{EMBED_MODEL}", "taskType": task,
                                  "outputDimensionality": DIMENSIONS,
                                  "content": {"parts": [{"text": t}]}} for t in masked[i:i + _BATCH]]}
            data = (transport or _post)(url, body, key)
            embs = data.get("embeddings") if isinstance(data, dict) else None
            if not isinstance(embs, list) or len(embs) != len(masked[i:i + _BATCH]):
                return None
            out += [[float(x) for x in e["values"]] for e in embs]
    except (urllib.error.URLError, OSError, TimeoutError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return None
    return out
