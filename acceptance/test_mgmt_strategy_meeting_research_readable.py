"""Release probe acceptance/probes/mgmt-strategy-meeting-research-readable against recorded hosted shapes."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading

import pytest
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROBE = ROOT / "probes" / "mgmt-strategy-meeting-research-readable"
FX = json.loads((ROOT / "fixtures" / "hosted_mgmt_strategy_meeting_research_20261120.json").read_text())

_loader = SourceFileLoader("mgmt_strategy_meeting_research_probe", str(PROBE))
probe = module_from_spec(spec_from_loader(_loader.name, _loader))
_loader.exec_module(probe)


def with_demands(body, status="ok", reason=None):
    """Overlay the research_demands surface (added 2026-11-25) on a recorded 2026-11-20 research page."""
    body = json.loads(json.dumps(body))
    body.setdefault("meta", {}).setdefault("surfaces", {})["research_demands"] = {"status": status, "reason": reason}
    return body


def fetcher(strategies, meetings, research):
    def fetch(path):
        if path.startswith("/bff/strategies"):
            return FX[strategies]
        if path.startswith("/bff/meetings"):
            return FX[meetings]
        if path.startswith("/bff/research-tasks"):
            return with_demands(FX[research]) if research.endswith("after_fix") else FX[research]
        if path.startswith("/bff/management/persona-fleet"):
            return {"data": {"items": []}}
        raise AssertionError(path)
    return fetch


def test_executable_with_owner_header():
    assert os.access(PROBE, os.X_OK)
    assert "# acceptance-owner:" in "\n".join(PROBE.read_text().splitlines()[:20])


def test_passes_on_fixed_hosted_shapes():
    report = probe.check(fetcher("strategies_after_fix", "meetings_after_fix", "research_after_fix"))
    assert report["passed"], report
    assert report["strategy_rows"] == 3


def test_fails_on_recorded_pre_fix_hosted_shapes():
    report = probe.check(fetcher("strategies_before_fix", "meetings_before_fix", "research_before_fix"))
    assert not report["passed"]
    assert {f.split(":")[0] for f in report["failed"]} == {
        "stub_or_probe_strategies_listed", "meta_hidden_unbound_stub_strategy_count_missing",
        "meta_hidden_persona_strategy_count_missing", "dead_letter_meetings_listed",
        "non_real_research_tasks_listed", "meta_hidden_non_real_count_missing",
        "research_demands_unavailable"}
    strategy_failure = next(f for f in report["failed"] if f.startswith("stub_or_probe"))
    assert "strat-tw-official" in strategy_failure and "dev-product-20260913" in strategy_failure


def test_live_probe_named_release_row_is_flagged_even_when_running():
    # The test-scoped deploy probe persona must never be listed, whatever its status.
    body = json.loads(json.dumps(FX["strategies_after_fix"]))
    body["items"].append(
        {"id": "strategy-persona-59b8a11bc277c249c89d", "name": "Pantheon Dev Paper Release 43688794313 Attempt 1",
         "operationalStatus": "running", "personaIds": ["persona-d64835a203ce276b8fbb"], "state": "approved"}
    )
    def fetch(path):
        return body if path.startswith("/bff/strategies") else fetcher("x", "meetings_after_fix", "research_after_fix")(path)
    report = probe.check(fetch)
    assert any("59b8a11bc277c249c89d" in f for f in report["failed"])


def test_exit_77_names_missing_variable_without_network():
    env = {k: v for k, v in os.environ.items() if not k.startswith("ACCEPTANCE_")}
    env["ACCEPTANCE_BFF_URL"] = "http://127.0.0.1:1"
    done = subprocess.run([sys.executable, str(PROBE)], env=env, capture_output=True, text=True)
    assert done.returncode == 77 and "ACCEPTANCE_VIEWER_CLIENT_ID" in done.stdout
    env["ACCEPTANCE_VIEWER_CLIENT_ID"] = "viewer"
    done = subprocess.run([sys.executable, str(PROBE)], env=env, capture_output=True, text=True)
    assert done.returncode == 77 and "ACCEPTANCE_VIEWER_CLIENT_SECRET" in done.stdout


# ---- BFF-RESEARCH-DEMAND-READ-20261125 ----
TEST_PERSONA = "persona-strat-hosted-all12-h12-claude-20261027-4923-src-106b4057d07a"
REAL_PERSONA = "persona-ee7112a829d38b9135ac"


def research_page(rows, demands="ok"):
    return with_demands({"items": rows, "meta": {"hidden_non_real_count": 3}}, demands,
                        None if demands == "ok" else "owner_read_failed:RuntimeError")


def run_check(research_body, test_personas=(TEST_PERSONA,)):
    def fetch(path):
        if path.startswith("/bff/research-tasks"):
            return research_body
        if path.startswith("/bff/management/persona-fleet"):
            return {"data": {"items": [{"persona_id": p, "data_scope": "test"} for p in test_personas]}}
        return fetcher("strategies_after_fix", "meetings_after_fix", "research_after_fix")(path)
    return probe.check(fetch)


def test_fails_when_research_demands_unavailable():
    report = run_check(research_page([{"task_id": "rt-1", "is_non_real": False}], demands="unavailable"))
    assert report["failed"] == ["research_demands_unavailable:owner_read_failed:RuntimeError"]


def test_fails_when_research_demands_surface_missing():
    body = {"items": [], "meta": {"hidden_non_real_count": 0}}
    assert run_check(body)["failed"] == ["research_demands_unavailable:missing"]


def test_fails_when_listed_task_resolves_to_test_scope_persona():
    rows = [{"task_id": "rt-real", "is_non_real": False, "persona_ids": [REAL_PERSONA]},
            {"task_id": "rt-test", "is_non_real": False, "persona_ids": [TEST_PERSONA]},
            {"task_id": "rt-mixed", "is_non_real": False, "persona_ids": [TEST_PERSONA, REAL_PERSONA]}]
    report = run_check(research_page(rows))
    assert report["failed"] == ["test_scope_persona_research_tasks_listed:rt-test"]
    assert run_check(research_page(rows[:1]))["passed"]


def test_probe_main_against_local_fixture_server(monkeypatch, capsys):
    pages = {"/bff/research-tasks": research_page([{"task_id": "rt-test", "is_non_real": False,
                                                    "persona_ids": [TEST_PERSONA]}], demands="unavailable")}
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, body):
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append(("POST", self.path))
            self._send({"access_token": "viewer-token"})

        def do_GET(self):
            seen.append(("GET", self.path))
            assert self.headers["Authorization"] == "Bearer viewer-token"
            route = self.path.split("?")[0]
            if route in pages:
                return self._send(pages[route])
            if route == "/bff/management/persona-fleet":
                return self._send({"data": {"items": [{"persona_id": TEST_PERSONA}]}})
            return self._send(fetcher("strategies_after_fix", "meetings_after_fix", "research_after_fix")(self.path))

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("ACCEPTANCE_BFF_URL", "http://127.0.0.1:%d" % server.server_port)
        monkeypatch.setenv("ACCEPTANCE_VIEWER_CLIENT_ID", "viewer")
        monkeypatch.setenv("ACCEPTANCE_VIEWER_CLIENT_SECRET", "secret")
        assert probe.main() == 1
        report = json.loads(capsys.readouterr().out)
        assert {f.split(":")[0] for f in report["failed"]} == {
            "research_demands_unavailable", "test_scope_persona_research_tasks_listed"}
        pages["/bff/research-tasks"] = research_page([{"task_id": "rt-real", "is_non_real": False,
                                                        "persona_ids": [REAL_PERSONA]}])
        assert probe.main() == 0
    finally:
        server.shutdown()
    assert {m for m, _ in seen} == {"GET", "POST"} and not [p for m, p in seen if m not in ("GET", "POST")]


@pytest.mark.parametrize("counts,passes", [
    ({"hidden_persona_strategy_count": 166}, True),
    ({"hidden_test_persona_strategy_count": 166}, True),
    ({"hidden_persona_strategy_count": 166, "hidden_test_persona_strategy_count": None}, True),
    ({"hidden_persona_strategy_count": None, "hidden_test_persona_strategy_count": 166}, True),
    ({"hidden_persona_strategy_count": False, "hidden_test_persona_strategy_count": 166}, True),
    ({"hidden_persona_strategy_count": None, "hidden_test_persona_strategy_count": None}, False),
    ({"hidden_persona_strategy_count": True, "hidden_test_persona_strategy_count": False}, False),
    ({"hidden_persona_strategy_count": "166"}, False),
    ({}, False),
])
def test_strategy_hidden_cohort_count_accepts_new_and_legacy_contracts(counts, passes):
    body = {"items": [], "meta": {"hidden_unbound_stub_strategy_count": 0, **counts}}
    count, failures = probe._strategy_failures(lambda path: body)
    assert count == 0
    assert failures == ([] if passes else ["meta_hidden_persona_strategy_count_missing"])


# -- BFF-STRATEGY-PAPER-RESULTS-20261215: paper-results of each running strategy ----------------
_BFF = ROOT.parent / "services" / "control-plane" / "bff" / "tests" / "fixtures"
PAPER = json.loads((_BFF / "hosted_paper_accounts_20261215.json").read_text())
_ACCT = PAPER["accounts"][0]  # 0050, rt-3b65a843: 8 fills


def _history_of(summary):
    """The owner's include=pool_equity_history body for a recorded summary (three columns per row)."""
    rows = summary["pool_risk_snapshots"]
    return {"pool_equity_history": [{k: r.get(k) for k in ("as_of", "equity", "initial_cash")} for r in rows],
            "pool_risk_snapshot_retained_days": len(rows)}


