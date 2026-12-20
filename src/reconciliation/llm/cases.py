"""What the model sees for one ambiguous line, and how its answer is read back.

The model only ever sees lines the rules left `ambiguous`, with their candidates. Its answer is
a proposal: it is checked against the candidates and the line amount, then waits for a human.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, cast

from reconciliation.matching import Decision
from reconciliation.models import SETTLEMENT_GAP, Allocation, BankLine, Invoice, money

type Verdict = Literal["match", "no_invoice", "unsure"]

NEAR_AMOUNT = Decimal("0.02")
"""Open invoices within 2 % of the line amount are shown too, past the rules' candidates."""
NEAR_GAP = Decimal("0.05")
"""What is left once cited invoices are paid matches an open invoice within this."""
MAX_EXTRA = 5

SYSTEM_PROMPT = """\
You review bank statement lines that deterministic matching rules could not settle on their
own. For each line you get the line, the rule that stopped and why, the candidate invoices with
their open balance and the payments already matched to them, and the other unsettled lines of
the same statement that share a counterparty or an invoice with it.

Decide one of:
- "match": the line pays one or more candidate invoices. List each invoice with the part of the
  line amount it receives. The parts are positive and add up to the line amount without its
  sign, and no part exceeds the invoice's open balance. A partial payment gives the whole line
  amount to one invoice, which stays open. A line that pays up to 1 euro more than the open
  balance (rounding up) gives the invoice its open balance; the rest is a gap booked apart.
- "no_invoice": the evidence shows the line pays none of the candidates, for instance a
  second payment of an invoice that is already settled, or a refund. An amount that does not
  fit the candidates is not such evidence: answer "unsure".
- "unsure": the evidence does not single out an answer. Say what is missing.

How French companies pay, which the rules do not judge:
- Instalments ("acompte", "1/3", "solde") pay part of one invoice.
- A customer's bank may withhold a few euros of fees: the line is a little below the invoice.
- Some customers round to the euro.
- A customer paying the same amount every month settles the oldest open invoice first. Each
  earlier unsettled line of that customer takes one of those invoices before this line does:
  count them, oldest first, and give this line the next invoice in issue order.
- A reference to an invoice already settled by an earlier line, for the same amount, is a
  duplicate payment, not a new settlement.

Use only invoice ids from the candidates. Give a confidence between 0 and 1: the chance that
your answer is exactly right. Explain in one or two short sentences of plain English, citing
the facts that decide it (reference, name, amount, dates). A person approves or rejects every
proposal before anything is written, so state doubt plainly rather than guess.

Answer with the JSON object only."""

RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["match", "no_invoice", "unsure"]},
        "allocations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "invoice_id": {"type": "string"},
                    "amount": {"type": "number"},
                },
                "required": ["invoice_id", "amount"],
                "additionalProperties": False,
            },
        },
        "confidence": {"type": "number"},
        "explanation": {"type": "string"},
    },
    "required": ["verdict", "allocations", "confidence", "explanation"],
    "additionalProperties": False,
}


@dataclass(frozen=True, slots=True)
class Case:
    """One ambiguous line and its context, ready to send."""

    line_id: str
    amount: Decimal
    candidate_ids: tuple[str, ...]
    payload: dict[str, Any]
    open_balances: dict[str, Decimal]

    def prompt(self) -> str:
        """The user message: the context as JSON, keys sorted so the bytes never move."""
        return json.dumps(self.payload, ensure_ascii=False, indent=1, sort_keys=True)


@dataclass(frozen=True, slots=True)
class Proposal:
    """What the model proposes for one line, after checks."""

    line_id: str
    verdict: Verdict
    allocations: tuple[Allocation, ...]
    confidence: float
    explanation: str

    @property
    def invoice_ids(self) -> frozenset[str]:
        """The invoices the proposal settles."""
        return frozenset(a.invoice_id for a in self.allocations)


def _invoice_view(
    invoice: Invoice, open_balance: Decimal, settled_by: Sequence[dict[str, str]]
) -> dict[str, Any]:
    return {
        "id": invoice.id,
        "number": invoice.number,
        "direction": "we are paid" if invoice.direction == "in" else "we pay",
        "partner": invoice.partner.name,
        "issue_date": invoice.issue_date.isoformat(),
        "due_date": invoice.due_date.isoformat(),
        "total": str(invoice.total_gross),
        "open_balance": str(open_balance),
        "already_matched_payments": list(settled_by),
    }


def _line_view(line: BankLine) -> dict[str, Any]:
    return {
        "id": line.id,
        "booking_date": line.booking_date.isoformat(),
        "amount": str(line.amount),
        "direction": "credit (we are paid)" if line.amount > 0 else "debit (we pay)",
        "label": line.label,
        "counterparty": line.counterparty,
        "remittance": line.remittance,
    }


