"""Evolution domain canonical router.

Design units:
- ACG-01-EVOEXP (docs/04/pantheon_architecture_cleanup_gap_2026-08-27): Reusable evolution experiment
  and evolution program management routes.
- OPGAP-BE-EVOLUTION-ROUTER-20260830: Full domain router extraction handling 13 evolution domain
  routes:
  1. GET /bff/evolution-programs/{program_id}/ooda: OODA packets for evolution program
  2. GET /bff/management/evolution-journal: Aggregated management evolution journal with filters & lineage
  3. GET /api/v1/evolution-decisions: Paginated and filtered evolution decisions
  4. GET /api/v1/evolution-decisions/{decision_id}: Detail for evolution decision
  5. GET /api/v1/freeze-orders: Active and historical freeze orders
  6. GET /api/v1/rollbacks: Global runtime rollbacks
  7. GET /api/v1/lineage: Lineage edge and artifact records
  8. GET /api/v1/lineage/edges/{edge_id}: Lineage edge detail
  9. GET /api/v1/lineage/graph: Lineage graph traversal
  10. GET /api/v1/lineage/inspiration/{artifact_id}: BFF-composed inspiration graph
  11. GET /api/v1/telemetry: Telemetry events list
  12. GET /api/v1/telemetry/{runtime_id}/summary: Telemetry summary for a runtime
  13. GET /api/v1/telemetry/{artifact_id}/performance: Performance chart for an artifact

Also preserves the 7 evolution programs routes via ``create_evolution_programs_router``:
  - GET /bff/evolution-programs
  - POST /bff/evolution-programs
  - GET /bff/evolution-programs/{program_id}
  - PATCH /bff/evolution-programs/{program_id}
  - GET /bff/evolution-programs/{program_id}/runs
  - GET /bff/evolution-programs/{program_id}/candidates
  - POST /bff/evolution-programs/{program_id}/actions/{action_id}
"""
from __future__ import annotations

import json
import logging
import hashlib
import time
from contextlib import contextmanager
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
from threading import Lock
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from fastapi import APIRouter, Body, Header, HTTPException, Query, Response

from services.control_plane.bff.command_adapters.base import ActionUnavailableError
from services.control_plane.bff.models import ErrorCode, ObjectType
from services.control_plane.bff.ports.lifecycle_telemetry_governance import PostmortemsUnavailableError
from services.control_plane.bff.research import discovery_projection
from services.control_plane.bff.ports.evolution_program_commands import (
    EvolutionProgramCommandError,
    EvolutionProgramCommandPort,
)
from services.evolution.program_service import (
    APPROVER_ROLES as _CANONICAL_APPROVER_ROLES,
    allowed_actions as compute_program_allowed_actions,
)

from .service import (
    EvolutionService,
    JournalIncidentClassCache,
    _incident_subject_class,
    _EVOLUTION_JOURNAL_ALLOWED_VIEWS,
    _EVOLUTION_JOURNAL_REFERENCE_FIELD_CATEGORY,
    _EVOLUTION_JOURNAL_TARGET_TYPE_CATEGORY,
    _management_prune_camel_aliases,
    _management_record_id,
    evolution_journal_auto_proposal_counts,
    evolution_journal_csv_filter,
    evolution_journal_decision_evidence_class,
    evolution_journal_decision_item,
    evolution_journal_filter_by_view,
    evolution_journal_filter_items,
    evolution_journal_freeze_order_item,
    evolution_journal_is_registered_seed_id,
    evolution_journal_member_baselines,
    evolution_journal_pool_version_items,
    evolution_journal_subject_class,
    evolution_journal_incident_refs_to_read,
    evolution_journal_incident_ref,
    EVOLUTION_JOURNAL_MAX_INCIDENT_READS,
    EVOLUTION_JOURNAL_HIDDEN_SUBJECT_CLASSES,
    EVOLUTION_JOURNAL_MAX_POOL_PERSONAS,
    persona_record_tenant_id,
    evolution_journal_postmortem_item,
    evolution_journal_read_postmortems,
    evolution_journal_rollback_item,
    evolution_journal_summary,
    evolution_journal_surfaces,
    evolution_journal_target,
    evolution_journal_timestamp,
    evolution_journal_type_filter,
    ew04_inspiration_payload,
    ew04_inspiration_projection_from_lineage_edges,
    ooda_packet_list_payload,
    ooda_packet_routes_enabled,
    project_evolution_decision_contract,
    project_freeze_order_contract,
    project_rollback_contract,
)

log = logging.getLogger(__name__)

PageSlice = Callable[[Sequence[Any], Optional[str], int], Tuple[List[Any], Optional[str]]]
SnapshotMeta = Callable[[str], Dict[str, Any]]
SurfaceStatus = Callable[..., Dict[str, Any]]
SubmitAction = Callable[..., Any]


def _default_utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _default_page_slice(
    items: Sequence[Any], page_token: Optional[str], page_size: int
) -> Tuple[List[Any], Optional[str]]:
    try:
        start = int(page_token) if page_token else 0
    except (TypeError, ValueError):
        start = 0
    end = start + page_size
    next_page_token = str(end) if end < len(items) else None
    return list(items[start:end]), next_page_token


def _default_snapshot_meta(snapshot_at: str) -> Dict[str, Any]:
    return {"snapshot_at": snapshot_at}


def _default_dataset_surface_status(dataset: str, *, snapshot_at: str, **kwargs: Any) -> Dict[str, Any]:
    source = kwargs.get("source", "ok")
    has_data = kwargs.get("has_data")
    if source in ("missing", "unavailable") or has_data is False:
        return {"status": "unavailable", "dataset": dataset, "snapshot_at": snapshot_at, "source": source}
    if source == "local_snapshot":
        return {"status": "degraded", "dataset": dataset, "snapshot_at": snapshot_at, "source": source}
    return {"status": "available", "dataset": dataset, "snapshot_at": snapshot_at, "source": source}


