"""The state-mode entry that runs both owner recount verifiers, on isolated data only.

A loopback server plays the BFF, the Evolution owner and the Postmortems owner; the
research owner arrives as an export file. Every case goes through
dev_acceptance_stage.run_state, the path of ``dev_acceptance_stage.py state``.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from scripts import dev_acceptance_stage as stage
from scripts.test_verify_evolution_owner_recount import (
    DEC_CREATED_STR, EVAL_AT_STR, NOW_STR, TENANT, _positive_snapshot,
)
from scripts.test_verify_research_alpha_owner_reads import NOW as RESEARCH_NOW, TENANT as RESEARCH_TENANT, sample

REPO = Path(__file__).resolve().parents[1]
PROBE_ID = "probe:evolution-research-owner-readback"
ITEMS = ("AC1", "AC2", "AC3", "AC4", "AC6")
SHA_FE = "f" * 40
SECRET = "viewer-secret-value"
OWNER_TOKEN = "owner-token-value"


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
        self.evo = _retime(_positive_snapshot(), {NOW_STR: now, EVAL_AT_STR: _stamp(60), DEC_CREATED_STR: _stamp(120)})
        # The later run's updated_at stays later than the rest, as in the sample.
        self.research = _retime(sample(), {"2026-12-01T00:00:01Z": _stamp(-1), RESEARCH_NOW: now,
                                           f'"{RESEARCH_TENANT}"': f'"{TENANT}"'})
        items = [row for page in self.research["research_pages"] for row in page["body"]["items"]]
        page = self.research["research_pages"][0]["body"]
        page.update(items=items, data=items, tasks=items, next_page_token=None,
                    page_info={"page_size": 200, "total": len(items), "next_page_token": None})
        alpha = self.research["alpha_pages"][0]["body"]
        cards = [row for one in self.research["alpha_pages"] for row in one["body"]["items"]]
        alpha.update(items=cards, page_info={"page": 1, "page_size": 100, "total": len(cards), "next_page_token": None})
        alpha["data"]["items"] = cards
        self.research_page, self.alpha_page = page, alpha
        self.denied: set[str] = set()
        self.calls: list[tuple[str, str]] = []
        self.backend_sha = "b" * 40

    def export(self, path: Path) -> Path:
        # A BFF section smuggled into the export must be ignored.
        document = {k: self.research[k] for k in ("tasks", "runs", "entries", "personas")}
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
            claims = base64.urlsafe_b64encode(json.dumps({"tenant_id": TENANT}).encode()).decode().rstrip("=")
            self._send(200, {"access_token": f"h.{claims}.s"})

        def do_GET(self):
            url = urlsplit(self.path)
            world.calls.append(("GET", url.path))
            if url.path in world.denied:
                return self._send(403, {"error": "private-response-body"})
            try:
                self._send(200, world.answer(url.path, parse_qs(url.query)))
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
    outcome = stage.run_state(state_probes=probe, fe_url=url, bff_url=url, base_env=env)
    row = next(r for r in outcome["results"] if r["id"] == PROBE_ID)
    assert len(row["detail"]) < stage.DETAIL_LIMIT
    return outcome, row, json.loads(row["detail"])


def _statuses(report):
    return {name: report["items"][name]["status"] for name in ITEMS}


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


def test_owner_read_denied_is_missing_without_echoing_the_body(served, tmp_path):
    world, url = served
    world.denied.add("/evo/api/evolution/proposals")
    _, row, report = _run(url, _env(url, world, tmp_path))
    assert {_statuses(report)[n] for n in ("AC3", "AC4", "AC6")} == {"missing"}
    assert "private-response-body" not in row["detail"]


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
