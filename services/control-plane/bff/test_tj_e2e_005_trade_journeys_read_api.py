"""Contract tests for TJ-E2E-005: canonical Trade Journey BFF read API.

Covers list/detail/timeline/graph/resolve/evidence/replay/metrics under
`/bff/management/trade-journeys`: OpenAPI/DTO envelope shape, authorization
and row-level (tenant) scope, identifier-existence protection, route
resolution (no shadowing between `resolve`/`metrics` and `{journey_id}`),
degraded/unavailable semantics, and a pagination performance smoke test.

Pattern mirrors `tests/test_bff_lineage_contract.py`: inject a seeded
materializer via `trade_journeys.EVENT_STORE` replacement, restore after.
"""
from __future__ import annotations

import json
import os
import sys
import time
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from services.control_plane.bff import trade_journeys as tj
from services.control_plane.bff.models import OperatorIdentity
from services.control_plane.bff.trade_journey_projection_store import (
    InvalidPageToken,
    PageTokenCodec,
    ProjectionPage,
    TradeJourneyProjectionStore,
    UnavailableProjectionReader,
)
from services.trade_journey.materializer import JourneyMaterializer


OPERATOR_HEADERS = {"Authorization": "Bearer op-tj-005:operator,reviewer"}


def _event(event_id, journey_id, stage, status, minute, *, tenant="tenant-a", environment="paper", **extra):
    return {
        "event_id": event_id,
        "journey_id": journey_id,
        "tenant_id": tenant,
        "environment": environment,
        "occurred_at": f"2026-07-12T00:{minute:02d}:00Z",
        "source": "test",
        "stage": stage,
        "stage_status": status,
        "persona_id": "persona-1",
        "strategy_id": "strategy-1",
        "symbol": "AAPL",
        "side": "buy",
        "quantity": 10,
        "broker_order_id": "bo-1",
        "client_order_id": "co-1",
        **extra,
    }


def _materializer_with(events) -> JourneyMaterializer:
    materializer = JourneyMaterializer()
    materializer.rebuild(events)
    return materializer


class InMemoryPostgresProjectionReader:
    """In-memory Postgres projection reader test fixture.

    Faithfully models the TradeJourneyProjectionStore interface and page token
    encoding contracts for test suites.
    """

    def __init__(self, events, *, controller=None):
        self.materializer = _materializer_with(events)
        self._events = events
        self.codec = PageTokenCodec("reader-token-secret-is-long-enough")
        self._controller = controller

    def get_journey(self, tenant_id: str, environment: str, journey_id: str):
        return self.materializer.get(journey_id, tenant_id=tenant_id, environment=environment)

    def page_journeys(
        self,
        tenant_id: str,
        environment: str,
        filters: dict | None = None,
        sort: str = "updated_at_desc",
        page_size: int = 50,
        page_token: str | None = None,
    ):
        from datetime import datetime, timezone

        filters = dict(filters or {})
        now = datetime.now(timezone.utc)
        scoped = [
            (p, tj._list_row(p, now=now))
            for p in self.materializer.projections
            if p.tenant_id == tenant_id and p.environment == environment
        ]
        q = filters.get("q")
        persona_id = filters.get("persona_id")
        strategy_id = filters.get("strategy_id")
        decision_id = filters.get("decision_id")
        order_id = filters.get("order_id")
        broker_order_id = filters.get("broker_order_id")
        stage = filters.get("stage")
        status = filters.get("status")
        stalled = filters.get("stalled")
        waiting_human = filters.get("waiting_human")
        reconciliation_state = filters.get("reconciliation_state")
        attention = filters.get("attention")
        exclude_persona_ids = set(filters.get("exclude_persona_ids") or [])
        date_from = filters.get("date_from")
        date_to = filters.get("date_to")

        q_journey_only = bool(filters.get("q_journey_only"))

        def _match_attention(proj, row):
            if not attention:
                return True
            row_status = proj.snapshot.get("status")
            stages = proj.snapshot.get("stages") or {}
            broker_failed = (stages.get("broker_acknowledgement") or {}).get("status") in {"failed", "rejected"}
            recon_ev = tj._event_for_stage(proj.timeline, "reconciliation")
            raw_recon_code = str((recon_ev or {}).get("reason_code") or "").strip()
            recon_analysis = tj._reconciliation_analysis(recon_ev) if recon_ev is not None else {}
            deferred = (
                raw_recon_code in {
                    "runtime_unhealthy_at_reconciliation",
                    "broker_unavailable_at_reconciliation",
                    "reconciliation_deferred_runtime_unhealthy",
                    "reconciliation_deferred_broker_unavailable",
                    "reconciliation_identity_unverified",
                    "reconciliation_evidence_incomplete",
                }
                or recon_analysis.get("kind") == "reconciliation_deferred"
            )
            if attention == "recon_mismatch":
                return row_status == "completed_with_variance" and not deferred
            if attention == "partial_fill":
                return row_status == "partially_filled"
            if attention == "broker_reject":
                return row_status == "failed" and broker_failed
            if attention == "risk_reject":
                return row_status == "failed" and not broker_failed
            if attention == "attention":
                return row_status in {"failed", "partially_filled"} or (
                    row_status == "completed_with_variance" and not deferred
                )
            return False

        def _match_q(proj, query):
            if query is None:
                return True
            if query in proj.journey_id:
                return True
            if q_journey_only:
                return False
            identifiers = proj.snapshot.get("identifiers")
            if isinstance(identifiers, dict):
                for vals in identifiers.values():
                    if isinstance(vals, list) and any(query in str(v) for v in vals):
                        return True
                    elif query in str(vals):
                        return True
            for ev in proj.timeline:
                for v in ev.values():
                    if isinstance(v, str) and query in v:
                        return True
            return False

        filtered = [
            (p, row)
            for p, row in scoped
            if (status is None or row.get("status") == status)
            and (stage is None or row.get("current_stage") == stage)
            and (stalled is None or row.get("stalled") == stalled)
            and (waiting_human is None or row.get("waiting_human") == waiting_human)
            and (reconciliation_state is None or row.get("reconciliation_state") == reconciliation_state)
            and (date_from is None or (row.get("created_at") is not None and row.get("created_at") >= date_from))
            and (date_to is None or (row.get("created_at") is not None and row.get("created_at") <= date_to))
            and (persona_id is None or row.get("persona_id") == persona_id)
            and (strategy_id is None or row.get("strategy_id") == strategy_id)
            and (decision_id is None or row.get("decision_id") == decision_id)
            and (order_id is None or row.get("order_id") == order_id)
            and (broker_order_id is None or row.get("broker_order_id") == broker_order_id)
            and (not exclude_persona_ids or row.get("persona_id") not in exclude_persona_ids)
            and _match_attention(p, row)
            and _match_q(p, q)
        ]

        sort_key = "created_at" if "created_at" in sort else "updated_at"
        reverse = sort.endswith("_desc")
        filtered.sort(key=lambda pair: (pair[1].get(sort_key) or "", pair[0].journey_id), reverse=reverse)

        total = len(filtered)
        start = 0
        if page_token:
            payload = self.codec.decode(
                page_token,
                expected={
                    "v": 1,
                    "kind": "journeys",
                    "tenant_id": tenant_id,
                    "environment": environment,
                    "sort": sort,
                    "filters": filters,
                },
            )
            after = payload.get("after")
            if after and len(after) == 2:
                target_val, target_jid = after
                for idx, (p, row) in enumerate(filtered):
                    curr_val = row.get(sort_key) or ""
                    if curr_val == target_val and p.journey_id == target_jid:
                        start = idx + 1
                        break
        page = [p for p, _ in filtered[start : start + page_size]]
        next_page_token = None
        if start + page_size < total:
            last_p, last_row = filtered[start + page_size - 1]
            last_val = last_row.get(sort_key) or ""
            next_page_token = self.codec.encode(
                {
                    "v": 1,
                    "kind": "journeys",
                    "tenant_id": tenant_id,
                    "environment": environment,
                    "sort": sort,
                    "filters": filters,
                    "after": [last_val, last_p.journey_id],
                }
            )
        return ProjectionPage(items=page, next_page_token=next_page_token, total=total)

    def page_timeline(
        self,
        tenant_id: str,
        environment: str,
        journey_id: str,
        page_size: int = 50,
        page_token: str | None = None,
    ):
        projection = self.get_journey(tenant_id, environment, journey_id)
        if projection is None:
            return None
        events = list(projection.timeline)
        total = len(events)
        start = 0
        if page_token:
            payload = self.codec.decode(
                page_token,
                expected={
                    "v": 1,
                    "kind": "timeline",
                    "tenant_id": tenant_id,
                    "environment": environment,
                    "journey_id": journey_id,
                },
            )
            after = payload.get("after")
            if after and len(after) == 5:
                for idx, ev in enumerate(events):
                    if [
                        ev.get("stage_ordinal"),
                        ev.get("event_sequence"),
                        ev.get("occurred_at"),
                        ev.get("source_ingested_seq"),
                        ev.get("source_event_id"),
                    ] == after:
                        start = idx + 1
                        break
        page = events[start : start + page_size]
        next_page_token = None
        if start + page_size < total:
            last = page[-1]
            next_page_token = self.codec.encode(
                {
                    "v": 1,
                    "kind": "timeline",
                    "tenant_id": tenant_id,
                    "environment": environment,
                    "journey_id": journey_id,
                    "after": [
                        last.get("stage_ordinal"),
                        last.get("event_sequence"),
                        last.get("occurred_at"),
                        last.get("source_ingested_seq"),
                        last.get("source_event_id"),
                    ],
                }
            )
        from trade_journey_projection_store import TimelinePage
        return TimelinePage(items=page, next_page_token=next_page_token, total=total)

    def resolve(
        self,
        tenant_id: str,
        environment: str,
        identifier_type: str,
        identifier_value: str,
    ):
        return self.materializer.resolve(
            identifier_type,
            identifier_value,
            tenant_id=tenant_id,
            environment=environment,
        )

    def metrics(self, tenant_id: str, environment: str):
        from datetime import datetime, timezone

        projections = [
            p for p in self.materializer.projections
            if p.tenant_id == tenant_id and p.environment == environment
        ]
        return tj._metrics(projections, now=datetime.now(timezone.utc))

    def controller_freshness(
        self,
        tenant_id: str,
        environment: str,
        controller_id: str = "canonical-lifecycle-projector",
    ):
        if self._controller is not None:
            return self._controller
        return {
            "controller_id": controller_id,
            "checkpoint": len(self._events),
            "source_high_watermark": len(self._events),
            "backlog": 0,
            "generation": 1,
            "mode": "live",
            "status": "ready",
            "accepted_live": True,
            "last_poll_at": "2026-07-12T00:00:00Z",
            "last_success_at": "2026-07-12T00:00:00Z",
            "quarantine_count": 0,
        }


