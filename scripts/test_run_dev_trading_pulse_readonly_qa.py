from __future__ import annotations

import copy
import json
import math
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_dev_trading_pulse_readonly_qa as qa  # noqa: E402

FE, BFF = "a" * 40, "b" * 40
SECRET = "VIEWER-SECRET-XYZ"
TOKEN = "BEARER-XYZ"
ENV = {"DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_ID": "viewer-id", "DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET": SECRET}
T = "tenant-1"
PEOPLE = [{"persona_id": "p1", "tenant_id": T, "name": "澄川"}, {"persona_id": "p2", "tenant_id": T, "name": "Probe"},
          {"persona_id": "px", "tenant_id": "other", "name": "Foreign"}]
BINDINGS = [
    {"runtime_id": "rt-1", "runtime_binding_id": "rb-1", "persona_id": "p1", "deployment_stage": "paper",
     "tenant_id": T, "strategy_id": "s1"},
    {"runtime_id": "rt-2", "runtime_binding_id": "rb-2", "persona_id": "p2", "deployment_stage": "paper",
     "tenant_id": T, "strategy_id": "s2"},
    {"runtime_id": "rt-3", "runtime_binding_id": "rb-3", "persona_id": "p1", "deployment_stage": "paper",
     "tenant_id": T, "status": "retired"},
]
TELEMETRY = {"tenant_id": T, "binding_id": "rb-1", "ledger_fill_count": 0, "pnl": 0,
             "pnl_currency": "TWD", "pnl_period_start_at": "2026-11-18T07:00:04Z",
             "pnl_at": "2026-11-23T23:34:52Z", "pnl_definition": "fill_cash_ledger_mark_to_market",
             "fill_rate_details": {"numerator": 0, "denominator": 452}}
JOURNEY = {"journey_id": "j1", "persona_id": "p1", "symbol": "2317.TWSE",
           "outcome": {"reason_code": "insufficient_cash", "submitted_to_broker": False,
                       "reason_detail": {"required": 100034.3461, "available": 100000, "requested_quantity": 452}}}
TIMELINE = {"items": [{"source_event_id": "ev1", "occurred_at": "2026-11-19T23:46:17Z",
                       "reason_code": "insufficient_cash", "submitted_to_broker": False,
                       "reason_detail": {"required": 100034.3461, "available": 100000, "requested_quantity": 452}}]}
SUMMARY = {"schema": qa.SUMMARY_SCHEMA, "mode": "acceptance", "pass": True,
           "runs": [{"locale": "zh-TW", "width": 1440}, {"locale": "zh-TW", "width": 390},
                    {"locale": "en-US", "width": 1440}]}


SPEC = {"strategy_id": "s1", "owner_tenant": T,
        "metadata": {"strategy_spec": {"market_scope": {"symbols": ["2317.TWSE"]}}}}


class Net:
    def __init__(self, drift=False, tenant=T, roster_change=False, telemetry=None, spec=SPEC, spec_status=200, bare=False):
        self.spec, self.spec_status, self.bare = spec, spec_status, bare
        self.calls, self.version_calls, self.roster_calls = [], 0, 0
        self.drift, self.tenant, self.roster_change = drift, tenant, roster_change
        self.telemetry = telemetry or TELEMETRY

    def __call__(self, url, method, headers, body, timeout):
        self.calls.append((method, url))
        path = url.split("mvl-cap.tw", 1)[1]
        if path == "/bff/auth/dev-login":
            return 200, {"access_token": TOKEN}
        if path.endswith("/deployment.json") or path == "/deployment.json":
            return 200, {"frontendSha": FE}
        if path == "/bff/version":
            self.version_calls += 1
            sha = "c" * 40 if self.drift and self.version_calls > 1 else BFF
            return 200, {"source_commit_sha": sha, "config_posture": {"auth_mode": "strict", "auth_stub": False}}
        assert headers["Authorization"] == f"Bearer {TOKEN}", path
        assert method == "GET" or path == "/bff/auth/dev-login"
        assert "trading-pulse" not in path
        if path == "/bff/me":
            return 200, {"data": {"tenant_id": self.tenant}}
        if path == "/api/v1/personas":
            return 200, {"data": PEOPLE}
        if path == "/api/v1/runtime-bindings":
            self.roster_calls += 1
            extra = [{"runtime_id": "rt-n", "persona_id": "p1", "deployment_stage": "paper", "tenant_id": T}]
            return 200, {"data": BINDINGS + (extra if self.roster_change and self.roster_calls > 1 else [])}
        if path == "/api/v1/knowledge/strategy-specs/s1":
            return self.spec_status, (self.spec if self.bare else {"data": self.spec})
        if path == "/api/v1/telemetry/rt-1/summary":
            return 200, {"data": self.telemetry}
        if path.startswith("/bff/management/trade-journeys/j1/timeline"):
            return 200, {"data": TIMELINE}
        if path.startswith("/bff/management/trade-journeys/j1"):
            return 200, {"data": JOURNEY}
        raise AssertionError(path)


class Cli:
    def __init__(self, code=0, summary=SUMMARY, images=1, ready=0):
        self.code, self.summary, self.images, self.ready, self.calls = code, summary, images, ready, []

    def __call__(self, argv, stdin, timeout, cwd=None):
        self.calls.append((list(argv), stdin))
        if argv[:2] == ["node", "--input-type=module"]:
            return self.ready, "", "not ready" if self.ready else ""
        out = Path(argv[argv.index("--out-dir") + 1]) / "trading-pulse-x"
        out.mkdir(parents=True)
        if self.summary is not None:
            (out / "summary.json").write_text(json.dumps({**self.summary, "leak": f"{SECRET} {TOKEN}"}))
        for i in range(self.images):
            (out / f"shot{i}.png").write_bytes(b"png")
        return self.code, f"stdout {SECRET}", f"stderr {TOKEN}"


def make(tmp_path, **over):
    cli = tmp_path / "fe" / qa.CLI_RELATIVE
    cli.parent.mkdir(parents=True)
    cli.write_text("// mode trading-pulse")
    opts = dict(fe_url="https://app.dev.mvl-cap.tw", bff_url="https://api.dev.mvl-cap.tw", fe_sha=FE, bff_sha=BFF,
                root_run_id="9", run_attempt="1", tenant_id=T, history_journey_id="j1", history_event_id="ev1",
                history_environment="paper", frontend_checkout=str(tmp_path / "fe"), out_dir=str(tmp_path / "out"),
                evidence_dir=str(tmp_path / "ev"), evidence_out=str(tmp_path / "ev" / "r.json"))
    opts.update(over)
    import argparse
    return argparse.Namespace(**opts)


def probe(person):
    return person["name"] == "Probe"


def run(tmp_path, net=None, cli=None, env=ENV, **over):
    net, cli = net or Net(), cli or Cli()
    caller = qa.Caller(make(tmp_path, **over), env, http=net, cli_runner=cli, probe=probe)
    return caller.run(), net, cli


def test_pass_maps_exit_zero_and_builds_independent_witness(tmp_path):
    ev, net, cli = run(tmp_path)
    assert ev["outcome"] == "pass", ev
    argv, stdin = cli.calls[-1]
    assert argv[argv.index("--mode") + 1] == "trading-pulse"
    assert SECRET not in " ".join(argv) and TOKEN not in " ".join(argv)
    payload = json.loads(stdin)
    assert payload["profile"] == {"client_id": "viewer-id", "client_secret": SECRET}
    assert payload["expected"] == {"fe": FE, "bff": BFF, "tenant_id": T}
    src = payload["sources"]
    assert [r["runtime_id"] for r in src["rows"]] == ["rt-1"]  # probe excluded, retired and foreign skipped
    assert src["excluded"] == [{"persona_id": "p2", "persona_name": "Probe", "runtime_id": "rt-2"}]
    assert src["rows"][0]["requested_quantity"] == 452 and src["rows"][0]["ledger_fill_count"] == 0
    assert src["pnl_groups"][0]["covered_persona_count"] == 1
    assert all("trading-pulse" not in p["source"] for p in src["provenance"])
    assert payload["history"]["event_id"] == "ev1" and payload["history"]["submitted_to_broker"] is False
    assert payload["history"]["reason_text"]["zh-TW"] == "現金不足"
    assert not any("trading-pulse" in url for _, url in net.calls)


def test_secrets_never_reach_evidence_or_files(tmp_path):
    ev, _, _ = run(tmp_path)
    blob = json.dumps(ev) + "".join(p.read_text() for p in (tmp_path / "ev").glob("*.json"))
    assert SECRET not in blob and TOKEN not in blob
    assert sorted(p.name for p in (tmp_path / "ev").iterdir()) == ["trading-pulse-shot0.png", "trading-pulse-summary.json"]


@pytest.mark.parametrize("code,outcome,exit_code", [(0, "pass", 0), (1, "failed", 1), (2, "unproven", 2), (9, "unproven", 2)])
def test_cli_exit_codes_mapped_without_rewriting(tmp_path, code, outcome, exit_code):
    ev, _, _ = run(tmp_path, cli=Cli(code=code))
    assert ev["outcome"] == outcome and qa.EXIT_BY_OUTCOME[ev["outcome"]] == exit_code


def test_exit_zero_without_positive_summary_is_unproven(tmp_path):
    for summary in (None, {**SUMMARY, "pass": False}, {**SUMMARY, "mode": "baseline_failure_record_only"},
                    {**SUMMARY, "runs": SUMMARY["runs"][:2]}):
        ev, _, _ = run(tmp_path / str(id(summary)), cli=Cli(summary=summary))
        assert ev["outcome"] == "unproven"


def test_too_many_screenshots_is_unproven(tmp_path):
    ev, _, _ = run(tmp_path, cli=Cli(images=3))
    assert ev["reason_code"] == "evidence_budget"


def test_missing_viewer_credentials(tmp_path):
    ev, _, cli = run(tmp_path, env={})
    assert ev["reason_code"] == "missing_profile" and not cli.calls


def test_pair_mismatch_and_drift(tmp_path):
    ev, _, _ = run(tmp_path / "a", fe_sha="d" * 40)
    assert ev["reason_code"] == "pair_mismatch"
    ev, _, _ = run(tmp_path / "b", net=Net(drift=True))
    assert ev["reason_code"] == "pair_mismatch" and "cli_result" in ev


def test_wrong_tenant_and_roster_change_are_unproven(tmp_path):
    ev, _, _ = run(tmp_path / "a", net=Net(tenant="other"))
    assert ev["reason_code"] == "viewer_tenant_mismatch"
    ev, _, _ = run(tmp_path / "b", net=Net(roster_change=True))
    assert ev["reason_code"] == "roster_changed_during_read"


class SecondRead(Net):
    """Registry reads where only the closing read is rewritten."""

    def __init__(self, path, rewrite, both=list):
        super().__init__()
        self.path, self.rewrite, self.both, self.reads = path, rewrite, both, 0

    def __call__(self, url, method, headers, body, timeout):
        status, doc = super().__call__(url, method, headers, body, timeout)
        if url.endswith(self.path):
            self.reads += 1
            data = [{**r, "updated_at": "2026-12-30T00:00:00Z"} if r.get("status") == "retired" else dict(r)
                    for r in self.both(copy.deepcopy(doc["data"]))]
            doc = {"data": self.rewrite(data) if self.reads > 1 else data}
        return status, doc


def witnessed_sources(tmp_path, path, rewrite, both=list):
    net = SecondRead(path, rewrite, both)
    caller = qa.Caller(make(tmp_path), ENV, http=net, probe=probe,
                       now=lambda: datetime(2026, 12, 30, tzinfo=timezone.utc))
    caller.token = TOKEN
    sources = caller.build_sources("https://api.dev.mvl-cap.tw")
    assert net.reads == 2
    return sources, net


def patched(key, **change):
    return lambda data: [{**r, **change} if key in r.values() else r for r in data]


def first_patched(**change):
    return lambda data: [{**data[0], **change}, *data[1:]]


@pytest.mark.parametrize("path,rewrite", [
    ("/api/v1/runtime-bindings", patched("rb-3", updated_at="2026-12-30T00:00:15Z")),
    ("/api/v1/runtime-bindings", lambda data: data[::-1]),
    ("/api/v1/personas", lambda data: data[::-1]),
])
def test_retired_timestamp_or_order_change_keeps_the_same_witness(tmp_path, path, rewrite):
    expected, plain = witnessed_sources(tmp_path / "a", path, lambda data: data)
    actual, net = witnessed_sources(tmp_path / "b", path, rewrite)
    assert actual == expected
    assert net.calls == plain.calls  # no extra reads or retry


