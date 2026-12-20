import json
from collections.abc import Mapping
from decimal import Decimal

import psycopg
import pytest
from langgraph.checkpoint.memory import InMemorySaver

from conftest import Oracle, answer
from reconciliation import agent, db
from reconciliation.dataset.generator import Dataset
from reconciliation.llm.providers import Reply, Spec, Usage


def _reviewer(action: agent.Action, **extra: object) -> agent.Answer:
    return {"action": action, "reviewer": "camille", **extra}  # pyright: ignore[reportReturnType]


def test_nothing_is_written_until_a_person_decides(
    conn: db.Connection, dataset: Dataset, oracle: Oracle
) -> None:
    db.replace_dataset(conn, dataset.invoices, dataset.lines)
    reconciler = agent.Reconciler(InMemorySaver())
    run_id, pending = reconciler.start(conn, oracle)

    assert len(pending) == 31
    assert oracle.calls == 1
    assert {d["status"] for d in db.decisions(conn) if d["line_id"] in pending} == {"ambiguous"}
    queue = db.proposals(conn)
    assert [p["line_id"] for p in queue] == pending
    rule_rows = db.journal(conn)
    assert {r["action"] for r in rule_rows} == {"rule_match"}
    assert len(rule_rows) == 64

    truth = {t.line_id: t for t in dataset.truth}
    paying = [p for p in pending if truth[p].allocations]
    duplicate = next(p for p in pending if truth[p].category == "duplicate")

    # Approve: the proposal is written as proposed.
    left = reconciler.answer(conn, oracle, run_id, {paying[0]: _reviewer("approve")})
    assert len(left) == 30
    written = next(d for d in db.decisions(conn) if d["line_id"] == paying[0])
    assert written["status"] == "matched"
    assert written["source"] == "review"
    assert {a["invoice_id"] for a in written["allocations"]} == {
        a.invoice_id for a in truth[paying[0]].allocations
    }

    # Approving "no invoice" leaves the line open, on purpose.
    reconciler.answer(conn, oracle, run_id, {duplicate: _reviewer("approve")})
    assert next(d for d in db.decisions(conn) if d["line_id"] == duplicate)["status"] == (
        "unmatched"
    )

    # A correction must add up to the line and fit what is open.
    line = next(b for b in dataset.lines if b.id == paying[1])
    target = truth[paying[1]].allocations[0].invoice_id
    with pytest.raises(agent.ReviewError, match="add up"):
        reconciler.answer(
            conn, oracle, run_id,
            {paying[1]: _reviewer("correct", allocations=[{"invoice_id": target, "amount": "1"}])},
        )  # fmt: skip
    left = reconciler.answer(
        conn, oracle, run_id,
        {paying[1]: _reviewer(
            "correct", allocations=[{"invoice_id": target, "amount": str(abs(line.amount))}],
            note="checked with the customer",
        )},
    )  # fmt: skip
    assert len(left) == 28

    # Reject: the line is left for manual booking.
    left = reconciler.answer(conn, oracle, run_id, {paying[2]: _reviewer("reject")})
    rejected = next(d for d in db.decisions(conn) if d["line_id"] == paying[2])
    assert (rejected["status"], rejected["rule"], rejected["allocations"]) == (
        "unmatched", "review_rejected", [],
    )  # fmt: skip

    # A line already decided, or an unknown one, is refused before the graph moves.
    for line_id in (paying[0], "nope"):
        with pytest.raises(agent.ReviewError, match="not waiting"):
            reconciler.answer(conn, oracle, run_id, {line_id: _reviewer("approve")})
    with pytest.raises(agent.ReviewError, match="who decides"):
        reconciler.answer(conn, oracle, run_id, {paying[3]: {"action": "approve", "reviewer": " "}})

    rows = db.journal(conn)
    assert [r["action"] for r in rows[:4]] == ["rejected", "corrected", "approved", "approved"]
    assert rows[1]["note"] == "checked with the customer"
    assert rows[1]["allocations"] == [{"invoice_id": target, "amount": str(abs(line.amount))}]
    assert all(r["actor"] == "camille" for r in rows[:4])

    # Every remaining line approved at once ends the run.
    rest = {p: _reviewer("approve") for p in left}
    assert reconciler.answer(conn, oracle, run_id, rest) == []
    assert not db.proposals(conn)
    matched = [d for d in db.decisions(conn) if d["status"] == "matched"]
    assert sum(1 for d in matched if d["source"] == "review") == 27 - 1  # one was rejected
    total = sum((a["amount"] for d in matched for a in d["allocations"]), Decimal(0))
    assert total > 0


class Unsure:
    """A model that never commits to an answer."""

    spec = Spec("local", "qwen4")

    def complete(self, prompts: Mapping[str, str]) -> dict[str, Reply]:
        return {key: Reply(answer("unsure", [], 0.3), Usage(), 0.1) for key in prompts}


def test_an_unsure_proposal_cannot_be_approved(conn: db.Connection, dataset: Dataset) -> None:
    db.replace_dataset(conn, dataset.invoices, dataset.lines)
    model = Unsure()
    reconciler = agent.Reconciler(InMemorySaver())
    run_id, pending = reconciler.start(conn, model)
    with pytest.raises(agent.ReviewError, match="unsure"):
        reconciler.answer(conn, model, run_id, {pending[0]: _reviewer("approve")})
    left = reconciler.answer(conn, model, run_id, {pending[0]: _reviewer("reject")})
    assert left == pending[1:]


