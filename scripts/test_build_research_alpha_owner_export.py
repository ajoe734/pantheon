"""Only synthetic reads. DEV-4's fixture builds the DEV-3 sample in a child process."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from scripts import build_research_alpha_owner_export as builder
from scripts import test_evolution_research_owner_readback as probe
from scripts.test_evolution_research_owner_readback import served  # noqa: F401
from scripts.verify_research_alpha_owner_reads import verify_snapshot


def _raw(snapshot):
    # Start with only the owner facts, restore the rows excluded by DEV-3,
    # and supply independent capture counts. No viewer row enters the input.
    raw = {k: deepcopy(snapshot[k]) for k in ("tasks", "runs", "entries", "personas")}
    for name, capture in raw.items():
        capture["source"] = builder.SOURCES[name]
    tasks = raw["tasks"]
    del tasks["excluded_unscoped_count"]
    tasks.update(total=9, export_total=7)
    tasks["body"].extend([{"task_id": "unscoped", "constraints": {}},
                          {"task_id": "external", "tenant_id": "other"}])
    tasks["body"][0].update(objective="private", title="private")
    tasks["body"][2]["title"] = "  Acceptance Test private"
    tasks["body"][1]["constraints"]["input"] = "private"
    raw["runs"].update(total=4, export_total=3)
    raw["runs"]["body"].append({"run_id": "outside", "task_id": "external"})
    raw["runs"]["body"][0]["metadata"]["replication_gate"]["notes"] = "private"
    raw["runs"]["body"][1].update(tenant_id=None, parameters={"payload": "private"})
    raw["entries"]["body"][0].update(approver="private", last_error="private")
    tenant = tasks["tenant_id"]
    raw["personas"]["body"] = [
        dict(tenant_id=tenant, persona_id="probe",
             metadata={"display_name": "Pantheon Dev Paper Release private Attempt 2"}),
        dict(tenant_id=tenant, persona_id="test", display_name="private", metadata={"is_test": True}),
    ]
    return raw


@pytest.fixture
def snapshot():
    sample = json.loads(probe._samples())["research"]
    return probe._retime(sample, {"2026-12-01T00:00:01Z": probe._stamp(1),
                                  "2026-12-01T00:00:00Z": probe._stamp(2)})


@pytest.fixture
def raw(snapshot):
    return _raw(snapshot)


def _cli(raw, cwd, *, authorized=True):
    cmd = [sys.executable, str(Path(builder.__file__).resolve()), "--tenant-id", raw["tasks"]["tenant_id"]]
    if authorized:
        cmd.append("--authorized")
    return subprocess.run(cmd, input=json.dumps(raw), text=True, cwd=cwd, timeout=35, capture_output=True,
                          env={"BFF_DATA_DIR": str(cwd / "unused")})


def test_formal_probe_without_then_with_stdout_on_the_same_reads(served, tmp_path):
    world, url = served
    env = probe._env(url, world, tmp_path, research=False)
    _, row, before = probe._run(url, env)
    assert row["exit_code"] == 1
    for name in ("AC1", "AC2"):
        assert before["items"][name]["status"] == "missing"
        assert before["items"][name]["needs"] == ["research_export"]
    result = _cli(_raw(world.research), tmp_path)
    assert result.returncode == 0, result.stderr
    assert not list(tmp_path.iterdir())
    assert "private" not in result.stdout and "outside" not in result.stdout
    path = tmp_path / "owner.json"
    path.write_text(result.stdout, encoding="utf-8")
    env["RESEARCH_ALPHA_OWNER_EXPORT"] = str(path)
    _, row, after = probe._run(url, env)
    assert row["exit_code"] == 0, after
    ac1, ac2 = (after["items"][k] for k in ("AC1", "AC2"))
    assert ac1["status"] == ac2["status"] == "passed"
    assert ac1["counts"] == dict(owner_tasks=7, visible_tasks=2, visible_runs=2, listed=2, detail_runs=2)
    assert ac2["counts"] == dict(entries=3, expected_replicated=1, replicated=1, admission_cards=3)


def test_two_pages_match_without_changing_raw_inputs(raw, snapshot):
    tenant = raw["tasks"]["tenant_id"]
    raw["runs"]["captured_at"] = probe._stamp(10)
    original = deepcopy(raw)
    out = builder.build_export(raw, tenant)
    assert raw == original
    assert set(out) == {"tasks", "runs", "entries", "personas"}
    for name, section in out.items():
        assert section["captured_at"] == raw[name]["captured_at"]
        assert section["http_status"] == raw[name]["http_status"]
    assert out["personas"] == snapshot["personas"]
    assert out["entries"] == snapshot["entries"]
    assert "tenant_id" not in out["runs"]["body"][1]
    report = verify_snapshot({**snapshot, **out}, tenant)
    assert report["passed"], report
    counts = report["counts"]
    assert counts["research_pages"] == counts["alpha_pages"] == 2
    assert counts["excluded_unscoped"] == counts["alpha_runs_used"] == 1
    assert counts["hidden"] == 4


@pytest.mark.parametrize("section", ["tasks", "runs", "entries", "personas"])
@pytest.mark.parametrize("field,value", [
    ("total", None), ("total", 1), ("total", True), ("tenant_id", "other"),
    ("request", {"limit": 200}), ("next_cursor", "more"), ("body", {"items": []}),
    ("captured_at", "2001-01-01T00:00:00Z"), ("captured_at", None), ("http_status", 403),
    ("source", "/bff/research-tasks"),
])
def test_incomplete_or_unproven_read(raw, section, field, value):
    if value is None:
        del raw[section][field]
    else:
        raw[section][field] = value
    with pytest.raises(ValueError):
        builder.build_export(raw, "tenant-a")


@pytest.mark.parametrize("section", ["tasks", "runs", "entries", "personas"])
def test_absent_or_empty_source(raw, section):
    capture = raw.pop(section)
    with pytest.raises(ValueError):
        builder.build_export(raw, "tenant-a")
    capture.update(body=[], total=0)
    if "export_total" in capture:
        capture["export_total"] = 0
    raw[section] = capture
    with pytest.raises(ValueError):
        builder.build_export(raw, "tenant-a")


@pytest.mark.parametrize("section,index,changes", [
    ("tasks", -1, {"task_id": "b"}), ("tasks", -2, {"task_id": "b"}),
    ("tasks", 0, {"constraints": {"tenant_id": "other"}}),
    ("tasks", 0, {"id": "conflict"}), ("tasks", 0, {"latest_run": None}),
    ("runs", 1, {"task_id": "unknown"}), ("runs", 1, {"task_id": "unscoped"}),
    ("runs", 1, {"tenant_id": "other"}), ("runs", 1, {"parameters": {"tenant_id": "other"}}),
    ("runs", -1, {"tenant_id": "tenant-a"}), ("runs", -1, {"run_id": "run-b"}),
    ("entries", 0, {"tenant_id": "other"}), ("entries", 1, {"strategy_spec_id": "spec:x:y"}),
    ("personas", 0, {"tenant_id": "other"}), ("personas", 1, {"persona_id": "different"}),
])
def test_ambiguous_or_wrong_owner(raw, section, index, changes):
    raw[section]["body"][index].update(changes)
    with pytest.raises(ValueError):
        builder.build_export(raw, "tenant-a")


@pytest.mark.parametrize("section", ["tasks", "runs"])
def test_export_total_must_be_supplied_and_match_selected_rows(raw, section):
    raw[section]["export_total"] -= 1
    with pytest.raises(ValueError):
        builder.build_export(raw, "tenant-a")
    del raw[section]["export_total"]
    with pytest.raises(ValueError):
        builder.build_export(raw, "tenant-a")


def test_complete_entries_and_lineage(raw):
    entry = raw["entries"]["body"][0]
    entry.update(replication_gate={"passed": True, "notes": "private"}, authority_run_ids=[])
    run = raw["runs"]["body"][0]
    run["metadata"]["dataset_lineage"] = {"persona_id": "regular", "notes": "private"}
    with pytest.raises(ValueError, match="missing_lineage"):
        builder.build_export(raw, "tenant-a")
    raw["personas"]["total"] += 1
    raw["personas"]["body"].append(dict(id="regular", tenant_id="tenant-a", data_scope="regular"))
    out = builder.build_export(raw, "tenant-a")
    assert out["entries"]["body"][0]["authority_run_ids"] == []
    assert out["entries"]["body"][0]["replication_gate"] == {"passed": True}
    assert out["runs"]["body"][0]["metadata"]["dataset_lineage"] == {"persona_id": "regular"}
    del entry["authority_run_ids"]
    with pytest.raises(ValueError):
        builder.build_export(raw, "tenant-a")


def test_optional_directory_and_fallback_ids(raw):
    del raw["personas"]
    task = raw["tasks"]["body"][6]
    del task["dataset_lineage"]
    task["id"] = task.pop("task_id")
    run = raw["runs"]["body"][1]
    run["id"] = run.pop("run_id")
    out = builder.build_export(raw, "tenant-a")
    assert "personas" not in out
    assert "task_id" not in out["tasks"]["body"][6]
    assert "run_id" not in out["runs"]["body"][1]


def test_cli_rejects_unconfirmed_or_invalid_without_partial_output(raw, tmp_path):
    denied = _cli(raw, tmp_path, authorized=False)
    assert denied.returncode and not denied.stdout
    raw["runs"]["body"][1]["task_id"] = "private"
    invalid = _cli(raw, tmp_path)
    assert invalid.returncode == 1 and not invalid.stdout
    assert "private" not in invalid.stderr


def test_consistently_stale_or_future_window_is_not_restamped(raw):
    for age in (301, -300):
        for capture in raw.values():
            capture["captured_at"] = probe._stamp(age)
        with pytest.raises(ValueError, match="window"):
            builder.build_export(raw, "tenant-a")


@pytest.mark.parametrize("section,change", [
    ("tasks", {"metadata": {"tenant_id": "other"}}),
    ("tasks", {"title": {"secret": True}}),
    ("runs", {"metadata": {"tenantId": "other"}}),
    ("runs", {"parameters": []}),
    ("entries", {"tenantId": "other"}),
    ("entries", {"strategy_id": None}),
    ("personas", {"metadata": {"tenantId": "other"}}),
])
def test_reject_conflicts_before_reduction(raw, section, change):
    raw[section]["body"][0].update(change)
    with pytest.raises(ValueError):
        builder.build_export(raw, "tenant-a")


def test_all_hidden_and_no_passing_run_cannot_pass_dev3(raw, snapshot):
    for task in raw["tasks"]["body"][:2]:
        task["data_scope"] = "synthetic"
    raw["runs"]["body"][0]["metadata"]["replication_gate"]["passed"] = False
    out = builder.build_export(raw, "tenant-a")
    report = verify_snapshot({**snapshot, **out}, "tenant-a")
    assert {"research.empty_sample", "alpha.empty_sample"} <= set(report["failures"])


def test_offline_cli_has_no_network_or_writes(raw, tmp_path):
    # A checkout installed in the test interpreter can mask missing CLI imports.
    # The converter must prefer its own services package over the caller's.
    (tmp_path / "services.py").write_text("raise AssertionError('imported caller services')\n")
    # Observe imports too. A pre-existing directory may be checked with exist_ok.
    audit = """