@pytest.mark.parametrize("path,rewrite", [
    ("/api/v1/runtime-bindings", patched("rb-1", updated_at="2026-12-30T00:00:15Z")),
    ("/api/v1/runtime-bindings", patched("rb-3", retired_at="2026-12-30T00:00:15Z")),
    ("/api/v1/runtime-bindings", patched("rb-3", status="active")),
    ("/api/v1/runtime-bindings", patched("rb-3", status="paused")),
    ("/api/v1/runtime-bindings", patched("rb-3", tenant_id="other")),
    ("/api/v1/runtime-bindings", patched("rb-3", strategy_id="s9")),
    ("/api/v1/runtime-bindings", patched("rb-3", persona_id="p2")),
    ("/api/v1/runtime-bindings", patched("rb-3", runtime_id="rt-9")),
    ("/api/v1/runtime-bindings", patched("rb-3", runtime_binding_id="rb-9")),
    ("/api/v1/runtime-bindings", patched("rb-3", metadata={"updated_at": "2026-12-30T00:00:15Z"})),
    ("/api/v1/runtime-bindings", patched("rb-1", status="paused")),
    ("/api/v1/runtime-bindings", lambda data: data[1:]),
    ("/api/v1/runtime-bindings", lambda data: data[:2]),
    ("/api/v1/runtime-bindings", lambda data: data + [data[-1]]),
    ("/api/v1/runtime-bindings", lambda data: data[::-1] + [{"status": "retired"}]),
    ("/api/v1/personas", patched("p1", updated_at="2026-12-30T00:00:15Z")),
    ("/api/v1/personas", lambda data: data + [data[0]]),
    ("/api/v1/personas", first_patched(persona_id=["p1"])),
    ("/api/v1/personas", first_patched(persona_id={"id": "p1"})),
])
def test_effective_or_unproven_roster_change_stays_unproven(tmp_path, path, rewrite):
    with pytest.raises(qa.Unproven) as raised:
        witnessed_sources(tmp_path, path, rewrite)
    assert raised.value.code == "roster_changed_during_read"


@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize("closing", [1, 1.0])
def test_json_type_change_in_a_classifier_flag_stays_unproven(tmp_path, order, closing):
    flagged = patched("p2", metadata={"is_probe": True})
    net = SecondRead("/api/v1/personas", lambda data: patched("p2", metadata={"is_probe": closing})(data)[::order], flagged)
    caller = qa.Caller(make(tmp_path), ENV, http=net)  # real default classifier
    caller.token = TOKEN
    with pytest.raises(qa.Unproven) as raised:
        caller.build_sources("https://api.dev.mvl-cap.tw")
    assert raised.value.code == "roster_changed_during_read" and net.reads == 2


@pytest.mark.parametrize("claim", [
    {"runtime_binding_id": " rb-1 "},
    {"runtime_binding_id": "rb-1"},
    {"binding_id": "rb-1"},
])
def test_retired_binding_without_its_own_identity_is_compared_exactly(tmp_path, claim):
    with pytest.raises(qa.Unproven) as raised:
        witnessed_sources(tmp_path, "/api/v1/runtime-bindings",
                          patched("rt-3", updated_at="2026-12-30T00:00:15Z"), patched("rt-3", **claim))
    assert raised.value.code == "roster_changed_during_read"


def test_missing_history_and_cli(tmp_path):
    ev, _, _ = run(tmp_path / "a", history_event_id="")
    assert ev["reason_code"] == "missing_history"
    ev, _, _ = run(tmp_path / "b", history_event_id="nope")
    assert ev["reason_code"] == "history_unavailable"
    args = make(tmp_path / "c")
    (Path(args.frontend_checkout) / qa.CLI_RELATIVE).write_text("// old persona-strategy only")
    ev = qa.Caller(args, ENV, http=Net(), cli_runner=Cli(), probe=probe).run()
    assert ev["reason_code"] == "missing_cli_mode"


def test_not_ready_blocks_before_any_credential_use(tmp_path):
    ev, net, _ = run(tmp_path, cli=Cli(ready=3))
    assert ev["reason_code"] == "cli_not_ready" and not net.calls


def test_main_exit_code_and_required_args(tmp_path, capsys):
    assert qa.main([], ENV) == 2
    argv = ["--fe-url", "https://app.dev.mvl-cap.tw", "--bff-url", "https://api.dev.mvl-cap.tw", "--fe-sha", FE,
            "--bff-sha", BFF, "--root-run-id", "9", "--tenant-id", T, "--history-journey-id", "j1",
            "--history-event-id", "ev1", "--frontend-checkout", str(tmp_path), "--out-dir", str(tmp_path / "o"),
            "--evidence-out", str(tmp_path / "e.json")]
    assert qa.main(argv, {}) == 2  # no CLI / credentials: unproven, never pass


def test_symbol_comes_from_strategy_spec_not_binding_or_telemetry(tmp_path):
    tele = {**TELEMETRY, "underlying_symbol": "WRONG.TELEMETRY"}
    ev, net, cli = run(tmp_path, net=Net(telemetry=tele))
    assert ev["outcome"] == "pass", ev
    payload = json.loads(cli.calls[-1][1])
    assert payload["sources"]["rows"][0]["underlying_symbol"] == "2317.TWSE"
    assert any("strategy-specs/s1" in u for _, u in net.calls)


@pytest.mark.parametrize("net", [
    Net(spec={**SPEC, "metadata": {}}),
    Net(spec={**SPEC, "owner_tenant": "other"}),
    Net(spec={**SPEC, "strategy_id": "zzz"}),
    Net(spec={**SPEC, "metadata": {"strategy_spec": {"market_scope": {"symbols": ["A", "B"]}}}}),
    Net(spec_status=503),
])
def test_unavailable_symbol_source_is_unproven_naming_row_and_fact(tmp_path, net):
    ev, _, cli = run(tmp_path, net=net)
    assert ev["outcome"] == "unproven" and ev["reason_code"] == "identity_missing"
    assert "澄川" in ev["reason"] and "rt-1" in ev["reason"]
    assert not any("--mode" in argv for argv, _ in cli.calls)


def test_binding_without_strategy_id_has_no_symbol_source(tmp_path):
    sid = BINDINGS[0].pop("strategy_id")
    BINDINGS[0]["underlying_symbol"] = "2317.TWSE"  # a binding-carried symbol is not an independent source
    try:
        ev, _, _ = run(tmp_path)
    finally:
        BINDINGS[0]["strategy_id"] = sid
        del BINDINGS[0]["underlying_symbol"]
    assert ev["reason_code"] == "identity_missing" and "no strategy_id" in ev["reason"]


# Sanitized hosted shape: the strategy-spec document at top level, no data envelope.
HOSTED_SPEC = {"strategy_id": "s1", "owner_tenant": T,
               "metadata": {"strategy_spec": {"market_scope": {"symbols": ["2317.TWSE"]}}},
               "meta": {"surfaces": {"strategy_spec_detail": {"status": "ok"}}}}


def test_bare_hosted_strategy_spec_yields_symbol(tmp_path):
    ev, _, cli = run(tmp_path, net=Net(spec=HOSTED_SPEC, bare=True))
    assert ev["outcome"] == "pass", ev
    assert json.loads(cli.calls[-1][1])["sources"]["rows"][0]["underlying_symbol"] == "2317.TWSE"


def test_enveloped_strategy_spec_still_accepted(tmp_path):
    ev, _, _ = run(tmp_path, net=Net(spec=HOSTED_SPEC))
    assert ev["outcome"] == "pass", ev


@pytest.mark.parametrize("status", ["degraded", "unavailable"])
def test_degraded_spec_surface_yields_no_symbol(tmp_path, status):
    spec = {**HOSTED_SPEC, "meta": {"surfaces": {"strategy_spec_detail": {"status": status}}}}
    ev, _, _ = run(tmp_path, net=Net(spec=spec, bare=True))
    assert ev["reason_code"] in {"identity_missing", "source_unavailable"} and ev["outcome"] == "unproven"



@pytest.mark.parametrize("tele,expected", [
    ({"pnl_period_start_at": "2026-11-01T00:00:00Z", "pnl_at": "e"}, "2026-11-01T00:00:00Z"),
    ({"pnl_period_start_at": "s", "pnl_period_label": "2026Q4"}, "2026Q4"),
    ({"pnl_period_start_at": "s", "pnl_period_label": "L", "pnl_period": "P"}, "P"),
    ({"pnl_period_start_at": "s", "pnl_period": {"start_at": "S0", "as_of": "A"}}, "S0"),
])
def test_legacy_pnl_period_preserved_but_incomplete_scope_is_not_a_group(tmp_path, tele, expected):
    base = {k: v for k, v in TELEMETRY.items() if k not in {"pnl_period_start_at", "pnl_at"}}
    ev, _, cli = run(tmp_path, net=Net(telemetry={**base, **tele}))
    assert ev["outcome"] == "pass", ev
    src = json.loads(cli.calls[-1][1])["sources"]
    assert src["rows"][0]["pnl_period"] == expected
    assert "/" not in str(src["rows"][0]["pnl_period"]) or expected.count("/") == 0
    assert src["pnl_groups"] == []  # labels and invalid dates cannot establish an economic interval


def test_missing_period_stays_unproven_group(tmp_path):
    base = {k: v for k, v in TELEMETRY.items() if k not in {"pnl_period_start_at", "pnl_at"}}
    _, _, cli = run(tmp_path, net=Net(telemetry=base))
    src = json.loads(cli.calls[-1][1])["sources"]
    assert src["rows"][0]["pnl_period"] is None and src["pnl_groups"] == []


# Minimal source projections from the existing hosted ledger wire shape (#7872,
# 2026-11-26): raw pnl_currency null, dated PnL, known quantity evidence. The
# December 1 release artifact holds masked verdicts, not raw owner bodies.
START, END = "2026-11-18T07:00:04Z", "2026-11-23T23:34:52Z"
WINDOW = {"start_at": "2026-11-19T00:00:00Z", "end_exclusive_at": "2026-11-20T00:00:00Z",
          "timezone": "UTC", "basis": "submitted_orders"}
LEDGER = {**TELEMETRY, "pnl": -168.0851249999978, "pnl_currency": None,
          "positions": [{"symbol": "2317.TWSE", "quantity": 45, "currency": "TWD"}],
          "last_fill": {"symbol": "2317.TWSE", "currency": "TWD"},
          "_currency_by_symbol": {"2317.TWSE": "TWD"},
          "fill_rate_details": {"status": "known", "numerator": 0, "denominator": 452,
                                "unit": "absolute_order_quantity", "window": WINDOW}}


def witness(tmp_path, raw):
    result, net, cli = run(tmp_path, net=Net(telemetry=raw))
    assert result["outcome"] == "pass", result
    assert not any("trading-pulse" in path for _, path in net.calls)
    return json.loads(cli.calls[-1][1])["sources"]


def test_browser_witness_recovers_missing_pnl_from_raw_lineage_and_keeps_raw_digest(tmp_path):
    # Shared observed-shape fixture contains raw ledger facts, never Pulse DTOs.
    from acceptance.test_trading_pulse_operator import lineage_ledger_fixture
    raw = lineage_ledger_fixture()
    raw.update(runtime_id="rt-1", binding_id="rb-1", tenant_id=T)
    raw["ledger_book"]["binding_id"] = "rb-1"
    raw["paper_account_lineage_binding_ids"][-1] = "rb-1"
    for obs in raw["quarter_equity_observations"]:
        obs["runtime_id"] = "rt-1"
    original = copy.deepcopy(raw)
    src = witness(tmp_path, raw)
    row = src["rows"][0]
    expected = raw["ledger_book"]["account_facts"]["realized_pnl"] - raw["ledger_book"]["account_facts"]["total_costs"]
    assert row["pnl"] == pytest.approx(expected, abs=1e-6)
    assert row["return_on_capital"] == pytest.approx(expected / 100000.0)
    assert row["pnl_currency"] == "TWD" and row["source_status"] == "available"
    assert row["pnl_period"] == row["pnl_period_start_at"] == "2026-11-10T07:01:46Z"
    assert row["pnl_period_end_at"] == "2026-12-03T23:36:20Z"
    assert len(src["pnl_groups"]) == 1 and src["pnl_groups"][0]["value"] == pytest.approx(expected)
    ledger_digest = next(p["sha256"] for p in src["provenance"] if p["source"].startswith("ledger:"))
    assert ledger_digest == qa._digest({"rt-1": original})
    assert raw == original and "pnl" not in raw


