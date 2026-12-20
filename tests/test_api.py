import pytest
from fastapi.testclient import TestClient

from reconciliation import db
from reconciliation.api import app
from reconciliation.dataset.generator import Dataset


def test_reconcile_review_and_journal(
    conn: db.Connection, dataset: Dataset, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The local model's recorded answers: no model, no key, no network.
    monkeypatch.delenv("RECONCILE_LLM", raising=False)
    monkeypatch.delenv("RECONCILE_LLM_MODE", raising=False)
    db.replace_dataset(conn, dataset.invoices, dataset.lines)
    assert db.invoices(conn) == list(dataset.invoices)
    assert db.bank_lines(conn) == sorted(dataset.lines, key=lambda b: (b.booking_date, b.id))

    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}
        assert (
            client.post("/review/x", json={"action": "reject", "reviewer": "a"}).status_code == 404
        )

        run = client.post("/reconcile").json()
        assert run["matched"] + run["ambiguous"] + run["unmatched"] == 200
        assert run["pending"] == run["ambiguous"] == 31

        queue = client.get("/review").json()
        assert queue["run_id"] == run["run_id"]
        assert queue["model"] == "qwen4"
        items = queue["items"]
        assert len(items) == 31
        first = items[0]
        assert first["proposal"]["explanation"]
        assert first["candidates"]
        proposed = {a["invoice_id"] for a in first["proposal"]["allocations"]}
        assert proposed <= {c["id"] for c in first["candidates"]}

        # Nothing proposed is written yet.
        assert all(not d["allocations"] for d in client.get(
            "/decisions", params={"status": "ambiguous"}
        ).json())  # fmt: skip

        # A correction whose parts do not make up the line is refused.
        refused = client.post(
            f"/review/{first['line_id']}",
            json={
                "action": "correct",
                "reviewer": "lea",
                "allocations": [{"invoice_id": first["candidates"][0]["id"], "amount": "0.01"}],
            },
        )
        assert refused.status_code == 422
        assert "add up" in refused.json()["detail"]
        assert (
            client.post(f"/review/{first['line_id']}", json={"action": "maybe"}).status_code == 422
        )

        done = client.post(
            f"/review/{first['line_id']}", json={"action": "approve", "reviewer": "lea"}
        ).json()
        assert done == {"pending": 30}
        written = next(
            d for d in client.get("/decisions").json() if d["line_id"] == first["line_id"]
        )
        assert written["source"] == "review"
        assert {a["invoice_id"] for a in written["allocations"]} == proposed

        entries = client.get("/journal").json()
        assert entries[0]["action"] == "approved"
        assert entries[0]["actor"] == "lea"
        assert entries[0]["line_id"] == first["line_id"]
        assert len(entries) == run["matched"] + 1

        assert len(client.get("/review").json()["items"]) == 30
        assert client.get("/decisions", params={"status": "nope"}).status_code == 422

        # A new run starts over: rules again, fresh proposals.
        again = client.post("/reconcile").json()
        assert again["pending"] == 31
        assert again["run_id"] != run["run_id"]
