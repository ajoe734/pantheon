"""Dedicated Runtime BFF routes.

The composition root injects BFF-owned ports so these handlers preserve the
existing RuntimeBinding, deployment, and SSE behavior without importing it.
"""
from __future__ import annotations

import contextlib
import hashlib
import inspect
import json
import os
import uuid
from typing import Any, Callable, Dict, List, Literal, Mapping, Optional

from fastapi import APIRouter, Body, Header, Query, Request

try:
    from ..models import CommandType, ErrorCode, ObjectType
except (ImportError, ValueError):
    try:
        from services.control_plane.bff.models import CommandType, ErrorCode, ObjectType
    except (ImportError, ValueError):
        from models import CommandType, ErrorCode, ObjectType

from .service import RuntimeRouterService
from ..core.owner_reads import request_read_scope, selected_tenant
from ..personas.fleet_classification import classify_runtime_list_scope
from ..tools_integrations.capability_catalog import persona_directory

try:
    from ..auth.policy import (
        TENANT_ALLOWED_CLAIM_PATHS,
        TENANT_PRIMARY_CLAIM_PATHS,
        bff_auth_mode,
        bff_me_tenant_payload,
        first_nonblank,
        identity_claim_strings,
    )
except (ImportError, ValueError):
    from services.control_plane.bff.auth.policy import (
        TENANT_ALLOWED_CLAIM_PATHS,
        TENANT_PRIMARY_CLAIM_PATHS,
        bff_auth_mode,
        bff_me_tenant_payload,
        first_nonblank,
        identity_claim_strings,
    )

try:
    from ..ports.persona_capital_runtime import (
        CurrentRuntimeBindingResolution,
        runtime_binding_matches_tenant,
        select_current_runtime_binding,
    )
except (ImportError, ValueError):
    from services.control_plane.bff.ports.persona_capital_runtime import (
        CurrentRuntimeBindingResolution,
        runtime_binding_matches_tenant,
        select_current_runtime_binding,
    )

_UNSET = object()


def _accepts_idempotency_key(owner_call: Optional[Callable[..., Any]]) -> bool:
    if not callable(owner_call):
        return False
    try:
        params = inspect.signature(owner_call).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == "idempotency_key" or p.kind is inspect.Parameter.VAR_KEYWORD for p in params)


from ..core.display_names import current_resolver


