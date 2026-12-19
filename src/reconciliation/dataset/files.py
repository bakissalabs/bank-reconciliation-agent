"""Write a dataset to disk, and read its invoices and ground truth back.

Files are byte-stable: sorted keys, fixed indentation, `\\n` line ends, no timestamps.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import xml.etree.ElementTree as ET
from dataclasses import asdict
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

from reconciliation.dataset.generator import CATEGORIES, Category, Dataset, TruthLine
from reconciliation.models import (
    Allocation,
    BankLine,
    Direction,
    Invoice,
    InvoiceLine,
    Party,
    VatBreakdown,
    money,
)

INVOICES = "invoices.json"
STATEMENT_CSV = "statement.csv"
STATEMENT_CAMT = "statement.camt053.xml"
TRUTH = "ground_truth.json"
MANIFEST = "manifest.json"
DATA_FILES = (INVOICES, STATEMENT_CSV, STATEMENT_CAMT, TRUTH)

CAMT_NS = "urn:iso:std:iso:20022:tech:xsd:camt.053.001.08"
OPENING_BALANCE = Decimal("85000.00")
CSV_HEADER = ("Reference", "Date", "Date valeur", "Libelle", "Debit", "Credit")


def plain(value: Any) -> Any:
    """Turn decimals and dates into strings, recursively, for JSON."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: plain(v) for k, v in cast(dict[str, Any], value).items()}
    if isinstance(value, list | tuple):
        return [plain(v) for v in cast(list[Any], value)]
    return value


