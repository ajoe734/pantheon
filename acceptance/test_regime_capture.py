"""Offline capture examples over stub GETs. No hosted call and no hosted evidence."""
import json
import os
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

from acceptance import persona_day, regime_capture as tool, regime_hosted
from acceptance.test_regime_hosted import DAY, JOB, PID, TENANT, capture  # noqa: F401 (fixture)
from services.control_plane.bff.models import OperatorIdentity, redact_evidence_refs, redact_ooda_packet_items
from services.registry import service as registry_service
from services.registry.regime import routes
from services.registry.regime.store import RegimeStore

ORIGINALS = ("evaluations", "strategies", "roster", "runs")


def listing(rows, token=None, total=None):
    return {"items": rows, "page_info": {"next_page_token": token, "total": len(rows) if total is None else total}}


class World:
    """The hosted read surface, built from the checker's own passing capture."""

    def __init__(self, data, root):
        self.data, self.root, self.seen = data, root, []
        self.root.mkdir()
        for name in ORIGINALS:
            self.save(name, data[name])
        row = {"id": PID, "tenantId": TENANT, "ownerLifecycleState": "paper_running"}
        self.routes = {
            "/bff/personas": listing([row]),
            "/bff/ooda/packets": listing(data["packets"]),
            f"/api/registry/regime/market-state/TW/{DAY}": data["market"],
            "/api/registry/entries/registry-a": {"entry": data["models"][0]},
        }
        for axis in ("volatility", "trend", "risk_appetite"):
            for horizon in ("short", "medium"):
                self.routes[f"/api/registry/strategies/regime-tw-{axis}-{horizon}/entries"] = []
        self.routes["/api/registry/strategies/regime-tw-volatility-short/entries"] = [{"entry": data["models"][0]}]

    def save(self, name, value):
        (self.root / (name + ".json")).write_text(json.dumps(value), encoding="utf-8")

    def fetch(self, path):
        self.seen.append(path)
        url = urlsplit(path)
        token = parse_qs(url.query).get("page_token")
        answer = self.routes.get(url.path + ("#" + token[0] if token else ""), 404)
        if isinstance(answer, int):
            raise persona_day.ProbeHttpError(f"read_failed:{answer}")
        return answer

    def run(self, out, **kwargs):
        options = {"bff": self.fetch, "registry": self.fetch, "originals": self.root, **kwargs}
        return tool.capture(tenant=TENANT, session=DAY, out=out, **options)


@pytest.fixture
def world(tmp_path, capture):  # noqa: F811
    return World(capture, tmp_path / "originals")


def verdict(out):
    return regime_hosted.evaluate(out, tenant=TENANT, session=DAY)


def assert_gap(report, out, name, code):
    assert report["files"][name] == {**report["files"][name], "status": "missing", "code": code}
    assert f"{name}.{code}" in report["missing"] and not report["complete"]
    assert not (out / f"{name}.json").exists()
    assert verdict(out)["exit_code"] == 1


def test_complete_capture_passes_the_checker(world, tmp_path):
    report = world.run(tmp_path / "out")
    assert report["complete"] and report["missing"] == []
    assert set(report["files"]) == set(regime_hosted.FILES)
    assert verdict(tmp_path / "out")["verdict"] == "passed"
    assert report["model_status"]["volatility/short"] == "approved"
    assert report["model_status"]["trend/short"] == "none_visible"
    assert not any("evaluate" in path for path in world.seen)


def test_report_holds_no_raw_records(world, tmp_path):
    text = json.dumps(world.run(tmp_path / "out"))
    for secret in (PID, "req-0", "run-a", "family-a", "registry-a", "reviewer-a", "decision-a"):
        assert secret not in text


def test_hosted_identity_alone_lists_every_gap(world, tmp_path):
    out = tmp_path / "out"
    report = world.run(out, registry=None, originals=None)
    assert report["missing"] == [
        "evaluations.no_read_interface", "market.registry_interface_unconfigured",
        "models.registry_interface_unconfigured", "roster.no_read_interface", "runs.no_read_interface",
        "strategies.no_read_interface"]
    assert report["counts"]["eligible_personas"] == 1
    assert set(report["model_status"].values()) == {"unknown"}
    assert "observe_regime" in report["files"]["evaluations"]["can_be_saved_by"]
    assert verdict(out)["exit_code"] == 1


