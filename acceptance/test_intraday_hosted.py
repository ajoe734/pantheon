"""Isolated fixtures built with the real store and reconciler. Nothing here is hosted evidence."""
import atexit
import contextlib
import copy
import functools
import hashlib
import json
import shutil
import tempfile
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from acceptance import intraday_hosted as probe
from services.source_ingestion.connectors.finmind_taiwan import _stable_hash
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
STORE_CLOCK = lambda: datetime(2026, 11, 30, tzinfo=timezone.utc)  # fixed: quarantined_at never depends on today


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
    ref = {"path": "p.jsonl", "line": 1, "line_sha256": hashlib.sha256(f"{symbol}-{day}".encode()).hexdigest()}
    return OfficialRow(symbol, day, *(Decimal(str(x)) for x in (100.0, 110.0, 95.0, 104.0, 271 * 100 * 1000)),
                       datetime.fromisoformat(f"{day}T06:30:00+00:00"), ref)


def add_day(store, symbol, day, *, quarantine=False, fetched=None, first_row_fetched=None, clock=None, published=None):
    raw_rows = [{"stock_id": symbol, "date": day, "minute": b["bar_start"][11:19], "open": b["open"], "high": b["high"],
                 "low": b["low"], "close": b["close"], "volume": b["volume"]} for b in bars(symbol, day)]
    fetched = fetched or f"{day}T08:00:00Z"
    envelope = {"dataset": "TaiwanStockKBar", "symbol": symbol, "session_date": day, "fetched_at": fetched,
                "response_content_hash": _stable_hash({"rows": raw_rows}), "raw_row_count": len(raw_rows),
                "raw_rows": raw_rows}
    rows = [{**b, "fetched_at": fetched, **({"provider_published_at": published} if published else {})} for b in bars(symbol, day)]
    if first_row_fetched:
        rows[0]["fetched_at"] = first_row_fetched
    store.put_symbol_day(symbol, day, rows, raw_envelope=envelope)
    now = datetime.fromisoformat(clock or f"{day}T09:00:00+00:00")
    row = official(symbol, day)
    if quarantine:
        row = OfficialRow(symbol, day, row.open, row.high, row.low, Decimal(120), row.volume, row.available_at, row.ref)
    return reconcile_symbol_day(store, OfficialDaily([row], [day]), symbol, day, CFG, clock=lambda: now)


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


ART = {"artifact_registry_id": "reg-1", "artifact_id": "reg-1", "artifact_version": "v1", "artifact_checksum": "a" * 64}


LIVE = {"VITE_BFF_MODE": "live", "VITE_BFF_FALLBACK": "strict", "VITE_BFF_EMBEDDED_BEARER_TOKEN": "false"}


def DMETA(plan, freq):
    return {"tenant_id": "tenant-A", "persona_id": "persona-A", "persona_capital_binding_id": "pcb-A",
            "is_real_order": False, "is_real_capital": False, **ART,
            "market_input_bar_frequency": freq, "decision_time": plan.decision_time,
            "market_input_observed_at": plan.bar_availability_ts, "bar_availability_ts": plan.bar_availability_ts,
            **DBAR(plan)}


SNAP = {}  # the D shard sha256 of the reconciled symbol-day, set by build()


def lineage(symbol=SYMBOL, day=D, sha=None):
    """K4 ``MarketSnapshot.lineage`` shape for one projected symbol-day."""
    return {"source_ids": ["finmind:TaiwanStockKBar"], "connector_ids": ["tw-finmind-kbar-1m"],
            "content_refs": [f"intraday-store://tw_price_1m/{day}/{symbol}?sha256={sha or SNAP['sha']}"],
            "ingest_run_ids": [f"intraday-reconcile-{day}"]}


def DBAR(plan, close=104.0):
    """The producer's own decision-bar stamps: market_input_bar, event time, the decision close and K4 snapshot refs."""
    ref = "source-ingest://snapshots/mss-" + "a" * 24
    return {"market_input_event_time": plan.bar_event_time, "market_input_bar": plan.bar_event_time,
            "market_input_snapshot_id": "mss-" + "a" * 24, "market_input_ref": ref, "market_input_lineage": lineage(),
            "market_data": {"close": close, "open": 100.0, "event_time": plan.bar_event_time, "source_ref": ref}}


LIVE_OBS = {"source_ref": "paper-signal-producer log 2026-11-11T10:00:00+08:00", "observed_at": "2026-11-11T10:00:00+08:00",
            "decision_time": "2026-11-11T10:00:00+08:00", "tenant_id": "tenant-A", "binding_id": "bind-1", "symbol": SYMBOL}


RECDIR_REL = "store/normalized/tw_price_1m_reconciled"


def _build_fresh(root):
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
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
                                                  "sourceBranch": "dev", "deploymentState": "accepted", "deploymentProfile": "read-only",
                                                  "buildMode": {**LIVE, "VITE_BFF_REAL_WRITES": "false", "VITE_BFF_ALLOW_DEV_STUB_WRITES": "false"}, "bffCommitEvidence": True,
                                                  "bffCommit": "b" * 40, "frontendSha": "f" * 40,
                                                  "releaseAdmission": {"backend": {"commitSha": "b" * 40},
                                                                       "frontend": {"commitSha": "f" * 40}}})
    write(root / "identity" / "version.json", {"source_commit_sha": "b" * 40, "config_posture": {"auth_mode": "strict", "auth_stub": False}})
    write(root / "mount.json", {"df_source": "/dev/sdb", "df_mount": "/mnt/intraday", "hostname": HOST,
                                "path": STORE_PATH, "measured_path": "/mnt/intraday/store", "measured_at": "2026-11-30T00:00:00Z",
                                "df_size_bytes": 100 * 10**9, "df_avail_bytes": 60 * 10**9})
    d_rows = read_reconciled_rows(store, SYMBOL, D)
    SNAP["sha"] = json.loads((root / RECDIR_REL / D / (SYMBOL + ".json")).read_text())["source_refs"]["minute"]["shard_sha256"]
    last = d_rows[-1]
    plan = st.plan_next_session_decision(event_time=last["bar_end"], bar_availability_ts=last["bar_availability_ts"],
                                         decision_time="2026-11-10T18:00:00+08:00", bar_frequency="1m", horizon_bars=5)
    pending = st.pending_record(plan, decision_id="dec-1", symbol=SYMBOL, direction="LONG")
    out = {"decision_id": "dec-1", "symbol": SYMBOL, "tenant_id": "tenant-A", "timestamp": plan.decision_time,
           "direction": "LONG", "binding_id": "bind-1", "source_worker": "paper-signal-producer", "environment": "paper",
           "action": "BUY", "strategy_id": "strategy-A", "metadata": {**ART, "is_real_order": False, "is_real_capital": False, "tenant_id": "tenant-A", "persona_id": "persona-A", "persona_capital_binding_id": "pcb-A",
                        "bar_availability_ts": plan.bar_availability_ts,
                        "market_input_bar_frequency": "1m", "decision_time": plan.decision_time,
                        "market_input_observed_at": plan.bar_availability_ts, "execution_target_bar_start": plan.execution_target_bar_start, **DBAR(plan)}}
    pending = {**pending, "binding_id": "bind-1", "decision_out": out}
    t_rows = read_reconciled_rows(store, SYMBOL, T)
    settled = st.settle(pending, t_rows, now="2026-11-11T18:00:00+08:00")
    graded = st.grade(settled, t_rows, now="2026-11-11T18:00:00+08:00")
    chain = root / "chains" / "c1"
    write(chain / "decision.json", {"decision_id": "dec-1", "symbol": SYMBOL, "tenant_id": "tenant-A",
                                    "timestamp": plan.decision_time, "direction": "LONG", "binding_id": "bind-1", "action": "BUY", "strategy_id": "strategy-A",
                                    "source_worker": "paper-signal-producer", "environment": "paper",
                                    "metadata": DMETA(plan, "1m")})
    write(chain / "pending.json", pending)
    write(chain / "settlement.json", settled)
    write(chain / "grade.json", graded)
    write(root / "live_intraday.json", {"code": "no_live_intraday_feed", "detail": "no authorised live intraday feed",
                                        "observation": LIVE_OBS})
    return root


_BUILD_TEMPLATE = None


def build(root):
    global _BUILD_TEMPLATE
    root = Path(root)
    if _BUILD_TEMPLATE is None or not _BUILD_TEMPLATE.is_dir():
        td = Path(tempfile.mkdtemp(prefix="pantheon-intraday-base-"))
        atexit.register(shutil.rmtree, td, True)
        _build_fresh(td / "base")
        _BUILD_TEMPLATE = td / "base"
    if not SNAP.get("sha"):
        SNAP["sha"] = json.loads(
            (_BUILD_TEMPLATE / RECDIR_REL / D / (SYMBOL + ".json")).read_text()
        )["source_refs"]["minute"]["shard_sha256"]
    shutil.copytree(_BUILD_TEMPLATE, root, dirs_exist_ok=True)
    return root


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    return build(tmp_path_factory.mktemp("receipts"))


@pytest.fixture
def root(base, tmp_path):
    target = tmp_path / "r"
    shutil.copytree(base, target)
    return target


_SESSIONS_MEMO = {}
_real_check_sessions = probe.check_sessions
_DAY_ROWS_MEMO = {}
_real_day_rows = probe.day_rows
_real_is_trading_day = probe.is_trading_day
_ATOMIC = (str, int, float, bool, type(None))


def _is_flat_rows(rows):
    return isinstance(rows, list) and all(
        isinstance(r, dict) and all(isinstance(v, _ATOMIC) for v in r.values()) for r in rows
    )


def _clone_rows(rows, is_flat):
    if is_flat:
        return [dict(r) for r in rows]
    return copy.deepcopy(rows)


@functools.lru_cache(maxsize=None)
def _memo_is_trading_day_cached(day):
    return _real_is_trading_day(day)


def _memo_is_trading_day(day):
    if isinstance(day, (str, date)):
        return _memo_is_trading_day_cached(day)
    return _real_is_trading_day(day)


def _store_digest(store_root):
    h = hashlib.sha256()
    for path in sorted(Path(store_root).rglob("*")):
        h.update(str(path.relative_to(store_root)).encode())
        if path.is_file():
            h.update(path.read_bytes())
    return h.hexdigest()


def _memo_check_sessions(store_root, now=None):
    """Test-speed only: the session check is a pure function of the store bytes and ``now``; key on both."""
    key = (_store_digest(store_root), now)
    if key not in _SESSIONS_MEMO:
        with memoized_unchanged_days():
            _SESSIONS_MEMO[key] = _real_check_sessions(store_root, now)
    return copy.deepcopy(_SESSIONS_MEMO[key])


def _day_digest(store_root, day):
    if not isinstance(day, str) or len(day) != 10 or "/" in day or "\\" in day or ".." in day:
        return None
    root = Path(store_root)
    h = hashlib.sha256()
    for rel_dir in (
        f"{probe.RECONCILED_DIR}/{day}",
        f"{probe.QUARANTINE_DIR}/{day}",
        f"normalized/tw_price_1m/{day}",
        f"raw/tw_price_1m/{day}",
    ):
        d = root / rel_dir
        if d.is_symlink():
            return None
        h.update(rel_dir.encode())
        if d.is_dir():
            for p in sorted(d.rglob("*")):
                if p.is_symlink():
                    return None
                h.update(str(p.relative_to(root)).encode())
                if p.is_file():
                    h.update(p.read_bytes())
    return h.hexdigest()


def _memo_day_rows(store, symbol, day, now=None, *, out_official_refs=None, official_conflicts=None):
    """Test-speed only: cache passing normal (non-quarantined, kind=='reconciled') symbol-days by exact day bytes."""
    code = probe.native(symbol)
    if official_conflicts and (day, code) in official_conflicts:
        return _real_day_rows(store, symbol, day, now, out_official_refs=out_official_refs, official_conflicts=official_conflicts)
    digest = _day_digest(store.root, day)
    q_path = store.quarantine_path(code, day)
    rec_path = Path(store.root) / probe.RECONCILED_DIR / day / f"{code}.json"
    cacheable = digest is not None and not q_path.exists() and rec_path.is_file() and not rec_path.is_symlink()
    if cacheable:
        key = (code, day, digest)
        hit = _DAY_ROWS_MEMO.get(key)
        if hit is not None:
            cached_rows, is_flat, cached_refs, cached_avail = hit
            if now is None or cached_avail <= now:
                if out_official_refs is not None:
                    out_official_refs.extend(cached_refs)
                return _clone_rows(cached_rows, is_flat)
            return _real_day_rows(store, symbol, day, now, out_official_refs=out_official_refs, official_conflicts=official_conflicts)
        captured = []
        rows = _real_day_rows(store, symbol, day, now, out_official_refs=captured, official_conflicts=official_conflicts)
        if out_official_refs is not None:
            out_official_refs.extend(captured)
        try:
            rec = json.loads(rec_path.read_text(encoding="utf-8"))
            if isinstance(rec, dict) and rec.get("kind") == "reconciled":
                avail = probe.ts(rec["bar_availability_ts"])
                is_flat = _is_flat_rows(rows)
                _DAY_ROWS_MEMO[key] = (_clone_rows(rows, is_flat), is_flat, list(captured), avail)
        except Exception:
            pass
        return rows
    return _real_day_rows(store, symbol, day, now, out_official_refs=out_official_refs, official_conflicts=official_conflicts)


