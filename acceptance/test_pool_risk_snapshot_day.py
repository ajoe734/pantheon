import importlib.util
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from acceptance.test_persona_day import (
    HOSTED_1127_SERVANT,
    HOSTED_1127_SERVANT_RUNTIME,
    hosted_1127_persona_rows,
)

_spec = importlib.util.spec_from_file_location("pool_risk_snapshot_day", Path(__file__).with_name("pool_risk_snapshot_day.py"))
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)

NOW = datetime(2026, 11, 25, 11, 30, tzinfo=timezone.utc)
KNOWN = {"status": "known", "value": 0.0, "reason": None}
UNKNOWN = {"status": "unknown", "value": None, "reason": "health_window_missing_or_invalid"}
SESSION = "2026-11-24"


def row(day, equity=100.0, gross=0.1, nulls=None):
    return {"as_of": day, "pool_id": "p", "equity": equity, "gross_exposure": gross, "nulls": nulls or {}}


def health(known=True):
    return {m: (KNOWN if known else UNKNOWN) for m in check.MEASURES}


def journey(updated_at="2026-11-24T06:00:00Z", status="succeeded"):
    return {"stages": {"trade_decision": {"status": status, "updated_at": updated_at}}}


def fetcher(rows, *, count=None, known=True, journeys=None, personas=1, unreadable=None):
    def fetch(path):
        if unreadable and path.startswith(unreadable):
            raise RuntimeError("boom")
        if path.startswith("/bff/personas?"):
            return {"data": [{"id": f"persona-{i}", "owner_lifecycle_state": "paper_running", "status": "active",
                              "tenant_id": "t"} for i in range(personas)]}
        if path == "/api/v1/runtime-bindings":
            return {"data": [{"persona_id": f"persona-{i}", "runtime_id": f"rt-{i}", "deployment_stage": "paper",
                              "status": "active"} for i in range(personas)]}
        if path.startswith("/api/v1/telemetry/"):
            return {"data": {"pool_risk_snapshots": rows,
                             "pool_risk_snapshot_retained_days": len(rows) if count is None else count}}
        if path.startswith("/bff/management/trade-journeys?"):
            return {"data": {"items": [journey()] if journeys is None else journeys}}
        return {"data": {"strategyPool": {"health": health(known)}}}
    return fetch


def days(n):
    return [row(f"2026-10-{i + 1:02d}") for i in range(n - 1)] + [row(SESSION)]


def pool(report):
    return report["pools"][0]


def test_one_row_with_unknown_health_is_pending_and_names_the_row_count():
    report = check.run(fetcher([row(SESSION)], known=False), NOW)
    assert report["verdict"] == "pending" and pool(report)["pending"] == ["pool_health_pending:rows=1/20"]
    assert report["last_completed_session"] == SESSION and report["session_source"] == "released_decisions"


def test_19_rows_unknown_health_is_pending():
    report = check.run(fetcher(days(19), known=False), NOW)
    assert report["verdict"] == "pending" and pool(report)["pending"] == ["pool_health_pending:rows=19/20"]


def test_20_rows_unknown_health_fails():
    report = check.run(fetcher(days(20), known=False), NOW)
    assert report["verdict"] == "failed" and pool(report)["failures"] == ["pool_health_unknown:rows=20"]


def test_20_rows_known_health_passes():
    assert check.run(fetcher(days(20)), NOW)["verdict"] == "passed"


def test_missing_row_for_last_session_fails():
    report = check.run(fetcher([row("2026-11-23")]), NOW)
    assert report["verdict"] == "failed" and pool(report)["failures"] == ["no_row_for_last_session"]


def test_null_equity_fails_with_the_rows_own_reason():
    report = check.run(fetcher([row(SESSION, equity=None, gross=None, nulls={"equity": "no_known_owner_valuation", "gross_exposure": "no_known_owner_valuation"})]), NOW)
    assert pool(report)["failures"] == ["equity_null:no_known_owner_valuation", "gross_exposure_null:no_known_owner_valuation"]


