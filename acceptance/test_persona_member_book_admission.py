"""Release probe acceptance/probes/persona-member-book-admission (POOL-MEMBER-JOINED-AT-CARRY-20261126).

The detail below is the hosted persona detail shape read on 2026-11-26 (persona-ee7112a829d38b9135ac):
data.strategyPool.current.members[0].joined_at 2026-11-08T18:10:02Z; the memberVirtualBooks row from
services/control-plane/bff/ports/persona_pool.py with the MemberVirtualBooks snapshot as its book,
admitted_at null, since_inception false and marks 2026-11-19 to 2026-11-24. Those values are the hosted
facts; artifact ref, checksums and returns are illustrative stand-ins of the same shape.
"""
from __future__ import annotations

import copy
import os
import subprocess
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROBE = ROOT / "probes" / "persona-member-book-admission"
PID = "persona-ee7112a829d38b9135ac"
REF = "artifact-persona-paper-ee7112a829d38b9135ac-v1"
JOINED = "2026-11-08T18:10:02Z"
CHECKSUM = "sha256:" + "4" * 64

_loader = SourceFileLoader("persona_member_book_admission_probe", str(PROBE))
probe = module_from_spec(spec_from_loader(_loader.name, _loader))
_loader.exec_module(probe)

MARKS = ["2026-11-19", "2026-11-20", "2026-11-21", "2026-11-24"]
HOSTED_DETAIL = {
    "meta": {"surfaces": {"strategy_pool": {"status": "ok", "owner": "persona_owner", "reason": None},
                          "member_virtual_books": {"status": "ok", "owner": "persona_cycle_owner", "reason": None}}},
    "data": {"persona": {"id": PID, "lifecycle_state": "paper_running"}, "strategyPool": {
        "current": {"persona_id": PID, "pool_version": 7, "members": [
            {"artifact_ref": REF, "checksum": CHECKSUM, "stage": "active", "risk_weight": 1.0,
             "baseline_ref": "apv-baseline-ee71", "joined_at": JOINED}],
            "change_reason": "paper pool reweight: refused; virtual_book_high_water_history_missing"},
        "versions": [],
        "memberVirtualBooks": [{
            "artifact_ref": REF, "checksum": CHECKSUM, "stage": "active", "risk_weight": 1.0,
            "baseline_ref": "apv-baseline-ee71", "status": "ok", "reason": None,
            "book": {"binding_id": "rb-persona-ee71", "envelope_checksum": "sha256:" + "e" * 64,
                     "member_id": REF, "checksum": CHECKSUM, "artifact_id": REF, "version": "1.0.0",
                     "risk_weight": 1.0, "virtual_only": False, "bar_frequency": "1d",
                     "admitted_at": None, "since_inception": False, "marks_complete": True,
                     "dates": MARKS[1:], "returns": [0.004, -0.002, 0.003],
                     "underlyings": [{"symbol": "2330.TW", "as_of": "2026-11-24T05:30:00+00:00"}],
                     "net_of_costs": {"total_return": 0.004, "sharpe_ratio": 1.1, "max_drawdown": 0.002,
                                      "observation_count": 3, "basis": "net_taiwan_costs"},
                     "source_ref": ["recorded:" + d for d in MARKS], "as_of": "2026-11-24T05:30:00+00:00"}}]}}}
LISTING = {"data": [{"id": PID, "lifecycle_state": "paper_running"},
                    {"id": "persona-retired", "lifecycle_state": "retired"}]}


def detail(*, admitted=None, as_of="2026-11-24T05:30:00+00:00", joined=JOINED, since_inception=False,
           reason=None):
    out = copy.deepcopy(HOSTED_DETAIL)
    book = out["data"]["strategyPool"]["memberVirtualBooks"][0]["book"]
    book["admitted_at"], book["as_of"] = admitted, as_of
    book["since_inception"] = since_inception
    if reason:
        book["since_inception_reason"] = reason
    book["underlyings"][0]["as_of"] = as_of
    out["data"]["strategyPool"]["current"]["members"][0]["joined_at"] = joined
    return out


def run(persona_detail, calls=None, build_time="2099-01-01T00:00:00Z"):
    def fetch(path):
        if calls is not None:
            calls.append(path)
        if path == "/bff/version":  # never needed; a far-future build_time proves it is not the anchor
            return {"service": "operator-bff", "build_time": build_time}
        if path.startswith("/bff/personas?"):
            return LISTING
        assert path == f"/bff/personas/{PID}", path  # the retired persona is never read
        return persona_detail
    return probe.run(fetch)


AFTER = "2026-12-04T23:35:09+00:00"


def test_probe_is_executable_with_owner_header():
    assert os.access(PROBE, os.X_OK)
    assert "# acceptance-owner: POOL-MEMBER-JOINED-AT-CARRY-20261126" in PROBE.read_text().splitlines()[1]


def test_fixed_instant_and_source_are_cited_and_no_wall_clock_is_used():
    text = PROBE.read_text()
    assert probe.FIXED_INSTANT.isoformat() == "2026-11-27T04:33:30+00:00"
    assert "8101210159" in text and "45935529622" in text and "2be8b4be6" in text
    assert "datetime.now" not in text and "time.time" not in text and "/bff/version" not in text.split('"""')[2]


