"""Hosted-shape contract tests for BFF-COCKPIT-TRADING-OVERVIEW-20261201.

Uses the exact real hosted dev row shapes (173 personas: 169 retired probes,
1 Agora servant, 3 paper_owner trading personas 衡岳 / 澄川 / 青禾 on 100000 TWD
paper ledgers with paused post-close runtimes, missing paper runtime monitoring,
post-close missing_market_marks valuation failure, 5 capital pools, and 5 real
hosted open incidents) without importing bff.main or touching any remote host.
"""
from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.control_plane.bff.auth import policy as auth_policy
from services.control_plane.bff.capital.router import create_capital_router
from services.control_plane.bff.core.owner_reads import (
    OwnerReadContextMiddleware,
    cockpit_snapshots,
    selected_tenant,
)
from services.control_plane.bff.management_read_models.router import create_management_router
from services.control_plane.bff.management_read_models.service import ManagementService
from services.control_plane.bff.personas import service as personas_service
from services.control_plane.bff.personas.routes.common import PersonaRouteContext
from services.control_plane.bff.personas.routes.ranking import build_ranking_router
from services.control_plane.bff.persona_provisioning import MemoryPersonaProvisioningStore
from services.control_plane.bff.pm12 import service as pm12_service
from services.control_plane.bff.ports import create_in_memory_read_surface_ports
from services.trade_journey.materializer import JourneyProjection

TENANT_ID = "tenant-dev"
OPERATOR_HEADERS = {"Authorization": f"Bearer op-cockpit:operator,admin,reviewer:{TENANT_ID}"}

# Exact hosted dev identities from 2026-12-01 read-only observation
HENGYUE = {
    "persona_id": "persona-ee7112a829d38b9135ac",
    "name": "衡岳",
    "symbol": "0050",
    "runtime_id": "rt-3b65a843",
    "binding_id": "rb-2b0df30559154a93902c209b0318d95c",
    "pool_id": "pool-persona-paper-ee7112a829d38b9135ac",
    "strategy_id": "strategy-0050-core",
    "pnl": 843.08,
    "initial_cash": 100000.0,
    "portfolio_value": 100843.08,
    "cash": 80048.0,
    "fill_count": 3,
    "qty": 215,
    "avg_price": 92.8,
    "realized_pnl": 0.0,
    "started_at": "2026-11-18T01:05:00Z",
    "prior_pnl": 612.50,
}
CHENGCHUAN = {
    "persona_id": "persona-6507750312870d03a241",
    "name": "澄川",
    "symbol": "2317",
    "runtime_id": "rt-3252fa75",
    "binding_id": "rb-a2cb762c5aeb42ebbcf8f2e6894a1bc4",
    "pool_id": "pool-persona-paper-6507750312870d03a241",
    "strategy_id": "strategy-2317-core",
    "pnl": 436.05,
    "initial_cash": 100000.0,
    "portfolio_value": 100436.05,
    "cash": 90212.5,
    "fill_count": 1,
    "qty": 45,
    "avg_price": 217.5,
    "realized_pnl": 0.0,
    "started_at": "2026-11-18T01:06:00Z",
    "prior_pnl": 310.00,
}
QINGHE = {
    "persona_id": "persona-2448c7053e33ea48da47",
    "name": "青禾",
    "symbol": "2330",
    "runtime_id": "rt-ad81501b",
    "binding_id": "rb-eb74118dd3ca4b169496b1c239087512",
    "pool_id": "pool-persona-paper-2448c7053e33ea48da47",
    "strategy_id": "strategy-2330-core",
    "pnl": 124.09,
    "initial_cash": 100000.0,
    "portfolio_value": 100124.09,
    "cash": 86650.0,
    "fill_count": 3,
    "qty": 6,
    "avg_price": 2225.0,
    "realized_pnl": 0.0,
    "started_at": "2026-11-18T01:07:00Z",
    "prior_pnl": 200.00,
}
TRADERS = (HENGYUE, CHENGCHUAN, QINGHE)

VALUATION_AS_OF = "2026-11-30T05:30:00Z"  # 2026-11-30 13:30 Asia/Taipei close
AFTER_CLOSE_SNAP = "2026-12-01T06:44:00Z"  # 2026-12-01 14:44 Asia/Taipei (outside session)
IN_SESSION_SNAP = "2026-12-01T02:00:00Z"   # 2026-12-01 10:00 Asia/Taipei (inside session)


def _quarter_obs(
    trader: Dict[str, Any],
    *,
    as_of: str,
    pnl: float,
    fill_count: int,
    event_id: str,
) -> Dict[str, Any]:
    equity = round(trader["initial_cash"] + pnl, 6)
    mark_price = round((equity - trader["cash"]) / trader["qty"], 6)
    return {
        "schema_version": "quarter_equity.v1",
        "status": "known",
        "reason": None,
        "runtime_id": trader["runtime_id"],
        "binding_id": trader["binding_id"],
        "event_id": event_id,
        "as_of": as_of,
        "period_start_at": trader["started_at"],
        "pnl": pnl,
        "equity": equity,
        "initial_cash": trader["initial_cash"],
        "cash": trader["cash"],
        "currency": "TWD",
        "fill_count": fill_count,
        "valuation_method": "fill_cash_ledger_mark_to_market",
        "mark_refs": [
            {
                "symbol": f"{trader['symbol']}.TWSE",
                "price": mark_price,
                "as_of": as_of,
                "source_ref": f"twse-close:{trader['symbol']}:{as_of[:10]}",
                "quote_currency": "TWD",
            }
        ],
    }