@pytest.mark.parametrize("patch,state", [
    ({}, "known"),  # verified 0/452 is a measured zero
    ({"staleness": {"is_stale": True}}, "stale"),
    ({"staleness": {"status": "stale"}}, "stale"),
    ({"staleness": {"age_seconds": 301, "threshold_seconds": 300}}, "stale"),
    ({"staleness": {"age_seconds": 299, "threshold_seconds": 300}}, "known"),
    ({"staleness": {"age_seconds": 300, "threshold_seconds": 300}}, "stale"),
    ({"staleness": {}}, "stale"),
    ({"_valuation_failure": {"code": "missing_market_marks"}}, "stale"),
    ({"fill_rate_status": "unavailable"}, "unavailable"),
    ({"fill_rate_reason": "telemetry_unavailable"}, "unavailable"),
    ({"fill_rate_unavailable_reason": "source_unavailable"}, "unavailable"),
    ({"fill_rate_reason": "telemetry_stale"}, "stale"),
    ({"fill_rate_details": {"status": "unknown", "reason": "no_submitted_orders"}}, "no_orders"),
    ({"fill_rate_details": {"status": "known", "numerator": 0, "denominator": 0}}, "no_orders"),
    ({"fill_rate_details": {"status": "unknown", "reason": "missing_submitted_quantity",
                            "numerator": 0, "denominator": 452}}, "unknown"),
    ({"fill_rate_details": None}, "unknown"),
    ({"fill_rate_details": {"status": "known", "numerator": 453, "denominator": 452}}, "unknown"),
    ({"fill_rate_details": {"status": "known", "numerator": 226, "denominator": 452,
                            "unit": "shares", "window": WINDOW}}, "known"),
])
def test_source_availability_does_not_rewrite_historical_quantities_or_pnl(tmp_path, patch, state):
    raw = {**copy.deepcopy(LEDGER), **patch}
    src = witness(tmp_path, raw)
    row = src["rows"][0]
    assert row["fill_rate_state"] == state
    details = raw.get("fill_rate_details") or {}
    assert row["filled_quantity"] == details.get("numerator")
    assert row["requested_quantity"] == details.get("denominator")
    assert row["fill_rate_window"] == details.get("window")
    assert row["pnl"] == -168.0851249999978
    assert row["pnl_currency"] == "TWD"
    assert (row["pnl_period"], row["pnl_period_start_at"], row["pnl_period_end_at"], row["pnl_definition"]) == (
        START, START, END, "fill_cash_ledger_mark_to_market")
    source_stale = bool(raw.get("_valuation_failure") or "staleness" in patch and state == "stale")
    assert bool(src["pnl_groups"]) is not source_stale


@pytest.mark.parametrize("unit,expected", [
    ("absolute_order_quantity", {"zh-TW": "股", "en-US": "shares"}),
    ("SHARES", {"zh-TW": "股", "en-US": "shares"}),
    ("lots", {"zh-TW": "張", "en-US": "lots"}),
    ("contracts", {"zh-TW": "口", "en-US": "contracts"}),
    ({"zh-TW": "股", "en-US": "shares"}, {"zh-TW": "股", "en-US": "shares"}),
])
def test_source_confirmed_quantity_units_are_localized(tmp_path, unit, expected):
    raw = copy.deepcopy(LEDGER)
    raw["fill_rate_details"]["unit"] = unit
    row = witness(tmp_path, raw)["rows"][0]
    assert row["quantity_unit"] == expected
    assert row["filled_quantity"] == 0 and row["requested_quantity"] == 452


def test_absolute_quantity_of_unverified_instrument_uses_neutral_unit():
    assert qa.fill_rate_facts(LEDGER, "AAPL")["quantity_unit"] == {"zh-TW": "單位", "en-US": "units"}
    assert "quantity_unit" not in qa.fill_rate_facts({"fill_rate_details": {"numerator": 0, "denominator": 452}})


@pytest.mark.parametrize("patch,currency,conflict", [
    ({}, "TWD", False),
    ({"pnl_currency": "twd"}, "TWD", False),
    ({"pnl_currency": "USD"}, None, True),
    ({"positions": [{"symbol": "2317.TWSE", "quantity": 45, "currency": "TWD"},
                    {"symbol": "AAPL", "quantity": 1, "currency": "USD"}]}, None, False),
    ({"positions": [{"symbol": "missing", "quantity": 1}], "last_fill": None,
      "_currency_by_symbol": {}}, None, False),
    ({"ledgers": [{"pnl_currency_status": "mixed"}]}, None, False),
])
def test_browser_reuses_api_currency_resolution_without_extra_reads(tmp_path, patch, currency, conflict):
    raw = {**copy.deepcopy(LEDGER), **patch}
    ev, net, cli = run(tmp_path, net=Net(telemetry=raw))
    if conflict:
        assert ev["outcome"] == "unproven" and ev["reason_code"] == "raw_pnl_currency_ledger_mismatch"
        assert not any("--mode" in argv for argv, _ in cli.calls)
    else:
        src = json.loads(cli.calls[-1][1])["sources"]
        assert src["rows"][0]["pnl_currency"] == currency
        assert bool(src["pnl_groups"]) == bool(currency)
    assert sum("/api/v1/telemetry/" in path for _, path in net.calls) == 1


@pytest.mark.parametrize("binding,as_of,definition", [
    ("rb-1", END, "fill_cash_ledger_mark_to_market"),
    ("old-binding", END, None),
    ("rb-1", "2026-11-24T00:00:00Z", None),
])
def test_definition_only_from_matching_known_binding_observation(tmp_path, binding, as_of, definition):
    raw = copy.deepcopy(LEDGER)
    raw.pop("pnl_definition")
    raw["quarter_equity_observations"] = [{"status": "known", "binding_id": binding, "as_of": as_of,
                                           "valuation_method": "fill_cash_ledger_mark_to_market"}]
    src = witness(tmp_path, raw)
    assert src["rows"][0]["pnl_definition"] == definition
    assert bool(src["pnl_groups"]) == bool(definition)


@pytest.mark.parametrize("patch", [
    {"pnl_at": None}, {"pnl_definition": None}, {"pnl_period_start_at": None},
    {"pnl_at": "2026-11-17T00:00:00Z"}, {"pnl_period_start_at": "2026Q4"},
    {"pnl_period_start_at": "2026-11-18T07:00:04"},
])
def test_missing_invalid_or_reversed_scope_has_no_comparable_group(tmp_path, patch):
    src = witness(tmp_path, {**copy.deepcopy(LEDGER), **patch})
    assert src["pnl_groups"] == [] and src["rows"][0]["pnl"] == LEDGER["pnl"]


@pytest.mark.parametrize("field,value,groups", [
    (None, None, 1), ("pnl_at", "2026-11-24T23:34:52Z", 2),
    ("pnl_period_start_at", "2026-11-19T07:00:04Z", 1),
    ("pnl_definition", "net_ledger_pnl", 2), ("stage", "live", 2),
    ("staleness", {"is_stale": True}, 1),
    ("_valuation_failure", {"code": "missing_market_marks"}, 1),
])
def test_exact_scope_groups_and_stage_wide_eligible_denominator(tmp_path, field, value, groups):
    people = [{"persona_id": f"p{i}", "tenant_id": T, "name": f"Operator{i}"} for i in (1, 2, 3)]
    bindings = [{**BINDINGS[0], "persona_id": f"p{i}", "runtime_id": f"rt-{i}",
                 "runtime_binding_id": f"rb-{i}"} for i in (1, 2, 3)]
    raw = {f"rt-{i}": {**copy.deepcopy(LEDGER), "binding_id": f"rb-{i}", "pnl": float(i)} for i in (1, 2, 3)}
    # The third persona has historical PnL but no established comparison scope.
    raw["rt-3"].update(pnl_definition=None)
    if field == "stage":
        bindings[1]["deployment_stage"] = value
    elif field:
        raw["rt-2"][field] = value

    class MultiNet(Net):
        def __call__(self, url, method, headers, body, timeout):
            path = url.split("mvl-cap.tw", 1)[1]
            if path == "/api/v1/personas":
                return 200, {"data": people}
            if path == "/api/v1/runtime-bindings":
                return 200, {"data": bindings}
            if path.startswith("/api/v1/telemetry/"):
                assert method == "GET" and headers["Authorization"] == f"Bearer {TOKEN}"
                return 200, {"data": raw[path.split("/")[-2]]}
            return super().__call__(url, method, headers, body, timeout)

    ev, _, cli = run(tmp_path, net=MultiNet())
    assert ev["outcome"] == "pass", ev
    src = json.loads(cli.calls[-1][1])["sources"]
    assert len(src["pnl_groups"]) == groups
    if field in (None, "pnl_period_start_at"):  # ledger totals share one subtotal across start times
        assert src["pnl_groups"] == [{"stage": "paper", "currency": "TWD", "period": START,
            "period_start_at": START, "period_end_at": END, "as_of": END,
            "pnl_definition": "fill_cash_ledger_mark_to_market", "value": 3,
            "covered_persona_count": 2, "eligible_persona_count": 3,
            "member_runtime_ids": ["rt-1", "rt-2"]}]
    else:
        for group in src["pnl_groups"]:
            assert group["covered_persona_count"] == 1
            assert group["eligible_persona_count"] == (1 if group["stage"] == "live" else 2 if field == "stage" else 3)
            if group["pnl_definition"] == "fill_cash_ledger_mark_to_market":
                expected_member = ["rt-2"] if (
                    (field == "pnl_at" and group["as_of"] == "2026-11-24T23:34:52Z")
                    or (field == "stage" and group["stage"] == "live")
                ) else ["rt-1"]
                assert group["member_runtime_ids"] == expected_member
            else:
                assert field == "pnl_definition" and group["pnl_definition"] == "net_ledger_pnl"
                assert "member_runtime_ids" not in group
        if groups == 1:
            assert src["pnl_groups"][0]["value"] == 1  # stale row cannot enter sum
    assert [row["pnl"] for row in src["rows"]] == [1, 2, 3]


def test_default_classifier_excludes_active_non_trading_binding_before_telemetry_read(tmp_path):
    people = [
        {"persona_id": "p1", "tenant_id": T, "name": "澄川"},
        {"persona_id": "p2", "tenant_id": T, "name": "青禾"},
        {"persona_id": "p3", "tenant_id": T, "name": "衡岳"},
        {"persona_id": "agora-servant", "tenant_id": T, "name": "Agora Servant",
         "metadata": {"persona_class": "agora_servant"}},
        {"persona_id": "p-probe", "tenant_id": T, "name": "Release Probe",
         "metadata": {"is_probe": True}},
        {"persona_id": "px", "tenant_id": "other", "name": "Foreign"},
    ]
    bindings = [
        {**BINDINGS[0], "persona_id": f"p{i}", "runtime_id": f"rt-{i}", "runtime_binding_id": f"rb-{i}"}
        for i in (1, 2, 3)
    ] + [
        {"persona_id": "agora-servant", "runtime_id": "rt-persona-paper-servant",
         "runtime_binding_id": "rb-servant", "status": "active", "deployment_mode": "paper",
         "metadata": {"tenant_id": T, "book_kind": "trader_servant_paper_book", "paper_only": True}},
        {"persona_id": "p-probe", "runtime_id": "rt-probe", "runtime_binding_id": "rb-probe",
         "status": "active", "deployment_stage": "paper", "tenant_id": T, "strategy_id": "s1"},
        {"persona_id": "px", "runtime_id": "rt-foreign", "runtime_binding_id": "rb-foreign",
         "status": "active", "deployment_stage": "paper", "tenant_id": "other", "strategy_id": "s1"},
    ]
    raw = {f"rt-{i}": {**copy.deepcopy(LEDGER), "binding_id": f"rb-{i}", "pnl": float(i)} for i in (1, 2, 3)}

    class RosterNet(Net):
        def __call__(self, url, method, headers, body, timeout):
            path = url.split("mvl-cap.tw", 1)[1]
            if path == "/api/v1/personas":
                self.calls.append((method, url))
                return 200, {"data": people}
            if path == "/api/v1/runtime-bindings":
                self.calls.append((method, url))
                return 200, {"data": bindings}
            if path in ("/api/v1/telemetry/rt-persona-paper-servant/summary", "/api/v1/telemetry/rt-probe/summary"):
                self.calls.append((method, url))
                return 404, {"detail": "telemetry_unavailable"}
            if path.startswith("/api/v1/telemetry/"):
                self.calls.append((method, url))
                assert method == "GET" and headers["Authorization"] == f"Bearer {TOKEN}"
                return 200, {"data": raw[path.split("/")[-2]]}
            return super().__call__(url, method, headers, body, timeout)

    net, cli = RosterNet(), Cli()
    # Use the real default _is_probe classifier (non_trading_identity_source then is_probe_or_test_persona).
    ev = qa.Caller(make(tmp_path), ENV, http=net, cli_runner=cli).run()
    assert ev["outcome"] == "pass", ev
    assert ev["witness"]["persona_count"] == 3
    assert ev["witness"]["runtime_count"] == 3
    assert ev["witness"]["excluded_count"] == 2
    assert not any("rt-persona-paper-servant" in url for _, url in net.calls)
    assert not any("rt-probe" in url for _, url in net.calls)
    assert not any("trading-pulse" in url for _, url in net.calls)
    payload = json.loads(cli.calls[-1][1])
    src = payload["sources"]
    assert [(r["persona_id"], r["runtime_id"], r["binding_id"], r["underlying_symbol"], r["pnl_currency"], r["pnl"])
            for r in src["rows"]] == [
        ("p1", "rt-1", "rb-1", "2317.TWSE", "TWD", 1.0),
        ("p2", "rt-2", "rb-2", "2317.TWSE", "TWD", 2.0),
        ("p3", "rt-3", "rb-3", "2317.TWSE", "TWD", 3.0),
    ]
    assert all(r["fill_rate_state"] == "known" and r["filled_quantity"] == 0 and r["requested_quantity"] == 452
               for r in src["rows"])
    assert src["excluded"] == [
        {"persona_id": "agora-servant", "persona_name": "Agora Servant", "runtime_id": "rt-persona-paper-servant"},
        {"persona_id": "p-probe", "persona_name": "Release Probe", "runtime_id": "rt-probe"},
    ]
    assert src["pnl_groups"] == [{
        "stage": "paper", "currency": "TWD", "period": START, "period_start_at": START,
        "period_end_at": END, "as_of": END, "pnl_definition": "fill_cash_ledger_mark_to_market",
        "value": 6.0, "covered_persona_count": 3, "eligible_persona_count": 3,
        "member_runtime_ids": ["rt-1", "rt-2", "rt-3"],
    }]
    assert payload["history"]["event_id"] == "ev1" and payload["history"]["reason_code"] == "insufficient_cash"
    assert payload["history"]["submitted_to_broker"] is False


