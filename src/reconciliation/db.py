"""Postgres storage: invoices, bank lines and the decisions taken on them."""

from __future__ import annotations

import json
import os
from collections.abc import Iterable, Sequence
from dataclasses import asdict
from decimal import Decimal
from typing import Any, cast

import psycopg
from psycopg.rows import DictRow, dict_row

from reconciliation.dataset.files import invoice_from_dict, plain
from reconciliation.matching import Decision
from reconciliation.models import BankLine, Invoice

DEFAULT_URL = "postgresql://reconcile:reconcile@127.0.0.1:55432/reconcile"

type Connection = psycopg.Connection[DictRow]

SCHEMA = """
CREATE TABLE IF NOT EXISTS invoices (
    id           text PRIMARY KEY,
    number       text NOT NULL,
    direction    text NOT NULL CHECK (direction IN ('in', 'out')),
    partner_name text NOT NULL,
    issue_date   date NOT NULL,
    due_date     date NOT NULL,
    total_gross  numeric(12, 2) NOT NULL,
    document     jsonb NOT NULL
);
CREATE TABLE IF NOT EXISTS bank_lines (
    id            text PRIMARY KEY,
    booking_date  date NOT NULL,
    value_date    date NOT NULL,
    amount        numeric(12, 2) NOT NULL CHECK (amount <> 0),
    label         text NOT NULL,
    counterparty  text,
    remittance    text,
    end_to_end_id text
);
CREATE TABLE IF NOT EXISTS decisions (
    line_id    text PRIMARY KEY REFERENCES bank_lines (id) ON DELETE CASCADE,
    status     text NOT NULL CHECK (status IN ('matched', 'ambiguous', 'unmatched')),
    rule       text NOT NULL,
    reason     text NOT NULL,
    candidates text[] NOT NULL,
    decided_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS allocations (
    line_id    text NOT NULL REFERENCES decisions (line_id) ON DELETE CASCADE,
    invoice_id text NOT NULL REFERENCES invoices (id),
    amount     numeric(12, 2) NOT NULL CHECK (amount > 0),
    PRIMARY KEY (line_id, invoice_id)
);
"""


def database_url() -> str:
    """`DATABASE_URL`, or the Compose database on its local port."""
    return os.environ.get("DATABASE_URL") or DEFAULT_URL


def connect(url: str | None = None) -> Connection:
    """Open a connection that returns rows as dicts."""
    return psycopg.Connection[DictRow].connect(url or database_url(), row_factory=dict_row)


def migrate(conn: Connection) -> None:
    """Create the tables if they are missing."""
    conn.execute(SCHEMA)
    conn.commit()


def replace_dataset(
    conn: Connection, invoices: Iterable[Invoice], lines: Iterable[BankLine]
) -> None:
    """Swap every invoice and bank line for new ones, dropping past decisions."""
    with conn.transaction():
        conn.execute("TRUNCATE allocations, decisions, bank_lines, invoices")
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO invoices VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                [
                    (
                        i.id, i.number, i.direction, i.partner.name, i.issue_date, i.due_date,
                        i.total_gross, json.dumps(plain(asdict(i))),
                    )
                    for i in invoices
                ],
            )  # fmt: skip
            cur.executemany(
                "INSERT INTO bank_lines VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                [
                    (
                        b.id, b.booking_date, b.value_date, b.amount, b.label, b.counterparty,
                        b.remittance, b.end_to_end_id,
                    )
                    for b in lines
                ],
            )  # fmt: skip


def invoices(conn: Connection) -> list[Invoice]:
    """Every invoice, oldest first."""
    rows = conn.execute("SELECT document FROM invoices ORDER BY issue_date, id").fetchall()
    return [invoice_from_dict(cast(dict[str, Any], row["document"])) for row in rows]


def bank_lines(conn: Connection) -> list[BankLine]:
    """Every bank line, oldest first."""
    rows = conn.execute("SELECT * FROM bank_lines ORDER BY booking_date, id").fetchall()
    return [BankLine(**row) for row in rows]


def save_decisions(conn: Connection, decisions: Sequence[Decision]) -> None:
    """Replace all decisions with these."""
    with conn.transaction():
        conn.execute("TRUNCATE allocations, decisions")
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO decisions (line_id, status, rule, reason, candidates)"
                " VALUES (%s, %s, %s, %s, %s)",
                [(d.line_id, d.status, d.rule, d.reason, list(d.candidates)) for d in decisions],
            )
            cur.executemany(
                "INSERT INTO allocations VALUES (%s, %s, %s)",
                [(d.line_id, a.invoice_id, a.amount) for d in decisions for a in d.allocations],
            )


def decisions(conn: Connection, status: str | None = None) -> list[dict[str, Any]]:
    """Decisions joined with their line and allocations, oldest line first."""
    rows = conn.execute(
        """
        SELECT d.line_id, d.status, d.rule, d.reason, d.candidates,
               l.booking_date, l.amount, l.label,
               coalesce(
                   (SELECT json_agg(json_build_object('invoice_id', a.invoice_id,
                                                      'amount', a.amount::text)
                                    ORDER BY a.invoice_id)
                    FROM allocations a WHERE a.line_id = d.line_id),
                   '[]'::json) AS allocations
        FROM decisions d JOIN bank_lines l ON l.id = d.line_id
        WHERE %(status)s::text IS NULL OR d.status = %(status)s
        ORDER BY l.booking_date, d.line_id
        """,
        {"status": status},
    ).fetchall()
    for row in rows:
        row["allocations"] = [
            {"invoice_id": a["invoice_id"], "amount": Decimal(a["amount"])}
            for a in cast(list[dict[str, str]], row["allocations"])
        ]
    return rows
