"""Isolated tests for scripts/verify_evolution_owner_recount.py."""
from __future__ import annotations

import copy
import json
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from scripts import verify_evolution_owner_recount as verifier
from services.control_plane.bff.evolution.router import create_evolution_router
from services.control_plane.bff.ports import create_in_memory_read_surface_ports
from services.control_plane.bff.postmortems.router import create_postmortem_router
from services.evolution import sweep as _sweep  # noqa: F401  (registers governance path)
from services.evolution.program_qualification import (
    ProgramQualifier,
    QualificationReportStore,
)
from services.evolution.program_router import create_program_router
from services.evolution.program_service import ProgramService
from services.evolution.program_store import JsonProgramStore
from services.evolution.threshold_sweep_worker import (
    metric_is_stale,
    summary_field_for_metric,
    summary_is_stale_or_degraded,
)

from evolution_decision import (  # type: ignore
    ComparisonOperator,
    EvolutionActionType,
    EvolutionDecision,
    EvolutionDecisionStore,
    EvolutionTargetType,
    ThresholdSignalType,
    ThresholdSnapshot,
)

TENANT = "tenant-recount-a"
NOW_STR = "2026-12-14T02:00:00Z"
EVAL_AT_STR = "2026-12-14T01:59:00Z"
DEC_CREATED_STR = "2026-12-14T01:55:00Z"


def _criteria(
    *,
    failing: Optional[str] = None,
    not_evaluated_after: bool = False,
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    seen_fail = False
    for name in verifier.CRITERIA:
        if failing is None:
            result = "passed"
        elif name == failing:
            result = "failed"
            seen_fail = True
        elif seen_fail and not_evaluated_after:
            result = "not_evaluated"
        else:
            result = "passed"
        rows.append(
            {
                "criterion": name,
                "result": result,
                "observed": None,
                "threshold": None,
                "reason": f"{name}:{result}",
            }
        )
    return rows


def _make_decision(
    decision_id: str,
    *,
    tenant_id: str = TENANT,
    decision_state: str = "proposed",
    signal_type: str = "performance_degradation",
    metric_name: str = "rolling_drawdown_multiple",
    breached: bool = True,
    action_type: str = "retrain",
    target_id: str = "artifact-strat-01",
    runtime_binding_id: Optional[str] = None,
    linked_incident_id: Optional[str] = None,
    created_at: str = DEC_CREATED_STR,
) -> Dict[str, Any]:
    metadata: Dict[str, Any] = {}
    if runtime_binding_id:
        metadata["runtime_binding_id"] = runtime_binding_id
    return {
        "decision_id": decision_id,
        "id": decision_id,
        "tenant_id": tenant_id,
        "target_type": "candidate_artifact",
        "target_id": target_id,
        "target_version": "1.0.0",
        "action_type": action_type,
        "decision_state": decision_state,
        "status": decision_state,
        "risk_level": "medium",
        "created_at": created_at,
        "updated_at": created_at,
        "linked_incident_id": linked_incident_id,
        "threshold_snapshots": [
            {
                "signal_type": signal_type,
                "metric_name": metric_name,
                "comparator": "gte",
                "observed_value": 1.5,
                "threshold_value": 1.0,
                "breached": breached,
            }
        ],
        "metadata": metadata,
    }


def _make_qual_row(
    decision_id: str,
    *,
    target_id: str = "artifact-strat-01",
    action_type: str = "retrain",
    metric_name: str = "rolling_drawdown_multiple",
    failing: Optional[str] = None,
    program_id: Optional[str] = None,
    drafted: bool = False,
) -> Dict[str, Any]:
    return {
        "decision_id": decision_id,
        "target_id": target_id,
        "action_type": action_type,
        "metric_name": metric_name,
        "qualified": failing is None,
        "first_failing_criterion": failing,
        "criteria": _criteria(failing=failing, not_evaluated_after=True),
        "program_id": program_id,
        "drafted": drafted,
    }


def _positive_snapshot() -> Dict[str, Any]:
    """Multi-page fixture covering all 5 auto-proposal parts, non-proposed rows, and 0 forbidden links."""
    d_qual = _make_decision("dec-qual-1")
    d_thresh_fail = _make_decision("dec-thresh-fail-2")
    d_followup = _make_decision(
        "dec-followup-3",
        signal_type="manual_review",
        metric_name="incident_followup_required",
        action_type="flag_for_review",
    )
    d_severity = _make_decision(
        "dec-severity-4",
        signal_type="governance_incident",
        metric_name="severity1_incident_count",
        action_type="freeze",
    )
    d_other = _make_decision(
        "dec-other-5",
        signal_type="custom_unclassified",
        metric_name="custom_metric_x",
        action_type="flag_for_review",
    )
    d_infra_binding = _make_decision(
        "dec-infra-bind-6",
        signal_type="manual_review",
        metric_name="incident_followup_required",
        action_type="flag_for_review",
        runtime_binding_id="infra-subject-vm-01",
    )
    d_infra_incident = _make_decision(
        "dec-infra-inc-7",
        signal_type="manual_review",
        metric_name="incident_followup_required",
        action_type="flag_for_review",
        linked_incident_id="inc-infra-99",
    )
    d_approved = _make_decision("dec-approved-8", decision_state="approved")

    all_decisions = [
        d_qual,
        d_thresh_fail,
        d_followup,
        d_severity,
        d_other,
        d_infra_binding,
        d_infra_incident,
        d_approved,
    ]
    # Note: ProgramQualifier evaluates proposed decisions except metadata.runtime_binding_id infra-subject-* (dec-infra-bind-6).
    qual_rows = [
        _make_qual_row("dec-qual-1", failing=None, program_id="prog-auto-1", drafted=True),
        _make_qual_row("dec-thresh-fail-2", failing="persistent_breach"),
        _make_qual_row(
            "dec-followup-3",
            action_type="flag_for_review",
            metric_name="incident_followup_required",
            failing="real_threshold_signal",
        ),
        _make_qual_row(
            "dec-severity-4",
            action_type="freeze",
            metric_name="severity1_incident_count",
            failing="real_threshold_signal",
        ),
        _make_qual_row(
            "dec-other-5",
            action_type="flag_for_review",
            metric_name="custom_metric_x",
            failing="real_threshold_signal",
        ),
        _make_qual_row(
            "dec-infra-inc-7",
            action_type="flag_for_review",
            metric_name="incident_followup_required",
            failing="real_threshold_signal",
        ),
    ]
    counts_fail = {"persistent_breach": 1, "real_threshold_signal": 4}
    qual_header = {
        "tenant_id": TENANT,
        "sweep_id": "daily-20261214",
        "policy_version": "2026-11-05.1",
        "evaluated_at": EVAL_AT_STR,
        "evaluated": 6,
        "excluded_infrastructure": 1,
        "qualified": 1,
        "drafted": 1,
        "counts_by_first_failing_criterion": counts_fail,
        "failure_reason": None,
        "total": 6,
    }
    p1 = {
        "program_id": "prog-auto-1",
        "tenant_id": TENANT,
        "name": "Auto Retrain 1",
        "status": "under_review",
        "origin": "auto_qualified",
        "created_at": EVAL_AT_STR,
        "source_decision_ids": ["dec-qual-1"],
        "qualification": {
            "decision_id": "dec-qual-1",
            "policy_version": "2026-11-05.1",
            "evaluated_at": EVAL_AT_STR,
        },
    }
    p2 = {
        "program_id": "prog-manual-2",
        "tenant_id": TENANT,
        "name": "Manual Direction 2",
        "status": "draft",
        "origin": "manual",
        "created_at": DEC_CREATED_STR,
        "source_decision_ids": ["dec-approved-8"],
    }

    return {
        "tenant_id": TENANT,
        "captured_at": NOW_STR,
        "owner_decisions": copy.deepcopy(all_decisions),
        "bff_decisions_pages": [
            {
                "items": copy.deepcopy(all_decisions[:4]),
                "page_info": {"next_page_token": "4", "total": 8},
                "meta": {"snapshot_at": NOW_STR},
            },
            {
                "items": copy.deepcopy(all_decisions[4:]),
                "page_info": {"next_page_token": None, "total": 8},
                "meta": {"snapshot_at": NOW_STR},
            },
        ],
        "owner_qualification_pages": [
            {**qual_header, "items": copy.deepcopy(qual_rows[:3]), "limit": 3, "offset": 0},
            {**qual_header, "items": copy.deepcopy(qual_rows[3:]), "limit": 3, "offset": 3},
        ],
        "bff_qualification_pages": [
            {
                "data": {**qual_header, "items": copy.deepcopy(qual_rows[:3]), "limit": 3, "offset": 0},
                "meta": {"snapshot_at": NOW_STR},
            },
            {
                "data": {**qual_header, "items": copy.deepcopy(qual_rows[3:]), "limit": 3, "offset": 3},
                "meta": {"snapshot_at": NOW_STR},
            },
        ],
        "owner_programs": [copy.deepcopy(p1), copy.deepcopy(p2)],
        "bff_programs_pages": [
            {
                "items": [copy.deepcopy(p1)],
                "page_info": {"next_page_token": "1"},
                "meta": {"snapshot_at": NOW_STR, "surfaces": {"evolution_programs": {"status": "ok"}}},
            },
            {
                "items": [copy.deepcopy(p2)],
                "page_info": {"next_page_token": None},
                "meta": {"snapshot_at": NOW_STR, "surfaces": {"evolution_programs": {"status": "ok"}}},
            },
        ],
        "postmortem_drafts_pages": [
            {
                "data": [
                    {"postmortem_id": "pm-draft-1", "tenant_id": TENANT, "status": "draft"},
                    {"postmortem_id": "pm-draft-2", "tenant_id": TENANT, "status": "draft"},
                ],
                "page_info": {"total": 3, "page_size": 2, "next_page_token": "2"},
                "meta": {"snapshot_at": NOW_STR, "surfaces": {"postmortems": {"status": "ok"}}},
            },
            {
                "data": [
                    {"postmortem_id": "pm-draft-3", "tenant_id": TENANT, "status": "draft"},
                ],
                "page_info": {"total": 3, "page_size": 2, "next_page_token": None},
                "meta": {"snapshot_at": NOW_STR, "surfaces": {"postmortems": {"status": "ok"}}},
            },
        ],
        "owner_postmortem_drafts_pages": [
            {
                "items": [
                    {"postmortem_id": "pm-draft-1", "tenant_id": TENANT, "status": "draft"},
                    {"postmortem_id": "pm-draft-2", "tenant_id": TENANT, "status": "draft"},
                ],
                "total": 3,
                "page_info": {"total": 3, "page_size": 2, "next_page_token": "2"},
            },
            {
                "items": [
                    {"postmortem_id": "pm-draft-3", "tenant_id": TENANT, "status": "draft"},
                ],
                "total": 3,
                "page_info": {"total": 3, "page_size": 2, "next_page_token": None},
            },
        ],
        "incidents": {
            "inc-infra-99": {
                "incident_id": "inc-infra-99",
                "incident_cluster_id": "infrastructure:vm-disk",
            }
        },
        "bff_journal": {
            "data": {
                "id": "management_evolution_journal",
                "items": [],
                "summary": {
                    "total_items": 0,
                    "returned_items": 0,
                    "decision_count": 0,
                },
                "auto_proposal_counts": {
                    "threshold": 2,
                    "incident_followup": 1,
                    "incident_severity": 1,
                    "other": 1,
                    "infrastructure": 2,
                    "postmortem_draft": 3,
                    "total": 7,
                },
            },
            "page_info": {
                "next_page_token": None,
                "total": 0,
                "page_size": 4,
            },
            "meta": {
                "snapshot_at": NOW_STR,
                "surfaces": {
                    "evolution_decisions": {"status": "ok"},
                    "postmortems": {"status": "ok"},
                },
            },
        },
    }


# ---------------------------------------------------------------------------
# 1. Positive multi-page snapshot & CLI test
# ---------------------------------------------------------------------------


def test_positive_multipage_snapshot_passes_and_cli_exits_zero(tmp_path: Path) -> None:
    snap = _positive_snapshot()
    report = verifier.verify_snapshot(snap)
    assert report["passed"] is True, report["failures"]
    assert report["decisions"]["unique_count"] == 8
    assert report["journal_recount"]["recounted"] == {
        "threshold": 2,
        "incident_followup": 1,
        "incident_severity": 1,
        "other": 1,
        "infrastructure": 2,
        "postmortem_draft": 3,
        "total": 7,
    }
    assert report["qualification_recount"]["evaluated"] == 6
    assert report["qualification_recount"]["qualified"] == 1
    assert report["qualification_recount"]["drafted"] == 1
    assert report["forbidden_program_links"]["unqualified_linked_count"] == 0
    assert report["forbidden_program_links"]["incident_followup_linked_count"] == 0
    assert report["forbidden_program_links"]["incident_severity_linked_count"] == 0

    snap_file = tmp_path / "snapshot.json"
    snap_file.write_text(json.dumps(snap), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(Path(verifier.__file__).resolve()), "--snapshot", str(snap_file)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    cli_report = json.loads(proc.stdout)
    assert cli_report["passed"] is True


# ---------------------------------------------------------------------------
# 2. Real BFF & Evolution router / ProgramQualifier contract integration
# ---------------------------------------------------------------------------


def _qualified_owner_stores(tmp_path: Path):
    now = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=60)
    dec_created = (now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    dec_store = EvolutionDecisionStore(storage_path=str(tmp_path / "decisions.json"))

    d_qualified = EvolutionDecision.create_proposed(
        decision_id="dec-real-qual-1",
        target_type=EvolutionTargetType.CANDIDATE_ARTIFACT,
        target_id="artifact-real-001",
        target_version="1.0.0",
        action_type=EvolutionActionType.RETRAIN,
        rationale="Persistent drawdown breach.",
        created_by_id="evolution-daily-sweep",
        threshold_snapshots=[
            ThresholdSnapshot(
                policy_source="EVOLUTION_REVIEW_AND_THRESHOLDS.md",
                signal_type=ThresholdSignalType.PERFORMANCE_DEGRADATION,
                metric_name="rolling_drawdown_multiple",
                comparator=ComparisonOperator.GTE,
                observed_value=1.8,
                threshold_value=1.0,
                window="30d",
                breached=True,
            )
        ],
        metadata={"runtime_binding_id": "rtb-real-01", "runtime_id": "rt-real-01"},
        tenant_id=TENANT,
    )
    d_followup = EvolutionDecision.create_proposed(
        decision_id="dec-real-followup-2",
        target_type=EvolutionTargetType.CANDIDATE_ARTIFACT,
        target_id="infra-component-agent-finding-01",
        target_version="v1",
        action_type=EvolutionActionType.FLAG_FOR_REVIEW,
        rationale="Incident followup.",
        created_by_id="evolution-daily-sweep",
        threshold_snapshots=[
            ThresholdSnapshot(
                policy_source="EVOLUTION_REVIEW_AND_THRESHOLDS.md",
                signal_type=ThresholdSignalType.MANUAL_REVIEW,
                metric_name="incident_followup_required",
                comparator=ComparisonOperator.GTE,
                observed_value=1,
                threshold_value=1,
                window="active-incident",
                breached=True,
            )
        ],
        tenant_id=TENANT,
    )
    d_infra = EvolutionDecision.create_proposed(
        decision_id="dec-real-infra-3",
        target_type=EvolutionTargetType.CANDIDATE_ARTIFACT,
        target_id="infra-node-1",
        target_version="v1",
        action_type=EvolutionActionType.FLAG_FOR_REVIEW,
        rationale="Infra monitor.",
        created_by_id="evolution-daily-sweep",
        threshold_snapshots=[
            ThresholdSnapshot(
                policy_source="EVOLUTION_REVIEW_AND_THRESHOLDS.md",
                signal_type=ThresholdSignalType.MANUAL_REVIEW,
                metric_name="incident_followup_required",
                comparator=ComparisonOperator.GTE,
                observed_value=1,
                threshold_value=1,
                window="active-incident",
                breached=True,
            )
        ],
        metadata={"runtime_binding_id": "infra-subject-node-1"},
        tenant_id=TENANT,
    )
    for d in (d_qualified, d_followup, d_infra):
        d.created_at = dec_created
        dec_store.put(d)

    prog_store = JsonProgramStore(tmp_path / "programs.json")
    prog_service = ProgramService(prog_store)

    class _FakeOwnerReader:
        def get_registry_entry(self, registry_id: str, *, tenant_id: str, timeout: float) -> Dict[str, Any]:
            return {"entry": {"registry_id": registry_id, "artifact_type": "execution_bundle", "metadata": {}}}

        def get_runtime_summary(self, runtime_id: str, *, tenant_id: str, timeout: float) -> Dict[str, Any]:
            ts = (now - timedelta(minutes=2)).isoformat().replace("+00:00", "Z")
            return {
                "runtime_id": runtime_id,
                "binding_id": "rtb-real-01",
                "artifact_id": "artifact-real-001",
                "deployment_stage": "paper",
                "state": "active",
                "last_heartbeat_at": ts,
                "drawdown": 0.052,
                "drawdown_at": ts,
                "drawdown_binding_id": "rtb-real-01",
            }

        def list_evaluations(
            self, binding_id: str, *, tenant_id: str, timeout: float, since: str, governed_breached_only: bool
        ) -> List[Dict[str, Any]]:
            ts = (now - timedelta(minutes=3)).isoformat().replace("+00:00", "Z")
            return [
                {
                    "evaluation_id": "eval-real-1",
                    "evaluated_at": ts,
                    "drift_checks": [
                        {
                            "threshold_metric": "rolling_drawdown_multiple",
                            "governed_threshold_breached": True,
                            "drawdown_event_id": f"ev-{day}",
                        }
                        for day in (1, 2, 3)
                    ],
                }
            ]

        def get_telemetry_event(self, event_id: str, *, tenant_id: str, timeout: float) -> Dict[str, Any]:
            offset = int(event_id.split("-")[1])
            mark_date = (now - timedelta(days=offset)).date().isoformat()
            return {"event_id": event_id, "metadata": {"mark_refs": [{"symbol": "2330.TW", "as_of": mark_date + "T00:00:00Z"}]}}

    report_store = QualificationReportStore(tmp_path / "qual_reports.json")
    qualifier = ProgramQualifier(
        decision_store=dec_store,
        program_service=prog_service,
        owner_reader=_FakeOwnerReader(),
        report_store=report_store,
        action_paths=[{"path_key": "research_retrain", "execution_plane": "research", "cooldown_days": 3}],
        summary_field_for_metric=summary_field_for_metric,
        summary_is_stale_or_degraded=summary_is_stale_or_degraded,
        metric_is_stale=metric_is_stale,
        clock=lambda: now,
    )
    qualifier.run(tenant_id=TENANT, sweep_id="daily-int")

    return dec_store, prog_service, qualifier


def test_scoped_owner_and_legacy_bff_draft_recount(tmp_path, monkeypatch):
    """Exercise the actual GET handlers with independent owner and BFF credentials."""
    from io import BytesIO
    from runpy import run_path

    for name in ("EVOLUTION_DATA_DIR", "INCIDENT_DATA_DIR", "POSTMORTEMS_DATA_DIR"):
        monkeypatch.setenv(name, str(tmp_path / name))
    for name in ("EVOLUTION_STORE_BACKEND", "INCIDENT_STORE_BACKEND", "POSTMORTEM_STORE_BACKEND"):
        monkeypatch.setenv(name, "json")
    monkeypatch.setenv("PANTHEON_RUNTIME_MANAGER_URL", "http://runtime.invalid")
    from services.evolution import main as evo
    from services.incident.incident import IncidentStore
    from services.incident.test_postmortem_default_tenant_paging import _record
    from services.postmortems import main as pm
    from services.postmortems.test_main_routes import _pg_page_store, _tenant_headers, _TENANT_SECRET

    dec_store, prog_service, qualifier = _qualified_owner_stores(tmp_path)
    monkeypatch.setattr(evo, "store", dec_store)
    monkeypatch.setattr(evo, "program_qualifier", qualifier)
    monkeypatch.setattr(evo.program_service, "_store", prog_service._store)
    monkeypatch.setenv("EVOLUTION_AUTH_MODE", "token")
    monkeypatch.setenv("EVOLUTION_AUTH_ALLOWED_TENANTS", TENANT)
    monkeypatch.setenv("EVOLUTION_AUTH_TOKEN", "test-write")
    monkeypatch.setenv("EVOLUTION_READ_AUTH_TOKEN", "test-read")
    evo_client = TestClient(evo.app, headers={"Authorization": "Bearer test-read", "X-Tenant-Id": TENANT})

    monkeypatch.setenv("POSTMORTEMS_READ_AUTH", "legacy_anonymous")
    monkeypatch.setenv("PANTHEON_POSTMORTEMS_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_POSTMORTEMS_JWT_SECRET", _TENANT_SECRET)
    monkeypatch.setenv("PANTHEON_POSTMORTEMS_JWT_ISSUER", "pm-test")
    monkeypatch.setenv("PANTHEON_POSTMORTEMS_JWT_AUDIENCE", "pm-test")
    monkeypatch.delenv("POSTMORTEMS_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("POSTMORTEMS_AUTH_TOKEN_FILE", raising=False)
    monkeypatch.delenv("POSTMORTEMS_DEFAULT_TENANT_ID", raising=False)
    monkeypatch.setattr(pm, "store", IncidentStore())
    for row in (_record("legacy", None, 2), _record("older", None, 1), _record("hidden", None, 3, infra=True)):
        pm.store._postmortems[row.postmortem_id] = row
    pm_client = TestClient(pm.app)
    headers = _tenant_headers(TENANT)

    def open_pm(request, timeout):
        assert request.get_method() == "GET"
        response = pm_client.get(request.selector, headers=dict(request.header_items()))
        response.raise_for_status()
        return BytesIO(response.content)

    def read_evolution(path, params=None):
        response = evo_client.get("/api/evolution/" + path, params=params)
        response.raise_for_status()
        return response.json()

    class Viewer:
        operator_id = "viewer"
        roles = {"viewer"}
        claims = {"tenant_id": TENANT}

    decisions = read_evolution("proposals")
    programs = read_evolution("programs")["items"]
    ports = create_in_memory_read_surface_ports(
        persona_capital_runtime_kwargs={
            "evolution_qualification_reader": lambda query: read_evolution("program-qualification", query),
            "evolution_programs": programs,
            "evolution_decisions": decisions,
        },
        lifecycle_telemetry_governance_kwargs={
            "evolution_decisions": {d["decision_id"]: d for d in decisions},
        },
    )
    incident_port = ports.lifecycle_telemetry_governance.incidents
    monkeypatch.setattr(incident_port, "_postmortems_api_url", "http://pm.local")
    monkeypatch.setattr(incident_port, "_opener", open_pm)
    app = FastAPI()
    for router in (create_evolution_router, create_postmortem_router):
        app.include_router(router(read_surface=ports, extract_identity=lambda authorization=None: Viewer()))
    clients = {"bff": TestClient(app), "postmortems": pm_client, "evolution": evo_client}
    pages = {}

    def request(kind, path):
        response = clients[kind].get(path, headers=headers if kind == "postmortems" else {})
        response.raise_for_status()
        body = response.json()
        pages.setdefault(urlparse(path).path, []).append(body)
        return body

    def recount():
        pages.clear()
        return verifier.verify_http(
            bff_url="http://bff.local", evolution_url="http://evo.local",
            postmortems_url="http://pm.local", tenant_id=TENANT, page_size=1, requester=request,
        )

    # Run the state probe's own failure attribution, without login or network I/O.
    probe = run_path(str(Path(__file__).parent / "acceptance" / "evolution-research-owner-readback"))

    def probe_items():
        reader = probe["Reader"]()
        reader.get = lambda base, path, token, tenant: request(base, path)
        return probe["evolution"](
            reader,
            {"EVOLUTION_RECOUNT_OWNER_URL": "evolution", "EVOLUTION_RECOUNT_POSTMORTEMS_URL": "postmortems"},
            ("bff", "viewer", TENANT),
        )

    # No configured default: the signed owner read and the anonymous BFF disagree.
    denied = recount()
    assert pages["/api/postmortems"][0]["items"] == []
    assert pages["/api/v1/postmortems"][0]["data"][0]["postmortem_id"] == "legacy"
    assert denied["failures"] == [
        "owner_bff_mismatch:postmortem_draft:0!=2",
        "journal_recount_mismatch:postmortem_draft:bff=2!=recounted=0",
    ]
    failed = probe_items()
    assert failed["AC3"]["codes"] == ["owner_bff_mismatch", "journal_recount_mismatch"]
    assert failed["AC4"]["codes"] == failed["AC6"]["codes"] == ["owner_bff_mismatch"]

    monkeypatch.setenv("POSTMORTEMS_DEFAULT_TENANT_ID", TENANT)
    report = recount()
    assert report["passed"], report["failures"]
    assert report["tenant_id"] == TENANT
    assert report["observation_window"]["snapshot_skew_seconds"] <= verifier.DEFAULT_MAX_WINDOW_SKEW_SECONDS
    assert report["decisions"]["unique_count"] == len(decisions)
    assert report["journal_recount"]["recounted"]["postmortem_draft"] == 2
    for path, key in (("/api/postmortems", "items"), ("/api/v1/postmortems", "data")):
        assert [page[key][0]["postmortem_id"] for page in pages[path]] == ["legacy", "older"]
    assert all(page["tenant_id"] == TENANT for page in pages["/api/postmortems"])
    assert [p["items"] for p in pages["/api/evolution/program-qualification"]] == [
        p["data"]["items"] for p in pages["/bff/management/evolution-qualification"]
    ]
    assert [p["items"][0]["program_id"] for p in pages["/bff/evolution-programs"]] == [
        p["program_id"] for p in programs
    ]
    assert report["qualification_recount"]["evaluated"] == 2
    assert report["qualification_recount"]["qualified"] == report["qualification_recount"]["drafted"] == 1
    assert report["forbidden_program_links"]["programs_checked"] == len(programs) == 1
    assert report["forbidden_program_links"]["zero_forbidden_links_verified"] is True
    assert {key: item["status"] for key, item in probe_items().items()} == {
        "AC3": "passed", "AC4": "passed", "AC6": "passed",
    }

    # An anonymous BFF can still see a foreign row. The verifier must reject
    # the discrepancy until both read paths use the same verified scope.
    pm.store._postmortems["foreign"] = _record("foreign", "other", 4)
    assert "owner_bff_mismatch:postmortem_draft:2!=3" in recount()["failures"]
    monkeypatch.setenv("POSTMORTEMS_AUTH_TOKEN", headers["Authorization"].split()[1])
    monkeypatch.setenv("PANTHEON_BFF_TENANT_ID", TENANT)
    scoped = recount()
    assert scoped["passed"], scoped["failures"]
    assert scoped["journal_recount"] == report["journal_recount"]

    # Repeat through the PostgreSQL projection with a stamped draft between
    # two legacy drafts. A signed BFF and owner must exclude the newer foreign row.
    rows = [
        _record("foreign", "other", 5), _record("hidden", None, 4, infra=True),
        _record("legacy", None, 3), _record("own", TENANT, 2), _record("older", None, 1),
    ]
    monkeypatch.setattr(pm, "store", _pg_page_store([row.to_dict() for row in rows], {}))
    mixed = recount()
    assert mixed["passed"], mixed["failures"]
    assert mixed["journal_recount"]["recounted"]["postmortem_draft"] == 3
    for path, key in (("/api/postmortems", "items"), ("/api/v1/postmortems", "data")):
        assert [page[key][0]["postmortem_id"] for page in pages[path]] == ["legacy", "own", "older"]
    items = probe_items()
    assert items["AC3"]["counts"]["drafts"] == 3
    assert {key: item["status"] for key, item in items.items()} == {
        "AC3": "passed", "AC4": "passed", "AC6": "passed",
    }


def test_integration_with_real_bff_and_evolution_routers(tmp_path: Path) -> None:
    dec_store, prog_service, qualifier = _qualified_owner_stores(tmp_path)
    raw_decisions = [d.to_dict() for d in dec_store.list_all()]
    raw_programs = prog_service.list_programs(tenant_id=TENANT)
    postmortem_rows = [
        {"postmortem_id": "pm-1", "status": "draft", "title": "Draft 1"},
        {"postmortem_id": "pm-2", "status": "published", "title": "Published 2"},
        {"postmortem_id": "pm-3", "status": "draft", "title": "Draft 3"},
    ]

    def _qual_reader(query: Dict[str, Any]) -> Dict[str, Any]:
        rep = qualifier.report(TENANT)
        assert rep is not None
        limit = int(query.get("limit", 50))
        offset = int(query.get("offset", 0))
        rows = rep.get("decisions", [])
        out = {k: v for k, v in rep.items() if k != "decisions"}
        out.update({"items": rows[offset : offset + limit], "total": len(rows), "limit": limit, "offset": offset})
        return out

    class _Ident:
        operator_id = "viewer-1"
        roles = {"viewer"}
        claims = {"tenant_id": TENANT}

    ports = create_in_memory_read_surface_ports(
        persona_capital_runtime_kwargs={
            "evolution_qualification_reader": _qual_reader,
            "evolution_programs": copy.deepcopy(raw_programs),
            "evolution_decisions": copy.deepcopy(raw_decisions),
        },
        lifecycle_telemetry_governance_kwargs={
            "evolution_decisions": {d["decision_id"]: copy.deepcopy(d) for d in raw_decisions},
            "postmortems": {pm["postmortem_id"]: copy.deepcopy(pm) for pm in postmortem_rows},
        },
    )
    orig_ltg_ds = ports.lifecycle_telemetry_governance.dataset_source
    ports.lifecycle_telemetry_governance.dataset_source = (  # type: ignore[method-assign]
        lambda ds="incidents": "in_memory" if ds == "postmortems" else orig_ltg_ds(ds)
    )

    bff_app = FastAPI()
    bff_app.include_router(
        create_evolution_router(read_surface=ports, extract_identity=lambda authorization=None: _Ident())
    )
    bff_app.include_router(
        create_postmortem_router(read_surface=ports, extract_identity=lambda authorization=None: _Ident())
    )
    bff_client = TestClient(bff_app)

    evo_app = FastAPI()
    evo_app.include_router(
        create_program_router(
            service=prog_service,
            current_tenant=lambda: TENANT,
            authorize_request_tenant=lambda req: TENANT,
        )
    )

    @evo_app.get("/api/evolution/proposals")
    def _owner_proposals():
        return [d.to_dict() for d in dec_store.list_all()]

    @evo_app.get("/api/evolution/program-qualification")
    def _owner_qual(limit: int = 50, offset: int = 0):
        return _qual_reader({"limit": limit, "offset": offset})

    evo_client = TestClient(evo_app)

    recorded_calls: List[Tuple[str, str]] = []

    def _requester(kind: str, path: str) -> Any:
        recorded_calls.append((kind, path))
        client = bff_client if kind == "bff" else evo_client
        resp = client.get(path)
        assert resp.status_code == 200, f"{kind} {path} -> {resp.status_code} {resp.text}"
        return resp.json()

    # Exercise both BFF+Owner mode and BFF-only mode
    report_both = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        tenant_id=TENANT,
        page_size=1,
        requester=_requester,
    )
    assert report_both["passed"] is True, report_both["failures"]
    assert report_both["source_mode"] == "owner_and_bff_http"
    assert report_both["journal_recount"]["recounted"] == {
        "threshold": 1,
        "incident_followup": 1,
        "incident_severity": 0,
        "other": 0,
        "infrastructure": 1,
        "postmortem_draft": 2,
        "total": 3,
    }
    assert report_both["qualification_recount"]["evaluated"] == 2
    assert report_both["qualification_recount"]["qualified"] == 1
    assert report_both["qualification_recount"]["drafted"] == 1
    assert all("daily-sweep" not in path for _, path in recorded_calls)

    report_bff_only = verifier.verify_http(
        bff_url="http://bff.local",
        tenant_id=TENANT,
        page_size=2,
        requester=_requester,
    )
    assert report_bff_only["passed"] is True, report_bff_only["failures"]
    assert report_bff_only["source_mode"] == "bff_http"


# ---------------------------------------------------------------------------
# 3. Wrong statistics detection
# ---------------------------------------------------------------------------


def test_detects_wrong_statistics_in_journal_qualification_and_owner_bff_mismatch() -> None:
    # Self-consistent lie in BFF auto_proposal_counts (shifts 1 from incident_followup to other; total unchanged)
    snap = _positive_snapshot()
    snap["bff_journal"]["data"]["auto_proposal_counts"]["incident_followup"] = 0
    snap["bff_journal"]["data"]["auto_proposal_counts"]["other"] = 2
    res = verifier.verify_snapshot(snap)
    assert res["passed"] is False
    assert any(f.startswith("journal_recount_mismatch:incident_followup") for f in res["failures"])
    assert any(f.startswith("journal_recount_mismatch:other") for f in res["failures"])

    # Postmortem draft folded into total or mismatched
    snap = _positive_snapshot()
    snap["bff_journal"]["data"]["auto_proposal_counts"]["total"] = 19
    res = verifier.verify_snapshot(snap)
    assert res["passed"] is False
    assert any(f.startswith("journal_recount_mismatch:total") for f in res["failures"])

    # Qualification summary disagrees with detail rows
    snap = _positive_snapshot()
    for page in snap["owner_qualification_pages"]:
        page["qualified"] = 2
    res = verifier.verify_snapshot(snap)
    assert res["passed"] is False
    assert any(f.startswith("qualification_summary_mismatch:qualified") for f in res["failures"])
    assert any(f.startswith("owner_bff_mismatch:qualification:qualified") for f in res["failures"])

    # Qualification row first_failing_criterion disagrees with criteria array
    snap = _positive_snapshot()
    snap["owner_qualification_pages"][0]["items"][1]["first_failing_criterion"] = "real_threshold_signal"
    snap["bff_qualification_pages"][0]["data"]["items"][1]["first_failing_criterion"] = "real_threshold_signal"
    res = verifier.verify_snapshot(snap)
    assert res["passed"] is False
    assert any(f.startswith("qualification_row_mismatch:dec-thresh-fail-2") for f in res["failures"])


# ---------------------------------------------------------------------------
# 4. Duplicate records handling
# ---------------------------------------------------------------------------


def test_duplicate_decisions_and_qualification_rows() -> None:
    # Identical duplicate decision across pages is deduplicated when BFF counts are truthful
    snap = _positive_snapshot()
    dup_dec = copy.deepcopy(snap["owner_decisions"][0])
    snap["owner_decisions"].append(dup_dec)
    res = verifier.verify_snapshot(snap)
    assert res["passed"] is True, res["failures"]
    assert res["decisions"]["duplicates_removed"] == 1
    assert res["decisions"]["unique_count"] == 8

    # If BFF double-counted that duplicate in auto_proposal_counts, verifier catches it
    snap["bff_journal"]["data"]["auto_proposal_counts"]["threshold"] = 3
    snap["bff_journal"]["data"]["auto_proposal_counts"]["total"] = 8
    res_bad = verifier.verify_snapshot(snap)
    assert res_bad["passed"] is False
    assert any(f.startswith("journal_recount_mismatch:threshold") for f in res_bad["failures"])

    # Conflicting duplicate decision fails closed
    snap_conflict = _positive_snapshot()
    conflict_dec = copy.deepcopy(snap_conflict["owner_decisions"][0])
    conflict_dec["decision_state"] = "rejected"
    conflict_dec["status"] = "rejected"
    snap_conflict["owner_decisions"].append(conflict_dec)
    res_conflict = verifier.verify_snapshot(snap_conflict)
    assert res_conflict["passed"] is False
    assert any(f.startswith("conflicting_duplicate_decision:owner:dec-qual-1") for f in res_conflict["failures"])

    # Duplicate decision_id across qualification report pages fails closed
    snap_qdup = _positive_snapshot()
    dup_row = copy.deepcopy(snap_qdup["owner_qualification_pages"][0]["items"][0])
    snap_qdup["owner_qualification_pages"][1]["items"].append(dup_row)
    for page in snap_qdup["owner_qualification_pages"]:
        page["total"] = 7
    res_qdup = verifier.verify_snapshot(snap_qdup)
    assert res_qdup["passed"] is False
    assert "duplicate_qualification_row:dec-qual-1" in res_qdup["failures"]


# ---------------------------------------------------------------------------
# 5. Cross-page linkage & forbidden program links
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "forbidden_decision_id,expected_prefix",
    [
        ("dec-thresh-fail-2", "forbidden_program_link:unqualified"),
        ("dec-followup-3", "forbidden_program_link:incident_followup_required"),
        ("dec-severity-4", "forbidden_program_link:severity1_incident_count"),
    ],
)
def test_detects_forbidden_program_linkages_across_pages(
    forbidden_decision_id: str,
    expected_prefix: str,
) -> None:
    snap = _positive_snapshot()
    # Attach forbidden decision onto page-2 program
    snap["owner_programs"][1]["source_decision_ids"].append(forbidden_decision_id)
    snap["bff_programs_pages"][1]["items"][0]["source_decision_ids"].append(forbidden_decision_id)
    res = verifier.verify_snapshot(snap)
    assert res["passed"] is False
    assert any(f.startswith(expected_prefix) for f in res["failures"])


def test_detects_reverse_decision_program_link_and_unqualified_draft_flag() -> None:
    snap = _positive_snapshot()
    snap["owner_decisions"][2]["program_id"] = "prog-rogue-99"
    snap["bff_decisions_pages"][0]["items"][2]["program_id"] = "prog-rogue-99"
    res = verifier.verify_snapshot(snap)
    assert res["passed"] is False
    assert any(f.startswith("forbidden_program_link:incident_followup_required") for f in res["failures"])

    snap2 = _positive_snapshot()
    snap2["owner_qualification_pages"][0]["items"][1]["drafted"] = True
    snap2["bff_qualification_pages"][0]["data"]["items"][1]["drafted"] = True
    res2 = verifier.verify_snapshot(snap2)
    assert res2["passed"] is False
    assert "forbidden_qualification_draft:unqualified_row_drafted:dec-thresh-fail-2" in res2["failures"]


# ---------------------------------------------------------------------------
# 6. Fail-closed checks: pagination, missing sources, tenant, window drift, empty
# ---------------------------------------------------------------------------


def test_fails_on_incomplete_or_cyclic_pagination() -> None:
    # Token pagination cut off before terminal page
    snap = _positive_snapshot()
    snap["bff_decisions_pages"].pop()
    res = verifier.verify_snapshot(snap)
    assert res["passed"] is False
    assert "pagination_incomplete:bff_decisions:next_page_token_unfetched" in res["failures"]

    # Cyclic token
    snap_cyc = _positive_snapshot()
    snap_cyc["bff_programs_pages"][1]["page_info"]["next_page_token"] = "1"
    res_cyc = verifier.verify_snapshot(snap_cyc)
    assert res_cyc["passed"] is False
    assert "pagination_incomplete:bff_programs:token_cycle" in res_cyc["failures"]

    # Offset pagination empty page before total
    snap_off = _positive_snapshot()
    snap_off["owner_qualification_pages"][1]["items"] = []
    res_off = verifier.verify_snapshot(snap_off)
    assert res_off["passed"] is False
    assert "pagination_incomplete:owner_qualification:empty_page_before_total" in res_off["failures"]


def test_fails_on_missing_or_unavailable_sources() -> None:
    for key in ("postmortem_drafts_pages", "bff_journal"):
        snap = _positive_snapshot()
        snap[key] = None
        res = verifier.verify_snapshot(snap)
        assert res["passed"] is False
        assert any(f.startswith("missing_source:") for f in res["failures"])

    snap_unavail = _positive_snapshot()
    snap_unavail["bff_journal"]["meta"]["surfaces"]["postmortems"]["status"] = "unavailable"
    res_unavail = verifier.verify_snapshot(snap_unavail)
    assert res_unavail["passed"] is False
    assert "source_unavailable:bff_journal:postmortems" in res_unavail["failures"]

    snap_fail_rep = _positive_snapshot()
    for page in snap_fail_rep["owner_qualification_pages"]:
        page["failure_reason"] = "no qualification has run"
    res_fail_rep = verifier.verify_snapshot(snap_fail_rep)
    assert res_fail_rep["passed"] is False
    assert any(f.startswith("qualification_report_failed:owner_qualification") for f in res_fail_rep["failures"])

    snap_bad_pm = _positive_snapshot()
    for page in snap_bad_pm["postmortem_drafts_pages"]:
        page["page_info"]["total"] = 0
    res_bad_pm = verifier.verify_snapshot(snap_bad_pm)
    assert res_bad_pm["passed"] is False
    assert "malformed_source:postmortem_drafts:total_lt_items" in res_bad_pm["failures"]


def test_fails_on_tenant_mismatch_and_window_drift_and_empty_samples() -> None:
    # Tenant mismatch on page-2 decision (both owner & BFF)
    snap_tenant = _positive_snapshot()
    snap_tenant["owner_decisions"][5]["tenant_id"] = "other-tenant"
    snap_tenant["bff_decisions_pages"][1]["items"][1]["tenant_id"] = "other-tenant"
    res_t = verifier.verify_snapshot(snap_tenant)
    assert res_t["passed"] is False
    assert any(f.startswith("tenant_mismatch:owner_decision:dec-infra-bind-6") for f in res_t["failures"])
    assert any(f.startswith("tenant_mismatch:bff_decision:dec-infra-bind-6") for f in res_t["failures"])

    # Snapshot skew > max_window_skew_seconds
    snap_skew = _positive_snapshot()
    snap_skew["bff_journal"]["meta"]["snapshot_at"] = "2026-12-14T00:00:00Z"
    res_skew = verifier.verify_snapshot(snap_skew, max_window_skew_seconds=300)
    assert res_skew["passed"] is False
    assert any(f.startswith("window_drift:snapshot_skew_exceeded") for f in res_skew["failures"])

    # Proposed decision newer than qualification.evaluated_at
    snap_newer = _positive_snapshot()
    snap_newer["owner_decisions"][0]["created_at"] = "2026-12-14T02:05:00Z"
    snap_newer["bff_decisions_pages"][0]["items"][0]["created_at"] = "2026-12-14T02:05:00Z"
    res_newer = verifier.verify_snapshot(snap_newer)
    assert res_newer["passed"] is False
    assert "window_drift:decision_newer_than_qualification_report:dec-qual-1" in res_newer["failures"]

    # Qualification evaluated_at drifted between page 0 and page 1
    snap_drift = _positive_snapshot()
    snap_drift["owner_qualification_pages"][1]["evaluated_at"] = "2026-12-14T02:01:00Z"
    res_drift = verifier.verify_snapshot(snap_drift)
    assert res_drift["passed"] is False
    assert "window_drift:owner_qualification:header_changed_across_pages:evaluated_at" in res_drift["failures"]

    # Empty sample cannot pass
    snap_empty = _positive_snapshot()
    snap_empty["owner_decisions"] = []
    snap_empty["bff_decisions_pages"] = [
        {"items": [], "page_info": {"next_page_token": None, "total": 0}, "meta": {"snapshot_at": NOW_STR}}
    ]
    res_empty = verifier.verify_snapshot(snap_empty)
    assert res_empty["passed"] is False
    assert "empty_sample:decisions_empty" in res_empty["failures"]


# ---------------------------------------------------------------------------
# 7. Review-repro negative checks (AC1-AC5 fail-closed guarantees)
# ---------------------------------------------------------------------------


def test_detects_bff_only_per_page_tenant_mismatch() -> None:
    # Finding 1a: only bff_decisions_pages[1].items[1] tenant_id mutated
    snap_dec = _positive_snapshot()
    snap_dec["bff_decisions_pages"][1]["items"][1]["tenant_id"] = "other-tenant"
    res_dec = verifier.verify_snapshot(snap_dec)
    assert res_dec["passed"] is False
    assert any(f.startswith("tenant_mismatch:bff_decision:dec-infra-bind-6") for f in res_dec["failures"])
    assert any(f.startswith("owner_bff_mismatch:decisions:tenant_differs:dec-infra-bind-6") for f in res_dec["failures"])

    # Finding 1b: only bff_programs_pages[1].items[0] tenant_id mutated
    snap_prog = _positive_snapshot()
    snap_prog["bff_programs_pages"][1]["items"][0]["tenant_id"] = "other-tenant"
    res_prog = verifier.verify_snapshot(snap_prog)
    assert res_prog["passed"] is False
    assert any(f.startswith("tenant_mismatch:bff_program:prog-manual-2") for f in res_prog["failures"])
    assert any(f.startswith("owner_bff_mismatch:programs:tenant_differs:prog-manual-2") for f in res_prog["failures"])


def test_detects_duplicate_reverse_program_link_and_qual_row_incident_program_link() -> None:
    # Finding 2a: duplicate dec-followup-3 with metadata.program_id appended at the end
    snap_dup_tail = _positive_snapshot()
    dup_followup = copy.deepcopy(snap_dup_tail["owner_decisions"][2])
    dup_followup.setdefault("metadata", {})["program_id"] = "prog-manual-2"
    snap_dup_tail["owner_decisions"].append(dup_followup)
    res_tail = verifier.verify_snapshot(snap_dup_tail)
    assert res_tail["passed"] is False
    assert "conflicting_duplicate_decision:owner:dec-followup-3" in res_tail["failures"]
    assert any(f.startswith("forbidden_program_link:incident_followup_required") for f in res_tail["failures"])
    assert any(f.startswith("forbidden_program_link:unqualified") for f in res_tail["failures"])

    # Finding 2b: duplicate dec-followup-3 with metadata.program_id placed in BFF page 2
    snap_dup_bff = _positive_snapshot()
    dup_bff = copy.deepcopy(snap_dup_bff["owner_decisions"][2])
    dup_bff.setdefault("metadata", {})["program_id"] = "prog-manual-2"
    snap_dup_bff["bff_decisions_pages"][1]["items"].append(dup_bff)
    for page in snap_dup_bff["bff_decisions_pages"]:
        page["page_info"]["total"] = 9
    res_bff = verifier.verify_snapshot(snap_dup_bff)
    assert res_bff["passed"] is False
    assert "conflicting_duplicate_decision:bff:dec-followup-3" in res_bff["failures"]
    assert any(f.startswith("forbidden_program_link:incident_followup_required") for f in res_bff["failures"])

    # Finding 2c: qualification row metric_name=severity1_incident_count retains program_id while program links cleared
    for forbidden_metric, expected_failure in (
        ("severity1_incident_count", "forbidden_program_link:severity1_incident_count"),
        ("incident_followup_required", "forbidden_program_link:incident_followup_required"),
    ):
        snap_qual_link = _positive_snapshot()
        snap_qual_link["owner_qualification_pages"][0]["items"][0]["metric_name"] = forbidden_metric
        snap_qual_link["bff_qualification_pages"][0]["data"]["items"][0]["metric_name"] = forbidden_metric
        for prog_list in (snap_qual_link["owner_programs"], [snap_qual_link["bff_programs_pages"][0]["items"][0]]):
            prog_list[0]["source_decision_ids"] = []
            prog_list[0].pop("qualification", None)
        res_ql = verifier.verify_snapshot(snap_qual_link)
        assert res_ql["passed"] is False
        assert any(f.startswith(expected_failure) for f in res_ql["failures"])


def test_detects_missing_pagination_termination_proof_and_future_evaluated_at() -> None:
    # Finding 3a: drop owner_programs, keep only page 0 of bff_programs_pages, and delete page_info
    snap_no_pinfo = _positive_snapshot()
    del snap_no_pinfo["owner_programs"]
    snap_no_pinfo["bff_programs_pages"] = snap_no_pinfo["bff_programs_pages"][:1]
    del snap_no_pinfo["bff_programs_pages"][0]["page_info"]
    res_no_pinfo = verifier.verify_snapshot(snap_no_pinfo)
    assert res_no_pinfo["passed"] is False
    assert "pagination_incomplete:bff_programs:page_0_missing_page_info" in res_no_pinfo["failures"]

    # Finding 3b: page_info exists but omits next_page_token key
    snap_no_tok = _positive_snapshot()
    del snap_no_tok["owner_programs"]
    snap_no_tok["bff_programs_pages"] = snap_no_tok["bff_programs_pages"][:1]
    snap_no_tok["bff_programs_pages"][0]["page_info"] = {}
    res_no_tok = verifier.verify_snapshot(snap_no_tok)
    assert res_no_tok["passed"] is False
    assert "pagination_incomplete:bff_programs:page_0_missing_next_page_token" in res_no_tok["failures"]

    # Finding 3c: evaluated_at is in the future relative to snapshot capture (2026-12-15 > 2026-12-14)
    snap_future = _positive_snapshot()
    future_eval = "2026-12-15T01:59:00Z"
    for page in snap_future["owner_qualification_pages"]:
        page["evaluated_at"] = future_eval
    for page in snap_future["bff_qualification_pages"]:
        page["data"]["evaluated_at"] = future_eval
    res_future = verifier.verify_snapshot(snap_future)
    assert res_future["passed"] is False
    assert any(
        f.startswith("window_drift:qualification_evaluated_at_after_observation_window")
        for f in res_future["failures"]
    )


def test_detects_postmortem_non_draft_rows_and_incomplete_postmortem_pages() -> None:
    # Finding 4a: omit owner_postmortem_drafts_pages, BFF row is published with total=1 and journal=1
    snap_pub = _positive_snapshot()
    del snap_pub["owner_postmortem_drafts_pages"]
    snap_pub["postmortem_drafts_pages"] = [
        {
            "data": [{"postmortem_id": "pm-pub-1", "tenant_id": TENANT, "status": "published"}],
            "page_info": {"total": 1, "page_size": 1, "next_page_token": None},
            "meta": {"snapshot_at": NOW_STR, "surfaces": {"postmortems": {"status": "ok"}}},
        }
    ]
    snap_pub["bff_journal"]["data"]["auto_proposal_counts"]["postmortem_draft"] = 1
    res_pub = verifier.verify_snapshot(snap_pub)
    assert res_pub["passed"] is False
    assert "non_draft_postmortem_in_draft_source:postmortem_drafts:pm-pub-1:published" in res_pub["failures"]
    assert any(f.startswith("postmortem_draft_total_mismatch:postmortem_drafts") for f in res_pub["failures"])
    assert any(f.startswith("journal_recount_mismatch:postmortem_draft") for f in res_pub["failures"])

    # Finding 4b: missing second page of postmortem_drafts_pages
    snap_pm_page = _positive_snapshot()
    snap_pm_page["postmortem_drafts_pages"] = snap_pm_page["postmortem_drafts_pages"][:1]
    res_pm_page = verifier.verify_snapshot(snap_pm_page)
    assert res_pm_page["passed"] is False
    assert "pagination_incomplete:postmortem_drafts:next_page_token_unfetched" in res_pm_page["failures"]

    # Finding 4c: postmortem page_info missing next_page_token
    snap_pm_tok = _positive_snapshot()
    snap_pm_tok["postmortem_drafts_pages"] = [
        {
            "data": [{"postmortem_id": "pm-draft-1", "tenant_id": TENANT, "status": "draft"}],
            "page_info": {"total": 1, "page_size": 1},
            "meta": {"snapshot_at": NOW_STR, "surfaces": {"postmortems": {"status": "ok"}}},
        }
    ]
    res_pm_tok = verifier.verify_snapshot(snap_pm_tok)
    assert res_pm_tok["passed"] is False
    assert "pagination_incomplete:postmortem_drafts:page_0_missing_next_page_token" in res_pm_tok["failures"]


# ---------------------------------------------------------------------------
# 8. HTTP transport read-only, zero credential leak, no auto-login, zero disk write
# ---------------------------------------------------------------------------


def test_http_cli_is_get_only_never_leaks_secrets_and_writes_no_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snap = _positive_snapshot()
    live_dt = datetime.now(timezone.utc).replace(microsecond=0)
    live_now = live_dt.isoformat().replace("+00:00", "Z")
    live_eval = (live_dt - timedelta(seconds=60)).isoformat().replace("+00:00", "Z")
    snap["captured_at"] = live_now
    snap["bff_journal"]["meta"]["snapshot_at"] = live_now
    for page in snap["bff_decisions_pages"]:
        page["meta"]["snapshot_at"] = live_now
    for page in snap["bff_qualification_pages"]:
        page["meta"]["snapshot_at"] = live_now
        page["data"]["evaluated_at"] = live_eval
    for page in snap["owner_qualification_pages"]:
        page["evaluated_at"] = live_eval
    for prog in snap["owner_programs"]:
        if isinstance(prog.get("qualification"), dict) and prog["qualification"].get("evaluated_at") == EVAL_AT_STR:
            prog["qualification"]["evaluated_at"] = live_eval
            if prog.get("created_at") == EVAL_AT_STR:
                prog["created_at"] = live_eval
    for page in snap["bff_programs_pages"]:
        page["meta"]["snapshot_at"] = live_now
        for prog in page.get("items") or []:
            if isinstance(prog.get("qualification"), dict) and prog["qualification"].get("evaluated_at") == EVAL_AT_STR:
                prog["qualification"]["evaluated_at"] = live_eval
                if prog.get("created_at") == EVAL_AT_STR:
                    prog["created_at"] = live_eval
    for page in snap["postmortem_drafts_pages"]:
        page["meta"]["snapshot_at"] = live_now
    seen_requests: List[Tuple[str, str]] = []
    fail_with_401 = {"enabled": False}

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:  # pragma: no cover
            return

        def do_POST(self) -> None:
            seen_requests.append(("POST", self.path))
            self.send_response(405)
            self.end_headers()

        def do_GET(self) -> None:
            seen_requests.append(("GET", self.path))
            if fail_with_401["enabled"]:
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"detail":"bad token sentinel-secret-token-do-not-leak"}')
                return

            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            payload: Any
            if parsed.path == "/bff/management/evolution-journal":
                payload = snap["bff_journal"]
            elif parsed.path == "/api/v1/evolution-decisions":
                idx = 1 if qs.get("page_token") == ["4"] else 0
                payload = snap["bff_decisions_pages"][idx]
            elif parsed.path == "/bff/management/evolution-qualification":
                offset = int(qs.get("offset", ["0"])[0])
                idx = 1 if offset >= 3 else 0
                payload = snap["bff_qualification_pages"][idx]
            elif parsed.path == "/bff/evolution-programs":
                idx = 1 if qs.get("page_token") == ["1"] else 0
                payload = snap["bff_programs_pages"][idx]
            elif parsed.path == "/api/v1/postmortems":
                idx = 1 if qs.get("page_token") == ["2"] else 0
                payload = snap["postmortem_drafts_pages"][idx]
            elif parsed.path == "/api/v1/personas":
                payload = {"data": []}
            elif parsed.path == "/api/v1/incidents/inc-infra-99":
                payload = {"data": snap["incidents"]["inc-infra-99"]}
            elif parsed.path == "/api/evolution/proposals":
                payload = snap["owner_decisions"]
            elif parsed.path == "/api/evolution/program-qualification":
                offset = int(qs.get("offset", ["0"])[0])
                idx = 1 if offset >= 3 else 0
                payload = snap["owner_qualification_pages"][idx]
            elif parsed.path == "/api/evolution/programs":
                payload = {"items": snap["owner_programs"]}
            elif parsed.path == "/api/postmortems":
                idx = 1 if qs.get("page_token") == ["2"] else 0
                payload = snap["owner_postmortem_drafts_pages"][idx]
            else:
                self.send_response(404)
                self.end_headers()
                return

            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"

    run_dir = tmp_path / "clean_cwd"
    run_dir.mkdir()
    bff_secret = "sentinel-secret-token-do-not-leak"
    owner_secret = "sentinel-owner-secret-999"
    viewer_client_id = "sentinel-viewer-client-id"
    viewer_client_secret = "sentinel-viewer-client-secret-do-not-read"
    monkeypatch.setenv("EVOLUTION_RECOUNT_BFF_TOKEN", bff_secret)
    monkeypatch.setenv("EVOLUTION_RECOUNT_OWNER_TOKEN", owner_secret)
    monkeypatch.setenv("EVOLUTION_RECOUNT_POSTMORTEMS_TOKEN", owner_secret)
    monkeypatch.setenv("ACCEPTANCE_VIEWER_CLIENT_ID", viewer_client_id)
    monkeypatch.setenv("ACCEPTANCE_VIEWER_CLIENT_SECRET", viewer_client_secret)
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")

    try:
        ok_proc = subprocess.run(
            [
                sys.executable,
                str(Path(verifier.__file__).resolve()),
                "--bff-url",
                base,
                "--evolution-url",
                base,
                "--postmortems-url",
                base,
                "--tenant-id",
                TENANT,
                "--page-size",
                "4",
            ],
            cwd=str(run_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        assert ok_proc.returncode == 0, ok_proc.stderr
        ok_out = json.loads(ok_proc.stdout)
        assert ok_out["passed"] is True
        assert ok_out["source_mode"] == "owner_and_bff_http"
        assert all(method == "GET" for method, _ in seen_requests)
        assert all("dev-login" not in path for _, path in seen_requests)
        assert all("daily-sweep" not in path for _, path in seen_requests)
        assert bff_secret not in ok_proc.stdout + ok_proc.stderr
        assert owner_secret not in ok_proc.stdout + ok_proc.stderr
        assert viewer_client_id not in ok_proc.stdout + ok_proc.stderr
        assert viewer_client_secret not in ok_proc.stdout + ok_proc.stderr
        assert list(run_dir.iterdir()) == []

        # Finding 5: when EVOLUTION_RECOUNT_BFF_TOKEN is absent, viewer secrets must NOT trigger POST /bff/auth/dev-login
        monkeypatch.delenv("EVOLUTION_RECOUNT_BFF_TOKEN", raising=False)
        fail_with_401["enabled"] = True
        seen_requests.clear()
        bad_proc = subprocess.run(
            [
                sys.executable,
                str(Path(verifier.__file__).resolve()),
                "--bff-url",
                base,
                "--tenant-id",
                TENANT,
            ],
            cwd=str(run_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        assert bad_proc.returncode == 1
        bad_out = json.loads(bad_proc.stdout)
        assert bad_out["passed"] is False
        assert all(method == "GET" for method, _ in seen_requests)
        assert all("dev-login" not in path for _, path in seen_requests)
        assert bff_secret not in bad_proc.stdout + bad_proc.stderr
        assert owner_secret not in bad_proc.stdout + bad_proc.stderr
        assert viewer_client_id not in bad_proc.stdout + bad_proc.stderr
        assert viewer_client_secret not in bad_proc.stdout + bad_proc.stderr
        assert list(run_dir.iterdir()) == []
    finally:
        server.shutdown()
        server.server_close()

    verifier_source = Path(verifier.__file__).read_text(encoding="utf-8")
    assert "ACCEPTANCE_VIEWER_CLIENT_SECRET" not in verifier_source
    assert "dev-login" not in verifier_source
    assert not hasattr(verifier, "_resolve_bff_auth_token")


# ---------------------------------------------------------------------------
# 9. Review-round-2 negative & provenance checks (Findings 1-4)
# ---------------------------------------------------------------------------


def _build_4page_programs_via_router_slice() -> List[Dict[str, Any]]:
    from services.control_plane.bff.evolution.router import _default_page_slice

    programs = [
        {
            "program_id": "prog-auto-1",
            "tenant_id": TENANT,
            "name": "Auto Retrain 1",
            "status": "under_review",
            "origin": "auto_qualified",
            "created_at": EVAL_AT_STR,
            "source_decision_ids": ["dec-qual-1"],
            "qualification": {
                "decision_id": "dec-qual-1",
                "policy_version": "2026-11-05.1",
                "evaluated_at": EVAL_AT_STR,
            },
        },
        {
            "program_id": "prog-bad-2",
            "tenant_id": TENANT,
            "name": "Bad Followup Link 2",
            "status": "draft",
            "origin": "manual",
            "created_at": DEC_CREATED_STR,
            "source_decision_ids": ["dec-followup-3"],
        },
        {
            "program_id": "prog-manual-3",
            "tenant_id": TENANT,
            "name": "Manual 3",
            "status": "draft",
            "origin": "manual",
            "created_at": DEC_CREATED_STR,
            "source_decision_ids": ["dec-approved-8"],
        },
        {
            "program_id": "prog-manual-4",
            "tenant_id": TENANT,
            "name": "Manual 4",
            "status": "draft",
            "origin": "manual",
            "created_at": DEC_CREATED_STR,
            "source_decision_ids": ["dec-approved-8"],
        },
    ]
    pages: List[Dict[str, Any]] = []
    token: Optional[str] = None
    while True:
        chunk, next_tok = _default_page_slice(programs, token, 1)
        pages.append(
            {
                "items": chunk,
                "page_info": {"next_page_token": next_tok},
                "meta": {"snapshot_at": NOW_STR, "surfaces": {"evolution_programs": {"status": "ok"}}},
            }
        )
        if next_tok is None:
            break
        token = next_tok
    return pages


def test_detects_skipped_page_in_offset_token_pagination_without_total(tmp_path: Path) -> None:
    pages = _build_4page_programs_via_router_slice()
    assert len(pages) == 4
    assert [p["page_info"]["next_page_token"] for p in pages] == ["1", "2", "3", None]

    # Full 4 pages fail on forbidden link (exit 1)
    snap_full = _positive_snapshot()
    del snap_full["owner_programs"]
    snap_full["bff_programs_pages"] = copy.deepcopy(pages)
    res_full = verifier.verify_snapshot(snap_full)
    assert res_full["passed"] is False
    assert "forbidden_program_link:incident_followup_required:1" in res_full["failures"]

    # Delete page 1 (tokens remain "1", "3", None without total) -> must fail closed via offset gap!
    snap_skip_p1 = _positive_snapshot()
    del snap_skip_p1["owner_programs"]
    snap_skip_p1["bff_programs_pages"] = [
        copy.deepcopy(pages[0]),
        copy.deepcopy(pages[2]),
        copy.deepcopy(pages[3]),
    ]
    res_skip_p1 = verifier.verify_snapshot(snap_skip_p1)
    assert res_skip_p1["passed"] is False
    assert "pagination_incomplete:bff_programs:page_1_offset_gap:expected=2!=actual=3" in res_skip_p1["failures"]

    snap_file = tmp_path / "skip_p1.json"
    snap_file.write_text(json.dumps(snap_skip_p1), encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable,
            str(Path(verifier.__file__).resolve()),
            "--snapshot",
            str(snap_file),
            "--tenant-id",
            TENANT,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert json.loads(proc.stdout)["passed"] is False

    # Delete page 0 (tokens remain "2", "3", None) -> fails on page 0 offset gap
    snap_skip_p0 = _positive_snapshot()
    del snap_skip_p0["owner_programs"]
    snap_skip_p0["bff_programs_pages"] = [
        copy.deepcopy(pages[1]),
        copy.deepcopy(pages[2]),
        copy.deepcopy(pages[3]),
    ]
    res_skip_p0 = verifier.verify_snapshot(snap_skip_p0)
    assert res_skip_p0["passed"] is False
    assert "pagination_incomplete:bff_programs:page_0_offset_gap:expected=1!=actual=2" in res_skip_p0["failures"]

    # Non-offset opaque token fails closed
    snap_opaque = _positive_snapshot()
    del snap_opaque["owner_programs"]
    snap_opaque["bff_programs_pages"][0]["page_info"]["next_page_token"] = "opaque-abc"
    res_opaque = verifier.verify_snapshot(snap_opaque)
    assert res_opaque["passed"] is False
    assert "pagination_incomplete:bff_programs:page_0_non_offset_next_page_token" in res_opaque["failures"]

    # Postmortem drafts skipped middle page (with total tampered to match collected length) fails offset gap
    snap_pm_gap = _positive_snapshot()
    del snap_pm_gap["owner_postmortem_drafts_pages"]
    snap_pm_gap["postmortem_drafts_pages"] = [
        {
            "data": [{"postmortem_id": "pm-draft-1", "tenant_id": TENANT, "status": "draft"}],
            "page_info": {"total": 2, "page_size": 1, "next_page_token": "2"},
            "meta": {"snapshot_at": NOW_STR, "surfaces": {"postmortems": {"status": "ok"}}},
        },
        {
            "data": [{"postmortem_id": "pm-draft-3", "tenant_id": TENANT, "status": "draft"}],
            "page_info": {"total": 2, "page_size": 1, "next_page_token": None},
            "meta": {"snapshot_at": NOW_STR, "surfaces": {"postmortems": {"status": "ok"}}},
        },
    ]
    snap_pm_gap["bff_journal"]["data"]["auto_proposal_counts"]["postmortem_draft"] = 2
    res_pm_gap = verifier.verify_snapshot(snap_pm_gap)
    assert res_pm_gap["passed"] is False
    assert "pagination_incomplete:postmortem_drafts:page_0_offset_gap:expected=1!=actual=2" in res_pm_gap["failures"]


def test_detects_per_source_timestamp_drift_invalid_timestamps_program_future_and_zero_proposed() -> None:
    # 2a: BFF-only created_at after evaluated_at (01:59:30Z > 01:59:00Z, <= 02:00:00Z) while owner stays 01:55:00Z
    snap_bff_newer = _positive_snapshot()
    snap_bff_newer["bff_decisions_pages"][0]["items"][0]["created_at"] = "2026-12-14T01:59:30Z"
    res_bff_newer = verifier.verify_snapshot(snap_bff_newer)
    assert res_bff_newer["passed"] is False
    assert "owner_bff_mismatch:decisions:field_differs:dec-qual-1" in res_bff_newer["failures"]
    assert "window_drift:decision_newer_than_qualification_report:dec-qual-1" in res_bff_newer["failures"]

    # 2b: Both owner and BFF decision created_at set to "invalid"
    snap_invalid_dec = _positive_snapshot()
    snap_invalid_dec["owner_decisions"][0]["created_at"] = "invalid"
    snap_invalid_dec["bff_decisions_pages"][0]["items"][0]["created_at"] = "invalid"
    res_invalid_dec = verifier.verify_snapshot(snap_invalid_dec)
    assert res_invalid_dec["passed"] is False
    assert "window_drift:owner_decision_invalid_created_at:dec-qual-1" in res_invalid_dec["failures"]
    assert "window_drift:bff_decision_invalid_created_at:dec-qual-1" in res_invalid_dec["failures"]

    # 2c: Both owner and BFF program created_at in the future (2026-12-15T02:00:00Z > 2026-12-14T02:00:00Z)
    snap_future_prog = _positive_snapshot()
    snap_future_prog["owner_programs"][0]["created_at"] = "2026-12-15T02:00:00Z"
    snap_future_prog["bff_programs_pages"][0]["items"][0]["created_at"] = "2026-12-15T02:00:00Z"
    res_future_prog = verifier.verify_snapshot(snap_future_prog)
    assert res_future_prog["passed"] is False
    assert "window_drift:owner_program_created_after_observation_window:prog-auto-1" in res_future_prog["failures"]
    assert "window_drift:bff_program_created_after_observation_window:prog-auto-1" in res_future_prog["failures"]

    # Invalid program created_at also fails closed
    snap_invalid_prog = _positive_snapshot()
    snap_invalid_prog["owner_programs"][0]["created_at"] = "not-a-timestamp"
    snap_invalid_prog["bff_programs_pages"][0]["items"][0]["created_at"] = "not-a-timestamp"
    res_invalid_prog = verifier.verify_snapshot(snap_invalid_prog)
    assert res_invalid_prog["passed"] is False
    assert "window_drift:owner_program_invalid_created_at:prog-auto-1" in res_invalid_prog["failures"]
    assert "window_drift:bff_program_invalid_created_at:prog-auto-1" in res_invalid_prog["failures"]

    # 2d: All decisions approved + journal proposal counts zeroed + excluded_infrastructure=0 + stale report evaluated=6
    snap_stale_all_approved = _positive_snapshot()
    for dec in snap_stale_all_approved["owner_decisions"]:
        dec["decision_state"] = "approved"
        dec["status"] = "approved"
    for page in snap_stale_all_approved["bff_decisions_pages"]:
        for dec in page["items"]:
            dec["decision_state"] = "approved"
            dec["status"] = "approved"
    snap_stale_all_approved["bff_journal"]["data"]["auto_proposal_counts"] = {
        "threshold": 0,
        "incident_followup": 0,
        "incident_severity": 0,
        "other": 0,
        "infrastructure": 0,
        "postmortem_draft": 3,
        "total": 0,
    }
    for page in snap_stale_all_approved["owner_qualification_pages"]:
        page["excluded_infrastructure"] = 0
    for page in snap_stale_all_approved["bff_qualification_pages"]:
        page["data"]["excluded_infrastructure"] = 0
    res_stale = verifier.verify_snapshot(snap_stale_all_approved)
    assert res_stale["passed"] is False
    assert "empty_sample:proposed_decisions_empty" in res_stale["failures"]
    assert any(
        f.startswith("window_drift:qualification_row_decision_not_proposed:")
        for f in res_stale["failures"]
    )


def test_detects_missing_bff_qualification_missing_excluded_infra_and_missing_incidents() -> None:
    # 3a: Removing bff_qualification_pages / bff_decisions_pages / bff_programs_pages fails closed
    for key, expected_failure in (
        ("bff_qualification_pages", "missing_source:bff_qualification"),
        ("bff_decisions_pages", "missing_source:bff_decisions"),
        ("bff_programs_pages", "missing_source:bff_programs"),
    ):
        snap_missing = _positive_snapshot()
        del snap_missing[key]
        res_missing = verifier.verify_snapshot(snap_missing)
        assert res_missing["passed"] is False
        assert expected_failure in res_missing["failures"]

    # 3b: Removing excluded_infrastructure from both qualification reports fails closed
    snap_no_excl = _positive_snapshot()
    for page in snap_no_excl["owner_qualification_pages"]:
        page.pop("excluded_infrastructure", None)
    for page in snap_no_excl["bff_qualification_pages"]:
        page["data"].pop("excluded_infrastructure", None)
    res_no_excl = verifier.verify_snapshot(snap_no_excl)
    assert res_no_excl["passed"] is False
    assert "malformed_source:owner_qualification:missing_or_invalid_excluded_infrastructure" in res_no_excl["failures"]
    assert "malformed_source:bff_qualification:missing_or_invalid_excluded_infrastructure" in res_no_excl["failures"]
    assert any(
        f.startswith("qualification_summary_mismatch:excluded_infrastructure:")
        for f in res_no_excl["failures"]
    )

    # 3c: Deleting incidents completely with matching fallback journal counts (infra=1, followup=2) fails identically to {}
    snap_del_inc = _positive_snapshot()
    del snap_del_inc["incidents"]
    snap_del_inc["bff_journal"]["data"]["auto_proposal_counts"]["infrastructure"] = 1
    snap_del_inc["bff_journal"]["data"]["auto_proposal_counts"]["incident_followup"] = 2
    res_del_inc = verifier.verify_snapshot(snap_del_inc)
    assert res_del_inc["passed"] is False
    assert "unresolved_incident_classification:inc-infra-99" in res_del_inc["failures"]

    snap_empty_inc = _positive_snapshot()
    snap_empty_inc["incidents"] = {}
    snap_empty_inc["bff_journal"]["data"]["auto_proposal_counts"]["infrastructure"] = 1
    snap_empty_inc["bff_journal"]["data"]["auto_proposal_counts"]["incident_followup"] = 2
    res_empty_inc = verifier.verify_snapshot(snap_empty_inc)
    assert res_empty_inc["passed"] is False
    assert "unresolved_incident_classification:inc-infra-99" in res_empty_inc["failures"]


def test_detects_qualification_row_tenant_conflict_and_bff_only_unverifiable_tenant() -> None:
    # 4a: Both qualification reports page 1 row 0 carry tenant_id="other-tenant"
    snap_qrow_tenant = _positive_snapshot()
    snap_qrow_tenant["owner_qualification_pages"][1]["items"][0]["tenant_id"] = "other-tenant"
    snap_qrow_tenant["bff_qualification_pages"][1]["data"]["items"][0]["tenant_id"] = "other-tenant"
    res_qrow = verifier.verify_snapshot(snap_qrow_tenant)
    assert res_qrow["passed"] is False
    assert "tenant_mismatch:owner_qualification_row:dec-severity-4:other-tenant!=tenant-recount-a" in res_qrow["failures"]
    assert "tenant_mismatch:bff_qualification_row:dec-severity-4:other-tenant!=tenant-recount-a" in res_qrow["failures"]

    # 4b: BFF-only mode with tenant_id stripped from all decisions/programs and no page tenant fails closed
    snap_bff_only_no_tenant = _positive_snapshot()
    for owner_key in (
        "owner_decisions",
        "owner_qualification_pages",
        "owner_programs",
        "owner_postmortem_drafts_pages",
    ):
        del snap_bff_only_no_tenant[owner_key]
    for page in snap_bff_only_no_tenant["bff_decisions_pages"]:
        for item in page["items"]:
            item.pop("tenant_id", None)
    for page in snap_bff_only_no_tenant["bff_programs_pages"]:
        for item in page["items"]:
            item.pop("tenant_id", None)
    res_unverifiable = verifier.verify_snapshot(snap_bff_only_no_tenant)
    assert res_unverifiable["passed"] is False
    assert any(f.startswith("tenant_unverifiable:bff_decision:") for f in res_unverifiable["failures"])
    assert any(f.startswith("tenant_unverifiable:bff_program:") for f in res_unverifiable["failures"])

    # Positive companion 1: BFF-only passes when every BFF decisions/programs page carries meta.tenant_id == TENANT
    # and captured HTTP _request provenance proves pagination starting offset/tokens without total
    snap_bff_only_page_tenant = copy.deepcopy(snap_bff_only_no_tenant)
    for page in snap_bff_only_page_tenant["bff_decisions_pages"]:
        page["meta"]["tenant_id"] = TENANT
    for idx, page in enumerate(snap_bff_only_page_tenant["bff_programs_pages"]):
        page["meta"]["tenant_id"] = TENANT
        page["_request"] = {
            "page_token": None if idx == 0 else "1",
            "offset": idx,
            "page_size": 1,
        }
    res_bff_page_tenant = verifier.verify_snapshot(snap_bff_only_page_tenant)
    assert res_bff_page_tenant["passed"] is True, res_bff_page_tenant["failures"]

    # Positive companion 2: Owner+BFF passes when BFF items omit tenant_id while owner items verify TENANT
    snap_owner_traces_bff = _positive_snapshot()
    for page in snap_owner_traces_bff["bff_decisions_pages"]:
        for item in page["items"]:
            item.pop("tenant_id", None)
    for page in snap_owner_traces_bff["bff_programs_pages"]:
        for item in page["items"]:
            item.pop("tenant_id", None)
    res_owner_traces = verifier.verify_snapshot(snap_owner_traces_bff)
    assert res_owner_traces["passed"] is True, res_owner_traces["failures"]


# ---------------------------------------------------------------------------
# 10. Review-round-3 negative & provenance checks (Findings 1-4)
# ---------------------------------------------------------------------------


def _run_cli_snapshot(tmp_path: Path, name: str, snap: Mapping[str, Any]) -> Tuple[int, Dict[str, Any]]:
    snap_file = tmp_path / f"{name}.json"
    snap_file.write_text(json.dumps(snap), encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable,
            str(Path(verifier.__file__).resolve()),
            "--snapshot",
            str(snap_file),
            "--tenant-id",
            TENANT,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode, json.loads(proc.stdout)


def test_round3_finding1_unverified_terminal_page_and_http_request_provenance(tmp_path: Path) -> None:
    pages = _build_4page_programs_via_router_slice()
    assert len(pages) == 4

    # 1a: Keep only pages[0] and pages[3] offline (no total, no _request, no owner_programs) -> MUST FAIL
    snap_0_3 = _positive_snapshot()
    del snap_0_3["owner_programs"]
    snap_0_3["bff_programs_pages"] = [copy.deepcopy(pages[0]), copy.deepcopy(pages[3])]
    rc_0_3, out_0_3 = _run_cli_snapshot(tmp_path, "r3_f1_0_3_offline", snap_0_3)
    assert rc_0_3 == 1
    assert out_0_3["passed"] is False
    assert "pagination_incomplete:bff_programs:unverifiable_page_positions" in out_0_3["failures"]

    # 1b: Swap page 2 & 3 items and delete page 3 offline (no total, no _request, no owner_programs) -> MUST FAIL
    swapped_pages = copy.deepcopy(pages)
    swapped_pages[1]["items"], swapped_pages[2]["items"] = swapped_pages[2]["items"], swapped_pages[1]["items"]
    snap_swap_del = _positive_snapshot()
    del snap_swap_del["owner_programs"]
    snap_swap_del["bff_programs_pages"] = [swapped_pages[0], swapped_pages[1], swapped_pages[3]]
    rc_swap, out_swap = _run_cli_snapshot(tmp_path, "r3_f1_swap_offline", snap_swap_del)
    assert rc_swap == 1
    assert out_swap["passed"] is False
    assert "pagination_incomplete:bff_programs:unverifiable_page_positions" in out_swap["failures"]

    # 1c: Full 4-page clean offline without total, _request, or owner_programs -> MUST FAIL (unverifiable positions)
    clean_4_programs = [
        {
            "program_id": "prog-auto-1",
            "tenant_id": TENANT,
            "name": "Auto Retrain 1",
            "status": "under_review",
            "origin": "auto_qualified",
            "created_at": EVAL_AT_STR,
            "source_decision_ids": ["dec-qual-1"],
            "qualification": {
                "decision_id": "dec-qual-1",
                "policy_version": "2026-11-05.1",
                "evaluated_at": EVAL_AT_STR,
            },
        },
        *[
            {
                "program_id": f"prog-clean-{idx}",
                "tenant_id": TENANT,
                "name": f"Clean Manual {idx}",
                "status": "draft",
                "origin": "manual",
                "created_at": DEC_CREATED_STR,
                "source_decision_ids": ["dec-approved-8"],
            }
            for idx in (2, 3, 4)
        ],
    ]
    clean_4_pages: List[Dict[str, Any]] = []
    for idx, prog in enumerate(clean_4_programs):
        clean_4_pages.append(
            {
                "items": [copy.deepcopy(prog)],
                "page_info": {"next_page_token": str(idx + 1) if idx < 3 else None},
                "meta": {"snapshot_at": NOW_STR, "surfaces": {"evolution_programs": {"status": "ok"}}},
            }
        )
    snap_clean_offline = _positive_snapshot()
    del snap_clean_offline["owner_programs"]
    snap_clean_offline["bff_programs_pages"] = copy.deepcopy(clean_4_pages)
    res_clean_offline = verifier.verify_snapshot(snap_clean_offline)
    assert res_clean_offline["passed"] is False
    assert "pagination_incomplete:bff_programs:unverifiable_page_positions" in res_clean_offline["failures"]

    # 1d: Captured HTTP _request provenance allows clean 4 pages to pass, while catching skipped/swapped pages!
    clean_4_http_pages = copy.deepcopy(clean_4_pages)
    for idx, p in enumerate(clean_4_http_pages):
        p["_request"] = {
            "page_token": None if idx == 0 else str(idx),
            "offset": idx,
            "page_size": 1,
        }
    snap_clean_http = _positive_snapshot()
    del snap_clean_http["owner_programs"]
    snap_clean_http["bff_programs_pages"] = copy.deepcopy(clean_4_http_pages)
    rc_clean_http, out_clean_http = _run_cli_snapshot(tmp_path, "r3_f1_clean_http", snap_clean_http)
    assert rc_clean_http == 0, out_clean_http["failures"]
    assert out_clean_http["passed"] is True

    # Captured HTTP pages[0] + pages[3] -> rejected by request token/offset check
    snap_http_0_3 = _positive_snapshot()
    del snap_http_0_3["owner_programs"]
    snap_http_0_3["bff_programs_pages"] = [
        copy.deepcopy(clean_4_http_pages[0]),
        copy.deepcopy(clean_4_http_pages[3]),
    ]
    res_http_0_3 = verifier.verify_snapshot(snap_http_0_3)
    assert res_http_0_3["passed"] is False
    assert any(f.startswith("pagination_incomplete:bff_programs:page_1_request_token_mismatch") for f in res_http_0_3["failures"])
    assert any(f.startswith("pagination_incomplete:bff_programs:page_1_request_offset_mismatch") for f in res_http_0_3["failures"])

    # Captured HTTP swapped pages[1]/pages[2] and deleted pages[2] -> rejected by request token/offset check
    snap_http_swap = _positive_snapshot()
    del snap_http_swap["owner_programs"]
    p1_swapped = copy.deepcopy(clean_4_http_pages[1])
    p1_swapped["items"] = copy.deepcopy(clean_4_http_pages[2]["items"])
    snap_http_swap["bff_programs_pages"] = [
        copy.deepcopy(clean_4_http_pages[0]),
        p1_swapped,
        copy.deepcopy(clean_4_http_pages[3]),
    ]
    res_http_swap = verifier.verify_snapshot(snap_http_swap)
    assert res_http_swap["passed"] is False
    assert any(f.startswith("pagination_incomplete:bff_programs:page_2_request_token_mismatch") for f in res_http_swap["failures"])
    assert any(f.startswith("pagination_incomplete:bff_programs:page_2_request_offset_mismatch") for f in res_http_swap["failures"])

    # 1e: Live verify_http BFF-only positive test with 4 clean programs paginated at page_size=1
    base_snap = _positive_snapshot()
    live_dt = datetime.now(timezone.utc).replace(microsecond=0)
    live_now = live_dt.isoformat().replace("+00:00", "Z")
    live_eval = (live_dt - timedelta(seconds=60)).isoformat().replace("+00:00", "Z")
    base_snap["bff_journal"]["meta"]["snapshot_at"] = live_now
    clean_4_http_live = copy.deepcopy(clean_4_pages)
    for p in clean_4_http_live:
        p["meta"]["snapshot_at"] = live_now
        for prog in p.get("items") or []:
            if isinstance(prog.get("qualification"), dict) and prog["qualification"].get("evaluated_at") == EVAL_AT_STR:
                prog["qualification"]["evaluated_at"] = live_eval
                if prog.get("created_at") == EVAL_AT_STR:
                    prog["created_at"] = live_eval

    def _requester(kind: str, path: str) -> Any:
        assert kind == "bff"
        parsed = urlparse(path)
        qs = parse_qs(parsed.query)
        if parsed.path == "/bff/management/evolution-journal":
            return base_snap["bff_journal"]
        if parsed.path == "/api/v1/evolution-decisions":
            tok = qs.get("page_token", [None])[0]
            start = int(tok) if tok else 0
            chunk = base_snap["owner_decisions"][start : start + 1]
            nxt = str(start + 1) if start + 1 < len(base_snap["owner_decisions"]) else None
            return {
                "items": copy.deepcopy(chunk),
                "page_info": {"next_page_token": nxt, "total": len(base_snap["owner_decisions"])},
                "meta": {"snapshot_at": live_now},
            }
        if parsed.path == "/bff/management/evolution-qualification":
            offset = int(qs.get("offset", ["0"])[0])
            all_q = base_snap["owner_qualification_pages"][0]["items"] + base_snap["owner_qualification_pages"][1]["items"]
            header = {k: v for k, v in base_snap["owner_qualification_pages"][0].items() if k not in {"items", "limit", "offset"}}
            header["evaluated_at"] = live_eval
            return {"data": {**header, "items": copy.deepcopy(all_q[offset : offset + 1]), "limit": 1, "offset": offset}, "meta": {"snapshot_at": live_now}}
        if parsed.path == "/bff/evolution-programs":
            tok = qs.get("page_token", [None])[0]
            start = int(tok) if tok else 0
            return copy.deepcopy(clean_4_http_live[start])
        if parsed.path == "/api/v1/postmortems":
            tok = qs.get("page_token", [None])[0]
            start = int(tok) if tok else 0
            pm_all = (
                base_snap["postmortem_drafts_pages"][0]["data"]
                + base_snap["postmortem_drafts_pages"][1]["data"]
            )
            nxt = str(start + 1) if start + 1 < len(pm_all) else None
            return {
                "data": copy.deepcopy(pm_all[start : start + 1]),
                "page_info": {"total": len(pm_all), "page_size": 1, "next_page_token": nxt},
                "meta": {"snapshot_at": live_now, "surfaces": {"postmortems": {"status": "ok"}}},
            }
        if parsed.path == "/api/v1/personas":
            return {"data": []}
        if parsed.path == "/api/v1/incidents/inc-infra-99":
            return {"data": base_snap["incidents"]["inc-infra-99"]}
        raise AssertionError(f"unexpected path: {path}")

    res_http = verifier.verify_http(
        bff_url="http://bff.local",
        tenant_id=TENANT,
        page_size=1,
        requester=_requester,
    )
    assert res_http["passed"] is True, res_http["failures"]


def test_round3_finding2_rejects_malformed_program_and_decision_link_types(tmp_path: Path) -> None:
    # 2a: Delete owner_programs and set bff_programs_pages[1].items[0].source_decision_ids = "dec-followup-3"
    snap_str = _positive_snapshot()
    del snap_str["owner_programs"]
    snap_str["bff_programs_pages"][1]["items"][0]["source_decision_ids"] = "dec-followup-3"
    rc_str, out_str = _run_cli_snapshot(tmp_path, "r3_f2_src_str", snap_str)
    assert rc_str == 1
    assert out_str["passed"] is False
    assert "malformed_program_link:bff:prog-manual-2:source_decision_ids_not_list" in out_str["failures"]

    # 2b: Non-string item inside source_decision_ids
    snap_item = _positive_snapshot()
    del snap_item["owner_programs"]
    snap_item["bff_programs_pages"][1]["items"][0]["source_decision_ids"] = [123]
    res_item = verifier.verify_snapshot(snap_item)
    assert res_item["passed"] is False
    assert "malformed_program_link:bff:prog-manual-2:invalid_source_decision_ids_item" in res_item["failures"]

    # 2c: Non-object program.qualification
    snap_qual_obj = _positive_snapshot()
    del snap_qual_obj["owner_programs"]
    snap_qual_obj["bff_programs_pages"][0]["items"][0]["qualification"] = "dec-followup-3"
    res_qual_obj = verifier.verify_snapshot(snap_qual_obj)
    assert res_qual_obj["passed"] is False
    assert "malformed_program_link:bff:prog-auto-1:qualification_not_object" in res_qual_obj["failures"]

    # 2d: Non-string decision.program_id and qual_row.program_id
    snap_dec_ref = _positive_snapshot()
    snap_dec_ref["bff_decisions_pages"][0]["items"][2]["program_id"] = ["prog-rogue-1"]
    res_dec_ref = verifier.verify_snapshot(snap_dec_ref)
    assert res_dec_ref["passed"] is False
    assert "malformed_decision_link:bff:dec-followup-3:invalid_program_id" in res_dec_ref["failures"]

    snap_qrow_ref = _positive_snapshot()
    snap_qrow_ref["bff_qualification_pages"][0]["data"]["items"][1]["program_id"] = ["prog-rogue-1"]
    res_qrow_ref = verifier.verify_snapshot(snap_qrow_ref)
    assert res_qrow_ref["passed"] is False
    assert "malformed_qualification_row:bff_qualification:dec-thresh-fail-2:invalid_program_id" in res_qrow_ref["failures"]


def test_round3_finding3_rejects_all_explicit_tenant_conflicts(tmp_path: Path) -> None:
    # 3a: bff_qualification_pages[1].tenant_id = "other-tenant"
    snap_qpage = _positive_snapshot()
    snap_qpage["bff_qualification_pages"][1]["tenant_id"] = "other-tenant"
    rc_qp, out_qp = _run_cli_snapshot(tmp_path, "r3_f3_qual_page_tenant", snap_qpage)
    assert rc_qp == 1
    assert out_qp["passed"] is False
    assert f"tenant_mismatch:bff_qualification[1].tenant_id:other-tenant!={TENANT}" in out_qp["failures"]

    # 3b: bff_journal.tenant_id = "other-tenant"
    snap_j = _positive_snapshot()
    snap_j["bff_journal"]["tenant_id"] = "other-tenant"
    rc_j, out_j = _run_cli_snapshot(tmp_path, "r3_f3_journal_tenant", snap_j)
    assert rc_j == 1
    assert out_j["passed"] is False
    assert f"tenant_mismatch:bff_journal.tenant_id:other-tenant!={TENANT}" in out_j["failures"]

    # 3c: bff_decisions_pages[0].items[0].metadata.tenant_id = "other-tenant" (top-level tenant_id unchanged)
    snap_dmeta = _positive_snapshot()
    snap_dmeta["bff_decisions_pages"][0]["items"][0]["metadata"]["tenant_id"] = "other-tenant"
    rc_dm, out_dm = _run_cli_snapshot(tmp_path, "r3_f3_dec_meta_tenant", snap_dmeta)
    assert rc_dm == 1
    assert out_dm["passed"] is False
    assert f"tenant_mismatch:bff_decision:dec-qual-1:metadata.tenant_id:other-tenant!={TENANT}" in out_dm["failures"]

    # 3d: bff_programs_pages[0].items[0].metadata.tenant_id = "other-tenant"
    snap_pmeta = _positive_snapshot()
    snap_pmeta["bff_programs_pages"][0]["items"][0].setdefault("metadata", {})["tenant_id"] = "other-tenant"
    res_pm = verifier.verify_snapshot(snap_pmeta)
    assert res_pm["passed"] is False
    assert f"tenant_mismatch:bff_program:prog-auto-1:metadata.tenant_id:other-tenant!={TENANT}" in res_pm["failures"]


def test_round3_finding4_rejects_unqualified_without_failed_and_non_rfc3339_timestamps(tmp_path: Path) -> None:
    # 4a: dec-thresh-fail-2 all 6 criteria not_evaluated, first_failing_criterion=None, persistent_breach removed from summary
    snap_no_fail = _positive_snapshot()
    for row in (
        snap_no_fail["owner_qualification_pages"][0]["items"][1],
        snap_no_fail["bff_qualification_pages"][0]["data"]["items"][1],
    ):
        row["first_failing_criterion"] = None
        for crit in row["criteria"]:
            crit["result"] = "not_evaluated"
    for page in snap_no_fail["owner_qualification_pages"]:
        page["counts_by_first_failing_criterion"].pop("persistent_breach", None)
    for page in snap_no_fail["bff_qualification_pages"]:
        page["data"]["counts_by_first_failing_criterion"].pop("persistent_breach", None)
    rc_nf, out_nf = _run_cli_snapshot(tmp_path, "r3_f4_no_failed_crit", snap_no_fail)
    assert rc_nf == 1
    assert out_nf["passed"] is False
    assert "malformed_qualification_row:dec-thresh-fail-2:unqualified_without_failed_criterion" in out_nf["failures"]
    assert "qualification_summary_mismatch:unaccounted_unqualified_rows:4!=5" in out_nf["failures"]

    # 4b: Both owner and BFF first decision created_at = "2026-12-14T01Z" -> rejected as invalid RFC 3339
    snap_ts = _positive_snapshot()
    snap_ts["owner_decisions"][0]["created_at"] = "2026-12-14T01Z"
    snap_ts["bff_decisions_pages"][0]["items"][0]["created_at"] = "2026-12-14T01Z"
    rc_ts, out_ts = _run_cli_snapshot(tmp_path, "r3_f4_non_rfc3339", snap_ts)
    assert rc_ts == 1
    assert out_ts["passed"] is False
    assert "window_drift:owner_decision_invalid_created_at:dec-qual-1" in out_ts["failures"]
    assert "window_drift:bff_decision_invalid_created_at:dec-qual-1" in out_ts["failures"]

    # Direct _parse_rfc3339 strict RFC 3339 §5.6 grammar checks
    for bad in (
        "2026-12-14T01Z",
        "2026-12-14T01:55Z",
        "20261214T015500Z",
        "2026-12-14T01:55:00+00",
        "2026-12-14T24:00:00Z",
        "2026-02-30T01:55:00Z",
        " 2026-12-14T01:55:00Z",
        "2026-12-14T01:55:00",
    ):
        assert verifier._parse_rfc3339(bad) is None, f"should reject {bad!r}"
    for good in (
        "2026-12-14T01:55:00Z",
        "2026-12-14t01:55:00z",
        "2026-12-14T01:55:00.123456Z",
        "2026-12-14T01:55:00.123456789Z",
        "2026-12-14T09:55:00+08:00",
    ):
        assert verifier._parse_rfc3339(good) is not None, f"should accept {good!r}"


# ---------------------------------------------------------------------------
# 11. Review-round-4 negative checks (Findings 1-4)
# ---------------------------------------------------------------------------


def _make_live_http_requester(
    snap: Mapping[str, Any],
    *,
    overrides: Optional[Mapping[str, Any]] = None,
    clock: Optional[Callable[[], datetime]] = None,
):
    raw_dt = clock() if clock is not None else datetime.now(timezone.utc)
    if raw_dt.tzinfo is None:
        raw_dt = raw_dt.replace(tzinfo=timezone.utc)
    else:
        raw_dt = raw_dt.astimezone(timezone.utc)
    live_dt = raw_dt.replace(microsecond=0)
    live_now = live_dt.isoformat().replace("+00:00", "Z")
    live_eval = (live_dt - timedelta(seconds=60)).isoformat().replace("+00:00", "Z")

    live_snap = copy.deepcopy(dict(snap))
    orig_eval_at = None
    if live_snap.get("owner_qualification_pages"):
        orig_eval_at = live_snap["owner_qualification_pages"][0].get("evaluated_at")
    elif live_snap.get("bff_qualification_pages"):
        orig_eval_at = (live_snap["bff_qualification_pages"][0].get("data") or {}).get("evaluated_at")
    live_snap["captured_at"] = live_now
    live_snap["bff_journal"]["meta"]["snapshot_at"] = live_now
    for page in live_snap["bff_decisions_pages"]:
        page["meta"]["snapshot_at"] = live_now
    for page in live_snap["bff_qualification_pages"]:
        page["meta"]["snapshot_at"] = live_now
        page["data"]["evaluated_at"] = live_eval
    for page in live_snap["owner_qualification_pages"]:
        page["evaluated_at"] = live_eval
    for prog in live_snap.get("owner_programs") or []:
        if (
            orig_eval_at
            and isinstance(prog, dict)
            and isinstance(prog.get("qualification"), dict)
            and prog["qualification"].get("evaluated_at") == orig_eval_at
        ):
            prog["qualification"]["evaluated_at"] = live_eval
            if prog.get("created_at") == orig_eval_at:
                prog["created_at"] = live_eval
    for page in live_snap["bff_programs_pages"]:
        page["meta"]["snapshot_at"] = live_now
        for prog in page.get("items") or []:
            if (
                orig_eval_at
                and isinstance(prog, dict)
                and isinstance(prog.get("qualification"), dict)
                and prog["qualification"].get("evaluated_at") == orig_eval_at
            ):
                prog["qualification"]["evaluated_at"] = live_eval
                if prog.get("created_at") == orig_eval_at:
                    prog["created_at"] = live_eval
    for page in live_snap["postmortem_drafts_pages"]:
        page["meta"]["snapshot_at"] = live_now

    ov = dict(overrides or {})

    def _requester(kind: str, path: str) -> Any:
        parsed = urlparse(path)
        qs = parse_qs(parsed.query)
        if parsed.path in ov:
            val = ov[parsed.path]
            return val(kind, path) if callable(val) else copy.deepcopy(val)
        if kind == "bff":
            if parsed.path == "/bff/management/evolution-journal":
                return live_snap["bff_journal"]
            if parsed.path == "/api/v1/evolution-decisions":
                idx = 1 if qs.get("page_token") == ["4"] else 0
                return live_snap["bff_decisions_pages"][idx]
            if parsed.path == "/bff/management/evolution-qualification":
                offset = int(qs.get("offset", ["0"])[0])
                idx = 1 if offset >= 3 else 0
                return live_snap["bff_qualification_pages"][idx]
            if parsed.path == "/bff/evolution-programs":
                idx = 1 if qs.get("page_token") == ["1"] else 0
                return live_snap["bff_programs_pages"][idx]
            if parsed.path == "/api/v1/postmortems":
                idx = 1 if qs.get("page_token") == ["2"] else 0
                return live_snap["postmortem_drafts_pages"][idx]
            if parsed.path == "/api/v1/personas":
                return {"data": []}
            if parsed.path == "/api/v1/incidents/inc-infra-99":
                return {"data": live_snap["incidents"]["inc-infra-99"]}
        elif kind == "evolution":
            if parsed.path == "/api/evolution/proposals":
                return live_snap["owner_decisions"]
            if parsed.path == "/api/evolution/program-qualification":
                offset = int(qs.get("offset", ["0"])[0])
                idx = 1 if offset >= 3 else 0
                return live_snap["owner_qualification_pages"][idx]
            if parsed.path == "/api/evolution/programs":
                return live_snap["owner_programs"]
        elif kind == "postmortems":
            if parsed.path == "/api/postmortems":
                idx = 1 if qs.get("page_token") == ["2"] else 0
                return live_snap["owner_postmortem_drafts_pages"][idx]
        raise AssertionError(f"unexpected request: {kind} {path}")

    return _requester


def test_round4_finding1_rejects_null_owner_http_and_snapshot_sources(tmp_path: Path) -> None:
    base_snap = _positive_snapshot()

    # Baseline owner+BFF HTTP passes
    ok_res = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(base_snap),
    )
    assert ok_res["passed"] is True, ok_res["failures"]
    assert ok_res["source_mode"] == "owner_and_bff_http"

    # 1a: /api/evolution/proposals returns JSON null -> MUST FAIL (no BFF fallback)
    res_null_prop = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(base_snap, overrides={"/api/evolution/proposals": None}),
    )
    assert res_null_prop["passed"] is False
    assert "malformed_source:owner_decisions:null" in res_null_prop["failures"]
    assert "missing_source:owner_decisions" in res_null_prop["failures"]

    # 1b: /api/evolution/programs returns JSON null -> MUST FAIL (no BFF fallback)
    res_null_prog = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(base_snap, overrides={"/api/evolution/programs": None}),
    )
    assert res_null_prog["passed"] is False
    assert "malformed_source:owner_programs:null" in res_null_prog["failures"]
    assert "missing_source:owner_programs" in res_null_prog["failures"]

    # 1c: /api/evolution/program-qualification returns JSON null -> MUST FAIL
    res_null_qual = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(base_snap, overrides={"/api/evolution/program-qualification": None}),
    )
    assert res_null_qual["passed"] is False
    assert "malformed_source:owner_qualification:page_0_not_object" in res_null_qual["failures"]
    assert "missing_source:owner_qualification" in res_null_qual["failures"]

    # 1d: /api/postmortems?status=draft returns JSON null when postmortems_url specified -> MUST FAIL
    res_null_pm = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(base_snap, overrides={"/api/postmortems": None}),
    )
    assert res_null_pm["passed"] is False
    assert "pagination_incomplete:owner_postmortem_drafts:missing_pagination_envelope" in res_null_pm["failures"]
    assert "missing_source:owner_postmortem_drafts" in res_null_pm["failures"]

    # 1e: Offline snapshot with explicit owner_decisions=None / owner_programs=None fails CLI
    for key in ("owner_decisions", "owner_programs"):
        snap_null = _positive_snapshot()
        snap_null[key] = None
        rc, out = _run_cli_snapshot(tmp_path, f"r4_f1_null_{key}", snap_null)
        assert rc == 1
        assert out["passed"] is False
        assert f"malformed_source:{key}:null" in out["failures"]


def test_round4_finding2_rejects_bad_incident_envelope_id_tenant_null_data_and_dup_override(
    tmp_path: Path,
) -> None:
    base_snap = _positive_snapshot()

    # 2a: /api/v1/incidents/inc-infra-99 returns data.incident_id="inc-other" -> MUST FAIL
    res_wrong_id = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(
            base_snap,
            overrides={
                "/api/v1/incidents/inc-infra-99": {
                    "data": {"incident_id": "inc-other", "incident_cluster_id": "infrastructure:vm-disk"},
                    "meta": {},
                }
            },
        ),
    )
    assert res_wrong_id["passed"] is False
    assert "malformed_source:incidents:inc-infra-99:id_mismatch:inc-other!=inc-infra-99" in res_wrong_id["failures"]
    assert "unresolved_incident_classification:inc-infra-99" in res_wrong_id["failures"]

    # 2b: /api/v1/incidents/inc-infra-99 returns outer meta.tenant_id="other-tenant" -> MUST FAIL
    res_meta_tenant = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(
            base_snap,
            overrides={
                "/api/v1/incidents/inc-infra-99": {
                    "data": {"incident_id": "inc-infra-99", "incident_cluster_id": "infrastructure:vm-disk"},
                    "meta": {"tenant_id": "other-tenant"},
                }
            },
        ),
    )
    assert res_meta_tenant["passed"] is False
    assert f"tenant_mismatch:incidents:inc-infra-99.meta.tenant_id:other-tenant!={TENANT}" in res_meta_tenant["failures"]

    # 2c: /api/v1/incidents/inc-infra-99 returns data=None, meta={} with journal infra=1, followup=2 -> MUST FAIL
    snap_j12 = _positive_snapshot()
    snap_j12["bff_journal"]["data"]["auto_proposal_counts"]["infrastructure"] = 1
    snap_j12["bff_journal"]["data"]["auto_proposal_counts"]["incident_followup"] = 2
    res_null_data = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(
            snap_j12,
            overrides={"/api/v1/incidents/inc-infra-99": {"data": None, "meta": {}}},
        ),
    )
    assert res_null_data["passed"] is False
    assert "malformed_source:incidents:inc-infra-99:invalid_data" in res_null_data["failures"]
    assert "unresolved_incident_classification:inc-infra-99" in res_null_data["failures"]

    # 2d: Offline incidents list with same incident_id (other-tenant first, TENANT second) -> MUST FAIL (no overwrite)
    snap_dup_inc = _positive_snapshot()
    snap_dup_inc["incidents"] = [
        {"incident_id": "inc-infra-99", "tenant_id": "other-tenant", "incident_cluster_id": "infrastructure:vm-disk"},
        {"incident_id": "inc-infra-99", "tenant_id": TENANT, "incident_cluster_id": "infrastructure:vm-disk"},
    ]
    rc_dup, out_dup = _run_cli_snapshot(tmp_path, "r4_f2_dup_inc_list", snap_dup_inc)
    assert rc_dup == 1
    assert out_dup["passed"] is False
    assert f"tenant_mismatch:incident:inc-infra-99:other-tenant!={TENANT}" in out_dup["failures"]
    assert "conflicting_duplicate_incident:inc-infra-99" in out_dup["failures"]


def test_round4_finding3_rejects_missing_drafted_and_bool_int_qualification_counts(
    tmp_path: Path,
) -> None:
    # 3a: Delete drafted from every row on both sides and set page summaries drafted=0 -> MUST FAIL
    snap_missing_drafted = _positive_snapshot()
    for page in snap_missing_drafted["owner_qualification_pages"]:
        page["drafted"] = 0
        for item in page["items"]:
            item.pop("drafted", None)
    for page in snap_missing_drafted["bff_qualification_pages"]:
        page["data"]["drafted"] = 0
        for item in page["data"]["items"]:
            item.pop("drafted", None)
    rc_md, out_md = _run_cli_snapshot(tmp_path, "r4_f3_missing_drafted", snap_missing_drafted)
    assert rc_md == 1
    assert out_md["passed"] is False
    assert (
        "malformed_qualification_row:owner_qualification:dec-qual-1:missing_or_invalid_drafted_flag"
        in out_md["failures"]
    )
    assert (
        "malformed_qualification_row:bff_qualification:dec-qual-1:missing_or_invalid_drafted_flag"
        in out_md["failures"]
    )

    # 3b: Change only BFF summary qualified from 1 to True -> MUST FAIL (bool != int)
    snap_bool_qual = _positive_snapshot()
    for page in snap_bool_qual["bff_qualification_pages"]:
        page["data"]["qualified"] = True
    rc_bq, out_bq = _run_cli_snapshot(tmp_path, "r4_f3_bool_qualified", snap_bool_qual)
    assert rc_bq == 1
    assert out_bq["passed"] is False
    assert "malformed_source:bff_qualification:page_0_invalid_qualified" in out_bq["failures"]
    assert "owner_bff_mismatch:qualification:qualified" in out_bq["failures"]
    assert (
        "qualification_summary_mismatch:bff_qualification:qualified:reported=True!=recounted=1"
        in out_bq["failures"]
    )

    # 3c: Change only BFF counts_by_first_failing_criterion["persistent_breach"] from 1 to True -> MUST FAIL
    snap_bool_cbf = _positive_snapshot()
    for page in snap_bool_cbf["bff_qualification_pages"]:
        page["data"]["counts_by_first_failing_criterion"] = {
            **page["data"]["counts_by_first_failing_criterion"],
            "persistent_breach": True,
        }
    rc_bc, out_bc = _run_cli_snapshot(tmp_path, "r4_f3_bool_cbf", snap_bool_cbf)
    assert rc_bc == 1
    assert out_bc["passed"] is False
    assert (
        "malformed_source:bff_qualification:page_0_invalid_counts_by_first_failing_criterion:persistent_breach"
        in out_bc["failures"]
    )
    assert "owner_bff_mismatch:qualification:counts_by_first_failing_criterion" in out_bc["failures"]

    # 3d: Row drafted=1 (int instead of bool) on BFF -> MUST FAIL
    snap_int_row_drafted = _positive_snapshot()
    snap_int_row_drafted["bff_qualification_pages"][0]["data"]["items"][0]["drafted"] = 1
    res_ird = verifier.verify_snapshot(snap_int_row_drafted)
    assert res_ird["passed"] is False
    assert (
        "malformed_qualification_row:bff_qualification:dec-qual-1:missing_or_invalid_drafted_flag"
        in res_ird["failures"]
    )


def test_round4_finding4_rejects_status_conflicts_and_surface_snapshot_drift(
    tmp_path: Path,
) -> None:
    # 4a: BFF first decision decision_state="rejected" while status="proposed" -> MUST FAIL
    snap_st_conflict = _positive_snapshot()
    snap_st_conflict["bff_decisions_pages"][0]["items"][0]["decision_state"] = "rejected"
    rc_sc, out_sc = _run_cli_snapshot(tmp_path, "r4_f4_status_conflict", snap_st_conflict)
    assert rc_sc == 1
    assert out_sc["passed"] is False
    assert "conflicting_status:bff_decision:dec-qual-1:status=proposed,decision_state=rejected" in out_sc["failures"]

    # 4b: Only bff_journal.meta.surfaces.evolution_decisions.snapshot_at drifted to 2026-12-13T01:00:00Z -> MUST FAIL
    snap_surf_drift = _positive_snapshot()
    snap_surf_drift["bff_journal"]["meta"]["surfaces"]["evolution_decisions"]["snapshot_at"] = (
        "2026-12-13T01:00:00Z"
    )
    rc_sd, out_sd = _run_cli_snapshot(tmp_path, "r4_f4_surface_snapshot_drift", snap_surf_drift)
    assert rc_sd == 1
    assert out_sd["passed"] is False
    assert any(f.startswith("window_drift:snapshot_skew_exceeded:") for f in out_sd["failures"])

    # 4c: Surface snapshot_at drift on bff_programs_pages[0] -> MUST FAIL
    snap_prog_surf = _positive_snapshot()
    snap_prog_surf["bff_programs_pages"][0]["meta"]["surfaces"]["evolution_programs"]["snapshot_at"] = (
        "2026-12-13T01:00:00Z"
    )
    res_ps = verifier.verify_snapshot(snap_prog_surf)
    assert res_ps["passed"] is False
    assert any(f.startswith("window_drift:snapshot_skew_exceeded:") for f in res_ps["failures"])

    # 4d: Postmortem row with status="draft" and state="published" -> MUST FAIL
    snap_pm_st = _positive_snapshot()
    snap_pm_st["postmortem_drafts_pages"][0]["data"][0]["state"] = "published"
    res_pm_st = verifier.verify_snapshot(snap_pm_st)
    assert res_pm_st["passed"] is False
    assert (
        "conflicting_status:postmortem_drafts:postmortem:pm-draft-1:status=draft,state=published"
        in res_pm_st["failures"]
    )


# ---------------------------------------------------------------------------
# 12. Review-round-5 negative & alignment checks (Findings 1-4)
# ---------------------------------------------------------------------------


def _make_bff_only_request_snapshot(base_snap: Mapping[str, Any]) -> Dict[str, Any]:
    snap = copy.deepcopy(dict(base_snap))
    for owner_key in (
        "owner_decisions",
        "owner_qualification_pages",
        "owner_programs",
        "owner_postmortem_drafts_pages",
    ):
        snap.pop(owner_key, None)
    for idx, page in enumerate(snap["bff_decisions_pages"]):
        page["page_info"].pop("total", None)
        page["_request"] = {
            "page_token": None if idx == 0 else "4",
            "offset": 0 if idx == 0 else 4,
            "page_size": 4,
        }
    for idx, page in enumerate(snap["bff_qualification_pages"]):
        page["_request"] = {"offset": idx * 3, "page_size": 3}
    for idx, page in enumerate(snap["bff_programs_pages"]):
        page["_request"] = {
            "page_token": None if idx == 0 else "1",
            "offset": idx,
            "page_size": 1,
        }
    for idx, page in enumerate(snap["postmortem_drafts_pages"]):
        page["_request"] = {
            "page_token": None if idx == 0 else "2",
            "offset": 0 if idx == 0 else 2,
            "page_size": 2,
        }
    return snap


def test_round5_finding1_rejects_untraceable_program_decision_links_and_never_reports_zero(
    tmp_path: Path,
) -> None:
    base_snap = _positive_snapshot()

    # Baseline BFF-only with _request provenance and no total on bff_decisions_pages passes
    snap_ok = _make_bff_only_request_snapshot(base_snap)
    rc_ok, out_ok = _run_cli_snapshot(tmp_path, "r5_f1_bff_only_ok", snap_ok)
    assert rc_ok == 0, out_ok["failures"]
    assert out_ok["forbidden_program_links"]["zero_forbidden_links_verified"] is True
    assert out_ok["forbidden_program_links"]["untraceable_decision_link_count"] == 0

    # 1a: Mutate dec-approved-8 (referenced by prog-manual-2) metric_name -> severity1_incident_count -> CLI exit 1
    snap_sev = _make_bff_only_request_snapshot(base_snap)
    snap_sev["bff_decisions_pages"][1]["items"][3]["threshold_snapshots"][0]["metric_name"] = (
        "severity1_incident_count"
    )
    rc_sev, out_sev = _run_cli_snapshot(tmp_path, "r5_f1_severity_link", snap_sev)
    assert rc_sev == 1
    assert out_sev["passed"] is False
    assert "forbidden_program_link:severity1_incident_count:1" in out_sev["failures"]

    # 1b: Remove dec-approved-8 from last page of bff_decisions_pages while prog-manual-2 still cites it -> MUST FAIL
    # and never declare zero linked counts!
    snap_missing_dec = _make_bff_only_request_snapshot(base_snap)
    snap_missing_dec["bff_decisions_pages"][1]["items"].pop()
    rc_miss, out_miss = _run_cli_snapshot(tmp_path, "r5_f1_missing_decision", snap_missing_dec)
    assert rc_miss == 1
    assert out_miss["passed"] is False
    assert (
        "untraceable_program_decision_link:bff:prog-manual-2:dec-approved-8"
        in out_miss["failures"]
    )
    assert out_miss["forbidden_program_links"]["untraceable_decision_link_count"] == 1
    assert out_miss["forbidden_program_links"]["zero_forbidden_links_verified"] is False
    assert out_miss["forbidden_program_links"]["unqualified_linked_count"] is None
    assert out_miss["forbidden_program_links"]["incident_followup_linked_count"] is None
    assert out_miss["forbidden_program_links"]["incident_severity_linked_count"] is None

    # 1c: Untraceable qualification.decision_id on owner program also fails closed
    snap_qual_ref = _positive_snapshot()
    snap_qual_ref["owner_programs"][0]["qualification"]["decision_id"] = "dec-missing-999"
    res_qr = verifier.verify_snapshot(snap_qual_ref)
    assert res_qr["passed"] is False
    assert "untraceable_program_decision_link:owner:prog-auto-1:dec-missing-999" in res_qr["failures"]
    assert res_qr["forbidden_program_links"]["zero_forbidden_links_verified"] is False
    assert res_qr["forbidden_program_links"]["incident_severity_linked_count"] is None


def test_round5_finding2_persona_classification_alignment_duplicates_and_http_failures(
    tmp_path: Path,
) -> None:
    # 2a: Exact Codex repro: dec-infra-inc-7 carries persona_id="p", personas=[{persona_id:"p",metadata:{is_test:true}}]
    # True recounted stats: incident_followup=2, infrastructure=1 (because persona test overrides inc-infra-99).
    snap_true = _positive_snapshot()
    snap_true["owner_decisions"][6]["persona_id"] = "p"
    snap_true["bff_decisions_pages"][1]["items"][2]["persona_id"] = "p"
    snap_true["personas"] = {"data": [{"persona_id": "p", "metadata": {"is_test": True}}]}
    snap_true["bff_journal"]["data"]["auto_proposal_counts"]["incident_followup"] = 2
    snap_true["bff_journal"]["data"]["auto_proposal_counts"]["infrastructure"] = 1

    rc_true, out_true = _run_cli_snapshot(tmp_path, "r5_f2_true_2_1", snap_true)
    assert rc_true == 0, out_true["failures"]
    assert out_true["journal_recount"]["recounted"]["incident_followup"] == 2
    assert out_true["journal_recount"]["recounted"]["infrastructure"] == 1

    http_true = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(
            snap_true,
            overrides={"/api/v1/personas": snap_true["personas"]},
        ),
    )
    assert http_true["passed"] is True, http_true["failures"]

    # Wrong 1/2 count must fail in BOTH CLI and simulated HTTP
    snap_wrong = copy.deepcopy(snap_true)
    snap_wrong["bff_journal"]["data"]["auto_proposal_counts"]["incident_followup"] = 1
    snap_wrong["bff_journal"]["data"]["auto_proposal_counts"]["infrastructure"] = 2
    rc_wrong, out_wrong = _run_cli_snapshot(tmp_path, "r5_f2_wrong_1_2", snap_wrong)
    assert rc_wrong == 1
    assert any(f.startswith("journal_recount_mismatch:incident_followup") for f in out_wrong["failures"])
    assert any(f.startswith("journal_recount_mismatch:infrastructure") for f in out_wrong["failures"])

    http_wrong = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(
            snap_wrong,
            overrides={"/api/v1/personas": snap_wrong["personas"]},
        ),
    )
    assert http_wrong["passed"] is False
    assert any(f.startswith("journal_recount_mismatch:incident_followup") for f in http_wrong["failures"])

    # 2b: Metadata priority & dataScope/test_flag alignment with fleet_classification.py:
    # metadata.data_scope="regular" wins over top-level data_scope="test" and metadata.is_test=True -> infra=2, followup=1
    snap_reg_wins = _positive_snapshot()
    snap_reg_wins["owner_decisions"][6]["target_type"] = "persona"
    snap_reg_wins["owner_decisions"][6]["target_id"] = "p"
    snap_reg_wins["bff_decisions_pages"][1]["items"][2]["target_type"] = "persona"
    snap_reg_wins["bff_decisions_pages"][1]["items"][2]["target_id"] = "p"
    snap_reg_wins["owner_qualification_pages"][1]["items"][2]["target_id"] = "p"
    snap_reg_wins["bff_qualification_pages"][1]["data"]["items"][2]["target_id"] = "p"
    snap_reg_wins["personas"] = {
        "data": [
            {
                "persona_id": "p",
                "data_scope": "test",
                "metadata": {"data_scope": "regular", "is_test": True},
            }
        ]
    }
    res_reg = verifier.verify_snapshot(snap_reg_wins)
    assert res_reg["passed"] is True, res_reg["failures"]
    assert res_reg["journal_recount"]["recounted"]["infrastructure"] == 2

    # metadata.dataScope="acceptance" & top-level test flags (test_data="yes" / acceptance_run="1") -> test (2/1)
    for persona_entry in (
        {"persona_id": "p", "metadata": {"dataScope": "acceptance"}},
        {"persona_id": "p", "test_data": "yes"},
        {"persona_id": "p", "metadata": {"acceptance_run": "1"}},
        {"persona_id": "p", "is_acceptance": True},
    ):
        snap_flag = copy.deepcopy(snap_true)
        snap_flag["personas"] = {"data": [persona_entry]}
        res_flag = verifier.verify_snapshot(snap_flag)
        assert res_flag["passed"] is True, (persona_entry, res_flag["failures"])

    # 2c: Conflicting duplicate persona entries (diff in metadata.is_test or dataScope) fail closed
    snap_dup_p = copy.deepcopy(snap_true)
    snap_dup_p["personas"] = {
        "data": [
            {"persona_id": "p", "metadata": {"is_test": False}},
            {"persona_id": "p", "metadata": {"is_test": True}},
        ]
    }
    res_dup_p = verifier.verify_snapshot(snap_dup_p)
    assert res_dup_p["passed"] is False
    assert "conflicting_duplicate_persona:p" in res_dup_p["failures"]

    # 2d: Missing personas source when decision requires persona classification fails closed
    snap_no_personas = copy.deepcopy(snap_true)
    del snap_no_personas["personas"]
    res_no_p = verifier.verify_snapshot(snap_no_personas)
    assert res_no_p["passed"] is False
    assert "unresolved_persona_classification:p" in res_no_p["failures"]

    # 2e: HTTP /api/v1/personas returning data=None, foreign meta.tenant_id, null, or transport error must FAIL
    for bad_resp, expected_prefix in (
        ({"data": None, "meta": {"tenant_id": TENANT}}, "malformed_source:personas:data_not_list"),
        ({"data": None, "meta": {"tenant_id": "other-tenant"}}, "tenant_mismatch:personas.meta.tenant_id:"),
        (
            {"data": [{"persona_id": "p", "metadata": {"is_test": True}}], "meta": {"tenant_id": "other-tenant"}},
            "tenant_mismatch:personas.meta.tenant_id:",
        ),
        (None, "malformed_source:personas:null"),
    ):
        res_bad_http = verifier.verify_http(
            bff_url="http://bff.local",
            evolution_url="http://evolution.local",
            tenant_id=TENANT,
            page_size=4,
            requester=_make_live_http_requester(
                snap_true,
                overrides={"/api/v1/personas": bad_resp},
            ),
        )
        assert res_bad_http["passed"] is False
        assert any(f.startswith(expected_prefix) for f in res_bad_http["failures"]), res_bad_http["failures"]

    def _raise_personas(_kind: str, _path: str) -> Any:
        raise RuntimeError("http_503")

    res_err_http = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(
            snap_true,
            overrides={"/api/v1/personas": _raise_personas},
        ),
    )
    assert res_err_http["passed"] is False
    assert any(f.startswith("http_read_failed:personas:") for f in res_err_http["failures"])


def test_round5_finding3_rejects_explicit_total_and_continuation_conflicts_preserving_valid_no_total(
    tmp_path: Path,
) -> None:
    # 3a: Official owner_programs wrapped as {"items": orig_2} (no total) MUST PASS
    snap_valid_obj = _positive_snapshot()
    snap_valid_obj["owner_programs"] = {"items": copy.deepcopy(snap_valid_obj["owner_programs"])}
    rc_ok, out_ok = _run_cli_snapshot(tmp_path, "r5_f3_owner_items_no_total_ok", snap_valid_obj)
    assert rc_ok == 0, out_ok["failures"]

    # 3b: owner_programs = {"items": orig_2, "total": 3} MUST FAIL
    snap_owner_total = _positive_snapshot()
    snap_owner_total["owner_programs"] = {
        "items": copy.deepcopy(snap_owner_total["owner_programs"]),
        "total": 3,
    }
    rc_ot, out_ot = _run_cli_snapshot(tmp_path, "r5_f3_owner_items_bad_total", snap_owner_total)
    assert rc_ot == 1
    assert out_ot["passed"] is False
    assert "pagination_incomplete:owner_programs:total_mismatch:2!=3" in out_ot["failures"]
    assert "pagination_incomplete:bff_programs:unverifiable_page_positions" in out_ot["failures"]

    # 3c: BFF programs last page has top-level next_page_token="2" and total=3 contradicting page_info.next_page_token=None
    snap_bff_conflict = _positive_snapshot()
    snap_bff_conflict["bff_programs_pages"][1]["next_page_token"] = "2"
    snap_bff_conflict["bff_programs_pages"][1]["total"] = 3
    rc_bc, out_bc = _run_cli_snapshot(tmp_path, "r5_f3_bff_prog_conflict", snap_bff_conflict)
    assert rc_bc == 1
    assert out_bc["passed"] is False
    assert "malformed_source:bff_programs:page_1_inconsistent_next_page_token" in out_bc["failures"]
    assert "pagination_incomplete:bff_programs:next_page_token_unfetched" in out_bc["failures"]
    assert "pagination_incomplete:bff_programs:total_mismatch:2!=3" in out_bc["failures"]

    # 3d: has_more=True on terminal page or meta.total conflict fails closed
    snap_hm = _positive_snapshot()
    snap_hm["bff_programs_pages"][1]["has_more"] = True
    res_hm = verifier.verify_snapshot(snap_hm)
    assert res_hm["passed"] is False
    assert "pagination_incomplete:bff_programs:page_1_has_more_true_on_terminal_page" in res_hm["failures"]


def test_round5_finding4_requires_bff_snapshot_contract_and_checks_per_page_timestamps(
    tmp_path: Path,
) -> None:
    # 4a: Delete all BFF meta.snapshot_at leaving only snapshot.captured_at -> MUST FAIL
    snap_no_bff_ts = _positive_snapshot()
    snap_no_bff_ts["bff_journal"]["meta"].pop("snapshot_at", None)
    for page in snap_no_bff_ts["bff_decisions_pages"]:
        page["meta"].pop("snapshot_at", None)
    for page in snap_no_bff_ts["bff_qualification_pages"]:
        page["meta"].pop("snapshot_at", None)
    for page in snap_no_bff_ts["bff_programs_pages"]:
        page["meta"].pop("snapshot_at", None)
    for page in snap_no_bff_ts["postmortem_drafts_pages"]:
        page["meta"].pop("snapshot_at", None)

    rc_nts, out_nts = _run_cli_snapshot(tmp_path, "r5_f4_no_bff_snapshot_at", snap_no_bff_ts)
    assert rc_nts == 1
    assert out_nts["passed"] is False
    assert "window_drift:missing_snapshot_at:bff_journal" in out_nts["failures"]
    assert "window_drift:missing_snapshot_at:bff_decisions[0]" in out_nts["failures"]
    assert "window_drift:missing_snapshot_at:bff_qualification[0]" in out_nts["failures"]
    assert "window_drift:missing_snapshot_at:bff_programs[0]" in out_nts["failures"]
    assert "window_drift:missing_surface_observation_timestamp" in out_nts["failures"]

    # Companion: deleting meta.snapshot_at ONLY on postmortem_drafts_pages (real router omits it) still passes
    snap_pm_no_ts = _positive_snapshot()
    for page in snap_pm_no_ts["postmortem_drafts_pages"]:
        page["meta"].pop("snapshot_at", None)
    res_pm = verifier.verify_snapshot(snap_pm_no_ts)
    assert res_pm["passed"] is True, res_pm["failures"]

    # 4b: Exact Codex repro: bff_programs_pages[0] snapshot_at=01:59:10Z, prog-auto-1 created_at=01:59:55Z,
    # all other pages stay 02:00:00Z -> MUST FAIL on page 0 contradiction (not masked by global max 02:00:00Z)
    snap_page_drift = _positive_snapshot()
    snap_page_drift["bff_programs_pages"][0]["meta"]["snapshot_at"] = "2026-12-14T01:59:10Z"
    snap_page_drift["owner_programs"][0]["created_at"] = "2026-12-14T01:59:55Z"
    snap_page_drift["bff_programs_pages"][0]["items"][0]["created_at"] = "2026-12-14T01:59:55Z"

    rc_pd, out_pd = _run_cli_snapshot(tmp_path, "r5_f4_page_snapshot_drift", snap_page_drift)
    assert rc_pd == 1
    assert out_pd["passed"] is False
    assert (
        "window_drift:bff_program_created_after_page_snapshot:prog-auto-1:bff_programs[0]"
        in out_pd["failures"]
    )

    # 4c: Per-page decision snapshot contradiction on bff_decisions_pages[0]
    snap_dec_drift = _positive_snapshot()
    snap_dec_drift["bff_decisions_pages"][0]["meta"]["snapshot_at"] = "2026-12-14T01:54:00Z"
    res_dd = verifier.verify_snapshot(snap_dec_drift)
    assert res_dd["passed"] is False
    assert any(
        f.startswith("window_drift:bff_decision_created_after_page_snapshot:")
        and f.endswith(":bff_decisions[0]")
        for f in res_dd["failures"]
    )


# ---------------------------------------------------------------------------
# 13. Review-round-6 regression checks (Findings 1-5)
# ---------------------------------------------------------------------------


def test_round6_finding1_journal_embedded_sources_tenant_mismatch(tmp_path: Path) -> None:
    from services.control_plane.bff.evolution.service import evolution_journal_decision_item

    # 1a: Exact Codex repro: projected decision item with foreign tenant in decision/record -> MUST FAIL
    snap_foreign_dec = _positive_snapshot()
    foreign_item = evolution_journal_decision_item(
        dict(snap_foreign_dec["owner_decisions"][-1], tenant_id="foreign-tenant")
    )
    assert foreign_item is not None
    snap_foreign_dec["bff_journal"]["data"]["items"] = [foreign_item]

    rc_fd, out_fd = _run_cli_snapshot(tmp_path, "r6_f1_foreign_journal_dec", snap_foreign_dec)
    assert rc_fd == 1
    assert out_fd["passed"] is False
    assert any(
        f.startswith("tenant_mismatch:bff_journal_item.decision:") and "foreign-tenant" in f
        for f in out_fd["failures"]
    )
    assert any(
        f.startswith("tenant_mismatch:bff_journal_item.record:") and "foreign-tenant" in f
        for f in out_fd["failures"]
    )

    http_fd = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_foreign_dec),
    )
    assert http_fd["passed"] is False
    assert any(
        f.startswith("tenant_mismatch:bff_journal_item.decision:") for f in http_fd["failures"]
    )

    # 1b: Companion: same-tenant projected journal item passes
    snap_same_dec = _positive_snapshot()
    same_item = evolution_journal_decision_item(dict(snap_same_dec["owner_decisions"][-1]))
    assert same_item is not None
    snap_same_dec["bff_journal"]["data"]["items"] = [same_item]
    snap_same_dec["bff_journal"]["data"]["summary"]["total_items"] = 1
    snap_same_dec["bff_journal"]["data"]["summary"]["returned_items"] = 1
    snap_same_dec["bff_journal"]["data"]["summary"]["decision_count"] = 1
    snap_same_dec["bff_journal"]["page_info"]["total"] = 1
    rc_sd, out_sd = _run_cli_snapshot(tmp_path, "r6_f1_same_journal_dec", snap_same_dec)
    assert rc_sd == 0, out_sd["failures"]

    # 1c: Embedded foreign tenant across postmortem, mutation_review.approval_decision, freeze_order, rollback
    for sub_key, sub_payload in (
        ("postmortem", {"postmortem_id": "pm-draft-1", "tenant_id": "foreign-tenant"}),
        ("freeze_order", {"freeze_order_id": "fo-1", "tenant_id": "foreign-tenant"}),
        ("rollback", {"rollback_id": "rb-1", "tenant_id": "foreign-tenant"}),
        (
            "mutation_review",
            {
                "decision_id": "dec-qual-1",
                "approval_decision": {"approval_decision_id": "app-1", "tenant_id": "foreign-tenant"},
            },
        ),
    ):
        snap_sub = _positive_snapshot()
        snap_sub["bff_journal"]["data"]["items"] = [{"id": f"ji-{sub_key}", sub_key: sub_payload}]
        res_sub = verifier.verify_snapshot(snap_sub)
        assert res_sub["passed"] is False
        assert any(
            f.startswith(f"tenant_mismatch:bff_journal_item.{sub_key}") and "foreign-tenant" in f
            for f in res_sub["failures"]
        ), res_sub["failures"]

    # Non-Mapping item inside bff_journal.data.items fails closed
    snap_bad_item = _positive_snapshot()
    snap_bad_item["bff_journal"]["data"]["items"] = ["not-an-object"]
    res_bad = verifier.verify_snapshot(snap_bad_item)
    assert res_bad["passed"] is False
    assert "malformed_source:bff_journal:item_0_not_object" in res_bad["failures"]


def test_round6_finding2_qualification_pagination_contradictory_signals(tmp_path: Path) -> None:
    # 2a: Exact Codex repros on bff_qualification_pages[-1] (CLI + simulated HTTP)
    bff_cases = [
        (
            "truncated",
            lambda p: p["meta"].__setitem__("truncated", True),
            "pagination_incomplete:bff_qualification:truncated_flag",
        ),
        (
            "has_more",
            lambda p: p["data"].__setitem__("has_more", True),
            "pagination_incomplete:bff_qualification:page_1_has_more_true_on_terminal_page",
        ),
        (
            "next_page_token",
            lambda p: p["data"].__setitem__("next_page_token", "6"),
            "pagination_incomplete:bff_qualification:next_page_token_unfetched",
        ),
        (
            "limit_1",
            lambda p: p["data"].__setitem__("limit", 1),
            "pagination_incomplete:bff_qualification:page_1_exceeds_limit:got=3>limit=1",
        ),
    ]
    for label, mutator, expected_failure in bff_cases:
        snap = _positive_snapshot()
        mutator(snap["bff_qualification_pages"][-1])

        rc, out = _run_cli_snapshot(tmp_path, f"r6_f2_bff_{label}", snap)
        assert rc == 1, label
        assert out["passed"] is False, label
        assert expected_failure in out["failures"], (label, out["failures"])

        http_res = verifier.verify_http(
            bff_url="http://bff.local",
            evolution_url="http://evolution.local",
            postmortems_url="http://postmortems.local",
            tenant_id=TENANT,
            page_size=4,
            requester=_make_live_http_requester(snap),
        )
        assert http_res["passed"] is False, label
        assert expected_failure in http_res["failures"], (label, http_res["failures"])

    # 2b: Same contradictory signals on unwrapped owner_qualification_pages[-1] + envelope/data conflicts
    owner_cases = [
        (
            lambda p: p.__setitem__("truncated", True),
            "pagination_incomplete:owner_qualification:truncated_flag",
        ),
        (
            lambda p: p.__setitem__("hasMore", True),
            "pagination_incomplete:owner_qualification:page_1_has_more_true_on_terminal_page",
        ),
        (
            lambda p: p.__setitem__("nextPageToken", "6"),
            "pagination_incomplete:owner_qualification:next_page_token_unfetched",
        ),
        (
            lambda p: p.__setitem__("limit", 1),
            "pagination_incomplete:owner_qualification:page_1_exceeds_limit:got=3>limit=1",
        ),
    ]
    for mutator, expected_failure in owner_cases:
        snap = _positive_snapshot()
        mutator(snap["owner_qualification_pages"][-1])
        res = verifier.verify_snapshot(snap)
        assert res["passed"] is False
        assert expected_failure in res["failures"]

    # Envelope-vs-data conflicts and next_offset contradiction on BFF qualification
    for mutator, expected_failure in (
        (
            lambda p: p.__setitem__("total", 99),
            "malformed_source:bff_qualification:page_1_inconsistent_total",
        ),
        (
            lambda p: p.__setitem__("offset", 99),
            "malformed_source:bff_qualification:page_1_inconsistent_offset",
        ),
        (
            lambda p: p.__setitem__("limit", 1),
            "malformed_source:bff_qualification:page_1_inconsistent_limit",
        ),
        (
            lambda p: p["data"].__setitem__("next_offset", 6),
            "pagination_incomplete:bff_qualification:page_1_next_offset_unfetched",
        ),
    ):
        snap = _positive_snapshot()
        mutator(snap["bff_qualification_pages"][-1])
        res = verifier.verify_snapshot(snap)
        assert res["passed"] is False
        assert expected_failure in res["failures"], res["failures"]


def test_round6_finding3_program_qualification_metric_and_drafted_link_consistency(
    tmp_path: Path,
) -> None:
    # 3a: Both owner & BFF prog-auto-1 qualification.metric_name set to forbidden incident metric -> MUST FAIL
    for metric_name, expected_failure, linked_field in (
        (
            "severity1_incident_count",
            "forbidden_program_link:severity1_incident_count:1",
            "incident_severity_linked_count",
        ),
        (
            "incident_followup_required",
            "forbidden_program_link:incident_followup_required:1",
            "incident_followup_linked_count",
        ),
    ):
        snap_forb = _positive_snapshot()
        snap_forb["owner_programs"][0]["qualification"]["metric_name"] = metric_name
        snap_forb["bff_programs_pages"][0]["items"][0]["qualification"]["metric_name"] = metric_name

        rc_f, out_f = _run_cli_snapshot(tmp_path, f"r6_f3_{metric_name}", snap_forb)
        assert rc_f == 1
        assert out_f["passed"] is False
        assert expected_failure in out_f["failures"]
        assert out_f["forbidden_program_links"]["zero_forbidden_links_verified"] is False
        assert out_f["forbidden_program_links"][linked_field] == 1

        http_f = verifier.verify_http(
            bff_url="http://bff.local",
            evolution_url="http://evolution.local",
            postmortems_url="http://postmortems.local",
            tenant_id=TENANT,
            page_size=4,
            requester=_make_live_http_requester(snap_forb),
        )
        assert http_f["passed"] is False
        assert expected_failure in http_f["failures"]
        assert http_f["forbidden_program_links"]["zero_forbidden_links_verified"] is False
        assert http_f["forbidden_program_links"][linked_field] == 1

    # 3b: Only BFF prog-auto-1 qualification.metric_name differs (forbidden and non-forbidden) -> MUST FAIL
    for bff_metric, check_forb in (
        ("severity1_incident_count", "forbidden_program_link:severity1_incident_count:1"),
        ("rolling_sharpe_ratio", "program_qualification_mismatch:bff:prog-auto-1:dec-qual-1:metric_name_mismatch"),
    ):
        snap_bff = _positive_snapshot()
        snap_bff["bff_programs_pages"][0]["items"][0]["qualification"]["metric_name"] = bff_metric
        res_bff = verifier.verify_snapshot(snap_bff)
        assert res_bff["passed"] is False
        assert "owner_bff_mismatch:programs:field_differs:prog-auto-1" in res_bff["failures"]
        assert check_forb in res_bff["failures"]
        assert res_bff["forbidden_program_links"]["zero_forbidden_links_verified"] is False

    # 3c: Exact Codex repro: both owner & BFF prog-auto-1 point to dec-approved-8 while qual report says dec-qual-1 drafted to prog-auto-1
    snap_repoint = _positive_snapshot()
    for prog in (snap_repoint["owner_programs"][0], snap_repoint["bff_programs_pages"][0]["items"][0]):
        prog["source_decision_ids"] = ["dec-approved-8"]
        prog["qualification"]["decision_id"] = "dec-approved-8"

    rc_rp, out_rp = _run_cli_snapshot(tmp_path, "r6_f3_repoint_dec", snap_repoint)
    assert rc_rp == 1
    assert out_rp["passed"] is False
    assert (
        "program_link_mismatch:owner:dec-qual-1:prog-auto-1:program_does_not_reference_decision"
        in out_rp["failures"]
    )
    assert (
        "program_link_mismatch:bff:dec-qual-1:prog-auto-1:qualification_decision_mismatch:dec-approved-8"
        in out_rp["failures"]
    )
    assert out_rp["forbidden_program_links"]["zero_forbidden_links_verified"] is False
    assert out_rp["forbidden_program_links"]["unqualified_linked_count"] is None
    assert out_rp["forbidden_program_links"]["incident_followup_linked_count"] is None
    assert out_rp["forbidden_program_links"]["incident_severity_linked_count"] is None

    http_rp = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_repoint),
    )
    assert http_rp["passed"] is False
    assert http_rp["forbidden_program_links"]["zero_forbidden_links_verified"] is False
    assert http_rp["forbidden_program_links"]["unqualified_linked_count"] is None


def test_round6_finding4_unverifiable_program_links_never_report_verified_zero(
    tmp_path: Path,
) -> None:
    # 4a: Remove both owner_programs and bff_programs_pages -> zero_forbidden_links_verified=False & None counts
    snap_no_progs = _positive_snapshot()
    del snap_no_progs["owner_programs"]
    del snap_no_progs["bff_programs_pages"]
    rc_np, out_np = _run_cli_snapshot(tmp_path, "r6_f4_no_programs", snap_no_progs)
    assert rc_np == 1
    assert out_np["passed"] is False
    assert "missing_source:bff_programs" in out_np["failures"]
    assert "missing_source:programs" in out_np["failures"]
    assert out_np["forbidden_program_links"]["zero_forbidden_links_verified"] is False
    assert out_np["forbidden_program_links"]["unqualified_linked_count"] is None
    assert out_np["forbidden_program_links"]["incident_followup_linked_count"] is None
    assert out_np["forbidden_program_links"]["incident_severity_linked_count"] is None

    # 4b: Keep owner_programs intact, set bff_programs_pages[-1].page_info.next_page_token="2" -> MUST NOT verify zero
    snap_unfetched_progs = _positive_snapshot()
    snap_unfetched_progs["bff_programs_pages"][-1]["page_info"]["next_page_token"] = "2"
    rc_up, out_up = _run_cli_snapshot(tmp_path, "r6_f4_unfetched_bff_progs", snap_unfetched_progs)
    assert rc_up == 1
    assert out_up["passed"] is False
    assert "pagination_incomplete:bff_programs:next_page_token_unfetched" in out_up["failures"]
    assert out_up["forbidden_program_links"]["zero_forbidden_links_verified"] is False
    assert out_up["forbidden_program_links"]["unqualified_linked_count"] is None
    assert out_up["forbidden_program_links"]["incident_followup_linked_count"] is None
    assert out_up["forbidden_program_links"]["incident_severity_linked_count"] is None

    http_up = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_unfetched_progs),
    )
    assert http_up["passed"] is False
    assert http_up["forbidden_program_links"]["zero_forbidden_links_verified"] is False
    assert http_up["forbidden_program_links"]["unqualified_linked_count"] is None

    # 4c: Incomplete decisions or qualification pages also render links unverifiable
    snap_bad_dec = _positive_snapshot()
    snap_bad_dec["bff_decisions_pages"][-1]["page_info"]["next_page_token"] = "8"
    res_bd = verifier.verify_snapshot(snap_bad_dec)
    assert res_bd["passed"] is False
    assert res_bd["forbidden_program_links"]["zero_forbidden_links_verified"] is False
    assert res_bd["forbidden_program_links"]["unqualified_linked_count"] is None

    snap_bad_qual = _positive_snapshot()
    snap_bad_qual["bff_qualification_pages"][-1]["meta"]["truncated"] = True
    res_bq = verifier.verify_snapshot(snap_bad_qual)
    assert res_bq["passed"] is False
    assert res_bq["forbidden_program_links"]["zero_forbidden_links_verified"] is False
    assert res_bq["forbidden_program_links"]["unqualified_linked_count"] is None


def test_round6_finding5_criteria_with_null_entry_returns_structured_failure(
    tmp_path: Path,
) -> None:
    snap_null_crit = _positive_snapshot()
    snap_null_crit["owner_qualification_pages"][0]["items"][0]["criteria"].append(None)
    snap_null_crit["bff_qualification_pages"][0]["data"]["items"][0]["criteria"].append(None)

    rc_nc, out_nc = _run_cli_snapshot(tmp_path, "r6_f5_criteria_null", snap_null_crit)
    assert rc_nc == 1
    assert out_nc["passed"] is False
    assert "malformed_qualification_row:dec-qual-1:invalid_criteria_list" in out_nc["failures"]
    assert out_nc["forbidden_program_links"]["zero_forbidden_links_verified"] is False
    assert out_nc["forbidden_program_links"]["unqualified_linked_count"] is None
    assert out_nc["forbidden_program_links"]["incident_followup_linked_count"] is None
    assert out_nc["forbidden_program_links"]["incident_severity_linked_count"] is None

    http_nc = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_null_crit),
    )
    assert http_nc["passed"] is False
    assert "malformed_qualification_row:dec-qual-1:invalid_criteria_list" in http_nc["failures"]
    assert http_nc["forbidden_program_links"]["zero_forbidden_links_verified"] is False


# ---------------------------------------------------------------------------
# 14. Review-round-7 regression checks (Findings 1-5)
# ---------------------------------------------------------------------------


def _assert_links_unverifiable(report: Mapping[str, Any]) -> None:
    links = report["forbidden_program_links"]
    assert links["zero_forbidden_links_verified"] is False
    assert links["unqualified_linked_count"] is None
    assert links["incident_followup_linked_count"] is None
    assert links["incident_severity_linked_count"] is None


def test_round7_finding1_rejects_duplicate_program_id_across_pages_and_preserves_decision_dedup(
    tmp_path: Path,
) -> None:
    snap_base = _make_bff_only_request_snapshot(_positive_snapshot())
    pages4 = _build_4page_programs_via_router_slice()
    assert len(pages4) == 4
    for idx, page in enumerate(pages4):
        page["_request"] = {
            "offset": idx,
            "page_size": 1,
            "page_token": None if idx == 0 else str(idx),
        }

    # Baseline 4 pages catches prog-bad-2 forbidden link
    snap_4page_orig = copy.deepcopy(snap_base)
    snap_4page_orig["bff_programs_pages"] = copy.deepcopy(pages4)
    rc_orig, out_orig = _run_cli_snapshot(tmp_path, "r7_f1_4page_orig", snap_4page_orig)
    assert rc_orig == 1
    assert "forbidden_program_link:incident_followup_required:1" in out_orig["failures"]

    # Exact Codex repro: replace pages[1].items with pages[2].items (hiding prog-bad-2 via duplicate prog-manual-3)
    pages_dup = copy.deepcopy(pages4)
    pages_dup[1]["items"] = copy.deepcopy(pages_dup[2]["items"])
    snap_dup = copy.deepcopy(snap_base)
    snap_dup["bff_programs_pages"] = pages_dup

    rc_dup, out_dup = _run_cli_snapshot(tmp_path, "r7_f1_bff_dup_prog", snap_dup)
    assert rc_dup == 1
    assert out_dup["passed"] is False
    assert "duplicate_program:bff:prog-manual-3" in out_dup["failures"]
    _assert_links_unverifiable(out_dup)

    live_dt = datetime.now(timezone.utc).replace(microsecond=0)
    live_now = live_dt.isoformat().replace("+00:00", "Z")
    live_eval = (live_dt - timedelta(seconds=60)).isoformat().replace("+00:00", "Z")
    http_snap = copy.deepcopy(snap_dup)
    http_snap["captured_at"] = live_now
    http_snap["bff_journal"]["meta"]["snapshot_at"] = live_now
    for p in http_snap["bff_decisions_pages"]:
        p["meta"]["snapshot_at"] = live_now
    for p in http_snap["bff_qualification_pages"]:
        p["meta"]["snapshot_at"] = live_now
        p["data"]["evaluated_at"] = live_eval
    for prog in http_snap.get("owner_programs") or []:
        if isinstance(prog.get("qualification"), dict) and prog["qualification"].get("evaluated_at") == EVAL_AT_STR:
            prog["qualification"]["evaluated_at"] = live_eval
            if prog.get("created_at") == EVAL_AT_STR:
                prog["created_at"] = live_eval
    for p in http_snap["bff_programs_pages"]:
        p["meta"]["snapshot_at"] = live_now
        for prog in p.get("items") or []:
            if isinstance(prog.get("qualification"), dict) and prog["qualification"].get("evaluated_at") == EVAL_AT_STR:
                prog["qualification"]["evaluated_at"] = live_eval
                if prog.get("created_at") == EVAL_AT_STR:
                    prog["created_at"] = live_eval
    for p in http_snap["postmortem_drafts_pages"]:
        p["meta"]["snapshot_at"] = live_now

    def _bff_4page_requester(kind: str, path: str) -> Any:
        assert kind == "bff"
        parsed = urlparse(path)
        qs = parse_qs(parsed.query)
        if parsed.path == "/bff/management/evolution-journal":
            return http_snap["bff_journal"]
        if parsed.path == "/api/v1/evolution-decisions":
            idx = 1 if qs.get("page_token") == ["4"] else 0
            return http_snap["bff_decisions_pages"][idx]
        if parsed.path == "/bff/management/evolution-qualification":
            offset = int(qs.get("offset", ["0"])[0])
            idx = 1 if offset >= 3 else 0
            return http_snap["bff_qualification_pages"][idx]
        if parsed.path == "/bff/evolution-programs":
            tok = qs.get("page_token", [None])[0]
            idx = int(tok) if tok is not None else 0
            return http_snap["bff_programs_pages"][idx]
        if parsed.path == "/api/v1/postmortems":
            idx = 1 if qs.get("page_token") == ["2"] else 0
            return http_snap["postmortem_drafts_pages"][idx]
        if parsed.path == "/api/v1/personas":
            return {"data": []}
        if parsed.path == "/api/v1/incidents/inc-infra-99":
            return {"data": http_snap["incidents"]["inc-infra-99"]}
        raise AssertionError(f"unexpected request: {kind} {path}")

    http_dup = verifier.verify_http(
        bff_url="http://bff.local",
        tenant_id=TENANT,
        page_size=1,
        requester=_bff_4page_requester,
    )
    assert http_dup["passed"] is False
    assert "duplicate_program:bff:prog-manual-3" in http_dup["failures"]
    _assert_links_unverifiable(http_dup)

    # Duplicate program_id in owner_programs also fails closed
    snap_owner_dup = _positive_snapshot()
    snap_owner_dup["owner_programs"].append(copy.deepcopy(snap_owner_dup["owner_programs"][0]))
    res_owner_dup = verifier.verify_snapshot(snap_owner_dup)
    assert res_owner_dup["passed"] is False
    assert "duplicate_program:owner:prog-auto-1" in res_owner_dup["failures"]
    _assert_links_unverifiable(res_owner_dup)

    # Legal decision deduplication remains preserved on both owner and BFF-only paths
    snap_dec_dup = _make_bff_only_request_snapshot(_positive_snapshot())
    snap_dec_dup["bff_decisions_pages"][1]["page_info"]["next_page_token"] = "8"
    snap_dec_dup["bff_decisions_pages"].append(
        {
            "items": [copy.deepcopy(snap_dec_dup["bff_decisions_pages"][0]["items"][0])],
            "page_info": {"next_page_token": None},
            "meta": {"snapshot_at": NOW_STR},
            "_request": {"page_token": "8", "offset": 8, "page_size": 4},
        }
    )
    rc_dec_dup, out_dec_dup = _run_cli_snapshot(tmp_path, "r7_f1_legal_dec_dup", snap_dec_dup)
    assert rc_dec_dup == 0, out_dec_dup["failures"]
    assert out_dec_dup["decisions"]["duplicates_removed"] == 1
    assert out_dec_dup["decisions"]["unique_count"] == 8
    assert out_dec_dup["forbidden_program_links"]["zero_forbidden_links_verified"] is True


def test_round7_finding2_unified_linkage_tenant_and_window_checks_invalidate_zero_links(
    tmp_path: Path,
) -> None:
    # 2a: bff_programs_pages[1].meta.surfaces.evolution_programs.tenant_id = "other-tenant"
    snap_surf = _positive_snapshot()
    snap_surf["bff_programs_pages"][1]["meta"]["surfaces"]["evolution_programs"]["tenant_id"] = "other-tenant"
    rc_s, out_s = _run_cli_snapshot(tmp_path, "r7_f2_prog_surface_tenant", snap_surf)
    assert rc_s == 1
    assert out_s["passed"] is False
    assert any("other-tenant" in f for f in out_s["failures"]), out_s["failures"]
    _assert_links_unverifiable(out_s)

    http_s = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_surf),
    )
    assert http_s["passed"] is False
    assert any("other-tenant" in f for f in http_s["failures"]), http_s["failures"]
    _assert_links_unverifiable(http_s)

    # 2b: bff_programs_pages[0].items[0].qualification.tenant_id = "other-tenant"
    snap_pq = _positive_snapshot()
    snap_pq["bff_programs_pages"][0]["items"][0]["qualification"]["tenant_id"] = "other-tenant"
    rc_pq, out_pq = _run_cli_snapshot(tmp_path, "r7_f2_prog_qual_tenant", snap_pq)
    assert rc_pq == 1
    assert out_pq["passed"] is False
    assert (
        f"tenant_mismatch:bff_program.qualification:prog-auto-1:other-tenant!={TENANT}"
        in out_pq["failures"]
    )
    _assert_links_unverifiable(out_pq)

    http_pq = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_pq),
    )
    assert http_pq["passed"] is False
    assert (
        f"tenant_mismatch:bff_program.qualification:prog-auto-1:other-tenant!={TENANT}"
        in http_pq["failures"]
    )
    _assert_links_unverifiable(http_pq)

    # 2c: bff_programs_pages[1].meta.tenant_id = "other-tenant" -> zero_forbidden_links_verified=False & None counts
    snap_meta_t = _positive_snapshot()
    snap_meta_t["bff_programs_pages"][1]["meta"]["tenant_id"] = "other-tenant"
    rc_mt, out_mt = _run_cli_snapshot(tmp_path, "r7_f2_prog_meta_tenant", snap_meta_t)
    assert rc_mt == 1
    assert out_mt["passed"] is False
    assert f"tenant_mismatch:bff_programs[1].meta.tenant_id:other-tenant!={TENANT}" in out_mt["failures"]
    _assert_links_unverifiable(out_mt)

    http_mt = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_meta_t),
    )
    assert http_mt["passed"] is False
    _assert_links_unverifiable(http_mt)

    # 2d: bff_programs_pages[1].meta.snapshot_at = "2026-12-14T12:00:00Z" -> zero_forbidden_links_verified=False & None counts
    snap_skew = _positive_snapshot()
    snap_skew["bff_programs_pages"][1]["meta"]["snapshot_at"] = "2026-12-14T12:00:00Z"
    rc_sk, out_sk = _run_cli_snapshot(tmp_path, "r7_f2_prog_meta_skew", snap_skew)
    assert rc_sk == 1
    assert out_sk["passed"] is False
    assert any(f.startswith("window_drift:snapshot_skew_exceeded:") for f in out_sk["failures"])
    _assert_links_unverifiable(out_sk)

    base_requester = _make_live_http_requester(_positive_snapshot())

    def _drifted_prog_requester(kind: str, path: str) -> Any:
        res = copy.deepcopy(base_requester(kind, path))
        parsed = urlparse(path)
        qs = parse_qs(parsed.query)
        if kind == "bff" and parsed.path == "/bff/evolution-programs" and qs.get("page_token") == ["1"]:
            res["meta"]["snapshot_at"] = (
                (datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=10))
                .isoformat()
                .replace("+00:00", "Z")
            )
        return res

    http_sk = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_drifted_prog_requester,
    )
    assert http_sk["passed"] is False
    assert any(f.startswith("window_drift:snapshot_skew_exceeded:") for f in http_sk["failures"])
    _assert_links_unverifiable(http_sk)


def test_round7_finding3_requires_auto_qualified_provenance_and_known_decision_status(
    tmp_path: Path,
) -> None:
    # 3a: prog-manual-2 changed to origin=auto_qualified with source_decision_ids=[] and no qualification
    snap_auto = _positive_snapshot()
    for prog in (snap_auto["owner_programs"][1], snap_auto["bff_programs_pages"][1]["items"][0]):
        prog["origin"] = "auto_qualified"
        prog["source_decision_ids"] = []
        prog.pop("qualification", None)

    rc_a, out_a = _run_cli_snapshot(tmp_path, "r7_f3_untraceable_auto_prog", snap_auto)
    assert rc_a == 1
    assert out_a["passed"] is False
    assert (
        "untraceable_auto_qualified_program:owner:prog-manual-2:missing_source_decision_ids"
        in out_a["failures"]
    )
    assert "untraceable_auto_qualified_program:owner:prog-manual-2:missing_qualification" in out_a["failures"]
    _assert_links_unverifiable(out_a)

    http_a = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_auto),
    )
    assert http_a["passed"] is False
    assert (
        "untraceable_auto_qualified_program:bff:prog-manual-2:missing_source_decision_ids"
        in http_a["failures"]
    )
    _assert_links_unverifiable(http_a)

    # Companion: legal origin=manual with empty source_decision_ids and no qualification still passes
    snap_manual = _positive_snapshot()
    for prog in (snap_manual["owner_programs"][1], snap_manual["bff_programs_pages"][1]["items"][0]):
        prog["origin"] = "manual"
        prog["source_decision_ids"] = []
        prog.pop("qualification", None)
    rc_m, out_m = _run_cli_snapshot(tmp_path, "r7_f3_legal_manual_empty", snap_manual)
    assert rc_m == 0, out_m["failures"]
    assert out_m["forbidden_program_links"]["zero_forbidden_links_verified"] is True

    # 3b: dec-approved-8 with both status and decision_state removed fails closed
    snap_nost = _positive_snapshot()
    for dec in (snap_nost["owner_decisions"][-1], snap_nost["bff_decisions_pages"][1]["items"][-1]):
        dec.pop("status", None)
        dec.pop("decision_state", None)

    rc_ns, out_ns = _run_cli_snapshot(tmp_path, "r7_f3_missing_dec_status", snap_nost)
    assert rc_ns == 1
    assert out_ns["passed"] is False
    assert "malformed_status:owner_decision:dec-approved-8:missing_status" in out_ns["failures"]
    assert "malformed_status:bff_decision:dec-approved-8:missing_status" in out_ns["failures"]
    _assert_links_unverifiable(out_ns)

    http_ns = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_nost),
    )
    assert http_ns["passed"] is False
    assert "malformed_status:owner_decision:dec-approved-8:missing_status" in http_ns["failures"]
    _assert_links_unverifiable(http_ns)

    # Companion: explicit "unknown" status also fails closed
    snap_unk = _positive_snapshot()
    for dec in (snap_unk["owner_decisions"][-1], snap_unk["bff_decisions_pages"][1]["items"][-1]):
        dec["status"] = "unknown"
        dec["decision_state"] = "unknown"
    res_unk = verifier.verify_snapshot(snap_unk)
    assert res_unk["passed"] is False
    assert "malformed_status:owner_decision:dec-approved-8:unknown_status" in res_unk["failures"]
    _assert_links_unverifiable(res_unk)


def test_round7_finding4_unhashable_criterion_result_returns_structured_failure(
    tmp_path: Path,
) -> None:
    snap_list_res = _positive_snapshot()
    snap_list_res["owner_qualification_pages"][0]["items"][0]["criteria"][0]["result"] = []
    snap_list_res["bff_qualification_pages"][0]["data"]["items"][0]["criteria"][0]["result"] = []

    snap_file = tmp_path / "r7_f4_unhashable_result.json"
    snap_file.write_text(json.dumps(snap_list_res), encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable,
            str(Path(verifier.__file__).resolve()),
            "--snapshot",
            str(snap_file),
            "--tenant-id",
            TENANT,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert "TypeError" not in proc.stderr
    assert proc.stdout.strip() != ""
    out_lr = json.loads(proc.stdout)
    assert out_lr["passed"] is False
    assert "malformed_qualification_row:dec-qual-1:invalid_criterion_result" in out_lr["failures"]
    _assert_links_unverifiable(out_lr)

    http_lr = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_list_res),
    )
    assert http_lr["passed"] is False
    assert "malformed_qualification_row:dec-qual-1:invalid_criterion_result" in http_lr["failures"]
    _assert_links_unverifiable(http_lr)


def test_round7_finding5_never_echoes_extra_or_sensitive_fields_from_counts(
    tmp_path: Path,
) -> None:
    # 5a: Extra authorization marker in auto_proposal_counts is stripped from CLI stdout and HTTP report
    snap_extra = _positive_snapshot()
    snap_extra["bff_journal"]["data"]["auto_proposal_counts"]["authorization"] = "SYNTHETIC_MARKER"

    snap_file = tmp_path / "r7_f5_extra_auth_marker.json"
    snap_file.write_text(json.dumps(snap_extra), encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable,
            str(Path(verifier.__file__).resolve()),
            "--snapshot",
            str(snap_file),
            "--tenant-id",
            TENANT,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "SYNTHETIC_MARKER" not in proc.stdout
    assert "SYNTHETIC_MARKER" not in proc.stderr
    assert "authorization" not in proc.stdout
    out_extra = json.loads(proc.stdout)
    assert out_extra["passed"] is True
    assert set(out_extra["journal_recount"]["bff_reported"].keys()) == set(verifier.AUTO_PROPOSAL_COUNT_KEYS)

    http_extra = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_extra),
    )
    assert http_extra["passed"] is True
    http_json = json.dumps(http_extra)
    assert "SYNTHETIC_MARKER" not in http_json
    assert "authorization" not in http_json

    # 5b: Sensitive marker inside count values or unknown criteria keys never echoes in failure strings or summary
    snap_bad_val = _positive_snapshot()
    snap_bad_val["bff_journal"]["data"]["auto_proposal_counts"]["threshold"] = "SYNTHETIC_MARKER"
    for qpage in snap_bad_val["owner_qualification_pages"]:
        qpage["counts_by_first_failing_criterion"]["authorization"] = "SYNTHETIC_MARKER"
    for qpage in snap_bad_val["bff_qualification_pages"]:
        qpage["data"]["counts_by_first_failing_criterion"]["authorization"] = "SYNTHETIC_MARKER"

    snap_bad_file = tmp_path / "r7_f5_bad_count_marker.json"
    snap_bad_file.write_text(json.dumps(snap_bad_val), encoding="utf-8")
    proc_bad = subprocess.run(
        [
            sys.executable,
            str(Path(verifier.__file__).resolve()),
            "--snapshot",
            str(snap_bad_file),
            "--tenant-id",
            TENANT,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_bad.returncode == 1
    assert "SYNTHETIC_MARKER" not in proc_bad.stdout
    assert "SYNTHETIC_MARKER" not in proc_bad.stderr
    out_bad = json.loads(proc_bad.stdout)
    assert out_bad["passed"] is False

    http_bad = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_bad_val),
    )
    assert http_bad["passed"] is False
    assert "SYNTHETIC_MARKER" not in json.dumps(http_bad)


# ---------------------------------------------------------------------------
# 15. Review-round-8 regression checks (Findings 1-5)
# ---------------------------------------------------------------------------


def test_round8_finding1_failure_reason_never_echoes_arbitrary_content(tmp_path: Path) -> None:
    # 1a: Synthetic Bearer token string in failure_reason -> fixed code, zero token echo in CLI & HTTP
    snap_str = _positive_snapshot()
    snap_str["bff_qualification_pages"][0]["data"]["failure_reason"] = "Bearer SYNTHETIC_MARKER_R8"

    snap_str_file = tmp_path / "r8_f1_str.json"
    snap_str_file.write_text(json.dumps(snap_str), encoding="utf-8")
    proc_str = subprocess.run(
        [
            sys.executable,
            str(Path(verifier.__file__).resolve()),
            "--snapshot",
            str(snap_str_file),
            "--tenant-id",
            TENANT,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_str.returncode == 1
    assert "SYNTHETIC_MARKER_R8" not in proc_str.stdout
    assert "SYNTHETIC_MARKER_R8" not in proc_str.stderr
    assert "Bearer" not in proc_str.stdout
    out_str = json.loads(proc_str.stdout)
    assert out_str["passed"] is False
    assert "qualification_report_failed:bff_qualification:failure_reason_present" in out_str["failures"]
    _assert_links_unverifiable(out_str)

    http_str = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_str),
    )
    assert http_str["passed"] is False
    assert "qualification_report_failed:bff_qualification:failure_reason_present" in http_str["failures"]
    assert "SYNTHETIC_MARKER_R8" not in json.dumps(http_str)
    assert "Bearer" not in json.dumps(http_str)
    _assert_links_unverifiable(http_str)

    # 1b: Object {"authorization": ...} in failure_reason -> fixed malformed_failure_reason code, zero echo
    snap_obj = _positive_snapshot()
    snap_obj["bff_qualification_pages"][0]["data"]["failure_reason"] = {
        "authorization": "Bearer SYNTHETIC_MARKER_R8"
    }

    snap_obj_file = tmp_path / "r8_f1_obj.json"
    snap_obj_file.write_text(json.dumps(snap_obj), encoding="utf-8")
    proc_obj = subprocess.run(
        [
            sys.executable,
            str(Path(verifier.__file__).resolve()),
            "--snapshot",
            str(snap_obj_file),
            "--tenant-id",
            TENANT,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_obj.returncode == 1
    assert "SYNTHETIC_MARKER_R8" not in proc_obj.stdout
    assert "SYNTHETIC_MARKER_R8" not in proc_obj.stderr
    assert "authorization" not in proc_obj.stdout
    out_obj = json.loads(proc_obj.stdout)
    assert out_obj["passed"] is False
    assert "qualification_report_failed:bff_qualification:malformed_failure_reason" in out_obj["failures"]
    _assert_links_unverifiable(out_obj)

    http_obj = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_obj),
    )
    assert http_obj["passed"] is False
    assert "qualification_report_failed:bff_qualification:malformed_failure_reason" in http_obj["failures"]
    assert "SYNTHETIC_MARKER_R8" not in json.dumps(http_obj)
    assert "authorization" not in json.dumps(http_obj)
    _assert_links_unverifiable(http_obj)


def test_round8_finding2_unified_decision_status_rejects_blank_and_invalid_states(
    tmp_path: Path,
) -> None:
    # 2a: dec-approved-8 has status="  " and decision_state="proposed" (both owner+BFF and BFF-only)
    snap_blank = _positive_snapshot()
    for dec in (snap_blank["owner_decisions"][-1], snap_blank["bff_decisions_pages"][1]["items"][-1]):
        dec["status"] = "  "
        dec["decision_state"] = "proposed"

    rc_b, out_b = _run_cli_snapshot(tmp_path, "r8_f2_blank_status", snap_blank)
    assert rc_b == 1
    assert out_b["passed"] is False
    assert out_b["decisions"]["proposed_count"] == 8
    assert "malformed_status:owner_decision:dec-approved-8.status:blank_status" in out_b["failures"]
    assert "malformed_status:bff_decision:dec-approved-8.status:blank_status" in out_b["failures"]
    assert "window_drift:proposed_decision_missing_from_qualification_report:dec-approved-8" in out_b["failures"]
    _assert_links_unverifiable(out_b)

    http_b = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_blank),
    )
    assert http_b["passed"] is False
    assert http_b["decisions"]["proposed_count"] == 8
    assert "malformed_status:owner_decision:dec-approved-8.status:blank_status" in http_b["failures"]
    _assert_links_unverifiable(http_b)

    snap_blank_bff = _make_bff_only_request_snapshot(snap_blank)
    rc_bb, out_bb = _run_cli_snapshot(tmp_path, "r8_f2_blank_status_bff_only", snap_blank_bff)
    assert rc_bb == 1
    assert out_bb["passed"] is False
    assert out_bb["decisions"]["proposed_count"] == 8
    assert "malformed_status:bff_decision:dec-approved-8.status:blank_status" in out_bb["failures"]
    _assert_links_unverifiable(out_bb)

    # 2b: dec-approved-8 with only decision_state="proposd" (status removed) -> rejected by EvolutionDecisionState
    snap_typo = _positive_snapshot()
    for dec in (snap_typo["owner_decisions"][-1], snap_typo["bff_decisions_pages"][1]["items"][-1]):
        dec.pop("status", None)
        dec["decision_state"] = "proposd"

    rc_t, out_t = _run_cli_snapshot(tmp_path, "r8_f2_typo_state", snap_typo)
    assert rc_t == 1
    assert out_t["passed"] is False
    assert "malformed_status:owner_decision:dec-approved-8:invalid_status" in out_t["failures"]
    assert "malformed_status:bff_decision:dec-approved-8:invalid_status" in out_t["failures"]
    assert "proposd" not in json.dumps(out_t)
    _assert_links_unverifiable(out_t)

    http_t = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_typo),
    )
    assert http_t["passed"] is False
    assert "malformed_status:owner_decision:dec-approved-8:invalid_status" in http_t["failures"]
    _assert_links_unverifiable(http_t)

    snap_typo_bff = _make_bff_only_request_snapshot(snap_typo)
    rc_tb, out_tb = _run_cli_snapshot(tmp_path, "r8_f2_typo_state_bff_only", snap_typo_bff)
    assert rc_tb == 1
    assert out_tb["passed"] is False
    assert "malformed_status:bff_decision:dec-approved-8:invalid_status" in out_tb["failures"]
    _assert_links_unverifiable(out_tb)


def test_round8_finding3_row_level_observation_timestamps_detected_while_preserving_legal_rows(
    tmp_path: Path,
) -> None:
    def _mutate_prog_row(s: Dict[str, Any]) -> None:
        s["bff_programs_pages"][1]["items"][0]["meta"] = {"snapshot_at": "2025-12-01T01:00:00Z"}

    def _mutate_dec_row(s: Dict[str, Any]) -> None:
        s["bff_decisions_pages"][1]["items"][0]["meta"] = {"snapshot_at": "2025-12-01T01:00:00Z"}

    def _mutate_qual_row(s: Dict[str, Any]) -> None:
        s["owner_qualification_pages"][0]["items"][0]["meta"] = {"snapshot_at": "2025-12-01T01:00:00Z"}
        s["bff_qualification_pages"][0]["data"]["items"][0]["meta"] = {
            "snapshot_at": "2025-12-01T01:00:00Z"
        }

    for label, mutator in (
        ("prog_row_meta", _mutate_prog_row),
        ("dec_row_meta", _mutate_dec_row),
        ("qual_row_meta", _mutate_qual_row),
    ):
        snap = _positive_snapshot()
        mutator(snap)

        rc, out = _run_cli_snapshot(tmp_path, f"r8_f3_{label}", snap)
        assert rc == 1
        assert out["passed"] is False
        assert any(f.startswith("window_drift:snapshot_skew_exceeded:") for f in out["failures"]), out["failures"]
        _assert_links_unverifiable(out)

        http_res = verifier.verify_http(
            bff_url="http://bff.local",
            evolution_url="http://evolution.local",
            postmortems_url="http://postmortems.local",
            tenant_id=TENANT,
            page_size=4,
            requester=_make_live_http_requester(snap),
        )
        assert http_res["passed"] is False
        assert any(f.startswith("window_drift:snapshot_skew_exceeded:") for f in http_res["failures"]), (
            http_res["failures"]
        )
        _assert_links_unverifiable(http_res)

    # Legal baseline without per-row timestamps continues to pass
    snap_ok = _positive_snapshot()
    rc_ok, out_ok = _run_cli_snapshot(tmp_path, "r8_f3_legal_no_row_ts", snap_ok)
    assert rc_ok == 0, out_ok["failures"]
    assert out_ok["forbidden_program_links"]["zero_forbidden_links_verified"] is True


def test_round8_finding4_metric_alias_conflicts_never_shadow_forbidden_links(
    tmp_path: Path,
) -> None:
    # 4a: dec-approved-8 linked to prog-manual-2 has metric_name=rolling_drawdown_multiple and metric=severity1_incident_count
    snap_forb = _positive_snapshot()
    for dec in (snap_forb["owner_decisions"][-1], snap_forb["bff_decisions_pages"][1]["items"][-1]):
        dec["threshold_snapshots"][0]["metric"] = "severity1_incident_count"

    rc_f, out_f = _run_cli_snapshot(tmp_path, "r8_f4_forbidden_alias_shadow", snap_forb)
    assert rc_f == 1
    assert out_f["passed"] is False
    assert "forbidden_program_link:severity1_incident_count:1" in out_f["failures"]
    assert (
        "conflicting_metric:owner_decision:dec-approved-8:threshold_snapshots[0]"
        in out_f["failures"]
    )
    assert (
        "conflicting_metric:bff_decision:dec-approved-8:threshold_snapshots[0]"
        in out_f["failures"]
    )
    _assert_links_unverifiable(out_f)

    http_f = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_forb),
    )
    assert http_f["passed"] is False
    assert "forbidden_program_link:severity1_incident_count:1" in http_f["failures"]
    assert (
        "conflicting_metric:owner_decision:dec-approved-8:threshold_snapshots[0]"
        in http_f["failures"]
    )
    _assert_links_unverifiable(http_f)

    # 4b: Non-forbidden metric alias conflict still fails closed and marks links unverifiable
    snap_conf = _positive_snapshot()
    for dec in (snap_conf["owner_decisions"][-1], snap_conf["bff_decisions_pages"][1]["items"][-1]):
        dec["threshold_snapshots"][0]["metric"] = "rolling_sharpe_ratio"
    res_conf = verifier.verify_snapshot(snap_conf)
    assert res_conf["passed"] is False
    assert "conflicting_metric:owner_decision:dec-approved-8:threshold_snapshots[0]" in res_conf["failures"]
    _assert_links_unverifiable(res_conf)

    # 4c: Identical metric alias pair (metric_name == metric) remains valid
    snap_same = _positive_snapshot()
    for dec in (snap_same["owner_decisions"][-1], snap_same["bff_decisions_pages"][1]["items"][-1]):
        dec["threshold_snapshots"][0]["metric"] = "rolling_drawdown_multiple"
    res_same = verifier.verify_snapshot(snap_same)
    assert res_same["passed"] is True, res_same["failures"]


def test_round8_finding5_personas_incomplete_pagination_and_incomplete_program_criteria(
    tmp_path: Path,
) -> None:
    # 5a: dec-infra-inc-7 needs persona classification; personas page_info.has_more=True -> MUST FAIL
    snap_p = _positive_snapshot()
    for dec in (snap_p["owner_decisions"][6], snap_p["bff_decisions_pages"][1]["items"][2]):
        dec["persona_id"] = "p"
    snap_p["personas"] = {"data": [], "page_info": {"has_more": True}}

    rc_p, out_p = _run_cli_snapshot(tmp_path, "r8_f5_personas_has_more", snap_p)
    assert rc_p == 1
    assert out_p["passed"] is False
    assert "pagination_incomplete:personas:has_more_true" in out_p["failures"]
    assert "unresolved_persona_classification:p" in out_p["failures"]

    http_p = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(
            snap_p,
            overrides={"/api/v1/personas": {"data": [], "page_info": {"has_more": True}}},
        ),
    )
    assert http_p["passed"] is False
    assert "pagination_incomplete:personas:has_more_true" in http_p["failures"]
    assert "unresolved_persona_classification:p" in http_p["failures"]

    # Companion 5a: complete terminal personas response (has_more=False) passes
    snap_p_ok = copy.deepcopy(snap_p)
    snap_p_ok["personas"] = {"data": [], "page_info": {"has_more": False}}
    res_p_ok = verifier.verify_snapshot(snap_p_ok)
    assert res_p_ok["passed"] is True, res_p_ok["failures"]

    # 5b: prog-manual-2 changed to origin=auto_qualified with historical dec-approved-8 and empty criteria=[]
    snap_empty_c = _positive_snapshot()
    for prog in (snap_empty_c["owner_programs"][1], snap_empty_c["bff_programs_pages"][1]["items"][0]):
        prog["origin"] = "auto_qualified"
        prog["qualification"] = {
            "decision_id": "dec-approved-8",
            "criteria": [],
            "policy_version": "2026-11-05.1",
        }

    rc_ec, out_ec = _run_cli_snapshot(tmp_path, "r8_f5_empty_prog_criteria", snap_empty_c)
    assert rc_ec == 1
    assert out_ec["passed"] is False
    assert "malformed_program_link:owner:prog-manual-2:incomplete_qualification_criteria" in out_ec["failures"]
    assert "malformed_program_link:bff:prog-manual-2:incomplete_qualification_criteria" in out_ec["failures"]
    _assert_links_unverifiable(out_ec)

    http_ec = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_empty_c),
    )
    assert http_ec["passed"] is False
    assert "malformed_program_link:owner:prog-manual-2:incomplete_qualification_criteria" in http_ec["failures"]
    _assert_links_unverifiable(http_ec)

    # Companion 5b-partial: 1-item criteria also fails as incomplete
    snap_part_c = _positive_snapshot()
    for prog in (snap_part_c["owner_programs"][1], snap_part_c["bff_programs_pages"][1]["items"][0]):
        prog["origin"] = "auto_qualified"
        prog["qualification"] = {
            "decision_id": "dec-approved-8",
            "criteria": [{"criterion": "real_threshold_signal", "result": "passed"}],
            "policy_version": "2026-11-05.1",
        }
    res_part = verifier.verify_snapshot(snap_part_c)
    assert res_part["passed"] is False
    assert "malformed_program_link:owner:prog-manual-2:incomplete_qualification_criteria" in res_part["failures"]
    _assert_links_unverifiable(res_part)

    # Companion 5b-missing: historical auto_qualified decision not in report and lacking criteria fails
    snap_miss_c = _positive_snapshot()
    for prog in (snap_miss_c["owner_programs"][1], snap_miss_c["bff_programs_pages"][1]["items"][0]):
        prog["origin"] = "auto_qualified"
        prog["qualification"] = {
            "decision_id": "dec-approved-8",
            "policy_version": "2026-11-05.1",
        }
    res_miss = verifier.verify_snapshot(snap_miss_c)
    assert res_miss["passed"] is False
    assert (
        "untraceable_auto_qualified_program:owner:prog-manual-2:missing_qualification_criteria"
        in res_miss["failures"]
    )
    _assert_links_unverifiable(res_miss)

    # Companion 5b-valid: historical auto_qualified decision with full 6 passed criteria passes
    snap_full_c = _positive_snapshot()
    for prog in (snap_full_c["owner_programs"][1], snap_full_c["bff_programs_pages"][1]["items"][0]):
        prog["origin"] = "auto_qualified"
        prog["qualification"] = {
            "decision_id": "dec-approved-8",
            "criteria": _criteria(failing=None),
            "policy_version": "2026-11-05.1",
        }
    res_full = verifier.verify_snapshot(snap_full_c)
    assert res_full["passed"] is True, res_full["failures"]
    assert res_full["forbidden_program_links"]["zero_forbidden_links_verified"] is True


# ---------------------------------------------------------------------------
# 16. Review-round-9 regression checks (Findings 1-4)
# ---------------------------------------------------------------------------


def test_round9_finding1_real_threshold_signal_observed_metric_checked(tmp_path: Path) -> None:
    # 1a: dec-qual-1 criteria[0].observed.metric_name set to denied incident metric in both qualification reports
    for denied_metric, expected_forb in (
        ("severity1_incident_count", "forbidden_program_link:severity1_incident_count:2"),
        ("incident_followup_required", "forbidden_program_link:incident_followup_required:2"),
    ):
        snap_q = _positive_snapshot()
        snap_q["owner_qualification_pages"][0]["items"][0]["criteria"][0]["observed"] = {
            "signal_type": "performance_degradation",
            "metric_name": denied_metric,
            "observed_value": 1.5,
        }
        snap_q["bff_qualification_pages"][0]["data"]["items"][0]["criteria"][0]["observed"] = {
            "signal_type": "performance_degradation",
            "metric_name": denied_metric,
            "observed_value": 1.5,
        }

        rc_q, out_q = _run_cli_snapshot(tmp_path, f"r9_f1_qual_{denied_metric}", snap_q)
        assert rc_q == 1
        assert out_q["passed"] is False
        assert expected_forb in out_q["failures"]
        assert (
            "qualification_row_mismatch:owner_qualification:dec-qual-1:real_threshold_signal_metric_mismatch"
            in out_q["failures"]
        )
        assert (
            "qualification_row_mismatch:owner_qualification:dec-qual-1:denied_metric_passed_threshold_signal"
            in out_q["failures"]
        )
        _assert_links_unverifiable(out_q)

        http_q = verifier.verify_http(
            bff_url="http://bff.local",
            evolution_url="http://evolution.local",
            postmortems_url="http://postmortems.local",
            tenant_id=TENANT,
            page_size=4,
            requester=_make_live_http_requester(snap_q),
        )
        assert http_q["passed"] is False
        assert expected_forb in http_q["failures"]
        _assert_links_unverifiable(http_q)

    # 1b: prog-auto-1 qualification block has outer metric_name=rolling_drawdown_multiple and full _criteria()
    # where criteria[0].observed.metric_name is set to denied incident metric in both owner & BFF programs.
    for denied_metric, expected_forb in (
        ("severity1_incident_count", "forbidden_program_link:severity1_incident_count:1"),
        ("incident_followup_required", "forbidden_program_link:incident_followup_required:1"),
    ):
        snap_p = _positive_snapshot()
        prog_criteria = _criteria(failing=None)
        prog_criteria[0]["observed"] = {
            "signal_type": "performance_degradation",
            "metric_name": denied_metric,
            "observed_value": 1.5,
        }
        for prog in (snap_p["owner_programs"][0], snap_p["bff_programs_pages"][0]["items"][0]):
            prog["qualification"] = {
                "policy_version": "2026-11-05.1",
                "evaluated_at": EVAL_AT_STR,
                "decision_id": "dec-qual-1",
                "target_id": "artifact-strat-01",
                "metric_name": "rolling_drawdown_multiple",
                "criteria": copy.deepcopy(prog_criteria),
            }

        rc_p, out_p = _run_cli_snapshot(tmp_path, f"r9_f1_prog_{denied_metric}", snap_p)
        assert rc_p == 1
        assert out_p["passed"] is False
        assert expected_forb in out_p["failures"]
        assert (
            "program_qualification_mismatch:owner:prog-auto-1:criteria_observed_metric_mismatch"
            in out_p["failures"]
        )
        assert (
            "program_qualification_mismatch:owner:prog-auto-1:denied_metric_passed_threshold_signal"
            in out_p["failures"]
        )
        _assert_links_unverifiable(out_p)

        http_p = verifier.verify_http(
            bff_url="http://bff.local",
            evolution_url="http://evolution.local",
            postmortems_url="http://postmortems.local",
            tenant_id=TENANT,
            page_size=4,
            requester=_make_live_http_requester(snap_p),
        )
        assert http_p["passed"] is False
        assert expected_forb in http_p["failures"]
        _assert_links_unverifiable(http_p)

    # 1c: Non-denied contradicting observed metric in criteria[0].observed never certifies zero links
    snap_nd = _positive_snapshot()
    snap_nd["owner_qualification_pages"][0]["items"][0]["criteria"][0]["observed"] = {
        "metric_name": "rolling_sharpe_ratio"
    }
    snap_nd["bff_qualification_pages"][0]["data"]["items"][0]["criteria"][0]["observed"] = {
        "metric_name": "rolling_sharpe_ratio"
    }
    res_nd = verifier.verify_snapshot(snap_nd)
    assert res_nd["passed"] is False
    assert (
        "qualification_row_mismatch:owner_qualification:dec-qual-1:real_threshold_signal_metric_mismatch"
        in res_nd["failures"]
    )
    _assert_links_unverifiable(res_nd)

    # 1d: Positive companion with matching observed.metric_name in reports and program qualification passes
    snap_ok = _positive_snapshot()
    valid_obs = {
        "signal_type": "performance_degradation",
        "metric_name": "rolling_drawdown_multiple",
        "observed_value": 1.5,
    }
    snap_ok["owner_qualification_pages"][0]["items"][0]["criteria"][0]["observed"] = dict(valid_obs)
    snap_ok["bff_qualification_pages"][0]["data"]["items"][0]["criteria"][0]["observed"] = dict(valid_obs)
    ok_criteria = _criteria(failing=None)
    ok_criteria[0]["observed"] = dict(valid_obs)
    for prog in (snap_ok["owner_programs"][0], snap_ok["bff_programs_pages"][0]["items"][0]):
        prog["qualification"] = {
            "policy_version": "2026-11-05.1",
            "evaluated_at": EVAL_AT_STR,
            "decision_id": "dec-qual-1",
            "target_id": "artifact-strat-01",
            "metric_name": "rolling_drawdown_multiple",
            "criteria": copy.deepcopy(ok_criteria),
        }
    rc_ok, out_ok = _run_cli_snapshot(tmp_path, "r9_f1_positive", snap_ok)
    assert rc_ok == 0, out_ok["failures"]
    assert out_ok["passed"] is True
    assert out_ok["forbidden_program_links"]["zero_forbidden_links_verified"] is True


def test_round9_finding2_next_offset_continuation_rejected_across_sources(tmp_path: Path) -> None:
    # 2a: bff_programs_pages[-1].page_info.next_offset=2 alongside next_page_token=None
    snap_bff_no = _positive_snapshot()
    snap_bff_no["bff_programs_pages"][-1]["page_info"]["next_offset"] = 2

    rc_b, out_b = _run_cli_snapshot(tmp_path, "r9_f2_bff_next_offset", snap_bff_no)
    assert rc_b == 1
    assert out_b["passed"] is False
    assert "pagination_incomplete:bff_programs:page_1_next_offset_unfetched" in out_b["failures"]
    _assert_links_unverifiable(out_b)

    http_b = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_bff_no),
    )
    assert http_b["passed"] is False
    assert "pagination_incomplete:bff_programs:page_1_next_offset_unfetched" in http_b["failures"]
    _assert_links_unverifiable(http_b)

    snap_bff_only = _make_bff_only_request_snapshot(snap_bff_no)
    rc_bo, out_bo = _run_cli_snapshot(tmp_path, "r9_f2_bff_only_next_offset", snap_bff_only)
    assert rc_bo == 1
    assert out_bo["passed"] is False
    assert "pagination_incomplete:bff_programs:page_1_next_offset_unfetched" in out_bo["failures"]
    _assert_links_unverifiable(out_bo)

    # 2b: Owner {items: rows, next_offset: len(rows)} in owner_programs and owner_decisions
    snap_owner_p = _positive_snapshot()
    owner_progs = snap_owner_p["owner_programs"]
    snap_owner_p["owner_programs"] = {"items": owner_progs, "next_offset": len(owner_progs)}
    rc_op, out_op = _run_cli_snapshot(tmp_path, "r9_f2_owner_prog_next_offset", snap_owner_p)
    assert rc_op == 1
    assert out_op["passed"] is False
    assert "pagination_incomplete:owner_programs:page_0_next_offset_unfetched" in out_op["failures"]
    _assert_links_unverifiable(out_op)

    http_op = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_owner_p),
    )
    assert http_op["passed"] is False
    assert "pagination_incomplete:owner_programs:page_0_next_offset_unfetched" in http_op["failures"]
    _assert_links_unverifiable(http_op)

    snap_owner_d = _positive_snapshot()
    owner_decs = snap_owner_d["owner_decisions"]
    snap_owner_d["owner_decisions"] = {"items": owner_decs, "next_offset": len(owner_decs)}
    res_od = verifier.verify_snapshot(snap_owner_d)
    assert res_od["passed"] is False
    assert "pagination_incomplete:owner_decisions:page_0_next_offset_unfetched" in res_od["failures"]
    _assert_links_unverifiable(res_od)

    # 2c: nextOffset in meta and non-int next_offset rejected; matching non-terminal next_offset passes
    snap_meta_no = _positive_snapshot()
    snap_meta_no["bff_programs_pages"][-1]["meta"]["nextOffset"] = 2
    res_mno = verifier.verify_snapshot(snap_meta_no)
    assert res_mno["passed"] is False
    assert "pagination_incomplete:bff_programs:page_1_next_offset_unfetched" in res_mno["failures"]

    snap_valid_no = _positive_snapshot()
    snap_valid_no["bff_programs_pages"][0]["page_info"]["next_offset"] = 1
    snap_valid_no["bff_programs_pages"][1]["page_info"]["next_offset"] = None
    res_vno = verifier.verify_snapshot(snap_valid_no)
    assert res_vno["passed"] is True, res_vno["failures"]


def test_round9_finding3_journal_pagination_completeness_and_embedded_timestamps(
    tmp_path: Path,
) -> None:
    from services.control_plane.bff.evolution.service import evolution_journal_decision_item

    # 3a: bff_journal.meta.truncated = True fails closed in CLI and HTTP
    snap_trunc = _positive_snapshot()
    snap_trunc["bff_journal"]["meta"]["truncated"] = True
    rc_t, out_t = _run_cli_snapshot(tmp_path, "r9_f3_journal_truncated", snap_trunc)
    assert rc_t == 1
    assert out_t["passed"] is False
    assert "pagination_incomplete:bff_journal:truncated_flag" in out_t["failures"]

    http_t = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_trunc),
    )
    assert http_t["passed"] is False
    assert "pagination_incomplete:bff_journal:truncated_flag" in http_t["failures"]

    # 3b: Embedded stale timestamp inside bff_journal item.decision.meta.snapshot_at fails closed
    snap_stale_item = _positive_snapshot()
    stale_item = evolution_journal_decision_item(dict(snap_stale_item["owner_decisions"][-1]))
    assert stale_item is not None
    stale_item["decision"]["meta"] = {"snapshot_at": "2026-12-13T01:59:00Z"}
    snap_stale_item["bff_journal"]["data"]["items"] = [stale_item]

    rc_si, out_si = _run_cli_snapshot(tmp_path, "r9_f3_journal_item_stale_ts", snap_stale_item)
    assert rc_si == 1
    assert out_si["passed"] is False
    assert any(f.startswith("window_drift:snapshot_skew_exceeded:") for f in out_si["failures"])
    _assert_links_unverifiable(out_si)

    http_si = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_stale_item),
    )
    assert http_si["passed"] is False
    assert any(f.startswith("window_drift:snapshot_skew_exceeded:") for f in http_si["failures"])
    _assert_links_unverifiable(http_si)

    # 3c: Multi-page HTTP Journal reads all pages and inspects page 2 items (while keeping history total=5 separate from global auto_proposal_counts.total=7)
    base_snap = _positive_snapshot()
    live_now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    j_items = []
    for d in base_snap["owner_decisions"][:5]:
        it = evolution_journal_decision_item(dict(d))
        assert it is not None
        j_items.append(it)
    journal_pages = [
        {
            "data": {
                "id": "management_evolution_journal",
                "items": copy.deepcopy(j_items[:4]),
                "summary": {"decision_count": 5},
                "auto_proposal_counts": copy.deepcopy(base_snap["bff_journal"]["data"]["auto_proposal_counts"]),
            },
            "page_info": {"next_page_token": "4", "total": 5, "page_size": 4},
            "meta": copy.deepcopy(base_snap["bff_journal"]["meta"]),
        },
        {
            "data": {
                "id": "management_evolution_journal",
                "items": copy.deepcopy(j_items[4:]),
                "summary": {"decision_count": 5},
                "auto_proposal_counts": copy.deepcopy(base_snap["bff_journal"]["data"]["auto_proposal_counts"]),
            },
            "page_info": {"next_page_token": None, "total": 5, "page_size": 4},
            "meta": copy.deepcopy(base_snap["bff_journal"]["meta"]),
        },
    ]
    for jp in journal_pages:
        jp["meta"]["snapshot_at"] = live_now

    recorded_journal_paths: List[str] = []
    base_req = _make_live_http_requester(base_snap)

    def _multipage_journal_requester(kind: str, path: str) -> Any:
        parsed = urlparse(path)
        qs = parse_qs(parsed.query)
        if kind == "bff" and parsed.path == "/bff/management/evolution-journal":
            recorded_journal_paths.append(path)
            idx = 1 if qs.get("page_token") == ["4"] else 0
            return copy.deepcopy(journal_pages[idx])
        return base_req(kind, path)

    http_mp_ok = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_multipage_journal_requester,
    )
    assert http_mp_ok["passed"] is True, http_mp_ok["failures"]
    assert len(recorded_journal_paths) == 2
    assert any("page_token=4" in p for p in recorded_journal_paths)

    # Tamper page 2 decision.meta.snapshot_at -> HTTP catches drift on page 2
    journal_pages[1]["data"]["items"][0]["decision"]["meta"] = {"snapshot_at": "2026-12-13T01:59:00Z"}
    http_mp_stale = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_multipage_journal_requester,
    )
    assert http_mp_stale["passed"] is False
    assert any(f.startswith("window_drift:snapshot_skew_exceeded:") for f in http_mp_stale["failures"])
    _assert_links_unverifiable(http_mp_stale)


def test_round9_finding4_cli_never_echoes_synthetic_markers_in_tokens_metrics_or_offsets(
    tmp_path: Path,
) -> None:
    marker = "Bearer REVIEW_MARKER_R9_SECRET"
    cases: List[Tuple[str, Any, str]] = []

    # Case 1: invalid next_page_token carrying synthetic Bearer marker
    snap_tok = _positive_snapshot()
    snap_tok["bff_programs_pages"][0]["page_info"]["next_page_token"] = marker
    cases.append(("r9_f4_bad_tok", snap_tok, "pagination_incomplete:bff_programs:page_0_non_offset_next_page_token"))

    # Case 2: invalid _request.page_token and _request.offset dict carrying synthetic marker
    snap_req = _make_bff_only_request_snapshot(_positive_snapshot())
    snap_req["bff_programs_pages"][0]["_request"]["page_token"] = marker
    snap_req["bff_programs_pages"][1]["_request"]["offset"] = {"authorization": marker}
    cases.append(("r9_f4_bad_req", snap_req, "pagination_incomplete:bff_programs:page_0_nonzero_request_token"))

    # Case 3: raw dict offset on page_info carrying synthetic marker
    snap_off = _positive_snapshot()
    snap_off["bff_programs_pages"][0]["page_info"]["offset"] = {"authorization": marker}
    cases.append(("r9_f4_dict_off", snap_off, "pagination_incomplete:bff_programs:page_0_unexpected_offset:invalid_offset"))

    # Case 4: synthetic marker in prog-auto-1 qualification.metric_name (even lowercased)
    snap_met = _positive_snapshot()
    for prog in (snap_met["owner_programs"][0], snap_met["bff_programs_pages"][0]["items"][0]):
        prog["qualification"]["metric_name"] = marker
    cases.append(("r9_f4_bad_metric", snap_met, "program_qualification_mismatch:owner:prog-auto-1:dec-qual-1:metric_name_mismatch"))

    # Case 5: synthetic marker in bff_qualification next_page_token and criteria[0].observed.metric_name
    snap_qtok = _positive_snapshot()
    snap_qtok["bff_qualification_pages"][0]["page_info"] = {"next_page_token": marker}
    prog_crit = _criteria(failing=None)
    prog_crit[0]["observed"] = {"metric_name": marker}
    for prog in (snap_qtok["owner_programs"][0], snap_qtok["bff_programs_pages"][0]["items"][0]):
        prog["qualification"]["criteria"] = copy.deepcopy(prog_crit)
    cases.append(
        (
            "r9_f4_qual_tok_and_obs_metric",
            snap_qtok,
            "pagination_incomplete:bff_qualification:page_0_unexpected_next_page_token:non_offset",
        )
    )

    for label, snap, expected_failure in cases:
        snap_file = tmp_path / f"{label}.json"
        snap_file.write_text(json.dumps(snap), encoding="utf-8")
        proc = subprocess.run(
            [
                sys.executable,
                str(Path(verifier.__file__).resolve()),
                "--snapshot",
                str(snap_file),
                "--tenant-id",
                TENANT,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 1
        assert "review_marker_r9_secret" not in proc.stdout.lower(), proc.stdout
        assert "review_marker_r9_secret" not in proc.stderr.lower(), proc.stderr
        assert "bearer" not in proc.stdout.lower(), proc.stdout
        assert "bearer" not in proc.stderr.lower(), proc.stderr
        out = json.loads(proc.stdout)
        assert out["passed"] is False
        assert expected_failure in out["failures"], out["failures"]
        _assert_links_unverifiable(out)


# ---------------------------------------------------------------------------
# 17. Review-round-10 regression checks (Findings 1-4)
# ---------------------------------------------------------------------------


def test_round10_finding1_journal_summary_totals_and_returned_items(tmp_path: Path) -> None:
    from services.control_plane.bff.evolution.service import evolution_journal_decision_item

    # 1a: 1 history item, summary total_items=5 returned_items=1, page_info total=1 page_size=4 next_page_token=None -> MUST FAIL
    snap_1a = _positive_snapshot()
    hist_item = evolution_journal_decision_item(dict(snap_1a["owner_decisions"][-1]))
    assert hist_item is not None
    snap_1a["bff_journal"]["data"]["items"] = [copy.deepcopy(hist_item)]
    snap_1a["bff_journal"]["data"]["summary"] = {"total_items": 5, "returned_items": 1}
    snap_1a["bff_journal"]["page_info"] = {"total": 1, "page_size": 4, "next_page_token": None}

    rc_1a, out_1a = _run_cli_snapshot(tmp_path, "r10_f1_summary_vs_page_info", snap_1a)
    assert rc_1a == 1
    assert out_1a["passed"] is False
    assert any("summary_total" in f for f in out_1a["failures"]), out_1a["failures"]

    http_1a = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_1a),
    )
    assert http_1a["passed"] is False
    assert any("summary_total" in f for f in http_1a["failures"]), http_1a["failures"]

    # 1b: Same with page_info dropped -> MUST FAIL
    snap_1b = copy.deepcopy(snap_1a)
    snap_1b["bff_journal"].pop("page_info", None)
    rc_1b, out_1b = _run_cli_snapshot(tmp_path, "r10_f1_summary_no_page_info", snap_1b)
    assert rc_1b == 1
    assert out_1b["passed"] is False
    assert "pagination_incomplete:bff_journal:page_0_terminated_before_summary_total:1<5" in out_1b["failures"]
    assert "pagination_incomplete:bff_journal:summary_total_mismatch:1!=5" in out_1b["failures"]

    http_1b = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_1b),
    )
    assert http_1b["passed"] is False
    assert "pagination_incomplete:bff_journal:page_0_terminated_before_summary_total:1<5" in http_1b["failures"]

    # 1c: Wrong summary.returned_items (2 vs 1 item) -> MUST FAIL
    snap_1c = _positive_snapshot()
    snap_1c["bff_journal"]["data"]["items"] = [copy.deepcopy(hist_item)]
    snap_1c["bff_journal"]["data"]["summary"] = {"total_items": 1, "returned_items": 2}
    snap_1c["bff_journal"]["page_info"] = {"total": 1, "page_size": 4, "next_page_token": None}
    res_1c = verifier.verify_snapshot(snap_1c)
    assert res_1c["passed"] is False
    assert "pagination_incomplete:bff_journal:page_0_summary_returned_items_mismatch:2!=1" in res_1c["failures"]

    # 1d: Positive multi-page history with matching summary.total_items=5, returned_items=4 / 1, separate from auto_proposal_counts.total=7
    base_snap = _positive_snapshot()
    j_items = []
    for d in base_snap["owner_decisions"][:5]:
        it = evolution_journal_decision_item(dict(d))
        assert it is not None
        j_items.append(it)
    cli_pages = [
        {
            "data": {
                "id": "management_evolution_journal",
                "items": copy.deepcopy(j_items[:4]),
                "summary": {"total_items": 5, "returned_items": 4, "decision_count": 5},
                "auto_proposal_counts": copy.deepcopy(base_snap["bff_journal"]["data"]["auto_proposal_counts"]),
            },
            "page_info": {"next_page_token": "4", "total": 5, "page_size": 4},
            "meta": copy.deepcopy(base_snap["bff_journal"]["meta"]),
        },
        {
            "data": {
                "id": "management_evolution_journal",
                "items": copy.deepcopy(j_items[4:]),
                "summary": {"total_items": 5, "returned_items": 1, "decision_count": 5},
                "auto_proposal_counts": copy.deepcopy(base_snap["bff_journal"]["data"]["auto_proposal_counts"]),
            },
            "page_info": {"next_page_token": None, "total": 5, "page_size": 4},
            "meta": copy.deepcopy(base_snap["bff_journal"]["meta"]),
        },
    ]
    snap_1d = copy.deepcopy(base_snap)
    snap_1d.pop("bff_journal", None)
    snap_1d["bff_journal_pages"] = copy.deepcopy(cli_pages)
    rc_1d, out_1d = _run_cli_snapshot(tmp_path, "r10_f1_positive_multipage", snap_1d)
    assert rc_1d == 0, out_1d["failures"]
    assert out_1d["passed"] is True
    assert out_1d["forbidden_program_links"]["zero_forbidden_links_verified"] is True

    live_now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    http_pages = copy.deepcopy(cli_pages)
    for jp in http_pages:
        jp["meta"]["snapshot_at"] = live_now
    base_req = _make_live_http_requester(base_snap)

    def _r10_journal_req(kind: str, path: str) -> Any:
        parsed = urlparse(path)
        qs = parse_qs(parsed.query)
        if kind == "bff" and parsed.path == "/bff/management/evolution-journal":
            idx = 1 if qs.get("page_token") == ["4"] else 0
            return copy.deepcopy(http_pages[idx])
        return base_req(kind, path)

    http_1d = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_r10_journal_req,
    )
    assert http_1d["passed"] is True, http_1d["failures"]
    assert http_1d["forbidden_program_links"]["zero_forbidden_links_verified"] is True


def test_round10_finding2_missing_and_contradictory_metrics_fail_closed(tmp_path: Path) -> None:
    # 2a: Delete threshold_snapshots[0].metric_name on dec-approved-8 in owner+BFF (still linked to prog-manual-2)
    snap_2a = _positive_snapshot()
    for dec in (snap_2a["owner_decisions"][-1], snap_2a["bff_decisions_pages"][1]["items"][-1]):
        del dec["threshold_snapshots"][0]["metric_name"]

    rc_2a, out_2a = _run_cli_snapshot(tmp_path, "r10_f2_missing_raw_approved", snap_2a)
    assert rc_2a == 1
    assert out_2a["passed"] is False
    assert (
        "malformed_metric:owner_decision:dec-approved-8:threshold_snapshots[0]:missing_metric_name"
        in out_2a["failures"]
    )
    assert (
        "malformed_metric:bff_decision:dec-approved-8:threshold_snapshots[0]:missing_metric_name"
        in out_2a["failures"]
    )
    _assert_links_unverifiable(out_2a)

    http_2a = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_2a),
    )
    assert http_2a["passed"] is False
    assert (
        "malformed_metric:owner_decision:dec-approved-8:threshold_snapshots[0]:missing_metric_name"
        in http_2a["failures"]
    )
    _assert_links_unverifiable(http_2a)

    # 2b: Delete threshold_snapshots[0].metric_name on dec-qual-1 in owner+BFF with matching report criteria[0].observed.metric_name
    snap_2b = _positive_snapshot()
    for dec in (snap_2b["owner_decisions"][0], snap_2b["bff_decisions_pages"][0]["items"][0]):
        del dec["threshold_snapshots"][0]["metric_name"]
    valid_obs = {
        "signal_type": "performance_degradation",
        "metric_name": "rolling_drawdown_multiple",
        "observed_value": 1.5,
    }
    snap_2b["owner_qualification_pages"][0]["items"][0]["criteria"][0]["observed"] = dict(valid_obs)
    snap_2b["bff_qualification_pages"][0]["data"]["items"][0]["criteria"][0]["observed"] = dict(valid_obs)

    rc_2b, out_2b = _run_cli_snapshot(tmp_path, "r10_f2_missing_raw_qual", snap_2b)
    assert rc_2b == 1
    assert out_2b["passed"] is False
    assert (
        "malformed_metric:owner_decision:dec-qual-1:threshold_snapshots[0]:missing_metric_name"
        in out_2b["failures"]
    )
    assert (
        "qualification_row_mismatch:owner_qualification:dec-qual-1:real_threshold_signal_metric_not_in_decision"
        in out_2b["failures"]
    )
    assert (
        "qualification_row_mismatch:owner_qualification:dec-qual-1:metric_not_in_decision"
        in out_2b["failures"]
    )
    _assert_links_unverifiable(out_2b)

    http_2b = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_2b),
    )
    assert http_2b["passed"] is False
    assert (
        "qualification_row_mismatch:owner_qualification:dec-qual-1:metric_not_in_decision"
        in http_2b["failures"]
    )
    _assert_links_unverifiable(http_2b)

    # 2c: Change only both reports row 0 metric_name to other_metric with observed=None
    snap_2c = _positive_snapshot()
    snap_2c["owner_qualification_pages"][0]["items"][0]["metric_name"] = "other_metric"
    snap_2c["bff_qualification_pages"][0]["data"]["items"][0]["metric_name"] = "other_metric"

    rc_2c, out_2c = _run_cli_snapshot(tmp_path, "r10_f2_outer_other_metric", snap_2c)
    assert rc_2c == 1
    assert out_2c["passed"] is False
    assert (
        "qualification_row_mismatch:owner_qualification:dec-qual-1:metric_not_in_decision"
        in out_2c["failures"]
    )
    assert (
        "qualification_row_mismatch:bff_qualification:dec-qual-1:metric_not_in_decision"
        in out_2c["failures"]
    )
    _assert_links_unverifiable(out_2c)

    http_2c = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_2c),
    )
    assert http_2c["passed"] is False
    assert (
        "qualification_row_mismatch:owner_qualification:dec-qual-1:metric_not_in_decision"
        in http_2c["failures"]
    )
    _assert_links_unverifiable(http_2c)

    # 2d: Empty threshold_snapshots=[] on dec-qual-1 (passed signal) -> MUST FAIL
    snap_2d = _positive_snapshot()
    for dec in (snap_2d["owner_decisions"][0], snap_2d["bff_decisions_pages"][0]["items"][0]):
        dec["threshold_snapshots"] = []
    res_2d = verifier.verify_snapshot(snap_2d)
    assert res_2d["passed"] is False
    assert (
        "qualification_row_mismatch:owner_qualification:dec-qual-1:real_threshold_signal_passed_without_decision_metric"
        in res_2d["failures"]
    )
    _assert_links_unverifiable(res_2d)

    # 2e: Positive companion: legitimate absent threshold_snapshots=[] on failed signal (dec-other-5) passes
    snap_2e = _positive_snapshot()
    for dec in (snap_2e["owner_decisions"][4], snap_2e["bff_decisions_pages"][1]["items"][0]):
        dec["threshold_snapshots"] = []
    for q_row in (
        snap_2e["owner_qualification_pages"][1]["items"][1],
        snap_2e["bff_qualification_pages"][1]["data"]["items"][1],
    ):
        q_row["metric_name"] = None
        q_row["criteria"][0]["observed"] = None
    rc_2e, out_2e = _run_cli_snapshot(tmp_path, "r10_f2_legit_absent_snaps", snap_2e)
    assert rc_2e == 0, out_2e["failures"]
    assert out_2e["passed"] is True
    assert out_2e["forbidden_program_links"]["zero_forbidden_links_verified"] is True

    http_2e = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_2e),
    )
    assert http_2e["passed"] is True, http_2e["failures"]
    assert http_2e["forbidden_program_links"]["zero_forbidden_links_verified"] is True


def test_round10_finding3_nested_evidence_tenant_and_window_checks(tmp_path: Path) -> None:
    # 3a: tenant_id=tenant-foreign with matching metric_name in both reports items[0].criteria[0].observed
    snap_3a = _positive_snapshot()
    foreign_obs = {
        "signal_type": "performance_degradation",
        "metric_name": "rolling_drawdown_multiple",
        "observed_value": 1.5,
        "tenant_id": "tenant-foreign",
    }
    snap_3a["owner_qualification_pages"][0]["items"][0]["criteria"][0]["observed"] = dict(foreign_obs)
    snap_3a["bff_qualification_pages"][0]["data"]["items"][0]["criteria"][0]["observed"] = dict(foreign_obs)

    rc_3a, out_3a = _run_cli_snapshot(tmp_path, "r10_f3_nested_obs_tenant", snap_3a)
    assert rc_3a == 1
    assert out_3a["passed"] is False
    assert (
        f"tenant_mismatch:owner_qualification_row.criteria.observed:dec-qual-1[0]:tenant-foreign!={TENANT}"
        in out_3a["failures"]
    )
    _assert_links_unverifiable(out_3a)

    http_3a = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_3a),
    )
    assert http_3a["passed"] is False
    assert (
        f"tenant_mismatch:owner_qualification_row.criteria.observed:dec-qual-1[0]:tenant-foreign!={TENANT}"
        in http_3a["failures"]
    )
    _assert_links_unverifiable(http_3a)

    # 3b: snapshot_at=2026-12-13T02:00:00Z on first BFF decision threshold_snapshots[0]
    snap_3b = _positive_snapshot()
    snap_3b["bff_decisions_pages"][0]["items"][0]["threshold_snapshots"][0]["snapshot_at"] = (
        "2026-12-13T02:00:00Z"
    )

    rc_3b, out_3b = _run_cli_snapshot(tmp_path, "r10_f3_nested_snap_ts", snap_3b)
    assert rc_3b == 1
    assert out_3b["passed"] is False
    assert any(f.startswith("window_drift:snapshot_skew_exceeded:") for f in out_3b["failures"])
    _assert_links_unverifiable(out_3b)

    http_3b = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_3b),
    )
    assert http_3b["passed"] is False
    assert any(f.startswith("window_drift:snapshot_skew_exceeded:") for f in http_3b["failures"])
    _assert_links_unverifiable(http_3b)

    # 3c: Foreign tenant on program.qualification.criteria[0].observed and stale snapshot_at on report criteria[0].observed
    snap_3c_prog = _positive_snapshot()
    prog_crit = _criteria(failing=None)
    prog_crit[0]["observed"] = {"metric_name": "rolling_drawdown_multiple", "tenant_id": "tenant-foreign"}
    for prog in (snap_3c_prog["owner_programs"][0], snap_3c_prog["bff_programs_pages"][0]["items"][0]):
        prog["qualification"] = {
            "policy_version": "2026-11-05.1",
            "evaluated_at": EVAL_AT_STR,
            "decision_id": "dec-qual-1",
            "metric_name": "rolling_drawdown_multiple",
            "criteria": copy.deepcopy(prog_crit),
        }
    res_3c_prog = verifier.verify_snapshot(snap_3c_prog)
    assert res_3c_prog["passed"] is False
    assert (
        f"tenant_mismatch:owner_program.qualification.criteria.observed:prog-auto-1[0]:tenant-foreign!={TENANT}"
        in res_3c_prog["failures"]
    )
    _assert_links_unverifiable(res_3c_prog)

    snap_3c_qts = _positive_snapshot()
    snap_3c_qts["bff_qualification_pages"][0]["data"]["items"][0]["criteria"][0]["observed"] = {
        "metric_name": "rolling_drawdown_multiple",
        "snapshot_at": "2026-12-13T02:00:00Z",
    }
    res_3c_qts = verifier.verify_snapshot(snap_3c_qts)
    assert res_3c_qts["passed"] is False
    assert any(f.startswith("window_drift:snapshot_skew_exceeded:") for f in res_3c_qts["failures"])
    _assert_links_unverifiable(res_3c_qts)

    # 3d: Positive companion with matching tenant_id and in-window snapshot_at on nested evidence
    snap_3d = _positive_snapshot()
    valid_obs = {
        "signal_type": "performance_degradation",
        "metric_name": "rolling_drawdown_multiple",
        "observed_value": 1.5,
        "tenant_id": TENANT,
        "snapshot_at": NOW_STR,
    }
    snap_3d["owner_qualification_pages"][0]["items"][0]["criteria"][0]["observed"] = dict(valid_obs)
    snap_3d["bff_qualification_pages"][0]["data"]["items"][0]["criteria"][0]["observed"] = dict(valid_obs)
    snap_3d["bff_decisions_pages"][0]["items"][0]["threshold_snapshots"][0]["snapshot_at"] = NOW_STR
    rc_3d, out_3d = _run_cli_snapshot(tmp_path, "r10_f3_positive_nested", snap_3d)
    assert rc_3d == 0, out_3d["failures"]
    assert out_3d["passed"] is True
    assert out_3d["forbidden_program_links"]["zero_forbidden_links_verified"] is True


def test_round10_finding4_central_output_sanitization_never_echoes_markers(tmp_path: Path) -> None:
    marker = "Bearer REVIEW_MARKER_R10_SECRET"

    # 4a: First BFF decision.tenant_id set to synthetic Bearer marker -> exit 1, zero marker echo
    snap_4a = _positive_snapshot()
    snap_4a["bff_decisions_pages"][0]["items"][0]["tenant_id"] = marker

    rc_4a, out_4a = _run_cli_snapshot(tmp_path, "r10_f4_bff_dec_tenant", snap_4a)
    assert rc_4a == 1
    assert out_4a["passed"] is False
    _assert_links_unverifiable(out_4a)
    raw_4a = (tmp_path / "r10_f4_bff_dec_tenant.json").read_text(encoding="utf-8")
    assert marker in raw_4a
    out_4a_json = json.dumps(out_4a)
    assert "review_marker_r10_secret" not in out_4a_json.lower(), out_4a_json
    assert "bearer" not in out_4a_json.lower(), out_4a_json
    assert f"tenant_mismatch:bff_decision:dec-qual-1:<redacted>!={TENANT}" in out_4a["failures"]

    http_4a = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_4a),
    )
    assert http_4a["passed"] is False
    _assert_links_unverifiable(http_4a)
    http_4a_json = json.dumps(http_4a)
    assert "review_marker_r10_secret" not in http_4a_json.lower(), http_4a_json
    assert "bearer" not in http_4a_json.lower(), http_4a_json

    # 4b: Second BFF program.source_decision_ids[0] set to synthetic Bearer marker -> exit 1, zero marker echo including untraceable_decision_links
    snap_4b = _positive_snapshot()
    snap_4b["bff_programs_pages"][1]["items"][0]["source_decision_ids"][0] = marker

    rc_4b, out_4b = _run_cli_snapshot(tmp_path, "r10_f4_bff_prog_src_dec", snap_4b)
    assert rc_4b == 1
    assert out_4b["passed"] is False
    _assert_links_unverifiable(out_4b)
    assert out_4b["forbidden_program_links"]["untraceable_decision_link_count"] == 1
    assert out_4b["forbidden_program_links"]["untraceable_decision_links"] == [
        {"program_id": "prog-manual-2", "decision_id": "<redacted>", "via": "bff_program"}
    ]
    assert "untraceable_program_decision_link:bff:prog-manual-2:<redacted>" in out_4b["failures"]
    out_4b_json = json.dumps(out_4b)
    assert "review_marker_r10_secret" not in out_4b_json.lower(), out_4b_json
    assert "bearer" not in out_4b_json.lower(), out_4b_json

    http_4b = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_4b),
    )
    assert http_4b["passed"] is False
    _assert_links_unverifiable(http_4b)
    http_4b_json = json.dumps(http_4b)
    assert "review_marker_r10_secret" not in http_4b_json.lower(), http_4b_json
    assert "bearer" not in http_4b_json.lower(), http_4b_json

    # 4c: Synthetic Bearer marker in snapshot tenant_id and linked_incident_id -> sanitized centrally in CLI stdout
    snap_4c = _positive_snapshot()
    snap_4c["tenant_id"] = marker
    snap_4c["owner_decisions"][6]["linked_incident_id"] = marker
    snap_4c["bff_decisions_pages"][1]["items"][2]["linked_incident_id"] = marker
    snap_file_4c = tmp_path / "r10_f4_snap_and_inc.json"
    snap_file_4c.write_text(json.dumps(snap_4c), encoding="utf-8")
    proc_4c = subprocess.run(
        [sys.executable, str(Path(verifier.__file__).resolve()), "--snapshot", str(snap_file_4c)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_4c.returncode == 1
    assert "review_marker_r10_secret" not in proc_4c.stdout.lower(), proc_4c.stdout
    assert "review_marker_r10_secret" not in proc_4c.stderr.lower(), proc_4c.stderr
    assert "bearer" not in proc_4c.stdout.lower(), proc_4c.stdout
    assert "bearer" not in proc_4c.stderr.lower(), proc_4c.stderr
    out_4c = json.loads(proc_4c.stdout)
    assert out_4c["tenant_id"] == "<redacted>"
    assert out_4c["journal_recount"]["unresolved_incident_refs"] == ["<redacted>"]


# ---------------------------------------------------------------------------
# 18. Review-round-11 regression checks (Findings 1-3)
# ---------------------------------------------------------------------------


def test_round11_finding1_review_step_and_execution_result_timestamps(tmp_path: Path) -> None:
    from evolution_decision import ExecutionResult, ReviewStep  # type: ignore

    # 1a: Future ReviewStep.timestamp on owner+BFF dec-approved-8 -> MUST FAIL in CLI and simulated GET
    snap_1a = _positive_snapshot()
    future_step = ReviewStep("approved", "operator", "actor", "2099-01-01T00:00:00Z").to_dict()
    for dec in (snap_1a["owner_decisions"][-1], snap_1a["bff_decisions_pages"][1]["items"][-1]):
        dec["review_chain"] = [copy.deepcopy(future_step)]

    rc_1a, out_1a = _run_cli_snapshot(tmp_path, "r11_f1_future_review_step", snap_1a)
    assert rc_1a == 1
    assert out_1a["passed"] is False
    assert (
        "window_drift:owner_decision_dec-approved-8_review_step_0_timestamp_after_observation_window"
        in out_1a["failures"]
    )
    assert (
        "window_drift:bff_decision_dec-approved-8_review_step_0_timestamp_after_observation_window"
        in out_1a["failures"]
    )
    _assert_links_unverifiable(out_1a)

    http_1a = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_1a),
    )
    assert http_1a["passed"] is False
    assert (
        "window_drift:owner_decision_dec-approved-8_review_step_0_timestamp_after_observation_window"
        in http_1a["failures"]
    )
    _assert_links_unverifiable(http_1a)

    # 1b: Executed status + future ExecutionResult.executed_at on owner+BFF dec-approved-8 -> MUST FAIL
    snap_1b = _positive_snapshot()
    future_exec = ExecutionResult("succeeded", "research", "2099-01-01T00:00:00Z").to_dict()
    for dec in (snap_1b["owner_decisions"][-1], snap_1b["bff_decisions_pages"][1]["items"][-1]):
        dec["decision_state"] = "executed"
        dec["status"] = "executed"
        dec["execution_result"] = copy.deepcopy(future_exec)

    rc_1b, out_1b = _run_cli_snapshot(tmp_path, "r11_f1_future_execution_result", snap_1b)
    assert rc_1b == 1
    assert out_1b["passed"] is False
    assert (
        "window_drift:owner_decision_dec-approved-8_execution_result_executed_at_after_observation_window"
        in out_1b["failures"]
    )
    assert (
        "window_drift:bff_decision_dec-approved-8_execution_result_executed_at_after_observation_window"
        in out_1b["failures"]
    )
    _assert_links_unverifiable(out_1b)

    http_1b = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_1b),
    )
    assert http_1b["passed"] is False
    assert (
        "window_drift:owner_decision_dec-approved-8_execution_result_executed_at_after_observation_window"
        in http_1b["failures"]
    )
    _assert_links_unverifiable(http_1b)

    # 1c: Positive companion: earlier historical ReviewStep + ExecutionResult + future scheduled window end times -> PASSES
    snap_1c = _positive_snapshot()
    hist_step = ReviewStep("approved", "operator", "actor", "2026-12-01T00:00:00Z").to_dict()
    hist_exec = ExecutionResult("succeeded", "research", "2026-12-02T00:00:00Z").to_dict()
    for dec in (snap_1c["owner_decisions"][-1], snap_1c["bff_decisions_pages"][1]["items"][-1]):
        dec["decision_state"] = "executed"
        dec["status"] = "executed"
        dec["review_chain"] = [copy.deepcopy(hist_step)]
        dec["execution_result"] = copy.deepcopy(hist_exec)
        dec["cooldown_started_at"] = "2026-12-02T00:00:00Z"
        dec["cooldown_ends_at"] = "2099-01-01T00:00:00Z"
        dec["observation_window_ends_at"] = "2099-02-01T00:00:00Z"

    rc_1c, out_1c = _run_cli_snapshot(tmp_path, "r11_f1_valid_historical_events", snap_1c)
    assert rc_1c == 0, out_1c["failures"]
    assert out_1c["passed"] is True
    assert out_1c["forbidden_program_links"]["zero_forbidden_links_verified"] is True

    http_1c = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_1c),
    )
    assert http_1c["passed"] is True, http_1c["failures"]
    assert http_1c["forbidden_program_links"]["zero_forbidden_links_verified"] is True


def test_round11_finding2_journal_embedded_decision_evidence_and_cross_check(tmp_path: Path) -> None:
    from services.control_plane.bff.evolution.service import (
        _management_prune_camel_aliases,
        evolution_journal_decision_item,
    )

    def _with_journal_dec_copy(mutator: Any) -> Dict[str, Any]:
        snap = _positive_snapshot()
        dec_copy = copy.deepcopy(snap["owner_decisions"][-1])
        mutator(dec_copy)
        j_item = evolution_journal_decision_item(dec_copy)
        assert j_item is not None
        pruned_item = _management_prune_camel_aliases(j_item)
        snap["bff_journal"]["data"]["items"] = [pruned_item]
        snap["bff_journal"]["data"]["summary"] = {
            "total_items": 1,
            "returned_items": 1,
            "decision_count": 1,
        }
        snap["bff_journal"]["page_info"] = {
            "total": 1,
            "page_size": 4,
            "next_page_token": None,
        }
        return snap

    # 2a: Foreign tenant inside journal embedded decision.threshold_snapshots[0] -> MUST FAIL & unverifiable links
    snap_2a = _with_journal_dec_copy(
        lambda d: d["threshold_snapshots"][0].__setitem__("tenant_id", "foreign")
    )
    rc_2a, out_2a = _run_cli_snapshot(tmp_path, "r11_f2_journal_nested_tenant", snap_2a)
    assert rc_2a == 1
    assert out_2a["passed"] is False
    assert (
        f"tenant_mismatch:bff_journal_item.decision.threshold_snapshot:dec-approved-8[0]:foreign!={TENANT}"
        in out_2a["failures"]
    )
    _assert_links_unverifiable(out_2a)

    http_2a = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_2a),
    )
    assert http_2a["passed"] is False
    assert (
        f"tenant_mismatch:bff_journal_item.decision.threshold_snapshot:dec-approved-8[0]:foreign!={TENANT}"
        in http_2a["failures"]
    )
    _assert_links_unverifiable(http_2a)

    # 2b: Stale snapshot_at inside journal embedded decision.threshold_snapshots[0] -> MUST FAIL & unverifiable links
    snap_2b = _with_journal_dec_copy(
        lambda d: d["threshold_snapshots"][0].__setitem__("snapshot_at", "2026-12-10T01:00:00Z")
    )
    rc_2b, out_2b = _run_cli_snapshot(tmp_path, "r11_f2_journal_nested_snapshot_at", snap_2b)
    assert rc_2b == 1
    assert out_2b["passed"] is False
    assert any(f.startswith("window_drift:snapshot_skew_exceeded:") for f in out_2b["failures"])
    _assert_links_unverifiable(out_2b)

    http_2b = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_2b),
    )
    assert http_2b["passed"] is False
    assert any(f.startswith("window_drift:snapshot_skew_exceeded:") for f in http_2b["failures"])
    _assert_links_unverifiable(http_2b)

    # 2c: Contradictory severity1_incident_count in journal embedded decision linked to prog-manual-2 -> MUST FAIL without double-counting
    def _mutate_severity(d: Dict[str, Any]) -> None:
        d["threshold_snapshots"][0]["metric_name"] = "severity1_incident_count"
        d["threshold_snapshots"][0]["signal_type"] = "governance_incident"

    snap_2c = _with_journal_dec_copy(_mutate_severity)
    rc_2c, out_2c = _run_cli_snapshot(tmp_path, "r11_f2_journal_metric_contradiction", snap_2c)
    assert rc_2c == 1
    assert out_2c["passed"] is False
    assert "journal_decision_mismatch:owner:decision:dec-approved-8:metrics_differ" in out_2c["failures"]
    assert "forbidden_program_link:severity1_incident_count:1" in out_2c["failures"]
    assert out_2c["forbidden_program_links"]["incident_severity_links"] == [
        {"program_id": "prog-manual-2", "decision_id": "dec-approved-8", "via": "program"}
    ]
    assert out_2c["decisions"]["raw_count"] == 8
    assert out_2c["decisions"]["unique_count"] == 8
    assert out_2c["journal_recount"]["recounted"]["total"] == 7
    _assert_links_unverifiable(out_2c)

    http_2c = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_2c),
    )
    assert http_2c["passed"] is False
    assert "journal_decision_mismatch:owner:decision:dec-approved-8:metrics_differ" in http_2c["failures"]
    assert "forbidden_program_link:severity1_incident_count:1" in http_2c["failures"]
    _assert_links_unverifiable(http_2c)

    # 2d: Positive companion: unmodified dec-approved-8 projected via evolution_journal_decision_item + _management_prune_camel_aliases -> PASSES, no double counting
    snap_2d = _with_journal_dec_copy(lambda _d: None)
    rc_2d, out_2d = _run_cli_snapshot(tmp_path, "r11_f2_journal_positive", snap_2d)
    assert rc_2d == 0, out_2d["failures"]
    assert out_2d["passed"] is True
    assert out_2d["decisions"]["raw_count"] == 8
    assert out_2d["decisions"]["unique_count"] == 8
    assert out_2d["journal_recount"]["recounted"]["total"] == 7
    assert out_2d["forbidden_program_links"]["zero_forbidden_links_verified"] is True

    http_2d = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_2d),
    )
    assert http_2d["passed"] is True, http_2d["failures"]
    assert http_2d["decisions"]["raw_count"] == 8
    assert http_2d["decisions"]["unique_count"] == 8
    assert http_2d["journal_recount"]["recounted"]["total"] == 7
    assert http_2d["forbidden_program_links"]["zero_forbidden_links_verified"] is True


def test_round11_finding3_journal_termination_proof_and_meta_offset_checks(tmp_path: Path) -> None:
    from services.control_plane.bff.evolution.service import (
        _management_prune_camel_aliases,
        evolution_journal_decision_item,
    )

    # 3a: Single-page Journal with page_size=4 items (4 distinct history items), summary.returned_items=4,
    # missing page_info and missing summary.total_items -> MUST FAIL in CLI and simulated GET
    snap_3a = _positive_snapshot()
    j_items_4 = []
    for d in snap_3a["owner_decisions"][:4]:
        it = evolution_journal_decision_item(dict(d))
        assert it is not None
        j_items_4.append(_management_prune_camel_aliases(it))
    snap_3a["bff_journal"]["data"]["items"] = copy.deepcopy(j_items_4)
    snap_3a["bff_journal"]["data"]["summary"] = {"returned_items": 4, "decision_count": 4}
    snap_3a["bff_journal"].pop("page_info", None)

    rc_3a, out_3a = _run_cli_snapshot(tmp_path, "r11_f3_journal_no_termination_proof", snap_3a)
    assert rc_3a == 1
    assert out_3a["passed"] is False
    assert "pagination_incomplete:bff_journal:page_0_missing_page_info" in out_3a["failures"]
    _assert_links_unverifiable(out_3a)

    http_3a = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_3a),
    )
    assert http_3a["passed"] is False
    assert "pagination_incomplete:bff_journal:page_0_missing_page_info" in http_3a["failures"]
    _assert_links_unverifiable(http_3a)

    # 3b: _make_bff_only_request_snapshot with bff_programs_pages[1].meta.offset = 2 contradicting _request.offset=1 / token="1"
    snap_3b = _make_bff_only_request_snapshot(_positive_snapshot())
    snap_3b["bff_programs_pages"][1]["meta"]["offset"] = 2

    rc_3b, out_3b = _run_cli_snapshot(tmp_path, "r11_f3_prog_meta_offset_mismatch", snap_3b)
    assert rc_3b == 1
    assert out_3b["passed"] is False
    assert "pagination_incomplete:bff_programs:page_1_unexpected_offset:2!=1" in out_3b["failures"]
    _assert_links_unverifiable(out_3b)

    snap_3b_http = _positive_snapshot()
    snap_3b_http["bff_programs_pages"][1]["meta"]["offset"] = 2
    http_3b = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_3b_http),
    )
    assert http_3b["passed"] is False
    assert "pagination_incomplete:bff_programs:page_1_unexpected_offset:2!=1" in http_3b["failures"]
    _assert_links_unverifiable(http_3b)

    # 3c: Positive companion: matching meta.offset on bff_programs_pages and formal terminal page_info on 4-item Journal -> PASSES
    snap_3c = _make_bff_only_request_snapshot(_positive_snapshot())
    snap_3c["bff_programs_pages"][0]["meta"]["offset"] = 0
    snap_3c["bff_programs_pages"][1]["meta"]["offset"] = 1
    snap_3c["bff_journal"]["data"]["items"] = copy.deepcopy(j_items_4)
    snap_3c["bff_journal"]["data"]["summary"] = {
        "total_items": 4,
        "returned_items": 4,
        "decision_count": 4,
    }
    snap_3c["bff_journal"]["page_info"] = {
        "total": 4,
        "page_size": 4,
        "next_page_token": None,
    }
    rc_3c, out_3c = _run_cli_snapshot(tmp_path, "r11_f3_positive", snap_3c)
    assert rc_3c == 0, out_3c["failures"]
    assert out_3c["passed"] is True
    assert out_3c["forbidden_program_links"]["zero_forbidden_links_verified"] is True

    snap_3c_http = _positive_snapshot()
    snap_3c_http["bff_programs_pages"][0]["meta"]["offset"] = 0
    snap_3c_http["bff_programs_pages"][1]["meta"]["offset"] = 1
    snap_3c_http["bff_journal"]["data"]["items"] = copy.deepcopy(j_items_4)
    snap_3c_http["bff_journal"]["data"]["summary"] = {
        "total_items": 4,
        "returned_items": 4,
        "decision_count": 4,
    }
    snap_3c_http["bff_journal"]["page_info"] = {
        "total": 4,
        "page_size": 4,
        "next_page_token": None,
    }
    http_3c = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_3c_http),
    )
    assert http_3c["passed"] is True, http_3c["failures"]
    assert http_3c["forbidden_program_links"]["zero_forbidden_links_verified"] is True


# ---------------------------------------------------------------------------
# 19. Review-round-12 regression checks (Findings 1-3)
# ---------------------------------------------------------------------------


def test_round12_finding1_fresh_evidence_incident_and_journal_latest_at_timestamps(tmp_path: Path) -> None:
    def _iso_utc(dt: datetime) -> str:
        return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    def _fresh_obs(ts: str) -> Dict[str, Any]:
        return {
            "runtime_id": "rt-1",
            "latest_evaluation_id": "eval-1",
            "latest_evaluated_at": ts,
            "latest_governed_threshold_breached": True,
        }

    def _verify_http_at(snap: Mapping[str, Any], obs_clock: Callable[[], datetime]) -> Dict[str, Any]:
        return verifier.verify_http(
            bff_url="http://bff.local",
            evolution_url="http://evolution.local",
            postmortems_url="http://postmortems.local",
            tenant_id=TENANT,
            page_size=4,
            requester=_make_live_http_requester(snap, clock=obs_clock),
            clock=obs_clock,
        )

    def _with_qual_fresh_obs(snap: Mapping[str, Any], ts: str) -> Dict[str, Any]:
        out = copy.deepcopy(dict(snap))
        obs = _fresh_obs(ts)
        out["owner_qualification_pages"][0]["items"][0]["criteria"][3]["observed"] = dict(obs)
        out["bff_qualification_pages"][0]["data"]["items"][0]["criteria"][3]["observed"] = dict(obs)
        return out

    def _with_program_qual_fresh_obs(snap: Mapping[str, Any], ts: str) -> Dict[str, Any]:
        out = copy.deepcopy(dict(snap))
        prog_crit = _criteria(failing=None)
        prog_crit[3]["observed"] = _fresh_obs(ts)
        for prog in (out["owner_programs"][0], out["bff_programs_pages"][0]["items"][0]):
            prog["qualification"] = {
                "policy_version": "2026-11-05.1",
                "evaluated_at": EVAL_AT_STR,
                "decision_id": "dec-qual-1",
                "target_id": "artifact-strat-01",
                "metric_name": "rolling_drawdown_multiple",
                "criteria": copy.deepcopy(prog_crit),
            }
        return out

    cli_obs_dt = verifier._parse_rfc3339(NOW_STR)
    assert cli_obs_dt is not None
    cli_before_ts = _iso_utc(cli_obs_dt - timedelta(seconds=45))
    cli_boundary_ts = _iso_utc(cli_obs_dt)
    cli_after_ts = _iso_utc(cli_obs_dt + timedelta(seconds=1))

    http_obs_dt = datetime(2026, 12, 18, 2, 0, 0, tzinfo=timezone.utc)
    http_clock = lambda: http_obs_dt  # noqa: E731
    http_before_ts = _iso_utc(http_obs_dt - timedelta(seconds=30))
    http_boundary_ts = _iso_utc(http_obs_dt)
    http_after_ts = _iso_utc(http_obs_dt + timedelta(seconds=1))

    # 1a: After-window criteria[3] (fresh_evidence).observed.latest_evaluated_at in both reports -> MUST FAIL
    snap_1a_cli = _with_qual_fresh_obs(_positive_snapshot(), cli_after_ts)
    rc_1a, out_1a = _run_cli_snapshot(tmp_path, "r12_f1_qual_fresh_after", snap_1a_cli)
    assert rc_1a == 1
    assert out_1a["passed"] is False
    assert (
        "window_drift:owner_qualification_dec-qual-1_criteria_3_observed_latest_evaluated_at_after_observation_window"
        in out_1a["failures"]
    )
    assert (
        "window_drift:bff_qualification_dec-qual-1_criteria_3_observed_latest_evaluated_at_after_observation_window"
        in out_1a["failures"]
    )
    _assert_links_unverifiable(out_1a)

    snap_1a_http = _with_qual_fresh_obs(_positive_snapshot(), http_after_ts)
    http_1a = _verify_http_at(snap_1a_http, http_clock)
    assert http_1a["passed"] is False
    assert (
        "window_drift:owner_qualification_dec-qual-1_criteria_3_observed_latest_evaluated_at_after_observation_window"
        in http_1a["failures"]
    )
    assert (
        "window_drift:bff_qualification_dec-qual-1_criteria_3_observed_latest_evaluated_at_after_observation_window"
        in http_1a["failures"]
    )
    _assert_links_unverifiable(http_1a)

    # 1b: After-window fresh_evidence.observed.latest_evaluated_at inside owner/BFF program.qualification.criteria -> MUST FAIL
    snap_1b_cli = _with_program_qual_fresh_obs(_positive_snapshot(), cli_after_ts)
    rc_1b, out_1b = _run_cli_snapshot(tmp_path, "r12_f1_prog_fresh_after", snap_1b_cli)
    assert rc_1b == 1
    assert out_1b["passed"] is False
    assert (
        "window_drift:owner_program_prog-auto-1_qualification_criteria_3_observed_latest_evaluated_at_after_observation_window"
        in out_1b["failures"]
    )
    assert (
        "window_drift:bff_program_prog-auto-1_qualification_criteria_3_observed_latest_evaluated_at_after_observation_window"
        in out_1b["failures"]
    )
    _assert_links_unverifiable(out_1b)

    snap_1b_http = _with_program_qual_fresh_obs(_positive_snapshot(), http_after_ts)
    http_1b = _verify_http_at(snap_1b_http, http_clock)
    assert http_1b["passed"] is False
    assert (
        "window_drift:owner_program_prog-auto-1_qualification_criteria_3_observed_latest_evaluated_at_after_observation_window"
        in http_1b["failures"]
    )
    assert (
        "window_drift:bff_program_prog-auto-1_qualification_criteria_3_observed_latest_evaluated_at_after_observation_window"
        in http_1b["failures"]
    )
    _assert_links_unverifiable(http_1b)

    # 1c: After-window incidents["inc-infra-99"].created_at only -> MUST FAIL
    snap_1c_cli = _positive_snapshot()
    snap_1c_cli["incidents"]["inc-infra-99"]["created_at"] = cli_after_ts
    rc_1c, out_1c = _run_cli_snapshot(tmp_path, "r12_f1_incident_after", snap_1c_cli)
    assert rc_1c == 1
    assert out_1c["passed"] is False
    assert "window_drift:incident_inc-infra-99_created_at_after_observation_window" in out_1c["failures"]
    _assert_links_unverifiable(out_1c)

    snap_1c_http = _positive_snapshot()
    snap_1c_http["incidents"]["inc-infra-99"]["created_at"] = http_after_ts
    http_1c = _verify_http_at(snap_1c_http, http_clock)
    assert http_1c["passed"] is False
    assert "window_drift:incident_inc-infra-99_created_at_after_observation_window" in http_1c["failures"]
    _assert_links_unverifiable(http_1c)

    # 1d: After-window bff_journal.data.summary.latest_at -> MUST FAIL
    snap_1d_cli = _positive_snapshot()
    snap_1d_cli["bff_journal"]["data"]["summary"]["latest_at"] = cli_after_ts
    rc_1d, out_1d = _run_cli_snapshot(tmp_path, "r12_f1_journal_latest_at_after", snap_1d_cli)
    assert rc_1d == 1
    assert out_1d["passed"] is False
    assert "window_drift:bff_journal_summary_latest_at_after_observation_window" in out_1d["failures"]
    _assert_links_unverifiable(out_1d)

    snap_1d_http = _positive_snapshot()
    snap_1d_http["bff_journal"]["data"]["summary"]["latest_at"] = http_after_ts
    http_1d = _verify_http_at(snap_1d_http, http_clock)
    assert http_1d["passed"] is False
    assert "window_drift:bff_journal_summary_latest_at_after_observation_window" in http_1d["failures"]
    _assert_links_unverifiable(http_1d)

    # 1e: Positive companion (before observation window): historical incident created_at, legal post-sweep-start
    # latest_evaluated_at (< observation cutoff), and in-window Journal summary.latest_at -> PASSES
    snap_1e_cli = _with_program_qual_fresh_obs(_with_qual_fresh_obs(_positive_snapshot(), cli_before_ts), cli_before_ts)
    snap_1e_cli["incidents"]["inc-infra-99"]["created_at"] = "2026-12-01T00:00:00Z"
    snap_1e_cli["bff_journal"]["data"]["summary"]["latest_at"] = DEC_CREATED_STR
    rc_1e, out_1e = _run_cli_snapshot(tmp_path, "r12_f1_positive_before", snap_1e_cli)
    assert rc_1e == 0, out_1e["failures"]
    assert out_1e["passed"] is True
    assert out_1e["forbidden_program_links"]["zero_forbidden_links_verified"] is True

    snap_1e_http = _with_program_qual_fresh_obs(_with_qual_fresh_obs(_positive_snapshot(), http_before_ts), http_before_ts)
    snap_1e_http["incidents"]["inc-infra-99"]["created_at"] = "2026-12-01T00:00:00Z"
    snap_1e_http["bff_journal"]["data"]["summary"]["latest_at"] = DEC_CREATED_STR
    http_1e = _verify_http_at(snap_1e_http, http_clock)
    assert http_1e["passed"] is True, http_1e["failures"]
    assert http_1e["forbidden_program_links"]["zero_forbidden_links_verified"] is True

    # 1f: Positive boundary companion (== observation window cutoff across all 4 surfaces) -> PASSES
    snap_1f_cli = _with_program_qual_fresh_obs(
        _with_qual_fresh_obs(_positive_snapshot(), cli_boundary_ts), cli_boundary_ts
    )
    snap_1f_cli["incidents"]["inc-infra-99"]["created_at"] = cli_boundary_ts
    snap_1f_cli["bff_journal"]["data"]["summary"]["latest_at"] = cli_boundary_ts
    rc_1f, out_1f = _run_cli_snapshot(tmp_path, "r12_f1_positive_boundary", snap_1f_cli)
    assert rc_1f == 0, out_1f["failures"]
    assert out_1f["passed"] is True
    assert out_1f["forbidden_program_links"]["zero_forbidden_links_verified"] is True

    snap_1f_http = _with_program_qual_fresh_obs(
        _with_qual_fresh_obs(_positive_snapshot(), http_boundary_ts), http_boundary_ts
    )
    snap_1f_http["incidents"]["inc-infra-99"]["created_at"] = http_boundary_ts
    snap_1f_http["bff_journal"]["data"]["summary"]["latest_at"] = http_boundary_ts
    http_1f = _verify_http_at(snap_1f_http, http_clock)
    assert http_1f["passed"] is True, http_1f["failures"]
    assert http_1f["forbidden_program_links"]["zero_forbidden_links_verified"] is True

    # 1g: Same fixed sample verified at explicit observation clocks before/at/after sample timestamp -> deterministic
    fixed_sample_snap = _with_qual_fresh_obs(_positive_snapshot(), "2026-12-18T03:00:00Z")
    clock_before_sample = lambda: datetime(2026, 12, 18, 2, 0, 0, tzinfo=timezone.utc)  # noqa: E731
    clock_at_sample = lambda: datetime(2026, 12, 18, 3, 0, 0, tzinfo=timezone.utc)  # noqa: E731
    clock_after_sample = lambda: datetime(2026, 12, 18, 4, 0, 0, tzinfo=timezone.utc)  # noqa: E731

    http_1g_before = _verify_http_at(fixed_sample_snap, clock_before_sample)
    assert http_1g_before["passed"] is False
    assert (
        "window_drift:owner_qualification_dec-qual-1_criteria_3_observed_latest_evaluated_at_after_observation_window"
        in http_1g_before["failures"]
    )
    assert (
        "window_drift:bff_qualification_dec-qual-1_criteria_3_observed_latest_evaluated_at_after_observation_window"
        in http_1g_before["failures"]
    )
    _assert_links_unverifiable(http_1g_before)

    http_1g_boundary = _verify_http_at(fixed_sample_snap, clock_at_sample)
    assert http_1g_boundary["passed"] is True, http_1g_boundary["failures"]
    assert http_1g_boundary["forbidden_program_links"]["zero_forbidden_links_verified"] is True

    http_1g_after = _verify_http_at(fixed_sample_snap, clock_after_sample)
    assert http_1g_after["passed"] is True, http_1g_after["failures"]
    assert http_1g_after["forbidden_program_links"]["zero_forbidden_links_verified"] is True


def test_round12_finding2_http_capture_clock_skew_covers_owner_and_final_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_snap = _positive_snapshot()
    probe_req = _make_live_http_requester(base_snap)
    live_now_str = probe_req("bff", "/bff/management/evolution-journal")["meta"]["snapshot_at"]
    base_dt = verifier._parse_rfc3339(live_now_str)
    assert base_dt is not None

    # 2a: Clock advances +601s when evolution GET runs (owner endpoints carry no snapshot_at) -> MUST FAIL
    sim_dt_2a = [base_dt]
    req_2a_inner = _make_live_http_requester(base_snap)
    for page in base_snap["bff_journal"], *base_snap["bff_decisions_pages"]:
        assert "snapshot_at" in page["meta"]

    def _req_2a(kind: str, path: str) -> Any:
        if kind == "evolution":
            sim_dt_2a[0] = base_dt + timedelta(seconds=601)
        return req_2a_inner(kind, path)

    res_2a = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_req_2a,
        clock=lambda: sim_dt_2a[0],
    )
    assert res_2a["passed"] is False
    assert any(f.startswith("window_drift:snapshot_skew_exceeded:") for f in res_2a["failures"])
    assert res_2a["observation_window"]["snapshot_skew_seconds"] is not None
    assert res_2a["observation_window"]["snapshot_skew_seconds"] >= 601.0
    _assert_links_unverifiable(res_2a)

    # 2b: Same +601s clock jump verified via monkeypatched verifier.datetime (default clock=None path) -> MUST FAIL
    sim_dt_2b = [base_dt]

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            dt = sim_dt_2b[0]
            return dt if tz is None else dt.astimezone(tz)

    monkeypatch.setattr(verifier, "datetime", _FakeDatetime)
    req_2b_inner = _make_live_http_requester(base_snap)

    def _req_2b(kind: str, path: str) -> Any:
        if kind == "evolution":
            sim_dt_2b[0] = base_dt + timedelta(seconds=601)
        return req_2b_inner(kind, path)

    res_2b = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_req_2b,
    )
    assert res_2b["passed"] is False
    assert any(f.startswith("window_drift:snapshot_skew_exceeded:") for f in res_2b["failures"])
    assert res_2b["observation_window"]["snapshot_skew_seconds"] >= 601.0
    _assert_links_unverifiable(res_2b)

    # 2c: Clock advances +601s during final incident lookup read -> MUST FAIL
    sim_dt_2c = [base_dt]

    def _req_2c(kind: str, path: str) -> Any:
        if path.startswith("/api/v1/incidents/"):
            sim_dt_2c[0] = base_dt + timedelta(seconds=601)
        return req_2b_inner(kind, path)

    res_2c = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_req_2c,
        clock=lambda: sim_dt_2c[0],
    )
    assert res_2c["passed"] is False
    assert any(f.startswith("window_drift:snapshot_skew_exceeded:") for f in res_2c["failures"])
    _assert_links_unverifiable(res_2c)

    # 2d: Positive companion: +10s advance during evolution GET stays within 300s limit -> PASSES
    sim_dt_2d = [base_dt]

    def _req_2d(kind: str, path: str) -> Any:
        if kind == "evolution":
            sim_dt_2d[0] = base_dt + timedelta(seconds=10)
        return req_2b_inner(kind, path)

    res_2d = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_req_2d,
        clock=lambda: sim_dt_2d[0],
    )
    assert res_2d["passed"] is True, res_2d["failures"]
    assert res_2d["observation_window"]["snapshot_skew_seconds"] == 10.0
    assert res_2d["forbidden_program_links"]["zero_forbidden_links_verified"] is True


def test_round12_finding3_cross_page_duplicate_journal_item_rejected(tmp_path: Path) -> None:
    from services.control_plane.bff.evolution.service import (
        _management_prune_camel_aliases,
        evolution_journal_postmortem_item,
        evolution_journal_summary,
    )

    pm_items: List[Dict[str, Any]] = []
    for idx in range(1, 6):
        pm_raw = {
            "postmortem_id": f"pm-pub-{idx}",
            "tenant_id": TENANT,
            "status": "published",
            "title": f"Published Postmortem {idx}",
            "created_at": DEC_CREATED_STR,
            "published_at": DEC_CREATED_STR,
        }
        j_it = evolution_journal_postmortem_item(pm_raw)
        assert j_it is not None
        pm_items.append(_management_prune_camel_aliases(j_it))

    base_snap = _positive_snapshot()
    global_counts = copy.deepcopy(base_snap["bff_journal"]["data"]["auto_proposal_counts"])
    base_meta = copy.deepcopy(base_snap["bff_journal"]["meta"])

    def _build_two_page_journal(page1_items: List[Dict[str, Any]], snap_at: str) -> List[Dict[str, Any]]:
        meta_copy = copy.deepcopy(base_meta)
        meta_copy["snapshot_at"] = snap_at
        return [
            {
                "data": {
                    "id": "management_evolution_journal",
                    "items": copy.deepcopy(pm_items[:4]),
                    "summary": evolution_journal_summary(pm_items, 4),
                    "auto_proposal_counts": copy.deepcopy(global_counts),
                },
                "page_info": {"total": 5, "page_size": 4, "next_page_token": "4"},
                "meta": copy.deepcopy(meta_copy),
            },
            {
                "data": {
                    "id": "management_evolution_journal",
                    "items": copy.deepcopy(page1_items),
                    "summary": evolution_journal_summary(pm_items, len(page1_items)),
                    "auto_proposal_counts": copy.deepcopy(global_counts),
                },
                "page_info": {"total": 5, "page_size": 4, "next_page_token": None},
                "meta": copy.deepcopy(meta_copy),
            },
        ]

    def _make_journal_http_requester(snap: Mapping[str, Any], j_pages: List[Dict[str, Any]]):
        snap_for_req = copy.deepcopy(dict(snap))
        snap_for_req.setdefault("bff_journal", copy.deepcopy(base_snap["bff_journal"]))
        base_req = _make_live_http_requester(snap_for_req)
        live_now = base_req("bff", "/bff/management/evolution-journal")["meta"]["snapshot_at"]
        live_pages = copy.deepcopy(j_pages)
        for lp in live_pages:
            lp["meta"]["snapshot_at"] = live_now

        def _req(kind: str, path: str) -> Any:
            parsed = urlparse(path)
            if kind == "bff" and parsed.path == "/bff/management/evolution-journal":
                qs = parse_qs(parsed.query)
                idx = 1 if qs.get("page_token") == ["4"] else 0
                return live_pages[idx]
            return base_req(kind, path)

        return _req

    # 3a: Positive companion: 5 distinct published postmortems across 2 pages (4+1) + legal raw decision duplicate -> PASSES
    snap_3a = _positive_snapshot()
    snap_3a["owner_decisions"].append(copy.deepcopy(snap_3a["owner_decisions"][0]))
    snap_3a.pop("bff_journal", None)
    pages_3a = _build_two_page_journal(pm_items[4:], NOW_STR)
    snap_3a["bff_journal_pages"] = pages_3a

    rc_3a, out_3a = _run_cli_snapshot(tmp_path, "r12_f3_positive_two_page_journal", snap_3a)
    assert rc_3a == 0, out_3a["failures"]
    assert out_3a["passed"] is True
    assert out_3a["decisions"]["duplicates_removed"] == 1
    assert out_3a["journal_recount"]["recounted"]["total"] == 7
    assert out_3a["journal_recount"]["recounted"]["postmortem_draft"] == 3
    assert out_3a["forbidden_program_links"]["zero_forbidden_links_verified"] is True

    http_3a = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_journal_http_requester(snap_3a, pages_3a),
    )
    assert http_3a["passed"] is True, http_3a["failures"]
    assert http_3a["decisions"]["duplicates_removed"] == 1
    assert http_3a["journal_recount"]["recounted"]["total"] == 7
    assert http_3a["forbidden_program_links"]["zero_forbidden_links_verified"] is True

    # 3b: Negative repro: replace page 2 sole item with page 1 first item (4 unique journal_ids, total=5) -> MUST FAIL
    snap_3b = _positive_snapshot()
    snap_3b.pop("bff_journal", None)
    pages_3b = _build_two_page_journal([pm_items[0]], NOW_STR)
    snap_3b["bff_journal_pages"] = pages_3b

    rc_3b, out_3b = _run_cli_snapshot(tmp_path, "r12_f3_cross_page_dup_journal", snap_3b)
    assert rc_3b == 1
    assert out_3b["passed"] is False
    assert (
        "pagination_incomplete:bff_journal:duplicate_journal_item_across_pages:postmortem:pm-pub-1"
        in out_3b["failures"]
    )
    assert "pagination_incomplete:bff_journal:unique_items_lt_total:4<5" in out_3b["failures"]
    _assert_links_unverifiable(out_3b)

    http_3b = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_journal_http_requester(snap_3b, pages_3b),
    )
    assert http_3b["passed"] is False
    assert (
        "pagination_incomplete:bff_journal:duplicate_journal_item_across_pages:postmortem:pm-pub-1"
        in http_3b["failures"]
    )
    assert "pagination_incomplete:bff_journal:unique_items_lt_total:4<5" in http_3b["failures"]
    _assert_links_unverifiable(http_3b)

    # 3c: Same-page duplicate and tampered journal_id with duplicate (entry_type, source_id) -> MUST FAIL
    snap_3c_same = _positive_snapshot()
    snap_3c_same["bff_journal"]["data"]["items"] = [copy.deepcopy(pm_items[0]), copy.deepcopy(pm_items[0])]
    snap_3c_same["bff_journal"]["data"]["summary"] = evolution_journal_summary(pm_items[:2], 2)
    snap_3c_same["bff_journal"]["page_info"] = {"total": 2, "page_size": 4, "next_page_token": None}
    res_3c_same = verifier.verify_snapshot(snap_3c_same)
    assert res_3c_same["passed"] is False
    assert "malformed_source:bff_journal:duplicate_journal_item:postmortem:pm-pub-1" in res_3c_same["failures"]
    assert "pagination_incomplete:bff_journal:unique_items_lt_total:1<2" in res_3c_same["failures"]
    _assert_links_unverifiable(res_3c_same)

    tampered_dup = copy.deepcopy(pm_items[0])
    tampered_dup["id"] = "postmortem:pm-fake-5"
    tampered_dup["journal_id"] = "postmortem:pm-fake-5"
    snap_3c_tamper = _positive_snapshot()
    snap_3c_tamper.pop("bff_journal", None)
    snap_3c_tamper["bff_journal_pages"] = _build_two_page_journal([tampered_dup], NOW_STR)
    res_3c_tamper = verifier.verify_snapshot(snap_3c_tamper)
    assert res_3c_tamper["passed"] is False
    assert (
        "pagination_incomplete:bff_journal:duplicate_journal_item_across_pages:postmortem:pm-pub-1"
        in res_3c_tamper["failures"]
    )
    _assert_links_unverifiable(res_3c_tamper)


# ---------------------------------------------------------------------------
# 21. Review-round-13 checks (Findings 1-2: missing/null link evidence)
# ---------------------------------------------------------------------------


def test_round13_finding1_missing_or_null_threshold_snapshots_fail_closed(tmp_path: Path) -> None:
    # 1a: Exact Codex repro - remove threshold_snapshots on dec-approved-8 in owner+BFF (linked by prog-manual-2)
    snap_1a = _positive_snapshot()
    for dec in (snap_1a["owner_decisions"][-1], snap_1a["bff_decisions_pages"][1]["items"][-1]):
        dec.pop("threshold_snapshots", None)

    rc_1a, out_1a = _run_cli_snapshot(tmp_path, "r13_f1_missing_threshold_snapshots", snap_1a)
    assert rc_1a == 1
    assert out_1a["passed"] is False
    assert "malformed_decision:owner:dec-approved-8:missing_threshold_snapshots" in out_1a["failures"]
    assert "malformed_decision:bff:dec-approved-8:missing_threshold_snapshots" in out_1a["failures"]
    _assert_links_unverifiable(out_1a)

    http_both_1a = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_1a),
    )
    assert http_both_1a["passed"] is False
    assert http_both_1a["source_mode"] == "owner_and_bff_http"
    assert "malformed_decision:owner:dec-approved-8:missing_threshold_snapshots" in http_both_1a["failures"]
    assert "malformed_decision:bff:dec-approved-8:missing_threshold_snapshots" in http_both_1a["failures"]
    _assert_links_unverifiable(http_both_1a)

    http_bff_1a = verifier.verify_http(
        bff_url="http://bff.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_1a),
    )
    assert http_bff_1a["passed"] is False
    assert http_bff_1a["source_mode"] == "bff_http"
    assert "malformed_decision:bff:dec-approved-8:missing_threshold_snapshots" in http_bff_1a["failures"]
    _assert_links_unverifiable(http_bff_1a)

    # 1b: Exact Codex repro - threshold_snapshots=None on dec-approved-8 in owner+BFF
    snap_1b = _positive_snapshot()
    for dec in (snap_1b["owner_decisions"][-1], snap_1b["bff_decisions_pages"][1]["items"][-1]):
        dec["threshold_snapshots"] = None

    rc_1b, out_1b = _run_cli_snapshot(tmp_path, "r13_f1_null_threshold_snapshots", snap_1b)
    assert rc_1b == 1
    assert out_1b["passed"] is False
    assert "malformed_decision:owner:dec-approved-8:threshold_snapshots_null" in out_1b["failures"]
    assert "malformed_decision:bff:dec-approved-8:threshold_snapshots_null" in out_1b["failures"]
    _assert_links_unverifiable(out_1b)

    http_both_1b = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_1b),
    )
    assert http_both_1b["passed"] is False
    assert "malformed_decision:owner:dec-approved-8:threshold_snapshots_null" in http_both_1b["failures"]
    assert "malformed_decision:bff:dec-approved-8:threshold_snapshots_null" in http_both_1b["failures"]
    _assert_links_unverifiable(http_both_1b)

    http_bff_1b = verifier.verify_http(
        bff_url="http://bff.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_1b),
    )
    assert http_bff_1b["passed"] is False
    assert "malformed_decision:bff:dec-approved-8:threshold_snapshots_null" in http_bff_1b["failures"]
    _assert_links_unverifiable(http_bff_1b)

    # 1c: Pre-normalization single-source / duplicate / journal-embedded checks
    # (i) owner=[] vs BFF=None -> both field_differs and threshold_snapshots_null
    snap_1c_i = _positive_snapshot()
    snap_1c_i["owner_decisions"][-1]["threshold_snapshots"] = []
    snap_1c_i["bff_decisions_pages"][1]["items"][-1]["threshold_snapshots"] = None
    res_1c_i = verifier.verify_snapshot(snap_1c_i)
    assert res_1c_i["passed"] is False
    assert "owner_bff_mismatch:decisions:field_differs:dec-approved-8" in res_1c_i["failures"]
    assert "malformed_decision:bff:dec-approved-8:threshold_snapshots_null" in res_1c_i["failures"]
    _assert_links_unverifiable(res_1c_i)

    # (ii) duplicate raw owner decision where second copy has threshold_snapshots=None
    snap_1c_ii = _positive_snapshot()
    dup_dec = copy.deepcopy(snap_1c_ii["owner_decisions"][-1])
    dup_dec["threshold_snapshots"] = None
    snap_1c_ii["owner_decisions"].append(dup_dec)
    res_1c_ii = verifier.verify_snapshot(snap_1c_ii)
    assert res_1c_ii["passed"] is False
    assert "conflicting_duplicate_decision:owner:dec-approved-8" in res_1c_ii["failures"]
    assert "malformed_decision:owner:dec-approved-8:threshold_snapshots_null" in res_1c_ii["failures"]
    _assert_links_unverifiable(res_1c_ii)

    # (iii) journal embedded dec-approved-8 with threshold_snapshots=None
    from services.control_plane.bff.evolution.service import (
        _management_prune_camel_aliases,
        evolution_journal_decision_item,
    )

    snap_1c_iii = _positive_snapshot()
    dec_copy = copy.deepcopy(snap_1c_iii["owner_decisions"][-1])
    dec_copy["threshold_snapshots"] = None
    j_item = evolution_journal_decision_item(dec_copy)
    assert j_item is not None
    snap_1c_iii["bff_journal"]["data"]["items"] = [_management_prune_camel_aliases(j_item)]
    snap_1c_iii["bff_journal"]["data"]["summary"] = {
        "total_items": 1,
        "returned_items": 1,
        "decision_count": 1,
    }
    snap_1c_iii["bff_journal"]["page_info"] = {
        "total": 1,
        "page_size": 4,
        "next_page_token": None,
    }
    res_1c_iii = verifier.verify_snapshot(snap_1c_iii)
    assert res_1c_iii["passed"] is False
    assert any(
        f.startswith("malformed_decision:bff_journal_") and f.endswith(":dec-approved-8:threshold_snapshots_null")
        for f in res_1c_iii["failures"]
    )
    _assert_links_unverifiable(res_1c_iii)

    # 1d: Positive companion - legal explicit threshold_snapshots=[] on dec-approved-8 passes CLI & both HTTP modes
    snap_1d = _positive_snapshot()
    for dec in (snap_1d["owner_decisions"][-1], snap_1d["bff_decisions_pages"][1]["items"][-1]):
        dec["threshold_snapshots"] = []

    rc_1d, out_1d = _run_cli_snapshot(tmp_path, "r13_f1_legal_empty_threshold_snapshots", snap_1d)
    assert rc_1d == 0, out_1d["failures"]
    assert out_1d["passed"] is True
    assert out_1d["failures"] == []
    assert out_1d["forbidden_program_links"]["zero_forbidden_links_verified"] is True
    assert out_1d["forbidden_program_links"]["unqualified_linked_count"] == 0
    assert out_1d["forbidden_program_links"]["incident_followup_linked_count"] == 0
    assert out_1d["forbidden_program_links"]["incident_severity_linked_count"] == 0

    http_both_1d = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_1d),
    )
    assert http_both_1d["passed"] is True, http_both_1d["failures"]
    assert http_both_1d["forbidden_program_links"]["zero_forbidden_links_verified"] is True
    assert http_both_1d["forbidden_program_links"]["unqualified_linked_count"] == 0
    assert http_both_1d["forbidden_program_links"]["incident_followup_linked_count"] == 0
    assert http_both_1d["forbidden_program_links"]["incident_severity_linked_count"] == 0

    http_bff_1d = verifier.verify_http(
        bff_url="http://bff.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_1d),
    )
    assert http_bff_1d["passed"] is True, http_bff_1d["failures"]
    assert http_bff_1d["forbidden_program_links"]["zero_forbidden_links_verified"] is True


def test_round13_finding2_null_or_missing_source_decision_ids_fail_closed(tmp_path: Path) -> None:
    # 2a: Exact Codex repro - explicit source_decision_ids=None on prog-manual-2 in owner+BFF
    snap_2a = _positive_snapshot()
    for prog in (snap_2a["owner_programs"][1], snap_2a["bff_programs_pages"][1]["items"][0]):
        prog["source_decision_ids"] = None

    rc_2a, out_2a = _run_cli_snapshot(tmp_path, "r13_f2_null_source_decision_ids", snap_2a)
    assert rc_2a == 1
    assert out_2a["passed"] is False
    assert "malformed_program_link:owner:prog-manual-2:source_decision_ids_null" in out_2a["failures"]
    assert "malformed_program_link:bff:prog-manual-2:source_decision_ids_null" in out_2a["failures"]
    _assert_links_unverifiable(out_2a)

    http_both_2a = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_2a),
    )
    assert http_both_2a["passed"] is False
    assert http_both_2a["source_mode"] == "owner_and_bff_http"
    assert "malformed_program_link:owner:prog-manual-2:source_decision_ids_null" in http_both_2a["failures"]
    assert "malformed_program_link:bff:prog-manual-2:source_decision_ids_null" in http_both_2a["failures"]
    _assert_links_unverifiable(http_both_2a)

    http_bff_2a = verifier.verify_http(
        bff_url="http://bff.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_2a),
    )
    assert http_bff_2a["passed"] is False
    assert http_bff_2a["source_mode"] == "bff_http"
    assert "malformed_program_link:bff:prog-manual-2:source_decision_ids_null" in http_bff_2a["failures"]
    _assert_links_unverifiable(http_bff_2a)

    # 2b: Delete source_decision_ids on prog-manual-2 in owner+BFF
    snap_2b = _positive_snapshot()
    for prog in (snap_2b["owner_programs"][1], snap_2b["bff_programs_pages"][1]["items"][0]):
        prog.pop("source_decision_ids", None)

    rc_2b, out_2b = _run_cli_snapshot(tmp_path, "r13_f2_missing_source_decision_ids", snap_2b)
    assert rc_2b == 1
    assert out_2b["passed"] is False
    assert "malformed_program_link:owner:prog-manual-2:missing_source_decision_ids" in out_2b["failures"]
    assert "malformed_program_link:bff:prog-manual-2:missing_source_decision_ids" in out_2b["failures"]
    _assert_links_unverifiable(out_2b)

    http_both_2b = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_2b),
    )
    assert http_both_2b["passed"] is False
    assert "malformed_program_link:owner:prog-manual-2:missing_source_decision_ids" in http_both_2b["failures"]
    assert "malformed_program_link:bff:prog-manual-2:missing_source_decision_ids" in http_both_2b["failures"]
    _assert_links_unverifiable(http_both_2b)

    http_bff_2b = verifier.verify_http(
        bff_url="http://bff.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_2b),
    )
    assert http_bff_2b["passed"] is False
    assert "malformed_program_link:bff:prog-manual-2:missing_source_decision_ids" in http_bff_2b["failures"]
    _assert_links_unverifiable(http_bff_2b)

    # 2c: Pre-normalization single-source, camelCase alias null, and conflicting aliases
    # (i) owner=[] vs BFF=None -> field_differs + source_decision_ids_null
    snap_2c_i = _positive_snapshot()
    snap_2c_i["owner_programs"][1]["source_decision_ids"] = []
    snap_2c_i["bff_programs_pages"][1]["items"][0]["source_decision_ids"] = None
    res_2c_i = verifier.verify_snapshot(snap_2c_i)
    assert res_2c_i["passed"] is False
    assert "owner_bff_mismatch:programs:field_differs:prog-manual-2" in res_2c_i["failures"]
    assert "malformed_program_link:bff:prog-manual-2:source_decision_ids_null" in res_2c_i["failures"]
    _assert_links_unverifiable(res_2c_i)

    # (ii) sourceDecisionIds=None
    snap_2c_ii = _positive_snapshot()
    for prog in (snap_2c_ii["owner_programs"][1], snap_2c_ii["bff_programs_pages"][1]["items"][0]):
        prog.pop("source_decision_ids", None)
        prog["sourceDecisionIds"] = None
    res_2c_ii = verifier.verify_snapshot(snap_2c_ii)
    assert res_2c_ii["passed"] is False
    assert "malformed_program_link:owner:prog-manual-2:sourceDecisionIds_null" in res_2c_ii["failures"]
    assert "malformed_program_link:bff:prog-manual-2:sourceDecisionIds_null" in res_2c_ii["failures"]
    _assert_links_unverifiable(res_2c_ii)

    # (iii) conflicting source_decision_ids=[] vs sourceDecisionIds=["dec-approved-8"]
    snap_2c_iii = _positive_snapshot()
    for prog in (snap_2c_iii["owner_programs"][1], snap_2c_iii["bff_programs_pages"][1]["items"][0]):
        prog["source_decision_ids"] = []
        prog["sourceDecisionIds"] = ["dec-approved-8"]
    res_2c_iii = verifier.verify_snapshot(snap_2c_iii)
    assert res_2c_iii["passed"] is False
    assert "malformed_program_link:owner:prog-manual-2:conflicting_source_decision_ids" in res_2c_iii["failures"]
    assert "malformed_program_link:bff:prog-manual-2:conflicting_source_decision_ids" in res_2c_iii["failures"]
    _assert_links_unverifiable(res_2c_iii)

    # 2d: Positive companion - legal explicit source_decision_ids=[] on prog-manual-2 passes CLI & both HTTP modes
    snap_2d = _positive_snapshot()
    for prog in (snap_2d["owner_programs"][1], snap_2d["bff_programs_pages"][1]["items"][0]):
        prog["source_decision_ids"] = []

    rc_2d, out_2d = _run_cli_snapshot(tmp_path, "r13_f2_legal_empty_source_decision_ids", snap_2d)
    assert rc_2d == 0, out_2d["failures"]
    assert out_2d["passed"] is True
    assert out_2d["failures"] == []
    assert out_2d["forbidden_program_links"]["zero_forbidden_links_verified"] is True
    assert out_2d["forbidden_program_links"]["unqualified_linked_count"] == 0
    assert out_2d["forbidden_program_links"]["incident_followup_linked_count"] == 0
    assert out_2d["forbidden_program_links"]["incident_severity_linked_count"] == 0

    http_both_2d = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_2d),
    )
    assert http_both_2d["passed"] is True, http_both_2d["failures"]
    assert http_both_2d["forbidden_program_links"]["zero_forbidden_links_verified"] is True
    assert http_both_2d["forbidden_program_links"]["unqualified_linked_count"] == 0
    assert http_both_2d["forbidden_program_links"]["incident_followup_linked_count"] == 0
    assert http_both_2d["forbidden_program_links"]["incident_severity_linked_count"] == 0

    http_bff_2d = verifier.verify_http(
        bff_url="http://bff.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_live_http_requester(snap_2d),
    )
    assert http_bff_2d["passed"] is True, http_bff_2d["failures"]
    assert http_bff_2d["forbidden_program_links"]["zero_forbidden_links_verified"] is True


# ---------------------------------------------------------------------------
# 22. Review-round-14 checks (Findings 1-2: meta/surface staleness & journal aggregate unavailable)
# ---------------------------------------------------------------------------


def _make_fixed_clock_snapshot_requester(
    snap: Mapping[str, Any],
    *,
    overrides: Optional[Mapping[str, Any]] = None,
):
    snap_copy = copy.deepcopy(dict(snap))
    ov = dict(overrides or {})

    def _requester(kind: str, path: str) -> Any:
        parsed = urlparse(path)
        qs = parse_qs(parsed.query)
        if parsed.path in ov:
            val = ov[parsed.path]
            return val(kind, path) if callable(val) else copy.deepcopy(val)
        if kind == "bff":
            if parsed.path == "/bff/management/evolution-journal":
                if "bff_journal_pages" in snap_copy and snap_copy["bff_journal_pages"] is not None:
                    j_pages = snap_copy["bff_journal_pages"]
                    tok = qs.get("page_token", [None])[0]
                    if not tok:
                        return copy.deepcopy(j_pages[0])
                    for p_idx, page in enumerate(j_pages[:-1]):
                        if str((page.get("page_info") or {}).get("next_page_token") or "") == tok:
                            return copy.deepcopy(j_pages[p_idx + 1])
                    if tok.isdigit() and int(tok) < len(j_pages):
                        return copy.deepcopy(j_pages[int(tok)])
                    raise AssertionError(f"unexpected journal page_token: {tok}")
                return copy.deepcopy(snap_copy["bff_journal"])
            if parsed.path == "/api/v1/evolution-decisions":
                idx = 1 if qs.get("page_token") == ["4"] else 0
                return copy.deepcopy(snap_copy["bff_decisions_pages"][idx])
            if parsed.path == "/bff/management/evolution-qualification":
                offset = int(qs.get("offset", ["0"])[0])
                idx = 1 if offset >= 3 else 0
                return copy.deepcopy(snap_copy["bff_qualification_pages"][idx])
            if parsed.path == "/bff/evolution-programs":
                idx = 1 if qs.get("page_token") == ["1"] else 0
                return copy.deepcopy(snap_copy["bff_programs_pages"][idx])
            if parsed.path == "/api/v1/postmortems":
                idx = 1 if qs.get("page_token") == ["2"] else 0
                return copy.deepcopy(snap_copy["postmortem_drafts_pages"][idx])
            if parsed.path == "/api/v1/personas":
                return {"data": []}
            if parsed.path == "/api/v1/incidents/inc-infra-99":
                return {"data": copy.deepcopy(snap_copy["incidents"]["inc-infra-99"])}
        elif kind == "evolution":
            if parsed.path == "/api/evolution/proposals":
                return copy.deepcopy(snap_copy["owner_decisions"])
            if parsed.path == "/api/evolution/program-qualification":
                offset = int(qs.get("offset", ["0"])[0])
                idx = 1 if offset >= 3 else 0
                return copy.deepcopy(snap_copy["owner_qualification_pages"][idx])
            if parsed.path == "/api/evolution/programs":
                return copy.deepcopy(snap_copy["owner_programs"])
        elif kind == "postmortems":
            if parsed.path == "/api/postmortems":
                idx = 1 if qs.get("page_token") == ["2"] else 0
                return copy.deepcopy(snap_copy["owner_postmortem_drafts_pages"][idx])
        raise AssertionError(f"unexpected request: {kind} {path}")

    return _requester


def _build_real_postmortem_router_client(staleness_fn):
    class _Ident:
        operator_id = "viewer-1"
        roles = {"viewer"}
        claims = {"tenant_id": TENANT}

    draft_rows = {
        "pm-draft-1": {"postmortem_id": "pm-draft-1", "tenant_id": TENANT, "status": "draft"},
        "pm-draft-2": {"postmortem_id": "pm-draft-2", "tenant_id": TENANT, "status": "draft"},
        "pm-draft-3": {"postmortem_id": "pm-draft-3", "tenant_id": TENANT, "status": "draft"},
    }
    ports = create_in_memory_read_surface_ports(
        lifecycle_telemetry_governance_kwargs={"postmortems": draft_rows},
    )
    orig_ltg_ds = ports.lifecycle_telemetry_governance.dataset_source
    ports.lifecycle_telemetry_governance.dataset_source = (  # type: ignore[method-assign]
        lambda ds="incidents": "in_memory" if ds == "postmortems" else orig_ltg_ds(ds)
    )
    pm_app = FastAPI()
    pm_app.include_router(
        create_postmortem_router(
            read_surface=ports,
            extract_identity=lambda authorization=None: _Ident(),
            meta_staleness=staleness_fn,
        )
    )
    return TestClient(pm_app)


def _fetch_real_pm_draft_pages(
    pm_client: TestClient,
    *,
    page_size: int = 2,
    include_request: bool = True,
) -> List[Dict[str, Any]]:
    pages: List[Dict[str, Any]] = []
    token: Optional[str] = None
    for _ in range(10):
        query = f"/api/v1/postmortems?status=draft&page_size={page_size}"
        if token is not None:
            query += f"&page_token={token}"
        resp = pm_client.get(query)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        if include_request:
            body["_request"] = {
                "page_token": token,
                "offset": 0 if token is None else int(token),
                "page_size": page_size,
            }
        pages.append(body)
        next_tok = (body.get("page_info") or {}).get("next_page_token")
        if not next_tok:
            break
        token = str(next_tok)
    return pages


def test_round14_finding1_staleness_last_known_at_validated_against_window(tmp_path: Path) -> None:
    fixed_now = datetime(2026, 12, 14, 2, 0, 0, tzinfo=timezone.utc)
    fixed_clock = lambda: fixed_now  # noqa: E731

    # 1a & 1b: Exact Codex repro - real create_postmortem_router draft pages with
    # served_from="cache" and stale (2026-08-30) or future (2027-01-01) last_known_at
    for bad_label, bad_ts in (
        ("stale_past", "2026-08-30T00:00:00Z"),
        ("future_drift", "2027-01-01T00:00:00Z"),
    ):
        pm_client = _build_real_postmortem_router_client(
            lambda ts=bad_ts: {"served_from": "cache", "last_known_at": ts}
        )
        snap_bff = _make_bff_only_request_snapshot(_positive_snapshot())
        snap_bff["postmortem_drafts_pages"] = _fetch_real_pm_draft_pages(
            pm_client, page_size=2, include_request=True
        )

        rc_cli, out_cli = _run_cli_snapshot(tmp_path, f"r14_f1_pm_{bad_label}", snap_bff)
        assert rc_cli == 1
        assert out_cli["passed"] is False
        assert any(f.startswith("window_drift:snapshot_skew_exceeded:") for f in out_cli["failures"])
        assert out_cli["observation_window"]["snapshot_skew_seconds"] > 300
        _assert_links_unverifiable(out_cli)

        def _pm_override(_kind: str, path: str, client=pm_client) -> Any:
            resp = client.get(path)
            assert resp.status_code == 200, resp.text
            return resp.json()

        http_bff = verifier.verify_http(
            bff_url="http://bff.local",
            tenant_id=TENANT,
            page_size=4,
            requester=_make_fixed_clock_snapshot_requester(
                _positive_snapshot(),
                overrides={"/api/v1/postmortems": _pm_override},
            ),
            clock=fixed_clock,
        )
        assert http_bff["passed"] is False
        assert http_bff["source_mode"] == "bff_http"
        assert any(f.startswith("window_drift:snapshot_skew_exceeded:") for f in http_bff["failures"])
        _assert_links_unverifiable(http_bff)

        http_both = verifier.verify_http(
            bff_url="http://bff.local",
            evolution_url="http://evolution.local",
            postmortems_url="http://postmortems.local",
            tenant_id=TENANT,
            page_size=4,
            requester=_make_fixed_clock_snapshot_requester(
                _positive_snapshot(),
                overrides={"/api/v1/postmortems": _pm_override},
            ),
            clock=fixed_clock,
        )
        assert http_both["passed"] is False
        assert http_both["source_mode"] == "owner_and_bff_http"
        assert any(f.startswith("window_drift:snapshot_skew_exceeded:") for f in http_both["failures"])
        _assert_links_unverifiable(http_both)

    # 1c: Exact Codex repro - bff_programs_pages[1].meta.surfaces.evolution_programs
    # degraded/local_snapshot with old staleness.last_known_at
    snap_prog_stale = _make_bff_only_request_snapshot(_positive_snapshot())
    snap_prog_stale["bff_programs_pages"][1]["meta"]["surfaces"]["evolution_programs"] = {
        "status": "degraded",
        "source": "local_snapshot",
        "staleness": {
            "served_from": "local_snapshot",
            "last_known_at": "2026-08-30T00:00:00Z",
        },
    }
    rc_ps, out_ps = _run_cli_snapshot(tmp_path, "r14_f1_prog_surface_stale", snap_prog_stale)
    assert rc_ps == 1
    assert out_ps["passed"] is False
    assert any(f.startswith("window_drift:snapshot_skew_exceeded:") for f in out_ps["failures"])
    _assert_links_unverifiable(out_ps)

    snap_prog_full = _positive_snapshot()
    snap_prog_full["bff_programs_pages"][1]["meta"]["surfaces"]["evolution_programs"] = {
        "status": "degraded",
        "source": "local_snapshot",
        "staleness": {
            "served_from": "local_snapshot",
            "last_known_at": "2026-08-30T00:00:00Z",
        },
    }
    http_ps_bff = verifier.verify_http(
        bff_url="http://bff.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_fixed_clock_snapshot_requester(snap_prog_full),
        clock=fixed_clock,
    )
    assert http_ps_bff["passed"] is False
    assert any(f.startswith("window_drift:snapshot_skew_exceeded:") for f in http_ps_bff["failures"])
    _assert_links_unverifiable(http_ps_bff)

    http_ps_both = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_fixed_clock_snapshot_requester(snap_prog_full),
        clock=fixed_clock,
    )
    assert http_ps_both["passed"] is False
    assert any(f.startswith("window_drift:snapshot_skew_exceeded:") for f in http_ps_both["failures"])
    _assert_links_unverifiable(http_ps_both)

    # Malformed staleness & invalid/empty last_known_at must fail closed
    for bad_label, bad_staleness, expected_failure in (
        (
            "non_object",
            "stale",
            "window_drift:invalid_timestamp:bff_programs[1].meta.surfaces.evolution_programs.staleness",
        ),
        (
            "invalid_ts",
            {"served_from": "local_snapshot", "last_known_at": "not-a-timestamp"},
            "window_drift:invalid_timestamp:bff_programs[1].meta.surfaces.evolution_programs.staleness.last_known_at",
        ),
        (
            "blank_ts",
            {"served_from": "local_snapshot", "last_known_at": ""},
            "window_drift:invalid_timestamp:bff_programs[1].meta.surfaces.evolution_programs.staleness.last_known_at",
        ),
    ):
        snap_bad = _positive_snapshot()
        snap_bad["bff_programs_pages"][1]["meta"]["surfaces"]["evolution_programs"] = {
            "status": "degraded",
            "source": "local_snapshot",
            "staleness": bad_staleness,
        }
        res_bad = verifier.verify_snapshot(snap_bad)
        assert res_bad["passed"] is False, bad_label
        assert expected_failure in res_bad["failures"], (bad_label, res_bad["failures"])
        _assert_links_unverifiable(res_bad)

    # 1d: Positive companions
    # (i) Real create_postmortem_router draft pages with null staleness -> PASSES
    pm_fresh_client = _build_real_postmortem_router_client(lambda: None)
    snap_fresh = _make_bff_only_request_snapshot(_positive_snapshot())
    snap_fresh["postmortem_drafts_pages"] = _fetch_real_pm_draft_pages(
        pm_fresh_client, page_size=2, include_request=True
    )
    rc_fresh, out_fresh = _run_cli_snapshot(tmp_path, "r14_f1_pm_null_staleness", snap_fresh)
    assert rc_fresh == 0, out_fresh["failures"]
    assert out_fresh["passed"] is True
    assert out_fresh["forbidden_program_links"]["zero_forbidden_links_verified"] is True

    # (ii) In-window staleness.last_known_at (30s skew <= 300s) + irrelevant surface old staleness -> PASSES
    in_window_ts = "2026-12-14T01:59:30Z"
    pm_inwin_client = _build_real_postmortem_router_client(
        lambda: {"served_from": "cache", "last_known_at": in_window_ts}
    )
    snap_inwin_bff = _make_bff_only_request_snapshot(_positive_snapshot())
    snap_inwin_bff["postmortem_drafts_pages"] = _fetch_real_pm_draft_pages(
        pm_inwin_client, page_size=2, include_request=True
    )
    snap_inwin_bff["bff_programs_pages"][1]["meta"]["surfaces"]["evolution_programs"] = {
        "status": "degraded",
        "source": "local_snapshot",
        "staleness": {
            "served_from": "local_snapshot",
            "last_known_at": in_window_ts,
        },
    }
    snap_inwin_bff["bff_journal"]["meta"]["surfaces"]["freeze_orders"] = {
        "status": "degraded",
        "source": "local_snapshot",
        "staleness": {
            "served_from": "local_snapshot",
            "last_known_at": "2026-08-30T00:00:00Z",
        },
    }
    rc_inwin, out_inwin = _run_cli_snapshot(tmp_path, "r14_f1_in_window_staleness", snap_inwin_bff)
    assert rc_inwin == 0, out_inwin["failures"]
    assert out_inwin["passed"] is True
    assert out_inwin["observation_window"]["snapshot_skew_seconds"] == 30.0
    assert out_inwin["forbidden_program_links"]["zero_forbidden_links_verified"] is True
    assert out_inwin["forbidden_program_links"]["unqualified_linked_count"] == 0
    assert out_inwin["forbidden_program_links"]["incident_followup_linked_count"] == 0
    assert out_inwin["forbidden_program_links"]["incident_severity_linked_count"] == 0

    snap_inwin_full = _positive_snapshot()
    snap_inwin_full["bff_programs_pages"][1]["meta"]["surfaces"]["evolution_programs"] = {
        "status": "degraded",
        "source": "local_snapshot",
        "staleness": {
            "served_from": "local_snapshot",
            "last_known_at": in_window_ts,
        },
    }
    snap_inwin_full["bff_journal"]["meta"]["surfaces"]["freeze_orders"] = {
        "status": "degraded",
        "source": "local_snapshot",
        "staleness": {
            "served_from": "local_snapshot",
            "last_known_at": "2026-08-30T00:00:00Z",
        },
    }

    def _pm_inwin_override(_kind: str, path: str) -> Any:
        resp = pm_inwin_client.get(path)
        assert resp.status_code == 200, resp.text
        return resp.json()

    for evo_url, pm_url, expected_mode in (
        (None, None, "bff_http"),
        ("http://evolution.local", "http://postmortems.local", "owner_and_bff_http"),
    ):
        http_inwin = verifier.verify_http(
            bff_url="http://bff.local",
            evolution_url=evo_url,
            postmortems_url=pm_url,
            tenant_id=TENANT,
            page_size=4,
            requester=_make_fixed_clock_snapshot_requester(
                snap_inwin_full,
                overrides={"/api/v1/postmortems": _pm_inwin_override},
            ),
            clock=fixed_clock,
        )
        assert http_inwin["passed"] is True, (expected_mode, http_inwin["failures"])
        assert http_inwin["source_mode"] == expected_mode
        assert http_inwin["observation_window"]["snapshot_skew_seconds"] == 30.0
        assert http_inwin["forbidden_program_links"]["zero_forbidden_links_verified"] is True


def test_round14_finding2_management_evolution_journal_unavailable_fails_closed(tmp_path: Path) -> None:
    fixed_now = datetime(2026, 12, 14, 2, 0, 0, tzinfo=timezone.utc)
    fixed_clock = lambda: fixed_now  # noqa: E731

    # 2a: Exact Codex repro - replace bff_journal.meta.surfaces with only
    # management_evolution_journal status="unavailable"
    snap_2a = _positive_snapshot()
    snap_2a["bff_journal"]["meta"]["surfaces"] = {
        "management_evolution_journal": {
            "status": "unavailable",
            "source": "bff_composed",
            "snapshot_at": NOW_STR,
        }
    }
    for cli_name, cli_snap in (
        ("r14_f2_journal_agg_unavail_full", snap_2a),
        ("r14_f2_journal_agg_unavail_bff", _make_bff_only_request_snapshot(snap_2a)),
    ):
        rc, out = _run_cli_snapshot(tmp_path, cli_name, cli_snap)
        assert rc == 1
        assert out["passed"] is False
        assert "source_unavailable:bff_journal:management_evolution_journal" in out["failures"]
        _assert_links_unverifiable(out)

    for evo_url, pm_url, expected_mode in (
        (None, None, "bff_http"),
        ("http://evolution.local", "http://postmortems.local", "owner_and_bff_http"),
    ):
        http_res = verifier.verify_http(
            bff_url="http://bff.local",
            evolution_url=evo_url,
            postmortems_url=pm_url,
            tenant_id=TENANT,
            page_size=4,
            requester=_make_fixed_clock_snapshot_requester(snap_2a),
            clock=fixed_clock,
        )
        assert http_res["passed"] is False
        assert http_res["source_mode"] == expected_mode
        assert "source_unavailable:bff_journal:management_evolution_journal" in http_res["failures"]
        _assert_links_unverifiable(http_res)

    # 2b: Conflicting child statuses (evolution_decisions/postmortems="ok" while
    # management_evolution_journal="unavailable") must still fail closed
    snap_2b = _positive_snapshot()
    snap_2b["bff_journal"]["meta"]["surfaces"]["management_evolution_journal"] = {
        "status": "unavailable",
        "source": "bff_composed",
        "snapshot_at": NOW_STR,
    }
    rc_2b, out_2b = _run_cli_snapshot(tmp_path, "r14_f2_conflicting_children", snap_2b)
    assert rc_2b == 1
    assert out_2b["passed"] is False
    assert "source_unavailable:bff_journal:management_evolution_journal" in out_2b["failures"]
    _assert_links_unverifiable(out_2b)

    for evo_url, pm_url in (
        (None, None),
        ("http://evolution.local", "http://postmortems.local"),
    ):
        http_2b = verifier.verify_http(
            bff_url="http://bff.local",
            evolution_url=evo_url,
            postmortems_url=pm_url,
            tenant_id=TENANT,
            page_size=4,
            requester=_make_fixed_clock_snapshot_requester(snap_2b),
            clock=fixed_clock,
        )
        assert http_2b["passed"] is False
        assert "source_unavailable:bff_journal:management_evolution_journal" in http_2b["failures"]
        _assert_links_unverifiable(http_2b)

    # 2c: Multi-page bff_journal_pages where page 1 has unavailable aggregate
    from services.control_plane.bff.evolution.service import (
        _management_prune_camel_aliases,
        evolution_journal_postmortem_item,
        evolution_journal_summary,
    )

    pm_j_items = []
    for idx in (1, 2):
        j_it = evolution_journal_postmortem_item(
            {
                "postmortem_id": f"pm-pub-r14-{idx}",
                "tenant_id": TENANT,
                "status": "published",
                "title": f"Published Postmortem {idx}",
                "created_at": DEC_CREATED_STR,
                "published_at": DEC_CREATED_STR,
            }
        )
        assert j_it is not None
        pm_j_items.append(_management_prune_camel_aliases(j_it))

    snap_2c = _positive_snapshot()
    j_p0 = copy.deepcopy(snap_2c["bff_journal"])
    j_p1 = copy.deepcopy(snap_2c["bff_journal"])
    j_p0["data"]["items"] = [copy.deepcopy(pm_j_items[0])]
    j_p0["data"]["summary"] = evolution_journal_summary(pm_j_items, 1)
    j_p0["page_info"] = {"total": 2, "page_size": 1, "next_page_token": "1"}
    j_p1["data"]["items"] = [copy.deepcopy(pm_j_items[1])]
    j_p1["data"]["summary"] = evolution_journal_summary(pm_j_items, 1)
    j_p1["page_info"] = {"total": 2, "page_size": 1, "next_page_token": None}
    j_p1["meta"]["surfaces"] = {
        "management_evolution_journal": {
            "status": "unavailable",
            "source": "bff_composed",
            "snapshot_at": NOW_STR,
        }
    }
    snap_2c.pop("bff_journal", None)
    snap_2c["bff_journal_pages"] = [j_p0, j_p1]
    res_2c = verifier.verify_snapshot(snap_2c)
    assert res_2c["passed"] is False
    assert res_2c["failures"] == ["source_unavailable:bff_journal:management_evolution_journal"]
    _assert_links_unverifiable(res_2c)

    # 2d: Positive companion - degraded management_evolution_journal with ok core child
    # surfaces (while non-core freeze_orders/rollbacks are unavailable) passes CLI & HTTP
    snap_2d = _positive_snapshot()
    snap_2d["bff_journal"]["meta"]["surfaces"] = {
        "evolution_decisions": {"status": "ok", "snapshot_at": NOW_STR},
        "postmortems": {"status": "ok", "snapshot_at": NOW_STR},
        "freeze_orders": {"status": "unavailable"},
        "rollbacks": {"status": "unavailable"},
        "management_evolution_journal": {
            "status": "degraded",
            "source": "bff_composed",
            "snapshot_at": NOW_STR,
        },
    }
    rc_2d, out_2d = _run_cli_snapshot(tmp_path, "r14_f2_degraded_aggregate_ok", snap_2d)
    assert rc_2d == 0, out_2d["failures"]
    assert out_2d["passed"] is True
    assert out_2d["forbidden_program_links"]["zero_forbidden_links_verified"] is True
    assert out_2d["forbidden_program_links"]["unqualified_linked_count"] == 0
    assert out_2d["forbidden_program_links"]["incident_followup_linked_count"] == 0
    assert out_2d["forbidden_program_links"]["incident_severity_linked_count"] == 0

    for evo_url, pm_url, expected_mode in (
        (None, None, "bff_http"),
        ("http://evolution.local", "http://postmortems.local", "owner_and_bff_http"),
    ):
        http_2d = verifier.verify_http(
            bff_url="http://bff.local",
            evolution_url=evo_url,
            postmortems_url=pm_url,
            tenant_id=TENANT,
            page_size=4,
            requester=_make_fixed_clock_snapshot_requester(snap_2d),
            clock=fixed_clock,
        )
        assert http_2d["passed"] is True, (expected_mode, http_2d["failures"])
        assert http_2d["source_mode"] == expected_mode
        assert http_2d["forbidden_program_links"]["zero_forbidden_links_verified"] is True
        assert http_2d["forbidden_program_links"]["unqualified_linked_count"] == 0
        assert http_2d["forbidden_program_links"]["incident_followup_linked_count"] == 0
        assert http_2d["forbidden_program_links"]["incident_severity_linked_count"] == 0


def test_round15_program_lifecycle_links_consistency_and_timestamps(tmp_path: Path) -> None:
    fixed_now = datetime(2026, 12, 14, 2, 0, 0, tzinfo=timezone.utc)
    fixed_clock = lambda: fixed_now  # noqa: E731

    def _set_prog2(snap: Dict[str, Any], owner_patch: Mapping[str, Any], bff_patch: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        out = copy.deepcopy(snap)
        out["owner_programs"][1].update(copy.deepcopy(dict(owner_patch)))
        out["bff_programs_pages"][1]["items"][0].update(
            copy.deepcopy(dict(owner_patch if bff_patch is None else bff_patch))
        )
        return out

    def _assert_cli_and_http_fail(
        case_name: str,
        snap: Dict[str, Any],
        expected_substr: str,
        *,
        check_bff_only_http: bool = True,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        rc, out_cli = _run_cli_snapshot(tmp_path, case_name, snap)
        assert rc == 1, case_name
        assert out_cli["passed"] is False, case_name
        assert any(expected_substr in f for f in out_cli["failures"]), (case_name, out_cli["failures"])
        _assert_links_unverifiable(out_cli)

        http_both = verifier.verify_http(
            bff_url="http://bff.local",
            evolution_url="http://evolution.local",
            postmortems_url="http://postmortems.local",
            tenant_id=TENANT,
            page_size=4,
            requester=_make_fixed_clock_snapshot_requester(snap),
            clock=fixed_clock,
        )
        assert http_both["passed"] is False, case_name
        assert any(expected_substr in f for f in http_both["failures"]), (case_name, http_both["failures"])
        _assert_links_unverifiable(http_both)

        if check_bff_only_http:
            http_bff = verifier.verify_http(
                bff_url="http://bff.local",
                tenant_id=TENANT,
                page_size=4,
                requester=_make_fixed_clock_snapshot_requester(snap),
                clock=fixed_clock,
            )
            assert http_bff["passed"] is False, case_name
            assert any(expected_substr in f for f in http_bff["failures"]), (case_name, http_bff["failures"])
            _assert_links_unverifiable(http_bff)
        return out_cli, http_both

    # 1. Positive companions:
    # 1a: Legal defaults (explicit empty lists / null optional lifecycle blocks on owner, omitted on BFF)
    snap_defaults = _set_prog2(
        _positive_snapshot(),
        {
            "run_ids": [],
            "run_links": [],
            "action_receipts": [],
            "review": None,
            "approval": None,
            "rejection": None,
        },
        {},
    )
    rc_def, out_def = _run_cli_snapshot(tmp_path, "r15_pos_defaults", snap_defaults)
    assert rc_def == 0, out_def["failures"]
    assert out_def["passed"] is True
    assert out_def["forbidden_program_links"]["zero_forbidden_links_verified"] is True
    assert out_def["forbidden_program_links"]["unqualified_linked_count"] == 0
    assert out_def["forbidden_program_links"]["incident_followup_linked_count"] == 0
    assert out_def["forbidden_program_links"]["incident_severity_linked_count"] == 0

    # 1b: Consistent active program with run_ids, run_links, review, approval.decisions, action_receipts
    #     plus a consistent retired/rejected companion program on page 2
    active_patch = {
        "status": "active",
        "run_ids": ["run-1"],
        "run_links": [
            {
                "run_id": "run-1",
                "decision_id": "dec-approved-8",
                "downstream_kind": "research",
                "linked_at": EVAL_AT_STR,
            }
        ],
        "review": {
            "approval_id": "appr-r15-1",
            "approval_revision": 2,
            "submitted_by": "op-1",
            "submitted_at": DEC_CREATED_STR,
        },
        "approval": {
            "approval_id": "appr-r15-1",
            "approved_by": "human-1",
            "activated_by": "op-1",
            "activated_at": EVAL_AT_STR,
            "decisions": [
                {
                    "decision_id": "dec-approved-8",
                    "decision_state": "approved",
                    "approval_decision_id": "appr-r15-1",
                    "outbox_id": "outbox-r15-1",
                }
            ],
        },
        "action_receipts": [
            {
                "receipt_id": "rcpt-1",
                "program_id": "prog-manual-2",
                "action_id": "submit_evolution_review",
                "status": "under_review",
                "executed_at": DEC_CREATED_STR,
                "prior_status": "draft",
                "new_status": "under_review",
                "revision": 2,
                "details": {
                    "approval_id": "appr-r15-1",
                    "source_decision_ids": ["dec-approved-8"],
                },
            },
            {
                "receipt_id": "rcpt-2",
                "program_id": "prog-manual-2",
                "action_id": "approve_program",
                "status": "active",
                "executed_at": EVAL_AT_STR,
                "prior_status": "under_review",
                "new_status": "active",
                "revision": 3,
                "details": {
                    "approval_id": "appr-r15-1",
                    "decisions": [
                        {
                            "decision_id": "dec-approved-8",
                            "decision_state": "approved",
                            "approval_decision_id": "appr-r15-1",
                            "outbox_id": "outbox-r15-1",
                        }
                    ],
                },
            },
        ],
    }
    rejected_patch = {
        "status": "retired",
        "rejection": {
            "reason": "operator rejected",
            "rejected_by": "human-2",
            "rejected_at": EVAL_AT_STR,
            "decisions": [
                {
                    "decision_id": "dec-approved-8",
                    "decision_state": "rejected",
                    "approval_decision_id": "program-reject:dec-approved-8",
                    "outbox_id": None,
                }
            ],
        },
        "action_receipts": [
            {
                "receipt_id": "rcpt-rej-1",
                "program_id": "prog-manual-2",
                "action_id": "reject_program",
                "status": "retired",
                "executed_at": EVAL_AT_STR,
                "prior_status": "under_review",
                "new_status": "retired",
                "revision": 3,
                "details": {
                    "reason": "operator rejected",
                    "rejected_decisions": [
                        {
                            "decision_id": "dec-approved-8",
                            "decision_state": "rejected",
                            "approval_decision_id": "program-reject:dec-approved-8",
                            "outbox_id": None,
                        }
                    ],
                },
            }
        ],
    }
    snap_consistent = _set_prog2(_positive_snapshot(), active_patch)
    snap_rejected = _set_prog2(_positive_snapshot(), rejected_patch)

    for pos_label, pos_snap in (
        ("r15_pos_consistent", snap_consistent),
        ("r15_pos_rejected", snap_rejected),
    ):
        for cli_name, cli_snap in (
            (f"{pos_label}_full", pos_snap),
            (f"{pos_label}_bff", _make_bff_only_request_snapshot(pos_snap)),
        ):
            rc_ok, out_ok = _run_cli_snapshot(tmp_path, cli_name, cli_snap)
            assert rc_ok == 0, (cli_name, out_ok["failures"])
            assert out_ok["passed"] is True
            assert out_ok["forbidden_program_links"]["zero_forbidden_links_verified"] is True
            assert out_ok["forbidden_program_links"]["unqualified_linked_count"] == 0
            assert out_ok["forbidden_program_links"]["incident_followup_linked_count"] == 0
            assert out_ok["forbidden_program_links"]["incident_severity_linked_count"] == 0

        for evo_url, pm_url, expected_mode in (
            (None, None, "bff_http"),
            ("http://evolution.local", "http://postmortems.local", "owner_and_bff_http"),
        ):
            http_ok = verifier.verify_http(
                bff_url="http://bff.local",
                evolution_url=evo_url,
                postmortems_url=pm_url,
                tenant_id=TENANT,
                page_size=4,
                requester=_make_fixed_clock_snapshot_requester(pos_snap),
                clock=fixed_clock,
            )
            assert http_ok["passed"] is True, (pos_label, expected_mode, http_ok["failures"])
            assert http_ok["source_mode"] == expected_mode
            assert http_ok["forbidden_program_links"]["zero_forbidden_links_verified"] is True
            assert http_ok["forbidden_program_links"]["unqualified_linked_count"] == 0
            assert http_ok["forbidden_program_links"]["incident_followup_linked_count"] == 0
            assert http_ok["forbidden_program_links"]["incident_severity_linked_count"] == 0

    # 2. R15 Repro 1: page-2 prog-manual-2 active with run_links -> dec-followup-3
    snap_r15_1 = _set_prog2(
        _positive_snapshot(),
        {
            "status": "active",
            "run_ids": ["run-1"],
            "run_links": [
                {
                    "run_id": "run-1",
                    "decision_id": "dec-followup-3",
                    "downstream_kind": "research",
                    "linked_at": EVAL_AT_STR,
                }
            ],
        },
    )
    out_r15_1_cli, out_r15_1_http = _assert_cli_and_http_fail(
        "r15_repro1_run_links_followup",
        snap_r15_1,
        "forbidden_program_link:incident_followup_required:",
    )
    for res in (out_r15_1_cli, out_r15_1_http):
        assert {
            "program_id": "prog-manual-2",
            "decision_id": "dec-followup-3",
            "via": "program_run_link",
        } in res["forbidden_program_links"]["incident_followup_links"]
        assert any("run_link_decision_not_in_source_decision_ids" in f for f in res["failures"])

    # 3. R15 Repro 2: page-2 prog-manual-2 under_review with submit_evolution_review receipt
    #    details.source_decision_ids -> dec-severity-4
    snap_r15_2 = _set_prog2(
        _positive_snapshot(),
        {
            "status": "under_review",
            "action_receipts": [
                {
                    "receipt_id": "rcpt-sub-1",
                    "program_id": "prog-manual-2",
                    "action_id": "submit_evolution_review",
                    "status": "under_review",
                    "executed_at": EVAL_AT_STR,
                    "details": {"source_decision_ids": ["dec-severity-4"]},
                }
            ],
        },
    )
    out_r15_2_cli, out_r15_2_http = _assert_cli_and_http_fail(
        "r15_repro2_receipt_severity",
        snap_r15_2,
        "forbidden_program_link:severity1_incident_count:",
    )
    for res in (out_r15_2_cli, out_r15_2_http):
        assert {
            "program_id": "prog-manual-2",
            "decision_id": "dec-severity-4",
            "via": "program_receipt_source_decision",
        } in res["forbidden_program_links"]["incident_severity_links"]
        assert any("receipt_source_decision_ids_mismatch" in f for f in res["failures"])

    # 4. Single-side conflicts (owner vs BFF) must fail closed
    snap_single_owner = _set_prog2(
        _positive_snapshot(),
        {
            "status": "active",
            "run_ids": ["run-1"],
            "run_links": [
                {
                    "run_id": "run-1",
                    "decision_id": "dec-approved-8",
                    "downstream_kind": "research",
                    "linked_at": EVAL_AT_STR,
                }
            ],
        },
        {"status": "active"},
    )
    _assert_cli_and_http_fail(
        "r15_single_side_owner_only_run_links",
        snap_single_owner,
        "owner_bff_mismatch:programs:field_differs:prog-manual-2",
        check_bff_only_http=False,
    )

    snap_single_bff = _set_prog2(
        _positive_snapshot(),
        {"status": "under_review"},
        {
            "status": "under_review",
            "action_receipts": [
                {
                    "receipt_id": "rcpt-sub-bff",
                    "program_id": "prog-manual-2",
                    "action_id": "submit_evolution_review",
                    "status": "under_review",
                    "executed_at": EVAL_AT_STR,
                    "details": {"source_decision_ids": ["dec-approved-8"]},
                }
            ],
        },
    )
    _assert_cli_and_http_fail(
        "r15_single_side_bff_only_receipt",
        snap_single_bff,
        "owner_bff_mismatch:programs:field_differs:prog-manual-2",
        check_bff_only_http=False,
    )

    # 5. Unknown / untraceable decision ID across run_links, approval.decisions, and receipts
    for unk_name, unk_patch in (
        (
            "r15_unknown_run_link",
            {
                "status": "active",
                "run_ids": ["run-1"],
                "run_links": [
                    {
                        "run_id": "run-1",
                        "decision_id": "dec-unknown-999",
                        "downstream_kind": "research",
                        "linked_at": EVAL_AT_STR,
                    }
                ],
            },
        ),
        (
            "r15_unknown_approval_dec",
            {
                "status": "active",
                "approval": {
                    "approval_id": "appr-unk",
                    "activated_at": EVAL_AT_STR,
                    "decisions": [{"decision_id": "dec-unknown-999", "decision_state": "approved"}],
                },
            },
        ),
        (
            "r15_unknown_receipt_dec",
            {
                "status": "under_review",
                "action_receipts": [
                    {
                        "receipt_id": "rcpt-unk",
                        "program_id": "prog-manual-2",
                        "action_id": "submit_evolution_review",
                        "status": "under_review",
                        "executed_at": EVAL_AT_STR,
                        "details": {"source_decision_ids": ["dec-unknown-999"]},
                    }
                ],
            },
        ),
    ):
        _assert_cli_and_http_fail(
            unk_name,
            _set_prog2(_positive_snapshot(), unk_patch),
            "untraceable_program_decision_link:",
        )

    # 6. approval.decisions, rejection.decisions, and receipt details.decisions/rejected_decisions
    for blk_name, blk_patch, expected_code in (
        (
            "r15_approval_forbidden_followup",
            {
                "status": "active",
                "approval": {
                    "approval_id": "appr-bad-1",
                    "activated_at": EVAL_AT_STR,
                    "decisions": [{"decision_id": "dec-followup-3", "decision_state": "approved"}],
                },
            },
            "forbidden_program_link:incident_followup_required:",
        ),
        (
            "r15_rejection_forbidden_severity",
            {
                "status": "retired",
                "rejection": {
                    "reason": "no",
                    "rejected_at": EVAL_AT_STR,
                    "decisions": [{"decision_id": "dec-severity-4", "decision_state": "rejected"}],
                },
            },
            "forbidden_program_link:severity1_incident_count:",
        ),
        (
            "r15_approve_receipt_contradicts_source",
            {
                "status": "active",
                "approval": {
                    "approval_id": "appr-ok-1",
                    "activated_at": EVAL_AT_STR,
                    "decisions": [{"decision_id": "dec-approved-8", "decision_state": "approved"}],
                },
                "action_receipts": [
                    {
                        "receipt_id": "rcpt-app-bad",
                        "program_id": "prog-manual-2",
                        "action_id": "approve_program",
                        "status": "active",
                        "executed_at": EVAL_AT_STR,
                        "details": {
                            "decisions": [{"decision_id": "dec-qual-1", "decision_state": "approved"}]
                        },
                    }
                ],
            },
            "receipt_decisions_mismatch",
        ),
        (
            "r15_reject_receipt_contradicts_source",
            {
                "status": "retired",
                "rejection": {
                    "reason": "no",
                    "rejected_at": EVAL_AT_STR,
                    "decisions": [{"decision_id": "dec-approved-8", "decision_state": "rejected"}],
                },
                "action_receipts": [
                    {
                        "receipt_id": "rcpt-rej-bad",
                        "program_id": "prog-manual-2",
                        "action_id": "reject_program",
                        "status": "retired",
                        "executed_at": EVAL_AT_STR,
                        "details": {
                            "rejected_decisions": [{"decision_id": "dec-qual-1", "decision_state": "rejected"}]
                        },
                    }
                ],
            },
            "receipt_rejected_decisions_mismatch",
        ),
    ):
        _assert_cli_and_http_fail(blk_name, _set_prog2(_positive_snapshot(), blk_patch), expected_code)

    # 7. Event timestamps: future linked_at=2027-01-01T00:00:00Z, invalid/blank linked_at,
    #    future activated_at, rejected_at, executed_at
    for ts_name, ts_patch, expected_ts_err in (
        (
            "r15_future_linked_at",
            {
                "status": "active",
                "run_ids": ["run-1"],
                "run_links": [
                    {
                        "run_id": "run-1",
                        "decision_id": "dec-approved-8",
                        "downstream_kind": "research",
                        "linked_at": "2027-01-01T00:00:00Z",
                    }
                ],
            },
            "after_observation_window",
        ),
        (
            "r15_blank_linked_at",
            {
                "status": "active",
                "run_ids": ["run-1"],
                "run_links": [
                    {
                        "run_id": "run-1",
                        "decision_id": "dec-approved-8",
                        "downstream_kind": "research",
                        "linked_at": "",
                    }
                ],
            },
            "invalid_linked_at",
        ),
        (
            "r15_future_activated_at",
            {
                "status": "active",
                "approval": {
                    "approval_id": "appr-fut",
                    "activated_at": "2027-01-01T00:00:00Z",
                    "decisions": [{"decision_id": "dec-approved-8", "decision_state": "approved"}],
                },
            },
            "after_observation_window",
        ),
        (
            "r15_future_rejected_at",
            {
                "status": "retired",
                "rejection": {
                    "reason": "late",
                    "rejected_at": "2027-01-01T00:00:00Z",
                    "decisions": [{"decision_id": "dec-approved-8", "decision_state": "rejected"}],
                },
            },
            "after_observation_window",
        ),
        (
            "r15_future_receipt_executed_at",
            {
                "status": "under_review",
                "action_receipts": [
                    {
                        "receipt_id": "rcpt-fut",
                        "program_id": "prog-manual-2",
                        "action_id": "submit_evolution_review",
                        "status": "under_review",
                        "executed_at": "2027-01-01T00:00:00Z",
                        "details": {"source_decision_ids": ["dec-approved-8"]},
                    }
                ],
            },
            "after_observation_window",
        ),
    ):
        _assert_cli_and_http_fail(ts_name, _set_prog2(_positive_snapshot(), ts_patch), expected_ts_err)

    # 8. run_id missing from run_ids, non-forbidden source mismatch, malformed types,
    #    nested foreign tenant, and Bearer sanitization
    snap_missing_run_id = _set_prog2(
        _positive_snapshot(),
        {
            "status": "active",
            "run_ids": ["run-other"],
            "run_links": [
                {
                    "run_id": "run-1",
                    "decision_id": "dec-approved-8",
                    "downstream_kind": "research",
                    "linked_at": EVAL_AT_STR,
                }
            ],
        },
    )
    _assert_cli_and_http_fail(
        "r15_run_id_missing_from_run_ids",
        snap_missing_run_id,
        "run_link_run_id_not_in_run_ids",
    )

    snap_nonforbidden_mismatch = _set_prog2(
        _positive_snapshot(),
        {
            "status": "active",
            "run_ids": ["run-1"],
            "run_links": [
                {
                    "run_id": "run-1",
                    "decision_id": "dec-qual-1",
                    "downstream_kind": "research",
                    "linked_at": EVAL_AT_STR,
                }
            ],
        },
    )
    _assert_cli_and_http_fail(
        "r15_run_link_nonforbidden_mismatch",
        snap_nonforbidden_mismatch,
        "run_link_decision_not_in_source_decision_ids",
    )

    snap_foreign_nested_tenant = _set_prog2(
        _positive_snapshot(),
        {
            "status": "active",
            "run_ids": ["run-1"],
            "run_links": [
                {
                    "run_id": "run-1",
                    "decision_id": "dec-approved-8",
                    "tenant_id": "tenant-foreign-z",
                    "linked_at": EVAL_AT_STR,
                }
            ],
        },
    )
    _assert_cli_and_http_fail(
        "r15_run_link_foreign_tenant",
        snap_foreign_nested_tenant,
        "tenant_mismatch:",
    )

    fake_secret = "Bearer secret-r15-token-999"
    snap_secret_id = _set_prog2(
        _positive_snapshot(),
        {
            "status": "active",
            "run_ids": ["run-1"],
            "run_links": [
                {
                    "run_id": "run-1",
                    "decision_id": fake_secret,
                    "linked_at": EVAL_AT_STR,
                }
            ],
        },
    )
    out_sec_cli, out_sec_http = _assert_cli_and_http_fail(
        "r15_secret_sanitized",
        snap_secret_id,
        "untraceable_program_decision_link:",
    )
    assert "secret-r15-token-999" not in json.dumps(out_sec_cli)
    assert "secret-r15-token-999" not in json.dumps(out_sec_http)

    for mal_name, mal_patch in (
        ("r15_malformed_run_links_str", {"status": "active", "run_links": "run-1"}),
        ("r15_malformed_run_links_item", {"status": "active", "run_links": ["dec-approved-8"]}),
        ("r15_malformed_approval_list", {"status": "active", "approval": ["dec-approved-8"]}),
        ("r15_malformed_receipts_str", {"status": "under_review", "action_receipts": "rcpt-1"}),
    ):
        _assert_cli_and_http_fail(
            mal_name,
            _set_prog2(_positive_snapshot(), mal_patch),
            "malformed_program_link:",
        )


def test_round16_finding1_program_revision_and_qualification_provenance(tmp_path: Path) -> None:
    fixed_now = datetime(2026, 12, 14, 2, 0, 0, tzinfo=timezone.utc)
    fixed_clock = lambda: fixed_now  # noqa: E731

    def _formal_qual(
        *,
        evaluated_at: str = EVAL_AT_STR,
        policy_version: str = "2026-11-05.1",
        target_id: str = "artifact-strat-01",
    ) -> Dict[str, Any]:
        return {
            "policy_version": policy_version,
            "evaluated_at": evaluated_at,
            "decision_id": "dec-qual-1",
            "target_id": target_id,
            "metric_name": "rolling_drawdown_multiple",
            "criteria": _criteria(failing=None),
        }

    def _with_prog1(
        owner_rev: Any = 2,
        owner_qual: Optional[Mapping[str, Any]] = None,
        bff_rev: Any = 2,
        bff_qual: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        snap = _positive_snapshot()
        o_q = dict(owner_qual) if owner_qual is not None else _formal_qual()
        b_q = dict(bff_qual) if bff_qual is not None else _formal_qual()
        snap["owner_programs"][0]["revision"] = owner_rev
        snap["owner_programs"][0]["qualification"] = o_q
        snap["bff_programs_pages"][0]["items"][0]["revision"] = bff_rev
        snap["bff_programs_pages"][0]["items"][0]["qualification"] = b_q
        return snap

    def _assert_pass(label: str, snap: Dict[str, Any]) -> None:
        rc, out_cli = _run_cli_snapshot(tmp_path, label, snap)
        assert rc == 0, (label, out_cli["failures"])
        assert out_cli["passed"] is True
        assert out_cli["failures"] == []
        assert out_cli["forbidden_program_links"]["zero_forbidden_links_verified"] is True
        assert out_cli["forbidden_program_links"]["unqualified_linked_count"] == 0
        assert out_cli["forbidden_program_links"]["incident_followup_linked_count"] == 0
        assert out_cli["forbidden_program_links"]["incident_severity_linked_count"] == 0

        http_both = verifier.verify_http(
            bff_url="http://bff.local",
            evolution_url="http://evolution.local",
            postmortems_url="http://postmortems.local",
            tenant_id=TENANT,
            page_size=4,
            requester=_make_fixed_clock_snapshot_requester(snap),
            clock=fixed_clock,
        )
        assert http_both["passed"] is True, (label, http_both["failures"])
        assert http_both["failures"] == []
        assert http_both["forbidden_program_links"]["zero_forbidden_links_verified"] is True

    def _assert_fail(
        label: str,
        snap: Dict[str, Any],
        expected_substr: str,
        *,
        check_bff_only: bool = False,
    ) -> None:
        rc, out_cli = _run_cli_snapshot(tmp_path, label, snap)
        assert rc == 1, label
        assert out_cli["passed"] is False, label
        assert any(expected_substr in f for f in out_cli["failures"]), (label, out_cli["failures"])
        _assert_links_unverifiable(out_cli)

        http_both = verifier.verify_http(
            bff_url="http://bff.local",
            evolution_url="http://evolution.local",
            postmortems_url="http://postmortems.local",
            tenant_id=TENANT,
            page_size=4,
            requester=_make_fixed_clock_snapshot_requester(snap),
            clock=fixed_clock,
        )
        assert http_both["passed"] is False, label
        assert any(expected_substr in f for f in http_both["failures"]), (label, http_both["failures"])
        _assert_links_unverifiable(http_both)

        if check_bff_only:
            http_bff = verifier.verify_http(
                bff_url="http://bff.local",
                tenant_id=TENANT,
                page_size=4,
                requester=_make_fixed_clock_snapshot_requester(snap),
                clock=fixed_clock,
            )
            assert http_bff["passed"] is False, label
            assert any(expected_substr in f for f in http_bff["failures"]), (label, http_bff["failures"])
            _assert_links_unverifiable(http_bff)

    # 1a: Positive aligned formal qualification + revision=2
    _assert_pass("r16_f1_pos_aligned", _with_prog1())

    # 1b: Positive historical replay: older sweep evaluated_at + policy_version on BOTH owner & BFF
    # must pass when row drafted=False, pages drafted=0, and evaluated_at >= dec-qual-1.created_at.
    replay_snap = _with_prog1(
        owner_rev=2,
        owner_qual=_formal_qual(evaluated_at="2025-12-14T01:59:00Z", policy_version="2025-11-01.0"),
        bff_rev=2,
        bff_qual=_formal_qual(evaluated_at="2025-12-14T01:59:00Z", policy_version="2025-11-01.0"),
    )
    replay_snap["owner_decisions"][0]["created_at"] = "2025-12-14T01:55:00Z"
    replay_snap["owner_decisions"][0]["updated_at"] = "2025-12-14T01:55:00Z"
    replay_snap["bff_decisions_pages"][0]["items"][0]["created_at"] = "2025-12-14T01:55:00Z"
    replay_snap["bff_decisions_pages"][0]["items"][0]["updated_at"] = "2025-12-14T01:55:00Z"
    replay_snap["owner_programs"][0]["created_at"] = "2025-12-14T01:59:00Z"
    replay_snap["bff_programs_pages"][0]["items"][0]["created_at"] = "2025-12-14T01:59:00Z"
    replay_snap["owner_qualification_pages"][0]["items"][0]["drafted"] = False
    replay_snap["bff_qualification_pages"][0]["data"]["items"][0]["drafted"] = False
    for qp in replay_snap["owner_qualification_pages"]:
        qp["drafted"] = 0
    for qp in replay_snap["bff_qualification_pages"]:
        qp["data"]["drafted"] = 0
    _assert_pass("r16_f1_pos_historical_replay", replay_snap)

    # 1c: Exact Codex repros: single-side BFF tampering on evaluated_at, revision, policy_version, target_id
    _assert_fail(
        "r16_f1_bff_stale_evaluated_at",
        _with_prog1(bff_qual=_formal_qual(evaluated_at="2025-12-14T01:59:00Z")),
        "owner_bff_mismatch:programs:field_differs:prog-auto-1",
    )
    _assert_fail(
        "r16_f1_bff_stale_revision",
        _with_prog1(bff_rev=1),
        "owner_bff_mismatch:programs:field_differs:prog-auto-1",
    )
    _assert_fail(
        "r16_f1_bff_diff_policy_version",
        _with_prog1(bff_qual=_formal_qual(policy_version="2025-11-01.0")),
        "owner_bff_mismatch:programs:field_differs:prog-auto-1",
    )
    _assert_fail(
        "r16_f1_bff_diff_target_id",
        _with_prog1(bff_qual=_formal_qual(target_id="artifact-other-99")),
        "owner_bff_mismatch:programs:field_differs:prog-auto-1",
    )

    # 1d: Symmetric target_id contradiction against dec-qual-1 & qualification report
    bad_target_qual = _formal_qual(target_id="artifact-other-99")
    _assert_fail(
        "r16_f1_both_wrong_target_id",
        _with_prog1(owner_qual=bad_target_qual, bff_qual=bad_target_qual),
        "program_qualification_mismatch:",
        check_bff_only=True,
    )

    # 1e: Invalid revision type / negative revision / future evaluated_at
    _assert_fail(
        "r16_f1_invalid_revision_bool",
        _with_prog1(owner_rev=True, bff_rev=True),
        ":prog-auto-1:invalid_revision",
        check_bff_only=True,
    )
    _assert_fail(
        "r16_f1_future_evaluated_at",
        _with_prog1(
            owner_qual=_formal_qual(evaluated_at="2026-12-14T02:05:00Z"),
            bff_qual=_formal_qual(evaluated_at="2026-12-14T02:05:00Z"),
        ),
        "program_qualification_evaluated_at_after_observation_window",
        check_bff_only=True,
    )


def test_round16_finding2_qualification_row_target_and_action_crosscheck(tmp_path: Path) -> None:
    fixed_now = datetime(2026, 12, 14, 2, 0, 0, tzinfo=timezone.utc)
    fixed_clock = lambda: fixed_now  # noqa: E731

    def _mutate_dec1_qual_row(field: str, value: Any) -> Dict[str, Any]:
        snap = _positive_snapshot()
        snap["owner_qualification_pages"][0]["items"][0][field] = value
        snap["bff_qualification_pages"][0]["data"]["items"][0][field] = value
        return snap

    for case_name, field, bad_val, expected_err in (
        (
            "r16_f2_target_id_mismatch",
            "target_id",
            "artifact-other-99",
            "qualification_row_mismatch:owner_qualification:dec-qual-1:target_id_mismatch",
        ),
        (
            "r16_f2_action_type_freeze",
            "action_type",
            "freeze",
            "qualification_row_mismatch:owner_qualification:dec-qual-1:action_type_mismatch",
        ),
        (
            "r16_f2_blank_target_id",
            "target_id",
            "",
            "malformed_qualification_row:owner_qualification:dec-qual-1:invalid_target_id",
        ),
        (
            "r16_f2_null_action_type",
            "action_type",
            None,
            "malformed_qualification_row:owner_qualification:dec-qual-1:invalid_action_type",
        ),
    ):
        snap_bad = _mutate_dec1_qual_row(field, bad_val)
        rc, out_cli = _run_cli_snapshot(tmp_path, case_name, snap_bad)
        assert rc == 1, case_name
        assert out_cli["passed"] is False, case_name
        assert expected_err in out_cli["failures"], (case_name, out_cli["failures"])
        _assert_links_unverifiable(out_cli)

        http_both = verifier.verify_http(
            bff_url="http://bff.local",
            evolution_url="http://evolution.local",
            postmortems_url="http://postmortems.local",
            tenant_id=TENANT,
            page_size=4,
            requester=_make_fixed_clock_snapshot_requester(snap_bad),
            clock=fixed_clock,
        )
        assert http_both["passed"] is False, case_name
        assert expected_err in http_both["failures"], (case_name, http_both["failures"])
        _assert_links_unverifiable(http_both)

        http_bff = verifier.verify_http(
            bff_url="http://bff.local",
            tenant_id=TENANT,
            page_size=4,
            requester=_make_fixed_clock_snapshot_requester(snap_bad),
            clock=fixed_clock,
        )
        assert http_bff["passed"] is False, case_name
        bff_expected = expected_err.replace("owner_qualification", "bff_qualification")
        assert bff_expected in http_bff["failures"], (case_name, http_bff["failures"])
        _assert_links_unverifiable(http_bff)

    # Synthetic secret inside tampered target_id must never be echoed
    snap_sec = _mutate_dec1_qual_row("target_id", "Bearer secret-r16-qual-token")
    rc_s, out_s_cli = _run_cli_snapshot(tmp_path, "r16_f2_secret_target", snap_sec)
    assert rc_s == 1
    assert "secret-r16-qual-token" not in json.dumps(out_s_cli)
    http_s = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_fixed_clock_snapshot_requester(snap_sec),
        clock=fixed_clock,
    )
    assert http_s["passed"] is False
    assert "secret-r16-qual-token" not in json.dumps(http_s)


def test_round16_finding3_journal_display_fields_and_counts_tenant(tmp_path: Path) -> None:
    from services.control_plane.bff.evolution.service import evolution_journal_decision_item

    fixed_now = datetime(2026, 12, 14, 2, 0, 0, tzinfo=timezone.utc)
    fixed_clock = lambda: fixed_now  # noqa: E731

    def _with_history_item(
        item_patch: Optional[Mapping[str, Any]] = None,
        counts_patch: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        snap = _positive_snapshot()
        dec_copy = copy.deepcopy(snap["owner_decisions"][-1])
        j_item = evolution_journal_decision_item(dec_copy)
        assert j_item is not None
        j_item["subject_class"] = "strategy"
        if item_patch:
            j_item.update(copy.deepcopy(dict(item_patch)))
        snap["bff_journal"]["data"]["items"] = [j_item]
        snap["bff_journal"]["data"]["summary"] = {
            "total_items": 1,
            "returned_items": 1,
            "decision_count": 1,
        }
        snap["bff_journal"]["page_info"] = {
            "total": 1,
            "page_size": 4,
            "next_page_token": None,
        }
        if counts_patch:
            snap["bff_journal"]["data"]["auto_proposal_counts"].update(
                copy.deepcopy(dict(counts_patch))
            )
        return snap

    # 3a: Positive aligned history item + matching auto_proposal_counts.tenant_id
    snap_pos = _with_history_item(counts_patch={"tenant_id": TENANT})
    rc_pos, out_pos = _run_cli_snapshot(tmp_path, "r16_f3_pos_history", snap_pos)
    assert rc_pos == 0, out_pos["failures"]
    assert out_pos["passed"] is True
    assert out_pos["failures"] == []
    assert out_pos["forbidden_program_links"]["zero_forbidden_links_verified"] is True

    http_pos = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_fixed_clock_snapshot_requester(snap_pos),
        clock=fixed_clock,
    )
    assert http_pos["passed"] is True, http_pos["failures"]
    assert http_pos["failures"] == []
    assert http_pos["forbidden_program_links"]["zero_forbidden_links_verified"] is True

    # 3b: Exact Codex repros + outer display field contradictions + auto_proposal_counts foreign tenant
    for case_name, item_patch, counts_patch, expected_substr in (
        (
            "r16_f3_outer_status_rejected",
            {"status": "rejected"},
            None,
            "outer_status_differ",
        ),
        (
            "r16_f3_outer_evidence_class_followup",
            {"evidence_class": "incident_followup"},
            None,
            "outer_evidence_class_differ",
        ),
        (
            "r16_f3_outer_action_type_freeze",
            {"action_type": "freeze"},
            None,
            "outer_action_type_differ",
        ),
        (
            "r16_f3_outer_target_id_mismatch",
            {"target": {"type": "candidate_artifact", "id": "artifact-other-99", "version": "1.0.0"}},
            None,
            "outer_target_id_differ",
        ),
        (
            "r16_f3_outer_subject_class_infra",
            {"subject_class": "infrastructure"},
            None,
            "outer_subject_class_differ",
        ),
        (
            "r16_f3_counts_foreign_tenant",
            None,
            {"tenant_id": "other-tenant-z"},
            "tenant_mismatch:bff_journal.data.auto_proposal_counts.tenant_id:other-tenant-z!=",
        ),
        (
            "r16_f3_counts_stale_snapshot_at",
            None,
            {"snapshot_at": "2026-12-10T01:00:00Z"},
            "window_drift:snapshot_skew_exceeded:",
        ),
    ):
        snap_neg = _with_history_item(item_patch=item_patch, counts_patch=counts_patch)
        rc_n, out_n_cli = _run_cli_snapshot(tmp_path, case_name, snap_neg)
        assert rc_n == 1, case_name
        assert out_n_cli["passed"] is False, case_name
        assert any(expected_substr in f for f in out_n_cli["failures"]), (case_name, out_n_cli["failures"])
        _assert_links_unverifiable(out_n_cli)

        for evo_url, pm_url in (
            ("http://evolution.local", "http://postmortems.local"),
            (None, None),
        ):
            http_n = verifier.verify_http(
                bff_url="http://bff.local",
                evolution_url=evo_url,
                postmortems_url=pm_url,
                tenant_id=TENANT,
                page_size=4,
                requester=_make_fixed_clock_snapshot_requester(snap_neg),
                clock=fixed_clock,
            )
            assert http_n["passed"] is False, (case_name, evo_url)
            assert any(expected_substr in f for f in http_n["failures"]), (case_name, http_n["failures"])
            _assert_links_unverifiable(http_n)

    # 3c: Synthetic Bearer marker inside auto_proposal_counts.tenant_id is redacted
    snap_sec = _with_history_item(counts_patch={"tenant_id": "Bearer secret-r16-journal"})
    rc_sec, out_sec_cli = _run_cli_snapshot(tmp_path, "r16_f3_counts_secret", snap_sec)
    assert rc_sec == 1
    assert "secret-r16-journal" not in json.dumps(out_sec_cli)
    http_sec = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_fixed_clock_snapshot_requester(snap_sec),
        clock=fixed_clock,
    )
    assert http_sec["passed"] is False
    assert "secret-r16-journal" not in json.dumps(http_sec)


# ---------------------------------------------------------------------------
# 23. Review-round-17 regression checks (Findings 1-3)
# ---------------------------------------------------------------------------


def test_round17_finding1_drafted_program_provenance_and_historical_replay(tmp_path: Path) -> None:
    from services.control_plane.bff.evolution.service import (
        evolution_journal_decision_item,
        evolution_journal_summary,
    )

    fixed_now = datetime(2026, 12, 14, 2, 0, 0, tzinfo=timezone.utc)
    fixed_clock = lambda: fixed_now  # noqa: E731

    def _base_r17_f1(
        *,
        row_drafted: bool = True,
        prog_origin: str = "auto_qualified",
        prog_qual: Optional[Dict[str, Any]] = None,
        include_qual: bool = True,
        dec_created_at: str = DEC_CREATED_STR,
        prog_created_at: str = EVAL_AT_STR,
    ) -> Dict[str, Any]:
        snap = _positive_snapshot()
        snap["owner_decisions"][0]["created_at"] = dec_created_at
        snap["owner_decisions"][0]["updated_at"] = dec_created_at
        snap["bff_decisions_pages"][0]["items"][0]["created_at"] = dec_created_at
        snap["bff_decisions_pages"][0]["items"][0]["updated_at"] = dec_created_at

        j_item = evolution_journal_decision_item(copy.deepcopy(snap["owner_decisions"][-1]))
        assert j_item is not None
        j_item["subject_class"] = "strategy"
        snap["bff_journal"]["data"]["items"] = [j_item]
        j_sum = evolution_journal_summary([j_item], 1)
        snap["bff_journal"]["data"]["summary"] = {
            "total_items": j_sum["total_items"],
            "returned_items": j_sum["returned_items"],
            "decision_count": j_sum["decision_count"],
            "by_type": j_sum["by_type"],
        }
        snap["bff_journal"]["page_info"] = {
            "total": 1,
            "page_size": 4,
            "next_page_token": None,
        }

        snap["owner_qualification_pages"][0]["items"][0]["drafted"] = row_drafted
        snap["bff_qualification_pages"][0]["data"]["items"][0]["drafted"] = row_drafted
        drafted_count = 1 if row_drafted else 0
        for qp in snap["owner_qualification_pages"]:
            qp["drafted"] = drafted_count
        for qp in snap["bff_qualification_pages"]:
            qp["data"]["drafted"] = drafted_count

        formal_qual = (
            dict(prog_qual)
            if prog_qual is not None
            else {
                "policy_version": "2026-11-05.1",
                "evaluated_at": EVAL_AT_STR,
                "decision_id": "dec-qual-1",
                "target_id": "artifact-strat-01",
                "metric_name": "rolling_drawdown_multiple",
                "criteria": _criteria(failing=None),
            }
        )
        for prog in (snap["owner_programs"][0], snap["bff_programs_pages"][0]["items"][0]):
            prog["origin"] = prog_origin
            prog["created_at"] = prog_created_at
            if include_qual:
                prog["qualification"] = copy.deepcopy(formal_qual)
            else:
                prog.pop("qualification", None)
        return snap

    def _assert_fail_all(label: str, snap: Dict[str, Any], expected_substr: str) -> None:
        rc, out_cli = _run_cli_snapshot(tmp_path, label, snap)
        assert rc == 1, label
        assert out_cli["passed"] is False, label
        assert any(expected_substr in f for f in out_cli["failures"]), (label, out_cli["failures"])
        _assert_links_unverifiable(out_cli)

        for evo_url, pm_url in (
            ("http://evolution.local", "http://postmortems.local"),
            (None, None),
        ):
            res_http = verifier.verify_http(
                bff_url="http://bff.local",
                evolution_url=evo_url,
                postmortems_url=pm_url,
                tenant_id=TENANT,
                page_size=4,
                requester=_make_fixed_clock_snapshot_requester(snap),
                clock=fixed_clock,
            )
            assert res_http["passed"] is False, (label, evo_url)
            assert any(expected_substr in f for f in res_http["failures"]), (label, evo_url, res_http["failures"])
            _assert_links_unverifiable(res_http)

    # 1a: Exact Codex repro - drafted=True, evaluated_at=2025-12-14T01:59:00Z (before dec created_at & != sweep)
    _assert_fail_all(
        "r17_f1_drafted_pre_decision_eval_at",
        _base_r17_f1(
            row_drafted=True,
            prog_qual={
                "policy_version": "2026-11-05.1",
                "evaluated_at": "2025-12-14T01:59:00Z",
                "decision_id": "dec-qual-1",
                "target_id": "artifact-strat-01",
                "metric_name": "rolling_drawdown_multiple",
                "criteria": _criteria(failing=None),
            },
        ),
        "drafted_evaluated_at_mismatch",
    )

    # 1b: drafted=True, evaluated_at after decision created_at but != current report evaluated_at
    _assert_fail_all(
        "r17_f1_drafted_stale_post_decision_eval_at",
        _base_r17_f1(
            row_drafted=True,
            prog_qual={
                "policy_version": "2026-11-05.1",
                "evaluated_at": "2026-12-14T01:57:00Z",
                "decision_id": "dec-qual-1",
                "target_id": "artifact-strat-01",
                "metric_name": "rolling_drawdown_multiple",
                "criteria": _criteria(failing=None),
            },
        ),
        "drafted_evaluated_at_mismatch",
    )

    # 1c: Exact Codex repro - drafted=True, policy_version=2025-11-01.0 (!= report policy_version)
    _assert_fail_all(
        "r17_f1_drafted_wrong_policy_version",
        _base_r17_f1(
            row_drafted=True,
            prog_qual={
                "policy_version": "2025-11-01.0",
                "evaluated_at": EVAL_AT_STR,
                "decision_id": "dec-qual-1",
                "target_id": "artifact-strat-01",
                "metric_name": "rolling_drawdown_multiple",
                "criteria": _criteria(failing=None),
            },
        ),
        "drafted_policy_version_mismatch",
    )

    # 1d: Exact Codex repro - drafted=True, origin=manual with qualification deleted
    _assert_fail_all(
        "r17_f1_drafted_manual_no_qual",
        _base_r17_f1(row_drafted=True, prog_origin="manual", include_qual=False),
        "not_auto_qualified",
    )

    # 1e: Replayed row (drafted=False) with origin=manual or evaluated_at < decision.created_at must still fail
    _assert_fail_all(
        "r17_f1_replay_manual_no_qual",
        _base_r17_f1(row_drafted=False, prog_origin="manual", include_qual=False),
        "not_auto_qualified",
    )
    _assert_fail_all(
        "r17_f1_replay_eval_before_dec_created",
        _base_r17_f1(
            row_drafted=False,
            dec_created_at="2026-12-14T01:55:00Z",
            prog_qual={
                "policy_version": "2025-11-01.0",
                "evaluated_at": "2025-12-14T01:59:00Z",
                "decision_id": "dec-qual-1",
                "target_id": "artifact-strat-01",
                "metric_name": "rolling_drawdown_multiple",
                "criteria": _criteria(failing=None),
            },
        ),
        "evaluated_at_before_decision_created",
    )

    # 1f: Positive historical replay companion (drafted=False, pages drafted=0, dec created before replay)
    snap_replay_pos = _base_r17_f1(
        row_drafted=False,
        dec_created_at="2025-12-14T01:55:00Z",
        prog_created_at="2025-12-14T01:59:00Z",
        prog_qual={
            "policy_version": "2025-11-01.0",
            "evaluated_at": "2025-12-14T01:59:00Z",
            "decision_id": "dec-qual-1",
            "target_id": "artifact-strat-01",
            "metric_name": "rolling_drawdown_multiple",
            "criteria": _criteria(failing=None),
        },
    )
    rc_rp, out_rp = _run_cli_snapshot(tmp_path, "r17_f1_pos_replay", snap_replay_pos)
    assert rc_rp == 0, out_rp["failures"]
    assert out_rp["passed"] is True
    assert out_rp["qualification_recount"]["drafted"] == 0
    assert out_rp["forbidden_program_links"]["zero_forbidden_links_verified"] is True

    for evo_url, pm_url in (
        ("http://evolution.local", "http://postmortems.local"),
        (None, None),
    ):
        http_rp = verifier.verify_http(
            bff_url="http://bff.local",
            evolution_url=evo_url,
            postmortems_url=pm_url,
            tenant_id=TENANT,
            page_size=4,
            requester=_make_fixed_clock_snapshot_requester(snap_replay_pos),
            clock=fixed_clock,
        )
        assert http_rp["passed"] is True, (evo_url, http_rp["failures"])
        assert http_rp["qualification_recount"]["drafted"] == 0
        assert http_rp["forbidden_program_links"]["zero_forbidden_links_verified"] is True


def test_round17_finding2_threshold_snapshot_values_and_comparator(tmp_path: Path) -> None:
    from services.control_plane.bff.evolution.service import (
        evolution_journal_decision_item,
        evolution_journal_summary,
    )

    fixed_now = datetime(2026, 12, 14, 2, 0, 0, tzinfo=timezone.utc)
    fixed_clock = lambda: fixed_now  # noqa: E731

    def _base_r17_f2(*, include_rts_evidence: bool = True) -> Dict[str, Any]:
        snap = _positive_snapshot()
        if include_rts_evidence:
            obs = {
                "signal_type": "performance_degradation",
                "metric_name": "rolling_drawdown_multiple",
                "observed_value": 1.5,
            }
            thr = {"comparator": "gte", "threshold_value": 1.0}
            snap["owner_qualification_pages"][0]["items"][0]["criteria"][0]["observed"] = dict(obs)
            snap["owner_qualification_pages"][0]["items"][0]["criteria"][0]["threshold"] = dict(thr)
            snap["bff_qualification_pages"][0]["data"]["items"][0]["criteria"][0]["observed"] = dict(obs)
            snap["bff_qualification_pages"][0]["data"]["items"][0]["criteria"][0]["threshold"] = dict(thr)
            prog_crit = _criteria(failing=None)
            prog_crit[0]["observed"] = dict(obs)
            prog_crit[0]["threshold"] = dict(thr)
        else:
            prog_crit = _criteria(failing=None)
        for prog in (snap["owner_programs"][0], snap["bff_programs_pages"][0]["items"][0]):
            prog["qualification"] = {
                "policy_version": "2026-11-05.1",
                "evaluated_at": EVAL_AT_STR,
                "decision_id": "dec-qual-1",
                "target_id": "artifact-strat-01",
                "metric_name": "rolling_drawdown_multiple",
                "criteria": copy.deepcopy(prog_crit),
            }
        j_item = evolution_journal_decision_item(copy.deepcopy(snap["owner_decisions"][-1]))
        assert j_item is not None
        j_item["subject_class"] = "strategy"
        snap["bff_journal"]["data"]["items"] = [j_item]
        j_sum = evolution_journal_summary([j_item], 1)
        snap["bff_journal"]["data"]["summary"] = {
            "total_items": j_sum["total_items"],
            "returned_items": j_sum["returned_items"],
            "decision_count": j_sum["decision_count"],
        }
        snap["bff_journal"]["page_info"] = {"total": 1, "page_size": 4, "next_page_token": None}
        return snap

    def _assert_fail(
        label: str,
        snap: Dict[str, Any],
        expected_cli: str,
        expected_bff_only: Optional[str] = None,
    ) -> None:
        rc, out_cli = _run_cli_snapshot(tmp_path, label, snap)
        assert rc == 1, label
        assert out_cli["passed"] is False, label
        assert any(expected_cli in f for f in out_cli["failures"]), (label, out_cli["failures"])
        _assert_links_unverifiable(out_cli)

        http_both = verifier.verify_http(
            bff_url="http://bff.local",
            evolution_url="http://evolution.local",
            postmortems_url="http://postmortems.local",
            tenant_id=TENANT,
            page_size=4,
            requester=_make_fixed_clock_snapshot_requester(snap),
            clock=fixed_clock,
        )
        assert http_both["passed"] is False, label
        assert any(expected_cli in f for f in http_both["failures"]), (label, http_both["failures"])
        _assert_links_unverifiable(http_both)

        if expected_bff_only is not None:
            http_bff = verifier.verify_http(
                bff_url="http://bff.local",
                tenant_id=TENANT,
                page_size=4,
                requester=_make_fixed_clock_snapshot_requester(snap),
                clock=fixed_clock,
            )
            assert http_bff["passed"] is False, label
            assert any(expected_bff_only in f for f in http_bff["failures"]), (label, http_bff["failures"])
            _assert_links_unverifiable(http_bff)

    # 2a: Exact Codex repro - BFF-only observed_value=0.01 (gte 1.0) while owner & report observed=1.5
    snap_2a = _base_r17_f2(include_rts_evidence=True)
    snap_2a["bff_decisions_pages"][0]["items"][0]["threshold_snapshots"][0]["observed_value"] = 0.01
    _assert_fail(
        "r17_f2_bff_observed_001_with_report_obs",
        snap_2a,
        "owner_bff_mismatch:decisions:field_differs:dec-qual-1",
        expected_bff_only="real_threshold_signal_snapshot_mismatch",
    )

    # Also fail BFF-only HTTP when report criteria[0] omits observed/threshold (non-breaching 0.01 >= 1.0)
    snap_2a_no_obs = _base_r17_f2(include_rts_evidence=False)
    snap_2a_no_obs["bff_decisions_pages"][0]["items"][0]["threshold_snapshots"][0]["observed_value"] = 0.01
    _assert_fail(
        "r17_f2_bff_observed_001_no_report_obs",
        snap_2a_no_obs,
        "owner_bff_mismatch:decisions:field_differs:dec-qual-1",
        expected_bff_only="real_threshold_signal_not_breached",
    )

    # 2b: BFF-only threshold_value=2.0 and BFF-only comparator=lte
    snap_2b_thr = _base_r17_f2(include_rts_evidence=True)
    snap_2b_thr["bff_decisions_pages"][0]["items"][0]["threshold_snapshots"][0]["threshold_value"] = 2.0
    _assert_fail(
        "r17_f2_bff_threshold_value_2",
        snap_2b_thr,
        "owner_bff_mismatch:decisions:field_differs:dec-qual-1",
        expected_bff_only="real_threshold_signal_snapshot_mismatch",
    )
    snap_2b_cmp = _base_r17_f2(include_rts_evidence=True)
    snap_2b_cmp["bff_decisions_pages"][0]["items"][0]["threshold_snapshots"][0]["comparator"] = "lte"
    _assert_fail(
        "r17_f2_bff_comparator_lte",
        snap_2b_cmp,
        "owner_bff_mismatch:decisions:field_differs:dec-qual-1",
        expected_bff_only="real_threshold_signal_snapshot_mismatch",
    )

    # 2c: Exact Codex repro - owner appends same-ID decision with different observed_value=0.01
    snap_2c = _base_r17_f2(include_rts_evidence=True)
    dup_bad = copy.deepcopy(snap_2c["owner_decisions"][0])
    dup_bad["threshold_snapshots"][0]["observed_value"] = 0.01
    snap_2c["owner_decisions"].append(dup_bad)
    _assert_fail(
        "r17_f2_owner_conflicting_dup_observed",
        snap_2c,
        "conflicting_duplicate_decision:owner:dec-qual-1",
    )

    # 2d: Journal embedded decision mutating observed_value / threshold_value / comparator
    for field, bad_val in (
        ("observed_value", 0.01),
        ("threshold_value", 2.0),
        ("comparator", "lte"),
    ):
        snap_2d = _base_r17_f2(include_rts_evidence=True)
        snap_2d["bff_journal"]["data"]["items"][0]["decision"]["threshold_snapshots"][0][field] = bad_val
        _assert_fail(
            f"r17_f2_journal_{field}",
            snap_2d,
            "journal_decision_mismatch:owner:decision:dec-approved-8:threshold_snapshots_differ",
            expected_bff_only="journal_decision_mismatch:bff:decision:dec-approved-8:threshold_snapshots_differ",
        )

    # 2e: Positive companion - identical duplicate dec-qual-1 deduplicates cleanly
    snap_2e = _base_r17_f2(include_rts_evidence=True)
    snap_2e["owner_decisions"].append(copy.deepcopy(snap_2e["owner_decisions"][0]))
    rc_pos, out_pos = _run_cli_snapshot(tmp_path, "r17_f2_pos_identical_dup", snap_2e)
    assert rc_pos == 0, out_pos["failures"]
    assert out_pos["passed"] is True
    assert out_pos["decisions"]["duplicates_removed"] == 1
    assert out_pos["forbidden_program_links"]["zero_forbidden_links_verified"] is True

    http_pos = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_make_fixed_clock_snapshot_requester(snap_2e),
        clock=fixed_clock,
    )
    assert http_pos["passed"] is True, http_pos["failures"]
    assert http_pos["decisions"]["duplicates_removed"] == 1
    assert http_pos["forbidden_program_links"]["zero_forbidden_links_verified"] is True


def test_round17_finding3_journal_summary_decision_count(tmp_path: Path) -> None:
    from services.control_plane.bff.evolution.service import (
        evolution_journal_decision_item,
        evolution_journal_summary,
    )

    fixed_now = datetime(2026, 12, 14, 2, 0, 0, tzinfo=timezone.utc)
    fixed_clock = lambda: fixed_now  # noqa: E731

    def _assert_fail_all(label: str, snap: Dict[str, Any], expected_substr: str) -> None:
        rc, out_cli = _run_cli_snapshot(tmp_path, label, snap)
        assert rc == 1, label
        assert out_cli["passed"] is False, label
        assert any(expected_substr in f for f in out_cli["failures"]), (label, out_cli["failures"])
        _assert_links_unverifiable(out_cli)

        for evo_url, pm_url in (
            ("http://evolution.local", "http://postmortems.local"),
            (None, None),
        ):
            res_http = verifier.verify_http(
                bff_url="http://bff.local",
                evolution_url=evo_url,
                postmortems_url=pm_url,
                tenant_id=TENANT,
                page_size=4,
                requester=_make_fixed_clock_snapshot_requester(snap),
                clock=fixed_clock,
            )
            assert res_http["passed"] is False, (label, evo_url)
            assert any(expected_substr in f for f in res_http["failures"]), (label, evo_url, res_http["failures"])
            _assert_links_unverifiable(res_http)

    # 3a: Exact Codex repro - 1 history decision item yet summary.decision_count=8
    snap_3a = _positive_snapshot()
    j_item_8 = evolution_journal_decision_item(copy.deepcopy(snap_3a["owner_decisions"][-1]))
    assert j_item_8 is not None
    j_item_8["subject_class"] = "strategy"
    snap_3a["bff_journal"]["data"]["items"] = [j_item_8]
    snap_3a["bff_journal"]["data"]["summary"] = {
        "total_items": 1,
        "returned_items": 1,
        "decision_count": 8,
    }
    snap_3a["bff_journal"]["page_info"] = {"total": 1, "page_size": 4, "next_page_token": None}
    _assert_fail_all(
        "r17_f3_one_item_decision_count_8",
        snap_3a,
        "malformed_source:bff_journal:summary_decision_count_mismatch:1!=8",
    )

    # 3b: Exact Codex repro - empty Journal page reporting decision_count=1
    snap_3b = _positive_snapshot()
    snap_3b["bff_journal"]["data"]["summary"] = {
        "total_items": 0,
        "returned_items": 0,
        "decision_count": 1,
    }
    _assert_fail_all(
        "r17_f3_empty_page_decision_count_1",
        snap_3b,
        "summary_decision_count_gt_total:1>0",
    )

    # 3c: Multi-page Journal cross-page decision_count drift (5 vs 4)
    base_snap = _positive_snapshot()
    j_items_5 = []
    for d in base_snap["owner_decisions"][:5]:
        it = evolution_journal_decision_item(copy.deepcopy(d))
        assert it is not None
        j_items_5.append(it)
    snap_3c = copy.deepcopy(base_snap)
    snap_3c.pop("bff_journal", None)
    snap_3c["bff_journal_pages"] = [
        {
            "data": {
                "id": "management_evolution_journal",
                "items": copy.deepcopy(j_items_5[:4]),
                "summary": {"total_items": 5, "returned_items": 4, "decision_count": 5},
                "auto_proposal_counts": copy.deepcopy(base_snap["bff_journal"]["data"]["auto_proposal_counts"]),
            },
            "page_info": {"next_page_token": "4", "total": 5, "page_size": 4},
            "meta": copy.deepcopy(base_snap["bff_journal"]["meta"]),
        },
        {
            "data": {
                "id": "management_evolution_journal",
                "items": copy.deepcopy(j_items_5[4:]),
                "summary": {"total_items": 5, "returned_items": 1, "decision_count": 4},
                "auto_proposal_counts": copy.deepcopy(base_snap["bff_journal"]["data"]["auto_proposal_counts"]),
            },
            "page_info": {"next_page_token": None, "total": 5, "page_size": 4},
            "meta": copy.deepcopy(base_snap["bff_journal"]["meta"]),
        },
    ]

    def _page_req(pages: List[Dict[str, Any]]) -> Any:
        base_req = _make_fixed_clock_snapshot_requester(base_snap)

        def _req(kind: str, path: str) -> Any:
            parsed = urlparse(path)
            if kind == "bff" and parsed.path == "/bff/management/evolution-journal":
                qs = parse_qs(parsed.query)
                idx = 1 if qs.get("page_token", [None])[0] in ("2", "4") else 0
                return copy.deepcopy(pages[idx])
            return base_req(kind, path)

        return _req

    rc_3c, out_3c = _run_cli_snapshot(tmp_path, "r17_f3_cross_page_drift", snap_3c)
    assert rc_3c == 1
    assert out_3c["passed"] is False
    assert "window_drift:bff_journal:summary_decision_count_changed_across_pages" in out_3c["failures"]
    _assert_links_unverifiable(out_3c)

    http_3c = verifier.verify_http(
        bff_url="http://bff.local",
        evolution_url="http://evolution.local",
        postmortems_url="http://postmortems.local",
        tenant_id=TENANT,
        page_size=4,
        requester=_page_req(snap_3c["bff_journal_pages"]),
        clock=fixed_clock,
    )
    assert http_3c["passed"] is False
    assert "window_drift:bff_journal:summary_decision_count_changed_across_pages" in http_3c["failures"]
    _assert_links_unverifiable(http_3c)

    # 3d: Invalid summary.decision_count (bool True, negative -1, and conflicting by_type)
    for label, bad_summary, expected in (
        ("bool_true", {"total_items": 1, "returned_items": 1, "decision_count": True}, "invalid_summary_decision_count"),
        ("negative", {"total_items": 1, "returned_items": 1, "decision_count": -1}, "invalid_summary_decision_count"),
        (
            "by_type_mismatch",
            {"total_items": 1, "returned_items": 1, "decision_count": 1, "by_type": {"evolution_decision": 2}},
            "summary_by_type_decision_count_mismatch",
        ),
    ):
        snap_3d = copy.deepcopy(snap_3a)
        snap_3d["bff_journal"]["data"]["summary"] = bad_summary
        _assert_fail_all(f"r17_f3_{label}", snap_3d, expected)

    # 3e: Positive multi-page mixed Journal (4 evolution_decision + 1 postmortem across 2 pages;
    # summary.total_items=5, decision_count=4, independent of global auto_proposal_counts.total=7)
    j_decs_4 = []
    for d in base_snap["owner_decisions"][:4]:
        jd = evolution_journal_decision_item(copy.deepcopy(d))
        assert jd is not None
        j_decs_4.append(jd)
    j_pm = {
        "journal_id": "postmortem:pm-pub-r17",
        "entry_type": "postmortem",
        "source_id": "pm-pub-r17",
        "status": "published",
        "occurred_at": DEC_CREATED_STR,
        "postmortem": {"postmortem_id": "pm-pub-r17", "tenant_id": TENANT, "status": "published"},
    }
    mixed_all = [*j_decs_4, j_pm]
    mixed_sum = evolution_journal_summary(mixed_all, len(mixed_all))
    assert mixed_sum["total_items"] == 5
    assert mixed_sum["decision_count"] == 4
    mixed_pages = [
        {
            "data": {
                "id": "management_evolution_journal",
                "items": copy.deepcopy(mixed_all[:4]),
                "summary": {
                    "total_items": mixed_sum["total_items"],
                    "returned_items": 4,
                    "decision_count": mixed_sum["decision_count"],
                    "by_type": mixed_sum["by_type"],
                },
                "auto_proposal_counts": copy.deepcopy(base_snap["bff_journal"]["data"]["auto_proposal_counts"]),
            },
            "page_info": {"next_page_token": "4", "total": 5, "page_size": 4},
            "meta": copy.deepcopy(base_snap["bff_journal"]["meta"]),
        },
        {
            "data": {
                "id": "management_evolution_journal",
                "items": copy.deepcopy(mixed_all[4:]),
                "summary": {
                    "total_items": mixed_sum["total_items"],
                    "returned_items": 1,
                    "decision_count": mixed_sum["decision_count"],
                    "by_type": mixed_sum["by_type"],
                },
                "auto_proposal_counts": copy.deepcopy(base_snap["bff_journal"]["data"]["auto_proposal_counts"]),
            },
            "page_info": {"next_page_token": None, "total": 5, "page_size": 4},
            "meta": copy.deepcopy(base_snap["bff_journal"]["meta"]),
        },
    ]
    snap_3e = copy.deepcopy(base_snap)
    snap_3e.pop("bff_journal", None)
    snap_3e["bff_journal_pages"] = copy.deepcopy(mixed_pages)
    rc_3e, out_3e = _run_cli_snapshot(tmp_path, "r17_f3_pos_mixed_multipage", snap_3e)
    assert rc_3e == 0, out_3e["failures"]
    assert out_3e["passed"] is True
    assert out_3e["journal_recount"]["recounted"]["total"] == 7
    assert out_3e["forbidden_program_links"]["zero_forbidden_links_verified"] is True

    for evo_url, pm_url in (
        ("http://evolution.local", "http://postmortems.local"),
        (None, None),
    ):
        http_3e = verifier.verify_http(
            bff_url="http://bff.local",
            evolution_url=evo_url,
            postmortems_url=pm_url,
            tenant_id=TENANT,
            page_size=4,
            requester=_page_req(mixed_pages),
            clock=fixed_clock,
        )
        assert http_3e["passed"] is True, (evo_url, http_3e["failures"])
        assert http_3e["journal_recount"]["recounted"]["total"] == 7
        assert http_3e["forbidden_program_links"]["zero_forbidden_links_verified"] is True


# ---------------------------------------------------------------------------
# 24. Review-round-18 regression checks (Findings 1-3)
# ---------------------------------------------------------------------------


def test_round18_finding1_auto_qualified_created_at_lower_bound(tmp_path: Path) -> None:
    fixed_now = datetime(2026, 12, 14, 2, 0, 0, tzinfo=timezone.utc)
    fixed_clock = lambda: fixed_now  # noqa: E731

    def _base_r18_f1(
        *,
        prog_created_at: str,
        row_drafted: bool = True,
        dec_created_at: str = DEC_CREATED_STR,
        qual_evaluated_at: str = EVAL_AT_STR,
        qual_policy_version: str = "2026-11-05.1",
    ) -> Dict[str, Any]:
        snap = _positive_snapshot()
        snap["owner_decisions"][0]["created_at"] = dec_created_at
        snap["owner_decisions"][0]["updated_at"] = dec_created_at
        snap["bff_decisions_pages"][0]["items"][0]["created_at"] = dec_created_at
        snap["bff_decisions_pages"][0]["items"][0]["updated_at"] = dec_created_at

        snap["owner_qualification_pages"][0]["items"][0]["drafted"] = row_drafted
        snap["bff_qualification_pages"][0]["data"]["items"][0]["drafted"] = row_drafted
        drafted_count = 1 if row_drafted else 0
        for qp in snap["owner_qualification_pages"]:
            qp["drafted"] = drafted_count
        for qp in snap["bff_qualification_pages"]:
            qp["data"]["drafted"] = drafted_count

        for prog in (snap["owner_programs"][0], snap["bff_programs_pages"][0]["items"][0]):
            prog["created_at"] = prog_created_at
            prog["qualification"] = {
                "decision_id": "dec-qual-1",
                "policy_version": qual_policy_version,
                "evaluated_at": qual_evaluated_at,
                "target_id": "artifact-strat-01",
                "metric_name": "rolling_drawdown_multiple",
                "criteria": _criteria(failing=None),
            }
        return snap

    def _assert_fail_all(label: str, snap: Dict[str, Any], expected_substr: str) -> None:
        rc, out_cli = _run_cli_snapshot(tmp_path, label, snap)
        assert rc == 1, label
        assert out_cli["passed"] is False, label
        assert any(expected_substr in f for f in out_cli["failures"]), (label, out_cli["failures"])
        _assert_links_unverifiable(out_cli)

        for evo_url, pm_url in (
            ("http://evolution.local", "http://postmortems.local"),
            (None, None),
        ):
            res_http = verifier.verify_http(
                bff_url="http://bff.local",
                evolution_url=evo_url,
                postmortems_url=pm_url,
                tenant_id=TENANT,
                page_size=4,
                requester=_make_fixed_clock_snapshot_requester(snap),
                clock=fixed_clock,
            )
            assert res_http["passed"] is False, (label, evo_url)
            assert any(expected_substr in f for f in res_http["failures"]), (label, evo_url, res_http["failures"])
            _assert_links_unverifiable(res_http)

    # 1a: Exact Codex repro - prog-auto-1.created_at=2025-12-14T01:59:00Z (before 2026 dec & eval)
    snap_1a = _base_r18_f1(prog_created_at="2025-12-14T01:59:00Z")
    _assert_fail_all("r18_f1_pre_dec_2025", snap_1a, "created_at_before_decision_created")
    _assert_fail_all("r18_f1_pre_eval_2025", snap_1a, "created_at_before_qualification_evaluated_at")

    # 1b: Exact Codex repro - prog-auto-1.created_at=2026-12-14T01:57:00Z (after 01:55 dec, before 01:59 eval)
    _assert_fail_all(
        "r18_f1_between_dec_and_eval",
        _base_r18_f1(prog_created_at="2026-12-14T01:57:00Z"),
        "created_at_before_qualification_evaluated_at",
    )

    # 1c: Historical replay with created_at before its own qualification.evaluated_at must still fail
    _assert_fail_all(
        "r18_f1_replay_created_before_eval",
        _base_r18_f1(
            row_drafted=False,
            dec_created_at="2025-12-14T01:55:00Z",
            qual_evaluated_at="2025-12-14T01:59:00Z",
            qual_policy_version="2025-11-01.0",
            prog_created_at="2025-12-14T01:57:00Z",
        ),
        "created_at_before_qualification_evaluated_at",
    )

    # 1d: Positive companion - legal historical replay (dec <= eval <= created < latest sweep)
    snap_1d = _base_r18_f1(
        row_drafted=False,
        dec_created_at="2025-12-14T01:55:00Z",
        qual_evaluated_at="2025-12-14T01:59:00Z",
        qual_policy_version="2025-11-01.0",
        prog_created_at="2025-12-14T01:59:00Z",
    )
    rc_1d, out_1d = _run_cli_snapshot(tmp_path, "r18_f1_pos_replay", snap_1d)
    assert rc_1d == 0, out_1d["failures"]
    assert out_1d["passed"] is True
    assert out_1d["forbidden_program_links"]["zero_forbidden_links_verified"] is True

    for evo_url, pm_url in (
        ("http://evolution.local", "http://postmortems.local"),
        (None, None),
    ):
        http_1d = verifier.verify_http(
            bff_url="http://bff.local",
            evolution_url=evo_url,
            postmortems_url=pm_url,
            tenant_id=TENANT,
            page_size=4,
            requester=_make_fixed_clock_snapshot_requester(snap_1d),
            clock=fixed_clock,
        )
        assert http_1d["passed"] is True, (evo_url, http_1d["failures"])
        assert http_1d["forbidden_program_links"]["zero_forbidden_links_verified"] is True


def test_round18_finding2_rts_empty_snapshots_and_null_breached(tmp_path: Path) -> None:
    fixed_now = datetime(2026, 12, 14, 2, 0, 0, tzinfo=timezone.utc)
    fixed_clock = lambda: fixed_now  # noqa: E731

    def _assert_fail_all(label: str, snap: Dict[str, Any], expected_substr: str) -> None:
        rc, out_cli = _run_cli_snapshot(tmp_path, label, snap)
        assert rc == 1, label
        assert out_cli["passed"] is False, label
        assert any(expected_substr in f for f in out_cli["failures"]), (label, out_cli["failures"])
        _assert_links_unverifiable(out_cli)

        for evo_url, pm_url in (
            ("http://evolution.local", "http://postmortems.local"),
            (None, None),
        ):
            res_http = verifier.verify_http(
                bff_url="http://bff.local",
                evolution_url=evo_url,
                postmortems_url=pm_url,
                tenant_id=TENANT,
                page_size=4,
                requester=_make_fixed_clock_snapshot_requester(snap),
                clock=fixed_clock,
            )
            assert res_http["passed"] is False, (label, evo_url)
            assert any(expected_substr in f for f in res_http["failures"]), (label, evo_url, res_http["failures"])
            _assert_links_unverifiable(res_http)

    # 2a: Exact Codex repro - dec-qual-1 threshold_snapshots=[] with top-level metric_name & signal_type
    snap_2a = _positive_snapshot()
    for dec in (snap_2a["owner_decisions"][0], snap_2a["bff_decisions_pages"][0]["items"][0]):
        dec["threshold_snapshots"] = []
        dec["metric_name"] = "rolling_drawdown_multiple"
        dec["signal_type"] = "performance_degradation"
    _assert_fail_all(
        "r18_f2_empty_snaps_top_level_fallback",
        snap_2a,
        "real_threshold_signal_passed_without_threshold_snapshots",
    )

    # 2b: Exact Codex repro - dec-qual-1 snapshot.breached=None (and omitted breached key)
    snap_2b_null = _positive_snapshot()
    for dec in (snap_2b_null["owner_decisions"][0], snap_2b_null["bff_decisions_pages"][0]["items"][0]):
        dec["threshold_snapshots"][0]["breached"] = None
    _assert_fail_all(
        "r18_f2_snapshot_breached_null",
        snap_2b_null,
        "real_threshold_signal_not_breached",
    )

    snap_2b_omitted = _positive_snapshot()
    for dec in (snap_2b_omitted["owner_decisions"][0], snap_2b_omitted["bff_decisions_pages"][0]["items"][0]):
        dec["threshold_snapshots"][0].pop("breached", None)
    _assert_fail_all(
        "r18_f2_snapshot_breached_omitted",
        snap_2b_omitted,
        "real_threshold_signal_not_breached",
    )

    # 2c: Positive companion - legal failed empty-array (dec-other-5) preserves Journal fallback
    snap_2c = _positive_snapshot()
    for dec in (snap_2c["owner_decisions"][4], snap_2c["bff_decisions_pages"][1]["items"][0]):
        dec["threshold_snapshots"] = []
        dec["metric_name"] = "custom_metric_x"
        dec["signal_type"] = "custom_unclassified"
    for q_row in (
        snap_2c["owner_qualification_pages"][1]["items"][1],
        snap_2c["bff_qualification_pages"][1]["data"]["items"][1],
    ):
        q_row["metric_name"] = None
        q_row["criteria"][0]["observed"] = None
        q_row["criteria"][0]["threshold"] = None
    rc_2c, out_2c = _run_cli_snapshot(tmp_path, "r18_f2_pos_failed_empty", snap_2c)
    assert rc_2c == 0, out_2c["failures"]
    assert out_2c["passed"] is True
    assert out_2c["journal_recount"]["recounted"]["other"] == 1
    assert out_2c["forbidden_program_links"]["zero_forbidden_links_verified"] is True

    for evo_url, pm_url in (
        ("http://evolution.local", "http://postmortems.local"),
        (None, None),
    ):
        http_2c = verifier.verify_http(
            bff_url="http://bff.local",
            evolution_url=evo_url,
            postmortems_url=pm_url,
            tenant_id=TENANT,
            page_size=4,
            requester=_make_fixed_clock_snapshot_requester(snap_2c),
            clock=fixed_clock,
        )
        assert http_2c["passed"] is True, (evo_url, http_2c["failures"])
        assert http_2c["journal_recount"]["recounted"]["other"] == 1
        assert http_2c["forbidden_program_links"]["zero_forbidden_links_verified"] is True


def test_round18_finding3_duplicate_auto_qualified_program_per_decision(tmp_path: Path) -> None:
    fixed_now = datetime(2026, 12, 14, 2, 0, 0, tzinfo=timezone.utc)
    fixed_clock = lambda: fixed_now  # noqa: E731

    def _assert_fail_all(label: str, snap: Dict[str, Any], expected_substr: str) -> None:
        rc, out_cli = _run_cli_snapshot(tmp_path, label, snap)
        assert rc == 1, label
        assert out_cli["passed"] is False, label
        assert any(expected_substr in f for f in out_cli["failures"]), (label, out_cli["failures"])
        _assert_links_unverifiable(out_cli)

        for evo_url, pm_url in (
            ("http://evolution.local", "http://postmortems.local"),
            (None, None),
        ):
            res_http = verifier.verify_http(
                bff_url="http://bff.local",
                evolution_url=evo_url,
                postmortems_url=pm_url,
                tenant_id=TENANT,
                page_size=4,
                requester=_make_fixed_clock_snapshot_requester(snap),
                clock=fixed_clock,
            )
            assert res_http["passed"] is False, (label, evo_url)
            assert any(expected_substr in f for f in res_http["failures"]), (label, evo_url, res_http["failures"])
            _assert_links_unverifiable(res_http)

    # 3a: Exact Codex repro - owner_programs[1] and bff_programs_pages[1].items[0] replaced with prog-auto-3
    snap_3a = _positive_snapshot()
    dup_auto_owner = copy.deepcopy(snap_3a["owner_programs"][0])
    dup_auto_owner["program_id"] = "prog-auto-3"
    dup_auto_bff = copy.deepcopy(snap_3a["bff_programs_pages"][0]["items"][0])
    dup_auto_bff["program_id"] = "prog-auto-3"
    snap_3a["owner_programs"][1] = dup_auto_owner
    snap_3a["bff_programs_pages"][1]["items"][0] = dup_auto_bff
    _assert_fail_all(
        "r18_f3_cross_page_dup_auto",
        snap_3a,
        "duplicate_auto_qualified_program",
    )

    # 3b: Historical replay with cross-page duplicate auto_qualified program_id=prog-auto-3 must also fail
    snap_3b = copy.deepcopy(snap_3a)
    snap_3b["owner_qualification_pages"][0]["items"][0]["drafted"] = False
    snap_3b["bff_qualification_pages"][0]["data"]["items"][0]["drafted"] = False
    for qp in snap_3b["owner_qualification_pages"]:
        qp["drafted"] = 0
    for qp in snap_3b["bff_qualification_pages"]:
        qp["data"]["drafted"] = 0
    _assert_fail_all(
        "r18_f3_replay_cross_page_dup_auto",
        snap_3b,
        "duplicate_auto_qualified_program",
    )

    # 3c: Positive companions - baseline owner+BFF same program_id, legal historical replay, and manual co-link
    snap_replay_ok = _positive_snapshot()
    snap_replay_ok["owner_decisions"][0]["created_at"] = "2025-12-14T01:55:00Z"
    snap_replay_ok["owner_decisions"][0]["updated_at"] = "2025-12-14T01:55:00Z"
    snap_replay_ok["bff_decisions_pages"][0]["items"][0]["created_at"] = "2025-12-14T01:55:00Z"
    snap_replay_ok["bff_decisions_pages"][0]["items"][0]["updated_at"] = "2025-12-14T01:55:00Z"
    snap_replay_ok["owner_qualification_pages"][0]["items"][0]["drafted"] = False
    snap_replay_ok["bff_qualification_pages"][0]["data"]["items"][0]["drafted"] = False
    for qp in snap_replay_ok["owner_qualification_pages"]:
        qp["drafted"] = 0
    for qp in snap_replay_ok["bff_qualification_pages"]:
        qp["data"]["drafted"] = 0
    for prog in (snap_replay_ok["owner_programs"][0], snap_replay_ok["bff_programs_pages"][0]["items"][0]):
        prog["created_at"] = "2025-12-14T01:59:00Z"
        prog["qualification"]["evaluated_at"] = "2025-12-14T01:59:00Z"
        prog["qualification"]["policy_version"] = "2025-11-01.0"

    snap_manual_ok = _positive_snapshot()
    snap_manual_ok["owner_programs"][1]["source_decision_ids"].append("dec-qual-1")
    snap_manual_ok["bff_programs_pages"][1]["items"][0]["source_decision_ids"].append("dec-qual-1")

    for label, snap_case in (
        ("r18_f3_pos_baseline", _positive_snapshot()),
        ("r18_f3_pos_replay", snap_replay_ok),
        ("r18_f3_pos_manual_colink", snap_manual_ok),
    ):
        rc_ok, out_ok = _run_cli_snapshot(tmp_path, label, snap_case)
        assert rc_ok == 0, (label, out_ok["failures"])
        assert out_ok["passed"] is True
        assert out_ok["forbidden_program_links"]["zero_forbidden_links_verified"] is True

        for evo_url, pm_url in (
            ("http://evolution.local", "http://postmortems.local"),
            (None, None),
        ):
            http_ok = verifier.verify_http(
                bff_url="http://bff.local",
                evolution_url=evo_url,
                postmortems_url=pm_url,
                tenant_id=TENANT,
                page_size=4,
                requester=_make_fixed_clock_snapshot_requester(snap_case),
                clock=fixed_clock,
            )
            assert http_ok["passed"] is True, (label, evo_url, http_ok["failures"])
            assert http_ok["forbidden_program_links"]["zero_forbidden_links_verified"] is True


# ---------------------------------------------------------------------------
# 25. Review-round-19 regression checks (Findings 1-3)
# ---------------------------------------------------------------------------


def _r19_assert_fail_all(
    tmp_path: Path,
    label: str,
    snap: Mapping[str, Any],
    expected_substrings: Tuple[str, ...],
) -> None:
    fixed_now = datetime(2026, 12, 14, 2, 0, 0, tzinfo=timezone.utc)
    fixed_clock = lambda: fixed_now  # noqa: E731

    snap_res = verifier.verify_snapshot(copy.deepcopy(dict(snap)), tenant_id=TENANT)
    assert snap_res["passed"] is False, label
    for sub in expected_substrings:
        assert any(sub in f for f in snap_res["failures"]), (label, sub, snap_res["failures"])
    _assert_links_unverifiable(snap_res)

    rc, out_cli = _run_cli_snapshot(tmp_path, label, snap)
    assert rc == 1, label
    assert out_cli["passed"] is False, label
    for sub in expected_substrings:
        assert any(sub in f for f in out_cli["failures"]), (label, sub, out_cli["failures"])
    _assert_links_unverifiable(out_cli)

    for evo_url, pm_url in (
        ("http://evolution.local", "http://postmortems.local"),
        (None, None),
    ):
        res_http = verifier.verify_http(
            bff_url="http://bff.local",
            evolution_url=evo_url,
            postmortems_url=pm_url,
            tenant_id=TENANT,
            page_size=4,
            requester=_make_fixed_clock_snapshot_requester(snap),
            clock=fixed_clock,
        )
        assert res_http["passed"] is False, (label, evo_url)
        for sub in expected_substrings:
            assert any(sub in f for f in res_http["failures"]), (label, evo_url, sub, res_http["failures"])
        _assert_links_unverifiable(res_http)


def _r19_assert_pass_all(tmp_path: Path, label: str, snap: Mapping[str, Any]) -> None:
    fixed_now = datetime(2026, 12, 14, 2, 0, 0, tzinfo=timezone.utc)
    fixed_clock = lambda: fixed_now  # noqa: E731

    snap_res = verifier.verify_snapshot(copy.deepcopy(dict(snap)), tenant_id=TENANT)
    assert snap_res["passed"] is True, (label, snap_res["failures"])
    assert snap_res["failures"] == []
    assert snap_res["forbidden_program_links"]["zero_forbidden_links_verified"] is True

    rc, out_cli = _run_cli_snapshot(tmp_path, label, snap)
    assert rc == 0, (label, out_cli["failures"])
    assert out_cli["passed"] is True
    assert out_cli["failures"] == []
    assert out_cli["forbidden_program_links"]["zero_forbidden_links_verified"] is True

    for evo_url, pm_url in (
        ("http://evolution.local", "http://postmortems.local"),
        (None, None),
    ):
        http_res = verifier.verify_http(
            bff_url="http://bff.local",
            evolution_url=evo_url,
            postmortems_url=pm_url,
            tenant_id=TENANT,
            page_size=4,
            requester=_make_fixed_clock_snapshot_requester(snap),
            clock=fixed_clock,
        )
        assert http_res["passed"] is True, (label, evo_url, http_res["failures"])
        assert http_res["failures"] == []
        assert http_res["forbidden_program_links"]["zero_forbidden_links_verified"] is True


def test_round19_finding1_passed_rts_metric_snapshot_binding_and_policy_allowlist(tmp_path: Path) -> None:
    # 1a: Exact Codex repro - dec-qual-1 rolling_drawdown_multiple breached=False (0.5)
    # plus second snapshot rolling_sharpe_ratio breached=True (1.5 gte 1.0), keeping
    # report metric_name=rolling_drawdown_multiple and observed=None -> MUST FAIL
    snap_1a = _positive_snapshot()
    for dec in (snap_1a["owner_decisions"][0], snap_1a["bff_decisions_pages"][0]["items"][0]):
        dec["threshold_snapshots"] = [
            {
                "signal_type": "performance_degradation",
                "metric_name": "rolling_drawdown_multiple",
                "comparator": "gte",
                "observed_value": 0.5,
                "threshold_value": 1.0,
                "breached": False,
            },
            {
                "signal_type": "performance_degradation",
                "metric_name": "rolling_sharpe_ratio",
                "comparator": "gte",
                "observed_value": 1.5,
                "threshold_value": 1.0,
                "breached": True,
            },
        ]
    _r19_assert_fail_all(
        tmp_path,
        "r19_f1_mixed_snapshots_unbreached_dd",
        snap_1a,
        ("real_threshold_signal_not_breached", "auto_qualified_decision_not_breached"),
    )

    # 1b: Exact Codex repro - consistent rolling_sharpe_ratio across decision, report,
    # program qualification, and criteria observed/threshold under policy 2026-11-05.1 -> MUST FAIL
    def _build_consistent_sharpe(
        *,
        policy_version: str,
        row_drafted: bool = True,
        dec_created_at: str = DEC_CREATED_STR,
        prog_created_at: str = EVAL_AT_STR,
        qual_evaluated_at: str = EVAL_AT_STR,
    ) -> Dict[str, Any]:
        snap = _positive_snapshot()
        obs = {
            "signal_type": "performance_degradation",
            "metric_name": "rolling_sharpe_ratio",
            "observed_value": 1.5,
        }
        thr = {"comparator": "gte", "threshold_value": 1.0}
        for dec in (snap["owner_decisions"][0], snap["bff_decisions_pages"][0]["items"][0]):
            dec["created_at"] = dec_created_at
            dec["updated_at"] = dec_created_at
            dec["threshold_snapshots"] = [
                {
                    "signal_type": "performance_degradation",
                    "metric_name": "rolling_sharpe_ratio",
                    "comparator": "gte",
                    "observed_value": 1.5,
                    "threshold_value": 1.0,
                    "breached": True,
                }
            ]
        for q_page in snap["owner_qualification_pages"]:
            q_page["policy_version"] = policy_version
            q_page["drafted"] = 1 if row_drafted else 0
        for q_page in snap["bff_qualification_pages"]:
            q_page["data"]["policy_version"] = policy_version
            q_page["data"]["drafted"] = 1 if row_drafted else 0
        for q_row in (
            snap["owner_qualification_pages"][0]["items"][0],
            snap["bff_qualification_pages"][0]["data"]["items"][0],
        ):
            q_row["metric_name"] = "rolling_sharpe_ratio"
            q_row["drafted"] = row_drafted
            q_row["criteria"][0]["observed"] = dict(obs)
            q_row["criteria"][0]["threshold"] = dict(thr)
        prog_crit = _criteria(failing=None)
        prog_crit[0]["observed"] = dict(obs)
        prog_crit[0]["threshold"] = dict(thr)
        for prog in (snap["owner_programs"][0], snap["bff_programs_pages"][0]["items"][0]):
            prog["created_at"] = prog_created_at
            prog["qualification"] = {
                "decision_id": "dec-qual-1",
                "policy_version": policy_version,
                "evaluated_at": qual_evaluated_at,
                "target_id": "artifact-strat-01",
                "metric_name": "rolling_sharpe_ratio",
                "criteria": copy.deepcopy(prog_crit),
            }
        return snap

    _r19_assert_fail_all(
        tmp_path,
        "r19_f1_sharpe_disallowed_2026_11_05_1",
        _build_consistent_sharpe(policy_version="2026-11-05.1"),
        ("metric_not_in_policy_allowlist",),
    )

    # 1c: Historical policy_version 2025-11-01.0:
    # mixed unbreached rolling_drawdown_multiple + breached rolling_sharpe_ratio STILL fails,
    # while consistent rolling_sharpe_ratio passes all paths!
    snap_hist_mixed = copy.deepcopy(snap_1a)
    for q_page in snap_hist_mixed["owner_qualification_pages"]:
        q_page["policy_version"] = "2025-11-01.0"
        q_page["drafted"] = 0
    for q_page in snap_hist_mixed["bff_qualification_pages"]:
        q_page["data"]["policy_version"] = "2025-11-01.0"
        q_page["data"]["drafted"] = 0
    for q_row in (
        snap_hist_mixed["owner_qualification_pages"][0]["items"][0],
        snap_hist_mixed["bff_qualification_pages"][0]["data"]["items"][0],
    ):
        q_row["drafted"] = False
    for prog in (snap_hist_mixed["owner_programs"][0], snap_hist_mixed["bff_programs_pages"][0]["items"][0]):
        prog["qualification"]["policy_version"] = "2025-11-01.0"
    _r19_assert_fail_all(
        tmp_path,
        "r19_f1_hist_mixed_still_fails",
        snap_hist_mixed,
        ("real_threshold_signal_not_breached", "auto_qualified_decision_not_breached"),
    )

    snap_hist_ok = _build_consistent_sharpe(
        policy_version="2025-11-01.0",
        row_drafted=False,
        dec_created_at="2025-12-14T01:55:00Z",
        prog_created_at="2025-12-14T01:59:00Z",
        qual_evaluated_at="2025-12-14T01:59:00Z",
    )
    _r19_assert_pass_all(tmp_path, "r19_f1_hist_sharpe_pos", snap_hist_ok)

    # 1d: Legal failed row under 2026-11-05.1 using rolling_sharpe_ratio (unlinked, qualified=False) passes!
    snap_legal_failed = _positive_snapshot()
    for dec in (snap_legal_failed["owner_decisions"][1], snap_legal_failed["bff_decisions_pages"][0]["items"][1]):
        dec["threshold_snapshots"] = [
            {
                "signal_type": "performance_degradation",
                "metric_name": "rolling_sharpe_ratio",
                "comparator": "gte",
                "observed_value": 1.5,
                "threshold_value": 1.0,
                "breached": True,
            }
        ]
    for q_page in snap_legal_failed["owner_qualification_pages"]:
        q_page["counts_by_first_failing_criterion"] = {"real_threshold_signal": 5}
    for q_page in snap_legal_failed["bff_qualification_pages"]:
        q_page["data"]["counts_by_first_failing_criterion"] = {"real_threshold_signal": 5}
    for q_row in (
        snap_legal_failed["owner_qualification_pages"][0]["items"][1],
        snap_legal_failed["bff_qualification_pages"][0]["data"]["items"][1],
    ):
        q_row["metric_name"] = "rolling_sharpe_ratio"
        q_row["first_failing_criterion"] = "real_threshold_signal"
        q_row["criteria"] = _criteria(failing="real_threshold_signal", not_evaluated_after=True)
        q_row["criteria"][0]["observed"] = {
            "signal_type": "performance_degradation",
            "metric_name": "rolling_sharpe_ratio",
            "observed_value": 1.5,
        }
        q_row["criteria"][0]["threshold"] = {"comparator": "gte", "threshold_value": 1.0}
    _r19_assert_pass_all(tmp_path, "r19_f1_legal_failed_sharpe", snap_legal_failed)


def test_round19_finding2_qualified_row_auto_program_bidirectional_link_and_draft_error(
    tmp_path: Path,
) -> None:
    # 2a: Exact Codex repro - replay drafted=False, summary drafted=0, keep prog-auto-1,
    # remove dec-qual-1 program_id without draft_error -> MUST FAIL
    snap_2a = _positive_snapshot()
    for qp in snap_2a["owner_qualification_pages"]:
        qp["drafted"] = 0
    for qp in snap_2a["bff_qualification_pages"]:
        qp["data"]["drafted"] = 0
    for q_row in (
        snap_2a["owner_qualification_pages"][0]["items"][0],
        snap_2a["bff_qualification_pages"][0]["data"]["items"][0],
    ):
        q_row["drafted"] = False
        q_row["program_id"] = None
    _r19_assert_fail_all(
        tmp_path,
        "r19_f2_missing_program_id_no_draft_error",
        snap_2a,
        ("qualified_without_program_id", "auto_program_missing_from_qualification_row"),
    )

    # 2b: Malformed / contradictory draft_error cases + zero synthetic marker echo
    snap_blank_de = copy.deepcopy(snap_2a)
    for q_row in (
        snap_blank_de["owner_qualification_pages"][0]["items"][0],
        snap_blank_de["bff_qualification_pages"][0]["data"]["items"][0],
    ):
        q_row["draft_error"] = "   "
    _r19_assert_fail_all(tmp_path, "r19_f2_blank_draft_error", snap_blank_de, ("invalid_draft_error",))

    secret_marker = "Bearer r19-secret-draft-error-token"
    snap_de_drafted = _positive_snapshot()
    for q_row in (
        snap_de_drafted["owner_qualification_pages"][0]["items"][0],
        snap_de_drafted["bff_qualification_pages"][0]["data"]["items"][0],
    ):
        q_row["draft_error"] = secret_marker
    res_secret = verifier.verify_snapshot(copy.deepcopy(snap_de_drafted), tenant_id=TENANT)
    assert res_secret["passed"] is False
    assert any("draft_error_with_drafted_true" in f for f in res_secret["failures"])
    assert any("draft_error_with_program_id" in f for f in res_secret["failures"])
    assert secret_marker not in json.dumps(res_secret)
    assert "Bearer" not in json.dumps(res_secret)
    _r19_assert_fail_all(
        tmp_path,
        "r19_f2_draft_error_with_drafted_true",
        snap_de_drafted,
        ("draft_error_with_drafted_true", "draft_error_with_program_id"),
    )

    snap_unqual_de = _positive_snapshot()
    for q_row in (
        snap_unqual_de["owner_qualification_pages"][0]["items"][1],
        snap_unqual_de["bff_qualification_pages"][0]["data"]["items"][1],
    ):
        q_row["draft_error"] = "UnexpectedError"
    _r19_assert_fail_all(
        tmp_path,
        "r19_f2_unqualified_with_draft_error",
        snap_unqual_de,
        ("unqualified_with_draft_error",),
    )

    # 2c: Positive companions:
    # (i) Legal replay: drafted=False, summary drafted=0, program_id="prog-auto-1", prog-auto-1 present
    snap_legal_replay = _positive_snapshot()
    for qp in snap_legal_replay["owner_qualification_pages"]:
        qp["drafted"] = 0
    for qp in snap_legal_replay["bff_qualification_pages"]:
        qp["data"]["drafted"] = 0
    for q_row in (
        snap_legal_replay["owner_qualification_pages"][0]["items"][0],
        snap_legal_replay["bff_qualification_pages"][0]["data"]["items"][0],
    ):
        q_row["drafted"] = False
        q_row["program_id"] = "prog-auto-1"
    _r19_assert_pass_all(tmp_path, "r19_f2_pos_replay_with_program_id", snap_legal_replay)

    # (ii) Legal explicit draft_error with program_id=None, drafted=False, summary drafted=0
    # both when prog-auto-1 already existed (submit error on replay) and when prog-auto-1 was not created
    snap_de_with_prog = copy.deepcopy(snap_2a)
    for q_row in (
        snap_de_with_prog["owner_qualification_pages"][0]["items"][0],
        snap_de_with_prog["bff_qualification_pages"][0]["data"]["items"][0],
    ):
        q_row["draft_error"] = "ProgramConflictError"
    _r19_assert_pass_all(tmp_path, "r19_f2_pos_draft_error_existing_prog", snap_de_with_prog)

    snap_de_no_prog = copy.deepcopy(snap_de_with_prog)
    snap_de_no_prog["owner_programs"] = [snap_de_no_prog["owner_programs"][1]]
    snap_de_no_prog["bff_programs_pages"] = [
        {
            "items": [copy.deepcopy(snap_de_no_prog["bff_programs_pages"][1]["items"][0])],
            "page_info": {"next_page_token": None},
            "meta": {"snapshot_at": NOW_STR, "surfaces": {"evolution_programs": {"status": "ok"}}},
        }
    ]
    res_de_no_prog = verifier.verify_snapshot(copy.deepcopy(snap_de_no_prog), tenant_id=TENANT)
    assert res_de_no_prog["passed"] is True, res_de_no_prog["failures"]
    assert res_de_no_prog["forbidden_program_links"]["zero_forbidden_links_verified"] is True


def test_round19_finding3_auto_qualified_source_decision_ids_exact_match(tmp_path: Path) -> None:
    # 3a: Exact Codex repro - prog-auto-1 source_decision_ids includes dec-approved-8
    # with dec-approved-8 threshold_snapshots=[], while qualification.decision_id="dec-qual-1" -> MUST FAIL
    snap_3a = _positive_snapshot()
    for dec in (snap_3a["owner_decisions"][-1], snap_3a["bff_decisions_pages"][1]["items"][-1]):
        dec["threshold_snapshots"] = []
    for prog in (snap_3a["owner_programs"][0], snap_3a["bff_programs_pages"][0]["items"][0]):
        prog["source_decision_ids"] = ["dec-qual-1", "dec-approved-8"]
    _r19_assert_fail_all(
        tmp_path,
        "r19_f3_extra_source_decision_empty_snaps",
        snap_3a,
        ("auto_qualified_source_decision_ids_mismatch", "auto_qualified_decision_missing_metric"),
    )

    # 3b: Extra source_decision_id on auto_qualified program still fails even if dec-approved-8 has valid snapshots
    snap_3b = _positive_snapshot()
    for prog in (snap_3b["owner_programs"][0], snap_3b["bff_programs_pages"][0]["items"][0]):
        prog["source_decision_ids"] = ["dec-qual-1", "dec-approved-8"]
    _r19_assert_fail_all(
        tmp_path,
        "r19_f3_extra_source_decision_with_snaps",
        snap_3b,
        ("auto_qualified_source_decision_ids_mismatch",),
    )

    # 3c: Positive companion - manual program retains multi-decision links and empty threshold_snapshots
    snap_3c = _positive_snapshot()
    for dec in (snap_3c["owner_decisions"][-1], snap_3c["bff_decisions_pages"][1]["items"][-1]):
        dec["threshold_snapshots"] = []
    for prog in (snap_3c["owner_programs"][1], snap_3c["bff_programs_pages"][1]["items"][0]):
        prog["source_decision_ids"] = ["dec-approved-8", "dec-qual-1"]
    _r19_assert_pass_all(tmp_path, "r19_f3_pos_manual_multi_source", snap_3c)


# ---------------------------------------------------------------------------
# 26. Review-round-20 regression checks (Findings 1-3)
# ---------------------------------------------------------------------------


def test_round20_finding1_journal_mutation_review_identity_and_reverse_links(
    tmp_path: Path,
) -> None:
    from services.control_plane.bff.evolution.service import (
        evolution_journal_decision_item,
        evolution_journal_summary,
    )

    def _snap_with_dec2_mutation_review() -> Dict[str, Any]:
        snap = _positive_snapshot()
        dec2 = copy.deepcopy(snap["owner_decisions"][1])
        j_item = evolution_journal_decision_item(dec2)
        assert j_item is not None
        j_item["subject_class"] = "strategy"
        j_item["mutation_review"] = {
            "decision_id": dec2["decision_id"],
            "target_type": dec2["target_type"],
            "target_id": dec2["target_id"],
            "target_version": dec2["target_version"],
            "action_type": dec2["action_type"],
            "decision_state": dec2["decision_state"],
            "risk_level": dec2["risk_level"],
            "created_at": dec2["created_at"],
            "proposed_changes": {"summary": ""},
            "evidence_class": j_item["evidence_class"],
            "metadata": copy.deepcopy(dec2["metadata"]),
            "approval_decision": None,
        }
        snap["bff_journal"]["data"]["items"] = [j_item]
        j_sum = evolution_journal_summary([j_item], 1)
        snap["bff_journal"]["data"]["summary"] = {
            **j_sum,
            "decision_count": 1,
            "by_type": {"evolution_decision": 1},
        }
        snap["bff_journal"]["page_info"]["total"] = 1
        return snap

    # 1a: Exact Codex repro - only set mutation_review.metadata.program_id = "prog-manual-2" -> MUST FAIL
    snap_1a = _snap_with_dec2_mutation_review()
    snap_1a["bff_journal"]["data"]["items"][0]["mutation_review"]["metadata"]["program_id"] = "prog-manual-2"
    _r19_assert_fail_all(
        tmp_path,
        "r20_f1_mr_metadata_program_id",
        snap_1a,
        ("forbidden_program_link:unqualified:1", "program_ref_differ"),
    )

    # 1b: Exact Codex repro - only swap mutation_review.decision_id = "dec-followup-3" -> MUST FAIL
    snap_1b = _snap_with_dec2_mutation_review()
    snap_1b["bff_journal"]["data"]["items"][0]["mutation_review"]["decision_id"] = "dec-followup-3"
    _r19_assert_fail_all(
        tmp_path,
        "r20_f1_mr_decision_id_swapped",
        snap_1b,
        ("mutation_review_source_id_mismatch", "mutation_review_decision_id_mismatch"),
    )

    # 1c: Synthetic Bearer marker in mutation_review fields -> fails with zero marker/Bearer echo
    secret_marker = "Bearer r20-secret-mr-token"
    for field_kind in ("program_id", "decision_id"):
        snap_1c = _snap_with_dec2_mutation_review()
        if field_kind == "program_id":
            snap_1c["bff_journal"]["data"]["items"][0]["mutation_review"]["metadata"]["program_id"] = secret_marker
        else:
            snap_1c["bff_journal"]["data"]["items"][0]["mutation_review"]["decision_id"] = secret_marker
        res_secret = verifier.verify_snapshot(copy.deepcopy(snap_1c), tenant_id=TENANT)
        assert res_secret["passed"] is False, field_kind
        _assert_links_unverifiable(res_secret)
        dumped = json.dumps(res_secret)
        assert secret_marker not in dumped
        assert "Bearer" not in dumped

    # 1d: Positive companion - unmodified valid mutation_review projection (no threshold_snapshots) passes with no double-counting
    snap_1d = _snap_with_dec2_mutation_review()
    _r19_assert_pass_all(tmp_path, "r20_f1_pos_valid_mutation_review", snap_1d)
    res_1d = verifier.verify_snapshot(copy.deepcopy(snap_1d), tenant_id=TENANT)
    assert res_1d["journal_recount"]["recounted"] == res_1d["journal_recount"]["bff_reported"]


def test_round20_finding2_excluded_infrastructure_auto_qualified_program_rejected(
    tmp_path: Path,
) -> None:
    # 2a: Exact Codex repro - dec-infra-bind-6 keeps proposed + metadata.runtime_binding_id="infra-subject-vm-01",
    # action_type="retrain", valid threshold_snapshots copied from dec-qual-1, and p2 converted to auto_qualified
    # linked solely to dec-infra-bind-6 -> MUST FAIL
    snap_2a = _positive_snapshot()
    valid_snaps = copy.deepcopy(snap_2a["owner_decisions"][0]["threshold_snapshots"])
    for dec in (snap_2a["owner_decisions"][5], snap_2a["bff_decisions_pages"][1]["items"][1]):
        assert dec["decision_id"] == "dec-infra-bind-6"
        dec["action_type"] = "retrain"
        dec["threshold_snapshots"] = copy.deepcopy(valid_snaps)
    infra_crit = _criteria(failing=None)
    for prog in (snap_2a["owner_programs"][1], snap_2a["bff_programs_pages"][1]["items"][0]):
        prog["origin"] = "auto_qualified"
        prog["created_at"] = EVAL_AT_STR
        prog["source_decision_ids"] = ["dec-infra-bind-6"]
        prog["qualification"] = {
            "decision_id": "dec-infra-bind-6",
            "target_id": "artifact-strat-01",
            "metric_name": "rolling_drawdown_multiple",
            "policy_version": "2026-11-05.1",
            "evaluated_at": EVAL_AT_STR,
            "criteria": copy.deepcopy(infra_crit),
        }
    _r19_assert_fail_all(
        tmp_path,
        "r20_f2_excluded_infra_with_auto_program",
        snap_2a,
        ("excluded_infrastructure_auto_qualified_program",),
    )

    # 2b: Non-proposed dec-approved-8 (absent from qualification report) claiming same-sweep evaluated_at -> MUST FAIL
    snap_2b = _positive_snapshot()
    for prog in (snap_2b["owner_programs"][1], snap_2b["bff_programs_pages"][1]["items"][0]):
        prog["origin"] = "auto_qualified"
        prog["created_at"] = EVAL_AT_STR
        prog["source_decision_ids"] = ["dec-approved-8"]
        prog["qualification"] = {
            "decision_id": "dec-approved-8",
            "target_id": "artifact-strat-01",
            "metric_name": "rolling_drawdown_multiple",
            "policy_version": "2026-11-05.1",
            "evaluated_at": EVAL_AT_STR,
            "criteria": _criteria(failing=None),
        }
    _r19_assert_fail_all(
        tmp_path,
        "r20_f2_missing_from_report_same_sweep",
        snap_2b,
        ("auto_program_missing_from_qualification_report",),
    )

    # 2c: Positive companion - legal historical auto_qualified program on non-proposed dec-approved-8 -> PASSES
    snap_2c = _positive_snapshot()
    for dec in (snap_2c["owner_decisions"][-1], snap_2c["bff_decisions_pages"][1]["items"][-1]):
        dec["created_at"] = "2026-12-13T01:55:00Z"
        dec["updated_at"] = "2026-12-13T01:55:00Z"
    for prog in (snap_2c["owner_programs"][1], snap_2c["bff_programs_pages"][1]["items"][0]):
        prog["origin"] = "auto_qualified"
        prog["created_at"] = "2026-12-13T01:59:00Z"
        prog["source_decision_ids"] = ["dec-approved-8"]
        prog["qualification"] = {
            "decision_id": "dec-approved-8",
            "target_id": "artifact-strat-01",
            "metric_name": "rolling_drawdown_multiple",
            "policy_version": "2025-11-01.0",
            "evaluated_at": "2026-12-13T01:59:00Z",
            "criteria": _criteria(failing=None),
        }
    _r19_assert_pass_all(tmp_path, "r20_f2_pos_historical_auto_program", snap_2c)


def test_round20_finding3_drafted_real_threshold_signal_evidence_matches_program_criteria(
    tmp_path: Path,
) -> None:
    def _build_two_snap_fixture(
        *,
        row_drafted: bool,
        report_obs_val: float,
        owner_prog_obs_val: float,
        bff_prog_obs_val: float,
        dec_created_at: str = DEC_CREATED_STR,
        prog_created_at: str = EVAL_AT_STR,
        qual_evaluated_at: str = EVAL_AT_STR,
        qual_policy_version: str = "2026-11-05.1",
    ) -> Dict[str, Any]:
        snap = _positive_snapshot()
        snaps = [
            {
                "signal_type": "performance_degradation",
                "metric_name": "rolling_drawdown_multiple",
                "comparator": "gte",
                "observed_value": 1.5,
                "threshold_value": 1.0,
                "breached": True,
            },
            {
                "signal_type": "performance_degradation",
                "metric_name": "rolling_drawdown_multiple",
                "comparator": "gte",
                "observed_value": 2.5,
                "threshold_value": 1.0,
                "breached": True,
            },
        ]
        for dec in (snap["owner_decisions"][0], snap["bff_decisions_pages"][0]["items"][0]):
            dec["created_at"] = dec_created_at
            dec["updated_at"] = dec_created_at
            dec["threshold_snapshots"] = copy.deepcopy(snaps)
        for qp in snap["owner_qualification_pages"]:
            qp["drafted"] = 1 if row_drafted else 0
        for qp in snap["bff_qualification_pages"]:
            qp["data"]["drafted"] = 1 if row_drafted else 0
        thr = {"comparator": "gte", "threshold_value": 1.0}
        rep_obs = {
            "signal_type": "performance_degradation",
            "metric_name": "rolling_drawdown_multiple",
            "observed_value": report_obs_val,
        }
        for q_row in (
            snap["owner_qualification_pages"][0]["items"][0],
            snap["bff_qualification_pages"][0]["data"]["items"][0],
        ):
            q_row["drafted"] = row_drafted
            q_row["criteria"][0]["observed"] = dict(rep_obs)
            q_row["criteria"][0]["threshold"] = dict(thr)
        for prog, obs_val in (
            (snap["owner_programs"][0], owner_prog_obs_val),
            (snap["bff_programs_pages"][0]["items"][0], bff_prog_obs_val),
        ):
            prog["created_at"] = prog_created_at
            prog_crit = _criteria(failing=None)
            prog_crit[0]["observed"] = {
                "signal_type": "performance_degradation",
                "metric_name": "rolling_drawdown_multiple",
                "observed_value": obs_val,
            }
            prog_crit[0]["threshold"] = dict(thr)
            prog["qualification"] = {
                "decision_id": "dec-qual-1",
                "target_id": "artifact-strat-01",
                "metric_name": "rolling_drawdown_multiple",
                "policy_version": qual_policy_version,
                "evaluated_at": qual_evaluated_at,
                "criteria": prog_crit,
            }
        return snap

    # 3a: Exact Codex repro - drafted=True, report real_threshold_signal=1.5, both programs=2.5 -> MUST FAIL
    snap_3a = _build_two_snap_fixture(
        row_drafted=True,
        report_obs_val=1.5,
        owner_prog_obs_val=2.5,
        bff_prog_obs_val=2.5,
    )
    _r19_assert_fail_all(
        tmp_path,
        "r20_f3_drafted_rts_evidence_mismatch",
        snap_3a,
        ("drafted_real_threshold_signal_mismatch",),
    )

    # 3b: Single-side BFF-only criteria divergence on drafted=True -> MUST FAIL
    snap_3b = _build_two_snap_fixture(
        row_drafted=True,
        report_obs_val=1.5,
        owner_prog_obs_val=1.5,
        bff_prog_obs_val=2.5,
    )
    res_3b = verifier.verify_snapshot(copy.deepcopy(snap_3b), tenant_id=TENANT)
    assert res_3b["passed"] is False
    assert any("drafted_real_threshold_signal_mismatch" in f for f in res_3b["failures"]), res_3b["failures"]
    assert any("owner_bff_mismatch:programs" in f for f in res_3b["failures"]), res_3b["failures"]
    _assert_links_unverifiable(res_3b)

    # 3c: Positive companion - drafted=True with matching explicit real_threshold_signal 1.5 -> PASSES
    snap_3c = _build_two_snap_fixture(
        row_drafted=True,
        report_obs_val=1.5,
        owner_prog_obs_val=1.5,
        bff_prog_obs_val=1.5,
    )
    _r19_assert_pass_all(tmp_path, "r20_f3_pos_drafted_matching_rts", snap_3c)

    # 3d: Positive historical replay companion - drafted=False with historical 2.5 vs current 1.5 -> PASSES
    snap_3d = _build_two_snap_fixture(
        row_drafted=False,
        report_obs_val=1.5,
        owner_prog_obs_val=2.5,
        bff_prog_obs_val=2.5,
        dec_created_at="2026-12-13T01:55:00Z",
        prog_created_at="2026-12-13T01:59:00Z",
        qual_evaluated_at="2026-12-13T01:59:00Z",
        qual_policy_version="2025-11-01.0",
    )
    _r19_assert_pass_all(tmp_path, "r20_f3_pos_replay_divergent_rts", snap_3d)


# ---------------------------------------------------------------------------
# 27. Review-round-21 regression checks (Findings 1-3)
# ---------------------------------------------------------------------------


def _r21_journal_item_with_real_projection(
    dec: Mapping[str, Any],
    *,
    snapshot_at: str = NOW_STR,
) -> Dict[str, Any]:
    from services.control_plane.bff.evolution.service import evolution_journal_decision_item
    from services.control_plane.bff.governance.service import GovernanceService

    dec_copy = copy.deepcopy(dict(dec))
    dec_id = str(dec_copy.get("decision_id") or dec_copy.get("id"))
    ports = create_in_memory_read_surface_ports(
        lifecycle_telemetry_governance_kwargs={
            "evolution_decisions": {dec_id: copy.deepcopy(dec_copy)},
        },
    )

    class _Ident:
        operator_id = "viewer-1"
        roles = {"viewer"}
        claims = {"tenant_id": TENANT}

    gov = GovernanceService(read_store=ports.lifecycle_telemetry_governance)
    mr_proj = gov.mutation_review_projection(
        dec_id,
        identity=_Ident(),
        snapshot_at=snapshot_at,
        decision=dec_copy,
    )
    assert mr_proj is not None
    for field in ("metadata", "provenance", "origin"):
        if field in dec_copy and field not in mr_proj:
            mr_proj[field] = copy.deepcopy(dec_copy[field])

    j_item = evolution_journal_decision_item(dec_copy)
    assert j_item is not None
    j_item["subject_class"] = "strategy"
    mr_proj["evidence_class"] = j_item["evidence_class"]
    j_item["mutation_review"] = mr_proj
    return j_item


def _r21_snap_for_decision(
    dec_index: int = 0,
    *,
    dec_patch: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    from services.control_plane.bff.evolution.service import evolution_journal_summary

    snap = _positive_snapshot()
    if dec_patch:
        snap["owner_decisions"][dec_index].update(copy.deepcopy(dict(dec_patch)))
        bff_flat_idx = 0
        for p in snap["bff_decisions_pages"]:
            for item in p["items"]:
                if bff_flat_idx == dec_index:
                    item.update(copy.deepcopy(dict(dec_patch)))
                bff_flat_idx += 1

    j_item = _r21_journal_item_with_real_projection(snap["owner_decisions"][dec_index])
    snap["bff_journal"]["data"]["items"] = [j_item]
    snap["bff_journal"]["data"]["summary"] = evolution_journal_summary([j_item], 1)
    snap["bff_journal"]["page_info"] = {
        "next_page_token": None,
        "total": 1,
        "page_size": 4,
    }
    return snap


def test_round21_finding1_mutation_review_threshold_triggers_metrics(tmp_path: Path) -> None:
    # 1a: Exact Codex repro - dec-qual-1 Journal item via real GovernanceService.mutation_review_projection,
    # change only mutation_review.risk_assessment.threshold_triggers[0]["metric"] to incident_followup_required -> MUST FAIL
    snap_1a = _r21_snap_for_decision(0)
    snap_1a["bff_journal"]["data"]["items"][0]["mutation_review"]["risk_assessment"]["threshold_triggers"][0]["metric"] = (
        "incident_followup_required"
    )
    _r19_assert_fail_all(
        tmp_path,
        "r21_f1_mr_trigger_followup_metric",
        snap_1a,
        ("forbidden_program_link:incident_followup_required:", "threshold_triggers_differ"),
    )

    # 1b: Exact Codex repro - change only threshold_triggers[0]["metric"] to severity1_incident_count -> MUST FAIL
    snap_1b = _r21_snap_for_decision(0)
    snap_1b["bff_journal"]["data"]["items"][0]["mutation_review"]["risk_assessment"]["threshold_triggers"][0]["metric"] = (
        "severity1_incident_count"
    )
    _r19_assert_fail_all(
        tmp_path,
        "r21_f1_mr_trigger_severity_metric",
        snap_1b,
        ("forbidden_program_link:severity1_incident_count:", "threshold_triggers_differ"),
    )

    # 1c: Explicit risk_assessment.threshold_triggers on raw dec-qual-1 with denied metric -> MUST FAIL
    snap_1c = _r21_snap_for_decision(
        0,
        dec_patch={
            "risk_assessment": {
                "risk_summary": "Explicit denied trigger.",
                "severity": "medium",
                "threshold_triggers": [
                    {
                        "trigger_type": "manual_review",
                        "metric": "incident_followup_required",
                        "observed_value": "1",
                        "threshold_value": "1",
                        "threshold_source": "EVOLUTION_REVIEW_AND_THRESHOLDS.md",
                    }
                ],
            }
        },
    )
    fixed_now = datetime(2026, 12, 14, 2, 0, 0, tzinfo=timezone.utc)
    fixed_clock = lambda: fixed_now  # noqa: E731
    for mode_label, res_1c in (
        ("snapshot", verifier.verify_snapshot(copy.deepcopy(snap_1c), tenant_id=TENANT)),
        ("cli", _run_cli_snapshot(tmp_path, "r21_f1_raw_dec_explicit_trigger_denied_metric", snap_1c)[1]),
        (
            "owner_bff_http",
            verifier.verify_http(
                bff_url="http://bff.local",
                evolution_url="http://evolution.local",
                postmortems_url="http://postmortems.local",
                tenant_id=TENANT,
                page_size=4,
                requester=_make_fixed_clock_snapshot_requester(snap_1c),
                clock=fixed_clock,
            ),
        ),
        (
            "bff_only_http",
            verifier.verify_http(
                bff_url="http://bff.local",
                tenant_id=TENANT,
                page_size=4,
                requester=_make_fixed_clock_snapshot_requester(snap_1c),
                clock=fixed_clock,
            ),
        ),
    ):
        assert res_1c["passed"] is False, mode_label
        assert any("forbidden_program_link:incident_followup_required:" in f for f in res_1c["failures"]), (
            mode_label,
            res_1c["failures"],
        )
        assert res_1c["forbidden_program_links"]["zero_forbidden_links_verified"] is False, mode_label
        assert (res_1c["forbidden_program_links"]["incident_followup_linked_count"] or 0) >= 1, mode_label

    # 1d: Synthetic Bearer marker in threshold_triggers[0]["metric"] -> fails with zero Bearer/marker echo
    secret_marker = "Bearer r21-secret-trigger-metric-token"
    snap_1d = _r21_snap_for_decision(0)
    snap_1d["bff_journal"]["data"]["items"][0]["mutation_review"]["risk_assessment"]["threshold_triggers"][0]["metric"] = (
        secret_marker
    )
    res_secret = verifier.verify_snapshot(copy.deepcopy(snap_1d), tenant_id=TENANT)
    assert res_secret["passed"] is False
    _assert_links_unverifiable(res_secret)
    dumped = json.dumps(res_secret)
    assert secret_marker not in dumped
    assert "Bearer" not in dumped

    # 1e: Positive companions:
    # (i) unmodified real GovernanceService.mutation_review_projection (snapshot-derived triggers) -> PASSES
    snap_1e_derived = _r21_snap_for_decision(0)
    _r19_assert_pass_all(tmp_path, "r21_f1_pos_real_projection_derived_triggers", snap_1e_derived)
    res_derived = verifier.verify_snapshot(copy.deepcopy(snap_1e_derived), tenant_id=TENANT)
    assert res_derived["journal_recount"]["recounted"] == res_derived["journal_recount"]["bff_reported"]

    # (ii) explicit matching risk_assessment.threshold_triggers on raw dec-qual-1 -> PASSES
    snap_1e_explicit = _r21_snap_for_decision(
        0,
        dec_patch={
            "risk_assessment": {
                "risk_summary": "Explicit matching trigger.",
                "severity": "medium",
                "threshold_triggers": [
                    {
                        "trigger_type": "performance_degradation",
                        "metric": "rolling_drawdown_multiple",
                        "observed_value": "1.5",
                        "threshold_value": "1.0",
                        "threshold_source": None,
                    }
                ],
            }
        },
    )
    _r19_assert_pass_all(tmp_path, "r21_f1_pos_explicit_matching_triggers", snap_1e_explicit)


def test_round21_finding2_mutation_review_nested_tenants_and_event_timestamps(tmp_path: Path) -> None:
    # 2a: Exact Codex repro - tenant_id="tenant-other" inside mutation_review.risk_assessment.threshold_triggers[0] -> MUST FAIL
    snap_2a = _r21_snap_for_decision(0)
    snap_2a["bff_journal"]["data"]["items"][0]["mutation_review"]["risk_assessment"]["threshold_triggers"][0]["tenant_id"] = (
        "tenant-other"
    )
    _r19_assert_fail_all(
        tmp_path,
        "r21_f2_mr_trigger_foreign_tenant",
        snap_2a,
        ("tenant_mismatch",),
    )

    # 2b: Exact Codex repro - tenant_id="tenant-other" directly on mutation_review -> MUST FAIL & invalidate zero links
    snap_2b = _r21_snap_for_decision(0)
    snap_2b["bff_journal"]["data"]["items"][0]["mutation_review"]["tenant_id"] = "tenant-other"
    _r19_assert_fail_all(
        tmp_path,
        "r21_f2_mr_self_foreign_tenant",
        snap_2b,
        ("tenant_mismatch",),
    )

    # 2c: Exact Codex repro - dec-approved-8 with future mutation_review.review_chain[0].acted_at -> MUST FAIL
    hist_chain = [
        {
            "action": "reviewed",
            "actor_role": "reviewer",
            "actor_id": "rev-1",
            "timestamp": "2026-12-13T01:56:00Z",
            "note": "Initial review",
        }
    ]
    snap_2c = _r21_snap_for_decision(7, dec_patch={"review_chain": copy.deepcopy(hist_chain)})
    snap_2c["bff_journal"]["data"]["items"][0]["mutation_review"]["review_chain"][0]["acted_at"] = (
        "2026-12-15T00:00:00Z"
    )
    _r19_assert_fail_all(
        tmp_path,
        "r21_f2_mr_future_review_chain_acted_at",
        snap_2c,
        ("window_drift",),
    )

    # 2d: Exact Codex repro - dec-approved-8 with future mutation_review.required_approvals[0].approved_at -> MUST FAIL
    snap_2d = _r21_snap_for_decision(7, dec_patch={"review_chain": copy.deepcopy(hist_chain)})
    snap_2d["bff_journal"]["data"]["items"][0]["mutation_review"]["required_approvals"][0]["approved_at"] = (
        "2026-12-15T00:00:00Z"
    )
    _r19_assert_fail_all(
        tmp_path,
        "r21_f2_mr_future_required_approval_approved_at",
        snap_2d,
        ("window_drift",),
    )

    # 2e: Positive companion - dec-approved-8 with historical acted_at, approved_at, pending None approved_at,
    # and matching tenant_id=TENANT on threshold_triggers[0] -> PASSES
    snap_2e = _r21_snap_for_decision(7, dec_patch={"review_chain": copy.deepcopy(hist_chain)})
    snap_2e["bff_journal"]["data"]["items"][0]["mutation_review"]["risk_assessment"]["threshold_triggers"][0]["tenant_id"] = (
        TENANT
    )
    _r19_assert_pass_all(tmp_path, "r21_f2_pos_nested_tenant_and_hist_chain", snap_2e)


def test_round21_finding3_embedded_decision_exclusion_and_created_at_alignment(tmp_path: Path) -> None:
    # 3a: Exact Codex repro - change only embedded decision/record metadata.runtime_binding_id="infra-subject-vm-01"
    # (raw dec-qual-1 untouched) -> MUST FAIL
    snap_3a = _r21_snap_for_decision(0)
    j_item_3a = snap_3a["bff_journal"]["data"]["items"][0]
    j_item_3a["decision"]["metadata"]["runtime_binding_id"] = "infra-subject-vm-01"
    j_item_3a["record"]["metadata"]["runtime_binding_id"] = "infra-subject-vm-01"
    _r19_assert_fail_all(
        tmp_path,
        "r21_f3_embedded_infra_binding_contradiction",
        snap_3a,
        ("infrastructure_exclusion_differ",),
    )

    # 3b: Exact Codex repro - change only embedded decision/record created_at="2026-12-14T01:59:30Z"
    # (after 01:59 sweep, raw dec-qual-1 untouched) -> MUST FAIL
    snap_3b = _r21_snap_for_decision(0)
    j_item_3b = snap_3b["bff_journal"]["data"]["items"][0]
    j_item_3b["decision"]["created_at"] = "2026-12-14T01:59:30Z"
    j_item_3b["record"]["created_at"] = "2026-12-14T01:59:30Z"
    _r19_assert_fail_all(
        tmp_path,
        "r21_f3_embedded_created_at_after_sweep",
        snap_3b,
        ("decision_newer_than_qualification_report", "created_at_differ"),
    )

    # 3c: Positive companions:
    # (i) compact mutation_review projection omitting risk_assessment/metadata/review_chain/required_approvals -> PASSES
    snap_3c_compact = _r21_snap_for_decision(0)
    dec_qual = snap_3c_compact["owner_decisions"][0]
    snap_3c_compact["bff_journal"]["data"]["items"][0]["mutation_review"] = {
        "decision_id": dec_qual["decision_id"],
        "target_type": dec_qual["target_type"],
        "target_id": dec_qual["target_id"],
        "target_version": dec_qual["target_version"],
        "action_type": dec_qual["action_type"],
        "decision_state": dec_qual["decision_state"],
        "risk_level": dec_qual["risk_level"],
        "created_at": dec_qual["created_at"],
        "proposed_changes": {"summary": ""},
        "evidence_class": "threshold_signal",
        "approval_decision": None,
    }
    _r19_assert_pass_all(tmp_path, "r21_f3_pos_compact_mutation_review", snap_3c_compact)

    # (ii) legal historical replay with historical decision/program timestamps -> PASSES
    snap_3c_hist = _r21_snap_for_decision(
        0,
        dec_patch={
            "created_at": "2025-12-14T01:55:00Z",
            "updated_at": "2025-12-14T01:55:00Z",
        },
    )
    snap_3c_hist["owner_qualification_pages"][0]["items"][0]["drafted"] = False
    snap_3c_hist["bff_qualification_pages"][0]["data"]["items"][0]["drafted"] = False
    for qp in snap_3c_hist["owner_qualification_pages"]:
        qp["drafted"] = 0
    for qp in snap_3c_hist["bff_qualification_pages"]:
        qp["data"]["drafted"] = 0
    for prog in (snap_3c_hist["owner_programs"][0], snap_3c_hist["bff_programs_pages"][0]["items"][0]):
        prog["created_at"] = "2025-12-14T01:59:00Z"
        prog["qualification"]["evaluated_at"] = "2025-12-14T01:59:00Z"
        prog["qualification"]["policy_version"] = "2025-11-01.0"
    _r19_assert_pass_all(tmp_path, "r21_f3_pos_historical_replay", snap_3c_hist)


# ---------------------------------------------------------------------------
# 28. Review-round-22 regression checks (Findings 1-2)
# ---------------------------------------------------------------------------


def _r22_two_page_journal_snap(
    row1: Dict[str, Any],
    row2: Dict[str, Any],
    *,
    extra_raw_dup: bool = False,
) -> Dict[str, Any]:
    from services.control_plane.bff.evolution.service import evolution_journal_summary

    base = _r21_snap_for_decision(0)
    if extra_raw_dup:
        base["owner_decisions"].append(copy.deepcopy(base["owner_decisions"][0]))
    j_sum = evolution_journal_summary([row1, row2], 1)
    auto_counts = copy.deepcopy(base["bff_journal"]["data"]["auto_proposal_counts"])
    base_meta = copy.deepcopy(base["bff_journal"]["meta"])
    base.pop("bff_journal", None)
    base["bff_journal_pages"] = [
        {
            "data": {
                "id": "management_evolution_journal",
                "items": [copy.deepcopy(row1)],
                "summary": copy.deepcopy(j_sum),
                "auto_proposal_counts": copy.deepcopy(auto_counts),
            },
            "page_info": {"next_page_token": "1", "total": 2, "page_size": 1},
            "meta": copy.deepcopy(base_meta),
        },
        {
            "data": {
                "id": "management_evolution_journal",
                "items": [copy.deepcopy(row2)],
                "summary": copy.deepcopy(j_sum),
                "auto_proposal_counts": copy.deepcopy(auto_counts),
            },
            "page_info": {"next_page_token": None, "total": 2, "page_size": 1},
            "meta": copy.deepcopy(base_meta),
        },
    ]
    return base


def test_round22_finding1_journal_item_identity_and_cross_page_decision_dedup(tmp_path: Path) -> None:
    row1 = _r21_journal_item_with_real_projection(_positive_snapshot()["owner_decisions"][0])

    # 1a: Exact Codex repro - copy row1 to page 2, delete source_id, change id/journal_id to
    # evolution_decision:dec-thresh-fail-2 while embedded decision/record/mutation_review stay dec-qual-1 -> MUST FAIL
    row2_codex = copy.deepcopy(row1)
    row2_codex.pop("source_id", None)
    row2_codex.pop("sourceId", None)
    row2_codex["id"] = "evolution_decision:dec-thresh-fail-2"
    row2_codex["journal_id"] = "evolution_decision:dec-thresh-fail-2"
    snap_1a = _r22_two_page_journal_snap(row1, row2_codex)
    _r19_assert_fail_all(
        tmp_path,
        "r22_f1_codex_repro_deleted_source_id_dup_decision",
        snap_1a,
        (
            "missing_source_id",
            "journal_id_embedded_mismatch",
            "duplicate_journal_item_across_pages:evolution_decision:dec-qual-1",
            "unique_items_lt_total:1<2",
        ),
    )

    # 1b-i: Tamper source_id + id + journal_id to dec-thresh-fail-2 while embedded decision/record/mutation_review
    # remain dec-qual-1 -> MUST FAIL
    row2_tamper_sid = copy.deepcopy(row1)
    row2_tamper_sid["source_id"] = "dec-thresh-fail-2"
    row2_tamper_sid["id"] = "evolution_decision:dec-thresh-fail-2"
    row2_tamper_sid["journal_id"] = "evolution_decision:dec-thresh-fail-2"
    snap_1b_i = _r22_two_page_journal_snap(row1, row2_tamper_sid)
    _r19_assert_fail_all(
        tmp_path,
        "r22_f1_tampered_source_id_dup_embedded_decision",
        snap_1b_i,
        (
            "source_id_embedded_mismatch",
            "journal_id_embedded_mismatch",
            "duplicate_journal_item_across_pages:evolution_decision:dec-qual-1",
            "unique_items_lt_total:1<2",
        ),
    )

    # 1b-ii: Keep source_id="dec-qual-1" with tampered id/journal_id -> MUST FAIL
    row2_keep_sid = copy.deepcopy(row1)
    row2_keep_sid["id"] = "evolution_decision:dec-thresh-fail-2"
    row2_keep_sid["journal_id"] = "evolution_decision:dec-thresh-fail-2"
    snap_1b_ii = _r22_two_page_journal_snap(row1, row2_keep_sid)
    _r19_assert_fail_all(
        tmp_path,
        "r22_f1_keep_source_id_tampered_journal_id",
        snap_1b_ii,
        (
            "journal_id_source_mismatch",
            "journal_id_embedded_mismatch",
            "duplicate_journal_item_across_pages:evolution_decision:dec-qual-1",
            "unique_items_lt_total:1<2",
        ),
    )

    # 1b-iii: Keep only mutation_review (drop decision/record and source_id) with tampered id/journal_id -> MUST FAIL
    row2_mr_only = copy.deepcopy(row1)
    row2_mr_only.pop("decision", None)
    row2_mr_only.pop("record", None)
    row2_mr_only.pop("source_id", None)
    row2_mr_only["id"] = "evolution_decision:dec-thresh-fail-2"
    row2_mr_only["journal_id"] = "evolution_decision:dec-thresh-fail-2"
    snap_1b_iii = _r22_two_page_journal_snap(row1, row2_mr_only)
    _r19_assert_fail_all(
        tmp_path,
        "r22_f1_mr_only_deleted_source_id",
        snap_1b_iii,
        (
            "missing_source_id",
            "journal_id_embedded_mismatch",
            "duplicate_journal_item_across_pages:evolution_decision:dec-qual-1",
            "unique_items_lt_total:1<2",
        ),
    )

    # 1c: Single-page Journal item missing source_id or with journal_id disagreeing with entry_type:source_id -> MUST FAIL
    snap_1c_missing_sid = _r21_snap_for_decision(0)
    snap_1c_missing_sid["bff_journal"]["data"]["items"][0].pop("source_id", None)
    _r19_assert_fail_all(
        tmp_path,
        "r22_f1_single_page_missing_source_id",
        snap_1c_missing_sid,
        ("missing_source_id",),
    )

    snap_1c_bad_jid = _r21_snap_for_decision(0)
    snap_1c_bad_jid["bff_journal"]["data"]["items"][0]["id"] = "evolution_decision:dec-thresh-fail-2"
    snap_1c_bad_jid["bff_journal"]["data"]["items"][0]["journal_id"] = "evolution_decision:dec-thresh-fail-2"
    _r19_assert_fail_all(
        tmp_path,
        "r22_f1_single_page_mismatched_journal_id",
        snap_1c_bad_jid,
        ("journal_id_source_mismatch", "journal_id_embedded_mismatch", "journal_id_mismatch"),
    )

    # 1d: Positive companion - two distinct decisions (dec-qual-1, dec-thresh-fail-2) across 2 pages +
    # legal raw decision duplicate + history subset (2) independent of auto_proposal_counts (7) -> PASSES
    row2_distinct = _r21_journal_item_with_real_projection(_positive_snapshot()["owner_decisions"][1])
    snap_1d_pos = _r22_two_page_journal_snap(row1, row2_distinct, extra_raw_dup=True)
    _r19_assert_pass_all(tmp_path, "r22_f1_pos_two_distinct_decisions_with_raw_dup", snap_1d_pos)
    res_pos = verifier.verify_snapshot(copy.deepcopy(snap_1d_pos), tenant_id=TENANT)
    assert res_pos["decisions"]["duplicates_removed"] == 1
    assert res_pos["journal_recount"]["recounted"]["total"] == 7


def test_round22_finding2_contradictory_qualification_or_draft_invalidates_zero_links(
    tmp_path: Path,
) -> None:
    # 2a: Exact Codex repro 1 - items[0].qualified = False on both owner and BFF while criteria all passed
    # and program_id="prog-auto-1" -> MUST FAIL with zero_forbidden_links_verified=False and 3 null counts
    snap_2a = _positive_snapshot()
    snap_2a["owner_qualification_pages"][0]["items"][0]["qualified"] = False
    snap_2a["bff_qualification_pages"][0]["data"]["items"][0]["qualified"] = False
    _r19_assert_fail_all(
        tmp_path,
        "r22_f2_contradictory_qualified_false",
        snap_2a,
        ("qualification_row_mismatch:dec-qual-1:qualified=False!=recounted=True",),
    )

    # 2b: Exact Codex repro 2 - items[1].drafted = True on both owner and BFF (unqualified, program_id=None)
    # -> MUST FAIL with zero_forbidden_links_verified=False and 3 null counts
    snap_2b = _positive_snapshot()
    snap_2b["owner_qualification_pages"][0]["items"][1]["drafted"] = True
    snap_2b["bff_qualification_pages"][0]["data"]["items"][1]["drafted"] = True
    _r19_assert_fail_all(
        tmp_path,
        "r22_f2_unqualified_row_drafted_true",
        snap_2b,
        ("forbidden_qualification_draft:unqualified_row_drafted:dec-thresh-fail-2",),
    )

    # 2b-ii: Sub-variant where summary drafted is also mutated to 2 on both sides -> MUST FAIL with 3 null counts
    snap_2b_sum = copy.deepcopy(snap_2b)
    for qp in snap_2b_sum["owner_qualification_pages"]:
        qp["drafted"] = 2
    for qp in snap_2b_sum["bff_qualification_pages"]:
        qp["data"]["drafted"] = 2
    _r19_assert_fail_all(
        tmp_path,
        "r22_f2_unqualified_row_drafted_true_with_summary_2",
        snap_2b_sum,
        ("forbidden_qualification_draft:unqualified_row_drafted:dec-thresh-fail-2",),
    )

    # 2c: Adjacent contradictions (first_failing_criterion mismatch and summary qualified=0) -> 3 null counts
    snap_2c_ff = _positive_snapshot()
    snap_2c_ff["owner_qualification_pages"][0]["items"][1]["first_failing_criterion"] = "real_threshold_signal"
    snap_2c_ff["bff_qualification_pages"][0]["data"]["items"][1]["first_failing_criterion"] = "real_threshold_signal"
    _r19_assert_fail_all(
        tmp_path,
        "r22_f2_first_failing_criterion_mismatch",
        snap_2c_ff,
        ("qualification_row_mismatch:dec-thresh-fail-2:first_failing=",),
    )

    snap_2c_sum = _positive_snapshot()
    for qp in snap_2c_sum["owner_qualification_pages"]:
        qp["qualified"] = 0
    for qp in snap_2c_sum["bff_qualification_pages"]:
        qp["data"]["qualified"] = 0
    _r19_assert_fail_all(
        tmp_path,
        "r22_f2_summary_qualified_mismatch",
        snap_2c_sum,
        ("qualification_summary_mismatch:qualified:",),
    )

    # 2d: Positive baseline + genuine forbidden link on consistent qualification report keeps concrete count=1
    _r19_assert_pass_all(tmp_path, "r22_f2_pos_baseline", _positive_snapshot())

    snap_2d_forb = _positive_snapshot()
    snap_2d_forb["owner_programs"][1]["source_decision_ids"].append("dec-thresh-fail-2")
    snap_2d_forb["bff_programs_pages"][1]["items"][0]["source_decision_ids"].append("dec-thresh-fail-2")
    res_forb = verifier.verify_snapshot(copy.deepcopy(snap_2d_forb), tenant_id=TENANT)
    assert res_forb["passed"] is False
    assert "forbidden_program_link:unqualified:1" in res_forb["failures"]
    assert res_forb["forbidden_program_links"]["zero_forbidden_links_verified"] is False
    assert res_forb["forbidden_program_links"]["unqualified_linked_count"] == 1
    assert res_forb["forbidden_program_links"]["incident_followup_linked_count"] == 0
    assert res_forb["forbidden_program_links"]["incident_severity_linked_count"] == 0
