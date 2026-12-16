"""Offline inventory checks using the formal cohort gate's isolated request fixtures."""
import io
import json

import pytest

from services.search.evaluation import replay_context, replay_rankings, run_retrieval_eval as runner
from services.search.tests.test_retrieval_eval_minimum_cohort import _row, _signed_case_file

ARGS = ["--dsn", "unused", "--persona", "owner"]


def _install_cohort(monkeypatch, rows, *, labels=None, truncated=False, duplicates=()):
    if labels is None:
        labels = {row["query_log_id"]: {"evi-long"} for row in rows}
    meta = {"queries_scanned": len(rows), "queries_truncated": truncated, "duplicate_source_event_ids": duplicates}
    monkeypatch.setattr(runner, "load_recorded_cohort", lambda *a, **kw: (rows, labels, meta))
    monkeypatch.setattr(runner.OwnerEvidenceConfig, "from_env", lambda **kw: runner.OwnerEvidenceConfig())


def _forbidden(*args, **kwargs):
    pytest.fail("inventory entered replay or scoring")


def _inventory(monkeypatch, capsys, *extra, expected_exit=0):
    with monkeypatch.context() as guard:
        for name in ("replay_batch", "score", "_evaluate", "assess_comparison"):
            guard.setattr(runner, name, _forbidden)
        guard.setattr(replay_context, "configured_signing_key", _forbidden)
        guard.setattr(replay_rankings, "prepare", _forbidden)
        guard.setattr(replay_rankings, "ReplayReadOnlyBackend", _forbidden)
        assert runner.main([*ARGS, "--inventory-only", *extra]) == expected_exit
    output = capsys.readouterr()
    assert not output.err
    return json.loads(output.out)


def test_inventory_stops_before_replay_at_threshold(monkeypatch, capsys, tmp_path):
    rows = [_row(i) for i in range(150)]
    rows[0]["replay_context"] = {"signature": "unverified-secret", "keyword_terms": ["private"]}
    rows[1]["replay_context"] = None
    rows[2]["replay_context"] = {}
    rows[3]["replay_context"] = "malformed"
    _install_cohort(monkeypatch, rows)
    path = tmp_path / "inventory.json"
    inventory = _inventory(
        monkeypatch, capsys, "--report", str(path), "--replay-contexts", str(tmp_path / "absent.json"),
        "--evidence-store", str(tmp_path / "absent.jsonl"),
    )
    assert inventory == json.loads(path.read_text()) == {
        "status": "inventory",
        "queries_scanned": 150,
        "qualified_queries": 150,
        "required_queries": 150,
        "recorded_context_queries": 1,
        "missing_context_queries": 149,
        "reasons": [],
    }


@pytest.mark.parametrize("count", [0, 149])
def test_valid_read_below_minimum_matches_formal_denominator(monkeypatch, capsys, count):
    _install_cohort(monkeypatch, [_row(i) for i in range(count)])
    inventory = _inventory(monkeypatch, capsys)
    assert inventory["status"] == "inventory"
    assert inventory["reasons"] == ["batch_below_threshold"]
    assert inventory["missing_context_queries"] == count
    assert runner.main(ARGS) == 2
    formal = json.loads(capsys.readouterr().out)
    assert inventory["qualified_queries"] == formal["comparison"]["batch_queries"] == count


def test_duplicates_scope_and_labels_match_formal_entry(monkeypatch, capsys):
    rows = [_row(i) for i in range(149)]
    rows[0]["replay_context"] = {"signature": "present"}
    rows[1]["replay_context"] = {"signature": "present"}
    rows.extend([
        _row(0, query_log_id="other-mode", retrieval_mode="semantic"),
        _row(1, query_log_id="same-mode", request_id="second"),
        _row(149, persona_id="unauthorized"),
        _row(150, tenant_id="other-tenant"),
        _row(151, origin="backfill"),
        _row(152, request_id="probe-152"),
        _row(153),
        _row(154),
    ])
    labels = {r["query_log_id"]: {"evi-long"} for r in rows}
    del labels["q153"]
    labels["q154"] = {"never-returned"}
    _install_cohort(monkeypatch, rows, labels=labels)
    inventory = _inventory(monkeypatch, capsys)
    assert runner.main(ARGS) == 2
    formal = json.loads(capsys.readouterr().out)
    assert inventory["qualified_queries"] == formal["comparison"]["batch_queries"] == 149
    assert inventory["reasons"] == ["batch_below_threshold"]
    assert inventory["recorded_context_queries"] == 0
    assert inventory["missing_context_queries"] == 149


