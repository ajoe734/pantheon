"""The state-mode entry that runs both owner recount verifiers, on isolated data only.

A loopback server plays the BFF, the Evolution owner and the Postmortems owner; the
research owner arrives as an export file. Every case goes through
dev_acceptance_stage.run_state, the path of ``dev_acceptance_stage.py state``.
"""
from __future__ import annotations

import base64
import functools
import json
import os
import shutil
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from scripts import dev_acceptance_stage as stage

REPO = Path(__file__).resolve().parents[1]
PROBE_ID = "probe:evolution-research-owner-readback"
ITEMS = ("AC1", "AC2", "AC3", "AC4", "AC6")
SHA_FE = "f" * 40
SECRET = "viewer-secret-value"
OWNER_TOKEN = "owner-token-value"


# The samples belong to the two verifier test modules. A child process builds them, so their
# imports never enter this process and disturb conftest.py's per-file module isolation.
SAMPLES = """
import json
from scripts import test_verify_evolution_owner_recount as e, test_verify_research_alpha_owner_reads as r
print(json.dumps({"evo": e._positive_snapshot(), "research": r.sample(), "documents": r.document_sample(), "tenant": e.TENANT,
                  "stamps": [e.NOW_STR, e.EVAL_AT_STR, e.DEC_CREATED_STR, r.NOW, r.TENANT]}))
"""


@functools.lru_cache(maxsize=None)
def _samples() -> str:
    return subprocess.run([sys.executable, "-c", SAMPLES], cwd=REPO, check=True,
                          capture_output=True, text=True).stdout.splitlines()[-1]


def _stamp(delta_seconds: int = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=delta_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _retime(value, mapping):
    text = json.dumps(value)
    for old, new in mapping.items():
        text = text.replace(old, new)
    return json.loads(text)


class World:
    """Mutable isolated data for one run."""

    def __init__(self):
        now = _stamp()
        samples = json.loads(_samples())
        now_str, eval_at, created_at, research_now, research_tenant = samples["stamps"]
        self.tenant = samples["tenant"]
        self.evo = _retime(samples["evo"], {now_str: now, eval_at: _stamp(60), created_at: _stamp(120)})
        # The later run's updated_at stays later than the rest, as in the sample.
        self.research = _retime(samples["research"], {"2026-12-01T00:00:01Z": _stamp(-1), research_now: now,
                                                      f'"{research_tenant}"': f'"{self.tenant}"'})
        items = [row for page in self.research["research_pages"] for row in page["body"]["items"]]
        page = self.research["research_pages"][0]["body"]
        page.update(items=items, data=items, tasks=items, next_page_token=None,
                    page_info={"page_size": 200, "total": len(items), "next_page_token": None})
        alpha = self.research["alpha_pages"][0]["body"]
        cards = [row for one in self.research["alpha_pages"] for row in one["body"]["items"]]
        alpha.update(items=cards, page_info={"page": 1, "page_size": 100, "total": len(cards), "next_page_token": None})
        alpha["data"]["items"] = cards
        self.research_page, self.alpha_page = page, alpha
        self.status: dict[str, int] = {}  # path -> answer this status instead of 200
        self.calls: list[tuple[str, str]] = []
        self.backend_sha = "b" * 40

    def export(self, path: Path) -> Path:
        # A BFF section smuggled into the export must be ignored.
        document = {k: self.research[k] for k in ("tasks", "runs", "entries", "personas") if k in self.research}
        document["research_pages"] = self.research["research_pages"]
        path.write_text(json.dumps(document), encoding="utf-8")
        return path

    def _merged(self, key: str, field: str):
        return [row for page in self.evo[key] for row in page[field]]

    def answer(self, path: str, query: dict):
        evo, meta = self.evo, {"snapshot_at": _stamp()}
        single = {"next_page_token": None}
        if path == "/deployment.json":
            return {"frontendSha": SHA_FE, "bffCommit": self.backend_sha}
        if path == "/bff/version":
            return {"source_commit_sha": self.backend_sha}
        if path == "/bff/research-tasks":
            return self.research_page
        if path.startswith("/bff/research-tasks/"):
            tid = path.rsplit("/", 1)[1]
            return next(c["body"] for c in self.research["details"] if c["request"]["task_id"] == tid)
        if path == "/bff/alpha-factory":
            return self.alpha_page
        if path == "/bff/management/evolution-journal":
            return evo["bff_journal"]
        if path == "/api/v1/evolution-decisions":
            rows = self._merged("bff_decisions_pages", "items")
            return {"items": rows, "page_info": {**single, "total": len(rows)}, "meta": meta}
        if path == "/bff/evolution-programs":
            first = evo["bff_programs_pages"][0]
            return {"items": self._merged("bff_programs_pages", "items"), "page_info": single, "meta": first["meta"]}
        if path == "/api/v1/postmortems":
            rows = self._merged("postmortem_drafts_pages", "data")
            return {"data": rows, "page_info": {**single, "total": len(rows), "page_size": 200},
                    "meta": evo["postmortem_drafts_pages"][0]["meta"]}
        if path.startswith("/api/v1/incidents/"):
            return evo["incidents"][path.rsplit("/", 1)[1]]
        if path in ("/bff/management/evolution-qualification", "/evo/api/evolution/program-qualification"):
            bff = path.startswith("/bff")
            key = "bff_qualification_pages" if bff else "owner_qualification_pages"
            pages = [p["data"] if bff else p for p in evo[key]]
            body = {**pages[0], "items": [r for p in pages for r in p["items"]], "limit": 200, "offset": 0}
            return {"data": body, "meta": meta} if bff else body
        if path == "/evo/api/evolution/proposals":
            return evo["owner_decisions"]
        if path == "/evo/api/evolution/programs":
            return evo["owner_programs"]
        if path == "/pm/api/postmortems":
            rows = self._merged("owner_postmortem_drafts_pages", "items")
            return {"items": rows, "total": len(rows), "page_info": {**single, "total": len(rows), "page_size": 200}}
        raise KeyError(path)


@pytest.fixture
def served():
    world = World()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code, body):
            raw = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            world.calls.append(("POST", self.path))
            self.rfile.read(int(self.headers["Content-Length"]))
            claims = base64.urlsafe_b64encode(json.dumps({"tenant_id": world.tenant}).encode()).decode().rstrip("=")
            self._send(200, {"access_token": f"h.{claims}.s"})

        def do_GET(self):
            url = urlsplit(self.path)
            world.calls.append(("GET", url.path))
            code = world.status.get(url.path, 200)
            if code >= 300:
                return self._send(code, {"error": "private-response-body"})
            try:
                self._send(code, world.answer(url.path, parse_qs(url.query)))
            except (KeyError, StopIteration):
                self._send(404, {})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield world, f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def _env(url: str, world: World, tmp_path: Path, *, evolution=True, postmortems=True, research=True) -> dict:
    env = {"PATH": os.environ["PATH"], "NO_PROXY": "127.0.0.1", "ACCEPTANCE_VIEWER_CLIENT_ID": "viewer",
           "ACCEPTANCE_BACKEND_SHA": world.backend_sha, "ACCEPTANCE_FRONTEND_SHA": SHA_FE,
           "ACCEPTANCE_VIEWER_CLIENT_SECRET": SECRET}
    if evolution:
        env.update(EVOLUTION_RECOUNT_OWNER_URL=f"{url}/evo", EVOLUTION_RECOUNT_OWNER_TOKEN=OWNER_TOKEN)
    if postmortems:
        env.update(EVOLUTION_RECOUNT_POSTMORTEMS_URL=f"{url}/pm", EVOLUTION_RECOUNT_POSTMORTEMS_TOKEN=OWNER_TOKEN)
    if research:
        env["RESEARCH_ALPHA_OWNER_EXPORT"] = str(world.export(tmp_path / "owner.json"))
    return env


