"""HTTP API: run the rules over the stored statement and list what they decided."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Query
from pydantic import BaseModel

from reconciliation import db
from reconciliation.matching import match

app = FastAPI(title="bank-reconciliation-agent", version="0.1.0")


def connection() -> Iterator[db.Connection]:
    """One connection per request."""
    with db.connect() as conn:
        yield conn


Conn = Annotated[db.Connection, Depends(connection)]


class AllocationOut(BaseModel):
    """Part of a line that settles one invoice."""

    invoice_id: str
    amount: Decimal


class DecisionOut(BaseModel):
    """What the rules decided for one bank line, and why."""

    line_id: str
    booking_date: date
    amount: Decimal
    label: str
    status: Literal["matched", "ambiguous", "unmatched"]
    rule: str
    reason: str
    candidates: list[str]
    allocations: list[AllocationOut]


class RunOut(BaseModel):
    """Lines per status after a run."""

    matched: int
    ambiguous: int
    unmatched: int


@app.get("/health")
def health(conn: Conn) -> dict[str, str]:
    """Liveness, database included."""
    conn.execute("SELECT 1")
    return {"status": "ok"}


@app.post("/reconcile")
def reconcile(conn: Conn) -> RunOut:
    """Run the rules over every stored line and replace the previous decisions."""
    decisions = match(db.invoices(conn), db.bank_lines(conn))
    db.save_decisions(conn, decisions)
    counts = Counter(d.status for d in decisions)
    return RunOut(
        matched=counts["matched"], ambiguous=counts["ambiguous"], unmatched=counts["unmatched"]
    )


@app.get("/decisions")
def list_decisions(
    conn: Conn,
    status: Annotated[Literal["matched", "ambiguous", "unmatched"] | None, Query()] = None,
) -> list[DecisionOut]:
    """Decisions, oldest line first; `status=ambiguous` is the review queue."""
    return [DecisionOut.model_validate(row) for row in db.decisions(conn, status)]