@pytest.mark.parametrize("source", ["/api/v1/telemetry/", "/bff/management/trade-journeys", "/api/v1/runtime-bindings"])
def test_unreadable_source_fails_with_its_name(source):
    report = check.run(fetcher([row(SESSION)], unreadable=source), NOW)
    name = {"/api/v1/telemetry/": "telemetry_summary", "/bff/management/trade-journeys": "trade_journeys",
            "/api/v1/runtime-bindings": "runtime_bindings"}[source]
    assert report["verdict"] == "failed" and report["reason"] == f"{name}_unreadable:RuntimeError"


def test_no_trading_persona_fails():
    report = check.run(fetcher([], personas=0), NOW)
    assert report["verdict"] == "failed" and report["reason"] == "no_active_trading_persona"


@pytest.mark.parametrize("purpose_field", ["personaPurpose", "persona_purpose"])
def test_hosted_1127_servant_paper_book_does_not_fail_trading_pool_snapshot(purpose_field):
    """Recorded 11/27 wire-shape replay: the servant's valid paper binding has no telemetry.

    Paper ownership does not enroll the advisory assistant in a trading cycle.
    The three real pools still await their twenty-row health window.
    """
    traders = {
        "persona-2448c7053e33ea48da47": ("rt-ad81501b", 3),
        "persona-ee7112a829d38b9135ac": ("rt-3b65a843", 3),
        "persona-6507750312870d03a241": ("rt-3252fa75", 8),
    }
    servant = HOSTED_1127_SERVANT
    servant_runtime = HOSTED_1127_SERVANT_RUNTIME
    session = "2026-11-26"
    recorded = hosted_1127_persona_rows(purpose_field)
    personas, advisory = recorded[:-1], recorded[-1]
    bindings = [{"persona_id": pid, "runtime_id": runtime, "deployment_stage": "paper", "status": "active"}
                for pid, (runtime, _) in traders.items()]
    bindings.append({"persona_id": servant, "runtime_id": servant_runtime,
                     "deployment_stage": "paper", "status": "active"})
    seen = []

    def fetch(path):
        seen.append(path)
        if path.startswith("/bff/personas?"):
            return {"items": personas}
        if path == "/api/v1/runtime-bindings":
            return {"data": bindings}
        if path == f"/api/v1/telemetry/{servant_runtime}/summary":
            raise check.persona_day.ProbeHttpError("http_404")
        for runtime, count in traders.values():
            if path == f"/api/v1/telemetry/{runtime}/summary":
                return {"data": {"pool_risk_snapshots": [row(session)],
                                 "pool_risk_snapshot_retained_days": count}}
        if path.startswith("/bff/management/trade-journeys?"):
            return {"data": {"items": [journey("2026-11-26T06:00:00Z")]}}
        if path in {f"/bff/personas/{pid}" for pid in traders}:
            return {"data": {"strategyPool": {"health": health(False)}}}
        raise AssertionError(path)

    now = datetime(2026, 11, 27, 11, 30, tzinfo=timezone.utc)
    assert check.run(fetch, now)["verdict"] == "pending"
    # Prove the old wire shape reproduces the observed telemetry 404 failure.
    legacy_advisory = dict(advisory)
    legacy_advisory.pop(purpose_field)
    personas.append(legacy_advisory)
    legacy = check.run(fetch, now)
    assert legacy["verdict"] == "failed"
    assert legacy["reason"] == "telemetry_summary_unreadable:http_404"
    personas.pop()
    personas.append(advisory)
    seen.clear()
    report = check.run(fetch, now)
    assert (report["verdict"], report.get("reason")) == ("pending", None)
    assert {r["persona_id"] for r in report["pools"]} == set(traders)
    assert [r["pending"] for r in report["pools"]] == [
        ["pool_health_pending:rows=3/20"], ["pool_health_pending:rows=3/20"], ["pool_health_pending:rows=8/20"]]
    assert report["left_out_count"] == 1
    assert all(servant not in path and servant_runtime not in path for path in seen)
    assert bindings[-1] == {"persona_id": servant, "runtime_id": servant_runtime,
                            "deployment_stage": "paper", "status": "active"}


