"""Isolated fixtures built with the real store and reconciler. Nothing here is hosted evidence."""
import json
import shutil
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from acceptance import intraday_hosted as probe
from services.execution.lean_runtime import intraday_settlement as st
from services.execution.lean_runtime.instrument_candidates import is_trading_day
from services.source_ingestion.intraday_reconcile import (
    OfficialDaily, OfficialRow, load_config, read_reconciled_rows, reconcile_symbol_day, record_waiver)
from services.source_ingestion.intraday_store import IntradayStore

CFG = load_config()
SYMBOL = "2330"
D, T = "2026-11-10", "2026-11-11"
HOST, STORE_PATH = "pantheon-dev-deploy", "/mnt/intraday/store"
NOW_TS = datetime(2026, 12, 1, tzinfo=timezone.utc)


def bars(symbol, day):
    rows = []
    for i in range(271):
        h, m = divmod(9 * 60 + i, 60)
        s = f"{day}T{h:02d}:{m:02d}:00+08:00"
        e = (datetime.fromisoformat(s) + timedelta(minutes=1)).isoformat()
        rows.append({"symbol": symbol, "session_date": day, "bar_start": s, "bar_end": e, "open": 100.0,
                     "high": 110.0 if i == 5 else 105.0, "low": 95.0 if i == 7 else 99.0,
                     "close": 104.0 if i == 270 else 100.5, "volume": 100, "fetched_at": f"{day}T08:00:00Z"})
    return rows


def official(symbol, day):
    ref = {"path": "p.jsonl", "line": 1, "line_sha256": f"sha-{symbol}-{day}"}
    return OfficialRow(symbol, day, *(Decimal(str(x)) for x in (100.0, 110.0, 95.0, 104.0, 271 * 100 * 1000)),
                       datetime.fromisoformat(f"{day}T06:30:00+00:00"), ref)


def add_day(store, symbol, day, *, quarantine=False):
    envelope = {"source": "kbar", "response_content_hash": f"raw-{symbol}-{day}", "raw_rows": bars(symbol, day)[:2]}
    store.put_symbol_day(symbol, day, bars(symbol, day), raw_envelope=envelope)
    now = datetime.fromisoformat(f"{day}T09:00:00+00:00")
    row = official(symbol, day)
    if quarantine:
        row = OfficialRow(symbol, day, row.open, row.high, row.low, Decimal(120), row.volume, row.available_at, row.ref)
    return reconcile_symbol_day(store, OfficialDaily([row], [day]), symbol, day, CFG, clock=lambda: now)


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def build(root):
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13))
    days, day = [], date(2026, 10, 12)
    while len(days) < 20:
        if is_trading_day(day):
            days.append(day.isoformat())
        day += timedelta(days=1)
    for d in days:
        add_day(store, SYMBOL, d)
    for d in (D, T):
        for sym in (SYMBOL,):
            if d not in days:
                add_day(store, sym, d)
    add_day(store, "2317", days[0], quarantine=True)
    write(root / "identity" / "deployment.json", {"schemaVersion": 1, "app": "execute-plans", "repository": "ajoe734/execute-plans",
                                                  "sourceBranch": "dev", "deploymentState": "accepted", "bffCommitEvidence": True,
                                                  "bffCommit": "b" * 40, "frontendSha": "f" * 40})
    write(root / "identity" / "version.json", {"source_commit_sha": "b" * 40})
    write(root / "mount.json", {"df_source": "/dev/sdb", "df_mount": "/mnt/intraday", "hostname": HOST,
                                "path": STORE_PATH, "measured_at": "2026-11-30T00:00:00Z",
                                "df_size_bytes": 100 * 10**9, "df_avail_bytes": 60 * 10**9})
    d_rows = read_reconciled_rows(store, SYMBOL, D)
    last = d_rows[-1]
    plan = st.plan_next_session_decision(event_time=last["bar_end"], bar_availability_ts=last["bar_availability_ts"],
                                         decision_time="2026-11-10T18:00:00+08:00", bar_frequency="1m", horizon_bars=5)
    pending = st.pending_record(plan, decision_id="dec-1", symbol=SYMBOL, direction="LONG")
    out = {"decision_id": "dec-1", "symbol": SYMBOL, "tenant_id": "tenant-A", "timestamp": plan.decision_time,
           "metadata": {"tenant_id": "tenant-A", "persona_id": "persona-A", "market_input_bar_frequency": "1m"}}
    pending = {**pending, "binding_id": "bind-1", "decision_out": out}
    t_rows = read_reconciled_rows(store, SYMBOL, T)
    settled = st.settle(pending, t_rows, now="2026-11-11T18:00:00+08:00")
    graded = st.grade(settled, t_rows, now="2026-11-11T18:00:00+08:00")
    chain = root / "chains" / "c1"
    write(chain / "decision.json", {"decision_id": "dec-1", "symbol": SYMBOL, "tenant_id": "tenant-A",
                                    "timestamp": plan.decision_time,
                                    "metadata": {"tenant_id": "tenant-A", "persona_id": "persona-A", "market_input_bar_frequency": "1m"}})
    write(chain / "pending.json", pending)
    write(chain / "settlement.json", settled)
    write(chain / "grade.json", graded)
    write(root / "live_intraday.json", {"reason": "no_live_intraday_feed", "status": "unavailable",
                                  "decision_time": "2026-11-11T10:00:00+08:00", "fill": None})
    return root


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    return build(tmp_path_factory.mktemp("receipts"))


