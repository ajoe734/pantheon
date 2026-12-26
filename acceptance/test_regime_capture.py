"""Offline capture examples over stub GETs. No hosted call and no hosted evidence."""
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from acceptance import persona_day, regime_capture as tool, regime_hosted
from acceptance.test_regime_hosted import DAY, JOB, PID, TENANT, capture  # noqa: F401 (fixture)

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


def test_workflow_step_is_isolated_from_other_verdicts():
    text = (Path(__file__).resolve().parents[1] / ".github/workflows/persona-day-acceptance.yml").read_text()
    step = text.split("acceptance/regime_capture.py")[0].rsplit("\n      - ", 1)[1]
    assert "continue-on-error: true" in step and "if: always()" in step
    assert "regime-capture.json" in text