def _state_entries(dirs=None):
    state = stage.load_state_probes(REPO / stage.STATE_PROBES_PATH)
    probes = stage.discover_probes_in(dirs or [REPO / d for d in stage.DEFAULT_PROBE_DIRS])
    return stage.split_probes(probes, state)


def _run(url: str, env: dict):
    probe = [p for p in _state_entries()[1] if p["id"] == PROBE_ID]
    # The loopback pair serves the fixture's own probe. A real cross-revision git
    # extraction is exercised separately in test_served_revision_supplies_the_probe_and_its_verifiers.
    outcome = stage.run_state(state_probes=[], fe_url=url, bff_url=url, base_env=env,
                              resolve_probes=lambda sha: (probe, {}, {"probeRevision": sha}))
    row = next(r for r in outcome["results"] if r["id"] == PROBE_ID)
    assert len(row["detail"]) < stage.DETAIL_LIMIT
    return outcome, row, json.loads(row["detail"])


def _statuses(report):
    return {name: report["items"][name]["status"] for name in ITEMS}


@pytest.mark.parametrize("key,value,reason", [
    ("ACCEPTANCE_BACKEND_SHA", "", "input_pair_missing"),
    ("ACCEPTANCE_BACKEND_SHA", "c" * 40, "input_pair_mismatch"),
    ("ACCEPTANCE_FRONTEND_SHA", "a" * 40, "input_pair_mismatch"),
])
def test_unbound_inputs_never_reach_owner_reads(served, tmp_path, key, value, reason):
    world, url = served
    env = _env(url, world, tmp_path)
    outcome, row, report = _run(url, {**env, key: value})
    assert (outcome["status"], row["exit_code"], row["reason"]) == ("failed", 1, reason)
    assert _statuses(report) == dict.fromkeys(ITEMS, "missing")
    assert set(report["needs"]) == {"evolution_owner", "postmortem_owner", "research_export"}
    assert not any(path.startswith(("/evo/", "/pm/", "/bff/research-tasks/")) for _, path in world.calls)


def test_formal_state_entry_is_the_only_caller_and_release_mode_never_runs_it():
    release, state = _state_entries()
    assert PROBE_ID not in {p["id"] for p in release}
    entry = next(p for p in state if p["id"] == PROBE_ID)
    assert entry["executable"] and entry["owner"] == "EVOLUTION-RESEARCH-HOSTED-ACCEPT-20261104"
    for verifier in ("verify_evolution_owner_recount", "verify_research_alpha_owner_reads"):
        callers = [p["id"] for p in release + state if verifier in p["path"].read_text(encoding="utf-8")]
        assert callers == [PROBE_ID]


