"""Offline viewer and Management HTTP fixtures. No access to a deployed pair."""
import contextlib
import copy
import json
import subprocess
import sys
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import probe_management_cross_page_invariants as probe
from scripts.dev_acceptance_stage import mint_viewer_token

TOKEN = "fake.private.bearer"
ENV = {"ACCEPTANCE_VIEWER_CLIENT_ID": "fixture-viewer", "ACCEPTANCE_VIEWER_CLIENT_SECRET": "fixture-secret"}
PRIVATE = "sensitive-response-0123"


def sample():
    def page(total):
        return {"total": total, "next_page_token": None}

    ids = ("one", "two")
    return {
        "cockpit": {"data": {
            "today": {"items": [{"persona_id": p} for p in ids], "summary": {"persona_count": 2}},
            "portfolio_book_summary": {"total_pnl": 100, "currency": "TWD"},
            "runtime_health": {"groups": [{"group_id": "incident", "status": "degraded",
                                           "details": {"open_incidents": 2}}]}}},
        "fleet": {"page_info": page(2), "data": {
            "items": [{"persona_id": p, "persona_purpose": "trading", "data_scope": "regular",
                       "archived": False, "state": "paper_owner"} for p in ids],
            "summary": {"total_personas": 2, "by_lifecycle_state": {"paper_owner": 2},
                        "population": {"authorized_total": 4, "archived_total": 1, "active_total": 3,
                                       "by_purpose": {"trading": 3, "advisory_assistant": 1}}}}},
        "pulse": {"data": {
            "summary": {"operator_scope": {"status": "verified", "persona_count": 2, "runtime_count": 2},
                        "runtime_count": 2, "pnl_currency": "TWD", "total_pnl": 100.01},
            "runtime_rows": [{"persona_id": p, "runtime_id": "runtime-" + p, "pnl_currency": "TWD",
                              "telemetry_summary": {"metrics": {"pnl": amount}}}
                             for p, amount in zip(ids, [102.05, -2.04])]}},
        "ranking": {"page_info": page(2), "data": {
            "summary": {"persona_count": 2, "evidence_ref_count": 1},
            "evidence_refs": [{"ref_id": "public"}],
            "items": [{"persona_id": p, "evidence_refs": [{"ref_id": "telemetry:" + p}]} for p in ids]}},
        # Explicit exposure currency is the pending upstream contract.
        "exposure": {"data": {"summary": {"total_pnl": 100.05, "currency": "TWD"}}},
        "strategies": {"page_info": page(2), "items": [{"state": "draft"}, {"state": "approved"}],
                       "meta": {"visible_state_counts": {"draft": 1, "approved": 1, "retired": 7}}},
        "personas": {"page_info": {**page(4), "canonical_total": 4, "filtered_total": 4},
                     "items": [{"id": p, "state": "paper_owner", "personaPurpose": "trading", "listScope": "current"} for p in ids] +
                     [{"id": "old", "state": "retired", "personaPurpose": "trading", "listScope": "test"},
                      {"id": "helper", "state": "consultable", "personaPurpose": "advisory_assistant", "listScope": "current"}]},
        "incidents_open": {"page_info": page(1), "items": [{"incident_id": "i1", "status": "open"}],
                           "meta": {"surfaces": {"incidents": {"status": "ok"}}}},
        "incidents_investigating": {"page_info": page(1), "items": [{"incident_id": "i2", "status": "investigating"}],
                                    "meta": {"surfaces": {"incidents": {"status": "ok"}}}},
        "risk": {"page_info": page(2), "meta": {"surfaces": {"risk_radar": {"status": "ok"}}},
                 "data": {"items": [{"id": "r1", "risk_state": "normal"}, {"id": "r2", "risk_state": "watch"}],
                          "summary": {"by_risk_state": {"normal": 1, "watch": 1},
                                      "indicator_count": 2, "returned_indicator_count": 2,
                                      "ok_count": 1, "watch_count": 1, "unknown_count": 0, "critical_count": 0}}},
    }