def test_session_falls_back_to_other_pools_snapshot_dates_when_no_released_decision():
    def two(path):
        if path.startswith("/api/v1/telemetry/rt-0"):
            return {"data": {"pool_risk_snapshots": [row("2026-11-21")], "pool_risk_snapshot_retained_days": 1}}
        return fetcher([row(SESSION)], journeys=[journey(status="failed")], personas=2)(path)
    report = check.run(two, NOW)
    by = {r["persona_id"]: r for r in report["pools"]}
    assert report["session_source"] == "other_pool_snapshot_rows"
    # persona-0's session is the other pool's newest mark date (11-24), which its own 11-21 row lacks
    assert by["persona-0"]["failures"] == ["no_row_for_last_session"]
    # persona-1's session is the other pool's 11-21; its own newest row is later, but 11-21 is absent
    assert by["persona-1"]["failures"] == ["no_row_for_last_session"]


def test_no_session_source_fails_closed():
    report = check.run(fetcher([], journeys=[]), NOW)
    assert pool(report)["failures"][0] == "last_session_unknown"


def test_decision_day_is_the_taipei_day():
    assert check.decision_day(journey("2026-11-24T17:00:00Z")).isoformat() == "2026-11-25"


def test_pending_exits_zero(monkeypatch, capsys):
    monkeypatch.setenv("ACCEPTANCE_BFF_URL", "http://x")
    monkeypatch.setenv("ACCEPTANCE_VIEWER_CLIENT_ID", "v")
    monkeypatch.setenv("ACCEPTANCE_VIEWER_CLIENT_SECRET", "s")
    monkeypatch.setattr(check.persona_day, "_login", lambda *a: "t")
    monkeypatch.setattr(check, "_get_capped", lambda base, path, token: fetcher([row(SESSION)], known=False)(path))
    assert check.main() == 0


def test_read_only_get_and_viewer_identity_only():
    text = Path(check.__file__).read_text()
    assert "method=\"POST\"" not in text and "ACCEPTANCE_VIEWER_CLIENT_ID" in text


def test_every_route_the_check_reads_is_registered_in_the_bff_application():
    os.environ.setdefault("RANKING_STORE_DSN", "postgresql://test:test@localhost:5432/test")
    os.environ.setdefault("RANKING_STORE_BOOTSTRAP", "0")
    from services.control_plane.bff import main as bff_main

    from services.control_plane.bff.test_normalized_route_uniqueness import scan_fastapi_routes

    registered = {(e.method, e.raw_path) for e in scan_fastapi_routes(bff_main.app)}
    # Every read goes through fetch(): collect the literal templates the module issues.
    source = Path(check.__file__).read_text()
    issued = {"/bff/personas", "/api/v1/runtime-bindings", "/api/v1/telemetry/{runtime_id}/summary",
              "/bff/management/trade-journeys", "/bff/personas/{persona_id}"}
    assert issued == set(check.READ_ROUTES)
    for template in check.READ_ROUTES:
        assert re.search(re.escape(template.split("{")[0]), source), template
        assert ("GET", template) in registered, f"{template} is not registered"


def test_never_filled_runtime_with_heartbeats_and_one_state_snapshot_passes_check(tmp_path):
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_projection import _event

    store = RuntimeSummaryProjectionStore(path=str(tmp_path / "summary.json"))
    snap = _event("runtime_state_snapshot", created_at="2026-11-24T01:00:00Z")
    snap.update(runtime_id="rt-0", event_id="rss-0")
    snap["metadata"].update({
        "account_facts": {
            "initial_cash": 100000.0,
            "cash": 100000.0,
            "fill_count": 0,
            "ledger_revision": 1,
            "realized_pnl": 0.0,
            "total_costs": 0.0,
            "positions": [],
            "binding_lineage": None,
            "turnover_by_session": {},
            "unavailable_reason": None,
        },
        "risk_policy_facts": {
            "risk_policy_id": "rp-low-v2",
            "risk_policy_version": "2.0",
            "risk_policy_digest": "d" * 64,
            "gross_limit": 0.10,
            "max_leverage": 1.0,
            "drawdown_risk_off": 0.10,
            "drawdown_warn": 0.05,
        },
    })
    hb = _event("heartbeat", created_at="2026-11-24T06:00:00Z")
    hb.update(runtime_id="rt-0", event_id="hb-0")
    store.project_event(snap)
    store.project_event(hb)

    served = store.get("rt-0")
    rows = served["pool_risk_snapshots"]
    assert len(rows) == 1
    assert rows[0]["as_of"] == SESSION
    assert rows[0]["equity"] == 100000.0
    assert rows[0]["gross_exposure"] == 0.0
    assert rows[0]["gross_limit"] == 0.10

    report = check.run(
        fetcher(rows, count=served["pool_risk_snapshot_retained_days"], known=False),
        NOW,
    )
    assert report["verdict"] == "pending"
    assert pool(report)["passed"] is True
    assert pool(report)["failures"] == []