@pytest.mark.parametrize("path,answer,name,code", [
    (f"/api/registry/regime/market-state/TW/{DAY}", 404, "market", "not_found"),
    (f"/api/registry/regime/market-state/TW/{DAY}", {"market_states": []}, "market", "empty_sample"),
    ("/api/registry/entries/registry-a", 403, "models", "permission_denied"),
    ("/api/registry/entries/registry-a", 404, "models", "not_found"),
    ("/bff/personas", 401, "roster", "permission_denied"),
    ("/bff/ooda/packets", 403, "packets", "permission_denied"),
    ("/bff/ooda/packets", 500, "packets", "read_failed"),
    ("/bff/ooda/packets", listing([]), "packets", "empty_sample"),
    ("/bff/ooda/packets", listing([], total=3), "packets", "truncated"),
    ("/bff/personas", listing([]), "roster", "empty_sample"),
    ("/bff/personas", listing([{"id": "x", "tenantId": "tenant-b"}]), "roster", "cross_tenant"),
])
def test_read_gaps(world, tmp_path, path, answer, name, code):
    world.routes[path] = answer
    assert_gap(world.run(tmp_path / "out"), tmp_path / "out", name, code)


def test_packet_pages_are_followed(world, tmp_path):
    first, second = world.data["packets"]
    world.routes["/bff/ooda/packets"] = listing([first], "1", 2)
    world.routes["/bff/ooda/packets#1"] = listing([second], total=2)
    assert world.run(tmp_path / "out")["files"]["packets"]["count"] == 2


@pytest.mark.parametrize("second", [404, listing([], "1", 2)])
def test_cut_off_pagination_keeps_nothing(world, tmp_path, second):
    world.routes["/bff/ooda/packets"] = listing(world.data["packets"][:1], "1", 2)
    world.routes["/bff/ooda/packets#1"] = second
    code = "not_found" if second == 404 else "truncated"
    assert_gap(world.run(tmp_path / "out"), tmp_path / "out", "packets", code)


def test_redacted_and_cross_tenant_packets(world, tmp_path):
    world.routes["/bff/ooda/packets"] = {**listing(world.data["packets"]), "meta": {"redacted_evidence_count": 1}}
    assert_gap(world.run(tmp_path / "a"), tmp_path / "a", "packets", "redacted")
    world.data["packets"][1]["tenant_id"] = "tenant-b"
    world.routes["/bff/ooda/packets"] = listing(world.data["packets"])
    assert_gap(world.run(tmp_path / "b"), tmp_path / "b", "packets", "cross_tenant")


def test_cross_tenant_model(world, tmp_path):
    world.data["models"][0]["owner_tenant"] = "tenant-b"
    report = world.run(tmp_path / "out")
    assert_gap(report, tmp_path / "out", "models", "cross_tenant")
    assert report["model_status"]["volatility/short"] == "none_visible"


def test_candidate_model_is_reported(world, tmp_path):
    world.data["models"][0]["artifact_state"] = "candidate"
    assert world.run(tmp_path / "out")["model_status"]["volatility/short"] == "candidate"
    assert verdict(tmp_path / "out")["exit_code"] == 1


@pytest.mark.parametrize("name,change,code", [
    ("evaluations", lambda v: [], "empty_sample"),
    ("evaluations", lambda v: [{**v[0], "response": {"detail": "refused"}}], "not_a_success_receipt"),
    ("evaluations", lambda v: [{**v[0], "tenant_id": "tenant-b"}, v[1]], "cross_tenant"),
    ("strategies", lambda v: [], "empty_sample"),
    ("strategies", lambda v: [v[0]["record"]], "owner_tenant_missing"),
    ("strategies", lambda v: v + [{**v[0], "owner_tenant": "tenant-b"}], "cross_tenant"),
    ("runs", lambda v: {}, "empty_sample"),
    ("runs", lambda v: {k: {**x, "hasMore": True} for k, x in v.items()}, "truncated"),
    ("runs", lambda v: {k: {**x, "total": 3} for k, x in v.items()}, "truncated"),
    ("roster", lambda v: {"jobs": {}}, "empty_sample"),
])
def test_original_gaps(world, tmp_path, name, change, code):
    world.save(name, change(world.data[name]))
    assert_gap(world.run(tmp_path / "out"), tmp_path / "out", name, code)


def with_second_persona(world, job="job-idle"):
    """A second enrolled persona whose job has a complete listing with no runs."""
    roster, listings = world.data["roster"], world.data["runs"]
    row = {"id": "persona-idle", "tenantId": TENANT, "ownerLifecycleState": "paper_running"}
    world.routes["/bff/personas"] = listing(world.routes["/bff/personas"]["items"] + [row])
    world.save("roster", {"jobs": {**roster["jobs"], "persona-idle": job}})
    world.save("runs", {**listings, "job-idle": {"entries": [], "total": 0, "hasMore": False}})


