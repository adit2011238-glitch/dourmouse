import time

from dourmouse import gemini_embed
from dourmouse.device_wiki import embed
from dourmouse.device_wiki.core import WikiEntry
from dourmouse.device_wiki.store import WikiStore


def _fake(url, body, key):
    def vec(t):
        return [1.0, 0.0] if "cat" in t else [0.0, 1.0]

    return {"embeddings": [{"values": vec(r["content"]["parts"][0]["text"])} for r in body["requests"]]}


def test_embed_masks_before_sending(monkeypatch):
    monkeypatch.setattr(gemini_embed, "_api_key", lambda: "k")
    sent = []

    def spy(url, body, key):
        sent.append(body["requests"][0]["content"]["parts"][0]["text"])
        return _fake(url, body, key)

    out = gemini_embed.embed_texts(["Ayse likes cats"], mask=lambda t: t.replace("Ayse", "[NAME_1]"), transport=spy)
    assert out == [[1.0, 0.0]] and sent == ["[NAME_1] likes cats"]


def test_embed_refuses_without_masker_or_key(monkeypatch):
    monkeypatch.setattr(gemini_embed, "_api_key", lambda: "k")
    monkeypatch.setattr(gemini_embed, "default_mask", lambda: None)
    assert gemini_embed.embed_texts(["x"], transport=_fake) is None
    monkeypatch.setattr(gemini_embed, "_api_key", lambda: "")
    assert gemini_embed.embed_texts(["x"], mask=lambda t: t, transport=_fake) is None


def test_wiki_index_and_search(tmp_path):
    store = WikiStore(tmp_path / "wiki.db")
    now = time.time()
    store.save_entry(WikiEntry("/a.md", "h1", 1, "SUMMARIZED", "notes about a cat", now, now))
    store.save_entry(WikiEntry("/b.md", "h2", 1, "SUMMARIZED", "tax receipts", now, now))
    def ok(texts, query=False):
        return [[1.0, 0.0] if "cat" in t else [0.0, 1.0] for t in texts]

    assert embed.index_wiki(store, ok)["indexed"] == 2
    assert embed.index_wiki(store, ok)["indexed"] == 0
    assert embed.search(store, "cat", 1, ok)[0]["path"] == "/a.md"


def test_search_falls_back_to_keywords(tmp_path):
    store = WikiStore(tmp_path / "wiki.db")
    now = time.time()
    store.save_entry(WikiEntry("/b.md", "h2", 1, "SUMMARIZED", "tax receipts", now, now))
    def none(texts, query=False):
        return None

    assert embed.index_wiki(store, none)["ok"] is False
    assert embed.search(store, "tax", 3, none)[0]["mode"] == "keyword"


def test_default_mask_also_hides_emails_phones_cards_and_keys():
    mask = gemini_embed.default_mask()
    out = mask("mail priya@x.com call +44 7700 900123 card 4111 1111 1111 1111 key sk-ant-abcdefghijklmnop1234567890")
    for leaked in ("priya@x.com", "7700 900123", "4111", "sk-ant-"):
        assert leaked not in out