def _paper_body(**over):
    """The route's data for the recorded 0050 account, built with the BFF projection itself."""
    from services.control_plane.bff.strategies import paper_results as pr
    fills = pr.project_fills(_ACCT["history"])
    facts = pr.ledger_facts(_ACCT["summary"])
    data = {"status": "ok", "account": pr.project_account(_ACCT["summary"], "TWD"), "fills": fills,
            "fills_total": len(fills), "costs": pr.project_costs(fills, facts),
            "slippage": pr.project_slippage(), "equity": pr.project_equity(_ACCT["summary"], None, _history_of(_ACCT["summary"]))}
    data.update(over)
    return {"data": data}


def _paper_fetch(body, total_trades=8, status="running", raises=None):
    rows = [{"id": "strategy-persona-a81b4fd15944698341aa", "name": "n", "runtimeStatus": status,
             "totalTrades": total_trades}]
    base = fetcher("strategies_after_fix", "meetings_after_fix", "research_after_fix")

    def fetch(path):
        if path.endswith("/paper-results"):
            if raises:
                raise RuntimeError(raises)
            return body
        if path.startswith("/bff/strategies"):
            return {**FX["strategies_after_fix"], "items": rows}
        return base(path)
    return fetch


def test_paper_results_pass_for_the_recorded_running_account():
    report = probe.check(_paper_fetch(_paper_body()))
    assert report["passed"], report


