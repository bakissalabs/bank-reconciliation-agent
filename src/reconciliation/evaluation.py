"""Score matching decisions against the ground truth, and write the report."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from typing import Literal

from reconciliation.dataset.generator import CATEGORIES, TruthLine
from reconciliation.matching import Decision

type Outcome = Literal["correct", "wrong", "review", "missed", "rejected"]
"""
`correct`: matched to exactly the right invoices. `wrong`: matched, but not as the truth says.
`review`: left ambiguous. `missed`: no candidate though the line settles an invoice.
`rejected`: no candidate, and rightly so.
"""

OUTCOMES: tuple[Outcome, ...] = ("correct", "wrong", "review", "missed", "rejected")


def outcome(decision: Decision, truth: TruthLine) -> Outcome:
    """Compare one decision with the truth. Only the set of invoices counts, not the split."""
    expected = {a.invoice_id for a in truth.allocations}
    if decision.status == "matched":
        return "correct" if {a.invoice_id for a in decision.allocations} == expected else "wrong"
    if decision.status == "ambiguous":
        return "review"
    return "missed" if expected else "rejected"


@dataclass(frozen=True, slots=True)
class Score:
    """The figures for one statement."""

    lines: int
    lines_with_invoice: int
    matched: int
    correct: int
    wrong: int
    review: int
    review_with_truth_in_candidates: int
    missed: int
    rejected: int
    lettering_rate: float
    """Lines settled right by the rules, over lines that settle an invoice."""
    precision: float
    """Right automatic matches over all automatic matches."""
    review_share: float
    """Lines left for review, over all lines."""
    by_category: dict[str, dict[Outcome, int]]
    by_rule: dict[str, int]
    errors: list[dict[str, str]]


def _ratio(a: int, b: int) -> float:
    return round(a / b, 4) if b else 0.0


def score(decisions: Sequence[Decision], truth: Sequence[TruthLine]) -> Score:
    """Score a whole run. Every truth line needs a decision."""
    by_id = {d.line_id: d for d in decisions}
    if set(by_id) != {t.line_id for t in truth}:
        raise ValueError("decisions and ground truth cover different lines")
    counts: Counter[Outcome] = Counter()
    by_category = {c: dict.fromkeys(OUTCOMES, 0) for c in CATEGORIES}
    errors: list[dict[str, str]] = []
    in_candidates = 0
    for line in truth:
        decision = by_id[line.line_id]
        result = outcome(decision, line)
        counts[result] += 1
        by_category[line.category][result] += 1
        expected = {a.invoice_id for a in line.allocations}
        if result == "review" and expected and expected <= set(decision.candidates):
            in_candidates += 1
        if result == "wrong":
            errors.append(
                {
                    "line": line.line_id,
                    "category": line.category,
                    "rule": decision.rule,
                    "matched": ", ".join(a.invoice_id for a in decision.allocations),
                    "expected": ", ".join(sorted(expected)) or "none",
                }
            )
    with_invoice = sum(1 for t in truth if t.allocations)
    matched = counts["correct"] + counts["wrong"]
    return Score(
        lines=len(truth),
        lines_with_invoice=with_invoice,
        matched=matched,
        correct=counts["correct"],
        wrong=counts["wrong"],
        review=counts["review"],
        review_with_truth_in_candidates=in_candidates,
        missed=counts["missed"],
        rejected=counts["rejected"],
        lettering_rate=_ratio(counts["correct"], with_invoice),
        precision=_ratio(counts["correct"], matched),
        review_share=_ratio(counts["review"], len(truth)),
        by_category={c: v for c, v in by_category.items() if any(v.values())},
        by_rule=dict(sorted(Counter(d.rule for d in decisions).items())),
        errors=errors,
    )


def _pct(value: float) -> str:
    return f"{value * 100:.1f} %"


def report_markdown(version: str, seed: int, scores: dict[str, Score]) -> str:
    """A short Markdown report, one column per statement format."""
    names = list(scores)
    out = [
        "# Rule-based matching",
        "",
        f"Dataset {version}, seed {seed}. No model is called. Regenerate with `make measure`.",
        "",
        "| | " + " | ".join(names) + " |",
        "|---|" + "---:|" * len(names),
    ]
    rows: tuple[tuple[str, Callable[[Score], str]], ...] = (
        ("Statement lines", lambda s: str(s.lines)),
        ("Lines that settle an invoice", lambda s: str(s.lines_with_invoice)),
        ("Lettering rate (right matches / lines that settle an invoice)",
         lambda s: _pct(s.lettering_rate)),
        ("Automatic matches", lambda s: str(s.matched)),
        ("Errors (wrong automatic matches)", lambda s: str(s.wrong)),
        ("Precision", lambda s: _pct(s.precision)),
        ("Left for review (ambiguous)", lambda s: f"{s.review} ({_pct(s.review_share)})"),
        ("Review lines with the answer among candidates",
         lambda s: str(s.review_with_truth_in_candidates)),
        ("Missed (no candidate, but settles an invoice)", lambda s: str(s.missed)),
        ("Rightly left alone (settles no invoice)", lambda s: str(s.rejected)),
    )  # fmt: skip
    for title, cell in rows:
        out.append(f"| {title} | " + " | ".join(cell(scores[n]) for n in names) + " |")
    for name in names:
        s = scores[name]
        out += [
            "",
            f"## {name}: by kind of line",
            "",
            "| Kind | " + " | ".join(OUTCOMES) + " |",
            "|---|" + "---:|" * len(OUTCOMES),
        ]
        for category, counts in s.by_category.items():
            out.append(f"| {category} | " + " | ".join(str(counts[o]) for o in OUTCOMES) + " |")
        out += ["", "Rules fired: " + ", ".join(f"{r} {n}" for r, n in s.by_rule.items()) + "."]
        if s.errors:
            out += ["", "Errors:", ""]
            out += [
                f"- {e['line']} ({e['category']}, rule {e['rule']}): matched {e['matched']}, "
                f"expected {e['expected']}"
                for e in s.errors
            ]
    return "\n".join(out) + "\n"


def report_json(version: str, seed: int, scores: dict[str, Score]) -> str:
    """The same figures, for tools."""
    data = {
        "dataset_version": version,
        "seed": seed,
        "results": {name: asdict(s) for name, s in scores.items()},
    }
    return json.dumps(data, indent=2, sort_keys=True) + "\n"
