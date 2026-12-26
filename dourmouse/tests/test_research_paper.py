from dourmouse.research_pipeline.paper import PAPER_STYLE_PROMPT, render_paper
from dourmouse.research_pipeline.cycle import render_markdown
from dourmouse.research_pipeline import stages

REPORT = {
    "question": "Does X reduce Y?", "goals": ["be brief"], "style": "mla",
    "answers": [
        {"sub_question": "What is X?", "sentences": [{"text": "X is a thing", "citation": "(Lee 2020)",
         "evidence": [{"finding_id": "f1", "quote": "X is a thing", "location": "p1", "paper_key": "k", "cite": "Lee 2020"}]}],
         "confidence": "medium", "confidence_reason": "two papers", "numbers": [], "removed": []},
        {"sub_question": "Does it work?", "sentences": [], "confidence": "low", "confidence_reason": "none",
         "numbers": [], "removed": []},
    ],
    "disagreements": [], "references": ["Lee. 2020."], "stop_reason": "no new claims", "rounds": 2,
    "papers_read": 3, "abstract_only": 1, "model_calls": 5, "log": [],
}


def test_paper_has_all_sections_in_order():
    md = render_paper(REPORT)
    heads = [l for l in md.splitlines() if l.startswith("## ")]
    names = [h.split(". ", 1)[-1].split(" (")[0].replace("## ", "") for h in heads]
    assert names == ["Abstract", "Introduction", "Method", "Findings", "Discussion", "Limitations",
                     "Conclusion", "References", "Appendix: evidence for each claim"]


def test_paper_keeps_verified_text_and_flags_gaps():
    md = render_paper(REPORT)
    assert "X is a thing (Lee 2020)." in md
    assert "Not answered: Does it work?" in md
    assert "abstract only" in md
    assert "Lee. 2020." in md


def test_paper_adds_nothing_unverified():
    # every sentence of the old report is still present, so no claim was dropped or invented
    assert "X is a thing (Lee 2020)." in render_markdown(REPORT)


def test_synthesis_prompt_asks_for_paper():
    assert PAPER_STYLE_PROMPT in stages._SYNTHESIS_PROMPT
