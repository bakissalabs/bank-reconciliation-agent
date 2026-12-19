from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from reconciliation import cli
from reconciliation.dataset import files
from reconciliation.dataset.generator import (
    CATEGORIES,
    DEFAULT_SEED,
    GENERATOR_VERSION,
    Dataset,
    generate,
)
from reconciliation.dataset.identifiers import iban_valid, luhn_valid, vat_id
from reconciliation.models import money
from reconciliation.statements import read_camt, read_csv, read_statement

DATA = Path(__file__).resolve().parent.parent / "data" / "synthetic"


def test_same_seed_same_bytes(dataset: Dataset) -> None:
    assert files.render(generate()) == files.render(dataset)


def test_other_seed_other_dataset(dataset: Dataset) -> None:
    other = generate(DEFAULT_SEED + 1)
    assert files.digest(files.render(other)) != files.digest(files.render(dataset))
    assert len(other.lines) == 200


def test_committed_dataset_is_the_published_version() -> None:
    assert files.digest(files.render(generate())) == files.PUBLISHED[GENERATOR_VERSION]
    assert cli.main(["verify", "--dir", str(DATA)]) == 0


def test_verify_catches_a_stale_file(tmp_path: Path) -> None:
    files.write(generate(), tmp_path)
    (tmp_path / files.STATEMENT_CSV).write_text("tampered\n")
    assert cli.main(["verify", "--dir", str(tmp_path)]) == 1


def test_sizes_and_categories(dataset: Dataset) -> None:
    assert 60 <= len(dataset.invoices) <= 100
    assert len(dataset.lines) == 200
    assert {t.category for t in dataset.truth} == set(CATEGORIES)
    assert len({line.id for line in dataset.lines}) == 200


def test_invoice_totals_add_up(dataset: Dataset) -> None:
    for invoice in dataset.invoices:
        assert sum(line.net_amount for line in invoice.lines) == invoice.total_net
        for line in invoice.lines:
            assert line.net_amount == money(line.quantity * line.unit_price)
        assert sum(v.taxable_amount for v in invoice.vat) == invoice.total_net
        for v in invoice.vat:
            assert v.tax_amount == money(v.taxable_amount * v.rate / 100)
        assert invoice.total_vat == sum(v.tax_amount for v in invoice.vat)
        assert invoice.total_gross == invoice.total_net + invoice.total_vat
        assert invoice.due_date > invoice.issue_date


def test_parties_have_valid_identifiers(dataset: Dataset) -> None:
    holder = dataset.holder
    for invoice in dataset.invoices:
        assert holder in {invoice.seller, invoice.buyer}
        for party in (invoice.seller, invoice.buyer):
            assert luhn_valid(party.siren)
            assert party.vat_id == vat_id(party.siren)
            assert iban_valid(party.iban)


def test_invoice_numbers_are_unique_per_seller(dataset: Dataset) -> None:
    keys = Counter((i.seller.siren, i.number) for i in dataset.invoices)
    assert max(keys.values()) == 1


def test_truth_is_consistent_with_the_statement(dataset: Dataset) -> None:
    by_id = {i.id: i for i in dataset.invoices}
    paid: defaultdict[str, Decimal] = defaultdict(Decimal)
    for line, truth in zip(dataset.lines, dataset.truth, strict=True):
        assert line.id == truth.line_id
        if not truth.allocations:
            continue
        assert sum(a.amount for a in truth.allocations) == abs(line.amount)
        for allocation in truth.allocations:
            invoice = by_id[allocation.invoice_id]
            assert invoice.direction == line.direction
            assert invoice.issue_date <= line.booking_date
            paid[invoice.id] += allocation.amount
    # A customer who rounds to the euro may pay up to 0.99 more than the invoice.
    for invoice_id, amount in paid.items():
        assert amount < by_id[invoice_id].total_gross + 1


