"""Offline regressions for the owner-receipt boundary of retrieval evaluation."""
import json
from unittest.mock import MagicMock

import psycopg
import pytest

from services.search.evaluation import run_retrieval_eval as runner
from services.search.tests.test_retrieval_eval_minimum_cohort import (
    _install_meetings, _meeting_request, _row,
)

ARGS = ["--dsn", "unused", "--persona", "owner"]


def _database(monkeypatch, rows, manual_labels):
    """Exercise the real RLS loader, including any attempt to read manual annotations."""
    connect = MagicMock()
    cur = connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
    statements = []

    def execute(sql, params=()):
        statements.append(sql)
        if "FROM retrieval_query_labels" in sql:
            cur.fetchall.return_value = manual_labels
        elif "GROUP BY source_event_id" in sql:
            cur.fetchall.return_value = []
        elif "FROM retrieval_query_log" in sql:
            cur.fetchall.return_value = rows

    cur.execute.side_effect = execute
    monkeypatch.setattr(psycopg, "connect", connect)
    monkeypatch.setattr(runner.OwnerEvidenceConfig, "from_env", lambda **kw: runner.OwnerEvidenceConfig())
    return statements


def _no_replay(*args, **kwargs):
    pytest.fail("unexpected replay")


@pytest.mark.parametrize("annotated", [False, True])
def test_unattributed_manual_labels_never_qualify(monkeypatch, capsys, annotated):
    rows = [_row(i) for i in range(150)]
    manual = [{"query_log_id": r["query_log_id"], "source_event_id": "evi-long"} for r in rows]
    statements = _database(monkeypatch, rows, manual if annotated else [])
    monkeypatch.setattr(runner, "replay_batch", _no_replay)
    assert runner.main([*ARGS, "--inventory-only"]) == 0
    inventory = json.loads(capsys.readouterr().out)
    assert inventory["queries_scanned"] == 150
    assert runner.main(ARGS) == 2
    formal = json.loads(capsys.readouterr().out)
    assert inventory["qualified_queries"] == formal["comparison"]["batch_queries"] == 0
    assert formal["label_recovery"]["by_caller_path"]["unattributed"]["excluded_by_reason"] == {
        "missing_attribution": 150
    }
    assert runner.load_recorded("unused", "default", ["owner"])[1] == {}
    assert "SET TRANSACTION READ ONLY" in statements
    assert "SET LOCAL ROLE pantheon_retrieval" in statements
    assert not any("retrieval_query_labels" in sql for sql in statements)


@pytest.mark.parametrize("valid", [149, 150])
def test_manual_label_cannot_supply_last_receipt(monkeypatch, capsys, valid):
    rows = [_row(i, **_meeting_request(i), returned_ids=["ko-long", "ko-other"],
                 returned_source_event_ids=["evi-long", "manual"]) for i in range(150)]
    manual = [{"query_log_id": r["query_log_id"], "source_event_id": "manual"} for r in rows]
    statements = _database(monkeypatch, rows, manual)
    _install_meetings(monkeypatch, {i: {"ko-long"} for i in range(valid)})
    expected = {f"q{i}": {"evi-long"} for i in range(valid)}
    assert runner.load_recorded("unused", "default", ["owner"])[1] == expected
    assert runner.main([*ARGS, "--inventory-only"]) == 0
    inventory = json.loads(capsys.readouterr().out)
    assert inventory["reasons"] == (["batch_below_threshold"] if valid == 149 else [])
    replayed = []

    def replay(rows, labels, **kwargs):
        replayed.append(labels)
        return [], []

    monkeypatch.setattr(runner, "replay_batch", replay)
    monkeypatch.setattr(runner, "_evaluate", lambda samples: {})
    assert runner.main(ARGS) == 2  # No rankings supplied by the replay spy.
    formal = json.loads(capsys.readouterr().out)
    assert inventory["qualified_queries"] == formal["comparison"]["batch_queries"] == valid
    assert formal["label_recovery"]["totals"]["labelled_from_owner_citation"] == valid
    assert replayed == ([expected] if valid == 150 else [])
    assert not any("retrieval_query_labels" in sql for sql in statements)


def test_wrong_scope_event_request_or_source_cannot_qualify(monkeypatch):
    rows = [_row(i, **_meeting_request(i)) for i in range(10)]
    meetings = _install_meetings(monkeypatch, {i: {"ko-long"} for i in range(10)})
    meetings["mtg-0"]["tenant_id"] = "other"
    meetings["mtg-1"]["case_file"]["subject"]["persona_id"] = "other"
    meetings["mtg-2"]["meeting_id"] = "mtg-wrong"
    meetings["mtg-3"]["case_file"]["groups"]["evidence"]["search_request_id"] = "wrong"
    rows[4]["request_id"] = "wrong"
    rows[5]["returned_ids"] = ["never-cited"]
    rows[6]["returned_source_event_ids"] = []
    rows[7]["caller_decision_type"] = "weight_change"
    rows[8].update(_meeting_request(9))
    labels, recovery = runner.recover_owner_labels(rows, tenant_id="default", personas=["owner"])
    assert labels == {}
    assert recovery["totals"]["excluded"] == len(rows)
    assert recovery["by_caller_path"]["meeting"]["excluded_by_reason"] == {
        "unverified_scope": 2,
        "unverified_request_binding": 3,
        "cited_item_not_in_returned_results": 1,
        "no_returned_results": 1,
        "duplicate_requests_for_event": 2,
    }