def test_complete_non_empty_data_passes_every_item_with_get_only(served, tmp_path):
    world, url = served
    outcome, row, report = _run(url, _env(url, world, tmp_path))
    assert _statuses(report) == dict.fromkeys(ITEMS, "passed"), report
    assert (outcome["status"], row["exit_code"]) == ("passed", 0)
    assert report["items"]["AC1"]["counts"]["visible_tasks"] == 2
    assert report["items"]["AC2"]["counts"]["replicated"] == 1
    assert report["items"]["AC3"]["counts"]["auto_total"] == 7
    assert report["items"]["AC4"]["counts"] == {"evaluated": 6, "qualified": 1, "drafted": 1}
    assert report["items"]["AC6"]["counts"]["unqualified"] == 0
    assert [c for c in world.calls if c[0] == "POST"] == [("POST", "/bff/auth/dev-login")]
    assert report["requests"] == len([c for c in world.calls if c[0] == "GET"]) - 4  # stage identity reads
    for private in (SECRET, OWNER_TOKEN, "dec-qual-1", "prog-auto-1", "approval"):
        assert private not in row["detail"]


def test_viewer_alone_reports_each_missing_owner_source_and_never_passes(served, tmp_path):
    world, url = served
    outcome, row, report = _run(url, _env(url, world, tmp_path, evolution=False, postmortems=False, research=False))
    assert _statuses(report) == dict.fromkeys(ITEMS, "missing"), report
    assert (outcome["status"], row["exit_code"]) == ("failed", 1)
    assert set(report["needs"]) == {"evolution_owner", "postmortem_owner", "research_export"}
    assert report["items"]["AC1"]["counts"] == {"bff_listed": 2}
    assert report["items"]["AC3"]["needs"] == ["evolution_owner", "postmortem_owner"]
    assert not any(path.startswith(("/evo/", "/pm/", "/bff/research-tasks/")) for _, path in world.calls)


@pytest.mark.parametrize("missing", ["evolution", "postmortems"])
def test_one_missing_owner_holds_back_the_evolution_items(served, tmp_path, missing):
    world, url = served
    _, row, report = _run(url, _env(url, world, tmp_path, **{missing: False}))
    assert _statuses(report) == {"AC1": "passed", "AC2": "passed", "AC3": "missing", "AC4": "missing",
                                 "AC6": "missing"}
    assert row["exit_code"] == 1


@pytest.mark.parametrize("slashed", [("evolution_owner",), ("postmortem_owner",),
                                     ("evolution_owner", "postmortem_owner")], ids="+".join)
def test_slash_only_owner_url_is_absent_and_the_bff_never_stands_in(served, tmp_path, slashed):
    world, url = served
    variables = {"evolution_owner": ("EVOLUTION_RECOUNT_OWNER_URL", "/evo/"),
                 "postmortem_owner": ("EVOLUTION_RECOUNT_POSTMORTEMS_URL", "/pm/")}
    env = _env(url, world, tmp_path)
    env.update({variables[need][0]: "/" for need in slashed})
    outcome, row, report = _run(url, env)
    assert (outcome["status"], row["exit_code"]) == ("failed", 1)
    for name in ("AC3", "AC4", "AC6"):
        assert (report["items"][name]["status"], report["items"][name]["needs"]) == ("missing", list(slashed)), report
    assert report["items"]["AC1"]["status"] == report["items"]["AC2"]["status"] == "passed"
    assert not any(path.startswith(variables[need][1]) for need in slashed for _, path in world.calls)


def _lineage_task(world):
    world.research["tasks"]["body"][0].update(
        task_type="rapid_eval", metadata={"dataset_lineage": {"persona_ids": ["persona-absent"]}})


@pytest.mark.parametrize("section,code", [
    ("tasks", "sources"), ("runs", "sources"), ("entries", "sources"),
    ("personas", "personas.missing_lineage"), (None, "personas.missing_lineage"),
], ids=["tasks", "runs", "entries", "personas", "persona_row"])
def test_incomplete_export_is_missing_and_names_the_export(served, tmp_path, section, code):
    world, url = served
    if code == "personas.missing_lineage":
        _lineage_task(world)
    if section:
        del world.research[section]
    _, row, report = _run(url, _env(url, world, tmp_path))
    assert row["exit_code"] == 1
    for name in ("AC1", "AC2"):
        result = report["items"][name]
        assert (result["status"], result["needs"], result["codes"]) == ("missing", ["research_export"], [code]), report
    assert set(report["needs"]) == {"research_export"}


def test_difference_in_exported_data_is_failed_without_needs(served, tmp_path):
    world, url = served
    _empty_replicated(world)
    _, _, report = _run(url, _env(url, world, tmp_path))
    assert report["items"]["AC2"]["status"] == "failed" and "needs" not in report["items"]["AC2"], report
    assert report["needs"] == {}


@pytest.mark.parametrize("path,items", [
    ("/bff/research-tasks", ("AC1", "AC2")),
    ("/bff/alpha-factory", ("AC2",)),
    ("/api/v1/evolution-decisions", ("AC3", "AC4", "AC6")),
])
def test_page_cap_is_missing_and_names_the_viewer(served, tmp_path, path, items):
    world, url = served
    original, pages = world.answer, []

    def endless(requested, query):
        body = original(requested, query)
        if requested != path:
            return body
        pages.append(requested)
        token = str(len(pages) * len(body.get("items") or [1]))
        info = {**body["page_info"], "next_page_token": token, "total": 10_000}
        return {**body, "page_info": info, **({"next_page_token": token} if "next_page_token" in body else {})}

    world.answer = endless
    _, row, report = _run(url, _env(url, world, tmp_path))
    assert row["exit_code"] == 1 and len(pages) == 25
    for name in items:
        assert (report["items"][name]["status"], report["items"][name].get("needs")) == ("missing", ["viewer"]), report


