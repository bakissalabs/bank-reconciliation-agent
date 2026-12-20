import json
from decimal import Decimal
from pathlib import Path

import pytest

from conftest import Oracle, answer
from reconciliation.dataset.generator import Dataset
from reconciliation.evaluation import score
from reconciliation.llm import bench
from reconciliation.llm.cases import Case, build_cases, parse_answer
from reconciliation.llm.providers import Spec
from reconciliation.llm.replay import MissingReplayError, Recorded
from reconciliation.matching import greedy_match, match

DATA = Path(__file__).resolve().parent.parent / "data" / "synthetic"


def _cases(dataset: Dataset) -> list[Case]:
    return build_cases(dataset.invoices, dataset.lines, match(dataset.invoices, dataset.lines))


def test_cases_cover_the_ambiguous_lines_with_the_answer(dataset: Dataset) -> None:
    cases = _cases(dataset)
    truth = {t.line_id: t for t in dataset.truth}
    assert len(cases) == 31
    for case in cases:
        expected = {a.invoice_id for a in truth[case.line_id].allocations}
        assert expected <= set(case.candidate_ids)
        assert json.loads(case.prompt())["line"]["id"] == case.line_id
    # Monthly payments of one customer see each other, in order.
    recurring = [c for c in cases if truth[c.line_id].category == "recurring"]
    last = json.loads(recurring[-1].prompt())["other_unsettled_lines"]
    assert [r["position"] for r in last if r["amount"] == str(recurring[-1].amount)] == [
        "earlier than this line",
        "earlier than this line",
    ]


def test_parse_answer_checks_what_the_model_says(dataset: Dataset) -> None:
    case = _cases(dataset)[0]
    invoice = case.candidate_ids[0]
    amount = float(case.amount)

    ok = parse_answer(case, answer("match", [(invoice, amount)]))
    assert ok.verdict == "match"
    assert ok.invoice_ids == {invoice}
    assert ok.allocations[0].amount == case.amount

    assert parse_answer(case, answer("no_invoice", [], 2.0)).confidence == 1.0
    for bad in (
        "not json",
        answer("match", [("INV-999", amount)]),
        answer("match", [(invoice, amount - 2)]),
        answer("match", [(invoice, amount + 0.01)]),
        answer("match", [(invoice, amount / 2), (invoice, amount / 2)]),
        answer("match", []),
        answer("maybe", []),
    ):
        proposal = parse_answer(case, bad)
        assert proposal.verdict == "unsure"
        assert proposal.allocations == ()
        assert proposal.explanation


def test_a_customer_rounding_up_leaves_a_gap(dataset: Dataset) -> None:
    truth = {t.line_id: t for t in dataset.truth}
    rounding = [c for c in _cases(dataset) if truth[c.line_id].category == "rounding"]
    case = next(c for c in rounding if c.amount > c.open_balances[c.candidate_ids[0]])
    invoice = case.candidate_ids[0]
    open_balance = float(case.open_balances[invoice])
    assert parse_answer(case, answer("match", [(invoice, open_balance)])).verdict == "match"
    over = parse_answer(case, answer("match", [(invoice, float(case.amount))]))
    assert over.verdict == "unsure"
    assert "open balance" in over.explanation


def test_greedy_rules_pay_duplicates_twice(dataset: Dataset) -> None:
    greedy = score(greedy_match(dataset.invoices, dataset.lines), dataset.truth)
    assert greedy.wrong == 4
    assert {e["category"] for e in greedy.errors} == {"duplicate"}
    assert score(match(dataset.invoices, dataset.lines), dataset.truth).wrong == 0


def test_recorded_answers_replay_without_the_model(
    dataset: Dataset, oracle: Oracle, tmp_path: Path
) -> None:
    prompts = {c.line_id: c.prompt() for c in _cases(dataset)}
    with pytest.raises(MissingReplayError):
        Recorded(oracle.spec, "replay", directory=tmp_path).complete(prompts)

    recorded = Recorded(oracle.spec, "record", lambda: oracle, directory=tmp_path, prune=True)
    first = recorded.complete(prompts)
    assert oracle.calls == 1
    assert len(recorded.calls) == len(prompts)
    again = Recorded(oracle.spec, "record", lambda: oracle, directory=tmp_path).complete(prompts)
    assert oracle.calls == 1
    assert Recorded(oracle.spec, "replay", directory=tmp_path).complete(prompts) == first == again

    # Recording a subset keeps the other answers; pruning drops those no longer asked.
    one = dict(list(prompts.items())[:1])
    Recorded(oracle.spec, "record", lambda: oracle, directory=tmp_path).complete(one)
    assert Recorded(oracle.spec, "replay", directory=tmp_path).complete(prompts) == first
    Recorded(oracle.spec, "record", lambda: oracle, directory=tmp_path, prune=True).complete(one)
    with pytest.raises(MissingReplayError):
        Recorded(oracle.spec, "replay", directory=tmp_path).complete(prompts)

    # Another model, or other parameters, never reuse a recording.
    other = Spec("local", "qwen4", {"temperature": 1})
    with pytest.raises(MissingReplayError):
        Recorded(other, "replay", directory=tmp_path).complete(one)


def test_bench_scores_proposals(oracle: Oracle) -> None:
    prepared = bench.prepare(DATA)["camt.053"]
    replies = oracle.complete({c.line_id: c.prompt() for c in prepared.cases})
    run = bench.run_one(oracle.spec, prepared, replies)
    assert (run.correct, run.wrong, run.unsure) == (31, 0, 0)
    assert run.sent_to_model == 31
    assert run.model_share == 0.155
    assert run.greedy_wrong == run.errors_avoided == 4
    assert run.written_errors_reviewed == run.written_errors_unreviewed == 0
    # Every line that settles an invoice ends up settled once proposals are approved.
    assert run.reviewed_lettering == 1.0
    assert run.cost_usd == 0
    assert run.input_tokens == 3100
    assert "| Errors avoided against greedy rules | 4 |" in bench.report_markdown("x", [run])


def test_recorded_report_is_current() -> None:
    runs = bench.bench(DATA, ["local"])
    assert [r.statement for r in runs] == ["camt.053", "CSV"]
    assert all(r.wrong == 0 for r in runs)
    assert runs[0].reviewed_lettering > runs[0].rules_lettering
    assert sum(r.cost_usd for r in runs) == 0
    assert Decimal(str(runs[0].model_share)) == Decimal("0.155")
