"""Offline CLI checks using the formal cohort gate's isolated request fixtures."""
import json

import pytest

from services.search.evaluation import run_retrieval_eval as runner
from services.search.tests.test_retrieval_eval_minimum_cohort import _row


def _install_cohort(monkeypatch, rows, *, labels=None, truncated=False):
    if labels is None:
        labels = {row["query_log_id"]: {"evi-long"} for row in rows}
    meta = {"queries_scanned": len(rows), "queries_truncated": truncated, "duplicate_source_event_ids": []}
    monkeypatch.setattr(runner, "load_recorded_cohort", lambda *a, **kw: (rows, labels, meta))
    monkeypatch.setattr(runner.OwnerEvidenceConfig, "from_env", lambda **kw: runner.OwnerEvidenceConfig())


def _forbidden(*args, **kwargs):
    pytest.fail("inventory entered replay or scoring")


def test_inventory_stops_before_replay_at_threshold(monkeypatch, capsys):
    rows = [_row(i) for i in range(150)]
    _install_cohort(monkeypatch, rows)
    monkeypatch.setattr(runner, "replay_batch", _forbidden)
    code = runner.main(["--inventory-only", "--dsn", "unused", "--persona", "owner"])
    assert code == 0
    assert json.loads(capsys.readouterr().out)["qualified_queries"] == 150
