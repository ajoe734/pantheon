"""Focused tests for GET /bff/research-tasks cancel reason projection.

Verifies Acceptance #1 of RESEARCH-TASK-REASON-AND-RETRY-IDENTITY-20261204:
- ``_run_reason_code`` in ``research/routes/tasks.py`` delegates directly to
  ``alpha_factory._run_reason`` with no second copy of the precedence order
  (rejection.detail -> template_search.reason -> typed cancellation -> legacy
  run_canceled event -> None).
- ``GET /bff/research-tasks`` and ``GET /bff/research-tasks/{task_id}`` report
  the stored cancel reason with code ``run_canceled`` for typed cancel and
  legacy event-only runs, and ``None`` when no reason is recorded.
"""
from __future__ import annotations

import time
from typing import Any, Dict, Tuple

from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.control_plane.bff.console_gap import alpha_factory
from services.control_plane.bff.research.routes import tasks as tasks_route
from services.runtime_auth_inbound import encode_jwt_hs256

_SECRET = "research-tasks-reason-test-secret-0123456789"
_ISSUER = "pantheon-test-issuer"
_AUDIENCE = "pantheon-test-audience"


def _auth_headers(monkeypatch, tenant_id: str = "tenant-dev") -> Dict[str, str]:
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "false")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_BFF_JWT_SECRET", _SECRET)
    monkeypatch.setenv("PANTHEON_BFF_JWT_ISSUER", _ISSUER)
    monkeypatch.setenv("PANTHEON_BFF_JWT_AUDIENCE", _AUDIENCE)
    monkeypatch.setenv("PANTHEON_BFF_MFA_REQUIRED", "false")
    now = int(time.time())
    token = encode_jwt_hs256(
        {
            "sub": "operator-reason-test",
            "roles": ["operator"],
            "tenant_id": tenant_id,
            "allowed_tenants": [tenant_id],
            "iss": _ISSUER,
            "aud": _AUDIENCE,
            "iat": now,
            "exp": now + 3600,
        },
        secret=_SECRET,
    )
    return {"Authorization": f"Bearer {token}", "X-Tenant-Id": tenant_id}


def test_run_reason_code_uses_alpha_factory_reader_with_no_second_copy(monkeypatch) -> None:
    samples = [
        {
            "rejection": {"detail": "dataset_unavailable:missing"},
            "template_search": {"reason": "below_threshold"},
            "cancellation": {"code": "run_canceled", "reason": "Manual stop"},
            "events": [{"event_type": "run_canceled", "summary": "Legacy stop"}],
        },
        {
            "rejection": None,
            "template_search": {"reason": "below_threshold"},
            "cancellation": {"code": "run_canceled", "reason": "Manual stop"},
            "events": [{"event_type": "run_canceled", "summary": "Legacy stop"}],
        },
        {
            "status": "canceled",
            "cancellation": {
                "code": "run_canceled",
                "reason": "Stop this Dev paper attempt after two confirmed 3 GiB Research memory kills",
            },
            "events": [{"event_type": "run_canceled", "summary": "Older event summary"}],
        },
        {
            "status": "canceled",
            "events": [
                {"event_type": "run_queued", "summary": "queued"},
                {
                    "event_type": "run_canceled",
                    "summary": "Stop this Dev paper attempt after two confirmed 3 GiB Research memory kills",
                },
            ],
        },
        {"status": "canceled", "rejection": None, "template_search": None, "events": []},
    ]
    for sample in samples:
        assert tasks_route._run_reason_code(sample) == alpha_factory._run_reason(sample)

    assert tasks_route._alpha_factory_run_reason is alpha_factory._run_reason

    sentinel_calls = []

    def _spy_reader(run: Dict[str, Any]) -> str:
        sentinel_calls.append(run)
        return "run_canceled: delegated-sentinel"

    monkeypatch.setattr(tasks_route, "_alpha_factory_run_reason", _spy_reader)
    assert tasks_route._run_reason_code({"status": "canceled"}) == "run_canceled: delegated-sentinel"
    assert len(sentinel_calls) == 1


