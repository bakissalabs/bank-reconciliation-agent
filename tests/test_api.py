from fastapi.testclient import TestClient

from reconciliation import db
from reconciliation.api import app
from reconciliation.dataset.generator import Dataset


def test_reconcile_and_review_queue(conn: db.Connection, dataset: Dataset) -> None:
    db.replace_dataset(conn, dataset.invoices, dataset.lines)
    assert db.invoices(conn) == list(dataset.invoices)
    assert db.bank_lines(conn) == sorted(dataset.lines, key=lambda b: (b.booking_date, b.id))

    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}
        run = client.post("/reconcile").json()
        assert sum(run.values()) == 200
        assert run["matched"] > 0
        assert run["ambiguous"] > 0

        queue = client.get("/decisions", params={"status": "ambiguous"}).json()
        assert len(queue) == run["ambiguous"]
        assert all(item["candidates"] and not item["allocations"] for item in queue)

        done = client.get("/decisions", params={"status": "matched"}).json()
        assert len(done) == run["matched"]
        first = done[0]
        assert first["allocations"]
        assert first["reason"]

        assert len(client.get("/decisions").json()) == 200
        assert client.get("/decisions", params={"status": "nope"}).status_code == 422

        # A second run replaces the decisions instead of piling them up.
        assert client.post("/reconcile").json() == run
