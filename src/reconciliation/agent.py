"""The reconciliation graph: rules, then a model on the ambiguous lines, then a person.

    propose -> review <-> apply -> end

`propose` runs the rules, asks the model about the lines they leave ambiguous, and only then
writes the run, the rules' decisions and the proposals: a model that fails leaves the books
and the previous run as they were. `review` interrupts the graph and waits. Each answer a
reviewer gives resumes it; `apply` writes that answer and its journal row, and the graph waits
again until no line is pending.
The checkpointer keeps the graph across requests and restarts: one thread per run.
"""

# LangGraph overloads carry unbound type variables that strict mode reports on every call.
# pyright: reportUnknownMemberType=false

from __future__ import annotations

import os
import uuid
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict, cast

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command, interrupt

from reconciliation import db
from reconciliation.llm.cases import Proposal, build_cases, parse_answer, settlement_problem
from reconciliation.llm.pricing import cost
from reconciliation.llm.providers import SPECS, Provider, live_provider
from reconciliation.llm.replay import MissingReplayError, Mode, Recorded
from reconciliation.llm.tracing import trace_calls
from reconciliation.matching import match
from reconciliation.models import Allocation, money

type Action = Literal["approve", "correct", "reject"]


class Answer(TypedDict):
    """A reviewer's decision on one line."""

    action: Action
    reviewer: str
    allocations: NotRequired[list[dict[str, str]]]
    """For `correct`: the invoices and amounts the line really settles."""
    note: NotRequired[str]


class RunState(TypedDict):
    """What the checkpointer keeps between requests."""

    run_id: str
    pending: list[str]
    answers: dict[str, Answer]


@dataclass(frozen=True, slots=True)
class Context:
    """What the nodes need and the checkpoint must not hold: a connection and a model."""

    conn: db.Connection
    provider: Provider


class ReviewError(ValueError):
    """An answer that cannot be applied, with the reason, before anything is written."""


class ProviderError(RuntimeError):
    """The model could not answer; nothing was written."""


def _propose(state: RunState, runtime: Runtime[Context]) -> dict[str, Any]:
    conn, provider = runtime.context.conn, runtime.context.provider
    run_id = state["run_id"]
    invoices, lines = db.invoices(conn), db.bank_lines(conn)
    decided = match(invoices, lines)
    cases = build_cases(invoices, lines, decided)
    try:
        replies = provider.complete({c.line_id: c.prompt() for c in cases})
    except MissingReplayError:
        raise
    except Exception as error:  # any SDK or network failure, reported as one
        raise ProviderError(f"{provider.spec.provider} did not answer: {error}") from error
    if isinstance(provider, Recorded):
        trace_calls(provider, f"run {run_id}")
    rows = [
        (parse_answer(c, replies[c.line_id].text), cost(provider.spec, replies[c.line_id].usage))
        for c in cases
    ]
    db.start_run(conn, run_id, provider.spec.provider, provider.spec.model)
    db.save_decisions(conn, decided)
    db.journal_rule_matches(conn, run_id, decided)
    db.save_proposals(conn, run_id, provider.spec.model, rows)
    return {"pending": [c.line_id for c in cases], "answers": {}}


def _review(state: RunState) -> dict[str, Any]:
    answers = cast(dict[str, Answer], interrupt({"pending": state["pending"]}))
    return {"answers": answers}


def _apply(state: RunState, runtime: Runtime[Context]) -> dict[str, Any]:
    conn = runtime.context.conn
    for line_id, answer in state["answers"].items():
        if line_id in state["pending"]:
            apply_answer(conn, state["run_id"], line_id, answer)
    pending = [p for p in state["pending"] if p not in state["answers"]]
    return {"pending": pending, "answers": {}}


def _next(state: RunState) -> str:
    return "review" if state["pending"] else END


def build_graph() -> StateGraph[RunState, Context, RunState, RunState]:
    """The graph, not yet compiled: compile it with a checkpointer."""
    graph = StateGraph(RunState, context_schema=Context)
    graph.add_node("propose", _propose)
    graph.add_node("review", _review)
    graph.add_node("apply", _apply)
    graph.add_edge(START, "propose")
    graph.add_conditional_edges("propose", _next, ["review", END])
    graph.add_edge("review", "apply")
    graph.add_conditional_edges("apply", _next, ["review", END])
    return graph


# Answers ---------------------------------------------------------------------------------------


def _proposal_of(row: Mapping[str, Any]) -> Proposal:
    return Proposal(
        row["line_id"],
        row["verdict"],
        tuple(Allocation(a["invoice_id"], money(a["amount"])) for a in row["allocations"]),
        float(row["confidence"]),
        row["explanation"],
    )


