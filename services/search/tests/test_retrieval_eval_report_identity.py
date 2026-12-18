"""Formal report attribution and exposure bias on isolated owner-cited queries."""
import json

import pytest

from services.search.evaluation import replay_rankings, run_retrieval_eval as runner
from services.search.tests.test_retrieval_eval_minimum_cohort import (
    KEY, _SpyIndex, _corpus, _install_cited_cohort, _row, _signed_context,
)

TASK_ID = "RETRIEVAL-MODEL-EVAL-REAL-QUERIES-20261113"
ARGS = ["--dsn", "unused", "--persona", "owner"]


def _report(capsys, path, args, expected_exit):
    assert runner.main([*args, "--report", str(path)]) == expected_exit
    output = capsys.readouterr()
    assert not output.err
    assert path.read_text(encoding="utf-8") == output.out
    return json.loads(output.out)


@pytest.mark.parametrize("signed", [True, False])
def test_comparison_discloses_label_bias(monkeypatch, capsys, tmp_path, signed):
    rows = [_row(i) for i in range(runner.MIN_QUERIES)]
    _install_cited_cohort(monkeypatch, rows)
    if signed:
        for row in rows:
            row["replay_context"] = _signed_context(row)
    store = tmp_path / "evidence.jsonl"
    repository = _corpus(store)
    monkeypatch.setenv(replay_rankings.SIGNING_KEY_ENV, KEY.decode())
    monkeypatch.setenv("SEARCH_EVIDENCE_BACKEND", "jsonl")
    monkeypatch.setattr(replay_rankings, "lexical_text", str)
    monkeypatch.setattr(replay_rankings, "ReplayReadOnlyBackend", lambda dsn: _SpyIndex(repository))
    monkeypatch.setattr(runner, "_evaluate", lambda samples: {"queries": len(samples)})

    report = _report(capsys, tmp_path / "report.json", [*ARGS, "--evidence-store", str(store)], 0 if signed else 2)
    assert report["task_id"] == TASK_ID
    assert report["accepted"] is False
    comparison = report["comparison"]
    bias = comparison["label_bias"]
    assert "returned" in bias and "cited" in bias and "helped" in bias
    assert "unexposed" in bias and "unjudged" in bias
    assert "favor" in bias and "served ranking" in bias
    if signed:
        assert report["status"] == "comparison_complete_pending_independent_review"
        assert comparison["status"] == "complete"
        assert [m["mode"] for m in comparison["metrics"]] == list(runner.COMPARISON_MODES)
    else:
        assert report["status"] == "comparison_incomplete"
        assert comparison["status"] == "incomplete"
        assert comparison["metrics"] == []
        assert any(m["reason"] == "access_context_unavailable" for m in comparison["missing"])


def test_missing_dsn(capsys, tmp_path):
    assert _report(capsys, tmp_path / "report.json", ["--dsn", ""], 2) == {
        "task_id": TASK_ID, "accepted": False, "status": "unavailable",
        "reason": "No retrieval database DSN configured",
    }


def test_report_write_failure(monkeypatch, capsys, tmp_path):
    _install_cited_cohort(monkeypatch, [_row(0)])
    path = tmp_path / "missing" / "report.json"
    assert runner.main([*ARGS, "--report", str(path)]) == 2
    assert not path.exists()
    assert json.loads(capsys.readouterr().out) == {
        "task_id": TASK_ID, "accepted": False, "status": "unavailable",
        "reason": "report_write_failed",
    }


def test_inventory_remains_aggregate_only(monkeypatch, capsys, tmp_path):
    _install_cited_cohort(monkeypatch, [_row(0)])
    assert _report(capsys, tmp_path / "inventory.json", [*ARGS, "--inventory-only"], 0) == {
        "status": "inventory", "queries_scanned": 1, "qualified_queries": 1,
        "required_queries": 150, "recorded_context_queries": 0, "missing_context_queries": 1,
        "reasons": ["batch_below_threshold"],
    }
