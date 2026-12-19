"""Seeded generator of French invoices, one bank statement and the ground truth that links them.

The same seed and generator version always give the same dataset, byte for byte. Hard cases are
made on purpose (partial, grouped and duplicate payments, poor labels, rounding, bank fees),
because synthetic labels are cleaner than real ones.
"""

from __future__ import annotations

import random
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal

from reconciliation.dataset.identifiers import random_iban, random_siren, vat_id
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

GENERATOR_VERSION = "1.0.0"
"""Bump on any change to the output. Downstream projects pin this version."""

DEFAULT_SEED = 4242

PAYMENT_TERMS = "Paiement à 30 jours par virement. Pas d'escompte pour paiement anticipé."

PERIOD_START = date(2026, 9, 1)
PERIOD_END = date(2026, 11, 30)
STATEMENT_LINES = 200

type Category = Literal[
    "exact_reference",
    "reference_variant",
    "name_only",
    "poor_label",
    "rounding",
    "bank_fee",
    "partial",
    "grouped_reference",
    "grouped_name",
    "recurring",
    "duplicate",
    "no_invoice",
]

CATEGORIES: tuple[Category, ...] = (
    "exact_reference",
    "reference_variant",
    "name_only",
    "poor_label",
    "rounding",
    "bank_fee",
    "partial",
    "grouped_reference",
    "grouped_name",
    "recurring",
    "duplicate",
    "no_invoice",
)


@dataclass(frozen=True, slots=True)
class TruthLine:
    """What a bank line really settles. No allocation: it settles no invoice of the set."""

    line_id: str
    category: Category
    allocations: tuple[Allocation, ...]
    note: str = ""


@dataclass(frozen=True, slots=True)
class Dataset:
    """Invoices, the statement of the account holder and the ground truth."""

    version: str
    seed: int
    holder: Party
    holder_bic: str
    invoices: tuple[Invoice, ...]
    lines: tuple[BankLine, ...]
    truth: tuple[TruthLine, ...]


# Fictional words only: no real brand or company is meant.
NAME_HEADS = (
    "Atelier", "Cabinet", "Maison", "Comptoir", "Bureau", "Agence", "Studio", "Groupe",
    "Ateliers", "Compagnie", "Laboratoire", "Fabrique",
)  # fmt: skip
NAME_CORES = (
    "Valbrune", "Corvelle", "Mirandol", "Ostrevan", "Calimbre", "Fendrel", "Brisacq", "Lorvane",
    "Sauvelin", "Termanon", "Quillery", "Vaudrenne", "Pellerac", "Morlaive", "Escalin", "Gravonne",
    "Hautrive", "Jarlemont", "Kervagan", "Lussigny", "Merandel", "Nivolet", "Orbessan", "Pradeval",
    "Roquelin", "Sablonne", "Tauriac", "Verdalis", "Aubrelin", "Bellerive", "Castelmor",
    "Durandeau",
    "Ferrandiere", "Gervalon", "Isarde", "Montclarin",
)  # fmt: skip
LEGAL_FORMS = ("SAS", "SARL", "SA", "EURL", "SASU")
STREET_KINDS = ("rue", "avenue", "boulevard", "allée", "impasse", "place")
STREET_NAMES = (
    "des Tanneurs", "du Moulin", "de la Gare", "Victor Hugo", "des Lilas", "du Port",
    "Jean Jaurès", "des Écoles", "de la République", "du Marché", "des Peupliers", "Pasteur",
)  # fmt: skip
CITIES = (
    ("75011", "Paris"), ("69003", "Lyon"), ("33000", "Bordeaux"), ("31000", "Toulouse"),
    ("44000", "Nantes"), ("59000", "Lille"), ("13002", "Marseille"), ("67000", "Strasbourg"),
    ("35000", "Rennes"), ("34000", "Montpellier"), ("21000", "Dijon"), ("37000", "Tours"),
)  # fmt: skip
FIRST_NAMES = ("Camille", "Hugo", "Léa", "Malik", "Inès", "Thomas", "Nora", "Julien")
LAST_NAMES = ("Garnier", "Benali", "Roussel", "Nguyen", "Perrin", "Lemoine", "Diallo", "Moreau")