@pytest.fixture
def root(base, tmp_path):
    target = tmp_path / "r"
    shutil.copytree(base, target)
    return target


def run(root):
    return probe.evaluate(root, now=NOW_TS, expected_host=HOST, expected_store_path=STORE_PATH)


def edit(path, **changes):
    value = json.loads(path.read_text())
    for key, val in changes.items():
        value[key] = val
    write(path, value)
    return value


def test_complete_receipts_pass(root):
    report = run(root)
    assert report["verdict"] == "passed" and report["exit_code"] == 0, report
    assert report["checks"]["sessions"]["session_count"] == 21
    fill = report["checks"]["chain:c1"]
    assert fill["fill_price"] == 100.0 and fill["persona"] == "persona-A"


def test_multiple_symbols_on_one_day_are_one_session(tmp_path):
    store = IntradayStore(tmp_path / "store", usage_fn=lambda p: SimpleNamespace(free=10**13))
    for i in range(25):
        add_day(store, f"{1101 + i}", D)
    out = probe.check_sessions(tmp_path / "store")
    assert out["session_count"] == 1 and out["symbol_days"] == 25
    assert out["session_count"] < probe.MIN_SESSIONS


def test_second_symbol_on_a_counted_date_adds_no_session(root):
    for day in ("2026-10-12", "2026-10-13", "2026-10-14"):
        shutil.rmtree(root / "store" / "normalized" / "tw_price_1m_reconciled" / day)
    add_day(IntradayStore(root / "store"), "2454", "2026-10-15")  # a second symbol adds no date
    report = run(root)
    assert report["checks"]["sessions"]["session_count"] == 18 and report["verdict"] == "unproven"


def test_fill_before_target_day_reconciled_is_rejected(root):
    chain = root / "chains" / "c1"
    settled = json.loads((chain / "settlement.json").read_text())
    settled["fill"]["price_observed_at"] = "2026-11-11T09:00:00+08:00"
    write(chain / "settlement.json", settled)
    report = run(root)
    assert report["checks"]["chain:c1"]["reason"] == "fill_before_target_reconciled" and report["verdict"] == "unproven"


def test_unreconciled_target_day_is_not_fillable(root):
    shutil.rmtree(root / "store" / "normalized" / "tw_price_1m_reconciled" / T)
    report = run(root)
    assert report["checks"]["chain:c1"]["reason"] == "missing_original"
    assert any("reconciliation record 2026-11-11/2330.json" in m for m in report["missing"])


def test_final_state_without_pending_original_is_unproven(root):
    (root / "chains" / "c1" / "pending.json").unlink()
    report = run(root)
    assert report["verdict"] == "unproven" and "c1/pending.json" in report["missing"]