def assert_roster_gap(world, out, checker="incomplete_roster"):
    report = world.run(out)
    assert report["missing"] == ["runs.incomplete_roster"] and not report["complete"]
    kept = {name: json.loads((out / (name + ".json")).read_text(encoding="utf-8")) for name in ("roster", "runs")}
    saved = {name: json.loads((world.root / (name + ".json")).read_text(encoding="utf-8")) for name in kept}
    assert kept["runs"] == saved["runs"] and kept["roster"]["jobs"] == saved["roster"]["jobs"]  # never repaired
    assert verdict(out)["reasons"] == [f"runs.{checker}"]


def test_job_without_runs_is_part_of_a_complete_roster(world, tmp_path):
    with_second_persona(world)
    report = world.run(tmp_path / "out")
    assert report["complete"] and report["missing"] == []
    assert verdict(tmp_path / "out")["verdict"] == "passed"


@pytest.mark.parametrize("change,checker", [
    (lambda jobs, runs: (jobs, {"job-other": runs[JOB]}), "incomplete_roster"),  # same count and content, another key
    (lambda jobs, runs: (jobs, {**runs, "job-extra": runs[JOB]}), "incomplete_roster"),
    (lambda jobs, runs: ({"persona-other": JOB}, runs), "missing_or_invalid_field"),
    (lambda jobs, runs: ({**jobs, "persona-other": "job-other"},
                        {**runs, "job-other": {"entries": [], "total": 0, "hasMore": False}}), "incomplete_roster"),
    (lambda jobs, runs: ({PID: ["not-a-job-id"]}, runs), "missing_or_invalid_field"),
])
def test_roster_and_runs_must_name_the_same_jobs(world, tmp_path, change, checker):
    jobs, listings = change(world.data["roster"]["jobs"], world.data["runs"])
    world.save("roster", {"jobs": jobs})
    world.save("runs", listings)
    assert_roster_gap(world, tmp_path / "out", checker)


def test_missing_job_listing_is_a_gap(world, tmp_path):
    with_second_persona(world)
    world.save("runs", world.data["runs"])
    assert_roster_gap(world, tmp_path / "out")


def test_two_personas_sharing_a_job_is_a_gap(world, tmp_path):
    with_second_persona(world, job=JOB)
    world.save("runs", world.data["runs"])
    assert_roster_gap(world, tmp_path / "out")


def test_duplicate_persona_row_is_a_gap(world, tmp_path):
    world.routes["/bff/personas"] = listing(world.routes["/bff/personas"]["items"] * 2)
    assert_roster_gap(world, tmp_path / "out")


def test_absent_original(world, tmp_path):
    (world.root / "evaluations.json").unlink()
    assert_gap(world.run(tmp_path / "out"), tmp_path / "out", "evaluations", "no_existing_original")


def test_stale_output_directory_is_refused(world, tmp_path):
    world.run(tmp_path / "out")
    with pytest.raises(ValueError, match="out_not_empty"):
        world.run(tmp_path / "out")


def test_only_get_reaches_the_owners(world, tmp_path, monkeypatch, capsys):
    sent = []

    def call(request, kind):
        sent.append((request.get_method(), urlsplit(request.full_url).path))
        if kind == "auth":
            return {"access_token": "viewer-token"}
        url = urlsplit(request.full_url)
        return world.fetch(url.path + "?" + url.query)

    monkeypatch.setattr(persona_day, "_call", call)
    for key, value in {"BFF_URL": "http://bff", "VIEWER_CLIENT_ID": "viewer", "VIEWER_CLIENT_SECRET": "s3cret",
                       "REGISTRY_URL": "http://registry", "REGISTRY_TOKEN": "registry-token"}.items():
        monkeypatch.setenv("ACCEPTANCE_" + key, value)
    assert tool.main(["--session", DAY, "--tenant", TENANT, "--originals", str(world.root)]) == 0
    out = capsys.readouterr().out
    assert json.loads(out)["complete"] and "s3cret" not in out and "-token" not in out
    assert sent[0] == ("POST", "/bff/auth/dev-login")
    assert {method for method, _ in sent[1:]} == {"GET"}


ROOT = Path(__file__).resolve().parents[1]