@pytest.mark.parametrize("path,code,items,need", [
    ("/evo/api/evolution/proposals", 403, ("AC3", "AC4", "AC6"), "evolution_owner"),
    ("/pm/api/postmortems", 206, ("AC3", "AC4", "AC6"), "postmortem_owner"),
    ("/bff/management/evolution-journal", 206, ("AC3", "AC4", "AC6"), "viewer"),
    ("/bff/research-tasks", 206, ("AC1", "AC2"), "viewer"),
    ("/bff/alpha-factory", 403, ("AC2",), "viewer"),
])
def test_read_without_http_200_is_missing_and_names_its_source(served, tmp_path, path, code, items, need):
    world, url = served
    world.status[path] = code
    _, row, report = _run(url, _env(url, world, tmp_path))
    assert row["exit_code"] == 1
    for name in ITEMS:
        expected = ("missing", [need]) if name in items else ("passed", None)
        assert (report["items"][name]["status"], report["items"][name].get("needs")) == expected, report
    assert need in report["needs"]
    assert "private-response-body" not in row["detail"]


def test_absent_export_and_denied_viewer_read_are_both_named(served, tmp_path):
    world, url = served
    world.status["/bff/research-tasks"] = 403
    _, _, report = _run(url, _env(url, world, tmp_path, research=False))
    for name in ("AC1", "AC2"):
        assert report["items"][name]["needs"] == ["research_export", "viewer"]
        assert report["items"][name]["codes"] == ["http_403"]


def test_record_ids_never_leave_in_diagnostic_codes(served, tmp_path):
    world, url = served
    world.evo = _retime(world.evo, {"dec-thresh-fail-2": "TestRecordAlice"})
    changed = 0
    for key in ("owner_qualification_pages", "bff_qualification_pages"):
        for page in world.evo[key]:
            for entry in page.get("data", page)["items"]:
                if "TestRecordAlice" in json.dumps(entry):
                    entry["first_failing_criterion"] = "real_threshold_signal"
                    changed += 1
    assert changed >= 2
    _, row, report = _run(url, _env(url, world, tmp_path))
    assert report["items"]["AC4"]["status"] == "failed", report
    assert "qualification_row_mismatch" in report["items"]["AC4"]["codes"]
    assert "TestRecordAlice" not in row["detail"]


def test_viewer_login_variables_missing(served, tmp_path):
    world, url = served
    env = _env(url, world, tmp_path)
    del env["ACCEPTANCE_VIEWER_CLIENT_SECRET"]
    _, row, report = _run(url, env)
    assert _statuses(report) == dict.fromkeys(ITEMS, "missing")
    assert row["exit_code"] == 1 and not any(path.startswith("/bff/r") for _, path in world.calls)


def _cross_tenant_export(world):
    world.research["tasks"]["tenant_id"] = "tenant-other"


def _cross_tenant_owner(world):
    world.evo["owner_decisions"][0]["tenant_id"] = "tenant-other"


def _truncated_research(world):
    world.research_page["items"].pop()


def _truncated_journal(world):
    world.evo["bff_journal"]["page_info"]["next_page_token"] = "more"


def _empty_replicated(world):
    for row in world.research["entries"]["body"]:
        row["queue_status"] = None


def _empty_decisions(world):
    world.evo["owner_decisions"].clear()


def _pairing_drift(world):
    world.research_page["items"][0]["latest_run"]["run_id"] = "run-z"


def _stale_export(world):
    for key in ("tasks", "runs", "entries", "personas"):
        world.research[key]["captured_at"] = _stamp(3600)


def _inconsistent_counts(world):
    world.evo["bff_journal"]["data"]["auto_proposal_counts"]["total"] = 19


@pytest.mark.parametrize("change,items", [
    (_cross_tenant_export, ("AC1", "AC2")),
    (_cross_tenant_owner, ("AC3", "AC4", "AC6")),
    (_truncated_research, ("AC1",)),
    (_truncated_journal, ("AC3",)),
    (_empty_replicated, ("AC2",)),
    (_empty_decisions, ("AC3", "AC4", "AC6")),
    (_pairing_drift, ("AC1",)),
    (_stale_export, ("AC1", "AC2")),
    (_inconsistent_counts, ("AC3",)),
], ids=lambda value: getattr(value, "__name__", None))
def test_bad_data_never_passes(served, tmp_path, change, items):
    world, url = served
    change(world)
    outcome, row, report = _run(url, _env(url, world, tmp_path))
    for name in items:
        assert report["items"][name]["status"] != "passed", (name, report)
    assert (outcome["status"], row["exit_code"]) == ("failed", 1)


def test_oversized_differences_stay_under_the_detail_limit(served, tmp_path):
    world, url = served
    for row in world.research_page["items"]:
        row.update(status="x", task_type="x", id="x", run_count=99, created_at="x")
    for name in world.evo["bff_journal"]["data"]["auto_proposal_counts"]:
        world.evo["bff_journal"]["data"]["auto_proposal_counts"][name] = 999
    _, _, report = _run(url, _env(url, world, tmp_path))  # _run asserts the limit and valid JSON
    assert len(report["items"]["AC1"]["codes"]) <= 3 < report["items"]["AC1"]["diffs"]