def create_runtime_router(
    *,
    read_surface: Optional[Any] = None,
    get_read_store: Optional[Callable[[], Any]] = None,
    dependencies: Optional[Mapping[str, Any]] = None,
) -> APIRouter:
    """Build Runtime routes from composition-root supplied BFF ports."""
    router = APIRouter()
    service = RuntimeRouterService(
        read_surface=read_surface,
        get_read_store=get_read_store,
        dependencies=dependencies,
    )
    read_store = service.read_store
    _GOVERNANCE_APPROVAL_QUEUE_ROUTE = service.dependency('_GOVERNANCE_APPROVAL_QUEUE_ROUTE')
    _aggregate_group_surface = service.dependency('_aggregate_group_surface')
    _alert_target_ref = service.dependency('_alert_target_ref')
    _bff_error = service.dependency('_bff_error')
    _build_persona_health_items = service.dependency('_build_persona_health_items')
    _capital_owner_role = service.dependency('_capital_owner_role')
    _composed_dataset_surface_status = service.dependency('_composed_dataset_surface_status')
    _composed_surface_status = service.dependency('_composed_surface_status')
    _dataset_surface_status = service.dependency('_dataset_surface_status')
    _deployment_review_href = service.dependency('_deployment_review_href')
    _dry_run_success_response = service.dependency('_dry_run_success_response')
    _extract_identity = service.dependency('_extract_identity')
    _gov_bff_action_command = service.dependency('_gov_bff_action_command')
    _handle_sse_stream = service.dependency('_handle_sse_stream')
    _incident_detail_href = service.dependency('_incident_detail_href')
    _meta_staleness = service.dependency('_meta_staleness')
    _ooda_packet_list_payload = service.dependency('_ooda_packet_list_payload')
    _page_slice = service.dependency('_page_slice')
    _project_operator_runtime_state_row = service.dependency('_project_operator_runtime_state_row')
    _publish_event = service.dependency('_publish_event')
    _raise_capital_owner_error = service.dependency('_raise_capital_owner_error')
    _raise_if_read_surface_unavailable = service.dependency('_raise_if_read_surface_unavailable')
    _read_surface_meta = service.dependency('_read_surface_meta')
    _reject_body_idempotency_key = service.dependency('_reject_body_idempotency_key')
    _request_dry_run_requested = service.dependency('_request_dry_run_requested')
    _require_ooda_packet_routes_enabled = service.dependency('_require_ooda_packet_routes_enabled')
    _require_operator_role = service.dependency('_require_operator_role')
    _require_read_role = service.dependency('_require_read_role')
    _resolve_final_idempotency_key = service.dependency('_resolve_final_idempotency_key')
    try:
        from ..capital.router import _resolve_tenant as _capital_resolve_tenant
    except (ImportError, ValueError):
        from services.control_plane.bff.capital.router import _resolve_tenant as _capital_resolve_tenant
    _dep_tenant = service.dependency('_resolve_tenant')
    _resolve_tenant = _capital_resolve_tenant if str(type(_dep_tenant).__name__) == '_MissingRuntimeDependency' else _dep_tenant
    _dep_me_tenant = service.dependency('_bff_me_tenant_payload')
    _me_tenant_payload = (
        bff_me_tenant_payload
        if str(type(_dep_me_tenant).__name__) == '_MissingRuntimeDependency'
        else _dep_me_tenant
    )
    _snapshot_meta = service.dependency('_snapshot_meta')
    _sort_key = service.dependency('_sort_key')
    _split_csv_query = service.dependency('_split_csv_query')
    _sse_buffers = service.dependency('_sse_buffers')
    _sse_subscribers = service.dependency('_sse_subscribers')
    _stable_capital_resource_id = service.dependency('_stable_capital_resource_id')
    _stable_json_hash = service.dependency('_stable_json_hash')
    create_capital_binding = service.dependency('create_capital_binding')
    utc_now = service.dependency('utc_now')
    _runtime_events, _runtime_subscribers = service.runtime_event_stream()

    _OPERATOR_DEPLOYMENT_PLAN_ROUTE_PREFIX = "/operator/deployment-plans"

    _OPERATOR_POST_INCIDENT_REVIEW_ROUTE = "/operator/post-incident-review"

    def _deployment_plan_href(plan_id: str) -> str:
        return f"{_OPERATOR_DEPLOYMENT_PLAN_ROUTE_PREFIX}/{plan_id}"

    def _post_incident_review_href(incident_id: str) -> str:
        return f"{_OPERATOR_POST_INCIDENT_REVIEW_ROUTE}?incident={incident_id}"

    _RUNTIME_STATE_SORT_FIELDS = {"last_updated_at", "runtime_id", "deployment_stage", "status"}

    _RUNTIME_STATE_SORT_ORDERS = {"asc", "desc"}

    def _runtime_state_support_surface_ref(
        surface_key: str,
        surface: Dict[str, Any],
    ) -> Dict[str, Any]:
        ref = {
            "surface_key": surface_key,
            "status": surface.get("status"),
            "source": surface.get("source"),
        }
        for key in ("message", "note", "staleness"):
            if key in surface:
                ref[key] = surface.get(key)
        return ref

    def _runtime_state_degraded_support_surfaces(
        surfaces: Dict[str, Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        refs: List[Dict[str, Any]] = []
        for surface_key, surface in surfaces.items():
            if surface.get("status") == "ok":
                continue
            refs.append(_runtime_state_support_surface_ref(surface_key, surface))
        return refs

    def _sort_runtime_state_rows(
        rows: List[Dict[str, Any]],
        *,
        sort_by: str,
        sort_order: str,
    ) -> List[Dict[str, Any]]:
        reverse = sort_order == "desc"

        def _sort_key(row: Dict[str, Any]) -> tuple[str, str]:
            primary = row.get(sort_by)
            if primary is None:
                primary = ""
            return (str(primary), str(row.get("runtime_id") or ""))

        ordered_rows = sorted(rows, key=_sort_key, reverse=reverse)
        present = [row for row in ordered_rows if row.get(sort_by)]
        missing = [row for row in ordered_rows if not row.get(sort_by)]
        return present + missing

    def _unavailable_surface(
        dataset: str,
        *,
        snapshot_at: str,
        message: str,
    ) -> Dict[str, Any]:
        surface = _dataset_surface_status(dataset, snapshot_at=snapshot_at)
        surface["status"] = "unavailable"
        surface["message"] = message
        surface.setdefault(
            "staleness",
            {"served_from": "unverifiable", "last_known_at": snapshot_at},
        )
        return surface

    def _browser_href_for_drift_evidence_ref(
        ref: Dict[str, Any],
        *,
        plan_id: Optional[str],
        primary_incident_id: Optional[str],
    ) -> Optional[str]:
        ref_type = str(ref.get("type") or "").strip().lower()
        ref_id = str(ref.get("ref_id") or "").strip()
        if ref_type == "approvaldecision":
            return _GOVERNANCE_APPROVAL_QUEUE_ROUTE
        if ref_type == "incidentcase" and ref_id:
            return _incident_detail_href(ref_id)
        if ref_type == "evolutiondecision" and primary_incident_id:
            return _post_incident_review_href(primary_incident_id)
        if ref_type == "drift_report":
            return None
        if plan_id and str(ref.get("href") or "").startswith("/api/v1/operator/deployment-review/"):
            return _deployment_review_href(plan_id)
        return ref.get("href")

    def _normalize_drift_evidence_refs(
        refs: List[Dict[str, Any]],
        *,
        plan_id: Optional[str],
        primary_incident_id: Optional[str],
    ) -> List[Dict[str, Any]]:
        normalized = json.loads(json.dumps(refs))
        for ref in normalized:
            if not isinstance(ref, dict):
                continue
            ref["href"] = _browser_href_for_drift_evidence_ref(
                ref,
                plan_id=plan_id,
                primary_incident_id=primary_incident_id,
            )
        return normalized

    def _normalize_drift_recommended_actions(
        actions: List[Dict[str, Any]],
        *,
        plan_id: Optional[str],
        primary_incident_id: Optional[str],
    ) -> List[Dict[str, Any]]:
        normalized = json.loads(json.dumps(actions))
        for action in normalized:
            if not isinstance(action, dict):
                continue
            target_ref = action.get("target_ref")
            if not isinstance(target_ref, dict):
                continue
            surface_id = str(target_ref.get("surface_id") or "").strip()
            target_id = str(target_ref.get("target_id") or "").strip()
            if surface_id == "PKT-001" and plan_id:
                target_ref["href"] = _deployment_review_href(plan_id)
            elif surface_id == "PKT-002" and target_id:
                target_ref["href"] = _incident_detail_href(target_id)
            elif surface_id == "PKT-003" and target_id:
                target_ref["href"] = _post_incident_review_href(target_id)
        return normalized

    def _policy_identity(identity: Any) -> Any:
        if isinstance(identity, Mapping) and not isinstance(identity, dict):
            return dict(identity)
        claims = getattr(identity, "claims", None)
        if isinstance(claims, Mapping) and not isinstance(claims, dict):
            if hasattr(identity, "model_copy"):
                return identity.model_copy(update={"claims": dict(claims)})
            return type(
                "_PolicyIdentityProxy",
                (),
                {
                    "claims": dict(claims),
                    "token_kind": getattr(identity, "token_kind", ""),
                },
            )()
        return identity

    @contextlib.contextmanager
    def _scoped_owner_read_tenant(effective_tenant: Optional[str]):
        if not effective_tenant:
            yield
            return
        token = selected_tenant.set(effective_tenant)
        try:
            yield
        finally:
            selected_tenant.reset(token)

    def _resolve_read_tenant_scope(
        identity: Any,
        x_tenant_id: Optional[str] = None,
    ) -> tuple[Optional[str], Optional[tuple[str, ...]]]:
        policy_ident = _policy_identity(identity)
        requested = str(x_tenant_id or "").strip() or str(selected_tenant.get() or "").strip() or None
        if requested == "*":
            raise _bff_error(
                403,
                ErrorCode.FORBIDDEN,
                "Tenant access denied",
                "Literal wildcard '*' is not a concrete tenant",
                precondition_failed="tenant_scope",
                suggestion="Provide a concrete tenant id in X-Tenant-Id",
                details_extra={"tenantId": "*"},
            )
        is_strict = (
            getattr(policy_ident, "token_kind", "") in ("jwt", "structured", "cookie")
            or bff_auth_mode() == "strict"
        )
        claim_allowed = identity_claim_strings(policy_ident, TENANT_ALLOWED_CLAIM_PATHS)

        # Preserve legacy permissive stub contract when stub identity has no tenant claims.
        if not is_strict and not claim_allowed:
            if not requested:
                return None, None
            return requested, None

        payload = _me_tenant_payload(policy_ident, requested_tenant=requested)
        allowed_ids = [str(t).strip() for t in (payload.get("allowed_ids") or ()) if str(t).strip()]
        has_wildcard = payload.get("scope") == "global" or "*" in allowed_ids
        concrete = tuple(t for t in allowed_ids if t != "*")
        effective = str(payload.get("id") or "").strip() or None

        if not has_wildcard and not concrete:
            raise _bff_error(
                403,
                ErrorCode.FORBIDDEN,
                "Tenant access denied",
                "Caller has no authorized tenant scope",
                precondition_failed="tenant_scope",
                suggestion="Authenticate with an identity that includes at least one authorized tenant claim",
                details_extra={"allowedTenantIds": []},
            )

        env_default = first_nonblank(
            os.getenv("PANTHEON_BFF_TENANT_ID"),
            os.getenv("PANTHEON_BFF_DEFAULT_TENANT_ID"),
            os.getenv("PANTHEON_TENANT_ID"),
        )
        claim_primary = first_nonblank(*identity_claim_strings(policy_ident, TENANT_PRIMARY_CLAIM_PATHS))
        if effective and effective != "*":
            if effective in concrete:
                return effective, None
            if has_wildcard and (
                is_strict
                or requested == effective
                or env_default == effective
                or (claim_primary == effective and claim_primary != "*")
            ):
                return effective, None

        raise _bff_error(
            403,
            ErrorCode.FORBIDDEN,
            "Concrete tenant selection required",
            "Ambiguous or missing concrete tenant in caller scope",
            precondition_failed="tenant_scope",
            suggestion="Provide a concrete tenant id in X-Tenant-Id",
            details_extra={"allowedTenantIds": allowed_ids},
        )

    def _raise_runtime_read_surface_unavailable(
        surface: Dict[str, Any],
        error: Optional[str] = None,
        *,
        label: str = "Runtime",
    ) -> None:
        if surface.get("status") == "unavailable":
            _raise_if_read_surface_unavailable(surface, label=label)
        raise _bff_error(
            503,
            ErrorCode.DEPENDENCY_UNAVAILABLE,
            f"{label} read surface unavailable",
            str(
                error
                or surface.get("message")
                or surface.get("note")
                or f"{label} downstream read source is unavailable."
            ),
            precondition_failed="read_surface_unavailable",
            suggestion="Verify the owning service URL and health before retrying this read.",
        )

    def _raise_runtime_current_binding_conflict(
        runtime_id: str,
        binding_ids: tuple[str, ...],
    ) -> None:
        joined = ", ".join(binding_ids) if binding_ids else "unknown"
        raise _bff_error(
            409,
            ErrorCode.RESOURCE_CONFLICT,
            "Ambiguous current runtime binding",
            f"Runtime {runtime_id} has {len(binding_ids)} current bindings ({joined})",
            precondition_failed="multiple_current_runtime_bindings",
            suggestion="Retire duplicate runtime bindings in Runtime Manager so only one current binding remains.",
        )

    def _resolve_current_runtime_binding_for_request(
        runtime_id: str,
        *,
        surface: Optional[Dict[str, Any]] = None,
        tenant_id: Optional[str] = None,
        allowed_tenants: Optional[tuple[str, ...]] = None,
    ) -> CurrentRuntimeBindingResolution:
        clean_id = str(runtime_id or "").strip()
        if hasattr(read_store, "resolve_current_runtime_binding"):
            try:
                resolution = read_store.resolve_current_runtime_binding(
                    clean_id,
                    tenant_id=tenant_id,
                    allowed_tenants=allowed_tenants,
                )
            except Exception as exc:
                resolution = CurrentRuntimeBindingResolution(
                    runtime_id=clean_id,
                    status="unavailable",
                    source="unavailable",
                    error=str(exc),
                )
        elif hasattr(read_store, "list_runtime_bindings"):
            if surface and surface.get("status") == "unavailable":
                resolution = CurrentRuntimeBindingResolution(
                    runtime_id=clean_id,
                    status="unavailable",
                    source=str(surface.get("source") or "unavailable"),
                    error=surface.get("message") or surface.get("note"),
                )
            else:
                try:
                    records = read_store.list_runtime_bindings()
                except Exception as exc:
                    resolution = CurrentRuntimeBindingResolution(
                        runtime_id=clean_id,
                        status="unavailable",
                        source="unavailable",
                        error=str(exc),
                    )
                else:
                    resolution = select_current_runtime_binding(
                        records or [],
                        clean_id,
                        tenant_id=tenant_id,
                        allowed_tenants=allowed_tenants,
                        source=str((surface or {}).get("source") or "store"),
                    )
        else:
            try:
                record = read_store.get_runtime_binding_by_runtime_id(clean_id)
            except Exception as exc:
                resolution = CurrentRuntimeBindingResolution(
                    runtime_id=clean_id,
                    status="unavailable",
                    source="unavailable",
                    error=str(exc),
                )
            else:
                if isinstance(record, Mapping):
                    resolution = select_current_runtime_binding(
                        [record],
                        clean_id,
                        tenant_id=tenant_id,
                        allowed_tenants=allowed_tenants,
                        source=str((surface or {}).get("source") or "store"),
                    )
                else:
                    resolution = CurrentRuntimeBindingResolution(
                        runtime_id=clean_id,
                        status="not_found",
                        source=str((surface or {}).get("source") or "store"),
                    )
        if surface and surface.get("status") == "unavailable" and resolution.status in ("not_found", "unavailable"):
            return CurrentRuntimeBindingResolution(
                runtime_id=clean_id,
                status="unavailable",
                source=str(surface.get("source") or resolution.source),
                error=resolution.error or surface.get("message") or surface.get("note"),
            )
        return resolution

    def _binding_identity_for_drift(binding: Optional[Mapping[str, Any]]) -> Optional[str]:
        if not isinstance(binding, Mapping):
            return None
        value = str(
            binding.get("binding_id")
            or binding.get("runtime_binding_id")
            or binding.get("id")
            or ""
        ).strip()
        return value or None

    def _read_paper_live_drift_report(
        runtime_id: str,
        *,
        binding_id: Optional[str] = None,
        resolve_binding: bool = False,
        tenant_id: Optional[str] = None,
        allowed_tenants: Optional[tuple[str, ...]] = None,
    ) -> Optional[Dict[str, Any]]:
        reader = read_store.get_paper_live_drift_report
        candidate_kwargs: Dict[str, Any] = {
            "binding_id": binding_id,
            "resolve_binding": resolve_binding,
            "tenant_id": tenant_id,
            "allowed_tenants": allowed_tenants,
        }
        try:
            params = inspect.signature(reader).parameters
        except (TypeError, ValueError):
            params = {}
        accepts_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        forwarded = (
            candidate_kwargs
            if accepts_var_kw
            else {k: v for k, v in candidate_kwargs.items() if k in params}
        )
        return reader(runtime_id, **forwarded)

    def _build_operator_paper_live_drift_payload(
        runtime_id: str,
        snapshot_at: str,
        *,
        runtime_binding: Any = _UNSET,
        report: Any = _UNSET,
        tenant_id: Optional[str] = None,
        allowed_tenants: Optional[tuple[str, ...]] = None,
    ) -> Dict[str, Any]:
        if runtime_binding is _UNSET:
            resolution = _resolve_current_runtime_binding_for_request(
                runtime_id,
                tenant_id=tenant_id,
                allowed_tenants=allowed_tenants,
            )
            if resolution.status == "conflict":
                _raise_runtime_current_binding_conflict(runtime_id, resolution.current_binding_ids)
            runtime_binding = resolution.binding if resolution.status == "found" else None
        if report is _UNSET:
            report = _read_paper_live_drift_report(
                runtime_id,
                binding_id=_binding_identity_for_drift(runtime_binding),
                resolve_binding=False,
                tenant_id=tenant_id,
                allowed_tenants=allowed_tenants,
            )
        plan_id = None
        artifact_id = None
        artifact_version = None

        if runtime_binding:
            plan_id = runtime_binding.get("plan_id")
            artifact_id = runtime_binding.get("artifact_id")
            artifact_version = runtime_binding.get("artifact_version")
        if report:
            plan_id = report.get("plan_id") or plan_id
            artifact_id = report.get("artifact_id") or artifact_id
            artifact_version = report.get("artifact_version") or artifact_version

        plan = read_store.get_deployment_plan(plan_id) if plan_id else None
        approval_decision = (
            read_store.get_approval_decision(plan.get("approval_decision_id"))
            if plan
            else None
        )
        telemetry_summary = read_store.get_telemetry_summary(runtime_id)
        telemetry_performance = (
            read_store.get_telemetry_performance(str(artifact_id))
            if artifact_id
            else None
        )
        incidents = [
            incident
            for incident in read_store.list_incidents()
            if str(incident.get("runtime_id") or "") == runtime_id
            and str(incident.get("status") or "").lower() in {"open", "in_progress"}
        ]
        evolution_decisions = []
        for incident in incidents:
            evolution_decisions.extend(
                read_store.get_evolution_decisions_by_incident(
                    str(incident.get("incident_id") or "")
                )
            )
        primary_incident_id = (
            str(incidents[0].get("incident_id") or "").strip() if incidents else None
        )

        base_report_surface = _dataset_surface_status("paper_live_drift_reports", snapshot_at=snapshot_at)
        stage = str((runtime_binding or {}).get("deployment_stage") or (runtime_binding or {}).get("deployment_mode") or "").strip().lower()
        if report is not None:
            report_surface = base_report_surface
        elif stage in {"live", "canary"} and base_report_surface.get("status") != "unavailable":
            report_surface = {**base_report_surface, "status": "degraded", "message": "Paper/live drift report missing for live runtime."}
        elif base_report_surface.get("status") == "ok":
            report_surface = {
                **base_report_surface,
                "message": "No paper/live telemetry metrics available for this runtime.",
            }
        else:
            report_surface = _unavailable_surface(
                "paper_live_drift_reports",
                snapshot_at=snapshot_at,
                message="Paper/live drift report unavailable for this runtime.",
            )
        runtime_surface = (
            _dataset_surface_status(
                "runtime_bindings",
                snapshot_at=snapshot_at,
                has_data=runtime_binding is not None,
                missing_message="Runtime binding unavailable for this drift view.",
            )
            if runtime_binding is not None
            else _unavailable_surface(
                "runtime_bindings",
                snapshot_at=snapshot_at,
                message="Runtime binding unavailable for this drift view.",
            )
        )
        telemetry_surface = (
            _dataset_surface_status(
                "telemetry_summaries",
                snapshot_at=snapshot_at,
                has_data=telemetry_summary is not None,
                missing_message="Observed telemetry summary unavailable for this drift view.",
            )
            if telemetry_summary is not None
            else _unavailable_surface(
                "telemetry_summaries",
                snapshot_at=snapshot_at,
                message="Observed telemetry summary unavailable for this drift view.",
            )
        )
        performance_surface = (
            _dataset_surface_status(
                "telemetry_performance",
                snapshot_at=snapshot_at,
                has_data=telemetry_performance is not None,
                missing_message="Paper baseline performance unavailable for this drift view.",
            )
            if telemetry_performance is not None
            else _unavailable_surface(
                "telemetry_performance",
                snapshot_at=snapshot_at,
                message="Paper baseline performance unavailable for this drift view.",
            )
        )
        approval_surface = (
            _dataset_surface_status(
                "approval_decisions",
                snapshot_at=snapshot_at,
                has_data=approval_decision is not None,
                missing_message="Approval decision unavailable for this drift view.",
            )
            if approval_decision is not None
            else _unavailable_surface(
                "approval_decisions",
                snapshot_at=snapshot_at,
                message="Approval decision unavailable for this drift view.",
            )
        )
        incident_surface = _dataset_surface_status("incidents", snapshot_at=snapshot_at)
        evolution_surface = _dataset_surface_status(
            "evolution_decisions",
            snapshot_at=snapshot_at,
        )

        source_surfaces = [
            report_surface,
            runtime_surface,
            telemetry_surface,
            performance_surface,
            approval_surface,
            incident_surface,
            evolution_surface,
        ]
        paper_live_drift_surface = _aggregate_group_surface(
            "paper_live_drift",
            source_surfaces,
            snapshot_at=snapshot_at,
            unavailable_message="Paper/live drift view unavailable.",
            degraded_message="Paper/live drift view is available, but one or more supporting surfaces are degraded.",
        )
        if report is None and report_surface.get("status") != "degraded":
            if report_surface.get("status") == "ok":
                paper_live_drift_surface["status"] = "ok"
                paper_live_drift_surface["message"] = "No paper/live telemetry metrics available."
            else:
                paper_live_drift_surface["status"] = "unavailable"
                paper_live_drift_surface["message"] = "Paper/live drift view unavailable."
                paper_live_drift_surface.setdefault(
                    "staleness",
                    {"served_from": "unverifiable", "last_known_at": snapshot_at},
                )

        recommended_actions = []
        if report:
            recommended_actions = _normalize_drift_recommended_actions(
                report.get("recommended_actions") or [],
                plan_id=str(plan_id) if plan_id else None,
                primary_incident_id=primary_incident_id,
            )
        elif plan_id:
            recommended_actions = [
                {
                    "action_id": "open-deployment-review",
                    "label": "Open deployment review",
                    "reason": "A drift report is not yet available; inspect the current deployment context first.",
                    "target_ref": _alert_target_ref(
                        surface_id="PKT-001",
                        label="Open deployment review",
                        href=_deployment_review_href(str(plan_id)),
                        target_id=plan_id,
                    ),
                }
            ]

        return {
            "runtime_id": runtime_id,
            "plan_ref": (
                {
                    "plan_id": plan_id,
                    "href": _deployment_plan_href(str(plan_id)),
                }
                if plan_id
                else None
            ),
            "artifact_ref": (
                {
                    "artifact_id": artifact_id,
                    "artifact_version": artifact_version,
                }
                if artifact_id or artifact_version
                else None
            ),
            "paper_baseline": json.loads(json.dumps((report or {}).get("paper_baseline")))
            if report
            else None,
            "observed_state": json.loads(json.dumps((report or {}).get("observed_state")))
            if report
            else None,
            "drift_groups": json.loads(json.dumps((report or {}).get("drift_groups") or [])),
            "threshold_evaluation": json.loads(
                json.dumps(
                    (report or {}).get("threshold_evaluation")
                    or {
                        "overall_status": "unavailable",
                        "summary": "Paper/live drift report unavailable for this runtime.",
                        "breached_metric_ids": [],
                    }
                )
            ),
            "evidence_refs": _normalize_drift_evidence_refs(
                (report or {}).get("evidence_refs") or [],
                plan_id=str(plan_id) if plan_id else None,
                primary_incident_id=primary_incident_id,
            ),
            "recommended_actions": recommended_actions,
            "meta": {
                **_snapshot_meta(snapshot_at),
                "surfaces": {
                    "paper_live_drift": paper_live_drift_surface,
                    "drift_report": report_surface,
                    "runtime_binding": runtime_surface,
                    "telemetry_summary": telemetry_surface,
                    "telemetry_performance": performance_surface,
                    "approval_decision": approval_surface,
                    "incident": incident_surface,
                    "evolution": evolution_surface,
                },
                "supporting_counts": {
                    "active_incident_count": len(incidents),
                    "evolution_decision_count": len(evolution_decisions),
                },
            },
        }

    @router.get("/api/v1/bindings")
    def list_bindings(
        persona_id: Optional[str] = None,
        capital_pool_id: Optional[str] = None,
        role: Optional[str] = None,
        validity: Optional[str] = None,
        authorization: Optional[str] = Header(default=None),
    ):
        """CP-03: Persona capital binding list."""
        identity = _extract_identity(authorization)
        _require_read_role(identity)

        bindings = read_store.list_bindings(
            persona_id=persona_id,
            capital_pool_id=capital_pool_id,
            role=role,
            validity=validity,
        )
        snapshot_at = utc_now()
        return {
            "data": bindings,
            "meta": _read_surface_meta(
                "persona_bindings",
                "binding_list",
                snapshot_at=snapshot_at,
                total=len(bindings),
            ),
        }

    @router.post("/api/v1/bindings", status_code=201)
    def create_binding(
        payload: Dict[str, Any] = Body(...),
        authorization: Optional[str] = Header(default=None),
        x_tenant_id: Optional[str] = Header(default=None, alias="X-Tenant-Id"),
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    ):
        """Create a pending PersonaCapitalBinding through Capital owner authority."""
        identity = _extract_identity(authorization)
        _require_operator_role(identity)
        _reject_body_idempotency_key(payload)
        tenant_id = _resolve_tenant(identity, x_tenant_id, _bff_error)
        resolved_key = _resolve_final_idempotency_key(idempotency_key)
        request_hash = _stable_json_hash(
            {"route": "POST /api/v1/bindings", "tenant_id": tenant_id, "payload": payload}
        )
        persona_id = str(payload.get("persona_id") or "").strip()
        capital_pool_id = str(payload.get("capital_pool_id") or "").strip()
        if not persona_id or not capital_pool_id:
            missing = "persona_id" if not persona_id else "capital_pool_id"
            raise _bff_error(422, ErrorCode.VALIDATION_FAILED, f"{missing} is required", f"Persona capital binding requires a non-empty {missing}", precondition_failed=missing)
        req_id = payload.get("binding_id") or payload.get("id")
        binding_id = _stable_capital_resource_id("binding", operator_id=f"{identity.operator_id}:{tenant_id or ''}", idempotency_key=resolved_key, requested_id=req_id)
        role = str(payload.get("role") or "live_owner").strip()
        allowed_scope = str(payload.get("allowed_deployment_scope") or "live").strip()
        raw_sleeve = payload.get("capital_sleeve_id") if "capital_sleeve_id" in payload else payload.get("sleeve_id")
        if raw_sleeve is not None:
            capital_sleeve_id = str(raw_sleeve or "").strip() or None
        elif role == "paper_owner" and allowed_scope == "paper":
            capital_sleeve_id = None
        else:
            capital_sleeve_id = binding_id
        metadata = {
            **(payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}),
            "capital_sleeve_id": capital_sleeve_id,
            "_pantheon_owner_create": {
                "actor_id": identity.operator_id,
                "tenant_id": tenant_id,
                "idempotency_key": resolved_key,
                "request_hash": request_hash,
            },
        }
        owner_payload = {
            "actor_id": identity.operator_id,
            "actor_role": _capital_owner_role(identity),
            "tenant_id": tenant_id,
            "idempotency_key": resolved_key,
            "request_hash": request_hash,
            "binding_id": binding_id,
            "persona_id": persona_id,
            "capital_pool_id": capital_pool_id,
            "capital_sleeve_id": capital_sleeve_id,
            "role": role,
            "allowed_deployment_scope": allowed_scope,
            "mandate": payload.get("mandate"),
            "budget": payload.get("budget"),
            "effective_from": payload.get("effective_from"),
            "effective_to": payload.get("effective_to"),
            "created_by": identity.operator_id,
            "metadata": metadata,
        }
        try:
            try:
                result = create_capital_binding(owner_payload, auth_token=authorization, tenant_id=tenant_id)
            except TypeError:
                result = create_capital_binding(owner_payload, auth_token=authorization)
        except Exception as exc:
            _raise_capital_owner_error(exc, operation="create persona capital binding")
            raise
        sleeve = result.get("capital_sleeve_id") or (result.get("metadata") or {}).get("capital_sleeve_id") or capital_sleeve_id
        result = {**result, "capital_sleeve_id": sleeve, "status": result.get("status") or "pending"}
        return result

    @router.get("/api/v1/runtime-bindings")
    def list_runtime_bindings(
        deployment_mode: Optional[str] = None,
        version: Optional[str] = None,
        authorization: Optional[str] = Header(default=None),
        x_tenant_id: Optional[str] = Header(default=None, alias="X-Tenant-Id"),
    ):
        """RT-01: Runtime binding list."""
        identity = _extract_identity(authorization)
        _require_read_role(identity)
        tenant_id, allowed_tenants = _resolve_read_tenant_scope(identity, x_tenant_id)
        with _scoped_owner_read_tenant(tenant_id):
            bindings = read_store.list_runtime_bindings(
                deployment_mode=deployment_mode,
                version=version,
            )
            if tenant_id or allowed_tenants is not None:
                bindings = [
                    b for b in bindings
                    if isinstance(b, Mapping)
                    and runtime_binding_matches_tenant(b, tenant_id=tenant_id, allowed_tenants=allowed_tenants)
                ]
            snapshot_at = utc_now()
            return {
                "data": bindings,
                "meta": _read_surface_meta(
                    "runtime_bindings",
                    "runtime_binding_list",
                    snapshot_at=snapshot_at,
                    total=len(bindings),
                ),
            }

    @router.get("/api/v1/runtimes/{runtime_id}/status")
    def get_runtime_status(
        runtime_id: str,
        authorization: Optional[str] = Header(default=None),
        x_tenant_id: Optional[str] = Header(default=None, alias="X-Tenant-Id"),
    ):
        """RT-03: Runtime status detail."""
        identity = _extract_identity(authorization)
        _require_read_role(identity)
        tenant_id, allowed_tenants = _resolve_read_tenant_scope(identity, x_tenant_id)
        with _scoped_owner_read_tenant(tenant_id):
            snapshot_at = utc_now()
            runtime_surface = _dataset_surface_status("runtime_bindings", snapshot_at=snapshot_at)
            clean_id = runtime_id.strip()
            resolution = _resolve_current_runtime_binding_for_request(
                clean_id,
                surface=runtime_surface,
                tenant_id=tenant_id,
                allowed_tenants=allowed_tenants,
            )
            if resolution.status == "conflict":
                _raise_runtime_current_binding_conflict(clean_id, resolution.current_binding_ids)
            if resolution.status == "unavailable":
                _raise_runtime_read_surface_unavailable(runtime_surface, resolution.error, label="Runtime")
            if resolution.status == "no_current_binding":
                raise _bff_error(
                    404,
                    ErrorCode.RESOURCE_NOT_FOUND,
                    "Runtime has no current binding",
                    f"Runtime {runtime_id} has only historical/terminal bindings",
                    precondition_failed="no_current_runtime_binding",
                )
            if resolution.status != "found" or not resolution.binding:
                _raise_if_read_surface_unavailable(runtime_surface, label="Runtime")
                raise _bff_error(
                    404,
                    ErrorCode.RESOURCE_NOT_FOUND,
                    "Runtime not found",
                    f"Runtime {runtime_id} does not exist",
                )

            return {
                "data": resolution.binding,
                "meta": _read_surface_meta(
                    "runtime_bindings",
                    "runtime_status",
                    snapshot_at=snapshot_at,
                    surface=runtime_surface,
                ),
            }

    @router.get("/api/v1/bindings/{binding_id}")
    def get_binding(binding_id: str, authorization: Optional[str] = Header(default=None)):
        identity = _extract_identity(authorization)
        _require_read_role(identity)

        snapshot_at = utc_now()
        binding_surface = _dataset_surface_status("persona_bindings", snapshot_at=snapshot_at)
        binding = read_store.get_binding(binding_id)
        if not binding:
            _raise_if_read_surface_unavailable(binding_surface, label="Binding")
            raise _bff_error(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                "Binding not found",
                f"Binding {binding_id} does not exist",
            )

        persona = read_store.get_persona(binding.get("persona_id"))
        payload = dict(binding)
        if persona:
            payload["persona"] = persona

        return {
            "data": payload,
            "meta": _read_surface_meta(
                "persona_bindings",
                "binding_detail",
                snapshot_at=snapshot_at,
                surface=binding_surface,
            ),
        }

    @router.get("/api/v1/runtime-bindings/{binding_id}")
    def get_runtime_binding(
        binding_id: str,
        authorization: Optional[str] = Header(default=None),
        x_tenant_id: Optional[str] = Header(default=None, alias="X-Tenant-Id"),
    ):
        identity = _extract_identity(authorization)
        _require_read_role(identity)
        tenant_id, allowed_tenants = _resolve_read_tenant_scope(identity, x_tenant_id)
        with _scoped_owner_read_tenant(tenant_id):
            snapshot_at = utc_now()
            runtime_binding_surface = _dataset_surface_status("runtime_bindings", snapshot_at=snapshot_at)
            try:
                runtime_binding = read_store.get_runtime_binding(binding_id)
            except Exception as exc:
                _raise_runtime_read_surface_unavailable(runtime_binding_surface, str(exc), label="Runtime binding")
                runtime_binding = None
            if runtime_binding and (tenant_id or allowed_tenants is not None):
                if not runtime_binding_matches_tenant(
                    runtime_binding,
                    tenant_id=tenant_id,
                    allowed_tenants=allowed_tenants,
                ):
                    runtime_binding = None
            if not runtime_binding:
                _raise_if_read_surface_unavailable(runtime_binding_surface, label="Runtime binding")
                raise _bff_error(
                    404,
                    ErrorCode.RESOURCE_NOT_FOUND,
                    "Runtime binding not found",
                    f"Runtime binding {binding_id} does not exist",
                )

            plan = read_store.get_deployment_plan(runtime_binding.get("plan_id", ""))
            payload = dict(runtime_binding)
            if plan:
                payload["deployment_plan"] = plan

            return {
                "data": payload,
                "meta": _read_surface_meta(
                    "runtime_bindings",
                    "runtime_binding_detail",
                    snapshot_at=snapshot_at,
                    surface=runtime_binding_surface,
                ),
            }

    @router.get("/api/v1/runtimes/{runtime_id}/rollbacks")
    def get_runtime_rollbacks(runtime_id: str, authorization: Optional[str] = Header(default=None)):
        identity = _extract_identity(authorization)
        _require_read_role(identity)

        # An unavailable/unconfigured rollback owner now raises instead of
        # returning a false-healthy empty list; this route is not
        # owner-observation aware, so it keeps its prior best-effort
        # empty-list behavior instead of turning a missing owner into a 500.
        try:
            rollbacks = read_store.get_rollbacks(runtime_id)
        except Exception:
            rollbacks = []
        return {
            "data": rollbacks,
            "meta": {
                "staleness": _meta_staleness(),
            },
        }

    @router.get("/api/v1/operator/runtime-state")
    def list_operator_runtime_state(
        deployment_stage: Optional[str] = None,
        status: Optional[str] = None,
        sort_by: str = Query(default="last_updated_at"),
        sort_order: str = Query(default="desc"),
        page_token: Optional[str] = None,
        page_size: int = Query(default=20, ge=1, le=200),
        authorization: Optional[str] = Header(default=None),
    ):
        identity = _extract_identity(authorization)
        _require_read_role(identity)

        if sort_by not in _RUNTIME_STATE_SORT_FIELDS:
            raise _bff_error(
                422,
                ErrorCode.VALIDATION_FAILED,
                "Invalid sort_by",
                f"sort_by must be one of {sorted(_RUNTIME_STATE_SORT_FIELDS)}",
            )
        if sort_order not in _RUNTIME_STATE_SORT_ORDERS:
            raise _bff_error(
                422,
                ErrorCode.VALIDATION_FAILED,
                "Invalid sort_order",
                f"sort_order must be one of {sorted(_RUNTIME_STATE_SORT_ORDERS)}",
            )

        requested_stages = {
            value.lower() for value in (_split_csv_query(deployment_stage) or [])
        }
        requested_statuses = {
            value.lower() for value in (_split_csv_query(status) or [])
        }
        snapshot_at = utc_now()

        bindings = read_store.list_runtime_bindings()
        if requested_stages:
            bindings = [
                binding
                for binding in bindings
                if str(
                    binding.get("deployment_stage") or binding.get("deployment_mode") or ""
                ).lower() in requested_stages
            ]
        if requested_statuses:
            bindings = [
                binding
                for binding in bindings
                if str(binding.get("status") or "").lower() in requested_statuses
            ]

        runtimes = [
            _project_operator_runtime_state_row(binding)
            for binding in bindings
        ]
        runtimes = _sort_runtime_state_rows(
            runtimes,
            sort_by=sort_by,
            sort_order=sort_order,
        )

        runtime_roster_surface = _dataset_surface_status(
            "runtime_bindings",
            snapshot_at=snapshot_at,
        )
        telemetry_surface = _dataset_surface_status(
            "telemetry_summaries",
            snapshot_at=snapshot_at,
        )
        if runtimes and any(row.get("telemetry_summary") is None for row in runtimes):
            if telemetry_surface.get("status") == "ok":
                telemetry_surface["status"] = "degraded"
            telemetry_surface.setdefault(
                "message",
                "Telemetry summary unavailable for one or more runtimes on the runtime-state board.",
            )
            telemetry_surface.setdefault(
                "staleness",
                {"served_from": "unverifiable", "last_known_at": snapshot_at},
            )

        monitoring_surface = _dataset_surface_status(
            "paper_runtime_monitoring_sessions",
            snapshot_at=snapshot_at,
        )
        paper_runtime_rows = [
            row for row in runtimes
            if str(row.get("deployment_stage") or "").lower() == "paper"
        ]
        if paper_runtime_rows and any(
            row.get("paper_runtime_monitoring") is None
            for row in paper_runtime_rows
        ):
            if monitoring_surface.get("status") == "ok":
                monitoring_surface["status"] = "degraded"
            monitoring_surface.setdefault(
                "message",
                "Paper runtime monitoring session evidence is unavailable for one or more paper runtimes.",
            )
            monitoring_surface.setdefault(
                "staleness",
                {"served_from": "unverifiable", "last_known_at": snapshot_at},
            )

        rollback_history_surface = _dataset_surface_status(
            "rollbacks",
            snapshot_at=snapshot_at,
        )
        support_surfaces = {
            "runtime_roster": runtime_roster_surface,
            "telemetry_summary": telemetry_surface,
            "paper_runtime_monitoring": monitoring_surface,
            "rollback_history": rollback_history_surface,
        }
        degraded_support_surfaces = _runtime_state_degraded_support_surfaces(support_surfaces)

        runtime_state_surface = _composed_surface_status(
            snapshot_at=snapshot_at,
            available=runtime_roster_surface.get("status") != "unavailable",
            missing_message="Runtime roster unavailable for the operator runtime-state board.",
        )
        if runtime_roster_surface.get("status") == "degraded":
            runtime_state_surface["status"] = "degraded"
        elif runtime_roster_surface.get("status") == "unavailable":
            runtime_state_surface["status"] = "unavailable"
        elif any(
            surface.get("status") != "ok"
            for surface in (telemetry_surface, monitoring_surface, rollback_history_surface)
        ):
            runtime_state_surface["status"] = "degraded"
            runtime_state_surface.setdefault(
                "message",
                "Runtime-state board is available, but one or more supporting surfaces are degraded or unavailable.",
            )
            runtime_state_surface.setdefault(
                "staleness",
                {"served_from": "unverifiable", "last_known_at": snapshot_at},
            )
        runtime_state_surface["support_surface_status"] = {
            key: surface.get("status") for key, surface in support_surfaces.items()
        }
        if degraded_support_surfaces:
            runtime_state_surface["degraded_support_surfaces"] = degraded_support_surfaces

        total = len(runtimes)
        if runtime_state_surface.get("status") == "unavailable":
            runtimes = []
            next_page_token = None
        else:
            runtimes, next_page_token = _page_slice(runtimes, page_token, page_size)

        meta = _snapshot_meta(snapshot_at)
        meta["total"] = total
        meta["sort"] = {
            "sort_by": sort_by,
            "sort_order": sort_order,
        }
        meta["surfaces"] = {
            "runtime_state": runtime_state_surface,
            "runtime_roster": runtime_roster_surface,
            "telemetry_summary": telemetry_surface,
            "paper_runtime_monitoring": monitoring_surface,
            "rollback_history": rollback_history_surface,
        }

        return {
            "runtimes": runtimes,
            "page_info": {
                "next_page_token": next_page_token,
            },
            "meta": meta,
        }

    @router.get("/api/v1/operator/paper-live-drift/{runtime_id}")
    def get_operator_paper_live_drift(
        runtime_id: str,
        authorization: Optional[str] = Header(default=None),
        x_tenant_id: Optional[str] = Header(default=None, alias="X-Tenant-Id"),
    ):
        identity = _extract_identity(authorization)
        _require_read_role(identity)
        tenant_id, allowed_tenants = _resolve_read_tenant_scope(identity, x_tenant_id)
        with _scoped_owner_read_tenant(tenant_id):
            snapshot_at = utc_now()
            runtime_surface = _dataset_surface_status("runtime_bindings", snapshot_at=snapshot_at)
            clean_id = runtime_id.strip()
            resolution = _resolve_current_runtime_binding_for_request(
                clean_id,
                surface=runtime_surface,
                tenant_id=tenant_id,
                allowed_tenants=allowed_tenants,
            )
            if resolution.status == "conflict":
                _raise_runtime_current_binding_conflict(clean_id, resolution.current_binding_ids)
            if resolution.status == "no_current_binding":
                raise _bff_error(
                    404,
                    ErrorCode.RESOURCE_NOT_FOUND,
                    "Runtime has no current binding",
                    f"Runtime {runtime_id} has only historical/terminal bindings",
                    precondition_failed="no_current_runtime_binding",
                )
            runtime_binding = resolution.binding if resolution.status == "found" else None
            if runtime_binding is not None:
                report = _read_paper_live_drift_report(
                    runtime_id,
                    binding_id=_binding_identity_for_drift(runtime_binding),
                    resolve_binding=False,
                    tenant_id=tenant_id,
                    allowed_tenants=allowed_tenants,
                )
            elif not (tenant_id or allowed_tenants is not None) and resolution.status != "unavailable":
                report = _read_paper_live_drift_report(
                    runtime_id,
                    binding_id=None,
                    resolve_binding=False,
                )
            else:
                report = None
            if runtime_binding is None and report is None:
                if resolution.status == "unavailable":
                    _raise_runtime_read_surface_unavailable(runtime_surface, resolution.error, label="Runtime")
                _raise_if_read_surface_unavailable(runtime_surface, label="Runtime")
                raise _bff_error(
                    404,
                    ErrorCode.RESOURCE_NOT_FOUND,
                    "Runtime drift view not found",
                    f"Runtime {runtime_id} does not exist",
                )

            return _build_operator_paper_live_drift_payload(
                runtime_id,
                snapshot_at,
                runtime_binding=runtime_binding,
                report=report,
                tenant_id=tenant_id,
                allowed_tenants=allowed_tenants,
            )

    @router.get("/bff/runtimes/{runtime_id}/ooda")
    def bff_list_runtime_ooda_packets(
        runtime_id: str,
        page_token: Optional[str] = None,
        page_size: int = Query(default=20, ge=1, le=200),
        authorization: Optional[str] = Header(default=None),
    ):
        """BFF: list OODA packets linked to a runtime or RuntimeBinding."""
        identity = _extract_identity(authorization)
        _require_read_role(identity)
        _require_ooda_packet_routes_enabled()
        clean_id = runtime_id.strip()
        packets = read_store.list_ooda_packets_for_runtime(clean_id)
        return _ooda_packet_list_payload(
            packets,
            surface_key="runtime_ooda_packets",
            page_token=page_token,
            page_size=page_size,
            related={"type": "Runtime", "id": clean_id},
        )

    @router.get("/api/v1/runtime/{runtime_id}/events/stream")
    def stream_runtime_events(
        runtime_id: str,
        last_event_id: Optional[str] = Query(default=None, alias="last_event_id"),
        authorization: Optional[str] = Header(default=None),
    ):
        """RT-SSE: Server-Sent Events stream for runtime state changes.

        Supports reconnection via ``?last_event_id=`` to replay missed events.
        BFF_API_CONTRACT.md §11.2
        """
        identity = _extract_identity(authorization)
        _require_read_role(identity)

        return _handle_sse_stream("runtime", _runtime_events, _runtime_subscribers, last_event_id)

    _RUNTIME_CREATE_REQUIRED_FIELDS = ("name", "persona_id", "binding_id", "deployment_plan_id")

    _VALID_RUNTIME_KINDS = {"paper", "live"}

    def _runtime_create_required_string(payload: Dict[str, Any], field: str) -> str:
        value = str(payload.get(field) or "").strip()
        if value:
            return value
        raise _bff_error(
            422,
            ErrorCode.VALIDATION_FAILED,
            f"{field} is required",
            f"Runtime create requires a non-empty {field}.",
            precondition_failed=field,
        )

    def _runtime_binding_matches_create(binding: Dict[str, Any], binding_id: str) -> bool:
        candidate_ids = {
            str(binding.get("binding_id") or "").strip(),
            str(binding.get("runtime_binding_id") or "").strip(),
            str(binding.get("persona_capital_binding_id") or "").strip(),
        }
        return binding_id in candidate_ids

    def _existing_runtime_binding(binding_id: str) -> Optional[Dict[str, Any]]:
        return next(
            (binding for binding in read_store.list_runtime_bindings() if _runtime_binding_matches_create(binding, binding_id)),
            None,
        )

    def _raise_runtime_binding_conflict(existing: Dict[str, Any], binding_id: str) -> None:
        runtime_id = existing.get("runtime_id") or existing.get("id") or binding_id
        raise _bff_error(
            409,
            ErrorCode.RESOURCE_CONFLICT,
            "Binding already has a runtime",
            f"Binding {binding_id} is already attached to runtime {runtime_id}.",
            precondition_failed="binding_id",
            suggestion="Use the existing runtime or choose an unbound binding.",
        )

    def _project_runtime_create_response(record: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": record.get("runtime_id") or record.get("id"),
            "name": record.get("name"),
            "state": record.get("state") or "stopped",
            "persona_id": record.get("persona_id"),
            "binding_id": record.get("binding_id"),
            "deployment_plan_id": record.get("deployment_plan_id") or record.get("plan_id"),
            "runtime_kind": record.get("runtime_kind") or record.get("deployment_mode"),
            "created_at": record.get("created_at"),
        }

    @router.post("/bff/runtimes", status_code=201)
    def bff_create_runtime(
        payload: Dict[str, Any] = Body(...),
        authorization: Optional[str] = Header(default=None),
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    ):
        """BFF: create a runtime binding in stopped state."""
        identity = _extract_identity(authorization)
        _require_operator_role(identity)
        _reject_body_idempotency_key(payload)
        resolved_key = _resolve_final_idempotency_key(idempotency_key)
        dry_run = _request_dry_run_requested()

        fields = {
            field: _runtime_create_required_string(payload, field)
            for field in _RUNTIME_CREATE_REQUIRED_FIELDS
        }
        runtime_kind = str(payload.get("runtime_kind") or "").strip().lower()
        if runtime_kind not in _VALID_RUNTIME_KINDS:
            raise _bff_error(
                422,
                ErrorCode.VALIDATION_FAILED,
                "runtime_kind is invalid",
                "runtime_kind must be one of: paper, live.",
                precondition_failed="runtime_kind",
            )

        # Idempotency lives with the owner: a binding already recorded under this key is a replay.
        existing = _existing_runtime_binding(fields["binding_id"])
        replayed = existing if existing is not None and existing.get("idempotency_key") == resolved_key else None
        if existing is not None and replayed is None:
            _raise_runtime_binding_conflict(existing, fields["binding_id"])

        snapshot_at = utc_now()
        client_runtime_id = str(payload.get("runtime_id") or payload.get("id") or "").strip()
        runtime_id = client_runtime_id or f"runtime-{hashlib.sha256(resolved_key.encode('utf-8')).hexdigest()[:16]}"
        record = {
            "id": runtime_id,
            "runtime_id": runtime_id,
            "name": fields["name"],
            "state": "stopped",
            "status": "stopped",
            "persona_id": fields["persona_id"],
            "binding_id": fields["binding_id"],
            "deployment_plan_id": fields["deployment_plan_id"],
            "runtime_kind": runtime_kind,
            "created_at": snapshot_at,
        }
        create_owner_binding = getattr(read_store, "create_runtime_binding", None)
        if not dry_run and replayed is not None:
            record = replayed
        elif not dry_run:
            if not _accepts_idempotency_key(create_owner_binding):
                raise _bff_error(
                    503,
                    ErrorCode.DEPENDENCY_UNAVAILABLE,
                    "Runtime owner cannot honor Idempotency-Key",
                    "The runtime owner does not accept the client idempotency key; refusing to create a runtime without durable idempotency.",
                    precondition_failed="owner_idempotency_unsupported",
                )
            record = create_owner_binding(
                idempotency_key=resolved_key,
                runtime_id=runtime_id,
                name=fields["name"],
                persona_id=fields["persona_id"],
                binding_id=fields["binding_id"],
                deployment_plan_id=fields["deployment_plan_id"],
                runtime_kind=runtime_kind,
                actor_id=identity.operator_id,
                created_at=snapshot_at,
                params=payload.get("params") if isinstance(payload.get("params"), dict) else {},
            )
        data = _project_runtime_create_response(record)
        surface = _dataset_surface_status("runtime_bindings", snapshot_at=snapshot_at)
        meta = _snapshot_meta(snapshot_at)
        meta["surfaces"] = {"runtimes": surface}
        meta["evidenceKind"] = "runtime.create"
        meta["evidence_kind"] = "runtime.create"
        if dry_run:
            return _dry_run_success_response(
                data,
                snapshot_at=snapshot_at,
                idempotency_key=resolved_key,
                evidence_kind="runtime.create",
                extra_meta={"surfaces": {"runtimes": surface}},
            )
        if replayed is not None:
            return {"data": data, "meta": meta}
        event_payload = {
            "runtime_id": data["id"],
            "binding_id": data["binding_id"],
            "persona_id": data["persona_id"],
            "deployment_plan_id": data["deployment_plan_id"],
            "runtime_kind": data["runtime_kind"],
            "state": data["state"],
            "created_at": data["created_at"],
        }
        _publish_event(
            _sse_buffers["runtime"],
            _sse_subscribers["runtime"],
            "runtime.created",
            event_payload,
        )
        _publish_event(
            _sse_buffers["runtime"],
            _sse_subscribers["runtime"],
            "management.runtime-status",
            event_payload,
        )

        return {"data": data, "meta": meta}

    @router.get("/bff/runtimes")
    @request_read_scope()
    def bff_list_runtimes(
        status: Optional[str] = None,
        deployment_stage: Optional[str] = None,
        list_scope: Literal["current", "test", "retired", "all"] = "all",
        view: Optional[Literal["summary"]] = None,
        page_token: Optional[str] = None,
        page_size: int = Query(default=20, ge=1, le=200),
        authorization: Optional[str] = Header(default=None),
        x_tenant_id: Optional[str] = Header(default=None, alias="X-Tenant-Id"),
    ):
        """BFF: list runtime bindings (execute-plans compatibility surface)."""
        identity = _extract_identity(authorization)
        _require_read_role(identity)
        tenant_id, allowed_tenants = _resolve_read_tenant_scope(identity, x_tenant_id)
        with _scoped_owner_read_tenant(tenant_id):
            snapshot_at = utc_now()
            bindings = read_store.list_runtime_bindings()
            if tenant_id or allowed_tenants is not None:
                bindings = [
                    b for b in bindings
                    if isinstance(b, Mapping)
                    and runtime_binding_matches_tenant(b, tenant_id=tenant_id, allowed_tenants=allowed_tenants)
                ]
            personas, directory_ok = persona_directory(read_store)
            personas_by_id = {str(p.get("persona_id") or p.get("id") or ""): p for p in personas}
            bindings = [
                dict(b, list_scope=classify_runtime_list_scope(
                    b, persona_directory_ok=directory_ok, personas_by_id=personas_by_id,
                ))
                for b in bindings
            ]
            if list_scope != "all":
                bindings = [b for b in bindings if b["list_scope"] == list_scope]
            if status:
                requested_statuses = {v.strip().lower() for v in status.split(",") if v.strip()}
                bindings = [b for b in bindings if str(b.get("status") or "").lower() in requested_statuses]
            if deployment_stage:
                requested_stages = {v.strip().lower() for v in deployment_stage.split(",") if v.strip()}
                bindings = [
                    b for b in bindings
                    if str(b.get("deployment_stage") or b.get("deployment_mode") or "").lower() in requested_stages
                ]

            surface = _dataset_surface_status("runtime_bindings", snapshot_at=snapshot_at)
            if surface.get("status") == "unavailable":
                bindings = []
                next_page_token = None
            else:
                total = len(bindings)
                bindings, next_page_token = _page_slice(bindings, page_token, page_size)
                _names = current_resolver(read_store)
                bindings = [_names.annotate(dict(b)) for b in bindings]
                if view == "summary":
                    summary = []
                    for binding in bindings:
                        row = dict(binding)
                        metadata = row.pop("metadata", None)
                        admission = metadata.get("session_admission") if isinstance(metadata, dict) else None
                        admission = admission if isinstance(admission, dict) and str(row.get("status") or "").lower() == "paused" else {}
                        row.update(
                            pause_reason_code=admission.get("reason_code"),
                            paused_at=admission.get("observed_at"),
                            market_input_as_of=admission.get("source_event_time"),
                        )
                        summary.append(row)
                    bindings = summary

            meta = _snapshot_meta(snapshot_at)
            meta["total"] = 0 if surface.get("status") == "unavailable" else total
            meta["surfaces"] = {"runtimes": surface}
            staleness = _meta_staleness()
            if staleness is not None:
                meta["staleness"] = staleness

            return {
                "items": bindings,
                "page_info": {"next_page_token": next_page_token},
                "meta": meta,
            }

    @router.get("/bff/runtimes/{runtime_id}")
    def bff_get_runtime(
        runtime_id: str,
        authorization: Optional[str] = Header(default=None),
        x_tenant_id: Optional[str] = Header(default=None, alias="X-Tenant-Id"),
    ):
        """BFF: get a runtime binding detail by runtime_id."""
        identity = _extract_identity(authorization)
        _require_read_role(identity)
        tenant_id, allowed_tenants = _resolve_read_tenant_scope(identity, x_tenant_id)
        with _scoped_owner_read_tenant(tenant_id):
            snapshot_at = utc_now()
            surface = _dataset_surface_status("runtime_bindings", snapshot_at=snapshot_at)
            clean_id = runtime_id.strip()
            resolution = _resolve_current_runtime_binding_for_request(
                clean_id,
                surface=surface,
                tenant_id=tenant_id,
                allowed_tenants=allowed_tenants,
            )
            if resolution.status == "conflict":
                _raise_runtime_current_binding_conflict(clean_id, resolution.current_binding_ids)
            if resolution.status == "unavailable":
                _raise_runtime_read_surface_unavailable(surface, resolution.error, label="Runtime")
            if resolution.status == "no_current_binding":
                raise _bff_error(
                    404,
                    ErrorCode.RESOURCE_NOT_FOUND,
                    "Runtime has no current binding",
                    f"Runtime {runtime_id} has only historical/terminal bindings",
                    precondition_failed="no_current_runtime_binding",
                )

            binding = resolution.binding if resolution.status == "found" else None
            if not binding:
                # Historical binding_id lookup only when no runtime_id matched.
                try:
                    binding = read_store.get_runtime_binding(clean_id)
                except Exception as exc:
                    _raise_runtime_read_surface_unavailable(surface, str(exc), label="Runtime")
                    binding = None
                if binding and (tenant_id or allowed_tenants is not None):
                    if not runtime_binding_matches_tenant(
                        binding,
                        tenant_id=tenant_id,
                        allowed_tenants=allowed_tenants,
                    ):
                        binding = None
            if not binding:
                _raise_if_read_surface_unavailable(surface, label="Runtime")
                raise _bff_error(
                    404,
                    ErrorCode.RESOURCE_NOT_FOUND,
                    "Runtime not found",
                    f"Runtime {runtime_id} does not exist",
                )

            meta = _snapshot_meta(snapshot_at)
            meta["surfaces"] = {"runtime": surface}
            binding = current_resolver(read_store).annotate(dict(binding))
            return {
                "data": binding,
                "meta": meta,
            }

    @router.get("/bff/v5/execution/persona-health")
    @request_read_scope()
    def bff_v5_execution_persona_health(
        authorization: Optional[str] = Header(default=None),
    ):
        """BFF BFF-B2-006: v5 execution persona-health list."""
        _require_read_role(_extract_identity(authorization))
        snapshot_at = utc_now()
        persona_surface = _dataset_surface_status("personas", snapshot_at=snapshot_at)
        league = read_store.list_persona_league(include_market_persona_defaults=True)
        league_surface = _composed_dataset_surface_status(
            "persona_league",
            league,
            snapshot_at=snapshot_at,
            source="composed_market_persona_defaults",
        )
        health_items = _build_persona_health_items(
            snapshot_at,
            include_market_persona_defaults=True,
            **(
                {"league": league}
                if "league" in inspect.signature(_build_persona_health_items).parameters
                else {}
            ),
        )
        return {
            "data": health_items,
            "items": health_items,
            "page_info": {"next_page_token": None, "total": len(health_items)},
            "meta": {
                "snapshot_at": snapshot_at,
                "surfaces": {
                    "persona_health": persona_surface,
                    "persona_league": league_surface,
                },
            },
        }

    @router.get("/bff/v5/execution/strategy-health")
    def bff_v5_execution_strategy_health(
        authorization: Optional[str] = Header(default=None),
    ):
        """BFF BFF-B2-006: v5 execution strategy-health list."""
        _require_read_role(_extract_identity(authorization))
        snapshot_at = utc_now()
        strategy_surface = _dataset_surface_status("strategy_specs", snapshot_at=snapshot_at)
        strategies = read_store.list_strategy_specs()
        health_items = [
            {
                "id": s.get("strategy_id") or s.get("id"),
                "strategy_id": s.get("strategy_id") or s.get("id"),
                "name": s.get("name") or s.get("strategy_id"),
                "health": "healthy" if str(s.get("status") or "") == "active" else "degraded",
                "status": s.get("status"),
            }
            for s in strategies
        ]
        return {
            "items": health_items,
            "meta": {"snapshot_at": snapshot_at, "surfaces": {"strategy_health": strategy_surface}},
        }

    return router