class _StubIdentity:
    """Minimal OperatorIdentity-shaped stub for direct-store scope tests."""

    def __init__(self, roles, claims=None):
        self.roles = roles
        self.claims = claims or {}


def _client_with(events, *, raw_events=None, controller=None):
    reader = InMemoryPostgresProjectionReader(events, controller=controller)
    client, _ = _direct_client(events, projection_reader=reader)
    return client, reader


def _direct_client(events, *, projection_reader=None):
    """Isolated app wired straight to `create_trade_journeys_router` with a
    test-double identity extractor.
    """
    if projection_reader is None:
        projection_reader = InMemoryPostgresProjectionReader(events)

    def extract_identity(authorization, mfa_token=None, session_cookie=None):
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Missing bearer token")
        token = authorization[len("Bearer "):]
        parts = token.split(":")
        operator_id = parts[0]
        roles = parts[1].split(",") if len(parts) > 1 and parts[1] else []
        tenant_ids = parts[2].split(",") if len(parts) > 2 and parts[2] else None
        claims = {"tenant_ids": tenant_ids} if tenant_ids else {}
        return OperatorIdentity(operator_id=operator_id, roles=roles, claims=claims)

    def require_read_role(identity):
        if not {"viewer", "operator", "approver", "admin", "reviewer"}.intersection(identity.roles):
            raise HTTPException(status_code=403, detail="Read access requires viewer-level role")

    app = FastAPI()
    app.include_router(tj.create_trade_journeys_router(
        extract_identity=extract_identity,
        require_read_role=require_read_role,
        get_projection_reader=lambda: projection_reader,
    ))
    return TestClient(app, raise_server_exceptions=False), projection_reader


_BASE_EVENTS = [
    _event("e1", "tj_1", "signal_generation", "succeeded", 1, decision_id="dec-1"),
    _event("e2", "tj_1", "trade_decision", "succeeded", 2),
    _event("e3", "tj_1", "risk_evaluation", "succeeded", 3),
    _event("e4", "tj_1", "order_submission", "succeeded", 4),
    _event("e5", "tj_1", "broker_acknowledgement", "succeeded", 5),
    _event("e6", "tj_1", "fill_management", "succeeded", 6),
    _event("e7", "tj_1", "ledger_booking", "succeeded", 7),
    _event("e8", "tj_1", "reconciliation", "succeeded", 8),
]


def _run(fn):
    fn()


# --------------------------------------------------------------------------- #
# OpenAPI / DTO
# --------------------------------------------------------------------------- #

_REQUIRED_ENDPOINTS = {
    "/bff/management/trade-journeys": "TradeJourneyListEnvelope",
    "/bff/management/trade-journeys/{journey_id}": "TradeJourneyDetailEnvelope",
    "/bff/management/trade-journeys/{journey_id}/timeline": "TradeJourneyListEnvelope",
    "/bff/management/trade-journeys/{journey_id}/graph": "TradeJourneyDetailEnvelope",
    "/bff/management/trade-journeys/resolve": "TradeJourneyDetailEnvelope",
    "/bff/management/trade-journeys/{journey_id}/evidence": "TradeJourneyDetailEnvelope",
    "/bff/management/trade-journeys/{journey_id}/replay": "TradeJourneyDetailEnvelope",
    "/bff/management/trade-journeys/metrics": "TradeJourneyDetailEnvelope",
}