def build_cases(
    invoices: Iterable[Invoice], lines: Iterable[BankLine], decisions: Iterable[Decision]
) -> list[Case]:
    """One case per ambiguous decision, oldest line first.

    Balances are those the rules leave: model answers are only proposals, so one never changes
    what the model sees for another line. That keeps every case independent, which batching
    needs, and the related lines give the order where it matters.
    """
    by_invoice = {i.id: i for i in invoices}
    by_line = {b.id: b for b in lines}
    decided = sorted(decisions, key=lambda d: (by_line[d.line_id].booking_date, d.line_id))
    open_balance = {i.id: i.total_gross for i in by_invoice.values()}
    settled_by: dict[str, list[dict[str, str]]] = defaultdict(list)
    for d in decided:
        for a in d.allocations:
            open_balance[a.invoice_id] -= a.amount
            line = by_line[d.line_id]
            settled_by[a.invoice_id].append(
                {
                    "line": line.id,
                    "date": line.booking_date.isoformat(),
                    "amount": str(a.amount),
                    "remittance": line.remittance or line.label,
                }
            )
    ambiguous = [d for d in decided if d.status == "ambiguous"]
    cases: list[Case] = []
    for d in ambiguous:
        line = by_line[d.line_id]
        amount = abs(line.amount)
        direction = line.direction
        # Past the rules' candidates: invoices of about the line amount, and, when the line
        # pays more than the invoices it cites, those that fill the gap (a label cut short
        # loses the last references of a grouped payment).
        cited_due = sum((open_balance[i] for i in d.candidates), Decimal(0))
        gap = amount - cited_due if d.rule == "reference_mismatch" else Decimal(0)
        extra = [
            i.id
            for i in by_invoice.values()
            if i.id not in d.candidates
            and i.direction == direction
            and i.issue_date <= line.booking_date
            and open_balance[i.id] > 0
            and (
                abs(open_balance[i.id] - amount) <= amount * NEAR_AMOUNT
                or (gap > 0 and abs(open_balance[i.id] - gap) <= NEAR_GAP)
            )
        ][:MAX_EXTRA]
        candidate_ids = (*d.candidates, *extra)
        candidates = set(candidate_ids)
        partner = (line.counterparty or "").upper()
        related = [
            {
                **_line_view(by_line[o.line_id]),
                "position": "earlier than this line"
                if (by_line[o.line_id].booking_date, o.line_id) < (line.booking_date, line.id)
                else "later than this line",
            }
            for o in ambiguous
            if o.line_id != d.line_id
            and (
                candidates & set(o.candidates)
                or (partner and (by_line[o.line_id].counterparty or "").upper() == partner)
            )
        ]
        payload = {
            "line": _line_view(line),
            "rules": {"stopped_at": d.rule, "reason": d.reason},
            "candidates": [
                _invoice_view(by_invoice[i], open_balance[i], settled_by[i]) for i in candidate_ids
            ],
            "other_unsettled_lines": related,
        }
        balances = {i: open_balance[i] for i in candidate_ids}
        cases.append(Case(line.id, amount, candidate_ids, payload, balances))
    return cases


def _unsure(case: Case, why: str) -> Proposal:
    return Proposal(case.line_id, "unsure", (), 0.0, why)


def parse_answer(case: Case, text: str) -> Proposal:
    """Read a model answer. Anything that breaks a rule becomes `unsure`, with the reason."""
    try:
        data = cast(Mapping[str, Any], json.loads(text))
        verdict = cast(Verdict, data["verdict"])
        confidence = min(max(float(data["confidence"]), 0.0), 1.0)
        explanation = str(data["explanation"]).strip()
        raw = cast(list[Mapping[str, Any]], data.get("allocations") or [])
        allocations = tuple(Allocation(str(a["invoice_id"]), money(str(a["amount"]))) for a in raw)
    except (ValueError, KeyError, TypeError, InvalidOperation):
        return _unsure(case, "the model answer could not be read")
    if verdict not in {"match", "no_invoice", "unsure"}:
        return _unsure(case, f"the model answered an unknown verdict {verdict!r}")
    if verdict != "match":
        return Proposal(case.line_id, verdict, (), confidence, explanation)
    problem = _allocation_problem(case, allocations)
    if problem:
        return _unsure(case, problem)
    return Proposal(case.line_id, "match", allocations, confidence, explanation)


def _allocation_problem(case: Case, allocations: Sequence[Allocation]) -> str | None:
    unknown = [a.invoice_id for a in allocations if a.invoice_id not in case.candidate_ids]
    if unknown:
        return f"the model cited invoices outside the candidates: {unknown}"
    if not allocations or any(a.amount <= 0 for a in allocations):
        return "the model proposed a match without positive amounts"
    if len({a.invoice_id for a in allocations}) != len(allocations):
        return "the model listed one invoice twice"
    over = [a.invoice_id for a in allocations if a.amount > case.open_balances[a.invoice_id]]
    if over:
        return f"the model gave more than the open balance to {', '.join(over)}"
    return settlement_problem(case.amount, sum((a.amount for a in allocations), Decimal(0)))


def settlement_problem(line_amount: Decimal, total: Decimal) -> str | None:
    """Parts may fall short of the line by a rounding gap, never exceed it."""
    if total > line_amount or line_amount - total > SETTLEMENT_GAP:
        return f"the parts add up to {total}, the line is {line_amount}"
    return None
