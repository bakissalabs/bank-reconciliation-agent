"""Domain types shared by the generator, the parsers and the matcher."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

type Direction = Literal["in", "out"]
"""`in`: a customer pays one of our sales invoices. `out`: we pay a supplier invoice."""

CENT = Decimal("0.01")

SETTLEMENT_GAP = Decimal("1.00")
"""Most a payment may exceed what it settles: a customer rounding up leaves a gap that is
booked apart, never on the invoice."""


def money(value: Decimal | int | str) -> Decimal:
    """Round to the cent, half up, as French invoices do."""
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True, slots=True)
class Party:
    """A company on an invoice or a statement."""

    name: str
    siren: str
    vat_id: str
    street: str
    postcode: str
    city: str
    iban: str
    country: str = "FR"


@dataclass(frozen=True, slots=True)
class InvoiceLine:
    """One billed item. `net_amount` is quantity times unit price, rounded to the cent."""

    number: int
    description: str
    quantity: Decimal
    unit_code: str
    unit_price: Decimal
    vat_rate: Decimal
    net_amount: Decimal


@dataclass(frozen=True, slots=True)
class VatBreakdown:
    """VAT per rate, computed on the rate's taxable base (EN 16931 BG-23)."""

    rate: Decimal
    taxable_amount: Decimal
    tax_amount: Decimal


@dataclass(frozen=True, slots=True)
class Invoice:
    """A commercial invoice (type 380) in euros."""

    id: str
    number: str
    direction: Direction
    issue_date: date
    due_date: date
    seller: Party
    buyer: Party
    lines: tuple[InvoiceLine, ...]
    vat: tuple[VatBreakdown, ...]
    total_net: Decimal
    total_vat: Decimal
    total_gross: Decimal
    payment_terms: str
    currency: str = "EUR"

    @property
    def partner(self) -> Party:
        """The other side: the buyer of a sales invoice, the seller of a purchase."""
        return self.buyer if self.direction == "in" else self.seller


@dataclass(frozen=True, slots=True)
class BankLine:
    """One booked statement entry. `amount` is signed: positive for a credit."""

    id: str
    booking_date: date
    value_date: date
    amount: Decimal
    label: str
    counterparty: str | None = None
    remittance: str | None = None
    end_to_end_id: str | None = None

    @property
    def direction(self) -> Direction:
        """Credits pay sales invoices, debits pay purchases."""
        return "in" if self.amount > 0 else "out"


@dataclass(frozen=True, slots=True)
class Allocation:
    """The part of a bank line that settles one invoice."""

    invoice_id: str
    amount: Decimal
