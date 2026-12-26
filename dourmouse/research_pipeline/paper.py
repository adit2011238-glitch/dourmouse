"""Research output as a full research paper (thread: "Make Research output full papers").

Route chosen: structure and prompts, not a trained model. The pipeline already
verifies every sentence against a quoted passage, and a small local model
trained to write papers would write fluent text that is not tied to those
quotes. So the paper is assembled from the verified sentences (``render_paper``,
no model call, nothing invented) and the free-text paths (the synthesis prompt
and the research agent) are told to use the same paper structure
(``PAPER_STYLE_PROMPT``).
"""

from __future__ import annotations

from typing import Any

#: Appended to prompts that write free text for a research question.
PAPER_STYLE_PROMPT = (
    "FORMAT: write a full research paper in Markdown, not a chat answer. Sections in order: "
    "Title; Abstract (120-200 words: question, method, main findings, main limit); 1 Introduction "
    "(why the question matters, what is asked); 2 Method (what was searched and read, how claims "
    "were checked); 3 Findings (one subsection per sub-question, every sentence cited); "
    "4 Discussion (how findings fit together, where sources disagree and why); 5 Limitations "
    "(abstract-only sources, gaps, weak evidence); 6 Conclusion; References. Formal third-person "
    "prose, whole paragraphs, no bullet-only sections. Every factual sentence carries a citation "
    "to a source that was really read. Never invent a source, number or quote; where evidence is "
    "missing say so in Limitations rather than filling the gap."
)

_LOW = {"low", "none", "unknown"}


def _first_sentence(a: dict[str, Any]) -> str:
    for s in a.get("sentences") or []:
        t = " ".join(f"{s['text'].rstrip('.')} {s.get('citation', '')}".split()).rstrip()
        return t if t.endswith(".") else t + "."
    return ""


def render_paper(report: dict[str, Any]) -> str:
    """The verified report laid out as a paper. Same sentences, citations and
    references as ``cycle.render_markdown``; only the structure differs."""
    style = "APA" if report.get("style") == "apa" else "MLA"
    answers = report["answers"]
    answered = [a for a in answers if a["sentences"]]
    unanswered = [a for a in answers if not a["sentences"]]
    weak = [a for a in answered if str(a.get("confidence", "")).lower() in _LOW]
    n_papers = report.get("papers_read", 0)
    abstract_only = report.get("abstract_only", 0)

    out = [f"# {report['question']}", ""]
    out += ["## Abstract", ""]
    lead = [t for t in (_first_sentence(a) for a in answered) if t][:4]
    out.append(
        f"This paper addresses the question: {report['question'].rstrip('?')}? "
        f"It reviews {n_papers} paper(s) ({abstract_only} from the abstract only) and answers "
        f"{len(answered)} of {len(answers)} sub-questions with checked citations. "
        + " ".join(lead)
        + (f" {len(unanswered)} sub-question(s) could not be answered from the evidence found." if unanswered else "")
    )
    out += ["", "## 1. Introduction", ""]
    out.append(f"The question studied is: {report['question']}")
    if report.get("goals"):
        out.append("")
        out.append("The goals were: " + "; ".join(report["goals"]) + ".")
    out.append("")
    out.append("It was split into these sub-questions: " + " ".join(
        f"({n}) {a['sub_question']}" for n, a in enumerate(answers, 1)))

    out += ["", "## 2. Method", ""]
    out.append(
        f"Papers were found through the open scholarly indexes and read in full where the text was "
        f"available. {n_papers} paper(s) were read, {abstract_only} of them from the abstract only. "
        f"Each finding keeps the exact quote and its location. Every sentence below was checked against "
        f"its cited quotes (shared content words, every number present, same polarity); a sentence "
        f"with no valid citation was removed. Reference style: {style}.")

    out += ["", "## 3. Findings", ""]
    for n, a in enumerate(answers, 1):
        out += [f"### 3.{n} {a['sub_question']}", ""]
        if a["sentences"]:
            out.append(" ".join(f"{s['text'].rstrip('.')} {s['citation']}.".replace(" .", ".")
                                if s["citation"] else s["text"] for s in a["sentences"]))
        else:
            out.append("Not answered: the evidence found does not address this sub-question.")
        out += ["", f"Confidence: {a['confidence']} ({a['confidence_reason']})."]
        for q in a.get("numbers") or []:
            st = q["statistics"]
            if "error" in st:
                continue
            vals = ", ".join(v["as_written"] for v in q["values"])
            out.append(f"Reported {q['quantity']} ({q['unit']}): {vals}; n={st['n']}, mean {st['mean']:.3g}, "
                       f"95% CI {st['ci95'][0]:.3g} to {st['ci95'][1]:.3g}. {st['method'].capitalize()}.")
        out.append("")

    out += ["## 4. Discussion", ""]
    if report["disagreements"]:
        out.append("The sources do not fully agree:")
        out.append("")
        for d in report["disagreements"]:
            out.append(f"- On \"{d['sub_question']}\": \"{d['a']['quote']}\" ({d['a']['cite']}) versus "
                       f"\"{d['b']['quote']}\" ({d['b']['cite']}). {d['note']}")
    else:
        out.append("No disagreement was found among the cited findings.")

    out += ["", "## 5. Limitations", ""]
    lim = []
    if abstract_only:
        lim.append(f"{abstract_only} of {n_papers} paper(s) were read from the abstract only, so details may be missing.")
    for a in unanswered:
        lim.append(f"Not answered: {a['sub_question']}")
    for a in weak:
        lim.append(f"Weak evidence ({a['confidence']}): {a['sub_question']}")
    lim.append(f"The search stopped because: {report['stop_reason']} (rounds: {report['rounds']}).")
    out += [f"- {x}" for x in lim]

    out += ["", "## 6. Conclusion", ""]
    if answered:
        out.append(f"The evidence answers {len(answered)} of {len(answers)} sub-questions. "
                   + " ".join(t for t in (_first_sentence(a) for a in answered) if t))
    else:
        out.append("The evidence found did not answer the question.")

    out += ["", f"## References ({style})", ""] + [f"- {r}" for r in report["references"]]
    out += ["", "## Appendix: evidence for each claim", ""]
    for n, a in enumerate(answers, 1):
        for s in a["sentences"]:
            for e in s["evidence"]:
                out.append(f"- {n}. {e['cite']}, {e['location'] or 'location not found'}: \"{e['quote']}\"")
    return "\n".join(out).rstrip() + "\n"