@contextlib.contextmanager
def serve(pages, *, delays=None, errors=None, rendezvous=None):
    paths = {path: name for name, path in probe.PATHS.items()}
    paths["/bff/personas?page_size=200&page_token=next"] = "personas_next"
    paths["/bff/management/risk-radar?page_size=200&page_token=200"] = "risk_next"
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, name, value):
            calls.append((self.command, self.path))
            if rendezvous and name in probe.PATHS:
                rendezvous.wait(timeout=10)
            if delays and name in delays:
                time.sleep(delays[name])
            code, value = (errors or {}).get(name, (200, value))
            self.send_response(code)
            if code == 302:
                self.send_header("Location", "/other")
            self.end_headers()
            try:
                self.wfile.write(value if isinstance(value, bytes) else json.dumps(value).encode())
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path != "/bff/auth/dev-login" or body != {
                "client_id": ENV["ACCEPTANCE_VIEWER_CLIENT_ID"], "client_secret": ENV["ACCEPTANCE_VIEWER_CLIENT_SECRET"],
                "grant_type": "client_credentials",
            }:
                self.send_error(403)
                return
            self.reply("login", {"access_token": TOKEN})

        def do_GET(self):
            if self.path == "/deployment.json":
                return self.reply("manifest", {"deploymentState": "accepted", "frontendSha": "b" * 40, "bffCommit": "a" * 40})
            if self.path == "/bff/version":
                return self.reply("version", {"source_commit_sha": "a" * 40})
            if self.headers.get("Authorization") != "Bearer " + TOKEN:
                self.send_error(401)
                return
            key = paths.get(self.path, "unexpected")
            self.reply(key, pages.get(key))

    class Server(ThreadingHTTPServer):
        request_queue_size = 32

    with Server(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", calls
        finally:
            server.shutdown()
            thread.join()


def run_http(pages, **kwargs):
    with serve(pages, **kwargs) as (base, calls):
        result = probe.run_probe(base, ENV, mint_viewer_token)
    return result, calls


def test_http_success_one_login_and_only_viewer_gets(monkeypatch):
    simulate_read_times(monkeypatch, probe)
    report, calls = run_http(sample())
    assert report["status"] == "passed" and not report["warnings"]
    assert calls[0] == ("POST", "/bff/auth/dev-login")
    assert ("GET", "/bff/management/cockpit?view=overview") in calls
    assert ("GET", "/bff/management/persona-fleet?purpose=trading&archived=exclude&page_size=200") in calls
    assert sorted(path for _, path in calls if path.startswith("/bff/incidents")) == [
        "/bff/incidents?status=investigating&page_size=200", "/bff/incidents?status=open&page_size=200"]
    assert sorted(calls[1:]) == sorted(("GET", path) for path in probe.PATHS.values())
    assert set(report["seconds"]) == {"login", *probe.PATHS}
    assert set(report["seconds"].values()) == {0}


@pytest.mark.parametrize("path,value,check", [
    ("cockpit.data.today.items.0.persona_id", "other", "roster"),
    ("fleet.data.items.0.persona_id", "other", "roster"),
    ("pulse.data.runtime_rows.1.persona_id", "other", "roster"),
    ("ranking.data.items.1.persona_id", "other", "roster"),
    ("ranking.data.items.1.persona_id", "one", "roster"),
    ("ranking.data.items.1.persona_id", " ", "roster"),
    ("cockpit.data.today.summary.persona_count", 3, "roster"),
    ("fleet.data.summary.total_personas", 1, "roster"),
    ("fleet.data.items.0.archived", True, "roster"),
    ("fleet.data.items.1.data_scope", "test", "roster"),
    ("fleet.data.items.0.persona_purpose", "advisory_assistant", "roster"),
    ("pulse.data.summary.operator_scope.persona_count", 3, "roster"),
    ("pulse.data.summary.operator_scope.status", "partial", "roster"),
    ("pulse.data.runtime_rows.0.runtime_id", "runtime-two", "roster"),
    ("ranking.data.summary.persona_count", False, "roster"),
    ("ranking.page_info.next_page_token", "stale", "roster"),
    ("cockpit.data.portfolio_book_summary.total_pnl", 99.999, "pnl"),
    ("pulse.data.summary.total_pnl", None, "pnl"),
    ("pulse.data.summary.total_pnl", 100.05001, "pnl"),
    ("pulse.data.runtime_rows.0.telemetry_summary.metrics.pnl", 0, "pnl"),
    ("exposure.data.summary.total_pnl", 100.050001, "pnl"),
    ("exposure.data.summary.total_pnl", True, "pnl"),
    ("exposure.data.summary.total_pnl", float("nan"), "pnl"),
    ("exposure.data.summary.total_pnl", float("inf"), "pnl"),
    ("cockpit.data.portfolio_book_summary.currency", "USD", "pnl_currency"),
    ("pulse.data.summary.pnl_currency", None, "pnl_currency"),
    ("pulse.data.runtime_rows.0.pnl_currency", "JPY", "pnl_currency"),
    ("exposure.data.summary.currency", "USD", "pnl_currency"),
    ("strategies.meta.visible_state_counts.draft", 0, "strategy_buckets"),
    ("strategies.meta.visible_state_counts.approved", True, "strategy_buckets"),
    ("strategies.meta.visible_state_counts.retired", -1, "strategy_buckets"),
    ("strategies.meta.visible_state_counts", {"draft": 2, "retired": 7}, "strategy_buckets"),
    ("strategies.meta.visible_state_counts", {}, "strategy_buckets"),
    ("strategies.meta.state_counts", {"draft": 4, "approved": 0, "retired": 8}, "strategy_buckets"),
    ("personas.items.2.state", "paper_owner", "persona_buckets"),
    ("personas.items.0.listScope", "retired", "persona_buckets"),
    ("personas.items.0.id", "old", "persona_buckets"),
    ("personas.page_info.filtered_total", 5, "persona_buckets"),
    ("fleet.data.summary.by_lifecycle_state", {"wrong": 2}, "persona_buckets"),
    ("fleet.data.summary.population.active_total", 4, "persona_buckets"),
    ("fleet.data.summary.population.by_purpose.trading", 4, "persona_buckets"),
    ("ranking.data.evidence_refs.0.ref_id", 44, "ranking_evidence"),
    ("ranking.data.evidence_refs.0.ref_id", "", "ranking_evidence"),
    ("ranking.data.items.0.evidence_refs", [], "ranking_evidence"),
    ("ranking.data.items.1.evidence_refs", ["not-an-object"], "ranking_evidence"),
    ("ranking.data.items.1.evidence_refs.0.ref_id", "  ", "ranking_evidence"),
    ("ranking.data.summary.evidence_ref_count", 0, "ranking_evidence"),
    ("incidents_open.items.0.status", "investigating", "incidents"),
    ("incidents_investigating.items.0.status", "closed", "incidents"),
    ("incidents_investigating.items.0.incident_id", "i1", "incidents"),
    ("incidents_open.page_info.total", 2, "incidents"),
    ("incidents_investigating.page_info.next_page_token", "next", "incidents"),
    ("incidents_open.meta.surfaces.incidents.status", "unavailable", "incidents"),
    ("cockpit.data.runtime_health.groups.0.details.open_incidents", 1, "incidents"),
    ("cockpit.data.runtime_health.groups", [], "incidents"),
    ("risk.data.summary.by_risk_state", {"watch": 2}, "risk"),
    ("risk.data.summary.critical_count", 1, "risk"),
    ("risk.data.summary.indicator_count", 1, "risk"),
    ("risk.data.items", [], "risk"),
    ("risk.meta.surfaces.risk_radar.status", "unavailable", "risk"),
])
def test_http_mismatch(path, value, check):
    pages = sample()
    replace_field(pages, path, value)
    result, _ = run_http(pages)
    assert result["status"] == "failed" and check in result["failures"]


def replace_field(target, path, value):
    *parents, key = path.split(".")
    for part in parents:
        target = target[int(part) if part.isdigit() else part]
    target[key] = value


@pytest.mark.parametrize("endpoint", probe.PATHS)
def test_missing_fields_cannot_pass(endpoint):
    pages = sample()
    pages[endpoint] = {}
    assert probe.validate(pages)


def test_empty_roster_and_missing_currency_cannot_pass():
    pages = sample()
    for items in (pages["cockpit"]["data"]["today"], pages["ranking"]["data"], pages["fleet"]["data"]):
        items["items"] = []
    pages["pulse"]["data"]["runtime_rows"] = []
    del pages["exposure"]["data"]["summary"]["currency"]
    assert {"roster", "pnl_currency"} <= set(probe.validate(pages))


def test_zero_incidents_and_empty_public_refs_with_row_evidence_are_valid():
    pages = sample()
    for name in ("incidents_open", "incidents_investigating"):
        pages[name]["items"] = []
        pages[name]["page_info"]["total"] = 0
    pages["cockpit"]["data"]["runtime_health"]["groups"][0]["details"]["open_incidents"] = 0
    pages["ranking"]["data"]["evidence_refs"] = []
    pages["ranking"]["data"]["summary"]["evidence_ref_count"] = 0
    assert probe.validate(pages) == []


def test_extra_runtime_same_persona_and_negative_boundary():
    pages = sample()
    pulse = pages["pulse"]["data"]
    pulse["runtime_rows"].append({**pulse["runtime_rows"][0], "runtime_id": "third",
                                  "telemetry_summary": {"metrics": {"pnl": -200.01}}})
    pulse["summary"]["runtime_count"] = pulse["summary"]["operator_scope"]["runtime_count"] = 3
    pulse["summary"]["total_pnl"] = -100
    pages["cockpit"]["data"]["portfolio_book_summary"]["total_pnl"] = -100
    pages["exposure"]["data"]["summary"]["total_pnl"] = -100.05
    assert probe.validate(pages) == []
    pages["exposure"]["data"]["summary"]["total_pnl"] = -100.0501
    assert probe.validate(pages) == ["pnl"]


@pytest.mark.parametrize("key,remaining", [("login", 12), ("risk", 8)])
def test_shared_deadline_includes_login_and_never_waits_for_slowest_reader(monkeypatch, key, remaining):
    now = 100
    waits = []
    start = probe.start_read

    def login(*args):
        nonlocal now
        token = mint_viewer_token(*args)
        now += 4
        return token

    def expire(timeout):
        nonlocal now
        waits.append(timeout)
        now += timeout
        raise TimeoutError

    def start_read(fn, *args):
        name = "login" if fn is login else args[0]
        if name == key:
            # Simulate a reader that stays pending for the entire remaining budget.
            return SimpleNamespace(result=expire), now
        return start(fn, *args)

    monkeypatch.setattr(probe, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(probe, "start_read", start_read)
    with serve(sample()) as (base, calls):
        report = probe.run_probe(base, ENV, login)
    assert waits == [remaining]
    assert report["status"] == "failed" and key + ".timeout" in report["failures"]
    assert report["seconds"][key] == remaining and key in report["warnings"]
    if key == "login":
        assert not calls


@pytest.mark.parametrize("cause,reason", [(TimeoutError(PRIVATE), "timeout"), (OSError(PRIVATE), "read_failed")])
def test_wrapped_connection_failure_is_classified_without_leaking(monkeypatch, cause, reason):
    def connect(*args):
        raise urllib.error.URLError(cause)

    monkeypatch.setattr(probe, "read_page", connect)
    report = probe.run_probe("http://localhost", ENV, lambda *args: TOKEN)
    assert "risk." + reason in report["failures"]
    assert PRIVATE not in json.dumps(report)


def simulate_read_times(monkeypatch, module, **seconds):
    # Each HTTP reader has its own completion time relative to the common start.
    clock = threading.local()
    fetch = module.fetch

    def timed_fetch(name, *args):
        page = fetch(name, *args)
        clock.elapsed = seconds.get(name, 0)
        return page

    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: getattr(clock, "elapsed", 0)))
    monkeypatch.setattr(module, "fetch", timed_fetch)


