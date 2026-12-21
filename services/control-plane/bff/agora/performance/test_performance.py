from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker
import pytest
import yaml

from services.trade_journey.materializer import JourneyMaterializer, JourneyProjection

from ...trade_journey_projection_store import (
    MAX_PAGE_SIZE,
    ProjectionPage,
    ProjectionReadUnavailable,
    TimelinePage,
    UnavailableProjectionReader,
)
from .journeys import scan_owner_journeys
from .models import AdjustmentSuggestion, SuggestionProvenance
from .router import create_performance_router
from .store import PerformanceSuggestionStore


NOW = "2026-07-22T18:00:00Z"
ROOT = Path(__file__).resolve().parents[5]
AGORA_SPECS = ROOT / "services/control-plane/specs/agora"
STATIC_SCHEMA_PATH = AGORA_SPECS / "v11/performance_truth.schema.json"
STATIC_MANIFEST_PATH = AGORA_SPECS / "v11/capability_manifest_v1_10.json"
STATIC_BUNDLE_PATH = AGORA_SPECS / "bundle_index.v1_10.json"
STATIC_OPENAPI_PATH = ROOT / "services/control-plane/openapi/agora_v1_10.openapi.yaml"
ATTRIBUTION_URL = "/bff/agora/trading-room/performance-attribution/by-strategy"


class _ProjectionReader:
    """In-memory stand-in for the Postgres ``TradeJourneyProjectionStore``.

    Mirrors the reader contract the performance service depends on: reads are
    tenant/environment scoped, ``strategy_id``/``date_from`` filters narrow
    the page, page rows carry the snapshot but an *empty* timeline,
    ``get_journey`` keeps only the latest event per stage (``DISTINCT ON
    (stage_name)``), and only ``page_timeline`` yields the full durable stage
    history with cursor/total semantics.  Backed by the canonical materializer
    so projections are shaped exactly like the projector output, never by a
    performance-owned store.
    """

    def __init__(
        self,
        events: list[dict[str, Any]] | None = None,
        *,
        page_limit: int = MAX_PAGE_SIZE,
        generation: int = 42,
    ) -> None:
        self._materializer = JourneyMaterializer()
        self._materializer.rebuild(events or [])
        self.page_limit = page_limit
        self.generation = generation
        self.page_calls: list[dict[str, Any]] = []
        self.journey_calls: list[str] = []
        self.timeline_calls: list[dict[str, Any]] = []

    def _scoped(self, tenant_id: str, environment: str, filters: dict[str, Any]) -> list[JourneyProjection]:
        rows = [
            projection
            for projection in self._materializer.projections
            if projection.tenant_id == tenant_id and projection.environment == environment
        ]
        strategy_id = filters.get("strategy_id")
        if strategy_id:
            rows = [
                projection
                for projection in rows
                if strategy_id in ((projection.snapshot.get("identifiers") or {}).get("strategy_id") or [])
            ]
        date_from = filters.get("date_from")
        if date_from:
            floor = datetime.fromisoformat(str(date_from).replace("Z", "+00:00"))
            rows = [
                projection
                for projection in rows
                if datetime.fromisoformat(str(projection.snapshot["updated_at"]).replace("Z", "+00:00")) >= floor
            ]
        rows.sort(key=lambda item: (str(item.snapshot.get("updated_at")), item.journey_id), reverse=True)
        return rows

    def page_journeys(
        self,
        *,
        tenant_id: str,
        environment: str,
        filters: Optional[dict[str, Any]] = None,
        sort: str = "updated_at_desc",
        page_size: int = 50,
        page_token: Optional[str] = None,
    ) -> ProjectionPage:
        assert tenant_id and environment, "reader reads must be tenant/environment scoped"
        assert 1 <= page_size <= MAX_PAGE_SIZE
        active = {key: value for key, value in dict(filters or {}).items() if value not in (None, "")}
        self.page_calls.append(
            {
                "tenant_id": tenant_id,
                "environment": environment,
                "filters": active,
                "sort": sort,
                "page_size": page_size,
                "page_token": page_token,
            }
        )
        rows = self._scoped(tenant_id, environment, active)
        offset = int(page_token or 0)
        size = min(page_size, self.page_limit)
        page = rows[offset : offset + size]
        items = [
            JourneyProjection(
                projection.journey_id,
                projection.tenant_id,
                projection.environment,
                [],
                dict(projection.snapshot),
                [],
                list(projection.diagnostics),
            )
            for projection in page
        ]
        next_token = str(offset + size) if offset + size < len(rows) else None
        return ProjectionPage(items=items, next_page_token=next_token, total=len(rows))

    def get_journey(self, *, tenant_id: str, environment: str, journey_id: str) -> JourneyProjection | None:
        """Latest event per stage only, like the Postgres ``DISTINCT ON (stage_name)`` read."""
        self.journey_calls.append(journey_id)
        projection = self._materializer.get(journey_id, tenant_id=tenant_id, environment=environment)
        if projection is None:
            return None
        latest_per_stage: dict[str, dict[str, Any]] = {}
        for event in projection.timeline:
            latest_per_stage[str(event.get("stage"))] = event
        return JourneyProjection(
            projection.journey_id,
            projection.tenant_id,
            projection.environment,
            sorted(latest_per_stage.values(), key=lambda item: str(item.get("stage"))),
            dict(projection.snapshot),
            list(projection.graph_edges),
            list(projection.diagnostics),
        )

    def page_timeline(
        self,
        *,
        tenant_id: str,
        environment: str,
        journey_id: str,
        page_size: int = 50,
        page_token: Optional[str] = None,
    ) -> TimelinePage:
        """Full durable stage history, oldest first, offset cursor, real total."""
        assert tenant_id and environment and journey_id
        assert 1 <= page_size <= MAX_PAGE_SIZE
        self.timeline_calls.append({"journey_id": journey_id, "page_size": page_size, "page_token": page_token})
        projection = self._materializer.get(journey_id, tenant_id=tenant_id, environment=environment)
        events = list(projection.timeline) if projection is not None else []
        offset = int(page_token or 0)
        size = min(page_size, self.page_limit)
        page = [dict(event) for event in events[offset : offset + size]]
        next_token = str(offset + size) if offset + size < len(events) else None
        return TimelinePage(items=page, next_page_token=next_token, total=len(events))

    def controller_freshness(self, *, tenant_id: str, environment: str) -> dict[str, Any]:
        return {
            "controller_id": "canonical-lifecycle-projector",
            "generation": self.generation,
            "status": "ready",
            "source_high_watermark": 7,
            "last_successful_publish_at": NOW,
        }


class _FailingReader(_ProjectionReader):
    """Reader whose upstream fails part-way through a walk."""

    def __init__(self, events: list[dict[str, Any]], *, fail_on_journey: bool) -> None:
        super().__init__(events)
        self.fail_on_journey = fail_on_journey

    def page_journeys(self, **kwargs: Any) -> ProjectionPage:
        if not self.fail_on_journey:
            raise ProjectionReadUnavailable("Postgres projection reader is unavailable")
        return super().page_journeys(**kwargs)

    def page_timeline(self, **kwargs: Any) -> TimelinePage:
        raise ProjectionReadUnavailable("Postgres projection reader is unavailable")


def _identity(authorization: str | None) -> SimpleNamespace:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, detail="authentication required")
    token = authorization.removeprefix("Bearer ")
    user_id, role, tenant_id = token.split(":", 2)
    return SimpleNamespace(
        operator_id=user_id,
        roles=[role],
        claims={
            "sub": user_id,
            "user_id": user_id,
            "tenant_id": tenant_id,
            "allowed_tenants": [tenant_id],
        },
    )


def _require_read(identity: SimpleNamespace) -> None:
    if not {"viewer", "operator", "reviewer", "approver", "admin"}.intersection(
        identity.roles
    ):
        raise HTTPException(403, detail="read role required")


def _require_write(identity: SimpleNamespace) -> None:
    if not {"operator", "reviewer", "approver", "admin"}.intersection(identity.roles):
        raise HTTPException(403, detail="write role required")


def _bff_error(status: int, _code: Any, message: str, _reason: str, **_: Any) -> HTTPException:
    return HTTPException(status, detail=message)


class _MockWorkshopStore:
    def __init__(self, sessions: Optional[list[dict[str, Any]]] = None) -> None:
        self.sessions = sessions or []

    def list_sessions(
        self,
        *,
        user_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 100,
    ) -> tuple[list[dict[str, Any]], None]:
        results = [
            s
            for s in self.sessions
            if (user_id is None or s.get("user_id") == user_id)
            and (tenant_id is None or s.get("tenant_id") == tenant_id)
        ]
        return results[:limit], None


def _app(
    store: PerformanceSuggestionStore,
    journey_store: Any,
    workshop_store: Optional[Any] = None,
) -> FastAPI:
    app = FastAPI()
    app.include_router(
        create_performance_router(
            extract_identity=_identity,
            require_read_role=_require_read,
            require_write_role=_require_write,
            bff_error=_bff_error,
            utc_now=lambda: NOW,
            get_trade_journey_store=lambda: journey_store,
            workshop_store=workshop_store,
            suggestion_store=store,
        )
    )
    return app


def _events(*, user_id: str = "alice", tenant_id: str = "tenant-a") -> list[dict[str, Any]]:
    common = {
        "journey_id": "journey-001",
        "tenant_id": tenant_id,
        "environment": "paper",
        "source": "canonical-lifecycle-projector",
        "user_id": user_id,
        "strategy_id": "strategy-alpha",
        "decision_id": "decision-001",
        "order_id": "order-001",
        "fill_id": "fill-001",
        "reconciliation_id": "reconciliation-001",
    }
    return [
        {
            **common,
            "event_id": "event-001",
            "occurred_at": "2026-07-22T17:00:00Z",
            "stage": "trade_decision",
            "stage_status": "succeeded",
            "compliance_metrics": [
                {
                    "metric_id": "strategy-adherence",
                    "label": "Strategy adherence",
                    "value": 0.92,
                    "unit": "ratio",
                    "calculation_id": "calc-001",
                    "source_id": "compliance-projection-001",
                    "as_of": "2026-07-22T17:00:00Z",
                    "evidence_refs": ["event-001"],
                }
            ],
            "intervention": {
                "intervention_id": "intervention-001",
                "kind": "manual_override",
                "status": "closed",
                "occurred_at": "2026-07-22T17:00:00Z",
                "source_id": "intervention-ledger-001",
                "evidence_refs": ["event-001"],
            },
        },
        {
            **common,
            "event_id": "event-002",
            "occurred_at": "2026-07-22T17:10:00Z",
            "stage": "order_submission",
            "stage_status": "succeeded",
        },
        {
            **common,
            "event_id": "event-003",
            "occurred_at": "2026-07-22T17:20:00Z",
            "stage": "fill_management",
            "stage_status": "succeeded",
        },
        {
            **common,
            "event_id": "event-004",
            "occurred_at": "2026-07-22T17:30:00Z",
            "stage": "reconciliation",
            "stage_status": "succeeded",
        },
    ]


def _suggestion() -> AdjustmentSuggestion:
    return AdjustmentSuggestion(
        suggestion_id="suggestion-001",
        strategy_id="strategy-alpha",
        period="latest",
        title="Source-authored adjustment",
        rationale="Source-authored rationale",
        expected_effect=None,
        expected_risk=None,
        provenance=SuggestionProvenance(
            source_id="workshop-evaluation-001",
            source_type="governed_workshop_evaluation",
            source_version="3",
            produced_at="2026-07-22T16:45:00Z",
            evidence_refs=["evaluation-001"],
        ),
        as_of="2026-07-22T16:45:00Z",
    )


def _headers(user: str = "alice", role: str = "operator", tenant: str = "tenant-a") -> dict[str, str]:
    return {"Authorization": f"Bearer {user}:{role}:{tenant}"}


def _performance_url(period: str = "latest") -> str:
    return (
        "/bff/agora/trading-room/strategies/strategy-alpha/performance"
        f"?period={period}&environment=paper"
    )


def test_missing_sources_are_typed_unavailable_without_fabricated_values(tmp_path: Path) -> None:
    client = TestClient(
        _app(PerformanceSuggestionStore(str(tmp_path / "performance.db")), _ProjectionReader())
    )
    response = client.get(_performance_url(), headers=_headers())

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["availability"] == "unavailable"
    assert data["freshness"]["as_of"] is None
    assert set(data["freshness"]["unavailable_sources"]) == {
        "adjustment_suggestions",
        "compliance",
        "execution_history",
        "interventions",
        "warnings",
    }
    assert data["compliance"] == {
        "availability": {
            "status": "unavailable",
            "as_of": None,
            "source_ids": [],
            "reason": "compliance_metrics_unavailable",
        },
        "metrics": [],
    }
    assert data["execution_history"]["items"] == []
    assert data["adjustment_suggestions"]["items"] == []


def test_projection_preserves_source_values_identities_and_nullable_effects(tmp_path: Path) -> None:
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))
    store.upsert_suggestion(
        tenant_id="tenant-a", owner_user_id="alice", suggestion=_suggestion()
    )
    client = TestClient(_app(store, _ProjectionReader(_events())))

    response = client.get(_performance_url(), headers=_headers())
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["availability"] == "available"
    assert data["freshness"]["projection_generation"] == 42
    assert data["compliance"]["metrics"][0]["value"] == 0.92
    assert data["compliance"]["metrics"][0]["calculation_id"] == "calc-001"
    assert data["interventions"]["aggregate"] == {
        "total": 1,
        "by_status": {"closed": 1},
    }
    row = data["execution_history"]["items"][0]
    assert row["decision_ids"] == ["decision-001"]
    assert row["order_ids"] == ["order-001"]
    assert row["fill_ids"] == ["fill-001"]
    assert row["reconciliation_ids"] == ["reconciliation-001"]
    suggestion = data["adjustment_suggestions"]["items"][0]
    assert suggestion["expected_effect"] is None
    assert suggestion["expected_risk"] is None
    assert suggestion["provenance"]["source_id"] == "workshop-evaluation-001"
    assert data["no_order_route_proof"] == "agora_performance_read_only"


def test_user_and_tenant_scope_fail_closed_as_unavailable(tmp_path: Path) -> None:
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))
    store.upsert_suggestion(
        tenant_id="tenant-a", owner_user_id="alice", suggestion=_suggestion()
    )
    client = TestClient(_app(store, _ProjectionReader(_events())))

    other_user = client.get(_performance_url(), headers=_headers(user="bob"))
    other_tenant = client.get(
        _performance_url(), headers=_headers(user="alice", tenant="tenant-b")
    )
    assert other_user.status_code == 200
    assert other_user.json()["data"]["availability"] == "unavailable"
    assert other_user.json()["data"]["adjustment_suggestions"]["items"] == []
    assert other_tenant.status_code == 200
    assert other_tenant.json()["data"]["availability"] == "unavailable"


def test_viewer_can_read_but_cannot_write(tmp_path: Path) -> None:
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))
    store.upsert_suggestion(
        tenant_id="tenant-a", owner_user_id="alice", suggestion=_suggestion()
    )
    client = TestClient(_app(store, _ProjectionReader(_events())))
    assert client.get(_performance_url(), headers=_headers(role="viewer")).status_code == 200

    response = client.post(
        "/bff/agora/trading-room/strategies/strategy-alpha/performance/"
        "suggestions/suggestion-001/actions",
        headers={**_headers(role="viewer"), "Idempotency-Key": "viewer-write-001"},
        json={"action": "apply", "expected_version": 1},
    )
    assert response.status_code == 403


def test_viewer_cannot_read_live_execution_identities(tmp_path: Path) -> None:
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))
    client = TestClient(_app(store, _ProjectionReader(_events())))
    response = client.get(
        "/bff/agora/trading-room/strategies/strategy-alpha/performance"
        "?period=latest&environment=live",
        headers=_headers(role="viewer"),
    )
    assert response.status_code == 403


def test_conflicting_strategy_identity_fails_closed(tmp_path: Path) -> None:
    events = _events()
    events[-1] = {**events[-1], "strategy_id": "strategy-beta"}
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))
    client = TestClient(_app(store, _ProjectionReader(events)))
    response = client.get(_performance_url(), headers=_headers())
    assert response.status_code == 200
    assert response.json()["data"]["execution_history"]["availability"]["status"] == "unavailable"
    assert response.json()["data"]["execution_history"]["items"] == []


@pytest.mark.parametrize(
    ("action", "expected_status"),
    [
        ("apply", "applied"),
        ("reject", "rejected"),
        ("return_to_workshop", "returned_to_workshop"),
    ],
)
def test_each_governed_action_returns_durable_receipt(
    tmp_path: Path, action: str, expected_status: str
) -> None:
    store = PerformanceSuggestionStore(str(tmp_path / f"{action}.db"))
    store.upsert_suggestion(
        tenant_id="tenant-a", owner_user_id="alice", suggestion=_suggestion()
    )
    client = TestClient(_app(store, _ProjectionReader(_events())))
    response = client.post(
        "/bff/agora/trading-room/strategies/strategy-alpha/performance/"
        "suggestions/suggestion-001/actions",
        headers={**_headers(), "Idempotency-Key": f"{action}-receipt-001"},
        json={"action": action, "expected_version": 1, "reason": "operator decision"},
    )
    assert response.status_code == 200, response.text
    receipt = response.json()["data"]
    assert receipt["status"] == expected_status
    assert receipt["version"] == 2
    assert receipt["authoritative_readback"]["status"] == expected_status
    assert receipt["execution_authority"] == "none"
    assert receipt["no_order_route_proof"] == "agora_suggestion_state_only"


def test_idempotency_cas_audit_and_restart_readback(tmp_path: Path) -> None:
    db_path = tmp_path / "performance.db"
    store = PerformanceSuggestionStore(str(db_path))
    store.upsert_suggestion(
        tenant_id="tenant-a", owner_user_id="alice", suggestion=_suggestion()
    )
    client = TestClient(_app(store, _ProjectionReader(_events())))
    url = (
        "/bff/agora/trading-room/strategies/strategy-alpha/performance/"
        "suggestions/suggestion-001/actions"
    )
    headers = {**_headers(), "Idempotency-Key": "apply-suggestion-001"}
    first = client.post(
        url,
        headers=headers,
        json={"action": "apply", "expected_version": 1, "reason": "accepted"},
    )
    replay = client.post(
        url,
        headers=headers,
        json={"action": "apply", "expected_version": 1, "reason": "accepted"},
    )
    conflict = client.post(
        url,
        headers=headers,
        json={"action": "reject", "expected_version": 1, "reason": "different"},
    )
    stale = client.post(
        url,
        headers={**_headers(), "Idempotency-Key": "apply-suggestion-stale"},
        json={"action": "reject", "expected_version": 1},
    )

    assert first.status_code == 200, first.text
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["receipt_id"] == first.json()["data"]["receipt_id"]
    assert replay.json()["data"]["idempotent_replay"] is True
    assert replay.json()["meta"]["idempotent_replay"] is True
    assert conflict.status_code == 409
    assert stale.status_code == 409
    audits = store.list_audit_events(
        tenant_id="tenant-a", owner_user_id="alice", suggestion_id="suggestion-001"
    )
    assert len(audits) == 1
    assert audits[0]["receipt_id"] == first.json()["data"]["receipt_id"]

    restarted_store = PerformanceSuggestionStore(str(db_path))
    restarted_client = TestClient(_app(restarted_store, _ProjectionReader(_events())))
    receipt_id = first.json()["data"]["receipt_id"]
    readback = restarted_client.get(
        f"/bff/agora/performance/action-receipts/{receipt_id}", headers=_headers()
    )
    projection = restarted_client.get(_performance_url(), headers=_headers())
    cross_user = restarted_client.get(
        f"/bff/agora/performance/action-receipts/{receipt_id}",
        headers=_headers(user="bob"),
    )
    assert readback.status_code == 200, readback.text
    assert readback.json()["data"]["status"] == "applied"
    assert projection.json()["data"]["adjustment_suggestions"]["items"][0][
        "status"
    ] == "applied"
    assert cross_user.status_code == 404


def test_openapi_publishes_typed_performance_contracts(tmp_path: Path) -> None:
    app = _app(
        PerformanceSuggestionStore(str(tmp_path / "performance.db")), _ProjectionReader()
    )
    schema = app.openapi()
    read_path = "/bff/agora/trading-room/strategies/{strategy_id}/performance"
    action_path = (
        "/bff/agora/trading-room/strategies/{strategy_id}/performance/"
        "suggestions/{suggestion_id}/actions"
    )
    receipt_path = "/bff/agora/performance/action-receipts/{receipt_id}"
    assert schema["paths"][read_path]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]["$ref"].endswith("/PerformanceProjectionEnvelope")
    assert schema["paths"][action_path]["post"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]["$ref"].endswith("/SuggestionActionEnvelope")
    assert schema["paths"][receipt_path]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]["$ref"].endswith("/SuggestionActionEnvelope")


def test_static_v1_10_bundle_hashes_definitions_and_routes_are_locked() -> None:
    schema = json.loads(STATIC_SCHEMA_PATH.read_text(encoding="utf-8"))
    manifest = json.loads(STATIC_MANIFEST_PATH.read_text(encoding="utf-8"))
    bundle = json.loads(STATIC_BUNDLE_PATH.read_text(encoding="utf-8"))
    parent_path = AGORA_SPECS / "bundle_index.v1_9.json"

    def sha256(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    assert bundle["extends"] == {
        "bundle_path": "services/control-plane/specs/agora/bundle_index.v1_9.json",
        "bundle_version": "1.9",
        "bundle_index_sha256": sha256(parent_path),
    }
    expected_files = {
        "specs/agora/v11/performance_truth.schema.json": sha256(STATIC_SCHEMA_PATH),
        "specs/agora/v11/capability_manifest_v1_10.json": sha256(
            STATIC_MANIFEST_PATH
        ),
    }
    for relative_path, expected_hash in expected_files.items():
        assert bundle["files"][relative_path] == expected_hash
    assert bundle["openapi"]["sha256"] == sha256(STATIC_OPENAPI_PATH)
    assert set(schema["definitions"]) <= set(bundle["required_definition_checksums"])
    assert set(schema["definitions"]) <= set(manifest["required_definition_checksums"])
    for name in schema["definitions"]:
        expected = bundle["required_definition_checksums"][name]
        canonical = json.dumps(
            schema["definitions"][name], sort_keys=True, separators=(",", ":")
        )
        assert hashlib.sha256(canonical.encode()).hexdigest() == expected, name

    openapi = yaml.safe_load(STATIC_OPENAPI_PATH.read_text(encoding="utf-8"))
    openapi_routes = {
        f"{method.upper()} {path}"
        for path, item in openapi["paths"].items()
        for method in item
        if method.lower() in {"get", "post", "put", "patch", "delete"}
    }
    manifest_routes = {
        route
        for capability in manifest["capabilities"]
        for route in capability["routes"]
    }
    assert openapi_routes == manifest_routes
    assert openapi["info"]["x-implementation-status"] == "implemented"


def test_static_schema_accepts_live_projection_and_action_receipt(tmp_path: Path) -> None:
    schema = json.loads(STATIC_SCHEMA_PATH.read_text(encoding="utf-8"))
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))
    store.upsert_suggestion(
        tenant_id="tenant-a", owner_user_id="alice", suggestion=_suggestion()
    )
    client = TestClient(_app(store, _ProjectionReader(_events())))
    projection = client.get(_performance_url(), headers=_headers()).json()
    action = client.post(
        "/bff/agora/trading-room/strategies/strategy-alpha/performance/"
        "suggestions/suggestion-001/actions",
        headers={**_headers(), "Idempotency-Key": "static-schema-001"},
        json={"action": "return_to_workshop", "expected_version": 1},
    ).json()

    projection_validator = Draft202012Validator(
        schema,
        format_checker=FormatChecker(),
    )
    action_schema = {
        "$schema": schema["$schema"],
        "$ref": "#/definitions/SuggestionActionEnvelope",
        "definitions": schema["definitions"],
    }
    action_validator = Draft202012Validator(
        action_schema,
        format_checker=FormatChecker(),
    )
    assert list(projection_validator.iter_errors(projection)) == []
    assert list(action_validator.iter_errors(action)) == []


def test_performance_attribution_real_empty_scope_is_available_with_no_rows(tmp_path: Path) -> None:
    """A caller with no Strategy Workshop session returns 200 with zero rows and never calls the reader."""
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))
    reader = _ProjectionReader()
    client = TestClient(_app(store, reader))
    response = client.get(ATTRIBUTION_URL, headers=_headers())
    assert response.status_code == 200, response.text
    body = response.json()
    data = body["data"]
    meta = body["meta"]
    assert data["id"] == "agora-trading-room-performance-attribution-by-strategy"
    assert data["dimensions"] == ["strategy"]
    assert data["items"] == []
    assert data["summary"]["row_count"] == 0
    assert data["summary"]["returned_row_count"] == 0
    assert data["summary"]["runtime_count"] == 0
    assert data["summary"]["total_pnl"] is None
    assert data["summary"]["basis"] == "owner_scoped_strategy_attribution"
    assert meta["no_order_route_proof"] == "agora_performance_read_only"
    assert meta["scope"] == {
        "tenant_id": "tenant-a",
        "owner_user_id": "alice",
        "environment": "paper",
    }
    assert meta["availability"] == "available"
    assert meta["unavailable_sources"] == ["strategy_directory", "telemetry"]
    assert meta["surfaces"]["strategy_directory"] == {
        "status": "unavailable",
        "as_of": None,
        "source_ids": [],
        "reason": "no_workshop_strategies",
    }
    assert meta["surfaces"]["telemetry"] == {
        "status": "unavailable",
        "as_of": None,
        "source_ids": [],
        "reason": "no_current_rows",
    }
    assert meta["surfaces"]["trade_journeys"] == {
        "status": "available",
        "as_of": NOW,
        "source_ids": [],
        "reason": None,
    }
    # No Strategy Workshop sessions means zero projection reader calls.
    assert reader.page_calls == []


def test_performance_attribution_no_workshop_sessions_never_calls_raising_reader(tmp_path: Path) -> None:
    """Acceptance 3: caller with no Strategy Workshop session returns 200 with 0 rows
    and no_workshop_strategies without calling the trade journey projection reader."""
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))

    class _RaisingReader:
        def page_journeys(self, **kwargs: Any) -> Any:
            raise AssertionError("page_journeys must not be called when caller has no workshop sessions")

        def page_timeline(self, **kwargs: Any) -> Any:
            raise AssertionError("page_timeline must not be called when caller has no workshop sessions")

    client = TestClient(_app(store, _RaisingReader(), workshop_store=_MockWorkshopStore(sessions=[])))
    response = client.get(ATTRIBUTION_URL, headers=_headers())
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["data"]["items"] == []
    assert body["data"]["summary"]["row_count"] == 0
    assert body["meta"]["surfaces"]["strategy_directory"]["reason"] == "no_workshop_strategies"


def test_performance_attribution_excludes_non_workshop_persona_journeys_owned_by_same_user(
    tmp_path: Path,
) -> None:
    """Acceptance 4: journeys are read per caller workshop strategy id through the reader
    strategy filter; a journey whose strategy is not one of the caller's workshop
    strategies never creates or feeds a row even when every event carries the caller's user id."""
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))
    workshop = _MockWorkshopStore(
        sessions=[
            {
                "workshop_id": "ws-alice-1",
                "strategy_id": "strategy-alpha",
                "title": "Alice Workshop Alpha",
                "user_id": "alice",
                "tenant_id": "tenant-a",
            }
        ]
    )
    workshop_events = _events(user_id="alice", tenant_id="tenant-a")
    workshop_events[2]["metrics"] = {"pnl": 250.0}

    persona_events = _events(user_id="alice", tenant_id="tenant-a")
    for idx, ev in enumerate(persona_events):
        ev["journey_id"] = "journey-institutional-persona-001"
        ev["event_id"] = f"event-persona-{idx:03d}"
        ev["strategy_id"] = "persona-institutional-strategy"
        ev["fill_id"] = "fill-persona-001"
    persona_events[2]["metrics"] = {"pnl": 99999.0}

    reader = _ProjectionReader(workshop_events + persona_events)
    client = TestClient(_app(store, reader, workshop_store=workshop))

    response = client.get(ATTRIBUTION_URL, headers=_headers(user="alice"))
    assert response.status_code == 200, response.text
    body = response.json()
    items = body["data"]["items"]
    assert [row["dimension_key"] for row in items] == ["strategy-alpha"]
    assert items[0]["total_pnl"] == 250.0
    assert items[0]["metrics"]["total_trades"] == 1
    assert body["data"]["summary"]["row_count"] == 1
    assert body["data"]["summary"]["total_pnl"] == 250.0
    assert body["data"]["summary"]["total_trades"] == 1
    assert body["meta"]["surfaces"]["trade_journeys"]["source_ids"] == ["journey-001"]
    assert "persona-institutional-strategy" not in response.text
    assert "journey-institutional-persona-001" not in response.text
    assert [call["filters"] for call in reader.page_calls] == [{"strategy_id": "strategy-alpha"}]

    # Direct filter on the non-workshop strategy returns 0 rows and makes 0 reader calls.
    reader.page_calls.clear()
    filtered = client.get(
        f"{ATTRIBUTION_URL}?strategy_id=persona-institutional-strategy",
        headers=_headers(user="alice"),
    )
    assert filtered.status_code == 200, filtered.text
    assert filtered.json()["data"]["items"] == []
    assert reader.page_calls == []


@pytest.mark.parametrize(
    ("reader", "expected_reason"),
    [
        (None, "projection_reader_not_configured"),
        (
            UnavailableProjectionReader("PANTHEON_BFF_TRADE_JOURNEY_PROJECTION_DSN is required"),
            "projection_reader_unavailable:PANTHEON_BFF_TRADE_JOURNEY_PROJECTION_DSN is required",
        ),
        (
            _FailingReader(
                [{**e, "strategy_id": "alice-strategy-alpha"} for e in _events()],
                fail_on_journey=False,
            ),
            "projection_reader_unavailable:Postgres projection reader is unavailable",
        ),
        (
            _FailingReader(
                [{**e, "strategy_id": "alice-strategy-alpha"} for e in _events()],
                fail_on_journey=True,
            ),
            "projection_reader_unavailable:Postgres projection reader is unavailable",
        ),
    ],
    ids=["not_configured", "unavailable_sentinel", "page_read_fails", "timeline_read_fails"],
)
def test_performance_attribution_reader_outage_is_typed_unavailable_not_empty(
    tmp_path: Path, reader: Any, expected_reason: str
) -> None:
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))
    workshop = _MockWorkshopStore(
        sessions=[
            {
                "workshop_id": "ws-alice-1",
                "strategy_id": "alice-strategy-alpha",
                "title": "Alice Alpha Strategy",
                "user_id": "alice",
                "tenant_id": "tenant-a",
            }
        ]
    )
    client = TestClient(_app(store, reader, workshop_store=workshop))
    response = client.get(ATTRIBUTION_URL, headers=_headers())
    assert response.status_code == 200, response.text
    body = response.json()
    meta = body["meta"]
    assert meta["availability"] == "unavailable"
    assert meta["surfaces"]["trade_journeys"]["status"] == "unavailable"
    assert meta["surfaces"]["trade_journeys"]["reason"] == expected_reason
    assert meta["surfaces"]["trade_journeys"]["as_of"] is None
    assert meta["surfaces"]["telemetry"] == {
        "status": "unavailable",
        "as_of": None,
        "source_ids": [],
        "reason": "trade_journeys_unavailable",
    }
    assert meta["unavailable_sources"] == ["telemetry", "trade_journeys"]
    # Directory strategies are still listed, but with no fabricated performance.
    row = body["data"]["items"][0]
    assert row["dimension_key"] == "alice-strategy-alpha"
    assert row["data_confidence"] == "unavailable"
    assert row["source_status"] == "unavailable"
    assert row["total_pnl"] is None
    assert row["metrics"]["total_pnl"] is None
    assert row["metrics"]["total_trades"] == 0
    assert body["data"]["summary"]["total_pnl"] is None


def test_performance_attribution_is_tenant_and_environment_scoped(tmp_path: Path) -> None:
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))
    paper = _events(user_id="alice", tenant_id="tenant-a")
    live = _events(user_id="alice", tenant_id="tenant-a")
    for index, event in enumerate(live):
        event["environment"] = "live"
        event["journey_id"] = "journey-live-001"
        event["event_id"] = f"event-live-{index:03d}"
        event["strategy_id"] = "strategy-alpha"
    other_tenant = _events(user_id="alice", tenant_id="tenant-b")
    for index, event in enumerate(other_tenant):
        event["journey_id"] = "journey-b-001"
        event["event_id"] = f"event-b-{index:03d}"
        event["strategy_id"] = "strategy-tenant-b"
    workshop = _MockWorkshopStore(
        sessions=[
            {
                "workshop_id": "ws-a-1",
                "strategy_id": "strategy-alpha",
                "title": "strategy-alpha",
                "user_id": "alice",
                "tenant_id": "tenant-a",
            },
            {
                "workshop_id": "ws-b-1",
                "strategy_id": "strategy-tenant-b",
                "title": "strategy-tenant-b",
                "user_id": "alice",
                "tenant_id": "tenant-b",
            },
        ]
    )
    reader = _ProjectionReader(paper + live + other_tenant)
    client = TestClient(_app(store, reader, workshop_store=workshop))

    default_paper = client.get(ATTRIBUTION_URL, headers=_headers())
    assert default_paper.status_code == 200, default_paper.text
    assert [row["dimension_key"] for row in default_paper.json()["data"]["items"]] == ["strategy-alpha"]
    assert default_paper.json()["meta"]["surfaces"]["trade_journeys"]["source_ids"] == ["journey-001"]
    assert "journey-live-001" not in default_paper.text
    assert "strategy-tenant-b" not in default_paper.text

    operator_live = client.get(f"{ATTRIBUTION_URL}?environment=live", headers=_headers())
    assert operator_live.status_code == 200, operator_live.text
    assert [row["dimension_key"] for row in operator_live.json()["data"]["items"]] == ["strategy-alpha"]
    assert operator_live.json()["meta"]["surfaces"]["trade_journeys"]["source_ids"] == ["journey-live-001"]
    assert operator_live.json()["meta"]["scope"]["environment"] == "live"

    viewer_live = client.get(f"{ATTRIBUTION_URL}?environment=live", headers=_headers(role="viewer"))
    assert viewer_live.status_code == 403

    tenant_b = client.get(ATTRIBUTION_URL, headers=_headers(tenant="tenant-b"))
    assert tenant_b.status_code == 200, tenant_b.text
    assert [row["dimension_key"] for row in tenant_b.json()["data"]["items"]] == ["strategy-tenant-b"]
    assert "strategy-alpha" not in tenant_b.text
    assert {call["tenant_id"] for call in reader.page_calls} == {"tenant-a", "tenant-b"}
    assert {call["environment"] for call in reader.page_calls} == {"paper", "live"}


def test_performance_attribution_walks_reader_pages_and_scopes_owner_via_stage_reads(
    tmp_path: Path,
) -> None:
    """Page rows carry no timeline; owner scoping must come from ``page_timeline``."""
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))
    events: list[dict[str, Any]] = []
    for index in range(5):
        owner = "alice" if index % 2 == 0 else "bob"
        for event in _events(user_id=owner, tenant_id="tenant-a"):
            events.append(
                {
                    **event,
                    "journey_id": f"journey-{index:03d}",
                    "event_id": f"{event['event_id']}-{index:03d}",
                    "strategy_id": "strategy-000",
                    "fill_id": f"fill-{index:03d}",
                    "occurred_at": event["occurred_at"].replace("T17", f"T{10 + index:02d}"),
                }
            )
    workshop = _MockWorkshopStore(
        sessions=[
            {
                "workshop_id": "ws-alice-000",
                "strategy_id": "strategy-000",
                "title": "strategy-000",
                "user_id": "alice",
                "tenant_id": "tenant-a",
            }
        ]
    )
    reader = _ProjectionReader(events, page_limit=2)
    client = TestClient(_app(store, reader, workshop_store=workshop))

    response = client.get(ATTRIBUTION_URL, headers=_headers(user="alice"))
    assert response.status_code == 200, response.text
    body = response.json()
    assert [row["dimension_key"] for row in body["data"]["items"]] == [
        "strategy-000",
    ]
    assert body["data"]["items"][0]["metrics"]["total_trades"] == 3
    assert "bob" not in response.text
    assert body["meta"]["availability"] == "available"
    assert body["meta"]["surfaces"]["trade_journeys"]["source_ids"] == [
        "journey-000",
        "journey-002",
        "journey-004",
    ]
    # Three reader pages of two, cursor threaded between calls; every row needed
    # its full durable history (two timeline pages of two each, then the tail).
    assert [call["page_token"] for call in reader.page_calls] == [None, "2", "4"]
    assert reader.journey_calls == []
    assert sorted({call["journey_id"] for call in reader.timeline_calls}) == [
        f"journey-{index:03d}" for index in range(5)
    ]
    assert [call["page_token"] for call in reader.timeline_calls if call["journey_id"] == "journey-000"] == [
        None,
        "2",
    ]


def test_performance_attribution_strategy_filter_and_period_narrow_the_reader_query(
    tmp_path: Path,
) -> None:
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))
    recent = _events(user_id="alice", tenant_id="tenant-a")
    stale = _events(user_id="alice", tenant_id="tenant-a")
    for index, event in enumerate(stale):
        event["journey_id"] = "journey-stale"
        event["event_id"] = f"event-stale-{index:03d}"
        event["strategy_id"] = "strategy-stale"
        event["occurred_at"] = event["occurred_at"].replace("2026-07-22", "2026-06-01")
    workshop = _MockWorkshopStore(
        sessions=[
            {
                "workshop_id": "ws-alpha",
                "strategy_id": "strategy-alpha",
                "title": "strategy-alpha",
                "user_id": "alice",
                "tenant_id": "tenant-a",
            },
            {
                "workshop_id": "ws-stale",
                "strategy_id": "strategy-stale",
                "title": "strategy-stale",
                "user_id": "alice",
                "tenant_id": "tenant-a",
            },
        ]
    )
    reader = _ProjectionReader(recent + stale)
    client = TestClient(_app(store, reader, workshop_store=workshop))

    filtered = client.get(f"{ATTRIBUTION_URL}?strategy_id=strategy-alpha", headers=_headers())
    assert filtered.status_code == 200, filtered.text
    assert [row["dimension_key"] for row in filtered.json()["data"]["items"]] == ["strategy-alpha"]
    assert reader.page_calls[-1]["filters"] == {"strategy_id": "strategy-alpha"}

    seven_days = client.get(f"{ATTRIBUTION_URL}?period=7d", headers=_headers())
    assert seven_days.status_code == 200, seven_days.text
    assert [row["dimension_key"] for row in seven_days.json()["data"]["items"]] == [
        "strategy-alpha",
        "strategy-stale",
    ]
    assert reader.page_calls[-1]["filters"] == {
        "strategy_id": "strategy-stale",
        "date_from": "2026-07-15T18:00:00Z",
    }
    assert seven_days.json()["meta"]["surfaces"]["trade_journeys"]["source_ids"] == ["journey-001"]

    everything = client.get(f"{ATTRIBUTION_URL}?period=all", headers=_headers())
    assert [row["dimension_key"] for row in everything.json()["data"]["items"]] == [
        "strategy-alpha",
        "strategy-stale",
    ]
    assert sorted(everything.json()["meta"]["surfaces"]["trade_journeys"]["source_ids"]) == [
        "journey-001",
        "journey-stale",
    ]


def test_scan_owner_journeys_reports_truncation_as_partial() -> None:
    events: list[dict[str, Any]] = []
    for index in range(4):
        for event in _events(user_id="alice", tenant_id="tenant-a"):
            events.append(
                {
                    **event,
                    "journey_id": f"journey-{index:03d}",
                    "event_id": f"{event['event_id']}-{index:03d}",
                    "strategy_id": f"strategy-{index:03d}",
                }
            )
    reader = _ProjectionReader(events, page_limit=2)
    scan = scan_owner_journeys(
        reader,
        tenant_id="tenant-a",
        environment="paper",
        owner_user_id="alice",
        period="latest",
        now=datetime(2026, 7, 22, 18, tzinfo=timezone.utc),
        max_journeys=2,
    )
    assert scan.status == "partial"
    assert scan.reason == "journey_scan_truncated"
    assert scan.scanned == 2
    assert scan.scope_total == 4
    assert len(scan.projections) == 2
    assert scan.controller["generation"] == 42


def test_scan_owner_journeys_drops_journeys_whose_history_exceeds_the_timeline_bound() -> None:
    """A journey that cannot be read completely is never scoped from a prefix."""
    reader = _ProjectionReader(_events(), page_limit=2)
    scan = scan_owner_journeys(
        reader,
        tenant_id="tenant-a",
        environment="paper",
        owner_user_id="alice",
        period="latest",
        now=datetime(2026, 7, 22, 18, tzinfo=timezone.utc),
        max_timeline_events=2,
    )
    assert scan.status == "partial"
    assert scan.reason == "journey_timeline_truncated"
    assert scan.projections == []


def test_performance_attribution_counts_two_fills_in_one_stage_exactly_once_each(
    tmp_path: Path,
) -> None:
    """``get_journey`` keeps one event per stage; the durable history must be used."""
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))
    events = _events(user_id="alice", tenant_id="tenant-a")
    for event in events:
        event.pop("fill_id")
    events.append(
        {
            **events[2],
            "event_id": "event-003-a",
            "occurred_at": "2026-07-22T17:20:00Z",
            "fill_id": "fill-001",
        }
    )
    events.append(
        {
            **events[2],
            "event_id": "event-003-b",
            "occurred_at": "2026-07-22T17:21:00Z",
            "fill_id": "fill-002",
        }
    )
    events.append(
        {
            **events[2],
            "event_id": "event-003-c",
            "occurred_at": "2026-07-22T17:22:00Z",
            "fill_id": "fill-002",
        }
    )
    reader = _ProjectionReader(events)
    # Latest-per-stage read would see only fill-002.
    assert {
        event.get("fill_id")
        for event in reader.get_journey(
            tenant_id="tenant-a", environment="paper", journey_id="journey-001"
        ).timeline
    } == {None, "fill-002"}

    workshop = _MockWorkshopStore(
        sessions=[
            {
                "workshop_id": "ws-alice-alpha",
                "strategy_id": "strategy-alpha",
                "title": "strategy-alpha",
                "user_id": "alice",
                "tenant_id": "tenant-a",
            }
        ]
    )
    client = TestClient(_app(store, reader, workshop_store=workshop))
    response = client.get(ATTRIBUTION_URL, headers=_headers(user="alice"))
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert len(data["items"]) == 1
    assert data["items"][0]["metrics"]["total_trades"] == 2
    assert data["summary"]["total_trades"] == 2


def test_performance_attribution_owner_conflict_on_earlier_event_stays_invisible(
    tmp_path: Path,
) -> None:
    """A journey Bob touched earlier is not Alice's, even if the latest events look like hers."""
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))
    events = _events(user_id="alice", tenant_id="tenant-a")
    events.insert(
        2,
        {
            **events[2],
            "event_id": "event-003-bob",
            "occurred_at": "2026-07-22T17:19:00Z",
            "user_id": "bob",
            "fill_id": "fill-bob",
        },
    )
    reader = _ProjectionReader(events)
    latest_per_stage = reader.get_journey(
        tenant_id="tenant-a", environment="paper", journey_id="journey-001"
    )
    assert {event["user_id"] for event in latest_per_stage.timeline} == {"alice"}

    workshop = _MockWorkshopStore(
        sessions=[
            {
                "workshop_id": "ws-alice-alpha",
                "strategy_id": "strategy-alpha",
                "title": "strategy-alpha",
                "user_id": "alice",
                "tenant_id": "tenant-a",
            },
            {
                "workshop_id": "ws-bob-alpha",
                "strategy_id": "strategy-alpha",
                "title": "strategy-alpha",
                "user_id": "bob",
                "tenant_id": "tenant-a",
            },
        ]
    )
    client = TestClient(_app(store, reader, workshop_store=workshop))
    for user in ("alice", "bob"):
        response = client.get(ATTRIBUTION_URL, headers=_headers(user=user))
        assert response.status_code == 200, response.text
        body = response.json()
        assert len(body["data"]["items"]) == 1
        assert body["data"]["items"][0]["metrics"]["total_trades"] == 0
        assert body["data"]["items"][0]["total_pnl"] is None
        assert body["meta"]["surfaces"]["trade_journeys"]["source_ids"] == []
        assert body["meta"]["availability"] == "available"
        assert "fill-bob" not in response.text


def test_performance_attribution_never_exposes_other_owners_counts_or_ids(
    tmp_path: Path,
) -> None:
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))
    alice_events = _events(user_id="alice", tenant_id="tenant-a")
    workshop = _MockWorkshopStore(
        sessions=[
            {
                "workshop_id": "ws-alice-alpha",
                "strategy_id": "strategy-alpha",
                "title": "strategy-alpha",
                "user_id": "alice",
                "tenant_id": "tenant-a",
            },
            *[
                {
                    "workshop_id": f"ws-bob-{index:03d}",
                    "strategy_id": f"bob-strategy-{index:03d}",
                    "title": f"bob-strategy-{index:03d}",
                    "user_id": "bob",
                    "tenant_id": "tenant-a",
                }
                for index in range(3)
            ],
        ]
    )
    baseline = TestClient(_app(store, _ProjectionReader(alice_events), workshop_store=workshop))
    alone = baseline.get(ATTRIBUTION_URL, headers=_headers(user="alice")).json()

    bob_events: list[dict[str, Any]] = []
    for index in range(3):
        for event in _events(user_id="bob", tenant_id="tenant-a"):
            bob_events.append(
                {
                    **event,
                    "journey_id": f"journey-bob-{index:03d}",
                    "event_id": f"{event['event_id']}-bob-{index:03d}",
                    "strategy_id": f"bob-strategy-{index:03d}",
                    "fill_id": f"fill-bob-{index:03d}",
                }
            )
    shared = TestClient(_app(store, _ProjectionReader(alice_events + bob_events), workshop_store=workshop))
    with_bob = shared.get(ATTRIBUTION_URL, headers=_headers(user="alice"))
    assert with_bob.status_code == 200, with_bob.text
    assert "bob" not in with_bob.text
    # Byte-for-byte identical: Bob's rows change nothing Alice can observe.
    assert with_bob.json() == alone
    surface = with_bob.json()["meta"]["surfaces"]["trade_journeys"]
    assert set(surface) == {"status", "as_of", "source_ids", "reason"}


def test_performance_attribution_truncated_owner_query_stays_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from . import journeys as journeys_module

    monkeypatch.setattr(journeys_module, "MAX_JOURNEY_SCAN", 2)
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))
    events: list[dict[str, Any]] = []
    for index in range(4):
        for event in _events(user_id="alice", tenant_id="tenant-a"):
            events.append(
                {
                    **event,
                    "journey_id": f"journey-{index:03d}",
                    "event_id": f"{event['event_id']}-{index:03d}",
                    "strategy_id": "strategy-000",
                    "occurred_at": event["occurred_at"].replace("T17", f"T{10 + index:02d}"),
                }
            )
    workshop = _MockWorkshopStore(
        sessions=[
            {
                "workshop_id": "ws-alice-000",
                "strategy_id": "strategy-000",
                "title": "strategy-000",
                "user_id": "alice",
                "tenant_id": "tenant-a",
            }
        ]
    )
    client = TestClient(_app(store, _ProjectionReader(events, page_limit=2), workshop_store=workshop))
    response = client.get(ATTRIBUTION_URL, headers=_headers(user="alice"))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["meta"]["availability"] == "partial"
    assert body["meta"]["surfaces"]["trade_journeys"]["status"] == "partial"
    assert body["meta"]["surfaces"]["trade_journeys"]["reason"] == "journey_scan_truncated"
    assert body["meta"]["surfaces"]["telemetry"]["status"] == "unavailable"
    assert [row["dimension_key"] for row in body["data"]["items"]] == ["strategy-000"]
    assert body["meta"]["surfaces"]["trade_journeys"]["source_ids"] == ["journey-002", "journey-003"]


def test_performance_attribution_does_not_invent_fill_rate_or_slippage(tmp_path: Path) -> None:
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))
    measured = [
        {
            **event,
            "journey_id": "journey-measured",
            "event_id": f"{event['event_id']}-measured",
            "strategy_id": "strategy-measured",
            "fill_id": "fill-measured",
        }
        for event in _events(user_id="alice", tenant_id="tenant-a")
    ]
    measured[2]["metrics"] = {"pnl": 10.0, "fill_rate": 0.5, "slippage_bps": 4.0}
    workshop = _MockWorkshopStore(
        sessions=[
            {
                "workshop_id": "ws-alpha",
                "strategy_id": "strategy-alpha",
                "title": "strategy-alpha",
                "user_id": "alice",
                "tenant_id": "tenant-a",
            },
            {
                "workshop_id": "ws-measured",
                "strategy_id": "strategy-measured",
                "title": "strategy-measured",
                "user_id": "alice",
                "tenant_id": "tenant-a",
            },
        ]
    )
    client = TestClient(_app(store, _ProjectionReader(_events() + measured), workshop_store=workshop))
    response = client.get(ATTRIBUTION_URL, headers=_headers(user="alice"))
    assert response.status_code == 200, response.text
    rows = {row["dimension_key"]: row for row in response.json()["data"]["items"]}
    unmeasured = rows["strategy-alpha"]["metrics"]
    assert unmeasured["total_trades"] == 1
    assert unmeasured["average_fill_rate"] is None
    assert unmeasured["average_slippage_bps"] is None
    assert rows["strategy-measured"]["metrics"]["average_fill_rate"] == 0.5
    assert rows["strategy-measured"]["metrics"]["average_slippage_bps"] == 4.0
    summary = response.json()["data"]["summary"]
    assert summary["average_fill_rate"] == 0.5
    assert summary["average_slippage_bps"] == 4.0


def test_performance_attribution_owner_isolation_alice_cannot_observe_bob(tmp_path: Path) -> None:
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))
    workshop = _MockWorkshopStore(
        sessions=[
            {
                "workshop_id": "ws-alice-1",
                "strategy_id": "alice-strategy-alpha",
                "title": "Alice Alpha Strategy",
                "user_id": "alice",
                "tenant_id": "tenant-a",
            },
            {
                "workshop_id": "ws-bob-1",
                "strategy_id": "bob-secret-strategy",
                "title": "Bob Top Secret",
                "user_id": "bob",
                "tenant_id": "tenant-a",
            },
        ]
    )
    alice_events = _events(user_id="alice", tenant_id="tenant-a")
    for ev in alice_events:
        ev["strategy_id"] = "alice-strategy-alpha"
    bob_events = _events(user_id="bob", tenant_id="tenant-a")
    for i, ev in enumerate(bob_events):
        ev["strategy_id"] = "bob-secret-strategy"
        ev["journey_id"] = "journey-bob-001"
        ev["event_id"] = f"event-bob-{i:03d}"
        ev["decision_id"] = "decision-bob-001"
        ev["order_id"] = "order-bob-001"
        ev["fill_id"] = "fill-bob-001"
        ev["reconciliation_id"] = "reconciliation-bob-001"

    client = TestClient(_app(store, _ProjectionReader(alice_events + bob_events), workshop_store=workshop))

    # 1. Alice query: sees only Alice's strategy
    alice_resp = client.get(
        "/bff/agora/trading-room/performance-attribution/by-strategy",
        headers=_headers(user="alice"),
    )
    assert alice_resp.status_code == 200, alice_resp.text
    alice_data = alice_resp.json()["data"]
    alice_meta = alice_resp.json()["meta"]
    assert len(alice_data["items"]) == 1
    assert alice_data["items"][0]["dimension_key"] == "alice-strategy-alpha"
    assert alice_data["items"][0]["label"] == "Alice Alpha Strategy"
    assert alice_data["summary"]["row_count"] == 1
    assert alice_meta["scope"] == {"tenant_id": "tenant-a", "owner_user_id": "alice", "environment": "paper"}
    assert alice_meta["surfaces"]["strategy_directory"]["source_ids"] == ["alice-strategy-alpha"]
    assert "bob-secret-strategy" not in str(alice_resp.json())

    # 2. Alice attempts to probe Bob's strategy_id: returns empty/total 0 (no existence leakage)
    probe_resp = client.get(
        "/bff/agora/trading-room/performance-attribution/by-strategy?strategy_id=bob-secret-strategy",
        headers=_headers(user="alice"),
    )
    assert probe_resp.status_code == 200, probe_resp.text
    probe_data = probe_resp.json()["data"]
    assert len(probe_data["items"]) == 0
    assert probe_data["summary"]["row_count"] == 0

    # 3. Bob query: sees only Bob's strategy
    bob_resp = client.get(
        "/bff/agora/trading-room/performance-attribution/by-strategy",
        headers=_headers(user="bob"),
    )
    assert bob_resp.status_code == 200, bob_resp.text
    bob_data = bob_resp.json()["data"]
    bob_meta = bob_resp.json()["meta"]
    assert len(bob_data["items"]) == 1
    assert bob_data["items"][0]["dimension_key"] == "bob-secret-strategy"
    assert bob_data["items"][0]["label"] == "Bob Top Secret"
    assert bob_data["summary"]["row_count"] == 1
    assert bob_meta["scope"] == {"tenant_id": "tenant-a", "owner_user_id": "bob", "environment": "paper"}
    assert bob_meta["surfaces"]["strategy_directory"]["source_ids"] == ["bob-secret-strategy"]
    assert "alice-strategy-alpha" not in str(bob_resp.json())


def test_performance_attribution_metrics_and_period_filtering(tmp_path: Path) -> None:
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))
    events = [
        {
            "journey_id": "j-1",
            "tenant_id": "tenant-a",
            "environment": "paper",
            "source": "canonical-lifecycle-projector",
            "user_id": "alice",
            "strategy_id": "strat-1",
            "event_id": "ev-1",
            "occurred_at": "2026-07-22T17:00:00Z",
            "stage": "trade_decision",
            "stage_status": "succeeded",
            "metrics": {
                "pnl": 1250.50,
                "unrealized_pnl": 250.50,
                "realized_pnl": 1000.0,
                "notional": 50000.0,
                "exposure": 15000.0,
                "drawdown": -0.045,
                "fill_rate": 0.98,
                "slippage_bps": 2.5,
            },
        },
        {
            "journey_id": "j-2",
            "tenant_id": "tenant-a",
            "environment": "paper",
            "source": "canonical-lifecycle-projector",
            "user_id": "alice",
            "strategy_id": "strat-2",
            "event_id": "ev-2",
            "occurred_at": "2026-07-22T17:15:00Z",
            "stage": "trade_decision",
            "stage_status": "succeeded",
            "metrics": {
                "pnl": 750.25,
                "unrealized_pnl": 150.25,
                "realized_pnl": 600.0,
                "notional": 25000.0,
                "exposure": 8000.0,
                "drawdown": -0.02,
                "fill_rate": 0.95,
                "slippage_bps": 3.0,
            },
        },
    ]

    workshop = _MockWorkshopStore(
        sessions=[
            {"workshop_id": "ws-1", "strategy_id": "strat-1", "title": "strat-1", "user_id": "alice", "tenant_id": "tenant-a"},
            {"workshop_id": "ws-2", "strategy_id": "strat-2", "title": "strat-2", "user_id": "alice", "tenant_id": "tenant-a"},
        ]
    )
    client = TestClient(_app(store, _ProjectionReader(events), workshop_store=workshop))
    response = client.get(
        "/bff/agora/trading-room/performance-attribution/by-strategy?period=latest",
        headers=_headers(),
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert len(data["items"]) == 2
    assert data["items"][0]["dimension_key"] == "strat-1"
    assert data["items"][0]["rank"] == 1
    assert data["items"][0]["total_pnl"] == 1250.50
    assert data["items"][0]["metrics"]["runtime_count"] == 0
    assert data["items"][0]["metrics"]["data_confidence"] == "formal"
    assert data["items"][0]["links"] == {
        "strategy": "/agora/strategies/strat-1",
        "performance": "/bff/agora/trading-room/strategies/strat-1/performance",
    }
    assert data["items"][1]["dimension_key"] == "strat-2"
    assert data["items"][1]["rank"] == 2
    assert data["items"][1]["total_pnl"] == 750.25

    summary = data["summary"]
    assert summary["row_count"] == 2
    assert summary["total_pnl"] == 2000.75
    assert summary["total_notional"] == 75000.0


def test_performance_attribution_pagination(tmp_path: Path) -> None:
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))
    workshop = _MockWorkshopStore(
        sessions=[
            {"workshop_id": f"ws-{i}", "strategy_id": f"strat-{i:02d}", "title": f"Strategy {i}", "user_id": "alice", "tenant_id": "tenant-a"}
            for i in range(1, 6)
        ]
    )
    client = TestClient(_app(store, _ProjectionReader(), workshop_store=workshop))

    page1 = client.get(
        "/bff/agora/trading-room/performance-attribution/by-strategy?pageSize=2",
        headers=_headers(),
    )
    assert page1.status_code == 200, page1.text
    data1 = page1.json()["data"]
    assert len(data1["items"]) == 2
    assert data1["page_info"]["total"] == 5
    assert data1["page_info"]["next_page_token"] == "offset-2"

    page2 = client.get(
        f"/bff/agora/trading-room/performance-attribution/by-strategy?pageSize=2&pageToken={data1['page_info']['next_page_token']}",
        headers=_headers(),
    )
    assert page2.status_code == 200, page2.text
    data2 = page2.json()["data"]
    assert len(data2["items"]) == 2
    assert data2["items"][0]["dimension_key"] != data1["items"][0]["dimension_key"]
    assert data2["page_info"]["next_page_token"] == "offset-4"


def test_openapi_contains_attribution_contract(tmp_path: Path) -> None:
    app = _app(PerformanceSuggestionStore(str(tmp_path / "performance.db")), _ProjectionReader())
    schema = app.openapi()
    attr_path = "/bff/agora/trading-room/performance-attribution/by-strategy"
    assert attr_path in schema["paths"]
    assert schema["paths"][attr_path]["get"]["responses"]["200"]["content"]["application/json"]["schema"]["$ref"].endswith("/TradingRoomPerformanceAttributionEnvelope")


def test_performance_attribution_rejects_unsupported_period_and_accepts_valid(tmp_path: Path) -> None:
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))
    client = TestClient(_app(store, _ProjectionReader()))

    # Unsupported period must fail closed with 422 Unprocessable Entity
    unsupported_resp = client.get(
        "/bff/agora/trading-room/performance-attribution/by-strategy?period=unsupported",
        headers=_headers(),
    )
    assert unsupported_resp.status_code == 422, unsupported_resp.text

    invalid_resp = client.get(
        "/bff/agora/trading-room/performance-attribution/by-strategy?period=1d",
        headers=_headers(),
    )
    assert invalid_resp.status_code == 422, invalid_resp.text

    # Valid periods defined in OpenAPI v1.13 enum must all be accepted (200)
    for valid_period in ("latest", "7d", "30d", "all"):
        resp = client.get(
            f"/bff/agora/trading-room/performance-attribution/by-strategy?period={valid_period}",
            headers=_headers(),
        )
        assert resp.status_code == 200, f"period={valid_period} failed: {resp.text}"
        assert resp.json()["data"]["period"] == valid_period


def test_performance_attribution_validates_page_size_and_aliases_identically(tmp_path: Path) -> None:
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))
    workshop = _MockWorkshopStore(
        sessions=[
            {"workshop_id": f"ws-{i}", "strategy_id": f"strat-{i:02d}", "title": f"Strategy {i}", "user_id": "alice", "tenant_id": "tenant-a"}
            for i in range(1, 4)
        ]
    )
    client = TestClient(_app(store, _ProjectionReader(), workshop_store=workshop))

    # pageSize=0 and page_size=0 must both fail with 422
    assert client.get(
        "/bff/agora/trading-room/performance-attribution/by-strategy?pageSize=0",
        headers=_headers(),
    ).status_code == 422

    assert client.get(
        "/bff/agora/trading-room/performance-attribution/by-strategy?page_size=0",
        headers=_headers(),
    ).status_code == 422

    # Negative and out-of-range pageSize / page_size must fail with 422
    assert client.get(
        "/bff/agora/trading-room/performance-attribution/by-strategy?pageSize=-1",
        headers=_headers(),
    ).status_code == 422

    assert client.get(
        "/bff/agora/trading-room/performance-attribution/by-strategy?page_size=-1",
        headers=_headers(),
    ).status_code == 422

    assert client.get(
        "/bff/agora/trading-room/performance-attribution/by-strategy?pageSize=201",
        headers=_headers(),
    ).status_code == 422

    assert client.get(
        "/bff/agora/trading-room/performance-attribution/by-strategy?page_size=201",
        headers=_headers(),
    ).status_code == 422

    # Valid values accept and behave identically
    resp_camel = client.get(
        "/bff/agora/trading-room/performance-attribution/by-strategy?pageSize=2",
        headers=_headers(),
    )
    resp_snake = client.get(
        "/bff/agora/trading-room/performance-attribution/by-strategy?page_size=2",
        headers=_headers(),
    )
    assert resp_camel.status_code == 200
    assert resp_snake.status_code == 200
    assert resp_camel.json()["data"]["items"] == resp_snake.json()["data"]["items"]
    assert resp_camel.json()["page_info"]["page_size"] == 2
    assert resp_snake.json()["page_info"]["page_size"] == 2


def test_performance_attribution_3_strategies_pagination_advances_and_terminates(tmp_path: Path) -> None:
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))
    workshop = _MockWorkshopStore(
        sessions=[
            {"workshop_id": f"ws-{i}", "strategy_id": f"strat-{i:02d}", "title": f"Strategy {i}", "user_id": "alice", "tenant_id": "tenant-a"}
            for i in range(1, 4)
        ]
    )
    client = TestClient(_app(store, _ProjectionReader(), workshop_store=workshop))

    # Page 1 with pageSize=2
    p1 = client.get(
        "/bff/agora/trading-room/performance-attribution/by-strategy?pageSize=2",
        headers=_headers(),
    )
    assert p1.status_code == 200, p1.text
    d1 = p1.json()["data"]
    assert len(d1["items"]) == 2
    assert p1.json()["page_info"]["total"] == 3
    assert p1.json()["page_info"]["next_page_token"] == "offset-2"

    # Page 2 with pageToken=offset-2 (camelCase)
    p2 = client.get(
        "/bff/agora/trading-room/performance-attribution/by-strategy?pageSize=2&pageToken=offset-2",
        headers=_headers(),
    )
    assert p2.status_code == 200, p2.text
    d2 = p2.json()["data"]
    assert len(d2["items"]) == 1
    assert p2.json()["page_info"]["total"] == 3
    assert p2.json()["page_info"]["next_page_token"] is None

    # Page 2 with page_token=offset-2 (snake_case)
    p2_snake = client.get(
        "/bff/agora/trading-room/performance-attribution/by-strategy?page_size=2&page_token=offset-2",
        headers=_headers(),
    )
    assert p2_snake.status_code == 200, p2_snake.text
    d2_snake = p2_snake.json()["data"]
    assert len(d2_snake["items"]) == 1
    assert d2_snake["items"] == d2["items"]
    assert p2_snake.json()["page_info"]["next_page_token"] is None

    # Verify strategyId and strategy_id aliases both work
    strat_filter_camel = client.get(
        "/bff/agora/trading-room/performance-attribution/by-strategy?strategyId=strat-02",
        headers=_headers(),
    )
    strat_filter_snake = client.get(
        "/bff/agora/trading-room/performance-attribution/by-strategy?strategy_id=strat-02",
        headers=_headers(),
    )
    assert strat_filter_camel.status_code == 200
    assert strat_filter_snake.status_code == 200
    assert len(strat_filter_camel.json()["data"]["items"]) == 1
    assert strat_filter_camel.json()["data"]["items"][0]["dimension_key"] == "strat-02"
    assert strat_filter_camel.json()["data"]["items"] == strat_filter_snake.json()["data"]["items"]


def test_performance_attribution_single_fill_across_multiple_stages_reports_one_trade(
    tmp_path: Path,
) -> None:
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))
    # One projection with 4 timeline events spanning decision, submission, fill, reconciliation
    # and a single fill_id="fill-001"
    events = _events(user_id="alice", tenant_id="tenant-a")
    assert len(events) == 4
    for ev in events:
        ev["strategy_id"] = "strategy-alpha"

    workshop = _MockWorkshopStore(
        sessions=[
            {
                "workshop_id": "ws-alice-alpha",
                "strategy_id": "strategy-alpha",
                "title": "strategy-alpha",
                "user_id": "alice",
                "tenant_id": "tenant-a",
            }
        ]
    )
    client = TestClient(_app(store, _ProjectionReader(events), workshop_store=workshop))
    response = client.get(
        "/bff/agora/trading-room/performance-attribution/by-strategy",
        headers=_headers(user="alice"),
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert len(data["items"]) == 1
    # total_trades in row metrics and summary must be 1, not multiplied by 4 timeline events
    assert data["items"][0]["metrics"]["total_trades"] == 1
    assert data["summary"]["total_trades"] == 1


def test_performance_attribution_deduplicates_trade_identifiers_across_multiple_projections(
    tmp_path: Path,
) -> None:
    store = PerformanceSuggestionStore(str(tmp_path / "performance.db"))
    events1 = _events(user_id="alice", tenant_id="tenant-a")
    for ev in events1:
        ev["strategy_id"] = "strategy-alpha"
        ev["journey_id"] = "journey-001"
        ev["fill_id"] = "fill-001"

    events2 = _events(user_id="alice", tenant_id="tenant-a")
    for i, ev in enumerate(events2):
        ev["strategy_id"] = "strategy-alpha"
        ev["journey_id"] = "journey-002"
        ev["event_id"] = f"event-002-{i}"
        ev["fill_id"] = "fill-001"  # Same fill_id across projections

    events3 = _events(user_id="alice", tenant_id="tenant-a")
    for i, ev in enumerate(events3):
        ev["strategy_id"] = "strategy-alpha"
        ev["journey_id"] = "journey-003"
        ev["event_id"] = f"event-003-{i}"
        ev["fill_id"] = "fill-002"  # Distinct fill_id

    workshop = _MockWorkshopStore(
        sessions=[
            {
                "workshop_id": "ws-alice-alpha",
                "strategy_id": "strategy-alpha",
                "title": "strategy-alpha",
                "user_id": "alice",
                "tenant_id": "tenant-a",
            }
        ]
    )
    client = TestClient(_app(store, _ProjectionReader(events1 + events2 + events3), workshop_store=workshop))
    response = client.get(
        "/bff/agora/trading-room/performance-attribution/by-strategy",
        headers=_headers(user="alice"),
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert len(data["items"]) == 1
    # 2 distinct fills ("fill-001", "fill-002") across 3 multi-stage projections (12 events) -> total_trades == 2
    assert data["items"][0]["metrics"]["total_trades"] == 2
    assert data["summary"]["total_trades"] == 2




def test_assembled_bff_app_attribution_route_uses_configured_projection_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression for the live 500: ``main.py`` injected a retired ``EVENT_STORE``.

    The assembled app must hand the performance router the read-surface's
    configured Postgres projection reader.  Without a DSN that reader is the
    fail-closed sentinel (typed unavailable, not a 500); with the read-surface
    override it serves real owner-scoped rows.
    """
    monkeypatch.setenv("PANTHEON_BFF_TRADE_JOURNEY_READER_BACKEND", "postgres")
    monkeypatch.delenv("PANTHEON_BFF_TRADE_JOURNEY_PROJECTION_DSN", raising=False)
    monkeypatch.delenv("TELEMETRY_DB_DSN", raising=False)
    from services.control_plane.bff.ports import ReadSurfacePorts
    import unittest.mock as mock

    read_surface = ReadSurfacePorts()
    monkeypatch.setattr(read_surface, "_trade_journey_projection_reader_override", None, raising=False)
    workshop = _MockWorkshopStore(
        sessions=[
            {
                "workshop_id": "ws-alice-alpha",
                "strategy_id": "strategy-alpha",
                "title": "strategy-alpha",
                "user_id": "alice",
                "tenant_id": "tenant-a",
            }
        ]
    )

    app = FastAPI()
    app.include_router(
        create_performance_router(
            extract_identity=_identity,
            require_read_role=_require_read,
            require_write_role=_require_write,
            bff_error=_bff_error,
            utc_now=lambda: NOW,
            get_trade_journey_store=read_surface.trade_journey_projection_reader,
            workshop_store=workshop,
            suggestion_store=mock.MagicMock(),
        )
    )
    client = TestClient(app, raise_server_exceptions=False)
    headers = {"Authorization": "Bearer alice:operator:tenant-a", "X-Tenant-Id": "tenant-a"}

    unconfigured = client.get(ATTRIBUTION_URL, headers=headers)
    assert unconfigured.status_code == 200, unconfigured.text
    meta = unconfigured.json()["meta"]
    assert meta["availability"] == "unavailable"
    assert meta["surfaces"]["trade_journeys"]["reason"].startswith(
        ("projection_reader_unavailable:", "projection_reader_error:ProjectionReadUnavailable")
    )
    assert len(unconfigured.json()["data"]["items"]) == 1
    assert unconfigured.json()["data"]["items"][0]["data_confidence"] == "unavailable"

    events = _events(user_id="alice", tenant_id="tenant-a")
    monkeypatch.setattr(
        read_surface,
        "_trade_journey_projection_reader_override",
        _ProjectionReader(events),
        raising=False,
    )
    served = client.get(ATTRIBUTION_URL, headers=headers)
    assert served.status_code == 200, served.text
    body = served.json()
    assert body["meta"]["availability"] == "available"
    assert body["meta"]["scope"] == {
        "tenant_id": "tenant-a",
        "owner_user_id": "alice",
        "environment": "paper",
    }
    assert [row["dimension_key"] for row in body["data"]["items"]] == ["strategy-alpha"]
    assert body["data"]["items"][0]["metrics"]["total_trades"] == 1

    other_user = client.get(
        ATTRIBUTION_URL,
        headers={"Authorization": "Bearer bob:operator:tenant-a", "X-Tenant-Id": "tenant-a"},
    )
    assert other_user.status_code == 200, other_user.text
    assert other_user.json()["data"]["items"] == []
    assert other_user.json()["meta"]["availability"] == "available"
    assert other_user.json()["meta"]["surfaces"]["strategy_directory"]["reason"] == "no_workshop_strategies"


def test_pm12_attribution_values_stock_future_with_multiplier_and_groups_by_instrument() -> None:
    """INSTRUMENT-AWARE-TELEMETRY-BFF-DRIFT-20261107 (AC 4): real position shape."""
    from services.control_plane.bff.agora.performance import service as perf
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore

    future_id = "ssf:QFF:202611"
    scope = {
        "tenant_id": "tenant-dev",
        "environment": "paper",
        "deployment_stage": "paper",
        "runtime_id": "rt-instr-perf",
        "binding_id": "rb-instr-perf",
        "capital_pool_id": "pool-instr",
    }
    store = RuntimeSummaryProjectionStore(path=None)
    cash_meta = {"symbol": "2330.TWSE", "currency": "TWD", "broker": "shioaji_paper"}
    future_meta = {
        **cash_meta,
        "instrument_id": future_id,
        "kind": "stock_future",
        "multiplier": 100.0,
        "contract_month": "202611",
        "initial_margin_reserved": 92000.0,
        "fee": 0.0,
        "tax": 0.0,
    }
    for lfc, qty, price, meta in (
        (1, -5.0, 2299.0, cash_meta),
        (2, 2.0, 2300.0, future_meta),
    ):
        store.project_event(
            {
                **scope,
                "event_id": f"evt-perf-fill-{lfc}",
                "event_type": "paper_fill_simulated",
                "created_at": f"2026-11-05T01:00:0{lfc}Z",
                "metrics": {"fill_quantity": qty, "fill_price": price},
                "metadata": {**meta, "ledger_fill_count": lfc},
            }
        )

    store.project_event(
        {
            **scope,
            "event_id": "evt-perf-book",
            "event_type": "runtime_state_snapshot",
            "created_at": "2026-11-05T01:59:00Z",
            "metrics": {"state_snapshot": 1},
            "metadata": {
                "account_facts": {
                    "initial_cash": 1_000_000.0,
                    "cash": 1_011_495.0,
                    "fill_count": 2,
                    "ledger_revision": 2,
                    "realized_pnl": 0.0,
                    "total_costs": 0.0,
                    "binding_lineage": ["rb-instr-perf"],
                    "turnover_by_session": {"2026-11-05": 471_495.0},
                    "unavailable_reason": None,
                    "positions": [
                        {
                            "instrument_id": None,
                            "symbol": "2330.TWSE",
                            "normalised_underlying": "2330",
                            "kind": "cash_share",
                            "contract": None,
                            "contract_month": None,
                            "multiplier": 1.0,
                            "quantity": -5.0,
                            "average_entry_price": 2299.0,
                            "costs": 0.0,
                            "realized_pnl": 0.0,
                            "status": "open",
                            "opened_session": "2026-11-05",
                            "last_fill_session": "2026-11-05",
                        },
                        {
                            "instrument_id": future_id,
                            "symbol": "2330.TWSE",
                            "normalised_underlying": "2330",
                            "kind": "stock_future",
                            "contract": "QFF",
                            "contract_month": "202611",
                            "multiplier": 100.0,
                            "quantity": 2.0,
                            "average_entry_price": 2300.0,
                            "costs": 0.0,
                            "realized_pnl": 0.0,
                            "status": "open",
                            "opened_session": "2026-11-05",
                            "last_fill_session": "2026-11-05",
                        },
                    ],
                },
            },
        }
    )

    def _ref(symbol: str, price: float) -> dict:
        return {
            "symbol": symbol,
            "price": price,
            "quote_currency": "TWD",
            "as_of": "2026-11-04T00:00:00Z",
            "source_ref": "source-ingest://snapshots/mss-perf-001",
            "observed_at": "2026-11-04T06:00:00Z",
            "lineage": {
                "source_ids": ["tw-official:tw_price_daily:TWSE:2330:test"],
                "connector_ids": ["tw-twse-tpex-official-market"],
            },
        }

    summary = store.project_event(
        {
            **scope,
            "event_id": "evt-perf-pnl",
            "event_type": "pnl_snapshot",
            "created_at": "2026-11-05T02:00:00Z",
            "pnl_as_of": "2026-11-04T00:00:00Z",
            "metrics": {"pnl": 0.0, "fill_count": 2},
            "metadata": {"mark_refs": [_ref("2330.TWSE", 2240.0), _ref(future_id, 2250.0)]},
        }
    )
    runtime = {
        "runtime_id": "rt-instr-perf",
        "persona_id": "p-instr",
        "status": "active",
        "strategy_id": "strategy-instr",
        "capital_pool_id": "pool-instr",
    }
    persona = {"persona_id": "p-instr"}
    sources = {
        "tenant_id": None,
        "runtime_bindings": [runtime],
        "plans_by_id": {},
        "bindings_by_id": {},
        "pools_by_id": {},
        "personas_by_id": {"p-instr": persona},
        "telemetry_by_runtime_id": {"rt-instr-perf": summary},
    }
    facts = perf.pm12_performance_attribution_facts(sources)
    by_instrument = {fact["instrument_id"] or fact["symbol"]: fact for fact in facts}
    assert set(by_instrument) == {"2330.TWSE", future_id}

    cash = by_instrument["2330.TWSE"]
    assert cash["multiplier"] == 1.0
    assert cash["market_value"] == -11200.0
    assert cash["unrealized_pnl"] == 295.0

    future = by_instrument[future_id]
    assert future["instrument_kind"] == "stock_future"
    assert future["contract_month"] == "202611"
    assert future["multiplier"] == 100.0
    assert future["margin_reserved"] == 92000.0
    # 2 contracts * 100 * 2250 ; 2 * 100 * (2250 - 2300)
    assert future["market_value"] == 450000.0
    assert future["unrealized_pnl"] == -10000.0
    assert future["notional"] == 450000.0

    breakdown = {row["instrument_key"]: row for row in perf.pm12_attribution_instrument_breakdown(facts)}
    assert set(breakdown) == {"2330.TWSE", future_id}
    assert breakdown[future_id]["market_value"] == 450000.0
    assert breakdown[future_id]["multiplier"] == 100.0
    assert breakdown[future_id]["margin_reserved"] == 92000.0
    assert breakdown["2330.TWSE"]["market_value"] == -11200.0

    payload = perf.pm12_performance_attribution_response(
        period="latest",
        sources_fn=lambda _tenant: sources,
        utc_now=lambda: "2026-11-05T05:00:00Z",
        dimensions=["runtime"],
        page_size=50,
        page_token=None,
    )
    assert {row["instrument_key"] for row in payload["data"]["summary"]["instrument_breakdown"]} == {
        "2330.TWSE",
        future_id,
    }


def _cf_row(decision_id, instrument_id, *, chosen, pnl_cf, margin=0.0, direction="LONG",
            u_entry=100.0, u_mark=105.0):
    return {
        "decision_id": decision_id, "instrument_id": instrument_id, "chosen": chosen,
        "pnl_cf": pnl_cf, "margin_use": margin, "view_direction": direction,
        "underlying_entry": u_entry, "underlying_mark": u_mark,
    }


def test_correct_call_with_worse_instrument_is_a_hit_with_positive_regret():
    from services.control_plane.bff.agora.performance.attribution import grade_instrument_decisions

    rows = [
        # Underlying rose 100 -> 105: LONG was right. Chosen 1 cash share earned 5,
        # the future the policy could have sized earned 5,000.
        _cf_row("d1", "eq:0050", chosen=True, pnl_cf=5.0, margin=0.0),
        _cf_row("d1", "ssf:SRF:202611", chosen=False, pnl_cf=5000.0, margin=8700.0),
    ]
    graded = grade_instrument_decisions(rows)
    assert graded["direction_hit_rate"] == 1.0
    assert graded["instrument_regret"] == 4995.0
    assert graded["margin_use"] == 0.0
    [decision] = graded["decisions"]
    assert decision["direction_hit"] is True
    assert decision["best_instrument_id"] == "ssf:SRF:202611"


def test_wrong_call_best_instrument_has_zero_regret_and_no_trade_is_graded():
    from services.control_plane.bff.agora.performance.attribution import grade_instrument_decisions

    rows = [
        # SHORT into a rising underlying: a miss, yet the chosen leg lost least.
        _cf_row("d1", "ssf:SRF:202611", chosen=True, pnl_cf=-100.0, margin=8700.0, direction="SHORT"),
        _cf_row("d1", "eq:0050", chosen=False, pnl_cf=-100.0, direction="SHORT"),
        # No trade: chosen pnl is 0; the candidate would have earned 300.
        _cf_row("d2", "eq:0050", chosen=False, pnl_cf=300.0),
        # No underlying prices: not graded, never a fabricated miss.
        _cf_row("d3", "eq:0050", chosen=True, pnl_cf=1.0, u_entry=None, u_mark=None),
    ]
    graded = grade_instrument_decisions(rows)
    by_id = {d["decision_id"]: d for d in graded["decisions"]}
    assert by_id["d1"]["direction_hit"] is False and by_id["d1"]["instrument_regret"] == 0.0
    assert by_id["d2"]["direction_hit"] is True and by_id["d2"]["instrument_regret"] == 300.0
    assert by_id["d2"]["chosen_instrument_id"] is None and by_id["d2"]["margin_use"] == 0.0
    assert by_id["d3"]["direction_hit"] is None
    assert graded["direction_graded_count"] == 2 and graded["direction_hit_rate"] == 0.5
    assert graded["margin_use"] == 8700.0


def test_no_rows_means_no_rates():
    from services.control_plane.bff.agora.performance.attribution import grade_instrument_decisions

    graded = grade_instrument_decisions([])
    assert graded["direction_hit_rate"] is None and graded["instrument_regret"] is None
    assert graded["margin_use"] is None


def test_attribution_response_carries_learning_fields_separately():
    from services.control_plane.bff.agora.performance import service as perf

    sources = {
        "runtime_bindings": [], "plans_by_id": {}, "bindings_by_id": {}, "pools_by_id": {},
        "personas_by_id": {},
        "telemetry_by_runtime_id": {"rt-1": {"instrument_counterfactuals": [
            _cf_row("d1", "eq:0050", chosen=True, pnl_cf=5.0),
            _cf_row("d1", "ssf:SRF:202611", chosen=False, pnl_cf=5000.0, margin=8700.0),
        ]}},
    }
    payload = perf.pm12_performance_attribution_response(
        period="latest", sources_fn=lambda _tenant: sources,
        utc_now=lambda: "2026-11-09T05:00:00Z", dimensions=["runtime"], page_size=50, page_token=None,
    )
    summary = payload["data"]["summary"]
    assert summary["direction_hit_rate"] == 1.0
    assert summary["instrument_regret"] == 4995.0
    assert summary["margin_use"] == 0.0
    assert summary["instrument_learning"]["decisions"][0]["decision_id"] == "rt-1:d1"


# ---------------------------------------------------------------------------
# AGORA-PNL-LEDGER-FACTS-READERS-20261221: ledger_book.account_facts parity
# ---------------------------------------------------------------------------

def _build_real_ledger_summary(
    *,
    runtime_id: str = "rt-parity-1",
    binding_id: str = "rb-parity-1",
    tenant_id: str = "tenant-parity",
    capital_pool_id: str = "pool-parity",
    persona_id: str = "persona-parity",
    revision: int = 5,
    gross_realized: float = 0.0,
    total_costs: float = 0.0,
    rows: tuple = (),
    binding_lineage: tuple | None = None,
    initial_cash: float = 100_000.0,
    cash: float | None = None,
    fill_count: int = 1,
    total_pnl: float | None = None,
    currency: str | None = "TWD",
    refusal: dict | None = None,
    event_time: str = "2026-12-12T02:00:00Z",
    mark_price: float | None = None,
    with_observation: bool = True,
) -> dict:
    import copy
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_ledger_book import heartbeat

    net_realized = round(gross_realized - total_costs, 6)
    resolved_cash = initial_cash + net_realized if cash is None else cash
    resolved_total_pnl = net_realized if total_pnl is None else total_pnl
    lineage = list(binding_lineage) if binding_lineage is not None else [binding_id]
    book_facts = {
        "initial_cash": initial_cash,
        "cash": resolved_cash,
        "fill_count": fill_count,
        "ledger_revision": revision,
        "realized_pnl": gross_realized,
        "total_costs": total_costs,
        "positions": [dict(r) for r in rows] if rows is not None else None,
        "binding_lineage": lineage,
        "turnover_by_session": {"2026-12-12": 21_400.0},
        "unavailable_reason": None,
    }
    store = RuntimeSummaryProjectionStore(None)
    ev = heartbeat(book_facts, n=1, at=event_time, binding=binding_id)
    ev.update(
        tenant_id=tenant_id,
        runtime_id=runtime_id,
        capital_pool_id=capital_pool_id,
        persona_id=persona_id,
    )
    store.project_event(ev)
    if mark_price is not None and rows:
        store.project_event(
            {
                "event_id": "pnl-mark-1",
                "event_type": "pnl_snapshot",
                "created_at": event_time,
                "pnl_as_of": "2026-12-11T00:00:00Z",
                "tenant_id": tenant_id,
                "runtime_id": runtime_id,
                "capital_pool_id": capital_pool_id,
                "binding_id": binding_id,
                "deployment_stage": "paper",
                "environment": "paper",
                "metrics": {"pnl": resolved_total_pnl, "fill_count": fill_count},
                "metadata": {
                    "mark_refs": [
                        {
                            "symbol": rows[0]["symbol"],
                            "price": mark_price,
                            "quote_currency": currency or "TWD",
                            "as_of": "2026-12-11T00:00:00Z",
                            "source_ref": "bars:parity",
                            "observed_at": "2026-12-11T06:00:00Z",
                            "lineage": {
                                "source_ids": ["tw-official:tw_price_daily:TWSE:2330:test"],
                                "connector_ids": ["tw-twse-tpex-official-market"],
                            },
                        }
                    ]
                },
            }
        )
    if refusal is not None:
        ref_ev = heartbeat(refusal["facts"], n=2, at=refusal["at"], binding=binding_id)
        ref_ev.update(
            tenant_id=tenant_id,
            runtime_id=runtime_id,
            capital_pool_id=capital_pool_id,
            persona_id=persona_id,
        )
        store.project_event(ref_ev)
    raw = copy.deepcopy(next(iter(store._summaries.values())))
    raw["persona_id"] = persona_id
    raw["runtime_binding_id"] = binding_id
    if currency is not None and raw.get("ledger_book", {}).get("account_facts"):
        raw.setdefault("_currency_by_symbol", {})
        for r in rows or ():
            raw["_currency_by_symbol"][r.get("symbol", "2330.TW")] = currency
    if with_observation:
        obs = {
            "runtime_id": runtime_id,
            "binding_id": binding_id,
            "status": "known",
            "valuation_method": "fill_cash_ledger_mark_to_market",
            "as_of": event_time,
            "initial_cash": initial_cash,
            "equity": initial_cash + resolved_total_pnl,
            "pnl": resolved_total_pnl,
            "cash": resolved_cash,
            "fill_count": fill_count,
            "period_start_at": "2026-10-01T00:00:00Z",
        }
        if currency is not None:
            obs["currency"] = currency
        raw["quarter_equity_observations"] = [obs]
    if currency is None:
        raw.pop("_currency_by_symbol", None)
        raw.pop("currency", None)
        raw.pop("pnl_currency", None)
        for pos in raw.get("positions") or ():
            pos.pop("currency", None)
    return raw


def test_ledger_facts_parity_across_management_and_all_three_agora_readers() -> None:
    import math
    from services.control_plane.bff.agora.interaction.provider import hydrate_persona_operating_context
    from services.control_plane.bff.agora.performance import service as perf
    from services.control_plane.bff.agora.trading_room.paper_book_readback import (
        BindingTelemetryReadClient,
        BrokerPaperBookOrderClient,
        build_trader_paper_book_readback,
    )
    from services.control_plane.bff.management_read_models.trading_performance import (
        compute_trading_portfolio_totals,
        extract_binding_ledger_performance,
    )
    from services.control_plane.bff.strategies.paper_results import ledger_facts as mgmt_ledger_facts
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_ledger_book import REFUSED, ROW_2330, heartbeat

    snap = "2026-12-12T03:00:00Z"
    tenant_id = "tenant-parity"
    persona_id = "persona-parity"
    pool_id = "pool-parity"
    runtime_id = "rt-parity-1"
    binding_id = "rb-parity-1"

    def _run_all(raw: dict, *, exp_binding: str = binding_id):
        binding = {
            "runtime_id": runtime_id,
            "runtime_binding_id": exp_binding,
            "persona_id": persona_id,
            "capital_pool_id": pool_id,
            "deployment_stage": "paper",
            "status": "active",
            "tenant_id": tenant_id,
        }
        mgmt = extract_binding_ledger_performance(binding, raw, snapshot_at=snap)
        mgmt_totals = compute_trading_portfolio_totals([mgmt])
        mgmt_facts = mgmt_ledger_facts(raw)

        # 1. performance/service.py
        sources = {
            "tenant_id": tenant_id,
            "runtime_bindings": [binding],
            "plans_by_id": {},
            "bindings_by_id": {},
            "pools_by_id": {pool_id: {"name": "Parity Pool"}},
            "personas_by_id": {persona_id: {"persona_id": persona_id, "tenant_id": tenant_id}},
            "telemetry_by_runtime_id": {runtime_id: raw},
        }
        perf_facts = perf.pm12_performance_attribution_facts(sources)
        perf_metrics = perf.pm12_attribution_metrics(perf_facts)
        perf_resp = perf.pm12_performance_attribution_response(
            period="latest",
            tenant_id=tenant_id,
            sources_fn=lambda _t: sources,
            utc_now=lambda: snap,
            dimensions=["runtime"],
            page_size=10,
            page_token=None,
        )

        # 2. interaction/provider.py
        class _ReadStore:
            def list_runtime_bindings(self):
                return [binding]

            def get_telemetry_summary(self, rid):
                return raw if rid == runtime_id else None

            def read_persona_operating_episodes(self, *_args, **_kw):
                return {"status": "empty", "episodes": [], "episode_count": 0, "open_episode_count": 0}

        grounding = hydrate_persona_operating_context(
            persona={"persona_id": persona_id, "tenant_id": tenant_id, "lifecycle_state": "paper_running"},
            read_store=_ReadStore(),
            tenant_id=tenant_id,
            captured_at=snap,
            evidence_cutoff=snap,
            authorization=None,
        )
        telem_info = grounding["telemetry_and_positions"]

        # 3. trading_room/paper_book_readback.py
        class _EmptyStore:
            def list_intents_for_trader(self, **_kw):
                return []

            def list_handoffs_for_trader(self, **_kw):
                return []

            def list_intents(self, **_kw):
                return []

            def list_handoffs(self, **_kw):
                return []

        class _NoLockOwner:
            def list_decision_locks(self, **_kw):
                return []

        class _PaperBookBroker(BrokerPaperBookOrderClient):
            def list_paper_orders(self, *, capital_pool_id, limit=200):
                return {"status": "ok", "orders": [], "source": "stub", "unavailable_reason": None}

        book_record = {
            "tenant_id": tenant_id,
            "agora_user_id": "trader-parity",
            "servant_persona_id": persona_id,
            "capital_pool_id": pool_id,
            "persona_capital_binding_id": "pcb-parity",
            "runtime_binding_id": exp_binding,
            "runtime_id": runtime_id,
            "starting_capital": {"amount": 100_000.0, "currency": "TWD"},
            "runtime_binding": binding,
        }
        readback = build_trader_paper_book_readback(
            store=_EmptyStore(),
            decision_lock_owner=_NoLockOwner(),
            tenant_id=tenant_id,
            user_id="trader-parity",
            broker_order_client=_PaperBookBroker(),
            binding_telemetry_client=BindingTelemetryReadClient(get_read_store=lambda: _ReadStore()),
            paper_book_reader=lambda *_a, **_kw: book_record,
            utc_now=lambda: snap,
        )
        bt = readback["binding_telemetry"]
        return mgmt, mgmt_totals, mgmt_facts, perf_metrics, perf_resp, telem_info, bt

    # Scenario 1: flat account with closed-segment realized profit & costs
    flat = _build_real_ledger_summary(
        gross_realized=2000.0, total_costs=94.722875, rows=(), total_pnl=1905.277125, fill_count=4
    )
    flat["realized_pnl"] = 999999.0  # legacy decoy must never be read
    flat["unrealized_pnl"] = 888888.0
    mgmt, _tot, mgmt_facts, pm, pr, ti, bt = _run_all(flat)
    assert mgmt_facts is not None
    assert mgmt["realized_pnl"] == pytest.approx(1905.277125, abs=1e-6)
    assert pm["realized_pnl"] == mgmt["realized_pnl"]
    assert pr["data"]["summary"]["realized_pnl"] == mgmt["realized_pnl"]
    assert ti["realized_pnl"] == mgmt["realized_pnl"]
    assert bt["realized_pnl"] == mgmt["realized_pnl"]
    assert mgmt["unrealized_pnl"] == 0.0
    assert pm["unrealized_pnl"] == 0.0
    assert ti["unrealized_pnl"] == 0.0
    assert bt["unrealized_pnl"] == 0.0
    assert ti["ledger_revision"] == bt["ledger_revision"] == 5
    assert ti["currency"] == bt["currency"] == "TWD"

    # Scenario 2: open position with mark + fees (2330.TW x10, costs=30.495, unrealized=100.0)
    open_pos = _build_real_ledger_summary(
        gross_realized=0.0,
        total_costs=30.495,
        rows=(ROW_2330,),
        total_pnl=69.505,
        fill_count=1,
        mark_price=2150.0,
        cash=78_569.505,
    )
    open_pos["realized_pnl"] = 999999.0
    open_pos["unrealized_pnl"] = 888888.0
    mgmt, _tot, _mf, pm, pr, ti, bt = _run_all(open_pos)
    assert mgmt["realized_pnl"] == pytest.approx(-30.495, abs=1e-6)
    assert mgmt["unrealized_pnl"] == pytest.approx(100.0, abs=1e-6)
    assert pm["realized_pnl"] == mgmt["realized_pnl"]
    assert pm["unrealized_pnl"] == mgmt["unrealized_pnl"]
    assert pr["data"]["summary"]["realized_pnl"] == mgmt["realized_pnl"]
    assert ti["realized_pnl"] == mgmt["realized_pnl"]
    assert ti["unrealized_pnl"] == mgmt["unrealized_pnl"]
    assert bt["realized_pnl"] == mgmt["realized_pnl"]
    assert bt["unrealized_pnl"] == mgmt["unrealized_pnl"]
    assert ti["positions"][0]["realized_pnl"] == pytest.approx(-30.495, abs=1e-6)
    assert ti["positions"][0]["unrealized_pnl"] == pytest.approx(100.0, abs=1e-6)

    # Scenario 3: tiny negative net normalized to +0.0
    tiny_neg = _build_real_ledger_summary(gross_realized=0.0, total_costs=1e-9, rows=(), total_pnl=0.0)
    mgmt, _tot, _mf, pm, _pr, ti, bt = _run_all(tiny_neg)
    for val in (mgmt["realized_pnl"], pm["realized_pnl"], ti["realized_pnl"], bt["realized_pnl"]):
        assert val == 0.0 and math.copysign(1, val) == 1

    # Scenario 4: refused (newer refusal supersedes stored book)
    refused = _build_real_ledger_summary(
        gross_realized=500.0,
        total_costs=10.0,
        rows=(),
        total_pnl=490.0,
        refusal={"facts": REFUSED, "at": "2026-12-12T02:05:00Z"},
    )
    refused["realized_pnl"] = 500.0  # legacy decoy
    refused["unrealized_pnl"] = 25.0
    mgmt, _tot, mgmt_facts, pm, pr, ti, bt = _run_all(refused)
    assert mgmt_facts is None
    assert mgmt["realized_pnl"] is None
    assert pm["realized_pnl"] is None and pm["unrealized_pnl"] is None
    assert pm["ledger_pnl_status"] == "unavailable"
    assert pr["data"]["summary"]["ledger_pnl_status"] == "unavailable"
    assert ti["realized_pnl"] is None and ti["unrealized_pnl"] is None
    assert ti["ledger_pnl_status"] == "unavailable"
    assert ti["ledger_pnl_unavailable_reason"] == "paper_ledger_persist_error"
    assert bt["realized_pnl"] is None and bt["unrealized_pnl"] is None
    assert bt["ledger_pnl_status"] == "unavailable"
    assert bt["ledger_pnl_unavailable_reason"] == "paper_ledger_persist_error"

    # Scenario 5: stale event (lower revision ignored after higher revision)
    store = RuntimeSummaryProjectionStore(None)
    ev_hi = heartbeat(
        {
            "initial_cash": 100_000.0, "cash": 101_000.0, "fill_count": 2,
            "ledger_revision": 10, "realized_pnl": 1020.0, "total_costs": 20.0,
            "positions": [], "binding_lineage": [binding_id],
            "turnover_by_session": {"2026-12-12": 1000.0}, "unavailable_reason": None,
        },
        n=1, at="2026-12-12T02:00:00Z", binding=binding_id,
    )
    ev_hi.update(tenant_id=tenant_id, runtime_id=runtime_id, capital_pool_id=pool_id, persona_id=persona_id)
    ev_stale = heartbeat(
        {
            "initial_cash": 100_000.0, "cash": 99_000.0, "fill_count": 1,
            "ledger_revision": 9, "realized_pnl": -1000.0, "total_costs": 10.0,
            "positions": [], "binding_lineage": [binding_id],
            "turnover_by_session": {"2026-12-12": 500.0}, "unavailable_reason": None,
        },
        n=2, at="2026-12-12T02:05:00Z", binding=binding_id,
    )
    ev_stale.update(tenant_id=tenant_id, runtime_id=runtime_id, capital_pool_id=pool_id, persona_id=persona_id)
    store.project_event(ev_hi)
    store.project_event(ev_stale)
    stale_raw = next(iter(store._summaries.values()))
    stale_raw["persona_id"] = persona_id
    stale_raw["runtime_binding_id"] = binding_id
    stale_raw["quarter_equity_observations"] = [{
        "runtime_id": runtime_id, "binding_id": binding_id, "status": "known",
        "valuation_method": "fill_cash_ledger_mark_to_market", "as_of": "2026-12-12T02:00:00Z",
        "initial_cash": 100_000.0, "equity": 101_000.0, "pnl": 1_000.0, "cash": 101_000.0,
        "fill_count": 2, "period_start_at": "2026-10-01T00:00:00Z", "currency": "TWD",
    }]
    mgmt, _tot, _mf, pm, _pr, ti, bt = _run_all(stale_raw)
    assert mgmt["realized_pnl"] == 1000.0
    assert pm["realized_pnl"] == 1000.0
    assert ti["realized_pnl"] == 1000.0 and ti["ledger_revision"] == 10
    assert bt["realized_pnl"] == 1000.0 and bt["ledger_revision"] == 10

    # Scenario 6: binding replacement (forward lineage carries net; superseded old binding unavailable)
    fwd = _build_real_ledger_summary(
        binding_id="rb-parity-2",
        binding_lineage=(binding_id, "rb-parity-2"),
        revision=12,
        gross_realized=3000.0,
        total_costs=50.0,
        rows=(),
        total_pnl=2950.0,
        fill_count=3,
    )
    mgmt, _tot, _mf, pm, _pr, ti, bt = _run_all(fwd, exp_binding="rb-parity-2")
    assert mgmt["realized_pnl"] == 2950.0
    assert pm["realized_pnl"] == 2950.0
    assert ti["realized_pnl"] == 2950.0 and ti["ledger_revision"] == 12
    assert bt["realized_pnl"] == 2950.0 and bt["ledger_revision"] == 12

    # Same summary queried under old binding -> binding_mismatch -> unavailable
    mgmt, _tot, _mf, pm, _pr, ti, bt = _run_all(fwd, exp_binding=binding_id)
    assert mgmt["realized_pnl"] is None
    assert pm["realized_pnl"] is None and pm["ledger_pnl_unavailable_reason"] == "binding_mismatch"
    assert ti["realized_pnl"] is None and ti["reason"] == "binding_mismatch"
    assert bt["realized_pnl"] is None and bt["available"] is False


def test_read_agora_ledger_pnl_facts_rejects_bad_scope_revision_currency_and_refusal() -> None:
    from services.control_plane.bff.agora.performance.service import (
        pm12_attribution_metrics,
        read_agora_ledger_pnl_facts,
    )
    from services.telemetry.test_runtime_summary_ledger_book import REFUSED

    # Refusal stored before any book (event_time is None)
    pre_book_refusal = {
        "tenant_id": "t1",
        "runtime_id": "rt1",
        "runtime_binding_id": "rb1",
        "capital_pool_id": "p1",
        "positions_source": "ledger_book_unavailable",
        "ledger_book": {
            "revision": None,
            "event_time": None,
            "binding_id": "rb1",
            "paper_account": {"tenant_id": "t1", "runtime_id": "rt1", "capital_pool_id": "p1"},
            "account_facts": {},
            "refusal": {"code": REFUSED["unavailable_reason"], "at": "2026-12-12T02:00:00Z"},
        },
        "realized_pnl": 123.0,
        "unrealized_pnl": 45.0,
    }
    res = read_agora_ledger_pnl_facts(pre_book_refusal, expected_tenant_id="t1", expected_runtime_id="rt1", expected_binding_id="rb1")
    assert res["available"] is False and res["ledger_book_refused"] is True
    assert res["reason"] == "paper_ledger_persist_error"
    assert res["realized_pnl"] is None and res["unrealized_pnl"] is None

    base = _build_real_ledger_summary(gross_realized=100.0, total_costs=5.0, rows=(), total_pnl=95.0)
    # Revision mismatch between book.revision and account_facts.ledger_revision
    rev_mismatch = {**base, "ledger_book": {**base["ledger_book"], "revision": 99}}
    r = read_agora_ledger_pnl_facts(rev_mismatch, expected_tenant_id="tenant-parity", expected_runtime_id="rt-parity-1", expected_binding_id="rb-parity-1")
    assert r["available"] is False and r["reason"] == "ledger_book_revision_mismatch"

    # Missing currency
    no_curr = _build_real_ledger_summary(gross_realized=100.0, total_costs=5.0, rows=(), total_pnl=95.0, currency=None)
    r = read_agora_ledger_pnl_facts(no_curr, expected_tenant_id="tenant-parity", expected_runtime_id="rt-parity-1", expected_binding_id="rb-parity-1")
    assert r["available"] is False and r["currency"] is None and r["realized_pnl"] is None

    # Expected currency mismatch
    r = read_agora_ledger_pnl_facts(base, expected_currency="USD")
    assert r["available"] is False and r["reason"] == "currency_mismatch"

    # Account pool mismatch
    r = read_agora_ledger_pnl_facts(base, expected_capital_pool_id="other-pool")
    assert r["available"] is False and r["scope_mismatch"] is True and r["reason"] == "account_pool_mismatch"

    # Account tenant mismatch
    r = read_agora_ledger_pnl_facts(base, expected_tenant_id="other-tenant")
    assert r["available"] is False and r["scope_mismatch"] is True and r["reason"] == "account_tenant_mismatch"

    # Mixed currency across attribution facts returns None instead of adding TWD + USD
    metrics = pm12_attribution_metrics([
        {"runtime_id": "rt-1", "telemetry_available": True, "currency": "TWD", "realized_pnl": 100.0, "unrealized_pnl": 10.0, "total_pnl": 110.0},
        {"runtime_id": "rt-2", "telemetry_available": True, "currency": "USD", "realized_pnl": 5.0, "unrealized_pnl": 1.0, "total_pnl": 6.0},
    ])
    assert metrics["realized_pnl"] is None
    assert metrics["unrealized_pnl"] is None
    assert metrics["total_pnl"] is None
    assert metrics["ledger_pnl_status"] == "unavailable"
    assert metrics["ledger_pnl_unavailable_reason"] == "mixed_currency_without_fx"


def test_pm12_response_avoids_equal_split_and_preserves_missing_valuation_and_currency_refusals() -> None:
    """PR #9103 review regressions: Findings 1 & 2 at the response layer."""
    from services.control_plane.bff.agora.interaction.provider import hydrate_persona_operating_context
    from services.control_plane.bff.agora.performance import service as perf
    from services.control_plane.bff.agora.trading_room.paper_book_readback import (
        BindingTelemetryReadClient,
        BrokerPaperBookOrderClient,
        build_trader_paper_book_readback,
    )
    from services.control_plane.bff.management_read_models.trading_performance import (
        extract_binding_ledger_performance,
    )
    from services.telemetry.test_runtime_summary_ledger_book import REFUSED

    snap = "2026-12-12T03:00:00Z"
    tenant_id = "tenant-parity"
    pool_id = "pool-parity"
    persona_id = "persona-parity"

    def _binding(runtime_id: str, binding_id: str) -> dict:
        return {
            "runtime_id": runtime_id,
            "runtime_binding_id": binding_id,
            "persona_id": persona_id,
            "capital_pool_id": pool_id,
            "deployment_stage": "paper",
            "status": "active",
            "tenant_id": tenant_id,
        }

    def _pm12_resp(bindings: list[dict], telemetry_by_rid: dict[str, dict]) -> dict:
        sources = {
            "tenant_id": tenant_id,
            "runtime_bindings": bindings,
            "plans_by_id": {},
            "bindings_by_id": {},
            "pools_by_id": {pool_id: {"name": "Parity Pool"}},
            "personas_by_id": {persona_id: {"persona_id": persona_id, "tenant_id": tenant_id}},
            "telemetry_by_runtime_id": telemetry_by_rid,
        }
        return perf.pm12_performance_attribution_response(
            period="latest",
            tenant_id=tenant_id,
            sources_fn=lambda _t: sources,
            utc_now=lambda: snap,
            dimensions=["runtime"],
            page_size=10,
            page_token=None,
        )

    # Finding 1a: 2330.TW marked unrealized=100, 2317.TW unmarked; total_pnl=110, costs=40, gross=0.
    row_2330 = {
        "instrument_id": "eq:2330", "symbol": "2330.TW", "normalised_underlying": "2330",
        "kind": "cash_share", "contract": None, "contract_month": None, "multiplier": 1.0,
        "quantity": 10.0, "average_entry_price": 100.0, "costs": 30.495, "realized_pnl": 0.0,
        "status": "open", "opened_session": "2026-12-03", "last_fill_session": "2026-12-03",
    }
    row_2317 = {
        "instrument_id": "eq:2317", "symbol": "2317.TW", "normalised_underlying": "2317",
        "kind": "cash_share", "contract": None, "contract_month": None, "multiplier": 1.0,
        "quantity": 5.0, "average_entry_price": 200.0, "costs": 9.505, "realized_pnl": 0.0,
        "status": "open", "opened_session": "2026-12-03", "last_fill_session": "2026-12-03",
    }
    two_pos_raw = _build_real_ledger_summary(
        gross_realized=0.0,
        total_costs=40.0,
        rows=(row_2330, row_2317),
        total_pnl=110.0,
        fill_count=2,
        mark_price=110.0,
        cash=99_960.0,
    )
    two_pos_raw["positions"] = [
        {
            "symbol": "2330.TW", "instrument_id": "eq:2330", "kind": "cash_share",
            "quantity": 10.0, "avg_entry_price": 100.0, "mark_price": 110.0,
            "unrealized_pnl": 100.0, "currency": "TWD",
        },
        {
            "symbol": "2317.TW", "instrument_id": "eq:2317", "kind": "cash_share",
            "quantity": 5.0, "avg_entry_price": 200.0, "mark_price": None,
            "unrealized_pnl": None, "mark_unavailable_reason": "missing_mark", "currency": "TWD",
        },
    ]
    b1 = _binding("rt-parity-1", "rb-parity-1")
    mgmt = extract_binding_ledger_performance(b1, two_pos_raw, snapshot_at=snap)
    helper = perf.read_agora_ledger_pnl_facts(
        two_pos_raw, expected_tenant_id=tenant_id, expected_runtime_id="rt-parity-1",
        expected_binding_id="rb-parity-1", expected_capital_pool_id=pool_id,
        expected_persona_id=persona_id, snapshot_at=snap,
    )
    resp = _pm12_resp([b1], {"rt-parity-1": two_pos_raw})
    summary = resp["data"]["summary"]
    rt_item = resp["data"]["items"][0]["metrics"]
    assert mgmt["realized_pnl"] == helper["realized_pnl"] == summary["realized_pnl"] == rt_item["realized_pnl"] == pytest.approx(-40.0, abs=1e-6)
    assert mgmt["unrealized_pnl"] == helper["unrealized_pnl"] == summary["unrealized_pnl"] == rt_item["unrealized_pnl"] == pytest.approx(150.0, abs=1e-6)
    assert summary["total_pnl"] == rt_item["total_pnl"] == pytest.approx(110.0, abs=1e-6)
    assert summary["ledger_pnl_status"] == "available"

    by_inst = {r["instrument_key"]: r for r in summary["instrument_breakdown"]}
    assert by_inst["eq:2330"]["realized_pnl"] == pytest.approx(-30.495, abs=1e-6)
    assert by_inst["eq:2330"]["unrealized_pnl"] == pytest.approx(100.0, abs=1e-6)
    assert by_inst["eq:2330"]["total_pnl"] == pytest.approx(69.505, abs=1e-6)
    assert by_inst["eq:2330"]["ledger_pnl_status"] == "available"
    assert by_inst["eq:2317"]["realized_pnl"] == pytest.approx(-9.505, abs=1e-6)
    assert by_inst["eq:2317"]["unrealized_pnl"] is None
    assert by_inst["eq:2317"]["total_pnl"] is None
    assert by_inst["eq:2317"]["ledger_pnl_status"] == "unavailable"
    assert by_inst["eq:2317"]["unrealized_pnl_unavailable_reason"] == "missing_mark"

    # Finding 1b: missing account valuation retains unavailable status and reason across all 3 readers.
    no_val_raw = _build_real_ledger_summary(
        gross_realized=0.0,
        total_costs=40.0,
        rows=(row_2330, row_2317),
        fill_count=2,
        cash=99_960.0,
        with_observation=False,
    )
    no_val_raw.pop("pnl", None)
    no_val_raw["positions"] = list(two_pos_raw["positions"])
    no_val_resp = _pm12_resp([b1], {"rt-parity-1": no_val_raw})
    no_val_summary = no_val_resp["data"]["summary"]
    assert no_val_summary["realized_pnl"] == pytest.approx(-40.0, abs=1e-6)
    assert no_val_summary["unrealized_pnl"] is None
    assert no_val_summary["total_pnl"] is None
    assert no_val_summary["ledger_pnl_status"] == "unavailable"
    assert no_val_summary["ledger_pnl_unavailable_reason"] == "missing_pnl"

    class _RS:
        def __init__(self, payload: dict) -> None:
            self._payload = payload

        def list_runtime_bindings(self):
            return [b1]

        def get_telemetry_summary(self, rid):
            return self._payload if rid == "rt-parity-1" else None

        def read_persona_operating_episodes(self, *_a, **_kw):
            return {"status": "empty", "episodes": [], "episode_count": 0, "open_episode_count": 0}

    grounding_nv = hydrate_persona_operating_context(
        persona={"persona_id": persona_id, "tenant_id": tenant_id, "lifecycle_state": "paper_running"},
        read_store=_RS(no_val_raw),
        tenant_id=tenant_id,
        captured_at=snap,
        evidence_cutoff=snap,
        authorization=None,
    )["telemetry_and_positions"]
    assert grounding_nv["realized_pnl"] == pytest.approx(-40.0, abs=1e-6)
    assert grounding_nv["unrealized_pnl"] is None and grounding_nv["pnl"] is None
    assert grounding_nv["ledger_pnl_status"] == "unavailable"
    assert grounding_nv["ledger_pnl_unavailable_reason"] == "missing_pnl"
    gpos = {p["symbol"]: p for p in grounding_nv["positions"]}
    assert gpos["2330.TW"]["pnl_status"] == "available"
    assert gpos["2317.TW"]["pnl_status"] == "unavailable"
    assert gpos["2317.TW"]["pnl_unavailable_reason"] == "missing_mark"

    class _EmptyStore:
        def list_intents_for_trader(self, **_kw): return []
        def list_handoffs_for_trader(self, **_kw): return []
        def list_intents(self, **_kw): return []
        def list_handoffs(self, **_kw): return []

    class _NoLock:
        def list_decision_locks(self, **_kw): return []

    class _StubBroker(BrokerPaperBookOrderClient):
        def list_paper_orders(self, *, capital_pool_id, limit=200):
            return {"status": "ok", "orders": [], "source": "stub", "unavailable_reason": None}

    pb_nv = build_trader_paper_book_readback(
        store=_EmptyStore(),
        decision_lock_owner=_NoLock(),
        tenant_id=tenant_id,
        user_id="trader-parity",
        broker_order_client=_StubBroker(),
        binding_telemetry_client=BindingTelemetryReadClient(get_read_store=lambda: _RS(no_val_raw)),
        paper_book_reader=lambda *_a, **_kw: {
            "tenant_id": tenant_id, "agora_user_id": "trader-parity", "servant_persona_id": persona_id,
            "capital_pool_id": pool_id, "persona_capital_binding_id": "pcb-parity",
            "runtime_binding_id": "rb-parity-1", "runtime_id": "rt-parity-1",
            "starting_capital": {"amount": 100_000.0, "currency": "TWD"}, "runtime_binding": b1,
        },
        utc_now=lambda: snap,
    )
    assert pb_nv["binding_telemetry"]["ledger_pnl_status"] == "unavailable"
    assert pb_nv["binding_telemetry"]["ledger_pnl_unavailable_reason"] == "missing_pnl"
    pb_pos = {p["symbol"]: p for p in pb_nv["positions"]}
    assert pb_pos["2330.TW"]["pnl_status"] == "available"
    assert pb_pos["2317.TW"]["pnl_status"] == "unavailable"
    assert pb_pos["2317.TW"]["pnl_unavailable_reason"] == "missing_mark"

    # Finding 2a: same eq:2330 across two runtimes (100 TWD + 5 USD) refuses mixed currency in summary & breakdown.
    def _single_pos_raw(rid: str, bid: str, realized: float, curr: str | None) -> dict:
        row = {**row_2330, "realized_pnl": realized, "costs": 0.0}
        r = _build_real_ledger_summary(
            runtime_id=rid, binding_id=bid, gross_realized=realized, total_costs=0.0,
            rows=(row,), total_pnl=realized, currency=curr, cash=100_000.0 + realized,
        )
        r["positions"] = [{
            "symbol": "2330.TW", "instrument_id": "eq:2330", "kind": "cash_share",
            "quantity": 10.0, "avg_entry_price": 100.0, "mark_price": 100.0,
            "unrealized_pnl": 0.0, **({"currency": curr} if curr else {}),
        }]
        return r

    b2 = _binding("rt-parity-2", "rb-parity-2")
    mixed_resp = _pm12_resp(
        [b1, b2],
        {
            "rt-parity-1": _single_pos_raw("rt-parity-1", "rb-parity-1", 100.0, "TWD"),
            "rt-parity-2": _single_pos_raw("rt-parity-2", "rb-parity-2", 5.0, "USD"),
        },
    )
    mixed_sum = mixed_resp["data"]["summary"]
    assert mixed_sum["realized_pnl"] is None and mixed_sum["unrealized_pnl"] is None and mixed_sum["total_pnl"] is None
    assert mixed_sum["ledger_pnl_status"] == "unavailable"
    assert mixed_sum["ledger_pnl_unavailable_reason"] == "mixed_currency_without_fx"
    mixed_inst = {r["instrument_key"]: r for r in mixed_sum["instrument_breakdown"]}["eq:2330"]
    assert mixed_inst["realized_pnl"] is None and mixed_inst["total_pnl"] is None
    assert mixed_inst["ledger_pnl_status"] == "unavailable"
    assert mixed_inst["ledger_pnl_unavailable_reason"] == "mixed_currency_without_fx"

    # Finding 2b: second eq:2330 missing currency rejects silently returning 100.
    miss_curr_resp = _pm12_resp(
        [b1, b2],
        {
            "rt-parity-1": _single_pos_raw("rt-parity-1", "rb-parity-1", 100.0, "TWD"),
            "rt-parity-2": _single_pos_raw("rt-parity-2", "rb-parity-2", 5.0, None),
        },
    )
    mc_sum = miss_curr_resp["data"]["summary"]
    assert mc_sum["realized_pnl"] is None and mc_sum["total_pnl"] is None
    assert mc_sum["ledger_pnl_status"] == "unavailable"
    mc_inst = {r["instrument_key"]: r for r in mc_sum["instrument_breakdown"]}["eq:2330"]
    assert mc_inst["realized_pnl"] is None and mc_inst["total_pnl"] is None
    assert mc_inst["ledger_pnl_status"] == "unavailable"

    # Finding 2c: refused account never returns total_pnl=95 (solo or paired).
    refused_raw = _build_real_ledger_summary(
        runtime_id="rt-parity-2", binding_id="rb-parity-2",
        gross_realized=100.0, total_costs=5.0, rows=(row_2330,), total_pnl=95.0,
        refusal={"facts": REFUSED, "at": "2026-12-12T02:05:00Z"},
    )
    refused_raw["symbol"] = "2330.TW"
    ref_solo = _pm12_resp([b2], {"rt-parity-2": refused_raw})["data"]["summary"]
    assert ref_solo["total_pnl"] is None and ref_solo["realized_pnl"] is None and ref_solo["unrealized_pnl"] is None
    assert ref_solo["ledger_pnl_status"] == "unavailable"
    assert ref_solo["ledger_pnl_unavailable_reason"] == "paper_ledger_persist_error"
    ref_pair = _pm12_resp(
        [b1, b2],
        {
            "rt-parity-1": _single_pos_raw("rt-parity-1", "rb-parity-1", 100.0, "TWD"),
            "rt-parity-2": refused_raw,
        },
    )["data"]["summary"]
    assert ref_pair["total_pnl"] is None and ref_pair["realized_pnl"] is None
    assert ref_pair["ledger_pnl_status"] == "unavailable"
    assert ref_pair["ledger_pnl_unavailable_reason"] == "paper_ledger_persist_error"


def test_read_agora_ledger_pnl_facts_enforces_required_book_identity_and_revision() -> None:
    """PR #9103 review regression: Finding 3 (missing/conflicting identity & revision)."""
    import copy
    from services.control_plane.bff.agora.performance import service as perf

    snap = "2026-12-12T03:00:00Z"
    base = _build_real_ledger_summary(gross_realized=100.0, total_costs=5.0, rows=(), total_pnl=95.0)
    kwargs = {
        "expected_tenant_id": "tenant-parity",
        "expected_runtime_id": "rt-parity-1",
        "expected_binding_id": "rb-parity-1",
        "expected_capital_pool_id": "pool-parity",
        "expected_persona_id": "persona-parity",
        "snapshot_at": snap,
    }
    ok = perf.read_agora_ledger_pnl_facts(base, **kwargs)
    assert ok["available"] is True and ok["realized_pnl"] == 95.0

    # 1. Missing ledger_book.paper_account
    no_pa = copy.deepcopy(base)
    no_pa["ledger_book"].pop("paper_account", None)
    r_pa = perf.read_agora_ledger_pnl_facts(no_pa, **kwargs)
    assert r_pa["available"] is False and r_pa["reason"] == "ledger_book_paper_account_missing"
    assert r_pa["realized_pnl"] is None and r_pa["pnl"] is None

    # 2. Missing ledger_book.binding_id
    no_bid = copy.deepcopy(base)
    no_bid["ledger_book"].pop("binding_id", None)
    r_bid = perf.read_agora_ledger_pnl_facts(no_bid, **kwargs)
    assert r_bid["available"] is False and r_bid["reason"] == "ledger_book_binding_id_missing"
    assert r_bid["realized_pnl"] is None and r_bid["pnl"] is None

    # 3. Missing account_facts.ledger_revision
    no_rev = copy.deepcopy(base)
    no_rev["ledger_book"]["account_facts"].pop("ledger_revision", None)
    r_rev = perf.read_agora_ledger_pnl_facts(no_rev, **kwargs)
    assert r_rev["available"] is False and r_rev["reason"] == "ledger_book_revision_missing"
    assert r_rev["realized_pnl"] is None and r_rev["pnl"] is None

    # 4. paper_account.deployment_mode = "live"
    live_mode = copy.deepcopy(base)
    live_mode["ledger_book"]["paper_account"]["deployment_mode"] = "live"
    r_live = perf.read_agora_ledger_pnl_facts(live_mode, **kwargs)
    assert r_live["available"] is False and r_live["scope_mismatch"] is True
    assert r_live["reason"] == "paper_account_deployment_mode_mismatch"
    assert r_live["realized_pnl"] is None and r_live["pnl"] is None

    # 5. Conflicting raw binding_id vs runtime_binding_id
    conflict_bid = copy.deepcopy(base)
    conflict_bid["binding_id"] = "rb-conflicting"
    r_conf = perf.read_agora_ledger_pnl_facts(conflict_bid, **kwargs)
    assert r_conf["available"] is False and r_conf["scope_mismatch"] is True
    assert r_conf["reason"] == "binding_mismatch"
    assert r_conf["realized_pnl"] is None and r_conf["pnl"] is None

    # Response layer also returns unavailable with None PnL for every mutated case.
    binding = {
        "runtime_id": "rt-parity-1",
        "runtime_binding_id": "rb-parity-1",
        "persona_id": "persona-parity",
        "capital_pool_id": "pool-parity",
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": "tenant-parity",
    }
    for mutated, expected_reason in (
        (no_pa, "ledger_book_paper_account_missing"),
        (no_bid, "ledger_book_binding_id_missing"),
        (no_rev, "ledger_book_revision_missing"),
        (live_mode, "paper_account_deployment_mode_mismatch"),
        (conflict_bid, "binding_mismatch"),
    ):
        sources = {
            "tenant_id": "tenant-parity",
            "runtime_bindings": [binding],
            "plans_by_id": {},
            "bindings_by_id": {},
            "pools_by_id": {"pool-parity": {"name": "Parity Pool"}},
            "personas_by_id": {"persona-parity": {"persona_id": "persona-parity", "tenant_id": "tenant-parity"}},
            "telemetry_by_runtime_id": {"rt-parity-1": mutated},
        }
        summary = perf.pm12_performance_attribution_response(
            period="latest", tenant_id="tenant-parity", sources_fn=lambda _t: sources,
            utc_now=lambda: snap, dimensions=["runtime"], page_size=10, page_token=None,
        )["data"]["summary"]
        assert summary["total_pnl"] is None
        assert summary["realized_pnl"] is None
        assert summary["unrealized_pnl"] is None
        assert summary["ledger_pnl_status"] == "unavailable"
        assert summary["ledger_pnl_unavailable_reason"] == expected_reason


def _r2_run_all_readers(
    binding: dict,
    raw: dict,
    *,
    snap: str = "2026-12-12T03:00:00Z",
    tenant_id: str = "tenant-parity",
    persona_id: str = "persona-parity",
    pool_id: str = "pool-parity",
    runtime_id: str = "rt-parity-1",
    book_record: dict | None = None,
    broker_orders: list[dict] | None = None,
):
    from services.control_plane.bff.agora.interaction.provider import hydrate_persona_operating_context
    from services.control_plane.bff.agora.performance import service as perf
    from services.control_plane.bff.agora.trading_room.paper_book_readback import (
        BindingTelemetryReadClient,
        BrokerPaperBookOrderClient,
        build_trader_paper_book_readback,
    )
    from services.control_plane.bff.management_read_models.trading_performance import (
        extract_binding_ledger_performance,
    )

    mgmt = extract_binding_ledger_performance(binding, raw, snapshot_at=snap)
    sources = {
        "tenant_id": tenant_id,
        "runtime_bindings": [binding],
        "plans_by_id": {},
        "bindings_by_id": {},
        "pools_by_id": {pool_id: {"name": "Parity Pool"}},
        "personas_by_id": {persona_id: {"persona_id": persona_id, "tenant_id": tenant_id}},
        "telemetry_by_runtime_id": {runtime_id: raw},
    }
    pm12_resp = perf.pm12_performance_attribution_response(
        period="latest",
        tenant_id=tenant_id,
        sources_fn=lambda _t: sources,
        utc_now=lambda: snap,
        dimensions=["runtime"],
        page_size=10,
        page_token=None,
    )

    class _ReadStore:
        def list_runtime_bindings(self):
            return [binding]

        def get_telemetry_summary(self, rid):
            return raw if rid == runtime_id else None

        def read_persona_operating_episodes(self, *_args, **_kw):
            return {"status": "empty", "episodes": [], "episode_count": 0, "open_episode_count": 0}

    ti = hydrate_persona_operating_context(
        persona={"persona_id": persona_id, "tenant_id": tenant_id, "lifecycle_state": "paper_running"},
        read_store=_ReadStore(),
        tenant_id=tenant_id,
        captured_at=snap,
        evidence_cutoff=snap,
        authorization=None,
    )["telemetry_and_positions"]

    class _EmptyStore:
        def list_intents_for_trader(self, **_kw): return []
        def list_handoffs_for_trader(self, **_kw): return []
        def list_intents(self, **_kw): return []
        def list_handoffs(self, **_kw): return []

    class _NoLock:
        def list_decision_locks(self, **_kw): return []

    orders = list(broker_orders or [])

    class _StubBroker(BrokerPaperBookOrderClient):
        def list_paper_orders(self, *, capital_pool_id, limit=200):
            return {"status": "ok", "orders": orders, "source": "stub", "unavailable_reason": None}

    resolved_book = book_record if book_record is not None else {
        "tenant_id": tenant_id,
        "agora_user_id": "trader-parity",
        "servant_persona_id": persona_id,
        "capital_pool_id": pool_id,
        "persona_capital_binding_id": "pcb-parity",
        "runtime_id": runtime_id,
        "starting_capital": {"amount": 100_000.0, "currency": "TWD"},
        "runtime_binding": binding,
    }
    readback = build_trader_paper_book_readback(
        store=_EmptyStore(),
        decision_lock_owner=_NoLock(),
        tenant_id=tenant_id,
        user_id="trader-parity",
        broker_order_client=_StubBroker(),
        binding_telemetry_client=BindingTelemetryReadClient(get_read_store=lambda: _ReadStore()),
        paper_book_reader=lambda *_a, **_kw: resolved_book,
        utc_now=lambda: snap,
    )
    return mgmt, pm12_resp, ti, readback


def test_review_r2_binding_id_of_runtime_id_plus_id_rejects_old_ledger() -> None:
    """PR #9103 R2 Finding 1: runtime_id + id=rb-NEW must reject old rb-parity-1 ledger."""
    binding = {
        "runtime_id": "rt-parity-1",
        "id": "rb-NEW",
        "persona_id": "persona-parity",
        "capital_pool_id": "pool-parity",
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": "tenant-parity",
    }
    old_ledger = _build_real_ledger_summary(
        binding_id="rb-parity-1",
        gross_realized=100.0,
        total_costs=5.0,
        rows=(),
        total_pnl=95.0,
    )
    mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, old_ledger)
    pm12_sum = pm12_resp["data"]["summary"]
    bt = readback["binding_telemetry"]

    assert mgmt["realized_pnl"] is None and mgmt["unrealized_pnl"] is None and mgmt["pnl"] is None
    assert mgmt["valuation_status"] == "binding_mismatch"
    assert pm12_sum["realized_pnl"] is None and pm12_sum["unrealized_pnl"] is None and pm12_sum["total_pnl"] is None
    assert pm12_sum["ledger_pnl_status"] == "unavailable"
    assert pm12_sum["ledger_pnl_unavailable_reason"] == "binding_mismatch"
    assert ti["realized_pnl"] is None and ti["unrealized_pnl"] is None and ti["pnl"] is None
    assert ti["ledger_pnl_status"] == "unavailable"
    assert ti["ledger_pnl_unavailable_reason"] == "binding_mismatch"
    assert bt["realized_pnl"] is None and bt["unrealized_pnl"] is None and bt["pnl"] is None
    assert bt["ledger_pnl_status"] == "unavailable"
    assert bt["unavailable_reason"] in ("binding_mismatch", "telemetry_binding_mismatch")


def test_review_r2_snapshot_at_cutoff_excludes_future_observation() -> None:
    """PR #9103 R2 Finding 2: snapshot_at=03:00Z must select 02:00Z (95) and ignore 04:00Z (999)."""
    binding = {
        "runtime_id": "rt-parity-1",
        "runtime_binding_id": "rb-parity-1",
        "persona_id": "persona-parity",
        "capital_pool_id": "pool-parity",
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": "tenant-parity",
    }
    raw = _build_real_ledger_summary(
        gross_realized=100.0,
        total_costs=5.0,
        rows=(),
        total_pnl=95.0,
        event_time="2026-12-12T02:00:00Z",
    )
    raw["quarter_equity_observations"].append(
        {
            "runtime_id": "rt-parity-1",
            "binding_id": "rb-parity-1",
            "status": "known",
            "valuation_method": "fill_cash_ledger_mark_to_market",
            "as_of": "2026-12-12T04:00:00Z",
            "initial_cash": 100_000.0,
            "equity": 100_999.0,
            "pnl": 999.0,
            "cash": 100_999.0,
            "fill_count": 1,
            "currency": "TWD",
            "period_start_at": "2026-10-01T00:00:00Z",
        }
    )
    book_record = {
        "tenant_id": "tenant-parity",
        "agora_user_id": "trader-parity",
        "servant_persona_id": "persona-parity",
        "capital_pool_id": "pool-parity",
        "persona_capital_binding_id": "pcb-parity",
        "runtime_binding_id": "rb-parity-1",
        "runtime_id": "rt-parity-1",
        "starting_capital": {"amount": 100_000.0, "currency": "TWD"},
        "runtime_binding": binding,
    }
    mgmt, pm12_resp, ti, readback = _r2_run_all_readers(
        binding, raw, snap="2026-12-12T03:00:00Z", book_record=book_record
    )
    pm12_sum = pm12_resp["data"]["summary"]
    bt = readback["binding_telemetry"]
    assert mgmt["pnl"] == 95.0
    assert pm12_sum["total_pnl"] == 95.0
    assert ti["pnl"] == 95.0
    assert bt["pnl"] == 95.0


def test_review_r2_preserves_raw_currency_and_checks_selected_observation_currency() -> None:
    """PR #9103 R2 Finding 3: reject mixed non-ledger currency and selected observation currency conflict."""
    from services.control_plane.bff.agora.performance import service as perf

    snap = "2026-12-12T03:00:00Z"
    tenant_id = "tenant-parity"
    pool_id = "pool-parity"
    persona_id = "persona-parity"

    def _pm12_mixed(rt2_payload: dict) -> dict:
        b1 = {
            "runtime_id": "rt-1", "runtime_binding_id": "rb-1", "persona_id": persona_id,
            "capital_pool_id": pool_id, "deployment_stage": "paper", "status": "active", "tenant_id": tenant_id,
        }
        b2 = {
            "runtime_id": "rt-2", "runtime_binding_id": "rb-2", "persona_id": persona_id,
            "capital_pool_id": pool_id, "deployment_stage": "paper", "status": "active", "tenant_id": tenant_id,
        }
        sources = {
            "tenant_id": tenant_id,
            "runtime_bindings": [b1, b2],
            "plans_by_id": {},
            "bindings_by_id": {},
            "pools_by_id": {pool_id: {"name": "Parity Pool"}},
            "personas_by_id": {persona_id: {"persona_id": persona_id, "tenant_id": tenant_id}},
            "telemetry_by_runtime_id": {
                "rt-1": {
                    "runtime_id": "rt-1",
                    "pnl": 100.0,
                    "currency": "TWD",
                    "positions": [{"symbol": "2330.TW", "quantity": 10.0, "pnl": 100.0, "currency": "TWD"}],
                },
                "rt-2": rt2_payload,
            },
        }
        return perf.pm12_performance_attribution_response(
            period="latest",
            tenant_id=tenant_id,
            sources_fn=lambda _t: sources,
            utc_now=lambda: snap,
            dimensions=["runtime"],
            page_size=10,
            page_token=None,
        )["data"]["summary"]

    # Part 3a: non-ledger mixed currency via singular "position" AND list "positions"
    for rt2 in (
        {
            "runtime_id": "rt-2",
            "pnl": 5.0,
            "position": {"symbol": "2330.TW", "quantity": 5.0, "pnl": 5.0, "currency": "USD"},
        },
        {
            "runtime_id": "rt-2",
            "pnl": 5.0,
            "positions": [{"symbol": "2330.TW", "quantity": 5.0, "pnl": 5.0, "currency": "USD"}],
        },
    ):
        mixed_sum = _pm12_mixed(rt2)
        assert mixed_sum["total_pnl"] is None
        assert mixed_sum["currency"] is None
        assert mixed_sum["currency_status"] == "mixed"
        assert mixed_sum["ledger_pnl_status"] == "unavailable"
        assert mixed_sum["ledger_pnl_unavailable_reason"] == "mixed_currency_without_fx"
        by_inst = {r["instrument_key"]: r for r in mixed_sum["instrument_breakdown"]}
        assert by_inst["2330.TW"]["total_pnl"] is None
        assert by_inst["2330.TW"]["currency"] is None
        assert by_inst["2330.TW"]["currency_status"] == "mixed"
        assert by_inst["2330.TW"]["ledger_pnl_status"] == "unavailable"
        assert by_inst["2330.TW"]["ledger_pnl_unavailable_reason"] == "mixed_currency_without_fx"

    # Part 3b: ledger summary currency conflicts with selected observation currency when pnl_at != as_of
    binding = {
        "runtime_id": "rt-parity-1",
        "runtime_binding_id": "rb-parity-1",
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }
    conflict_raw = _build_real_ledger_summary(
        gross_realized=100.0,
        total_costs=5.0,
        rows=(),
        total_pnl=95.0,
        currency="TWD",
        event_time="2026-12-12T02:00:00Z",
    )
    conflict_raw["pnl_at"] = "2026-12-12T01:00:00Z"
    conflict_raw["pnl_currency"] = "TWD"
    conflict_raw["quarter_equity_observations"][0]["currency"] = "USD"
    book_record = {
        "tenant_id": tenant_id,
        "agora_user_id": "trader-parity",
        "servant_persona_id": persona_id,
        "capital_pool_id": pool_id,
        "persona_capital_binding_id": "pcb-parity",
        "runtime_binding_id": "rb-parity-1",
        "runtime_id": "rt-parity-1",
        "starting_capital": {"amount": 100_000.0, "currency": "TWD"},
        "runtime_binding": binding,
    }
    _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(
        binding, conflict_raw, snap=snap, book_record=book_record
    )
    pm12_sum = pm12_resp["data"]["summary"]
    bt = readback["binding_telemetry"]
    assert pm12_sum["ledger_pnl_status"] == "unavailable"
    assert pm12_sum["realized_pnl"] is None and pm12_sum["unrealized_pnl"] is None and pm12_sum["total_pnl"] is None
    assert pm12_sum["currency"] is None and pm12_sum["ledger_pnl_unavailable_reason"] == "mixed_currency_without_fx"
    assert ti["ledger_pnl_status"] == "unavailable"
    assert ti["realized_pnl"] is None and ti["unrealized_pnl"] is None and ti["pnl"] is None
    assert ti["currency"] is None and ti["ledger_pnl_unavailable_reason"] == "mixed_currency_without_fx"
    assert bt["ledger_pnl_status"] == "unavailable"
    assert bt["realized_pnl"] is None and bt["unrealized_pnl"] is None and bt["pnl"] is None
    assert bt["currency"] is None and bt["ledger_pnl_unavailable_reason"] == "mixed_currency_without_fx"


def test_review_r2_same_symbol_stock_and_future_preserved_across_all_three_readers() -> None:
    """PR #9103 R2 Finding 4: eq:2330 (net 10) and ssf:QFF:202612 (net -9) on 2330.TW stay separate."""
    binding = {
        "runtime_id": "rt-parity-1",
        "runtime_binding_id": "rb-parity-1",
        "persona_id": "persona-parity",
        "capital_pool_id": "pool-parity",
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": "tenant-parity",
    }
    row_eq = {
        "instrument_id": "eq:2330",
        "symbol": "2330.TW",
        "normalised_underlying": "2330",
        "kind": "cash_share",
        "contract": None,
        "contract_month": None,
        "multiplier": 1.0,
        "quantity": 10.0,
        "average_entry_price": 100.0,
        "costs": 5.0,
        "realized_pnl": 15.0,
        "status": "open",
        "opened_session": "2026-12-03",
        "last_fill_session": "2026-12-03",
    }
    row_fut = {
        "instrument_id": "ssf:QFF:202612",
        "symbol": "2330.TW",
        "normalised_underlying": "2330",
        "kind": "stock_future",
        "contract": "QFF",
        "contract_month": "202612",
        "multiplier": 2000.0,
        "quantity": 1.0,
        "average_entry_price": 100.0,
        "costs": 9.0,
        "realized_pnl": 0.0,
        "status": "open",
        "opened_session": "2026-12-03",
        "last_fill_session": "2026-12-03",
    }
    raw = _build_real_ledger_summary(
        gross_realized=15.0,
        total_costs=14.0,
        rows=(row_eq, row_fut),
        total_pnl=101.0,
        fill_count=2,
        mark_price=110.0,
        cash=100_001.0,
    )
    raw["positions"] = [
        {
            "instrument_id": "eq:2330",
            "symbol": "2330.TW",
            "kind": "cash_share",
            "multiplier": 1.0,
            "quantity": 10.0,
            "avg_entry_price": 100.0,
            "mark_price": 110.0,
            "unrealized_pnl": 100.0,
            "currency": "TWD",
        },
        {
            "instrument_id": "ssf:QFF:202612",
            "symbol": "2330.TW",
            "kind": "stock_future",
            "contract_month": "202612",
            "multiplier": 2000.0,
            "quantity": 1.0,
            "avg_entry_price": 100.0,
            "mark_price": 100.0,
            "unrealized_pnl": 0.0,
            "currency": "TWD",
        },
    ]
    book_record = {
        "tenant_id": "tenant-parity",
        "agora_user_id": "trader-parity",
        "servant_persona_id": "persona-parity",
        "capital_pool_id": "pool-parity",
        "persona_capital_binding_id": "pcb-parity",
        "runtime_binding_id": "rb-parity-1",
        "runtime_id": "rt-parity-1",
        "starting_capital": {"amount": 100_000.0, "currency": "TWD"},
        "runtime_binding": binding,
    }
    cash_fill_order = {
        "order_id": "ord-eq-1",
        "client_order_id": "sig-eq-1",
        "capital_pool_id": "pool-parity",
        "symbol": "2330.TW",
        "side": "Buy",
        "qty": 10.0,
        "fill_qty": 10.0,
        "fill_price": 100.0,
        "status": "filled",
        "filled_at": "2026-12-12T01:30:00Z",
    }
    _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(
        binding, raw, book_record=book_record, broker_orders=[cash_fill_order]
    )
    by_inst = {r["instrument_key"]: r for r in pm12_resp["data"]["summary"]["instrument_breakdown"]}
    assert set(by_inst) == {"eq:2330", "ssf:QFF:202612"}
    assert by_inst["eq:2330"]["realized_pnl"] == pytest.approx(10.0, abs=1e-6)
    assert by_inst["eq:2330"]["instrument_kind"] == "cash_share"
    assert by_inst["ssf:QFF:202612"]["realized_pnl"] == pytest.approx(-9.0, abs=1e-6)
    assert by_inst["ssf:QFF:202612"]["instrument_kind"] == "stock_future"

    ti_pos = {p.get("instrument_id"): p for p in ti["positions"]}
    assert set(ti_pos) == {"eq:2330", "ssf:QFF:202612"}
    assert ti_pos["eq:2330"]["realized_pnl"] == pytest.approx(10.0, abs=1e-6)
    assert ti_pos["eq:2330"]["kind"] == "cash_share"
    assert ti_pos["ssf:QFF:202612"]["realized_pnl"] == pytest.approx(-9.0, abs=1e-6)
    assert ti_pos["ssf:QFF:202612"]["kind"] == "stock_future"

    rb_pos = {p.get("instrument_id"): p for p in readback["positions"]}
    assert set(rb_pos) == {"eq:2330", "ssf:QFF:202612"}
    assert rb_pos["eq:2330"]["realized_pnl"] == pytest.approx(10.0, abs=1e-6)
    assert rb_pos["eq:2330"]["kind"] == "cash_share"
    assert "ord-eq-1" in rb_pos["eq:2330"]["broker_order_ids"]
    assert rb_pos["ssf:QFF:202612"]["realized_pnl"] == pytest.approx(-9.0, abs=1e-6)
    assert rb_pos["ssf:QFF:202612"]["kind"] == "stock_future"
    assert "ord-eq-1" not in rb_pos["ssf:QFF:202612"]["broker_order_ids"]


def test_review_r2_missing_mark_price_rejects_unrealized_pnl_and_preserves_net_realized() -> None:
    """PR #9103 R2 Finding 5: missing mark_price rejects unrealized_pnl=777 and preserves net realized."""
    binding = {
        "runtime_id": "rt-parity-1",
        "runtime_binding_id": "rb-parity-1",
        "persona_id": "persona-parity",
        "capital_pool_id": "pool-parity",
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": "tenant-parity",
    }
    row_eq = {
        "instrument_id": "eq:2330",
        "symbol": "2330.TW",
        "normalised_underlying": "2330",
        "kind": "cash_share",
        "contract": None,
        "contract_month": None,
        "multiplier": 1.0,
        "quantity": 10.0,
        "average_entry_price": 100.0,
        "costs": 5.0,
        "realized_pnl": 20.0,
        "status": "open",
        "opened_session": "2026-12-03",
        "last_fill_session": "2026-12-03",
    }
    raw = _build_real_ledger_summary(
        gross_realized=20.0,
        total_costs=5.0,
        rows=(row_eq,),
        total_pnl=15.0,
        fill_count=1,
        cash=100_015.0,
    )
    raw["positions"] = [
        {
            "instrument_id": "eq:2330",
            "symbol": "2330.TW",
            "kind": "cash_share",
            "quantity": 10.0,
            "avg_entry_price": 100.0,
            "unrealized_pnl": 777.0,
            "currency": "TWD",
        }
    ]
    book_record = {
        "tenant_id": "tenant-parity",
        "agora_user_id": "trader-parity",
        "servant_persona_id": "persona-parity",
        "capital_pool_id": "pool-parity",
        "persona_capital_binding_id": "pcb-parity",
        "runtime_binding_id": "rb-parity-1",
        "runtime_id": "rt-parity-1",
        "starting_capital": {"amount": 100_000.0, "currency": "TWD"},
        "runtime_binding": binding,
    }
    _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, raw, book_record=book_record)

    pm_inst = {r["instrument_key"]: r for r in pm12_resp["data"]["summary"]["instrument_breakdown"]}["eq:2330"]
    assert pm_inst["realized_pnl"] == pytest.approx(15.0, abs=1e-6)
    assert pm_inst["unrealized_pnl"] is None
    assert pm_inst["total_pnl"] is None
    assert pm_inst["ledger_pnl_status"] == "unavailable"
    assert pm_inst["unrealized_pnl_unavailable_reason"] == "mark_price_unavailable"

    ti_p = ti["positions"][0]
    assert ti_p["realized_pnl"] == pytest.approx(15.0, abs=1e-6)
    assert ti_p["unrealized_pnl"] is None
    assert ti_p["pnl_status"] == "unavailable"
    assert ti_p["pnl_unavailable_reason"] == "mark_price_unavailable"

    rb_p = readback["positions"][0]
    assert rb_p["realized_pnl"] == pytest.approx(15.0, abs=1e-6)
    assert rb_p["unrealized_pnl"] is None
    assert rb_p["pnl_status"] == "unavailable"
    assert rb_p["pnl_unavailable_reason"] == "mark_price_unavailable"


def test_review_r3_position_pool_conflict_never_attributes_account_pnl_to_other_pool() -> None:
    """PR #9103 R3 Finding 1: position capital_pool_id/pool_id conflict must never attribute account PnL."""
    import copy
    from services.control_plane.bff.agora.performance import service as perf
    from services.telemetry.test_runtime_summary_ledger_book import ROW_2330

    snap = "2026-12-12T03:00:00Z"
    tenant_id = "tenant-parity"
    persona_id = "persona-parity"
    pool_id = "pool-parity"
    runtime_id = "rt-parity-1"
    binding_id = "rb-parity-1"
    binding = {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }
    base = _build_real_ledger_summary(
        gross_realized=0.0,
        total_costs=30.495,
        rows=(ROW_2330,),
        total_pnl=69.505,
        fill_count=1,
        mark_price=2150.0,
        cash=78_569.505,
    )

    def _pm12_pool(raw_telem: dict, *, pool_filter: str | None = None) -> dict:
        sources = {
            "tenant_id": tenant_id,
            "runtime_bindings": [binding],
            "plans_by_id": {},
            "bindings_by_id": {},
            "pools_by_id": {pool_id: {"name": "Parity Pool"}, "another-pool": {"name": "Other Pool"}},
            "personas_by_id": {persona_id: {"persona_id": persona_id, "tenant_id": tenant_id}},
            "telemetry_by_runtime_id": {runtime_id: raw_telem},
        }
        return perf.pm12_performance_attribution_response(
            period="latest",
            tenant_id=tenant_id,
            capital_pool_id=pool_filter,
            sources_fn=lambda _t: sources,
            utc_now=lambda: snap,
            dimensions=["pool"],
            page_size=10,
            page_token=None,
        )["data"]

    # Baseline unmutated: another-pool query is empty
    baseline_other = _pm12_pool(base, pool_filter="another-pool")
    assert baseline_other["items"] == []
    assert baseline_other["summary"]["total_pnl"] is None
    assert baseline_other["summary"]["ledger_pnl_status"] == "unavailable"

    for pool_key in ("capital_pool_id", "pool_id"):
        mutated = copy.deepcopy(base)
        mutated["positions"][0][pool_key] = "another-pool"

        other_data = _pm12_pool(mutated, pool_filter="another-pool")
        assert other_data["items"] == []
        assert other_data["summary"]["total_pnl"] is None
        assert other_data["summary"]["realized_pnl"] is None
        assert other_data["summary"]["unrealized_pnl"] is None
        assert other_data["summary"]["ledger_pnl_status"] == "unavailable"

        for pf in (None, pool_id):
            data = _pm12_pool(mutated, pool_filter=pf)
            assert "another-pool" not in {item["dimension_key"] for item in data["items"]}
            s = data["summary"]
            assert s["total_pnl"] is None
            assert s["realized_pnl"] is None
            assert s["unrealized_pnl"] is None
            assert s["ledger_pnl_status"] == "unavailable"
            assert s["ledger_pnl_unavailable_reason"] == "account_pool_mismatch"

        _mgmt, _pm12, ti, readback = _r2_run_all_readers(binding, mutated, snap=snap)
        bt = readback["binding_telemetry"]
        assert ti["status"] == "unavailable"
        assert ti["ledger_pnl_status"] == "unavailable"
        assert ti["ledger_pnl_unavailable_reason"] == "account_pool_mismatch"
        assert ti["pnl"] is None and ti["realized_pnl"] is None and ti["unrealized_pnl"] is None
        assert bt["available"] is False
        assert bt["ledger_pnl_status"] == "unavailable"
        assert bt["ledger_pnl_unavailable_reason"] == "account_pool_mismatch"
        assert bt["pnl"] is None and bt["realized_pnl"] is None and bt["unrealized_pnl"] is None


def test_review_r3_readback_cross_checks_provisioned_book_and_embedded_runtime_binding() -> None:
    """PR #9103 R3 Finding 2: stale provisioned_book.runtime_binding_id vs embedded runtime_binding must reject."""
    binding_new = {
        "runtime_id": "rt-parity-1",
        "runtime_binding_id": "rb-new",
        "persona_id": "persona-parity",
        "capital_pool_id": "pool-parity",
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": "tenant-parity",
    }
    old_raw = _build_real_ledger_summary(
        binding_id="rb-parity-1",
        gross_realized=100.0,
        total_costs=5.0,
        rows=(),
        total_pnl=95.0,
    )
    new_raw = _build_real_ledger_summary(
        binding_id="rb-new",
        gross_realized=100.0,
        total_costs=5.0,
        rows=(),
        total_pnl=95.0,
    )
    conflicting_book = {
        "tenant_id": "tenant-parity",
        "agora_user_id": "trader-parity",
        "servant_persona_id": "persona-parity",
        "capital_pool_id": "pool-parity",
        "persona_capital_binding_id": "pcb-parity",
        "runtime_binding_id": "rb-parity-1",
        "runtime_id": "rt-parity-1",
        "starting_capital": {"amount": 100_000.0, "currency": "TWD"},
        "runtime_binding": binding_new,
    }

    mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding_new, old_raw, book_record=conflicting_book)
    pm12_sum = pm12_resp["data"]["summary"]
    bt = readback["binding_telemetry"]
    assert mgmt["valuation_status"] == "binding_mismatch" and mgmt["pnl"] is None
    assert pm12_sum["ledger_pnl_status"] == "unavailable" and pm12_sum["total_pnl"] is None
    assert ti["ledger_pnl_status"] == "unavailable" and ti["pnl"] is None
    assert bt["available"] is False
    assert bt["pnl"] is None and bt["realized_pnl"] is None and bt["unrealized_pnl"] is None
    assert bt["ledger_pnl_status"] == "unavailable"
    assert bt["ledger_pnl_unavailable_reason"] == "binding_mismatch"
    assert bt["unavailable_reason"] == "binding_mismatch"

    # Converse: even if telemetry matches rb-new, stale provisioned_book.runtime_binding_id must still fail closed.
    _mgmt2, _pm12_2, _ti2, rb_converse = _r2_run_all_readers(binding_new, new_raw, book_record=conflicting_book)
    bt2 = rb_converse["binding_telemetry"]
    assert bt2["available"] is False
    assert bt2["pnl"] is None and bt2["realized_pnl"] is None and bt2["unrealized_pnl"] is None
    assert bt2["ledger_pnl_status"] == "unavailable"
    assert bt2["ledger_pnl_unavailable_reason"] == "binding_mismatch"
    assert bt2["unavailable_reason"] == "binding_mismatch"


def test_review_r3_currency_resolution_respects_snapshot_at_cutoff() -> None:
    """PR #9103 R3 Finding 3: future observations after snapshot_at must not alter currency resolution."""
    import copy

    snap = "2026-12-12T03:00:00Z"
    binding = {
        "runtime_id": "rt-parity-1",
        "runtime_binding_id": "rb-parity-1",
        "persona_id": "persona-parity",
        "capital_pool_id": "pool-parity",
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": "tenant-parity",
    }
    book_record = {
        "tenant_id": "tenant-parity",
        "agora_user_id": "trader-parity",
        "servant_persona_id": "persona-parity",
        "capital_pool_id": "pool-parity",
        "persona_capital_binding_id": "pcb-parity",
        "runtime_binding_id": "rb-parity-1",
        "runtime_id": "rt-parity-1",
        "starting_capital": {"amount": 100_000.0, "currency": "TWD"},
        "runtime_binding": binding,
    }

    # 3a: 02:00 observation has no currency and no pnl_at; adding 04:00 TWD obs must stay no_currency_fact.
    no_curr = _build_real_ledger_summary(
        gross_realized=100.0,
        total_costs=5.0,
        rows=(),
        total_pnl=95.0,
        currency=None,
        event_time="2026-12-12T02:00:00Z",
    )
    no_curr.pop("pnl_at", None)
    no_curr.pop("pnl_as_of", None)

    for variant in (
        no_curr,
        {
            **copy.deepcopy(no_curr),
            "quarter_equity_observations": [
                *copy.deepcopy(no_curr["quarter_equity_observations"]),
                {
                    "runtime_id": "rt-parity-1",
                    "binding_id": "rb-parity-1",
                    "status": "known",
                    "valuation_method": "fill_cash_ledger_mark_to_market",
                    "as_of": "2026-12-12T04:00:00Z",
                    "initial_cash": 100_000.0,
                    "equity": 100_095.0,
                    "pnl": 95.0,
                    "cash": 100_095.0,
                    "fill_count": 1,
                    "currency": "TWD",
                    "period_start_at": "2026-10-01T00:00:00Z",
                },
            ],
        },
    ):
        _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, variant, snap=snap, book_record=book_record)
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]
        assert pm_sum["ledger_pnl_status"] == "unavailable"
        assert pm_sum["ledger_pnl_unavailable_reason"] == "no_currency_fact"
        assert pm_sum["currency"] is None and pm_sum["realized_pnl"] is None and pm_sum["unrealized_pnl"] is None and pm_sum["total_pnl"] is None
        assert ti["ledger_pnl_status"] == "unavailable"
        assert ti["ledger_pnl_unavailable_reason"] == "no_currency_fact"
        assert ti["currency"] is None and ti["realized_pnl"] is None and ti["unrealized_pnl"] is None and ti["pnl"] is None
        assert bt["ledger_pnl_status"] == "unavailable"
        assert bt["ledger_pnl_unavailable_reason"] == "no_currency_fact"
        assert bt["currency"] is None and bt["realized_pnl"] is None and bt["unrealized_pnl"] is None and bt["pnl"] is None

    # 3b: 02:00 TWD obs + 04:00 USD obs (no top-level currency/pnl_at) must remain available TWD 95.
    twd_only_obs = copy.deepcopy(no_curr)
    twd_only_obs["quarter_equity_observations"][0]["currency"] = "TWD"
    twd_only_obs["quarter_equity_observations"].append(
        {
            "runtime_id": "rt-parity-1",
            "binding_id": "rb-parity-1",
            "status": "known",
            "valuation_method": "fill_cash_ledger_mark_to_market",
            "as_of": "2026-12-12T04:00:00Z",
            "initial_cash": 100_000.0,
            "equity": 100_095.0,
            "pnl": 95.0,
            "cash": 100_095.0,
            "fill_count": 1,
            "currency": "USD",
            "period_start_at": "2026-10-01T00:00:00Z",
        }
    )
    _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, twd_only_obs, snap=snap, book_record=book_record)
    pm_sum = pm12_resp["data"]["summary"]
    bt = readback["binding_telemetry"]
    assert pm_sum["ledger_pnl_status"] == "available" and pm_sum["currency"] == "TWD"
    assert pm_sum["realized_pnl"] == 95.0 and pm_sum["unrealized_pnl"] == 0.0 and pm_sum["total_pnl"] == 95.0
    assert ti["ledger_pnl_status"] == "available" and ti["currency"] == "TWD"
    assert ti["realized_pnl"] == 95.0 and ti["unrealized_pnl"] == 0.0 and ti["pnl"] == 95.0
    assert bt["ledger_pnl_status"] == "available" and bt["currency"] == "TWD"
    assert bt["realized_pnl"] == 95.0 and bt["unrealized_pnl"] == 0.0 and bt["pnl"] == 95.0


def test_review_r3_conflicting_currency_sources_and_expected_account_currency() -> None:
    """PR #9103 R3 Finding 4: reject conflicting raw/obs currency sources and expected account currency mismatch."""
    import copy
    from services.control_plane.bff.agora.interaction.provider import hydrate_persona_operating_context
    from services.control_plane.bff.agora.performance import service as perf

    snap = "2026-12-12T03:00:00Z"
    tenant_id = "tenant-parity"
    persona_id = "persona-parity"
    pool_id = "pool-parity"
    runtime_id = "rt-parity-1"
    binding_id = "rb-parity-1"

    base_binding = {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }
    base_book = {
        "tenant_id": tenant_id,
        "agora_user_id": "trader-parity",
        "servant_persona_id": persona_id,
        "capital_pool_id": pool_id,
        "persona_capital_binding_id": "pcb-parity",
        "runtime_binding_id": binding_id,
        "runtime_id": runtime_id,
        "starting_capital": {"amount": 100_000.0, "currency": "TWD"},
        "runtime_binding": base_binding,
    }

    # 4a: raw.currency=USD vs raw.pnl_currency=TWD and obs.currency=TWD
    raw_conflict = _build_real_ledger_summary(
        gross_realized=100.0, total_costs=5.0, rows=(), total_pnl=95.0, currency="TWD"
    )
    raw_conflict["currency"] = "USD"
    raw_conflict["pnl_currency"] = "TWD"

    # 4b: observation itself has currency=TWD vs pnl_currency=USD
    obs_self_conflict = _build_real_ledger_summary(
        gross_realized=100.0, total_costs=5.0, rows=(), total_pnl=95.0, currency="TWD"
    )
    obs_self_conflict["quarter_equity_observations"][0]["currency"] = "TWD"
    obs_self_conflict["quarter_equity_observations"][0]["pnl_currency"] = "USD"

    for bad_raw in (raw_conflict, obs_self_conflict):
        _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(
            base_binding, bad_raw, snap=snap, book_record=base_book
        )
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]
        assert pm_sum["ledger_pnl_status"] == "unavailable"
        assert pm_sum["currency"] is None and pm_sum["realized_pnl"] is None and pm_sum["unrealized_pnl"] is None and pm_sum["total_pnl"] is None
        assert pm_sum["ledger_pnl_unavailable_reason"] == "mixed_currency_without_fx"
        assert ti["ledger_pnl_status"] == "unavailable"
        assert ti["currency"] is None and ti["realized_pnl"] is None and ti["unrealized_pnl"] is None and ti["pnl"] is None
        assert ti["ledger_pnl_unavailable_reason"] == "mixed_currency_without_fx"
        assert bt["ledger_pnl_status"] == "unavailable"
        assert bt["currency"] is None and bt["realized_pnl"] is None and bt["unrealized_pnl"] is None and bt["pnl"] is None
        assert bt["ledger_pnl_unavailable_reason"] == "mixed_currency_without_fx"

    # 4c: account expected currency TWD (binding + pool + starting_capital) vs consistent USD telemetry
    usd_raw = _build_real_ledger_summary(
        gross_realized=100.0, total_costs=5.0, rows=(), total_pnl=95.0, currency="USD"
    )
    twd_binding = {**base_binding, "currency": "TWD"}
    twd_book = {**base_book, "runtime_binding": twd_binding}
    _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(
        twd_binding, usd_raw, snap=snap, book_record=twd_book
    )
    pm_sum = pm12_resp["data"]["summary"]
    bt = readback["binding_telemetry"]
    for label, res_pnl, res_curr, res_status, res_reason in (
        ("pm12", pm_sum["total_pnl"], pm_sum["currency"], pm_sum["ledger_pnl_status"], pm_sum["ledger_pnl_unavailable_reason"]),
        ("provider", ti["pnl"], ti["currency"], ti["ledger_pnl_status"], ti["ledger_pnl_unavailable_reason"]),
        ("readback", bt["pnl"], bt["currency"], bt["ledger_pnl_status"], bt["ledger_pnl_unavailable_reason"]),
    ):
        assert res_pnl is None, f"{label} leaked pnl={res_pnl}"
        assert res_curr is None, f"{label} leaked currency={res_curr}"
        assert res_status == "unavailable", f"{label} status={res_status}"
        assert res_reason == "currency_mismatch", f"{label} reason={res_reason}"

    # Pool-only expected currency TWD (no binding["currency"]) vs USD telemetry
    sources_pool_twd = {
        "tenant_id": tenant_id,
        "runtime_bindings": [base_binding],
        "plans_by_id": {},
        "bindings_by_id": {},
        "pools_by_id": {pool_id: {"name": "Parity Pool", "currency": "TWD"}},
        "personas_by_id": {persona_id: {"persona_id": persona_id, "tenant_id": tenant_id}},
        "telemetry_by_runtime_id": {runtime_id: copy.deepcopy(usd_raw)},
    }
    pm_pool_sum = perf.pm12_performance_attribution_response(
        period="latest",
        tenant_id=tenant_id,
        sources_fn=lambda _t: sources_pool_twd,
        utc_now=lambda: snap,
        dimensions=["runtime"],
        page_size=10,
        page_token=None,
    )["data"]["summary"]
    assert pm_pool_sum["ledger_pnl_status"] == "unavailable"
    assert pm_pool_sum["currency"] is None and pm_pool_sum["total_pnl"] is None
    assert pm_pool_sum["ledger_pnl_unavailable_reason"] == "currency_mismatch"

    class _PoolStore:
        def list_runtime_bindings(self):
            return [base_binding]

        def get_telemetry_summary(self, rid):
            return copy.deepcopy(usd_raw) if rid == runtime_id else None

        def get_capital_pool(self, pid):
            return {"pool_id": pool_id, "currency": "TWD"} if pid == pool_id else None

        def read_persona_operating_episodes(self, *_a, **_kw):
            return {"status": "empty", "episodes": [], "episode_count": 0, "open_episode_count": 0}

    ti_pool = hydrate_persona_operating_context(
        persona={"persona_id": persona_id, "tenant_id": tenant_id, "lifecycle_state": "paper_running"},
        read_store=_PoolStore(),
        tenant_id=tenant_id,
        captured_at=snap,
        evidence_cutoff=snap,
        authorization=None,
    )["telemetry_and_positions"]
    assert ti_pool["ledger_pnl_status"] == "unavailable"
    assert ti_pool["currency"] is None and ti_pool["pnl"] is None
    assert ti_pool["ledger_pnl_unavailable_reason"] == "currency_mismatch"


def test_review_r4_performance_telemetry_positions_scope_rejected_and_not_relabeled() -> None:
    """PR #9103 R4 Finding 1: performance_telemetry.positions must enforce scope and never relabel."""
    import copy
    from services.control_plane.bff.agora.performance import service as perf
    from services.telemetry.test_runtime_summary_ledger_book import ROW_2330

    snap = "2026-12-12T03:00:00Z"
    tenant_id = "tenant-parity"
    persona_id = "persona-parity"
    pool_id = "pool-parity"
    runtime_id = "rt-parity-1"
    binding_id = "rb-parity-1"
    binding = {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }
    base = _build_real_ledger_summary(
        gross_realized=0.0,
        total_costs=30.495,
        rows=(ROW_2330,),
        total_pnl=69.505,
        fill_count=1,
        mark_price=2150.0,
        cash=78_569.505,
    )
    valid_ledger = perf.read_agora_ledger_pnl_facts(
        base,
        expected_tenant_id=tenant_id,
        expected_runtime_id=runtime_id,
        expected_binding_id=binding_id,
        expected_capital_pool_id=pool_id,
        expected_persona_id=persona_id,
        snapshot_at=snap,
    )
    assert valid_ledger["available"] is True

    for field, bad_value, expected_reason in (
        ("tenant_id", "other", "account_tenant_mismatch"),
        ("runtime_binding_id", "another", "binding_mismatch"),
    ):
        mutated = copy.deepcopy(base)
        pos = copy.deepcopy(mutated["positions"][0])
        pos["unrealized_pnl"] = 777.0
        pos[field] = bad_value
        mutated["positions"] = []
        mutated["performance_telemetry"] = {"positions": [pos]}

        assert perf.resolve_ledger_position_pnl_detail(pos, valid_ledger) == (
            None,
            None,
            expected_reason,
            expected_reason,
        )

        _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, mutated, snap=snap)
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]

        assert pm_sum["ledger_pnl_status"] == "unavailable"
        assert pm_sum["ledger_pnl_unavailable_reason"] == expected_reason
        assert pm_sum["total_pnl"] is None
        assert pm_sum["realized_pnl"] is None
        assert pm_sum["unrealized_pnl"] is None

        assert ti["status"] == "unavailable"
        assert ti["positions"] is None
        assert ti["ledger_pnl_status"] == "unavailable"
        assert ti["ledger_pnl_unavailable_reason"] == expected_reason
        assert ti["pnl"] is None and ti["realized_pnl"] is None and ti["unrealized_pnl"] is None

        assert bt["available"] is False
        assert bt["ledger_pnl_status"] == "unavailable"
        assert bt["ledger_pnl_unavailable_reason"] == expected_reason
        assert bt["unavailable_reason"] == expected_reason
        assert bt["pnl"] is None and bt["realized_pnl"] is None and bt["unrealized_pnl"] is None
        assert readback["positions"] == []


def test_review_r4_readback_cross_checks_embedded_account_fields_and_pool_id_alias() -> None:
    """PR #9103 R4 Finding 2: cross-check embedded runtime_binding account fields and pool_id alias."""
    import copy

    snap = "2026-12-12T03:00:00Z"
    tenant_id = "tenant-parity"
    persona_id = "persona-parity"
    pool_id = "pool-parity"
    runtime_id = "rt-parity-1"
    binding_id = "rb-parity-1"
    base_binding = {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }
    flat_raw = _build_real_ledger_summary(
        gross_realized=100.0,
        total_costs=5.0,
        rows=(),
        total_pnl=95.0,
    )

    # Part A: outer provisioned_book matches telemetry, only embedded runtime_binding differs.
    for field, expected_reason in (
        ("tenant_id", "account_tenant_mismatch"),
        ("runtime_id", "account_runtime_mismatch"),
        ("capital_pool_id", "account_pool_mismatch"),
    ):
        book_record = {
            "tenant_id": tenant_id,
            "agora_user_id": "trader-parity",
            "servant_persona_id": persona_id,
            "capital_pool_id": pool_id,
            "persona_capital_binding_id": "pcb-parity",
            "runtime_binding_id": binding_id,
            "runtime_id": runtime_id,
            "starting_capital": {"amount": 100_000.0, "currency": "TWD"},
            "runtime_binding": {**base_binding, field: "other"},
        }
        _mgmt, _pm12, _ti, readback = _r2_run_all_readers(
            base_binding, copy.deepcopy(flat_raw), snap=snap, book_record=book_record
        )
        bt = readback["binding_telemetry"]
        assert bt["available"] is False, f"{field}: expected unavailable"
        assert bt["ledger_pnl_status"] == "unavailable", f"{field}: status={bt['ledger_pnl_status']}"
        assert bt["ledger_pnl_unavailable_reason"] == expected_reason, f"{field}: reason={bt['ledger_pnl_unavailable_reason']}"
        assert bt["unavailable_reason"] == expected_reason, f"{field}: unavailable_reason={bt['unavailable_reason']}"
        assert bt["realized_pnl"] is None and bt["unrealized_pnl"] is None and bt["pnl"] is None

    # Part B: pool_id="other" replaces capital_pool_id on active binding.
    pool_alias_binding = {k: v for k, v in base_binding.items() if k != "capital_pool_id"}
    pool_alias_binding["pool_id"] = "other"
    _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(
        pool_alias_binding, copy.deepcopy(flat_raw), snap=snap
    )
    pm_sum = pm12_resp["data"]["summary"]
    bt = readback["binding_telemetry"]

    assert pm_sum["ledger_pnl_status"] == "unavailable"
    assert pm_sum["ledger_pnl_unavailable_reason"] == "account_pool_mismatch"
    assert pm_sum["realized_pnl"] is None and pm_sum["unrealized_pnl"] is None and pm_sum["total_pnl"] is None

    assert ti["status"] == "unavailable"
    assert ti["ledger_pnl_status"] == "unavailable"
    assert ti["ledger_pnl_unavailable_reason"] == "account_pool_mismatch"
    assert ti["realized_pnl"] is None and ti["unrealized_pnl"] is None and ti["pnl"] is None

    assert bt["available"] is False
    assert bt["ledger_pnl_status"] == "unavailable"
    assert bt["ledger_pnl_unavailable_reason"] == "account_pool_mismatch"
    assert bt["unavailable_reason"] == "account_pool_mismatch"
    assert bt["realized_pnl"] is None and bt["unrealized_pnl"] is None and bt["pnl"] is None

    # Part B2: outer provisioned_book omits capital_pool_id; only embedded runtime_binding has pool_id="other".
    book_no_outer_pool = {
        "tenant_id": tenant_id,
        "agora_user_id": "trader-parity",
        "servant_persona_id": persona_id,
        "persona_capital_binding_id": "pcb-parity",
        "runtime_binding_id": binding_id,
        "runtime_id": runtime_id,
        "starting_capital": {"amount": 100_000.0, "currency": "TWD"},
        "runtime_binding": pool_alias_binding,
    }
    _mgmt2, _pm12_2, _ti2, rb2 = _r2_run_all_readers(
        pool_alias_binding, copy.deepcopy(flat_raw), snap=snap, book_record=book_no_outer_pool
    )
    bt2 = rb2["binding_telemetry"]
    assert bt2["available"] is False
    assert bt2["ledger_pnl_status"] == "unavailable"
    assert bt2["unavailable_reason"] in ("account_pool_mismatch", "telemetry_pool_mismatch")
    assert bt2["realized_pnl"] is None and bt2["unrealized_pnl"] is None and bt2["pnl"] is None


def test_review_r4_currency_scan_covers_account_facts_and_all_active_position_sources() -> None:
    """PR #9103 R4 Finding 3: currency scan must include account_facts.positions and all active sources."""
    import copy
    from services.telemetry.test_runtime_summary_ledger_book import ROW_2330

    snap = "2026-12-12T03:00:00Z"
    binding = {
        "runtime_id": "rt-parity-1",
        "runtime_binding_id": "rb-parity-1",
        "persona_id": "persona-parity",
        "capital_pool_id": "pool-parity",
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": "tenant-parity",
    }
    base = _build_real_ledger_summary(
        gross_realized=0.0,
        total_costs=30.495,
        rows=(ROW_2330,),
        total_pnl=69.505,
        fill_count=1,
        mark_price=2150.0,
        cash=78_569.505,
        currency="TWD",
    )

    # Part A: TWD ledger with only ledger_book.account_facts.positions[0].currency = "USD".
    af_usd = copy.deepcopy(base)
    af_usd["ledger_book"]["account_facts"]["positions"][0]["currency"] = "USD"
    _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, af_usd, snap=snap)
    pm_sum = pm12_resp["data"]["summary"]
    bt = readback["binding_telemetry"]

    for label, status, reason, curr, rp, up, tp in (
        ("pm12", pm_sum["ledger_pnl_status"], pm_sum["ledger_pnl_unavailable_reason"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
        ("provider", ti["ledger_pnl_status"], ti["ledger_pnl_unavailable_reason"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
        ("readback", bt["ledger_pnl_status"], bt["ledger_pnl_unavailable_reason"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
    ):
        assert status == "unavailable", f"{label}: status={status}"
        assert reason == "mixed_currency_without_fx", f"{label}: reason={reason}"
        assert curr is None, f"{label}: curr={curr}"
        assert rp is None and up is None and tp is None, f"{label}: leaked pnl=({rp}, {up}, {tp})"

    for row in pm_sum["instrument_breakdown"]:
        assert row["ledger_pnl_status"] == "unavailable"
        assert row["ledger_pnl_unavailable_reason"] == "mixed_currency_without_fx"
        assert row["realized_pnl"] is None and row["unrealized_pnl"] is None and row["total_pnl"] is None
    for pos in ti["positions"] or []:
        assert pos["pnl_status"] == "unavailable"
        assert pos["pnl_unavailable_reason"] == "mixed_currency_without_fx"
        assert pos["realized_pnl"] is None and pos["unrealized_pnl"] is None
    for pos in readback["positions"]:
        assert pos["pnl_status"] == "unavailable"
        assert pos["pnl_unavailable_reason"] == "mixed_currency_without_fx"
        assert pos["realized_pnl"] is None and pos["unrealized_pnl"] is None

    # Part B: top-level positions=[] with USD position in instrument_positions or performance_telemetry.positions.
    for container in ("instrument_positions", "performance_telemetry"):
        mutated = copy.deepcopy(base)
        usd_pos = copy.deepcopy(mutated["positions"][0])
        usd_pos["currency"] = "USD"
        usd_pos["mark_price"] = 2150.0
        usd_pos["unrealized_pnl"] = 777.0
        mutated["positions"] = []
        if container == "instrument_positions":
            mutated["instrument_positions"] = [usd_pos]
        else:
            mutated["performance_telemetry"] = {"positions": [usd_pos]}

        _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, mutated, snap=snap)
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]
        for label, status, reason, curr, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["ledger_pnl_unavailable_reason"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["ledger_pnl_unavailable_reason"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["ledger_pnl_unavailable_reason"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "unavailable", f"{container}/{label}: status={status}"
            assert reason == "mixed_currency_without_fx", f"{container}/{label}: reason={reason}"
            assert curr is None, f"{container}/{label}: curr={curr}"
            assert rp is None and up is None and tp is None, f"{container}/{label}: leaked pnl=({rp}, {up}, {tp})"

        for pos in readback["positions"]:
            assert pos["pnl_status"] == "unavailable", f"{container}: pos status={pos['pnl_status']}"
            assert pos["pnl_unavailable_reason"] == "mixed_currency_without_fx"
            assert pos["realized_pnl"] is None and pos["unrealized_pnl"] is None


def test_review_r5_same_timestamp_conflicting_pnl_snapshots_fail_closed_both_orders() -> None:
    """PR #9103 R5 Finding 1: same-timestamp conflicting pnl_snapshots fail closed in both arrival orders."""
    import copy
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_ledger_book import heartbeat

    snap = "2026-12-12T03:00:00Z"
    tenant_id = "tenant-parity"
    persona_id = "persona-parity"
    pool_id = "pool-parity"
    runtime_id = "rt-parity-1"
    binding_id = "rb-parity-1"
    binding = {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }

    def _project_two_snapshots(
        pnl_pair: tuple[float, float],
        *,
        event_ids: tuple[str, str] = ("pnl-snap-a", "pnl-snap-b"),
    ) -> dict:
        store = RuntimeSummaryProjectionStore(None)
        book_facts = {
            "initial_cash": 100_000.0,
            "cash": 100_095.0,
            "fill_count": 1,
            "ledger_revision": 5,
            "realized_pnl": 100.0,
            "total_costs": 5.0,
            "positions": [],
            "binding_lineage": [binding_id],
            "turnover_by_session": {"2026-12-12": 21_400.0},
            "unavailable_reason": None,
        }
        hb = heartbeat(book_facts, n=1, at="2026-12-12T02:00:00Z", binding=binding_id)
        hb.update(
            tenant_id=tenant_id,
            runtime_id=runtime_id,
            capital_pool_id=pool_id,
            persona_id=persona_id,
        )
        store.project_event(hb)
        for ev_id, pnl_val in zip(event_ids, pnl_pair):
            equity_val = 100_000.0 + pnl_val
            store.project_event(
                {
                    "event_id": ev_id,
                    "event_type": "pnl_snapshot",
                    "created_at": "2026-12-12T02:01:00Z",
                    "pnl_as_of": "2026-12-12T02:01:00Z",
                    "tenant_id": tenant_id,
                    "runtime_id": runtime_id,
                    "capital_pool_id": pool_id,
                    "persona_id": persona_id,
                    "binding_id": binding_id,
                    "deployment_stage": "paper",
                    "environment": "paper",
                    "metrics": {
                        "pnl": pnl_val,
                        "portfolio_value": equity_val,
                        "cash": equity_val,
                        "initial_cash": 100_000.0,
                        "fill_count": 1,
                        "pnl_currency": "TWD",
                        "pnl_period_start_at": "2026-10-01T00:00:00Z",
                        "valuation_mark_count": 0,
                    },
                    "metadata": {
                        "valuation_method": "fill_cash_ledger_mark_to_market",
                        "mark_refs": [],
                    },
                }
            )
        raw = copy.deepcopy(next(iter(store._summaries.values())))
        raw["persona_id"] = persona_id
        raw["runtime_binding_id"] = binding_id
        return raw

    # Conflicting same-timestamp observations must fail closed regardless of arrival order.
    for order_label, pair in (("95_then_900", (95.0, 900.0)), ("900_then_95", (900.0, 95.0))):
        raw = _project_two_snapshots(pair)
        obs_list = raw["quarter_equity_observations"]
        assert len(obs_list) == 2
        assert all(obs.get("status") == "known" for obs in obs_list)

        _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, raw, snap=snap)
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]
        for reader_label, status, reason, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["ledger_pnl_unavailable_reason"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["ledger_pnl_unavailable_reason"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["ledger_pnl_unavailable_reason"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "unavailable", f"{order_label}/{reader_label}: status={status}"
            assert reason == "conflicting_valuation_observation", f"{order_label}/{reader_label}: reason={reason}"
            assert rp is None and up is None and tp is None, f"{order_label}/{reader_label}: leaked pnl=({rp}, {up}, {tp})"
        assert bt["unavailable_reason"] == "conflicting_valuation_observation"

    # Equal replay (via projection store) must stay available.
    replay_raw = _project_two_snapshots((95.0, 95.0), event_ids=("pnl-rep-1", "pnl-rep-2"))
    _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, replay_raw, snap=snap)
    pm_sum = pm12_resp["data"]["summary"]
    bt = readback["binding_telemetry"]
    assert pm_sum["ledger_pnl_status"] == "available"
    assert pm_sum["realized_pnl"] == 95.0 and pm_sum["unrealized_pnl"] == 0.0 and pm_sum["total_pnl"] == 95.0
    assert ti["ledger_pnl_status"] == "available"
    assert ti["realized_pnl"] == 95.0 and ti["unrealized_pnl"] == 0.0 and ti["pnl"] == 95.0
    assert bt["ledger_pnl_status"] == "available"
    assert bt["realized_pnl"] == 95.0 and bt["unrealized_pnl"] == 0.0 and bt["pnl"] == 95.0

    # Equal replay differing only in event_id and mark source_ref provenance must collapse cleanly.
    mark_replay = _build_real_ledger_summary(
        gross_realized=100.0, total_costs=5.0, rows=(), total_pnl=95.0, event_time="2026-12-12T02:01:00Z"
    )
    mark_replay["quarter_equity_observations"] = [
        {
            "runtime_id": runtime_id,
            "binding_id": binding_id,
            "event_id": "ev-prov-1",
            "status": "known",
            "valuation_method": "fill_cash_ledger_mark_to_market",
            "as_of": "2026-12-12T02:01:00Z",
            "initial_cash": 100_000.0,
            "equity": 100_095.0,
            "pnl": 95.0,
            "fill_count": 1,
            "currency": "TWD",
            "period_start_at": "2026-10-01T00:00:00Z",
            "mark_refs": [
                {
                    "symbol": "2330.TW",
                    "price": 1000.0,
                    "quote_currency": "TWD",
                    "as_of": "2026-12-12T02:01:00Z",
                    "source_ref": "bars:src-a",
                }
            ],
        },
        {
            "runtime_id": runtime_id,
            "binding_id": binding_id,
            "event_id": "ev-prov-2",
            "status": "known",
            "valuation_method": "fill_cash_ledger_mark_to_market",
            "as_of": "2026-12-12T02:01:00Z",
            "initial_cash": 100_000.0,
            "equity": 100_095.0,
            "pnl": 95.0,
            "fill_count": 1,
            "currency": "TWD",
            "period_start_at": "2026-10-01T00:00:00Z",
            "mark_refs": [
                {
                    "symbol": "2330.TW",
                    "price": 1000.0,
                    "quote_currency": "TWD",
                    "as_of": "2026-12-12T02:01:00Z",
                    "source_ref": "bars:src-b",
                }
            ],
        },
    ]
    _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, mark_replay, snap=snap)
    pm_sum = pm12_resp["data"]["summary"]
    bt = readback["binding_telemetry"]
    assert pm_sum["ledger_pnl_status"] == "available" and pm_sum["total_pnl"] == 95.0
    assert ti["ledger_pnl_status"] == "available" and ti["pnl"] == 95.0
    assert bt["ledger_pnl_status"] == "available" and bt["pnl"] == 95.0

    # Legitimate lineage: forward binding rb-parity-2 with lineage (rb-parity-1, rb-parity-2).
    binding_v2 = {**binding, "runtime_binding_id": "rb-parity-2"}
    lineage_two_obs = _build_real_ledger_summary(
        binding_id="rb-parity-2",
        binding_lineage=("rb-parity-1", "rb-parity-2"),
        gross_realized=100.0,
        total_costs=5.0,
        rows=(),
        total_pnl=95.0,
        event_time="2026-12-12T02:01:00Z",
    )
    lineage_two_obs["quarter_equity_observations"].insert(
        0,
        {
            "runtime_id": runtime_id,
            "binding_id": "rb-parity-1",
            "status": "known",
            "valuation_method": "fill_cash_ledger_mark_to_market",
            "as_of": "2026-12-12T02:00:00Z",
            "initial_cash": 100_000.0,
            "equity": 100_050.0,
            "pnl": 50.0,
            "fill_count": 1,
            "currency": "TWD",
            "period_start_at": "2026-10-01T00:00:00Z",
        },
    )
    _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding_v2, lineage_two_obs, snap=snap)
    pm_sum = pm12_resp["data"]["summary"]
    bt = readback["binding_telemetry"]
    assert pm_sum["ledger_pnl_status"] == "available"
    assert pm_sum["realized_pnl"] == 95.0 and pm_sum["unrealized_pnl"] == 0.0 and pm_sum["total_pnl"] == 95.0
    assert ti["ledger_pnl_status"] == "available"
    assert ti["realized_pnl"] == 95.0 and ti["unrealized_pnl"] == 0.0 and ti["pnl"] == 95.0
    assert bt["ledger_pnl_status"] == "available"
    assert bt["realized_pnl"] == 95.0 and bt["unrealized_pnl"] == 0.0 and bt["pnl"] == 95.0

    # Carried-forward single rb-parity-1 observation on rb-parity-2 lineage.
    lineage_carried = _build_real_ledger_summary(
        binding_id="rb-parity-2",
        binding_lineage=("rb-parity-1", "rb-parity-2"),
        gross_realized=100.0,
        total_costs=5.0,
        rows=(),
        total_pnl=95.0,
        event_time="2026-12-12T02:00:00Z",
    )
    lineage_carried["quarter_equity_observations"][0]["binding_id"] = "rb-parity-1"
    _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding_v2, lineage_carried, snap=snap)
    pm_sum = pm12_resp["data"]["summary"]
    bt = readback["binding_telemetry"]
    assert pm_sum["ledger_pnl_status"] == "available"
    assert pm_sum["realized_pnl"] == 95.0 and pm_sum["unrealized_pnl"] == 0.0 and pm_sum["total_pnl"] == 95.0
    assert ti["ledger_pnl_status"] == "available"
    assert ti["realized_pnl"] == 95.0 and ti["unrealized_pnl"] == 0.0 and ti["pnl"] == 95.0
    assert bt["ledger_pnl_status"] == "available"
    assert bt["realized_pnl"] == 95.0 and bt["unrealized_pnl"] == 0.0 and bt["pnl"] == 95.0


def test_review_r5_external_observations_never_supply_currency_or_pnl() -> None:
    """PR #9103 R5 Finding 2: foreign runtime/tenant/pool/lineage observations never supply currency or PnL."""
    import copy

    snap = "2026-12-12T03:00:00Z"
    tenant_id = "tenant-parity"
    persona_id = "persona-parity"
    pool_id = "pool-parity"
    runtime_id = "rt-parity-1"
    binding_id = "rb-parity-1"
    binding = {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }
    base_twd = _build_real_ledger_summary(
        gross_realized=100.0,
        total_costs=5.0,
        rows=(),
        total_pnl=95.0,
        currency="TWD",
        event_time="2026-12-12T02:00:00Z",
    )
    base_no_curr = _build_real_ledger_summary(
        gross_realized=100.0,
        total_costs=5.0,
        rows=(),
        total_pnl=95.0,
        currency=None,
        event_time="2026-12-12T02:00:00Z",
    )

    def _obs(**overrides):
        obs = {
            "runtime_id": runtime_id,
            "binding_id": binding_id,
            "status": "known",
            "valuation_method": "fill_cash_ledger_mark_to_market",
            "as_of": "2026-12-12T02:00:00Z",
            "initial_cash": 100_000.0,
            "equity": 100_095.0,
            "pnl": 95.0,
            "fill_count": 1,
            "currency": "TWD",
            "period_start_at": "2026-10-01T00:00:00Z",
        }
        obs.update(overrides)
        return obs

    # 2a: currency=None baseline + same-time same-binding rt-other TWD obs must stay no_currency_fact.
    no_curr_plus_rt_other = copy.deepcopy(base_no_curr)
    no_curr_plus_rt_other["quarter_equity_observations"].append(
        _obs(runtime_id="rt-other", currency="TWD")
    )
    _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, no_curr_plus_rt_other, snap=snap)
    pm_sum = pm12_resp["data"]["summary"]
    bt = readback["binding_telemetry"]
    for label, status, reason, curr, rp, up, tp in (
        ("pm12", pm_sum["ledger_pnl_status"], pm_sum["ledger_pnl_unavailable_reason"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
        ("provider", ti["ledger_pnl_status"], ti["ledger_pnl_unavailable_reason"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
        ("readback", bt["ledger_pnl_status"], bt["ledger_pnl_unavailable_reason"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
    ):
        assert status == "unavailable", f"2a/{label}: status={status}"
        assert reason == "no_currency_fact", f"2a/{label}: reason={reason}"
        assert curr is None, f"2a/{label}: curr={curr}"
        assert rp is None and up is None and tp is None, f"2a/{label}: leaked pnl=({rp}, {up}, {tp})"

    # 2b: TWD baseline + same-time same-binding rt-other USD obs must stay available TWD 95.0.
    twd_plus_rt_other_usd = copy.deepcopy(base_twd)
    twd_plus_rt_other_usd["quarter_equity_observations"].append(
        _obs(runtime_id="rt-other", currency="USD")
    )
    _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, twd_plus_rt_other_usd, snap=snap)
    pm_sum = pm12_resp["data"]["summary"]
    bt = readback["binding_telemetry"]
    for label, status, curr, rp, up, tp in (
        ("pm12", pm_sum["ledger_pnl_status"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
        ("provider", ti["ledger_pnl_status"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
        ("readback", bt["ledger_pnl_status"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
    ):
        assert status == "available", f"2b/{label}: status={status}"
        assert curr == "TWD", f"2b/{label}: curr={curr}"
        assert rp == 95.0 and up == 0.0 and tp == 95.0, f"2b/{label}: pnl=({rp}, {up}, {tp})"

    # 2c: baseline obs tenant_id="other" or capital_pool_id="other" with pnl=900 / equity=100900.
    for field in ("tenant_id", "capital_pool_id"):
        only_foreign = copy.deepcopy(base_twd)
        only_foreign["quarter_equity_observations"][0].update(
            {field: "other", "pnl": 900.0, "equity": 100_900.0}
        )
        only_foreign.pop("pnl", None)
        _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, only_foreign, snap=snap)
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]
        for label, status, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "unavailable", f"2c-only/{field}/{label}: status={status}"
            assert up is None and tp is None, f"2c-only/{field}/{label}: leaked ({up}, {tp})"

        with_foreign = copy.deepcopy(base_twd)
        with_foreign["quarter_equity_observations"].append(
            _obs(as_of="2026-12-12T02:05:00Z", pnl=900.0, equity=100_900.0, **{field: "other"})
        )
        _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, with_foreign, snap=snap)
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]
        for label, status, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "available", f"2c-append/{field}/{label}: status={status}"
            assert rp == 95.0 and up == 0.0 and tp == 95.0, f"2c-append/{field}/{label}: ({rp}, {up}, {tp})"

    # 2d: ledger binding_lineage=["rb-parity-1"] while summary paper_account_lineage_binding_ids adds "rb-other".
    only_rb_other = copy.deepcopy(base_twd)
    only_rb_other["paper_account_lineage_binding_ids"] = ["rb-parity-1", "rb-other"]
    only_rb_other["quarter_equity_observations"] = [
        _obs(binding_id="rb-other", pnl=900.0, equity=100_900.0)
    ]
    only_rb_other.pop("pnl", None)
    _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, only_rb_other, snap=snap)
    pm_sum = pm12_resp["data"]["summary"]
    bt = readback["binding_telemetry"]
    for label, status, up, tp in (
        ("pm12", pm_sum["ledger_pnl_status"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
        ("provider", ti["ledger_pnl_status"], ti["unrealized_pnl"], ti["pnl"]),
        ("readback", bt["ledger_pnl_status"], bt["unrealized_pnl"], bt["pnl"]),
    ):
        assert status == "unavailable", f"2d-only/{label}: status={status}"
        assert up is None and tp is None, f"2d-only/{label}: leaked ({up}, {tp})"

    append_rb_other = copy.deepcopy(base_twd)
    append_rb_other["paper_account_lineage_binding_ids"] = ["rb-parity-1", "rb-other"]
    append_rb_other["quarter_equity_observations"].append(
        _obs(binding_id="rb-other", as_of="2026-12-12T02:05:00Z", pnl=900.0, equity=100_900.0)
    )
    _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, append_rb_other, snap=snap)
    pm_sum = pm12_resp["data"]["summary"]
    bt = readback["binding_telemetry"]
    for label, status, rp, up, tp in (
        ("pm12", pm_sum["ledger_pnl_status"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
        ("provider", ti["ledger_pnl_status"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
        ("readback", bt["ledger_pnl_status"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
    ):
        assert status == "available", f"2d-append/{label}: status={status}"
        assert rp == 95.0 and up == 0.0 and tp == 95.0, f"2d-append/{label}: ({rp}, {up}, {tp})"


def test_review_r5_binding_metadata_explicit_identity_conflicts_fail_closed_all_readers() -> None:
    """PR #9103 R5 Finding 3: explicit metadata binding/runtime/persona conflicts fail closed in all 3 readers."""
    import copy

    snap = "2026-12-12T03:00:00Z"
    base_binding = {
        "runtime_id": "rt-parity-1",
        "runtime_binding_id": "rb-parity-1",
        "persona_id": "persona-parity",
        "capital_pool_id": "pool-parity",
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": "tenant-parity",
    }
    flat_raw = _build_real_ledger_summary(
        gross_realized=100.0,
        total_costs=5.0,
        rows=(),
        total_pnl=95.0,
    )

    for meta_key, expected_reason in (
        ("runtime_binding_id", "binding_mismatch"),
        ("binding_id", "binding_mismatch"),
        ("runtime_id", "account_runtime_mismatch"),
        ("persona_id", "account_persona_mismatch"),
    ):
        mutated_binding = {**base_binding, "metadata": {meta_key: "other"}}
        _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(
            mutated_binding, copy.deepcopy(flat_raw), snap=snap
        )
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]

        assert pm_sum["ledger_pnl_status"] == "unavailable", f"{meta_key}/pm12: status={pm_sum['ledger_pnl_status']}"
        assert pm_sum["ledger_pnl_unavailable_reason"] == expected_reason, f"{meta_key}/pm12: reason={pm_sum['ledger_pnl_unavailable_reason']}"
        assert pm_sum["realized_pnl"] is None and pm_sum["unrealized_pnl"] is None and pm_sum["total_pnl"] is None

        assert ti["status"] == "unavailable", f"{meta_key}/provider: status={ti['status']}"
        assert ti["ledger_pnl_status"] == "unavailable", f"{meta_key}/provider: ledger_status={ti['ledger_pnl_status']}"
        assert ti["ledger_pnl_unavailable_reason"] == expected_reason, f"{meta_key}/provider: reason={ti['ledger_pnl_unavailable_reason']}"
        assert ti["realized_pnl"] is None and ti["unrealized_pnl"] is None and ti["pnl"] is None

        assert bt["available"] is False, f"{meta_key}/readback: available={bt['available']}"
        assert bt["ledger_pnl_status"] == "unavailable", f"{meta_key}/readback: status={bt['ledger_pnl_status']}"
        assert bt["ledger_pnl_unavailable_reason"] == expected_reason, f"{meta_key}/readback: reason={bt['ledger_pnl_unavailable_reason']}"
        assert bt["unavailable_reason"] == expected_reason, f"{meta_key}/readback: unavailable_reason={bt['unavailable_reason']}"
        assert bt["realized_pnl"] is None and bt["unrealized_pnl"] is None and bt["pnl"] is None


def test_review_r6_marks_currency_respects_scope_and_cutoff() -> None:
    """PR #9103 R6 Finding 1: marks currency respects account scope and snapshot_at cutoff before delegation."""
    import copy
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_ledger_book import heartbeat

    snap = "2026-12-12T03:00:00Z"
    tenant_id = "tenant-parity"
    persona_id = "persona-parity"
    pool_id = "pool-parity"
    runtime_id = "rt-parity-1"
    binding_id = "rb-parity-1"
    binding = {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }

    def _project_base(
        *,
        pnl_currency: str | None = None,
        extra_0400_mark_currency: str | None = None,
    ) -> dict:
        store = RuntimeSummaryProjectionStore(None)
        book_facts = {
            "initial_cash": 100_000.0,
            "cash": 100_095.0,
            "fill_count": 1,
            "ledger_revision": 5,
            "realized_pnl": 100.0,
            "total_costs": 5.0,
            "positions": [],
            "binding_lineage": [binding_id],
            "turnover_by_session": {"2026-12-12": 21_400.0},
            "unavailable_reason": None,
        }
        hb = heartbeat(book_facts, n=1, at="2026-12-12T02:00:00Z", binding=binding_id)
        hb.update(
            tenant_id=tenant_id,
            runtime_id=runtime_id,
            capital_pool_id=pool_id,
            persona_id=persona_id,
        )
        store.project_event(hb)
        metrics_0201: dict = {
            "pnl": 95.0,
            "portfolio_value": 100_095.0,
            "cash": 100_095.0,
            "initial_cash": 100_000.0,
            "fill_count": 1,
            "pnl_period_start_at": "2026-10-01T00:00:00Z",
            "valuation_mark_count": 0,
        }
        if pnl_currency is not None:
            metrics_0201["pnl_currency"] = pnl_currency
        store.project_event(
            {
                "event_id": "pnl-r6-0201",
                "event_type": "pnl_snapshot",
                "created_at": "2026-12-12T02:01:00Z",
                "pnl_as_of": "2026-12-12T02:01:00Z",
                "tenant_id": tenant_id,
                "runtime_id": runtime_id,
                "capital_pool_id": pool_id,
                "persona_id": persona_id,
                "binding_id": binding_id,
                "deployment_stage": "paper",
                "environment": "paper",
                "metrics": metrics_0201,
                "metadata": {
                    "valuation_method": "fill_cash_ledger_mark_to_market",
                    "mark_refs": [],
                },
            }
        )
        if extra_0400_mark_currency is not None:
            store.project_event(
                {
                    "event_id": "pnl-r6-0400",
                    "event_type": "pnl_snapshot",
                    "created_at": "2026-12-12T04:00:00Z",
                    "pnl_as_of": "2026-12-12T04:00:00Z",
                    "tenant_id": tenant_id,
                    "runtime_id": runtime_id,
                    "capital_pool_id": pool_id,
                    "persona_id": persona_id,
                    "binding_id": binding_id,
                    "deployment_stage": "paper",
                    "environment": "paper",
                    "metrics": {
                        "pnl": 95.0,
                        "portfolio_value": 100_095.0,
                        "cash": 100_095.0,
                        "initial_cash": 100_000.0,
                        "fill_count": 1,
                        "pnl_period_start_at": "2026-10-01T00:00:00Z",
                        "valuation_mark_count": 1,
                    },
                    "metadata": {
                        "valuation_method": "fill_cash_ledger_mark_to_market",
                        "mark_refs": [
                            {
                                "symbol": "ABC",
                                "price": 123.0,
                                "as_of": "2026-12-12T04:00:00Z",
                                "source_ref": "bars:abc-0400",
                                "quote_currency": extra_0400_mark_currency,
                            }
                        ],
                    },
                }
            )
        raw = copy.deepcopy(next(iter(store._summaries.values())))
        raw["persona_id"] = persona_id
        raw["runtime_binding_id"] = binding_id
        return raw

    def _assert_all_no_currency(case_label: str, raw: dict) -> None:
        _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, raw, snap=snap)
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]
        for reader_label, status, reason, curr, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["ledger_pnl_unavailable_reason"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["ledger_pnl_unavailable_reason"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["ledger_pnl_unavailable_reason"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "unavailable", f"{case_label}/{reader_label}: status={status}"
            assert reason == "no_currency_fact", f"{case_label}/{reader_label}: reason={reason}"
            assert curr is None, f"{case_label}/{reader_label}: curr={curr}"
            assert rp is None and up is None and tp is None, f"{case_label}/{reader_label}: leaked pnl=({rp}, {up}, {tp})"

    def _assert_all_twd_available(case_label: str, raw: dict) -> None:
        _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, raw, snap=snap)
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]
        for reader_label, status, curr, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "available", f"{case_label}/{reader_label}: status={status}"
            assert curr == "TWD", f"{case_label}/{reader_label}: curr={curr}"
            assert rp == 95.0 and up == 0.0 and tp == 95.0, f"{case_label}/{reader_label}: pnl=({rp}, {up}, {tp})"

    # 1a: future 04:00Z mark must not supply TWD at 03:00Z cutoff.
    future_mark_raw = _project_base(pnl_currency=None, extra_0400_mark_currency="TWD")
    assert future_mark_raw["_marks_by_symbol"]["ABC"]["quote_currency"] == "TWD"
    _assert_all_no_currency("1a_future_mark", future_mark_raw)

    # 1b: foreign-scope same-binding mark must not supply TWD.
    no_curr_raw = _project_base(pnl_currency=None)
    for foreign_field, foreign_val in (("tenant_id", "other"), ("runtime_id", "rt-other")):
        foreign_mark_raw = copy.deepcopy(no_curr_raw)
        foreign_mark_raw["_marks_by_symbol"] = {
            "ABC": {
                "price": 123.0,
                "as_of": "2026-12-12T02:01:00Z",
                "source_ref": "bars:abc-0201",
                "binding_id": binding_id,
                "quote_currency": "TWD",
                foreign_field: foreign_val,
            }
        }
        _assert_all_no_currency(f"1b_foreign_{foreign_field}", foreign_mark_raw)

    # 1c: foreign-scope or post-cutoff USD mark must not poison valid TWD to mixed.
    twd_raw = _project_base(pnl_currency="TWD")
    for foreign_field, foreign_val in (("tenant_id", "other"), ("runtime_id", "rt-other")):
        foreign_usd_raw = copy.deepcopy(twd_raw)
        foreign_usd_raw["_marks_by_symbol"] = {
            "ABC": {
                "price": 123.0,
                "as_of": "2026-12-12T02:01:00Z",
                "source_ref": "bars:abc-usd",
                "binding_id": binding_id,
                "quote_currency": "USD",
                foreign_field: foreign_val,
            }
        }
        _assert_all_twd_available(f"1c_foreign_usd_{foreign_field}", foreign_usd_raw)

    future_usd_raw = _project_base(pnl_currency="TWD", extra_0400_mark_currency="USD")
    assert future_usd_raw["_marks_by_symbol"]["ABC"]["quote_currency"] == "USD"
    _assert_all_twd_available("1c_future_usd_mark", future_usd_raw)

    # 1d: positive control with in-scope pre-cutoff TWD mark.
    in_scope_raw = copy.deepcopy(no_curr_raw)
    in_scope_raw["_marks_by_symbol"] = {
        "ABC": {
            "price": 123.0,
            "as_of": "2026-12-12T02:01:00Z",
            "source_ref": "bars:abc-0201",
            "binding_id": binding_id,
            "tenant_id": tenant_id,
            "runtime_id": runtime_id,
            "quote_currency": "TWD",
        }
    }
    _assert_all_twd_available("1d_in_scope_control", in_scope_raw)


def test_review_r6_mark_refs_mixed_currency_presence_orderable_both_orders() -> None:
    """PR #9103 R6 Finding 2: _agora_mark_valuation_identity uses fully orderable keys for mixed currency presence."""
    import copy
    from services.control_plane.bff.agora.performance import service as perf
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_ledger_book import heartbeat

    snap = "2026-12-12T03:00:00Z"
    tenant_id = "tenant-parity"
    persona_id = "persona-parity"
    pool_id = "pool-parity"
    runtime_id = "rt-parity-1"
    binding_id = "rb-parity-1"
    binding = {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }
    mark_with_curr = {
        "symbol": "ABC",
        "price": 123.0,
        "as_of": "2026-12-12T02:00:00Z",
        "source_ref": "bars:src-a",
        "quote_currency": "TWD",
    }
    mark_no_curr = {
        "symbol": "ABC",
        "price": 123.0,
        "as_of": "2026-12-12T02:00:00Z",
        "source_ref": "bars:src-b",
    }

    id_a = perf._agora_mark_valuation_identity([mark_with_curr, mark_no_curr])
    id_b = perf._agora_mark_valuation_identity([mark_no_curr, mark_with_curr])
    assert id_a == id_b

    def _project_with_orders(orders: list[list[dict]]) -> dict:
        store = RuntimeSummaryProjectionStore(None)
        book_facts = {
            "initial_cash": 100_000.0,
            "cash": 100_095.0,
            "fill_count": 1,
            "ledger_revision": 5,
            "realized_pnl": 100.0,
            "total_costs": 5.0,
            "positions": [],
            "binding_lineage": [binding_id],
            "turnover_by_session": {"2026-12-12": 21_400.0},
            "unavailable_reason": None,
        }
        hb = heartbeat(book_facts, n=1, at="2026-12-12T02:00:00Z", binding=binding_id)
        hb.update(
            tenant_id=tenant_id,
            runtime_id=runtime_id,
            capital_pool_id=pool_id,
            persona_id=persona_id,
        )
        store.project_event(hb)
        for idx, mark_refs in enumerate(orders):
            store.project_event(
                {
                    "event_id": f"pnl-r6-ord-{idx}",
                    "event_type": "pnl_snapshot",
                    "created_at": "2026-12-12T02:01:00Z",
                    "pnl_as_of": "2026-12-12T02:01:00Z",
                    "tenant_id": tenant_id,
                    "runtime_id": runtime_id,
                    "capital_pool_id": pool_id,
                    "persona_id": persona_id,
                    "binding_id": binding_id,
                    "deployment_stage": "paper",
                    "environment": "paper",
                    "metrics": {
                        "pnl": 95.0,
                        "portfolio_value": 100_095.0,
                        "cash": 100_095.0,
                        "initial_cash": 100_000.0,
                        "fill_count": 1,
                        "pnl_period_start_at": "2026-10-01T00:00:00Z",
                        "valuation_mark_count": len(mark_refs),
                    },
                    "metadata": {
                        "valuation_method": "fill_cash_ledger_mark_to_market",
                        "mark_refs": copy.deepcopy(mark_refs),
                    },
                }
            )
        raw = copy.deepcopy(next(iter(store._summaries.values())))
        raw["persona_id"] = persona_id
        raw["runtime_binding_id"] = binding_id
        return raw

    results = []
    for label, orders in (
        ("curr_first", [[mark_with_curr, mark_no_curr]]),
        ("none_first", [[mark_no_curr, mark_with_curr]]),
        ("both_replayed", [[mark_with_curr, mark_no_curr], [mark_no_curr, mark_with_curr]]),
    ):
        raw = _project_with_orders(orders)
        _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, raw, snap=snap)
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]
        summary_tuple = (
            (pm_sum["ledger_pnl_status"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            (ti["ledger_pnl_status"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            (bt["ledger_pnl_status"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        )
        assert summary_tuple == (
            ("available", "TWD", 95.0, 0.0, 95.0),
            ("available", "TWD", 95.0, 0.0, 95.0),
            ("available", "TWD", 95.0, 0.0, 95.0),
        ), f"{label}: unexpected={summary_tuple}"
        results.append(summary_tuple)
    assert results[0] == results[1] == results[2]


def test_review_r6_stale_valuation_incompatible_fill_count_rejected() -> None:
    """PR #9103 R6 Finding 3: reject stale/incompatible valuation fill_count without raw.pnl backfill."""
    import copy
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_ledger_book import heartbeat

    snap = "2026-12-12T03:00:00Z"
    tenant_id = "tenant-parity"
    persona_id = "persona-parity"
    pool_id = "pool-parity"
    runtime_id = "rt-parity-1"
    binding_id = "rb-parity-1"
    binding = {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }

    def _project_book(store: RuntimeSummaryProjectionStore, *, n: int, rev: int, fill_count: int, realized: float, costs: float, at: str) -> None:
        net = realized - costs
        hb = heartbeat(
            {
                "initial_cash": 100_000.0,
                "cash": 100_000.0 + net,
                "fill_count": fill_count,
                "ledger_revision": rev,
                "realized_pnl": realized,
                "total_costs": costs,
                "positions": [],
                "binding_lineage": [binding_id],
                "turnover_by_session": {"2026-12-12": 21_400.0},
                "unavailable_reason": None,
            },
            n=n,
            at=at,
            binding=binding_id,
        )
        hb.update(
            tenant_id=tenant_id,
            runtime_id=runtime_id,
            capital_pool_id=pool_id,
            persona_id=persona_id,
        )
        store.project_event(hb)

    def _project_pnl(store: RuntimeSummaryProjectionStore, *, ev_id: str, pnl: float, fill_count: int, at: str) -> None:
        eq = 100_000.0 + pnl
        store.project_event(
            {
                "event_id": ev_id,
                "event_type": "pnl_snapshot",
                "created_at": at,
                "pnl_as_of": at,
                "tenant_id": tenant_id,
                "runtime_id": runtime_id,
                "capital_pool_id": pool_id,
                "persona_id": persona_id,
                "binding_id": binding_id,
                "deployment_stage": "paper",
                "environment": "paper",
                "metrics": {
                    "pnl": pnl,
                    "portfolio_value": eq,
                    "cash": eq,
                    "initial_cash": 100_000.0,
                    "fill_count": fill_count,
                    "pnl_currency": "TWD",
                    "pnl_period_start_at": "2026-10-01T00:00:00Z",
                    "valuation_mark_count": 0,
                },
                "metadata": {
                    "valuation_method": "fill_cash_ledger_mark_to_market",
                    "mark_refs": [],
                },
            }
        )

    store = RuntimeSummaryProjectionStore(None)
    _project_book(store, n=1, rev=5, fill_count=2, realized=100.0, costs=5.0, at="2026-12-12T02:00:00Z")
    _project_pnl(store, ev_id="pnl-r6-0201", pnl=95.0, fill_count=2, at="2026-12-12T02:01:00Z")
    _project_book(store, n=2, rev=6, fill_count=4, realized=200.0, costs=5.0, at="2026-12-12T02:02:00Z")

    raw_stale = copy.deepcopy(next(iter(store._summaries.values())))
    raw_stale["persona_id"] = persona_id
    raw_stale["runtime_binding_id"] = binding_id
    assert raw_stale["pnl"] == 95.0
    assert raw_stale["ledger_book"]["account_facts"]["fill_count"] == 4

    def _assert_rejected(label: str, raw: dict) -> None:
        mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, raw, snap=snap)
        assert mgmt["currency"] == "TWD"
        assert mgmt["realized_pnl"] == 195.0
        assert mgmt["unrealized_pnl"] is None and mgmt["pnl"] is None
        assert mgmt["unavailable_reasons"]["pnl"] == "ledger_valuation_fill_count_mismatch"
        assert mgmt["unavailable_reasons"]["unrealized_pnl"] == "ledger_valuation_fill_count_mismatch"
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]
        for reader_label, status, reason, curr, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["ledger_pnl_unavailable_reason"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["ledger_pnl_unavailable_reason"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["ledger_pnl_unavailable_reason"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "unavailable", f"{label}/{reader_label}: status={status}"
            assert reason == "ledger_valuation_fill_count_mismatch", f"{label}/{reader_label}: reason={reason}"
            assert curr == "TWD", f"{label}/{reader_label}: curr={curr}"
            assert rp == 195.0, f"{label}/{reader_label}: realized_pnl={rp}"
            assert up is None and tp is None, f"{label}/{reader_label}: leaked up/tp=({up}, {tp})"
        assert bt["unavailable_reason"] == "ledger_valuation_fill_count_mismatch"
        assert bt["cash"] == 100_195.0
        assert bt["equity"] is None

    _assert_rejected("stale_obs_count_2_vs_book_4", raw_stale)

    # Reverse mismatch (obs fill_count=6 vs book fill_count=4) must also fail closed.
    raw_ahead = copy.deepcopy(raw_stale)
    raw_ahead["quarter_equity_observations"][0]["fill_count"] = 6
    _assert_rejected("obs_count_6_vs_book_4", raw_ahead)

    # Control: matching 02:03Z fill_count=4 pnl=195 returns available across all 3 Agora readers and Management.
    _project_pnl(store, ev_id="pnl-r6-0203", pnl=195.0, fill_count=4, at="2026-12-12T02:03:00Z")
    raw_ok = copy.deepcopy(next(iter(store._summaries.values())))
    raw_ok["persona_id"] = persona_id
    raw_ok["runtime_binding_id"] = binding_id
    mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, raw_ok, snap=snap)
    pm_sum = pm12_resp["data"]["summary"]
    bt = readback["binding_telemetry"]
    assert mgmt["currency"] == "TWD" and mgmt["realized_pnl"] == 195.0 and mgmt["unrealized_pnl"] == 0.0 and mgmt["pnl"] == 195.0
    for reader_label, status, curr, rp, up, tp in (
        ("pm12", pm_sum["ledger_pnl_status"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
        ("provider", ti["ledger_pnl_status"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
        ("readback", bt["ledger_pnl_status"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
    ):
        assert status == "available", f"control/{reader_label}: status={status}"
        assert curr == "TWD", f"control/{reader_label}: curr={curr}"
        assert rp == 195.0 and up == 0.0 and tp == 195.0, f"control/{reader_label}: ({rp}, {up}, {tp})"
    assert bt["equity"] == 100_195.0
    assert bt["cash"] == 100_195.0


def test_review_r7_rejected_valuation_suppresses_raw_pnl_fallback_and_recovers() -> None:
    """PR #9103 R7 Finding 1: rejected pnl_snapshot suppresses raw.pnl fallback and recovers on valid snapshot."""
    import copy
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_ledger_book import heartbeat

    snap = "2026-12-12T03:00:00Z"
    tenant_id = "tenant-parity"
    persona_id = "persona-parity"
    pool_id = "pool-parity"
    runtime_id = "rt-parity-1"
    binding_id = "rb-parity-1"
    binding = {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }

    def _project_book(
        store: RuntimeSummaryProjectionStore,
        *,
        n: int,
        rev: int,
        fill_count: int,
        realized: float,
        costs: float,
        at: str,
    ) -> None:
        net = realized - costs
        hb = heartbeat(
            {
                "initial_cash": 100_000.0,
                "cash": 100_000.0 + net,
                "fill_count": fill_count,
                "ledger_revision": rev,
                "realized_pnl": realized,
                "total_costs": costs,
                "positions": [],
                "binding_lineage": [binding_id],
                "turnover_by_session": {"2026-12-12": 21_400.0},
                "unavailable_reason": None,
            },
            n=n,
            at=at,
            binding=binding_id,
        )
        hb.update(
            tenant_id=tenant_id,
            runtime_id=runtime_id,
            capital_pool_id=pool_id,
            persona_id=persona_id,
        )
        store.project_event(hb)

    def _project_pnl(
        store: RuntimeSummaryProjectionStore,
        *,
        ev_id: str,
        pnl: float,
        cash: float,
        portfolio_value: float,
        fill_count: int,
        valuation_mark_count: int,
        at: str,
    ) -> None:
        store.project_event(
            {
                "event_id": ev_id,
                "event_type": "pnl_snapshot",
                "created_at": at,
                "pnl_as_of": at,
                "tenant_id": tenant_id,
                "runtime_id": runtime_id,
                "capital_pool_id": pool_id,
                "persona_id": persona_id,
                "binding_id": binding_id,
                "deployment_stage": "paper",
                "environment": "paper",
                "metrics": {
                    "pnl": pnl,
                    "portfolio_value": portfolio_value,
                    "cash": cash,
                    "initial_cash": 100_000.0,
                    "fill_count": fill_count,
                    "pnl_currency": "TWD",
                    "pnl_period_start_at": "2026-10-01T00:00:00Z",
                    "valuation_mark_count": valuation_mark_count,
                },
                "metadata": {
                    "valuation_method": "fill_cash_ledger_mark_to_market",
                    "mark_refs": [],
                },
            }
        )

    def _snapshot(store: RuntimeSummaryProjectionStore) -> dict:
        raw = copy.deepcopy(next(iter(store._summaries.values())))
        raw["persona_id"] = persona_id
        raw["runtime_binding_id"] = binding_id
        return raw

    def _assert_rejected(
        label: str,
        raw: dict,
        *,
        expected_reason: str,
        expected_realized: float,
        expected_cash: float,
    ) -> None:
        _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, raw, snap=snap)
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]
        for reader_label, status, reason, curr, rp, up, tp in (
            (
                "pm12",
                pm_sum["ledger_pnl_status"],
                pm_sum["ledger_pnl_unavailable_reason"],
                pm_sum["currency"],
                pm_sum["realized_pnl"],
                pm_sum["unrealized_pnl"],
                pm_sum["total_pnl"],
            ),
            (
                "provider",
                ti["ledger_pnl_status"],
                ti["ledger_pnl_unavailable_reason"],
                ti["currency"],
                ti["realized_pnl"],
                ti["unrealized_pnl"],
                ti["pnl"],
            ),
            (
                "readback",
                bt["ledger_pnl_status"],
                bt["ledger_pnl_unavailable_reason"],
                bt["currency"],
                bt["realized_pnl"],
                bt["unrealized_pnl"],
                bt["pnl"],
            ),
        ):
            assert status == "unavailable", f"{label}/{reader_label}: status={status}"
            assert reason == expected_reason, f"{label}/{reader_label}: reason={reason}"
            assert curr == "TWD", f"{label}/{reader_label}: curr={curr}"
            assert rp == expected_realized, f"{label}/{reader_label}: realized_pnl={rp}"
            assert up is None and tp is None, f"{label}/{reader_label}: leaked up/tp=({up}, {tp})"
        assert bt["unavailable_reason"] == expected_reason
        assert bt["cash"] == expected_cash
        assert bt["equity"] is None

    for case_label, pv, mark_count, expected_reason in (
        ("invalid_equity", 100_901.0, 0, "invalid_or_cash_flow_adjusted_equity"),
        ("missing_marks", 100_900.0, 1, "missing_marks"),
    ):
        store = RuntimeSummaryProjectionStore(None)
        _project_book(store, n=1, rev=5, fill_count=2, realized=100.0, costs=5.0, at="2026-12-12T02:00:00Z")
        _project_pnl(
            store,
            ev_id=f"pnl-r7-bad-{case_label}",
            pnl=900.0,
            cash=100_900.0,
            portfolio_value=pv,
            fill_count=2,
            valuation_mark_count=mark_count,
            at="2026-12-12T02:01:00Z",
        )
        raw_0201 = _snapshot(store)
        assert raw_0201["pnl"] == 900.0
        assert raw_0201["quarter_equity_observations"][0]["status"] == "unknown"
        assert raw_0201["quarter_equity_observations"][0]["reason"] == expected_reason
        _assert_rejected(
            f"{case_label}_0201",
            raw_0201,
            expected_reason=expected_reason,
            expected_realized=95.0,
            expected_cash=100_095.0,
        )

        # After 02:02Z rev6 fills=4 net=195, rejected scalar 900 must stay suppressed.
        _project_book(store, n=2, rev=6, fill_count=4, realized=200.0, costs=5.0, at="2026-12-12T02:02:00Z")
        raw_0202 = _snapshot(store)
        assert raw_0202["pnl"] == 900.0
        assert raw_0202["ledger_book"]["account_facts"]["fill_count"] == 4
        _assert_rejected(
            f"{case_label}_0202",
            raw_0202,
            expected_reason=expected_reason,
            expected_realized=195.0,
            expected_cash=100_195.0,
        )

        # Recovery control: matching 02:03Z valid fills=4 pnl=195 must recover.
        _project_pnl(
            store,
            ev_id=f"pnl-r7-ok-{case_label}",
            pnl=195.0,
            cash=100_195.0,
            portfolio_value=100_195.0,
            fill_count=4,
            valuation_mark_count=0,
            at="2026-12-12T02:03:00Z",
        )
        raw_0203 = _snapshot(store)
        _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, raw_0203, snap=snap)
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]
        for reader_label, status, curr, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "available", f"{case_label}_0203/{reader_label}: status={status}"
            assert curr == "TWD", f"{case_label}_0203/{reader_label}: curr={curr}"
            assert rp == 195.0 and up == 0.0 and tp == 195.0, f"{case_label}_0203/{reader_label}: ({rp}, {up}, {tp})"
        assert bt["cash"] == 100_195.0
        assert bt["equity"] == 100_195.0


def test_review_r7_future_pnl_snapshot_top_level_currency_respects_cutoff() -> None:
    """PR #9103 R7 Finding 2: future full pnl_snapshot top-level pnl_currency respects snapshot_at cutoff."""
    import copy
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_ledger_book import heartbeat

    snap = "2026-12-12T03:00:00Z"
    tenant_id = "tenant-parity"
    persona_id = "persona-parity"
    pool_id = "pool-parity"
    runtime_id = "rt-parity-1"
    binding_id = "rb-parity-1"
    binding = {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }

    def _new_store() -> RuntimeSummaryProjectionStore:
        store = RuntimeSummaryProjectionStore(None)
        hb = heartbeat(
            {
                "initial_cash": 100_000.0,
                "cash": 100_095.0,
                "fill_count": 2,
                "ledger_revision": 5,
                "realized_pnl": 100.0,
                "total_costs": 5.0,
                "positions": [],
                "binding_lineage": [binding_id],
                "turnover_by_session": {"2026-12-12": 21_400.0},
                "unavailable_reason": None,
            },
            n=1,
            at="2026-12-12T02:00:00Z",
            binding=binding_id,
        )
        hb.update(
            tenant_id=tenant_id,
            runtime_id=runtime_id,
            capital_pool_id=pool_id,
            persona_id=persona_id,
        )
        store.project_event(hb)
        return store

    def _project_pnl(
        store: RuntimeSummaryProjectionStore,
        *,
        ev_id: str,
        at: str,
        currency: str | None,
    ) -> None:
        metrics: dict = {
            "pnl": 95.0,
            "portfolio_value": 100_095.0,
            "cash": 100_095.0,
            "initial_cash": 100_000.0,
            "fill_count": 2,
            "pnl_period_start_at": "2026-10-01T00:00:00Z",
            "valuation_mark_count": 0,
        }
        if currency is not None:
            metrics["pnl_currency"] = currency
        store.project_event(
            {
                "event_id": ev_id,
                "event_type": "pnl_snapshot",
                "created_at": at,
                "pnl_as_of": at,
                "tenant_id": tenant_id,
                "runtime_id": runtime_id,
                "capital_pool_id": pool_id,
                "persona_id": persona_id,
                "binding_id": binding_id,
                "deployment_stage": "paper",
                "environment": "paper",
                "metrics": metrics,
                "metadata": {
                    "valuation_method": "fill_cash_ledger_mark_to_market",
                    "mark_refs": [],
                },
            }
        )

    def _snapshot(store: RuntimeSummaryProjectionStore) -> dict:
        raw = copy.deepcopy(next(iter(store._summaries.values())))
        raw["persona_id"] = persona_id
        raw["runtime_binding_id"] = binding_id
        return raw

    def _assert_no_currency(label: str, raw: dict) -> None:
        _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, raw, snap=snap)
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]
        for reader_label, status, reason, curr, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["ledger_pnl_unavailable_reason"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["ledger_pnl_unavailable_reason"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["ledger_pnl_unavailable_reason"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "unavailable", f"{label}/{reader_label}: status={status}"
            assert reason == "no_currency_fact", f"{label}/{reader_label}: reason={reason}"
            assert curr is None, f"{label}/{reader_label}: curr={curr}"
            assert rp is None and up is None and tp is None, f"{label}/{reader_label}: leaked ({rp}, {up}, {tp})"

    def _assert_twd_available(label: str, raw: dict) -> None:
        _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, raw, snap=snap)
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]
        for reader_label, status, curr, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "available", f"{label}/{reader_label}: status={status}"
            assert curr == "TWD", f"{label}/{reader_label}: curr={curr}"
            assert rp == 95.0 and up == 0.0 and tp == 95.0, f"{label}/{reader_label}: ({rp}, {up}, {tp})"

    # 2a: 02:01Z absent currency control + 04:00Z full pnl_snapshot with TWD
    store_2a = _new_store()
    _project_pnl(store_2a, ev_id="pnl-r7-2a-0201", at="2026-12-12T02:01:00Z", currency=None)
    _assert_no_currency("2a_control_0201", _snapshot(store_2a))
    _project_pnl(store_2a, ev_id="pnl-r7-2a-0400", at="2026-12-12T04:00:00Z", currency="TWD")
    raw_2a_future = _snapshot(store_2a)
    assert raw_2a_future["pnl_currency"] == "TWD"
    assert raw_2a_future["pnl_at"] == "2026-12-12T04:00:00Z"
    _assert_no_currency("2a_future_0400_twd", raw_2a_future)

    # 2b: 02:01Z TWD control + 04:00Z full pnl_snapshot with USD
    store_2b = _new_store()
    _project_pnl(store_2b, ev_id="pnl-r7-2b-0201", at="2026-12-12T02:01:00Z", currency="TWD")
    _assert_twd_available("2b_control_0201", _snapshot(store_2b))
    _project_pnl(store_2b, ev_id="pnl-r7-2b-0400", at="2026-12-12T04:00:00Z", currency="USD")
    raw_2b_future = _snapshot(store_2b)
    assert raw_2b_future["pnl_currency"] == "USD"
    assert raw_2b_future["pnl_at"] == "2026-12-12T04:00:00Z"
    _assert_twd_available("2b_future_0400_usd", raw_2b_future)


def test_review_r7_future_ledger_book_event_time_respects_cutoff() -> None:
    """PR #9103 R7 Finding 3: ledger_book.event_time after snapshot_at fails closed without leaking future facts."""
    import copy
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_ledger_book import ROW_2330, heartbeat

    snap = "2026-12-12T03:00:00Z"
    tenant_id = "tenant-parity"
    persona_id = "persona-parity"
    pool_id = "pool-parity"
    runtime_id = "rt-parity-1"
    binding_id = "rb-parity-1"
    binding = {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }

    def _project_book(
        store: RuntimeSummaryProjectionStore,
        *,
        n: int,
        rev: int,
        fill_count: int,
        realized: float,
        costs: float,
        at: str,
        cash: float | None = None,
        rows: tuple = (),
    ) -> None:
        net = realized - costs
        hb = heartbeat(
            {
                "initial_cash": 100_000.0,
                "cash": 100_000.0 + net if cash is None else cash,
                "fill_count": fill_count,
                "ledger_revision": rev,
                "realized_pnl": realized,
                "total_costs": costs,
                "positions": [dict(r) for r in rows],
                "binding_lineage": [binding_id],
                "turnover_by_session": {"2026-12-12": 21_400.0},
                "unavailable_reason": None,
            },
            n=n,
            at=at,
            binding=binding_id,
        )
        hb.update(
            tenant_id=tenant_id,
            runtime_id=runtime_id,
            capital_pool_id=pool_id,
            persona_id=persona_id,
        )
        store.project_event(hb)

    def _project_pnl(
        store: RuntimeSummaryProjectionStore,
        *,
        ev_id: str,
        pnl: float,
        fill_count: int,
        at: str,
    ) -> None:
        eq = 100_000.0 + pnl
        store.project_event(
            {
                "event_id": ev_id,
                "event_type": "pnl_snapshot",
                "created_at": at,
                "pnl_as_of": at,
                "tenant_id": tenant_id,
                "runtime_id": runtime_id,
                "capital_pool_id": pool_id,
                "persona_id": persona_id,
                "binding_id": binding_id,
                "deployment_stage": "paper",
                "environment": "paper",
                "metrics": {
                    "pnl": pnl,
                    "portfolio_value": eq,
                    "cash": eq,
                    "initial_cash": 100_000.0,
                    "fill_count": fill_count,
                    "pnl_currency": "TWD",
                    "pnl_period_start_at": "2026-10-01T00:00:00Z",
                    "valuation_mark_count": 0,
                },
                "metadata": {
                    "valuation_method": "fill_cash_ledger_mark_to_market",
                    "mark_refs": [],
                },
            }
        )

    def _snapshot(store: RuntimeSummaryProjectionStore) -> dict:
        raw = copy.deepcopy(next(iter(store._summaries.values())))
        raw["persona_id"] = persona_id
        raw["runtime_binding_id"] = binding_id
        return raw

    # Case 3a: 02:00Z rev5, 02:01Z valuation, 04:00Z rev6 flat book (no new valuation)
    store = RuntimeSummaryProjectionStore(None)
    _project_book(store, n=1, rev=5, fill_count=2, realized=100.0, costs=5.0, at="2026-12-12T02:00:00Z")
    _project_pnl(store, ev_id="pnl-r7-3a-0201", pnl=95.0, fill_count=2, at="2026-12-12T02:01:00Z")
    _project_book(store, n=2, rev=6, fill_count=4, realized=200.0, costs=5.0, at="2026-12-12T04:00:00Z")
    raw_future_flat = _snapshot(store)
    assert raw_future_flat["ledger_book"]["event_time"] == "2026-12-12T04:00:00Z"

    _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, raw_future_flat, snap=snap)
    pm_sum = pm12_resp["data"]["summary"]
    bt = readback["binding_telemetry"]
    for reader_label, status, reason, rp, up, tp in (
        ("pm12", pm_sum["ledger_pnl_status"], pm_sum["ledger_pnl_unavailable_reason"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
        ("provider", ti["ledger_pnl_status"], ti["ledger_pnl_unavailable_reason"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
        ("readback", bt["ledger_pnl_status"], bt["ledger_pnl_unavailable_reason"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
    ):
        assert status == "unavailable", f"3a/{reader_label}: status={status}"
        assert reason == "ledger_book_after_snapshot_cutoff", f"3a/{reader_label}: reason={reason}"
        assert rp is None and up is None and tp is None, f"3a/{reader_label}: leaked ({rp}, {up}, {tp})"
    assert ti["cash"] is None and ti["ledger_revision"] is None and ti["total_trades"] is None
    assert bt["cash"] is None and bt["equity"] is None and bt["ledger_revision"] is None
    assert bt["unavailable_reason"] == "ledger_book_after_snapshot_cutoff"

    # Case 3b: future 04:00Z open-position book must not leak position facts at 03:00Z cutoff
    store_pos = RuntimeSummaryProjectionStore(None)
    _project_book(store_pos, n=1, rev=5, fill_count=2, realized=100.0, costs=5.0, at="2026-12-12T02:00:00Z")
    _project_pnl(store_pos, ev_id="pnl-r7-3b-0201", pnl=95.0, fill_count=2, at="2026-12-12T02:01:00Z")
    _project_book(
        store_pos,
        n=2,
        rev=6,
        fill_count=3,
        realized=0.0,
        costs=30.495,
        at="2026-12-12T04:00:00Z",
        cash=78_569.505,
        rows=(ROW_2330,),
    )
    raw_future_pos = _snapshot(store_pos)
    _mgmt_p, pm12_p, ti_p, rb_p = _r2_run_all_readers(binding, raw_future_pos, snap=snap)
    pm_sum_p = pm12_p["data"]["summary"]
    bt_p = rb_p["binding_telemetry"]
    assert pm_sum_p["ledger_pnl_status"] == "unavailable"
    assert pm_sum_p["ledger_pnl_unavailable_reason"] == "ledger_book_after_snapshot_cutoff"
    assert all(
        row["instrument_key"] == "unassigned"
        and row["instrument_id"] is None
        and row["symbol"] == ""
        and row["realized_pnl"] is None
        and row["unrealized_pnl"] is None
        and row["total_pnl"] is None
        and row["ledger_pnl_status"] == "unavailable"
        and row["ledger_pnl_unavailable_reason"] == "ledger_book_after_snapshot_cutoff"
        for row in pm_sum_p["instrument_breakdown"]
    ), f"3b/pm12 leaked position breakdown: {pm_sum_p['instrument_breakdown']}"
    assert pm_sum_p["realized_pnl"] is None and pm_sum_p["unrealized_pnl"] is None and pm_sum_p["total_pnl"] is None
    assert ti_p["positions"] is None
    assert ti_p["cash"] is None and ti_p["ledger_revision"] is None and ti_p["total_trades"] is None
    assert ti_p["ledger_pnl_unavailable_reason"] == "ledger_book_after_snapshot_cutoff"
    assert rb_p["positions"] == []
    assert bt_p["cash"] is None and bt_p["equity"] is None and bt_p["ledger_revision"] is None
    assert bt_p["unavailable_reason"] == "ledger_book_after_snapshot_cutoff"

    # Positive control at 05:00Z with matching 04:01Z valuation
    _project_pnl(store, ev_id="pnl-r7-3c-0401", pnl=195.0, fill_count=4, at="2026-12-12T04:01:00Z")
    raw_0500 = _snapshot(store)
    _mgmt_ok, pm12_ok, ti_ok, rb_ok = _r2_run_all_readers(binding, raw_0500, snap="2026-12-12T05:00:00Z")
    pm_sum_ok = pm12_ok["data"]["summary"]
    bt_ok = rb_ok["binding_telemetry"]
    for reader_label, status, curr, rp, up, tp in (
        ("pm12", pm_sum_ok["ledger_pnl_status"], pm_sum_ok["currency"], pm_sum_ok["realized_pnl"], pm_sum_ok["unrealized_pnl"], pm_sum_ok["total_pnl"]),
        ("provider", ti_ok["ledger_pnl_status"], ti_ok["currency"], ti_ok["realized_pnl"], ti_ok["unrealized_pnl"], ti_ok["pnl"]),
        ("readback", bt_ok["ledger_pnl_status"], bt_ok["currency"], bt_ok["realized_pnl"], bt_ok["unrealized_pnl"], bt_ok["pnl"]),
    ):
        assert status == "available", f"3c/{reader_label}: status={status}"
        assert curr == "TWD", f"3c/{reader_label}: curr={curr}"
        assert rp == 195.0 and up == 0.0 and tp == 195.0, f"3c/{reader_label}: ({rp}, {up}, {tp})"
    assert bt_ok["cash"] == 100_195.0 and bt_ok["equity"] == 100_195.0


def test_review_r7_valuation_funding_reconciled_against_account_facts() -> None:
    """PR #9103 R7 Finding 4: reconcile valuation initial_cash/cash/flat-equity against account_facts."""
    import copy
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_ledger_book import heartbeat

    snap = "2026-12-12T03:00:00Z"
    tenant_id = "tenant-parity"
    persona_id = "persona-parity"
    pool_id = "pool-parity"
    runtime_id = "rt-parity-1"
    binding_id = "rb-parity-1"
    binding = {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }

    def _new_store() -> RuntimeSummaryProjectionStore:
        store = RuntimeSummaryProjectionStore(None)
        hb = heartbeat(
            {
                "initial_cash": 100_000.0,
                "cash": 100_095.0,
                "fill_count": 2,
                "ledger_revision": 5,
                "realized_pnl": 100.0,
                "total_costs": 5.0,
                "positions": [],
                "binding_lineage": [binding_id],
                "turnover_by_session": {"2026-12-12": 21_400.0},
                "unavailable_reason": None,
            },
            n=1,
            at="2026-12-12T02:00:00Z",
            binding=binding_id,
        )
        hb.update(
            tenant_id=tenant_id,
            runtime_id=runtime_id,
            capital_pool_id=pool_id,
            persona_id=persona_id,
        )
        store.project_event(hb)
        return store

    def _project_pnl(
        store: RuntimeSummaryProjectionStore,
        *,
        ev_id: str,
        initial_cash: float,
        pnl: float,
        cash: float,
        portfolio_value: float,
        at: str,
    ) -> None:
        store.project_event(
            {
                "event_id": ev_id,
                "event_type": "pnl_snapshot",
                "created_at": at,
                "pnl_as_of": at,
                "tenant_id": tenant_id,
                "runtime_id": runtime_id,
                "capital_pool_id": pool_id,
                "persona_id": persona_id,
                "binding_id": binding_id,
                "deployment_stage": "paper",
                "environment": "paper",
                "metrics": {
                    "pnl": pnl,
                    "portfolio_value": portfolio_value,
                    "cash": cash,
                    "initial_cash": initial_cash,
                    "fill_count": 2,
                    "pnl_currency": "TWD",
                    "pnl_period_start_at": "2026-10-01T00:00:00Z",
                    "valuation_mark_count": 0,
                },
                "metadata": {
                    "valuation_method": "fill_cash_ledger_mark_to_market",
                    "mark_refs": [],
                },
            }
        )

    def _snapshot(store: RuntimeSummaryProjectionStore) -> dict:
        raw = copy.deepcopy(next(iter(store._summaries.values())))
        raw["persona_id"] = persona_id
        raw["runtime_binding_id"] = binding_id
        return raw

    for label, init_cash, pnl, cash, pv, expected_reason in (
        ("4a_init_200k_pnl_95", 200_000.0, 95.0, 200_095.0, 200_095.0, "valuation_initial_cash_mismatch"),
        ("4b_init_200k_pnl_900", 200_000.0, 900.0, 200_900.0, 200_900.0, "valuation_initial_cash_mismatch"),
        ("4c_init_100k_cash_900", 100_000.0, 900.0, 100_900.0, 100_900.0, "valuation_cash_mismatch"),
    ):
        store = _new_store()
        _project_pnl(
            store,
            ev_id=f"pnl-r7-{label}",
            initial_cash=init_cash,
            pnl=pnl,
            cash=cash,
            portfolio_value=pv,
            at="2026-12-12T02:01:00Z",
        )
        raw = _snapshot(store)
        assert raw["quarter_equity_observations"][0]["status"] == "known"
        _mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, raw, snap=snap)
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]
        for reader_label, status, reason, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["ledger_pnl_unavailable_reason"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["ledger_pnl_unavailable_reason"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["ledger_pnl_unavailable_reason"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "unavailable", f"{label}/{reader_label}: status={status}"
            assert reason == expected_reason, f"{label}/{reader_label}: reason={reason}"
            assert rp == 95.0, f"{label}/{reader_label}: realized_pnl={rp}"
            assert up is None and tp is None, f"{label}/{reader_label}: leaked ({up}, {tp})"
        assert bt["unavailable_reason"] == expected_reason
        assert bt["cash"] == 100_095.0
        assert bt["equity"] is None

    # Control: matching 02:02Z valuation recovers cleanly
    ctrl_store = _new_store()
    _project_pnl(
        ctrl_store,
        ev_id="pnl-r7-4d-ok",
        initial_cash=100_000.0,
        pnl=95.0,
        cash=100_095.0,
        portfolio_value=100_095.0,
        at="2026-12-12T02:02:00Z",
    )
    raw_ok = _snapshot(ctrl_store)
    _mgmt_ok, pm12_ok, ti_ok, rb_ok = _r2_run_all_readers(binding, raw_ok, snap=snap)
    pm_sum_ok = pm12_ok["data"]["summary"]
    bt_ok = rb_ok["binding_telemetry"]
    for reader_label, status, curr, rp, up, tp in (
        ("pm12", pm_sum_ok["ledger_pnl_status"], pm_sum_ok["currency"], pm_sum_ok["realized_pnl"], pm_sum_ok["unrealized_pnl"], pm_sum_ok["total_pnl"]),
        ("provider", ti_ok["ledger_pnl_status"], ti_ok["currency"], ti_ok["realized_pnl"], ti_ok["unrealized_pnl"], ti_ok["pnl"]),
        ("readback", bt_ok["ledger_pnl_status"], bt_ok["currency"], bt_ok["realized_pnl"], bt_ok["unrealized_pnl"], bt_ok["pnl"]),
    ):
        assert status == "available", f"4d/{reader_label}: status={status}"
        assert curr == "TWD", f"4d/{reader_label}: curr={curr}"
        assert rp == 95.0 and up == 0.0 and tp == 95.0, f"4d/{reader_label}: ({rp}, {up}, {tp})"
    assert bt_ok["cash"] == 100_095.0
    assert bt_ok["equity"] == 100_095.0


def test_review_r8_open_position_future_mark_respects_snapshot_at_cutoff() -> None:
    """PR #9103 R8: open position projected marks and quote currencies after snapshot_at must not leak."""
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_ledger_book import ROW_2330, heartbeat

    tenant_id = "tenant-parity"
    persona_id = "persona-parity"
    pool_id = "pool-parity"
    runtime_id = "rt-parity-1"
    binding_id = "rb-parity-1"
    binding = {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }
    row_abc = {
        **ROW_2330,
        "instrument_id": "eq:ABC",
        "symbol": "ABC",
        "normalised_underlying": "ABC",
        "quantity": 10.0,
        "average_entry_price": 2140.0,
        "costs": 30.495,
        "realized_pnl": 0.0,
    }

    def _new_store(*, with_pre_cutoff_fill_currency: bool = False) -> RuntimeSummaryProjectionStore:
        store = RuntimeSummaryProjectionStore(None)
        if with_pre_cutoff_fill_currency:
            store.project_event(
                {
                    "event_id": "fill-r8-abc-1",
                    "event_type": "paper_fill_simulated",
                    "created_at": "2026-12-12T01:59:00Z",
                    "tenant_id": tenant_id,
                    "runtime_id": runtime_id,
                    "capital_pool_id": pool_id,
                    "persona_id": persona_id,
                    "binding_id": binding_id,
                    "deployment_stage": "paper",
                    "environment": "paper",
                    "metrics": {
                        "symbol": "ABC",
                        "fill_quantity": 10.0,
                        "fill_price": 2140.0,
                        "action": "buy",
                        "submitted_to_broker": False,
                    },
                    "metadata": {
                        "symbol": "ABC",
                        "currency": "TWD",
                        "ledger_fill_count": 1,
                    },
                }
            )
        hb = heartbeat(
            {
                "initial_cash": 100_000.0,
                "cash": 78_569.505,
                "fill_count": 1,
                "ledger_revision": 5,
                "realized_pnl": 0.0,
                "total_costs": 30.495,
                "positions": [dict(row_abc)],
                "binding_lineage": [binding_id],
                "turnover_by_session": {"2026-12-12": 21_400.0},
                "unavailable_reason": None,
            },
            n=1,
            at="2026-12-12T02:00:00Z",
            binding=binding_id,
        )
        hb.update(
            tenant_id=tenant_id,
            runtime_id=runtime_id,
            capital_pool_id=pool_id,
            persona_id=persona_id,
        )
        store.project_event(hb)
        return store

    def _project_open_pnl(
        store: RuntimeSummaryProjectionStore,
        *,
        ev_id: str,
        at: str,
        price: float,
        pnl: float,
        currency: str,
    ) -> None:
        store.project_event(
            {
                "event_id": ev_id,
                "event_type": "pnl_snapshot",
                "created_at": at,
                "pnl_as_of": at,
                "tenant_id": tenant_id,
                "runtime_id": runtime_id,
                "capital_pool_id": pool_id,
                "persona_id": persona_id,
                "binding_id": binding_id,
                "deployment_stage": "paper",
                "environment": "paper",
                "metrics": {
                    "pnl": pnl,
                    "portfolio_value": 100_000.0 + pnl,
                    "cash": 78_569.505,
                    "initial_cash": 100_000.0,
                    "fill_count": 1,
                    "pnl_period_start_at": "2026-10-01T00:00:00Z",
                    "valuation_mark_count": 1,
                    "pnl_currency": currency,
                },
                "metadata": {
                    "valuation_method": "fill_cash_ledger_mark_to_market",
                    "mark_refs": [
                        {
                            "symbol": "ABC",
                            "price": price,
                            "as_of": at,
                            "source_ref": f"bars:{ev_id}",
                            "quote_currency": currency,
                        }
                    ],
                },
            }
        )

    def _get_raw(store: RuntimeSummaryProjectionStore) -> dict:
        raw = store.get(runtime_id, tenant_id=tenant_id)
        assert raw is not None
        return raw

    def _assert_account_available(
        label: str,
        pm12_resp: dict,
        ti: dict,
        readback: dict,
        *,
        mgmt: dict | None = None,
        unrealized: float,
        total: float,
        currency: str = "TWD",
    ) -> None:
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]
        if mgmt is not None:
            assert mgmt["realized_pnl"] == -30.495, f"{label}/mgmt: rp={mgmt['realized_pnl']}"
            assert mgmt["unrealized_pnl"] == unrealized, f"{label}/mgmt: up={mgmt['unrealized_pnl']}"
            assert mgmt["pnl"] == total, f"{label}/mgmt: pnl={mgmt['pnl']}"
        for reader_label, status, curr, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "available", f"{label}/{reader_label}: status={status}"
            assert curr == currency, f"{label}/{reader_label}: curr={curr}"
            assert rp == -30.495, f"{label}/{reader_label}: rp={rp}"
            assert up == unrealized, f"{label}/{reader_label}: up={up}"
            assert tp == total, f"{label}/{reader_label}: tp={tp}"

    def _assert_pos_future_mark_cleared(
        label: str,
        pm12_resp: dict,
        ti: dict,
        readback: dict,
        *,
        expected_reason: str = "mark_after_snapshot_cutoff",
        expected_realized: float | None = -30.495,
        expected_currency: str | None = "TWD",
    ) -> None:
        pm_sum = pm12_resp["data"]["summary"]
        pm_inst = pm_sum["instrument_breakdown"][0]
        ti_pos = ti["positions"][0]
        rb_pos = readback["positions"][0]
        assert pm_sum["total_notional"] is None, f"{label}/pm12_sum: total_notional={pm_sum['total_notional']}"
        assert pm_sum["total_exposure"] is None, f"{label}/pm12_sum: total_exposure={pm_sum['total_exposure']}"
        assert pm_inst["ledger_pnl_status"] == "unavailable", f"{label}/pm12_pos: status={pm_inst['ledger_pnl_status']}"
        assert pm_inst["ledger_pnl_unavailable_reason"] == expected_reason, f"{label}/pm12_pos: reason={pm_inst['ledger_pnl_unavailable_reason']}"
        assert pm_inst["realized_pnl"] == expected_realized, f"{label}/pm12_pos: rp={pm_inst['realized_pnl']}"
        assert pm_inst["unrealized_pnl"] is None, f"{label}/pm12_pos: up={pm_inst['unrealized_pnl']}"
        assert pm_inst["total_pnl"] is None, f"{label}/pm12_pos: tp={pm_inst['total_pnl']}"
        assert pm_inst["market_value"] is None, f"{label}/pm12_pos: mv={pm_inst['market_value']}"
        assert pm_inst["total_notional"] is None, f"{label}/pm12_pos: notional={pm_inst['total_notional']}"
        assert pm_inst["currency"] == expected_currency, f"{label}/pm12_pos: curr={pm_inst['currency']}"
        if expected_realized is not None:
            assert pm_inst["realized_pnl_unavailable_reason"] is None, f"{label}/pm12_pos: rp_reason={pm_inst['realized_pnl_unavailable_reason']}"

        assert ti_pos["pnl_status"] == "unavailable", f"{label}/provider_pos: status={ti_pos['pnl_status']}"
        assert ti_pos["pnl_unavailable_reason"] == expected_reason, f"{label}/provider_pos: reason={ti_pos['pnl_unavailable_reason']}"
        assert ti_pos["realized_pnl"] == expected_realized, f"{label}/provider_pos: rp={ti_pos['realized_pnl']}"
        assert ti_pos["unrealized_pnl"] is None, f"{label}/provider_pos: up={ti_pos['unrealized_pnl']}"
        assert ti_pos["mark_price"] is None, f"{label}/provider_pos: mark_price={ti_pos['mark_price']}"
        assert ti_pos["mark_as_of"] is None, f"{label}/provider_pos: mark_as_of={ti_pos['mark_as_of']}"

        assert rb_pos["pnl_status"] == "unavailable", f"{label}/readback_pos: status={rb_pos['pnl_status']}"
        assert rb_pos["pnl_unavailable_reason"] == expected_reason, f"{label}/readback_pos: reason={rb_pos['pnl_unavailable_reason']}"
        assert rb_pos["realized_pnl"] == expected_realized, f"{label}/readback_pos: rp={rb_pos['realized_pnl']}"
        assert rb_pos["unrealized_pnl"] is None, f"{label}/readback_pos: up={rb_pos['unrealized_pnl']}"
        assert rb_pos["mark_price"] is None, f"{label}/readback_pos: mark_price={rb_pos['mark_price']}"

    # 1. Control: only 02:01Z TWD 2150 at snap=03:00Z
    store_ctrl = _new_store()
    _project_open_pnl(store_ctrl, ev_id="pnl-r8-0201", at="2026-12-12T02:01:00Z", price=2150.0, pnl=69.505, currency="TWD")
    raw_ctrl = _get_raw(store_ctrl)
    mgmt_c, pm12_c, ti_c, rb_c = _r2_run_all_readers(binding, raw_ctrl, snap="2026-12-12T03:00:00Z")
    _assert_account_available("1_control_0300", pm12_c, ti_c, rb_c, mgmt=mgmt_c, unrealized=100.0, total=69.505)
    assert pm12_c["data"]["summary"]["instrument_breakdown"][0]["ledger_pnl_status"] == "available"
    assert pm12_c["data"]["summary"]["instrument_breakdown"][0]["unrealized_pnl"] == 100.0
    assert pm12_c["data"]["summary"]["instrument_breakdown"][0]["total_pnl"] == 69.505
    assert pm12_c["data"]["summary"]["instrument_breakdown"][0]["market_value"] == 21_500.0
    assert ti_c["positions"][0]["pnl_status"] == "available"
    assert ti_c["positions"][0]["unrealized_pnl"] == 100.0
    assert ti_c["positions"][0]["mark_price"] == 2150.0
    assert rb_c["positions"][0]["pnl_status"] == "available"
    assert rb_c["positions"][0]["unrealized_pnl"] == 100.0
    assert rb_c["positions"][0]["mark_price"] == 2150.0

    # 2. Future TWD overwrite: 02:01Z TWD 2150 + 04:00Z TWD 2200, snap=03:00Z
    _project_open_pnl(store_ctrl, ev_id="pnl-r8-0400", at="2026-12-12T04:00:00Z", price=2200.0, pnl=569.505, currency="TWD")
    raw_both = _get_raw(store_ctrl)
    assert len([o for o in raw_both["quarter_equity_observations"] if o["status"] == "known"]) == 2
    assert raw_both["positions"][0]["mark_price"] == 2200.0
    assert raw_both["positions"][0]["mark_as_of"] == "2026-12-12T04:00:00Z"
    mgmt_2, pm12_2, ti_2, rb_2 = _r2_run_all_readers(binding, raw_both, snap="2026-12-12T03:00:00Z")
    _assert_account_available("2_future_twd_0300", pm12_2, ti_2, rb_2, mgmt=mgmt_2, unrealized=100.0, total=69.505)
    _assert_pos_future_mark_cleared("2_future_twd_0300", pm12_2, ti_2, rb_2)

    # 5. Post-04:00Z control: same store at snap=05:00Z exposes 600 / 2200 / 22000
    mgmt_5, pm12_5, ti_5, rb_5 = _r2_run_all_readers(binding, raw_both, snap="2026-12-12T05:00:00Z")
    _assert_account_available("5_control_0500", pm12_5, ti_5, rb_5, mgmt=mgmt_5, unrealized=600.0, total=569.505)
    assert pm12_5["data"]["summary"]["total_notional"] == 22_000.0
    assert pm12_5["data"]["summary"]["total_exposure"] == 22_000.0
    assert pm12_5["data"]["summary"]["instrument_breakdown"][0]["ledger_pnl_status"] == "available"
    assert pm12_5["data"]["summary"]["instrument_breakdown"][0]["unrealized_pnl"] == 600.0
    assert pm12_5["data"]["summary"]["instrument_breakdown"][0]["total_pnl"] == 569.505
    assert pm12_5["data"]["summary"]["instrument_breakdown"][0]["market_value"] == 22_000.0
    assert ti_5["positions"][0]["pnl_status"] == "available"
    assert ti_5["positions"][0]["unrealized_pnl"] == 600.0
    assert ti_5["positions"][0]["mark_price"] == 2200.0
    assert ti_5["positions"][0]["mark_as_of"] == "2026-12-12T04:00:00Z"
    assert rb_5["positions"][0]["pnl_status"] == "available"
    assert rb_5["positions"][0]["unrealized_pnl"] == 600.0
    assert rb_5["positions"][0]["mark_price"] == 2200.0

    # 3a. Future-only 04:00Z TWD 2200 without pre-cutoff currency, snap=03:00Z
    store_3a = _new_store(with_pre_cutoff_fill_currency=False)
    _project_open_pnl(store_3a, ev_id="pnl-r8-3a-0400", at="2026-12-12T04:00:00Z", price=2200.0, pnl=569.505, currency="TWD")
    raw_3a = _get_raw(store_3a)
    _mgmt_3a, pm12_3a, ti_3a, rb_3a = _r2_run_all_readers(binding, raw_3a, snap="2026-12-12T03:00:00Z")
    pm_sum_3a = pm12_3a["data"]["summary"]
    bt_3a = rb_3a["binding_telemetry"]
    for reader_label, status, reason, curr, rp, up, tp in (
        ("pm12", pm_sum_3a["ledger_pnl_status"], pm_sum_3a["ledger_pnl_unavailable_reason"], pm_sum_3a["currency"], pm_sum_3a["realized_pnl"], pm_sum_3a["unrealized_pnl"], pm_sum_3a["total_pnl"]),
        ("provider", ti_3a["ledger_pnl_status"], ti_3a["ledger_pnl_unavailable_reason"], ti_3a["currency"], ti_3a["realized_pnl"], ti_3a["unrealized_pnl"], ti_3a["pnl"]),
        ("readback", bt_3a["ledger_pnl_status"], bt_3a["ledger_pnl_unavailable_reason"], bt_3a["currency"], bt_3a["realized_pnl"], bt_3a["unrealized_pnl"], bt_3a["pnl"]),
    ):
        assert status == "unavailable", f"3a/{reader_label}: status={status}"
        assert reason == "no_currency_fact", f"3a/{reader_label}: reason={reason}"
        assert curr is None, f"3a/{reader_label}: curr={curr}"
        assert rp is None and up is None and tp is None, f"3a/{reader_label}: leaked ({rp}, {up}, {tp})"
    _assert_pos_future_mark_cleared(
        "3a_future_only_no_curr",
        pm12_3a,
        ti_3a,
        rb_3a,
        expected_reason="no_currency_fact",
        expected_realized=None,
        expected_currency=None,
    )

    # 3b. Future-only 04:00Z TWD 2200 with pre-cutoff fill currency, snap=03:00Z
    store_3b = _new_store(with_pre_cutoff_fill_currency=True)
    _project_open_pnl(store_3b, ev_id="pnl-r8-3b-0400", at="2026-12-12T04:00:00Z", price=2200.0, pnl=569.505, currency="TWD")
    raw_3b = _get_raw(store_3b)
    _mgmt_3b, pm12_3b, ti_3b, rb_3b = _r2_run_all_readers(binding, raw_3b, snap="2026-12-12T03:00:00Z")
    pm_sum_3b = pm12_3b["data"]["summary"]
    bt_3b = rb_3b["binding_telemetry"]
    for reader_label, status, reason, curr, rp, up, tp in (
        ("pm12", pm_sum_3b["ledger_pnl_status"], pm_sum_3b["ledger_pnl_unavailable_reason"], pm_sum_3b["currency"], pm_sum_3b["realized_pnl"], pm_sum_3b["unrealized_pnl"], pm_sum_3b["total_pnl"]),
        ("provider", ti_3b["ledger_pnl_status"], ti_3b["ledger_pnl_unavailable_reason"], ti_3b["currency"], ti_3b["realized_pnl"], ti_3b["unrealized_pnl"], ti_3b["pnl"]),
        ("readback", bt_3b["ledger_pnl_status"], bt_3b["ledger_pnl_unavailable_reason"], bt_3b["currency"], bt_3b["realized_pnl"], bt_3b["unrealized_pnl"], bt_3b["pnl"]),
    ):
        assert status == "unavailable", f"3b/{reader_label}: status={status}"
        assert reason == "missing_pnl", f"3b/{reader_label}: reason={reason}"
        assert curr == "TWD", f"3b/{reader_label}: curr={curr}"
        assert rp == -30.495, f"3b/{reader_label}: rp={rp}"
        assert up is None and tp is None, f"3b/{reader_label}: leaked ({up}, {tp})"
    _assert_pos_future_mark_cleared("3b_future_only_with_fill_curr", pm12_3b, ti_3b, rb_3b)

    # 4. Future USD poison: 02:01Z TWD 2150 + 04:00Z USD 2200, snap=03:00Z
    store_4 = _new_store()
    _project_open_pnl(store_4, ev_id="pnl-r8-4-0201", at="2026-12-12T02:01:00Z", price=2150.0, pnl=69.505, currency="TWD")
    _project_open_pnl(store_4, ev_id="pnl-r8-4-0400", at="2026-12-12T04:00:00Z", price=2200.0, pnl=569.505, currency="USD")
    raw_4 = _get_raw(store_4)
    assert raw_4["positions"][0]["currency"] == "USD"
    assert raw_4["positions_by_underlying"]["ABC"]["instruments"][0]["currency"] == "USD"
    _mgmt_4, pm12_4, ti_4, rb_4 = _r2_run_all_readers(binding, raw_4, snap="2026-12-12T03:00:00Z")
    _assert_account_available("4_future_usd_0300", pm12_4, ti_4, rb_4, unrealized=100.0, total=69.505, currency="TWD")
    _assert_pos_future_mark_cleared("4_future_usd_0300", pm12_4, ti_4, rb_4)


def test_review_r9_future_fill_currency_and_last_fill_respect_snapshot_at_cutoff() -> None:
    """PR #9103 R9: post-cutoff fill-derived currencies and last_fill must not rewrite historical PnL."""
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_ledger_book import ROW_2330, heartbeat

    tenant_id = "tenant-parity"
    persona_id = "persona-parity"
    pool_id = "pool-parity"
    runtime_id = "rt-parity-1"
    binding_id = "rb-parity-1"
    binding = {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }
    row_abc = {
        **ROW_2330,
        "instrument_id": "eq:ABC",
        "symbol": "ABC",
        "normalised_underlying": "ABC",
        "quantity": 10.0,
        "average_entry_price": 2140.0,
        "costs": 30.495,
        "realized_pnl": 0.0,
    }

    def _project_fill(
        store: RuntimeSummaryProjectionStore,
        *,
        ev_id: str,
        at: str,
        symbol: str,
        currency: str,
        ledger_fill_count: int | None = None,
    ) -> None:
        metadata: dict = {"symbol": symbol, "currency": currency}
        if ledger_fill_count is not None:
            metadata["ledger_fill_count"] = ledger_fill_count
        store.project_event(
            {
                "event_id": ev_id,
                "event_type": "paper_fill_simulated",
                "created_at": at,
                "tenant_id": tenant_id,
                "runtime_id": runtime_id,
                "capital_pool_id": pool_id,
                "persona_id": persona_id,
                "binding_id": binding_id,
                "deployment_stage": "paper",
                "environment": "paper",
                "metrics": {
                    "symbol": symbol,
                    "fill_quantity": 10.0,
                    "fill_price": 2140.0,
                    "action": "buy",
                    "submitted_to_broker": False,
                },
                "metadata": metadata,
            }
        )

    def _new_store(*, with_pre_cutoff_fill_currency: bool = False) -> RuntimeSummaryProjectionStore:
        store = RuntimeSummaryProjectionStore(None)
        if with_pre_cutoff_fill_currency:
            _project_fill(
                store,
                ev_id="fill-r9-abc-pre-1",
                at="2026-12-12T01:59:00Z",
                symbol="ABC",
                currency="TWD",
                ledger_fill_count=1,
            )
        hb = heartbeat(
            {
                "initial_cash": 100_000.0,
                "cash": 78_569.505,
                "fill_count": 1,
                "ledger_revision": 5,
                "realized_pnl": 0.0,
                "total_costs": 30.495,
                "positions": [dict(row_abc)],
                "binding_lineage": [binding_id],
                "turnover_by_session": {"2026-12-12": 21_400.0},
                "unavailable_reason": None,
            },
            n=1,
            at="2026-12-12T02:00:00Z",
            binding=binding_id,
        )
        hb.update(
            tenant_id=tenant_id,
            runtime_id=runtime_id,
            capital_pool_id=pool_id,
            persona_id=persona_id,
        )
        store.project_event(hb)
        return store

    def _project_open_pnl(
        store: RuntimeSummaryProjectionStore,
        *,
        ev_id: str,
        at: str,
        price: float,
        pnl: float,
        currency: str,
    ) -> None:
        store.project_event(
            {
                "event_id": ev_id,
                "event_type": "pnl_snapshot",
                "created_at": at,
                "pnl_as_of": at,
                "tenant_id": tenant_id,
                "runtime_id": runtime_id,
                "capital_pool_id": pool_id,
                "persona_id": persona_id,
                "binding_id": binding_id,
                "deployment_stage": "paper",
                "environment": "paper",
                "metrics": {
                    "pnl": pnl,
                    "portfolio_value": 100_000.0 + pnl,
                    "cash": 78_569.505,
                    "initial_cash": 100_000.0,
                    "fill_count": 1,
                    "pnl_period_start_at": "2026-10-01T00:00:00Z",
                    "valuation_mark_count": 1,
                    "pnl_currency": currency,
                },
                "metadata": {
                    "valuation_method": "fill_cash_ledger_mark_to_market",
                    "mark_refs": [
                        {
                            "symbol": "ABC",
                            "price": price,
                            "as_of": at,
                            "source_ref": f"bars:{ev_id}",
                            "quote_currency": currency,
                        }
                    ],
                },
            }
        )

    def _get_raw(store: RuntimeSummaryProjectionStore) -> dict:
        raw = store.get(runtime_id, tenant_id=tenant_id)
        assert raw is not None
        return raw

    def _assert_all_unavailable(
        label: str,
        pm12_resp: dict,
        ti: dict,
        readback: dict,
        *,
        expected_reason: str,
        expected_currency: str | None = None,
        expected_realized: float | None = None,
    ) -> None:
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]
        for reader_label, status, reason, curr, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["ledger_pnl_unavailable_reason"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["ledger_pnl_unavailable_reason"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["ledger_pnl_unavailable_reason"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "unavailable", f"{label}/{reader_label}: status={status}"
            assert reason == expected_reason, f"{label}/{reader_label}: reason={reason}"
            assert curr == expected_currency, f"{label}/{reader_label}: curr={curr}"
            assert rp == expected_realized, f"{label}/{reader_label}: rp={rp}"
            assert up is None and tp is None, f"{label}/{reader_label}: leaked ({up}, {tp})"

    def _assert_all_available(
        label: str,
        pm12_resp: dict,
        ti: dict,
        readback: dict,
        *,
        currency: str = "TWD",
        realized: float = -30.495,
        unrealized: float = 100.0,
        total: float = 69.505,
    ) -> None:
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]
        for reader_label, status, curr, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "available", f"{label}/{reader_label}: status={status}"
            assert curr == currency, f"{label}/{reader_label}: curr={curr}"
            assert rp == realized, f"{label}/{reader_label}: rp={rp}"
            assert up == unrealized, f"{label}/{reader_label}: up={up}"
            assert tp == total, f"{label}/{reader_label}: tp={tp}"

    # Case 1: no valuation, no pre-cutoff currency + 04:00Z ABC/TWD (lfc=2)
    store_1 = _new_store(with_pre_cutoff_fill_currency=False)
    _project_fill(store_1, ev_id="fill-r9-1-0400", at="2026-12-12T04:00:00Z", symbol="ABC", currency="TWD", ledger_fill_count=2)
    raw_1 = _get_raw(store_1)
    _mgmt_1, pm12_1, ti_1, rb_1 = _r2_run_all_readers(binding, raw_1, snap="2026-12-12T03:00:00Z")
    _assert_all_unavailable("case1_0300", pm12_1, ti_1, rb_1, expected_reason="no_currency_fact")
    assert pm12_1["data"]["summary"]["instrument_breakdown"][0]["currency"] is None
    assert ti_1["last_fill"] is None
    assert "last_fill" in ti_1["not_provided_fields"]

    _mgmt_1_05, pm12_1_05, ti_1_05, rb_1_05 = _r2_run_all_readers(binding, raw_1, snap="2026-12-12T05:00:00Z")
    _assert_all_unavailable(
        "case1_0500",
        pm12_1_05,
        ti_1_05,
        rb_1_05,
        expected_reason="missing_pnl",
        expected_currency="TWD",
        expected_realized=-30.495,
    )
    assert ti_1_05["last_fill"] is not None
    assert ti_1_05["last_fill"]["symbol"] == "ABC"
    assert ti_1_05["last_fill"]["at"] == "2026-12-12T04:00:00Z"

    # Case 2: 02:01Z TWD 2150 valuation + 04:00Z XYZ/USD (lfc=2)
    store_2 = _new_store(with_pre_cutoff_fill_currency=False)
    _project_open_pnl(store_2, ev_id="pnl-r9-2-0201", at="2026-12-12T02:01:00Z", price=2150.0, pnl=69.505, currency="TWD")
    _project_fill(store_2, ev_id="fill-r9-2-0400", at="2026-12-12T04:00:00Z", symbol="XYZ", currency="USD", ledger_fill_count=2)
    raw_2 = _get_raw(store_2)
    _mgmt_2, pm12_2, ti_2, rb_2 = _r2_run_all_readers(binding, raw_2, snap="2026-12-12T03:00:00Z")
    _assert_all_available("case2_0300", pm12_2, ti_2, rb_2)
    assert ti_2["last_fill"] is None
    assert "last_fill" in ti_2["not_provided_fields"]

    _mgmt_2_05, pm12_2_05, ti_2_05, rb_2_05 = _r2_run_all_readers(binding, raw_2, snap="2026-12-12T05:00:00Z")
    _assert_all_unavailable("case2_0500", pm12_2_05, ti_2_05, rb_2_05, expected_reason="mixed_currency_without_fx")
    assert ti_2_05["last_fill"] is not None
    assert ti_2_05["last_fill"]["symbol"] == "XYZ"

    # Case 3a: Case 2 + 04:10Z DEF/TWD (lfc=3) with 02:01Z TWD 2150 valuation
    _project_fill(store_2, ev_id="fill-r9-3a-0410", at="2026-12-12T04:10:00Z", symbol="DEF", currency="TWD", ledger_fill_count=3)
    raw_3a = _get_raw(store_2)
    _mgmt_3a, pm12_3a, ti_3a, rb_3a = _r2_run_all_readers(binding, raw_3a, snap="2026-12-12T03:00:00Z")
    _assert_all_available("case3a_0300", pm12_3a, ti_3a, rb_3a)
    assert ti_3a["last_fill"] is None

    _mgmt_3a_05, pm12_3a_05, ti_3a_05, rb_3a_05 = _r2_run_all_readers(binding, raw_3a, snap="2026-12-12T05:00:00Z")
    _assert_all_unavailable("case3a_0500", pm12_3a_05, ti_3a_05, rb_3a_05, expected_reason="mixed_currency_without_fx")
    assert ti_3a_05["last_fill"] is not None
    assert ti_3a_05["last_fill"]["symbol"] == "DEF"

    # Case 3b: no valuation + 04:00Z XYZ/USD (lfc=2) + 04:10Z DEF/TWD (lfc=3)
    store_3b = _new_store(with_pre_cutoff_fill_currency=False)
    _project_fill(store_3b, ev_id="fill-r9-3b-0400", at="2026-12-12T04:00:00Z", symbol="XYZ", currency="USD", ledger_fill_count=2)
    _project_fill(store_3b, ev_id="fill-r9-3b-0410", at="2026-12-12T04:10:00Z", symbol="DEF", currency="TWD", ledger_fill_count=3)
    raw_3b = _get_raw(store_3b)
    _mgmt_3b, pm12_3b, ti_3b, rb_3b = _r2_run_all_readers(binding, raw_3b, snap="2026-12-12T03:00:00Z")
    _assert_all_unavailable("case3b_0300", pm12_3b, ti_3b, rb_3b, expected_reason="no_currency_fact")
    assert ti_3b["last_fill"] is None
    assert ti_3b["total_trades"] == 1

    _mgmt_3b_05, pm12_3b_05, ti_3b_05, rb_3b_05 = _r2_run_all_readers(binding, raw_3b, snap="2026-12-12T05:00:00Z")
    _assert_all_unavailable("case3b_0500", pm12_3b_05, ti_3b_05, rb_3b_05, expected_reason="mixed_currency_without_fx")
    assert ti_3b_05["last_fill"] is not None
    assert ti_3b_05["last_fill"]["symbol"] == "DEF"

    # Case 4: 01:59Z ABC/TWD (lfc=1), 02:00Z book, no valuation + 04:00Z XYZ/USD (lfc=2) + 04:10Z DEF/TWD (lfc=3)
    store_4 = _new_store(with_pre_cutoff_fill_currency=True)
    raw_4_pre = _get_raw(store_4)
    _mgmt_4p, pm12_4p, ti_4p, rb_4p = _r2_run_all_readers(binding, raw_4_pre, snap="2026-12-12T03:00:00Z")
    _assert_all_unavailable(
        "case4_pre_0300",
        pm12_4p,
        ti_4p,
        rb_4p,
        expected_reason="missing_pnl",
        expected_currency="TWD",
        expected_realized=-30.495,
    )
    assert ti_4p["last_fill"] is not None
    assert ti_4p["last_fill"]["symbol"] == "ABC"
    assert ti_4p["last_fill"]["at"] == "2026-12-12T01:59:00Z"

    _project_fill(store_4, ev_id="fill-r9-4-0400", at="2026-12-12T04:00:00Z", symbol="XYZ", currency="USD", ledger_fill_count=2)
    raw_4_one = _get_raw(store_4)
    _mgmt_4_1, pm12_4_1, ti_4_1, rb_4_1 = _r2_run_all_readers(binding, raw_4_one, snap="2026-12-12T03:00:00Z")
    _assert_all_unavailable(
        "case4_one_0300",
        pm12_4_1,
        ti_4_1,
        rb_4_1,
        expected_reason="missing_pnl",
        expected_currency="TWD",
        expected_realized=-30.495,
    )
    assert pm12_4_1["data"]["summary"]["instrument_breakdown"][0]["currency"] == "TWD"
    assert ti_4_1["last_fill"] is None

    _project_fill(store_4, ev_id="fill-r9-4-0410", at="2026-12-12T04:10:00Z", symbol="DEF", currency="TWD", ledger_fill_count=3)
    raw_4_two = _get_raw(store_4)
    _mgmt_4_2, pm12_4_2, ti_4_2, rb_4_2 = _r2_run_all_readers(binding, raw_4_two, snap="2026-12-12T03:00:00Z")
    _assert_all_unavailable(
        "case4_two_0300",
        pm12_4_2,
        ti_4_2,
        rb_4_2,
        expected_reason="missing_pnl",
        expected_currency="TWD",
        expected_realized=-30.495,
    )
    assert pm12_4_2["data"]["summary"]["instrument_breakdown"][0]["currency"] == "TWD"
    assert ti_4_2["last_fill"] is None

    _mgmt_4_05, pm12_4_05, ti_4_05, rb_4_05 = _r2_run_all_readers(binding, raw_4_two, snap="2026-12-12T05:00:00Z")
    _assert_all_unavailable("case4_0500", pm12_4_05, ti_4_05, rb_4_05, expected_reason="mixed_currency_without_fx")

    # Case 5: same-symbol overwrite: 01:59Z ABC/TWD (lfc=1) + 02:00Z book + 04:00Z ABC/USD (lfc=2)
    store_5 = _new_store(with_pre_cutoff_fill_currency=True)
    _project_fill(store_5, ev_id="fill-r9-5-0400", at="2026-12-12T04:00:00Z", symbol="ABC", currency="USD", ledger_fill_count=2)
    raw_5 = _get_raw(store_5)
    _mgmt_5, pm12_5, ti_5, rb_5 = _r2_run_all_readers(binding, raw_5, snap="2026-12-12T03:00:00Z")
    _assert_all_unavailable("case5_0300", pm12_5, ti_5, rb_5, expected_reason="fill_currency_cutoff_provenance_unresolved")
    assert pm12_5["data"]["summary"]["instrument_breakdown"][0]["currency"] is None
    assert ti_5["last_fill"] is None

    _mgmt_5_05, pm12_5_05, ti_5_05, rb_5_05 = _r2_run_all_readers(binding, raw_5, snap="2026-12-12T05:00:00Z")
    pm_sum_5_05 = pm12_5_05["data"]["summary"]
    bt_5_05 = rb_5_05["binding_telemetry"]
    for reader_label, status, reason, curr, rp, up, tp in (
        ("pm12", pm_sum_5_05["ledger_pnl_status"], pm_sum_5_05["ledger_pnl_unavailable_reason"], pm_sum_5_05["currency"], pm_sum_5_05["realized_pnl"], pm_sum_5_05["unrealized_pnl"], pm_sum_5_05["total_pnl"]),
        ("provider", ti_5_05["ledger_pnl_status"], ti_5_05["ledger_pnl_unavailable_reason"], ti_5_05["currency"], ti_5_05["realized_pnl"], ti_5_05["unrealized_pnl"], ti_5_05["pnl"]),
    ):
        assert status == "unavailable", f"case5_0500/{reader_label}: status={status}"
        assert reason == "missing_pnl", f"case5_0500/{reader_label}: reason={reason}"
        assert curr == "USD", f"case5_0500/{reader_label}: curr={curr}"
        assert rp == -30.495, f"case5_0500/{reader_label}: rp={rp}"
        assert up is None and tp is None, f"case5_0500/{reader_label}: leaked ({up}, {tp})"
    # paper_book_readback defaults expected_currency to TWD when starting_receipt/provisioned_book omit it.
    assert bt_5_05["ledger_pnl_status"] == "unavailable"
    assert bt_5_05["ledger_pnl_unavailable_reason"] == "currency_mismatch"
    assert bt_5_05["currency"] is None
    assert bt_5_05["realized_pnl"] is None and bt_5_05["unrealized_pnl"] is None and bt_5_05["pnl"] is None

    # Case 6: unattributed future fills without ledger_fill_count + 02:01Z TWD 2150 valuation
    store_6 = _new_store(with_pre_cutoff_fill_currency=False)
    _project_open_pnl(store_6, ev_id="pnl-r9-6-0201", at="2026-12-12T02:01:00Z", price=2150.0, pnl=69.505, currency="TWD")
    _project_fill(store_6, ev_id="fill-r9-6-0400", at="2026-12-12T04:00:00Z", symbol="XYZ", currency="USD", ledger_fill_count=None)
    _project_fill(store_6, ev_id="fill-r9-6-0410", at="2026-12-12T04:10:00Z", symbol="DEF", currency="TWD", ledger_fill_count=None)
    raw_6 = _get_raw(store_6)
    _mgmt_6, pm12_6, ti_6, rb_6 = _r2_run_all_readers(binding, raw_6, snap="2026-12-12T03:00:00Z")
    _assert_all_available("case6_0300", pm12_6, ti_6, rb_6)
    assert ti_6["last_fill"] is None

    _mgmt_6_05, pm12_6_05, ti_6_05, rb_6_05 = _r2_run_all_readers(binding, raw_6, snap="2026-12-12T05:00:00Z")
    _assert_all_unavailable("case6_0500", pm12_6_05, ti_6_05, rb_6_05, expected_reason="mixed_currency_without_fx")


def test_review_r10_unnumbered_fill_cutoff_provenance_both_orders() -> None:
    """PR #9103 R10 Finding 1: unnumbered fills never hide pre-cutoff conflicts or leak future currency."""
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_ledger_book import ROW_2330, heartbeat

    tenant_id = "tenant-parity"
    persona_id = "persona-parity"
    pool_id = "pool-parity"
    runtime_id = "rt-parity-1"
    binding_id = "rb-parity-1"
    binding = {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }
    row_abc = {
        **ROW_2330,
        "instrument_id": "eq:ABC",
        "symbol": "ABC",
        "normalised_underlying": "ABC",
        "quantity": 10.0,
        "average_entry_price": 2140.0,
        "costs": 30.495,
        "realized_pnl": 0.0,
    }

    def _project_fill(
        store: RuntimeSummaryProjectionStore,
        *,
        ev_id: str,
        at: str,
        symbol: str,
        currency: str,
        ledger_fill_count: int | None = None,
    ) -> None:
        metadata: dict = {"symbol": symbol, "currency": currency}
        if ledger_fill_count is not None:
            metadata["ledger_fill_count"] = ledger_fill_count
        store.project_event(
            {
                "event_id": ev_id,
                "event_type": "paper_fill_simulated",
                "created_at": at,
                "tenant_id": tenant_id,
                "runtime_id": runtime_id,
                "capital_pool_id": pool_id,
                "persona_id": persona_id,
                "binding_id": binding_id,
                "deployment_stage": "paper",
                "environment": "paper",
                "metrics": {
                    "symbol": symbol,
                    "fill_quantity": 10.0,
                    "fill_price": 2140.0,
                    "action": "buy",
                    "submitted_to_broker": False,
                },
                "metadata": metadata,
            }
        )

    def _new_store(*, with_pre_cutoff_fill_currency: bool = False) -> RuntimeSummaryProjectionStore:
        store = RuntimeSummaryProjectionStore(None)
        if with_pre_cutoff_fill_currency:
            _project_fill(
                store,
                ev_id="fill-r10-abc-pre-1",
                at="2026-12-12T01:59:00Z",
                symbol="ABC",
                currency="TWD",
                ledger_fill_count=1,
            )
        hb = heartbeat(
            {
                "initial_cash": 100_000.0,
                "cash": 78_569.505,
                "fill_count": 1,
                "ledger_revision": 5,
                "realized_pnl": 0.0,
                "total_costs": 30.495,
                "positions": [dict(row_abc)],
                "binding_lineage": [binding_id],
                "turnover_by_session": {"2026-12-12": 21_400.0},
                "unavailable_reason": None,
            },
            n=1,
            at="2026-12-12T02:00:00Z",
            binding=binding_id,
        )
        hb.update(
            tenant_id=tenant_id,
            runtime_id=runtime_id,
            capital_pool_id=pool_id,
            persona_id=persona_id,
        )
        store.project_event(hb)
        return store

    def _project_open_pnl(
        store: RuntimeSummaryProjectionStore,
        *,
        ev_id: str,
        at: str,
        price: float,
        pnl: float,
        currency: str,
    ) -> None:
        store.project_event(
            {
                "event_id": ev_id,
                "event_type": "pnl_snapshot",
                "created_at": at,
                "pnl_as_of": at,
                "tenant_id": tenant_id,
                "runtime_id": runtime_id,
                "capital_pool_id": pool_id,
                "persona_id": persona_id,
                "binding_id": binding_id,
                "deployment_stage": "paper",
                "environment": "paper",
                "metrics": {
                    "pnl": pnl,
                    "portfolio_value": 100_000.0 + pnl,
                    "cash": 78_569.505,
                    "initial_cash": 100_000.0,
                    "fill_count": 1,
                    "pnl_period_start_at": "2026-10-01T00:00:00Z",
                    "valuation_mark_count": 1,
                    "pnl_currency": currency,
                },
                "metadata": {
                    "valuation_method": "fill_cash_ledger_mark_to_market",
                    "mark_refs": [
                        {
                            "symbol": "ABC",
                            "price": price,
                            "as_of": at,
                            "source_ref": f"bars:{ev_id}",
                            "quote_currency": currency,
                        }
                    ],
                },
            }
        )

    def _get_raw(store: RuntimeSummaryProjectionStore) -> dict:
        raw = store.get(runtime_id, tenant_id=tenant_id)
        assert raw is not None
        return raw

    def _assert_all_unavailable(
        label: str,
        pm12_resp: dict,
        ti: dict,
        readback: dict,
        *,
        expected_reason: str,
        expected_currency: str | None = None,
        expected_realized: float | None = None,
    ) -> None:
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]
        for reader_label, status, reason, curr, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["ledger_pnl_unavailable_reason"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["ledger_pnl_unavailable_reason"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["ledger_pnl_unavailable_reason"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "unavailable", f"{label}/{reader_label}: status={status}"
            assert reason == expected_reason, f"{label}/{reader_label}: reason={reason}"
            assert curr == expected_currency, f"{label}/{reader_label}: curr={curr}"
            assert rp == expected_realized, f"{label}/{reader_label}: rp={rp}"
            assert up is None and tp is None, f"{label}/{reader_label}: leaked ({up}, {tp})"

    def _assert_all_available(
        label: str,
        pm12_resp: dict,
        ti: dict,
        readback: dict,
        *,
        currency: str = "TWD",
        realized: float = -30.495,
        unrealized: float = 100.0,
        total: float = 69.505,
    ) -> None:
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]
        for reader_label, status, curr, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "available", f"{label}/{reader_label}: status={status}"
            assert curr == currency, f"{label}/{reader_label}: curr={curr}"
            assert rp == realized, f"{label}/{reader_label}: rp={rp}"
            assert up == unrealized, f"{label}/{reader_label}: up={up}"
            assert tp == total, f"{label}/{reader_label}: tp={tp}"

    # Case 1A: pre-cutoff conflict preserved in both arrival orders + 05:00Z controls
    fills_1a = (
        ("fill-r10-1a-0210", "2026-12-12T02:10:00Z", "XYZ", "USD", 2),
        ("fill-r10-1a-0400", "2026-12-12T04:00:00Z", "DEF", "TWD", None),
    )
    for order_label, seq in (("chrono", fills_1a), ("rev", tuple(reversed(fills_1a)))):
        store = _new_store(with_pre_cutoff_fill_currency=False)
        _project_open_pnl(store, ev_id="pnl-r10-1a-0201", at="2026-12-12T02:01:00Z", price=2150.0, pnl=69.505, currency="TWD")
        for ev_id, at, sym, curr, lfc in seq:
            _project_fill(store, ev_id=ev_id, at=at, symbol=sym, currency=curr, ledger_fill_count=lfc)
        raw = _get_raw(store)
        _m, pm12_03, ti_03, rb_03 = _r2_run_all_readers(binding, raw, snap="2026-12-12T03:00:00Z")
        _assert_all_unavailable(f"1a_{order_label}_0300", pm12_03, ti_03, rb_03, expected_reason="mixed_currency_without_fx")
        _m, pm12_05, ti_05, rb_05 = _r2_run_all_readers(binding, raw, snap="2026-12-12T05:00:00Z")
        _assert_all_unavailable(f"1a_{order_label}_0500", pm12_05, ti_05, rb_05, expected_reason="mixed_currency_without_fx")

    # Case 1B: future unnumbered USD excluded in both arrival orders + 05:00Z controls
    fills_1b = (
        ("fill-r10-1b-0210", "2026-12-12T02:10:00Z", "DEF", "TWD", 2),
        ("fill-r10-1b-0400", "2026-12-12T04:00:00Z", "XYZ", "USD", None),
    )
    for order_label, seq in (("chrono", fills_1b), ("rev", tuple(reversed(fills_1b)))):
        store = _new_store(with_pre_cutoff_fill_currency=False)
        _project_open_pnl(store, ev_id="pnl-r10-1b-0201", at="2026-12-12T02:01:00Z", price=2150.0, pnl=69.505, currency="TWD")
        for ev_id, at, sym, curr, lfc in seq:
            _project_fill(store, ev_id=ev_id, at=at, symbol=sym, currency=curr, ledger_fill_count=lfc)
        raw = _get_raw(store)
        _m, pm12_03, ti_03, rb_03 = _r2_run_all_readers(binding, raw, snap="2026-12-12T03:00:00Z")
        _assert_all_available(f"1b_{order_label}_0300", pm12_03, ti_03, rb_03)
        _m, pm12_05, ti_05, rb_05 = _r2_run_all_readers(binding, raw, snap="2026-12-12T05:00:00Z")
        _assert_all_unavailable(f"1b_{order_label}_0500", pm12_05, ti_05, rb_05, expected_reason="mixed_currency_without_fx")

    # Case 1C: without valuation, future unnumbered ABC/TWD + late 02:10 DEF empty currency
    fills_1c = (
        ("fill-r10-1c-0400", "2026-12-12T04:00:00Z", "ABC", "TWD", None),
        ("fill-r10-1c-0210", "2026-12-12T02:10:00Z", "DEF", "", 2),
    )
    for order_label, seq in (("rev", fills_1c), ("chrono", tuple(reversed(fills_1c)))):
        store = _new_store(with_pre_cutoff_fill_currency=False)
        for ev_id, at, sym, curr, lfc in seq:
            _project_fill(store, ev_id=ev_id, at=at, symbol=sym, currency=curr, ledger_fill_count=lfc)
        raw = _get_raw(store)
        _m, pm12_03, ti_03, rb_03 = _r2_run_all_readers(binding, raw, snap="2026-12-12T03:00:00Z")
        _assert_all_unavailable(f"1c_{order_label}_0300", pm12_03, ti_03, rb_03, expected_reason="no_currency_fact")
        assert pm12_03["data"]["summary"]["instrument_breakdown"][0]["currency"] is None
        _m, pm12_05, ti_05, rb_05 = _r2_run_all_readers(binding, raw, snap="2026-12-12T05:00:00Z")
        _assert_all_unavailable(
            f"1c_{order_label}_0500",
            pm12_05,
            ti_05,
            rb_05,
            expected_reason="missing_pnl",
            expected_currency="TWD",
            expected_realized=-30.495,
        )

    # Case 1D_same_sym_rev: no valuation, 04:00 DEF/TWD unnumbered then 02:10 DEF empty currency lfc=2
    store_1d_sym = _new_store(with_pre_cutoff_fill_currency=False)
    _project_fill(store_1d_sym, ev_id="fill-r10-1d-sym-0400", at="2026-12-12T04:00:00Z", symbol="DEF", currency="TWD", ledger_fill_count=None)
    _project_fill(store_1d_sym, ev_id="fill-r10-1d-sym-0210", at="2026-12-12T02:10:00Z", symbol="DEF", currency="", ledger_fill_count=2)
    raw_1d_sym = _get_raw(store_1d_sym)
    _m, pm12_1ds_03, ti_1ds_03, rb_1ds_03 = _r2_run_all_readers(binding, raw_1d_sym, snap="2026-12-12T03:00:00Z")
    _assert_all_unavailable(
        "1d_same_sym_rev_0300",
        pm12_1ds_03,
        ti_1ds_03,
        rb_1ds_03,
        expected_reason="fill_currency_cutoff_provenance_unresolved",
    )
    _m, pm12_1ds_05, ti_1ds_05, rb_1ds_05 = _r2_run_all_readers(binding, raw_1d_sym, snap="2026-12-12T05:00:00Z")
    _assert_all_unavailable(
        "1d_same_sym_rev_0500",
        pm12_1ds_05,
        ti_1ds_05,
        rb_1ds_05,
        expected_reason="ambiguous_position_currency",
    )

    # Case 1D_multi_future_unnumbered: 02:10 XYZ/USD lfc=2 + 04:00 DEF/TWD unnumbered + 04:10 GHI/TWD unnumbered
    fills_1d_multi = (
        ("fill-r10-1dm-0210", "2026-12-12T02:10:00Z", "XYZ", "USD", 2),
        ("fill-r10-1dm-0400", "2026-12-12T04:00:00Z", "DEF", "TWD", None),
        ("fill-r10-1dm-0410", "2026-12-12T04:10:00Z", "GHI", "TWD", None),
    )
    for order_label, seq in (("chrono", fills_1d_multi), ("rev", tuple(reversed(fills_1d_multi)))):
        store = _new_store(with_pre_cutoff_fill_currency=False)
        _project_open_pnl(store, ev_id="pnl-r10-1dm-0201", at="2026-12-12T02:01:00Z", price=2150.0, pnl=69.505, currency="TWD")
        for ev_id, at, sym, curr, lfc in seq:
            _project_fill(store, ev_id=ev_id, at=at, symbol=sym, currency=curr, ledger_fill_count=lfc)
        raw = _get_raw(store)
        _m, pm12_03, ti_03, rb_03 = _r2_run_all_readers(binding, raw, snap="2026-12-12T03:00:00Z")
        expected_1dm_0300_reason = (
            "fill_currency_cutoff_provenance_unresolved"
            if order_label == "chrono"
            else "mixed_currency_without_fx"
        )
        _assert_all_unavailable(
            f"1d_multi_{order_label}_0300",
            pm12_03,
            ti_03,
            rb_03,
            expected_reason=expected_1dm_0300_reason,
        )
        _m, pm12_05, ti_05, rb_05 = _r2_run_all_readers(binding, raw, snap="2026-12-12T05:00:00Z")
        _assert_all_unavailable(
            f"1d_multi_{order_label}_0500",
            pm12_05,
            ti_05,
            rb_05,
            expected_reason="mixed_currency_without_fx",
        )

    # Case 1D_pre_book_plus_unnumbered_future_rev: 01:59 ABC/TWD lfc=1 + 02:00 book + 02:01 TWD val + 04:00 XYZ/USD unnumbered + 02:10 DEF/TWD lfc=2
    store_1d_pre = _new_store(with_pre_cutoff_fill_currency=True)
    _project_open_pnl(store_1d_pre, ev_id="pnl-r10-1dp-0201", at="2026-12-12T02:01:00Z", price=2150.0, pnl=69.505, currency="TWD")
    _project_fill(store_1d_pre, ev_id="fill-r10-1dp-0400", at="2026-12-12T04:00:00Z", symbol="XYZ", currency="USD", ledger_fill_count=None)
    _project_fill(store_1d_pre, ev_id="fill-r10-1dp-0210", at="2026-12-12T02:10:00Z", symbol="DEF", currency="TWD", ledger_fill_count=2)
    raw_1d_pre = _get_raw(store_1d_pre)
    _m, pm12_1dp_03, ti_1dp_03, rb_1dp_03 = _r2_run_all_readers(binding, raw_1d_pre, snap="2026-12-12T03:00:00Z")
    _assert_all_unavailable(
        "1d_pre_book_rev_0300",
        pm12_1dp_03,
        ti_1dp_03,
        rb_1dp_03,
        expected_reason="fill_currency_cutoff_provenance_unresolved",
    )
    _m, pm12_1dp_05, ti_1dp_05, rb_1dp_05 = _r2_run_all_readers(binding, raw_1d_pre, snap="2026-12-12T05:00:00Z")
    _assert_all_unavailable(
        "1d_pre_book_rev_0500",
        pm12_1dp_05,
        ti_1dp_05,
        rb_1dp_05,
        expected_reason="mixed_currency_without_fx",
    )


def test_review_r10_refused_ledger_never_leaks_raw_total_trades() -> None:
    """PR #9103 R10 Finding 2: refused ledgers never leak raw total_trades across future fills."""
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_ledger_book import REFUSED, ROW_2330, heartbeat

    tenant_id = "tenant-parity"
    persona_id = "persona-parity"
    pool_id = "pool-parity"
    runtime_id = "rt-parity-1"
    binding_id = "rb-parity-1"
    binding = {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }
    row_abc = {
        **ROW_2330,
        "instrument_id": "eq:ABC",
        "symbol": "ABC",
        "normalised_underlying": "ABC",
        "quantity": 10.0,
        "average_entry_price": 2140.0,
        "costs": 30.495,
        "realized_pnl": 0.0,
    }

    def _project_fill(
        store: RuntimeSummaryProjectionStore,
        *,
        ev_id: str,
        at: str,
        symbol: str,
        currency: str,
        ledger_fill_count: int | None = None,
    ) -> None:
        metadata: dict = {"symbol": symbol, "currency": currency}
        if ledger_fill_count is not None:
            metadata["ledger_fill_count"] = ledger_fill_count
        store.project_event(
            {
                "event_id": ev_id,
                "event_type": "paper_fill_simulated",
                "created_at": at,
                "tenant_id": tenant_id,
                "runtime_id": runtime_id,
                "capital_pool_id": pool_id,
                "persona_id": persona_id,
                "binding_id": binding_id,
                "deployment_stage": "paper",
                "environment": "paper",
                "metrics": {
                    "symbol": symbol,
                    "fill_quantity": 10.0,
                    "fill_price": 2140.0,
                    "action": "buy",
                    "submitted_to_broker": False,
                },
                "metadata": metadata,
            }
        )

    def _project_hb(store: RuntimeSummaryProjectionStore, account_facts: dict, *, n: int, at: str) -> None:
        hb = heartbeat(account_facts, n=n, at=at, binding=binding_id)
        hb.update(
            tenant_id=tenant_id,
            runtime_id=runtime_id,
            capital_pool_id=pool_id,
            persona_id=persona_id,
        )
        store.project_event(hb)

    store = RuntimeSummaryProjectionStore(None)
    _project_fill(
        store,
        ev_id="fill-r10-ref-abc-1",
        at="2026-12-12T01:59:00Z",
        symbol="ABC",
        currency="TWD",
        ledger_fill_count=1,
    )
    _project_hb(
        store,
        {
            "initial_cash": 100_000.0,
            "cash": 78_569.505,
            "fill_count": 1,
            "ledger_revision": 5,
            "realized_pnl": 0.0,
            "total_costs": 30.495,
            "positions": [dict(row_abc)],
            "binding_lineage": [binding_id],
            "turnover_by_session": {"2026-12-12": 21_400.0},
            "unavailable_reason": None,
        },
        n=1,
        at="2026-12-12T02:00:00Z",
    )
    _project_hb(store, dict(REFUSED), n=2, at="2026-12-12T02:05:00Z")

    def _assert_refused_no_trade_leak(label: str, pm12_resp: dict, ti: dict, rb: dict, *, expect_last_fill_sym: str | None) -> None:
        pm_sum = pm12_resp["data"]["summary"]
        pm_item = pm12_resp["data"]["items"][0]
        bt = rb["binding_telemetry"]
        for reader_label, status, reason, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["ledger_pnl_unavailable_reason"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["ledger_pnl_unavailable_reason"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["ledger_pnl_unavailable_reason"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "unavailable", f"{label}/{reader_label}: status={status}"
            assert reason == "paper_ledger_persist_error", f"{label}/{reader_label}: reason={reason}"
            assert rp is None and up is None and tp is None, f"{label}/{reader_label}: leaked ({rp}, {up}, {tp})"

        assert ti["total_trades"] is None, f"{label}/provider: leaked total_trades={ti['total_trades']}"
        assert "total_trades" in ti["not_provided_fields"], f"{label}/provider: missing total_trades in not_provided_fields"
        if expect_last_fill_sym is None:
            assert ti["last_fill"] is None, f"{label}/provider: leaked last_fill={ti['last_fill']}"
        else:
            assert ti["last_fill"] is not None and ti["last_fill"]["symbol"] == expect_last_fill_sym

        assert pm_sum["total_trades"] is None, f"{label}/pm12: leaked summary.total_trades={pm_sum['total_trades']}"
        assert pm_sum["unavailable_reasons"]["total_trades"] == "paper_ledger_persist_error"
        assert pm_item["metrics"]["total_trades"] is None, f"{label}/pm12: leaked item.total_trades={pm_item['metrics']['total_trades']}"

    # Before future fills (raw total_trades=1)
    raw_0 = store.get(runtime_id, tenant_id=tenant_id)
    assert raw_0 is not None and raw_0["total_trades"] == 1
    _m, pm12_0, ti_0, rb_0 = _r2_run_all_readers(binding, raw_0, snap="2026-12-12T03:00:00Z")
    _assert_refused_no_trade_leak("ref_before_future_0300", pm12_0, ti_0, rb_0, expect_last_fill_sym="ABC")

    # After 04:02 XYZ/TWD lfc=2 (raw total_trades=2)
    _project_fill(store, ev_id="fill-r10-ref-xyz-2", at="2026-12-12T04:02:00Z", symbol="XYZ", currency="TWD", ledger_fill_count=2)
    raw_2 = store.get(runtime_id, tenant_id=tenant_id)
    assert raw_2 is not None and raw_2["total_trades"] == 2
    _m, pm12_2, ti_2, rb_2 = _r2_run_all_readers(binding, raw_2, snap="2026-12-12T03:00:00Z")
    _assert_refused_no_trade_leak("ref_after_0402_0300", pm12_2, ti_2, rb_2, expect_last_fill_sym=None)

    # After 04:03 XYZ/TWD lfc=3 (raw total_trades=3)
    _project_fill(store, ev_id="fill-r10-ref-xyz-3", at="2026-12-12T04:03:00Z", symbol="XYZ", currency="TWD", ledger_fill_count=3)
    raw_3 = store.get(runtime_id, tenant_id=tenant_id)
    assert raw_3 is not None and raw_3["total_trades"] == 3
    _m, pm12_3, ti_3, rb_3 = _r2_run_all_readers(binding, raw_3, snap="2026-12-12T03:00:00Z")
    _assert_refused_no_trade_leak("ref_after_0403_0300", pm12_3, ti_3, rb_3, expect_last_fill_sym=None)

    # 05:00Z control while still refused
    _m, pm12_3_05, ti_3_05, rb_3_05 = _r2_run_all_readers(binding, raw_3, snap="2026-12-12T05:00:00Z")
    _assert_refused_no_trade_leak("ref_after_0403_0500", pm12_3_05, ti_3_05, rb_3_05, expect_last_fill_sym="XYZ")
    assert ti_3_05["last_fill"]["at"] == "2026-12-12T04:03:00Z"

    # Recovery control: newer valid book at 04:05Z (rev=6, fill_count=3) + 04:06Z TWD valuation
    _project_hb(
        store,
        {
            "initial_cash": 100_000.0,
            "cash": 78_569.505,
            "fill_count": 3,
            "ledger_revision": 6,
            "realized_pnl": 0.0,
            "total_costs": 30.495,
            "positions": [dict(row_abc)],
            "binding_lineage": [binding_id],
            "turnover_by_session": {"2026-12-12": 21_400.0},
            "unavailable_reason": None,
        },
        n=3,
        at="2026-12-12T04:05:00Z",
    )
    store.project_event(
        {
            "event_id": "pnl-r10-ref-rec-0406",
            "event_type": "pnl_snapshot",
            "created_at": "2026-12-12T04:06:00Z",
            "pnl_as_of": "2026-12-12T04:06:00Z",
            "tenant_id": tenant_id,
            "runtime_id": runtime_id,
            "capital_pool_id": pool_id,
            "persona_id": persona_id,
            "binding_id": binding_id,
            "deployment_stage": "paper",
            "environment": "paper",
            "metrics": {
                "pnl": 69.505,
                "portfolio_value": 100_069.505,
                "cash": 78_569.505,
                "initial_cash": 100_000.0,
                "fill_count": 3,
                "pnl_period_start_at": "2026-10-01T00:00:00Z",
                "valuation_mark_count": 1,
                "pnl_currency": "TWD",
            },
            "metadata": {
                "valuation_method": "fill_cash_ledger_mark_to_market",
                "mark_refs": [
                    {
                        "symbol": "ABC",
                        "price": 2150.0,
                        "as_of": "2026-12-12T04:06:00Z",
                        "source_ref": "bars:pnl-r10-ref-rec-0406",
                        "quote_currency": "TWD",
                    }
                ],
            },
        }
    )
    raw_rec = store.get(runtime_id, tenant_id=tenant_id)
    assert raw_rec is not None

    _m, pm12_rec_03, ti_rec_03, rb_rec_03 = _r2_run_all_readers(binding, raw_rec, snap="2026-12-12T03:00:00Z")
    assert pm12_rec_03["data"]["summary"]["ledger_pnl_unavailable_reason"] == "ledger_book_after_snapshot_cutoff"
    assert ti_rec_03["ledger_pnl_unavailable_reason"] == "ledger_book_after_snapshot_cutoff"
    assert rb_rec_03["binding_telemetry"]["ledger_pnl_unavailable_reason"] == "ledger_book_after_snapshot_cutoff"
    assert ti_rec_03["total_trades"] is None
    assert pm12_rec_03["data"]["summary"]["total_trades"] is None

    _m, pm12_rec_05, ti_rec_05, rb_rec_05 = _r2_run_all_readers(binding, raw_rec, snap="2026-12-12T05:00:00Z")
    assert pm12_rec_05["data"]["summary"]["ledger_pnl_status"] == "available"
    assert ti_rec_05["ledger_pnl_status"] == "available"
    assert rb_rec_05["binding_telemetry"]["ledger_pnl_status"] == "available"
    assert ti_rec_05["total_trades"] == 3
    assert pm12_rec_05["data"]["summary"]["total_trades"] == 3
    assert pm12_rec_05["data"]["items"][0]["metrics"]["total_trades"] == 3


def test_review_r11_same_symbol_cross_cutoff_fill_currency_provenance_both_orders() -> None:
    """PR #9103 R11: same-symbol cross-cutoff fills must never resolve via last_fill alone."""
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_ledger_book import ROW_2330, heartbeat

    tenant_id = "tenant-parity"
    persona_id = "persona-parity"
    pool_id = "pool-parity"
    runtime_id = "rt-parity-1"
    binding_id = "rb-parity-1"
    binding = {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }
    row_abc = {
        **ROW_2330,
        "instrument_id": "eq:ABC",
        "symbol": "ABC",
        "normalised_underlying": "ABC",
        "quantity": 10.0,
        "average_entry_price": 2140.0,
        "costs": 30.495,
        "realized_pnl": 0.0,
    }

    def _project_fill(
        store: RuntimeSummaryProjectionStore,
        *,
        ev_id: str,
        at: str,
        symbol: str,
        currency: str,
        ledger_fill_count: int | None = None,
    ) -> None:
        metadata: dict = {"symbol": symbol, "currency": currency}
        if ledger_fill_count is not None:
            metadata["ledger_fill_count"] = ledger_fill_count
        store.project_event(
            {
                "event_id": ev_id,
                "event_type": "paper_fill_simulated",
                "created_at": at,
                "tenant_id": tenant_id,
                "runtime_id": runtime_id,
                "capital_pool_id": pool_id,
                "persona_id": persona_id,
                "binding_id": binding_id,
                "deployment_stage": "paper",
                "environment": "paper",
                "metrics": {
                    "symbol": symbol,
                    "fill_quantity": 10.0,
                    "fill_price": 2140.0,
                    "action": "buy",
                    "submitted_to_broker": False,
                },
                "metadata": metadata,
            }
        )

    def _new_store(*, pre_fill: tuple[str, str, str, str, int | None] | None = None) -> RuntimeSummaryProjectionStore:
        store = RuntimeSummaryProjectionStore(None)
        if pre_fill is not None:
            ev_id, at, symbol, currency, lfc = pre_fill
            _project_fill(
                store,
                ev_id=ev_id,
                at=at,
                symbol=symbol,
                currency=currency,
                ledger_fill_count=lfc,
            )
        hb = heartbeat(
            {
                "initial_cash": 100_000.0,
                "cash": 78_569.505,
                "fill_count": 1,
                "ledger_revision": 5,
                "realized_pnl": 0.0,
                "total_costs": 30.495,
                "positions": [dict(row_abc)],
                "binding_lineage": [binding_id],
                "turnover_by_session": {"2026-12-12": 21_400.0},
                "unavailable_reason": None,
            },
            n=1,
            at="2026-12-12T02:00:00Z",
            binding=binding_id,
        )
        hb.update(
            tenant_id=tenant_id,
            runtime_id=runtime_id,
            capital_pool_id=pool_id,
            persona_id=persona_id,
        )
        store.project_event(hb)
        return store

    def _project_open_pnl(
        store: RuntimeSummaryProjectionStore,
        *,
        ev_id: str,
        at: str,
        price: float,
        pnl: float,
        currency: str,
    ) -> None:
        store.project_event(
            {
                "event_id": ev_id,
                "event_type": "pnl_snapshot",
                "created_at": at,
                "pnl_as_of": at,
                "tenant_id": tenant_id,
                "runtime_id": runtime_id,
                "capital_pool_id": pool_id,
                "persona_id": persona_id,
                "binding_id": binding_id,
                "deployment_stage": "paper",
                "environment": "paper",
                "metrics": {
                    "pnl": pnl,
                    "portfolio_value": 100_000.0 + pnl,
                    "cash": 78_569.505,
                    "initial_cash": 100_000.0,
                    "fill_count": 1,
                    "pnl_period_start_at": "2026-10-01T00:00:00Z",
                    "valuation_mark_count": 1,
                    "pnl_currency": currency,
                },
                "metadata": {
                    "valuation_method": "fill_cash_ledger_mark_to_market",
                    "mark_refs": [
                        {
                            "symbol": "ABC",
                            "price": price,
                            "as_of": at,
                            "source_ref": f"bars:{ev_id}",
                            "quote_currency": currency,
                        }
                    ],
                },
            }
        )

    def _get_raw(store: RuntimeSummaryProjectionStore) -> dict:
        raw = store.get(runtime_id, tenant_id=tenant_id)
        assert raw is not None
        return raw

    def _assert_all_unavailable(
        label: str,
        pm12_resp: dict,
        ti: dict,
        readback: dict,
        *,
        expected_reason: str,
    ) -> None:
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]
        for reader_label, status, reason, curr, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["ledger_pnl_unavailable_reason"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["ledger_pnl_unavailable_reason"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["ledger_pnl_unavailable_reason"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "unavailable", f"{label}/{reader_label}: status={status}"
            assert reason == expected_reason, f"{label}/{reader_label}: reason={reason}"
            assert curr is None, f"{label}/{reader_label}: curr={curr}"
            assert rp is None and up is None and tp is None, f"{label}/{reader_label}: leaked ({rp}, {up}, {tp})"

    def _assert_all_available(
        label: str,
        pm12_resp: dict,
        ti: dict,
        readback: dict,
        *,
        currency: str = "TWD",
        realized: float = -30.495,
        unrealized: float = 100.0,
        total: float = 69.505,
    ) -> None:
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]
        for reader_label, status, curr, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "available", f"{label}/{reader_label}: status={status}"
            assert curr == currency, f"{label}/{reader_label}: curr={curr}"
            assert rp == realized, f"{label}/{reader_label}: rp={rp}"
            assert up == unrealized, f"{label}/{reader_label}: up={up}"
            assert tp == total, f"{label}/{reader_label}: tp={tp}"

    # Baseline pre-append: 02:01 ABC/TWD val + 02:10 XYZ/USD lfc=2 -> 03:00Z mixed_currency_without_fx
    store_base = _new_store()
    _project_open_pnl(store_base, ev_id="pnl-r11-base-0201", at="2026-12-12T02:01:00Z", price=2150.0, pnl=69.505, currency="TWD")
    _project_fill(store_base, ev_id="fill-r11-base-0210", at="2026-12-12T02:10:00Z", symbol="XYZ", currency="USD", ledger_fill_count=2)
    raw_base = _get_raw(store_base)
    assert raw_base["_currency_by_symbol"]["XYZ"] == "USD"
    _m, pm12_b, ti_b, rb_b = _r2_run_all_readers(binding, raw_base, snap="2026-12-12T03:00:00Z")
    _assert_all_unavailable("baseline_0300", pm12_b, ti_b, rb_b, expected_reason="mixed_currency_without_fx")

    # Cases 1-5: same-symbol XYZ across cutoff in both arrival orders
    cases = (
        (
            "case1_num_2_3_usd_usd",
            (
                ("fill-r11-c1-0210", "2026-12-12T02:10:00Z", "XYZ", "USD", 2),
                ("fill-r11-c1-0400", "2026-12-12T04:00:00Z", "XYZ", "USD", 3),
            ),
        ),
        (
            "case2_num_2_3_usd_blank",
            (
                ("fill-r11-c2-0210", "2026-12-12T02:10:00Z", "XYZ", "USD", 2),
                ("fill-r11-c2-0400", "2026-12-12T04:00:00Z", "XYZ", "", 3),
            ),
        ),
        (
            "case3_unnum_usd_usd",
            (
                ("fill-r11-c3-0210", "2026-12-12T02:10:00Z", "XYZ", "USD", None),
                ("fill-r11-c3-0400", "2026-12-12T04:00:00Z", "XYZ", "USD", None),
            ),
        ),
        (
            "case4_unnum_usd_blank",
            (
                ("fill-r11-c4-0210", "2026-12-12T02:10:00Z", "XYZ", "USD", None),
                ("fill-r11-c4-0400", "2026-12-12T04:00:00Z", "XYZ", "", None),
            ),
        ),
        (
            "case5a_mixed_num_pre_blank_post",
            (
                ("fill-r11-c5a-0210", "2026-12-12T02:10:00Z", "XYZ", "USD", 2),
                ("fill-r11-c5a-0400", "2026-12-12T04:00:00Z", "XYZ", "", None),
            ),
        ),
        (
            "case5b_mixed_unnum_pre_num_blank_post",
            (
                ("fill-r11-c5b-0210", "2026-12-12T02:10:00Z", "XYZ", "USD", None),
                ("fill-r11-c5b-0400", "2026-12-12T04:00:00Z", "XYZ", "", 2),
            ),
        ),
    )
    for case_label, fills_seq in cases:
        for order_label, seq in (("chrono", fills_seq), ("rev", tuple(reversed(fills_seq)))):
            store = _new_store()
            _project_open_pnl(
                store,
                ev_id=f"pnl-r11-{case_label}-{order_label}",
                at="2026-12-12T02:01:00Z",
                price=2150.0,
                pnl=69.505,
                currency="TWD",
            )
            for ev_id, at, sym, curr, lfc in seq:
                _project_fill(store, ev_id=ev_id, at=at, symbol=sym, currency=curr, ledger_fill_count=lfc)
            raw = _get_raw(store)
            assert raw["_currency_by_symbol"]["XYZ"] == "USD", f"{case_label}/{order_label}: missing XYZ=USD"
            _m, pm12_03, ti_03, rb_03 = _r2_run_all_readers(binding, raw, snap="2026-12-12T03:00:00Z")
            _assert_all_unavailable(
                f"{case_label}_{order_label}_0300",
                pm12_03,
                ti_03,
                rb_03,
                expected_reason="fill_currency_cutoff_provenance_unresolved",
            )
            _m, pm12_05, ti_05, rb_05 = _r2_run_all_readers(binding, raw, snap="2026-12-12T05:00:00Z")
            _assert_all_unavailable(
                f"{case_label}_{order_label}_0500",
                pm12_05,
                ti_05,
                rb_05,
                expected_reason="mixed_currency_without_fx",
            )

    # Case 6: pre-book same-symbol conflict (01:59 XYZ/USD lfc=1 + 02:00 book + 02:01 ABC/TWD val + 04:00 XYZ/USD lfc=2)
    store_6 = _new_store(pre_fill=("fill-r11-c6-0159", "2026-12-12T01:59:00Z", "XYZ", "USD", 1))
    _project_open_pnl(store_6, ev_id="pnl-r11-c6-0201", at="2026-12-12T02:01:00Z", price=2150.0, pnl=69.505, currency="TWD")
    _project_fill(store_6, ev_id="fill-r11-c6-0400", at="2026-12-12T04:00:00Z", symbol="XYZ", currency="USD", ledger_fill_count=2)
    raw_6 = _get_raw(store_6)
    assert raw_6["_currency_by_symbol"]["XYZ"] == "USD"
    _m, pm12_6_03, ti_6_03, rb_6_03 = _r2_run_all_readers(binding, raw_6, snap="2026-12-12T03:00:00Z")
    _assert_all_unavailable(
        "case6_pre_book_0300",
        pm12_6_03,
        ti_6_03,
        rb_6_03,
        expected_reason="fill_currency_cutoff_provenance_unresolved",
    )
    _m, pm12_6_05, ti_6_05, rb_6_05 = _r2_run_all_readers(binding, raw_6, snap="2026-12-12T05:00:00Z")
    _assert_all_unavailable(
        "case6_pre_book_0500",
        pm12_6_05,
        ti_6_05,
        rb_6_05,
        expected_reason="mixed_currency_without_fx",
    )

    # Case 7 (control): ONLY future 04:00 XYZ/USD (lfc=2 and lfc=None) -> 03:00Z available TWD, 05:00Z mixed
    for lfc_label, lfc_val in (("lfc2", 2), ("unnum", None)):
        store_7 = _new_store()
        _project_open_pnl(
            store_7,
            ev_id=f"pnl-r11-c7-{lfc_label}",
            at="2026-12-12T02:01:00Z",
            price=2150.0,
            pnl=69.505,
            currency="TWD",
        )
        _project_fill(
            store_7,
            ev_id=f"fill-r11-c7-{lfc_label}-0400",
            at="2026-12-12T04:00:00Z",
            symbol="XYZ",
            currency="USD",
            ledger_fill_count=lfc_val,
        )
        raw_7 = _get_raw(store_7)
        _m, pm12_7_03, ti_7_03, rb_7_03 = _r2_run_all_readers(binding, raw_7, snap="2026-12-12T03:00:00Z")
        _assert_all_available(f"case7_{lfc_label}_0300", pm12_7_03, ti_7_03, rb_7_03)
        _m, pm12_7_05, ti_7_05, rb_7_05 = _r2_run_all_readers(binding, raw_7, snap="2026-12-12T05:00:00Z")
        _assert_all_unavailable(
            f"case7_{lfc_label}_0500",
            pm12_7_05,
            ti_7_05,
            rb_7_05,
            expected_reason="mixed_currency_without_fx",
        )


def test_review_r12_versioned_ledger_requires_valid_valuation_and_book_fill_count() -> None:
    """PR #9103 R12: versioned ledger requires valid matching book & valuation fill counts (no summary fallback or raw.pnl)."""
    import copy
    from services.control_plane.bff.tests.test_trading_performance_ledger_book import (
        _binding as ledger_book_binding,
        _replay_flat_book,
    )
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_ledger_book import facts, heartbeat

    snap = "2026-12-12T03:00:00Z"

    def _assert_rejected(
        label: str,
        mgmt: dict,
        pm12_resp: dict,
        ti: dict,
        readback: dict,
        *,
        expected_reason: str,
        expected_cash: float = 1_000_195.0,
        expect_total_trades_none: bool = False,
    ) -> None:
        assert mgmt["currency"] == "TWD", f"{label}/mgmt: curr={mgmt['currency']}"
        assert mgmt["realized_pnl"] == 195.0, f"{label}/mgmt: rp={mgmt['realized_pnl']}"
        assert mgmt["unrealized_pnl"] is None and mgmt["pnl"] is None, f"{label}/mgmt: leaked ({mgmt['unrealized_pnl']}, {mgmt['pnl']})"
        assert mgmt["unavailable_reasons"]["pnl"] == expected_reason, f"{label}/mgmt: pnl reason={mgmt['unavailable_reasons']}"
        assert mgmt["unavailable_reasons"]["unrealized_pnl"] == expected_reason, f"{label}/mgmt: up reason={mgmt['unavailable_reasons']}"

        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]
        for reader_label, status, reason, curr, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["ledger_pnl_unavailable_reason"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["ledger_pnl_unavailable_reason"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["ledger_pnl_unavailable_reason"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "unavailable", f"{label}/{reader_label}: status={status}"
            assert reason == expected_reason, f"{label}/{reader_label}: reason={reason}"
            assert curr == "TWD", f"{label}/{reader_label}: curr={curr}"
            assert rp == 195.0, f"{label}/{reader_label}: rp={rp}"
            assert up is None and tp is None, f"{label}/{reader_label}: leaked ({up}, {tp})"
        assert bt["unavailable_reason"] == expected_reason, f"{label}/readback: unavailable_reason={bt['unavailable_reason']}"
        assert bt["cash"] == expected_cash, f"{label}/readback: cash={bt['cash']}"
        assert bt["equity"] is None, f"{label}/readback: equity={bt['equity']}"
        if expect_total_trades_none:
            assert pm_sum["total_trades"] is None, f"{label}/pm12: total_trades={pm_sum['total_trades']}"
            assert ti["total_trades"] is None, f"{label}/provider: total_trades={ti['total_trades']}"

    def _assert_recovered(
        label: str,
        mgmt: dict,
        pm12_resp: dict,
        ti: dict,
        readback: dict,
        *,
        expected_cash: float = 1_000_195.0,
    ) -> None:
        assert mgmt["currency"] == "TWD", f"{label}/mgmt: curr={mgmt['currency']}"
        assert mgmt["realized_pnl"] == 195.0, f"{label}/mgmt: rp={mgmt['realized_pnl']}"
        assert mgmt["unrealized_pnl"] == 0.0, f"{label}/mgmt: up={mgmt['unrealized_pnl']}"
        assert mgmt["pnl"] == 195.0, f"{label}/mgmt: pnl={mgmt['pnl']}"
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]
        for reader_label, status, curr, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "available", f"{label}/{reader_label}: status={status}"
            assert curr == "TWD", f"{label}/{reader_label}: curr={curr}"
            assert rp == 195.0 and up == 0.0 and tp == 195.0, f"{label}/{reader_label}: ({rp}, {up}, {tp})"
        assert bt["cash"] == expected_cash, f"{label}/readback: cash={bt['cash']}"
        assert bt["equity"] == expected_cash, f"{label}/readback: equity={bt['equity']}"

    # 1 & 2: drawdown_snapshot and runtime_state_snapshot carrying scalar pnl=95 without pnl_snapshot
    tenant_id = "tenant-parity"
    persona_id = "persona-parity"
    pool_id = "pool-parity"
    runtime_id = "rt-parity-1"
    binding_id = "rb-parity-1"
    binding = {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }

    for ev_type in ("drawdown_snapshot", "runtime_state_snapshot"):
        store = RuntimeSummaryProjectionStore(None)
        published = facts(6, cash=1_000_195.0, rows=(), binding_lineage=(binding_id,))
        published.update(initial_cash=1_000_000.0, fill_count=4, realized_pnl=200.0, total_costs=5.0)
        hb = heartbeat(published, n=6, binding=binding_id, at="2026-12-12T02:00:00Z")
        hb.update(
            tenant_id=tenant_id,
            runtime_id=runtime_id,
            capital_pool_id=pool_id,
            persona_id=persona_id,
        )
        store.project_event(hb)
        store.project_event(
            {
                "event_id": f"ev-r12-{ev_type}",
                "event_type": ev_type,
                "created_at": "2026-12-12T02:01:00Z",
                "tenant_id": tenant_id,
                "runtime_id": runtime_id,
                "capital_pool_id": pool_id,
                "persona_id": persona_id,
                "binding_id": binding_id,
                "deployment_stage": "paper",
                "environment": "paper",
                "metrics": {"pnl": 95.0, "pnl_currency": "TWD"},
                "metadata": {},
            }
        )
        raw_scalar = store.get(runtime_id, tenant_id=tenant_id)
        assert raw_scalar is not None
        mgmt, pm12_resp, ti, readback = _r2_run_all_readers(binding, raw_scalar, snap=snap)
        _assert_rejected(
            f"{ev_type}_scalar_only",
            mgmt,
            pm12_resp,
            ti,
            readback,
            expected_reason="ledger_valuation_fill_count_unavailable",
        )

        # Matching 02:03Z pnl_snapshot recovers cleanly across Management and all 3 Agora readers.
        store.project_event(
            {
                "event_id": f"ev-r12-{ev_type}-recover",
                "event_type": "pnl_snapshot",
                "created_at": "2026-12-12T02:03:00Z",
                "pnl_as_of": "2026-12-12T02:03:00Z",
                "tenant_id": tenant_id,
                "runtime_id": runtime_id,
                "capital_pool_id": pool_id,
                "persona_id": persona_id,
                "binding_id": binding_id,
                "deployment_stage": "paper",
                "environment": "paper",
                "metrics": {
                    "pnl": 195.0,
                    "portfolio_value": 1_000_195.0,
                    "cash": 1_000_195.0,
                    "initial_cash": 1_000_000.0,
                    "fill_count": 4,
                    "pnl_currency": "TWD",
                    "pnl_period_start_at": "2026-10-01T00:00:00Z",
                    "valuation_mark_count": 0,
                },
                "metadata": {
                    "valuation_method": "fill_cash_ledger_mark_to_market",
                    "mark_refs": [],
                },
            }
        )
        raw_rec = store.get(runtime_id, tenant_id=tenant_id)
        assert raw_rec is not None
        mgmt_r, pm12_r, ti_r, rb_r = _r2_run_all_readers(binding, raw_rec, snap=snap)
        _assert_recovered(f"{ev_type}_recovered", mgmt_r, pm12_r, ti_r, rb_r)

    # 3: _replay_flat_book(revalued=True/False, reverse=False/True) parity with Management
    rb_id = "rt-ad81501b"
    rb_binding = {**ledger_book_binding(rb_id), "tenant_id": "default"}
    rb_kwargs = {
        "snap": snap,
        "tenant_id": "default",
        "persona_id": rb_binding["persona_id"],
        "pool_id": rb_binding["capital_pool_id"],
        "runtime_id": rb_id,
    }

    for reverse in (False, True):
        raw_ok = _replay_flat_book(revalued=True, reverse=reverse)
        assert raw_ok["ledger_fill_count"] == 4
        mgmt_ok, pm12_ok, ti_ok, rb_ok = _r2_run_all_readers(rb_binding, raw_ok, **rb_kwargs)
        _assert_recovered(f"replay_ok_rev_{reverse}", mgmt_ok, pm12_ok, ti_ok, rb_ok)

        # Delete quarter_equity_observations -> raw.pnl cannot substitute
        raw_no_obs = copy.deepcopy(raw_ok)
        del raw_no_obs["quarter_equity_observations"]
        mgmt_no, pm12_no, ti_no, rb_no = _r2_run_all_readers(rb_binding, raw_no_obs, **rb_kwargs)
        _assert_rejected(
            f"replay_no_obs_rev_{reverse}",
            mgmt_no,
            pm12_no,
            ti_no,
            rb_no,
            expected_reason="ledger_valuation_fill_count_unavailable",
        )

        # Missing or unusable account_facts.fill_count must NOT fall back to summary ledger_fill_count
        for label_val, mutate in (
            ("deleted", lambda af: af.pop("fill_count", None)),
            ("none", lambda af: af.__setitem__("fill_count", None)),
            ("true", lambda af: af.__setitem__("fill_count", True)),
            ("false", lambda af: af.__setitem__("fill_count", False)),
            ("neg", lambda af: af.__setitem__("fill_count", -1)),
            ("float", lambda af: af.__setitem__("fill_count", 4.0)),
            ("str", lambda af: af.__setitem__("fill_count", "4")),
        ):
            raw_bad_book = copy.deepcopy(raw_ok)
            assert raw_bad_book["ledger_fill_count"] == 4
            mutate(raw_bad_book["ledger_book"]["account_facts"])
            mgmt_b, pm12_b, ti_b, rb_b = _r2_run_all_readers(rb_binding, raw_bad_book, **rb_kwargs)
            _assert_rejected(
                f"replay_book_fc_{label_val}_rev_{reverse}",
                mgmt_b,
                pm12_b,
                ti_b,
                rb_b,
                expected_reason="ledger_valuation_fill_count_unavailable",
                expect_total_trades_none=True,
            )

        # Missing or unusable valuation observation fill_count must be rejected
        for label_val, mutate in (
            ("deleted", lambda obs: obs.pop("fill_count", None)),
            ("none", lambda obs: obs.__setitem__("fill_count", None)),
            ("true", lambda obs: obs.__setitem__("fill_count", True)),
            ("neg", lambda obs: obs.__setitem__("fill_count", -1)),
            ("float", lambda obs: obs.__setitem__("fill_count", 4.0)),
            ("str", lambda obs: obs.__setitem__("fill_count", "4")),
        ):
            raw_bad_obs = copy.deepcopy(raw_ok)
            mutate(raw_bad_obs["quarter_equity_observations"][-1])
            mgmt_o, pm12_o, ti_o, rb_o = _r2_run_all_readers(rb_binding, raw_bad_obs, **rb_kwargs)
            _assert_rejected(
                f"replay_obs_fc_{label_val}_rev_{reverse}",
                mgmt_o,
                pm12_o,
                ti_o,
                rb_o,
                expected_reason="ledger_valuation_fill_count_unavailable",
            )

        # Stale valuation (fill_count=2 vs book fill_count=4) -> ledger_valuation_fill_count_mismatch
        raw_stale = _replay_flat_book(revalued=False, reverse=reverse)
        mgmt_s, pm12_s, ti_s, rb_s = _r2_run_all_readers(rb_binding, raw_stale, **rb_kwargs)
        _assert_rejected(
            f"replay_stale_rev_{reverse}",
            mgmt_s,
            pm12_s,
            ti_s,
            rb_s,
            expected_reason="ledger_valuation_fill_count_mismatch",
        )


def test_review_r13_mark_observed_at_respects_snapshot_at_cutoff() -> None:
    """PR #9103 R13: mark observed_at / mark_observed_at after snapshot_at must not leak."""
    import copy
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_ledger_book import ROW_2330, heartbeat

    tenant_id = "tenant-parity"
    persona_id = "persona-parity"
    pool_id = "pool-parity"
    runtime_id = "rt-parity-1"
    binding_id = "rb-parity-1"
    binding = {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }
    row_abc = {
        **ROW_2330,
        "instrument_id": "eq:ABC",
        "symbol": "ABC",
        "normalised_underlying": "ABC",
        "quantity": 10.0,
        "average_entry_price": 2140.0,
        "costs": 30.495,
        "realized_pnl": 0.0,
    }

    def _new_store(*, with_pre_cutoff_fill_currency: bool = False) -> RuntimeSummaryProjectionStore:
        store = RuntimeSummaryProjectionStore(None)
        if with_pre_cutoff_fill_currency:
            store.project_event(
                {
                    "event_id": "fill-r13-abc-1",
                    "event_type": "paper_fill_simulated",
                    "created_at": "2026-12-12T01:59:00Z",
                    "tenant_id": tenant_id,
                    "runtime_id": runtime_id,
                    "capital_pool_id": pool_id,
                    "persona_id": persona_id,
                    "binding_id": binding_id,
                    "deployment_stage": "paper",
                    "environment": "paper",
                    "metrics": {
                        "symbol": "ABC",
                        "fill_quantity": 10.0,
                        "fill_price": 2140.0,
                        "action": "buy",
                        "submitted_to_broker": False,
                    },
                    "metadata": {
                        "symbol": "ABC",
                        "currency": "TWD",
                        "ledger_fill_count": 1,
                    },
                }
            )
        hb = heartbeat(
            {
                "initial_cash": 100_000.0,
                "cash": 78_569.505,
                "fill_count": 1,
                "ledger_revision": 5,
                "realized_pnl": 0.0,
                "total_costs": 30.495,
                "positions": [dict(row_abc)],
                "binding_lineage": [binding_id],
                "turnover_by_session": {"2026-12-12": 21_400.0},
                "unavailable_reason": None,
            },
            n=1,
            at="2026-12-12T02:00:00Z",
            binding=binding_id,
        )
        hb.update(
            tenant_id=tenant_id,
            runtime_id=runtime_id,
            capital_pool_id=pool_id,
            persona_id=persona_id,
        )
        store.project_event(hb)
        return store

    def _project_open_pnl(
        store: RuntimeSummaryProjectionStore,
        *,
        ev_id: str,
        at: str,
        price: float,
        pnl: float,
        currency: str,
        mark_as_of: str | None = None,
        mark_observed_at: str | None = None,
        pnl_as_of: str | None = None,
    ) -> None:
        mark_ref: dict[str, object] = {
            "symbol": "ABC",
            "price": price,
            "as_of": mark_as_of or at,
            "source_ref": f"bars:{ev_id}",
            "quote_currency": currency,
        }
        if mark_observed_at is not None:
            mark_ref["observed_at"] = mark_observed_at
        store.project_event(
            {
                "event_id": ev_id,
                "event_type": "pnl_snapshot",
                "created_at": at,
                "pnl_as_of": pnl_as_of or at,
                "tenant_id": tenant_id,
                "runtime_id": runtime_id,
                "capital_pool_id": pool_id,
                "persona_id": persona_id,
                "binding_id": binding_id,
                "deployment_stage": "paper",
                "environment": "paper",
                "metrics": {
                    "pnl": pnl,
                    "portfolio_value": 100_000.0 + pnl,
                    "cash": 78_569.505,
                    "initial_cash": 100_000.0,
                    "fill_count": 1,
                    "pnl_period_start_at": "2026-10-01T00:00:00Z",
                    "valuation_mark_count": 1,
                    "pnl_currency": currency,
                },
                "metadata": {
                    "valuation_method": "fill_cash_ledger_mark_to_market",
                    "mark_refs": [mark_ref],
                },
            }
        )

    def _get_raw(store: RuntimeSummaryProjectionStore) -> dict:
        raw = store.get(runtime_id, tenant_id=tenant_id)
        assert raw is not None
        return raw

    def _assert_account_available(
        label: str,
        pm12_resp: dict,
        ti: dict,
        readback: dict,
        *,
        mgmt: dict | None = None,
        unrealized: float,
        total: float,
        currency: str = "TWD",
    ) -> None:
        pm_sum = pm12_resp["data"]["summary"]
        bt = readback["binding_telemetry"]
        if mgmt is not None:
            assert mgmt["realized_pnl"] == -30.495, f"{label}/mgmt: rp={mgmt['realized_pnl']}"
            assert mgmt["unrealized_pnl"] == unrealized, f"{label}/mgmt: up={mgmt['unrealized_pnl']}"
            assert mgmt["pnl"] == total, f"{label}/mgmt: pnl={mgmt['pnl']}"
        for reader_label, status, curr, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "available", f"{label}/{reader_label}: status={status}"
            assert curr == currency, f"{label}/{reader_label}: curr={curr}"
            assert rp == -30.495, f"{label}/{reader_label}: rp={rp}"
            assert up == unrealized, f"{label}/{reader_label}: up={up}"
            assert tp == total, f"{label}/{reader_label}: tp={tp}"

    def _assert_pos_masked(
        label: str,
        pm12_resp: dict,
        ti: dict,
        readback: dict,
        *,
        expected_reason: str = "mark_after_snapshot_cutoff",
        expected_realized: float | None = -30.495,
        expected_currency: str | None = "TWD",
    ) -> None:
        pm_sum = pm12_resp["data"]["summary"]
        pm_inst = pm_sum["instrument_breakdown"][0]
        ti_pos = ti["positions"][0]
        rb_pos = readback["positions"][0]
        assert pm_sum["total_notional"] is None, f"{label}/pm12_sum: total_notional={pm_sum['total_notional']}"
        assert pm_sum["total_exposure"] is None, f"{label}/pm12_sum: total_exposure={pm_sum['total_exposure']}"
        assert pm_inst["ledger_pnl_status"] == "unavailable", f"{label}/pm12_pos: status={pm_inst['ledger_pnl_status']}"
        assert pm_inst["ledger_pnl_unavailable_reason"] == expected_reason, f"{label}/pm12_pos: reason={pm_inst['ledger_pnl_unavailable_reason']}"
        assert pm_inst["realized_pnl"] == expected_realized, f"{label}/pm12_pos: rp={pm_inst['realized_pnl']}"
        assert pm_inst["unrealized_pnl"] is None, f"{label}/pm12_pos: up={pm_inst['unrealized_pnl']}"
        assert pm_inst["total_pnl"] is None, f"{label}/pm12_pos: tp={pm_inst['total_pnl']}"
        assert pm_inst["market_value"] is None, f"{label}/pm12_pos: mv={pm_inst['market_value']}"
        assert pm_inst["total_notional"] is None, f"{label}/pm12_pos: notional={pm_inst['total_notional']}"
        assert pm_inst["currency"] == expected_currency, f"{label}/pm12_pos: curr={pm_inst['currency']}"
        assert ti_pos["pnl_status"] == "unavailable", f"{label}/provider_pos: status={ti_pos['pnl_status']}"
        assert ti_pos["pnl_unavailable_reason"] == expected_reason, f"{label}/provider_pos: reason={ti_pos['pnl_unavailable_reason']}"
        assert ti_pos["realized_pnl"] == expected_realized, f"{label}/provider_pos: rp={ti_pos['realized_pnl']}"
        assert ti_pos["unrealized_pnl"] is None, f"{label}/provider_pos: up={ti_pos['unrealized_pnl']}"
        assert ti_pos["mark_price"] is None, f"{label}/provider_pos: mark_price={ti_pos['mark_price']}"
        assert ti_pos["mark_as_of"] is None, f"{label}/provider_pos: mark_as_of={ti_pos['mark_as_of']}"
        assert rb_pos["pnl_status"] == "unavailable", f"{label}/readback_pos: status={rb_pos['pnl_status']}"
        assert rb_pos["pnl_unavailable_reason"] == expected_reason, f"{label}/readback_pos: reason={rb_pos['pnl_unavailable_reason']}"
        assert rb_pos["realized_pnl"] == expected_realized, f"{label}/readback_pos: rp={rb_pos['realized_pnl']}"
        assert rb_pos["unrealized_pnl"] is None, f"{label}/readback_pos: up={rb_pos['unrealized_pnl']}"
        assert rb_pos["mark_price"] is None, f"{label}/readback_pos: mark_price={rb_pos['mark_price']}"

    # 1. Late TWD overwrite in both arrival orders (02:01Z TWD 2150 + 04:00Z TWD 2200 w/ as_of=02:20Z, observed_at=04:00Z)
    for order in ("chrono", "reverse"):
        store = _new_store()
        events = [
            dict(ev_id="pnl-r13-0201", at="2026-12-12T02:01:00Z", price=2150.0, pnl=69.505, currency="TWD"),
            dict(
                ev_id="pnl-r13-0400",
                at="2026-12-12T04:00:00Z",
                price=2200.0,
                pnl=569.505,
                currency="TWD",
                mark_as_of="2026-12-12T02:20:00Z",
                mark_observed_at="2026-12-12T04:00:00Z",
            ),
        ]
        if order == "reverse":
            events.reverse()
        for ev in events:
            _project_open_pnl(store, **ev)
        raw = _get_raw(store)
        assert raw["positions"][0]["mark_price"] == 2200.0
        assert raw["positions"][0]["mark_as_of"] == "2026-12-12T02:20:00Z"
        assert raw["positions"][0]["mark_observed_at"] == "2026-12-12T04:00:00Z"

        mgmt_3, pm12_3, ti_3, rb_3 = _r2_run_all_readers(binding, raw, snap="2026-12-12T03:00:00Z")
        _assert_account_available(f"1_late_twd_{order}_0300", pm12_3, ti_3, rb_3, mgmt=mgmt_3, unrealized=100.0, total=69.505)
        _assert_pos_masked(f"1_late_twd_{order}_0300", pm12_3, ti_3, rb_3)

        mgmt_5, pm12_5, ti_5, rb_5 = _r2_run_all_readers(binding, raw, snap="2026-12-12T05:00:00Z")
        _assert_account_available(f"1_late_twd_{order}_0500", pm12_5, ti_5, rb_5, mgmt=mgmt_5, unrealized=600.0, total=569.505)
        pm_sum_5 = pm12_5["data"]["summary"]
        assert pm_sum_5["total_notional"] == 22_000.0
        assert pm_sum_5["total_exposure"] == 22_000.0
        assert pm_sum_5["instrument_breakdown"][0]["ledger_pnl_status"] == "available"
        assert pm_sum_5["instrument_breakdown"][0]["unrealized_pnl"] == 600.0
        assert pm_sum_5["instrument_breakdown"][0]["market_value"] == 22_000.0
        assert ti_5["positions"][0]["pnl_status"] == "available"
        assert ti_5["positions"][0]["unrealized_pnl"] == 600.0
        assert ti_5["positions"][0]["mark_price"] == 2200.0
        assert ti_5["positions"][0]["mark_as_of"] == "2026-12-12T02:20:00Z"
        assert rb_5["positions"][0]["pnl_status"] == "available"
        assert rb_5["positions"][0]["unrealized_pnl"] == 600.0
        assert rb_5["positions"][0]["mark_price"] == 2200.0

    # 2. Late USD poison in both arrival orders
    for order in ("chrono", "reverse"):
        store_usd = _new_store()
        events_usd = [
            dict(ev_id="pnl-r13-usd-0201", at="2026-12-12T02:01:00Z", price=2150.0, pnl=69.505, currency="TWD"),
            dict(
                ev_id="pnl-r13-usd-0400",
                at="2026-12-12T04:00:00Z",
                price=2200.0,
                pnl=569.505,
                currency="USD",
                mark_as_of="2026-12-12T02:20:00Z",
                mark_observed_at="2026-12-12T04:00:00Z",
            ),
        ]
        if order == "reverse":
            events_usd.reverse()
        for ev in events_usd:
            _project_open_pnl(store_usd, **ev)
        raw_usd = _get_raw(store_usd)
        _mgmt_u3, pm12_u3, ti_u3, rb_u3 = _r2_run_all_readers(binding, raw_usd, snap="2026-12-12T03:00:00Z")
        _assert_account_available(f"2_late_usd_{order}_0300", pm12_u3, ti_u3, rb_u3, unrealized=100.0, total=69.505, currency="TWD")
        _assert_pos_masked(f"2_late_usd_{order}_0300", pm12_u3, ti_u3, rb_u3)

        mgmt_u5, pm12_u5, ti_u5, rb_u5 = _r2_run_all_readers(binding, raw_usd, snap="2026-12-12T05:00:00Z")
        assert mgmt_u5["currency"] == "USD"
        assert mgmt_u5["realized_pnl"] == -30.495
        assert mgmt_u5["unrealized_pnl"] == 600.0
        assert mgmt_u5["pnl"] == 569.505
        for reader_label, status, curr, rp, up, tp in (
            ("pm12", pm12_u5["data"]["summary"]["ledger_pnl_status"], pm12_u5["data"]["summary"]["currency"], pm12_u5["data"]["summary"]["realized_pnl"], pm12_u5["data"]["summary"]["unrealized_pnl"], pm12_u5["data"]["summary"]["total_pnl"]),
            ("provider", ti_u5["ledger_pnl_status"], ti_u5["currency"], ti_u5["realized_pnl"], ti_u5["unrealized_pnl"], ti_u5["pnl"]),
        ):
            assert status == "available", f"2_late_usd_{order}_0500/{reader_label}: status={status}"
            assert curr == "USD", f"2_late_usd_{order}_0500/{reader_label}: curr={curr}"
            assert rp == -30.495, f"2_late_usd_{order}_0500/{reader_label}: rp={rp}"
            assert up == 600.0, f"2_late_usd_{order}_0500/{reader_label}: up={up}"
            assert tp == 569.505, f"2_late_usd_{order}_0500/{reader_label}: tp={tp}"
        # _r2_run_all_readers provisions starting_capital.currency=TWD, so USD telemetry mismatches on readback.
        bt_u5 = rb_u5["binding_telemetry"]
        assert bt_u5["ledger_pnl_status"] == "unavailable"
        assert bt_u5["ledger_pnl_unavailable_reason"] == "currency_mismatch"

    # 3. Late-only TWD without pre-cutoff currency
    store_only = _new_store(with_pre_cutoff_fill_currency=False)
    _project_open_pnl(
        store_only,
        ev_id="pnl-r13-only-0400",
        at="2026-12-12T04:00:00Z",
        price=2200.0,
        pnl=569.505,
        currency="TWD",
        mark_as_of="2026-12-12T02:20:00Z",
        mark_observed_at="2026-12-12T04:00:00Z",
    )
    raw_only = _get_raw(store_only)
    _mgmt_o3, pm12_o3, ti_o3, rb_o3 = _r2_run_all_readers(binding, raw_only, snap="2026-12-12T03:00:00Z")
    pm_sum_o3 = pm12_o3["data"]["summary"]
    bt_o3 = rb_o3["binding_telemetry"]
    for reader_label, status, reason, curr, rp, up, tp in (
        ("pm12", pm_sum_o3["ledger_pnl_status"], pm_sum_o3["ledger_pnl_unavailable_reason"], pm_sum_o3["currency"], pm_sum_o3["realized_pnl"], pm_sum_o3["unrealized_pnl"], pm_sum_o3["total_pnl"]),
        ("provider", ti_o3["ledger_pnl_status"], ti_o3["ledger_pnl_unavailable_reason"], ti_o3["currency"], ti_o3["realized_pnl"], ti_o3["unrealized_pnl"], ti_o3["pnl"]),
        ("readback", bt_o3["ledger_pnl_status"], bt_o3["ledger_pnl_unavailable_reason"], bt_o3["currency"], bt_o3["realized_pnl"], bt_o3["unrealized_pnl"], bt_o3["pnl"]),
    ):
        assert status == "unavailable", f"3_late_only_no_curr_0300/{reader_label}: status={status}"
        assert reason == "no_currency_fact", f"3_late_only_no_curr_0300/{reader_label}: reason={reason}"
        assert curr is None, f"3_late_only_no_curr_0300/{reader_label}: curr={curr}"
        assert rp is None and up is None and tp is None, f"3_late_only_no_curr_0300/{reader_label}: leaked ({rp}, {up}, {tp})"
    _assert_pos_masked(
        "3_late_only_no_curr_0300",
        pm12_o3,
        ti_o3,
        rb_o3,
        expected_reason="no_currency_fact",
        expected_realized=None,
        expected_currency=None,
    )
    _mgmt_o5, pm12_o5, ti_o5, rb_o5 = _r2_run_all_readers(binding, raw_only, snap="2026-12-12T05:00:00Z")
    _assert_account_available("3_late_only_no_curr_0500", pm12_o5, ti_o5, rb_o5, unrealized=600.0, total=569.505)
    assert pm12_o5["data"]["summary"]["instrument_breakdown"][0]["market_value"] == 22_000.0
    assert pm12_o5["data"]["summary"]["instrument_breakdown"][0]["unrealized_pnl"] == 600.0
    assert ti_o5["positions"][0]["mark_price"] == 2200.0
    assert rb_o5["positions"][0]["mark_price"] == 2200.0

    # 4. Late-only TWD with pre-cutoff TWD fill currency
    store_fill = _new_store(with_pre_cutoff_fill_currency=True)
    _project_open_pnl(
        store_fill,
        ev_id="pnl-r13-fill-0400",
        at="2026-12-12T04:00:00Z",
        price=2200.0,
        pnl=569.505,
        currency="TWD",
        mark_as_of="2026-12-12T02:20:00Z",
        mark_observed_at="2026-12-12T04:00:00Z",
    )
    raw_fill = _get_raw(store_fill)
    _mgmt_f3, pm12_f3, ti_f3, rb_f3 = _r2_run_all_readers(binding, raw_fill, snap="2026-12-12T03:00:00Z")
    pm_sum_f3 = pm12_f3["data"]["summary"]
    bt_f3 = rb_f3["binding_telemetry"]
    for reader_label, status, reason, curr, rp, up, tp in (
        ("pm12", pm_sum_f3["ledger_pnl_status"], pm_sum_f3["ledger_pnl_unavailable_reason"], pm_sum_f3["currency"], pm_sum_f3["realized_pnl"], pm_sum_f3["unrealized_pnl"], pm_sum_f3["total_pnl"]),
        ("provider", ti_f3["ledger_pnl_status"], ti_f3["ledger_pnl_unavailable_reason"], ti_f3["currency"], ti_f3["realized_pnl"], ti_f3["unrealized_pnl"], ti_f3["pnl"]),
        ("readback", bt_f3["ledger_pnl_status"], bt_f3["ledger_pnl_unavailable_reason"], bt_f3["currency"], bt_f3["realized_pnl"], bt_f3["unrealized_pnl"], bt_f3["pnl"]),
    ):
        assert status == "unavailable", f"4_late_only_fill_curr_0300/{reader_label}: status={status}"
        assert reason == "missing_pnl", f"4_late_only_fill_curr_0300/{reader_label}: reason={reason}"
        assert curr == "TWD", f"4_late_only_fill_curr_0300/{reader_label}: curr={curr}"
        assert rp == -30.495, f"4_late_only_fill_curr_0300/{reader_label}: rp={rp}"
        assert up is None and tp is None, f"4_late_only_fill_curr_0300/{reader_label}: leaked ({up}, {tp})"
    _assert_pos_masked("4_late_only_fill_curr_0300", pm12_f3, ti_f3, rb_f3)
    _mgmt_f5, pm12_f5, ti_f5, rb_f5 = _r2_run_all_readers(binding, raw_fill, snap="2026-12-12T05:00:00Z")
    _assert_account_available("4_late_only_fill_curr_0500", pm12_f5, ti_f5, rb_f5, unrealized=600.0, total=569.505)
    assert pm12_f5["data"]["summary"]["instrument_breakdown"][0]["market_value"] == 22_000.0
    assert ti_f5["positions"][0]["mark_price"] == 2200.0
    assert rb_f5["positions"][0]["mark_price"] == 2200.0

    # 5a. Compact position lacking mark_observed_at while _marks_by_symbol carries observed_at=04:00Z
    raw_compact = copy.deepcopy(raw_only)
    raw_compact["positions"][0].pop("mark_observed_at", None)
    _mgmt_c3, pm12_c3, ti_c3, rb_c3 = _r2_run_all_readers(binding, raw_compact, snap="2026-12-12T03:00:00Z")
    assert pm12_c3["data"]["summary"]["ledger_pnl_status"] == "unavailable"
    assert pm12_c3["data"]["summary"]["ledger_pnl_unavailable_reason"] == "no_currency_fact"
    _assert_pos_masked(
        "5a_compact_pos_no_obs_0300",
        pm12_c3,
        ti_c3,
        rb_c3,
        expected_reason="no_currency_fact",
        expected_realized=None,
        expected_currency=None,
    )

    # 5b. Backdated pnl_as_of=02:20Z with mark_refs[0].observed_at=04:00Z (with and without fill currency)
    store_bd = _new_store(with_pre_cutoff_fill_currency=True)
    _project_open_pnl(
        store_bd,
        ev_id="pnl-r13-bd-0400",
        at="2026-12-12T04:00:00Z",
        pnl_as_of="2026-12-12T02:20:00Z",
        price=2200.0,
        pnl=569.505,
        currency="TWD",
        mark_as_of="2026-12-12T02:20:00Z",
        mark_observed_at="2026-12-12T04:00:00Z",
    )
    raw_bd = _get_raw(store_bd)
    _mgmt_b3, pm12_b3, ti_b3, rb_b3 = _r2_run_all_readers(binding, raw_bd, snap="2026-12-12T03:00:00Z")
    for reader_label, status, reason, rp, up, tp in (
        ("pm12", pm12_b3["data"]["summary"]["ledger_pnl_status"], pm12_b3["data"]["summary"]["ledger_pnl_unavailable_reason"], pm12_b3["data"]["summary"]["realized_pnl"], pm12_b3["data"]["summary"]["unrealized_pnl"], pm12_b3["data"]["summary"]["total_pnl"]),
        ("provider", ti_b3["ledger_pnl_status"], ti_b3["ledger_pnl_unavailable_reason"], ti_b3["realized_pnl"], ti_b3["unrealized_pnl"], ti_b3["pnl"]),
        ("readback", rb_b3["binding_telemetry"]["ledger_pnl_status"], rb_b3["binding_telemetry"]["ledger_pnl_unavailable_reason"], rb_b3["binding_telemetry"]["realized_pnl"], rb_b3["binding_telemetry"]["unrealized_pnl"], rb_b3["binding_telemetry"]["pnl"]),
    ):
        assert status == "unavailable", f"5b_backdated_{reader_label}: status={status}"
        assert reason == "missing_pnl", f"5b_backdated_{reader_label}: reason={reason}"
        assert rp == -30.495 and up is None and tp is None, f"5b_backdated_{reader_label}: ({rp}, {up}, {tp})"
    _assert_pos_masked("5b_backdated_0300", pm12_b3, ti_b3, rb_b3)

    store_bd_nc = _new_store(with_pre_cutoff_fill_currency=False)
    _project_open_pnl(
        store_bd_nc,
        ev_id="pnl-r13-bd-nc-0400",
        at="2026-12-12T04:00:00Z",
        pnl_as_of="2026-12-12T02:20:00Z",
        price=2200.0,
        pnl=569.505,
        currency="TWD",
        mark_as_of="2026-12-12T02:20:00Z",
        mark_observed_at="2026-12-12T04:00:00Z",
    )
    raw_bd_nc = _get_raw(store_bd_nc)
    _mgmt_bn3, pm12_bn3, ti_bn3, rb_bn3 = _r2_run_all_readers(binding, raw_bd_nc, snap="2026-12-12T03:00:00Z")
    for reader_label, status, reason, curr, rp, up, tp in (
        ("pm12", pm12_bn3["data"]["summary"]["ledger_pnl_status"], pm12_bn3["data"]["summary"]["ledger_pnl_unavailable_reason"], pm12_bn3["data"]["summary"]["currency"], pm12_bn3["data"]["summary"]["realized_pnl"], pm12_bn3["data"]["summary"]["unrealized_pnl"], pm12_bn3["data"]["summary"]["total_pnl"]),
        ("provider", ti_bn3["ledger_pnl_status"], ti_bn3["ledger_pnl_unavailable_reason"], ti_bn3["currency"], ti_bn3["realized_pnl"], ti_bn3["unrealized_pnl"], ti_bn3["pnl"]),
        ("readback", rb_bn3["binding_telemetry"]["ledger_pnl_status"], rb_bn3["binding_telemetry"]["ledger_pnl_unavailable_reason"], rb_bn3["binding_telemetry"]["currency"], rb_bn3["binding_telemetry"]["realized_pnl"], rb_bn3["binding_telemetry"]["unrealized_pnl"], rb_bn3["binding_telemetry"]["pnl"]),
    ):
        assert status == "unavailable", f"5b_backdated_no_curr_{reader_label}: status={status}"
        assert reason == "no_currency_fact", f"5b_backdated_no_curr_{reader_label}: reason={reason}"
        assert curr is None, f"5b_backdated_no_curr_{reader_label}: curr={curr}"
        assert rp is None and up is None and tp is None, f"5b_backdated_no_curr_{reader_label}: ({rp}, {up}, {tp})"
    _assert_pos_masked(
        "5b_backdated_no_curr_0300",
        pm12_bn3,
        ti_bn3,
        rb_bn3,
        expected_reason="no_currency_fact",
        expected_realized=None,
        expected_currency=None,
    )

    # 5c. Invalid mark_observed_at -> mark_observed_at_invalid
    raw_inv = copy.deepcopy(raw_fill)
    raw_inv["positions"][0]["mark_observed_at"] = "bad-ts"
    raw_inv["_marks_by_symbol"]["ABC"]["observed_at"] = "bad-ts"
    _mgmt_i3, pm12_i3, ti_i3, rb_i3 = _r2_run_all_readers(binding, raw_inv, snap="2026-12-12T03:00:00Z")
    _assert_pos_masked("5c_invalid_obs_0300", pm12_i3, ti_i3, rb_i3, expected_reason="mark_observed_at_invalid")

    # 5d. Top-level mark_observed_at after cutoff masked in provider.py
    raw_top = copy.deepcopy(raw_fill)
    raw_top["mark_price"] = 2200.0
    raw_top["mark_as_of"] = "2026-12-12T02:20:00Z"
    raw_top["mark_observed_at"] = "2026-12-12T04:00:00Z"
    _mgmt_t3, _pm12_t3, ti_t3, _rb_t3 = _r2_run_all_readers(binding, raw_top, snap="2026-12-12T03:00:00Z")
    assert ti_t3["mark_price"] is None, f"5d_top_mark_obs: mark_price={ti_t3['mark_price']}"
    assert ti_t3["mark_as_of"] is None, f"5d_top_mark_obs: mark_as_of={ti_t3['mark_as_of']}"


def test_review_r14_replayed_late_pnl_distinct_event_id_respects_cutoff() -> None:
    """PR #9103 R14: replayed late pnl_snapshot with distinct event_id must respect snapshot_at cutoff."""
    import copy
    from services.control_plane.bff.agora.performance.service import read_agora_ledger_pnl_facts
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_ledger_book import ROW_2330, heartbeat

    tenant_id = "tenant-parity"
    persona_id = "persona-parity"
    pool_id = "pool-parity"
    runtime_id = "rt-parity-1"
    binding_id = "rb-parity-1"
    binding = {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }
    row_abc = {
        **ROW_2330,
        "instrument_id": "eq:ABC",
        "symbol": "ABC",
        "normalised_underlying": "ABC",
        "quantity": 10.0,
        "average_entry_price": 2140.0,
        "costs": 30.495,
        "realized_pnl": 0.0,
    }

    def _new_store(*, with_pre_cutoff_fill_currency: bool = False) -> RuntimeSummaryProjectionStore:
        store = RuntimeSummaryProjectionStore(None)
        if with_pre_cutoff_fill_currency:
            store.project_event(
                {
                    "event_id": "fill-r14-abc-1",
                    "event_type": "paper_fill_simulated",
                    "created_at": "2026-12-12T01:59:00Z",
                    "tenant_id": tenant_id,
                    "runtime_id": runtime_id,
                    "capital_pool_id": pool_id,
                    "persona_id": persona_id,
                    "binding_id": binding_id,
                    "deployment_stage": "paper",
                    "environment": "paper",
                    "metrics": {
                        "symbol": "ABC",
                        "fill_quantity": 10.0,
                        "fill_price": 2140.0,
                        "action": "buy",
                        "submitted_to_broker": False,
                    },
                    "metadata": {
                        "symbol": "ABC",
                        "currency": "TWD",
                        "ledger_fill_count": 1,
                    },
                }
            )
        hb = heartbeat(
            {
                "initial_cash": 100_000.0,
                "cash": 78_569.505,
                "fill_count": 1,
                "ledger_revision": 5,
                "realized_pnl": 0.0,
                "total_costs": 30.495,
                "positions": [dict(row_abc)],
                "binding_lineage": [binding_id],
                "turnover_by_session": {"2026-12-12": 21_400.0},
                "unavailable_reason": None,
            },
            n=1,
            at="2026-12-12T02:00:00Z",
            binding=binding_id,
        )
        hb.update(
            tenant_id=tenant_id,
            runtime_id=runtime_id,
            capital_pool_id=pool_id,
            persona_id=persona_id,
        )
        store.project_event(hb)
        return store

    def _project_open_pnl(
        store: RuntimeSummaryProjectionStore,
        *,
        ev_id: str,
        at: str,
        price: float,
        pnl: float,
        currency: str,
        mark_as_of: str | None = None,
        mark_observed_at: str | None = None,
        pnl_as_of: str | None = None,
        source_ref: str | None = None,
        event_type: str = "pnl_snapshot",
    ) -> None:
        mark_ref: dict[str, object] = {
            "symbol": "ABC",
            "price": price,
            "as_of": mark_as_of or at,
            "source_ref": source_ref if source_ref is not None else f"bars:{ev_id}",
            "quote_currency": currency,
        }
        if mark_observed_at is not None:
            mark_ref["observed_at"] = mark_observed_at
        store.project_event(
            {
                "event_id": ev_id,
                "event_type": event_type,
                "created_at": at,
                "pnl_as_of": pnl_as_of or at,
                "tenant_id": tenant_id,
                "runtime_id": runtime_id,
                "capital_pool_id": pool_id,
                "persona_id": persona_id,
                "binding_id": binding_id,
                "deployment_stage": "paper",
                "environment": "paper",
                "metrics": {
                    "pnl": pnl,
                    "portfolio_value": 100_000.0 + pnl,
                    "cash": 78_569.505,
                    "initial_cash": 100_000.0,
                    "fill_count": 1,
                    "pnl_period_start_at": "2026-10-01T00:00:00Z",
                    "valuation_mark_count": 1,
                    "pnl_currency": currency,
                },
                "metadata": {
                    "valuation_method": "fill_cash_ledger_mark_to_market",
                    "mark_refs": [mark_ref],
                },
            }
        )

    def _get_raw(store: RuntimeSummaryProjectionStore) -> dict:
        raw = store.get(runtime_id, tenant_id=tenant_id)
        assert raw is not None
        return raw

    def _reader_tuple(pm12_resp: dict, ti: dict, rb: dict) -> tuple:
        pm_sum = pm12_resp["data"]["summary"]
        bt = rb["binding_telemetry"]
        return (
            (pm_sum["ledger_pnl_status"], pm_sum["ledger_pnl_unavailable_reason"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            (ti["ledger_pnl_status"], ti["ledger_pnl_unavailable_reason"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            (bt["ledger_pnl_status"], bt["ledger_pnl_unavailable_reason"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        )

    def _assert_account_available(
        label: str,
        pm12_resp: dict,
        ti: dict,
        rb: dict,
        *,
        mgmt: dict | None = None,
        unrealized: float,
        total: float,
        currency: str = "TWD",
    ) -> None:
        pm_sum = pm12_resp["data"]["summary"]
        bt = rb["binding_telemetry"]
        if mgmt is not None:
            assert mgmt["realized_pnl"] == -30.495, f"{label}/mgmt: rp={mgmt['realized_pnl']}"
            assert mgmt["unrealized_pnl"] == unrealized, f"{label}/mgmt: up={mgmt['unrealized_pnl']}"
            assert mgmt["pnl"] == total, f"{label}/mgmt: pnl={mgmt['pnl']}"
        for reader_label, status, curr, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "available", f"{label}/{reader_label}: status={status}"
            assert curr == currency, f"{label}/{reader_label}: curr={curr}"
            assert rp == -30.495, f"{label}/{reader_label}: rp={rp}"
            assert up == unrealized, f"{label}/{reader_label}: up={up}"
            assert tp == total, f"{label}/{reader_label}: tp={tp}"

    def _assert_account_unavailable(
        label: str,
        pm12_resp: dict,
        ti: dict,
        rb: dict,
        *,
        expected_reason: str,
        expected_currency: str | None,
        expected_realized: float | None,
    ) -> None:
        pm_sum = pm12_resp["data"]["summary"]
        bt = rb["binding_telemetry"]
        for reader_label, status, reason, curr, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["ledger_pnl_unavailable_reason"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["ledger_pnl_unavailable_reason"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["ledger_pnl_unavailable_reason"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "unavailable", f"{label}/{reader_label}: status={status}"
            assert reason == expected_reason, f"{label}/{reader_label}: reason={reason}"
            assert curr == expected_currency, f"{label}/{reader_label}: curr={curr}"
            assert rp == expected_realized, f"{label}/{reader_label}: rp={rp}"
            assert up is None and tp is None, f"{label}/{reader_label}: leaked ({up}, {tp})"

    def _assert_pos_masked(
        label: str,
        pm12_resp: dict,
        ti: dict,
        rb: dict,
        *,
        expected_reason: str = "mark_after_snapshot_cutoff",
        expected_realized: float | None = -30.495,
        expected_currency: str | None = "TWD",
    ) -> None:
        pm_sum = pm12_resp["data"]["summary"]
        pm_inst = pm_sum["instrument_breakdown"][0]
        ti_pos = ti["positions"][0]
        rb_pos = rb["positions"][0]
        assert pm_sum["total_notional"] is None, f"{label}/pm12_sum: total_notional={pm_sum['total_notional']}"
        assert pm_sum["total_exposure"] is None, f"{label}/pm12_sum: total_exposure={pm_sum['total_exposure']}"
        assert pm_inst["ledger_pnl_status"] == "unavailable", f"{label}/pm12_pos: status={pm_inst['ledger_pnl_status']}"
        assert pm_inst["ledger_pnl_unavailable_reason"] == expected_reason, f"{label}/pm12_pos: reason={pm_inst['ledger_pnl_unavailable_reason']}"
        assert pm_inst["realized_pnl"] == expected_realized, f"{label}/pm12_pos: rp={pm_inst['realized_pnl']}"
        assert pm_inst["unrealized_pnl"] is None, f"{label}/pm12_pos: up={pm_inst['unrealized_pnl']}"
        assert pm_inst["total_pnl"] is None, f"{label}/pm12_pos: tp={pm_inst['total_pnl']}"
        assert pm_inst["market_value"] is None, f"{label}/pm12_pos: mv={pm_inst['market_value']}"
        assert pm_inst["total_notional"] is None, f"{label}/pm12_pos: notional={pm_inst['total_notional']}"
        assert pm_inst["currency"] == expected_currency, f"{label}/pm12_pos: curr={pm_inst['currency']}"
        assert ti_pos["pnl_status"] == "unavailable", f"{label}/provider_pos: status={ti_pos['pnl_status']}"
        assert ti_pos["pnl_unavailable_reason"] == expected_reason, f"{label}/provider_pos: reason={ti_pos['pnl_unavailable_reason']}"
        assert ti_pos["realized_pnl"] == expected_realized, f"{label}/provider_pos: rp={ti_pos['realized_pnl']}"
        assert ti_pos["unrealized_pnl"] is None, f"{label}/provider_pos: up={ti_pos['unrealized_pnl']}"
        assert ti_pos["mark_price"] is None, f"{label}/provider_pos: mark_price={ti_pos['mark_price']}"
        assert ti_pos["mark_as_of"] is None, f"{label}/provider_pos: mark_as_of={ti_pos['mark_as_of']}"
        assert rb_pos["pnl_status"] == "unavailable", f"{label}/readback_pos: status={rb_pos['pnl_status']}"
        assert rb_pos["pnl_unavailable_reason"] == expected_reason, f"{label}/readback_pos: reason={rb_pos['pnl_unavailable_reason']}"
        assert rb_pos["realized_pnl"] == expected_realized, f"{label}/readback_pos: rp={rb_pos['realized_pnl']}"
        assert rb_pos["unrealized_pnl"] is None, f"{label}/readback_pos: up={rb_pos['unrealized_pnl']}"
        assert rb_pos["mark_price"] is None, f"{label}/readback_pos: mark_price={rb_pos['mark_price']}"

    def _assert_obs_id_diverged(raw: dict, label: str) -> None:
        obs_ids = {str(obs.get("event_id") or "") for obs in raw.get("quarter_equity_observations") or []}
        pnl_ev_id = str(raw.get("pnl_event_id") or "")
        assert pnl_ev_id and pnl_ev_id not in obs_ids, f"{label}: expected pnl_event_id={pnl_ev_id!r} not in {obs_ids!r}"

    def _assert_usd_0500(label: str, mgmt: dict, pm12_resp: dict, ti: dict, rb: dict) -> None:
        assert mgmt["currency"] == "USD", f"{label}/mgmt: curr={mgmt['currency']}"
        assert mgmt["realized_pnl"] == -30.495, f"{label}/mgmt: rp={mgmt['realized_pnl']}"
        assert mgmt["unrealized_pnl"] == 600.0, f"{label}/mgmt: up={mgmt['unrealized_pnl']}"
        assert mgmt["pnl"] == 569.505, f"{label}/mgmt: pnl={mgmt['pnl']}"
        for reader_label, status, curr, rp, up, tp in (
            ("pm12", pm12_resp["data"]["summary"]["ledger_pnl_status"], pm12_resp["data"]["summary"]["currency"], pm12_resp["data"]["summary"]["realized_pnl"], pm12_resp["data"]["summary"]["unrealized_pnl"], pm12_resp["data"]["summary"]["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
        ):
            assert status == "available", f"{label}/{reader_label}: status={status}"
            assert curr == "USD", f"{label}/{reader_label}: curr={curr}"
            assert rp == -30.495, f"{label}/{reader_label}: rp={rp}"
            assert up == 600.0, f"{label}/{reader_label}: up={up}"
            assert tp == 569.505, f"{label}/{reader_label}: tp={tp}"
        bt = rb["binding_telemetry"]
        assert bt["ledger_pnl_status"] == "unavailable", f"{label}/readback: status={bt['ledger_pnl_status']}"
        assert bt["ledger_pnl_unavailable_reason"] == "currency_mismatch", f"{label}/readback: reason={bt['ledger_pnl_unavailable_reason']}"

    # 1. Early 02:01Z TWD + Late 04:00Z USD (as_of=02:20Z, observed_at=04:00Z) + replay with distinct event_id & same source_ref
    early_twd = dict(ev_id="pnl-r14-early-0201", at="2026-12-12T02:01:00Z", price=2150.0, pnl=69.505, currency="TWD", source_ref="bars:early-0201")
    late_usd_a = dict(ev_id="pnl-r14-usd-0400-a", at="2026-12-12T04:00:00Z", pnl_as_of="2026-12-12T02:20:00Z", price=2200.0, pnl=569.505, currency="USD", mark_as_of="2026-12-12T02:20:00Z", mark_observed_at="2026-12-12T04:00:00Z", source_ref="bars:late-usd-0220")
    late_usd_b = {**late_usd_a, "ev_id": "pnl-r14-usd-0400-b"}

    base_store_1 = _new_store()
    for ev in (early_twd, late_usd_a):
        _project_open_pnl(base_store_1, **ev)
    base_raw_1 = _get_raw(base_store_1)
    _, base_pm12_1_03, base_ti_1_03, base_rb_1_03 = _r2_run_all_readers(binding, base_raw_1, snap="2026-12-12T03:00:00Z")
    _, base_pm12_1_05, base_ti_1_05, base_rb_1_05 = _r2_run_all_readers(binding, base_raw_1, snap="2026-12-12T05:00:00Z")
    base_1_03_tuple = _reader_tuple(base_pm12_1_03, base_ti_1_03, base_rb_1_03)
    base_1_05_tuple = _reader_tuple(base_pm12_1_05, base_ti_1_05, base_rb_1_05)

    for label, seq in (
        ("1_early_late_a_late_b", (early_twd, late_usd_a, late_usd_b)),
        ("1_late_a_early_late_b", (late_usd_a, early_twd, late_usd_b)),
        ("1_late_a_late_b_early", (late_usd_a, late_usd_b, early_twd)),
        ("1_late_b_late_a_early", (late_usd_b, late_usd_a, early_twd)),
    ):
        store = _new_store()
        for ev in seq:
            _project_open_pnl(store, **ev)
        raw = _get_raw(store)
        _assert_obs_id_diverged(raw, label)
        _m3, pm12_3, ti_3, rb_3 = _r2_run_all_readers(binding, raw, snap="2026-12-12T03:00:00Z")
        assert _reader_tuple(pm12_3, ti_3, rb_3) == base_1_03_tuple, f"{label}_0300: replay drift"
        _assert_account_available(f"{label}_0300", pm12_3, ti_3, rb_3, unrealized=100.0, total=69.505, currency="TWD")
        _assert_pos_masked(f"{label}_0300", pm12_3, ti_3, rb_3)
        m5, pm12_5, ti_5, rb_5 = _r2_run_all_readers(binding, raw, snap="2026-12-12T05:00:00Z")
        assert _reader_tuple(pm12_5, ti_5, rb_5) == base_1_05_tuple, f"{label}_0500: replay drift"
        _assert_usd_0500(f"{label}_0500", m5, pm12_5, ti_5, rb_5)

    # 2. Early 02:01Z TWD + Late 04:00Z TWD + replay with distinct event_id & same source_ref
    late_twd_a = dict(ev_id="pnl-r14-twd-0400-a", at="2026-12-12T04:00:00Z", pnl_as_of="2026-12-12T02:20:00Z", price=2200.0, pnl=569.505, currency="TWD", mark_as_of="2026-12-12T02:20:00Z", mark_observed_at="2026-12-12T04:00:00Z", source_ref="bars:late-twd-0220")
    late_twd_b = {**late_twd_a, "ev_id": "pnl-r14-twd-0400-b"}
    for label, seq in (
        ("2_early_late_a_late_b", (early_twd, late_twd_a, late_twd_b)),
        ("2_late_a_late_b_early", (late_twd_a, late_twd_b, early_twd)),
    ):
        store = _new_store()
        for ev in seq:
            _project_open_pnl(store, **ev)
        raw = _get_raw(store)
        _assert_obs_id_diverged(raw, label)
        facts_3 = read_agora_ledger_pnl_facts(raw, snapshot_at="2026-12-12T03:00:00Z")
        assert facts_3["_raw_pnl_after_cutoff"] is True, f"{label}_0300: expected _raw_pnl_after_cutoff=True"
        _m3, pm12_3, ti_3, rb_3 = _r2_run_all_readers(binding, raw, snap="2026-12-12T03:00:00Z")
        _assert_account_available(f"{label}_0300", pm12_3, ti_3, rb_3, unrealized=100.0, total=69.505, currency="TWD")
        _assert_pos_masked(f"{label}_0300", pm12_3, ti_3, rb_3)
        m5, pm12_5, ti_5, rb_5 = _r2_run_all_readers(binding, raw, snap="2026-12-12T05:00:00Z")
        _assert_account_available(f"{label}_0500", pm12_5, ti_5, rb_5, mgmt=m5, unrealized=600.0, total=569.505, currency="TWD")
        assert pm12_5["data"]["summary"]["instrument_breakdown"][0]["ledger_pnl_status"] == "available"
        assert ti_5["positions"][0]["mark_price"] == 2200.0
        assert rb_5["positions"][0]["mark_price"] == 2200.0

    # 3. Late-only TWD (no early event, no pre-cutoff fill currency) + replay
    for label, seq in (
        ("3_late_only_twd_no_curr_ab", (late_twd_a, late_twd_b)),
        ("3_late_only_twd_no_curr_ba", (late_twd_b, late_twd_a)),
    ):
        store = _new_store(with_pre_cutoff_fill_currency=False)
        for ev in seq:
            _project_open_pnl(store, **ev)
        raw = _get_raw(store)
        _assert_obs_id_diverged(raw, label)
        _m3, pm12_3, ti_3, rb_3 = _r2_run_all_readers(binding, raw, snap="2026-12-12T03:00:00Z")
        _assert_account_unavailable(f"{label}_0300", pm12_3, ti_3, rb_3, expected_reason="no_currency_fact", expected_currency=None, expected_realized=None)
        _assert_pos_masked(f"{label}_0300", pm12_3, ti_3, rb_3, expected_reason="no_currency_fact", expected_realized=None, expected_currency=None)
        m5, pm12_5, ti_5, rb_5 = _r2_run_all_readers(binding, raw, snap="2026-12-12T05:00:00Z")
        _assert_account_available(f"{label}_0500", pm12_5, ti_5, rb_5, mgmt=m5, unrealized=600.0, total=569.505, currency="TWD")

    # 4. Late-only TWD (no early event, WITH pre-cutoff TWD fill currency) + replay
    for label, seq in (
        ("4_late_only_twd_fill_curr_ab", (late_twd_a, late_twd_b)),
        ("4_late_only_twd_fill_curr_ba", (late_twd_b, late_twd_a)),
    ):
        store = _new_store(with_pre_cutoff_fill_currency=True)
        for ev in seq:
            _project_open_pnl(store, **ev)
        raw = _get_raw(store)
        _assert_obs_id_diverged(raw, label)
        _m3, pm12_3, ti_3, rb_3 = _r2_run_all_readers(binding, raw, snap="2026-12-12T03:00:00Z")
        _assert_account_unavailable(f"{label}_0300", pm12_3, ti_3, rb_3, expected_reason="missing_pnl", expected_currency="TWD", expected_realized=-30.495)
        _assert_pos_masked(f"{label}_0300", pm12_3, ti_3, rb_3)
        m5, pm12_5, ti_5, rb_5 = _r2_run_all_readers(binding, raw, snap="2026-12-12T05:00:00Z")
        _assert_account_available(f"{label}_0500", pm12_5, ti_5, rb_5, mgmt=m5, unrealized=600.0, total=569.505, currency="TWD")

    # 5. Late-only USD (without and with pre-cutoff TWD fill currency) + replay
    store_5a = _new_store(with_pre_cutoff_fill_currency=False)
    for ev in (late_usd_a, late_usd_b):
        _project_open_pnl(store_5a, **ev)
    raw_5a = _get_raw(store_5a)
    _assert_obs_id_diverged(raw_5a, "5a_late_only_usd_no_curr")
    _m5a3, pm12_5a3, ti_5a3, rb_5a3 = _r2_run_all_readers(binding, raw_5a, snap="2026-12-12T03:00:00Z")
    _assert_account_unavailable("5a_late_only_usd_no_curr_0300", pm12_5a3, ti_5a3, rb_5a3, expected_reason="no_currency_fact", expected_currency=None, expected_realized=None)
    _assert_pos_masked("5a_late_only_usd_no_curr_0300", pm12_5a3, ti_5a3, rb_5a3, expected_reason="no_currency_fact", expected_realized=None, expected_currency=None)
    m5a5, pm12_5a5, ti_5a5, rb_5a5 = _r2_run_all_readers(binding, raw_5a, snap="2026-12-12T05:00:00Z")
    _assert_usd_0500("5a_late_only_usd_no_curr_0500", m5a5, pm12_5a5, ti_5a5, rb_5a5)

    store_5b = _new_store(with_pre_cutoff_fill_currency=True)
    for ev in (late_usd_a, late_usd_b):
        _project_open_pnl(store_5b, **ev)
    raw_5b = _get_raw(store_5b)
    _assert_obs_id_diverged(raw_5b, "5b_late_only_usd_fill_curr")
    _m5b3, pm12_5b3, ti_5b3, rb_5b3 = _r2_run_all_readers(binding, raw_5b, snap="2026-12-12T03:00:00Z")
    _assert_account_unavailable("5b_late_only_usd_fill_curr_0300", pm12_5b3, ti_5b3, rb_5b3, expected_reason="missing_pnl", expected_currency="TWD", expected_realized=-30.495)
    _assert_pos_masked("5b_late_only_usd_fill_curr_0300", pm12_5b3, ti_5b3, rb_5b3)
    _m5b5, pm12_5b5, ti_5b5, rb_5b5 = _r2_run_all_readers(binding, raw_5b, snap="2026-12-12T05:00:00Z")
    _assert_account_unavailable("5b_late_only_usd_fill_curr_0500", pm12_5b5, ti_5b5, rb_5b5, expected_reason="mixed_currency_without_fx", expected_currency=None, expected_realized=None)

    # 6a. Non-Z timezone offset on late USD replay (10:20:00+08:00 == 02:20:00Z)
    store_tz = _new_store()
    _project_open_pnl(store_tz, **early_twd)
    _project_open_pnl(store_tz, **late_usd_a)
    _project_open_pnl(store_tz, **{**late_usd_b, "pnl_as_of": "2026-12-12T10:20:00+08:00"})
    raw_tz = _get_raw(store_tz)
    assert raw_tz["pnl_at"] == "2026-12-12T10:20:00+08:00"
    _assert_obs_id_diverged(raw_tz, "6a_tz_offset")
    _mtz3, pm12_tz3, ti_tz3, rb_tz3 = _r2_run_all_readers(binding, raw_tz, snap="2026-12-12T03:00:00Z")
    _assert_account_available("6a_tz_offset_0300", pm12_tz3, ti_tz3, rb_tz3, unrealized=100.0, total=69.505, currency="TWD")
    _assert_pos_masked("6a_tz_offset_0300", pm12_tz3, ti_tz3, rb_tz3)
    mtz5, pm12_tz5, ti_tz5, rb_tz5 = _r2_run_all_readers(binding, raw_tz, snap="2026-12-12T05:00:00Z")
    _assert_usd_0500("6a_tz_offset_0500", mtz5, pm12_tz5, ti_tz5, rb_tz5)

    # 6b. Missing/empty pnl_event_id on late USD replay
    raw_no_id = copy.deepcopy(base_raw_1)
    raw_no_id.pop("pnl_event_id", None)
    _mn3, pm12_n3, ti_n3, rb_n3 = _r2_run_all_readers(binding, raw_no_id, snap="2026-12-12T03:00:00Z")
    _assert_account_available("6b_missing_pnl_event_id_0300", pm12_n3, ti_n3, rb_n3, unrealized=100.0, total=69.505, currency="TWD")
    _assert_pos_masked("6b_missing_pnl_event_id_0300", pm12_n3, ti_n3, rb_n3)

    # 6c. Foreign-scope late observation must not taint valid in-scope 02:20Z TWD replay
    store_valid_220 = _new_store()
    valid_twd_a = dict(ev_id="pnl-r14-valid-0220-a", at="2026-12-12T02:20:00Z", pnl_as_of="2026-12-12T02:20:00Z", price=2150.0, pnl=69.505, currency="TWD", mark_as_of="2026-12-12T02:20:00Z", mark_observed_at="2026-12-12T02:20:00Z", source_ref="bars:valid-0220")
    valid_twd_b = {**valid_twd_a, "ev_id": "pnl-r14-valid-0220-b"}
    _project_open_pnl(store_valid_220, **valid_twd_a)
    _project_open_pnl(store_valid_220, **valid_twd_b)
    raw_foreign = copy.deepcopy(_get_raw(store_valid_220))
    _assert_obs_id_diverged(raw_foreign, "6c_foreign_obs")
    raw_foreign["quarter_equity_observations"].append(
        {
            "schema_version": "quarter_equity.v1",
            "status": "known",
            "reason": None,
            "runtime_id": "rt-other",
            "binding_id": binding_id,
            "event_id": "pnl-r14-foreign-0400",
            "as_of": "2026-12-12T02:20:00Z",
            "pnl": 69.505,
            "equity": 100_069.505,
            "cash": 78_569.505,
            "initial_cash": 100_000.0,
            "fill_count": 1,
            "period_start_at": "2026-10-01T00:00:00Z",
            "currency": "TWD",
            "valuation_method": "fill_cash_ledger_mark_to_market",
            "mark_refs": [
                {
                    "symbol": "ABC",
                    "price": 2150.0,
                    "as_of": "2026-12-12T02:20:00Z",
                    "observed_at": "2026-12-12T04:00:00Z",
                    "source_ref": "bars:foreign",
                    "quote_currency": "TWD",
                }
            ],
        }
    )
    _mf3, pm12_f3, ti_f3, rb_f3 = _r2_run_all_readers(binding, raw_foreign, snap="2026-12-12T03:00:00Z")
    _assert_account_available("6c_foreign_obs_0300", pm12_f3, ti_f3, rb_f3, unrealized=100.0, total=69.505, currency="TWD")

    # 6d. Late backdated drawdown_snapshot (no quarter_equity_observations entry) caught via scoped _marks_by_symbol
    store_dd = _new_store()
    _project_open_pnl(store_dd, **early_twd)
    _project_open_pnl(store_dd, **late_usd_a, event_type="drawdown_snapshot")
    raw_dd = _get_raw(store_dd)
    _assert_obs_id_diverged(raw_dd, "6d_drawdown_snapshot")
    _mdd3, pm12_dd3, ti_dd3, rb_dd3 = _r2_run_all_readers(binding, raw_dd, snap="2026-12-12T03:00:00Z")
    _assert_account_available("6d_drawdown_snapshot_0300", pm12_dd3, ti_dd3, rb_dd3, unrealized=100.0, total=69.505, currency="TWD")
    _assert_pos_masked("6d_drawdown_snapshot_0300", pm12_dd3, ti_dd3, rb_dd3)


def test_review_r15_unpaired_scalar_preceding_late_mark_respects_cutoff() -> None:
    """PR #9103 R15: unpaired scalar PnL must respect late mark observed_at when mark as_of precedes pnl_as_of."""
    import copy
    from services.control_plane.bff.agora.performance.service import read_agora_ledger_pnl_facts
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_ledger_book import ROW_2330, heartbeat

    tenant_id = "tenant-parity"
    persona_id = "persona-parity"
    pool_id = "pool-parity"
    runtime_id = "rt-parity-1"
    binding_id = "rb-parity-1"
    binding = {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }
    row_abc = {
        **ROW_2330,
        "instrument_id": "eq:ABC",
        "symbol": "ABC",
        "normalised_underlying": "ABC",
        "quantity": 10.0,
        "average_entry_price": 2140.0,
        "costs": 30.495,
        "realized_pnl": 0.0,
    }

    def _new_store(*, with_pre_cutoff_fill_currency: bool = False) -> RuntimeSummaryProjectionStore:
        store = RuntimeSummaryProjectionStore(None)
        if with_pre_cutoff_fill_currency:
            store.project_event(
                {
                    "event_id": "fill-r15-abc-1",
                    "event_type": "paper_fill_simulated",
                    "created_at": "2026-12-12T01:59:00Z",
                    "tenant_id": tenant_id,
                    "runtime_id": runtime_id,
                    "capital_pool_id": pool_id,
                    "persona_id": persona_id,
                    "binding_id": binding_id,
                    "deployment_stage": "paper",
                    "environment": "paper",
                    "metrics": {
                        "symbol": "ABC",
                        "fill_quantity": 10.0,
                        "fill_price": 2140.0,
                        "action": "buy",
                        "submitted_to_broker": False,
                    },
                    "metadata": {
                        "symbol": "ABC",
                        "currency": "TWD",
                        "ledger_fill_count": 1,
                    },
                }
            )
        hb = heartbeat(
            {
                "initial_cash": 100_000.0,
                "cash": 78_569.505,
                "fill_count": 1,
                "ledger_revision": 5,
                "realized_pnl": 0.0,
                "total_costs": 30.495,
                "positions": [dict(row_abc)],
                "binding_lineage": [binding_id],
                "turnover_by_session": {"2026-12-12": 21_400.0},
                "unavailable_reason": None,
            },
            n=1,
            at="2026-12-12T02:00:00Z",
            binding=binding_id,
        )
        hb.update(
            tenant_id=tenant_id,
            runtime_id=runtime_id,
            capital_pool_id=pool_id,
            persona_id=persona_id,
        )
        store.project_event(hb)
        return store

    def _project_open_pnl(
        store: RuntimeSummaryProjectionStore,
        *,
        ev_id: str,
        at: str,
        price: float,
        pnl: float,
        currency: str,
        mark_as_of: str | None = None,
        mark_observed_at: str | None = None,
        pnl_as_of: str | None = None,
        source_ref: str | None = None,
        event_type: str = "pnl_snapshot",
        symbol: str = "ABC",
        include_metrics: bool = True,
    ) -> None:
        mark_ref: dict[str, object] = {
            "symbol": symbol,
            "price": price,
            "as_of": mark_as_of or at,
            "source_ref": source_ref if source_ref is not None else f"bars:{ev_id}",
            "quote_currency": currency,
        }
        if mark_observed_at is not None:
            mark_ref["observed_at"] = mark_observed_at
        metrics_payload: dict[str, object] = (
            {
                "pnl": pnl,
                "portfolio_value": 100_000.0 + pnl,
                "cash": 78_569.505,
                "initial_cash": 100_000.0,
                "fill_count": 1,
                "pnl_period_start_at": "2026-10-01T00:00:00Z",
                "valuation_mark_count": 1,
                "pnl_currency": currency,
            }
            if include_metrics
            else {}
        )
        store.project_event(
            {
                "event_id": ev_id,
                "event_type": event_type,
                "created_at": at,
                "pnl_as_of": pnl_as_of or at,
                "tenant_id": tenant_id,
                "runtime_id": runtime_id,
                "capital_pool_id": pool_id,
                "persona_id": persona_id,
                "binding_id": binding_id,
                "deployment_stage": "paper",
                "environment": "paper",
                "metrics": metrics_payload,
                "metadata": {
                    "valuation_method": "fill_cash_ledger_mark_to_market",
                    "mark_refs": [mark_ref],
                },
            }
        )

    def _get_raw(store: RuntimeSummaryProjectionStore) -> dict:
        raw = store.get(runtime_id, tenant_id=tenant_id)
        assert raw is not None
        return raw

    def _assert_account_available(
        label: str,
        pm12_resp: dict,
        ti: dict,
        rb: dict,
        *,
        unrealized: float,
        total: float,
        currency: str = "TWD",
    ) -> None:
        pm_sum = pm12_resp["data"]["summary"]
        bt = rb["binding_telemetry"]
        for reader_label, status, curr, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "available", f"{label}/{reader_label}: status={status}"
            assert curr == currency, f"{label}/{reader_label}: curr={curr}"
            assert rp == -30.495, f"{label}/{reader_label}: rp={rp}"
            assert up == unrealized, f"{label}/{reader_label}: up={up}"
            assert tp == total, f"{label}/{reader_label}: tp={tp}"

    def _assert_account_unavailable(
        label: str,
        pm12_resp: dict,
        ti: dict,
        rb: dict,
        *,
        expected_reason: str,
        expected_currency: str | None,
        expected_realized: float | None,
    ) -> None:
        pm_sum = pm12_resp["data"]["summary"]
        bt = rb["binding_telemetry"]
        for reader_label, status, reason, curr, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["ledger_pnl_unavailable_reason"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["ledger_pnl_unavailable_reason"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["ledger_pnl_unavailable_reason"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "unavailable", f"{label}/{reader_label}: status={status}"
            assert reason == expected_reason, f"{label}/{reader_label}: reason={reason}"
            assert curr == expected_currency, f"{label}/{reader_label}: curr={curr}"
            assert rp == expected_realized, f"{label}/{reader_label}: rp={rp}"
            assert up is None and tp is None, f"{label}/{reader_label}: leaked ({up}, {tp})"

    def _assert_pos_masked(
        label: str,
        pm12_resp: dict,
        ti: dict,
        rb: dict,
        *,
        expected_reason: str = "mark_after_snapshot_cutoff",
        expected_realized: float | None = -30.495,
        expected_currency: str | None = "TWD",
    ) -> None:
        pm_sum = pm12_resp["data"]["summary"]
        pm_inst = pm_sum["instrument_breakdown"][0]
        ti_pos = ti["positions"][0]
        rb_pos = rb["positions"][0]
        assert pm_inst["ledger_pnl_status"] == "unavailable", f"{label}/pm12_pos: status={pm_inst['ledger_pnl_status']}"
        assert pm_inst["ledger_pnl_unavailable_reason"] == expected_reason, f"{label}/pm12_pos: reason={pm_inst['ledger_pnl_unavailable_reason']}"
        assert pm_inst["realized_pnl"] == expected_realized, f"{label}/pm12_pos: rp={pm_inst['realized_pnl']}"
        assert pm_inst["unrealized_pnl"] is None, f"{label}/pm12_pos: up={pm_inst['unrealized_pnl']}"
        assert pm_inst["total_pnl"] is None, f"{label}/pm12_pos: tp={pm_inst['total_pnl']}"
        assert pm_inst["market_value"] is None, f"{label}/pm12_pos: mv={pm_inst['market_value']}"
        assert pm_inst["currency"] == expected_currency, f"{label}/pm12_pos: curr={pm_inst['currency']}"
        assert ti_pos["pnl_status"] == "unavailable", f"{label}/provider_pos: status={ti_pos['pnl_status']}"
        assert ti_pos["pnl_unavailable_reason"] == expected_reason, f"{label}/provider_pos: reason={ti_pos['pnl_unavailable_reason']}"
        assert ti_pos["realized_pnl"] == expected_realized, f"{label}/provider_pos: rp={ti_pos['realized_pnl']}"
        assert ti_pos["unrealized_pnl"] is None, f"{label}/provider_pos: up={ti_pos['unrealized_pnl']}"
        assert ti_pos["mark_price"] is None, f"{label}/provider_pos: mark_price={ti_pos['mark_price']}"
        assert ti_pos["mark_as_of"] is None, f"{label}/provider_pos: mark_as_of={ti_pos['mark_as_of']}"
        assert rb_pos["pnl_status"] == "unavailable", f"{label}/readback_pos: status={rb_pos['pnl_status']}"
        assert rb_pos["pnl_unavailable_reason"] == expected_reason, f"{label}/readback_pos: reason={rb_pos['pnl_unavailable_reason']}"
        assert rb_pos["realized_pnl"] == expected_realized, f"{label}/readback_pos: rp={rb_pos['realized_pnl']}"
        assert rb_pos["unrealized_pnl"] is None, f"{label}/readback_pos: up={rb_pos['unrealized_pnl']}"
        assert rb_pos["mark_price"] is None, f"{label}/readback_pos: mark_price={rb_pos['mark_price']}"

    # 1. Full 24-case matrix: (drawdown_snapshot, pnl_snapshot) x (TWD, USD) x mark (02:19, 02:20) x (early_late, late_early, late_only)
    early_twd = dict(
        ev_id="pnl-r15-early-0201",
        at="2026-12-12T02:01:00Z",
        price=2150.0,
        pnl=69.505,
        currency="TWD",
        source_ref="bars:r15-early-0201",
    )
    for event_type in ("drawdown_snapshot", "pnl_snapshot"):
        for currency in ("TWD", "USD"):
            for mark_as_of in ("2026-12-12T02:19:00Z", "2026-12-12T02:20:00Z"):
                late_ev = dict(
                    ev_id=f"pnl-r15-{event_type}-{currency}-{mark_as_of[11:16]}",
                    at="2026-12-12T04:00:00Z",
                    pnl_as_of="2026-12-12T02:20:00Z",
                    price=2200.0,
                    pnl=569.505,
                    currency=currency,
                    mark_as_of=mark_as_of,
                    mark_observed_at="2026-12-12T04:00:00Z",
                    source_ref=f"bars:r15-late-{currency}-{mark_as_of[11:16]}",
                    event_type=event_type,
                )
                for seq_name, events in (
                    ("early_late", (early_twd, late_ev)),
                    ("late_early", (late_ev, early_twd)),
                    ("late_only", (late_ev,)),
                ):
                    label = f"{event_type}_{currency}_{mark_as_of[11:16]}_{seq_name}"
                    store = _new_store(with_pre_cutoff_fill_currency=False)
                    for ev in events:
                        _project_open_pnl(store, **ev)
                    raw = _get_raw(store)

                    # Pre-cutoff: 03:00Z
                    facts_3 = read_agora_ledger_pnl_facts(raw, snapshot_at="2026-12-12T03:00:00Z")
                    assert facts_3["_raw_pnl_after_cutoff"] is True, f"{label}_0300: expected _raw_pnl_after_cutoff=True"
                    _m3, pm12_3, ti_3, rb_3 = _r2_run_all_readers(binding, raw, snap="2026-12-12T03:00:00Z")
                    if seq_name in ("early_late", "late_early"):
                        _assert_account_available(f"{label}_0300", pm12_3, ti_3, rb_3, unrealized=100.0, total=69.505, currency="TWD")
                        _assert_pos_masked(f"{label}_0300", pm12_3, ti_3, rb_3)
                    else:
                        _assert_account_unavailable(f"{label}_0300", pm12_3, ti_3, rb_3, expected_reason="no_currency_fact", expected_currency=None, expected_realized=None)
                        _assert_pos_masked(f"{label}_0300", pm12_3, ti_3, rb_3, expected_reason="no_currency_fact", expected_realized=None, expected_currency=None)

                    # Post-cutoff control: 05:00Z
                    _m5, pm12_5, ti_5, rb_5 = _r2_run_all_readers(binding, raw, snap="2026-12-12T05:00:00Z")
                    if event_type == "pnl_snapshot":
                        if currency == "TWD":
                            _assert_account_available(f"{label}_0500", pm12_5, ti_5, rb_5, unrealized=600.0, total=569.505, currency="TWD")
                            assert ti_5["positions"][0]["mark_price"] == 2200.0, f"{label}_0500/provider: mark"
                            assert rb_5["positions"][0]["mark_price"] == 2200.0, f"{label}_0500/readback: mark"
                        else:
                            for rname, st, curr, rp, up, tp in (
                                ("pm12", pm12_5["data"]["summary"]["ledger_pnl_status"], pm12_5["data"]["summary"]["currency"], pm12_5["data"]["summary"]["realized_pnl"], pm12_5["data"]["summary"]["unrealized_pnl"], pm12_5["data"]["summary"]["total_pnl"]),
                                ("provider", ti_5["ledger_pnl_status"], ti_5["currency"], ti_5["realized_pnl"], ti_5["unrealized_pnl"], ti_5["pnl"]),
                            ):
                                assert (st, curr, rp, up, tp) == ("available", "USD", -30.495, 600.0, 569.505), f"{label}_0500/{rname}"
                            bt5 = rb_5["binding_telemetry"]
                            assert (bt5["ledger_pnl_status"], bt5["ledger_pnl_unavailable_reason"], bt5["currency"], bt5["realized_pnl"]) == ("unavailable", "currency_mismatch", None, None), f"{label}_0500/readback"
                    else:
                        if seq_name in ("early_late", "late_early"):
                            if currency == "TWD":
                                _assert_account_available(f"{label}_0500", pm12_5, ti_5, rb_5, unrealized=100.0, total=69.505, currency="TWD")
                                assert ti_5["positions"][0]["mark_price"] == 2200.0, f"{label}_0500/provider: mark"
                                assert rb_5["positions"][0]["mark_price"] == 2200.0, f"{label}_0500/readback: mark"
                            else:
                                _assert_account_unavailable(f"{label}_0500", pm12_5, ti_5, rb_5, expected_reason="mixed_currency_without_fx", expected_currency=None, expected_realized=None)
                        else:
                            if currency == "TWD":
                                _assert_account_unavailable(f"{label}_0500", pm12_5, ti_5, rb_5, expected_reason="ledger_valuation_fill_count_unavailable", expected_currency="TWD", expected_realized=-30.495)
                                assert ti_5["positions"][0]["mark_price"] == 2200.0, f"{label}_0500/provider: mark"
                                assert rb_5["positions"][0]["mark_price"] == 2200.0, f"{label}_0500/readback: mark"
                            else:
                                for rname, st, reason, curr, rp, up, tp in (
                                    ("pm12", pm12_5["data"]["summary"]["ledger_pnl_status"], pm12_5["data"]["summary"]["ledger_pnl_unavailable_reason"], pm12_5["data"]["summary"]["currency"], pm12_5["data"]["summary"]["realized_pnl"], pm12_5["data"]["summary"]["unrealized_pnl"], pm12_5["data"]["summary"]["total_pnl"]),
                                    ("provider", ti_5["ledger_pnl_status"], ti_5["ledger_pnl_unavailable_reason"], ti_5["currency"], ti_5["realized_pnl"], ti_5["unrealized_pnl"], ti_5["pnl"]),
                                ):
                                    assert (st, reason, curr, rp, up, tp) == ("unavailable", "ledger_valuation_fill_count_unavailable", "USD", -30.495, None, None), f"{label}_0500/{rname}"
                                bt5 = rb_5["binding_telemetry"]
                                assert (bt5["ledger_pnl_status"], bt5["ledger_pnl_unavailable_reason"], bt5["currency"], bt5["realized_pnl"]) == ("unavailable", "currency_mismatch", None, None), f"{label}_0500/readback"

    # 2. Late-only drawdown_snapshot WITH pre-cutoff TWD fill currency (TWD & USD, mark_as_of=02:19Z, pnl_as_of=02:20Z, observed_at=04:00Z)
    for currency in ("TWD", "USD"):
        store_fill = _new_store(with_pre_cutoff_fill_currency=True)
        _project_open_pnl(
            store_fill,
            ev_id=f"pnl-r15-fill-{currency}",
            at="2026-12-12T04:00:00Z",
            pnl_as_of="2026-12-12T02:20:00Z",
            price=2200.0,
            pnl=569.505,
            currency=currency,
            mark_as_of="2026-12-12T02:19:00Z",
            mark_observed_at="2026-12-12T04:00:00Z",
            event_type="drawdown_snapshot",
        )
        raw_fill = _get_raw(store_fill)
        _mf3, pm12_f3, ti_f3, rb_f3 = _r2_run_all_readers(binding, raw_fill, snap="2026-12-12T03:00:00Z")
        _assert_account_unavailable(f"2_fill_{currency}_0300", pm12_f3, ti_f3, rb_f3, expected_reason="missing_pnl", expected_currency="TWD", expected_realized=-30.495)
        _assert_pos_masked(f"2_fill_{currency}_0300", pm12_f3, ti_f3, rb_f3)
        _mf5, pm12_f5, ti_f5, rb_f5 = _r2_run_all_readers(binding, raw_fill, snap="2026-12-12T05:00:00Z")
        if currency == "TWD":
            _assert_account_unavailable(f"2_fill_{currency}_0500", pm12_f5, ti_f5, rb_f5, expected_reason="ledger_valuation_fill_count_unavailable", expected_currency="TWD", expected_realized=-30.495)
            assert ti_f5["positions"][0]["mark_price"] == 2200.0
            assert rb_f5["positions"][0]["mark_price"] == 2200.0
        else:
            _assert_account_unavailable(f"2_fill_{currency}_0500", pm12_f5, ti_f5, rb_f5, expected_reason="mixed_currency_without_fx", expected_currency=None, expected_realized=None)

    # 3a. Earlier drawdown_snapshot (02:01Z TWD) + later mark-only update (02:19Z observed 04:00Z USD, empty metrics)
    # Without retained pnl_observed_at it is indistinguishable from a backdated post-cutoff scalar + mark-only update,
    # so it must fail closed at 03:00Z; with retained in-cutoff pnl_observed_at it is preserved.
    store_earlier = _new_store(with_pre_cutoff_fill_currency=False)
    _project_open_pnl(
        store_earlier,
        ev_id="pnl-r15-valid-0201",
        at="2026-12-12T02:01:00Z",
        pnl_as_of="2026-12-12T02:01:00Z",
        price=2150.0,
        pnl=69.505,
        currency="TWD",
        mark_as_of="2026-12-12T02:01:00Z",
        mark_observed_at="2026-12-12T02:01:00Z",
        event_type="drawdown_snapshot",
    )
    _project_open_pnl(
        store_earlier,
        ev_id="pnl-r15-mark-only-0219",
        at="2026-12-12T04:00:00Z",
        pnl_as_of="2026-12-12T04:00:00Z",
        price=2200.0,
        pnl=569.505,
        currency="USD",
        mark_as_of="2026-12-12T02:19:00Z",
        mark_observed_at="2026-12-12T04:00:00Z",
        event_type="drawdown_snapshot",
        include_metrics=False,
    )
    raw_earlier = _get_raw(store_earlier)
    facts_e3 = read_agora_ledger_pnl_facts(raw_earlier, snapshot_at="2026-12-12T03:00:00Z")
    assert facts_e3["_raw_pnl_after_cutoff"] is True
    assert facts_e3["currency"] is None
    assert facts_e3["realized_pnl"] is None
    _me3, pm12_e3, ti_e3, rb_e3 = _r2_run_all_readers(binding, raw_earlier, snap="2026-12-12T03:00:00Z")
    _assert_account_unavailable("3a_uncorroborated_0300", pm12_e3, ti_e3, rb_e3, expected_reason="no_currency_fact", expected_currency=None, expected_realized=None)
    _me5, pm12_e5, ti_e5, rb_e5 = _r2_run_all_readers(binding, raw_earlier, snap="2026-12-12T05:00:00Z")
    _assert_account_unavailable("3a_uncorroborated_0500", pm12_e5, ti_e5, rb_e5, expected_reason="mixed_currency_without_fx", expected_currency=None, expected_realized=None)

    raw_earlier_obs = copy.deepcopy(raw_earlier)
    raw_earlier_obs["pnl_observed_at"] = "2026-12-12T02:01:00Z"
    facts_eo3 = read_agora_ledger_pnl_facts(raw_earlier_obs, snapshot_at="2026-12-12T03:00:00Z")
    assert facts_eo3["_raw_pnl_after_cutoff"] is False
    assert facts_eo3["currency"] == "TWD"
    assert facts_eo3["realized_pnl"] == -30.495
    _meo3, pm12_eo3, ti_eo3, rb_eo3 = _r2_run_all_readers(binding, raw_earlier_obs, snap="2026-12-12T03:00:00Z")
    _assert_account_unavailable("3a_corroborated_0300", pm12_eo3, ti_eo3, rb_eo3, expected_reason="ledger_valuation_fill_count_unavailable", expected_currency="TWD", expected_realized=-30.495)

    # 3b. Valid pre-cutoff drawdown_snapshot (02:20Z, ABC mark 02:19Z observed 02:20Z TWD) + unrelated non-open XYZ mark (02:19Z observed 04:00Z USD)
    store_unrel = _new_store(with_pre_cutoff_fill_currency=False)
    _project_open_pnl(
        store_unrel,
        ev_id="pnl-r15-valid-0220",
        at="2026-12-12T02:20:00Z",
        pnl_as_of="2026-12-12T02:20:00Z",
        price=2150.0,
        pnl=69.505,
        currency="TWD",
        mark_as_of="2026-12-12T02:19:00Z",
        mark_observed_at="2026-12-12T02:20:00Z",
        event_type="drawdown_snapshot",
    )
    raw_unrel = copy.deepcopy(_get_raw(store_unrel))
    raw_unrel["_marks_by_symbol"]["XYZ"] = {
        "symbol": "XYZ",
        "price": 100.0,
        "as_of": "2026-12-12T02:19:00Z",
        "observed_at": "2026-12-12T04:00:00Z",
        "source_ref": "bars:xyz-late",
        "binding_id": binding_id,
        "quote_currency": "USD",
    }
    facts_u3 = read_agora_ledger_pnl_facts(raw_unrel, snapshot_at="2026-12-12T03:00:00Z")
    assert facts_u3["_raw_pnl_after_cutoff"] is False
    assert facts_u3["currency"] == "TWD"
    assert facts_u3["realized_pnl"] == -30.495
    _mu3, pm12_u3, ti_u3, rb_u3 = _r2_run_all_readers(binding, raw_unrel, snap="2026-12-12T03:00:00Z")
    _assert_account_unavailable("3b_unrelated_xyz_0300", pm12_u3, ti_u3, rb_u3, expected_reason="ledger_valuation_fill_count_unavailable", expected_currency="TWD", expected_realized=-30.495)
    assert pm12_u3["data"]["summary"]["instrument_breakdown"][0]["ledger_pnl_status"] == "available"
    assert ti_u3["positions"][0]["mark_price"] == 2150.0
    assert rb_u3["positions"][0]["mark_price"] == 2150.0

    # 3c. Foreign-scope ABC mark in mark_refs (runtime_id=rt-other, as_of=02:19Z, observed_at=04:00Z, USD)
    raw_foreign = copy.deepcopy(_get_raw(store_unrel))
    raw_foreign["mark_refs"] = [
        {
            "symbol": "ABC",
            "price": 9999.0,
            "as_of": "2026-12-12T02:19:00Z",
            "observed_at": "2026-12-12T04:00:00Z",
            "source_ref": "bars:foreign-abc",
            "runtime_id": "rt-other",
            "binding_id": binding_id,
            "quote_currency": "USD",
        }
    ]
    facts_fr3 = read_agora_ledger_pnl_facts(raw_foreign, snapshot_at="2026-12-12T03:00:00Z")
    assert facts_fr3["_raw_pnl_after_cutoff"] is False
    assert facts_fr3["currency"] == "TWD"
    assert facts_fr3["realized_pnl"] == -30.495
    _mfr3, pm12_fr3, ti_fr3, rb_fr3 = _r2_run_all_readers(binding, raw_foreign, snap="2026-12-12T03:00:00Z")
    _assert_account_unavailable("3c_foreign_mark_ref_0300", pm12_fr3, ti_fr3, rb_fr3, expected_reason="ledger_valuation_fill_count_unavailable", expected_currency="TWD", expected_realized=-30.495)
    assert pm12_fr3["data"]["summary"]["instrument_breakdown"][0]["ledger_pnl_status"] == "available"
    assert ti_fr3["positions"][0]["mark_price"] == 2150.0
    assert rb_fr3["positions"][0]["mark_price"] == 2150.0

    # 3d. Compact payload with _marks_by_symbol removed (late mark only on raw["positions"][0])
    late_dd_usd = dict(
        ev_id="pnl-r15-compact-usd",
        at="2026-12-12T04:00:00Z",
        pnl_as_of="2026-12-12T02:20:00Z",
        price=2200.0,
        pnl=569.505,
        currency="USD",
        mark_as_of="2026-12-12T02:19:00Z",
        mark_observed_at="2026-12-12T04:00:00Z",
        event_type="drawdown_snapshot",
    )
    store_cmp_early = _new_store(with_pre_cutoff_fill_currency=False)
    _project_open_pnl(store_cmp_early, **early_twd)
    _project_open_pnl(store_cmp_early, **late_dd_usd)
    raw_cmp_early = copy.deepcopy(_get_raw(store_cmp_early))
    raw_cmp_early.pop("_marks_by_symbol", None)
    assert raw_cmp_early["positions"][0]["mark_as_of"] == "2026-12-12T02:19:00Z"
    assert raw_cmp_early["positions"][0]["mark_observed_at"] == "2026-12-12T04:00:00Z"
    _mce3, pm12_ce3, ti_ce3, rb_ce3 = _r2_run_all_readers(binding, raw_cmp_early, snap="2026-12-12T03:00:00Z")
    _assert_account_available("3d_compact_early_late_0300", pm12_ce3, ti_ce3, rb_ce3, unrealized=100.0, total=69.505, currency="TWD")
    _assert_pos_masked("3d_compact_early_late_0300", pm12_ce3, ti_ce3, rb_ce3)

    store_cmp_only = _new_store(with_pre_cutoff_fill_currency=False)
    _project_open_pnl(store_cmp_only, **late_dd_usd)
    raw_cmp_only = copy.deepcopy(_get_raw(store_cmp_only))
    raw_cmp_only.pop("_marks_by_symbol", None)
    _mco3, pm12_co3, ti_co3, rb_co3 = _r2_run_all_readers(binding, raw_cmp_only, snap="2026-12-12T03:00:00Z")
    _assert_account_unavailable("3d_compact_late_only_0300", pm12_co3, ti_co3, rb_co3, expected_reason="no_currency_fact", expected_currency=None, expected_realized=None)
    _assert_pos_masked("3d_compact_late_only_0300", pm12_co3, ti_co3, rb_co3, expected_reason="no_currency_fact", expected_realized=None, expected_currency=None)

    # 3e. Non-Z timezone offset (+08:00: 10:19==02:19Z, 10:20==02:20Z, 12:00==04:00Z)
    store_tz = _new_store(with_pre_cutoff_fill_currency=False)
    _project_open_pnl(store_tz, **early_twd)
    _project_open_pnl(
        store_tz,
        ev_id="pnl-r15-tz-usd",
        at="2026-12-12T12:00:00+08:00",
        pnl_as_of="2026-12-12T10:20:00+08:00",
        price=2200.0,
        pnl=569.505,
        currency="USD",
        mark_as_of="2026-12-12T10:19:00+08:00",
        mark_observed_at="2026-12-12T12:00:00+08:00",
        event_type="drawdown_snapshot",
    )
    raw_tz = _get_raw(store_tz)
    _mtz3, pm12_tz3, ti_tz3, rb_tz3 = _r2_run_all_readers(binding, raw_tz, snap="2026-12-12T03:00:00Z")
    _assert_account_available("3e_tz_offset_0300", pm12_tz3, ti_tz3, rb_tz3, unrealized=100.0, total=69.505, currency="TWD")
    _assert_pos_masked("3e_tz_offset_0300", pm12_tz3, ti_tz3, rb_tz3)
    _mtz5, pm12_tz5, ti_tz5, rb_tz5 = _r2_run_all_readers(binding, raw_tz, snap="2026-12-12T05:00:00Z")
    _assert_account_unavailable("3e_tz_offset_0500", pm12_tz5, ti_tz5, rb_tz5, expected_reason="mixed_currency_without_fx", expected_currency=None, expected_realized=None)


def test_review_r16_later_mark_only_update_isolates_unpaired_scalar_currency() -> None:
    """PR #9103 R16: a later mark-only update must not re-admit post-cutoff unpaired scalar currency."""
    import copy
    import itertools
    from services.control_plane.bff.agora.performance.service import read_agora_ledger_pnl_facts
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
    from services.telemetry.test_runtime_summary_ledger_book import ROW_2330, heartbeat

    tenant_id = "tenant-parity"
    persona_id = "persona-parity"
    pool_id = "pool-parity"
    runtime_id = "rt-parity-1"
    binding_id = "rb-parity-1"
    binding = {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }
    row_abc = {
        **ROW_2330,
        "instrument_id": "eq:ABC",
        "symbol": "ABC",
        "normalised_underlying": "ABC",
        "quantity": 10.0,
        "average_entry_price": 2140.0,
        "costs": 30.495,
        "realized_pnl": 0.0,
    }

    def _new_store(*, with_pre_cutoff_fill_currency: bool = False) -> RuntimeSummaryProjectionStore:
        store = RuntimeSummaryProjectionStore(None)
        if with_pre_cutoff_fill_currency:
            store.project_event(
                {
                    "event_id": "fill-r16-abc-1",
                    "event_type": "paper_fill_simulated",
                    "created_at": "2026-12-12T01:59:00Z",
                    "tenant_id": tenant_id,
                    "runtime_id": runtime_id,
                    "capital_pool_id": pool_id,
                    "persona_id": persona_id,
                    "binding_id": binding_id,
                    "deployment_stage": "paper",
                    "environment": "paper",
                    "metrics": {
                        "symbol": "ABC",
                        "fill_quantity": 10.0,
                        "fill_price": 2140.0,
                        "action": "buy",
                        "submitted_to_broker": False,
                    },
                    "metadata": {
                        "symbol": "ABC",
                        "currency": "TWD",
                        "ledger_fill_count": 1,
                    },
                }
            )
        hb = heartbeat(
            {
                "initial_cash": 100_000.0,
                "cash": 78_569.505,
                "fill_count": 1,
                "ledger_revision": 5,
                "realized_pnl": 0.0,
                "total_costs": 30.495,
                "positions": [dict(row_abc)],
                "binding_lineage": [binding_id],
                "turnover_by_session": {"2026-12-12": 21_400.0},
                "unavailable_reason": None,
            },
            n=1,
            at="2026-12-12T02:00:00Z",
            binding=binding_id,
        )
        hb.update(
            tenant_id=tenant_id,
            runtime_id=runtime_id,
            capital_pool_id=pool_id,
            persona_id=persona_id,
        )
        store.project_event(hb)
        return store

    def _project_open_pnl(
        store: RuntimeSummaryProjectionStore,
        *,
        ev_id: str,
        at: str,
        price: float,
        pnl: float,
        currency: str | None,
        mark_as_of: str | None = None,
        mark_observed_at: str | None = None,
        pnl_as_of: str | None = None,
        source_ref: str | None = None,
        event_type: str = "pnl_snapshot",
        symbol: str = "ABC",
        include_metrics: bool = True,
    ) -> None:
        mark_ref: dict[str, object] = {
            "symbol": symbol,
            "price": price,
            "as_of": mark_as_of or at,
            "source_ref": source_ref if source_ref is not None else f"bars:{ev_id}",
        }
        if currency is not None:
            mark_ref["quote_currency"] = currency
        if mark_observed_at is not None:
            mark_ref["observed_at"] = mark_observed_at
        metrics_payload: dict[str, object] = (
            {
                "pnl": pnl,
                "portfolio_value": 100_000.0 + pnl,
                "cash": 78_569.505,
                "initial_cash": 100_000.0,
                "fill_count": 1,
                "pnl_period_start_at": "2026-10-01T00:00:00Z",
                "valuation_mark_count": 1,
                "pnl_currency": currency,
            }
            if include_metrics
            else {}
        )
        store.project_event(
            {
                "event_id": ev_id,
                "event_type": event_type,
                "created_at": at,
                "pnl_as_of": pnl_as_of or at,
                "tenant_id": tenant_id,
                "runtime_id": runtime_id,
                "capital_pool_id": pool_id,
                "persona_id": persona_id,
                "binding_id": binding_id,
                "deployment_stage": "paper",
                "environment": "paper",
                "metrics": metrics_payload,
                "metadata": {
                    "valuation_method": "fill_cash_ledger_mark_to_market",
                    "mark_refs": [mark_ref],
                },
            }
        )

    def _get_raw(store: RuntimeSummaryProjectionStore) -> dict:
        raw = store.get(runtime_id, tenant_id=tenant_id)
        assert raw is not None
        return raw

    def _assert_account_available(
        label: str,
        pm12_resp: dict,
        ti: dict,
        rb: dict,
        *,
        unrealized: float,
        total: float,
        currency: str = "TWD",
    ) -> None:
        pm_sum = pm12_resp["data"]["summary"]
        bt = rb["binding_telemetry"]
        for reader_label, status, curr, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "available", f"{label}/{reader_label}: status={status}"
            assert curr == currency, f"{label}/{reader_label}: curr={curr}"
            assert rp == -30.495, f"{label}/{reader_label}: rp={rp}"
            assert up == unrealized, f"{label}/{reader_label}: up={up}"
            assert tp == total, f"{label}/{reader_label}: tp={tp}"

    def _assert_account_unavailable(
        label: str,
        pm12_resp: dict,
        ti: dict,
        rb: dict,
        *,
        expected_reason: str,
        expected_currency: str | None,
        expected_realized: float | None,
    ) -> None:
        pm_sum = pm12_resp["data"]["summary"]
        bt = rb["binding_telemetry"]
        for reader_label, status, reason, curr, rp, up, tp in (
            ("pm12", pm_sum["ledger_pnl_status"], pm_sum["ledger_pnl_unavailable_reason"], pm_sum["currency"], pm_sum["realized_pnl"], pm_sum["unrealized_pnl"], pm_sum["total_pnl"]),
            ("provider", ti["ledger_pnl_status"], ti["ledger_pnl_unavailable_reason"], ti["currency"], ti["realized_pnl"], ti["unrealized_pnl"], ti["pnl"]),
            ("readback", bt["ledger_pnl_status"], bt["ledger_pnl_unavailable_reason"], bt["currency"], bt["realized_pnl"], bt["unrealized_pnl"], bt["pnl"]),
        ):
            assert status == "unavailable", f"{label}/{reader_label}: status={status}"
            assert reason == expected_reason, f"{label}/{reader_label}: reason={reason}"
            assert curr == expected_currency, f"{label}/{reader_label}: curr={curr}"
            assert rp == expected_realized, f"{label}/{reader_label}: rp={rp}"
            assert up is None and tp is None, f"{label}/{reader_label}: leaked ({up}, {tp})"

    def _assert_pos_masked(
        label: str,
        pm12_resp: dict,
        ti: dict,
        rb: dict,
        *,
        expected_reason: str = "mark_after_snapshot_cutoff",
        expected_realized: float | None = -30.495,
        expected_currency: str | None = "TWD",
    ) -> None:
        pm_sum = pm12_resp["data"]["summary"]
        pm_inst = pm_sum["instrument_breakdown"][0]
        ti_pos = ti["positions"][0]
        rb_pos = rb["positions"][0]
        assert pm_inst["ledger_pnl_status"] == "unavailable", f"{label}/pm12_pos: status={pm_inst['ledger_pnl_status']}"
        assert pm_inst["ledger_pnl_unavailable_reason"] == expected_reason, f"{label}/pm12_pos: reason={pm_inst['ledger_pnl_unavailable_reason']}"
        assert pm_inst["realized_pnl"] == expected_realized, f"{label}/pm12_pos: rp={pm_inst['realized_pnl']}"
        assert pm_inst["unrealized_pnl"] is None, f"{label}/pm12_pos: up={pm_inst['unrealized_pnl']}"
        assert pm_inst["total_pnl"] is None, f"{label}/pm12_pos: tp={pm_inst['total_pnl']}"
        assert pm_inst["market_value"] is None, f"{label}/pm12_pos: mv={pm_inst['market_value']}"
        assert pm_inst["currency"] == expected_currency, f"{label}/pm12_pos: curr={pm_inst['currency']}"
        assert ti_pos["pnl_status"] == "unavailable", f"{label}/provider_pos: status={ti_pos['pnl_status']}"
        assert ti_pos["pnl_unavailable_reason"] == expected_reason, f"{label}/provider_pos: reason={ti_pos['pnl_unavailable_reason']}"
        assert ti_pos["realized_pnl"] == expected_realized, f"{label}/provider_pos: rp={ti_pos['realized_pnl']}"
        assert ti_pos["unrealized_pnl"] is None, f"{label}/provider_pos: up={ti_pos['unrealized_pnl']}"
        assert ti_pos["mark_price"] is None, f"{label}/provider_pos: mark_price={ti_pos['mark_price']}"
        assert ti_pos["mark_as_of"] is None, f"{label}/provider_pos: mark_as_of={ti_pos['mark_as_of']}"
        assert rb_pos["pnl_status"] == "unavailable", f"{label}/readback_pos: status={rb_pos['pnl_status']}"
        assert rb_pos["pnl_unavailable_reason"] == expected_reason, f"{label}/readback_pos: reason={rb_pos['pnl_unavailable_reason']}"
        assert rb_pos["realized_pnl"] == expected_realized, f"{label}/readback_pos: rp={rb_pos['realized_pnl']}"
        assert rb_pos["unrealized_pnl"] is None, f"{label}/readback_pos: up={rb_pos['unrealized_pnl']}"
        assert rb_pos["mark_price"] is None, f"{label}/readback_pos: mark_price={rb_pos['mark_price']}"

    def _make_late_dd(currency: str) -> dict:
        return dict(
            ev_id=f"pnl-r16-late-{currency}",
            at="2026-12-12T04:00:00Z",
            pnl_as_of="2026-12-12T02:20:00Z",
            price=2200.0,
            pnl=569.505,
            currency=currency,
            mark_as_of="2026-12-12T02:19:00Z",
            mark_observed_at="2026-12-12T04:00:00Z",
            source_ref=f"bars:r16-late-{currency}",
            event_type="drawdown_snapshot",
        )

    def _make_mark_only(
        currency: str | None,
        *,
        symbol: str = "ABC",
        at: str = "2026-12-12T04:15:00Z",
        mark_as_of: str | None = None,
        mark_observed_at: str | None = None,
        price: float = 2300.0,
        ev_id: str | None = None,
    ) -> dict:
        return dict(
            ev_id=ev_id or f"pnl-r16-mark-{symbol}-{currency or 'none'}",
            at=at,
            pnl_as_of=at,
            price=price,
            pnl=0.0,
            currency=currency,
            mark_as_of=mark_as_of or at,
            mark_observed_at=mark_observed_at or at,
            source_ref=f"bars:r16-mark-{symbol}-{currency or 'none'}",
            event_type="drawdown_snapshot",
            symbol=symbol,
            include_metrics=False,
        )

    early_twd = dict(
        ev_id="pnl-r16-early-0201",
        at="2026-12-12T02:01:00Z",
        price=2150.0,
        pnl=69.505,
        currency="TWD",
        source_ref="bars:r16-early-0201",
    )

    # 1. Late-only L + M in both arrival orders (LM, ML) for both TWD and USD.
    for currency in ("TWD", "USD"):
        late_ev = _make_late_dd(currency)
        mark_ev = _make_mark_only(currency)
        for seq_name, events in (("LM", (late_ev, mark_ev)), ("ML", (mark_ev, late_ev))):
            label = f"1_late_only_{currency}_{seq_name}"
            store = _new_store(with_pre_cutoff_fill_currency=False)
            for ev in events:
                _project_open_pnl(store, **ev)
            raw = _get_raw(store)
            assert raw["_marks_by_symbol"]["ABC"]["as_of"] == "2026-12-12T04:15:00Z"
            assert raw["positions"][0]["mark_price"] == 2300.0

            facts_3 = read_agora_ledger_pnl_facts(raw, snapshot_at="2026-12-12T03:00:00Z")
            assert facts_3["_raw_pnl_after_cutoff"] is True, f"{label}_0300: expected _raw_pnl_after_cutoff=True"
            _m3, pm12_3, ti_3, rb_3 = _r2_run_all_readers(binding, raw, snap="2026-12-12T03:00:00Z")
            _assert_account_unavailable(f"{label}_0300", pm12_3, ti_3, rb_3, expected_reason="no_currency_fact", expected_currency=None, expected_realized=None)
            _assert_pos_masked(f"{label}_0300", pm12_3, ti_3, rb_3, expected_reason="no_currency_fact", expected_realized=None, expected_currency=None)

            _m5, pm12_5, ti_5, rb_5 = _r2_run_all_readers(binding, raw, snap="2026-12-12T05:00:00Z")
            if currency == "TWD":
                _assert_account_unavailable(f"{label}_0500", pm12_5, ti_5, rb_5, expected_reason="ledger_valuation_fill_count_unavailable", expected_currency="TWD", expected_realized=-30.495)
                assert ti_5["positions"][0]["mark_price"] == 2300.0, f"{label}_0500/provider: mark"
                assert rb_5["positions"][0]["mark_price"] == 2300.0, f"{label}_0500/readback: mark"
            else:
                for rname, st, reason, curr, rp, up, tp in (
                    ("pm12", pm12_5["data"]["summary"]["ledger_pnl_status"], pm12_5["data"]["summary"]["ledger_pnl_unavailable_reason"], pm12_5["data"]["summary"]["currency"], pm12_5["data"]["summary"]["realized_pnl"], pm12_5["data"]["summary"]["unrealized_pnl"], pm12_5["data"]["summary"]["total_pnl"]),
                    ("provider", ti_5["ledger_pnl_status"], ti_5["ledger_pnl_unavailable_reason"], ti_5["currency"], ti_5["realized_pnl"], ti_5["unrealized_pnl"], ti_5["pnl"]),
                ):
                    assert (st, reason, curr, rp, up, tp) == ("unavailable", "ledger_valuation_fill_count_unavailable", "USD", -30.495, None, None), f"{label}_0500/{rname}"
                bt5 = rb_5["binding_telemetry"]
                assert (bt5["ledger_pnl_status"], bt5["ledger_pnl_unavailable_reason"], bt5["currency"], bt5["realized_pnl"]) == ("unavailable", "currency_mismatch", None, None), f"{label}_0500/readback"

    # 1b. Late-only L + M with mismatched/absent M currency.
    for label, l_curr, m_curr in (
        ("1b_L_TWD_M_USD", "TWD", "USD"),
        ("1b_L_USD_M_TWD", "USD", "TWD"),
        ("1b_L_TWD_M_none", "TWD", None),
    ):
        store = _new_store(with_pre_cutoff_fill_currency=False)
        _project_open_pnl(store, **_make_late_dd(l_curr))
        _project_open_pnl(store, **_make_mark_only(m_curr))
        raw = _get_raw(store)
        _m3, pm12_3, ti_3, rb_3 = _r2_run_all_readers(binding, raw, snap="2026-12-12T03:00:00Z")
        _assert_account_unavailable(f"{label}_0300", pm12_3, ti_3, rb_3, expected_reason="no_currency_fact", expected_currency=None, expected_realized=None)
        _assert_pos_masked(f"{label}_0300", pm12_3, ti_3, rb_3, expected_reason="no_currency_fact", expected_realized=None, expected_currency=None)

    # 2. early_twd + USD L + USD M in ALL 6 arrival orders.
    usd_l = _make_late_dd("USD")
    usd_m = _make_mark_only("USD")
    for perm in itertools.permutations((("E", early_twd), ("L", usd_l), ("M", usd_m))):
        order_label = "".join(name for name, _ in perm)
        label = f"2_early_usd_LM_{order_label}"
        store = _new_store(with_pre_cutoff_fill_currency=False)
        for _, ev in perm:
            _project_open_pnl(store, **ev)
        raw = _get_raw(store)
        assert raw["_marks_by_symbol"]["ABC"]["as_of"] == "2026-12-12T04:15:00Z"
        _m3, pm12_3, ti_3, rb_3 = _r2_run_all_readers(binding, raw, snap="2026-12-12T03:00:00Z")
        _assert_account_available(f"{label}_0300", pm12_3, ti_3, rb_3, unrealized=100.0, total=69.505, currency="TWD")
        _assert_pos_masked(f"{label}_0300", pm12_3, ti_3, rb_3)
        _m5, pm12_5, ti_5, rb_5 = _r2_run_all_readers(binding, raw, snap="2026-12-12T05:00:00Z")
        _assert_account_unavailable(f"{label}_0500", pm12_5, ti_5, rb_5, expected_reason="mixed_currency_without_fx", expected_currency=None, expected_realized=None)

    # 2b. early_twd + TWD L + TWD M (ELM, EML) and cross-currency early_twd + USD L + TWD M.
    twd_l = _make_late_dd("TWD")
    twd_m = _make_mark_only("TWD")
    for label, seq in (
        ("2b_early_twd_LM_ELM", (early_twd, twd_l, twd_m)),
        ("2b_early_twd_LM_EML", (early_twd, twd_m, twd_l)),
    ):
        store = _new_store(with_pre_cutoff_fill_currency=False)
        for ev in seq:
            _project_open_pnl(store, **ev)
        raw = _get_raw(store)
        _m3, pm12_3, ti_3, rb_3 = _r2_run_all_readers(binding, raw, snap="2026-12-12T03:00:00Z")
        _assert_account_available(f"{label}_0300", pm12_3, ti_3, rb_3, unrealized=100.0, total=69.505, currency="TWD")
        _assert_pos_masked(f"{label}_0300", pm12_3, ti_3, rb_3)
        _m5, pm12_5, ti_5, rb_5 = _r2_run_all_readers(binding, raw, snap="2026-12-12T05:00:00Z")
        _assert_account_available(f"{label}_0500", pm12_5, ti_5, rb_5, unrealized=100.0, total=69.505, currency="TWD")
        assert ti_5["positions"][0]["mark_price"] == 2300.0, f"{label}_0500/provider: mark"
        assert rb_5["positions"][0]["mark_price"] == 2300.0, f"{label}_0500/readback: mark"

    store_2c = _new_store(with_pre_cutoff_fill_currency=False)
    for ev in (early_twd, usd_l, twd_m):
        _project_open_pnl(store_2c, **ev)
    raw_2c = _get_raw(store_2c)
    _m2c3, pm12_2c3, ti_2c3, rb_2c3 = _r2_run_all_readers(binding, raw_2c, snap="2026-12-12T03:00:00Z")
    _assert_account_available("2c_early_usd_L_twd_M_0300", pm12_2c3, ti_2c3, rb_2c3, unrealized=100.0, total=69.505, currency="TWD")
    _assert_pos_masked("2c_early_usd_L_twd_M_0300", pm12_2c3, ti_2c3, rb_2c3)

    # 3. Pre-cutoff TWD fill (01:59Z) + L + M in both orders (LM, ML) for USD and TWD.
    for currency in ("USD", "TWD"):
        late_ev = _make_late_dd(currency)
        mark_ev = _make_mark_only(currency)
        for seq_name, events in (("LM", (late_ev, mark_ev)), ("ML", (mark_ev, late_ev))):
            label = f"3_fill_{currency}_{seq_name}"
            store = _new_store(with_pre_cutoff_fill_currency=True)
            for ev in events:
                _project_open_pnl(store, **ev)
            raw = _get_raw(store)
            _m3, pm12_3, ti_3, rb_3 = _r2_run_all_readers(binding, raw, snap="2026-12-12T03:00:00Z")
            _assert_account_unavailable(f"{label}_0300", pm12_3, ti_3, rb_3, expected_reason="missing_pnl", expected_currency="TWD", expected_realized=-30.495)
            _assert_pos_masked(f"{label}_0300", pm12_3, ti_3, rb_3)
            _m5, pm12_5, ti_5, rb_5 = _r2_run_all_readers(binding, raw, snap="2026-12-12T05:00:00Z")
            if currency == "USD":
                _assert_account_unavailable(f"{label}_0500", pm12_5, ti_5, rb_5, expected_reason="mixed_currency_without_fx", expected_currency=None, expected_realized=None)
            else:
                _assert_account_unavailable(f"{label}_0500", pm12_5, ti_5, rb_5, expected_reason="ledger_valuation_fill_count_unavailable", expected_currency="TWD", expected_realized=-30.495)
                assert ti_5["positions"][0]["mark_price"] == 2300.0
                assert rb_5["positions"][0]["mark_price"] == 2300.0

    # 4a. Paired pnl_snapshot early_twd + later mark-only M (TWD and USD, both orders).
    for currency in ("TWD", "USD"):
        mark_ev = _make_mark_only(currency)
        for seq_name, events in (("EM", (early_twd, mark_ev)), ("ME", (mark_ev, early_twd))):
            label = f"4a_paired_early_M_{currency}_{seq_name}"
            store = _new_store(with_pre_cutoff_fill_currency=False)
            for ev in events:
                _project_open_pnl(store, **ev)
            raw = _get_raw(store)
            _m3, pm12_3, ti_3, rb_3 = _r2_run_all_readers(binding, raw, snap="2026-12-12T03:00:00Z")
            _assert_account_available(f"{label}_0300", pm12_3, ti_3, rb_3, unrealized=100.0, total=69.505, currency="TWD")
            _assert_pos_masked(f"{label}_0300", pm12_3, ti_3, rb_3)
            _m5, pm12_5, ti_5, rb_5 = _r2_run_all_readers(binding, raw, snap="2026-12-12T05:00:00Z")
            if currency == "TWD":
                _assert_account_available(f"{label}_0500", pm12_5, ti_5, rb_5, unrealized=100.0, total=69.505, currency="TWD")
                assert ti_5["positions"][0]["mark_price"] == 2300.0
                assert rb_5["positions"][0]["mark_price"] == 2300.0
            else:
                _assert_account_unavailable(f"{label}_0500", pm12_5, ti_5, rb_5, expected_reason="mixed_currency_without_fx", expected_currency=None, expected_realized=None)

    # 4b. Late paired pnl_snapshot L_pnl + M (same currency), late-only and with early_twd.
    for currency in ("TWD", "USD"):
        late_pnl = {**_make_late_dd(currency), "ev_id": f"pnl-r16-late-pnl-{currency}", "event_type": "pnl_snapshot"}
        mark_ev = _make_mark_only(currency)
        for seq_name, events, has_early in (
            ("LM", (late_pnl, mark_ev), False),
            ("ML", (mark_ev, late_pnl), False),
            ("ELM", (early_twd, late_pnl, mark_ev), True),
            ("MLE", (mark_ev, late_pnl, early_twd), True),
        ):
            label = f"4b_paired_late_{currency}_{seq_name}"
            store = _new_store(with_pre_cutoff_fill_currency=False)
            for ev in events:
                _project_open_pnl(store, **ev)
            raw = _get_raw(store)
            _m3, pm12_3, ti_3, rb_3 = _r2_run_all_readers(binding, raw, snap="2026-12-12T03:00:00Z")
            if has_early:
                _assert_account_available(f"{label}_0300", pm12_3, ti_3, rb_3, unrealized=100.0, total=69.505, currency="TWD")
                _assert_pos_masked(f"{label}_0300", pm12_3, ti_3, rb_3)
            else:
                _assert_account_unavailable(f"{label}_0300", pm12_3, ti_3, rb_3, expected_reason="no_currency_fact", expected_currency=None, expected_realized=None)
                _assert_pos_masked(f"{label}_0300", pm12_3, ti_3, rb_3, expected_reason="no_currency_fact", expected_realized=None, expected_currency=None)
            _m5, pm12_5, ti_5, rb_5 = _r2_run_all_readers(binding, raw, snap="2026-12-12T05:00:00Z")
            if currency == "TWD":
                _assert_account_available(f"{label}_0500", pm12_5, ti_5, rb_5, unrealized=600.0, total=569.505, currency="TWD")
                assert ti_5["positions"][0]["mark_price"] == 2300.0
                assert rb_5["positions"][0]["mark_price"] == 2300.0
            else:
                for rname, st, curr, rp, up, tp in (
                    ("pm12", pm12_5["data"]["summary"]["ledger_pnl_status"], pm12_5["data"]["summary"]["currency"], pm12_5["data"]["summary"]["realized_pnl"], pm12_5["data"]["summary"]["unrealized_pnl"], pm12_5["data"]["summary"]["total_pnl"]),
                    ("provider", ti_5["ledger_pnl_status"], ti_5["currency"], ti_5["realized_pnl"], ti_5["unrealized_pnl"], ti_5["pnl"]),
                ):
                    assert (st, curr, rp, up, tp) == ("available", "USD", -30.495, 600.0, 569.505), f"{label}_0500/{rname}"
                bt5 = rb_5["binding_telemetry"]
                assert (bt5["ledger_pnl_status"], bt5["ledger_pnl_unavailable_reason"], bt5["currency"], bt5["realized_pnl"]) == ("unavailable", "currency_mismatch", None, None), f"{label}_0500/readback"

    # 5a. Valid earlier drawdown_snapshot (02:01Z TWD) + later IN-CUTOFF mark-only update (02:25Z TWD).
    earlier_dd = dict(
        ev_id="pnl-r16-valid-0201",
        at="2026-12-12T02:01:00Z",
        pnl_as_of="2026-12-12T02:01:00Z",
        price=2150.0,
        pnl=69.505,
        currency="TWD",
        mark_as_of="2026-12-12T02:01:00Z",
        mark_observed_at="2026-12-12T02:01:00Z",
        event_type="drawdown_snapshot",
    )
    store_5a = _new_store(with_pre_cutoff_fill_currency=False)
    _project_open_pnl(store_5a, **earlier_dd)
    _project_open_pnl(
        store_5a,
        **_make_mark_only("TWD", at="2026-12-12T02:25:00Z", price=2180.0, ev_id="pnl-r16-incutoff-mark"),
    )
    raw_5a = _get_raw(store_5a)
    facts_5a = read_agora_ledger_pnl_facts(raw_5a, snapshot_at="2026-12-12T03:00:00Z")
    assert facts_5a["_raw_pnl_after_cutoff"] is False
    assert facts_5a["currency"] == "TWD"
    assert facts_5a["realized_pnl"] == -30.495
    _m5a, pm12_5a, ti_5a, rb_5a = _r2_run_all_readers(binding, raw_5a, snap="2026-12-12T03:00:00Z")
    _assert_account_unavailable("5a_incutoff_mark_0300", pm12_5a, ti_5a, rb_5a, expected_reason="ledger_valuation_fill_count_unavailable", expected_currency="TWD", expected_realized=-30.495)

    # 5b. Valid earlier drawdown_snapshot (02:01Z TWD) + unrelated non-open XYZ post-cutoff mark (04:15Z USD).
    store_5b = _new_store(with_pre_cutoff_fill_currency=False)
    _project_open_pnl(store_5b, **earlier_dd)
    _project_open_pnl(store_5b, **_make_mark_only("USD", symbol="XYZ", price=100.0))
    raw_5b = _get_raw(store_5b)
    facts_5b = read_agora_ledger_pnl_facts(raw_5b, snapshot_at="2026-12-12T03:00:00Z")
    assert facts_5b["_raw_pnl_after_cutoff"] is False
    assert facts_5b["currency"] == "TWD"
    assert facts_5b["realized_pnl"] == -30.495
    _m5b, pm12_5b, ti_5b, rb_5b = _r2_run_all_readers(binding, raw_5b, snap="2026-12-12T03:00:00Z")
    _assert_account_unavailable("5b_unrelated_xyz_0300", pm12_5b, ti_5b, rb_5b, expected_reason="ledger_valuation_fill_count_unavailable", expected_currency="TWD", expected_realized=-30.495)
    assert pm12_5b["data"]["summary"]["instrument_breakdown"][0]["ledger_pnl_status"] == "available"
    assert ti_5b["positions"][0]["mark_price"] == 2150.0
    assert rb_5b["positions"][0]["mark_price"] == 2150.0

    # 5c. Valid earlier drawdown_snapshot (02:01Z TWD) + foreign-scope ABC post-cutoff mark (runtime_id=rt-other).
    store_5c = _new_store(with_pre_cutoff_fill_currency=False)
    _project_open_pnl(store_5c, **earlier_dd)
    raw_5c = copy.deepcopy(_get_raw(store_5c))
    raw_5c["mark_refs"] = [
        {
            "symbol": "ABC",
            "price": 9999.0,
            "as_of": "2026-12-12T04:15:00Z",
            "observed_at": "2026-12-12T04:15:00Z",
            "source_ref": "bars:r16-foreign-abc",
            "runtime_id": "rt-other",
            "binding_id": binding_id,
            "quote_currency": "USD",
        }
    ]
    facts_5c = read_agora_ledger_pnl_facts(raw_5c, snapshot_at="2026-12-12T03:00:00Z")
    assert facts_5c["_raw_pnl_after_cutoff"] is False
    assert facts_5c["currency"] == "TWD"
    assert facts_5c["realized_pnl"] == -30.495
    _m5c, pm12_5c, ti_5c, rb_5c = _r2_run_all_readers(binding, raw_5c, snap="2026-12-12T03:00:00Z")
    _assert_account_unavailable("5c_foreign_mark_0300", pm12_5c, ti_5c, rb_5c, expected_reason="ledger_valuation_fill_count_unavailable", expected_currency="TWD", expected_realized=-30.495)
    assert pm12_5c["data"]["summary"]["instrument_breakdown"][0]["ledger_pnl_status"] == "available"
    assert ti_5c["positions"][0]["mark_price"] == 2150.0
    assert rb_5c["positions"][0]["mark_price"] == 2150.0

    # 5d. Valid earlier drawdown_snapshot WITH retained pnl_observed_at=02:01Z + same-symbol post-cutoff M.
    store_5d = _new_store(with_pre_cutoff_fill_currency=False)
    _project_open_pnl(store_5d, **earlier_dd)
    _project_open_pnl(store_5d, **_make_mark_only("USD"))
    raw_5d = copy.deepcopy(_get_raw(store_5d))
    raw_5d["pnl_observed_at"] = "2026-12-12T02:01:00Z"
    facts_5d = read_agora_ledger_pnl_facts(raw_5d, snapshot_at="2026-12-12T03:00:00Z")
    assert facts_5d["_raw_pnl_after_cutoff"] is False
    assert facts_5d["currency"] == "TWD"
    assert facts_5d["realized_pnl"] == -30.495
    _m5d, pm12_5d, ti_5d, rb_5d = _r2_run_all_readers(binding, raw_5d, snap="2026-12-12T03:00:00Z")
    _assert_account_unavailable("5d_retained_pnl_observed_at_0300", pm12_5d, ti_5d, rb_5d, expected_reason="ledger_valuation_fill_count_unavailable", expected_currency="TWD", expected_realized=-30.495)

    # 5e. Compact payload (_marks_by_symbol removed, post-cutoff mark 04:15Z only on positions[0]).
    store_5e_only = _new_store(with_pre_cutoff_fill_currency=False)
    _project_open_pnl(store_5e_only, **_make_late_dd("TWD"))
    _project_open_pnl(store_5e_only, **_make_mark_only("TWD"))
    raw_5e_only = copy.deepcopy(_get_raw(store_5e_only))
    raw_5e_only.pop("_marks_by_symbol", None)
    assert raw_5e_only["positions"][0]["mark_as_of"] == "2026-12-12T04:15:00Z"
    _m5eo, pm12_5eo, ti_5eo, rb_5eo = _r2_run_all_readers(binding, raw_5e_only, snap="2026-12-12T03:00:00Z")
    _assert_account_unavailable("5e_compact_late_only_0300", pm12_5eo, ti_5eo, rb_5eo, expected_reason="no_currency_fact", expected_currency=None, expected_realized=None)
    _assert_pos_masked("5e_compact_late_only_0300", pm12_5eo, ti_5eo, rb_5eo, expected_reason="no_currency_fact", expected_realized=None, expected_currency=None)

    store_5e_early = _new_store(with_pre_cutoff_fill_currency=False)
    for ev in (early_twd, usd_l, usd_m):
        _project_open_pnl(store_5e_early, **ev)
    raw_5e_early = copy.deepcopy(_get_raw(store_5e_early))
    raw_5e_early.pop("_marks_by_symbol", None)
    _m5ee, pm12_5ee, ti_5ee, rb_5ee = _r2_run_all_readers(binding, raw_5e_early, snap="2026-12-12T03:00:00Z")
    _assert_account_available("5e_compact_early_usd_LM_0300", pm12_5ee, ti_5ee, rb_5ee, unrealized=100.0, total=69.505, currency="TWD")
    _assert_pos_masked("5e_compact_early_usd_LM_0300", pm12_5ee, ti_5ee, rb_5ee)

    # 5f. Backdated M (mark_as_of=02:25Z > pnl_as_of=02:20Z, observed_at=04:15Z > 03:00Z).
    store_5f = _new_store(with_pre_cutoff_fill_currency=False)
    _project_open_pnl(store_5f, **early_twd)
    _project_open_pnl(store_5f, **usd_l)
    _project_open_pnl(
        store_5f,
        **_make_mark_only("USD", at="2026-12-12T04:15:00Z", mark_as_of="2026-12-12T02:25:00Z", mark_observed_at="2026-12-12T04:15:00Z", ev_id="pnl-r16-backdated-m"),
    )
    raw_5f = _get_raw(store_5f)
    _m5f3, pm12_5f3, ti_5f3, rb_5f3 = _r2_run_all_readers(binding, raw_5f, snap="2026-12-12T03:00:00Z")
    _assert_account_available("5f_backdated_M_0300", pm12_5f3, ti_5f3, rb_5f3, unrealized=100.0, total=69.505, currency="TWD")
    _assert_pos_masked("5f_backdated_M_0300", pm12_5f3, ti_5f3, rb_5f3)