def test_fill_price_must_equal_observed_open(root):
    chain = root / "chains" / "c1"
    settled = json.loads((chain / "settlement.json").read_text())
    settled["fill"]["price"] = 104.0  # the D close, never a fill source
    write(chain / "settlement.json", settled)
    assert run(root)["checks"]["chain:c1"]["reason"] == "fill_price_not_observed_open"


def test_grade_before_horizon_bar_available_is_rejected(root):
    edit(root / "chains" / "c1" / "grade.json", graded_at="2026-11-11T09:02:00+08:00")
    assert run(root)["checks"]["chain:c1"]["reason"] == "graded_before_horizon_available"


@pytest.mark.parametrize("name,field,value,reason", [
    ("settlement.json", "symbol", "2317", "symbol_mismatch"),
    ("grade.json", "decision_id", "dec-other", "decision_id_mismatch"),
])
def test_cross_identity_stitching_is_rejected(root, name, field, value, reason):
    edit(root / "chains" / "c1" / name, **{field: value})
    assert run(root)["checks"]["chain:c1"]["reason"] == reason


def test_missing_persona_identity_is_rejected(root):
    edit(root / "chains" / "c1" / "decision.json", metadata={"tenant_id": "tenant-A"})
    assert run(root)["checks"]["chain:c1"]["reason"] == "missing_persona_identity"


def test_replay_label_is_not_evidence(root):
    edit(root / "chains" / "c1" / "decision.json", metadata={"tenant_id": "tenant-A", "persona_id": "p", "replay": True})
    assert run(root)["checks"]["chain:c1"]["reason"] == "replay_not_evidence"


def test_missing_reconciled_at_is_rejected(root):
    path = root / "store" / "normalized" / "tw_price_1m_reconciled" / "2026-10-13" / (SYMBOL + ".json")
    rec = json.loads(path.read_text())
    rec["reconciled_at"] = None
    write(path, rec)
    report = run(root)
    assert any(b["reason"] == "invalid_or_missing_time" for b in report["checks"]["sessions"]["rejected_symbol_days"])
    assert report["checks"]["sessions"]["session_count"] == 20


def test_waived_day_is_not_counted(root):
    store = IntradayStore(root / "store")
    add_day(store, "2603", "2026-10-14", quarantine=True)
    record_waiver(store, "2603", "2026-10-14", operator="op", reason="vendor gap")
    out = probe.check_sessions(root / "store")
    assert out["waived_symbol_days"] == 1 and "2603" not in str(out["rejected_symbol_days"])


def test_quarantine_without_reason_is_rejected(root):
    for path in (root / "store" / "normalized" / "tw_price_1m_quarantine").glob("*/*.json"):
        edit(path, reason="")
    report = run(root)
    assert report["checks"]["sessions"]["status"] == "unproven" and report["verdict"] == "unproven"


def test_daily_only_rows_are_rejected():
    row = {"replication_eligible": True, "waived": False, "bar_start": "2026-11-10", "bar_end": "2026-11-10",
           "fetched_at": "2026-11-10T08:00:00Z", "reconciled_at": "2026-11-10T09:00:00Z",
           "bar_availability_ts": "2026-11-10T09:00:00Z"}
    with pytest.raises(probe.Unproven) as exc:
        probe.check_row_times([row])
    assert exc.value.code == "daily_only_data"


def test_empty_sample_is_unproven(tmp_path):
    report = probe.evaluate(tmp_path, now=NOW_TS)
    assert report["verdict"] == "unproven" and report["exit_code"] == 1
    assert {"identity/deployment.json", "mount.json", "store/", "chains/<name>/",
            "live_intraday.json"} <= set(report["missing"])


def test_fe_bff_pair_must_match(root):
    edit(root / "identity" / "version.json", source_commit_sha="c" * 40)
    assert run(root)["checks"]["identity"]["reason"] == "fe_bff_pair_mismatch"


def test_mount_capacity_must_be_native(root):
    edit(root / "mount.json", df_avail_bytes=0)
    assert run(root)["checks"]["mount"]["reason"] == "mount_capacity_invalid"


def test_live_intraday_must_be_unavailable(root):
    edit(root / "live_intraday.json", reason="ok")
    assert run(root)["checks"]["live_intraday"]["reason"] == "live_intraday_not_unavailable"