def test_workflow_step_is_isolated_from_other_verdicts():
    text = (ROOT / ".github/workflows/persona-day-acceptance.yml").read_text()
    steps = yaml.safe_load(text)["jobs"]["persona-day"]["steps"]
    index, step = next((i, s) for i, s in enumerate(steps)
                       if "regime_originals_hosted.sh" in s.get("run", ""))
    assert step["if"] == "always()" and step["continue-on-error"] is True
    # Only the artifact upload follows, so no other verdict ever runs with the deploy key around.
    assert [s.get("uses") for s in steps[index + 1:]] == ["actions/upload-artifact@v4"]
    assert "DEV_DEPLOY_SSH" not in json.dumps(steps[:index]) and "rm -rf" in step["run"]
    assert step["env"]["ACCEPTANCE_SESSION"] == "${{ inputs.session }}"
    assert "inputs." not in step["run"]  # dispatch text reaches the shell as data only
    assert "ACCEPTANCE_REGISTRY" not in text  # no such read identity exists in the dev environment
    assert "regime-originals.json" in steps[-1]["with"]["path"] and steps[-1]["with"]["retention-days"] == 30


def test_host_script_only_reads():
    text = (ROOT / "acceptance/regime_originals_hosted.sh").read_text()
    assert set(re.findall(r"\bcompose (ps|cp|exec|up|down|run|restart|stop|start|rm|kill|build|pull)\b", text)) \
        == {"ps", "cp", "exec"}
    assert "--originals /work/originals" in text and "acceptance.regime_hosted /work/capture" in text
    assert "--read-only" in text and "--pull never" in text
    assert not re.search(r"regime/evaluate|sudo |docker (build|pull|push)|JWT_SECRET", text)


# --- the whole hosted script, over a fake ssh and docker and a local read surface ---------------

FAKE_DOCKER = """\
import json, os, shutil, subprocess, sys
state = os.environ["FAKE_STATE"]
args = sys.argv[1:]
with open(os.path.join(state, "calls"), "a") as log:
    log.write(json.dumps(args) + "\\n")
if args[0] == "inspect":
    seen = os.path.join(state, "inspected-" + args[-1])
    changed = os.path.exists(seen) and os.path.exists(os.path.join(state, "redeploy"))
    open(seen, "a").close()
    print("sha256:" + ("bb" if changed else "aa"))
elif args[0] == "compose":
    verb, rest = args[5], args[6:]
    if verb == "ps":
        print({"persona": "a1", "registry": "b2", "operator-bff": "c3"}[rest[-1]])
    elif verb == "cp":
        source = os.path.join(state, "persona", rest[0].split(":", 1)[1].lstrip("/"))
        if not os.path.isdir(source):
            sys.exit(1)
        shutil.copytree(source, rest[1])
    else:
        assert rest[:4] == ["-T", "registry", "python", "-"] and "RegimeStore" in sys.stdin.read()
        sys.stdout.write(open(os.path.join(state, "strategies.json")).read())
elif args[0] == "run":
    work = args[args.index("-v") + 1].rsplit(":", 1)[0]
    inner = [a.replace("/work/", work + "/") for a in args[args.index("--entrypoint") + 3:]]
    sys.exit(subprocess.call([os.environ["FAKE_PYTHON"], *inner], cwd=os.environ["FAKE_REPO"]))
"""


