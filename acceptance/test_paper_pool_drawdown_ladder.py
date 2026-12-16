"""Controls for the read-only paper pool drawdown ladder probe; every number here is a fixture."""
import importlib.machinery
import importlib.util
import json
from pathlib import Path

import pytest

from services.telemetry import pool_risk_snapshot

PATH = Path(__file__).parent / "probes" / "paper-pool-drawdown-ladder"
loader = importlib.machinery.SourceFileLoader("paper_pool_drawdown_ladder_probe", str(PATH))
spec = importlib.util.spec_from_loader(loader.name, loader)
probe = importlib.util.module_from_spec(spec)
loader.exec_module(probe)


def policy(warn=0.05, risk_off=0.10):
    return {"risk_policy_id": "rp", "drawdown_actions": {"warn": warn, "risk_off": risk_off}}


def row(*, as_of="2026-12-04", limit=0.10, dd=0.0, state="normal"):
    return {"as_of": as_of, "drawdown_limit": limit, "drawdown_pct": dd, "ladder_state": state}


@pytest.mark.parametrize("pol,expected", [
    (policy(), None), (policy(0.03, 0.06), None), (policy(0.05, 0.10), None),
    (policy(0.06, 0.10), "policy_warn_above_operator_bound"),
    (policy(0.05, 0.11), "policy_risk_off_above_operator_bound"),
    (policy(0.08, 0.08), "policy_warn_not_below_risk_off"),
    (policy(0.0, 0.1), "policy_warn_not_below_risk_off"),
    ({"drawdown_actions": {"warn": 0.05}}, "policy_drawdown_actions_incomplete"),
    ({"risk_policy_id": "rp"}, "policy_has_no_drawdown_actions"),
    (None, "policy_has_no_drawdown_actions"),
])
def test_policy_must_carry_a_ladder_inside_the_operator_bounds(pol, expected):
    assert probe.policy_failure(pol) == expected


@pytest.mark.parametrize("r,expected", [
    (row(), None),
    (row(dd=0.049), None),
    (row(dd=0.05, state="halved"), None),
    (row(dd=0.03, state="halved"), None),           # halved until recovered to 97.5% of the trigger peak
    (row(dd=0.10, state="reduce_only"), None),
    (row(dd=0.02, state="reduce_only"), None),      # reduce_only is sticky until a new policy version
    (row(dd=0.05, state="normal"), "snapshot_ladder_state_inconsistent_with_drawdown"),
    (row(dd=0.12, state="halved"), "snapshot_ladder_state_inconsistent_with_drawdown"),
    (row(limit=None), "snapshot_drawdown_limit_not_policy_risk_off"),
    (row(limit=0.12), "snapshot_drawdown_limit_not_policy_risk_off"),
    (row(state=None), "snapshot_ladder_state_or_drawdown_unknown"),
    (row(dd=None), "snapshot_ladder_state_or_drawdown_unknown"),
])
def test_newest_row_limit_and_state_must_match_the_policy_and_drawdown(r, expected):
    assert probe.snapshot_failure(policy(), [r]) == expected


def test_only_the_newest_row_is_judged_and_no_rows_fail():
    old_bad = row(as_of="2026-12-03", limit=None)
    assert probe.snapshot_failure(policy(), [old_bad, row(as_of="2026-12-04")]) is None
    assert probe.snapshot_failure(policy(), []) == "no_snapshot_row"


def _summary(pool, rows, **extra):
    return {"capital_pool_id": pool, "deployment_stage": "paper", "pool_risk_snapshots": rows, **extra}


def run(summaries, policies):
    code, report = probe.run(lambda path: {"summaries": summaries},
                             lambda pool: ({"resolved": True, "policy": policies[pool]} if pool in policies else
                                           {"resolved": False, "reason_code": "risk_policy_profile_mapping_unapproved",
                                            "reason": "free text", "policy": {"x": 1}}))
    return code, report


def placeholder(day):
    return {**row(as_of=day, limit=None, dd=None, state=None),
            "equity": None, "equity_basis": "owner_valuation_missing"}


def test_one_pending_day_counts_once_and_older_placeholders_do_not_count():
    pool = "pool-persona-paper-a"
    pending = placeholder("2026-12-07")
    rows = [pending, placeholder("2026-12-03"), row(), pending, row(as_of="2026-12-02", limit=None)]
    code, report = run([_summary(pool, rows)], {pool: policy()})
    assert (code, report["pools"], report["failed"]) == (0, 1, {})
    assert report["pending_valuation"] == {pool: "2026-12-07"}


