from datetime import date
from decimal import Decimal

import pytest

from reconciliation.dataset.generator import Dataset
from reconciliation.evaluation import outcome
from reconciliation.matching import Decision, Matcher, Rules, company_core, match
from reconciliation.models import BankLine, Invoice, Party

HOLDER = Party("Holder SAS", "000000000", "FR12000000000", "1 rue A", "75011", "Paris", "FR00")


def party(name: str, siren: str) -> Party:
    return Party(name, siren, "", "", "", "", "")


ACME = party("Atelier Corvelle SARL", "111111111")
OTHER = party("Maison Brisacq SAS", "222222222")


def invoice(
    invoice_id: str,
    number: str,
    gross: str,
    partner: Party = ACME,
    issued: date = date(2026, 9, 1),
    direction: str = "in",
) -> Invoice:
    seller, buyer = (HOLDER, partner) if direction == "in" else (partner, HOLDER)
    return Invoice(
        id=invoice_id,
        number=number,
        direction="in" if direction == "in" else "out",
        issue_date=issued,
        due_date=issued,
        seller=seller,
        buyer=buyer,
        lines=(),
        vat=(),
        total_net=Decimal(gross),
        total_vat=Decimal(0),
        total_gross=Decimal(gross),
        payment_terms="",
    )


def line(
    line_id: str,
    amount: str,
    label: str = "",
    counterparty: str | None = None,
    remittance: str | None = None,
    booked: date = date(2026, 10, 1),
) -> BankLine:
    return BankLine(line_id, booked, booked, Decimal(amount), label, counterparty, remittance)


def one(invoices: list[Invoice], bank_line: BankLine) -> Decision:
    (decision,) = match(invoices, [bank_line])
    return decision


@pytest.mark.parametrize(
    "text",
    [
        "FA-2026-0012",
        "FA20260012",
        "fa 2026 0012",
        "FA-2026-12",
        "FACT FA2026-0012",
        "x/FA-2026-0012/",
    ],
)
def test_reference_in_its_usual_spellings(text: str) -> None:
    invoices = [invoice("A", "FA-2026-0012", "120.00"), invoice("B", "FA-2026-0120", "120.00")]
    decision = one(invoices, line("L", "120.00", remittance=text))
    assert (decision.status, decision.rule) == ("matched", "reference")
    assert [a.invoice_id for a in decision.allocations] == ["A"]


def test_reference_does_not_match_a_longer_number() -> None:
    decision = one([invoice("A", "FA-2026-0012", "50.00")], line("L", "50.00", "FA202600123"))
    assert decision.status != "matched"


def test_rounding_within_tolerance_only() -> None:
    invoices = [invoice("A", "FA-1", "100.00")]
    near = one(invoices, line("L", "99.96", remittance="FA-1"))
    assert near.status == "matched"
    assert near.allocations[0].amount == Decimal("99.96")
    assert one(invoices, line("L", "99.90", remittance="FA-1")).status == "ambiguous"
    strict = Matcher(invoices, Rules(tolerance=Decimal(0))).run([line("L", "99.96", "FA-1")])
    assert strict[0].status == "ambiguous"


def test_direction_must_agree() -> None:
    invoices = [invoice("A", "FA-1", "80.00")]
    assert one(invoices, line("L", "-80.00", remittance="FA-1")).status == "unmatched"


def test_grouped_payment_with_references() -> None:
    invoices = [invoice("A", "FA-1", "100.00"), invoice("B", "FA-2", "50.00")]
    decision = one(invoices, line("L", "150.00", remittance="FA-1 + FA-2"))
    assert decision.status == "matched"
    assert {a.invoice_id: a.amount for a in decision.allocations} == {
        "A": Decimal("100.00"),
        "B": Decimal("50.00"),
    }


def test_second_payment_of_a_settled_invoice_goes_to_review() -> None:
    invoices = [invoice("A", "FA-1", "100.00")]
    first = line("L1", "100.00", remittance="FA-1", booked=date(2026, 10, 1))
    again = line("L2", "100.00", remittance="FA-1", booked=date(2026, 10, 5))
    decisions = match(invoices, [again, first])
    assert [(d.line_id, d.status) for d in decisions] == [("L1", "matched"), ("L2", "ambiguous")]
    assert "already settled" in decisions[1].reason


