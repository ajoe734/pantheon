"""Focused native-record tests for INTRADAY-HOSTED-ACCEPTANCE-20261111-DEV-2.

Reproduces and verifies the four RC2 false refusals of unmodified native
records (plus thorough negative counterexamples) using isolated offline
fixtures built from the real IntradayStore, intraday_reconcile,
intraday_snapshot_projection, and LatestMarketSnapshotStore modules.
Nothing here is hosted evidence.
"""
import contextlib
import copy
import gzip
import importlib.util
import io
import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from acceptance import intraday_hosted as probe
from acceptance.test_intraday_hosted import (
    CFG,
    CHAIN,
    D,
    HOST,
    LIVE_OBS,
    NOW_TS,
    RECDIR,
    RECDIR_REL,
    SNAP,
    STORE_CLOCK,
    STORE_PATH,
    SYMBOL,
    T,
    add_day,
    bars,
    both,
    both_lineage,
    chain_edit,
    edit,
    memoized_unchanged_days,
    official,
    passed,
    reason,
    rebind,
    run,
    write,
)
from services.source_ingestion.connectors.finmind_taiwan import FinMindTaiwanKBarAdapter, _stable_hash
from services.source_ingestion.intraday_backfill import BackfillReport, _store_result
from services.source_ingestion.intraday_reconcile import (
    OfficialDaily,
    OfficialRow,
    VolumeComponent,
    read_reconciled_rows,
    read_record,
    readmit_after_refetch,
    reconcile_day,
    reconcile_symbol_day,
    record_waiver,
)
from services.source_ingestion.intraday_store import IntradayStore, _canonical, _sha256
from services.source_ingestion.requirement_state import LatestMarketSnapshotStore


# ------------------------------------------------------------------ shared helpers
def make_pcb_only(root):
    """Strip optional persona_id from decision and both decision_out copies, matching paper_signal_producer."""
    chain_edit(root, "decision.json", lambda v: v["metadata"].pop("persona_id", None))
    for name in ("pending.json", "settlement.json"):
        chain_edit(root, name, lambda v: v["decision_out"]["metadata"].pop("persona_id", None))


def make_persona_only(root):
    """Strip persona_capital_binding_id while keeping persona_id (used to reject arbitrary PCB)."""
    chain_edit(root, "decision.json", lambda v: v["metadata"].pop("persona_capital_binding_id", None))
    for name in ("pending.json", "settlement.json"):
        chain_edit(root, name, lambda v: v["decision_out"]["metadata"].pop("persona_capital_binding_id", None))


def rebind_native_lifecycle(root, *, release_persona_top=None, release_persona_meta="persona-A", **release):
    """Attach a settlement.json release_binding shaped like PaperSignalProducer._lifecycle_binding."""
    chain_edit(root, "decision.json", lambda v: v["metadata"].update(runtime_id="rt-A", capital_pool_id="pool-A"))
    rel = {
        "binding_id": "bind-2",
        "tenant_id": "tenant-A",
        "persona_capital_binding_id": "pcb-A",
        "runtime_id": "rt-A",
        "capital_pool_id": "pool-A",
        "deployment_mode": "paper",
        "metadata": {},
        **release,
    }
    if release_persona_top is not None:
        rel["persona_id"] = release_persona_top
    if release_persona_meta is not None:
        rel["metadata"]["persona_id"] = release_persona_meta

    def put(v):
        v.update(
            retired_binding_id="bind-1",
            replacement_binding_id="bind-2",
            retired_at="2026-11-11T09:30:00+08:00",
            target_open_before_retirement=True,
            release_binding=rel,
        )

    chain_edit(root, "settlement.json", put)


def raw_kbar_envelope(symbol, day, *, fetched, rows=None):
    rows = rows if rows is not None else bars(symbol, day)
    raw_rows = [
        {
            "stock_id": symbol,
            "date": day,
            "minute": b["bar_start"][11:19],
            "open": b["open"],
            "high": b["high"],
            "low": b["low"],
            "close": b["close"],
            "volume": b["volume"],
        }
        for b in rows
    ]
    return {
        "dataset": "TaiwanStockKBar",
        "symbol": symbol,
        "session_date": day,
        "fetched_at": fetched,
        "response_content_hash": _stable_hash({"rows": raw_rows}),
        "raw_row_count": len(raw_rows),
        "raw_rows": raw_rows,
    }


def add_readmitted_day(
    store,
    symbol,
    day,
    *,
    quarantine_time=None,
    refetch_time=None,
    resolve_time=None,
    official_market=None,
):
    """Quarantine a bad initial fetch and recover it via real readmit_after_refetch."""
    q_ts = datetime.fromisoformat(quarantine_time or f"{day}T09:00:00+00:00")
    rf_ts = refetch_time or f"{day}T09:30:00+00:00"
    res_ts = datetime.fromisoformat(resolve_time or f"{day}T10:00:00+00:00")
    bad_rows = bars(symbol, day)
    bad_rows[-1]["close"] = 120.0
    init_env = raw_kbar_envelope(symbol, day, fetched=f"{day}T08:00:00Z", rows=bad_rows)
    orig_clock = store.clock
    store.clock = lambda: q_ts
    try:
        store.put_symbol_day(symbol, day, [{**b, "fetched_at": f"{day}T08:00:00Z"} for b in bad_rows], raw_envelope=init_env)
        off_row = official(symbol, day)
        if official_market is not None:
            off_row = replace(off_row, market=official_market)
        off = OfficialDaily([off_row], [day])
        q_res = reconcile_symbol_day(store, off, symbol, day, CFG, clock=lambda: q_ts)
        assert q_res.outcome == "fail"

        good_rows = [{**b, "fetched_at": rf_ts} for b in bars(symbol, day)]
        refetch_env = raw_kbar_envelope(symbol, day, fetched=rf_ts)
        store.clock = lambda: res_ts
        res = readmit_after_refetch(
            store,
            off,
            symbol,
            day,
            good_rows,
            CFG,
            raw_envelope=refetch_env,
            clock=lambda: res_ts,
        )
    finally:
        store.clock = orig_clock
    assert res.outcome == "pass", res
    return off, res, res_ts


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    from acceptance.test_intraday_hosted import build

    return build(tmp_path_factory.mktemp("native_receipts"))


@pytest.fixture
def root(base, tmp_path):
    import shutil

    target = tmp_path / "r"
    shutil.copytree(base, target)
    return target


# ------------------------------------------------------------------ Case 1: PCB-only decision + binding replacement
def test_rc2_case1_pcb_only_decision_with_lifecycle_release_binding_passes(root):
    make_pcb_only(root)
    rebind_native_lifecycle(root, release_persona_top=None, release_persona_meta="persona-A")
    report = run(root)
    assert report["verdict"] == "passed" and report["exit_code"] == 0, report


@pytest.mark.parametrize("top,meta", [("persona-A", None), ("persona-A", "persona-A")])
def test_pcb_only_decision_with_top_or_matching_release_persona_passes(root, top, meta):
    make_pcb_only(root)
    rebind_native_lifecycle(root, release_persona_top=top, release_persona_meta=meta)
    assert passed(run(root))


def test_release_binding_conflicting_top_and_meta_persona_is_rejected(root):
    make_pcb_only(root)
    rebind_native_lifecycle(root, release_persona_top="persona-A", release_persona_meta="persona-B")
    assert reason(run(root))["reason"] == "release_binding_other_persona"


@pytest.mark.parametrize("bad_persona", ["", "   ", " persona-A "])
def test_release_binding_blank_or_padded_persona_is_rejected(root, bad_persona):
    make_pcb_only(root)
    rebind_native_lifecycle(root, release_persona_top=None, release_persona_meta=bad_persona)
    assert reason(run(root))["reason"] == "release_binding_other_persona"


def test_pcb_only_decision_release_binding_pcb_or_tenant_conflict_is_rejected(root):
    make_pcb_only(root)
    rebind_native_lifecycle(root, persona_capital_binding_id="pcb-B")
    assert reason(run(root))["reason"] == "release_binding_other_persona"
    rebind_native_lifecycle(root, tenant_id="tenant-B")
    assert reason(run(root))["reason"] == "release_binding_other_tenant"
    rebind_native_lifecycle(root, metadata={"persona_id": "persona-A", "tenant_id": "tenant-B"})
    assert reason(run(root))["reason"] == "release_binding_other_tenant"


def test_decision_without_pcb_cannot_accept_arbitrary_release_binding_pcb(root):
    make_persona_only(root)
    rebind_native_lifecycle(root, persona_capital_binding_id="pcb-arbitrary")
    assert not passed(run(root))


def test_release_binding_missing_pcb_is_unproven_and_named(root):
    make_pcb_only(root)
    rebind_native_lifecycle(root)
    chain_edit(root, "settlement.json", lambda v: v["release_binding"].pop("persona_capital_binding_id"))
    report = run(root)
    assert reason(report)["reason"] == "missing_native_fields"
    assert "c1/settlement.json:release_binding.persona_capital_binding_id" in report["missing"]


def test_decision_with_whitespace_pcb_and_rebind_is_rejected(root):
    for bad_pcb in ("   ", " pcb-A "):
        chain_edit(root, "decision.json", lambda v, b=bad_pcb: v["metadata"].update(persona_capital_binding_id=b))
        both(root, lambda v, b=bad_pcb: v["decision_out"]["metadata"].update(persona_capital_binding_id=b))
        rebind_native_lifecycle(root, persona_capital_binding_id=bad_pcb)
        rep = run(root)
        assert rep["verdict"] == "unproven" and reason(rep)["status"] != "passed"


def test_rebind_requires_pcb_on_decision_and_both_outs_without_backfill(root):
    rebind_native_lifecycle(root)
    edit(root / "live_intraday.json", observation={**LIVE_OBS, "persona_id": "persona-A", "persona_capital_binding_id": "pcb-A"})
    # Delete PCB only from decision.json while both decision_out copies, release_binding, and live keep pcb-A.
    chain_edit(root, "decision.json", lambda v: v["metadata"].pop("persona_capital_binding_id", None))
    rep_dec = run(root)
    assert rep_dec["verdict"] == "unproven"
    assert reason(rep_dec)["reason"] == "missing_native_fields"
    assert "c1/decision.json:metadata.persona_capital_binding_id" in rep_dec["missing"]

    # Restore decision.json PCB and delete PCB from both decision_out copies.
    chain_edit(root, "decision.json", lambda v: v["metadata"].update(persona_capital_binding_id="pcb-A"))
    both(root, lambda v: v["decision_out"]["metadata"].pop("persona_capital_binding_id", None))
    rep_out = run(root)
    assert rep_out["verdict"] == "unproven"
    assert reason(rep_out)["reason"] == "missing_native_fields"
    assert "c1/pending.json:decision_out:metadata.persona_capital_binding_id" in rep_out["missing"]
    assert "c1/settlement.json:decision_out:metadata.persona_capital_binding_id" in rep_out["missing"]


def test_decision_with_persona_id_still_rejects_mismatching_release_persona(root):
    rebind_native_lifecycle(root, release_persona_top=None, release_persona_meta="persona-B")
    assert reason(run(root))["reason"] == "release_binding_other_persona"


def test_release_binding_replay_mark_is_still_rejected(root):
    make_pcb_only(root)
    rebind_native_lifecycle(root, evidence_mode="replay")
    assert reason(run(root))["reason"] == "replay_not_evidence"


# ------------------------------------------------------------------ Case 2: PCB-only decision + live observation
def test_rc2_case2_pcb_only_decision_with_persona_live_observation_passes(root):
    make_pcb_only(root)
    edit(
        root / "live_intraday.json",
        observation={**LIVE_OBS, "persona_id": "persona-A", "persona_capital_binding_id": "pcb-A"},
    )
    report = run(root)
    assert report["verdict"] == "passed" and report["checks"]["live_intraday"]["status"] == "passed", report


@pytest.mark.parametrize("persona", ["persona-unknown", "persona-A"])
def test_pcb_only_decision_without_corroboration_rejects_persona_only_live_observation(root, persona):
    make_pcb_only(root)
    edit(root / "live_intraday.json", observation={**LIVE_OBS, "persona_id": persona})
    report = run(root)
    assert report["verdict"] == "unproven" and report["exit_code"] == 1
    assert report["checks"]["live_intraday"]["reason"] == "live_observation_not_traceable"


def test_pcb_only_decision_with_no_optional_live_persona_fields_passes(root):
    make_pcb_only(root)
    edit(root / "live_intraday.json", observation=LIVE_OBS)
    report = run(root)
    assert report["verdict"] == "passed" and report["checks"]["live_intraday"]["status"] == "passed"


def test_pcb_only_decision_with_release_binding_persona_allows_matching_persona_only_live_observation(root):
    make_pcb_only(root)
    rebind_native_lifecycle(root, release_persona_top=None, release_persona_meta="persona-A")
    edit(root / "live_intraday.json", observation={**LIVE_OBS, "persona_id": "persona-A"})
    assert run(root)["verdict"] == "passed"

    edit(root / "live_intraday.json", observation={**LIVE_OBS, "persona_id": "persona-B"})
    assert run(root)["checks"]["live_intraday"]["reason"] == "live_observation_not_traceable"


def test_pcb_only_decision_with_release_binding_persona_propagates_to_live_check(root):
    make_pcb_only(root)
    rebind_native_lifecycle(root, release_persona_top=None, release_persona_meta="persona-A")
    edit(
        root / "live_intraday.json",
        observation={**LIVE_OBS, "persona_id": "persona-A", "persona_capital_binding_id": "pcb-A"},
    )
    assert run(root)["verdict"] == "passed"

    edit(
        root / "live_intraday.json",
        observation={**LIVE_OBS, "persona_id": "persona-B", "persona_capital_binding_id": "pcb-A"},
    )
    assert run(root)["checks"]["live_intraday"]["reason"] == "live_observation_not_traceable"


def test_pcb_only_decision_live_observation_pcb_or_tenant_mismatch_is_rejected(root):
    make_pcb_only(root)
    edit(
        root / "live_intraday.json",
        observation={**LIVE_OBS, "persona_id": "persona-A", "persona_capital_binding_id": "pcb-B"},
    )
    assert run(root)["checks"]["live_intraday"]["reason"] == "live_observation_not_traceable"

    edit(
        root / "live_intraday.json",
        observation={**LIVE_OBS, "tenant_id": "tenant-B", "persona_id": "persona-A", "persona_capital_binding_id": "pcb-A"},
    )
    assert run(root)["checks"]["live_intraday"]["reason"] == "live_observation_not_traceable"


def test_live_observation_internal_persona_conflict_or_empty_is_rejected(root):
    make_pcb_only(root)
    edit(
        root / "live_intraday.json",
        persona_id="persona-A",
        observation={**LIVE_OBS, "persona_id": "persona-B"},
    )
    assert run(root)["checks"]["live_intraday"]["reason"] == "identity_conflict"

    edit(root / "live_intraday.json", persona_id=None, observation={**LIVE_OBS, "persona_id": ""})
    assert run(root)["checks"]["live_intraday"]["reason"] == "identity_conflict"


def test_decision_without_pcb_rejects_arbitrary_live_observation_pcb(root):
    make_persona_only(root)
    edit(
        root / "live_intraday.json",
        observation={**LIVE_OBS, "persona_id": "persona-A", "persona_capital_binding_id": "pcb-arbitrary"},
    )
    assert run(root)["checks"]["live_intraday"]["reason"] == "live_observation_not_traceable"


def test_live_observation_replay_or_future_time_still_rejected_on_pcb_only_chain(root):
    make_pcb_only(root)
    edit(root / "live_intraday.json", observation={**LIVE_OBS, "persona_id": "persona-A", "replay": True})
    assert run(root)["checks"]["live_intraday"]["reason"] == "replay_not_evidence"

    edit(
        root / "live_intraday.json",
        observation={
            **LIVE_OBS,
            "persona_id": "persona-A",
            "observed_at": "2026-12-02T10:00:00+08:00",
            "decision_time": "2026-12-02T10:00:00+08:00",
        },
    )
    assert run(root)["checks"]["live_intraday"]["reason"] == "future_time"


# ------------------------------------------------------------------ Case 3: native refetch_reconciled_pass
def test_rc2_case3_readmitted_day_shape_a_counts_and_is_not_waiver_or_quarantined(root):
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    r_day = "2026-11-12"
    add_readmitted_day(store, "2317", r_day)
    report = run(root)
    sessions = report["checks"]["sessions"]
    assert report["verdict"] == "passed" and report["exit_code"] == 0, report
    assert r_day in sessions["sessions"]
    assert sessions["waived_symbol_days"] == 0
    assert all(q["date"] != r_day for q in sessions["quarantined"])
    assert {"date": r_day, "symbol": "2317", "resolution": "refetch_reconciled_pass"} in sessions["readmitted"]
    assert any(q["symbol"] == "2317" and q["date"] == "2026-10-12" for q in sessions["quarantined"])


def test_rc2_case3_readmitted_day_shape_b_after_reconcile_rewrite_passes(root):
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    r_day = "2026-11-12"
    off, _, res_ts = add_readmitted_day(store, "2317", r_day)
    # Trigger reconcile_symbol_day to rewrite the sidecar into Shape B (minute.readmitted_rows_sha256 + 9 observed keys).
    rec_path = root / RECDIR / r_day / "2317.json"
    rec = json.loads(rec_path.read_text())
    rec["config_hash"] = "stale-config-hash"
    write(rec_path, rec)
    res2 = reconcile_symbol_day(store, off, "2317", r_day, CFG, clock=lambda: res_ts + timedelta(minutes=10))
    assert res2.outcome == "pass" and not res2.unchanged
    sidecar = read_record(store, "2317", r_day)
    assert "readmitted_rows_sha256" in sidecar["source_refs"]["minute"]

    report = run(root)
    assert report["verdict"] == "passed" and r_day in report["checks"]["sessions"]["sessions"]
    assert report["checks"]["sessions"]["waived_symbol_days"] == 0

    # Shape B still rejects resolution before refetch or after re-reconciliation.
    qpath = store.quarantine_path("2317", r_day)
    for bad_res in (f"{r_day}T09:15:00Z", f"{r_day}T10:20:00Z"):
        edit(qpath, resolved_at=bad_res)
        edit(rec_path, quarantine_resolved_at=bad_res)
        bad_rep = run(root)
        assert bad_rep["verdict"] == "unproven"
        assert r_day not in bad_rep["checks"]["sessions"]["sessions"]
        assert any(b["date"] == r_day and b["reason"] == "readmit_time_order"
                   for b in bad_rep["checks"]["sessions"]["rejected_symbol_days"])


def test_readmitted_day_alone_does_not_satisfy_unresolved_quarantine_requirement(root):
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    # Repair the ONLY quarantine record in the store (2317 on 2026-10-12, quarantined at STORE_CLOCK=2026-11-30T00:00:00Z).
    day = "2026-10-12"
    rf_ts = "2026-11-30T01:00:00Z"
    res_ts = datetime(2026, 11, 30, 2, 0, tzinfo=timezone.utc)
    good_rows = [{**b, "fetched_at": rf_ts} for b in bars("2317", day)]
    refetch_env = raw_kbar_envelope("2317", day, fetched=rf_ts)
    store.clock = lambda: res_ts
    base_off = official("2317", day)
    rev_off = OfficialRow(
        base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low, base_off.close,
        base_off.volume, base_off.available_at,
        {**base_off.ref, "line_sha256": _sha256(f"2317-{day}-revised")},
    )
    res = readmit_after_refetch(
        store,
        OfficialDaily([rev_off], [day]),
        "2317",
        day,
        good_rows,
        CFG,
        raw_envelope=refetch_env,
        clock=lambda: res_ts,
    )
    assert res.outcome == "pass", res
    report = run(root)
    sessions = report["checks"]["sessions"]
    assert report["verdict"] == "unproven"
    assert sessions["status"] == "unproven" and sessions["reason"] == "no_quarantine_with_reason"
    assert sessions["quarantined"] == []
    assert len(sessions["readmitted"]) == 1


def test_readmitted_day_missing_or_tampered_readmitted_rows_is_rejected(root):
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    r_day = "2026-11-12"
    add_readmitted_day(store, "2317", r_day)
    rpath = root / RECDIR / r_day / "2317.readmitted.jsonl.gz"

    # Tampered bytes -> hash mismatch
    orig_bytes = rpath.read_bytes()
    rpath.write_bytes(orig_bytes + b"tamper")
    rep_bad = run(root)
    assert rep_bad["verdict"] == "unproven"
    assert r_day not in rep_bad["checks"]["sessions"]["sessions"]

    # Missing file -> missing_original named
    rpath.unlink()
    rep_miss = run(root)
    assert rep_miss["verdict"] == "unproven"
    assert any("2317.readmitted.jsonl.gz" in m for m in rep_miss["missing"])


def test_readmitted_day_missing_or_mismatched_refetch_raw_is_rejected(root):
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    r_day = "2026-11-12"
    add_readmitted_day(store, "2317", r_day)
    refetch_raw = next((root / "store" / "raw" / "tw_price_1m" / r_day).glob("2317.raw.refetch-*.jsonl.gz"))

    # Altered refetch raw bar with synchronized hashes -> raw_source_shard_mismatch
    with gzip.open(refetch_raw, "rt", encoding="utf-8") as fh:
        lines = [json.loads(line) for line in fh if line.strip()]
    rows = lines[1:]
    rows[0]["open"] = 101.0
    lines[0]["_envelope"]["response_content_hash"] = _stable_hash({"rows": rows})
    with gzip.open(refetch_raw, "wt", encoding="utf-8") as fh:
        fh.write("\n".join(json.dumps(x) for x in [lines[0], *rows]) + "\n")
    # Rename to match the new hash prefix so filename check passes and content mismatch is caught
    new_raw = refetch_raw.with_name(f"2317.raw.refetch-{lines[0]['_envelope']['response_content_hash'][:16]}.jsonl.gz")
    refetch_raw.rename(new_raw)
    rep_alter = run(root)
    assert rep_alter["verdict"] == "unproven"
    assert any(b["date"] == r_day and b["reason"] == "raw_source_shard_mismatch" for b in rep_alter["checks"]["sessions"]["rejected_symbol_days"])

    # Missing refetch raw -> missing_native_raw_source
    new_raw.unlink()
    rep_miss = run(root)
    assert rep_miss["verdict"] == "unproven"
    assert any(f"raw/tw_price_1m/{r_day}/2317.raw.refetch-" in m for m in rep_miss["missing"])


def test_readmitted_day_refetch_not_after_quarantine_is_rejected(root):
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    r_day = "2026-11-12"
    add_readmitted_day(store, "2317", r_day)
    # Move quarantined_at to after fetched_at while keeping binding synchronized.
    qpath = store.quarantine_path("2317", r_day)
    rec_path = root / RECDIR / r_day / "2317.json"
    late_q = f"{r_day}T09:45:00Z"
    edit(qpath, quarantined_at=late_q)
    edit(rec_path, quarantine_quarantined_at=late_q)
    rep = run(root)
    assert rep["verdict"] == "unproven"
    assert any(b["date"] == r_day and b["reason"] == "refetch_not_after_quarantine" for b in rep["checks"]["sessions"]["rejected_symbol_days"])


def test_readmitted_quarantine_without_sidecar_or_with_mismatched_binding_is_rejected(root):
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    r_day = "2026-11-12"
    add_readmitted_day(store, "2317", r_day)
    rec_path = root / RECDIR / r_day / "2317.json"
    orig = rec_path.read_text(encoding="utf-8")

    edit(rec_path, quarantine_resolved_at="2026-11-12T10:05:00Z")
    rep_bind = run(root)
    assert rep_bind["verdict"] == "unproven"
    assert any(b["date"] == r_day and b["reason"] == "readmit_quarantine_binding_mismatch" for b in rep_bind["checks"]["sessions"]["rejected_symbol_days"])

    rec_path.unlink()
    rep_nosidecar = run(root)
    assert rep_nosidecar["verdict"] == "unproven"
    assert any(b["date"] == r_day and b.get("quarantine") for b in rep_nosidecar["checks"]["sessions"]["rejected_symbol_days"])
    rec_path.write_text(orig, encoding="utf-8")


@pytest.mark.parametrize("mut", [
    lambda q: q.update(waived=True),
    lambda q: q.update(resolution="manual_override"),
    lambda q: q.update(evidence_mode="replay"),
    lambda q: q.update(resolved_at="2026-12-05T00:00:00Z"),
])
def test_readmitted_quarantine_waived_unknown_resolution_replay_or_future_is_rejected(root, mut):
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    r_day = "2026-11-12"
    add_readmitted_day(store, "2317", r_day)
    qpath = store.quarantine_path("2317", r_day)
    qrec = json.loads(qpath.read_text(encoding="utf-8"))
    mut(qrec)
    write(qpath, qrec)
    rep = run(root)
    assert rep["verdict"] == "unproven"
    assert r_day not in rep["checks"]["sessions"]["sessions"]


def test_readmitted_withheld_or_future_availability_or_waiver_still_rejected(root):
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    r_day = "2026-11-12"
    add_readmitted_day(store, "2317", r_day)
    rec_path = root / RECDIR / r_day / "2317.json"
    orig = rec_path.read_text(encoding="utf-8")

    edit(rec_path, withheld=True)
    assert run(root)["verdict"] == "unproven"
    rec_path.write_text(orig, encoding="utf-8")

    edit(rec_path, bar_availability_ts="2026-12-05T00:00:00Z")
    assert r_day not in run(root)["checks"]["sessions"]["sessions"]
    rec_path.write_text(orig, encoding="utf-8")

    # Formal waiver on another day stays counted under waived_symbol_days and never counted as a session.
    add_day(store, "2603", "2026-11-13", quarantine=True)
    record_waiver(store, "2603", "2026-11-13", operator="op", reason="vendor gap", clock=STORE_CLOCK)
    sessions = run(root)["checks"]["sessions"]
    assert sessions["waived_symbol_days"] == 1
    assert "2026-11-13" not in sessions["sessions"]


# ------------------------------------------------------------------ Case 4: readmitted D day snapshot lineage + CLI entry
def _setup_readmitted_d_day(root):
    """Replace D (2026-11-10) for 2330 with a genuine readmitted day and real K4 LatestMarketSnapshotStore lineage."""
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    # Remove clean D artifacts first so D is genuinely created via quarantine -> readmit_after_refetch.
    for rel in (
        root / "store" / "normalized" / "tw_price_1m" / D,
        root / "store" / "normalized" / "tw_price_1m_reconciled" / D,
        root / "store" / "normalized" / "tw_price_1m_quarantine" / D,
        root / "store" / "raw" / "tw_price_1m" / D,
    ):
        if rel.exists():
            import shutil

            shutil.rmtree(rel)

    off, _, res_ts = add_readmitted_day(store, SYMBOL, D, official_market="TWSE")
    snap_store = LatestMarketSnapshotStore(root / "_tmp_snap.jsonl")
    proj_report = {}
    results = reconcile_day(
        store,
        off,
        D,
        CFG,
        symbols=[SYMBOL],
        clock=lambda: res_ts + timedelta(minutes=5),
        snapshot_store=snap_store,
        projection_report=proj_report,
    )
    assert [r.outcome for r in results] == ["pass"] and proj_report["projected_symbol_days"] == 1
    snap_view = snap_store.get(SYMBOL, "tw_price_1m")
    assert snap_view is not None
    (root / "_tmp_snap.jsonl").unlink()

    # Rebuild D+1 chain against the readmitted D bars & real K4 snapshot lineage.
    from acceptance.test_intraday_hosted import DMETA, ART
    from services.execution.lean_runtime import intraday_settlement as st
    from services.source_ingestion.intraday_reconcile import read_reconciled_rows

    d_rows = read_reconciled_rows(store, SYMBOL, D)
    last = d_rows[-1]
    plan = st.plan_next_session_decision(
        event_time=last["bar_end"],
        bar_availability_ts=last["bar_availability_ts"],
        decision_time="2026-11-10T19:00:00+08:00",
        bar_frequency="1m",
        horizon_bars=5,
    )
    pending = st.pending_record(plan, decision_id="dec-1", symbol=SYMBOL, direction="LONG")
    dbar = {
        "market_input_event_time": plan.bar_event_time,
        "market_input_bar": plan.bar_event_time,
        "market_input_snapshot_id": "mss-" + "a" * 24,
        "market_input_ref": "source-ingest://snapshots/mss-" + "a" * 24,
        "market_input_lineage": copy.deepcopy(snap_view.lineage),
        "market_data": {"close": 104.0, "open": 100.0, "event_time": plan.bar_event_time, "source_ref": "source-ingest://snapshots/mss-" + "a" * 24},
    }
    out = {
        "decision_id": "dec-1",
        "symbol": SYMBOL,
        "tenant_id": "tenant-A",
        "timestamp": plan.decision_time,
        "direction": "LONG",
        "binding_id": "bind-1",
        "source_worker": "paper-signal-producer",
        "environment": "paper",
        "action": "BUY",
        "strategy_id": "strategy-A",
        "metadata": {
            **ART,
            "is_real_order": False,
            "is_real_capital": False,
            "tenant_id": "tenant-A",
            "persona_id": "persona-A",
            "persona_capital_binding_id": "pcb-A",
            "bar_availability_ts": plan.bar_availability_ts,
            "market_input_bar_frequency": "1m",
            "decision_time": plan.decision_time,
            "market_input_observed_at": plan.bar_availability_ts,
            "execution_target_bar_start": plan.execution_target_bar_start,
            **dbar,
        },
    }
    pending = {**pending, "binding_id": "bind-1", "decision_out": out}
    t_rows = read_reconciled_rows(store, SYMBOL, T)
    settled = st.settle(pending, t_rows, now="2026-11-11T18:00:00+08:00")
    graded = st.grade(settled, t_rows, now="2026-11-11T18:00:00+08:00")
    chain = root / CHAIN
    dmeta = DMETA(plan, "1m")
    dmeta.update(dbar)
    write(
        chain / "decision.json",
        {
            "decision_id": "dec-1",
            "symbol": SYMBOL,
            "tenant_id": "tenant-A",
            "timestamp": plan.decision_time,
            "direction": "LONG",
            "binding_id": "bind-1",
            "action": "BUY",
            "strategy_id": "strategy-A",
            "source_worker": "paper-signal-producer",
            "environment": "paper",
            "metadata": dmeta,
        },
    )
    write(chain / "pending.json", pending)
    write(chain / "settlement.json", settled)
    write(chain / "grade.json", graded)
    return snap_view.lineage


def test_rc2_case4_readmitted_d_day_real_k4_snapshot_lineage_passes(root):
    lin = _setup_readmitted_d_day(root)
    readmitted_sha = _sha256((root / RECDIR / D / f"{SYMBOL}.readmitted.jsonl.gz").read_bytes())
    assert lin["content_refs"] == [f"intraday-store://tw_price_1m/{D}/{SYMBOL}?sha256={readmitted_sha}"]
    report = run(root)
    assert report["verdict"] == "passed" and report["exit_code"] == 0, report
    assert D in report["checks"]["sessions"]["sessions"]


def test_readmitted_d_day_shape_b_and_two_day_mixed_lineage_passes(root):
    lin_d = _setup_readmitted_d_day(root)
    # Force a Shape B rewrite on D so source_refs.minute.readmitted_rows_sha256 is exercised in snapshot lineage.
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    d_rec_path = root / RECDIR / D / f"{SYMBOL}.json"
    d_rec = json.loads(d_rec_path.read_text())
    d_rec["config_hash"] = "stale-config-hash"
    write(d_rec_path, d_rec)
    res2 = reconcile_symbol_day(store, OfficialDaily([official(SYMBOL, D)], [D]), SYMBOL, D, CFG,
                                clock=lambda: datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc))
    assert res2.outcome == "pass" and not res2.unchanged
    assert "readmitted_rows_sha256" in read_record(store, SYMBOL, D)["source_refs"]["minute"]

    prev = "2026-11-09"
    prev_sha = json.loads((root / RECDIR_REL / prev / f"{SYMBOL}.json").read_text())["source_refs"]["minute"]["shard_sha256"]
    mixed = {
        "source_ids": ["finmind:TaiwanStockKBar"],
        "connector_ids": ["tw-finmind-kbar-1m"],
        "content_refs": [
            f"intraday-store://tw_price_1m/{prev}/{SYMBOL}?sha256={prev_sha}",
            lin_d["content_refs"][0],
        ],
        "ingest_run_ids": [f"intraday-reconcile-{prev}", f"intraday-reconcile-{D}"],
    }
    both_lineage(root, lambda m: m.update(market_input_lineage=copy.deepcopy(mixed)))
    assert run(root)["verdict"] == "passed"


def test_readmitted_d_day_lineage_with_quarantined_shard_sha_or_wrong_sha_is_rejected(root):
    _setup_readmitted_d_day(root)
    manifest = json.loads((root / "store" / "normalized" / "tw_price_1m" / D / "manifest.json").read_text())
    bad_shard_path = root / "store" / "normalized" / "tw_price_1m" / D / manifest["symbols"][SYMBOL]["shard"]
    old_quarantined_sha = _sha256(bad_shard_path.read_bytes())

    def set_sha(sha):
        both_lineage(
            root,
            lambda m: m["market_input_lineage"].update(
                content_refs=[f"intraday-store://tw_price_1m/{D}/{SYMBOL}?sha256={sha}"]
            ),
        )

    set_sha(old_quarantined_sha)
    assert reason(run(root))["reason"] == "snapshot_lineage_shard_mismatch"

    set_sha("c" * 64)
    assert reason(run(root))["reason"] == "snapshot_lineage_shard_mismatch"


def test_normal_reconciled_day_lineage_still_requires_shard_sha256(root):
    # Normal reconciled D day still enforces shard_sha256 and rejects any other 64-hex hash.
    both_lineage(
        root,
        lambda m: m["market_input_lineage"].update(
            content_refs=[f"intraday-store://tw_price_1m/{D}/{SYMBOL}?sha256={'d' * 64}"]
        ),
    )
    assert reason(run(root))["reason"] == "snapshot_lineage_shard_mismatch"


def test_readmitted_d_day_resolved_after_decision_time_is_rejected(root):
    _setup_readmitted_d_day(root)
    late_res = "2026-11-10T11:30:00Z"  # 19:30 Taipei, after decision_time 19:00+08:00
    edit(root / "store" / "normalized" / "tw_price_1m_quarantine" / D / f"{SYMBOL}.json", resolved_at=late_res)
    edit(root / RECDIR / D / f"{SYMBOL}.json", quarantine_resolved_at=late_res)
    assert not passed(run(root))


def test_readmitted_d_day_resolved_before_refetch_or_reconcile_is_rejected(root):
    _setup_readmitted_d_day(root)
    qpath = root / "store" / "normalized" / "tw_price_1m_quarantine" / D / f"{SYMBOL}.json"
    rec_path = root / RECDIR / D / f"{SYMBOL}.json"
    for bad_res in (f"{D}T09:15:00Z", f"{D}T09:45:00Z"):
        edit(qpath, resolved_at=bad_res)
        edit(rec_path, quarantine_resolved_at=bad_res)
        rep = run(root)
        assert rep["verdict"] == "unproven" and rep["exit_code"] == 1
        assert D not in rep["checks"]["sessions"]["sessions"]
        assert all(r["date"] != D for r in rep["checks"]["sessions"]["readmitted"])
        assert reason(rep)["status"] != "passed"
        assert any(b["date"] == D and b["reason"] == "readmit_time_order"
                   for b in rep["checks"]["sessions"]["rejected_symbol_days"])


def test_readmitted_d_day_missing_original_raw_or_shard_is_rejected(root, tmp_path):
    import shutil

    _setup_readmitted_d_day(root)
    backup = tmp_path / "backup"
    shutil.copytree(root, backup)

    raw_orig = root / "store" / "raw" / "tw_price_1m" / D / f"{SYMBOL}.raw.jsonl.gz"
    raw_orig.unlink()
    rep_raw = run(root)
    assert rep_raw["verdict"] == "unproven" and rep_raw["exit_code"] == 1
    assert f"raw/tw_price_1m/{D}/{SYMBOL}.raw.jsonl.gz" in rep_raw["missing"]

    shard_orig = backup / "store" / "normalized" / "tw_price_1m" / D / f"{SYMBOL}.jsonl.gz"
    shard_orig.unlink()
    rep_shard = run(backup)
    assert rep_shard["verdict"] == "unproven" and rep_shard["exit_code"] == 1
    assert f"normalized/tw_price_1m/{D}/{SYMBOL}.jsonl.gz" in rep_shard["missing"]


def test_readmitted_d_day_quarantine_detail_minute_hash_conflict_is_rejected(root):
    _setup_readmitted_d_day(root)
    qpath = root / "store" / "normalized" / "tw_price_1m_quarantine" / D / f"{SYMBOL}.json"
    orig_q = qpath.read_text(encoding="utf-8")

    q_raw_bad = json.loads(orig_q)
    q_raw_bad["detail"]["source_refs"]["minute"]["raw_response_hash"] = "d" * 64
    write(qpath, q_raw_bad)
    rep_raw = run(root)
    assert rep_raw["verdict"] == "unproven" and rep_raw["exit_code"] == 1
    assert any(b["date"] == D and b["reason"] == "readmit_quarantine_binding_mismatch"
               for b in rep_raw["checks"]["sessions"]["rejected_symbol_days"])

    q_shard_bad = json.loads(orig_q)
    q_shard_bad["detail"]["source_refs"]["minute"]["shard_sha256"] = "e" * 64
    write(qpath, q_shard_bad)
    rep_shard = run(root)
    assert rep_shard["verdict"] == "unproven" and rep_shard["exit_code"] == 1
    assert any(b["date"] == D and b["reason"] == "readmit_quarantine_binding_mismatch"
               for b in rep_shard["checks"]["sessions"]["rejected_symbol_days"])


def _quarantine_via_backfill_conflict(store, sym, day, *, fetched, q_ts):
    """Quarantine a symbol-day via real intraday_backfill._store_result with conflicting duplicate minute bars."""
    raw_rows = raw_kbar_envelope(sym, day, fetched=fetched, rows=bars(sym, day))["raw_rows"]
    conflict_row = dict(raw_rows[5], close=raw_rows[5]["close"] + 1.0)
    raw_rows_with_conflict = [*raw_rows, conflict_row]
    report = BackfillReport()
    orig_clock = store.clock
    store.clock = lambda: q_ts
    try:
        _store_result(
            store,
            FinMindTaiwanKBarAdapter(),
            report,
            sym,
            date.fromisoformat(day),
            day,
            SimpleNamespace(payload={"data": raw_rows_with_conflict}, quota_meta={"fetched_at": fetched}),
            lambda _d: True,
            clock=lambda: q_ts,
        )
    finally:
        store.clock = orig_clock
    assert report.quarantined == 1
    return raw_rows_with_conflict


def test_readmitted_backfill_quarantine_without_detail_minute_passes_and_requires_incoming_raw(root):
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    day = "2026-11-12"
    sym = "2603"
    q_ts = datetime.fromisoformat(f"{day}T09:00:00+00:00")
    rf_ts = f"{day}T09:30:00+00:00"
    res_ts = datetime.fromisoformat(f"{day}T10:00:00+00:00")
    _quarantine_via_backfill_conflict(store, sym, day, fetched=f"{day}T08:00:00Z", q_ts=q_ts)
    store.clock = lambda: res_ts
    base_off = official(sym, day)
    rev_off = OfficialRow(
        base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low, base_off.close,
        base_off.volume, base_off.available_at,
        {**base_off.ref, "line_sha256": _sha256(f"{sym}-{day}-revised")},
    )
    res = readmit_after_refetch(
        store,
        OfficialDaily([rev_off], [day]),
        sym,
        day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG,
        raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts),
        clock=lambda: res_ts,
    )
    assert res.outcome == "pass", res
    rep = run(root)
    assert rep["verdict"] == "passed" and day in rep["checks"]["sessions"]["sessions"]
    assert {"date": day, "symbol": sym, "resolution": "refetch_reconciled_pass"} in rep["checks"]["sessions"]["readmitted"]

    incoming_rel = json.loads(store.quarantine_path(sym, day).read_text())["incoming_raw_path"]
    (root / "store" / incoming_rel).unlink()
    rep_miss = run(root)
    assert rep_miss["verdict"] == "unproven"
    assert incoming_rel in rep_miss["missing"]


def test_readmitted_no_official_quarantine_without_detail_minute_passes_and_requires_original_files(root):
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    day = "2026-11-13"
    sym = "2603"
    q_ts = datetime.fromisoformat(f"{day}T09:00:00+00:00")
    rf_ts = f"{day}T09:30:00+00:00"
    res_ts = datetime.fromisoformat(f"{day}T10:00:00+00:00")
    init_rows = [{**b, "fetched_at": f"{day}T08:00:00Z"} for b in bars(sym, day)]
    init_env = raw_kbar_envelope(sym, day, fetched=f"{day}T08:00:00Z")
    store.clock = lambda: q_ts
    store.put_symbol_day(sym, day, init_rows, raw_envelope=init_env)
    q_res = reconcile_symbol_day(store, OfficialDaily([], [day]), sym, day, CFG, clock=lambda: q_ts)
    assert q_res.outcome == "no_official_row"

    store.clock = lambda: res_ts
    base_off = official(sym, day)
    rev_off = OfficialRow(
        base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low, base_off.close,
        base_off.volume, base_off.available_at,
        {**base_off.ref, "line_sha256": _sha256(f"{sym}-{day}-revised")},
    )
    res = readmit_after_refetch(
        store,
        OfficialDaily([rev_off], [day]),
        sym,
        day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG,
        raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts),
        clock=lambda: res_ts,
    )
    assert res.outcome == "pass", res
    rep = run(root)
    assert rep["verdict"] == "passed" and day in rep["checks"]["sessions"]["sessions"]

    store.raw_path(sym, day).unlink()
    rep_miss = run(root)
    assert rep_miss["verdict"] == "unproven"
    assert f"raw/tw_price_1m/{day}/{sym}.raw.jsonl.gz" in rep_miss["missing"]


def test_combined_native_patterns_pass_through_formal_cli_entrypoint(root, capsys, monkeypatch):
    """Exercise all four RC2 native fixes together through acceptance.intraday_hosted.main() with abs and rel paths."""
    _setup_readmitted_d_day(root)
    make_pcb_only(root)
    rebind_native_lifecycle(root, release_persona_top=None, release_persona_meta="persona-A")
    edit(
        root / "live_intraday.json",
        observation={**LIVE_OBS, "persona_id": "persona-A", "persona_capital_binding_id": "pcb-A"},
    )
    # Also ensure another readmitted day (distinct from D and from the unresolved 2026-10-12 quarantine) passes.
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    add_readmitted_day(store, "2317", "2026-11-12")

    code_abs = probe.main([str(root.resolve()), "--host", HOST, "--store-path", STORE_PATH])
    out_abs = json.loads(capsys.readouterr().out)
    assert code_abs == 0 and out_abs["verdict"] == "passed" and out_abs["exit_code"] == 0, out_abs
    assert len(out_abs["checks"]["sessions"]["readmitted"]) == 2
    assert out_abs["checks"]["sessions"]["waived_symbol_days"] == 0

    anchor = root.parent.parent
    rel_root = os.path.relpath(root.resolve(), anchor)
    monkeypatch.chdir(anchor)
    code_rel = probe.main([rel_root, "--host", HOST, "--store-path", STORE_PATH])
    out_rel = json.loads(capsys.readouterr().out)
    assert code_rel == 0 and out_rel == out_abs

    proc = subprocess.run(
        [sys.executable, "-m", "acceptance.intraday_hosted", rel_root, "--host", HOST, "--store-path", STORE_PATH],
        cwd=anchor,
        env={**os.environ, "PYTHONPATH": str(probe.Path(__file__).resolve().parents[1])},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == out_abs


def _run_cli(root):
    buf = io.StringIO()
    with memoized_unchanged_days(), contextlib.redirect_stdout(buf):
        code = probe.main([str(root.resolve()), "--host", HOST, "--store-path", STORE_PATH])
    return code, json.loads(buf.getvalue())


def _setup_2603_readmitted(root, day="2026-11-13", sym="2603"):
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    q_ts = datetime.fromisoformat(f"{day}T09:00:00+00:00")
    rf_ts = f"{day}T09:30:00+00:00"
    res_ts = datetime.fromisoformat(f"{day}T10:00:00+00:00")
    init_rows = [{**b, "fetched_at": f"{day}T08:00:00Z"} for b in bars(sym, day)]
    init_env = raw_kbar_envelope(sym, day, fetched=f"{day}T08:00:00Z")
    store.clock = lambda: q_ts
    store.put_symbol_day(sym, day, init_rows, raw_envelope=init_env)
    q_res = reconcile_symbol_day(store, OfficialDaily([], [day]), sym, day, CFG, clock=lambda: q_ts)
    assert q_res.outcome == "no_official_row"

    store.clock = lambda: res_ts
    base_off = official(sym, day)
    rev_off = OfficialRow(
        base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low, base_off.close,
        base_off.volume, base_off.available_at,
        {**base_off.ref, "line_sha256": _sha256(f"{sym}-{day}-revised")},
    )
    res = readmit_after_refetch(
        store,
        OfficialDaily([rev_off], [day]),
        sym,
        day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG,
        raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts),
        clock=lambda: res_ts,
    )
    assert res.outcome == "pass", res
    return store


def test_restoring_unresolved_quarantine_with_readmitted_sidecar_is_rejected_cli(root):
    day, sym = "2026-10-12", "2317"
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    qpath = store.quarantine_path(sym, day)
    orig_q_text = qpath.read_text(encoding="utf-8")

    rf_ts = "2026-11-30T01:00:00Z"
    res_ts = datetime(2026, 11, 30, 2, 0, tzinfo=timezone.utc)
    store.clock = lambda: res_ts
    base_off = official(sym, day)
    rev_off = OfficialRow(
        base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low, base_off.close,
        base_off.volume, base_off.available_at,
        {**base_off.ref, "line_sha256": _sha256(f"{sym}-{day}-revised")},
    )
    res = readmit_after_refetch(
        store,
        OfficialDaily([rev_off], [day]),
        sym,
        day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG,
        raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts),
        clock=lambda: res_ts,
    )
    assert res.outcome == "pass"

    # Restore ONLY the unresolved quarantine JSON while keeping the readmitted sidecar.
    qpath.write_text(orig_q_text, encoding="utf-8")
    code, rep = _run_cli(root)
    assert code == 1 and rep["verdict"] == "unproven"
    sessions = rep["checks"]["sessions"]
    assert sessions["quarantined"] == []
    assert sessions["reason"] == "quarantine_record_rejected"
    assert any(
        b["date"] == day and b["symbol"] == sym and b.get("quarantine") and b["reason"] == "readmit_quarantine_binding_mismatch"
        for b in sessions["rejected_symbol_days"]
    )

    # Even with another valid unresolved quarantine present, the contradictory pair fails closed.
    add_day(store, "2603", "2026-11-13", quarantine=True)
    code2, rep2 = _run_cli(root)
    assert code2 == 1 and rep2["verdict"] == "unproven"
    assert rep2["checks"]["sessions"]["reason"] == "quarantine_record_rejected"
    assert all(q["date"] != day for q in rep2["checks"]["sessions"]["quarantined"])


def test_readmitted_quarantine_original_shard_tampering_without_hash_change_is_rejected_cli(root, tmp_path):
    import shutil

    day, sym = "2026-11-13", "2603"
    store = _setup_2603_readmitted(root, day, sym)
    backup = tmp_path / "backup_2603"
    shutil.copytree(root, backup)

    # 1. Tamper all symbols in original quarantined shard to 2330 without updating any hash.
    shard = store.shard_path(sym, day)
    with gzip.open(shard, "rt", encoding="utf-8") as fh:
        rows = [json.loads(line) for line in fh if line.strip()]
    for r in rows:
        r["symbol"] = "2330"
    with gzip.open(shard, "wt", encoding="utf-8") as fh:
        fh.write("\n".join(json.dumps(r) for r in rows) + "\n")
    code_sym, rep_sym = _run_cli(root)
    assert code_sym == 1 and rep_sym["verdict"] == "unproven"
    assert day not in rep_sym["checks"]["sessions"]["sessions"]
    assert all(r["date"] != day for r in rep_sym["checks"]["sessions"]["readmitted"])
    assert any(b["date"] == day and b["reason"] == "quarantine_shard_identity_mismatch"
               for b in rep_sym["checks"]["sessions"]["rejected_symbol_days"])

    # 2. Tamper row 0 fetched_at in original quarantined shard to 2099 without updating any hash.
    shard2 = backup / "store" / "normalized" / "tw_price_1m" / day / f"{sym}.jsonl.gz"
    with gzip.open(shard2, "rt", encoding="utf-8") as fh:
        rows2 = [json.loads(line) for line in fh if line.strip()]
    rows2[0]["fetched_at"] = "2099-01-01T00:00:00Z"
    with gzip.open(shard2, "wt", encoding="utf-8") as fh:
        fh.write("\n".join(json.dumps(r) for r in rows2) + "\n")
    code_ft, rep_ft = _run_cli(backup)
    assert code_ft == 1 and rep_ft["verdict"] == "unproven"
    assert day not in rep_ft["checks"]["sessions"]["sessions"]
    assert all(r["date"] != day for r in rep_ft["checks"]["sessions"]["readmitted"])
    assert any(b["date"] == day and b["reason"] == "raw_source_fetched_at_mismatch"
               for b in rep_ft["checks"]["sessions"]["rejected_symbol_days"])


def test_readmitted_quarantine_raw_open_mismatch_with_synced_hashes_is_rejected_cli(root):
    day, sym = "2026-11-13", "2603"
    store = _setup_2603_readmitted(root, day, sym)
    raw_path = store.raw_path(sym, day)
    with gzip.open(raw_path, "rt", encoding="utf-8") as fh:
        lines = [json.loads(line) for line in fh if line.strip()]
    raw_rows = lines[1:]
    raw_rows[0]["open"] = 103.0
    new_hash = _stable_hash({"rows": raw_rows})
    lines[0]["_envelope"]["response_content_hash"] = new_hash
    with gzip.open(raw_path, "wt", encoding="utf-8") as fh:
        fh.write("\n".join(json.dumps(x) for x in [lines[0], *raw_rows]) + "\n")

    edit(store.quarantine_path(sym, day), original_raw_response_hash=new_hash)
    mpath = store.manifest_path(day)
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    manifest["symbols"][sym]["raw_response_hash"] = new_hash
    write(mpath, manifest)

    code, rep = _run_cli(root)
    assert code == 1 and rep["verdict"] == "unproven"
    assert day not in rep["checks"]["sessions"]["sessions"]
    assert any(b["date"] == day and b["reason"] == "raw_source_shard_mismatch"
               for b in rep["checks"]["sessions"]["rejected_symbol_days"])


def test_readmitted_d_day_original_raw_before_publication_and_backfill_incoming_before_publication_rejected_cli(root, tmp_path):
    import shutil

    # 1. _setup_readmitted_d_day: change only original raw _envelope.fetched_at to 2026-11-09.
    _setup_readmitted_d_day(root)
    raw_path = root / "store" / "raw" / "tw_price_1m" / D / f"{SYMBOL}.raw.jsonl.gz"
    with gzip.open(raw_path, "rt", encoding="utf-8") as fh:
        lines = [json.loads(line) for line in fh if line.strip()]
    lines[0]["_envelope"]["fetched_at"] = "2026-11-09T08:00:00Z"
    with gzip.open(raw_path, "wt", encoding="utf-8") as fh:
        fh.write("\n".join(json.dumps(x) for x in lines) + "\n")
    code, rep = _run_cli(root)
    assert code == 1 and rep["verdict"] == "unproven"
    assert any(b["date"] == D and b["reason"] == "fetched_before_publication"
               for b in rep["checks"]["sessions"]["rejected_symbol_days"])

    # 2. Legitimate shard-less backfill quarantine still passes, but pre-publication incoming raw is rejected.
    from acceptance.test_intraday_hosted import build
    fresh = build(tmp_path / "fresh_bf")
    store = IntradayStore(fresh / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    day, sym = "2026-11-12", "2603"
    q_ts = datetime.fromisoformat(f"{day}T09:00:00+00:00")
    rf_ts = f"{day}T09:30:00+00:00"
    res_ts = datetime.fromisoformat(f"{day}T10:00:00+00:00")
    _quarantine_via_backfill_conflict(store, sym, day, fetched="2026-11-11T08:00:00Z", q_ts=q_ts)
    store.clock = lambda: res_ts
    base_off = official(sym, day)
    rev_off = OfficialRow(
        base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low, base_off.close,
        base_off.volume, base_off.available_at,
        {**base_off.ref, "line_sha256": _sha256(f"{sym}-{day}-revised")},
    )
    res = readmit_after_refetch(
        store,
        OfficialDaily([rev_off], [day]),
        sym,
        day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG,
        raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts),
        clock=lambda: res_ts,
    )
    assert res.outcome == "pass"
    code_bf, rep_bf = _run_cli(fresh)
    assert code_bf == 1 and rep_bf["verdict"] == "unproven"
    assert any(b["date"] == day and b["reason"] == "fetched_before_publication"
               for b in rep_bf["checks"]["sessions"]["rejected_symbol_days"])


def test_readmitted_d_day_fake_detail_minute_and_mixed_sidecar_source_refs_rejected_cli(root, tmp_path):
    import shutil

    _setup_readmitted_d_day(root)
    backup_a = tmp_path / "b_a"
    backup_b = tmp_path / "b_b"
    shutil.copytree(root, backup_a)
    shutil.copytree(root, backup_b)

    # 1. Replace detail.source_refs.minute with {"readmitted_rows_sha256": "garbage"} -> rejected in sessions and chain:c1.
    qpath = root / "store" / "normalized" / "tw_price_1m_quarantine" / D / f"{SYMBOL}.json"
    qrec = json.loads(qpath.read_text(encoding="utf-8"))
    qrec["detail"]["source_refs"]["minute"] = {"readmitted_rows_sha256": "garbage"}
    write(qpath, qrec)
    code1, rep1 = _run_cli(root)
    assert code1 == 1 and rep1["verdict"] == "unproven"
    assert rep1["checks"]["chain:c1"]["status"] == "unproven"
    assert rep1["checks"]["chain:c1"]["reason"] == "readmit_quarantine_binding_mismatch"
    assert any(b["date"] == D and b["reason"] == "readmit_quarantine_binding_mismatch"
               for b in rep1["checks"]["sessions"]["rejected_symbol_days"])

    # 2. Replace detail.source_refs.minute with valid 64-hex readmitted_rows_sha256 without prior refetch evidence.
    qpath_a = backup_a / "store" / "normalized" / "tw_price_1m_quarantine" / D / f"{SYMBOL}.json"
    qrec_a = json.loads(qpath_a.read_text(encoding="utf-8"))
    qrec_a["detail"]["source_refs"]["minute"] = {"readmitted_rows_sha256": "a" * 64, "row_count": 271}
    write(qpath_a, qrec_a)
    code2, rep2 = _run_cli(backup_a)
    assert code2 == 1 and rep2["verdict"] == "unproven"
    assert rep2["checks"]["chain:c1"]["reason"] == "readmit_quarantine_binding_mismatch"

    # 3. Shape A sidecar with extra source_refs.minute.raw_response_hash = "a"*64 -> rejected.
    rec_path = backup_b / RECDIR / D / f"{SYMBOL}.json"
    rec = json.loads(rec_path.read_text(encoding="utf-8"))
    rec["source_refs"]["minute"] = {"raw_response_hash": "a" * 64}
    write(rec_path, rec)
    code3, rep3 = _run_cli(backup_b)
    assert code3 == 1 and rep3["verdict"] == "unproven"
    assert rep3["checks"]["chain:c1"]["reason"] == "minute_source_hash_mismatch"

    # 4. Shape B sidecar with extra source_refs.minute.raw_response_hash = "a"*64 -> rejected.
    store_b = IntradayStore(backup_b / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    rec["source_refs"].pop("minute", None)
    rec["config_hash"] = "stale-config-hash"
    write(rec_path, rec)
    res2 = reconcile_symbol_day(store_b, OfficialDaily([official(SYMBOL, D)], [D]), SYMBOL, D, CFG,
                                clock=lambda: datetime(2026, 11, 10, 10, 5, tzinfo=timezone.utc))
    assert res2.outcome == "pass"
    rec_b = json.loads(rec_path.read_text(encoding="utf-8"))
    rec_b["source_refs"]["minute"]["raw_response_hash"] = "a" * 64
    write(rec_path, rec_b)
    code4, rep4 = _run_cli(backup_b)
    assert code4 == 1 and rep4["verdict"] == "unproven"
    assert rep4["checks"]["chain:c1"]["reason"] == "minute_source_hash_mismatch"


def test_re_quarantined_prior_readmitted_day_passes_with_evidence_and_fails_without_prior_refetch_cli(root):
    from services.source_ingestion.connectors.finmind_taiwan import FinMindTaiwanKBarAdapter

    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    day, sym = "2026-11-12", "2317"
    # Step 1: initial quarantine -> first readmission using native adapter-normalized rows (creates first refetch raw).
    q_ts = datetime.fromisoformat(f"{day}T09:00:00+00:00")
    rf1_ts = f"{day}T09:30:00Z"
    res1_ts = datetime.fromisoformat(f"{day}T10:00:00+00:00")
    bad_rows = bars(sym, day)
    bad_rows[-1]["close"] = 120.0
    init_env = raw_kbar_envelope(sym, day, fetched=f"{day}T08:00:00Z", rows=bad_rows)
    store.clock = lambda: q_ts
    store.put_symbol_day(sym, day, [{**b, "fetched_at": f"{day}T08:00:00Z"} for b in bad_rows], raw_envelope=init_env)
    off1 = OfficialDaily([official(sym, day)], [day])
    assert reconcile_symbol_day(store, off1, sym, day, CFG, clock=lambda: q_ts).outcome == "fail"
    env1 = raw_kbar_envelope(sym, day, fetched=rf1_ts)
    norm1 = FinMindTaiwanKBarAdapter().normalize_kbar_payload(env1["raw_rows"], symbol=sym, session_date=day, fetched_at=rf1_ts)
    good_rows1 = [dict(r.metadata["normalized_row"]) for r in norm1.records]
    store.clock = lambda: res1_ts
    assert readmit_after_refetch(store, off1, sym, day, good_rows1, CFG, raw_envelope=env1, clock=lambda: res1_ts).outcome == "pass"
    first_refetch = next((root / "store" / "raw" / "tw_price_1m" / day).glob(f"{sym}.raw.refetch-*.jsonl.gz"))

    # Step 2: official row revised -> reconcile_symbol_day re-quarantines prior readmitted rows
    # (records detail.source_refs.minute = {"readmitted_rows_sha256": S1, "row_count": 271}).
    bad_off = OfficialRow(sym, day, *(probe.Decimal(str(x)) for x in (100.0, 110.0, 95.0, 130.0, 271 * 100 * 1000)),
                          datetime.fromisoformat(f"{day}T06:30:00+00:00"),
                          {"path": "p.jsonl", "line": 1, "line_sha256": "b" * 64})
    re_q_ts = datetime.fromisoformat(f"{day}T10:15:00+00:00")
    store.clock = lambda: re_q_ts
    re_q = reconcile_symbol_day(store, OfficialDaily([bad_off], [day]), sym, day, CFG, clock=lambda: re_q_ts)
    assert re_q.outcome == "fail"
    qrec2 = json.loads(store.quarantine_path(sym, day).read_text(encoding="utf-8"))
    assert "readmitted_rows_sha256" in qrec2["detail"]["source_refs"]["minute"]

    # Step 3: second refetch passes against revised official row -> passes full CLI check.
    rf2_ts = f"{day}T10:30:00+00:00"
    res2_ts = datetime.fromisoformat(f"{day}T11:00:00+00:00")
    good_rows2 = bars(sym, day)
    good_rows2[-1]["close"] = 130.0
    env2 = raw_kbar_envelope(sym, day, fetched=rf2_ts, rows=good_rows2)
    store.clock = lambda: res2_ts
    res2 = readmit_after_refetch(
        store,
        OfficialDaily([bad_off], [day]),
        sym,
        day,
        [{**b, "fetched_at": rf2_ts} for b in good_rows2],
        CFG,
        raw_envelope=env2,
        clock=lambda: res2_ts,
    )
    assert res2.outcome == "pass", res2
    code_ok, rep_ok = _run_cli(root)
    assert code_ok == 0 and rep_ok["verdict"] == "passed" and day in rep_ok["checks"]["sessions"]["sessions"]

    # Step 4: removing the first refetch raw destroys evidence for detail.source_refs.minute.readmitted_rows_sha256.
    first_refetch.unlink()
    code_bad, rep_bad = _run_cli(root)
    assert code_bad == 1 and rep_bad["verdict"] == "unproven"
    assert any(b["date"] == day and b["reason"] == "readmit_quarantine_binding_mismatch"
               for b in rep_bad["checks"]["sessions"]["rejected_symbol_days"])


# ------------------------------------------------------------------ Review Round 4 CLI Regressions
def _setup_readmitted_t_day(root):
    """Rebuild D+1 (2026-11-11) for 2330 via add_readmitted_day with resolve=09:00Z (before graded_at=10:00Z)."""
    import shutil

    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    for rel in (
        root / "store" / "normalized" / "tw_price_1m" / T,
        root / "store" / "normalized" / "tw_price_1m_reconciled" / T,
        root / "store" / "normalized" / "tw_price_1m_quarantine" / T,
        root / "store" / "raw" / "tw_price_1m" / T,
    ):
        if rel.exists():
            shutil.rmtree(rel)
    add_readmitted_day(
        store,
        SYMBOL,
        T,
        quarantine_time=f"{T}T08:15:00+00:00",
        refetch_time=f"{T}T08:30:00+00:00",
        resolve_time=f"{T}T09:00:00+00:00",
    )
    return store


def test_readmitted_target_day_resolved_after_grade_is_rejected_cli(root):
    _setup_readmitted_t_day(root)
    code_ok, rep_ok = _run_cli(root)
    assert code_ok == 0 and rep_ok["verdict"] == "passed", rep_ok

    late_res = f"{T}T11:00:00Z"  # after graded_at 10:00Z (18:00+08:00), before NOW_TS (2026-12-01)
    edit(root / "store" / "normalized" / "tw_price_1m_quarantine" / T / f"{SYMBOL}.json", resolved_at=late_res)
    edit(root / RECDIR / T / f"{SYMBOL}.json", quarantine_resolved_at=late_res)
    code_bad, rep_bad = _run_cli(root)
    assert code_bad == 1 and rep_bad["verdict"] == "unproven"
    assert rep_bad["checks"]["chain:c1"]["status"] == "unproven"
    assert rep_bad["checks"]["chain:c1"]["reason"] == "quarantine_not_yet_recorded"


def test_readmitted_quarantine_detail_tampering_is_rejected_cli(root, tmp_path):
    import shutil

    _setup_readmitted_t_day(root)
    code_ok, rep_ok = _run_cli(root)
    assert code_ok == 0 and rep_ok["verdict"] == "passed"

    mutations = [
        ("obs_close", lambda q: q["detail"]["observed"].__setitem__("close", "9999"), "readmit_quarantine_binding_mismatch"),
        ("checked_2099", lambda q: q["detail"].__setitem__("checked_at", "2099-01-01T00:00:00Z"), "quarantine_not_yet_recorded"),
        ("checked_after_q", lambda q: q["detail"].__setitem__("checked_at", f"{T}T08:20:00Z"), "readmit_quarantine_binding_mismatch"),
        ("outcome_pass", lambda q: q["detail"].__setitem__("outcome", "pass"), "readmit_quarantine_binding_mismatch"),
        ("violations_empty", lambda q: q["detail"].__setitem__("violations", []), "readmit_quarantine_binding_mismatch"),
    ]
    for label, mutate, want_reason in mutations:
        case_dir = tmp_path / label
        shutil.copytree(root, case_dir)
        qpath = case_dir / "store" / "normalized" / "tw_price_1m_quarantine" / T / f"{SYMBOL}.json"
        qrec = json.loads(qpath.read_text(encoding="utf-8"))
        mutate(qrec)
        write(qpath, qrec)
        code_bad, rep_bad = _run_cli(case_dir)
        assert code_bad == 1 and rep_bad["verdict"] == "unproven", (label, rep_bad)
        assert rep_bad["checks"]["chain:c1"]["reason"] == want_reason, (label, rep_bad["checks"]["chain:c1"])
        assert any(b["date"] == T and b["reason"] == want_reason
                   for b in rep_bad["checks"]["sessions"]["rejected_symbol_days"]), (label, rep_bad["checks"]["sessions"])


def test_readmitted_backfill_quarantine_incoming_rows_tampering_is_rejected_cli(root, tmp_path):
    import shutil

    day, sym = "2026-11-12", "2603"
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    q_ts = datetime.fromisoformat(f"{day}T09:00:00+00:00")
    rf_ts = f"{day}T09:30:00+00:00"
    res_ts = datetime.fromisoformat(f"{day}T10:00:00+00:00")
    _quarantine_via_backfill_conflict(store, sym, day, fetched=f"{day}T08:00:00Z", q_ts=q_ts)
    store.clock = lambda: res_ts
    base_off = official(sym, day)
    rev_off = OfficialRow(
        base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low, base_off.close,
        base_off.volume, base_off.available_at,
        {**base_off.ref, "line_sha256": _sha256(f"{sym}-{day}-revised")},
    )
    res = readmit_after_refetch(
        store,
        OfficialDaily([rev_off], [day]),
        sym,
        day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG,
        raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts),
        clock=lambda: res_ts,
    )
    assert res.outcome == "pass"
    code_ok, rep_ok = _run_cli(root)
    assert code_ok == 0 and rep_ok["verdict"] == "passed"

    mutations = [
        ("in_symbol", lambda q: q["incoming_rows"][0].__setitem__("symbol", "9999"), "quarantine_incoming_row_identity_mismatch"),
        ("in_close", lambda q: q["incoming_rows"][0].__setitem__("close", 9999.0), "readmit_quarantine_binding_mismatch"),
        ("detail_empty", lambda q: q["detail"].__setitem__("conflicting_duplicates", []), "readmit_quarantine_binding_mismatch"),
    ]
    for label, mutate, want_reason in mutations:
        case_dir = tmp_path / label
        shutil.copytree(root, case_dir)
        qpath = case_dir / "store" / "normalized" / "tw_price_1m_quarantine" / day / f"{sym}.json"
        qrec = json.loads(qpath.read_text(encoding="utf-8"))
        mutate(qrec)
        write(qpath, qrec)
        code_bad, rep_bad = _run_cli(case_dir)
        assert code_bad == 1 and rep_bad["verdict"] == "unproven", (label, rep_bad)
        assert any(b["date"] == day and b["reason"] == want_reason
                   for b in rep_bad["checks"]["sessions"]["rejected_symbol_days"]), (label, rep_bad["checks"]["sessions"])


def test_shardless_backfill_readmit_requarantine_and_readmit_passes_and_rejects_missing_originals_cli(root, tmp_path):
    import shutil

    day, sym = "2026-11-12", "2317"
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)

    # Step 1: shard-less backfill conflict quarantine -> raw stored via incoming_raw_refs (orig_raw_hash=None).
    q1_ts = datetime.fromisoformat(f"{day}T09:00:00+00:00")
    _quarantine_via_backfill_conflict(store, sym, day, fetched=f"{day}T08:00:00Z", q_ts=q1_ts)
    assert store.read_manifest(day)["symbols"][sym]["shard"] is None

    # Step 2: first readmit_after_refetch with adapter-normalized close=104 passes.
    rf1_ts = f"{day}T09:30:00Z"
    res1_ts = datetime.fromisoformat(f"{day}T10:00:00+00:00")
    env1 = raw_kbar_envelope(sym, day, fetched=rf1_ts)
    norm1 = FinMindTaiwanKBarAdapter().normalize_kbar_payload(env1["raw_rows"], symbol=sym, session_date=day, fetched_at=rf1_ts)
    good_rows1 = [dict(r.metadata["normalized_row"]) for r in norm1.records]
    store.clock = lambda: res1_ts
    res1 = readmit_after_refetch(store, OfficialDaily([official(sym, day)], [day]), sym, day,
                                 good_rows1, CFG, raw_envelope=env1, clock=lambda: res1_ts)
    assert res1.outcome == "pass"
    first_refetch = next((root / "store" / "raw" / "tw_price_1m" / day).glob(f"{sym}.raw.refetch-*.jsonl.gz"))

    # Step 3: official row revised to close=108 -> reconcile_symbol_day re-quarantines (still shard-less).
    rev_off = OfficialRow(sym, day, *(probe.Decimal(str(x)) for x in (100.0, 110.0, 95.0, 108.0, 271 * 100 * 1000)),
                          datetime.fromisoformat(f"{day}T06:30:00+00:00"),
                          {"path": "p.jsonl", "line": 1, "line_sha256": "c" * 64})
    re_q_ts = datetime.fromisoformat(f"{day}T10:15:00+00:00")
    store.clock = lambda: re_q_ts
    re_q = reconcile_symbol_day(store, OfficialDaily([rev_off], [day]), sym, day, CFG, clock=lambda: re_q_ts)
    assert re_q.outcome == "fail"
    qrec2 = json.loads(store.quarantine_path(sym, day).read_text(encoding="utf-8"))
    assert qrec2["original_raw_response_hash"] is None and qrec2["incoming_raw_refs"]
    assert "readmitted_rows_sha256" in qrec2["detail"]["source_refs"]["minute"]

    # Step 4: second readmit_after_refetch with close=108 passes; read_reconciled_rows returns 271 rows.
    rf2_ts = f"{day}T10:30:00Z"
    res2_ts = datetime.fromisoformat(f"{day}T11:00:00+00:00")
    good_rows2 = bars(sym, day)
    good_rows2[-1]["close"] = 108.0
    env2 = raw_kbar_envelope(sym, day, fetched=rf2_ts, rows=good_rows2)
    norm2 = FinMindTaiwanKBarAdapter().normalize_kbar_payload(env2["raw_rows"], symbol=sym, session_date=day, fetched_at=rf2_ts)
    store.clock = lambda: res2_ts
    res2 = readmit_after_refetch(store, OfficialDaily([rev_off], [day]), sym, day,
                                 [dict(r.metadata["normalized_row"]) for r in norm2.records],
                                 CFG, raw_envelope=env2, clock=lambda: res2_ts)
    assert res2.outcome == "pass"
    assert len(read_reconciled_rows(store, sym, day)) == 271

    code_ok, rep_ok = _run_cli(root)
    assert code_ok == 0 and rep_ok["verdict"] == "passed" and day in rep_ok["checks"]["sessions"]["sessions"], rep_ok

    # Negative 1: delete original incoming raw -> missing_native_raw_source
    neg1 = tmp_path / "neg_missing_in_raw"
    shutil.copytree(root, neg1)
    in_rel = qrec2["incoming_raw_refs"][0]["path"]
    (neg1 / "store" / in_rel).unlink()
    code1, rep1 = _run_cli(neg1)
    assert code1 == 1 and rep1["verdict"] == "unproven"
    assert in_rel in rep1["missing"]
    assert any(b["date"] == day and b["reason"] == "missing_native_raw_source"
               for b in rep1["checks"]["sessions"]["rejected_symbol_days"])

    # Negative 2: delete first refetch raw -> readmit_quarantine_binding_mismatch
    neg2 = tmp_path / "neg_missing_refetch1"
    shutil.copytree(root, neg2)
    (neg2 / "store" / "raw" / "tw_price_1m" / day / first_refetch.name).unlink()
    code2, rep2 = _run_cli(neg2)
    assert code2 == 1 and rep2["verdict"] == "unproven"
    assert any(b["date"] == day and b["reason"] == "readmit_quarantine_binding_mismatch"
               for b in rep2["checks"]["sessions"]["rejected_symbol_days"])

    # Negative 3: strip incoming_raw_refs from quarantine and manifest (with orig_raw_hash=None) -> missing_native_raw_source
    neg3 = tmp_path / "neg_empty_in_refs"
    shutil.copytree(root, neg3)
    nq = neg3 / "store" / "normalized" / "tw_price_1m_quarantine" / day / f"{sym}.json"
    nq_data = json.loads(nq.read_text(encoding="utf-8"))
    nq_data["incoming_raw_refs"] = []
    nq_data["incoming_raw_path"] = None
    nq_data["incoming_raw_response_hash"] = None
    write(nq, nq_data)
    nm = neg3 / "store" / "normalized" / "tw_price_1m" / day / "manifest.json"
    nm_data = json.loads(nm.read_text(encoding="utf-8"))
    nm_data["symbols"][sym]["incoming_raw_refs"] = []
    nm_data["symbols"][sym]["incoming_raw_response_hash"] = None
    write(nm, nm_data)
    code3, rep3 = _run_cli(neg3)
    assert code3 == 1 and rep3["verdict"] == "unproven"
    assert any(b["date"] == day and b["reason"] == "missing_native_raw_source"
               for b in rep3["checks"]["sessions"]["rejected_symbol_days"])


# ------------------------------------------------------------------ Review Round 5 CLI Regressions
def test_put_symbol_day_conflicting_duplicate_in_batch_readmit_verifies_raw_and_rows_cli(root, tmp_path):
    import shutil

    day, sym = "2026-11-12", "2603"
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    q_ts = datetime.fromisoformat(f"{day}T09:00:00+00:00")
    rf_ts = f"{day}T09:30:00+00:00"
    res_ts = datetime.fromisoformat(f"{day}T10:00:00+00:00")

    base_rows = [{**b, "fetched_at": f"{day}T08:00:00Z"} for b in bars(sym, day)]
    # Conflicting duplicate at bar 0: close=101.0 vs 100.5 (same minute 09:00).
    dup_conflict = dict(base_rows[0], close=101.0)
    batch_rows = [dup_conflict, *base_rows]
    batch_env = raw_kbar_envelope(sym, day, fetched=f"{day}T08:00:00Z", rows=batch_rows)
    store.clock = lambda: q_ts
    put = store.put_symbol_day(sym, day, batch_rows, raw_envelope=batch_env)
    assert put.status == "quarantined" and put.reason == "conflicting_duplicate_in_batch"

    store.clock = lambda: res_ts
    res = readmit_after_refetch(
        store,
        OfficialDaily([official(sym, day)], [day]),
        sym,
        day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG,
        raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts),
        clock=lambda: res_ts,
    )
    assert res.outcome == "pass", res
    code_ok, rep_ok = _run_cli(root)
    assert code_ok == 0 and rep_ok["verdict"] == "passed"
    assert {"date": day, "symbol": sym, "resolution": "refetch_reconciled_pass"} in rep_ok["checks"]["sessions"]["readmitted"]

    # Negative 1a: tamper incoming_rows[1].close = 9999.0 while raw stays unchanged -> rejected.
    neg1a = tmp_path / "batch_tamper_close"
    shutil.copytree(root, neg1a)
    q1a = neg1a / "store" / "normalized" / "tw_price_1m_quarantine" / day / f"{sym}.json"
    d1a = json.loads(q1a.read_text(encoding="utf-8"))
    d1a["incoming_rows"][1]["close"] = 9999.0
    write(q1a, d1a)
    c1a, r1a = _run_cli(neg1a)
    assert c1a == 1 and r1a["verdict"] == "unproven"
    assert any(b["date"] == day and b["reason"] == "readmit_quarantine_binding_mismatch"
               for b in r1a["checks"]["sessions"]["rejected_symbol_days"])

    # Negative 1b: tamper incoming_rows[1].fetched_at -> raw_source_fetched_at_mismatch.
    neg1b = tmp_path / "batch_tamper_fetched_at"
    shutil.copytree(root, neg1b)
    q1b = neg1b / "store" / "normalized" / "tw_price_1m_quarantine" / day / f"{sym}.json"
    d1b = json.loads(q1b.read_text(encoding="utf-8"))
    d1b["incoming_rows"][1]["fetched_at"] = f"{day}T08:05:00Z"
    write(q1b, d1b)
    c1b, r1b = _run_cli(neg1b)
    assert c1b == 1 and r1b["verdict"] == "unproven"
    assert any(b["date"] == day and b["reason"] == "raw_source_fetched_at_mismatch"
               for b in r1b["checks"]["sessions"]["rejected_symbol_days"])

    # Negative 1c: remove incoming_raw_path from quarantine -> missing_native_raw_source.
    neg1c = tmp_path / "batch_missing_in_path"
    shutil.copytree(root, neg1c)
    q1c = neg1c / "store" / "normalized" / "tw_price_1m_quarantine" / day / f"{sym}.json"
    d1c = json.loads(q1c.read_text(encoding="utf-8"))
    d1c.pop("incoming_raw_path", None)
    write(q1c, d1c)
    c1c, r1c = _run_cli(neg1c)
    assert c1c == 1 and r1c["verdict"] == "unproven"
    assert any(b["date"] == day and b["reason"] == "missing_native_raw_source"
               for b in r1c["checks"]["sessions"]["rejected_symbol_days"])

    # Negative 1d: quarantine created by put_symbol_day(..., raw_envelope=None) -> missing_native_raw_source.
    from acceptance.test_intraday_hosted import build
    fresh = build(tmp_path / "batch_no_raw_env")
    f_store = IntradayStore(fresh / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    f_store.clock = lambda: q_ts
    put_no_raw = f_store.put_symbol_day(sym, day, batch_rows, raw_envelope=None)
    assert put_no_raw.status == "quarantined" and put_no_raw.reason == "conflicting_duplicate_in_batch"
    f_store.clock = lambda: res_ts
    res_no_raw = readmit_after_refetch(
        f_store,
        OfficialDaily([official(sym, day)], [day]),
        sym,
        day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG,
        raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts),
        clock=lambda: res_ts,
    )
    assert res_no_raw.outcome == "pass"
    c1d, r1d = _run_cli(fresh)
    assert c1d == 1 and r1d["verdict"] == "unproven"
    assert any(b["date"] == day and b["reason"] == "missing_native_raw_source"
               for b in r1d["checks"]["sessions"]["rejected_symbol_days"])


def test_put_symbol_day_conflicting_existing_key_readmit_requires_raw_and_rows_cli(root, tmp_path):
    import shutil

    day, sym = "2026-11-13", "2603"
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    init_ts = datetime.fromisoformat(f"{day}T08:30:00+00:00")
    q_ts = datetime.fromisoformat(f"{day}T09:00:00+00:00")
    rf_ts = f"{day}T09:30:00+00:00"
    res_ts = datetime.fromisoformat(f"{day}T10:00:00+00:00")

    init_rows = [{**b, "fetched_at": f"{day}T08:00:00Z"} for b in bars(sym, day)]
    init_env = raw_kbar_envelope(sym, day, fetched=f"{day}T08:00:00Z", rows=init_rows)
    store.clock = lambda: init_ts
    assert store.put_symbol_day(sym, day, init_rows, raw_envelope=init_env).status == "written"

    bad_rows = [{**b, "fetched_at": f"{day}T08:45:00Z"} for b in bars(sym, day)]
    bad_rows[1]["close"] = 120.0
    bad_env = raw_kbar_envelope(sym, day, fetched=f"{day}T08:45:00Z", rows=bad_rows)
    store.clock = lambda: q_ts
    put_q = store.put_symbol_day(sym, day, bad_rows, raw_envelope=bad_env)
    assert put_q.status == "quarantined" and put_q.reason == "conflicting_content_for_existing_key"

    store.clock = lambda: res_ts
    res = readmit_after_refetch(
        store,
        OfficialDaily([official(sym, day)], [day]),
        sym,
        day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG,
        raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts),
        clock=lambda: res_ts,
    )
    assert res.outcome == "pass", res
    code_ok, rep_ok = _run_cli(root)
    assert code_ok == 0 and rep_ok["verdict"] == "passed"
    assert {"date": day, "symbol": sym, "resolution": "refetch_reconciled_pass"} in rep_ok["checks"]["sessions"]["readmitted"]

    # Negative 2a: tamper incoming_rows[1].close = 9999.0 -> readmit_quarantine_binding_mismatch.
    neg2a = tmp_path / "exist_tamper_close"
    shutil.copytree(root, neg2a)
    q2a = neg2a / "store" / "normalized" / "tw_price_1m_quarantine" / day / f"{sym}.json"
    d2a = json.loads(q2a.read_text(encoding="utf-8"))
    d2a["incoming_rows"][1]["close"] = 9999.0
    write(q2a, d2a)
    c2a, r2a = _run_cli(neg2a)
    assert c2a == 1 and r2a["verdict"] == "unproven"
    assert any(b["date"] == day and b["reason"] == "readmit_quarantine_binding_mismatch"
               for b in r2a["checks"]["sessions"]["rejected_symbol_days"])

    # Negative 2b: tamper incoming_rows[1].close = 9999.0 AND remove incoming_raw_path -> missing_native_raw_source.
    neg2b = tmp_path / "exist_tamper_and_drop_path"
    shutil.copytree(neg2a, neg2b)
    q2b = neg2b / "store" / "normalized" / "tw_price_1m_quarantine" / day / f"{sym}.json"
    d2b = json.loads(q2b.read_text(encoding="utf-8"))
    d2b.pop("incoming_raw_path", None)
    write(q2b, d2b)
    c2b, r2b = _run_cli(neg2b)
    assert c2b == 1 and r2b["verdict"] == "unproven"
    assert any(b["date"] == day and b["reason"] == "missing_native_raw_source"
               for b in r2b["checks"]["sessions"]["rejected_symbol_days"])

    # Negative 2c: remove incoming_raw_path alone -> missing_native_raw_source.
    neg2c = tmp_path / "exist_drop_path_only"
    shutil.copytree(root, neg2c)
    q2c = neg2c / "store" / "normalized" / "tw_price_1m_quarantine" / day / f"{sym}.json"
    d2c = json.loads(q2c.read_text(encoding="utf-8"))
    d2c.pop("incoming_raw_path", None)
    write(q2c, d2c)
    c2c, r2c = _run_cli(neg2c)
    assert c2c == 1 and r2c["verdict"] == "unproven"
    assert any(b["date"] == day and b["reason"] == "missing_native_raw_source"
               for b in r2c["checks"]["sessions"]["rejected_symbol_days"])

    # Negative 2d: tamper incoming_rows[1].fetched_at -> raw_source_fetched_at_mismatch.
    neg2d = tmp_path / "exist_tamper_fetched_at"
    shutil.copytree(root, neg2d)
    q2d = neg2d / "store" / "normalized" / "tw_price_1m_quarantine" / day / f"{sym}.json"
    d2d = json.loads(q2d.read_text(encoding="utf-8"))
    d2d["incoming_rows"][1]["fetched_at"] = f"{day}T08:50:00Z"
    write(q2d, d2d)
    c2d, r2d = _run_cli(neg2d)
    assert c2d == 1 and r2d["verdict"] == "unproven"
    assert any(b["date"] == day and b["reason"] == "raw_source_fetched_at_mismatch"
               for b in r2d["checks"]["sessions"]["rejected_symbol_days"])


def test_same_official_hash_contradiction_rejected_while_revised_hash_passes_cli(root, tmp_path):
    import shutil

    _setup_readmitted_t_day(root)
    code_ok, rep_ok = _run_cli(root)
    assert code_ok == 0 and rep_ok["verdict"] == "passed"

    # Negative 3a: mutate ONLY quarantine detail.official.open 100.0 -> 100.5 (same source_refs.official.line_sha256).
    neg3a = tmp_path / "same_hash_q_detail"
    shutil.copytree(root, neg3a)
    q3a = neg3a / "store" / "normalized" / "tw_price_1m_quarantine" / T / f"{SYMBOL}.json"
    dq = json.loads(q3a.read_text(encoding="utf-8"))
    dq["detail"]["official"]["open"] = "100.5"
    write(q3a, dq)
    c3a, r3a = _run_cli(neg3a)
    assert c3a == 1 and r3a["verdict"] == "unproven"
    assert r3a["checks"]["chain:c1"]["reason"] == "readmit_quarantine_binding_mismatch"
    assert any(b["date"] == T and b["reason"] == "readmit_quarantine_binding_mismatch"
               for b in r3a["checks"]["sessions"]["rejected_symbol_days"])

    # Negative 3b: mutate ONLY readmitted sidecar official.open 100.0 -> 100.5 (same line_sha256).
    neg3b = tmp_path / "same_hash_sidecar"
    shutil.copytree(root, neg3b)
    s3b = neg3b / RECDIR / T / f"{SYMBOL}.json"
    ds = json.loads(s3b.read_text(encoding="utf-8"))
    ds["official"]["open"] = "100.5"
    write(s3b, ds)
    c3b, r3b = _run_cli(neg3b)
    assert c3b == 1 and r3b["verdict"] == "unproven"
    assert r3b["checks"]["chain:c1"]["reason"] == "readmit_quarantine_binding_mismatch"
    assert any(b["date"] == T and b["reason"] == "readmit_quarantine_binding_mismatch"
               for b in r3b["checks"]["sessions"]["rejected_symbol_days"])

    # Positive 3c: legitimate official revision with a DIFFERENT line_sha256 and revised official.open = 100.5.
    pos3c = tmp_path / "revised_official_diff_hash"
    shutil.copytree(root, pos3c)
    for rel in (
        pos3c / "store" / "normalized" / "tw_price_1m" / T,
        pos3c / "store" / "normalized" / "tw_price_1m_reconciled" / T,
        pos3c / "store" / "normalized" / "tw_price_1m_quarantine" / T,
        pos3c / "store" / "raw" / "tw_price_1m" / T,
    ):
        if rel.exists():
            shutil.rmtree(rel)
    p_store = IntradayStore(pos3c / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    q_ts = datetime.fromisoformat(f"{T}T08:15:00+00:00")
    rf_ts = f"{T}T08:30:00+00:00"
    res_ts = datetime.fromisoformat(f"{T}T09:00:00+00:00")
    bad_rows = bars(SYMBOL, T)
    bad_rows[-1]["close"] = 120.0
    p_store.clock = lambda: q_ts
    p_store.put_symbol_day(
        SYMBOL, T, [{**b, "fetched_at": f"{T}T08:00:00Z"} for b in bad_rows],
        raw_envelope=raw_kbar_envelope(SYMBOL, T, fetched=f"{T}T08:00:00Z", rows=bad_rows),
    )
    orig_off = official(SYMBOL, T)
    assert reconcile_symbol_day(p_store, OfficialDaily([orig_off], [T]), SYMBOL, T, CFG, clock=lambda: q_ts).outcome == "fail"
    rev_off = OfficialRow(
        SYMBOL, T, probe.Decimal("100.5"), orig_off.high, orig_off.low, orig_off.close, orig_off.volume,
        orig_off.available_at, {"path": "p.jsonl", "line": 2, "line_sha256": _sha256(f"{SYMBOL}-{T}-rev2")},
    )
    p_store.clock = lambda: res_ts
    res_rev = readmit_after_refetch(
        p_store, OfficialDaily([rev_off], [T]), SYMBOL, T,
        [{**b, "fetched_at": rf_ts} for b in bars(SYMBOL, T)], CFG,
        raw_envelope=raw_kbar_envelope(SYMBOL, T, fetched=rf_ts), clock=lambda: res_ts,
    )
    assert res_rev.outcome == "pass", res_rev
    c3c, r3c = _run_cli(pos3c)
    assert c3c == 0 and r3c["verdict"] == "passed", r3c


def test_readmitted_sidecar_config_tolerances_and_shape_a_b_observed_cli(root, tmp_path):
    import shutil

    _setup_readmitted_t_day(root)
    code_ok, rep_ok = _run_cli(root)
    assert code_ok == 0 and rep_ok["verdict"] == "passed"
    sidecar_rel = f"{RECDIR}/{T}/{SYMBOL}.json"
    shape_a_rec = json.loads((root / sidecar_rel).read_text(encoding="utf-8"))
    assert set(shape_a_rec["observed"].keys()) == {"open", "high", "low", "close", "volume", "bar_count"}

    # Negative 4b-4f: Shape A config_hash, tolerances, and observed completeness checks.
    shape_a_cases = [
        ("del_config_hash", lambda r: r.pop("config_hash", None), "missing_native_fields",
         f"reconciliation record {T}/{SYMBOL}.json:config_hash"),
        ("del_tolerances", lambda r: r.pop("tolerances", None), "missing_native_fields",
         f"reconciliation record {T}/{SYMBOL}.json:tolerances"),
        ("tamper_price_pct", lambda r: r["tolerances"].__setitem__("price_pct", "0.99"),
         "reconciliation_config_mismatch", None),
        ("tamper_config_hash", lambda r: r.__setitem__("config_hash", "0" * 64),
         "reconciliation_config_mismatch", None),
        ("extra_observed_key", lambda r: r["observed"].__setitem__("extra", 1),
         "observed_not_original_minutes", None),
        ("missing_bar_count", lambda r: r["observed"].pop("bar_count", None),
         "observed_not_original_minutes", None),
    ]
    for label, mutate, want_reason, want_missing in shape_a_cases:
        case_dir = tmp_path / label
        shutil.copytree(root, case_dir)
        rec_path = case_dir / sidecar_rel
        rec = json.loads(rec_path.read_text(encoding="utf-8"))
        mutate(rec)
        write(rec_path, rec)
        code_bad, rep_bad = _run_cli(case_dir)
        assert code_bad == 1 and rep_bad["verdict"] == "unproven", (label, rep_bad)
        assert rep_bad["checks"]["chain:c1"]["reason"] == want_reason, (label, rep_bad["checks"]["chain:c1"])
        assert any(b["date"] == T and b["reason"] == want_reason
                   for b in rep_bad["checks"]["sessions"]["rejected_symbol_days"]), (label, rep_bad["checks"]["sessions"])
        if want_missing is not None:
            assert want_missing in rep_bad["missing"], (label, rep_bad["missing"])

    # Positive 4g: rewrite Shape A -> Shape B via real reconcile_symbol_day at 09:00Z (matching settlement observed_at).
    shape_b_dir = tmp_path / "shape_b"
    shutil.copytree(root, shape_b_dir)
    rec_path_b = shape_b_dir / sidecar_rel
    rec_b = json.loads(rec_path_b.read_text(encoding="utf-8"))
    rec_b["config_hash"] = "stale-config-hash"
    write(rec_path_b, rec_b)
    b_store = IntradayStore(shape_b_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    res_b = reconcile_symbol_day(
        b_store, OfficialDaily([official(SYMBOL, T)], [T]), SYMBOL, T, CFG,
        clock=lambda: datetime.fromisoformat(f"{T}T09:00:00+00:00"),
    )
    assert res_b.outcome == "pass" and not res_b.unchanged
    reconciled_b = json.loads(rec_path_b.read_text(encoding="utf-8"))
    assert "readmitted_rows_sha256" in reconciled_b["source_refs"]["minute"]
    assert {"raw_volume", "coverage", "longest_missing_run"} <= set(reconciled_b["observed"].keys())
    c_b_ok, rep_b_ok = _run_cli(shape_b_dir)
    assert c_b_ok == 0 and rep_b_ok["verdict"] == "passed", rep_b_ok

    # Negative 4h: deleting raw_volume, coverage, or longest_missing_run from Shape B observed -> rejected.
    for missing_key in ("raw_volume", "coverage", "longest_missing_run"):
        case_dir = tmp_path / f"shape_b_del_{missing_key}"
        shutil.copytree(shape_b_dir, case_dir)
        rp = case_dir / sidecar_rel
        rd = json.loads(rp.read_text(encoding="utf-8"))
        rd["observed"].pop(missing_key)
        write(rp, rd)
        cb, rb = _run_cli(case_dir)
        assert cb == 1 and rb["verdict"] == "unproven", (missing_key, rb)
        assert rb["checks"]["chain:c1"]["reason"] == "observed_not_original_minutes", (missing_key, rb["checks"]["chain:c1"])
        assert any(b["date"] == T and b["reason"] == "observed_not_original_minutes"
                   for b in rb["checks"]["sessions"]["rejected_symbol_days"]), (missing_key, rb["checks"]["sessions"])


# ------------------------------------------------------------------ Review Round 6 CLI Regressions
def test_readmitted_quarantine_volume_basis_components_verified_cli(root, tmp_path):
    import shutil
    from acceptance.test_intraday_hosted import build

    day, sym = "2026-11-13", "2603"
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    q_ts = datetime.fromisoformat(f"{day}T09:00:00+00:00")
    comp_avail = datetime.fromisoformat(f"{day}T08:00:00+00:00")
    rf_ts = f"{day}T09:30:00+00:00"
    res_ts = datetime.fromisoformat(f"{day}T10:00:00+00:00")

    bad_rows = [{**b, "fetched_at": f"{day}T08:00:00Z"} for b in bars(sym, day)]
    bad_rows[-1]["close"] = 120.0
    init_env = raw_kbar_envelope(sym, day, fetched=f"{day}T08:00:00Z", rows=bad_rows)
    store.clock = lambda: q_ts
    store.put_symbol_day(sym, day, bad_rows, raw_envelope=init_env)

    base_off = official(sym, day)
    off_row = OfficialRow(
        base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low, base_off.close,
        base_off.volume, base_off.available_at, base_off.ref, market="TWSE",
    )
    comps = [
        VolumeComponent(
            sym, day, "TWSE", cat, probe.Decimal("1"), "shares", comp_avail,
            {"path": "c.jsonl", "line": idx + 1, "line_sha256": _sha256(f"{sym}-{day}-{cat}")},
        )
        for idx, cat in enumerate(CFG.volume_component_categories)
    ]
    off_daily = OfficialDaily([off_row], [day], comps)
    q_res = reconcile_symbol_day(store, off_daily, sym, day, CFG, clock=lambda: q_ts)
    assert q_res.outcome == "fail"

    store.clock = lambda: res_ts
    res = readmit_after_refetch(
        store,
        off_daily,
        sym,
        day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG,
        raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts),
        clock=lambda: res_ts,
    )
    assert res.outcome == "pass", res
    code_ok, rep_ok = _run_cli(root)
    assert code_ok == 0 and rep_ok["verdict"] == "passed", rep_ok
    assert {"date": day, "symbol": sym, "resolution": "refetch_reconciled_pass"} in rep_ok["checks"]["sessions"]["readmitted"]

    def _mutate_comp0_avail_2099(q):
        q["detail"]["source_refs"]["volume_basis"]["components"][0]["available_at"] = "2099-01-01T00:00:00Z"

    def _mutate_comp0_avail_0830(q):
        q["detail"]["source_refs"]["volume_basis"]["components"][0]["available_at"] = f"{day}T08:30:00Z"

    def _mutate_comp0_shares_huge(q):
        q["detail"]["source_refs"]["volume_basis"]["components"][0]["shares"] = "100000000"

    def _mutate_comp0_shares_two(q):
        q["detail"]["source_refs"]["volume_basis"]["components"][0]["shares"] = "2"

    negatives = [
        ("comp_avail_2099", _mutate_comp0_avail_2099, "component_after_reconciled"),
        ("comp_avail_0830", _mutate_comp0_avail_0830, "component_available_at_mismatch"),
        ("comp_shares_huge", _mutate_comp0_shares_huge, "components_exceed_official_total"),
        ("comp_shares_two", _mutate_comp0_shares_two, "volume_basis_invalid"),
    ]
    for label, mutate, want_reason in negatives:
        case_dir = tmp_path / label
        shutil.copytree(root, case_dir)
        qpath = case_dir / "store" / "normalized" / "tw_price_1m_quarantine" / day / f"{sym}.json"
        qrec = json.loads(qpath.read_text(encoding="utf-8"))
        mutate(qrec)
        write(qpath, qrec)
        c_bad, r_bad = _run_cli(case_dir)
        assert c_bad == 1 and r_bad["verdict"] == "unproven", (label, r_bad)
        assert day not in r_bad["checks"]["sessions"]["sessions"], (label, r_bad["checks"]["sessions"])
        assert all(r["date"] != day for r in r_bad["checks"]["sessions"]["readmitted"]), (label, r_bad["checks"]["sessions"])
        assert any(b["date"] == day and b["reason"] == want_reason
                   for b in r_bad["checks"]["sessions"]["rejected_symbol_days"]), (label, r_bad["checks"]["sessions"])

    # Positive 1e: legitimate status="unavailable" quarantine (missing 1 component) -> readmit with all 4 passes.
    unavail_dir = tmp_path / "unavail_vb"
    build(unavail_dir)
    u_store = IntradayStore(unavail_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    u_store.clock = lambda: q_ts
    u_store.put_symbol_day(sym, day, bad_rows, raw_envelope=init_env)
    u_q = reconcile_symbol_day(u_store, OfficialDaily([off_row], [day], comps[:3]), sym, day, CFG, clock=lambda: q_ts)
    assert u_q.outcome == "fail"
    u_qrec = json.loads(u_store.quarantine_path(sym, day).read_text(encoding="utf-8"))
    assert u_qrec["detail"]["source_refs"]["volume_basis"]["status"] == "unavailable"
    u_store.clock = lambda: res_ts
    u_res = readmit_after_refetch(
        u_store,
        off_daily,
        sym,
        day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG,
        raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts),
        clock=lambda: res_ts,
    )
    assert u_res.outcome == "pass", u_res
    c_u, r_u = _run_cli(unavail_dir)
    assert c_u == 0 and r_u["verdict"] == "passed", r_u
    assert {"date": day, "symbol": sym, "resolution": "refetch_reconciled_pass"} in r_u["checks"]["sessions"]["readmitted"]


def test_repeated_same_reason_backfill_quarantine_readmit_and_write_time_bounds_cli(root, tmp_path):
    import shutil

    day, sym = "2026-11-12", "2603"
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    q1_ts = datetime.fromisoformat(f"{day}T08:15:00+00:00")
    q2_ts = datetime.fromisoformat(f"{day}T09:00:00+00:00")
    rf_ts = f"{day}T09:30:00+00:00"
    res_ts = datetime.fromisoformat(f"{day}T10:00:00+00:00")

    _quarantine_via_backfill_conflict(store, sym, day, fetched=f"{day}T08:00:00Z", q_ts=q1_ts)
    _quarantine_via_backfill_conflict(store, sym, day, fetched=f"{day}T08:30:00Z", q_ts=q2_ts)

    qrec = json.loads(store.quarantine_path(sym, day).read_text(encoding="utf-8"))
    assert qrec["quarantined_at"] == f"{day}T08:15:00Z"
    assert len(qrec["incoming_raw_refs"]) == 2
    manifest = store.read_manifest(day)
    assert manifest["symbols"][sym]["stored_at"] == f"{day}T09:00:00Z"

    base_off = official(sym, day)
    rev_off = OfficialRow(
        base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low, base_off.close,
        base_off.volume, base_off.available_at,
        {**base_off.ref, "line_sha256": _sha256(f"{sym}-{day}-revised")},
    )
    store.clock = lambda: res_ts
    res = readmit_after_refetch(
        store,
        OfficialDaily([rev_off], [day]),
        sym,
        day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG,
        raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts),
        clock=lambda: res_ts,
    )
    assert res.outcome == "pass", res
    assert len(read_reconciled_rows(store, sym, day)) == 271

    code_ok, rep_ok = _run_cli(root)
    assert code_ok == 0 and rep_ok["verdict"] == "passed", rep_ok
    assert day in rep_ok["checks"]["sessions"]["sessions"]
    assert {"date": day, "symbol": sym, "resolution": "refetch_reconciled_pass"} in rep_ok["checks"]["sessions"]["readmitted"]

    def _tamper_raw_fetched(raw_path, new_fetched):
        with gzip.open(raw_path, "rt", encoding="utf-8") as fh:
            lines = [json.loads(line) for line in fh if line.strip()]
        lines[0]["_envelope"]["fetched_at"] = new_fetched
        if isinstance(lines[0]["_envelope"].get("quota_meta"), dict):
            lines[0]["_envelope"]["quota_meta"]["fetched_at"] = new_fetched
        with gzip.open(raw_path, "wt", encoding="utf-8") as fh:
            fh.write("\n".join(json.dumps(x) for x in lines) + "\n")

    # Negative 2a: 1st raw fetched_at tampered to 08:20Z (> q_at 08:15Z, < stored_at 09:00Z) -> rejected.
    neg2a = tmp_path / "first_raw_after_q_at"
    shutil.copytree(root, neg2a)
    _tamper_raw_fetched(neg2a / "store" / qrec["incoming_raw_refs"][0]["path"], f"{day}T08:20:00Z")
    c2a, r2a = _run_cli(neg2a)
    assert c2a == 1 and r2a["verdict"] == "unproven"
    assert any(b["date"] == day and b["reason"] == "raw_source_fetched_at_mismatch"
               for b in r2a["checks"]["sessions"]["rejected_symbol_days"])

    # Negative 2b: 2nd conflict raw + incoming_rows fetched_at tampered to 09:05Z (> stored_at 09:00Z) -> rejected.
    neg2b = tmp_path / "second_raw_after_stored_at"
    shutil.copytree(root, neg2b)
    _tamper_raw_fetched(neg2b / "store" / qrec["incoming_raw_refs"][1]["path"], f"{day}T09:05:00Z")
    q2b_path = neg2b / "store" / "normalized" / "tw_price_1m_quarantine" / day / f"{sym}.json"
    q2b = json.loads(q2b_path.read_text(encoding="utf-8"))
    for row in q2b["incoming_rows"]:
        row["fetched_at"] = f"{day}T09:05:00Z"
    write(q2b_path, q2b)
    c2b, r2b = _run_cli(neg2b)
    assert c2b == 1 and r2b["verdict"] == "unproven"
    assert any(b["date"] == day and b["reason"] == "raw_source_fetched_at_mismatch"
               for b in r2b["checks"]["sessions"]["rejected_symbol_days"])

    # Negative 2c-2f: manifest stored_at ordering/future/missing checks.
    manifest_cases = [
        ("stored_before_q_at", lambda e: e.__setitem__("stored_at", f"{day}T08:10:00Z"), "readmit_time_order", None),
        ("stored_after_res_at", lambda e: e.__setitem__("stored_at", f"{day}T10:05:00Z"), "readmit_time_order", None),
        ("stored_future_2099", lambda e: e.__setitem__("stored_at", "2099-01-01T00:00:00Z"), "quarantine_not_yet_recorded", None),
        ("stored_missing", lambda e: e.pop("stored_at", None), "invalid_or_missing_time",
         f"normalized/tw_price_1m/{day}/manifest.json:symbols.{sym}.stored_at"),
    ]
    for label, mutate, want_reason, want_missing in manifest_cases:
        case_dir = tmp_path / label
        shutil.copytree(root, case_dir)
        mpath = case_dir / "store" / "normalized" / "tw_price_1m" / day / "manifest.json"
        mdata = json.loads(mpath.read_text(encoding="utf-8"))
        mutate(mdata["symbols"][sym])
        write(mpath, mdata)
        cb, rb = _run_cli(case_dir)
        assert cb == 1 and rb["verdict"] == "unproven", (label, rb)
        assert any(b["date"] == day and b["reason"] == want_reason
                   for b in rb["checks"]["sessions"]["rejected_symbol_days"]), (label, rb["checks"]["sessions"])
        if want_missing is not None:
            assert want_missing in rb["missing"], (label, rb["missing"])


# ------------------------------------------------------------------ Review Round 7 CLI Regressions
def _drop_base_sessions(root, days=("2026-10-13", "2026-10-14")):
    """Drop non-chain, non-quarantine base days so 19 real sessions remain before adding a 20th."""
    import shutil

    for day in days:
        for folder in ("normalized/tw_price_1m", "normalized/tw_price_1m_reconciled", "raw/tw_price_1m"):
            p = root / "store" / folder / day
            if p.exists():
                shutil.rmtree(p)


def test_round7_repeated_backfill_missing_first_raw_and_order_rejected_cli(root, tmp_path):
    import shutil

    _drop_base_sessions(root)
    day, sym = "2026-11-12", "2603"
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    q1_ts = datetime.fromisoformat(f"{day}T08:15:00+00:00")
    q2_ts = datetime.fromisoformat(f"{day}T09:00:00+00:00")
    rf_ts = f"{day}T09:30:00+00:00"
    res_ts = datetime.fromisoformat(f"{day}T10:00:00+00:00")

    _quarantine_via_backfill_conflict(store, sym, day, fetched=f"{day}T08:00:00Z", q_ts=q1_ts)
    _quarantine_via_backfill_conflict(store, sym, day, fetched=f"{day}T08:30:00Z", q_ts=q2_ts)

    base_off = official(sym, day)
    rev_off = OfficialRow(
        base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low, base_off.close,
        base_off.volume, base_off.available_at,
        {**base_off.ref, "line_sha256": _sha256(f"{sym}-{day}-r7-revised")},
    )
    store.clock = lambda: res_ts
    res = readmit_after_refetch(
        store,
        OfficialDaily([rev_off], [day]),
        sym,
        day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG,
        raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts),
        clock=lambda: res_ts,
    )
    assert res.outcome == "pass", res

    code_ok, rep_ok = _run_cli(root)
    assert code_ok == 0 and rep_ok["verdict"] == "passed", rep_ok
    assert rep_ok["checks"]["sessions"]["session_count"] == 20

    raw_main_rel = f"raw/tw_price_1m/{day}/{sym}.raw.jsonl.gz"

    # Negative 1a (exact Codex repro): drop incoming_raw_refs[0] from qrec + manifest AND unlink raw.jsonl.gz.
    neg1a = tmp_path / "drop_first_ref_and_raw"
    shutil.copytree(root, neg1a)
    (neg1a / "store" / raw_main_rel).unlink()
    for p in (
        neg1a / "store" / "normalized" / "tw_price_1m_quarantine" / day / f"{sym}.json",
        neg1a / "store" / "normalized" / "tw_price_1m" / day / "manifest.json",
    ):
        data = json.loads(p.read_text(encoding="utf-8"))
        target = data["symbols"][sym] if "symbols" in data else data
        target["incoming_raw_refs"] = target["incoming_raw_refs"][1:]
        write(p, data)
    c1a, r1a = _run_cli(neg1a)
    assert c1a == 1 and r1a["verdict"] == "unproven", r1a
    assert r1a["checks"]["sessions"]["session_count"] == 19
    assert raw_main_rel in r1a["missing"]
    assert any(b["date"] == day and b["reason"] == "missing_native_raw_source"
               for b in r1a["checks"]["sessions"]["rejected_symbol_days"])

    # Negative 1b: keep incoming_raw_refs[0] pointing to raw_main_rel, unlink raw_main_rel from disk.
    neg1b = tmp_path / "unlink_first_raw_only"
    shutil.copytree(root, neg1b)
    (neg1b / "store" / raw_main_rel).unlink()
    c1b, r1b = _run_cli(neg1b)
    assert c1b == 1 and r1b["verdict"] == "unproven", r1b
    assert r1b["checks"]["sessions"]["session_count"] == 19
    assert raw_main_rel in r1b["missing"]
    assert any(b["date"] == day and b["reason"] == "missing_native_raw_source"
               for b in r1b["checks"]["sessions"]["rejected_symbol_days"])

    # Negative 1c: swap incoming_raw_refs order [conflict, raw_main] -> readmit_quarantine_binding_mismatch.
    neg1c = tmp_path / "swap_refs_order"
    shutil.copytree(root, neg1c)
    for p in (
        neg1c / "store" / "normalized" / "tw_price_1m_quarantine" / day / f"{sym}.json",
        neg1c / "store" / "normalized" / "tw_price_1m" / day / "manifest.json",
    ):
        data = json.loads(p.read_text(encoding="utf-8"))
        target = data["symbols"][sym] if "symbols" in data else data
        target["incoming_raw_refs"] = list(reversed(target["incoming_raw_refs"]))
        write(p, data)
    c1c, r1c = _run_cli(neg1c)
    assert c1c == 1 and r1c["verdict"] == "unproven", r1c
    assert r1c["checks"]["sessions"]["session_count"] == 19
    assert any(b["date"] == day and b["reason"] == "readmit_quarantine_binding_mismatch"
               for b in r1c["checks"]["sessions"]["rejected_symbol_days"])


def test_round7_unavailable_volume_basis_consistency_cli(root, tmp_path):
    import shutil

    _drop_base_sessions(root)
    day, sym = "2026-11-13", "2603"
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    q_ts = datetime.fromisoformat(f"{day}T09:00:00+00:00")
    comp_avail = datetime.fromisoformat(f"{day}T08:00:00+00:00")
    rf_ts = f"{day}T09:30:00+00:00"
    res_ts = datetime.fromisoformat(f"{day}T10:00:00+00:00")

    # OHLCV matches official(sym, day) cleanly; quarantine is solely due to component_category_missing:block.
    clean_rows = [{**b, "fetched_at": f"{day}T08:00:00Z"} for b in bars(sym, day)]
    init_env = raw_kbar_envelope(sym, day, fetched=f"{day}T08:00:00Z", rows=clean_rows)
    store.clock = lambda: q_ts
    store.put_symbol_day(sym, day, clean_rows, raw_envelope=init_env)

    base_off = official(sym, day)
    off_row = OfficialRow(
        base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low, base_off.close,
        base_off.volume, base_off.available_at, base_off.ref, market="TWSE",
    )
    comps = [
        VolumeComponent(
            sym, day, "TWSE", cat, probe.Decimal("1"), "shares", comp_avail,
            {"path": "c.jsonl", "line": idx + 1, "line_sha256": _sha256(f"{sym}-{day}-r7-{cat}")},
        )
        for idx, cat in enumerate(CFG.volume_component_categories)
    ]
    non_block = [c for c in comps if c.category != "block"]
    assert len(non_block) == 3
    q_res = reconcile_symbol_day(store, OfficialDaily([off_row], [day], non_block), sym, day, CFG, clock=lambda: q_ts)
    assert q_res.outcome == "fail"
    orig_q = json.loads(store.quarantine_path(sym, day).read_text(encoding="utf-8"))
    assert orig_q["detail"]["source_refs"]["volume_basis"]["status"] == "unavailable"
    assert orig_q["detail"]["source_refs"]["volume_basis"]["reason"] == "component_category_missing:block"

    store.clock = lambda: res_ts
    res = readmit_after_refetch(
        store,
        OfficialDaily([off_row], [day], comps),
        sym,
        day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG,
        raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts),
        clock=lambda: res_ts,
    )
    assert res.outcome == "pass", res

    code_ok, rep_ok = _run_cli(root)
    assert code_ok == 0 and rep_ok["verdict"] == "passed", rep_ok
    assert rep_ok["checks"]["sessions"]["session_count"] == 20

    def _set_vb_reason(q, new_reason):
        q["detail"]["source_refs"]["volume_basis"]["reason"] = new_reason
        q["detail"]["violations"][0]["basis_reason"] = new_reason

    def _clear_components(q):
        q["detail"]["source_refs"]["volume_basis"]["components"] = []

    def _add_block_component(q):
        vb_comps = q["detail"]["source_refs"]["volume_basis"]["components"]
        vb_comps.append({**vb_comps[0], "category": "block"})

    def _drop_second_component(q):
        vb_comps = q["detail"]["source_refs"]["volume_basis"]["components"]
        vb_comps.pop()

    def _fabricate_avail_unknown(q):
        _set_vb_reason(q, "component_availability_unknown")

    def _fabricate_exceed_total(q):
        _add_block_component(q)
        _set_vb_reason(q, "components_exceed_official_total")

    negatives = [
        ("empty_components", _clear_components),
        ("all_four_categories_with_missing_reason", _add_block_component),
        ("two_categories_missing_only_one_named", _drop_second_component),
        ("fake_availability_unknown", _fabricate_avail_unknown),
        ("fake_exceed_total", _fabricate_exceed_total),
    ]
    for label, mutate in negatives:
        case_dir = tmp_path / label
        shutil.copytree(root, case_dir)
        qpath = case_dir / "store" / "normalized" / "tw_price_1m_quarantine" / day / f"{sym}.json"
        qrec = json.loads(qpath.read_text(encoding="utf-8"))
        mutate(qrec)
        write(qpath, qrec)
        cb, rb = _run_cli(case_dir)
        assert cb == 1 and rb["verdict"] == "unproven", (label, rb)
        assert rb["checks"]["sessions"]["session_count"] == 19, (label, rb["checks"]["sessions"])
        assert any(b["date"] == day and b["reason"] == "readmit_quarantine_binding_mismatch"
                   for b in rb["checks"]["sessions"]["rejected_symbol_days"]), (label, rb["checks"]["sessions"])


def test_round7_release_binding_pcb_only_passes_cli(root):
    make_pcb_only(root)
    rebind_native_lifecycle(root)
    code, rep = _run_cli(root)
    assert code == 0 and rep["verdict"] == "passed", rep


@pytest.mark.parametrize("bad_val", ["   ", False, [], " bind-2 "])
def test_round7_release_binding_invalid_binding_id_types_rejected_cli(root, tmp_path, bad_val):
    import shutil

    case_dir = tmp_path / "bad_binding"
    shutil.copytree(root, case_dir)
    make_pcb_only(case_dir)
    rebind_native_lifecycle(case_dir)
    chain_edit(case_dir, "settlement.json", lambda v: (
        v.__setitem__("replacement_binding_id", bad_val),
        v["release_binding"].__setitem__("binding_id", bad_val),
    ))
    code, rep = _run_cli(case_dir)
    assert code == 1 and rep["verdict"] == "unproven", rep
    assert rep["checks"]["chain:c1"]["reason"] == "release_binding_conflict"


@pytest.mark.parametrize("field,want_reason", [
    ("runtime_id", "release_binding_other_runtime"),
    ("capital_pool_id", "release_binding_other_capital_pool"),
])
@pytest.mark.parametrize("bad_val", ["   ", False, [], " padded-id "])
def test_round7_release_binding_invalid_runtime_or_pool_types_rejected_cli(root, tmp_path, field, want_reason, bad_val):
    import shutil

    case_dir = tmp_path / f"bad_{field}"
    shutil.copytree(root, case_dir)
    make_pcb_only(case_dir)
    rebind_native_lifecycle(case_dir)
    chain_edit(case_dir, "decision.json", lambda v: v["metadata"].__setitem__(field, bad_val))
    chain_edit(case_dir, "settlement.json", lambda v: v["release_binding"].__setitem__(field, bad_val))
    code, rep = _run_cli(case_dir)
    assert code == 1 and rep["verdict"] == "unproven", rep
    assert rep["checks"]["chain:c1"]["reason"] == want_reason


# ------------------------------------------------------------------ Review Round 8 CLI Regressions
def _write_component_snapshot(snap_dir, sym, day, items, avail_iso):
    comp_file = snap_dir / "normalized" / "tw_price_daily_volume_components" / f"{day}.jsonl"
    comp_file.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(
            {
                "source_id": f"twse-{cat}",
                "metadata": {
                    "available_time": avail_iso,
                    "body": {
                        "symbol": sym,
                        "date": day,
                        "market": "TWSE",
                        "category": cat,
                        "volume": str(shares),
                        "unit": "shares",
                        "available_time": avail_iso,
                    },
                },
            },
            sort_keys=True,
        )
        for cat, shares in items
    ]
    comp_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return OfficialDaily._load_components(snap_dir)


def _write_raw_gz(raw_path, envelope):
    header = {k: v for k, v in envelope.items() if k != "raw_rows"}
    lines = [_canonical({"_envelope": header}), *(_canonical(r) for r in envelope.get("raw_rows") or ())]
    with gzip.open(raw_path, "wt", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def test_round8_volume_basis_component_ref_and_hash_consistency_cli(root, tmp_path):
    import shutil
    from acceptance.test_intraday_hosted import build

    _drop_base_sessions(root)
    day, sym = "2026-11-13", "2603"
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    q_ts = datetime.fromisoformat(f"{day}T09:00:00+00:00")
    comp_avail = f"{day}T08:00:00Z"
    rf_ts = f"{day}T09:30:00+00:00"
    res_ts = datetime.fromisoformat(f"{day}T10:00:00+00:00")

    clean_rows = [{**b, "fetched_at": f"{day}T08:00:00Z"} for b in bars(sym, day)]
    init_env = raw_kbar_envelope(sym, day, fetched=f"{day}T08:00:00Z", rows=clean_rows)
    store.clock = lambda: q_ts
    store.put_symbol_day(sym, day, clean_rows, raw_envelope=init_env)

    base_off = official(sym, day)
    off_row = OfficialRow(
        base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low, base_off.close,
        base_off.volume, base_off.available_at, base_off.ref, market="TWSE",
    )
    q_comps = _write_component_snapshot(
        tmp_path / "snap_q",
        sym,
        day,
        [("intraday_odd", 5000000), ("afterhours_odd", 1), ("afterhours_fixed", 1), ("block", 1)],
        comp_avail,
    )
    q_res = reconcile_symbol_day(store, OfficialDaily([off_row], [day], q_comps), sym, day, CFG, clock=lambda: q_ts)
    assert q_res.outcome == "fail" and q_res.reason == "volume_outside_tolerance"

    rev_comps = _write_component_snapshot(
        tmp_path / "snap_rev",
        sym,
        day,
        [(cat, 1) for cat in CFG.volume_component_categories],
        comp_avail,
    )
    assert rev_comps[0].ref["line_sha256"] != q_comps[0].ref["line_sha256"]
    assert [c.ref["line_sha256"] for c in rev_comps[1:]] == [c.ref["line_sha256"] for c in q_comps[1:]]

    store.clock = lambda: res_ts
    res = readmit_after_refetch(
        store,
        OfficialDaily([off_row], [day], rev_comps),
        sym,
        day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG,
        raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts),
        clock=lambda: res_ts,
    )
    assert res.outcome == "pass", res
    code_ok, rep_ok = _run_cli(root)
    assert code_ok == 0 and rep_ok["verdict"] == "passed", rep_ok
    assert rep_ok["checks"]["sessions"]["session_count"] == 20
    assert rep_ok["checks"]["sessions"]["rejected_symbol_days"] == []

    q_hash0 = q_comps[0].ref["line_sha256"]
    sidecar_rel = f"{RECDIR}/{day}/{sym}.json"
    qrec_rel = f"store/normalized/tw_price_1m_quarantine/{day}/{sym}.json"
    ok_cases = [
        ("sidecar_revert_sha_to_orig", sidecar_rel,
         lambda d: d["source_refs"]["volume_basis"]["components"][0]["ref"].__setitem__("line_sha256", q_hash0),
         "readmit_quarantine_binding_mismatch"),
        ("sidecar_empty_sha", sidecar_rel,
         lambda d: d["source_refs"]["volume_basis"]["components"][0]["ref"].__setitem__("line_sha256", ""),
         "missing_native_source_refs"),
        ("sidecar_del_ref", sidecar_rel,
         lambda d: d["source_refs"]["volume_basis"]["components"][0].pop("ref", None),
         "missing_native_source_refs"),
        ("sidecar_del_ref_path", sidecar_rel,
         lambda d: d["source_refs"]["volume_basis"]["components"][0]["ref"].pop("path", None),
         "missing_native_source_refs"),
        ("qrec_empty_sha", qrec_rel,
         lambda d: d["detail"]["source_refs"]["volume_basis"]["components"][0]["ref"].__setitem__("line_sha256", ""),
         "missing_native_source_refs"),
        ("qrec_del_ref", qrec_rel,
         lambda d: d["detail"]["source_refs"]["volume_basis"]["components"][0].pop("ref", None),
         "missing_native_source_refs"),
        ("qrec_del_ref_path", qrec_rel,
         lambda d: d["detail"]["source_refs"]["volume_basis"]["components"][0]["ref"].pop("path", None),
         "missing_native_source_refs"),
    ]
    for label, rel_path, mutate, want_reason in ok_cases:
        case_dir = tmp_path / label
        shutil.copytree(root, case_dir)
        target = case_dir / rel_path
        payload = json.loads(target.read_text(encoding="utf-8"))
        mutate(payload)
        write(target, payload)
        c_bad, r_bad = _run_cli(case_dir)
        assert c_bad == 1 and r_bad["verdict"] == "unproven", (label, r_bad)
        assert r_bad["checks"]["sessions"]["session_count"] == 19, (label, r_bad["checks"]["sessions"])
        assert any(b["date"] == day and b["reason"] == want_reason
                   for b in r_bad["checks"]["sessions"]["rejected_symbol_days"]), (label, r_bad["checks"]["sessions"])

    # Positive B + Negatives on unavailable quarantine (missing block).
    unavail_dir = tmp_path / "unavail_load_components"
    build(unavail_dir)
    _drop_base_sessions(unavail_dir)
    u_store = IntradayStore(unavail_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    u_store.clock = lambda: q_ts
    u_store.put_symbol_day(sym, day, clean_rows, raw_envelope=init_env)
    u_3 = [c for c in rev_comps if c.category != "block"]
    assert len(u_3) == 3
    u_q = reconcile_symbol_day(u_store, OfficialDaily([off_row], [day], u_3), sym, day, CFG, clock=lambda: q_ts)
    assert u_q.outcome == "fail"
    u_store.clock = lambda: res_ts
    u_res = readmit_after_refetch(
        u_store,
        OfficialDaily([off_row], [day], rev_comps),
        sym,
        day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG,
        raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts),
        clock=lambda: res_ts,
    )
    assert u_res.outcome == "pass", u_res
    cu_ok, ru_ok = _run_cli(unavail_dir)
    assert cu_ok == 0 and ru_ok["verdict"] == "passed", ru_ok
    assert ru_ok["checks"]["sessions"]["session_count"] == 20
    assert ru_ok["checks"]["sessions"]["rejected_symbol_days"] == []

    unavail_negs = [
        ("unavail_tamper_shares_same_sha",
         lambda q: q["detail"]["source_refs"]["volume_basis"]["components"][0].__setitem__("shares", "2")),
        ("unavail_avail_2099",
         lambda q: q["detail"]["source_refs"]["volume_basis"]["components"][0].__setitem__(
             "available_at", "2099-01-01T00:00:00Z")),
        ("unavail_empty_ref",
         lambda q: q["detail"]["source_refs"]["volume_basis"]["components"][0].__setitem__("ref", {})),
    ]
    for label, mutate in unavail_negs:
        case_dir = tmp_path / label
        shutil.copytree(unavail_dir, case_dir)
        qpath = case_dir / qrec_rel
        qdata = json.loads(qpath.read_text(encoding="utf-8"))
        mutate(qdata)
        write(qpath, qdata)
        cb, rb = _run_cli(case_dir)
        assert cb == 1 and rb["verdict"] == "unproven", (label, rb)
        assert rb["checks"]["sessions"]["session_count"] == 19, (label, rb["checks"]["sessions"])
        assert any(b["date"] == day and b["reason"] == "readmit_quarantine_binding_mismatch"
                   for b in rb["checks"]["sessions"]["rejected_symbol_days"]), (label, rb["checks"]["sessions"])


def test_round8_shardless_repeated_quarantine_first_raw_verified_cli(root, tmp_path):
    import shutil
    from acceptance.test_intraday_hosted import build

    _drop_base_sessions(root)
    day, sym = "2026-11-13", "2603"
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    q1_ts = datetime.fromisoformat(f"{day}T08:15:00+00:00")
    q2_ts = datetime.fromisoformat(f"{day}T09:00:00+00:00")
    rf_ts = f"{day}T09:30:00+00:00"
    res_ts = datetime.fromisoformat(f"{day}T10:00:00+00:00")

    _quarantine_via_backfill_conflict(store, sym, day, fetched=f"{day}T08:00:00Z", q_ts=q1_ts)
    _quarantine_via_backfill_conflict(store, sym, day, fetched=f"{day}T08:30:00Z", q_ts=q2_ts)

    base_off = official(sym, day)
    rev_off = OfficialRow(
        base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low, base_off.close,
        base_off.volume, base_off.available_at,
        {**base_off.ref, "line_sha256": _sha256(f"{sym}-{day}-r8-revised")},
    )
    store.clock = lambda: res_ts
    res = readmit_after_refetch(
        store,
        OfficialDaily([rev_off], [day]),
        sym,
        day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG,
        raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts),
        clock=lambda: res_ts,
    )
    assert res.outcome == "pass", res
    c_ok, r_ok = _run_cli(root)
    assert c_ok == 0 and r_ok["verdict"] == "passed", r_ok
    assert r_ok["checks"]["sessions"]["session_count"] == 20
    assert r_ok["checks"]["sessions"]["rejected_symbol_days"] == []

    # Verify via real _store_result that clean 271 rows -> written and empty [] rows -> provider_empty.
    clean_raw_rows = raw_kbar_envelope(sym, day, fetched=f"{day}T08:00:00Z", rows=bars(sym, day))["raw_rows"]
    unsup_raw_rows = [*clean_raw_rows, {**clean_raw_rows[-1], "minute": "13:33:00"}]
    for probe_label, probe_rows, want_field in (
        ("clean271", clean_raw_rows, "written"),
        ("empty0", [], "provider_empty"),
    ):
        scratch = IntradayStore(tmp_path / f"probe_{probe_label}", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
        rep_s = BackfillReport()
        scratch.clock = lambda: q1_ts
        _store_result(
            scratch,
            FinMindTaiwanKBarAdapter(),
            rep_s,
            sym,
            date.fromisoformat(day),
            day,
            SimpleNamespace(payload={"data": probe_rows}, quota_meta={"fetched_at": f"{day}T08:00:00Z"}),
            lambda _d: True,
            clock=lambda: q1_ts,
        )
        assert getattr(rep_s, want_field) == 1 and rep_s.quarantined == 0

    raw_main_rel = f"raw/tw_price_1m/{day}/{sym}.raw.jsonl.gz"
    qrec_rel = f"store/normalized/tw_price_1m_quarantine/{day}/{sym}.json"
    manifest_rel = f"store/normalized/tw_price_1m/{day}/manifest.json"
    for label, new_raw_rows in (
        ("first_raw_clean_271", clean_raw_rows),
        ("first_raw_empty_rows", []),
        ("first_raw_unsupported_shape_mismatch", unsup_raw_rows),
    ):
        case_dir = tmp_path / label
        shutil.copytree(root, case_dir)
        new_hash = _stable_hash({"rows": new_raw_rows})
        new_env = {
            "dataset": "TaiwanStockKBar",
            "symbol": sym,
            "session_date": day,
            "fetched_at": f"{day}T08:00:00Z",
            "response_content_hash": new_hash,
            "raw_row_count": len(new_raw_rows),
            "raw_rows": new_raw_rows,
        }
        _write_raw_gz(case_dir / "store" / raw_main_rel, new_env)
        for p, is_manifest in ((case_dir / qrec_rel, False), (case_dir / manifest_rel, True)):
            data = json.loads(p.read_text(encoding="utf-8"))
            target = data["symbols"][sym] if is_manifest else data
            target["incoming_raw_refs"][0]["response_hash"] = new_hash
            write(p, data)
        cb, rb = _run_cli(case_dir)
        assert cb == 1 and rb["verdict"] == "unproven", (label, rb)
        assert rb["checks"]["sessions"]["session_count"] == 19, (label, rb["checks"]["sessions"])
        assert any(b["date"] == day and b["reason"] == "readmit_quarantine_binding_mismatch"
                   for b in rb["checks"]["sessions"]["rejected_symbol_days"]), (label, rb["checks"]["sessions"])

    # Positive B: legitimate mixed-reason repeated quarantine (unsupported_session_shape -> conflicting_duplicate_minute_bars).
    mixed_dir = tmp_path / "mixed_reason_backfill"
    build(mixed_dir)
    _drop_base_sessions(mixed_dir)
    m_store = IntradayStore(mixed_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    m_rep1 = BackfillReport()
    m_store.clock = lambda: q1_ts
    _store_result(
        m_store, FinMindTaiwanKBarAdapter(), m_rep1, sym, date.fromisoformat(day), day,
        SimpleNamespace(payload={"data": unsup_raw_rows}, quota_meta={"fetched_at": f"{day}T08:00:00Z"}),
        lambda _d: True, clock=lambda: q1_ts,
    )
    assert m_rep1.quarantined == 1
    _quarantine_via_backfill_conflict(m_store, sym, day, fetched=f"{day}T08:30:00Z", q_ts=q2_ts)
    m_store.clock = lambda: res_ts
    m_res = readmit_after_refetch(
        m_store, OfficialDaily([rev_off], [day]), sym, day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG, raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts), clock=lambda: res_ts,
    )
    assert m_res.outcome == "pass", m_res
    cm_ok, rm_ok = _run_cli(mixed_dir)
    assert cm_ok == 0 and rm_ok["verdict"] == "passed", rm_ok
    assert rm_ok["checks"]["sessions"]["session_count"] == 20
    assert rm_ok["checks"]["sessions"]["rejected_symbol_days"] == []

    # Positive C: legitimate backfill -> readmit -> backfill re-quarantine -> readmit.
    requar_dir = tmp_path / "backfill_readmit_requarantine"
    build(requar_dir)
    _drop_base_sessions(requar_dir)
    r_store = IntradayStore(requar_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    _quarantine_via_backfill_conflict(r_store, sym, day, fetched=f"{day}T08:00:00Z", q_ts=q1_ts)
    rf1_ts = f"{day}T08:30:00+00:00"
    res1_ts = datetime.fromisoformat(f"{day}T08:45:00+00:00")
    r_store.clock = lambda: res1_ts
    assert readmit_after_refetch(
        r_store, OfficialDaily([rev_off], [day]), sym, day,
        [{**b, "fetched_at": rf1_ts} for b in bars(sym, day)],
        CFG, raw_envelope=raw_kbar_envelope(sym, day, fetched=rf1_ts), clock=lambda: res1_ts,
    ).outcome == "pass"
    _quarantine_via_backfill_conflict(r_store, sym, day, fetched=f"{day}T09:00:00Z", q_ts=q2_ts)
    r_store.clock = lambda: res_ts
    assert readmit_after_refetch(
        r_store, OfficialDaily([rev_off], [day]), sym, day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG, raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts), clock=lambda: res_ts,
    ).outcome == "pass"
    cr_ok, rr_ok = _run_cli(requar_dir)
    assert cr_ok == 0 and rr_ok["verdict"] == "passed", rr_ok
    assert rr_ok["checks"]["sessions"]["session_count"] == 20
    assert rr_ok["checks"]["sessions"]["rejected_symbol_days"] == []


# ------------------------------------------------------------------ Review Round 9 CLI Regressions
def _make_step_clock(start_dt, step_ms=1):
    """Return a monotonically advancing clock (+step_ms per read), reproducing live store.clock reads."""
    idx = 0

    def _clock():
        nonlocal idx
        val = start_dt + timedelta(milliseconds=idx * step_ms)
        idx += 1
        return val

    return _clock


def test_round9_advancing_clock_mixed_and_repeated_shardless_quarantine_cli(root, tmp_path):
    import shutil
    from acceptance.test_intraday_hosted import build

    _drop_base_sessions(root)
    day, sym = "2026-11-13", "2603"
    base_off = official(sym, day)
    rev_off = OfficialRow(
        base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low, base_off.close,
        base_off.volume, base_off.available_at,
        {**base_off.ref, "line_sha256": _sha256(f"{sym}-{day}-r9-revised")},
    )
    clean_raw_rows = raw_kbar_envelope(sym, day, fetched=f"{day}T08:00:00Z", rows=bars(sym, day))["raw_rows"]
    unsup_raw_rows = [*clean_raw_rows, {**clean_raw_rows[-1], "minute": "13:33:00"}]
    conflict_raw_rows_2 = [*clean_raw_rows, dict(clean_raw_rows[5], close=clean_raw_rows[5]["close"] + 1.0)]
    conflict_raw_rows_1 = [*clean_raw_rows, dict(clean_raw_rows[4], close=clean_raw_rows[4]["close"] + 1.0)]

    q1_start = datetime.fromisoformat(f"{day}T08:15:00+00:00")
    q2_start = datetime.fromisoformat(f"{day}T09:00:00+00:00")
    rf_ts = f"{day}T09:30:00+00:00"
    res_start = datetime.fromisoformat(f"{day}T10:00:00+00:00")

    raw_main_rel = f"raw/tw_price_1m/{day}/{sym}.raw.jsonl.gz"
    qrec_rel = f"store/normalized/tw_price_1m_quarantine/{day}/{sym}.json"
    manifest_rel = f"store/normalized/tw_price_1m/{day}/manifest.json"

    # Positive A (exact Codex repro): advancing store.clock (+1ms/read) across mixed-reason quarantines.
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    rep1 = BackfillReport()
    store.clock = _make_step_clock(q1_start)
    _store_result(
        store, FinMindTaiwanKBarAdapter(), rep1, sym, date.fromisoformat(day), day,
        SimpleNamespace(payload={"data": unsup_raw_rows}, quota_meta={"fetched_at": f"{day}T08:00:00Z"}),
        lambda _d: True, clock=store.clock,
    )
    assert rep1.quarantined == 1

    rep2 = BackfillReport()
    store.clock = _make_step_clock(q2_start)
    _store_result(
        store, FinMindTaiwanKBarAdapter(), rep2, sym, date.fromisoformat(day), day,
        SimpleNamespace(payload={"data": conflict_raw_rows_2}, quota_meta={"fetched_at": f"{day}T08:30:00Z"}),
        lambda _d: True, clock=store.clock,
    )
    assert rep2.quarantined == 1

    qrec_a = json.loads((root / qrec_rel).read_text(encoding="utf-8"))
    man_a = json.loads((root / manifest_rel).read_text(encoding="utf-8"))
    assert qrec_a["quarantined_at"] == "2026-11-13T09:00:00Z"
    assert man_a["symbols"][sym]["stored_at"] == "2026-11-13T09:00:00.001000Z"

    res_clock_a = _make_step_clock(res_start)
    store.clock = res_clock_a
    res_a = readmit_after_refetch(
        store, OfficialDaily([rev_off], [day]), sym, day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG, raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts), clock=res_clock_a,
    )
    assert res_a.outcome == "pass", res_a
    assert len(read_reconciled_rows(store, sym, day)) == 271
    ca_ok, ra_ok = _run_cli(root)
    assert ca_ok == 0 and ra_ok["verdict"] == "passed", ra_ok
    assert ra_ok["checks"]["sessions"]["session_count"] == 20
    assert ra_ok["checks"]["sessions"]["rejected_symbol_days"] == []

    # Negatives on Positive A (advancing-clock mixed-reason): tampering raw_0 to clean 271 or empty [] fails closed.
    for label, new_raw_rows in (
        ("mixed_adv_raw0_clean271", clean_raw_rows),
        ("mixed_adv_raw0_empty0", []),
    ):
        case_dir = tmp_path / label
        shutil.copytree(root, case_dir)
        new_hash = _stable_hash({"rows": new_raw_rows})
        new_env = {
            "dataset": "TaiwanStockKBar", "symbol": sym, "session_date": day,
            "fetched_at": f"{day}T08:00:00Z", "response_content_hash": new_hash,
            "raw_row_count": len(new_raw_rows), "raw_rows": new_raw_rows,
        }
        _write_raw_gz(case_dir / "store" / raw_main_rel, new_env)
        for p, is_manifest in ((case_dir / qrec_rel, False), (case_dir / manifest_rel, True)):
            data = json.loads(p.read_text(encoding="utf-8"))
            target = data["symbols"][sym] if is_manifest else data
            target["incoming_raw_refs"][0]["response_hash"] = new_hash
            write(p, data)
        cb, rb = _run_cli(case_dir)
        assert cb == 1 and rb["verdict"] == "unproven", (label, rb)
        assert rb["checks"]["sessions"]["session_count"] == 19, (label, rb["checks"]["sessions"])
        assert any(b["date"] == day and b["reason"] == "readmit_quarantine_binding_mismatch"
                   for b in rb["checks"]["sessions"]["rejected_symbol_days"]), (label, rb["checks"]["sessions"])

    # Positive B: advancing store.clock (+1ms/read) across same-reason repeated quarantines.
    same_dir = tmp_path / "same_reason_adv_clock"
    build(same_dir)
    _drop_base_sessions(same_dir)
    s_store = IntradayStore(same_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    s_rep1 = BackfillReport()
    s_store.clock = _make_step_clock(q1_start)
    _store_result(
        s_store, FinMindTaiwanKBarAdapter(), s_rep1, sym, date.fromisoformat(day), day,
        SimpleNamespace(payload={"data": conflict_raw_rows_1}, quota_meta={"fetched_at": f"{day}T08:00:00Z"}),
        lambda _d: True, clock=s_store.clock,
    )
    assert s_rep1.quarantined == 1
    s_rep2 = BackfillReport()
    s_store.clock = _make_step_clock(q2_start)
    _store_result(
        s_store, FinMindTaiwanKBarAdapter(), s_rep2, sym, date.fromisoformat(day), day,
        SimpleNamespace(payload={"data": conflict_raw_rows_2}, quota_meta={"fetched_at": f"{day}T08:30:00Z"}),
        lambda _d: True, clock=s_store.clock,
    )
    assert s_rep2.quarantined == 1
    qrec_b = json.loads((same_dir / qrec_rel).read_text(encoding="utf-8"))
    man_b = json.loads((same_dir / manifest_rel).read_text(encoding="utf-8"))
    assert qrec_b["quarantined_at"] == "2026-11-13T08:15:00Z"
    assert man_b["symbols"][sym]["stored_at"] == "2026-11-13T09:00:00.001000Z"

    res_clock_b = _make_step_clock(res_start)
    s_store.clock = res_clock_b
    res_b = readmit_after_refetch(
        s_store, OfficialDaily([rev_off], [day]), sym, day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG, raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts), clock=res_clock_b,
    )
    assert res_b.outcome == "pass", res_b
    assert len(read_reconciled_rows(s_store, sym, day)) == 271
    cb_ok, rb_ok = _run_cli(same_dir)
    assert cb_ok == 0 and rb_ok["verdict"] == "passed", rb_ok
    assert rb_ok["checks"]["sessions"]["session_count"] == 20
    assert rb_ok["checks"]["sessions"]["rejected_symbol_days"] == []

    # Negatives on Positive B: tampering early raw_0 content or reason when in_got > q_at must still fail closed.
    for label, new_raw_rows in (
        ("same_adv_raw0_unsup_wrong_reason", unsup_raw_rows),
        ("same_adv_raw0_clean271", clean_raw_rows),
        ("same_adv_raw0_empty0", []),
    ):
        case_dir = tmp_path / label
        shutil.copytree(same_dir, case_dir)
        new_hash = _stable_hash({"rows": new_raw_rows})
        new_env = {
            "dataset": "TaiwanStockKBar", "symbol": sym, "session_date": day,
            "fetched_at": f"{day}T08:00:00Z", "response_content_hash": new_hash,
            "raw_row_count": len(new_raw_rows), "raw_rows": new_raw_rows,
        }
        _write_raw_gz(case_dir / "store" / raw_main_rel, new_env)
        for p, is_manifest in ((case_dir / qrec_rel, False), (case_dir / manifest_rel, True)):
            data = json.loads(p.read_text(encoding="utf-8"))
            target = data["symbols"][sym] if is_manifest else data
            target["incoming_raw_refs"][0]["response_hash"] = new_hash
            write(p, data)
        cb, rb = _run_cli(case_dir)
        assert cb == 1 and rb["verdict"] == "unproven", (label, rb)
        assert rb["checks"]["sessions"]["session_count"] == 19, (label, rb["checks"]["sessions"])
        assert any(b["date"] == day and b["reason"] == "readmit_quarantine_binding_mismatch"
                   for b in rb["checks"]["sessions"]["rejected_symbol_days"]), (label, rb["checks"]["sessions"])

    # Positive C: advancing store.clock across backfill (unsupported) -> readmit -> backfill (conflicting) -> readmit.
    requar_dir = tmp_path / "requar_adv_clock"
    build(requar_dir)
    _drop_base_sessions(requar_dir)
    r_store = IntradayStore(requar_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    r_rep1 = BackfillReport()
    r_store.clock = _make_step_clock(q1_start)
    _store_result(
        r_store, FinMindTaiwanKBarAdapter(), r_rep1, sym, date.fromisoformat(day), day,
        SimpleNamespace(payload={"data": unsup_raw_rows}, quota_meta={"fetched_at": f"{day}T08:00:00Z"}),
        lambda _d: True, clock=r_store.clock,
    )
    assert r_rep1.quarantined == 1
    rf1_ts = f"{day}T08:30:00+00:00"
    res1_clock = _make_step_clock(datetime.fromisoformat(f"{day}T08:45:00+00:00"))
    r_store.clock = res1_clock
    assert readmit_after_refetch(
        r_store, OfficialDaily([rev_off], [day]), sym, day,
        [{**b, "fetched_at": rf1_ts} for b in bars(sym, day)],
        CFG, raw_envelope=raw_kbar_envelope(sym, day, fetched=rf1_ts), clock=res1_clock,
    ).outcome == "pass"

    r_rep2 = BackfillReport()
    r_store.clock = _make_step_clock(datetime.fromisoformat(f"{day}T09:15:00+00:00"))
    _store_result(
        r_store, FinMindTaiwanKBarAdapter(), r_rep2, sym, date.fromisoformat(day), day,
        SimpleNamespace(payload={"data": conflict_raw_rows_2}, quota_meta={"fetched_at": f"{day}T09:00:00Z"}),
        lambda _d: True, clock=r_store.clock,
    )
    assert r_rep2.quarantined == 1
    qrec_c = json.loads((requar_dir / qrec_rel).read_text(encoding="utf-8"))
    man_c = json.loads((requar_dir / manifest_rel).read_text(encoding="utf-8"))
    assert qrec_c["quarantined_at"] == "2026-11-13T09:15:00Z"
    assert man_c["symbols"][sym]["stored_at"] == "2026-11-13T09:15:00.001000Z"

    res2_clock = _make_step_clock(res_start)
    r_store.clock = res2_clock
    res_c = readmit_after_refetch(
        r_store, OfficialDaily([rev_off], [day]), sym, day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG, raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts), clock=res2_clock,
    )
    assert res_c.outcome == "pass", res_c
    cr_ok, rr_ok = _run_cli(requar_dir)
    assert cr_ok == 0 and rr_ok["verdict"] == "passed", rr_ok
    assert rr_ok["checks"]["sessions"]["session_count"] == 20
    assert rr_ok["checks"]["sessions"]["rejected_symbol_days"] == []


# ------------------------------------------------------------------ Review Round 10 CLI Regressions
def test_round10_shard_backed_repeated_and_mixed_quarantine_early_raw_cli(root, tmp_path):
    import shutil
    from acceptance.test_intraday_hosted import build

    _drop_base_sessions(root)
    day, sym = "2026-11-13", "2603"
    base_off = official(sym, day)
    rev_off = OfficialRow(
        base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low, base_off.close,
        base_off.volume, base_off.available_at,
        {**base_off.ref, "line_sha256": _sha256(f"{sym}-{day}-r10-revised")},
    )
    clean_bars = bars(sym, day)
    clean_raw_rows = raw_kbar_envelope(sym, day, fetched=f"{day}T08:00:00Z", rows=clean_bars)["raw_rows"]
    c4 = 101.5 if clean_raw_rows[4]["close"] != 101.5 else 102.5
    c5 = 101.5 if clean_raw_rows[5]["close"] != 101.5 else 102.5
    conflict_raw_rows_1 = [*clean_raw_rows, dict(clean_raw_rows[4], close=c4)]
    conflict_raw_rows_2 = [*clean_raw_rows, dict(clean_raw_rows[5], close=c5)]
    unsup_raw_rows = [*clean_raw_rows, {**clean_raw_rows[-1], "minute": "13:33:00"}]
    existing_conflict_raw_rows = [
        dict(r, close=c4) if idx == 4 else dict(r)
        for idx, r in enumerate(clean_raw_rows)
    ]

    init_start = datetime.fromisoformat(f"{day}T08:05:00+00:00")
    q1_start = datetime.fromisoformat(f"{day}T08:15:00+00:00")
    q2_start = datetime.fromisoformat(f"{day}T09:00:00+00:00")
    rf_ts = f"{day}T09:30:00+00:00"
    res_start = datetime.fromisoformat(f"{day}T10:00:00+00:00")

    raw_main_rel = f"raw/tw_price_1m/{day}/{sym}.raw.jsonl.gz"
    qrec_rel = f"store/normalized/tw_price_1m_quarantine/{day}/{sym}.json"
    manifest_rel = f"store/normalized/tw_price_1m/{day}/manifest.json"

    # Positive A (exact Codex repro + advancing clock): shard exists, then 2 same-reason backfill quarantines.
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    rep0 = BackfillReport()
    store.clock = _make_step_clock(init_start)
    _store_result(
        store, FinMindTaiwanKBarAdapter(), rep0, sym, date.fromisoformat(day), day,
        SimpleNamespace(payload={"data": clean_raw_rows}, quota_meta={"fetched_at": f"{day}T08:00:00Z"}),
        lambda _d: True, clock=store.clock,
    )
    assert rep0.written == 1

    rep1 = BackfillReport()
    store.clock = _make_step_clock(q1_start)
    _store_result(
        store, FinMindTaiwanKBarAdapter(), rep1, sym, date.fromisoformat(day), day,
        SimpleNamespace(payload={"data": conflict_raw_rows_1}, quota_meta={"fetched_at": f"{day}T08:10:00Z"}),
        lambda _d: True, clock=store.clock,
    )
    assert rep1.quarantined == 1

    rep2 = BackfillReport()
    store.clock = _make_step_clock(q2_start)
    _store_result(
        store, FinMindTaiwanKBarAdapter(), rep2, sym, date.fromisoformat(day), day,
        SimpleNamespace(payload={"data": conflict_raw_rows_2}, quota_meta={"fetched_at": f"{day}T08:30:00Z"}),
        lambda _d: True, clock=store.clock,
    )
    assert rep2.quarantined == 1

    qrec_a = json.loads((root / qrec_rel).read_text(encoding="utf-8"))
    man_a = json.loads((root / manifest_rel).read_text(encoding="utf-8"))
    assert qrec_a["quarantined_at"] == "2026-11-13T08:15:00Z"
    assert man_a["symbols"][sym]["stored_at"] == "2026-11-13T09:00:00.001000Z"
    assert len(qrec_a["incoming_raw_refs"]) == 2

    res_clock_a = _make_step_clock(res_start)
    store.clock = res_clock_a
    res_a = readmit_after_refetch(
        store, OfficialDaily([rev_off], [day]), sym, day,
        [{**b, "fetched_at": rf_ts} for b in clean_bars],
        CFG, raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts), clock=res_clock_a,
    )
    assert res_a.outcome == "pass", res_a
    ca_ok, ra_ok = _run_cli(root)
    assert ca_ok == 0 and ra_ok["verdict"] == "passed", ra_ok
    assert ra_ok["checks"]["sessions"]["session_count"] == 20
    assert ra_ok["checks"]["sessions"]["rejected_symbol_days"] == []

    # Negatives 1-4 on Positive A: delete first conflict file and point incoming_raw_refs[0] to invalid/wrong-reason raw.
    first_conflict_rel = qrec_a["incoming_raw_refs"][0]["path"]
    neg_cases = [
        ("shard_same_ref0_normal_raw", None),
        ("shard_same_ref0_empty_raw", []),
        ("shard_same_ref0_unsupported_shape", unsup_raw_rows),
        ("shard_same_ref0_existing_key_only", existing_conflict_raw_rows),
    ]
    for label, replacement_rows in neg_cases:
        case_dir = tmp_path / label
        shutil.copytree(root, case_dir)
        (case_dir / "store" / first_conflict_rel).unlink()
        if replacement_rows is None:
            new_rel = raw_main_rel
            new_hash = qrec_a["original_raw_response_hash"]
        else:
            new_hash = _stable_hash({"rows": replacement_rows})
            new_rel = f"raw/tw_price_1m/{day}/{sym}.raw.conflict-{new_hash[:16]}.jsonl.gz"
            new_env = {
                "dataset": "TaiwanStockKBar", "symbol": sym, "session_date": day,
                "fetched_at": f"{day}T08:10:00Z", "response_content_hash": new_hash,
                "raw_row_count": len(replacement_rows), "raw_rows": replacement_rows,
            }
            _write_raw_gz(case_dir / "store" / new_rel, new_env)
        for p, is_manifest in ((case_dir / qrec_rel, False), (case_dir / manifest_rel, True)):
            data = json.loads(p.read_text(encoding="utf-8"))
            target = data["symbols"][sym] if is_manifest else data
            target["incoming_raw_refs"][0] = {"path": new_rel, "response_hash": new_hash}
            write(p, data)
        cb, rb = _run_cli(case_dir)
        assert cb == 1 and rb["verdict"] == "unproven", (label, rb)
        assert rb["checks"]["sessions"]["session_count"] == 19, (label, rb["checks"]["sessions"])
        assert any(b["date"] == day and b["reason"] == "readmit_quarantine_binding_mismatch"
                   for b in rb["checks"]["sessions"]["rejected_symbol_days"]), (label, rb["checks"]["sessions"])

    # Positive B: legitimate shard-backed existing-key conflict -> conflicting_duplicate_minute_bars + advancing clock.
    exist_mixed_dir = tmp_path / "shard_existing_to_dup_mixed"
    build(exist_mixed_dir)
    _drop_base_sessions(exist_mixed_dir)
    eb_store = IntradayStore(exist_mixed_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    eb_rep0 = BackfillReport()
    eb_store.clock = _make_step_clock(init_start)
    _store_result(
        eb_store, FinMindTaiwanKBarAdapter(), eb_rep0, sym, date.fromisoformat(day), day,
        SimpleNamespace(payload={"data": clean_raw_rows}, quota_meta={"fetched_at": f"{day}T08:00:00Z"}),
        lambda _d: True, clock=eb_store.clock,
    )
    assert eb_rep0.written == 1
    eb_conflict_bars = [{**b, "fetched_at": f"{day}T08:10:00Z"} for b in clean_bars]
    eb_conflict_bars[4]["close"] = c4
    eb_conflict_env = raw_kbar_envelope(sym, day, fetched=f"{day}T08:10:00Z", rows=eb_conflict_bars)
    eb_store.clock = _make_step_clock(q1_start)
    eb_put = eb_store.put_symbol_day(sym, day, eb_conflict_bars, raw_envelope=eb_conflict_env)
    assert eb_put.status == "quarantined" and eb_put.reason == "conflicting_content_for_existing_key"
    eb_rep2 = BackfillReport()
    eb_store.clock = _make_step_clock(q2_start)
    _store_result(
        eb_store, FinMindTaiwanKBarAdapter(), eb_rep2, sym, date.fromisoformat(day), day,
        SimpleNamespace(payload={"data": conflict_raw_rows_2}, quota_meta={"fetched_at": f"{day}T08:30:00Z"}),
        lambda _d: True, clock=eb_store.clock,
    )
    assert eb_rep2.quarantined == 1
    eb_res_clock = _make_step_clock(res_start)
    eb_store.clock = eb_res_clock
    assert readmit_after_refetch(
        eb_store, OfficialDaily([rev_off], [day]), sym, day,
        [{**b, "fetched_at": rf_ts} for b in clean_bars],
        CFG, raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts), clock=eb_res_clock,
    ).outcome == "pass"
    ceb_ok, reb_ok = _run_cli(exist_mixed_dir)
    assert ceb_ok == 0 and reb_ok["verdict"] == "passed", reb_ok
    assert reb_ok["checks"]["sessions"]["session_count"] == 20
    assert reb_ok["checks"]["sessions"]["rejected_symbol_days"] == []

    # Negatives on Positive B: replacing first existing-key conflict ref with normal raw or empty [] fails closed.
    qrec_b = json.loads((exist_mixed_dir / qrec_rel).read_text(encoding="utf-8"))
    b_first_rel = qrec_b["incoming_raw_refs"][0]["path"]
    for label, replacement_rows in (
        ("shard_mixed_ref0_normal_raw", None),
        ("shard_mixed_ref0_empty_raw", []),
    ):
        case_dir = tmp_path / label
        shutil.copytree(exist_mixed_dir, case_dir)
        (case_dir / "store" / b_first_rel).unlink()
        if replacement_rows is None:
            new_rel = raw_main_rel
            new_hash = qrec_b["original_raw_response_hash"]
        else:
            new_hash = _stable_hash({"rows": replacement_rows})
            new_rel = f"raw/tw_price_1m/{day}/{sym}.raw.conflict-{new_hash[:16]}.jsonl.gz"
            new_env = {
                "dataset": "TaiwanStockKBar", "symbol": sym, "session_date": day,
                "fetched_at": f"{day}T08:10:00Z", "response_content_hash": new_hash,
                "raw_row_count": len(replacement_rows), "raw_rows": replacement_rows,
            }
            _write_raw_gz(case_dir / "store" / new_rel, new_env)
        for p, is_manifest in ((case_dir / qrec_rel, False), (case_dir / manifest_rel, True)):
            data = json.loads(p.read_text(encoding="utf-8"))
            target = data["symbols"][sym] if is_manifest else data
            target["incoming_raw_refs"][0] = {"path": new_rel, "response_hash": new_hash}
            write(p, data)
        cb, rb = _run_cli(case_dir)
        assert cb == 1 and rb["verdict"] == "unproven", (label, rb)
        assert rb["checks"]["sessions"]["session_count"] == 19, (label, rb["checks"]["sessions"])
        assert any(b["date"] == day and b["reason"] == "readmit_quarantine_binding_mismatch"
                   for b in rb["checks"]["sessions"]["rejected_symbol_days"]), (label, rb["checks"]["sessions"])

    # Positive C: legitimate shard-backed unsupported_session_shape -> conflicting_duplicate_minute_bars + advancing clock.
    unsup_mixed_dir = tmp_path / "shard_unsup_to_dup_mixed"
    build(unsup_mixed_dir)
    _drop_base_sessions(unsup_mixed_dir)
    uc_store = IntradayStore(unsup_mixed_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    uc_rep0 = BackfillReport()
    uc_store.clock = _make_step_clock(init_start)
    _store_result(
        uc_store, FinMindTaiwanKBarAdapter(), uc_rep0, sym, date.fromisoformat(day), day,
        SimpleNamespace(payload={"data": clean_raw_rows}, quota_meta={"fetched_at": f"{day}T08:00:00Z"}),
        lambda _d: True, clock=uc_store.clock,
    )
    assert uc_rep0.written == 1
    uc_rep1 = BackfillReport()
    uc_store.clock = _make_step_clock(q1_start)
    _store_result(
        uc_store, FinMindTaiwanKBarAdapter(), uc_rep1, sym, date.fromisoformat(day), day,
        SimpleNamespace(payload={"data": unsup_raw_rows}, quota_meta={"fetched_at": f"{day}T08:10:00Z"}),
        lambda _d: True, clock=uc_store.clock,
    )
    assert uc_rep1.quarantined == 1
    uc_rep2 = BackfillReport()
    uc_store.clock = _make_step_clock(q2_start)
    _store_result(
        uc_store, FinMindTaiwanKBarAdapter(), uc_rep2, sym, date.fromisoformat(day), day,
        SimpleNamespace(payload={"data": conflict_raw_rows_2}, quota_meta={"fetched_at": f"{day}T08:30:00Z"}),
        lambda _d: True, clock=uc_store.clock,
    )
    assert uc_rep2.quarantined == 1
    uc_res_clock = _make_step_clock(res_start)
    uc_store.clock = uc_res_clock
    assert readmit_after_refetch(
        uc_store, OfficialDaily([rev_off], [day]), sym, day,
        [{**b, "fetched_at": rf_ts} for b in clean_bars],
        CFG, raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts), clock=uc_res_clock,
    ).outcome == "pass"
    cuc_ok, ruc_ok = _run_cli(unsup_mixed_dir)
    assert cuc_ok == 0 and ruc_ok["verdict"] == "passed", ruc_ok
    assert ruc_ok["checks"]["sessions"]["session_count"] == 20
    assert ruc_ok["checks"]["sessions"]["rejected_symbol_days"] == []


# ------------------------------------------------------------------ Review Round 11 CLI Regressions
def test_round11_original_raw_add_shard_consistency_and_provider_empty_cli(root, tmp_path):
    import shutil
    from acceptance.test_intraday_hosted import build

    day, sym = "2026-11-13", "2603"
    base_off = official(sym, day)
    rev_off = OfficialRow(
        base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low, base_off.close,
        base_off.volume, base_off.available_at,
        {**base_off.ref, "line_sha256": _sha256(f"{sym}-{day}-r11-revised")},
    )
    clean_bars = bars(sym, day)
    clean_raw_rows = raw_kbar_envelope(sym, day, fetched=f"{day}T08:00:00Z", rows=clean_bars)["raw_rows"]
    c4 = 101.5 if clean_raw_rows[4]["close"] != 101.5 else 102.5
    conflict_raw_rows = [*clean_raw_rows, dict(clean_raw_rows[4], close=c4)]

    init_ts = datetime.fromisoformat(f"{day}T08:00:00+00:00")
    add_ts = datetime.fromisoformat(f"{day}T08:05:00+00:00")
    q_ts = datetime.fromisoformat(f"{day}T08:15:00+00:00")
    rf_ts = f"{day}T09:30:00+00:00"
    res_ts = datetime.fromisoformat(f"{day}T10:00:00+00:00")

    shard_rel = f"normalized/tw_price_1m/{day}/{sym}.jsonl.gz"
    shard_rel_in_root = f"store/{shard_rel}"
    manifest_rel = f"store/normalized/tw_price_1m/{day}/manifest.json"
    raw_dir_rel = f"store/raw/tw_price_1m/{day}"

    # 1. Exact Codex repro: original 271 bars -> conflict quarantine -> readmit.
    _drop_base_sessions(root)
    store1 = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    rep0 = BackfillReport()
    store1.clock = _make_step_clock(init_ts)
    _store_result(
        store1, FinMindTaiwanKBarAdapter(), rep0, sym, date.fromisoformat(day), day,
        SimpleNamespace(payload={"data": clean_raw_rows}, quota_meta={"fetched_at": f"{day}T08:00:00Z"}),
        lambda _d: True, clock=store1.clock,
    )
    assert rep0.written == 1

    rep1 = BackfillReport()
    store1.clock = _make_step_clock(q_ts)
    _store_result(
        store1, FinMindTaiwanKBarAdapter(), rep1, sym, date.fromisoformat(day), day,
        SimpleNamespace(payload={"data": conflict_raw_rows}, quota_meta={"fetched_at": f"{day}T08:15:00Z"}),
        lambda _d: True, clock=store1.clock,
    )
    assert rep1.quarantined == 1

    res_clock1 = _make_step_clock(res_ts)
    store1.clock = res_clock1
    res1 = readmit_after_refetch(
        store1, OfficialDaily([rev_off], [day]), sym, day,
        [{**b, "fetched_at": rf_ts} for b in clean_bars],
        CFG, raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts), clock=res_clock1,
    )
    assert res1.outcome == "pass", res1
    c1_ok, r1_ok = _run_cli(root)
    assert c1_ok == 0 and r1_ok["verdict"] == "passed", r1_ok
    assert r1_ok["checks"]["sessions"]["session_count"] == 20
    assert r1_ok["checks"]["sessions"]["rejected_symbol_days"] == []

    # Neg 1a: delete original shard only -> unproven/19 missing_original naming shard_rel.
    neg1a = tmp_path / "r11_neg1a_delete_shard"
    shutil.copytree(root, neg1a)
    (neg1a / shard_rel_in_root).unlink()
    c1a, r1a = _run_cli(neg1a)
    assert c1a == 1 and r1a["verdict"] == "unproven", r1a
    assert r1a["checks"]["sessions"]["session_count"] == 19
    assert shard_rel in r1a["missing"]
    assert any(b["date"] == day and b["reason"] == "missing_original"
               for b in r1a["checks"]["sessions"]["rejected_symbol_days"]), r1a["checks"]["sessions"]

    # Neg 1b (exact Codex bypass attack): delete shard AND null manifest shard/content_hash/row_count=0 via _write_manifest.
    neg1b = tmp_path / "r11_neg1b_delete_shard_and_null_manifest"
    shutil.copytree(root, neg1b)
    (neg1b / shard_rel_in_root).unlink()
    neg1b_store = IntradayStore(neg1b / "store", usage_fn=lambda p: SimpleNamespace(free=10**13),
                                clock=_make_step_clock(res_ts))
    man1b = neg1b_store.read_manifest(day)
    man1b["symbols"][sym].update(shard=None, content_hash=None, row_count=0)
    neg1b_store._write_manifest(day, man1b)
    c1b, r1b = _run_cli(neg1b)
    assert c1b == 1 and r1b["verdict"] == "unproven", r1b
    assert r1b["checks"]["sessions"]["session_count"] == 19
    assert shard_rel in r1b["missing"]
    assert any(b["date"] == day and b["reason"] == "missing_original"
               for b in r1b["checks"]["sessions"]["rejected_symbol_days"]), r1b["checks"]["sessions"]

    # Neg 1c: keep shard on disk, null manifest shard/content_hash/row_count=0 -> readmit_quarantine_binding_mismatch.
    neg1c = tmp_path / "r11_neg1c_null_manifest_only"
    shutil.copytree(root, neg1c)
    neg1c_store = IntradayStore(neg1c / "store", usage_fn=lambda p: SimpleNamespace(free=10**13),
                                clock=_make_step_clock(res_ts))
    man1c = neg1c_store.read_manifest(day)
    man1c["symbols"][sym].update(shard=None, content_hash=None, row_count=0)
    neg1c_store._write_manifest(day, man1c)
    c1c, r1c = _run_cli(neg1c)
    assert c1c == 1 and r1c["verdict"] == "unproven", r1c
    assert r1c["checks"]["sessions"]["session_count"] == 19
    assert any(b["date"] == day and b["reason"] == "readmit_quarantine_binding_mismatch"
               for b in r1c["checks"]["sessions"]["rejected_symbol_days"]), r1c["checks"]["sessions"]

    # 2. Control Case 1: provider_empty first -> conflict quarantine (shard=None, non-null raw_response_hash) -> readmit.
    pe_dir = tmp_path / "r11_ctrl1_provider_empty_conflict"
    build(pe_dir)
    _drop_base_sessions(pe_dir)
    pe_store = IntradayStore(pe_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    pe_rep0 = BackfillReport()
    pe_store.clock = _make_step_clock(init_ts)
    _store_result(
        pe_store, FinMindTaiwanKBarAdapter(), pe_rep0, sym, date.fromisoformat(day), day,
        SimpleNamespace(payload={"data": []}, quota_meta={"fetched_at": f"{day}T08:00:00Z"}),
        lambda _d: True, clock=pe_store.clock,
    )
    assert pe_rep0.provider_empty == 1
    assert pe_store.read_manifest(day)["symbols"][sym]["raw_response_hash"] is not None
    assert pe_store.read_manifest(day)["symbols"][sym].get("shard") is None

    pe_rep1 = BackfillReport()
    pe_store.clock = _make_step_clock(q_ts)
    _store_result(
        pe_store, FinMindTaiwanKBarAdapter(), pe_rep1, sym, date.fromisoformat(day), day,
        SimpleNamespace(payload={"data": conflict_raw_rows}, quota_meta={"fetched_at": f"{day}T08:15:00Z"}),
        lambda _d: True, clock=pe_store.clock,
    )
    assert pe_rep1.quarantined == 1
    assert pe_store.read_manifest(day)["symbols"][sym]["shard"] is None

    pe_res_clock = _make_step_clock(res_ts)
    pe_store.clock = pe_res_clock
    assert readmit_after_refetch(
        pe_store, OfficialDaily([rev_off], [day]), sym, day,
        [{**b, "fetched_at": rf_ts} for b in clean_bars],
        CFG, raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts), clock=pe_res_clock,
    ).outcome == "pass"
    cpe_ok, rpe_ok = _run_cli(pe_dir)
    assert cpe_ok == 0 and rpe_ok["verdict"] == "passed", rpe_ok
    assert rpe_ok["checks"]["sessions"]["session_count"] == 20
    assert rpe_ok["checks"]["sessions"]["rejected_symbol_days"] == []

    # Neg 2 (Control Case 1): orphaned shard on disk while manifest has shard=None -> readmit_quarantine_binding_mismatch.
    pe_orphan = tmp_path / "r11_ctrl1_orphan_shard"
    shutil.copytree(pe_dir, pe_orphan)
    orphan_target = pe_orphan / shard_rel_in_root
    orphan_target.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(orphan_target, "wt", encoding="utf-8") as handle:
        for row in clean_bars:
            handle.write(_canonical({**row, "fetched_at": f"{day}T08:00:00Z"}) + "\n")
    cpe_bad, rpe_bad = _run_cli(pe_orphan)
    assert cpe_bad == 1 and rpe_bad["verdict"] == "unproven", rpe_bad
    assert rpe_bad["checks"]["sessions"]["session_count"] == 19
    assert any(b["date"] == day and b["reason"] == "readmit_quarantine_binding_mismatch"
               for b in rpe_bad["checks"]["sessions"]["rejected_symbol_days"]), rpe_bad["checks"]["sessions"]

    # Control Case 1 follow-up: provider_empty -> conflict -> readmit -> reconcile_symbol_day (no_official_row) -> readmit.
    pe_requar_dir = tmp_path / "r11_ctrl1_requar_no_official"
    shutil.copytree(pe_dir, pe_requar_dir)
    pe_rq_store = IntradayStore(pe_requar_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13),
                                clock=STORE_CLOCK)
    rq_ts = datetime.fromisoformat(f"{day}T10:15:00+00:00")
    rf2_ts = f"{day}T10:30:00+00:00"
    res2_ts = datetime.fromisoformat(f"{day}T11:00:00+00:00")
    pe_rq_store.clock = _make_step_clock(rq_ts)
    rq_res = reconcile_symbol_day(pe_rq_store, OfficialDaily([], [day]), sym, day, CFG, clock=_make_step_clock(rq_ts))
    assert rq_res.outcome == "no_official_row"
    good_rows2 = bars(sym, day)
    good_rows2[-1]["close"] = 108.0
    rev_off2 = OfficialRow(
        base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low,
        probe.Decimal("108.0"), base_off.volume, base_off.available_at,
        {**base_off.ref, "line_sha256": _sha256(f"{sym}-{day}-r11-revised-2")},
    )
    pe_rq_store.clock = _make_step_clock(res2_ts)
    assert readmit_after_refetch(
        pe_rq_store, OfficialDaily([rev_off2], [day]), sym, day,
        [{**b, "fetched_at": rf2_ts} for b in good_rows2],
        CFG, raw_envelope=raw_kbar_envelope(sym, day, fetched=rf2_ts, rows=good_rows2), clock=_make_step_clock(res2_ts),
    ).outcome == "pass"
    assert len(read_reconciled_rows(pe_rq_store, sym, day)) == 271
    crq_ok, rrq_ok = _run_cli(pe_requar_dir)
    assert crq_ok == 0 and rrq_ok["verdict"] == "passed", rrq_ok
    assert rrq_ok["checks"]["sessions"]["session_count"] == 20
    assert rrq_ok["checks"]["sessions"]["rejected_symbol_days"] == []

    # 3. Control Case 2: provider_empty -> raw.add 271 bars -> no_official_row quarantine -> readmit.
    add_dir = tmp_path / "r11_ctrl2_provider_empty_then_raw_add"
    build(add_dir)
    _drop_base_sessions(add_dir)
    add_store = IntradayStore(add_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    a_rep0 = BackfillReport()
    add_store.clock = _make_step_clock(init_ts)
    _store_result(
        add_store, FinMindTaiwanKBarAdapter(), a_rep0, sym, date.fromisoformat(day), day,
        SimpleNamespace(payload={"data": []}, quota_meta={"fetched_at": f"{day}T08:00:00Z"}),
        lambda _d: True, clock=add_store.clock,
    )
    assert a_rep0.provider_empty == 1

    a_rep1 = BackfillReport()
    add_store.clock = _make_step_clock(add_ts)
    _store_result(
        add_store, FinMindTaiwanKBarAdapter(), a_rep1, sym, date.fromisoformat(day), day,
        SimpleNamespace(payload={"data": clean_raw_rows}, quota_meta={"fetched_at": f"{day}T08:05:00Z"}),
        lambda _d: True, clock=add_store.clock,
    )
    assert a_rep1.written == 1
    add_files = sorted((add_dir / raw_dir_rel).glob(f"{sym}.raw.add-*.jsonl.gz"))
    assert len(add_files) == 1
    assert add_store.read_manifest(day)["symbols"][sym]["shard"] == f"{sym}.jsonl.gz"

    add_store.clock = _make_step_clock(q_ts)
    a_q = reconcile_symbol_day(add_store, OfficialDaily([], [day]), sym, day, CFG, clock=_make_step_clock(q_ts))
    assert a_q.outcome == "no_official_row"

    a_res_clock = _make_step_clock(res_ts)
    add_store.clock = a_res_clock
    assert readmit_after_refetch(
        add_store, OfficialDaily([rev_off], [day]), sym, day,
        [{**b, "fetched_at": rf_ts} for b in clean_bars],
        CFG, raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts), clock=a_res_clock,
    ).outcome == "pass"
    assert len(read_reconciled_rows(add_store, sym, day)) == 271
    ca_ok, ra_ok = _run_cli(add_dir)
    assert ca_ok == 0 and ra_ok["verdict"] == "passed", ra_ok
    assert ra_ok["checks"]["sessions"]["session_count"] == 20
    assert ra_ok["checks"]["sessions"]["rejected_symbol_days"] == []

    # Neg 3a (Control Case 2): delete raw.add-* leaving empty raw.jsonl.gz + shard -> raw_source_without_bars.
    neg3a = tmp_path / "r11_ctrl2_neg3a_delete_raw_add"
    shutil.copytree(add_dir, neg3a)
    for p in (neg3a / raw_dir_rel).glob(f"{sym}.raw.add-*.jsonl.gz"):
        p.unlink()
    c3a, r3a = _run_cli(neg3a)
    assert c3a == 1 and r3a["verdict"] == "unproven", r3a
    assert r3a["checks"]["sessions"]["session_count"] == 19
    assert any(b["date"] == day and b["reason"] == "raw_source_without_bars"
               for b in r3a["checks"]["sessions"]["rejected_symbol_days"]), r3a["checks"]["sessions"]

    # Neg 3b (Control Case 2): delete shard AND null manifest shard/content_hash/row_count=0 with raw.add-* intact -> missing_original.
    neg3b = tmp_path / "r11_ctrl2_neg3b_delete_shard_and_null_manifest"
    shutil.copytree(add_dir, neg3b)
    (neg3b / shard_rel_in_root).unlink()
    neg3b_store = IntradayStore(neg3b / "store", usage_fn=lambda p: SimpleNamespace(free=10**13),
                                clock=_make_step_clock(res_ts))
    man3b = neg3b_store.read_manifest(day)
    man3b["symbols"][sym].update(shard=None, content_hash=None, row_count=0)
    neg3b_store._write_manifest(day, man3b)
    c3b, r3b = _run_cli(neg3b)
    assert c3b == 1 and r3b["verdict"] == "unproven", r3b
    assert r3b["checks"]["sessions"]["session_count"] == 19
    assert shard_rel in r3b["missing"]
    assert any(b["date"] == day and b["reason"] == "missing_original"
               for b in r3b["checks"]["sessions"]["rejected_symbol_days"]), r3b["checks"]["sessions"]

    # Neg 3c (Control Case 2): add an empty raw.add-*.jsonl.gz alongside valid raw.add-* -> raw_source_without_bars.
    neg3c = tmp_path / "r11_ctrl2_neg3c_empty_raw_add"
    shutil.copytree(add_dir, neg3c)
    empty_add_hash = _stable_hash({"rows": []})
    empty_add_path = neg3c / raw_dir_rel / f"{sym}.raw.add-{empty_add_hash[:16]}.jsonl.gz"
    _write_raw_gz(empty_add_path, {
        "dataset": "TaiwanStockKBar", "symbol": sym, "session_date": day,
        "fetched_at": f"{day}T08:06:00Z", "response_content_hash": empty_add_hash,
        "raw_row_count": 0, "raw_rows": [],
    })
    c3c, r3c = _run_cli(neg3c)
    assert c3c == 1 and r3c["verdict"] == "unproven", r3c
    assert r3c["checks"]["sessions"]["session_count"] == 19
    assert any(b["date"] == day and b["reason"] == "raw_source_without_bars"
               for b in r3c["checks"]["sessions"]["rejected_symbol_days"]), r3c["checks"]["sessions"]


# ------------------------------------------------------------------ Review Round 12 CLI Regressions
def test_round12_requarantine_prior_refetch_and_incoming_raw_consistency_cli(root, tmp_path):
    import shutil
    from acceptance.test_intraday_hosted import build

    day, sym = "2026-11-13", "2603"
    base_off = official(sym, day)
    raw_dir_rel = f"store/raw/tw_price_1m/{day}"
    qrec_rel = f"store/normalized/tw_price_1m_quarantine/{day}/{sym}.json"
    manifest_rel = f"store/normalized/tw_price_1m/{day}/manifest.json"

    def _off_with_close(close_val, tag):
        return OfficialRow(
            base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low,
            probe.Decimal(str(close_val)), base_off.volume, base_off.available_at,
            {**base_off.ref, "line_sha256": _sha256(f"{sym}-{day}-{tag}")},
        )

    def _rewrite_raw_fetched(raw_path, new_fetched):
        with gzip.open(raw_path, "rt", encoding="utf-8") as fh:
            lines = [json.loads(line) for line in fh if line.strip()]
        lines[0]["_envelope"]["fetched_at"] = new_fetched
        if isinstance(lines[0]["_envelope"].get("quota_meta"), dict):
            lines[0]["_envelope"]["quota_meta"]["fetched_at"] = new_fetched
        with gzip.open(raw_path, "wt", encoding="utf-8") as fh:
            fh.write("\n".join(_canonical(x) for x in lines) + "\n")

    def _build_direct_first_time(case_dir, second_reason):
        build(case_dir)
        _drop_base_sessions(case_dir)
        store = IntradayStore(case_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
        t_init = datetime.fromisoformat(f"{day}T08:00:00+00:00")
        t_q = datetime.fromisoformat(f"{day}T09:00:00+00:00")
        rf_ts = f"{day}T09:30:00+00:00"
        t_res = datetime.fromisoformat(f"{day}T10:00:00+00:00")
        init_rows = [{**b, "fetched_at": f"{day}T08:00:00Z"} for b in bars(sym, day)]
        store.clock = lambda: t_init
        assert store.put_symbol_day(
            sym, day, init_rows, raw_envelope=raw_kbar_envelope(sym, day, fetched=f"{day}T08:00:00Z", rows=init_rows),
        ).status == "written"
        if second_reason == "no_official_row":
            q_off = OfficialDaily([], [day])
        else:
            q_off = OfficialDaily([_off_with_close(104.0, "c-a"), _off_with_close(106.0, "c-b")], [day])
        store.clock = lambda: t_q
        q_res = reconcile_symbol_day(store, q_off, sym, day, CFG, clock=lambda: t_q)
        assert q_res.outcome == second_reason
        store.clock = lambda: t_res
        res = readmit_after_refetch(
            store, OfficialDaily([_off_with_close(104.0, "direct-pass")], [day]), sym, day,
            [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
            CFG, raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts), clock=lambda: t_res,
        )
        assert res.outcome == "pass", res

    def _build_requarantine(case_dir, *, with_orig_shard, second_reason):
        build(case_dir)
        _drop_base_sessions(case_dir)
        store = IntradayStore(case_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
        if with_orig_shard:
            t_init = datetime.fromisoformat(f"{day}T08:00:00+00:00")
            init_rows = [{**b, "fetched_at": f"{day}T08:00:00Z"} for b in bars(sym, day)]
            store.clock = lambda: t_init
            assert store.put_symbol_day(
                sym, day, init_rows,
                raw_envelope=raw_kbar_envelope(sym, day, fetched=f"{day}T08:00:00Z", rows=init_rows),
            ).status == "written"
        _quarantine_via_backfill_conflict(
            store, sym, day, fetched=f"{day}T08:15:00Z", q_ts=datetime.fromisoformat(f"{day}T08:20:00+00:00"),
        )
        rf1_ts = f"{day}T09:30:00+00:00"
        t_res1 = datetime.fromisoformat(f"{day}T10:00:00+00:00")
        rows1 = [{**b, "fetched_at": rf1_ts} for b in bars(sym, day)]
        rows1[-1]["close"] = 105.0
        env1 = raw_kbar_envelope(sym, day, fetched=rf1_ts, rows=rows1)
        store.clock = lambda: t_res1
        res1 = readmit_after_refetch(
            store, OfficialDaily([_off_with_close(105.0, "r12-off1")], [day]),
            sym, day, rows1, CFG, raw_envelope=env1, clock=lambda: t_res1,
        )
        assert res1.outcome == "pass", res1

        t_q2 = datetime.fromisoformat(f"{day}T10:15:00+00:00")
        if second_reason == "no_official_row":
            q2_off = OfficialDaily([], [day])
        else:
            q2_off = OfficialDaily([_off_with_close(105.0, "r12-c-a"), _off_with_close(107.0, "r12-c-b")], [day])
        store.clock = lambda: t_q2
        q2_res = reconcile_symbol_day(store, q2_off, sym, day, CFG, clock=lambda: t_q2)
        assert q2_res.outcome == second_reason

        rf2_ts = f"{day}T10:30:00+00:00"
        t_res2 = datetime.fromisoformat(f"{day}T11:00:00+00:00")
        rows2 = [{**b, "fetched_at": rf2_ts} for b in bars(sym, day)]
        rows2[-1]["close"] = 108.0
        env2 = raw_kbar_envelope(sym, day, fetched=rf2_ts, rows=rows2)
        store.clock = lambda: t_res2
        res2 = readmit_after_refetch(
            store, OfficialDaily([_off_with_close(108.0, "r12-off2")], [day]),
            sym, day, rows2, CFG, raw_envelope=env2, clock=lambda: t_res2,
        )
        assert res2.outcome == "pass", res2
        first_refetch_path = f"raw/tw_price_1m/{day}/{sym}.raw.refetch-{env1['response_content_hash'][:16]}.jsonl.gz"
        return first_refetch_path

    # 1. Positive controls: first-time direct reconciliation quarantines pass.
    for second_reason in ("no_official_row", "official_row_conflict"):
        direct_dir = tmp_path / f"r12_direct_{second_reason}"
        _build_direct_first_time(direct_dir, second_reason)
        c_ok, r_ok = _run_cli(direct_dir)
        assert c_ok == 0 and r_ok["verdict"] == "passed", (second_reason, r_ok)
        assert r_ok["checks"]["sessions"]["session_count"] == 20
        assert r_ok["checks"]["sessions"]["rejected_symbol_days"] == []

    # 2. Positive & negative CLI matrix across {with_orig_shard, shardless} x {no_official_row, official_row_conflict}.
    for with_orig_shard in (True, False):
        shard_tag = "with_shard" if with_orig_shard else "shardless"
        for second_reason in ("no_official_row", "official_row_conflict"):
            pos_dir = tmp_path / f"r12_pos_{shard_tag}_{second_reason}"
            first_refetch_rel = _build_requarantine(
                pos_dir, with_orig_shard=with_orig_shard, second_reason=second_reason,
            )
            c_ok, r_ok = _run_cli(pos_dir)
            assert c_ok == 0 and r_ok["verdict"] == "passed", (shard_tag, second_reason, r_ok)
            assert r_ok["checks"]["sessions"]["session_count"] == 20
            assert r_ok["checks"]["sessions"]["rejected_symbol_days"] == []

            # Issue 1a: delete the first raw.refetch-*.jsonl.gz -> exit 1 / unproven / 19.
            neg1a = tmp_path / f"r12_neg1a_del_refetch_{shard_tag}_{second_reason}"
            shutil.copytree(pos_dir, neg1a)
            (neg1a / "store" / first_refetch_rel).unlink()
            c1a, r1a = _run_cli(neg1a)
            assert c1a == 1 and r1a["verdict"] == "unproven", (shard_tag, second_reason, r1a)
            assert r1a["checks"]["sessions"]["session_count"] == 19
            assert any(b["date"] == day and b["reason"] == "readmit_quarantine_binding_mismatch"
                       for b in r1a["checks"]["sessions"]["rejected_symbol_days"]), r1a["checks"]["sessions"]

            # Issue 1b: rewrite first raw.refetch fetched_at <= 08:15Z (08:05Z earlier and 08:15Z equal) -> exit 1 / 19.
            for bad_ts, ts_tag in ((f"{day}T08:05:00Z", "before"), (f"{day}T08:15:00Z", "equal")):
                neg1b = tmp_path / f"r12_neg1b_early_{ts_tag}_{shard_tag}_{second_reason}"
                shutil.copytree(pos_dir, neg1b)
                _rewrite_raw_fetched(neg1b / "store" / first_refetch_rel, bad_ts)
                c1b, r1b = _run_cli(neg1b)
                assert c1b == 1 and r1b["verdict"] == "unproven", (shard_tag, second_reason, ts_tag, r1b)
                assert r1b["checks"]["sessions"]["session_count"] == 19
                assert any(b["date"] == day and b["reason"] == "readmit_quarantine_binding_mismatch"
                           for b in r1b["checks"]["sessions"]["rejected_symbol_days"]), r1b["checks"]["sessions"]

    # 3. Issue 2 negatives on with_shard official_row_conflict (and no_official_row):
    for second_reason in ("official_row_conflict", "no_official_row"):
        base_dir = tmp_path / f"r12_pos_with_shard_{second_reason}"
        qrec_base = json.loads((base_dir / qrec_rel).read_text(encoding="utf-8"))
        conflict_rel = qrec_base["incoming_raw_path"]
        assert conflict_rel and "raw.conflict-" in conflict_rel

        # 2a (exact Codex repro): delete raw.conflict, pop incoming_raw_path, clear qrec/manifest incoming_raw_refs,
        # while leaving incoming_raw_response_hash present -> exit 1 / unproven / 19 (missing_native_raw_source).
        neg2a = tmp_path / f"r12_neg2a_codex_repro_{second_reason}"
        shutil.copytree(base_dir, neg2a)
        (neg2a / "store" / conflict_rel).unlink()
        q2a = json.loads((neg2a / qrec_rel).read_text(encoding="utf-8"))
        q2a.pop("incoming_raw_path", None)
        q2a["incoming_raw_refs"] = []
        write(neg2a / qrec_rel, q2a)
        m2a_store = IntradayStore(neg2a / "store", usage_fn=lambda p: SimpleNamespace(free=10**13),
                                  clock=lambda: datetime.fromisoformat(f"{day}T10:15:00+00:00"))
        m2a = m2a_store.read_manifest(day)
        m2a["symbols"][sym]["incoming_raw_refs"] = []
        m2a_store._write_manifest(day, m2a)
        c2a, r2a = _run_cli(neg2a)
        assert c2a == 1 and r2a["verdict"] == "unproven", (second_reason, r2a)
        assert r2a["checks"]["sessions"]["session_count"] == 19
        assert any(b["date"] == day and b["reason"] == "missing_native_raw_source"
                   for b in r2a["checks"]["sessions"]["rejected_symbol_days"]), r2a["checks"]["sessions"]

        # 2b: keep incoming_raw_path & incoming_raw_response_hash, clear incoming_raw_refs & delete raw.conflict -> rejected.
        neg2b = tmp_path / f"r12_neg2b_clear_refs_keep_path_{second_reason}"
        shutil.copytree(base_dir, neg2b)
        (neg2b / "store" / conflict_rel).unlink()
        q2b = json.loads((neg2b / qrec_rel).read_text(encoding="utf-8"))
        q2b["incoming_raw_refs"] = []
        write(neg2b / qrec_rel, q2b)
        m2b_store = IntradayStore(neg2b / "store", usage_fn=lambda p: SimpleNamespace(free=10**13),
                                  clock=lambda: datetime.fromisoformat(f"{day}T10:15:00+00:00"))
        m2b = m2b_store.read_manifest(day)
        m2b["symbols"][sym]["incoming_raw_refs"] = []
        m2b_store._write_manifest(day, m2b)
        c2b, r2b = _run_cli(neg2b)
        assert c2b == 1 and r2b["verdict"] == "unproven", (second_reason, r2b)
        assert r2b["checks"]["sessions"]["session_count"] == 19
        assert any(b["date"] == day and b["reason"] == "readmit_quarantine_binding_mismatch"
                   for b in r2b["checks"]["sessions"]["rejected_symbol_days"]), r2b["checks"]["sessions"]

        # 2c: keep incoming_raw_refs & raw.conflict, null incoming_raw_response_hash -> rejected.
        neg2c = tmp_path / f"r12_neg2c_null_hash_{second_reason}"
        shutil.copytree(base_dir, neg2c)
        q2c = json.loads((neg2c / qrec_rel).read_text(encoding="utf-8"))
        q2c["incoming_raw_response_hash"] = None
        write(neg2c / qrec_rel, q2c)
        m2c_store = IntradayStore(neg2c / "store", usage_fn=lambda p: SimpleNamespace(free=10**13),
                                  clock=lambda: datetime.fromisoformat(f"{day}T10:15:00+00:00"))
        m2c = m2c_store.read_manifest(day)
        m2c["symbols"][sym]["incoming_raw_response_hash"] = None
        m2c_store._write_manifest(day, m2c)
        c2c, r2c = _run_cli(neg2c)
        assert c2c == 1 and r2c["verdict"] == "unproven", (second_reason, r2c)
        assert r2c["checks"]["sessions"]["session_count"] == 19
        assert any(b["date"] == day and b["reason"] == "readmit_quarantine_binding_mismatch"
                   for b in r2c["checks"]["sessions"]["rejected_symbol_days"]), r2c["checks"]["sessions"]

        # 2d: strip all incoming_raw_path/hash/refs from qrec+manifest while leaving raw.conflict on disk -> rejected.
        neg2d = tmp_path / f"r12_neg2d_orphan_conflict_raw_{second_reason}"
        shutil.copytree(base_dir, neg2d)
        q2d = json.loads((neg2d / qrec_rel).read_text(encoding="utf-8"))
        q2d.pop("incoming_raw_path", None)
        q2d["incoming_raw_response_hash"] = None
        q2d["incoming_raw_refs"] = []
        write(neg2d / qrec_rel, q2d)
        m2d_store = IntradayStore(neg2d / "store", usage_fn=lambda p: SimpleNamespace(free=10**13),
                                  clock=lambda: datetime.fromisoformat(f"{day}T10:15:00+00:00"))
        m2d = m2d_store.read_manifest(day)
        m2d["symbols"][sym]["incoming_raw_response_hash"] = None
        m2d["symbols"][sym]["incoming_raw_refs"] = []
        m2d_store._write_manifest(day, m2d)
        c2d, r2d = _run_cli(neg2d)
        assert c2d == 1 and r2d["verdict"] == "unproven", (second_reason, r2d)
        assert r2d["checks"]["sessions"]["session_count"] == 19
        assert any(b["date"] == day and b["reason"] == "readmit_quarantine_binding_mismatch"
                   for b in r2d["checks"]["sessions"]["rejected_symbol_days"]), r2d["checks"]["sessions"]
        assert any((neg2d / raw_dir_rel).glob(f"{sym}.raw.conflict-*.jsonl.gz"))


# ------------------------------------------------------------------ Review Round 13 CLI Regressions
def test_round13_prior_refetch_readmit_preconditions_cli(root, tmp_path):
    import shutil
    from acceptance.test_intraday_hosted import build
    from services.source_ingestion.intraday_reconcile import _fmt, aggregate_minutes, evaluate_aggregate
    from services.source_ingestion.intraday_store import _gz_bytes

    day, sym = "2026-11-13", "2603"
    base_off = official(sym, day)
    qrec_rel = f"store/normalized/tw_price_1m_quarantine/{day}/{sym}.json"

    def _off_with_close(close_val, tag):
        return OfficialRow(
            base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low,
            probe.Decimal(str(close_val)), base_off.volume, base_off.available_at,
            {**base_off.ref, "line_sha256": _sha256(f"{sym}-{day}-{tag}")},
        )

    def _drop_bars_keep_ohlcv(rows, drop_indices):
        drop_set = set(drop_indices)
        removed_vol = sum(rows[i]["volume"] for i in drop_set)
        kept = [{**r} for i, r in enumerate(rows) if i not in drop_set]
        kept[0]["volume"] += removed_vol
        return kept

    def _replace_prior_refetch(case_dir, old_rel, new_rows, fetched_ts):
        (case_dir / "store" / old_rel).unlink()
        env = raw_kbar_envelope(sym, day, fetched=fetched_ts, rows=new_rows)
        new_path = case_dir / "store" / "raw" / "tw_price_1m" / day / f"{sym}.raw.refetch-{env['response_content_hash'][:16]}.jsonl.gz"
        _write_raw_gz(new_path, env)
        return env

    def _build_chain(case_dir, *, with_orig_shard, second_reason, drop_indices=()):
        build(case_dir)
        _drop_base_sessions(case_dir)
        store = IntradayStore(case_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
        if with_orig_shard:
            t_init = datetime.fromisoformat(f"{day}T08:00:00+00:00")
            init_rows = [{**b, "fetched_at": f"{day}T08:00:00Z"} for b in bars(sym, day)]
            store.clock = lambda: t_init
            assert store.put_symbol_day(
                sym, day, init_rows,
                raw_envelope=raw_kbar_envelope(sym, day, fetched=f"{day}T08:00:00Z", rows=init_rows),
            ).status == "written"
        _quarantine_via_backfill_conflict(
            store, sym, day, fetched=f"{day}T08:15:00Z", q_ts=datetime.fromisoformat(f"{day}T08:20:00+00:00"),
        )
        rf1_ts = f"{day}T09:30:00+00:00"
        t_res1 = datetime.fromisoformat(f"{day}T10:00:00+00:00")
        rows1 = [{**b, "fetched_at": rf1_ts} for b in bars(sym, day)]
        rows1[-1]["close"] = 105.0
        if drop_indices:
            rows1 = _drop_bars_keep_ohlcv(rows1, drop_indices)
        env1 = raw_kbar_envelope(sym, day, fetched=rf1_ts, rows=rows1)
        norm1 = FinMindTaiwanKBarAdapter().normalize_kbar_payload(
            env1["raw_rows"], symbol=sym, session_date=day, fetched_at=rf1_ts,
        )
        norm_rows1 = [dict(r.metadata["normalized_row"]) for r in norm1.records]
        store.clock = lambda: t_res1
        res1 = readmit_after_refetch(
            store, OfficialDaily([_off_with_close(105.0, "r13-off1")], [day]),
            sym, day, norm_rows1, CFG, raw_envelope=env1, clock=lambda: t_res1,
        )
        assert res1.outcome == "pass", res1

        t_q2 = datetime.fromisoformat(f"{day}T10:15:00+00:00")
        if second_reason == "no_official_row":
            q2_off = OfficialDaily([], [day])
        elif second_reason == "official_row_conflict":
            q2_off = OfficialDaily([_off_with_close(105.0, "r13-c-a"), _off_with_close(107.0, "r13-c-b")], [day])
        else:  # reconciliation_fail
            q2_off = OfficialDaily([_off_with_close(108.0, "r13-fail-off2")], [day])
        store.clock = lambda: t_q2
        q2_res = reconcile_symbol_day(store, q2_off, sym, day, CFG, clock=lambda: t_q2)
        assert q2_res.outcome == ("fail" if second_reason == "fail" else second_reason)

        rf2_ts = f"{day}T10:30:00+00:00"
        t_res2 = datetime.fromisoformat(f"{day}T11:00:00+00:00")
        rows2 = [{**b, "fetched_at": rf2_ts} for b in bars(sym, day)]
        rows2[-1]["close"] = 108.0
        env2 = raw_kbar_envelope(sym, day, fetched=rf2_ts, rows=rows2)
        store.clock = lambda: t_res2
        res2 = readmit_after_refetch(
            store, OfficialDaily([_off_with_close(108.0, "r13-off2")], [day]),
            sym, day, rows2, CFG, raw_envelope=env2, clock=lambda: t_res2,
        )
        assert res2.outcome == "pass", res2
        return f"raw/tw_price_1m/{day}/{sym}.raw.refetch-{env1['response_content_hash'][:16]}.jsonl.gz"

    # 1. Verify native writer readmit_after_refetch boundary verdicts without modifying writer or SD.
    for drop_idx, want_outcome, want_reason in (
        (range(125, 136), "fail", "gap_too_long"),
        (range(15, 211, 15), "fail", "coverage_below_minimum"),
        (range(125, 135), "pass", ""),
        (range(15, 196, 15), "pass", ""),
    ):
        w_dir = tmp_path / f"native_writer_{want_reason or len(list(drop_idx))}"
        build(w_dir)
        _drop_base_sessions(w_dir)
        w_store = IntradayStore(w_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
        _quarantine_via_backfill_conflict(
            w_store, sym, day, fetched=f"{day}T08:15:00Z", q_ts=datetime.fromisoformat(f"{day}T08:20:00+00:00"),
        )
        rf_ts = f"{day}T09:30:00+00:00"
        res_ts = datetime.fromisoformat(f"{day}T10:00:00+00:00")
        w_rows = _drop_bars_keep_ohlcv([{**b, "fetched_at": rf_ts} for b in bars(sym, day)], drop_idx)
        w_rows[-1]["close"] = 105.0
        w_store.clock = lambda: res_ts
        w_res = readmit_after_refetch(
            w_store, OfficialDaily([_off_with_close(105.0, f"w-{len(w_rows)}")], [day]),
            sym, day, w_rows, CFG, raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts, rows=w_rows),
            clock=lambda: res_ts,
        )
        assert w_res.outcome == want_outcome and w_res.reason == want_reason, (want_outcome, want_reason, w_res)

    # 2. Formal CLI Matrix A: {with_shard, shardless} x {no_official_row, official_row_conflict}.
    rf1_ts = f"{day}T09:30:00+00:00"
    for with_orig_shard in (True, False):
        shard_tag = "with_shard" if with_orig_shard else "shardless"
        for second_reason in ("no_official_row", "official_row_conflict"):
            # Positive boundary controls (10 consecutive missing, 13 scattered missing).
            for b_tag, drop_idx in (("gap10", range(125, 135)), ("cov13", range(15, 196, 15))):
                pos_b = tmp_path / f"r13_pos_{b_tag}_{shard_tag}_{second_reason}"
                _build_chain(pos_b, with_orig_shard=with_orig_shard, second_reason=second_reason, drop_indices=drop_idx)
                c_pos, r_pos = _run_cli(pos_b)
                assert c_pos == 0 and r_pos["verdict"] == "passed", (b_tag, shard_tag, second_reason, r_pos)
                assert r_pos["checks"]["sessions"]["session_count"] == 20
                assert r_pos["checks"]["sessions"]["rejected_symbol_days"] == []

            # Full baseline -> Negative 1 (1-bar first raw.refetch across all 4 combos).
            base_dir = tmp_path / f"r13_base_{shard_tag}_{second_reason}"
            first_ref_rel = _build_chain(base_dir, with_orig_shard=with_orig_shard, second_reason=second_reason)
            c_ok, r_ok = _run_cli(base_dir)
            assert c_ok == 0 and r_ok["verdict"] == "passed", (shard_tag, second_reason, r_ok)

            full_rows1 = [{**b, "fetched_at": rf1_ts} for b in bars(sym, day)]
            full_rows1[-1]["close"] = 105.0
            neg_one = tmp_path / f"r13_neg_1bar_{shard_tag}_{second_reason}"
            shutil.copytree(base_dir, neg_one)
            _replace_prior_refetch(neg_one, first_ref_rel, full_rows1[:1], rf1_ts)
            c_1, r_1 = _run_cli(neg_one)
            assert c_1 == 1 and r_1["verdict"] == "unproven", (shard_tag, second_reason, r_1)
            assert r_1["checks"]["sessions"]["session_count"] == 19
            assert any(b["date"] == day and b["reason"] == "readmit_quarantine_binding_mismatch"
                       for b in r_1["checks"]["sessions"]["rejected_symbol_days"]), r_1["checks"]["sessions"]

            # Negative 2 (11 consecutive missing -> gap_too_long) & Negative 3 (14 scattered missing -> coverage_below_minimum).
            if (with_orig_shard, second_reason) in ((True, "no_official_row"), (False, "official_row_conflict")):
                for n_tag, drop_idx in (("gap11", range(125, 136)), ("cov14", range(15, 211, 15))):
                    neg_b = tmp_path / f"r13_neg_{n_tag}_{shard_tag}_{second_reason}"
                    shutil.copytree(base_dir, neg_b)
                    _replace_prior_refetch(neg_b, first_ref_rel, _drop_bars_keep_ohlcv(full_rows1, drop_idx), rf1_ts)
                    c_b, r_b = _run_cli(neg_b)
                    assert c_b == 1 and r_b["verdict"] == "unproven", (n_tag, shard_tag, second_reason, r_b)
                    assert r_b["checks"]["sessions"]["session_count"] == 19
                    assert any(b["date"] == day and b["reason"] == "readmit_quarantine_binding_mismatch"
                               for b in r_b["checks"]["sessions"]["rejected_symbol_days"]), r_b["checks"]["sessions"]

    # 3. Formal CLI Matrix B: reconciliation_fail with detail.source_refs.minute.readmitted_rows_sha256.
    for with_orig_shard in (True, False):
        shard_tag = "with_shard" if with_orig_shard else "shardless"
        for b_tag, drop_idx in (("gap10", range(125, 135)), ("cov13", range(15, 196, 15))):
            pos_f = tmp_path / f"r13_fail_pos_{b_tag}_{shard_tag}"
            _build_chain(pos_f, with_orig_shard=with_orig_shard, second_reason="fail", drop_indices=drop_idx)
            cf_ok, rf_ok = _run_cli(pos_f)
            assert cf_ok == 0 and rf_ok["verdict"] == "passed", (b_tag, shard_tag, rf_ok)
            assert rf_ok["checks"]["sessions"]["session_count"] == 20
            assert rf_ok["checks"]["sessions"]["rejected_symbol_days"] == []

        base_f = tmp_path / f"r13_fail_base_{shard_tag}"
        first_fail_rel = _build_chain(base_f, with_orig_shard=with_orig_shard, second_reason="fail")
        full_rows1 = [{**b, "fetched_at": rf1_ts} for b in bars(sym, day)]
        full_rows1[-1]["close"] = 105.0
        for n_tag, bad_rows in (
            ("1bar", full_rows1[:1]),
            ("gap11", _drop_bars_keep_ohlcv(full_rows1, range(125, 136))),
            ("cov14", _drop_bars_keep_ohlcv(full_rows1, range(15, 211, 15))),
        ):
            neg_f = tmp_path / f"r13_fail_neg_{n_tag}_{shard_tag}"
            shutil.copytree(base_f, neg_f)
            bad_env = _replace_prior_refetch(neg_f, first_fail_rel, bad_rows, rf1_ts)
            bad_norm = FinMindTaiwanKBarAdapter().normalize_kbar_payload(
                bad_env["raw_rows"], symbol=sym, session_date=day, fetched_at=rf1_ts,
            )
            bad_ordered = sorted([r.metadata["normalized_row"] for r in bad_norm.records], key=lambda r: r["bar_start"])
            bad_sha = _sha256(_gz_bytes(_canonical(r) for r in bad_ordered))
            bad_agg = aggregate_minutes(bad_ordered, CFG)
            qrec = json.loads((neg_f / qrec_rel).read_text(encoding="utf-8"))
            qrec["detail"]["source_refs"]["minute"] = {"readmitted_rows_sha256": bad_sha, "row_count": len(bad_ordered)}
            qrec["detail"]["observed"] = {
                k: json.loads(_canonical(_fmt(bad_agg.get(k))))
                for k in (*probe.PRICE_FIELDS, "volume", "raw_volume", "bar_count", "coverage", "longest_missing_run")
            }
            off2 = _off_with_close(108.0, "r13-fail-off2")
            exp_viols = json.loads(_canonical(evaluate_aggregate(bad_agg, off2, CFG, {"status": "ok", "volume": off2.volume, "basis": "official_total"})))
            qrec["detail"]["violations"] = exp_viols
            qrec["detail"]["reason"] = ",".join(sorted({v["reason"] for v in exp_viols}))
            write(neg_f / qrec_rel, qrec)
            cf_bad, rf_bad = _run_cli(neg_f)
            assert cf_bad == 1 and rf_bad["verdict"] == "unproven", (n_tag, shard_tag, rf_bad)
            assert rf_bad["checks"]["sessions"]["session_count"] == 19
            assert any(b["date"] == day and b["reason"] == "readmit_quarantine_binding_mismatch"
                       for b in rf_bad["checks"]["sessions"]["rejected_symbol_days"]), rf_bad["checks"]["sessions"]


# ------------------------------------------------------------------ Review Round 14 CLI Regressions
def test_round14_prior_refetch_must_be_strictly_after_original_shard_cli(tmp_path):
    import shutil
    from acceptance.test_intraday_hosted import build
    from services.source_ingestion.intraday_store import _gz_bytes

    day, sym = "2026-11-12", "2317"
    base_off = official(sym, day)
    qrec_rel = f"store/normalized/tw_price_1m_quarantine/{day}/{sym}.json"

    def _off_with_close(close_val, tag):
        return OfficialRow(
            base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low,
            probe.Decimal(str(close_val)), base_off.volume, base_off.available_at,
            {**base_off.ref, "line_sha256": _sha256(f"{sym}-{day}-{tag}")},
        )

    def _build_requarantined_2317(case_dir, rf1_ts=f"{day}T09:30:00Z"):
        build(case_dir)
        _drop_base_sessions(case_dir)
        store = IntradayStore(case_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
        q_ts = datetime.fromisoformat(f"{day}T09:00:00+00:00")
        res1_ts = datetime.fromisoformat(f"{day}T10:00:00+00:00")
        bad_rows = bars(sym, day)
        bad_rows[-1]["close"] = 120.0
        init_env = raw_kbar_envelope(sym, day, fetched=f"{day}T08:00:00Z", rows=bad_rows)
        store.clock = lambda: q_ts
        store.put_symbol_day(sym, day, [{**b, "fetched_at": f"{day}T08:00:00Z"} for b in bad_rows], raw_envelope=init_env)
        assert reconcile_symbol_day(store, OfficialDaily([base_off], [day]), sym, day, CFG, clock=lambda: q_ts).outcome == "fail"

        env1 = raw_kbar_envelope(sym, day, fetched=rf1_ts)
        norm1 = FinMindTaiwanKBarAdapter().normalize_kbar_payload(env1["raw_rows"], symbol=sym, session_date=day, fetched_at=rf1_ts)
        good_rows1 = [dict(r.metadata["normalized_row"]) for r in norm1.records]
        store.clock = lambda: res1_ts
        assert readmit_after_refetch(store, OfficialDaily([base_off], [day]), sym, day, good_rows1, CFG,
                                     raw_envelope=env1, clock=lambda: res1_ts).outcome == "pass"

        bad_off = _off_with_close(130.0, "r14-bad-off")
        re_q_ts = datetime.fromisoformat(f"{day}T10:15:00+00:00")
        store.clock = lambda: re_q_ts
        assert reconcile_symbol_day(store, OfficialDaily([bad_off], [day]), sym, day, CFG, clock=lambda: re_q_ts).outcome == "fail"

        rf2_ts = f"{day}T10:30:00+00:00"
        res2_ts = datetime.fromisoformat(f"{day}T11:00:00+00:00")
        good_rows2 = bars(sym, day)
        good_rows2[-1]["close"] = 130.0
        env2 = raw_kbar_envelope(sym, day, fetched=rf2_ts, rows=good_rows2)
        store.clock = lambda: res2_ts
        assert readmit_after_refetch(
            store, OfficialDaily([bad_off], [day]), sym, day,
            [{**b, "fetched_at": rf2_ts} for b in good_rows2], CFG, raw_envelope=env2, clock=lambda: res2_ts,
        ).outcome == "pass"
        return f"raw/tw_price_1m/{day}/{sym}.raw.refetch-{env1['response_content_hash'][:16]}.jsonl.gz"

    def _rewrite_prior_and_recompute_sha(case_dir, prior_rel, new_fetched_iso):
        raw_path = case_dir / "store" / prior_rel
        with gzip.open(raw_path, "rt", encoding="utf-8") as fh:
            lines = [json.loads(line) for line in fh if line.strip()]
        lines[0]["_envelope"]["fetched_at"] = new_fetched_iso
        if isinstance(lines[0]["_envelope"].get("quota_meta"), dict):
            lines[0]["_envelope"]["quota_meta"]["fetched_at"] = new_fetched_iso
        with gzip.open(raw_path, "wt", encoding="utf-8") as fh:
            fh.write("\n".join(_canonical(x) for x in lines) + "\n")
        raw_rows = lines[1:]
        norm = FinMindTaiwanKBarAdapter().normalize_kbar_payload(
            raw_rows, symbol=sym, session_date=day, fetched_at=new_fetched_iso,
            provider_published_at=lines[0]["_envelope"].get("provider_published_at"),
        )
        ordered = sorted([r.metadata["normalized_row"] for r in norm.records], key=lambda r: r["bar_start"])
        new_sha = _sha256(_gz_bytes(_canonical(r) for r in ordered))
        qrec = json.loads((case_dir / qrec_rel).read_text(encoding="utf-8"))
        qrec["detail"]["source_refs"]["minute"] = {"readmitted_rows_sha256": new_sha, "row_count": len(ordered)}
        write(case_dir / qrec_rel, qrec)

    # Positive 1a: baseline 09:30Z (> 08:00Z orig shard, <= 10:15Z checked_at).
    pos_dir = tmp_path / "r14_pos_0930"
    prior_rel = _build_requarantined_2317(pos_dir)
    c_ok, r_ok = _run_cli(pos_dir)
    assert c_ok == 0 and r_ok["verdict"] == "passed", r_ok
    assert r_ok["checks"]["sessions"]["session_count"] == 20
    assert r_ok["checks"]["sessions"]["rejected_symbol_days"] == []

    # Positive 1b: 08:00:01Z (strictly after 08:00:00Z orig shard, <= 10:15Z checked_at) passes.
    pos_lb = tmp_path / "r14_pos_080001"
    shutil.copytree(pos_dir, pos_lb)
    _rewrite_prior_and_recompute_sha(pos_lb, prior_rel, f"{day}T08:00:01Z")
    c_lb, r_lb = _run_cli(pos_lb)
    assert c_lb == 0 and r_lb["verdict"] == "passed", r_lb
    assert r_lb["checks"]["sessions"]["session_count"] == 20
    assert r_lb["checks"]["sessions"]["rejected_symbol_days"] == []

    # Negatives 1a & 1b (Codex repro): 07:55Z (< 08:00Z) and 08:00Z (== 08:00Z) with recomputed SHA must fail.
    for tag, bad_ts in (("earlier_0755", f"{day}T07:55:00Z"), ("equal_0800", f"{day}T08:00:00Z")):
        neg_dir = tmp_path / f"r14_neg_{tag}"
        shutil.copytree(pos_dir, neg_dir)
        _rewrite_prior_and_recompute_sha(neg_dir, prior_rel, bad_ts)
        c_bad, r_bad = _run_cli(neg_dir)
        assert c_bad == 1 and r_bad["verdict"] == "unproven", (tag, r_bad)
        assert r_bad["checks"]["sessions"]["session_count"] == 19
        assert any(b["date"] == day and b["reason"] == "readmit_quarantine_binding_mismatch"
                   for b in r_bad["checks"]["sessions"]["rejected_symbol_days"]), r_bad["checks"]["sessions"]

    # Negative 1c: upper checked_at bound still enforced (checked_at 09:20Z < prior refetch 09:30Z <= q_at 10:15Z).
    neg_upper = tmp_path / "r14_neg_checked_at_upper"
    shutil.copytree(pos_dir, neg_upper)
    qrec_u = json.loads((neg_upper / qrec_rel).read_text(encoding="utf-8"))
    qrec_u["detail"]["checked_at"] = f"{day}T09:20:00+00:00"
    write(neg_upper / qrec_rel, qrec_u)
    c_u, r_u = _run_cli(neg_upper)
    assert c_u == 1 and r_u["verdict"] == "unproven", r_u
    assert r_u["checks"]["sessions"]["session_count"] == 19
    assert any(b["date"] == day and b["reason"] == "readmit_quarantine_binding_mismatch"
               for b in r_u["checks"]["sessions"]["rejected_symbol_days"]), r_u["checks"]["sessions"]


def test_round14_post_quarantine_refetch_uniqueness_and_multi_prior_preservation_cli(tmp_path):
    import shutil
    from acceptance.test_intraday_hosted import build

    # 1. Positive 2a: _setup_2603_readmitted baseline passes with 20 sessions.
    day_2603, sym_2603 = "2026-11-13", "2603"
    pos_2603 = tmp_path / "r14_2603_pos"
    build(pos_2603)
    _drop_base_sessions(pos_2603)
    _setup_2603_readmitted(pos_2603, day_2603, sym_2603)
    c_ok, r_ok = _run_cli(pos_2603)
    assert c_ok == 0 and r_ok["verdict"] == "passed", r_ok
    assert r_ok["checks"]["sessions"]["session_count"] == 20
    assert r_ok["checks"]["sessions"]["rejected_symbol_days"] == []

    # 2. Negatives 2a-2f (Codex repro + 271-bar extra): extra post-quarantine raw.refetch at 09:10Z, 09:30Z, or 10:15Z.
    diff_271 = bars(sym_2603, day_2603)
    diff_271[-1]["close"] = 105.0
    for rows_tag, extra_rows in (("1bar", bars(sym_2603, day_2603)[:1]), ("271bar_diff", diff_271)):
        for ts_tag, extra_ts in (("0910", f"{day_2603}T09:10:00Z"),
                                 ("0930", f"{day_2603}T09:30:00Z"),
                                 ("1015", f"{day_2603}T10:15:00Z")):
            neg_dir = tmp_path / f"r14_2603_extra_{rows_tag}_{ts_tag}"
            shutil.copytree(pos_2603, neg_dir)
            extra_env = raw_kbar_envelope(sym_2603, day_2603, fetched=extra_ts, rows=extra_rows)
            extra_path = (
                neg_dir / "store" / "raw" / "tw_price_1m" / day_2603
                / f"{sym_2603}.raw.refetch-{extra_env['response_content_hash'][:16]}.jsonl.gz"
            )
            assert not extra_path.exists()
            _write_raw_gz(extra_path, extra_env)
            c_bad, r_bad = _run_cli(neg_dir)
            assert c_bad == 1 and r_bad["verdict"] == "unproven", (rows_tag, ts_tag, r_bad)
            assert r_bad["checks"]["sessions"]["session_count"] == 19
            assert any(b["date"] == day_2603 and b["reason"] == "readmit_quarantine_binding_mismatch"
                       for b in r_bad["checks"]["sessions"]["rejected_symbol_days"]), r_bad["checks"]["sessions"]

    # 3. Positive 2b: 3-cycle native chain (2 legitimate prior refetches + 1 post-quarantine refetch) passes.
    day_2317, sym_2317 = "2026-11-12", "2317"
    base_off = official(sym_2317, day_2317)

    def _off_close(close_val, tag):
        return OfficialRow(
            base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low,
            probe.Decimal(str(close_val)), base_off.volume, base_off.available_at,
            {**base_off.ref, "line_sha256": _sha256(f"{sym_2317}-{day_2317}-{tag}")},
        )

    multi_dir = tmp_path / "r14_multi_prior_pos"
    build(multi_dir)
    _drop_base_sessions(multi_dir)
    store = IntradayStore(multi_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    t_q1 = datetime.fromisoformat(f"{day_2317}T08:10:00+00:00")
    bad_init = bars(sym_2317, day_2317)
    bad_init[-1]["close"] = 120.0
    store.clock = lambda: t_q1
    store.put_symbol_day(
        sym_2317, day_2317, [{**b, "fetched_at": f"{day_2317}T08:00:00Z"} for b in bad_init],
        raw_envelope=raw_kbar_envelope(sym_2317, day_2317, fetched=f"{day_2317}T08:00:00Z", rows=bad_init),
    )
    assert reconcile_symbol_day(store, OfficialDaily([base_off], [day_2317]), sym_2317, day_2317, CFG, clock=lambda: t_q1).outcome == "fail"

    def _run_readmit(rf_iso, res_iso, close_val, tag):
        r_rows = bars(sym_2317, day_2317)
        r_rows[-1]["close"] = close_val
        env = raw_kbar_envelope(sym_2317, day_2317, fetched=rf_iso, rows=r_rows)
        norm = FinMindTaiwanKBarAdapter().normalize_kbar_payload(env["raw_rows"], symbol=sym_2317, session_date=day_2317, fetched_at=rf_iso)
        norm_rows = [dict(r.metadata["normalized_row"]) for r in norm.records]
        res_dt = datetime.fromisoformat(res_iso)
        store.clock = lambda: res_dt
        res = readmit_after_refetch(store, OfficialDaily([_off_close(close_val, tag)], [day_2317]),
                                    sym_2317, day_2317, norm_rows, CFG, raw_envelope=env, clock=lambda: res_dt)
        assert res.outcome == "pass", (tag, res)

    _run_readmit(f"{day_2317}T08:30:00Z", f"{day_2317}T08:40:00+00:00", 100.0, "c1")
    t_q2 = datetime.fromisoformat(f"{day_2317}T09:00:00+00:00")
    store.clock = lambda: t_q2
    assert reconcile_symbol_day(store, OfficialDaily([_off_close(115.0, "c2")], [day_2317]),
                                sym_2317, day_2317, CFG, clock=lambda: t_q2).outcome == "fail"
    _run_readmit(f"{day_2317}T09:30:00Z", f"{day_2317}T09:40:00+00:00", 115.0, "c2")
    t_q3 = datetime.fromisoformat(f"{day_2317}T10:15:00+00:00")
    store.clock = lambda: t_q3
    assert reconcile_symbol_day(store, OfficialDaily([_off_close(130.0, "c3")], [day_2317]),
                                sym_2317, day_2317, CFG, clock=lambda: t_q3).outcome == "fail"
    _run_readmit(f"{day_2317}T10:30:00Z", f"{day_2317}T11:00:00+00:00", 130.0, "c3")

    refetch_files = sorted((multi_dir / "store" / "raw" / "tw_price_1m" / day_2317).glob(f"{sym_2317}.raw.refetch-*.jsonl.gz"))
    assert len(refetch_files) == 3
    cm_ok, rm_ok = _run_cli(multi_dir)
    assert cm_ok == 0 and rm_ok["verdict"] == "passed", rm_ok
    assert rm_ok["checks"]["sessions"]["session_count"] == 20
    assert rm_ok["checks"]["sessions"]["rejected_symbol_days"] == []

    # 4. Negative 2g: adding an extra post-quarantine 1-bar raw.refetch on the 3-cycle chain fails closed.
    for ts_tag, extra_ts in (("1020", f"{day_2317}T10:20:00Z"), ("1115", f"{day_2317}T11:15:00Z")):
        multi_neg = tmp_path / f"r14_multi_prior_neg_{ts_tag}"
        shutil.copytree(multi_dir, multi_neg)
        extra_env = raw_kbar_envelope(sym_2317, day_2317, fetched=extra_ts, rows=bars(sym_2317, day_2317)[:1])
        extra_path = (
            multi_neg / "store" / "raw" / "tw_price_1m" / day_2317
            / f"{sym_2317}.raw.refetch-{extra_env['response_content_hash'][:16]}.jsonl.gz"
        )
        _write_raw_gz(extra_path, extra_env)
        cm_bad, rm_bad = _run_cli(multi_neg)
        assert cm_bad == 1 and rm_bad["verdict"] == "unproven", (ts_tag, rm_bad)
        assert rm_bad["checks"]["sessions"]["session_count"] == 19
        assert any(b["date"] == day_2317 and b["reason"] == "readmit_quarantine_binding_mismatch"
                   for b in rm_bad["checks"]["sessions"]["rejected_symbol_days"]), rm_bad["checks"]["sessions"]


# ------------------------------------------------------------------ Review Round 15 CLI Regressions
def test_round15_requarantine_must_match_latest_prior_readmission_cli(tmp_path):
    import shutil
    from acceptance.test_intraday_hosted import build

    day, sym = "2026-11-12", "2317"
    base_off = official(sym, day)
    qrec_rel = f"store/normalized/tw_price_1m_quarantine/{day}/{sym}.json"

    def _off_close(close_val, tag):
        return OfficialRow(
            base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low,
            probe.Decimal(str(close_val)), base_off.volume, base_off.available_at,
            {**base_off.ref, "line_sha256": _sha256(f"{sym}-{day}-{tag}")},
        )

    def _put_init_shard(case_dir, close_val):
        build(case_dir)
        _drop_base_sessions(case_dir)
        st = IntradayStore(case_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
        t_put = datetime.fromisoformat(f"{day}T08:00:00+00:00")
        init_rows = bars(sym, day)
        init_rows[-1]["close"] = close_val
        st.clock = lambda: t_put
        st.put_symbol_day(
            sym, day, [{**b, "fetched_at": f"{day}T08:00:00Z"} for b in init_rows],
            raw_envelope=raw_kbar_envelope(sym, day, fetched=f"{day}T08:00:00Z", rows=init_rows),
        )
        return st

    def _do_readmit(st, rf_iso, res_iso, close_val, off_obj):
        r_rows = bars(sym, day)
        r_rows[-1]["close"] = close_val
        env = raw_kbar_envelope(sym, day, fetched=rf_iso, rows=r_rows)
        norm = FinMindTaiwanKBarAdapter().normalize_kbar_payload(
            env["raw_rows"], symbol=sym, session_date=day, fetched_at=rf_iso,
        )
        norm_rows = [dict(r.metadata["normalized_row"]) for r in norm.records]
        res_dt = datetime.fromisoformat(res_iso)
        st.clock = lambda: res_dt
        res = readmit_after_refetch(
            st, off_obj, sym, day, norm_rows, CFG, raw_envelope=env, clock=lambda: res_dt,
        )
        assert res.outcome == "pass", (rf_iso, res)
        return f"raw/tw_price_1m/{day}/{sym}.raw.refetch-{env['response_content_hash'][:16]}.jsonl.gz"

    # Build initial 08:00Z shard (close=103), save orig_fork before any readmission.
    main_pre = tmp_path / "r15_main_pre"
    st_main = _put_init_shard(main_pre, 103.0)
    orig_fork = tmp_path / "r15_orig_fork"
    shutil.copytree(main_pre, orig_fork)

    # Gen 1: 08:10Z fail vs 100 -> 08:30Z refetch close=100 / 08:40Z readmit. Save gen1_fork.
    t_q1 = datetime.fromisoformat(f"{day}T08:10:00+00:00")
    st_main.clock = lambda: t_q1
    off_100 = OfficialDaily([_off_close(100.0, "c1")], [day])
    assert reconcile_symbol_day(st_main, off_100, sym, day, CFG, clock=lambda: t_q1).outcome == "fail"
    gen1_rel = _do_readmit(st_main, f"{day}T08:30:00Z", f"{day}T08:40:00+00:00", 100.0, off_100)

    gen1_fork = tmp_path / "r15_gen1_fork"
    shutil.copytree(main_pre, gen1_fork)

    # Gen 2: 09:00Z fail vs 105 -> 09:30Z refetch close=105 / 09:40Z readmit.
    t_q2 = datetime.fromisoformat(f"{day}T09:00:00+00:00")
    st_main.clock = lambda: t_q2
    off_105 = OfficialDaily([_off_close(105.0, "c2")], [day])
    assert reconcile_symbol_day(st_main, off_105, sym, day, CFG, clock=lambda: t_q2).outcome == "fail"
    _do_readmit(st_main, f"{day}T09:30:00Z", f"{day}T09:40:00+00:00", 105.0, off_105)

    # Branch at 09:40Z for the 3 third-cycle re-quarantine modes at 10:15Z, then 10:30Z refetch 102 / 11:00Z readmit.
    off_102 = OfficialDaily([_off_close(102.0, "c3")], [day])
    off_none = OfficialDaily([], [day])
    off_conflict = OfficialDaily([_off_close(102.0, "conf-a"), _off_close(105.0, "conf-b")], [day])
    t_q3 = datetime.fromisoformat(f"{day}T10:15:00+00:00")

    branch_dirs = {}
    for mode, q_off, exp_outcome in (
        ("fail", off_102, "fail"),
        ("no_official_row", off_none, "no_official_row"),
        ("official_row_conflict", off_conflict, "official_row_conflict"),
    ):
        bdir = tmp_path / f"r15_main_{mode}"
        shutil.copytree(main_pre, bdir)
        bst = IntradayStore(bdir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=lambda: t_q3)
        assert reconcile_symbol_day(bst, q_off, sym, day, CFG, clock=lambda: t_q3).outcome == exp_outcome
        _do_readmit(bst, f"{day}T10:30:00Z", f"{day}T11:00:00+00:00", 102.0, off_102)
        branch_dirs[mode] = bdir

        # Positive 1-3: mainline 3-cycle chain passes for all three 10:15Z re-quarantine modes.
        c_ok, r_ok = _run_cli(bdir)
        assert c_ok == 0 and r_ok["verdict"] == "passed", (mode, r_ok)
        assert r_ok["checks"]["sessions"]["session_count"] == 20
        assert r_ok["checks"]["sessions"]["rejected_symbol_days"] == []

    # Positive 4: direct first-time quarantine controls (no prior refetches) pass for all three modes.
    for mode, init_close, q_off, exp_outcome in (
        ("fail", 103.0, off_102, "fail"),
        ("no_official_row", 102.0, off_none, "no_official_row"),
        ("official_row_conflict", 102.0, off_conflict, "official_row_conflict"),
    ):
        ddir = tmp_path / f"r15_direct_{mode}"
        dst = _put_init_shard(ddir, init_close)
        dst.clock = lambda: t_q3
        assert reconcile_symbol_day(dst, q_off, sym, day, CFG, clock=lambda: t_q3).outcome == exp_outcome
        _do_readmit(dst, f"{day}T10:30:00Z", f"{day}T11:00:00+00:00", 102.0, off_102)
        c_dir, r_dir = _run_cli(ddir)
        assert c_dir == 0 and r_dir["verdict"] == "passed", (mode, r_dir)
        assert r_dir["checks"]["sessions"]["session_count"] == 20
        assert r_dir["checks"]["sessions"]["rejected_symbol_days"] == []

    # Generate authentic 10:15Z fail details on gen1_fork (gen 1 SHA) and orig_fork (original shard SHA).
    st_gen1 = IntradayStore(gen1_fork / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=lambda: t_q3)
    assert reconcile_symbol_day(st_gen1, off_102, sym, day, CFG, clock=lambda: t_q3).outcome == "fail"
    gen1_detail = json.loads((gen1_fork / qrec_rel).read_text(encoding="utf-8"))["detail"]

    st_orig = IntradayStore(orig_fork / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=lambda: t_q3)
    assert reconcile_symbol_day(st_orig, off_102, sym, day, CFG, clock=lambda: t_q3).outcome == "fail"
    orig_detail = json.loads((orig_fork / qrec_rel).read_text(encoding="utf-8"))["detail"]

    main_fail_qrec = json.loads((branch_dirs["fail"] / qrec_rel).read_text(encoding="utf-8"))
    assert (
        gen1_detail["source_refs"]["minute"]["readmitted_rows_sha256"]
        != main_fail_qrec["detail"]["source_refs"]["minute"]["readmitted_rows_sha256"]
    )
    assert "shard_sha256" in orig_detail["source_refs"]["minute"]

    def _assert_rejected(neg_dir, tag):
        c_bad, r_bad = _run_cli(neg_dir)
        assert c_bad == 1 and r_bad["verdict"] == "unproven", (tag, r_bad)
        assert r_bad["checks"]["sessions"]["session_count"] == 19, (tag, r_bad["checks"]["sessions"])
        assert any(
            b["date"] == day and b["reason"] == "readmit_quarantine_binding_mismatch"
            for b in r_bad["checks"]["sessions"]["rejected_symbol_days"]
        ), (tag, r_bad["checks"]["sessions"])

    # Negative 1: prior-generation detail replay (gen 1 detail swapped onto mainline 3-cycle fail).
    neg_gen1 = tmp_path / "r15_neg_gen1_replay"
    shutil.copytree(branch_dirs["fail"], neg_gen1)
    q_gen1 = copy.deepcopy(main_fail_qrec)
    q_gen1["detail"] = copy.deepcopy(gen1_detail)
    write(neg_gen1 / qrec_rel, q_gen1)
    _assert_rejected(neg_gen1, "gen1_replay")

    # Negative 2: prior-generation detail replay with backdated detail.checked_at=09:20Z.
    neg_gen1_early = tmp_path / "r15_neg_gen1_early_checked_at"
    shutil.copytree(branch_dirs["fail"], neg_gen1_early)
    q_gen1_early = copy.deepcopy(main_fail_qrec)
    q_gen1_early["detail"] = copy.deepcopy(gen1_detail)
    q_gen1_early["detail"]["checked_at"] = f"{day}T09:20:00Z"
    write(neg_gen1_early / qrec_rel, q_gen1_early)
    _assert_rejected(neg_gen1_early, "gen1_replay_early_checked_at")

    # Negative 3: original-shard detail replay onto mainline 3-cycle fail.
    neg_orig = tmp_path / "r15_neg_orig_shard_replay"
    shutil.copytree(branch_dirs["fail"], neg_orig)
    q_orig = copy.deepcopy(main_fail_qrec)
    q_orig["detail"] = copy.deepcopy(orig_detail)
    write(neg_orig / qrec_rel, q_orig)
    _assert_rejected(neg_orig, "orig_shard_replay")

    # Negative 4 & 5: detail.checked_at=09:20Z (< 09:30Z latest prior refetch) on no_official_row and official_row_conflict.
    for mode in ("no_official_row", "official_row_conflict"):
        neg_early = tmp_path / f"r15_neg_{mode}_early_checked_at"
        shutil.copytree(branch_dirs[mode], neg_early)
        q_mode = json.loads((neg_early / qrec_rel).read_text(encoding="utf-8"))
        q_mode["detail"]["checked_at"] = f"{day}T09:20:00Z"
        write(neg_early / qrec_rel, q_mode)
        _assert_rejected(neg_early, f"{mode}_early_checked_at")

    # Negative 6: tied latest_got timestamp (08:30Z prior refetch rewritten to 09:30Z).
    neg_tied = tmp_path / "r15_neg_tied_latest_got"
    shutil.copytree(branch_dirs["fail"], neg_tied)
    gen1_path = neg_tied / "store" / gen1_rel
    with gzip.open(gen1_path, "rt", encoding="utf-8") as fh:
        lines = [json.loads(line) for line in fh if line.strip()]
    lines[0]["_envelope"]["fetched_at"] = f"{day}T09:30:00Z"
    if isinstance(lines[0]["_envelope"].get("quota_meta"), dict):
        lines[0]["_envelope"]["quota_meta"]["fetched_at"] = f"{day}T09:30:00Z"
    _write_raw_gz(
        gen1_path,
        {**lines[0]["_envelope"], "raw_rows": lines[1:]},
    )
    _assert_rejected(neg_tied, "tied_latest_got")


# ------------------------------------------------------------------ Review Round 16 CLI Regressions
def test_round16_same_official_avail_and_initial_stored_at_cli(tmp_path):
    import shutil
    from acceptance.test_intraday_hosted import build

    base_dir = tmp_path / "r16_base"
    build(base_dir)
    _drop_base_sessions(base_dir, days=("2026-10-13",))
    _setup_readmitted_d_day(base_dir)

    sidecar_rel = f"store/normalized/tw_price_1m_reconciled/{D}/{SYMBOL}.json"
    qrec_rel = f"store/normalized/tw_price_1m_quarantine/{D}/{SYMBOL}.json"
    manifest_rel = f"store/normalized/tw_price_1m/{D}/manifest.json"

    def _assert_cli_pass(case_dir, tag):
        code, rep = _run_cli(case_dir)
        assert code == 0 and rep["verdict"] == "passed", (tag, rep)
        assert rep["checks"]["sessions"]["session_count"] == 20, (tag, rep["checks"]["sessions"])
        assert rep["checks"]["sessions"]["rejected_symbol_days"] == [], (tag, rep["checks"]["sessions"])
        assert rep["checks"]["chain:c1"]["status"] == "passed", (tag, rep["checks"]["chain:c1"])
        assert rep["checks"]["chain"]["status"] == "passed", (tag, rep["checks"]["chain"])
        return rep

    def _assert_cli_reject(case_dir, tag, want_reason):
        code, rep = _run_cli(case_dir)
        assert code == 1 and rep["verdict"] == "unproven", (tag, rep)
        assert rep["checks"]["sessions"]["session_count"] == 19, (tag, rep["checks"]["sessions"])
        assert D not in rep["checks"]["sessions"]["sessions"], (tag, rep["checks"]["sessions"])
        assert any(
            b["date"] == D and b["reason"] == want_reason
            for b in rep["checks"]["sessions"]["rejected_symbol_days"]
        ), (tag, rep["checks"]["sessions"])
        assert rep["checks"]["chain:c1"]["status"] == "unproven", (tag, rep["checks"]["chain:c1"])
        assert rep["checks"]["chain:c1"]["reason"] == want_reason, (tag, rep["checks"]["chain:c1"])
        assert rep["checks"]["chain"]["status"] == "unproven", (tag, rep["checks"]["chain"])
        return rep

    # Baseline Shape A (initial) passes, and native reconcile_symbol_day(write=False) at 09:00Z
    # with official available_at=09:45Z yields pending_official/official_row_not_yet_available.
    _assert_cli_pass(base_dir, "base_shape_a")
    base_store = IntradayStore(base_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    base_off = official(SYMBOL, D)
    late_off = OfficialRow(
        base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low,
        base_off.close, base_off.volume, datetime.fromisoformat(f"{D}T09:45:00+00:00"), base_off.ref,
    )
    probe_dir = tmp_path / "r16_native_pending_probe"
    shutil.copytree(base_dir, probe_dir)
    # Restore manifest status=accepted for SYMBOL/D to run reconcile_symbol_day on the original bad shard at 09:00Z.
    pm_path = probe_dir / manifest_rel
    pm = json.loads(pm_path.read_text(encoding="utf-8"))
    pm["symbols"][SYMBOL]["status"] = "accepted"
    write(pm_path, pm)
    probe_store = IntradayStore(probe_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    pending_res = reconcile_symbol_day(
        probe_store, OfficialDaily([late_off], [D]), SYMBOL, D, CFG,
        clock=lambda: datetime.fromisoformat(f"{D}T09:00:00+00:00"), write=False,
    )
    assert pending_res.outcome == "pending_official" and pending_res.reason == "official_row_not_yet_available"

    # Build genuine Shape B (reconciled rewrite) baseline on a copy of base_dir.
    shape_b_dir = tmp_path / "r16_base_shape_b"
    shutil.copytree(base_dir, shape_b_dir)
    sb_rec = json.loads((shape_b_dir / sidecar_rel).read_text(encoding="utf-8"))
    sb_rec["config_hash"] = "stale-config-hash"
    write(shape_b_dir / sidecar_rel, sb_rec)
    sb_store = IntradayStore(shape_b_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    sb_res = reconcile_symbol_day(
        sb_store, OfficialDaily([base_off], [D]), SYMBOL, D, CFG,
        clock=lambda: datetime.fromisoformat(f"{D}T10:00:00+00:00"),
    )
    assert sb_res.outcome == "pass" and not sb_res.unchanged
    assert "readmitted_rows_sha256" in read_record(sb_store, SYMBOL, D)["source_refs"]["minute"]
    _assert_cli_pass(shape_b_dir, "base_shape_b")

    # Finding 1: same official line_sha256 with official_available_at=09:45Z (> checked_at=09:00Z, < reconciled_at=10:00Z)
    # must fail closed on both Shape A and Shape B; equal time 09:00Z and different-hash revision at 09:45Z pass.
    for shape_name, src_dir in (("shape_a", base_dir), ("shape_b", shape_b_dir)):
        neg_avail = tmp_path / f"r16_neg_{shape_name}_same_off_after_checked"
        shutil.copytree(src_dir, neg_avail)
        srec = json.loads((neg_avail / sidecar_rel).read_text(encoding="utf-8"))
        srec["official_available_at"] = f"{D}T09:45:00Z"
        write(neg_avail / sidecar_rel, srec)
        _assert_cli_reject(neg_avail, f"{shape_name}_same_off_after_checked", "readmit_quarantine_binding_mismatch")

        pos_eq = tmp_path / f"r16_pos_{shape_name}_same_off_equal_checked"
        shutil.copytree(src_dir, pos_eq)
        eq_rec = json.loads((pos_eq / sidecar_rel).read_text(encoding="utf-8"))
        eq_rec["official_available_at"] = f"{D}T09:00:00Z"
        write(pos_eq / sidecar_rel, eq_rec)
        _assert_cli_pass(pos_eq, f"{shape_name}_same_off_equal_checked")

        pos_rev = tmp_path / f"r16_pos_{shape_name}_diff_hash_late_rev"
        shutil.copytree(src_dir, pos_rev)
        rev_rec = json.loads((pos_rev / sidecar_rel).read_text(encoding="utf-8"))
        rev_sha = _sha256(f"{SYMBOL}-{D}-late-official-revision")
        rev_rec["official_available_at"] = f"{D}T09:45:00Z"
        rev_rec["official_row_hash"] = rev_sha
        rev_rec["source_refs"]["official"]["line_sha256"] = rev_sha
        write(pos_rev / sidecar_rel, rev_rec)
        _assert_cli_pass(pos_rev, f"{shape_name}_diff_hash_late_rev")

    # Positive 1e: reconciliation_official_row_conflict is NOT subject to official_available_at <= checked_at.
    conflict_dir = tmp_path / "r16_pos_official_conflict_same_sha_late_avail"
    shutil.copytree(base_dir, conflict_dir)
    for folder in ("normalized/tw_price_1m", "normalized/tw_price_1m_reconciled", "normalized/tw_price_1m_quarantine", "raw/tw_price_1m"):
        p = conflict_dir / "store" / folder / D
        if p.exists():
            shutil.rmtree(p)
    cst = IntradayStore(conflict_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    t_cq = datetime.fromisoformat(f"{D}T09:00:00+00:00")
    t_cres = datetime.fromisoformat(f"{D}T10:00:00+00:00")
    bad_rows = bars(SYMBOL, D)
    bad_rows[-1]["close"] = 120.0
    cst.clock = lambda: t_cq
    cst.put_symbol_day(
        SYMBOL, D, [{**b, "fetched_at": f"{D}T08:00:00Z"} for b in bad_rows],
        raw_envelope=raw_kbar_envelope(SYMBOL, D, fetched=f"{D}T08:00:00Z", rows=bad_rows),
    )
    off_other = OfficialRow(
        base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low,
        probe.Decimal("118.0"), base_off.volume, datetime.fromisoformat(f"{D}T06:30:00+00:00"),
        {**base_off.ref, "line": 2, "line_sha256": _sha256(f"{SYMBOL}-{D}-conflict-other")},
    )
    cq_res = reconcile_symbol_day(cst, OfficialDaily([late_off, off_other], [D]), SYMBOL, D, CFG, clock=lambda: t_cq)
    assert cq_res.outcome == "official_row_conflict"
    cst.clock = lambda: t_cres
    good_rows = [{**b, "fetched_at": f"{D}T09:30:00+00:00"} for b in bars(SYMBOL, D)]
    creadmit = readmit_after_refetch(
        cst, OfficialDaily([late_off], [D]), SYMBOL, D, good_rows, CFG,
        raw_envelope=raw_kbar_envelope(SYMBOL, D, fetched=f"{D}T09:30:00+00:00"), clock=lambda: t_cres,
    )
    assert creadmit.outcome == "pass"
    _assert_cli_pass(conflict_dir, "official_row_conflict_same_sha_late_avail")

    # Finding 2: initial readmission must enforce q_stored_at <= reconciled_at <= resolved_at.
    pos_res_1015 = tmp_path / "r16_pos_initial_resolved_1015"
    shutil.copytree(base_dir, pos_res_1015)
    q_1015 = json.loads((pos_res_1015 / qrec_rel).read_text(encoding="utf-8"))
    q_1015["resolved_at"] = f"{D}T10:15:00Z"
    write(pos_res_1015 / qrec_rel, q_1015)
    s_1015 = json.loads((pos_res_1015 / sidecar_rel).read_text(encoding="utf-8"))
    s_1015["quarantine_resolved_at"] = f"{D}T10:15:00Z"
    write(pos_res_1015 / sidecar_rel, s_1015)
    _assert_cli_pass(pos_res_1015, "initial_resolved_1015_stored_0900")

    pos_stored_eq = tmp_path / "r16_pos_initial_stored_eq_reconciled"
    shutil.copytree(pos_res_1015, pos_stored_eq)
    m_eq = json.loads((pos_stored_eq / manifest_rel).read_text(encoding="utf-8"))
    m_eq["symbols"][SYMBOL]["stored_at"] = f"{D}T10:00:00Z"
    write(pos_stored_eq / manifest_rel, m_eq)
    _assert_cli_pass(pos_stored_eq, "initial_stored_eq_reconciled_1000")

    neg_stored_late = tmp_path / "r16_neg_initial_stored_1010_after_reconciled_1000"
    shutil.copytree(pos_res_1015, neg_stored_late)
    m_late = json.loads((neg_stored_late / manifest_rel).read_text(encoding="utf-8"))
    m_late["symbols"][SYMBOL]["stored_at"] = f"{D}T10:10:00Z"
    write(neg_stored_late / manifest_rel, m_late)
    _assert_cli_reject(neg_stored_late, "initial_stored_1010_after_reconciled_1000", "readmit_time_order")


# ------------------------------------------------------------------ Review Round 17 CLI Regressions
def _add_native_pcb_only_chain(
    root,
    chain_name,
    *,
    decision_id="dec-9",
    d_day="2026-11-05",
    t_day="2026-11-06",
    binding_id="bind-1",
    pcb_id="pcb-A",
    persona_id=None,
    symbol=SYMBOL,
    tenant_id="tenant-A",
):
    """Add a native PCB-only chain (no persona_id, no replacement) using real plan/settle/grade."""
    from acceptance.test_intraday_hosted import ART, DBAR, lineage
    from services.execution.lean_runtime import intraday_settlement as st

    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    d_rows = read_reconciled_rows(store, symbol, d_day)
    t_rows = read_reconciled_rows(store, symbol, t_day)
    d_sha = read_record(store, symbol, d_day)["source_refs"]["minute"]["shard_sha256"]
    last = d_rows[-1]
    plan = st.plan_next_session_decision(
        event_time=last["bar_end"],
        bar_availability_ts=last["bar_availability_ts"],
        decision_time=f"{d_day}T18:00:00+08:00",
        bar_frequency="1m",
        horizon_bars=5,
    )
    snap_id = "mss-" + "b" * 24
    dbar = {
        **DBAR(plan),
        "market_input_snapshot_id": snap_id,
        "market_input_ref": f"source-ingest://snapshots/{snap_id}",
        "market_input_lineage": lineage(symbol=symbol, day=d_day, sha=d_sha),
    }
    dbar["market_data"] = {**dbar["market_data"], "source_ref": dbar["market_input_ref"]}
    out = {
        "decision_id": decision_id,
        "symbol": symbol,
        "tenant_id": tenant_id,
        "timestamp": plan.decision_time,
        "direction": "LONG",
        "binding_id": binding_id,
        "source_worker": "paper-signal-producer",
        "environment": "paper",
        "action": "BUY",
        "strategy_id": "strategy-A",
        "metadata": {
            **ART,
            "is_real_order": False,
            "is_real_capital": False,
            "tenant_id": tenant_id,
            "persona_capital_binding_id": pcb_id,
            **({"persona_id": persona_id} if persona_id is not None else {}),
            "bar_availability_ts": plan.bar_availability_ts,
            "market_input_bar_frequency": "1m",
            "decision_time": plan.decision_time,
            "market_input_observed_at": plan.bar_availability_ts,
            "execution_target_bar_start": plan.execution_target_bar_start,
            **dbar,
        },
    }
    pending = st.pending_record(plan, decision_id=decision_id, symbol=symbol, direction="LONG")
    pending = {**pending, "binding_id": binding_id, "decision_out": out}
    settled = st.settle(pending, t_rows, now=f"{t_day}T18:00:00+08:00")
    graded = st.grade(settled, t_rows, now=f"{t_day}T18:00:00+08:00")
    decision_doc = {
        "decision_id": decision_id,
        "symbol": symbol,
        "tenant_id": tenant_id,
        "timestamp": plan.decision_time,
        "direction": "LONG",
        "binding_id": binding_id,
        "action": "BUY",
        "strategy_id": "strategy-A",
        "source_worker": "paper-signal-producer",
        "environment": "paper",
        "metadata": {
            "tenant_id": tenant_id,
            "persona_capital_binding_id": pcb_id,
            **({"persona_id": persona_id} if persona_id is not None else {}),
            "is_real_order": False,
            "is_real_capital": False,
            **ART,
            "market_input_bar_frequency": "1m",
            "decision_time": plan.decision_time,
            "market_input_observed_at": plan.bar_availability_ts,
            "bar_availability_ts": plan.bar_availability_ts,
            **dbar,
        },
    }
    cdir = root / "chains" / chain_name
    write(cdir / "decision.json", decision_doc)
    write(cdir / "pending.json", pending)
    write(cdir / "settlement.json", settled)
    write(cdir / "grade.json", graded)


def test_round17_check_live_multi_chain_persona_evidence_cli(tmp_path):
    import shutil
    from acceptance.test_intraday_hosted import build

    base_dir = tmp_path / "r17_live_base"
    build(base_dir)
    make_pcb_only(base_dir)
    rebind_native_lifecycle(base_dir, release_persona_top=None, release_persona_meta="persona-A")
    _add_native_pcb_only_chain(base_dir, "c2")

    def _run_with_obs(src_dir, tag, obs, *, want_code, want_live_reason=None):
        case_dir = tmp_path / f"r17_live_{tag}"
        shutil.copytree(src_dir, case_dir)
        edit(case_dir / "live_intraday.json", observation=obs)
        code, rep = _run_cli(case_dir)
        assert code == want_code, (tag, rep)
        assert rep["checks"]["chain:c1"]["status"] == "passed", (tag, rep["checks"].get("chain:c1"))
        assert rep["checks"]["chain:c2"]["status"] == "passed", (tag, rep["checks"].get("chain:c2"))
        if want_code == 0:
            assert rep["verdict"] == "passed", (tag, rep)
            assert rep["checks"]["live_intraday"]["status"] == "passed", (tag, rep["checks"]["live_intraday"])
        else:
            assert rep["verdict"] == "unproven", (tag, rep)
            assert rep["checks"]["live_intraday"]["reason"] == want_live_reason, (tag, rep["checks"]["live_intraday"])
        return rep

    # 1. Same binding_id/pcb across c1 (release persona-A) and c2 (PCB-only): must reject contradictory persona-B.
    _run_with_obs(
        base_dir, "same_pcb_persona_b_rejected",
        {**LIVE_OBS, "persona_capital_binding_id": "pcb-A", "persona_id": "persona-B"},
        want_code=1, want_live_reason="live_observation_not_traceable",
    )
    _run_with_obs(
        base_dir, "same_pcb_persona_b_only_rejected",
        {**LIVE_OBS, "persona_id": "persona-B"},
        want_code=1, want_live_reason="live_observation_not_traceable",
    )
    # Matching persona-A, PCB-only, and no optional persona fields must still pass.
    _run_with_obs(
        base_dir, "same_pcb_persona_a_passes",
        {**LIVE_OBS, "persona_capital_binding_id": "pcb-A", "persona_id": "persona-A"},
        want_code=0,
    )
    _run_with_obs(
        base_dir, "same_pcb_persona_a_only_passes",
        {**LIVE_OBS, "persona_id": "persona-A"},
        want_code=0,
    )
    _run_with_obs(
        base_dir, "same_pcb_only_passes",
        {**LIVE_OBS, "persona_capital_binding_id": "pcb-A"},
        want_code=0,
    )
    _run_with_obs(base_dir, "same_pcb_no_optional_passes", LIVE_OBS, want_code=0)

    # 2. Pure PCB-only control (neither c1 nor c2 proves any persona_id): pcb-A + persona-B still passes,
    # while uncorroborated persona-B without pcb is still rejected.
    pure_pcb_dir = tmp_path / "r17_live_pure_pcb"
    build(pure_pcb_dir)
    make_pcb_only(pure_pcb_dir)
    _add_native_pcb_only_chain(pure_pcb_dir, "c2")
    _run_with_obs(
        pure_pcb_dir, "pure_pcb_with_persona_b_passes",
        {**LIVE_OBS, "persona_capital_binding_id": "pcb-A", "persona_id": "persona-B"},
        want_code=0,
    )
    _run_with_obs(
        pure_pcb_dir, "pure_pcb_persona_b_uncorroborated_rejected",
        {**LIVE_OBS, "persona_id": "persona-B"},
        want_code=1, want_live_reason="live_observation_not_traceable",
    )

    # 3. Unrelated second chain (c2 on bind-9 / pcb-Z): bind-1/pcb-A keeps persona-A restriction, bind-9/pcb-Z stays independent.
    unrel_dir = tmp_path / "r17_live_unrelated"
    build(unrel_dir)
    make_pcb_only(unrel_dir)
    rebind_native_lifecycle(unrel_dir, release_persona_top=None, release_persona_meta="persona-A")
    _add_native_pcb_only_chain(unrel_dir, "c2", binding_id="bind-9", pcb_id="pcb-Z")
    _run_with_obs(
        unrel_dir, "unrelated_bind1_persona_b_rejected",
        {**LIVE_OBS, "binding_id": "bind-1", "persona_capital_binding_id": "pcb-A", "persona_id": "persona-B"},
        want_code=1, want_live_reason="live_observation_not_traceable",
    )
    _run_with_obs(
        unrel_dir, "unrelated_bind9_persona_b_passes",
        {**LIVE_OBS, "binding_id": "bind-9", "persona_capital_binding_id": "pcb-Z", "persona_id": "persona-B"},
        want_code=0,
    )

    # 4. Cross-binding same-PCB (c1 on bind-1/pcb-A with release persona-A; c2 on bind-2/pcb-A PCB-only):
    # pcb-A already proves persona-A, so bind-2/pcb-A cannot accept persona-B while bind-2/pcb-A/persona-A passes.
    cross_bind_dir = tmp_path / "r17_live_cross_binding_same_pcb"
    build(cross_bind_dir)
    make_pcb_only(cross_bind_dir)
    rebind_native_lifecycle(cross_bind_dir, release_persona_top=None, release_persona_meta="persona-A")
    _add_native_pcb_only_chain(cross_bind_dir, "c2", binding_id="bind-2", pcb_id="pcb-A")
    _run_with_obs(
        cross_bind_dir, "cross_bind_same_pcb_persona_b_rejected",
        {**LIVE_OBS, "binding_id": "bind-2", "persona_capital_binding_id": "pcb-A", "persona_id": "persona-B"},
        want_code=1, want_live_reason="live_observation_not_traceable",
    )
    _run_with_obs(
        cross_bind_dir, "cross_bind_same_pcb_persona_a_passes",
        {**LIVE_OBS, "binding_id": "bind-2", "persona_capital_binding_id": "pcb-A", "persona_id": "persona-A"},
        want_code=0,
    )


def test_round17_raw_envelope_normalization_stats_cli(tmp_path):
    import shutil
    from acceptance.test_intraday_hosted import build

    def _mutate_raw(case_dir, raw_rel, mutator):
        raw_path = case_dir / "store" / raw_rel
        with gzip.open(raw_path, "rt", encoding="utf-8") as fh:
            lines = [json.loads(line) for line in fh if line.strip()]
        env = dict(lines[0]["_envelope"])
        mutator(env)
        _write_raw_gz(raw_path, {**env, "raw_rows": lines[1:]})

    # Part A: Backfill conflict quarantine (2603/2026-11-12) via real _store_result + readmit_after_refetch.
    bf_dir = tmp_path / "r17_bf_base"
    build(bf_dir)
    _drop_base_sessions(bf_dir, days=("2026-10-13", "2026-10-14"))
    bf_day = "2026-11-12"
    bf_sym = "2603"
    bf_store = IntradayStore(bf_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    q_ts = datetime.fromisoformat(f"{bf_day}T09:00:00+00:00")
    rf_ts = f"{bf_day}T09:30:00+00:00"
    res_ts = datetime.fromisoformat(f"{bf_day}T10:00:00+00:00")
    _quarantine_via_backfill_conflict(bf_store, bf_sym, bf_day, fetched=f"{bf_day}T08:00:00Z", q_ts=q_ts)
    bf_store.clock = lambda: res_ts
    bf_off = official(bf_sym, bf_day)
    bf_good_rows = [{**b, "fetched_at": rf_ts} for b in bars(bf_sym, bf_day)]
    bf_refetch_env = raw_kbar_envelope(bf_sym, bf_day, fetched=rf_ts)
    bf_res = readmit_after_refetch(
        bf_store, OfficialDaily([bf_off], [bf_day]), bf_sym, bf_day,
        bf_good_rows, CFG, raw_envelope=bf_refetch_env, clock=lambda: res_ts,
    )
    assert bf_res.outcome == "pass", bf_res

    bf_qrec = json.loads((bf_dir / "store" / "normalized" / "tw_price_1m_quarantine" / bf_day / f"{bf_sym}.json").read_text())
    bf_in_rel = bf_qrec["incoming_raw_path"]
    bf_rf_rel = f"raw/tw_price_1m/{bf_day}/{bf_sym}.raw.refetch-{bf_refetch_env['response_content_hash'][:16]}.jsonl.gz"

    code, rep = _run_cli(bf_dir)
    assert code == 0 and rep["verdict"] == "passed", rep
    assert rep["checks"]["sessions"]["session_count"] == 20
    assert rep["checks"]["sessions"]["rejected_symbol_days"] == []

    # Optional stats omitted on incoming_raw_path still passes, and matching stats on refetch raw passes.
    bf_omit = tmp_path / "r17_bf_omit_stats"
    shutil.copytree(bf_dir, bf_omit)
    _mutate_raw(bf_omit, bf_in_rel, lambda e: [e.pop(k, None) for k in ("kept_bars", "dropped_malformed", "dropped_outside_session")])
    _mutate_raw(bf_omit, bf_rf_rel, lambda e: e.update(kept_bars=271, dropped_malformed=0, dropped_outside_session=0))
    code, rep = _run_cli(bf_omit)
    assert code == 0 and rep["verdict"] == "passed", rep
    assert rep["checks"]["sessions"]["session_count"] == 20
    assert rep["checks"]["sessions"]["rejected_symbol_days"] == []

    # Tampered kept_bars / dropped_malformed / dropped_outside_session / non-int types on incoming_raw_path must fail closed.
    for tag, patch in (
        ("kept_bars_0", {"kept_bars": 0}),
        ("dropped_malformed_272", {"dropped_malformed": 272}),
        ("dropped_outside_272", {"dropped_outside_session": 272}),
        ("kept_bars_none", {"kept_bars": None}),
        ("dropped_malformed_bool", {"dropped_malformed": False}),
    ):
        neg = tmp_path / f"r17_bf_neg_{tag}"
        shutil.copytree(bf_dir, neg)
        _mutate_raw(neg, bf_in_rel, lambda e, p=patch: e.update(p))
        code, rep = _run_cli(neg)
        assert code == 1 and rep["verdict"] == "unproven", (tag, rep)
        assert rep["checks"]["sessions"]["session_count"] == 19, (tag, rep["checks"]["sessions"])
        assert any(
            b["date"] == bf_day and b["symbol"] == bf_sym and b["reason"] == "raw_source_stats_mismatch"
            for b in rep["checks"]["sessions"]["rejected_symbol_days"]
        ), (tag, rep["checks"]["sessions"])

    # Sanity check: raw_row_count=0 continues to reject as raw_source_hash_mismatch.
    neg_rc = tmp_path / "r17_bf_neg_raw_row_count_0"
    shutil.copytree(bf_dir, neg_rc)
    _mutate_raw(neg_rc, bf_in_rel, lambda e: e.update(raw_row_count=0))
    code, rep = _run_cli(neg_rc)
    assert code == 1 and rep["verdict"] == "unproven", rep
    assert rep["checks"]["sessions"]["session_count"] == 19
    assert any(
        b["date"] == bf_day and b["symbol"] == bf_sym and b["reason"] == "raw_source_hash_mismatch"
        for b in rep["checks"]["sessions"]["rejected_symbol_days"]
    ), rep["checks"]["sessions"]

    # Part B: D-day (2330/2026-11-10) refetch raw + normal reconciled day (2330/2026-11-11) raw.
    d_dir = tmp_path / "r17_d_base"
    build(d_dir)
    _drop_base_sessions(d_dir, days=("2026-10-13",))
    _setup_readmitted_d_day(d_dir)
    d_rf_files = list((d_dir / "store" / "raw" / "tw_price_1m" / D).glob(f"{SYMBOL}.raw.refetch-*.jsonl.gz"))
    assert len(d_rf_files) == 1
    d_rf_rel = f"raw/tw_price_1m/{D}/{d_rf_files[0].name}"
    t_raw_rel = f"raw/tw_price_1m/{T}/{SYMBOL}.raw.jsonl.gz"

    code, rep = _run_cli(d_dir)
    assert code == 0 and rep["verdict"] == "passed" and rep["checks"]["sessions"]["session_count"] == 20, rep

    d_match = tmp_path / "r17_d_match_stats"
    shutil.copytree(d_dir, d_match)
    _mutate_raw(d_match, d_rf_rel, lambda e: e.update(kept_bars=271, dropped_malformed=0, dropped_outside_session=0))
    _mutate_raw(d_match, t_raw_rel, lambda e: e.update(kept_bars=271, dropped_malformed=0, dropped_outside_session=0))
    code, rep = _run_cli(d_match)
    assert code == 0 and rep["verdict"] == "passed" and rep["checks"]["sessions"]["session_count"] == 20, rep
    assert rep["checks"]["chain:c1"]["status"] == "passed"

    for tag, patch in (
        ("d_rf_kept_0", {"kept_bars": 0}),
        ("d_rf_malformed_271", {"dropped_malformed": 271}),
        ("d_rf_outside_1", {"dropped_outside_session": 1}),
        ("d_rf_malformed_bool", {"dropped_malformed": False}),
    ):
        neg = tmp_path / f"r17_d_neg_{tag}"
        shutil.copytree(d_dir, neg)
        _mutate_raw(neg, d_rf_rel, lambda e, p=patch: e.update(p))
        code, rep = _run_cli(neg)
        assert code == 1 and rep["verdict"] == "unproven", (tag, rep)
        assert rep["checks"]["sessions"]["session_count"] == 19, (tag, rep["checks"]["sessions"])
        assert rep["checks"]["chain:c1"]["reason"] == "raw_source_stats_mismatch", (tag, rep["checks"]["chain:c1"])
        assert any(
            b["date"] == D and b["symbol"] == SYMBOL and b["reason"] == "raw_source_stats_mismatch"
            for b in rep["checks"]["sessions"]["rejected_symbol_days"]
        ), (tag, rep["checks"]["sessions"])

    neg_t = tmp_path / "r17_t_neg_kept_0"
    shutil.copytree(d_dir, neg_t)
    _mutate_raw(neg_t, t_raw_rel, lambda e: e.update(kept_bars=0))
    code, rep = _run_cli(neg_t)
    assert code == 1 and rep["verdict"] == "unproven", rep
    assert rep["checks"]["sessions"]["session_count"] == 19
    assert rep["checks"]["chain:c1"]["reason"] == "raw_source_stats_mismatch"
    assert any(
        b["date"] == T and b["symbol"] == SYMBOL and b["reason"] == "raw_source_stats_mismatch"
        for b in rep["checks"]["sessions"]["rejected_symbol_days"]
    ), rep["checks"]["sessions"]


# ------------------------------------------------------------------ Review Round 18 CLI Regressions
def test_round18_check_live_binding_pcb_and_replacement_conflicts_cli(tmp_path):
    import shutil
    from acceptance.test_intraday_hosted import build

    def _run_with_obs(src_dir, tag, obs, *, want_code, want_live_reason=None, expected_chains=("c1", "c2")):
        case_dir = tmp_path / f"r18_live_{tag}"
        shutil.copytree(src_dir, case_dir)
        edit(case_dir / "live_intraday.json", observation=obs)
        code, rep = _run_cli(case_dir)
        assert code == want_code, (tag, rep)
        for cname in expected_chains:
            assert rep["checks"][f"chain:{cname}"]["status"] == "passed", (tag, cname, rep["checks"].get(f"chain:{cname}"))
        if want_code == 0:
            assert rep["verdict"] == "passed", (tag, rep)
            assert rep["checks"]["live_intraday"]["status"] == "passed", (tag, rep["checks"]["live_intraday"])
        else:
            assert rep["verdict"] == "unproven", (tag, rep)
            assert rep["checks"]["live_intraday"]["reason"] == want_live_reason, (tag, rep["checks"]["live_intraday"])
        return rep

    # 1. Same original binding PCB conflict:
    # c1 = tenant-A/bind-1/pcb-A -> bind-2/pcb-A/persona-A, c2 = tenant-A/bind-1/pcb-B (PCB-only).
    orig_conflict_dir = tmp_path / "r18_orig_pcb_conflict"
    build(orig_conflict_dir)
    make_pcb_only(orig_conflict_dir)
    rebind_native_lifecycle(orig_conflict_dir, release_persona_top=None, release_persona_meta="persona-A")
    _add_native_pcb_only_chain(orig_conflict_dir, "c2", binding_id="bind-1", pcb_id="pcb-B")
    for tag, obs in (
        ("orig_conflict_pcb_b_persona_a", {**LIVE_OBS, "persona_capital_binding_id": "pcb-B", "persona_id": "persona-A"}),
        ("orig_conflict_pcb_b_no_persona", {**LIVE_OBS, "persona_capital_binding_id": "pcb-B"}),
        ("orig_conflict_pcb_a_persona_a_no_mask", {**LIVE_OBS, "persona_capital_binding_id": "pcb-A", "persona_id": "persona-A"}),
        ("orig_conflict_no_optional", LIVE_OBS),
    ):
        _run_with_obs(orig_conflict_dir, tag, obs, want_code=1, want_live_reason="live_observation_not_traceable")

    # Adding unrelated c3 (bind-9/pcb-B) on the same fixture stays isolated and passes for bind-9.
    iso_dir = tmp_path / "r18_orig_pcb_conflict_isolated_bind9"
    shutil.copytree(orig_conflict_dir, iso_dir)
    _add_native_pcb_only_chain(iso_dir, "c3", decision_id="dec-10", binding_id="bind-9", pcb_id="pcb-B")
    _run_with_obs(
        iso_dir, "unrelated_bind9_isolated_passes",
        {**LIVE_OBS, "binding_id": "bind-9", "persona_capital_binding_id": "pcb-B", "persona_id": "persona-B"},
        want_code=0, expected_chains=("c1", "c2", "c3"),
    )

    # 2. Replacement binding PCB conflict:
    # c1 = bind-1/pcb-A -> bind-2/pcb-A/persona-A, c2 = bind-2/pcb-B (PCB-only).
    rep_pcb_dir = tmp_path / "r18_rep_pcb_conflict"
    build(rep_pcb_dir)
    make_pcb_only(rep_pcb_dir)
    rebind_native_lifecycle(rep_pcb_dir, release_persona_top=None, release_persona_meta="persona-A")
    _add_native_pcb_only_chain(rep_pcb_dir, "c2", binding_id="bind-2", pcb_id="pcb-B")
    for tag, obs in (
        ("rep_pcb_conflict_pcb_b_persona_b", {**LIVE_OBS, "binding_id": "bind-2", "persona_capital_binding_id": "pcb-B", "persona_id": "persona-B"}),
        ("rep_pcb_conflict_pcb_b_no_persona", {**LIVE_OBS, "binding_id": "bind-2", "persona_capital_binding_id": "pcb-B"}),
        ("rep_pcb_conflict_pcb_a_persona_a", {**LIVE_OBS, "binding_id": "bind-2", "persona_capital_binding_id": "pcb-A", "persona_id": "persona-A"}),
        ("rep_pcb_conflict_no_optional", {**LIVE_OBS, "binding_id": "bind-2"}),
    ):
        _run_with_obs(rep_pcb_dir, tag, obs, want_code=1, want_live_reason="live_observation_not_traceable")

    # 3. Replacement binding persona conflict:
    # c1 = bind-1/pcb-A -> bind-2/pcb-A/persona-A, c2 = bind-2/pcb-A with persona-B.
    rep_persona_dir = tmp_path / "r18_rep_persona_conflict"
    build(rep_persona_dir)
    make_pcb_only(rep_persona_dir)
    rebind_native_lifecycle(rep_persona_dir, release_persona_top=None, release_persona_meta="persona-A")
    _add_native_pcb_only_chain(rep_persona_dir, "c2", binding_id="bind-2", pcb_id="pcb-A", persona_id="persona-B")
    for tag, obs in (
        ("rep_persona_conflict_b", {**LIVE_OBS, "binding_id": "bind-2", "persona_capital_binding_id": "pcb-A", "persona_id": "persona-B"}),
        ("rep_persona_conflict_a", {**LIVE_OBS, "binding_id": "bind-2", "persona_capital_binding_id": "pcb-A", "persona_id": "persona-A"}),
        ("rep_persona_conflict_no_optional", {**LIVE_OBS, "binding_id": "bind-2"}),
    ):
        _run_with_obs(rep_persona_dir, tag, obs, want_code=1, want_live_reason="live_observation_not_traceable")

    # 4. Positive controls & same-chain symbol traceability:
    # 4a. Consistent replacement chain c2 (bind-2/pcb-A, PCB-only, symbol=2330) passes for bind-2/pcb-A/persona-A,
    # rejects wrong symbol (2317), and c1-only without a bind-2 chain rejects bind-2 observation.
    pos_rep_dir = tmp_path / "r18_pos_rep_consistent"
    build(pos_rep_dir)
    make_pcb_only(pos_rep_dir)
    rebind_native_lifecycle(pos_rep_dir, release_persona_top=None, release_persona_meta="persona-A")
    _add_native_pcb_only_chain(pos_rep_dir, "c2", binding_id="bind-2", pcb_id="pcb-A")
    _run_with_obs(
        pos_rep_dir, "pos_bind2_pcb_a_persona_a",
        {**LIVE_OBS, "binding_id": "bind-2", "persona_capital_binding_id": "pcb-A", "persona_id": "persona-A"},
        want_code=0,
    )
    _run_with_obs(
        pos_rep_dir, "neg_bind2_other_symbol_2317",
        {**LIVE_OBS, "binding_id": "bind-2", "symbol": "2317", "persona_capital_binding_id": "pcb-A", "persona_id": "persona-A"},
        want_code=1, want_live_reason="live_observation_not_traceable",
    )

    c1_only_dir = tmp_path / "r18_c1_only_no_bind2_chain"
    build(c1_only_dir)
    make_pcb_only(c1_only_dir)
    rebind_native_lifecycle(c1_only_dir, release_persona_top=None, release_persona_meta="persona-A")
    _run_with_obs(
        c1_only_dir, "neg_c1_only_bind2_untraceable",
        {**LIVE_OBS, "binding_id": "bind-2", "persona_capital_binding_id": "pcb-A", "persona_id": "persona-A"},
        want_code=1, want_live_reason="live_observation_not_traceable", expected_chains=("c1",),
    )

    # 4b. Independent bind-9/pcb-B/persona-B passes alongside c1 (bind-1/pcb-A -> bind-2/pcb-A/persona-A),
    # and bind-1/pcb-A/persona-A also passes.
    indep_dir = tmp_path / "r18_pos_independent_bind9"
    build(indep_dir)
    make_pcb_only(indep_dir)
    rebind_native_lifecycle(indep_dir, release_persona_top=None, release_persona_meta="persona-A")
    _add_native_pcb_only_chain(indep_dir, "c2", binding_id="bind-9", pcb_id="pcb-B")
    _run_with_obs(
        indep_dir, "pos_independent_bind9_pcb_b_persona_b",
        {**LIVE_OBS, "binding_id": "bind-9", "persona_capital_binding_id": "pcb-B", "persona_id": "persona-B"},
        want_code=0,
    )
    _run_with_obs(
        indep_dir, "pos_independent_bind1_pcb_a_persona_a",
        {**LIVE_OBS, "binding_id": "bind-1", "persona_capital_binding_id": "pcb-A", "persona_id": "persona-A"},
        want_code=0,
    )


# ------------------------------------------------------------------ Review Round 19 CLI Regressions
def test_round19_decision_out_pcb_chain_identity_and_conflicts_cli(tmp_path):
    import shutil
    from acceptance.test_intraday_hosted import build

    def _edit_chain_file(root, chain_name, filename, fn):
        path = root / "chains" / chain_name / filename
        value = json.loads(path.read_text())
        fn(value)
        write(path, value)

    def _run_with_obs(src_dir, tag, obs, *, want_code, want_live_reason=None, expected_chains=("c1", "c2")):
        case_dir = tmp_path / f"r19_{tag}"
        shutil.copytree(src_dir, case_dir)
        edit(case_dir / "live_intraday.json", observation=obs)
        code, rep = _run_cli(case_dir)
        assert code == want_code, (tag, rep)
        assert rep["checks"]["sessions"]["status"] == "passed", (tag, rep["checks"]["sessions"])
        assert rep["checks"]["sessions"]["session_count"] >= 20, (tag, rep["checks"]["sessions"])
        for cname in expected_chains:
            assert rep["checks"][f"chain:{cname}"]["status"] == "passed", (tag, cname, rep["checks"].get(f"chain:{cname}"))
        if want_code == 0:
            assert rep["verdict"] == "passed", (tag, rep)
            assert rep["checks"]["live_intraday"]["status"] == "passed", (tag, rep["checks"]["live_intraday"])
        else:
            assert rep["verdict"] == "unproven", (tag, rep)
            assert rep["checks"]["live_intraday"]["reason"] == want_live_reason, (tag, rep["checks"]["live_intraday"])
        return rep

    # 1. Codex Case 1: full c1 replacement (bind-1 -> bind-2/pcb-A/persona-A),
    # c2 on bind-2/pcb-B/persona-A with ONLY c2/decision.json metadata.persona_capital_binding_id removed.
    case1_dir = tmp_path / "r19_case1_base"
    build(case1_dir)
    _drop_base_sessions(case1_dir, days=("2026-10-13",))
    rebind_native_lifecycle(case1_dir, release_persona_top=None, release_persona_meta="persona-A")
    _add_native_pcb_only_chain(case1_dir, "c2", binding_id="bind-2", pcb_id="pcb-B", persona_id="persona-A")
    _edit_chain_file(case1_dir, "c2", "decision.json", lambda v: v["metadata"].pop("persona_capital_binding_id"))
    for tag, obs in (
        ("c1_full_c2_decout_pcb_b_obs_a", {**LIVE_OBS, "binding_id": "bind-2", "persona_capital_binding_id": "pcb-A", "persona_id": "persona-A"}),
        ("c1_full_c2_decout_pcb_b_obs_b", {**LIVE_OBS, "binding_id": "bind-2", "persona_capital_binding_id": "pcb-B", "persona_id": "persona-A"}),
        ("c1_full_c2_decout_pcb_b_obs_min", {**LIVE_OBS, "binding_id": "bind-2"}),
    ):
        rep = _run_with_obs(case1_dir, tag, obs, want_code=1, want_live_reason="live_observation_not_traceable")
        assert rep["checks"]["chain:c2"]["persona_capital_binding_id"] == "pcb-B", (tag, rep["checks"]["chain:c2"])

    # 2. Codex Case 2: c1 PCB-only + replacement (bind-1 -> bind-2/pcb-A/persona-A), c2 on bind-2/persona-A.
    obs_bind2_a = {**LIVE_OBS, "binding_id": "bind-2", "persona_capital_binding_id": "pcb-A", "persona_id": "persona-A"}
    case2_pcb_b_dir = tmp_path / "r19_case2_pcb_b_all"
    build(case2_pcb_b_dir)
    _drop_base_sessions(case2_pcb_b_dir, days=("2026-10-13",))
    make_pcb_only(case2_pcb_b_dir)
    rebind_native_lifecycle(case2_pcb_b_dir, release_persona_top=None, release_persona_meta="persona-A")
    _add_native_pcb_only_chain(case2_pcb_b_dir, "c2", binding_id="bind-2", pcb_id="pcb-B", persona_id="persona-A")
    _run_with_obs(case2_pcb_b_dir, "c1_pcbonly_c2_all_pcb_b", obs_bind2_a, want_code=1, want_live_reason="live_observation_not_traceable")

    case2_pcb_b_decout_dir = tmp_path / "r19_case2_pcb_b_decout_only"
    shutil.copytree(case2_pcb_b_dir, case2_pcb_b_decout_dir)
    _edit_chain_file(case2_pcb_b_decout_dir, "c2", "decision.json", lambda v: v["metadata"].pop("persona_capital_binding_id"))
    rep = _run_with_obs(case2_pcb_b_decout_dir, "c1_pcbonly_c2_decout_pcb_b", obs_bind2_a, want_code=1, want_live_reason="live_observation_not_traceable")
    assert rep["checks"]["chain:c2"]["persona_capital_binding_id"] == "pcb-B", rep["checks"]["chain:c2"]

    case2_pcb_a_dir = tmp_path / "r19_case2_pcb_a_all"
    build(case2_pcb_a_dir)
    _drop_base_sessions(case2_pcb_a_dir, days=("2026-10-13",))
    make_pcb_only(case2_pcb_a_dir)
    rebind_native_lifecycle(case2_pcb_a_dir, release_persona_top=None, release_persona_meta="persona-A")
    _add_native_pcb_only_chain(case2_pcb_a_dir, "c2", binding_id="bind-2", pcb_id="pcb-A", persona_id="persona-A")
    _run_with_obs(case2_pcb_a_dir, "c1_pcbonly_c2_all_pcb_a", obs_bind2_a, want_code=0)

    case2_pcb_a_decout_dir = tmp_path / "r19_case2_pcb_a_decout_only"
    shutil.copytree(case2_pcb_a_dir, case2_pcb_a_decout_dir)
    _edit_chain_file(case2_pcb_a_decout_dir, "c2", "decision.json", lambda v: v["metadata"].pop("persona_capital_binding_id"))
    rep = _run_with_obs(case2_pcb_a_decout_dir, "c1_pcbonly_c2_decout_pcb_a", obs_bind2_a, want_code=0)
    assert rep["checks"]["chain:c2"]["persona_capital_binding_id"] == "pcb-A", rep["checks"]["chain:c2"]
    _run_with_obs(
        case2_pcb_a_decout_dir, "c1_pcbonly_c2_decout_pcb_a_wrong_symbol",
        {**obs_bind2_a, "symbol": "2317"},
        want_code=1, want_live_reason="live_observation_not_traceable",
    )

    # 3. Replacement per-layer PCB requirement stays enforced even when decision_out and release_binding carry pcb-A.
    rep_req_dir = tmp_path / "r19_replacement_missing_decision_pcb"
    build(rep_req_dir)
    _drop_base_sessions(rep_req_dir, days=("2026-10-13",))
    rebind_native_lifecycle(rep_req_dir, release_persona_top=None, release_persona_meta="persona-A")
    _edit_chain_file(rep_req_dir, "c1", "decision.json", lambda v: v["metadata"].pop("persona_capital_binding_id"))
    code, rep = _run_cli(rep_req_dir)
    assert code == 1 and rep["verdict"] == "unproven", rep
    assert rep["checks"]["chain:c1"]["status"] == "unproven", rep["checks"]["chain:c1"]
    assert rep["checks"]["chain:c1"]["reason"] == "missing_native_fields", rep["checks"]["chain:c1"]
    assert "c1/decision.json:metadata.persona_capital_binding_id" in rep["missing"], rep["missing"]

    # 4. Intra-chain same_identity checks downstream records against decision_out PCB when decision omits PCB.
    grade_bad_dir = tmp_path / "r19_same_identity_grade_conflict"
    shutil.copytree(case2_pcb_a_decout_dir, grade_bad_dir)
    _edit_chain_file(grade_bad_dir, "c2", "grade.json", lambda v: v.update(persona_capital_binding_id="pcb-C"))
    edit(grade_bad_dir / "live_intraday.json", observation=obs_bind2_a)
    code, rep = _run_cli(grade_bad_dir)
    assert code == 1 and rep["verdict"] == "unproven", rep
    assert rep["checks"]["chain:c2"]["status"] == "unproven", rep["checks"]["chain:c2"]
    assert rep["checks"]["chain:c2"]["reason"] == "identity_conflict", rep["checks"]["chain:c2"]

    grade_ok_dir = tmp_path / "r19_same_identity_grade_match"
    shutil.copytree(case2_pcb_a_decout_dir, grade_ok_dir)
    _edit_chain_file(grade_ok_dir, "c2", "grade.json", lambda v: v.update(persona_capital_binding_id="pcb-A"))
    _run_with_obs(grade_ok_dir, "c2_grade_matches_decout_pcb", obs_bind2_a, want_code=0)

    # 5. Same-original-binding conflict when c2/decision.json omits PCB while decision_out carries pcb-B.
    orig_dir = tmp_path / "r19_orig_bind1_decout_pcb_b"
    build(orig_dir)
    _drop_base_sessions(orig_dir, days=("2026-10-13",))
    _add_native_pcb_only_chain(orig_dir, "c2", binding_id="bind-1", pcb_id="pcb-B", persona_id="persona-A")
    _edit_chain_file(orig_dir, "c2", "decision.json", lambda v: v["metadata"].pop("persona_capital_binding_id"))
    rep = _run_with_obs(
        orig_dir, "orig_bind1_c2_decout_pcb_b",
        {**LIVE_OBS, "binding_id": "bind-1", "persona_capital_binding_id": "pcb-A", "persona_id": "persona-A"},
        want_code=1, want_live_reason="live_observation_not_traceable",
    )
    assert rep["checks"]["chain:c2"]["persona_capital_binding_id"] == "pcb-B", rep["checks"]["chain:c2"]


# ------------------------------------------------------------------ Review Round 20 CLI Regressions
def test_round20_readmitted_recovery_timestamp_strictness_cli(tmp_path):
    import shutil
    from acceptance.test_intraday_hosted import build
    from services.source_ingestion.intraday_store import _gz_bytes

    day, sym = "2026-11-13", "2603"

    def _build_readmitted_base(target_dir, *, refetch_time="2026-11-13T10:00:00Z", resolve_time="2026-11-13T10:00:00Z"):
        build(target_dir)
        _drop_base_sessions(target_dir)
        store = IntradayStore(target_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
        return add_readmitted_day(
            store, sym, day,
            quarantine_time=f"{day}T09:00:00+00:00",
            refetch_time=refetch_time,
            resolve_time=resolve_time,
        )

    def _rewrite_readmitted_rows(case_dir, mutate_fn):
        rpath = case_dir / "store" / "normalized" / "tw_price_1m_reconciled" / day / f"{sym}.readmitted.jsonl.gz"
        with gzip.open(rpath, "rt", encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
        mutate_fn(rows)
        payload = _gz_bytes(_canonical(r) for r in rows)
        rpath.write_bytes(payload)
        new_sha = _sha256(payload)
        spath = case_dir / "store" / "normalized" / "tw_price_1m_reconciled" / day / f"{sym}.json"
        srec = json.loads(spath.read_text(encoding="utf-8"))
        srec["shard_sha256"] = new_sha
        srec["source_refs"]["readmitted_rows_sha256"] = new_sha
        write(spath, srec)

    def _rewrite_refetch_raw_envelope(case_dir, mutate_fn):
        raw_files = sorted((case_dir / "store" / "raw" / "tw_price_1m" / day).glob(f"{sym}.raw.refetch-*.jsonl.gz"))
        assert len(raw_files) == 1, raw_files
        rpath = raw_files[0]
        with gzip.open(rpath, "rt", encoding="utf-8") as fh:
            lines = [json.loads(line) for line in fh if line.strip()]
        mutate_fn(lines[0]["_envelope"])
        rpath.write_bytes(_gz_bytes(_canonical(obj) for obj in lines))

    def _edit_json(path, mutate_fn):
        obj = json.loads(path.read_text(encoding="utf-8"))
        mutate_fn(obj)
        write(path, obj)

    def _assert_rejected_cli(case_dir, tag):
        code, rep = _run_cli(case_dir)
        assert code == 1 and rep["verdict"] == "unproven", (tag, rep)
        sessions = rep["checks"]["sessions"]
        assert sessions["session_count"] == 19, (tag, sessions)
        assert any(
            r.get("date") == day and r.get("symbol") == sym and r.get("reason") == "invalid_or_missing_time"
            for r in sessions["rejected_symbol_days"]
        ), (tag, sessions["rejected_symbol_days"])

    def _assert_passed_cli(case_dir, tag):
        code, rep = _run_cli(case_dir)
        assert code == 0 and rep["verdict"] == "passed", (tag, rep)
        sessions = rep["checks"]["sessions"]
        assert sessions["session_count"] == 20, (tag, sessions)
        assert sessions["rejected_symbol_days"] == [], (tag, sessions["rejected_symbol_days"])

    # Baseline passed with 20 sessions.
    base_dir = tmp_path / "r20_base"
    _build_readmitted_base(base_dir)
    _assert_passed_cli(base_dir, "baseline")

    # Confirm native readmit_after_refetch rejects +00:60 and sub-microsecond .0000001Z.
    for bad_tag, bad_stamp in (
        ("native_00_60", f"{day}T11:00:00+00:60"),
        ("native_sub_us", f"{day}T10:00:00.0000001Z"),
    ):
        nat_store = IntradayStore(tmp_path / f"r20_{bad_tag}" / "store",
                                  usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
        q_ts = datetime.fromisoformat(f"{day}T09:00:00+00:00")
        res_ts = datetime.fromisoformat(f"{day}T10:00:00+00:00")
        bad_rows = bars(sym, day)
        bad_rows[-1]["close"] = 120.0
        nat_store.clock = lambda: q_ts
        nat_store.put_symbol_day(
            sym, day, [{**b, "fetched_at": f"{day}T08:00:00Z"} for b in bad_rows],
            raw_envelope=raw_kbar_envelope(sym, day, fetched=f"{day}T08:00:00Z", rows=bad_rows),
        )
        off = OfficialDaily([official(sym, day)], [day])
        assert reconcile_symbol_day(nat_store, off, sym, day, CFG, clock=lambda: q_ts).outcome == "fail"
        refetch_rows = [{**b, "fetched_at": f"{day}T10:00:00Z"} for b in bars(sym, day)]
        refetch_rows[135]["fetched_at"] = bad_stamp
        nat_res = readmit_after_refetch(nat_store, off, sym, day, refetch_rows, CFG, clock=lambda: res_ts)
        assert (nat_res.outcome, nat_res.reason) == ("fail", "refetch_not_after_quarantine"), (bad_tag, nat_res)

    # Negative 1 & 2: .readmitted.jsonl.gz rows[135].fetched_at with synced SHA.
    for tag, bad_stamp in (
        ("readmitted_row_00_60", f"{day}T11:00:00+00:60"),
        ("readmitted_row_sub_us", f"{day}T10:00:00.0000001Z"),
    ):
        case_dir = tmp_path / f"r20_{tag}"
        shutil.copytree(base_dir, case_dir)
        _rewrite_readmitted_rows(case_dir, lambda rows, s=bad_stamp: rows[135].update(fetched_at=s))
        _assert_rejected_cli(case_dir, tag)

    # Negative 3: raw.refetch _envelope.fetched_at.
    for tag, bad_stamp in (
        ("refetch_env_00_60", f"{day}T11:00:00+00:60"),
        ("refetch_env_sub_us", f"{day}T10:00:00.0000001Z"),
    ):
        case_dir = tmp_path / f"r20_{tag}"
        shutil.copytree(base_dir, case_dir)
        _rewrite_refetch_raw_envelope(case_dir, lambda env, s=bad_stamp: env.update(fetched_at=s))
        _assert_rejected_cli(case_dir, tag)

    # Negative 4: sidecar.fetched_at.
    for tag, bad_stamp in (
        ("sidecar_fetched_00_60", f"{day}T11:00:00+00:60"),
        ("sidecar_fetched_sub_us", f"{day}T10:00:00.0000001Z"),
    ):
        case_dir = tmp_path / f"r20_{tag}"
        shutil.copytree(base_dir, case_dir)
        _edit_json(case_dir / "store" / "normalized" / "tw_price_1m_reconciled" / day / f"{sym}.json",
                   lambda srec, s=bad_stamp: srec.update(fetched_at=s))
        _assert_rejected_cli(case_dir, tag)

    # Negative 5: synced qrec.quarantined_at & sidecar.quarantine_quarantined_at.
    for tag, bad_stamp in (
        ("qrec_quarantined_00_60", f"{day}T10:00:00+00:60"),
        ("qrec_quarantined_sub_us", f"{day}T09:00:00.0000001Z"),
    ):
        case_dir = tmp_path / f"r20_{tag}"
        shutil.copytree(base_dir, case_dir)
        _edit_json(case_dir / "store" / "normalized" / "tw_price_1m_quarantine" / day / f"{sym}.json",
                   lambda qrec, s=bad_stamp: qrec.update(quarantined_at=s))
        _edit_json(case_dir / "store" / "normalized" / "tw_price_1m_reconciled" / day / f"{sym}.json",
                   lambda srec, s=bad_stamp: srec.update(quarantine_quarantined_at=s))
        _assert_rejected_cli(case_dir, tag)

    # Negative 6: synced qrec.resolved_at & sidecar.quarantine_resolved_at.
    for tag, bad_stamp in (
        ("qrec_resolved_00_60", f"{day}T11:00:00+00:60"),
        ("qrec_resolved_sub_us", f"{day}T10:00:00.0000001Z"),
    ):
        case_dir = tmp_path / f"r20_{tag}"
        shutil.copytree(base_dir, case_dir)
        _edit_json(case_dir / "store" / "normalized" / "tw_price_1m_quarantine" / day / f"{sym}.json",
                   lambda qrec, s=bad_stamp: qrec.update(resolved_at=s))
        _edit_json(case_dir / "store" / "normalized" / "tw_price_1m_reconciled" / day / f"{sym}.json",
                   lambda srec, s=bad_stamp: srec.update(quarantine_resolved_at=s))
        _assert_rejected_cli(case_dir, tag)

    # Negative 7: additional recovery stamps (reconciled_at, bar_availability_ts, stored_at, detail.checked_at).
    for tag, rel_path, mutator in (
        (
            "sidecar_reconciled_00_60",
            f"store/normalized/tw_price_1m_reconciled/{day}/{sym}.json",
            lambda obj: obj.update(reconciled_at=f"{day}T11:00:00+00:60"),
        ),
        (
            "sidecar_avail_sub_us",
            f"store/normalized/tw_price_1m_reconciled/{day}/{sym}.json",
            lambda obj: obj.update(bar_availability_ts=f"{day}T10:00:00.0000001Z"),
        ),
        (
            "manifest_stored_00_60",
            f"store/normalized/tw_price_1m/{day}/manifest.json",
            lambda obj: obj["symbols"][sym].update(stored_at=f"{day}T10:00:00+00:60"),
        ),
        (
            "qrec_checked_00_60",
            f"store/normalized/tw_price_1m_quarantine/{day}/{sym}.json",
            lambda obj: obj["detail"].update(checked_at=f"{day}T10:00:00+00:60"),
        ),
    ):
        case_dir = tmp_path / f"r20_{tag}"
        shutil.copytree(base_dir, case_dir)
        _edit_json(case_dir / rel_path, mutator)
        _assert_rejected_cli(case_dir, tag)

    # Positive 1: equivalent +08:00 timezone offset on .readmitted.jsonl.gz rows[135].fetched_at with synced SHA.
    pos_row_tz = tmp_path / "r20_pos_row_tz"
    shutil.copytree(base_dir, pos_row_tz)
    _rewrite_readmitted_rows(pos_row_tz, lambda rows: rows[135].update(fetched_at=f"{day}T18:00:00+08:00"))
    _assert_passed_cli(pos_row_tz, "pos_row_tz")

    # Positive 2: full native add_readmitted_day with 18:00:00+08:00.
    pos_native_tz = tmp_path / "r20_pos_native_tz"
    _build_readmitted_base(pos_native_tz, refetch_time=f"{day}T18:00:00+08:00", resolve_time=f"{day}T10:00:00Z")
    _assert_passed_cli(pos_native_tz, "pos_native_tz")

    # Positive 3: equivalent +08:00 timezone offsets across qrec, sidecar, and raw.refetch envelope.
    pos_all_tz = tmp_path / "r20_pos_all_tz"
    shutil.copytree(base_dir, pos_all_tz)
    _edit_json(pos_all_tz / "store" / "normalized" / "tw_price_1m_quarantine" / day / f"{sym}.json",
               lambda qrec: qrec.update(quarantined_at=f"{day}T17:00:00+08:00", resolved_at=f"{day}T18:00:00+08:00"))
    _edit_json(pos_all_tz / "store" / "normalized" / "tw_price_1m_reconciled" / day / f"{sym}.json",
               lambda srec: srec.update(
                   fetched_at=f"{day}T18:00:00+08:00",
                   quarantine_quarantined_at=f"{day}T17:00:00+08:00",
                   quarantine_resolved_at=f"{day}T18:00:00+08:00",
               ))
    _rewrite_refetch_raw_envelope(pos_all_tz, lambda env: env.update(fetched_at=f"{day}T18:00:00+08:00"))
    _assert_passed_cli(pos_all_tz, "pos_all_tz")

    # Positive 4: legal microsecond precision via native add_readmitted_day.
    pos_microsecond = tmp_path / "r20_pos_microsecond"
    _build_readmitted_base(pos_microsecond, refetch_time=f"{day}T09:30:00.000001Z", resolve_time=f"{day}T10:00:00Z")
    _assert_passed_cli(pos_microsecond, "pos_microsecond")


# ------------------------------------------------------------------ Review Round 21 CLI Regressions
def test_round21_readmitted_and_quarantine_provider_published_at_consistency_cli(tmp_path):
    import shutil
    from acceptance.test_intraday_hosted import build
    from services.source_ingestion.intraday_store import _gz_bytes

    day = T  # 2026-11-11 (D+1 target session for chain:c1)
    sym = SYMBOL  # 2330
    adapter = FinMindTaiwanKBarAdapter()

    def _raw_rows_from(bar_rows):
        return [
            {
                "stock_id": sym,
                "date": day,
                "minute": b["bar_start"][11:19],
                "open": b["open"],
                "high": b["high"],
                "low": b["low"],
                "close": b["close"],
                "volume": b["volume"],
            }
            for b in bar_rows
        ]

    def _make_norm_and_env(bar_rows, *, fetched_at, published_at=None, quota_meta=None):
        raw_rows = _raw_rows_from(bar_rows)
        norm = adapter.normalize_kbar_payload(
            raw_rows,
            symbol=sym,
            session_date=day,
            fetched_at=fetched_at,
            provider_published_at=published_at,
        )
        rows = [dict(r.metadata["normalized_row"]) for r in norm.records]
        env = {
            "dataset": "TaiwanStockKBar",
            "symbol": sym,
            "session_date": day,
            "fetched_at": fetched_at,
            "response_content_hash": norm.response_content_hash,
            "raw_row_count": norm.raw_row_count,
            "kept_bars": norm.kept_bars,
            "dropped_outside_session": norm.dropped_outside_session,
            "dropped_malformed": norm.dropped_malformed,
            "raw_rows": raw_rows,
        }
        if published_at is not None:
            env["provider_published_at"] = published_at
        if quota_meta is not None:
            env["quota_meta"] = quota_meta
        return rows, env

    def _build_d1_readmitted(
        target_dir,
        *,
        orig_pub=f"{day}T07:55:00Z",
        orig_fetch=f"{day}T08:00:00Z",
        refetch_pub=f"{day}T08:20:00Z",
        refetch_fetch=f"{day}T08:30:00Z",
        q_time=f"{day}T08:15:00+00:00",
        res_time=f"{day}T09:00:00+00:00",
        split_orig=False,
    ):
        build(target_dir)
        _drop_base_sessions(target_dir, days=(T, "2026-10-13"))
        q_ts = datetime.fromisoformat(q_time)
        res_ts = datetime.fromisoformat(res_time)
        store = IntradayStore(target_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=lambda: q_ts)
        off = OfficialDaily([official(sym, day)], [day])

        bad_bars = bars(sym, day)
        bad_bars[-1]["close"] = 120.0
        if split_orig:
            part1_rows, part1_env = _make_norm_and_env(bad_bars[:200], fetched_at=orig_fetch, published_at=orig_pub)
            part2_rows, part2_env = _make_norm_and_env(
                bad_bars[200:],
                fetched_at=f"{day}T08:10:00Z",
                published_at=f"{day}T08:05:00Z",
            )
            assert store.put_symbol_day(sym, day, part1_rows, raw_envelope=part1_env).status == "written"
            assert store.put_symbol_day(sym, day, part2_rows, raw_envelope=part2_env).status == "added"
        else:
            orig_rows, orig_env = _make_norm_and_env(bad_bars, fetched_at=orig_fetch, published_at=orig_pub)
            assert store.put_symbol_day(sym, day, orig_rows, raw_envelope=orig_env).status == "written"

        q_res = reconcile_symbol_day(store, off, sym, day, CFG, clock=lambda: q_ts)
        assert q_res.outcome == "fail", q_res

        store.clock = lambda: res_ts
        rf_rows, rf_env = _make_norm_and_env(bars(sym, day), fetched_at=refetch_fetch, published_at=refetch_pub)
        r_res = readmit_after_refetch(store, off, sym, day, rf_rows, CFG, raw_envelope=rf_env, clock=lambda: res_ts)
        assert r_res.outcome == "pass", r_res

    def _rewrite_gz_envelope(rpath, mutate_fn):
        with gzip.open(rpath, "rt", encoding="utf-8") as fh:
            lines = [json.loads(line) for line in fh if line.strip()]
        mutate_fn(lines[0]["_envelope"])
        rpath.write_bytes(_gz_bytes(_canonical(obj) for obj in lines))

    def _rewrite_readmitted_rows(case_dir, mutate_fn):
        rpath = case_dir / "store" / "normalized" / "tw_price_1m_reconciled" / day / f"{sym}.readmitted.jsonl.gz"
        with gzip.open(rpath, "rt", encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
        mutate_fn(rows)
        payload = _gz_bytes(_canonical(r) for r in rows)
        rpath.write_bytes(payload)
        new_sha = _sha256(payload)
        spath = case_dir / "store" / "normalized" / "tw_price_1m_reconciled" / day / f"{sym}.json"
        srec = json.loads(spath.read_text(encoding="utf-8"))
        srec["shard_sha256"] = new_sha
        srec["source_refs"]["readmitted_rows_sha256"] = new_sha
        write(spath, srec)

    def _rewrite_quarantined_shard(case_dir, mutate_fn):
        spath = case_dir / "store" / "normalized" / "tw_price_1m" / day / f"{sym}.jsonl.gz"
        with gzip.open(spath, "rt", encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
        mutate_fn(rows)
        payload = _gz_bytes(_canonical(r) for r in rows)
        spath.write_bytes(payload)
        new_sha = _sha256(payload)
        mpath = case_dir / "store" / "normalized" / "tw_price_1m" / day / "manifest.json"
        manifest = json.loads(mpath.read_text(encoding="utf-8"))
        manifest["symbols"][sym]["shard_sha256"] = new_sha
        write(mpath, manifest)
        qpath = case_dir / "store" / "normalized" / "tw_price_1m_quarantine" / day / f"{sym}.json"
        qrec = json.loads(qpath.read_text(encoding="utf-8"))
        qrec["detail"]["source_refs"]["minute"]["shard_sha256"] = new_sha
        write(qpath, qrec)

    def _assert_passed_cli(case_dir, tag):
        code, rep = _run_cli(case_dir)
        assert code == 0 and rep["verdict"] == "passed", (tag, rep)
        sessions = rep["checks"]["sessions"]
        assert sessions["session_count"] == 20, (tag, sessions)
        assert sessions["rejected_symbol_days"] == [], (tag, sessions["rejected_symbol_days"])
        c1 = rep["checks"]["chain:c1"]
        assert c1["status"] == "passed", (tag, c1)

    def _assert_rejected_cli(case_dir, tag, want_reason):
        code, rep = _run_cli(case_dir)
        assert code == 1 and rep["verdict"] == "unproven", (tag, rep)
        sessions = rep["checks"]["sessions"]
        assert sessions["session_count"] == 19, (tag, sessions)
        assert any(
            r.get("date") == day and r.get("symbol") == sym and r.get("reason") == want_reason
            for r in sessions["rejected_symbol_days"]
        ), (tag, sessions["rejected_symbol_days"])
        c1 = rep["checks"]["chain:c1"]
        assert c1["status"] == "unproven" and c1["reason"] == want_reason, (tag, c1)

    # Baseline passed: D+1 2330/2026-11-11 readmitted with matching raw and row provider_published_at.
    base_dir = tmp_path / "r21_base"
    _build_d1_readmitted(base_dir)
    _assert_passed_cli(base_dir, "baseline")

    # Negative 1: mutate ONLY raw.refetch _envelope.provider_published_at to 08:25Z (all other files untouched).
    neg_refetch = tmp_path / "r21_neg_refetch_pub"
    shutil.copytree(base_dir, neg_refetch)
    refetch_files = sorted((neg_refetch / "store" / "raw" / "tw_price_1m" / day).glob(f"{sym}.raw.refetch-*.jsonl.gz"))
    assert len(refetch_files) == 1, refetch_files
    _rewrite_gz_envelope(refetch_files[0], lambda env: env.update(provider_published_at=f"{day}T08:25:00Z"))
    _assert_rejected_cli(neg_refetch, "neg_refetch_pub", "row_published_at_not_from_source")

    # Negative 2: mutate ONLY original raw _envelope.provider_published_at to 07:58Z (all other files untouched).
    neg_orig = tmp_path / "r21_neg_orig_pub"
    shutil.copytree(base_dir, neg_orig)
    orig_raw = neg_orig / "store" / "raw" / "tw_price_1m" / day / f"{sym}.raw.jsonl.gz"
    _rewrite_gz_envelope(orig_raw, lambda env: env.update(provider_published_at=f"{day}T07:58:00Z"))
    _assert_rejected_cli(neg_orig, "neg_orig_pub", "row_published_at_not_from_source")

    # Negative 3: quota_meta.provider_published_at contradicts _envelope.provider_published_at on raw.refetch.
    neg_quota = tmp_path / "r21_neg_quota_pub"
    shutil.copytree(base_dir, neg_quota)
    refetch_files_q = sorted((neg_quota / "store" / "raw" / "tw_price_1m" / day).glob(f"{sym}.raw.refetch-*.jsonl.gz"))
    assert len(refetch_files_q) == 1, refetch_files_q
    _rewrite_gz_envelope(
        refetch_files_q[0],
        lambda env: env.update(quota_meta={"fetched_at": f"{day}T08:30:00Z", "provider_published_at": f"{day}T08:25:00Z"}),
    )
    _assert_rejected_cli(neg_quota, "neg_quota_pub", "raw_source_published_at_mismatch")

    # Positive 3 & Negative 4: multi-response original (main + raw.add) per-response provider_published_at attribution.
    split_base = tmp_path / "r21_split_base"
    _build_d1_readmitted(split_base, split_orig=True)
    _assert_passed_cli(split_base, "split_base")

    neg_add = tmp_path / "r21_neg_add_pub"
    shutil.copytree(split_base, neg_add)
    add_files = sorted((neg_add / "store" / "raw" / "tw_price_1m" / day).glob(f"{sym}.raw.add-*.jsonl.gz"))
    assert len(add_files) == 1, add_files
    _rewrite_gz_envelope(add_files[0], lambda env: env.update(provider_published_at=f"{day}T08:08:00Z"))
    _assert_rejected_cli(neg_add, "neg_add_pub", "row_published_at_not_from_source")

    neg_cross_shard = tmp_path / "r21_neg_cross_shard"
    shutil.copytree(split_base, neg_cross_shard)
    _rewrite_quarantined_shard(neg_cross_shard, lambda rows: rows[200].update(provider_published_at=f"{day}T07:55:00Z"))
    _assert_rejected_cli(neg_cross_shard, "neg_cross_shard", "row_published_at_not_from_source")

    # Positive 1: equivalent timezone offsets (08:20Z == 16:20+08:00, 07:55Z == 15:55+08:00).
    pos_tz_env = tmp_path / "r21_pos_tz_env"
    shutil.copytree(base_dir, pos_tz_env)
    refetch_files_tz = sorted((pos_tz_env / "store" / "raw" / "tw_price_1m" / day).glob(f"{sym}.raw.refetch-*.jsonl.gz"))
    assert len(refetch_files_tz) == 1, refetch_files_tz
    _rewrite_gz_envelope(refetch_files_tz[0], lambda env: env.update(provider_published_at=f"{day}T16:20:00+08:00"))
    _rewrite_gz_envelope(
        pos_tz_env / "store" / "raw" / "tw_price_1m" / day / f"{sym}.raw.jsonl.gz",
        lambda env: env.update(provider_published_at=f"{day}T15:55:00+08:00"),
    )
    _assert_passed_cli(pos_tz_env, "pos_tz_env")

    pos_tz_row = tmp_path / "r21_pos_tz_row"
    shutil.copytree(base_dir, pos_tz_row)
    _rewrite_readmitted_rows(pos_tz_row, lambda rows: rows[0].update(provider_published_at=f"{day}T16:20:00+08:00"))
    _assert_passed_cli(pos_tz_row, "pos_tz_row")

    # Positive 2: optional provider_published_at omitted (both sides, envelope-only omitted, and row-only omitted).
    pos_none_both = tmp_path / "r21_pos_none_both"
    _build_d1_readmitted(pos_none_both, orig_pub=None, refetch_pub=None)
    _assert_passed_cli(pos_none_both, "pos_none_both")

    pos_none_env = tmp_path / "r21_pos_none_env"
    shutil.copytree(base_dir, pos_none_env)
    refetch_files_ne = sorted((pos_none_env / "store" / "raw" / "tw_price_1m" / day).glob(f"{sym}.raw.refetch-*.jsonl.gz"))
    assert len(refetch_files_ne) == 1, refetch_files_ne
    _rewrite_gz_envelope(refetch_files_ne[0], lambda env: env.pop("provider_published_at", None))
    _assert_passed_cli(pos_none_env, "pos_none_env")

    pos_none_rows = tmp_path / "r21_pos_none_rows"
    shutil.copytree(pos_none_both, pos_none_rows)
    refetch_files_nr = sorted((pos_none_rows / "store" / "raw" / "tw_price_1m" / day).glob(f"{sym}.raw.refetch-*.jsonl.gz"))
    assert len(refetch_files_nr) == 1, refetch_files_nr
    _rewrite_gz_envelope(
        refetch_files_nr[0],
        lambda env: env.update(quota_meta={"fetched_at": f"{day}T08:30:00Z", "provider_published_at": f"{day}T08:20:00Z"}),
    )
    _assert_passed_cli(pos_none_rows, "pos_none_rows")


# ------------------------------------------------------------------ Review Round 22 CLI Regressions
def test_round22_quarantine_shard_and_incoming_row_stamps_and_dataset_cli(tmp_path):
    import shutil
    from acceptance.test_intraday_hosted import build
    from services.source_ingestion.intraday_store import _gz_bytes

    sym = "2603"

    def _mutate_q_shard_no_rehash(case_dir, day, mutate_fn):
        spath = case_dir / "store" / "normalized" / "tw_price_1m" / day / f"{sym}.jsonl.gz"
        with gzip.open(spath, "rt", encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
        mutate_fn(rows)
        spath.write_bytes(_gz_bytes(_canonical(r) for r in rows))

    def _mutate_qrec_incoming(case_dir, day, mutate_fn):
        qpath = case_dir / "store" / "normalized" / "tw_price_1m_quarantine" / day / f"{sym}.json"
        qrec = json.loads(qpath.read_text(encoding="utf-8"))
        mutate_fn(qrec)
        write(qpath, qrec)

    def _assert_passed_20(case_dir, day, tag):
        code, rep = _run_cli(case_dir)
        assert code == 0 and rep["verdict"] == "passed", (tag, rep)
        sessions = rep["checks"]["sessions"]
        assert sessions["session_count"] == 20, (tag, sessions)
        assert day in sessions["sessions"], (tag, sessions["sessions"])
        assert sessions["rejected_symbol_days"] == [], (tag, sessions["rejected_symbol_days"])
        assert {"date": day, "symbol": sym, "resolution": "refetch_reconciled_pass"} in sessions["readmitted"], (
            tag, sessions["readmitted"]
        )

    def _assert_rejected_19(case_dir, day, want_reason, tag):
        code, rep = _run_cli(case_dir)
        assert code == 1 and rep["verdict"] == "unproven", (tag, rep)
        sessions = rep["checks"]["sessions"]
        assert sessions["session_count"] == 19, (tag, sessions)
        assert day not in sessions["sessions"], (tag, sessions["sessions"])
        assert not any(r.get("date") == day and r.get("symbol") == sym for r in sessions["readmitted"]), (
            tag, sessions["readmitted"]
        )
        assert any(
            r.get("date") == day and r.get("symbol") == sym and r.get("reason") == want_reason
            for r in sessions["rejected_symbol_days"]
        ), (tag, sessions["rejected_symbol_days"])

    # Fixture 1: _setup_2603_readmitted (omitted reconciled_at, bar_availability_ts, dataset)
    day_2603 = "2026-11-13"
    base_setup = tmp_path / "r22_setup_base"
    build(base_setup)
    _drop_base_sessions(base_setup)
    _setup_2603_readmitted(base_setup, day=day_2603, sym=sym)
    _assert_passed_20(base_setup, day_2603, "setup_baseline")

    pos_setup_ds = tmp_path / "r22_setup_pos_dataset_1m"
    shutil.copytree(base_setup, pos_setup_ds)
    _mutate_q_shard_no_rehash(pos_setup_ds, day_2603, lambda rows: rows[0].update(dataset="tw_price_1m"))
    _assert_passed_20(pos_setup_ds, day_2603, "setup_pos_dataset_1m")

    for tag, mut, want_reason in [
        ("setup_neg_reconciled_2099", lambda r: r[0].update(reconciled_at="2099-01-01T00:00:00Z"), "readmit_quarantine_binding_mismatch"),
        ("setup_neg_avail_2099", lambda r: r[0].update(bar_availability_ts="2099-01-01T00:00:00Z"), "readmit_quarantine_binding_mismatch"),
        ("setup_neg_reconciled_sess", lambda r: r[0].update(reconciled_at=f"{day_2603}T09:00:00Z"), "readmit_quarantine_binding_mismatch"),
        ("setup_neg_avail_sess", lambda r: r[0].update(bar_availability_ts=f"{day_2603}T09:00:00Z"), "readmit_quarantine_binding_mismatch"),
        ("setup_neg_dataset_daily", lambda r: r[0].update(dataset="tw_price_daily"), "not_minute_data"),
        ("setup_neg_dataset_none", lambda r: r[0].update(dataset=None), "not_minute_data"),
        ("setup_neg_dataset_empty", lambda r: r[0].update(dataset=""), "not_minute_data"),
    ]:
        case_dir = tmp_path / f"r22_{tag}"
        shutil.copytree(base_setup, case_dir)
        _mutate_q_shard_no_rehash(case_dir, day_2603, mut)
        _assert_rejected_19(case_dir, day_2603, want_reason, tag)

    # Fixture 2: Native FinMindTaiwanKBarAdapter.normalize_kbar_payload -> no_official_row -> readmit_after_refetch
    base_native = tmp_path / "r22_native_base"
    build(base_native)
    _drop_base_sessions(base_native)
    adapter = FinMindTaiwanKBarAdapter()

    def _raw_rows_from(bar_rows):
        return [
            {
                "stock_id": sym,
                "date": day_2603,
                "minute": b["bar_start"][11:19],
                "open": b["open"],
                "high": b["high"],
                "low": b["low"],
                "close": b["close"],
                "volume": b["volume"],
            }
            for b in bar_rows
        ]

    def _norm_and_env(bar_rows, fetched_at):
        raw_rows = _raw_rows_from(bar_rows)
        norm = adapter.normalize_kbar_payload(raw_rows, symbol=sym, session_date=day_2603, fetched_at=fetched_at)
        rows = [dict(r.metadata["normalized_row"]) for r in norm.records]
        env = {
            "dataset": "TaiwanStockKBar",
            "symbol": sym,
            "session_date": day_2603,
            "fetched_at": fetched_at,
            "response_content_hash": norm.response_content_hash,
            "raw_row_count": norm.raw_row_count,
            "kept_bars": norm.kept_bars,
            "dropped_outside_session": norm.dropped_outside_session,
            "dropped_malformed": norm.dropped_malformed,
            "raw_rows": raw_rows,
        }
        return rows, env

    q_ts = datetime.fromisoformat(f"{day_2603}T09:00:00+00:00")
    res_ts = datetime.fromisoformat(f"{day_2603}T10:00:00+00:00")
    n_store = IntradayStore(base_native / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=lambda: q_ts)
    init_rows, init_env = _norm_and_env(bars(sym, day_2603), f"{day_2603}T08:00:00Z")
    assert n_store.put_symbol_day(sym, day_2603, init_rows, raw_envelope=init_env).status == "written"
    assert reconcile_symbol_day(n_store, OfficialDaily([], [day_2603]), sym, day_2603, CFG, clock=lambda: q_ts).outcome == "no_official_row"

    base_off = official(sym, day_2603)
    rev_off = OfficialRow(
        base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low, base_off.close,
        base_off.volume, base_off.available_at,
        {**base_off.ref, "line_sha256": _sha256(f"{sym}-{day_2603}-r22-native-revised")},
    )
    n_store.clock = lambda: res_ts
    rf_rows, rf_env = _norm_and_env(bars(sym, day_2603), f"{day_2603}T09:30:00Z")
    assert readmit_after_refetch(
        n_store, OfficialDaily([rev_off], [day_2603]), sym, day_2603, rf_rows, CFG, raw_envelope=rf_env, clock=lambda: res_ts
    ).outcome == "pass"

    with gzip.open(n_store.shard_path(sym, day_2603), "rt", encoding="utf-8") as fh:
        native_r0 = json.loads(fh.readline())
    assert "reconciled_at" in native_r0 and native_r0["reconciled_at"] is None
    assert "bar_availability_ts" in native_r0 and native_r0["bar_availability_ts"] is None
    assert "dataset" not in native_r0

    _assert_passed_20(base_native, day_2603, "native_baseline_null_stamps")

    for tag, mut, want_reason in [
        ("native_neg_reconciled_2099", lambda r: r[0].update(reconciled_at="2099-01-01T00:00:00Z"), "readmit_quarantine_binding_mismatch"),
        ("native_neg_avail_2099", lambda r: r[0].update(bar_availability_ts="2099-01-01T00:00:00Z"), "readmit_quarantine_binding_mismatch"),
        ("native_neg_dataset_daily", lambda r: r[0].update(dataset="tw_price_daily"), "not_minute_data"),
    ]:
        case_dir = tmp_path / f"r22_{tag}"
        shutil.copytree(base_native, case_dir)
        _mutate_q_shard_no_rehash(case_dir, day_2603, mut)
        _assert_rejected_19(case_dir, day_2603, want_reason, tag)

    # Fixture 3: _quarantine_via_backfill_conflict -> readmit_after_refetch incoming_rows dataset and null stamps
    day_bf = "2026-11-12"
    base_bf = tmp_path / "r22_backfill_base"
    build(base_bf)
    _drop_base_sessions(base_bf)
    bf_q_ts = datetime.fromisoformat(f"{day_bf}T09:00:00+00:00")
    bf_rf_ts = f"{day_bf}T09:30:00+00:00"
    bf_res_ts = datetime.fromisoformat(f"{day_bf}T10:00:00+00:00")
    bf_store = IntradayStore(base_bf / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=lambda: bf_q_ts)
    _quarantine_via_backfill_conflict(bf_store, sym, day_bf, fetched=f"{day_bf}T08:00:00Z", q_ts=bf_q_ts)
    bf_off = official(sym, day_bf)
    bf_rev_off = OfficialRow(
        bf_off.symbol, bf_off.date, bf_off.open, bf_off.high, bf_off.low, bf_off.close,
        bf_off.volume, bf_off.available_at,
        {**bf_off.ref, "line_sha256": _sha256(f"{sym}-{day_bf}-r22-bf-revised")},
    )
    bf_store.clock = lambda: bf_res_ts
    assert readmit_after_refetch(
        bf_store,
        OfficialDaily([bf_rev_off], [day_bf]),
        sym,
        day_bf,
        [{**b, "fetched_at": bf_rf_ts} for b in bars(sym, day_bf)],
        CFG,
        raw_envelope=raw_kbar_envelope(sym, day_bf, fetched=bf_rf_ts),
        clock=lambda: bf_res_ts,
    ).outcome == "pass"
    _assert_passed_20(base_bf, day_bf, "bf_baseline")

    pos_bf_ds = tmp_path / "r22_bf_pos_dataset_1m"
    shutil.copytree(base_bf, pos_bf_ds)
    _mutate_qrec_incoming(pos_bf_ds, day_bf, lambda q: q["incoming_rows"][0].update(dataset="tw_price_1m"))
    _assert_passed_20(pos_bf_ds, day_bf, "bf_pos_dataset_1m")

    for tag, mut, want_reason in [
        ("bf_neg_dataset_daily", lambda q: q["incoming_rows"][0].update(dataset="tw_price_daily"), "not_minute_data"),
        ("bf_neg_dataset_none", lambda q: q["incoming_rows"][0].update(dataset=None), "not_minute_data"),
        ("bf_neg_dataset_empty", lambda q: q["incoming_rows"][0].update(dataset=""), "not_minute_data"),
        ("bf_neg_reconciled_2099", lambda q: q["incoming_rows"][0].update(reconciled_at="2099-01-01T00:00:00Z"), "readmit_quarantine_binding_mismatch"),
        ("bf_neg_avail_2099", lambda q: q["incoming_rows"][0].update(bar_availability_ts="2099-01-01T00:00:00Z"), "readmit_quarantine_binding_mismatch"),
    ]:
        case_dir = tmp_path / f"r22_{tag}"
        shutil.copytree(base_bf, case_dir)
        _mutate_qrec_incoming(case_dir, day_bf, mut)
        _assert_rejected_19(case_dir, day_bf, want_reason, tag)


# ------------------------------------------------------------------ Review Round 23 CLI Regressions
class _DailyBarsOfficialFixture:
    """Test-only daily_bars snapshot helper that runs native DailyBarsStore/DailyBarsReader
    when pyarrow is installed, and constructs the exact same OfficialDaily/OfficialRow shape
    (via DailyBarsStore.day_digest + OfficialDaily._load_components) when pyarrow is absent
    (e.g. Branch CI Gate Test sweep shards where pyarrow is not in root requirements.txt).
    """

    def __init__(self, snap_dir, *, use_pyarrow=None):
        self.snap_dir = probe.Path(snap_dir)
        if use_pyarrow is None:
            try:
                use_pyarrow = importlib.util.find_spec("pyarrow") is not None
            except ImportError:
                use_pyarrow = False
        self.use_pyarrow = bool(use_pyarrow)
        self._days = {}

    def write_day(self, trade_date, rows, *, ingest_run_id):
        if self.use_pyarrow:
            from services.source_ingestion.daily_bars_store import DailyBarsStore

            return DailyBarsStore(self.snap_dir).write_day(
                trade_date, rows, ingest_run_id=ingest_run_id
            )
        merged = self._days.setdefault(trade_date, {})
        for row in rows:
            key = (row["market"], row["symbol"], row["trade_date"])
            old = merged.get(key)
            if old is None or old["content_hash"] != row["content_hash"]:
                merged[key] = dict(row)
        return True

    def load_official(self, day, symbols):
        if self.use_pyarrow:
            return OfficialDaily.from_snapshot(
                self.snap_dir, session_date=day, symbols=symbols, reader="daily_bars"
            )
        from decimal import Decimal
        from services.source_ingestion.daily_bars_store import DailyBarsStore
        from services.source_ingestion.intraday_reconcile import (
            PRICE_FIELDS,
            _OfficialSelection,
            _bare,
            _dec,
            _parse_ts,
            _sha256,
            _collect_market_claims,
        )
        from services.source_ingestion.security_listing import bare_symbol

        wanted = frozenset(_bare(s) for s in symbols)
        day_rows = [
            self._days.get(day, {})[k]
            for k in sorted(self._days.get(day, {}))
        ]
        digest = DailyBarsStore.day_digest(day_rows)
        out_rows = []
        for bar in day_rows:
            if _bare(bar["symbol"]) not in wanted:
                continue
            vals = [_dec(bar.get(k)) for k in (*PRICE_FIELDS, "volume")]
            if any(v is None for v in vals):
                continue
            vals = [v.quantize(Decimal(1)) if v == v.to_integral_value() else v for v in vals]
            ident = f"{bar['market']}|{bar['symbol']}|{day}|{bar.get('content_hash')}"
            claims = _collect_market_claims(symbols=(bar["symbol"],), markets=(bar.get("market"),))
            out_rows.append(
                OfficialRow(
                    bare_symbol(bar["symbol"]).upper(),
                    day,
                    *vals,
                    _parse_ts(day),
                    {
                        "reader": "daily_bars",
                        "path": f"daily_bars/_manifest/date={day}.json",
                        "line": None,
                        "line_sha256": _sha256(ident),
                        "content_digest": digest,
                        "source_id": None,
                    },
                    claims[0] if len(claims) == 1 else None,
                    market_claims=claims,
                )
            )
        selection = _OfficialSelection(frozenset([day]), wanted)
        components = OfficialDaily._load_components(self.snap_dir, selection)
        return OfficialDaily(out_rows, [day] if day_rows else [], components)


def test_round23_official_source_ref_daily_bars_and_run_files_cli(tmp_path):
    import shutil
    from acceptance.test_intraday_hosted import build
    from services.source_ingestion.daily_bars_store import _row_hash

    sym = "2603"
    day_other = "2026-11-10"
    day = "2026-11-13"
    vol = float(271 * 100 * 1000)

    def _db_row(trade_date, *, bar_symbol=f"{sym}.TWSE", close=104.0, high=110.0, run_id="r23-run"):
        avail = datetime.fromisoformat(f"{trade_date}T14:30:00+08:00").astimezone(timezone.utc)
        row = {
            "market": "TW",
            "symbol": bar_symbol,
            "trade_date": trade_date,
            "open": 100.0,
            "high": high,
            "low": 95.0,
            "close": close,
            "volume": vol,
            "adjusted": False,
            "source_id": "collector-tw-twse-price-history",
            "ingest_run_id": run_id,
            "lineage_ref": run_id,
            "traded_value": 2_818_400_000.0,
            "available_time": avail,
            "trading_status": "traded",
        }
        row["content_hash"] = _row_hash(row)
        return row

    def _assert_passed_20(case_dir, tag):
        code, rep = _run_cli(case_dir)
        assert code == 0 and rep["verdict"] == "passed", (tag, rep)
        sessions = rep["checks"]["sessions"]
        assert sessions["session_count"] == 20, (tag, sessions)
        assert day in sessions["sessions"], (tag, sessions["sessions"])
        assert sessions["rejected_symbol_days"] == [], (tag, sessions["rejected_symbol_days"])
        assert {"date": day, "symbol": sym, "resolution": "refetch_reconciled_pass"} in sessions["readmitted"], (
            tag, sessions["readmitted"]
        )

    def _assert_rejected_19(case_dir, want_reason, tag):
        code, rep = _run_cli(case_dir)
        assert code == 1 and rep["verdict"] == "unproven", (tag, rep)
        sessions = rep["checks"]["sessions"]
        assert sessions["session_count"] == 19, (tag, sessions)
        assert day not in sessions["sessions"], (tag, sessions["sessions"])
        assert not any(r.get("date") == day and r.get("symbol") == sym for r in sessions["readmitted"]), (
            tag, sessions["readmitted"]
        )
        assert any(
            r.get("date") == day and r.get("symbol") == sym and r.get("reason") == want_reason
            for r in sessions["rejected_symbol_days"]
        ), (tag, sessions["rejected_symbol_days"])

    def _mutate_sidecar(case_dir, fn, target_day=day):
        spath = case_dir / RECDIR / target_day / f"{sym}.json"
        rec = json.loads(spath.read_text(encoding="utf-8"))
        fn(rec)
        write(spath, rec)

    def _mutate_qrec(case_dir, fn):
        qpath = case_dir / "store" / "normalized" / "tw_price_1m_quarantine" / day / f"{sym}.json"
        qrec = json.loads(qpath.read_text(encoding="utf-8"))
        fn(qrec)
        write(qpath, qrec)

    # 1. Build daily_bars snapshot with 2026-11-10 and 2026-11-13 (same OHLCV on final readmission)
    snap_db = tmp_path / "r23_snap_daily_bars"
    db_store = _DailyBarsOfficialFixture(snap_db)
    db_store.write_day(day_other, [_db_row(day_other, close=104.0, run_id="r23-1110")], ingest_run_id="r23-1110")
    db_store.write_day(day, [_db_row(day, close=120.0, run_id="r23-1113-bad")], ingest_run_id="r23-1113-bad")
    off_other_ref = dict(
        db_store.load_official(day_other, [sym])
        .rows_for(sym, day_other)[0]
        .ref
    )
    assert off_other_ref["reader"] == "daily_bars"
    assert off_other_ref["path"] == f"daily_bars/_manifest/date={day_other}.json"

    # Positive 1: daily_bars initial readmission (Shape A)
    base_db_a = tmp_path / "r23_db_shape_a"
    build(base_db_a)
    _drop_base_sessions(base_db_a)
    q_ts = datetime.fromisoformat(f"{day}T09:00:00+00:00")
    rf_ts = f"{day}T09:30:00+00:00"
    res_ts = datetime.fromisoformat(f"{day}T10:00:00+00:00")
    re2_ts = datetime.fromisoformat(f"{day}T10:30:00+00:00")

    store_a = IntradayStore(base_db_a / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=lambda: q_ts)
    # Initial 2026-11-13 fetch -> quarantine (daily_bars close=120.0) -> clean daily_bars -> readmit_after_refetch
    store_a.clock = lambda: q_ts
    store_a.put_symbol_day(
        sym,
        day,
        [{**b, "fetched_at": f"{day}T08:00:00Z"} for b in bars(sym, day)],
        raw_envelope=raw_kbar_envelope(sym, day, fetched=f"{day}T08:00:00Z"),
    )
    assert reconcile_symbol_day(
        store_a,
        db_store.load_official(day, [sym]),
        sym,
        day,
        CFG,
        clock=lambda: q_ts,
    ).outcome == "fail"

    db_store.write_day(day, [_db_row(day, close=104.0, run_id="r23-1113-ok")], ingest_run_id="r23-1113-ok")
    store_a.clock = lambda: res_ts
    assert readmit_after_refetch(
        store_a,
        db_store.load_official(day, [sym]),
        sym,
        day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG,
        raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts),
        clock=lambda: res_ts,
    ).outcome == "pass"
    _assert_passed_20(base_db_a, "pos_db_shape_a")

    # Positive 2: daily_bars same-day revision -> reconcile_symbol_day (Shape B)
    base_db_b = tmp_path / "r23_db_shape_b"
    shutil.copytree(base_db_a, base_db_b)
    db_store.write_day(day, [_db_row(day, close=104.2, run_id="r23-1113-rev")], ingest_run_id="r23-1113-rev")
    store_b = IntradayStore(base_db_b / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=lambda: re2_ts)
    assert reconcile_symbol_day(
        store_b,
        db_store.load_official(day, [sym]),
        sym,
        day,
        CFG,
        clock=lambda: re2_ts,
    ).outcome == "pass"
    _assert_passed_20(base_db_b, "pos_db_shape_b")

    # Negative checks on both Shape A and Shape B daily_bars fixtures
    for shape_name, base_dir in (("shape_a", base_db_a), ("shape_b", base_db_b)):
        # 1) Mutate ONLY sidecar source_refs.official.path -> date=2026-11-10.json
        neg_sc_path = tmp_path / f"r23_{shape_name}_neg_sc_path_1110"
        shutil.copytree(base_dir, neg_sc_path)
        _mutate_sidecar(neg_sc_path, lambda r: r["source_refs"]["official"].update(path=off_other_ref["path"]))
        _assert_rejected_19(neg_sc_path, "official_source_ref_invalid", f"{shape_name}_neg_sc_path_1110")

        # 2) Mutate ONLY quarantine detail.source_refs.official.path -> date=2026-11-10.json
        neg_q_path = tmp_path / f"r23_{shape_name}_neg_q_path_1110"
        shutil.copytree(base_dir, neg_q_path)
        _mutate_qrec(neg_q_path, lambda q: q["detail"]["source_refs"]["official"].update(path=off_other_ref["path"]))
        _assert_rejected_19(neg_q_path, "readmit_quarantine_binding_mismatch", f"{shape_name}_neg_q_path_1110")

        # 3) Swap ENTIRE sidecar source_refs.official to 2026-11-10 ref and sync official_row_hash
        neg_sc_swap = tmp_path / f"r23_{shape_name}_neg_sc_swap_1110"
        shutil.copytree(base_dir, neg_sc_swap)
        _mutate_sidecar(
            neg_sc_swap,
            lambda r: (
                r["source_refs"].__setitem__("official", dict(off_other_ref)),
                r.__setitem__("official_row_hash", off_other_ref["line_sha256"]),
            ),
        )
        _assert_rejected_19(neg_sc_swap, "official_source_ref_invalid", f"{shape_name}_neg_sc_swap_1110")

        # 4) Swap ENTIRE quarantine detail.source_refs.official to 2026-11-10 ref
        neg_q_swap = tmp_path / f"r23_{shape_name}_neg_q_swap_1110"
        shutil.copytree(base_dir, neg_q_swap)
        _mutate_qrec(neg_q_swap, lambda q: q["detail"]["source_refs"].__setitem__("official", dict(off_other_ref)))
        _assert_rejected_19(neg_q_swap, "readmit_quarantine_binding_mismatch", f"{shape_name}_neg_q_swap_1110")

    # 5) Sidecar path -> future date=2099-12-31.json
    neg_sc_2099 = tmp_path / "r23_neg_sc_2099"
    shutil.copytree(base_db_a, neg_sc_2099)
    _mutate_sidecar(neg_sc_2099, lambda r: r["source_refs"]["official"].update(path="daily_bars/_manifest/date=2099-12-31.json"))
    _assert_rejected_19(neg_sc_2099, "official_source_ref_invalid", "neg_sc_2099")

    # 6) Delete / empty / all-zero content_digest on sidecar and quarantine detail
    for tag, mut, want_reason in [
        ("sc_del_digest", lambda r: r["source_refs"]["official"].pop("content_digest"), "missing_native_source_refs"),
        ("sc_empty_digest", lambda r: r["source_refs"]["official"].update(content_digest=""), "missing_native_source_refs"),
        ("sc_zero_digest", lambda r: r["source_refs"]["official"].update(content_digest="0" * 64), "official_source_ref_invalid"),
        ("sc_del_reader", lambda r: r["source_refs"]["official"].pop("reader"), "official_source_ref_invalid"),
        ("sc_bad_reader", lambda r: r["source_refs"]["official"].update(reader="run_files"), "official_source_ref_invalid"),
        ("sc_nonnull_line", lambda r: r["source_refs"]["official"].update(line=1), "official_source_ref_invalid"),
        ("sc_nonnull_sid", lambda r: r["source_refs"]["official"].update(source_id="src-1"), "official_source_ref_invalid"),
        ("sc_bad_avail", lambda r: r.update(official_available_at=f"{day_other}T06:30:00Z"), "official_source_ref_invalid"),
    ]:
        case_dir = tmp_path / f"r23_{tag}"
        shutil.copytree(base_db_a, case_dir)
        _mutate_sidecar(case_dir, mut)
        _assert_rejected_19(case_dir, want_reason, tag)

    for tag, mut in [
        ("q_del_digest", lambda q: q["detail"]["source_refs"]["official"].pop("content_digest")),
        ("q_zero_digest", lambda q: q["detail"]["source_refs"]["official"].update(content_digest="0" * 64)),
        ("q_nonnull_line", lambda q: q["detail"]["source_refs"]["official"].update(line=1)),
        ("q_early_checked_at", lambda q: q["detail"].update(checked_at=f"{day}T06:00:00Z")),
    ]:
        case_dir = tmp_path / f"r23_{tag}"
        shutil.copytree(base_db_a, case_dir)
        _mutate_qrec(case_dir, mut)
        _assert_rejected_19(case_dir, "readmit_quarantine_binding_mismatch", tag)

    # Normal reconciled day_norm (2026-11-12) via daily_bars: positive and wrong-date path negative
    day_norm = "2026-11-12"
    snap_norm = tmp_path / "r23_snap_norm"
    db_norm = _DailyBarsOfficialFixture(snap_norm)
    db_norm.write_day(day_norm, [_db_row(day_norm, close=104.0, run_id="r23-1112")], ingest_run_id="r23-1112")
    base_norm = tmp_path / "r23_norm_base"
    shutil.copytree(base_db_a, base_norm)
    _drop_base_sessions(base_norm, days=("2026-10-15",))
    d12_ts = datetime.fromisoformat(f"{day_norm}T09:00:00+00:00")
    store_n = IntradayStore(base_norm / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=lambda: d12_ts)
    store_n.put_symbol_day(
        sym,
        day_norm,
        [{**b, "fetched_at": f"{day_norm}T08:00:00Z"} for b in bars(sym, day_norm)],
        raw_envelope=raw_kbar_envelope(sym, day_norm, fetched=f"{day_norm}T08:00:00Z"),
    )
    assert reconcile_symbol_day(
        store_n,
        db_norm.load_official(day_norm, [sym]),
        sym,
        day_norm,
        CFG,
        clock=lambda: d12_ts,
    ).outcome == "pass"
    _assert_passed_20(base_norm, "pos_norm_1112_daily_bars")

    neg_norm_1112 = tmp_path / "r23_neg_norm_1112"
    shutil.copytree(base_norm, neg_norm_1112)
    _mutate_sidecar(
        neg_norm_1112,
        lambda r: r["source_refs"]["official"].update(path=off_other_ref["path"]),
        target_day=day_norm,
    )
    code_n, rep_n = _run_cli(neg_norm_1112)
    assert code_n == 1 and rep_n["verdict"] == "unproven", rep_n
    assert rep_n["checks"]["sessions"]["session_count"] == 19, rep_n["checks"]["sessions"]
    assert day_norm not in rep_n["checks"]["sessions"]["sessions"], rep_n["checks"]["sessions"]
    assert any(
        b.get("date") == day_norm and b.get("symbol") == sym and b.get("reason") == "official_source_ref_invalid"
        for b in rep_n["checks"]["sessions"]["rejected_symbol_days"]
    ), rep_n["checks"]["sessions"]["rejected_symbol_days"]

    # Positive 3 & Negative 7: daily_bars reconciliation_official_row_conflict list
    snap_conflict = tmp_path / "r23_snap_conflict"
    db_conflict = _DailyBarsOfficialFixture(snap_conflict)
    db_conflict.write_day(
        day,
        [
            _db_row(day, bar_symbol=sym, close=120.0, run_id="r23-conf-a"),
            _db_row(day, bar_symbol=f"{sym}.TWSE", close=104.0, run_id="r23-conf-b"),
        ],
        ingest_run_id="r23-conf",
    )
    base_conf = tmp_path / "r23_db_conflict_base"
    build(base_conf)
    _drop_base_sessions(base_conf)
    store_c = IntradayStore(base_conf / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=lambda: q_ts)
    store_c.put_symbol_day(
        sym,
        day,
        [{**b, "fetched_at": f"{day}T08:00:00Z"} for b in bars(sym, day)],
        raw_envelope=raw_kbar_envelope(sym, day, fetched=f"{day}T08:00:00Z"),
    )
    assert reconcile_symbol_day(
        store_c,
        db_conflict.load_official(day, [sym]),
        sym,
        day,
        CFG,
        clock=lambda: q_ts,
    ).outcome == "official_row_conflict"
    q_conf_rec = json.loads((base_conf / "store" / "normalized" / "tw_price_1m_quarantine" / day / f"{sym}.json").read_text())
    assert q_conf_rec["reason"] == "reconciliation_official_row_conflict", q_conf_rec

    snap_conflict_ok = tmp_path / "r23_snap_conflict_ok"
    db_conflict_ok = _DailyBarsOfficialFixture(snap_conflict_ok)
    db_conflict_ok.write_day(day, [_db_row(day, close=104.0, run_id="r23-conf-ok")], ingest_run_id="r23-conf-ok")
    store_c.clock = lambda: res_ts
    assert readmit_after_refetch(
        store_c,
        db_conflict_ok.load_official(day, [sym]),
        sym,
        day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG,
        raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts),
        clock=lambda: res_ts,
    ).outcome == "pass"
    _assert_passed_20(base_conf, "pos_db_conflict")

    for tag, mut in [
        ("conf_item0_path_1110", lambda q: q["detail"]["source_refs"]["official"][0].update(path=off_other_ref["path"])),
        ("conf_item1_swap_1110", lambda q: q["detail"]["source_refs"]["official"].__setitem__(1, dict(off_other_ref))),
        ("conf_item0_del_digest", lambda q: q["detail"]["source_refs"]["official"][0].pop("content_digest")),
        ("conf_item1_digest_mismatch", lambda q: q["detail"]["source_refs"]["official"][1].update(content_digest="f" * 64)),
    ]:
        case_dir = tmp_path / f"r23_{tag}"
        shutil.copytree(base_conf, case_dir)
        _mutate_qrec(case_dir, mut)
        _assert_rejected_19(case_dir, "readmit_quarantine_binding_mismatch", tag)

    # Positive 4: run_files legal write-date partition (2026-11-16/run-01.jsonl != trade date 2026-11-13) & same-day revision
    snap_rf = tmp_path / "r23_snap_run_files"
    rf_p1 = snap_rf / "normalized" / "tw_price_daily" / "2026-11-16" / "run-01.jsonl"
    rf_p1.parent.mkdir(parents=True, exist_ok=True)
    rf_body_bad = {
        "symbol": f"{sym}.TWSE",
        "date": day,
        "open": 100.0,
        "high": 110.0,
        "low": 95.0,
        "close": 120.0,
        "volume": int(vol),
        "available_time": f"{day}T14:30:00+08:00",
    }
    rf_p1.write_text(json.dumps({"source_id": "src-rf-1", "metadata": {"body": rf_body_bad}}) + "\n", encoding="utf-8")

    base_rf = tmp_path / "r23_run_files_base"
    build(base_rf)
    _drop_base_sessions(base_rf)
    store_rf = IntradayStore(base_rf / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=lambda: q_ts)
    store_rf.put_symbol_day(
        sym,
        day,
        [{**b, "fetched_at": f"{day}T08:00:00Z"} for b in bars(sym, day)],
        raw_envelope=raw_kbar_envelope(sym, day, fetched=f"{day}T08:00:00Z"),
    )
    assert reconcile_symbol_day(
        store_rf,
        OfficialDaily.from_snapshot(snap_rf, session_date=day, symbols=[sym], reader="run_files"),
        sym,
        day,
        CFG,
        clock=lambda: q_ts,
    ).outcome == "fail"

    rf_p2 = snap_rf / "normalized" / "tw_price_daily" / "2026-11-17" / "run-02.jsonl"
    rf_p2.parent.mkdir(parents=True, exist_ok=True)
    rf_body_ok = {**rf_body_bad, "close": 104.0}
    rf_p1.unlink()
    rf_p2.write_text(json.dumps({"source_id": "src-rf-2", "metadata": {"body": rf_body_ok}}) + "\n", encoding="utf-8")
    store_rf.clock = lambda: res_ts
    assert readmit_after_refetch(
        store_rf,
        OfficialDaily.from_snapshot(snap_rf, session_date=day, symbols=[sym], reader="run_files"),
        sym,
        day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG,
        raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts),
        clock=lambda: res_ts,
    ).outcome == "pass"
    _assert_passed_20(base_rf, "pos_run_files_write_date_a")

    # Same-day revision via run_files (Shape B)
    rf_p3 = snap_rf / "normalized" / "tw_price_daily" / "2026-11-18" / "run-03.jsonl"
    rf_p3.parent.mkdir(parents=True, exist_ok=True)
    rf_body_rev = {**rf_body_ok, "close": 104.2}
    rf_p2.unlink()
    rf_p3.write_text(json.dumps({"source_id": "src-rf-3", "metadata": {"body": rf_body_rev}}) + "\n", encoding="utf-8")
    store_rf.clock = lambda: re2_ts
    assert reconcile_symbol_day(
        store_rf,
        OfficialDaily.from_snapshot(snap_rf, session_date=day, symbols=[sym], reader="run_files"),
        sym,
        day,
        CFG,
        clock=lambda: re2_ts,
    ).outcome == "pass"
    _assert_passed_20(base_rf, "pos_run_files_write_date_b")

    # Negative 9: run_files sidecar pointing to daily_bars manifest path
    for tag, bad_p in [
        ("rf_neg_db_1110", f"daily_bars/_manifest/date={day_other}.json"),
        ("rf_neg_db_1113", f"daily_bars/_manifest/date={day}.json"),
    ]:
        case_dir = tmp_path / f"r23_{tag}"
        shutil.copytree(base_rf, case_dir)
        _mutate_sidecar(case_dir, lambda r: r["source_refs"]["official"].update(path=bad_p))
        _assert_rejected_19(case_dir, "official_source_ref_invalid", tag)

    # Positive 5: daily_bars + 4-component volume_basis unchanged
    snap_vb = tmp_path / "r23_snap_vb"
    db_vb = _DailyBarsOfficialFixture(snap_vb)
    db_vb.write_day(
        day,
        [_db_row(day, close=120.0, run_id="r23-vb-bad")],
        ingest_run_id="r23-vb-bad",
    )
    comp_dir = snap_vb / "normalized" / "tw_price_daily_volume_components"
    comp_dir.mkdir(parents=True, exist_ok=True)
    comp_lines = [
        json.dumps({
            "source_id": f"comp-{idx}",
            "metadata": {
                "available_time": f"{day}T06:30:00Z",
                "body": {
                    "symbol": sym,
                    "date": day,
                    "market": "TWSE",
                    "category": cat,
                    "volume": 1000,
                    "unit": "shares",
                },
            },
        })
        for idx, cat in enumerate(CFG.volume_component_categories)
    ]
    (comp_dir / f"{day}.jsonl").write_text("\n".join(comp_lines) + "\n", encoding="utf-8")
    base_vb = tmp_path / "r23_db_vb_base"
    build(base_vb)
    _drop_base_sessions(base_vb)
    store_vb = IntradayStore(base_vb / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=lambda: q_ts)
    store_vb.put_symbol_day(
        sym,
        day,
        [{**b, "fetched_at": f"{day}T08:00:00Z"} for b in bars(sym, day)],
        raw_envelope=raw_kbar_envelope(sym, day, fetched=f"{day}T08:00:00Z"),
    )
    assert reconcile_symbol_day(
        store_vb,
        db_vb.load_official(day, [sym]),
        sym,
        day,
        CFG,
        clock=lambda: q_ts,
    ).outcome == "fail"
    # 4000 non-regular shares across 4 components -> total minus components == 271*100*1000
    vb_ok_row = _db_row(day, close=104.0, run_id="r23-vb-ok")
    vb_ok_row["volume"] = vol + 4000.0
    vb_ok_row["content_hash"] = _row_hash(vb_ok_row)
    db_vb.write_day(day, [vb_ok_row], ingest_run_id="r23-vb-ok")
    store_vb.clock = lambda: res_ts
    assert readmit_after_refetch(
        store_vb,
        db_vb.load_official(day, [sym]),
        sym,
        day,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day)],
        CFG,
        raw_envelope=raw_kbar_envelope(sym, day, fetched=rf_ts),
        clock=lambda: res_ts,
    ).outcome == "pass"
    _assert_passed_20(base_vb, "pos_db_volume_basis")


def test_round23_daily_bars_fixture_matches_native_store_when_pyarrow_available(tmp_path):
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import _row_hash

    sym = "2603"
    day = "2026-11-13"
    vol = float(271 * 100 * 1000)

    def _row(trade_date, *, bar_symbol=f"{sym}.TWSE", close=104.0, volume=vol, run_id="r23-parity"):
        avail = datetime.fromisoformat(f"{trade_date}T14:30:00+08:00").astimezone(timezone.utc)
        row = {
            "market": "TW",
            "symbol": bar_symbol,
            "trade_date": trade_date,
            "open": 100.0,
            "high": 110.0,
            "low": 95.0,
            "close": close,
            "volume": volume,
            "adjusted": False,
            "source_id": "collector-tw-twse-price-history",
            "ingest_run_id": run_id,
            "lineage_ref": run_id,
            "traded_value": 2_818_400_000.0,
            "available_time": avail,
            "trading_status": "traded",
        }
        row["content_hash"] = _row_hash(row)
        return row

    def _write_components(root_dir):
        comp_dir = root_dir / "normalized" / "tw_price_daily_volume_components"
        comp_dir.mkdir(parents=True, exist_ok=True)
        comp_lines = [
            json.dumps({
                "source_id": f"comp-{idx}",
                "metadata": {
                    "available_time": f"{day}T06:30:00Z",
                    "body": {
                        "symbol": sym,
                        "date": day,
                        "market": "TWSE",
                        "category": cat,
                        "volume": 1000,
                        "unit": "shares",
                    },
                },
            })
            for idx, cat in enumerate(CFG.volume_component_categories)
        ]
        (comp_dir / f"{day}.jsonl").write_text("\n".join(comp_lines) + "\n", encoding="utf-8")

    def _assert_parity(real_fx, fb_fx, label):
        real_off = real_fx.load_official(day, [sym])
        fb_off = fb_fx.load_official(day, [sym])
        assert real_off.dates_present == fb_off.dates_present, label
        assert real_off.rows_for(sym, day) == fb_off.rows_for(sym, day), label
        assert real_off._components == fb_off._components, label

    # 1) Initial write, same-day overwrite/revision, and 4-component volume basis
    real_dir = tmp_path / "parity_real"
    fb_dir = tmp_path / "parity_fb"
    real_fx = _DailyBarsOfficialFixture(real_dir, use_pyarrow=True)
    fb_fx = _DailyBarsOfficialFixture(fb_dir, use_pyarrow=False)
    _write_components(real_dir)
    _write_components(fb_dir)
    for close, volume, run_id, label in [
        (120.0, vol, "p-init", "initial"),
        (104.0, vol + 4000.0, "p-ok", "overwrite_readmit"),
        (104.2, vol + 4000.0, "p-rev", "same_day_revision"),
    ]:
        rows = [_row(day, close=close, volume=volume, run_id=run_id)]
        real_fx.write_day(day, rows, ingest_run_id=run_id)
        fb_fx.write_day(day, rows, ingest_run_id=run_id)
        _assert_parity(real_fx, fb_fx, label)

    # 2) Multi-row conflict (bare + venue-qualified symbol)
    real_conf = _DailyBarsOfficialFixture(tmp_path / "parity_conf_real", use_pyarrow=True)
    fb_conf = _DailyBarsOfficialFixture(tmp_path / "parity_conf_fb", use_pyarrow=False)
    conf_rows = [
        _row(day, bar_symbol=sym, close=120.0, run_id="p-conf-a"),
        _row(day, bar_symbol=f"{sym}.TWSE", close=104.0, run_id="p-conf-b"),
    ]
    real_conf.write_day(day, conf_rows, ingest_run_id="p-conf")
    fb_conf.write_day(day, conf_rows, ingest_run_id="p-conf")
    _assert_parity(real_conf, fb_conf, "multi_row_conflict")


# ------------------------------------------------------------------ Review Round 24 CLI Regressions
def test_round24_run_files_line_sha256_identity_consistency_cli(tmp_path):
    import shutil
    from acceptance.test_intraday_hosted import build

    sym = "2603"
    day12 = "2026-11-12"
    day13 = "2026-11-13"
    vol = int(271 * 100 * 1000)

    def _rf_line(trade_date, *, sym_str=f"{sym}.TWSE", close=104.0, source_id="src-rf-1", include_sid=True):
        body = {
            "symbol": sym_str,
            "date": trade_date,
            "open": 100.0,
            "high": 110.0,
            "low": 95.0,
            "close": close,
            "volume": vol,
            "available_time": f"{trade_date}T14:30:00+08:00",
        }
        rec = {"metadata": {"body": body}}
        if include_sid:
            rec["source_id"] = source_id
        return json.dumps(rec)

    def _setup_rf_baseline(name, *, include_sid=True):
        snap = tmp_path / f"r24_snap_{name}"
        rf_p1 = snap / "normalized" / "tw_price_daily" / "2026-11-16" / "run-01.jsonl"
        rf_p1.parent.mkdir(parents=True, exist_ok=True)
        # Write 2603.TWSE lines for 11/12 (line 1) and 11/13 (line 2), identical OHLCV (close=104.0)
        line12 = _rf_line(day12, close=104.0, source_id="src-rf-1", include_sid=include_sid)
        line13 = _rf_line(day13, close=104.0, source_id="src-rf-1", include_sid=include_sid)
        rf_p1.write_text(line12 + "\n" + line13 + "\n", encoding="utf-8")

        base_dir = tmp_path / f"r24_base_{name}"
        build(base_dir)
        _drop_base_sessions(base_dir, days=("2026-10-13", "2026-10-14", "2026-10-15"))

        d12_ts = datetime.fromisoformat(f"{day12}T09:00:00+00:00")
        store = IntradayStore(base_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=lambda: d12_ts)
        store.put_symbol_day(
            sym,
            day12,
            [{**b, "fetched_at": f"{day12}T08:00:00Z"} for b in bars(sym, day12)],
            raw_envelope=raw_kbar_envelope(sym, day12, fetched=f"{day12}T08:00:00Z"),
        )
        assert reconcile_symbol_day(
            store,
            OfficialDaily.from_snapshot(snap, session_date=day12, symbols=[sym], reader="run_files"),
            sym,
            day12,
            CFG,
            clock=lambda: d12_ts,
        ).outcome == "pass"

        q13_ts = datetime.fromisoformat(f"{day13}T09:00:00+00:00")
        rf13_ts = f"{day13}T09:30:00+00:00"
        res13_ts = datetime.fromisoformat(f"{day13}T10:00:00+00:00")
        store.clock = lambda: q13_ts
        bad_minute_bars = [{**b, "fetched_at": f"{day13}T08:00:00Z"} for b in bars(sym, day13)]
        bad_minute_bars[-1]["close"] = 120.0
        bad_minute_bars[-1]["high"] = 120.0
        store.put_symbol_day(
            sym,
            day13,
            bad_minute_bars,
            raw_envelope=raw_kbar_envelope(sym, day13, fetched=f"{day13}T08:00:00Z", rows=bad_minute_bars),
        )
        assert reconcile_symbol_day(
            store,
            OfficialDaily.from_snapshot(snap, session_date=day13, symbols=[sym], reader="run_files"),
            sym,
            day13,
            CFG,
            clock=lambda: q13_ts,
        ).outcome == "fail"

        store.clock = lambda: res13_ts
        assert readmit_after_refetch(
            store,
            OfficialDaily.from_snapshot(snap, session_date=day13, symbols=[sym], reader="run_files"),
            sym,
            day13,
            [{**b, "fetched_at": rf13_ts} for b in bars(sym, day13)],
            CFG,
            raw_envelope=raw_kbar_envelope(sym, day13, fetched=rf13_ts),
            clock=lambda: res13_ts,
        ).outcome == "pass"
        return base_dir, snap

    def _mutate_sidecar(case_dir, target_day, target_sym, fn):
        spath = case_dir / RECDIR / target_day / f"{target_sym}.json"
        rec = json.loads(spath.read_text(encoding="utf-8"))
        fn(rec)
        write(spath, rec)

    def _mutate_qrec(case_dir, target_day, target_sym, fn):
        qpath = case_dir / "store" / "normalized" / "tw_price_1m_quarantine" / target_day / f"{target_sym}.json"
        qrec = json.loads(qpath.read_text(encoding="utf-8"))
        fn(qrec)
        write(qpath, qrec)

    # 1. Baseline (Positive): 11/12 normal pass + 11/13 readmitted pass, both from 2026-11-16/run-01.jsonl
    base_rf, snap_rf = _setup_rf_baseline("main", include_sid=True)
    code, rep = _run_cli(base_rf)
    assert code == 0 and rep["verdict"] == "passed", rep
    assert rep["checks"]["sessions"]["session_count"] == 20, rep["checks"]["sessions"]
    assert rep["checks"]["sessions"]["rejected_symbol_days"] == [], rep["checks"]["sessions"]
    assert {"date": day13, "symbol": sym, "resolution": "refetch_reconciled_pass"} in rep["checks"]["sessions"]["readmitted"]

    rec12 = json.loads((base_rf / RECDIR / day12 / f"{sym}.json").read_text(encoding="utf-8"))
    ref12 = dict(rec12["source_refs"]["official"])
    h12 = rec12["official_row_hash"]

    # 2. Negative 1 (Codex exact repro): replace 11/13 sidecar official ref & hash with 11/12 line 1 (H12)
    neg1 = tmp_path / "r24_neg1_cross_day_sidecar"
    shutil.copytree(base_rf, neg1)
    _mutate_sidecar(
        neg1,
        day13,
        sym,
        lambda r: (
            r["source_refs"].__setitem__("official", dict(ref12)),
            r.__setitem__("official_row_hash", h12),
        ),
    )
    c1, r1 = _run_cli(neg1)
    assert c1 == 1 and r1["verdict"] == "unproven", r1
    s1 = r1["checks"]["sessions"]
    assert s1["session_count"] == 18, s1
    assert day12 not in s1["sessions"] and day13 not in s1["sessions"], s1["sessions"]
    assert not any(x.get("date") == day13 and x.get("symbol") == sym for x in s1["readmitted"]), s1["readmitted"]
    assert any(b.get("date") == day12 and b.get("symbol") == sym and b.get("reason") == "official_source_ref_conflict"
               for b in s1["rejected_symbol_days"]), s1["rejected_symbol_days"]
    assert any(b.get("date") == day13 and b.get("symbol") == sym and b.get("reason") == "official_source_ref_conflict"
               for b in s1["rejected_symbol_days"]), s1["rejected_symbol_days"]
    assert any(b.get("date") == day13 and b.get("symbol") == sym and b.get("quarantine") is True
               for b in s1["rejected_symbol_days"]), s1["rejected_symbol_days"]

    # 3. Negative 2 (Codex exact repro): mutate 11/13 sidecar source_refs.official.source_id to "other-source"
    neg2 = tmp_path / "r24_neg2_sidecar_sid_mismatch"
    shutil.copytree(base_rf, neg2)
    _mutate_sidecar(neg2, day13, sym, lambda r: r["source_refs"]["official"].update(source_id="other-source"))
    c2, r2 = _run_cli(neg2)
    assert c2 == 1 and r2["verdict"] == "unproven", r2
    s2 = r2["checks"]["sessions"]
    assert s2["session_count"] == 19, s2
    assert day13 not in s2["sessions"], s2["sessions"]
    assert not any(x.get("date") == day13 and x.get("symbol") == sym for x in s2["readmitted"]), s2["readmitted"]
    assert any(b.get("date") == day13 and b.get("symbol") == sym and b.get("reason") == "readmit_quarantine_binding_mismatch"
               for b in s2["rejected_symbol_days"]), s2["rejected_symbol_days"]
    assert any(b.get("date") == day13 and b.get("symbol") == sym and b.get("quarantine") is True
               for b in s2["rejected_symbol_days"]), s2["rejected_symbol_days"]

    # 4. Negative 2b/2c: sidecar source_id=None, deleted source_id, or quarantine detail source_id="other-source"
    for tag, mut_target, mut_fn in [
        ("neg2b_sid_none", "sidecar", lambda r: r["source_refs"]["official"].update(source_id=None)),
        ("neg2b_sid_del", "sidecar", lambda r: r["source_refs"]["official"].pop("source_id", None)),
        ("neg2c_q_sid_other", "qrec", lambda q: q["detail"]["source_refs"]["official"].update(source_id="other-source")),
    ]:
        case_dir = tmp_path / f"r24_{tag}"
        shutil.copytree(base_rf, case_dir)
        if mut_target == "sidecar":
            _mutate_sidecar(case_dir, day13, sym, mut_fn)
        else:
            _mutate_qrec(case_dir, day13, sym, mut_fn)
        cx, rx = _run_cli(case_dir)
        assert cx == 1 and rx["verdict"] == "unproven", (tag, rx)
        sx = rx["checks"]["sessions"]
        assert sx["session_count"] == 19 and day13 not in sx["sessions"], (tag, sx)
        assert any(
            b.get("date") == day13 and b.get("symbol") == sym and b.get("reason") == "readmit_quarantine_binding_mismatch"
            for b in sx["rejected_symbol_days"]
        ), (tag, sx["rejected_symbol_days"])

    # 5. Negative control: swap ONLY line_sha256 on 11/13 sidecar -> official_source_hash_mismatch
    neg_ctrl = tmp_path / "r24_neg_ctrl_sha_only"
    shutil.copytree(base_rf, neg_ctrl)
    _mutate_sidecar(neg_ctrl, day13, sym, lambda r: r["source_refs"]["official"].update(line_sha256=h12))
    cc, rc = _run_cli(neg_ctrl)
    assert cc == 1 and rc["verdict"] == "unproven", rc
    sc = rc["checks"]["sessions"]
    assert sc["session_count"] == 19 and day13 not in sc["sessions"], sc
    assert any(
        b.get("date") == day13 and b.get("symbol") == sym and b.get("reason") == "official_source_hash_mismatch"
        for b in sc["rejected_symbol_days"]
    ), sc["rejected_symbol_days"]

    # 6. Positive P1 (same-day different-hash revision on later write-date partition) & Negative 3 (quarantine detail cross-day)
    base_rev = tmp_path / "r24_pos_p1_rev"
    shutil.copytree(base_rf, base_rev)
    snap_rev = tmp_path / "r24_snap_rev"
    rf_p2 = snap_rev / "normalized" / "tw_price_daily" / "2026-11-17" / "run-02.jsonl"
    rf_p2.parent.mkdir(parents=True, exist_ok=True)
    rf_p2.write_text(_rf_line(day13, close=104.2, source_id="src-rf-2") + "\n", encoding="utf-8")
    re2_ts = datetime.fromisoformat(f"{day13}T10:30:00+00:00")
    store_rev = IntradayStore(base_rev / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=lambda: re2_ts)
    assert reconcile_symbol_day(
        store_rev,
        OfficialDaily.from_snapshot(snap_rev, session_date=day13, symbols=[sym], reader="run_files"),
        sym,
        day13,
        CFG,
        clock=lambda: re2_ts,
    ).outcome == "pass"
    cp1, rp1 = _run_cli(base_rev)
    assert cp1 == 0 and rp1["verdict"] == "passed" and rp1["checks"]["sessions"]["session_count"] == 20, rp1
    assert {"date": day13, "symbol": sym, "resolution": "refetch_reconciled_pass"} in rp1["checks"]["sessions"]["readmitted"]

    neg3 = tmp_path / "r24_neg3_q_detail_cross_day"
    shutil.copytree(base_rev, neg3)
    _mutate_qrec(neg3, day13, sym, lambda q: q["detail"]["source_refs"].__setitem__("official", dict(ref12)))
    c3, r3 = _run_cli(neg3)
    assert c3 == 1 and r3["verdict"] == "unproven", r3
    s3 = r3["checks"]["sessions"]
    assert s3["session_count"] == 18 and day12 not in s3["sessions"] and day13 not in s3["sessions"], s3
    assert any(b.get("date") == day12 and b.get("symbol") == sym and b.get("reason") == "official_source_ref_conflict"
               for b in s3["rejected_symbol_days"]), s3["rejected_symbol_days"]
    assert any(b.get("date") == day13 and b.get("symbol") == sym and b.get("reason") == "official_source_ref_conflict"
               for b in s3["rejected_symbol_days"]), s3["rejected_symbol_days"]

    # 7. Negative 4 (cross-symbol same-day conflict: 2330/2026-11-12 borrows 2603/2026-11-12 H12)
    neg4 = tmp_path / "r24_neg4_cross_symbol"
    shutil.copytree(base_rf, neg4)
    d12_ts = datetime.fromisoformat(f"{day12}T09:00:00+00:00")
    store_n4 = IntradayStore(neg4 / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=lambda: d12_ts)
    store_n4.put_symbol_day(
        "2330",
        day12,
        [{**b, "fetched_at": f"{day12}T08:00:00Z"} for b in bars("2330", day12)],
        raw_envelope=raw_kbar_envelope("2330", day12, fetched=f"{day12}T08:00:00Z"),
    )
    snap_2330 = tmp_path / "r24_snap_2330"
    rf_2330 = snap_2330 / "normalized" / "tw_price_daily" / "2026-11-16" / "run-01.jsonl"
    rf_2330.parent.mkdir(parents=True, exist_ok=True)
    rf_2330.write_text(_rf_line(day12, sym_str="2330.TWSE", close=104.0, source_id="src-rf-2330") + "\n", encoding="utf-8")
    assert reconcile_symbol_day(
        store_n4,
        OfficialDaily.from_snapshot(snap_2330, session_date=day12, symbols=["2330"], reader="run_files"),
        "2330",
        day12,
        CFG,
        clock=lambda: d12_ts,
    ).outcome == "pass"
    _mutate_sidecar(
        neg4,
        day12,
        "2330",
        lambda r: (
            r["source_refs"].__setitem__("official", dict(ref12)),
            r.__setitem__("official_row_hash", h12),
        ),
    )
    c4, r4 = _run_cli(neg4)
    assert c4 == 1 and r4["verdict"] == "unproven", r4
    s4 = r4["checks"]["sessions"]
    assert day12 not in s4["sessions"], s4["sessions"]
    assert any(b.get("date") == day12 and b.get("symbol") == "2330" and b.get("reason") == "official_source_ref_conflict"
               for b in s4["rejected_symbol_days"]), s4["rejected_symbol_days"]
    assert any(b.get("date") == day12 and b.get("symbol") == sym and b.get("reason") == "official_source_ref_conflict"
               for b in s4["rejected_symbol_days"]), s4["rejected_symbol_days"]

    # 8. Negative 5 (unresolved quarantine detail conflict: 2317/2026-10-12 borrows 2603/2026-11-12 H12)
    neg5 = tmp_path / "r24_neg5_unresolved_q_conflict"
    shutil.copytree(base_rf, neg5)
    _mutate_qrec(neg5, "2026-10-12", "2317", lambda q: q["detail"]["source_refs"].__setitem__("official", dict(ref12)))
    c5, r5 = _run_cli(neg5)
    assert c5 == 1 and r5["verdict"] == "unproven", r5
    s5 = r5["checks"]["sessions"]
    assert not any(q.get("date") == "2026-10-12" and q.get("symbol") == "2317" for q in s5["quarantined"]), s5["quarantined"]
    assert any(
        b.get("date") == "2026-10-12" and b.get("symbol") == "2317"
        and b.get("reason") == "official_source_ref_conflict" and b.get("quarantine") is True
        for b in s5["rejected_symbol_days"]
    ), s5["rejected_symbol_days"]
    assert any(b.get("date") == day12 and b.get("symbol") == sym and b.get("reason") == "official_source_ref_conflict"
               for b in s5["rejected_symbol_days"]), s5["rejected_symbol_days"]

    # 9. Negative 6 (reconciliation_official_row_conflict source_id contradiction via run_files)
    snap_conf = tmp_path / "r24_snap_conf"
    rf_conf = snap_conf / "normalized" / "tw_price_daily" / "2026-11-16" / "run-01.jsonl"
    rf_conf.parent.mkdir(parents=True, exist_ok=True)
    line_conf_bad = _rf_line(day13, close=120.0, source_id="src-rf-bad")
    line_conf_ok = _rf_line(day13, close=104.0, source_id="src-rf-ok")
    rf_conf.write_text(line_conf_bad + "\n" + line_conf_ok + "\n", encoding="utf-8")
    base_conf = tmp_path / "r24_base_conf"
    build(base_conf)
    _drop_base_sessions(base_conf)
    q_ts = datetime.fromisoformat(f"{day13}T09:00:00+00:00")
    rf_ts = f"{day13}T09:30:00+00:00"
    res_ts = datetime.fromisoformat(f"{day13}T10:00:00+00:00")
    store_c = IntradayStore(base_conf / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=lambda: q_ts)
    store_c.put_symbol_day(
        sym,
        day13,
        [{**b, "fetched_at": f"{day13}T08:00:00Z"} for b in bars(sym, day13)],
        raw_envelope=raw_kbar_envelope(sym, day13, fetched=f"{day13}T08:00:00Z"),
    )
    assert reconcile_symbol_day(
        store_c,
        OfficialDaily.from_snapshot(snap_conf, session_date=day13, symbols=[sym], reader="run_files"),
        sym,
        day13,
        CFG,
        clock=lambda: q_ts,
    ).outcome == "official_row_conflict"
    rf_conf.write_text(line_conf_ok + "\n", encoding="utf-8")
    store_c.clock = lambda: res_ts
    assert readmit_after_refetch(
        store_c,
        OfficialDaily.from_snapshot(snap_conf, session_date=day13, symbols=[sym], reader="run_files"),
        sym,
        day13,
        [{**b, "fetched_at": rf_ts} for b in bars(sym, day13)],
        CFG,
        raw_envelope=raw_kbar_envelope(sym, day13, fetched=rf_ts),
        clock=lambda: res_ts,
    ).outcome == "pass"
    cc_pos, rc_pos = _run_cli(base_conf)
    assert cc_pos == 0 and rc_pos["verdict"] == "passed" and rc_pos["checks"]["sessions"]["session_count"] == 20

    neg6_sid = tmp_path / "r24_neg6_conf_sid"
    shutil.copytree(base_conf, neg6_sid)
    _mutate_sidecar(neg6_sid, day13, sym, lambda r: r["source_refs"]["official"].update(source_id="other-source"))
    c6a, r6a = _run_cli(neg6_sid)
    assert c6a == 1 and r6a["verdict"] == "unproven" and r6a["checks"]["sessions"]["session_count"] == 19
    assert any(
        b.get("date") == day13 and b.get("symbol") == sym and b.get("reason") == "readmit_quarantine_binding_mismatch"
        for b in r6a["checks"]["sessions"]["rejected_symbol_days"]
    ), r6a["checks"]["sessions"]["rejected_symbol_days"]

    neg6_dup = tmp_path / "r24_neg6_conf_dup_item"
    shutil.copytree(base_conf, neg6_dup)

    def _add_conf_sid_dup(q):
        q["detail"]["official"]["rows"].append(list(q["detail"]["official"]["rows"][1]))
        dup_ref = dict(q["detail"]["source_refs"]["official"][1])
        dup_ref["source_id"] = "other-source"
        q["detail"]["source_refs"]["official"].append(dup_ref)

    _mutate_qrec(neg6_dup, day13, sym, _add_conf_sid_dup)
    c6b, r6b = _run_cli(neg6_dup)
    assert c6b == 1 and r6b["verdict"] == "unproven" and r6b["checks"]["sessions"]["session_count"] == 19
    assert any(
        b.get("date") == day13 and b.get("symbol") == sym and b.get("reason") == "readmit_quarantine_binding_mismatch"
        for b in r6b["checks"]["sessions"]["rejected_symbol_days"]
    ), r6b["checks"]["sessions"]["rejected_symbol_days"]

    # 10. Negative 7 (chain day conflict in 22-session receipt: 2603/2026-11-12 borrows 2330/2026-11-11 T-day ref)
    neg7 = tmp_path / "r24_neg7_chain_conflict"
    build(neg7)
    store_n7 = IntradayStore(neg7 / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=lambda: d12_ts)
    store_n7.put_symbol_day(
        sym,
        day12,
        [{**b, "fetched_at": f"{day12}T08:00:00Z"} for b in bars(sym, day12)],
        raw_envelope=raw_kbar_envelope(sym, day12, fetched=f"{day12}T08:00:00Z"),
    )
    assert reconcile_symbol_day(
        store_n7,
        OfficialDaily.from_snapshot(snap_rf, session_date=day12, symbols=[sym], reader="run_files"),
        sym,
        day12,
        CFG,
        clock=lambda: d12_ts,
    ).outcome == "pass"
    rec_t = json.loads((neg7 / RECDIR / T / f"{SYMBOL}.json").read_text(encoding="utf-8"))
    ref_t = dict(rec_t["source_refs"]["official"])
    ht = rec_t["official_row_hash"]
    _mutate_sidecar(
        neg7,
        day12,
        sym,
        lambda r: (
            r["source_refs"].__setitem__("official", dict(ref_t)),
            r.__setitem__("official_row_hash", ht),
        ),
    )
    c7, r7 = _run_cli(neg7)
    assert c7 == 1 and r7["verdict"] == "unproven", r7
    assert r7["checks"]["chain:c1"]["status"] == "unproven"
    assert r7["checks"]["chain:c1"]["reason"] == "official_source_ref_conflict", r7["checks"]["chain:c1"]

    # 11. Positive P2 (re-emitted byte-identical JSONL line for same symbol/day/source_id on different path/line)
    pos_p2 = tmp_path / "r24_pos_p2_reemitted"
    shutil.copytree(base_rf, pos_p2)
    _mutate_sidecar(
        pos_p2,
        day13,
        sym,
        lambda r: r["source_refs"]["official"].update(path="2026-11-17/run-02.jsonl", line=5),
    )
    cp2, rp2 = _run_cli(pos_p2)
    assert cp2 == 0 and rp2["verdict"] == "passed" and rp2["checks"]["sessions"]["session_count"] == 20, rp2
    assert {"date": day13, "symbol": sym, "resolution": "refetch_reconciled_pass"} in rp2["checks"]["sessions"]["readmitted"]

    # 12. Positive P3 (run_files line with source_id=None on both quarantine detail and readmitted sidecar)
    pos_p3, _ = _setup_rf_baseline("no_sid", include_sid=False)
    cp3, rp3 = _run_cli(pos_p3)
    assert cp3 == 0 and rp3["verdict"] == "passed" and rp3["checks"]["sessions"]["session_count"] == 20, rp3
    assert rp3["checks"]["sessions"]["rejected_symbol_days"] == []


# ------------------------------------------------------------------ Review Round 25 CLI Regressions
def test_round25_volume_basis_component_line_sha256_identity_consistency_cli(tmp_path):
    import shutil
    from acceptance.test_intraday_hosted import build

    sym = "2603"
    day12 = "2026-11-12"
    day13 = "2026-11-13"
    comp_avail = f"{day13}T08:00:00Z"
    q_ts = datetime.fromisoformat(f"{day13}T09:00:00+00:00")
    rf_ts = f"{day13}T09:30:00+00:00"
    res_ts = datetime.fromisoformat(f"{day13}T10:00:00+00:00")

    def _write_comp_lines(snap_dir, target_sym, target_day, items, avail_iso, *, include_sid=True,
                          extra_unattributable=False):
        comp_file = snap_dir / "normalized" / "tw_price_daily_volume_components" / f"{target_day}.jsonl"
        comp_file.parent.mkdir(parents=True, exist_ok=True)
        lines = []
        for cat, shares, sid in items:
            rec = {
                "metadata": {
                    "available_time": avail_iso,
                    "body": {
                        "symbol": target_sym,
                        "date": target_day,
                        "market": "TWSE",
                        "category": cat,
                        "volume": str(shares),
                        "unit": "shares",
                        "available_time": avail_iso,
                    },
                },
            }
            if include_sid and sid is not None:
                rec["source_id"] = sid
            lines.append(json.dumps(rec, sort_keys=True))
        if extra_unattributable:
            lines.append("{bad-json-unattributable")
        comp_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return OfficialDaily._load_components(snap_dir)

    def _official_for(target_sym, target_day):
        base_off = official(target_sym, target_day)
        return OfficialRow(
            base_off.symbol, base_off.date, base_off.open, base_off.high, base_off.low, base_off.close,
            base_off.volume, base_off.available_at, base_off.ref, market="TWSE",
        )

    def _setup_ok_baseline(name, *, include_sid=True, rev_sid="twse-intraday_odd-rev"):
        base_dir = tmp_path / f"r25_ok_{name}"
        build(base_dir)
        _drop_base_sessions(base_dir)
        store = IntradayStore(base_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
        clean_rows = [{**b, "fetched_at": f"{day13}T08:00:00Z"} for b in bars(sym, day13)]
        init_env = raw_kbar_envelope(sym, day13, fetched=f"{day13}T08:00:00Z", rows=clean_rows)
        store.clock = lambda: q_ts
        store.put_symbol_day(sym, day13, clean_rows, raw_envelope=init_env)

        off_row = _official_for(sym, day13)
        q_comps = _write_comp_lines(
            tmp_path / f"r25_snap_ok_q_{name}",
            sym,
            day13,
            [
                ("intraday_odd", 5000000, "twse-intraday_odd"),
                ("afterhours_odd", 1, "twse-afterhours_odd"),
                ("afterhours_fixed", 1, "twse-afterhours_fixed"),
                ("block", 1, "twse-block"),
            ],
            comp_avail,
            include_sid=include_sid,
        )
        q_res = reconcile_symbol_day(store, OfficialDaily([off_row], [day13], q_comps), sym, day13, CFG, clock=lambda: q_ts)
        assert q_res.outcome == "fail" and q_res.reason == "volume_outside_tolerance"

        rev_comps = _write_comp_lines(
            tmp_path / f"r25_snap_ok_rev_{name}",
            sym,
            day13,
            [
                ("intraday_odd", 1, rev_sid if include_sid else None),
                ("afterhours_odd", 1, "twse-afterhours_odd"),
                ("afterhours_fixed", 1, "twse-afterhours_fixed"),
                ("block", 1, "twse-block"),
            ],
            comp_avail,
            include_sid=include_sid,
        )
        assert rev_comps[0].ref["line_sha256"] != q_comps[0].ref["line_sha256"]
        assert [c.ref["line_sha256"] for c in rev_comps[1:]] == [c.ref["line_sha256"] for c in q_comps[1:]]

        store.clock = lambda: res_ts
        res = readmit_after_refetch(
            store,
            OfficialDaily([off_row], [day13], rev_comps),
            sym,
            day13,
            [{**b, "fetched_at": rf_ts} for b in bars(sym, day13)],
            CFG,
            raw_envelope=raw_kbar_envelope(sym, day13, fetched=rf_ts),
            clock=lambda: res_ts,
        )
        assert res.outcome == "pass", res
        return base_dir, q_comps, rev_comps

    def _setup_unavail_baseline(name, *, include_sid=True, rev_sid="twse-intraday_odd", extra_unattributable=False):
        base_dir = tmp_path / f"r25_unavail_{name}"
        build(base_dir)
        _drop_base_sessions(base_dir)
        store = IntradayStore(base_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
        clean_rows = [{**b, "fetched_at": f"{day13}T08:00:00Z"} for b in bars(sym, day13)]
        init_env = raw_kbar_envelope(sym, day13, fetched=f"{day13}T08:00:00Z", rows=clean_rows)
        store.clock = lambda: q_ts
        store.put_symbol_day(sym, day13, clean_rows, raw_envelope=init_env)

        off_row = _official_for(sym, day13)
        q_comps = _write_comp_lines(
            tmp_path / f"r25_snap_u_q_{name}",
            sym,
            day13,
            [
                ("intraday_odd", 1, "twse-intraday_odd"),
                ("afterhours_odd", 1, "twse-afterhours_odd"),
                ("afterhours_fixed", 1, "twse-afterhours_fixed"),
            ],
            comp_avail,
            include_sid=include_sid,
            extra_unattributable=extra_unattributable,
        )
        q_res = reconcile_symbol_day(store, OfficialDaily([off_row], [day13], q_comps), sym, day13, CFG, clock=lambda: q_ts)
        assert q_res.outcome == "fail"
        qrec = json.loads(store.quarantine_path(sym, day13).read_text(encoding="utf-8"))
        assert qrec["detail"]["source_refs"]["volume_basis"]["status"] == "unavailable"

        rev_comps = _write_comp_lines(
            tmp_path / f"r25_snap_u_rev_{name}",
            sym,
            day13,
            [
                ("intraday_odd", 1, rev_sid if include_sid else None),
                ("afterhours_odd", 1, "twse-afterhours_odd"),
                ("afterhours_fixed", 1, "twse-afterhours_fixed"),
                ("block", 1, "twse-block"),
            ],
            comp_avail,
            include_sid=include_sid,
        )
        store.clock = lambda: res_ts
        res = readmit_after_refetch(
            store,
            OfficialDaily([off_row], [day13], rev_comps),
            sym,
            day13,
            [{**b, "fetched_at": rf_ts} for b in bars(sym, day13)],
            CFG,
            raw_envelope=raw_kbar_envelope(sym, day13, fetched=rf_ts),
            clock=lambda: res_ts,
        )
        assert res.outcome == "pass", res
        return base_dir, q_comps, rev_comps

    def _mutate_sidecar(case_dir, target_day, target_sym, fn):
        spath = case_dir / RECDIR / target_day / f"{target_sym}.json"
        rec = json.loads(spath.read_text(encoding="utf-8"))
        fn(rec)
        write(spath, rec)

    def _mutate_qrec(case_dir, target_day, target_sym, fn):
        qpath = case_dir / "store" / "normalized" / "tw_price_1m_quarantine" / target_day / f"{target_sym}.json"
        qrec = json.loads(qpath.read_text(encoding="utf-8"))
        fn(qrec)
        write(qpath, qrec)

    def _run_subprocess_cli(case_dir):
        before = sorted(str(p.relative_to(case_dir)) for p in case_dir.rglob("*"))
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        proc = subprocess.run(
            [sys.executable, "-m", "acceptance.intraday_hosted", str(case_dir.resolve()),
             "--host", HOST, "--store-path", STORE_PATH],
            cwd=str(probe.Path(__file__).resolve().parents[1]),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        after = sorted(str(p.relative_to(case_dir)) for p in case_dir.rglob("*"))
        assert before == after
        return proc.returncode, json.loads(proc.stdout)

    # P1: Baseline ok quarantine -> readmit (revised intraday_odd with new line_sha256 & source_id; others preserved)
    base_ok, q_ok_comps, _rev_ok_comps = _setup_ok_baseline("main", include_sid=True, rev_sid="twse-intraday_odd-rev")
    c_p1, r_p1 = _run_subprocess_cli(base_ok)
    assert c_p1 == 0 and r_p1["verdict"] == "passed", r_p1
    assert r_p1["checks"]["sessions"]["session_count"] == 20
    assert r_p1["checks"]["sessions"]["rejected_symbol_days"] == []
    assert {"date": day13, "symbol": sym, "resolution": "refetch_reconciled_pass"} in r_p1["checks"]["sessions"]["readmitted"]

    # P2: Re-emitted byte-identical component JSONL line on different path/line (same line_sha256, content, source_id)
    pos_p2 = tmp_path / "r25_pos_p2_reemitted"
    shutil.copytree(base_ok, pos_p2)
    _mutate_sidecar(
        pos_p2,
        day13,
        sym,
        lambda r: r["source_refs"]["volume_basis"]["components"][1]["ref"].update(
            path="2026-11-17/components.jsonl", line=9,
        ),
    )
    cp2, rp2 = _run_cli(pos_p2)
    assert cp2 == 0 and rp2["verdict"] == "passed" and rp2["checks"]["sessions"]["session_count"] == 20, rp2

    # P3: Both sides omit source_id (source_id=None) on ok and unavailable baselines
    pos_p3_ok, _, _ = _setup_ok_baseline("no_sid", include_sid=False)
    cp3a, rp3a = _run_cli(pos_p3_ok)
    assert cp3a == 0 and rp3a["verdict"] == "passed" and rp3a["checks"]["sessions"]["session_count"] == 20, rp3a

    pos_p3_u, _, _ = _setup_unavail_baseline("no_sid", include_sid=False)
    cp3b, rp3b = _run_cli(pos_p3_u)
    assert cp3b == 0 and rp3b["verdict"] == "passed" and rp3b["checks"]["sessions"]["session_count"] == 20, rp3b

    # P4: unavailable quarantine (missing block) -> readmit with all 4 (and revised component with new line_sha256 & source_id)
    base_unavail, _, _ = _setup_unavail_baseline("main", include_sid=True, rev_sid="twse-intraday_odd-rev")
    cp4, rp4 = _run_cli(base_unavail)
    assert cp4 == 0 and rp4["verdict"] == "passed" and rp4["checks"]["sessions"]["session_count"] == 20, rp4
    assert {"date": day13, "symbol": sym, "resolution": "refetch_reconciled_pass"} in rp4["checks"]["sessions"]["readmitted"]

    # P5: Two different symbol-days hitting the exact same unattributable component line in status=unavailable quarantines
    pos_p5 = tmp_path / "r25_pos_p5_unattributable"
    build(pos_p5)
    _drop_base_sessions(pos_p5, days=("2026-10-13", "2026-10-14", "2026-10-15"))
    store_p5 = IntradayStore(pos_p5 / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    for target_sym, target_day in ((sym, day12), (sym, day13)):
        d_q = datetime.fromisoformat(f"{target_day}T09:00:00+00:00")
        d_rf = f"{target_day}T09:30:00+00:00"
        d_res = datetime.fromisoformat(f"{target_day}T10:00:00+00:00")
        d_avail = f"{target_day}T08:00:00Z"
        clean_rows = [{**b, "fetched_at": f"{target_day}T08:00:00Z"} for b in bars(target_sym, target_day)]
        store_p5.clock = lambda ts=d_q: ts
        store_p5.put_symbol_day(
            target_sym, target_day, clean_rows,
            raw_envelope=raw_kbar_envelope(target_sym, target_day, fetched=f"{target_day}T08:00:00Z", rows=clean_rows),
        )
        u_comps = _write_comp_lines(
            tmp_path / f"r25_p5_uq_{target_day}",
            target_sym,
            target_day,
            [("intraday_odd", 1, "twse-intraday_odd"), ("afterhours_odd", 1, "twse-afterhours_odd"), ("afterhours_fixed", 1, "twse-afterhours_fixed")],
            d_avail,
            extra_unattributable=True,
        )
        # Force identical unattributable line_sha256 & path across both days.
        shared_unattr = VolumeComponent("", "", None, "", None, "", None,
                                        {"path": "shared-bad.jsonl", "line": 1, "line_sha256": _sha256("{bad-json-unattributable")})
        u_comps = [c for c in u_comps if c.symbol] + [shared_unattr]
        off_row = _official_for(target_sym, target_day)
        assert reconcile_symbol_day(store_p5, OfficialDaily([off_row], [target_day], u_comps),
                                    target_sym, target_day, CFG, clock=lambda ts=d_q: ts).outcome == "fail"
        ok_comps = _write_comp_lines(
            tmp_path / f"r25_p5_ok_{target_day}",
            target_sym,
            target_day,
            [("intraday_odd", 1, "twse-intraday_odd"), ("afterhours_odd", 1, "twse-afterhours_odd"),
             ("afterhours_fixed", 1, "twse-afterhours_fixed"), ("block", 1, "twse-block")],
            d_avail,
        )
        store_p5.clock = lambda ts=d_res: ts
        assert readmit_after_refetch(
            store_p5, OfficialDaily([off_row], [target_day], ok_comps),
            target_sym, target_day, [{**b, "fetched_at": d_rf} for b in bars(target_sym, target_day)],
            CFG, raw_envelope=raw_kbar_envelope(target_sym, target_day, fetched=d_rf), clock=lambda ts=d_res: ts,
        ).outcome == "pass"
    cp5, rp5 = _run_cli(pos_p5)
    assert cp5 == 0 and rp5["verdict"] == "passed" and rp5["checks"]["sessions"]["session_count"] == 20, rp5

    # N1 (Codex exact repro #1): mutate ONLY readmitted 2603.json components[1].ref.source_id -> "other-source"
    neg1 = tmp_path / "r25_neg1_codex_sid"
    shutil.copytree(base_ok, neg1)
    _mutate_sidecar(
        neg1, day13, sym,
        lambda r: r["source_refs"]["volume_basis"]["components"][1]["ref"].__setitem__("source_id", "other-source"),
    )
    cn1, rn1 = _run_subprocess_cli(neg1)
    assert cn1 == 1 and rn1["verdict"] == "unproven", rn1
    sn1 = rn1["checks"]["sessions"]
    assert sn1["session_count"] == 19 and day13 not in sn1["sessions"], sn1
    assert not any(x.get("date") == day13 and x.get("symbol") == sym for x in sn1["readmitted"]), sn1["readmitted"]
    assert any(
        b.get("date") == day13 and b.get("symbol") == sym and b.get("reason") == "readmit_quarantine_binding_mismatch"
        for b in sn1["rejected_symbol_days"]
    ), sn1["rejected_symbol_days"]
    assert any(
        b.get("date") == day13 and b.get("symbol") == sym and b.get("quarantine") is True
        for b in sn1["rejected_symbol_days"]
    ), sn1["rejected_symbol_days"]

    # N2: ok quarantine source_id mismatch variants (None, deleted, qrec source_id variants)
    n2_cases = [
        ("n2_sidecar_sid_none", "sidecar", lambda r: r["source_refs"]["volume_basis"]["components"][1]["ref"].__setitem__("source_id", None)),
        ("n2_sidecar_sid_del", "sidecar", lambda r: r["source_refs"]["volume_basis"]["components"][1]["ref"].pop("source_id", None)),
        ("n2_qrec_sid_other", "qrec", lambda q: q["detail"]["source_refs"]["volume_basis"]["components"][1]["ref"].__setitem__("source_id", "other-source")),
        ("n2_qrec_sid_none", "qrec", lambda q: q["detail"]["source_refs"]["volume_basis"]["components"][1]["ref"].__setitem__("source_id", None)),
        ("n2_qrec_sid_del", "qrec", lambda q: q["detail"]["source_refs"]["volume_basis"]["components"][1]["ref"].pop("source_id", None)),
    ]
    for tag, target_kind, mut_fn in n2_cases:
        cdir = tmp_path / f"r25_{tag}"
        shutil.copytree(base_ok, cdir)
        (_mutate_sidecar if target_kind == "sidecar" else _mutate_qrec)(cdir, day13, sym, mut_fn)
        cx, rx = _run_cli(cdir)
        assert cx == 1 and rx["verdict"] == "unproven", (tag, rx)
        sx = rx["checks"]["sessions"]
        assert sx["session_count"] == 19 and day13 not in sx["sessions"], (tag, sx)
        assert any(
            b.get("date") == day13 and b.get("symbol") == sym and b.get("reason") == "readmit_quarantine_binding_mismatch"
            for b in sx["rejected_symbol_days"]
        ), (tag, sx["rejected_symbol_days"])

    # N3: unavailable quarantine source_id mismatches (sidecar, qrec, and intra-quarantine duplicate line_sha256)
    n3_cases = [
        ("n3_u_sidecar_other", "sidecar", lambda r: r["source_refs"]["volume_basis"]["components"][1]["ref"].__setitem__("source_id", "other-source")),
        ("n3_u_sidecar_none", "sidecar", lambda r: r["source_refs"]["volume_basis"]["components"][1]["ref"].__setitem__("source_id", None)),
        ("n3_u_sidecar_del", "sidecar", lambda r: r["source_refs"]["volume_basis"]["components"][1]["ref"].pop("source_id", None)),
        ("n3_u_qrec_other", "qrec", lambda q: q["detail"]["source_refs"]["volume_basis"]["components"][1]["ref"].__setitem__("source_id", "other-source")),
        ("n3_u_qrec_none", "qrec", lambda q: q["detail"]["source_refs"]["volume_basis"]["components"][1]["ref"].__setitem__("source_id", None)),
        ("n3_u_qrec_del", "qrec", lambda q: q["detail"]["source_refs"]["volume_basis"]["components"][1]["ref"].pop("source_id", None)),
    ]
    for tag, target_kind, mut_fn in n3_cases:
        cdir = tmp_path / f"r25_{tag}"
        shutil.copytree(base_unavail, cdir)
        (_mutate_sidecar if target_kind == "sidecar" else _mutate_qrec)(cdir, day13, sym, mut_fn)
        cx, rx = _run_cli(cdir)
        assert cx == 1 and rx["verdict"] == "unproven", (tag, rx)
        sx = rx["checks"]["sessions"]
        assert sx["session_count"] == 19 and day13 not in sx["sessions"], (tag, sx)
        assert any(
            b.get("date") == day13 and b.get("symbol") == sym and b.get("reason") == "readmit_quarantine_binding_mismatch"
            for b in sx["rejected_symbol_days"]
        ), (tag, sx["rejected_symbol_days"])

    # N3b: duplicate line_sha256 inside unavailable quarantine with differing source_id
    neg3b = tmp_path / "r25_neg3b_u_dup_sha_sid"
    shutil.copytree(base_unavail, neg3b)

    def _dup_u_diff_sid(q):
        c0 = copy.deepcopy(q["detail"]["source_refs"]["volume_basis"]["components"][0])
        c0["ref"]["source_id"] = "other-source"
        q["detail"]["source_refs"]["volume_basis"]["components"][1] = c0

    _mutate_qrec(neg3b, day13, sym, _dup_u_diff_sid)
    c3b, r3b = _run_cli(neg3b)
    assert c3b == 1 and r3b["verdict"] == "unproven" and r3b["checks"]["sessions"]["session_count"] == 19, r3b
    assert any(
        b.get("date") == day13 and b.get("symbol") == sym and b.get("reason") == "readmit_quarantine_binding_mismatch"
        for b in r3b["checks"]["sessions"]["rejected_symbol_days"]
    ), r3b["checks"]["sessions"]["rejected_symbol_days"]

    # N4 (Codex exact repro #2): replace components[1].ref.line_sha256 with 2330/2026-11-11 official line_sha256
    t_off_sha = json.loads((base_ok / RECDIR / T / f"{SYMBOL}.json").read_text(encoding="utf-8"))["source_refs"]["official"]["line_sha256"]
    for label, src_dir, target_kind, mut_fn in [
        ("n4a_ok_sidecar", base_ok, "sidecar",
         lambda r: r["source_refs"]["volume_basis"]["components"][1]["ref"].__setitem__("line_sha256", t_off_sha)),
        ("n4b_ok_qrec", base_ok, "qrec",
         lambda q: q["detail"]["source_refs"]["volume_basis"]["components"][1]["ref"].__setitem__("line_sha256", t_off_sha)),
        ("n4c_unavail_qrec", base_unavail, "qrec",
         lambda q: q["detail"]["source_refs"]["volume_basis"]["components"][1]["ref"].__setitem__("line_sha256", t_off_sha)),
    ]:
        cdir = tmp_path / f"r25_{label}"
        shutil.copytree(src_dir, cdir)
        (_mutate_sidecar if target_kind == "sidecar" else _mutate_qrec)(cdir, day13, sym, mut_fn)
        runner = _run_subprocess_cli if label == "n4a_ok_sidecar" else _run_cli
        cx, rx = runner(cdir)
        assert cx == 1 and rx["verdict"] == "unproven", (label, rx)
        sx = rx["checks"]["sessions"]
        assert sx["session_count"] == 18, (label, sx)
        assert T not in sx["sessions"] and day13 not in sx["sessions"], (label, sx["sessions"])
        assert any(b.get("date") == T and b.get("symbol") == SYMBOL and b.get("reason") == "official_source_ref_conflict"
                   for b in sx["rejected_symbol_days"]), (label, sx["rejected_symbol_days"])
        assert any(b.get("date") == day13 and b.get("symbol") == sym and b.get("reason") == "official_source_ref_conflict"
                   for b in sx["rejected_symbol_days"]), (label, sx["rejected_symbol_days"])
        assert any(b.get("date") == day13 and b.get("symbol") == sym and b.get("quarantine") is True
                   for b in sx["rejected_symbol_days"]), (label, sx["rejected_symbol_days"])
        assert rx["checks"]["chain:c1"]["status"] == "unproven", (label, rx["checks"]["chain:c1"])
        assert rx["checks"]["chain:c1"]["reason"] == "official_source_ref_conflict", (label, rx["checks"]["chain:c1"])

    # N5: same-day official vs component collision (2603/2026-11-13 sidecar components[1] uses own official line_sha256)
    neg5 = tmp_path / "r25_neg5_same_day_off_comp"
    shutil.copytree(base_ok, neg5)
    own_off_sha = json.loads((neg5 / RECDIR / day13 / f"{sym}.json").read_text(encoding="utf-8"))["source_refs"]["official"]["line_sha256"]
    _mutate_sidecar(
        neg5, day13, sym,
        lambda r: r["source_refs"]["volume_basis"]["components"][1]["ref"].__setitem__("line_sha256", own_off_sha),
    )
    cn5, rn5 = _run_cli(neg5)
    assert cn5 == 1 and rn5["verdict"] == "unproven", rn5
    sn5 = rn5["checks"]["sessions"]
    assert sn5["session_count"] == 19 and day13 not in sn5["sessions"], sn5
    assert any(
        b.get("date") == day13 and b.get("symbol") == sym and b.get("reason") == "official_source_ref_conflict"
        for b in sn5["rejected_symbol_days"]
    ), sn5["rejected_symbol_days"]

    # N6: cross-day & cross-symbol component hash reuse -> volume_basis_source_ref_conflict
    def _add_normal_day12(case_dir, target_sym):
        d12_ts = datetime.fromisoformat(f"{day12}T09:00:00+00:00")
        st12 = IntradayStore(case_dir / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=lambda: d12_ts)
        rows12 = [{**b, "fetched_at": f"{day12}T08:00:00Z"} for b in bars(target_sym, day12)]
        st12.put_symbol_day(target_sym, day12, rows12, raw_envelope=raw_kbar_envelope(target_sym, day12, fetched=f"{day12}T08:00:00Z"))
        c12 = _write_comp_lines(
            tmp_path / f"r25_snap12_{target_sym}_{case_dir.name}",
            target_sym,
            day12,
            [(cat, 1, f"twse-{cat}") for cat in CFG.volume_component_categories],
            f"{day12}T08:00:00Z",
        )
        assert reconcile_symbol_day(
            st12, OfficialDaily([_official_for(target_sym, day12)], [day12], c12),
            target_sym, day12, CFG, clock=lambda: d12_ts,
        ).outcome == "pass"
        return c12

    for label, src_dir, target_kind in [
        ("n6a_cross_day_ok_sidecar", base_ok, "sidecar"),
        ("n6b_cross_day_ok_qrec", base_ok, "qrec"),
        ("n6c_cross_day_unavail_qrec", base_unavail, "qrec"),
    ]:
        cdir = tmp_path / f"r25_{label}"
        shutil.copytree(src_dir, cdir)
        _drop_base_sessions(cdir, days=("2026-10-15",))
        c12 = _add_normal_day12(cdir, sym)
        d12_comp1_sha = c12[1].ref["line_sha256"]
        if target_kind == "sidecar":
            _mutate_sidecar(cdir, day13, sym,
                            lambda r, s=d12_comp1_sha: r["source_refs"]["volume_basis"]["components"][1]["ref"].__setitem__("line_sha256", s))
        else:
            _mutate_qrec(cdir, day13, sym,
                         lambda q, s=d12_comp1_sha: q["detail"]["source_refs"]["volume_basis"]["components"][1]["ref"].__setitem__("line_sha256", s))
        cx, rx = _run_cli(cdir)
        assert cx == 1 and rx["verdict"] == "unproven", (label, rx)
        sx = rx["checks"]["sessions"]
        assert sx["session_count"] == 18 and day12 not in sx["sessions"] and day13 not in sx["sessions"], (label, sx)
        assert any(b.get("date") == day12 and b.get("symbol") == sym and b.get("reason") == "volume_basis_source_ref_conflict"
                   for b in sx["rejected_symbol_days"]), (label, sx["rejected_symbol_days"])
        assert any(b.get("date") == day13 and b.get("symbol") == sym and b.get("reason") == "volume_basis_source_ref_conflict"
                   for b in sx["rejected_symbol_days"]), (label, sx["rejected_symbol_days"])

    # N6d: cross-symbol component hash reuse (2330/2026-11-12 borrows 2603/2026-11-12 component line_sha256)
    neg6d = tmp_path / "r25_n6d_cross_symbol"
    shutil.copytree(base_ok, neg6d)
    _drop_base_sessions(neg6d, days=("2026-10-15",))
    c12_2603 = _add_normal_day12(neg6d, sym)
    _add_normal_day12(neg6d, "2330")
    _mutate_sidecar(
        neg6d, day12, "2330",
        lambda r, s=c12_2603[1].ref["line_sha256"]: r["source_refs"]["volume_basis"]["components"][1]["ref"].__setitem__("line_sha256", s),
    )
    c6d, r6d = _run_cli(neg6d)
    assert c6d == 1 and r6d["verdict"] == "unproven", r6d
    s6d = r6d["checks"]["sessions"]
    assert day12 not in s6d["sessions"], s6d["sessions"]
    assert any(b.get("date") == day12 and b.get("symbol") == "2330" and b.get("reason") == "volume_basis_source_ref_conflict"
               for b in s6d["rejected_symbol_days"]), s6d["rejected_symbol_days"]
    assert any(b.get("date") == day12 and b.get("symbol") == sym and b.get("reason") == "volume_basis_source_ref_conflict"
               for b in s6d["rejected_symbol_days"]), s6d["rejected_symbol_days"]

    # N7: unresolved 2317/2026-10-12 quarantine detail volume_basis borrowing official or component hash
    comp1_sha = q_ok_comps[1].ref["line_sha256"]
    for label, borrowed_sha, want_reason, peer_day, peer_sym in [
        ("n7a_unres_q_official", t_off_sha, "official_source_ref_conflict", T, SYMBOL),
        ("n7b_unres_q_component", comp1_sha, "volume_basis_source_ref_conflict", day13, sym),
    ]:
        cdir = tmp_path / f"r25_{label}"
        shutil.copytree(base_ok, cdir)

        def _inject_q_comp(q, s=borrowed_sha):
            q["detail"]["source_refs"]["volume_basis"]["components"] = [{
                "category": "afterhours_odd",
                "shares": "1",
                "unit": "shares",
                "market": "TWSE",
                "available_at": "2026-10-12T08:00:00Z",
                "ref": {
                    "path": "2026-10-12.jsonl",
                    "line": 1,
                    "line_sha256": s,
                    "source_id": "twse-afterhours_odd",
                },
            }]

        _mutate_qrec(cdir, "2026-10-12", "2317", _inject_q_comp)
        cx, rx = _run_cli(cdir)
        assert cx == 1 and rx["verdict"] == "unproven", (label, rx)
        sx = rx["checks"]["sessions"]
        assert not any(q.get("date") == "2026-10-12" and q.get("symbol") == "2317" for q in sx["quarantined"]), (label, sx["quarantined"])
        assert any(
            b.get("date") == "2026-10-12" and b.get("symbol") == "2317"
            and b.get("reason") == want_reason and b.get("quarantine") is True
            for b in sx["rejected_symbol_days"]
        ), (label, sx["rejected_symbol_days"])
        assert any(
            b.get("date") == peer_day and b.get("symbol") == peer_sym and b.get("reason") == want_reason
            for b in sx["rejected_symbol_days"]
        ), (label, sx["rejected_symbol_days"])

    # N8: malformed component ref (invalid source_id, extra unknown key, non-.jsonl path)
    n8_cases = [
        ("n8_sid_empty", lambda ref: ref.__setitem__("source_id", "")),
        ("n8_sid_blank", lambda ref: ref.__setitem__("source_id", "   ")),
        ("n8_sid_padded", lambda ref: ref.__setitem__("source_id", " twse-afterhours_odd ")),
        ("n8_sid_int", lambda ref: ref.__setitem__("source_id", 123)),
        ("n8_extra_key", lambda ref: ref.__setitem__("reader", "daily_bars")),
        ("n8_non_jsonl", lambda ref: ref.__setitem__("path", "2026-11-13.csv")),
    ]
    for label, ref_mut in n8_cases:
        cdir = tmp_path / f"r25_{label}"
        shutil.copytree(base_ok, cdir)
        _mutate_sidecar(cdir, day13, sym, lambda r, fn=ref_mut: fn(r["source_refs"]["volume_basis"]["components"][1]["ref"]))
        cx, rx = _run_cli(cdir)
        assert cx == 1 and rx["verdict"] == "unproven", (label, rx)
        assert rx["checks"]["sessions"]["session_count"] == 19, (label, rx["checks"]["sessions"])


# ------------------------------------------------------------------ Review Round 26 CLI Regressions
def test_round26_release_binding_effective_at_lifecycle_cli(tmp_path):
    import shutil
    from acceptance.test_intraday_hosted import build
    from services.execution.lean_runtime.paper_signal_producer import PaperSignalProducer

    base_dir = tmp_path / "r26_base"
    build(base_dir)
    make_pcb_only(base_dir)
    rebind_native_lifecycle(base_dir, release_persona_top=None, release_persona_meta="persona-A")
    edit(
        base_dir / "live_intraday.json",
        observation={**LIVE_OBS, "persona_id": "persona-A", "persona_capital_binding_id": "pcb-A"},
    )

    def _run_with_release(tag, *, mutator=None, with_c2=False):
        case_dir = tmp_path / f"r26_{tag}"
        shutil.copytree(base_dir, case_dir)
        if with_c2:
            _add_native_pcb_only_chain(case_dir, "c2", binding_id="bind-9", pcb_id="pcb-Z", persona_id="persona-Z")
        if mutator is not None:
            def _update_settlement(s):
                rel = PaperSignalProducer._lifecycle_binding(s["release_binding"])
                mutator(rel)
                s["release_binding"] = rel
            chain_edit(case_dir, "settlement.json", _update_settlement)
        return _run_cli(case_dir)

    # Positive cases: optional effective_at omitted or <= graded_at (2026-11-11T18:00:00+08:00)
    pos_cases = [
        ("pos_omitted", None),
        ("pos_eq_retired", lambda r: r.__setitem__("effective_at", "2026-11-11T09:30:00+08:00")),
        ("pos_utc_equiv", lambda r: r.__setitem__("effective_at", "2026-11-11T01:30:00Z")),
        ("pos_before_cutover", lambda r: r.__setitem__("effective_at", "2026-11-11T09:29:59+08:00")),
        ("pos_eq_graded", lambda r: r.__setitem__("effective_at", "2026-11-11T18:00:00+08:00")),
    ]
    for tag, mut in pos_cases:
        code, rep = _run_with_release(tag, mutator=mut)
        assert code == 0 and rep["verdict"] == "passed", (tag, rep)
        assert rep["checks"]["sessions"]["session_count"] >= 20, (tag, rep["checks"]["sessions"])
        assert rep["checks"]["chain:c1"]["status"] == "passed", (tag, rep["checks"]["chain:c1"])
        assert rep["checks"]["live_intraday"]["status"] == "passed", (tag, rep["checks"]["live_intraday"])

    # Negative cases: future/after-grading, invalid formats, metadata conflict, and multi-chain isolation
    neg_cases = [
        ("neg_2099", lambda r: r.__setitem__("effective_at", "2099-01-01T00:00:00+08:00"), "release_binding_effective_after_grading"),
        ("neg_1s_after_graded", lambda r: r.__setitem__("effective_at", "2026-11-11T18:00:01+08:00"), "release_binding_effective_after_grading"),
        ("neg_not_ts", lambda r: r.__setitem__("effective_at", "not-a-timestamp"), "invalid_or_missing_time"),
        ("neg_none", lambda r: r.__setitem__("effective_at", None), "invalid_or_missing_time"),
        ("neg_empty", lambda r: r.__setitem__("effective_at", ""), "invalid_or_missing_time"),
        ("neg_blank", lambda r: r.__setitem__("effective_at", "   "), "invalid_or_missing_time"),
        ("neg_padded", lambda r: r.__setitem__("effective_at", " 2026-11-11T09:30:00+08:00 "), "invalid_or_missing_time"),
        ("neg_naive", lambda r: r.__setitem__("effective_at", "2026-11-11T09:30:00"), "invalid_or_missing_time"),
        ("neg_date_only", lambda r: r.__setitem__("effective_at", "2026-11-11"), "invalid_or_missing_time"),
        ("neg_int", lambda r: r.__setitem__("effective_at", 12345), "invalid_or_missing_time"),
        ("neg_bool", lambda r: r.__setitem__("effective_at", True), "invalid_or_missing_time"),
        ("neg_meta_2099", lambda r: r["metadata"].__setitem__("effective_at", "2099-01-01T00:00:00+08:00"), "release_binding_effective_after_grading"),
        ("neg_meta_invalid", lambda r: r["metadata"].__setitem__("effective_at", "not-a-timestamp"), "invalid_or_missing_time"),
        (
            "neg_top_meta_conflict",
            lambda r: (
                r.__setitem__("effective_at", "2026-11-11T09:30:00+08:00"),
                r["metadata"].__setitem__("effective_at", "2026-11-11T09:31:00+08:00"),
            ),
            "release_binding_conflict",
        ),
    ]
    for tag, mut, want_reason in neg_cases:
        code, rep = _run_with_release(tag, mutator=mut)
        assert code == 1 and rep["verdict"] == "unproven", (tag, rep)
        assert rep["checks"]["chain:c1"]["status"] == "unproven", (tag, rep["checks"]["chain:c1"])
        assert rep["checks"]["chain:c1"]["reason"] == want_reason, (tag, rep["checks"]["chain:c1"])
        assert rep["checks"]["chain"]["status"] == "unproven", (tag, rep["checks"]["chain"])
        assert rep["checks"]["live_intraday"]["status"] == "unproven", (tag, rep["checks"]["live_intraday"])
        assert rep["checks"]["live_intraday"]["reason"] == "live_observation_not_traceable", (tag, rep["checks"]["live_intraday"])

    # Multi-chain isolation: unrelated passing c2 cannot let failed c1 supply live traceability
    code, rep = _run_with_release(
        "neg_multichain_isolation",
        mutator=lambda r: r.__setitem__("effective_at", "2099-01-01T00:00:00+08:00"),
        with_c2=True,
    )
    assert code == 1 and rep["verdict"] == "unproven", rep
    assert rep["checks"]["chain:c2"]["status"] == "passed", rep["checks"]["chain:c2"]
    assert rep["checks"]["chain:c1"]["status"] == "unproven", rep["checks"]["chain:c1"]
    assert rep["checks"]["chain:c1"]["reason"] == "release_binding_effective_after_grading", rep["checks"]["chain:c1"]
    assert rep["checks"]["live_intraday"]["status"] == "unproven", rep["checks"]["live_intraday"]
    assert rep["checks"]["live_intraday"]["reason"] == "live_observation_not_traceable", rep["checks"]["live_intraday"]


def test_rejudged_closing_report_resolution_accepted_and_tampering_or_waiver_refused(root, tmp_path):
    """Real 2026-12-21 shape quarantined under legacy official_total, re-judged once with immutable
    originals and embedded quarantine_resolution: probe accepts it and refuses tampering/waivers."""
    import hashlib
    import shutil
    from decimal import Decimal

    from services.source_ingestion.connectors.finmind_taiwan import FinMindTaiwanKBarAdapter
    from services.source_ingestion.intraday_reconcile import (
        BASIS_OFFICIAL_TOTAL,
        KIND_REJUDGEMENT_FAILED,
        REJUDGE_FAIL_RESOLUTION,
        REJUDGE_RESOLUTION,
        ClosingReportRow,
        record_path,
        rejudge_quarantined_symbol_day,
    )

    def _edit_json(path, fn):
        obj = json.loads(path.read_text(encoding="utf-8"))
        fn(obj)
        path.write_text(json.dumps(obj, sort_keys=True) + "\n", encoding="utf-8")

    day = "2026-12-21"
    sym = "2330"
    total_lots = 25_754  # real 2026-12-21 2330 minute total: 25,754,000 shares
    min_shares = Decimal(total_lots * 1000)
    off_shares = Decimal(28_841_692)  # real 2026-12-21 2330 official total (-10.7%)
    base_lot, rem = divmod(total_lots, 271)
    fetched = f"{day}T08:00:00Z"
    q_ts = datetime.fromisoformat(f"{day}T09:00:00+00:00")
    rj_ts = datetime.fromisoformat("2026-12-22T17:00:00+00:00")
    eval_now = datetime.fromisoformat("2026-12-22T18:00:00+00:00")

    raw_rows = []
    for i in range(271):
        hh, mm = divmod(9 * 60 + i, 60)
        raw_rows.append({
            "stock_id": sym, "date": day, "minute": f"{hh:02d}:{mm:02d}:00",
            "open": 100.0 if i == 0 else 102.0,
            "high": 105.0 if i == 5 else 102.0,
            "low": 99.0 if i == 7 else 102.0,
            "close": 104.0 if i == 270 else 102.0,
            "volume": base_lot + (1 if i < rem else 0),
        })
    adapter = FinMindTaiwanKBarAdapter()
    norm = adapter.normalize_kbar_payload(raw_rows, symbol=sym, session_date=day, fetched_at=fetched)
    envelope = {
        "dataset": "TaiwanStockKBar", "symbol": sym, "session_date": day,
        "fetched_at": fetched, "response_content_hash": norm.response_content_hash,
        "raw_row_count": norm.raw_row_count, "kept_bars": norm.kept_bars,
        "dropped_outside_session": norm.dropped_outside_session,
        "dropped_malformed": norm.dropped_malformed,
        "quota_meta": {"fetched_at": fetched},
        "raw_rows": [dict(r) for r in norm.raw_rows],
    }
    norm_rows = [dict(r.metadata["normalized_row"]) for r in norm.records]

    store_dir = tmp_path / "base_store"
    shutil.copytree(root / "store", store_dir)
    store = IntradayStore(store_dir, usage_fn=lambda _: SimpleNamespace(free=10**13), clock=lambda: q_ts)
    store.put_symbol_day(sym, day, norm_rows, raw_envelope=envelope)

    off_sha = hashlib.sha256(f"off-{sym}-{day}".encode()).hexdigest()
    cr_sha = hashlib.sha256(f"cr-{sym}-{day}".encode()).hexdigest()
    off_row = OfficialRow(
        sym, day, Decimal("100.0"), Decimal("105.0"), Decimal("99.0"), Decimal("104.0"), off_shares,
        datetime.fromisoformat(f"{day}T06:30:00+00:00"),
        {"path": f"date={day}/official.jsonl", "line": 1, "line_sha256": off_sha, "source_id": "tw-official"},
        market="TWSE", market_claims=("TWSE",),
    )
    legacy_cfg = CFG.__class__(**{**CFG.__dict__, "volume_basis": BASIS_OFFICIAL_TOTAL, "volume_basis_effective_from": None})
    q_res = reconcile_symbol_day(store, OfficialDaily([off_row], [day]), sym, day, legacy_cfg, clock=lambda: q_ts)
    assert q_res.outcome == "fail" and q_res.reason == "volume_outside_tolerance"

    # Snapshot immutable originals before re-judgement.
    immut = {
        "q": store.quarantine_path(sym, day).read_bytes(),
        "shard": store.shard_path(sym, day).read_bytes(),
        "raw": store.raw_path(sym, day).read_bytes(),
        "manifest": store.manifest_path(day).read_bytes(),
    }

    cr_row = ClosingReportRow(
        symbol=sym, date=day, volume=min_shares, market="TWSE",
        available_at=datetime.fromisoformat(f"{day}T06:40:00+00:00"),
        captured_at=datetime.fromisoformat(f"{day}T06:40:00+00:00"),
        ref={
            "path": f"date={day}/collector.jsonl", "line": 1, "line_sha256": cr_sha,
            "source_id": f"collector:collector-tw-twse-price-history:{sym}:{day}",
            "collector_source_id": "collector-tw-twse-price-history",
            "exchange_endpoint": "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date=20261221",
            "bundle_sha256": "a" * 64,
            "bundle_run_id": f"close-{day}-1440",
        },
        market_claims=("TWSE",),
        bundle_run_id=f"close-{day}-1440",
    )
    evening_row = ClosingReportRow(
        symbol=sym, date=day, volume=off_shares, market="TWSE",
        available_at=datetime.fromisoformat(f"{day}T12:17:00+00:00"),
        captured_at=datetime.fromisoformat(f"{day}T12:17:00+00:00"),
        ref={
            "path": f"date={day}/collector.jsonl", "line": 2,
            "line_sha256": hashlib.sha256(f"ev-{sym}-{day}".encode()).hexdigest(),
            "source_id": f"collector:collector-tw-twse-price-history:{sym}:{day}:ev",
            "collector_source_id": "collector-tw-twse-price-history",
            "exchange_endpoint": "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date=20261221",
            "bundle_sha256": "e" * 64,
            "bundle_run_id": f"run-{day}T121700Z",
        },
        market_claims=("TWSE",),
        bundle_run_id=f"run-{day}T121700Z",
    )
    rj_res = rejudge_quarantined_symbol_day(
        store, OfficialDaily([off_row], [day], closing_reports=[cr_row, evening_row]), sym, day, CFG, clock=lambda: rj_ts
    )
    assert rj_res.outcome == "pass"
    assert store.quarantine_path(sym, day).read_bytes() == immut["q"]
    assert store.shard_path(sym, day).read_bytes() == immut["shard"]
    assert store.raw_path(sym, day).read_bytes() == immut["raw"]
    assert store.manifest_path(day).read_bytes() == immut["manifest"]

    sessions = probe.check_sessions(store_dir, eval_now)
    assert day in sessions["sessions"], sessions["rejected_symbol_days"]
    assert {"date": day, "symbol": sym, "resolution": REJUDGE_RESOLUTION} in sessions["readmitted"]
    assert not any(b.get("date") == day for b in sessions["rejected_symbol_days"])

    def _run_mut(tag, fn):
        cdir = tmp_path / f"mut_{tag}"
        shutil.copytree(store_dir, cdir)
        fn(cdir)
        return probe.check_sessions(cdir, eval_now)

    def _edit_res(cdir, fn):
        _edit_json(cdir / "normalized" / "tw_price_1m_reconciled" / day / f"{sym}.json", lambda o: fn(o["quarantine_resolution"]))

    neg_cases = [
        ("missing_resolution", lambda d: _edit_json(d / "normalized" / "tw_price_1m_reconciled" / day / f"{sym}.json", lambda o: o.pop("quarantine_resolution")), "readmit_quarantine_binding_mismatch"),
        ("tampered_qrec", lambda d: _edit_json(d / "normalized" / "tw_price_1m_quarantine" / day / f"{sym}.json", lambda o: o.__setitem__("reason", "reconciliation_fail")), "readmit_quarantine_binding_mismatch"),
        ("qrec_resolved_set", lambda d: _edit_json(d / "normalized" / "tw_price_1m_quarantine" / day / f"{sym}.json", lambda o: o.__setitem__("resolved_at", "2026-12-22T15:00:00Z")), "readmit_quarantine_binding_mismatch"),
        ("tampered_decision_date", lambda d: _edit_res(d, lambda o: o["basis_change"].__setitem__("decision_date", "2026-01-01")), "readmit_quarantine_binding_mismatch"),
        ("res_waived_true", lambda d: _edit_res(d, lambda o: o.__setitem__("waived", True)), "waived_not_evidence"),
        ("res_operator_waiver", lambda d: _edit_res(d, lambda o: o.__setitem__("resolution", "operator_waiver: manual")), "waived_not_evidence"),
        ("basis_switched_official", lambda d: _edit_json(d / "normalized" / "tw_price_1m_reconciled" / day / f"{sym}.json", lambda o: o["source_refs"]["volume_basis"].__setitem__("basis", BASIS_OFFICIAL_TOTAL)), "volume_basis_invalid"),
        ("next_day_capture", lambda d: _edit_json(d / "normalized" / "tw_price_1m_reconciled" / day / f"{sym}.json", lambda o: o["source_refs"]["volume_basis"].update(closing_report_captured_at="2026-12-22T02:00:00Z", closing_report_available_at="2026-12-22T02:00:00Z")), "closing_report_not_same_day"),
        ("missing_bundle_run_id", lambda d: _edit_json(d / "normalized" / "tw_price_1m_reconciled" / day / f"{sym}.json", lambda o: o["source_refs"]["volume_basis"]["closing_report_ref"].pop("bundle_run_id")), "missing_native_source_refs"),
        ("evening_bundle_run_id", lambda d: _edit_json(d / "normalized" / "tw_price_1m_reconciled" / day / f"{sym}.json", lambda o: o["source_refs"]["volume_basis"]["closing_report_ref"].__setitem__("bundle_run_id", f"run-{day}T121700Z")), "closing_report_not_close_capture"),
        ("wrong_date_bundle_run_id", lambda d: _edit_json(d / "normalized" / "tw_price_1m_reconciled" / day / f"{sym}.json", lambda o: o["source_refs"]["volume_basis"]["closing_report_ref"].__setitem__("bundle_run_id", "close-2026-12-20-1440")), "closing_report_not_close_capture"),
    ]
    for tag, fn, want_reason in neg_cases:
        out = _run_mut(tag, fn)
        assert day not in out["sessions"], (tag, out)
        reasons = {b["reason"] for b in out["rejected_symbol_days"] if b.get("date") == day}
        assert want_reason in reasons, (tag, out["rejected_symbol_days"])

    # Also verify a rejudge-fail record remains counted as quarantined, never readmitted/passed.
    fail_dir = tmp_path / "fail_case"
    shutil.copytree(root / "store", fail_dir)
    f_store = IntradayStore(fail_dir, usage_fn=lambda _: SimpleNamespace(free=10**13), clock=lambda: q_ts)
    f_store.put_symbol_day(sym, day, norm_rows, raw_envelope=envelope)
    reconcile_symbol_day(f_store, OfficialDaily([off_row], [day]), sym, day, legacy_cfg, clock=lambda: q_ts)
    bad_cr = ClosingReportRow(
        symbol=sym, date=day, volume=Decimal(20_000_000), market="TWSE",
        available_at=datetime.fromisoformat(f"{day}T06:40:00+00:00"),
        captured_at=datetime.fromisoformat(f"{day}T06:40:00+00:00"),
        ref=cr_row.ref, market_claims=("TWSE",), bundle_run_id=f"close-{day}-1440",
    )
    f_rj = rejudge_quarantined_symbol_day(
        f_store, OfficialDaily([off_row], [day], closing_reports=[bad_cr]), sym, day, CFG, clock=lambda: rj_ts
    )
    assert f_rj.outcome == "fail"
    f_rec_path = record_path(f_store, sym, day)
    f_rec = json.loads(f_rec_path.read_text(encoding="utf-8"))
    assert f_rec["kind"] == KIND_REJUDGEMENT_FAILED
    assert f_rec["quarantine_resolution"]["resolution"] == REJUDGE_FAIL_RESOLUTION
    f_out = probe.check_sessions(fail_dir, eval_now)
    assert day not in f_out["sessions"]
    assert any(q["date"] == day and q["symbol"] == sym for q in f_out["quarantined"])
    assert not any(r["date"] == day and r["symbol"] == sym for r in f_out["readmitted"])

    # Negative: orphan rejudgement_failed record (quarantine JSON missing) is rejected.
    orphan_dir = tmp_path / "fail_orphan"
    shutil.copytree(fail_dir, orphan_dir)
    (orphan_dir / "normalized" / "tw_price_1m_quarantine" / day / f"{sym}.json").unlink()
    o_out = probe.check_sessions(orphan_dir, eval_now)
    assert day not in o_out["sessions"]
    assert any(b.get("date") == day and b["reason"] == "readmit_quarantine_binding_mismatch" for b in o_out["rejected_symbol_days"])

    # Negative: waived=True on rejudgement_failed record is refused as waived_not_evidence.
    waived_dir = tmp_path / "fail_waived"
    shutil.copytree(fail_dir, waived_dir)
    _edit_json(waived_dir / "normalized" / "tw_price_1m_reconciled" / day / f"{sym}.json", lambda o: o.__setitem__("waived", True))
    w_out = probe.check_sessions(waived_dir, eval_now)
    assert day not in w_out["sessions"]
    assert any(b.get("date") == day and b["reason"] == "waived_not_evidence" for b in w_out["rejected_symbol_days"])
