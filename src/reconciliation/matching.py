"""Rule-based matching of bank lines to open invoices.

The rules only settle a line when the evidence leaves one answer: a reference and the amount,
or the counterparty and the amount. Everything else is left `ambiguous`, with its candidates,
for a reviewer (an LLM, then a human). A wrong automatic match costs more than a review.
"""

from __future__ import annotations

import itertools
import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from reconciliation.models import Allocation, BankLine, Invoice, Party

type Status = Literal["matched", "ambiguous", "unmatched"]

LEGAL_FORMS = frozenset({"SA", "SAS", "SASU", "SARL", "EURL", "SNC", "SCI", "SCOP"})


@dataclass(frozen=True, slots=True)
class Rules:
    """Tunable thresholds."""

    tolerance: Decimal = Decimal("0.05")
    """Largest gap, in euros, still read as a rounding difference."""
    max_group: int = 4
    """Most invoices one payment may settle without a reference."""
    max_group_pool: int = 12
    """Most open invoices of one counterparty searched for a group: 12, with groups of up to
    4, is 781 sums. Past that, the line goes to review rather than to an unbounded search."""


@dataclass(frozen=True, slots=True)
class Decision:
    """The outcome for one bank line, with the rule that produced it and why."""

    line_id: str
    status: Status
    rule: str
    reason: str
    allocations: tuple[Allocation, ...] = ()
    candidates: tuple[str, ...] = ()


