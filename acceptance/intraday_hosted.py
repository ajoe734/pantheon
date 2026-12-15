"""Offline W5 receipt check for INTRADAY-HOSTED-ACCEPTANCE-20261111 (built by ...-DEV).

Read-only over one receipt directory of unmodified native readbacks. No network, no
scheduling, no writes, no recomputation standing in for a recorded fill. Anything
absent stays ``unproven`` and names the missing original. Exit 0 only for ``passed``.

Receipt directory (native owner outputs, copied as they are):

* ``identity/deployment.json``  frontend ``/deployment.json``
* ``identity/version.json``     BFF ``/bff/version``
* ``mount.json``                ``intraday_store.measure_mount(store_root)`` run on the host
* ``store/``                    the ``INTRADAY_STORE_ROOT`` tree (normalized/tw_price_1m*,
                                reconciliation sidecars, quarantine records)
* ``chains/<name>/``            ``decision.json`` (decision record), ``pending.json``
                                (``<id>#intraday-pending``), ``settlement.json``
                                (``<id>#intraday-settlement``), ``grade.json``
                                (``<id>#intraday-grade``)
* ``live_intraday.json``        the ``no_live_intraday_feed`` unavailable readback

Rules: SD_INTRADAY_MINUTE_BARS section 6.3, 6.4 and 9 (W5); DEV_PLAN section 4 (W5).
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from services.execution.lean_runtime.instrument_candidates import (
    TAIPEI_TZ,
    in_regular_session,
    is_trading_day,
    next_trading_day,
    session_bounds,
    submission_cutoff,
)
from services.execution.lean_runtime.intraday_settlement import (
    GRADE_DONE,
    INTRADAY_FREQUENCIES,
    SETTLEMENT_MODE,
    STATUS_PENDING,
    STATUS_SETTLED,
    bars_per_session,
    frequency_minutes,
    parse_ts,
)
from services.source_ingestion.intraday_reconcile import RECONCILED_DIR, read_reconciled_rows
from services.source_ingestion.intraday_store import QUARANTINE_DIR, IntradayStore

MIN_SESSIONS = 20
DEPLOY_STATES = {"accepted", "functional-accepted"}
NO_LIVE = "no_live_intraday_feed"
REPLAY_MARKS = ("replay", "is_replay", "replay_run")


class Unproven(ValueError):
    """Fixed diagnostic code; ``missing`` names an absent original."""

    def __init__(self, code, missing=None):
        super().__init__(code)
        self.code, self.missing = code, missing


def need(condition, code):
    if not condition:
        raise Unproven(code)


def pairs(items):
    obj = dict(items)
    need(len(items) == len(obj), "duplicate_key")
    need(not obj.get("truncated") and not obj.get("has_more"), "truncated_receipt")
    return obj


def read_json(path, label):
    if not path.is_file():
        raise Unproven("missing_original", label)
    try:
        value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=pairs)
    except ValueError as exc:
        if isinstance(exc, Unproven):
            raise
        raise Unproven("unreadable_" + label) from exc
    need(isinstance(value, dict), "not_an_object_" + label)
    return value


def ts(value):
    try:
        return parse_ts(value)
    except ValueError as exc:
        raise Unproven("invalid_or_missing_time") from exc


def text(value, code):
    need(isinstance(value, str) and value.strip() and value == value.strip(), code)
    return value


def not_replay(*records):
    for record in records:
        meta = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
        for mark in REPLAY_MARKS:
            need(not record.get(mark) and not meta.get(mark), "replay_not_evidence")
        for key in ("mode", "run_mode", "label"):
            need("replay" not in (str(record.get(key)), str(meta.get(key))), "replay_not_evidence")


# ------------------------------------------------------------------ identity and mount
def check_identity(root, expected_backend=None, expected_frontend=None):
    manifest = read_json(root / "identity" / "deployment.json", "identity/deployment.json")
    version = read_json(root / "identity" / "version.json", "identity/version.json")
    need(manifest.get("deploymentState") in DEPLOY_STATES, "deployment_not_accepted")
    backend = text(manifest.get("bffCommit"), "missing_bffCommit")
    frontend = text(manifest.get("frontendSha"), "missing_frontendSha")
    need(version.get("source_commit_sha") == backend, "fe_bff_pair_mismatch")
    need(expected_backend in (None, backend), "backend_not_expected")
    need(expected_frontend in (None, frontend), "frontend_not_expected")
    return {"backend_sha": backend, "frontend_sha": frontend}


def check_mount(root):
    mount = read_json(root / "mount.json", "mount.json")
    for key in ("df_source", "df_mount", "hostname", "path", "measured_at"):
        text(mount.get(key), "mount_missing_" + key)
    size, avail = mount.get("df_size_bytes"), mount.get("df_avail_bytes")
    need(all(type(v) is int and v > 0 for v in (size, avail)) and avail <= size, "mount_capacity_invalid")
    ts(mount["measured_at"])
    return {"hostname": mount["hostname"], "df_mount": mount["df_mount"],
            "df_size_bytes": size, "df_avail_bytes": avail}


# ------------------------------------------------------------------ sessions
def check_row_times(rows):
    need(rows, "no_reconciled_rows")
    for row in rows:
        need(row.get("replication_eligible") is True and row.get("waived") is False, "waived_not_evidence")
        need(row.get("dataset", "tw_price_1m") == "tw_price_1m", "not_minute_data")
        need(isinstance(row.get("bar_start"), str) and "T" in row["bar_start"], "daily_only_data")
        fetched, reconciled, available = (ts(row.get(k)) for k in ("fetched_at", "reconciled_at", "bar_availability_ts"))
        end = ts(row.get("bar_end"))
        need(fetched <= reconciled <= available and end <= available, "row_time_order")
        need(available > session_bounds(ts(row["bar_start"]).astimezone(TAIPEI_TZ).date())[1], "availability_before_close")


def day_rows(store, symbol, day):
    rows = read_reconciled_rows(store, symbol, day)
    check_row_times(rows)
    return rows


def check_sessions(store_root):
    store = IntradayStore(store_root)
    records = Path(store_root) / RECONCILED_DIR
    good, bad, waived = {}, [], 0
    for path in sorted(records.glob("*/*.json")) if records.is_dir() else []:
        day, symbol = path.parent.name, path.stem
        try:
            date.fromisoformat(day)
            need(is_trading_day(day), "not_a_trading_day")
            rec = read_json(path, "reconciliation_record")
            if rec.get("waived"):
                waived += 1
                continue
            need(rec.get("outcome") == "pass", "reconciliation_not_pass")
            day_rows(store, symbol, day)
            good.setdefault(day, set()).add(symbol)
        except (Unproven, ValueError, OSError) as exc:
            bad.append({"date": day, "symbol": symbol, "reason": getattr(exc, "code", type(exc).__name__)})
    quarantined = []
    qdir = Path(store_root) / QUARANTINE_DIR
    for path in sorted(qdir.glob("*/*.json")) if qdir.is_dir() else []:
        try:
            rec = read_json(path, "quarantine_record")
            text(rec.get("reason"), "quarantine_without_reason")
            ts(rec.get("quarantined_at"))
            need(path.stem not in good.get(path.parent.name, ()), "quarantined_day_counted")
            quarantined.append({"date": path.parent.name, "symbol": path.stem, "reason": rec["reason"]})
        except (Unproven, OSError) as exc:
            bad.append({"date": path.parent.name, "symbol": path.stem, "reason": getattr(exc, "code", "unreadable")})
    return {"sessions": sorted(good), "session_count": len(good), "symbol_days": sum(map(len, good.values())),
            "rejected_symbol_days": bad, "waived_symbol_days": waived, "quarantined": quarantined}


# ------------------------------------------------------------------ next-session chain
def person(decision):
    meta = decision.get("metadata") if isinstance(decision.get("metadata"), dict) else {}
    tenant = text(decision.get("tenant_id"), "missing_tenant_id")
    need(meta.get("tenant_id") in (None, tenant), "tenant_mismatch")
    persona = meta.get("persona_id") or meta.get("persona_capital_binding_id")
    return tenant, text(persona, "missing_persona_identity")


def first_bar_open(rows, target_day):
    opened = session_bounds(date.fromisoformat(target_day))[0]
    first = [r for r in rows if ts(r["bar_start"]) == opened]
    need(len(first) == 1, "target_first_bar_missing")
    return first[0]


def check_chain(chain, store, now):
    names = ("decision", "pending", "settlement", "grade")
    docs = {}
    for name in names:
        docs[name] = read_json(chain / (name + ".json"), f"{chain.name}/{name}.json")
    decision, pending, settled, graded = (docs[n] for n in names)
    tenant, persona = person(decision)
    did, symbol = text(decision.get("decision_id"), "missing_decision_id"), text(decision.get("symbol"), "missing_symbol")
    for record in (pending, settled, graded):
        need(record.get("decision_id") == did, "decision_id_mismatch")
        need(record.get("symbol", symbol) == symbol, "symbol_mismatch")
    not_replay(decision, pending, settled, graded)
    plan = pending.get("plan")
    need(isinstance(plan, dict), "missing_plan")
    need(pending.get("status") == STATUS_PENDING and pending.get("fill") is None, "pending_original_not_pending")
    need(plan.get("bar_frequency") in INTRADAY_FREQUENCIES, "not_intraday_frequency")
    frequency_minutes(plan["bar_frequency"])
    d_day, t_day = plan["decision_day"], plan["target_day"]
    need(date.fromisoformat(t_day) == next_trading_day(date.fromisoformat(d_day)), "target_not_next_trading_day")
    decided, available = ts(plan["decision_time"]), ts(plan["bar_availability_ts"])
    need(ts(decision.get("timestamp")) == decided, "decision_time_mismatch")
    need(not in_regular_session(decided), "decision_inside_session")
    need(available <= decided < submission_cutoff(date.fromisoformat(t_day)), "decision_window")
    need(ts(plan["execution_target_bar_start"]) == session_bounds(date.fromisoformat(t_day))[0], "target_bar_start")
    # D data: the decided bar's own recorded availability, never earlier than its row stamps.
    d_rows = day_rows(store, symbol, d_day)
    end = ts(plan["bar_event_time"])
    d_bar = [r for r in d_rows if ts(r["bar_end"]) == end]
    need(len(d_bar) == 1 and ts(d_bar[0]["bar_availability_ts"]) == available, "decision_bar_availability_mismatch")
    # Step 5: fill only from the real, reconciled D+1 first bar.
    t_rows = day_rows(store, symbol, t_day)
    first = first_bar_open(t_rows, t_day)
    need(settled.get("status") == STATUS_SETTLED and settled.get("settlement_mode") == SETTLEMENT_MODE, "not_delayed_simulated")
    fill = settled.get("fill")
    need(isinstance(fill, dict) and fill.get("settlement_mode") == SETTLEMENT_MODE, "missing_fill")
    need(fill.get("is_live_fill_evidence") is False and fill.get("execution_latency_claim") is None, "fill_claims_live")
    observed = ts(fill.get("price_observed_at"))
    t_close = session_bounds(date.fromisoformat(t_day))[1]
    need(observed == ts(first["bar_availability_ts"]) and observed > t_close, "fill_before_target_reconciled")
    need(observed >= ts(first["reconciled_at"]), "fill_before_reconciled_at")
    need(observed <= ts(plan["expires_at"]), "fill_after_expiry")
    need(ts(fill.get("bar_start")) == ts(first["bar_start"]), "fill_bar_mismatch")
    need(fill.get("price") == first.get("open"), "fill_price_not_observed_open")
    need(settled.get("plan") == plan, "settlement_plan_mismatch")
    # Step 6: grade only after the horizon bar is available.
    need(graded.get("status") == GRADE_DONE and graded.get("settlement_mode") == SETTLEMENT_MODE, "grade_not_done")
    need(graded.get("price_observed_at") == fill["price_observed_at"], "grade_fill_mismatch")
    width = frequency_minutes(plan["bar_frequency"])
    per_session = bars_per_session(plan["bar_frequency"]) + (1 if plan["bar_frequency"] == "1m" else 0)
    index = min(int(plan["horizon_bars"]), per_session) - 1
    want = session_bounds(date.fromisoformat(t_day))[0] + timedelta(minutes=index * width)
    horizon = [r for r in t_rows if ts(r["bar_start"]) == want]
    need(len(horizon) == 1, "horizon_bar_missing")
    need(ts(graded.get("horizon_bar_start")) == want, "grade_horizon_bar_mismatch")
    need(graded.get("entry_open") == fill["price"] and graded.get("exit_close") == horizon[0].get("close"), "grade_not_from_observed_bars")
    graded_at = ts(graded.get("graded_at"))
    need(graded_at >= ts(horizon[0]["bar_availability_ts"]) and graded_at >= observed, "graded_before_horizon_available")
    need(graded_at <= now, "future_time")
    return {"decision_id": did, "tenant_id": tenant, "persona": persona, "symbol": symbol,
            "decision_day": d_day, "target_day": t_day, "fill_price": fill["price"],
            "price_observed_at": fill["price_observed_at"], "graded_at": graded["graded_at"]}


def check_live(root):
    live = read_json(root / "live_intraday.json", "live_intraday.json")
    need(live.get("reason") == NO_LIVE and not live.get("fill"), "live_intraday_not_unavailable")
    need(in_regular_session(ts(live.get("decision_time"))), "live_probe_outside_session")
    return {"reason": NO_LIVE}


# ------------------------------------------------------------------ report
def section(report, name, fn, *args):
    try:
        report["checks"][name] = {"status": "passed", **fn(*args)}
    except Unproven as exc:
        report["checks"][name] = {"status": "unproven", "reason": exc.code}
        if exc.missing:
            report["missing"].append(exc.missing)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        report["checks"][name] = {"status": "failed", "reason": type(exc).__name__}


def evaluate(root, *, expected_backend=None, expected_frontend=None, now=None):
    root = Path(root)
    now = now or datetime.now(TAIPEI_TZ)
    report = {"checks": {}, "missing": []}
    section(report, "identity", check_identity, root, expected_backend, expected_frontend)
    section(report, "mount", check_mount, root)
    store_root = root / "store"
    if not store_root.is_dir():
        report["checks"]["sessions"] = {"status": "unproven", "reason": "missing_original"}
        report["missing"].append("store/")
    else:
        sessions = check_sessions(store_root)
        enough = sessions["session_count"] >= MIN_SESSIONS and bool(sessions["quarantined"])
        reason = (None if enough else
                  "fewer_than_20_distinct_sessions" if sessions["session_count"] < MIN_SESSIONS else "no_quarantine_with_reason")
        report["checks"]["sessions"] = {"status": "passed" if enough else "unproven", "reason": reason, **sessions}
        if not enough and not sessions["quarantined"]:
            report["missing"].append("normalized/tw_price_1m_quarantine record")
    chains = sorted(p for p in (root / "chains").glob("*") if p.is_dir()) if (root / "chains").is_dir() else []
    if not chains:
        report["checks"]["chain"] = {"status": "unproven", "reason": "missing_original"}
        report["missing"].append("chains/<name>/")
    elif store_root.is_dir():
        for chain in chains:
            section(report, "chain:" + chain.name, check_chain, chain, IntradayStore(store_root), now)
        report["checks"]["chain"] = {"status": "passed" if any(
            report["checks"]["chain:" + c.name]["status"] == "passed" for c in chains) else "unproven",
            "reason": None}
    else:
        report["checks"]["chain"] = {"status": "unproven", "reason": "store_missing"}
    section(report, "live_intraday", check_live, root)
    statuses = {c["status"] for k, c in report["checks"].items() if not k.startswith("chain:")}
    report["verdict"] = "failed" if "failed" in statuses else ("passed" if statuses == {"passed"} else "unproven")
    report["exit_code"] = 0 if report["verdict"] == "passed" else 1
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("receipts")
    parser.add_argument("--backend-sha")
    parser.add_argument("--frontend-sha")
    args = parser.parse_args(argv)
    report = evaluate(args.receipts, expected_backend=args.backend_sha, expected_frontend=args.frontend_sha)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2))
    return report["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