@pytest.mark.parametrize("person,excluded", [
    ({"persona_id": "nt-1", "name": "Servant", "metadata": {"persona_class": "agora_servant"}}, True),
    ({"persona_id": "nt-2", "name": "Advisor", "metadata": {"persona_class": "agora_advisor"}}, True),
    ({"persona_id": "nt-3", "name": "Risk Panel", "metadata": {"persona_class": "consult_panel"}}, True),
    ({"persona_id": "nt-4", "name": "Private", "metadata": {"origin": "private_servant"}}, True),
    ({"persona_id": "nt-5", "name": "User Private", "metadata": {"owner_scope": "user_private"}}, True),
    ({"persona_id": "nt-6", "name": "Consult Policy", "consult_policy_id": "consult-panel.non-trading"}, True),
    ({"persona_id": "nt-7", "name": "Agora No Exec",
      "metadata": {"agora_user_id": "u-1", "execution_authority": "none"}}, True),
    ({"persona_id": "pr-1", "name": "Probe", "data_scope": "test"}, True),
    ({"persona_id": "p1", "tenant_id": T, "name": "澄川", "lifecycle_state": "paper_owner"}, False),
])
def test_default_classifier_matches_owner_non_trading_and_probe_rules(person, excluded):
    assert qa._is_probe(person) is excluded