def _build_hosted_dev_store(
    *,
    snapshot_at: str = AFTER_CLOSE_SNAP,
    include_today_valuation: bool = False,
    include_post_close_mark_failure: bool = True,
    include_fill_rate_obs: bool = True,
    infra_component_healthy: bool = True,
    runtime_status: str = "paused",
) -> Any:
    """Build an in-memory read store matching the exact 173-persona hosted dev snapshot."""
    store = create_in_memory_read_surface_ports()

    personas: List[Dict[str, Any]] = []
    capital_pools: List[Dict[str, Any]] = []
    capital_bindings: List[Dict[str, Any]] = []
    runtime_bindings: List[Dict[str, Any]] = []
    telemetry_summaries: List[Dict[str, Any]] = []
    strategies: Dict[str, Dict[str, Any]] = {}

    # 1. 169 retired release probes
    for idx in range(169):
        pid = f"persona-probe-{idx:03d}"
        rid = f"rt-probe-{idx:03d}"
        bid = f"rb-probe-{idx:03d}"
        personas.append({
            "id": pid,
            "persona_id": pid,
            "name": f"Release Probe {idx:03d}",
            "tenant_id": TENANT_ID,
            "lifecycle_state": "retired",
            "owner_lifecycle_state": "retired",
            "state": "retired",
            "status": "archived",
            "metadata": {
                "tenant_id": TENANT_ID,
                "strategy_family": "dev_paper_baseline",
                "provisioning_idempotency_key": f"dev-paper-release-{idx:03d}",
                "data_scope": "test",
            },
        })
        runtime_bindings.append({
            "id": bid,
            "binding_id": bid,
            "runtime_binding_id": bid,
            "runtime_id": rid,
            "persona_id": pid,
            "tenant_id": TENANT_ID,
            "deployment_stage": "paper",
            "deployment_mode": "paper",
            "status": "retired",
            "retired_at": "2026-11-25T00:00:00Z",
            "capital_pool_id": "pool-persona-paper-59b8a11bc277c249c89d",
            "metadata": {"tenant_id": TENANT_ID},
        })

    # 2. 1 Agora servant (non-trading identity)
    servant_pid = "persona-agora-servant-001"
    personas.append({
        "id": servant_pid,
        "persona_id": servant_pid,
        "name": "Agora Servant",
        "tenant_id": TENANT_ID,
        "lifecycle_state": "consultable",
        "owner_lifecycle_state": "consultable",
        "state": "active",
        "status": "active",
        "metadata": {
            "tenant_id": TENANT_ID,
            "persona_class": "agora_servant",
            "trading": False,
            "consultable": True,
        },
    })
    runtime_bindings.append({
        "id": "rb-agora-servant-001",
        "binding_id": "rb-agora-servant-001",
        "runtime_binding_id": "rb-agora-servant-001",
        "runtime_id": "rt-agora-servant-001",
        "persona_id": servant_pid,
        "tenant_id": TENANT_ID,
        "deployment_stage": "paper",
        "deployment_mode": "paper",
        "status": "active",
        "capital_pool_id": "pool-persona-paper-9a93b9d77c9fb6cbafb8",
        "metadata": {"tenant_id": TENANT_ID},
    })

    # Extra 2 non-trading pools (total 5 active pools on hosted dev)
    capital_pools.append({
        "id": "pool-persona-paper-59b8a11bc277c249c89d",
        "pool_id": "pool-persona-paper-59b8a11bc277c249c89d",
        "name": "Release Probe Paper Pool",
        "status": "active",
        "persona_id": "persona-probe-000",
    })
    capital_pools.append({
        "id": "pool-persona-paper-9a93b9d77c9fb6cbafb8",
        "pool_id": "pool-persona-paper-9a93b9d77c9fb6cbafb8",
        "name": "Agora Servant Paper Pool",
        "status": "active",
        "persona_id": servant_pid,
    })

    # Superseded retired binding rb-23c9d71a for 衡岳 (referenced by stale drift incident)
    runtime_bindings.append({
        "id": "rb-23c9d71a",
        "binding_id": "rb-23c9d71a",
        "runtime_binding_id": "rb-23c9d71a",
        "runtime_id": "rt-old-hengyue",
        "persona_id": HENGYUE["persona_id"],
        "tenant_id": TENANT_ID,
        "deployment_stage": "paper",
        "deployment_mode": "paper",
        "status": "retired",
        "retired_at": "2026-11-18T00:00:00Z",
        "capital_pool_id": HENGYUE["pool_id"],
        "metadata": {"tenant_id": TENANT_ID},
    })

    # 3. The 3 real hosted trading personas
    for trader in TRADERS:
        pid = trader["persona_id"]
        rid = trader["runtime_id"]
        bid = trader["binding_id"]
        pool_id = trader["pool_id"]
        sid = trader["strategy_id"]
        paper_ledger_id = f"paper-ledger-{pid}"

        personas.append({
            "id": pid,
            "persona_id": pid,
            "name": trader["name"],
            "tenant_id": TENANT_ID,
            "lifecycle_state": "paper_owner",
            "owner_lifecycle_state": "paper_owner",
            "status": "active",
            "risk": "low",
            "archetype": "momentum",
            "metadata": {
                "tenant_id": TENANT_ID,
                "persona_class": "trading",
                "capital_mode": "paper",
                "deployment_stage": "paper",
                "paper_ledger_id": paper_ledger_id,
                "underlying_symbol": f"{trader['symbol']}.TWSE",
                "runtime_binding_id": bid,
            },
        })
        capital_pools.append({
            "id": pool_id,
            "pool_id": pool_id,
            "name": f"{trader['name']} Paper Pool",
            "status": "active",
            "persona_id": pid,
            "risk_budget": 100000.0,
            # Note: persona pools on hosted dev never carry nav or cash directly!
        })
        capital_bindings.append({
            "id": f"cb-{pid}",
            "binding_id": f"cb-{pid}",
            "persona_id": pid,
            "capital_pool_id": pool_id,
            "status": "active",
            "validity": "active",
        })
        runtime_bindings.append({
            "id": bid,
            "binding_id": bid,
            "runtime_binding_id": bid,
            "runtime_id": rid,
            "persona_id": pid,
            "persona_capital_binding_id": f"cb-{pid}",
            "strategy_id": sid,
            "capital_pool_id": pool_id,
            "tenant_id": TENANT_ID,
            "deployment_stage": "paper",
            "deployment_mode": "paper",
            "status": runtime_status,
            "state": runtime_status,
            "activated_at": trader["started_at"],
            "created_at": trader["started_at"],
            "metadata": {
                "tenant_id": TENANT_ID,
                "paper_ledger_id": paper_ledger_id,
                "session_admission": {
                    "reason_code": "market_input_session_closed",
                },
            },
        })
        strategies[sid] = {
            "strategy_id": sid,
            "tenant_id": TENANT_ID,
            "name": f"{trader['name']} {trader['symbol']} Strategy",
            "market_scope": {"symbols": [f"{trader['symbol']}.TWSE"]},
        }

        obs_list = [
            _quarter_obs(
                trader,
                as_of="2026-11-20T05:30:00Z",
                pnl=trader["prior_pnl"],
                fill_count=max(1, trader["fill_count"] - 1),
                event_id=f"ev-{rid}-prior",
            ),
            _quarter_obs(
                trader,
                as_of=VALUATION_AS_OF,
                pnl=trader["pnl"],
                fill_count=trader["fill_count"],
                event_id=f"ev-{rid}-nov30",
            ),
        ]
        if include_today_valuation:
            today_as_of = "2026-12-01T05:30:00Z"
            today_pnl = round(trader["pnl"] + 50.0, 6)
            obs_list.append(
                _quarter_obs(
                    trader,
                    as_of=today_as_of,
                    pnl=today_pnl,
                    fill_count=trader["fill_count"],
                    event_id=f"ev-{rid}-dec01",
                )
            )
            latest_pnl = today_pnl
            latest_as_of = today_as_of
        else:
            latest_pnl = trader["pnl"]
            latest_as_of = VALUATION_AS_OF

        if include_post_close_mark_failure:
            obs_list.append({
                "schema_version": "quarter_equity.v1",
                "status": "unknown",
                "reason": "marks_unavailable",
                "runtime_id": rid,
                "binding_id": bid,
                "event_id": f"ev-{rid}-postclose",
                "as_of": "2026-12-01T06:00:00Z",
            })

        order_obs = (
            [
                {
                    "kind": "submission",
                    "runtime_id": rid,
                    "binding_id": bid,
                    "order_id": f"ord-{rid}-1",
                    "event_id": f"ev-ord-{rid}-1",
                    "as_of": "2026-11-25T02:00:00Z",
                    "quantity": float(trader["qty"]),
                },
                {
                    "kind": "fill",
                    "fill_id": f"fill-{rid}-1",
                    "runtime_id": rid,
                    "binding_id": bid,
                    "order_id": f"ord-{rid}-1",
                    "event_id": f"ev-fill-{rid}-1",
                    "as_of": "2026-11-25T02:00:05Z",
                    "quantity": float(trader["qty"]),
                },
            ]
            if include_fill_rate_obs
            else []
        )

        summary_rec: Dict[str, Any] = {
            "runtime_id": rid,
            "binding_id": bid,
            "runtime_binding_id": bid,
            "tenant_id": TENANT_ID,
            "deployment_stage": "paper",
            "collected_at": latest_as_of,
            "last_event_at": latest_as_of,
            "pnl": latest_pnl,
            "pnl_at": latest_as_of,
            "pnl_binding_id": bid,
            "pnl_period_start_at": trader["started_at"],
            "pnl_currency": "TWD",
            "pnl_definition": "fill_cash_ledger_mark_to_market",
            "initial_cash": trader["initial_cash"],
            "portfolio_value": round(trader["initial_cash"] + latest_pnl, 6),
            "ledger_cash": trader["cash"],
            "ledger_cash_fill_count": trader["fill_count"],
            "ledger_fill_count": trader["fill_count"],
            "executed_trade_count": trader["fill_count"],
            "total_trades": trader["fill_count"],
            "drawdown": 0.0,
            "drawdown_at": latest_as_of,
            "avg_slippage_bps": 0.0,
            "avg_slippage_bps_at": latest_as_of,
            "quarter_equity_observations": obs_list,
            "order_execution_observations": order_obs,
            "fill_rate_details": (
                {
                    "status": "known",
                    "numerator": float(trader["qty"]),
                    "denominator": float(trader["qty"]),
                    "basis": "filled_over_submitted_quantity",
                    "unit": "shares",
                    "window": {
                        "start_at": "2026-10-01T00:00:00Z",
                        "end_exclusive_at": "2027-01-01T00:00:00Z",
                        "as_of": "2026-11-25T02:00:05Z",
                    },
                }
                if include_fill_rate_obs
                else {"status": "unknown", "reason": "no_submitted_orders", "numerator": 0.0, "denominator": 0.0}
            ),
            "fill_rate": 1.0 if include_fill_rate_obs else None,
            "positions_source": "ledger_book",
            "ledger_book": {
                "account_facts": {
                    "realized_pnl": trader["realized_pnl"],
                    "total_costs": 0.0,
                },
            },
            "position_count": 1,
            "positions": [
                {
                    "symbol": f"{trader['symbol']}.TWSE",
                    "quantity": trader["qty"],
                    "average_price": trader["avg_price"],
                    "realized_pnl": trader["realized_pnl"],
                    "currency": "TWD",
                }
            ],
            "last_fill": {
                "symbol": f"{trader['symbol']}.TWSE",
                "currency": "TWD",
                "occurred_at": "2026-11-25T02:00:05Z",
            },
        }
        if include_post_close_mark_failure:
            summary_rec["_valuation_failure"] = {
                "code": "missing_market_marks",
                "status": "marks_unavailable",
                "symbols": [f"{trader['symbol']}.TWSE"],
            }
        telemetry_summaries.append(summary_rec)

    assert len(personas) == 173

    # 4. Exact 5 hosted open incidents
    incidents = [
        {
            "incident_id": "inc-drift-chengchuan",
            "title": "drift:runtime_state observed=degraded",
            "kind": "drift",
            "metric": "runtime_state",
            "observed": "degraded",
            "severity": "medium",
            "status": "open",
            "binding_id": CHENGCHUAN["binding_id"],
            "runtime_id": CHENGCHUAN["runtime_id"],
            "created_at": "2026-11-20T05:00:00Z",
        },
        {
            "incident_id": "inc-drift-qinghe",
            "title": "drift:runtime_state observed=degraded",
            "kind": "drift",
            "metric": "runtime_state",
            "observed": "degraded",
            "severity": "medium",
            "status": "open",
            "binding_id": QINGHE["binding_id"],
            "runtime_id": QINGHE["runtime_id"],
            "created_at": "2026-11-20T05:01:00Z",
        },
        {
            "incident_id": "inc-drift-hengyue",
            "title": "drift:runtime_state observed=degraded",
            "kind": "drift",
            "metric": "runtime_state",
            "observed": "degraded",
            "severity": "medium",
            "status": "open",
            "binding_id": HENGYUE["binding_id"],
            "runtime_id": HENGYUE["runtime_id"],
            "created_at": "2026-11-20T05:02:00Z",
        },
        {
            "incident_id": "inc-drift-stale-binding",
            "title": "drift:runtime_state observed=degraded",
            "kind": "drift",
            "metric": "runtime_state",
            "observed": "degraded",
            "severity": "medium",
            "status": "open",
            "binding_id": "rb-23c9d71a",
            "runtime_id": "rt-old-hengyue",
            "created_at": "2026-11-16T05:00:00Z",
        },
        {
            "incident_id": "infra-bff-cc9b3fe6cf4375dbcd753607",
            "title": "consultation-workflow-executor health check failed",
            "kind": "infrastructure",
            "component": "consultation-workflow-executor",
            "severity": "high",
            "status": "open",
            "created_at": "2026-11-18T00:00:00Z",
        },
    ]

    # 5. Daily cycle packets (read once per cockpit request via read_fleet_cycle_health)
    ooda_read_calls: List[int] = []
    ooda_packets = [
        {
            "packet_id": "pkt-hengyue-20261201",
            "tenant_id": TENANT_ID,
            "environment": "paper",
            "persona_ids": [HENGYUE["persona_id"]],
            "status": "closed",
            "updated_at": "2026-12-01T06:10:00Z",
            "producer": {"cron_run_at_ms": 1796105400000},
            "persona_cycle": {"phase": "terminal", "failure_reason": None, "harness_version": 2},
        },
        {
            "packet_id": "pkt-chengchuan-20261201",
            "tenant_id": TENANT_ID,
            "environment": "paper",
            "persona_ids": [CHENGCHUAN["persona_id"]],
            "status": "failed",
            "updated_at": "2026-12-01T06:12:00Z",
            "producer": {"cron_run_at_ms": 1796105520000},
            "persona_cycle": {"phase": "terminal", "failure_reason": "market_close_marks_delayed", "harness_version": 2},
        },
        # 青禾 has no packet -> unobserved
    ]

    class _FakeOodaPort:
        def get_surface_status(self) -> Dict[str, Any]:
            return {"status": "ok"}

        def list_ooda_packets(self) -> List[Dict[str, Any]]:
            ooda_read_calls.append(1)
            return copy.deepcopy(ooda_packets)

    store.ooda_management = SimpleNamespace(ooda=_FakeOodaPort())
    store._ooda_read_calls = ooda_read_calls

    # 6. Journey reader for latest decision outcomes
    journey_by_binding = {
        HENGYUE["binding_id"]: JourneyProjection(
            "tj-hengyue-latest",
            TENANT_ID,
            "paper",
            [{
                "event_id": "ev-tj-h",
                "source_event_id": "src-ev-h",
                "occurred_at": "2026-11-28T03:00:00Z",
                "stage": "fill",
                "stage_status": "filled",
                "side": "buy",
                "symbol": "0050.TWSE",
                "submitted_to_broker": True,
                "requested_quantity": 50,
            }],
            {
                "status": "filled",
                "side": "buy",
                "quantity": 50,
                "symbol": "0050.TWSE",
                "stages": {"fill": {"status": "filled"}},
                "identifiers": {
                    "runtime_id": [HENGYUE["runtime_id"]],
                    "binding_id": [HENGYUE["binding_id"]],
                    "persona_id": [HENGYUE["persona_id"]],
                },
                "updated_at": "2026-11-28T03:00:00Z",
            },
        ),
        CHENGCHUAN["binding_id"]: JourneyProjection(
            "tj-chengchuan-latest",
            TENANT_ID,
            "paper",
            [{
                "event_id": "ev-tj-c",
                "source_event_id": "src-ev-c",
                "occurred_at": "2026-11-29T03:15:00Z",
                "stage": "risk_evaluation",
                "stage_status": "rejected",
                "side": "buy",
                "reason_code": "insufficient_cash",
                "symbol": "2317.TWSE",
                "submitted_to_broker": False,
                "requested_quantity": 452,
                "reason_detail": {
                    "required": 100034.34,
                    "available": 90212.5,
                    "currency": "TWD",
                    "requested_quantity": 452,
                },
            }],
            {
                "status": "failed",
                "side": "buy",
                "quantity": 452,
                "symbol": "2317.TWSE",
                "stages": {"risk_evaluation": {"status": "rejected"}},
                "identifiers": {
                    "runtime_id": [CHENGCHUAN["runtime_id"]],
                    "binding_id": [CHENGCHUAN["binding_id"]],
                    "persona_id": [CHENGCHUAN["persona_id"]],
                },
                "updated_at": "2026-11-29T03:15:00Z",
            },
        ),
    }

    class _FakeJourneyReader:
        def page_journeys(self, *, tenant_id: str, environment: str, filters: Dict[str, Any], page_size: int = 1, sort: str = "updated_at_desc"):
            bid = filters.get("binding_id")
            proj = journey_by_binding.get(bid)
            return SimpleNamespace(items=[proj] if proj is not None else [])

    tel_by_rid = {rec["runtime_id"]: rec for rec in telemetry_summaries}
    store.list_personas = lambda *a, **kw: copy.deepcopy(personas)
    store.get_persona = lambda pid: copy.deepcopy(next((p for p in personas if p["persona_id"] == pid), None))
    store.list_capital_pools = lambda *a, **kw: copy.deepcopy(capital_pools)
    store.list_bindings = lambda *a, **kw: copy.deepcopy(capital_bindings)
    store.list_deployment_plans = lambda *a, **kw: []
    store.list_runtime_bindings = lambda *a, **kw: copy.deepcopy(runtime_bindings)
    store.list_telemetry_summaries = lambda *a, **kw: copy.deepcopy(telemetry_summaries)
    store.get_telemetry_summary = lambda rid: copy.deepcopy(tel_by_rid.get(rid))
    # Intentionally empty paper runtime monitoring sessions (hosted dev condition!)
    store.list_paper_runtime_monitoring_sessions = lambda *a, **kw: []
    store.get_paper_runtime_monitoring_session = lambda *a, **kw: None
    store.list_authoritative_paper_runtime_monitoring_sessions = lambda *a, **kw: []
    store.get_sessions_for_persona = lambda *a, **kw: []
    store.list_sessions_for_persona = lambda *a, **kw: []
    store.list_persona_league = lambda *a, **kw: []
    store.get_persona_allowed_actions = lambda *a, **kw: {}
    store.get_strategy_spec_detail = lambda sid, **kw: copy.deepcopy(strategies.get(sid))
    store.list_incidents = lambda *a, **kw: copy.deepcopy(incidents)
    store.list_incident_alerts = lambda *a, **kw: copy.deepcopy(incidents)
    store.list_approval_queue_items = lambda *a, **kw: []
    store.list_governance_review_queue_items = lambda *a, **kw: []
    store.get_kill_switch_status = lambda: {"status": "armed", "safe_mode_status": "off", "active": False}
    store.get_rollbacks = lambda *a, **kw: []
    store.read_evidence_refs = lambda **kw: []
    store.trade_journey_projection_reader = lambda: _FakeJourneyReader()
    store.get_downstream_health_probes = lambda: {
        "consultation-workflow-executor": SimpleNamespace(
            ok=infra_component_healthy,
            consecutive_failures=0 if infra_component_healthy else 3,
        )
    }
    store.dataset_source = lambda ds: "service_store"
    return store