def test_five_second_warning_is_advisory_and_reads_run_concurrently(monkeypatch):
    simulate_read_times(monkeypatch, probe, risk=5.1, cockpit=5.01, fleet=5)
    # No GET can finish until every other GET has reached the server.
    report, _ = run_http(sample(), rendezvous=threading.Barrier(len(probe.PATHS)))
    assert report["status"] == "passed"
    assert sorted(report["warnings"]) == ["cockpit", "risk"]
    assert report["seconds"]["risk"] == 5.1


@pytest.mark.parametrize("errors", [
    {}, {"login": (401, PRIVATE)}, {"login": (200, PRIVATE.encode())},
    {"risk": (503, PRIVATE)}, {"pulse": (200, PRIVATE.encode())}, {"fleet": (302, PRIVATE)},
    {"ranking": (200, {"data": {"items": [PRIVATE], "evidence_refs": PRIVATE}})},
])
def test_cli_json_only_without_sensitive_data(errors):
    with serve(sample(), errors=errors) as (url, calls):
        result = subprocess.run([sys.executable, str(Path(probe.__file__))], capture_output=True, text=True,
                                env={**ENV, "ACCEPTANCE_BFF_URL": url}, timeout=15)
    assert result.returncode == int(bool(errors))
    assert not result.stderr
    assert json.loads(result.stdout)["status"] == ("failed" if errors else "passed")
    assert all(value not in result.stdout for value in (PRIVATE, TOKEN, *ENV.values()))
    assert ("GET", "/other") not in calls