@pytest.fixture
def hosted(world, tmp_path):
    """Run acceptance/regime_originals_hosted.sh as the workflow does, against stand-ins for the VM."""
    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, body):
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def do_POST(self):
            self.reply(200, {"access_token": "viewer-token"})

        def do_GET(self):
            try:
                self.reply(200, world.fetch(self.path))
            except persona_day.ProbeHttpError:
                self.reply(404, {})

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"

    state, bin_dir, home, scratch = (tmp_path / n for n in ("state", "bin", "home", "scratch"))
    saved = state / "persona/data/bff/regime_originals" / TENANT / DAY
    for directory in (saved, bin_dir, scratch, home / "worktrees/dev-root"):
        directory.mkdir(parents=True)
    for name in ("evaluations", "roster", "runs"):
        (saved / (name + ".json")).write_text(json.dumps(world.data[name]))
    (state / "strategies.json").write_text(json.dumps(world.data["strategies"]))
    checkout = home / "worktrees/dev-root"
    (checkout / "docker-compose.yml").write_text("services: {}\n")
    git = ["git", "-C", str(checkout), "-c", "user.name=t", "-c", "user.email=t@t"]
    for command in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "x"]):
        subprocess.run(git + command, check=True)
    (state / "docker.py").write_text(FAKE_DOCKER)
    for name, body in (("docker", f'exec "{sys.executable}" "{state}/docker.py" "$@"'),
                       ("ssh", '[[ -e "$FAKE_STATE/offline" ]] && exit 255; exec bash -s')):
        (bin_dir / name).write_text("#!/usr/bin/env bash\n" + body + "\n")
        (bin_dir / name).chmod(0o755)
    for name in ("key", "known_hosts"):
        (state / name).write_text("x\n")
        (state / name).chmod(0o600)
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(home), "TMPDIR": str(scratch), "no_proxy": "*",
        "FAKE_STATE": str(state), "FAKE_PYTHON": sys.executable, "FAKE_REPO": str(ROOT),
        "DEV_DEPLOY_SSH_HOST": "dev-host", "DEV_DEPLOY_SSH_USER": "deploy",
        "DEV_DEPLOY_SSH_KEY_FILE": str(state / "key"),
        "DEV_DEPLOY_SSH_KNOWN_HOSTS_FILE": str(state / "known_hosts"),
        "PANTHEON_DEPLOY_WORKTREE_ROOT": str(home / "worktrees"),
        "ACCEPTANCE_TENANT_ID": TENANT, "ACCEPTANCE_SESSION": DAY, "ACCEPTANCE_BFF_URL": url,
        "ACCEPTANCE_VIEWER_CLIENT_ID": "viewer", "ACCEPTANCE_VIEWER_CLIENT_SECRET": "s3cret '$x",
        "ACCEPTANCE_REGISTRY_URL": url, "ACCEPTANCE_REGISTRY_TOKEN": "registry-token",
    }
    if os.environ.get("PYTHONPATH"):
        env["PYTHONPATH"] = os.environ["PYTHONPATH"]

    def run(**overrides):
        result = subprocess.run(["bash", str(ROOT / "acceptance/regime_originals_hosted.sh")], cwd=tmp_path,
                                env={**env, **overrides}, capture_output=True, text=True, timeout=120)
        assert list(scratch.glob("regime-originals.*")) == []  # removed on success and on failure
        output = result.stdout + result.stderr
        for raw in (PID, "req-0", "run-a", "family-a", "registry-a", "reviewer-a", "s3cret", "-token"):
            assert raw not in output
        report = json.loads(result.stdout)
        assert (result.returncode == 0) == (report["verdict"] == "passed")
        return report

    run.state, run.saved = state, saved
    yield run
    server.shutdown()


def test_hosted_script_passes_on_complete_originals(hosted):
    report = hosted()
    assert report["verdict"] == "passed" and report["gaps"] == []
    assert report["regime_hosted"]["verdict"] == "passed" and report["capture"]["complete"]
    assert report["capture"]["model_history"]["volatility/short"]
    assert report["deployment"]["before"] == report["deployment"]["after"]


@pytest.mark.parametrize("name", ["evaluations", "roster", "runs", "strategies"])
def test_hosted_script_never_passes_with_an_original_missing(hosted, name):
    if name == "strategies":
        (hosted.state / "strategies.json").write_text("")
    else:
        (hosted.saved / (name + ".json")).unlink()
    report = hosted()
    assert report["verdict"] == "not_passed"
    assert any(gap.startswith(name + ".") for gap in report["gaps"])


def test_hosted_script_without_registry_identity_lists_the_gap(hosted):
    report = hosted(ACCEPTANCE_REGISTRY_URL="", ACCEPTANCE_REGISTRY_TOKEN="")
    assert report["verdict"] == "not_passed"
    assert {"registry.read_identity_missing", "market.registry_interface_unconfigured",
            "models.registry_interface_unconfigured", "check.missing.market.json"} <= set(report["gaps"])


def test_hosted_script_fails_when_the_deployment_changes(hosted):
    (hosted.state / "redeploy").touch()
    report = hosted()
    assert report["verdict"] == "not_passed" and report["gaps"] == ["deployment.changed_during_run"]
    assert report["regime_hosted"]["verdict"] == "passed"


def test_hosted_script_reports_a_lost_connection(hosted):
    (hosted.state / "offline").touch()
    report = hosted()
    assert report["verdict"] == "not_passed" and "host.connection_failed" in report["gaps"]


def test_hosted_script_rejects_a_shell_shaped_session(hosted):
    report = hosted(ACCEPTANCE_SESSION="$(touch pwned)")
    assert "scope.invalid" in report["gaps"]
    assert not (hosted.state / "calls").exists()


