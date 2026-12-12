"""Deterministic cost, scope, and parity tests for BFF-INBOX-READINESS-READ-LESS-20261203.

Covers RC3 WP3.4 round 5 (human inbox persona_readiness):
1. Hosted-shape 175-persona fixture (3 active traders + 1 Agora servant + 171 retired,
   plus 175 league rows): skips context defaults/overlay and row building for every
   persona and league row that cannot yield a readiness item, with deterministic call
   counts and zero wall-clock assertions.
2. Exact field-by-field parity between the optimized read-less path and the full-population
   reference path on both the hosted-shape fixture and a fixture where retired personas
   still carry governance recommendations (via league or metadata), plus suppression and
   last-entry-wins duplicate league semantics.
3. Unpatched ReadSurfacePorts never prewarms or reads list_bindings, list_capital_pools,
   or list_runtime_bindings for persona_readiness, calls list_personas and
   list_persona_league at most once per request via cached_owner_call, and keeps
   standalone GET /bff/management/human-inbox and cockpit human_inbox readiness items
   and all read budgets unchanged.

Never imports services.control_plane.bff.main.
"""
from __future__ import annotations

import copy
from typing import Any, Dict, List, Tuple
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.control_plane.bff.core.errors import register_error_handlers
from services.control_plane.bff.core.owner_reads import (
    OwnerReadContextMiddleware,
    request_read_scope,
)
from services.control_plane.bff.governance import human_inbox as hi
from services.control_plane.bff.governance.service import human_inbox_surface_timeout_seconds
from services.control_plane.bff.management_read_models import router as mgmt_router
from services.control_plane.bff.management_read_models.router import create_management_router
from services.control_plane.bff.management_read_models.service import ManagementService
from services.control_plane.bff.personas import service as ps
from services.control_plane.bff.personas.routes.common import run_management_read
from services.control_plane.bff.ports import create_in_memory_read_surface_ports
from services.control_plane.bff.tests.test_cockpit_hosted_scale_routes import hosted_scale_dataset

OPERATOR_HEADERS = {
    "Authorization": "Bearer op-readiness-cost:operator,admin,governance_reviewer:mfa::tenant-dev",
    "X-Tenant-Id": "tenant-dev",
}