@contextlib.contextmanager
def memoized_unchanged_days():
    prev_day_rows = probe.day_rows
    prev_is_trading_day = probe.is_trading_day
    probe.day_rows = _memo_day_rows
    probe.is_trading_day = _memo_is_trading_day
    try:
        yield
    finally:
        probe.day_rows = prev_day_rows
        probe.is_trading_day = prev_is_trading_day


def run(root):
    probe.check_sessions = _memo_check_sessions
    try:
        with memoized_unchanged_days():
            return probe.evaluate(root, now=NOW_TS, expected_host=HOST, expected_store_path=STORE_PATH)
    finally:
        probe.check_sessions = _real_check_sessions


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
    chain_edit(root, "decision.json", lambda v: [v["metadata"].pop(k) for k in ("persona_id", "persona_capital_binding_id")])
    assert run(root)["checks"]["chain:c1"]["reason"] == "missing_persona_identity"


def test_replay_label_is_not_evidence(root):
    chain_edit(root, "decision.json", lambda v: v["metadata"].update(replay=True))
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
    edit(root / "live_intraday.json", code="ok")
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
    pending["decision_out"]["metadata"].update(
        market_input_bar_frequency="5m", market_input_observed_at=plan.bar_availability_ts,
        bar_availability_ts=plan.bar_availability_ts, decision_time=plan.decision_time,
        **DBAR(plan))
    settled = st.settle(pending, t_bars, now="2026-11-11T18:00:00+08:00")
    graded = st.grade(settled, t_bars, now="2026-11-11T18:00:00+08:00")
    edit(chain / "decision.json", metadata=DMETA(plan, "5m"))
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
    assert run(root)["checks"]["live_intraday"]["reason"] == "live_intraday_not_unavailable"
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
    assert reason(report)["reason"] == "missing_native_fields" and report["verdict"] == "unproven"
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


def both(root, fn):
    for name in ("pending.json", "settlement.json"):
        chain_edit(root, name, fn)


@pytest.mark.parametrize("marks", [{"evidence_mode": "replay", "live_or_paper_evidence": False}, {"live_or_paper_evidence": False}])
def test_native_replay_marker_is_rejected_in_every_decision_original(root, marks):
    edit(root / CHAIN / "decision.json", **marks)
    assert reason(run(root))["reason"] == "replay_not_evidence"
    edit(root / CHAIN / "decision.json", **{k: None for k in marks})
    both(root, lambda v: v["decision_out"].update(marks))
    assert reason(run(root))["reason"] == "replay_not_evidence"


def raw_file(root, day):
    return root / "store" / "raw" / "tw_price_1m" / day / (SYMBOL + ".raw.jsonl.gz")


@pytest.mark.parametrize("day", [D, T])
def test_native_raw_envelope_is_opened_for_both_days(root, day):
    raw_file(root, day).unlink()
    report = run(root)
    assert reason(report)["reason"] == "missing_native_raw_source" and report["verdict"] == "unproven"
    assert any(day in m for m in report["missing"])


def rewrite_raw(root, day, **header_changes):
    import gzip
    path = raw_file(root, day)
    with gzip.open(path, "rt") as handle:
        lines = [json.loads(x) for x in handle]
    lines[0]["_envelope"].update(header_changes)
    with gzip.open(path, "wt") as handle:
        handle.write("\n".join(json.dumps(x) for x in lines) + "\n")


@pytest.mark.parametrize("changes,why", [
    ({"fetched_at": "2026-11-11T08:30:00Z"}, "raw_source_fetched_at_mismatch"),
    ({"symbol": "2317"}, "raw_source_identity"), ({"session_date": D}, "raw_source_identity"),
    ({"dataset": "TaiwanStockPrice"}, "raw_source_identity"), ({"response_content_hash": "x" * 16}, "raw_source_hash_mismatch"),
])
def test_raw_envelope_identity_hash_and_time_must_match(root, changes, why):
    rewrite_raw(root, T, **changes)
    assert reason(run(root))["reason"] == why


def test_sidecar_fetched_at_must_match_rows_and_raw(root):
    path = root / RECDIR / T / (SYMBOL + ".json")
    edit(path, fetched_at="2026-11-10T08:00:00Z")
    assert reason(run(root))["status"] != "passed"


def test_empty_or_non_object_manifest_is_structured(root):
    for payload in ([], "x"):
        write(root / "store" / "normalized" / "tw_price_1m" / T / "manifest.json", payload)
        report = run(root)
        assert reason(report)["status"] == "unproven" and any(T in m for m in report["missing"])


def test_decision_and_out_persona_binding_must_agree(root):
    both(root, lambda v: v["decision_out"]["metadata"].update(persona_capital_binding_id="pcb-B"))
    assert reason(run(root))["reason"] == "decision_out_persona"


@pytest.mark.parametrize("key,value,why", [
    ("decision_time", "2026-11-10T09:30:00+08:00", "decision_out_time"),
    ("market_input_observed_at", "2026-11-11T17:30:00+08:00", "market_input_observed_conflict"),
    ("market_input_observed_at", "2026-11-10T13:00:00+08:00", "market_input_observed_conflict"),
])
def test_producer_stamps_must_agree_with_plan(root, key, value, why):
    both(root, lambda v: v["decision_out"]["metadata"].update({key: value}))
    assert reason(run(root))["reason"] == why


def test_missing_producer_stamp_is_named(root):
    both(root, lambda v: v["decision_out"]["metadata"].pop("market_input_observed_at"))
    report = run(root)
    assert report["verdict"] == "unproven" and any(m.endswith("market_input_observed_at") for m in report["missing"])


def test_native_truncated_grade_is_accepted_and_closing_cut_is_native(root):
    store = IntradayStore(root / "store")
    t_rows = read_reconciled_rows(store, SYMBOL, T)
    chain = root / CHAIN
    pending = json.loads((chain / "pending.json").read_text())
    pending["plan"]["horizon_bars"] = 272
    settled = st.settle(pending, t_rows, now="2026-11-11T18:00:00+08:00")
    graded = st.grade(settled, t_rows, now="2026-11-11T18:00:00+08:00")
    assert graded["truncated"] is True
    for name, value in (("pending", pending), ("settlement", settled), ("grade", graded)):
        write(chain / (name + ".json"), value)
    assert reason(run(root))["status"] == "passed"
    edit(chain / "grade.json", truncated=False)
    assert reason(run(root))["reason"] == "grade_truncated_mismatch"


@pytest.mark.parametrize("name,path", [("grade.json", "gross_return"), ("grade.json", "signed_return"),
                                       ("grade.json", "graded_at"), ("settlement.json", "fill.price_observed_at")])
def test_missing_grade_or_fill_field_is_listed_not_empty(root, name, path):
    def drop(v):
        node = v
        *head, last = path.split(".")
        for part in head:
            node = node[part]
        del node[last]
    chain_edit(root, name, drop)
    report = run(root)
    assert report["verdict"] == "unproven" and f"c1/{name}:{path}" in report["missing"]


def test_grade_returns_must_match_native_values(root):
    edit(root / CHAIN / "grade.json", gross_return=0.5)
    assert reason(run(root))["reason"] == "grade_return_mismatch"


# ---- round 5: raw rows vs shard, governed plan expiry, decision identity, quarantine, live observation
def resync_raw(root, day, mutate):
    """Rewrite the raw rows and keep every envelope/manifest hash consistent with them."""
    import gzip
    path = raw_file(root, day)
    with gzip.open(path, "rt") as handle:
        lines = [json.loads(x) for x in handle]
    rows = mutate([dict(r) for r in lines[1:]])
    lines[0]["_envelope"].update(response_content_hash=_stable_hash({"rows": rows}), raw_row_count=len(rows))
    with gzip.open(path, "wt") as handle:
        handle.write("\n".join(json.dumps(x) for x in [lines[0], *rows]) + "\n")
    manifest = root / "store" / "normalized" / "tw_price_1m" / day / "manifest.json"
    value = json.loads(manifest.read_text())
    entry = value["symbols"][SYMBOL]
    entry["raw_response_hash"] = lines[0]["_envelope"]["response_content_hash"]
    entry["raw_responses"][0]["hash"] = entry["raw_response_hash"]
    write(manifest, value)


def test_raw_open_changed_with_synchronized_hashes_is_rejected(root):
    def bump(rows):
        rows[0]["open"] = 101.0
        return rows
    resync_raw(root, T, bump)
    assert reason(run(root))["reason"] == "raw_source_shard_mismatch"


def test_empty_raw_with_matching_hash_is_rejected(root):
    resync_raw(root, T, lambda rows: [])
    assert reason(run(root))["reason"] == "raw_source_without_bars"


def test_raw_rows_of_other_symbol_or_date_do_not_count(root):
    def other(rows):
        return [{**r, "stock_id": "2317"} for r in rows]
    resync_raw(root, T, other)
    assert reason(run(root))["reason"] == "raw_source_without_bars"


def test_additive_refetch_union_matches_shard(root):
    import gzip
    store = IntradayStore(root / "store")
    t_rows = [r for r in bars(SYMBOL, T)]
    extra = [{"stock_id": SYMBOL, "date": T, "minute": r["bar_start"][11:19], "open": r["open"], "high": r["high"],
              "low": r["low"], "close": r["close"], "volume": r["volume"]} for r in t_rows[:3]]
    env = {"dataset": "TaiwanStockKBar", "symbol": SYMBOL, "session_date": T, "fetched_at": f"{T}T08:00:00Z",
           "response_content_hash": _stable_hash({"rows": extra}), "raw_row_count": 3, "raw_rows": extra}
    store._write_raw(SYMBOL, T, env, path=raw_file(root, T).with_name(SYMBOL + ".raw.add-x.jsonl.gz"))
    manifest = root / "store" / "normalized" / "tw_price_1m" / T / "manifest.json"
    value = json.loads(manifest.read_text())
    value["symbols"][SYMBOL]["raw_responses"].append(
        {"hash": env["response_content_hash"], "path": f"raw/tw_price_1m/{T}/{SYMBOL}.raw.add-x.jsonl.gz"})
    write(manifest, value)
    assert reason(run(root))["status"] == "passed"


def test_extended_plan_expiry_is_not_the_governed_deadline(root):
    for name in ("pending.json", "settlement.json"):
        chain_edit(root, name, lambda v: v["plan"].update(expires_at="2026-11-13T08:55:00+08:00"))
    assert reason(run(root))["reason"] == "plan_expiry_not_governed"


def test_official_available_after_reconciled_is_rejected_and_missing_is_named(root):
    path = root / RECDIR / T / (SYMBOL + ".json")
    edit(path, official_available_at="2026-11-12T00:00:00Z")
    assert reason(run(root))["reason"] == "official_after_reconciled"
    edit(path, official_available_at=None)
    report = run(root)
    assert reason(report)["reason"] == "invalid_or_missing_time" and any(m.endswith(":official_available_at") for m in report["missing"])


def test_decision_direction_conflict_is_rejected(root):
    edit(root / CHAIN / "decision.json", direction="SHORT")
    assert reason(run(root))["reason"] == "decision_direction_mismatch"


def test_decision_observation_after_decision_is_rejected(root):
    chain_edit(root, "decision.json", lambda v: v["metadata"].update(market_input_observed_at="2026-11-11T09:00:00+08:00"))
    assert reason(run(root))["reason"] == "market_input_observed_conflict"


@pytest.mark.parametrize("name", ["pending.json", "settlement.json"])
def test_missing_native_symbol_is_listed_not_defaulted(root, name):
    chain_edit(root, name, lambda v: v.pop("symbol"))
    report = run(root)
    assert reason(report)["reason"] == "missing_native_fields" and f"c1/{name}:symbol" in report["missing"]


def test_missing_plan_availability_is_listed_in_both_records(root):
    for name in ("pending.json", "settlement.json"):
        chain_edit(root, name, lambda v: v["plan"].pop("bar_availability_ts"))
    report = run(root)
    assert reason(report)["status"] == "unproven"
    assert {"c1/pending.json:plan.bar_availability_ts", "c1/settlement.json:plan.bar_availability_ts"} <= set(report["missing"])


def test_bare_weekend_quarantine_json_is_not_a_quarantined_day(root):
    for path in (root / "store" / "normalized" / "tw_price_1m_quarantine").glob("*/*.json"):
        path.unlink()
    write(root / "store" / "normalized" / "tw_price_1m_quarantine" / "2026-10-10" / "9999.json",
          {"symbol": "9999", "session_date": "2026-10-10", "reason": "x", "quarantined_at": "2026-10-10T00:00:00Z"})
    sessions = run(root)["checks"]["sessions"]
    assert sessions["status"] == "unproven" and not sessions["quarantined"]


def test_quarantine_record_must_match_manifest_entry(root):
    for path in (root / "store" / "normalized" / "tw_price_1m_quarantine").glob("*/*.json"):
        manifest = root / "store" / "normalized" / "tw_price_1m" / path.parent.name / "manifest.json"
        value = json.loads(manifest.read_text())
        value["symbols"][path.stem]["status"] = "accepted"
        value["content_hash"] = probe._sha256(probe._canonical(  # keep the day summary honest: only the entry disagrees
            {k: [e.get("status"), e.get("content_hash")] for k, e in sorted(value["symbols"].items())}))
        write(manifest, value)
    sessions = run(root)["checks"]["sessions"]
    assert not sessions["quarantined"] and any(b["reason"] == "quarantine_not_in_manifest" for b in sessions["rejected_symbol_days"])


