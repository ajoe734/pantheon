"""Offline regressions for the owner-receipt boundary of retrieval evaluation."""
import json

import pytest

from services.search.evaluation import run_retrieval_eval as runner
from services.search.tests.test_retrieval_eval_minimum_cohort import _row

ARGS = ["--dsn", "unused", "--persona", "owner"]


def test_unattributed_manual_labels_never_qualify(monkeypatch, capsys):
    rows = [_row(i) for i in range(150)]
    meta = {"queries_scanned": 150, "queries_truncated": False, "duplicate_source_event_ids": []}
    monkeypatch.setattr(runner.OwnerEvidenceConfig, "from_env", lambda **kw: runner.OwnerEvidenceConfig())
    monkeypatch.setattr(runner, "replay_batch", lambda *a, **kw: pytest.fail("unexpected replay"))
    counts = []
    for db_labels in ({}, {r["query_log_id"]: {"evi-long"} for r in rows}):
        monkeypatch.setattr(runner, "load_recorded_cohort", lambda *a, **kw: (rows, db_labels, meta))
        assert runner.main([*ARGS, "--inventory-only"]) == 0
        counts.append(json.loads(capsys.readouterr().out)["qualified_queries"])
    assert counts == [0, 0]
    assert runner.main(ARGS) == 2
    assert json.loads(capsys.readouterr().out)["comparison"]["batch_queries"] == 0