def _warmup_row(day, *, drawdown_limit=0.05, drawdown_pct=0.0, gross_limit=0.15,
                nulls=None, policy_ref=None, drawdown_warn_limit=None, ladder_state=None,
                policy_unavailable=None):
    is_post = drawdown_limit is not None
    default_ref = {
        "risk_policy_id": "rp-pool-persona-paper-1",
        "risk_policy_version": "3.0" if is_post else "2.0",
        "risk_policy_digest": ("3" if is_post else "2") * 64,
    }
    row_nulls = dict(nulls or {})
    if not is_post and "drawdown_limit" not in row_nulls:
        row_nulls["drawdown_limit"] = "policy_drawdown_risk_off_missing"
    if not is_post and "ladder_state" not in row_nulls:
        row_nulls["ladder_state"] = "policy_drawdown_ladder_missing"
    row_obj = {
        "as_of": day,
        "pool_id": "p",
        "equity": 100000.0,
        "gross_exposure": 0.0,
        "gross_limit": gross_limit,
        "drawdown_pct": drawdown_pct,
        "drawdown_limit": drawdown_limit,
        "drawdown_warn_limit": (0.025 if is_post else None) if drawdown_warn_limit is None else drawdown_warn_limit,
        "ladder_state": ("normal" if is_post else None) if ladder_state is None else ladder_state,
        "nulls": row_nulls,
        "policy_ref": default_ref if policy_ref is None else policy_ref,
    }
    if policy_unavailable is not None:
        row_obj["policy_unavailable"] = policy_unavailable
    return row_obj


def _window_20(pre_count=6, session="2026-12-24"):
    dates = [f"2026-11-{d:02d}" for d in range(27, 30)] + [f"2026-12-{d:02d}" for d in range(1, 17)] + [session]
    assert len(dates) == 20
    return [
        _warmup_row(d, drawdown_limit=None if i < pre_count else 0.05)
        for i, d in enumerate(dates)
    ]


def _ladder_history(
    rows,
    *,
    retained_days=None,
    history_complete=True,
    first_row_day=None,
    first_ladder_day=None,
    pre_ladder_policy_refs=...,
    pre_ladder_policy_errors=False,
):
    ordered = sorted(rows, key=lambda r: r["as_of"])
    ladder_rows = [
        r for r in ordered
        if (isinstance(r.get("drawdown_limit"), (int, float)) and not isinstance(r.get("drawdown_limit"), bool) and r["drawdown_limit"] > 0)
        or (isinstance(r.get("drawdown_warn_limit"), (int, float)) and not isinstance(r.get("drawdown_warn_limit"), bool) and r["drawdown_warn_limit"] > 0)
        or r.get("ladder_state") is not None
    ]
    inferred_first_ladder = ladder_rows[0]["as_of"] if ladder_rows else None
    eff_first_ladder = inferred_first_ladder if first_ladder_day is None else first_ladder_day
    if pre_ladder_policy_refs is ...:
        seen = []
        keys = set()
        for r in ordered:
            if eff_first_ladder is not None and r["as_of"] >= eff_first_ladder:
                break
            ref = r.get("policy_ref")
            if isinstance(ref, dict) and not ref.get("unavailable_reason"):
                triple = (ref.get("risk_policy_id"), ref.get("risk_policy_version"), ref.get("risk_policy_digest"))
                if all(isinstance(v, str) and v for v in triple) and triple not in keys:
                    keys.add(triple)
                    seen.append({
                        "risk_policy_id": triple[0],
                        "risk_policy_version": triple[1],
                        "risk_policy_digest": triple[2],
                    })
        eff_pre_refs = seen
    else:
        eff_pre_refs = pre_ladder_policy_refs
    return {
        "retained_days": len(ordered) if retained_days is None else retained_days,
        "history_complete": history_complete,
        "first_row_day": (ordered[0]["as_of"] if ordered else None) if first_row_day is None else first_row_day,
        "first_ladder_day": eff_first_ladder,
        "pre_ladder_policy_refs": eff_pre_refs,
        "pre_ladder_policy_errors": pre_ladder_policy_errors,
    }