def test_partial_payment_goes_to_review_with_its_invoice() -> None:
    decision = one([invoice("A", "FA-1", "100.00")], line("L", "40.00", remittance="FA-1"))
    assert (decision.status, decision.candidates) == ("ambiguous", ("A",))


def test_counterparty_and_amount() -> None:
    invoices = [invoice("A", "FA-1", "100.00"), invoice("B", "FA-2", "100.00", OTHER)]
    decision = one(invoices, line("L", "100.00", counterparty="ATELIER CORVELLE"))
    assert (decision.status, decision.rule) == ("matched", "counterparty_amount")
    assert decision.allocations[0].invoice_id == "A"


def test_counterparty_with_two_equal_invoices_is_ambiguous() -> None:
    invoices = [invoice("A", "FA-1", "100.00"), invoice("B", "FA-2", "100.00")]
    decision = one(invoices, line("L", "100.00", counterparty="Atelier Corvelle SARL"))
    assert (decision.status, set(decision.candidates)) == ("ambiguous", {"A", "B"})


def test_counterparty_group_needs_a_unique_subset() -> None:
    invoices = [
        invoice("A", "FA-1", "100.00"),
        invoice("B", "FA-2", "50.00"),
        invoice("C", "FA-3", "70.00"),
    ]
    unique = one(invoices, line("L", "170.00", counterparty="ATELIER CORVELLE"))
    assert (unique.rule, {a.invoice_id for a in unique.allocations}) == (
        "counterparty_group",
        {"A", "C"},
    )
    invoices.append(invoice("D", "FA-4", "120.00"))  # 50 + 120 also makes 170
    assert one(invoices, line("L", "170.00", counterparty="ATELIER CORVELLE")).status == (
        "ambiguous"
    )


def test_invoice_issued_after_the_payment_is_ignored() -> None:
    later = invoice("A", "FA-1", "100.00", issued=date(2026, 10, 2))
    decision = one([later], line("L", "100.00", counterparty="ATELIER CORVELLE"))
    assert decision.status == "unmatched"


def test_amount_alone_never_matches() -> None:
    decision = one([invoice("A", "FA-1", "100.00")], line("L", "100.00", "VIR SEPA RECU"))
    assert (decision.status, decision.rule, decision.candidates) == (
        "ambiguous",
        "amount_only",
        ("A",),
    )


def test_company_core_drops_the_legal_form() -> None:
    assert company_core(party("Ateliers Gervalon SAS", "1")) == "ATELIERS GERVALON"


def test_no_wrong_match_on_the_dataset(dataset: Dataset) -> None:
    decisions = match(dataset.invoices, dataset.lines)
    results = [outcome(d, t) for d, t in zip(decisions, dataset.truth, strict=True)]
    assert "wrong" not in results
    assert results.count("correct") >= 60


def test_invoice_number_without_letters_or_digits_is_never_cited() -> None:
    invoices = [invoice("A", "--", "10.00"), invoice("B", "FA-1", "100.00")]
    decision = one(invoices, line("L", "100.00", remittance="FA-1"))
    assert (decision.status, decision.candidates) == ("matched", ("B",))


def test_group_search_skips_a_counterparty_with_too_many_open_invoices() -> None:
    invoices = [invoice(f"I{n}", f"FA-{n}", f"{n}.00") for n in range(1, 8)]
    target = line("L", "3.00", counterparty="ATELIER CORVELLE")  # I1 + I2 is the only pair
    # 3.00 also matches I3 alone, so drop I3 to force the group search.
    invoices = [i for i in invoices if i.id != "I3"]
    assert one(invoices, target).rule == "counterparty_group"
    capped = Matcher(invoices, Rules(max_group_pool=5)).run([target])
    assert (capped[0].status, capped[0].rule) == ("ambiguous", "counterparty_open_invoices")