def test_duplicate_json_key_is_rejected(root):
    (root / "mount.json").write_text('{"df_source": "a", "df_source": "b"}')
    assert run(root)["checks"]["mount"]["reason"] == "duplicate_key"


RECON = "tw_price_1m_reconciled"


def test_alias_directory_copy_does_not_add_a_session(root):
    base_dir = root / "store" / "normalized" / RECON
    shutil.rmtree(base_dir / "2026-10-12")
    shutil.copytree(base_dir / "2026-10-13", base_dir / "20261013")  # 20 canonical dates remain; the alias adds none
    report = run(root)
    assert report["checks"]["sessions"]["session_count"] == 20 and "20261013" not in report["checks"]["sessions"]["sessions"]
    assert any(b["reason"] == "noncanonical_date_dir" for b in report["checks"]["sessions"]["rejected_symbol_days"])


def test_record_without_availability_stamp_lists_missing_original(root):
    for path in (root / "store" / "normalized" / RECON).glob("*/*.json"):
        rec = json.loads(path.read_text())
        rec["bar_availability_ts"] = None
        write(path, rec)
    report = run(root)
    assert report["checks"]["sessions"]["session_count"] == 0 and report["verdict"] == "unproven"
    assert any(m.endswith(":bar_availability_ts") for m in report["missing"])


def test_record_identity_must_match_path(root):
    path = root / "store" / "normalized" / RECON / "2026-10-13" / (SYMBOL + ".json")
    edit(path, session_date="2026-10-14")
    assert run(root)["checks"]["sessions"]["session_count"] == 20


@pytest.mark.parametrize("field,value", [("binding_id", "bind-2")])
def test_binding_mismatch_between_pending_and_settlement(root, field, value):
    edit(root / "chains" / "c1" / "settlement.json", **{field: value})
    assert run(root)["checks"]["chain:c1"]["reason"] == "binding_id_mismatch"


def test_decision_out_persona_or_tenant_mismatch(root):
    for name in ("pending.json", "settlement.json"):
        value = json.loads((root / "chains" / "c1" / name).read_text())
        value["decision_out"]["metadata"]["persona_id"] = "persona-B"
        write(root / "chains" / "c1" / name, value)
    assert run(root)["checks"]["chain:c1"]["reason"] == "decision_out_persona"


def test_missing_binding_original_is_unproven_and_named(root):
    value = json.loads((root / "chains" / "c1" / "pending.json").read_text())
    del value["binding_id"]
    write(root / "chains" / "c1" / "pending.json", value)
    report = run(root)
    assert report["verdict"] == "unproven" and "c1/pending.json:binding_id" in report["missing"]


def test_daily_frequency_conflict_is_rejected(root):
    for name in ("pending.json", "settlement.json"):
        value = json.loads((root / "chains" / "c1" / name).read_text())
        value["decision_out"]["metadata"]["market_input_bar_frequency"] = "1d"
        write(root / "chains" / "c1" / name, value)
    assert run(root)["checks"]["chain:c1"]["reason"] == "decision_frequency_conflict"


def test_grade_horizon_conflict_is_rejected(root):
    edit(root / "chains" / "c1" / "grade.json", horizon_bars=100)
    assert run(root)["checks"]["chain:c1"]["reason"] == "grade_plan_conflict"


def test_formal_suffixed_symbol_resolves_native_shard(root):
    for name in ("decision.json", "pending.json", "settlement.json", "grade.json"):
        path = root / "chains" / "c1" / name
        if name != "grade.json":
            edit(path, symbol="2330.TW")
    value = json.loads((root / "chains" / "c1" / "pending.json").read_text())
    value["decision_out"]["symbol"] = "2330.TW"
    write(root / "chains" / "c1" / "pending.json", value)
    settled = json.loads((root / "chains" / "c1" / "settlement.json").read_text())
    settled["decision_out"]["symbol"] = "2330.TW"
    write(root / "chains" / "c1" / "settlement.json", settled)
    assert run(root)["checks"]["chain:c1"]["status"] == "passed"