def test_both_release_entrypoints_load_shared_facts_without_pythonpath(tmp_path):
    root = Path(__file__).resolve().parents[1]
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH" and not k.startswith("ACCEPTANCE_")}
    # Browser CI invokes the target checkout script by absolute path; stage CI
    # discovers and executes the probe, potentially from an unrelated cwd.
    caller = subprocess.run([sys.executable, str(root / "scripts/run_dev_trading_pulse_readonly_qa.py"), "--help"],
                            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
    assert caller.returncode == 0, caller.stderr
    classifier = subprocess.run(
        [sys.executable, "-c",
         f"import importlib.util; s = importlib.util.spec_from_file_location('qa', {str(root / 'scripts/run_dev_trading_pulse_readonly_qa.py')!r}); "
         "m = importlib.util.module_from_spec(s); s.loader.exec_module(m); "
         "assert callable(m.capital_return); "
         "assert m._is_probe({'persona_id': 's', 'metadata': {'persona_class': 'agora_servant'}}) is True; "
         "assert m._is_probe({'persona_id': 'p', 'data_scope': 'test'}) is True; "
         "assert m._is_probe({'persona_id': 't', 'name': '澄川'}) is False"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30,
    )
    assert classifier.returncode == 0, classifier.stderr
    stage = subprocess.run([str(root / "acceptance/probes/trading-pulse-operator")],
                           cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
    assert stage.returncode == 77, stage.stderr
    assert json.loads(stage.stdout)["unverifiable"] == "missing_environment"


def test_default_runner_missing_node_returns_127():
    code, _, err = qa.default_cli_runner(["/nonexistent/node"], b"", 5)
    assert code == 127 and "SECRET" not in err


@pytest.mark.parametrize("url", [
    "http://app.dev.mvl-cap.tw",
    "https://evil.example.com",
    "https://other.dev.mvl-cap.tw",
    "https://app.dev.mvl-cap.tw/extra",
    "https://app.dev.mvl-cap.tw:8443",
])
def test_check_origin_rejects_non_canonical_origin(url):
    assert qa._check_origin("DEV_FE_URL", "https://app.dev.mvl-cap.tw", "https://app.dev.mvl-cap.tw") == (
        "https://app.dev.mvl-cap.tw"
    )
    with pytest.raises(qa.Unproven) as exc:
        qa._check_origin("DEV_FE_URL", url, "https://app.dev.mvl-cap.tw")
    assert exc.value.code == "wrong_origin"


def _eval_gh_qa_expr(expr: str, *, frontend_release_ok: bool, final_artifact_verify_ok: bool,
                     prepare_ok: bool) -> bool:
    """Evaluate the exact GitHub Actions boolean terms used by the supplementary QA steps."""
    raw = expr.strip()
    assert raw.startswith("${{") and raw.endswith("}}")
    body = raw[3:-2].strip()
    terms = [t.strip() for t in body.split("&&")]
    mapping = {
        "always()": True,
        "steps.frontend_release.outcome == 'success'": frontend_release_ok,
        "steps.final_artifact_verify.outcome == 'success'": final_artifact_verify_ok,
        "steps.original_qa_prepare.outcome == 'success'": prepare_ok,
    }
    assert all(t in mapping for t in terms), f"unexpected condition term in {expr!r}"
    return all(mapping[t] for t in terms)


def test_workflow_retires_original_paired_qa_and_keeps_trading_pulse_contract():
    import itertools
    import yaml

    wf_path = Path(__file__).resolve().parents[1] / ".github/workflows/nonprod-deploy.yml"
    wf_text = wf_path.read_text(encoding="utf-8")
    wf = yaml.safe_load(wf_text)
    steps = wf["jobs"]["coordinate-dev-release"]["steps"]
    by_id = {s.get("id"): s for s in steps if isinstance(s, dict) and s.get("id")}

    # 1. Retired step and its caller/artifact/variables are gone from nonprod-deploy.yml.
    assert "original_paired_readonly_qa" not in by_id
    for retired in (
        "original_paired_readonly_qa",
        "run_dev_paired_readonly_qa.py",
        "original-paired-readonly-qa.json",
        "DEV_ORIGINAL_QA_BASELINE_PATH",
        "DEV_ORIGINAL_QA_BASELINE_SHA256",
        "DEV_ORIGINAL_QA_EXPECTED_ROLES_JSON",
        "DEV_ORIGINAL_QA_PERSONA_ID",
    ):
        assert retired not in wf_text

    # 2. Shared frontend checkout + credential-free preparation stay intact for Trading Pulse.
    fe_step = by_id["original_qa_frontend"]
    assert fe_step["continue-on-error"] is True
    assert fe_step["with"]["path"] == ".original-qa-frontend"
    assert fe_step["with"]["repository"] == "ajoe734/execute-plans"
    assert fe_step["with"]["ref"] == "${{ needs.deploy-dev.outputs.frontend_sha }}"
    assert fe_step["if"] == (
        "${{ always() && steps.frontend_release.outcome == 'success' "
        "&& steps.final_artifact_verify.outcome == 'success' }}"
    )

    prep = by_id["original_qa_prepare"]
    assert prep["continue-on-error"] is True
    assert "env" not in prep and "secrets." not in yaml.safe_dump(prep)
    assert "npm ci --ignore-scripts" in prep["run"] and "playwright install" in prep["run"]
    assert prep["working-directory"] == ".original-qa-frontend"
    assert prep["if"] == "${{ always() && steps.original_qa_frontend.outcome == 'success' }}"

    # 3. trading_pulse_readonly_qa no longer names the removed step and matches the exact prior truth table.
    pulse = by_id["trading_pulse_readonly_qa"]
    assert pulse["continue-on-error"] is True
    assert "original_paired_readonly_qa" not in pulse["if"]
    assert pulse["if"] == (
        "${{ always() && steps.frontend_release.outcome == 'success' "
        "&& steps.final_artifact_verify.outcome == 'success' "
        "&& steps.original_qa_prepare.outcome == 'success' }}"
    )
    # The exact artifact roundtrip input was removed (it never ran), so the old
    # `!inputs.run_exact_artifact_roundtrip` term was always true.
    assert "run_exact_artifact_roundtrip" not in wf_text
    for fe_ok, verify_ok, prep_ok in itertools.product((False, True), repeat=3):
        prior_removed_step_ran = fe_ok and verify_ok
        prior_pulse_ran = prep_ok and prior_removed_step_ran
        new_pulse_ran = _eval_gh_qa_expr(
            pulse["if"],
            frontend_release_ok=fe_ok,
            final_artifact_verify_ok=verify_ok,
            prepare_ok=prep_ok,
        )
        assert new_pulse_ran is prior_pulse_ran

    # 4. DEV_ORIGINAL_QA_TENANT_ID is still read by Trading Pulse; release outcome gate is untouched.
    assert pulse["env"]["QA_TENANT_ID"] == "${{ vars.DEV_ORIGINAL_QA_TENANT_ID }}"
    assert "--frontend-checkout \"${GITHUB_WORKSPACE}/.original-qa-frontend\"" in pulse["run"]
    outcome_step = next(s for s in steps if s.get("name") == "Enforce accepted or proven compensated outcome")
    assert outcome_step["if"] == "${{ always() }}"
    assert "original_paired_readonly_qa" not in outcome_step["run"]
    assert "trading_pulse_readonly_qa" not in outcome_step["run"]


def test_no_repo_writer_targets_retired_paired_qa_capture_dir():
    root = Path(__file__).resolve().parents[1]
    assert not (root / "scripts/run_dev_paired_readonly_qa.py").exists()
    retired_dir = "pantheon-acceptance-captures/" + "DEV-ORIGINAL-PAIRED-READONLY-QA"
    this_file = Path(__file__).resolve()
    for base_dir in (root / ".github/workflows", root / "scripts"):
        for path in base_dir.rglob("*"):
            if not path.is_file() or path.resolve() == this_file:
                continue
            if path.suffix in {".pyc", ".png", ".jpg", ".gif", ".gz", ".zip"}:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            assert retired_dir not in text, f"unexpected reference to {retired_dir} in {path}"


# Exact Root 47182018543 (artifact 15771443933, FE c3e036c5 / BFF 8090f759) three
# operator PnL values and BFF-rounded return_on_capital fractions over 100,000 TWD.
ROOT_47182018543_ROWS = (
    ("persona-ee7112a829d38b9135ac", "衡岳", "rt-3b65a843", "rb-2b0df30559154a93902c209b0318d95c",
     "s1", "0050.TWSE", 16957.409708749983, 0.1695741, "2026-11-20T00:00:00Z", "2026-12-03T00:00:00Z", 3),
    ("persona-2448c7053e33ea48da47", "青禾", "rt-ad81501b", "rb-eb74118dd3ca4b169496b1c239087512",
     "s2", "2330.TWSE", 2564.0853750000097, 0.02564085, "2026-11-21T00:00:00Z", "2026-12-03T00:00:00Z", 3),
    ("persona-6507750312870d03a241", "澄川", "rt-3252fa75", "rb-a2cb762c5aeb42ebbcf8f2e6894a1bc4",
     "s3", "2317.TWSE", -184.94718750000175, -0.00184947, "2026-11-22T00:00:00Z", "2026-12-03T00:00:00Z", 1),
)


def _capital_raw(
    *,
    runtime_id: str = "rt-1",
    binding_id: str = "rb-1",
    symbol: str = "2317.TWSE",
    pnl: float = 16957.409708749983,
    initial_cash: float = 100000.0,
    start: str = START,
    end: str = END,
    fills: int = 3,
    capital_source: str = "observation",
) -> dict:
    raw: dict = {
        **copy.deepcopy(LEDGER),
        "runtime_id": runtime_id,
        "binding_id": binding_id,
        "pnl_binding_id": binding_id,
        "pnl": pnl,
        "pnl_period_start_at": start,
        "pnl_at": end,
        "pnl_definition": "fill_cash_ledger_mark_to_market",
        "ledger_fill_count": fills,
        "positions": [{"symbol": symbol, "quantity": 100, "currency": "TWD"}],
        "last_fill": {"symbol": symbol, "currency": "TWD"},
        "_currency_by_symbol": {symbol: "TWD"},
        # Bogus precomputed return scalars must never be copied by the independent witness.
        "return_on_capital": 999.0,
        "return": -42.0,
    }
    if capital_source in {"top_level", "both"}:
        raw["initial_cash"] = initial_cash
    if capital_source in {"observation", "both"}:
        raw["quarter_equity_observations"] = [{
            "status": "known",
            "runtime_id": runtime_id,
            "binding_id": binding_id,
            "as_of": end,
            "period_start_at": start,
            "currency": "TWD",
            "valuation_method": "fill_cash_ledger_mark_to_market",
            "initial_cash": initial_cash,
            "equity": initial_cash + pnl,
            "pnl": pnl,
        }]
    return raw


@pytest.mark.parametrize("capital_source", ["observation", "top_level", "both"])
def test_root_47182018543_three_live_capital_return_values_reconcile_with_bff(tmp_path, capital_source):
    from services.control_plane.bff.management_read_models import service as bff

    snap = "2026-12-03T21:02:58Z"
    people = [{"persona_id": pid, "tenant_id": T, "name": name} for pid, name, *_ in ROOT_47182018543_ROWS]
    bindings = [
        {"runtime_id": rid, "runtime_binding_id": bid, "persona_id": pid,
         "deployment_stage": "paper", "tenant_id": T, "strategy_id": sid}
        for pid, _, rid, bid, sid, *_ in ROOT_47182018543_ROWS
    ]
    specs = {
        sid: {"strategy_id": sid, "owner_tenant": T,
              "metadata": {"strategy_spec": {"market_scope": {"symbols": [sym]}}}}
        for _, _, _, _, sid, sym, *_ in ROOT_47182018543_ROWS
    }
    raws = {}
    bff_rows = []
    for pid, name, rid, bid, sid, sym, pnl, _, start, end, fills in ROOT_47182018543_ROWS:
        raw = _capital_raw(
            runtime_id=rid, binding_id=bid, symbol=sym, pnl=pnl,
            initial_cash=100000.0, start=start, end=end, fills=fills,
            capital_source=capital_source,
        )
        raw.update(last_event_at=snap, collected_at=snap)
        raws[rid] = raw
        bff_row = {
            "runtime_id": rid, "runtime_binding_id": bid,
            "persona_id": pid, "persona_name": name,
            "deployment_stage": "paper", "status": "active",
            "telemetry_summary": {"metrics": {
                "pnl": pnl, "drawdown": None, "sharpe_ratio": None,
                "avg_slippage_bps": 0, "total_trades": fills, "fill_rate": None,
            }},
            "latest_outcome": {}, "links": {"persona": f"/management/personas/{pid}"},
        }
        bff._pulse_performance(bff_row, raw, snap)
        bff_rows.append(bff_row)

    ranking_inputs = [{**r, "pnl": r["telemetry_summary"]["metrics"]["pnl"]} for r in bff_rows]
    pnl_block = next(
        b for b in bff._build_management_trading_pulse_ranking_blocks(ranking_inputs, limit=200)
        if b["metric"] == "pnl"
    )
    ranked_by_rid = {item["runtime_id"]: item for item in pnl_block["items"]}

    class ThreeRowNet(Net):
        def __call__(self, url, method, headers, body, timeout):
            path = url.split("mvl-cap.tw", 1)[1]
            if path == "/api/v1/personas":
                self.calls.append((method, url))
                return 200, {"data": people}
            if path == "/api/v1/runtime-bindings":
                self.calls.append((method, url))
                return 200, {"data": bindings}
            if path.startswith("/api/v1/knowledge/strategy-specs/"):
                self.calls.append((method, url))
                return 200, specs[path.rsplit("/", 1)[-1]]
            if path.startswith("/api/v1/telemetry/"):
                self.calls.append((method, url))
                assert method == "GET" and headers["Authorization"] == f"Bearer {TOKEN}"
                return 200, {"data": raws[path.split("/")[-2]]}
            if path.startswith("/bff/management/trade-journeys/j1") and "/timeline" not in path:
                self.calls.append((method, url))
                return 200, {"data": {**JOURNEY, "persona_id": ROOT_47182018543_ROWS[2][0]}}
            return super().__call__(url, method, headers, body, timeout)

    ev, net, cli = run(tmp_path, net=ThreeRowNet())
    assert ev["outcome"] == "pass", ev
    src = json.loads(cli.calls[-1][1])["sources"]
    assert sum("/api/v1/telemetry/" in url for _, url in net.calls) == 3
    assert not any("trading-pulse" in url for _, url in net.calls)
    assert [p["source"] for p in src["provenance"]] == [
        "registry:/api/v1/personas+/api/v1/runtime-bindings",
        "ledger:/api/v1/telemetry/{runtime}/summary",
        "strategy:/api/v1/knowledge/strategy-specs/{strategy_id}",
    ]
    group, = src["pnl_groups"]
    assert group["value"] == pytest.approx(sum(row[6] for row in ROOT_47182018543_ROWS))
    assert (group["period_start_at"], group["as_of"]) == ("2026-11-20T00:00:00Z", "2026-12-03T00:00:00Z")
    assert group["covered_persona_count"] == group["eligible_persona_count"] == 3
    rows_by_rid = {r["runtime_id"]: r for r in src["rows"]}
    for pid, name, rid, bid, _, sym, pnl, expected_rank, start, end, fills in ROOT_47182018543_ROWS:
        row = rows_by_rid[rid]
        assert row["persona_id"] == pid and row["persona_name"] == name
        assert row["binding_id"] == bid and row["underlying_symbol"] == sym
        assert row["pnl"] == pnl
        assert row["pnl_currency"] == "TWD"
        assert row["pnl_period"] == start and row["pnl_period_start_at"] == start and row["pnl_period_end_at"] == end
        assert row["pnl_definition"] == "fill_cash_ledger_mark_to_market"
        assert row["source_status"] == "available"
        assert row["ledger_fill_count"] == fills
        assert row["return_on_capital"] == pytest.approx(pnl / 100000.0, rel=1e-12, abs=1e-12)
        ranked = ranked_by_rid[rid]
        assert ranked["ranking_metric_value"] == expected_rank
        assert ranked["ranking_unit"] == "fraction"
        assert ranked["comparison_scope"] == {
            "stage": "paper", "period": {"basis": "return_on_capital"}, "unit": "fraction",
            "definition": "fill_cash_ledger_mark_to_market", "basis": "return_on_capital", "currency": "TWD",
        }
        assert math.isclose(row["return_on_capital"], ranked["ranking_metric_value"], abs_tol=1e-6)


@pytest.mark.parametrize("capital_source", ["observation", "top_level"])
def test_known_zero_capital_return_is_numeric_zero_distinct_from_missing_capital(tmp_path, capital_source):
    zero_raw = _capital_raw(pnl=0.0, capital_source=capital_source)
    src_zero = witness(tmp_path / "zero", zero_raw)
    row_zero = src_zero["rows"][0]
    assert row_zero["pnl"] == 0.0
    assert row_zero["return_on_capital"] == 0.0
    assert row_zero["return_on_capital"] is not None
    assert isinstance(row_zero["return_on_capital"], float)
    assert len(src_zero["pnl_groups"]) == 1 and src_zero["pnl_groups"][0]["value"] == 0.0

    missing_raw = _capital_raw(pnl=0.0, capital_source="none")
    missing_raw["return_on_capital"] = 0.0
    src_missing = witness(tmp_path / "missing", missing_raw)
    row_missing = src_missing["rows"][0]
    assert row_missing["pnl"] == 0.0
    assert row_missing["return_on_capital"] is None
    assert len(src_missing["pnl_groups"]) == 1 and src_missing["pnl_groups"][0]["value"] == 0.0


@pytest.mark.parametrize("patch", [
    {"staleness": {"is_stale": True}},
    {"staleness": {"status": "stale"}},
    {"staleness": {"age_seconds": 301, "threshold_seconds": 300}},
    {"_valuation_failure": {"code": "marks_unavailable"}},
    {"_valuation_failure": {"code": "marks_unavailable", "at": END}},
    {"_valuation_failure": {"code": "marks_unavailable", "at": "2026-11-23T23:34:51Z"}},
])
def test_stale_or_unreconciled_valuation_failure_nulls_return_while_preserving_cash_pnl(tmp_path, patch):
    raw = {**_capital_raw(capital_source="both"), **patch}
    src = witness(tmp_path, raw)
    row = src["rows"][0]
    assert row["source_status"] == "stale"
    assert row["return_on_capital"] is None
    assert row["pnl"] == 16957.409708749983
    assert row["pnl_currency"] == "TWD"
    assert src["pnl_groups"] == []


def test_after_close_last_valued_sample_keeps_verified_capital_return(tmp_path):
    raw = _capital_raw(
        pnl=16957.409708749983,
        start="2026-11-20T00:00:00Z",
        end="2026-12-03T00:00:00Z",
        capital_source="observation",
    )
    raw["staleness"] = {"is_stale": False, "status": "fresh", "age_seconds": 12, "threshold_seconds": 300}
    raw["_valuation_failure"] = {
        "status": "marks_unavailable", "code": "marks_unavailable",
        "at": "2026-12-03T13:45:13Z", "symbols": ["2317.TWSE"],
    }
    raw["quarter_equity_observations"].append({
        "status": "unknown", "reason": "marks_unavailable",
        "runtime_id": "rt-1", "binding_id": "rb-1", "as_of": "2026-12-03T13:45:13Z",
    })
    src = witness(tmp_path, raw)
    row = src["rows"][0]
    assert row["source_status"] == "available"
    assert row["return_on_capital"] == pytest.approx(16957.409708749983 / 100000.0, rel=1e-12, abs=1e-12)
    assert row["pnl"] == 16957.409708749983
    assert len(src["pnl_groups"]) == 1 and src["pnl_groups"][0]["value"] == 16957.409708749983


@pytest.mark.parametrize("mutation", [
    "missing_capital",
    "zero_capital",
    "negative_capital",
    "bool_capital",
    "nan_capital",
    "conflicting_capital",
    "obs_status_unknown",
    "obs_wrong_binding",
    "obs_wrong_runtime",
    "obs_wrong_as_of",
    "obs_wrong_period_start",
    "obs_wrong_currency",
    "obs_missing_currency",
    "obs_wrong_method",
    "obs_unreconciled_pnl",
    "obs_unreconciled_equity",
    "non_mtm_definition",
    "mixed_currency",
    "missing_raw_runtime_id_with_obs_only",
])
def test_mismatched_or_unverified_ledger_capital_evidence_keeps_return_null_and_cash_intact(tmp_path, mutation):
    raw = _capital_raw(capital_source="observation")
    obs = raw["quarter_equity_observations"][0]
    if mutation == "missing_capital":
        raw.pop("quarter_equity_observations")
    elif mutation == "zero_capital":
        obs["initial_cash"] = 0
    elif mutation == "negative_capital":
        obs["initial_cash"] = -100000.0
    elif mutation == "bool_capital":
        obs["initial_cash"] = True
    elif mutation == "nan_capital":
        obs["initial_cash"] = float("nan")
    elif mutation == "conflicting_capital":
        raw["initial_cash"] = 200000.0
    elif mutation == "obs_status_unknown":
        obs["status"] = "unknown"
    elif mutation == "obs_wrong_binding":
        obs["binding_id"] = "rb-other"
    elif mutation == "obs_wrong_runtime":
        obs["runtime_id"] = "rt-other"
    elif mutation == "obs_wrong_as_of":
        obs["as_of"] = "2026-11-24T00:00:00Z"
    elif mutation == "obs_wrong_period_start":
        obs["period_start_at"] = "2026-11-19T00:00:00Z"
    elif mutation == "obs_wrong_currency":
        obs["currency"] = "USD"
    elif mutation == "obs_missing_currency":
        obs["currency"] = None
    elif mutation == "obs_wrong_method":
        obs["valuation_method"] = "net_ledger_pnl"
    elif mutation == "obs_unreconciled_pnl":
        obs["pnl"] = 1.0
    elif mutation == "obs_unreconciled_equity":
        obs["equity"] = 1.0
    elif mutation == "non_mtm_definition":
        raw["initial_cash"] = 100000.0
        raw["pnl_definition"] = "net_ledger_pnl"
        obs["valuation_method"] = "net_ledger_pnl"
    elif mutation == "mixed_currency":
        raw["positions"].append({"symbol": "AAPL", "quantity": 1, "currency": "USD"})
    elif mutation == "missing_raw_runtime_id_with_obs_only":
        raw.pop("runtime_id")

    ev, net, cli = run(tmp_path, net=Net(telemetry=raw))
    assert ev["outcome"] == "pass", ev
    assert sum("/api/v1/telemetry/" in url for _, url in net.calls) == 1
    src = json.loads(cli.calls[-1][1])["sources"]
    row = src["rows"][0]
    assert row["return_on_capital"] is None
    assert row["pnl"] == 16957.409708749983
    assert row["pnl_period"] == START and row["pnl_period_end_at"] == END
    assert row["pnl_currency"] == (None if mutation in {"mixed_currency", "obs_wrong_currency"} else "TWD")


@pytest.mark.parametrize("patch", [
    {"runtime_id": "rt-other"},
    {"pnl_binding_id": "rb-other"},
])
def test_mismatched_top_level_runtime_or_pnl_binding_is_unproven(tmp_path, patch):
    raw = {**_capital_raw(capital_source="both"), **patch}
    ev, _, cli = run(tmp_path, net=Net(telemetry=raw))
    assert ev["outcome"] == "unproven" and ev["reason_code"] == "telemetry_scope"
    assert not any("--mode" in argv for argv, _ in cli.calls)


def test_root_52054260720_three_ledger_windows_emit_member_runtime_ids_and_preserve_row_periods(tmp_path):
    from services.control_plane.bff.management_read_models import service as bff

    root_rows = (
        ("p1", "澄川", "rt-3252fa75", "rb-1", -588.75, "2026-11-10T07:01:47Z", "2026-12-07T23:35:59Z"),
        ("p2", "青禾", "rt-ad81501b", "rb-2", 1905.276509249985, "2026-11-10T07:01:48Z", "2026-12-07T23:35:59Z"),
        ("p3", "衡岳", "rt-3b65a843", "rb-3", 16661.588125, "2026-11-10T07:01:46Z", "2026-12-17T23:35:23Z"),
    )
    people = [{"persona_id": pid, "tenant_id": T, "name": name} for pid, name, *_ in root_rows] + [
        {"persona_id": "agora-servant", "tenant_id": T, "name": "Agora Servant",
         "metadata": {"persona_class": "agora_servant"}},
    ]
    bindings = [
        {"runtime_id": rid, "runtime_binding_id": bid, "persona_id": pid,
         "deployment_stage": "paper", "tenant_id": T, "strategy_id": "s1"}
        for pid, _, rid, bid, *_ in root_rows
    ] + [
        {"persona_id": "agora-servant", "runtime_id": "rt-servant", "runtime_binding_id": "rb-servant",
         "status": "active", "deployment_mode": "paper",
         "metadata": {"tenant_id": T, "book_kind": "trader_servant_paper_book", "paper_only": True}},
    ]
    raws = {}
    bff_rows = []
    for pid, name, rid, bid, pnl, start, end in root_rows:
        raws[rid] = {
            **copy.deepcopy(LEDGER),
            "runtime_id": rid, "binding_id": bid, "pnl_binding_id": bid, "tenant_id": T,
            "pnl": pnl, "pnl_period_start_at": start, "pnl_at": end,
            "positions": [], "initial_cash": 100000.0,
            "portfolio_value": 100000.0 + pnl, "cash": 100000.0 + pnl,
        }
        bff_rows.append({
            "persona_id": pid, "persona_name": name, "deployment_stage": "paper",
            "portfolio_value": 100000.0 + pnl, "cash": 100000.0 + pnl,
            "telemetry_summary": {"metrics": {"pnl": pnl}},
            "performance_context": {
                "source_status": "available", "metric_reasons": {},
                "pnl_currency": "TWD", "pnl_period_start_at": start,
                "pnl_at": end, "pnl_definition": "fill_cash_ledger_mark_to_market",
            },
        })

    class Root52054260720Net(Net):
        def __call__(self, url, method, headers, body, timeout):
            path = url.split("mvl-cap.tw", 1)[1]
            if path == "/api/v1/personas":
                self.calls.append((method, url))
                return 200, {"data": people}
            if path == "/api/v1/runtime-bindings":
                self.calls.append((method, url))
                return 200, {"data": bindings}
            if path.startswith("/api/v1/telemetry/"):
                self.calls.append((method, url))
                return 200, {"data": raws[path.split("/")[-2]]}
            return super().__call__(url, method, headers, body, timeout)

    net, cli = Root52054260720Net(), Cli()
    ev = qa.Caller(make(tmp_path), ENV, http=net, cli_runner=cli).run()
    assert ev["outcome"] == "pass", ev
    assert sum("/api/v1/telemetry/" in url for _, url in net.calls) == 3
    assert not any("rt-servant" in url for _, url in net.calls)
    assert not any("trading-pulse" in url for _, url in net.calls)
    assert sorted(p.name for p in (tmp_path / "ev").iterdir()) == [
        "trading-pulse-shot0.png", "trading-pulse-summary.json",
    ]

    src = json.loads(cli.calls[-1][1])["sources"]
    group, = src["pnl_groups"]
    assert group["stage"] == "paper"
    assert group["currency"] == "TWD"
    assert group["pnl_definition"] == "fill_cash_ledger_mark_to_market"
    assert group["period"] == group["period_start_at"] == "2026-11-10T07:01:46Z"
    assert group["period_end_at"] == group["as_of"] == "2026-12-17T23:35:23Z"
    assert group["value"] == pytest.approx(17978.114634249985, rel=0, abs=1e-12)
    assert group["covered_persona_count"] == 3
    assert group["eligible_persona_count"] == 3
    assert group["member_runtime_ids"] == ["rt-3252fa75", "rt-3b65a843", "rt-ad81501b"]

    rows_by_rid = {r["runtime_id"]: r for r in src["rows"]}
    for _, _, rid, _, pnl, start, end in root_rows:
        row = rows_by_rid[rid]
        assert row["pnl"] == pnl
        assert row["pnl_period"] == row["pnl_period_start_at"] == start
        assert row["pnl_period_end_at"] == end

    bff_group, = bff._pulse_pnl_groups(bff_rows)
    assert "member_runtime_ids" not in bff_group
    for field in ("stage", "currency", "period_start_at", "period_end_at", "as_of",
                  "pnl_definition", "covered_persona_count", "eligible_persona_count"):
        assert group[field] == bff_group[field]
    assert group["value"] == pytest.approx(bff_group["value"], rel=0, abs=1e-12)


def test_browser_witness_member_runtime_ids_includes_eligible_missing_pnl_member_and_respects_open_days(tmp_path):
    def _run_fleet(subdir, specs):
        people = [{"persona_id": pid, "tenant_id": T, "name": f"Operator{pid}"} for pid, *_ in specs]
        bindings = [
            {"runtime_id": rid, "runtime_binding_id": f"rb-{rid}", "persona_id": pid,
             "deployment_stage": stage, "tenant_id": T, "strategy_id": "s1"}
            for pid, rid, stage, *_ in specs
        ]
        raws = {rid: raw for _, rid, _, raw in specs}

        class FleetNet(Net):
            def __call__(self, url, method, headers, body, timeout):
                path = url.split("mvl-cap.tw", 1)[1]
                if path == "/api/v1/personas":
                    self.calls.append((method, url))
                    return 200, {"data": people}
                if path == "/api/v1/runtime-bindings":
                    self.calls.append((method, url))
                    return 200, {"data": bindings}
                if path.startswith("/api/v1/telemetry/"):
                    self.calls.append((method, url))
                    return 200, {"data": raws[path.split("/")[-2]]}
                return super().__call__(url, method, headers, body, timeout)

        net, cli = FleetNet(), Cli()
        ev = qa.Caller(make(tmp_path / subdir), ENV, http=net, cli_runner=cli).run()
        assert ev["outcome"] == "pass", ev
        assert sum("/api/v1/telemetry/" in url for _, url in net.calls) == len(specs)
        return json.loads(cli.calls[-1][1])["sources"]

    def _raw(rid, pnl, start, end, *, cash, definition="fill_cash_ledger_mark_to_market"):
        nav = 100000.0 + (pnl or 0.0)
        return {
            **copy.deepcopy(LEDGER),
            "runtime_id": rid, "binding_id": f"rb-{rid}", "pnl_binding_id": f"rb-{rid}",
            "pnl": pnl, "pnl_period_start_at": start, "pnl_at": end,
            "pnl_definition": definition, "positions": [],
            "initial_cash": 100000.0, "portfolio_value": nav, "cash": cash,
        }

    # (a) Flat cohort includes eligible member with missing PnL without inflating covered count.
    src_missing = _run_fleet("missing", [
        ("p1", "rt-1", "paper", _raw("rt-1", 10.0, "2026-11-10T07:01:47Z", "2026-12-07T23:35:59Z", cash=100010.0)),
        ("p2", "rt-2", "paper", _raw("rt-2", 20.0, "2026-11-10T07:01:48Z", "2026-12-17T23:35:23Z", cash=100020.0)),
        ("p3", "rt-3", "paper", _raw("rt-3", None, "2026-11-09T00:00:00Z", "2026-12-10T00:00:00Z", cash=100000.0)),
    ])
    group, = src_missing["pnl_groups"]
    assert group["member_runtime_ids"] == ["rt-1", "rt-2", "rt-3"]
    assert group["period_start_at"] == "2026-11-09T00:00:00Z"
    assert group["period_end_at"] == "2026-12-17T23:35:23Z"
    assert group["value"] == pytest.approx(30.0)
    assert group["covered_persona_count"] == 2
    assert group["eligible_persona_count"] == 3

    # (b) Open books split by Taipei mark day, flat book joins latest open day, non-ledger omits field.
    src_open = _run_fleet("open", [
        ("p1", "rt-1", "paper", _raw("rt-1", 1.0, START, "2026-12-23T17:00:00Z", cash=50000.0)),
        ("p2", "rt-2", "paper", _raw("rt-2", 2.0, START, "2026-12-24T05:30:00Z", cash=50000.0)),
        ("p3", "rt-3", "paper", _raw("rt-3", 4.0, START, "2026-12-23T05:30:00Z", cash=50000.0)),
        ("p4", "rt-4", "paper", _raw("rt-4", 8.0, START, "2026-12-01T05:30:00Z", cash=100008.0)),
        ("p5", "rt-5", "paper", _raw("rt-5", 16.0, START, "2026-12-24T05:30:00Z", cash=100016.0,
                                     definition="net_ledger_pnl")),
    ])
    by_value = {g["value"]: g for g in src_open["pnl_groups"]}
    assert by_value[11.0]["member_runtime_ids"] == ["rt-1", "rt-2", "rt-4"]
    assert by_value[4.0]["member_runtime_ids"] == ["rt-3"]
    assert "member_runtime_ids" not in by_value[16.0]


from acceptance.test_trading_pulse_operator import (  # noqa: E402
    PAUSED_SOURCE_MUTATIONS, TWO_MEMBER_SUBTOTAL, _PAUSED_ROOT_ROWS, mutate_paused_source, paused_three_row_world,
    publish_qinghe_scalar, _CASH_REPORT_TIMES, time_qinghe_report,
    _VALUATION_BOUND_TIMES, bound_qinghe_valuation,
    _ATTRIBUTION_TIMES, attribute_qinghe_report, _ATTRIBUTION_FRESH, _ATTRIBUTION_BLOCKS,
)

# --- TRADING-PULSE-WITNESS-PAUSED-PAPER-PNL-20261230 -------------------------
def _run_paused_browser_witness(tmp_path, people, bindings, raws, *, refused=None):
    class PausedDevNet(Net):
        def __call__(self, url, method, headers, body, timeout):
            path = url.split("mvl-cap.tw", 1)[1]
            if path == "/bff/me":
                self.calls.append((method, url))
                return 200, {"data": {"tenant_id": "tenant-dev"}}
            if path == "/api/v1/personas":
                self.calls.append((method, url))
                return 200, {"data": people}
            if path == "/api/v1/runtime-bindings":
                self.calls.append((method, url))
                return 200, {"data": bindings}
            if path.startswith("/api/v1/knowledge/strategy-specs/"):
                self.calls.append((method, url))
                return 200, {**SPEC, "owner_tenant": "tenant-dev"}
            if path.startswith("/api/v1/telemetry/"):
                self.calls.append((method, url))
                assert method == "GET" and headers["Authorization"] == f"Bearer {TOKEN}"
                return 200, {"data": raws[path.split("/")[-2]]}
            if path.startswith("/bff/management/trade-journeys/j1") and "/timeline" not in path:
                self.calls.append((method, url))
                return 200, {"data": {**JOURNEY, "persona_id": people[0]["id"]}}
            return super().__call__(url, method, headers, body, timeout)

    net, cli = PausedDevNet(), Cli()
    ev = qa.Caller(make(tmp_path, tenant_id="tenant-dev"), ENV, http=net, cli_runner=cli).run()
    if refused:
        assert (ev["outcome"], ev["reason_code"]) == ("unproven", refused), ev
        return ev, net, None
    assert ev["outcome"] == "pass", ev
    assert not any("trading-pulse" in url for _, url in net.calls)
    return ev, net, json.loads(cli.calls[-1][1])["sources"]


def test_browser_witness_reproduces_two_row_mismatch_when_bindings_not_paused(tmp_path):
    from acceptance.test_trading_pulse_operator import paused_three_row_world, _PAUSED_ROOT_ROWS

    people, bindings, raws = paused_three_row_world(status="active")
    for b in bindings:
        b["strategy_id"] = "s1"
        b["metadata"].pop("session_admission")
    _, net, src = _run_paused_browser_witness(tmp_path, people, bindings, raws)
    assert sum("/api/v1/telemetry/" in url for _, url in net.calls) == 3
    by_rid = {r["runtime_id"]: r for r in src["rows"]}
    for idx in (1, 2):
        row = by_rid[_PAUSED_ROOT_ROWS[idx][2]]
        assert row["pnl"] is None and row["pnl_period_end_at"] is None
        assert row["source_status"] == "stale" and row["fill_rate_state"] == "stale"
    assert src["pnl_groups"] == []


def test_browser_witness_root_52685981233_reconciles_paused_paper_pnl_and_carried_stale_group(tmp_path):
    from acceptance.test_trading_pulse_operator import (
        paused_three_row_world, _PAUSED_ROOT_ROWS, _build_bff_pulse_world,
    )

    people, bindings, raws = paused_three_row_world()
    for b in bindings:
        b["strategy_id"] = "s1"
    originals = copy.deepcopy(raws)
    _, net, src = _run_paused_browser_witness(tmp_path, people, bindings, raws)
    assert sum("/api/v1/telemetry/" in url for _, url in net.calls) == 3
    ledger_digest = next(p["sha256"] for p in src["provenance"] if p["source"].startswith("ledger:"))
    assert ledger_digest == qa._digest(originals)
    assert raws == originals

    by_rid = {r["runtime_id"]: r for r in src["rows"]}
    for _, name, rid, bid, _, _, pnl, _, _, start, end, _, _, fills, _ in _PAUSED_ROOT_ROWS:
        row = by_rid[rid]
        assert row["persona_name"] == name and row["binding_id"] == bid
        assert row["pnl"] == round(pnl, 6)
        assert row["ledger_fill_count"] == fills
        assert row["pnl_currency"] == "TWD"
        assert row["pnl_period"] == row["pnl_period_start_at"] == start
        assert row["pnl_period_end_at"] == end
        assert row["pnl_definition"] == "fill_cash_ledger_mark_to_market"
        assert row["source_status"] == "stale"
        assert row["fill_rate_state"] == "stale"
        assert row["return_on_capital"] is None

    group, = src["pnl_groups"]
    assert group["source_status"] == "stale"
    assert group["stale_runtime_count"] == 3
    assert group["covered_persona_count"] == group["eligible_persona_count"] == 3
    assert group["member_runtime_ids"] == ["rt-3252fa75", "rt-3b65a843", "rt-ad81501b"]
    assert group["value"] == pytest.approx(sum(r[6] for r in _PAUSED_ROOT_ROWS), abs=1e-6)

    bff_world = _build_bff_pulse_world(people, bindings, originals)
    bff_group, = bff_world["pulse"]["summary"]["pnl_groups"]
    assert "member_runtime_ids" not in bff_group
    for key in ("stage", "currency", "period_start_at", "period_end_at", "as_of",
                "pnl_definition", "covered_persona_count", "eligible_persona_count",
                "source_status", "stale_runtime_count"):
        assert group[key] == bff_group[key]
    assert group["value"] == pytest.approx(bff_group["value"], abs=1e-6)


def test_browser_witness_degraded_peer_beside_carried_books_stays_stale_and_unsummed(tmp_path):
    from acceptance.test_trading_pulse_operator import paused_three_row_world, _PAUSED_ROOT_ROWS

    people, bindings, raws = paused_three_row_world()
    for b in bindings:
        b["strategy_id"] = "s1"
    rid0 = _PAUSED_ROOT_ROWS[0][2]
    bindings[0]["status"] = "active"
    bindings[0]["metadata"].pop("session_admission")
    raws[rid0].pop("staleness")
    raws[rid0]["health_summary"] = {"telemetry": "degraded"}
    _, _, src = _run_paused_browser_witness(tmp_path, people, bindings, raws)
    by_rid = {r["runtime_id"]: r for r in src["rows"]}
    assert by_rid[rid0]["source_status"] == "stale"
    assert by_rid[rid0]["return_on_capital"] is None
    assert by_rid[rid0]["fill_rate_state"] == "stale"
    group, = src["pnl_groups"]
    assert (group["source_status"], group["stale_runtime_count"],
            group["covered_persona_count"], group["eligible_persona_count"]) == ("stale", 2, 2, 3)
    assert group["member_runtime_ids"] == ["rt-3252fa75", "rt-ad81501b"]


@pytest.mark.parametrize("bad_case", [
    "live", "operator_paused", "resumed", "open_book", "unproven_book", "valuation_failure",
])
def test_browser_witness_paused_paper_negative_cases_stay_unreconciled_and_ungrouped(tmp_path, bad_case):
    from acceptance.test_trading_pulse_operator import (
        paused_flat_paper_binding, paused_flat_paper_raw, _PAUSED_ROOT_ROWS, _PAUSED_SNAP,
    )

    pid, name, rid, bid, pred, sym, pnl, realized, costs, start, end, fill_at, book_at, fills, _ = _PAUSED_ROOT_ROWS[1]
    people = [{"id": pid, "name": name, "tenant_id": "tenant-dev"}]
    binding = paused_flat_paper_binding(pid, rid, bid)
    binding["strategy_id"] = "s1"
    raw = paused_flat_paper_raw(rid, bid, pred, sym, pnl, realized, costs, start, end, fill_at, book_at, fills)
    if bad_case == "live":
        binding["deployment_stage"] = binding["deployment_mode"] = "live"
    elif bad_case == "operator_paused":
        binding["metadata"]["session_admission"]["reason_code"] = "operator_paused"
    elif bad_case == "resumed":
        binding["metadata"]["session_admission"]["resumed_at"] = _PAUSED_SNAP
    elif bad_case == "open_book":
        raw["position_count"] = 1
        raw["ledger_book"]["account_facts"]["positions"] = [{"symbol": sym, "quantity": 10}]
    elif bad_case == "unproven_book":
        raw["ledger_book"]["refusal"] = {"code": "book_unsaved"}
    elif bad_case == "valuation_failure":
        raw["_valuation_failure"] = {"code": "marks_unavailable", "at": "2026-12-08T00:00:00Z"}
    _, _, src = _run_paused_browser_witness(tmp_path, people, [binding], {rid: raw})
    row = src["rows"][0]
    assert row["pnl"] is None and row["source_status"] == "stale" and row["return_on_capital"] is None
    assert src["pnl_groups"] == []


def test_browser_witness_paused_flat_paper_known_zero(tmp_path):
    from acceptance.test_trading_pulse_operator import (
        paused_flat_paper_binding, paused_flat_paper_raw, _PAUSED_ROOT_ROWS,
    )

    pid, name, rid, bid, pred, sym, _, _, _, start, end, fill_at, book_at, fills, _ = _PAUSED_ROOT_ROWS[1]
    people = [{"id": pid, "name": name, "tenant_id": "tenant-dev"}]
    binding = paused_flat_paper_binding(pid, rid, bid)
    binding["strategy_id"] = "s1"
    raw = paused_flat_paper_raw(rid, bid, pred, sym, 0.0, 0.0, 0.0, start, end, fill_at, book_at, fills)
    _, _, src = _run_paused_browser_witness(tmp_path, people, [binding], {rid: raw})
    row = src["rows"][0]
    assert row["pnl"] == 0.0 and isinstance(row["pnl"], float)
    assert row["source_status"] == "stale" and row["return_on_capital"] is None
    group, = src["pnl_groups"]
    assert (group["value"], group["source_status"], group["stale_runtime_count"]) == (0.0, "stale", 1)


def test_browser_witness_rejects_conflicting_raw_runtime_binding_id(tmp_path):
    from acceptance.test_trading_pulse_operator import paused_three_row_world, _PAUSED_ROOT_ROWS

    people, bindings, raws = paused_three_row_world()
    for b in bindings:
        b["strategy_id"] = "s1"
    raws[_PAUSED_ROOT_ROWS[1][2]]["runtime_binding_id"] = "another-binding"

    class PausedDevNet(Net):
        def __call__(self, url, method, headers, body, timeout):
            path = url.split("mvl-cap.tw", 1)[1]
            if path == "/bff/me":
                return 200, {"data": {"tenant_id": "tenant-dev"}}
            if path == "/api/v1/personas":
                return 200, {"data": people}
            if path == "/api/v1/runtime-bindings":
                return 200, {"data": bindings}
            if path.startswith("/api/v1/knowledge/strategy-specs/"):
                return 200, {**SPEC, "owner_tenant": "tenant-dev"}
            if path.startswith("/api/v1/telemetry/"):
                return 200, {"data": raws[path.split("/")[-2]]}
            if path.startswith("/bff/management/trade-journeys/j1") and "/timeline" not in path:
                return 200, {"data": {**JOURNEY, "persona_id": people[0]["id"]}}
            return super().__call__(url, method, headers, body, timeout)

    net, cli = PausedDevNet(), Cli()
    ev = qa.Caller(make(tmp_path, tenant_id="tenant-dev"), ENV, http=net, cli_runner=cli).run()
    assert ev["outcome"] == "unproven" and ev["reason_code"] == "telemetry_scope"
    assert not any("--mode" in argv for argv, _ in cli.calls)


@pytest.mark.parametrize("scalar", [False, True])
@pytest.mark.parametrize("mutation", sorted(PAUSED_SOURCE_MUTATIONS))
def test_browser_witness_recomputes_two_member_cohort_on_mutated_source(tmp_path, mutation, scalar):
    people, bindings, raws = paused_three_row_world()
    if scalar:
        publish_qinghe_scalar(raws)
    for b in bindings:
        b["strategy_id"] = "s1"
    mutate_paused_source(mutation, bindings, raws)

    _, _, src = _run_paused_browser_witness(tmp_path, people, bindings, raws)
    q_row = {r["runtime_id"]: r for r in src["rows"]}[_PAUSED_ROOT_ROWS[1][2]]
    assert q_row["return_on_capital"] is None
    if not scalar:
        assert q_row["pnl"] is None

    group, = src["pnl_groups"]
    assert group["source_status"] == "stale"
    assert group["stale_runtime_count"] == group["covered_persona_count"] == 2
    assert group["eligible_persona_count"] == sum(r["stage"] == "paper" for r in src["rows"])
    assert group["member_runtime_ids"] == ["rt-3252fa75", "rt-3b65a843"]
    assert group["value"] == pytest.approx(TWO_MEMBER_SUBTOTAL, abs=1e-6)


@pytest.mark.parametrize("environment_only", [False, True])
def test_browser_witness_keeps_summary_after_binding_start(tmp_path, environment_only):
    people, bindings, raws = paused_three_row_world()
    for b in bindings:
        b["strategy_id"] = "s1"
        b["activated_at"] = "2026-12-30T06:00:00Z"
    if environment_only:
        for raw in raws.values():
            raw["environment"] = raw.pop("deployment_stage")

    _, _, src = _run_paused_browser_witness(tmp_path, people, bindings, raws)
    group, = src["pnl_groups"]
    assert group["covered_persona_count"] == group["stale_runtime_count"] == 3
    assert group["value"] == pytest.approx(17978.110563, abs=1e-6)


@pytest.mark.parametrize("scalar", [False, True])
@pytest.mark.parametrize("case", ["structured", "flat_end", "timestamp_label",
                                  "naive_same_day_label", "trailing_space_label"])
def test_browser_witness_rejects_book_under_a_contradicting_period_claim(tmp_path, case, scalar):
    from acceptance import test_trading_pulse_operator as formal

    people, bindings, raws = paused_three_row_world()
    if scalar:
        publish_qinghe_scalar(raws)
    for b in bindings:
        b["strategy_id"] = "s1"
    formal._qinghe(bindings, raws)[1].update(formal.CONTRADICTING_PERIODS[case])

    _, _, src = _run_paused_browser_witness(tmp_path, people, bindings, raws)
    group, = src["pnl_groups"]
    assert group["covered_persona_count"] == 2
    assert group["value"] == pytest.approx(TWO_MEMBER_SUBTOTAL, abs=1e-6)


@pytest.mark.parametrize("case", ["structured", "text_label", "label_field", "padded_start_label"])
def test_browser_witness_keeps_book_with_an_agreeing_period_or_display_label(tmp_path, case):
    from acceptance import test_trading_pulse_operator as formal

    people, bindings, raws = paused_three_row_world()
    publish_qinghe_scalar(raws)
    for b in bindings:
        b["strategy_id"] = "s1"
    _, raw, obs = formal._qinghe(bindings, raws)
    raw.update(formal.agreeing_period(case, obs))

    _, _, src = _run_paused_browser_witness(tmp_path, people, bindings, raws)
    group, = src["pnl_groups"]
    assert group["covered_persona_count"] == 3
    assert group["value"] == pytest.approx(17978.110563, abs=1e-6)


@pytest.mark.parametrize("missing", ["pnl_period_start_at", "pnl_at"])
def test_browser_witness_completes_a_scalar_stale_row_from_its_proven_book(tmp_path, missing):
    from acceptance import test_trading_pulse_operator as formal

    people, bindings, raws = paused_three_row_world()
    publish_qinghe_scalar(raws)
    for b in bindings:
        b["strategy_id"] = "s1"
    _, raw, obs = formal._qinghe(bindings, raws)
    del raw[missing]
    original = json.loads(json.dumps(raw))
    originals = json.loads(json.dumps(raws))

    _, _, src = _run_paused_browser_witness(tmp_path, people, bindings, raws)
    row = {r["runtime_id"]: r for r in src["rows"]}[raw["runtime_id"]]
    assert (row["pnl_period_start_at"], row["pnl_period_end_at"], row["source_status"]) == (
        obs["period_start_at"], obs["as_of"], "stale")
    assert row["pnl"] == original["pnl"] and row["return_on_capital"] is None
    assert raw == original
    ledger_digest = next(p["sha256"] for p in src["provenance"] if p["source"].startswith("ledger:"))
    assert ledger_digest == qa._digest(originals)


@pytest.mark.parametrize("evidence", ["earlier_sample", "held_mark", "quote_ref"])
def test_browser_witness_takes_currency_from_authorized_evidence(tmp_path, evidence):
    from acceptance import test_trading_pulse_operator as formal

    people, bindings, raws = paused_three_row_world()
    for b in bindings:
        b["strategy_id"] = "s1"
    _, raw, obs = formal._qinghe(bindings, raws)
    if evidence == "earlier_sample":
        formal._currency_only_from_earlier_sample(raw, obs)
    else:
        formal._currency_only_from(raw, **({"mark": {}} if evidence == "held_mark" else {"ref": {}}))
    _, _, src = _run_paused_browser_witness(tmp_path, people, bindings, raws)
    group, = src["pnl_groups"]
    assert group["covered_persona_count"] == 3
    assert group["value"] == pytest.approx(17978.110563, abs=1e-6)


@pytest.mark.parametrize("case", ["future_cash_time", "invalid_cash_time", "degraded_refusal"])
def test_browser_witness_excludes_unproven_cash_time_and_degraded_book(tmp_path, case):
    people, bindings, raws = paused_three_row_world()
    for b in bindings:
        b["strategy_id"] = "s1"
    raw = raws[_PAUSED_ROOT_ROWS[1][2]]
    if case == "degraded_refusal":
        raw.pop("staleness")
        raw["ledger_book"]["refusal"] = {"code": "book_unsaved"}
    else:
        raw["ledger_cash_as_of"] = "2099-01-01T00:00:00Z" if case == "future_cash_time" else "invalid"

    _, _, src = _run_paused_browser_witness(tmp_path, people, bindings, raws)
    group, = src["pnl_groups"]
    assert group["covered_persona_count"] == 2
    assert group["value"] == pytest.approx(TWO_MEMBER_SUBTOTAL, abs=1e-6)


@pytest.mark.parametrize("kind", ["repeated_binding", "repeated_runtime", "repeated_binding_id",
                                  "conflicting_binding_claims", "repeated_persona",
                                  "unrelated_capital_binding_claim"])
def test_browser_witness_refuses_ambiguous_registry_identity_before_telemetry(tmp_path, kind):
    from acceptance.test_trading_pulse_operator import ambiguate_registry, paused_three_row_world

    people, bindings, raws = paused_three_row_world()
    for b in bindings:
        b["strategy_id"] = "s1"
    ambiguate_registry(kind, people, bindings)
    _, net, _ = _run_paused_browser_witness(tmp_path, people, bindings, raws, refused="identity_ambiguous")
    assert not any("/api/v1/telemetry/" in url for _, url in net.calls)


@pytest.mark.parametrize("mutation", [
    "start_after_last_fill", "counted_total_above_book", "executed_below_book", "invalid_total_costs",
])
def test_browser_witness_excludes_contradictory_paused_book(tmp_path, mutation):
    from acceptance.test_trading_pulse_operator import (
        contradict_qinghe_book, paused_three_row_world, _PAUSED_ROOT_ROWS,
    )

    people, bindings, raws = paused_three_row_world()
    for b in bindings:
        b["strategy_id"] = "s1"
    contradict_qinghe_book(mutation, raws)
    _, _, src = _run_paused_browser_witness(tmp_path, people, bindings, raws)
    qinghe = next(r for r in src["rows"] if r["runtime_id"] == _PAUSED_ROOT_ROWS[1][2])
    assert qinghe["pnl"] is None and qinghe["source_status"] == "stale"
    group, = src["pnl_groups"]
    assert group["member_runtime_ids"] == ["rt-3252fa75", "rt-3b65a843"]
    assert group["value"] == pytest.approx(16072.833438, abs=1e-6)


@pytest.mark.parametrize("field", ["binding_id", "pnl_binding_id"])
def test_browser_witness_refuses_padded_binding_claim(tmp_path, field):
    people, bindings, raws = paused_three_row_world()
    for b in bindings:
        b["strategy_id"] = "s1"
    raws[_PAUSED_ROOT_ROWS[1][2]][field] = _PAUSED_ROOT_ROWS[1][3] + " "
    _run_paused_browser_witness(tmp_path, people, bindings, raws, refused="telemetry_scope")


@pytest.mark.parametrize("contradiction", ["book_before_period", "zero_fills_with_last_fill", "zero_fills_with_pnl"])
def test_browser_witness_drops_self_contradictory_book_from_subtotal(tmp_path, contradiction):
    from acceptance import test_trading_pulse_operator as formal

    people, bindings, raws = paused_three_row_world()
    for b in bindings:
        b["strategy_id"] = "s1"
    getattr(formal, contradiction)(raws)
    _, _, src = _run_paused_browser_witness(tmp_path, people, bindings, raws)
    group, = src["pnl_groups"]
    assert group["member_runtime_ids"] == ["rt-3252fa75", "rt-3b65a843"]
    assert group["value"] == pytest.approx(TWO_MEMBER_SUBTOTAL, abs=1e-6)


@pytest.mark.parametrize("field", ["capital_pool_id", "paper_account_id"])
def test_browser_witness_excludes_padded_account_claim(tmp_path, field):
    people, bindings, raws = paused_three_row_world()
    for b in bindings:
        b["strategy_id"] = "s1"
    raw = raws[_PAUSED_ROOT_ROWS[1][2]]
    if field == "paper_account_id":
        raw[field] = raw["capital_pool_id"]
    raw["ledger_book"]["paper_account"][field] = raw[field] + " "
    _, _, src = _run_paused_browser_witness(tmp_path, people, bindings, raws)
    qinghe = next(r for r in src["rows"] if r["runtime_id"] == _PAUSED_ROOT_ROWS[1][2])
    assert qinghe["pnl"] is None and qinghe["source_status"] == "stale"
    group, = src["pnl_groups"]
    assert group["value"] == pytest.approx(16072.833438, abs=1e-6)


@pytest.mark.parametrize("scalar", [False, True])
@pytest.mark.parametrize("case", ["currencies", "cash_and_capital", "future_last_event"])
def test_browser_witness_keeps_book_with_agreeing_layer_claims(tmp_path, case, scalar):
    from acceptance import test_trading_pulse_operator as formal

    people, bindings, raws = paused_three_row_world()
    if scalar:
        publish_qinghe_scalar(raws)
    for b in bindings:
        b["strategy_id"] = "s1"
    _, raw, obs = formal._qinghe(bindings, raws)
    formal.AGREEING_LAYER_CLAIMS[case](raw, obs)
    _, _, src = _run_paused_browser_witness(tmp_path, people, bindings, raws)
    group, = src["pnl_groups"]
    assert group["covered_persona_count"] == group["stale_runtime_count"] == 3


@pytest.mark.parametrize("scalar", [False, True])
@pytest.mark.parametrize("shape", ["absent", "null"])
@pytest.mark.parametrize("counts,members", [({}, 3), ({"total_trades": 9}, 2), ({"total_trades": 0}, 2),
                                             ({"metrics": {"total_trades": 9}}, 2)])
def test_browser_witness_reads_total_trades_without_a_ledger_fill_count(tmp_path, shape, scalar, counts, members):
    from acceptance.test_trading_pulse_operator import (
        paused_three_row_world, publish_qinghe_scalar, omit_ledger_fill_count, _PAUSED_ROOT_ROWS,
    )

    people, bindings, raws = paused_three_row_world()
    for b in bindings:
        b["strategy_id"] = "s1"
    if scalar:
        publish_qinghe_scalar(raws)
    omit_ledger_fill_count(raws, shape, **counts)
    _, _, src = _run_paused_browser_witness(tmp_path, people, bindings, raws)
    row = next(r for r in src["rows"] if r["runtime_id"] == _PAUSED_ROOT_ROWS[1][2])
    assert row["ledger_fill_count"] == counts.get("total_trades", 8)
    group, = src["pnl_groups"]
    assert group["covered_persona_count"] == members


@pytest.mark.parametrize("scalar", [False, True])
@pytest.mark.parametrize("collected,last_event,cash,members", _CASH_REPORT_TIMES)
def test_browser_witness_bounds_cash_time_by_the_report_carrying_it(
        tmp_path, collected, last_event, cash, members, scalar):
    people, bindings, raws = paused_three_row_world()
    if scalar:
        publish_qinghe_scalar(raws)
    for b in bindings:
        b["strategy_id"] = "s1"
    time_qinghe_report(raws, collected, last_event, cash)

    _, _, src = _run_paused_browser_witness(tmp_path, people, bindings, raws)
    group, = src["pnl_groups"]
    assert group["covered_persona_count"] == members
    if members == 2:
        assert group["member_runtime_ids"] == ["rt-3252fa75", "rt-3b65a843"]
        assert group["value"] == pytest.approx(TWO_MEMBER_SUBTOTAL, abs=1e-6)
    else:
        assert group["value"] == pytest.approx(17978.110563, abs=1e-6)


@pytest.mark.parametrize("scalar", [False, True])
@pytest.mark.parametrize("collected,last_event,latest,as_of,members", _VALUATION_BOUND_TIMES)
def test_browser_witness_bounds_valuation_time_by_the_report_carrying_it(
        tmp_path, collected, last_event, latest, as_of, members, scalar):
    people, bindings, raws = paused_three_row_world()
    bound_qinghe_valuation(raws, collected, last_event, latest, as_of, scalar)
    for b in bindings:
        b["strategy_id"] = "s1"

    _, _, src = _run_paused_browser_witness(tmp_path, people, bindings, raws)
    group, = src["pnl_groups"]
    assert group["covered_persona_count"] == members
    assert group["value"] == pytest.approx(TWO_MEMBER_SUBTOTAL if members == 2 else 17978.110563, abs=1e-6)


@pytest.mark.parametrize("scalar", [False, True])
@pytest.mark.parametrize("field", ["activated_at", "created_at"])
@pytest.mark.parametrize("case", sorted(_ATTRIBUTION_TIMES))
def test_browser_witness_attributes_a_report_within_its_binding(tmp_path, case, field, scalar):
    people, bindings, raws = paused_three_row_world()
    members = attribute_qinghe_report(bindings, raws, case, field, scalar)
    for b in bindings:
        b["strategy_id"] = "s1"

    _, _, src = _run_paused_browser_witness(tmp_path, people, bindings, raws)
    group, = src["pnl_groups"]
    assert group["covered_persona_count"] == members
    assert group["value"] == pytest.approx(TWO_MEMBER_SUBTOTAL if members == 2 else 17978.110563, abs=1e-6)
    if members == 2:
        assert group["member_runtime_ids"] == ["rt-3252fa75", "rt-3b65a843"]
    if case in _ATTRIBUTION_BLOCKS:
        row = next(r for r in src["rows"] if r["runtime_id"] == "rt-ad81501b")
        assert row["return_on_capital"] is None and row["fill_rate_state"] == "stale"
    # A fresh row keeps its own unchanged recovery; only the carried subtotal needs the report time.
    if not scalar and members == 2 and case not in _ATTRIBUTION_FRESH:
        row = next(r for r in src["rows"] if r["runtime_id"] == "rt-ad81501b")
        assert row["pnl"] is None