def test_camt_reads_back_through_pycamt(dataset: Dataset) -> None:
    assert read_camt(DATA / files.STATEMENT_CAMT) == dataset.lines


def test_csv_reads_back_with_its_label_only(dataset: Dataset) -> None:
    lines = read_csv(DATA / files.STATEMENT_CSV)
    assert [(b.id, b.booking_date, b.value_date, b.amount, b.label) for b in lines] == [
        (b.id, b.booking_date, b.value_date, b.amount, b.label) for b in dataset.lines
    ]
    assert all(b.counterparty is None and b.remittance is None for b in lines)


def test_invoices_and_truth_read_back(dataset: Dataset) -> None:
    assert files.load_invoices(DATA / files.INVOICES) == dataset.invoices
    assert files.load_truth(DATA / files.TRUTH) == dataset.truth


def test_duplicates_come_after_the_payment_they_repeat() -> None:
    for seed in range(DEFAULT_SEED, DEFAULT_SEED + 20):
        data = generate(seed)
        paid_on = {
            line.remittance: line.booking_date
            for line, truth in zip(data.lines, data.truth, strict=True)
            if truth.category == "exact_reference"
        }
        for line, truth in zip(data.lines, data.truth, strict=True):
            if truth.category == "duplicate":
                assert line.booking_date > paid_on[line.remittance]


CAMT_BATCH = b"""<?xml version="1.0" encoding="UTF-8"?>
<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.08"><BkToCstmrStmt>
<GrpHdr><MsgId>M</MsgId><CreDtTm>2026-12-01T06:00:00</CreDtTm></GrpHdr>
<Stmt><Id>S</Id><Acct><Id><IBAN>FR7630006000011234567890189</IBAN></Id></Acct>
<Ntry><Amt Ccy="EUR">30.00</Amt><CdtDbtInd>CRDT</CdtDbtInd><Sts><Cd>BOOK</Cd></Sts>
<BookgDt><Dt>2026-10-01</Dt></BookgDt><AcctSvcrRef>B1</AcctSvcrRef>
<NtryDtls>
<TxDtls><Amt Ccy="EUR">10.00</Amt><CdtDbtInd>CRDT</CdtDbtInd></TxDtls>
<TxDtls><Amt Ccy="EUR">20.00</Amt><CdtDbtInd>CRDT</CdtDbtInd></TxDtls>
</NtryDtls></Ntry>
</Stmt></BkToCstmrStmt></Document>
"""


def test_camt_batch_entry_without_value_date_or_label(tmp_path: Path) -> None:
    path = tmp_path / "batch.xml"
    path.write_bytes(CAMT_BATCH)
    lines = read_camt(path)
    assert [(b.id, b.amount, b.value_date, b.label) for b in lines] == [
        ("B1", Decimal("10.00"), date(2026, 10, 1), ""),
        ("B1-2", Decimal("20.00"), date(2026, 10, 1), ""),
    ]


@pytest.mark.parametrize("indicator", ["XXXX", ""])
def test_camt_rejects_an_unknown_credit_debit_indicator(tmp_path: Path, indicator: str) -> None:
    path = tmp_path / "bad.xml"
    bad = CAMT_BATCH.replace(b"<CdtDbtInd>CRDT</CdtDbtInd><Sts>", b"<Sts>")
    bad = bad.replace(
        b"<CdtDbtInd>CRDT</CdtDbtInd>", f"<CdtDbtInd>{indicator}</CdtDbtInd>".encode()
    )
    path.write_bytes(bad)
    with pytest.raises(ValueError, match="credit/debit indicator"):
        read_camt(path)


def test_read_statement_picks_the_reader_from_the_suffix(dataset: Dataset) -> None:
    assert read_statement(DATA / files.STATEMENT_CAMT) == dataset.lines
    assert [b.id for b in read_statement(DATA / files.STATEMENT_CSV)] == [
        b.id for b in dataset.lines
    ]