def test_hosted_shape_marked_before_the_fixed_instant_is_skipped_and_not_judged():
    calls = []
    report = run(HOSTED_DETAIL, calls)
    assert report["skipped"] is True and report["reason"] == "no_member_book_marked_after_fixed_instant"
    assert report["passed"] is False and report["books_checked"] == 0
    assert calls == ["/bff/personas?page_size=200", f"/bff/personas/{PID}"]


def test_build_time_later_than_every_mark_still_judges_the_books():
    report = run(detail(admitted=JOINED, as_of=AFTER, since_inception=True), build_time="2026-12-04T23:45:35Z")
    assert report["passed"] is True and report["books_checked"] == 1 and report["results"] == {PID: "ok"}


def test_book_marked_after_the_fixed_instant_without_admission_fails():
    report = run(detail(as_of=AFTER))
    assert report["passed"] is False and report["skipped"] is False and report["books_checked"] == 1
    # Changed assertion (MEMBER-BOOK-ADMISSION-GAP-FILL-20261126): the same book also has since_inception
    # false in the hosted fixture, which the probe reports after the admission failure.
    assert report["failed"][PID] == [f"admitted_at_not_joined_at:{REF}:admitted_at=None:joined_at={JOINED}",
                                     f"book_not_since_inception:{REF}:reason=None"]


def test_book_marked_after_the_fixed_instant_with_another_admission_fails():
    report = run(detail(admitted="2026-11-19T05:30:00Z", as_of=AFTER))
    assert report["results"] == {PID: "failed"}


def test_book_marked_after_the_fixed_instant_with_the_member_joined_at_passes():
    report = run(detail(admitted=JOINED, as_of=AFTER, since_inception=True))
    assert report["passed"] is True and report["results"] == {PID: "ok"} and report["failed"] == {}


def test_book_with_the_admission_but_not_since_inception_fails_naming_the_reason():
    reason = "admission_gap_unfilled:admission_replay_unavailable:daily_bars_reader_unavailable"
    report = run(detail(admitted=JOINED, as_of=AFTER, reason=reason))
    assert report["passed"] is False and report["skipped"] is False and report["books_checked"] == 1
    assert report["failed"][PID] == [f"book_not_since_inception:{REF}:reason={reason}"]


def test_book_marked_before_the_fixed_instant_is_not_judged_even_if_failing():
    report = run(detail(admitted=None, as_of="2026-11-27T04:33:30+00:00"))
    assert report["skipped"] is True and report["books_checked"] == 0 and report["failed"] == {}


def test_stale_book_is_named_and_neither_failed_nor_counted():
    two = detail(admitted=JOINED, as_of=AFTER, since_inception=True)
    rows = two["data"]["strategyPool"]["memberVirtualBooks"]
    stale = copy.deepcopy(rows[0])
    stale["artifact_ref"] = "artifact-stale"
    stale["book"].update(admitted_at=None, since_inception=False, as_of="2026-12-01T05:30:00+00:00")
    stale["book"]["underlyings"][0]["as_of"] = "2026-12-01T05:30:00+00:00"
    rows.append(stale)
    two["data"]["strategyPool"]["current"]["members"].append(
        {"artifact_ref": "artifact-stale", "stage": "active", "joined_at": JOINED})
    report = run(two)
    assert report["passed"] is True and report["books_checked"] == 1 and report["failed"] == {}
    assert report["stale"] == [f"{PID}:artifact-stale:newest_mark=2026-12-01T05:30:00+00:00"]


def test_unavailable_book_row_is_not_a_pass():
    unavailable = detail(as_of=AFTER)
    row = unavailable["data"]["strategyPool"]["memberVirtualBooks"][0]
    row.update(status="unavailable", book=None, reason="member_book_missing_incomplete_or_mismatched")
    assert run(unavailable)["skipped"] is True


def test_missing_credentials_skip_without_network():
    env = {k: v for k, v in os.environ.items() if not k.startswith("ACCEPTANCE_")}
    env.update(ACCEPTANCE_BFF_URL="http://127.0.0.1:9", ACCEPTANCE_VIEWER_CLIENT_ID="viewer")
    done = subprocess.run([sys.executable, str(PROBE)], env=env, capture_output=True, text=True, timeout=30)
    assert done.returncode == 77 and "ACCEPTANCE_VIEWER_CLIENT_SECRET" in done.stdout


def test_unreachable_bff_fails_without_leaking_secret():
    env = {k: v for k, v in os.environ.items() if not k.startswith("ACCEPTANCE_")}
    env.update(ACCEPTANCE_BFF_URL="http://127.0.0.1:9", ACCEPTANCE_VIEWER_CLIENT_ID="viewer",
               ACCEPTANCE_VIEWER_CLIENT_SECRET="s3cret-value")
    done = subprocess.run([sys.executable, str(PROBE)], env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 1 and "s3cret-value" not in done.stdout + done.stderr