def test_live_unavailable_without_traceable_observation_is_unproven(root):
    edit(root / "live_intraday.json", observation=None)
    live = run(root)["checks"]["live_intraday"]
    assert live["status"] == "unproven" and live["reason"] == "missing_native_fields"
    write(root / "live_intraday.json", {"status": "unavailable", "reason": "no_live_intraday_feed"})
    assert run(root)["checks"]["live_intraday"]["status"] == "unproven"


def test_live_observation_must_match_a_passed_chain(root):
    edit(root / "live_intraday.json", observation={**LIVE_OBS, "binding_id": "bind-other"})
    assert run(root)["checks"]["live_intraday"]["reason"] == "live_observation_not_traceable"
    edit(root / "live_intraday.json", observation={**LIVE_OBS, "observed_at": "2026-11-11T19:00:00+08:00"})
    assert run(root)["checks"]["live_intraday"]["reason"] == "live_probe_outside_session"


def rebuild_day(root, day, **kw):
    for sub in ("normalized/tw_price_1m", "normalized/tw_price_1m_reconciled", "raw/tw_price_1m"):
        shutil.rmtree(root / "store" / sub / day, ignore_errors=True)
    add_day(IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13)), SYMBOL, day, **kw)


@pytest.mark.parametrize("day", [D, T])
def test_fetch_before_kbar_publication_is_rejected(root, day):
    rebuild_day(root, day, fetched=f"{day}T06:35:00Z", clock=f"{day}T06:40:00+00:00")  # 14:35 / 14:40 Taipei
    report = run(root)
    assert report["checks"]["chain:c1"]["reason"] == "fetched_before_publication" and report["verdict"] != "passed"


def test_row_fetched_at_must_come_from_the_supplying_response(root):
    rebuild_day(root, "2026-10-12", first_row_fetched="2000-01-01T00:00:00Z")
    report = run(root)
    assert report["checks"]["sessions"]["session_count"] == 20 and report["verdict"] == "unproven"
    assert any(r["reason"] == "row_fetched_at_not_from_source" for r in report["checks"]["sessions"]["rejected_symbol_days"])


def test_pending_replay_mode_is_rejected(root):
    edit(root / "chains" / "c1" / "pending.json", settlement_mode="replay")
    assert run(root)["checks"]["chain:c1"]["reason"] in {"not_delayed_simulated", "replay_not_evidence"}


@pytest.mark.parametrize("name,field", [("pending.json", "status"), ("pending.json", "settlement_mode"),
                                        ("grade.json", "status")])
def test_missing_native_state_fields_are_listed(root, name, field):
    path = root / "chains" / "c1" / name
    value = json.loads(path.read_text())
    del value[field]
    write(path, value)
    report = run(root)
    assert report["checks"]["chain:c1"]["reason"] == "missing_native_fields"
    assert f"c1/{name}:{field}" in report["missing"]


@pytest.mark.parametrize("field,value", [("tenant_id", "tenant-B"), ("persona_id", "persona-B"), ("binding_id", "bind-2")])
def test_grade_identity_conflicting_with_decision_is_rejected(root, field, value):
    edit(root / "chains" / "c1" / "grade.json", **{field: value})
    assert run(root)["checks"]["chain:c1"]["reason"] == "identity_conflict"


def test_live_observation_in_the_future_is_rejected(root):
    stamp = "2026-12-02T10:00:00+08:00"
    live = json.loads((root / "live_intraday.json").read_text())
    live["observation"].update(observed_at=stamp, decision_time=stamp)
    write(root / "live_intraday.json", live)
    report = run(root)
    assert report["checks"]["live_intraday"]["reason"] == "future_time" and report["verdict"] != "passed"


# ---- review round 7 regressions
def test_days_not_yet_available_at_now_are_not_counted(root):
    for day in ("2026-10-13", "2026-10-14"):
        shutil.rmtree(root / RECDIR / day)
    add_day(IntradayStore(root / "store"), SYMBOL, "2026-12-02")  # fetched/reconciled after NOW_TS
    report = run(root)
    assert report["checks"]["sessions"]["session_count"] == 19 and report["verdict"] == "unproven"
    assert any(b["reason"] == "not_yet_available_at_now" for b in report["checks"]["sessions"]["rejected_symbol_days"])


def test_replay_settlement_mode_in_native_metadata_is_rejected(root):
    chain_edit(root, "decision.json", lambda v: v["metadata"].update(settlement_mode="replay"))
    for name in ("pending.json", "settlement.json"):
        chain_edit(root, name, lambda v: v["decision_out"]["metadata"].update(settlement_mode="replay"))
    assert reason(run(root))["reason"] == "replay_not_evidence"
    for name in ("pending.json", "settlement.json"):
        chain_edit(root, name, lambda v: v["decision_out"]["metadata"].update(settlement_mode="live"))
    chain_edit(root, "decision.json", lambda v: v["metadata"].pop("settlement_mode"))
    assert reason(run(root))["reason"] == "settlement_mode_conflict"


def test_persona_and_binding_conflicts_across_layers_are_rejected(root):
    chain_edit(root, "decision.json", lambda v: v.update(persona_id="persona-B"))
    assert reason(run(root))["reason"] == "identity_conflict"
    chain_edit(root, "decision.json", lambda v: v.pop("persona_id"))
    edit(root / CHAIN / "grade.json", persona_capital_binding_id="persona-A")
    assert reason(run(root))["reason"] == "identity_conflict"


def test_missing_persona_fields_and_raw_fetched_at_are_named(root):
    chain_edit(root, "decision.json", lambda v: [v["metadata"].pop(k) for k in ("persona_id", "persona_capital_binding_id")])
    report = run(root)
    assert {"c1/decision.json:metadata.persona_id", "c1/decision.json:metadata.persona_capital_binding_id"} <= set(report["missing"])


def test_raw_envelope_without_fetched_at_is_named(root):
    import gzip
    raw = next((root / "store" / "raw" / "tw_price_1m" / D).glob(SYMBOL + ".raw*"))
    with gzip.open(raw, "rt", encoding="utf-8") as handle:
        lines = [json.loads(x) for x in handle if x.strip()]
    del lines[0]["_envelope"]["fetched_at"]
    with gzip.open(raw, "wt", encoding="utf-8") as handle:
        handle.write("\n".join(json.dumps(x) for x in lines) + "\n")
    report = run(root)
    assert reason(report)["status"] == "unproven" and any(m.endswith(":_envelope.fetched_at") for m in report["missing"])


def test_non_object_quarantine_day_manifest_is_structured_unproven(root):
    path = root / "store" / "normalized" / "tw_price_1m" / "2026-10-12" / "manifest.json"
    path.write_text("[1]", encoding="utf-8")
    report = run(root)
    assert report["verdict"] == "unproven"
    assert any(b.get("quarantine") or b["date"] == "2026-10-12" for b in report["checks"]["sessions"]["rejected_symbol_days"])


# ---- review round 8 regressions
def test_persona_identity_needs_a_shared_same_named_field(root):
    chain_edit(root, "decision.json", lambda v: v["metadata"].pop("persona_capital_binding_id"))
    for name in ("pending.json", "settlement.json"):
        chain_edit(root, name, lambda v: v["decision_out"]["metadata"].pop("persona_id"))
    assert reason(run(root))["reason"] == "decision_out_persona"  # persona_id vs persona_capital_binding_id only


def test_both_layers_with_only_native_pcb_pass(root):
    chain_edit(root, "decision.json", lambda v: v["metadata"].pop("persona_id"))
    for name in ("pending.json", "settlement.json"):
        chain_edit(root, name, lambda v: v["decision_out"]["metadata"].pop("persona_id"))
    assert reason(run(root))["status"] == "passed"


@pytest.mark.parametrize("where", ["top", "meta"])
def test_environment_replay_or_non_paper_is_rejected(root, where):
    def mark(v):
        (v if where == "top" else v["metadata"]).update(environment="replay")
    chain_edit(root, "decision.json", mark)
    for name in ("pending.json", "settlement.json"):
        chain_edit(root, name, lambda v: mark(v["decision_out"]))
    assert reason(run(root))["reason"] == "replay_not_evidence"


def test_decision_out_already_settled_is_rejected(root):
    for name in ("pending.json", "settlement.json"):
        chain_edit(root, name, lambda v: v["decision_out"]["metadata"].update(
            settlement_status="settled", price_observed_at="2026-11-10T18:00:00+08:00"))
    assert reason(run(root))["reason"] == "decision_out_already_settled"


@pytest.mark.parametrize("edit_fn,why", [
    (lambda r: r.pop("source_refs"), "missing_native_source_refs"),
    (lambda r: r.pop("official_row_hash"), "missing_native_source_refs"),
    (lambda r: (r.__setitem__("official_row_hash", "0" * 64), r["source_refs"]["official"].__setitem__("line_sha256", "0" * 64)),
     "official_source_hash_mismatch"),
    (lambda r: r["source_refs"]["official"].__setitem__("line_sha256", "0" * 64), "official_source_hash_mismatch"),
    (lambda r: r["source_refs"]["minute"].__setitem__("raw_response_hash", "0" * 64), "minute_source_hash_mismatch"),
])
@pytest.mark.parametrize("day", [D, T])
def test_source_refs_and_hashes_are_checked_for_both_days(root, day, edit_fn, why):
    path = root / RECDIR / day / (SYMBOL + ".json")
    rec = json.loads(path.read_text())
    edit_fn(rec)
    write(path, rec)
    report = run(root)
    assert reason(report)["status"] == "unproven" and reason(report)["reason"] == why and report["verdict"] == "unproven"
    if why == "missing_native_source_refs":
        assert any(day in m and "source_refs" in m or "official_row_hash" in m for m in report["missing"])


def test_future_quarantine_record_is_not_evidence(root):
    for path in (root / "store" / "normalized" / "tw_price_1m_quarantine").glob("*/*.json"):
        edit(path, quarantined_at="2099-01-01T00:00:00Z")
    report = run(root)
    assert not report["checks"]["sessions"]["quarantined"] and report["verdict"] == "unproven"
    assert any(b["reason"] == "quarantine_not_yet_recorded" for b in report["checks"]["sessions"]["rejected_symbol_days"])


@pytest.mark.parametrize("changes,why", [
    ({"measured_at": "2099-01-01T00:00:00Z"}, "future_time"),
    ({"measured_path": "/"}, "mount_unrelated_to_store"),
    ({"df_error": "df_unavailable"}, "mount_df_unavailable"),
])
def test_mount_measurement_must_be_real_and_consistent(root, changes, why):
    edit(root / "mount.json", **changes)
    assert run(root)["checks"]["mount"]["reason"] == why


def test_both_identity_originals_are_listed_when_absent(root):
    for n in ("deployment", "version"):
        (root / "identity" / (n + ".json")).unlink()
    report = run(root)
    assert {"identity/deployment.json", "identity/version.json"} <= set(report["missing"])


# ---- round 9: replay at every layer, raw symbol, quarantine identity, structured corruption
def test_replay_only_in_fill_or_decision_top_level_is_rejected(root):
    chain_edit(root, "settlement.json", lambda v: v["fill"].update(evidence_mode="replay"))
    assert reason(run(root))["reason"] == "replay_not_evidence"


def test_decision_top_level_replay_settlement_mode_is_rejected(root):
    edit(root / CHAIN / "decision.json", settlement_mode="replay")
    assert reason(run(root))["reason"] == "replay_not_evidence"


def test_raw_symbol_must_match_the_decision_symbol(root):
    edit_meta = lambda v: v["metadata"].update(raw_symbol="2317.TW")
    chain_edit(root, "decision.json", edit_meta)
    for name in ("pending.json", "settlement.json"):
        chain_edit(root, name, lambda v: v["decision_out"]["metadata"].update(raw_symbol="2317.TW"))
    assert reason(run(root))["reason"] == "decision_out_identity"
    chain_edit(root, "decision.json", lambda v: v["metadata"].update(raw_symbol="2330.TW"))
    for name in ("pending.json", "settlement.json"):
        chain_edit(root, name, lambda v: v["decision_out"]["metadata"].update(raw_symbol="2330.TW"))
    assert reason(run(root))["status"] == "passed"


def test_missing_market_input_event_time_is_listed(root):
    for name in ("pending.json", "settlement.json"):
        chain_edit(root, name, lambda v: v["decision_out"]["metadata"].pop("market_input_event_time"))
    report = run(root)
    assert reason(report)["reason"] == "missing_native_fields" and report["verdict"] == "unproven"
    assert "c1/pending.json:decision_out.metadata.market_input_event_time" in report["missing"]


def test_quarantine_needs_minute_manifest_and_day_identity(root):
    manifest = root / "store" / "normalized" / "tw_price_1m" / "2026-10-12" / "manifest.json"
    edit(manifest, dataset="tw_price_daily", session_date="2026-10-14")
    sessions = run(root)["checks"]["sessions"]
    assert sessions["status"] == "unproven" and not sessions["quarantined"]
    assert any(b.get("quarantine") and b["reason"] == "manifest_not_minute_dataset" for b in sessions["rejected_symbol_days"])