def _build_client(monkeypatch: pytest.MonkeyPatch, store: Any, *, snapshot_at: str = AFTER_CLOSE_SNAP) -> TestClient:
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    prov_store = MemoryPersonaProvisioningStore()
    monkeypatch.setattr(personas_service, "_PERSONA_PROVISIONING_STORE", prov_store)
    monkeypatch.setattr(personas_service, "_persona_provisioning_store", lambda: prov_store)
    personas_service._pm12_league_rows_cache_clear()
    cockpit_snapshots.clear()

    write_owner = SimpleNamespace()
    ranking_write_owner = SimpleNamespace(
        record_ranking_snapshot=lambda *a, **kw: None,
        get_ranking_snapshot=lambda *a, **kw: None,
        list_ranking_snapshots=lambda *a, **kw: [],
    )
    command_store = SimpleNamespace(_get_all_commands=lambda: [])
    persona_svc = personas_service.PersonaService(
        read_store=store,
        write_owner=write_owner,
        ranking_write_owner=ranking_write_owner,
        command_store=command_store,
        provisioning_store=prov_store,
        utc_now_fn=lambda: snapshot_at,
    )
    mgmt_svc = ManagementService(read_store=store, utc_now=lambda: snapshot_at)

    app = FastAPI()
    app.add_middleware(OwnerReadContextMiddleware)
    app.include_router(
        create_management_router(
            read_surface=store,
            service=mgmt_svc,
            extract_identity=auth_policy.extract_identity,
            require_read_role=auth_policy.require_read_role,
            tenant_payload_fn=auth_policy.bff_me_tenant_payload,
            utc_now=lambda: snapshot_at,
        )
    )
    app.include_router(
        build_ranking_router(
            PersonaRouteContext(
                service=persona_svc,
                read_store=store,
                command_store=command_store,
                ranking_write_owner=ranking_write_owner,
                write_owner=write_owner,
                extract_identity=auth_policy.extract_identity,
                require_read_role=auth_policy.require_read_role,
                require_operator_role=auth_policy.require_operator_role,
                bff_error=auth_policy.bff_error,
                utc_now=lambda: snapshot_at,
                page_slice=personas_service._page_slice,
                snapshot_meta=personas_service._snapshot_meta,
                dataset_surface_status=persona_svc._dataset_surface_status,
                read_surface_meta=lambda surface, endpoint, snapshot_at=None: {
                    "snapshot_at": snapshot_at or AFTER_CLOSE_SNAP,
                    "surfaces": {surface: {"status": "ok", "source": "service_store"}},
                },
                raise_if_read_surface_unavailable=lambda *a, **kw: None,
                resolve_final_idempotency_key=lambda *a, **kw: "idem-test",
                reject_body_idempotency_key=lambda *a, **kw: None,
            )
        )
    )
    app.include_router(
        create_capital_router(
            read_surface=store,
            extract_identity=auth_policy.extract_identity,
            require_read_role=auth_policy.require_read_role,
            require_operator_role=auth_policy.require_operator_role,
            utc_now=lambda: snapshot_at,
            bff_error=auth_policy.bff_error,
        )
    )
    return TestClient(app)


