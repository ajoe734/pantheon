"""Hosted-scale fixture, profiling, and deterministic budgets for BFF-COCKPIT-HOSTED-SCALE-ROUTES-20261201.

Reproduces hosted dev payload shapes and scale (316 KB pre-trim cockpit with 9 inbox items
including 4 ~45 KB incidents, 112 KB trading pulse with 3 ~32 KB runtime rows, 366 KB / 39-item
data-sources, post-overview 3-persona quarterly-ranking & portfolio-book, 6 KB formula) over a
local loopback HTTP owner server. Never imports bff.main or touches remote hosts.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
import copy
import inspect
import json
import os
from pathlib import Path
import statistics
import threading
import time
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

import pytest

from services.control_plane.bff.console_gap import datasources as ds_mod
from services.control_plane.bff.core import owner_reads as reads
from services.control_plane.bff.management_read_models.service import ManagementService
from services.control_plane.bff.personas import service as ps
from services.control_plane.bff.pm12 import service as pm12_service
from services.control_plane.bff.persona_provisioning import ProvisioningRecord
from services.control_plane.bff.tests import test_pm12_request_scoped_reads as source
from services.control_plane.bff.tests.test_cockpit_fanout_cpu import DirectoryLedger, stable

CONTROL_ROOM_ROUTES_FULL_DS = (
    "/bff/management/cockpit",
    "/bff/management/portfolio-book",
    "/bff/management/quarterly-ranking",
    "/bff/management/quarterly-ranking/formula",
    "/bff/management/data-sources",
)

CONTROL_ROOM_ROUTES_SUMMARY_DS = (
    "/bff/management/cockpit",
    "/bff/management/portfolio-book",
    "/bff/management/quarterly-ranking",
    "/bff/management/quarterly-ranking/formula",
    "/bff/management/data-sources/summary",
)

CONTROL_ROOM_SIX_ROUTES = (
    "/bff/management/cockpit",
    "/bff/management/portfolio-book",
    "/bff/management/quarterly-ranking",
    "/bff/management/quarterly-ranking/formula",
    "/bff/management/shell-summary",
    "/bff/management/data-sources/summary?page_size=200",
)

APP_SHELL_ROUTES = (
    "/bff/assistant/providers",
    "/bff/assistant/providers/usage-summary?auth_probe=false&window_hours=168&limit=500",
    "/bff/assistant/mode",
    "/bff/management/shell-summary",
)

TRADERS = (
    {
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
        "started_at": "2026-11-18T01:05:00Z",
    },
    {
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
        "started_at": "2026-11-18T01:06:00Z",
    },
    {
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
        "started_at": "2026-11-18T01:07:00Z",
    },
)


def _hosted_position_payload(trader: Dict[str, Any]) -> Dict[str, Any]:
    """Single ~12.8 KB position row matching hosted trading_pulse.runtime_rows[].positions[0]."""
    symbol = trader["symbol"]
    mark_price = round((trader["portfolio_value"] - trader["cash"]) / trader["qty"], 4)
    # Hosted positions carry lot/fill valuation trail and instrument mark metadata (~12.8 KB).
    lot_history = [
        {
            "lot_id": f"lot-{trader['runtime_id']}-{i:03d}",
            "symbol": f"{symbol}.TWSE",
            "trade_date": f"2026-11-{(i % 20) + 10:02d}",
            "quantity": max(1, trader["qty"] // 5),
            "fill_price": round(trader["avg_price"] + (i % 5) * 0.1, 2),
            "mark_price": mark_price,
            "source_ref": f"twse-official-close:{symbol}:2026-11-{(i % 20) + 10:02d}:bundle-{i:04d}",
            "settlement_currency": "TWD",
            "reconciliation_ref": f"recon-fill-{trader['runtime_id']}-{i:04d}-verified",
        }
        for i in range(44)
    ]
    return {
        "symbol": f"{symbol}.TWSE",
        "instrument_id": f"TWSE:{symbol}",
        "asset_class": "equity",
        "currency": "TWD",
        "quantity": trader["qty"],
        "average_cost": trader["avg_price"],
        "mark_price": mark_price,
        "market_value": round(trader["qty"] * mark_price, 2),
        "unrealized_pnl": trader["pnl"],
        "realized_pnl": 0.0,
        "as_of": "2026-11-30T05:30:00Z",
        "valuation_method": "fill_cash_ledger_mark_to_market",
        "lot_history": lot_history,
    }


def _hosted_incident(index: int, trader: Dict[str, Any]) -> Dict[str, Any]:
    """Open incident producing ~45 KB in human_inbox (228 evidence_refs, 152 reconciliation_ids, 76 telemetry_event_ids)."""
    inc_id = f"inc-drift-20261201-{index:02d}"
    evidence_refs = [
        f"evidence://tenant-dev/reconciliation/{trader['runtime_id']}/ref-{index:02d}-{i:04d}"
        for i in range(228)
    ]
    reconciliation_ids = [
        f"recon-run-{trader['runtime_id']}-20261130-{index:02d}-{i:04d}-chk"
        for i in range(152)
    ]
    telemetry_event_ids = [
        f"tel-evt-{trader['runtime_id']}-20261130-{index:02d}-{i:04d}-seq"
        for i in range(76)
    ]
    return {
        "id": inc_id,
        "incident_id": inc_id,
        "tenant_id": "tenant-dev",
        "status": "open",
        "severity": "high",
        "priority": "high",
        "kind": "reconciliation_drift",
        "title": f"Reconciliation drift detected on {trader['name']} ({trader['runtime_id']})",
        "summary": f"Observed ledger mismatch across {len(reconciliation_ids)} reconciliation checks.",
        "persona_id": trader["persona_id"],
        "runtime_id": trader["runtime_id"],
        "binding_id": trader["binding_id"],
        "strategy_id": trader["strategy_id"],
        "metric": "position_delta_notional",
        "observed": 1250.0 + index * 10,
        "threshold": 500.0,
        "comparator": ">",
        "occurrence_count": 76,
        "created_at": f"2026-11-30T0{index + 1}:15:00Z",
        "updated_at": "2026-12-01T06:30:00Z",
        "first_seen_at": f"2026-11-28T0{index + 1}:15:00Z",
        "last_seen_at": "2026-12-01T06:30:00Z",
        "evidence_refs": evidence_refs,
        "reconciliation_ids": reconciliation_ids,
        "telemetry_event_ids": telemetry_event_ids,
        "reconciliation_summary": {
            "drift_checks": [
                {
                    "check_id": f"drift-{index:02d}-{j:02d}",
                    "runtime_id": trader["runtime_id"],
                    "symbol": f"{trader['symbol']}.TWSE",
                    "expected_qty": trader["qty"],
                    "observed_qty": trader["qty"],
                    "notional_delta": 1250.0,
                    "source": "reconciliation_drift_detector",
                }
                for j in range(28)
            ]
        },
    }


def _hosted_data_sources(count: int = 39) -> Dict[str, Any]:
    """39 hosted-scale v2 data source instances (~366 KB total across desired/instance/definition/observed/lineage)."""
    definitions: List[Dict[str, Any]] = []
    sources: List[Dict[str, Any]] = []
    details_by_id: Dict[str, Dict[str, Any]] = {}
    for i in range(count):
        src_id = f"src-tw-connector-{i:02d}"
        def_id = f"def-tw-connector-{i:02d}"
        provider = ("twse", "tpex", "finmind", "taifex", "cmoney")[i % 5]
        degraded = i in (3, 11, 19, 27, 35)
        health_state = "degraded" if degraded else "healthy"
        freshness = "stale" if degraded else "fresh"
        reason = f"cursor_lag_detected_{provider}_{i:02d}" if degraded else None
        observed_at = "2026-12-01T06:45:00Z" if not degraded else "2026-11-29T06:45:00Z"

        defn = {
            "definition_id": def_id,
            "provider": provider,
            "display_name": f"Taiwan {provider.upper()} Source Definition {i:02d}",
            "definition_state": "supported",
            "deployment_sha": f"sha256-hosted-def-{i:04d}-" + "a" * 32,
            "source_kind": "market_data" if i % 2 == 0 else "community_intel",
            "source_class": "official_exchange" if provider in ("twse", "tpex", "taifex") else "vendor_feed",
            "supported_markets": ["TWSE", "TPEX"],
            "supported_datasets": [f"{provider}_dataset_{j:02d}" for j in range(6)],
            "capabilities": {
                "supports_backfill": True,
                "supports_incremental": True,
                "supports_canary": True,
                "supports_schedule": True,
                "max_concurrency": 4,
            },
            "config_schema": {
                f"param_{j:02d}": {"type": "string", "description": f"Hosted parameter schema description {j:02d} for {src_id}."}
                for j in range(10)
            },
        }
        inst = {
            "data_source_id": src_id,
            "source_instance_id": src_id,
            "connector_id": src_id,
            "definition_id": def_id,
            "name": f"TW {provider.upper()} Feed #{i:02d}",
            "display_name": f"TW {provider.upper()} Feed #{i:02d}",
            "provider": provider,
            "source_kind": defn["source_kind"],
            "source_class": defn["source_class"],
            "lifecycle_state": "enabled",
            "status": health_state,
            "revision": 7 + (i % 4),
            "datasets": [f"{provider}_dataset_{j:02d}" for j in range(6)],
            "markets": ["TWSE", "TPEX"],
            "license_scope": "internal_dev_research",
            "allowed_use": ["paper_trading", "research_backtest", "signal_generation"],
            "owner": "market-data-ops",
            "tenant_id": "tenant-dev",
            "updated_at": observed_at,
            "tags": [f"tw-{provider}", f"tier-{i % 3}", "hosted-dev", f"group-{i // 10}"],
            "notes": f"Hosted connector instance {src_id} serving Taiwan market ingestion pipelines. " * 10,
        }
        # Hosted desired averages ~3.8 KB per source (schedules, routing, retention, symbols, parameters)
        desired = {
            "definition_id": def_id,
            "desired_lifecycle": "enabled",
            "revision": inst["revision"],
            "schedule": {
                "cron": "30 14 * * 1-5",
                "timezone": "Asia/Taipei",
                "retry_budget": 3,
                "timeout_seconds": 300,
                "window_policy": "post_close_official",
            },
            "universe_policy_ref": f"policy://universe/tw-liquid60-v{i % 5}",
            "parameters": {
                "symbol_universe_blob": ",".join(f"{1100 + (i * 10 + j) % 8900:04d}.TWSE" for j in range(180)),
                "fetch_profile": f"hosted-tw-official-profile-{src_id}-" + "x" * 640,
                "parser_manifest": f"hosted-parser-v2-{provider}-{src_id}-" + "y" * 640,
            },
            "routing_targets": [
                {"channel": f"dataset.{provider}.{j:02d}", "retention_days": 750, "compression": "gzip"}
                for j in range(8)
            ],
        }
        # Hosted observed averages ~1.15 KB per source
        observed = {
            "effective_lifecycle": "enabled",
            "validation_state": "passed",
            "canary_state": "passed",
            "health_state": health_state,
            "freshness": freshness,
            "observed_at": observed_at,
            "last_run_at": observed_at,
            "last_success_at": "2026-12-01T06:45:00Z" if not degraded else "2026-11-28T06:45:00Z",
            "reason": reason,
            "lag_seconds": 172800 if degraded else 120,
            "records_last_run": 0 if degraded else 1840 + i * 17,
            "recent_checks": [
                {"check": f"chk-{j:02d}", "status": "warn" if degraded and j == 0 else "ok", "detail": f"check-{j:02d}-ok-{src_id}"}
                for j in range(8)
            ],
        }
        definitions.append(defn)
        sources.append(inst)
        details_by_id[src_id] = {
            "source": inst,
            "desired": desired,
            "observed": observed,
        }
    return {
        "definitions": definitions,
        "sources": sources,
        "details_by_id": details_by_id,
    }


def hosted_scale_dataset(retired: int = 169) -> Dict[str, Any]:
    """Build exact hosted-scale dataset matching 2026-12-01/02 hosted dev shapes."""
    tenant_id = "tenant-dev"
    personas: List[Dict[str, Any]] = []
    capital_pools: List[Dict[str, Any]] = []
    bindings: List[Dict[str, Any]] = []
    runtime_bindings: List[Dict[str, Any]] = []
    sessions: List[Dict[str, Any]] = []
    paper_sessions: List[Dict[str, Any]] = []
    telemetry_summaries: List[Dict[str, Any]] = []
    capability_snapshots: List[Dict[str, Any]] = []
    deployment_plans: List[Dict[str, Any]] = []

    for idx, trader in enumerate(TRADERS):
        pid = trader["persona_id"]
        pool_id = trader["pool_id"]
        bind_id = f"bind-{pid}"
        rt_id = trader["runtime_id"]
        rb_id = trader["binding_id"]
        sess_id = f"sess-{rt_id}"
        plan_id = f"plan-{pid}"
        mark_price = round((trader["portfolio_value"] - trader["cash"]) / trader["qty"], 6)
        position = _hosted_position_payload(trader)

        personas.append({
            "id": pid,
            "persona_id": pid,
            "tenant_id": tenant_id,
            "name": trader["name"],
            "lifecycle_state": "active",
            "state": "paper_running",
            "persona_class": "paper_owner",
            "strategy_family": "tw_core_momentum",
            "required_data_sources": ["twse", "finmind"],
            "metadata": {
                "tenant_id": tenant_id,
                "owner": "pantheon-paper-ops",
                "archetype": "momentum",
                "persona_class": "paper_owner",
                "capital_mode": "paper",
                "deployment_stage": "paper",
                "underlying_symbol": trader["symbol"],
                "paper_ledger_id": f"paper-ledger-{pid}",
                "runtime_id": rt_id,
                "runtime_binding_id": rb_id,
                "binding_id": bind_id,
                "provisioning_status": "succeeded",
                "traits": {"research_summary": "Recorded research and risk constraints. " * 170},
                "provisioning_authoritative_readback": {
                    "persona_id": pid,
                    "tenant_id": tenant_id,
                    "runtime_binding_id": rb_id,
                    "first_evaluation_schedule": {"status": "registered", "cadence": "daily"},
                },
            },
        })
        capital_pools.append({
            "id": pool_id,
            "capital_pool_id": pool_id,
            "pool_id": pool_id,
            "persona_id": pid,
            "tenant_id": tenant_id,
            "name": f"Paper Pool {trader['name']}",
            "status": "active",
            "mode": "paper",
            "currency": "TWD",
            "initial_cash": trader["initial_cash"],
            "nav": trader["portfolio_value"],
            "cash": trader["cash"],
            "budget": trader["initial_cash"],
            "allocated_capital": trader["initial_cash"],
            "risk_policy_ref": "policy://risk/paper-default-v1",
        })
        bindings.append({
            "id": bind_id,
            "binding_id": bind_id,
            "persona_capital_binding_id": bind_id,
            "persona_id": pid,
            "capital_pool_id": pool_id,
            "tenant_id": tenant_id,
            "status": "active",
            "validity": "active",
            "deployment_stage": "paper",
            "allowed_deployment_scope": "paper",
        })
        deployment_plans.append({
            "id": plan_id,
            "plan_id": plan_id,
            "persona_id": pid,
            "capital_pool_id": pool_id,
            "tenant_id": tenant_id,
            "status": "active",
            "deployment_stage": "paper",
        })
        runtime_bindings.append({
            "id": rb_id,
            "runtime_binding_id": rb_id,
            "binding_id": rb_id,
            "persona_capital_binding_id": bind_id,
            "plan_id": plan_id,
            "runtime_id": rt_id,
            "persona_id": pid,
            "capital_pool_id": pool_id,
            "strategy_id": trader["strategy_id"],
            "underlying_symbol": trader["symbol"],
            "tenant_id": tenant_id,
            "status": "running",
            "state": "running",
            "deployment_mode": "paper",
            "deployment_stage": "paper",
            "updated_at": "2026-12-01T06:30:00Z",
        })
        sess_record = {
            "id": sess_id,
            "session_id": sess_id,
            "persona_id": pid,
            "runtime_id": rt_id,
            "runtime_binding_id": rb_id,
            "tenant_id": tenant_id,
            "status": "active",
            "state": "running",
            "session_type": "paper_runtime_monitoring",
            "deployment_stage": "paper",
            "last_heartbeat_at": "2026-12-01T06:30:00Z",
        }
        sessions.append(sess_record)
        paper_sessions.append(dict(sess_record))
        quarter_obs = {
            "schema_version": "quarter_equity.v1",
            "status": "known",
            "reason": None,
            "runtime_id": rt_id,
            "binding_id": rb_id,
            "event_id": f"evt-qe-{rt_id}-20261130",
            "as_of": "2026-11-30T05:30:00Z",
            "period_start_at": trader["started_at"],
            "pnl": trader["pnl"],
            "equity": trader["portfolio_value"],
            "initial_cash": trader["initial_cash"],
            "cash": trader["cash"],
            "currency": "TWD",
            "fill_count": trader["fill_count"],
            "valuation_method": "fill_cash_ledger_mark_to_market",
            "mark_refs": [
                {
                    "symbol": f"{trader['symbol']}.TWSE",
                    "price": mark_price,
                    "as_of": "2026-11-30T05:30:00Z",
                    "source_ref": f"twse-close:{trader['symbol']}:2026-11-30",
                    "quote_currency": "TWD",
                }
            ],
            "daily_series": [
                {
                    "trade_date": f"2026-11-{d:02d}",
                    "equity": round(trader["initial_cash"] + trader["pnl"] * (d / 30.0), 2),
                    "cash": trader["cash"],
                    "pnl": round(trader["pnl"] * (d / 30.0), 2),
                    "mark_source": f"twse-close:{trader['symbol']}:2026-11-{d:02d}",
                }
                for d in range(18, 31)
            ],
        }
        telemetry_summaries.append({
            "id": f"tel-{rt_id}",
            "runtime_id": rt_id,
            "runtime_binding_id": rb_id,
            "binding_id": rb_id,
            "persona_id": pid,
            "tenant_id": tenant_id,
            "status": "healthy",
            "currency": "TWD",
            "pnl": trader["pnl"],
            "realized_pnl": 0.0,
            "unrealized_pnl": trader["pnl"],
            "equity": trader["portfolio_value"],
            "cash": trader["cash"],
            "initial_cash": trader["initial_cash"],
            "drawdown": 0.012 + idx * 0.005,
            "max_drawdown": 0.02 + idx * 0.005,
            "sharpe_ratio": 1.45 - idx * 0.15,
            "fill_rate": 0.99,
            "avg_slippage_bps": 1.1,
            "total_trades": trader["fill_count"],
            "executed_trade_count": trader["fill_count"],
            "position_count": 1,
            "positions": [position],
            "last_fill": {
                "symbol": f"{trader['symbol']}.TWSE",
                "side": "buy",
                "quantity": trader["qty"],
                "price": trader["avg_price"],
                "currency": "TWD",
                "filled_at": "2026-11-28T02:15:00Z",
            },
            "performance_context": {
                "quarter_equity_observation": quarter_obs,
                "latest_quarter_equity": quarter_obs,
            },
            "quarter_equity_observation": quarter_obs,
            "collected_at": "2026-12-01T06:30:00Z",
            "updated_at": "2026-12-01T06:30:00Z",
        })
        capability_snapshots.append({
            "id": f"cap-{pid}",
            "snapshot_id": f"cap-{pid}",
            "persona_id": pid,
            "tenant_id": tenant_id,
            "effective_skills": ["tw-equity-daily", "risk-guard"],
            "effective_tools": ["market-read", "order-submit"],
            "effective_workflows": ["daily-cycle"],
            "generated_at": "2026-12-01T00:00:00Z",
        })

    # 1 Agora servant (non-trading)
    servant_pid = "agora-servant-799a3ce8c021b91cbb54"
    personas.append({
        "id": servant_pid,
        "persona_id": servant_pid,
        "tenant_id": tenant_id,
        "name": "Agora Servant",
        "lifecycle_state": "active",
        "state": "paper_running",
        "persona_class": "agora_servant",
        "strategy_family": "servant",
        "required_data_sources": ["twse"],
        "metadata": {
            "tenant_id": tenant_id,
            "persona_class": "agora_servant",
            "provisioning_status": "succeeded",
            "traits": {"research_summary": "Servant book metadata. " * 170},
            "provisioning_authoritative_readback": {
                "persona_id": servant_pid,
                "tenant_id": tenant_id,
            },
        },
    })

    # 169 retired probe personas + historical pools/bindings
    for idx in range(retired):
        pid = f"persona-retired-{idx:03d}"
        personas.append({
            "id": pid,
            "persona_id": pid,
            "tenant_id": tenant_id,
            "name": f"Retired Probe {idx:03d}",
            "lifecycle_state": "retired",
            "state": "retired",
            "strategy_family": "dev_paper_baseline",
            "required_data_sources": ["twse"],
            "metadata": {
                "tenant_id": tenant_id,
                "owner": "team-archive",
                "archetype": "archive",
                "provisioning_status": "retired",
                "traits": {"research_summary": "Recorded research and risk constraints. " * 170},
                "provisioning_authoritative_readback": {
                    "persona_id": pid,
                    "tenant_id": tenant_id,
                    "runtime_binding_id": None,
                    "first_evaluation_schedule": {"status": "registered", "cadence": "daily"},
                },
            },
        })
        bindings.append({
            "id": f"retired-binding-{pid}",
            "persona_id": pid,
            "capital_pool_id": f"pool-retired-{idx:03d}",
            "tenant_id": tenant_id,
            "status": "retired",
            "validity": "retired",
        })
        deployment_plans.append({
            "id": f"plan-retired-{pid}",
            "plan_id": f"plan-retired-{pid}",
            "persona_id": pid,
            "capital_pool_id": f"pool-retired-{idx:03d}",
            "tenant_id": tenant_id,
            "status": "retired",
            "deployment_stage": "paper",
        })
        runtime_bindings.append({
            "id": f"retired-runtime-{pid}",
            "runtime_binding_id": f"retired-runtime-{pid}",
            "persona_id": pid,
            "tenant_id": tenant_id,
            "status": "retired",
            "deployment_stage": "paper",
            "runtime_id": f"retired-runtime-{pid}",
        })

    # 169 historical/retired paper pools (one per retired paper persona on hosted dev)
    for idx in range(retired):
        pool_id = f"pool-retired-{idx:03d}"
        capital_pools.append({
            "id": pool_id,
            "capital_pool_id": pool_id,
            "pool_id": pool_id,
            "tenant_id": tenant_id,
            "name": f"Historical Pool {idx:03d}",
            "status": "retired",
            "mode": "paper",
            "currency": "TWD",
            "nav": 100000.0,
            "cash": 100000.0,
            "budget": 100000.0,
            "risk_policy_ref": "policy://risk/paper-default-v1",
        })

    # 4 open incidents (~45 KB each in human_inbox) + 5 other inbox items (3 approvals + 2 governance reviews) = 9 items
    incidents = [_hosted_incident(i, TRADERS[i % len(TRADERS)]) for i in range(4)]
    approvals = [
        {
            "id": f"apv-hosted-{i:02d}",
            "decision_id": f"apv-hosted-{i:02d}",
            "tenant_id": tenant_id,
            "decision_type": "risk_policy_change",
            "decision_state": "proposed",
            "status": "proposed",
            "title": f"Approve risk parameter update for {TRADERS[i % 3]['name']} #{i:02d}",
            "rationale": f"Pending operator review for risk profile binding update {i:02d}. " * 12,
            "risk_level": "high",
            "priority": "high",
            "submitted_by": "persona-controller",
            "submitted_at": f"2026-12-01T0{i + 1}:00:00Z",
            "updated_at": f"2026-12-01T0{i + 1}:30:00Z",
            "governance_chain": {
                "target_type": "CapitalPool",
                "target_id": TRADERS[i % 3]["pool_id"],
            },
            "context": {
                "risk_summary": f"Risk policy delta review {i:02d} for {TRADERS[i % 3]['pool_id']}.",
                "notes": "Hosted approval context payload. " * 20,
            },
            "allowedActions": {"canApprove": True, "canReject": True},
        }
        for i in range(3)
    ]
    evolution_decisions = [
        {
            "id": f"evo-rev-hosted-{i:02d}",
            "decision_id": f"evo-rev-hosted-{i:02d}",
            "item_id": f"evo-rev-hosted-{i:02d}",
            "tenant_id": tenant_id,
            "item_type": "EvolutionDecision",
            "decision_state": "reviewed",
            "status": "reviewed",
            "title": f"Evolution candidate review for {TRADERS[i % 3]['name']} #{i:02d}",
            "summary": f"Candidate strategy update ready for governance review #{i:02d}. " * 10,
            "risk_level": "medium",
            "priority": "medium",
            "persona_id": TRADERS[i % 3]["persona_id"],
            "submitted_at": f"2026-11-30T1{i}:00:00Z",
            "updated_at": f"2026-12-01T0{i}:15:00Z",
            "allowedActions": {"canApprove": True, "canReject": True},
        }
        for i in range(2)
    ]

    data_sources = _hosted_data_sources(39)

    return {
        "personas": personas,
        "capital_pools": capital_pools,
        "bindings": bindings,
        "runtime_bindings": runtime_bindings,
        "deployment_plans": deployment_plans,
        "sessions": sessions,
        "paper_sessions": paper_sessions,
        "telemetry_summaries": telemetry_summaries,
        "capability_snapshots": capability_snapshots,
        "incidents": incidents,
        "approvals": approvals,
        "evolution_decisions": evolution_decisions,
        "data_sources": data_sources,
    }


class HostedScaleOwnerServer(source.CountingOwnerServer):
    """Extends CountingOwnerServer with hosted incidents, approvals, evolution, and v2 data-sources.

    Uses ThreadingHTTPServer and pre-encoded static JSON bytes so the local test stub
    neither stalls concurrent owner calls on a 5-slot listen backlog nor charges
    owner-side JSON encoding to BFF process CPU.
    """

    def __init__(self, dataset: Dict[str, Any]) -> None:
        super().__init__(dataset)
        self.server_cpu_seconds: float = 0.0

    def start(self) -> None:
        outer = self
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        ds = outer.dataset.get("data_sources") or {}
        meetings_list = outer.dataset.get("meetings")
        if meetings_list is None:
            meetings_list = [
                {
                    "meeting_id": f"mtg-20261201-{i:02d}",
                    "tenant_id": "tenant-dev",
                    "meeting_type": "weekly_review",
                    "status": "closed",
                    "persona_id": TRADERS[i % len(TRADERS)]["persona_id"],
                    "title": f"Weekly review {TRADERS[i % len(TRADERS)]['name']} #{i:02d}",
                    "created_at": f"2026-11-30T0{i + 1}:00:00Z",
                    "updated_at": f"2026-12-01T0{i + 1}:00:00Z",
                    "requires_human_review": False,
                    "summary": "Closed weekly review meeting summary. " * 25,
                }
                for i in range(9)
            ]
        meetings_body = json.dumps({
            "meetings": meetings_list,
            "items": meetings_list,
            "next_cursor": None,
        }).encode("utf-8")
        ev_total = int(outer.dataset.get("evidence_inbox_total", 0))
        jobs_by_source = outer.dataset.get("jobs_by_source") or {}
        encoded: Dict[str, bytes] = {
            "/api/personas": json.dumps(outer.dataset["personas"]).encode("utf-8"),
            "/api/sessions": json.dumps(outer.dataset["sessions"]).encode("utf-8"),
            "/api/capability-snapshots": json.dumps({"snapshots": outer.dataset["capability_snapshots"]}).encode("utf-8"),
            "/api/capital-pools": json.dumps(outer.dataset["capital_pools"]).encode("utf-8"),
            "/api/bindings": json.dumps(outer.dataset["bindings"]).encode("utf-8"),
            "/api/runtime-bindings": json.dumps({"bindings": outer.dataset["runtime_bindings"]}).encode("utf-8"),
            "/api/v1/paper-fleet/sessions": json.dumps({"sessions": outer.dataset["paper_sessions"], "monitoring_sessions": outer.dataset["paper_sessions"]}).encode("utf-8"),
            "/api/fleet/state": json.dumps({"sessions": outer.dataset["paper_sessions"], "monitoring_sessions": outer.dataset["paper_sessions"]}).encode("utf-8"),
            "/api/telemetry/summaries": json.dumps({"items": outer.dataset["telemetry_summaries"], "summaries": outer.dataset["telemetry_summaries"]}).encode("utf-8"),
            "/api/telemetry/runtime-summaries": json.dumps({"items": outer.dataset["telemetry_summaries"], "summaries": outer.dataset["telemetry_summaries"]}).encode("utf-8"),
            "/api/evolution/proposals": json.dumps(outer.dataset.get("evolution_decisions", [])).encode("utf-8"),
            "/api/evolution/decisions": json.dumps(outer.dataset.get("evolution_decisions", [])).encode("utf-8"),
            "/api/evolution/programs": b"[]",
            "/api/governance/approvals": json.dumps(outer.dataset.get("approvals", [])).encode("utf-8"),
            "/api/incidents": json.dumps(outer.dataset.get("incidents", [])).encode("utf-8"),
            "/api/deployment/plans": json.dumps(outer.dataset.get("deployment_plans", [])).encode("utf-8"),
            "/api/consult/meetings": meetings_body,
            "/api/consult/proposals": b'{"proposals":[],"items":[]}',
            "/api/consult/meetings/proposals": b'{"proposals":[],"items":[]}',
            "/api/consult/meetings/catalogue": b'{"items":[],"catalogue":{}}',
            "/api/consultation/meetings": meetings_body,
            "/api/v1/meetings": meetings_body,
            "/api/meetings": meetings_body,
            "/api/source-ingest/management/sources": json.dumps({"sources": ds.get("sources") or [], "count": len(ds.get("sources") or [])}).encode("utf-8"),
            "/api/source-ingest/management/connector-definitions": json.dumps({"definitions": ds.get("definitions") or [], "count": len(ds.get("definitions") or [])}).encode("utf-8"),
            "/api/source-ingest/evidence/items": json.dumps({
                "items": [], "total": ev_total,
                "summary": {"total": ev_total, "verified_count": ev_total, "verified_evidence": ev_total, "by_source_type": {}, "by_link_type": {}, "by_credibility_tier": {}},
            }).encode("utf-8"),
            "/api/source-ingest/connectors/registry": b'{"connectors":[]}',
            "/api/source-ingest/health-usage-snapshot": b'{"sources":[]}',
            "/api/governance/rollbacks": json.dumps(outer.dataset.get("rollbacks", [])).encode("utf-8"),
            "/api/research-worker-gateway/jobs": json.dumps({"jobs": jobs_by_source.get("research_worker_gateway", [])}).encode("utf-8"),
            "/api/research-orchestrator/runs": json.dumps({"runs": jobs_by_source.get("research_orchestrator", [])}).encode("utf-8"),
            "/api/training/preview-jobs": json.dumps({"jobs": jobs_by_source.get("training_session", [])}).encode("utf-8"),
            "/api/policy-learning/jobs": json.dumps({"jobs": jobs_by_source.get("policy_learning", [])}).encode("utf-8"),
            "/api/source-ingest/jobs": json.dumps({"jobs": jobs_by_source.get("source_ingestion", []), "page_info": {"total": len(jobs_by_source.get("source_ingestion", [])), "next_page_token": None}}).encode("utf-8"),
            "/api/research/tickets": json.dumps({"items": outer.dataset.get("research_tickets", []), "page_info": {"total": len(outer.dataset.get("research_tickets", [])), "next_page_token": None}}).encode("utf-8"),
        }
        encoded_source_details: Dict[str, bytes] = {
            src_id: json.dumps(detail).encode("utf-8")
            for src_id, detail in (ds.get("details_by_id") or {}).items()
        }

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                return None

            def send_raw_json(self, status_code: int, raw: bytes) -> None:
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def send_json(self, status_code: int, body: Any) -> None:
                self.send_raw_json(status_code, json.dumps(body).encode("utf-8"))

            def do_GET(self) -> None:
                t_start = time.thread_time()
                try:
                    self._handle_get()
                finally:
                    elapsed = time.thread_time() - t_start
                    with outer._lock:
                        outer.server_cpu_seconds += elapsed

            def _handle_get(self) -> None:
                parsed = urlparse(self.path)
                path = parsed.path
                query = parse_qs(parsed.query)
                tenant = self.headers.get("x-tenant-id")

                def _by_tenant(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
                    return [
                        item for item in items
                        if tenant is None or item.get("tenant_id") in (None, tenant)
                    ]

                if path == "/api/personas":
                    outer._record("personas_collection", self.path)
                    if tenant in (None, "tenant-dev"):
                        self.send_raw_json(200, encoded[path])
                    else:
                        self.send_json(200, _by_tenant(outer.dataset["personas"]))
                elif path.startswith("/api/personas/"):
                    outer._record("persona_single", self.path)
                    pid = path.rsplit("/", 1)[-1]
                    match = next((p for p in _by_tenant(outer.dataset["personas"]) if p.get("persona_id") == pid), None)
                    self.send_json(200 if match else 404, match or {"error": "not found"})
                elif path == "/api/sessions":
                    if "persona_id" in query:
                        outer._record("sessions_per_persona", self.path)
                        pid = query["persona_id"][0]
                        self.send_json(200, [s for s in _by_tenant(outer.dataset["sessions"]) if s.get("persona_id") == pid])
                    else:
                        outer._record("sessions_collection", self.path)
                        self.send_raw_json(200, encoded[path]) if tenant in (None, "tenant-dev") else self.send_json(200, _by_tenant(outer.dataset["sessions"]))
                elif path == "/api/capability-snapshots":
                    if "persona_id" in query:
                        outer._record("capability_snapshot_per_persona", self.path)
                        pid = query["persona_id"][0]
                        self.send_json(200, {"snapshots": [s for s in _by_tenant(outer.dataset["capability_snapshots"]) if s.get("persona_id") == pid]})
                    else:
                        outer._record("capability_snapshots_collection", self.path)
                        self.send_raw_json(200, encoded[path]) if tenant in (None, "tenant-dev") else self.send_json(200, {"snapshots": _by_tenant(outer.dataset["capability_snapshots"])})
                elif path == "/api/capital-pools":
                    outer._record("capital_pools_collection", self.path)
                    self.send_raw_json(200, encoded[path]) if tenant in (None, "tenant-dev") else self.send_json(200, _by_tenant(outer.dataset["capital_pools"]))
                elif path.startswith("/api/capital-pools/"):
                    outer._record("capital_pool_single", self.path)
                    pool_id = path.rsplit("/", 1)[-1]
                    match = next((p for p in _by_tenant(outer.dataset["capital_pools"]) if p.get("capital_pool_id") == pool_id), None)
                    self.send_json(200 if match else 404, match or {"error": "not found"})
                elif path == "/api/bindings":
                    outer._record("bindings_collection", self.path)
                    self.send_raw_json(200, encoded[path]) if tenant in (None, "tenant-dev") else self.send_json(200, _by_tenant(outer.dataset["bindings"]))
                elif path == "/api/runtime-bindings":
                    outer._record("runtime_bindings_collection", self.path)
                    self.send_raw_json(200, encoded[path]) if tenant in (None, "tenant-dev") else self.send_json(200, {"bindings": _by_tenant(outer.dataset["runtime_bindings"])})
                elif path in ("/api/v1/paper-fleet/sessions", "/api/fleet/state"):
                    outer._record("paper_fleet_sessions_collection", self.path)
                    self.send_raw_json(200, encoded[path]) if tenant in (None, "tenant-dev") else self.send_json(200, {"sessions": _by_tenant(outer.dataset["paper_sessions"]), "monitoring_sessions": _by_tenant(outer.dataset["paper_sessions"])})
                elif path in ("/api/telemetry/summaries", "/api/telemetry/runtime-summaries"):
                    outer._record("telemetry_summaries_collection", self.path)
                    self.send_raw_json(200, encoded[path]) if tenant in (None, "tenant-dev") else self.send_json(200, {"items": _by_tenant(outer.dataset["telemetry_summaries"]), "summaries": _by_tenant(outer.dataset["telemetry_summaries"])})
                elif path == "/api/registry/strategy-specs":
                    outer._record("strategy_specs_collection", self.path)
                    self.send_raw_json(200, b"{}" if "view=persona_binding_counts" in self.path else b"[]")
                elif path in ("/api/evolution/proposals", "/api/evolution/decisions"):
                    outer._record("evolution_decisions_collection", self.path)
                    states_raw = query.get("decision_state") or query.get("status")
                    if states_raw:
                        wanted = {s.strip().lower() for part in states_raw for s in part.split(",") if s.strip()}
                        rows = [
                            item for item in _by_tenant(outer.dataset.get("evolution_decisions", []))
                            if str(item.get("decision_state") or item.get("status") or "").strip().lower() in wanted
                        ]
                        self.send_json(200, rows)
                    elif tenant in (None, "tenant-dev"):
                        self.send_raw_json(200, encoded[path])
                    else:
                        self.send_json(200, _by_tenant(outer.dataset.get("evolution_decisions", [])))
                elif path == "/api/evolution/programs":
                    outer._record("evolution_programs_collection", self.path)
                    self.send_raw_json(200, b"[]")
                elif path == "/api/governance/approvals":
                    outer._record("governance_approvals_collection", self.path)
                    states_raw = query.get("decision_state") or query.get("status")
                    if states_raw:
                        wanted = {s.strip().lower() for part in states_raw for s in part.split(",") if s.strip()}
                        rows = [
                            item for item in _by_tenant(outer.dataset.get("approvals", []))
                            if str(item.get("decision_state") or item.get("status") or "").strip().lower() in wanted
                        ]
                        self.send_json(200, rows)
                    elif tenant in (None, "tenant-dev"):
                        self.send_raw_json(200, encoded[path])
                    else:
                        self.send_json(200, _by_tenant(outer.dataset.get("approvals", [])))
                elif path == "/api/incidents":
                    outer._record("incidents_collection", self.path)
                    self.send_raw_json(200, encoded[path]) if tenant in (None, "tenant-dev") else self.send_json(200, _by_tenant(outer.dataset.get("incidents", [])))
                elif path == "/api/source-ingest/management/sources":
                    outer._record("source_mgmt_list_sources", self.path)
                    sk = (query.get("source_kind") or [None])[0]
                    ls = (query.get("lifecycle_state") or [None])[0]
                    include_state = (query.get("include_state") or ["false"])[0] == "true"
                    if include_state and getattr(outer, "embed_source_state", False):
                        sources = [s for s in ds.get("sources", [])
                                   if (not sk or s.get("source_kind") == sk)
                                   and (not ls or s.get("lifecycle_state") == ls)]
                        states = {s["data_source_id"]: {
                            k: ds["details_by_id"][s["data_source_id"]][k] for k in ("desired", "observed")
                        } for s in sources}
                        self.send_json(200, {"sources": sources, "count": len(sources), "states": states})
                    elif not sk and not ls:
                        self.send_raw_json(200, encoded[path])
                    else:
                        sources = list(ds.get("sources") or [])
                        if sk:
                            sources = [s for s in sources if s.get("source_kind") == sk]
                        if ls:
                            sources = [s for s in sources if s.get("lifecycle_state") == ls]
                        self.send_json(200, {"sources": sources, "count": len(sources)})
                elif path == "/api/source-ingest/management/connector-definitions":
                    outer._record("source_mgmt_list_definitions", self.path)
                    self.send_raw_json(200, encoded[path])
                elif path.startswith("/api/source-ingest/management/sources/"):
                    tail = path[len("/api/source-ingest/management/sources/"):]
                    if tail.endswith("/runs"):
                        outer._record("source_mgmt_get_runs", self.path)
                        self.send_raw_json(200, b'{"runs":[],"count":0}')
                    elif tail.endswith("/receipts"):
                        outer._record("source_mgmt_get_receipts", self.path)
                        self.send_raw_json(200, b'{"receipts":[],"count":0}')
                    else:
                        outer._record("source_mgmt_get_source", self.path)
                        src_id = tail.split("/", 1)[0]
                        raw_detail = encoded_source_details.get(src_id)
                        if raw_detail is not None:
                            self.send_raw_json(200, raw_detail)
                        else:
                            self.send_raw_json(404, b'{"error":"not found"}')
                elif path in {
                    "/api/research-worker-gateway/jobs", "/api/research-orchestrator/runs",
                    "/api/training/preview-jobs", "/api/policy-learning/jobs",
                }:
                    names = {
                        "/api/research-worker-gateway/jobs": "research_worker_gateway",
                        "/api/research-orchestrator/runs": "research_orchestrator",
                        "/api/training/preview-jobs": "training_session",
                        "/api/policy-learning/jobs": "policy_learning",
                    }
                    outer._record(f"other:{path}", self.path)
                    rows = jobs_by_source.get(names[path], [])
                    state = (query.get("status") or [""])[0]
                    if state:
                        rows = [r for r in rows if str(r.get("status") or "").lower() == state.lower()]
                    if path == "/api/training/preview-jobs":
                        rows = sorted(rows, key=lambda r: str(r.get("requested_at") or ""))[:int((query.get("limit") or [50])[0])]
                    elif path == "/api/research-orchestrator/runs" and "limit" in query:
                        rows = rows[:int(query["limit"][0])]
                    self.send_json(200, rows)
                elif path in encoded:
                    key_map = {
                        "/api/source-ingest/evidence/items": "evidence_items_collection",
                        "/api/source-ingest/connectors/registry": "source_connector_registry",
                        "/api/source-ingest/health-usage-snapshot": "source_health_snapshot",
                        "/api/deployment/plans": "deployment_plans_collection",
                    }
                    outer._record(key_map.get(path, f"other:{path}"), self.path)
                    self.send_raw_json(200, encoded[path])
                else:
                    outer._record(f"other:{path}", self.path)
                    self.send_raw_json(200, b'{"items":[]}')

        class OwnerServer(ThreadingHTTPServer):
            # All hosted owners share this one test socket. Threading the
            # handlers does not enlarge TCPServer's default five-slot listen
            # backlog; cold concurrent section reads otherwise time out while
            # connecting, before any fake owner has handled the request.
            request_queue_size = 128

        self._server = OwnerServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()


def _write_hosted_ooda_packets(path: Path) -> None:
    """Write 35 realistic retained OODA packets (~3.5 MB, matching hosted Dec 1 sample)."""
    packets: List[Dict[str, Any]] = []
    filler = "Observe bundle market context and risk check notes. " * 1900  # ~98 KB per packet
    for idx in range(35):
        trader = TRADERS[idx % len(TRADERS)]
        packets.append({
            "packet_id": f"pkt-{trader['runtime_id']}-20261201-{idx:02d}",
            "tenant_id": "tenant-dev",
            "environment": "paper",
            "persona_ids": [trader["persona_id"]],
            "status": "closed",
            "updated_at": f"2026-12-01T06:{idx % 60:02d}:00Z",
            "producer": {"cron_run_at_ms": 1796105400000 + idx * 60000},
            "persona_cycle": {
                "phase": "terminal",
                "failure_reason": None,
                "harness_version": 2,
            },
            "observe_summary": filler,
        })
    path.write_text(json.dumps(packets), encoding="utf-8")


@pytest.fixture
def hosted_scale_client(monkeypatch, tmp_path, _saved_evaluator_result_stub):
    """Hosted-scale TestClient with production attachment, OODA packets, and v2 source-ingest owner."""
    source._setup_env.__wrapped__(monkeypatch)
    dataset = hosted_scale_dataset()
    ledger = DirectoryLedger(dataset["personas"])
    monkeypatch.setattr(ps, "_persona_provisioning_store", lambda: ledger)
    ooda_file = tmp_path / "ooda_packets.json"
    _write_hosted_ooda_packets(ooda_file)
    monkeypatch.setenv("PANTHEON_BFF_OODA_PACKET_STORE", str(ooda_file))
    server = HostedScaleOwnerServer(dataset)
    server.ledger = ledger
    server.start()
    base_url = f"http://127.0.0.1:{server.port}"
    monkeypatch.setenv("PANTHEON_SOURCE_INGEST_URL", base_url)
    monkeypatch.setenv("PANTHEON_SOURCE_INGEST_API_URL", base_url)
    monkeypatch.setenv("SOURCE_INGEST_SERVICE_URL", base_url)
    monkeypatch.setenv("PANTHEON_INCIDENTS_API_URL", base_url)
    monkeypatch.setenv("PANTHEON_GOVERNANCE_API_URL", base_url)
    monkeypatch.setenv("PANTHEON_EVOLUTION_API_URL", base_url)
    monkeypatch.setenv("PANTHEON_CONSULTATION_API_URL", base_url)
    monkeypatch.setenv("EVOLUTION_AUTH_TOKEN", "local-fixture-evolution-token")

    original = source.compose_bff_app

    def compose(**kwargs):
        def resolve(name, deps):
            if name == "_build_management_cockpit_payload":
                server.cockpit_service = ManagementService(read_store=deps.read_surface)
                # Bind this fixture's instance, allowing a reference composer
                # without patching a production domain class globally.
                return lambda **kwargs: server.cockpit_service.get_management_cockpit(**kwargs)
            return source.resolve_with_stand_ins(name, deps)
        return original(dependency_resolver=resolve)

    monkeypatch.setattr(source, "compose_bff_app", compose)
    client = source._build_client(server, monkeypatch)

    # Seed evaluator saved results once, then restore production _pm12_attach_ranking_snapshot
    wrapper = ps._pm12_attach_ranking_snapshot
    if hasattr(wrapper, "__closure__") and wrapper.__closure__:
        closure_vars = inspect.getclosurevars(wrapper).nonlocals
        if "attach" in closure_vars:
            for route in CONTROL_ROOM_ROUTES_FULL_DS:
                assert client.get(route, headers={"Authorization": source._make_auth_header()}).status_code == 200
            monkeypatch.setattr(ps, "_pm12_attach_ranking_snapshot", closure_vars["attach"])

    from services.control_plane.bff.management_read_models.cockpit_read_model import COCKPIT_READ_MODEL

    COCKPIT_READ_MODEL.clear()
    reads.cockpit_snapshots.clear()
    ps._pm12_league_rows_cache_clear()
    ps._persona_fleet_shared_cache_clear()
    server.reset_counts()
    server.ledger.calls = 0
    yield client, server
    server.stop()
    reads.cockpit_snapshots.clear()
    ps._pm12_league_rows_cache_clear()
    ps._persona_fleet_shared_cache_clear()
    ds_mod.clear_data_sources_summary_cache()


_profile_route = ContextVar("hosted_scale_profile_route", default=None)


def _clear_all_caches(server: Any) -> None:
    from services.control_plane.bff.management_read_models import service as msvc
    from services.control_plane.bff.management_read_models.cockpit_read_model import COCKPIT_READ_MODEL

    COCKPIT_READ_MODEL.clear()
    reads.cockpit_snapshots.clear()
    ps._pm12_league_rows_cache_clear()
    ps._persona_fleet_shared_cache_clear()
    ds_mod.clear_data_sources_summary_cache()
    with msvc._SHELL_SUMMARY_COUNT_CACHE_LOCK:
        msvc._SHELL_SUMMARY_COUNT_CACHE.clear()
    prov_store = getattr(server, "provisioning_store", None)
    if prov_store is not None and hasattr(prov_store, "_directory_cache"):
        with prov_store._directory_lock:
            prov_store._directory_cache.clear()
            prov_store._directory_cache_bytes = 0
            prov_store._directory_oversized_stamp = None
    server.reset_counts()
    if hasattr(server, "ledger") and server.ledger is not None:
        server.ledger.calls = 0
    if hasattr(server, "journey_reader") and server.journey_reader is not None:
        server.journey_reader.calls = 0


def _hosted_mark_calendar_evidence() -> Dict[str, Any]:
    """Hosted ~4.2 KB mark_calendar_evidence (213 trading_days + 15 holidays, ~298 nodes)."""
    trading_days = [
        f"2026-{(m % 12) + 1:02d}-{(d % 28) + 1:02d}"
        for m in range(12)
        for d in range(18)
    ][:213]
    holidays = {
        f"2026-{(i % 12) + 1:02d}-0{(i % 9) + 1}": {
            "name": f"TW Exchange Holiday {i:02d}",
            "market": "TW",
        }
        for i in range(15)
    }
    return {
        "authority": "TWSE official trading calendar 2026 verified mirror",
        "checksum": "sha256:" + "a1b2c3d4" * 8,
        "coverage_start": "2026-01-01",
        "coverage_end": "2026-12-31",
        "fetched_at": "2026-12-04T00:15:00Z",
        "holidays": holidays,
        "market": "TW",
        "source_url": "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule",
        "timezone": "Asia/Taipei",
        "trading_days": trading_days,
        "venue": "TWSE",
        "version": "twse-calendar-2026.12",
    }


def _hosted_mark_lineage(symbol: str) -> Dict[str, Any]:
    """Hosted ~8.7 KB mark_lineage (60 content_refs, 60 source_ids, 23 ingest_run_ids, ~165 nodes)."""
    return {
        "collector_close": [{
            "collector": "collector-tw-twse-daily-close",
            "symbol": f"{symbol}.TWSE",
            "trade_date": "2026-12-03",
            "run_id": f"ing-{symbol}-20261203-close",
            "verified": True,
        }],
        "connector_ids": ["collector-tw-twse-daily-close", "collector-tw-finmind-equity"],
        "content_refs": [
            f"s3://pantheon-dev-market-data/twse/daily/{symbol}/2026-11-{(i % 28) + 1:02d}/part-{i:04d}.parquet"
            for i in range(60)
        ],
        "ingest_run_ids": [f"ing-run-twse-202611{(i % 28) + 1:02d}-{i:03d}" for i in range(23)],
        "source_ids": [
            f"twse:daily_close:{symbol}:2026-11-{(i % 28) + 1:02d}:row-{i:04d}-verified"
            for i in range(60)
        ],
    }


def _hosted_calibrated_position(trader: Dict[str, Any]) -> Dict[str, Any]:
    """Hosted ~13.5 KB position matching cockpit_r6 runtime_rows[].positions[0] schema."""
    symbol = trader["symbol"]
    mark_price = round((trader["portfolio_value"] - trader["cash"]) / trader["qty"], 4)
    return {
        "symbol": f"{symbol}.TWSE",
        "instrument_id": f"TWSE:{symbol}",
        "kind": "equity",
        "broker_id": "paper-twse-sim",
        "decision_id": f"dec-{trader['runtime_id']}-20261128",
        "currency": "TWD",
        "multiplier": 1.0,
        "quantity": trader["qty"],
        "average_price": trader["avg_price"],
        "mark_price": mark_price,
        "market_value": round(trader["qty"] * mark_price, 2),
        "costs": 42.5,
        "gross_realized_pnl": 0.0,
        "realized_pnl": 0.0,
        "unrealized_pnl": trader["pnl"],
        "mark_as_of": "2026-12-03T05:30:00Z",
        "mark_observed_at": "2026-12-04T07:30:00Z",
        "mark_source_ref": f"twse-official-close:{symbol}:2026-12-03",
        "reason_code": None,
        "mark_lineage": _hosted_mark_lineage(symbol),
        "mark_calendar_evidence": _hosted_mark_calendar_evidence(),
    }


def _hosted_quarter_equity_observations(trader: Dict[str, Any], mark_price: float) -> List[Dict[str, Any]]:
    """Hosted 2-quarter observation series including ~36 post-close marks_unavailable gaps.

    Produces quarterly-ranking temporal_observation_coverage (~4.7 KB/item) and ~39.6 KB total.
    """
    rt_id = trader["runtime_id"]
    rb_id = trader["binding_id"]
    sym = trader["symbol"]
    obs: List[Dict[str, Any]] = []
    for d in range(1, 22):
        eq = round(trader["initial_cash"] + trader["pnl"] * (d / 21.0), 2)
        pnl = round(eq - trader["initial_cash"], 2)
        obs.append({
            "schema_version": "quarter_equity.v1",
            "status": "known",
            "reason": None,
            "runtime_id": rt_id,
            "binding_id": rb_id,
            "event_id": f"evt-qe-{rt_id}-202611{d:02d}",
            "as_of": f"2026-11-{d:02d}T05:30:00Z",
            "period_start_at": trader["started_at"],
            "pnl": pnl,
            "equity": eq,
            "initial_cash": trader["initial_cash"],
            "cash": trader["cash"],
            "currency": "TWD",
            "fill_count": trader["fill_count"],
            "valuation_method": "fill_cash_ledger_mark_to_market",
            "mark_refs": [{
                "symbol": f"{sym}.TWSE",
                "price": mark_price,
                "as_of": f"2026-11-{d:02d}T05:30:00Z",
                "source_ref": f"twse-close:{sym}:2026-11-{d:02d}",
                "quote_currency": "TWD",
            }],
        })
    for g in range(30):
        day = (g % 28) + 1
        hr = 13 + (g // 28)
        obs.append({
            "schema_version": "quarter_equity.v1",
            "status": "unknown",
            "reason": "marks_unavailable",
            "runtime_id": rt_id,
            "binding_id": rb_id,
            "event_id": f"evt-qgap-{rt_id}-{g:03d}",
            "as_of": f"2026-11-{day:02d}T{hr:02d}:45:00Z",
        })
    return obs


def _hosted_calibrated_incident(index: int, trader: Dict[str, Any], *, stale: bool = False) -> Dict[str, Any]:
    """Open incident matching hosted ~71 KB incident size (standalone human-inbox 215 KB / 3 items)."""
    inc_id = f"inc-drift-20261204-{index:02d}"
    binding_id = f"retired-runtime-persona-retired-{index:03d}" if stale else trader["binding_id"]
    runtime_id = f"retired-runtime-persona-retired-{index:03d}" if stale else trader["runtime_id"]
    persona_id = f"persona-retired-{index:03d}" if stale else trader["persona_id"]
    evidence_refs = [
        f"evidence://tenant-dev/reconciliation/{runtime_id}/ref-{index:02d}-{i:04d}-verified"
        for i in range(340)
    ]
    reconciliation_ids = [
        f"recon-run-{runtime_id}-20261204-{index:02d}-{i:04d}-chk"
        for i in range(240)
    ]
    telemetry_event_ids = [
        f"tel-evt-{runtime_id}-20261204-{index:02d}-{i:04d}-seq"
        for i in range(140)
    ]
    return {
        "id": inc_id,
        "incident_id": inc_id,
        "tenant_id": "tenant-dev",
        "status": "open",
        "severity": "high" if not stale else "medium",
        "priority": "high" if not stale else "medium",
        "kind": "reconciliation_drift",
        "title": f"Reconciliation drift detected on {trader['name']} ({runtime_id})",
        "summary": f"Observed ledger mismatch across {len(reconciliation_ids)} reconciliation checks.",
        "persona_id": persona_id,
        "runtime_id": runtime_id,
        "binding_id": binding_id,
        "strategy_id": trader["strategy_id"],
        "metric": "position_delta_notional",
        "observed": 1250.0 + index * 10,
        "threshold": 500.0,
        "comparator": ">",
        "occurrence_count": 140,
        "created_at": f"2026-12-03T0{(index % 9) + 1}:15:00Z",
        "updated_at": "2026-12-04T07:30:00Z",
        "first_seen_at": f"2026-11-28T0{(index % 9) + 1}:15:00Z",
        "last_seen_at": "2026-12-04T07:30:00Z",
        "evidence_refs": evidence_refs,
        "reconciliation_ids": reconciliation_ids,
        "telemetry_event_ids": telemetry_event_ids,
        "reconciliation_summary": {
            "drift_checks": [
                {
                    "check_id": f"drift-{index:02d}-{j:02d}",
                    "runtime_id": runtime_id,
                    "symbol": f"{trader['symbol']}.TWSE",
                    "expected_qty": trader["qty"],
                    "observed_qty": trader["qty"],
                    "notional_delta": 1250.0,
                    "source": "reconciliation_drift_detector",
                }
                for j in range(42)
            ]
        },
    }


def _structured_persona_metadata(
    pid: str,
    tenant_id: str,
    *,
    retired: bool,
    base_meta: Dict[str, Any],
) -> Dict[str, Any]:
    """Structured nested persona metadata matching hosted JSON node density (~8 KB/row)."""
    meta = dict(base_meta)
    meta["traits"] = {
        "style": "tw_equity_daily_momentum",
        "risk_tier": "paper_conservative",
        "constraints": [
            {"code": f"constraint-{j:02d}", "limit": 0.05 * (j + 1), "enforced": True, "scope": "paper"}
            for j in range(18)
        ],
        "notes": [f"Recorded research constraint note {j:02d} for {pid}." for j in range(24)],
    }
    meta["provisioning_authoritative_readback"] = {
        "persona_id": pid,
        "tenant_id": tenant_id,
        "runtime_binding_id": meta.get("runtime_binding_id"),
        "status": "retired" if retired else "succeeded",
        "first_evaluation_schedule": {
            "status": "registered",
            "cadence": "daily",
            "timezone": "Asia/Taipei",
            "job_id": f"cron-daily-{pid}",
        },
        "owner_receipts": [
            {"step": step, "status": "ok", "receipt_id": f"rcpt-{step}-{pid}", "verified": True}
            for step in ("persona", "capital_pool", "binding", "deployment_plan", "runtime_binding", "cron")
        ],
    }
    return meta


def calibrated_control_room_dataset() -> Dict[str, Any]:
    """Calibrated hosted-dev dataset (2026-12-04 0f3c8acc0) extending hosted_scale_dataset().

    Matches hosted table counts and payload shapes:
    - persona.personas: 175 visible in directory (3 trading + 1 servant + 171 retired; 178 DB rows)
    - bff.persona_provisioning: 170 rows totaling ~9.7 MB (~57 KB/row raw) via Postgres directory path
    - runtime_bindings / capital_pools / bindings / deployment_plans: 175 rows (4 active + 171 retired)
    - telemetry_summaries: 3 active runtimes (2 with 13.5 KB positions carrying mark_lineage +
      mark_calendar_evidence, 1 with 0 positions), quarter_equity_observations with 36 valuation_gaps,
      order_execution_observations, 512 recent_lifecycle_event_ids, committed_position_snapshot
    - trade_journey_projection: 158,105 journeys / 1,074,997 stages via real ProjectionPage reader
    - incidents: 8 open (4 active + 4 stale -> ~15.4-16.1 KB attention, ~71 KB/incident -> ~215 KB / 3 items)
    - meetings: 9 meetings including 2 REVIEW + 2 insufficient_participants refusals (4 inbox items)
    - governance approvals (180 historical, 0 pending) + evolution decisions (120 historical, 0 decidable)
    - data_sources: 35 items (~7.5 KB summary)
    - governance.rollbacks: 0; agora.agora_evidence_inbox: 274
    - 5 list-supporting job sources for shell-summary
    """
    base = hosted_scale_dataset(retired=171)
    tenant_id = "tenant-dev"

    # Enrich personas with structured nested metadata (replacing flat repeated string)
    for row in base["personas"]:
        retired = row.get("state") == "retired"
        row["metadata"] = _structured_persona_metadata(
            row["persona_id"],
            tenant_id,
            retired=retired,
            base_meta=row.get("metadata") or {},
        )

    # Add 1 active non-trading servant runtime binding + pool/binding/plan so total = 175 (4 active + 171 retired)
    servant_pid = "agora-servant-799a3ce8c021b91cbb54"
    base["capital_pools"].append({
        "id": "pool-agora-servant",
        "capital_pool_id": "pool-agora-servant",
        "pool_id": "pool-agora-servant",
        "persona_id": servant_pid,
        "tenant_id": tenant_id,
        "name": "Agora Servant Non-Trading Pool",
        "status": "active",
        "mode": "paper",
        "currency": "TWD",
        "nav": 0.0,
        "cash": 0.0,
        "budget": 0.0,
    })
    base["bindings"].append({
        "id": "bind-agora-servant",
        "binding_id": "bind-agora-servant",
        "persona_id": servant_pid,
        "capital_pool_id": "pool-agora-servant",
        "tenant_id": tenant_id,
        "status": "active",
        "validity": "active",
        "deployment_stage": "paper",
    })
    base["deployment_plans"].append({
        "id": "plan-agora-servant",
        "plan_id": "plan-agora-servant",
        "persona_id": servant_pid,
        "capital_pool_id": "pool-agora-servant",
        "tenant_id": tenant_id,
        "status": "active",
        "deployment_stage": "paper",
    })
    base["runtime_bindings"].append({
        "id": "rb-agora-servant",
        "runtime_binding_id": "rb-agora-servant",
        "binding_id": "rb-agora-servant",
        "plan_id": "plan-agora-servant",
        "runtime_id": "rt-agora-servant",
        "persona_id": servant_pid,
        "capital_pool_id": "pool-agora-servant",
        "tenant_id": tenant_id,
        "status": "running",
        "state": "running",
        "deployment_mode": "paper",
        "deployment_stage": "paper",
        "updated_at": "2026-12-04T07:30:00Z",
    })

    # Add 24 ended monitoring sessions matching paper_fleet_reconciler.snapshot(include_ended=True)
    for idx in range(24):
        ended_sess = {
            "id": f"sess-ended-{idx:03d}",
            "session_id": f"sess-ended-{idx:03d}",
            "persona_id": f"persona-retired-{idx:03d}",
            "runtime_id": f"retired-runtime-persona-retired-{idx:03d}",
            "runtime_binding_id": f"retired-runtime-persona-retired-{idx:03d}",
            "tenant_id": tenant_id,
            "status": "ended",
            "state": "ended",
            "active": False,
            "session_type": "paper_runtime_monitoring",
            "deployment_stage": "paper",
            "started_at": "2026-11-15T01:00:00Z",
            "ended_at": "2026-11-20T05:30:00Z",
            "ended_reason": "binding_retired",
            "last_heartbeat_at": "2026-11-20T05:30:00Z",
        }
        base["paper_sessions"].append(ended_sess)

    # Calibrated telemetry_summaries: 2 runtimes with 13.5 KB positions (mark_lineage + mark_calendar_evidence),
    # 1 runtime with 0 positions (matching cockpit_r6 runtime_rows[0] = 7.3 KB, [1]/[2] = ~34 KB each),
    # plus full 2-quarter quarter_equity_observations (36 valuation gaps), order_execution_observations,
    # 512 recent_lifecycle_event_ids, and committed_position_snapshot.
    calibrated_summaries: List[Dict[str, Any]] = []
    for idx, trader in enumerate(TRADERS):
        rt_id = trader["runtime_id"]
        rb_id = trader["binding_id"]
        pid = trader["persona_id"]
        mark_price = round((trader["portfolio_value"] - trader["cash"]) / trader["qty"], 4)
        positions = [_hosted_calibrated_position(trader)] if idx in (0, 1) else []
        q_obs = _hosted_quarter_equity_observations(trader, mark_price)
        latest_q = next(item for item in reversed(q_obs) if item.get("status") == "known")
        order_obs = [
            {
                "runtime_id": rt_id,
                "binding_id": rb_id,
                "order_id": f"ord-{rt_id}-{j:03d}",
                "event_id": f"evt-ord-{rt_id}-{j:03d}",
                "event_type": "paper_fill_simulated" if j % 2 == 0 else "order_submitted",
                "as_of": f"2026-11-{(j % 20) + 5:02d}T02:15:00Z",
                "symbol": f"{trader['symbol']}.TWSE",
                "quantity": max(1, trader["qty"] // 3),
                "price": trader["avg_price"],
            }
            for j in range(15)
        ]
        summary_row = dict(base["telemetry_summaries"][idx])
        summary_row.update({
            "position_count": len(positions),
            "positions": positions,
            "committed_position_snapshot": {
                "as_of": "2026-12-03T05:30:00Z",
                "position_count": len(positions),
                "positions": copy.deepcopy(positions),
            },
            "quarter_equity_observation": latest_q,
            "quarter_equity_observations": q_obs,
            "order_execution_observations": order_obs,
            "recent_lifecycle_event_ids": [f"evt-lc-{rt_id}-{j:04d}" for j in range(512)],
            "paper_account_lineage_binding_ids": [rb_id],
            "performance_context": {
                "quarter_equity_observation": latest_q,
                "latest_quarter_equity": latest_q,
            },
            "collected_at": "2026-12-04T07:30:00Z",
            "updated_at": "2026-12-04T07:30:00Z",
        })
        calibrated_summaries.append(summary_row)
    base["telemetry_summaries"] = calibrated_summaries

    # 8 open incidents (4 active on current trading bindings + 4 stale on retired bindings)
    base["incidents"] = [
        _hosted_calibrated_incident(i, TRADERS[i % len(TRADERS)], stale=(i >= 4))
        for i in range(8)
    ]

    # 9 meetings including 2 REVIEW + 2 insufficient_participants refusals (= 4 inbox items, matching cockpit_r6)
    meetings: List[Dict[str, Any]] = []
    for i in range(9):
        trader = TRADERS[i % len(TRADERS)]
        m: Dict[str, Any] = {
            "meeting_id": f"mtg-20261204-{i:02d}",
            "tenant_id": tenant_id,
            "meeting_type": "weekly_review",
            "status": "closed",
            "outcome": "APPROVE",
            "chair_persona_id": trader["persona_id"],
            "persona_id": trader["persona_id"],
            "title": f"Weekly review {trader['name']} #{i:02d}",
            "created_at": f"2026-12-03T0{i + 1}:00:00Z",
            "closed_at": f"2026-12-03T0{i + 1}:30:00Z",
            "updated_at": f"2026-12-04T0{min(i + 1, 7)}:00:00Z",
            "summary": "Weekly review meeting synthesis record. " * 20,
        }
        if i in (0, 1):
            m["outcome"] = "REVIEW"
            m["status"] = "REVIEW"
            m["requires_human_review"] = True
        elif i in (2, 3):
            m["status"] = "refused"
            m["outcome"] = "REFUSED"
            m["reason"] = "insufficient_participants"
            m["refusal_reason"] = "insufficient_participants"
        meetings.append(m)
    base["meetings"] = meetings

    # 180 historical terminal approvals (0 pending) + 120 historical terminal evolution decisions (0 decidable)
    base["approvals"] = [
        {
            "id": f"apv-hist-{i:04d}",
            "decision_id": f"apv-hist-{i:04d}",
            "tenant_id": tenant_id,
            "decision_type": "risk_policy_change" if i % 2 == 0 else "paper_enrollment",
            "decision_state": "approved" if i % 3 != 0 else "rejected",
            "status": "approved" if i % 3 != 0 else "rejected",
            "outcome": "approved" if i % 3 != 0 else "rejected",
            "title": f"Historical governance approval #{i:04d}",
            "rationale": f"Completed governance approval record #{i:04d} with audit context. " * 4,
            "risk_level": "medium",
            "priority": "medium",
            "submitted_by": "persona-controller",
            "submitted_at": f"2026-11-{(i % 28) + 1:02d}T03:00:00Z",
            "updated_at": f"2026-11-{(i % 28) + 1:02d}T04:00:00Z",
            "governance_chain": {"target_type": "CapitalPool", "target_id": TRADERS[i % 3]["pool_id"]},
            "evidence_refs": [f"ev://gov/hist-{i:04d}-{k}" for k in range(4)],
        }
        for i in range(180)
    ]
    base["evolution_decisions"] = [
        {
            "id": f"evo-hist-{i:04d}",
            "decision_id": f"evo-hist-{i:04d}",
            "item_id": f"evo-hist-{i:04d}",
            "tenant_id": tenant_id,
            "item_type": "EvolutionDecision",
            "decision_state": "approved" if i % 2 == 0 else "rejected",
            "status": "approved" if i % 2 == 0 else "rejected",
            "title": f"Historical evolution decision #{i:04d}",
            "summary": f"Archived evolution decision #{i:04d} summary. " * 4,
            "risk_level": "medium",
            "priority": "medium",
            "persona_id": TRADERS[i % 3]["persona_id"],
            "submitted_at": f"2026-11-{(i % 28) + 1:02d}T06:00:00Z",
            "updated_at": f"2026-11-{(i % 28) + 1:02d}T07:00:00Z",
        }
        for i in range(120)
    ]

    # 35 data sources matching hosted data-sources/summary?page_size=200 (~7.5 KB, 35 items)
    base["data_sources"] = _hosted_data_sources(35)
    base["rollbacks"] = []
    base["evidence_inbox_total"] = 274

    # 5 list-supporting job sources for shell-summary (4 unbounded + 1 bounded)
    def _make_jobs(prefix: str, id_field: str, count: int) -> List[Dict[str, Any]]:
        return [
            {
                id_field: f"{prefix}-{j:04d}",
                "tenant_id": tenant_id,
                "status": "running" if j == 0 else "completed",
                "title": f"{prefix} job #{j:04d}",
                "created_at": f"2026-12-03T{(j % 24):02d}:00:00Z",
                "updated_at": f"2026-12-04T0{(j % 7) + 1}:00:00Z",
                "metadata": {"source": prefix, "attempt": 1, "symbol": TRADERS[j % 3]["symbol"]},
            }
            for j in range(count)
        ]

    base["jobs_by_source"] = {
        "research_orchestrator": _make_jobs("orch-run", "run_id", 120),
        "research_worker_gateway": _make_jobs("worker-job", "job_id", 80),
        "training_session": _make_jobs("train-job", "job_id", 40),
        "policy_learning": _make_jobs("policy-job", "job_id", 30),
        "source_ingestion": _make_jobs("ingest-run", "ingest_run_id", 25),
    }
    base["research_tickets"] = []
    return base


class HostedScalePostgresProvisioningLedger:
    """In-memory cursor adapter driving real PostgresPersonaProvisioningStore.list_for_directory().

    Holds 170 rows totaling ~9.7 MB (~57 KB/row raw in bff.persona_provisioning) and applies
    the SQL _DIRECTORY_COLUMNS projection so BFF exercises real _directory_record, _directory_size,
    cache retention, and deepcopy(cached[1]).
    """

    def __init__(self, personas: List[Dict[str, Any]], *, row_count: int = 170) -> None:
        from services.control_plane.bff.persona_provisioning import PostgresPersonaProvisioningStore

        self.calls = 0
        self.revision = 1
        self.raw_total_bytes = 0
        self._projected_rows: List[tuple[Any, ...]] = []
        raw_filler = "x" * 52_000  # models ~57 KB/row raw JSONB receipts dropped in SQL
        for row in personas[:row_count]:
            meta = row.get("metadata") or {}
            state = str(meta.get("provisioning_status") or ("retired" if row.get("state") == "retired" else "succeeded"))
            req_payload = {
                "name": row["name"],
                "requested_by": "pantheon-paper-ops",
                "archetype": meta.get("archetype", "momentum"),
                "risk_level": "low",
                "budget": 100000,
                "traits": meta.get("traits") or {},
            }
            full_refs = {
                "runtime_binding_id": meta.get("runtime_binding_id"),
                "runtime_id": meta.get("runtime_id"),
                "authoritative_readback": meta.get("provisioning_authoritative_readback") or {},
                "provisioning_readback_started_at": "2026-11-18T01:00:00Z",
                "requested_risk_profile_provenance": {"source": "default_paper", "profile": "conservative"},
                "capital_pool_risk_policy_resolution": {"status": "resolved", "policy_ref": "policy://risk/paper-default-v1"},
                "owner_step_receipts_archive": raw_filler,
            }
            full_result = {
                "paper_running": state == "succeeded",
                "status": "paper_running" if state == "succeeded" else state,
                "audit_blob": raw_filler[:4000],
            }
            self.raw_total_bytes += (
                len(json.dumps(req_payload))
                + len(json.dumps(full_refs))
                + len(json.dumps(full_result))
            )
            # SQL _DIRECTORY_COLUMNS projection keeps only _DIRECTORY_REFERENCE_KEYS & _FLEET_RESULT_KEYS
            proj_refs = {
                k: ({} if k == "authoritative_readback" and isinstance(v, dict) else v)
                for k, v in full_refs.items()
                if k in PostgresPersonaProvisioningStore._DIRECTORY_REFERENCE_KEYS
            }
            proj_result = {
                k: v for k, v in full_result.items()
                if k in PostgresPersonaProvisioningStore._FLEET_RESULT_KEYS
            }
            self._projected_rows.append((
                row.get("tenant_id", "tenant-dev"),
                "create-" + row["persona_id"],
                "hash-" + row["persona_id"],
                row["name"],
                row["persona_id"],
                json.dumps(req_payload),
                state,
                state,
                json.dumps(proj_refs),
                json.dumps(proj_result),
                None,
                None,
                "2026-10-20T09:00:00Z",
            ))

        outer = self

        class _Cursor:
            def __init__(self) -> None:
                self._one: Any = None
                self._all: List[Any] = []

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def execute(self, sql: str, params: Any = ()) -> None:
                if "SELECT revision FROM" in sql:
                    self._one = (outer.revision,)
                elif "SELECT " in sql and "FROM " in sql:
                    outer.calls += 1
                    tenant = params[0] if params else None
                    self._all = [
                        r for r in outer._projected_rows
                        if tenant is None or r[0] == tenant
                    ]

            def fetchone(self) -> Any:
                return self._one

            def fetchall(self) -> List[Any]:
                return list(self._all)

        class _Conn:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def cursor(self) -> _Cursor:
                return _Cursor()

        from collections import OrderedDict
        store = object.__new__(PostgresPersonaProvisioningStore)
        store.dsn = "fixture://bff.persona_provisioning"
        store.schema = "bff"
        store._connect = lambda _dsn: _Conn()
        store._directory_lock = threading.Lock()
        store._directory_cache = OrderedDict()
        store._directory_cache_bytes = 0
        store._directory_oversized_stamp = None
        self.store = store


class HostedScaleJourneyProjectionReader:
    """Read-only Trade Journey projection reader modeling 158,105 journeys / 1,074,997 stages."""

    def __init__(self) -> None:
        from services.trade_journey.materializer import JourneyProjection

        self.calls = 0
        self.total_journeys = 158_105
        self.total_stages = 1_074_997
        self._by_runtime: Dict[str, Any] = {}
        for idx, trader in enumerate(TRADERS):
            rt_id = trader["runtime_id"]
            rb_id = trader["binding_id"]
            pid = trader["persona_id"]
            sym = f"{trader['symbol']}.TWSE"
            jid = f"jrn-{rt_id}-20261204-0001"
            evt_id = f"evt-fill-{rt_id}-20261204-0001"
            timeline = [
                {
                    "source_event_id": f"evt-sig-{rt_id}-001",
                    "stage_name": "signal_generation",
                    "stage_status": "completed",
                    "stage_ordinal": 7,
                    "occurred_at": "2026-12-04T01:05:00Z",
                    "recorded_at": "2026-12-04T01:05:01Z",
                    "contract_fields": {"symbol": sym, "action": "buy", "side": "buy", "quantity": trader["qty"]},
                    "evidence_references": [],
                },
                {
                    "source_event_id": f"evt-dec-{rt_id}-001",
                    "stage_name": "trade_decision",
                    "stage_status": "completed",
                    "stage_ordinal": 8,
                    "occurred_at": "2026-12-04T01:05:05Z",
                    "recorded_at": "2026-12-04T01:05:06Z",
                    "contract_fields": {"symbol": sym, "action": "buy", "side": "buy", "quantity": trader["qty"]},
                    "evidence_references": [],
                },
                {
                    "source_event_id": evt_id,
                    "stage_name": "fill_management",
                    "stage_status": "completed",
                    "stage_ordinal": 12,
                    "occurred_at": "2026-12-04T01:06:00Z",
                    "recorded_at": "2026-12-04T01:06:01Z",
                    "contract_fields": {
                        "symbol": sym,
                        "side": "buy",
                        "action": "buy",
                        "quantity": trader["qty"],
                        "requested_quantity": trader["qty"],
                        "price": trader["avg_price"],
                        "currency": "TWD",
                        "submitted_to_broker": True,
                    },
                    "evidence_references": [],
                },
            ]
            self._by_runtime[rt_id] = JourneyProjection(
                journey_id=jid,
                tenant_id="tenant-dev",
                environment="paper",
                timeline=timeline,
                snapshot={
                    "status": "completed",
                    "current_stage": "fill_management",
                    "symbol": sym,
                    "side": "buy",
                    "quantity": trader["qty"],
                    "first_occurred_at": "2026-12-04T01:05:00Z",
                    "last_occurred_at": "2026-12-04T01:06:00Z",
                    "identifiers": {
                        "tenant_id": ["tenant-dev"],
                        "runtime_id": [rt_id],
                        "binding_id": [rb_id],
                        "persona_id": [pid],
                        "strategy_id": [trader["strategy_id"]],
                    },
                    "outcome": {
                        "status": "completed",
                        "reason_code": None,
                        "source_event_id": evt_id,
                        "submitted_to_broker": True,
                        "reason_detail": {
                            "requested_quantity": trader["qty"],
                            "currency": "TWD",
                            "side": "buy",
                        },
                    },
                },
            )

    def page_journeys(
        self,
        *,
        tenant_id: str,
        environment: str,
        filters: Optional[Dict[str, Any]] = None,
        page_size: int = 50,
        sort: str = "updated_at_desc",
        page_token: Optional[str] = None,
    ) -> Any:
        from services.control_plane.bff.trade_journey_projection_store import ProjectionPage

        self.calls += 1
        rt_id = str((filters or {}).get("runtime_id") or "")
        proj = self._by_runtime.get(rt_id)
        if proj is None or tenant_id != "tenant-dev" or environment != "paper":
            return ProjectionPage(items=[], next_page_token=None, total=0)
        return ProjectionPage(items=[proj], next_page_token=None, total=self.total_journeys // 3)


@pytest.fixture
def calibrated_control_room_client(monkeypatch, tmp_path, _saved_evaluator_result_stub):
    """Calibrated hosted-scale TestClient exercising all six control-room reads & real owner paths."""
    source._setup_env.__wrapped__(monkeypatch)
    monkeypatch.setattr(ps, "_pm12_current_quarter_id", lambda _snapshot_at: "2026-Q4")  # fixture data is 2026-Q4
    dataset = calibrated_control_room_dataset()
    prov_ledger = HostedScalePostgresProvisioningLedger(dataset["personas"], row_count=170)
    journey_reader = HostedScaleJourneyProjectionReader()
    monkeypatch.setattr(ps, "_persona_provisioning_store", lambda: prov_ledger.store)
    ooda_file = tmp_path / "ooda_packets.json"
    _write_hosted_ooda_packets(ooda_file)
    monkeypatch.setenv("PANTHEON_BFF_OODA_PACKET_STORE", str(ooda_file))

    server = HostedScaleOwnerServer(dataset)
    server.ledger = prov_ledger
    server.provisioning_store = prov_ledger.store
    server.journey_reader = journey_reader
    server.start()
    base_url = f"http://127.0.0.1:{server.port}"
    for env_key in (
        "PANTHEON_SOURCE_INGEST_URL",
        "PANTHEON_SOURCE_INGEST_API_URL",
        "SOURCE_INGEST_SERVICE_URL",
        "PANTHEON_INCIDENTS_API_URL",
        "PANTHEON_GOVERNANCE_API_URL",
        "PANTHEON_EVOLUTION_API_URL",
        "PANTHEON_CONSULTATION_API_URL",
        "PANTHEON_RESEARCH_WORKER_GATEWAY_API_URL",
        "PANTHEON_RESEARCH_ORCHESTRATOR_API_URL",
        "PANTHEON_TRAINING_SESSION_API_URL",
        "PANTHEON_POLICY_LEARNING_API_URL",
    ):
        monkeypatch.setenv(env_key, base_url)
    monkeypatch.setenv("EVOLUTION_AUTH_TOKEN", "local-fixture-evolution-token")

    original = source.compose_bff_app

    def compose(**kwargs):
        def resolve(name, deps):
            if hasattr(deps.read_surface, "_trade_journey_projection_reader_override"):
                pass
            deps.read_surface._trade_journey_projection_reader_override = journey_reader
            if name == "_build_management_cockpit_payload":
                server.cockpit_service = ManagementService(read_store=deps.read_surface)
                return lambda **kw: server.cockpit_service.get_management_cockpit(**kw)
            if name == "_build_operator_alerts_payload":
                if not hasattr(server, "cockpit_service"):
                    server.cockpit_service = ManagementService(read_store=deps.read_surface)
                return lambda snap=None, **_kw: server.cockpit_service.get_operator_alerts(snapshot_at=snap)
            return source.resolve_with_stand_ins(name, deps)

        return original(dependency_resolver=resolve)

    monkeypatch.setattr(source, "compose_bff_app", compose)
    client = source._build_client(server, monkeypatch)

    # Seed evaluator saved results once, then restore production _pm12_attach_ranking_snapshot
    wrapper = ps._pm12_attach_ranking_snapshot
    if hasattr(wrapper, "__closure__") and wrapper.__closure__:
        closure_vars = inspect.getclosurevars(wrapper).nonlocals
        if "attach" in closure_vars:
            for route in CONTROL_ROOM_SIX_ROUTES:
                assert client.get(route, headers={"Authorization": source._make_auth_header()}).status_code == 200
            monkeypatch.setattr(ps, "_pm12_attach_ranking_snapshot", closure_vars["attach"])

    _clear_all_caches(server)
    yield client, server
    server.stop()
    _clear_all_caches(server)


def test_hosted_scale_fixture_solo_and_concurrent_profile(hosted_scale_client):
    """AC1/AC4: Measure solo cold bytes & CPU order and concurrent cold profile on hosted-scale fixture."""
    client, server = hosted_scale_client
    auth = {"Authorization": source._make_auth_header()}
    routes = CONTROL_ROOM_ROUTES_FULL_DS

    # 1. Solo cold measurements (median of 3)
    solo: Dict[str, Any] = {}
    for route in routes:
        cpus: List[float] = []
        walls: List[float] = []
        last_bytes = 0
        last_body: Dict[str, Any] = {}
        last_counts: Dict[str, int] = {}
        for _ in range(3):
            _clear_all_caches(server)
            t0_cpu = time.process_time()
            t0_srv = server.server_cpu_seconds
            t0_wall = time.perf_counter()
            resp = client.get(route, headers=auth)
            walls.append(time.perf_counter() - t0_wall)
            cpus.append(max(0.0, (time.process_time() - t0_cpu) - (server.server_cpu_seconds - t0_srv)))
            assert resp.status_code == 200, (route, resp.text)
            last_bytes = len(resp.content)
            last_body = resp.json()
            last_counts = server.snapshot_counts()
        entry: Dict[str, Any] = {
            "bytes": last_bytes,
            "median_cpu_seconds": statistics.median(cpus),
            "median_wall_seconds": statistics.median(walls),
            "cpus": cpus,
            "owner_calls": last_counts,
        }
        if route == "/bff/management/cockpit":
            data = last_body.get("data") or {}
            entry["section_bytes"] = {
                k: len(json.dumps(v, ensure_ascii=False).encode("utf-8"))
                for k, v in data.items()
            }
            hi_items = (((data.get("human_inbox") or {}).get("data") or {}).get("items")) or []
            entry["human_inbox_item_count"] = len(hi_items)
            tp_rows = (data.get("trading_pulse") or {}).get("runtime_rows") or []
            entry["trading_pulse_runtime_rows"] = len(tp_rows)
            entry["cockpit_surfaces"] = (last_body.get("meta") or {}).get("surfaces") or {}
        elif route == "/bff/management/data-sources":
            items = (last_body.get("data") or {}).get("items") or []
            entry["item_count"] = len(items)
        elif route in ("/bff/management/quarterly-ranking", "/bff/management/portfolio-book"):
            items = (last_body.get("data") or {}).get("items") or []
            entry["item_count"] = len(items)
        solo[route] = entry

    # 2. Concurrent cold profile of control room routes
    local = threading.local()
    fn_rows = defaultdict(lambda: defaultdict(lambda: [0, 0.0]))

    def trace(frame, event, arg):
        if event not in ("call", "return"):
            return
        stack = getattr(local, "stack", None)
        if stack is None:
            stack = local.stack = []
        if event == "call":
            stack.append([frame.f_code, time.thread_time(), 0.0, _profile_route.get()])
        elif stack and stack[-1][0] is frame.f_code:
            code, started, children, r = stack.pop()
            elapsed = time.thread_time() - started
            if stack:
                stack[-1][2] += elapsed
            if r and (
                ("/services/" in code.co_filename and "/tests/" not in code.co_filename)
                or "/json/encoder.py" in code.co_filename
                or code.co_filename.endswith("/copy.py")
            ):
                key = f"{code.co_filename.split('/bff/')[-1]}:{code.co_firstlineno}:{code.co_name}"
                item = fn_rows[r][key]
                item[0] += 1
                item[1] += max(0.0, elapsed - children)

    def get_traced(route: str):
        token = _profile_route.set(route)
        try:
            t0 = time.perf_counter()
            resp = client.get(route, headers=auth)
            assert resp.status_code == 200, (route, resp.text)
            return route, {
                "status": resp.status_code,
                "wall_seconds": time.perf_counter() - t0,
                "bytes": len(resp.content),
                "payload": stable(resp.json()),
            }
        finally:
            _profile_route.reset(token)

    _clear_all_caches(server)
    threading.setprofile_all_threads(trace)
    t0_cpu = time.process_time()
    try:
        with ThreadPoolExecutor(max_workers=len(routes)) as pool:
            concurrent_results = dict(pool.map(get_traced, routes))
    finally:
        threading.setprofile_all_threads(None)
    concurrent_cpu = time.process_time() - t0_cpu
    concurrent_owner_calls = server.snapshot_counts()

    for r, counts in fn_rows.items():
        concurrent_results[r]["attributed_self_cpu_seconds"] = sum(v[1] for v in counts.values())
        concurrent_results[r]["top_functions"] = sorted(
            ({"function": k, "calls": v[0], "self_cpu_seconds": round(v[1], 6)} for k, v in counts.items()),
            key=lambda x: x["self_cpu_seconds"],
            reverse=True,
        )[:20]

    # 3. Diagnostic: control-room + 4 app-shell reads together
    all_diag_routes = routes + APP_SHELL_ROUTES
    fn_rows_diag = defaultdict(lambda: defaultdict(lambda: [0, 0.0]))

    def trace_diag(frame, event, arg):
        if event not in ("call", "return"):
            return
        stack = getattr(local, "stack", None)
        if stack is None:
            stack = local.stack = []
        if event == "call":
            stack.append([frame.f_code, time.thread_time(), 0.0, _profile_route.get()])
        elif stack and stack[-1][0] is frame.f_code:
            code, started, children, r = stack.pop()
            elapsed = time.thread_time() - started
            if stack:
                stack[-1][2] += elapsed
            if r and (
                ("/services/" in code.co_filename and "/tests/" not in code.co_filename)
                or "/json/encoder.py" in code.co_filename
                or code.co_filename.endswith("/copy.py")
            ):
                key = f"{code.co_filename.split('/bff/')[-1]}:{code.co_firstlineno}:{code.co_name}"
                item = fn_rows_diag[r][key]
                item[0] += 1
                item[1] += max(0.0, elapsed - children)

    def get_diag(route: str):
        token = _profile_route.set(route)
        try:
            t0 = time.perf_counter()
            resp = client.get(route, headers=auth)
            return route, {
                "status": resp.status_code,
                "wall_seconds": time.perf_counter() - t0,
                "bytes": len(resp.content),
            }
        finally:
            _profile_route.reset(token)

    _clear_all_caches(server)
    threading.setprofile_all_threads(trace_diag)
    t0_diag = time.process_time()
    try:
        with ThreadPoolExecutor(max_workers=len(all_diag_routes)) as pool:
            diag_results = dict(pool.map(get_diag, all_diag_routes))
    finally:
        threading.setprofile_all_threads(None)
    diag_cpu = time.process_time() - t0_diag
    for r, counts in fn_rows_diag.items():
        if r in diag_results:
            diag_results[r]["attributed_self_cpu_seconds"] = sum(v[1] for v in counts.values())
            diag_results[r]["top_functions"] = sorted(
                ({"function": k, "calls": v[0], "self_cpu_seconds": round(v[1], 6)} for k, v in counts.items()),
                key=lambda x: x["self_cpu_seconds"],
                reverse=True,
            )[:10]

    # 4. Post-fix 5-route control-room read set with /bff/management/data-sources/summary (cold & warm, unprofiled)
    summary_ds_cold_cpus: List[float] = []
    summary_ds_warm_cpus: List[float] = []
    summary_ds_cold_routes: Dict[str, Any] = {}
    summary_ds_warm_routes: Dict[str, Any] = {}
    summary_ds_cold_owner_calls: Dict[str, int] = {}
    summary_ds_warm_owner_calls: Dict[str, int] = {}

    def _run_concurrent_unprofiled(target_routes: Tuple[str, ...]) -> Tuple[float, Dict[str, Any], Dict[str, int]]:
        def _hit(r: str):
            t0 = time.perf_counter()
            resp = client.get(r, headers=auth)
            assert resp.status_code == 200, (r, resp.text)
            return r, {"wall_seconds": time.perf_counter() - t0, "bytes": len(resp.content)}
        t0_c = time.process_time()
        t0_s = server.server_cpu_seconds
        with ThreadPoolExecutor(max_workers=len(target_routes)) as pool:
            res = dict(pool.map(_hit, target_routes))
        cpu_used = max(0.0, (time.process_time() - t0_c) - (server.server_cpu_seconds - t0_s))
        return cpu_used, res, server.snapshot_counts()

    for _ in range(3):
        _clear_all_caches(server)
        c_cpu, summary_ds_cold_routes, summary_ds_cold_owner_calls = _run_concurrent_unprofiled(CONTROL_ROOM_ROUTES_SUMMARY_DS)
        summary_ds_cold_cpus.append(c_cpu)
        server.reset_counts()
        w_cpu, summary_ds_warm_routes, summary_ds_warm_owner_calls = _run_concurrent_unprofiled(CONTROL_ROOM_ROUTES_SUMMARY_DS)
        summary_ds_warm_cpus.append(w_cpu)

    out_path = os.getenv("HOSTED_SCALE_PROFILE_OUTPUT")
    if out_path:
        save = {
            "solo": solo,
            "concurrent_control_room": {
                "process_cpu_seconds": concurrent_cpu,
                "owner_calls": concurrent_owner_calls,
                "routes": {
                    r: {k: v for k, v in d.items() if k != "payload"}
                    for r, d in concurrent_results.items()
                },
            },
            "concurrent_control_room_summary_ds_cold": {
                "median_bff_cpu_seconds": statistics.median(summary_ds_cold_cpus),
                "cpus": summary_ds_cold_cpus,
                "owner_calls": summary_ds_cold_owner_calls,
                "routes": summary_ds_cold_routes,
                "cache_bytes": ds_mod._DATA_SOURCES_SUMMARY_CACHE.bytes,
                "cache_entries": len(ds_mod._DATA_SOURCES_SUMMARY_CACHE.entries),
            },
            "concurrent_control_room_summary_ds_warm": {
                "median_bff_cpu_seconds": statistics.median(summary_ds_warm_cpus),
                "cpus": summary_ds_warm_cpus,
                "owner_calls": summary_ds_warm_owner_calls,
                "routes": summary_ds_warm_routes,
            },
            "concurrent_with_shell_diagnosis": {
                "process_cpu_seconds": diag_cpu,
                "routes": diag_results,
            },
        }
        Path(out_path).write_text(json.dumps(save, indent=2, ensure_ascii=False))

    payloads_out = os.getenv("HOSTED_SCALE_PAYLOADS_OUTPUT")
    if payloads_out:
        Path(payloads_out).write_text(
            json.dumps({r: d["payload"] for r, d in concurrent_results.items()}, indent=2, ensure_ascii=False)
        )


def test_cockpit_human_inbox_embed_compact_and_full_inbox_unchanged(hosted_scale_client):
    """AC2: Cockpit embeds only compact 8-field human_inbox items (never details/evidence_refs/
    reconciliation_ids/telemetry_event_ids), while GET /bff/management/human-inbox and
    GET /bff/management/human-inbox/{item_id} keep all full fields unchanged.
    """
    client, server = hosted_scale_client
    auth = {"Authorization": source._make_auth_header()}
    _clear_all_caches(server)

    cockpit_resp = client.get("/bff/management/cockpit", headers=auth)
    assert cockpit_resp.status_code == 200, cockpit_resp.text
    cockpit_body = cockpit_resp.json()
    assert len(cockpit_resp.content) < 160_000, f"cockpit still oversized: {len(cockpit_resp.content)} B"

    hi_embed = cockpit_body["data"]["human_inbox"]
    hi_items = hi_embed["data"]["items"]
    assert len(hi_items) == 9
    assert hi_embed["data"]["summary"]["total"] == 9
    allowed_keys = {"id", "kind", "title", "severity", "status", "created_at", "href", "evidence_count"}
    forbidden_keys = {"details", "evidence_refs", "reconciliation_ids", "telemetry_event_ids", "reconciliation_summary"}
    for item in hi_items:
        assert set(item.keys()) == allowed_keys
        assert not forbidden_keys.intersection(item.keys())
        assert isinstance(item["evidence_count"], int)
        assert item["evidence_count"] >= 0
    incident_embeds = [it for it in hi_items if it["kind"] == "incident"]
    assert len(incident_embeds) == 4
    assert all(it["evidence_count"] == 228 for it in incident_embeds)

    # Full list route remains unchanged with full details and evidence_refs
    full_resp = client.get("/bff/management/human-inbox?page_size=20", headers=auth)
    assert full_resp.status_code == 200, full_resp.text
    full_items = full_resp.json()["data"]["items"]
    assert len(full_items) == 9
    full_incident = next(it for it in full_items if it.get("source_type") == "incident")
    assert "details" in full_incident and isinstance(full_incident["details"], dict)
    assert len(full_incident["details"]["evidence_refs"]) == 228
    assert len(full_incident["details"]["reconciliation_ids"]) == 152
    assert len(full_incident["details"]["telemetry_event_ids"]) == 76

    # Full detail route remains unchanged
    detail_resp = client.get(f"/bff/management/human-inbox/{full_incident['id']}", headers=auth)
    assert detail_resp.status_code == 200, detail_resp.text
    detail_data = detail_resp.json()["data"]
    detail_item = detail_data["item"] if isinstance(detail_data.get("item"), dict) else detail_data
    assert detail_item["id"] == full_incident["id"]
    assert len(detail_item["details"]["evidence_refs"]) == 228
    assert len(detail_item["details"]["reconciliation_ids"]) == 152
    assert len(detail_item["details"]["telemetry_event_ids"]) == 76


def test_data_sources_summary_contract_and_full_routes_unchanged(hosted_scale_client):
    """AC3: Both /bff/management/data-sources/summary and /bff/management/data-sources?view=summary
    project only the 6 compact fields per source, while full data-sources and its sub-routes stay unchanged.
    """
    client, server = hosted_scale_client
    auth = {"Authorization": source._make_auth_header()}
    _clear_all_caches(server)

    summary_resp = client.get("/bff/management/data-sources/summary", headers=auth)
    assert summary_resp.status_code == 200, summary_resp.text
    assert len(summary_resp.content) < 16_000, f"summary oversized: {len(summary_resp.content)} B"
    summary_body = summary_resp.json()
    summary_items = summary_body["data"]["items"]
    assert len(summary_items) == 39
    expected_keys = {"id", "name", "status", "observed_at", "freshness", "reason"}
    for item in summary_items:
        assert set(item.keys()) == expected_keys
    assert summary_body["data"]["summary"]["total_items"] == 39
    assert summary_body["data"]["summary"]["returned_items"] == 39
    assert summary_body["meta"]["surfaces"]["data_sources"]["status"] == "ok"

    # ?view=summary returns the exact same shape and shares the cached snapshot
    view_resp = client.get("/bff/management/data-sources?view=summary", headers=auth)
    assert view_resp.status_code == 200, view_resp.text
    assert view_resp.json()["data"]["items"] == summary_items

    # Full /bff/management/data-sources and sub-routes remain unchanged
    full_resp = client.get("/bff/management/data-sources", headers=auth)
    assert full_resp.status_code == 200, full_resp.text
    assert len(full_resp.content) > 300_000
    full_items = full_resp.json()["data"]["items"]
    assert len(full_items) == 39
    sample_full = full_items[0]
    assert sample_full.get("schema_version") == "management_data_source.v2"
    assert "source_instance_id" in sample_full and "allowed_actions" in sample_full and "observed" in sample_full

    catalog_resp = client.get("/bff/management/data-sources/catalog", headers=auth)
    assert catalog_resp.status_code == 200, catalog_resp.text
    src_id = sample_full["source_instance_id"]
    for sub in (f"/bff/management/data-sources/{src_id}", f"/bff/management/data-sources/{src_id}/runs", f"/bff/management/data-sources/{src_id}/receipts"):
        sub_resp = client.get(sub, headers=auth)
        assert sub_resp.status_code == 200, (sub, sub_resp.text)


def test_data_sources_summary_cache_window_single_flight_and_unavailable_not_cached(hosted_scale_client, monkeypatch):
    """AC3: Deterministic owner-call count inside and after the 30 s cache window, single-flight on
    concurrent cold calls, and unavailable results are never cached.
    """
    client, server = hosted_scale_client
    auth = {"Authorization": source._make_auth_header()}
    now = [1000.0]
    monkeypatch.setattr(ds_mod._DATA_SOURCES_SUMMARY_CACHE, "clock", lambda: now[0])
    _clear_all_caches(server)

    # 1. Cold concurrent fan-out single-flights to 1 list_sources + 39 get_source
    with ThreadPoolExecutor(max_workers=4) as pool:
        resps = list(pool.map(lambda _: client.get("/bff/management/data-sources/summary", headers=auth), range(4)))
    assert [r.status_code for r in resps] == [200] * 4
    counts_cold = server.snapshot_counts()
    assert counts_cold.get("source_mgmt_list_sources") == 1
    assert counts_cold.get("source_mgmt_get_source") == 39
    assert counts_cold.get("source_mgmt_list_definitions", 0) == 0

    # 2. Inside 30 s window (+15 s): 0 owner calls
    now[0] += 15.0
    server.reset_counts()
    resp_warm = client.get("/bff/management/data-sources/summary", headers=auth)
    assert resp_warm.status_code == 200
    assert server.snapshot_counts() == {}
    # Bounded entry/byte accounting
    assert len(ds_mod._DATA_SOURCES_SUMMARY_CACHE.entries) == 1
    assert 0 < ds_mod._DATA_SOURCES_SUMMARY_CACHE.bytes < 256 * 1024

    # 3. After 30 s window (+31 s from start): fresh owner read
    now[0] += 16.0
    server.reset_counts()
    resp_expired = client.get("/bff/management/data-sources/summary", headers=auth)
    assert resp_expired.status_code == 200
    counts_refreshed = server.snapshot_counts()
    assert counts_refreshed.get("source_mgmt_list_sources") == 1
    assert counts_refreshed.get("source_mgmt_get_source") == 39

    # 4. Unavailable result is NOT cached
    _clear_all_caches(server)
    orig_list = ds_mod.SourceManagementClient.list_sources
    from services.control_plane.bff.ports.read_surface_ports import ReadSurfacePorts
    calls = {"n": 0}

    def failing_list(self, *a, **kw):
        calls["n"] += 1
        raise ds_mod.SourceManagementClientError("source-ingest down")

    monkeypatch.setattr(ds_mod.SourceManagementClient, "list_sources", failing_list)
    monkeypatch.setattr(
        ReadSurfacePorts,
        "get_source_connector_registry",
        lambda self: {"source": "unavailable", "connectors": []},
    )
    r1 = client.get("/bff/management/data-sources/summary", headers=auth)
    r2 = client.get("/bff/management/data-sources/summary", headers=auth)
    assert r1.status_code == 200 and r1.json()["data"]["status"] == "unavailable"
    assert r2.status_code == 200 and r2.json()["data"]["status"] == "unavailable"
    assert calls["n"] == 2
    assert len(ds_mod._DATA_SOURCES_SUMMARY_CACHE.entries) == 0
    monkeypatch.setattr(ds_mod.SourceManagementClient, "list_sources", orig_list)


def test_cockpit_request_local_dedupe_and_cross_request_telemetry_freshness(hosted_scale_client, monkeypatch):
    """AC4: Within one cockpit request list_telemetry_summaries and list_runtime_bindings execute
    once across health/pulse/attention/alerts/anomalies, while a second cockpit request still reads
    fresh telemetry from the owner (preserving BFF-PULSE-SNAPSHOT-TELEMETRY-FRESH-20261130).
    """
    client, server = hosted_scale_client
    auth = {"Authorization": source._make_auth_header()}
    _clear_all_caches(server)

    counts = Counter()
    from services.control_plane.bff.ports.read_surface_ports import ReadSurfacePorts

    orig_tel = ReadSurfacePorts.list_telemetry_summaries
    orig_rb = ReadSurfacePorts.list_runtime_bindings

    def counted_tel(self, *a, **kw):
        counts["list_telemetry_summaries"] += 1
        return orig_tel(self, *a, **kw)

    def counted_rb(self, *a, **kw):
        counts["list_runtime_bindings"] += 1
        return orig_rb(self, *a, **kw)

    monkeypatch.setattr(ReadSurfacePorts, "list_telemetry_summaries", counted_tel)
    monkeypatch.setattr(ReadSurfacePorts, "list_runtime_bindings", counted_rb)

    # First cockpit request: 1 telemetry read + <=2 runtime_bindings reads (1 cockpit shared + at most 1 readiness)
    r1 = client.get("/bff/management/cockpit", headers=auth)
    assert r1.status_code == 200, r1.text
    assert counts["list_telemetry_summaries"] == 1
    assert counts["list_runtime_bindings"] <= 2

    # Second cockpit request after clearing cockpit DTO snapshot: MUST read fresh telemetry again
    reads.cockpit_snapshots.clear()
    r2 = client.get("/bff/management/cockpit", headers=auth)
    assert r2.status_code == 200, r2.text
    assert counts["list_telemetry_summaries"] == 2


def test_portfolio_book_projects_only_trading_pools_and_reads_telemetry_once(hosted_scale_client, monkeypatch):
    """AC4: On 172 pools (3 active trading + 169 retired), portfolio-book projects only the 3 trading
    pools via _management_portfolio_book_entry and reads list_telemetry_summaries once (was 172 and 2).
    """
    client, server = hosted_scale_client
    auth = {"Authorization": source._make_auth_header()}
    _clear_all_caches(server)

    counts = Counter()
    orig_entry = pm12_service._management_portfolio_book_entry
    from services.control_plane.bff.ports.read_surface_ports import ReadSurfacePorts
    orig_tel = ReadSurfacePorts.list_telemetry_summaries

    def counted_entry(*a, **kw):
        counts["book_entry"] += 1
        return orig_entry(*a, **kw)

    def counted_tel(self, *a, **kw):
        counts["list_telemetry_summaries"] += 1
        return orig_tel(self, *a, **kw)

    monkeypatch.setattr(pm12_service, "_management_portfolio_book_entry", counted_entry)
    monkeypatch.setattr(ReadSurfacePorts, "list_telemetry_summaries", counted_tel)

    resp = client.get("/bff/management/portfolio-book", headers=auth)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert len(body["data"]["items"]) == 3
    assert counts["book_entry"] == 3
    assert counts["list_telemetry_summaries"] == 1


def test_quarterly_ranking_projects_only_trading_personas_and_skips_extra_evidence_probes(hosted_scale_client, monkeypatch):
    """AC4: On 173 personas (3 trading + 1 servant + 169 retired), quarterly-ranking projects only
    the 3 admitted trading personas via _project_persona_league_row (was 173) and never fires
    redundant page_size=1 evidence surface probes.
    """
    client, server = hosted_scale_client
    auth = {"Authorization": source._make_auth_header()}
    _clear_all_caches(server)

    counts = Counter()
    orig_project = ps._project_persona_league_row

    def counted_project(*a, **kw):
        counts["project_league_row"] += 1
        return orig_project(*a, **kw)

    monkeypatch.setattr(ps, "_project_persona_league_row", counted_project)

    recorded_evidence_paths: List[str] = []
    orig_record = server._record

    def capture_record(name: str, path: str = "") -> None:
        if "evidence" in name or "evidence" in path:
            recorded_evidence_paths.append(path)
        return orig_record(name, path)

    monkeypatch.setattr(server, "_record", capture_record)

    resp = client.get("/bff/management/quarterly-ranking", headers=auth)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert len(body["data"]["items"]) == 3
    assert counts["project_league_row"] == 3
    assert not any("page_size=1" in p for p in recorded_evidence_paths), recorded_evidence_paths
    assert body["meta"]["surfaces"]["evidence_refs"]["status"] == "ok"
    assert body["meta"]["surfaces"]["knowledge_evidence"]["status"] == "ok"


def test_control_room_routes_parity_against_uncached_full_projections(hosted_scale_client, monkeypatch):
    """AC4: Verify field-by-field payload equality (exempting volatile timestamps/snapshot ids)
    between optimized control-room routes and uncached full-population projections.
    """
    client, server = hosted_scale_client
    auth = {"Authorization": source._make_auth_header()}

    # 1. Optimized concurrent control-room reads
    _clear_all_caches(server)
    with ThreadPoolExecutor(max_workers=4) as pool:
        optimized = dict(pool.map(
            lambda r: (r, stable(client.get(r, headers=auth).json())),
            (
                "/bff/management/cockpit",
                "/bff/management/portfolio-book",
                "/bff/management/quarterly-ranking",
                "/bff/management/quarterly-ranking/formula",
            ),
        ))

    # 2. Uncached full-population reference (monkeypatching _pm12_borrowed_league_rows forces
    #    quarterly-ranking onto the full 173-persona projection path; bypassing cockpit_read_reuse)
    _clear_all_caches(server)
    monkeypatch.setattr(
        ps,
        "_pm12_borrowed_league_rows",
        lambda *, tenant_id: ps._pm12_persona_league_rows(
            tenant_id=tenant_id,
            include_route_policy=False,
            include_health=False,
            include_allowed_actions=False,
            reuse_request_read=False,
        ),
    )
    ref_ranking = stable(client.get("/bff/management/quarterly-ranking", headers=auth).json())
    ref_formula = stable(client.get("/bff/management/quarterly-ranking/formula", headers=auth).json())
    ref_book = stable(client.get("/bff/management/portfolio-book", headers=auth).json())
    ref_cockpit = stable(client.get("/bff/management/cockpit", headers=auth).json())

    assert optimized["/bff/management/quarterly-ranking"] == ref_ranking
    assert optimized["/bff/management/quarterly-ranking/formula"] == ref_formula
    assert optimized["/bff/management/portfolio-book"] == ref_book
    opt_cockpit_no_hi = {k: v for k, v in optimized["/bff/management/cockpit"]["data"].items() if k != "human_inbox"}
    ref_cockpit_no_hi = {k: v for k, v in ref_cockpit["data"].items() if k != "human_inbox"}
    assert opt_cockpit_no_hi == ref_cockpit_no_hi
    assert optimized["/bff/management/cockpit"]["meta"] == ref_cockpit["meta"]


def test_reverted_cockpit_keeps_hosted_roster_under_six_concurrent_reads(hosted_scale_client):
    """Revert #8287: validate row identities, not just 200s or response sizes."""
    client, server = hosted_scale_client
    auth = {"Authorization": source._make_auth_header()}
    routes = (
        "/bff/management/cockpit",
        "/bff/management/portfolio-book",
        "/bff/management/quarterly-ranking",
        "/bff/management/quarterly-ranking/formula",
        "/bff/management/data-sources/summary?page_size=200",
        "/bff/management/shell-summary",
    )
    expected = {trader["runtime_id"] for trader in TRADERS}
    observations = []
    for round_number in range(1, 11):
        _clear_all_caches(server)
        with ThreadPoolExecutor(max_workers=len(routes)) as pool:
            responses = dict(zip(routes, pool.map(lambda route: client.get(route, headers=auth), routes)))
        assert all(response.status_code == 200 for response in responses.values())
        standalone = client.get("/bff/management/trading-pulse", headers=auth)
        assert standalone.status_code == 200
        standalone_pulse = standalone.json()["data"]
        assert standalone_pulse["summary"]["operator_scope"]["status"] == "verified"
        assert {row["runtime_id"] for row in standalone_pulse["runtime_rows"]} == expected

        cockpit = responses[routes[0]].json()
        surfaces = cockpit["meta"]["surfaces"]
        assert not any(surface.get("reason") == "read_timeout" for surface in surfaces.values())
        pulse = cockpit["data"]["trading_pulse"]
        scope = pulse["summary"]["operator_scope"]
        assert scope["status"] == "verified", scope
        assert scope["persona_count"] == 3
        assert scope["verified_runtime_count"] == standalone_pulse["summary"]["operator_scope"]["verified_runtime_count"] == 3
        assert {row["runtime_id"] for row in pulse["runtime_rows"]} == expected
        assert len(cockpit["data"]["today"]["items"]) == 3
        observations.append({"round": round_number, "verified_runtime_count": scope["verified_runtime_count"],
                             "today_items": len(cockpit["data"]["today"]["items"]),
                             "cockpit_bytes": len(responses[routes[0]].content)})
    print(json.dumps({"local_six_read_rounds": observations}, sort_keys=True))