def _check_open(conn: db.Connection, allocations: tuple[Allocation, ...]) -> None:
    """Every invoice exists and is still open for its part: an earlier decision may have
    settled one since the model proposed it."""
    summaries = db.invoice_summaries(conn, [a.invoice_id for a in allocations])
    for a in allocations:
        if a.invoice_id not in summaries:
            raise ReviewError(f"no invoice {a.invoice_id}")
        if a.amount <= 0 or a.amount > summaries[a.invoice_id]["open_balance"]:
            raise ReviewError(
                f"{a.invoice_id} is open for {summaries[a.invoice_id]['open_balance']}"
            )


def check_answer(conn: db.Connection, line_id: str, answer: Answer) -> tuple[Allocation, ...]:
    """The allocations the answer writes, or `ReviewError` if it cannot be written."""
    row = next((p for p in db.proposals(conn) if p["line_id"] == line_id), None)
    if row is None:
        raise ReviewError(f"{line_id} is not waiting for review")
    if not answer.get("reviewer", "").strip():
        raise ReviewError("say who decides: reviewer is empty")
    proposal = _proposal_of(row)
    action = answer["action"]
    if action == "reject":
        return ()
    if action == "approve":
        if proposal.verdict == "unsure":
            raise ReviewError("nothing to approve: the model was unsure; correct or reject")
        _check_open(conn, proposal.allocations)
        return proposal.allocations
    try:
        allocations = tuple(
            Allocation(str(a["invoice_id"]), money(str(a["amount"])))
            for a in answer.get("allocations", [])
        )
    except (KeyError, ArithmeticError) as error:
        raise ReviewError("each allocation needs an invoice_id and an amount") from error
    if not allocations:
        raise ReviewError("a correction needs at least one invoice; reject to settle none")
    if len({a.invoice_id for a in allocations}) != len(allocations):
        raise ReviewError("each invoice once: add its parts together")
    _check_open(conn, allocations)
    problem = settlement_problem(
        abs(Decimal(row["amount"])), sum((a.amount for a in allocations), Decimal(0))
    )
    if problem:
        raise ReviewError(problem)
    return allocations


def apply_answer(conn: db.Connection, run_id: str, line_id: str, answer: Answer) -> None:
    """Check an answer again and write it, with its journal row."""
    allocations = check_answer(conn, line_id, answer)
    row = next(p for p in db.proposals(conn) if p["line_id"] == line_id)
    action = {"approve": "approved", "correct": "corrected", "reject": "rejected"}[answer["action"]]
    note = answer.get("note", "").strip() or (
        row["explanation"] if action == "approved" else f"{action} by the reviewer"
    )
    written = db.record_review(
        conn,
        run_id=run_id,
        line_id=line_id,
        action=action,
        actor=answer["reviewer"].strip(),
        allocations=allocations,
        note=note,
    )
    if not written:
        raise ReviewError(f"{line_id} was decided meanwhile")


# Running it ------------------------------------------------------------------------------------


def provider_from_env() -> Provider:
    """`RECONCILE_LLM` picks the provider (default `local`), `RECONCILE_LLM_MODE` whether it
    replays recorded answers (default, no model needed), records new ones, or calls live."""
    name = os.environ.get("RECONCILE_LLM") or "local"
    mode = cast(Mode, os.environ.get("RECONCILE_LLM_MODE") or "replay")
    if name not in SPECS or mode not in {"replay", "record", "live"}:
        raise ValueError(f"unknown RECONCILE_LLM={name!r} or RECONCILE_LLM_MODE={mode!r}")
    return Recorded(SPECS[name], mode, lambda: live_provider(name))


@contextmanager
def postgres_checkpointer(url: str | None = None) -> Generator[BaseCheckpointSaver[str]]:
    """The Postgres checkpointer, its tables created on first use."""
    from langgraph.checkpoint.postgres import PostgresSaver  # noqa: PLC0415

    with PostgresSaver.from_conn_string(url or db.database_url()) as saver:
        saver.setup()
        yield saver


class Reconciler:
    """Starts runs and feeds them reviewers' answers."""

    def __init__(self, checkpointer: BaseCheckpointSaver[str]) -> None:
        self.graph = build_graph().compile(checkpointer=checkpointer)

    def start(self, conn: db.Connection, provider: Provider) -> tuple[str, list[str]]:
        """Run the rules and the model; return the run id and the lines waiting for review."""
        run_id = uuid.uuid4().hex
        state = self.graph.invoke(
            {"run_id": run_id, "pending": [], "answers": {}},
            {"configurable": {"thread_id": run_id}},
            context=Context(conn, provider),
        )
        return run_id, list(state["pending"])

    def answer(
        self, conn: db.Connection, provider: Provider, run_id: str, answers: dict[str, Answer]
    ) -> list[str]:
        """Resume a run with answers; return the lines still waiting."""
        config: Any = {"configurable": {"thread_id": run_id}}
        if self.graph.get_state(config).next != ("review",):
            raise ReviewError(f"run {run_id} is not waiting for review; start a new one")
        for line_id, answer in answers.items():
            check_answer(conn, line_id, answer)
        state = self.graph.invoke(
            Command(resume=answers),
            config,
            context=Context(conn, provider),
        )
        return list(state["pending"])