def test_fleet_excludes_test_records_but_keeps_legacy_traders_across_directory_pages():
    pages = sample()
    fleet = pages["fleet"]["data"]
    fleet["items"][0]["data_scope"] = "unknown"
    fleet["items"].append({**fleet["items"][1], "persona_id": "test", "data_scope": "test"})
    fleet["summary"].update(total_personas=3, by_lifecycle_state={"paper_owner": 3})
    pages["fleet"]["page_info"]["total"] = 3
    population = fleet["summary"]["population"]
    population.update(active_total=4, authorized_total=5)
    population["by_purpose"]["trading"] = 4
    directory = pages["personas"]
    directory["page_info"].update(total=5, canonical_total=5, filtered_total=5, next_page_token="next")
    pages["personas_next"] = {"page_info": {"total": 5, "next_page_token": None},
                              "items": [{"id": "test", "state": "paper_owner", "personaPurpose": "trading",
                                         "listScope": "test"}]}
    result, calls = run_http(pages)
    assert result["status"] == "passed"
    assert ("GET", "/bff/personas?page_size=200&page_token=next") in calls
    pages["personas_next"]["page_info"]["next_page_token"] = "next"
    result, calls = run_http(pages)
    assert "personas.read_failed" in result["failures"]
    assert calls.count(("GET", "/bff/personas?page_size=200&page_token=next")) == 1