@pytest.mark.parametrize("export_age,status", [(200, "failed"), (100, "passed")], ids=["over", "within"])
def test_both_verifiers_share_one_observation_window(served, tmp_path, export_age, status):
    """Each half is inside its own 300 s window; only the two together can exceed it."""
    world, url = served
    for key in ("tasks", "runs", "entries", "personas"):
        world.research[key]["captured_at"] = _stamp(export_age)
    original = world.answer

    def later(path, query):
        body = original(path, query)
        return {**body, "meta": {"snapshot_at": _stamp(-150)}} if path == "/api/v1/evolution-decisions" else body

    world.answer = later
    _, row, report = _run(url, _env(url, world, tmp_path))
    assert _statuses(report) == dict.fromkeys(ITEMS, status), report
    assert row["exit_code"] == (0 if status == "passed" else 1)
    for name in ITEMS:
        assert report["items"][name].get("codes") == (None if status == "passed" else ["shared_window"]), report


@pytest.mark.parametrize("section,items", [
    ("tasks", ("AC1", "AC2")), ("runs", ("AC1", "AC2")), ("personas", ("AC1", "AC2")), ("entries", ("AC2",)),
])
def test_denied_owner_read_in_the_export_is_missing(served, tmp_path, section, items):
    world, url = served
    world.research[section]["http_status"] = 403
    _, row, report = _run(url, _env(url, world, tmp_path))
    assert row["exit_code"] == 1
    for name in ITEMS:
        expected = ("missing", ["research_export"]) if name in items else ("passed", None)
        assert (report["items"][name]["status"], report["items"][name].get("needs")) == expected, report


def test_denied_owner_read_keeps_a_read_data_difference_failed(served, tmp_path):
    world, url = served
    world.research["entries"]["http_status"] = 403
    _pairing_drift(world)
    _, _, report = _run(url, _env(url, world, tmp_path))
    assert report["items"]["AC1"]["status"] == "failed" and "needs" not in report["items"]["AC1"], report
    assert report["items"]["AC2"]["status"] == "missing", report


def _answer_with(world, target, change):
    original = world.answer

    def answer(path, query):
        body = original(path, query)
        return change(json.loads(json.dumps(body))) if path == target else body

    world.answer = answer


@pytest.mark.parametrize("path,need", [
    ("/evo/api/evolution/proposals", "evolution_owner"),
    ("/evo/api/evolution/programs", "evolution_owner"),
    ("/evo/api/evolution/program-qualification", "evolution_owner"),
    ("/pm/api/postmortems", "postmortem_owner"),
    ("/bff/management/evolution-journal", "viewer"),
    ("/bff/management/evolution-qualification", "viewer"),
    ("/bff/evolution-programs", "viewer"),
    ("/api/v1/postmortems", "viewer"),
])
def test_null_read_is_missing_names_its_source_and_reports_no_counts(served, tmp_path, path, need):
    world, url = served
    _answer_with(world, path, lambda body: None)
    _, row, report = _run(url, _env(url, world, tmp_path))
    assert row["exit_code"] == 1
    for name in ("AC3", "AC4", "AC6"):
        result = report["items"][name]
        assert (result["status"], result.get("needs")) == ("missing", [need]), report
        assert "counts" not in result, report
    assert report["items"]["AC1"]["status"] == report["items"]["AC2"]["status"] == "passed"


def test_unavailable_journal_surface_is_missing_and_names_the_viewer(served, tmp_path):
    world, url = served

    def down(body):
        body.setdefault("meta", {}).setdefault("surfaces", {})["postmortems"] = {"status": "unavailable"}
        return body

    _answer_with(world, "/bff/management/evolution-journal", down)
    _, row, report = _run(url, _env(url, world, tmp_path))
    assert row["exit_code"] == 1
    for name in ("AC3", "AC4", "AC6"):
        result = report["items"][name]
        assert (result["status"], result["needs"]) == ("missing", ["viewer"]), report
        assert "source_unavailable" in result["codes"] and "counts" not in result, report


def _unavailable_research_list(body):
    """The BFF's 200 answer when the Research owner cannot be read."""
    body.update(items=[], data=[], tasks=[], next_page_token=None,
                page_info={"page_size": 200, "total": 0, "next_page_token": None})
    body["meta"]["status"] = body["meta"]["surfaces"]["research_tasks"]["status"] = "unavailable"
    return body


def _unavailable_alpha(surface):
    def change(body):
        body["meta"]["surfaces"][surface]["status"] = "unavailable"
        return body

    return change


@pytest.mark.parametrize("research", [True, False], ids=["export", "viewer_only"])
def test_unavailable_research_list_is_missing_not_an_empty_sample(served, tmp_path, research):
    world, url = served
    _answer_with(world, "/bff/research-tasks", _unavailable_research_list)
    _, row, report = _run(url, _env(url, world, tmp_path, research=research))
    assert row["exit_code"] == 1
    needs = ["viewer"] if research else ["research_export", "viewer"]
    for name in ("AC1", "AC2"):
        result = report["items"][name]
        assert (result["status"], result["needs"], result["codes"]) == \
            ("missing", needs, ["source_unavailable"]), report
    assert "bff_listed" not in report["items"]["AC1"].get("counts", {})
    assert "viewer" in report["needs"]


@pytest.mark.parametrize("surface", ["alpha_factory", "alpha_factory_runs"])
@pytest.mark.parametrize("research", [True, False], ids=["export", "viewer_only"])
def test_unavailable_alpha_read_holds_back_only_ac2(served, tmp_path, surface, research):
    world, url = served
    _answer_with(world, "/bff/alpha-factory", _unavailable_alpha(surface))
    _, _, report = _run(url, _env(url, world, tmp_path, research=research))
    result = report["items"]["AC2"]
    assert (result["status"], result["codes"]) == ("missing", ["source_unavailable"]), report
    assert "viewer" in result["needs"] and "bff_replicated" not in result.get("counts", {})
    if research:
        assert report["items"]["AC1"]["status"] == "passed", report
    else:
        assert report["items"]["AC1"]["needs"] == ["research_export"], report


