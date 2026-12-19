from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from reconciliation import db
from reconciliation.dataset.generator import Dataset, generate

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
        connection.execute("TRUNCATE allocations, decisions, bank_lines, invoices")
        connection.commit()
        yield connection