def _response_schema_ref(schema: dict, path: str) -> str:
    response_schema = schema["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    if "$ref" in response_schema:
        return response_schema["$ref"].rsplit("/", 1)[-1]
    if "allOf" in response_schema and response_schema["allOf"]:
        return response_schema["allOf"][0]["$ref"].rsplit("/", 1)[-1]
    raise AssertionError(f"{path} does not publish a component response schema: {response_schema}")


def test_tj_e2e_005_openapi_publishes_typed_envelopes_for_every_endpoint() -> None:
    client, _ = _client_with(_BASE_EVENTS)
    schema = client.get("/openapi.json").json()

    components = schema["components"]["schemas"]
    for component_name in ("TradeJourneyListEnvelope", "TradeJourneyDetailEnvelope", "TradeJourneyMeta", "TradeJourneyFreshness"):
        assert component_name in components

    for path, expected_component in _REQUIRED_ENDPOINTS.items():
        assert path in schema["paths"], f"missing route {path}"
        assert _response_schema_ref(schema, path) == expected_component


def test_tj_e2e_005_meta_schema_requires_read_state_enum() -> None:
    client, _ = _client_with(_BASE_EVENTS)
    schema = client.app.openapi()
    meta_schema = schema["components"]["schemas"]["TradeJourneyMeta"]
    assert set(meta_schema["properties"]["read_state"]["enum"]) == {"formal", "partial", "degraded", "unavailable"}
    freshness_schema = schema["components"]["schemas"]["TradeJourneyFreshness"]
    assert {
        "projection_schema_version",
        "generation",
        "projector_owned",
        "projection_mode",
        "truth_level",
        "accepted_live",
        "controller",
    } <= set(freshness_schema["properties"])


# --------------------------------------------------------------------------- #
# Route resolution (no shadowing between resolve/metrics and {journey_id})
# --------------------------------------------------------------------------- #

def test_tj_e2e_005_static_siblings_are_registered_before_journey_id_param_route() -> None:
    client, _ = _client_with(_BASE_EVENTS)

    def _collect_route_paths(routes) -> list[str]:
        paths = []
        for r in routes:
            if hasattr(r, "path"):
                paths.append(r.path)
            if hasattr(r, "routes"):
                paths.extend(_collect_route_paths(r.routes))
            if hasattr(r, "original_router") and hasattr(r.original_router, "routes"):
                paths.extend(_collect_route_paths(r.original_router.routes))
        return paths

    paths_in_order = [
        path for path in _collect_route_paths(client.app.routes)
        if path.startswith("/bff/management/trade-journeys")
    ]
    resolve_idx = paths_in_order.index("/bff/management/trade-journeys/resolve")
    metrics_idx = paths_in_order.index("/bff/management/trade-journeys/metrics")
    detail_idx = paths_in_order.index("/bff/management/trade-journeys/{journey_id}")
    assert resolve_idx < detail_idx
    assert metrics_idx < detail_idx


def test_tj_e2e_005_resolve_and_metrics_do_not_resolve_as_journey_id() -> None:
    def scenario():
        client, _ = _client_with(_BASE_EVENTS)
        resolve_resp = client.get(
            "/bff/management/trade-journeys/resolve?q=dec-1&tenant_id=tenant-a&environment=paper",
            headers=OPERATOR_HEADERS,
        )
        metrics_resp = client.get(
            "/bff/management/trade-journeys/metrics?tenant_id=tenant-a&environment=paper",
            headers=OPERATOR_HEADERS,
        )
        assert resolve_resp.status_code == 200, resolve_resp.text
        assert resolve_resp.json()["data"]["id"] == "trade-journey-resolve"
        assert metrics_resp.status_code == 200, metrics_resp.text
        assert metrics_resp.json()["data"]["id"] == "trade-journey-metrics"

    _run(scenario)


# --------------------------------------------------------------------------- #
# List / detail / timeline / graph / evidence — canonical envelope shape
# --------------------------------------------------------------------------- #

def test_tj_e2e_005_list_returns_server_composed_row_with_no_cross_domain_join_needed() -> None:
    def scenario():
        client, _ = _client_with(_BASE_EVENTS)
        resp = client.get(
            "/bff/management/trade-journeys?tenant_id=tenant-a&environment=paper",
            headers=OPERATOR_HEADERS,
        )
        assert resp.status_code == 200, resp.text
        payload = resp.json()
        assert payload["page_info"]["total"] == 1
        row = payload["data"]["items"][0]
        for field in (
            "journey_id", "environment", "status", "current_stage", "severity",
            "persona_id", "strategy_id", "symbol", "side", "quantity",
            "decision_id", "broker_order_id", "created_at", "updated_at",
            "stage_elapsed_seconds", "total_elapsed_seconds", "flags", "completeness",
            "read_state", "revision",
        ):
            assert field in row, f"missing list-row field {field}"
        assert row["status"] == "completed"
        assert row["read_state"] == "formal"
        assert payload["meta"]["read_state"] == "formal"
        assert payload["meta"]["freshness"]["materializer_revision"] == 1

    _run(scenario)


def test_tj_e2e_005_detail_includes_stages_diagnostics_and_identifiers() -> None:
    def scenario():
        client, _ = _client_with(_BASE_EVENTS)
        resp = client.get(
            "/bff/management/trade-journeys/tj_1?tenant_id=tenant-a&environment=paper",
            headers=OPERATOR_HEADERS,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["journey_id"] == "tj_1"
        assert set(data["stages"].keys()) >= {"signal_generation", "reconciliation"}
        assert data["identifiers"]["decision_id"] == ["dec-1"]
        # A "missing_stages" diagnostic for the pre-signal stages (1-6) is
        # expected and structural (they never carry this journey_id, see
        # contract.md section 5.1) — it must not count as an anomaly.
        diagnostic_codes = {item["code"] for item in data["diagnostics"]}
        assert diagnostic_codes <= {"missing_stages", "upstream_lineage_unlinked"}
        assert data["read_state"] == "formal"
        assert data["event_count"] == 8

    _run(scenario)


def test_tj_e2e_005_timeline_is_cursor_paginated_and_ordered() -> None:
    def scenario():
        client, _ = _client_with(_BASE_EVENTS)
        resp = client.get(
            "/bff/management/trade-journeys/tj_1/timeline?tenant_id=tenant-a&environment=paper&page_size=3",
            headers=OPERATOR_HEADERS,
        )
        assert resp.status_code == 200, resp.text
        payload = resp.json()
        assert payload["page_info"]["total"] == 8
        assert payload["page_info"]["returned"] == 3
        assert payload["page_info"]["has_more"] is True
        assert [item["event_id"] for item in payload["data"]["items"]] == ["e1", "e2", "e3"]

        next_token = payload["page_info"]["next_page_token"]
        resp2 = client.get(
            f"/bff/management/trade-journeys/tj_1/timeline?tenant_id=tenant-a&environment=paper&page_size=3&page_token={next_token}",
            headers=OPERATOR_HEADERS,
        )
        assert [item["event_id"] for item in resp2.json()["data"]["items"]] == ["e4", "e5", "e6"]

    _run(scenario)


def test_tj_e2e_005_graph_includes_replace_chain_edges() -> None:
    def scenario():
        events = [
            _event("e1", "tj_1", "order_submission", "succeeded", 1, order_id="order-1"),
            _event(
                "e2", "tj_1", "broker_acknowledgement", "succeeded", 2,
                order_id="order-2",
                graph_edges=[{"from": "order-1", "to": "order-2", "type": "replaced_by"}],
            ),
        ]
        client, _ = _client_with(events)
        resp = client.get(
            "/bff/management/trade-journeys/tj_1/graph?tenant_id=tenant-a&environment=paper",
            headers=OPERATOR_HEADERS,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert {"from": "order-1", "to": "order-2", "type": "replaced_by"} in data["edges"]
        node_ids = {node["id"] for node in data["nodes"]}
        assert {"tj_1", "order-1", "order-2"} <= node_ids

    _run(scenario)


def test_tj_e2e_005_evidence_groups_refs_by_stage() -> None:
    def scenario():
        events = [
            _event(
                "e1", "tj_1", "risk_evaluation", "succeeded", 1,
                evidence_refs=["ref-1"], policy_refs=["policy-1"],
            ),
        ]
        client, _ = _client_with(events)
        resp = client.get(
            "/bff/management/trade-journeys/tj_1/evidence?tenant_id=tenant-a&environment=paper",
            headers=OPERATOR_HEADERS,
        )
        assert resp.status_code == 200, resp.text
        by_stage = resp.json()["data"]["by_stage"]
        assert by_stage["risk_evaluation"]["evidence_refs"] == ["ref-1"]
        assert by_stage["risk_evaluation"]["policy_refs"] == ["policy-1"]

    _run(scenario)


# --------------------------------------------------------------------------- #
# Resolve — ambiguity-aware, never picks first silently
# --------------------------------------------------------------------------- #

def test_tj_e2e_005_resolve_reports_ambiguity_across_multiple_journeys() -> None:
    def scenario():
        events = [
            _event("e1", "tj_1", "order_submission", "succeeded", 1, order_id="shared-id"),
            _event("e2", "tj_2", "order_submission", "succeeded", 1, order_id="shared-id"),
        ]
        client, _ = _client_with(events)
        resp = client.get(
            "/bff/management/trade-journeys/resolve?q=shared-id&tenant_id=tenant-a&environment=paper",
            headers=OPERATOR_HEADERS,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["ambiguous"] is True
        assert sorted(data["journey_ids"]) == ["tj_1", "tj_2"]

    _run(scenario)


def test_tj_e2e_005_resolve_single_match_is_unambiguous() -> None:
    def scenario():
        client, _ = _client_with(_BASE_EVENTS)
        resp = client.get(
            "/bff/management/trade-journeys/resolve?q=dec-1&tenant_id=tenant-a&environment=paper",
            headers=OPERATOR_HEADERS,
        )
        data = resp.json()["data"]
        assert data["ambiguous"] is False
        assert data["journey_ids"] == ["tj_1"]

    _run(scenario)


def test_tj_e2e_005_resolve_covers_every_claimed_identifier_from_research_to_reconciliation() -> None:
    def scenario():
        identifiers_data = {
            "research_journey_id": "rj-unique-123",
            "strategy_lifecycle_id": "sl-unique-123",
            "persona_id": "persona-unique-123",
            "strategy_id": "strategy-unique-123",
            "signal_id": "sig-unique-123",
            "decision_id": "dec-unique-123",
            "risk_decision_id": "risk-unique-123",
            "client_order_id": "co-unique-123",
            "order_id": "ord-unique-123",
            "broker_order_id": "bo-unique-123",
            "fill_id": "fill-unique-123",
            "broker_trade_id": "bt-unique-123",
            "ledger_entry_id": "le-unique-123",
            "reconciliation_id": "recon-unique-123",
        }
        # Ingest one event containing all of them
        events = [_event("e_all", "tj_1", "reconciliation", "succeeded", 1, **identifiers_data)]
        client, _ = _client_with(events)

        # Test each identifier type resolves correctly to tj_1
        for id_type, id_val in identifiers_data.items():
            resp = client.get(
                f"/bff/management/trade-journeys/resolve?q={id_val}&tenant_id=tenant-a&environment=paper",
                headers=OPERATOR_HEADERS,
            )
            assert resp.status_code == 200, f"failed for {id_type}: {resp.text}"
            data = resp.json()["data"]
            assert data["ambiguous"] is False, f"ambiguity failed for {id_type}"
            assert data["journey_ids"] == ["tj_1"], f"resolve failed for {id_type}"

    _run(scenario)



# --------------------------------------------------------------------------- #
# Replay — read-only, honors as_of, avoids the TJ-E2E-004 precision bug class
# --------------------------------------------------------------------------- #

def test_tj_e2e_005_replay_returns_state_as_of_a_historical_timestamp() -> None:
    def scenario():
        client, _ = _client_with(_BASE_EVENTS, raw_events=_BASE_EVENTS)
        resp = client.get(
            "/bff/management/trade-journeys/tj_1/replay"
            "?tenant_id=tenant-a&environment=paper&as_of=2026-07-12T00:03:30Z",
            headers=OPERATOR_HEADERS,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["exists_at_as_of"] is True
        assert set(data["stages"].keys()) == {"signal_generation", "trade_decision", "risk_evaluation"}
        assert "order_submission" not in data["stages"]

    _run(scenario)


def test_tj_e2e_005_replay_before_journey_existed_reports_not_yet_existing() -> None:
    def scenario():
        client, _ = _client_with(_BASE_EVENTS, raw_events=_BASE_EVENTS)
        resp = client.get(
            "/bff/management/trade-journeys/tj_1/replay"
            "?tenant_id=tenant-a&environment=paper&as_of=2026-07-11T23:59:00Z",
            headers=OPERATOR_HEADERS,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["exists_at_as_of"] is False

    _run(scenario)


def test_tj_e2e_005_replay_rejects_malformed_as_of() -> None:
    def scenario():
        client, _ = _client_with(_BASE_EVENTS, raw_events=_BASE_EVENTS)
        resp = client.get(
            "/bff/management/trade-journeys/tj_1/replay?tenant_id=tenant-a&environment=paper&as_of=not-a-date",
            headers=OPERATOR_HEADERS,
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "VALIDATION_FAILED"

    _run(scenario)


# --------------------------------------------------------------------------- #
# Metrics
# --------------------------------------------------------------------------- #

def test_tj_e2e_005_metrics_reports_diagnostics_rate_and_stage_latency() -> None:
    def scenario():
        events = [
            _event(
                "e1", "tj_1", "risk_evaluation", "rejected", 1,
                order_id="orphan", client_order_id=None, broker_order_id=None,
                recorded_at="2026-07-12T00:01:00.500000Z",
            ),
            _event("e2", "tj_1", "reconciliation", "succeeded", 2, client_order_id=None, broker_order_id=None),
        ]
        client, _ = _client_with(events)
        resp = client.get(
            "/bff/management/trade-journeys/metrics?tenant_id=tenant-a&environment=paper",
            headers=OPERATOR_HEADERS,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["total_journeys"] == 1
        assert data["diagnostics_counts"].get("orphan_identifier") == 1
        assert data["diagnostics_rate"]["orphan_identifier"] == 1.0
        assert "risk_evaluation" in data["stage_latency_ms"]
        assert data["stage_latency_ms"]["risk_evaluation"]["sample_count"] == 1

    _run(scenario)


# --------------------------------------------------------------------------- #
# Authorization
# --------------------------------------------------------------------------- #

def test_tj_e2e_005_list_requires_read_auth() -> None:
    def scenario():
        client, _ = _client_with(_BASE_EVENTS)
        resp = client.get(
            "/bff/management/trade-journeys?tenant_id=tenant-a&environment=paper",
        )
        assert resp.status_code == 401

    _run(scenario)


def test_tj_e2e_005_cross_tenant_list_access_is_forbidden() -> None:
    client, _ = _direct_client(_BASE_EVENTS)
    resp = client.get(
        "/bff/management/trade-journeys?tenant_id=tenant-b&environment=paper",
        headers={"Authorization": "Bearer viewer-1:viewer:tenant-a"},
    )
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "FORBIDDEN"


def test_tj_e2e_005_same_tenant_scoped_viewer_can_list() -> None:
    client, _ = _direct_client(_BASE_EVENTS)
    resp = client.get(
        "/bff/management/trade-journeys?tenant_id=tenant-a&environment=paper",
        headers={"Authorization": "Bearer viewer-1:viewer:tenant-a"},
    )
    assert resp.status_code == 200, resp.text


# --------------------------------------------------------------------------- #
# Identifier-existence protection: unknown id and cross-tenant id both 404
# --------------------------------------------------------------------------- #

def test_tj_e2e_005_unknown_journey_id_returns_404() -> None:
    def scenario():
        client, _ = _client_with(_BASE_EVENTS)
        resp = client.get(
            "/bff/management/trade-journeys/does-not-exist?tenant_id=tenant-a&environment=paper",
            headers=OPERATOR_HEADERS,
        )
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == "RESOURCE_NOT_FOUND"

    _run(scenario)


def test_tj_e2e_005_out_of_scope_tenant_detail_returns_identical_404() -> None:
    """A journey that exists but is outside the caller's tenant scope must not
    be distinguishable from one that never existed (gap-spec section 12)."""
    client, _ = _direct_client(_BASE_EVENTS)
    headers = {"Authorization": "Bearer viewer-1:viewer:tenant-a"}
    real_resp = client.get(
        "/bff/management/trade-journeys/does-not-exist?tenant_id=tenant-a&environment=paper",
        headers=headers,
    )
    scoped_out_resp = client.get(
        "/bff/management/trade-journeys/tj_1?tenant_id=tenant-b&environment=paper",
        headers=headers,
    )
    assert real_resp.status_code == scoped_out_resp.status_code == 404
    assert real_resp.json() == scoped_out_resp.json()


# --------------------------------------------------------------------------- #
# Degraded / unavailable semantics
# --------------------------------------------------------------------------- #

def test_tj_e2e_005_unavailable_store_returns_200_with_explicit_unavailable_state() -> None:
    def scenario():
        client, _ = _direct_client([], projection_reader=UnavailableProjectionReader("reader unavailable"))
        resp = client.get(
            "/bff/management/trade-journeys?tenant_id=tenant-a&environment=paper",
            headers=OPERATOR_HEADERS,
        )
        assert resp.status_code == 200, resp.text
        payload = resp.json()
        assert payload["data"]["items"] == []
        assert payload["meta"]["read_state"] == "unavailable"
        assert payload["page_info"]["total"] == 0

    _run(scenario)


def test_tj_e2e_005_backfill_only_projector_store_exposes_controller_and_downgrades_formal() -> None:
    controller = {
        "controller_id": "canonical-lifecycle-projector",
        "controller_name": "canonical-lifecycle-projector",
        "deployment_sha": "abc123",
        "status": "repair_only",
        "mode": "backfill",
        "truth_level": "backfill_only",
        "accepted_live": False,
        "checkpoint": 0,
        "source_high_watermark": 8,
        "backlog": 8,
        "generation": 4,
    }

    def scenario():
        client, reader = _client_with(_BASE_EVENTS, controller=controller)
        response = client.get(
            "/bff/management/trade-journeys?tenant_id=tenant-a&environment=paper",
            headers=OPERATOR_HEADERS,
        )
        assert response.status_code == 200, response.text
        meta = response.json()["meta"]
        assert meta["read_state"] == "degraded"
        freshness = meta["freshness"]
        assert freshness["projector_owned"] is True
        assert freshness["projection_schema_version"] == "pantheon.trade-journey-projection.v1"
        assert freshness["generation"] == 4
        assert freshness["projection_mode"] == "backfill"
        assert freshness["truth_level"] == "not_accepted_live"
        assert freshness["accepted_live"] is False
        assert freshness["controller"] == controller

    _run(scenario)


def test_tj_e2e_005_live_projector_store_can_report_formal() -> None:
    controller = {
        "controller_id": "canonical-lifecycle-projector",
        "status": "ready",
        "mode": "live",
        "truth_level": "canonical_live",
        "accepted_live": True,
        "checkpoint": 8,
        "source_high_watermark": 8,
        "backlog": 0,
        "generation": 5,
    }

    def scenario():
        client, reader = _client_with(_BASE_EVENTS, controller=controller)
        response = client.get(
            "/bff/management/trade-journeys?tenant_id=tenant-a&environment=paper",
            headers=OPERATOR_HEADERS,
        )
        assert response.status_code == 200, response.text
        meta = response.json()["meta"]
        assert meta["read_state"] == "formal"
        assert meta["freshness"]["accepted_live"] is True
        assert meta["freshness"]["projection_mode"] == "live"

    _run(scenario)


def test_tj_e2e_005_degraded_projector_cannot_reuse_historic_live_acceptance() -> None:
    controller = {
        "controller_id": "canonical-lifecycle-projector",
        "status": "degraded",
        "mode": "live",
        "truth_level": "canonical_live",
        # A previous accepted live checkpoint is diagnostic history,
        # not proof that this degraded generation is formally live.
        "accepted_live": True,
        "checkpoint": 8,
        "source_high_watermark": 8,
        "backlog": 0,
        "generation": 6,
    }

    def scenario():
        client, reader = _client_with(_BASE_EVENTS, controller=controller)
        response = client.get(
            "/bff/management/trade-journeys?tenant_id=tenant-a&environment=paper",
            headers=OPERATOR_HEADERS,
        )
        assert response.status_code == 200, response.text
        meta = response.json()["meta"]
        assert meta["read_state"] == "degraded"
        assert meta["freshness"]["accepted_live"] is True
        assert meta["freshness"]["controller"]["status"] == "degraded"

    _run(scenario)


def test_tj_e2e_005_conflicting_diagnostics_report_degraded_read_state() -> None:
    def scenario():
        events = [
            _event("e1", "tj_1", "risk_evaluation", "rejected", 1),
            _event("e2", "tj_1", "reconciliation", "succeeded", 2),
        ]
        client, _ = _client_with(events)
        resp = client.get(
            "/bff/management/trade-journeys/tj_1?tenant_id=tenant-a&environment=paper",
            headers=OPERATOR_HEADERS,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["read_state"] == "degraded"
        assert data["status"] == "incomplete"

    _run(scenario)


def test_tj_e2e_005_journey_still_in_flight_with_no_gap_is_formal() -> None:
    """A journey that has only reached its first observable stage, with no
    skipped stage before it, is not "incomplete data" — it is simply early in
    its lifecycle. `read_state` reflects data quality, not lifecycle stage."""

    def scenario():
        events = [_event("e1", "tj_1", "signal_generation", "succeeded", 1)]
        client, _ = _client_with(events)
        resp = client.get(
            "/bff/management/trade-journeys/tj_1?tenant_id=tenant-a&environment=paper",
            headers=OPERATOR_HEADERS,
        )
        data = resp.json()["data"]
        assert data["read_state"] == "formal"

    _run(scenario)


def test_tj_e2e_005_skipped_observable_stage_is_partial_not_degraded() -> None:
    """A genuine gap between reached stages (here: jumping straight to
    risk_evaluation with no trade_decision event) is a real completeness
    gap, distinct from an anomaly (conflicting/orphan/duplicate)."""

    def scenario():
        events = [_event("e1", "tj_1", "risk_evaluation", "succeeded", 1)]
        client, _ = _client_with(events)
        resp = client.get(
            "/bff/management/trade-journeys/tj_1?tenant_id=tenant-a&environment=paper",
            headers=OPERATOR_HEADERS,
        )
        data = resp.json()["data"]
        assert "trade_decision" in data["completeness"]["missing_stages"]
        assert data["read_state"] == "partial"

    _run(scenario)


# --------------------------------------------------------------------------- #
# DTO-level: row-level scope enforcement without a live BFF request
# --------------------------------------------------------------------------- #

def test_tj_e2e_005_tenant_allowed_helper_scopes_by_claim() -> None:
    scoped_viewer = _StubIdentity(["viewer"], {"tenant_ids": ["tenant-a"]})
    dev_login_viewer = _StubIdentity(
        ["viewer"],
        {"tenant_id": "tenant-a", "allowed_tenants": ["tenant-a"]},
    )
    primary_tenant_viewer = _StubIdentity(["viewer"], {"tenant_id": "tenant-a"})
    admin = _StubIdentity(["admin"], {})
    unscoped_viewer = _StubIdentity(["viewer"], {})

    assert tj._tenant_allowed(scoped_viewer, "tenant-a") is True
    assert tj._tenant_allowed(scoped_viewer, "tenant-b") is False
    assert tj._tenant_allowed(dev_login_viewer, "tenant-a") is True
    assert tj._tenant_allowed(dev_login_viewer, "tenant-b") is False
    assert tj._tenant_allowed(primary_tenant_viewer, "tenant-a") is True
    assert tj._tenant_allowed(primary_tenant_viewer, "tenant-b") is False
    assert tj._tenant_allowed(admin, "tenant-z") is True
    assert tj._tenant_allowed(unscoped_viewer, "tenant-anything") is True


def test_tj_e2e_005_live_sensitive_values_and_identifier_probes_are_masked_for_viewers() -> None:
    def scenario():
        events = [
            _event(
                "e1",
                "tj_1",
                "signal_generation",
                "succeeded",
                1,
                price=101.5,
                account_id="acct-secret",
                capital_account_id="capital-secret",
                order_id="ord-secret",
                client_order_id="client-secret",
                broker_order_id="broker-secret",
                graph_edges=[{"from": "tj_1", "to": "ord-secret", "type": "submitted"}],
                environment="live",
                tenant="tenant-a",
            )
        ]
        client, _ = _client_with(events)
        viewer_headers = {"Authorization": "Bearer op-tj-005-live-viewer:viewer"}

        list_resp = client.get(
            "/bff/management/trade-journeys?tenant_id=tenant-a&environment=live",
            headers=viewer_headers,
        )
        assert list_resp.status_code == 200, list_resp.text
        list_row = list_resp.json()["data"]["items"][0]
        for field in ("order_id", "client_order_id", "broker_order_id", "quantity", "price"):
            assert list_row[field] == "***"
        assert list_row["live_capital_masked"] is True

        resp = client.get(
            "/bff/management/trade-journeys/tj_1?tenant_id=tenant-a&environment=live",
            headers=viewer_headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["quantity"] == "***"
        assert data["price"] == "***"
        assert data["order_id"] == "***"
        assert data["client_order_id"] == "***"
        assert data["broker_order_id"] == "***"
        assert data["identifiers"]["order_id"] == ["***"]
        stage_event = data["stage_events"]["signal_generation"]
        assert stage_event["account_id"] == "***"
        assert stage_event["capital_account_id"] == "***"
        assert data["live_capital_masked"] is True

        for query in (
            "q=ord-secret",
            "order_id=ord-secret",
            "broker_order_id=broker-secret",
        ):
            search_resp = client.get(
                f"/bff/management/trade-journeys?tenant_id=tenant-a&environment=live&{query}",
                headers=viewer_headers,
            )
            assert search_resp.status_code == 200, search_resp.text
            assert search_resp.json()["data"]["items"] == []

        viewer_resolve = client.get(
            "/bff/management/trade-journeys/resolve"
            "?q=ord-secret&identifier_type=order_id&tenant_id=tenant-a&environment=live",
            headers=viewer_headers,
        )
        assert viewer_resolve.status_code == 200, viewer_resolve.text
        assert viewer_resolve.json()["data"]["candidates"] == []
        assert viewer_resolve.json()["data"]["journey_ids"] == []

        graph_resp = client.get(
            "/bff/management/trade-journeys/tj_1/graph?tenant_id=tenant-a&environment=live",
            headers=viewer_headers,
        )
        assert graph_resp.status_code == 200, graph_resp.text
        assert "ord-secret" not in json.dumps(graph_resp.json()["data"])

        operator_resp = client.get(
            "/bff/management/trade-journeys/tj_1?tenant_id=tenant-a&environment=live",
            headers=OPERATOR_HEADERS,
        )
        operator_data = operator_resp.json()["data"]
        assert operator_data["quantity"] == 10
        assert operator_data["price"] == 101.5
        assert operator_data["order_id"] == "ord-secret"
        assert operator_data["stage_events"]["signal_generation"]["account_id"] == "acct-secret"

        operator_resolve = client.get(
            "/bff/management/trade-journeys/resolve"
            "?q=ord-secret&identifier_type=order_id&tenant_id=tenant-a&environment=live",
            headers=OPERATOR_HEADERS,
        )
        assert operator_resolve.status_code == 200, operator_resolve.text
        assert operator_resolve.json()["data"]["journey_ids"] == ["tj_1"]

    _run(scenario)


# --------------------------------------------------------------------------- #
# Performance smoke test: list pagination over a larger read model stays fast
# --------------------------------------------------------------------------- #

def test_tj_e2e_005_list_pagination_handles_many_journeys_within_budget() -> None:
    def scenario():
        events = []
        for i in range(500):
            journey_id = f"tj_{i}"
            events.append(_event(f"e{i}-1", journey_id, "signal_generation", "succeeded", 0))
            events.append(_event(f"e{i}-2", journey_id, "trade_decision", "succeeded", 1))
        client, reader = _client_with(events)

        page_calls: list[dict] = []
        get_calls: list[str] = []
        orig_page = reader.page_journeys
        orig_get = reader.get_journey

        def spy_page(*args, **kwargs):
            page_calls.append(dict(kwargs))
            return orig_page(*args, **kwargs)

        def spy_get(*args, **kwargs):
            get_calls.append(str(args or kwargs))
            return orig_get(*args, **kwargs)

        reader.page_journeys = spy_page  # type: ignore[method-assign]
        reader.get_journey = spy_get  # type: ignore[method-assign]

        resp = client.get(
            "/bff/management/trade-journeys?tenant_id=tenant-a&environment=paper&page_size=50&sort=updated_at_desc",
            headers=OPERATOR_HEADERS,
        )

        assert resp.status_code == 200, resp.text
        payload = resp.json()
        assert payload["page_info"]["total"] == 500
        assert payload["page_info"]["returned"] == 50
        assert payload["page_info"]["next_page_token"] is not None
        assert len(payload["data"]["items"]) == 50
        # Bounded single paged store read with zero per-journey N+1 lookups.
        assert len(page_calls) == 1
        assert page_calls[0]["page_size"] == 50
        assert get_calls == []

    _run(scenario)


def test_tj_e2e_005_publish_events_route_is_retired_and_cannot_write_json() -> None:
    client, _ = _client_with(_BASE_EVENTS)
    new_event = {
        "event_id": "test-evt-123",
        "journey_id": "tj-123",
        "tenant_id": "tenant-a",
        "environment": "paper",
        "occurred_at": "2026-07-12T00:00:00Z",
        "stage": "signal_generation",
        "stage_status": "succeeded",
    }
    resp = client.post("/bff/management/trade-journeys/events", json=[new_event], headers=OPERATOR_HEADERS)
    assert resp.status_code in {404, 405}, f"Expected route to be retired (404/405), got {resp.status_code}"


# --------------------------------------------------------------------------- #
# LIFECYCLE-PROJ-BFF-001: Postgres reader routing and cursor integrity
# --------------------------------------------------------------------------- #


def test_lifecycle_proj_bff_reader_tokens_reject_scope_and_filter_reuse() -> None:
    codec = PageTokenCodec("reader-token-secret-is-long-enough")
    token = codec.encode(
        {
            "v": 1,
            "kind": "journeys",
            "tenant_id": "tenant-a",
            "environment": "paper",
            "sort": "updated_at_desc",
            "filters": {"status": "open"},
            "after": ["2026-08-01T00:00:00Z", "tj-1"],
        }
    )
    accepted = codec.decode(
        token,
        expected={
            "v": 1,
            "kind": "journeys",
            "tenant_id": "tenant-a",
            "environment": "paper",
            "sort": "updated_at_desc",
            "filters": {"status": "open"},
        },
    )
    assert accepted["after"] == ["2026-08-01T00:00:00Z", "tj-1"]

    for incompatible in (
        {"tenant_id": "tenant-b"},
        {"environment": "live"},
        {"sort": "created_at_desc"},
        {"filters": {"status": "completed"}},
    ):
        expected = {
            "v": 1,
            "kind": "journeys",
            "tenant_id": "tenant-a",
            "environment": "paper",
            "sort": "updated_at_desc",
            "filters": {"status": "open"},
            **incompatible,
        }
        try:
            codec.decode(token, expected=expected)
        except InvalidPageToken:
            pass
        else:  # pragma: no cover - documents the security assertion
            raise AssertionError("scope-incompatible page token was accepted")


def test_lifecycle_proj_bff_list_uses_selected_postgres_reader() -> None:
    projection = _materializer_with(_BASE_EVENTS).projections[0]

    class Reader:
        def __init__(self):
            self.calls = []

        def page_journeys(self, **kwargs):
            self.calls.append(kwargs)
            return ProjectionPage(items=[projection], next_page_token="signed-next", total=1)

        def controller_freshness(self, **kwargs):
            return {
                "generation": 7,
                "checkpoint": 11,
                "status": "ready",
                "mode": "live",
                "accepted_live": True,
            }

    reader = Reader()
    client, _ = _direct_client(_BASE_EVENTS, projection_reader=reader)
    client = TestClient(client.app)
    response = client.get(
        "/bff/management/trade-journeys?tenant_id=tenant-a&environment=paper&status=open",
        headers={"Authorization": "Bearer scoped:viewer:tenant-a"},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["page_info"]["next_page_token"] == "signed-next"
    assert payload["meta"]["freshness"]["rebuild_status"] == "postgres_projection_reader"
    assert reader.calls == [
        {
            "tenant_id": "tenant-a",
            "environment": "paper",
            "filters": {
                "q": None,
                "persona_id": None,
                "strategy_id": None,
                "decision_id": None,
                "order_id": None,
                "broker_order_id": None,
                "stage": None,
                "status": "open",
                "stalled": None,
                "waiting_human": None,
                "reconciliation_state": None,
                "attention": None,
                "exclude_persona_ids": None,
                "date_from": None,
                "date_to": None,
            },
            "sort": "updated_at_desc",
            "page_size": 50,
            "page_token": None,
        }
    ]


def test_lifecycle_proj_bff_postgres_page_query_is_scoped_and_bounded() -> None:
    queries = []
    journey_columns = [
        "tenant_id", "environment", "journey_id", "status", "stage_coverage",
        "is_terminal", "first_occurred_at", "last_occurred_at",
        "current_identity_summary", "evidence_summary", "diagnostic_summary",
        "loop_run_id", "projection_revision", "created_at", "updated_at",
    ]
    journey_row = (
        "tenant-a", "paper", "tj-1", "open", {}, False,
        "2026-08-01T00:00:00Z", "2026-08-01T00:01:00Z", {}, {}, {},
        "", 3, "2026-08-01T00:00:00Z", "2026-08-01T00:01:00Z",
    )

    class Cursor:
        def __init__(self):
            self.description = []
            self.rows = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params):
            queries.append((sql, tuple(params)))
            if "COUNT(*) AS total" in sql:
                self.description = [("total",)]
                self.rows = [(1,)]
            else:
                self.description = [(name,) for name in journey_columns]
                self.rows = [journey_row]

        def fetchall(self):
            return self.rows

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def cursor(self):
            return Cursor()

    reader = TradeJourneyProjectionStore(
        "postgresql://unit",
        token_secret="reader-token-secret-is-long-enough",
        connect=lambda dsn: Connection(),
    )
    result = reader.page_journeys(
        tenant_id="tenant-a",
        environment="paper",
        filters={"status": "open"},
        page_size=200,
    )

    assert [item.journey_id for item in result.items] == ["tj-1"]
    page_sql, page_params = queries[0]
    assert "tenant_id=%s AND environment=%s AND status=%s" in page_sql
    assert "ORDER BY last_occurred_at DESC, journey_id DESC LIMIT %s" in page_sql
    assert page_params[-1] == 201
    assert page_params[:3] == ("tenant-a", "paper", "open")
    count_sql, count_params = queries[1]
    assert "tenant_id=%s AND environment=%s AND status=%s" in count_sql
    assert " LIMIT " not in count_sql
    assert count_params == ("tenant-a", "paper", "open")


def test_retained_sell_without_holdings_and_no_order_journeys_report_formal_while_incomplete_stays_partial() -> None:
    retained_id = "tj_294b657b-1d64-50d8-b2bf-03e9f3c26a6f"
    events = [
        _event(
            "192e0569-ee44-4e5a-9f21-d24415530353",
            retained_id,
            "signal_generation",
            "succeeded",
            1,
            tenant="tenant-dev",
            signal_id="sig-60872d6d0ca7a7522ea9153a11eb8de8",
            decision_id="dec-rb-8aceee4784be4ae581d51ab7ef2243c4-60872d6d0ca7a7522ea9153a",
            symbol="2330.TW",
            side="sell",
            quantity=None,
            price=None,
            broker_order_id=None,
            client_order_id=None,
        ),
        _event(
            "20476142-6e7a-5715-b20f-fa61022cf1aa",
            retained_id,
            "trade_decision",
            "succeeded",
            2,
            tenant="tenant-dev",
            signal_id="sig-60872d6d0ca7a7522ea9153a11eb8de8",
            decision_id="dec-rb-8aceee4784be4ae581d51ab7ef2243c4-60872d6d0ca7a7522ea9153a",
            symbol="2330.TW",
            side="sell",
            quantity=None,
            price=None,
            broker_order_id=None,
            client_order_id=None,
        ),
        _event(
            "483dede1-6213-4d7b-8df4-48d1ae30b747",
            retained_id,
            "order_submission",
            "failed",
            3,
            tenant="tenant-dev",
            event_type="order_rejection",
            reason_code="sell_without_holdings",
            submitted_to_broker=False,
            signal_id="sig-60872d6d0ca7a7522ea9153a11eb8de8",
            decision_id="dec-rb-8aceee4784be4ae581d51ab7ef2243c4-60872d6d0ca7a7522ea9153a",
            symbol="2330.TW",
            side="sell",
            quantity=0.0,
            price=None,
            broker_order_id=None,
            client_order_id=None,
        ),
        _event(
            "noop-1",
            "tj_no_order_1",
            "signal_generation",
            "succeeded",
            4,
            tenant="tenant-dev",
            signal_id="sig-noop-1",
            decision_id="dec-noop-1",
            broker_order_id=None,
            client_order_id=None,
        ),
        _event(
            "noop-2",
            "tj_no_order_1",
            "trade_decision",
            "succeeded",
            5,
            tenant="tenant-dev",
            signal_id="sig-noop-1",
            decision_id="dec-noop-1",
            broker_order_id=None,
            client_order_id=None,
        ),
        _event(
            "noop-3",
            "tj_no_order_1",
            "order_submission",
            "skipped",
            6,
            tenant="tenant-dev",
            event_type="paper_order_simulated",
            reason_code="hold_signal",
            decision_status="no_order",
            order_status="not_submitted",
            submitted_to_broker=False,
            quantity=0.0,
            signal_id="sig-noop-1",
            decision_id="dec-noop-1",
            broker_order_id=None,
            client_order_id=None,
        ),
    ]
    client, _ = _client_with(events)

    detail_resp = client.get(
        f"/bff/management/trade-journeys/{retained_id}?tenant_id=tenant-dev&environment=paper",
        headers=OPERATOR_HEADERS,
    )
    assert detail_resp.status_code == 200, detail_resp.text
    detail_payload = detail_resp.json()
    assert detail_payload["data"]["status"] == "failed"
    assert detail_payload["data"]["flags"]["rejected"] is True
    assert detail_payload["data"]["read_state"] == "formal"
    assert detail_payload["meta"]["read_state"] == "formal"
    assert detail_payload["data"]["stages"]["risk_evaluation"]["status"] == "rejected"
    assert "risk_evaluation" not in detail_payload["data"]["completeness"]["missing_stages"]
    assert detail_payload["data"]["event_count"] == 3

    noop_resp = client.get(
        "/bff/management/trade-journeys/tj_no_order_1?tenant_id=tenant-dev&environment=paper",
        headers=OPERATOR_HEADERS,
    )
    assert noop_resp.status_code == 200, noop_resp.text
    noop_payload = noop_resp.json()
    assert noop_payload["data"]["status"] == "no_order"
    assert noop_payload["data"]["read_state"] == "formal"
    assert noop_payload["meta"]["read_state"] == "formal"
    assert noop_payload["data"]["stages"]["risk_evaluation"]["status"] == "skipped"
    assert "risk_evaluation" not in noop_payload["data"]["completeness"]["missing_stages"]

    list_resp = client.get(
        "/bff/management/trade-journeys?tenant_id=tenant-dev&environment=paper",
        headers=OPERATOR_HEADERS,
    )
    assert list_resp.status_code == 200, list_resp.text
    list_payload = list_resp.json()
    assert list_payload["meta"]["read_state"] == "formal"
    assert {item["journey_id"]: item["read_state"] for item in list_payload["data"]["items"]} == {
        retained_id: "formal",
        "tj_no_order_1": "formal",
    }

    incomplete_events = [
        _event("inc-1", "tj_inc", "signal_generation", "succeeded", 1, tenant="tenant-dev"),
        _event("inc-2", "tj_inc", "trade_decision", "succeeded", 2, tenant="tenant-dev"),
        _event(
            "inc-3",
            "tj_inc",
            "order_submission",
            "failed",
            3,
            tenant="tenant-dev",
            event_type="order_rejection",
            reason_code=None,
            submitted_to_broker=False,
            quantity=0.0,
            broker_order_id=None,
            client_order_id=None,
        ),
    ]
    inc_client, _ = _client_with(incomplete_events)
    inc_resp = inc_client.get(
        "/bff/management/trade-journeys/tj_inc?tenant_id=tenant-dev&environment=paper",
        headers=OPERATOR_HEADERS,
    )
    assert inc_resp.status_code == 200
    inc_data = inc_resp.json()["data"]
    assert "risk_evaluation" in inc_data["completeness"]["missing_stages"]
    assert inc_data["read_state"] == "partial"
    assert inc_resp.json()["meta"]["read_state"] == "partial"

    empty_timeline_snapshot = {
        "status": "failed",
        "stages": {
            "signal_generation": {"status": "succeeded"},
            "trade_decision": {"status": "succeeded"},
            "order_submission": {"status": "failed"},
        },
        "identifiers": {"signal_id": ["sig-empty"], "decision_id": ["dec-empty"]},
        "completeness": {"complete": False, "missing_stages": ["risk_evaluation"]},
    }
    empty_timeline_diagnostics = [{"code": "missing_stages", "stages": ["risk_evaluation"]}]
    assert tj._read_state(empty_timeline_snapshot, empty_timeline_diagnostics, []) == "partial"

    persisted_no_order_snapshot = {
        "status": "no_order",
        "stages": {
            "signal_generation": {"status": "succeeded"},
            "trade_decision": {"status": "skipped"},
            "order_submission": {"status": "skipped"},
        },
        "identifiers": {},
        "completeness": {"complete": False, "missing_stages": ["risk_evaluation"]},
    }
    for fill_qty, submitted in ((5, False), (0, True)):
        contradictory_timeline = [
            _event(
                "contra-o",
                "tj_contra",
                "order_submission",
                "skipped",
                3,
                tenant="tenant-dev",
                event_type="paper_order_simulated",
                quantity=fill_qty,
                submitted_to_broker=submitted,
                broker_order_id=None,
                client_order_id=None,
            )
        ]
        eff_snap, _ = tj._effective_snapshot_and_diagnostics(
            persisted_no_order_snapshot,
            empty_timeline_diagnostics,
            contradictory_timeline,
        )
        assert "risk_evaluation" not in eff_snap["stages"]
        assert "risk_evaluation" in eff_snap["completeness"]["missing_stages"]
        assert (
            tj._read_state(
                persisted_no_order_snapshot,
                empty_timeline_diagnostics,
                contradictory_timeline,
            )
            == "partial"
        )

    for contra_extra in (
        {"broker_order_id": "broker-real"},
        {"broker_trade_id": "trade-real"},
        {"ledger_entry_id": "ledger-real"},
        {"reconciliation_id": "recon-real"},
        {"fill_id": "fill-real"},
        {"filled_quantity": "invalid"},
        {"metadata": {"broker_order_id": "broker-nested"}},
        {"metadata": {"fill_id": "fill-nested"}},
        {"metadata": {"filled_quantity": "invalid"}},
        {"metrics": {"reconciliation_id": "recon-nested"}},
        {"metrics": {"fill_quantity": "invalid"}},
        {"metrics": {"submitted_to_broker": True}},
    ):
        contra_tl = [
            {
                **_event(
                    "contra-id-o",
                    "tj_contra_id",
                    "order_submission",
                    "skipped",
                    3,
                    tenant="tenant-dev",
                    event_type="paper_order_simulated",
                    decision_status="no_order",
                    order_status="not_submitted",
                    reason_code="hold_signal",
                    quantity=0.0,
                    submitted_to_broker=False,
                    broker_order_id=None,
                    client_order_id=None,
                ),
                **contra_extra,
            }
        ]
        eff_snap, _ = tj._effective_snapshot_and_diagnostics(
            persisted_no_order_snapshot,
            empty_timeline_diagnostics,
            contra_tl,
        )
        assert "risk_evaluation" not in eff_snap["stages"]
        assert "risk_evaluation" in eff_snap["completeness"]["missing_stages"]
        assert (
            tj._read_state(
                persisted_no_order_snapshot,
                empty_timeline_diagnostics,
                contra_tl,
            )
            == "partial"
        )

    for snap, sub_ev in (
        (
            persisted_no_order_snapshot,
            _event(
                "up-o-noop",
                "tj_up_contra",
                "order_submission",
                "skipped",
                3,
                tenant="tenant-dev",
                event_type="paper_order_simulated",
                decision_status="no_order",
                order_status="not_submitted",
                reason_code="hold_signal",
                quantity=0.0,
                submitted_to_broker=False,
                broker_order_id=None,
                client_order_id=None,
            ),
        ),
        (
            empty_timeline_snapshot,
            _event(
                "up-o-rej",
                "tj_up_contra",
                "order_submission",
                "failed",
                3,
                tenant="tenant-dev",
                event_type="order_rejection",
                reason_code="sell_without_holdings",
                quantity=0.0,
                submitted_to_broker=False,
                broker_order_id=None,
                client_order_id=None,
            ),
        ),
    ):
        for upstream_stage in ("signal_generation", "trade_decision"):
            for extra_fill in (
                {"fill_quantity": 5},
                {"filled_quantity": 5},
                {"metadata": {"fill_quantity": 5}},
                {"metadata": {"filled_quantity": 5}},
                {"metrics": {"fill_quantity": 5}},
                {"metrics": {"filled_quantity": 5}},
            ):
                sig_ev = {
                    **_event(
                        "up-s",
                        "tj_up_contra",
                        "signal_generation",
                        "succeeded",
                        1,
                        tenant="tenant-dev",
                        quantity=10,
                        requested_quantity=10,
                        broker_order_id=None,
                        client_order_id=None,
                    ),
                    **(extra_fill if upstream_stage == "signal_generation" else {}),
                }
                dec_ev = {
                    **_event(
                        "up-d",
                        "tj_up_contra",
                        "trade_decision",
                        snap["stages"]["trade_decision"]["status"],
                        2,
                        tenant="tenant-dev",
                        quantity=10,
                        requested_quantity=10,
                        broker_order_id=None,
                        client_order_id=None,
                    ),
                    **(extra_fill if upstream_stage == "trade_decision" else {}),
                }
                up_tl = [sig_ev, dec_ev, sub_ev]
                eff_snap, _ = tj._effective_snapshot_and_diagnostics(
                    snap,
                    empty_timeline_diagnostics,
                    up_tl,
                )
                assert "risk_evaluation" not in eff_snap["stages"]
                assert "risk_evaluation" in eff_snap["completeness"]["missing_stages"]
                assert tj._read_state(snap, empty_timeline_diagnostics, up_tl) == "partial"


def test_trade_journey_failure_causes_and_tenant_isolation_across_bff_routes():
    """Verify tj_79726064, tj_57418ba7, genuine mismatch, upstream omission, and cross-tenant isolation via BFF router."""
    rej_jid = "tj_79726064-4cc2-5510-8e11-7f5e59ff89bd"
    recon_jid = "tj_57418ba7-ef37-5015-9b5e-b6423872da89"
    other_jid = "tj_other_tenant_001"

    events = [
        # 1. tj_79726064 pre-broker rejection (event 91d55953-b575-4fe8-8d39-6e0cade58d59)
        _event("9f10b727-7903-59bb-9f69-4fd8d8997eb9", rej_jid, "signal_generation", "succeeded", 1, tenant="tenant-dev", symbol="2317.TWSE", side="buy", quantity=452.0, broker_order_id=None, client_order_id=None),
        _event("2c852171-3d1d-517c-8038-829098f0fd74", rej_jid, "trade_decision", "succeeded", 2, tenant="tenant-dev", symbol="2317.TWSE", side="buy", quantity=452.0, broker_order_id=None, client_order_id=None),
        _event(
            "91d55953-b575-4fe8-8d39-6e0cade58d59",
            rej_jid,
            "order_submission",
            "failed",
            3,
            tenant="tenant-dev",
            symbol="2317.TWSE",
            side="buy",
            quantity=0.0,
            requested_quantity=452.0,
            broker_order_id=None,
            client_order_id=None,
            event_type="order_rejection",
            submitted_to_broker=False,
            reason_code="insufficient_cash",
            expression_reason_code="long_cash",
            reason_detail={
                "required": 100034.3461,
                "available": 100000.0,
                "limit": 100000.0,
                "requested_quantity": 452.0,
            },
        ),
        # 2. tj_57418ba7 reconciliation with proven accounting variance (event 48c946c8-39d1-52bd-b1a1-ce72dc7f6e14)
        _event("s1", recon_jid, "signal_generation", "succeeded", 1, tenant="tenant-dev", symbol="2317.TWSE", side="sell", quantity=1.0),
        _event("s2", recon_jid, "trade_decision", "succeeded", 2, tenant="tenant-dev", symbol="2317.TWSE", side="sell", quantity=1.0),
        _event("s3", recon_jid, "risk_evaluation", "succeeded", 3, tenant="tenant-dev", symbol="2317.TWSE", side="sell", quantity=1.0),
        _event("51aa9da8-1766-5db8-b505-c89a94d89d8d", recon_jid, "order_submission", "succeeded", 4, tenant="tenant-dev", symbol="2317.TWSE", side="sell", quantity=1.0, order_id="b00575cfc62f44d18ed052dad34d23ea", broker_order_id="b00575cfc62f44d18ed052dad34d23ea"),
        _event("s5", recon_jid, "broker_acknowledgement", "succeeded", 5, tenant="tenant-dev", symbol="2317.TWSE", side="sell", quantity=1.0, order_id="b00575cfc62f44d18ed052dad34d23ea", broker_order_id="b00575cfc62f44d18ed052dad34d23ea"),
        _event("000600fb-6496-47d9-a550-1fa23449c1e2", recon_jid, "fill_management", "succeeded", 6, tenant="tenant-dev", symbol="2317.TWSE", side="sell", quantity=1.0, fill_quantity=1.0, price=218.5, order_id="b00575cfc62f44d18ed052dad34d23ea", broker_order_id="b00575cfc62f44d18ed052dad34d23ea"),
        _event("s7", recon_jid, "ledger_booking", "succeeded", 7, tenant="tenant-dev", symbol="2317.TWSE", side="sell", quantity=1.0),
        _event(
            "48c946c8-39d1-52bd-b1a1-ce72dc7f6e14",
            recon_jid,
            "reconciliation",
            "failed",
            8,
            tenant="tenant-dev",
            symbol="2317.TWSE",
            side="sell",
            quantity=1.0,
            event_type="reconciliation_failed",
            reason_code="cash_variance",
            reason_detail=[
                {"check": "position_change", "status": "passed", "expected": -1.0, "actual": -1.0, "difference": 0.0},
                {"check": "cash_change", "status": "failed", "expected": 217.5331375, "actual": 172.5331375, "difference": -45.0},
            ],
        ),
        # 3. Another tenant journey (tenant-other)
        _event("o1", other_jid, "signal_generation", "succeeded", 1, tenant="tenant-other", symbol="2330.TWSE", side="buy", quantity=1.0),
        _event("o2", other_jid, "trade_decision", "succeeded", 2, tenant="tenant-other", symbol="2330.TWSE", side="buy", quantity=1.0),
        _event("o3", other_jid, "order_submission", "failed", 3, tenant="tenant-other", symbol="2330.TWSE", side="buy", quantity=0.0, event_type="order_rejection", submitted_to_broker=False, reason_code="insufficient_cash", broker_order_id=None, client_order_id=None),
    ]
    client, _ = _direct_client(events)
    scoped_headers = {"Authorization": "Bearer op-dev:operator:tenant-dev"}

    # List under tenant-dev returns only tenant-dev rows
    list_res = client.get("/bff/management/trade-journeys?tenant_id=tenant-dev&environment=paper", headers=scoped_headers)
    assert list_res.status_code == 200
    items = {item["journey_id"]: item for item in list_res.json()["data"]["items"]}
    assert set(items) == {rej_jid, recon_jid}
    assert items[rej_jid]["outcome"]["reason_code"] == "insufficient_cash"
    assert items[rej_jid]["outcome"]["rejected_stage"] == "risk_evaluation"
    assert items[rej_jid]["outcome"]["order_status"] == "not_submitted"
    assert items[rej_jid]["outcome"]["source_event_id"] == "91d55953-b575-4fe8-8d39-6e0cade58d59"
    assert items[recon_jid]["outcome"]["classification"] == "accounting_variance"
    assert items[recon_jid]["outcome"]["accounting_variance"] is True
    assert items[recon_jid]["outcome"]["discrepancies"][0]["delta"] == -45.0

    # Detail & Timeline for tj_79726064
    rej_detail = client.get(f"/bff/management/trade-journeys/{rej_jid}?tenant_id=tenant-dev&environment=paper", headers=scoped_headers).json()["data"]
    assert rej_detail["stages"]["risk_evaluation"]["status"] == "rejected"
    assert rej_detail["stages"]["risk_evaluation"]["reason_code"] == "insufficient_cash"
    assert rej_detail["stages"]["order_submission"]["status"] == "not_submitted"
    rej_tl = client.get(f"/bff/management/trade-journeys/{rej_jid}/timeline?tenant_id=tenant-dev&environment=paper", headers=scoped_headers).json()["data"]["items"]
    assert rej_tl[-1]["stage"] == "risk_evaluation"
    assert rej_tl[-1]["reason_code"] == "insufficient_cash"
    assert rej_tl[-1]["order_status"] == "not_submitted"
    assert rej_tl[-1]["reason_detail"]["required"] == 100034.3461

    # Another tenant isolation: 404 under tenant-dev, 403 when querying tenant-other
    assert client.get(f"/bff/management/trade-journeys/{other_jid}?tenant_id=tenant-dev&environment=paper", headers=scoped_headers).status_code == 404
    assert client.get(f"/bff/management/trade-journeys/{other_jid}/timeline?tenant_id=tenant-dev&environment=paper", headers=scoped_headers).status_code == 404
    assert client.get("/bff/management/trade-journeys?tenant_id=tenant-other&environment=paper", headers=scoped_headers).status_code == 403


def test_at_target_no_trade_outcome_exposes_sizing_reason_detail_end_to_end():
    """Verify projected already_at_target no-trade sizing figures surface in BFF list, detail and timeline."""
    from services.trade_journey.lifecycle_projector import RelationalLifecycleProjector
    from services.trade_journey.test_lifecycle_projector import (
        NOW,
        _RecordingRelationalStore,
        _at_target_no_trade_journey_rows,
    )

    jid = "tj_at_target_bff_001"
    expected_detail = {
        "target_notional": 40000.0,
        "existing_same_direction_exposure": 40474.5,
        "existing_same_direction_weight": 0.394224,
        "also_zero_caps": ["max_single_name_weight"],
        "requested_quantity": 356.0,
    }
    rows = _at_target_no_trade_journey_rows(
        jid,
        first_seq=1,
        tenant_id="tenant-dev",
        no_trade_sizing_evidence={
            "target_notional": 40000.0,
            "existing_same_direction_exposure": 40474.5,
            "existing_same_direction_weight": 0.394224,
            "also_zero_caps": ["max_single_name_weight"],
        },
        requested_quantity=356.0,
    )
    store = _RecordingRelationalStore()
    projector = RelationalLifecycleProjector(store, clock=lambda: NOW)
    result = projector.project_records(rows, mode="live", source_high_watermark=3)
    assert result.accepted == 3
    projected_events = [stage.contract_fields for stage in store.mutations[-1].stages]

    client, _ = _direct_client(projected_events)
    scoped_headers = {"Authorization": "Bearer op-dev:operator:tenant-dev"}

    list_res = client.get(
        "/bff/management/trade-journeys?tenant_id=tenant-dev&environment=paper",
        headers=scoped_headers,
    )
    assert list_res.status_code == 200, list_res.text
    [item] = list_res.json()["data"]["items"]
    assert item["journey_id"] == jid
    assert item["status"] == "no_order"
    assert item["read_state"] == "formal"
    assert item["outcome"] == {
        "kind": "no_trade",
        "reason_code": "already_at_target",
        "reason_detail": expected_detail,
    }

    detail_res = client.get(
        f"/bff/management/trade-journeys/{jid}?tenant_id=tenant-dev&environment=paper",
        headers=scoped_headers,
    )
    assert detail_res.status_code == 200, detail_res.text
    detail = detail_res.json()["data"]
    assert detail["status"] == "no_order"
    assert detail["read_state"] == "formal"
    assert detail["outcome"] == {
        "kind": "no_trade",
        "reason_code": "already_at_target",
        "reason_detail": expected_detail,
    }

    tl_res = client.get(
        f"/bff/management/trade-journeys/{jid}/timeline?tenant_id=tenant-dev&environment=paper",
        headers=scoped_headers,
    )
    assert tl_res.status_code == 200, tl_res.text
    order_event = next(
        ev for ev in tl_res.json()["data"]["items"] if ev["stage"] == "order_submission"
    )
    assert order_event["reason_code"] == "already_at_target"
    assert order_event["reason_detail"] == expected_detail
    assert (
        client.get(
            f"/bff/management/trade-journeys/{jid}?tenant_id=tenant-other&environment=paper",
            headers={"Authorization": "Bearer op-other:operator:tenant-other"},
        ).status_code
        == 404
    )
    assert (
        client.get(
            "/bff/management/trade-journeys?tenant_id=tenant-other&environment=paper",
            headers=scoped_headers,
        ).status_code
        == 403
    )





