"""Semantic search over the device wiki: summaries are embedded (masked, via
Gemini) into the wiki's own db and searched by cosine similarity. Falls back to
plain keyword matching when embeddings are unavailable. Raw file text is never
embedded, only the summaries the wiki already holds."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from typing import Any

from dourmouse import gemini_embed
from dourmouse.memory_embed import cosine_similarity

from .store import WikiStore

_SCHEMA = """CREATE TABLE IF NOT EXISTS wiki_embeddings (
    path TEXT PRIMARY KEY, content_hash TEXT NOT NULL, model TEXT NOT NULL, vector TEXT NOT NULL)"""

Embedder = Callable[..., "list[list[float]] | None"]


def _conn(store: WikiStore) -> sqlite3.Connection:
    c = store._conn()
    c.execute(_SCHEMA)
    return c


def index_wiki(store: WikiStore, embedder: Embedder = gemini_embed.embed_texts) -> dict[str, Any]:
    """Embed every SUMMARIZED entry not yet embedded for its current content."""
    entries = store.list_all("SUMMARIZED")
    c = _conn(store)
    have = {r[0]: (r[1], r[2]) for r in c.execute("SELECT path, content_hash, model FROM wiki_embeddings")}
    todo = [e for e in entries if have.get(e.path) != (e.content_hash, gemini_embed.EMBED_MODEL)]
    if not todo:
        return {"indexed": 0, "total": len(entries), "ok": True}
    vecs = embedder([f"{e.path}\n{e.summary}" for e in todo])
    if vecs is None or len(vecs) != len(todo):
        return {"indexed": 0, "total": len(entries), "ok": False,
                "reason": "embeddings unavailable (no Gemini key or the name masker is missing); keyword search still works"}
    with c:
        for e, v in zip(todo, vecs, strict=True):
            c.execute("INSERT OR REPLACE INTO wiki_embeddings VALUES (?,?,?,?)",
                      (e.path, e.content_hash, gemini_embed.EMBED_MODEL, json.dumps(v)))
    return {"indexed": len(todo), "total": len(entries), "ok": True}


def search(store: WikiStore, query: str, k: int = 5, embedder: Embedder = gemini_embed.embed_texts) -> list[dict[str, Any]]:
    """Top ``k`` wiki entries for ``query``: semantic when possible, keyword otherwise."""
    entries = {e.path: e for e in store.list_all("SUMMARIZED")}
    c = _conn(store)
    rows = c.execute("SELECT path, vector FROM wiki_embeddings WHERE model=?", (gemini_embed.EMBED_MODEL,)).fetchall()
    qv = embedder([query], query=True) if rows else None
    if qv:
        scored = sorted(((cosine_similarity(qv[0], json.loads(v)), p) for p, v in rows if p in entries), reverse=True)
        return [{"path": p, "summary": entries[p].summary, "score": round(s, 4), "mode": "semantic"} for s, p in scored[:k]]
    words = [w for w in query.lower().split() if len(w) > 2]
    scored = sorted(((sum(w in (e.path + " " + e.summary).lower() for w in words), p) for p, e in entries.items()), reverse=True)
    return [{"path": p, "summary": entries[p].summary, "score": s, "mode": "keyword"} for s, p in scored[:k] if s]