def test_trading_scope_admits_exact_three_personas_across_all_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _build_hosted_dev_store()
    client = _build_client(monkeypatch, store)
    expected_ids = {t["persona_id"] for t in TRADERS}

    league_resp = client.get("/bff/management/persona-league/rankings?criteria=overall&limit=200", headers=OPERATOR_HEADERS)
    assert league_resp.status_code == 200, league_resp.text
    league_items = league_resp.json()["data"]["items"][0]["items"]
    assert {item["persona_id"] for item in league_items} == expected_ids
    assert len(league_items) == 3

    quarterly_resp = client.get("/bff/management/quarterly-ranking?quarter=2026-Q4&page_size=200", headers=OPERATOR_HEADERS)
    assert quarterly_resp.status_code == 200, quarterly_resp.text
    quarterly_items = quarterly_resp.json()["data"]["items"]
    assert {item["persona_id"] for item in quarterly_items} == expected_ids
    assert len(quarterly_items) == 3

    pb_resp = client.get("/bff/management/portfolio-book", headers=OPERATOR_HEADERS)
    assert pb_resp.status_code == 200, pb_resp.text
    pb_data = pb_resp.json()["data"]
    assert {row["persona_id"] for row in pb_data["persona_breakdown"]} == expected_ids
    assert len(pb_data["persona_breakdown"]) == 3

    pulse_resp = client.get("/bff/management/trading-pulse", headers=OPERATOR_HEADERS)
    assert pulse_resp.status_code == 200, pulse_resp.text
    pulse_rows = pulse_resp.json()["data"]["runtime_rows"]
    assert {row["persona_id"] for row in pulse_rows} == expected_ids
    assert len(pulse_rows) == 3

    # First page of persona-league puts the 3 trading personas at the top instead of retired probes
    table_resp = client.get("/bff/management/persona-league?page_size=20", headers=OPERATOR_HEADERS)
    assert table_resp.status_code == 200, table_resp.text
    first_three = table_resp.json()["data"]["items"][:3]
    assert {item["persona_id"] for item in first_three} == expected_ids
    assert all(item["paper_ledger_id"] is not None for item in first_three)


def test_unified_ranking_order_missing_monitoring_and_evaluator_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _build_hosted_dev_store(include_post_close_mark_failure=True, include_fill_rate_obs=True)
    client = _build_client(monkeypatch, store)
    expected_order = [HENGYUE["persona_id"], CHENGCHUAN["persona_id"], QINGHE["persona_id"]]

    league_items = client.get(
        "/bff/management/persona-league/rankings?criteria=overall&limit=20", headers=OPERATOR_HEADERS
    ).json()["data"]["items"][0]["items"]
    quarterly_items = client.get(
        "/bff/management/quarterly-ranking?quarter=2026-Q4&page_size=20", headers=OPERATOR_HEADERS
    ).json()["data"]["items"]
    pulse_rankings = client.get(
        "/bff/management/trading-pulse", headers=OPERATOR_HEADERS
    ).json()["data"]["rankings"]

    # Exact same order and 1-2-3 ranks across all three routes despite missing paper_runtime_monitoring
    assert [i["persona_id"] for i in league_items] == expected_order
    assert [i["rank"] for i in league_items] == [1, 2, 3]
    assert [i["persona_id"] for i in quarterly_items] == expected_order
    assert [i["rank"] for i in quarterly_items] == [1, 2, 3]
    assert [i["persona_id"] for i in pulse_rankings] == expected_order
    assert [i["rank"] for i in pulse_rankings] == [1, 2, 3]
    assert all(i["ranking_eligible"] is True for i in pulse_rankings)

    # Missing runtime monitoring coverage stays visible as row health on all three routes
    for row in pulse_rankings:
        assert row["row_health_status"] == "degraded"
        assert "paper_runtime_monitoring" in row["row_health_degraded_checks"]
        assert row["currency"] == "TWD"
        assert row["as_of"] == VALUATION_AS_OF
        assert row["return"] == pytest.approx(row["pnl"] / 100000.0)
        assert row["fill_count"] in {1, 3}

    for row in league_items:
        assert row["eligible"] is True
        assert row["row_health_status"] == "degraded"
        assert "paper_runtime_monitoring" in row["row_health_degraded_checks"]
        assert row["currency"] == "TWD"
        assert row["as_of"] == VALUATION_AS_OF
        assert row["paper_ledger_id"] == f"paper-ledger-{row['persona_id']}"
        assert row["return"] == pytest.approx(row["pnl"] / 100000.0)

    # Evaluator-required fields on quarterly-ranking
    for row in quarterly_items:
        assert row["stage"] == "paper_running"
        assert row["eligible"] is True
        assert row["telemetry_resolution"] == "fresh"
        assert row["source_confidence"] == "formal"
        assert len(row["evidence_refs"]) >= 1
        assert row["score"] is not None
        assert row["components"]["risk_score"] is not None
        assert row["components"]["execution_score"] is not None
        assert row["components"]["activity_score"] is not None
        assert row["partial_period"] is True
        assert row["partial_period_start_at"] == "2026-11-20T05:30:00Z"
        assert row["partial_period_date"] == "2026-11-20"
        assert row["currency"] == "TWD"
        assert row["as_of"] == VALUATION_AS_OF