def test_truncated_d1_shard_is_structured_not_raised(root):
    shard = root / "store" / "normalized" / "tw_price_1m" / T / (SYMBOL + ".jsonl.gz")
    data = shard.read_bytes()
    shard.write_bytes(data[:-12])
    report = run(root)
    assert reason(report)["status"] == "unproven" and reason(report)["reason"] == "unreadable_minute_shard"
    assert any(T in m and SYMBOL in m for m in report["missing"])


def test_first_row_without_fetched_at_names_file_row_field(root):
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    rows = store.read_rows(SYMBOL, T)
    rows[0].pop("fetched_at")
    import gzip
    with gzip.open(store.shard_path(SYMBOL, T), "wt", encoding="utf-8") as handle:
        for r in rows:
            handle.write(json.dumps(r) + "\n")
    report = run(root)
    assert reason(report)["status"] == "unproven"
    assert any(T in m and "row[0].fetched_at" in m for m in report["missing"])


# ---- review round 10: decision price/bar identity, release admission, replay sources, release binding
def both_decisions(root, fn):
    for name in ("decision.json", "pending.json", "settlement.json"):
        chain_edit(root, name, lambda v: fn(v["decision_out"]["metadata"] if "decision_out" in v else v["metadata"]))


def test_decision_price_must_be_the_d_bucket_close(root):
    both_decisions(root, lambda m: m["market_data"].update(close=140.0))
    assert reason(run(root))["reason"] == "decision_price_not_d_bucket_close"


@pytest.mark.parametrize("key", ["market_input_bar", "market_input_event_time"])
def test_decision_bar_identity_must_be_the_d_bucket(root, key):
    both_decisions(root, lambda m: m.update({key: "2026-11-11T09:01:00+08:00"}))
    assert run(root)["checks"]["chain:c1"]["status"] != "passed"


def test_decision_market_data_event_time_must_be_the_d_bucket(root):
    both_decisions(root, lambda m: m["market_data"].update(event_time="2026-11-11T09:01:00+08:00"))
    assert reason(run(root))["reason"] == "decision_bar_identity_mismatch"


def test_missing_decision_price_is_listed(root):
    both_decisions(root, lambda m: m.pop("market_data"))
    report = run(root)
    assert reason(report)["reason"] == "missing_native_fields"
    assert "c1/decision.json:metadata.market_data.close" in report["missing"]


@pytest.mark.parametrize("edit_fn", [
    lambda m: m.__setitem__("releaseAdmission", {"backend": {"commitSha": "c" * 40}, "frontend": {"commitSha": "f" * 40}}),
    lambda m: m.__setitem__("releaseAdmission", {"backend": {"commitSha": "b" * 40}, "frontend": {"commitSha": "e" * 40}}),
    lambda m: m.__setitem__("releaseAdmission", {"backend": {"commitSha": "b" * 40}}),
    lambda m: m.pop("releaseAdmission"),
    lambda m: m.update(frontend={}),
    lambda m: m.update(bff={}),
])
def test_release_admission_and_nested_layers_must_agree(root, edit_fn):
    path = root / "identity" / "deployment.json"
    value = json.loads(path.read_text())
    edit_fn(value)
    write(path, value)
    report = run(root)
    assert report["checks"]["identity"]["status"] == "unproven" and report["exit_code"] == 1


@pytest.mark.parametrize("day", [D, T])
def test_replay_sidecar_is_not_counted_or_chained(root, day):
    path = root / "store" / "normalized" / "tw_price_1m_reconciled" / day / (SYMBOL + ".json")
    if not path.is_file():
        path = next((root / "store").rglob(f"{day}/{SYMBOL}.json"))
    edit(path, evidence_mode="replay", live_or_paper_evidence=False)
    report = run(root)
    assert report["checks"]["sessions"]["session_count"] == 20
    assert report["checks"]["chain:c1"]["status"] != "passed" and report["exit_code"] == 1


def rebind(root, **release):
    chain_edit(root, "decision.json", lambda v: v["metadata"].update(runtime_id="rt-A", capital_pool_id="pool-A"))
    release = {"runtime_id": "rt-A", "capital_pool_id": "pool-A", "deployment_mode": "paper", **release}

    def put(v):
        v.update(retired_binding_id="bind-1", replacement_binding_id="bind-2",
                 retired_at="2026-11-11T09:30:00+08:00", target_open_before_retirement=True,
                 release_binding={"binding_id": "bind-2", "tenant_id": "tenant-A",
                                  "persona_capital_binding_id": "pcb-A", "persona_id": "persona-A", **release})
    chain_edit(root, "settlement.json", put)


def test_legitimate_binding_replacement_passes(root):
    rebind(root)
    assert run(root)["checks"]["chain:c1"]["status"] == "passed"


@pytest.mark.parametrize("change", [{"tenant_id": "tenant-B"}, {"persona_capital_binding_id": "pcb-B"},
                                    {"persona_id": "persona-B"}, {"tenant_id": None}])
def test_binding_replacement_across_tenant_or_persona_is_rejected(root, change):
    rebind(root, **change)
    assert run(root)["checks"]["chain:c1"]["status"] != "passed"


def test_partial_binding_replacement_is_rejected(root):
    chain_edit(root, "settlement.json", lambda v: v.update(retired_binding_id="bind-1"))
    assert reason(run(root))["reason"] == "missing_native_fields"


# ---- review round 11: native embedded settlement, replay in shared sources, live identity columns
def embed(root, **changes):
    pending = json.loads((root / CHAIN / "pending.json").read_text())
    native_copy = {k: pending[k] for k in ("decision_id", "symbol", "direction", "status", "settlement_mode", "plan", "fill")}
    native_copy.update(changes)
    edit(root / CHAIN / "decision.json", intraday_settlement=native_copy)


def test_native_embedded_pending_in_decision_json_is_accepted_when_identical(root):
    embed(root)
    assert reason(run(root))["status"] == "passed"


@pytest.mark.parametrize("changes", [
    {"decision_id": "dec-other"}, {"symbol": "2317"}, {"direction": "SHORT"}, {"status": "settled"},
    {"settlement_mode": "replay"}, {"fill": {"price": 100.0}}, {"plan": None},
])
def test_embedded_pending_must_match_the_independent_pending(root, changes):
    embed(root, **changes)
    assert reason(run(root))["status"] != "passed"


def test_embedded_pending_plan_horizon_change_is_rejected(root):
    pending = json.loads((root / CHAIN / "pending.json").read_text())
    embed(root, plan={**pending["plan"], "horizon_bars": 99})
    assert reason(run(root))["reason"] == "embedded_pending_plan"


@pytest.mark.parametrize("stamp", ["2026-11-10T17:59:00+08:00", "2026-11-10T16:00:00+08:00"])
def test_market_input_observed_at_must_equal_bar_availability(root, stamp):
    both(root, lambda v: v["decision_out"]["metadata"].update(market_input_observed_at=stamp))
    edit(root / CHAIN / "decision.json", metadata={**json.loads((root / CHAIN / "decision.json").read_text())["metadata"],
                                                    "market_input_observed_at": stamp})
    assert reason(run(root))["reason"] == "market_input_observed_conflict"


@pytest.mark.parametrize("day", [D, T])
def test_replay_envelope_in_raw_source_is_rejected_for_both_days(root, day):
    rewrite_raw(root, day, evidence_mode="replay", live_or_paper_evidence=False)
    report = run(root)
    assert reason(report)["reason"] == "replay_not_evidence" and report["verdict"] != "passed"


def test_replay_raw_source_does_not_count_a_session(root):
    day = "2026-10-13"
    before = run(root)["checks"]["sessions"]["session_count"]
    rewrite_raw(root, day, evidence_mode="replay", live_or_paper_evidence=False)
    sessions = run(root)["checks"]["sessions"]
    assert day not in sessions["sessions"] and sessions["session_count"] == before - 1
    assert {"date": day, "symbol": SYMBOL, "reason": "replay_not_evidence"} in sessions["rejected_symbol_days"]


@pytest.mark.parametrize("day", [D, T])
def test_replay_manifest_top_level_is_rejected_for_both_days(root, day):
    path = root / "store" / "normalized" / "tw_price_1m" / day / "manifest.json"
    edit(path, evidence_mode="replay")
    assert reason(run(root))["reason"] == "replay_not_evidence"


def test_replacement_binding_environment_replay_is_rejected(root):
    rebind(root, environment="replay")
    assert reason(run(root))["reason"] == "replay_not_evidence"


def test_replacement_binding_environment_paper_still_passes(root):
    rebind(root, environment="paper")
    assert reason(run(root))["status"] == "passed"


@pytest.mark.parametrize("change", [{"persona_id": "persona-B"}, {"persona_capital_binding_id": "pcb-B"}])
def test_live_observation_persona_columns_must_match_the_chain(root, change):
    edit(root / "live_intraday.json", observation={**LIVE_OBS, **change})
    assert run(root)["checks"]["live_intraday"]["reason"] == "live_observation_not_traceable"


def test_live_observation_with_matching_or_absent_persona_columns_passes(root):
    assert run(root)["checks"]["live_intraday"]["status"] == "passed"
    edit(root / "live_intraday.json", observation={**LIVE_OBS, "persona_id": "persona-A", "persona_capital_binding_id": "pcb-A"})
    assert run(root)["checks"]["live_intraday"]["status"] == "passed"


# ---- round 12: supplier fetch time, quarantine eligibility, snapshot/observation identity, explicit null fill
LATE = "2026-11-11T11:00:00Z"  # 19:00 Taipei, after the 17:00 fill and the 18:00 grade


@pytest.mark.parametrize("day", [D, T, "2026-10-12"])
def test_supplier_fetched_at_in_envelope_quota_meta_must_match(root, day):
    before = run(root)["checks"]["sessions"]["session_count"]
    rewrite_raw(root, day, quota_meta={"fetched_at": LATE})
    report = run(root)
    sessions = report["checks"]["sessions"]
    assert {"date": day, "symbol": SYMBOL, "reason": "raw_source_fetched_at_mismatch"} in sessions["rejected_symbol_days"]
    assert day not in sessions["sessions"] and sessions["session_count"] == before - 1
    if day != "2026-10-12":
        assert reason(report)["reason"] == "raw_source_fetched_at_mismatch" and report["verdict"] == "unproven"


@pytest.mark.parametrize("day", [D, T])
def test_component_available_after_reconciled_is_rejected(root, day):
    path = root / RECDIR / day / (SYMBOL + ".json")
    value = json.loads(path.read_text())
    value["source_refs"]["volume_basis"] = {**(value["source_refs"].get("volume_basis") or {}), "component_available_at": LATE}
    write(path, value)
    assert reason(run(root))["reason"] == "component_after_reconciled"


def quarantine_file(root):
    return next((root / "store" / "normalized" / "tw_price_1m_quarantine").glob("*/*.json"))


@pytest.mark.parametrize("changes", [{"evidence_mode": "replay"}, {"live_or_paper_evidence": False},
                                     {"quarantined_at": "2025-01-01T00:00:00Z"}, {"waived": True},
                                     {"resolved_at": "2026-11-30T00:00:00Z", "resolution": "operator_waiver: x"}])
def test_ineligible_quarantine_record_is_not_counted(root, changes):
    edit(quarantine_file(root), **changes)
    report = run(root)
    assert not report["checks"]["sessions"]["quarantined"] and report["verdict"] == "unproven"
    assert report["checks"]["sessions"]["reason"] in ("quarantine_record_rejected", "no_quarantine_with_reason")


def test_replay_marked_quarantine_manifest_entry_is_not_counted(root):
    path = root / "store" / "normalized" / "tw_price_1m" / "2026-10-12" / "manifest.json"
    value = json.loads(path.read_text())
    value["symbols"]["2317"]["evidence_mode"] = "replay"
    write(path, value)
    assert not run(root)["checks"]["sessions"]["quarantined"]


def test_formally_waived_quarantine_is_not_counted(root):
    store = IntradayStore(root / "store", usage_fn=lambda p: SimpleNamespace(free=10**13), clock=STORE_CLOCK)
    record_waiver(store, "2317", "2026-10-12", operator="op", reason="r", clock=lambda: datetime(2026, 11, 30, tzinfo=timezone.utc))
    report = run(root)
    assert not report["checks"]["sessions"]["quarantined"] and report["verdict"] == "unproven"


def test_snapshot_id_must_agree_between_decision_and_decision_out(root):
    chain_edit(root, "decision.json", lambda v: v["metadata"].update(market_input_snapshot_id="A"))
    both(root, lambda v: v["decision_out"]["metadata"].update(market_input_snapshot_id="B"))
    assert reason(run(root))["reason"] == "identity_conflict"


@pytest.mark.parametrize("change", [{"metadata": {"tenant_id": "tenant-B"}}, {"metadata": {"binding_id": "bind-2"}}])
def test_live_observation_inner_identity_must_not_contradict_top_level(root, change):
    edit(root / "live_intraday.json", observation={**LIVE_OBS, **change})
    assert run(root)["checks"]["live_intraday"]["status"] != "passed"