def test_owner_citation_and_duplicate_event_beyond_limit(monkeypatch, capsys):
    rows = [
        _row(i, source_event_id=f"mtg-{i}", request_id=f"case-file-meeting-mtg-{i}", caller_decision_type="consult")
        for i in range(2)
    ]
    _install_cohort(monkeypatch, rows, labels={}, duplicates=["mtg-1"])

    def meeting(self, meeting_id):
        assert meeting_id == "mtg-0"
        return {
            "meeting_id": meeting_id,
            "tenant_id": "default",
            "case_file": _signed_case_file(
                tenant_id="default", persona_id="owner", decision_type="consult", evidence_ids=["ko-long"]
            ),
            "synthesis": {"proposals": [{"citations": ["evidence:search_excerpt:ko-long"]}]},
        }, None

    monkeypatch.setattr(runner.OwnerReceiptReader, "get_meeting", meeting)
    inventory = _inventory(monkeypatch, capsys)
    assert runner.main(ARGS) == 2
    formal = json.loads(capsys.readouterr().out)
    assert formal["label_recovery"]["totals"]["labelled_from_owner_citation"] == 1
    assert inventory["qualified_queries"] == formal["comparison"]["batch_queries"] == 1


def test_templated_cohort_and_conflicting_labels(monkeypatch, capsys):
    rows = [_row(i, query_text=f"台積電 {i} 營收") for i in range(150)]
    rows.append(dict(rows[0], query_log_id="unlabelled"))
    _install_cohort(monkeypatch, rows, labels={f"q{i}": {"evi-long"} for i in range(150)})
    inventory = _inventory(monkeypatch, capsys)
    assert inventory["qualified_queries"] == 150
    assert inventory["reasons"] == ["templated_queries", "label_mismatch"]
    assert runner.main(ARGS) == 2
    formal = json.loads(capsys.readouterr().out)
    assert "templated" in formal["reason"]
    assert formal["comparison"]["batch_queries"] == inventory["qualified_queries"]


def test_truncated_at_threshold_is_partial(monkeypatch, capsys):
    _install_cohort(monkeypatch, [_row(i) for i in range(150)], truncated=True)
    inventory = _inventory(monkeypatch, capsys, expected_exit=2)
    assert inventory["status"] == "inventory_partial"
    assert inventory["qualified_queries"] == 150
    assert inventory["reasons"] == ["cohort_truncated"]


def test_same_mode_repetitions_still_trigger_diversity_gate(monkeypatch, capsys):
    rows = [_row(i) for i in range(150)]
    rows.extend(_row(0, query_log_id=f"repeat-{i}", request_id=f"r-extra-{i}") for i in range(151))
    _install_cohort(monkeypatch, rows)
    inventory = _inventory(monkeypatch, capsys)
    assert inventory["qualified_queries"] == 150
    assert inventory["reasons"] == ["templated_queries"]


def test_owner_budget_exhaustion_is_partial(monkeypatch, capsys):
    rows = [
        _row(i, source_event_id=f"mtg-{i}", request_id=f"case-file-meeting-mtg-{i}", caller_decision_type="consult")
        for i in range(2)
    ]
    _install_cohort(monkeypatch, rows, labels={})
    config = runner.OwnerEvidenceConfig(consultation=runner.case_files.OwnerEndpoint("https://unused.invalid", ""))
    monkeypatch.setattr(runner.OwnerEvidenceConfig, "from_env", lambda **kw: config)
    monkeypatch.setattr(runner.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(b"{}"))
    inventory = _inventory(monkeypatch, capsys, "--max-owner-reads", "1", expected_exit=2)
    assert inventory["status"] == "inventory_partial"
    assert inventory["reasons"] == ["owner_reads_truncated", "batch_below_threshold"]


def test_unavailable_owner_is_not_a_clean_zero(monkeypatch, capsys):
    row = _row(0, source_event_id="mtg-0", request_id="case-file-meeting-mtg-0", caller_decision_type="consult")
    _install_cohort(monkeypatch, [row], labels={})
    inventory = _inventory(monkeypatch, capsys, expected_exit=2)
    assert inventory["status"] == "inventory_partial"
    assert inventory["reasons"] == ["owner_read_unavailable", "batch_below_threshold"]


@pytest.mark.parametrize("stage", ["load_recorded_cohort", "recover_owner_labels"])
def test_failed_read_redacts_errors_without_inventing_counts(monkeypatch, capsys, tmp_path, stage):
    _install_cohort(monkeypatch, [])

    def fail(*args, **kwargs):
        raise RuntimeError("postgresql://private:secret@example.invalid/query?persona=private")

    monkeypatch.setattr(runner, stage, fail)
    path = tmp_path / "report.json"
    report = _inventory(monkeypatch, capsys, "--report", str(path), expected_exit=2)
    assert report == json.loads(path.read_text()) == {"status": "unavailable", "reasons": ["inventory_unavailable"]}


def test_failed_report_write_does_not_print_path(monkeypatch, capsys, tmp_path):
    _install_cohort(monkeypatch, [])
    report = _inventory(monkeypatch, capsys, "--report", str(tmp_path), expected_exit=2)
    assert report == {"status": "unavailable", "reasons": ["report_write_failed"]}