import os, runpy, sys
def observe(event, args):
    if event in ('socket.connect', 'socket.getaddrinfo', 'subprocess.Popen', 'sqlite3.connect'):
        raise AssertionError(event)
    if event == 'os.mkdir' and not os.path.isdir(args[0]):
        raise AssertionError(event)
    if event == 'open' and args[2] & (os.O_CREAT | os.O_RDWR | os.O_WRONLY | os.O_TRUNC):
        raise AssertionError(event)
sys.addaudithook(observe)
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name='__main__')
"""
    result = subprocess.run([sys.executable, "-c", audit, builder.__file__, "--tenant-id", "tenant-a",
                             "--authorized"], input=json.dumps(raw), text=True, cwd=tmp_path, timeout=35,
                            capture_output=True, env={"BFF_DATA_DIR": str(tmp_path / "unused")})
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["runs"]["total"] == 3


def _served_cli(raw, cwd, *, image="a" * 40, **overrides):
    capture = dict(backend_sha="a" * 40, frontend_sha="b" * 40, tenant_id="tenant-a", reads=raw)
    capture.update(overrides)
    return subprocess.run(
        [sys.executable, "-I", "-B", builder.__file__, "--authorized", "--tenant-id", "tenant-a",
         "--served-pair", "a" * 40, "b" * 40],
        input=json.dumps(capture), text=True, cwd=cwd, timeout=35, capture_output=True, env={"GIT_SHA": image},
    )


def test_served_builder_exports_only_verified_tenant_rows(raw, tmp_path):
    result = _served_cli(raw, tmp_path)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == builder.build_export(raw, "tenant-a")
    assert not list(tmp_path.iterdir())
    for value in ("private", "outside", "external", "backend_sha", "frontend_sha"):
        assert value not in result.stdout


@pytest.mark.parametrize("overrides", [
    {"image": ""}, {"image": "c" * 40}, {"backend_sha": "c" * 40}, {"frontend_sha": "c" * 40},
    {"tenant_id": "private-other"}, {"extra": "private"}, {"reads": {}},
])
def test_served_builder_rejects_unbound_capture(raw, tmp_path, overrides):
    result = _served_cli(raw, tmp_path, **overrides)
    assert result.returncode == 1 and not result.stdout
    assert "private" not in result.stderr


@pytest.mark.parametrize("evolution,postmortems,missing", [
    (False, False, ["evolution_owner", "postmortem_owner"]),
    (True, False, ["postmortem_owner"]),
    (False, True, ["evolution_owner"]),
])
def test_pinned_state_without_capture_names_each_missing_owner(served, tmp_path, evolution, postmortems, missing):
    """A tenant alone cannot authorize collection or bind an inherited runner export."""
    from scripts import dev_acceptance_stage as stage

    world, url = served
    env = probe._env(url, world, tmp_path, evolution=evolution, postmortems=postmortems)
    del env["ACCEPTANCE_BACKEND_SHA"], env["ACCEPTANCE_FRONTEND_SHA"]
    env.update(RESEARCH_ALPHA_OWNER_TENANT_ID=world.tenant, RESEARCH_ALPHA_OWNER_CAPTURE="")
    targets = [p for p in probe._state_entries()[1] if p["id"] == probe.PROBE_ID]
    outcome = stage.run_state(
        state_probes=[], fe_url=url, bff_url=url, base_env=env, prepare_owner_inputs=True,
        resolve_probes=lambda sha: (targets, {}, {"probeRevision": sha}),
        container_transport=lambda *a, **kw: pytest.fail("unexpected VM read"),
    )
    verdict = stage.build_state_verdict(outcome, state={}, run={})
    row, = verdict["probes"]
    assert (verdict["acceptance"], row["exit_code"], row["reason"]) == ("failed", 1, "owner_capture_unconfigured")
    report = json.loads(row["detail"])
    assert probe._statuses(report) == dict.fromkeys(probe.ITEMS, "missing")
    for name in ("AC1", "AC2"):
        assert report["items"][name]["needs"] == ["research_export"]
    for name in ("AC3", "AC4", "AC6"):
        assert report["items"][name]["needs"] == missing
        assert "counts" not in report["items"][name]
    paths = [path for _, path in world.calls]
    assert not any(path.startswith("/bff/research-tasks/") for path in paths)
    assert ("/evo/api/evolution/proposals" in paths) == evolution
    assert ("/pm/api/postmortems" in paths) == postmortems
    for private in (world.tenant, probe.OWNER_TOKEN, probe.SECRET, url, str(tmp_path)):
        assert private not in json.dumps(verdict)


@pytest.mark.parametrize("case", ["match", "missing", "different_tenant", "denied", "stale_pair", "disagree",
                                  "stale_reads", "missing_raw_total", "missing_tenant_total", "capture_only"])
def test_pinned_state_reads_capture_through_served_builder(served, tmp_path, case):
    """Run the real remote shell, converter and probe with a local docker shim and loopback owners."""
    import os
    from scripts import dev_acceptance_stage as stage

    world, url = served
    urls = case != "capture_only"
    env = probe._env(url, world, tmp_path, research=False, evolution=urls, postmortems=urls)
    del env["ACCEPTANCE_BACKEND_SHA"], env["ACCEPTANCE_FRONTEND_SHA"]
    capture = tmp_path / "private-capture.json"
    env.update(GITHUB_SHA="c" * 40, RESEARCH_ALPHA_OWNER_CAPTURE=str(capture),
               RESEARCH_ALPHA_OWNER_TENANT_ID=world.tenant)
    raw = _raw(world.research)
    if case == "stale_reads":
        for section in raw.values():
            section["captured_at"] = probe._stamp(301)
    if case == "missing_raw_total":
        del raw["entries"]["total"]
    if case == "missing_tenant_total":
        del raw["runs"]["export_total"]
    if case == "different_tenant":
        env[stage.OWNER_TENANT] = "private-other"
    if case == "denied":
        raw["entries"]["http_status"] = 403
    if case == "disagree":
        probe._pairing_drift(world)
        probe._inconsistent_counts(world)
    if case != "missing":
        capture.write_text(json.dumps(dict(backend_sha=world.backend_sha, tenant_id=world.tenant, reads=raw,
                                           frontend_sha="a" * 40 if case == "stale_pair" else probe.SHA_FE)))
        capture.chmod(0o600)
    docker = tmp_path / "docker"
    docker.write_text("""#!/bin/sh
