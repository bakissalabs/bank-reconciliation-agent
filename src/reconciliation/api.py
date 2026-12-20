"""HTTP API: run the rules and the model, review proposals, read the journal.

Nothing a model proposes is written until a reviewer approves or corrects it here.
"""

from __future__ import annotations

import threading
from collections import Counter
from collections.abc import Iterator
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from reconciliation import agent, db
from reconciliation.llm.providers import Provider
from reconciliation.llm.replay import MissingReplayError

app = FastAPI(title="bank-reconciliation-agent", version="0.1.0")

# One graph step at a time: two reviewers resuming the same run must not interleave.
_graph_lock = threading.Lock()


def connection() -> Iterator[db.Connection]:
    """One connection per request."""
    with db.connect() as conn:
        yield conn


def provider() -> Provider:
    """The model, from `RECONCILE_LLM` and `RECONCILE_LLM_MODE`; recorded answers by default."""
    return agent.provider_from_env()


def reconciler() -> Iterator[agent.Reconciler]:
    """The graph, with its Postgres checkpointer."""
    with agent.postgres_checkpointer() as saver:
        yield agent.Reconciler(saver)


Conn = Annotated[db.Connection, Depends(connection)]
Model = Annotated[Provider, Depends(provider)]
Graph = Annotated[agent.Reconciler, Depends(reconciler)]


class AllocationOut(BaseModel):
    """Part of a line that settles one invoice."""

    invoice_id: str
    amount: Decimal


class DecisionOut(BaseModel):
    """What was decided for one bank line, by whom, and why."""

    line_id: str
    booking_date: date
    amount: Decimal
    label: str
    status: Literal["matched", "ambiguous", "unmatched"]
    rule: str
    reason: str
    source: Literal["rules", "review"]
    candidates: list[str]
    allocations: list[AllocationOut]


class RunOut(BaseModel):
    """Lines per status after the rules, and how many proposals wait for review."""

    run_id: str
    matched: int
    ambiguous: int
    unmatched: int
    pending: int


class CandidateOut(BaseModel):
    """An invoice the line could settle."""

    id: str
    number: str
    partner: str
    issue_date: date
    due_date: date
    total: Decimal
    open_balance: Decimal


class ProposalOut(BaseModel):
    """What the model proposes for one line, and why."""

    verdict: Literal["match", "no_invoice", "unsure"]
    allocations: list[AllocationOut]
    confidence: float
    explanation: str
    model: str
    cost_usd: Decimal


class ReviewItem(BaseModel):
    """One line waiting for a reviewer."""

    line_id: str
    booking_date: date
    amount: Decimal
    label: str
    counterparty: str | None
    remittance: str | None
    rule: str
    reason: str
    proposal: ProposalOut
    candidates: list[CandidateOut]


class QueueOut(BaseModel):
    """The review queue of the latest run."""

    run_id: str | None
    provider: str | None
    model: str | None
    items: list[ReviewItem]


class AllocationIn(BaseModel):
    """An invoice and the part of the line it receives."""

    invoice_id: str
    amount: Decimal = Field(gt=0)


class ReviewIn(BaseModel):
    """A reviewer's decision. `correct` takes the allocations the line really settles."""

    action: Literal["approve", "correct", "reject"]
    reviewer: str = Field(min_length=1, max_length=80)
    allocations: list[AllocationIn] = []
    note: str = Field("", max_length=500)


class ReviewOut(BaseModel):
    """Lines still waiting after this decision."""

    pending: int


class JournalOut(BaseModel):
    """One write to the books."""

    id: int
    at: datetime
    run_id: str
    line_id: str
    action: Literal["rule_match", "approved", "corrected", "rejected"]
    actor: str
    allocations: list[AllocationOut]
    note: str


@app.get("/health")
def health(conn: Conn) -> dict[str, str]:
    """Liveness, database included."""
    conn.execute("SELECT 1")
    return {"status": "ok"}