def test_research_tasks_list_and_detail_report_typed_legacy_and_no_reason_cancels(monkeypatch) -> None:
    reason_text = "Stop this Dev paper attempt after two confirmed 3 GiB Research memory kills"
    tasks_data = [
        {
            "task_id": "rtask-typed-cancel",
            "title": "Template search for rd-796e24e24bf2055d3c42",
            "objective": "Find momentum candidate",
            "status": "canceled",
            "task_type": "template_search",
            "tenant_id": "tenant-dev",
            "created_at": "2026-12-03T10:00:00Z",
            "updated_at": "2026-12-03T10:05:00Z",
        },
        {
            "task_id": "rtask-legacy-cancel",
            "title": "Template search for rd-975bb89106f1c696a680",
            "objective": "Find mean reversion candidate",
            "status": "canceled",
            "task_type": "template_search",
            "tenant_id": "tenant-dev",
            "created_at": "2026-12-03T09:00:00Z",
            "updated_at": "2026-12-03T09:05:00Z",
        },
        {
            "task_id": "rtask-no-reason",
            "title": "Template search with unrecorded reason",
            "objective": "Find breakout candidate",
            "status": "canceled",
            "task_type": "template_search",
            "tenant_id": "tenant-dev",
            "created_at": "2026-12-03T08:00:00Z",
            "updated_at": "2026-12-03T08:05:00Z",
        },
    ]
    runs_data = [
        {
            "run_id": "rrun-typed-001",
            "task_id": "rtask-typed-cancel",
            "tenant_id": "tenant-dev",
            "adapter": "real",
            "dispatch_mode": "real",
            "status": "canceled",
            "created_at": "2026-12-03T10:00:01Z",
            "updated_at": "2026-12-03T10:05:00Z",
            "parameters": {
                "action_type": "template_search",
                "demand_id": "rd-796e24e24bf2055d3c42",
                "persona_id": "persona-chengchuan",
            },
            "cancellation": {
                "code": "run_canceled",
                "reason": reason_text,
                "actor": "operator-a",
                "canceled_at": "2026-12-03T10:05:00Z",
            },
            "events": [],
        },
        {
            "run_id": "rrun-20261203-051",
            "task_id": "rtask-legacy-cancel",
            "tenant_id": "tenant-dev",
            "adapter": "real",
            "dispatch_mode": "real",
            "status": "canceled",
            "created_at": "2026-12-03T09:00:01Z",
            "updated_at": "2026-12-03T09:05:00Z",
            "parameters": {
                "action_type": "template_search",
                "demand_id": "rd-975bb89106f1c696a680",
                "persona_id": "persona-linshan",
            },
            "events": [
                {"event_type": "run_queued", "summary": "Queued"},
                {"event_type": "run_canceled", "summary": reason_text},
            ],
        },
        {
            "run_id": "rrun-no-reason-001",
            "task_id": "rtask-no-reason",
            "tenant_id": "tenant-dev",
            "adapter": "real",
            "dispatch_mode": "real",
            "status": "canceled",
            "created_at": "2026-12-03T08:00:01Z",
            "updated_at": "2026-12-03T08:05:00Z",
            "parameters": {
                "action_type": "template_search",
                "demand_id": "rd-no-reason-001",
                "persona_id": "persona-none",
            },
            "rejection": None,
            "template_search": None,
            "events": [],
        },
    ]
    demands_data = [
        {
            "demand_id": "rd-796e24e24bf2055d3c42",
            "tenant_id": "tenant-dev",
            "persona_id": "persona-chengchuan",
            "short_measure": "effective_bets",
            "status": "open",
        },
        {
            "demand_id": "rd-975bb89106f1c696a680",
            "tenant_id": "tenant-dev",
            "persona_id": "persona-linshan",
            "short_measure": "sharpe_ratio",
            "status": "open",
        },
        {
            "demand_id": "rd-no-reason-001",
            "tenant_id": "tenant-dev",
            "persona_id": "persona-none",
            "short_measure": "drawdown",
            "status": "open",
        },
    ]

    def fake_http_get(url: str) -> Tuple[bool, Any]:
        if url.endswith("/api/research-orchestrator/tasks"):
            return True, tasks_data
        if url.endswith("/api/research-orchestrator/runs"):
            return True, runs_data
        if url.endswith("/api/research/persona-demands?status=open"):
            return True, {"demands": demands_data}
        for task in tasks_data:
            tid = task["task_id"]
            if url.endswith(f"/api/research-orchestrator/tasks/{tid}"):
                return True, task
            if url.endswith(f"/api/research-orchestrator/runs?task_id={tid}"):
                return True, [r for r in runs_data if r["task_id"] == tid]
        return False, None

    app = FastAPI()
    app.include_router(
        tasks_route.create_research_tasks_router(
            http_get=fake_http_get,
            base_url="http://research-orchestrator-test:8101",
            persona_directory_snapshot=lambda tenant_id, snapshot_at=None: {"personas": []},
        )
    )
    client = TestClient(app)
    headers = _auth_headers(monkeypatch)

    list_resp = client.get("/bff/research-tasks", params={"view": "research"}, headers=headers)
    assert list_resp.status_code == 200, list_resp.text
    by_id = {item["task_id"]: item for item in list_resp.json()["items"]}

    typed_reason = by_id["rtask-typed-cancel"]["demand"]["last_reason_code"]
    assert typed_reason == f"run_canceled: {reason_text}"
    assert alpha_factory.reason_code(typed_reason) == "run_canceled"

    legacy_reason = by_id["rtask-legacy-cancel"]["demand"]["last_reason_code"]
    assert legacy_reason == f"run_canceled: {reason_text}"
    assert alpha_factory.reason_code(legacy_reason) == "run_canceled"

    assert by_id["rtask-no-reason"]["demand"]["last_reason_code"] is None

    for tid, expected in (
        ("rtask-typed-cancel", f"run_canceled: {reason_text}"),
        ("rtask-legacy-cancel", f"run_canceled: {reason_text}"),
        ("rtask-no-reason", None),
    ):
        detail_resp = client.get(f"/bff/research-tasks/{tid}", headers=headers)
        assert detail_resp.status_code == 200, detail_resp.text
        assert detail_resp.json()["demand"]["last_reason_code"] == expected
