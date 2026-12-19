"""Read bank statements into `BankLine`s: French CSV exports and camt.053 (through pycamt)."""

from __future__ import annotations

import csv
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import cast

from pycamt.parser import Camt053Parser  # pyright: ignore[reportMissingTypeStubs]

from reconciliation.models import BankLine, money


def _french_date(text: str) -> date:
    return datetime.strptime(text, "%d/%m/%Y").date()  # noqa: DTZ007 - a calendar date


def _french_amount(text: str) -> Decimal:
    return money(text.replace(" ", "").replace("\N{NO-BREAK SPACE}", "").replace(",", "."))


def read_csv(path: Path) -> tuple[BankLine, ...]:
    """Read a `;` separated export. It has a label only: no counterparty, no remittance field."""
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle, delimiter=";"))
    lines: list[BankLine] = []
    for row in rows:
        debit, credit = row["Debit"].strip(), row["Credit"].strip()
        if bool(debit) == bool(credit):
            raise ValueError(f"line {row['Reference']}: exactly one of debit and credit is set")
        amount = _french_amount(credit) if credit else -_french_amount(debit)
        lines.append(
            BankLine(
                id=row["Reference"],
                booking_date=_french_date(row["Date"]),
                value_date=_french_date(row["Date valeur"]),
                amount=amount,
                label=row["Libelle"],
            )
        )
    return tuple(lines)


def read_camt(path: Path) -> tuple[BankLine, ...]:
    """Read a camt.053 statement: one line per transaction detail."""
    parser = Camt053Parser.from_file(path)
    transactions = cast(list[dict[str, str | None]], parser.get_transactions())
    lines: list[BankLine] = []
    seen: dict[str, int] = {}
    for tx in transactions:
        if tx.get("Status") not in {None, "BOOK"}:
            continue
        indicator = tx.get("CreditDebitIndicator")
        if indicator not in {"CRDT", "DBIT"}:
            raise ValueError(f"camt.053 entry with credit/debit indicator {indicator!r}")
        credit = indicator == "CRDT"
        amount = money(_required(tx, "Amount"))
        # pycamt keeps absent optional entry fields as None; ValDt is optional.
        booked = date.fromisoformat(_required(tx, "BookingDate")[:10])
        valued = tx.get("ValueDate")
        entry_id = _required(tx, "TransactionID")
        # A batch entry has one detail per transfer: they share the entry reference.
        seen[entry_id] = seen.get(entry_id, 0) + 1
        line_id = entry_id if seen[entry_id] == 1 else f"{entry_id}-{seen[entry_id]}"
        lines.append(
            BankLine(
                id=line_id,
                booking_date=booked,
                value_date=date.fromisoformat(valued[:10]) if valued else booked,
                amount=amount if credit else -amount,
                label=tx.get("AdditionalEntryInformation") or "",
                counterparty=tx.get("DebtorName") if credit else tx.get("CreditorName"),
                remittance=tx.get("RemittanceInformationFull"),
                end_to_end_id=_provided(tx.get("EndToEndId")),
            )
        )
    return tuple(lines)


def _required(tx: dict[str, str | None], key: str) -> str:
    value = tx.get(key)
    if not value:
        raise ValueError(f"camt.053 entry without {key}")
    return value


def _provided(value: str | None) -> str | None:
    return None if value in {None, "NOTPROVIDED"} else value


def read_statement(path: Path) -> tuple[BankLine, ...]:
    """Pick the reader from the file name."""
    return read_camt(path) if path.suffix == ".xml" else read_csv(path)