def five_minute_chain(root):
    store = IntradayStore(root / "store")
    d_agg = probe.session_bars(read_reconciled_rows(store, SYMBOL, D), "5m", SYMBOL, D)
    t_rows = read_reconciled_rows(store, SYMBOL, T)
    t_bars = probe.session_bars(t_rows, "5m", SYMBOL, T)
    last = d_agg[-1]
    plan = st.plan_next_session_decision(event_time=last["bar_end"], bar_availability_ts=last["bar_availability_ts"],
                                         decision_time="2026-11-10T18:00:00+08:00", bar_frequency="5m", horizon_bars=54)
    chain = root / "chains" / "c1"
    old = json.loads((chain / "pending.json").read_text())
    pending = {**st.pending_record(plan, decision_id="dec-1", symbol=SYMBOL, direction="LONG"),
               "binding_id": "bind-1", "decision_out": old["decision_out"]}
    pending["decision_out"]["metadata"]["market_input_bar_frequency"] = "5m"
    settled = st.settle(pending, t_bars, now="2026-11-11T18:00:00+08:00")
    graded = st.grade(settled, t_bars, now="2026-11-11T18:00:00+08:00")
    edit(chain / "decision.json", metadata={"tenant_id": "tenant-A", "persona_id": "persona-A", "market_input_bar_frequency": "5m"})
    for name, value in (("pending", pending), ("settlement", settled), ("grade", graded)):
        write(chain / (name + ".json"), value)
    return graded


def test_five_minute_aggregated_bucket_chain_passes(root):
    graded = five_minute_chain(root)
    assert graded["exit_close"] == 104.0 and graded["horizon_bar_start"].endswith("13:25:00+08:00")
    assert run(root)["checks"]["chain:c1"]["status"] == "passed"


@pytest.mark.parametrize("field,value,reason", [
    ("frontendSha", "unknown", "missing_or_ambiguous_frontend_sha"),
    ("bffCommitEvidence", False, "bff_commit_evidence_missing"),
    ("commit", "e" * 40, "missing_or_ambiguous_frontend_sha"),
    ("sourceBranch", "main", "manifest_not_formal_dev"),
])
def test_manifest_must_be_formal_and_unambiguous(root, field, value, reason):
    edit(root / "identity" / "deployment.json", **{field: value})
    assert run(root)["checks"]["identity"]["reason"] == reason


def test_other_host_or_unrelated_mount_is_rejected(root):
    edit(root / "mount.json", hostname="elsewhere")
    assert run(root)["checks"]["mount"]["reason"] == "mount_other_host"
    edit(root / "mount.json", hostname=HOST, df_mount="/")
    assert run(root)["checks"]["mount"]["reason"] == "mount_unrelated_to_store"
    value = json.loads((root / "mount.json").read_text())
    write(root / "mount.json", {**value, "df_mount": "/mnt/intraday", "path": "/mnt/other/store"})
    assert run(root)["checks"]["mount"]["reason"] == "mount_unrelated_to_store"


def test_unpinned_host_is_unproven(root):
    assert probe.evaluate(root, now=NOW_TS)["checks"]["mount"]["reason"] == "host_or_store_path_not_pinned"


def test_live_available_or_replay_is_rejected(root):
    edit(root / "live_intraday.json", status="available")
    assert run(root)["checks"]["live_intraday"]["reason"] == "live_status_not_unavailable"
    edit(root / "live_intraday.json", status="unavailable", replay=True)
    assert run(root)["checks"]["live_intraday"]["reason"] == "replay_not_evidence"


CHAIN = "chains/c1"
RECDIR = "store/normalized/tw_price_1m_reconciled"


def chain_edit(root, name, fn):
    path = root / CHAIN / name
    value = json.loads(path.read_text())
    fn(value)
    write(path, value)


def reason(report):
    return report["checks"]["chain:c1"]


@pytest.mark.parametrize("field", ["bar_availability_ts", "fetched_at", "reconciled_at"])
def test_missing_d1_original_stamp_fails_chain_and_names_it(root, field):
    path = root / RECDIR / T / (SYMBOL + ".json")
    rec = json.loads(path.read_text())
    rec[field] = None
    write(path, rec)
    report = run(root)
    assert report["verdict"] == "unproven" and report["exit_code"] == 1
    assert reason(report)["status"] == "unproven" and reason(report)["reason"] == "invalid_or_missing_time"
    assert any(m.endswith(":" + field) and T in m for m in report["missing"])