def test_strategy_facets_can_exceed_first_page():
    pages = sample()
    doc = pages["strategies"]
    doc["items"] = [{"state": "draft"} for _ in range(20)]
    doc["meta"]["visible_state_counts"].update(draft=4305, approved=14)
    doc["page_info"].update(total=4319, next_page_token="20")
    assert probe.validate(pages) == []
    doc["page_info"]["total"] += 7  # retired is a facet only
    assert probe.validate(pages) == ["strategy_buckets"]


def paged_risk():
    pages = sample()
    first = pages["risk"]
    first["page_info"].update(total=201, next_page_token="200")
    first["data"]["items"] = [{"id": str(i), "risk_state": "watch"} for i in range(200)]
    first["data"]["summary"].update(indicator_count=201, returned_indicator_count=200,
                                    watch_count=200, by_risk_state={"watch": 200, "normal": 1})
    last = pages["risk_next"] = copy.deepcopy(first)
    last["page_info"]["next_page_token"] = None
    last["data"]["items"] = [{"id": "200", "risk_state": "normal"}]
    last["data"]["summary"]["returned_indicator_count"] = 1
    return pages


@pytest.mark.parametrize("path,value", [
    (None, None),
    ("risk.data.summary.returned_indicator_count", 201),
    ("risk_next.data.summary.returned_indicator_count", 0),
    ("risk_next.data.summary.indicator_count", 1),
    ("risk_next.data.summary.by_risk_state", {"watch": 200, "ok": 1}),
    ("risk_next.data.items.0.risk_state", "watch"),
    ("risk_next.data.items.0.id", "1"),
    ("risk_next.meta.surfaces.risk_radar.status", "unavailable"),
    ("risk_next.page_info.total", 202),
    ("risk_next.page_info.next_page_token", "200"),
    ("risk.page_info.next_page_token", None),
])
def test_radar_page_and_population_checks(path, value):
    pages = paged_risk()
    if path:
        replace_field(pages, path, value)
    result, calls = run_http(pages)
    assert result["status"] == ("failed" if path else "passed")
    if path:
        assert "risk" in result["failures"]
    next_call = ("GET", "/bff/management/risk-radar?page_size=200&page_token=200")
    if not path or path.startswith("risk_next"):
        assert calls.count(next_call) == 1


