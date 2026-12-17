"""Offline failure reports must never copy exception text into evaluation evidence."""
import json
from types import SimpleNamespace

import pytest

from services.search.evaluation import replay_rankings, run_retrieval_eval as runner
from services.search.tests.test_retrieval_eval_minimum_cohort import (
    KEY, _install_cited_cohort, _row, _signed_context,
)

MARKER = "SYNTHETIC_ONLY_731"


def _fail(*args, **kwargs):
    raise RuntimeError(MARKER)


def _failed_report(capsys, tmp_path, *args):
    path = tmp_path / "report.json"
    assert runner.main(["--dsn", "unused", *args, "--report", str(path)]) == 2
    output = capsys.readouterr()
    assert not output.err
    assert path.read_text(encoding="utf-8") == output.out
    assert MARKER not in output.out
    report = json.loads(output.out)
    assert report["accepted"] is False
    if "comparison" in report:
        assert report["comparison"]["status"] == "incomplete"
        assert report["comparison"]["metrics"] == []
    return report


@pytest.mark.parametrize("stage,reason", [
    ("load_recorded_cohort", "cohort_read_unavailable"),
    ("recover_owner_labels", "label_recovery_unavailable"),
])
def test_read_failure(monkeypatch, capsys, tmp_path, stage, reason):
    _install_cited_cohort(monkeypatch, [])
    monkeypatch.setattr(runner, stage, _fail)
    report = _failed_report(capsys, tmp_path)
    assert report["status"] == "unavailable" and report["reason"] == reason
    assert "comparison" not in report and "label_recovery" not in report


def test_report_write_failure(monkeypatch, capsys, tmp_path):
    _install_cited_cohort(monkeypatch, [])
    path = tmp_path / MARKER / "report.json"
    assert runner.main(["--dsn", "unused", "--report", str(path)]) == 2
    output = capsys.readouterr()
    assert not output.err and MARKER not in output.out
    report = json.loads(output.out)
    assert report["status"] == "unavailable" and report["accepted"] is False
    assert report["reason"] == "report_write_failed"


@pytest.fixture
def cohort(monkeypatch):
    rows = [_row(i) for i in range(runner.MIN_QUERIES)]
    _install_cited_cohort(monkeypatch, rows)
    for row in rows:
        row["replay_context"] = _signed_context(row)
    monkeypatch.setenv(replay_rankings.SIGNING_KEY_ENV, KEY.decode())
    monkeypatch.setenv("SEARCH_EVIDENCE_BACKEND", "jsonl")
    monkeypatch.setattr(runner, "_evaluate", lambda samples: {"queries": len(samples)})
    return rows


def test_invalid_recorded_timestamp(capsys, tmp_path, cohort):
    cohort[0]["recorded_at"] = MARKER
    report = _failed_report(capsys, tmp_path, "--persona", "owner")
    assert report["status"] == "comparison_incomplete" and not report["replay"]
    refusal = next(m for m in report["comparison"]["missing"] if m["reason"] == "access_context_invalid")
    assert refusal["query_log_ids"] == ["q0"]


def test_context_read_failure(capsys, tmp_path, cohort):
    report = _failed_report(capsys, tmp_path, "--persona", "owner", "--replay-contexts", str(tmp_path / MARKER))
    assert report["status"] == "unavailable" and report["reason"] == "access_context_unavailable"


@pytest.mark.parametrize("stage,reason", [
    ("scope", "candidate_scope_unavailable"),
    ("mode", "mode_unavailable"),
    ("score", "scoring_unavailable"),
])
def test_replay_and_score_failures(monkeypatch, capsys, tmp_path, cohort, stage, reason):
    store = tmp_path / "empty.jsonl"
    store.touch()
    backend = SimpleNamespace(embedding_engine=SimpleNamespace(model_name="offline"))
    monkeypatch.setattr(replay_rankings, "ReplayReadOnlyBackend", lambda dsn: backend)
    monkeypatch.setattr(replay_rankings, "_authorized_scope",
                        _fail if stage == "scope" else lambda *args: ({"obj": "event"}, None))

    def rank(mode, *args, **kwargs):
        if stage == "mode" and mode == "dense":
            raise RuntimeError(MARKER)
        return ["obj"], 1.0

    monkeypatch.setattr(replay_rankings, "_rank", rank)
    if stage == "score":
        monkeypatch.setattr(runner, "_evaluate", _fail)
    report = _failed_report(capsys, tmp_path, "--persona", "owner", "--evidence-store", str(store))
    refusal = next(m for m in report["comparison"]["missing"] if m["reason"] == reason)
    if stage == "score":
        assert report["status"] == "unavailable" and report["reason"] == reason
        assert len(report["replay"]) == 5 * len(cohort)
    else:
        assert report["status"] == "comparison_incomplete" and refusal["rows"] == len(cohort)
        if stage == "mode":
            assert refusal["mode"] == "dense"
            assert {r["mode"] for r in report["replay"]} == set(runner.COMPARISON_MODES) - {"dense"}
        else:
            assert not report["replay"]


def test_comparison_drops_free_text_but_keeps_contract_detail():
    refusal = {"reason": "mode_unavailable", "mode": "keyword_fallback", "query_log_ids": ["q0"]}
    contract = "keyword_terms_require_postgres_retrieval"
    comparison, _ = runner.assess_comparison([], {}, refusals=[
        {**refusal, "detail": MARKER},
        {**refusal, "detail": contract},
    ])
    assert MARKER not in json.dumps(comparison)
    missing = next(m for m in comparison["missing"] if m["reason"] == "mode_unavailable")
    assert missing["detail"] == [contract]
    assert missing["mode"] == "keyword_fallback" and missing["query_log_ids"] == ["q0"]


@pytest.mark.parametrize("field", ["context", "filters"])
def test_unknown_context_fields_are_not_echoed(capsys, tmp_path, cohort, field):
    entry = cohort[0]["replay_context"]
    target = entry if field == "context" else entry["filters"]
    target[MARKER] = True
    report = _failed_report(capsys, tmp_path, "--persona", "owner")
    assert report["status"] == "comparison_incomplete" and not report["replay"]
    assert any(m["reason"] == "access_context_invalid" for m in report["comparison"]["missing"])
