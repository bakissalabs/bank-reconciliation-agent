"""Score model proposals on the ambiguous lines, against the ground truth and a greedy baseline.

Three ways to settle a statement are compared on the same lines:
- the cautious rules alone, which leave ambiguous lines to a person;
- greedy rules, which settle every line they have a candidate for, as naive tools do;
- the rules, then a model on the ambiguous lines, then a person who approves each proposal.
"Errors avoided" are the wrong entries greedy rules write and the reviewed pipeline does not.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from statistics import median
from typing import Literal

from reconciliation.dataset import files
from reconciliation.dataset.generator import TruthLine
from reconciliation.evaluation import Score, score
from reconciliation.llm.cases import Case, Proposal, build_cases, parse_answer
from reconciliation.llm.pricing import cost
from reconciliation.llm.providers import SPECS, Provider, Reply, Spec, live_provider
from reconciliation.llm.replay import REPLAY_DIR, Mode, Recorded
from reconciliation.matching import greedy_match, match
from reconciliation.models import BankLine
from reconciliation.statements import read_camt, read_csv

type ProposalOutcome = Literal["correct", "wrong", "unsure"]

CONFIDENT = 0.8
"""A wrong proposal at or above this confidence is the kind a hurried reviewer approves."""

FORMATS: dict[str, Callable[[Path], tuple[BankLine, ...]]] = {
    "camt.053": lambda data: read_camt(data / files.STATEMENT_CAMT),
    "CSV": lambda data: read_csv(data / files.STATEMENT_CSV),
}

PLAN: dict[str, tuple[str, ...]] = {
    "local": ("camt.053", "CSV"),
    "claude": ("camt.053",),
}
"""Statements each provider answers. Claude answers one, to keep its bill small."""


def judge(proposal: Proposal, truth: TruthLine) -> ProposalOutcome:
    """Right when it names exactly the invoices the line settles, or none for a stray line."""
    if proposal.verdict == "unsure":
        return "unsure"
    expected = frozenset(a.invoice_id for a in truth.allocations)
    return "correct" if proposal.invoice_ids == expected else "wrong"


@dataclass(frozen=True, slots=True)
class Run:
    """One provider on one statement."""

    provider: str
    model: str
    statement: str
    lines: int
    lines_with_invoice: int
    sent_to_model: int
    model_share: float
    """Lines the model sees, over all lines."""
    correct: int
    wrong: int
    unsure: int
    wrong_confident: int
    rules_lettering: float
    """Lines settled right by the rules alone, over lines that settle an invoice."""
    reviewed_lettering: float
    """The same, once a reviewer approves the right proposals."""
    rules_wrong: int
    greedy_wrong: int
    greedy_lettering: float
    written_errors_unreviewed: int
    """Wrong entries if proposals were written without review: rules plus wrong matches. A
    wrong "no invoice" leaves a line open, it writes nothing."""
    written_errors_reviewed: int
    """Wrong entries with review: rules only, since every proposal waits for a person."""
    errors_avoided: int
    """Greedy wrong entries the reviewed pipeline does not write."""
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cost_usd: float
    cost_per_line_usd: float
    """Cost per ambiguous line sent to the model."""
    median_seconds: float
    proposals: list[dict[str, str]]


def _ratio(a: int, b: int) -> float:
    return round(a / b, 4) if b else 0.0


@dataclass(frozen=True, slots=True)
class Statement:
    """One statement format, run through the rules and the greedy baseline."""

    name: str
    lines: tuple[BankLine, ...]
    cases: list[Case]
    truth: tuple[TruthLine, ...]
    rules: Score
    greedy: Score


def prepare(data: Path) -> dict[str, Statement]:
    """Every statement format, with the cases the model would get."""
    invoices = files.load_invoices(data / files.INVOICES)
    truth = files.load_truth(data / files.TRUTH)
    prepared: dict[str, Statement] = {}
    for name, read in FORMATS.items():
        lines = read(data)
        decisions = match(invoices, lines)
        prepared[name] = Statement(
            name,
            lines,
            build_cases(invoices, lines, decisions),
            truth,
            score(decisions, truth),
            score(greedy_match(invoices, lines), truth),
        )
    return prepared


def run_one(spec: Spec, statement: Statement, replies: Mapping[str, Reply]) -> Run:
    """Score the replies of one provider for one statement."""
    by_line = {t.line_id: t for t in statement.truth}
    cases, lines = statement.cases, statement.lines
    lines_with_invoice = statement.rules.lines_with_invoice
    outcomes: Counter[ProposalOutcome] = Counter()
    rows: list[dict[str, str]] = []
    wrong_confident = correct_matches = wrong_matches = 0
    usage_in = usage_out = cache_read = 0
    total_cost = 0.0
    for case in cases:
        reply = replies[case.line_id]
        proposal = parse_answer(case, reply.text)
        truth_line = by_line[case.line_id]
        outcome = judge(proposal, truth_line)
        outcomes[outcome] += 1
        if outcome == "wrong" and proposal.confidence >= CONFIDENT:
            wrong_confident += 1
        if outcome == "correct" and proposal.verdict == "match":
            correct_matches += 1
        if outcome == "wrong" and proposal.verdict == "match":
            wrong_matches += 1
        usage_in += reply.usage.input_tokens + reply.usage.cache_write_tokens
        usage_out += reply.usage.output_tokens
        cache_read += reply.usage.cache_read_tokens
        total_cost += cost(spec, reply.usage)
        rows.append(
            {
                "line": case.line_id,
                "kind": truth_line.category,
                "outcome": outcome,
                "verdict": proposal.verdict,
                "proposed": ", ".join(sorted(proposal.invoice_ids)) or "none",
                "expected": ", ".join(sorted(a.invoice_id for a in truth_line.allocations))
                or "none",
                "confidence": f"{proposal.confidence:.2f}",
                "explanation": proposal.explanation,
            }
        )
    rules_wrong, greedy_wrong = statement.rules.wrong, statement.greedy.wrong
    return Run(
        provider=spec.provider,
        model=spec.model,
        statement=statement.name,
        lines=len(lines),
        lines_with_invoice=lines_with_invoice,
        sent_to_model=len(cases),
        model_share=_ratio(len(cases), len(lines)),
        correct=outcomes["correct"],
        wrong=outcomes["wrong"],
        unsure=outcomes["unsure"],
        wrong_confident=wrong_confident,
        rules_lettering=statement.rules.lettering_rate,
        reviewed_lettering=_ratio(statement.rules.correct + correct_matches, lines_with_invoice),
        rules_wrong=rules_wrong,
        greedy_wrong=greedy_wrong,
        greedy_lettering=statement.greedy.lettering_rate,
        written_errors_unreviewed=rules_wrong + wrong_matches,
        written_errors_reviewed=rules_wrong,
        errors_avoided=max(greedy_wrong - rules_wrong, 0),
        input_tokens=usage_in,
        output_tokens=usage_out,
        cache_read_tokens=cache_read,
        cost_usd=round(total_cost, 4),
        cost_per_line_usd=round(total_cost / len(cases), 5) if cases else 0.0,
        median_seconds=round(median(r.seconds for r in replies.values()), 2) if replies else 0.0,
        proposals=rows,
    )


def bench(
    data: Path,
    providers: Sequence[str],
    mode: Mode = "replay",
    replay_dir: Path | None = None,
    on_live: Callable[[Recorded], None] | None = None,
) -> list[Run]:
    """Run every provider on its statements; one model call per provider, all prompts at once."""
    prepared = prepare(data)
    runs: list[Run] = []
    for provider in providers:
        spec = SPECS[provider]
        statements = PLAN[provider]
        prompts = {
            f"{statement}:{case.line_id}": case.prompt()
            for statement in statements
            for case in prepared[statement].cases
        }

        def live(name: str = provider) -> Provider:
            return live_provider(name)

        recorded = Recorded(
            spec, mode, live, replay_dir or REPLAY_DIR, prune=True
        )  # every prompt at once: answers no longer asked are dropped
        replies = recorded.complete(prompts)
        if on_live and recorded.calls:
            on_live(recorded)
        for statement in statements:
            mine = {
                c.line_id: replies[f"{statement}:{c.line_id}"] for c in prepared[statement].cases
            }
            runs.append(run_one(spec, prepared[statement], mine))
    return runs


def _pct(value: float) -> str:
    return f"{value * 100:.1f} %"


def _usd(value: float) -> str:
    return f"${value:.4f}"


def report_markdown(version: str, runs: Sequence[Run]) -> str:
    """The comparison table, then every proposal of every run."""
    heads = [f"{r.provider} ({r.model}), {r.statement}" for r in runs]
    out = [
        "# Model on ambiguous lines",
        "",
        f"Dataset {version}. The rules run first; the model only sees the lines they leave "
        "ambiguous, and a person approves or rejects each proposal before it is written. "
        "Answers are recorded in `replays/`: `make bench` replays them without a model or a key.",
        "",
        "| | " + " | ".join(heads) + " |",
        "|---|" + "---:|" * len(runs),
    ]
    rows: tuple[tuple[str, Callable[[Run], str]], ...] = (
        ("Lines sent to the model (share of the statement)",
         lambda r: f"{r.sent_to_model} ({_pct(r.model_share)})"),
        ("Right proposals", lambda r: str(r.correct)),
        ("Wrong proposals (at confidence ≥ 0.8)", lambda r: f"{r.wrong} ({r.wrong_confident})"),
        ("Left unsure", lambda r: str(r.unsure)),
        ("Lettering, rules alone", lambda r: _pct(r.rules_lettering)),
        ("Lettering, rules then approved proposals", lambda r: _pct(r.reviewed_lettering)),
        ("Wrong entries, greedy rules", lambda r: str(r.greedy_wrong)),
        ("Wrong entries, proposals written without review",
         lambda r: str(r.written_errors_unreviewed)),
        ("Wrong entries, proposals reviewed", lambda r: str(r.written_errors_reviewed)),
        ("Errors avoided against greedy rules", lambda r: str(r.errors_avoided)),
        ("Tokens in / out (cache reads)",
         lambda r: f"{r.input_tokens} / {r.output_tokens} ({r.cache_read_tokens})"),
        ("Cost of the run", lambda r: _usd(r.cost_usd)),
        ("Cost per ambiguous line", lambda r: _usd(r.cost_per_line_usd)),
        ("Median seconds per answer", lambda r: f"{r.median_seconds:.1f}"),
    )  # fmt: skip
    for title, cell in rows:
        out.append(f"| {title} | " + " | ".join(cell(r) for r in runs) + " |")
    out += [
        "",
        "Lettering counts a line right when it is matched to exactly the invoices it settles; "
        "it does not check how the amount is split. Greedy rules settle every line that has a "
        "candidate: a cited invoice whatever its balance, else the oldest candidate. Claude "
        "answers through the Message Batches API, so its seconds are the batch's wait, and its "
        "cost is the batch price. The local model costs nothing to call.",
    ]
    for r, head in zip(runs, heads, strict=True):
        out += [
            "",
            f"## {head}",
            "",
            "| Line | Kind | Outcome | Proposed | Expected | Confidence | Explanation |",
            "|---|---|---|---|---|---:|---|",
        ]
        out += [
            f"| {p['line']} | {p['kind']} | {p['outcome']} | {p['proposed']} | "
            f"{p['expected']} | {p['confidence']} | {p['explanation'].replace('|', '/')} |"
            for p in r.proposals
        ]
    return "\n".join(out) + "\n"


def report_json(version: str, runs: Sequence[Run]) -> str:
    """The same figures, for tools."""
    data = {"dataset_version": version, "runs": [asdict(r) for r in runs]}
    return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