def test_radar_stops_at_page_limit_even_with_fresh_cursors(monkeypatch):
    calls = []

    def endless(url, token, deadline):
        calls.append(url)
        doc = sample()["risk"]
        doc["page_info"]["next_page_token"] = str(len(calls))
        return doc

    monkeypatch.setattr(probe, "read_page", endless)
    with pytest.raises(ValueError):
        probe.fetch("risk", "http://localhost", TOKEN, time.monotonic() + 1)
    assert len(calls) == 10


def recorded_quarterly_pages(quarter):
    """Build cross-page fixtures matching the recorded 2027-Q1 and 2026-Q4 ranking shapes."""
    ids = ("p1", "p2", "p3")
    page = {"total": len(ids), "next_page_token": None}
    pages = sample()
    pages["cockpit"]["data"]["today"] = {
        "items": [{"persona_id": p} for p in ids],
        "summary": {"persona_count": len(ids)},
    }
    pages["fleet"]["page_info"] = dict(page)
    pages["fleet"]["data"]["items"] = [
        {"persona_id": p, "persona_purpose": "trading", "data_scope": "regular",
         "archived": False, "state": "paper_owner"}
        for p in ids
    ]
    pages["fleet"]["data"]["summary"].update(
        total_personas=len(ids),
        by_lifecycle_state={"paper_owner": len(ids)},
        population={
            "authorized_total": 5,
            "archived_total": 1,
            "active_total": 4,
            "by_purpose": {"trading": 4, "advisory_assistant": 1},
        },
    )
    pages["pulse"]["data"]["summary"].update(
        operator_scope={"status": "verified", "persona_count": len(ids), "runtime_count": len(ids)},
        runtime_count=len(ids),
    )
    pages["pulse"]["data"]["runtime_rows"] = [
        {"persona_id": p, "runtime_id": "runtime-" + p, "pnl_currency": "TWD",
         "telemetry_summary": {"metrics": {"pnl": amount}}}
        for p, amount in zip(ids, [102.05, -2.04, 0.0])
    ]
    pages["personas"]["page_info"] = {
        "total": 5, "next_page_token": None, "canonical_total": 5, "filtered_total": 5,
    }
    pages["personas"]["items"] = [
        {"id": p, "state": "paper_owner", "personaPurpose": "trading", "listScope": "current"}
        for p in ids
    ] + [
        {"id": "old", "state": "retired", "personaPurpose": "trading", "listScope": "test"},
        {"id": "helper", "state": "consultable", "personaPurpose": "advisory_assistant", "listScope": "current"},
    ]
    if quarter == "2027-Q1":
        items = [
            {
                "persona_id": p,
                "rank": None,
                "eligible": False,
                "evidence_refs": [],
                "pnl": 16661.592196,
                "return_on_capital": 0.016661592196,
                "metrics": {
                    "pnl": None,
                    "pnl_return": None,
                    "pnl_return_status": "unknown",
                    "pnl_return_reason": "missing_quarter_series",
                    "drawdown": None,
                    "drawdown_status": "unknown",
                    "drawdown_reason": "missing_quarter_series",
                    "telemetry_coverage_count": 0,
                },
            }
            for p in ids
        ]
        summary = {
            "quarter": "2027-Q1",
            "persona_count": len(ids),
            "ranked_count": 0,
            "top_persona_id": None,
            "evidence_ref_count": 0,
        }
    elif quarter == "2026-Q4":
        ref_counts = (23, 16, 16)
        items = [
            {
                "persona_id": p,
                "rank": rank,
                "eligible": True,
                "evidence_refs": [
                    {"ref_id": f"telemetry-event:{quarter}-{p}-{i}"}
                    for i in range(ref_count)
                ],
                "pnl": pnl_val,
                "return_on_capital": pnl_val / 1000000.0,
                "metrics": {
                    "pnl": pnl_val,
                    "pnl_return": pnl_val / 1000000.0,
                    "pnl_return_status": "known",
                    "pnl_return_reason": None,
                    "drawdown": -0.01,
                    "drawdown_status": "known",
                    "drawdown_reason": None,
                    "telemetry_coverage_count": ref_count,
                },
            }
            for rank, (p, ref_count, pnl_val) in enumerate(
                zip(ids, ref_counts, (16661.592196, 8234.12, 3102.5)), start=1
            )
        ]
        summary = {
            "quarter": "2026-Q4",
            "persona_count": len(ids),
            "ranked_count": len(ids),
            "top_persona_id": ids[0],
            "evidence_ref_count": 0,
        }
    else:
        raise ValueError(f"unexpected quarter fixture: {quarter}")
    pages["ranking"] = {
        "page_info": dict(page),
        "data": {
            "quarter": quarter,
            "summary": summary,
            "evidence_refs": [],
            "items": items,
        },
    }
    return pages