def _drawdown_only_unknown_health():
    return {
        "gross_utilisation": KNOWN,
        "idle_day_share": KNOWN,
        "drawdown_utilisation": {"status": "unknown", "value": None, "reason": "drawdown_or_drawdown_limit_missing"},
    }


def test_51912494104_three_persona_post_ladder_warmup_is_pending_exit_zero(monkeypatch):
    rows_20 = _window_20(pre_count=6, session="2026-12-24")
    traders = [
        ("persona-2448c7053e33ea48da47", "rt-ad81501b", 23),
        ("persona-ee7112a829d38b9135ac", "rt-3b65a843", 23),
        ("persona-6507750312870d03a241", "rt-3252fa75", 27),
    ]

    def fetch(path):
        if path.startswith("/bff/personas?"):
            return {"data": [
                {"id": pid, "owner_lifecycle_state": "paper_running", "status": "active", "tenant_id": "t"}
                for pid, _, _ in traders
            ]}
        if path == "/api/v1/runtime-bindings":
            return {"data": [
                {"persona_id": pid, "runtime_id": rt, "deployment_stage": "paper", "status": "active"}
                for pid, rt, _ in traders
            ]}
        for _, rt, count in traders:
            if path == f"/api/v1/telemetry/{rt}/summary":
                hist = _ladder_history(rows_20, retained_days=count, first_row_day="2026-11-24")
                return {"data": {
                    "pool_risk_snapshots": rows_20,
                    "pool_risk_snapshot_retained_days": count,
                    "pool_drawdown_ladder_history": hist,
                }}
        if path.startswith("/bff/management/trade-journeys?"):
            return {"data": {"items": [journey("2026-12-24T06:00:00Z")]}}
        return {"data": {"strategyPool": {"health": _drawdown_only_unknown_health()}}}

    report = check.run(fetch, datetime(2026, 12, 26, 7, 4, tzinfo=timezone.utc))
    assert report["verdict"] == "pending"
    for p in report["pools"]:
        assert p["status"] == "pending"
        assert p["passed"] is True
        assert p["failures"] == []
        assert p["pending"] == ["pool_health_drawdown_limit_pending:rows=14/20"]

    monkeypatch.setenv("ACCEPTANCE_BFF_URL", "http://x")
    monkeypatch.setenv("ACCEPTANCE_VIEWER_CLIENT_ID", "v")
    monkeypatch.setenv("ACCEPTANCE_VIEWER_CLIENT_SECRET", "s")
    monkeypatch.setattr(check.persona_day, "_login", lambda *a: "t")
    monkeypatch.setattr(check, "_get_capped", lambda base, path, token: fetch(path))
    assert check.main() == 0