def test_unavailable_alpha_read_keeps_a_research_difference_failed(served, tmp_path):
    world, url = served
    _pairing_drift(world)
    _answer_with(world, "/bff/alpha-factory", _unavailable_alpha("alpha_factory"))
    _, _, report = _run(url, _env(url, world, tmp_path))
    assert report["items"]["AC1"]["status"] == "failed" and "needs" not in report["items"]["AC1"], report
    assert report["items"]["AC2"]["status"] == "missing", report


@pytest.mark.parametrize("meta", [
    {"status": "unavailable"}, {"surfaces": {"research_tasks": {"status": "unavailable"}}},
], ids=["meta", "surface"])
@pytest.mark.parametrize("extra", [{}, {"items": None}], ids=["no_items", "null_items"])
@pytest.mark.parametrize("research", [True, False], ids=["export", "viewer_only"])
def test_unavailable_research_list_without_rows_is_missing(served, tmp_path, meta, extra, research):
    world, url = served
    _answer_with(world, "/bff/research-tasks", lambda body: {"meta": meta, **extra})
    _, row, report = _run(url, _env(url, world, tmp_path, research=research))
    assert row["exit_code"] == 1
    needs = ["viewer"] if research else ["research_export", "viewer"]
    for name in ("AC1", "AC2"):
        result = report["items"][name]
        assert (result["status"], result["needs"], result["codes"]) == \
            ("missing", needs, ["source_unavailable"]), report


@pytest.mark.parametrize("drift", [False, True], ids=["normal", "drift"])
@pytest.mark.parametrize("how,code", [("503", "http_503"), ("unavailable", "source_unavailable")])
def test_one_lost_detail_still_reads_the_other_details_and_alpha(served, tmp_path, how, code, drift):
    world, url = served
    if drift:
        world.alpha_page["data"]["counts"]["passes"]["value"] += 1
    path = "/bff/research-tasks/" + world.research_page["items"][0]["task_id"]
    if how == "503":
        world.status[path] = 503
    else:
        _answer_with(world, path, lambda body: {"meta": {"status": "unavailable"}})
    outcome, row, report = _run(url, _env(url, world, tmp_path))
    first, second = report["items"]["AC1"], report["items"]["AC2"]
    assert (first["status"], first["needs"], first["codes"], first.get("diffs")) == \
        ("missing", ["viewer"], [code], 1), report
    assert (second["status"], second.get("needs")) == ("failed" if drift else "passed", None), report
    assert second["counts"]["admission_cards"] == 3, report
    assert sum(p.startswith("/bff/research-tasks/") for _, p in world.calls) == 2
    assert (outcome["status"], row["exit_code"]) == ("failed", 1)


def test_lost_detail_keeps_the_differences_read_in_another_detail(served, tmp_path):
    world, url = served
    first, second = (row["task_id"] for row in world.research_page["items"])
    world.status[f"/bff/research-tasks/{first}"] = 503
    _answer_with(world, f"/bff/research-tasks/{second}",
                 lambda body: {**body, "data": {**body["data"], "status": "drifted"}})
    _, _, report = _run(url, _env(url, world, tmp_path))
    result = report["items"]["AC1"]
    assert result["status"] == "missing" and result["diffs"] > 1, report


def test_truly_empty_research_sample_is_failed_without_needs(served, tmp_path):
    world, url = served
    for key in ("tasks", "runs"):
        world.research[key].update(body=[], total=0)

    def empty(body):
        body.update(items=[], data=[], tasks=[], next_page_token=None,
                    page_info={"page_size": 200, "total": 0, "next_page_token": None})
        return body

    _answer_with(world, "/bff/research-tasks", empty)
    _, _, report = _run(url, _env(url, world, tmp_path))
    result = report["items"]["AC1"]
    assert result["status"] == "failed" and "needs" not in result, report
    assert "research.empty_sample" in result["codes"], report


@pytest.mark.parametrize("path,items", [
    ("/bff/research-tasks", ("AC1", "AC2")), ("/bff/alpha-factory", ("AC2",)),
])
def test_null_research_read_names_the_viewer(served, tmp_path, path, items):
    world, url = served
    _answer_with(world, path, lambda body: None)
    _, _, report = _run(url, _env(url, world, tmp_path))
    for name in items:
        assert (report["items"][name]["status"], report["items"][name]["needs"]) == ("missing", ["viewer"]), report
    if "AC1" not in items:
        assert report["items"]["AC1"]["status"] == "passed", report


def _lose_alpha(world, how):
    if how == "denied":
        world.status["/bff/alpha-factory"] = 403
    elif how == "null":
        _answer_with(world, "/bff/alpha-factory", lambda body: None)
    elif how == "bare_unavailable":
        _answer_with(world, "/bff/alpha-factory", lambda body: {"meta": {"status": "unavailable"}})
    else:  # page_cap
        _answer_with(world, "/bff/alpha-factory", lambda body: {
            **body, "page_info": {**body["page_info"], "next_page_token": "2"}})