def test_recorded_2027_q1_empty_new_quarter_passes_http():
    pages = recorded_quarterly_pages("2027-Q1")
    assert all(item["pnl"] == 16661.592196 for item in pages["ranking"]["data"]["items"])
    report, _ = run_http(pages)
    assert report["status"] == "passed"
    assert report["failures"] == []
    assert set(report) == {"status", "failures", "warnings", "seconds"}


@pytest.mark.parametrize("public_refs", [[], [{"ref_id": "quarter-public-ref"}]])
def test_recorded_2026_q4_ranked_shape_passes_http(public_refs):
    pages = recorded_quarterly_pages("2026-Q4")
    pages["ranking"]["data"]["evidence_refs"] = public_refs
    pages["ranking"]["data"]["summary"]["evidence_ref_count"] = len(public_refs)
    report, _ = run_http(pages)
    assert report["status"] == "passed"
    assert report["failures"] == []


def test_recorded_2026_q4_nonempty_evidence_preserved_without_rank_schema_gate():
    pages = recorded_quarterly_pages("2026-Q4")
    del pages["ranking"]["data"]["items"][0]["rank"]
    assert probe.validate(pages) == []

    bad_ref = copy.deepcopy(pages)
    bad_ref["ranking"]["data"]["items"][0]["evidence_refs"][0]["ref_id"] = "  "
    assert probe.validate(bad_ref) == ["ranking_evidence"]

    for bad_rank in (0, "1"):
        non_std = recorded_quarterly_pages("2026-Q4")
        non_std["ranking"]["data"]["items"][0]["rank"] = bad_rank
        assert probe.validate(non_std) == []

    all_rankless = recorded_quarterly_pages("2026-Q4")
    for item in all_rankless["ranking"]["data"]["items"]:
        del item["rank"]
    del all_rankless["ranking"]["data"]["summary"]["ranked_count"]
    del all_rankless["ranking"]["data"]["summary"]["top_persona_id"]
    assert probe.validate(all_rankless) == []


@pytest.mark.parametrize("clear_metrics", [False, True])
def test_ranked_row_with_empty_evidence_fails(clear_metrics):
    pages = recorded_quarterly_pages("2026-Q4")
    row = pages["ranking"]["data"]["items"][0]
    row["evidence_refs"] = []
    if clear_metrics:
        row["metrics"]["pnl"] = None
        row["metrics"]["pnl_return_reason"] = "missing_quarter_series"
    assert probe.validate(pages) == ["ranking_evidence"]


_DELETE = object()


def _apply_item_mutation(item, key, value):
    if "." in key:
        parent, child = key.split(".", 1)
        if value is _DELETE:
            item[parent].pop(child, None)
        else:
            item[parent][child] = value
    elif value is _DELETE:
        item.pop(key, None)
    else:
        item[key] = value