# (description, unit code, unit price range in euros, VAT rate)
SALES_CATALOGUE = (
    ("Journée de conseil", "DAY", (450, 1200), "20"),
    ("Développement logiciel", "DAY", (400, 900), "20"),
    ("Maquettes d'interface", "C62", (300, 2500), "20"),
    ("Audit de sécurité", "C62", (1500, 6000), "20"),
    ("Maintenance mensuelle", "MON", (150, 900), "20"),
    ("Formation intra-entreprise", "DAY", (800, 1800), "20"),
    ("Hébergement applicatif", "MON", (40, 400), "20"),
    ("Déjeuner de travail", "C62", (15, 45), "10"),
)  # fmt: skip
PURCHASE_CATALOGUE = (
    ("Fournitures de bureau", "C62", (3, 60), "20"),
    ("Licence logicielle annuelle", "C62", (90, 1500), "20"),
    ("Location de matériel", "MON", (60, 600), "20"),
    ("Prestation de nettoyage", "MON", (180, 700), "20"),
    ("Ouvrages techniques", "C62", (25, 80), "5.5"),
    ("Traiteur pour séminaire", "C62", (12, 40), "10"),
    ("Transport de marchandises", "C62", (80, 900), "20"),
)  # fmt: skip
SUPPLIER_NUMBERING = ("F{y}-{n:03d}", "INV-{n:05d}", "{y}/{n:04d}", "FC{n:06d}", "{y}{n:05d}")

# How many invoices each kind of payment consumes. Grouped payments list one size per bank line.
PLAN_SINGLE: tuple[tuple[Category, int], ...] = (
    ("exact_reference", 36),
    ("reference_variant", 8),
    ("name_only", 8),
    ("poor_label", 6),
    ("rounding", 6),
    ("bank_fee", 3),
)
PARTIAL_INSTALMENTS = (2, 2, 2, 3, 3, 2)
GROUPED_REFERENCE_SIZES = (2, 3, 2, 3)
GROUPED_NAME_SIZES = (2, 3, 2)
RECURRING_MONTHS = 3
DUPLICATES = 4
UNPAID = 6


@dataclass(slots=True)
class _Draft:
    """A statement line before it gets its final id."""

    booking: date
    amount: Decimal
    label: str
    counterparty: str | None
    remittance: str | None
    category: Category
    allocations: tuple[tuple[int, Decimal], ...]  # (draft invoice index, amount)
    value_delay: int = 0
    note: str = ""
    order: int = 0


@dataclass(slots=True)
class _InvoiceDraft:
    direction: Direction
    partner: Party
    issue: date
    lines: tuple[InvoiceLine, ...]
    number: str = ""
    totals: tuple[Decimal, Decimal, Decimal] = (Decimal(0), Decimal(0), Decimal(0))
    vat: tuple[VatBreakdown, ...] = field(default_factory=tuple[VatBreakdown, ...])


