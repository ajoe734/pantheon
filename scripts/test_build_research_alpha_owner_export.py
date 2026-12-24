"""Only synthetic reads. DEV-4's fixture builds the DEV-3 sample in a child process."""
from copy import deepcopy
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
import runpy, sys
script, root = sys.argv[1:3]
del sys.argv[1:3]
sys.path.insert(0, root)
import psycopg
from services.control_plane.bff.persona_provisioning import ProvisioningRecord
from services.control_plane.bff.tests.test_persona_directory_ledger_reuse import _SQLDouble
def row(pid, tenant):
    return ProvisioningRecord(
        tenant_id=tenant, idempotency_key=pid, request_hash=pid, normalized_name=pid, persona_id=pid,
        request_payload={"name": pid, "tenant_id": tenant, "requested_by": "operator"}, state="succeeded",
        current_step="authoritative_readback", references={}, created_at="2026-11-10T00:00:00Z",
        updated_at="2026-11-10T00:00:00Z")
psycopg.connect = _SQLDouble([row("ledger-only", "tenant-a"), row("ledger-foreign", "other")]).connect
sys.path.pop(0)
sys.argv[0] = script
runpy.run_path(script, run_name="__main__")
"""


@pytest.fixture
def owners(raw):
    """Loopback Research and Persona owners. ``faults`` maps a path to a status or a replacement body."""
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
    head += ["-c", _CLI_WITH_LEDGER, script, str(Path(script).parents[1])] if ledger else [script]
    return subprocess.run(
        head + ["--authorized", "--tenant-id", "tenant-a", "--served-pair", "a" * 40, "b" * 40]
        + (["--collect-url=" + url] if joined else ["--collect-url", url]),
        input="read-token\n", text=True, cwd=cwd, timeout=60, capture_output=True,
        env={"GIT_SHA": "a" * 40, "BFF_DATA_DIR": str(cwd / "bff"), "PANTHEON_PERSONA_API_URL": url,
             "PANTHEON_PERSONA_PROVISIONING_STORE_BACKEND": "postgres",
             "PANTHEON_PERSONA_PROVISIONING_STORE_DSN": "host=127.0.0.1 port=1 connect_timeout=2", **env})


@pytest.mark.parametrize("joined", [False, True])
def test_collect_cli_reads_the_real_persona_directory(owners, raw, tmp_path, joined):
    url, _, seen, tenants = owners
    result = _collect_cli(url, tmp_path, joined=joined)
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    # The Persona owner's rows and the durable ledger's, for this tenant only.
    assert {p["persona_id"] for p in out["personas"]["body"]} == {"probe", "test", "ledger-only"}
    assert out["personas"]["total"] == 3
    assert out["tasks"]["total"] == 7 and out["runs"]["total"] == 3
    assert {(token, tenant) for _, token, tenant in seen} == {("read-token", "tenant-a")}
    assert set(tenants) == {"tenant-a"}
    assert "private" not in result.stdout and "read-token" not in result.stdout + result.stderr
    # Either spelling keeps the container's data directory instead of the offline mode's cwd.
    assert {p.name for p in tmp_path.iterdir()} <= {"bff"}


@pytest.mark.parametrize("fault,reason", [
    ("persona_down", "persona_directory_unavailable.PersonaWriteOwnerUnavailable"),
    ("persona_unconfigured", "persona_directory_unavailable.PersonaWriteOwnerUnavailable"),
    ("ledger_down", "persona_directory_unavailable.HTTPException|persona_directory_unavailable.OperationalError"),
    ("ledger_in_memory", "persona_directory_not_durable"),
    ("research_denied", "owner_read_http_403"),
])
def test_collect_cli_names_the_failure_and_prints_no_export(owners, tmp_path, fault, reason):
    url, faults, _, _ = owners
    env = {}
    if fault == "persona_down":
        faults["/api/personas"] = 503
    elif fault == "persona_unconfigured":
        env["PANTHEON_PERSONA_API_URL"] = ""
    elif fault == "ledger_in_memory":
        env["PANTHEON_PERSONA_PROVISIONING_STORE_BACKEND"] = "memory"
    elif fault == "research_denied":
        faults[builder.SOURCES["runs"]] = 403
    result = _collect_cli(url, tmp_path, ledger=not fault.startswith("ledger"), **env)
    assert result.returncode == 1 and not result.stdout
    assert result.stderr.strip().splitlines()[-1] in {"invalid owner capture: " + r for r in reason.split("|")}
    assert "Traceback" not in result.stderr and "read-token" not in result.stderr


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