# --- the three hosted gaps, reproduced with the owners' own code -------------------------------


def native_store(data):
    """The real RegimeStore holding the sample's strategy row."""
    store = RegimeStore()
    for row in data["strategies"]:
        store._regimes.put(row["record"]["regime_id"], row)
    return store


def test_public_states_route_drops_the_outer_row(world, tmp_path, monkeypatch):
    store = native_store(world.data)
    monkeypatch.setattr(routes, "get_regime_store", lambda: store)
    monkeypatch.setattr(registry_service, "_strategy_spec_read_scope", lambda *_: (None, TENANT))
    monkeypatch.setattr(routes, "_scoped", lambda ctx, row: row["owner_tenant"] == TENANT)
    public = routes.read_states(strategy_id=None, session=DAY, market="TW", authorization=None, x_tenant_id=None)
    assert public["regime_states"] == [world.data["strategies"][0]["record"]]

    for saved, code in ((public, "invalid_payload"), (public["regime_states"], "owner_tenant_missing")):
        world.save("strategies", saved)
        out = tmp_path / code
        assert_gap(world.run(out), out, "strategies", code)
    (tmp_path / "owner_tenant_missing" / "strategies.json").write_text(json.dumps(public["regime_states"]))
    assert verdict(tmp_path / "owner_tenant_missing")["reasons"] == ["strategies.outer_row_missing"]


def test_bff_redaction_of_sample_packets_is_a_gap(world, tmp_path):
    packets = json.loads(json.dumps(world.data["packets"]))
    packets[0]["evidence_refs"] = ["evidence://unresolved"]
    items, count = redact_ooda_packet_items(
        OperatorIdentity(operator_id="viewer", roles=["viewer"]), packets,
        redact_fn=redact_evidence_refs, capabilities_fn=lambda _: [])
    assert count > 0
    world.routes["/bff/ooda/packets"] = {**listing(items), "meta": {"redacted_evidence_count": count}}
    assert_gap(world.run(tmp_path / "out"), tmp_path / "out", "packets", "redacted")


def export(monkeypatch, capsys, store, *, backend="postgres"):
    """Execute the printed export script against ``store`` in place of the Postgres tables."""
    seen = {}

    def postgres(dsn, *, bootstrap=True):
        seen.update(dsn=dsn, bootstrap=bootstrap, options=os.environ.get("PGOPTIONS"))
        if store is None:
            raise RuntimeError("password=hunter2")
        return store

    monkeypatch.setattr(RegimeStore, "postgres", staticmethod(postgres))
    monkeypatch.setenv("PGOPTIONS", "")
    monkeypatch.setenv("REGISTRY_STORE_BACKEND", backend)
    monkeypatch.setenv("REGISTRY_STORE_DSN", "postgresql://stub")
    monkeypatch.setattr(sys, "argv", ["-", TENANT, DAY])
    assert tool.main(["--print-strategy-export"]) == 0
    exec(compile(capsys.readouterr().out, "export", "exec"), {})
    return capsys.readouterr().out, seen


def test_export_keeps_whole_rows_of_this_tenant_and_day(world, tmp_path, monkeypatch, capsys):
    row = world.data["strategies"][0]
    store = native_store(world.data)

    def add(rid, **outer):
        record = {**row["record"], "regime_id": rid, "strategy_id": rid}
        store._regimes.put(rid, {**row, "record": record, **outer})

    add("foreign", owner_tenant="tenant-b")
    add("other-day", session="2026-12-01")
    out, seen = export(monkeypatch, capsys, store)
    assert json.loads(out) == [row]
    assert seen == {"dsn": "postgresql://stub", "bootstrap": False,
                    "options": "-c default_transaction_read_only=on"}
    (world.root / "strategies.json").write_text(out)
    report = world.run(tmp_path / "out")
    assert report["complete"] and verdict(tmp_path / "out")["verdict"] == "passed"

    add("builtin", owner_tenant="__builtin__")
    (world.root / "strategies.json").write_text(export(monkeypatch, capsys, store)[0])
    assert_gap(world.run(tmp_path / "builtin"), tmp_path / "builtin", "strategies", "cross_tenant")


@pytest.mark.parametrize("backend,store,code", [
    ("memory", None, "registry_store_not_durable"), ("postgres", None, "registry_read_failed")])