class _Builder:
    def __init__(self, seed: int) -> None:
        self.rng = random.Random(seed)
        self.seed = seed
        self.cores = list(NAME_CORES)
        self.rng.shuffle(self.cores)
        self.holder = self._party()
        self.customers = [self._party() for _ in range(18)]
        self.suppliers = [self._party() for _ in range(10)]
        self.supplier_format = {
            s.siren: (self.rng.choice(SUPPLIER_NUMBERING), self.rng.randrange(20, 900))
            for s in self.suppliers
        }
        self.invoices: list[_InvoiceDraft] = []
        self.drafts: list[_Draft] = []

    # Parties and invoices -------------------------------------------------------------------

    def _party(self) -> Party:
        core = self.cores.pop()
        postcode, city = self.rng.choice(CITIES)
        siren = random_siren(self.rng)
        return Party(
            name=f"{self.rng.choice(NAME_HEADS)} {core} {self.rng.choice(LEGAL_FORMS)}",
            siren=siren,
            vat_id=vat_id(siren),
            street=f"{self.rng.randrange(1, 140)} {self.rng.choice(STREET_KINDS)} "
            f"{self.rng.choice(STREET_NAMES)}",
            postcode=postcode,
            city=city,
            iban=random_iban(self.rng),
        )

    def _lines(self, direction: Direction) -> tuple[InvoiceLine, ...]:
        catalogue = SALES_CATALOGUE if direction == "in" else PURCHASE_CATALOGUE
        items = self.rng.sample(catalogue, self.rng.randint(1, 4))
        lines: list[InvoiceLine] = []
        for number, (description, unit, (low, high), rate) in enumerate(items, start=1):
            most = {"DAY": 8, "MON": 3}.get(unit, 1 if high >= 1000 else 12)
            quantity = Decimal(self.rng.randint(1, most))
            unit_price = money(Decimal(self.rng.randint(low * 100, high * 100)) / 100)
            lines.append(
                InvoiceLine(
                    number=number,
                    description=description,
                    quantity=quantity,
                    unit_code=unit,
                    unit_price=unit_price,
                    vat_rate=Decimal(rate),
                    net_amount=money(quantity * unit_price),
                )
            )
        return tuple(lines)

    def _invoice(
        self,
        direction: Direction,
        issue: date,
        partner: Party | None = None,
        lines: tuple[InvoiceLine, ...] | None = None,
    ) -> int:
        if partner is None:
            partner = self.rng.choice(self.customers if direction == "in" else self.suppliers)
        self.invoices.append(
            _InvoiceDraft(direction, partner, issue, lines or self._lines(direction))
        )
        return len(self.invoices) - 1

    def _gross(self, index: int) -> Decimal:
        lines = self.invoices[index].lines
        by_rate: dict[Decimal, Decimal] = defaultdict(Decimal)
        for line in lines:
            by_rate[line.vat_rate] += line.net_amount
        net = sum((line.net_amount for line in lines), Decimal(0))
        tax = sum((money(base * rate / 100) for rate, base in by_rate.items()), Decimal(0))
        return net + tax

    # Dates ----------------------------------------------------------------------------------

    def _business_day(self, start: date, end: date) -> date:
        days = [start + timedelta(d) for d in range((end - start).days + 1)]
        return self.rng.choice([d for d in days if d.weekday() < 5])

    def _direction(self, p_in: float = 0.68) -> Direction:
        return "in" if self.rng.random() < p_in else "out"

    # Labels ---------------------------------------------------------------------------------

    def _payment_name(self, party: Party) -> str:
        """How a bank shows a company name: often upper case, sometimes without its legal form."""
        name = party.name
        if self.rng.random() < 0.5:
            name = name.rsplit(" ", 1)[0]
        return name.upper() if self.rng.random() < 0.7 else name

    def _reference_variant(self, number: str) -> str:
        style = self.rng.randrange(4)
        if style == 0:
            return "".join(c for c in number if c.isalnum())
        if style == 1:
            return number.replace("-", " ").replace("/", " ").lower()
        if style == 2:
            parts = number.split("-")
            unpadded = "-".join(p.lstrip("0") or "0" if p.isdigit() else p for p in parts)
            if unpadded != number:
                return unpadded
        return f"FACT {number.replace('-', '', 1)}"

    def _add_payment(  # noqa: PLR0913 - one call site per kind of payment, all keywords
        self,
        category: Category,
        indexes: list[int],
        booking: date,
        amount: Decimal,
        *,
        remittance: str | None,
        named: bool = True,
        allocations: tuple[tuple[int, Decimal], ...] | None = None,
        note: str = "",
    ) -> None:
        first = self.invoices[indexes[0]]
        direction = first.direction
        counterparty = self._payment_name(first.partner) if named else None
        self.drafts.append(
            _Draft(
                booking=booking,
                amount=amount if direction == "in" else -amount,
                label="",
                counterparty=counterparty,
                remittance=remittance,
                category=category,
                allocations=allocations or tuple((i, self._gross(i)) for i in indexes),
                value_delay=1 if direction == "in" and self.rng.random() < 0.4 else 0,
                note=note,
            )
        )

    # Plan -----------------------------------------------------------------------------------

    def build(self) -> Dataset:
        self._single_payments()
        self._partial_payments()
        self._grouped_payments()
        self._recurring_payments()
        self._unpaid_invoices()
        self._number_invoices()
        self._duplicates()
        self._unrelated_lines()
        return self._finish()

    def _single_payments(self) -> None:
        for category, count in PLAN_SINGLE:
            for _ in range(count):
                direction = self._direction()
                booking = self._business_day(PERIOD_START, PERIOD_END)
                issue = booking - timedelta(self.rng.randint(12, 55))
                index = self._invoice(direction, issue)
                gross = self._gross(index)
                # Remittance texts hold a placeholder until invoice numbers are assigned.
                if category == "exact_reference":
                    self._add_payment(category, [index], booking, gross, remittance="{ref}")
                elif category == "reference_variant":
                    self._add_payment(category, [index], booking, gross, remittance="{variant}")
                elif category == "name_only":
                    text = self.rng.choice(("Reglement facture", "Paiement", None, "Virement"))
                    self._add_payment(category, [index], booking, gross, remittance=text)
                elif category == "poor_label":
                    self._add_payment(
                        category, [index], booking, gross, remittance=None, named=False
                    )
                elif category == "rounding":
                    if self.rng.random() < 0.5:
                        paid = gross + Decimal(self.rng.choice((-4, -3, -2, -1, 1, 2, 3))) / 100
                        note = "paid within a few cents"
                    else:
                        paid = gross.to_integral_value()
                        if paid == gross:
                            paid -= 1
                        note = "paid rounded to the euro"
                    self._add_payment(
                        category, [index], booking, paid, remittance="{ref}",
                        allocations=((index, paid),), note=note,
                    )  # fmt: skip
                else:  # bank_fee
                    fee = money(Decimal(self.rng.randint(250, 1500)) / 100)
                    self._add_payment(
                        category, [index], booking, gross - fee, remittance="{ref}",
                        allocations=((index, gross - fee),),
                        note=f"{fee} of bank fees withheld",
                    )  # fmt: skip

    def _partial_payments(self) -> None:
        for count in PARTIAL_INSTALMENTS:
            direction = self._direction()
            first = self._business_day(PERIOD_START, PERIOD_START + timedelta(30))
            index = self._invoice(direction, first - timedelta(self.rng.randint(10, 40)))
            gross = self._gross(index)
            shares = sorted(self.rng.sample(range(20, 80), count - 1))
            cuts = [money(gross * s / 100) for s in shares]
            parts = [b - a for a, b in zip([Decimal(0), *cuts], [*cuts, gross], strict=True)]
            booking = first
            for n, part in enumerate(parts, start=1):
                self._add_payment(
                    "partial", [index], booking, part,
                    remittance=self.rng.choice(("{ref} acompte", "{ref}", "Solde {ref}"))
                    if n == count else self.rng.choice(("Acompte {ref}", "{ref} {n}/{count}")),
                    allocations=((index, part),), note=f"instalment {n} of {count}",
                )  # fmt: skip
                booking += timedelta(self.rng.randint(18, 28))

    def _grouped_payments(self) -> None:
        plan: tuple[tuple[Category, tuple[int, ...]], ...] = (
            ("grouped_reference", GROUPED_REFERENCE_SIZES),
            ("grouped_name", GROUPED_NAME_SIZES),
        )
        for category, sizes in plan:
            for size in sizes:
                direction = self._direction(0.75)
                pool = self.customers if direction == "in" else self.suppliers
                partner = self.rng.choice(pool)
                booking = self._business_day(PERIOD_START + timedelta(10), PERIOD_END)
                indexes = [
                    self._invoice(direction, booking - timedelta(self.rng.randint(8, 50)), partner)
                    for _ in range(size)
                ]
                total = sum((self._gross(i) for i in indexes), Decimal(0))
                remittance = (
                    "{refs}"
                    if category == "grouped_reference"
                    else self.rng.choice(("Reglement factures", "Releve de factures", None))
                )
                self._add_payment(category, indexes, booking, total, remittance=remittance)

    def _recurring_payments(self) -> None:
        # Same customer, same monthly amount, paid late: amount and name cannot tell months apart.
        partner = self.rng.choice(self.customers)
        lines = self._lines("in")[:1]
        issues = [date(2026, 8, 28), date(2026, 9, 28), date(2026, 10, 28)]
        bookings = [date(2026, 10, 20), date(2026, 11, 5), date(2026, 11, 25)]
        indexes = [self._invoice("in", issue, partner, lines) for issue in issues]
        for index, booking in zip(indexes, bookings, strict=True):
            self._add_payment(
                "recurring", [index], booking, self._gross(index),
                remittance=self.rng.choice(("Abonnement", "Mensualite", None)),
                note="oldest open invoice first",
            )  # fmt: skip

    def _unpaid_invoices(self) -> None:
        for _ in range(UNPAID):
            self._invoice(self._direction(), self._business_day(date(2026, 11, 2), PERIOD_END))

    def _number_invoices(self) -> None:
        order = sorted(range(len(self.invoices)), key=lambda i: (self.invoices[i].issue, i))
        sales = 0
        per_supplier: dict[str, int] = defaultdict(int)
        for i in order:
            draft = self.invoices[i]
            if draft.direction == "in":
                sales += 1
                draft.number = f"FA-2026-{sales:04d}"
            else:
                pattern, start = self.supplier_format[draft.partner.siren]
                n = start + per_supplier[draft.partner.siren]
                per_supplier[draft.partner.siren] += 1
                draft.number = pattern.format(y=draft.issue.year, n=n)
        for draft in self.drafts:
            if draft.remittance is None:
                continue
            numbers = [self.invoices[i].number for i, _ in draft.allocations]
            n_part = draft.note.split()[1] if draft.note.startswith("instalment") else ""
            count = draft.note.split()[-1] if draft.note.startswith("instalment") else ""
            draft.remittance = draft.remittance.format(
                ref=numbers[0],
                variant=self._reference_variant(numbers[0]),
                refs=self.rng.choice((" ", ", ", " + ")).join(numbers),
                n=n_part,
                count=count,
            )

    def _duplicates(self) -> None:
        # The second payment comes after the first, so the first one settles the invoice.
        candidates = [
            d
            for d in self.drafts
            if d.category == "exact_reference" and d.booking <= PERIOD_END - timedelta(9)
        ]
        for original in self.rng.sample(candidates, DUPLICATES):
            booking = original.booking + timedelta(self.rng.randint(2, 9))
            self.drafts.append(
                _Draft(
                    booking=booking,
                    amount=original.amount,
                    label="",
                    counterparty=original.counterparty,
                    remittance=original.remittance,
                    category="duplicate",
                    allocations=(),
                    value_delay=original.value_delay,
                    note=f"second payment of {self.invoices[original.allocations[0][0]].number}",
                )
            )

    def _unrelated_lines(self) -> None:
        def add(
            booking: date,
            amount: Decimal,
            label: str,
            counterparty: str | None = None,
            remittance: str | None = None,
        ) -> None:
            self.drafts.append(
                _Draft(booking, money(amount), label, counterparty, remittance, "no_invoice", ())
            )

        employees = [
            f"{self.rng.choice(FIRST_NAMES)} {self.rng.choice(LAST_NAMES)}" for _ in range(4)
        ]
        landlord = f"SCI {self.cores.pop().upper()}"
        for month in (9, 10, 11):
            for name in employees:
                pay = Decimal(self.rng.randint(180000, 360000)) / 100
                salary = f"Salaire {month:02d}/2026"
                label = f"VIR SEPA EMIS /A {name} /MOTIF {salary}"
                add(date(2026, month, 28), -pay, label, name.upper(), salary)
            rent = Decimal(-self.rng.randint(1800, 2600))
            add(date(2026, month, 5), rent, f"PRLV SEPA {landlord} LOYER", landlord, "Loyer")
            social = -Decimal(self.rng.randint(250000, 480000)) / 100
            add(date(2026, month, 15), social, "PRLV SEPA COTISATIONS SOCIALES")
            add(date(2026, month, 2), Decimal("-18.00"), "FRAIS TENUE DE COMPTE")
        merchants = (
            "RESTAURANT {}", "STATION {}", "LIBRAIRIE {}", "PARKING {}", "HOTEL {}",
            "TRAIN {}", "BOULANGERIE {}",
        )  # fmt: skip
        towns = ("NANTES", "LYON", "PARIS 11", "LILLE", "RENNES", "DIJON")
        while len(self.drafts) < STATEMENT_LINES - 6:
            booking = self._business_day(PERIOD_START, PERIOD_END)
            merchant = self.rng.choice(merchants).format(self.rng.choice(towns))
            amount = -Decimal(self.rng.randint(350, 24000)) / 100
            add(booking, amount, f"CB {merchant} {booking:%d/%m}", merchant)
        for month in (9, 10, 11):
            interest = Decimal(self.rng.randint(80, 900)) / 100
            add(date(2026, month, 30), interest, "INTERETS CREDITEURS")
        for _ in range(3):
            booking = self._business_day(PERIOD_START, PERIOD_END)
            amount = Decimal(self.rng.randint(2000, 90000)) / 100
            reason = self.rng.choice(("Remboursement trop percu", "Avoir"))
            add(booking, amount, f"VIR SEPA RECU /MOTIF {reason}", None, reason)

    # Output ---------------------------------------------------------------------------------

    def _finish(self) -> Dataset:
        if len(self.drafts) != STATEMENT_LINES:
            raise AssertionError(f"{len(self.drafts)} statement lines planned")
        order = sorted(range(len(self.invoices)), key=lambda i: (self.invoices[i].issue, i))
        ids = {i: f"INV-{n:03d}" for n, i in enumerate(order, start=1)}
        invoices = tuple(self._final_invoice(i, ids[i]) for i in order)

        for n, draft in enumerate(self.drafts):
            draft.order = n
        drafts = sorted(self.drafts, key=lambda d: (d.booking, d.order))
        lines: list[BankLine] = []
        truth: list[TruthLine] = []
        for n, draft in enumerate(drafts, start=1):
            line_id = f"{draft.booking:%Y%m%d}-{n:04d}"
            lines.append(
                BankLine(
                    id=line_id,
                    booking_date=draft.booking,
                    value_date=draft.booking + timedelta(draft.value_delay),
                    amount=money(draft.amount),
                    label=_label(draft),
                    counterparty=draft.counterparty,
                    remittance=draft.remittance,
                    end_to_end_id=f"E2E{self.rng.randrange(10**11, 10**12)}"
                    if draft.category != "no_invoice"
                    else None,
                )
            )
            truth.append(
                TruthLine(
                    line_id=line_id,
                    category=draft.category,
                    allocations=tuple(
                        Allocation(ids[i], money(amount)) for i, amount in draft.allocations
                    ),
                    note=draft.note,
                )
            )
        return Dataset(
            version=GENERATOR_VERSION,
            seed=self.seed,
            holder=self.holder,
            holder_bic="DEMOFRPPXXX",
            invoices=invoices,
            lines=tuple(lines),
            truth=tuple(truth),
        )

    def _final_invoice(self, index: int, invoice_id: str) -> Invoice:
        draft = self.invoices[index]
        by_rate: dict[Decimal, Decimal] = defaultdict(Decimal)
        for line in draft.lines:
            by_rate[line.vat_rate] += line.net_amount
        vat = tuple(
            VatBreakdown(rate, base, money(base * rate / 100))
            for rate, base in sorted(by_rate.items(), reverse=True)
        )
        net = sum((line.net_amount for line in draft.lines), Decimal(0))
        tax = sum((v.tax_amount for v in vat), Decimal(0))
        seller, buyer = (
            (self.holder, draft.partner)
            if draft.direction == "in"
            else (draft.partner, self.holder)
        )
        return Invoice(
            id=invoice_id,
            number=draft.number,
            direction=draft.direction,
            issue_date=draft.issue,
            due_date=draft.issue + timedelta(30),
            seller=seller,
            buyer=buyer,
            lines=draft.lines,
            vat=vat,
            total_net=net,
            total_vat=tax,
            total_gross=net + tax,
            payment_terms=PAYMENT_TERMS,
        )


def _label(draft: _Draft) -> str:
    """The one-line label a bank prints, cut at 70 characters like many CSV exports."""
    if draft.label:
        text = draft.label
    elif draft.category == "poor_label":
        text = "VIR SEPA RECU" if draft.amount > 0 else "VIR SEPA EMIS"
    else:
        kind = "VIR SEPA RECU /DE" if draft.amount > 0 else "VIR SEPA EMIS /A"
        text = f"{kind} {draft.counterparty or ''} /MOTIF {draft.remittance or ''}"
    return " ".join(_ascii_upper(text).split())[:70]


def _ascii_upper(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).upper()


def generate(seed: int = DEFAULT_SEED) -> Dataset:
    """Build the dataset for a seed. Same seed, same version: same dataset."""
    return _Builder(seed).build()