class SameInvoice:
    """A model that books every 1,901.63 line on the first invoice of that amount."""

    spec = Spec("local", "qwen4")

    def complete(self, prompts: Mapping[str, str]) -> dict[str, Reply]:
        replies: dict[str, Reply] = {}
        for key, prompt in prompts.items():
            case = json.loads(prompt)
            same = [c["id"] for c in case["candidates"] if c["open_balance"] == "1901.63"]
            parts = [(same[0], 1901.63)] if case["line"]["amount"] == "1901.63" and same else []
            replies[key] = Reply(answer("match" if parts else "unsure", parts), Usage(), 0.1)
        return replies


def test_an_invoice_is_never_settled_twice(conn: db.Connection, dataset: Dataset) -> None:
    db.replace_dataset(conn, dataset.invoices, dataset.lines)
    model = SameInvoice()
    reconciler = agent.Reconciler(InMemorySaver())
    run_id, _ = reconciler.start(conn, model)
    monthly = [p for p in db.proposals(conn) if p["verdict"] == "match"]
    assert len(monthly) >= 2
    assert monthly[0]["allocations"] == monthly[1]["allocations"]
    reconciler.answer(conn, model, run_id, {monthly[0]["line_id"]: _reviewer("approve")})
    with pytest.raises(agent.ReviewError, match=r"is open for 0\.00"):
        reconciler.answer(conn, model, run_id, {monthly[1]["line_id"]: _reviewer("approve")})


def test_only_a_run_waiting_for_review_takes_answers(
    conn: db.Connection, dataset: Dataset, oracle: Oracle
) -> None:
    db.replace_dataset(conn, dataset.invoices, dataset.lines)
    reconciler = agent.Reconciler(InMemorySaver())
    _, pending = reconciler.start(conn, oracle)
    with pytest.raises(agent.ReviewError, match="not waiting for review"):
        reconciler.answer(conn, oracle, "no-such-run", {pending[0]: _reviewer("reject")})


def test_a_line_decided_meanwhile_is_not_written_twice(
    conn: db.Connection, dataset: Dataset, oracle: Oracle
) -> None:
    db.replace_dataset(conn, dataset.invoices, dataset.lines)
    reconciler = agent.Reconciler(InMemorySaver())
    run_id, pending = reconciler.start(conn, oracle)
    reconciler.answer(conn, oracle, run_id, {pending[0]: _reviewer("reject")})
    rows = len(db.journal(conn))
    # A second writer that checked before the first one wrote: nothing more is written.
    again = db.record_review(
        conn, run_id=run_id, line_id=pending[0], action="rejected", actor="b", allocations=(),
        note="late",
    )  # fmt: skip
    assert again is False
    assert len(db.journal(conn)) == rows


class Broken:
    """A model that cannot be reached."""

    spec = Spec("local", "qwen4")

    def complete(self, prompts: Mapping[str, str]) -> dict[str, Reply]:
        raise ConnectionError("connection refused")


def test_a_failing_model_leaves_the_books_as_they_were(
    conn: db.Connection, dataset: Dataset, oracle: Oracle
) -> None:
    db.replace_dataset(conn, dataset.invoices, dataset.lines)
    reconciler = agent.Reconciler(InMemorySaver())
    run_id, pending = reconciler.start(conn, oracle)
    reconciler.answer(conn, oracle, run_id, {pending[0]: _reviewer("reject")})
    before = (db.decisions(conn), db.proposals(conn), db.journal(conn), db.latest_run(conn))
    with pytest.raises(agent.ProviderError, match="connection refused"):
        reconciler.start(conn, Broken())
    assert (db.decisions(conn), db.proposals(conn), db.journal(conn), db.latest_run(conn)) == before


def test_a_correction_names_each_invoice_once(
    conn: db.Connection, dataset: Dataset, oracle: Oracle
) -> None:
    db.replace_dataset(conn, dataset.invoices, dataset.lines)
    reconciler = agent.Reconciler(InMemorySaver())
    run_id, pending = reconciler.start(conn, oracle)
    row = db.proposals(conn)[0]
    half = str((abs(row["amount"]) / 2).quantize(Decimal("0.01")))
    twice = [{"invoice_id": row["candidates"][0], "amount": half}] * 2
    with pytest.raises(agent.ReviewError, match="each invoice once"):
        reconciler.answer(
            conn, oracle, run_id, {pending[0]: _reviewer("correct", allocations=twice)}
        )


def test_the_journal_is_append_only(conn: db.Connection, dataset: Dataset, oracle: Oracle) -> None:
    db.replace_dataset(conn, dataset.invoices, dataset.lines)
    agent.Reconciler(InMemorySaver()).start(conn, oracle)
    conn.commit()
    with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
        conn.execute("UPDATE journal SET note = 'edited'")
    conn.rollback()
    with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
        conn.execute("DELETE FROM journal")
    conn.rollback()