def test_paper_results_are_skipped_for_strategies_that_are_not_running():
    report = probe.check(_paper_fetch({"data": {}}, status="none"))
    assert report["passed"], report


@pytest.mark.parametrize("over,total,needle", [
    ({"fills": None, "fills_total": None, "costs": None}, 8, "paper_results_section_unavailable"),
    ({"equity": None}, 8, "paper_results_section_unavailable"),
    ({}, 9, "paper_results_fill_count_differs"),
    ({"slippage": {"status": "ok", "value_bps": 0.0}}, 8, "paper_results_slippage_not_not_modeled"),
])
def test_paper_results_failures(over, total, needle):
    report = probe.check(_paper_fetch(_paper_body(**over), total_trades=total))
    assert not report["passed"] and any(f.startswith(needle) for f in report["failed"]), report


def test_paper_results_ledger_mismatch_and_early_equity_row_fail():
    body = _paper_body()
    body["data"]["costs"] = {**body["data"]["costs"], "matches_ledger": False}
    assert any(f.startswith("paper_results_ledger_mismatch") for f in probe.check(_paper_fetch(body))["failed"])
    body = _paper_body()
    body["data"]["equity"]["series"] = [{"session": "2026-12-02", "equity": 100929.08}] + body["data"]["equity"]["series"]
    assert any(f.startswith("paper_results_equity_before_series_start")
               for f in probe.check(_paper_fetch(body))["failed"])


