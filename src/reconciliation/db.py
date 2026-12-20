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
from reconciliation.models import Allocation, BankLine, Invoice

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
ALTER TABLE decisions ADD COLUMN IF NOT EXISTS source text NOT NULL DEFAULT 'rules'
    CHECK (source IN ('rules', 'review'));
CREATE TABLE IF NOT EXISTS runs (
    id          text PRIMARY KEY,
    started_at  timestamptz NOT NULL DEFAULT now(),
    provider    text NOT NULL,
    model       text NOT NULL
);
CREATE TABLE IF NOT EXISTS proposals (
    line_id     text PRIMARY KEY REFERENCES decisions (line_id) ON DELETE CASCADE,
    run_id      text NOT NULL REFERENCES runs (id) ON DELETE CASCADE,
    verdict     text NOT NULL CHECK (verdict IN ('match', 'no_invoice', 'unsure')),
    allocations jsonb NOT NULL,
    confidence  real NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    explanation text NOT NULL,
    model       text NOT NULL,
    cost_usd    numeric(12, 6) NOT NULL
);
-- Every write to the books, rules and reviews alike. Rows are never changed or deleted;
-- loading a new dataset empties it with the rest.
CREATE TABLE IF NOT EXISTS journal (
    id          bigserial PRIMARY KEY,
    at          timestamptz NOT NULL DEFAULT clock_timestamp(),
    run_id      text NOT NULL,
    line_id     text NOT NULL,
    action      text NOT NULL CHECK (action IN ('rule_match', 'approved', 'corrected', 'rejected')),
    actor       text NOT NULL,
    allocations jsonb NOT NULL,
    note        text NOT NULL
);
CREATE OR REPLACE FUNCTION journal_is_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'the journal is append-only';
END $$ LANGUAGE plpgsql;
CREATE OR REPLACE TRIGGER journal_is_append_only BEFORE UPDATE OR DELETE ON journal
    FOR EACH ROW EXECUTE FUNCTION journal_is_append_only();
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
        conn.execute("TRUNCATE journal, proposals, allocations, decisions, bank_lines, invoices")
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
        conn.execute("TRUNCATE proposals, allocations, decisions")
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


def _allocations_json(allocations: Sequence[Allocation]) -> str:
    return json.dumps([{"invoice_id": a.invoice_id, "amount": str(a.amount)} for a in allocations])


def start_run(conn: Connection, run_id: str, provider: str, model: str) -> None:
    """Record a run before its decisions."""
    with conn.transaction():
        conn.execute(
            "INSERT INTO runs (id, provider, model) VALUES (%s, %s, %s)", (run_id, provider, model)
        )


def latest_run(conn: Connection) -> dict[str, Any] | None:
    """The run the review queue belongs to."""
    return conn.execute("SELECT * FROM runs ORDER BY started_at DESC, id LIMIT 1").fetchone()


def journal_rule_matches(conn: Connection, run_id: str, decided: Sequence[Decision]) -> None:
    """One journal row per line the rules settled."""
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO journal (run_id, line_id, action, actor, allocations, note)"
            " VALUES (%s, %s, 'rule_match', %s, %s, %s)",
            [
                (run_id, d.line_id, f"rules:{d.rule}", _allocations_json(d.allocations), d.reason)
                for d in decided
                if d.status == "matched"
            ],
        )


def save_proposals(
    conn: Connection, run_id: str, model: str, rows: Sequence[tuple[Any, float]]
) -> None:
    """Store one proposal per ambiguous line, with what it cost: (proposal, cost in USD)."""
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO proposals VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            [
                (
                    p.line_id, run_id, p.verdict, _allocations_json(p.allocations),
                    p.confidence, p.explanation, model, round(cost, 6),
                )
                for p, cost in rows
            ],
        )  # fmt: skip


def record_review(  # noqa: PLR0913 - one row of the journal, all keywords
    conn: Connection,
    *,
    run_id: str,
    line_id: str,
    action: str,
    actor: str,
    allocations: Sequence[Allocation],
    note: str,
) -> bool:
    """Write a reviewer's decision on one line, and its journal row, in one transaction.

    False, and nothing written, when the line is no longer waiting for a decision.
    """
    status = "matched" if allocations else "unmatched"
    rule = "review_rejected" if action == "rejected" else "review"
    with conn.transaction():
        updated = conn.execute(
            "UPDATE decisions SET status = %s, rule = %s, reason = %s, source = 'review',"
            " decided_at = now() WHERE line_id = %s AND status = 'ambiguous'",
            (status, rule, note, line_id),
        )
        if updated.rowcount != 1:
            return False
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO allocations VALUES (%s, %s, %s)",
                [(line_id, a.invoice_id, a.amount) for a in allocations],
            )
        conn.execute(
            "INSERT INTO journal (run_id, line_id, action, actor, allocations, note)"
            " VALUES (%s, %s, %s, %s, %s, %s)",
            (run_id, line_id, action, actor, _allocations_json(allocations), note),
        )
    return True


def proposals(conn: Connection) -> list[dict[str, Any]]:
    """Proposals of the latest run still waiting for a reviewer, oldest line first."""
    return conn.execute(
        """
        SELECT p.line_id, p.verdict, p.allocations, p.confidence, p.explanation, p.model,
               p.cost_usd, d.rule, d.reason, d.candidates,
               l.booking_date, l.amount, l.label, l.counterparty, l.remittance
        FROM proposals p
        JOIN decisions d ON d.line_id = p.line_id
        JOIN bank_lines l ON l.id = p.line_id
        WHERE d.status = 'ambiguous'
          AND p.run_id = (SELECT id FROM runs ORDER BY started_at DESC, id LIMIT 1)
        ORDER BY l.booking_date, p.line_id
        """
    ).fetchall()


def invoice_summaries(conn: Connection, ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """Number, partner, dates, total and what is still open, for the given invoices."""
    rows = conn.execute(
        """
        SELECT i.id, i.number, i.partner_name, i.issue_date, i.due_date, i.total_gross,
               i.total_gross - coalesce(
                   (SELECT sum(a.amount) FROM allocations a WHERE a.invoice_id = i.id), 0
               ) AS open_balance
        FROM invoices i WHERE i.id = ANY(%s)
        """,
        (list(ids),),
    ).fetchall()
    return {row["id"]: row for row in rows}


def journal(conn: Connection) -> list[dict[str, Any]]:
    """Every journal row, newest first."""
    return conn.execute("SELECT * FROM journal ORDER BY id DESC").fetchall()


def decisions(conn: Connection, status: str | None = None) -> list[dict[str, Any]]:
    """Decisions joined with their line and allocations, oldest line first."""
    rows = conn.execute(
        """
        SELECT d.line_id, d.status, d.rule, d.reason, d.candidates, d.source,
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