def test_two_pending_days_are_overdue():
    pool = "pool-persona-paper-a"
    rows = [placeholder("2026-12-08"), row(), placeholder("2026-12-07")]
    code, report = run([_summary(pool, rows)], {pool: policy()})
    assert (code, report["failed"]) == (1, {pool: "snapshot_valuation_overdue"})


def test_only_placeholders_have_no_snapshot_to_judge():
    rows = [placeholder("2026-12-07"), placeholder("2026-12-08")]
    assert probe.snapshot_failure(policy(), rows) == "no_snapshot_row"


@pytest.mark.parametrize("fields", [
    {"equity": None, "equity_basis": "owner_valuation"},
    {"equity": 100, "equity_basis": "owner_valuation_missing"},
    {"equity_basis": "owner_valuation_missing"},
])
def test_only_explicit_null_equity_with_missing_valuation_basis_is_skipped(fields):
    newest = {**row(as_of="2026-12-07", limit=None), **fields}
    assert probe.snapshot_failure(policy(), [row(), newest]) == "snapshot_drawdown_limit_not_policy_risk_off"


@pytest.mark.parametrize("limit", [None, 0.08])
def test_pending_day_does_not_hide_bad_limit_even_with_unavailable_policy_ref(limit):
    pool = "pool-persona-paper-a"
    bad = {**row(as_of="2026-12-07", limit=limit), "equity": 100, "equity_basis": "owner_valuation",
           "policy_ref": {"unavailable_reason": "risk_policy_facts_missing"}}
    code, report = run([_summary(pool, [bad, placeholder("2026-12-08"), row()])], {pool: policy()})
    assert (code, report["failed"]) == (1, {pool: "snapshot_drawdown_limit_not_policy_risk_off"})
    assert report["pending_valuation"] == {pool: "2026-12-08"}


def test_pending_day_cannot_print_arbitrary_as_of_text():
    pool = "pool-persona-paper-a"
    code, report = run([_summary(pool, [row(), placeholder("2026-12-07/private")])], {pool: policy()})
    assert code == 1 and "private" not in json.dumps(report)


@pytest.mark.parametrize("holding", [True, False], ids=["holding", "flat"])
def test_post_close_heartbeat_then_official_valuation(holding):
    pool = "pool-persona-paper-agora"
    positions = [{"symbol": "2330.TW", "quantity": 1}] if holding else []
    current = {"capital_pool_id": pool, "deployment_stage": "paper", "positions": positions,
               "position_count": len(positions), "ledger_fill_count": len(positions),
               "quarter_equity_observations": []}

    def value(day):
        at = f"{day}T00:00:00Z"
        observation = {"status": "known", "as_of": at, "initial_cash": 10000, "equity": 10000,
                       "cash": 9000 if holding else 10000,
                       "mark_refs": [{"symbol": "2330.TW", "as_of": at}] if holding else []}
        current["quarter_equity_observations"].append(observation)
        pool_risk_snapshot.apply_event(
            current, {"event_type": "pnl_snapshot", "created_at": f"{day}T06:49:41Z"},
            observation=observation, metadata={
                "position_facts": [{"symbol": "2330.TW", "notional": 1000}] if holding else [],
                "risk_policy_facts": {"risk_policy_id": "rp", "risk_policy_version": "1",
                                      "risk_policy_digest": "d" * 64, "gross_limit": 2.0,
                                      "drawdown_warn": 0.05, "drawdown_risk_off": 0.10}})

    value("2026-12-14")
    pool_risk_snapshot.apply_event(current, {"event_type": "heartbeat", "created_at": "2026-12-15T05:31:00Z"},
                                   observation=None, metadata={})
    summary = pool_risk_snapshot.served_view(current)
    latest = summary["pool_risk_snapshots"][-1]
    assert latest["as_of"] == "2026-12-15"
    assert latest["equity_basis"] == ("owner_valuation_missing" if holding else "flat_never_filled_initial_cash")
    code, report = run([summary], {pool: policy()})
    assert (code, report["pools"]) == (0, 1)
    assert report["pending_valuation"] == ({pool: "2026-12-15"} if holding else {})

    value("2026-12-15")
    summary = pool_risk_snapshot.served_view(current)
    assert summary["pool_risk_snapshots"][-1]["equity_basis"] == "owner_valuation"
    code, report = run([summary], {pool: policy()})
    assert (code, report["pools"], report["pending_valuation"]) == (0, 1, {})