def test_persona_fleet_resolves_persona_league_surface_cleanly_when_ranking_available(
    hosted_scale_client, monkeypatch
):
    """BFF-MGMT-PROBE-LATENCY-AND-FLEET-LEAGUE-20261227 AC1:
    persona-fleet resolves meta.surfaces.persona_league as ok/bff_composed when PM-12
    ranking data is available even if list_persona_league() is empty and dataset_source is missing;
    explicitly unavailable persona_league or personas owners remain fail-closed.
    """
    client, server = hosted_scale_client
    auth = {"Authorization": source._make_auth_header()}
    fleet_path = "/bff/management/persona-fleet?purpose=trading&archived=exclude&page_size=200"

    _clear_all_caches(server)
    resp = client.get(fleet_path, headers=auth)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    league_surface = body["meta"]["surfaces"]["persona_league"]
    assert league_surface["status"] == "ok", league_surface
    assert league_surface["source"] == "bff_composed", league_surface
    items = body["data"]["items"]
    assert len(items) == 3
    assert all(isinstance(row.get("rank"), dict) and row["rank"].get("basis") == "quarterly_ranking" for row in items)

    # Explicit persona_league owner unavailability must stay unavailable (fail closed).
    from services.control_plane.bff.ports.read_surface_ports import ReadSurfacePorts

    orig_ds = ReadSurfacePorts.dataset_source

    def _league_unavailable(self, dataset: str) -> str:
        if dataset == "persona_league":
            return "unavailable"
        return orig_ds(self, dataset)

    _clear_all_caches(server)
    monkeypatch.setattr(ReadSurfacePorts, "dataset_source", _league_unavailable)
    resp_unavail = client.get(fleet_path, headers=auth)
    assert resp_unavail.status_code == 200, resp_unavail.text
    assert resp_unavail.json()["meta"]["surfaces"]["persona_league"]["status"] == "unavailable"

    # Unavailable personas owner must not report persona_league as ok.
    def _personas_unavailable(self, dataset: str) -> str:
        if dataset == "personas":
            return "unavailable"
        return orig_ds(self, dataset)

    _clear_all_caches(server)
    monkeypatch.setattr(ReadSurfacePorts, "dataset_source", _personas_unavailable)
    resp_p_unavail = client.get(fleet_path, headers=auth)
    assert resp_p_unavail.status_code == 200, resp_p_unavail.text
    assert resp_p_unavail.json()["meta"]["surfaces"]["persona_league"]["status"] != "ok"