def test_export_fails_with_a_fixed_code(monkeypatch, capsys, backend, store, code):
    with pytest.raises(SystemExit) as failure:
        export(monkeypatch, capsys, store, backend=backend)
    assert failure.value.code == code and capsys.readouterr().out == ""


def test_print_export_runs_isolated():
    result = subprocess.run(
        [sys.executable, "-I", "acceptance/regime_capture.py", "--print-strategy-export"],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0 and result.stdout == tool.STRATEGY_EXPORT


# --- wrong day, duplicates, missing rows, model gaps, forged references ------------------------


def other_day_receipt(receipts):
    return [{**receipts[0], "response": {**receipts[0]["response"], "session": "2026-12-01"}}, receipts[1]]


@pytest.mark.parametrize("name,change,code", [
    ("evaluations", other_day_receipt, "wrong_session"),
    ("evaluations", lambda v: [v[0], v[0]], "duplicate_row"),
    ("strategies", lambda v: [{**v[0], "session": "2026-12-01"}], "wrong_session"),
    ("strategies", lambda v: [{**v[0], "market": "US"}], "wrong_session"),
    ("strategies", lambda v: v * 2, "duplicate_row"),
])
def test_wrong_day_and_duplicate_originals(world, tmp_path, name, change, code):
    world.save(name, change(world.data[name]))
    assert_gap(world.run(tmp_path / "out"), tmp_path / "out", name, code)


def test_wrong_day_market_and_duplicate_packets(world, tmp_path):
    path = f"/api/registry/regime/market-state/TW/{DAY}"
    world.routes[path] = {**world.data["market"], "session": "2026-12-01"}
    assert_gap(world.run(tmp_path / "a"), tmp_path / "a", "market", "wrong_session")
    world.routes[path] = world.data["market"]
    world.routes["/bff/ooda/packets"] = listing(world.data["packets"] * 2)
    assert_gap(world.run(tmp_path / "b"), tmp_path / "b", "packets", "duplicate_row")


def assert_listed(world, out, gap):
    report = world.run(out)
    assert gap in report["missing"] and not report["complete"]
    assert verdict(out)["exit_code"] == 1
    return report


def test_strategy_row_named_by_a_receipt_but_absent(world, tmp_path):
    row = world.data["strategies"][0]
    record = {**row["record"], "regime_id": "regime:unnamed", "strategy_id": "family-b"}
    world.save("strategies", [{**row, "record": record}])
    assert_listed(world, tmp_path / "out", "strategies.rows_missing")


def test_single_receipt_is_listed(world, tmp_path):
    world.save("evaluations", world.data["evaluations"][:1])
    assert_listed(world, tmp_path / "out", "evaluations.two_receipts_required")


@pytest.mark.parametrize("field,gap", [
    ("evaluation_summary", "models.validation_report_missing"),
    ("approval_evidence", "models.approval_missing"),
    ("version", "models.model_version_missing"),
])
def test_incomplete_model_entry_is_listed(world, tmp_path, field, gap):
    world.data["models"][0].pop(field)
    assert_listed(world, tmp_path / "out", gap)


def test_refused_history_is_recorded_without_free_text(world, tmp_path):
    model = world.data["models"][0]
    model["artifact_state"] = "candidate"
    report = model["evaluation_summary"]["validation"]
    report.update(status="refused", reason="Some free text about family-a")
    report["gates"]["history"]["value"] = 900
    result = assert_listed(world, tmp_path / "out", "models.no_approved_model")
    assert result["model_history"] == {"volatility/short": [
        {"artifact_state": "candidate", "validation_status": "refused", "reason": None, "history_sessions": 900}]}
    assert "family-a" not in json.dumps(result)


def stored_validation(report):
    entry = {"artifact_state": "candidate", "evaluation_summary": {"validation": report}}
    return tool.validation_summary(entry)


@pytest.mark.parametrize("horizon", ["short", "medium"])
@pytest.mark.parametrize("status,reason,config", [
    ("validated", "validation_passed", {"max_switches_per_year": 20.0}),
    ("insufficient_history", "history_short:{n}<{need}", {"min_training_years": 30.0}),
    ("failed", "gates_failed:switches_per_year", {"max_switches_per_year": 0.1}),
])
def test_real_research_payload_is_summarised(horizon, status, reason, config):
    """fit_and_validate and prepare_regime_model_payload as they are; skipped without training libraries."""
    pytest.importorskip("statsmodels")
    pytest.importorskip("ruptures")
    from services.research.regime import features as F, registration as R, validation as V
    from services.research.tests.test_regime_research_route import DECISION_TIME, small_config, synthetic_observations

    config = small_config(**config)
    observations, _, _ = synthetic_observations(1600, seed=5)
    inputs = F.build_volatility_inputs(observations, decision_time=DECISION_TIME, horizon=horizon, config=config)
    model, report = V.fit_and_validate(inputs, config)
    payload = R.prepare_regime_model_payload(model, report, input_refs=inputs.input_refs, config=config)["payload"]
    entry = json.loads(json.dumps(payload))
    stored = entry["evaluation_summary"]["validation"]
    rows, cadence = stored["sessions"], stored["protocol"]["cadence_sessions"]
    assert cadence == {"short": 1, "medium": 5}[horizon]
    if status == "insufficient_history":
        assert stored["gates"] == {}
        reason = reason.format(n=rows, need=stored["protocol"]["min_training_rows"] + stored["protocol"]["refit_rows"])
    else:
        assert type(stored["gates"]["history"]["value"]) is float
    summary = tool.validation_summary(entry)
    assert summary == {"artifact_state": "draft", "validation_status": status, "reason": reason,
                       "history_sessions": rows * cadence}
    assert type(summary["history_sessions"]) is int
    assert "models.validation_report_missing" not in tool.model_gaps([entry])


@pytest.mark.parametrize("value,expected", [
    (3640.0, 3640), (3640, 3640), (3640.5, None), (True, None), (float("nan"), None), (float("inf"), None),
    (0, None), (-5.0, None), ("3640", None),
])
def test_history_depth_is_a_whole_finite_number_and_never_replaced(value, expected):
    """A value that is present is judged as it is; report rows do not stand in for a bad one."""
    report = {"gates": {"history": {"value": value}}, "sessions": 799, "protocol": {"cadence_sessions": 5}}
    assert stored_validation(report)["history_sessions"] == expected


@pytest.mark.parametrize("sessions,cadence,expected", [
    (799, 1, 799), (727, 5, 3635), (799.0, 1.0, 799), (0, 1, None), (799, 0, None), (True, 1, None),
    (799, True, None), (7.5, 1, None), (799, None, None), (None, 1, None), (float("inf"), 1, None),
])
def test_history_depth_from_report_rows_without_a_history_gate(sessions, cadence, expected):
    report = {"gates": {}, "sessions": sessions, "protocol": {"cadence_sessions": cadence}}
    assert stored_validation(report)["history_sessions"] == expected


@pytest.mark.parametrize("reason,kept", [
    ("validation_passed", "validation_passed"),
    ("history_short:799<2572", "history_short:799<2572"),
    ("gates_failed:history,refits", "gates_failed:history,refits"),
    ("gates_failed:switches_per_year,expected_duration_sessions,label_stability",
     "gates_failed:switches_per_year,expected_duration_sessions,label_stability"),
    ("axis_unavailable:secret detail", "axis_unavailable"),
    ("fit_failed:secret detail\nsecond line", "fit_failed"),
    ("cadence_invalid:secret detail", "cadence_invalid"),
    ("final_fit_failed:secret detail", "final_fit_failed"),
    ("history_short:799<2572;final_fit_failed:secret detail", "history_short:799<2572;final_fit_failed"),
    ("history_short:secret", None), ("history_short:799<2572 secret", None),
    ("history_short:799<2572;secret", None), ("gates_failed:secret", None),
    ("gates_failed:history,secret", None), ("gates_failed:", None), ("secret_detail", None),
    ("Some free text about family-a", None), ("other_error:secret", None), (None, None), (7, None),
])
def test_only_structured_reason_codes_are_copied(reason, kept):
    assert stored_validation({"reason": reason})["reason"] == kept


def test_unreadable_model_status_is_not_called_unapproved(world, tmp_path):
    report = world.run(tmp_path / "out", registry=None)
    assert "models.no_approved_model" not in report["missing"] and report["model_history"] == {}


def test_forged_reference_is_refused_after_a_complete_capture(world, tmp_path):
    packet = world.data["packets"][1]
    text = json.dumps(packet).replace(world.data["strategies"][0]["record"]["regime_id"], "regime:TW:forged")
    world.routes["/bff/ooda/packets"] = listing([world.data["packets"][0], json.loads(text)])
    assert world.run(tmp_path / "out")["complete"]
    report = verdict(tmp_path / "out")
    assert report["exit_code"] == 1 and report["reasons"] == ["packets[1].dangling_or_inactive_ref"]