@pytest.mark.parametrize("drift,ac1", [(False, "passed"), (True, "failed")], ids=["normal", "drift"])
@pytest.mark.parametrize("how,code", [
    ("denied", "http_403"), ("null", "not_object"), ("bare_unavailable", "source_unavailable"),
    ("page_cap", "page_cap"),
])
def test_lost_alpha_read_still_judges_the_research_details(served, tmp_path, how, code, drift, ac1):
    world, url = served
    if drift:
        _pairing_drift(world)
    _lose_alpha(world, how)
    outcome, row, report = _run(url, _env(url, world, tmp_path))
    first, second = report["items"]["AC1"], report["items"]["AC2"]
    assert (first["status"], first.get("needs")) == (ac1, None), report
    assert first["counts"]["detail_runs"] == 2, report
    assert (second["status"], second["needs"], second["codes"]) == ("missing", ["viewer"], [code]), report
    assert (outcome["status"], row["exit_code"]) == ("failed", 1)
    assert sum(path.startswith("/bff/research-tasks/") for _, path in world.calls) == 2


def test_malformed_alpha_page_fails_ac2_and_not_the_research_item(served, tmp_path):
    world, url = served
    del world.alpha_page["page_info"]
    _, _, report = _run(url, _env(url, world, tmp_path))
    assert report["items"]["AC1"]["status"] == "passed", report
    assert report["items"]["AC2"]["status"] == "failed" and "needs" not in report["items"]["AC2"], report


def test_served_revision_supplies_the_probe_and_its_verifiers(served, tmp_path):
    """Workflow checkout and served backend differ: the served verifiers judge."""
    world, url = served
    git_env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}

    def git(root, *args):
        return subprocess.run(["git", "-C", str(root), *args], check=True, env=git_env,
                              capture_output=True, text=True).stdout.strip()

    origin = tmp_path / "origin"
    for rel in ("acceptance/state_probes.json", "scripts/acceptance/evolution-research-owner-readback",
                "scripts/verify_evolution_owner_recount.py", "scripts/verify_research_alpha_owner_reads.py"):
        (origin / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / rel, origin / rel)
    verifier = origin / "scripts/verify_research_alpha_owner_reads.py"
    text = verifier.read_text(encoding="utf-8")
    marked = text.replace('self.counts["owner_runs"] = len(runs)', 'self.counts["owner_tasks"] = 4242')
    assert marked != text
    verifier.write_text(marked, encoding="utf-8")
    git(origin, "init", "-q", "-b", "dev")
    git(origin, "add", "-A")
    git(origin, "commit", "-qm", "served")
    world.backend_sha = git(origin, "rev-parse", "HEAD")
    verifier.write_text(text, encoding="utf-8")
    git(origin, "commit", "-qam", "newer")
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", "-q", str(origin), str(checkout))

    env = _env(url, world, tmp_path)
    outcome = stage.run_state(
        state_probes=[], fe_url=url, bff_url=url, base_env=env,
        resolve_probes=lambda sha: stage.load_served_probes(sha, repo=checkout, dest=tmp_path / "served"))
    assert outcome["probeSource"] == "served-revision"
    row = next(r for r in outcome["results"] if r["id"] == PROBE_ID)
    assert json.loads(row["detail"])["items"]["AC1"]["counts"]["owner_tasks"] == 4242, row["detail"]


def _documents(world):
    samples = json.loads(_samples())
    now, tenant = samples["stamps"][-2:]
    world.research = _retime(samples["documents"], {
        "2026-12-01T00:00:01Z": world.research["runs"]["body"][0]["updated_at"],
        now: world.research["tasks"]["captured_at"], f'"{tenant}"': f'"{world.tenant}"'})
    world.alpha_page = world.research["alpha_pages"][0]["body"]
    # Same two visible tasks as World. Only hidden manual receipts were added.
    meta = world.research_page["meta"]
    for surface in (meta, meta["surfaces"]["research_tasks"]):
        surface["hidden_non_real_count"] = 8


def _bootstrap(world, url, tmp_path, *, inject=""):
    import importlib.util

    private = _env(url, world, tmp_path)
    export = Path(private.pop("RESEARCH_ALPHA_OWNER_EXPORT")).read_text()
    private["ACCEPTANCE_BFF_URL"] = url
    # Under -S the worker's external dependency venv isn't on sys.path.
    # Supply just its site-packages, never a service source tree or .pth.
    deps = Path(importlib.util.find_spec("fastapi").origin).parents[1]
    bootstrap = stage.OWNER_BOOTSTRAP.replace("/workspace/", str(REPO) + "/")
    bootstrap = bootstrap.replace('    sys.exit(probe["main"](inputs))',
                                  f'    sys.path.append({str(deps)!r})\n'
                                  f'    exec({inject!r}, probe["main"].__globals__)\n'
                                  '    sys.exit(probe["main"](inputs))')
    result = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", bootstrap, world.backend_sha],
                            input=json.dumps([private, export]), env={"GIT_SHA": world.backend_sha},
                            cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert not result.stderr and len(result.stdout) < stage.DETAIL_LIMIT
    assert all(marker not in result.stdout for marker in (SECRET, OWNER_TOKEN, "inner-", "outer-", "doc-0"))
    return result.returncode, json.loads(result.stdout)


CHECK_CONTROL_IO = """
controls = _projection_controls
def _projection_controls(research):
    events = []
    active = True
    def audit(name, args):
        if not active:
            return
        if name.startswith(("socket.", "subprocess.", "sqlite3.connect", "os.mkdir", "os.rename", "os.remove")) or (
                name == "open" and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)):
            events.append(name)
            raise RuntimeError("unexpected control I/O")
    sys.addaudithook(audit)
    counts = controls(research)
    active = False
    assert not events and "services.control_plane.bff.main" not in sys.modules
    return counts
"""