def _json(data: Any) -> bytes:
    return (json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()


def invoices_json(dataset: Dataset) -> bytes:
    """All invoices, with seller and buyer in full, as Factur-X needs them."""
    return _json(
        {
            "version": dataset.version,
            "seed": dataset.seed,
            "invoices": [plain(asdict(invoice)) for invoice in dataset.invoices],
        }
    )


def truth_json(dataset: Dataset) -> bytes:
    """What each bank line settles."""
    return _json(
        {
            "version": dataset.version,
            "seed": dataset.seed,
            "lines": [plain(asdict(line)) for line in dataset.truth],
        }
    )


def _french_amount(amount: Decimal) -> str:
    return f"{amount:.2f}".replace(".", ",")


def statement_csv(dataset: Dataset) -> bytes:
    """A French bank export: `;` separated, dd/mm/yyyy dates, decimal commas, label only."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";", lineterminator="\n")
    writer.writerow(CSV_HEADER)
    for line in dataset.lines:
        writer.writerow(
            (
                line.id,
                f"{line.booking_date:%d/%m/%Y}",
                f"{line.value_date:%d/%m/%Y}",
                line.label,
                _french_amount(-line.amount) if line.amount < 0 else "",
                _french_amount(line.amount) if line.amount > 0 else "",
            )
        )
    return buffer.getvalue().encode()


def _sub(parent: ET.Element, tag: str, text: str | None = None, **attrib: str) -> ET.Element:
    element = ET.SubElement(parent, f"{{{CAMT_NS}}}{tag}", attrib)
    if text is not None:
        element.text = text
    return element


def _path(parent: ET.Element, tags: str, text: str) -> None:
    *heads, last = tags.split("/")
    for tag in heads:
        parent = _sub(parent, tag)
    _sub(parent, last, text)


def _balance(statement: ET.Element, code: str, amount: Decimal, day: date) -> None:
    balance = _sub(statement, "Bal")
    _path(_sub(balance, "Tp"), "CdOrPrtry/Cd", code)
    _sub(balance, "Amt", f"{abs(amount):.2f}", Ccy="EUR")
    _sub(balance, "CdtDbtInd", "CRDT" if amount >= 0 else "DBIT")
    _path(balance, "Dt/Dt", day.isoformat())


def _entry(statement: ET.Element, line: BankLine) -> None:
    credit = line.amount > 0
    indicator = "CRDT" if credit else "DBIT"
    amount = f"{abs(line.amount):.2f}"
    entry = _sub(statement, "Ntry")
    _sub(entry, "NtryRef", line.id)
    _sub(entry, "Amt", amount, Ccy="EUR")
    _sub(entry, "CdtDbtInd", indicator)
    _path(entry, "Sts/Cd", "BOOK")
    _path(entry, "BookgDt/Dt", line.booking_date.isoformat())
    _path(entry, "ValDt/Dt", line.value_date.isoformat())
    _sub(entry, "AcctSvcrRef", line.id)
    card = line.label.startswith("CB ")
    family = "CCRD" if card else ("RCDT" if credit else "ICDT")
    sub_family = "POSD" if card else "ESCT"
    domain = _sub(_sub(entry, "BkTxCd"), "Domn")
    _sub(domain, "Cd", "PMNT")
    _fmly = _sub(domain, "Fmly")
    _sub(_fmly, "Cd", family)
    _sub(_fmly, "SubFmlyCd", sub_family)
    details = _sub(_sub(entry, "NtryDtls"), "TxDtls")
    refs = _sub(details, "Refs")
    _sub(refs, "EndToEndId", line.end_to_end_id or "NOTPROVIDED")
    _sub(details, "Amt", amount, Ccy="EUR")
    _sub(details, "CdtDbtInd", indicator)
    if line.counterparty:
        role = "Dbtr" if credit else "Cdtr"
        _path(_sub(details, "RltdPties"), f"{role}/Pty/Nm", line.counterparty)
    if line.remittance:
        _sub(_sub(details, "RmtInf"), "Ustrd", line.remittance)
    _sub(entry, "AddtlNtryInf", line.label)


def statement_camt(dataset: Dataset) -> bytes:
    """The same statement as an ISO 20022 camt.053.001.08 message, with structured parties."""
    ET.register_namespace("", CAMT_NS)
    created = datetime(2026, 12, 1, 6, 0).isoformat()  # noqa: DTZ001 - ISODateTime, local time
    document = ET.Element(f"{{{CAMT_NS}}}Document")
    report = _sub(document, "BkToCstmrStmt")
    header = _sub(report, "GrpHdr")
    _sub(header, "MsgId", f"STMT-{dataset.seed}-202611")
    _sub(header, "CreDtTm", created)
    statement = _sub(report, "Stmt")
    _sub(statement, "Id", "202611-001")
    _sub(statement, "ElctrncSeqNb", "11")
    _sub(statement, "CreDtTm", created)
    period = _sub(statement, "FrToDt")
    start = min(line.booking_date for line in dataset.lines)
    end = max(line.booking_date for line in dataset.lines)
    _sub(period, "FrDtTm", f"{start.isoformat()}T00:00:00")
    _sub(period, "ToDtTm", f"{end.isoformat()}T23:59:59")
    account = _sub(statement, "Acct")
    _path(account, "Id/IBAN", dataset.holder.iban)
    _sub(account, "Ccy", "EUR")
    _sub(_sub(account, "Ownr"), "Nm", dataset.holder.name)
    _path(account, "Svcr/FinInstnId/BICFI", dataset.holder_bic)
    closing = OPENING_BALANCE + sum((line.amount for line in dataset.lines), Decimal(0))
    _balance(statement, "OPBD", OPENING_BALANCE, start)
    _balance(statement, "CLBD", closing, end)
    for line in dataset.lines:
        _entry(statement, line)
    ET.indent(document, space="  ")
    return ET.tostring(document, encoding="UTF-8", xml_declaration=True) + b"\n"


def render(dataset: Dataset) -> dict[str, bytes]:
    """Every published file by name, manifest included."""
    files = {
        INVOICES: invoices_json(dataset),
        STATEMENT_CSV: statement_csv(dataset),
        STATEMENT_CAMT: statement_camt(dataset),
        TRUTH: truth_json(dataset),
    }
    files[MANIFEST] = _json(
        {
            "generator": "bank-reconciliation-agent",
            "version": dataset.version,
            "seed": dataset.seed,
            "invoices": len(dataset.invoices),
            "statement_lines": len(dataset.lines),
            "sha256": {name: hashlib.sha256(data).hexdigest() for name, data in files.items()},
        }
    )
    return files


def digest(files: dict[str, bytes]) -> str:
    """One hash for a whole dataset: the hash of its manifest."""
    return hashlib.sha256(files[MANIFEST]).hexdigest()


def write(dataset: Dataset, directory: Path) -> dict[str, bytes]:
    """Write every file of the dataset into `directory`."""
    directory.mkdir(parents=True, exist_ok=True)
    files = render(dataset)
    for name, data in files.items():
        (directory / name).write_bytes(data)
    return files


# Reading ------------------------------------------------------------------------------------


def _party(data: dict[str, str]) -> Party:
    return Party(**data)


def invoice_from_dict(data: dict[str, Any]) -> Invoice:
    """Rebuild an invoice from its JSON form."""
    return Invoice(
        id=data["id"],
        number=data["number"],
        direction=cast(Direction, data["direction"]),
        issue_date=date.fromisoformat(data["issue_date"]),
        due_date=date.fromisoformat(data["due_date"]),
        seller=_party(data["seller"]),
        buyer=_party(data["buyer"]),
        lines=tuple(
            InvoiceLine(
                number=line["number"],
                description=line["description"],
                quantity=Decimal(line["quantity"]),
                unit_code=line["unit_code"],
                unit_price=Decimal(line["unit_price"]),
                vat_rate=Decimal(line["vat_rate"]),
                net_amount=Decimal(line["net_amount"]),
            )
            for line in data["lines"]
        ),
        vat=tuple(
            VatBreakdown(Decimal(v["rate"]), Decimal(v["taxable_amount"]), Decimal(v["tax_amount"]))
            for v in data["vat"]
        ),
        total_net=Decimal(data["total_net"]),
        total_vat=Decimal(data["total_vat"]),
        total_gross=Decimal(data["total_gross"]),
        payment_terms=data["payment_terms"],
        currency=data["currency"],
    )


def load_invoices(path: Path) -> tuple[Invoice, ...]:
    """Read `invoices.json`."""
    data = json.loads(path.read_text(encoding="utf-8"))
    return tuple(invoice_from_dict(item) for item in data["invoices"])


def load_truth(path: Path) -> tuple[TruthLine, ...]:
    """Read `ground_truth.json`."""
    data = json.loads(path.read_text(encoding="utf-8"))
    lines: list[TruthLine] = []
    for item in data["lines"]:
        if item["category"] not in CATEGORIES:
            raise ValueError(f"unknown category {item['category']!r}")
        lines.append(
            TruthLine(
                line_id=item["line_id"],
                category=cast(Category, item["category"]),
                allocations=tuple(
                    Allocation(a["invoice_id"], money(a["amount"])) for a in item["allocations"]
                ),
                note=item["note"],
            )
        )
    return tuple(lines)


PUBLISHED: dict[str, str] = {
    "1.0.0": "426f495c10fbc086262eae837835cf4222954ab5bac219fa9f0f4c9c4ba4ad68",
}
"""Digest of the dataset each released generator version gives with the default seed."""