@app.post("/reconcile")
def reconcile(conn: Conn, model: Model, graph: Graph) -> RunOut:
    """Start a run: the rules settle what they can, the model proposes for the rest."""
    try:
        with _graph_lock:
            run_id, pending = graph.start(conn, model)
    except MissingReplayError as error:
        raise HTTPException(503, f"{error}; or set RECONCILE_LLM_MODE=live") from error
    except agent.ProviderError as error:
        raise HTTPException(502, str(error)) from error
    counts = Counter(d["status"] for d in db.decisions(conn))
    return RunOut(
        run_id=run_id,
        matched=counts["matched"],
        ambiguous=counts["ambiguous"],
        unmatched=counts["unmatched"],
        pending=len(pending),
    )


@app.get("/review")
def review_queue(conn: Conn) -> QueueOut:
    """Proposals waiting for a reviewer, oldest line first, with their candidates."""
    run = db.latest_run(conn)
    rows = db.proposals(conn)
    ids = {i for r in rows for i in r["candidates"]} | {
        a["invoice_id"] for r in rows for a in r["allocations"]
    }
    invoices = db.invoice_summaries(conn, sorted(ids))
    items = [
        ReviewItem(
            line_id=r["line_id"],
            booking_date=r["booking_date"],
            amount=r["amount"],
            label=r["label"],
            counterparty=r["counterparty"],
            remittance=r["remittance"],
            rule=r["rule"],
            reason=r["reason"],
            proposal=ProposalOut.model_validate(r),
            candidates=[
                CandidateOut(
                    id=i,
                    number=invoices[i]["number"],
                    partner=invoices[i]["partner_name"],
                    issue_date=invoices[i]["issue_date"],
                    due_date=invoices[i]["due_date"],
                    total=invoices[i]["total_gross"],
                    open_balance=invoices[i]["open_balance"],
                )
                for i in dict.fromkeys(
                    [*r["candidates"], *(a["invoice_id"] for a in r["allocations"])]
                )
            ],
        )
        for r in rows
    ]
    return QueueOut(
        run_id=run["id"] if run else None,
        provider=run["provider"] if run else None,
        model=run["model"] if run else None,
        items=items,
    )


@app.post("/review/{line_id}")
def review(line_id: str, body: ReviewIn, conn: Conn, model: Model, graph: Graph) -> ReviewOut:
    """Approve, correct or reject one proposal. Only this writes a proposal to the books."""
    run = db.latest_run(conn)
    if run is None:
        raise HTTPException(404, "no run yet: POST /reconcile first")
    answer: agent.Answer = {
        "action": body.action,
        "reviewer": body.reviewer,
        "allocations": [
            {"invoice_id": a.invoice_id, "amount": str(a.amount)} for a in body.allocations
        ],
        "note": body.note,
    }
    try:
        with _graph_lock:
            pending = graph.answer(conn, model, run["id"], {line_id: answer})
    except agent.ReviewError as error:
        raise HTTPException(422, str(error)) from error
    return ReviewOut(pending=len(pending))


@app.get("/decisions")
def list_decisions(
    conn: Conn,
    status: Annotated[Literal["matched", "ambiguous", "unmatched"] | None, Query()] = None,
) -> list[DecisionOut]:
    """Decisions, oldest line first; `status=ambiguous` lists the lines not yet reviewed."""
    return [DecisionOut.model_validate(row) for row in db.decisions(conn, status)]


@app.get("/journal")
def journal(conn: Conn) -> list[JournalOut]:
    """Every write to the books, newest first: who, what, and why."""
    return [JournalOut.model_validate(row) for row in db.journal(conn)]


# The review front, once built (`make web`), on the same origin as the API.
WEB_DIST = Path(__file__).resolve().parents[2] / "web" / "dist"
if WEB_DIST.is_dir():
    app.mount("/", StaticFiles(directory=WEB_DIST, html=True), name="web")