def _default_read_surface_meta(
    dataset: str,
    surface_key: str,
    *,
    snapshot_at: Optional[str] = None,
    total: Optional[int] = None,
    surface: Optional[Dict[str, Any]] = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    now = snapshot_at or _default_utc_now()
    surf = surface or {"status": "ok", "source": "ok", "dataset": dataset}
    meta: Dict[str, Any] = {
        "snapshot_at": now,
        "surfaces": {surface_key: surf},
    }
    if total is not None:
        meta["total"] = total
    return meta


def _default_raise_if_read_surface_unavailable(surface: Dict[str, Any], *, label: str) -> None:
    if surface.get("status") == "unavailable":
        raise HTTPException(
            status_code=503,
            detail={
                "code": ErrorCode.DEPENDENCY_UNAVAILABLE.value,
                "message": f"{label} read surface unavailable",
                "reason": str(surface.get("message") or surface.get("note") or f"{label} downstream read source is unavailable."),
                "precondition_failed": "read_surface_unavailable",
                "suggestion": "Verify the owning service URL and health before retrying this read.",
            },
        )


def _default_extract_identity(authorization: Optional[str] = None) -> Any:
    class DummyIdentity:
        operator_id = "operator-1"
        roles = {"operator", "viewer", "admin"}

    return DummyIdentity()


def _default_require_read_role(identity: Any) -> None:
    pass


def _default_require_operator_role(identity: Any) -> None:
    pass


def _default_bff_error(status_code: int, code: Any, message: str, reason: Optional[str] = None, **kwargs: Any) -> HTTPException:
    code_val = code.value if hasattr(code, "value") else str(code)
    return HTTPException(
        status_code=status_code,
        detail={"code": code_val, "message": message, "reason": reason or message, **kwargs},
    )


def _identity_tenant(identity: Any) -> Optional[str]:
    """Resolve the authenticated caller's tenant from identity claims.

    Mirrors ``services/control-plane/bff/control_loops/router.py::_identity_tenant``.
    Never trusts a client-supplied body field as the tenant of record; the BFF
    forwards this resolved value to the Evolution service's write port, which
    revalidates it against its own authenticated request scope.
    """
    claims = getattr(identity, "claims", {})
    if not isinstance(claims, dict):
        return None
    for key in ("tenant_id", "tenantId", "tid", "org_id"):
        value = claims.get(key)
        if value:
            return str(value).strip() or None
    tenant = claims.get("tenant")
    if isinstance(tenant, dict) and tenant.get("id"):
        return str(tenant["id"]).strip() or None
    return None


_PROGRAM_PATCH_ALLOWED_FIELDS = {"name"}
_APPROVER_PROGRAM_ACTIONS = {
    "approve_program",
    "reject_program",
    "retire_program",
    "freeze_generation",
    "promote_candidate_paper",
    "promote_candidate_live",
    "approve_mutation",
    "reject_mutation",
}


def _resolve_caller_program_role(identity: Any) -> str:
    raw_roles = getattr(identity, "roles", set()) or set()
    normalized = {str(r).strip().lower() for r in raw_roles if r}
    if normalized & _CANONICAL_APPROVER_ROLES:
        return "approver"
    if "operator" in normalized:
        return "operator"
    return "viewer"


def _attach_program_allowed_actions(program: Dict[str, Any], identity: Any) -> Dict[str, Any]:
    actor_role = _resolve_caller_program_role(identity)
    actor_id = str(getattr(identity, "operator_id", "") or "")
    actions = compute_program_allowed_actions(program, actor_role, actor_id)
    return {
        **program,
        "allowed_actions": actions,
        "allowedActions": actions,
    }


def _program_command_error_code(status_code: int) -> ErrorCode:
    return {
        401: ErrorCode.AUTH_REQUIRED,
        403: ErrorCode.FORBIDDEN,
        404: ErrorCode.RESOURCE_NOT_FOUND,
        409: ErrorCode.RESOURCE_CONFLICT,
        422: ErrorCode.VALIDATION_FAILED,
    }.get(status_code, ErrorCode.DEPENDENCY_UNAVAILABLE)


def _raise_program_command_error(bff_error: Callable[..., Exception], exc: "EvolutionProgramCommandError") -> None:
    raise bff_error(
        exc.status_code,
        _program_command_error_code(exc.status_code),
        "Evolution program command failed",
        str(exc),
    ) from exc


def _filter_by_status_csv(records: List[Dict[str, Any]], status_csv: Optional[str]) -> List[Dict[str, Any]]:
    if not status_csv:
        return records
    requested = {s.strip().lower() for s in status_csv.split(",") if s.strip()}
    return [r for r in records if str(r.get("status") or "").lower() in requested]


def _is_approval_forbidden_error(exc: BaseException) -> bool:
    for attr in ("code", "status_code", "status", "downstream_status"):
        val = getattr(exc, attr, None)
        if isinstance(val, int) and not isinstance(val, bool) and val == 403:
            return True
    return False


EVOLUTION_JOURNAL_MAX_WORKERS = 8


def _parallel_map(executor: ThreadPoolExecutor, fn: Callable[[Any], Any], items: List[Any]) -> List[Any]:
    """Run ``fn`` over ``items`` on the per-request executor, preserving order.

    Every task gets its own copy of the request context (owner authorization,
    tenant, deadlines, request-scoped once reader); the first error re-raises.
    """
    futures = [executor.submit(copy_context().run, fn, item) for item in items]
    return [future.result() for future in futures]


class _JournalPhases:
    """Per-request phase timer rendered as a W3C ``Server-Timing`` header."""

    ORDER = ("owner_lists", "incident_classes", "pool_versions", "surfaces", "page_projection", "compose")

    def __init__(self) -> None:
        self._started = time.perf_counter()
        self._durations: Dict[str, float] = {}

    @contextmanager
    def phase(self, name: str):
        begin = time.perf_counter()
        try:
            yield
        finally:
            self._durations[name] = self._durations.get(name, 0.0) + (time.perf_counter() - begin) * 1000.0

    def header(self) -> str:
        # compose = remaining request time not attributed to an owner-read phase.
        total = (time.perf_counter() - self._started) * 1000.0
        spent = sum(v for k, v in self._durations.items() if k != "compose")
        durations = {**self._durations, "compose": max(0.0, total - spent)}
        return ", ".join(f"{name};dur={durations.get(name, 0.0):.1f}" for name in self.ORDER)


class _JournalApprovalIsolatedReadStore:
    """Journal-scoped read_surface proxy that isolates optional Governance approval owner 403s."""

    def __init__(self, read_store: Any) -> None:
        self._read_store = read_store
        self.approval_forbidden = False
        self._records: Dict[Tuple[str, str], Future] = {}
        self._records_lock = Lock()

    def _once(self, method_name: str, record_id: str) -> Any:
        # Approval aliases address the same owner record. Memoize misses and
        # exceptions too, so failed classification cannot cause a second GET.
        method_key = "get_approval_decision" if method_name == "get_approval_decision_by_id" else method_name
        key = (method_key, record_id)
        with self._records_lock:
            existing = self._records.get(key)
            if existing is None:
                self._records[key] = future = Future()
        if existing is not None:
            return existing.result()
        try:
            getter = getattr(self._read_store, method_name, None)
            result = getter(record_id) if callable(getter) else None
        except Exception as exc:
            future.set_exception(exc)
            raise
        future.set_result(result)
        return result

    def get_incident(self, incident_id: str) -> Any:
        return self._once("get_incident", incident_id)

    def get_persona(self, persona_id: str) -> Any:
        return self._once("get_persona", persona_id)

    def get_postmortem(self, postmortem_id: str) -> Any:
        return self._once("get_postmortem", postmortem_id)

    def get_rollbacks_by_incident(self, incident_id: str) -> Any:
        return self._once("get_rollbacks_by_incident", incident_id)

    def _read_approval(self, method_name: str, decision_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not decision_id or not str(decision_id).strip() or self.approval_forbidden:
            return None
        getter = getattr(self._read_store, method_name, None)
        if not callable(getter):
            return None
        try:
            return self._once(method_name, decision_id)
        except Exception as exc:
            if _is_approval_forbidden_error(exc):
                self.approval_forbidden = True
                return None
            raise

    def get_approval_decision(self, decision_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self._read_approval("get_approval_decision", decision_id)

    def get_approval_decision_by_id(self, decision_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self._read_approval("get_approval_decision_by_id", decision_id)

    def dataset_source(self, dataset: str) -> str:
        if (
            dataset in {"approval_decisions", "approval_queue_items", "governance_review_queue_items"}
            and self.approval_forbidden
        ):
            return "missing"
        ds_fn = getattr(self._read_store, "dataset_source", None)
        if not callable(ds_fn):
            return "missing"
        try:
            return ds_fn(dataset)
        except Exception as exc:
            if (
                dataset in {"approval_decisions", "approval_queue_items", "governance_review_queue_items"}
                and _is_approval_forbidden_error(exc)
            ):
                self.approval_forbidden = True
                return "missing"
            raise

    def __getattr__(self, name: str) -> Any:
        return getattr(self._read_store, name)


def _register_evolution_programs_routes(
    router: APIRouter,
    *,
    read_surface: Optional[Any] = None,
    get_read_store: Optional[Callable[[], Any]] = None,
    extract_identity: Callable[[Optional[str]], Any],
    require_read_role: Callable[[Any], None],
    require_operator_role: Callable[[Any], None],
    bff_error: Callable[..., Exception],
    utc_now: Callable[[], str],
    page_slice: PageSlice,
    snapshot_meta: SnapshotMeta,
    dataset_surface_status: SurfaceStatus,
    submit_program_action: Optional[SubmitAction] = None,
    program_commands: Optional[EvolutionProgramCommandPort] = None,
) -> None:
    def _resolve_read_store() -> Any:
        if read_surface is not None:
            return read_surface() if callable(read_surface) else read_surface
        if get_read_store is not None:
            return get_read_store()
        return None

    def _resolve_program_commands() -> Optional[EvolutionProgramCommandPort]:
        # Accept either a direct port instance or a zero-arg callable
        # resolving it lazily (mirrors ``_resolve_read_store`` above), so a
        # caller (e.g. main.py, or a test swapping a module-level variable)
        # can rebind the live port without rebuilding the router.
        return program_commands() if callable(program_commands) else program_commands

    def _require_program(read_store: Any, program_id: str) -> Dict[str, Any]:
        program = getattr(read_store, "get_evolution_program", lambda pid: None)(program_id)
        if not program:
            raise bff_error(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                "Evolution program not found",
                f"Evolution program {program_id} does not exist",
            )
        return program

    @router.get("/bff/evolution-programs")
    def list_evolution_programs(
        status: Optional[str] = None,
        page_token: Optional[str] = None,
        page_size: int = Query(default=20, ge=1, le=200),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """List evolution programs. Filter: comma-separated ``status`` (case-insensitive)."""
        identity = extract_identity(authorization)
        require_read_role(identity)
        read_store = _resolve_read_store()
        snapshot_at = utc_now()
        raw_programs = getattr(read_store, "list_evolution_programs", lambda: [])() or []
        programs = _filter_by_status_csv(raw_programs, status)
        programs = sorted(programs, key=lambda p: str(p.get("created_at") or ""), reverse=True)
        surface = dataset_surface_status(
            "evolution_programs", snapshot_at=snapshot_at, has_data=bool(programs) or None,
        )
        if surface.get("status") == "unavailable" and not programs:
            page_items, next_page_token = [], None
        else:
            page_items, next_page_token = page_slice(programs, page_token, page_size)
            page_items = [
                _attach_program_allowed_actions(item, identity)
                if isinstance(item, dict)
                else item
                for item in page_items
            ]
        meta = snapshot_meta(snapshot_at)
        meta["surfaces"] = {"evolution_programs": surface}
        return {"items": page_items, "page_info": {"next_page_token": next_page_token}, "meta": meta}

    @router.post("/bff/evolution-programs", status_code=201)
    async def create_evolution_program(
        payload: Dict[str, Any] = Body(...),
        authorization: Optional[str] = Header(default=None),
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    ) -> Dict[str, Any]:
        """Create an evolution program. ``name`` is required (422 otherwise).

        Per the U8A owner contract, create always starts a program at
        ``draft`` with a server-generated identity; a client-supplied
        ``status``, ``program_id``/``id``, ``actor_id`` or ``tenant_id`` is
        an override attempt and is rejected with 422, never silently
        honored. Writes go through the typed ``program_commands`` port to
        the Evolution service's owner API — never the read surface.
        """
        identity = extract_identity(authorization)
        require_operator_role(identity)
        name = str(payload.get("name") or "").strip()
        if not name:
            raise bff_error(
                422, ErrorCode.VALIDATION_FAILED, "name is required",
                "Evolution program name must be a non-empty string",
                precondition_failed="name",
            )
        rejected = sorted(
            k for k in payload
            if k not in ("name",) and payload.get(k) not in (None, "")
        )
        if rejected:
            raise bff_error(
                422, ErrorCode.VALIDATION_FAILED,
                "Evolution program create does not accept these fields",
                f"Unsupported create fields: {', '.join(rejected)}",
                precondition_failed="unsupported_fields",
                details_extra={"fields": rejected},
            )
        resolved_commands = _resolve_program_commands()
        if resolved_commands is None:
            raise bff_error(
                501,
                ErrorCode.NOT_IMPLEMENTED,
                "Evolution program commands are not wired",
                "program_commands was not injected into create_evolution_programs_router",
            )
        actor_id = getattr(identity, "operator_id", "operator-1")
        tenant_id = _identity_tenant(identity)
        key = (idempotency_key or "").strip() or None
        try:
            return await resolved_commands.create_program(
                caller_token=authorization,
                tenant_id=tenant_id,
                actor_id=actor_id,
                name=name,
                idempotency_key=key,
            )
        except EvolutionProgramCommandError as exc:
            _raise_program_command_error(bff_error, exc)

    @router.get("/bff/evolution-programs/{program_id}")
    def get_evolution_program(
        program_id: str,
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        identity = extract_identity(authorization)
        require_read_role(identity)
        read_store = _resolve_read_store()
        program = _require_program(read_store, program_id.strip())
        program = _attach_program_allowed_actions(program, identity)
        snapshot_at = utc_now()
        return {"data": program, "meta": snapshot_meta(snapshot_at)}

    @router.patch("/bff/evolution-programs/{program_id}")
    async def patch_evolution_program(
        program_id: str,
        payload: Dict[str, Any] = Body(...),
        authorization: Optional[str] = Header(default=None),
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    ) -> Dict[str, Any]:
        """Patch ``name`` only (U8A metadata allowlist).

        Per docs/operations/bff-upstream-v2-20260911/decisions/evolution-lifecycle.md
        §3, ``status``/``state``/``params`` and every other field is rejected
        with 422 rather than silently dropped — this previously accepted
        ``status``/``params`` here and wrote them straight onto the read
        surface. ``revision`` is the required CAS precondition (the current
        revision the caller read), not a patchable metadata field. Writes go
        through the typed ``program_commands`` port to the Evolution
        service's owner API.

        Direct-PATCH ``status=paused`` is intentionally no longer a way to
        pause a program (see the U8A/U8B test-migration note in
        ``test_evolution_program_owner_contract.py``): pausing is a program
        lifecycle *action*, submitted via
        ``POST /bff/evolution-programs/{id}/actions/pause_program``, which is
        honestly reported unavailable until U8B implements real effects.
        """
        identity = extract_identity(authorization)
        require_operator_role(identity)
        clean_id = program_id.strip()
        rejected = sorted(k for k in payload if k not in _PROGRAM_PATCH_ALLOWED_FIELDS and k != "revision")
        if rejected:
            raise bff_error(
                422, ErrorCode.VALIDATION_FAILED,
                "Evolution program PATCH only accepts name",
                f"Unsupported PATCH fields: {', '.join(rejected)}",
                precondition_failed="unsupported_fields",
                details_extra={"fields": rejected},
            )
        name = str(payload.get("name") or "").strip()
        if not name:
            raise bff_error(
                422, ErrorCode.VALIDATION_FAILED, "name is required",
                "Evolution program name must be a non-empty string",
                precondition_failed="name",
            )
        if "revision" not in payload or not isinstance(payload.get("revision"), int) or isinstance(payload.get("revision"), bool):
            raise bff_error(
                422, ErrorCode.VALIDATION_FAILED, "revision is required",
                "PATCH requires the expected current revision as a precondition",
                precondition_failed="revision",
            )
        resolved_commands = _resolve_program_commands()
        if resolved_commands is None:
            raise bff_error(
                501,
                ErrorCode.NOT_IMPLEMENTED,
                "Evolution program commands are not wired",
                "program_commands was not injected into create_evolution_programs_router",
            )
        actor_id = getattr(identity, "operator_id", "operator-1")
        tenant_id = _identity_tenant(identity)
        key = (idempotency_key or "").strip() or None
        snapshot_at = utc_now()
        try:
            updated = await resolved_commands.patch_program_name(
                caller_token=authorization,
                tenant_id=tenant_id,
                actor_id=actor_id,
                program_id=clean_id,
                name=name,
                expected_revision=payload["revision"],
                idempotency_key=key,
            )
        except EvolutionProgramCommandError as exc:
            _raise_program_command_error(bff_error, exc)
        return {"data": updated, "meta": snapshot_meta(snapshot_at)}

    @router.get("/bff/evolution-programs/{program_id}/runs")
    async def list_evolution_program_runs(
        program_id: str,
        page_token: Optional[str] = None,
        page_size: int = Query(default=20, ge=1, le=200),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        identity = extract_identity(authorization)
        require_read_role(identity)
        read_store = _resolve_read_store()
        clean_id = program_id.strip()
        _require_program(read_store, clean_id)
        snapshot_at = utc_now()
        resolved_commands = _resolve_program_commands()
        lister = getattr(resolved_commands, "list_program_runs", None)
        if lister is not None:
            # Real runs, read back from the owning plane by the Evolution owner.
            try:
                owner_runs = await lister(
                    caller_token=authorization,
                    tenant_id=_identity_tenant(identity),
                    program_id=clean_id,
                )
            except EvolutionProgramCommandError as exc:
                _raise_program_command_error(bff_error, exc)
            runs = list(owner_runs.get("items") or [])
        else:
            runs = getattr(read_store, "list_evolution_program_runs", lambda pid: [])(clean_id) or []
        page_items, next_page_token = page_slice(runs, page_token, page_size)
        meta = snapshot_meta(snapshot_at)
        return {"items": page_items, "page_info": {"next_page_token": next_page_token}, "meta": meta}

    @router.get("/bff/evolution-programs/{program_id}/candidates")
    def list_evolution_program_candidates(
        program_id: str,
        page_token: Optional[str] = None,
        page_size: int = Query(default=20, ge=1, le=200),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        identity = extract_identity(authorization)
        require_read_role(identity)
        read_store = _resolve_read_store()
        clean_id = program_id.strip()
        _require_program(read_store, clean_id)
        snapshot_at = utc_now()
        candidates = getattr(read_store, "list_evolution_program_candidates", lambda pid: [])(clean_id) or []
        page_items, next_page_token = page_slice(candidates, page_token, page_size)
        decisions_by_id = {
            str(d.get("decision_id") or d.get("id") or ""): d
            for d in (getattr(read_store, "list_evolution_decisions", lambda: [])() or [])
            if isinstance(d, dict)
        }
        page_items = [
            {
                **c,
                "discovery": discovery_projection.project_discovery_block(
                    decisions_by_id.get(str(c.get("candidate_id") or ""), c)
                ),
            }
            if isinstance(c, dict)
            else c
            for c in page_items
        ]
        meta = snapshot_meta(snapshot_at)
        return {"items": page_items, "page_info": {"next_page_token": next_page_token}, "meta": meta}

    @router.post("/bff/evolution-programs/{program_id}/actions/{action_id}", status_code=202)
    def evolution_program_action(
        program_id: str,
        action_id: str,
        payload: Dict[str, Any] = Body(default_factory=dict),
        authorization: Optional[str] = Header(default=None),
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    ) -> Dict[str, Any]:
        identity = extract_identity(authorization)
        require_operator_role(identity)
        roles = {str(r).strip().lower() for r in getattr(identity, "roles", [])}
        if action_id in _APPROVER_PROGRAM_ACTIONS and not ({"approver", "admin"}.intersection(roles)):
            raise bff_error(
                403,
                ErrorCode.FORBIDDEN,
                f"Action {action_id} requires approver role",
                f"Operator role(s) {sorted(roles)} not authorized for {action_id}; approver or admin required",
                precondition_failed="role_check",
            )
        resolved_key = (idempotency_key or "").strip()
        read_store = _resolve_read_store()
        clean_id = program_id.strip()
        _require_program(read_store, clean_id)
        if submit_program_action is None:
            raise bff_error(
                501,
                ErrorCode.NOT_IMPLEMENTED,
                "Evolution program actions are not wired",
                "submit_program_action was not injected into create_evolution_programs_router",
            )
        # One canonical signature — no TypeError-guessing retry with a
        # shorter argument list, which risked a double submission if the
        # first (failed) call had already had a side effect.
        res = submit_program_action(ObjectType.EVOLUTION_PROGRAM.value, clean_id, action_id, resolved_key, identity, payload, authorization=authorization)
        return res.model_dump(mode="json") if hasattr(res, "model_dump") else res


def create_evolution_programs_router(
    *,
    read_surface: Optional[Any] = None,
    get_read_store: Optional[Callable[[], Any]] = None,
    extract_identity: Optional[Callable[[Optional[str]], Any]] = None,
    require_read_role: Optional[Callable[[Any], None]] = None,
    require_operator_role: Optional[Callable[[Any], None]] = None,
    bff_error: Optional[Callable[..., Exception]] = None,
    utc_now: Optional[Callable[[], str]] = None,
    page_slice: Optional[PageSlice] = None,
    snapshot_meta: Optional[SnapshotMeta] = None,
    dataset_surface_status: Optional[SurfaceStatus] = None,
    submit_program_action: Optional[SubmitAction] = None,
    program_commands: Optional[EvolutionProgramCommandPort] = None,
    **kwargs: Any,
) -> APIRouter:
    """Build the Evolution Programs router (ACG-01-006 / ACG-01-007).

    Registers 7 evolution program endpoints. Preserved for backward compatibility and
    used by main.py assembly until cutover.
    """
    router = APIRouter()
    _register_evolution_programs_routes(
        router,
        read_surface=read_surface,
        get_read_store=get_read_store or (lambda: None),
        extract_identity=extract_identity or _default_extract_identity,
        require_read_role=require_read_role or _default_require_read_role,
        require_operator_role=require_operator_role or _default_require_operator_role,
        bff_error=bff_error or _default_bff_error,
        utc_now=utc_now or _default_utc_now,
        page_slice=page_slice or _default_page_slice,
        snapshot_meta=snapshot_meta or _default_snapshot_meta,
        dataset_surface_status=dataset_surface_status or _default_dataset_surface_status,
        submit_program_action=submit_program_action,
        program_commands=program_commands,
    )
    return router


def _caller_tenant(identity: Any) -> Optional[str]:
    tenant = _identity_tenant(identity)
    if tenant:
        return tenant
    from services.control_plane.bff.core.owner_reads import selected_tenant

    return selected_tenant.get() or None


def _read_paper_owner_pools(
    store: Any,
    tenant_id: Optional[str],
    snapshot_at: str,
    *,
    personas: Optional[List[Dict[str, Any]]] = None,
    parallel_map: Optional[Callable[[Callable[[Any], Any], List[Any]], List[Any]]] = None,
) -> Dict[str, Any]:
    """Bounded owner reads of the strategy pool versions of paper_owner personas in one tenant.

    Reads: at most one persona list plus ``EVOLUTION_JOURNAL_MAX_POOL_PERSONAS``
    pool-version reads.  Every failure is reported in ``surface``; nothing is
    defaulted and the other sources still render.
    """
    surface: Dict[str, Any] = {
        "status": "ok", "source": "persona_owner", "reason": None, "snapshot_at": snapshot_at,
    }
    result: Dict[str, Any] = {
        "personas": [], "versions": {}, "surface": surface,
        "reads": {"persona_list": 0, "pool_version_reads": 0, "max_pool_version_reads": EVOLUTION_JOURNAL_MAX_POOL_PERSONAS},
    }

    def _fail(reason: str) -> Dict[str, Any]:
        surface.update({"status": "unavailable", "reason": reason})
        return result

    if not tenant_id:
        return _fail("tenant_unresolved")
    reader = getattr(store, "read_persona_pool_versions", None)
    if not callable(reader):
        return _fail("pool_versions_reader_unconfigured")
    if personas is None:
        lister = getattr(store, "list_personas", None)
        if not callable(lister):
            return _fail("persona_list_unconfigured")
        try:
            result["reads"]["persona_list"] = 1
            personas = list(lister(lifecycle_state="paper_owner") or [])
        except Exception as exc:  # noqa: BLE001
            return _fail(f"persona_list_failed:{type(exc).__name__}")
    owners = [
        p for p in personas
        if isinstance(p, dict)
        and str(p.get("lifecycle_state") or "").strip().lower() == "paper_owner"
        and persona_record_tenant_id(p) == tenant_id
        and str(p.get("persona_id") or p.get("id") or "").strip()
    ]
    capped = owners[:EVOLUTION_JOURNAL_MAX_POOL_PERSONAS]
    result["personas"] = capped
    failures: List[str] = []
    def _read_version(persona: Dict[str, Any]) -> Tuple[str, Any, Optional[str]]:
        persona_id = str(persona.get("persona_id") or persona.get("id")).strip()
        try:
            return persona_id, reader(persona_id, tenant_id), None
        except Exception as exc:  # noqa: BLE001
            return persona_id, None, f"{persona_id}:{type(exc).__name__}"

    mapper = parallel_map or (lambda fn, items: [fn(i) for i in items])
    for persona_id, version, failure in mapper(_read_version, list(capped)):
        result["reads"]["pool_version_reads"] += 1
        result["versions"][persona_id] = version
        if failure:
            failures.append(failure)
    notes: List[str] = []
    if failures:
        notes.append("owner_read_failed:" + ",".join(failures))
    if len(owners) > len(capped):
        notes.append(f"persona_limit_exceeded:{len(owners) - len(capped)}_not_read")
    if notes:
        all_failed = bool(capped) and len(failures) == len(capped)
        surface.update({"status": "unavailable" if all_failed else "degraded", "reason": "; ".join(notes)})
    return result


def create_evolution_router(
    *,
    read_surface: Optional[Any] = None,
    get_read_store: Optional[Callable[[], Any]] = None,
    extract_identity: Optional[Callable[[Optional[str]], Any]] = None,
    require_read_role: Optional[Callable[[Any], None]] = None,
    require_operator_role: Optional[Callable[[Any], None]] = None,
    bff_error: Optional[Callable[..., Exception]] = None,
    utc_now: Optional[Callable[[], str]] = None,
    page_slice: Optional[PageSlice] = None,
    snapshot_meta: Optional[SnapshotMeta] = None,
    dataset_surface_status: Optional[SurfaceStatus] = None,
    read_surface_meta: Optional[Callable[..., Dict[str, Any]]] = None,
    raise_if_read_surface_unavailable: Optional[Callable[..., None]] = None,
    meta_staleness: Optional[Callable[[], Any]] = None,
    submit_program_action: Optional[SubmitAction] = None,
    program_commands: Optional[EvolutionProgramCommandPort] = None,
    mutation_review_projection: Optional[Callable[..., Optional[Dict[str, Any]]]] = None,
    evolution_service: Optional[EvolutionService] = None,
) -> APIRouter:
    """Build the canonical Evolution domain router (OPGAP-BE-EVOLUTION-ROUTER-20260830).

    Registers all 13 evolution domain routes and the 7 evolution programs routes.
    """
    router = APIRouter()

    _get_store = (
        (lambda: (read_surface() if callable(read_surface) else read_surface))
        if read_surface is not None
        else (get_read_store or (lambda: getattr(evolution_service, "read_store", None)))
    )
    _extract_ident = extract_identity or _default_extract_identity
    _require_read = require_read_role or _default_require_read_role
    _require_op = require_operator_role or _default_require_operator_role
    _err = bff_error or _default_bff_error
    _utc_now = utc_now or _default_utc_now
    _page_slice_fn = page_slice or _default_page_slice
    _snap_meta = snapshot_meta or _default_snapshot_meta
    _surface_status_fn = dataset_surface_status or _default_dataset_surface_status
    _read_surface_meta_fn = read_surface_meta or _default_read_surface_meta
    _raise_unavailable = raise_if_read_surface_unavailable or _default_raise_if_read_surface_unavailable
    _meta_staleness_fn = meta_staleness or (lambda: None)
    incident_class_cache = JournalIncidentClassCache()

    def _get_service() -> EvolutionService:
        if evolution_service is not None:
            return evolution_service
        store = _get_store()
        return EvolutionService(store)

    # Register evolution programs routes
    _register_evolution_programs_routes(
        router,
        read_surface=read_surface,
        get_read_store=_get_store,
        extract_identity=_extract_ident,
        require_read_role=_require_read,
        require_operator_role=_require_op,
        bff_error=_err,
        utc_now=_utc_now,
        page_slice=_page_slice_fn,
        snapshot_meta=_snap_meta,
        dataset_surface_status=_surface_status_fn,
        submit_program_action=submit_program_action,
        program_commands=program_commands,
    )

    # --------------------------------------------------------------------------- #
    # 13 Evolution Domain Routes
    # --------------------------------------------------------------------------- #

    # 1. OODA Packets
    @router.get("/bff/evolution-programs/{program_id}/ooda")
    def bff_list_evolution_program_ooda_packets(
        program_id: str,
        page_token: Optional[str] = None,
        page_size: int = Query(default=20, ge=1, le=200),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """BFF: list OODA packets linked to an evolution program."""
        identity = _extract_ident(authorization)
        _require_read(identity)
        if not ooda_packet_routes_enabled():
            raise _err(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "OODA packet read routes disabled",
                "PANTHEON_OODA_PACKET_ENABLED is disabled for this BFF instance.",
                precondition_failed="ooda_packet_feature_flag",
                suggestion="Re-enable the OODA packet read surface before retrying this route.",
            )
        clean_id = program_id.strip()
        service = _get_service()
        packets = service.list_ooda_packets_for_evolution_program(clean_id)
        snapshot_at = _utc_now()
        return ooda_packet_list_payload(
            packets,
            surface_key="evolution_program_ooda_packets",
            page_token=page_token,
            page_size=page_size,
            related={"type": "EvolutionProgram", "id": clean_id},
            snapshot_at=snapshot_at,
            page_slice_fn=_page_slice_fn,
            read_surface_meta_fn=_read_surface_meta_fn,
        )

    # 2. Evolution Decisions List
    @router.get("/api/v1/evolution-decisions")
    def list_evolution_decisions(
        action_type: Optional[str] = None,
        risk_level: Optional[str] = None,
        status: Optional[str] = None,
        page_token: Optional[str] = None,
        page_size: int = Query(default=20, ge=1, le=200),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """EV-01: Evolution Decision List with optional filters."""
        identity = _extract_ident(authorization)
        _require_read(identity)
        snapshot_at = _utc_now()
        service = _get_service()
        decisions = service.list_evolution_decisions(
            action_type=action_type,
            risk_level=risk_level,
            status=status,
        )
        items, next_page_token = _page_slice_fn(decisions, page_token, page_size)
        return {
            "items": items,
            "page_info": {
                "next_page_token": next_page_token,
            },
            "meta": _snap_meta(snapshot_at),
        }

    # 3. Evolution Decision Detail
    @router.get("/api/v1/evolution-decisions/{decision_id}")
    def get_evolution_decision(
        decision_id: str,
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """EV-02: Evolution Decision Detail."""
        identity = _extract_ident(authorization)
        _require_read(identity)
        service = _get_service()
        payload = service.get_evolution_decision(decision_id.strip())
        if not payload:
            raise _err(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                "Evolution decision not found",
                f"Evolution decision {decision_id} does not exist",
            )
        payload["meta"] = _snap_meta(_utc_now())
        return payload

    # 4. Freeze Orders
    @router.get("/api/v1/freeze-orders")
    def list_freeze_orders(
        status: Optional[str] = None,
        scope: Optional[str] = None,
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """EV-03: Freeze Order List with optional filters."""
        identity = _extract_ident(authorization)
        _require_read(identity)
        snapshot_at = _utc_now()
        service = _get_service()
        orders = service.list_freeze_orders(status=status, scope=scope)
        return {
            "items": orders,
            "meta": _snap_meta(snapshot_at),
        }

    # 5. Rollbacks
    @router.get("/api/v1/rollbacks")
    def list_rollbacks(
        runtime_id: Optional[str] = None,
        action_type: Optional[str] = None,
        time_range: Optional[str] = None,
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """EV-04: Global Rollback List with optional filters."""
        identity = _extract_ident(authorization)
        _require_read(identity)
        snapshot_at = _utc_now()
        service = _get_service()
        rollbacks = service.list_rollbacks(
            runtime_id=runtime_id,
            action_type=action_type,
            time_range=time_range,
        )
        return {
            "items": rollbacks,
            "meta": _snap_meta(snapshot_at),
        }

    # 6. Lineage List
    @router.get("/api/v1/lineage")
    def list_lineage(
        artifact_id: Optional[str] = None,
        page_token: Optional[str] = None,
        page_size: int = Query(default=20, ge=1, le=200),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """LN-01: Aggregated lineage list with optional artifact filter."""
        identity = _extract_ident(authorization)
        _require_read(identity)
        snapshot_at = _utc_now()
        surface = _surface_status_fn("lineage_edges", snapshot_at=snapshot_at)
        service = _get_service()
        items = service.list_lineage(artifact_id=artifact_id)
        if surface.get("status") == "unavailable":
            items = []
            next_page_token = None
        else:
            items, next_page_token = _page_slice_fn(items, page_token, page_size)
        return {
            "items": items,
            "page_info": {
                "next_page_token": next_page_token,
            },
            "meta": _snap_meta(snapshot_at),
        }

    # 7. Lineage Edge Detail
    @router.get("/api/v1/lineage/edges/{edge_id}")
    def get_lineage_edge(
        edge_id: str,
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """LN-02: Lineage Edge Detail."""
        identity = _extract_ident(authorization)
        _require_read(identity)
        service = _get_service()
        edge = service.get_lineage_edge(edge_id.strip())
        if not edge:
            raise _err(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                "Lineage edge not found",
                f"Lineage edge {edge_id} does not exist",
            )
        payload = dict(edge)
        payload["meta"] = _snap_meta(_utc_now())
        return payload

    # 8. Lineage Graph
    @router.get("/api/v1/lineage/graph")
    def get_lineage_graph(
        root_type: Optional[str] = None,
        root_id: str = Query(...),
        depth: int = 3,
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """LN-03: Lineage Graph from a root artifact with configurable depth."""
        identity = _extract_ident(authorization)
        _require_read(identity)
        clamped_depth = max(1, min(depth, 10))
        snapshot_at = _utc_now()
        service = _get_service()
        nodes, edges = service.get_lineage_graph(
            root_type=root_type,
            root_id=root_id,
            depth=clamped_depth,
        )
        return {
            "nodes": nodes,
            "edges": [
                {
                    "id": edge.get("id"),
                    "from_artifact_id": edge.get("from_artifact_id"),
                    "to_artifact_id": edge.get("to_artifact_id"),
                    "relationship": edge.get("relationship"),
                }
                for edge in edges
            ],
            "meta": _snap_meta(snapshot_at),
        }

    # 9. Inspiration Graph
    @router.get("/api/v1/lineage/inspiration/{artifact_id}")
    def get_inspiration_graph(
        artifact_id: str,
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """EW-04: BFF-composed inspiration graph for a target artifact."""
        identity = _extract_ident(authorization)
        _require_read(identity)
        snapshot_at = _utc_now()
        service = _get_service()
        clean_id = artifact_id.strip()
        projection, artifact_exists = service.get_inspiration_graph(
            clean_id,
            snapshot_at=snapshot_at,
            utc_now=_utc_now,
        )
        if projection is None and not artifact_exists:
            raise _err(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                "Artifact not found",
                f"Artifact {clean_id} does not exist",
            )
        store = _get_store()
        source = getattr(store, "dataset_source", lambda ds: "ok")("inspiration_graphs")
        return ew04_inspiration_payload(
            clean_id,
            projection,
            snapshot_at=snapshot_at,
            artifact_exists=artifact_exists or projection is not None,
            source=source,
        )

    # 10. Telemetry Events List
    @router.get("/api/v1/telemetry")
    def list_telemetry(
        pool_id: Optional[str] = None,
        artifact_id: Optional[str] = None,
        time_range: Optional[str] = None,
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """TL-01: Telemetry Event List with optional filters."""
        identity = _extract_ident(authorization)
        _require_read(identity)
        snapshot_at = _utc_now()
        service = _get_service()
        source, events = service.list_telemetry_events(
            pool_id=pool_id,
            artifact_id=artifact_id,
            time_range=time_range,
        )
        has_surface_data = source != "missing"
        surface = _surface_status_fn(
            "telemetry_events",
            snapshot_at=snapshot_at,
            source=source,
            has_data=has_surface_data,
            missing_message="Telemetry events are unavailable.",
        )
        if source == "telemetry_summary_fallback":
            surface["status"] = "degraded"
            surface["note"] = "Telemetry event store is empty; served synthesized telemetry summary fallback."
            surface["staleness"] = {
                "served_from": "telemetry_summary_fallback",
                "last_known_at": snapshot_at,
            }
        return {
            "data": events,
            "meta": _read_surface_meta_fn(
                "telemetry_events",
                "telemetry",
                snapshot_at=snapshot_at,
                total=len(events),
                surface=surface,
            ),
        }

    # 11. Telemetry Summary
    @router.get("/api/v1/telemetry/{runtime_id}/summary")
    def get_telemetry_summary(
        runtime_id: str,
        time_range: Optional[str] = None,
        aggregate_by: Optional[str] = None,
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """TL-02: Telemetry Summary for a runtime."""
        identity = _extract_ident(authorization)
        _require_read(identity)
        service = _get_service()
        clean_id = runtime_id.strip()
        summary = service.get_telemetry_summary(clean_id)
        if not summary:
            raise _err(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                "Telemetry summary not found",
                f"No telemetry summary for runtime {clean_id}",
            )
        staleness = _meta_staleness_fn()
        meta = {"staleness": staleness} if staleness is not None else _snap_meta(_utc_now())
        return {
            "data": summary,
            "meta": meta,
        }

    # 12. Telemetry Performance
    @router.get("/api/v1/telemetry/{artifact_id}/performance")
    def get_telemetry_performance(
        artifact_id: str,
        time_range: Optional[str] = None,
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """TL-03: Telemetry Performance Chart for an artifact."""
        identity = _extract_ident(authorization)
        _require_read(identity)
        service = _get_service()
        clean_id = artifact_id.strip()
        performance = service.get_telemetry_performance(clean_id)
        if not performance:
            raise _err(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                "Telemetry performance data not found",
                f"No performance data for artifact {clean_id}",
            )
        staleness = _meta_staleness_fn()
        meta = {"staleness": staleness} if staleness is not None else _snap_meta(_utc_now())
        return {
            "data": performance,
            "meta": meta,
        }

    # 14. Management Evolution Qualification (read-only view of the Evolution owner report)
    @router.get("/bff/management/evolution-qualification")
    def bff_management_evolution_qualification(
        qualified: Optional[bool] = None,
        offset: int = Query(default=0, ge=0),
        page_size: int = Query(default=50, ge=1, le=200),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """BFF: why each proposed decision did or did not qualify for an automatic program."""
        identity = _extract_ident(authorization)
        _require_read(identity)
        store = _get_store()
        reader = getattr(store, "get_evolution_qualification", None)
        if reader is None:
            raise _err(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Evolution qualification unavailable",
                "The read surface has no evolution qualification reader",
            )
        try:
            report = reader(limit=page_size, offset=offset, qualified=qualified)
        except ActionUnavailableError as exc:
            raise _err(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Evolution qualification unavailable",
                str(exc),
            ) from exc
        snapshot_at = _utc_now()
        tenant_id = _caller_tenant(identity)
        pools = _read_paper_owner_pools(store, tenant_id, snapshot_at)
        baselines: List[Dict[str, Any]] = []
        read_info: Dict[str, Any] = {}
        entry_reader = getattr(store, "read_registry_entry", None)
        if pools["surface"]["status"] != "unavailable" and callable(entry_reader):
            baselines, read_info = evolution_journal_member_baselines(
                pools["personas"], pools["versions"], tenant_id=str(tenant_id), registry_entry_reader=entry_reader,
            )
        report = dict(report)
        report["member_baselines"] = baselines
        report["member_baselines_surface"] = {
            **pools["surface"],
            **({"status": "unavailable", "reason": "registry_entry_reader_unconfigured"}
               if pools["surface"]["status"] != "unavailable" and not callable(entry_reader) else {}),
            "reads": {**pools["reads"], **read_info},
            "approved": sum(1 for b in baselines if b.get("status") == "approved"),
            "not_approved": sum(1 for b in baselines if b.get("status") == "no_approved_baseline"),
            "unavailable": sum(1 for b in baselines if b.get("status") == "unavailable"),
        }
        return {"data": report, "meta": _snap_meta(snapshot_at)}

    # 13. Management Evolution Journal
    @router.get("/bff/management/evolution-journal")
    def bff_management_evolution_journal(
        view: Optional[str] = None,
        source_type: Optional[str] = None,
        status: Optional[str] = None,
        action_type: Optional[str] = None,
        risk_level: Optional[str] = None,
        persona: Optional[str] = None,
        mutation_review: Optional[str] = None,
        decision: Optional[str] = None,
        include_system: bool = False,
        page_token: Optional[str] = None,
        page_size: int = Query(default=20, ge=1, le=200),
        authorization: Optional[str] = Header(default=None),
        response: Response = None,  # type: ignore[assignment]
    ) -> Dict[str, Any]:
        """BFF: compose Management Evolution Journal aggregate rows.

        Independent owner reads overlap on one per-request executor (at most
        ``EVOLUTION_JOURNAL_MAX_WORKERS`` threads, ended with the request); each
        phase's duration is reported in the ``Server-Timing`` response header.
        """
        phases = _JournalPhases()
        executor = ThreadPoolExecutor(
            max_workers=EVOLUTION_JOURNAL_MAX_WORKERS, thread_name_prefix="journal"
        )
        try:
            payload = _compose_evolution_journal(
                executor, phases,
                view=view, source_type=source_type, status=status, action_type=action_type,
                risk_level=risk_level, persona=persona, mutation_review=mutation_review,
                decision=decision, include_system=include_system, page_token=page_token,
                page_size=page_size, authorization=authorization,
            )
        finally:
            executor.shutdown(wait=True)
        if response is not None:
            response.headers["Server-Timing"] = phases.header()
        return payload

    def _compose_evolution_journal(
        executor: ThreadPoolExecutor,
        phases: "_JournalPhases",
        *,
        view: Optional[str] = None,
        source_type: Optional[str] = None,
        status: Optional[str] = None,
        action_type: Optional[str] = None,
        risk_level: Optional[str] = None,
        persona: Optional[str] = None,
        mutation_review: Optional[str] = None,
        decision: Optional[str] = None,
        include_system: bool = False,
        page_token: Optional[str] = None,
        page_size: int = 20,
        authorization: Optional[str] = None,
    ) -> Dict[str, Any]:
        def _pmap(fn: Callable[[Any], Any], items: List[Any]) -> List[Any]:
            return _parallel_map(executor, fn, items)

        identity = _extract_ident(authorization)
        _require_read(identity)

        view_mode = str(view or "all").strip().lower() or "all"
        if view_mode not in _EVOLUTION_JOURNAL_ALLOWED_VIEWS:
            raise _err(
                400,
                ErrorCode.VALIDATION_FAILED,
                "Invalid view parameter",
                f"Unsupported view '{view}'. Allowed values: all, history, auto_proposals",
            )

        has_persona_filter = bool(persona and persona.strip())
        has_decision_or_mr_filter = bool(
            (decision and decision.strip()) or (mutation_review and mutation_review.strip())
        )
        has_explicit_target_filter = has_persona_filter or has_decision_or_mr_filter

        snapshot_at = _utc_now()
        read_store = _get_store()

        def _list_personas() -> List[Dict[str, Any]]:
            try:
                return list(getattr(read_store, "list_personas", lambda **kw: [])() or [])
            except Exception:  # noqa: BLE001
                return []

        postmortems_read_failed = False

        def _read_postmortems() -> Tuple[List[Dict[str, Any]], int, int]:
            nonlocal postmortems_read_failed
            try:
                return evolution_journal_read_postmortems(
                    read_store,
                    view=view_mode,
                    page_size=page_size,
                    page_token=page_token,
                    has_persona_filter=has_persona_filter,
                    has_decision_or_mr_filter=has_decision_or_mr_filter,
                )
            except PostmortemsUnavailableError:
                postmortems_read_failed = True
                return [], 0, 0

        with phases.phase("owner_lists"):
            list_tasks = [
                lambda: list(getattr(read_store, "list_evolution_decisions", lambda: [])() or []),
                _read_postmortems,
                lambda: list(getattr(read_store, "list_freeze_orders", lambda: [])() or []),
                lambda: list(getattr(read_store, "list_all_rollbacks", lambda: [])() or []),
                _list_personas,
            ]
            decisions, pm_read, freeze_orders, rollbacks, all_personas = _pmap(lambda t: t(), list_tasks)
        postmortems, postmortem_draft_total, unfetched_draft_count = pm_read
        journal_read_store = _JournalApprovalIsolatedReadStore(read_store)

        # One persona list serves subject classification
        # and the strategy pool reads (bounded; see _read_paper_owner_pools).
        personas_by_id = {
            str(p.get("persona_id") or p.get("id") or ""): p for p in all_personas if isinstance(p, dict)
        }
        # No full incident list: classify from the decision's own fields first, then
        # read only the linked incident by id, at most EVOLUTION_JOURNAL_MAX_INCIDENT_READS
        # per request.  Anything unread stays "unclassified" and is counted.
        refs_to_read, beyond_cap = evolution_journal_incident_refs_to_read(
            decisions, personas_by_id=personas_by_id
        )
        incidents_by_id: Dict[str, Dict[str, Any]] = {}
        incident_classes: Dict[str, str] = {}
        unreadable_incident_ids: set = set()
        from services.control_plane.bff.core.owner_reads import authorization as owner_authorization

        # No raw credentials are retained; distinct callers and tenants cannot
        # reuse a class learned through another caller's owner permissions.
        cache_scope = hashlib.sha256(json.dumps([
            _caller_tenant(identity), authorization, owner_authorization.get(),
            getattr(identity, "operator_id", None), sorted(getattr(identity, "roles", []) or []),
        ]).encode()).hexdigest()
        cold_refs = []
        for ref in refs_to_read:
            cached = incident_class_cache.get(cache_scope, ref)
            if cached is None:
                cold_refs.append(ref)
            else:
                incident_classes[ref] = cached

        def _read_incident_class(ref: str) -> Tuple[str, Any]:
            try:
                return ref, journal_read_store.get_incident(ref)
            except Exception:  # noqa: BLE001
                return ref, None

        # Copy each request context separately: owner authorization, tenant,
        # deadlines and request read caches must survive the thread boundary.
        with phases.phase("incident_classes"):
            incident_results = _pmap(_read_incident_class, list(cold_refs))
        for ref, rec in incident_results:
            if isinstance(rec, dict) and rec:
                incidents_by_id[ref] = rec
                subject_class = _incident_subject_class(rec) or "strategy"
                incident_classes[ref] = subject_class
                incident_class_cache.put(cache_scope, ref, subject_class)
            else:
                unreadable_incident_ids.add(ref)
        unresolved_incident_ids = {
            ref for ref in {evolution_journal_incident_ref(d) for d in decisions if isinstance(d, dict)}
            if ref and ref not in incident_classes
        }
        incident_class_reads = {
            "cap": EVOLUTION_JOURNAL_MAX_INCIDENT_READS,
            # Preserve this existing response counter (successfully resolved
            # incident classes); a cache hit substitutes the former owner read.
            "read": len(incident_classes),
            "unreadable": len(unreadable_incident_ids),
            "beyond_cap": beyond_cap,
        }

        def _subject_class(dec: Dict[str, Any]) -> str:
            return evolution_journal_subject_class(
                dec, incidents_by_id=incidents_by_id, personas_by_id=personas_by_id,
                unresolved_incident_ids=unresolved_incident_ids,
                incident_classes=incident_classes,
            )

        with phases.phase("pool_versions"):
            pools = _read_paper_owner_pools(
                read_store, _caller_tenant(identity), snapshot_at, personas=all_personas,
                parallel_map=_pmap,
            )

        def _journal_surface_status_fn(dataset: str, *, snapshot_at: str, **kwargs: Any) -> Dict[str, Any]:
            if dataset == "approval_decisions" and journal_read_store.approval_forbidden:
                return _surface_status_fn(dataset, snapshot_at=snapshot_at, source="missing", **kwargs)
            if dataset == "postmortems" and postmortems_read_failed:
                return _surface_status_fn(dataset, snapshot_at=snapshot_at, source="unavailable", **kwargs)
            try:
                return _surface_status_fn(dataset, snapshot_at=snapshot_at, **kwargs)
            except Exception as exc:
                if dataset == "approval_decisions" and _is_approval_forbidden_error(exc):
                    journal_read_store.approval_forbidden = True
                    return _surface_status_fn(dataset, snapshot_at=snapshot_at, source="missing", **kwargs)
                raise

        with phases.phase("surfaces"):
            surfaces = evolution_journal_surfaces(
                snapshot_at=snapshot_at,
                dataset_surface_status_fn=_journal_surface_status_fn,
                parallel_map=_pmap,
            )
        surfaces["strategy_pools"] = pools["surface"]

        items: List[Dict[str, Any]] = []
        dec_by_id: Dict[str, Dict[str, Any]] = {}
        for dec in decisions:
            dec_item = evolution_journal_decision_item(dec)
            ev_class = (
                dec_item.get("evidence_class")
                if dec_item is not None
                else evolution_journal_decision_evidence_class(dec)
            )
            if dec_item is not None:
                dec_item["subject_class"] = _subject_class(dec)
                items.append(dec_item)
            # Mutation review projection (nested into the decision row)
            dec_id = _management_record_id(dec, "decision_id", "id", "evolution_decision_id")
            if dec_id:
                dec_by_id[dec_id] = dec
            if dec_id and any(
                dec.get(field) is not None
                for field in (
                    "approval_decision_id",
                    "proposed_changes",
                    "risk_assessment",
                    "required_approvals",
                    "review_chain",
                    "threshold_snapshots",
                )
            ):
                if mutation_review_projection is not None:
                    proposed_changes = dict(dec.get("proposed_changes") or {})
                    if "summary" not in proposed_changes:
                        proposed_changes["summary"] = dec.get("rationale") or dec.get("notes") or ""
                    proj = {
                        "decision_id": dec_id,
                        "target_type": dec.get("target_type"),
                        "target_id": dec.get("target_id") or dec.get("artifact_id"),
                        "target_version": dec.get("target_version"),
                        "action_type": dec.get("action_type"),
                        "decision_state": dec.get("decision_state") or dec.get("status"),
                        "risk_level": dec.get("risk_level"),
                        "created_at": dec.get("created_at") or snapshot_at,
                        "proposed_changes": proposed_changes,
                        "approval_decision_id": dec.get("approval_decision_id"),
                        "linked_incident_id": dec.get("linked_incident_id"),
                        "linked_postmortem_id": dec.get("linked_postmortem_id"),
                        "evidence_class": ev_class,
                    }
                else:
                    proj = {
                        "decision_id": dec_id,
                        "target_type": dec.get("target_type") or "artifact",
                        "target_id": dec.get("target_id") or dec.get("artifact_id"),
                        "target_version": dec.get("target_version") or dec.get("artifact_version"),
                        "action_type": dec.get("action_type") or "mutation",
                        "decision_state": dec.get("status") or dec.get("decision_state") or "pending",
                        "risk_level": dec.get("risk_level") or "low",
                        "created_at": dec.get("created_at") or snapshot_at,
                        "proposed_changes": dec.get("proposed_changes") or {},
                        "evidence_class": ev_class,
                    }
                for field in ("metadata", "provenance", "origin"):
                    if field in dec:
                        proj[field] = dec[field]

                # One journal row per decision: the derived mutation review
                # projection rides inside the decision row, never as its own row.
                if dec_item is not None:
                    dec_item["mutation_review"] = proj

        for pool_persona in pools["personas"]:
            pool_persona_id = str(pool_persona.get("persona_id") or pool_persona.get("id")).strip()
            pool_versions = pools["versions"].get(pool_persona_id)
            if pool_versions:
                items.extend(evolution_journal_pool_version_items(pool_persona, pool_versions))

        for pm in postmortems:
            pm_item = evolution_journal_postmortem_item(pm)
            if pm_item is not None:
                items.append(pm_item)

        for fo in freeze_orders:
            fo_item = evolution_journal_freeze_order_item(fo)
            if fo_item is not None:
                items.append(fo_item)

        for rb in rollbacks:
            rb_item = evolution_journal_rollback_item(rb)
            if rb_item is not None:
                items.append(rb_item)

        for item in items:
            origin_val = None
            for d in (
                item,
                item.get("record"),
                (item.get("record") or {}).get("metadata"),
                (item.get("record") or {}).get("provenance"),
                item.get("decision"),
                (item.get("decision") or {}).get("metadata"),
                item.get("mutation_review"),
                (item.get("mutation_review") or {}).get("metadata"),
                item.get("postmortem"),
                (item.get("postmortem") or {}).get("metadata"),
                item.get("freeze_order"),
                (item.get("freeze_order") or {}).get("metadata"),
                item.get("rollback"),
                (item.get("rollback") or {}).get("metadata"),
            ):
                if isinstance(d, dict) and d.get("origin"):
                    origin_val = str(d.get("origin")).strip().lower()
                    break

            if origin_val in ("seed", "live", "unknown"):
                item["origin"] = origin_val
            else:
                is_seed = (
                    evolution_journal_is_registered_seed_id(item.get("source_id"))
                    or evolution_journal_is_registered_seed_id(item.get("id"))
                )
                target_obj = item.get("target") if isinstance(item.get("target"), dict) else {}
                if not is_seed and evolution_journal_is_registered_seed_id(target_obj.get("id")):
                    is_seed = True
                if not is_seed:
                    for key in ("decision", "mutation_review", "mutationReview", "postmortem", "freeze_order", "freezeOrder", "rollback"):
                        inner = item.get(key)
                        if isinstance(inner, dict):
                            for field in (
                                "id", "decision_id", "source_id", "report_id",
                                "incident_id", "incident_ref", "linked_incident_id",
                                "target_id", "artifact_id", "runtime_id",
                                "runtime_binding_id", "persona_capital_binding_id",
                                "plan_id", "deployment_plan_id",
                            ):
                                if evolution_journal_is_registered_seed_id(inner.get(field)):
                                    is_seed = True
                                    break
                        if is_seed:
                            break
                item["origin"] = "seed" if is_seed else "unknown"

        items.sort(
            key=lambda it: (
                str(it.get("occurred_at") or ""),
                str(it.get("id") or ""),
            ),
            reverse=True,
        )

        filtered = evolution_journal_filter_by_view(
            items,
            view=view_mode,
            has_explicit_target_filter=has_explicit_target_filter,
        )
        filtered = evolution_journal_filter_items(
            filtered,
            source_type=source_type,
            status=status,
            action_type=action_type,
            risk_level=risk_level,
        )

        hidden_counts = {name: 0 for name in EVOLUTION_JOURNAL_HIDDEN_SUBJECT_CLASSES}
        if view_mode == "history" and not has_explicit_target_filter and not include_system:
            visible = []
            for it in filtered:
                cls = it.get("subject_class")
                if cls in hidden_counts:
                    hidden_counts[cls] += 1
                else:
                    visible.append(it)
            filtered = visible

        if persona:
            p_clean = persona.strip().lower()
            if p_clean:
                for dep_key, label in (
                    ("personas", "Persona"),
                    ("persona_bindings", "Persona-capital binding"),
                    ("runtime_bindings", "Runtime binding"),
                    ("incidents", "Incident"),
                ):
                    _raise_unavailable(surfaces[dep_key], label=label)

                persona_ids = {p_clean}
                runtime_ids = set()
                binding_ids = set()
                plan_ids = set()
                pool_ids = set()
                artifact_ids = set()
                incident_ids = set()

                personas = getattr(read_store, "list_personas", lambda **kw: [])(include_market_persona_defaults=True) or []
                for p in personas:
                    pid = str(p.get("persona_id") or p.get("id") or "").strip().lower()
                    if pid == p_clean:
                        for field, target_set in [
                            ("runtime_id", runtime_ids),
                            ("binding_id", binding_ids),
                            ("persona_capital_binding_id", binding_ids),
                            ("pool_id", pool_ids),
                            ("capital_pool_id", pool_ids),
                            ("plan_id", plan_ids),
                            ("artifact_id", artifact_ids),
                        ]:
                            val = str(p.get(field) or "").strip().lower()
                            if val:
                                target_set.add(val)

                bindings = list(getattr(read_store, "list_runtime_bindings", lambda **kw: [])(include_market_persona_defaults=True) or [])
                bindings += list(getattr(read_store, "list_bindings", lambda **kw: [])(include_market_persona_defaults=True) or [])
                incidents = getattr(read_store, "list_incidents", lambda: [])() or []

                changed = True
                while changed:
                    changed = False
                    for b in bindings:
                        b_pid = str(b.get("persona_id") or b.get("personaId") or "").strip().lower()
                        b_rid = str(b.get("runtime_id") or "").strip().lower()
                        b_bid = str(b.get("binding_id") or b.get("runtime_binding_id") or "").strip().lower()
                        b_pcbid = str(b.get("persona_capital_binding_id") or "").strip().lower()
                        b_plid = str(b.get("plan_id") or b.get("deployment_plan_id") or "").strip().lower()
                        b_pool = str(b.get("pool_id") or b.get("capital_pool_id") or "").strip().lower()

                        owned_match = (
                            (b_pid and b_pid == p_clean) or
                            (b_rid and b_rid in runtime_ids) or
                            (b_bid and b_bid in binding_ids) or
                            (b_pcbid and b_pcbid in binding_ids) or
                            (b_plid and b_plid in plan_ids)
                        )
                        pool_only_match = (not owned_match) and (b_pool and b_pool in pool_ids)
                        if not (owned_match or pool_only_match):
                            continue
                        if pool_only_match and b_pid and b_pid != p_clean:
                            continue
                        for val, target_set in (
                            (b_rid, runtime_ids),
                            (b_bid, binding_ids), (b_pcbid, binding_ids),
                            (b_plid, plan_ids), (b_pool, pool_ids),
                        ):
                            if val and val not in target_set:
                                target_set.add(val)
                                changed = True

                    for inc in incidents:
                        i_id = str(inc.get("incident_id") or inc.get("id") or "").strip().lower()
                        i_rid = str(inc.get("runtime_id") or "").strip().lower()
                        i_bid = str(inc.get("binding_id") or inc.get("persona_capital_binding_id") or "").strip().lower()
                        i_plid = str(inc.get("deployment_plan_id") or "").strip().lower()
                        i_pool = str(inc.get("capital_pool_id") or inc.get("pool_id") or "").strip().lower()

                        is_match = (
                            (i_id and i_id in incident_ids) or
                            (i_rid and i_rid in runtime_ids) or
                            (i_bid and i_bid in binding_ids) or
                            (i_plid and i_plid in plan_ids) or
                            (i_pool and i_pool in pool_ids)
                        )
                        if not is_match:
                            continue
                        for val, target_set in (
                            (i_id, incident_ids), (i_rid, runtime_ids),
                            (i_bid, binding_ids), (i_plid, plan_ids),
                            (i_pool, pool_ids),
                        ):
                            if val and val not in target_set:
                                target_set.add(val)
                                changed = True

                category_sets = {
                    "persona": persona_ids,
                    "runtime": runtime_ids,
                    "binding": binding_ids,
                    "plan": plan_ids,
                    "pool": pool_ids,
                    "artifact": artifact_ids,
                    "incident": incident_ids,
                }

                def _journal_item_matches_persona_lineage(it: Dict[str, Any]) -> bool:
                    target_obj = it.get("target") or {}
                    if isinstance(target_obj, dict):
                        category = _EVOLUTION_JOURNAL_TARGET_TYPE_CATEGORY.get(
                            str(target_obj.get("type") or "").strip().lower()
                        )
                        target_val = str(target_obj.get("id") or "").strip().lower()
                        if category and target_val and target_val in category_sets.get(category, set()):
                            return True
                    record_obj = it.get("record") or {}
                    if isinstance(record_obj, dict):
                        for field, cat in _EVOLUTION_JOURNAL_REFERENCE_FIELD_CATEGORY.items():
                            val = str(record_obj.get(field) or "").strip().lower()
                            if val and val in category_sets.get(cat, set()):
                                return True
                    return False

                filtered = [it for it in filtered if _journal_item_matches_persona_lineage(it)]

        if mutation_review:
            mr_clean = mutation_review.strip().lower()
            if mr_clean:
                filtered = [
                    it for it in filtered
                    if str(it.get("source_id") or "").lower() == mr_clean
                    and it.get("entry_type") == "evolution_decision"
                    and isinstance(it.get("mutation_review"), dict)
                ]

        if decision:
            dec_clean = decision.strip().lower()
            if dec_clean:
                filtered = [
                    it for it in filtered
                    if str(it.get("source_id") or "").lower() == dec_clean
                    and it.get("entry_type") == "evolution_decision"
                ]

        source_types_filter = evolution_journal_type_filter(source_type)
        statuses_filter = evolution_journal_csv_filter(status)
        action_types_filter = evolution_journal_csv_filter(action_type)
        risk_levels_filter = evolution_journal_csv_filter(risk_level)
        draft_pm_matches_filters = (
            not has_explicit_target_filter
            and view_mode in {"all", "auto_proposals"}
            and (not source_types_filter or "postmortem" in source_types_filter)
            and (not statuses_filter or "draft" in statuses_filter)
            and (not action_types_filter or "postmortem" in action_types_filter)
            and not risk_levels_filter
        )
        effective_unfetched_draft = unfetched_draft_count if draft_pm_matches_filters else 0

        total = len(filtered) + effective_unfetched_draft
        page_items, next_page_token = _page_slice_fn(filtered, page_token, page_size)
        if next_page_token is None and effective_unfetched_draft > 0 and len(page_items) > 0:
            try:
                start_idx = max(0, int(page_token)) if page_token and str(page_token).strip() else 0
            except (TypeError, ValueError):
                start_idx = 0
            end_idx = start_idx + page_size
            if end_idx < total:
                next_page_token = str(end_idx)
        def _project_page_item(it: Dict[str, Any]) -> Dict[str, Any]:
            dec_id = str(it.get("source_id") or "")
            raw_dec = dec_by_id.get(dec_id) or {}
            ev_class = it.get("evidence_class") or evolution_journal_decision_evidence_class(raw_dec)
            full_proj = None
            if mutation_review_projection is not None:
                full_proj = mutation_review_projection(
                    dec_id,
                    identity=identity,
                    snapshot_at=snapshot_at,
                    decision=raw_dec or None,
                    read_surface=journal_read_store,
                )
            if full_proj is None:
                app_dec = journal_read_store.get_approval_decision_by_id(raw_dec.get("approval_decision_id"))
                full_proj = dict(it.get("mutation_review") or {})
                full_proj["approval_decision"] = app_dec
            for field in ("metadata", "provenance", "origin"):
                if field in raw_dec and field not in full_proj:
                    full_proj[field] = raw_dec[field]
            full_proj["evidence_class"] = ev_class
            return full_proj

        projected_items = [
            it for it in page_items
            if it.get("entry_type") == "evolution_decision" and isinstance(it.get("mutation_review"), dict)
        ]
        with phases.phase("page_projection"):
            projections = _pmap(_project_page_item, projected_items)
        for it, full_proj in zip(projected_items, projections):
            # The decision row keeps its own record/status/summary/target;
            # only the nested mutation_review is hydrated.
            it["mutation_review"] = full_proj

        if journal_read_store.approval_forbidden and surfaces.get("approval_decisions", {}).get("status") != "unavailable":
            with phases.phase("surfaces"):
                surfaces = evolution_journal_surfaces(
                    snapshot_at=snapshot_at,
                    dataset_surface_status_fn=_journal_surface_status_fn,
                    parallel_map=_pmap,
                )
            surfaces["strategy_pools"] = pools["surface"]

        meta = _snap_meta(snapshot_at)
        meta["surfaces"] = surfaces
        meta["composition_sources"] = [
            "evolution_decisions",
            "postmortems",
            "mutation_review",
            "rollbacks",
            "freeze_orders",
            "strategy_pool_versions",
        ]
        meta["pool_reads"] = pools["reads"]
        raw_summary = evolution_journal_summary(filtered, len(page_items))
        if effective_unfetched_draft > 0:
            raw_summary["total_items"] += effective_unfetched_draft
            raw_summary["postmortem_count"] += effective_unfetched_draft
            raw_summary["by_type"]["postmortem"] = (
                raw_summary["by_type"].get("postmortem", 0) + effective_unfetched_draft
            )
            raw_summary["byType"]["postmortem"] = raw_summary["by_type"]["postmortem"]
            raw_summary["by_status"]["draft"] = (
                raw_summary["by_status"].get("draft", 0) + effective_unfetched_draft
            )
            raw_summary["byStatus"]["draft"] = raw_summary["by_status"]["draft"]
            raw_summary["by_risk_level"]["unknown"] = (
                raw_summary["by_risk_level"].get("unknown", 0) + effective_unfetched_draft
            )
            raw_summary["byRiskLevel"]["unknown"] = raw_summary["by_risk_level"]["unknown"]
        raw_summary["pool_version_count"] = raw_summary["by_type"].get("pool_version", 0)
        raw_summary["refused_pool_version_count"] = sum(
            1 for it in filtered if it.get("entry_type") == "pool_version" and it.get("refused")
        )
        by_subject: Dict[str, int] = {}
        for it in filtered:
            if it.get("entry_type") == "evolution_decision":
                by_subject[str(it.get("subject_class"))] = by_subject.get(str(it.get("subject_class")), 0) + 1
        raw_summary["decision_subject_class_counts"] = by_subject
        raw_summary["incident_class_reads"] = incident_class_reads
        raw_summary["unclassified_decision_count"] = sum(
            1 for it in filtered if it.get("entry_type") == "evolution_decision" and it.get("subject_class") == "unclassified"
        )
        raw_summary["hidden_system_counts"] = hidden_counts
        raw_summary["include_system"] = bool(include_system)
        summary = _management_prune_camel_aliases(raw_summary)
        auto_proposal_counts = evolution_journal_auto_proposal_counts(
            decisions,
            postmortem_draft_count=postmortem_draft_total,
            subject_class_fn=_subject_class,
        )
        canonical_page_items = _management_prune_camel_aliases(page_items)
        return {
            "data": {
                "id": "management_evolution_journal",
                "items": canonical_page_items,
                "summary": summary,
                "auto_proposal_counts": auto_proposal_counts,
            },
            "page_info": {
                "next_page_token": next_page_token,
                "total": total,
                "page_size": page_size,
            },
            "meta": meta,
        }

    return router