def test_paper_results_rows_plus_excluded_must_equal_the_owner_retained_days():
    body = _paper_body()
    retained = body["data"]["equity"]["owner_retained_days"]
    assert retained == len(body["data"]["equity"]["series"]) + body["data"]["equity"]["excluded_row_count"]
    body["data"]["equity"]["series"] = body["data"]["equity"]["series"][1:]  # one row lost on the way
    failed = probe.check(_paper_fetch(body))["failed"]
    assert any(f.startswith("paper_results_equity_rows_differ_from_owner_retained_days") for f in failed), failed
    body = _paper_body()
    body["data"]["equity"]["owner_retained_days"] = retained + 40  # the owner keeps more than was returned
    failed = probe.check(_paper_fetch(body))["failed"]
    assert any(f.startswith("paper_results_equity_rows_differ_from_owner_retained_days") for f in failed), failed


def test_paper_results_an_undated_owner_row_is_not_counted_and_fails_the_probe():
    """Recorded 0050 rows with the last as_of null: rows + excluded (+ the invalid row) must not hide it."""
    from services.control_plane.bff.strategies import paper_results as pr
    history = _history_of(_ACCT["summary"])
    history["pool_equity_history"][-1]["as_of"] = None
    body = _paper_body()
    body["data"]["equity"] = pr.project_equity(_ACCT["summary"], None, history)
    equity = body["data"]["equity"]
    assert equity["invalid_row_count"] == 1 and equity["owner_retained_days"] == 16
    assert len(equity["series"]) + equity["excluded_row_count"] == 15
    failed = probe.check(_paper_fetch(body))["failed"]
    assert any(f.startswith("paper_results_equity_rows_differ_from_owner_retained_days") for f in failed), failed


def test_paper_results_all_unvalued_equity_fails_but_empty_list_passes():
    body = _paper_body()
    body["data"]["equity"] = {"series": [{"session": "2026-12-10", "equity": None, "pnl": None,
                                          "null_reason": "no_known_owner_valuation"}],
                              "series_start": "2026-12-10", "valued_row_count": 0, "unvalued_row_count": 1,
                              "owner_retained_days": 1}
    failed = probe.check(_paper_fetch(body))["failed"]
    assert any(f.startswith("paper_results_equity_unvalued") for f in failed), failed
    body["data"]["equity"]["series"][0]["equity"] = 1.0
    body["data"]["equity"]["valued_row_count"] = 1
    assert probe.check(_paper_fetch(body))["passed"]
    empty = _paper_body()
    empty["data"]["equity"] = {"series": [], "series_start": None, "valued_row_count": 0, "owner_retained_days": 0}
    assert probe.check(_paper_fetch(empty))["passed"]


def test_paper_results_equity_surface_unavailable_fails():
    body = _paper_body()
    body["meta"] = {"surfaces": {"paper_equity_series": {"status": "unavailable", "reason": "no_known_owner_valuation"}}}
    assert any(f.startswith("paper_results_equity_surface_unavailable")
               for f in probe.check(_paper_fetch(body))["failed"])


def test_paper_results_read_failure_fails():
    report = probe.check(_paper_fetch({}, raises="http_503"))
    assert any(f.startswith("paper_results_read_failed") and f.endswith("http_503") for f in report["failed"])


def test_running_strategy_with_trades_but_no_admitted_binding_fails():
    body = {"data": {"status": "empty", "reason": "no_admitted_binding", "fills": [], "fills_total": 0}}
    report = probe.check(_paper_fetch(body, total_trades=8))
    assert not report["passed"]
    assert any(f.startswith("paper_results_no_admitted_binding") for f in report["failed"]), report


def test_running_confirmed_non_paper_binding_is_skipped():
    body = {"data": {"status": "empty", "reason": "not_paper_binding", "fills": [], "fills_total": 0}}
    assert probe.check(_paper_fetch(body, total_trades=0))["passed"]


# -- PROBE-STRATEGY-SECTION-REASON-20261225: surface status/reason on missing sections ----------

def _real_paper_body(acct, **over):
    from services.control_plane.bff.strategies import paper_results as pr
    fills = pr.project_fills(acct["history"])
    facts = pr.ledger_facts(acct["summary"])
    data = {"status": "ok", "account": pr.project_account(acct["summary"], "TWD"), "fills": fills,
            "fills_total": len(fills), "costs": pr.project_costs(fills, facts),
            "slippage": pr.project_slippage(), "equity": pr.project_equity(acct["summary"], None, _history_of(acct["summary"]))}
    data.update(over)
    return {"data": data}