@pytest.mark.parametrize("name", ["pending.json", "settlement.json"])
def test_pending_without_fill_key_is_missing_but_explicit_null_passes(root, name):
    if name == "settlement.json":
        chain_edit(root, "decision.json", lambda v: v.update(intraday_settlement={"decision_id": "dec-1", "symbol": SYMBOL,
                   "direction": "LONG", "status": st.STATUS_PENDING, "settlement_mode": st.SETTLEMENT_MODE}))
        chain_edit(root, "pending.json", lambda v: None)
        report = run(root)
        assert any("intraday_settlement.fill" in m for m in report["missing"])
        return
    chain_edit(root, name, lambda v: v.pop("fill"))
    report = run(root)
    assert reason(report)["status"] == "unproven" and any("pending.json:fill" in m for m in report["missing"])


# ---- round 13: snapshot lineage, volume-basis detail times, supplier publication time
def both_lineage(root, fn):
    chain_edit(root, "decision.json", lambda v: fn(v["metadata"]))
    both(root, lambda v: fn(v["decision_out"]["metadata"]))


def test_snapshot_lineage_of_another_symbol_is_rejected(root):
    both_lineage(root, lambda m: m.update(market_input_lineage=lineage("2317")))
    assert reason(run(root))["reason"] == "snapshot_lineage_other_symbol_or_day"


def test_snapshot_lineage_of_another_day_or_wrong_shard_is_rejected(root):
    both_lineage(root, lambda m: m.update(market_input_lineage=lineage(sha="c" * 64)))
    assert reason(run(root))["reason"] == "snapshot_lineage_shard_mismatch"


def test_snapshot_ref_must_name_the_one_snapshot_id(root):
    other = "source-ingest://snapshots/mss-" + "b" * 24
    chain_edit(root, "decision.json", lambda v: v["metadata"].update(market_input_ref=other))
    assert reason(run(root))["reason"] == "snapshot_ref_conflict"


def test_market_data_source_ref_must_name_the_snapshot(root):
    other = "source-ingest://snapshots/mss-" + "b" * 24
    both_lineage(root, lambda m: (m.update(market_input_ref=other), m["market_data"].update(source_ref=other)))
    assert reason(run(root))["reason"] == "snapshot_ref_conflict"


@pytest.mark.parametrize("key", ["market_input_lineage", "market_input_snapshot_id", "market_input_ref"])
def test_missing_snapshot_stamp_is_listed(root, key):
    chain_edit(root, "decision.json", lambda v: v["metadata"].pop(key))
    report = run(root)
    assert reason(report)["reason"] == "missing_native_fields" and any(key in m for m in report["missing"])


def test_k4_lineage_with_the_real_shard_sha_passes(root):
    assert run(root)["verdict"] == "passed"


def basis_record(root, day, fn):
    path = root / RECDIR / day / (SYMBOL + ".json")
    value = json.loads(path.read_text())
    fn(value["source_refs"].setdefault("volume_basis", {}))
    write(path, value)


COMPONENT = {"category": "block", "shares": "1", "unit": "shares", "market": "TWSE", "ref": {"line_sha256": "d" * 64}}


CATEGORIES = ("intraday_odd", "afterhours_odd", "afterhours_fixed", "block")
OFFICIAL_TOTAL = 271 * 100 * 1000


def with_components(basis, avail="2026-11-11T08:00:00+00:00", top=None, categories=CATEGORIES):
    comps = [{**COMPONENT, "category": k, "available_at": avail} for k in categories]
    basis.update(status="ok", basis="official_total_minus_non_regular_categories", components=comps,
                 component_available_at=top or avail, non_regular_total=str(len(comps)),
                 comparable_volume=str(OFFICIAL_TOTAL - len(comps)))


def test_volume_basis_components_consistent_with_max_pass(root):
    basis_record(root, T, with_components)
    assert run(root)["verdict"] == "passed"


@pytest.mark.parametrize("fn", [
    lambda b: with_components(b, avail="2026-11-11T11:00:00+00:00", top="2026-11-11T08:00:00+00:00"),  # 19:00 detail > 17:00 reconciled
    lambda b: with_components(b, avail="2026-11-11T11:00:00+00:00"),
    lambda b: (with_components(b), b["components"][0].update(available_at=None)),
    lambda b: (with_components(b), b.update(status="pending")),
    lambda b: (with_components(b), b.update(status="unavailable")),
])
def test_volume_basis_detail_times_and_status_are_verified(root, fn):
    basis_record(root, T, fn)
    report = run(root)
    assert report["verdict"] != "passed" and report["checks"]["chain:c1"]["status"] != "passed"


@pytest.mark.parametrize("missing", CATEGORIES)
def test_volume_basis_with_a_missing_category_is_refused_and_named(root, missing):
    basis_record(root, T, lambda b: with_components(b, categories=[k for k in CATEGORIES if k != missing]))
    report = run(root)
    assert report["verdict"] != "passed" and reason(report)["reason"] == "volume_component_category_missing"
    assert any(missing in m for m in report["missing"])


@pytest.mark.parametrize("fn", [
    lambda b: b["components"].append(dict(b["components"][0])),                      # duplicate category
    lambda b: b["components"][0].update(category="other"),                           # unsupported category
    lambda b: b["components"][0].update(market=None),                                # unbound market
    lambda b: b["components"][0].update(shares="-1"),                                # negative amount
    lambda b: b["components"][0].update(unit="gallons"),                             # unsupported unit
    lambda b: b.update(comparable_volume="1"),                                       # not total minus components
])
def test_volume_basis_malformed_components_are_refused(root, fn):
    basis_record(root, T, lambda b: (with_components(b), fn(b)))
    assert run(root)["checks"]["chain:c1"]["status"] != "passed" and run(root)["verdict"] != "passed"


def test_volume_basis_null_detail_time_is_named(root):
    basis_record(root, T, lambda b: (with_components(b), b["components"][0].update(available_at=None)))
    assert any("components[0].available_at" in m for m in run(root)["missing"])


def test_volume_basis_without_components_keeps_its_legal_shape(root):
    basis_record(root, T, lambda b: b.update(status="ok", basis="official_total", components=[]))
    assert run(root)["verdict"] == "passed"


@pytest.mark.parametrize("day", [D, T])
def test_provider_published_after_fetch_is_rejected(root, day):
    # formal adapter row: fetched 16:00 Taipei, supplier says published 19:00
    rebuild_day(root, day, published=f"{day}T11:00:00Z", fetched=f"{day}T08:00:00Z", clock=f"{day}T09:00:00+00:00")
    report = run(root)
    assert report["verdict"] != "passed" and report["checks"]["chain:c1"]["reason"] == "published_after_fetched"


def test_provider_published_before_fetch_passes_and_absent_is_not_invented(root):
    rebuild_day(root, T, published=f"{T}T07:55:00Z", fetched=f"{T}T08:00:00Z", clock=f"{T}T09:00:00+00:00")
    assert run(root)["verdict"] == "passed"


def test_published_after_fetch_in_a_counted_session_drops_the_day(root):
    day = "2026-10-12"
    rebuild_day(root, day, published=f"{day}T11:00:00Z", fetched=f"{day}T08:00:00Z", clock=f"{day}T09:00:00+00:00")
    report = run(root)
    sessions = report["checks"]["sessions"]
    print(sessions["session_count"], sessions["rejected_symbol_days"])
    assert day not in sessions["sessions"] and report["verdict"] != "passed"


# ---- round 14: every symbol-day a snapshot cites is itself verified; native snapshot identity
PREV = "2026-11-09"


def two_day(root, **kw):
    """Add the prior session D-1 and make decision and decision_out cite a real two-day snapshot."""
    rebuild_day(root, PREV, **kw)
    sha = json.loads((root / RECDIR_REL / PREV / (SYMBOL + ".json")).read_text())["source_refs"]["minute"]["shard_sha256"]
    value = {"source_ids": ["finmind:TaiwanStockKBar"], "connector_ids": ["tw-finmind-kbar-1m"],
             "content_refs": [f"intraday-store://tw_price_1m/{PREV}/{SYMBOL}?sha256={sha}",
                              f"intraday-store://tw_price_1m/{D}/{SYMBOL}?sha256={SNAP['sha']}"],
             "ingest_run_ids": [f"intraday-reconcile-{PREV}", f"intraday-reconcile-{D}"]}
    both_lineage(root, lambda m: m.update(market_input_lineage=json.loads(json.dumps(value))))
    return value


def prev_record(root, fn):
    path = root / RECDIR_REL / PREV / (SYMBOL + ".json")
    value = json.loads(path.read_text())
    fn(value)
    write(path, value)


def test_two_day_snapshot_with_real_prior_day_passes(root):
    two_day(root)
    assert run(root)["verdict"] == "passed"


@pytest.mark.parametrize("fn", [
    lambda v: v.update(evidence_mode="replay"),
    lambda v: v.update(withheld=True),
    lambda v: v.update(waived=True),
    lambda v: v.update(outcome="fail"),
    lambda v: v.update(reconciled_at="2026-11-11T09:00:00Z", bar_availability_ts="2026-11-11T09:00:00Z"),
    lambda v: v.pop("bar_availability_ts"),
])
def test_cited_prior_day_must_itself_be_valid_evidence(root, fn):
    two_day(root)
    prev_record(root, fn)
    report = run(root)
    assert report["verdict"] != "passed" and report["exit_code"] != 0
    assert report["checks"]["chain:c1"]["status"] != "passed"


def test_cited_prior_day_missing_original_is_named(root):
    two_day(root)
    (root / RECDIR_REL / PREV / (SYMBOL + ".json")).unlink()
    report = run(root)
    assert report["checks"]["chain:c1"]["status"] != "passed" and any(PREV in m for m in report["missing"])


def test_other_twenty_sessions_do_not_cover_a_bad_cited_day(root):
    two_day(root)
    prev_record(root, lambda v: v.update(withheld=True))
    report = run(root)
    assert report["checks"]["sessions"]["session_count"] >= probe.MIN_SESSIONS
    assert report["verdict"] != "passed"


@pytest.mark.parametrize("fn,why", [
    (lambda m: m["market_input_lineage"].pop("ingest_run_ids"), "ingest_run_ids"),
    (lambda m: m["market_input_lineage"].update(ingest_run_ids=[]), "ingest_run_ids"),
])
def test_missing_lineage_run_ids_are_named(root, fn, why):
    two_day(root)
    chain_edit(root, "decision.json", lambda v: fn(v["metadata"]))
    report = run(root)
    assert report["checks"]["chain:c1"]["reason"] == "missing_native_fields" and any(why in m for m in report["missing"])


def test_unrelated_ingest_run_is_rejected(root):
    two_day(root)
    chain_edit(root, "decision.json", lambda v: v["metadata"]["market_input_lineage"].update(ingest_run_ids=["unrelated-run"]))
    assert run(root)["checks"]["chain:c1"]["reason"] in {"snapshot_lineage_run_mismatch", "snapshot_lineage_conflict"}


def test_layers_must_carry_the_same_lineage(root):
    two_day(root)
    both(root, lambda v: v["decision_out"]["metadata"]["market_input_lineage"].update(ingest_run_ids=["unrelated-run"]))
    assert run(root)["checks"]["chain:c1"]["reason"] in {"snapshot_lineage_run_mismatch", "snapshot_lineage_conflict"}


@pytest.mark.parametrize("snap", ["unknown", "mss-" + "A" * 24, "mss-" + "a" * 23, "mss-" + "a" * 25, "mss-" + "g" * 24])
def test_snapshot_id_must_be_native(root, snap):
    ref = f"source-ingest://snapshots/{snap}"
    def fn(m):
        m.update(market_input_snapshot_id=snap, market_input_ref=ref)
        m["market_data"]["source_ref"] = ref
    both_lineage(root, fn)
    assert run(root)["checks"]["chain:c1"]["reason"] == "snapshot_id_not_native"


# ---- round 15: stamped shard originals, replay marks in native originals, per-file lineage gaps
def resync_shard(root, day, mutate):
    """Rewrite the stored shard rows and keep the manifest and sidecar shard hashes consistent with them."""
    import gzip
    shard = root / "store" / "normalized" / "tw_price_1m" / day / (SYMBOL + ".jsonl.gz")
    with gzip.open(shard, "rt") as handle:
        rows = [json.loads(x) for x in handle if x.strip()]
    mutate(rows)
    with gzip.open(shard, "wt") as handle:
        handle.write("\n".join(json.dumps(r) for r in rows) + "\n")
    sha = hashlib.sha256(shard.read_bytes()).hexdigest()
    manifest = shard.parent / "manifest.json"
    value = json.loads(manifest.read_text())
    value["symbols"][SYMBOL]["shard_sha256"] = sha
    write(manifest, value)
    sidecar = root / RECDIR / day / (SYMBOL + ".json")
    rec = json.loads(sidecar.read_text())
    rec["shard_sha256"] = rec["source_refs"]["minute"]["shard_sha256"] = sha
    write(sidecar, rec)


@pytest.mark.parametrize("day", [D, T])
@pytest.mark.parametrize("index", [0, 4])
@pytest.mark.parametrize("field", ["reconciled_at", "bar_availability_ts"])
def test_original_shard_stamp_later_than_sidecar_is_rejected(root, day, index, field):
    rebuild_day(root, day)  # sidecar stamps 17:00 +08
    def late(rows):
        rows[index][field] = f"{day}T19:00:00+08:00"
    resync_shard(root, day, late)
    report = run(root)
    assert report["verdict"] != "passed" and report["exit_code"] != 0
    assert reason(report)["reason"] in {"original_reconciled_at_conflict", "original_availability_conflict"}