def test_quarterly_ranking_formula_exclusion_names_rule_with_numbers(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _build_hosted_dev_store(include_fill_rate_obs=False)
    client = _build_client(monkeypatch, store)

    resp = client.get("/bff/management/quarterly-ranking?quarter=2026-Q4&page_size=20", headers=OPERATOR_HEADERS)
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["formula"]["formula_version"] == "pm12-return-on-capital-v2"
    assert data["formula"]["weights"] == {"pnl": 0.35, "risk": 0.25, "execution": 0.25, "activity": 0.15}
    for row in data["items"]:
        # BFF-QUARTERLY-RANK-LEDGER-GAPS-20261203: unknown fill rate on a valued
        # paper ledger is a visible reason code with its numbers, not an exclusion.
        assert row["eligible"] is True
        assert "unknown_fill_rate" not in row["exclusion_codes"]
        assert "unknown_fill_rate" in row["row_reason_codes"]
        detail = next(d for d in row["row_reason_details"] if d["code"] == "unknown_fill_rate")
        assert detail["numbers"]["reason"] == "no_submitted_orders"
        assert detail["numbers"]["denominator"] is None
        assert detail["numbers"]["fill_count"] in {1, 3}


def test_portfolio_book_trading_scope_totals_counts_and_null_reasons(monkeypatch: pytest.MonkeyPatch) -> None:
    # Case 1: After close without today's valuation -> pnlToday must be null with reason code, never 0
    store = _build_hosted_dev_store(include_today_valuation=False)
    client = _build_client(monkeypatch, store, snapshot_at=AFTER_CLOSE_SNAP)
    pb = client.get("/bff/management/portfolio-book", headers=OPERATOR_HEADERS).json()["data"]

    expected_nav = round(100843.08 + 100436.05 + 100124.09, 6)
    expected_cash = round(80048.0 + 90212.5 + 86650.0, 6)
    expected_exposure = round(expected_nav - expected_cash, 6)
    expected_pnl = round(843.08 + 436.05 + 124.09, 6)

    assert pb["totalNav"] == pytest.approx(expected_nav)
    assert pb["totalCash"] == pytest.approx(expected_cash)
    assert pb["grossExposure"] == pytest.approx(expected_exposure)
    assert pb["unrealizedPnl"] == pytest.approx(expected_pnl)
    assert pb["total_pnl"] == pytest.approx(expected_pnl)
    assert pb["currency"] == "TWD"
    assert pb["as_of"] == VALUATION_AS_OF
    assert pb["pnlToday"] is None
    assert pb["unavailable_reasons"]["pnlToday"] == "no_current_session_valuation"

    summary = pb["summary"]
    assert pb["activeCapitalPools"] == 3
    assert summary["active_capital_pools"] == 3
    assert summary["runtime_count"] == 3
    assert summary["paper_runtime_count"] == 3
    # All-population counts preserved under separate names
    assert summary["all_population_active_capital_pools"] == 5
    assert summary["all_population_runtime_count"] == 174  # 169 probes + 1 servant + 1 retired hengyue + 3 active

    # Case 2: With today's valuation -> pnlToday equals sum(today - prior_before_taipei_session)
    store_today = _build_hosted_dev_store(include_today_valuation=True)
    client_today = _build_client(monkeypatch, store_today, snapshot_at=AFTER_CLOSE_SNAP)
    pb_today = client_today.get("/bff/management/portfolio-book", headers=OPERATOR_HEADERS).json()["data"]
    assert pb_today["pnlToday"] == pytest.approx(150.0)
    assert pb_today["as_of"] == "2026-12-01T05:30:00Z"


def test_cockpit_today_attention_and_runtime_session_semantics(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Outside Taiwan session (14:44 Taipei) with 3 paused trading runtimes -> expected (ok)
    store = _build_hosted_dev_store(infra_component_healthy=True, runtime_status="paused")
    client = _build_client(monkeypatch, store, snapshot_at=AFTER_CLOSE_SNAP)
    resp = client.get("/bff/management/cockpit", headers=OPERATOR_HEADERS)
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]

    # Criterion 7: today section + at most one cycle-health owner read
    assert len(store._ooda_read_calls) == 1
    today_by_pid = {item["persona_id"]: item for item in data["today"]["items"]}
    assert set(today_by_pid) == {t["persona_id"] for t in TRADERS}
    assert today_by_pid[HENGYUE["persona_id"]]["daily_cycle"]["status"] == "completed"
    assert today_by_pid[HENGYUE["persona_id"]]["daily_cycle"]["updated_at"] == "2026-12-01T06:10:00Z"
    assert today_by_pid[CHENGCHUAN["persona_id"]]["daily_cycle"]["status"] == "failed"
    assert today_by_pid[CHENGCHUAN["persona_id"]]["daily_cycle"]["failure_reason"] == "market_close_marks_delayed"
    assert today_by_pid[QINGHE["persona_id"]]["daily_cycle"]["status"] == "unobserved"

    # Latest decision outcome fields
    cc_dec = today_by_pid[CHENGCHUAN["persona_id"]]["latest_decision"]
    assert cc_dec["action"] == "buy"
    assert cc_dec["quantity"] == 452
    assert cc_dec["reason"] == "insufficient_cash"
    assert cc_dec["occurred_at"] == "2026-11-29T03:15:00Z"
    assert cc_dec["status"] == "failed"

    # Criterion 8: single deduplicated attention list with persona resolution, own severity, and staleness
    attention = data["attention"]
    assert attention["summary"]["read_only"] is True
    assert attention["summary"]["total_count"] == 5
    assert attention["summary"]["active_count"] == 3
    assert attention["summary"]["stale_count"] == 2
    by_id = {item["incident_id"]: item for item in attention["items"]}
    assert by_id["inc-drift-chengchuan"]["persona_name"] == "澄川"
    assert by_id["inc-drift-chengchuan"]["severity"] == "medium"
    assert by_id["inc-drift-chengchuan"]["opened_at"] == "2026-11-20T05:00:00Z"
    assert by_id["inc-drift-chengchuan"]["attention_state"] == "active"
    assert "澄川" in by_id["inc-drift-chengchuan"]["what_happened"]
    assert by_id["inc-drift-stale-binding"]["persona_name"] == "衡岳"
    assert by_id["inc-drift-stale-binding"]["attention_state"] == "stale"
    assert by_id["inc-drift-stale-binding"]["stale_reason"] == "binding_not_current_trading_binding"
    assert by_id["infra-bff-cc9b3fe6cf4375dbcd753607"]["attention_state"] == "stale"
    assert by_id["infra-bff-cc9b3fe6cf4375dbcd753607"]["stale_reason"] == "component_currently_healthy"

    # Operator home inside cockpit does not double-count Alerts + Incidents
    card_ids = [c["card_id"] for c in data["operator_home"]["cards"]]
    assert "attention" in card_ids
    assert "alerts" not in card_ids
    assert "incidents" not in card_ids

    # Criterion 9: paused outside Taiwan session reads as expected (ok), counting trading runtimes only
    rt_group = next(g for g in data["runtime_health"]["groups"] if g["group_id"] == "runtime")
    assert rt_group["status"] == "ok"
    assert rt_group["details"]["total_runtimes"] == 3
    assert rt_group["details"]["paused_runtimes"] == 3
    assert rt_group["details"]["expected_state"] == "paused_outside_session"
    assert data["system_health"]["trading_runtimes_total"] == 3
    assert data["system_health"]["status"] == "ok"

    # 2. Inside Taiwan session (10:00 Taipei) with 0 of 3 running -> attention (degraded, not ok)
    store_in = _build_hosted_dev_store(infra_component_healthy=True, runtime_status="paused")
    client_in = _build_client(monkeypatch, store_in, snapshot_at=IN_SESSION_SNAP)
    data_in = client_in.get("/bff/management/cockpit", headers=OPERATOR_HEADERS).json()["data"]
    rt_group_in = next(g for g in data_in["runtime_health"]["groups"] if g["group_id"] == "runtime")
    assert rt_group_in["status"] == "degraded"
    assert rt_group_in["details"]["attention_required"] is True
    assert rt_group_in["details"]["session_state"] == "in_session"
    assert data_in["system_health"]["status"] == "degraded"
    assert any(item["id"] == "runtime-session-zero-running" for item in data_in["attention"]["active_items"])


def test_cockpit_names_incomplete_sections_when_not_completed() -> None:
    svc = ManagementService(read_store=create_in_memory_read_surface_ports(), utc_now=lambda: AFTER_CLOSE_SNAP)
    composed = svc.compose_management_cockpit_sections(
        {"runtime_health": {"groups": [], "meta": {"surfaces": {"health_status": {"status": "ok"}}}}},
        snapshot_at=AFTER_CLOSE_SNAP,
        incomplete_reason="read_timeout",
    )
    incomplete = composed["data"]["incomplete_sections"]
    assert "today" in incomplete
    assert "attention" in incomplete
    assert "trading_pulse" in incomplete
    assert composed["meta"]["incomplete_sections"] == incomplete


def test_real_routes_exclude_incomplete_and_unlinked_bindings_even_with_paper_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC1 fail-closed proof: real routes never admit personas from paper metadata alone
    when runtime bindings are unlinked (no tenant/persona identity) or incomplete."""
    # 1. Nonempty runtime_bindings with no tenant_id/persona_id + persona declaring paper metadata
    # must return 0 admitted rows on both ranking routes (no metadata fallback).
    unlinked_store = create_in_memory_read_surface_ports()
    unlinked_personas = [
        {
            "id": "persona-paper-meta-only",
            "persona_id": "persona-paper-meta-only",
            "name": "Metadata Paper Only",
            "tenant_id": TENANT_ID,
            "lifecycle_state": "active",
            "owner_lifecycle_state": "active",
            "status": "active",
            "metadata": {
                "tenant_id": TENANT_ID,
                "deployment_stage": "paper",
                "capital_mode": "paper",
                "persona_class": "trading",
            },
        }
    ]
    unlinked_runtimes = [
        {
            "id": "runtime-unlinked-001",
            "runtime_id": "runtime-unlinked-001",
            "deployment_stage": "paper",
            "deployment_mode": "paper",
            "status": "active",
        }
    ]
    unlinked_store.list_personas = lambda *a, **kw: copy.deepcopy(unlinked_personas)
    unlinked_store.get_persona = lambda pid, *a, **kw: next(
        (copy.deepcopy(p) for p in unlinked_personas if p["id"] == pid), None
    )
    unlinked_store.list_runtime_bindings = lambda *a, **kw: copy.deepcopy(unlinked_runtimes)
    unlinked_store.list_bindings = lambda *a, **kw: []
    unlinked_store.list_capital_pools = lambda *a, **kw: []
    unlinked_store.list_deployment_plans = lambda *a, **kw: []
    unlinked_store.list_telemetry_summaries = lambda *a, **kw: []
    unlinked_store.get_telemetry_summary = lambda *a, **kw: None
    unlinked_store.list_incidents = lambda *a, **kw: []
    unlinked_store.list_evolution_decisions = lambda *a, **kw: []
    unlinked_store.list_persona_league = lambda *a, **kw: []
    unlinked_store.list_strategies = lambda *a, **kw: []

    unlinked_client = _build_client(monkeypatch, unlinked_store)
    q_unlinked = unlinked_client.get(
        "/bff/management/quarterly-ranking?quarter=2026-Q4", headers=OPERATOR_HEADERS
    )
    l_unlinked = unlinked_client.get(
        "/bff/management/persona-league/rankings?criteria=overall&limit=200",
        headers=OPERATOR_HEADERS,
    )
    assert q_unlinked.status_code == 200, q_unlinked.text
    assert l_unlinked.status_code == 200, l_unlinked.text
    assert q_unlinked.json()["data"]["items"] == []
    assert l_unlinked.json()["data"]["items"][0]["items"] == []

    # 2. Hosted-shape tenant-bound store with extra paper-metadata persona whose bindings are
    # incomplete/unlinked (missing persona_id, missing tenant_id, foreign tenant, non-trading
    # stage, or failed status) must exclude that persona on all three routes.
    store = _build_hosted_dev_store()
    extra_pid = "persona-paper-incomplete-binding"
    personas = store.list_personas()
    personas.append(
        {
            "id": extra_pid,
            "persona_id": extra_pid,
            "name": "Incomplete Binding Paper",
            "tenant_id": TENANT_ID,
            "lifecycle_state": "paper_owner",
            "owner_lifecycle_state": "paper_owner",
            "status": "active",
            "metadata": {
                "tenant_id": TENANT_ID,
                "deployment_stage": "paper",
                "capital_mode": "paper",
                "persona_class": "trading",
            },
        }
    )
    rbs = store.list_runtime_bindings()
    rbs.extend(
        [
            {
                "id": "rb-incomplete-no-persona",
                "binding_id": "rb-incomplete-no-persona",
                "runtime_id": "rt-incomplete-no-persona",
                "tenant_id": TENANT_ID,
                "deployment_stage": "paper",
                "status": "active",
                "metadata": {"tenant_id": TENANT_ID},
            },
            {
                "id": "rb-incomplete-no-tenant",
                "binding_id": "rb-incomplete-no-tenant",
                "runtime_id": "rt-incomplete-no-tenant",
                "persona_id": extra_pid,
                "deployment_stage": "paper",
                "status": "active",
            },
            {
                "id": "rb-incomplete-foreign-tenant",
                "binding_id": "rb-incomplete-foreign-tenant",
                "runtime_id": "rt-incomplete-foreign-tenant",
                "persona_id": extra_pid,
                "tenant_id": "other-tenant",
                "deployment_stage": "paper",
                "status": "active",
                "metadata": {"tenant_id": "other-tenant"},
            },
            {
                "id": "rb-incomplete-non-trading-stage",
                "binding_id": "rb-incomplete-non-trading-stage",
                "runtime_id": "rt-incomplete-non-trading-stage",
                "persona_id": extra_pid,
                "tenant_id": TENANT_ID,
                "deployment_stage": "none",
                "status": "active",
                "metadata": {"tenant_id": TENANT_ID},
            },
            {
                "id": "rb-incomplete-failed",
                "binding_id": "rb-incomplete-failed",
                "runtime_id": "rt-incomplete-failed",
                "persona_id": extra_pid,
                "tenant_id": TENANT_ID,
                "deployment_stage": "paper",
                "status": "failed",
                "metadata": {"tenant_id": TENANT_ID},
            },
        ]
    )
    store.list_personas = lambda *a, **kw: copy.deepcopy(personas)
    store.list_runtime_bindings = lambda *a, **kw: copy.deepcopy(rbs)

    client = _build_client(monkeypatch, store)
    expected_ids = {t["persona_id"] for t in TRADERS}

    q_resp = client.get("/bff/management/quarterly-ranking?quarter=2026-Q4", headers=OPERATOR_HEADERS)
    l_resp = client.get(
        "/bff/management/persona-league/rankings?criteria=overall&limit=200",
        headers=OPERATOR_HEADERS,
    )
    pb_resp = client.get("/bff/management/portfolio-book", headers=OPERATOR_HEADERS)
    assert q_resp.status_code == 200, q_resp.text
    assert l_resp.status_code == 200, l_resp.text
    assert pb_resp.status_code == 200, pb_resp.text

    assert {item["persona_id"] for item in q_resp.json()["data"]["items"]} == expected_ids
    assert {item["persona_id"] for item in l_resp.json()["data"]["items"][0]["items"]} == expected_ids
    pb_data = pb_resp.json()["data"]
    assert {item["persona_id"] for item in pb_data["persona_breakdown"]} == expected_ids
    assert pb_data["summary"]["trading_persona_count"] == 3

    # 3. Hosted-shape store where all trading bindings are retired must stay fail-closed (0 items).
    retired_store = _build_hosted_dev_store()
    retired_rbs = [
        {**rb, "status": "retired", "retired_at": "2026-12-01T00:00:00Z"}
        for rb in retired_store.list_runtime_bindings()
    ]
    retired_store.list_runtime_bindings = lambda *a, **kw: copy.deepcopy(retired_rbs)
    retired_client = _build_client(monkeypatch, retired_store)
    q_retired = retired_client.get(
        "/bff/management/quarterly-ranking?quarter=2026-Q4", headers=OPERATOR_HEADERS
    )
    l_retired = retired_client.get(
        "/bff/management/persona-league/rankings?criteria=overall&limit=200",
        headers=OPERATOR_HEADERS,
    )
    assert q_retired.status_code == 200, q_retired.text
    assert l_retired.status_code == 200, l_retired.text
    assert q_retired.json()["data"]["items"] == []
    assert l_retired.json()["data"]["items"][0]["items"] == []


def _make_decision_journey_projection(
    trader: Dict[str, Any],
    *,
    journey_id: str,
    side: Optional[str],
    quantity: Optional[int],
    stage_status: str = "pending_settlement",
    snapshot_status: str = "open",
    decision_status: Optional[str] = "pending_settlement",
    occurred_at: str = "2026-12-07T06:59:00Z",
    extra_reason_detail: Optional[Dict[str, Any]] = None,
    stage: str = "trade_decision",
    submitted_to_broker: Optional[bool] = None,
) -> JourneyProjection:
    symbol = f"{trader['symbol']}.TWSE"
    reason_detail: Dict[str, Any] = {
        "decision_day": "2026-12-07",
        "target_day": "2026-12-08",
        "expires_at": "2026-12-09T08:55:00+08:00",
    }
    if extra_reason_detail:
        reason_detail.update(extra_reason_detail)
    event: Dict[str, Any] = {
        "event_id": f"ev-{journey_id}",
        "source_event_id": f"src-{journey_id}",
        "occurred_at": occurred_at,
        "stage": stage,
        "stage_status": stage_status,
        "event_type": stage,
        "symbol": symbol,
        "reason_detail": reason_detail,
    }
    if decision_status is not None:
        event["decision_status"] = decision_status
    if side is not None:
        event["side"] = side
    if quantity is not None:
        event["quantity"] = quantity
        if stage == "fill":
            event["requested_quantity"] = quantity
    if submitted_to_broker is not None:
        event["submitted_to_broker"] = submitted_to_broker
    snapshot: Dict[str, Any] = {
        "status": snapshot_status,
        "current_stage": stage,
        "symbol": symbol,
        "stages": {
            stage: {
                "status": stage_status,
                "updated_at": occurred_at,
            }
        },
        "identifiers": {
            "runtime_id": [trader["runtime_id"]],
            "binding_id": [trader["binding_id"]],
            "persona_id": [trader["persona_id"]],
        },
        "created_at": "2026-12-07T06:59:00Z",
        "updated_at": occurred_at,
    }
    if side is not None and stage == "fill":
        snapshot["side"] = side
    if quantity is not None and stage == "fill":
        snapshot["quantity"] = quantity
    return JourneyProjection(journey_id, TENANT_ID, "paper", [event], snapshot)


def test_pulse_latest_outcome_reports_hold_from_decision_action_and_preserves_other_actions() -> None:
    """BFF-COCKPIT-TODAY-HOLD-DECISION-20261207: _pulse_latest_outcome reads
    outcome.reason_detail.decision_action after existing side/action fields."""
    from services.control_plane.bff.management_read_models.service import _pulse_latest_outcome
    from services.control_plane.bff.trade_journeys import _list_row, _parse_iso

    snap = "2026-12-07T19:57:00Z"
    binding_for = lambda trader: {
        "id": trader["binding_id"],
        "binding_id": trader["binding_id"],
        "runtime_binding_id": trader["binding_id"],
        "runtime_id": trader["runtime_id"],
        "persona_id": trader["persona_id"],
        "tenant_id": TENANT_ID,
        "deployment_stage": "paper",
        "deployment_mode": "paper",
    }

    class _SingleProjectionReader:
        def __init__(self, projection: JourneyProjection) -> None:
            self._projection = projection

        def page_journeys(self, **_kwargs: Any) -> Any:
            return SimpleNamespace(items=[self._projection])

    # 1. Hosted 2026-12-07 pending_settlement hold journey shape (tj_fd6cc9ff-63e1-5da7-bacd-735ee50764dd)
    hold_pending = _make_decision_journey_projection(
        HENGYUE,
        journey_id="tj_fd6cc9ff-63e1-5da7-bacd-735ee50764dd",
        side="hold",
        quantity=1,
        stage_status="pending_settlement",
        snapshot_status="open",
        decision_status="pending_settlement",
    )
    list_row = _list_row(hold_pending, now=_parse_iso(snap))
    assert list_row["side"] is None
    assert list_row["outcome"]["kind"] == "open"
    assert list_row["outcome"]["reason_code"] == "pending_settlement"
    assert list_row["outcome"]["reason_detail"]["decision_action"] == "hold"
    assert list_row["outcome"]["reason_detail"]["target_day"] == "2026-12-08"
    assert list_row["outcome"]["reason_detail"]["expires_at"] == "2026-12-09T08:55:00+08:00"
    assert "source_event_id" not in list_row["outcome"]

    pending_out = _pulse_latest_outcome(_SingleProjectionReader(hold_pending), binding_for(HENGYUE), snap)
    assert pending_out == {
        "status": "available",
        "occurred_at": "2026-12-07T06:59:00Z",
        "journey_id": "tj_fd6cc9ff-63e1-5da7-bacd-735ee50764dd",
        "symbol": "0050.TWSE",
        "action": "hold",
        "quantity": 1,
        "decision_status": "open",
        "reason": "pending_settlement",
        "reason_code": "pending_settlement",
        "source_event_id": None,
        "submitted_to_broker": None,
        "requested_quantity": 1,
        "required": None,
        "available": None,
        "currency": None,
        "focus_stage": "trade_decision",
    }

    # 2. Expired hold journey with reason target_session_not_reconciled_by_expiry
    expired_snap = "2026-12-09T02:00:00Z"
    hold_expired = _make_decision_journey_projection(
        CHENGCHUAN,
        journey_id="tj_ca533f3f-b2a8-57e9-bd4f-f2c4b0aa732f",
        side="hold",
        quantity=1,
        stage_status="expired",
        snapshot_status="expired",
        decision_status="expired_no_price",
        occurred_at="2026-12-09T00:55:21Z",
        extra_reason_detail={"expired_at": "2026-12-09T08:55:21+08:00"},
    )
    expired_row = _list_row(hold_expired, now=_parse_iso(expired_snap))
    assert expired_row["side"] is None
    assert expired_row["outcome"]["kind"] == "expired"
    assert expired_row["outcome"]["reason_code"] == "target_session_not_reconciled_by_expiry"
    assert expired_row["outcome"]["reason_detail"]["decision_action"] == "hold"
    assert "source_event_id" not in expired_row["outcome"]

    expired_out = _pulse_latest_outcome(_SingleProjectionReader(hold_expired), binding_for(CHENGCHUAN), expired_snap)
    assert expired_out == {
        "status": "available",
        "occurred_at": "2026-12-09T00:55:21Z",
        "journey_id": "tj_ca533f3f-b2a8-57e9-bd4f-f2c4b0aa732f",
        "symbol": "2317.TWSE",
        "action": "hold",
        "quantity": 1,
        "decision_status": "expired",
        "reason": "target_session_not_reconciled_by_expiry",
        "reason_code": "target_session_not_reconciled_by_expiry",
        "source_event_id": None,
        "submitted_to_broker": None,
        "requested_quantity": 1,
        "required": None,
        "available": None,
        "currency": None,
        "focus_stage": "trade_decision",
    }

    # 3. Buy and sell journeys keep exactly the action they report today (pending_settlement and filled)
    buy_pending = _make_decision_journey_projection(
        HENGYUE,
        journey_id="tj-buy-pending",
        side="buy",
        quantity=46,
        stage_status="pending_settlement",
        snapshot_status="open",
        decision_status="pending_settlement",
    )
    buy_out = _pulse_latest_outcome(_SingleProjectionReader(buy_pending), binding_for(HENGYUE), snap)
    assert buy_out["action"] == "buy"
    assert buy_out["quantity"] == 46
    assert buy_out["reason_code"] == "pending_settlement"

    buy_filled = _make_decision_journey_projection(
        HENGYUE,
        journey_id="tj-buy-filled",
        side="buy",
        quantity=50,
        stage="fill",
        stage_status="filled",
        snapshot_status="filled",
        decision_status=None,
        submitted_to_broker=True,
    )
    assert _pulse_latest_outcome(_SingleProjectionReader(buy_filled), binding_for(HENGYUE), snap)["action"] == "buy"

    sell_pending = _make_decision_journey_projection(
        QINGHE,
        journey_id="tj-sell-pending",
        side="sell",
        quantity=6,
        stage_status="pending_settlement",
        snapshot_status="open",
        decision_status="pending_settlement",
    )
    sell_out = _pulse_latest_outcome(_SingleProjectionReader(sell_pending), binding_for(QINGHE), snap)
    assert sell_out["action"] == "sell"
    assert sell_out["quantity"] == 6
    assert sell_out["reason_code"] == "pending_settlement"

    sell_filled = _make_decision_journey_projection(
        QINGHE,
        journey_id="tj-sell-filled",
        side="sell",
        quantity=6,
        stage="fill",
        stage_status="filled",
        snapshot_status="filled",
        decision_status=None,
        submitted_to_broker=True,
    )
    assert _pulse_latest_outcome(_SingleProjectionReader(sell_filled), binding_for(QINGHE), snap)["action"] == "sell"

    # 4. Precedence: existing side/action fields take precedence over reason_detail.decision_action
    buy_with_detail_action = _make_decision_journey_projection(
        HENGYUE,
        journey_id="tj-buy-precedence",
        side="buy",
        quantity=10,
        stage_status="pending_settlement",
        snapshot_status="open",
        decision_status="pending_settlement",
        extra_reason_detail={"decision_action": "sell"},
    )
    assert _pulse_latest_outcome(_SingleProjectionReader(buy_with_detail_action), binding_for(HENGYUE), snap)["action"] == "buy"

    # 5. Journey with neither side nor action nor decision_action keeps action null
    no_action_proj = _make_decision_journey_projection(
        QINGHE,
        journey_id="tj-no-action",
        side=None,
        quantity=1,
        stage_status="pending_settlement",
        snapshot_status="open",
        decision_status="pending_settlement",
    )
    no_action_row = _list_row(no_action_proj, now=_parse_iso(snap))
    assert no_action_row["side"] is None
    assert no_action_row["outcome"]["reason_detail"]["decision_action"] is None
    no_action_out = _pulse_latest_outcome(_SingleProjectionReader(no_action_proj), binding_for(QINGHE), snap)
    assert no_action_out["action"] is None
    assert set(no_action_out.keys()) == set(pending_out.keys())


def test_cockpit_today_and_trading_pulse_propagate_hold_action_unchanged_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC3: cockpit today latest_decision and trading pulse latest_outcome carry
    action=hold through existing mappings with zero extra fields or reads."""
    snap = "2026-12-07T19:57:00Z"
    store = _build_hosted_dev_store(snapshot_at=snap)
    hold_pending = _make_decision_journey_projection(
        HENGYUE,
        journey_id="tj_fd6cc9ff-63e1-5da7-bacd-735ee50764dd",
        side="hold",
        quantity=1,
        stage_status="pending_settlement",
        snapshot_status="open",
        decision_status="pending_settlement",
    )
    hold_expired = _make_decision_journey_projection(
        CHENGCHUAN,
        journey_id="tj_ca533f3f-b2a8-57e9-bd4f-f2c4b0aa732f",
        side="hold",
        quantity=1,
        stage_status="expired",
        snapshot_status="expired",
        decision_status="expired_no_price",
        occurred_at="2026-12-07T07:05:00Z",
        extra_reason_detail={"expired_at": "2026-12-07T15:05:00+08:00"},
    )
    sell_pending = _make_decision_journey_projection(
        QINGHE,
        journey_id="tj-qinghe-sell-pending",
        side="sell",
        quantity=6,
        stage_status="pending_settlement",
        snapshot_status="open",
        decision_status="pending_settlement",
    )
    projections = {
        HENGYUE["binding_id"]: hold_pending,
        CHENGCHUAN["binding_id"]: hold_expired,
        QINGHE["binding_id"]: sell_pending,
    }
    page_calls: List[str] = []

    class _CountingJourneyReader:
        def page_journeys(
            self,
            *,
            tenant_id: str,
            environment: str,
            filters: Dict[str, Any],
            page_size: int = 1,
            sort: str = "updated_at_desc",
        ) -> Any:
            bid = str(filters.get("binding_id") or "")
            page_calls.append(bid)
            proj = projections.get(bid)
            return SimpleNamespace(items=[proj] if proj is not None else [])

    store.trade_journey_projection_reader = lambda: _CountingJourneyReader()
    client = _build_client(monkeypatch, store, snapshot_at=snap)

    cockpit_resp = client.get("/bff/management/cockpit", headers=OPERATOR_HEADERS)
    assert cockpit_resp.status_code == 200, cockpit_resp.text
    cockpit_data = cockpit_resp.json()["data"]
    assert len(page_calls) == 3

    today_by_pid = {item["persona_id"]: item for item in cockpit_data["today"]["items"]}
    assert today_by_pid[HENGYUE["persona_id"]]["latest_decision"] == {
        "action": "hold",
        "quantity": 1,
        "status": "open",
        "reason": "pending_settlement",
        "occurred_at": "2026-12-07T06:59:00Z",
        "symbol": "0050.TWSE",
        "journey_id": "tj_fd6cc9ff-63e1-5da7-bacd-735ee50764dd",
        "submitted_to_broker": None,
    }
    assert today_by_pid[CHENGCHUAN["persona_id"]]["latest_decision"] == {
        "action": "hold",
        "quantity": 1,
        "status": "expired",
        "reason": "target_session_not_reconciled_by_expiry",
        "occurred_at": "2026-12-07T07:05:00Z",
        "symbol": "2317.TWSE",
        "journey_id": "tj_ca533f3f-b2a8-57e9-bd4f-f2c4b0aa732f",
        "submitted_to_broker": None,
    }
    assert today_by_pid[QINGHE["persona_id"]]["latest_decision"] == {
        "action": "sell",
        "quantity": 6,
        "status": "open",
        "reason": "pending_settlement",
        "occurred_at": "2026-12-07T06:59:00Z",
        "symbol": "2330.TWSE",
        "journey_id": "tj-qinghe-sell-pending",
        "submitted_to_broker": None,
    }

    cockpit_pulse_by_pid = {row["persona_id"]: row for row in cockpit_data["trading_pulse"]["runtime_rows"]}
    assert cockpit_pulse_by_pid[HENGYUE["persona_id"]]["latest_outcome"]["action"] == "hold"
    assert cockpit_pulse_by_pid[CHENGCHUAN["persona_id"]]["latest_outcome"]["action"] == "hold"
    assert cockpit_pulse_by_pid[QINGHE["persona_id"]]["latest_outcome"]["action"] == "sell"

    page_calls.clear()
    cockpit_snapshots.clear()
    pulse_resp = client.get("/bff/management/trading-pulse", headers=OPERATOR_HEADERS)
    assert pulse_resp.status_code == 200, pulse_resp.text
    assert len(page_calls) == 3
    pulse_by_pid = {row["persona_id"]: row for row in pulse_resp.json()["data"]["runtime_rows"]}
    assert pulse_by_pid[HENGYUE["persona_id"]]["latest_outcome"]["action"] == "hold"
    assert pulse_by_pid[HENGYUE["persona_id"]]["latest_outcome"]["reason_code"] == "pending_settlement"
    assert pulse_by_pid[CHENGCHUAN["persona_id"]]["latest_outcome"]["action"] == "hold"
    assert pulse_by_pid[CHENGCHUAN["persona_id"]]["latest_outcome"]["reason_code"] == "target_session_not_reconciled_by_expiry"
    assert pulse_by_pid[QINGHE["persona_id"]]["latest_outcome"]["action"] == "sell"


def test_served_portfolio_book_and_cockpit_text_has_no_negative_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    """BFF-PORTFOLIO-BOOK-FLAT-EXPOSURE-20261208: no negative-zero money value in served JSON text."""
    import re

    neg_zero = re.compile(r'"(?:gross_exposure|grossExposure|leverage|unrealized_pnl|unrealizedPnl|pnl_today|pnlToday|cash|nav|totalCash|totalNav)":\s*-0\.0\b')
    store = _build_hosted_dev_store()
    client = _build_client(monkeypatch, store)
    for path in ("/bff/management/portfolio-book", "/bff/management/cockpit"):
        resp = client.get(path, headers=OPERATOR_HEADERS)
        assert resp.status_code == 200
        assert not neg_zero.search(resp.text), path
    pb = client.get("/bff/management/portfolio-book", headers=OPERATOR_HEADERS).json()["data"]
    for row in pb["persona_breakdown"]:
        if row["nav"] is not None and row["cash"] is not None:
            assert row["gross_exposure"] == round(row["nav"] - row["cash"], 6)


def test_flat_cap_r90_1_books_serve_zero_exposure_through_both_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    """BFF-PORTFOLIO-BOOK-FLAT-EXPOSURE-20261208: cap-r90-1 flat rows via portfolio-book and cockpit."""
    import re

    flat = {
        CHENGCHUAN["persona_id"]: (99411.2453125, 99411.245313),  # half-unit residue row
        QINGHE["persona_id"]: (101905.277125, 101905.277125),
        HENGYUE["persona_id"]: (116455.284196, 116455.284196),
    }
    for trader in TRADERS:
        equity, cash = flat[trader["persona_id"]]
        monkeypatch.setitem(trader, "pnl", equity - trader["initial_cash"])
        monkeypatch.setitem(trader, "prior_pnl", equity - trader["initial_cash"])
        monkeypatch.setitem(trader, "cash", cash)
    bad = re.compile(r"-0\.0(?![\d])|-1e-06")
    store = _build_hosted_dev_store()
    client = _build_client(monkeypatch, store)

    pb_resp = client.get("/bff/management/portfolio-book", headers=OPERATOR_HEADERS)
    cockpit_resp = client.get("/bff/management/cockpit?view=overview", headers=OPERATOR_HEADERS)
    assert pb_resp.status_code == 200 and cockpit_resp.status_code == 200
    assert not bad.search(pb_resp.text)
    assert not bad.search(cockpit_resp.text)

    pb = pb_resp.json()["data"]
    cap = cockpit_resp.json()["data"]["portfolio_book_summary"]
    for summary in (pb, cap):
        rows = {r["persona_id"]: r for r in summary["persona_breakdown"] if r.get("persona_id") in flat}
        assert set(rows) == set(flat)
        for pid, row in rows.items():
            assert row["gross_exposure"] == 0.0, pid
            assert row["nav"] == row["cash"], pid
    for key in ("grossExposure", "leverage"):
        assert pb[key] == 0.0
