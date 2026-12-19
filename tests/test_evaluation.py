from decimal import Decimal
from pathlib import Path

import pytest

from reconciliation import cli
from reconciliation.dataset.generator import TruthLine
from reconciliation.evaluation import outcome, score
from reconciliation.matching import Decision
from reconciliation.models import Allocation

ROOT = Path(__file__).resolve().parent.parent


def truth(*invoices: str) -> TruthLine:
    category = "exact_reference" if invoices else "no_invoice"
    return TruthLine("L", category, tuple(Allocation(i, Decimal(1)) for i in invoices))


def matched(*invoices: str) -> Decision:
    return Decision("L", "matched", "r", "", tuple(Allocation(i, Decimal(1)) for i in invoices))


@pytest.mark.parametrize(
    ("decision", "expected", "result"),
    [
        (matched("A"), truth("A"), "correct"),
        (matched("A"), truth("B"), "wrong"),
        (matched("A"), truth("A", "B"), "wrong"),
        (matched("A"), truth(), "wrong"),
        (Decision("L", "ambiguous", "r", ""), truth("A"), "review"),
        (Decision("L", "unmatched", "r", ""), truth("A"), "missed"),
        (Decision("L", "unmatched", "r", ""), truth(), "rejected"),
    ],
)
def test_outcome(decision: Decision, expected: TruthLine, result: str) -> None:
    assert outcome(decision, expected) == result


def test_score_rejects_mismatched_lines() -> None:
    with pytest.raises(ValueError, match="different lines"):
        score([matched("A")], [TruthLine("other", "no_invoice", ())])


def test_committed_report_is_up_to_date(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(ROOT)
    assert cli.main(["measure", "--check"]) == 0