def test_pre_reconciliation_null_shard_stamps_are_kept(root):
    assert run(root)["verdict"] == "passed"


@pytest.mark.parametrize("target", ["identity/deployment.json", "identity/version.json", "mount.json"])
@pytest.mark.parametrize("mark", [{"evidence_mode": "replay"}, {"live_or_paper_evidence": False}])
def test_replay_mark_in_identity_or_mount_original_is_rejected(root, target, mark):
    edit(root / target, **mark)
    report = run(root)
    assert report["verdict"] != "passed" and report["exit_code"] != 0
    assert any(c.get("reason") == "replay_not_evidence" for c in report["checks"].values() if isinstance(c, dict))


@pytest.mark.parametrize("mark", [{"evidence_mode": "replay"}, {"live_or_paper_evidence": False}])
def test_replay_mark_in_raw_row_of_d1_is_rejected(root, mark):
    def stamp(rows):
        rows[0].update(mark)
        return rows
    resync_raw(root, T, stamp)
    sidecar = root / RECDIR / T / (SYMBOL + ".json")
    rec = json.loads(sidecar.read_text())
    rec["source_refs"]["minute"]["raw_response_hash"] = json.loads(
        (root / "store" / "normalized" / "tw_price_1m" / T / "manifest.json").read_text())["symbols"][SYMBOL]["raw_response_hash"]
    write(sidecar, rec)
    report = run(root)
    assert report["verdict"] != "passed" and reason(report)["reason"] == "replay_not_evidence"


def pop_lineage(root, key_for):
    """key_for(file) -> the lineage key removed from that file's copy (None keeps it)."""
    for name in ("decision.json", "pending.json", "settlement.json"):
        key = key_for(name)
        if key:
            chain_edit(root, name, lambda v, k=key, n=name: (v["metadata"] if n == "decision.json"
                       else v["decision_out"]["metadata"])["market_input_lineage"].pop(k))


@pytest.mark.parametrize("key", ["ingest_run_ids", "source_ids", "connector_ids"])
def test_lineage_gap_lists_decision_file_and_decision_out_with_full_names(root, key):
    pop_lineage(root, lambda n: key if n != "settlement.json" else key)
    report = run(root)
    assert reason(report)["reason"] == "missing_native_fields"
    assert {f"c1/decision.json:metadata.market_input_lineage.{key}",
            f"c1/pending.json:decision_out:metadata.market_input_lineage.{key}"} <= set(report["missing"])


def test_lineage_gap_with_different_keys_lists_each_file_and_key(root):
    pop_lineage(root, lambda n: {"decision.json": "ingest_run_ids"}.get(n))
    chain_edit(root, "pending.json", lambda v: v["decision_out"]["metadata"]["market_input_lineage"].pop("source_ids"))
    chain_edit(root, "settlement.json", lambda v: v["decision_out"]["metadata"]["market_input_lineage"].pop("source_ids"))
    miss = set(run(root)["missing"])
    assert {"c1/decision.json:metadata.market_input_lineage.ingest_run_ids",
            "c1/pending.json:decision_out:metadata.market_input_lineage.source_ids"} <= miss


# ---- round 16: stored-original waivers, duplicate keys, per-file lineage gaps, producer and live contradictions
def sessions_ok(report):
    return report["verdict"] != "passed" or report["checks"]["chain:c1"]["status"] != "passed"


@pytest.mark.parametrize("mutate", [lambda rows: rows[0].update(waived=True),
                                    lambda rows: rows[0].update(replication_eligible=False)])
def test_stored_shard_waiver_or_ineligibility_is_rejected(root, mutate):
    resync_shard(root, T, mutate)
    report = run(root)
    assert report["verdict"] != "passed" and report["exit_code"] == 1
    assert reason(report)["status"] != "passed"


def test_manifest_entry_waived_is_rejected(root):
    manifest = root / "store" / "normalized" / "tw_price_1m" / T / "manifest.json"
    value = json.loads(manifest.read_text())
    value["symbols"][SYMBOL]["waived"] = True
    write(manifest, value)
    report = run(root)
    assert report["verdict"] != "passed" and reason(report)["status"] != "passed"


@pytest.mark.parametrize("field,value", [("row_count", 0), ("content_hash", "0" * 64)])
def test_sidecar_count_and_content_hash_must_match_original(root, field, value):
    sidecar = root / RECDIR / T / (SYMBOL + ".json")
    rec = json.loads(sidecar.read_text())
    rec[field] = value
    write(sidecar, rec)
    report = run(root)
    assert report["verdict"] != "passed" and reason(report)["status"] != "passed"


def test_duplicate_replay_key_in_minute_manifest_is_rejected(root):
    manifest = root / "store" / "normalized" / "tw_price_1m" / T / "manifest.json"
    manifest.write_text(manifest.read_text().replace("{", '{"replay": true, "replay": false,', 1))
    report = run(root)
    assert report["verdict"] != "passed" and reason(report)["reason"] == "duplicate_key"


def test_duplicate_key_in_shard_row_is_rejected(root):
    import gzip
    shard = root / "store" / "normalized" / "tw_price_1m" / T / (SYMBOL + ".jsonl.gz")
    with gzip.open(shard, "rt") as handle:
        lines = [x for x in handle if x.strip()]
    lines[0] = lines[0].replace("{", '{"replay": true, "replay": false,', 1)
    with gzip.open(shard, "wt") as handle:
        handle.write("".join(lines))
    report = run(root)
    assert report["verdict"] != "passed" and reason(report)["status"] != "passed"


@pytest.mark.parametrize("name", ["pending.json", "settlement.json"])
def test_single_file_lineage_gap_is_named_before_mismatch(root, name):
    chain_edit(root, name, lambda v: v["decision_out"]["metadata"]["market_input_lineage"].pop("source_ids"))
    report = run(root)
    assert reason(report)["reason"] == "missing_native_fields"
    stem = name.split(".")[0]
    assert f"c1/{name}:decision_out:metadata.market_input_lineage.source_ids" in report["missing"] or any(
        stem in m and "source_ids" in m for m in report["missing"])


def test_source_worker_contradiction_is_rejected(root):
    chain_edit(root, "decision.json", lambda v: v["metadata"].update(source_worker="paper-signal-producer"))
    for name in ("pending.json", "settlement.json"):
        chain_edit(root, name, lambda v: v["decision_out"]["metadata"].update(source_worker="different-producer"))
    report = run(root)
    assert report["verdict"] != "passed" and reason(report)["reason"] == "identity_conflict"


def test_live_observation_fill_price_is_rejected(root):
    live = root / "live_intraday.json"
    value = json.loads(live.read_text())
    value["observation"]["fill"] = {"price": 101.5}
    write(live, value)
    report = run(root)
    assert report["verdict"] != "passed" and report["checks"]["live_intraday"]["status"] != "passed"


# ---- review round 17: strict quarantine manifest, original minutes, native paper identity, unavailable live
def test_quarantine_manifest_duplicate_key_is_rejected(root):
    path = root / "store/normalized/tw_price_1m" / "2026-10-12" / "manifest.json"
    text_ = path.read_text()
    path.write_text(text_.rstrip().rstrip("}") + ', "replay": true, "replay": false}')
    report = run(root)
    assert report["verdict"] != "passed"
    assert any(b["reason"] == "duplicate_key" for b in report["checks"]["sessions"]["rejected_symbol_days"])


def edit_d1_sidecar(root, fn):
    path = root / RECDIR / T / (SYMBOL + ".json")
    value = json.loads(path.read_text())
    fn(value)
    write(path, value)


def test_d1_observed_open_not_from_original_minutes_is_rejected(root):
    edit_d1_sidecar(root, lambda v: v["observed"].update(open="999"))
    report = run(root)
    assert report["verdict"] != "passed" and reason(report)["status"] != "passed"
    assert report["checks"]["sessions"]["rejected_symbol_days"][0]["reason"] == "observed_not_original_minutes"


def test_content_hash_forged_in_all_three_places_is_rejected(root):
    fake = "e" * 64
    edit_d1_sidecar(root, lambda v: (v.update(content_hash=fake), v["source_refs"]["minute"].update(content_hash=fake)))
    mpath = root / "store/normalized/tw_price_1m" / T / "manifest.json"
    manifest = json.loads(mpath.read_text())
    manifest["symbols"][SYMBOL]["content_hash"] = fake
    manifest["content_hash"] = probe._sha256(probe._canonical(  # a forger also refreshes the day summary
        {s: [e.get("status"), e.get("content_hash")] for s, e in sorted(manifest["symbols"].items())}))
    write(mpath, manifest)
    report = run(root)
    assert report["verdict"] != "passed"
    assert report["checks"]["sessions"]["rejected_symbol_days"][0]["reason"] == "content_hash_not_original"


def test_replay_source_worker_in_all_three_copies_is_rejected(root):
    chain_edit(root, "decision.json", lambda v: v.update(source_worker="replay"))
    for name in ("pending.json", "settlement.json"):
        chain_edit(root, name, lambda v: v["decision_out"].update(source_worker="replay"))
    report = run(root)
    assert report["verdict"] != "passed" and reason(report)["status"] != "passed"


@pytest.mark.parametrize("key", ["is_real_order", "is_real_capital"])
def test_real_order_or_capital_decision_is_rejected(root, key):
    chain_edit(root, "decision.json", lambda v: v["metadata"].update({key: True}))
    report = run(root)
    assert report["verdict"] != "passed" and reason(report)["reason"] == "not_paper_signal_producer_record"


@pytest.mark.parametrize("name", ["decision.json", "pending.json", "settlement.json"])
def test_missing_paper_identity_is_named_per_file(root, name):
    def drop(v):
        (v if name == "decision.json" else v["decision_out"]).pop("source_worker")
    chain_edit(root, name, drop)
    report = run(root)
    assert reason(report)["reason"] == "missing_native_fields"
    assert any(name in m and "source_worker" in m for m in report["missing"])


@pytest.mark.parametrize("extra", [{"status": "settled"}, {"price": 101.5}, {"price_observed_at": "2026-11-11T10:00:00+08:00"},
                                   {"settlement_mode": "delayed_simulated"}])
def test_live_observation_with_settled_price_or_time_is_rejected(root, extra):
    live = root / "live_intraday.json"
    value = json.loads(live.read_text())
    value["observation"].update(extra)
    write(live, value)
    report = run(root)
    assert report["verdict"] != "passed" and report["checks"]["live_intraday"]["status"] != "passed"


def rec_edit(root, day, fn):
    path = root / RECDIR / day / (SYMBOL + ".json")
    value = json.loads(path.read_text())
    fn(value)
    write(path, value)


@pytest.mark.parametrize("day", [D, T, "2026-10-12"])
def test_official_contradicting_the_minutes_is_not_adopted(root, day):
    rec_edit(root, day, lambda r: r["official"].update(close="120"))  # tolerance 0.5 against observed 104
    report = run(root)
    assert report["verdict"] != "passed" or day == "2026-10-12"  # 20 other real days remain enough to count
    rejected = [b for b in report["checks"]["sessions"]["rejected_symbol_days"] if b["date"] == day]
    assert rejected and rejected[0]["reason"].startswith("official_minute_contradiction:price_outside_tolerance")
    assert day not in report["checks"]["sessions"]["sessions"]


@pytest.mark.parametrize("day", [D, T, "2026-10-12"])
@pytest.mark.parametrize("drop", ["whole", "close"])
def test_missing_official_is_unproven_and_named(root, day, drop):
    rec_edit(root, day, lambda r: r.pop("official") if drop == "whole" else r["official"].pop("close"))
    report = run(root)
    assert day not in report["checks"]["sessions"]["sessions"] and report["verdict"] != "passed"
    assert any(m.endswith(f"{day}/{SYMBOL}.json:official.close") for m in report["missing"])


def test_official_volume_contradicting_the_minutes_is_not_adopted(root):
    rec_edit(root, T, lambda r: r["official"].update(volume="1"))
    assert run(root)["verdict"] != "passed"


def test_official_within_tolerance_still_passes(root):
    rec_edit(root, T, lambda r: r["official"].update(close="104.4"))
    assert run(root)["verdict"] == "passed"


@pytest.mark.parametrize("extra", [{"tenant_id": "tenant-B"}, {"binding_id": "bind-2"}, {"symbol": "2317"},
                                   {"persona_id": "persona-B"}, {"persona_capital_binding_id": "pcb-B"},
                                   {"metadata": {"persona_id": "persona-B"}}])
def test_live_envelope_identity_conflicting_is_rejected(root, extra):
    edit(root / "live_intraday.json", **extra)
    report = run(root)
    assert report["verdict"] != "passed" and report["checks"]["live_intraday"]["status"] != "passed"


def test_live_envelope_identity_agreeing_is_accepted(root):
    edit(root / "live_intraday.json", tenant_id="tenant-A", binding_id="bind-1", symbol=SYMBOL, persona_id="persona-A")
    assert run(root)["checks"]["live_intraday"]["status"] == "passed"