def _tracking_paper_fetch(strategy_id, body, total_trades):
    template = next(r for r in FX["strategies_after_fix"]["items"] if r.get("id") == strategy_id)
    row = {**template, "runtimeStatus": "running", "totalTrades": total_trades}
    base = fetcher("strategies_after_fix", "meetings_after_fix", "research_after_fix")
    seen = []

    def fetch(path):
        seen.append(path)
        if path.endswith("/paper-results"):
            return body
        if path.startswith("/bff/strategies"):
            return {**FX["strategies_after_fix"], "items": [row]}
        return base(path)
    return fetch, seen


def test_paper_results_equity_missing_reports_binding_mismatch_surface_reason():
    # Root 51718365344 shape: 2317 strategy (strategy-persona-039ad01f8bcd2b4aa466) with equity=None
    sid = "strategy-persona-039ad01f8bcd2b4aa466"
    acct_2317 = PAPER["accounts"][2]
    assert acct_2317["summary"]["capital_pool_id"] == "pool-persona-paper-039ad01f8bcd2b4aa466"
    body = _real_paper_body(acct_2317, status="partial", reason="paper_equity_series_unavailable", equity=None)
    body["meta"] = {"surfaces": {
        "paper_account_history": {"status": "ok", "source": "telemetry_paper_account_history"},
        "paper_runtime_summary": {"status": "ok", "source": "telemetry_runtime_summaries"},
        "paper_equity_series": {
            "status": "unavailable",
            "source": "telemetry_runtime_summaries",
            "reason": "pool_equity_history_binding_mismatch",
        },
    }}
    fetch, seen = _tracking_paper_fetch(sid, body, body["data"]["fills_total"])
    report = probe.check(fetch)
    assert not report["passed"]
    assert report["failed"] == [
        f"paper_results_section_unavailable:{sid}:equity:unavailable:pool_equity_history_binding_mismatch"
    ]
    assert [p for p in seen if p.endswith("/paper-results")] == [f"/bff/strategies/{sid}/paper-results"]


def test_paper_results_fills_and_costs_missing_report_owner_timeout_reason():
    sid = "strategy-persona-a81b4fd15944698341aa"
    body = _real_paper_body(_ACCT, status="partial", reason="paper_account_history_unavailable",
                            fills=None, fills_total=None, fills_truncated=None, costs=None)
    body["meta"] = {"surfaces": {
        "paper_account_history": {
            "status": "unavailable",
            "source": "telemetry_paper_account_history",
            "reason": "owner_read_failed:TimeoutError",
        },
        "paper_runtime_summary": {"status": "ok", "source": "telemetry_runtime_summaries"},
    }}
    fetch, seen = _tracking_paper_fetch(sid, body, 8)
    report = probe.check(fetch)
    assert not report["passed"]
    assert report["failed"] == [
        f"paper_results_section_unavailable:{sid}:fills:unavailable:owner_read_failed:TimeoutError",
        f"paper_results_section_unavailable:{sid}:costs:unavailable:owner_read_failed:TimeoutError",
    ]
    assert [p for p in seen if p.endswith("/paper-results")] == [f"/bff/strategies/{sid}/paper-results"]


