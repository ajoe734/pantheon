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