# ---- review round 19
def passed(report, name="chain:c1"):
    return report["checks"][name]["status"] == "passed"


def test_conflicting_copy_of_one_decision_rejects_both_but_unrelated_stays(root):
    shutil.copytree(root / "chains" / "c1", root / "chains" / "c2")
    chain_edit(root, "../c2/grade.json", lambda v: v.update(graded_at="2026-11-11T09:01:00+08:00"))
    report = run(root)
    assert not passed(report) and not passed(report, "chain:c2") and report["exit_code"] == 1
    assert report["checks"]["chain:c1"]["reason"] == "conflicting_decision_originals"


def test_second_copy_missing_pending_conflicts(root):
    shutil.copytree(root / "chains" / "c1", root / "chains" / "c2")
    (root / "chains" / "c2" / "pending.json").unlink()
    report = run(root)
    assert not passed(report) and report["exit_code"] == 1


def test_unrelated_decision_chain_is_verified_independently(root):
    shutil.copytree(root / "chains" / "c1", root / "chains" / "c2")
    for name in ("decision", "pending", "settlement", "grade"):
        path = root / "chains" / "c2" / (name + ".json")
        path.write_text(path.read_text().replace("dec-1", "dec-9"))
    report = run(root)
    assert report["checks"]["chain:c1"]["reason" if False else "status"] == "passed"


@pytest.mark.parametrize("edits", [
    {"retired_at": "2026-11-11T08:00:00+08:00"}, {"target_open_before_retirement": False},
    {"retired_at": None}, {"target_open_before_retirement": None}])
def test_retirement_before_target_open_is_not_a_fill(root, edits):
    rebind(root)
    chain_edit(root, "settlement.json", lambda v: v.update(edits))
    assert not passed(run(root))


@pytest.mark.parametrize("release", [{"deployment_mode": "live"}, {"capital_pool_id": "pool-B"}])
def test_release_binding_must_stay_paper_and_same_pool(root, release):
    rebind(root, **release)
    assert not passed(run(root))
    rebind(root)
    assert passed(run(root))


@pytest.mark.parametrize("fill", [{"symbol": "2317"}, {"tenant_id": "tenant-B"}, {"decision_id": "dec-2"}])
def test_fill_identity_conflict_is_rejected(root, fill):
    chain_edit(root, "settlement.json", lambda v: v["fill"].update(fill))
    assert not passed(run(root))


def test_fill_matching_identity_still_passes(root):
    chain_edit(root, "settlement.json", lambda v: v["fill"].update(symbol=SYMBOL, tenant_id="tenant-A", decision_id="dec-1"))
    assert passed(run(root))


def _t_manifest(root):
    return root / "store" / "normalized" / "tw_price_1m" / T / "manifest.json"


@pytest.mark.parametrize("edits", [{"symbol_count": 0, "row_count": 0, "content_hash": "0" * 64},
                                   {"row_count": 1}, {"symbol_count": 7}, {"content_hash": "a" * 64}])
def test_manifest_day_summary_is_recomputed(root, edits):
    edit(_t_manifest(root), **edits)
    report = run(root)
    assert not passed(report) and report["checks"]["sessions"]["session_count"] == 20


@pytest.mark.parametrize("key", ["waived", "replication_eligible"])
def test_sidecar_without_explicit_non_waiver_is_rejected(root, key):
    path = root / RECDIR_REL / T / (SYMBOL + ".json")
    value = json.loads(path.read_text())
    del value[key]
    write(path, value)
    report = run(root)
    assert not passed(report) and report["checks"]["sessions"]["session_count"] == 20


# ---- review round 20: decision identity across layers, successor runtime/mode/time, quarantine day summary
@pytest.mark.parametrize("key", ["runtime_id", "signal_id", "capital_pool_id"])
@pytest.mark.parametrize("where", ["top", "metadata"])
def test_decision_json_identity_must_match_producer_originals(root, key, where):
    both(root, lambda v: v["decision_out"].update({key: "x-1"}))
    assert passed(run(root))
    chain_edit(root, "decision.json", lambda v: (v if where == "top" else v["metadata"]).update({key: "x-2"}))
    assert reason(run(root))["reason"] == "identity_conflict"


@pytest.mark.parametrize("release", [{"runtime_id": "rt-B"}, {"runtime_id": None}, {"deployment_mode": None},
                                     {"capital_pool_id": None}])
def test_successor_must_keep_runtime_and_state_paper(root, release):
    rebind(root, **release)
    result = reason(run(root))
    assert result["status"] != "passed"
    if list(release.values()) == [None]:
        assert result["reason"] == "missing_native_fields"


def test_retirement_after_grading_is_rejected(root):
    rebind(root)
    chain_edit(root, "settlement.json", lambda v: v.update(retired_at="2027-01-01T10:00:00+08:00"))
    assert not passed(run(root))


def test_isolated_day_needs_its_own_valid_summary(root):
    add_day(IntradayStore(root / "store", clock=STORE_CLOCK), "2317", "2026-11-12", quarantine=True)
    assert run(root)["checks"]["sessions"]["quarantined"] and len(run(root)["checks"]["sessions"]["quarantined"]) == 2
    edit(root / "store" / "normalized" / "tw_price_1m" / "2026-11-12" / "manifest.json",
         symbol_count=0, row_count=0, content_hash="0" * 64)
    sessions = run(root)["checks"]["sessions"]
    assert all(q["date"] != "2026-11-12" for q in sessions["quarantined"])
    assert any(b["date"] == "2026-11-12" and b.get("quarantine") for b in sessions["rejected_symbol_days"])


def _chain_edit(root, name, fn):
    path = root / "chains" / "c1" / name
    value = json.loads(path.read_text())
    fn(value)
    write(path, value)


@pytest.mark.parametrize("key,val", [("artifact_checksum", "b" * 64), ("artifact_registry_id", "reg-2")])
def test_decision_json_artifact_identity_must_match_copies(root, key, val):
    _chain_edit(root, "decision.json", lambda v: v["metadata"].update({key: val}))
    assert run(root)["verdict"] != "passed"


def test_action_direction_conflict_is_rejected(root):
    for name in ("decision.json", "pending.json", "settlement.json"):
        _chain_edit(root, name, lambda v: (v.get("decision_out") or v).update({"action": "SELL"}))
    assert run(root)["verdict"] != "passed"


def test_missing_artifact_identity_is_unproven(root):
    _chain_edit(root, "decision.json", lambda v: v["metadata"].pop("artifact_checksum"))
    assert run(root)["verdict"] != "passed"


def test_manifest_schema_must_be_formal(root):
    path = root / "store/normalized/tw_price_1m" / T / "manifest.json"
    edit(path, schema_version="tw_price_daily_manifest.v1")
    assert run(root)["verdict"] != "passed"


def test_reconciliation_schema_must_be_formal(root):
    edit(root / RECDIR_REL / D / (SYMBOL + ".json"), schema_version="tw_price_daily_reconciliation.v1")
    assert run(root)["verdict"] != "passed"


def test_profile_build_mode_conflict_is_rejected(root):
    path = root / "identity" / "deployment.json"
    value = json.loads(path.read_text())
    value["buildMode"] = {**LIVE, "VITE_BFF_REAL_WRITES": "true", "VITE_BFF_ALLOW_DEV_STUB_WRITES": "true"}
    write(path, value)
    assert run(root)["checks"]["identity"]["reason"] == "profile_build_mode_conflict"


def test_operator_live_profile_is_accepted(root):
    path = root / "identity" / "deployment.json"
    value = json.loads(path.read_text())
    value.update(deploymentProfile="operator-live", buildMode={**LIVE, "VITE_BFF_REAL_WRITES": "true", "VITE_BFF_ALLOW_DEV_STUB_WRITES": "false"})
    write(path, value)
    assert run(root)["verdict"] == "passed"


def _edit_json(root, rel, fn):
    path = root / rel
    value = json.loads(path.read_text())
    fn(value)
    write(path, value)


@pytest.mark.parametrize("fn", [
    lambda v: v["buildMode"].update(VITE_BFF_MODE="mock"),
    lambda v: v["buildMode"].update(VITE_BFF_FALLBACK="stub"),
    lambda v: v["buildMode"].update(VITE_BFF_EMBEDDED_BEARER_TOKEN="true"),
])
def test_manifest_must_be_live_strict(root, fn):
    _edit_json(root, "identity/deployment.json", fn)
    assert run(root)["checks"]["identity"]["reason"] == "profile_auth_posture_inconsistent"


@pytest.mark.parametrize("fn", [
    lambda v: v["config_posture"].update(auth_stub=True),
    lambda v: v["config_posture"].update(auth_mode="open"),
])
def test_version_posture_must_be_strict_non_stub(root, fn):
    _edit_json(root, "identity/version.json", fn)
    assert run(root)["checks"]["identity"]["reason"] == "profile_auth_posture_inconsistent"


def test_missing_posture_is_unproven_and_named(root):
    _edit_json(root, "identity/version.json", lambda v: v.pop("config_posture"))
    res = run(root)
    assert res["verdict"] != "passed"
    assert "identity/version.json:config_posture.auth_mode" in json.dumps(res["missing"])


def test_decision_strategy_id_conflict_is_rejected(root):
    _chain_edit(root, "decision.json", lambda v: v.update(strategy_id="strategy-B"))
    assert run(root)["verdict"] != "passed"


def test_decision_artifact_id_conflict_is_rejected(root):
    _chain_edit(root, "decision.json", lambda v: v["metadata"].update(artifact_id="reg-2"))
    assert run(root)["verdict"] != "passed"


def test_missing_action_names_top_level_path(root):
    _chain_edit(root, "decision.json", lambda v: v.pop("action"))
    res = run(root)
    blob = json.dumps(res)
    assert res["verdict"] != "passed" and "decision.json:action" in blob and "metadata.action" not in blob