if [ "$1" = ps ]; then printf 'steady|False\\n'; exit 0; fi
[ "$1 $2 $3" = "exec -i steady" ] || exit 99
shift 3
exec "$@"
""")
    docker.chmod(0o700)
    calls = []

    def transport(command, *, stdin_text, env, timeout):
        calls.append((command, stdin_text, env))
        local = command.replace("/workspace/scripts/build_research_alpha_owner_export.py", builder.__file__)
        result = subprocess.run(
            ["/bin/sh", "-c", local], input=stdin_text, text=True, capture_output=True, timeout=timeout,
            cwd=tmp_path, env={"GIT_SHA": world.backend_sha,
                               "PATH": f"{tmp_path}:{Path(sys.executable).parent}:{os.environ['PATH']}"},
        )
        return result.returncode, result.stdout, result.stderr

    targets = [p for p in probe._state_entries()[1] if p["id"] == probe.PROBE_ID]
    outcome = stage.run_state(state_probes=[], fe_url=url, bff_url=url, base_env=env,
                              resolve_probes=lambda sha: (targets, {}, {"probeRevision": sha}),
                              container_transport=transport, prepare_owner_inputs=True)
    verdict = stage.build_state_verdict(outcome, state={}, run={})
    row, = verdict["probes"]
    assert len(calls) == (0 if case == "different_tenant" else 1)
    for private in ("private", world.tenant, probe.OWNER_TOKEN, probe.SECRET, url, "run-z", "prog-auto-1"):
        assert private not in json.dumps(verdict)
    report = json.loads(row["detail"])
    statuses = probe._statuses(report)
    expected = dict.fromkeys(probe.ITEMS, "passed")
    if case == "disagree":
        expected.update(AC1="failed", AC3="failed")
    elif case == "capture_only":
        expected.update(AC3="missing", AC4="missing", AC6="missing")
        assert row["reason"] == "owner_url_missing"
        assert set(report["needs"]) == {"evolution_owner", "postmortem_owner"}
        assert not any(path.startswith(("/evo/", "/pm/")) for _, path in world.calls)
    elif case != "match":
        expected.update(AC1="missing", AC2="missing")
        assert set(report["needs"]) == {"research_export"}
        assert row["reason"] == ("owner_tenant_mismatch" if case == "different_tenant"
                                 else "owner_capture_unavailable")
    assert statuses == expected, row
    assert row["exit_code"] == (0 if case == "match" else 1)
    assert verdict["acceptance"] == ("passed" if case == "match" else "failed")


def test_tenant_scoped_capture_reports_its_own_unscoped_count(raw):
    """A collector reading the tenant-scoped owner API cannot see unstamped rows; it reports their count."""
    tenant = raw["tasks"]["tenant_id"]
    tasks = raw["tasks"]
    tasks["body"] = [r for r in tasks["body"] if r.get("task_id") not in ("unscoped", "external")]
    tasks.update(total=len(tasks["body"]), export_total=len(tasks["body"]), excluded_unscoped_count=3)
    runs = raw["runs"]
    runs["body"] = [r for r in runs["body"] if r["run_id"] != "outside"]
    runs.update(total=len(runs["body"]), export_total=len(runs["body"]))
    out = builder.build_export(raw, tenant)
    assert out["tasks"]["excluded_unscoped_count"] == 3
    assert all(r.get("tenant_id") in (None, tenant) for r in out["tasks"]["body"])
    tasks["excluded_unscoped_count"] = -1
    with pytest.raises(ValueError):
        builder.build_export(raw, tenant)


def _scoped_fetch(raw):
    tenant = raw["tasks"]["tenant_id"]
    served = {builder.SOURCES[n]: raw[n] for n in ("tasks", "runs", "entries")}
    seen = []

    def fetch(url, token, requested_tenant):
        path = url[len("https://research.internal"):]
        seen.append((path, token, requested_tenant))
        capture = served[path]
        body = [r for r in capture["body"] if r.get("tenant_id") in (None, tenant)
                and r.get("task_id") not in ("unscoped", "external") and r.get("run_id") != "outside"]
        headers = {"X-Total-Count": str(len(body)), "X-Export-Total-Count": str(len(capture["body"])),
                   "X-Excluded-Unscoped-Count": "1"}
        return 200, headers, body

    return fetch, seen


def test_collect_reads_builds_the_capture_from_scoped_owner_reads(raw):
    tenant = raw["tasks"]["tenant_id"]
    fetch, seen = _scoped_fetch(raw)
    reads = builder.collect_reads("https://research.internal/", "read-token", tenant, fetch=fetch)
    assert {p for p, *_ in seen} == set(builder.SOURCES[n] for n in ("tasks", "runs", "entries"))
    assert {(t, x) for _, t, x in seen} == {("read-token", tenant)}
    assert reads["tasks"]["total"] == len(reads["tasks"]["body"])
    assert reads["tasks"]["source_total"] == len(raw["tasks"]["body"]) > reads["tasks"]["export_total"] == 7
    assert reads["runs"]["source_total"] == len(raw["runs"]["body"]) > reads["runs"]["export_total"] == 3
    assert reads["tasks"]["excluded_unscoped_count"] == 1
    assert "personas" not in reads


def test_collect_reads_rejects_a_persona_count_that_disagrees_with_its_rows(raw):
    fetch, _ = _scoped_fetch(raw)
    records = raw["personas"]["body"]
    with pytest.raises(ValueError, match="personas.total"):
        builder.collect_reads("https://research.internal/", "read-token", "tenant-a", fetch=fetch,
                              personas=lambda _: (records, len(records) + 1))


@pytest.mark.parametrize("fault", ["no_total_header", "wrong_total", "bad_status", "no_excluded", "no_export_total",
                                   "export_below_scoped", "bad_url", "bad_token"])
def test_collect_reads_fails_closed(raw, fault):
    tenant = raw["tasks"]["tenant_id"]
    fetch, _ = _scoped_fetch(raw)
    url, token = "https://research.internal", "read-token"

    def faulty(u, t, x):
        status, headers, body = fetch(u, t, x)
        if fault == "no_total_header":
            headers.pop("X-Total-Count")
        elif fault == "wrong_total":
            headers["X-Total-Count"] = str(len(body) + 1)
        elif fault == "bad_status":
            status = 204
        elif fault == "no_excluded":
            headers.pop("X-Excluded-Unscoped-Count")
        elif fault == "no_export_total" and "runs" in u:
            headers.pop("X-Export-Total-Count")
        elif fault == "export_below_scoped" and "tasks" in u:
            headers["X-Export-Total-Count"] = str(len(body) - 1)
        return status, headers, body

    if fault == "bad_url":
        url = "file:///etc/passwd"
    if fault == "bad_token":
        token = ""
    with pytest.raises(ValueError):
        builder.collect_reads(url, token, tenant, fetch=faulty)


# ``psycopg.connect`` is the only seam: the ledger store, the Persona HTTP owner port, the directory
# snapshot and the CLI itself all run for real, in the isolated interpreter the hosted command uses.
_CLI_WITH_LEDGER = """
import os, runpy, sys
script = sys.argv.pop(1)
import psycopg
def row(pid, tenant):
    from services.control_plane.bff.persona_provisioning import ProvisioningRecord
    return ProvisioningRecord(
        tenant_id=tenant, idempotency_key=pid, request_hash=pid, normalized_name=pid, persona_id=pid,
        request_payload={"name": pid, "tenant_id": tenant, "requested_by": "operator"}, state="succeeded",
        current_step="authoritative_readback", references={}, created_at="2026-11-10T00:00:00Z",
        updated_at="2026-11-10T00:00:00Z")
def connect(dsn):
    # Import the BFF double only after the CLI has set up its own import path and data directory.
    from services.control_plane.bff.tests.test_persona_directory_ledger_reuse import _SQLDouble
    db = _SQLDouble([row("ledger-only", "tenant-a"), row("ledger-foreign", "other")])
    conn = db.connect(dsn)
    cursor = conn.cursor()
    if os.environ.get("TEST_MISSING_REVISION"):
        cursor.fetchone = lambda: None
    execute = cursor.execute
    def read_only(sql, params=()):
        if sql == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY":
            pass
        elif sql.startswith("SELECT revision FROM bff.persona_provisioning_revision WHERE singleton"):
            assert db.calls[0].endswith("READ ONLY")
        elif sql.startswith("SELECT ") and " FROM bff.persona_provisioning WHERE tenant_id=%s " in sql:
            assert db.calls[1].startswith("SELECT revision") and params == ("tenant-a",)
        else:
            raise PermissionError("private: only scoped directory reads allowed")
        execute(sql, params)
    cursor.execute = read_only
    conn.cursor = lambda: cursor
    return conn
