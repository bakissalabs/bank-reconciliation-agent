from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from reconciliation import db
from reconciliation.dataset.generator import Dataset, generate
from reconciliation.llm.providers import Reply, Spec, Usage

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "synthetic"
TEST_DB = "reconcile_test"


@pytest.fixture(scope="session")
def dataset() -> Dataset:
    return generate()


@pytest.fixture(scope="session")
def test_database_url() -> str:
    """A scratch database next to the main one, created once."""
    base = db.database_url()
    with psycopg.connect(base, autocommit=True) as admin:
        exists = admin.execute("SELECT 1 FROM pg_database WHERE datname = %s", (TEST_DB,))
        if exists.fetchone() is None:
            admin.execute(f"CREATE DATABASE {TEST_DB}")
    return make_conninfo(base, dbname=TEST_DB)


@pytest.fixture
def conn(test_database_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[db.Connection]:
    monkeypatch.setenv("DATABASE_URL", test_database_url)
    with db.connect() as connection:
        db.migrate(connection)
        connection.execute(
            "TRUNCATE journal, proposals, runs, allocations, decisions, bank_lines, invoices"
        )
        connection.commit()
        yield connection


def answer(verdict: str, allocations: list[tuple[str, float]], confidence: float = 0.9) -> str:
    """A model answer, as JSON."""
    return json.dumps(
        {
            "verdict": verdict,
            "allocations": [{"invoice_id": i, "amount": a} for i, a in allocations],
            "confidence": confidence,
            "explanation": "because",
        }
    )


class Oracle:
    """Answers from the ground truth, and counts its calls."""

    def __init__(self, dataset: Dataset) -> None:
        self.spec = Spec("local", "qwen4")
        self.truth = {t.line_id: t for t in dataset.truth}
        self.calls = 0

    def complete(self, prompts: Mapping[str, str]) -> dict[str, Reply]:
        self.calls += 1
        replies: dict[str, Reply] = {}
        for key, prompt in prompts.items():
            case = json.loads(prompt)
            line_id = case["line"]["id"]
            balances = {c["id"]: float(c["open_balance"]) for c in case["candidates"]}
            # A customer rounding up pays past the balance: the gap is booked apart.
            parts = [
                (a.invoice_id, min(float(a.amount), balances[a.invoice_id]))
                for a in self.truth[line_id].allocations
            ]
            text = answer("match" if parts else "no_invoice", parts)
            replies[key] = Reply(text, Usage(100, 10), 0.5)
        return replies


@pytest.fixture
def oracle(dataset: Dataset) -> Oracle:
    return Oracle(dataset)
