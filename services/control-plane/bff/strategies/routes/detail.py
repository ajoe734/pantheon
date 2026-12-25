"""Strategy detail, specs, artifacts, experiments, lineage, audit, ooda, actions, and dry-run routes."""
from __future__ import annotations

import uuid
from concurrent.futures import Future
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Header, HTTPException, Query

from .common import StrategyRouteContext, strategy_stub_reason, unavailable_lookup
from .. import paper_results

try:
    from services.control_plane.bff.models import ErrorCode
    from services.control_plane.bff.core.owner_reads import (
        remaining_management_read_budget,
        submit_owner_read,
    )
except (ImportError, ValueError):
    from models import ErrorCode
    from core.owner_reads import remaining_management_read_budget, submit_owner_read
from services.control_plane.bff.ports.research_knowledge_source import ResearchWriteOwnerUnavailableError
from services.control_plane.bff.research import discovery_projection


def build_detail_router(ctx: StrategyRouteContext) -> APIRouter:
    router = APIRouter()

    @router.get("/bff/strategies/{strategy_id}")
    def bff_get_strategy(
        strategy_id: str,
        authorization: Optional[str] = Header(default=None),
    ):
        """BFF: strategy detail."""
        identity = ctx.extract_identity(authorization)
        ctx.require_read_role(identity)
        snapshot_at = ctx.utc_now()
        service = ctx.service
        # The spec read, the Persona directory, the runtime bindings and
        # telemetry, the ranking snapshot and the rules read do not depend on
        # each other: all start before the first join. Each runs in a copy of
        # the request context (caller identity, tenant, deadline). Only the
        # runtime-truth projection needs the Persona records, so it alone
        # waits for the Persona result. Each owner is read once per request.
        from services.control_plane.bff.personas.service import (
            _PERSONA_FLEET_READ_EXECUTOR as executor,
        )

        futures: List[Future] = []

        def _start(fn: Any) -> Future:
            try:
                fut = submit_owner_read(executor, fn)
            except Exception as exc:  # noqa: BLE001 - a submit failure is an owner failure
                fut = Future()
                fut.set_exception(exc)
            futures.append(fut)
            return fut

        def _join(fut: Future) -> Any:
            return fut.result(timeout=remaining_management_read_budget())

        try:
            detail_f = _start(
                lambda: service.get_strategy_spec_detail(strategy_id, version_selector="current")
            ) if service else None
            persona_f = _start(lambda: ctx.read_persona_state_lookup(identity, snapshot_at))
            inputs_f = _start(ctx.read_strategy_runtime_truth_inputs)
            ranking_f = _start(service.get_latest_ranking_snapshot) if service else None
            rules_f = _start(lambda: service.get_strategy_rules(strategy_id)) if service else None

            detail = service._invoke_read_owner(_join, detail_f) if detail_f else None
            summary = (
                detail
                if isinstance(detail, dict) and (detail.get("strategy_id") or detail.get("id"))
                else (service.get_strategy(strategy_id) if service else None)
            )
            if not summary:
                raise ctx.bff_error(
                    404, ErrorCode.RESOURCE_NOT_FOUND,
                    "Strategy not found",
                    f"Strategy {strategy_id} does not exist",
                )
            # Secondary reads keep today's answer for their part when they
            # fail or run out of request budget; they never fail the request.
            try:
                persona_lookup = _join(persona_f)
            except Exception as exc:  # noqa: BLE001
                persona_lookup = unavailable_lookup(
                    f"persona directory read failed: {type(exc).__name__}"
                )
            try:
                prefetched = _join(inputs_f)
            except Exception:  # noqa: BLE001
                prefetched = (None, [])
            runtime_truth = ctx.read_strategy_runtime_truth(
                snapshot_at, persona_lookup, prefetched_inputs=prefetched
            )
            try:
                ranking_snapshot, ranking_failed = _join(ranking_f) if ranking_f else (None, False)
            except Exception:  # noqa: BLE001
                ranking_snapshot, ranking_failed = None, True
            try:
                rules, rules_status = _join(rules_f) if rules_f else (None, "unavailable")
            except Exception:  # noqa: BLE001
                rules, rules_status = None, "unavailable"
        finally:
            for fut in futures:
                if not fut.done():
                    fut.cancel()
        dto = ctx.project_strategy_dto(
            summary,
            detail=detail or summary,
            include_spec=True,
            persona_lookup=persona_lookup,
            ranking_snapshot=ranking_snapshot,
            ranking_read_failed=ranking_failed,
            runtime_truth=runtime_truth,
        )
        stub_reason = strategy_stub_reason(
            {
                **(summary if isinstance(summary, dict) else {}),
                "strategy_id": dto.get("id"),
                "title": dto.get("name"),
                "persona_ids": dto.get("personaIds") or [],
            },
            persona_lookup,
        )
        dto["is_synthetic_or_stub"] = stub_reason is not None
        dto["stub_reason"] = stub_reason
        # Rules come from one registry owner read per request (above). A failed read
        # leaves the detail at 200 with rules null and the surface unavailable.
        dto["rules"] = rules
        dto["discovery"] = discovery_projection.project_discovery_block(detail or summary)
        meta = dict(
            ctx.read_surface_meta(
                "strategy_specs", "strategy_detail",
                snapshot_at=snapshot_at,
            )
        )
        surfaces = dict(meta.get("surfaces") or {})
        surfaces["persona_states"] = persona_lookup.surface()
        surfaces["strategy_rules"] = (
            {"status": "ok", "source": "registry_strategy_artifacts"}
            if rules_status == "ok"
            else {
                "status": "unavailable",
                "source": "registry_strategy_artifacts",
                "reason": "execution bundle read failed",
            }
        )
        meta["surfaces"] = surfaces
        return {"data": dto, "meta": meta}

    @router.get("/bff/strategies/{strategy_id}/paper-results")
    def bff_get_strategy_paper_results(
        strategy_id: str,
        authorization: Optional[str] = Header(default=None),
    ):
        """BFF: paper fills, recorded costs and daily account equity for a strategy.

        Lazy (opened by a tab), so the strategy detail and list gain no read.
        Two owner reads, each failing on its own: the account fill history
        (Telemetry, needs the admitted binding) and the runtime summary the
        strategy list already reads (ledger facts and daily equity rows).
        """
        identity = ctx.extract_identity(authorization)
        ctx.require_read_role(identity)
        ctx.ensure_strategy_exists(strategy_id)
        snapshot_at = ctx.utc_now()
        from services.control_plane.bff.core import owner_reads
        from services.control_plane.bff.management_read_models.service import stamp_owner_response
        from services.control_plane.bff.personas.service import (
            _PERSONA_FLEET_READ_EXECUTOR as executor,
        )

        futures: List[Future] = []

        def _start(fn: Any) -> Future:
            try:
                fut = submit_owner_read(executor, fn)
            except Exception as exc:  # noqa: BLE001
                fut = Future()
                fut.set_exception(exc)
            futures.append(fut)
            return fut

        def _join(fut: Future) -> Any:
            return fut.result(timeout=remaining_management_read_budget())

        def _surface(source: str, error: Optional[BaseException] = None, reason: Optional[str] = None) -> Dict[str, Any]:
            if error is None and reason is None:
                return {"status": "ok", "source": source}
            return {"status": "unavailable", "source": source,
                    "reason": reason or paper_results.owner_error_reason(error)}

        data: Dict[str, Any] = {
            "strategy_id": strategy_id, "status": "ok", "reason": None,
            "account": None, "fills": None, "fills_total": None, "fills_truncated": None,
            "costs": None, "slippage": paper_results.project_slippage(), "equity": None,
        }
        surfaces: Dict[str, Any] = {}
        try:
            persona_f = _start(lambda: ctx.read_persona_state_lookup(identity, snapshot_at))
            bindings_f = _start(ctx.read_strategy_bindings)
            # Telemetry summaries start now, beside the bindings, so the
            # account history read below never waits for them.
            telemetry_f = _start(ctx.read_strategy_telemetry)
            try:
                persona_lookup = _join(persona_f)
            except Exception as exc:  # noqa: BLE001
                persona_lookup = unavailable_lookup(f"persona directory read failed: {type(exc).__name__}")
            try:
                bindings = _join(bindings_f)
            except Exception:  # noqa: BLE001
                bindings = None
            selection = ctx.select_strategy_paper_account(bindings, strategy_id, persona_lookup)
            account_ref = selection.get("account") or {}
            if selection.get("status") != "ok":
                reason = selection.get("reason") or "runtime_truth_unavailable"
                data.update(status="unavailable", reason=reason)
                surfaces["paper_runtime_summary"] = _surface("telemetry_runtime_summaries", reason=reason)
                surfaces["paper_account_history"] = _surface("telemetry_paper_account_history", reason=reason)
            elif selection.get("binding") is None or account_ref.get("stage") != "paper" or not (
                    account_ref.get("runtime_id") and account_ref.get("binding_id")):
                reason = "no_admitted_binding" if selection.get("binding") is None else "not_paper_binding"
                data.update(status="empty", reason=reason, fills=[], costs=None, equity=None)
                data["fills_total"], data["fills_truncated"] = 0, False
                for name, source in (("paper_runtime_summary", "telemetry_runtime_summaries"),
                                     ("paper_account_history", "telemetry_paper_account_history")):
                    surfaces[name] = {"status": "not_applicable", "source": source, "reason": reason}
            else:
                # Independent owner reads: history starts as soon as the binding
                # is known, the summary is whatever telemetry returned.
                history_f = _start(lambda: owner_reads.telemetry_paper_account_history(
                    account_ref["runtime_id"], account_ref["binding_id"]))
                equity_f = _start(lambda: stamp_owner_response(
                    [owner_reads.telemetry_pool_equity_history(account_ref["runtime_id"])]))
                try:
                    history, history_error = _join(history_f), None
                except Exception as exc:  # noqa: BLE001 - owner refusal, timeout or transport
                    history, history_error = None, exc
                equity_history: Optional[Dict[str, Any]] = None
                equity_error: Optional[str] = None
                try:
                    equity_response = _join(equity_f)
                    equity_history = equity_response[0]
                    if not isinstance(equity_history.get("pool_equity_history"), list):
                        equity_history, equity_error = None, "pool_equity_history_missing"
                except Exception as exc:  # noqa: BLE001
                    equity_error = paper_results.owner_error_reason(exc)
                summary: Optional[Dict[str, Any]] = None
                summary_error: Optional[str] = None
                try:
                    telemetry = _join(telemetry_f)
                    if telemetry is None:
                        summary_error = "runtime_summary_unavailable"
                    else:
                        summary = ctx.select_binding_summary(selection["binding"], telemetry, snapshot_at)
                        if not isinstance(summary, dict):
                            summary_error = "runtime_summary_not_current"
                except Exception as exc:  # noqa: BLE001
                    summary_error = paper_results.owner_error_reason(exc)
                if equity_history is not None and summary_error is None:
                    # The equity body is a second read: the same binding join as the
                    # list and the same account pool as the summary, or it is not used.
                    try:
                        same_binding = ctx.select_binding_summary(
                            selection["binding"], equity_response, snapshot_at) is not None
                    except Exception:  # noqa: BLE001
                        same_binding = False
                    if not same_binding or equity_history.get("capital_pool_id") != summary.get("capital_pool_id"):
                        equity_history, equity_error = None, "pool_equity_history_binding_mismatch"
                facts = paper_results.ledger_facts(summary) if summary_error is None else None
                refusal = paper_results.current_ledger_refusal(summary) if summary_error is None else None
                currency = None
                fills_all: Optional[List[Dict[str, Any]]] = None
                if history is not None:
                    fills_all = paper_results.project_fills(history)
                    currency = next((e["metadata"]["currency"] for e in history["events"]
                                     if isinstance(e, dict) and isinstance(e.get("metadata"), dict)
                                     and e["metadata"].get("currency")), None)
                    data["fills"] = fills_all[:paper_results.FILL_RESPONSE_CAP]
                    data["fills_total"] = len(fills_all)
                    data["fills_truncated"] = len(fills_all) > paper_results.FILL_RESPONSE_CAP
                    data["costs"] = paper_results.project_costs(fills_all, facts)
                    surfaces["paper_account_history"] = _surface("telemetry_paper_account_history")
                else:
                    surfaces["paper_account_history"] = _surface(
                        "telemetry_paper_account_history", history_error)
                if summary_error is None:
                    surfaces["paper_runtime_summary"] = _surface("telemetry_runtime_summaries")
                    # Absent owner data is not valid empty data: a summary
                    # without ledger facts or without the equity rows list
                    # marks that section unavailable instead of drawing it empty.
                    if facts is not None:
                        data["account"] = paper_results.project_account(summary, currency)
                    else:
                        surfaces["paper_ledger_facts"] = _surface(
                            "telemetry_runtime_summaries", reason=refusal or "ledger_account_facts_missing")
                    if equity_history is not None:
                        data["equity"] = paper_results.project_equity(summary, fills_all, equity_history)
                        no_valuation = paper_results.equity_unavailable_reason(data["equity"])
                        if data["equity"]["history_incomplete_reason"] is not None:
                            # A shortened series is never presented as the whole history.
                            surfaces["paper_equity_series"] = _surface(
                                "telemetry_runtime_summaries",
                                reason=data["equity"]["history_incomplete_reason"])
                        elif no_valuation is not None:
                            # Dated rows with no owner valuation are not a drawable
                            # series and not an empty one: name the owner reason.
                            surfaces["paper_equity_series"] = _surface(
                                "telemetry_runtime_summaries", reason=no_valuation)
                    else:
                        surfaces["paper_equity_series"] = _surface(
                            "telemetry_runtime_summaries", reason=equity_error or "pool_equity_history_missing")
                else:
                    surfaces["paper_runtime_summary"] = _surface(
                        "telemetry_runtime_summaries", reason=summary_error)
                bad = [k for k, v in surfaces.items() if v.get("status") != "ok"]
                if surfaces["paper_account_history"].get("status") != "ok" and (
                        surfaces["paper_runtime_summary"].get("status") != "ok"):
                    data["status"], data["reason"] = "unavailable", "owner_reads_unavailable"
                elif bad:
                    data["status"], data["reason"] = "partial", f"{bad[0]}_unavailable"
        finally:
            for fut in futures:
                if not fut.done():
                    fut.cancel()
        meta = dict(ctx.read_surface_meta("strategy_specs", "strategy_paper_results", snapshot_at=snapshot_at))
        meta["surfaces"] = {**dict(meta.get("surfaces") or {}), **surfaces}
        return {"data": data, "meta": meta}

    @router.patch("/bff/strategies/{strategy_id}")
    def bff_patch_strategy(
        strategy_id: str,
        payload: Dict[str, Any] = Body(...),
        authorization: Optional[str] = Header(default=None),
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    ):
        """BFF: patch strategy fields through the canonical writer."""
        identity = ctx.extract_identity(authorization)
        ctx.require_operator_role(identity)
        principal = ctx.write_principal(identity)
        ctx.reject_body_idempotency_key(payload)
        resolved_key = ctx.resolve_final_idempotency_key(idempotency_key)
        request_hash = ctx.stable_json_hash(
            {"route": "PATCH /bff/strategies/{strategy_id}", "id": strategy_id, "payload": payload, "principal": principal}
        )
        cached = ctx.strategy_persona_idempotency_check(resolved_key, request_hash)
        if cached is not None:
            return cached
        detail = ctx.service.get_strategy_spec_detail(strategy_id, version_selector="current") if ctx.service else None
        summary = (
            detail
            if isinstance(detail, dict) and (detail.get("strategy_id") or detail.get("id"))
            else (ctx.service.get_strategy(strategy_id) if ctx.service else None)
        )
        if not summary:
            raise ctx.bff_error(
                404, ErrorCode.RESOURCE_NOT_FOUND,
                "Strategy not found",
                f"Strategy {strategy_id} does not exist",
            )
        snapshot_at = ctx.utc_now()
        base = ctx.project_strategy_dto(summary or {"strategy_id": strategy_id}, detail=detail)
        base.pop("spec", None)
        base.pop("symbols", None)
        for field_name in (
            "name", "owner", "state", "risk", "alpha",
            "capitalPoolId", "personaIds",
            "availableActions",
        ):
            if field_name in payload:
                base[field_name] = payload[field_name]
        if "state" in payload:
            base["state"] = ctx.normalize_lifecycle_state(payload["state"])
        if "risk" in payload:
            base["risk"] = ctx.normalize_risk_level(payload["risk"])
        base["updatedAt"] = snapshot_at
        base["id"] = strategy_id

        ctx.service.persist_strategy(
            base,
            actor=principal,
            command_key=resolved_key,
        )
        result = {"data": base, "meta": {"snapshot_at": snapshot_at}}
        ctx.strategy_persona_idempotency[resolved_key] = {"request_hash": request_hash, "result": result}
        return result

    @router.get("/bff/strategies/{strategy_id}/specs")
    def bff_list_strategy_specs(
        strategy_id: str,
        authorization: Optional[str] = Header(default=None),
    ):
        """BFF: spec versions for a strategy."""
        identity = ctx.extract_identity(authorization)
        ctx.require_read_role(identity)
        ctx.ensure_strategy_exists(strategy_id)
        snapshot_at = ctx.utc_now()
        versions = ctx.service.list_strategy_spec_versions(strategy_id) if ctx.service else []
        return {
            "data": versions,
            "items": versions,
            "page_info": {"next_page_token": None, "total": len(versions)},
            "meta": ctx.read_surface_meta(
                "strategy_specs", "strategy_spec_versions",
                snapshot_at=snapshot_at, total=len(versions),
            ),
        }

    @router.post("/bff/strategies/{strategy_id}/specs", status_code=201)
    def bff_create_strategy_spec(
        strategy_id: str,
        payload: Dict[str, Any] = Body(...),
        authorization: Optional[str] = Header(default=None),
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    ):
        """BFF: create new spec version stub for a strategy."""
        identity = ctx.extract_identity(authorization)
        ctx.require_operator_role(identity)
        ctx.reject_body_idempotency_key(payload)
        resolved_key = ctx.resolve_final_idempotency_key(idempotency_key)
        ctx.ensure_strategy_exists(strategy_id)
        request_hash = ctx.stable_json_hash(
            {"route": "POST /bff/strategies/{id}/specs", "id": strategy_id, "payload": payload}
        )
        dry_run = ctx.request_dry_run_requested()
        if not dry_run:
            cached = ctx.strategy_persona_idempotency_check(resolved_key, request_hash)
            if cached is not None:
                return cached
        snapshot_at = ctx.utc_now()
        spec_version_id = f"spec-{strategy_id}-{uuid.uuid4().hex[:8]}"
        result = {
            "data": {
                "strategy_id": strategy_id,
                "spec_version_id": spec_version_id,
                "spec_version": str(payload.get("version") or "draft"),
                "lifecycle_state": "draft",
                "created_at": snapshot_at,
                "created_by": identity.operator_id,
                "params": payload.get("params") or {},
            },
            "meta": {"snapshot_at": snapshot_at},
        }
        if dry_run:
            return ctx.dry_run_success_response(
                result["data"],
                snapshot_at=snapshot_at,
                idempotency_key=resolved_key,
                evidence_kind="strategy_spec.create",
            )
        ctx.strategy_persona_idempotency[resolved_key] = {"request_hash": request_hash, "result": result}
        return result

    @router.get("/bff/strategies/{strategy_id}/experiments")
    def bff_list_strategy_experiments(
        strategy_id: str,
        authorization: Optional[str] = Header(default=None),
    ):
        """BFF: experiments related to a strategy."""
        identity = ctx.extract_identity(authorization)
        ctx.require_read_role(identity)
        ctx.ensure_strategy_exists(strategy_id)
        snapshot_at = ctx.utc_now()
        try:
            items = ctx.service.list_research_experiments(strategy_id=strategy_id) if ctx.service else []
        except ResearchWriteOwnerUnavailableError as exc:
            raise ctx.bff_error(
                503, ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Research experiment write owner unavailable", str(exc),
            ) from exc
        return {
            "data": items,
            "items": items,
            "page_info": {"next_page_token": None, "total": len(items)},
            "meta": ctx.read_surface_meta(
                "research_experiments", "strategy_experiments",
                snapshot_at=snapshot_at, total=len(items),
            ),
        }

    @router.get("/bff/strategies/{strategy_id}/artifacts")
    def bff_list_strategy_artifacts(
        strategy_id: str,
        authorization: Optional[str] = Header(default=None),
    ):
        """BFF: artifacts produced for a strategy."""
        identity = ctx.extract_identity(authorization)
        ctx.require_read_role(identity)
        ctx.ensure_strategy_exists(strategy_id)
        snapshot_at = ctx.utc_now()
        items = ctx.service.list_research_artifacts(strategy_id=strategy_id) if ctx.service else []
        return {
            "data": items,
            "items": items,
            "page_info": {"next_page_token": None, "total": len(items)},
            "meta": ctx.read_surface_meta(
                "research_artifacts", "strategy_artifacts",
                snapshot_at=snapshot_at, total=len(items),
            ),
        }

    @router.get("/bff/strategies/{strategy_id}/lineage")
    def bff_get_strategy_lineage(
        strategy_id: str,
        authorization: Optional[str] = Header(default=None),
    ):
        """BFF: lineage subgraph rooted at a strategy."""
        identity = ctx.extract_identity(authorization)
        ctx.require_read_role(identity)
        ctx.ensure_strategy_exists(strategy_id)
        snapshot_at = ctx.utc_now()
        related, node_ids = ctx.service.get_strategy_lineage(strategy_id) if ctx.service else ([], [strategy_id])
        return {
            "data": {
                "strategy_id": strategy_id,
                "edges": related,
                "node_ids": node_ids,
            },
            "meta": ctx.read_surface_meta(
                "lineage_edges", "strategy_lineage",
                snapshot_at=snapshot_at, total=len(related),
            ),
        }

    def _filter_audit_events_by_target(events: List[Dict[str, Any]], target_id: str) -> List[Dict[str, Any]]:
        return [
            event for event in events
            if str(event.get("target_id") or event.get("subject_id") or event.get("entity_id") or "") == target_id
        ]

    @router.get("/bff/strategies/{strategy_id}/audit")
    def bff_get_strategy_audit(
        strategy_id: str,
        authorization: Optional[str] = Header(default=None),
    ):
        """BFF: audit trail for a strategy."""
        identity = ctx.extract_identity(authorization)
        ctx.require_read_role(identity)
        ctx.ensure_strategy_exists(strategy_id)
        snapshot_at = ctx.utc_now()
        events = ctx.list_governance_audit_events() if ctx.list_governance_audit_events else []
        filtered = _filter_audit_events_by_target(events or [], strategy_id)
        return {
            "data": filtered,
            "items": filtered,
            "page_info": {"next_page_token": None, "total": len(filtered)},
            "meta": ctx.read_surface_meta(
                "governance_audit_events", "strategy_audit",
                snapshot_at=snapshot_at, total=len(filtered),
            ),
        }

    @router.get("/bff/strategies/{strategy_id}/ooda")
    def bff_list_strategy_ooda_packets(
        strategy_id: str,
        page_token: Optional[str] = None,
        page_size: int = Query(default=20, ge=1, le=200),
        authorization: Optional[str] = Header(default=None),
    ):
        """BFF: list OODA packets linked to a strategy."""
        identity = ctx.extract_identity(authorization)
        ctx.require_read_role(identity)
        if ctx.require_ooda_packet_routes_enabled:
            ctx.require_ooda_packet_routes_enabled()
        clean_id = strategy_id.strip()
        packets = ctx.service.list_ooda_packets_for_strategy(clean_id) if ctx.service else []
        if ctx.ooda_packet_list_payload:
            return ctx.ooda_packet_list_payload(
                packets,
                surface_key="strategy_ooda_packets",
                page_token=page_token,
                page_size=page_size,
                related={"type": "Strategy", "id": clean_id},
            )
        return {"data": packets, "items": packets, "meta": ctx.read_surface_meta("ooda_packets", "strategy_ooda", snapshot_at=ctx.utc_now())}

    @router.post("/bff/strategies/{strategy_id}/dry-run", status_code=202)
    def bff_strategy_dry_run(
        strategy_id: str,
        payload: Dict[str, Any] = Body(default_factory=dict),
        authorization: Optional[str] = Header(default=None),
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    ):
        """BFF: launch a strategy dry-run; returns a stub run handle."""
        identity = ctx.extract_identity(authorization)
        ctx.require_read_role(identity)
        ctx.reject_body_idempotency_key(payload)
        resolved_key = ctx.resolve_final_idempotency_key(idempotency_key)
        ctx.ensure_strategy_exists(strategy_id)
        request_hash = ctx.stable_json_hash(
            {"route": "POST /bff/strategies/{id}/dry-run", "id": strategy_id, "payload": payload}
        )
        cached = ctx.strategy_persona_idempotency_check(resolved_key, request_hash)
        if cached is not None:
            return cached
        snapshot_at = ctx.utc_now()
        run_id = f"dryrun-{strategy_id}-{uuid.uuid4().hex[:8]}"
        result = {
            "data": {
                "run_id": run_id,
                "strategy_id": strategy_id,
                "status": "queued",
                "started_at": snapshot_at,
                "params": payload.get("params") or payload,
                "requested_by": identity.operator_id,
            },
            "meta": {"snapshot_at": snapshot_at},
        }
        ctx.strategy_persona_idempotency[resolved_key] = {"request_hash": request_hash, "result": result}
        return result

    return router