def build_hosted_175_readiness_fixture(
    *,
    with_market_default: bool = True,
    retired_with_recommendations: bool = False,
    zero_actionable: bool = False,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Build a 175-persona + 175-league-row fixture matching hosted row shapes."""
    ds = hosted_scale_dataset(retired=171)
    personas = ds["personas"]
    assert len(personas) == 175

    # Active trading persona 0 carries market-default context keys when enabled.
    personas[0]["metadata"].update({
        "market": "TW",
        "persona_status": "needs_human_approval",
        "current_work": "Review TW core momentum readiness packet",
        "research_status": {
            "summary": "Research admission awaits review.",
            "pending_task_ids": ["PPL-ALLOC-015"],
            "can_deploy": False,
        },
        "current_research_projects": [
            {"project_id": "proj-tw-0050", "status": "in_review"}
        ],
    })
    if with_market_default:
        personas[0]["metadata"]["data_source_status"] = {
            "state": "read_ok",
            "sources": ["twse", "finmind"],
        }

    for idx, persona in enumerate(personas):
        persona["metadata"].setdefault("market", "TW")
        if idx > 0:
            persona["metadata"].setdefault(
                "research_status",
                {"summary": "Historical research snapshot. " * 20, "pending_task_ids": []},
            )
            persona["metadata"].setdefault(
                "data_source_status",
                {"state": "read_ok", "feeds": [f"twse-{j}" for j in range(10)]},
            )

    league: List[Dict[str, Any]] = []
    for idx, persona in enumerate(personas):
        pid = persona["persona_id"]
        is_retired = persona.get("lifecycle_state") == "retired"
        rec = "no_change" if zero_actionable else (
            "hold_for_risk_owner_review" if idx == 0 else "no_change"
        )
        league.append({
            "persona_id": pid,
            "id": pid,
            "name": persona["name"],
            "rank": idx + 1,
            "league_score": round(0.95 - idx * 0.002, 4),
            "status": (
                "retired"
                if is_retired
                else ("needs_human_approval" if (idx == 0 and not zero_actionable) else "paper_running")
            ),
            "governance_required": True,
            "recommendation": rec,
            "priority": "high" if rec != "no_change" else "low",
            "updated_at": "2026-12-03T06:30:00Z",
            "market_scope": ["TW"],
            "metrics": {"sharpe": 1.2, "drawdown": 0.03, "violation_count": 0},
        })

    if retired_with_recommendations and not zero_actionable:
        # Retired persona 10: metadata recommendation suppressed by league "no_change".
        personas[10]["metadata"]["recommended_governance_action"] = "stale_suppressed_action"
        personas[10]["metadata"]["current_work"] = "Suppressed by league no_change"

        # Retired persona 11: actionable league recommendation; missing current_research_projects
        # so market-default overlay supplies context from TW default.
        personas[11]["metadata"]["current_work"] = "Retired persona awaiting league closeout review"
        personas[11]["metadata"].pop("current_research_projects", None)
        league[11]["recommendation"] = "confirm_retirement_closeout"
        league[11]["priority"] = "high"

        # Retired persona 12: actionable metadata recommendation with empty league recommendation.
        personas[12]["metadata"]["recommended_governance_action"] = "archive_audit_signoff"
        personas[12]["metadata"]["current_work"] = "Retired persona awaiting metadata signoff"
        personas[12]["metadata"].pop("current_research_projects", None)
        league[12]["recommendation"] = ""

        # Retired persona 13: metadata recommendation suppressed by league governance_required=False.
        personas[13]["metadata"]["recommended_governance_action"] = "ignored_no_governance"
        league[13]["recommendation"] = ""
        league[13]["governance_required"] = False

        # Duplicate league rows for retired persona 14: first actionable, second clears to no_change.
        league[14]["recommendation"] = "transient_action_overridden"
        league.append({
            "persona_id": personas[14]["persona_id"],
            "id": personas[14]["persona_id"],
            "name": personas[14]["name"],
            "rank": 999,
            "status": "retired",
            "governance_required": True,
            "recommendation": "no_change",
            "priority": "low",
            "updated_at": "2026-12-03T06:31:00Z",
        })

    return ds, personas, league


def _project_items_from_rows(rows: List[Dict[str, Any]], snapshot_at: str) -> List[Dict[str, Any]]:
    return [
        item
        for item in (
            hi._human_inbox_persona_readiness_item(row, snapshot_at=snapshot_at)
            for row in rows
        )
        if item is not None
    ]


def test_persona_readiness_skips_non_actionable_work_and_matches_full_reference() -> None:
    """AC2: On 175 hosted-shape personas + 175 league rows, only the actionable persona
    is overlaid and built, while every readiness item and field equals the full-population
    reference path.
    """
    snap = "2026-12-03T12:00:00Z"
    ds, personas, league = build_hosted_175_readiness_fixture(
        with_market_default=True,
        retired_with_recommendations=False,
    )
    store = create_in_memory_read_surface_ports(
        persona_capital_runtime_kwargs={
            "personas": personas,
            "persona_league": league,
            "bindings": ds["bindings"],
            "capital_pools": ds["capital_pools"],
            "runtime_bindings": ds["runtime_bindings"],
        }
    )

    counts = {
        "list_personas": 0,
        "list_persona_league": 0,
        "context_defaults": 0,
        "context_overlay": 0,
        "json_clone": 0,
    }
    orig_list_p = store.list_personas
    orig_list_l = store.list_persona_league
    orig_defaults = ps._persona_fleet_context_defaults_by_market
    orig_overlay = ps._persona_fleet_context_overlay
    orig_clone = hi._management_json_clone

    def wrap_p(*a: Any, **kw: Any) -> Any:
        counts["list_personas"] += 1
        return orig_list_p(*a, **kw)

    def wrap_l(*a: Any, **kw: Any) -> Any:
        counts["list_persona_league"] += 1
        return orig_list_l(*a, **kw)

    def wrap_d(*a: Any, **kw: Any) -> Any:
        counts["context_defaults"] += 1
        return orig_defaults(*a, **kw)

    def wrap_o(*a: Any, **kw: Any) -> Any:
        counts["context_overlay"] += 1
        return orig_overlay(*a, **kw)

    def wrap_c(val: Any) -> Any:
        counts["json_clone"] += 1
        return orig_clone(val)

    svc = ManagementService(read_store=store)

    # Full-population reference (only_human_needed=False)
    with request_read_scope():
        ref_rows, ref_reason = svc._bounded_persona_readiness_rows(
            snap, store, only_human_needed=False
        )
        assert ref_reason is None
        ref_items = _project_items_from_rows(ref_rows, snap)

    # Optimized default path (only_human_needed=True)
    with patch.object(store, "list_personas", wrap_p), \
         patch.object(store, "list_persona_league", wrap_l), \
         patch.object(ps, "_persona_fleet_context_defaults_by_market", wrap_d), \
         patch.object(ps, "_persona_fleet_context_overlay", wrap_o), \
         patch.object(hi, "_management_json_clone", wrap_c):
        with request_read_scope():
            opt_rows, opt_reason = svc._bounded_persona_readiness_rows(snap, store)
            assert opt_reason is None
            opt_items = _project_items_from_rows(opt_rows, snap)

    assert len(ref_rows) == 175
    assert len(opt_rows) == 1
    assert opt_items == ref_items
    assert [item["persona_id"] for item in opt_items] == ["persona-ee7112a829d38b9135ac"]
    assert counts["list_personas"] == 1
    assert counts["list_persona_league"] == 1
    assert counts["context_defaults"] == 1
    assert counts["context_overlay"] == 1
    assert counts["json_clone"] < 15


def test_persona_readiness_preserves_retired_personas_with_recommendations_and_suppresses_others() -> None:
    """AC2: Retired personas that still carry a governance recommendation (via league or
    metadata) produce the exact same readiness items and fields as before, including
    market-default context overlay, while suppressed and non-actionable retired personas
    are never overlaid or built.
    """
    snap = "2026-12-03T12:00:00Z"
    ds, personas, league = build_hosted_175_readiness_fixture(
        with_market_default=True,
        retired_with_recommendations=True,
    )
    store = create_in_memory_read_surface_ports(
        persona_capital_runtime_kwargs={
            "personas": personas,
            "persona_league": league,
        }
    )

    overlaid_ids: List[str] = []
    orig_overlay = ps._persona_fleet_context_overlay

    def tracking_overlay(persona: Dict[str, Any], metadata: Dict[str, Any], defaults: Dict[str, Dict[str, Any]]) -> Any:
        overlaid_ids.append(str(persona.get("persona_id") or persona.get("id") or ""))
        return orig_overlay(persona, metadata, defaults)

    svc = ManagementService(read_store=store)
    with request_read_scope():
        ref_rows, ref_reason = svc._bounded_persona_readiness_rows(
            snap, store, only_human_needed=False
        )
        assert ref_reason is None
        ref_items = _project_items_from_rows(ref_rows, snap)

    with patch.object(ps, "_persona_fleet_context_overlay", tracking_overlay):
        with request_read_scope():
            opt_rows, opt_reason = svc._bounded_persona_readiness_rows(snap, store)
            assert opt_reason is None
            opt_items = _project_items_from_rows(opt_rows, snap)

    expected_ids = [
        personas[0]["persona_id"],   # active trader with league recommendation
        personas[11]["persona_id"],  # retired with league recommendation
        personas[12]["persona_id"],  # retired with metadata recommendation
    ]
    assert [item["persona_id"] for item in opt_items] == expected_ids
    assert opt_items == ref_items
    assert overlaid_ids == expected_ids
    assert len(opt_rows) == 3

    # Verify market-default overlay populated current_research_projects for retired items.
    retired_league_item = next(it for it in opt_items if it["persona_id"] == personas[11]["persona_id"])
    retired_meta_item = next(it for it in opt_items if it["persona_id"] == personas[12]["persona_id"])
    assert retired_league_item["research_context"]["current_research_projects"] == [
        {"project_id": "proj-tw-0050", "status": "in_review"}
    ]
    assert retired_meta_item["research_context"]["current_research_projects"] == [
        {"project_id": "proj-tw-0050", "status": "in_review"}
    ]
    assert retired_league_item["research_context"]["recommendation"] == "confirm_retirement_closeout"
    assert retired_meta_item["research_context"]["recommendation"] == "archive_audit_signoff"


def test_persona_readiness_zero_actionable_skips_defaults_overlay_and_cloning() -> None:
    """AC2: When no persona in the 175-persona fixture has an actionable recommendation,
    context defaults, context overlay, and item cloning run 0 times.
    """
    snap = "2026-12-03T12:00:00Z"
    ds, personas, league = build_hosted_175_readiness_fixture(
        with_market_default=True,
        zero_actionable=True,
    )
    store = create_in_memory_read_surface_ports(
        persona_capital_runtime_kwargs={
            "personas": personas,
            "persona_league": league,
        }
    )

    counts = {"defaults": 0, "overlay": 0, "clone": 0}

    def fail_defaults(*_a: Any, **_kw: Any) -> Any:
        counts["defaults"] += 1
        return {}

    def fail_overlay(*_a: Any, **_kw: Any) -> Any:
        counts["overlay"] += 1
        return {}, {}

    def fail_clone(val: Any) -> Any:
        counts["clone"] += 1
        return copy.deepcopy(val)

    svc = ManagementService(read_store=store)
    with patch.object(ps, "_persona_fleet_context_defaults_by_market", fail_defaults), \
         patch.object(ps, "_persona_fleet_context_overlay", fail_overlay), \
         patch.object(hi, "_management_json_clone", fail_clone):
        with request_read_scope():
            rows, reason = svc._bounded_persona_readiness_rows(snap, store)

    assert reason is None
    assert rows == []
    assert counts == {"defaults": 0, "overlay": 0, "clone": 0}


def test_persona_readiness_avoids_unrelated_owner_prewarms_and_reuses_request_scope() -> None:
    """AC2/AC4: Unpatched ReadSurfacePorts never prewarms or calls list_bindings,
    list_capital_pools, or list_runtime_bindings for persona_readiness, reads
    list_personas and list_persona_league once, and reuses both within a single
    request_read_scope via cached_owner_call without retaining cross-request state.
    """
    snap = "2026-12-03T12:00:00Z"
    ds, personas, league = build_hosted_175_readiness_fixture(with_market_default=True)
    store = create_in_memory_read_surface_ports(
        persona_capital_runtime_kwargs={
            "personas": personas,
            "persona_league": league,
            "bindings": ds["bindings"],
            "capital_pools": ds["capital_pools"],
            "runtime_bindings": ds["runtime_bindings"],
        }
    )
    pcr = store.persona_capital_runtime
    port_calls = {
        "personas": 0,
        "league": 0,
        "bindings": 0,
        "capital_pools": 0,
        "runtime_bindings": 0,
    }

    def counted(name: str, fn: Any) -> Any:
        def _wrapped(*a: Any, **kw: Any) -> Any:
            port_calls[name] += 1
            return fn(*a, **kw)
        return _wrapped

    with patch.object(pcr.persona, "list_personas", counted("personas", pcr.persona.list_personas)), \
         patch.object(pcr.ranking, "list_persona_league", counted("league", pcr.ranking.list_persona_league)), \
         patch.object(pcr.capital, "list_bindings", counted("bindings", pcr.capital.list_bindings)), \
         patch.object(pcr.capital, "list_capital_pools", counted("capital_pools", pcr.capital.list_capital_pools)), \
         patch.object(pcr.runtime, "list_runtime_bindings", counted("runtime_bindings", pcr.runtime.list_runtime_bindings)):
        svc = ManagementService(read_store=store)
        rows, reason = svc._bounded_persona_readiness_rows(snap, store)
        assert reason is None
        assert [r["persona_id"] for r in rows] == [personas[0]["persona_id"]]
        assert port_calls == {
            "personas": 1,
            "league": 1,
            "bindings": 0,
            "capital_pools": 0,
            "runtime_bindings": 0,
        }

        # Reset and verify full get_human_inbox(source_type="readiness_blocker")
        for key in port_calls:
            port_calls[key] = 0
        inbox = svc.get_human_inbox(source_type="readiness_blocker")
        assert inbox["data"]["summary"]["readiness_blocker_count"] == 1
        assert port_calls == {
            "personas": 1,
            "league": 1,
            "bindings": 0,
            "capital_pools": 0,
            "runtime_bindings": 0,
        }

        # Request-scoped reuse via cached_owner_call: two calls in one scope -> 1 read each;
        # new scope -> fresh read (no cross-request cache).
        for key in port_calls:
            port_calls[key] = 0
        with request_read_scope():
            r1, reason1 = svc._bounded_persona_readiness_rows(snap, store)
            r2, reason2 = svc._bounded_persona_readiness_rows(snap, store)
        assert reason1 is None and reason2 is None
        assert r1 == r2
        assert port_calls["personas"] == 1
        assert port_calls["league"] == 1

        with request_read_scope():
            r3, reason3 = svc._bounded_persona_readiness_rows(snap, store)
        assert reason3 is None
        assert r3 == r1
        assert port_calls["personas"] == 2
        assert port_calls["league"] == 2


def test_standalone_human_inbox_and_cockpit_return_same_readiness_items_and_keep_budgets() -> None:
    """AC3: Standalone GET /bff/management/human-inbox, detail route, and cockpit
    human_inbox section return the exact same readiness items (active + retired with
    recommendation), while all read budgets remain unchanged.
    """
    assert human_inbox_surface_timeout_seconds() == 1.0
    assert mgmt_router._get_human_inbox_read_timeout() == 2.5
    assert mgmt_router._get_management_cockpit_read_timeout() == 3.0

    ds, personas, league = build_hosted_175_readiness_fixture(
        with_market_default=True,
        retired_with_recommendations=True,
    )
    store = create_in_memory_read_surface_ports(
        persona_capital_runtime_kwargs={
            "personas": personas,
            "persona_league": league,
            "bindings": ds["bindings"],
            "capital_pools": ds["capital_pools"],
            "runtime_bindings": ds["runtime_bindings"],
            "deployment_plans": ds["deployment_plans"],
        },
        ooda_management_kwargs={
            "approval_decisions": ds["approvals"],
            "deployment_plans": ds["deployment_plans"],
            "evolution_decisions": ds["evolution_decisions"],
        },
        lifecycle_telemetry_governance_kwargs={
            "incidents": {inc["id"]: inc for inc in ds["incidents"]},
            "telemetry_summaries": {ts["runtime_id"]: ts for ts in ds["telemetry_summaries"]},
        },
    )
    svc = ManagementService(get_read_store=lambda: store)
    app = FastAPI()
    register_error_handlers(app)
    app.add_middleware(OwnerReadContextMiddleware)
    app.include_router(
        create_management_router(
            get_read_store=lambda: store,
            service=svc,
            run_management_read=run_management_read,
        )
    )
    client = TestClient(app)

    # Standalone GET /bff/management/human-inbox
    pcr = store.persona_capital_runtime
    unused_calls = {"bindings": 0, "capital_pools": 0, "runtime_bindings": 0}
    orig_b, orig_cp, orig_rb = (
        pcr.capital.list_bindings,
        pcr.capital.list_capital_pools,
        pcr.runtime.list_runtime_bindings,
    )

    def count_unused(name: str, fn: Any) -> Any:
        def _w(*a: Any, **kw: Any) -> Any:
            unused_calls[name] += 1
            return fn(*a, **kw)
        return _w

    with patch.object(pcr.capital, "list_bindings", count_unused("bindings", orig_b)), \
         patch.object(pcr.capital, "list_capital_pools", count_unused("capital_pools", orig_cp)), \
         patch.object(pcr.runtime, "list_runtime_bindings", count_unused("runtime_bindings", orig_rb)):
        standalone_resp = client.get(
            "/bff/management/human-inbox",
            headers=OPERATOR_HEADERS,
            params={"page_size": 50},
        )
    assert standalone_resp.status_code == 200, standalone_resp.text
    # Standalone human-inbox does not call bindings/capital_pools/runtime_bindings for readiness
    # (all incidents already carry persona_id & strategy_id so DisplayNameResolver skips bindings).
    assert unused_calls == {"bindings": 0, "capital_pools": 0, "runtime_bindings": 0}

    standalone_body = standalone_resp.json()
    assert standalone_body["meta"]["surfaces"]["persona_readiness"]["status"] == "ok"
    standalone_readiness = [
        item
        for item in standalone_body["data"]["items"]
        if item.get("source_type") == "readiness_blocker"
    ]
    expected_ids = {
        f"readiness_blocker:persona:{personas[0]['persona_id']}",
        f"readiness_blocker:persona:{personas[11]['persona_id']}",
        f"readiness_blocker:persona:{personas[12]['persona_id']}",
    }
    assert {item["id"] for item in standalone_readiness} == expected_ids
    assert standalone_body["data"]["summary"]["readiness_blocker_count"] == 3

    # Detail route resolves every readiness item including retired personas with recommendations
    for item in standalone_readiness:
        detail_resp = client.get(
            f"/bff/management/human-inbox/{item['id']}",
            headers=OPERATOR_HEADERS,
        )
        assert detail_resp.status_code == 200, (item["id"], detail_resp.text)
        assert detail_resp.json()["data"]["id"] == item["id"]

    # Cockpit human_inbox section returns the exact compact projection of the same readiness items
    cockpit_resp = client.get("/bff/management/cockpit", headers=OPERATOR_HEADERS)
    assert cockpit_resp.status_code == 200, cockpit_resp.text
    cockpit_body = cockpit_resp.json()
    cockpit_inbox = cockpit_body["data"]["human_inbox"]
    assert cockpit_inbox["meta"]["surfaces"]["persona_readiness"]["status"] == "ok"
    assert cockpit_inbox["data"]["summary"]["readiness_blocker_count"] == 3
    cockpit_readiness = [
        item
        for item in cockpit_inbox["data"]["items"]
        if item.get("kind") == "readiness_blocker"
    ]
    assert {item["id"] for item in cockpit_readiness} == expected_ids
    expected_compact = {
        item["id"]: hi._human_inbox_cockpit_embed_item(item)
        for item in standalone_readiness
    }
    for embed_item in cockpit_readiness:
        assert embed_item == expected_compact[embed_item["id"]]