def _run_runtimes(served, order, health_map, session, *, ladder_histories=None):
    def fetch(path):
        if path.startswith("/bff/personas?"):
            return {"data": [{"id": "persona-0", "owner_lifecycle_state": "paper_running", "status": "active",
                              "tenant_id": "t"}]}
        if path == "/api/v1/runtime-bindings":
            return {"data": [{"persona_id": "persona-0", "runtime_id": f"rt-{name}", "status": "active",
                              "deployment_stage": "paper"} for name in order]}
        if path.startswith("/api/v1/telemetry/"):
            name = path.split("/")[4][len("rt-"):]
            rows = served[name]
            hist = (
                ladder_histories[name]
                if ladder_histories is not None and name in ladder_histories
                else _ladder_history(rows)
            )
            data = {"pool_risk_snapshots": rows, "pool_risk_snapshot_retained_days": len(rows)}
            if hist is not None:
                data["pool_drawdown_ladder_history"] = hist
            return {"data": data}
        if path.startswith("/bff/management/trade-journeys?"):
            return {"data": {"items": [journey(f"{session}T06:00:00Z")]}}
        return {"data": {"strategyPool": {"health": health_map}}}

    return check.run(fetch, datetime(2026, 12, 26, 7, 4, tzinfo=timezone.utc))


def test_post_ladder_warmup_fails_closed_on_invalid_shapes():
    session = "2026-12-24"
    dd_unknown = _drawdown_only_unknown_health()

    def run_with(rows, *, health_map=None, count=23, ladder_history=..., include_history=True):
        def fetch(path):
            if path.startswith("/bff/personas?"):
                return {"data": [{"id": "persona-0", "owner_lifecycle_state": "paper_running", "status": "active", "tenant_id": "t"}]}
            if path == "/api/v1/runtime-bindings":
                return {"data": [{"persona_id": "persona-0", "runtime_id": "rt-0", "deployment_stage": "paper", "status": "active"}]}
            if path.startswith("/api/v1/telemetry/"):
                data = {"pool_risk_snapshots": rows, "pool_risk_snapshot_retained_days": count}
                if include_history:
                    data["pool_drawdown_ladder_history"] = (
                        _ladder_history(rows, retained_days=count, first_row_day="2026-11-24")
                        if ladder_history is ...
                        else ladder_history
                    )
                return {"data": data}
            if path.startswith("/bff/management/trade-journeys?"):
                return {"data": {"items": [journey(f"{session}T06:00:00Z")]}}
            return {"data": {"strategyPool": {"health": health_map or dd_unknown}}}
        return check.run(fetch, datetime(2026, 12, 26, 7, 4, tzinfo=timezone.utc))

    # 1. Mid-window regression after drawdown_limit already appeared.
    regressed = _window_20(pre_count=6, session=session)
    regressed[10] = _warmup_row(regressed[10]["as_of"], drawdown_limit=None)
    assert run_with(regressed)["verdict"] == "failed"

    # 2. Prefix row failed policy read (unavailable_reason instead of resolved v2.0 policy).
    outage = _window_20(pre_count=6, session=session)
    outage[2] = _warmup_row(outage[2]["as_of"], drawdown_limit=None, policy_ref={"unavailable_reason": "CapitalPoolReadError"})
    assert run_with(outage)["verdict"] == "failed"

    # 3. Current session row missing drawdown_limit or drawdown_pct.
    missing_cur_limit = _window_20(pre_count=6, session=session)
    missing_cur_limit[-1] = _warmup_row(session, drawdown_limit=None)
    assert run_with(missing_cur_limit)["verdict"] == "failed"
    missing_cur_dd = _window_20(pre_count=6, session=session)
    missing_cur_dd[-1] = _warmup_row(session, drawdown_limit=0.05, drawdown_pct=None)
    assert run_with(missing_cur_dd)["verdict"] == "failed"

    # 4. All 20 rows drawdown-ready yet health still reports unknown.
    all_ready = _window_20(pre_count=0, session=session)
    assert run_with(all_ready)["verdict"] == "failed"

    # 5. gross_utilisation also unknown alongside drawdown_utilisation.
    both_unknown = {
        **dd_unknown,
        "gross_utilisation": {"status": "unknown", "value": None, "reason": "gross_notional_or_gross_limit_missing"},
    }
    assert run_with(_window_20(pre_count=6, session=session), health_map=both_unknown)["verdict"] == "failed"

    # 6. Missing, incomplete, mismatched, or contradictory ladder history fails closed.
    valid = _window_20(pre_count=6, session=session)
    assert run_with(valid)["verdict"] == "pending"
    assert run_with(valid, include_history=False)["verdict"] == "failed"
    assert run_with(valid, count=20, include_history=False)["verdict"] == "failed"
    assert run_with(valid, ladder_history=_ladder_history(valid, retained_days=23, history_complete=False))["verdict"] == "failed"
    assert run_with(valid, ladder_history=_ladder_history(valid, retained_days=22))["verdict"] == "failed"
    assert run_with(valid, ladder_history=_ladder_history(valid, retained_days=23, first_ladder_day="2026-11-24"))["verdict"] == "failed"
    assert run_with(valid, ladder_history=_ladder_history(valid, retained_days=23, pre_ladder_policy_errors=True))["verdict"] == "failed"
    assert run_with(valid, ladder_history=_ladder_history(valid, retained_days=23, pre_ladder_policy_refs=None))["verdict"] == "failed"
    assert run_with(valid, count=20, ladder_history=_ladder_history(valid, retained_days=20, first_row_day="2026-11-24"))["verdict"] == "failed"
    assert run_with(valid, ladder_history=_ladder_history(valid, retained_days=23, first_row_day="bad-date"))["verdict"] == "failed"
    for bad_pre_ref in (
        {"risk_policy_id": "rp-pool-persona-paper-1", "risk_policy_version": "2.0", "risk_policy_digest": "3" * 64},
        {"risk_policy_id": "rp-pool-persona-paper-1", "risk_policy_version": "3.0", "risk_policy_digest": "2" * 64},
        {"risk_policy_id": "rp-pool-persona-paper-1", "risk_policy_version": "4.0", "risk_policy_digest": "4" * 64},
        {"risk_policy_id": "rp-other-pool", "risk_policy_version": "2.0", "risk_policy_digest": "2" * 64},
    ):
        bad_hist = _ladder_history(valid, retained_days=23, first_row_day="2026-11-24", pre_ladder_policy_refs=[bad_pre_ref])
        assert run_with(valid, ladder_history=bad_hist)["verdict"] == "failed", bad_pre_ref