def test_closing_report_provisional_basis_accepted_and_tampering_refused(tmp_path):
    from services.source_ingestion.intraday_reconcile import (
        BASIS_CLOSING_REPORT,
        ClosingReportRow,
    )

    day = "2026-12-15"
    sym = SYMBOL
    cr_vol = Decimal(271 * 100 * 1000)
    off_vol = Decimal(30_000_000)
    cr_sha = hashlib.sha256(f"cr-{sym}-{day}".encode()).hexdigest()
    off_sha = hashlib.sha256(f"off-{sym}-{day}".encode()).hexdigest()
    cr_avail = datetime.fromisoformat(f"{day}T06:49:00+00:00")
    off_avail = datetime.fromisoformat(f"{day}T06:30:00+00:00")
    now = datetime.fromisoformat(f"{day}T17:00:00+00:00")

    def make_store(name):
        s_root = tmp_path / name
        st_obj = IntradayStore(s_root, usage_fn=lambda _: SimpleNamespace(free=10**13), clock=lambda: now)
        raw_rows = [
            {"stock_id": sym, "date": day, "minute": b["bar_start"][11:19],
             "open": b["open"], "high": b["high"], "low": b["low"], "close": b["close"], "volume": b["volume"]}
            for b in bars(sym, day)
        ]
        envelope = {
            "dataset": "TaiwanStockKBar", "symbol": sym, "session_date": day,
            "fetched_at": f"{day}T08:00:00Z", "response_content_hash": _stable_hash({"rows": raw_rows}),
            "raw_row_count": len(raw_rows), "raw_rows": raw_rows,
        }
        st_obj.put_symbol_day(sym, day, bars(sym, day), raw_envelope=envelope)
        off_row = OfficialRow(
            sym, day, Decimal("100.0"), Decimal("110.0"), Decimal("95.0"), Decimal("104.0"),
            off_vol, off_avail,
            {"path": f"date={day}/official.jsonl", "line": 1, "line_sha256": off_sha, "source_id": "tw-official"},
            market="TWSE", market_claims=("TWSE",),
        )
        cr_row = ClosingReportRow(
            symbol=sym, date=day, volume=cr_vol, market="TWSE", available_at=cr_avail, captured_at=cr_avail,
            ref={
                "path": f"date={day}/collector.jsonl", "line": 1, "line_sha256": cr_sha,
                "source_id": f"collector:collector-tw-twse-price-history:{sym}:{day}",
                "collector_source_id": "collector-tw-twse-price-history",
                "exchange_endpoint": "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date=20261215",
                "bundle_sha256": "a" * 64,
                "bundle_run_id": f"close-{day}-1440",
            },
            market_claims=("TWSE",),
            bundle_run_id=f"close-{day}-1440",
        )
        evening_row = ClosingReportRow(
            symbol=sym, date=day, volume=off_vol, market="TWSE",
            available_at=datetime.fromisoformat(f"{day}T12:17:00+00:00"),
            captured_at=datetime.fromisoformat(f"{day}T12:17:00+00:00"),
            ref={
                "path": f"date={day}/collector.jsonl", "line": 2,
                "line_sha256": hashlib.sha256(f"ev-{sym}-{day}".encode()).hexdigest(),
                "source_id": f"collector:collector-tw-twse-price-history:{sym}:{day}:ev",
                "collector_source_id": "collector-tw-twse-price-history",
                "exchange_endpoint": "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date=20261215",
                "bundle_sha256": "e" * 64,
                "bundle_run_id": f"run-{day}T121700Z",
            },
            market_claims=("TWSE",),
            bundle_run_id=f"run-{day}T121700Z",
        )
        res = reconcile_symbol_day(
            st_obj, OfficialDaily([off_row], [day], closing_reports=[cr_row, evening_row]), sym, day, CFG, clock=lambda: now
        )
        assert res.outcome == "pass"
        return s_root, st_obj

    ok_root, ok_store = make_store("pos")
    rows = probe.day_rows(ok_store, sym, day, now)
    assert len(rows) == 271

    mutations = [
        ("official_true", lambda vb: vb.__setitem__("closing_report_official", True), "volume_basis_invalid"),
        ("provisional_false", lambda vb: vb.__setitem__("closing_report_provisional", False), "volume_basis_invalid"),
        ("market_mismatch", lambda vb: vb.__setitem__("closing_report_market", "TPEX"), "component_market_unbound_or_mismatch"),
        ("after_reconciled", lambda vb: vb.__setitem__("closing_report_available_at", f"{day}T17:00:01Z"), "component_after_reconciled"),
        ("missing_captured_at", lambda vb: vb.pop("closing_report_captured_at"), "invalid_or_missing_time"),
        ("next_day_capture", lambda vb: vb.update(closing_report_captured_at="2026-12-16T02:00:00Z", closing_report_available_at="2026-12-16T02:00:00Z"), "closing_report_not_same_day"),
        ("taipei_midnight_rollover", lambda vb: vb.update(closing_report_captured_at=f"{day}T16:00:00Z", closing_report_available_at=f"{day}T16:00:00Z"), "closing_report_not_same_day"),
        ("prev_day_capture", lambda vb: vb.update(closing_report_captured_at="2026-12-14T06:49:00Z"), "closing_report_not_same_day"),
        ("captured_after_available", lambda vb: vb.update(closing_report_captured_at=f"{day}T07:00:00Z", closing_report_available_at=f"{day}T06:49:00Z"), "volume_basis_invalid"),
        ("vol_mismatch", lambda vb: vb.update(closing_report_volume="1000", comparable_volume="1000"), "official_minute_contradiction:volume_outside_tolerance"),
        ("missing_bundle_sha", lambda vb: vb["closing_report_ref"].pop("bundle_sha256"), "missing_native_source_refs"),
        ("missing_bundle_run_id", lambda vb: vb["closing_report_ref"].pop("bundle_run_id"), "missing_native_source_refs"),
        ("empty_bundle_run_id", lambda vb: vb["closing_report_ref"].__setitem__("bundle_run_id", ""), "missing_native_source_refs"),
        ("evening_bundle_run_id", lambda vb: vb["closing_report_ref"].__setitem__("bundle_run_id", f"run-{day}T121700Z"), "closing_report_not_close_capture"),
        ("backfill_bundle_run_id", lambda vb: vb["closing_report_ref"].__setitem__("bundle_run_id", f"backfill-{day}"), "closing_report_not_close_capture"),
        ("wrong_date_close_run_id", lambda vb: vb["closing_report_ref"].__setitem__("bundle_run_id", "close-2026-12-14-1440"), "closing_report_not_close_capture"),
        ("malformed_close_run_id", lambda vb: vb["closing_report_ref"].__setitem__("bundle_run_id", f"close-{day}"), "closing_report_not_close_capture"),
        ("http_endpoint", lambda vb: vb["closing_report_ref"].__setitem__("exchange_endpoint", "http://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"), "volume_basis_invalid"),
        ("reuse_official_sha", lambda vb: vb["closing_report_ref"].__setitem__("line_sha256", off_sha), "official_source_ref_conflict"),
    ]
    for tag, mut, want_reason in mutations:
        s_root, st_obj = make_store(tag)
        rec_p = s_root / probe.RECONCILED_DIR / day / f"{sym}.json"
        rec_obj = json.loads(rec_p.read_text(encoding="utf-8"))
        assert rec_obj["source_refs"]["volume_basis"]["basis"] == BASIS_CLOSING_REPORT
        mut(rec_obj["source_refs"]["volume_basis"])
        rec_p.write_text(json.dumps(rec_obj), encoding="utf-8")
        with pytest.raises(probe.Unproven) as exc:
            probe.day_rows(st_obj, sym, day, now)
        assert exc.value.code == want_reason, (tag, exc.value.code)


# --- close capture that is not whole board lots: component basis (from 2026-12-22) ---
# Synthetic figures. Minute total 27,100,000 = official 30,000,000 - components 2,900,000.
ODD_DAY = "2026-12-22"
ODD_TOTAL = Decimal(30_000_000)
ODD_CLOSE = Decimal(28_760_444)  # official total less block volume: still holds odd lots
ODD_COMPONENTS = (("intraday_odd", 1_112_251), ("afterhours_odd", 21_193),
                  ("afterhours_fixed", 527_000), ("block", 1_239_556))


def _odd_official(*, with_components=True):
    from services.source_ingestion.intraday_reconcile import ClosingReportRow, VolumeComponent

    day = ODD_DAY
    sha = lambda tag: hashlib.sha256(f"odd-{tag}".encode()).hexdigest()
    at = lambda hm: datetime.fromisoformat(f"{day}T{hm}:00+00:00")
    off_row = OfficialRow(
        SYMBOL, day, Decimal("100.0"), Decimal("110.0"), Decimal("95.0"), Decimal("104.0"), ODD_TOTAL, at("06:30"),
        {"path": f"date={day}/official.jsonl", "line": 1, "line_sha256": sha("official"), "source_id": "tw-official"},
        market="TWSE", market_claims=("TWSE",))
    close = ClosingReportRow(
        symbol=SYMBOL, date=day, volume=ODD_CLOSE, market="TWSE", available_at=at("06:49"), captured_at=at("06:49"),
        ref={"path": f"date={day}/collector.jsonl", "line": 1, "line_sha256": sha("close"),
             "source_id": "collector:close", "collector_source_id": "collector-tw-twse-price-history",
             "exchange_endpoint": "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date=20261222",
             "bundle_sha256": "a" * 64, "bundle_run_id": f"close-{day}-1440"},
        market_claims=("TWSE",), bundle_run_id=f"close-{day}-1440")
    components = [
        VolumeComponent(SYMBOL, day, "TWSE", category, Decimal(shares), "shares", at("10:00"),
                        {"path": f"{day}/c.jsonl", "line": i + 1, "line_sha256": sha(category)})
        for i, (category, shares) in enumerate(ODD_COMPONENTS)
    ] if with_components else []
    return OfficialDaily([off_row], [day], components, closing_reports=[close])


def _odd_envelope(fetched):
    raw_rows = [{"stock_id": SYMBOL, "date": ODD_DAY, "minute": b["bar_start"][11:19], "open": b["open"],
                 "high": b["high"], "low": b["low"], "close": b["close"], "volume": b["volume"]}
                for b in bars(SYMBOL, ODD_DAY)]
    return {"dataset": "TaiwanStockKBar", "symbol": SYMBOL, "session_date": ODD_DAY, "fetched_at": fetched,
            "response_content_hash": _stable_hash({"rows": raw_rows}), "raw_row_count": len(raw_rows),
            "raw_rows": raw_rows}


def _odd_store(root, clock):
    store = IntradayStore(root, usage_fn=lambda _: SimpleNamespace(free=10**13), clock=lambda: clock)
    store.put_symbol_day(SYMBOL, ODD_DAY, bars(SYMBOL, ODD_DAY), raw_envelope=_odd_envelope(f"{ODD_DAY}T08:00:00Z"))
    return store


ODD_NOW = datetime.fromisoformat(f"{ODD_DAY}T17:00:00+00:00")


def _drop_component_path(vb):
    vb["components"][0]["ref"].pop("path")


def _as_mixed_close_basis(vb):
    """The pre-change shape: the close capture compared directly, no components."""
    for key in ("component_available_at", "non_regular_total"):
        vb.pop(key)
    vb.update(basis="closing_report_provisional", components=[], comparable_volume=str(ODD_CLOSE))


def _without_close_fields(vb):
    """The component basis kept as is, only the whole close-capture field group removed."""
    for key in [k for k in vb if k.startswith("closing_report_")]:
        vb.pop(key)


def _without_close_evidence(vb):
    for key in [k for k in vb if k.startswith("closing_report_")]:
        vb.pop(key)
    vb.update(basis="official_total", components=[], comparable_volume=str(ODD_TOTAL))
    vb.pop("component_available_at")


@pytest.mark.parametrize("mutate,want", [
    (None, None),
    (_drop_component_path, "missing_native_source_refs"),
    (lambda vb: vb["components"].pop(), "volume_component_category_missing"),
    (lambda vb: vb.update(components=[]), "volume_basis_invalid"),
    (lambda vb: vb.pop("closing_report_ref"), "missing_native_source_refs"),
    (lambda vb: vb.update(closing_report_volume="28760000"), "volume_basis_invalid"),
    (lambda vb: vb.update(closing_report_market="TPEX"), "component_market_unbound_or_mismatch"),
    (_as_mixed_close_basis, "closing_report_volume_not_board_lots"),
    (_without_close_evidence, "closing_report_evidence_missing"),
    (_without_close_fields, "closing_report_evidence_missing"),
])
def test_odd_lot_component_basis_needs_its_provenance(tmp_path, mutate, want):
    store = _odd_store(tmp_path / "s", ODD_NOW)
    res = reconcile_symbol_day(store, _odd_official(), SYMBOL, ODD_DAY, CFG, clock=lambda: ODD_NOW)
    assert res.outcome == "pass", (res.reason, res.violations)
    if mutate is None:
        assert len(probe.day_rows(store, SYMBOL, ODD_DAY, ODD_NOW)) == 271
        return
    path = tmp_path / "s" / probe.RECONCILED_DIR / ODD_DAY / f"{SYMBOL}.json"
    record = json.loads(path.read_text())
    mutate(record["source_refs"]["volume_basis"])
    path.write_text(json.dumps(record))
    with pytest.raises(probe.Unproven) as exc:
        probe.day_rows(store, SYMBOL, ODD_DAY, ODD_NOW)
    assert exc.value.code == want


@pytest.mark.parametrize("block,outcome", [(1_239_556, "pass"), (139_556, "fail")])
def test_odd_lot_one_time_rejudgement_is_verified(tmp_path, monkeypatch, block, outcome):
    from services.source_ingestion.intraday_reconcile import rejudge_quarantined_symbol_day

    monkeypatch.setattr(__name__ + ".ODD_COMPONENTS", (*ODD_COMPONENTS[:3], ("block", block)))
    store = _odd_store(tmp_path / "s", ODD_NOW)
    res = reconcile_symbol_day(store, OfficialDaily([], [ODD_DAY]), SYMBOL, ODD_DAY, CFG, clock=lambda: ODD_NOW)
    assert res.outcome == "no_official_row"
    later = ODD_NOW + timedelta(days=1)
    res = rejudge_quarantined_symbol_day(store, _odd_official(), SYMBOL, ODD_DAY, CFG, clock=lambda: later)
    assert res.outcome == outcome, (res.reason, res.violations)
    sessions = probe.check_sessions(tmp_path / "s", later + timedelta(hours=1))
    assert not sessions["rejected_symbol_days"], sessions["rejected_symbol_days"]
    assert sessions["sessions"] == ([ODD_DAY] if outcome == "pass" else [])


def test_odd_lot_refetch_recovers_a_mixed_basis_quarantine(tmp_path, monkeypatch):
    """A day quarantined before this change is not re-judged; a later minute re-fetch readmits it."""
    from services.source_ingestion import intraday_reconcile as recon

    store = _odd_store(tmp_path / "s", ODD_NOW)
    with monkeypatch.context() as patched:
        patched.setattr(recon, "SHARES_PER_LOT", Decimal(1))  # reproduces the earlier mixed comparison
        res = reconcile_symbol_day(store, _odd_official(), SYMBOL, ODD_DAY, CFG, clock=lambda: ODD_NOW)
    assert res.outcome == "fail" and res.source_refs["volume_basis"]["basis"] == "closing_report_provisional"
    later = ODD_NOW + timedelta(days=1)
    fetched = "2026-12-23T08:00:00Z"
    rows = [{**b, "fetched_at": fetched} for b in bars(SYMBOL, ODD_DAY)]
    store = IntradayStore(tmp_path / "s", usage_fn=lambda _: SimpleNamespace(free=10**13), clock=lambda: later)
    res = recon.readmit_after_refetch(store, _odd_official(), SYMBOL, ODD_DAY, rows, CFG,
                                      raw_envelope=_odd_envelope(fetched), clock=lambda: later)
    assert res.outcome == "pass", (res.reason, res.violations)
    sessions = probe.check_sessions(tmp_path / "s", later + timedelta(hours=1))
    assert not sessions["rejected_symbol_days"], sessions["rejected_symbol_days"]
    assert sessions["sessions"] == [ODD_DAY]


@pytest.mark.parametrize("name", ["c.jsonl", "c.jsonl.gz"])
def test_component_ref_accepts_both_run_file_formats(name):
    ref = {"path": f"date=2026-12-22/{name}", "line": 1, "line_sha256": "a" * 64}
    for native in (True, False):
        assert probe._check_component_ref({"ref": ref}, 0, "t", require_native_ref=native) == ("a" * 64, None)
