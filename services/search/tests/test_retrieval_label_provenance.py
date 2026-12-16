"""Offline regressions for the owner-receipt boundary of retrieval evaluation."""
import json
from unittest.mock import MagicMock

import psycopg
import pytest

from services.search.evaluation import run_retrieval_eval as runner
from services.search.tests.test_retrieval_eval_minimum_cohort import _row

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