def test_run_passes_when_every_trading_pool_conforms_and_ignores_other_pools():
    code, report = run(
        [_summary("pool-persona-paper-a", [row()]), _summary("pool-persona-paper-b", [row(dd=0.06, state="halved")]),
         _summary("pool-shared", []), _summary("pool-persona-paper-r", [], retired_at="2026-12-01"),
         {"capital_pool_id": "pool-persona-paper-live", "deployment_stage": "live"}],
        {"pool-persona-paper-a": policy(), "pool-persona-paper-b": policy()})
    assert (code, report["status"], report["pools"]) == (0, "passed", 2)


def test_run_fails_naming_the_pool_and_code_without_payloads():
    code, report = run([_summary("pool-persona-paper-a", [row()]), _summary("pool-persona-paper-b", [row()])],
                       {"pool-persona-paper-a": policy(), "pool-persona-paper-b": {"gross_limit": 2.0}})
    assert code == 1
    assert report["failed"] == {"pool-persona-paper-b": "policy_has_no_drawdown_actions"}
    text = json.dumps(report)
    assert "gross_limit" not in text and "token" not in text.lower()


UNRESOLVED = {"pool-persona-paper-u": "policy_unresolved:risk_policy_profile_mapping_unapproved"}


def test_pending_and_unresolved_pools_keep_their_own_verdicts_without_extra_reads():
    holding, flat, unresolved = "pool-persona-paper-a", "pool-persona-paper-b", "pool-persona-paper-u"
    rows = [row(dd=0.12, state="halved"), placeholder("2026-12-07")]
    summaries = [_summary(holding, rows), _summary(flat, [row()]), _summary(unresolved, rows)]
    reads = []

    def telemetry(path):
        reads.append(path)
        return {"summaries": summaries}

    def resolve(pool):
        reads.append(pool)
        if pool == unresolved:
            return {"resolved": False, "reason_code": "risk_policy_profile_mapping_unapproved"}
        return {"resolved": True, "policy": policy()}

    code, report = probe.run(telemetry, resolve)
    assert reads == ["/api/telemetry/runtime-summaries", holding, flat, unresolved]
    assert (code, report["pools"], report["unresolved"]) == (1, 2, UNRESOLVED)
    assert report["failed"] == {holding: "snapshot_ladder_state_inconsistent_with_drawdown"}
    assert report["pending_valuation"] == {holding: "2026-12-07"}


def test_unresolved_pool_is_named_and_not_failed_mixed_with_pass_exits_0():
    code, report = run([_summary("pool-persona-paper-a", [row()]), _summary("pool-persona-paper-u", [])],
                       {"pool-persona-paper-a": policy()})
    assert (code, report["status"], report["pools"], report["failed"]) == (0, "passed", 1, {})
    assert report["unresolved"] == UNRESOLVED
    assert "free text" not in json.dumps(report)


def test_resolved_fail_plus_unresolved_exits_1():
    code, report = run([_summary("pool-persona-paper-a", [row(limit=0.2)]), _summary("pool-persona-paper-u", [])],
                       {"pool-persona-paper-a": policy()})
    assert code == 1 and list(report["failed"]) == ["pool-persona-paper-a"]
    assert report["unresolved"] == UNRESOLVED


def test_all_unresolved_exits_77_naming_them():
    code, report = run([_summary("pool-persona-paper-u", [])], {})
    assert code == 77 and report["unresolved"] == UNRESOLVED and report["failed"] == {}


def test_unresolved_reason_code_is_sanitised():
    assert probe.unresolved_code({"reason_code": "Bad Text!"}) == "policy_unresolved:unknown"
    assert probe.unresolved_code(None) == "policy_unresolved:unknown"


def test_unreadable_or_empty_inputs_are_77():
    assert run([], {})[0] == 77

    def boom(_path):
        raise OSError("secret-token-path")

    code, report = probe.run(boom, boom)
    assert code == 77 and "secret" not in json.dumps(report)


def test_without_credentials_the_probe_exits_77_and_prints_no_secret(monkeypatch, capsys):
    for name in ("PANTHEON_TELEMETRY_API_URL", "PANTHEON_CAPITAL_API_URL"):
        monkeypatch.delenv(name, raising=False)
    assert probe.main() == 77
    assert json.loads(capsys.readouterr().out)["status"] == "unverifiable"


def test_probe_declares_owner_and_service_headers():
    head = PATH.read_text().splitlines()[:6]
    assert "# acceptance-owner: PAPER-POOL-DRAWDOWN-LADDER-20261205" in head
    assert any(line.startswith("# acceptance-compose-service: ") for line in head)