def ascii_upper(text: str) -> str:
    """Upper case without accents, as banks print labels."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).upper()


def _words(text: str) -> str:
    return " " + " ".join(re.findall(r"[A-Z0-9]+", ascii_upper(text))) + " "


def _tokens(text: str) -> tuple[str, ...]:
    # Leading zeros are dropped so that FA-2026-0012 and FA 2026 12 give the same tokens.
    return tuple(t if t.isalpha() else str(int(t)) for t in re.findall(r"[A-Z]+|\d+", text))


def _compact(text: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", ascii_upper(text))


def _contains(haystack: Sequence[str], needle: Sequence[str]) -> bool:
    n = len(needle)
    return any(tuple(haystack[i : i + n]) == tuple(needle) for i in range(len(haystack) - n + 1))


def _compact_hit(text: str, key: str) -> bool:
    """`key` inside `text`, not glued to more digits (FA20260012 is not in FA202600123)."""
    start = text.find(key)
    while start != -1:
        end = start + len(key)
        before = text[start - 1] if start else ""
        after = text[end] if end < len(text) else ""
        if not (key[0].isdigit() and before.isdigit()) and not (
            key[-1].isdigit() and after.isdigit()
        ):
            return True
        start = text.find(key, start + 1)
    return False


def company_core(party: Party) -> str:
    """The name without its legal form, as words: `Atelier Corvelle SARL` gives ATELIER CORVELLE."""
    words = [w for w in _words(party.name).split() if w not in LEGAL_FORMS]
    return " ".join(words)


@dataclass(frozen=True, slots=True)
class _Evidence:
    line: BankLine
    references: tuple[str, ...]
    partners: frozenset[str]

    @property
    def amount(self) -> Decimal:
        return abs(self.line.amount)


class Matcher:
    """Match a statement against a set of invoices. One instance, one run."""

    def __init__(self, invoices: Iterable[Invoice], rules: Rules | None = None) -> None:
        self.rules = rules or Rules()
        self.invoices = {invoice.id: invoice for invoice in invoices}
        self.open = {invoice.id: invoice.total_gross for invoice in self.invoices.values()}
        # A number with no letter or digit cannot be cited: an empty key would match any text.
        self._keys = {
            invoice.id: (_tokens(ascii_upper(invoice.number)), _compact(invoice.number))
            for invoice in self.invoices.values()
            if _compact(invoice.number)
        }
        self._cores = {
            invoice.partner.siren: company_core(invoice.partner)
            for invoice in self.invoices.values()
        }

    # Evidence ---------------------------------------------------------------------------------

    def _evidence(self, line: BankLine) -> _Evidence:
        text = " ".join(p for p in (line.counterparty, line.remittance, line.label) if p)
        tokens, compact, words = _tokens(ascii_upper(text)), _compact(text), _words(text)
        references = tuple(
            invoice_id
            for invoice_id, (key_tokens, key_compact) in self._keys.items()
            if self.invoices[invoice_id].direction == line.direction
            and (_contains(tokens, key_tokens) or _compact_hit(compact, key_compact))
        )
        partners = frozenset(siren for siren, core in self._cores.items() if f" {core} " in words)
        return _Evidence(line, references, partners)

    def _open_for(self, evidence: _Evidence, siren: str | None = None) -> list[Invoice]:
        line = evidence.line
        return [
            invoice
            for invoice in self.invoices.values()
            if self.open[invoice.id] > 0
            and invoice.direction == line.direction
            and invoice.issue_date <= line.booking_date
            and (siren is None or invoice.partner.siren == siren)
        ]

    def _close(self, invoices: Sequence[Invoice], amount: Decimal) -> tuple[Allocation, ...]:
        """Settle `invoices` with `amount`; the last one absorbs the rounding gap."""
        allocations: list[Allocation] = []
        left = amount
        for n, invoice in enumerate(invoices):
            part = left if n == len(invoices) - 1 else self.open[invoice.id]
            allocations.append(Allocation(invoice.id, part))
            left -= part
            self.open[invoice.id] = Decimal(0)
        return tuple(allocations)

    def _near(self, a: Decimal, b: Decimal) -> bool:
        return abs(a - b) <= self.rules.tolerance

    def _numbers(self, ids: Iterable[str]) -> str:
        return ", ".join(self.invoices[i].number for i in ids)

    # Rules ------------------------------------------------------------------------------------

    def _by_reference(self, evidence: _Evidence) -> Decision | None:
        referenced = [self.invoices[i] for i in evidence.references]
        if not referenced or any(self.open[i.id] != i.total_gross for i in referenced):
            return None
        due = sum((self.open[i.id] for i in referenced), Decimal(0))
        if not self._near(due, evidence.amount):
            return None
        allocations = self._close(referenced, evidence.amount)
        return Decision(
            evidence.line.id,
            "matched",
            "reference",
            f"label cites {self._numbers(evidence.references)}, open for {due}, "
            f"paid {evidence.amount}",
            allocations,
            evidence.references,
        )

    def _by_counterparty(self, evidence: _Evidence) -> Decision | None:
        if evidence.references or len(evidence.partners) != 1:
            return None
        (siren,) = evidence.partners
        pool = self._open_for(evidence, siren)
        name = self._cores[siren]
        same = [i for i in pool if self._near(self.open[i.id], evidence.amount)]
        if len(same) == 1:
            return Decision(
                evidence.line.id,
                "matched",
                "counterparty_amount",
                f"{name} has one open invoice of {evidence.amount}: {same[0].number}",
                self._close(same, evidence.amount),
                (same[0].id,),
            )
        if same or len(pool) > self.rules.max_group_pool:
            return None
        groups = [
            group
            for size in range(2, self.rules.max_group + 1)
            for group in itertools.combinations(pool, size)
            if self._near(sum((self.open[i.id] for i in group), Decimal(0)), evidence.amount)
        ]
        if len(groups) != 1:
            return None
        ids = tuple(i.id for i in groups[0])
        return Decision(
            evidence.line.id,
            "matched",
            "counterparty_group",
            f"{name}: only {self._numbers(ids)} add up to {evidence.amount}",
            self._close(groups[0], evidence.amount),
            ids,
        )

    def _leftover(self, evidence: _Evidence) -> Decision:
        line_id, amount = evidence.line.id, evidence.amount
        if evidence.references:
            closed = [i for i in evidence.references if self.open[i] == 0]
            due = sum((self.open[i] for i in evidence.references), Decimal(0))
            reason = (
                f"{self._numbers(closed)} already settled"
                if closed
                else f"label cites {self._numbers(evidence.references)}, open for {due}, "
                f"but {amount} was paid"
            )
            return Decision(
                line_id, "ambiguous", "reference_mismatch", reason, (), evidence.references
            )
        if evidence.partners:
            pool = [
                i for siren in sorted(evidence.partners) for i in self._open_for(evidence, siren)
            ]
            if pool:
                names = ", ".join(self._cores[s] for s in sorted(evidence.partners))
                return Decision(
                    line_id,
                    "ambiguous",
                    "counterparty_open_invoices",
                    f"{names}: {len(pool)} open invoices, none settled by {amount} alone",
                    (),
                    tuple(i.id for i in pool),
                )
        same = [i for i in self._open_for(evidence) if self._near(self.open[i.id], amount)]
        if same:
            return Decision(
                line_id,
                "ambiguous",
                "amount_only",
                f"no reference, no known counterparty; {len(same)} open invoice(s) of {amount}",
                (),
                tuple(i.id for i in same),
            )
        return Decision(line_id, "unmatched", "no_candidate", "no open invoice fits this line")

    def run(self, lines: Iterable[BankLine]) -> tuple[Decision, ...]:
        """Decide every line. Strong evidence first, over the whole statement, oldest first."""
        evidence = [self._evidence(line) for line in sorted(lines, key=_chronological)]
        decided: dict[str, Decision] = {}
        for rule in (self._by_reference, self._by_counterparty):
            for item in evidence:
                if item.line.id not in decided and (decision := rule(item)):
                    decided[item.line.id] = decision
        for item in evidence:
            if item.line.id not in decided:
                decided[item.line.id] = self._leftover(item)
        return tuple(decided[item.line.id] for item in evidence)


def _chronological(line: BankLine) -> tuple[object, ...]:
    return (line.booking_date, line.id)


def match(
    invoices: Iterable[Invoice], lines: Iterable[BankLine], rules: Rules | None = None
) -> tuple[Decision, ...]:
    """Run the rules once over a statement."""
    return Matcher(invoices, rules).run(lines)


class GreedyMatcher(Matcher):
    """A baseline that settles every line it has a candidate for, as naive tools do.

    It is never used to write anything: it measures what the cautious rules avoid. A cited
    invoice is settled whatever the amount or its balance, and otherwise the oldest candidate
    wins. Lines still run oldest first, so monthly payments of one amount fall in order.
    """

    def _leftover(self, evidence: _Evidence) -> Decision:
        decision = super()._leftover(evidence)
        if decision.status != "ambiguous":
            return decision
        if evidence.references:
            chosen = [self.invoices[i] for i in evidence.references]
        else:
            pool = [self.invoices[i] for i in decision.candidates if self.open[i] > 0]
            same = [i for i in pool if self._near(self.open[i.id], evidence.amount)]
            chosen = (same or pool)[:1]
        if not chosen:
            return decision
        ids = tuple(i.id for i in chosen)
        return Decision(
            evidence.line.id,
            "matched",
            f"greedy_{decision.rule}",
            f"settles {self._numbers(ids)} without checking the amount or the balance",
            self._close(chosen, evidence.amount),
            ids,
        )


def greedy_match(invoices: Iterable[Invoice], lines: Iterable[BankLine]) -> tuple[Decision, ...]:
    """Run the greedy baseline once over a statement."""
    return GreedyMatcher(invoices).run(lines)