psycopg.connect = connect
sys.argv[0] = script
runpy.run_path(script, run_name="__main__")
"""


@pytest.fixture
def owners(raw):
    """Loopback Research and Persona owners with injectable statuses and count headers."""
    fetch, seen = _scoped_fetch(raw)
    faults, tenants = {}, []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path, headers = self.path.split("?")[0], {}
            if path == "/api/personas/ledger-only":
                status, body = 404, {"detail": "not found"}  # no owner row: the durable ledger's own record
            elif path == "/api/personas":
                tenants.append(self.headers.get("X-Tenant-Id"))
                status, body = 200, raw["personas"]["body"] + [dict(persona_id="foreign", tenant_id="other")]
            else:
                status, headers, body = fetch("https://research.internal" + path,
                                              self.headers["Authorization"].removeprefix("Bearer "),
                                              self.headers["X-Tenant-Id"])
                if "wrong_total" in faults:
                    headers["X-Total-Count"] = str(len(body) + 1)
                if "wrong_tenant" in faults and path == builder.SOURCES["entries"]:
                    body[0] = dict(body[0], tenant_id="private-other")
            status = faults.get(path, status)
            data = json.dumps(body).encode()
            self.send_response(status)
            for key, value in {**headers, "Content-Length": str(len(data))}.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", faults, seen, tenants
    server.shutdown()
    server.server_close()


def _collect_cli(url, cwd, *, joined=False, ledger=True, **env):
    script = str(Path(builder.__file__).resolve())
    head = [sys.executable, "-I", "-B"]
    head += ["-c", _CLI_WITH_LEDGER, script] if ledger else [script]
    return subprocess.run(
        head + ["--authorized", "--tenant-id", "tenant-a", "--served-pair", "a" * 40, "b" * 40]
        + (["--collect-url=" + url] if joined else ["--collect-url", url]),
        input="read-token\n", text=True, cwd=cwd, timeout=60, capture_output=True,
        env={"GIT_SHA": "a" * 40, "BFF_DATA_DIR": str(cwd / "bff"), "PANTHEON_PERSONA_API_URL": url,
             "PANTHEON_PERSONA_PROVISIONING_STORE_BACKEND": "postgres",
             "PANTHEON_PERSONA_PROVISIONING_STORE_DSN": "host=127.0.0.1 port=1 connect_timeout=2", **env})


@pytest.fixture
def native_rows(tmp_path):
    from services.research.experiment_candidate_intake import intake_imitation_candidate
    from services.research.query_plan import QueryPlanStore
    from services.research.store import ResearchOrchestratorStore

    tenant = "tenant-a"
    store = ResearchOrchestratorStore(tmp_path / "research")
    receipt = intake_imitation_candidate({
        "candidate_id": "sample", "status": "processed",
        "dataset_lineage": {"tenant_id": tenant, "persona_ids": ["probe", "test"], "notes": "private"},
    }, store=store)
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    plans = QueryPlanStore(tmp_path / "plans.json", now=lambda: now)
    demands = [{"tenant_id": tenant, "demand_id": "private", "status": "open", "mandate": "momentum",
                "expires_at": (now + timedelta(days=1)).isoformat()}]
    plan = plans.project_task(plans.refresh(tenant, demands), demands)
    return store.get_task(receipt.task_id), plan, store.get_run(receipt.run_id)


@pytest.mark.parametrize("index", [0, 1], ids=["rapid_eval", "collector_query_plan"])
def test_native_task_reduction(native_rows, index):
    task = native_rows[index]
    assert "constraints" not in task
    reduced = builder._research_row(task, task=True, owner="tenant-a")
    assert reduced["constraints"] == {}
    for key in ("id", "task_id", "tenant_id", "task_type", "status", "created_at"):
        assert reduced[key] == task[key]
    assert "constraints" not in task


@pytest.mark.parametrize("index,changes", [
    (0, {"constraints": None}), (1, {"constraints": []}), (0, {"constraints": ""}),
    (0, {"task_type": "ordinary"}), (0, {"tenant_id": None}), (1, {"tenant_id": "other"}),
    (0, {"task_id": "ordinary"}), (0, {"metadata": {"dataset_lineage": {}}}),
    (1, {"query_plan": None}), (1, {"query_plan": {"tenant_id": "tenant-a"}}),
    (0, {"latest_run": None}), (1, {"run_count": 0}), (0, {"is_non_real": False}),
])
def test_native_task_requires_owner_shape(native_rows, index, changes):
    with pytest.raises(builder.check.Invalid):
        builder._research_row({**native_rows[index], **changes}, task=True, owner="tenant-a")


def test_conventional_tasks_still_require_constraints(raw):
    for index in (0, 3):
        task = raw["tasks"]["body"][index]
        del task["constraints"]
        with pytest.raises(builder.check.Invalid, match="tasks.constraints"):
            builder.build_export(raw, "tenant-a")
        task["constraints"] = {"data_scope": "test", "tenant_id": "tenant-a"}
        assert builder._research_row(task, task=True, owner="tenant-a")["constraints"] == task["constraints"]


@pytest.fixture
def mixed_raw(raw, native_rows):
    rapid, plan, run = native_rows
    raw["tasks"]["body"].extend([rapid, plan])
    raw["tasks"].update(total=11, export_total=9)
    raw["runs"]["body"].append(run)
    raw["runs"].update(total=5, export_total=4)
    return raw


@pytest.mark.parametrize("index,field", [(1, "status"), (0, "created_at")])
def test_native_task_missing_required_field(mixed_raw, native_rows, index, field):
    del native_rows[index][field]
    with pytest.raises(KeyError, match=field):
        builder.build_export(mixed_raw, "tenant-a")


@pytest.mark.parametrize("index,path,value,error", [
    (0, "metadata.tenantId", "other", "conflicting_tenant"),
    (0, "metadata.dataset_lineage.tenant_id", "other", "conflicting_tenant"),
    (1, "query_plan.tenant_id", "other", "tasks.constraints"),
    (2, "tenant_id", "other", "ownership"),
    (2, "metadata.dataset_lineage.tenant_id", "other", "conflicting_tenant"),
    (2, "metadata.dataset_lineage.persona_ids", ["unknown"], "missing_lineage"),
    (0, "metadata.dataset_lineage.persona_ids", "test", "persona_ids"),
    (1, "tenant_id", "other", "tasks.total"),
])
def test_native_task_rejects_invalid_capture(mixed_raw, native_rows, index, path, value, error):
    record = native_rows[index]
    *parents, key = path.split(".")
    for parent in parents:
        record = record[parent]
    record[key] = value
    with pytest.raises(builder.check.Invalid, match=error):
        builder.build_export(mixed_raw, "tenant-a")


def test_collect_cli_mixed_native_tasks(owners, mixed_raw, snapshot, tmp_path):
    from services.control_plane.bff.research.routes.tasks import _scoped_tasks

    url, _, seen, tenants = owners
    raw = mixed_raw
    original = deepcopy(raw)
    work = tmp_path / "cli"
    work.mkdir()
    result = _collect_cli(url, work)
    assert result.returncode == 0, result.stderr
    assert not list(work.iterdir())
    assert {(token, tenant) for _, token, tenant in seen} == {("read-token", "tenant-a")}
    assert set(tenants) == {"tenant-a"}
    assert all(s not in result.stdout + result.stderr for s in
               ("private", "read-token", "artifact_checksum", '"query_plan"', "ledger-foreign"))
    export = json.loads(result.stdout)
    full = builder.build_export(raw, "tenant-a")
    reads = builder.collect_reads("https://research.internal", "read-token", "tenant-a",
                                  fetch=_scoped_fetch(raw)[0])
    assert raw == original
    # The viewer receives the scoped body without the legacy or foreign row.
    # It must agree with the export using the owner's headers alone.
    _, headers, body = _scoped_fetch(raw)[0](
        "https://research.internal" + builder.SOURCES["tasks"], "read-token", "tenant-a")
    viewer_tasks, excluded_count = _scoped_tasks(body, headers, "tenant-a")
    assert viewer_tasks == reads["tasks"]["body"]
    assert excluded_count == export["tasks"]["excluded_unscoped_count"] == 1
    for section, key, excluded in (("tasks", "task_id", {"unscoped", "external"}),
                                   ("runs", "run_id", {"outside"})):
        source = raw[section]
        assert len(source["body"]) == source["total"] == reads[section]["source_total"]
        scoped = [r for r in source["body"] if r[key] not in excluded]
        assert scoped == reads[section]["body"]
        assert reads[section]["total"] == reads[section]["export_total"] == source["export_total"]
        rows = export[section]["body"]
        assert rows == full[section]["body"]
        assert len(rows) == export[section]["total"] == source["export_total"] == len(scoped)
        for row, owner in zip(rows, scoped):
            for field in (key, "task_id", "tenant_id", "created_at", "status"):
                assert row.get(field) == owner.get(field)
            if section == "tasks":
                assert row["constraints"].get("tenant_id") == owner.get("constraints", {}).get("tenant_id")
    assert export["tasks"]["body"][-2]["metadata"] == export["runs"]["body"][-1]["metadata"] == {
        "dataset_lineage": {"persona_ids": ["probe", "test"]}}
    assert {p["persona_id"] for p in export["personas"]["body"]} == {"probe", "test", "ledger-only"}
    # The extra test-only evaluation is hidden, the plan is counted separately.
    for page in snapshot["research_pages"]:
        meta = page["body"]["meta"]
        meta["hidden_non_real_count"] = meta["surfaces"]["research_tasks"]["hidden_non_real_count"] = 5
        for level in (meta, meta["surfaces"]["research_tasks"]):
            level["excluded_unscoped_count"] = excluded_count
    for page in snapshot["alpha_pages"]:
        page["body"]["meta"]["surfaces"]["alpha_factory_runs"]["runs_used"] = 2
    report = verify_snapshot({**snapshot, **export}, "tenant-a")
    assert report["passed"], report
    counts = report["counts"]
    assert (counts["hidden"], counts["collector_checks"], counts["detail_runs"]) == (5, 2, 2)


@pytest.mark.parametrize("joined", [False, True])
def test_collect_cli_reads_the_real_persona_directory(owners, raw, tmp_path, joined):
    url, _, seen, tenants = owners
    result = _collect_cli(url, tmp_path, joined=joined)
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    # The Persona owner's rows and the durable ledger's, for this tenant only.
    assert {p["persona_id"] for p in out["personas"]["body"]} == {"probe", "test", "ledger-only"}
    assert out["personas"]["total"] == 3
    assert out["tasks"]["excluded_unscoped_count"] == 1
    for name in ("tasks", "runs", "entries"):
        assert out[name]["total"] == len(out[name]["body"]) == raw[name].get("export_total", raw[name]["total"])
    assert [path for path, *_ in seen] == [builder.SOURCES[n] for n in ("tasks", "runs", "entries")]
    assert {(token, tenant) for _, token, tenant in seen} == {("read-token", "tenant-a")}
    assert set(tenants) == {"tenant-a"}
    assert all(value not in result.stdout + result.stderr for value in ("private", "read-token", "ledger-foreign"))
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("fault,reason", [
    ("persona_down", "persona_directory_unavailable.PersonaWriteOwnerUnavailable"),
    ("persona_unconfigured", "persona_directory_unavailable.PersonaWriteOwnerUnavailable"),
    ("ledger_down", "persona_directory_unavailable.HTTPException|persona_directory_unavailable.OperationalError"),
    ("ledger_in_memory", "persona_directory_not_durable"),
    ("missing_revision", "persona_directory_unavailable.HTTPException"),
    ("wrong_image", "image_revision"),
    ("wrong_total", "tasks.total_header"),
    ("wrong_tenant", "entries.tenant"),
    ("research_denied", "owner_read_http_403"),
])
def test_collect_cli_names_the_failure_and_prints_no_export(owners, tmp_path, fault, reason):
    url, faults, seen, tenants = owners
    env = {}
    if fault == "persona_down":
        faults["/api/personas"] = 503
    elif fault == "persona_unconfigured":
        env["PANTHEON_PERSONA_API_URL"] = ""
    elif fault == "ledger_in_memory":
        env["PANTHEON_PERSONA_PROVISIONING_STORE_BACKEND"] = "memory"
    elif fault == "missing_revision":
        env["TEST_MISSING_REVISION"] = "1"
    elif fault == "wrong_image":
        env["GIT_SHA"] = "c" * 40
    elif fault in ("wrong_total", "wrong_tenant"):
        faults[fault] = True
    elif fault == "research_denied":
        faults[builder.SOURCES["runs"]] = 403
    result = _collect_cli(url, tmp_path, ledger=not fault.startswith("ledger"), **env)
    assert result.returncode == 1 and not result.stdout
    assert result.stderr.strip().splitlines()[-1] in {"invalid owner capture: " + r for r in reason.split("|")}
    assert all(value not in result.stderr for value in ("Traceback", "read-token", "private", "ledger-only"))
    if fault == "wrong_image":
        assert not seen and not tenants
    assert not list(tmp_path.iterdir())


def _hosted_legacy_parent_raw(snapshot):
    snap_dev = json.loads(json.dumps(snapshot).replace("tenant-a", "tenant-dev"))
    raw_dev = _raw(snap_dev)
    created_at = snap_dev["tasks"]["body"][0]["created_at"]
    for i, task in enumerate(raw_dev["tasks"]["body"]):
        if task.get("task_id") == "unscoped":
            raw_dev["tasks"]["body"][i] = {
                "task_id": "rtask-20261016-003",
                "status": "completed",
                "task_type": "rapid_eval",
                "created_at": created_at,
                "constraints": {"environment": "research"},
            }
            break
    for rid, adapter in (("rrun-20261016-006", "vectorbt"), ("rrun-20261016-007", "evidence_synthesis")):
        raw_dev["runs"]["body"].append({
            "run_id": rid,
            "task_id": "rtask-20261016-003",
            "tenant_id": "tenant-dev",
            "adapter": adapter,
            "dispatch_mode": "real",
            "requested_mode": "real",
            "status": "completed",
            "created_at": created_at,
            "updated_at": created_at,
            "parameters": {"tenant_id": "tenant-dev"},
        })
    raw_dev["runs"]["total"] = len(raw_dev["runs"]["body"])
    raw_dev["runs"]["export_total"] = 5
    for page in snap_dev["alpha_pages"]:
        page["body"]["meta"]["surfaces"]["alpha_factory_runs"]["runs_used"] = 3
    return snap_dev, raw_dev


def _to_scoped_capture(raw_full, excluded_unscoped_count=1):
    raw_scoped = deepcopy(raw_full)
    raw_scoped["tasks"]["body"] = [
        t for t in raw_scoped["tasks"]["body"]
        if t.get("task_id") not in ("rtask-20261016-003", "external")
    ]
    raw_scoped["tasks"]["total"] = len(raw_scoped["tasks"]["body"])
    raw_scoped["tasks"]["export_total"] = len(raw_scoped["tasks"]["body"])
    if excluded_unscoped_count is not None:
        raw_scoped["tasks"]["excluded_unscoped_count"] = excluded_unscoped_count
    raw_scoped["runs"]["body"] = [r for r in raw_scoped["runs"]["body"] if r.get("run_id") != "outside"]
    raw_scoped["runs"]["total"] = len(raw_scoped["runs"]["body"])
    raw_scoped["runs"]["export_total"] = len(raw_scoped["runs"]["body"])
    return raw_scoped


def test_legacy_unscoped_parent_full_and_scoped_captures_match_verifier(snapshot):
    snap_dev, raw_full = _hosted_legacy_parent_raw(snapshot)
    raw_scoped = _to_scoped_capture(raw_full, excluded_unscoped_count=1)

    out_full = builder.build_export(raw_full, "tenant-dev")
    out_scoped = builder.build_export(raw_scoped, "tenant-dev")

    assert not hasattr(builder, "_stamp")
    assert out_full["tasks"]["excluded_unscoped_count"] == out_scoped["tasks"]["excluded_unscoped_count"] == 1
    for out in (out_full, out_scoped):
        assert "rtask-20261016-003" not in {t.get("task_id") for t in out["tasks"]["body"]}
        run_ids = {r.get("run_id") for r in out["runs"]["body"]}
        assert {"rrun-20261016-006", "rrun-20261016-007"} <= run_ids
        report = verify_snapshot({**snap_dev, **out}, "tenant-dev")
        assert report["passed"], report
        assert report["counts"]["owner_runs"] == out["runs"]["total"] == len(out["runs"]["body"]) == 5


def test_legacy_unscoped_parent_full_capture_negative_cases(snapshot):
    _, base_full = _hosted_legacy_parent_raw(snapshot)

    unstamped = deepcopy(base_full)
    del unstamped["runs"]["body"][4]["tenant_id"]
    unstamped["runs"]["body"][4]["parameters"] = {}
    with pytest.raises(ValueError):
        builder.build_export(unstamped, "tenant-dev")

    other_tenant = deepcopy(base_full)
    other_tenant["runs"]["body"][4]["tenant_id"] = "other"
    other_tenant["runs"]["body"][4]["parameters"] = {"tenant_id": "other"}
    with pytest.raises(ValueError):
        builder.build_export(other_tenant, "tenant-dev")

    conflicting = deepcopy(base_full)
    conflicting["runs"]["body"][4]["tenant_id"] = "tenant-dev"
    conflicting["runs"]["body"][4]["parameters"] = {"tenant_id": "other"}
    with pytest.raises(ValueError):
        builder.build_export(conflicting, "tenant-dev")

    extra_absent = deepcopy(base_full)
    extra_absent["runs"]["body"].append({
        "run_id": "rrun-20261016-999",
        "task_id": "rtask-20261016-999",
        "tenant_id": "tenant-dev",
        "adapter": "vectorbt",
        "dispatch_mode": "real",
        "requested_mode": "real",
        "status": "completed",
        "created_at": extra_absent["tasks"]["body"][0]["created_at"],
        "updated_at": extra_absent["tasks"]["body"][0]["created_at"],
        "parameters": {"tenant_id": "tenant-dev"},
    })
    extra_absent["runs"]["total"] += 1
    extra_absent["runs"]["export_total"] += 1
    with pytest.raises(ValueError, match="unknown_task"):
        builder.build_export(extra_absent, "tenant-dev")


def test_legacy_unscoped_parent_scoped_capture_negative_cases(snapshot):
    _, raw_full = _hosted_legacy_parent_raw(snapshot)

    zero_cap = _to_scoped_capture(raw_full, excluded_unscoped_count=0)
    with pytest.raises(ValueError, match="unknown_task"):
        builder.build_export(zero_cap, "tenant-dev")

    missing_cap = _to_scoped_capture(raw_full, excluded_unscoped_count=None)
    with pytest.raises(ValueError, match="unknown_task"):
        builder.build_export(missing_cap, "tenant-dev")

    two_absent = _to_scoped_capture(raw_full, excluded_unscoped_count=1)
    two_absent["runs"]["body"][4]["task_id"] = "rtask-20261016-004"
    with pytest.raises(ValueError, match="unknown_task"):
        builder.build_export(two_absent, "tenant-dev")

    unstamped = _to_scoped_capture(raw_full, excluded_unscoped_count=1)
    del unstamped["runs"]["body"][3]["tenant_id"]
    unstamped["runs"]["body"][3]["parameters"] = {}
    with pytest.raises(ValueError, match="unknown_task"):
        builder.build_export(unstamped, "tenant-dev")

    other_tenant = _to_scoped_capture(raw_full, excluded_unscoped_count=1)
    other_tenant["runs"]["body"][3]["tenant_id"] = "other"
    other_tenant["runs"]["body"][3]["parameters"] = {"tenant_id": "other"}
    with pytest.raises(ValueError):
        builder.build_export(other_tenant, "tenant-dev")

    conflicting = _to_scoped_capture(raw_full, excluded_unscoped_count=1)
    conflicting["runs"]["body"][3]["tenant_id"] = "tenant-dev"
    conflicting["runs"]["body"][3]["parameters"] = {"tenant_id": "other"}
    with pytest.raises(ValueError):
        builder.build_export(conflicting, "tenant-dev")


def test_legacy_unscoped_parent_parameters_only_stamp_preserved_for_verifier(snapshot):
    snap_dev, raw_full = _hosted_legacy_parent_raw(snapshot)
    raw_scoped = _to_scoped_capture(raw_full, excluded_unscoped_count=1)
    run_007 = raw_scoped["runs"]["body"][4]
    del run_007["tenant_id"]
    run_007["parameters"] = {"tenant_id": "tenant-dev", "secret": "private"}
    for page in snap_dev["alpha_pages"]:
        page["body"]["meta"]["surfaces"]["alpha_factory_runs"]["runs_used"] = 2

    out = builder.build_export(raw_scoped, "tenant-dev")
    exported_007 = next(r for r in out["runs"]["body"] if r["run_id"] == "rrun-20261016-007")
    assert "tenant_id" not in exported_007
    assert exported_007["parameters"] == {"tenant_id": "tenant-dev"}
    assert "private" not in json.dumps(out)

    report = verify_snapshot({**snap_dev, **out}, "tenant-dev")
    assert report["passed"], report
    assert report["counts"]["owner_runs"] == out["runs"]["total"] == 5
    assert report["counts"]["alpha_runs_used"] == 2


def test_full_capture_rejects_excluded_unscoped_count_below_present_unscoped(snapshot):
    _, raw_full = _hosted_legacy_parent_raw(snapshot)
    raw_full["tasks"]["excluded_unscoped_count"] = 0
    with pytest.raises(ValueError, match="tasks.excluded_unscoped_count"):
        builder.build_export(raw_full, "tenant-dev")


def test_three_way_service_read_export_and_verifier_match_on_legacy_unstamped_parent(
    monkeypatch, tmp_path
):
    from fastapi.testclient import TestClient

    from scripts.verify_research_alpha_owner_reads import Invalid
    from services.control_plane.bff.console_gap.alpha_factory import (
        _build_alpha_factory_payload,
        _classify_cards,
        _project_alpha_factory_card,
    )
    from services.control_plane.bff.research.routes.tasks import (
        _project_task_detail,
        _project_task_item,
    )
    from services.research.tests.test_research_orchestrator_http_service import (
        _load_service_module,
        _strict_retry_jwt,
    )

    secret = "three-way-legacy-parent-test-secret-0123456789"
    monkeypatch.setenv("PANTHEON_RESEARCH_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", secret)
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_ISSUER", "pantheon-test-issuer")
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_AUDIENCE", "pantheon-test-audience")
    monkeypatch.setenv("ALPHA_REPLICATION_DATA_DIR", str(tmp_path / "alpha"))

    module = _load_service_module(data_dir=str(tmp_path / "research"))
    client = TestClient(module.app)

    now = probe._stamp(1)
    earlier = probe._stamp(2)
    tenant = "tenant-dev"

    # Tasks (9 total: 7 tenant-dev, 1 unstamped legacy parent, 1 tenant-other).
    for task in (
        {
            "task_id": "a",
            "tenant_id": tenant,
            "status": "ready",
            "task_type": "rapid_eval",
            "created_at": now,
            "constraints": {},
        },
        {
            "task_id": "b",
            "status": "ready",
            "task_type": "rapid_eval",
            "created_at": now,
            "constraints": {"tenant_id": tenant},
        },
        {
            "task_id": "c",
            "tenant_id": tenant,
            "status": "ready",
            "task_type": "rapid_eval",
            "title": "Acceptance test",
            "created_at": now,
            "constraints": {},
        },
        {
            "task_id": "d",
            "tenant_id": tenant,
            "status": "ready",
            "task_type": "collector_query_plan",
            "created_at": now,
            "constraints": {},
        },
        {
            "task_id": "e",
            "tenant_id": tenant,
            "status": "ready",
            "task_type": "rapid_eval",
            "data_scope": "synthetic",
            "created_at": now,
            "constraints": {},
        },
        {
            "task_id": "f",
            "tenant_id": tenant,
            "status": "ready",
            "task_type": "rapid_eval",
            "created_at": now,
            "constraints": {},
        },
        {
            "task_id": "g",
            "tenant_id": tenant,
            "status": "ready",
            "task_type": "rapid_eval",
            "created_at": now,
            "constraints": {},
            "dataset_lineage": {"persona_ids": ["probe", "test"]},
        },
        {
            # Real hosted legacy parent shape: environment only, no tenant key.
            "task_id": "rtask-20261016-003",
            "status": "completed",
            "task_type": "rapid_eval",
            "created_at": "2026-10-16T01:00:00Z",
            "constraints": {"environment": "research"},
        },
        {
            "task_id": "external",
            "tenant_id": "tenant-other",
            "status": "ready",
            "task_type": "rapid_eval",
            "created_at": now,
            "constraints": {},
        },
    ):
        module.store.put_task(task)

    # Runs (7 total: 5 tenant-dev, 1 unstamped under unstamped parent, 1 tenant-other).
    for run in (
        {
            "run_id": "run-b",
            "task_id": "b",
            "tenant_id": tenant,
            "adapter": "vectorbt",
            "dispatch_mode": "real",
            "requested_mode": "real",
            "status": "completed",
            "created_at": earlier,
            "updated_at": now,
            "metadata": {"replication_gate": {"passed": True, "notes": "private"}},
        },
        {
            "run_id": "run-z",
            "task_id": "b",
            "adapter": "manual",
            "dispatch_mode": "manual",
            "requested_mode": "manual",
            "status": "failed",
            "created_at": earlier,
            "updated_at": earlier,
            "parameters": {"payload": "private"},
        },
        {
            "run_id": "stub",
            "task_id": "f",
            "adapter": "stub",
            "dispatch_mode": "manual",
            "requested_mode": "manual",
            "status": "failed",
            "created_at": earlier,
            "updated_at": earlier,
        },
        {
            # Real hosted legacy run shapes under rtask-20261016-003.
            "run_id": "rrun-20261016-006",
            "task_id": "rtask-20261016-003",
            "tenant_id": tenant,
            "adapter": "vectorbt",
            "dispatch_mode": "real",
            "requested_mode": "real",
            "status": "completed",
            "created_at": "2026-10-16T01:06:00Z",
            "updated_at": "2026-10-16T01:06:00Z",
            "parameters": {"tenant_id": tenant, "strategy_id": "strat-legacy-006"},
        },
        {
            "run_id": "rrun-20261016-007",
            "task_id": "rtask-20261016-003",
            "tenant_id": tenant,
            "adapter": "evidence_synthesis",
            "dispatch_mode": "real",
            "requested_mode": "real",
            "status": "completed",
            "created_at": "2026-10-16T01:07:00Z",
            "updated_at": "2026-10-16T01:07:00Z",
            "parameters": {"tenant_id": tenant, "stage": "evidence_synthesis"},
        },
        {
            # Unstamped run under unstamped parent: excluded from tenant read, kept in source total.
            "run_id": "rrun-20261016-008",
            "task_id": "rtask-20261016-003",
            "adapter": "stub",
            "dispatch_mode": "stub",
            "requested_mode": "stub",
            "status": "completed",
            "created_at": "2026-10-16T01:08:00Z",
            "updated_at": "2026-10-16T01:08:00Z",
            "parameters": {},
        },
        {
            "run_id": "outside",
            "task_id": "external",
            "tenant_id": "tenant-other",
            "adapter": "stub",
            "status": "completed",
            "created_at": now,
            "updated_at": now,
            "parameters": {"tenant_id": "tenant-other"},
        },
    ):
        module.store.put_run(run)

    # One admitted, completed, replicated tenant-dev entry linked to run-b.
    spec_payload = {
        "tenant_id": tenant,
        "strategy_spec_id": "spec:legacy:v1",
        "strategy_id": "strat-legacy",
        "spec_version": "1.0.0",
        "checksum": "sha256:" + ("a" * 64),
        "approval_decision_id": "apr-legacy-1",
        "approver": "approver-1",
    }
    module.alpha_replication_admission_store.create_admission(spec_payload)
    module.alpha_replication_queue.enqueue(
        {**spec_payload, "artifact_state": "approved", "approved_at": now}
    )
    claimed = module.alpha_replication_queue.claim_next_pending(tenant)
    assert claimed is not None
    assert module.alpha_replication_queue.mark_revalidated(
        tenant,
        "spec:legacy:v1",
        claim_token=claimed["claim_token"],
        authority_task_id="authority",
        authority_run_id="other",
        experiment_task_id="b",
        experiment_run_id="run-b",
    )

    token = _strict_retry_jwt(secret=secret, sub="reader", roles=["viewer"], tenant_id=tenant)
    recorded = {}

    def fetch(url, tok, req_tenant):
        path = url[len("https://research.internal"):]
        resp = client.get(
            path,
            headers={"Authorization": f"Bearer {tok}", "X-Tenant-Id": req_tenant},
        )
        if resp.status_code != 200:
            raise Invalid(f"owner_read_http_{resp.status_code}")
        payload = resp.json()
        recorded[path] = (resp.status_code, {k.lower(): v for k, v in resp.headers.items()}, payload)
        return resp.status_code, resp.headers, payload

    reads = builder.collect_reads(
        "https://research.internal",
        token,
        tenant,
        fetch=fetch,
        now=lambda: probe.datetime.fromisoformat(now.replace("Z", "+00:00")),
        personas=lambda t: (
            [
                {
                    "tenant_id": t,
                    "persona_id": "probe",
                    "metadata": {"display_name": "Pantheon Dev Paper Release private Attempt 2"},
                },
                {
                    "tenant_id": t,
                    "persona_id": "test",
                    "display_name": "private",
                    "metadata": {"is_test": True},
                },
            ],
            2,
        ),
    )
    export = builder.build_export(reads, tenant)

    # Project BFF research pages, task details, and alpha factory pages from exported owner facts.
    snap_at = export["tasks"]["captured_at"]
    source_meta = {"status": "ok", "source": "research_orchestrator"}
    exp_tasks = export["tasks"]["body"]
    exp_runs = export["runs"]["body"]
    exp_entries = export["entries"]["body"]
    tasks_by_id = {t["task_id"]: t for t in exp_tasks}
    visible_tasks = [tasks_by_id["b"], tasks_by_id["a"]]

    def _page_capture(body, **request):
        return {
            "tenant_id": tenant,
            "captured_at": snap_at,
            "http_status": 200,
            "request": request,
            "body": body,
        }

    research_pages = []
    details = []
    for i, task in enumerate(visible_tasks):
        owned_runs = sorted(
            (r for r in exp_runs if r["task_id"] == task["task_id"]),
            key=lambda r: (r["created_at"], r.get("updated_at") or "", r["run_id"]),
        )
        meta = {"snapshot_at": snap_at, "status": "ok", "excluded_unscoped_count": 1}
        detail = _project_task_detail(task, owned_runs)
        details.append(
            _page_capture(
                {**detail, "data": detail, "task": detail,
                 "meta": {**meta, "surfaces": {"research_tasks": {**source_meta, **meta}}}},
                task_id=task["task_id"],
            )
        )
        items = [_project_task_item(task, owned_runs)]
        next_token = None if i else "1"
        page_meta = {**meta, "hidden_non_real_count": 4}
        page_meta["surfaces"] = {"research_tasks": {**source_meta, **page_meta}}
        info = {"total": 2, "page_size": 1, "next_page_token": next_token}
        body = {
            "items": items,
            "tasks": items,
            "data": items,
            "page_info": info,
            "next_page_token": next_token,
            "meta": page_meta,
        }
        research_pages.append(
            _page_capture(
                body,
                view="research",
                include_non_real=False,
                page_size=1,
                page_token="1" if i else None,
            )
        )

    cards = [_project_alpha_factory_card(e) for e in exp_entries]
    stamped_runs = [r for r in exp_runs if "tenant_id" in r]
    docs = _classify_cards(cards, {e["admission_id"]: e for e in exp_entries}, stamped_runs)
    alpha_pages = []
    alpha_body = _build_alpha_factory_payload(
        snap_at,
        all_cards=cards,
        page=1,
        page_size=10,
        lane=None,
        surface=source_meta,
        extra_surfaces={"alpha_factory_runs": {**source_meta, "runs_used": len(stamped_runs)}},
        discovered=[],
        searches=[],
        document_checked=docs,
        counts={"passes": {"value": 1, "status": "ok"}},
    )
    alpha_pages.append(_page_capture(alpha_body, page=1, page_size=10))

    snapshot_for_verify = json.loads(
        json.dumps(
            {
                **export,
                "research_pages": research_pages,
                "details": details,
                "alpha_pages": alpha_pages,
            }
        )
    )
    report = verify_snapshot(snapshot_for_verify, tenant)

    # Three-way comparison: service read == export == verifier.
    _, svc_tasks_headers, svc_tasks = recorded[builder.SOURCES["tasks"]]
    _, svc_runs_headers, svc_runs = recorded[builder.SOURCES["runs"]]
    assert int(svc_tasks_headers["x-total-count"]) == len(svc_tasks) == 7
    assert int(svc_tasks_headers["x-export-total-count"]) == 9
    assert int(svc_tasks_headers["x-excluded-unscoped-count"]) == 1
    assert int(svc_runs_headers["x-total-count"]) == len(svc_runs) == 5
    assert int(svc_runs_headers["x-export-total-count"]) == 7

    assert export["tasks"]["total"] == len(export["tasks"]["body"]) == 7
    assert export["tasks"]["excluded_unscoped_count"] == 1
    assert export["runs"]["total"] == len(export["runs"]["body"]) == 5
    assert {"rrun-20261016-006", "rrun-20261016-007"} <= {r["run_id"] for r in exp_runs}
    assert "rrun-20261016-008" not in {r["run_id"] for r in exp_runs}
    assert "outside" not in {r["run_id"] for r in exp_runs}
    assert "rtask-20261016-003" not in {t["task_id"] for t in exp_tasks}
    exported_text = json.dumps(export)
    assert "strat-legacy-006" not in exported_text
    assert "private" not in exported_text

    assert report["passed"], report
    assert report["counts"]["owner_tasks"] == 7
    assert report["counts"]["excluded_unscoped"] == 1
    assert report["counts"]["alpha_runs_used"] == 3
    assert (
        len(svc_runs)
        == int(svc_runs_headers["x-total-count"])
        == export["runs"]["total"]
        == len(export["runs"]["body"])
        == report["counts"]["owner_runs"]
        == 5
    )

    # Negative three-way fail-closed checks on the same store.
    tasks_backup = module.store.tasks_path.read_text(encoding="utf-8")
    runs_backup = module.store.runs_path.read_text(encoding="utf-8")
    try:
        # 1. Conflicting stamps on rrun-20261016-006.
        runs_data = json.loads(runs_backup)
        runs_data["rrun-20261016-006"]["parameters"] = {"tenant_id": "other"}
        module.store.runs_path.write_text(json.dumps(runs_data), encoding="utf-8")
        bad = client.get(
            builder.SOURCES["runs"],
            headers={"Authorization": f"Bearer {token}", "X-Tenant-Id": tenant},
        )
        assert bad.status_code == 503
        with pytest.raises(ValueError, match="owner_read_http_503"):
            builder.collect_reads("https://research.internal", token, tenant, fetch=fetch)

        # 2. Stamp disagreeing with present parent task b (owned by tenant-dev).
        runs_data = json.loads(runs_backup)
        runs_data["run-b"]["parameters"] = {"tenant_id": "other"}
        module.store.runs_path.write_text(json.dumps(runs_data), encoding="utf-8")
        bad = client.get(
            builder.SOURCES["runs"],
            headers={"Authorization": f"Bearer {token}", "X-Tenant-Id": tenant},
        )
        assert bad.status_code == 503

        # 3. Orphan run (parent rtask-20261016-003 deleted from tasks store).
        module.store.runs_path.write_text(runs_backup, encoding="utf-8")
        tasks_data = json.loads(tasks_backup)
        del tasks_data["rtask-20261016-003"]
        module.store.tasks_path.write_text(json.dumps(tasks_data), encoding="utf-8")
        bad = client.get(
            builder.SOURCES["runs"],
            headers={"Authorization": f"Bearer {token}", "X-Tenant-Id": tenant},
        )
        assert bad.status_code == 503
        with pytest.raises(ValueError, match="owner_read_http_503"):
            builder.collect_reads("https://research.internal", token, tenant, fetch=fetch)
    finally:
        module.store.tasks_path.write_text(tasks_backup, encoding="utf-8")
        module.store.runs_path.write_text(runs_backup, encoding="utf-8")

    # Export and verifier also fail closed with unknown_task when excluded_unscoped_count is 0.
    zero_reads = deepcopy(reads)
    zero_reads["tasks"]["excluded_unscoped_count"] = 0
    with pytest.raises(ValueError, match="unknown_task"):
        builder.build_export(zero_reads, tenant)
    zero_snap = deepcopy(snapshot_for_verify)
    zero_snap["tasks"]["excluded_unscoped_count"] = 0
    zero_report = verify_snapshot(zero_snap, tenant)
    assert not zero_report["passed"]
    assert any("unknown_task" in failure for failure in zero_report["failures"])


def _http_message(pairs):
    message = http.client.HTTPMessage()
    for key, value in pairs:
        message.add_header(key, value)
    return message


def _count_rows(count):
    return [{"task_id": f"mine-{i:02}", "tenant_id": "tenant-dev"} for i in range(count)]


@pytest.mark.parametrize("pairs,target,reason_suffix", [
    ([("X-Total-Count", "25"), ("X-Export-Total-Count", "27"),
      ("X-Excluded-Unscoped-Count", "2"), ("X-Excluded-Unscoped-Count", "1")],
     "X-Excluded-Unscoped-Count", "_duplicate"),
    ([("X-Total-Count", "25"), ("X-Export-Total-Count", "27"),
      ("X-Excluded-Unscoped-Count", "0"), ("X-Excluded-Unscoped-Count", "1"),
      ("X-Excluded-Unscoped-Count", "0")],
     "X-Excluded-Unscoped-Count", "_duplicate"),
    ([("X-Total-Count", "25"), ("X-Export-Total-Count", "26"),
      ("X-Excluded-Unscoped-Count", "1"), ("X-Excluded-Unscoped-Count", "1")],
     "X-Excluded-Unscoped-Count", "_duplicate"),
    ([("X-Total-Count", "25"), ("X-Export-Total-Count", "25"),
      ("X-Excluded-Unscoped-Count", "0"), ("X-Excluded-Unscoped-Count", "0")],
     "X-Excluded-Unscoped-Count", "_duplicate"),
    ([("X-Total-Count", "25"), ("X-Export-Total-Count", "26"),
      ("X-Excluded-Unscoped-Count", "1"), ("x-excluded-unscoped-count", "1")],
     "X-Excluded-Unscoped-Count", "_duplicate"),
    ([("X-Total-Count", "25"), ("X-Export-Total-Count", "27"),
      ("X-Excluded-Unscoped-Count", "2"), ("x-excluded-unscoped-count", "1")],
     "X-Excluded-Unscoped-Count", "_duplicate"),
    ([("X-Total-Count", "25"), ("X-Total-Count", "25"),
      ("X-Export-Total-Count", "26"), ("X-Excluded-Unscoped-Count", "1")],
     "X-Total-Count", "_duplicate"),
    ([("X-Total-Count", "25"), ("x-total-count", "24"),
      ("X-Export-Total-Count", "26"), ("X-Excluded-Unscoped-Count", "1")],
     "X-Total-Count", "_duplicate"),
    ([("X-Total-Count", "25"), ("X-Export-Total-Count", "26"),
      ("X-Export-Total-Count", "26"), ("X-Excluded-Unscoped-Count", "1")],
     "X-Export-Total-Count", "_duplicate"),
    ([("X-Total-Count", "25"), ("X-Export-Total-Count", "26"),
      ("x-export-total-count", "27"), ("X-Excluded-Unscoped-Count", "1")],
     "X-Export-Total-Count", "_duplicate"),
])
def test_count_header_rejects_duplicate_http_message_declarations(pairs, target, reason_suffix):
    message = _http_message(pairs)
    with pytest.raises(builder.check.Invalid) as exc_info:
        builder._count_header(message, target, "tasks")
    assert str(exc_info.value) == f"tasks.{target.lower()}{reason_suffix}"


@pytest.mark.parametrize("mapping,target", [
    ({"X-Total-Count": "25", "x-total-count": "25"}, "X-Total-Count"),
    ({"X-Total-Count": "25", "x-total-count": "24"}, "X-Total-Count"),
    ({"X-Export-Total-Count": "26", "x-export-total-count": "26"}, "X-Export-Total-Count"),
    ({"X-Export-Total-Count": "26", "x-export-total-count": "27"}, "X-Export-Total-Count"),
    ({"X-Excluded-Unscoped-Count": "1", "x-excluded-unscoped-count": "1"}, "X-Excluded-Unscoped-Count"),
    ({"X-Excluded-Unscoped-Count": "2", "x-excluded-unscoped-count": "1"}, "X-Excluded-Unscoped-Count"),
])
def test_count_header_rejects_mixed_case_dict_duplicates(mapping, target):
    with pytest.raises(builder.check.Invalid) as exc_info:
        builder._count_header(mapping, target, "tasks")
    assert str(exc_info.value) == f"tasks.{target.lower()}_duplicate"


@pytest.mark.parametrize("bad_value", [
    "2, 1", "1, 1", "0, 1, 0", "+1", "-1", "-0", "+0",
    " 1", "1 ", "1_0", "1.0", "\u0662", "\uff12", "",
    1, True, None, "9" * 5000,
])
def test_count_header_enforces_strict_non_negative_ascii_decimal(bad_value):
    with pytest.raises(builder.check.Invalid) as exc_info:
        builder._count_header({"X-Excluded-Unscoped-Count": bad_value}, "X-Excluded-Unscoped-Count", "tasks")
    message = str(exc_info.value)
    assert message == "tasks.x-excluded-unscoped-count"
    if isinstance(bad_value, str) and bad_value:
        assert bad_value not in message


def test_collect_reads_rejects_duplicates_on_all_three_sources_without_extra_requests():
    cases = [
        ("tasks", [
            ("X-Total-Count", "25"), ("X-Export-Total-Count", "27"),
            ("X-Excluded-Unscoped-Count", "2"), ("X-Excluded-Unscoped-Count", "1"),
        ], "tasks.x-excluded-unscoped-count_duplicate", 1),
        ("tasks", [
            ("X-Total-Count", "25"), ("X-Export-Total-Count", "27"),
            ("X-Excluded-Unscoped-Count", "0"), ("X-Excluded-Unscoped-Count", "1"),
            ("X-Excluded-Unscoped-Count", "0"),
        ], "tasks.x-excluded-unscoped-count_duplicate", 1),
        ("tasks", [
            ("X-Total-Count", "25"), ("X-Export-Total-Count", "26"),
            ("X-Excluded-Unscoped-Count", "2"),
        ], "tasks.excluded_unscoped_count", 1),
        ("runs", [
            ("X-Total-Count", "0"), ("X-Total-Count", "0"), ("X-Export-Total-Count", "0"),
        ], "runs.x-total-count_duplicate", 2),
        ("runs", [
            ("X-Total-Count", "0"), ("X-Export-Total-Count", "0"), ("x-export-total-count", "1"),
        ], "runs.x-export-total-count_duplicate", 2),
        ("entries", [
            ("X-Total-Count", "0"), ("x-total-count", "0"),
        ], "entries.x-total-count_duplicate", 3),
    ]
    for failing_source, bad_pairs, expected_err, expected_calls in cases:
        seen = []

        def fetch(url, token, tenant):
            del token, tenant
            path = url[len("https://research.internal"):]
            seen.append(path)
            if path == builder.SOURCES[failing_source]:
                rows = _count_rows(25) if failing_source == "tasks" else []
                return 200, _http_message(bad_pairs), rows
            if path == builder.SOURCES["tasks"]:
                return 200, _http_message([
                    ("X-Total-Count", "25"), ("X-Export-Total-Count", "26"), ("X-Excluded-Unscoped-Count", "1"),
                ]), _count_rows(25)
            return 200, _http_message([
                ("X-Total-Count", "0"), ("X-Export-Total-Count", "0"),
            ]), []

        with pytest.raises(builder.check.Invalid) as exc_info:
            builder.collect_reads("https://research.internal", "read-token", "tenant-dev", fetch=fetch)
        assert str(exc_info.value) == expected_err
        assert len(seen) == expected_calls


@pytest.mark.parametrize("task_count,export_total,excluded", [
    (25, 26, 1),
    (25, 25, 0),
    (0, 0, 0),
])
def test_two_end_wire_agreement_for_valid_single_counts(task_count, export_total, excluded):
    from services.control_plane.bff.command_adapters import base
    from services.control_plane.bff.research.routes.tasks import _scoped_tasks
    from services.research.tests.test_research_orchestrator_http_service import _strict_retry_jwt

    tasks_body = _count_rows(task_count)
    served_paths = []
    jwt_token = _strict_retry_jwt(
        secret="two-end-wire-count-header-secret-0123456789",
        sub="reader",
        roles=["viewer"],
        tenant_id="tenant-dev",
    )

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            served_paths.append(path)
            if path == builder.SOURCES["tasks"]:
                data = json.dumps(tasks_body).encode()
                extra = [
                    ("Cache-Control", "no-store"),
                    ("Cache-Control", "private"),
                    ("X-Custom", "first"),
                    ("x-custom", "second"),
                    ("X-Total-Count", str(task_count)),
                    ("X-Export-Total-Count", str(export_total)),
                    ("X-Excluded-Unscoped-Count", str(excluded)),
                ]
            else:
                data = b"[]"
                extra = [("X-Total-Count", "0"), ("X-Export-Total-Count", "0")]
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            for key, value in extra:
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        reads = builder.collect_reads(base_url, jwt_token, "tenant-dev", fetch=builder._http_get)
        assert reads["tasks"]["total"] == task_count
        assert reads["tasks"]["source_total"] == export_total
        assert reads["tasks"]["excluded_unscoped_count"] == excluded
        assert len(served_paths) == 3

        served_paths.clear()
        status, headers, body = base.http_request_json_with_headers(
            base_url + builder.SOURCES["tasks"],
            auth_token=jwt_token,
            tenant_id="tenant-dev",
        )
        assert status == 200 and len(served_paths) == 1
        scoped, viewer_excluded = _scoped_tasks(body, headers, "tenant-dev")
        assert len(scoped) == reads["tasks"]["total"] == task_count
        assert viewer_excluded == reads["tasks"]["excluded_unscoped_count"] == excluded
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("bad_pairs,target_lower", [
    ([("X-Total-Count", "25"), ("X-Export-Total-Count", "27"),
      ("X-Excluded-Unscoped-Count", "2"), ("X-Excluded-Unscoped-Count", "1")],
     "x-excluded-unscoped-count"),
    ([("X-Total-Count", "25"), ("X-Export-Total-Count", "27"),
      ("X-Excluded-Unscoped-Count", "0"), ("X-Excluded-Unscoped-Count", "1"),
      ("X-Excluded-Unscoped-Count", "0")],
     "x-excluded-unscoped-count"),
    ([("X-Total-Count", "25"), ("X-Export-Total-Count", "26"),
      ("X-Excluded-Unscoped-Count", "1"), ("x-excluded-unscoped-count", "1")],
     "x-excluded-unscoped-count"),
    ([("X-Total-Count", "25"), ("X-Total-Count", "25"),
      ("X-Export-Total-Count", "26"), ("X-Excluded-Unscoped-Count", "1")],
     "x-total-count"),
    ([("X-Total-Count", "25"), ("X-Export-Total-Count", "26"),
      ("x-export-total-count", "26"), ("X-Excluded-Unscoped-Count", "1")],
     "x-export-total-count"),
])
def test_two_end_wire_rejection_for_duplicate_count_headers(bad_pairs, target_lower):
    from services.control_plane.bff.command_adapters import base
    from services.research.tests.test_research_orchestrator_http_service import _strict_retry_jwt

    tasks_body = _count_rows(25)
    served_paths = []
    jwt_token = _strict_retry_jwt(
        secret="two-end-wire-count-header-secret-0123456789",
        sub="reader",
        roles=["viewer"],
        tenant_id="tenant-dev",
    )

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            served_paths.append(self.path.split("?")[0])
            data = json.dumps(tasks_body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            for key, value in bad_pairs:
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        with pytest.raises(builder.check.Invalid) as export_exc:
            builder.collect_reads(base_url, jwt_token, "tenant-dev", fetch=builder._http_get)
        assert str(export_exc.value) == f"tasks.{target_lower}_duplicate"
        assert served_paths == [builder.SOURCES["tasks"]]

        served_paths.clear()
        with pytest.raises(ValueError) as bff_exc:
            base.http_request_json_with_headers(
                base_url + builder.SOURCES["tasks"],
                auth_token=jwt_token,
                tenant_id="tenant-dev",
            )
        assert str(bff_exc.value) == f"Duplicate response count header: {target_lower}"
        assert served_paths == [builder.SOURCES["tasks"]]
    finally:
        server.shutdown()
        server.server_close()
