"""Historical outcomes must be checked at release/expiry, even after another pause."""
from copy import deepcopy

import pytest

from services.execution.lean_runtime.intraday_settlement import parse_ts
from services.execution.lean_runtime.test_paper_parked_operator_pause import (
    NOW, load_probe, resume, world,
)


COVERED = "2026-12-02T00:30:00Z"
BEFORE = "2026-12-02T03:06:23Z"
MARKET = "2026-12-03T03:00:00Z"
CHECK = parse_ts("2026-12-03T04:00:00Z")


def replay(start, *, replacement=True):
    producer, stores, old, destination, pending = world(start, replacement=replacement)
    bindings = [old, destination] if replacement else [old]
    resume(destination)
    producer.tick(bindings, NOW)
    probe = load_probe("paper-parked-operator-pause")

    def check():
        before = {bid: deepcopy(s._decision_records) for bid, s in stores.items()}
        report = probe.check(bindings, stores.__getitem__, now=CHECK)
        assert before == {bid: s._decision_records for bid, s in stores.items()}
        return report

    assert check()["exit_code"] == 0
    destination["status"] = "paused"
    destination["metadata"]["session_admission"] = {
        "reason_code": "market_input_stale", "observed_at": MARKET, "resumed_at": None,
    }
    records = stores[old["binding_id"]]._decision_records
    return check, bindings, records, pending["decision_id"]


@pytest.mark.parametrize("start", [COVERED, BEFORE])
@pytest.mark.parametrize("clock", ["paused_at", "observed_at"])
def test_later_market_pause_preserves_resumed_outcome(start, clock):
    check, bindings, records, did = replay(start)
    admission = bindings[-1]["metadata"]["session_admission"]
    admission[clock] = admission.pop("observed_at")
    if start == COVERED:
        assert records[did + "#intraday-settlement"]["reason"] == "operator_paused"
    else:
        assert records[did + "#intraday-enqueued"]["released_at"] == NOW
    report = check()
    assert report["failures"] == []
    assert report["exit_code"] == 0
    assert [row["decision_id"] for row in report["decisions"]] == [did]
