"""Offline owner/BFF comparisons using the real projection helpers on synthetic data."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.verify_research_alpha_owner_reads import verify_snapshot
from services.control_plane.bff.console_gap.alpha_factory import (
    _build_alpha_factory_payload, _classify_cards, _project_alpha_factory_card,
)
from services.control_plane.bff.research.routes.tasks import _project_task_detail, _project_task_item

NOW = "2026-12-01T00:00:00Z"
TENANT = "tenant-a"
SOURCE = {"status": "ok", "source": "research_orchestrator"}


def capture(body, **request):
    result = dict(tenant_id=TENANT, captured_at=NOW, http_status=200, request=request, body=body)
    if isinstance(body, list):
        result["total"] = len(body)
    return result


def sample():
    def task(tid, **extra):
        return dict(dict(tenant_id=TENANT, task_id=tid, status="ready", task_type="rapid_eval",
                         title=None, created_at=NOW, constraints={}), **extra)

    tasks = [task("a"), task("b", constraints={"tenant_id": TENANT}), task("c", title="Acceptance test"),
             task("d", task_type="collector_query_plan"), task("e", data_scope="synthetic"),
             task("f"), task("g", dataset_lineage={"persona_ids": ["probe", "test"]})]
    del tasks[1]["tenant_id"]
    old = dict(run_id="run-z", task_id="b", status="failed", adapter="manual", dispatch_mode="manual",
               requested_mode="manual", created_at=NOW, updated_at=NOW)
    latest = dict(old, run_id="run-b", tenant_id=TENANT, adapter="vectorbt", dispatch_mode="real",
                  requested_mode="real", status="completed", updated_at="2026-12-01T00:00:01Z",
                  metadata={"replication_gate": {"passed": True}})
    runs = [latest, old, dict(old, run_id="stub", task_id="f", adapter="stub")]
    entry = dict(tenant_id=TENANT, admission_id="adm", strategy_id="strategy", strategy_spec_id="spec:x:y",
                 status="admitted", admission_status="admitted", queue_status="completed",
                 experiment_task_id="experiment", experiment_run_ids=["run-b"],
                 authority_task_id="authority", authority_run_ids=["other"], approval_decision_id="approval")
    entries = [entry, dict(entry, admission_id="unqueued", strategy_spec_id="spec:v2",
                           queue_status=None, experiment_run_ids=None),
               dict(entry, admission_id="doc", strategy_spec_id="spec:v3", experiment_run_ids=["other"])]
    snap = dict(tasks=dict(capture(tasks), excluded_unscoped_count=1), runs=capture(runs), entries=capture(entries),
                personas=capture([dict(persona_id="probe", data_scope="unknown", release_probe=True),
                                  dict(persona_id="test", data_scope="test", release_probe=False)]),
                research_pages=[], details=[], alpha_pages=[])
    for i, t in enumerate([tasks[1], tasks[0]]):
        owner = [r for r in runs if r["task_id"] == t["task_id"]]
        meta = dict(snapshot_at=NOW, status="ok", excluded_unscoped_count=1)
        detail = _project_task_detail(t, owner)
        snap["details"].append(capture(dict(**detail, data=detail, task=detail, meta=dict(
            meta, surfaces={"research_tasks": dict(SOURCE, **meta)})), task_id=t["task_id"]))
        items = [_project_task_item(t, owner)]
        token = None if i else "1"
        meta.update(hidden_non_real_count=4)
        meta["surfaces"] = {"research_tasks": dict(SOURCE, **meta)}
        info = dict(total=2, page_size=1, next_page_token=token)
        body = dict(items=items, tasks=items, data=items, page_info=info, next_page_token=token, meta=meta)
        snap["research_pages"].append(capture(body, view="research", include_non_real=False,
                                              page_size=1, page_token="1" if i else None))
    cards = [_project_alpha_factory_card(e) for e in entries]
    docs = _classify_cards(cards, {e["admission_id"]: e for e in entries}, [latest])
    for page in (1, 2):
        body = _build_alpha_factory_payload(
            NOW, all_cards=cards, page=page, page_size=2, lane=None, surface=SOURCE,
            extra_surfaces={"alpha_factory_runs": dict(SOURCE, runs_used=1)},
            discovered=[dict(lane="discovered", id="d", kind="research_demand")],
            searches=[dict(lane="scaffolded", id="search", kind="template_search")],
            document_checked=docs, counts={"passes": dict(value=1, status="ok")})
        snap["alpha_pages"].append(capture(body, page=page, page_size=2))
    # JSON roundtrip removes Python aliases between the repeated views.
    return json.loads(json.dumps(snap))


@pytest.mark.parametrize("path,value", [
    ("research_pages.1.request.page_token", "2"),
    ("research_pages.0.request.view", "all"),
    ("research_pages.0.request.include_non_real", True),
    ("research_pages.0.body.next_page_token", None),
    ("research_pages.1.body.page_info.total", 1),
    ("research_pages.1.body.items.0.task_id", "b"),
    ("research_pages.0.body.items.0.run_count", True),
    ("research_pages.0.body.items.0.latest_run.run_id", "run-z"),
    ("research_pages.0.body.meta.hidden_non_real_count", 3),
    ("research_pages.0.body.meta.surfaces.research_tasks.status", "unavailable"),
    ("research_pages.1.tenant_id", "other"),
    ("tasks.body.1.constraints.tenant_id", "other"),
    ("tasks.body.0.tenant_id", "other"),
    ("tasks.body.4.data_scope", "regular"),
    ("tasks.body.2.title", None),
    ("tasks.body.1.task_id", "a"),
    ("tasks.body.1.id", "unrelated"),
    ("tasks.total", 6),
    ("runs.body.0.run_id", "run-z"),
    ("runs.next_cursor", "unfinished"),
    ("runs.body.0.task_id", "a"),
    ("runs.body.0.tenant_id", "other"),
    ("runs.body.0.metadata.replication_gate.passed", 1),
    ("runs.body.0.metadata.replication_gate.passed", False),
    ("runs.body.0.status", "canceled"),
    ("runs.http_status", 503),
    ("runs.captured_at", "2026-12-01T00:05:01Z"),
    ("runs.body", None),
    ("personas.body.0.release_probe", False),
    ("details.0.request.task_id", "a"),
    ("details.0.body.meta.snapshot_at", "2026-11-30T23:54:59Z"),
    ("details.0.body.data.runs.0.task_id", "a"),
    ("details.0.body.runs.1.run_id", "run-z"),
    ("details.0.body.task.runs", []),
    ("details.0.body.data.runs.0.tenant_id", "other"),
    ("details.0.body.data.is_non_real", True),
    ("alpha_pages.1.request.page", 1),
    ("alpha_pages.0.body.page_info.next_page_token", None),
    ("alpha_pages.1.body.items", []),
    ("alpha_pages.0.body.data.replicated", []),
    ("alpha_pages.0.body.data.replicated.0.id", "fake"),
    ("alpha_pages.0.body.data.replicated.0.strategy_id", "fake"),
    ("alpha_pages.0.body.data.replicated.0.lineage.authority_run_ids", ["run-b"]),
    ("alpha_pages.1.body.data.lanes.2.items.0.strategy_spec_id", "other"),
    ("alpha_pages.1.body.data.lanes.2.items.0.tenant_id", "other"),
    ("alpha_pages.0.body.data.lanes.2.id", "scaffolded"),
    ("alpha_pages.1.body.data.counts.passes.value", True),
    ("alpha_pages.1.body.meta.surfaces.alpha_factory.status", "unavailable"),
    ("alpha_pages.1.body.meta.surfaces.alpha_factory_runs.status", "unavailable"),
    ("alpha_pages.0.body.meta.filters.lane", "replicated"),
    ("entries.body.0.experiment_run_ids", ["other"]),
    ("entries.body.0.queue_status", "pending"),
    ("entries.body.0.queue_status", False),
    ("entries.body.0.strategy_id", None),
    ("entries.body.1.strategy_spec_id", "spec:x:y"),
    ("entries.body.1.admission_id", "adm"),
    ("entries.body.0.tenant_id", "other"),
    ("entries.http_status", 403),
])
def test_reject_changed_fact(path, value):
    data = sample()
    target = data
    *parents, field = path.split(".")
    for key in parents:
        target = target[int(key) if key.isdigit() else key]
    target[field] = value
    report = verify_snapshot(data, TENANT)
    assert not report["passed"] and report["failures"]


@pytest.mark.parametrize("key", ["tasks", "runs", "entries", "research_pages", "details", "alpha_pages", "personas"])
def test_missing_is_unverified(key):
    data = sample()
    del data[key]
    assert not verify_snapshot(data, TENANT)["passed"]


@pytest.mark.parametrize("key", ["research_pages", "details", "alpha_pages"])
def test_incomplete_or_repeated_page(key):
    data = sample()
    data[key].pop()
    assert not verify_snapshot(data, TENANT)["passed"]
    data[key].append(data[key][0])
    assert not verify_snapshot(data, TENANT)["passed"]


@pytest.mark.parametrize("key", ["tasks", "runs", "entries"])
def test_empty_sample(key):
    data = sample()
    data[key] = dict(data[key], total=0, body=[])
    assert not verify_snapshot(data, TENANT)["passed"]


def test_no_matching_entry_even_with_same_strategy():
    data = sample()
    data["entries"]["body"].pop(0)
    data["entries"]["total"] -= 1
    report = verify_snapshot(data, TENANT)
    assert "alpha.replicated[0].no_entry" in report["failures"]


def test_misbound_run_in_every_detail_alias():
    data = sample()
    body = data["details"][0]["body"]
    for row in (body, body["data"], body["task"]):
        row["runs"][0]["task_id"] = "a"
    assert verify_snapshot(data, TENANT)["failures"] == ["details[0].runs[0].task_id"]


def test_real_projection_with_hidden_and_zero_run_tasks():
    report = verify_snapshot(sample(), TENANT)
    assert report["passed"], report
    assert report["counts"] == dict(owner_tasks=7, owner_runs=3, visible_tasks=2, visible_runs=2,
                                    excluded_unscoped=1, detail_runs=2,
                                    hidden=4, collector_checks=1, research_pages=2, listed=2, details=2,
                                    entries=3, admission_cards=3, alpha_runs_used=1, expected_replicated=1,
                                    replicated=1, replicated_lane=1, alpha_pages=2)


def test_legacy_id_and_optional_task_fields():
    data = sample()
    task = data["tasks"]["body"][0]
    task["id"] = task.pop("task_id")
    del task["task_type"], task["title"]
    run = data["runs"]["body"][0]
    run["id"] = run.pop("run_id")
    page = data["research_pages"][1]["body"]
    for key in ("tasks", "items", "data"):
        page[key][0]["task_type"] = None
    detail = data["details"][1]["body"]
    for row in (detail, detail["data"], detail["task"]):
        row["task_type"] = None
    assert verify_snapshot(data, TENANT)["passed"]


def test_no_positive_research_sample_even_when_every_owner_task_is_filtered():
    data = sample()
    for task in data["tasks"]["body"][:2]:
        task["constraints"]["data_scope"] = "test"
    data["details"] = []
    data["research_pages"].pop()
    page = data["research_pages"][0]["body"]
    page.update(items=[], data=[], tasks=[], next_page_token=None)
    page["page_info"].update(total=0, next_page_token=None)
    for meta in (page["meta"], page["meta"]["surfaces"]["research_tasks"]):
        meta["hidden_non_real_count"] = 6
    assert verify_snapshot(data, TENANT)["failures"] == ["research.empty_sample"]


def test_owner_gate_does_not_follow_authority_run_ids():
    data = sample()
    entry = data["entries"]["body"][0]
    entry.update(experiment_run_ids=["other"], authority_run_ids=["run-b"])
    assert "alpha.replicated[0].classification" in verify_snapshot(data, TENANT)["failures"]


def test_gate_outside_newest_200_is_ignored_but_embedded_gate_counts():
    data = sample()
    for i in range(200):
        data["runs"]["body"].append(dict(data["runs"]["body"][0], run_id=f"z{i}", task_id="d", metadata={}))
    data["runs"]["total"] += 200
    for page in data["alpha_pages"]:
        page["body"]["meta"]["surfaces"]["alpha_factory_runs"].update(runs_used=200, truncated=True)
    assert "alpha.empty_sample" in verify_snapshot(data, TENANT)["failures"]
    data["entries"]["body"][0]["replication_gate"] = {"passed": True}
    assert verify_snapshot(data, TENANT)["passed"]


def test_cli(tmp_path):
    path = tmp_path / "capture.json"
    cmd = [sys.executable, str(Path(__file__).with_name("verify_research_alpha_owner_reads.py")),
           "--tenant-id", TENANT, "--snapshot", str(path)]
    data = sample()
    for content, code in ((json.dumps(data), 0), ('{"tasks":[],"tasks":[]}', 1),
                          (json.dumps(data).replace("tenant-a", "private-marker"), 1)):
        path.write_text(content)
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        assert result.returncode == code
        assert json.loads(result.stdout)["passed"] is (code == 0)
        assert not result.stderr and "private-marker" not in result.stdout


def _hosted_legacy_parent_snapshot():
    snap = json.loads(json.dumps(sample()).replace(TENANT, "tenant-dev"))
    for rid, adapter in (("rrun-20261016-006", "vectorbt"), ("rrun-20261016-007", "evidence_synthesis")):
        snap["runs"]["body"].append(dict(
            run_id=rid,
            task_id="rtask-20261016-003",
            tenant_id="tenant-dev",
            adapter=adapter,
            dispatch_mode="real",
            requested_mode="real",
            status="completed",
            created_at=NOW,
            updated_at=NOW,
            parameters={"tenant_id": "tenant-dev"},
        ))
    snap["runs"]["total"] = len(snap["runs"]["body"])
    for page in snap["alpha_pages"]:
        page["body"]["meta"]["surfaces"]["alpha_factory_runs"]["runs_used"] = 3
    return snap


def test_legacy_unscoped_parent_two_runs_accepted_within_excluded_cap():
    snap = _hosted_legacy_parent_snapshot()
    report = verify_snapshot(snap, "tenant-dev")
    assert report["passed"], report
    assert report["counts"]["owner_runs"] == 5
    assert report["counts"]["excluded_unscoped"] == 1
    assert report["counts"]["alpha_runs_used"] == 3

    nested_only = _hosted_legacy_parent_snapshot()
    del nested_only["runs"]["body"][4]["tenant_id"]
    for page in nested_only["alpha_pages"]:
        page["body"]["meta"]["surfaces"]["alpha_factory_runs"]["runs_used"] = 2
    report_nested = verify_snapshot(nested_only, "tenant-dev")
    assert report_nested["passed"], report_nested
    assert report_nested["counts"]["owner_runs"] == 5
    assert report_nested["counts"]["alpha_runs_used"] == 2


def test_legacy_unscoped_parent_rejected_when_distinct_absent_parents_exceed_cap():
    snap = _hosted_legacy_parent_snapshot()
    snap["runs"]["body"][4]["task_id"] = "rtask-20261016-004"
    report = verify_snapshot(snap, "tenant-dev")
    assert not report["passed"]
    assert report["failures"] == ["runs[4].unknown_task"]

    snap["tasks"]["excluded_unscoped_count"] = 2
    for page in snap["research_pages"]:
        page["body"]["meta"]["excluded_unscoped_count"] = 2
        page["body"]["meta"]["surfaces"]["research_tasks"]["excluded_unscoped_count"] = 2
    ok = verify_snapshot(snap, "tenant-dev")
    assert ok["passed"], ok
    assert ok["counts"]["excluded_unscoped"] == 2


def test_absent_parent_rejected_when_excluded_zero_or_missing_or_run_unstamped():
    zero_cap = _hosted_legacy_parent_snapshot()
    zero_cap["tasks"]["excluded_unscoped_count"] = 0
    report_zero = verify_snapshot(zero_cap, "tenant-dev")
    assert not report_zero["passed"]
    assert report_zero["failures"] == ["runs[3].unknown_task"]

    missing_cap = _hosted_legacy_parent_snapshot()
    del missing_cap["tasks"]["excluded_unscoped_count"]
    report_missing = verify_snapshot(missing_cap, "tenant-dev")
    assert not report_missing["passed"]

    unstamped = _hosted_legacy_parent_snapshot()
    del unstamped["runs"]["body"][3]["tenant_id"]
    del unstamped["runs"]["body"][3]["parameters"]["tenant_id"]
    report_unstamped = verify_snapshot(unstamped, "tenant-dev")
    assert not report_unstamped["passed"]
    assert report_unstamped["failures"] == ["runs[3].unknown_task"]

    from scripts.verify_research_alpha_owner_reads import Invalid, resolve_run_owners

    hosted_runs = [
        dict(run_id="rrun-20261016-006", task_id="rtask-20261016-003", tenant_id="tenant-dev",
             parameters={"tenant_id": "tenant-dev"}),
    ]
    for cap in (None, 0):
        with pytest.raises(Invalid, match="unknown_task"):
            resolve_run_owners(hosted_runs, {}, "tenant-dev", cap)


def test_resolve_run_owners_present_unscoped_and_conflict_rules():
    from scripts.verify_research_alpha_owner_reads import Invalid, resolve_run_owners

    present_unscoped = {"rtask-20261016-003": None}
    good_runs = [
        dict(run_id="rrun-20261016-006", task_id="rtask-20261016-003", tenant_id="tenant-dev",
             parameters={"tenant_id": "tenant-dev"}),
        dict(run_id="rrun-20261016-007", task_id="rtask-20261016-003", tenant_id="tenant-dev",
             parameters={"tenant_id": "tenant-dev"}),
    ]
    assert resolve_run_owners(good_runs, present_unscoped, "tenant-dev") == ["tenant-dev", "tenant-dev"]

    for bad_run, pattern in (
        (dict(run_id="r-none", task_id="rtask-20261016-003", parameters={}), "ownership"),
        (dict(run_id="r-other", task_id="rtask-20261016-003", tenant_id="other",
              parameters={"tenant_id": "other"}), "ownership"),
        (dict(run_id="r-conflict", task_id="rtask-20261016-003", tenant_id="tenant-dev",
              parameters={"tenant_id": "other"}), "conflicting_tenant"),
    ):
        with pytest.raises(Invalid, match=pattern):
            resolve_run_owners([bad_run], present_unscoped, "tenant-dev")

    present_stamped = {"t1": "tenant-dev", "t2": "other"}
    assert resolve_run_owners([
        dict(run_id="r1", task_id="t1"),
        dict(run_id="r2", task_id="t1", tenant_id="tenant-dev"),
        dict(run_id="r3", task_id="t2"),
        dict(run_id="r4", task_id="t2", parameters={"tenantId": "other"}),
    ], present_stamped, "tenant-dev") == ["tenant-dev", "tenant-dev", "other", "other"]

    for bad_run, pattern in (
        (dict(run_id="r5", task_id="t1", tenant_id="other"), "ownership"),
        (dict(run_id="r6", task_id="t2", tenant_id="tenant-dev"), "ownership"),
        (dict(run_id="r7", task_id="t1", tenant_id="tenant-dev", tenantId="other"), "conflicting_tenant"),
    ):
        with pytest.raises(Invalid, match=pattern):
            resolve_run_owners([bad_run], present_stamped, "tenant-dev")

    for bad_run, pattern in (
        (dict(run_id="r8", task_id="rtask-20261016-003", tenant_id="other"), "ownership"),
        (dict(run_id="r9", task_id="rtask-20261016-003", tenant_id="tenant-dev",
              parameters={"tenant_id": "other"}), "conflicting_tenant"),
    ):
        with pytest.raises(Invalid, match=pattern):
            resolve_run_owners([bad_run], {}, "tenant-dev", 1)


def document_sample():
    """Four completed admissions, ten manual receipts, one with only a parameter stamp."""
    snap = sample()
    entries, tasks, runs = [], snap["tasks"]["body"], snap["runs"]["body"]
    # Keep the two visible research tasks. The owner-only manual receipts are
    # hidden in that view, including the legacy one absent from the Alpha page.
    for i, count in enumerate((1, 4, 4, 1)):
        tid = f"parent-{i}"
        tasks.append(dict(task_id=tid, constraints={"tenant_id": TENANT}, status="completed", created_at=NOW))
        entry = dict(snap["entries"]["body"][0], admission_id=f"doc-{i}", strategy_spec_id=f"spec-{i}",
                     authority_task_id=tid, experiment_task_id=f"experiment-{i}",
                     authority_run_ids=[], experiment_run_ids=[])
        for j in range(count):
            rid = f"outer-{i}-{j}"
            entry["authority_run_ids"].append(rid)
            entry["experiment_run_ids"].append(f"inner-{i}-{j}")
            run = dict(run_id=rid, task_id=tid, status="completed", created_at=NOW,
                       adapter="manual", dispatch_mode="manual", parameters={"tenant_id": TENANT})
            if i:
                run["tenant_id"] = TENANT
            runs.append(run)
        entries.append(entry)
    snap["tasks"]["total"] = len(tasks)
    snap["runs"]["total"] = len(runs)
    snap["entries"] = capture(entries)
    for page in snap["research_pages"]:
        meta = page["body"]["meta"]
        for row in (meta, meta["surfaces"]["research_tasks"]):
            row["hidden_non_real_count"] += len(entries)
    cards = [_project_alpha_factory_card(entry) for entry in entries]
    stamped = [run for run in runs if "tenant_id" in run]
    docs = _classify_cards(cards, {e["admission_id"]: e for e in entries}, stamped)
    body = _build_alpha_factory_payload(
        NOW, all_cards=cards, page=1, page_size=100, lane=None, surface=SOURCE,
        extra_surfaces={"alpha_factory_runs": dict(SOURCE, runs_used=len(stamped))},
        document_checked=docs, counts={"passes": dict(value=0, status="ok")})
    snap["alpha_pages"] = [capture(body, page=1, page_size=100)]
    return json.loads(json.dumps(snap))


def test_document_only_stays_strict_offline(tmp_path):
    from scripts.verify_research_alpha_owner_reads import document_links

    snap = document_sample()
    strict = verify_snapshot(snap, TENANT)
    assert strict["failures"] == ["alpha.empty_sample"]
    assert strict["counts"]["alpha_runs_used"] == 10  # 9 stamped receipts and one unrelated gate
    assert document_links(snap, TENANT) == dict(live_document_checked=4, live_positive_pending=1,
                                                live_replicated=0, live_authority_runs=10)
    path = tmp_path / "docs.json"
    path.write_text(json.dumps(snap))
    result = subprocess.run([sys.executable, "-I", "-S", "-B", str(Path(__file__).with_name(
        "verify_research_alpha_owner_reads.py")), "--tenant-id", TENANT, "--snapshot", str(path)],
        capture_output=True, text=True, timeout=10)
    assert result.returncode == 1 and not result.stderr and json.loads(result.stdout) == strict


@pytest.mark.parametrize("path,value", [
    ("entries.body.0.admission_id", None),
    ("entries.body.0.approval_decision_id", ""),
    ("entries.body.0.authority_task_id", "missing"),
    ("entries.body.0.authority_run_ids", []),
    ("entries.body.0.authority_run_ids", ["outer-1-0"]),
    ("entries.body.1.authority_run_ids", ["outer-1-0"]),
    ("entries.body.0.experiment_task_id", None),
    ("entries.body.0.experiment_run_ids", []),
    ("entries.body.0.experiment_run_ids", ["outer-0-0"]),
    ("entries.body.0.experiment_run_ids", ["inner-1-0"]),
    ("tasks.body.7.constraints.tenant_id", "other"),
    ("tasks.body.7.constraints.data_scope", "synthetic"),
    ("runs.body.3.parameters", {}),
    ("runs.body.3.parameters.tenant_id", "foreign"),
    ("runs.body.7.task_id", "parent-3"),
    ("runs.body.7.status", "failed"),
    ("runs.body.7.adapter", "stub"),
    ("runs.body.7.metadata", {"replication_gate": {"passed": True}}),
    ("alpha_pages.0.body.data.document_checked.1.document_check_reason", "gate_result_unavailable"),
])
def test_reject_unproven_document_links(path, value):
    from scripts.verify_research_alpha_owner_reads import Invalid, document_links

    snap = document_sample()
    target = snap
    *parents, field = path.split(".")
    for key in parents:
        target = target[int(key) if key.isdigit() else key]
    target[field] = value
    with pytest.raises(Invalid):
        document_links(snap, TENANT)


def test_inner_run_identity_when_available_before_redaction():
    from scripts.verify_research_alpha_owner_reads import Invalid, document_links

    snap = document_sample()
    inner = dict(run_id="inner-0-0", task_id="experiment-0", status="completed", strategy_spec_id="spec-0")
    params = snap["runs"]["body"][3]["parameters"]
    params["experiment_run"] = inner
    assert document_links(snap, TENANT)["live_authority_runs"] == 10
    for key in (*inner, "tenant_id"):
        params["experiment_run"] = dict(inner, **{key: "wrong"})
        with pytest.raises(Invalid):
            document_links(snap, TENANT)