def test_d1_wrong_symbol_or_late_availability_is_rejected(root):
    path = root / RECDIR / T / (SYMBOL + ".json")
    edit(path, symbol="2317")
    assert reason(run(root))["reason"] == "record_identity_mismatch"
    edit(path, symbol=SYMBOL, bar_availability_ts="2026-11-11T19:00:00+08:00")
    assert reason(run(root))["reason"] in {"record_availability_mismatch", "row_availability_after_record"}


def test_d_day_original_gets_the_same_checks(root):
    path = root / RECDIR / D / (SYMBOL + ".json")
    edit(path, fetched_at=None)
    report = run(root)
    assert reason(report)["status"] == "unproven" and any(D in m for m in report["missing"])


def test_embedded_replay_in_decision_out_is_rejected(root):
    for name in ("pending.json", "settlement.json"):
        chain_edit(root, name, lambda v: v["decision_out"]["metadata"].update(replay=True))
    assert reason(run(root))["reason"] == "replay_not_evidence"


def test_decision_out_without_native_tenant_is_unproven(root):
    def drop(v):
        v["decision_out"].pop("tenant_id", None)
        v["decision_out"]["metadata"].pop("tenant_id", None)
    for name in ("pending.json", "settlement.json"):
        chain_edit(root, name, drop)
    report = run(root)
    assert reason(report)["reason"] == "missing_native_tenant_id" and report["verdict"] == "unproven"
    assert "c1/pending.json:decision_out.tenant_id" in report["missing"]


def test_decision_binding_must_match_native_binding(root):
    edit(root / CHAIN / "decision.json", binding_id="bind-other")
    assert reason(run(root))["reason"] == "decision_binding_mismatch"
    for name in ("pending.json", "settlement.json"):
        chain_edit(root, name, lambda v: v["decision_out"].update(binding_id="bind-other"))
    edit(root / CHAIN / "decision.json", binding_id="bind-1")
    assert reason(run(root))["reason"] == "decision_binding_mismatch"


def test_manifest_must_be_minute_dataset(root):
    for path in (root / "store" / "normalized" / "tw_price_1m").glob("*/manifest.json"):
        edit(path, dataset="tw_price_daily")
    report = run(root)
    assert reason(report)["reason"] == "manifest_not_minute_dataset"
    assert report["checks"]["sessions"]["session_count"] == 0 and report["verdict"] == "unproven"


def test_missing_native_raw_source_is_unproven_and_named(root):
    shutil.rmtree(root / "store" / "raw")
    report = run(root)
    assert report["checks"]["sessions"]["session_count"] == 0 and report["verdict"] == "unproven"
    assert reason(report)["reason"] == "missing_native_raw_source"
    assert any(m.startswith("raw/tw_price_1m/") for m in report["missing"])


def test_quarantine_identity_must_match_path(root):
    for path in (root / "store" / "normalized" / "tw_price_1m_quarantine").glob("*/*.json"):
        edit(path, symbol="9999")
    report = run(root)
    assert report["checks"]["sessions"]["status"] == "unproven" and not report["checks"]["sessions"]["quarantined"]
    assert any(b["reason"] == "quarantine_identity_mismatch" for b in report["checks"]["sessions"]["rejected_symbol_days"])


def test_every_missing_chain_original_is_listed(root):
    (root / CHAIN / "pending.json").unlink()
    (root / CHAIN / "grade.json").unlink()
    report = run(root)
    assert {"c1/pending.json", "c1/grade.json"} <= set(report["missing"]) and report["verdict"] == "unproven"


def test_corrupt_d1_manifest_is_structured_not_raised(root):
    (root / "store" / "normalized" / "tw_price_1m" / T / "manifest.json").write_text("{not json")
    report = run(root)
    assert reason(report)["status"] == "unproven" and report["verdict"] == "unproven"
    assert any(T in m and "manifest.json" in m for m in report["missing"])