def test_post_ladder_warmup_rejects_unverified_pre_ladder_provenance():
    """Finding 4: generic null reason without verified earlier policy provenance fails closed."""
    session = "2026-12-24"
    dd_unknown = _drawdown_only_unknown_health()
    v3_ref = {
        "risk_policy_id": "rp-pool-persona-paper-1",
        "risk_policy_version": "3.0",
        "risk_policy_digest": "3" * 64,
    }

    def judge(rows):
        by_day = {r["as_of"]: r for r in rows}
        return check.judge_persona(
            "persona-0",
            by_day,
            23,
            dd_unknown,
            datetime.fromisoformat(session).date(),
            ladder_history=_ladder_history(rows, retained_days=23, first_row_day="2026-11-24"),
        )

    # 1. Codex repro: identical v3.0 id/version/digest on all 20 rows, first 6 missing drawdown_limit.
    same_v3 = _window_20(pre_count=6, session=session)
    for i in range(6):
        same_v3[i] = _warmup_row(same_v3[i]["as_of"], drawdown_limit=None, policy_ref=dict(v3_ref))
    res_same_v3 = judge(same_v3)
    assert res_same_v3["status"] == "failed"
    assert res_same_v3["passed"] is False
    assert res_same_v3["failures"] == ["pool_health_unknown:rows=23"]

    # 2. Earlier version string (2.0 -> 3.0) but identical policy digest fails closed.
    same_digest = _window_20(pre_count=6, session=session)
    for i in range(6):
        same_digest[i] = _warmup_row(
            same_digest[i]["as_of"],
            drawdown_limit=None,
            policy_ref={**v3_ref, "risk_policy_version": "2.0"},
        )
    assert judge(same_digest)["status"] == "failed"

    # 3. Same version (3.0 -> 3.0) even with distinct digest fails closed.
    same_ver = _window_20(pre_count=6, session=session)
    for i in range(6):
        same_ver[i] = _warmup_row(
            same_ver[i]["as_of"],
            drawdown_limit=None,
            policy_ref={**v3_ref, "risk_policy_digest": "2" * 64},
        )
    assert judge(same_ver)["status"] == "failed"

    # 4. Newer prefix version (4.0 -> 3.0) fails closed.
    newer_prefix = _window_20(pre_count=6, session=session)
    for i in range(6):
        newer_prefix[i] = _warmup_row(
            newer_prefix[i]["as_of"],
            drawdown_limit=None,
            policy_ref={
                "risk_policy_id": "rp-pool-persona-paper-1",
                "risk_policy_version": "4.0",
                "risk_policy_digest": "4" * 64,
            },
        )
    assert judge(newer_prefix)["status"] == "failed"

    # 5. Different risk_policy_id between prefix and suffix fails closed.
    diff_id = _window_20(pre_count=6, session=session)
    for i in range(6):
        diff_id[i] = _warmup_row(
            diff_id[i]["as_of"],
            drawdown_limit=None,
            policy_ref={
                "risk_policy_id": "rp-other-pool",
                "risk_policy_version": "2.0",
                "risk_policy_digest": "2" * 64,
            },
        )
    assert judge(diff_id)["status"] == "failed"

    # 6. Missing or non-numeric version or missing digest fails closed.
    for bad_ref in (
        {"risk_policy_id": "rp-pool-persona-paper-1", "risk_policy_version": "v-old", "risk_policy_digest": "2" * 64},
        {"risk_policy_id": "rp-pool-persona-paper-1", "risk_policy_version": "2.0"},
        {"risk_policy_id": "rp-pool-persona-paper-1", "risk_policy_digest": "2" * 64},
    ):
        malformed = _window_20(pre_count=6, session=session)
        malformed[0] = _warmup_row(malformed[0]["as_of"], drawdown_limit=None, policy_ref=bad_ref)
        assert judge(malformed)["status"] == "failed"

    # 7. Prefix row carrying policy_unavailable fails closed.
    with_unavail = _window_20(pre_count=6, session=session)
    with_unavail[1] = _warmup_row(
        with_unavail[1]["as_of"],
        drawdown_limit=None,
        policy_unavailable={"reason": "RiskPolicyError", "observed_at": "2026-11-30T06:30:00Z"},
    )
    assert judge(with_unavail)["status"] == "failed"


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
@pytest.mark.parametrize("pool_b", ["pool-b", None])
def test_warmup_never_combines_rows_of_two_runtimes(order, pool_b):
    """Codex PR #9365 R11 P2: a 20-row pre-ladder pool and a 14-row ladder pool make no pending window."""
    session = "2026-12-24"
    window = _window_20(pre_count=6, session=session)
    pre = [_warmup_row(r["as_of"], drawdown_limit=None, policy_ref=dict(window[0]["policy_ref"])) for r in window]
    served = {"a": [dict(r) for r in pre], "b": [dict(r) for r in window[6:]]}
    if pool_b:  # otherwise both name one pool and only the same-day disagreement tells them apart
        for name, rows in served.items():
            for r in rows:
                r["pool_id"] = f"pool-{name}"

    report = _run_runtimes(served, order, _drawdown_only_unknown_health(), session)
    assert report["verdict"] == "failed"
    assert report["pools"][0]["failures"] == ["pool_health_unknown:rows=20"]


@pytest.mark.parametrize("bounds,verdict", [
    ({}, "pending"),
    ({"window_start": "first", "window_end": "2026-12-24"}, "pending"),
    ({"window_end": "2026-12-23"}, "failed"),
    ({"window_start": "2026-11-26"}, "failed"),
])
def test_warmup_window_matches_supplied_health_bounds(bounds, verdict):
    session = "2026-12-24"
    window = _window_20(pre_count=6, session=session)
    bounds = {k: window[0]["as_of"] if v == "first" else v for k, v in bounds.items()}
    report = _run_runtimes({"a": window}, ("a",), {**_drawdown_only_unknown_health(), **bounds}, session)
    assert report["verdict"] == verdict