def test_concurrent_probe_burst_coalesces_fleet_ranking_and_cockpit_fanout(
    hosted_scale_client, monkeypatch
):
    """BFF-MGMT-PROBE-LATENCY-AND-FLEET-LEAGUE-20261227 AC2:
    Verify concurrent probe burst eliminates redundant 172-persona projections,
    skips unfiltered retired cohort projections, coalesces trading-pulse sources
    and OODA cycle health across cockpit/fleet/trading-pulse, and overlaps
    quarterly-ranking evidence reads with league row reads.
    """
    from services.control_plane.bff.personas import cycle_views

    client, server = hosted_scale_client
    auth = {"Authorization": source._make_auth_header()}
    burst = {
        "cockpit": "/bff/management/cockpit?view=overview",
        "fleet": "/bff/management/persona-fleet?purpose=trading&archived=exclude&page_size=200",
        "ranking": "/bff/management/quarterly-ranking?page_size=200",
        "pulse": "/bff/management/trading-pulse",
    }

    counts = Counter()
    orig_proj_league = ps._project_persona_league_row
    orig_proj_cohort = ps._project_persona_fleet_cohort_row
    orig_cycle = cycle_views.read_fleet_cycle_health

    def counted_proj_league(*a, **kw):
        counts["proj_league"] += 1
        return orig_proj_league(*a, **kw)

    def counted_proj_cohort(*a, **kw):
        counts["proj_cohort"] += 1
        return orig_proj_cohort(*a, **kw)

    def counted_cycle(*a, **kw):
        counts["cycle_health"] += 1
        return orig_cycle(*a, **kw)

    monkeypatch.setattr(ps, "_project_persona_league_row", counted_proj_league)
    monkeypatch.setattr(ps, "_project_persona_fleet_cohort_row", counted_proj_cohort)
    monkeypatch.setattr(cycle_views, "read_fleet_cycle_health", counted_cycle)

    _clear_all_caches(server)
    with ThreadPoolExecutor(max_workers=len(burst)) as pool:
        responses = dict(zip(burst, pool.map(lambda p: client.get(p, headers=auth), burst.values())))

    for name, resp in responses.items():
        assert resp.status_code == 200, (name, resp.text)

    fleet_body = responses["fleet"].json()
    ranking_body = responses["ranking"].json()
    cockpit_body = responses["cockpit"].json()

    assert fleet_body["meta"]["surfaces"]["persona_league"]["status"] == "ok"
    assert len(fleet_body["data"]["items"]) == 3
    assert len(ranking_body["data"]["items"]) == 3
    assert len(cockpit_body["data"]["today"]["items"]) == 3
    assert fleet_body["data"]["summary"]["filtered_archived_total"] == 169
    assert counts["proj_league"] == 3, counts
    assert counts["proj_cohort"] == 3, counts
    assert counts["cycle_health"] == 1, counts

    owner_calls = server.snapshot_counts()
    assert owner_calls.get("other:/api/governance/rollbacks", 0) == 1, owner_calls
    for trader in TRADERS:
        key = f"other:/api/registry/strategies/{trader['strategy_id']}/strategy-specs"
        assert owner_calls.get(key, 0) == 1, (key, owner_calls)

    # Risk radar also returns cleanly under the hosted-scale fixture.
    resp_risk = client.get("/bff/management/risk-radar?page_size=200", headers=auth)
    assert resp_risk.status_code == 200, resp_risk.text
    assert resp_risk.json()["data"]["summary"]["indicator_count"] >= 1

    # Filtered archived=exclude search must still filter retired cohort rows accurately.
    resp_filtered = client.get(
        "/bff/management/persona-fleet?purpose=trading&archived=exclude&q=Retired%20Probe%20000&page_size=200",
        headers=auth,
    )
    assert resp_filtered.status_code == 200, resp_filtered.text
    assert resp_filtered.json()["data"]["summary"]["filtered_archived_total"] == 1

    # Quarterly ranking overlaps evidence fetch with league rows read.
    overlap_barrier = threading.Barrier(2, timeout=5.0)
    overlap_passed: List[bool] = []
    orig_ev = ps._pm12_public_quarter_evidence_refs
    orig_league = ps._pm12_borrowed_league_rows

    def _barrier_ev(*a, **kw):
        if overlap_barrier.wait() == 0:
            overlap_passed.append(True)
        return orig_ev(*a, **kw)

    def _barrier_league(*a, **kw):
        if overlap_barrier.wait() == 0:
            overlap_passed.append(True)
        return orig_league(*a, **kw)

    _clear_all_caches(server)
    monkeypatch.setattr(ps, "_pm12_public_quarter_evidence_refs", _barrier_ev)
    monkeypatch.setattr(ps, "_pm12_borrowed_league_rows", _barrier_league)
    resp_qr = client.get("/bff/management/quarterly-ranking?page_size=200", headers=auth)
    assert resp_qr.status_code == 200, resp_qr.text
    assert overlap_passed == [True]