@pytest.mark.parametrize("field,value", [
    ("metrics.pnl_return_reason", "missing_quarter_opening_equity"),
    ("metrics.pnl_return_reason", "unknown"),
    ("metrics.pnl_return_reason", ""),
    ("metrics.pnl_return_reason", " missing_quarter_series "),
    ("metrics.pnl_return_reason", None),
    ("metrics.pnl_return_reason", _DELETE),
    ("metrics.pnl", 0),
    ("metrics.pnl", 0.0),
    ("metrics.pnl", 16661.592196),
    ("metrics.pnl", ""),
    ("metrics.pnl", _DELETE),
    ("metrics", None),
    ("metrics", []),
    ("metrics", _DELETE),
    ("rank", _DELETE),
    ("rank", 0),
    ("rank", False),
    ("rank", True),
    ("rank", "1"),
])
def test_unranked_empty_evidence_requires_exact_missing_quarter_series(field, value):
    pages = recorded_quarterly_pages("2027-Q1")
    _apply_item_mutation(pages["ranking"]["data"]["items"][0], field, value)
    assert probe.validate(pages) == ["ranking_evidence"]


@pytest.mark.parametrize("with_evidence", [False, True])
@pytest.mark.parametrize("field,value", [
    ("ranked_count", 1),
    ("ranked_count", None),
    ("ranked_count", False),
    ("ranked_count", _DELETE),
    ("top_persona_id", "p1"),
    ("top_persona_id", ""),
    ("top_persona_id", _DELETE),
])
def test_no_ranked_rows_requires_zero_ranked_count_and_null_top(with_evidence, field, value):
    pages = recorded_quarterly_pages("2027-Q1")
    if with_evidence:
        for item in pages["ranking"]["data"]["items"]:
            item["evidence_refs"] = [{"ref_id": "telemetry-summary:" + item["persona_id"]}]
    summary = pages["ranking"]["data"]["summary"]
    if value is _DELETE:
        del summary[field]
    else:
        summary[field] = value
    assert probe.validate(pages) == ["ranking_evidence"]


def test_post_first_session_mixed_quarter_and_evidence_checks():
    pages = recorded_quarterly_pages("2027-Q1")
    first = pages["ranking"]["data"]["items"][0]
    first.update(
        rank=1,
        eligible=True,
        evidence_refs=[{"ref_id": "telemetry-event:2027-Q1-p1-0"}],
    )
    first["metrics"].update(
        pnl=120.5,
        pnl_return=0.0001205,
        pnl_return_status="known",
        pnl_return_reason=None,
        drawdown_reason=None,
        telemetry_coverage_count=1,
    )
    pages["ranking"]["data"]["summary"].update(ranked_count=1, top_persona_id="p1")
    assert probe.validate(pages) == []

    bad_ref = copy.deepcopy(pages)
    bad_ref["ranking"]["data"]["items"][0]["evidence_refs"][0]["ref_id"] = "   "
    assert probe.validate(bad_ref) == ["ranking_evidence"]

    bad_public = copy.deepcopy(pages)
    bad_public["ranking"]["data"]["evidence_refs"] = [{"ref_id": "public-1"}]
    bad_public["ranking"]["data"]["summary"]["evidence_ref_count"] = 0
    assert probe.validate(bad_public) == ["ranking_evidence"]


@pytest.mark.parametrize("bad_ranked_count", [False, True])
def test_cli_2027_q1_exit_codes_and_output_schema(bad_ranked_count):
    pages = recorded_quarterly_pages("2027-Q1")
    if bad_ranked_count:
        pages["ranking"]["data"]["summary"]["ranked_count"] = 1
    with serve(pages) as (url, _):
        result = subprocess.run(
            [sys.executable, str(Path(probe.__file__))],
            capture_output=True,
            text=True,
            env={**ENV, "ACCEPTANCE_BFF_URL": url},
            timeout=15,
        )
    assert result.returncode == int(bad_ranked_count)
    assert not result.stderr
    report = json.loads(result.stdout)
    assert set(report) == {"status", "failures", "warnings", "seconds"}
    if bad_ranked_count:
        assert report["status"] == "failed" and "ranking_evidence" in report["failures"]
    else:
        assert report["status"] == "passed" and report["failures"] == []
