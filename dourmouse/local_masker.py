"""Fast local name masking for whole folders (laptop-wide RAG, Dell/desktop offload).

Layers, cheapest first, all CPU only and fully local (nothing leaves the machine):
  1. rules: emails, phones, cards (Luhn), IBAN, IPs, URLs with credentials, Emirates ID
  2. gazetteer: names Adit lists in a contacts file (exact, case-insensitive, whole word)
  3. optional NER: GLiNER or spaCy, used only if installed (``pip install gliner`` / ``spacy``)
The slow qwen3:8b detector stays a hook for hard cases only; it is not needed for this batch path.

CLI:  python -m dourmouse.local_masker SRC DEST [--names contacts.txt] [--ner auto|gliner|spacy|none]
Masked copies go to DEST (mirror tree); the placeholder map goes to DEST/.mask_map.json (0600) so replies can
be restored locally. Folders/files that look like secrets are skipped, never read.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Callable, Iterable

SKIP_DIRS = {".ssh", ".gnupg", ".aws", ".git", "node_modules", "__pycache__", ".venv", "venv", "Library",
             "vault", "secrets", "keychain", "keychains", "passwords", ".password-store", ".config/gcloud"}
SECRET_NAME = re.compile(r"(\.env|id_(rsa|ed25519|ecdsa)|\.pem$|\.key$|\.p12$|\.pfx$|\.kdbx$|password|passwd|"
                         r"secret|credential|token|apikey|api_key|vault|keychain|\.mask_map\.json)", re.I)
TEXT_EXT = {".txt", ".md", ".csv", ".json", ".log", ".html", ".htm", ".xml", ".rtf", ".tex", ".yaml", ".yml",
            ".py", ".js", ".ts", ".eml", ".ics", ".vcf"}
MAX_BYTES = 5_000_000

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
URL_CRED = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s/:@]+:[^\s/@]+@[^\s]+", re.I)
IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]{4}){3,7}(?:[ ]?[A-Z0-9]{1,4})?\b")
CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")
EID = re.compile(r"\b784[- ]?\d{4}[- ]?\d{7}[- ]?\d\b")
IPV4 = re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b")
PHONE = re.compile(r"(?<![\w.])(?:\+|00)\d[\d ()-]{7,16}\d(?!\w)")
TITLE_NAME = re.compile(r"\b(?:Dear|Hi|Hello|Hey|From|To|Cc|Mr|Mrs|Ms|Dr|Prof)\.?:?\s+"
                        r"([A-Z][a-z]{1,20}(?:\s+[A-Z][a-z]{1,20}){0,2})")


def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d = d * 2 - 9 if d * 2 > 9 else d * 2
        total += d
        alt = not alt
    return total % 10 == 0


class Placeholders:
    """value <-> [KIND_n]; stable across the whole batch so the same person gets the same tag."""

    def __init__(self) -> None:
        self.by_value: dict[tuple[str, str], str] = {}
        self.count: dict[str, int] = {}

    def get(self, kind: str, value: str) -> str:
        key = (kind, value.lower() if kind == "NAME" else value)
        if key not in self.by_value:
            self.count[kind] = self.count.get(kind, 0) + 1
            self.by_value[key] = f"[{kind}_{self.count[kind]}]"
        return self.by_value[key]

    def export(self) -> dict[str, str]:
        return {ph: k[1] for k, ph in self.by_value.items()}


def load_names(path: Path | None) -> list[str]:
    if not path or not path.exists():
        return []
    names = [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.startswith("#")]
    # also the individual words of multi-word names (>=4 letters) so "Ayse" alone is caught
    extra = [w for n in names for w in n.split() if len(w) >= 4 and w.isalpha()]
    return sorted(set(names + extra), key=len, reverse=True)


def make_ner(kind: str = "auto") -> Callable[[str], list[tuple[str, str]]] | None:
    """Return fn(text)->[(KIND, span)] or None. Never raises when a library is missing."""
    if kind == "none":
        return None
    if kind in ("auto", "gliner"):
        try:
            from gliner import GLiNER  # type: ignore

            model = GLiNER.from_pretrained("urchade/gliner_small-v2.1")
            labels = ["person", "organization", "location"]
            tag = {"person": "NAME", "organization": "ORG", "location": "PLACE"}

            def run(text: str) -> list[tuple[str, str]]:
                out = []
                for i in range(0, len(text), 1500):
                    for e in model.predict_entities(text[i:i + 1500], labels, threshold=0.5):
                        out.append((tag[e["label"]], e["text"]))
                return out

            return run
        except Exception:
            if kind == "gliner":
                raise
    if kind in ("auto", "spacy"):
        try:
            import spacy  # type: ignore

            nlp = spacy.load("en_core_web_sm", disable=["lemmatizer"])
            tag = {"PERSON": "NAME", "ORG": "ORG", "GPE": "PLACE", "LOC": "PLACE", "FAC": "PLACE"}

            def run(text: str) -> list[tuple[str, str]]:
                nlp.max_length = max(nlp.max_length, len(text) + 10)
                return [(tag[e.label_], e.text) for e in nlp(text).ents if e.label_ in tag]

            return run
        except Exception:
            if kind == "spacy":
                raise
    return None


class Masker:
    def __init__(self, names: Iterable[str] = (), ner: Callable[[str], list[tuple[str, str]]] | None = None,
                 placeholders: Placeholders | None = None) -> None:
        self.ph = placeholders or Placeholders()
        self.ner = ner
        names = list(names)
        self.name_re = (re.compile(r"(?<![\w])(?:" + "|".join(re.escape(n) for n in names) + r")(?![\w])", re.I)
                        if names else None)

    def mask(self, text: str) -> str:
        ph = self.ph
        text = URL_CRED.sub(lambda m: ph.get("SECRET", m.group(0)), text)
        text = EMAIL.sub(lambda m: ph.get("EMAIL", m.group(0).lower()), text)
        text = EID.sub(lambda m: ph.get("ID", m.group(0)), text)
        text = IBAN.sub(lambda m: ph.get("IBAN", m.group(0)), text)

        def card(m: re.Match) -> str:
            digits = re.sub(r"\D", "", m.group(0))
            return ph.get("CARD", digits) if 13 <= len(digits) <= 19 and _luhn(digits) else m.group(0)

        text = CARD.sub(card, text)
        text = IPV4.sub(lambda m: ph.get("IP", m.group(0)), text)
        text = PHONE.sub(lambda m: ph.get("PHONE", re.sub(r"\D", "", m.group(0))), text)
        if self.name_re:
            text = self.name_re.sub(lambda m: ph.get("NAME", m.group(0)), text)
        text = TITLE_NAME.sub(lambda m: m.group(0).replace(m.group(1), ph.get("NAME", m.group(1))), text)
        if self.ner:
            spans = sorted({s for _, s in self.ner(text)} , key=len, reverse=True)
            kinds = {s: k for k, s in self.ner(text)} if spans else {}
            for s in spans:
                if len(s) >= 3 and not s.startswith("[") and s in text:
                    text = re.sub(r"(?<!\w)" + re.escape(s) + r"(?!\w)", ph.get(kinds[s], s), text)
        return text


def iter_files(src: Path) -> Iterable[Path]:
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not SECRET_NAME.search(d) and not d.startswith(".")]
        for f in files:
            p = Path(root) / f
            if p.suffix.lower() in TEXT_EXT and not SECRET_NAME.search(f) and not f.startswith("."):
                try:
                    if p.stat().st_size <= MAX_BYTES:
                        yield p
                except OSError:
                    continue


def run_batch(src: Path, dest: Path, masker: Masker) -> dict[str, int]:
    """Incremental: unchanged files (by size+mtime) are skipped on re-run."""
    dest.mkdir(parents=True, exist_ok=True)
    manifest_p = dest / ".mask_manifest.json"
    manifest = json.loads(manifest_p.read_text()) if manifest_p.exists() else {}
    stats = {"masked": 0, "skipped_unchanged": 0, "unreadable": 0}
    for p in iter_files(src):
        rel = str(p.relative_to(src))
        sig = f"{p.stat().st_size}:{int(p.stat().st_mtime)}"
        if manifest.get(rel) == sig:
            stats["skipped_unchanged"] += 1
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            stats["unreadable"] += 1
            continue
        out = dest / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(masker.mask(text), encoding="utf-8")
        manifest[rel] = sig
        stats["masked"] += 1
    manifest_p.write_text(json.dumps(manifest))
    mp = dest / ".mask_map.json"
    mp.write_text(json.dumps(masker.ph.export()))
    os.chmod(mp, 0o600)
    return stats


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("src", type=Path)
    ap.add_argument("dest", type=Path)
    ap.add_argument("--names", type=Path, help="text file, one contact name per line")
    ap.add_argument("--ner", default="auto", choices=["auto", "gliner", "spacy", "none"])
    a = ap.parse_args(argv)
    ner = make_ner(a.ner)
    print(f"NER backend: {'on' if ner else 'off (rules + contacts only)'}", file=sys.stderr)
    stats = run_batch(a.src, a.dest, Masker(load_names(a.names), ner))
    print(json.dumps(stats))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