def test_only_served_bootstrap_proves_document_links_and_separate_controls(served, tmp_path):
    world, url = served
    _documents(world)
    _, row, strict = _run(url, _env(url, world, tmp_path))
    assert row["exit_code"] == 1 and strict["items"]["AC2"]["codes"] == ["alpha.empty_sample"]
    requests = [call for call in world.calls if call[1] not in ("/deployment.json", "/bff/version")]
    world.calls.clear()
    code, report = _bootstrap(world, url, tmp_path, inject=CHECK_CONTROL_IO)
    assert code == 0 and _statuses(report) == dict.fromkeys(ITEMS, "passed"), report
    assert world.calls == requests and strict["requests"] == report["requests"]
    assert report["items"]["AC2"]["counts"] == dict(
        entries=4, admission_cards=4, replicated=0, expected_replicated=0,
        live_replicated=0, live_document_checked=4, live_authority_runs=10, live_positive_pending=1,
        control_replicated=2, control_document_checked=5, control_scaffolded=1)


@pytest.mark.parametrize("inject", [
    'def _served_projection(): raise ImportError("private")',
    'p = _served_projection()\np.__file__ = "/unrelated/alpha_factory.py"',
    '_projection_controls = lambda research: None',
    '_projection_controls = lambda research: dict(control_replicated=2, control_document_checked=5, '
    'control_scaffolded=True)',
    'p = _served_projection()\np._gate_passed = lambda gate: False',
    'p = _served_projection()\np._gate_passed = lambda gate: True',
    'p = _served_projection()\np._gate_results = lambda runs: {"inner-authority_only": {"passed": True}}',
    'p = _served_projection()\np._classify_cards = lambda cards, entries, runs: []',
    'p = _served_projection()\np._build_alpha_factory_payload = lambda *a, **kw: {}',
])
def test_served_controls_unavailable_or_incorrect_keep_failure(served, tmp_path, inject):
    world, url = served
    _documents(world)
    code, report = _bootstrap(world, url, tmp_path, inject=inject)
    ac2 = report["items"]["AC2"]
    assert code == 1 and ac2["status"] == "failed" and "alpha.empty_sample" in ac2["codes"], report
    assert "control_replicated" not in ac2["counts"] and report["items"]["AC1"]["status"] == "passed"


@pytest.mark.parametrize("change", [
    "wrong_parent", "missing_receipt", "pending", "duplicate", "foreign", "stale", "omitted",
    "outage", "false_positive", "wrong_lineage", "missing_page", "lost_detail", "wrong_total",
])
def test_served_comparison_cannot_be_replaced_by_controls(served, tmp_path, change):
    world, url = served
    _documents(world)
    snapshot = world.research
    entry = snapshot["entries"]["body"][0]
    board = world.alpha_page["data"]
    card = board["document_checked"][0]
    if change == "wrong_parent":
        snapshot["runs"]["body"][3]["task_id"] = "parent-2"
    elif change == "missing_receipt":
        snapshot["runs"]["body"].pop(3)
        snapshot["runs"]["total"] -= 1
    elif change == "pending":
        entry["queue_status"] = "pending"
    elif change == "duplicate":
        board["document_checked"].append(card)
    elif change == "foreign":
        snapshot["runs"]["body"][3]["parameters"]["tenant_id"] = "other"
    elif change == "stale":
        snapshot["runs"]["captured_at"] = _stamp(301)
    elif change == "omitted":
        board["document_checked"].pop()
    elif change == "outage":
        snapshot["entries"]["http_status"] = 503
    elif change == "false_positive":
        board["replicated"].append(card)
    elif change == "wrong_lineage":
        card["lineage"]["authority_run_ids"] = []
    elif change == "missing_page":
        world.alpha_page["page_info"]["next_page_token"] = "2"
    elif change == "lost_detail":
        world.status["/bff/research-tasks/b"] = 503
    elif change == "wrong_total":
        snapshot["runs"]["total"] -= 1
    code, report = _bootstrap(world, url, tmp_path)
    assert code == 1 and report["items"]["AC2"]["status"] != "passed", report
    assert "control_replicated" not in report["items"]["AC2"].get("counts", {})


@pytest.mark.parametrize("queued", [False, True])
def test_empty_or_scaffold_only_exact_board_never_qualifies(served, tmp_path, queued):
    world, url = served
    _documents(world)
    entries = world.research["entries"]
    board = world.alpha_page["data"]
    cards = board.pop("document_checked")
    board["document_checked"] = []
    if queued:
        for entry, card in zip(entries["body"], cards):
            entry["queue_status"] = card["queue_status"] = "pending"
            card["lane"] = "scaffolded"
            card.pop("document_check_reason")
        board["scaffolded"] = board["lanes"][1]["items"] = cards
        world.alpha_page["items"] = board["items"] = cards
        world.alpha_page["page_info"]["total"] = len(cards)
    else:
        entries.update(body=[], total=0)
    code, report = _bootstrap(world, url, tmp_path)
    ac2 = report["items"]["AC2"]
    assert code == 1 and ac2["status"] == "failed" and ac2["codes"][0] == "alpha.empty_sample", report
    assert ac2["counts"]["admission_cards"] == (4 if queued else 0)
    assert "control_replicated" not in ac2["counts"]