def test_paper_results_account_missing_uses_ledger_facts_or_runtime_summary_surface():
    sid = "strategy-persona-a81b4fd15944698341aa"
    # Case A: runtime summary ok, paper_ledger_facts unavailable with refusal reason
    body_ledger = _real_paper_body(_ACCT, status="partial", reason="paper_ledger_facts_unavailable", account=None)
    body_ledger["data"]["costs"] = {**body_ledger["data"]["costs"], "matches_ledger": None}
    body_ledger["meta"] = {"surfaces": {
        "paper_account_history": {"status": "ok", "source": "telemetry_paper_account_history"},
        "paper_runtime_summary": {"status": "ok", "source": "telemetry_runtime_summaries"},
        "paper_ledger_facts": {
            "status": "unavailable",
            "source": "telemetry_runtime_summaries",
            "reason": "paper_ledger_persist_error",
        },
    }}
    fetch_a, seen_a = _tracking_paper_fetch(sid, body_ledger, 8)
    report_a = probe.check(fetch_a)
    assert not report_a["passed"]
    assert f"paper_results_section_unavailable:{sid}:account:unavailable:paper_ledger_persist_error" in report_a["failed"]
    assert [p for p in seen_a if p.endswith("/paper-results")] == [f"/bff/strategies/{sid}/paper-results"]

    # Case B: runtime summary itself failed -> both account and equity report paper_runtime_summary reason
    body_summary = _real_paper_body(_ACCT, status="partial", reason="paper_runtime_summary_unavailable",
                                    account=None, equity=None)
    body_summary["data"]["costs"] = {**body_summary["data"]["costs"], "matches_ledger": None}
    body_summary["meta"] = {"surfaces": {
        "paper_account_history": {"status": "ok", "source": "telemetry_paper_account_history"},
        "paper_runtime_summary": {
            "status": "unavailable",
            "source": "telemetry_runtime_summaries",
            "reason": "owner_read_failed:TimeoutError",
        },
    }}
    fetch_b, seen_b = _tracking_paper_fetch(sid, body_summary, 8)
    report_b = probe.check(fetch_b)
    assert not report_b["passed"]
    assert f"paper_results_section_unavailable:{sid}:account:unavailable:owner_read_failed:TimeoutError" in report_b["failed"]
    assert f"paper_results_section_unavailable:{sid}:equity:unavailable:owner_read_failed:TimeoutError" in report_b["failed"]
    assert [p for p in seen_b if p.endswith("/paper-results")] == [f"/bff/strategies/{sid}/paper-results"]


def test_paper_results_missing_surface_or_missing_reason_reports_reason_not_reported():
    sid = "strategy-persona-a81b4fd15944698341aa"
    # Case A: equity missing, no meta at all
    fetch_a, seen_a = _tracking_paper_fetch(sid, _real_paper_body(_ACCT, equity=None), 8)
    report_a = probe.check(fetch_a)
    assert report_a["failed"] == [f"paper_results_section_unavailable:{sid}:equity:reason_not_reported"]
    assert [p for p in seen_a if p.endswith("/paper-results")] == [f"/bff/strategies/{sid}/paper-results"]

    # Case B: equity missing, paper_equity_series absent while fallback paper_runtime_summary is ok
    body_b = _real_paper_body(_ACCT, equity=None)
    body_b["meta"] = {"surfaces": {"paper_runtime_summary": {"status": "ok", "source": "telemetry_runtime_summaries"}}}
    fetch_b, seen_b = _tracking_paper_fetch(sid, body_b, 8)
    report_b = probe.check(fetch_b)
    assert report_b["failed"] == [f"paper_results_section_unavailable:{sid}:equity:reason_not_reported"]
    assert [p for p in seen_b if p.endswith("/paper-results")] == [f"/bff/strategies/{sid}/paper-results"]

    # Case C: fills/costs missing, surface present with status but reason=None
    body_c = _real_paper_body(_ACCT, fills=None, fills_total=None, costs=None)
    body_c["meta"] = {"surfaces": {
        "paper_account_history": {"status": "unavailable", "source": "telemetry_paper_account_history", "reason": None},
    }}
    fetch_c, seen_c = _tracking_paper_fetch(sid, body_c, 8)
    report_c = probe.check(fetch_c)
    assert report_c["failed"] == [
        f"paper_results_section_unavailable:{sid}:fills:unavailable:reason_not_reported",
        f"paper_results_section_unavailable:{sid}:costs:unavailable:reason_not_reported",
    ]
    assert [p for p in seen_c if p.endswith("/paper-results")] == [f"/bff/strategies/{sid}/paper-results"]

    # Case D: fills/costs missing, meta.surfaces is empty dict
    body_d = _real_paper_body(_ACCT, fills=None, fills_total=None, costs=None)
    body_d["meta"] = {"surfaces": {}}
    fetch_d, seen_d = _tracking_paper_fetch(sid, body_d, 8)
    report_d = probe.check(fetch_d)
    assert report_d["failed"] == [
        f"paper_results_section_unavailable:{sid}:fills:reason_not_reported",
        f"paper_results_section_unavailable:{sid}:costs:reason_not_reported",
    ]
    assert [p for p in seen_d if p.endswith("/paper-results")] == [f"/bff/strategies/{sid}/paper-results"]
