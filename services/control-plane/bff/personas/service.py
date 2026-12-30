"""Persona domain application service and business logic.

Part of OPGAP-BE-PERSONA-ROUTER-V2-20260830.
Zero reverse imports of main.py.
"""
from __future__ import annotations

import asyncio
import base64
from contextvars import ContextVar
from copy import deepcopy
import copy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
import hashlib
import json
import logging
import math
import os
import re
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)
import urllib.error
import urllib.parse
from urllib import error as urllib_error, request as urllib_request
from urllib.parse import quote, urlencode
import urllib.request
import uuid

from fastapi import Body, Header, HTTPException, Query, Response
from fastapi.encoders import jsonable_encoder
from fastapi.params import Param as FastAPIParam
from starlette.responses import JSONResponse

BFF_DATA_DIR = os.getenv("BFF_DATA_DIR", "/tmp/pantheon/bff")

from services.control_plane.cron.persona_cron_registrar import (
    DEFAULT_HTTP_RESPONSE_ALLOWANCE_SECONDS,
)
from services.control_plane.bff.core.owner_reads import (
    ReadSnapshots, authorization as owner_authorization, cached_owner_call,
    request_read_scope, selected_tenant, shared_persona_directory_list, submit_owner_read,
    reusable_read_snapshot, read_model_snapshot, cockpit_read_reuse,
)
from ..tools_integrations.capability_catalog import tool_records, skill_records

from ..models import (
    ActionCommandStatus,
    ApproveMutationCommandPayload,
    AuditContext,
    SseEventEnvelope,
    BffActionCatalogResponse,
    BffErrorEnvelope,
    BffErrorPayload,
    CommandReceipt,
    CommandReceiptStatus,
    CommandResultMeta,
    CommandRoutingPath,
    CommandSubmissionResponse,
    CommandStatusResponse,
    CommandType,
    DecisionJournalEntryDTO,
    ErrorCode,
    ErrorDetail,
    JournalEntryMergePatch,
    McpImportedTool,
    McpRejectedTool,
    McpToolActionData,
    McpToolActionRequest,
    McpToolActionVerb,
    McpToolDescriptor,
    McpToolImportData,
    McpToolImportRequest,
    McpToolLifecycleStatus,
    ObjectType,
    OperatorCommand,
    OperatorIdentity,
    EVIDENCE_CAPABILITY_MAP,
    SOURCE_TYPE_TO_EVIDENCE_KIND,
    redact_evidence_refs,
    RecordSponsorDecisionCommandPayload,
    RejectMutationCommandPayload,
    ReviewMutationCommandPayload,
    ExecuteMutationCommandPayload,
    utc_now,
)

from ..pm12 import evaluator_results
from . import fleet_classification as _fleet_cls
from ..pm12.service import _management_runtime_is_terminal

try:
    from ..capital.service import _pm12_semantic_values_match
except (ImportError, ValueError):
    from services.control_plane.bff.capital.service import _pm12_semantic_values_match

try:
    from services.foundation import (
        ActorRef,
        ActorType,
        AuditAction,
        AuthorityScope,
        CommandEnvelope,
        EnvironmentName,
        EnvironmentScope,
        ErrorEnvelope,
        ErrorKind,
        FoundationValidationError,
        IdempotencyRecord,
        PolicyDecision,
        PolicyDecisionValue,
        TraceContext,
        foundation_id,
        sha256_checksum,
    )
except ImportError:
    ActorRef = Any
    ActorType = Any
    AuditAction = Any
    AuthorityScope = Any
    CommandEnvelope = Any
    EnvironmentName = Any
    EnvironmentScope = Any
    ErrorEnvelope = Any
    ErrorKind = Any
    FoundationValidationError = Exception
    IdempotencyRecord = Any
    PolicyDecision = Any
    PolicyDecisionValue = Any
    TraceContext = Any
    foundation_id = lambda: str(uuid.uuid4())
    sha256_checksum = lambda data: hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()

from ..auth.policy import _PACK_D_D21_ERROR_BEHAVIOR, bff_me_tenant_payload, bool_from_env
from ..shared.cross_domain_utils import (
    _management_as_float,
    _management_first_float,
    _management_nested_value,
    _management_telemetry_rollup,
    _merge_registry_records,
    _ppl_alloc_009_paper_environment_guard,
    _resolve_param,
    _sort_records_latest_first,
    _surface_degradation_reason,
)
from services.control_plane.bff.command_queue import CommandStore
from services.control_plane.bff.command_adapters.retired import reject_retired_command
from services.control_plane.bff.command_adapters.service import (
    CommandAdapterService,
    _stable_json_hash,
    _resolve_final_idempotency_key,
    _reject_body_idempotency_key,
    _audit_datetime,
)
from services.control_plane.bff.management_read_models.service import (
    _aggregate_group_surface,
    _management_record_id,
    _management_first_non_empty,
    _shared_fleet_cycle_health,
    _snapshot_meta,
)
from services.control_plane.bff.management_read_models.trading_performance import (
    admit_trading_scope as _admit_trading_scope,
    binding_id_of as _trading_binding_id_of,
    extract_binding_ledger_performance as _extract_binding_ledger_performance,
    resolve_ledger_pnl_currency as _resolve_ledger_pnl_currency,
)
from services.control_plane.bff.governance.command_audit import (
    project_command_record_audit_event as _project_command_record_audit_event,
    audit_event_matches as _audit_event_matches,
)
from services.control_plane.bff.governance.promotion_review import (
    _promotion_review_stored_source,
)
from services.control_plane.bff.ports import (
    ReadSurfacePorts,
    create_persona_registry_write_owner,
    create_read_surface_ports,
)
from services.control_plane.bff.ports.persona_capital_runtime import (
    PERSONA_OPERATIONAL_LIFECYCLE_STATES,
    create_in_memory_persona_capital_runtime_port,
    create_persona_capital_runtime_port,
)

from services.control_plane.bff.persona_provisioning import (
    MemoryPersonaProvisioningStore,
    PersonaProvisioningStore,
    ProvisioningConflict,
    ProvisioningRecord,
    TERMINAL_STATES,
    make_persona_provisioning_store,
)
from services.control_plane.bff.command_queue import CommandStore
from services.control_plane.bff.ports.rankings import RankingSnapshotReadPort
from services.rankings.snapshots import (
    RETURN_ON_CAPITAL_FORMULA_VERSION as _PM12_LEAGUE_FORMULA_VERSION,
    snapshot_record, snapshot_content_digest, _pm12_ranking_snapshot_content, _pm12_ranking_snapshot_payload_items,
)
from services.control_plane.bff.ports.persona_write_owner import PersonaRegistryHttpWritePort
from services.control_plane.bff.ports.persona_capital_runtime import PersonaMutationPort
from services.control_plane.bff.ports.persona_pool import PersonaPoolViewsPort

from services.control_plane.bff.persona_provisioning_coordinator import (
    PersonaProvisioningCoordinator,
    deterministic_provisioning_ids,
)


from ..command_executor import _get_json, _post_json, _runtime_manager_client

from services.capital.allocation_policy import build_pm12_allocation_policy_input

from services.control_plane.bff.paper_eligibility_proof import (
    BENCHMARK_VERSION as _PPL_ALLOC_009_ELIGIBILITY_BENCHMARK_VERSION,
    EXPECTED_IDEMPOTENCY_KEY as _PPL_ALLOC_009_ELIGIBILITY_IDEMPOTENCY_KEY,
    RUN_KEY as _PPL_ALLOC_009_ELIGIBILITY_RUN_KEY,
    TASK_ID as _PPL_ALLOC_009_ELIGIBILITY_TASK_ID,
    PaperEligibilityObservationStore,
    build_telemetry_event as _ppl_alloc_009_build_telemetry_event,
)

try:
    from services.source_ingestion.strategy_seed_store import (
        SeedReviewDecision,
        StrategySpecSeedReviewError,
        StrategySpecSeedStore,
        StrategySpecSeedStoreError,
    )
except ImportError:
    StrategySpecSeedStore = None
    StrategySpecSeedStoreError = Exception
    StrategySpecSeedReviewError = Exception

try:
    from services.control_plane.bff.core.owner_reads import authorization as _owner_read_authorization
    from services.control_plane.bff.source_management_client import SourceManagementClient
except (ImportError, ValueError):
    from ..core.owner_reads import authorization as _owner_read_authorization  # type: ignore
    from ..source_management_client import SourceManagementClient  # type: ignore

_DEFAULT_SEED_STORE_CLS = StrategySpecSeedStore


try:
    from services.control_plane.persona.persona_strategy_discovery import (
        PersonaStrategyDiscoveryService,
        extract_persona_strategy_profile,
    )
except ImportError:
    try:
        from services.control_plane.persona.persona_strategy_discovery import (
            PersonaStrategyDiscoveryService,
            extract_persona_strategy_profile,
        )
    except ImportError:
        PersonaStrategyDiscoveryService = None
        extract_persona_strategy_profile = None

try:
    from services.persona.runtime_profile import build_persona_runtime_profile
except ImportError:
    try:
        from persona.runtime_profile import build_persona_runtime_profile
    except ImportError:
        build_persona_runtime_profile = None

log = logging.getLogger(__name__)

# The only out-of-context default is the PersonaService composed from app_deps in
# core/app_factory.py; it is bound once there. No store or write owner is created here.
_composed_persona_service: Optional[Any] = None

# Rankings write-owner port must be configured at service/app startup;
# missing required configuration fails startup closed, never deferred to first write.
_ranking_write_owner: Optional[Any] = None

_current_persona_service: ContextVar[Optional[Any]] = ContextVar(
    "_current_persona_service", default=None
)


_composed_command_adapter_service: Optional[Any] = None


def _require_composed_command_adapter_service() -> Any:
    if _composed_command_adapter_service is None:
        raise RuntimeError(
            "command adapter requested before the app composed its CommandAdapterService; "
            "failing closed instead of creating one."
        )
    return _composed_command_adapter_service


def _require_composed_persona_service(store_name: str) -> Any:
    if _composed_persona_service is None:
        raise RuntimeError(
            f"{store_name} requested outside a persona request context before the app "
            "composed its PersonaService; failing closed instead of creating a store."
        )
    return _composed_persona_service


def _get_active_read_store(explicit: Optional[Any] = None) -> Any:
    if explicit is not None:
        return explicit
    svc = _current_persona_service.get()
    if svc is not None:
        return svc.get_read_store()
    return _require_composed_persona_service("read_store").get_read_store()


def _active_persona_service() -> "PersonaService":
    svc = _current_persona_service.get()
    if svc is None:
        raise RuntimeError(
            "Source-health projection helper called without an active PersonaService "
            "context; call it through a PersonaService instance method."
        )
    return svc


def _get_active_command_store(explicit: Optional[Any] = None) -> Any:
    if explicit is not None:
        return explicit
    svc = _current_persona_service.get()
    if svc is not None:
        return svc.get_command_store()
    return _require_composed_persona_service("command_store").get_command_store()


def _get_active_ranking_write_owner(explicit: Optional[Any] = None) -> Any:
    if explicit is not None:
        return explicit
    svc = _current_persona_service.get()
    if svc is not None:
        return svc.get_ranking_write_owner()
    return _ranking_write_owner


def _get_ranking_write_owner() -> Any:
    owner = _get_active_ranking_write_owner()
    if owner is None:
        raise RuntimeError("Rankings snapshot reader is not configured at startup")
    return owner


def _get_active_write_owner(explicit: Optional[Any] = None) -> Any:
    if explicit is not None:
        return explicit
    svc = _current_persona_service.get()
    if svc is not None and hasattr(svc, "get_write_owner"):
        return svc.get_write_owner()
    return _require_composed_persona_service("persona_write_owner").get_write_owner()


_ppl_alloc_009_eligibility_observation_store = (
    PaperEligibilityObservationStore(
        os.path.join(BFF_DATA_DIR, "ppl_alloc_009_proof_observations.sqlite3")
    )
    if PaperEligibilityObservationStore is not None
    else None
)

def _utc_now_rfc3339() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

utc_now = _utc_now_rfc3339


# --- _PERSONA_SERVICE_DIR ---
# --- extract_persona_strategy_profile ---
from services.control_plane.persona.persona_strategy_discovery import (
    PersonaStrategyDiscoveryService,
    extract_persona_strategy_profile,
)


# --- ProvisioningConflict ---
from ..persona_provisioning import (
    ProvisioningConflict,
    ProvisioningRecord,
    make_persona_provisioning_store,
)


# --- deterministic_provisioning_ids ---
from ..persona_paper_enrollment import enrollment_settled, retry_due
from ..persona_provisioning_coordinator import (
    PersonaProvisioningCoordinationError,
    PersonaProvisioningCoordinator,
    deterministic_provisioning_ids,
)


# --- _ppl_alloc_009_eligibility_error ---
def _ppl_alloc_009_eligibility_error(
    message: str,
    detail: str,
    *,
    precondition: str,
    status_code: int = 422,
) -> HTTPException:
    return _bff_error(
        status_code,
        ErrorCode.PRECONDITION_FAILED,
        message,
        detail,
        precondition_failed=precondition,
    )


# --- _ppl_alloc_009_paper_eligibility_context ---
@request_read_scope()
def _ppl_alloc_009_paper_eligibility_context(
    *,
    persona_id: str,
    identity: OperatorIdentity,
    observed_at: str,
) -> Dict[str, Any]:
    caller_tenant = str(
        _bff_me_tenant_payload(identity, requested_tenant=None)["id"]
    )
    raw = _get_persona_directory_snapshot(caller_tenant).records_by_id.get(persona_id)
    metadata = (
        raw.get("metadata")
        if isinstance(raw, dict) and isinstance(raw.get("metadata"), dict)
        else {}
    )
    if (
        not isinstance(raw, dict)
        or _persona_record_tenant_id(raw) != caller_tenant
        or caller_tenant != "tenant-dev"
        or str(raw.get("name") or "").strip()
        != f"PPL ALLOC 009 {_PPL_ALLOC_009_ELIGIBILITY_RUN_KEY}"
        or str(metadata.get("provisioning_idempotency_key") or "").strip()
        != "ppl-alloc-009-30095677466-persona-create"
    ):
        raise _ppl_alloc_009_eligibility_error(
            "Persona is outside the PPL-ALLOC-009 proof scope",
            (
                "The eligibility producer accepts only the exact tenant-dev "
                "Persona reserved by the canonical acceptance run."
            ),
            precondition="task_scoped_persona",
            status_code=404,
        )
    if (
        _persona_record_projected_state(raw) != "paper_running"
        or str(metadata.get("capital_mode") or "").strip().lower() != "paper"
        or str(metadata.get("deployment_stage") or "").strip().lower() != "paper"
        or metadata.get("live_capital_enabled") is not False
        or metadata.get("live_write_enabled") is not False
        or metadata.get("order_side_effects_allowed") is not False
        or metadata.get("capital_side_effects_allowed") is not False
    ):
        raise _ppl_alloc_009_eligibility_error(
            "Persona is not in authoritative paper-only state",
            (
                "The exact Persona must remain paper_running with every "
                "live/order/capital side-effect authority disabled."
            ),
            precondition="paper_only_persona",
        )

    league_rows = _pm12_persona_league_rows(q=persona_id, tenant_id=caller_tenant, include_route_policy=False, include_health=False, include_allowed_actions=False, include_advisory=True)
    matches = [
        row
        for row in league_rows
        if str(row.get("persona_id") or row.get("id") or "").strip() == persona_id
    ]
    if len(matches) != 1:
        raise _ppl_alloc_009_eligibility_error(
            "Persona ranking identity is not authoritative",
            "The task Persona must resolve to exactly one canonical league row.",
            precondition="persona_league_identity",
        )
    ranking_item = _pm12_persona_league_ranking_item(matches[0])
    runtime_ids = [
        str(value or "").strip()
        for value in ranking_item.get("runtime_ids") or []
        if str(value or "").strip()
    ]
    if (
        str(ranking_item.get("stage") or "").strip().lower() != "paper_running"
        or str(ranking_item.get("capital_scope") or "").strip().lower()
        != "paper_ledger"
        or str(ranking_item.get("runtime_resolution") or "").strip().lower()
        != "active"
        or str(ranking_item.get("session_resolution") or "").strip().lower()
        != "active"
        or not str(ranking_item.get("session_id") or "").strip()
        or len(runtime_ids) != 1
    ):
        raise _ppl_alloc_009_eligibility_error(
            "Paper runtime authority is incomplete",
            (
                "The task Persona must have one active paper runtime, one active "
                "owner monitoring session, and one isolated paper ledger."
            ),
            precondition="paper_runtime_authority",
        )

    capital = _ppl_alloc_009_paper_capital_context(
        persona_id=persona_id,
        ranking_item=ranking_item,
    )
    runtime_id = runtime_ids[0]
    declared_runtime_binding_id = str(
        metadata.get("runtime_binding_id") or ""
    ).strip()
    runtime_matches = []
    for runtime in _get_active_read_store().list_runtime_bindings():
        if not isinstance(runtime, dict):
            continue
        runtime_binding_id = str(
            runtime.get("runtime_binding_id")
            or runtime.get("binding_id")
            or runtime.get("id")
            or ""
        ).strip()
        runtime_stage = str(
            runtime.get("deployment_stage")
            or runtime.get("deployment_mode")
            or runtime.get("execution_mode")
            or runtime.get("runtime_kind")
            or ""
        ).strip().lower()
        runtime_status = str(
            runtime.get("status") or runtime.get("state") or ""
        ).strip().lower()
        if (
            str(runtime.get("runtime_id") or "").strip() == runtime_id
            and runtime_binding_id == declared_runtime_binding_id
            and str(runtime.get("persona_id") or "").strip() == persona_id
            and runtime_stage == "paper"
            and runtime_status in {"active", "running", "idle"}
        ):
            runtime_matches.append(dict(runtime))
    if len(runtime_matches) != 1:
        raise _ppl_alloc_009_eligibility_error(
            "RuntimeBinding is not authoritative",
            "The task Persona must resolve to exactly one active paper RuntimeBinding.",
            precondition="paper_runtime_binding",
        )
    runtime_binding = runtime_matches[0]
    if (
        str(runtime_binding.get("capital_pool_id") or "").strip()
        != capital["capital_pool_id"]
        or str(runtime_binding.get("persona_capital_binding_id") or "").strip()
        != capital["binding_id"]
    ):
        raise _ppl_alloc_009_eligibility_error(
            "RuntimeBinding capital lineage does not match",
            (
                "RuntimeBinding must join the same internal paper pool and "
                "PersonaCapitalBinding as the canonical ranking row."
            ),
            precondition="paper_runtime_capital_lineage",
        )

    required_runtime_fields = (
        "runtime_id",
        "capital_pool_id",
        "artifact_id",
        "artifact_version",
        "persona_capital_binding_id",
    )
    missing = [
        field
        for field in required_runtime_fields
        if not str(runtime_binding.get(field) or "").strip()
    ]
    plan_id = str(
        runtime_binding.get("plan_id")
        or runtime_binding.get("deployment_plan_id")
        or ""
    ).strip()
    if not plan_id:
        missing.append("plan_id")
    plan = _get_active_read_store().get_deployment_plan(plan_id) if plan_id else None
    if not isinstance(plan, dict):
        missing.append("deployment_plan")
    strategy_id = str(
        (plan or {}).get("strategy_id")
        or runtime_binding.get("strategy_id")
        or ""
    ).strip()
    if not strategy_id:
        missing.append("strategy_id")
    if missing:
        raise _ppl_alloc_009_eligibility_error(
            "RuntimeBinding telemetry identity is incomplete",
            f"Missing canonical telemetry fields: {', '.join(sorted(set(missing)))}.",
            precondition="telemetry_binding_identity",
        )

    effective_at = _audit_datetime(runtime_binding.get("effective_at"))
    observed_at_value = _audit_datetime(observed_at)
    retired_at = _audit_datetime(runtime_binding.get("retired_at"))
    if (
        observed_at_value is None
        or (effective_at is not None and observed_at_value < effective_at)
        or (retired_at is not None and observed_at_value > retired_at)
    ):
        raise _ppl_alloc_009_eligibility_error(
            "Paper benchmark timestamp is outside RuntimeBinding authority",
            "The immutable proof observation must fall within the binding window.",
            precondition="telemetry_binding_window",
        )
    return {
        "ranking_item": ranking_item,
        "runtime_binding": runtime_binding,
        "strategy_id": strategy_id,
        "paper_session_id": str(ranking_item.get("session_id") or "").strip(),
        "paper_ledger_id": str(ranking_item.get("paper_ledger_id") or "").strip(),
        "capital": capital,
    }


# --- _ppl_alloc_009_telemetry_url ---
def _ppl_alloc_009_telemetry_url(path: str) -> str:
    base = str(
        os.getenv("PANTHEON_TELEMETRY_API_URL")
        or os.getenv("PANTHEON_TELEMETRY_URL")
        or ""
    ).strip().rstrip("/")
    if not base:
        raise _ppl_alloc_009_eligibility_error(
            "Telemetry owner is unavailable",
            "PANTHEON_TELEMETRY_API_URL is required for the governed producer.",
            precondition="telemetry_owner",
            status_code=503,
        )
    return f"{base}{path}"


# --- _ppl_alloc_009_dev_proof_enabled ---
def _ppl_alloc_009_dev_proof_enabled() -> bool:
    return bool_from_env(
        "PANTHEON_PPL_ALLOC_009_DEV_PROOF_ENABLED",
        default=False,
    )


# --- _ppl_alloc_009_readback_timeout_seconds ---
def _ppl_alloc_009_readback_timeout_seconds() -> float:
    raw = str(
        os.getenv("PANTHEON_PPL_ALLOC_009_READBACK_TIMEOUT_SECONDS") or "10"
    ).strip()
    try:
        return max(0.0, min(float(raw), 30.0))
    except (TypeError, ValueError):
        return 10.0


# --- _ppl_alloc_009_readback_poll_seconds ---
def _ppl_alloc_009_readback_poll_seconds() -> float:
    raw = str(
        os.getenv("PANTHEON_PPL_ALLOC_009_READBACK_POLL_SECONDS") or "0.25"
    ).strip()
    try:
        return max(0.01, min(float(raw), 2.0))
    except (TypeError, ValueError):
        return 0.25


# --- _ppl_alloc_009_accepted_event_mismatches ---
def _ppl_alloc_009_accepted_event_mismatches(
    *,
    telemetry_readback: Mapping[str, Any],
    expected_event: Mapping[str, Any],
) -> List[str]:
    mismatches: List[str] = []
    for field in sorted(set(expected_event) | set(telemetry_readback)):
        expected = expected_event.get(field)
        actual = telemetry_readback.get(field)
        if actual != expected:
            mismatches.append(f"{field} does not match the immutable event")
    return mismatches


# --- _ppl_alloc_009_wait_for_telemetry_readback ---
def _ppl_alloc_009_wait_for_telemetry_readback(
    *,
    expected_event: Mapping[str, Any],
) -> tuple[Dict[str, Any], int]:
    timeout_seconds = _ppl_alloc_009_readback_timeout_seconds()
    poll_seconds = _ppl_alloc_009_readback_poll_seconds()
    deadline = time.monotonic() + timeout_seconds
    attempts = 0
    last_error = "summary unavailable"
    while True:
        attempts += 1
        try:
            candidate = _get_json(
                _ppl_alloc_009_telemetry_url(
                    "/api/telemetry/events/"
                    + quote(str(expected_event.get("event_id") or ""), safe="")
                )
            )
            if not isinstance(candidate, dict):
                last_error = "telemetry event response was not an object"
            else:
                mismatches = _ppl_alloc_009_accepted_event_mismatches(
                    telemetry_readback=candidate,
                    expected_event=expected_event,
                )
                if not mismatches:
                    return dict(candidate), attempts
                last_error = "; ".join(mismatches)
        except Exception as exc:  # noqa: BLE001 - bounded owner readback
            last_error = str(exc) or exc.__class__.__name__
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(poll_seconds, remaining))
    raise RuntimeError(
        f"telemetry owner readback timed out after {attempts} attempts: {last_error}"
    )


# --- _PERSONA_PROVISIONING_RECONCILER_TASK ---
_PERSONA_PROVISIONING_RECONCILER_TASK: Optional[asyncio.Task[Any]] = None


# --- _persona_provisioning_store ---
def _persona_provisioning_store():
    """Lazily bootstrap the durable cross-replica coordination ledger."""
    global _PERSONA_PROVISIONING_STORE
    if _PERSONA_PROVISIONING_STORE is not None:
        return _PERSONA_PROVISIONING_STORE
    with _PERSONA_PROVISIONING_STORE_LOCK:
        if _PERSONA_PROVISIONING_STORE is None:
            _PERSONA_PROVISIONING_STORE = make_persona_provisioning_store()
    return _PERSONA_PROVISIONING_STORE


# --- PERSONA_OWNER_SERVICE_ACTOR_ID ---
# The single explicit service principal this module presents to strict owners.
# Capital binds a mutation body's ``actor_id`` to the verified token subject (or
# a verified delegated actor claim, which this BFF never mints), so the owner
# transport subject/service claims, the ``X-Pantheon-Service`` header and the
# coordinator's mutation ``actor_id`` must all be the same identity or every
# Capital write fails closed with 403 ACTOR_ID_MISMATCH before persistence.
# The human requester stays audit metadata (``requested_by``); it is never
# asserted as the authenticated actor.
PERSONA_OWNER_SERVICE_ACTOR_ID = "control-plane-bff"


# --- _PersonaOwnerHttpTransport ---
class _PersonaOwnerHttpTransport:
    """Strict synchronous transport to canonical provisioning owner APIs."""

    def __init__(self, *, tenant_id: str | None = None) -> None:
        # The coordinator knows the authoritative tenant while the transport
        # is deliberately kept independent of the request object.  Carry that
        # identity into every owner call so internal writes cannot fall back to
        # an unbound/default tenant during a GET-first reconciliation.
        self.tenant_id = str(tenant_id or "").strip() or str(
            os.getenv("PANTHEON_BFF_TENANT_ID")
            or os.getenv("PANTHEON_TENANT_ID")
            or "default"
        ).strip()

    def _service_jwt(self, owner: str) -> str:
        """Mint a short-lived, tenant-bound service JWT for strict owners."""

        if owner == "governance":
            # Product approval authority is issued by the authorized dev delivery
            # lane, never self-granted by adding a role to this generic BFF JWT.
            from services.service_token_file import configured_service_token
            token = configured_service_token("PANTHEON_PERSONA_GOVERNANCE_SERVICE_TOKEN")
            if not token:
                raise RuntimeError("Scoped Persona Governance principal is required")
            if self.tenant_id != "tenant-dev":
                raise RuntimeError("Persona paper Governance principal is tenant-dev only")
            return token

        secret_env = {
            "capital": "PANTHEON_CAPITAL_JWT_SECRET",
            "registry": "PANTHEON_REGISTRY_JWT_SECRET",
            "governance": "PANTHEON_GOVERNANCE_JWT_SECRET",
        }.get(owner, "PANTHEON_BFF_JWT_SECRET")
        secret = str(
            os.getenv(secret_env)
            or os.getenv("PANTHEON_BFF_JWT_SECRET")
            or ""
        ).strip()
        if not secret:
            raise RuntimeError(
                "PANTHEON_BFF_JWT_SECRET is required for strict Persona owner calls"
            )
        from services.runtime_auth_inbound import encode_jwt_hs256

        now = int(time.time())
        claims: dict[str, Any] = {
            "sub": PERSONA_OWNER_SERVICE_ACTOR_ID,
            "service": PERSONA_OWNER_SERVICE_ACTOR_ID,
            "tenant_id": self.tenant_id,
            "allowed_tenants": [self.tenant_id],
            "roles": [
                "service",
                "operator",
                "admin",
                "approver",
                "reviewer",
                "risk_owner",
                "capital.admin",
                "persona.admin",
            ],
            "iat": now,
            "exp": now + 120,
        }
        issuer = str(
            os.getenv("CAPITAL_JWT_ISSUER")
            or os.getenv("PANTHEON_BFF_JWT_ISSUER")
            or ""
        ).strip()
        audience = str(
            os.getenv("CAPITAL_JWT_AUDIENCE")
            or os.getenv("PANTHEON_BFF_JWT_AUDIENCE")
            or ""
        ).strip()
        if issuer:
            claims["iss"] = issuer
        if audience:
            claims["aud"] = audience
        return encode_jwt_hs256(claims, secret=secret)

    def _headers(self, owner: str, payload: Mapping[str, Any] | None = None) -> dict[str, str]:
        tenant_id = str((payload or {}).get("tenant_id") or self.tenant_id).strip()
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-Tenant-Id": tenant_id,
            "X-Pantheon-Service": (
                os.getenv("PANTHEON_PERSONA_GOVERNANCE_ACTOR_ID", "pantheon-dev-paper-provisioner")
                if owner == "governance" else PERSONA_OWNER_SERVICE_ACTOR_ID
            ),
        }
        idempotency_key = str(
            (payload or {}).get("idempotency_key")
            or (payload or {}).get("idempotencyKey")
            or ""
        ).strip()
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        if owner in {"capital", "registry", "governance"}:
            headers["Authorization"] = f"Bearer {self._service_jwt(owner)}"
        else:
            # Deployment and the other dev owner APIs use the repository's
            # bounded structured token in permissive dev mode.  Capital is the
            # exception: it remains strict and receives the JWT above.
            headers["Authorization"] = (
                f"Bearer {PERSONA_OWNER_SERVICE_ACTOR_ID}:operator,admin,service"
            )
        return headers

    _OWNER_ENVIRONMENTS = {
        "capital": ("PANTHEON_CAPITAL_API_URL", "PANTHEON_CAPITAL_SERVICE_URL"),
        "registry": ("PANTHEON_REGISTRY_API_URL", "PANTHEON_REGISTRY_URL"),
        "governance": (
            "PANTHEON_GOVERNANCE_APPROVAL_API_URL",
            "PANTHEON_GOVERNANCE_SERVICE_URL",
        ),
        "deployment": ("PANTHEON_DEPLOYMENT_API_URL", "PANTHEON_DEPLOYMENT_SERVICE_URL"),
    }

    @classmethod
    def _url(cls, owner: str, path: str) -> str:
        env_names = cls._OWNER_ENVIRONMENTS.get(owner)
        if env_names is None:
            raise RuntimeError(f"Unknown Persona provisioning owner: {owner}")
        for env_name in env_names:
            base = os.getenv(env_name, "").strip().rstrip("/")
            if base:
                return f"{base}{path}"
        raise RuntimeError(
            f"Persona provisioning owner {owner} is unconfigured; set {env_names[0]}"
        )

    def get(self, owner: str, path: str) -> Optional[Dict[str, Any]]:
        try:
            request = urllib_request.Request(
                self._url(owner, path),
                headers=self._headers(owner),
                method="GET",
            )
            with urllib_request.urlopen(
                request,
                timeout=max(1, int(os.getenv("PANTHEON_COMMAND_TIMEOUT_SECONDS", "30"))),
            ) as response:
                value = json.loads(response.read().decode("utf-8"))
        except urllib_error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise
        if not isinstance(value, dict):
            raise RuntimeError(f"{owner} GET {path} returned a non-object receipt")
        return value

    def list(self, owner: str, path: str) -> List[Dict[str, Any]]:
        request = urllib_request.Request(
            self._url(owner, path),
            headers=self._headers(owner),
            method="GET",
        )
        with urllib_request.urlopen(
            request,
            timeout=max(1, int(os.getenv("PANTHEON_COMMAND_TIMEOUT_SECONDS", "30"))),
        ) as response:
            value = json.loads(response.read().decode("utf-8"))
        if not isinstance(value, list) or any(not isinstance(r, dict) for r in value):
            raise RuntimeError(f"{owner} GET {path} returned a non-list collection")
        return value

    def post(self, owner: str, path: str, payload: Mapping[str, Any]) -> Dict[str, Any]:
        headers = self._headers(owner, payload)
        if owner == "governance":
            # Governance forbids idempotency fields in its body. Bind the header
            # to the exact operation, tenant and CAS payload across safe replay.
            headers["Idempotency-Key"] = "persona-governance-" + _stable_json_hash({
                "method": "POST", "path": path, "tenant_id": self.tenant_id,
                "payload": dict(payload),
            })
        request = urllib_request.Request(
            self._url(owner, path),
            data=json.dumps(dict(payload)).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib_request.urlopen(
            request,
            timeout=max(1, int(os.getenv("PANTHEON_COMMAND_TIMEOUT_SECONDS", "30"))),
        ) as response:
            value = json.loads(response.read().decode("utf-8"))
        if not isinstance(value, dict):
            raise RuntimeError(f"{owner} POST {path} returned a non-object receipt")
        return value

    def patch(self, owner: str, path: str, payload: Mapping[str, Any]) -> Dict[str, Any]:
        request = urllib_request.Request(
            self._url(owner, path),
            data=json.dumps(dict(payload)).encode("utf-8"),
            headers=self._headers(owner, payload),
            method="PATCH",
        )
        timeout = max(1, int(os.getenv("PANTHEON_COMMAND_TIMEOUT_SECONDS", "30")))
        with urllib_request.urlopen(request, timeout=timeout) as response:
            value = json.loads(response.read().decode("utf-8"))
        if not isinstance(value, dict):
            raise RuntimeError(f"{owner} PATCH {path} returned a non-object receipt")
        return value


# --- _strategy_persona_idempotency_check ---
def _strategy_persona_idempotency_check(
    resolved_key: str,
    request_hash: str,
) -> Optional[Dict[str, Any]]:
    existing = _STRATEGY_PERSONA_BFF_IDEMPOTENCY.get(resolved_key)
    if existing is None:
        return None
    if existing.get("request_hash") != request_hash:
        raise _bff_error(
            409,
            ErrorCode.IDEMPOTENCY_CONFLICT,
            "Idempotency key was already used with a different payload",
            f"Key {resolved_key!r} is bound to a different request hash",
            precondition_failed="idempotency_conflict",
            suggestion="Use a new Idempotency-Key or resubmit the original payload unchanged",
        )
    return deepcopy(existing.get("result"))


# --- _checkpoint_persona_provisioning_readback ---
def _checkpoint_persona_provisioning_readback(
    *,
    persona_id: str,
    metadata: Dict[str, Any],
    state: str,
    runtime_binding_id: str,
    runtime_id: str,
    authoritative_readback: Optional[Mapping[str, Any]] = None,
    failure_reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Persist one terminal decision and return its durable replay outcome."""
    tenant_id = str(metadata.get("tenant_id") or "").strip()
    idempotency_key = str(metadata.get("provisioning_idempotency_key") or "").strip()
    if not tenant_id or not idempotency_key:
        return {"committed": False, "ledger_state": None}
    lease_owner = f"persona-readback:{uuid.uuid4().hex}"
    store = None
    record = None
    try:
        store = _persona_provisioning_store()
        record = store.acquire(
            tenant_id,
            idempotency_key,
            lease_owner=lease_owner,
            lease_seconds=max(
                60,
                int(os.getenv("PANTHEON_PERSONA_PROVISIONING_LEASE_SECONDS", "180")),
            ),
        )
        if record is None:
            return {"committed": False, "ledger_state": None}
        desired_terminal_state = {
            "paper_running": "succeeded",
            "provisioning_failed": "failed",
        }.get(state)
        if desired_terminal_state is None:
            store.release(record, lease_owner=lease_owner)
            return {"committed": False, "ledger_state": None}
        if record.state in {"succeeded", "failed", "compensated"}:
            compatible = record.state == desired_terminal_state or (
                desired_terminal_state == "failed" and record.state == "compensated"
            )
            schedule_cleanup = None
            cleanup_error = None
            if record.state in {"failed", "compensated"}:
                try:
                    schedule_cleanup = _remove_persona_cron_required(persona_id)
                    record.references["first_evaluation_schedule_cleanup"] = deepcopy(
                        schedule_cleanup
                    )
                except Exception as exc:
                    cleanup_error = str(exc) or exc.__class__.__name__
                    record.references["first_evaluation_schedule_cleanup"] = {
                        "status": "pending",
                        "registered": None,
                        "terminal_reason": cleanup_error,
                    }
            # A terminal ledger release is atomic, so its references and
            # compensation already belong to that decision.  Preserve them
            # verbatim on replay; in particular, never turn a compensated
            # record back into failed or reverse an earlier outcome.
            store.release(record, lease_owner=lease_owner)
            return {
                "committed": compatible,
                "ledger_state": record.state,
                "terminal_replay": True,
                "failure_reason": str(
                    (record.error or {}).get("terminal_reason")
                    or (record.error or {}).get("reason")
                    or ""
                ),
                "schedule_cleanup": deepcopy(schedule_cleanup),
                "schedule_cleanup_error": cleanup_error,
                "references": deepcopy(record.references),
                "result": deepcopy(record.result),
            }
        if runtime_binding_id:
            record.references["runtime_binding_id"] = runtime_binding_id
        if runtime_id:
            record.references["runtime_id"] = runtime_id
        if state == "paper_running":
            if not isinstance(authoritative_readback, Mapping):
                store.release(record, lease_owner=lease_owner)
                return {"committed": False, "ledger_state": record.state}
            record.references["authoritative_readback"] = deepcopy(
                dict(authoritative_readback)
            )
        schedule_cleanup = None
        cleanup_error = None
        if state == "provisioning_failed":
            # Destructive cleanup happens while the terminal ledger lease is
            # held.  A concurrent success decision therefore cannot race with
            # removal of the schedule it just proved authoritative.  Cleanup
            # unavailability must not erase the durable terminal decision:
            # persist a retryable cleanup receipt and let later controller
            # passes finish the fail-closed removal.
            try:
                schedule_cleanup = _remove_persona_cron_required(persona_id)
                record.references["first_evaluation_schedule_cleanup"] = deepcopy(
                    schedule_cleanup
                )
            except Exception as exc:
                cleanup_error = str(exc) or exc.__class__.__name__
                record.references["first_evaluation_schedule_cleanup"] = {
                    "status": "pending",
                    "registered": None,
                    "terminal_reason": cleanup_error,
                }
        if state == "paper_running":
            record.state = "succeeded"
            record.current_step = "authoritative_readback_complete"
            record.error = None
            record.result = {
                "status": "paper_running",
                "paper_running": True,
                "authoritative_readback": deepcopy(dict(authoritative_readback or {})),
                "recorded_at": utc_now(),
            }
        elif state == "provisioning_failed":
            record.state = "failed"
            record.current_step = "authoritative_readback_failed"
            record.error = {
                "code": "PERSONA_PROVISIONING_READBACK_FAILED",
                "reason": failure_reason or "authoritative_readback_failed",
                "failed_step": "authoritative_readback",
                "terminal_reason": failure_reason or "authoritative_readback_failed",
                "terminal": True,
                "failed_at": utc_now(),
                "recorded_at": utc_now(),
            }
            record.result = {
                "status": "provisioning_failed",
                "paper_running": False,
                "failure_reason": failure_reason or "authoritative_readback_failed",
                "recorded_at": utc_now(),
            }
        released = store.release(record, lease_owner=lease_owner)
        committed = bool(
            released.state == record.state and released.current_step == record.current_step
        )
        return {
            "committed": committed,
            "ledger_state": released.state,
            "terminal_replay": False,
            "schedule_cleanup": deepcopy(schedule_cleanup),
            "schedule_cleanup_error": cleanup_error,
            "references": deepcopy(released.references),
            "result": deepcopy(released.result),
        }
    except Exception as exc:
        # Owner lifecycle remains fail-closed; inability to persist the mirror
        # is logged and never turns missing readback into success.
        log.warning("Failed to checkpoint Persona provisioning readback: %s", exc)
        if store is not None and record is not None:
            try:
                store.release(record, lease_owner=lease_owner)
            except Exception:
                pass
        return {
            "committed": False,
            "ledger_state": None,
            "terminal_replay": False,
            "error": str(exc) or exc.__class__.__name__,
        }


# --- _append_persona_reconcile_diagnostic ---
def _append_persona_reconcile_diagnostic(
    diagnostics: Optional[List[str]],
    dependency: str,
) -> None:
    if diagnostics is not None and dependency not in diagnostics:
        diagnostics.append(dependency)


def _persist_persona_provisioning_terminal_transition(
    persona_id: str,
    *,
    lifecycle_state: str,
    metadata: Mapping[str, Any],
) -> Any:
    """Persist terminal lifecycle state through the active Persona write owner."""
    active_writer = _get_active_write_owner()
    updater = getattr(active_writer, "update_persona", None) if active_writer else None
    if updater is None:
        raise RuntimeError(
            f"Persona write owner unavailable for lifecycle update of {persona_id!r}; "
            "no fallback writer is permitted."
        )
    from .reconciliation import PersonaProvisioningReconciliationMutationPort

    mutation_port = PersonaProvisioningReconciliationMutationPort(
        persona_mutation_port=active_writer,
    )
    return mutation_port.persist_terminal_transition(
        persona_id,
        lifecycle_state=lifecycle_state,
        metadata=metadata,
    )


# --- _materialize_terminal_persona_provisioning_ledger ---
def _materialize_terminal_persona_provisioning_ledger(
    persona_id: str,
    raw: Dict[str, Any],
    *,
    diagnostics: Optional[List[str]] = None,
) -> Optional[str]:
    """Replay a durable terminal decision before consulting mutable owners.

    The ledger release and Persona projection are separate durable writes.  A
    process crash between them must not leave the Persona in ``provisioning``
    or allow newer owner observations to reverse the released decision.
    ``None`` means the ledger is not terminal; a returned lifecycle is final
    for this controller pass.
    """

    metadata = raw.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    tenant_id = str(metadata.get("tenant_id") or "").strip()
    idempotency_key = str(metadata.get("provisioning_idempotency_key") or "").strip()
    if not tenant_id or not idempotency_key:
        return None
    try:
        record = _persona_provisioning_store().get(tenant_id, idempotency_key)
    except Exception as exc:
        log.warning("Failed to read Persona provisioning ledger for %s: %s", persona_id, exc)
        _append_persona_reconcile_diagnostic(diagnostics, "provisioning_ledger")
        return None
    if record is None or record.state not in {"succeeded", "failed", "compensated"}:
        return None

    references = record.references if isinstance(record.references, dict) else {}
    desired_state = (
        "paper_running" if record.state == "succeeded" else "provisioning_failed"
    )
    checkpoint = _checkpoint_persona_provisioning_readback(
        persona_id=persona_id,
        metadata=metadata,
        state=desired_state,
        runtime_binding_id=str(references.get("runtime_binding_id") or "").strip(),
        runtime_id=str(references.get("runtime_id") or "").strip(),
        authoritative_readback=(
            references.get("authoritative_readback")
            if isinstance(references.get("authoritative_readback"), Mapping)
            else None
        ),
        failure_reason=str(
            (record.error or {}).get("terminal_reason")
            or (record.error or {}).get("reason")
            or "durable_ledger_terminal_failure"
        ),
    )
    if not checkpoint.get("committed"):
        _append_persona_reconcile_diagnostic(diagnostics, "provisioning_ledger")
        return "provisioning"

    ledger_state = str(checkpoint.get("ledger_state") or "")
    durable_references = checkpoint.get("references")
    durable_references = (
        durable_references if isinstance(durable_references, Mapping) else {}
    )
    metadata_updates: Dict[str, Any] = {}
    runtime_binding_id = str(
        durable_references.get("runtime_binding_id") or ""
    ).strip()
    runtime_id = str(durable_references.get("runtime_id") or "").strip()

    if ledger_state == "succeeded":
        durable_readback = durable_references.get("authoritative_readback")
        durable_result = checkpoint.get("result")
        if (
            not runtime_binding_id
            or not runtime_id
            or not isinstance(durable_readback, Mapping)
            or not isinstance(durable_result, Mapping)
            or durable_result.get("paper_running") is not True
            or durable_result.get("status") != "paper_running"
        ):
            _append_persona_reconcile_diagnostic(diagnostics, "provisioning_ledger")
            return "provisioning"
        new_state = "paper_running"
        metadata_updates.update(
            {
                "paper_runtime_state": "running",
                "runtime_binding_id": runtime_binding_id,
                "runtime_id": runtime_id,
                "provisioning_authoritative_readback": deepcopy(
                    dict(durable_readback)
                ),
            }
        )
    elif ledger_state in {"failed", "compensated"}:
        new_state = "provisioning_failed"
        metadata_updates["provisioning_failure_reason"] = (
            checkpoint.get("failure_reason") or "durable_ledger_terminal_failure"
        )
        schedule_cleanup = checkpoint.get("schedule_cleanup")
        if isinstance(schedule_cleanup, Mapping):
            metadata_updates["first_evaluation_schedule_cleanup"] = deepcopy(
                dict(schedule_cleanup)
            )
        elif checkpoint.get("schedule_cleanup_error"):
            _append_persona_reconcile_diagnostic(diagnostics, "persona_cron")
            metadata_updates["first_evaluation_schedule_cleanup"] = {
                "status": "pending",
                "registered": None,
                "terminal_reason": checkpoint["schedule_cleanup_error"],
            }
        compensation = _reconcile_persona_provisioning_compensation(
            {**metadata, **metadata_updates}
        )
        if compensation is not None:
            metadata_updates["provisioning_compensation"] = compensation
            if compensation.get("status") in {"failed", "pending"}:
                _append_persona_reconcile_diagnostic(
                    diagnostics, "provisioning_compensation"
                )
    else:
        _append_persona_reconcile_diagnostic(diagnostics, "provisioning_ledger")
        return "provisioning"

    _persist_persona_provisioning_terminal_transition(
        persona_id,
        lifecycle_state=new_state,
        metadata=metadata_updates,
    )
    raw["lifecycle_state"] = new_state
    raw["status"] = new_state
    raw.setdefault("metadata", {}).update(metadata_updates)
    raw["metadata"]["lifecycle_state"] = new_state
    return new_state


# --- _reconcile_persona_provisioning_compensation ---
def _reconcile_persona_provisioning_compensation(
    metadata: Mapping[str, Any],
) -> Optional[Dict[str, Any]]:
    """Resume fail-closed Deployment/Capital compensation from durable state."""

    tenant_id = str(metadata.get("tenant_id") or "").strip()
    idempotency_key = str(metadata.get("provisioning_idempotency_key") or "").strip()
    if not tenant_id or not idempotency_key:
        return None
    store = _persona_provisioning_store()
    record = store.get(tenant_id, idempotency_key)
    if record is None:
        return None
    coordinator = PersonaProvisioningCoordinator(
        store=store,
        transport=_PersonaOwnerHttpTransport(tenant_id=str(metadata.get("tenant_id") or "")),
        schedule_registrar=_register_persona_cron_required,
        lease_owner=f"persona-compensation:{uuid.uuid4().hex}",
        lease_seconds=max(
            30,
            int(os.getenv("PANTHEON_PERSONA_PROVISIONING_LEASE_SECONDS", "180")),
        ),
        # Compensation writes go to the same strict owners as forward
        # coordination, so it must present the same authenticated principal.
        actor_id=PERSONA_OWNER_SERVICE_ACTOR_ID,
        governance_actor_id=os.getenv(
            "PANTHEON_PERSONA_GOVERNANCE_ACTOR_ID", "pantheon-dev-paper-provisioner"
        ),
    )
    try:
        reconciled = coordinator.reconcile_failure_compensation(record)
    except Exception as exc:
        log.warning("Failed to reconcile Persona provisioning compensation: %s", exc)
        return {
            "status": "pending",
            "terminal_reason": str(exc) or exc.__class__.__name__,
        }
    return {
        "ledger_state": reconciled.state,
        "current_step": reconciled.current_step,
        **deepcopy(reconciled.compensation or {"status": "not_required"}),
    }


# --- _persona_provisioning_ledger_retired ---
def _persona_provisioning_ledger_retired(metadata: Mapping[str, Any]) -> bool:
    """True when the durable ledger says the whole release case is retired."""

    tenant_id = str(metadata.get("tenant_id") or "").strip()
    idempotency_key = str(metadata.get("provisioning_idempotency_key") or "").strip()
    if not tenant_id or not idempotency_key:
        return False
    try:
        record = _persona_provisioning_store().get(tenant_id, idempotency_key)
    except Exception as exc:
        log.warning("Failed to read Persona provisioning ledger for retirement: %s", exc)
        return False
    return record is not None and record.state == "retired"


# --- _archive_persona_required ---
def _archive_persona_required(persona_id: str) -> Optional[Dict[str, Any]]:
    """Archive the Persona through its write owner and read the status back."""

    writer = _get_active_write_owner()
    updater = getattr(writer, "update_persona", None) if writer else None
    getter = getattr(writer, "get_persona", None) if writer else None
    if not callable(updater) or not callable(getter):
        raise RuntimeError(
            f"Persona write owner unavailable for archive of {persona_id!r}; "
            "no fallback writer is permitted."
        )
    current = getter(persona_id)
    if current is None:
        return None
    if current.get("status") != "archived":
        updater(
            persona_id,
            status="archived",
            metadata={"lifecycle_state": "retired"},
        )
        current = getter(persona_id)
    return current


# --- _runtime_bindings_for_case ---
def _runtime_bindings_for_case(plan_id: str, pool_id: str) -> List[Dict[str, Any]]:
    """Read RuntimeBindings back by plan and by pool (deduplicated)."""

    client = _runtime_manager_client()
    found: Dict[str, Dict[str, Any]] = {}
    by_plan = client.list_by_plan(plan_id) if plan_id else []
    for binding in [*by_plan, *client.list_by_pool(pool_id)]:
        key = str(binding.get("binding_id") or binding.get("id") or "")
        found[key] = binding
    return list(found.values())


# --- chain paper capital entry ---
def _chain_paper_capital_coordinator(tenant_id: str) -> PersonaProvisioningCoordinator:
    """Capital-only coordinator: the BFF service principal is the owner writer."""

    return PersonaProvisioningCoordinator(
        store=_persona_provisioning_store(),
        transport=_PersonaOwnerHttpTransport(tenant_id=tenant_id),
        schedule_registrar=_register_persona_cron_required,
        lease_owner=f"chain-paper-capital:{uuid.uuid4().hex}",
        actor_id=PERSONA_OWNER_SERVICE_ACTOR_ID,
        governance_actor_id=os.getenv(
            "PANTHEON_PERSONA_GOVERNANCE_ACTOR_ID", "pantheon-dev-paper-provisioner"
        ),
        runtime_binding_reader=_runtime_bindings_for_case,
    )


def ensure_chain_paper_capital(tenant_id: str, persona_id: str, **kwargs: Any) -> Dict[str, Any]:
    return _chain_paper_capital_coordinator(tenant_id).ensure_chain_paper_capital(
        tenant_id=tenant_id, persona_id=persona_id, **kwargs
    )


def retire_chain_paper_capital(tenant_id: str, persona_id: str, **kwargs: Any) -> Dict[str, Any]:
    return _chain_paper_capital_coordinator(tenant_id).retire_chain_paper_capital(
        tenant_id=tenant_id, persona_id=persona_id, **kwargs
    )


def repair_paper_pool_risk_policy(tenant_id: str, persona_id: str, **kwargs: Any) -> Dict[str, Any]:
    return _chain_paper_capital_coordinator(tenant_id).repair_paper_pool_risk_policy(
        tenant_id=tenant_id, persona_id=persona_id, **kwargs
    )


from .trader_paper_book import (
    DEFAULT_TRADER_PAPER_STARTING_CAPITAL,
    DEFAULT_TRADER_PAPER_STARTING_CAPITAL_CURRENCY,
    TRADER_PAPER_STARTING_CAPITAL_CURRENCY_ENV_KEYS,
    TRADER_PAPER_STARTING_CAPITAL_ENV_KEYS,
    ensure_trader_paper_book,
    read_trader_paper_book,
    resolve_trader_paper_starting_capital,
    trader_paper_book_ids,
    trader_paper_book_provisioning_record,
    validate_paper_only_stage,
    validate_servant_persona_paper_ceiling,
)



# --- retire_persona_provisioning_case ---
def retire_persona_provisioning_case(
    tenant_id: str,
    persona_id: str,
    *,
    reason: str = "dev paper release case retired",
) -> Optional[Dict[str, Any]]:
    """Retire a whole release case through its provisioning coordinator.

    In-process entrypoint for the BFF-hosted retire script.  Returns the
    retirement summary, or ``None`` when no ledger exists for the Persona.
    A case that does not converge stays ``pending`` (evidence only).
    """

    store = _persona_provisioning_store()
    record = store.get_by_persona(tenant_id, persona_id)
    if record is None:
        return None
    coordinator = PersonaProvisioningCoordinator(
        store=store,
        transport=_PersonaOwnerHttpTransport(tenant_id=tenant_id),
        schedule_registrar=_register_persona_cron_required,
        lease_owner=f"persona-retire:{uuid.uuid4().hex}",
        lease_seconds=max(
            30,
            int(os.getenv("PANTHEON_PERSONA_PROVISIONING_LEASE_SECONDS", "180")),
        ),
        actor_id=PERSONA_OWNER_SERVICE_ACTOR_ID,
        governance_actor_id=os.getenv(
            "PANTHEON_PERSONA_GOVERNANCE_ACTOR_ID", "pantheon-dev-paper-provisioner"
        ),
        schedule_remover=_remove_persona_cron_required,
        runtime_binding_reader=_runtime_bindings_for_case,
        persona_archiver=_archive_persona_required,
    )
    try:
        retired = coordinator.retire_case(record, reason=reason)
    except Exception as exc:  # noqa: BLE001 - retirement is evidence, never fatal
        log.warning("Persona case retirement failed for %s: %s", persona_id, exc)
        return {
            "persona_id": persona_id,
            "state": record.state,
            "retirement": {
                "status": "pending",
                "pending_reason": str(exc) or exc.__class__.__name__,
            },
        }
    return {
        "persona_id": persona_id,
        "state": retired.state,
        "retirement": deepcopy(retired.references.get("retirement") or {}),
    }


# --- plan_persona_provisioning_case_retirement ---
# Release cases (dev-paper-release-*) keep their own BFF-hosted retire script.
RELEASE_CASE_KEY_PREFIX = "dev-paper-release-"

# Order in which PersonaProvisioningCoordinator.retire_case proves its steps.
# Read-only mirror used for the dry-run plan; a test pins it to the coordinator.
PERSONA_CASE_RETIREMENT_STEP_ORDER = (
    "first_evaluation_schedule",
    "compensation",
    "deployment_saga",
    "runtime_bindings",
    "persona_capital_binding",
    "capital_pool",
    "persona",
)


def plan_persona_provisioning_case_retirement(
    tenant_id: str, persona_id: str
) -> Optional[Dict[str, Any]]:
    """Read-only retirement plan from the provisioning record (no coordinator call).

    Returns ``None`` when the Persona has no provisioning ledger.
    """

    record = _persona_provisioning_store().get_by_persona(tenant_id, persona_id)
    if record is None or _is_trader_paper_book_ledger_row(record):
        # PAPER-TRADER-BOOK-LEGACY-BOOK-REPAIR-20261128: a trader paper book row
        # (even a retired book generation) is never the servant Persona's case.
        return None
    retirement = record.references.get("retirement")
    retirement = retirement if isinstance(retirement, Mapping) else {}
    confirmed = [
        name
        for name in PERSONA_CASE_RETIREMENT_STEP_ORDER
        if isinstance(retirement.get(name), Mapping)
    ]
    return {
        "persona_id": persona_id,
        "state": record.state,
        "release_case": str(record.idempotency_key).startswith(RELEASE_CASE_KEY_PREFIX),
        "retirement_status": retirement.get("status"),
        "planned_steps": [
            name for name in PERSONA_CASE_RETIREMENT_STEP_ORDER if name not in confirmed
        ],
        "confirmed_steps": confirmed,
    }


_PERSONA_CLEANUP_BACKOFF: Dict[Tuple[int, str], Tuple[int, float]] = {}


# --- _provisioning_readback_summary ---
def _provisioning_readback_summary(
    previous: Any,
    *,
    conditions: Mapping[str, bool],
    counts: Mapping[str, int],
    waiting_reason: str,
    diagnostics: Optional[List[str]],
) -> Optional[Dict[str, Any]]:
    """Bounded structure-only record of which readback conditions are unmet.

    Carries booleans, small counts and fixed dependency names only; never owner
    payload values.  Returns ``None`` when the previous record is still current
    so a 5s controller pass does not rewrite an unchanged Persona every time.
    """
    summary: Dict[str, Any] = {
        "unmet": sorted(name for name, ok in conditions.items() if not ok),
        "counts": {name: int(value) for name, value in counts.items()},
        "waiting_reason": str(waiting_reason or "")[:64] or None,
        "degraded_dependencies": sorted(set(diagnostics or []))[:8],
    }
    if isinstance(previous, Mapping):
        previous_shape = {key: previous.get(key) for key in summary}
        observed = _parse_rfc3339(previous.get("evaluated_at"))
        fresh = bool(
            observed is not None
            and (datetime.now(timezone.utc) - observed).total_seconds() < 60
        )
        if previous_shape == summary and fresh:
            return None
    summary["evaluated_at"] = utc_now()
    return summary


# --- _evaluate_persona_provisioning_status ---
def _evaluate_persona_provisioning_status(
    persona_id: str,
    raw: Dict[str, Any],
    *,
    all_bindings: Optional[Dict[str, Dict[str, Any]]] = None,
    all_cron_registrations: Optional[Any] = None,
    all_monitoring_sessions: Optional[List[Dict[str, Any]]] = None,
    diagnostics: Optional[List[str]] = None,
) -> str:
    eval_start_time = time.monotonic()
    lease_seconds = max(
        30.0,
        float(os.getenv("PANTHEON_PERSONA_PROVISIONING_LEASE_SECONDS", "180")),
    )
    eval_deadline = eval_start_time + max(
        0.0, lease_seconds - DEFAULT_HTTP_RESPONSE_ALLOWANCE_SECONDS
    )
    metadata = raw.get("metadata") or {}
    current_state = raw.get("lifecycle_state") or raw.get("state")
    if current_state in ("provisioning", "provisioning_failed", "paper_running") and (
        _persona_provisioning_ledger_retired(metadata)
    ):
        return "retired"
    if current_state == "provisioning_failed":
        terminal_updates: Dict[str, Any] = {}
        existing_cleanup = metadata.get("first_evaluation_schedule_cleanup")
        if not (isinstance(existing_cleanup, Mapping) and existing_cleanup.get("registered") is False):
            backoff_key = (id(_get_active_write_owner()), persona_id)
            failures, retry_at = _PERSONA_CLEANUP_BACKOFF.get(backoff_key, (0, 0.0))
            if isinstance(existing_cleanup, Mapping) and eval_start_time < retry_at:
                _append_persona_reconcile_diagnostic(diagnostics, "persona_cron")
            else:
                try:
                    schedule_cleanup = _remove_persona_cron_required(persona_id, deadline=eval_deadline)
                    _PERSONA_CLEANUP_BACKOFF.pop(backoff_key, None)
                    terminal_updates["first_evaluation_schedule_cleanup"] = schedule_cleanup
                except Exception as exc:
                    log.warning("Failed to reconcile terminal first-evaluation cleanup for %s: %s", persona_id, exc)
                    failures = failures + 1 if isinstance(existing_cleanup, Mapping) else 1
                    _PERSONA_CLEANUP_BACKOFF[backoff_key] = (
                        failures,
                        eval_start_time + min(300.0, 10.0 * (2 ** (failures - 1))),
                    )
                    terminal_updates["first_evaluation_schedule_cleanup"] = {
                        "status": "pending",
                        "registered": None,
                        "terminal_reason": str(exc) or exc.__class__.__name__,
                    }
                    _append_persona_reconcile_diagnostic(diagnostics, "persona_cron")
        existing_comp = metadata.get("provisioning_compensation")
        if not (isinstance(existing_comp, Mapping) and existing_comp.get("status") in {"completed", "not_required"}):
            compensation = _reconcile_persona_provisioning_compensation(metadata)
            if compensation is not None:
                terminal_updates["provisioning_compensation"] = compensation
        changed_updates = {
            key: value
            for key, value in terminal_updates.items()
            if metadata.get(key) != value
        }
        if changed_updates:
            _active_writer = _get_active_write_owner()
            _updater = getattr(_active_writer, "update_persona", None) if _active_writer else None
            if _updater is None:
                raise RuntimeError(
                    f"Persona write owner unavailable for terminal lifecycle update of "
                    f"{persona_id!r}; no fallback writer is permitted."
                )
            _updater(
                persona_id,
                lifecycle_state="provisioning_failed",
                metadata=changed_updates,
            )
            raw.setdefault("metadata", {}).update(changed_updates)
        return "provisioning_failed"
    if current_state not in ("provisioning", "draft", "paper_running"):
        return str(current_state or "")
    if current_state == "paper_running":
        return "paper_running"
    if current_state != "provisioning":
        return str(current_state or "")

    terminal_replay = _materialize_terminal_persona_provisioning_ledger(
        persona_id,
        raw,
        diagnostics=diagnostics,
    )
    if terminal_replay is not None:
        return terminal_replay

    # Deployment owns admission and the runtime identity.  Never infer a
    # RuntimeBinding id from the distinct PersonaCapitalBinding id.
    persona_capital_binding_id = str(
        metadata.get("persona_capital_binding_id") or metadata.get("binding_id") or ""
    ).strip()
    tenant_id = str(metadata.get("tenant_id") or "").strip()
    capital_pool_id = str(
        metadata.get("internal_paper_capital_pool_id")
        or metadata.get("legacy_paper_capital_pool_id")
        or ""
    ).strip()
    plan_id = str(metadata.get("deployment_plan_id") or "").strip()
    expected_saga_id = str(metadata.get("deployment_saga_id") or "").strip()
    binding_id = str(metadata.get("runtime_binding_id") or "").strip()
    runtime_id = str(metadata.get("runtime_id") or "").strip()
    projection: Dict[str, Any] = {}
    projection_failed = False
    if plan_id:
        try:
            candidate = _PersonaOwnerHttpTransport(tenant_id=tenant_id).get(
                "deployment", f"/api/deployment/plans/{quote(plan_id, safe='')}/projection"
            )
            projection = candidate if isinstance(candidate, dict) else {}
        except Exception as exc:
            log.warning("Failed to query Deployment projection %s for %s: %s", plan_id, persona_id, exc)
            _append_persona_reconcile_diagnostic(diagnostics, "deployment")

    projection_saga = projection.get("deployment_saga")
    projection_saga = projection_saga if isinstance(projection_saga, dict) else {}
    projected_saga_id = str(
        projection.get("deployment_saga_id") or projection_saga.get("saga_id") or ""
    ).strip()
    projected_plan_id = str(projection.get("plan_id") or "").strip()
    projection_observed = bool(
        projection
        and projected_plan_id == plan_id
        and projected_saga_id
        and (not expected_saga_id or projected_saga_id == expected_saga_id)
    )
    projection_identity_failed = bool(projection) and bool(
        (projected_plan_id and projected_plan_id != plan_id)
        or (
            projected_saga_id
            and expected_saga_id
            and projected_saga_id != expected_saga_id
        )
    )

    saga_status = str(
        projection.get("deployment_saga_status")
        or projection_saga.get("status")
        or ""
    ).strip().lower()
    saga_progress = projection.get("deployment_saga_progress")
    saga_progress = saga_progress if isinstance(saga_progress, dict) else {}
    progress_status = str(saga_progress.get("progress_status") or "").strip().lower()
    projection_complete = (
        saga_status == "completed" and progress_status == "completed"
    )
    projection_failed = saga_status in {
        "failed",
        "aborted",
        "compensating",
        "compensated",
    } or progress_status in {
        "failed",
        "blocked",
        "compensating",
    }

    # Deployment projection proves saga admission, but Runtime Manager is the
    # sole RuntimeBinding authority. Embedded projection/file snapshots never
    # satisfy lifecycle readback.
    projected_binding = projection.get("runtime_binding")
    projected_binding = projected_binding if isinstance(projected_binding, dict) else {}
    projected_binding_id = str(
        projection.get("runtime_binding_id")
        or projected_binding.get("binding_id")
        or ""
    ).strip()
    projected_runtime_id = str(
        projection.get("runtime_id") or projected_binding.get("runtime_id") or ""
    ).strip()

    binding: Optional[Dict[str, Any]] = None
    binding_ok = False
    binding_failed = False
    binding_retired = False
    waiting_reason = ""
    # Populated when the (sole) RuntimeBinding for this plan is paused with a
    # recorded market-admission pause reason, so the terminal_reason built
    # below can name the underlying cause instead of only the generic
    # "runtime_binding_failed_or_mismatched" marker.
    binding_pause_admission: Optional[Dict[str, Any]] = None
    authoritative_bindings: List[Dict[str, Any]] = []
    if plan_id:
        try:
            if all_bindings is not None:
                authoritative_bindings = [
                    value
                    for value in all_bindings.values()
                    if isinstance(value, dict)
                    and str(value.get("plan_id") or "") == plan_id
                ]
            if not any(
                str(value.get("state") or value.get("status") or "").lower()
                in {"active", "running", "ok"}
                for value in authoritative_bindings
            ):
                # The pass-wide batch is only an optimisation.  When it holds
                # no active binding for this plan (failed, stale or lagging
                # list_all), read the plan directly exactly as the operator
                # route does, so the background pass never decides on a
                # weaker readback than the route.
                client = _runtime_manager_client()
                direct_bindings = [
                    value
                    for value in client.list_by_plan(plan_id)
                    if isinstance(value, dict)
                ]
                if direct_bindings or not authoritative_bindings:
                    authoritative_bindings = direct_bindings
            active_bindings = [
                value
                for value in authoritative_bindings
                if str(value.get("state") or value.get("status") or "").lower()
                in {"active", "running", "ok"}
            ]
            if len(active_bindings) == 1:
                binding = active_bindings[0]
                authoritative_binding_id = str(
                    binding.get("binding_id") or binding.get("id") or ""
                ).strip()
                authoritative_runtime_id = str(binding.get("runtime_id") or "").strip()
                binding_metadata = binding.get("metadata")
                binding_metadata = binding_metadata if isinstance(binding_metadata, dict) else {}
                identity_matches = all((
                    bool(authoritative_binding_id),
                    authoritative_binding_id.startswith("rb-"),
                    bool(authoritative_runtime_id),
                    str(binding.get("plan_id") or "") == plan_id,
                    str(binding.get("persona_capital_binding_id") or "")
                    == persona_capital_binding_id,
                    str(binding.get("capital_pool_id") or "") == capital_pool_id,
                    str(
                        binding.get("deployment_mode")
                        or binding.get("deployment_stage")
                        or ""
                    ) == "paper",
                    str(binding_metadata.get("persona_id") or "") == persona_id,
                    str(binding_metadata.get("tenant_id") or "") == tenant_id,
                    not binding_id or binding_id == authoritative_binding_id,
                    not runtime_id or runtime_id == authoritative_runtime_id,
                    not projected_binding_id
                    or projected_binding_id == authoritative_binding_id,
                    not projected_runtime_id
                    or projected_runtime_id == authoritative_runtime_id,
                ))
                if identity_matches:
                    binding_id = authoritative_binding_id
                    runtime_id = authoritative_runtime_id
                    binding_ok = True
                else:
                    binding_failed = True
            elif len(active_bindings) > 1:
                binding_failed = True
            else:
                paused_bindings = [
                    value
                    for value in authoritative_bindings
                    if str(value.get("state") or value.get("status") or "").lower() == "paused"
                ]
                retired_bindings = [
                    value
                    for value in authoritative_bindings
                    if str(value.get("state") or value.get("status") or "").lower() == "retired"
                ]
                if retired_bindings and not paused_bindings:
                    # Retirement already reached the RuntimeBinding: the case
                    # is over, so hand it to retire_case instead of letting the
                    # provisioning timeout compensate it.
                    binding_retired = True
                elif paused_bindings:
                    # A market-input pause (market_input_*) means the market
                    # data gate has not opened yet; provisioning keeps waiting.
                    # A pause for any other reason is a failed binding.
                    if len(paused_bindings) == 1:
                        paused_metadata = paused_bindings[0].get("metadata")
                        session_admission = (
                            paused_metadata.get("session_admission")
                            if isinstance(paused_metadata, dict)
                            else None
                        )
                        if isinstance(session_admission, dict) and session_admission.get("reason_code"):
                            binding_pause_admission = session_admission
                            reason_code = str(session_admission["reason_code"]).strip()
                            if reason_code.startswith("market_input_"):
                                waiting_reason = reason_code
                    if not waiting_reason:
                        binding_failed = True
                elif binding_id and any(
                    str(value.get("binding_id") or value.get("id") or "") == binding_id
                    for value in (all_bindings or {}).values()
                    if isinstance(value, dict)
                ):
                    # The expected binding identity exists under another plan.
                    binding_failed = True
                elif any(
                    str(value.get("state") or value.get("status") or "").lower()
                    in {"failed", "stopped", "error"}
                    for value in authoritative_bindings
                ):
                    binding_failed = True
        except Exception as exc:
            log.warning(
                "Failed to query RuntimeBindings for plan %s / %s: %s",
                plan_id,
                persona_id,
                exc,
            )
            _append_persona_reconcile_diagnostic(diagnostics, "runtime_manager")

    if binding_retired:
        retire_persona_provisioning_case(
            tenant_id,
            persona_id,
            reason="runtime binding retired during provisioning readback",
        )
        return "retired"

    # Require exactly one fresh, active worker joined on the complete identity.
    monitoring_sessions: List[Dict[str, Any]] = []
    worker_identity_conflict = False
    if binding_ok and runtime_id and binding_id:

        def _join_owner_sessions(owner_sessions: List[Dict[str, Any]]) -> bool:
            conflict = False
            joined: List[Dict[str, Any]] = []
            for s in owner_sessions:
                # The paper-fleet reconciler owns worker sessions and joins
                # them to RuntimeBinding by runtime_id + binding_id.  It does
                # not duplicate Persona identity into the session.  Persona
                # identity is instead proven above from the authoritative
                # RuntimeBinding metadata.  If a future session does carry
                # persona_id, treat a conflicting value as fail-closed rather
                # than ignoring it.
                s_pid = str(s.get("persona_id") or "").strip()
                s_rtid = str(s.get("runtime_id") or "").strip()
                s_bid = str(s.get("binding_id") or s.get("runtime_binding_id") or "").strip()
                s_pool_id = str(s.get("capital_pool_id") or "").strip()
                if s_rtid == runtime_id and s_bid == binding_id:
                    if (s_pid and s_pid != persona_id) or s_pool_id != capital_pool_id:
                        conflict = True
                    else:
                        joined.append(s)
            monitoring_sessions[:] = joined
            return conflict

        def _read_owner_sessions() -> List[Dict[str, Any]]:
            try:
                return _get_active_read_store().list_authoritative_paper_runtime_monitoring_sessions()
            except Exception as exc:
                log.warning(
                    "Failed to query paper worker sessions for %s: %s",
                    persona_id,
                    exc,
                )
                _append_persona_reconcile_diagnostic(diagnostics, "paper_runtime_manager")
                return []

        if all_monitoring_sessions is not None:
            worker_identity_conflict = _join_owner_sessions(all_monitoring_sessions)
        if all_monitoring_sessions is None or not monitoring_sessions:
            # A pass-wide batch that holds no worker for this binding (failed
            # or stale) is re-read directly, as the operator route does.
            worker_identity_conflict = _join_owner_sessions(_read_owner_sessions())

    max_heartbeat_age = max(
        1,
        int(os.getenv("PANTHEON_PERSONA_HEARTBEAT_MAX_AGE_SECONDS", "90")),
    )
    now_dt = datetime.now(timezone.utc)
    live_sessions: List[Dict[str, Any]] = []
    startup_sessions: List[Dict[str, Any]] = []
    current_owner_sessions: List[Dict[str, Any]] = []
    for session in monitoring_sessions:
        status = str(session.get("status") or "").strip().lower()
        staleness = session.get("staleness")
        stale_marker = bool(
            isinstance(staleness, Mapping)
            and (
                str(staleness.get("status") or "").strip().lower() == "stale"
                or staleness.get("reason")
            )
        )
        heartbeat_at = _parse_rfc3339(session.get("last_heartbeat_at"))
        fresh = bool(
            heartbeat_at is not None
            and 0 <= (now_dt - heartbeat_at).total_seconds() <= max_heartbeat_age
        )
        session_id = str(session.get("session_id") or session.get("id") or "").strip()
        current_owner = (
            session_id
            and session.get("active") is not False
            and session.get("ended_at") in (None, "")
            and status not in {"failed", "ended", "error", "stale"}
            and not stale_marker
        )
        if current_owner:
            current_owner_sessions.append(session)
        startup_status = status in {
            "accepted",
            "initializing",
            "pending",
            "queued",
            "starting",
        }
        if (
            current_owner
            and (status == "running" or startup_status)
            and session.get("last_heartbeat_at") in (None, "")
        ):
            startup_sessions.append(session)
        if (
            session_id
            and status == "running"
            and session.get("active") is not False
            and session.get("ended_at") in (None, "")
            and fresh
            and not stale_marker
        ):
            live_sessions.append(session)
    heartbeat_ok = len(live_sessions) == 1
    # Historical ended/stale sessions are expected after worker replacement.
    # They cannot poison one unique fresh owner session.  No fresh successor
    # or multiple current workers is fail-closed once an owner record exists.
    # One exact running owner may briefly precede its first heartbeat; keep
    # that startup race pending and let the provisioning timeout decide if the
    # worker never becomes authoritative.
    startup_pending = (
        len(startup_sessions) == 1 and len(current_owner_sessions) == 1
    )
    heartbeat_failed = worker_identity_conflict or (
        bool(monitoring_sessions) and not heartbeat_ok and not startup_pending
    )

    # The schedule authority must contain the exact first-evaluation workflow.
    cron_ok = False
    authoritative_schedule_readback: Optional[Dict[str, Any]] = None
    try:
        schedule_discovered = (
            all_cron_registrations is None
            or isinstance(all_cron_registrations, list)
            or (persona_id, _PERSONA_FIRST_EVALUATION_WORKFLOW_ID) in all_cron_registrations
        )
        if schedule_discovered and (
            projection_observed and projection_complete and binding_ok
            and runtime_id and binding_id and capital_pool_id and persona_capital_binding_id
        ):
            authoritative = None
            if isinstance(all_cron_registrations, list):
                from services.control_plane.cron.persona_cron_registrar import PersonaCronRegistrar
                reg = PersonaCronRegistrar()
                job = reg.get_first_evaluation_registration(
                    persona_id, runtime_id=runtime_id, runtime_binding_id=binding_id,
                    capital_pool_id=capital_pool_id, persona_capital_binding_id=persona_capital_binding_id,
                    jobs=all_cron_registrations,
                )
                if job is not None:
                    authoritative = _build_schedule_readback(
                        reg, persona_id, job, runtime_id, binding_id, capital_pool_id, persona_capital_binding_id
                    )
            if authoritative is None:
                schedule_receipt = _register_persona_cron_required(
                    persona_id, capital_pool_id, persona_capital_binding_id,
                    runtime_id=runtime_id, runtime_binding_id=binding_id, deadline=eval_deadline,
                )
                authoritative = schedule_receipt.get("authoritative_readback")
            if True:
                cron_ok = bool(
                    isinstance(authoritative, dict)
                    and authoritative.get("registered") is True
                    and authoritative.get("persona_id") == persona_id
                    and authoritative.get("workflow_id")
                    == _PERSONA_FIRST_EVALUATION_WORKFLOW_ID
                    and authoritative.get("runtime_id") == runtime_id
                    and authoritative.get("runtime_binding_id") == binding_id
                    and authoritative.get("capital_pool_id") == capital_pool_id
                    and authoritative.get("persona_capital_binding_id")
                    == persona_capital_binding_id
                    and isinstance(authoritative.get("job_id"), str)
                    and bool(authoritative["job_id"].strip())
                    and authoritative.get("request_id")
                    == (
                        f"persona-provisioning:{persona_id}:"
                        f"{_PERSONA_FIRST_EVALUATION_WORKFLOW_ID}"
                    )
                )
                if cron_ok:
                    authoritative_schedule_readback = deepcopy(authoritative)
    except Exception as exc:
        log.warning("Failed to query first-evaluation schedule for %s: %s", persona_id, exc)
        _append_persona_reconcile_diagnostic(diagnostics, "persona_cron")

    # A timed-out attempt is terminal even if stale evidence happens to appear
    # later; recovery must be an explicit retry that acquires the durable lease.
    # Measure from the later of provisioning_readback_started_at and the
    # authoritative RuntimeBinding's session_admission.resumed_at so a long
    # market_input_* pause does not immediately time out on the first readback
    # after resume before the restarted worker sends its first heartbeat.
    is_timeout = False
    readback_started_at = metadata.get("provisioning_readback_started_at")
    if readback_started_at and not waiting_reason:
        try:
            started_at_dt = _parse_rfc3339(readback_started_at)
            if (
                started_at_dt is not None
                and binding_ok
                and isinstance(binding, Mapping)
            ):
                binding_meta = binding.get("metadata")
                session_admission = (
                    binding_meta.get("session_admission")
                    if isinstance(binding_meta, Mapping)
                    else None
                )
                resumed_at_dt = (
                    _parse_rfc3339(session_admission.get("resumed_at"))
                    if isinstance(session_admission, Mapping)
                    else None
                )
                if (
                    resumed_at_dt is not None
                    and resumed_at_dt.tzinfo is not None
                    and resumed_at_dt > started_at_dt
                ):
                    started_at_dt = resumed_at_dt
            timeout_seconds = max(
                1,
                int(os.getenv("PANTHEON_PERSONA_PROVISIONING_TIMEOUT_SECONDS", "600")),
            )
            is_timeout = bool(
                started_at_dt is not None
                and (now_dt - started_at_dt).total_seconds() > timeout_seconds
            )
        except (TypeError, ValueError):
            is_timeout = False

    if (
        projection_failed
        or projection_identity_failed
        or binding_failed
        or heartbeat_failed
        or is_timeout
    ):
        new_state = "provisioning_failed"
    elif (
        projection_observed
        and projection_complete
        and binding_ok
        and heartbeat_ok
        and cron_ok
    ):
        new_state = "paper_running"
    else:
        new_state = "provisioning"

    metadata_updates: Dict[str, Any] = {}
    if new_state == "provisioning":
        summary = _provisioning_readback_summary(
            metadata.get("provisioning_readback_summary"),
            conditions={
                "deployment_projection": projection_observed and projection_complete,
                "runtime_binding": binding_ok,
                "paper_worker_heartbeat": heartbeat_ok,
                "first_evaluation_schedule": cron_ok,
            },
            counts={
                "authoritative_bindings": len(authoritative_bindings),
                "worker_sessions": len(monitoring_sessions),
                "live_worker_sessions": len(live_sessions),
            },
            waiting_reason=waiting_reason,
            diagnostics=diagnostics,
        )
        if summary is not None:
            metadata_updates["provisioning_readback_summary"] = summary
    if binding_ok and binding_id:
        metadata_updates["runtime_binding_id"] = binding_id
    if binding_ok and runtime_id:
        metadata_updates["runtime_id"] = runtime_id
    if new_state == "provisioning_failed":
        failure_reasons = []
        if projection_failed:
            failure_reasons.append("deployment_saga_failed")
        if projection_identity_failed:
            failure_reasons.append("deployment_projection_identity_mismatched")
        if binding_failed:
            failure_reasons.append("runtime_binding_failed_or_mismatched")
            if isinstance(binding_pause_admission, dict):
                pause_reason_code = str(binding_pause_admission.get("reason_code") or "").strip()
                if pause_reason_code:
                    pause_detail_parts = [
                        f"{key}={binding_pause_admission[key]}"
                        for key in ("source_snapshot_id", "source_event_time", "max_age_seconds")
                        if binding_pause_admission.get(key) not in (None, "")
                    ]
                    pause_detail = ",".join(pause_detail_parts)
                    failure_reasons.append(
                        f"{pause_reason_code}:{pause_detail}" if pause_detail else pause_reason_code
                    )
        if heartbeat_failed:
            failure_reasons.append("paper_worker_failed_stale_or_duplicated")
        if is_timeout:
            failure_reasons.append("provisioning_timeout")
        metadata_updates["provisioning_failure_reason"] = ",".join(failure_reasons)
    elif new_state == "paper_running":
        metadata_updates["paper_runtime_state"] = "running"
        metadata_updates.pop("provisioning_failure_reason", None)
    if new_state == "provisioning" and waiting_reason:
        if metadata.get("provisioning_waiting_reason") != waiting_reason:
            metadata_updates["provisioning_waiting_reason"] = waiting_reason
    elif metadata.get("provisioning_waiting_reason") is not None:
        metadata_updates["provisioning_waiting_reason"] = None

    # The durable ledger is the release barrier for terminal Persona state.
    # If its lease is busy or storage is unavailable, leave the Persona in
    # provisioning so a later controller pass can recover with RPO=0.
    if new_state in {"paper_running", "provisioning_failed"}:
        authoritative_readback: Optional[Dict[str, Any]] = None
        if new_state == "paper_running":
            if (
                not isinstance(binding, Mapping)
                or len(live_sessions) != 1
                or authoritative_schedule_readback is None
            ):
                return "provisioning"
            authoritative_readback = {
                "observed_at": utc_now(),
                "deployment": {
                    "plan_id": plan_id,
                    "saga_id": projected_saga_id,
                    "saga_status": saga_status,
                    "progress_status": progress_status,
                },
                "runtime_binding": deepcopy(dict(binding)),
                "paper_worker": deepcopy(live_sessions[0]),
                "first_evaluation_schedule": deepcopy(
                    authoritative_schedule_readback
                ),
            }
        terminal_checkpoint = _checkpoint_persona_provisioning_readback(
            persona_id=persona_id,
            metadata={**metadata, **metadata_updates},
            state=new_state,
            runtime_binding_id=binding_id,
            runtime_id=runtime_id,
            authoritative_readback=authoritative_readback,
            failure_reason=metadata_updates.get("provisioning_failure_reason"),
        )
        ledger_state = terminal_checkpoint.get("ledger_state")
        if terminal_checkpoint.get("terminal_replay"):
            # The ledger release is the durable lifecycle decision.  A crash
            # between that release and Persona projection must recover the
            # earlier terminal state, never remain stuck in provisioning or
            # reverse the decision from newer observations.
            if ledger_state == "succeeded":
                durable_references = terminal_checkpoint.get("references")
                durable_references = (
                    durable_references
                    if isinstance(durable_references, Mapping)
                    else {}
                )
                durable_readback = durable_references.get("authoritative_readback")
                durable_result = terminal_checkpoint.get("result")
                if (
                    not isinstance(durable_readback, Mapping)
                    or not isinstance(durable_result, Mapping)
                    or durable_result.get("paper_running") is not True
                    or durable_result.get("status") != "paper_running"
                ):
                    return "provisioning"
                binding_id = str(
                    durable_references.get("runtime_binding_id") or ""
                ).strip()
                runtime_id = str(
                    durable_references.get("runtime_id") or ""
                ).strip()
                if not binding_id or not runtime_id:
                    return "provisioning"
                new_state = "paper_running"
                metadata_updates["paper_runtime_state"] = "running"
                metadata_updates["runtime_binding_id"] = binding_id
                metadata_updates["runtime_id"] = runtime_id
                metadata_updates["provisioning_authoritative_readback"] = deepcopy(
                    dict(durable_readback)
                )
                metadata_updates.pop("provisioning_failure_reason", None)
            elif ledger_state in {"failed", "compensated"}:
                new_state = "provisioning_failed"
                metadata_updates["provisioning_failure_reason"] = (
                    terminal_checkpoint.get("failure_reason")
                    or "durable_ledger_terminal_failure"
                )
        elif not terminal_checkpoint.get("committed"):
            return "provisioning"
        if new_state == "paper_running":
            durable_references = terminal_checkpoint.get("references")
            durable_readback = (
                durable_references.get("authoritative_readback")
                if isinstance(durable_references, Mapping)
                else None
            )
            if not isinstance(durable_readback, Mapping):
                return "provisioning"
            metadata_updates["provisioning_authoritative_readback"] = deepcopy(
                dict(durable_readback)
            )
        schedule_cleanup = terminal_checkpoint.get("schedule_cleanup")
        if isinstance(schedule_cleanup, Mapping):
            metadata_updates["first_evaluation_schedule_cleanup"] = deepcopy(
                dict(schedule_cleanup)
            )
        elif terminal_checkpoint.get("schedule_cleanup_error"):
            _append_persona_reconcile_diagnostic(diagnostics, "persona_cron")
            metadata_updates["first_evaluation_schedule_cleanup"] = {
                "status": "pending",
                "registered": None,
                "terminal_reason": terminal_checkpoint["schedule_cleanup_error"],
            }
        if new_state == "provisioning_failed":
            compensation = _reconcile_persona_provisioning_compensation(
                {**metadata, **metadata_updates}
            )
            if compensation is not None:
                metadata_updates["provisioning_compensation"] = compensation
                if compensation.get("status") in {"failed", "pending"}:
                    _append_persona_reconcile_diagnostic(
                        diagnostics, "provisioning_compensation"
                    )

    if new_state != current_state or metadata_updates:
        _active_writer = _get_active_write_owner()
        _updater = getattr(_active_writer, "update_persona", None) if _active_writer else None
        if _updater is None:
            raise RuntimeError(
                f"Persona write owner unavailable for lifecycle update of {persona_id!r}; "
                "no fallback writer is permitted."
            )
        _updater(
            persona_id,
            lifecycle_state=new_state,
            metadata=metadata_updates,
        )
        raw["lifecycle_state"] = new_state
        raw["status"] = new_state
        raw.setdefault("metadata", {}).update(metadata_updates)
        raw["metadata"]["lifecycle_state"] = new_state

    return new_state


def _clone_json_value(value: Any) -> Any:
    """Fast recursive clone for JSON-compatible containers with immutable leaves."""
    if isinstance(value, dict):
        return {k: _clone_json_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clone_json_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_clone_json_value(item) for item in value)
    return value


def _project_recorded_success_rate(*candidates: Any) -> Optional[float]:
    for raw_value in candidates:
        if raw_value is None or raw_value == "" or isinstance(raw_value, bool):
            continue
        try:
            numeric = float(raw_value)
        except (TypeError, ValueError):
            continue
        if numeric == 0.0:
            continue
        return numeric
    return None


# --- _project_persona_dto ---
def _project_persona_dto(
    raw: Dict[str, Any],
    *,
    overlay: Optional[Dict[str, Any]] = None,
    routed_strategies: Optional[int] = None,
    all_bindings: Optional[Dict[str, Dict[str, Any]]] = None,
    all_cron_registrations: Optional[Set[Tuple[str, str]]] = None,
    evaluate_provisioning: bool = False,
    thin_source_health: bool = False,
) -> Dict[str, Any]:
    """Project canonical persona data into execute-plans Persona DTO.

    ``thin_source_health=True`` is for list rows: it resolves source health via
    the thin overlay (scalar status only) and skips re-copying the overlay
    result, which is already a fresh independent copy.
    """
    persona_id = str(raw.get("persona_id") or raw.get("id") or "")
    if persona_id and evaluate_provisioning:
        _evaluate_persona_provisioning_status(
            persona_id,
            raw,
            all_bindings=all_bindings,
            all_cron_registrations=all_cron_registrations,
        )
    metadata = dict(raw.get("metadata") or {}) if isinstance(raw.get("metadata"), dict) else {}
    archetype = str(
        metadata.get("archetype")
        or raw.get("archetype")
        or raw.get("strategy_family")
        or raw.get("mandate")
        or "generalist"
    )
    capital_mode = str(
        metadata.get("capital_mode")
        or metadata.get("capitalMode")
        or metadata.get("deployment_stage")
        or metadata.get("deploymentStage")
        or ""
    ).strip().lower()
    if capital_mode not in {"paper", "canary", "live"}:
        capital_mode = ""
    metadata_paper_ledger = (
        metadata.get("paper_ledger")
        if isinstance(metadata.get("paper_ledger"), dict)
        else {}
    )
    paper_ledger_id = (
        str(
            metadata.get("paper_ledger_id")
            or metadata.get("paperLedgerId")
            or metadata_paper_ledger.get("id")
            or ""
        ).strip()
        or (f"paper-ledger-{persona_id}" if capital_mode == "paper" and persona_id else None)
    )
    paper_ledger = None
    if paper_ledger_id:
        paper_ledger = dict(metadata_paper_ledger)
        paper_ledger.update({
            "id": paper_ledger_id,
            "mode": paper_ledger.get("mode") or "paper",
            "persona_id": paper_ledger.get("persona_id") or persona_id,
            "is_isolated": bool(paper_ledger.get("is_isolated", True)),
            "isolated": bool(paper_ledger.get("isolated", True)),
        })
    legacy_paper_capital_pool_id = None
    if capital_mode == "paper":
        legacy_paper_capital_pool_id = (
            metadata.get("legacy_paper_capital_pool_id")
            or metadata.get("capital_pool_id")
        )
    capital_pool_id = None if capital_mode == "paper" else metadata.get("capital_pool_id")
    projected_state = _persona_record_projected_state(raw)
    dto: Dict[str, Any] = {
        "id": persona_id,
        "name": raw.get("name") or persona_id,
        "owner": metadata.get("owner") or raw.get("owner") or "pantheon-bff",
        "tenantId": metadata.get("tenant_id"),
        "updatedAt": raw.get("updated_at") or raw.get("created_at") or utc_now(),
        "state": projected_state,
        "listScope": _fleet_cls.classify_persona_list_scope(raw, projected_state=projected_state),
        "risk": _normalize_risk_level(metadata.get("risk_level")),
        "archetype": archetype,
        "routedStrategies": int(routed_strategies if routed_strategies is not None else 0),
        "successRate": _project_recorded_success_rate(
            metadata.get("success_rate"),
            metadata.get("successRate"),
            raw.get("success_rate"),
            raw.get("successRate"),
        ),
        "labelKey": f"persona.{persona_id}" if persona_id else None,
        "lifecycleStatus": str(raw.get("lifecycle_state") or ""),
        "ownerLifecycleState": _persona_owner_lifecycle_state(raw),
        "provisioningLifecycleState": _persona_provisioning_lifecycle_state(raw),
        "dataScope": metadata.get("data_scope"),
        "marketScope": list(metadata.get("market_scope") or []),
        "assetClasses": list(metadata.get("asset_classes") or []),
        "paperLedgerId": paper_ledger_id,
        "paperLedger": paper_ledger,
        "legacyPaperCapitalPoolId": legacy_paper_capital_pool_id,
        "capitalPoolId": capital_pool_id,
        "capitalMode": metadata.get("capital_mode") or capital_mode or None,
        "runtimeId": metadata.get("runtime_id") or metadata.get("runtime_binding_id"),
        "runtimeBindingId": metadata.get("runtime_binding_id"),
        "deploymentPlanId": metadata.get("deployment_plan_id"),
        "deploymentStage": metadata.get("deployment_stage"),
        "oodaStage": metadata.get("ooda_stage"),
        "currentWork": metadata.get("current_work"),
        "governanceRequired": bool(metadata.get("governance_required", True)),
        "recommendedGovernanceAction": metadata.get("recommended_governance_action"),
        "riskFlags": list(metadata.get("risk_flags") or []),
        # Real persona identity + trading-character traits (drive the OpenClaw SOUL
        # and let the FE display/edit them).
        "mandate": raw.get("mandate") or "",
        "strategyFamily": raw.get("strategy_family") or "",
        "traits": metadata.get("traits") if isinstance(metadata.get("traits"), dict) else {},
    }
    if dto.get("capitalPoolId") is None:
        dto.pop("capitalPoolId", None)
    if not dto.get("paperLedgerId"):
        dto.pop("paperLedgerId", None)
        dto.pop("paperLedger", None)
    if not dto.get("legacyPaperCapitalPoolId"):
        dto.pop("legacyPaperCapitalPoolId", None)
    for optional_runtime_field in ("runtimeId", "runtimeBindingId"):
        if not dto.get(optional_runtime_field):
            dto.pop(optional_runtime_field, None)
    required_data_sources = (
        raw.get("required_data_sources")
        if isinstance(raw.get("required_data_sources"), list)
        else []
    )
    overlay_owned_keys: Set[str] = set()
    if isinstance(metadata.get("data_source_status"), dict) or isinstance(metadata.get("data_sources"), list) or required_data_sources:
        data_source_status, data_sources, source_health_bindings = _overlay_source_health_truth(
            metadata.get("data_source_status") if isinstance(metadata.get("data_source_status"), dict) else {},
            metadata.get("data_sources") if isinstance(metadata.get("data_sources"), list) else [],
            required_data_sources=required_data_sources,
            thin=thin_source_health,
        )
        overlay_owned_keys = {"data_source_status", "data_sources", "source_health_bindings"}
        metadata["data_source_status"] = data_source_status
        metadata["data_sources"] = data_sources
        metadata["source_health_bindings"] = source_health_bindings

    for source_key, dto_key in (
        ("data_source_status", "dataSourceStatus"),
        ("data_sources", "dataSources"),
        ("data_source_refs", "dataSourceRefs"),
        ("source_health_bindings", "sourceHealthBindings"),
        ("research_status", "researchStatus"),
        ("research_refs", "researchRefs"),
        ("current_research_projects", "currentResearchProjects"),
        ("risk_policy_resolution", "riskPolicyResolution"),
        ("risk_policy_owner_decision_request", "riskPolicyOwnerDecisionRequest"),
        ("provisioning_waiting_reason", "provisioningWaitingReason"),
    ):
        value = metadata.get(source_key)
        if value is not None:
            # Overlay outputs are fresh copies already.
            dto[dto_key] = value if source_key in overlay_owned_keys else _clone_json_value(value)
    if required_data_sources:
        dto["requiredDataSources"] = _clone_json_value(required_data_sources)
    performance = metadata.get("performance") if isinstance(metadata.get("performance"), dict) else {}
    if performance:
        dto["metrics"] = _clone_json_value(performance)
    if overlay:
        for k, v in overlay.items():
            if v is not None or k == "successRate":
                dto[k] = v
    return dto


# --- _strategy_routed_persona_count ---
def _strategy_routed_persona_count(strategy_id: str) -> int:
    detail = _get_active_read_store().get_strategy_spec_detail(strategy_id, version_selector="current")
    if not detail:
        return 0
    persona_ids = detail.get("persona_ids") or []
    if not isinstance(persona_ids, list):
        return 0
    return len([p for p in persona_ids if str(p).strip()])


# --- _routed_strategies_for_persona ---
def _routed_strategies_for_persona(persona_id: str) -> int:
    clean_id = str(persona_id or "").strip()
    if not clean_id:
        return 0
    store = _get_active_read_store()
    rks = getattr(store, "research_knowledge_source", None)
    if (
        getattr(type(store), "list_strategy_specs", None) is ReadSurfacePorts.list_strategy_specs
        and "list_strategy_specs" not in getattr(store, "__dict__", {})
        and "list_strategy_specs" not in getattr(rks, "__dict__", {})
        and "_fetch_canonical_strategy_specs" not in getattr(rks, "__dict__", {})
    ):
        return int(_routed_strategy_counts_by_persona().get(clean_id, 0))
    items = store.list_strategy_specs(persona_id=clean_id) or []
    return len(items)


def _routed_strategy_counts_by_persona() -> Dict[str, int]:
    """Per-persona routed-strategy counts from the current-version binding read.

    Shared per request (value or failure). The fleet list only needs the count,
    so it avoids the per-version normalization of the full strategy list.
    """
    store = _get_active_read_store()
    return dict(
        cached_owner_call(
            ("persona_routed_strategy_counts", id(store), selected_tenant.get()),
            store.count_strategy_persona_bindings,
        )
    )


# --- _persona_fleet_prefetch_independent_reads ---
_PERSONA_FLEET_READ_EXECUTOR = ThreadPoolExecutor(
    max_workers=12,
    thread_name_prefix="bff-persona-fleet-read",
)


def _fleet_persona_directory(read_store: Optional[Any] = None) -> List[Dict[str, Any]]:
    """Fleet persona-directory read, shared per request (value or failure) with its prefetch."""
    store = _get_active_read_store(explicit=read_store)
    if store is None:
        return []
    return list(
        shared_persona_directory_list(store, lambda: store.list_personas()) or []
    )


def _fleet_capital_bindings(
    read_store: Optional[Any] = None,
    *,
    include_market_persona_defaults: bool = False,
) -> List[Dict[str, Any]]:
    """Fleet capital-binding read, shared per request (value or failure) with its prefetch."""
    store = _get_active_read_store(explicit=read_store)
    return list(
        cached_owner_call(
            ("persona_fleet_capital_bindings", id(store), selected_tenant.get()),
            lambda: list(
                (
                    store.list_bindings(include_market_persona_defaults=True)
                    if include_market_persona_defaults
                    else store.list_bindings()
                )
                or []
            ),
        )
    )


def _fleet_runtime_bindings(
    read_store: Optional[Any] = None,
    *,
    include_market_persona_defaults: bool = False,
) -> List[Dict[str, Any]]:
    """Fleet runtime-binding read, shared per request (value or failure) with its prefetch."""
    store = _get_active_read_store(explicit=read_store)
    return list(
        cached_owner_call(
            ("persona_fleet_runtime_bindings", id(store), selected_tenant.get()),
            lambda: list(
                (
                    store.list_runtime_bindings(include_market_persona_defaults=True)
                    if include_market_persona_defaults
                    else store.list_runtime_bindings()
                )
                or []
            ),
        )
    )


def _fleet_telemetry_summaries(read_store: Optional[Any] = None) -> List[Dict[str, Any]]:
    """Fleet telemetry-summary read, shared per request (value or failure) with its prefetch."""
    store = _get_active_read_store(explicit=read_store)
    return list(
        cached_owner_call(
            ("persona_fleet_telemetry_summaries", id(store), selected_tenant.get()),
            lambda: list(store.list_telemetry_summaries() or []),
        )
    )


def _fleet_persona_league_with_defaults() -> List[Dict[str, Any]]:
    """Fleet league-with-market-defaults read, shared per request (value or failure)."""
    store = _get_active_read_store()
    return list(
        cached_owner_call(
            ("persona_fleet_league_defaults", id(store), selected_tenant.get()),
            lambda: list(store.list_persona_league(include_market_persona_defaults=True)),
        )
    )


def _fleet_capital_pools_with_defaults() -> List[Dict[str, Any]]:
    """Fleet capital-pool-with-market-defaults read, shared per request (value or failure)."""
    store = _get_active_read_store()
    return list(
        cached_owner_call(
            ("persona_fleet_capital_pools_defaults", id(store), selected_tenant.get()),
            lambda: list(store.list_capital_pools(include_market_persona_defaults=True)),
        )
    )


def _fleet_incidents() -> List[Dict[str, Any]]:
    """Fleet incident read, shared per request (value or failure) with its prefetch."""
    store = _get_active_read_store()
    return cached_owner_call(
        ("persona_fleet_incidents", id(store), selected_tenant.get()),
        store.list_incidents,
    )


def _fleet_evolution_decisions() -> List[Dict[str, Any]]:
    """Fleet evolution-decision read, shared per request (value or failure) with its prefetch."""
    store = _get_active_read_store()
    return list(
        cached_owner_call(
            ("persona_fleet_evolution_decisions", id(store), selected_tenant.get()),
            lambda: list(store.list_evolution_decisions() or []),
        )
    )


def _persona_fleet_prefetch_independent_reads(tenant_id: Optional[str] = None) -> List[Any]:
    """Start the fleet's slow, independent network owner reads together.

    Measured on the deployed path the strategy-spec registry read (~3.4s) and
    the first source-ingest registry read (~0.9s) ran back to back on the
    request thread. The strategy read is request-cached and the source truth is
    TTL-cached on the service, so the sequential code below keeps its call sites
    and finds the value (or the cached failure) already read. Each prefetch runs
    in a copy of the caller context (tenant, authorization, deadline).
    """
    service = _current_persona_service.get()
    if service is None:
        return []
    clean_tenant = str(tenant_id or "").strip()
    return [
        submit_owner_read(
            _PERSONA_FLEET_READ_EXECUTOR,
            _fleet_persona_directory,
            warm_key="persona_fleet_persona_directory",
        ),
        submit_owner_read(
            _PERSONA_FLEET_READ_EXECUTOR,
            _fleet_capital_bindings,
            warm_key="persona_fleet_capital_bindings",
        ),
        submit_owner_read(
            _PERSONA_FLEET_READ_EXECUTOR,
            _fleet_runtime_bindings,
            warm_key="persona_fleet_runtime_bindings",
        ),
        submit_owner_read(
            _PERSONA_FLEET_READ_EXECUTOR,
            _fleet_telemetry_summaries,
            warm_key="persona_fleet_telemetry_summaries",
        ),
        submit_owner_read(
            _PERSONA_FLEET_READ_EXECUTOR,
            _routed_strategy_counts_by_persona,
            warm_key="persona_fleet_strategy_specs",
        ),
        submit_owner_read(
            _PERSONA_FLEET_READ_EXECUTOR,
            service._source_ingest_truth_by_connector,
            warm_key="persona_fleet_source_truth",
        ),
        submit_owner_read(
            _PERSONA_FLEET_READ_EXECUTOR,
            _fleet_incidents,
            warm_key="persona_fleet_incidents",
        ),
        submit_owner_read(
            _PERSONA_FLEET_READ_EXECUTOR,
            _fleet_evolution_decisions,
            warm_key="persona_fleet_evolution_decisions",
        ),
    ]


# --- _persona_provisioning_records_shared ---
def _persona_provisioning_records_shared(store: Any, clean_tenant: str) -> List[Any]:
    """Durable provisioning ledger read, shared per request (value or failure)."""
    # Directory inputs include risk provenance/policy metadata. Postgres
    # selects only projection inputs in SQL and validates its cross-request
    # cache on this call; request sharing adds no time-based staleness.
    return cached_owner_call(
        ("persona_provisioning_records", "directory", id(store), clean_tenant),
        lambda: _persona_provisioning_records_directory(store, clean_tenant),
    )


def _persona_provisioning_records_directory(store: Any, clean_tenant: str) -> List[Any]:
    read_directory = getattr(store, "list_for_directory", None)
    if callable(read_directory):
        return list(read_directory(clean_tenant or None))
    read_prov = store.list_by_tenant if clean_tenant else store.list_all
    return list(read_prov(*((clean_tenant,) if clean_tenant else ())))


def _is_trader_paper_book_ledger_row(record: Any) -> bool:
    """A trader servant paper book's ledger row is not a Persona provisioning projection."""
    from .trader_paper_book import is_trader_paper_book_ledger_record

    return is_trader_paper_book_ledger_record(record)


# --- _list_persona_records ---
def _list_persona_records(
    tenant_id: Optional[str] = None,
    *,
    read_store: Optional[Any] = None,
    reuse_request_read: bool = False,
    _shared_merge_inner: bool = False,
) -> List[Dict[str, Any]]:
    """Combine canonical personas with durable store and overlay records created via /bff.

    ``read_store`` is an explicit override for callers outside an active
    ``PersonaService`` request context (composition-root callers holding
    their own live read-store reference); it takes precedence over both the
    context-bound service and the module-level fallback.
    """
    active_store = _get_active_read_store(explicit=read_store)
    clean_tenant = str(tenant_id or "").strip()
    store = _persona_provisioning_store()
    if reuse_request_read and not _shared_merge_inner:
        merged_records = cached_owner_call(
            ("persona_records_merged", id(active_store), id(store), clean_tenant),
            lambda: _list_persona_records(
                clean_tenant,
                read_store=read_store,
                reuse_request_read=True,
                _shared_merge_inner=True,
            ),
        )
        return [dict(raw) for raw in merged_records]
    if reuse_request_read and active_store is not None:
        # Read-only fleet callers share one directory copy per request; each
        # record is still shallow-copied below, never handed out as-is.
        items = _fleet_persona_directory(active_store)
    elif active_store is not None and hasattr(active_store, "list_personas"):
        items = list(active_store.list_personas() or [])
    elif active_store is not None:
        items = list(active_store.list_personas() or [])
    else:
        items = []
    records_by_id: Dict[str, Dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("id") or item.get("persona_id") or "").strip()
        if pid:
            records_by_id[pid] = dict(item)
    try:
        if reuse_request_read:
            # Read-only callers sharing one request read the durable ledger
            # once; a failure is cached too, so every caller sees it.
            prov_records = _persona_provisioning_records_shared(store, clean_tenant)
        else:
            prov_records = _persona_provisioning_records_directory(store, clean_tenant)
    except Exception as exc:
        log.warning("Persona provisioning store list failed for dependency %s", "persona_provisioning_store")
        raise _bff_error(
            503,
            ErrorCode.DEPENDENCY_UNAVAILABLE,
            "Persona durable readback is unavailable",
            "Authoritative provisioning store is unreachable or degraded",
            precondition_failed="persona_provisioning_store",
            suggestion="Inspect persona provisioning persistence health before retrying",
        ) from exc

    for record in prov_records:
        if _is_trader_paper_book_ledger_row(record):
            # PAPER-TRADER-BOOK-LEGACY-BOOK-REPAIR-20261128: the book's authority
            # lease row shares the servant persona_id but never relabels it.
            continue
        try:
            persona_proj, _ = _persona_record_for_provisioning(
                record,
                payload=record.request_payload,
                owner=str(record.request_payload.get("requested_by") or "pantheon-bff"),
                existing=records_by_id.get(record.persona_id),
                read_store=read_store,
            )
        except ProvisioningConflict:
            # A ledger row cannot relabel a different canonical owner record.
            log.warning("Skipping Persona provisioning projection with conflicting owner scope")
            continue
        # This scoped projection retains canonical fields and overlays current
        # ledger metadata, including pending/failed progress after a reload.
        records_by_id[record.persona_id] = persona_proj

    result = list(records_by_id.values())
    if clean_tenant:
        # Registry provenance is not tenant ownership.  A tenant-scoped
        # read admits only an explicit matching owner tenant; tenantless
        # registry rows are catalog or malformed data and fail closed.
        result = [
            raw
            for raw in result
            if _persona_record_tenant_id(raw) == clean_tenant
        ]
    result.sort(
        key=lambda raw: (
            str(raw.get("created_at") or raw.get("updated_at") or ""),
            str(raw.get("persona_id") or raw.get("id") or ""),
        )
    )
    return result


_DEFAULT_LIST_PERSONA_RECORDS = _list_persona_records


# --- _get_persona_record_for_detail ---
def _get_persona_record_for_detail(
    persona_id: str,
    tenant_id: Optional[str] = None,
    *,
    read_store: Optional[Any] = None,
    fallback_owner: str = "pantheon-bff",
) -> Optional[Dict[str, Any]]:
    """Bounded single-persona read for detail routes without projecting the full directory."""
    clean_id = str(persona_id or "").strip()
    if not clean_id:
        return None
    active_store = _get_active_read_store(explicit=read_store)
    clean_tenant = str(tenant_id or "").strip()
    raw: Optional[Dict[str, Any]] = None
    if active_store is not None:
        pcr = getattr(active_store, "persona_capital_runtime", None)
        pcr_persona = getattr(pcr, "persona", None)
        has_list_override = (
            "list_personas" in getattr(active_store, "__dict__", {})
            or "list_personas" in getattr(pcr, "__dict__", {})
            or "list_personas" in getattr(pcr_persona, "__dict__", {})
        )
        if hasattr(active_store, "get_persona") and not has_list_override:
            item = active_store.get_persona(clean_id)
            if isinstance(item, dict):
                raw = dict(item)
        elif hasattr(active_store, "list_personas"):
            for item in active_store.list_personas() or []:
                if not isinstance(item, dict):
                    continue
                pid = str(item.get("id") or item.get("persona_id") or "").strip()
                if pid == clean_id:
                    raw = dict(item)
                    break

    store = _persona_provisioning_store()
    prov_record = None
    try:
        if hasattr(store, "get_by_persona"):
            prov_record = store.get_by_persona(clean_tenant, clean_id)
        else:
            read_prov = store.list_by_tenant if clean_tenant else store.list_all
            for rec in read_prov(*((clean_tenant,) if clean_tenant else ())):
                if getattr(rec, "persona_id", None) == clean_id:
                    prov_record = rec
    except HTTPException:
        raise
    except Exception as exc:
        log.warning("Persona provisioning store lookup failed for dependency %s", "persona_provisioning_store")
        raise _bff_error(
            503,
            ErrorCode.DEPENDENCY_UNAVAILABLE,
            "Persona durable readback is unavailable",
            "Authoritative provisioning store is unreachable or degraded",
            precondition_failed="persona_provisioning_store",
            suggestion="Inspect persona provisioning persistence health before retrying",
        ) from exc

    if prov_record is not None and _is_trader_paper_book_ledger_row(prov_record):
        prov_record = None
    if prov_record is not None:
        try:
            persona_proj, _ = _persona_record_for_provisioning(
                prov_record,
                payload=prov_record.request_payload,
                owner=str(prov_record.request_payload.get("requested_by") or fallback_owner or "pantheon-bff"),
                existing=raw,
            )
            raw = persona_proj
        except ProvisioningConflict:
            log.warning("Skipping Persona provisioning projection with conflicting owner scope")

    if raw is not None and clean_tenant and _persona_record_tenant_id(raw) != clean_tenant:
        return None
    return raw


# --- PersonaDirectorySnapshot ---
@dataclass(frozen=True)
class PersonaDirectorySnapshot:
    tenant_id: str
    snapshot_at: str
    records_by_id: Dict[str, Dict[str, Any]]
    catalog_defaults_by_id: Dict[str, Dict[str, Any]]

    @property
    def total(self) -> int:
        """Independent count of the tenant's own persona records (catalog defaults excluded)."""
        return len(self.records_by_id)


# --- _get_persona_directory_snapshot ---
def _get_persona_directory_snapshot(
    tenant_id: Optional[str] = None,
    *,
    snapshot_at: Optional[str] = None,
    reuse_request_read: bool = False,
    read_store: Optional[Any] = None,
) -> PersonaDirectorySnapshot:
    snapshot_timestamp = snapshot_at or utc_now()
    clean_tenant = str(tenant_id or "").strip()
    records_by_id: Dict[str, Dict[str, Any]] = {}
    catalog_defaults_by_id: Dict[str, Dict[str, Any]] = {}

    for raw in _list_persona_records(clean_tenant, read_store=read_store, reuse_request_read=reuse_request_read):
        if not isinstance(raw, dict):
            continue
        rec_tenant = _persona_record_tenant_id(raw)
        if clean_tenant and rec_tenant != clean_tenant:
            continue
        pid = str(raw.get("persona_id") or raw.get("id") or "").strip()
        if pid:
            records_by_id[pid] = raw

    active_store = _get_active_read_store(explicit=read_store)
    try:
        if (
            reuse_request_read
            and isinstance(active_store, ReadSurfacePorts)
            and "list_personas" not in getattr(active_store, "__dict__", {})
        ):
            defaults = _fleet_persona_directory(active_store)
        else:
            defaults = active_store.list_personas(include_market_persona_defaults=True) or []
    except Exception:
        defaults = []

    for default_record in defaults:
        if not isinstance(default_record, dict):
            continue
        did = str(default_record.get("persona_id") or default_record.get("id") or "").strip()
        if did and did not in records_by_id:
            catalog_defaults_by_id[did] = {
                **default_record,
                "record_kind": "catalog_default",
                "detail_available": False,
                "admission_state": "not_admitted",
            }

    return PersonaDirectorySnapshot(
        tenant_id=clean_tenant,
        snapshot_at=snapshot_timestamp,
        records_by_id=records_by_id,
        catalog_defaults_by_id=catalog_defaults_by_id,
    )


# --- _PERSONA_STRATEGY_MATCH_ALLOWED_ACTIONS ---
_PERSONA_STRATEGY_MATCH_ALLOWED_ACTIONS = frozenset({
    "create_research_ticket",
    "promote_seed_candidate",
})


# --- _PERSONA_STRATEGY_MATCH_FORBIDDEN_ACTION_TERMS ---
_PERSONA_STRATEGY_MATCH_FORBIDDEN_ACTION_TERMS = frozenset({
    "deploy",
    "deployment",
    "broker",
    "live",
    "order",
    "runtime",
    "execute",
    "execution",
})


# --- _load_strategy_seed_match_candidates ---
def _load_strategy_seed_match_candidates(
    *,
    snapshot_at: str,
) -> Tuple[List[Any], Dict[str, Any]]:
    try:
        use_local = StrategySpecSeedStore is not _DEFAULT_SEED_STORE_CLS or (
            bool(os.getenv("PYTEST_CURRENT_TEST"))
            and bool(os.getenv("STRATEGY_SEED_STORE_PATH", "").strip())
            and not any(os.getenv(k, "").strip() for k in ("PANTHEON_SOURCE_INGEST_API_URL", "PANTHEON_SOURCE_INGEST_URL", "SOURCE_INGEST_SERVICE_URL", "SOURCE_INGEST_URL"))
        )
        store: Any = StrategySpecSeedStore() if use_local else SourceManagementClient()
        seeds = store.list_all()
        path_exists = store.path.exists() if hasattr(store.path, "exists") else True
        surface: Dict[str, Any] = {
            "status": "ok" if path_exists else "degraded",
            "source": "strategy_spec_seed_store" if path_exists else "strategy_spec_seed_store_missing",
            "path": str(store.path),
        }
        if not path_exists:
            surface["note"] = "StrategySpecSeed store file is absent; matching will use StrategySpec candidates only."
            surface["staleness"] = {"served_from": "empty_dev_store", "last_known_at": snapshot_at}
        return list(seeds), surface
    except Exception as exc:  # pragma: no cover - exercised by corrupt local stores.
        log.warning("StrategySpecSeed store unavailable for persona discovery: %s", exc)
        return [], {
            "status": "unavailable",
            "source": "strategy_spec_seed_store",
            "message": str(exc),
            "staleness": {"served_from": "unverifiable", "last_known_at": snapshot_at},
        }


# --- _list_strategy_spec_match_candidates ---
def _list_strategy_spec_match_candidates(
    *,
    include_retired: bool,
    snapshot_at: str,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    try:
        summaries = _get_active_read_store().list_strategy_specs(
            include_retired=include_retired,
            include_fixture_pack=False,
        ) or []
        for summary in summaries:
            strategy_id = str(summary.get("strategy_id") or summary.get("id") or "").strip()
            if not strategy_id:
                continue
            detail = _get_active_read_store().get_strategy_spec_detail(strategy_id, version_selector="current")
            if detail:
                items.append(detail)
    except Exception as exc:  # pragma: no cover - defensive read composition.
        log.warning("StrategySpec read surface unavailable for persona discovery: %s", exc)
        return [], {
            "status": "unavailable",
            "source": _get_active_read_store().dataset_source("strategy_specs"),
            "message": str(exc),
            "staleness": {"served_from": "unverifiable", "last_known_at": snapshot_at},
        }

    surface = _dataset_surface_status(
        "strategy_specs",
        snapshot_at=snapshot_at,
        has_data=_get_active_read_store().dataset_source("strategy_specs") != "missing",
        service_surface_rules=True,
    )
    return items, surface


# --- _persona_strategy_discovery_payload ---
def _persona_strategy_discovery_payload(
    persona_id: str,
    *,
    include_retired: bool,
    include_blocked: bool,
    snapshot_at: str,
    discovery_session_id: Optional[str] = None,
    viewer_user_id: Optional[Callable[[], Optional[str]]] = None,
) -> Dict[str, Any]:
    _ensure_persona_exists(persona_id, viewer_user_id=viewer_user_id)
    persona = _get_active_read_store().get_persona(persona_id)
    if persona is None:
        directory = _get_persona_directory_snapshot()
        persona = directory.records_by_id.get(persona_id)
    route_policy = _get_active_read_store().get_route_policy_for_persona(persona_id) or {}
    capability_snapshot = _get_active_read_store().get_capability_snapshot_for_persona(persona_id) or {}
    profile = extract_persona_strategy_profile(
        persona,
        route_policy=route_policy,
        capability_snapshot=capability_snapshot,
    )
    seeds, seed_surface = _load_strategy_seed_match_candidates(snapshot_at=snapshot_at)
    strategy_specs, strategy_spec_surface = _list_strategy_spec_match_candidates(
        include_retired=include_retired,
        snapshot_at=snapshot_at,
    )
    matches = PersonaStrategyDiscoveryService().match_candidates(
        profile,
        strategy_seeds=seeds,
        strategy_specs=strategy_specs,
        created_at=snapshot_at,
        discovery_session_id=discovery_session_id,
        include_blocked=include_blocked,
    )
    match_payloads = [match.to_dict() for match in matches]
    return {
        "profile": profile.to_dict(),
        "matches": match_payloads,
        "surfaces": {
            "persona_strategy_profile": _dataset_surface_status(
                "personas",
                snapshot_at=snapshot_at,
                has_data=True,
                service_surface_rules=True,
            ),
            "strategy_spec_seeds": seed_surface,
            "strategy_specs": strategy_spec_surface,
        },
        "candidate_counts": {
            "strategy_spec_seeds": len(seeds),
            "strategy_specs": len(strategy_specs),
            "total_matches": len(match_payloads),
        },
    }


# --- _persona_strategy_matches_response ---
def _persona_strategy_matches_response(
    persona_id: str,
    *,
    include_retired: bool,
    include_blocked: bool,
    page_token: Optional[str],
    page_size: int,
    discovery_session_id: Optional[str] = None,
    viewer_user_id: Optional[Callable[[], Optional[str]]] = None,
) -> Dict[str, Any]:
    snapshot_at = utc_now()
    payload = _persona_strategy_discovery_payload(
        persona_id,
        include_retired=include_retired,
        include_blocked=include_blocked,
        snapshot_at=snapshot_at,
        discovery_session_id=discovery_session_id,
        viewer_user_id=viewer_user_id,
    )
    matches = payload["matches"]
    page_items, next_page_token = _page_slice(matches, page_token, page_size)
    return {
        "data": page_items,
        "items": page_items,
        "profile": payload["profile"],
        "page_info": {
            "next_page_token": next_page_token,
            "page_size": page_size,
            "total": len(matches),
            "has_more": next_page_token is not None,
        },
        "meta": {
            "snapshot_at": snapshot_at,
            "surfaces": payload["surfaces"],
            "candidate_counts": payload["candidate_counts"],
            "research_only": True,
            "execution_route": "none",
        },
    }


# --- _strategy_discovery_page_size ---
def _strategy_discovery_page_size(value: Any) -> int:
    try:
        page_size = int(value or 20)
    except (TypeError, ValueError) as exc:
        raise _bff_error(
            422,
            ErrorCode.VALIDATION_FAILED,
            "page_size must be an integer",
            "Persona strategy discovery page_size must be an integer from 1 to 100.",
            precondition_failed="page_size",
        ) from exc
    if page_size < 1 or page_size > 100:
        raise _bff_error(
            422,
            ErrorCode.VALIDATION_FAILED,
            "page_size must be between 1 and 100",
            "Persona strategy discovery page_size must be an integer from 1 to 100.",
            precondition_failed="page_size",
        )
    return page_size


# --- _strategy_match_action_type ---
def _strategy_match_action_type(payload: Mapping[str, Any]) -> str:
    action = str(
        payload.get("action")
        or payload.get("type")
        or payload.get("recommended_action")
        or ""
    ).strip()
    if not action:
        raise _bff_error(
            422,
            ErrorCode.VALIDATION_FAILED,
            "strategy match action is required",
            "Set action to create_research_ticket or promote_seed_candidate.",
            precondition_failed="action",
        )
    normalized = action.lower().replace("-", "_")
    if (
        normalized not in _PERSONA_STRATEGY_MATCH_ALLOWED_ACTIONS
        or any(term in normalized for term in _PERSONA_STRATEGY_MATCH_FORBIDDEN_ACTION_TERMS)
    ):
        raise _bff_error(
            422,
            ErrorCode.OPERATION_NOT_ALLOWED,
            "Strategy match action cannot deploy or execute",
            (
                "Persona strategy discovery actions are limited to research ticket "
                "creation or seed-candidate promotion review."
            ),
            precondition_failed="action",
        )
    return normalized


# --- _find_persona_strategy_match ---
def _find_persona_strategy_match(persona_id: str, match_id: str, *, snapshot_at: str) -> Dict[str, Any]:
    payload = _persona_strategy_discovery_payload(
        persona_id,
        include_retired=False,
        include_blocked=True,
        snapshot_at=snapshot_at,
    )
    for match in payload["matches"]:
        if str(match.get("match_id") or "") == match_id:
            return match
    raise _bff_error(
        404,
        ErrorCode.RESOURCE_NOT_FOUND,
        "Persona strategy match not found",
        f"Match {match_id} does not exist for persona {persona_id}",
    )


# --- _persona_strategy_match_action_response ---
def _persona_strategy_match_action_response(
    *,
    persona_id: str,
    match_id: str,
    payload: Dict[str, Any],
    identity: OperatorIdentity,
    resolved_key: str,
) -> Dict[str, Any]:
    action = _strategy_match_action_type(payload)
    snapshot_at = utc_now()
    request_hash = _stable_json_hash(
        {
            "route": "POST /api/v1/personas/{persona_id}/strategy-matches/{match_id}/actions",
            "persona_id": persona_id,
            "match_id": match_id,
            "action": action,
            "payload": payload,
        }
    )
    cached = _strategy_persona_idempotency_check(resolved_key, request_hash)
    if cached is not None:
        return cached

    match = _find_persona_strategy_match(persona_id, match_id, snapshot_at=snapshot_at)
    blockers = list(((match.get("metadata") or {}).get("blockers") or []))
    if blockers and action != "create_research_ticket":
        raise _bff_error(
            422,
            ErrorCode.OPERATION_NOT_ALLOWED,
            "Blocked strategy match cannot be promoted",
            f"Hard blockers must be resolved first: {', '.join(blockers)}",
            precondition_failed="blockers",
        )
    if action == "promote_seed_candidate" and match.get("matched_object_type") != "strategy_spec_seed":
        raise _bff_error(
            422,
            ErrorCode.OPERATION_NOT_ALLOWED,
            "Only StrategySpecSeed matches can be promoted as seed candidates",
            "Use create_research_ticket for StrategySpec matches.",
            precondition_failed="matched_object_type",
        )

    if action == "create_research_ticket":
        read_store = _get_active_read_store()
        creator = getattr(read_store, "create_research_ticket", None)
        if creator is None:
            rks = getattr(read_store, "research_knowledge_source", None)
            creator = getattr(rks, "create_research_ticket", None) if rks else None
        if creator is None:
            try:
                try:
                    from ..research.client import ResearchServiceClient, resolve_orchestrator_base_url
                except (ImportError, ValueError):
                    from services.control_plane.bff.research.client import ResearchServiceClient, resolve_orchestrator_base_url
                url = resolve_orchestrator_base_url()
                creator = getattr(ResearchServiceClient(base_url=url), "create_research_ticket", None) if url else None
            except Exception:
                creator = None
        if creator is None:
            raise _bff_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Research ticket write owner unavailable",
                "Cannot execute create_research_ticket mutation",
            )
        ticket = creator(
            title=str(payload.get("title") or f"Research persona strategy match {match_id}"),
            description=str(
                payload.get("description")
                or (
                    f"Evaluate {match.get('matched_object_type')} {match.get('matched_object_id')} "
                    f"for persona {persona_id}. Score: {match.get('score')}."
                )
            ),
            priority=str(payload.get("priority") or "normal"),
            owner=str(payload.get("owner") or persona_id),
            actor_id=identity.operator_id,
            created_at=snapshot_at,
        )
        result = {
            "data": {
                "action": action,
                "status": "research_ticket_created",
                "match_id": match_id,
                "persona_id": persona_id,
                "ticket": ticket,
                "deployment_authority": "none",
                "registry_write_performed": False,
            },
            "meta": {
                "snapshot_at": snapshot_at,
                "research_only": True,
                "execution_route": "none",
            },
        }
    else:
        promotion_request_id = f"seed-promotion-{match_id}-{uuid.uuid4().hex[:8]}"
        result = {
            "data": {
                "action": action,
                "status": "queued",
                "promotion_request_id": promotion_request_id,
                "match_id": match_id,
                "persona_id": persona_id,
                "matched_object_id": match.get("matched_object_id"),
                "registry_write_performed": False,
                "deployment_authority": "none",
                "next": "Submit the seed candidate to StrategySpec review before any deployment gate.",
            },
            "meta": {
                "snapshot_at": snapshot_at,
                "research_only": True,
                "execution_route": "none",
            },
        }
    _STRATEGY_PERSONA_BFF_IDEMPOTENCY[resolved_key] = {
        "request_hash": request_hash,
        "result": result,
    }
    return result


# --- _project_persona_fleet_health ---
def _project_persona_fleet_health(
    *,
    persona: Dict[str, Any],
    runtime_bindings: List[Dict[str, Any]],
    telemetry_summaries: List[Dict[str, Any]],
    active_incidents: List[Dict[str, Any]],
) -> Dict[str, Any]:
    reasons: List[str] = []
    metadata = persona.get("metadata") if isinstance(persona.get("metadata"), Mapping) else {}
    lifecycle = str(persona.get("lifecycle_state") or persona.get("state") or "").strip().lower()
    admin_status = str(persona.get("status") or "").strip().lower()
    meta_lifecycle = str(
        metadata.get("lifecycle_state")
        or metadata.get("provisioning_reconciliation_state")
        or ""
    ).strip().lower()
    paper_runtime_state = str(
        persona.get("paper_runtime_state") or metadata.get("paper_runtime_state") or ""
    ).strip().lower()

    active_paper_bindings = [
        binding
        for binding in runtime_bindings
        if str(binding.get("status") or binding.get("state") or "").strip().lower()
        in {"active", "ready", "running", "idle", "paper_running"}
        and str(
            binding.get("deployment_mode")
            or binding.get("deployment_stage")
            or binding.get("execution_mode")
            or binding.get("environment")
            or binding.get("mode")
            or binding.get("runtime_kind")
            or ""
        ).strip().lower()
        in {"paper", ""}
    ]
    raw_exec_mode = str(
        metadata.get("execution_mode")
        or metadata.get("capital_mode")
        or metadata.get("deployment_stage")
        or ""
    ).strip().lower()
    if not raw_exec_mode and runtime_bindings:
        for binding in runtime_bindings:
            cand = str(
                binding.get("deployment_mode")
                or binding.get("deployment_stage")
                or binding.get("execution_mode")
                or binding.get("environment")
                or binding.get("mode")
                or binding.get("runtime_kind")
                or ""
            ).strip().lower()
            if cand:
                raw_exec_mode = cand
                break
    if not raw_exec_mode and (
        paper_runtime_state in {"running", "paper_running", "paper_active"} or active_paper_bindings
    ):
        raw_exec_mode = "paper"
    execution_mode = raw_exec_mode or "unknown"

    if admin_status in {"archived", "suspended", "retired", "frozen"}:
        operational_state = admin_status
    elif meta_lifecycle in {"provisioning", "provisioning_failed", "paper_running", "retired", "frozen", "suspended"}:
        operational_state = meta_lifecycle
    elif paper_runtime_state in {"running", "paper_running", "paper_active"} and active_paper_bindings:
        operational_state = "paper_running"
    elif lifecycle == "research_only" and raw_exec_mode == "paper" and active_paper_bindings:
        operational_state = "paper_running"
    elif _is_persona_lifecycle_operational(lifecycle):
        operational_state = lifecycle
    elif lifecycle:
        operational_state = lifecycle
    else:
        operational_state = "unknown"

    paper_operational = (
        lifecycle == "research_only"
        and admin_status not in {"archived", "suspended", "retired", "frozen"}
        and bool(active_paper_bindings)
        and (
            operational_state == "paper_running"
            or paper_runtime_state in {"running", "paper_running", "paper_active"}
            or raw_exec_mode == "paper"
        )
    )
    lifecycle_operational = (
        admin_status not in {"archived", "suspended", "retired", "frozen"}
        and (_is_persona_lifecycle_operational(lifecycle) or paper_operational)
    )
    if lifecycle and not lifecycle_operational:
        reasons.append("persona_lifecycle_not_active")
    elif not lifecycle and admin_status in {"archived", "suspended", "retired", "frozen"}:
        reasons.append("persona_lifecycle_not_active")

    if not runtime_bindings:
        reasons.append("no_runtime_binding")
    if active_incidents:
        reasons.append("active_incident")

    latest_telemetry = telemetry_summaries[0] if telemetry_summaries else {}
    drawdown = latest_telemetry.get("drawdown")
    pnl = latest_telemetry.get("pnl")
    try:
        if drawdown is not None and float(drawdown) >= 0.10:
            reasons.append("drawdown_threshold")
    except (TypeError, ValueError):
        pass
    try:
        if pnl is not None and float(pnl) <= -0.05:
            reasons.append("negative_pnl")
    except (TypeError, ValueError):
        pass

    runtime_statuses = {
        str(binding.get("status") or "").strip().lower()
        for binding in runtime_bindings
        if str(binding.get("status") or "").strip()
    }
    unhealthy_runtime_statuses = sorted(runtime_statuses.difference({"active", "ready", "running", "idle"}))
    if unhealthy_runtime_statuses:
        reasons.append("runtime_status_attention")

    status = "healthy"
    severity = "low"
    if active_incidents or "drawdown_threshold" in reasons:
        status = "critical"
        severity = "high"
    elif reasons:
        status = "degraded"
        severity = "medium"

    score = max(0, 100 - (35 if status == "critical" else 0) - (15 * max(len(reasons) - 1, 0)))
    return {
        "status": status,
        "severity": severity,
        "score": score,
        "reasons": reasons,
        "runtime_statuses": sorted(runtime_statuses),
        "latest_telemetry_at": latest_telemetry.get("collected_at"),
        "active_incident_count": len(active_incidents),
        "lifecycle_maturity": lifecycle or "unknown",
        "execution_mode": execution_mode,
        "operational_state": operational_state,
    }


def _resolve_active_runtime_binding_overlay(
    raw_persona: Mapping[str, Any],
    *,
    all_runtime_bindings: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Resolve the current binding and paper pause from one runtime-manager read."""
    unavailable = {"paperRuntime": None, "paperRuntimeUnavailableReason": "no_paper_binding"}
    persona_id = str(raw_persona.get("persona_id") or raw_persona.get("id") or "").strip()
    if not persona_id:
        return unavailable
    raw_meta = raw_persona.get("metadata") if isinstance(raw_persona.get("metadata"), Mapping) else {}
    recorded_rb_id = str(raw_meta.get("runtime_binding_id") or "").strip()
    expected_tenant = str(raw_persona.get("tenant_id") or raw_meta.get("tenant_id") or "").strip()

    binding_ids: set[str] = set()
    for meta_key in ("persona_capital_binding_id", "binding_id"):
        val = str(raw_meta.get(meta_key) or "").strip()
        if val:
            binding_ids.add(val)

    capital_pool_ids: set[str] = set()
    for meta_key in ("capital_pool_id", "internal_paper_capital_pool_id", "legacy_paper_capital_pool_id"):
        val = str(raw_meta.get(meta_key) or "").strip()
        if val:
            capital_pool_ids.add(val)

    runtime_refs: set[str] = set()
    for meta_key in ("runtime_binding_id", "runtime_id"):
        val = str(raw_meta.get(meta_key) or "").strip()
        if val:
            runtime_refs.add(val)

    plan_ids: set[str] = set()
    meta_plan_id = str(raw_meta.get("deployment_plan_id") or "").strip()
    if meta_plan_id:
        plan_ids.add(meta_plan_id)

    try:
        candidates = (
            list(all_runtime_bindings)
            if all_runtime_bindings is not None
            else list(_fleet_runtime_bindings() or [])
        )
        if all_runtime_bindings is None:
            # RuntimePort preserves an owner failure as an empty list plus a
            # cached source status. Reading it reuses the same request read.
            store = _get_active_read_store()
            if hasattr(store, "dataset_source"):
                source = store.dataset_source("runtime_bindings")
                if source in {"missing", "unavailable"}:
                    return {"paperRuntime": None, "paperRuntimeUnavailableReason": "runtime_manager_read_failed"}
    except Exception:
        return {"paperRuntime": None, "paperRuntimeUnavailableReason": "runtime_manager_read_failed"}

    matching: List[Dict[str, Any]] = []
    for rb in candidates:
        if not isinstance(rb, dict):
            continue
        rb_meta = rb.get("metadata") if isinstance(rb.get("metadata"), Mapping) else {}
        rb_tenant = str(rb.get("tenant_id") or rb_meta.get("tenant_id") or "").strip()
        if expected_tenant and rb_tenant and rb_tenant != expected_tenant:
            continue
        rb_persona = str(rb.get("persona_id") or rb_meta.get("persona_id") or "").strip()
        if rb_persona and rb_persona != persona_id:
            continue
        if _persona_fleet_runtime_matches(
            rb,
            binding_ids=binding_ids,
            capital_pool_ids=capital_pool_ids,
            runtime_refs=runtime_refs,
            persona_id=persona_id,
            plan_ids=plan_ids,
            plans_by_id={},
        ):
            matching.append(rb)

    if not matching:
        return unavailable

    active_matches = [
        rb
        for rb in matching
        if str(rb.get("status") or rb.get("state") or "").strip().lower() in {"active", "running", "ok"}
        or (
            rb.get("status") == "paused"
            and rb.get("deployment_mode") == "paper"
            and ((rb.get("metadata") or {}).get("session_admission") or {}).get("reason_code")
            == "operator_requested_pause"
        )
    ]
    if not active_matches:
        return unavailable

    # Prefer an active binding that explicitly replaces the recorded binding or is the latest active binding.
    chosen: Optional[Dict[str, Any]] = None
    if recorded_rb_id:
        for rb in active_matches:
            rb_meta = rb.get("metadata") if isinstance(rb.get("metadata"), Mapping) else {}
            replaces_id = str(
                rb.get("replaces_binding_id")
                or rb.get("replacement_parent_binding_id")
                or rb_meta.get("replaces_binding_id")
                or rb_meta.get("replacement_parent_binding_id")
                or ""
            ).strip()
            if replaces_id == recorded_rb_id:
                chosen = rb
                break
        if chosen is None:
            for rb in active_matches:
                rb_id = str(rb.get("binding_id") or rb.get("runtime_binding_id") or rb.get("id") or "").strip()
                if rb_id == recorded_rb_id:
                    chosen = rb
                    break
    if chosen is None:
        sorted_active = _sort_records_latest_first(active_matches, ("updated_at", "created_at"))
        chosen = sorted_active[0] if sorted_active else active_matches[-1]

    chosen_rb_id = str(chosen.get("binding_id") or chosen.get("runtime_binding_id") or chosen.get("id") or "").strip()
    if not chosen_rb_id:
        return unavailable
    chosen_rt_id = str(chosen.get("runtime_id") or "").strip() or chosen_rb_id
    chosen_plan_id = str(chosen.get("plan_id") or chosen.get("deployment_plan_id") or "").strip()
    overlay: Dict[str, Any] = {
        **unavailable,
        "runtimeBindingId": chosen_rb_id,
        "runtimeId": chosen_rt_id,
    }
    if chosen.get("deployment_mode") == "paper":
        admission = (chosen.get("metadata") or {}).get("session_admission") or {}
        paused = chosen.get("status") == "paused"
        overlay["paperRuntime"] = {
            "runtimeId": chosen_rt_id,
            "runtimeBindingId": chosen_rb_id,
            "status": str(chosen.get("status") or chosen.get("state") or "unknown"),
            "pauseReason": admission.get("reason_code") if paused else None,
            "pausedAt": admission.get("paused_at") if paused else None,
            "pausedBy": admission.get("paused_by") if paused else None,
            "pauseExpiresAt": admission.get("pause_expires_at") if paused else None,
            "pausePolicy": admission.get("pause_policy", "until_resume") if paused else None,
        }
        overlay["paperRuntimeUnavailableReason"] = None
    if chosen_plan_id:
        overlay["deploymentPlanId"] = chosen_plan_id
    return overlay


# --- _project_persona_fleet_item ---
def _project_persona_fleet_item(
    raw_persona: Dict[str, Any],
    *,
    all_runtime_bindings: List[Dict[str, Any]],
    all_incidents: List[Dict[str, Any]],
    all_evolution_decisions: List[Dict[str, Any]],
) -> Dict[str, Any]:
    persona_id = str(raw_persona.get("persona_id") or raw_persona.get("id") or "").strip()
    raw_meta = raw_persona.get("metadata") if isinstance(raw_persona.get("metadata"), Mapping) else {}
    routed = _routed_strategies_for_persona(persona_id)
    rb_overlay = _resolve_active_runtime_binding_overlay(
        raw_persona, all_runtime_bindings=all_runtime_bindings
    )
    persona_dto = _project_persona_dto(
        raw_persona,
        overlay=rb_overlay or None,
        routed_strategies=routed,
    )

    bindings = list(_get_active_read_store().get_bindings_for_persona(persona_id) or [])
    binding_ids = {
        str(binding.get("id") or binding.get("binding_id") or "").strip()
        for binding in bindings
        if str(binding.get("id") or binding.get("binding_id") or "").strip()
    }
    for meta_key in ("persona_capital_binding_id", "binding_id"):
        val = str(raw_meta.get(meta_key) or "").strip()
        if val:
            binding_ids.add(val)

    capital_pool_ids = {
        str(binding.get("capital_pool_id") or "").strip()
        for binding in bindings
        if str(binding.get("capital_pool_id") or "").strip()
    }
    for meta_key in ("capital_pool_id", "internal_paper_capital_pool_id", "legacy_paper_capital_pool_id"):
        val = str(raw_meta.get(meta_key) or "").strip()
        if val:
            capital_pool_ids.add(val)

    sessions = list(_get_active_read_store().get_sessions_for_persona(persona_id) or [])
    runtime_refs = {
        str(session.get("runtime_binding_id") or session.get("runtime_id") or "").strip()
        for session in sessions
        if str(session.get("runtime_binding_id") or session.get("runtime_id") or "").strip()
    }
    for meta_key in ("runtime_binding_id", "runtime_id"):
        val = str(raw_meta.get(meta_key) or "").strip()
        if val:
            runtime_refs.add(val)

    plan_ids: set[str] = set()
    meta_plan_id = str(raw_meta.get("deployment_plan_id") or "").strip()
    if meta_plan_id:
        plan_ids.add(meta_plan_id)
    auth_readback = raw_meta.get("provisioning_authoritative_readback")
    if isinstance(auth_readback, Mapping):
        dep_rb = auth_readback.get("deployment")
        if isinstance(dep_rb, Mapping):
            rb_plan_id = str(dep_rb.get("plan_id") or "").strip()
            if rb_plan_id:
                plan_ids.add(rb_plan_id)

    runtime_bindings = [
        binding
        for binding in all_runtime_bindings
        if _persona_fleet_runtime_matches(
            binding,
            binding_ids=binding_ids,
            capital_pool_ids=capital_pool_ids,
            runtime_refs=runtime_refs,
            persona_id=persona_id,
            plan_ids=plan_ids,
        )
    ]
    runtime_ids = {
        str(binding.get("runtime_id") or binding.get("runtime_binding_id") or binding.get("id") or "").strip()
        for binding in runtime_bindings
        if str(binding.get("runtime_id") or binding.get("runtime_binding_id") or binding.get("id") or "").strip()
    }
    artifact_ids = {
        str(binding.get("artifact_id") or "").strip()
        for binding in runtime_bindings
        if str(binding.get("artifact_id") or "").strip()
    }

    telemetry_summaries = [
        summary
        for runtime_id in sorted(runtime_ids)
        for summary in [_get_active_read_store().get_telemetry_summary(runtime_id)]
        if summary
    ]
    telemetry_summaries = _sort_records_latest_first(telemetry_summaries, ("collected_at", "updated_at", "created_at"))
    latest_telemetry = telemetry_summaries[0] if telemetry_summaries else None

    teaching_sessions = _sort_records_latest_first(
        list(_get_active_read_store().get_teaching_sessions_for_persona(persona_id) or []),
        ("started_at", "created_at", "updated_at"),
    )
    latest_training = teaching_sessions[0] if teaching_sessions else None

    active_incidents = [
        incident
        for incident in all_incidents
        if str(incident.get("status") or "").lower() in {"open", "active", "investigating"}
        and (
            str(incident.get("persona_id") or "").strip() == persona_id
            or str(incident.get("persona_capital_binding_id") or "").strip() in binding_ids
            or str(incident.get("capital_pool_id") or incident.get("affected_pool_id") or "").strip() in capital_pool_ids
            or str(incident.get("runtime_id") or "").strip() in runtime_ids
        )
    ]
    incident_ids = {
        str(incident.get("incident_id") or incident.get("id") or "").strip()
        for incident in all_incidents
        if str(incident.get("incident_id") or incident.get("id") or "").strip()
        and (
            str(incident.get("persona_id") or "").strip() == persona_id
            or str(incident.get("persona_capital_binding_id") or "").strip() in binding_ids
            or str(incident.get("capital_pool_id") or incident.get("affected_pool_id") or "").strip() in capital_pool_ids
            or str(incident.get("runtime_id") or "").strip() in runtime_ids
        )
    }
    evolution_decisions = [
        decision
        for decision in all_evolution_decisions
        if str(decision.get("target_id") or "").strip() == persona_id
        or str(decision.get("artifact_id") or "").strip() in artifact_ids
        or str(decision.get("incident_ref") or decision.get("linked_incident_id") or "").strip() in incident_ids
    ]
    evolution_decisions = _sort_records_latest_first(evolution_decisions, ("updated_at", "created_at"))

    capital_pools = [
        pool
        for pool_id in sorted(capital_pool_ids)
        for pool in [_get_active_read_store().get_capital_pool(pool_id)]
        if pool
    ]
    enriched_bindings = [
        {
            **binding,
            "capital_pool": _get_active_read_store().get_capital_pool(str(binding.get("capital_pool_id") or "")),
        }
        for binding in bindings
    ]
    health = _project_persona_fleet_health(
        persona=raw_persona,
        runtime_bindings=runtime_bindings,
        telemetry_summaries=telemetry_summaries,
        active_incidents=active_incidents,
    )
    allowed_actions = _get_active_read_store().get_persona_allowed_actions(persona_id) or {}

    telemetry_summary = {
        "latest": latest_telemetry,
        "runtime_count": len(runtime_bindings),
        "covered_runtime_count": len(telemetry_summaries),
        "summaries": telemetry_summaries,
    }
    training_summary = {
        "session_count": len(teaching_sessions),
        "active_session_count": len([
            session for session in teaching_sessions
            if str(session.get("status") or "").lower() == "active"
        ]),
        "completed_session_count": len([
            session for session in teaching_sessions
            if str(session.get("status") or "").lower() == "completed"
        ]),
        "latest_session": latest_training,
    }
    evolution_summary = {
        "decision_count": len(evolution_decisions),
        "pending_decision_count": len([
            decision for decision in evolution_decisions
            if str(decision.get("status") or decision.get("decision_state") or "").lower()
            in {"pending", "in_review", "reviewed", "under_review"}
        ]),
        "latest_decision": evolution_decisions[0] if evolution_decisions else None,
        "decisions": evolution_decisions,
    }

    return {
        "id": persona_id,
        "persona_id": persona_id,
        "persona": persona_dto,
        "health": health,
        "bindings": enriched_bindings,
        "capitalPools": capital_pools,
        "capital_pools": capital_pools,
        "runtimeBindings": runtime_bindings,
        "runtime_bindings": runtime_bindings,
        "telemetrySummary": telemetry_summary,
        "telemetry_summary": telemetry_summary,
        "training": training_summary,
        "evolution": evolution_summary,
        "sessions": sessions,
        "activeIncidents": active_incidents,
        "active_incidents": active_incidents,
        "allowedActions": allowed_actions,
    }


def _project_persona_management_operational_surface(
    raw_persona: Dict[str, Any],
    *,
    bindings: Sequence[Dict[str, Any]],
    sessions: Sequence[Dict[str, Any]],
    all_runtime_bindings: List[Dict[str, Any]],
    all_incidents: List[Dict[str, Any]],
    pools_by_id: Optional[Mapping[str, Optional[Dict[str, Any]]]] = None,
    plans_by_id: Optional[Mapping[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Bounded operational projection for persona-management detail.

    Computes only the fields returned by ``GET /api/v1/operator/persona-management/{persona_id}``
    (``health``, ``runtimeBindings``, ``capitalPools``, ``activeIncidents``,
    ``latestTelemetry``) without projecting the rich source-health DTO overlay,
    routed strategies, evolution decisions, or repeating per-persona owner reads.
    """
    persona_id = str(raw_persona.get("persona_id") or raw_persona.get("id") or "").strip()
    raw_meta = raw_persona.get("metadata") if isinstance(raw_persona.get("metadata"), Mapping) else {}

    binding_ids = {
        str(binding.get("id") or binding.get("binding_id") or "").strip()
        for binding in bindings
        if isinstance(binding, Mapping)
        and str(binding.get("id") or binding.get("binding_id") or "").strip()
    }
    for meta_key in ("persona_capital_binding_id", "binding_id"):
        val = str(raw_meta.get(meta_key) or "").strip()
        if val:
            binding_ids.add(val)

    capital_pool_ids = {
        str(binding.get("capital_pool_id") or "").strip()
        for binding in bindings
        if isinstance(binding, Mapping)
        and str(binding.get("capital_pool_id") or "").strip()
    }
    for meta_key in ("capital_pool_id", "internal_paper_capital_pool_id", "legacy_paper_capital_pool_id"):
        val = str(raw_meta.get(meta_key) or "").strip()
        if val:
            capital_pool_ids.add(val)

    runtime_refs = {
        str(session.get("runtime_binding_id") or session.get("runtime_id") or "").strip()
        for session in sessions
        if isinstance(session, Mapping)
        and str(session.get("runtime_binding_id") or session.get("runtime_id") or "").strip()
    }
    for meta_key in ("runtime_binding_id", "runtime_id"):
        val = str(raw_meta.get(meta_key) or "").strip()
        if val:
            runtime_refs.add(val)

    plan_ids: set[str] = set()
    meta_plan_id = str(raw_meta.get("deployment_plan_id") or "").strip()
    if meta_plan_id:
        plan_ids.add(meta_plan_id)
    auth_readback = raw_meta.get("provisioning_authoritative_readback")
    if isinstance(auth_readback, Mapping):
        dep_rb = auth_readback.get("deployment")
        if isinstance(dep_rb, Mapping):
            rb_plan_id = str(dep_rb.get("plan_id") or "").strip()
            if rb_plan_id:
                plan_ids.add(rb_plan_id)

    runtime_bindings = [
        binding
        for binding in all_runtime_bindings
        if _persona_fleet_runtime_matches(
            binding,
            binding_ids=binding_ids,
            capital_pool_ids=capital_pool_ids,
            runtime_refs=runtime_refs,
            persona_id=persona_id,
            plan_ids=plan_ids,
            plans_by_id=plans_by_id,
        )
    ]
    runtime_ids = {
        str(binding.get("runtime_id") or binding.get("runtime_binding_id") or binding.get("id") or "").strip()
        for binding in runtime_bindings
        if str(binding.get("runtime_id") or binding.get("runtime_binding_id") or binding.get("id") or "").strip()
    }

    store = _get_active_read_store()
    telemetry_summaries = [
        summary
        for runtime_id in sorted(runtime_ids)
        for summary in [store.get_telemetry_summary(runtime_id)]
        if summary
    ]
    telemetry_summaries = _sort_records_latest_first(telemetry_summaries, ("collected_at", "updated_at", "created_at"))
    latest_telemetry = telemetry_summaries[0] if telemetry_summaries else None

    active_incidents = [
        incident
        for incident in all_incidents
        if str(incident.get("status") or "").lower() in {"open", "active", "investigating"}
        and (
            str(incident.get("persona_id") or "").strip() == persona_id
            or str(incident.get("persona_capital_binding_id") or "").strip() in binding_ids
            or str(incident.get("capital_pool_id") or incident.get("affected_pool_id") or "").strip() in capital_pool_ids
            or str(incident.get("runtime_id") or "").strip() in runtime_ids
        )
    ]

    capital_pools: List[Dict[str, Any]] = []
    for pool_id in sorted(capital_pool_ids):
        if pools_by_id is not None and pool_id in pools_by_id:
            pool = pools_by_id[pool_id]
        else:
            pool = store.get_capital_pool(pool_id)
        if pool:
            capital_pools.append(pool)

    health = _project_persona_fleet_health(
        persona=raw_persona,
        runtime_bindings=runtime_bindings,
        telemetry_summaries=telemetry_summaries,
        active_incidents=active_incidents,
    )

    return {
        "health": health,
        "capitalPools": capital_pools,
        "runtimeBindings": runtime_bindings,
        "activeIncidents": active_incidents,
        "latestTelemetry": latest_telemetry,
    }


# --- _PERSONA_INTENT_SOURCE_ALIASES ---
_PERSONA_INTENT_SOURCE_ALIASES = {
    "trace": "persona_trace",
    "persona_trace": "persona_trace",
    "persona_traces": "persona_trace",
    "session": "persona_trace",
    "sessions": "persona_trace",
    "trainer": "trainer_session",
    "trainer_session": "trainer_session",
    "trainer_sessions": "trainer_session",
    "teaching": "trainer_session",
    "teaching_session": "trainer_session",
    "agora": "agora_session",
    "agora_session": "agora_session",
    "agora_sessions": "agora_session",
}

_PERSONA_INTENT_KIND_ALIASES = {
    "trade": "trade_intent",
    "trade_intent": "trade_intent",
    "trade_intents": "trade_intent",
    "intent": "trade_intent",
    "intents": "trade_intent",
    "persona_trace": "trade_intent",
    "persona_traces": "trade_intent",
    "consult": "consultation",
    "consultation": "consultation",
    "consultations": "consultation",
    "persona_panel": "consultation",
    "gate_panel": "consultation",
    "panel": "consultation",
    "panels": "consultation",
    "meeting": "meeting",
    "meetings": "meeting",
    "persona_meeting": "meeting",
    "persona_meetings": "meeting",
    "deliberative_meeting": "meeting",
    "trainer": "trainer",
    "trainers": "trainer",
    "trainer_session": "trainer",
    "trainer_sessions": "trainer",
    "teaching": "trainer",
    "teaching_session": "trainer",
    "teaching_sessions": "trainer",
}

_PERSONA_INTENT_PRIVATE_SCOPES = frozenset({
    "persona_private",
    "private",
    "private_user",
    "user_private",
})

_PERSONA_INTENT_PRIVATE_MEMORY_KEYS = frozenset({
    "private_memory",
    "private_memories",
    "private_memory_text",
    "persona_private_memory",
    "memory_trace",
    "private_bank",
    "private_memory_entries",
    "private_text",
    "private_content",
    "privateMemory",
    "privateMemories",
    "privateMemoryText",
    "personaPrivateMemory",
    "memoryTrace",
    "privateBank",
    "privateMemoryEntries",
    "privateText",
    "privateContent",
})

_PERSONA_INTENT_PRIVATE_INTERPRETATION_KEYS = frozenset({
    "private_interpretation",
    "private_interpretations",
    "persona_interpretation",
    "persona_interpretations",
    "interpretation_turn",
    "reasoning_trace",
    "privateInterpretation",
    "privateInterpretations",
    "personaInterpretation",
    "personaInterpretations",
    "interpretationTurn",
    "reasoningTrace",
})

_PERSONA_INTENT_BUILTIN_PERSONA_NAMES = {
    "persona-risk-officer": "Risk Officer",
    "persona-red-team": "Red Team",
    "persona-risk-chief": "Risk Chief",
    "persona-execution-sponsor": "Execution Sponsor",
    "p-risk-analyst": "Risk Analyst Persona",
}

_PERSONA_INTENT_FIELD_REASON_CODES = {
    "private_memory": "private_memory_withheld",
    "private_memories": "private_memory_withheld",
    "private_memory_text": "private_memory_withheld",
    "persona_private_memory": "private_memory_withheld",
    "memory_trace": "private_memory_withheld",
    "private_bank": "private_memory_withheld",
    "private_memory_entries": "private_memory_withheld",
    "private_text": "private_memory_withheld",
    "private_content": "private_memory_withheld",
    "persona_interpretation": "private_interpretation_withheld",
    "persona_interpretations": "private_interpretation_withheld",
    "private_interpretation": "private_interpretation_withheld",
    "private_interpretations": "private_interpretation_withheld",
    "interpretation_turn": "private_interpretation_withheld",
    "reasoning_trace": "private_interpretation_withheld",
    "raw_control_diff": "raw_control_diff_withheld",
}


# --- _persona_intent_csv_filter ---
def _persona_intent_csv_filter(value: Optional[str]) -> Optional[set[str]]:
    if not value:
        return None
    requested = {part.strip().lower() for part in value.split(",") if part.strip()}
    return requested or None


# --- _persona_intent_source_filter ---
def _persona_intent_source_filter(value: Optional[str]) -> Optional[set[str]]:
    requested = _persona_intent_csv_filter(value)
    if not requested:
        return None
    return {
        _PERSONA_INTENT_SOURCE_ALIASES.get(source_type, source_type)
        for source_type in requested
    }


# --- _persona_intent_kind_filter ---
def _persona_intent_kind_filter(
    value: Optional[str],
    *,
    default_to_trade_intent: bool = True,
) -> Optional[set[str]]:
    requested = _persona_intent_csv_filter(value)
    if not requested:
        return {"trade_intent"} if default_to_trade_intent else None
    if "all" in requested or "*" in requested:
        return None
    return {
        _PERSONA_INTENT_KIND_ALIASES.get(kind_token, kind_token)
        for kind_token in requested
    }


# --- _persona_intent_text ---
def _persona_intent_text(value: Any) -> str:
    return str(value or "").strip()


# --- _persona_intent_timestamp ---
def _persona_intent_timestamp(record: Dict[str, Any]) -> str:
    return str(
        _management_first_non_empty(
            record.get("updated_at"),
            record.get("updatedAt"),
            record.get("last_heartbeat_at"),
            record.get("completed_at"),
            record.get("ended_at"),
            record.get("created_at"),
            record.get("createdAt"),
            record.get("started_at"),
        )
        or ""
    )


# --- _persona_intent_format_fallback_persona_name ---
def _persona_intent_format_fallback_persona_name(persona_id: str) -> str:
    clean_id = _persona_intent_text(persona_id)
    if not clean_id:
        return ""
    if clean_id in _PERSONA_INTENT_BUILTIN_PERSONA_NAMES:
        return _PERSONA_INTENT_BUILTIN_PERSONA_NAMES[clean_id]
    parts = [part for part in clean_id.replace("_", "-").split("-") if part]
    if len(parts) == 2 and parts[0].lower() in {"persona", "p"} and len(parts[1]) >= 16 and all(
        c in "0123456789abcdef" for c in parts[1].lower()
    ):
        return f"Persona {parts[1][:8]}"
    return " ".join(part.capitalize() for part in parts) or clean_id


# --- _persona_intent_persona_label ---
def _persona_intent_persona_label(
    persona_id: str,
    *,
    persona_names_by_id: Optional[Dict[str, str]] = None,
    hint_name: Optional[str] = None,
) -> Optional[str]:
    clean_id = _persona_intent_text(persona_id)
    if not clean_id:
        return None
    if persona_names_by_id and clean_id in persona_names_by_id and persona_names_by_id[clean_id]:
        return persona_names_by_id[clean_id]
    clean_hint = _persona_intent_text(hint_name)
    if clean_hint and clean_hint != clean_id:
        return clean_hint
    store = _get_active_read_store()
    persona: Optional[Dict[str, Any]] = None
    if hasattr(store, "get_persona"):
        try:
            persona = store.get_persona(clean_id)
        except Exception:
            persona = None
    if not persona and hasattr(store, "list_personas"):
        try:
            for candidate in store.list_personas() or []:
                if isinstance(candidate, dict):
                    cid = _persona_intent_text(candidate.get("persona_id") or candidate.get("id"))
                    if cid == clean_id:
                        persona = candidate
                        break
        except Exception:
            persona = None
    if isinstance(persona, dict):
        meta = persona.get("metadata") if isinstance(persona.get("metadata"), dict) else {}
        label = _persona_intent_text(
            persona.get("display_name")
            or persona.get("displayName")
            or persona.get("name")
            or meta.get("display_name")
            or meta.get("name")
        )
        if label:
            return label
    if clean_hint:
        return clean_hint
    return _persona_intent_format_fallback_persona_name(clean_id)


# --- _persona_intent_persona_entry ---
def _persona_intent_persona_entry(
    persona_id: str,
    *,
    persona_names_by_id: Optional[Dict[str, str]] = None,
    hint_name: Optional[str] = None,
) -> Dict[str, str]:
    clean_id = _persona_intent_text(persona_id)
    display_name = (
        _persona_intent_persona_label(
            clean_id,
            persona_names_by_id=persona_names_by_id,
            hint_name=hint_name,
        )
        or clean_id
    )
    return {
        "id": clean_id,
        "persona_id": clean_id,
        "name": display_name,
        "display_name": display_name,
    }


# --- _persona_intent_build_persona_entries ---
def _persona_intent_build_persona_entries(
    persona_ids: List[str],
    *,
    persona_names_by_id: Optional[Dict[str, str]] = None,
    hints_by_id: Optional[Dict[str, str]] = None,
) -> List[Dict[str, str]]:
    entries: List[Dict[str, str]] = []
    seen: set[str] = set()
    for pid in persona_ids:
        clean_id = _persona_intent_text(pid)
        if not clean_id or clean_id in seen:
            continue
        seen.add(clean_id)
        entries.append(
            _persona_intent_persona_entry(
                clean_id,
                persona_names_by_id=persona_names_by_id,
                hint_name=(hints_by_id or {}).get(clean_id),
            )
        )
    return entries


# --- _persona_intent_is_private_item ---
def _persona_intent_is_private_item(item: Mapping[str, Any]) -> Optional[str]:
    for key in ("relevance_scope", "memory_layer", "scope", "visibility_scope", "memory_scope", "owner_scope"):
        val = _persona_intent_text(item.get(key)).lower()
        if val in _PERSONA_INTENT_PRIVATE_SCOPES:
            kind_token = _persona_intent_text(
                item.get("kind") or item.get("memory_type") or item.get("type")
            ).lower()
            if "interpretation" in kind_token:
                return "private_interpretation_withheld"
            return "private_memory_withheld"
    if item.get("is_private") is True or item.get("private") is True:
        return "private_memory_withheld"
    for key in ("kind", "memory_type", "type", "event_type"):
        val = _persona_intent_text(item.get(key)).lower()
        if val in {"private_memory", "persona_private", "persona_private_memory"}:
            return "private_memory_withheld"
        if val in {"private_interpretation", "persona_interpretation", "interpretation_turn"}:
            return "private_interpretation_withheld"
    return None


# --- _persona_intent_strip_private_content ---
def _persona_intent_strip_private_content(
    obj: Any,
    withheld_acc: Optional[List[Dict[str, str]]] = None,
) -> tuple[Any, List[Dict[str, str]]]:
    acc = withheld_acc if withheld_acc is not None else []

    def _record(field_name: str, reason_code: str) -> None:
        canonical_field = _management_camel_to_snake_key(field_name) if _MANAGEMENT_CAMEL_KEY_RE.search(field_name) else field_name
        entry = {"field": canonical_field, "reason_code": reason_code}
        if entry not in acc:
            acc.append(entry)

    if isinstance(obj, Mapping):
        item_reason = _persona_intent_is_private_item(obj)
        if item_reason is not None:
            field_for_reason = (
                "persona_interpretation"
                if item_reason == "private_interpretation_withheld"
                else "private_memory"
            )
            _record(field_for_reason, item_reason)
            return None, acc
        cleaned: Dict[str, Any] = {}
        for k, v in obj.items():
            key_str = str(k)
            if key_str in _PERSONA_INTENT_PRIVATE_MEMORY_KEYS:
                _record(key_str, "private_memory_withheld")
                continue
            if key_str in _PERSONA_INTENT_PRIVATE_INTERPRETATION_KEYS:
                _record(key_str, "private_interpretation_withheld")
                continue
            stripped_val, _ = _persona_intent_strip_private_content(v, acc)
            if stripped_val is not None or v is None:
                cleaned[key_str] = stripped_val
        return cleaned, acc
    if isinstance(obj, list):
        out: List[Any] = []
        for elem in obj:
            if isinstance(elem, Mapping):
                elem_reason = _persona_intent_is_private_item(elem)
                if elem_reason is not None:
                    field_for_reason = (
                        "persona_interpretation"
                        if elem_reason == "private_interpretation_withheld"
                        else "private_memory"
                    )
                    _record(field_for_reason, elem_reason)
                    continue
            stripped_elem, _ = _persona_intent_strip_private_content(elem, acc)
            if stripped_elem is not None or elem is None:
                out.append(stripped_elem)
        return out, acc
    return obj, acc


# --- _persona_intent_capability_summary ---
def _persona_intent_capability_summary(session: Dict[str, Any]) -> Dict[str, Any]:
    snapshot_id = _persona_intent_text(session.get("capability_snapshot_id"))
    snapshot = _get_active_read_store().get_capability_snapshot(snapshot_id) if snapshot_id else None
    if not snapshot:
        persona_id = _persona_intent_text(session.get("persona_id") or session.get("from_persona_id"))
        if persona_id:
            snapshot = _get_active_read_store().get_capability_snapshot_for_persona(persona_id)
        snapshot_id = _persona_intent_text((snapshot or {}).get("snapshot_id") or snapshot_id)
    if not snapshot:
        return {
            "snapshot_id": snapshot_id or None,
            "available": False,
            "effective_tool_count": 0,
            "effective_skill_count": 0,
            "restriction_count": 0,
        }
    effective_tools = [
        _persona_intent_text(t)
        for t in (snapshot.get("effective_tools") or snapshot.get("tools_enabled") or [])
        if _persona_intent_text(t)
    ]
    return {
        "snapshot_id": snapshot_id or snapshot.get("snapshot_id") or snapshot.get("id"),
        "available": True,
        "effective_tool_count": len(effective_tools),
        "effective_skill_count": len(snapshot.get("effective_skills") or []),
        "effective_workflow_count": len(snapshot.get("effective_workflows") or []),
        "restriction_count": len(snapshot.get("restrictions") or []),
        "generated_at": snapshot.get("generated_at"),
    }


# --- _persona_intent_extract_tools_used ---
def _persona_intent_extract_tools_used(session: Dict[str, Any], *, persona_id: Optional[str] = None) -> List[str]:
    tools: List[str] = []

    def _add_tool(val: Any) -> None:
        if isinstance(val, str):
            clean = val.strip()
            if clean and clean not in tools:
                tools.append(clean)
        elif isinstance(val, Mapping):
            name = _persona_intent_text(
                val.get("tool_name")
                or val.get("toolName")
                or val.get("name")
                or val.get("tool")
                or val.get("tool_id")
                or val.get("id")
            )
            if name and name not in tools:
                tools.append(name)
        elif isinstance(val, list):
            for elem in val:
                _add_tool(elem)

    for key in (
        "tools_used",
        "toolsUsed",
        "tool_path",
        "toolPath",
        "tool_calls",
        "toolCalls",
        "tools_enabled",
        "toolsEnabled",
        "effective_tools",
        "effectiveTools",
    ):
        if key in session:
            _add_tool(session.get(key))

    for container_key in ("events", "messages", "rounds"):
        for entry in session.get(container_key) or []:
            if not isinstance(entry, Mapping):
                continue
            for key in ("tools_used", "toolsUsed", "tool_calls", "toolCalls", "tool_name", "toolName", "tool"):
                if key in entry:
                    _add_tool(entry.get(key))

    if not tools:
        snapshot_id = _persona_intent_text(session.get("capability_snapshot_id"))
        snapshot = _get_active_read_store().get_capability_snapshot(snapshot_id) if snapshot_id else None
        if not snapshot:
            eff_pid = _persona_intent_text(persona_id or session.get("persona_id") or session.get("from_persona_id"))
            if eff_pid:
                try:
                    snapshot = _get_active_read_store().get_capability_snapshot_for_persona(eff_pid)
                except Exception:
                    snapshot = None
        if isinstance(snapshot, Mapping):
            _add_tool(snapshot.get("effective_tools") or snapshot.get("tools_enabled"))
            if not tools:
                for cap in snapshot.get("capabilities") or []:
                    if isinstance(cap, Mapping) and cap.get("effective", True):
                        _add_tool(cap.get("name") or cap.get("id"))
    return tools


# --- _persona_intent_extract_string_list ---
def _persona_intent_extract_string_list(*values: Any) -> List[str]:
    result: List[str] = []
    for value in values:
        if not isinstance(value, list):
            continue
        for raw_item in value:
            if isinstance(raw_item, Mapping):
                text = _persona_intent_text(
                    raw_item.get("id")
                    or raw_item.get("ref_id")
                    or raw_item.get("ref")
                    or raw_item.get("evidence_ref")
                    or raw_item.get("artifact_ref")
                    or raw_item.get("item_id")
                )
            else:
                text = _persona_intent_text(raw_item)
            if text and text not in result:
                result.append(text)
    return result


# --- _persona_intent_item_kind ---
def _persona_intent_item_kind(source_type: str, session: Mapping[str, Any]) -> str:
    explicit_kind = _persona_intent_text(session.get("kind")).lower()
    if explicit_kind and explicit_kind in _PERSONA_INTENT_KIND_ALIASES:
        return _PERSONA_INTENT_KIND_ALIASES[explicit_kind]
    if source_type == "trainer_session":
        return "trainer"
    meta = session.get("metadata") if isinstance(session.get("metadata"), Mapping) else {}
    consult_meta = meta.get("consultation") if isinstance(meta.get("consultation"), Mapping) else {}
    consultation_type = _persona_intent_text(
        session.get("consultation_type") or consult_meta.get("consultation_type")
    ).lower()
    session_class = _persona_intent_text(session.get("session_class")).lower()
    mode = _persona_intent_text(
        session.get("mode")
        or session.get("session_type")
        or session.get("sessionType")
        or consultation_type
    ).lower()
    session_id = _persona_intent_text(
        _management_record_id(
            dict(session),
            "sessionId",
            "session_id",
            "id",
            "requestId",
            "request_id",
            "meeting_id",
        )
    ).lower()

    if (
        consultation_type == "persona_meeting"
        or mode in {"persona_meeting", "meeting", "deliberative_meeting"}
        or session_class == "deliberative_meeting"
        or bool(session.get("meeting_type"))
        or isinstance(meta.get("meeting"), Mapping)
        or session_id.startswith("mtg-")
    ):
        return "meeting"

    if (
        mode in {"trainer", "trainer_session", "teaching", "teaching_session", "persona_teaching_advisory"}
        or consultation_type in {"trainer", "teaching", "persona_teaching_advisory"}
        or session_id.startswith("teach-")
        or session_id.startswith("creq-teach-")
    ):
        return "trainer"

    if source_type == "agora_session":
        if mode in {"trade_intent", "trading_room", "decision_lock", "trade_proposal", "order_intent"}:
            return "trade_intent"
        return "consultation"

    if mode in {
        "consult",
        "consultation",
        "persona_panel",
        "gate_panel",
        "committee",
        "committee_review",
        "strategy_review",
        "pre_deployment",
    }:
        return "consultation"
    return "trade_intent"


# --- _persona_intent_redaction ---
def _persona_intent_redaction(
    fields: Optional[List[Any]] = None,
    *,
    extra_withheld: Optional[List[Dict[str, str]]] = None,
) -> Dict[str, Any]:
    withheld_fields: List[Dict[str, str]] = []
    seen_fields: set[str] = set()

    def _add_entry(field_name: str, reason_code: Optional[str] = None) -> None:
        clean_field = _persona_intent_text(field_name)
        if not clean_field:
            return
        canonical_field = (
            _management_camel_to_snake_key(clean_field)
            if _MANAGEMENT_CAMEL_KEY_RE.search(clean_field)
            else clean_field
        )
        if canonical_field in seen_fields:
            return
        resolved_reason = (
            _persona_intent_text(reason_code)
            or _PERSONA_INTENT_FIELD_REASON_CODES.get(canonical_field)
            or _PERSONA_INTENT_FIELD_REASON_CODES.get(clean_field)
            or "private_memory_withheld"
        )
        seen_fields.add(canonical_field)
        withheld_fields.append(
            {
                "field": canonical_field,
                "reason_code": resolved_reason,
            }
        )

    _add_entry("private_memory", "private_memory_withheld")
    _add_entry("persona_interpretation", "private_interpretation_withheld")

    for raw in fields or []:
        if isinstance(raw, Mapping):
            _add_entry(
                str(raw.get("field") or ""),
                str(raw.get("reason_code") or raw.get("reason") or ""),
            )
        elif isinstance(raw, str):
            if raw in _PERSONA_INTENT_FIELD_REASON_CODES:
                _add_entry(raw, _PERSONA_INTENT_FIELD_REASON_CODES[raw])

    for extra in extra_withheld or []:
        if isinstance(extra, Mapping):
            _add_entry(
                str(extra.get("field") or ""),
                str(extra.get("reason_code") or extra.get("reason") or ""),
            )

    reason_codes: List[str] = []
    for entry in withheld_fields:
        rc = entry["reason_code"]
        if rc not in reason_codes:
            reason_codes.append(rc)

    return {
        "is_redacted": True,
        "redacted": True,
        "status": "redacted",
        "policy": "sd_persona_meetings_12_2_private_memory_boundary",
        "reason_code": reason_codes[0] if reason_codes else "private_memory_withheld",
        "reason_codes": reason_codes,
        "redacted_fields": [entry["field"] for entry in withheld_fields],
        "withheld_fields": withheld_fields,
        "field_reasons": {entry["field"]: entry["reason_code"] for entry in withheld_fields},
    }


# --- _persona_intent_compose_summary ---
def _persona_intent_compose_summary(
    *,
    title: str,
    topic: str,
    proposed_action: str,
    outcome: str,
    explicit_summary: Optional[str] = None,
) -> str:
    clean_explicit = _persona_intent_text(explicit_summary)
    if clean_explicit and clean_explicit != _persona_intent_text(title):
        return clean_explicit
    parts: List[str] = []
    if topic:
        parts.append(topic)
    if proposed_action and proposed_action != topic:
        parts.append(f"Proposed: {proposed_action}")
    if outcome and outcome not in {topic, proposed_action}:
        parts.append(f"Outcome: {outcome}")
    composed = " — ".join(parts)
    if composed and composed != _persona_intent_text(title):
        return composed
    return f"{topic or title} (outcome: {outcome or 'recorded'})"


# --- _persona_intent_trace_item ---
def _persona_intent_trace_item(
    session: Dict[str, Any],
    *,
    persona_names_by_id: Optional[Dict[str, str]] = None,
) -> Optional[Dict[str, Any]]:
    cleaned_session, stripped_withheld = _persona_intent_strip_private_content(session)
    if not isinstance(cleaned_session, dict):
        return None
    session_id = _management_record_id(cleaned_session, "session_id", "id")
    if not session_id:
        return None
    persona_id = _persona_intent_text(cleaned_session.get("persona_id"))
    persona_label = (
        _persona_intent_persona_label(persona_id, persona_names_by_id=persona_names_by_id)
        if persona_id
        else None
    )
    session_type = _persona_intent_text(cleaned_session.get("session_type") or "persona_session")
    status = _persona_intent_text(cleaned_session.get("status") or "unknown").lower() or "unknown"
    occurred_at = _persona_intent_timestamp(cleaned_session)
    item_id = f"persona_trace:{session_id}"
    kind = _persona_intent_item_kind("persona_trace", cleaned_session)

    tools_used = _persona_intent_extract_tools_used(cleaned_session, persona_id=persona_id)
    cap_summary = _persona_intent_capability_summary(cleaned_session)
    if tools_used and not cap_summary.get("effective_tool_count"):
        cap_summary["effective_tool_count"] = len(tools_used)

    meta = cleaned_session.get("metadata") if isinstance(cleaned_session.get("metadata"), dict) else {}
    consult_meta = meta.get("consultation") if isinstance(meta.get("consultation"), dict) else {}
    deployment_stage = _persona_intent_text(cleaned_session.get("deployment_stage") or "paper")
    capital_pool_id = _persona_intent_text(
        cleaned_session.get("capital_pool_id") or cleaned_session.get("pool_scope")
    )
    runtime_binding_id = _persona_intent_text(cleaned_session.get("runtime_binding_id"))

    topic = _persona_intent_text(
        cleaned_session.get("topic")
        or cleaned_session.get("task")
        or cleaned_session.get("task_ref")
        or cleaned_session.get("objective")
        or meta.get("topic")
        or meta.get("task")
        or (
            f"{session_type.replace('_', ' ').title()} on {capital_pool_id}"
            if capital_pool_id
            else f"{session_type.replace('_', ' ').title()} ({deployment_stage})"
        )
    )
    proposed_action = _persona_intent_text(
        cleaned_session.get("proposed_action")
        or cleaned_session.get("proposedAction")
        or cleaned_session.get("action")
        or cleaned_session.get("recommendation")
        or meta.get("proposed_action")
        or (
            f"Execute {session_type.replace('_', ' ')} for {capital_pool_id} ({deployment_stage})"
            if capital_pool_id
            else (
                cleaned_session.get("summary")
                if _persona_intent_text(cleaned_session.get("summary")) != topic
                else f"Execute {session_type.replace('_', ' ')} in {deployment_stage} stage"
            )
        )
    )
    outcome = _persona_intent_text(
        cleaned_session.get("outcome")
        or cleaned_session.get("decision")
        or cleaned_session.get("verdict")
        or consult_meta.get("outcome")
        or meta.get("outcome")
        or meta.get("decision")
        or status
    )
    decision = _persona_intent_text(
        cleaned_session.get("decision")
        or cleaned_session.get("outcome")
        or consult_meta.get("outcome")
        or outcome
    )

    raw_consulted = _persona_intent_extract_string_list(
        cleaned_session.get("consulted_personas"),
        cleaned_session.get("consultedPersonas"),
        consult_meta.get("responder_session_ids"),
        consult_meta.get("committee_session_ids"),
    )
    consulted_entries = _persona_intent_build_persona_entries(
        raw_consulted,
        persona_names_by_id=persona_names_by_id,
    )
    all_persona_ids = [
        pid
        for pid in [persona_id, *[e["persona_id"] for e in consulted_entries]]
        if pid
    ]
    all_persona_ids = list(dict.fromkeys(all_persona_ids))
    persona_entries = _persona_intent_build_persona_entries(
        all_persona_ids,
        persona_names_by_id=persona_names_by_id,
    )

    evidence_refs = _persona_intent_extract_string_list(
        cleaned_session.get("evidence_refs"),
        cleaned_session.get("evidenceRefs"),
        consult_meta.get("evidence_refs"),
    )
    risk_flags = _persona_intent_extract_string_list(
        cleaned_session.get("risk_flags"),
        cleaned_session.get("riskFlags"),
    )
    policy_violations = _persona_intent_extract_string_list(
        cleaned_session.get("policy_violations"),
        cleaned_session.get("policyViolations"),
    )

    title = _persona_intent_text(
        cleaned_session.get("title") or topic or f"Persona trace {session_id}"
    )
    summary = _persona_intent_compose_summary(
        title=title,
        topic=topic,
        proposed_action=proposed_action,
        outcome=outcome,
        explicit_summary=cleaned_session.get("summary"),
    )
    redaction = _persona_intent_redaction(
        ["private_memory", "persona_interpretation"],
        extra_withheld=stripped_withheld,
    )

    trace = {
        "session_id": session_id,
        "trace_id": cleaned_session.get("trace_id"),
        "request_id": cleaned_session.get("request_id"),
        "runtime_binding_id": runtime_binding_id or None,
        "deployment_stage": cleaned_session.get("deployment_stage"),
        "capital_pool_id": capital_pool_id or None,
        "last_heartbeat_at": cleaned_session.get("last_heartbeat_at"),
        "capability_summary": cap_summary,
        "tools_used": tools_used,
    }
    return {
        "id": item_id,
        "intent_id": item_id,
        "kind": kind,
        "source_type": "persona_trace",
        "source_id": session_id,
        "persona_id": persona_id or None,
        "persona_name": persona_label,
        "persona_display_name": persona_label,
        "persona_label": persona_label,
        "persona_ids": all_persona_ids,
        "personas": persona_entries,
        "persona_display_names": {e["persona_id"]: e["display_name"] for e in persona_entries},
        "intent": session_type,
        "title": title,
        "topic": topic,
        "summary": summary,
        "user_intent_summary": summary,
        "proposed_action": proposed_action,
        "outcome": outcome,
        "decision": decision,
        "tools_used": tools_used,
        "tool_path": tools_used,
        "consulted_personas": consulted_entries,
        "consulted_persona_ids": [e["persona_id"] for e in consulted_entries],
        "consulted_persona_names": [e["display_name"] for e in consulted_entries],
        "evidence_refs": evidence_refs,
        "risk_flags": risk_flags,
        "policy_violations": policy_violations,
        "status": status,
        "created_at": cleaned_session.get("started_at") or cleaned_session.get("created_at"),
        "updated_at": cleaned_session.get("last_heartbeat_at") or cleaned_session.get("updated_at"),
        "occurred_at": occurred_at,
        "trace": trace,
        "withheld_fields": redaction["withheld_fields"],
        "withheld_reason_codes": redaction["reason_codes"],
        "redacted": True,
        "redaction": redaction,
        "route": "/management/persona-intent?source_type=persona_trace",
        "bff_detail_path": f"/api/v1/sessions/{session_id}",
    }


# --- _persona_intent_trainer_item ---
def _persona_intent_trainer_item(
    session: Dict[str, Any],
    *,
    persona_names_by_id: Optional[Dict[str, str]] = None,
) -> Optional[Dict[str, Any]]:
    cleaned_session, stripped_withheld = _persona_intent_strip_private_content(session)
    if not isinstance(cleaned_session, dict):
        return None
    session_id = _management_record_id(cleaned_session, "session_id", "id")
    if not session_id:
        return None
    persona_id = _persona_intent_text(cleaned_session.get("persona_id"))
    persona_label = (
        _persona_intent_persona_label(persona_id, persona_names_by_id=persona_names_by_id)
        if persona_id
        else None
    )
    status = _persona_intent_text(cleaned_session.get("status") or "unknown").lower() or "unknown"
    raw_events = [event for event in (cleaned_session.get("events") or []) if isinstance(event, dict)]
    latest_event = None
    if raw_events:
        latest_event = sorted(
            raw_events,
            key=lambda event: int(event.get("sequence_number") or 0),
        )[-1]
    outcomes = [
        _persona_intent_text(o)
        for o in (cleaned_session.get("outcomes") or [])
        if _persona_intent_text(o)
    ]
    evaluation = cleaned_session.get("evaluation") if isinstance(cleaned_session.get("evaluation"), dict) else {}
    if not outcomes and evaluation:
        eval_note = _persona_intent_text(evaluation.get("notes") or evaluation.get("summary"))
        if eval_note:
            outcomes.append(eval_note)

    topic = _persona_intent_text(
        cleaned_session.get("topic")
        or cleaned_session.get("objective")
        or cleaned_session.get("title")
        or f"Trainer session for {persona_label or persona_id or session_id}"
    )
    objective = _persona_intent_text(cleaned_session.get("objective") or cleaned_session.get("topic") or topic)
    occurred_at = _persona_intent_timestamp(cleaned_session)
    item_id = f"trainer_session:{session_id}"
    mode = _persona_intent_text(cleaned_session.get("mode") or cleaned_session.get("session_type") or "trainer")

    proposed_action = _persona_intent_text(
        cleaned_session.get("proposed_action")
        or cleaned_session.get("proposedAction")
        or (outcomes[0] if outcomes else "")
        or objective
    )
    latest_signal = _persona_intent_text((latest_event or {}).get("outcome_signal"))
    eval_outcome = ""
    if evaluation:
        if "passed" in evaluation:
            score_part = f" (score {evaluation['score']})" if evaluation.get("score") is not None else ""
            eval_outcome = f"{'passed' if evaluation.get('passed') else 'failed'}{score_part}"
        else:
            eval_outcome = _persona_intent_text(evaluation.get("outcome") or evaluation.get("notes"))

    outcome = _persona_intent_text(
        cleaned_session.get("outcome")
        or cleaned_session.get("decision")
        or ("; ".join(outcomes) if outcomes else "")
        or latest_signal
        or eval_outcome
        or status
    )
    decision = _persona_intent_text(
        cleaned_session.get("decision")
        or latest_signal
        or eval_outcome
        or outcome
    )
    tools_used = _persona_intent_extract_tools_used(cleaned_session, persona_id=persona_id)

    raw_consulted = _persona_intent_extract_string_list(
        cleaned_session.get("consulted_personas"),
        cleaned_session.get("consultedPersonas"),
    )
    consulted_entries = _persona_intent_build_persona_entries(
        raw_consulted,
        persona_names_by_id=persona_names_by_id,
    )
    all_persona_ids = [
        pid
        for pid in [persona_id, *[e["persona_id"] for e in consulted_entries]]
        if pid
    ]
    all_persona_ids = list(dict.fromkeys(all_persona_ids))
    persona_entries = _persona_intent_build_persona_entries(
        all_persona_ids,
        persona_names_by_id=persona_names_by_id,
    )

    evidence_refs = _persona_intent_extract_string_list(
        cleaned_session.get("evidence_refs"),
        cleaned_session.get("evidenceRefs"),
        cleaned_session.get("session_artifacts"),
        cleaned_session.get("artifacts"),
    )
    risk_flags = _persona_intent_extract_string_list(
        cleaned_session.get("risk_flags"),
        cleaned_session.get("riskFlags"),
    )
    policy_violations = _persona_intent_extract_string_list(
        cleaned_session.get("policy_violations"),
        cleaned_session.get("policyViolations"),
    )

    title = _persona_intent_text(
        cleaned_session.get("title") or topic or f"Trainer session {session_id}"
    )
    summary = _persona_intent_compose_summary(
        title=title,
        topic=topic,
        proposed_action=proposed_action,
        outcome=outcome,
        explicit_summary=cleaned_session.get("summary"),
    )
    redaction = _persona_intent_redaction(
        ["private_memory", "persona_interpretation", "raw_control_diff"],
        extra_withheld=stripped_withheld,
    )

    trainer_summary = {
        "session_id": session_id,
        "objective": objective or None,
        "topic": topic or None,
        "mode": mode,
        "status": status,
        "started_at": cleaned_session.get("started_at"),
        "ended_at": cleaned_session.get("ended_at") or cleaned_session.get("completed_at"),
        "current_control_state": cleaned_session.get("current_control_state"),
        "event_count": len(raw_events),
        "outcome_count": len(outcomes),
        "outcomes": outcomes,
        "latest_outcome_signal": (latest_event or {}).get("outcome_signal"),
        "artifact_count": len(cleaned_session.get("session_artifacts") or cleaned_session.get("artifacts") or []),
    }
    return {
        "id": item_id,
        "intent_id": item_id,
        "kind": "trainer",
        "source_type": "trainer_session",
        "source_id": session_id,
        "persona_id": persona_id or None,
        "persona_name": persona_label,
        "persona_display_name": persona_label,
        "persona_label": persona_label,
        "persona_ids": all_persona_ids,
        "personas": persona_entries,
        "persona_display_names": {e["persona_id"]: e["display_name"] for e in persona_entries},
        "intent": mode,
        "title": title,
        "topic": topic,
        "summary": summary,
        "user_intent_summary": summary,
        "proposed_action": proposed_action,
        "outcome": outcome,
        "decision": decision,
        "tools_used": tools_used,
        "tool_path": tools_used,
        "consulted_personas": consulted_entries,
        "consulted_persona_ids": [e["persona_id"] for e in consulted_entries],
        "consulted_persona_names": [e["display_name"] for e in consulted_entries],
        "evidence_refs": evidence_refs,
        "risk_flags": risk_flags,
        "policy_violations": policy_violations,
        "status": status,
        "created_at": cleaned_session.get("started_at") or cleaned_session.get("created_at"),
        "updated_at": cleaned_session.get("ended_at") or cleaned_session.get("completed_at") or cleaned_session.get("updated_at"),
        "occurred_at": occurred_at,
        "trainer": trainer_summary,
        "withheld_fields": redaction["withheld_fields"],
        "withheld_reason_codes": redaction["reason_codes"],
        "redacted": True,
        "redaction": redaction,
        "route": "/management/persona-intent?source_type=trainer_session",
        "bff_detail_path": f"/api/v1/trainer/sessions/{session_id}",
    }


# --- _persona_intent_agora_persona_ids ---
def _persona_intent_agora_persona_ids(session: Dict[str, Any]) -> List[str]:
    persona_ids: List[str] = []
    for key in ("persona_id", "personaId", "from_persona_id", "fromPersonaId", "chair_persona_id", "chairPersonaId"):
        raw_val = _persona_intent_text(session.get(key))
        if raw_val:
            persona_ids.append(raw_val)
    for participant in session.get("participants") or []:
        if isinstance(participant, str):
            clean_p = _persona_intent_text(participant)
            if clean_p.startswith("persona-") or clean_p.startswith("p-"):
                persona_ids.append(clean_p)
            continue
        if not isinstance(participant, dict):
            continue
        actor_id = _persona_intent_text(
            participant.get("actorId") or participant.get("actor_id") or participant.get("persona_id")
        )
        if actor_id.startswith("persona-") or actor_id.startswith("p-"):
            persona_ids.append(actor_id)
    for ref in session.get("contextRefs") or session.get("context_refs") or []:
        if not isinstance(ref, dict):
            continue
        ref_type = _persona_intent_text(ref.get("ref_type") or ref.get("type")).lower()
        ref_id = _persona_intent_text(ref.get("ref_id") or ref.get("id"))
        if ref_type == "persona" and ref_id:
            persona_ids.append(ref_id)
    if session.get("target_type") == "persona":
        target_ref = _persona_intent_text(session.get("target_ref") or session.get("targetRef") or session.get("target_id"))
        if target_ref:
            persona_ids.append(target_ref)
    raw_pids = session.get("persona_ids") or session.get("personaIds")
    if isinstance(raw_pids, list):
        for pid in raw_pids:
            clean_pid = _persona_intent_text(pid)
            if clean_pid:
                persona_ids.append(clean_pid)
    seen: set[str] = set()
    ordered: List[str] = []
    for persona_id in persona_ids:
        if persona_id and persona_id not in seen:
            ordered.append(persona_id)
            seen.add(persona_id)
    return ordered


# --- _persona_intent_agora_consulted_entries ---
def _persona_intent_agora_consulted_entries(
    session: Dict[str, Any],
    *,
    primary_persona_id: Optional[str],
    kind: str,
    mode: str,
    persona_ids: List[str],
    persona_names_by_id: Optional[Dict[str, str]] = None,
) -> List[Dict[str, str]]:
    hints_by_id: Dict[str, str] = {}
    candidate_ids: List[str] = []

    def _collect_from_list(items: Any) -> None:
        if not isinstance(items, list):
            return
        for raw in items:
            if isinstance(raw, str):
                clean = _persona_intent_text(raw)
                if clean:
                    candidate_ids.append(clean)
            elif isinstance(raw, Mapping):
                pid = _persona_intent_text(
                    raw.get("persona_id")
                    or raw.get("actorId")
                    or raw.get("actor_id")
                    or raw.get("participant_ref")
                    or raw.get("id")
                )
                if pid:
                    candidate_ids.append(pid)
                    hint = _persona_intent_text(raw.get("display_name") or raw.get("name") or raw.get("label"))
                    if hint and hint != pid:
                        hints_by_id[pid] = hint

    _collect_from_list(session.get("consulted_personas") or session.get("consultedPersonas"))
    _collect_from_list(session.get("participants"))

    meta = session.get("metadata") if isinstance(session.get("metadata"), Mapping) else {}
    panel_meta = meta.get("panel") if isinstance(meta.get("panel"), Mapping) else {}
    meeting_meta = meta.get("meeting") if isinstance(meta.get("meeting"), Mapping) else {}
    consult_meta = meta.get("consultation") if isinstance(meta.get("consultation"), Mapping) else {}

    _collect_from_list(panel_meta.get("participants"))
    _collect_from_list(meeting_meta.get("participants"))
    _collect_from_list(consult_meta.get("committee_participants"))
    _collect_from_list(consult_meta.get("actual_reviewers"))

    for pid in persona_ids:
        if pid and pid not in candidate_ids:
            candidate_ids.append(pid)

    deduped = list(dict.fromkeys([pid for pid in candidate_ids if pid]))
    non_primary = [pid for pid in deduped if pid != primary_persona_id]

    if non_primary:
        selected_ids = non_primary
    elif kind == "consultation" and mode in {"persona_panel", "gate_panel"}:
        selected_ids = ["persona-risk-officer"]
    else:
        selected_ids = deduped

    return _persona_intent_build_persona_entries(
        selected_ids,
        persona_names_by_id=persona_names_by_id,
        hints_by_id=hints_by_id,
    )


# --- _persona_intent_agora_item ---
def _persona_intent_agora_item(
    session: Dict[str, Any],
    *,
    persona_names_by_id: Optional[Dict[str, str]] = None,
) -> Optional[Dict[str, Any]]:
    cleaned_session, stripped_withheld = _persona_intent_strip_private_content(session)
    if not isinstance(cleaned_session, dict):
        return None
    session_id = _management_record_id(
        cleaned_session,
        "sessionId",
        "session_id",
        "id",
        "requestId",
        "request_id",
        "meeting_id",
    )
    if not session_id:
        return None
    status = _persona_intent_text(cleaned_session.get("status") or "unknown").lower() or "unknown"
    meta = cleaned_session.get("metadata") if isinstance(cleaned_session.get("metadata"), dict) else {}
    consult_meta = meta.get("consultation") if isinstance(meta.get("consultation"), dict) else {}
    panel_meta = meta.get("panel") if isinstance(meta.get("panel"), dict) else {}
    meeting_meta = meta.get("meeting") if isinstance(meta.get("meeting"), dict) else {}

    mode = _persona_intent_text(
        cleaned_session.get("mode")
        or cleaned_session.get("sessionType")
        or cleaned_session.get("session_type")
        or cleaned_session.get("consultation_type")
        or consult_meta.get("consultation_type")
        or cleaned_session.get("meeting_type")
        or meeting_meta.get("meeting_type")
        or "agora_session"
    )
    kind = _persona_intent_item_kind("agora_session", cleaned_session)

    messages = [message for message in (cleaned_session.get("messages") or []) if isinstance(message, dict)]
    latest_message_at = max(
        [
            _persona_intent_text(message.get("createdAt") or message.get("created_at"))
            for message in messages
            if _persona_intent_text(message.get("createdAt") or message.get("created_at"))
        ],
        default=None,
    )
    context_refs = [
        ref for ref in (cleaned_session.get("contextRefs") or cleaned_session.get("context_refs") or [])
        if isinstance(ref, dict)
    ]
    persona_ids = _persona_intent_agora_persona_ids(cleaned_session)
    primary_persona_id = (
        _persona_intent_text(
            cleaned_session.get("from_persona_id")
            or cleaned_session.get("chair_persona_id")
            or cleaned_session.get("persona_id")
            or (persona_ids[0] if persona_ids else "")
        )
        or None
    )
    primary_persona_label = (
        _persona_intent_persona_label(primary_persona_id, persona_names_by_id=persona_names_by_id)
        if primary_persona_id
        else None
    )

    consulted_entries = _persona_intent_agora_consulted_entries(
        cleaned_session,
        primary_persona_id=primary_persona_id,
        kind=kind,
        mode=mode,
        persona_ids=persona_ids,
        persona_names_by_id=persona_names_by_id,
    )
    all_persona_ids = list(
        dict.fromkeys(
            [
                pid
                for pid in [primary_persona_id, *persona_ids, *[e["persona_id"] for e in consulted_entries]]
                if pid
            ]
        )
    )
    persona_entries = _persona_intent_build_persona_entries(
        all_persona_ids,
        persona_names_by_id=persona_names_by_id,
    )

    topic = _persona_intent_text(
        cleaned_session.get("topic")
        or cleaned_session.get("agenda")
        or cleaned_session.get("title")
        or cleaned_session.get("task")
        or cleaned_session.get("task_summary")
        or cleaned_session.get("taskSummary")
        or meeting_meta.get("topic")
        or meta.get("task")
        or f"Agora {mode.replace('_', ' ')} session"
    )
    occurred_at = _persona_intent_timestamp(cleaned_session)
    item_id = f"agora_session:{session_id}"

    synthesis = cleaned_session.get("synthesis") if isinstance(cleaned_session.get("synthesis"), dict) else {}
    raw_proposals = (
        cleaned_session.get("proposals")
        if isinstance(cleaned_session.get("proposals"), list)
        else (synthesis.get("proposals") if isinstance(synthesis.get("proposals"), list) else [])
    )
    proposal_texts: List[str] = []
    for prop in raw_proposals:
        if isinstance(prop, str) and prop.strip():
            proposal_texts.append(prop.strip())
        elif isinstance(prop, Mapping):
            p_text = _persona_intent_text(
                prop.get("summary")
                or prop.get("title")
                or prop.get("proposed_action")
                or prop.get("action")
                or prop.get("description")
            )
            if not p_text:
                p_kind = _persona_intent_text(prop.get("kind"))
                p_target = _persona_intent_text(
                    prop.get("target_id")
                    or ((prop.get("downstream") or {}).get("id") if isinstance(prop.get("downstream"), Mapping) else "")
                    or ((prop.get("downstream") or {}).get("target") if isinstance(prop.get("downstream"), Mapping) else "")
                    or prop.get("proposal_id")
                )
                if p_kind or p_target:
                    p_text = f"{p_kind}: {p_target}".strip(": ")
            if p_text and p_text not in proposal_texts:
                proposal_texts.append(p_text)

    message_proposal = ""
    message_outcome = ""
    for msg in reversed(messages):
        msg_text = _persona_intent_text(
            msg.get("proposed_action") or msg.get("recommendation") or msg.get("content") or msg.get("text")
        )
        role = _persona_intent_text(msg.get("role")).lower()
        if msg_text:
            if not message_proposal and role in {"assistant", "chair", "reviewer", "persona", ""}:
                message_proposal = msg_text
            if not message_outcome and role in {"assistant", "chair", "reviewer", "system"}:
                message_outcome = msg_text

    gated_decision = panel_meta.get("gated_decision") if isinstance(panel_meta.get("gated_decision"), dict) else {}
    gated_type = _persona_intent_text(gated_decision.get("type") or cleaned_session.get("target_type"))
    gated_target = _persona_intent_text(
        gated_decision.get("id")
        or cleaned_session.get("target_ref")
        or cleaned_session.get("target_id")
    )
    target_action = ""
    if gated_type and gated_target:
        target_action = f"{gated_type.replace('_', ' ')} for {gated_target}"
    elif gated_type:
        target_action = f"{gated_type.replace('_', ' ')} review"

    proposed_action = _persona_intent_text(
        cleaned_session.get("proposed_action")
        or cleaned_session.get("proposedAction")
        or cleaned_session.get("recommendation")
        or synthesis.get("proposed_action")
        or synthesis.get("recommendation")
        or ("; ".join(proposal_texts) if proposal_texts else "")
        or message_proposal
        or target_action
        or topic
    )

    synth_summary = consult_meta.get("synthesis_summary") if isinstance(consult_meta.get("synthesis_summary"), dict) else {}
    outcome = _persona_intent_text(
        cleaned_session.get("outcome")
        or cleaned_session.get("decision")
        or synthesis.get("outcome")
        or synthesis.get("decision")
        or synthesis.get("summary")
        or consult_meta.get("outcome")
        or synth_summary.get("outcome")
        or message_outcome
        or status
    )
    decision = _persona_intent_text(
        cleaned_session.get("decision")
        or synthesis.get("decision")
        or synthesis.get("outcome")
        or consult_meta.get("outcome")
        or outcome
    )
    tools_used = _persona_intent_extract_tools_used(cleaned_session, persona_id=primary_persona_id)

    evidence_refs = _persona_intent_extract_string_list(
        cleaned_session.get("evidence_refs"),
        cleaned_session.get("evidenceRefs"),
         cleaned_session.get("service_evidence_refs"),
        consult_meta.get("evidence_refs"),
        synth_summary.get("evidence_refs"),
        context_refs,
    )
    risk_flags = _persona_intent_extract_string_list(
        cleaned_session.get("risk_flags"),
        cleaned_session.get("riskFlags"),
    )
    policy_violations = _persona_intent_extract_string_list(
        cleaned_session.get("policy_violations"),
        cleaned_session.get("policyViolations"),
    )

    title = _persona_intent_text(
        cleaned_session.get("title")
        or cleaned_session.get("task")
        or cleaned_session.get("task_summary")
        or cleaned_session.get("taskSummary")
        or topic
        or f"Agora session {session_id}"
    )
    summary = _persona_intent_compose_summary(
        title=title,
        topic=topic,
        proposed_action=proposed_action,
        outcome=outcome,
        explicit_summary=cleaned_session.get("summary"),
    )
    redaction = _persona_intent_redaction(
        ["private_memory", "persona_interpretation"],
        extra_withheld=stripped_withheld,
    )

    detail_path = (
        f"/management/meetings/{session_id}"
        if kind == "meeting"
        else (
            f"/api/v1/consultations/{cleaned_session.get('linked_session_id') or session_id}"
            if kind == "consultation"
            else None
        )
    )

    agora_summary = {
        "session_id": session_id,
        "kind": kind,
        "mode": mode,
        "status": status,
        "topic": topic or None,
        "proposed_action": proposed_action or None,
        "outcome": outcome or None,
        "decision": decision or None,
        "participant_count": max(
            len(cleaned_session.get("participants") or []),
            len(all_persona_ids),
        ),
        "context_ref_count": len(context_refs),
        "message_count": len(messages),
        "latest_message_at": latest_message_at,
        "persona_ids": all_persona_ids,
        "personas": persona_entries,
        "consulted_personas": consulted_entries,
        "tools_used": tools_used,
        "sse_topic": cleaned_session.get("sse_topic"),
    }
    return {
        "id": item_id,
        "intent_id": item_id,
        "kind": kind,
        "source_type": "agora_session",
        "source_id": session_id,
        "persona_id": primary_persona_id,
        "persona_name": primary_persona_label,
        "persona_display_name": primary_persona_label,
        "persona_label": primary_persona_label,
        "persona_ids": all_persona_ids,
        "personas": persona_entries,
        "persona_display_names": {e["persona_id"]: e["display_name"] for e in persona_entries},
        "intent": mode,
        "title": title,
        "topic": topic,
        "summary": summary,
        "user_intent_summary": summary,
        "proposed_action": proposed_action,
        "outcome": outcome,
        "decision": decision,
        "tools_used": tools_used,
        "tool_path": tools_used,
        "consulted_personas": consulted_entries,
        "consulted_persona_ids": [e["persona_id"] for e in consulted_entries],
        "consulted_persona_names": [e["display_name"] for e in consulted_entries],
        "evidence_refs": evidence_refs,
        "risk_flags": risk_flags,
        "policy_violations": policy_violations,
        "status": status,
        "created_at": cleaned_session.get("createdAt") or cleaned_session.get("created_at") or cleaned_session.get("started_at"),
        "updated_at": (
            cleaned_session.get("updatedAt")
            or cleaned_session.get("updated_at")
            or latest_message_at
            or cleaned_session.get("completed_at")
            or cleaned_session.get("ended_at")
            or cleaned_session.get("createdAt")
            or cleaned_session.get("created_at")
            or cleaned_session.get("started_at")
        ),
        "occurred_at": occurred_at,
        "agora": agora_summary,
        "withheld_fields": redaction["withheld_fields"],
        "withheld_reason_codes": redaction["reason_codes"],
        "redacted": True,
        "redaction": redaction,
        "route": f"/management/persona-intent?kind={kind}",
        "bff_detail_path": detail_path,
    }


# --- _persona_intent_enrich_consult_record ---
def _persona_intent_enrich_consult_record(
    session: Dict[str, Any],
    *,
    c_store: Any = None,
) -> Dict[str, Any]:
    if c_store is None:
        return session
    req_id = _persona_intent_text(
        session.get("request_id") or session.get("session_id") or session.get("id")
    )
    if not req_id:
        return session
    merged = dict(session)
    try:
        if hasattr(c_store, "get_request"):
            raw_req = c_store.get_request(req_id)
            if raw_req is not None:
                req_data = raw_req.model_dump(mode="json") if hasattr(raw_req, "model_dump") else dict(raw_req)
                for k in ("metadata", "evidence_refs", "task", "target_type", "target_id", "tenant_id", "consultation_type"):
                    if req_data.get(k) is not None and not merged.get(k):
                        merged[k] = req_data.get(k)
        if hasattr(c_store, "get_meeting"):
            raw_mtg = c_store.get_meeting(req_id)
            if isinstance(raw_mtg, Mapping):
                for k in ("meeting_type", "topic", "agenda", "outcome", "chair_persona_id", "participants", "synthesis", "proposals"):
                    if raw_mtg.get(k) is not None and not merged.get(k):
                        merged[k] = raw_mtg.get(k)
    except Exception:
        pass
    return merged


# --- _persona_intent_all_items ---
def _persona_intent_all_items(tenant_id: Optional[str] = None) -> tuple[
    List[Dict[str, Any]],
    List[Dict[str, Any]],
    List[Dict[str, Any]],
    List[Dict[str, Any]],
]:
    personas = _list_persona_records(tenant_id)
    persona_names_by_id: Dict[str, str] = {}
    for persona in personas:
        pid = _persona_intent_text(persona.get("persona_id") or persona.get("id"))
        if not pid:
            continue
        meta = persona.get("metadata") if isinstance(persona.get("metadata"), dict) else {}
        pname = _persona_intent_text(
            persona.get("display_name")
            or persona.get("displayName")
            or persona.get("name")
            or meta.get("display_name")
            or meta.get("name")
        )
        if pname:
            persona_names_by_id[pid] = pname

    items: List[Dict[str, Any]] = []
    persona_sessions: List[Dict[str, Any]] = []
    trainer_sessions: List[Dict[str, Any]] = []
    for persona in personas:
        persona_id = _persona_intent_text(persona.get("persona_id") or persona.get("id"))
        for session in _get_active_read_store().get_sessions_for_persona(persona_id) or []:
            persona_sessions.append(session)
            item = _persona_intent_trace_item(session, persona_names_by_id=persona_names_by_id)
            if item is not None:
                items.append(item)
        for session in _get_active_read_store().get_teaching_sessions_for_persona(persona_id) or []:
            trainer_sessions.append(session)
            item = _persona_intent_trainer_item(session, persona_names_by_id=persona_names_by_id)
            if item is not None:
                items.append(item)

    visible_persona_ids = {
        _persona_intent_text(persona.get("persona_id") or persona.get("id"))
        for persona in personas
        if _persona_intent_text(persona.get("persona_id") or persona.get("id"))
    }
    active_store = _get_active_read_store()
    op_port = getattr(active_store, "operations_consultation", None)
    c_store = None
    if op_port is not None and hasattr(op_port, "_consultation_store"):
        try:
            c_store = op_port._consultation_store()
        except Exception:
            c_store = None

    consult_records: List[Dict[str, Any]] = []
    if hasattr(active_store, "list_consult_requests"):
        try:
            consult_records = list(active_store.list_consult_requests() or [])
        except Exception:
            if c_store is None:
                raise
            consult_records = []
    if not consult_records and c_store is not None and hasattr(c_store, "list_requests"):
        try:
            for raw_req in c_store.list_requests() or []:
                req_dict = raw_req.model_dump(mode="json") if hasattr(raw_req, "model_dump") else dict(raw_req)
                if hasattr(op_port, "_project_service_request_record") and hasattr(op_port, "_project_consult_request_summary"):
                    projected = op_port._project_service_request_record(req_dict)
                    summary = op_port._project_consult_request_summary(projected)
                    consult_records.append(summary)
                else:
                    consult_records.append(req_dict)
        except Exception:
            pass
    if not consult_records and hasattr(active_store, "list_agora_sessions"):
        agora_sessions = list(active_store.list_agora_sessions() or [])
    else:
        agora_sessions = consult_records

    for session in agora_sessions:
        enriched_session = _persona_intent_enrich_consult_record(session, c_store=c_store)
        session_tenant = _persona_intent_text(enriched_session.get("tenant_id") or enriched_session.get("tenantId"))
        if tenant_id and session_tenant and session_tenant != tenant_id:
            continue
        referenced_persona_ids = _persona_intent_agora_persona_ids(enriched_session)
        if referenced_persona_ids and not all(
            persona_id in visible_persona_ids for persona_id in referenced_persona_ids
        ):
            # Agora session context is request-facing.  Do not disclose a
            # session when any referenced Persona lacks an explicit matching
            # tenant admission in the caller's directory.
            continue
        item = _persona_intent_agora_item(enriched_session, persona_names_by_id=persona_names_by_id)
        if item is not None:
            items.append(item)

    items.sort(
        key=lambda item: (
            str(item.get("occurred_at") or ""),
            str(item.get("id") or ""),
        ),
        reverse=True,
    )
    return items, persona_sessions, trainer_sessions, agora_sessions


# --- _persona_intent_filter_items ---
def _persona_intent_filter_items(
    items: List[Dict[str, Any]],
    *,
    kind: Optional[str] = None,
    source_type: Optional[str] = None,
    persona_id: Optional[str] = None,
    status: Optional[str] = None,
    intent: Optional[str] = None,
) -> List[Dict[str, Any]]:
    source_types = _persona_intent_source_filter(source_type)
    kinds = _persona_intent_kind_filter(
        kind,
        default_to_trade_intent=(source_types is None),
    )
    persona_ids = _persona_intent_csv_filter(persona_id)
    statuses = _persona_intent_csv_filter(status)
    intents = _persona_intent_csv_filter(intent)
    filtered = items
    if kinds:
        filtered = [
            item for item in filtered
            if str(item.get("kind") or "").lower() in kinds
        ]
    if source_types:
        filtered = [
            item for item in filtered
            if str(item.get("source_type") or item.get("sourceType") or "").lower() in source_types
        ]
    if persona_ids:
        filtered = [
            item for item in filtered
            if str(item.get("persona_id") or "").lower() in persona_ids
            or any(str(pid or "").lower() in persona_ids for pid in (item.get("persona_ids") or []))
            or any(str(pid or "").lower() in persona_ids for pid in (item.get("consulted_persona_ids") or []))
        ]
    if statuses:
        filtered = [
            item for item in filtered
            if str(item.get("status") or "").lower() in statuses
        ]
    if intents:
        filtered = [
            item for item in filtered
            if str(item.get("intent") or "").lower() in intents
            or any(token in str(item.get("summary") or "").lower() for token in intents)
            or any(token in str(item.get("title") or "").lower() for token in intents)
            or any(token in str(item.get("topic") or "").lower() for token in intents)
        ]
    return filtered


# --- _persona_intent_summary ---
def _persona_intent_summary(
    items: List[Dict[str, Any]],
    returned_count: int,
    *,
    all_items: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    by_source_type = _management_count_by(items, "source_type")
    by_kind = _management_count_by(items, "kind")
    available_by_kind = _management_count_by(all_items if all_items is not None else items, "kind")
    by_status = _management_count_by(items, "status")
    by_intent = _management_count_by(items, "intent")
    persona_ids = sorted(
        {
            str(pid)
            for item in items
            for pid in [item.get("persona_id"), *(item.get("persona_ids") or [])]
            if str(pid or "").strip()
        }
    )
    latest_at = max(
        [str(item.get("occurred_at") or "") for item in items if item.get("occurred_at")],
        default=None,
    )
    return {
        "total_items": len(items),
        "returned_items": returned_count,
        "trade_intent_count": by_kind.get("trade_intent", 0),
        "consultation_count": by_kind.get("consultation", 0),
        "meeting_count": by_kind.get("meeting", 0),
        "persona_trace_count": by_source_type.get("persona_trace", 0),
        "trainer_session_count": by_source_type.get("trainer_session", 0),
        "agora_session_count": by_source_type.get("agora_session", 0),
        "redacted_item_count": len([item for item in items if item.get("redacted")]),
        "persona_count": len(persona_ids),
        "persona_ids": persona_ids,
        "latest_at": latest_at,
        "by_kind": by_kind,
        "available_by_kind": available_by_kind,
        "by_source_type": by_source_type,
        "by_status": by_status,
        "by_intent": by_intent,
    }


# --- _persona_intent_surfaces ---
def _persona_intent_surfaces(
    *,
    snapshot_at: str,
) -> Dict[str, Any]:
    source_surfaces = {
        "personas": _dataset_surface_status("personas", snapshot_at=snapshot_at, service_surface_rules=True),
        "persona_sessions": _dataset_surface_status("sessions", snapshot_at=snapshot_at, service_surface_rules=True),
        "capability_snapshots": _dataset_surface_status("capability_snapshots", snapshot_at=snapshot_at, service_surface_rules=True),
        "teaching_sessions": _dataset_surface_status("teaching_sessions", snapshot_at=snapshot_at, service_surface_rules=True),
        "agora_sessions": _dataset_surface_status("agora_sessions", snapshot_at=snapshot_at, service_surface_rules=True),
    }
    persona_trace_surface = _aggregate_group_surface(
        "persona_traces",
        [
            source_surfaces["personas"],
            source_surfaces["persona_sessions"],
            source_surfaces["capability_snapshots"],
        ],
        snapshot_at=snapshot_at,
        unavailable_message="Persona trace intent summaries are unavailable.",
        degraded_message="Persona trace intent summaries are degraded because one or more source surfaces are degraded.",
    )
    persona_intent_surface = _aggregate_group_surface(
        "management_persona_intent",
        [
            persona_trace_surface,
            source_surfaces["teaching_sessions"],
            source_surfaces["agora_sessions"],
        ],
        snapshot_at=snapshot_at,
        unavailable_message="Persona Intent aggregate unavailable.",
        degraded_message="Persona Intent aggregate is degraded because one or more source surfaces are degraded.",
    )
    return {
        "management_persona_intent": persona_intent_surface,
        "persona_traces": persona_trace_surface,
        **source_surfaces,
    }


# --- _filter_audit_events_by_target ---
def _filter_audit_events_by_target(events: List[Dict[str, Any]], target_id: str) -> List[Dict[str, Any]]:
    return [
        event for event in events
        if str(event.get("target_id") or event.get("subject_id") or event.get("entity_id") or "") == target_id
    ]


# --- _try_register_persona_cron ---
def _try_register_persona_cron(persona_id: str) -> Optional[Dict[str, Any]]:
    """Register WORKFLOW_CATALOG as recurring OpenClaw cron jobs for *persona_id*.

    Best-effort: returns a summary dict on success, None on any error so that
    persona creation is never blocked by gateway unavailability.
    """
    try:
        from services.control_plane.cron.persona_cron_registrar import PersonaCronRegistrar
        registrar = PersonaCronRegistrar()
        result = registrar.register_for_persona(persona_id)
        return result.to_dict()
    except Exception:  # noqa: BLE001
        return None


# --- _persona_first_evaluation_readback_poll_seconds ---
def _persona_first_evaluation_readback_poll_seconds() -> float:
    raw = os.getenv(
        "PANTHEON_PERSONA_FIRST_EVALUATION_READBACK_POLL_SECONDS",
        "1",
    ).strip()
    try:
        return max(0.05, float(raw))
    except (TypeError, ValueError):
        return 1.0


# --- _register_persona_cron_required ---
def _register_persona_cron_required(
    persona_id: str,
    capital_pool_id: str,
    binding_id: str,
    *,
    runtime_id: Optional[str] = None,
    runtime_binding_id: Optional[str] = None,
    deadline: Optional[float] = None,
    timeout_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    """Register and authoritatively read back the required evaluation schedule."""
    from services.control_plane.cron.persona_cron_registrar import PersonaCronRegistrar

    start_time = time.monotonic()
    if deadline is not None:
        operation_deadline = float(deadline)
    elif timeout_seconds is not None:
        operation_deadline = start_time + float(timeout_seconds)
    else:
        lease_seconds = max(
            30.0,
            float(os.getenv("PANTHEON_PERSONA_PROVISIONING_LEASE_SECONDS", "180")),
        )
        operation_deadline = start_time + max(
            0.0, lease_seconds - DEFAULT_HTTP_RESPONSE_ALLOWANCE_SECONDS
        )

    if time.monotonic() >= operation_deadline:
        raise TimeoutError("schedule deadline exceeded before cron registration")

    registrar = PersonaCronRegistrar()
    result = registrar.register_for_persona(
        persona_id,
        capital_pool_id=capital_pool_id,
        workflow_ids=[_PERSONA_FIRST_EVALUATION_WORKFLOW_ID],
        runtime_id=runtime_id,
        runtime_binding_id=runtime_binding_id,
        persona_capital_binding_id=binding_id,
        deadline=operation_deadline,
    )
    body = result.to_dict()
    if body.get("mode") != "gateway_rpc":
        raise RuntimeError("first-evaluation schedule authority is unavailable (dry-run refused)")
    if body.get("failed"):
        raise RuntimeError(f"cron registration failed: {body['failed']}")

    runtime = registrar._get_runtime(
        timeout_seconds=max(0.001, operation_deadline - time.monotonic())
    )
    authoritative_job = None
    readback_attempts = 0
    last_readback_error = ""
    if runtime is not None:
        poll_seconds = _persona_first_evaluation_readback_poll_seconds()
        configured_readback_timeout = _persona_first_evaluation_readback_timeout_seconds()
        if "PANTHEON_PERSONA_FIRST_EVALUATION_READBACK_TIMEOUT_SECONDS" in os.environ:
            readback_deadline = min(operation_deadline, time.monotonic() + configured_readback_timeout)
        else:
            readback_deadline = operation_deadline

        while True:
            readback_attempts += 1
            now = time.monotonic()
            if now > readback_deadline and readback_attempts > 1:
                break
            try:
                authoritative_job = registrar.get_first_evaluation_registration(
                    persona_id,
                    runtime=runtime,
                    runtime_id=runtime_id,
                    runtime_binding_id=runtime_binding_id,
                    capital_pool_id=capital_pool_id,
                    persona_capital_binding_id=binding_id,
                    deadline=readback_deadline,
                )
            except Exception as exc:  # noqa: BLE001
                last_readback_error = str(exc) or exc.__class__.__name__
                authoritative_job = None

            if authoritative_job is not None:
                # Disallow late success after readback deadline has expired
                if time.monotonic() > readback_deadline:
                    authoritative_job = None
                    last_readback_error = "authoritative readback completed after deadline expired"
                break
            remaining_seconds = readback_deadline - time.monotonic()
            if remaining_seconds <= 0:
                break
            time.sleep(min(poll_seconds, remaining_seconds))
    else:
        last_readback_error = "authoritative cron runtime unavailable"
    if authoritative_job is None:
        suffix = f" after {readback_attempts} attempts"
        if last_readback_error:
            suffix = f"{suffix}: {last_readback_error}"
        raise RuntimeError(
            f"first-evaluation schedule failed authoritative readback{suffix}"
        )
    if time.monotonic() > operation_deadline:
        raise TimeoutError("schedule deadline exceeded during authoritative readback")
    body["authoritative_readback"] = _build_schedule_readback(
        registrar, persona_id, authoritative_job, runtime_id, runtime_binding_id, capital_pool_id, binding_id, readback_attempts
    )
    return body


def _build_schedule_readback(
    registrar: Any, persona_id: str, job: Mapping[str, Any], runtime_id: Optional[str],
    runtime_binding_id: Optional[str], capital_pool_id: Optional[str],
    persona_capital_binding_id: Optional[str], readback_attempts: int = 1,
) -> Dict[str, Any]:
    event = registrar._decode_job_event(dict(job)) or {}
    return {
        "persona_id": persona_id, "workflow_id": _PERSONA_FIRST_EVALUATION_WORKFLOW_ID,
        "runtime_id": runtime_id, "runtime_binding_id": runtime_binding_id,
        "capital_pool_id": capital_pool_id, "persona_capital_binding_id": persona_capital_binding_id,
        "registered": True, "job_id": job.get("id"), "job_name": job.get("name"),
        "request_id": event.get("request_id"), "schedule": deepcopy(job.get("schedule")),
        "session_target": job.get("sessionTarget"), "readback_attempts": readback_attempts,
        "observed_at": utc_now(),
    }


# --- _remove_persona_cron_required ---
def _remove_persona_cron_required(
    persona_id: str,
    *,
    deadline: Optional[float] = None,
    timeout_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    """Remove first-evaluation owner rows and require authoritative absence."""
    from services.control_plane.cron.persona_cron_registrar import PersonaCronRegistrar

    result = PersonaCronRegistrar().remove_first_evaluation_registration(
        persona_id,
        deadline=deadline,
        timeout_seconds=timeout_seconds,
    )
    if result.get("registered") is not False:
        raise RuntimeError("first-evaluation schedule removal lacks zero-owner readback")
    return result


# --- _try_bootstrap_persona_ooda_packet ---
def _try_bootstrap_persona_ooda_packet(persona_id: str) -> Optional[Dict[str, Any]]:
    """Create and persist the initial open OODA loop packet for *persona_id*.

    Best-effort: returns the packet dict on success, None on any error.
    """
    try:
        from persona_ooda_bootstrap import bootstrap_persona_ooda_packet  # type: ignore[import]
        return bootstrap_persona_ooda_packet(persona_id)
    except Exception:  # noqa: BLE001
        return None


# --- _persona_readback_snapshot ---
def _persona_readback_snapshot() -> Tuple[
    Optional[Dict[str, Dict[str, Any]]],
    Optional[Any],
    Optional[List[Dict[str, Any]]],
]:
    """Fetch owner readbacks off the async event loop for Persona projections.

    A failed batch read is ``None`` (unknown), never an empty authoritative
    result: the evaluator then reads that owner directly per Persona.
    """
    all_bindings: Optional[Dict[str, Dict[str, Any]]] = {}
    try:
        client = _runtime_manager_client()
        for binding in client.list_all():
            binding_id = binding.get("binding_id") or binding.get("id")
            if binding_id:
                all_bindings[str(binding_id)] = binding
    except Exception as exc:
        all_bindings = None
        log.warning("Failed to batch list runtime bindings: %s", exc)

    all_cron_registrations: Optional[Any] = None
    try:
        from services.control_plane.cron.persona_cron_registrar import PersonaCronRegistrar

        registrar = PersonaCronRegistrar()
        runtime = None if registrar._dry_run else registrar._get_runtime()
        if runtime is not None:
            all_cron_registrations = registrar._list_jobs(runtime)
    except Exception as exc:
        log.warning("Failed to batch list persona cron registrations: %s", exc)
    monitoring_sessions: Optional[List[Dict[str, Any]]] = None
    try:
        monitoring_sessions = (
            _get_active_read_store().list_authoritative_paper_runtime_monitoring_sessions()
        )
    except Exception as exc:
        log.warning("Failed to batch list paper worker sessions: %s", exc)
    return all_bindings, all_cron_registrations, monitoring_sessions


# --- _reconcile_paper_enrollment_once ---
_PERSONA_PROVISIONING_ORPHAN_SKIP: Set[str] = set()
_PERSONA_ENROLLMENT_POST_SUCCEEDED_ATTEMPT_AT: Dict[Tuple[str, str], str] = {}
_TRANSIENT_PAPER_ENROLLMENT_BINDING_REASONS = frozenset({
    "paper_runtime_binding_not_active",
    "paper_capital_binding_not_active",
    "runtime_binding_reader_failed",
})


def _persona_owner_supports_paper_enrollment(owner: Any) -> bool:
    return (
        owner is not None
        and callable(getattr(owner, "get_persona", None))
        and callable(getattr(owner, "advance_lifecycle_governed", None))
        and callable(getattr(owner, "get_strategy_pool", None))
        and callable(getattr(owner, "seed_strategy_pool", None))
        and callable(getattr(owner, "get_harness", None))
        and callable(getattr(owner, "initialize_harness", None))
    )


def _is_non_trading_paper_enrollment_record(
    record: ProvisioningRecord,
    *,
    persona_owner: Any = None,
) -> bool:
    """True when a provisioning record belongs to a non-trading persona or trader servant paper book.

    Reuses ``fleet_classification.is_non_trading_persona`` (``persona_class`` ``agora_servant``)
    and ``book_kind`` ``trader_servant_paper_book`` without introducing a second list of
    non-trading persona classes.
    """
    raw_payload = getattr(record, "request_payload", None)
    payload = raw_payload if isinstance(raw_payload, Mapping) else {}
    raw_result = getattr(record, "result", None)
    result = raw_result if isinstance(raw_result, Mapping) else {}
    raw_references = getattr(record, "references", None)
    references = raw_references if isinstance(raw_references, Mapping) else {}
    to_dict = getattr(record, "to_dict", None)
    record_dict = to_dict() if callable(to_dict) else {}
    if _fleet_cls.is_non_trading_persona(payload) or (
        isinstance(record_dict, Mapping) and _fleet_cls.is_non_trading_persona(record_dict)
    ):
        return True
    for container in (
        payload,
        payload.get("paper_book") if isinstance(payload.get("paper_book"), Mapping) else {},
        result,
        references,
    ):
        if str(container.get("book_kind") or "").strip().lower() == "trader_servant_paper_book":
            return True
    if (
        str(getattr(record, "idempotency_key", None) or "").strip().startswith("trader-paper-book:")
        or str(payload.get("mandate") or "").strip().lower() == "user_private_agora_servant_paper_book"
    ):
        return True
    owner = persona_owner
    if owner is None:
        try:
            owner = _get_active_write_owner()
        except Exception:
            owner = None
    getter = getattr(owner, "get_persona", None) if owner is not None else None
    persona_id = str(getattr(record, "persona_id", None) or "").strip()
    if callable(getter) and persona_id:
        try:
            persona = getter(persona_id)
        except Exception:
            persona = None
        if isinstance(persona, Mapping):
            if _fleet_cls.is_non_trading_persona(persona):
                return True
            meta = persona.get("metadata") if isinstance(persona.get("metadata"), Mapping) else {}
            paper_book = meta.get("paper_book") if isinstance(meta.get("paper_book"), Mapping) else {}
            if (
                str(meta.get("book_kind") or paper_book.get("book_kind") or "").strip().lower()
                == "trader_servant_paper_book"
            ):
                return True
    return False


def _is_paper_enrollment_record_actionable(
    record: ProvisioningRecord,
    now: datetime,
    retry_seconds: int,
    *,
    persona_owner: Any = None,
) -> bool:
    if record.state not in {"provisioning", "succeeded"}:
        return False
    if _is_non_trading_paper_enrollment_record(record, persona_owner=persona_owner):
        return False
    existing = (record.references or {}).get("paper_enrollment")
    if enrollment_settled(existing):
        return False
    if not isinstance(existing, Mapping):
        return True
    status = str(existing.get("status") or "").strip().lower()
    reason = str(existing.get("reason") or "").strip()
    attempted_at = (
        str(existing.get("attempted_at") or "").strip()
        or str(record.updated_at or "").strip()
    )
    if status == "not_eligible":
        if reason not in _TRANSIENT_PAPER_ENROLLMENT_BINDING_REASONS:
            return False
        throttled = {"status": "unavailable", "attempted_at": attempted_at}
        if record.state == "provisioning":
            return retry_due(throttled, now, retry_seconds)
        key = (record.tenant_id, record.idempotency_key)
        if _PERSONA_ENROLLMENT_POST_SUCCEEDED_ATTEMPT_AT.get(key) == attempted_at:
            return retry_due(throttled, now, retry_seconds)
        readback = (record.references or {}).get("authoritative_readback")
        readback_at = (
            str(readback.get("observed_at") or "").strip()
            if isinstance(readback, Mapping)
            else ""
        )
        recorded_at = (
            str((record.result or {}).get("recorded_at") or "").strip()
            if isinstance(record.result, Mapping)
            else ""
        )
        succeeded_dt = _parse_rfc3339(readback_at or recorded_at)
        attempt_dt = _parse_rfc3339(attempted_at)
        if attempt_dt is not None and (succeeded_dt is None or attempt_dt > succeeded_dt):
            return retry_due(throttled, now, retry_seconds)
        return True
    if status in {"refused", "unavailable", "enrolled"}:
        return retry_due({**existing, "attempted_at": attempted_at}, now, retry_seconds)
    return True


def _provisioning_records_in_states(states: tuple[str, ...]) -> List[ProvisioningRecord]:
    store = _persona_provisioning_store()
    read = getattr(store, "list_in_states", None)
    return read(states) if callable(read) else [r for r in store.list_all() if r.state in states]


def _is_active_provisioned_trader_paper_book_record(record: ProvisioningRecord) -> bool:
    """True for a non-retired, non-replacing trader servant paper book ledger row.

    Checks ``trader_paper_book.is_trader_paper_book_ledger_record`` directly (and
    explicit ``book_kind == 'trader_servant_paper_book'`` markers) so that the
    separate ``_reconcile_paper_risk_policy_renewal_once`` exclusion hook stays
    unaffected while ``_reconcile_paper_enrollment_once`` renews the servant
    book's P-4 paper risk policy approval without running strategy-pool enrollment.
    """
    if record.state not in {"succeeded", "provisioning"}:
        return False
    if not str(getattr(record, "tenant_id", None) or "").strip():
        return False
    if not str(getattr(record, "persona_id", None) or "").strip():
        return False
    if not str(getattr(record, "idempotency_key", None) or "").strip():
        return False
    references = getattr(record, "references", None)
    refs = references if isinstance(references, Mapping) else {}
    if isinstance(refs.get("retirement"), Mapping):
        return False
    if str(getattr(record, "current_step", None) or "").strip() == "trader_paper_book_generation_started":
        return False
    from .trader_paper_book import is_trader_paper_book_ledger_record

    if is_trader_paper_book_ledger_record(record):
        return True
    raw_payload = getattr(record, "request_payload", None)
    payload = raw_payload if isinstance(raw_payload, Mapping) else {}
    raw_result = getattr(record, "result", None)
    result = raw_result if isinstance(raw_result, Mapping) else {}
    for container in (
        payload,
        payload.get("paper_book") if isinstance(payload.get("paper_book"), Mapping) else {},
        result,
        refs,
    ):
        if str(container.get("book_kind") or "").strip().lower() == "trader_servant_paper_book":
            return True
    return False


def _trader_paper_book_pool_id_for_record(record: ProvisioningRecord) -> str:
    """Resolve the active generation's paper CapitalPool id for a trader paper book row."""
    raw_result = getattr(record, "result", None)
    if isinstance(raw_result, Mapping):
        pool_id = str(raw_result.get("capital_pool_id") or "").strip()
        if pool_id:
            return pool_id
    raw_refs = getattr(record, "references", None)
    if isinstance(raw_refs, Mapping):
        gen_marker = raw_refs.get("book_generation")
        if isinstance(gen_marker, Mapping):
            pool_id = str(gen_marker.get("capital_pool_id") or "").strip()
            if pool_id:
                return pool_id
    from .trader_paper_book import (
        trader_paper_book_generation,
        trader_paper_book_generation_ids,
    )

    generation = trader_paper_book_generation(record)
    return trader_paper_book_generation_ids(
        record.tenant_id,
        record.persona_id,
        generation,
    ).capital_pool_id


def _trader_paper_book_binding_id_for_record(record: ProvisioningRecord) -> str:
    """Resolve the active generation's paper PersonaCapitalBinding id for a trader paper book row."""
    raw_result = getattr(record, "result", None)
    if isinstance(raw_result, Mapping):
        binding_id = str(raw_result.get("persona_capital_binding_id") or "").strip()
        if binding_id:
            return binding_id
    raw_refs = getattr(record, "references", None)
    if isinstance(raw_refs, Mapping):
        gen_marker = raw_refs.get("book_generation")
        if isinstance(gen_marker, Mapping):
            binding_id = str(gen_marker.get("persona_capital_binding_id") or "").strip()
            if binding_id:
                return binding_id
    from .trader_paper_book import (
        trader_paper_book_generation,
        trader_paper_book_generation_ids,
    )

    generation = trader_paper_book_generation(record)
    return trader_paper_book_generation_ids(
        record.tenant_id,
        record.persona_id,
        generation,
    ).persona_capital_binding_id


def _reconcile_trader_paper_book_risk_policy_renewal(
    record: ProvisioningRecord,
    *,
    now: datetime,
) -> Optional[Dict[str, Any]]:
    """Renew an expiring or expired P-4 paper risk-policy approval for a trader paper book.

    Lease-guarded on the book's ledger row and idempotent per previous approval id.
    A book whose approval validity is above the renewal threshold costs no owner call
    once ``references.paper_risk_policy_renewal.next_check_at`` is recorded. Never
    publishes a strategy-pool envelope and never touches canary or live paths.
    """
    from ..persona_provisioning_coordinator import PAPER_RISK_RENEWAL_REFERENCE

    refs = record.references if isinstance(record.references, Mapping) else {}
    if not PersonaProvisioningCoordinator.paper_risk_renewal_due(
        refs.get(PAPER_RISK_RENEWAL_REFERENCE), now
    ):
        return None
    store = _persona_provisioning_store()
    coordinator = _chain_paper_capital_coordinator(record.tenant_id)
    active = store.acquire(
        record.tenant_id,
        record.idempotency_key,
        lease_owner=coordinator.lease_owner,
        lease_seconds=coordinator.lease_seconds,
    )
    if active is None:
        return None
    outcome: Optional[Dict[str, Any]] = None
    try:
        if not _is_active_provisioned_trader_paper_book_record(active):
            return None
        if not PersonaProvisioningCoordinator.paper_risk_renewal_due(
            (active.references or {}).get(PAPER_RISK_RENEWAL_REFERENCE), now
        ):
            return None
        pool_id = _trader_paper_book_pool_id_for_record(active)
        binding_id = _trader_paper_book_binding_id_for_record(active)
        try:
            outcome = coordinator.renew_paper_risk_policy_approval(
                tenant_id=active.tenant_id,
                persona_id=active.persona_id,
                pool_id=pool_id,
                now=now,
            )
        except Exception as exc:  # noqa: BLE001 - retried on next due check; old approval stays in place
            outcome = {
                "status": "governance_unavailable",
                "capital_pool_id": pool_id,
                "reason": f"{exc.__class__.__name__}: {exc}"[:300],
            }
        if outcome.get("status") in {"redraft_requested", "renewal_unresolved"}:
            try:
                repair = coordinator.repair_paper_pool_risk_policy(
                    tenant_id=active.tenant_id,
                    persona_id=active.persona_id,
                    capital_pool_id=pool_id,
                    binding_id=binding_id,
                    requested_by="paper-risk-policy-renewal",
                )
                after_res = repair.get("after_resolution") if isinstance(repair, Mapping) else None
                owner_req = (
                    repair.get("owner_decision_request") if isinstance(repair, Mapping) else None
                )
                if (
                    isinstance(owner_req, Mapping)
                    and owner_req.get("paper_gate_status") == "decided_approved_by_automated_gate"
                    and not (isinstance(after_res, Mapping) and after_res.get("resolved") is True)
                ):
                    approved_id = str(owner_req.get("governance_proposal_id") or "").strip() or None
                    candidate_version = (
                        str(owner_req.get("candidate_risk_policy_version") or "").strip() or None
                    )
                    repair = coordinator.repair_paper_pool_risk_policy(
                        tenant_id=active.tenant_id,
                        persona_id=active.persona_id,
                        capital_pool_id=pool_id,
                        binding_id=binding_id,
                        requested_by="paper-risk-policy-renewal",
                        approval_decision_id=approved_id,
                        risk_policy_version=candidate_version,
                    )
                    after_res = (
                        repair.get("after_resolution") if isinstance(repair, Mapping) else None
                    )
                if isinstance(after_res, Mapping) and after_res.get("resolved") is True:
                    old_approval_id = str(outcome.get("approval_id") or "").strip()
                    repaired_id = str(
                        after_res.get("profile_mapping_approval_id") or ""
                    ).strip()
                    outcome["status"] = "renewed"
                    if repaired_id:
                        outcome["approval_id"] = repaired_id
                        outcome["renewed_approval_id"] = repaired_id
                    repair_renewal = (
                        repair.get("approval_renewal") if isinstance(repair, Mapping) else None
                    )
                    refreshed_expires_at = ""
                    if (
                        isinstance(repair_renewal, Mapping)
                        and repair_renewal.get("status") == "renewed"
                        and repair_renewal.get("approval_expires_at")
                    ):
                        refreshed_expires_at = str(repair_renewal["approval_expires_at"])
                    elif repaired_id:
                        try:
                            decision_obj = coordinator._governance_approval_reader().get(repaired_id)
                            if isinstance(decision_obj, Mapping) and decision_obj.get("expires_at"):
                                refreshed_expires_at = str(decision_obj["expires_at"])
                        except Exception:  # noqa: BLE001
                            refreshed_expires_at = ""
                    if refreshed_expires_at:
                        outcome["approval_expires_at"] = refreshed_expires_at
                    elif repaired_id and repaired_id != old_approval_id:
                        outcome.pop("approval_expires_at", None)
                outcome["redraft"] = (
                    (repair.get("owner_decision_request") or {}).get("governance_proposal_status")
                    if isinstance(repair, Mapping)
                    else None
                ) or ("repaired" if outcome.get("status") == "renewed" else "unresolved")
            except Exception as exc:  # noqa: BLE001
                outcome["redraft"] = f"redraft_failed: {exc}"[:200]
        now_str = now.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        next_check_dt = coordinator._renewal_next_check(outcome, now)
        next_check_str = (
            next_check_dt.astimezone(timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
        previous = active.references.get(PAPER_RISK_RENEWAL_REFERENCE)
        previous = previous if isinstance(previous, Mapping) else {}
        attempted = outcome.get("status") not in {"not_due", "not_applicable"}
        decided = outcome.get("status") in {"renewed", "gate_rejected"}
        active.references[PAPER_RISK_RENEWAL_REFERENCE] = {
            "status": outcome.get("status"),
            "checked_at": now_str,
            "next_check_at": next_check_str,
            "approval_id": outcome.get("approval_id"),
            "approval_expires_at": outcome.get("approval_expires_at"),
            "last_attempt_at": now_str if attempted else previous.get("last_attempt_at"),
            "last_decision_at": now_str if decided else previous.get("last_decision_at"),
            **({"reason": outcome["reason"]} if outcome.get("reason") else {}),
            **({"redraft": outcome["redraft"]} if outcome.get("redraft") else {}),
        }
    finally:
        store.release(
            active,
            lease_owner=coordinator.lease_owner,
            lease_seconds=coordinator.lease_seconds,
        )
    return outcome


def _reconcile_paper_enrollment_once() -> int:
    """Enrol already paper-provisioned personas through the provisioning ledger.

    Lease-guarded and GET-first inside the coordinator, so safe under restart
    and concurrent replicas.  Failures stay a readable readback on the record.
    Trader servant paper books skip strategy-pool enrollment (0 refusals/day)
    while still renewing their expiring or expired P-4 paper risk approvals.
    """

    owner = _get_active_write_owner()
    if not _persona_owner_supports_paper_enrollment(owner):
        return 0
    enrolled = 0
    try:
        records = _provisioning_records_in_states(("provisioning", "succeeded"))
    except Exception as exc:
        log.warning("Paper enrollment could not list provisioning ledger: %s", exc)
        return 0
    now = datetime.now(timezone.utc)
    retry_seconds = max(
        0, int(os.getenv("PANTHEON_PERSONA_ENROLLMENT_RETRY_SECONDS", "600"))
    )
    for record in records:
        if not _is_paper_enrollment_record_actionable(
            record, now, retry_seconds, persona_owner=owner
        ):
            if _is_active_provisioned_trader_paper_book_record(record):
                try:
                    outcome = _reconcile_trader_paper_book_risk_policy_renewal(
                        record, now=now
                    )
                    if isinstance(outcome, Mapping) and outcome.get("status") == "renewed":
                        enrolled += 1
                except Exception as exc:
                    log.warning(
                        "Trader paper book risk policy renewal failed for %s: %s",
                        record.persona_id,
                        exc,
                    )
            continue
        try:
            coordinator = PersonaProvisioningCoordinator(
                store=_persona_provisioning_store(),
                transport=_PersonaOwnerHttpTransport(tenant_id=record.tenant_id),
                schedule_registrar=_register_persona_cron_required,
                lease_owner=f"paper-enrollment:{uuid.uuid4().hex}",
                lease_seconds=max(
                    30,
                    int(os.getenv("PANTHEON_PERSONA_PROVISIONING_LEASE_SECONDS", "180")),
                ),
                actor_id=PERSONA_OWNER_SERVICE_ACTOR_ID,
                runtime_binding_reader=_runtime_bindings_for_case,
                governance_actor_id=os.getenv(
                    "PANTHEON_PERSONA_GOVERNANCE_ACTOR_ID",
                    "pantheon-dev-paper-provisioner",
                ),
            )
            updated = coordinator.reconcile_paper_enrollment(record)
            if record.state == "succeeded":
                post_enrollment = (updated.references or {}).get("paper_enrollment")
                if isinstance(post_enrollment, Mapping):
                    post_attempt = (
                        str(post_enrollment.get("attempted_at") or "").strip()
                        or str(updated.updated_at or "").strip()
                    )
                    if post_attempt:
                        _PERSONA_ENROLLMENT_POST_SUCCEEDED_ATTEMPT_AT[
                            (record.tenant_id, record.idempotency_key)
                        ] = post_attempt
            enrolled += 1
        except Exception as exc:
            log.warning(
                "Paper enrollment reconcile failed for %s: %s", record.persona_id, exc
            )
    return enrolled


# --- paper risk renewal liveness & outcome state (in-memory only; no stored field, table or job) ---
PAPER_RISK_RENEWAL_STALE_SECONDS = 30 * 60
PAPER_RISK_RENEWAL_EXPIRING_SOON_SECONDS = 4 * 60 * 60
PAPER_RISK_RENEWAL_HEALTHY_STATUSES = frozenset({"not_due", "renewed", "not_applicable"})
_PAPER_RISK_RENEWAL_STATE_LOCK = threading.Lock()
_PAPER_RISK_RENEWAL_PROCESS_STARTED_AT = datetime.now(timezone.utc)
_PAPER_RISK_RENEWAL_STARTUP_PROPOSER_CHECKED = False
_PAPER_RISK_RENEWAL_STATE: Dict[str, Any] = {
    "last_completed_at": None,
    "last_error": None,
    "abandoned_passes": 0,
    "pools": {},
}


def _sanitize_renewal_text(value: Any, *, limit: int = 300) -> Optional[str]:
    text = str(value or "").strip()
    if not text:
        return None
    text = re.sub(r"(?i)(bearer\s+)\S+", r"\1[redacted]", text)
    return text[:limit]


def _parse_renewal_timestamp(value: Any) -> Optional[datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _check_paper_risk_renewal_proposer_on_startup() -> bool:
    """Check renewal proposer config once at BFF startup; log missing variable names only."""
    global _PAPER_RISK_RENEWAL_STARTUP_PROPOSER_CHECKED
    from ..persona_provisioning_coordinator import renewal_proposer_missing_env_vars

    missing = renewal_proposer_missing_env_vars()
    should_log = False
    with _PAPER_RISK_RENEWAL_STATE_LOCK:
        if not _PAPER_RISK_RENEWAL_STARTUP_PROPOSER_CHECKED:
            _PAPER_RISK_RENEWAL_STARTUP_PROPOSER_CHECKED = True
            should_log = bool(missing)
    if should_log:
        log.warning(
            "Paper risk policy renewal proposer is not configured at startup; "
            "renewals cannot run (missing: %s)",
            ", ".join(missing),
        )
    return not missing


def _record_paper_risk_renewal_check(
    persona_id: str,
    *,
    error: Optional[str] = None,
    reference: Optional[Mapping[str, Any]] = None,
) -> None:
    stamp = datetime.now(timezone.utc)
    ref = reference if isinstance(reference, Mapping) else {}
    status = _sanitize_renewal_text(ref.get("status"), limit=80)
    reason = _sanitize_renewal_text(ref.get("reason"), limit=300)
    approval_expires_at = _sanitize_renewal_text(ref.get("approval_expires_at"), limit=64)
    next_check_at = _sanitize_renewal_text(ref.get("next_check_at"), limit=64)
    pool_error = _sanitize_renewal_text(error, limit=200)
    if not pool_error and status and status not in PAPER_RISK_RENEWAL_HEALTHY_STATUSES:
        pool_error = status
    with _PAPER_RISK_RENEWAL_STATE_LOCK:
        _PAPER_RISK_RENEWAL_STATE["pools"][persona_id] = {
            "checked_at": stamp,
            "error": pool_error,
            "status": status,
            "reason": reason,
            "approval_expires_at": approval_expires_at,
            "next_check_at": next_check_at,
        }


def _record_paper_risk_renewal_pass_completed() -> None:
    with _PAPER_RISK_RENEWAL_STATE_LOCK:
        _PAPER_RISK_RENEWAL_STATE["last_completed_at"] = datetime.now(timezone.utc)
        _PAPER_RISK_RENEWAL_STATE["last_error"] = None


def paper_risk_renewal_status(now: Optional[datetime] = None) -> Dict[str, Any]:
    """Read-only liveness and outcome status of the renewal check (surfaced on /bff/healthz; never a gate)."""
    from ..persona_provisioning_coordinator import renewal_proposer_missing_env_vars

    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)

    def fmt(value: Optional[datetime]) -> Optional[str]:
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if value else None

    with _PAPER_RISK_RENEWAL_STATE_LOCK:
        last = _PAPER_RISK_RENEWAL_STATE["last_completed_at"]
        pools = {k: dict(v) for k, v in _PAPER_RISK_RENEWAL_STATE["pools"].items()}
        error = _PAPER_RISK_RENEWAL_STATE["last_error"]
        abandoned = int(_PAPER_RISK_RENEWAL_STATE["abandoned_passes"])
    reference = last or _PAPER_RISK_RENEWAL_PROCESS_STARTED_AT
    limit = timedelta(seconds=PAPER_RISK_RENEWAL_STALE_SECONDS)
    expiring_limit = timedelta(seconds=PAPER_RISK_RENEWAL_EXPIRING_SOON_SECONDS)
    missing_proposer_vars = list(renewal_proposer_missing_env_vars())
    proposer_configured = len(missing_proposer_vars) == 0

    pool_payloads: Dict[str, Dict[str, Any]] = {}
    any_pool_degraded = False
    for key, value in sorted(pools.items()):
        status = value.get("status")
        pool_error = value.get("error")
        if not pool_error and status and status not in PAPER_RISK_RENEWAL_HEALTHY_STATUSES:
            pool_error = status
        expires_dt = _parse_renewal_timestamp(value.get("approval_expires_at"))
        expiring_without_renewal = bool(
            expires_dt is not None
            and status not in {"renewed", "not_applicable"}
            and (expires_dt - now) < expiring_limit
        )
        if pool_error or expiring_without_renewal:
            any_pool_degraded = True
        entry: Dict[str, Any] = {
            "last_checked_at": fmt(value["checked_at"]),
            "stale": (now - value["checked_at"]) > limit,
            "status": status,
            "reason": value.get("reason"),
            "approval_expires_at": value.get("approval_expires_at"),
            "next_check_at": value.get("next_check_at"),
            "expiring_without_renewal": expiring_without_renewal,
        }
        if pool_error:
            entry["error"] = pool_error
        pool_payloads[key] = entry

    degraded = bool(error or not proposer_configured or any_pool_degraded)
    return {
        "last_completed_check_at": fmt(last),
        "stale": (now - reference) > limit,
        "stale_after_seconds": PAPER_RISK_RENEWAL_STALE_SECONDS,
        "last_error": error,
        "abandoned_passes": abandoned,
        "proposer_configured": proposer_configured,
        **({"missing_proposer_env": missing_proposer_vars} if missing_proposer_vars else {}),
        "degraded": degraded,
        "pools": pool_payloads,
    }


def _reset_paper_risk_renewal_state_for_tests() -> None:
    global _PAPER_RISK_RENEWAL_PROCESS_STARTED_AT, _PAPER_RISK_RENEWAL_STARTUP_PROPOSER_CHECKED
    with _PAPER_RISK_RENEWAL_STATE_LOCK:
        _PAPER_RISK_RENEWAL_PROCESS_STARTED_AT = datetime.now(timezone.utc)
        _PAPER_RISK_RENEWAL_STARTUP_PROPOSER_CHECKED = False
        _PAPER_RISK_RENEWAL_STATE.update(
            {"last_completed_at": None, "last_error": None, "abandoned_passes": 0, "pools": {}}
        )


def _reconcile_paper_risk_policy_renewal_once() -> int:
    """Renew gate-approved paper risk-policy approvals before they lapse (no operator call).

    A record whose next check time is in the future costs no owner call.  Lease-guarded inside the coordinator,
    so safe under restart and concurrent replicas; an unavailable Governance leaves the old approval in place
    and is retried on the next due check.
    """
    from ..persona_provisioning_coordinator import PAPER_RISK_RENEWAL_REFERENCE

    renewed = 0
    try:
        records = _provisioning_records_in_states(("succeeded",))
    except Exception as exc:
        log.warning("Paper risk policy renewal could not list provisioning ledger: %s", exc)
        with _PAPER_RISK_RENEWAL_STATE_LOCK:
            _PAPER_RISK_RENEWAL_STATE["last_error"] = f"ledger_list_failed: {exc}"[:300]
        return 0
    now = datetime.now(timezone.utc)
    for record in records:
        if _is_trader_paper_book_ledger_row(record):
            # The book's own ensure call owns its paper risk policy gate.
            continue
        prev_ref = (record.references or {}).get(PAPER_RISK_RENEWAL_REFERENCE)
        prev_ref_mapping = prev_ref if isinstance(prev_ref, Mapping) else None
        if record.state != "succeeded" or not PersonaProvisioningCoordinator.paper_risk_renewal_due(
            prev_ref_mapping, now
        ):
            if record.state == "succeeded":
                _record_paper_risk_renewal_check(record.persona_id, reference=prev_ref_mapping)
            continue
        prev_checked_at = str(prev_ref_mapping.get("checked_at") or "").strip() if prev_ref_mapping else ""
        prev_next_check = str(prev_ref_mapping.get("next_check_at") or "").strip() if prev_ref_mapping else ""
        try:
            coordinator = _chain_paper_capital_coordinator(record.tenant_id)
            updated = coordinator.reconcile_paper_risk_policy_renewal(record, now=now)
            renewed += 1
            ref_record = updated if updated is not None else record
            new_ref = (getattr(ref_record, "references", None) or {}).get(PAPER_RISK_RENEWAL_REFERENCE)
            ref_mapping = new_ref if isinstance(new_ref, Mapping) else None
            _record_paper_risk_renewal_check(record.persona_id, reference=ref_mapping)
            if ref_mapping is not None:
                status = _sanitize_renewal_text(ref_mapping.get("status"), limit=80)
                new_checked_at = str(ref_mapping.get("checked_at") or "").strip()
                new_next_check = str(ref_mapping.get("next_check_at") or "").strip()
                attempt_recorded = bool(
                    (new_checked_at and new_checked_at != prev_checked_at)
                    or (new_next_check and new_next_check != prev_next_check)
                    or (prev_ref_mapping is None and bool(status))
                )
                if attempt_recorded and status and status not in PAPER_RISK_RENEWAL_HEALTHY_STATUSES:
                    reason = _sanitize_renewal_text(ref_mapping.get("reason"), limit=300) or "unknown"
                    log.warning(
                        "Paper risk policy renewal did not complete for %s: status=%s reason=%s",
                        record.persona_id,
                        status,
                        reason,
                    )
        except Exception as exc:
            sanitized_exc = _sanitize_renewal_text(f"{exc.__class__.__name__}: {exc}", limit=200) or "error"
            log.warning("Paper risk policy renewal failed for %s: %s", record.persona_id, sanitized_exc)
            _record_paper_risk_renewal_check(
                record.persona_id,
                error=sanitized_exc,
                reference=prev_ref_mapping,
            )
    _record_paper_risk_renewal_pass_completed()
    return renewed


def _is_persona_provisioning_record_actionable(
    raw: Mapping[str, Any],
    *,
    now_mono: Optional[float] = None,
) -> bool:
    """True when a Persona record requires non-terminal evaluation or terminal cleanup."""
    persona_id = str(raw.get("persona_id") or raw.get("id") or "").strip()
    if not persona_id or persona_id in _PERSONA_PROVISIONING_ORPHAN_SKIP:
        return False
    state = str(raw.get("lifecycle_state") or raw.get("state") or "").strip()
    if state not in {"provisioning", "provisioning_failed"}:
        return False
    metadata = raw.get("metadata")
    metadata = metadata if isinstance(metadata, Mapping) else {}
    prov_state = str(metadata.get("provisioning_state") or "").strip().lower()
    if prov_state in {"succeeded", "retired"}:
        return False
    if state == "provisioning_failed":
        existing_cleanup = metadata.get("first_evaluation_schedule_cleanup")
        cleanup_settled = (
            isinstance(existing_cleanup, Mapping)
            and existing_cleanup.get("registered") is False
        )
        if not cleanup_settled:
            if isinstance(existing_cleanup, Mapping) and _PERSONA_CLEANUP_BACKOFF:
                try:
                    writer_id = id(_get_active_write_owner())
                except Exception:
                    writer_id = id(None)
                backoff_key = (writer_id, persona_id)
                _, retry_at = _PERSONA_CLEANUP_BACKOFF.get(backoff_key, (0, 0.0))
                current_mono = time.monotonic() if now_mono is None else now_mono
                cleanup_due = current_mono >= retry_at
            else:
                cleanup_due = True
        else:
            cleanup_due = False
        existing_comp = metadata.get("provisioning_compensation")
        comp_settled = isinstance(existing_comp, Mapping) and existing_comp.get(
            "status"
        ) in {"completed", "not_required"}
        comp_due = not comp_settled
        recon_state_due = (
            metadata.get("provisioning_reconciliation_state") != "provisioning_failed"
        )
        return cleanup_due or comp_due or recon_state_due
    return True


def _has_actionable_persona_provisioning_store_records(
    store: Any,
) -> Optional[bool]:
    """Bounded read check on the durable provisioning store and read surface before full projection or lease writes.

    Prefers ``store.list_non_terminal(limit=64)`` when exposed by the store port,
    and otherwise executes a bounded 64-row non-terminal check before falling
    back to ``list_all()`` (``services/control-plane/bff/persona_provisioning.py``
    is outside this task's declared artifact scope).

    Returns ``False`` when the store was inspected and holds only ``succeeded``,
    ``retired``, or confirmed-orphan rows and no read-surface persona is
    actionable in ``provisioning`` or ``provisioning_failed``, ``True`` when at
    least one non-terminal or cleanup-candidate record exists, or ``None`` when
    the pre-check cannot decide.
    """
    list_non_terminal = getattr(store, "list_non_terminal", None)
    if callable(list_non_terminal):
        try:
            for item in list_non_terminal(limit=64) or []:
                if isinstance(item, (tuple, list)) and len(item) >= 2:
                    pid = str(item[0] or "").strip()
                    row_state = str(item[1] or "").strip().lower()
                else:
                    pid = str(getattr(item, "persona_id", "") or "").strip()
                    row_state = str(getattr(item, "state", "") or "").strip().lower()
                if (
                    pid
                    and pid not in _PERSONA_PROVISIONING_ORPHAN_SKIP
                    and row_state not in {"succeeded", "retired"}
                ):
                    return True
        except Exception as exc:
            log.warning("Bounded provisioning store list_non_terminal failed: %s", exc)
            return None
    else:
        connect = getattr(store, "_connect", None)
        dsn = getattr(store, "dsn", None)
        table = getattr(store, "table", None)
        if callable(connect) and dsn and table:
            try:
                with connect(dsn) as conn, conn.cursor() as cur:
                    cur.execute(
                        f"""SELECT persona_id, state
                            FROM {table}
                            WHERE state NOT IN ('succeeded', 'retired')
                            ORDER BY created_at ASC, persona_id ASC
                            LIMIT 64"""
                    )
                    rows = cur.fetchall() or []
                for row in rows:
                    if not isinstance(row, (tuple, list)) or len(row) < 2:
                        return True
                    pid = str(row[0] or "").strip()
                    row_state = str(row[1] or "").strip().lower()
                    if (
                        pid
                        and pid not in _PERSONA_PROVISIONING_ORPHAN_SKIP
                        and row_state not in {"succeeded", "retired"}
                    ):
                        return True
            except Exception as exc:
                log.warning("Bounded provisioning store read check failed: %s", exc)
                return None
        else:
            list_all = getattr(store, "list_all", None)
            if not callable(list_all):
                return None
            try:
                records = list(list_all() or [])
            except Exception:
                return None
            for record in records:
                pid = str(getattr(record, "persona_id", "") or "").strip()
                rec_state = str(getattr(record, "state", "") or "").strip().lower()
                if not pid or pid in _PERSONA_PROVISIONING_ORPHAN_SKIP:
                    continue
                if rec_state in {"succeeded", "retired"}:
                    continue
                return True

    try:
        active_store = _get_active_read_store()
    except Exception:
        active_store = None
    list_personas = (
        getattr(active_store, "list_personas", None)
        if active_store is not None
        else None
    )
    if not callable(list_personas):
        return False
    try:
        now_mono = time.monotonic()
        for item in list_personas() or []:
            if not isinstance(item, Mapping):
                continue
            if _is_persona_provisioning_record_actionable(item, now_mono=now_mono):
                return True
    except Exception:
        return None
    return False


# --- _reconcile_persona_provisioning_once ---
def _reconcile_persona_provisioning_once() -> int:
    """Materialize provisioning lifecycle from owner readbacks off read paths."""
    from .reconciliation import PersonaReconciliationMutationError

    if _list_persona_records is _DEFAULT_LIST_PERSONA_RECORDS:
        try:
            store_has_work = _has_actionable_persona_provisioning_store_records(
                _persona_provisioning_store()
            )
        except Exception:
            store_has_work = None
        if store_has_work is False:
            return 0

    now_mono = time.monotonic()
    actionable_records = [
        raw
        for raw in _list_persona_records()
        if _is_persona_provisioning_record_actionable(raw, now_mono=now_mono)
    ]
    if not actionable_records:
        return 0

    snapshot: Optional[
        Tuple[
            Optional[Dict[str, Dict[str, Any]]],
            Optional[Any],
            Optional[List[Dict[str, Any]]],
        ]
    ] = None
    reconciled = 0
    for raw in actionable_records:
        state = str(raw.get("lifecycle_state") or raw.get("state") or "").strip()
        persona_id = str(raw.get("persona_id") or raw.get("id") or "").strip()
        if not persona_id or persona_id in _PERSONA_PROVISIONING_ORPHAN_SKIP:
            continue
        if state == "provisioning" and snapshot is None:
            snapshot = _persona_readback_snapshot()
        all_bindings, all_cron_registrations, monitoring_sessions = snapshot or (None, None, None)
        try:
            decided = _evaluate_persona_provisioning_status(
                persona_id,
                raw,
                all_bindings=all_bindings,
                all_cron_registrations=all_cron_registrations,
                all_monitoring_sessions=monitoring_sessions,
            )
            if decided in ("paper_running", "provisioning_failed") and (
                (raw.get("metadata") or {}).get("provisioning_reconciliation_state")
                != decided
            ):
                # Same terminal persistence the operator reconcile route does.
                _persist_persona_provisioning_terminal_transition(
                    persona_id,
                    lifecycle_state=decided,
                    metadata=raw.get("metadata") or {},
                )
                raw.setdefault("metadata", {})["provisioning_reconciliation_state"] = decided
            reconciled += 1
        except PersonaReconciliationMutationError as exc:
            _PERSONA_PROVISIONING_ORPHAN_SKIP.add(persona_id)
            log.warning(
                "Persona provisioning reconciliation abandoned for %s: the "
                "mutation owner has no record of this persona, so it can "
                "never be reconciled; will not retry until process restart: %s",
                persona_id,
                exc,
            )
        except Exception as exc:
            log.warning(
                "Persona provisioning reconciliation failed for %s: %s",
                persona_id,
                exc,
            )
    return reconciled


# --- _persona_provisioning_reconciler_loop ---
def _reconcile_persona_provisioning_pass() -> Any:
    """One background pass in its own fresh read scope (never shared across passes)."""
    with request_read_scope():
        # Renewal is NOT a step of this pass: it has its own loop and thread
        # (``_paper_risk_renewal_loop``) so a raising or hanging step here
        # cannot delay an expiring approval.
        result = _reconcile_persona_provisioning_once()
        _reconcile_paper_enrollment_once()
        return result


def _paper_risk_renewal_pass() -> int:
    with request_read_scope():
        return _reconcile_paper_risk_policy_renewal_once()


_PAPER_RISK_RENEWAL_MAX_STUCK_THREADS = 4
_PAPER_RISK_RENEWAL_THREADS: List[threading.Thread] = []


async def _run_paper_risk_renewal_pass_bounded(timeout_seconds: float) -> bool:
    """Run one renewal pass on a dedicated daemon thread, waiting at most ``timeout_seconds``.

    A pass that does not return is abandoned (threads cannot be killed) and the next pass starts on a fresh
    thread, so a hung call delays renewal by at most one bound plus the loop interval.  At most
    ``_PAPER_RISK_RENEWAL_MAX_STUCK_THREADS`` abandoned threads are tolerated before new passes wait.
    """
    _PAPER_RISK_RENEWAL_THREADS[:] = [t for t in _PAPER_RISK_RENEWAL_THREADS if t.is_alive()]
    if len(_PAPER_RISK_RENEWAL_THREADS) >= _PAPER_RISK_RENEWAL_MAX_STUCK_THREADS:
        with _PAPER_RISK_RENEWAL_STATE_LOCK:
            _PAPER_RISK_RENEWAL_STATE["last_error"] = "too_many_stuck_renewal_passes"
        return False
    loop = asyncio.get_running_loop()
    done: asyncio.Future = loop.create_future()

    def settle(exc: Optional[BaseException]) -> None:
        if done.done():
            return
        if exc is None:
            done.set_result(True)
        else:
            done.set_exception(exc)

    def target() -> None:
        try:
            _paper_risk_renewal_pass()
            outcome: Optional[BaseException] = None
        except BaseException as exc:  # noqa: BLE001 - reported to the loop
            outcome = exc
        try:
            loop.call_soon_threadsafe(settle, outcome)
        except RuntimeError:
            pass

    thread = threading.Thread(target=target, name="bff-paper-risk-renewal", daemon=True)
    _PAPER_RISK_RENEWAL_THREADS.append(thread)
    thread.start()
    try:
        await asyncio.wait_for(asyncio.shield(done), timeout=timeout_seconds)
        return True
    except asyncio.TimeoutError:
        log.warning("Paper risk renewal pass exceeded %ss; abandoned, next pass starts fresh", timeout_seconds)
        with _PAPER_RISK_RENEWAL_STATE_LOCK:
            _PAPER_RISK_RENEWAL_STATE["abandoned_passes"] += 1
            _PAPER_RISK_RENEWAL_STATE["last_error"] = f"pass_timeout_{timeout_seconds}s"
        done.add_done_callback(lambda f: f.cancelled() or f.exception())
        return False
    except Exception as exc:
        log.warning("Paper risk renewal pass failed: %s", exc)
        with _PAPER_RISK_RENEWAL_STATE_LOCK:
            _PAPER_RISK_RENEWAL_STATE["last_error"] = f"{exc.__class__.__name__}: {exc}"[:300]
        return False


async def _paper_risk_renewal_loop() -> None:
    _check_paper_risk_renewal_proposer_on_startup()
    interval = max(1, int(os.getenv("PANTHEON_PAPER_RISK_RENEWAL_CHECK_SECONDS", "15")))
    bound = max(5, int(os.getenv("PANTHEON_PAPER_RISK_RENEWAL_PASS_TIMEOUT_SECONDS", "120")))
    while True:
        await asyncio.sleep(interval)
        try:
            await _run_paper_risk_renewal_pass_bounded(bound)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Paper risk renewal loop iteration failed: %s", exc)


async def _persona_provisioning_reconciler_loop() -> None:
    interval = max(
        1,
        int(os.getenv("PANTHEON_PERSONA_PROVISIONING_RECONCILE_SECONDS", "5")),
    )
    _check_paper_risk_renewal_proposer_on_startup()
    # Renewal gets its own task (no lifespan edit needed); it dies with this loop's cancellation.
    renewal_task = asyncio.create_task(_paper_risk_renewal_loop(), name="bff-paper-risk-renewal")
    try:
        await _persona_provisioning_reconciler_body(interval)
    finally:
        renewal_task.cancel()


async def _persona_provisioning_reconciler_body(interval: int) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            await asyncio.to_thread(_reconcile_persona_provisioning_pass)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Persona provisioning reconciliation pass failed: %s", exc)


# --- _project_persona_list_records ---
def _project_persona_list_records(raw_personas: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    routed_counts = _routed_strategy_counts_by_persona() if raw_personas else {}
    items = []
    for raw in raw_personas:
        persona_id = str(raw.get("persona_id") or raw.get("id") or "")
        dto = _project_persona_dto(
            raw,
            overlay=None,
            routed_strategies=int(routed_counts.get(persona_id, 0)),
            evaluate_provisioning=False,
            thin_source_health=True,
        )
        _strip_persona_list_source_health_detail(dto)
        items.append(dto)
    return items


# Source-health detail that is ~270 KB per row (connector receipts) and is only
# served by the Persona detail route; list rows keep the scalar status fields.
_PERSONA_LIST_OMITTED_ROW_KEYS = ("sourceHealthBindings", "source_health_bindings")
_PERSONA_LIST_OMITTED_STATUS_KEYS = ("required_source_health", "requiredSourceHealth")


def _strip_persona_list_source_health_detail(dto: Dict[str, Any]) -> None:
    """Drop heavy source-health detail from one list row (list projection only).

    The shared ``_project_persona_dto`` is untouched so detail keeps the full
    shape. The DTO is a fresh copy, so mutating it cannot affect stored records.
    """
    for key in _PERSONA_LIST_OMITTED_ROW_KEYS:
        dto.pop(key, None)
    for status_key in ("dataSourceStatus", "data_source_status"):
        status = dto.get(status_key)
        if isinstance(status, dict):
            for key in _PERSONA_LIST_OMITTED_STATUS_KEYS:
                status.pop(key, None)


# --- _persona_record_tenant_id ---
def _persona_record_tenant_id(raw: Mapping[str, Any]) -> str:
    """Return the explicit owner tenant for a Persona record.

    Tenantless records are catalog or malformed rows, never tenant-admitted
    Personas.  Read paths therefore must not treat a missing value as a
    wildcard.  The registry and provisioning projections have used both
    top-level and metadata forms over time, so normalize the supported aliases
    here before applying the exact-match boundary.
    """
    metadata = raw.get("metadata")
    metadata = metadata if isinstance(metadata, Mapping) else {}
    for value in (
        raw.get("tenant_id"),
        raw.get("tenantId"),
        metadata.get("tenant_id"),
        metadata.get("tenantId"),
    ):
        tenant_id = str(value or "").strip()
        if tenant_id:
            return tenant_id
    return ""


# --- _persona_owner_lifecycle_state ---
def _persona_owner_lifecycle_state(raw: Mapping[str, Any]) -> Optional[str]:
    """Owner lifecycle_state verbatim; never the BFF provisioning projection."""
    owner = raw.get("owner_lifecycle_state")
    if owner in (None, ""):
        if raw.get("provisioning_lifecycle_state"):
            # Projected record without a captured owner state: do not guess.
            return None
        owner = raw.get("lifecycle_state")
    return str(owner or "").strip().lower() or None


# --- _persona_provisioning_lifecycle_state ---
def _persona_provisioning_lifecycle_state(raw: Mapping[str, Any]) -> Optional[str]:
    value = raw.get("provisioning_lifecycle_state")
    return str(value).strip().lower() if value else None


# --- _persona_record_projected_state ---
def _persona_record_projected_state(raw: Mapping[str, Any]) -> str:
    # The Persona owner keeps the governance lifecycle_state and the
    # administrative status (active/suspended/archived) apart. Archiving
    # and suspending leave lifecycle_state untouched, so an archived owner
    # is terminal whatever governance state it was archived from, and a
    # suspended owner is suspended unless its lifecycle is already retired.
    admin_status = str(raw.get("status") or "").strip().lower()
    if admin_status == "archived":
        return _normalize_lifecycle_state(admin_status)
    lifecycle_state = _normalize_lifecycle_state(
        raw.get("lifecycle_state") or raw.get("state") or raw.get("status")
    )
    if admin_status == "suspended" and lifecycle_state != "retired":
        return _normalize_lifecycle_state(admin_status)
    return lifecycle_state


# --- _persona_record_archetype ---
def _persona_record_archetype(raw: Mapping[str, Any]) -> str:
    metadata = raw.get("metadata")
    metadata = metadata if isinstance(metadata, Mapping) else {}
    return str(
        metadata.get("archetype")
        or raw.get("strategy_family")
        or raw.get("mandate")
        or "generalist"
    )


# --- _PERSONA_CREATE_FORBIDDEN_INITIAL_MODES ---
_PERSONA_CREATE_FORBIDDEN_INITIAL_MODES = frozenset({
    "canary",
    "canary_running",
    "live",
    "live_running",
    "prod",
    "production",
    "real",
})


# --- _persona_create_requested_capital_mode ---
def _persona_create_requested_capital_mode(payload: Dict[str, Any]) -> str:
    for key in (
        "capitalMode",
        "capital_mode",
        "capitalPoolMode",
        "capital_pool_mode",
        "deploymentStage",
        "deployment_stage",
        "executionMode",
        "execution_mode",
        "initialMode",
        "initial_mode",
    ):
        value = str(payload.get(key) or "").strip().lower()
        if value:
            return value
    return "paper"


# --- _persona_create_validate_paper_only ---
def _persona_create_validate_paper_only(payload: Dict[str, Any]) -> str:
    requested = _persona_create_requested_capital_mode(payload)
    if requested in _PERSONA_CREATE_FORBIDDEN_INITIAL_MODES:
        raise _bff_error(
            422,
            ErrorCode.VALIDATION_FAILED,
            "Initial Persona capital mode must be paper",
            "New Personas start in paper trading only. Canary/live capital requires a Human Inbox promotion review.",
            precondition_failed="capital_mode",
            suggestion="Create the Persona in paper mode, then request promotion review after evidence is ready.",
        )
    risk_profile = payload.get("riskProfile") or payload.get("risk_profile")
    risk_profile = risk_profile if isinstance(risk_profile, Mapping) else {}
    requested_risk = _normalize_risk_level(
        payload.get("risk")
        or payload.get("risk_level")
        or risk_profile.get("risk_level")
        or "low"
    )
    if requested_risk != "low":
        raise _bff_error(
            422,
            ErrorCode.VALIDATION_FAILED,
            "Automatic Persona provisioning requires low risk",
            (
                "Medium/high/critical Persona admission requires a governed "
                "Human Inbox review and cannot use the automatic paper-create path."
            ),
            precondition_failed="risk_level",
            suggestion="Create a low-risk paper Persona or use the governed review workflow.",
        )
    return "paper"


# --- _normalize_persona_create_name ---
def _normalize_persona_create_name(name: str) -> str:
    return " ".join(str(name or "").casefold().split())


# --- _persona_create_identity ---
def _persona_create_identity(tenant_id: str, normalized_name: str) -> str:
    digest = hashlib.sha256(
        f"{tenant_id}\x00{normalized_name}".encode("utf-8")
    ).hexdigest()[:20]
    return f"persona-{digest}"


# --- _persona_create_declared_data_scope ---
def _persona_create_declared_data_scope(payload: Mapping[str, Any]) -> Optional[str]:
    """Return the validated create-time data_scope declaration, or None if absent."""
    raw = payload.get("data_scope")
    if raw is None:
        raw = payload.get("dataScope")
    if raw is None:
        return None
    declared = raw.strip().lower() if isinstance(raw, str) else ""
    if declared not in _fleet_cls.DECLARABLE_DATA_SCOPES:
        raise _bff_error(
            422,
            ErrorCode.VALIDATION_FAILED,
            "data_scope is not a supported value",
            f"data_scope must be one of {sorted(_fleet_cls.DECLARABLE_DATA_SCOPES)}",
            precondition_failed="data_scope",
        )
    return declared


# --- _persona_create_canonical_payload ---
def _persona_create_canonical_payload(
    payload: Mapping[str, Any],
    *,
    name: str,
    tenant_id: str,
    requested_by: str,
) -> Dict[str, Any]:
    canonical = json.loads(json.dumps(dict(payload)))
    canonical["name"] = name
    canonical["tenant_id"] = tenant_id
    canonical.pop("tenantId", None)
    canonical.pop("dataScope", None)
    declared_scope = _persona_create_declared_data_scope(payload)
    if declared_scope is not None:
        canonical["data_scope"] = declared_scope
    # Caller attribution is derived only from the authenticated identity.  It
    # participates in the durable request hash, so another operator cannot
    # replay the key and silently take ownership of an in-flight Persona.
    for field in (
        "owner",
        "actor_id",
        "actorId",
        "created_by",
        "createdBy",
        "requested_by",
        "requestedBy",
    ):
        canonical.pop(field, None)
    canonical["requested_by"] = requested_by
    if "budget" not in canonical or canonical.get("budget") is None:
        fallback_budget = canonical.get("paperBudget") if canonical.get("paperBudget") is not None else canonical.get("paper_budget")
        if fallback_budget is not None or "budget" not in canonical:
            canonical["budget"] = fallback_budget
    if not str(canonical.get("risk_policy_ref") or "").strip():
        canonical["risk_policy_ref"] = canonical.get("riskPolicyRef")
    if "riskPolicyRef" in canonical:
        canonical.pop("riskPolicyRef", None)
    if "risk" not in canonical or not str(canonical.get("risk") or "").strip():
        risk_profile_obj = canonical.get("risk_profile") if isinstance(canonical.get("risk_profile"), Mapping) else {}
        inferred_risk = (
            canonical.get("risk_level")
            or canonical.get("riskLevel")
            or risk_profile_obj.get("risk_level")
            or risk_profile_obj.get("riskLevel")
        )
        if inferred_risk is not None and str(inferred_risk).strip():
            canonical["risk"] = str(inferred_risk).strip()
    return canonical


def _persona_create_effective_profile_payload(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """Label the existing new-Persona default after hashing the original input.

    This is create ingress normalization, never a fallback for an older pool.
    Explicit policies retain their existing independent contract.
    """
    from ..persona_provisioning_coordinator import PersonaProvisioningCoordinator as ProfileProvenance

    effective = deepcopy(dict(payload))
    profile, required, _ = ProfileProvenance._extract_request_risk_profile_context(effective)
    if profile is not None:
        effective["risk"] = profile
    if profile is None and required:
        effective["risk"] = "low"
        metadata = dict(effective["metadata"]) if isinstance(effective.get("metadata"), Mapping) else {}
        metadata["requested_risk_profile_provenance"] = "persona_create_default"
        effective["metadata"] = metadata
    return effective


def _market_persona_required_data_sources(item: dict[str, Any]) -> list[dict[str, Any]]:
    """Project the declared source requirements for a provisioned persona."""
    market = str(item.get("market") or "").upper()
    if market == "TW":
        return [
            {
                "dataset": "tw_price_daily",
                "market": "TW",
                "cadence": "daily",
                "source_class": "live_pull",
                "connector_candidates": [
                    "tw-twse-tpex-official-market",
                    "tw-finmind-datasets",
                ],
                "policy_gates": [
                    "require_connector_approved",
                    "require_schedule_active",
                    "require_source_health_ok",
                ],
            },
            {
                "dataset": "tw_broker_top",
                "market": "TW",
                "cadence": "daily",
                "source_class": "live_push",
                "connector_candidates": [
                    "tw-finmind-broker-daily-report",
                    "tw-finmind-broker-bulk-parquet",
                ],
                "policy_gates": [
                    "require_connector_approved",
                    "require_schedule_active",
                    "require_payload_push_health",
                ],
            },
        ]
    return []





# --- _persona_create_required_data_sources ---
def _persona_create_required_data_sources(payload: Mapping[str, Any]) -> List[Dict[str, Any]]:
    required = payload.get("required_data_sources") or payload.get("requiredDataSources")
    market = str(payload.get("market") or "").strip().upper()
    if not required and market:
        required = _market_persona_required_data_sources({"market": market})
    return json.loads(json.dumps(required or []))


# --- _persona_record_for_provisioning ---
def _persona_record_for_provisioning(
    record: ProvisioningRecord,
    *,
    payload: Mapping[str, Any],
    owner: str,
    mutate_store: bool = False,
    existing: Optional[Dict[str, Any]] = None,
    read_store: Optional[Any] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    from ..persona_provisioning_coordinator import PersonaProvisioningCoordinator as ProfileProvenance

    canonical_owner = str(record.request_payload.get("requested_by") or owner).strip()
    ids = deterministic_provisioning_ids(record)
    archetype = str(payload.get("archetype") or "generalist")
    requested_profile, _, _ = ProfileProvenance._extract_request_risk_profile_context(payload)
    recovered = record.references.get("requested_risk_profile_provenance")
    if (requested_profile is None and isinstance(recovered, Mapping)
            and recovered.get("source") == "verified_persona_owner"
            and recovered.get("persona_id") == record.persona_id
            and recovered.get("tenant_id") == record.tenant_id):
        requested_profile = ProfileProvenance._verified_requested_profile(
            ("verified_persona_owner", recovered.get("requested_profile")))
    risk = _normalize_risk_level(requested_profile or "low")
    mandate = str(payload.get("mandate") or "").strip() or None
    strategy_family = str(
        payload.get("strategy_family") or payload.get("strategyFamily") or ""
    ).strip() or None
    raw_traits = payload.get("traits")
    traits = {
        key: raw_traits[key]
        for key in (
            "instruments",
            "risk_appetite",
            "decision_style",
            "time_horizon",
            "hard_rules",
            "persona_voice",
        )
        if isinstance(raw_traits, dict) and raw_traits.get(key) not in (None, "")
    } or None
    # Match the terminal materializer's minimum receipt contract. A state
    # label alone must not bypass authoritative runtime readback.
    succeeded_with_readback = (
        record.state == "succeeded"
        and bool(str(record.references.get("runtime_binding_id") or "").strip())
        and bool(str(record.references.get("runtime_id") or "").strip())
        and isinstance(record.references.get("authoritative_readback"), Mapping)
        and isinstance(record.result, Mapping)
        and record.result.get("paper_running") is True
        and record.result.get("status") == "paper_running"
    )
    if succeeded_with_readback:
        lifecycle_state = "paper_running"
    elif record.state == "retired":
        lifecycle_state = "retired"
    elif record.state in {"failed", "compensated"}:
        lifecycle_state = "provisioning_failed"
    else:
        lifecycle_state = "provisioning"
    metadata = _persona_provisioning_metadata(
        record,
        ids=ids,
        payload=payload,
        owner=canonical_owner,
        archetype=archetype,
        risk=risk,
        mandate=mandate,
        strategy_family=strategy_family,
        traits=traits,
        lifecycle_state=lifecycle_state,
    )
    # A read-only projection never needs, or asks for, the write owner.
    _active_writer = _get_active_write_owner() if mutate_store else None
    creator = getattr(_active_writer, "create_persona", None) if _active_writer else None
    updater = getattr(_active_writer, "update_persona", None) if _active_writer else None
    if existing is None:
        active_store = read_store if read_store is not None else _get_active_read_store()
        existing = active_store.get_persona(record.persona_id)
    # The OpenClaw agent status is recorded on the owner Persona after create;
    # every later readback/lifecycle rebuild of this metadata must carry it.
    _prior_meta = (existing or {}).get("metadata") if isinstance(existing, Mapping) else None
    _prior_agent = _prior_meta.get("openclaw_agent") if isinstance(_prior_meta, Mapping) else None
    if isinstance(_prior_agent, Mapping) and "openclaw_agent" not in metadata:
        metadata["openclaw_agent"] = deepcopy(dict(_prior_agent))
    if existing is None:
        if mutate_store:
            if not callable(creator):
                raise RuntimeError(
                    f"Persona write owner unavailable for create of {record.persona_id!r}; "
                    "no fallback writer is permitted."
                )
            persona = creator(
                persona_id=record.persona_id,
                name=str(payload.get("name") or record.normalized_name),
                actor_id=canonical_owner,
                created_at=record.created_at,
                archetype=archetype,
                lifecycle_state=lifecycle_state,
                risk_level=risk,
                mandate=mandate,
                strategy_family=strategy_family,
                traits=traits,
                metadata=metadata,
                required_data_sources=_persona_create_required_data_sources(payload),
            )
        else:
            persona = {
                "id": record.persona_id,
                "persona_id": record.persona_id,
                "name": str(payload.get("name") or record.normalized_name),
                "actor_id": canonical_owner,
                "created_by": canonical_owner,
                "created_at": record.created_at,
                "archetype": archetype,
                "lifecycle_state": lifecycle_state,
                "risk_level": risk,
                "mandate": mandate,
                "strategy_family": strategy_family,
                "traits": traits,
                "metadata": metadata,
                "required_data_sources": _persona_create_required_data_sources(payload),
            }
    else:
        existing_metadata = existing.get("metadata")
        existing_metadata = existing_metadata if isinstance(existing_metadata, dict) else {}
        if (
            str(existing.get("persona_id") or existing.get("id") or "").strip()
            != record.persona_id
            or
            str(existing.get("name") or "").strip()
            != str(payload.get("name") or record.normalized_name).strip()
            or _persona_record_tenant_id(existing) != record.tenant_id
        ):
            raise ProvisioningConflict(
                "stable Persona identity is already occupied by different tenant/name semantics"
            )
        if existing.get("lifecycle_state") not in {
            "draft", "research_only", "provisioning", "provisioning_failed", "paper_running",
        }:
            # Provisioning is not authority to reactivate frozen/retired
            # owners or downgrade a later governed lifecycle.
            lifecycle_state = str(existing.get("lifecycle_state"))
        if mutate_store:
            if not callable(updater):
                raise RuntimeError(
                    f"Persona write owner unavailable for update of {record.persona_id!r}; "
                    "no fallback writer is permitted."
                )
            persona = updater(
                record.persona_id,
                lifecycle_state=lifecycle_state,
                metadata=metadata,
            ) or existing
        else:
            persona = {
                **existing,
                "id": record.persona_id,
                "persona_id": record.persona_id,
                "name": str(existing.get("name") or payload.get("name") or record.normalized_name),
                "actor_id": str(existing.get("actor_id") or canonical_owner),
                "created_by": str(existing.get("created_by") or canonical_owner),
                "archetype": existing.get("archetype") or archetype,
                "risk_level": existing.get("risk_level") or risk,
                "mandate": existing.get("mandate") or mandate,
                "strategy_family": existing.get("strategy_family") or strategy_family,
                "traits": existing.get("traits") or traits,
                "metadata": {**existing_metadata, **metadata},
                "required_data_sources": existing.get("required_data_sources") or _persona_create_required_data_sources(payload),
            }
    if persona.get("lifecycle_state") in {
        "draft", "research_only", "provisioning", "provisioning_failed", "paper_running",
    }:
        # The owner remains draft/research_only. Only this BFF projection
        # exposes coordinator progress to the response and reconciler.
        # The owner state is read verbatim from the owner record before the
        # projection overlays lifecycle_state. The progress lives in its own
        # provisioning_lifecycle_state field and never feeds the owner field.
        owner_state = persona.get("owner_lifecycle_state")
        if not owner_state and (existing is not None or mutate_store):
            owner_state = persona.get("lifecycle_state")
        persona = {
            **persona,
            "lifecycle_state": lifecycle_state,
            "provisioning_lifecycle_state": lifecycle_state,
            "metadata": {**(persona.get("metadata") or {}), **metadata},
        }
        if owner_state:
            persona["owner_lifecycle_state"] = str(owner_state)
    return persona, metadata


# --- _persona_create_response ---
def _persona_create_response(
    record: ProvisioningRecord,
    *,
    persona: Dict[str, Any],
    metadata: Dict[str, Any],
    payload: Mapping[str, Any],
    snapshot_at: str,
    ooda_packet: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    ids = deterministic_provisioning_ids(record)
    overlay = _project_persona_dto(
        persona,
        overlay={
            "routedStrategies": int(payload.get("routedStrategies") or 0),
            "successRate": _project_recorded_success_rate(
                payload.get("successRate")
                if "successRate" in payload
                else payload.get("success_rate"),
                metadata.get("success_rate"),
                metadata.get("successRate"),
            ),
            "capitalMode": "paper",
            "paperLedgerId": metadata["paper_ledger_id"],
            "paperLedger": metadata["paper_ledger"],
            "legacyPaperCapitalPoolId": ids.capital_pool_id,
            "deploymentPlanId": ids.deployment_plan_id,
            "deploymentStage": "paper",
            "evidenceRefs": list(metadata["evidence_refs"]),
            "runtimeId": metadata.get("runtime_id"),
            "runtimeBindingId": metadata.get("runtime_binding_id"),
            "tenantId": record.tenant_id,
        },
        routed_strategies=0,
        evaluate_provisioning=False,
    )
    meta: Dict[str, Any] = {
        "snapshot_at": snapshot_at,
        "create_flow": "durable_owner_coordinated_provisioning",
        "provisioning_state": record.state,
        "provisioning_step": record.current_step,
        "authoritative_receipt_steps": sorted(record.references),
        "capital_mode": "paper",
        "paper_ledger_id": metadata["paper_ledger_id"],
        "legacy_paper_capital_pool_id": ids.capital_pool_id,
        "persona_capital_binding_id": ids.persona_capital_binding_id,
        "runtime_binding_id": metadata.get("runtime_binding_id"),
        "runtime_id": metadata.get("runtime_id"),
        "registry_id": ids.registry_id,
        "approval_decision_id": ids.approval_decision_id,
        "deployment_plan_id": ids.deployment_plan_id,
        "deployment_saga_id": ids.deployment_saga_id,
        "first_evaluation_workflow_id": _PERSONA_FIRST_EVALUATION_WORKFLOW_ID,
        "dispatch_admitted": "deployment_dispatch" in record.references,
        "live_capital_side_effects": False,
        "human_review_required_for_live": True,
    }
    if isinstance(metadata.get("openclaw_agent"), Mapping):
        meta["openclaw_agent"] = deepcopy(dict(metadata["openclaw_agent"]))
    if ooda_packet:
        meta["ooda_packet_id"] = ooda_packet.get("packet_id")
        meta["ooda_loop_status"] = ooda_packet.get("status")
    if record.error:
        meta["terminal_error"] = deepcopy(record.error)
    if record.compensation:
        meta["compensation"] = deepcopy(record.compensation)
    if isinstance(record.references.get("capital_pool_risk_policy_resolution"), Mapping):
        meta["risk_policy_resolution"] = deepcopy(dict(record.references["capital_pool_risk_policy_resolution"]))
    if isinstance(record.references.get("risk_policy_owner_decision_request"), Mapping):
        meta["risk_policy_owner_decision_request"] = deepcopy(
            dict(record.references["risk_policy_owner_decision_request"])
        )
    return {"data": overlay, "meta": meta}


# --- _ensure_persona_ooda_packet ---
def _ensure_persona_ooda_packet(persona_id: str, capital_pool_id: str) -> Optional[Dict[str, Any]]:
    try:
        for packet in _get_active_read_store().list_ooda_packets():
            if persona_id in [str(value) for value in (packet.get("persona_ids") or [])]:
                return packet
        from persona_ooda_bootstrap import bootstrap_persona_ooda_packet  # type: ignore[import]

        return bootstrap_persona_ooda_packet(
            persona_id,
            capital_pool_id=capital_pool_id,
        )
    except Exception:  # noqa: BLE001
        return None


# --- _coordinate_persona_create ---
def _coordinate_persona_create(
    record: ProvisioningRecord,
    *,
    payload: Mapping[str, Any],
    owner: str,
) -> Tuple[ProvisioningRecord, Dict[str, Any], Dict[str, Any], Optional[Dict[str, Any]]]:
    # Retain the fresh input record.created_at before store.reserve replaces it with active.
    # Provisioning lease is a renewable exclusivity TTL for the worker lease, not a
    # proof that the whole HTTP/saga+compensation cannot exceed 180s. Retain the fresh
    # input record.created_at before store.reserve replaces it with active, convert
    # remaining attempt allowance once to a monotonic deadline debiting pre-queue/prior-owner
    # elapsed time and reusing the fixed 2-second response allowance (DEFAULT_HTTP_RESPONSE_ALLOWANCE_SECONDS).
    # Do not use historical active.created_at or renewable lease_expires_at, and do not
    # reset at schedule entry.
    input_created_at_raw = getattr(record, "created_at", None)
    elapsed_since_input = 0.0
    if input_created_at_raw:
        try:
            created_dt = _parse_rfc3339(input_created_at_raw)
            if created_dt is not None:
                if created_dt.tzinfo is None:
                    created_dt = created_dt.replace(tzinfo=timezone.utc)
                now_dt = datetime.now(timezone.utc)
                elapsed_since_input = max(0.0, (now_dt - created_dt).total_seconds())
        except Exception:
            elapsed_since_input = 0.0

    monotonic_start = time.monotonic()
    lease_seconds = max(
        30,
        int(os.getenv("PANTHEON_PERSONA_PROVISIONING_LEASE_SECONDS", "180")),
    )
    attempt_allowance = float(lease_seconds)
    remaining_allowance = max(
        0.0,
        attempt_allowance - elapsed_since_input - DEFAULT_HTTP_RESPONSE_ALLOWANCE_SECONDS,
    )
    operation_deadline = monotonic_start + remaining_allowance

    store = _persona_provisioning_store()
    active, _ = store.reserve(
        tenant_id=record.tenant_id,
        idempotency_key=record.idempotency_key,
        request_hash=record.request_hash,
        normalized_name=record.normalized_name,
        persona_id=record.persona_id,
        request_payload=record.request_payload,
    )

    def _bounded_schedule_registrar(
        persona_id: str,
        capital_pool_id: str,
        binding_id: str,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        return _register_persona_cron_required(
            persona_id,
            capital_pool_id,
            binding_id,
            deadline=operation_deadline,
            **kwargs,
        )

    coordinator = PersonaProvisioningCoordinator(
        store=store,
        transport=_PersonaOwnerHttpTransport(tenant_id=record.tenant_id),
        schedule_registrar=_bounded_schedule_registrar,
        lease_owner=f"operator-bff:{os.getenv('HOSTNAME', 'local')}:{uuid.uuid4().hex}",
        lease_seconds=lease_seconds,
        # Owner mutations are authenticated as this BFF service principal; the
        # requesting human stays audit metadata inside each owner payload.
        actor_id=PERSONA_OWNER_SERVICE_ACTOR_ID,
        runtime_binding_reader=_runtime_bindings_for_case,
        governance_actor_id=os.getenv(
            "PANTHEON_PERSONA_GOVERNANCE_ACTOR_ID", "pantheon-dev-paper-provisioner"
        ),
    )
    try:
        active = coordinator.coordinate(active)
    except PersonaProvisioningCoordinationError:
        # A concurrent replica may hold the lease.  Return only the durable
        # progress already visible; never manufacture downstream success.
        latest = store.get(active.tenant_id, active.idempotency_key)
        if latest is None or latest.state not in {"reserved", "provisioning"}:
            raise
        active = latest
    persona, metadata = _persona_record_for_provisioning(
        active,
        payload=active.request_payload,
        owner=owner,
        mutate_store=True,
    )
    ooda_packet = None
    if active.state not in {"failed", "compensated", "retired"}:
        # Only after the owner Persona record exists (AC1/AC6), and never
        # blocking paper: failure becomes a readable degraded status that is
        # persisted on the Persona so readbacks and the response expose it.
        agent_status = coordinator.provision_persona_agent(active.persona_id)
        metadata["openclaw_agent"] = agent_status
        persona = {
            **persona,
            "metadata": {**(persona.get("metadata") or {}), "openclaw_agent": agent_status},
        }
        try:
            _updater = getattr(_get_active_write_owner(), "update_persona", None)
            if callable(_updater):
                _updater(
                    active.persona_id,
                    lifecycle_state=persona.get("owner_lifecycle_state")
                    or persona.get("lifecycle_state"),
                    metadata=metadata,
                )
        except Exception as exc:  # noqa: BLE001 - status persistence is best effort
            log.warning("Persona openclaw_agent status persistence failed: %s", exc)
        ooda_packet = _ensure_persona_ooda_packet(
            active.persona_id,
            deterministic_provisioning_ids(active).capital_pool_id,
        )
    return active, persona, metadata, ooda_packet


# --- _persona_provisioning_authoritative_meta ---
def _persona_provisioning_authoritative_meta(raw: Mapping[str, Any]) -> Dict[str, Any]:
    metadata = raw.get("metadata")
    metadata = metadata if isinstance(metadata, Mapping) else {}
    readback = metadata.get("provisioning_authoritative_readback")
    readback = readback if isinstance(readback, Mapping) else {}
    schedule = readback.get("first_evaluation_schedule")
    schedule = schedule if isinstance(schedule, Mapping) else {}
    runtime_binding = readback.get("runtime_binding")
    runtime_binding = runtime_binding if isinstance(runtime_binding, Mapping) else {}
    paper_worker = readback.get("paper_worker")
    paper_worker = paper_worker if isinstance(paper_worker, Mapping) else {}

    result: Dict[str, Any] = {
        "available": bool(readback),
        "observed_at": readback.get("observed_at"),
    }
    if metadata.get("provisioning_waiting_reason"):
        result["provisioning_waiting_reason"] = metadata["provisioning_waiting_reason"]
    if isinstance(metadata.get("risk_policy_resolution"), Mapping):
        result["risk_policy_resolution"] = deepcopy(dict(metadata["risk_policy_resolution"]))
    if isinstance(metadata.get("risk_policy_owner_decision_request"), Mapping):
        result["risk_policy_owner_decision_request"] = deepcopy(dict(metadata["risk_policy_owner_decision_request"]))
    if runtime_binding:
        result["runtime_binding"] = {
            "runtime_binding_id": (
                runtime_binding.get("runtime_binding_id")
                or runtime_binding.get("binding_id")
                or runtime_binding.get("id")
            ),
            "runtime_id": runtime_binding.get("runtime_id"),
            "plan_id": runtime_binding.get("plan_id"),
            "status": runtime_binding.get("status") or runtime_binding.get("state"),
        }
    if paper_worker:
        result["paper_worker"] = {
            "session_id": paper_worker.get("session_id") or paper_worker.get("id"),
            "runtime_id": paper_worker.get("runtime_id"),
            "runtime_binding_id": (
                paper_worker.get("runtime_binding_id")
                or paper_worker.get("binding_id")
            ),
            "status": paper_worker.get("status"),
            "last_heartbeat_at": paper_worker.get("last_heartbeat_at"),
        }
    if schedule:
        result["first_evaluation_schedule"] = {
            "persona_id": schedule.get("persona_id"),
            "workflow_id": schedule.get("workflow_id"),
            "registered": schedule.get("registered"),
            "job_id": schedule.get("job_id"),
            "job_name": schedule.get("job_name"),
            "request_id": schedule.get("request_id"),
            "runtime_id": schedule.get("runtime_id"),
            "runtime_binding_id": schedule.get("runtime_binding_id"),
            "capital_pool_id": schedule.get("capital_pool_id"),
            "persona_capital_binding_id": schedule.get("persona_capital_binding_id"),
        }
    return result


# --- _PERSONA_PATCH_SERVER_MANAGED_FIELDS ---
_PERSONA_PATCH_SERVER_MANAGED_FIELDS = frozenset({
    "riskPolicyChange",
    "owner",
    "state",
    "status",
    "lifecycle_state",
    "lifecycleState",
    "lifecycleStatus",
    "paper_runtime_state",
    "paperRuntimeState",
    "runtime_id",
    "runtimeId",
    "runtime_binding_id",
    "runtimeBindingId",
    "capital_mode",
    "capitalMode",
    "deployment_stage",
    "deploymentStage",
    "created_by",
    "createdBy",
    "actor_id",
    "actorId",
    "availableActions",
})


# --- _ensure_persona_exists ---
def _ensure_persona_exists(
    persona_id: str,
    caller_tenant: Optional[str] = None,
    viewer_user_id: Optional[Callable[[], Optional[str]]] = None,
    *,
    require_exists: bool = True,
) -> None:
    """Raise the missing-persona 404; the read-side variant also applies the owner rule.

    Write routes pass no viewer and keep the existence-only check. Read routes pass
    viewer_user_id (a lazy resolver): a user_private record
    (_persona_fleet_record_visible_to) read by anyone but its owning Agora user answers
    the same 404 as a missing persona. The viewer is resolved only for a private record,
    so every other record costs no Agora scope resolution and keeps its current answer.
    With require_exists=False a persona absent from a healthy directory is left to the
    caller's own owner read; an absent record while the persona registry read is
    unavailable, missing/unconfigured or of unknown status fails closed (503), since
    its visibility is unknown.

    The read variant runs in one request read scope, so the directory snapshot and the
    registry status share a single persona-registry owner call.
    """
    if viewer_user_id is None:
        _ensure_persona_exists_in_scope(persona_id, caller_tenant, None, require_exists)
        return
    with request_read_scope():
        _ensure_persona_exists_in_scope(persona_id, caller_tenant, viewer_user_id, require_exists)


_PERSONA_REGISTRY_UNHEALTHY_SOURCES = frozenset({"missing", "unavailable", "unknown", "unconfigured"})


def _persona_registry_read_unavailable() -> bool:
    """True unless the active read store positively reports a healthy persona registry read.

    Fails closed: an unavailable, missing/unconfigured (PersonaFleetPort maps a
    "not configured" owner to source="missing" with empty records), empty or unknown
    status, an absent dataset_source capability, or a status read error all leave a
    user_private record's visibility unknown.
    """
    store = _get_active_read_store()
    source_of = getattr(store, "dataset_source", None)
    if not callable(source_of):
        return True
    try:
        source = source_of("personas")
    except Exception:
        return True
    if not isinstance(source, str) or not source.strip():
        return True
    return source.strip().lower() in _PERSONA_REGISTRY_UNHEALTHY_SOURCES


def _ensure_persona_exists_in_scope(
    persona_id: str,
    caller_tenant: Optional[str],
    viewer_user_id: Optional[Callable[[], Optional[str]]],
    require_exists: bool,
) -> None:
    directory = _get_persona_directory_snapshot(caller_tenant)
    record = directory.records_by_id.get(persona_id)
    if record is None:
        if not require_exists:
            if viewer_user_id is not None and _persona_registry_read_unavailable():
                raise _bff_error(
                    503,
                    ErrorCode.DEPENDENCY_UNAVAILABLE,
                    "Persona registry is unavailable",
                    "Persona visibility cannot be confirmed while the persona registry read is unavailable",
                    precondition_failed="persona_registry",
                    suggestion="Retry after the persona registry recovers",
                )
            return
    elif (
        viewer_user_id is None
        or _persona_fleet_record_visible_to(record, None)
        or _persona_fleet_record_visible_to(record, viewer_user_id())
    ):
        return
    raise _bff_error(
        404, ErrorCode.RESOURCE_NOT_FOUND,
        "Persona not found",
        f"Persona {persona_id} does not exist",
    )


# --- _retrieve_canonical_persona_memory ---
def _retrieve_canonical_persona_memory(
    persona_id: str,
    identity: OperatorIdentity,
    authorization: Optional[str] = None,
    selected_tenant_id: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Read persona memory without falling back to BFF snapshots or workspace files."""
    base_url = (
        os.getenv("PANTHEON_MEMORY_API_URL")
        or os.getenv("PANTHEON_MEMORY_SERVICE_URL")
        or ""
    ).strip().rstrip("/")
    source = {
        "kind": "canonical_memory_plane",
        "endpoint": "/api/memory/retrieve",
        "available": False,
        "fallback_used": False,
        "workspace_is_source_of_truth": False,
    }
    if not base_url:
        return [], source | {
            "reason": "memory_plane_unconfigured",
            "repair_action": "configure_memory_service_url",
        }

    # Forward the caller's verified credential; Memory derives roles/tenant
    # from the token itself (query roles are never authority).
    from services.control_plane.bff.core import owner_reads as _owner_reads
    from services.control_plane.bff.command_adapters.base import bound_tenant

    def verified_tenant_for(auth: str) -> str:
        return bound_tenant({}, tenant_id=selected_tenant_id or _owner_reads.selected_tenant.get(), auth_token=auth.removeprefix("Bearer ").strip())

    caller_auth = (authorization or _owner_reads.authorization.get() or "").strip()
    if not caller_auth:
        return [], source | {
            "reason": "memory_plane_caller_auth_missing",
            "repair_action": "authenticate_caller",
        }
    if not caller_auth.lower().startswith("bearer "):
        caller_auth = f"Bearer {caller_auth}"
    try:
        tenant_id = verified_tenant_for(caller_auth)
    except Exception:
        return [], source | {
            "reason": "memory_plane_tenant_unbound",
            "http_status": 403,
            "repair_action": "select_verified_tenant",
        }

    params = urlencode(
        {
            "actor_id": identity.operator_id,
            "actor_roles": "",
            "session_id": f"bff-persona-memory-{persona_id}",
            "persona_id": persona_id,
            "session_persona_id": persona_id,
            "scope": "persona",
            "limit": 100,
        }
    )
    timeout = float(os.getenv("PANTHEON_MEMORY_API_TIMEOUT_SECONDS", "3"))
    try:
        with urllib_request.urlopen(
            urllib_request.Request(
                f"{base_url}/api/memory/retrieve?{params}",
                headers={
                    "Authorization": caller_auth,
                    "X-Tenant-Id": tenant_id,
                    "Accept": "application/json",
                },
                method="GET",
            ),
            timeout=timeout,
        ) as response:
            payload = json.loads(response.read().decode("utf-8") or "{}")
    except urllib_error.HTTPError as exc:
        reason = "memory_plane_access_denied" if exc.code in {401, 403} else "memory_plane_http_error"
        return [], source | {"reason": reason, "http_status": exc.code, "repair_action": "check_memory_plane_health_and_authz"}
    except (urllib_error.URLError, TimeoutError, OSError):
        return [], source | {"reason": "memory_plane_unavailable", "repair_action": "check_memory_plane_health"}
    except (ValueError, json.JSONDecodeError):
        return [], source | {"reason": "memory_plane_invalid_response", "repair_action": "check_memory_plane_contract"}

    hits = payload.get("hits") if isinstance(payload, dict) else None
    if not isinstance(hits, list):
        return [], source | {"reason": "memory_plane_invalid_response", "repair_action": "check_memory_plane_contract"}
    items = []
    for hit in hits:
        if not isinstance(hit, dict) or hit.get("type") != "persona" or not isinstance(hit.get("entry"), dict):
            continue
        entry = dict(hit["entry"])
        entry["relevance_score"] = hit.get("relevance_score")
        items.append(entry)
    return items, source | {
        "available": True,
        "reason": None,
        "authz_policy_version": (payload.get("authz") or {}).get("policy_version"),
        "returned_items": len(items),
    }


# --- _pm12_persona_route_summary ---
def _pm12_persona_route_summary(persona_id: str, *, policy: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if policy is None:
        policy = _get_active_read_store().get_route_policy_for_persona(persona_id) or {}
    rules = policy.get("rules") if isinstance(policy.get("rules"), list) else []
    consult_policy = policy.get("consult_policy") if isinstance(policy.get("consult_policy"), dict) else {}
    trigger_rules = (
        consult_policy.get("trigger_rules")
        if isinstance(consult_policy.get("trigger_rules"), list)
        else []
    )
    blocking_count = 0
    for rule in list(rules) + list(trigger_rules):
        if not isinstance(rule, dict):
            continue
        mode = str(rule.get("mode") or rule.get("decision_mode") or "").lower()
        if mode in {"blocking", "block", "hard_gate", "consult_required"}:
            blocking_count += 1
    return {
        "version": policy.get("version") or consult_policy.get("version"),
        "rule_count": len(rules),
        "consult_rule_count": len(trigger_rules),
        "blocking_rule_count": blocking_count,
        "has_policy": bool(policy or consult_policy),
    }


# --- _pm12_persona_capability_summary ---
def _pm12_persona_capability_summary(persona_id: str, *, snapshot: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if snapshot is None:
        snapshot = _get_active_read_store().get_capability_snapshot_for_persona(persona_id) or {}
    skills = list(snapshot.get("effective_skills") or [])
    tools = list(snapshot.get("effective_tools") or [])
    workflows = list(snapshot.get("effective_workflows") or [])
    restrictions = list(snapshot.get("restrictions") or [])
    return {
        "snapshot_id": snapshot.get("snapshot_id") or snapshot.get("id"),
        "generated_at": snapshot.get("generated_at"),
        "skill_count": len(skills),
        "tool_count": len(tools),
        "workflow_count": len(workflows),
        "restriction_count": len(restrictions),
        "source_ref_count": len(snapshot.get("source_refs") or []),
        "has_snapshot": bool(snapshot),
    }


# --- _pm12_persona_binding_summary ---
def _pm12_persona_binding_summary(
    persona_id: str,
    *,
    runtime_bindings: Optional[Sequence[Dict[str, Any]]] = None,
    bindings: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    if bindings is None:
        bindings = _get_active_read_store().get_bindings_for_persona(persona_id) or []
    binding_ids = _pm12_compact_ids(
        bindings,
        ("persona_capital_binding_id", "binding_id", "id"),
    )
    binding_id_set = set(binding_ids)
    runtime_bindings = [
        runtime
        for runtime in (
            runtime_bindings
            if runtime_bindings is not None
            else (_get_active_read_store().list_runtime_bindings() or [])
        )
        if str(runtime.get("persona_id") or "").strip() == persona_id
        or str(runtime.get("persona_capital_binding_id") or "").strip() in binding_id_set
    ]
    pool_ids = _pm12_compact_ids(bindings, ("capital_pool_id", "pool_id"))
    pool_refs: List[Dict[str, Any]] = []
    for pool_id in pool_ids:
        pool = _get_active_read_store().get_capital_pool(pool_id) or {}
        pool_refs.append({
            "id": pool_id,
            "name": pool.get("name") or pool_id,
            "status": pool.get("status"),
        })
    active_count = 0
    deployment_scopes: List[str] = []
    for binding in bindings:
        status = str(binding.get("status") or binding.get("validity") or "").lower()
        if status in {"active", "ready", "bound"}:
            active_count += 1
        scope = binding.get("allowed_deployment_scope") or binding.get("deployment_stage")
        if scope not in (None, "") and str(scope) not in deployment_scopes:
            deployment_scopes.append(str(scope))
    return {
        "total": len(bindings),
        "active": active_count,
        "binding_ids": binding_ids,
        "runtime_ids": _pm12_compact_ids(runtime_bindings, ("runtime_id",)),
        "runtime_binding_ids": _pm12_compact_ids(
            runtime_bindings,
            ("runtime_binding_id", "binding_id", "id"),
        ),
        "capital_pool_ids": pool_ids,
        "capital_pools": pool_refs,
        "deployment_scopes": deployment_scopes,
        "status_counts": _pm12_status_counts(bindings),
    }


# --- _pm12_persona_evaluation_summary ---
def _pm12_persona_evaluation_summary(persona_id: str, *, teaching: Optional[Sequence[Dict[str, Any]]] = None) -> Dict[str, Any]:
    if teaching is None:
        teaching = _get_active_read_store().get_teaching_sessions_for_persona(persona_id) or []
    completed = [
        item for item in teaching
        if str(item.get("status") or "").lower() in {"completed", "complete", "passed"}
    ]
    outcome_count = 0
    for item in teaching:
        outcomes = item.get("outcomes")
        if isinstance(outcomes, list):
            outcome_count += len(outcomes)
    return {
        "total": len(teaching),
        "completed": len(completed),
        "latest_at": _pm12_latest_timestamp(
            teaching,
            ("completed_at", "updated_at", "started_at", "created_at"),
        ),
        "outcome_count": outcome_count,
        "status_counts": _pm12_status_counts(teaching),
    }


# --- _pm12_persona_health_summary ---
def _pm12_persona_health_summary(persona: Dict[str, Any], sessions: Dict[str, Any], capabilities: Dict[str, Any]) -> Dict[str, Any]:
    state = str(persona.get("lifecycle_state") or persona.get("state") or "").lower()
    is_operational = (
        _is_persona_lifecycle_operational(state)
        and _persona_record_projected_state(persona)
        not in _PERSONA_NON_RUNNING_PROJECTED_STATES
    )
    health = "healthy" if is_operational else "degraded"
    if is_operational and capabilities.get("has_snapshot") is False:
        health = "degraded"
    return {
        "health": health,
        "lifecycle_state": state or "unknown",
        "active_session_count": sessions.get("active", 0),
        "has_capability_snapshot": bool(capabilities.get("has_snapshot")),
    }


# --- _PM12_LEAGUE_SCORE_WEIGHTS ---
_PM12_LEAGUE_SCORE_WEIGHTS = {
    "pnl": 0.35,
    "risk": 0.25,
    "execution": 0.25,
    "activity": 0.15,
}


# --- _PM12_LEAGUE_RANKING_CRITERIA ---
_PM12_LEAGUE_RANKING_CRITERIA = {
    "overall": ("overall_score", "Overall"),
    "pnl": ("pnl_score", "PnL"),
    "risk": ("risk_score", "Risk"),
    "execution": ("execution_score", "Execution"),
    "activity": ("activity_score", "Activity"),
}


# --- _PM12_LEAGUE_MOVER_DIRECTIONS ---
_PM12_LEAGUE_MOVER_DIRECTIONS = {"all", "up", "down", "flat", "new"}


# --- _PM12_LEAGUE_FORMULA_VERSION ---


# --- _PM12_QUARTERLY_FORMULA_DOC_REF ---
_PM12_QUARTERLY_FORMULA_DOC_REF = (
    "docs/deployment/evidence/RANKING-PNL-NORMALISATION-20261112/"
    "operator-decision.md"
)


# --- _PM12_QUARTERLY_FORMULA_GOVERNANCE_REF_ID ---
_PM12_QUARTERLY_FORMULA_GOVERNANCE_REF_ID = (
    "pm12-quarterly-ranking-formula-v2-operator-20261112"
)


# --- _PM12_QUARTERLY_FORMULA_EFFECTIVE_AT ---
_PM12_QUARTERLY_FORMULA_EFFECTIVE_AT = "2026-11-12T00:00:00Z"


# --- _PM12_HEATMAP_BUCKET_DELTAS ---
_PM12_HEATMAP_BUCKET_DELTAS = {
    "hour": timedelta(hours=1),
    "day": timedelta(days=1),
    "week": timedelta(days=7),
}


# --- _PM12_LEAGUE_TIER_DEFINITIONS ---
_PM12_LEAGUE_TIER_DEFINITIONS = [
    {
        "id": "tier-1",
        "tier_id": "tier-1",
        "label": "League Leader",
        "min_score": 85.0,
        "max_score": 100.0,
        "governance_posture": "promotion_candidate",
    },
    {
        "id": "tier-2",
        "tier_id": "tier-2",
        "label": "Production Candidate",
        "min_score": 70.0,
        "max_score": 84.999,
        "governance_posture": "maintain_or_expand_paper",
    },
    {
        "id": "tier-3",
        "tier_id": "tier-3",
        "label": "Observation",
        "min_score": 55.0,
        "max_score": 69.999,
        "governance_posture": "continue_observation",
    },
    {
        "id": "tier-4",
        "tier_id": "tier-4",
        "label": "Incubation",
        "min_score": 0.0,
        "max_score": 54.999,
        "governance_posture": "research_only",
    },
]


# --- _pm12_persona_league_scores ---
def _pm12_persona_league_scores(row: Dict[str, Any], metrics: Dict[str, Any]) -> Dict[str, Optional[float]]:
    pnl_return = _pm12_finite_number(metrics.get("pnl_return"))
    drawdown = _management_number(metrics.get("drawdown"))
    fill_rate = _management_number(metrics.get("fill_rate"))
    slippage = _management_number(metrics.get("avg_slippage_bps"))
    sessions = row.get("session_summary") if isinstance(row.get("session_summary"), dict) else {}
    evaluations = row.get("evaluation_summary") if isinstance(row.get("evaluation_summary"), dict) else {}
    capabilities = row.get("capability_summary") if isinstance(row.get("capability_summary"), dict) else {}
    memory = row.get("memory_summary") if isinstance(row.get("memory_summary"), dict) else {}

    pnl_score = None if pnl_return is None else _pm12_clamp_score(50.0 + pnl_return * 100.0)
    risk_floor = {
        "low": 90.0,
        "medium": 70.0,
        "high": 45.0,
        "critical": 20.0,
        "unknown": 60.0,
    }.get(str(row.get("risk") or "unknown").lower(), 60.0)
    drawdown_score = 65.0 if drawdown is None else _pm12_clamp_score(100.0 - (drawdown * 400.0))
    risk_score = (
        None if metrics.get("quarter_window") and drawdown is None
        else round((risk_floor + drawdown_score) / 2.0, 6)
    )
    execution_score = 50.0
    if fill_rate is not None:
        execution_score = fill_rate * 100.0
        if slippage is not None:
            execution_score -= slippage * 2.0
    execution_score = _pm12_clamp_score(execution_score)
    activity_score = _pm12_clamp_score(
        (float(sessions.get("active") or 0) * 20.0)
        + (float(evaluations.get("completed") or 0) * 15.0)
        + (10.0 if capabilities.get("has_snapshot") else 0.0)
        + (float(row.get("routed_strategy_count") or 0) * 5.0)
        + min(float(memory.get("total") or 0) * 2.0, 10.0)
    )
    overall = None if pnl_score is None or risk_score is None else (
        pnl_score * _PM12_LEAGUE_SCORE_WEIGHTS["pnl"]
        + risk_score * _PM12_LEAGUE_SCORE_WEIGHTS["risk"]
        + execution_score * _PM12_LEAGUE_SCORE_WEIGHTS["execution"]
        + activity_score * _PM12_LEAGUE_SCORE_WEIGHTS["activity"]
    )
    return {
        "overall_score": round(overall, 6) if overall is not None else None,
        "pnl_score": pnl_score,
        "risk_score": risk_score,
        "execution_score": execution_score,
        "activity_score": activity_score,
    }


# --- _pm12_quarter_formula_governance_evidence_refs ---
def _pm12_quarter_formula_governance_evidence_refs() -> List[Dict[str, Any]]:
    return [
        {
            "id": _PM12_QUARTERLY_FORMULA_GOVERNANCE_REF_ID,
            "ref_id": _PM12_QUARTERLY_FORMULA_GOVERNANCE_REF_ID,
            "title": "Operator decision 2026-11-12: PnL return on capital",
            "display_label": "Operator decision 2026-11-12: PnL return on capital",
            "source_type": "governance_record",
            "source_ref": _PM12_QUARTERLY_FORMULA_DOC_REF,
            "captured_at": _PM12_QUARTERLY_FORMULA_EFFECTIVE_AT,
            "link_type": "formula_version_governance",
            "credibility": {
                "tier": "primary",
                "verified": True,
                "last_verified_at": _PM12_QUARTERLY_FORMULA_EFFECTIVE_AT,
                "verification_method": "operator_decision_in_canonical_task",
            },
            "linked_object_summary": {
                "entity_type": "ranking_formula",
                "entity_ref": "pm12-quarterly-ranking-formula",
                "display_label": "PM-12 quarterly ranking formula",
            },
            "resolved_link": {
                "availability": "available",
                "route_href": _PM12_QUARTERLY_FORMULA_DOC_REF,
                "display_label": "Open operator decision record",
                "open_in_new_tab": False,
            },
            "route_href": _PM12_QUARTERLY_FORMULA_DOC_REF,
        }
    ]


# --- _pm12_quarter_formula_version_history ---
def _pm12_quarter_formula_version_history() -> List[Dict[str, Any]]:
    evidence_ref_ids = [
        ref["ref_id"] for ref in _pm12_quarter_formula_governance_evidence_refs()
    ]
    return [
        {
            "id": f"pm12-quarterly-ranking-formula-{_PM12_LEAGUE_FORMULA_VERSION}",
            "version": _PM12_LEAGUE_FORMULA_VERSION,
            "formula_version": _PM12_LEAGUE_FORMULA_VERSION,
            "effective_at": _PM12_QUARTERLY_FORMULA_EFFECTIVE_AT,
            "change_type": "pnl_return_on_capital",
            "governance_evidence_refs": evidence_ref_ids,
            "description": "Operator decision 2026-11-12: PnL divided by persona capital; weights unchanged.",
        },
        {
            "version": "pm12-default-v1",
            "formula_version": "pm12-default-v1",
            "effective_at": "2026-05-23T00:00:00Z",
            "change_type": "baseline",
            "governance_evidence_refs": ["pm12-quarterly-ranking-formula-v1-governance"],
            "description": "Historical absolute-PnL formula; existing snapshots remain readable.",
        },
    ]


# --- _pm12_quarter_formula_payload ---
def _pm12_quarter_formula_payload() -> Dict[str, Any]:
    evidence_ref_ids = [
        ref["ref_id"] for ref in _pm12_quarter_formula_governance_evidence_refs()
    ]
    version_history = _pm12_quarter_formula_version_history()
    change_control = {
        "version_policy": "formula_version_changes_require_governance_evidence",
        "requires_governance_evidence": True,
        "governance_evidence_refs": evidence_ref_ids,
        "authority": "read_only_governance_advisory",
    }
    return {
        "id": "pm12-quarterly-ranking-formula",
        "formula_id": "pm12-quarterly-ranking-formula",
        "version": _PM12_LEAGUE_FORMULA_VERSION,
        "formula_version": _PM12_LEAGUE_FORMULA_VERSION,
        "weights": dict(_PM12_LEAGUE_SCORE_WEIGHTS),
        "pnl_formula": "clamp(50 + 100 * (pnl / capital), 0, 100)",
        "pnl_return_unit": "fraction",
        "missing_pnl_policy": "unknown_component_and_overall_score_ineligible_for_allocation",
        "score_field": "overall_score",
        "components": [
            {"key": "pnl", "label": "PnL", "weight": _PM12_LEAGUE_SCORE_WEIGHTS["pnl"]},
            {"key": "risk", "label": "Risk", "weight": _PM12_LEAGUE_SCORE_WEIGHTS["risk"]},
            {"key": "execution", "label": "Execution", "weight": _PM12_LEAGUE_SCORE_WEIGHTS["execution"]},
            {"key": "activity", "label": "Activity", "weight": _PM12_LEAGUE_SCORE_WEIGHTS["activity"]},
        ],
        "basis": "persona_return_on_capital_with_verified_period",
        "policy": "read_only_governance_advisory",
        "governance_evidence_refs": evidence_ref_ids,
        "version_history": version_history,
        "change_control": change_control,
    }


# --- _pm12_evidence_timestamp ---
def _pm12_evidence_timestamp(item: Dict[str, Any]) -> Optional[datetime]:
    source_document = item.get("source_document") if isinstance(item.get("source_document"), dict) else {}
    return _audit_datetime(source_document.get("captured_at") or item.get("created_at"))


# --- _pm12_quarter_evidence_refs ---
def _pm12_quarter_evidence_refs(
    evidence_refs: List[Dict[str, Any]],
    quarter_window: Dict[str, Any],
) -> List[Dict[str, Any]]:
    start_at = _audit_datetime(quarter_window.get("start_at"))
    end_exclusive_at = _audit_datetime(quarter_window.get("end_exclusive_at"))
    if start_at is None or end_exclusive_at is None:
        return []
    return [
        item
        for item in evidence_refs
        if not _pm12_is_unlinked_source_ingest_row(item)
        for timestamp in [_pm12_evidence_timestamp(item)]
        if timestamp is not None and start_at <= timestamp < end_exclusive_at
    ]


def _pm12_is_unlinked_source_ingest_row(item: Dict[str, Any]) -> bool:
    """Market rows from source-ingest carry real timestamps; with no linked
    entity they are not quarterly decision evidence and must not enter it."""
    if not isinstance(item, dict) or item.get("evidence_origin") != "source_ingest":
        return False
    summary = item.get("linked_object_summary")
    if isinstance(summary, dict) and str(summary.get("entity_ref") or "").strip():
        return False
    for key in ("linked_decisions", "linked_entities", "related_entities"):
        if any(isinstance(x, dict) for x in item.get(key) or []):
            return False
    return True


_PM12_QUARTER_EVIDENCE_PAGE_SIZE = 500  # owner list endpoint maximum page
_PM12_QUARTER_EVIDENCE_MAX_WORKERS = 8
_PM12_RANKING_EVIDENCE_ENTITY_TYPES = (
    "artifact", "capital_pool", "capital_sleeve", "paper_ledger", "persona",
    "persona_binding", "persona_capital_binding", "runtime", "runtime_binding",
    "strategy", "strategy_spec",
)


def _pm12_read_fn_accepts(read_fn: Any, name: str) -> bool:
    import inspect

    try:
        params = inspect.signature(read_fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _pm12_read_all_evidence_pages(
    read_fn: Any, quarter_window: Optional[Dict[str, Any]] = None,
    *, _legacy: bool = False, _deadline: Optional[float] = None,
    source_out: Optional[List[str]] = None,
) -> Optional[List[Dict[str, Any]]]:
    """Read every owner evidence page exactly (no truncation, no ordering
    assumption), or return ``None`` when the owner is unavailable.

    Every read, including the first, runs under one overall deadline equal to
    the evidence owner read timeout; the caller never blocks past it (worker
    threads are abandoned, not joined). The first page yields the owner total
    and an offset page token; the remaining offset pages are requested
    concurrently so a slow owner is waited on about once per request. A page
    that is empty after tenant filtering still carries a continuation token and
    is followed. Any unavailable page, or exceeding the deadline, marks the
    whole surface unavailable.
    """
    import concurrent.futures
    import contextvars
    import time

    try:
        from ..ports.research_knowledge_source import evidence_owner_read_timeout_seconds

        deadline = time.monotonic() + max(evidence_owner_read_timeout_seconds(), 0.05)
    except Exception:
        deadline = time.monotonic() + 4.0
    if _deadline is not None:
        deadline = _deadline
    page_size = _PM12_QUARTER_EVIDENCE_PAGE_SIZE
    # Ask the owner to page only the quarter's rows so the request count follows
    # the quarter population, not the total evidence count. An owner that
    # predates the window ignores it and the quarter filter downstream still
    # makes the output identical, only with more pages.
    window_kwargs: Dict[str, Any] = {}
    if quarter_window and _pm12_read_fn_accepts(read_fn, "captured_from"):
        start_at = _audit_datetime(quarter_window.get("start_at"))
        end_at = _audit_datetime(quarter_window.get("end_exclusive_at"))
        if start_at is not None and end_at is not None:
            window_kwargs = {
                "captured_from": start_at.isoformat(),
                "captured_before": end_at.isoformat(),
            }
    if _pm12_read_fn_accepts(read_fn, "include_summary"):
        window_kwargs["include_summary"] = False
    if quarter_window and page_size and _pm12_read_fn_accepts(read_fn, "linked_entity_types"):
        window_kwargs["linked_entity_types"] = _PM12_RANKING_EVIDENCE_ENTITY_TYPES
    if _legacy:
        window_kwargs = {}
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=_PM12_QUARTER_EVIDENCE_MAX_WORKERS)

    def _submit(token: Optional[str]) -> Any:
        return pool.submit(
            contextvars.copy_context().run,
            lambda: read_fn(page_size=page_size, page_token=token, **window_kwargs),
        )

    def _sorted(all_rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        # The unpaged read returns rows newest-first; paged owner reads keep
        # append order, so restore the same order for identical output.
        from ..ports.research_knowledge_source import evidence_ref_sort_key

        return sorted(all_rows, key=evidence_ref_sort_key, reverse=True)

    def _wait(future: Any) -> Any:
        return future.result(timeout=max(deadline - time.monotonic(), 0.0))

    try:
        first = _wait(_submit(None))
        if not first.available:
            return None
        if source_out is not None and not source_out:
            first_source = getattr(first, "source", None)
            if isinstance(first_source, str) and first_source.strip():
                source_out.append(first_source.strip())
        if not getattr(first, "owner_hints_applied", True):
            # First page already contains the full legacy population. Keep all
            # subsequent pages on it, with no repeated capability probes.
            window_kwargs = {}
        rows: List[Dict[str, Any]] = list(first.items or [])
        token = first.next_page_token
        if not token:
            return _sorted(rows)
        total = first.total
        step = int(token) if str(token).isdigit() else 0
        if isinstance(total, int) and not isinstance(total, bool) and step == page_size:
            futures = [_submit(str(o)) for o in range(step, total, step)]
            for future in futures:
                page = _wait(future)
                if not page.available:
                    return None
                if window_kwargs and not getattr(page, "owner_hints_applied", True):
                    # Mixed-version owner replicas must never mix offsets from
                    # different populations. Restart the complete legacy stream
                    # under the original request deadline.
                    return _pm12_read_all_evidence_pages(
                        read_fn, quarter_window, _legacy=True, _deadline=deadline,
                    )
                rows.extend(page.items or [])
            return _sorted(rows)
        # Opaque or short-page tokens: sequential follow, still complete.
        seen = {str(token)}
        while token:
            page = _wait(_submit(str(token)))
            if not page.available:
                return None
            if window_kwargs and not getattr(page, "owner_hints_applied", True):
                return _pm12_read_all_evidence_pages(
                    read_fn, quarter_window, _legacy=True, _deadline=deadline,
                )
            rows.extend(page.items or [])
            token = page.next_page_token
            if token is not None and str(token) in seen:
                return None
            if token is not None:
                seen.add(str(token))
        return _sorted(rows)
    except Exception:
        return None
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


# --- _pm12_public_quarter_evidence_refs ---
def _pm12_public_quarter_evidence_refs(
    identity: OperatorIdentity,
    quarter_window: Dict[str, Any],
    *,
    source_out: Optional[List[str]] = None,
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]], int, bool]:
    store = _get_active_read_store()
    # Availability is decided by the read that produced the rows, never by a
    # separate dataset_source probe.
    raw_evidence_refs: List[Dict[str, Any]] = []
    evidence_dataset_available = False
    read_fn = getattr(store, "read_evidence_refs", None) if store is not None else None
    try:
        if callable(read_fn):
            all_rows = _pm12_read_all_evidence_pages(read_fn, quarter_window, source_out=source_out)
            if all_rows is not None:
                raw_evidence_refs = all_rows
                evidence_dataset_available = True
        elif store is not None:
            raw_evidence_refs = list(store.list_evidence_refs() or [])
            src = store.dataset_source("evidence_refs")
            evidence_dataset_available = src not in ("missing", "unavailable")
            if source_out is not None and not source_out and isinstance(src, str) and src.strip():
                source_out.append(src.strip())
    except Exception:
        raw_evidence_refs = []
        evidence_dataset_available = False
    quarter_evidence_refs = (
        _pm12_quarter_evidence_refs(raw_evidence_refs, quarter_window)
        if evidence_dataset_available
        else []
    )
    try:
        capabilities = _capabilities_for_identity(identity)
    except Exception:
        capabilities = None
    processed_evidence_refs, redacted_count = redact_evidence_refs(
        identity,
        quarter_evidence_refs,
        capabilities=capabilities,
        default_kind="artifact",
    )
    return (
        [
            _management_evidence_public_item(item)
            for item in processed_evidence_refs
            if isinstance(item, dict)
        ],
        quarter_evidence_refs,
        redacted_count,
        evidence_dataset_available,
    )


# --- _pm12_quarterly_governance_command_index ---
def _pm12_quarterly_governance_command_index(
    commands: List[Dict[str, Any]],
    quarter: str,
) -> Dict[str, List[Dict[str, Any]]]:
    """Bucket the command log by persona id in one pass.

    A record is bucketed under every ``-``-delimited prefix of its id tail, a
    superset of the records ``_pm12_quarterly_ranking_governance_state``
    accepts (``startswith(pm12-<quarter>-<persona>-)``), in log order. That
    keeps the per-persona scan proportional to its own records instead of the
    whole log.
    """
    clean_quarter = str(quarter or "").strip().lower()
    index: Dict[str, List[Dict[str, Any]]] = {}
    if not clean_quarter:
        return index
    submit_prefix = f"pm12-{clean_quarter}-"
    review_prefix = f"promotion_review:pm12-{clean_quarter}-"
    for record in commands:
        target = record.get("target") if isinstance(record.get("target"), dict) else {}
        params = record.get("params") if isinstance(record.get("params"), dict) else {}
        if record.get("type") == "QuarterlyRankingRecommendationSubmit":
            key_source = str(params.get("recommendation_id") or params.get("recommendationId") or "").strip().lower()
            prefix = submit_prefix
        elif target.get("type") == ObjectType.HUMAN_GATE_ITEM.value:
            key_source = str(target.get("id") or "").strip().lower()
            prefix = review_prefix
        else:
            continue
        if not key_source.startswith(prefix):
            continue
        tail = key_source[len(prefix):]
        for position, char in enumerate(tail):
            if char == "-":
                index.setdefault(tail[:position], []).append(record)
    return index


# --- _pm12_quarterly_ranking_governance_state ---
def _pm12_quarterly_ranking_governance_state(
    persona_id: str,
    quarter: str,
    commands: Optional[List[Dict[str, Any]]] = None,
) -> str:
    # ``commands`` lets a ranking pass supply this persona's already-read
    # (and possibly pre-bucketed) command records instead of re-reading the
    # whole log for every ranked persona.
    clean_quarter = str(quarter or "").strip().lower()
    clean_persona = str(persona_id or "").strip()
    if not clean_quarter or not clean_persona:
        return "recommendation"

    has_submission = False
    has_decision = False
    decision_value = None
    applied = False
    blocked = False
    expired = False

    if commands is None:
        commands = _get_active_command_store()._get_all_commands()
    for record in commands:
        target = record.get("target") if isinstance(record.get("target"), dict) else {}
        params = record.get("params") if isinstance(record.get("params"), dict) else {}
        cmd_type = record.get("type")
        cmd_status = record.get("status")

        if cmd_type == "QuarterlyRankingRecommendationSubmit":
            rec_id = str(params.get("recommendation_id") or params.get("recommendationId") or "").strip().lower()
            if rec_id.startswith(f"pm12-{clean_quarter}-{clean_persona}-"):
                has_submission = True
                if cmd_status == "failed":
                    pass
                elif cmd_status == "blocked":
                    blocked = True
                elif cmd_status == "expired":
                    expired = True
        elif target.get("type") == ObjectType.HUMAN_GATE_ITEM.value:
            target_id = str(target.get("id") or "").strip().lower()
            if target_id.startswith(f"promotion_review:pm12-{clean_quarter}-{clean_persona}-"):
                has_decision = True
                decision_value = params.get("decision")
                if cmd_status == "executed" or cmd_status == "applied" or params.get("applied") is True:
                    applied = True
                elif cmd_status == "failed":
                    pass
                elif cmd_status == "blocked":
                    blocked = True

    if applied:
        return "applied receipt"
    if has_decision:
        if decision_value == "approve" or decision_value == "approve_with_conditions":
            return "approved review"
        elif decision_value == "reject":
            return "rejected"
    if blocked:
        return "blocked"
    if expired:
        return "expired"
    if has_submission:
        return "submitted review"
    return "recommendation"


# --- _pm12_quarterly_ranking_items ---
def _pm12_prefetch_runtime_telemetry(
    rows: List[Dict[str, Any]],
    telemetry_cache: Dict[str, Optional[Dict[str, Any]]],
    *,
    max_workers: int = 8,
) -> None:
    """Warm ``telemetry_cache`` for rows with authoritative runtime ids.

    Only successful reads are cached; a failing read is left uncached so the
    serial path re-reads it and raises exactly as before.
    """
    runtime_ids: List[str] = []
    seen: set = set()
    for row in rows:
        if "runtime_resolution" not in row:
            continue
        for runtime_id in _pm12_persona_runtime_ids(row):
            if runtime_id not in seen:
                seen.add(runtime_id)
                runtime_ids.append(runtime_id)
    if len(runtime_ids) < 2:
        return
    store = _get_active_read_store()
    read_fn = getattr(store, "get_telemetry_summary", None)
    if not callable(read_fn):
        return
    import contextvars as _cv

    def _read(runtime_id: str) -> Optional[Dict[str, Any]]:
        return read_fn(runtime_id)

    pool = ThreadPoolExecutor(max_workers=min(max_workers, len(runtime_ids)))
    try:
        futures = {
            runtime_id: pool.submit(_cv.copy_context().run, _read, runtime_id)
            for runtime_id in runtime_ids
        }
        for runtime_id, future in futures.items():
            try:
                telemetry_cache[runtime_id] = future.result()
            except Exception:
                continue
    finally:
        pool.shutdown(wait=True)


def _pm12_quarterly_ranking_items(
    rows: List[Dict[str, Any]],
    *,
    quarter_window: Dict[str, Any],
    telemetry_cache: Optional[Dict[str, Optional[Dict[str, Any]]]] = None,
) -> List[Dict[str, Any]]:
    # Explicit non-trading assistants never enter the trading cohort; ranks are
    # computed over the whole trading cohort, not renumbered per page.
    rows = [row for row in rows if not _fleet_cls.is_non_trading_persona(row)]
    if telemetry_cache is None:
        # One cache per ranking pass: runtimes shared by several personas are
        # read once, and distinct runtimes are prefetched concurrently instead
        # of one serial store round trip per persona.
        telemetry_cache = {}
        _pm12_prefetch_runtime_telemetry(rows, telemetry_cache)

    def ranking_item(row: Dict[str, Any]) -> Dict[str, Any]:
        return _pm12_persona_league_ranking_item(
            row,
            telemetry_cache=telemetry_cache,
            quarter_window=quarter_window,
        )

    def _roc_rank_value(item: Dict[str, Any]) -> Optional[float]:
        # Same rule as the league overall block: eligible rows rank by return
        # on capital from the ledger.
        return _management_number(item.get("return_on_capital")) if item.get("eligible") is True else None

    def _sort_key(item: Dict[str, Any]) -> Tuple[bool, float, str]:
        roc = _roc_rank_value(item)
        if roc is not None:
            return (True, roc, str(item.get("persona_id") or ""))
        score_val = _management_number(item.get("overall_score"))
        return (score_val is not None, score_val or 0.0, str(item.get("persona_id") or ""))

    ranked = sorted((ranking_item(row) for row in rows), key=_sort_key, reverse=True)
    items: List[Dict[str, Any]] = []
    rank_counter = 0
    commands_by_persona = (
        _pm12_quarterly_governance_command_index(
            _get_active_command_store()._get_all_commands(),
            quarter_window["quarter"],
        )
        if ranked
        else {}
    )
    for item in ranked:
        score = _management_number(item.get("overall_score"))
        roc = _roc_rank_value(item)
        rankable = roc is not None or score is not None
        rank = None
        if rankable:
            rank_counter += 1
            rank = rank_counter
        score_field = "overall_score"
        if score is None and roc is not None:
            score, score_field = roc, "return_on_capital"
        persona_id = str(item.get("persona_id") or "")
        quarter = quarter_window["quarter"]
        gov_state = _pm12_quarterly_ranking_governance_state(
            persona_id, quarter, commands_by_persona.get(persona_id.strip(), ())
        )
        ranking_item = {
            **item,
            "rank": rank,
            "score": score,
            "score_field": score_field,
            "quarter": quarter,
            "quarter_window": quarter_window,
            "formula_version": _PM12_LEAGUE_FORMULA_VERSION,
            "basis": "persona_return_on_capital_with_verified_period",
            "period": "quarter",
            "criteria": "overall",
            "governance_state": gov_state,
        }
        ranking_item["allocation_policy_input"] = (
            build_pm12_allocation_policy_input(ranking_item)
            if rank is not None and _management_number(item.get("overall_score")) is not None else None
        )
        items.append(ranking_item)
    return items


# --- _pm12_quarterly_find_persona_item ---
def _pm12_quarterly_find_persona_item(
    ranked_items: List[Dict[str, Any]],
    persona_id: str,
) -> Optional[Dict[str, Any]]:
    clean_persona_id = str(persona_id or "").strip()
    if not clean_persona_id:
        return None
    for item in ranked_items:
        item_persona_id = str(item.get("persona_id") or item.get("personaId") or item.get("id") or "").strip()
        if item_persona_id == clean_persona_id:
            return item
    return None


# --- _pm12_quarterly_find_persona_row ---
def _pm12_quarterly_find_persona_row(
    rows: List[Dict[str, Any]],
    persona_id: str,
) -> Dict[str, Any]:
    clean_persona_id = str(persona_id or "").strip()
    for row in rows:
        row_persona_id = str(row.get("persona_id") or row.get("personaId") or row.get("id") or "").strip()
        if row_persona_id == clean_persona_id:
            return row
    return {}


# --- _pm12_quarterly_component_score ---
def _pm12_quarterly_component_score(
    components: Dict[str, Any],
    score_field: str,
) -> Optional[float]:
    camel_score_fields = {
        "pnl_score": "pnlScore",
        "risk_score": "riskScore",
        "execution_score": "executionScore",
        "activity_score": "activityScore",
        "overall_score": "overallScore",
    }
    value = _management_number(components.get(score_field))
    if value is None:
        value = _management_number(components.get(camel_score_fields.get(score_field, "")))
    return value


# --- _pm12_quarterly_drilldown_contributions ---
def _pm12_quarterly_drilldown_contributions(item: Dict[str, Any]) -> List[Dict[str, Any]]:
    components = item.get("components") if isinstance(item.get("components"), dict) else {}
    formula = _pm12_quarter_formula_payload()
    contribution_rows: List[Dict[str, Any]] = []
    total_weighted = 0.0

    for component in formula.get("components") or []:
        key = str(component.get("key") or "").strip()
        if key not in _PM12_LEAGUE_RANKING_CRITERIA:
            continue
        score_field, label = _PM12_LEAGUE_RANKING_CRITERIA[key]
        weight = _management_number(component.get("weight")) or 0.0
        score = _pm12_quarterly_component_score(components, score_field)
        weighted = round(score * weight, 6) if score is not None else None
        if weighted is not None:
            total_weighted += weighted
        contribution_rows.append({
            "id": f"{item.get('persona_id') or item.get('id')}-{key}",
            "key": key,
            "label": label,
            "score_field": score_field,
            "score": score,
            "weight": weight,
            "weighted_contribution": weighted,
            "basis": "component_score_x_formula_weight",
        })

    complete = all(row["score"] is not None for row in contribution_rows)
    denominator = total_weighted if complete and total_weighted > 0 else None
    for row in contribution_rows:
        weighted = _management_number(row.get("weighted_contribution")) or 0.0
        share = round(weighted / denominator, 6) if denominator else None
        row["contribution_share"] = share

    return contribution_rows


# --- _pm12_quarterly_drilldown_payload ---
def _pm12_quarterly_drilldown_payload(
    *,
    item: Dict[str, Any],
    row: Dict[str, Any],
    quarter_window: Dict[str, Any],
    ranked_count: int,
    evidence_refs: List[Dict[str, Any]],
) -> Dict[str, Any]:
    persona_id = str(item.get("persona_id") or item.get("personaId") or item.get("id") or "")
    formula = _pm12_quarter_formula_payload()
    contributions = _pm12_quarterly_drilldown_contributions(item)
    total_weighted = None if any(entry["weighted_contribution"] is None for entry in contributions) else round(
        sum(_management_number(entry.get("weighted_contribution")) or 0.0 for entry in contributions),
        6,
    )
    score = _management_number(item.get("overall_score"))
    route_policy = row.get("route_policy_summary") if isinstance(row.get("route_policy_summary"), dict) else {}
    capabilities = row.get("capability_summary") if isinstance(row.get("capability_summary"), dict) else {}
    bindings = row.get("binding_summary") if isinstance(row.get("binding_summary"), dict) else {}
    sessions = row.get("session_summary") if isinstance(row.get("session_summary"), dict) else {}
    evaluations = row.get("evaluation_summary") if isinstance(row.get("evaluation_summary"), dict) else {}
    memory = row.get("memory_summary") if isinstance(row.get("memory_summary"), dict) else {}
    source_breakdown = {
        "metrics": item.get("metrics") or {},
        "components": item.get("components") or {},
        "health": row.get("health_summary") or {},
        "route_policy_summary": {
            "rule_count": route_policy.get("rule_count") or route_policy.get("ruleCount") or 0,
            "consult_rule_count": route_policy.get("consult_rule_count") or route_policy.get("consultRuleCount") or 0,
            "blocking_rule_count": route_policy.get("blocking_rule_count") or route_policy.get("blockingRuleCount") or 0,
            "has_policy": bool(route_policy.get("has_policy") or route_policy.get("hasPolicy")),
        },
        "capability_count": capabilities.get("skill_count") or capabilities.get("skillCount") or 0,
        "binding_count": bindings.get("total") or 0,
        "session_count": sessions.get("total") or 0,
        "evaluation_count": evaluations.get("total") or 0,
        "memory_count": memory.get("total") or 0,
    }
    summary = {
        "quarter": quarter_window["quarter"],
        "persona_id": persona_id,
        "rank": item.get("rank"),
        "ranked_count": ranked_count,
        "score": score,
        "overall_score": item.get("overall_score") or item.get("overallScore"),
        "formula_version": item.get("formula_version") or formula["formula_version"],
        "component_count": len(contributions),
        "total_weighted_contribution": total_weighted,
        "evidence_ref_count": len(evidence_refs),
        "basis": item.get("basis") or formula["basis"],
        "ranking_snapshot_id": item.get("ranking_snapshot_id"),
    }
    return {
        "id": f"pm12-quarterly-ranking-drilldown-{quarter_window['quarter'].lower()}-{persona_id}",
        "ranking_snapshot_id": item.get("ranking_snapshot_id"),
        "quarter": quarter_window["quarter"],
        "quarter_window": quarter_window,
        "persona_id": persona_id,
        "rank": item.get("rank"),
        "score": score,
        "ranking_item": item,
        "formula": formula,
        "contributions": contributions,
        "contribution_breakdown": contributions,
        "source_breakdown": source_breakdown,
        "evidence_refs": evidence_refs,
        "summary": summary,
        "links": {
            "parent_ranking": f"/bff/management/quarterly-ranking?quarter={quarter_window['quarter']}",
            "persona": f"/bff/personas/{persona_id}",
        },
    }


# --- _pm12_merge_evidence_refs ---
def _pm12_merge_evidence_refs(*groups: Any) -> List[Any]:
    merged: List[Any] = []
    seen: Set[str] = set()
    for group in groups:
        if not isinstance(group, list):
            continue
        for ref in group:
            key = _pm12_evidence_ref_key(ref)
            if not key or key in seen:
                continue
            seen.add(key)
            merged.append(json.loads(json.dumps(ref)))
    return merged


# --- _pm12_attach_ranking_evidence ---
def _pm12_attach_ranking_evidence(
    items: List[Dict[str, Any]],
    public_evidence_refs: List[Dict[str, Any]],
    *,
    canonical_evidence_refs: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    canonical_refs = canonical_evidence_refs if canonical_evidence_refs is not None else public_evidence_refs
    public_by_id = {
        _pm12_evidence_ref_key(ref): ref
        for ref in public_evidence_refs
        if _pm12_evidence_ref_key(ref)
    }
    canonical_ids_by_entity: Dict[tuple[str, str], List[str]] = {}
    for ref in canonical_refs:
        linked = (
            ref.get("linked_object_summary")
            if isinstance(ref.get("linked_object_summary"), dict)
            else {}
        )
        entity_key = (
            str(linked.get("entity_type") or "").strip().lower(),
            str(linked.get("entity_ref") or "").strip(),
        )
        ref_id = _pm12_evidence_ref_key(ref)
        if all(entity_key) and ref_id:
            canonical_ids_by_entity.setdefault(entity_key, []).append(ref_id)
    enriched: List[Dict[str, Any]] = []
    for item in items:
        linked_entities = {
            ("persona", str(item.get("persona_id") or "").strip()),
            *(('runtime', str(value).strip()) for value in item.get("runtime_ids") or []),
            *(('runtime_binding', str(value).strip()) for value in item.get("runtime_ids") or []),
            *(('persona_binding', str(value).strip()) for value in item.get("binding_ids") or []),
            *(('persona_capital_binding', str(value).strip()) for value in item.get("binding_ids") or []),
            *(('strategy', str(value).strip()) for value in item.get("strategy_ids") or []),
            *(('strategy_spec', str(value).strip()) for value in item.get("strategy_ids") or []),
            *(('artifact', str(value).strip()) for value in item.get("artifact_ids") or []),
            *(('capital_pool', str(value).strip()) for value in item.get("capital_pool_ids") or []),
            *(('capital_sleeve', str(value).strip()) for value in item.get("sleeve_ids") or []),
            ("paper_ledger", str(item.get("paper_ledger_id") or "").strip()),
        }
        linked_entities = {
            (entity_type, entity_ref)
            for entity_type, entity_ref in linked_entities
            if entity_ref
        }
        canonical_ref_ids = sorted({
            ref_id
            for entity_key in linked_entities
            for ref_id in canonical_ids_by_entity.get(entity_key, [])
        })
        telemetry_refs = list(item.get("evidence_refs") or [])
        snapshot_evidence_ref_ids = sorted({
            *(_pm12_evidence_ref_key(ref) for ref in telemetry_refs),
            *canonical_ref_ids,
        } - {""})
        visible_scoped_refs = [
            public_by_id[ref_id]
            for ref_id in canonical_ref_ids
            if ref_id in public_by_id
        ]
        visible_refs = _pm12_merge_evidence_refs(
            telemetry_refs,
            visible_scoped_refs,
        )
        enriched.append({
            **item,
            "evidence_refs": visible_refs,
            "evidence_ref_ids": sorted({
                _pm12_evidence_ref_key(ref)
                for ref in visible_refs
                if _pm12_evidence_ref_key(ref)
            }),
            "_snapshot_evidence_ref_ids": snapshot_evidence_ref_ids,
        })
    return enriched


# --- _enrich_persona_item_with_bindings ---
def _enrich_persona_item_with_bindings(
    item: Dict[str, Any],
    *,
    bindings: Optional[List[Dict[str, Any]]] = None,
    runtimes: Optional[List[Dict[str, Any]]] = None,
    persona: Optional[Dict[str, Any]] = None,
    league_entry: Optional[Dict[str, Any]] = None,
    authoritative_sessions: Optional[Sequence[Dict[str, Any]]] = None,
    persona_sessions: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    persona_id = str(item.get("persona_id") or item.get("personaId") or item.get("id") or "")
    if not persona_id:
        return item

    enriched = dict(item)
    if bindings is None:
        try:
            bindings = _get_active_read_store().list_bindings(persona_id=persona_id) or []
        except Exception:
            bindings = []
    if runtimes is None:
        try:
            runtimes = _get_active_read_store().list_runtime_bindings() or []
        except Exception:
            runtimes = []
    if persona is None:
        try:
            persona = _get_active_read_store().get_persona(persona_id) or {}
        except Exception:
            persona = {}
    if league_entry is None:
        try:
            league_entry = _get_active_read_store().get_persona_league_entry(persona_id) or {}
        except Exception:
            league_entry = {}

    raw_metadata = persona.get("metadata") if isinstance(persona.get("metadata"), dict) else {}
    binding_context_item = {
        **item,
        # Session observations may locate candidate records, but they cannot
        # choose an authoritative RuntimeBinding.
        "runtime_ids": [],
        "binding_id": (
            league_entry.get("binding_id")
            or league_entry.get("persona_capital_binding_id")
            or raw_metadata.get("binding_id")
            or raw_metadata.get("persona_capital_binding_id")
            or item.get("binding_id")
        ),
        "runtime_binding_id": (
            league_entry.get("runtime_binding_id")
            or raw_metadata.get("runtime_binding_id")
            or item.get("runtime_binding_id")
        ),
        "capital_sleeve_id": (
            league_entry.get("capital_sleeve_id")
            or raw_metadata.get("capital_sleeve_id")
            or item.get("capital_sleeve_id")
        ),
        "deployment_stage": (
            league_entry.get("deployment_stage")
            or raw_metadata.get("deployment_stage")
            or raw_metadata.get("capital_mode")
            or item.get("deployment_stage")
        ),
    }
    binding, runtime, binding_resolution = _pm12_binding_runtime_context(
        persona_id=persona_id,
        item=binding_context_item,
        bindings=bindings,
        runtimes=runtimes,
    )
    runtime_mode = str(runtime.get("deployment_mode") or "").strip().lower()
    runtime_mode = {
        "paper_running": "paper",
        "canary_running": "canary",
        "live_running": "live",
    }.get(runtime_mode, runtime_mode)
    if runtime and runtime_mode in _PERSONA_FLEET_RUNNING_STAGE_STATES:
        runtime_resolution = "active"
    elif runtime:
        runtime_resolution = "invalid_deployment_mode"
    elif "runtime_ambiguous" in binding_resolution:
        runtime_resolution = "ambiguous"
    elif any(_pm12_record_freshness_issue(record) for record in runtimes):
        runtime_resolution = "stale"
    elif any(record.get("retired_at") not in (None, "") for record in runtimes):
        runtime_resolution = "retired"
    elif "runtime_inactive" in binding_resolution or (
        runtimes
        and not any(
            _pm12_record_lifecycle_is_active(
                record,
                fields=("status", "state"),
                active_values={"active", "running", "idle", "paused", "pending_pause"},
            )
            for record in runtimes
        )
    ):
        runtime_resolution = "inactive"
    elif "mismatch" in binding_resolution:
        runtime_resolution = "identity_mismatch"
    else:
        runtime_resolution = "missing"
    runtime_session, session_resolution = _pm12_runtime_session_resolution(
        persona_id,
        runtime,
        authoritative_sessions=authoritative_sessions,
        persona_sessions=persona_sessions,
    )
    matching_runtimes = [runtime] if runtime else []

    strategy_ids = []
    binding_ids = []
    pool_ids = []
    runtime_ids: List[str] = []
    sleeve_ids = []
    artifact_ids = []
    broker_ids = []

    for b in ([binding] if binding else []):
        binding_id = str(
            b.get("binding_id")
            or b.get("persona_capital_binding_id")
            or b.get("id")
            or ""
        ).strip()
        if binding_id:
            binding_ids.append(binding_id)
        binding_strategy_id = _persona_fleet_record_value(b, "strategy_id")
        if binding_strategy_id:
            strategy_ids.append(str(binding_strategy_id))
        binding_pool_id = _persona_fleet_record_value(b, "capital_pool_id", "pool_id")
        if binding_pool_id:
            pool_ids.append(str(binding_pool_id))
        binding_sleeve_id = _persona_fleet_record_value(
            b,
            "capital_sleeve_id",
            "sleeve_id",
        )
        if binding_sleeve_id:
            sleeve_ids.append(str(binding_sleeve_id))
        binding_broker_id = _persona_fleet_record_value(b, "broker_id")
        if binding_broker_id:
            broker_ids.append(str(binding_broker_id))

    for r in matching_runtimes:
        if r.get("runtime_id"):
            runtime_ids.append(str(r["runtime_id"]))
        if r.get("strategy_id"):
            strategy_ids.append(str(r["strategy_id"]))
        elif r.get("params", {}).get("strategy_id"):
            strategy_ids.append(str(r["params"]["strategy_id"]))
        runtime_pool_id = _persona_fleet_record_value(r, "capital_pool_id", "pool_id")
        if runtime_pool_id:
            pool_ids.append(str(runtime_pool_id))
        runtime_sleeve_id = _persona_fleet_record_value(r, "capital_sleeve_id", "sleeve_id")
        if runtime_sleeve_id:
            sleeve_ids.append(str(runtime_sleeve_id))
        runtime_artifact_id = _persona_fleet_record_value(r, "artifact_id")
        if runtime_artifact_id:
            artifact_ids.append(str(runtime_artifact_id))
        runtime_broker_id = _persona_fleet_record_value(r, "broker_id")
        if runtime_broker_id:
            broker_ids.append(str(runtime_broker_id))

    deployment_stage = runtime.get("deployment_mode") or "none"
    capital_mode = {
        "paper_running": "paper",
        "canary_running": "canary",
        "live_running": "live",
    }.get(str(deployment_stage or "").strip().lower(), str(deployment_stage or "").strip().lower())
    if capital_mode not in _PERSONA_FLEET_RUNNING_STAGE_STATES:
        capital_mode = "none"
        deployment_stage = "none"
    else:
        deployment_stage = capital_mode
    source_pool_id = (
        _persona_fleet_record_value(binding, "capital_pool_id", "pool_id")
        or _persona_fleet_record_value(runtime, "capital_pool_id", "pool_id")
    )
    if capital_mode == "paper" and not source_pool_id:
        source_pool_id = raw_metadata.get("legacy_paper_capital_pool_id")
    live_pool_id = _persona_fleet_live_capital_pool_id(
        capital_mode=capital_mode,
        pool_id=source_pool_id,
        league_entry={},
        raw_metadata={},
        context_metadata={},
        binding=binding,
    )
    paper_ledger_id = _persona_fleet_paper_ledger_id(
        persona_id=persona_id,
        capital_mode=capital_mode,
        league_entry=league_entry,
        raw_metadata=raw_metadata,
        context_metadata={},
        binding=binding,
        runtime=runtime,
    )
    capital_projection = _persona_fleet_capital_binding_projection(
        persona_id=persona_id,
        capital_mode=capital_mode,
        deployment_stage=deployment_stage,
        paper_ledger_id=paper_ledger_id,
        live_pool_id=live_pool_id,
        binding=binding,
        runtime=runtime,
        league_entry={},
        raw_metadata={},
        context_metadata={},
    )
    lifecycle_state = (
        persona.get("lifecycle_state")
        or persona.get("status")
        or item.get("state")
        or item.get("stage")
        or "unknown"
    )
    normalized_lifecycle = (
        _persona_record_projected_state(persona)
        if persona
        else _normalize_lifecycle_state(lifecycle_state)
    )
    if normalized_lifecycle in _PERSONA_NON_RUNNING_PROJECTED_STATES:
        stage = normalized_lifecycle
    elif (
        runtime
        and capital_mode in _PERSONA_FLEET_RUNNING_STAGE_STATES
        and _is_persona_lifecycle_operational(lifecycle_state)
    ):
        stage = f"{capital_mode}_running"
    else:
        stage = "not_running"
    stage_capital_mode = {
        "paper_running": "paper",
        "canary_running": "canary",
        "live_running": "live",
    }.get(stage)
    stage_binding_mismatch = False
    binding_for_weight = binding
    runtime_for_weight = runtime
    if stage_binding_mismatch:
        binding_resolution = f"{binding_resolution}_stage_mismatch"
    binding_identity_failed = any(
        token in binding_resolution
        for token in ("ambiguous", "mismatch", "inactive")
    )
    identity_resolution_failed = (
        not runtime
        or runtime_resolution != "active"
        or binding_identity_failed
        or (capital_mode in {"canary", "live"} and not binding)
    )
    if identity_resolution_failed:
        binding_for_weight = {}
        runtime_for_weight = {}
        binding_ids = []
        pool_ids = []
        sleeve_ids = []
    if stage_capital_mode == "paper":
        capital_mode = "paper"
        live_pool_id = None
        paper_ledger_id = _persona_fleet_paper_ledger_id(
            persona_id=persona_id,
            capital_mode="paper",
            league_entry=league_entry,
            raw_metadata=raw_metadata,
            context_metadata={},
            binding=binding if not stage_binding_mismatch else {},
            runtime=runtime if not stage_binding_mismatch else {},
        )
        capital_projection = _persona_fleet_capital_binding_projection(
            persona_id=persona_id,
            capital_mode="paper",
            deployment_stage="paper",
            paper_ledger_id=paper_ledger_id,
            live_pool_id=None,
            binding={},
            runtime={},
            league_entry={},
            raw_metadata={},
            context_metadata={},
        )
        pool_ids = []
        sleeve_ids = []
    elif identity_resolution_failed and stage_capital_mode:
        capital_mode = stage_capital_mode
        live_pool_id = None
        capital_projection = _persona_fleet_capital_binding_projection(
            persona_id=persona_id,
            capital_mode=stage_capital_mode,
            deployment_stage=stage_capital_mode,
            paper_ledger_id=None,
            live_pool_id=None,
            binding={},
            runtime={},
            league_entry={},
            raw_metadata={},
            context_metadata={},
        )
    elif identity_resolution_failed:
        capital_mode = "none"
        live_pool_id = None
        paper_ledger_id = None
        capital_projection = _persona_fleet_capital_binding_projection(
            persona_id=persona_id,
            capital_mode="none",
            deployment_stage="none",
            paper_ledger_id=None,
            live_pool_id=None,
            binding={},
            runtime={},
            league_entry={},
            raw_metadata={},
            context_metadata={},
        )
    capital_projection["stage"] = stage
    capital_projection["capital_binding"]["stage"] = stage
    authoritative_current_weight = None
    authoritative_target_weight = None
    current_weight_source = "unavailable"
    for source_name, record in (
        ("persona_binding", binding_for_weight),
        ("runtime_binding", runtime_for_weight),
    ):
        value = _persona_fleet_record_value(
            record,
            "current_weight",
            "currentWeight",
            "allocation_weight",
            "weight",
        )
        if value not in (None, "") and not isinstance(value, bool):
            try:
                parsed_weight = float(value)
                if math.isfinite(parsed_weight) and 0.0 <= parsed_weight <= 1.0:
                    authoritative_current_weight = parsed_weight
                    current_weight_source = source_name
                else:
                    current_weight_source = f"{source_name}_invalid"
                break
            except (TypeError, ValueError):
                current_weight_source = f"{source_name}_invalid"
                break
    for record in (binding_for_weight, runtime_for_weight):
        value = _persona_fleet_record_value(
            record,
            "target_weight",
            "targetWeight",
            "proposed_weight",
        )
        if value not in (None, "") and not isinstance(value, bool):
            try:
                parsed_weight = float(value)
                if math.isfinite(parsed_weight) and 0.0 <= parsed_weight <= 1.0:
                    authoritative_target_weight = parsed_weight
                break
            except (TypeError, ValueError):
                break
    capital_projection["current_weight"] = authoritative_current_weight
    capital_projection["target_weight"] = authoritative_target_weight
    capital_projection["capital_binding"]["current_weight"] = authoritative_current_weight
    capital_projection["capital_binding"]["target_weight"] = authoritative_target_weight
    if stage == "paper_running":
        capital_projection["current_weight"] = None
        capital_projection["target_weight"] = None
        capital_projection["capital_binding"]["current_weight"] = None
        capital_projection["capital_binding"]["target_weight"] = None
        current_weight_source = "not_applicable_paper_ledger"

    projected_sleeve_id = capital_projection.get("capital_sleeve_id")
    if projected_sleeve_id:
        sleeve_ids.append(str(projected_sleeve_id))
    if live_pool_id:
        pool_ids.append(str(live_pool_id))
    elif capital_mode == "paper":
        pool_ids = []

    enriched["strategy_ids"] = sorted(set(strategy_ids))
    enriched["binding_ids"] = sorted(set(binding_ids))
    enriched["capital_pool_ids"] = sorted(set(pool_ids))
    enriched["runtime_ids"] = sorted(set(runtime_ids))
    enriched["sleeve_ids"] = sorted(set(sleeve_ids))
    enriched["artifact_ids"] = sorted(set(artifact_ids))
    enriched["broker_ids"] = sorted(set(broker_ids))

    if strategy_ids:
        enriched["strategy_id"] = strategy_ids[0]
    enriched["capital_pool_id"] = live_pool_id
    enriched["pool_id"] = live_pool_id
    if runtime_ids:
        enriched["runtime_id"] = runtime_ids[0]
    if runtime:
        resolved_rb_id = _trading_binding_id_of(runtime)
        if resolved_rb_id:
            enriched["runtime_binding_id"] = resolved_rb_id
    enriched["sleeve_id"] = projected_sleeve_id
    if artifact_ids:
        enriched["artifact_id"] = artifact_ids[0]
    if broker_ids:
        enriched["broker_id"] = broker_ids[0]

    enriched.update({
        "stage": stage,
        "deployment_stage": str(deployment_stage or "none").strip().lower() or "none",
        "capital_mode": capital_mode,
        "capital_scope": capital_projection.get("capital_scope"),
        "capital_scope_id": capital_projection.get("capital_scope_id"),
        "capital_sleeve_id": projected_sleeve_id,
        "paper_ledger_id": paper_ledger_id,
        "current_weight": capital_projection.get("current_weight"),
        "target_weight": capital_projection.get("target_weight"),
        "binding_state": capital_projection.get("binding_state"),
        "binding_resolution": binding_resolution,
        "runtime_resolution": runtime_resolution,
        "session_resolution": session_resolution,
        "session_id": (
            runtime_session.get("session_id") or runtime_session.get("id")
            if runtime_session
            else None
        ),
        "session_authority": (
            runtime_session.get("session_authority")
            if runtime_session
            else None
        ),
        "capital_binding": capital_projection.get("capital_binding"),
        "current_weight_source": current_weight_source,
    })

    return enriched


# --- _lifecycle_owner_review_state ---
def _lifecycle_owner_review_state(saved: Dict[str, Any], *, tenant_id: str) -> Dict[str, Any]:
    """Read the evaluator's persisted lifecycle proposal back from its Governance owner.

    The ApprovalDecision is the only approval record: this never creates, votes
    or translates one. Advisory entries have no proposal and stay non-executable.
    """
    request = saved.get("governance_request")
    state: Dict[str, Any] = {"submitted": False, "submit_status": "not_applicable", "decision": None,
                             "decided_at": None, "decided_by": None, "owner_decision": None}
    if not isinstance(request, dict) or not request.get("decision_id"):
        return {**state, "status": "advisory_report", "decision_status": "not_applicable"}
    decision_id = str(request["decision_id"])
    try:
        row = _get_active_read_store().get_approval_decision(decision_id)
    except Exception:
        row = None
    promotion = request.get("target_type") == "paper_canary_candidacy"
    if promotion:
        content = {k: saved.get(k) for k in ("persona_id", "quarter", "ranking_snapshot_id", "from_stage", "to_stage",
                                            "rule_summary", "rationale", "evidence_ref_ids")}
        if "panel_memo" in saved:
            content["panel_memo"] = saved["panel_memo"]
        digest = hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
        subject = (row.get("metadata") or {}).get("subject") if isinstance(row, dict) else None
        bound_subject = (
            isinstance(subject, dict) and subject == request.get("subject")
            and all(subject.get(k) == saved.get(k) for k in ("persona_id", "quarter", "ranking_snapshot_id", "from_stage", "to_stage"))
            and subject.get("from_stage") == "paper" and subject.get("to_stage") == "canary_candidate"
            and subject.get("proposal_content_digest") == digest
            and row.get("target_version") == saved.get("ranking_snapshot_id")
        )
    else:
        digest = hashlib.sha256(json.dumps({
            "persona_id": str(saved.get("persona_id") or ""), "action_id": str(saved.get("action_id") or ""),
            "from_state": str(saved.get("from_state") or ""), "rationale": str(saved.get("rationale") or "").strip(),
            "evidence_ref_ids": sorted(saved.get("evidence_ref_ids") or []),
        }, sort_keys=True).encode()).hexdigest()
        subject = (row.get("metadata") or {}).get("subject") if isinstance(row, dict) else None
        bound_subject = (isinstance(subject, dict) and subject.get("persona_id") == saved.get("persona_id")
                         and subject.get("from_state") == saved.get("from_state")
                         and subject.get("to_state") == request.get("to_state"))
    owned = (
        isinstance(row, dict)
        and str(row.get("decision_id") or "") == decision_id
        and str(row.get("tenant_id") or "") == tenant_id
        and str(row.get("target_id") or "") == str(saved.get("persona_id") or "")
        and row.get("proposal_id") == saved.get("recommendation_id")
        and row.get("target_type") == ("paper_canary_candidacy" if promotion else "persona_lifecycle_transition")
        and bound_subject and row.get("proposal_content_digest") == digest
    )
    if not owned:
        return {**state, "submitted": True, "submit_status": "owner_unavailable", "status": "owner_unavailable",
                "decision_status": "unavailable", "owner_decision": {"decision_id": decision_id, "available": False}}
    votes = ((row.get("metadata") or {}).get("approvals")) or []
    decision_state = str(row.get("decision_state") or "")
    decided = decision_state == "decided"
    pending = decision_state in ("", "proposed", "under_review")
    return {
        **state, "submitted": True, "submit_status": "owner_proposed",
        "status": "pending_human_gate" if pending else ("decision_rejected" if row.get("decision") == "rejected" else "decision_accepted") if decided else f"decision_{decision_state}",
        "decision_status": "pending" if pending else decision_state,
        "decision": row.get("decision") if decided else None,
        "decided_at": row.get("decided_at") if decided else None,
        "decided_by": row.get("actor_id") if decided else None,
        "owner_decision": {
            "decision_id": decision_id, "available": True, "to_state": subject.get("to_stage") if promotion else subject["to_state"],
            "decision_state": row.get("decision_state"), "version": row.get("version"),
            "vote_count": len(votes) if isinstance(votes, list) else 0,
            "proposal_content_digest": row.get("proposal_content_digest"),
        },
    }


# --- _pm12_quarterly_recommendations ---
def _pm12_quarterly_recommendations(
    ranked_items: List[Dict[str, Any]],
    *,
    quarter_window: Dict[str, Any],
    evidence_refs: List[Dict[str, Any]],
    tenant_id: str = "",
) -> List[Dict[str, Any]]:
    result = evaluator_results.saved_evaluator_result(quarter_window["quarter"]) or {}
    recommendations: List[Dict[str, Any]] = []
    snapshots: Dict[str, Dict[str, Any]] = {}
    # ranked_items is already tenant/persona-visibility filtered for the caller.
    visible_persona_ids = {i.get("persona_id") for i in ranked_items if isinstance(i, dict)}
    for saved in result.get("items") or []:
        if saved.get("persona_id") not in visible_persona_ids:
            continue  # fail closed: caller cannot see this persona
        snapshot_id = str(saved.get("ranking_snapshot_id") or "")
        if snapshot_id not in snapshots:
            try:
                record = _get_ranking_write_owner().get_ranking_snapshot(snapshot_id)
                if not isinstance(record, dict):
                    raise LookupError("saved evaluator snapshot is missing")
            except Exception as exc:
                raise _bff_error(503, ErrorCode.DEPENDENCY_UNAVAILABLE, "Saved ranking snapshot unavailable",
                                 "The evaluator result cannot be resolved from Rankings.") from exc
            snapshots[snapshot_id] = record
        item = next(
            (
                i for i in snapshots[snapshot_id].get("items") or []
                if isinstance(i, dict) and i.get("persona_id") == saved.get("persona_id")
            ),
            None,
        )
        if item is None:
            continue  # fail closed: evaluated snapshot cannot be resolved
        recommendations.append(
            _pm12_quarterly_recommendation_item(
                {**json.loads(json.dumps(item)), "ranking_snapshot_id": snapshot_id, "evidence_refs": []},
                action_id=saved["action_id"],
                quarter_window=quarter_window,
                evidence_refs=[],
                saved={**saved, "evaluator_run_id": result.get("run_id"), "evaluated_at": result.get("evaluated_at")},
                tenant_id=tenant_id,
            )
        )
    recommendations.sort(
        key=lambda entry: (
            _HUMAN_INBOX_PRIORITY_RANK.get(str(entry.get("priority") or "unknown"), 0),
            -int(entry.get("rank") or 0),
            str(entry.get("action_id") or ""),
            str(entry.get("persona_id") or ""),
        ),
        reverse=True,
    )
    return recommendations


# --- _promotion_review_item_from_recommendation ---
def _promotion_review_item_from_recommendation(
    recommendation: Dict[str, Any],
) -> Dict[str, Any]:
    recommendation_id = str(
        recommendation.get("recommendation_id")
        or recommendation.get("id")
        or ""
    )
    review_id = _promotion_review_revision_id(
        recommendation_id,
        recommendation.get("ranking_snapshot_id"),
    )
    owner_state = recommendation.get("human_review_state") or {}
    action_id = str(recommendation.get("action_id") or "")
    stage_path = _promotion_review_stage_path(recommendation)
    target_stage = str(stage_path.get("target_stage") or "governance_review")
    status = str(owner_state.get("status") or "advisory_report")
    decision_status = str(owner_state.get("decision_status") or "not_applicable")
    owner = owner_state.get("owner_decision") or {}
    # Terminal decisions leave the approval queue; their authoritative readback is the Governance owner.
    inbox_id = f"approval:{owner['decision_id']}" if owner.get("available") and decision_status == "pending" else None
    owner_href = f"/api/v1/approval-decisions/{quote(str(owner['decision_id']), safe='')}" if owner.get("available") else None
    governance = {
        "requires_human_gate_decision": True,
        "decision_status": decision_status,
        "live_capital_mutation": False,
        "direct_live_capital_mutation": False,
        "paper_to_canary_gate": stage_path.get("review_kind") == "paper_to_canary_review",
        "canary_to_live_gate": stage_path.get("review_kind") == "canary_to_live_review",
        "live_ranking_review": stage_path.get("review_kind") == "live_ranking_review",
        "live_promotion_requires_separate_human_gate": bool(stage_path.get("live_requires_separate_human_gate", True)),
        "policy": "promotion_governance_human_gate_no_direct_live_capital",
    }
    item: Dict[str, Any] = {
        "id": review_id,
        "review_id": review_id,
        "promotion_review_id": review_id,
        "recommendation_id": recommendation_id,
        "ranking_snapshot_id": recommendation.get("ranking_snapshot_id"),
        "quarter": recommendation.get("quarter"),
        "quarter_window": recommendation.get("quarter_window"),
        "persona_id": recommendation.get("persona_id"),
        "name": recommendation.get("name"),
        "owner": recommendation.get("owner"),
        "rank": recommendation.get("rank"),
        "score": recommendation.get("score"),
        "tier": recommendation.get("tier"),
        "stage": recommendation.get("stage"),
        "capital_scope": recommendation.get("capital_scope"),
        "capital_scope_id": recommendation.get("capital_scope_id"),
        "capital_pool_id": recommendation.get("capital_pool_id"),
        "capital_sleeve_id": recommendation.get("capital_sleeve_id"),
        "paper_ledger_id": recommendation.get("paper_ledger_id"),
        "current_weight": recommendation.get("current_weight"),
        "current_weight_source": recommendation.get("current_weight_source"),
        "eligible": recommendation.get("eligible"),
        "exclusion_reason": recommendation.get("exclusion_reason"),
        "exclusion_reasons": list(recommendation.get("exclusion_reasons") or []),
        "exclusion_codes": list(recommendation.get("exclusion_codes") or []),
        "action_id": action_id,
        "action_label": recommendation.get("action_label"),
        "priority": recommendation.get("priority"),
        "risk_level": recommendation.get("risk_level"),
        "status": status,
        "decision_status": decision_status,
        "submitted": bool(owner_state.get("submitted")),
        "submit_status": owner_state.get("submit_status"),
        "human_inbox_id": inbox_id,
        "owner_decision": owner_state.get("owner_decision"),
        "allowedActions": {
            "canSubmit": False,
            "canApprove": False,
            "canApproveWithConditions": False,
            "canReject": False,
        },
        "promotion_path": stage_path,
        "review_kind": stage_path.get("review_kind"),
        "rationale": recommendation.get("rationale"),
        "rationale_codes": list(recommendation.get("rationale_codes") or []),
        "metrics": json.loads(json.dumps(recommendation.get("metrics") or {})),
        "components": json.loads(json.dumps(recommendation.get("components") or {})),
        "evidence_refs": json.loads(json.dumps(recommendation.get("evidence_refs") or [])),
        "evidence_ref_ids": list(recommendation.get("evidence_ref_ids") or []),
        "source_recommendation": json.loads(json.dumps(recommendation)),
        "governance": governance,
        "requires_human_gate_decision": True,
        "live_capital_mutation": False,
        "direct_live_capital_mutation": False,
        "policy": "promotion_governance_human_gate_no_direct_live_capital",
        "links": {
            "persona": f"/bff/personas/{recommendation.get('persona_id')}",
            "recommendation": "/bff/management/quarterly-ranking/recommendations",
            "detail": f"/bff/management/promotion-reviews/{quote(review_id, safe='')}",
            "human_inbox": f"/bff/management/human-inbox/{quote(inbox_id, safe=':')}" if inbox_id else None,
            "owner_decision": owner_href,
        },
    }
    return item


# --- _promotion_review_items ---
@request_read_scope()
def _promotion_review_items(
    identity: OperatorIdentity,
    *,
    snapshot_at: str,
    quarter: Optional[str],
    state: Optional[str] = None,
    archetype: Optional[str] = None,
    q: str = "",
) -> tuple[List[Dict[str, Any]], Dict[str, Any], int, bool]:
    quarter_window = _pm12_quarter_window(quarter, snapshot_at)
    caller_tenant_id = str(_bff_me_tenant_payload(identity, requested_tenant=None)["id"])
    rows = _pm12_persona_league_rows(tenant_id=caller_tenant_id, include_route_policy=False, include_health=False, include_allowed_actions=False)
    ranked_items = _pm12_quarterly_items_shared(rows, quarter_window=quarter_window)
    (
        public_evidence_refs,
        canonical_evidence_refs,
        redacted_count,
        evidence_dataset_available,
    ) = _pm12_public_quarter_evidence_refs(
        identity,
        quarter_window,
    )
    ranked_items = _pm12_attach_ranking_evidence(
        ranked_items,
        public_evidence_refs,
        canonical_evidence_refs=canonical_evidence_refs,
    )
    ranked_items, ranking_snapshot_id = _pm12_attach_ranking_snapshot(
        ranked_items,
        surface="quarterly",
        period=quarter_window["quarter"],
    )
    ranked_items = _pm12_filter_persona_items(
        ranked_items,
        state=state,
        archetype=archetype,
        q=q,
    )
    recommendations = _pm12_quarterly_recommendations(
        ranked_items,
        quarter_window=quarter_window,
        evidence_refs=public_evidence_refs,
        tenant_id=caller_tenant_id,
    )
    reviews = [
        _promotion_review_item_from_recommendation(item)
        for item in recommendations
        if str(item.get("action_id") or "") in _PROMOTION_REVIEW_ACTION_IDS
    ]
    return reviews, quarter_window, redacted_count, evidence_dataset_available


# --- _promotion_review_surfaces ---
def _promotion_review_surfaces(
    *,
    snapshot_at: str,
    evidence_dataset_available: bool,
) -> Dict[str, Dict[str, Any]]:
    source_surfaces = _pm12_persona_league_source_surfaces(snapshot_at)
    formula_surface = _composed_surface_status(snapshot_at=snapshot_at, available=True)
    evidence_surface = _dataset_surface_status(
        "evidence_refs",
        snapshot_at=snapshot_at,
        has_data=evidence_dataset_available,
        missing_message="Evidence reference read surface is unavailable.",
        service_surface_rules=True,
    )
    approval_queue_surface = _dataset_surface_status("approval_queue_items", snapshot_at=snapshot_at, service_surface_rules=True)
    human_gate_surface = _dataset_surface_status("approval_decisions", snapshot_at=snapshot_at, service_surface_rules=True)
    recommendations_surface = _aggregate_group_surface(
        "quarterly_ranking_recommendations",
        [*source_surfaces.values(), formula_surface, evidence_surface, approval_queue_surface, human_gate_surface],
        snapshot_at=snapshot_at,
        unavailable_message="Quarterly ranking recommendations aggregate unavailable.",
        degraded_message="Quarterly ranking recommendations are degraded because one or more source surfaces are degraded.",
    )
    promotion_reviews_surface = _aggregate_group_surface(
        "promotion_reviews",
        [recommendations_surface, approval_queue_surface, human_gate_surface],
        snapshot_at=snapshot_at,
        unavailable_message="Promotion review aggregate unavailable.",
        degraded_message="Promotion review aggregate is degraded because one or more governance surfaces are degraded.",
    )
    return {
        "promotion_reviews": promotion_reviews_surface,
        "quarterly_ranking_recommendations": recommendations_surface,
        "formula": formula_surface,
        "evidence_refs": evidence_surface,
        "knowledge_evidence": evidence_surface,
        "human_inbox": _composed_surface_status(snapshot_at=snapshot_at),
        "governance_queue": approval_queue_surface,
        "human_gate_decision": human_gate_surface,
        **source_surfaces,
    }


# --- _promotion_review_find ---
def _promotion_review_find(
    identity: OperatorIdentity,
    review_id: str,
    *,
    snapshot_at: str,
    quarter: Optional[str] = None,
    include_historical: bool = True,
) -> tuple[Optional[Dict[str, Any]], Dict[str, Any], int, bool]:
    clean_id = _promotion_review_clean_id(review_id)
    resolved_quarter = quarter or _promotion_review_quarter_from_id(clean_id)
    reviews, quarter_window, redacted_count, evidence_dataset_available = _promotion_review_items(
        identity,
        snapshot_at=snapshot_at,
        quarter=resolved_quarter,
    )
    for item in reviews:
        identifiers = {
            str(item.get("id") or ""),
            str(item.get("review_id") or ""),
            str(item.get("promotion_review_id") or ""),
            str(item.get("recommendation_id") or ""),
        }
        if clean_id in identifiers:
            return item, quarter_window, redacted_count, evidence_dataset_available
    if include_historical:
        for item in _submitted_promotion_review_records(
            identity,
            snapshot_at=snapshot_at,
        ):
            identifiers = {
                str(item.get("id") or ""),
                str(item.get("review_id") or ""),
                str(item.get("promotion_review_id") or ""),
            }
            if clean_id in identifiers:
                return (
                    item,
                    quarter_window,
                    redacted_count,
                    evidence_dataset_available,
                )
    return None, quarter_window, redacted_count, evidence_dataset_available


# --- _project_persona_league_row ---
def _project_persona_league_row(
    raw: Dict[str, Any],
    *,
    runtime_bindings: Optional[Sequence[Dict[str, Any]]] = None,
    persona_bindings: Optional[Sequence[Dict[str, Any]]] = None,
    persona_sessions: Optional[Sequence[Dict[str, Any]]] = None,
    authoritative_sessions: Optional[Sequence[Dict[str, Any]]] = None,
    include_route_policy: bool = True,
    include_health: bool = True,
    include_allowed_actions: bool = True,
    routed_strategies: Optional[int] = None,
) -> Dict[str, Any]:
    persona_id = str(raw.get("persona_id") or raw.get("id") or "")
    metadata = dict(raw.get("metadata") or {}) if isinstance(raw.get("metadata"), dict) else {}
    state = _persona_record_projected_state(raw)
    is_retired = state == "retired"
    if is_retired:
        runtime_bindings, persona_bindings, persona_sessions, authoritative_sessions = [], [], [], []
    routed = 0 if is_retired else (_routed_strategies_for_persona(persona_id) if routed_strategies is None else int(routed_strategies))
    route_policy = _pm12_persona_route_summary(persona_id, policy={} if is_retired else None) if include_route_policy else None
    capabilities = _pm12_persona_capability_summary(persona_id, snapshot={} if is_retired else None)
    bindings = _pm12_persona_binding_summary(
        persona_id,
        runtime_bindings=runtime_bindings,
        bindings=persona_bindings,
    )
    sessions = _pm12_persona_session_summary(
        persona_id,
        persona_sessions=persona_sessions,
        persona_bindings=persona_bindings,
        runtime_bindings=runtime_bindings,
        authoritative_sessions=authoritative_sessions,
    )
    evaluations = _pm12_persona_evaluation_summary(persona_id, teaching=[] if is_retired else None)
    memory = _pm12_persona_memory_summary(persona_id)
    health = _pm12_persona_health_summary(raw, sessions, capabilities) if include_health else None
    allowed_actions = ({} if is_retired else (_get_active_read_store().get_persona_allowed_actions(persona_id) or {})) if include_allowed_actions else None
    enabled_actions = sorted(str(action_id) for action_id, enabled in allowed_actions.items() if enabled) if allowed_actions is not None else None
    archetype = str(
        metadata.get("archetype")
        or raw.get("strategy_family")
        or raw.get("mandate")
        or "generalist"
    )
    row: Dict[str, Any] = {
        "id": persona_id,
        "persona_id": persona_id,
        "name": raw.get("name") or persona_id,
        "owner": metadata.get("owner") or raw.get("owner") or "pantheon-bff",
        "updated_at": raw.get("updated_at") or raw.get("created_at") or utc_now(),
        "state": state,
        "owner_lifecycle_state": _persona_owner_lifecycle_state(raw),
        "provisioning_lifecycle_state": _persona_provisioning_lifecycle_state(raw),
        "risk": _normalize_risk_level(metadata.get("risk_level") or raw.get("risk")),
        "archetype": archetype,
        "routed_strategy_count": int(routed or 0),
        "success_rate": _project_recorded_success_rate(
            metadata.get("success_rate"),
            metadata.get("successRate"),
            raw.get("success_rate"),
            raw.get("successRate"),
        ),
        "mandate": raw.get("mandate") or "",
        "strategy_family": raw.get("strategy_family") or "",
        "capability_summary": capabilities,
        "binding_summary": bindings,
        "session_summary": sessions,
        "evaluation_summary": evaluations,
        "memory_summary": memory,
        "links": {
            "detail": f"/bff/personas/{persona_id}",
            "route_policy": f"/bff/personas/{persona_id}/route-policy",
            "capabilities": f"/bff/personas/{persona_id}/capabilities",
            "evaluations": f"/bff/personas/{persona_id}/evaluations",
            "memory": f"/bff/personas/{persona_id}/memory",
            "activity": f"/bff/personas/{persona_id}/activity",
        },
    }
    if include_route_policy and route_policy is not None:
        row["route_policy_summary"] = route_policy
    if include_health and health is not None:
        row["health_summary"] = health
    if include_allowed_actions and allowed_actions is not None:
        row["allowed_action_summary"] = {
            "count": len(allowed_actions),
            "enabled_count": len(enabled_actions),
            "enabled_actions": enabled_actions,
        }
    return row


# --- _pm12_filter_persona_items ---
def _pm12_filter_persona_items(
    items: List[Dict[str, Any]],
    *,
    state: Optional[str] = None,
    archetype: Optional[str] = None,
    q: str = "",
) -> List[Dict[str, Any]]:
    filtered = items
    if state:
        normalized_state = _normalize_lifecycle_state(state)
        filtered = [item for item in filtered if item.get("state") == normalized_state]
    if archetype:
        filtered = [
            item
            for item in filtered
            if str(item.get("archetype") or "") == archetype
        ]
    needle = q.strip().lower()
    if needle:
        filtered = [
            item for item in filtered
            if needle in str(item.get("id") or "").lower()
            or needle in str(item.get("name") or "").lower()
            or needle in str(item.get("owner") or "").lower()
            or needle in str(item.get("archetype") or "").lower()
        ]
    return list(filtered)


# --- _pm12_persona_league_rows ---
@request_read_scope()
def _pm12_persona_league_rows_impl(
    *,
    state: Optional[str] = None,
    archetype: Optional[str] = None,
    q: str = "",
    tenant_id: Optional[str] = None,
    include_route_policy: bool = True,
    include_health: bool = True,
    include_allowed_actions: bool = True,
    routed_strategy_counts: Optional[Mapping[str, int]] = None,
    include_advisory: bool = False,
    reuse_request_read: bool = False,
    on_records_read: Optional[Callable[[], None]] = None,
    trading_scope_only: bool = False,
    canonical_directory_only: bool = False,
) -> List[Dict[str, Any]]:
    if canonical_directory_only:
        raw_records = [dict(r) for r in _fleet_persona_directory() if isinstance(r, dict)
                       and (not tenant_id or _persona_record_tenant_id(r) == tenant_id)]
    else:
        raw_records = _list_persona_records(tenant_id, reuse_request_read=reuse_request_read)
    if not include_advisory:
        # Classify from canonical raw metadata before projection drops it, so
        # every league consumer shares one trading-only cohort.
        raw_records = [r for r in raw_records if not _fleet_cls.is_non_trading_persona(r)]
    norm_state = _normalize_lifecycle_state(state) if state else None
    needle = q.strip().lower()
    if norm_state or archetype or needle:
        filtered_raw: List[Dict[str, Any]] = []
        for raw in raw_records:
            r_id = str(raw.get("persona_id") or raw.get("id") or "")
            r_meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
            r_state = _persona_record_projected_state(raw)
            r_arch = str(r_meta.get("archetype") or raw.get("strategy_family") or raw.get("mandate") or "generalist")
            r_name, r_owner = str(raw.get("name") or r_id), str(r_meta.get("owner") or raw.get("owner") or "pantheon-bff")
            if (not norm_state or r_state == norm_state) and (not archetype or r_arch == archetype) and (not needle or any(needle in s.lower() for s in (r_id, r_name, r_owner, r_arch))):
                filtered_raw.append(raw)
        raw_records = filtered_raw
    raw_records = sorted(raw_records, key=lambda raw: str(raw.get("name") or raw.get("persona_id") or raw.get("id") or ""))
    has_active = any(_persona_record_projected_state(r) != "retired" for r in raw_records)
    active_store = _get_active_read_store()
    all_bindings: List[Dict[str, Any]] = []
    all_runtimes: List[Dict[str, Any]] = []
    all_league_entries: List[Dict[str, Any]] = []
    if has_active:
        try:
            all_bindings = [
                record
                for record in (
                    _fleet_capital_bindings(active_store)
                    if reuse_request_read
                    else (active_store.list_bindings() or [])
                )
                if isinstance(record, dict)
            ]
        except Exception:
            all_bindings = []
        try:
            all_runtimes = [
                record
                for record in (
                    _fleet_runtime_bindings(active_store)
                    if reuse_request_read
                    else (active_store.list_runtime_bindings() or [])
                )
                if isinstance(record, dict)
            ]
        except Exception:
            all_runtimes = []
        try:
            all_league_entries = [record for record in (active_store.list_persona_league() or []) if isinstance(record, dict)]
        except Exception:
            all_league_entries = []
    # Fire only after the rank-snapshot league read so post-rank reads (which
    # include a league read) can never race ahead of it.
    if on_records_read is not None:
        on_records_read()

    sessions_by_persona: Optional[Dict[str, List[Dict[str, Any]]]] = None
    clean_tenant = str(tenant_id or "").strip()
    if clean_tenant and has_active and "get_sessions_for_persona" not in getattr(active_store, "__dict__", {}):
        try:
            fn = getattr(active_store, "list_sessions_for_persona", None) or getattr(active_store, "get_sessions_for_persona", None)
            bulk_sessions = fn(None) if callable(fn) else None
            if bulk_sessions is not None:
                sessions_by_persona = {}
                for s in bulk_sessions:
                    if not isinstance(s, dict):
                        continue
                    s_tenant = str(s.get("tenant_id") or s.get("metadata", {}).get("tenant_id") or "").strip()
                    if s_tenant and s_tenant != clean_tenant:
                        continue
                    p_id = str(s.get("persona_id") or "").strip()
                    for alt_pid in ([p_id] if p_id else []) + [str(a or "").strip() for a in (s.get("personas") or []) if str(a or "").strip() and str(a or "").strip() != p_id]:
                        sessions_by_persona.setdefault(alt_pid, []).append(s)
        except Exception:
            sessions_by_persona = None

    bindings_by_persona: Dict[str, List[Dict[str, Any]]] = {}
    for binding in all_bindings:
        binding_persona_id = str(binding.get("persona_id") or "").strip()
        if binding_persona_id:
            bindings_by_persona.setdefault(binding_persona_id, []).append(binding)
    league_by_persona = {
        str(record.get("persona_id") or record.get("id") or "").strip(): record
        for record in all_league_entries
        if str(record.get("persona_id") or record.get("id") or "").strip()
    }
    runtimes_by_persona: Dict[str, List[Dict[str, Any]]] = {}
    runtimes_by_binding: Dict[str, List[Dict[str, Any]]] = {}
    runtimes_by_identity: Dict[str, List[Dict[str, Any]]] = {}
    for runtime in all_runtimes:
        runtime_persona_id = str(runtime.get("persona_id") or "").strip()
        if runtime_persona_id:
            runtimes_by_persona.setdefault(runtime_persona_id, []).append(runtime)
        runtime_binding_id = str(
            _persona_fleet_record_value(
                runtime,
                "persona_capital_binding_id",
                "binding_id",
            )
            or ""
        ).strip()
        if runtime_binding_id:
            runtimes_by_binding.setdefault(runtime_binding_id, []).append(runtime)
        for value in (
            runtime.get("runtime_id"),
            runtime.get("runtime_binding_id"),
            runtime.get("id"),
        ):
            runtime_identity = str(value or "").strip()
            if runtime_identity:
                runtimes_by_identity.setdefault(runtime_identity, []).append(runtime)

    if routed_strategy_counts is None:
        routed_strategy_counts = _routed_strategy_counts_by_persona() if has_active else {}

    any_binding_has_tenant = any(
        isinstance(r, dict)
        and (
            r.get("tenant_id") not in (None, "")
            or (isinstance(r.get("metadata"), dict) and r["metadata"].get("tenant_id") not in (None, ""))
        )
        for r in all_runtimes
    )
    any_persona_matches_tenant = bool(clean_tenant) and any(
        isinstance(p, dict) and str(p.get("tenant_id") or "").strip() == clean_tenant
        for p in raw_records
    )
    effective_scope_tenant = clean_tenant if (clean_tenant and (any_persona_matches_tenant or any_binding_has_tenant)) else None
    scoped_runtimes_for_admission = all_runtimes
    if not any_binding_has_tenant and all_bindings:
        # Legacy fixture packs link runtime bindings to personas via capital binding id or deployment plan.
        cb_persona_by_id = {
            str(b.get(k) or "").strip(): str(b.get("persona_id") or "").strip()
            for b in all_bindings
            for k in ("id", "binding_id", "persona_capital_binding_id")
            if str(b.get(k) or "").strip() and str(b.get("persona_id") or "").strip()
        }
        plan_persona_by_id: Dict[str, str] = {}
        if any(
            isinstance(r, dict)
            and not r.get("persona_id")
            and not r.get("persona_capital_binding_id")
            and not r.get("binding_id")
            and r.get("plan_id")
            for r in all_runtimes
        ):
            try:
                plans = _get_active_read_store().list_deployment_plans()
                for plan in plans if isinstance(plans, list) else []:
                    if not isinstance(plan, dict):
                        continue
                    pid_from_plan = ""
                    for bid in plan.get("binding_ids") or []:
                        pid_from_plan = cb_persona_by_id.get(str(bid or "").strip(), "")
                        if pid_from_plan:
                            break
                    if pid_from_plan:
                        for pk in (plan.get("plan_id"), plan.get("id")):
                            if str(pk or "").strip():
                                plan_persona_by_id[str(pk).strip()] = pid_from_plan
            except Exception:
                plan_persona_by_id = {}
        resolved_runtimes: List[Dict[str, Any]] = []
        for r in all_runtimes:
            if not isinstance(r, dict) or r.get("persona_id"):
                resolved_runtimes.append(r)
                continue
            linked_pid = (
                cb_persona_by_id.get(str(r.get("persona_capital_binding_id") or r.get("binding_id") or "").strip())
                or plan_persona_by_id.get(str(r.get("plan_id") or "").strip())
            )
            resolved_runtimes.append({**r, "persona_id": linked_pid} if linked_pid else r)
        scoped_runtimes_for_admission = resolved_runtimes
    trading_scope = _admit_trading_scope(
        raw_records,
        scoped_runtimes_for_admission,
        tenant_id=effective_scope_tenant,
        require_binding_tenant=bool(effective_scope_tenant and any_binding_has_tenant),
    )
    admitted_trading_ids = trading_scope["admitted_persona_ids"]
    admitted_binding_by_persona: Dict[str, Dict[str, Any]] = {}
    for admitted_binding in trading_scope["admitted_bindings"]:
        admitted_pid = str(admitted_binding.get("persona_id") or "").strip()
        if admitted_pid:
            admitted_binding_by_persona[admitted_pid] = admitted_binding

    enriched_rows: List[Dict[str, Any]] = []
    for raw in raw_records:
        persona_id = str(raw.get("persona_id") or raw.get("id") or "").strip()
        if trading_scope_only and persona_id not in admitted_trading_ids:
            if _persona_record_projected_state(raw) == "retired" or admitted_trading_ids:
                continue
        persona_bindings = bindings_by_persona.get(persona_id, [])
        persona_sessions = sessions_by_persona.get(persona_id, []) if sessions_by_persona is not None else None
        projected = _project_persona_league_row(
            raw,
            runtime_bindings=all_runtimes,
            persona_bindings=persona_bindings,
            persona_sessions=persona_sessions,
            include_route_policy=include_route_policy,
            include_health=include_health,
            include_allowed_actions=include_allowed_actions,
            routed_strategies=int(routed_strategy_counts.get(persona_id, 0)),
        )
        if projected.get("state") == "retired":
            if trading_scope_only:
                continue
            retired_row = _enrich_persona_item_with_bindings(projected, bindings=[], runtimes=[], persona=raw, league_entry={}, authoritative_sessions=[], persona_sessions=[])
            retired_row["trading_scope_admitted"] = False
            enriched_rows.append(retired_row)
            continue
        persona_id = str(projected.get("persona_id") or projected.get("id") or "").strip()
        runtime_candidates: Dict[str, Dict[str, Any]] = {}

        def include_runtime(runtime: Dict[str, Any]) -> None:
            identity = str(
                runtime.get("runtime_id")
                or runtime.get("runtime_binding_id")
                or runtime.get("id")
                or ""
            ).strip()
            if identity:
                runtime_candidates[identity] = runtime

        for runtime in runtimes_by_persona.get(persona_id, []):
            include_runtime(runtime)
        for runtime_id in _pm12_persona_runtime_ids(projected):
            for runtime in runtimes_by_identity.get(runtime_id, []):
                include_runtime(runtime)
        for binding in persona_bindings:
            for value in (
                binding.get("id"),
                binding.get("binding_id"),
                binding.get("persona_capital_binding_id"),
            ):
                binding_id = str(value or "").strip()
                if not binding_id:
                    continue
                for runtime in runtimes_by_binding.get(binding_id, []):
                    include_runtime(runtime)

        enriched_row = _enrich_persona_item_with_bindings(
            projected,
            bindings=persona_bindings,
            runtimes=list(runtime_candidates.values()),
            persona=raw,
            league_entry=league_by_persona.get(persona_id, {}),
            persona_sessions=persona_sessions,
        )
        enriched_row["trading_scope_admitted"] = persona_id in admitted_trading_ids
        if persona_id in admitted_binding_by_persona and not enriched_row.get("runtime_binding_id"):
            admitted_rb_id = _trading_binding_id_of(admitted_binding_by_persona[persona_id])
            if admitted_rb_id:
                enriched_row["runtime_binding_id"] = admitted_rb_id
        enriched_rows.append(enriched_row)
    if trading_scope_only:
        enriched_rows = [row for row in enriched_rows if row.get("trading_scope_admitted", True)]
    rows = sorted(
        enriched_rows,
        key=lambda row: str(row.get("name") or row.get("id") or ""),
    )
    return _pm12_filter_persona_items(
        rows,
        state=state,
        archetype=archetype,
        q=q,
    )


def _pm12_persona_league_rows(
    *,
    state: Optional[str] = None,
    archetype: Optional[str] = None,
    q: str = "",
    tenant_id: Optional[str] = None,
    include_route_policy: bool = True,
    include_health: bool = True,
    include_allowed_actions: bool = True,
    routed_strategy_counts: Optional[Mapping[str, int]] = None,
    include_advisory: bool = False,
    reuse_request_read: bool = False,
    on_records_read: Optional[Callable[[], None]] = None,
    trading_scope_only: bool = False,
) -> List[Dict[str, Any]]:
    return _pm12_persona_league_rows_impl(
        state=state,
        archetype=archetype,
        q=q,
        tenant_id=tenant_id,
        include_route_policy=include_route_policy,
        include_health=include_health,
        include_allowed_actions=include_allowed_actions,
        routed_strategy_counts=routed_strategy_counts,
        include_advisory=include_advisory,
        reuse_request_read=reuse_request_read,
        on_records_read=on_records_read,
        trading_scope_only=trading_scope_only,
    )


_DEFAULT_PM12_PERSONA_LEAGUE_ROWS = _pm12_persona_league_rows


# --- _pm12_persona_league_rows_shared ---
# Single-flight + short tenant-scoped memo for the unfiltered league rows that
# persona-league, persona-league/rankings and quarterly-ranking all recompute.
# Concurrent identical reads share one computation (single-flight); a finished
# result is reused for at most _PM12_LEAGUE_ROWS_REUSE_SECONDS, measured from the
# moment the computation STARTED. Internal composers borrow read-only rows;
# compatibility callers retain independent deep copies. Retention is bounded
# to 16 entries / 16 MiB, including expired scopes removed on the next access.
_PM12_LEAGUE_ROWS_REUSE_SECONDS = 10.0  # hard ceiling: 30s
_PM12_LEAGUE_ROWS_WAIT_SECONDS = 30.0
_pm12_league_snapshots = ReadSnapshots(entries=16, bytes_limit=16 * 1024 * 1024)
_pm12_league_rows_inflight = _pm12_league_snapshots.inflight
_pm12_borrow_rows = ContextVar("pm12_borrow_rows", default=False)


def _pm12_league_rows_cache_clear() -> None:
    _pm12_league_snapshots.clear()


def _pm12_persona_league_rows_shared(
    *,
    tenant_id: Optional[str],
    trading_scope_only: bool = False,
) -> List[Dict[str, Any]]:
    """Borrow only in internal read composers; public callers get isolated copies."""
    import weakref

    def compute_full() -> List[Dict[str, Any]]:
        return _pm12_persona_league_rows(
            tenant_id=tenant_id,
            include_route_policy=False,
            include_health=False,
            include_allowed_actions=False,
            reuse_request_read=cockpit_read_reuse.get(),
        )

    def compute_trading_scope() -> List[Dict[str, Any]]:
        return _pm12_persona_league_rows_impl(
            tenant_id=tenant_id,
            include_route_policy=False,
            include_health=False,
            include_allowed_actions=False,
            reuse_request_read=cockpit_read_reuse.get(),
            trading_scope_only=True,
        )

    store = _get_active_read_store()
    try:
        full_key = (weakref.ref(store), id(_persona_provisioning_store()),
                    str(tenant_id or "").strip(), selected_tenant.get(),
                    hashlib.sha256((owner_authorization.get() or "").encode()).digest())
        hash(full_key)
    except TypeError:
        if trading_scope_only and _pm12_persona_league_rows is _DEFAULT_PM12_PERSONA_LEAGUE_ROWS:
            return compute_trading_scope()
        rows = compute_full()
        return _pm12_trading_scope_rows(rows) if trading_scope_only else rows
    _pm12_league_snapshots.ttl = min(_PM12_LEAGUE_ROWS_REUSE_SECONDS, 30.0)
    if trading_scope_only and _pm12_persona_league_rows is _DEFAULT_PM12_PERSONA_LEAGUE_ROWS:
        # Join a live or in-flight full-population snapshot when one is already
        # active (e.g. concurrent persona-league + quarterly-ranking); otherwise
        # project only trading-scope admitted personas into a compact snapshot.
        now = _pm12_league_snapshots.clock()
        with _pm12_league_snapshots.lock:
            hit = _pm12_league_snapshots.entries.get(full_key)
            full_active = (hit is not None and hit[0] > now) or (full_key in _pm12_league_snapshots.inflight)
        if full_active:
            full_rows = _pm12_league_snapshots.read(full_key, compute_full)
            rows = _pm12_trading_scope_rows(full_rows)
            return rows if _pm12_borrow_rows.get() else copy.deepcopy(rows)
        key: Any = ("trading_scope",) + full_key
        rows = _pm12_league_snapshots.read(key, compute_trading_scope)
        return rows if _pm12_borrow_rows.get() else copy.deepcopy(rows)
    rows = _pm12_league_snapshots.read(full_key, compute_full)
    if trading_scope_only:
        rows = _pm12_trading_scope_rows(rows)
    return rows if _pm12_borrow_rows.get() else copy.deepcopy(rows)


def _pm12_borrowed_league_rows(
    *,
    tenant_id: Optional[str],
    trading_scope_only: bool = False,
) -> List[Dict[str, Any]]:
    token = _pm12_borrow_rows.set(cockpit_read_reuse.get())
    try:
        if trading_scope_only and _pm12_persona_league_rows_shared is _DEFAULT_PM12_PERSONA_LEAGUE_ROWS_SHARED:
            return _pm12_persona_league_rows_shared(tenant_id=tenant_id, trading_scope_only=True)
        return _pm12_persona_league_rows_shared(tenant_id=tenant_id)
    finally:
        _pm12_borrow_rows.reset(token)


_DEFAULT_PM12_PERSONA_LEAGUE_ROWS_SHARED = _pm12_persona_league_rows_shared
_DEFAULT_PM12_BORROWED_LEAGUE_ROWS = _pm12_borrowed_league_rows


def _pm12_trading_scope_rows(all_rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    def compute():
        return all_rows, [row for row in all_rows if row.get("trading_scope_admitted", True)]
    return reusable_read_snapshot(("pm12_trading_scope_rows", id(all_rows)), compute)[1]


def _pm12_rolling_projection(rows: List[Dict[str, Any]]) -> Any:
    def compute():
        items, snapshot_id = _pm12_attach_ranking_snapshot(
            [_pm12_persona_league_ranking_item(row) for row in rows],
            surface="rolling", period="short_cycle",
        )
        return (rows, items, snapshot_id, {str(item.get("persona_id") or ""): item for item in items})
    # Retain rows with the basis: their id cannot be recycled while cached.
    return reusable_read_snapshot(("pm12_rolling_basis", id(rows)), compute)


def _pm12_rolling_basis(rows: List[Dict[str, Any]]) -> Any:
    projection = _pm12_rolling_projection(rows)
    return projection[1], projection[2]


def _pm12_quarterly_items_shared(rows, *, quarter_window, telemetry_cache=None):
    def compute():
        return rows, _pm12_quarterly_ranking_items(
            rows, quarter_window=quarter_window, telemetry_cache=telemetry_cache,
        )
    key = ("pm12_quarterly_items", id(rows), tuple(sorted(quarter_window.items())))
    return reusable_read_snapshot(key, compute)[1]


# --- _pm12_persona_league_source_surfaces ---
def _pm12_persona_league_source_surfaces(snapshot_at: str, read_store: Optional[Any] = None) -> Dict[str, Dict[str, Any]]:
    return {
        "personas": _dataset_surface_status("personas", snapshot_at=snapshot_at, read_store=read_store, service_surface_rules=True),
        "route_policies": _composed_surface_status(snapshot_at=snapshot_at),
        "capability_snapshots": _dataset_surface_status("capability_snapshots", snapshot_at=snapshot_at, read_store=read_store, service_surface_rules=True),
        "persona_bindings": _dataset_surface_status("persona_bindings", snapshot_at=snapshot_at, read_store=read_store, service_surface_rules=True),
        "runtime_bindings": _dataset_surface_status("runtime_bindings", snapshot_at=snapshot_at, read_store=read_store, service_surface_rules=True),
        "telemetry_summaries": _dataset_surface_status("telemetry_summaries", snapshot_at=snapshot_at, read_store=read_store, service_surface_rules=True),
        "persona_sessions": _dataset_surface_status("persona_sessions", snapshot_at=snapshot_at, read_store=read_store, service_surface_rules=True),
        "teaching_sessions": _dataset_surface_status("teaching_sessions", snapshot_at=snapshot_at, read_store=read_store, service_surface_rules=True),
        "persona_memory": _composed_surface_status(snapshot_at=snapshot_at),
    }


# --- _pm12_aggregate_runtime_ledger_perf ---
def _pm12_aggregate_runtime_ledger_perf(
    ledger_binding: Dict[str, Any],
    primary_perf: Dict[str, Any],
    runtime_ids: List[str],
    telemetry_cache: Dict[str, Optional[Dict[str, Any]]],
    snapshot_at: str,
    row: Dict[str, Any],
) -> Dict[str, Any]:
    """Sum every authoritative runtime ledger like the league; fail closed otherwise.

    All runtimes need a valued sample sharing as_of, period start and a single
    known currency with positive capital; anything else is not a valued sample.
    """
    perfs: List[Dict[str, Any]] = []
    for runtime_id in runtime_ids:
        raw = telemetry_cache.get(runtime_id)
        if runtime_id == ledger_binding.get("runtime_id"):
            perfs.append(primary_perf)
            continue
        binding = dict(ledger_binding)
        binding["runtime_id"] = runtime_id
        binding["runtime_binding_id"] = (raw or {}).get("binding_id") if isinstance(raw, dict) else None
        perfs.append(_extract_binding_ledger_performance(
            binding, raw if isinstance(raw, dict) else None, snapshot_at=snapshot_at, persona=row,
        ))
    out = dict(primary_perf)
    compatible = (
        all(p["has_valued_sample"] and p["pnl"] is not None and (p["initial_cash"] or 0) > 0 for p in perfs)
        and len({
            (_audit_datetime(p["as_of"]), _audit_datetime(p["period_start_at"]), p["currency"])
            for p in perfs
        }) == 1
        and bool(
            perfs[0]["currency"]
            and _audit_datetime(perfs[0]["as_of"])
            and _audit_datetime(perfs[0]["period_start_at"])
        )
    )
    if not compatible:
        out.update(
            has_valued_sample=False, pnl=None, initial_cash=None, return_on_capital=None,
            portfolio_value=None, cash=None, fill_count=None,
        )
        return out
    pnl = sum(p["pnl"] for p in perfs)
    capital = sum(p["initial_cash"] for p in perfs)
    out.update(
        pnl=round(pnl, 6), initial_cash=capital, return_on_capital=pnl / capital,
        portfolio_value=(
            round(sum(p["portfolio_value"] for p in perfs), 6)
            if all(p["portfolio_value"] is not None for p in perfs) else None
        ),
        cash=(
            round(sum(p["cash"] for p in perfs), 6)
            if all(p["cash"] is not None for p in perfs) else None
        ),
        fill_count=(
            sum(p["fill_count"] for p in perfs)
            if all(p["fill_count"] is not None for p in perfs) else None
        ),
        valuation_status=(
            "stale" if any(p["valuation_status"] == "stale" for p in perfs) else out["valuation_status"]
        ),
    )
    return out


# --- _pm12_persona_league_ranking_item ---
def _pm12_persona_league_ranking_item(
    row: Dict[str, Any],
    *,
    metrics: Optional[Dict[str, Any]] = None,
    telemetry_cache: Optional[Dict[str, Optional[Dict[str, Any]]]] = None,
    quarter_window: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    local_cache = telemetry_cache if telemetry_cache is not None else {}
    metrics = (
        dict(metrics)
        if isinstance(metrics, dict)
        else _pm12_persona_telemetry_metrics(row, telemetry_cache=local_cache, quarter_window=quarter_window)
    )
    runtime_ids = list(row.get("runtime_ids") or metrics.get("runtime_ids") or [])
    primary_runtime_id = runtime_ids[0] if runtime_ids else str(row.get("runtime_id") or "")
    primary_raw_telemetry = local_cache.get(primary_runtime_id) if primary_runtime_id else None
    ledger_binding = {
        "runtime_id": primary_runtime_id,
        "runtime_binding_id": row.get("runtime_binding_id") or (primary_raw_telemetry or {}).get("binding_id"),
        "persona_id": row.get("persona_id") or row.get("id"),
        "deployment_stage": row.get("deployment_stage") or row.get("capital_mode"),
        "status": row.get("state"),
        "capital_pool_id": row.get("capital_pool_id"),
    }
    snap_ref = (
        str(quarter_window.get("end_exclusive_at") or "")
        if isinstance(quarter_window, dict) and quarter_window.get("end_exclusive_at")
        else _pm12_iso_z(datetime.now(timezone.utc))
    )
    ledger_perf = _extract_binding_ledger_performance(
        ledger_binding,
        primary_raw_telemetry if isinstance(primary_raw_telemetry, dict) else None,
        snapshot_at=snap_ref,
        persona=row,
    )
    if quarter_window is not None and len(runtime_ids) > 1:
        ledger_perf = _pm12_aggregate_runtime_ledger_perf(
            ledger_binding, ledger_perf, runtime_ids, local_cache, snap_ref, row,
        )
    quarter_series_fallback = False
    if (
        ledger_perf["has_valued_sample"] and metrics.get("pnl_return") is None
        and (quarter_window is None or _pm12_quarter_ledger_fallback_allowed(metrics, ledger_perf, quarter_window))
    ):
        quarter_series_fallback = quarter_window is not None
        if quarter_series_fallback:
            metrics["quarter_series_reason"] = metrics.get("pnl_return_reason")
            metrics["pnl_return_basis"] = "latest_ledger_valuation"
        metrics["pnl"] = ledger_perf["pnl"]
        metrics["pnl_capital"] = ledger_perf["initial_cash"]
        metrics["pnl_return"] = ledger_perf["return_on_capital"]
        metrics["pnl_return_status"] = "known"
        metrics["pnl_return_reason"] = None
        if ledger_perf["fill_count"] is not None:
            metrics["total_trades"] = ledger_perf["fill_count"]
        if ledger_perf["as_of"]:
            metrics["latest_telemetry_at"] = ledger_perf["as_of"]
        if ledger_perf["valuation_status"] != "stale":
            metrics["telemetry_resolution"] = "fresh"
            if not metrics.get("telemetry_coverage_count"):
                metrics["telemetry_coverage_count"] = 1
            if not metrics.get("telemetry_evidence_refs") and primary_runtime_id:
                metrics["telemetry_evidence_refs"] = [
                    {
                        "ref_id": f"telemetry-summary:{primary_runtime_id}",
                        "source_type": "telemetry_summary",
                        "runtime_id": primary_runtime_id,
                        "observed_at": ledger_perf["as_of"],
                    }
                ]

    scores = _pm12_persona_league_scores(row, metrics)
    # Admission of missing source data is separate from the score formula.
    # The formula's historical neutral default must not invent fill evidence.
    if metrics.get("fill_rate") is None:
        scores.update(execution_score=None, overall_score=None)
    tier = _pm12_tier_for_score(scores["overall_score"])
    components = dict(scores)

    state = row.get("state")
    stage = str(row.get("stage") or state or "unknown").strip().lower() or "unknown"
    telemetry_count = metrics.get("telemetry_coverage_count", 0)
    active_stages = {"paper_running", "canary_running", "live_running"}
    lifecycle_operational = _is_persona_lifecycle_operational(state)
    runtime_resolution = str(row.get("runtime_resolution") or "missing")
    session_resolution = str(row.get("session_resolution") or "missing")
    telemetry_resolution = str(
        metrics.get("telemetry_resolution") or (
            "fresh" if telemetry_count else "missing"
        )
    )
    has_valued_ledger_sample = bool(
        ledger_perf["has_valued_sample"] or metrics.get("pnl_return_status") == "known"
    )
    has_valued_paper_ledger = stage == "paper_running" and has_valued_ledger_sample

    exclusion_codes: List[str] = []
    exclusion_reasons: List[str] = []
    exclusion_details: List[Dict[str, Any]] = []

    def _add_exclusion(code: str, reason: str, numbers: Optional[Dict[str, Any]] = None) -> None:
        if code not in exclusion_codes:
            exclusion_codes.append(code)
            exclusion_reasons.append(reason)
            exclusion_details.append({"code": code, "reason": reason, "numbers": dict(numbers or {})})

    row_reason_codes: List[Dict[str, Any]] = []
    if metrics.get("fill_rate") is None:
        fill_details = metrics.get("fill_rate_details") if isinstance(metrics.get("fill_rate_details"), dict) else {}
        fill_numbers = {
            "numerator": fill_details.get("numerator"),
            "denominator": fill_details.get("denominator"),
            "fill_count": ledger_perf["fill_count"] if ledger_perf["fill_count"] is not None else metrics.get("total_trades"),
            "reason": fill_details.get("reason") or "no_submitted_orders",
        }
        if has_valued_paper_ledger:
            # Visible, but a valued paper ledger is not withheld for it.
            row_reason_codes.append({"code": "unknown_fill_rate", "numbers": fill_numbers,
                                     "reason": "Submitted order quantity or matching fill period is unknown"})
        else:
            _add_exclusion(
                "unknown_fill_rate",
                "Submitted order quantity or matching fill period is unknown",
                fill_numbers,
            )
    if scores["pnl_score"] is None:
        _add_exclusion(
            "unknown_pnl_return",
            "PnL, capital or matching performance period is unknown",
            {
                "pnl": metrics.get("pnl"),
                "initial_cash": metrics.get("pnl_capital"),
                "return_reason": metrics.get("pnl_return_reason"),
            },
        )
    if quarter_window is not None and metrics.get("drawdown") is None:
        drawdown_numbers = {
            "observed_samples": metrics.get("telemetry_coverage_count"),
            "drawdown_reason": metrics.get("drawdown_reason"),
            "quarter": quarter_window.get("quarter"),
        }
        if quarter_series_fallback and has_valued_paper_ledger:
            # Ranked from the latest valued ledger sample; drawdown stays unknown.
            row_reason_codes.append({
                "code": "missing_quarter_series",
                "reason": "Quarter equity series could not be built; ranked from the latest valued ledger sample",
                "numbers": {**drawdown_numbers, "return_basis": "latest_ledger_valuation",
                            "quarter_series_reason": metrics.get("quarter_series_reason")},
            })
        else:
            _add_exclusion(
                "unknown_quarter_drawdown",
                "Owner-backed quarter equity series is unknown",
                drawdown_numbers,
            )
    if not lifecycle_operational:
        _add_exclusion("inactive_lifecycle", f"Inactive lifecycle state: {state}", {"state": state})
    if stage not in active_stages:
        _add_exclusion("stage_not_running", f"Inactive governed stage: {stage}", {"stage": stage})
    if runtime_resolution == "missing":
        _add_exclusion("missing_runtime", "No authoritative active RuntimeBinding", {"runtime_resolution": runtime_resolution})
    elif runtime_resolution in {"inactive", "retired"}:
        _add_exclusion("inactive_runtime", f"RuntimeBinding is {runtime_resolution}", {"runtime_resolution": runtime_resolution})
    elif runtime_resolution == "stale":
        _add_exclusion("stale_runtime", "RuntimeBinding freshness is stale or degraded", {"runtime_resolution": runtime_resolution})
    elif runtime_resolution == "invalid_deployment_mode":
        _add_exclusion("inactive_runtime", "RuntimeBinding has no authoritative deployment_mode", {"runtime_resolution": runtime_resolution})
    elif runtime_resolution in {"ambiguous", "identity_mismatch"}:
        _add_exclusion("runtime_identity_mismatch", "RuntimeBinding identity is not authoritative", {"runtime_resolution": runtime_resolution})
    # Missing paper runtime monitoring stays visible in row health / session_resolution
    # and no longer withholds rank for paper personas with a valued ledger sample.
    if session_resolution in {"missing", "missing_runtime", "inactive"}:
        if not (session_resolution == "missing" and has_valued_paper_ledger):
            _add_exclusion("missing_active_session", "No active session is joined to the RuntimeBinding", {"session_resolution": session_resolution})
    elif session_resolution == "ended":
        _add_exclusion("ended_session", "The RuntimeBinding session has ended", {"session_resolution": session_resolution})
    elif session_resolution == "stale":
        _add_exclusion("stale_session", "The RuntimeBinding session heartbeat is stale", {"session_resolution": session_resolution})
    elif session_resolution == "identity_mismatch":
        _add_exclusion("runtime_identity_mismatch", "Session identity does not join to the RuntimeBinding", {"session_resolution": session_resolution})
    if telemetry_resolution == "missing":
        _add_exclusion("missing_telemetry", "No telemetry coverage", {"telemetry_coverage_count": telemetry_count})
    elif telemetry_resolution == "stale":
        _add_exclusion("stale_telemetry", "Runtime telemetry is stale", {"telemetry_resolution": telemetry_resolution})
    elif telemetry_resolution == "degraded":
        _add_exclusion("degraded_telemetry", "Runtime telemetry is degraded", {"telemetry_resolution": telemetry_resolution})
    elif telemetry_resolution == "identity_mismatch":
        _add_exclusion("runtime_identity_mismatch", "Telemetry identity does not join to the RuntimeBinding", {"telemetry_resolution": telemetry_resolution})
    if stage in {"canary_running", "live_running"} and row.get("current_weight") is None:
        _add_exclusion("missing_current_weight", "Missing authoritative current weight", {"stage": stage})
    if stage in {"canary_running", "live_running"} and row.get("capital_scope") == "unbound":
        _add_exclusion("missing_capital_binding", "Missing authoritative real-capital binding", {"stage": stage})
    binding_resolution = str(row.get("binding_resolution") or "")
    if (
        any(token in binding_resolution for token in ("ambiguous", "mismatch"))
        or (
            stage in {"canary_running", "live_running"}
            and any(token in binding_resolution for token in ("missing", "inactive"))
        )
    ):
        _add_exclusion("binding_mismatch", "Binding/runtime identity prevents an authoritative allocation join", {"binding_resolution": binding_resolution})
    eligible = not exclusion_reasons
    exclusion_reason = "; ".join(exclusion_reasons) if exclusion_reasons else None

    row_health_degraded_checks: List[str] = []
    if stage == "paper_running" and session_resolution != "active":
        row_health_degraded_checks.append("paper_runtime_monitoring")
    if telemetry_resolution != "fresh":
        row_health_degraded_checks.append("telemetry_summary")
    row_health_status = "degraded" if row_health_degraded_checks else "ok"

    evidence_coverage = min(1.0, telemetry_count / 10.0) if telemetry_count > 0 else 0.0

    if telemetry_count == 0:
        source_confidence = "unavailable"
    elif scores["pnl_score"] is None or metrics.get("drawdown") is None or metrics.get("fill_rate") is None:
        source_confidence = "degraded"
    else:
        source_confidence = "formal"

    telemetry_evidence_refs = list(metrics.get("telemetry_evidence_refs") or [])
    resolved_pnl = metrics.get("pnl") if metrics.get("pnl") is not None else ledger_perf["pnl"]
    resolved_return = metrics.get("pnl_return") if metrics.get("pnl_return") is not None else ledger_perf["return_on_capital"]
    resolved_initial_cash = metrics.get("pnl_capital") if metrics.get("pnl_capital") is not None else ledger_perf["initial_cash"]
    resolved_portfolio_value = metrics.get("portfolio_value") if metrics.get("portfolio_value") is not None else ledger_perf["portfolio_value"]
    resolved_fill_count = (
        metrics.get("fill_count")
        if metrics.get("fill_count") is not None
        else (ledger_perf["fill_count"] if ledger_perf["fill_count"] is not None else metrics.get("total_trades"))
    )
    resolved_currency = metrics.get("currency") or ledger_perf["currency"]
    resolved_as_of = (
        (metrics.get("pnl_period") or {}).get("as_of")
        if isinstance(metrics.get("pnl_period"), dict)
        else None
    ) or ledger_perf["as_of"] or metrics.get("latest_telemetry_at")

    return {
        "id": row.get("id"),
        "persona_id": row.get("persona_id") or row.get("id"),
        "name": row.get("name"),
        "owner": row.get("owner"),
        "state": state,
        "owner_lifecycle_state": row.get("owner_lifecycle_state"),
        "stage": stage,
        "deployment_stage": row.get("deployment_stage"),
        "capital_mode": row.get("capital_mode"),
        "capital_scope": row.get("capital_scope"),
        "capital_scope_id": row.get("capital_scope_id"),
        "capital_pool_id": row.get("capital_pool_id"),
        "capital_sleeve_id": row.get("capital_sleeve_id"),
        "paper_ledger_id": row.get("paper_ledger_id"),
        "current_weight": row.get("current_weight"),
        "target_weight": row.get("target_weight"),
        "binding_state": row.get("binding_state"),
        "binding_resolution": row.get("binding_resolution"),
        "runtime_resolution": runtime_resolution,
        "session_resolution": session_resolution,
        "session_id": row.get("session_id"),
        "session_authority": row.get("session_authority"),
        "telemetry_resolution": telemetry_resolution,
        "current_weight_source": row.get("current_weight_source"),
        "binding_ids": list(row.get("binding_ids") or []),
        "strategy_ids": list(row.get("strategy_ids") or []),
        "runtime_ids": runtime_ids,
        "capital_pool_ids": list(row.get("capital_pool_ids") or []),
        "sleeve_ids": list(row.get("sleeve_ids") or []),
        "artifact_ids": list(row.get("artifact_ids") or []),
        "broker_ids": list(row.get("broker_ids") or []),
        "risk": row.get("risk"),
        "archetype": row.get("archetype"),
        "tier": tier["id"],
        "tier_id": tier["id"],
        "tier_label": tier["label"],
        "overall_score": scores["overall_score"],
        "formula_version": _PM12_LEAGUE_FORMULA_VERSION,
        "pnl": resolved_pnl,
        "return": resolved_return,
        "return_on_capital": resolved_return,
        "pnl_return": resolved_return,
        "initial_cash": resolved_initial_cash,
        "portfolio_value": resolved_portfolio_value,
        "cash": ledger_perf["cash"],
        "fill_count": resolved_fill_count,
        "currency": resolved_currency,
        "pnl_currency": resolved_currency,
        "as_of": resolved_as_of,
        "partial_period": bool(metrics.get("partial_period")),
        "partial_period_start_at": metrics.get("partial_period_start_at"),
        "partial_period_date": metrics.get("partial_period_date"),
        "row_health_status": row_health_status,
        "row_health_degraded_checks": row_health_degraded_checks,
        "metrics": metrics,
        "components": components,
        "links": row.get("links") or {},
        "eligible": eligible,
        "exclusion_reason": exclusion_reason,
        "exclusion_reasons": exclusion_reasons,
        "exclusion_codes": exclusion_codes,
        "exclusion_details": exclusion_details,
        "row_reason_codes": [entry["code"] for entry in row_reason_codes],
        "row_reason_details": row_reason_codes,
        "evidence_coverage": evidence_coverage,
        "evidence_refs": telemetry_evidence_refs,
        "evidence_ref_ids": sorted({
            _pm12_evidence_ref_key(ref)
            for ref in telemetry_evidence_refs
            if _pm12_evidence_ref_key(ref)
        }),
        "source_confidence": source_confidence,
    }


# --- _pm12_persona_league_rankings ---
def _pm12_persona_league_rankings(
    rows: List[Dict[str, Any]],
    *,
    criteria: Optional[str],
    limit: int,
    base_items: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    requested = [
        token.strip().lower()
        for token in str(criteria or "").split(",")
        if token.strip()
    ]
    criteria_keys = [
        key for key in (requested or list(_PM12_LEAGUE_RANKING_CRITERIA.keys()))
        if key in _PM12_LEAGUE_RANKING_CRITERIA
    ] or list(_PM12_LEAGUE_RANKING_CRITERIA.keys())
    if base_items is None:
        base_items = [_pm12_persona_league_ranking_item(row) for row in rows]
    blocks: List[Dict[str, Any]] = []
    for criterion in criteria_keys:
        score_key, label = _PM12_LEAGUE_RANKING_CRITERIA[criterion]

        def _criterion_sort_value(item: Dict[str, Any]) -> Tuple[bool, float, str]:
            score_val = _management_number((item.get("components") or {}).get(score_key))
            if criterion in {"overall", "pnl"}:
                roc = _management_number(item.get("return_on_capital"))
                if roc is not None and item.get("eligible") is True:
                    return (True, roc, str(item.get("persona_id") or ""))
            return (score_val is not None, score_val or 0.0, str(item.get("persona_id") or ""))

        ranked = sorted(
            base_items,
            key=_criterion_sort_value,
            reverse=True,
        )[:limit]
        block_items: List[Dict[str, Any]] = []
        rank_counter = 0
        for item in ranked:
            score = _management_number((item.get("components") or {}).get(score_key))
            roc = _management_number(item.get("return_on_capital"))
            rankable = (
                (criterion in {"overall", "pnl"} and roc is not None and item.get("eligible") is True)
                or (score is not None)
            )
            if rankable:
                rank_counter += 1
                assigned_rank: Optional[int] = rank_counter
            else:
                assigned_rank = None
            block_items.append({
                **item,
                "rank": assigned_rank,
                "score": score,
                "score_field": score_key,
                "period": "short_cycle",
                "criteria": criterion,
            })
        blocks.append({
            "id": f"persona-league-{criterion}",
            "ranking_id": f"persona-league-{criterion}",
            "criteria": criterion,
            "label": label,
            "formula_version": _PM12_LEAGUE_FORMULA_VERSION,
            "weights": dict(_PM12_LEAGUE_SCORE_WEIGHTS),
            "items": block_items,
            "ranked_count": len(block_items),
        })
    return blocks


# --- _pm12_persona_league_tier_payload ---
def _pm12_persona_league_tier_payload(
    rows: List[Dict[str, Any]],
    ranking_items: Optional[List[Dict[str, Any]]] = None,
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    if ranking_items is None:
        ranking_items = [_pm12_persona_league_ranking_item(row) for row in rows]
    ranking_items = sorted(
        ranking_items,
        key=lambda item: (
            item.get("overall_score") is not None,
            _management_number(item.get("overall_score")) or 0.0,
            str(item.get("persona_id") or ""),
        ),
        reverse=True,
    )
    assignments = [
        {
            "persona_id": item.get("persona_id"),
            "name": item.get("name"),
            "tier": item.get("tier"),
            "tier_id": item.get("tier_id"),
            "tier_label": item.get("tier_label"),
            "overall_score": item.get("overall_score"),
            "metrics": item.get("metrics") or {},
        }
        for item in ranking_items
    ]
    by_tier: Dict[str, int] = {}
    for assignment in assignments:
        tier_id = str(assignment.get("tier_id") or "unknown")
        by_tier[tier_id] = by_tier.get(tier_id, 0) + 1
    tiers: List[Dict[str, Any]] = []
    for definition in _PM12_LEAGUE_TIER_DEFINITIONS:
        tier_id = str(definition["id"])
        tier_assignments = [item for item in assignments if item.get("tier_id") == tier_id]
        tiers.append({
            **definition,
            "persona_count": len(tier_assignments),
            "persona_ids": [item["persona_id"] for item in tier_assignments],
            "assignments": tier_assignments,
        })
    summary = {
        "season_id": "current",
        "formula_version": _PM12_LEAGUE_FORMULA_VERSION,
        "persona_count": len(assignments),
        "tier_count": len(tiers),
        "by_tier": by_tier,
    }
    return tiers, assignments, summary


# --- _pm12_persona_league_mover_items ---
def _pm12_persona_league_mover_items(
    rows: List[Dict[str, Any]],
    *,
    direction: str,
    limit: int,
) -> tuple[List[Dict[str, Any]], Dict[str, Any]]:
    ranked_items = sorted(
        (_pm12_persona_league_ranking_item(row) for row in rows),
        key=lambda item: (
            item.get("overall_score") is not None,
            _management_number(item.get("overall_score")) or 0.0,
            str(item.get("persona_id") or ""),
        ),
        reverse=True,
    )
    movers: List[Dict[str, Any]] = []
    direction_counts = {"up": 0, "down": 0, "flat": 0, "new": 0}
    for current_rank, item in enumerate(ranked_items, start=1):
        persona_id = str(item.get("persona_id") or item.get("id") or "")
        current_score = _management_number(item.get("overall_score"))
        movement_direction = "new"
        direction_counts[movement_direction] += 1
        mover = {
            **item,
            "id": f"persona-league-mover-{persona_id}",
            "mover_id": f"persona-league-mover-{persona_id}",
            "current_rank": current_rank if current_score is not None else None,
            "previous_rank": None,
            "rank_delta": None,
            "direction": movement_direction,
            "current_score": current_score,
            "previous_score": None,
            "score_delta": None,
            "score_delta_display": "baseline unavailable",
            "baseline_status": "unavailable",
            "basis": "current_persona_league_snapshot_no_historical_baseline",
            "rank": current_rank if current_score is not None else None,
            "score": current_score,
            "score_field": "overall_score",
            "formula_version": _PM12_LEAGUE_FORMULA_VERSION,
            "movement": {
                "direction": movement_direction,
                "rank_delta": None,
                "score_delta": None,
                "baseline_status": "unavailable",
                "basis": "current_persona_league_snapshot_no_historical_baseline",
            },
        }
        movers.append(mover)

    if direction != "all":
        movers = [item for item in movers if item.get("direction") == direction]
    movers = sorted(
        movers,
        key=lambda item: (
            item.get("baseline_status") != "unavailable",
            abs(_management_number(item.get("score_delta")) or 0.0),
            -int(item.get("current_rank") or 0),
            str(item.get("persona_id") or ""),
        ),
        reverse=True,
    )
    limited = movers[:limit]
    top_mover = limited[0] if limited else None
    summary = {
        "persona_count": len(rows),
        "mover_count": len(movers),
        "returned_count": len(limited),
        "direction": direction,
        "formula_version": _PM12_LEAGUE_FORMULA_VERSION,
        "baseline_status": "unavailable",
        "baseline_unavailable_count": len(ranked_items),
        "up_count": direction_counts["up"],
        "down_count": direction_counts["down"],
        "flat_count": direction_counts["flat"],
        "new_count": direction_counts["new"],
        "top_mover_persona_id": (top_mover or {}).get("persona_id") if isinstance(top_mover, dict) else None,
        "basis": "current_persona_league_snapshot_no_historical_baseline",
    }
    return limited, summary


# --- _pm12_heatmap_bucket_delta ---
def _pm12_heatmap_bucket_delta(bucket: str) -> tuple[str, timedelta]:
    bucket_key = str(bucket or "").strip().lower() or "day"
    delta = _PM12_HEATMAP_BUCKET_DELTAS.get(bucket_key)
    if delta is None:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "invalid_heatmap_bucket",
                "message": "bucket must be one of: hour, day, week.",
                "field": "bucket",
            },
        )
    return bucket_key, delta


# --- _pm12_floor_bucket_start ---
def _pm12_floor_bucket_start(value: datetime, bucket: str) -> datetime:
    value = value.astimezone(timezone.utc)
    if bucket == "hour":
        return value.replace(minute=0, second=0, microsecond=0)
    if bucket == "week":
        day_start = value.replace(hour=0, minute=0, second=0, microsecond=0)
        return day_start - timedelta(days=day_start.weekday())
    return value.replace(hour=0, minute=0, second=0, microsecond=0)


# --- _pm12_heatmap_bucket_label ---
def _pm12_heatmap_bucket_label(start_at: datetime, bucket: str) -> str:
    if bucket == "hour":
        return start_at.strftime("%Y-%m-%d %H:00 UTC")
    if bucket == "week":
        year, week, _weekday = start_at.isocalendar()
        return f"{year}-W{week:02d}"
    return start_at.date().isoformat()


# --- _pm12_heatmap_buckets ---
def _pm12_heatmap_buckets(
    snapshot_at: str,
    *,
    bucket: str,
    bucket_count: int,
) -> tuple[str, List[Dict[str, Any]]]:
    bucket_key, delta = _pm12_heatmap_bucket_delta(bucket)
    snapshot_dt = _audit_datetime(snapshot_at) or datetime.now(timezone.utc)
    current_bucket_start = _pm12_floor_bucket_start(snapshot_dt, bucket_key)
    first_start = current_bucket_start - (delta * (bucket_count - 1))
    buckets: List[Dict[str, Any]] = []
    for index in range(bucket_count):
        start_at = first_start + (delta * index)
        end_at = start_at + delta
        start_iso = _pm12_iso_z(start_at)
        end_iso = _pm12_iso_z(end_at)
        buckets.append({
            "id": f"{bucket_key}-{start_iso}",
            "bucket_id": f"{bucket_key}-{start_iso}",
            "index": index,
            "label": _pm12_heatmap_bucket_label(start_at, bucket_key),
            "start_at": start_iso,
            "end_at": end_iso,
            "end_exclusive_at": end_iso,
        })
    return bucket_key, buckets


# --- _pm12_records_for_heatmap_bucket ---
def _pm12_records_for_heatmap_bucket(
    records: List[Dict[str, Any]],
    *,
    start_at: datetime,
    end_at: datetime,
) -> tuple[List[Dict[str, Any]], str]:
    observed = [
        record
        for record in records
        for timestamp in [_pm12_telemetry_record_timestamp(record)]
        if timestamp is not None and start_at <= timestamp < end_at
    ]
    if observed:
        return observed, "observed"
    carried = [
        record
        for record in records
        for timestamp in [_pm12_telemetry_record_timestamp(record)]
        if timestamp is not None and timestamp < end_at
    ]
    if carried:
        latest = sorted(
            carried,
            key=lambda item: _pm12_telemetry_record_timestamp(item) or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )[:1]
        return latest, "carried_forward"
    return [], "latest_available"


# --- _pm12_persona_league_heatmap_cell ---
def _pm12_persona_league_heatmap_cell(
    row: Dict[str, Any],
    bucket: Dict[str, Any],
    *,
    runtime_ids: List[str],
    records: List[Dict[str, Any]],
    latest_metrics: Dict[str, Any],
) -> Dict[str, Any]:
    start_at = _audit_datetime(bucket.get("start_at") or bucket.get("startAt")) or datetime.now(timezone.utc)
    end_at = _audit_datetime(bucket.get("end_at") or bucket.get("endAt")) or start_at
    bucket_records, source = _pm12_records_for_heatmap_bucket(
        records,
        start_at=start_at,
        end_at=end_at,
    )
    metrics = (
        _pm12_telemetry_metrics_from_records(runtime_ids, bucket_records)
        if bucket_records
        else latest_metrics
    )
    scores = _pm12_persona_league_scores(row, metrics)
    overall_score = scores["overall_score"]
    components = dict(scores)
    bucket_id = str(bucket.get("bucket_id") or bucket.get("bucketId") or bucket.get("id") or "")
    persona_id = row.get("persona_id") or row.get("id")
    return {
        "id": f"{persona_id}:{bucket_id}",
        "persona_id": persona_id,
        "bucket_id": bucket_id,
        "bucket_index": bucket["index"],
        "score": overall_score,
        "composite_score": overall_score,
        "overall_score": overall_score,
        "components": components,
        "metrics": metrics,
        "formula_version": _PM12_LEAGUE_FORMULA_VERSION,
        "source": source,
        "observed_telemetry_count": len(bucket_records),
        "latest_telemetry_at": metrics.get("latest_telemetry_at"),
    }


# --- _pm12_persona_league_heatmap_rows ---
def _pm12_persona_league_heatmap_rows(
    rows: List[Dict[str, Any]],
    buckets: List[Dict[str, Any]],
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    heatmap_rows: List[Dict[str, Any]] = []
    cells: List[Dict[str, Any]] = []
    score_values: List[float] = []
    for row in rows:
        telemetry_cache: Dict[str, Optional[Dict[str, Any]]] = {}
        runtime_ids = _pm12_persona_runtime_ids(row, telemetry_cache=telemetry_cache)
        records = _pm12_persona_telemetry_records(
            row,
            runtime_ids=runtime_ids,
            telemetry_cache=telemetry_cache,
        )
        latest_metrics = _pm12_telemetry_metrics_from_records(runtime_ids, records)
        ranking_item = _pm12_persona_league_ranking_item(row, metrics=latest_metrics)
        row_cells = [
            _pm12_persona_league_heatmap_cell(
                row,
                bucket,
                runtime_ids=runtime_ids,
                records=records,
                latest_metrics=latest_metrics,
            )
            for bucket in buckets
        ]
        for cell in row_cells:
            score = _management_number(cell.get("score"))
            if score is not None:
                score_values.append(score)
        cells.extend(row_cells)
        heatmap_rows.append({
            "id": ranking_item.get("persona_id"),
            "persona_id": ranking_item.get("persona_id"),
            "name": ranking_item.get("name"),
            "owner": ranking_item.get("owner"),
            "state": ranking_item.get("state"),
            "risk": ranking_item.get("risk"),
            "archetype": ranking_item.get("archetype"),
            "tier": ranking_item.get("tier"),
            "tier_id": ranking_item.get("tier_id"),
            "tier_label": ranking_item.get("tier_label"),
            "latest_score": ranking_item.get("overall_score"),
            "runtime_ids": runtime_ids,
            "cells": row_cells,
            "links": ranking_item.get("links") or {},
        })
    summary = {
        "persona_count": len(rows),
        "bucket_count": len(buckets),
        "cell_count": len(cells),
        "formula_version": _PM12_LEAGUE_FORMULA_VERSION,
        "min_score": min(score_values) if score_values else None,
        "max_score": max(score_values) if score_values else None,
        "average_score": _management_avg(score_values),
    }
    return heatmap_rows, cells, summary


# --- _ADVANCE_LIFECYCLE_VALID_TARGETS ---
_ADVANCE_LIFECYCLE_VALID_TARGETS = frozenset({"paper_owner", "live_owner", "retired"})


# --- _ADVANCE_LIFECYCLE_LIVE_ROLES ---
_ADVANCE_LIFECYCLE_LIVE_ROLES = frozenset({"approver", "admin"})


# --- _persona_id ---
def _persona_id(record: Dict[str, Any]) -> str:
    return str(record.get("persona_id") or record.get("id") or "").strip()


# --- _persona_health_status ---
def _persona_health_status(
    *,
    lifecycle_state: str,
    league_entry: Dict[str, Any],
    risk_flags: List[str],
) -> str:
    league_status = str(league_entry.get("status") or "").strip().lower()
    if league_status in {"critical", "frozen", "halted"}:
        return "critical"
    if int(league_entry.get("metrics", {}).get("violation_count") or 0) > 0:
        return "critical"
    if risk_flags or league_status in {"needs_human_approval", "degraded", "under_review"}:
        return "degraded"
    if lifecycle_state in {"frozen", "retired"}:
        return "critical"
    return "healthy"


# --- _PERSONA_FLEET_CONTEXT_METADATA_KEYS ---
_PERSONA_FLEET_CONTEXT_METADATA_KEYS = (
    "market_scope",
    "asset_classes",
    "data_source_status",
    "data_sources",
    "data_source_refs",
    "research_status",
    "research_refs",
    "current_research_projects",
)


# --- _persona_fleet_context_missing ---
def _persona_fleet_context_missing(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, set, dict)):
        return len(value) == 0
    return False


# --- _persona_fleet_market_key ---
def _persona_fleet_market_key(persona: Dict[str, Any], metadata: Dict[str, Any]) -> Optional[str]:
    for value in (
        metadata.get("market"),
        persona.get("market"),
        persona.get("market_scope"),
        metadata.get("market_scope"),
    ):
        candidates = value if isinstance(value, list) else [value]
        for candidate in candidates:
            normalized = str(candidate or "").strip().upper()
            if normalized in {"US", "TW", "CRYPTO"}:
                return normalized

    asset_classes = {
        str(value or "").strip().lower()
        for value in (metadata.get("asset_classes") or persona.get("asset_classes") or [])
    }
    if "crypto" in asset_classes:
        return "CRYPTO"

    broker_adapter = str(metadata.get("broker_adapter") or persona.get("broker_adapter") or "").lower()
    if "shioaji" in broker_adapter:
        return "TW"
    if "kraken" in broker_adapter or "crypto" in broker_adapter:
        return "CRYPTO"
    if "ibkr" in broker_adapter:
        return "US"

    name = str(persona.get("name") or persona.get("persona_name") or persona.get("id") or "").upper()
    if name.startswith("CRYPTO") or "BTC" in name:
        return "CRYPTO"
    if name.startswith("TW") or "TAIWAN" in name:
        return "TW"
    if name.startswith("US") or "U.S." in name or "UNITED STATES" in name:
        return "US"
    return None


# --- _persona_fleet_context_defaults_by_market ---
def _persona_fleet_context_defaults_by_market(
    candidates: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Dict[str, Any]]:
    defaults: Dict[str, Dict[str, Any]] = {}
    persona_candidates = (
        candidates
        if candidates is not None
        else _get_active_read_store().list_personas(include_market_persona_defaults=True)
    )
    for candidate in persona_candidates:
        if not isinstance(candidate, dict):
            continue
        metadata = candidate.get("metadata") if isinstance(candidate.get("metadata"), dict) else {}
        if not (
            isinstance(metadata.get("data_source_status"), dict)
            and metadata.get("data_source_status")
            and isinstance(metadata.get("current_research_projects"), list)
            and metadata.get("current_research_projects")
        ):
            continue
        market = _persona_fleet_market_key(candidate, metadata)
        if market and market not in defaults:
            defaults[market] = {
                "persona": json.loads(json.dumps(candidate)),
                "metadata": json.loads(json.dumps(metadata)),
            }
    return defaults


# --- _persona_fleet_context_overlay ---
def _persona_fleet_context_overlay(
    persona: Dict[str, Any],
    metadata: Dict[str, Any],
    defaults_by_market: Dict[str, Dict[str, Any]],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    market = _persona_fleet_market_key(persona, metadata)
    default_context = defaults_by_market.get(market or "")
    if not default_context:
        return metadata, {}

    default_metadata = default_context.get("metadata") if isinstance(default_context.get("metadata"), dict) else {}
    context_metadata = json.loads(json.dumps(metadata))
    for key in _PERSONA_FLEET_CONTEXT_METADATA_KEYS:
        if _persona_fleet_context_missing(context_metadata.get(key)) and not _persona_fleet_context_missing(default_metadata.get(key)):
            context_metadata[key] = json.loads(json.dumps(default_metadata[key]))
    return context_metadata, default_context.get("persona") if isinstance(default_context.get("persona"), dict) else {}


# --- _PERSONA_FLEET_INVALID_MUTATION_IDS ---
_PERSONA_FLEET_INVALID_MUTATION_IDS = {
    "",
    "n/a",
    "na",
    "nan",
    "none",
    "null",
    "undefined",
}


# --- _PERSONA_FLEET_DATE_MUTATION_ID ---
_PERSONA_FLEET_DATE_MUTATION_ID = re.compile(
    r"^\d{4}[-/]\d{2}[-/]\d{2}(?:[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?)?$"
)


# --- _persona_fleet_mutation_id ---
def _persona_fleet_mutation_id(value: Any) -> Optional[str]:
    candidate = str(value or "").strip()
    if candidate.lower() in _PERSONA_FLEET_INVALID_MUTATION_IDS:
        return None
    if _PERSONA_FLEET_DATE_MUTATION_ID.fullmatch(candidate):
        return None
    return candidate


# --- _persona_fleet_mutation_projection ---
def _persona_fleet_mutation_projection(
    *,
    persona_id: str,
    updated_at: Any,
    evolution_decisions: Sequence[Dict[str, Any]],
    artifact_ids: Set[str],
    incident_ids: Set[str],
) -> Dict[str, Any]:
    matched: List[Tuple[Dict[str, Any], str]] = []
    for decision in evolution_decisions:
        targets_persona = str(decision.get("target_id") or "").strip() == persona_id
        targets_artifact = str(decision.get("artifact_id") or "").strip() in artifact_ids
        targets_incident = (
            str(decision.get("incident_ref") or decision.get("linked_incident_id") or "").strip()
            in incident_ids
        )
        if not (targets_persona or targets_artifact or targets_incident):
            continue
        decision_id = _persona_fleet_mutation_id(decision.get("decision_id") or decision.get("id"))
        if decision_id:
            matched.append((decision, decision_id))

    ordered = _sort_records_latest_first(
        [decision for decision, _ in matched],
        ("updated_at", "created_at", "occurred_at"),
    )
    decision_ids = {id(decision): decision_id for decision, decision_id in matched}

    if ordered:
        latest = ordered[0]
        decision_id = decision_ids[id(latest)]
        changed_at = (
            latest.get("updated_at")
            or latest.get("created_at")
            or latest.get("occurred_at")
            or updated_at
        )
        label = str(changed_at)[:10] if changed_at else None
        href = (
            "/management/evolution-journal"
            f"?persona={quote(persona_id, safe='')}"
            f"&mutation_review={quote(decision_id, safe='')}"
        )
        kind = "formal_mutation"
        confidence = "formal"
        diagnostics: List[str] = []
    elif updated_at:
        decision_id = None
        changed_at = updated_at
        label = str(updated_at)[:10]
        href = (
            "/management/evolution-journal"
            f"?persona={quote(persona_id, safe='')}&source=fleet_summary"
        )
        kind = "fleet_summary"
        confidence = "fallback"
        diagnostics = ["No formal mutation entry id declared for this persona row."]
    else:
        decision_id = None
        changed_at = None
        label = None
        href = None
        kind = "unavailable"
        confidence = "unavailable"
        diagnostics = ["No recent-change data or fleet summary available for this persona."]

    return {
        "last_mutation_label": label,
        "lastMutationLabel": label,
        "last_mutation_at": changed_at,
        "lastMutationAt": changed_at,
        "last_mutation_kind": kind,
        "lastMutationKind": kind,
        "mutation_entry_id": decision_id,
        "mutationEntryId": decision_id,
        "evolution_entry_id": decision_id,
        "evolutionEntryId": decision_id,
        "evolution_href": href,
        "evolutionHref": href,
        "mutation_confidence": confidence,
        "mutationConfidence": confidence,
        "mutation_diagnostics": diagnostics,
        "mutationDiagnostics": diagnostics,
    }


# --- _persona_fleet_query_filter ---
def _persona_fleet_query_filter(value: Optional[str]) -> Optional[Set[str]]:
    if not value:
        return None
    tokens = {token.strip().lower() for token in value.split(",") if token.strip()}
    return tokens or None


# --- _persona_fleet_first_binding_from_index ---
def _persona_fleet_first_binding_from_index(
    persona_id: str,
    bindings_by_persona: Dict[str, List[Dict[str, Any]]],
) -> Dict[str, Any]:
    bindings = bindings_by_persona.get(persona_id) or []
    active = [
        binding
        for binding in bindings
        if str(binding.get("status") or binding.get("validity") or "").lower()
        in {"active", "ready", "bound"}
    ]
    return active[0] if active else (bindings[0] if bindings else {})


# --- _select_preferred_runtime_binding ---
_PERSONA_FLEET_ACTIVE_RUNTIME_STATUSES = frozenset({"active", "running", "bound", "ready"})
_PERSONA_FLEET_RETIRED_RUNTIME_STATUSES = frozenset({
    "retired",
    "terminated",
    "stopped",
    "decommissioned",
    "superseded",
    "cancelled",
    "archived",
    "expired",
    "revoked",
})


def _persona_fleet_runtime_is_retired_or_terminal(runtime: Dict[str, Any]) -> bool:
    if not isinstance(runtime, dict):
        return True
    if _management_runtime_is_terminal(runtime):
        return True
    status = str(runtime.get("status") or "").strip().lower()
    state = str(runtime.get("state") or "").strip().lower()
    return (
        status in _PERSONA_FLEET_RETIRED_RUNTIME_STATUSES
        or state in _PERSONA_FLEET_RETIRED_RUNTIME_STATUSES
    )


def _persona_fleet_runtime_binding_rank(runtime: Dict[str, Any]) -> Tuple[int, float]:
    if not isinstance(runtime, dict):
        return (3, float("inf"))
    if _persona_fleet_runtime_is_retired_or_terminal(runtime):
        tier = 2
    else:
        normalized_status = (
            str(runtime.get("status") or "").strip().lower()
            or str(runtime.get("state") or "").strip().lower()
        )
        tier = 0 if normalized_status in _PERSONA_FLEET_ACTIVE_RUNTIME_STATUSES else 1
    stamp = None
    for field in ("effective_at", "updated_at", "created_at", "activated_at", "retired_at"):
        raw_value = runtime.get(field)
        if raw_value in (None, ""):
            continue
        parsed = _audit_datetime(raw_value)
        if parsed is not None:
            stamp = parsed
            break
    recency = -stamp.timestamp() if stamp is not None else float("inf")
    return (tier, recency)


def _select_preferred_runtime_binding(
    runtimes: Sequence[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    valid = [rt for rt in (runtimes or ()) if isinstance(rt, dict)]
    if not valid:
        return None
    return min(valid, key=_persona_fleet_runtime_binding_rank)


def _index_preferred_runtime_bindings_by_pool(
    runtimes: Sequence[Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    selected: Dict[str, Dict[str, Any]] = {}
    for rt in runtimes or ():
        if not isinstance(rt, dict):
            continue
        cpid = str(rt.get("capital_pool_id") or "").strip()
        if not cpid:
            continue
        if (
            cpid not in selected
            or _persona_fleet_runtime_binding_rank(rt)
            < _persona_fleet_runtime_binding_rank(selected[cpid])
        ):
            selected[cpid] = rt
    return selected


def _persona_fleet_capital_binding_owners(
    bindings: Sequence[Dict[str, Any]],
) -> Dict[str, str]:
    owners: Dict[str, str] = {}
    for binding in bindings or ():
        if not isinstance(binding, dict):
            continue
        owner_id = str(binding.get("persona_id") or "").strip()
        if not owner_id:
            continue
        for key in ("id", "binding_id", "persona_capital_binding_id"):
            val = str(binding.get(key) or "").strip()
            if val:
                owners[val] = owner_id
    return owners


def _persona_fleet_capital_binding_pools(
    bindings: Sequence[Dict[str, Any]],
) -> Dict[str, str]:
    pools: Dict[str, str] = {}
    for binding in bindings or ():
        if not isinstance(binding, dict):
            continue
        cpid = str(_persona_fleet_record_value(binding, "capital_pool_id") or "").strip()
        if not cpid:
            continue
        for key in ("id", "binding_id", "persona_capital_binding_id"):
            val = str(binding.get(key) or "").strip()
            if val:
                pools[val] = cpid
    return pools


def _persona_fleet_runtime_pool_id(
    runtime: Dict[str, Any],
    cb_pool_by_id: Optional[Mapping[str, str]] = None,
) -> str:
    direct_pool = str(_persona_fleet_record_value(runtime, "capital_pool_id") or "").strip()
    if direct_pool:
        return direct_pool
    if cb_pool_by_id:
        for key in ("persona_capital_binding_id", "binding_id"):
            cb_id = str(_persona_fleet_record_value(runtime, key) or "").strip()
            if cb_id and cb_id in cb_pool_by_id:
                return cb_pool_by_id[cb_id]
    return ""


def _persona_fleet_runtime_explicit_owner(
    runtime: Dict[str, Any],
    cb_persona_by_id: Mapping[str, str],
) -> Tuple[Optional[str], bool]:
    direct_owner = str(_persona_fleet_record_value(runtime, "persona_id") or "").strip()
    if direct_owner:
        return direct_owner, True
    cap_binding_id = str(
        _persona_fleet_record_value(runtime, "persona_capital_binding_id") or ""
    ).strip()
    if cap_binding_id:
        return (cb_persona_by_id.get(cap_binding_id) or None), True
    alt_binding_id = str(
        _persona_fleet_record_value(runtime, "binding_id") or ""
    ).strip()
    if alt_binding_id and alt_binding_id in cb_persona_by_id:
        return cb_persona_by_id[alt_binding_id], True
    return None, False


def _index_runtime_bindings_by_owner_and_pool(
    runtimes: Sequence[Dict[str, Any]],
    cb_persona_by_id: Mapping[str, str],
    cb_pool_by_id: Optional[Mapping[str, str]] = None,
) -> Tuple[
    Dict[str, List[Dict[str, Any]]],
    Dict[str, List[Dict[str, Any]]],
    Dict[str, List[Dict[str, Any]]],
    Dict[str, Set[str]],
]:
    runtimes_by_owner: Dict[str, List[Dict[str, Any]]] = {}
    runtimes_by_unresolved_cb: Dict[str, List[Dict[str, Any]]] = {}
    unowned_runtimes_by_pool: Dict[str, List[Dict[str, Any]]] = {}
    owned_pool_claimants: Dict[str, Set[str]] = {}
    for runtime in runtimes or ():
        if not isinstance(runtime, dict):
            continue
        owner_id, has_explicit_owner = _persona_fleet_runtime_explicit_owner(
            runtime, cb_persona_by_id
        )
        cpid = _persona_fleet_runtime_pool_id(runtime, cb_pool_by_id)
        if owner_id:
            runtimes_by_owner.setdefault(owner_id, []).append(runtime)
            if cpid:
                owned_pool_claimants.setdefault(cpid, set()).add(owner_id)
        elif has_explicit_owner:
            cap_binding_id = str(
                _persona_fleet_record_value(runtime, "persona_capital_binding_id") or ""
            ).strip()
            if cap_binding_id:
                runtimes_by_unresolved_cb.setdefault(cap_binding_id, []).append(runtime)
        elif cpid:
            unowned_runtimes_by_pool.setdefault(cpid, []).append(runtime)
    return (
        runtimes_by_owner,
        runtimes_by_unresolved_cb,
        unowned_runtimes_by_pool,
        owned_pool_claimants,
    )


def _persona_fleet_binding_keys(
    p_bindings: Sequence[Dict[str, Any]],
    binding: Optional[Dict[str, Any]],
    raw_metadata: Optional[Mapping[str, Any]] = None,
    league_entry: Optional[Mapping[str, Any]] = None,
) -> Set[str]:
    keys: Set[str] = set()
    for b in p_bindings or ():
        if not isinstance(b, dict):
            continue
        for k in ("id", "binding_id", "persona_capital_binding_id"):
            val = str(b.get(k) or "").strip()
            if val:
                keys.add(val)
    if isinstance(binding, dict):
        for k in ("id", "binding_id", "persona_capital_binding_id"):
            val = str(binding.get(k) or "").strip()
            if val:
                keys.add(val)
    for source in (raw_metadata, league_entry):
        if isinstance(source, Mapping):
            val = str(source.get("persona_capital_binding_id") or "").strip()
            if val:
                keys.add(val)
    return keys


def _persona_fleet_pool_claimants(
    *,
    personas: Sequence[Dict[str, Any]],
    bindings: Sequence[Dict[str, Any]],
    bindings_by_persona: Mapping[str, List[Dict[str, Any]]],
    league_by_persona: Mapping[str, Dict[str, Any]],
    owned_pool_claimants: Mapping[str, Set[str]],
    context_defaults: Mapping[str, Any],
) -> Dict[str, Set[str]]:
    retired_persona_ids: Set[str] = set()
    pool_claimants: Dict[str, Set[str]] = {}
    for persona in personas or ():
        pid = _persona_id(persona)
        if not pid:
            continue
        if _persona_record_projected_state(persona) == "retired":
            retired_persona_ids.add(pid)
            continue
        raw_metadata = persona.get("metadata") if isinstance(persona.get("metadata"), dict) else {}
        context_metadata, _ = _persona_fleet_context_overlay(
            persona,
            raw_metadata,
            context_defaults,
        )
        if pid not in ("persona-us-equity", "persona-tw-equity", "persona-crypto"):
            context_metadata = {
                k: v
                for k, v in context_metadata.items()
                if k not in ("capital_pool_id", "legacy_paper_capital_pool_id")
            }
        league_entry = league_by_persona.get(pid, {})
        binding = _persona_fleet_first_binding_from_index(pid, bindings_by_persona)
        pool_key = str(
            raw_metadata.get("capital_pool_id")
            or raw_metadata.get("legacy_paper_capital_pool_id")
            or binding.get("capital_pool_id")
            or league_entry.get("capital_pool_id")
            or context_metadata.get("capital_pool_id")
            or ""
        ).strip()
        if pool_key:
            pool_claimants.setdefault(pool_key, set()).add(pid)
    for binding in bindings or ():
        if not isinstance(binding, dict):
            continue
        pid = str(binding.get("persona_id") or "").strip()
        cpid = str(binding.get("capital_pool_id") or "").strip()
        if pid and cpid and pid not in retired_persona_ids:
            pool_claimants.setdefault(cpid, set()).add(pid)
    for cpid, owners in (owned_pool_claimants or {}).items():
        for owner_id in owners:
            if owner_id not in retired_persona_ids:
                pool_claimants.setdefault(cpid, set()).add(owner_id)
    return pool_claimants


def _persona_fleet_runtime_candidate_dedup_key(
    runtime: Mapping[str, Any],
) -> Optional[Tuple[str, str]]:
    runtime_id = str(runtime.get("runtime_id") or "").strip()
    if runtime_id:
        return ("runtime_id", runtime_id)
    runtime_binding_id = str(runtime.get("runtime_binding_id") or "").strip()
    if runtime_binding_id:
        return ("binding_id", runtime_binding_id)
    binding_id = str(runtime.get("binding_id") or "").strip()
    if binding_id:
        return ("binding_id", binding_id)
    record_id = str(runtime.get("id") or "").strip()
    if record_id:
        return ("id", record_id)
    return None


def _persona_fleet_pool_scoped_runtime_candidates(
    *,
    persona_id: str,
    pool_id: Any,
    p_binding_keys: Set[str],
    runtimes_by_owner: Mapping[str, List[Dict[str, Any]]],
    runtimes_by_unresolved_cb: Mapping[str, List[Dict[str, Any]]],
    unowned_runtimes_by_pool: Mapping[str, List[Dict[str, Any]]],
    pool_claimants: Mapping[str, Set[str]],
    cb_pool_by_id: Optional[Mapping[str, str]] = None,
) -> List[Dict[str, Any]]:
    owned_candidates = list(runtimes_by_owner.get(persona_id, ()))
    for key in p_binding_keys:
        if key in runtimes_by_unresolved_cb:
            owned_candidates.extend(runtimes_by_unresolved_cb[key])
    pool_key = str(pool_id or "").strip()
    if pool_key:
        same_pool_candidates: List[Dict[str, Any]] = []
        missing_pool_candidates: List[Dict[str, Any]] = []
        for r in owned_candidates:
            if not isinstance(r, dict):
                continue
            rt_pool = _persona_fleet_runtime_pool_id(r, cb_pool_by_id)
            if rt_pool == pool_key:
                same_pool_candidates.append(r)
            elif not rt_pool:
                missing_pool_candidates.append(r)
        claimants = pool_claimants.get(pool_key) or set()
        if not claimants or claimants == {persona_id}:
            same_pool_candidates.extend(unowned_runtimes_by_pool.get(pool_key, ()))
        return same_pool_candidates or missing_pool_candidates
    return owned_candidates


def _dedup_persona_candidate_runtime_bindings(
    candidate_list: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    candidates_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for r in candidate_list:
        if not isinstance(r, dict):
            continue
        dedup_key = _persona_fleet_runtime_candidate_dedup_key(r)
        if dedup_key is None:
            continue
        existing = candidates_by_key.get(dedup_key)
        if (
            existing is None
            or _persona_fleet_runtime_binding_rank(r)
            < _persona_fleet_runtime_binding_rank(existing)
        ):
            candidates_by_key[dedup_key] = r
    return list(candidates_by_key.values())


def _select_persona_candidate_runtime_bindings(
    *,
    persona_id: str,
    pool_id: Any,
    p_binding_keys: Set[str],
    runtimes_by_owner: Mapping[str, List[Dict[str, Any]]],
    runtimes_by_unresolved_cb: Mapping[str, List[Dict[str, Any]]],
    unowned_runtimes_by_pool: Mapping[str, List[Dict[str, Any]]],
    pool_claimants: Mapping[str, Set[str]],
    cb_pool_by_id: Optional[Mapping[str, str]] = None,
) -> List[Dict[str, Any]]:
    candidate_list = _persona_fleet_pool_scoped_runtime_candidates(
        persona_id=persona_id,
        pool_id=pool_id,
        p_binding_keys=p_binding_keys,
        runtimes_by_owner=runtimes_by_owner,
        runtimes_by_unresolved_cb=runtimes_by_unresolved_cb,
        unowned_runtimes_by_pool=unowned_runtimes_by_pool,
        pool_claimants=pool_claimants,
        cb_pool_by_id=cb_pool_by_id,
    )
    return _dedup_persona_candidate_runtime_bindings(candidate_list)


def _persona_fleet_runtime_binding_ids(runtime: Mapping[str, Any]) -> Set[str]:
    if not isinstance(runtime, Mapping):
        return set()
    ids: Set[str] = set()
    for key in ("runtime_binding_id", "runtimeBindingId", "binding_id", "bindingId", "id"):
        val = str(runtime.get(key) or "").strip()
        if val:
            ids.add(val)
    return ids


_PERSONA_FLEET_CAPITAL_BINDING_KEYS: Tuple[str, ...] = (
    "persona_capital_binding_id",
    "personaCapitalBindingId",
    "capital_binding_id",
    "capitalBindingId",
)

_PERSONA_FLEET_CAPITAL_BINDING_RETIRED_STATUSES = (
    _PERSONA_FLEET_RETIRED_RUNTIME_STATUSES | frozenset({"inactive", "unbound"})
)

_PERSONA_FLEET_CAPITAL_BINDING_TERMINAL_TIMESTAMPS: Tuple[str, ...] = (
    "revoked_at",
    "retired_at",
    "terminated_at",
    "decommissioned_at",
    "expired_at",
)


def _persona_fleet_tag_scalar(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return ""


def _persona_fleet_runtime_capital_binding_ids(runtime: Mapping[str, Any]) -> Set[str]:
    if not isinstance(runtime, Mapping):
        return set()
    ids: Set[str] = set()
    for mapping in (runtime, runtime.get("params"), runtime.get("metadata")):
        if not isinstance(mapping, Mapping):
            continue
        for key in _PERSONA_FLEET_CAPITAL_BINDING_KEYS:
            val = _persona_fleet_tag_scalar(mapping.get(key))
            if val:
                ids.add(val)
    return ids


def _persona_fleet_capital_binding_ids(binding: Mapping[str, Any]) -> Set[str]:
    if not isinstance(binding, Mapping):
        return set()
    ids: Set[str] = set()
    for key in ("id", "binding_id") + _PERSONA_FLEET_CAPITAL_BINDING_KEYS:
        val = _persona_fleet_tag_scalar(binding.get(key))
        if val:
            ids.add(val)
    return ids


def _persona_fleet_capital_binding_is_retired_or_revoked(binding: Mapping[str, Any]) -> bool:
    if not isinstance(binding, Mapping):
        return True
    for field in ("status", "state", "validity", "binding_state", "bindingState"):
        raw = binding.get(field)
        if isinstance(raw, str):
            norm = raw.strip().lower()
            if norm in _PERSONA_FLEET_CAPITAL_BINDING_RETIRED_STATUSES:
                return True
    for field in _PERSONA_FLEET_CAPITAL_BINDING_TERMINAL_TIMESTAMPS:
        if binding.get(field) not in (None, ""):
            return True
    return False


def _persona_fleet_active_persona_capital_binding_ids(
    p_bindings: Sequence[Dict[str, Any]],
    pool_id: Any,
) -> Set[str]:
    pool_key = str(pool_id or "").strip()
    ids: Set[str] = set()
    for cb in p_bindings or ():
        if not isinstance(cb, dict):
            continue
        if _persona_fleet_capital_binding_is_retired_or_revoked(cb):
            continue
        if pool_key:
            cb_pool = str(_persona_fleet_record_value(cb, "capital_pool_id") or "").strip()
            if cb_pool and cb_pool != pool_key:
                continue
        ids.update(_persona_fleet_capital_binding_ids(cb))
    return ids


def _persona_fleet_telemetry_tag_values(
    summary: Mapping[str, Any],
    keys: Tuple[str, ...],
) -> Set[str]:
    if not isinstance(summary, Mapping):
        return set()
    values: Set[str] = set()

    def _collect(mapping: Mapping[str, Any]) -> None:
        for key in keys:
            val = _persona_fleet_tag_scalar(mapping.get(key))
            if val:
                values.add(val)

    _collect(summary)
    for nested_key in ("summary", "metadata", "params"):
        nested = summary.get(nested_key)
        if not isinstance(nested, Mapping):
            continue
        _collect(nested)
        if nested_key == "summary":
            for inner_key in ("metadata", "params"):
                inner = nested.get(inner_key)
                if isinstance(inner, Mapping):
                    _collect(inner)
    return values


def _persona_fleet_telemetry_binding_ids(summary: Mapping[str, Any]) -> Set[str]:
    return _persona_fleet_telemetry_tag_values(
        summary,
        ("runtime_binding_id", "runtimeBindingId", "binding_id", "bindingId"),
    )


def _persona_fleet_telemetry_capital_binding_ids(summary: Mapping[str, Any]) -> Set[str]:
    return _persona_fleet_telemetry_tag_values(
        summary,
        _PERSONA_FLEET_CAPITAL_BINDING_KEYS,
    )


def _persona_fleet_telemetry_persona_ids(summary: Mapping[str, Any]) -> Set[str]:
    return _persona_fleet_telemetry_tag_values(
        summary,
        ("persona_id", "personaId"),
    )


def _persona_fleet_telemetry_pool_ids(summary: Mapping[str, Any]) -> Set[str]:
    return _persona_fleet_telemetry_tag_values(
        summary,
        ("capital_pool_id", "capitalPoolId", "pool_id", "poolId"),
    )


def _persona_fleet_telemetry_runtime_ids(summary: Mapping[str, Any]) -> Set[str]:
    return _persona_fleet_telemetry_tag_values(
        summary,
        ("runtime_id", "runtimeId", "execution_runtime_id", "executionRuntimeId"),
    )


def _persona_fleet_retired_runtime_ids(
    *,
    persona_id: str,
    p_binding_keys: Set[str],
    all_candidate_runtimes: Sequence[Dict[str, Any]],
    effective_runtime_ids: Set[str],
    runtimes_by_owner: Mapping[str, List[Dict[str, Any]]],
    runtimes_by_unresolved_cb: Mapping[str, List[Dict[str, Any]]],
    retired_only_runtime_ids_all: Set[str],
) -> Set[str]:
    persona_active_rids = {
        str(rid or "").strip() for rid in (effective_runtime_ids or set()) if str(rid or "").strip()
    }
    owned_runtimes: List[Dict[str, Any]] = list(runtimes_by_owner.get(persona_id, ()))
    for key in p_binding_keys or ():
        if key in runtimes_by_unresolved_cb:
            owned_runtimes.extend(runtimes_by_unresolved_cb[key])
    owned_retired_rids: Set[str] = set()
    for rt in owned_runtimes:
        if not isinstance(rt, dict):
            continue
        rid = str(rt.get("runtime_id") or "").strip()
        if not rid:
            continue
        if _persona_fleet_runtime_is_retired_or_terminal(rt):
            owned_retired_rids.add(rid)
        else:
            persona_active_rids.add(rid)
    row_retired_rids: Set[str] = set()
    for rt in all_candidate_runtimes or ():
        if not isinstance(rt, dict):
            continue
        rid = str(rt.get("runtime_id") or "").strip()
        if rid and _persona_fleet_runtime_is_retired_or_terminal(rt):
            row_retired_rids.add(rid)
    return (
        row_retired_rids | owned_retired_rids | set(retired_only_runtime_ids_all or ())
    ) - persona_active_rids


def _persona_fleet_telemetry_eligible_for_binding(
    summary: Mapping[str, Any],
    *,
    effective_binding_ids: Set[str],
    retired_binding_ids: Set[str],
    has_non_retired_runtime: bool,
    persona_id: Optional[str] = None,
    effective_capital_binding_ids: Optional[Set[str]] = None,
    retired_capital_binding_ids: Optional[Set[str]] = None,
    cb_persona_by_id: Optional[Mapping[str, str]] = None,
    effective_pool_ids: Optional[Set[str]] = None,
    cb_pool_by_id: Optional[Mapping[str, str]] = None,
    retired_runtime_ids: Optional[Set[str]] = None,
) -> bool:
    if not isinstance(summary, Mapping):
        return False
    # Check 1: Persona tag
    target_persona_id = str(persona_id or "").strip()
    s_pids = _persona_fleet_telemetry_persona_ids(summary)
    if target_persona_id and s_pids and not s_pids.issubset({target_persona_id}):
        return False
    # Check 2: Runtime binding tag
    ret_bids = retired_binding_ids - effective_binding_ids
    s_bids = _persona_fleet_telemetry_binding_ids(summary)
    if s_bids:
        if s_bids & ret_bids:
            return False
        if effective_binding_ids and not (s_bids & effective_binding_ids):
            return False
    eff_pools = {
        str(p or "").strip() for p in (effective_pool_ids or ()) if str(p or "").strip()
    }
    # Check 3: Capital binding tag
    eff_cbids = effective_capital_binding_ids or set()
    ret_cbids = (retired_capital_binding_ids or set()) - eff_cbids
    s_cbids = _persona_fleet_telemetry_capital_binding_ids(summary)
    if s_cbids:
        if target_persona_id and cb_persona_by_id:
            for cb_id in s_cbids:
                owner = str(cb_persona_by_id.get(cb_id) or "").strip()
                if owner and owner != target_persona_id:
                    return False
        if eff_pools and cb_pool_by_id:
            for cb_id in s_cbids:
                cb_pool = str(cb_pool_by_id.get(cb_id) or "").strip()
                if cb_pool and cb_pool not in eff_pools:
                    return False
        if s_cbids & ret_cbids:
            return False
        if eff_cbids and not (s_cbids & eff_cbids):
            return False
    # Check 4: Capital pool tag
    s_pools = _persona_fleet_telemetry_pool_ids(summary)
    if eff_pools and s_pools and not s_pools.issubset(eff_pools):
        return False
    # Check 5: Known retired runtime ID tag
    ret_rids = retired_runtime_ids or set()
    if ret_rids:
        s_rids = _persona_fleet_telemetry_runtime_ids(summary)
        if s_rids & ret_rids:
            return False
    return True


def _select_persona_fleet_telemetry_summary(
    candidates: Sequence[Dict[str, Any]],
    *,
    effective_binding_ids: Set[str],
    retired_binding_ids: Set[str],
    has_non_retired_runtime: bool,
    persona_id: Optional[str] = None,
    effective_capital_binding_ids: Optional[Set[str]] = None,
    retired_capital_binding_ids: Optional[Set[str]] = None,
    cb_persona_by_id: Optional[Mapping[str, str]] = None,
    effective_pool_ids: Optional[Set[str]] = None,
    cb_pool_by_id: Optional[Mapping[str, str]] = None,
    retired_runtime_ids: Optional[Set[str]] = None,
) -> Optional[Dict[str, Any]]:
    eff_cbids = effective_capital_binding_ids or set()
    eff_pools = {
        str(p or "").strip() for p in (effective_pool_ids or ()) if str(p or "").strip()
    }
    eligible: List[Tuple[int, Dict[str, Any]]] = [
        (idx, summary)
        for idx, summary in enumerate(candidates or ())
        if isinstance(summary, dict)
        and _persona_fleet_telemetry_eligible_for_binding(
            summary,
            effective_binding_ids=effective_binding_ids,
            retired_binding_ids=retired_binding_ids,
            has_non_retired_runtime=has_non_retired_runtime,
            persona_id=persona_id,
            effective_capital_binding_ids=eff_cbids,
            retired_capital_binding_ids=retired_capital_binding_ids,
            cb_persona_by_id=cb_persona_by_id,
            effective_pool_ids=eff_pools,
            cb_pool_by_id=cb_pool_by_id,
            retired_runtime_ids=retired_runtime_ids,
        )
    ]
    if not eligible:
        return None

    def _rank(item: Tuple[int, Dict[str, Any]]) -> Tuple[int, float, int]:
        idx, summary = item
        s_bids = _persona_fleet_telemetry_binding_ids(summary)
        s_cbids = _persona_fleet_telemetry_capital_binding_ids(summary)
        s_pools = _persona_fleet_telemetry_pool_ids(summary)
        if effective_binding_ids and (s_bids & effective_binding_ids):
            match_tier = 0
        elif eff_cbids and (s_cbids & eff_cbids):
            match_tier = 1
        elif eff_pools and (s_pools & eff_pools):
            match_tier = 2
        else:
            match_tier = 3
        stamp = None
        for field in (
            "collected_at",
            "collectedAt",
            "last_event_at",
            "updated_at",
            "updatedAt",
            "created_at",
            "timestamp",
        ):
            raw_value = summary.get(field)
            if raw_value in (None, ""):
                continue
            parsed = _audit_datetime(raw_value)
            if parsed is not None:
                stamp = parsed
                break
        recency = -stamp.timestamp() if stamp is not None else float("inf")
        return (match_tier, recency, -idx)

    return min(eligible, key=_rank)[1]


# --- _persona_fleet_count_by ---
def _persona_fleet_count_by(items: List[Dict[str, Any]], field: str) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for item in items:
        value = str(item.get(field) or "unknown").strip().lower() or "unknown"
        counts[value] = counts.get(value, 0) + 1
    return counts


# --- _PERSONA_FLEET_HEALTH_RANK ---
_PERSONA_FLEET_HEALTH_RANK = {"healthy": 0, "degraded": 1, "critical": 2}


# --- _persona_fleet_worst_health ---
def _persona_fleet_worst_health(*statuses: Optional[str]) -> str:
    best_status = "healthy"
    best_rank = -1
    for status in statuses:
        normalized = str(status or "").strip().lower()
        rank = _PERSONA_FLEET_HEALTH_RANK.get(normalized)
        if rank is None:
            continue
        if rank > best_rank:
            best_status = normalized
            best_rank = rank
    return best_status


# --- _persona_fleet_active_incidents_for_row ---
def _persona_fleet_active_incidents_for_row(
    *,
    incidents: List[Dict[str, Any]],
    persona_id: str,
    binding_ids: Set[str],
    capital_pool_ids: Set[str],
    runtime_ids: Set[str],
) -> List[Dict[str, Any]]:
    active_statuses = {"open", "active", "investigating"}
    return [
        incident
        for incident in incidents
        if str(incident.get("status") or "").lower() in active_statuses
        and (
            str(incident.get("persona_id") or "").strip() == persona_id
            or str(incident.get("persona_capital_binding_id") or "").strip() in binding_ids
            or str(incident.get("capital_pool_id") or incident.get("affected_pool_id") or "").strip() in capital_pool_ids
            or str(incident.get("runtime_id") or "").strip() in runtime_ids
        )
    ]


# --- _persona_fleet_list_data_source_summary ---
def _persona_fleet_list_data_source_summary(
    *,
    metadata: Dict[str, Any],
    persona: Dict[str, Any],
    context_persona: Dict[str, Any],
) -> Dict[str, Any]:
    status = metadata.get("data_source_status") if isinstance(metadata.get("data_source_status"), dict) else {}
    sources = metadata.get("data_sources") if isinstance(metadata.get("data_sources"), list) else []
    required_sources = persona.get("required_data_sources") if isinstance(persona.get("required_data_sources"), list) else []
    if not required_sources and isinstance(context_persona.get("required_data_sources"), list):
        required_sources = context_persona.get("required_data_sources") or []

    provider_statuses = status.get("provider_statuses") if isinstance(status.get("provider_statuses"), dict) else {}
    provider_counts: Dict[str, int] = {}
    for value in provider_statuses.values():
        normalized = str(value or "unknown").strip().lower() or "unknown"
        provider_counts[normalized] = provider_counts.get(normalized, 0) + 1
    if not provider_counts:
        for source in sources:
            if not isinstance(source, dict):
                continue
            normalized = str(source.get("status") or "unknown").strip().lower() or "unknown"
            provider_counts[normalized] = provider_counts.get(normalized, 0) + 1

    healthy_states = {"ok", "read_ok", "datasource_smoke_ok", "source_health_ok"}
    degraded_count = sum(
        count for state, count in provider_counts.items()
        if state not in healthy_states
    )
    return {
        "state": str(status.get("state") or "unknown"),
        "provider_count": len(provider_statuses) or len(sources),
        "provider_status_counts": provider_counts,
        "degraded_provider_count": degraded_count,
        "required_source_count": len(required_sources),
        "configured_source_count": len(sources),
        "live_ingestion_enabled": bool(status.get("live_ingestion_enabled")),
        "source_health_source": status.get("source_health_source"),
    }


# --- _persona_fleet_list_data_sources ---
def _persona_fleet_list_data_sources(data_sources: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    compact_sources: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for source in data_sources:
        if not isinstance(source, dict):
            continue
        provider_key = str(source.get("provider_key") or source.get("providerKey") or "").strip()
        provider = str(source.get("provider") or provider_key or "").strip()
        stable_key = provider_key or provider
        if not stable_key or stable_key in seen:
            continue
        seen.add(stable_key)
        compact_sources.append({
            "provider_key": provider_key or provider,
            "provider": provider or provider_key,
            "market": source.get("market"),
            "source_class": source.get("source_class") or source.get("sourceClass"),
            "status": str(source.get("status") or "unknown"),
            "order_capable_provider": bool(source.get("order_capable_provider") or source.get("orderCapableProvider")),
            "read_only": bool(source.get("read_only", source.get("readOnly", True))),
            "order_side_effects_allowed": bool(
                source.get("order_side_effects_allowed")
                or source.get("orderSideEffectsAllowed")
            ),
            "capital_side_effects_allowed": bool(
                source.get("capital_side_effects_allowed")
                or source.get("capitalSideEffectsAllowed")
            ),
        })
    return compact_sources


# --- _persona_fleet_list_research_summary ---
def _persona_fleet_list_research_summary(metadata: Dict[str, Any]) -> Dict[str, Any]:
    status = metadata.get("research_status") if isinstance(metadata.get("research_status"), dict) else {}
    refs = metadata.get("research_refs") if isinstance(metadata.get("research_refs"), list) else []
    projects = (
        metadata.get("current_research_projects")
        if isinstance(metadata.get("current_research_projects"), list)
        else []
    )
    frameworks = status.get("frameworks") if isinstance(status.get("frameworks"), list) else []
    framework = status.get("framework") or (frameworks[0] if frameworks else None)
    return {
        "stage": status.get("stage"),
        "framework": framework,
        "framework_count": len(frameworks) if frameworks else (1 if framework else 0),
        "experiment_id": status.get("experiment_id"),
        "artifact_id": status.get("artifact_id"),
        "registry_admission_status": status.get("registry_admission_status"),
        "can_deploy": bool(status.get("can_deploy")),
        "current_project_count": len(projects),
        "evidence_ref_count": len(refs),
    }


# --- _PERSONA_FLEET_RUNNING_STAGE_STATES ---
_PERSONA_FLEET_RUNNING_STAGE_STATES = {
    "paper": "paper_running",
    "canary": "canary_running",
    "live": "live_running",
}


# --- _PERSONA_FLEET_TERMINAL_OR_GOVERNED_STATES ---
_PERSONA_FLEET_TERMINAL_OR_GOVERNED_STATES = {
    "draft",
    "needs_human_approval",
    "canary_authorized_not_started",
    "rollback_required",
    "paused",
    "retired",
    "stopped",
    "failed",
}


# --- _persona_fleet_record_value ---
def _persona_fleet_record_value(record: Dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = record.get(key)
        if value not in (None, ""):
            return value
    for nested_key in ("params", "metadata"):
        nested = record.get(nested_key)
        if not isinstance(nested, dict):
            continue
        for key in keys:
            value = nested.get(key)
            if value not in (None, ""):
                return value
    return None


# --- _persona_fleet_capital_mode ---
def _persona_fleet_capital_mode(
    *,
    league_entry: Dict[str, Any],
    raw_metadata: Dict[str, Any],
    binding: Dict[str, Any],
    runtime: Dict[str, Any],
    deployment_stage: Any,
) -> str:
    for value in (
        league_entry.get("capital_mode"),
        league_entry.get("capitalMode"),
        raw_metadata.get("capital_mode"),
        raw_metadata.get("capitalMode"),
        _persona_fleet_record_value(binding, "capital_mode", "capitalMode", "allowed_deployment_scope"),
        _persona_fleet_record_value(runtime, "capital_mode", "capitalMode", "runtime_kind"),
        deployment_stage,
    ):
        normalized = str(value or "").strip().lower()
        if normalized in _PERSONA_FLEET_RUNNING_STAGE_STATES:
            return normalized
    return "none"


# --- _persona_fleet_live_capital_pool_id ---
def _persona_fleet_live_capital_pool_id(
    *,
    capital_mode: str,
    pool_id: Any,
    league_entry: Dict[str, Any],
    raw_metadata: Dict[str, Any],
    context_metadata: Dict[str, Any],
    binding: Dict[str, Any],
) -> Optional[str]:
    if capital_mode != "paper":
        clean = str(pool_id or "").strip()
        return clean or None
    for value in (
        league_entry.get("target_capital_pool_id"),
        league_entry.get("targetCapitalPoolId"),
        raw_metadata.get("target_capital_pool_id"),
        raw_metadata.get("targetCapitalPoolId"),
        context_metadata.get("target_capital_pool_id"),
        context_metadata.get("targetCapitalPoolId"),
        league_entry.get("live_capital_pool_id"),
        raw_metadata.get("live_capital_pool_id"),
        context_metadata.get("live_capital_pool_id"),
        _persona_fleet_record_value(binding, "target_capital_pool_id", "targetCapitalPoolId", "live_capital_pool_id"),
    ):
        clean = str(value or "").strip()
        if clean:
            return clean
    return None


# --- _persona_fleet_paper_ledger_id ---
def _persona_fleet_paper_ledger_id(
    *,
    persona_id: str,
    capital_mode: str,
    league_entry: Dict[str, Any],
    raw_metadata: Dict[str, Any],
    context_metadata: Dict[str, Any],
    binding: Dict[str, Any],
    runtime: Dict[str, Any],
) -> Optional[str]:
    if capital_mode != "paper":
        return None
    paper_ledger = context_metadata.get("paper_ledger") if isinstance(context_metadata.get("paper_ledger"), dict) else {}
    raw_paper_ledger = raw_metadata.get("paper_ledger") if isinstance(raw_metadata.get("paper_ledger"), dict) else {}
    for value in (
        league_entry.get("paper_ledger_id"),
        league_entry.get("paperLedgerId"),
        raw_metadata.get("paper_ledger_id"),
        raw_metadata.get("paperLedgerId"),
        context_metadata.get("paper_ledger_id"),
        context_metadata.get("paperLedgerId"),
        paper_ledger.get("id"),
        raw_paper_ledger.get("id"),
        _persona_fleet_record_value(binding, "paper_ledger_id", "paperLedgerId"),
        _persona_fleet_record_value(runtime, "paper_ledger_id", "paperLedgerId"),
    ):
        clean = str(value or "").strip()
        if clean:
            return clean
    return f"paper-ledger-{persona_id}"


# --- _persona_fleet_paper_budget ---
def _persona_fleet_paper_budget(
    *,
    league_entry: Dict[str, Any],
    raw_metadata: Dict[str, Any],
    context_metadata: Dict[str, Any],
) -> Optional[float]:
    paper_ledger = context_metadata.get("paper_ledger") if isinstance(context_metadata.get("paper_ledger"), dict) else {}
    for value in (
        league_entry.get("paper_benchmark_budget"),
        league_entry.get("paperBenchmarkBudget"),
        raw_metadata.get("paper_benchmark_budget"),
        raw_metadata.get("paperBenchmarkBudget"),
        context_metadata.get("paper_benchmark_budget"),
        context_metadata.get("paperBenchmarkBudget"),
        paper_ledger.get("benchmark_budget"),
        paper_ledger.get("benchmarkBudget"),
        raw_metadata.get("paper_budget"),
        context_metadata.get("paper_budget"),
    ):
        if value in (None, "") or isinstance(value, bool):
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return None


# --- _persona_fleet_paper_ledger ---
def _persona_fleet_paper_ledger(
    *,
    paper_ledger_id: Optional[str],
    persona_id: str,
    league_entry: Dict[str, Any],
    raw_metadata: Dict[str, Any],
    context_metadata: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    if not paper_ledger_id:
        return None
    out: Dict[str, Any] = {
        "id": paper_ledger_id,
        "mode": "paper",
        "persona_id": persona_id,
        "is_isolated": True,
        "isolated": True,
    }
    budget = _persona_fleet_paper_budget(
        league_entry=league_entry,
        raw_metadata=raw_metadata,
        context_metadata=context_metadata,
    )
    if budget is not None:
        out["benchmark_budget"] = budget
        out["benchmarkBudget"] = budget
    return out


# --- _persona_fleet_capital_binding_projection ---
def _persona_fleet_capital_binding_projection(
    *,
    persona_id: str,
    capital_mode: str,
    deployment_stage: Any,
    paper_ledger_id: Optional[str],
    live_pool_id: Optional[str],
    binding: Dict[str, Any],
    runtime: Dict[str, Any],
    league_entry: Dict[str, Any],
    raw_metadata: Dict[str, Any],
    context_metadata: Dict[str, Any],
) -> Dict[str, Any]:
    stage = str(deployment_stage or capital_mode or "none").strip().lower() or "none"
    sleeve_id = None
    if capital_mode in {"canary", "live"}:
        sleeve_id = _persona_fleet_record_value(
            league_entry, "capital_sleeve_id", "capitalSleeveId", "sleeve_id", "sleeveId"
        ) or _persona_fleet_record_value(
            raw_metadata, "capital_sleeve_id", "capitalSleeveId", "sleeve_id", "sleeveId"
        ) or _persona_fleet_record_value(
            context_metadata, "capital_sleeve_id", "capitalSleeveId", "sleeve_id", "sleeveId"
        ) or _persona_fleet_record_value(
            binding, "capital_sleeve_id", "capitalSleeveId", "sleeve_id", "sleeveId"
        ) or _persona_fleet_record_value(
            runtime, "capital_sleeve_id", "capitalSleeveId", "sleeve_id", "sleeveId"
        )
    sleeve_id = str(sleeve_id or "").strip() or None

    def optional_weight(*keys: str) -> Optional[float]:
        for record in (league_entry, binding, runtime, raw_metadata, context_metadata):
            value = _persona_fleet_record_value(record, *keys)
            if value in (None, "") or isinstance(value, bool):
                continue
            try:
                return float(value)
            except (TypeError, ValueError):
                continue
        return None

    current_weight = optional_weight("current_weight", "currentWeight", "allocation_weight", "weight")
    target_weight = optional_weight("target_weight", "targetWeight", "proposed_weight")
    raw_state = _persona_fleet_record_value(binding, "binding_state", "bindingState", "status", "validity")
    if not raw_state:
        raw_state = "isolated" if capital_mode == "paper" and paper_ledger_id else "missing"
    binding_state = str(raw_state).strip().lower() or "missing"
    if capital_mode == "paper":
        scope = "paper_ledger"
        scope_id = paper_ledger_id
    elif sleeve_id:
        scope = "canary_sleeve" if capital_mode == "canary" else "live_sleeve"
        scope_id = sleeve_id
    elif live_pool_id:
        scope = "capital_pool"
        scope_id = live_pool_id
    else:
        scope = "unbound"
        scope_id = None
    return {
        "stage": stage,
        "capital_scope": scope,
        "capital_scope_id": scope_id,
        "capital_sleeve_id": sleeve_id,
        "current_weight": current_weight,
        "target_weight": target_weight,
        "binding_state": binding_state,
        "capital_binding": {
            "persona_id": persona_id,
            "stage": stage,
            "scope": scope,
            "scope_id": scope_id,
            "paper_ledger_id": paper_ledger_id,
            "capital_pool_id": live_pool_id,
            "capital_sleeve_id": sleeve_id,
            "current_weight": current_weight,
            "target_weight": target_weight,
            "state": binding_state,
        },
    }


# --- _persona_fleet_runtime_binding_id ---
def _persona_fleet_runtime_binding_id(
    *,
    runtime_id: Any,
    runtime: Dict[str, Any],
    binding: Dict[str, Any],
    raw_metadata: Dict[str, Any],
) -> Optional[str]:
    for value in (
        runtime.get("runtime_binding_id"),
        runtime.get("binding_id"),
        raw_metadata.get("runtime_binding_id"),
        binding.get("runtime_binding_id"),
        binding.get("binding_id"),
        binding.get("id"),
        runtime_id,
    ):
        clean = str(value or "").strip()
        if clean:
            return clean
    return None


# --- _persona_fleet_runtime_status ---
def _persona_fleet_runtime_status(runtime: Dict[str, Any]) -> str:
    return str(runtime.get("state") or runtime.get("status") or "").strip().lower()


# --- _persona_fleet_optional_int ---
def _persona_fleet_optional_int(value: Any) -> Optional[int]:
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# --- _persona_fleet_lifecycle_state ---
def _persona_fleet_lifecycle_state(
    *,
    persona_status: Any,
    lifecycle_state: Any,
    capital_mode: str,
    deployment_stage: Any,
    runtime: Dict[str, Any],
    has_runtime_or_binding: bool,
) -> str:
    raw_state = str(persona_status or lifecycle_state or "unknown").strip().lower()
    normalized_lifecycle = str(lifecycle_state or "").strip().lower()
    if raw_state in _PERSONA_FLEET_RUNNING_STAGE_STATES.values():
        return raw_state
    if raw_state in _PERSONA_FLEET_TERMINAL_OR_GOVERNED_STATES:
        return raw_state
    if normalized_lifecycle in _PERSONA_FLEET_TERMINAL_OR_GOVERNED_STATES:
        return normalized_lifecycle

    runtime_status = _persona_fleet_runtime_status(runtime)
    if runtime_status in {"failed", "error"}:
        return "failed"
    if runtime_status in {"stopped", "paused"} and capital_mode == "none":
        return runtime_status

    stage = str(deployment_stage or "").strip().lower()
    for candidate in (capital_mode, stage):
        if candidate in _PERSONA_FLEET_RUNNING_STAGE_STATES:
            return _PERSONA_FLEET_RUNNING_STAGE_STATES[candidate]

    if raw_state in {"deployed", "active", "running", "ready", "paper"} and has_runtime_or_binding:
        return "paper_running"
    return raw_state or "unknown"


# --- _persona_fleet_review_projection ---
def _persona_fleet_review_projection(
    *,
    persona_id: str,
    league_entry: Dict[str, Any],
    raw_metadata: Dict[str, Any],
    binding: Dict[str, Any],
    runtime: Dict[str, Any],
    human_needed: bool,
    recommendation: Any,
) -> Dict[str, Any]:
    review_id = str(
        league_entry.get("review_id")
        or league_entry.get("reviewId")
        or league_entry.get("promotion_review_id")
        or raw_metadata.get("review_id")
        or raw_metadata.get("promotion_review_id")
        or binding.get("review_id")
        or binding.get("approval_decision_id")
        or runtime.get("review_id")
        or runtime.get("approval_decision_id")
        or ""
    ).strip()
    recommendation_text = str(recommendation or "").strip().lower()
    review_type = str(
        league_entry.get("review_type")
        or raw_metadata.get("review_type")
        or ""
    ).strip().lower()
    if not review_type and any(term in recommendation_text for term in ("promote", "canary", "live")):
        review_type = "promotion_review"
    if not review_type and human_needed:
        review_type = "human_gate_review"
    if not review_id and human_needed:
        review_id = f"readiness_blocker:persona:{persona_id}"
        review_type = review_type or "readiness_blocker"
    inbox_id = str(
        league_entry.get("inbox_id")
        or raw_metadata.get("inbox_id")
        or (f"{review_type}:{review_id}" if review_id and review_type else "")
    ).strip()
    promotion_review_id = str(
        league_entry.get("promotion_review_id")
        or raw_metadata.get("promotion_review_id")
        or (review_id if review_type == "promotion_review" else "")
    ).strip()
    status = str(
        league_entry.get("review_status")
        or raw_metadata.get("review_status")
        or ("pending" if human_needed else "none")
    ).strip().lower()
    route = "/bff/management/human-inbox"
    if inbox_id:
        route = f"/bff/management/human-inbox/{inbox_id}"
    return {
        "review_id": review_id or None,
        "review_type": review_type or None,
        "promotion_review_id": promotion_review_id or None,
        "inbox_id": inbox_id or None,
        "review_status": status,
        "review": {
            "id": review_id or None,
            "type": review_type or None,
            "status": status,
            "inbox_id": inbox_id or None,
            "route": route if review_id or human_needed else None,
            "requires_human_gate": bool(human_needed),
        },
    }


# --- _project_persona_fleet_list_row ---
def _project_persona_fleet_list_row(**kwargs: Any) -> Optional[Dict[str, Any]]:
    """Full per-row detail projection; run only for rows on the returned page."""
    return _project_persona_fleet_row_impl(detail=True, **kwargs)


def _project_persona_fleet_cohort_row(**kwargs: Any) -> Optional[Dict[str, Any]]:
    """Minimal sort/filter/summary inputs for every row in the filtered cohort."""
    return _project_persona_fleet_row_impl(detail=False, **kwargs)


def _project_persona_fleet_row_impl(
    *,
    detail: bool,
    persona: Dict[str, Any],
    league_entry: Dict[str, Any],
    binding: Dict[str, Any],
    runtime: Dict[str, Any],
    active_incidents: List[Dict[str, Any]],
    telemetry_summaries: List[Dict[str, Any]],
    context_metadata: Dict[str, Any],
    context_persona: Dict[str, Any],
    snapshot_at: str,
    evolution_decisions: Optional[Sequence[Dict[str, Any]]] = None,
    routed_strategies: Optional[int] = None,
    cohort_capture: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    persona_id = _persona_id(persona)
    if not persona_id:
        return None
    if detail and cohort_capture and "row" in cohort_capture:
        # The cohort pass already projected every shared field from these exact
        # inputs; only the detail-only fields remain to be computed.
        full = dict(cohort_capture["row"])
        for key, value in cohort_capture["detail_extras"]().items():
            if key in _PERSONA_FLEET_DETAIL_OVERRIDE_KEYS or key not in full:
                full[key] = value
        return full

    raw_metadata = persona.get("metadata") if isinstance(persona.get("metadata"), dict) else {}
    league_metrics = league_entry.get("metrics") if isinstance(league_entry.get("metrics"), dict) else {}
    performance = (
        raw_metadata.get("performance")
        if isinstance(raw_metadata.get("performance"), dict)
        else {}
    )
    telemetry_rollup = _management_telemetry_rollup(telemetry_summaries)
    telemetry_sharpe_values = [
        value
        for value in (
            _management_first_float(
                summary,
                "sharpe",
                "sharpe_ratio",
                "summary.sharpe",
                "summary.sharpe_ratio",
            )
            for summary in telemetry_summaries
        )
        if value is not None
    ]
    telemetry_trade_values = [
        value
        for value in (
            _management_first_float(summary, "total_trades", "summary.total_trades")
            for summary in telemetry_summaries
        )
        if value is not None
    ]
    telemetry_metrics = {
        "pnl": telemetry_rollup.get("total_pnl"),
        "max_drawdown": telemetry_rollup.get("max_drawdown"),
        "fill_rate": telemetry_rollup.get("average_fill_rate"),
        "total_trades": int(sum(telemetry_trade_values)) if telemetry_trade_values else None,
        "sharpe": _management_avg(telemetry_sharpe_values),
    }
    telemetry_has_performance = any(value is not None for value in telemetry_metrics.values())
    metrics = {**performance, **league_metrics}
    if telemetry_has_performance:
        for key in (
            "pnl",
            "drawdown",
            "max_drawdown",
            "fill_rate",
            "total_trades",
            "sharpe",
            "sharpe_ratio",
        ):
            metrics.pop(key, None)
        metrics.update({key: value for key, value in telemetry_metrics.items() if value is not None})
    if telemetry_has_performance:
        performance_source = "telemetry_summaries"
    elif league_metrics:
        performance_source = "persona_league"
    elif performance:
        performance_source = "persona_registry"
    else:
        performance_source = "unavailable"
    pool_id = (
        raw_metadata.get("capital_pool_id")
        or raw_metadata.get("legacy_paper_capital_pool_id")
        or binding.get("capital_pool_id")
        or league_entry.get("capital_pool_id")
        or context_metadata.get("capital_pool_id")
    )
    runtime_id = (
        raw_metadata.get("runtime_id")
        or runtime.get("runtime_id")
        or runtime.get("id")
        or league_entry.get("runtime_id")
        or context_metadata.get("runtime_id")
        or context_metadata.get("runtime_binding_id")
        or raw_metadata.get("runtime_binding_id")
    )
    deployment_stage = (
        league_entry.get("deployment_stage")
        or runtime.get("deployment_stage")
        or runtime.get("deployment_mode")
        or raw_metadata.get("deployment_stage")
        or context_metadata.get("deployment_stage")
        or "none"
    )
    capital_mode = _persona_fleet_capital_mode(
        league_entry=league_entry,
        raw_metadata=raw_metadata,
        binding=binding,
        runtime=runtime,
        deployment_stage=deployment_stage,
    )
    live_pool_id = _persona_fleet_live_capital_pool_id(
        capital_mode=capital_mode,
        pool_id=pool_id,
        league_entry=league_entry,
        raw_metadata=raw_metadata,
        context_metadata=context_metadata,
        binding=binding,
    )
    paper_ledger_id = _persona_fleet_paper_ledger_id(
        persona_id=persona_id,
        capital_mode=capital_mode,
        league_entry=league_entry,
        raw_metadata=raw_metadata,
        context_metadata=context_metadata,
        binding=binding,
        runtime=runtime,
    )
    paper_ledger = None if not detail else _persona_fleet_paper_ledger(
        paper_ledger_id=paper_ledger_id,
        persona_id=persona_id,
        league_entry=league_entry,
        raw_metadata=raw_metadata,
        context_metadata=context_metadata,
    )
    market_scope = list(league_entry.get("market_scope") or context_metadata.get("market_scope") or [])
    risk_flags = list(league_entry.get("risk_flags") or context_metadata.get("risk_flags") or [])
    lifecycle_state = str(persona.get("lifecycle_state") or persona.get("status") or "unknown")
    league_health = _persona_health_status(
        lifecycle_state=lifecycle_state,
        league_entry=league_entry,
        risk_flags=risk_flags,
    )
    operational_health = _project_persona_fleet_health(
        persona=persona,
        runtime_bindings=[runtime] if runtime else [],
        telemetry_summaries=telemetry_summaries,
        active_incidents=active_incidents,
    )
    health = _persona_fleet_worst_health(league_health, operational_health.get("status"))
    governance_required = bool(
        league_entry.get("governance_required")
        if "governance_required" in league_entry
        else context_metadata.get("governance_required", True)
    )
    recommendation = (
        league_entry.get("recommendation")
        or context_metadata.get("recommended_governance_action")
        or ""
    )
    human_needed = governance_required and str(recommendation).strip().lower() not in {
        "",
        "none",
        "no_change",
    }
    persona_status = str(
        raw_metadata.get("persona_status")
        or league_entry.get("status")
        or persona.get("status")
        or lifecycle_state
    )
    runtime_binding_id = _persona_fleet_runtime_binding_id(
        runtime_id=runtime_id,
        runtime=runtime,
        binding=binding,
        raw_metadata=raw_metadata,
    )
    # A terminal, frozen or suspended Persona owner record outranks
    # runtime/capital stage hints.
    persona_record_state = _persona_record_projected_state(persona)
    normalized_state = (
        persona_record_state
        if persona_record_state in _PERSONA_NON_RUNNING_PROJECTED_STATES
        else _persona_fleet_lifecycle_state(
            persona_status=persona_status,
            lifecycle_state=lifecycle_state,
            capital_mode=capital_mode,
            deployment_stage=deployment_stage,
            runtime=runtime,
            has_runtime_or_binding=bool(runtime or binding or pool_id),
        )
    )
    review_projection = (
        {"review_id": None, "review_type": None, "promotion_review_id": None,
         "inbox_id": None, "review_status": None, "review": None}
        if not detail
        else _persona_fleet_review_projection(
        persona_id=persona_id,
        league_entry=league_entry,
        raw_metadata=raw_metadata,
        binding=binding,
        runtime=runtime,
        human_needed=human_needed,
        recommendation=recommendation,
    ))
    updated_at = (
        league_entry.get("updated_at")
        or persona.get("updated_at")
        or persona.get("last_active_at")
        or snapshot_at
    )
    ooda_stage = league_entry.get("ooda_stage") or context_metadata.get("ooda_stage")
    score = min(
        _as_float(league_entry.get("league_score") or context_metadata.get("league_score"), 75.0),
        _as_float(operational_health.get("score"), 100.0),
    )
    league_rank = _persona_fleet_optional_int(
        league_entry.get("league_rank")
        or league_entry.get("rank")
        or context_metadata.get("league_rank")
    )
    league_score = _as_float(league_entry.get("league_score") or context_metadata.get("league_score"), score)
    routed = (
        _routed_strategies_for_persona(persona_id)
        if routed_strategies is None
        else int(routed_strategies)
    )
    drill_target = runtime_id or persona_id
    data_source_status = (
        context_metadata.get("data_source_status")
        if isinstance(context_metadata.get("data_source_status"), dict)
        else {}
    )
    data_sources = (
        context_metadata.get("data_sources")
        if isinstance(context_metadata.get("data_sources"), list)
        else []
    )
    required_data_sources = (
        persona.get("required_data_sources")
        if isinstance(persona.get("required_data_sources"), list)
        else []
    )
    if not required_data_sources and isinstance(context_persona.get("required_data_sources"), list):
        required_data_sources = context_persona.get("required_data_sources") or []
    if normalized_state != "retired":
        data_source_status, data_sources, source_health_bindings = _overlay_source_health_truth(
            data_source_status,
            data_sources,
            required_data_sources=required_data_sources,
            thin=not detail,
        )
    data_source_refs = (
        context_metadata.get("data_source_refs")
        if isinstance(context_metadata.get("data_source_refs"), list)
        else []
    )
    research_status = (
        context_metadata.get("research_status")
        if isinstance(context_metadata.get("research_status"), dict)
        else {}
    )
    research_refs = (
        context_metadata.get("research_refs")
        if isinstance(context_metadata.get("research_refs"), list)
        else []
    )
    current_research_projects = (
        context_metadata.get("current_research_projects")
        if isinstance(context_metadata.get("current_research_projects"), list)
        else []
    )
    row_context_metadata = {
        **context_metadata,
        "data_source_status": data_source_status,
        "data_sources": data_sources,
        "data_source_refs": data_source_refs,
        "research_status": research_status,
        "research_refs": research_refs,
        "current_research_projects": current_research_projects,
    }

    artifact_ids = set()
    if runtime:
        art_id = str(runtime.get("artifact_id") or "").strip()
        if art_id:
            artifact_ids.add(art_id)

    incident_ids = {
        str(incident.get("incident_id") or incident.get("id") or "").strip()
        for incident in active_incidents
        if str(incident.get("incident_id") or incident.get("id") or "").strip()
    }

    mutation_projection = {} if not detail else _persona_fleet_mutation_projection(
        persona_id=persona_id,
        updated_at=updated_at,
        evolution_decisions=(
            evolution_decisions
            if evolution_decisions is not None
            else list(_get_active_read_store().list_evolution_decisions() or [])
        ),
        artifact_ids=artifact_ids,
        incident_ids=incident_ids,
    )
    capital_binding_projection = {} if not detail else _persona_fleet_capital_binding_projection(
        persona_id=persona_id,
        capital_mode=capital_mode,
        deployment_stage=deployment_stage,
        paper_ledger_id=paper_ledger_id,
        live_pool_id=live_pool_id,
        binding=binding,
        runtime=runtime,
        league_entry=league_entry,
        raw_metadata=raw_metadata,
        context_metadata=context_metadata,
    )
    performance_total_trades = _management_as_float(metrics.get("total_trades"))

    row = {
        "id": persona_id,
        "persona_id": persona_id,
        **mutation_projection,
        "name": persona.get("name") or persona_id,
        "owner": raw_metadata.get("owner") or raw_metadata.get("owner_id") or persona.get("owner") or "pathreon-management",
        "mode": deployment_stage,
        "status": health,
        "health": health,
        "score": score,
        "ooda": _management_fleet_ooda_label(ooda_stage),
        "autonomy": _management_fleet_autonomy(
            deployment_stage=deployment_stage,
            governance_required=governance_required,
            human_needed=human_needed,
        ),
        "perf_delta": _trading_performance_delta(),
        "perfDelta": _trading_performance_delta(),
        "has_trading_telemetry": telemetry_has_performance,
        "hasTradingTelemetry": telemetry_has_performance,
        "is_market_persona_default": bool(raw_metadata.get("is_market_persona_default") or raw_metadata.get("seed_row")),
        "isMarketPersonaDefault": bool(raw_metadata.get("is_market_persona_default") or raw_metadata.get("seed_row")),
        "seed_row": bool(raw_metadata.get("seed_row")),
        "seedRow": bool(raw_metadata.get("seed_row")),
        "human_needed": human_needed,
        "last_mutation": str(updated_at)[:10],
        "state": normalized_state,
        "current_work": context_metadata.get("current_work"),
        "routed_strategies": routed,
        "open_findings": len(risk_flags) + int(metrics.get("violation_count") or 0) + len(active_incidents),
        "market_scope": market_scope,
        "asset_classes": list(context_metadata.get("asset_classes") or []),
        "capital_mode": capital_mode,
        **capital_binding_projection,
        "paper_ledger_id": paper_ledger_id,
        "paperLedgerId": paper_ledger_id,
        "paper_ledger": paper_ledger,
        "paperLedger": paper_ledger,
        "legacy_paper_capital_pool_id": pool_id if capital_mode == "paper" else None,
        "legacyPaperCapitalPoolId": pool_id if capital_mode == "paper" else None,
        "capital_pool_id": live_pool_id,
        "capitalPoolId": live_pool_id,
        "capital_pool": (
            {
                "id": live_pool_id,
                "mode": capital_mode,
                "live_capital_enabled": capital_mode == "live",
            }
            if live_pool_id
            else None
        ),
        "capitalPool": (
            {
                "id": live_pool_id,
                "mode": capital_mode,
                "liveCapitalEnabled": capital_mode == "live",
            }
            if live_pool_id
            else None
        ),
        "runtime_id": runtime_id,
        "runtime_binding_id": runtime_binding_id,
        "runtime_binding": {
            "id": runtime_binding_id,
            "runtime_id": runtime_id,
            "state": _persona_fleet_runtime_status(runtime) or None,
            "deployment_stage": deployment_stage,
            "capital_mode": capital_mode,
            "health": operational_health.get("status"),
        },
        "deployment_stage": deployment_stage,
        "ooda_stage": ooda_stage,
        "recommendation": recommendation,
        "governance_required": governance_required,
        "review_id": review_projection["review_id"],
        "review_type": review_projection["review_type"],
        "promotion_review_id": review_projection["promotion_review_id"],
        "inbox_id": review_projection["inbox_id"],
        "review_status": review_projection["review_status"],
        "review": review_projection["review"],
        "league_rank": league_rank,
        "league_score": league_score,
        "rank": {
            "league_rank": league_rank,
            "league_score": league_score,
            "basis": "persona_league",
        },
        "runtime_health": operational_health,
        "data_source_summary": _persona_fleet_list_data_source_summary(
            metadata=row_context_metadata,
            persona=persona,
            context_persona=context_persona,
        ),
        "data_sources": _persona_fleet_list_data_sources(data_sources),
        "research_summary": _persona_fleet_list_research_summary(row_context_metadata),
        "performance_summary": {
            "pnl": _management_as_float(metrics.get("pnl")),
            "sharpe": _management_as_float(metrics.get("sharpe")),
            "max_drawdown": _management_as_float(metrics.get("max_drawdown")),
            "violation_count": int(metrics.get("violation_count") or 0),
            "total_trades": (
                int(performance_total_trades)
                if performance_total_trades is not None
                else None
            ),
            "source": performance_source,
            "telemetry_runtime_count": telemetry_rollup.get("runtime_count", 0),
            "latest_telemetry_at": telemetry_rollup.get("latest_collected_at"),
        },
        "risk_flag_count": len(risk_flags),
        "active_incident_count": len(active_incidents),
        "updated_at": updated_at,
        "links": {
            "detail": f"/personas/{persona_id}",
            "runtime": f"/management/runtimes/{runtime_id}" if runtime_id else None,
            "source_health": f"/bff/v5/execution/persona-health?persona_id={persona_id}",
        },
        "drill_down": {
            "kind": "runtime" if runtime_id else "persona",
            "href": f"/management/runtimes/{drill_target}" if runtime_id else f"/personas/{persona_id}",
            "runtime_id": runtime_id,
            "persona_id": persona_id,
        },
    }
    if cohort_capture is not None and not detail:
        def detail_extras() -> Dict[str, Any]:
            review = _persona_fleet_review_projection(
                persona_id=persona_id,
                league_entry=league_entry,
                raw_metadata=raw_metadata,
                binding=binding,
                runtime=runtime,
                human_needed=human_needed,
                recommendation=recommendation,
            )
            ledger = _persona_fleet_paper_ledger(
                paper_ledger_id=paper_ledger_id,
                persona_id=persona_id,
                league_entry=league_entry,
                raw_metadata=raw_metadata,
                context_metadata=context_metadata,
            )
            return {
                **_persona_fleet_mutation_projection(
                    persona_id=persona_id,
                    updated_at=updated_at,
                    evolution_decisions=(
                        evolution_decisions
                        if evolution_decisions is not None
                        else list(_get_active_read_store().list_evolution_decisions() or [])
                    ),
                    artifact_ids=artifact_ids,
                    incident_ids=incident_ids,
                ),
                **_persona_fleet_capital_binding_projection(
                    persona_id=persona_id,
                    capital_mode=capital_mode,
                    deployment_stage=deployment_stage,
                    paper_ledger_id=paper_ledger_id,
                    live_pool_id=live_pool_id,
                    binding=binding,
                    runtime=runtime,
                    league_entry=league_entry,
                    raw_metadata=raw_metadata,
                    context_metadata=context_metadata,
                ),
                "paper_ledger": ledger,
                "paperLedger": ledger,
                "review_id": review["review_id"],
                "review_type": review["review_type"],
                "promotion_review_id": review["promotion_review_id"],
                "inbox_id": review["inbox_id"],
                "review_status": review["review_status"],
                "review": review["review"],
            }

        cohort_capture["row"] = dict(row)
        cohort_capture["detail_extras"] = detail_extras
    return row


_PERSONA_FLEET_DETAIL_OVERRIDE_KEYS = frozenset(
    {
        "paper_ledger", "paperLedger", "review_id", "review_type",
        "promotion_review_id", "inbox_id", "review_status", "review",
    }
)


def _persona_fleet_strip_trading_facts(row: Dict[str, Any]) -> None:
    """Advisory assistants have no trading runtime, rank, ledger or health.

    Their paper ceiling is an authority ceiling only; nothing here is
    fabricated, the trading facts are explicitly absent.
    """
    for key in (
        "league_rank", "leagueRank", "league_score", "leagueScore", "rank",
        "paper_ledger_id", "paperLedgerId", "paper_ledger", "paperLedger",
        "legacy_paper_capital_pool_id", "legacyPaperCapitalPoolId",
        "deployment_stage", "capital_mode", "runtime_health",
        "stage", "mode", "capital_scope", "capital_scope_id", "capital_sleeve_id",
        "current_weight", "target_weight", "binding_state", "capital_binding",
        "runtime_binding", "capital_pool_id", "capitalPoolId", "capital_pool",
        "capitalPool", "runtime_id", "runtime_binding_id",
    ):
        if key in row:
            row[key] = None
    row["state"] = "advisory"
    row["status"] = "not_applicable"
    row["health"] = "not_applicable"
    row["score"] = None
    row["human_needed"] = False
    row["governance_required"] = False


def _persona_fleet_record_visible_to(record: Dict[str, Any], viewer_user_id: Optional[str]) -> bool:
    """User-private records are visible only to their owning Agora user."""
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}

    def _val(*keys: str) -> str:
        for source in (metadata, record):
            for key in keys:
                value = source.get(key)
                if value not in (None, ""):
                    return str(value).strip().lower()
        return ""

    if _val("owner_scope", "ownerScope") != "user_private" and _val("visibility_scope", "visibilityScope") != "private":
        return True
    owner = str(
        metadata.get("agora_user_id") or metadata.get("agoraUserId")
        or record.get("agora_user_id") or ""
    ).strip()
    return bool(owner) and owner == str(viewer_user_id or "").strip()


# --- _persona_fleet_submit_post_rank_reads ---
def _persona_fleet_submit_post_rank_reads(
    futures: List[Any], tenant_id: Optional[str], snapshot_at: str
) -> None:
    """Start the reads that must follow the Paper rank snapshot, together.

    Called once the league's rank-snapshot reads (records and league) are done. The directory snapshot,
    the league-with-market-defaults read and the capital-pool read are
    independent owner reads that previously ran back to back on the request
    thread after the directory; they now overlap and the sequential code finds
    the value (or cached failure) in the request cache.
    """
    futures.append(
        submit_owner_read(
            _PERSONA_FLEET_READ_EXECUTOR,
            lambda: _get_persona_directory_snapshot(
                tenant_id, snapshot_at=snapshot_at, reuse_request_read=True
            ),
        )
    )
    for read, key in (
        (_fleet_persona_league_with_defaults, "persona_fleet_league_defaults"),
        (_fleet_capital_pools_with_defaults, "persona_fleet_capital_pools_defaults"),
    ):
        future = submit_owner_read(_PERSONA_FLEET_READ_EXECUTOR, read, warm_key=key)
        if future is not None:
            futures.append(future)


# --- _persona_fleet_shared_payload ---
# Single-flight + short memo for the whole persona-fleet response (slim list plus
# per-row persona_cycle_health), same pattern as _pm12_persona_league_rows_shared.
# Reuse window is measured from computation start (hard ceiling 30s); failures
# are never stored; compatibility callers receive independent JSON clones,
# while the HTTP encoder explicitly borrows without mutating. A reused payload
# keeps the snapshot_at of when it was actually computed.
_PERSONA_FLEET_REUSE_SECONDS = 10.0  # hard ceiling: 30s
_PERSONA_FLEET_WAIT_SECONDS = 30.0
_persona_fleet_snapshots = ReadSnapshots(entries=32, bytes_limit=8 * 1024 * 1024)


def _persona_fleet_shared_cache_clear() -> None:
    _persona_fleet_snapshots.clear()


def _persona_fleet_shared_payload(
    *,
    tenant_id: str,
    state: Optional[str],
    health: Optional[str],
    deployment_stage: Optional[str],
    market_scope: Optional[str],
    q: Optional[str],
    page_token: Optional[str],
    page_size: int,
    purpose: Optional[str],
    data_scope: Optional[str],
    archived: Optional[str],
    viewer_user_id: Optional[str],
    read_cycle_health: Callable[[str, List[str]], Dict[str, Any]],
    now: Callable[[], str] = utc_now,
    slim_payload: Optional[Callable[..., Dict[str, Any]]] = None,
    borrow: bool = False,
) -> Dict[str, Any]:
    import weakref

    def compute() -> Dict[str, Any]:
        result = (slim_payload or _persona_fleet_slim_list_payload)(
            tenant_id=tenant_id,
            snapshot_at=now(),
            state=state,
            health=health,
            deployment_stage=deployment_stage,
            market_scope=market_scope,
            q=q,
            page_token=page_token,
            page_size=page_size,
            purpose=purpose,
            data_scope=data_scope,
            archived=archived,
            viewer_user_id=viewer_user_id,
        )
        items = result["data"]["items"]
        ids = [str(row.get("persona_id") or row.get("id")) for row in items]
        health_by_persona = read_cycle_health(tenant_id, ids)
        for row, pid in zip(items, ids):
            row["persona_cycle_health"] = health_by_persona[pid]
        return result

    store = _get_active_read_store()
    try:
        store_ref = weakref.ref(store)
        hash(store_ref)
    except TypeError:
        return compute()
    key = (
        store_ref,
        id(_persona_provisioning_store()),
        str(tenant_id or "").strip(),
        selected_tenant.get(), hashlib.sha256((owner_authorization.get() or "").encode()).digest(),
        state, health, deployment_stage, market_scope, q, purpose, data_scope,
        archived, page_token, page_size, viewer_user_id,
    )
    _persona_fleet_snapshots.ttl = min(_PERSONA_FLEET_REUSE_SECONDS, 30.0)
    value = _persona_fleet_snapshots.read(key, compute)
    return value if borrow else _clone_json_value(value)


# --- _persona_fleet_slim_list_payload ---
@request_read_scope()
def _persona_fleet_slim_list_payload(
    *,
    snapshot_at: str,
    tenant_id: Optional[str] = None,
    state: Optional[str],
    health: Optional[str],
    deployment_stage: Optional[str],
    market_scope: Optional[str],
    q: Optional[str],
    page_token: Optional[str],
    page_size: int,
    purpose: Optional[str] = None,
    data_scope: Optional[str] = None,
    archived: Optional[str] = None,
    viewer_user_id: Optional[str] = None,
) -> Dict[str, Any]:
    purpose_filter = _fleet_cls.normalize_filter(purpose, _fleet_cls.PURPOSE_FILTERS, "all", "purpose")
    data_scope_filter = _fleet_cls.normalize_filter(data_scope, _fleet_cls.DATA_SCOPE_FILTERS, "all", "data_scope")
    archived_filter = _fleet_cls.normalize_filter(archived, _fleet_cls.ARCHIVED_FILTERS, "include", "archived")
    # Capture the Paper ranking projection before the broader Fleet reads. The
    # quarterly endpoint uses this same read path; doing it first prevents a
    # later degraded persona-service read from silently restoring league rank.
    quarter_window = _pm12_quarter_window(None, snapshot_at)
    prefetch_futures = _persona_fleet_prefetch_independent_reads(tenant_id)
    directory_future: List[Any] = []
    # The league's persona read runs first (rank snapshot precedes broader
    # reads); the directory read then overlaps the league's wait on the
    # in-flight Registry count instead of following it.
    use_trading_scope_league = (
        _pm12_borrowed_league_rows is _DEFAULT_PM12_BORROWED_LEAGUE_ROWS
        and _pm12_persona_league_rows_shared is _DEFAULT_PM12_PERSONA_LEAGUE_ROWS_SHARED
        and _pm12_persona_league_rows is _DEFAULT_PM12_PERSONA_LEAGUE_ROWS
    )
    try:
        league_rows = (
            _pm12_borrowed_league_rows(tenant_id=tenant_id, trading_scope_only=True)
            if use_trading_scope_league
            else _pm12_borrowed_league_rows(tenant_id=tenant_id)
        )
        _persona_fleet_submit_post_rank_reads(directory_future, tenant_id, snapshot_at)
        directory = directory_future[0].result()
    except Exception:
        if prefetch_futures or directory_future:
            wait([*prefetch_futures, *directory_future], timeout=2.0)
        raise
    telemetry_cache: Dict[str, Optional[Dict[str, Any]]] = {}
    telemetry_by_runtime: Dict[str, List[Dict[str, Any]]] = {}
    telemetry_list_loaded = False
    try:
        for telemetry in _fleet_telemetry_summaries() or []:
            if not isinstance(telemetry, dict):
                continue
            runtime_id = _management_record_id(
                telemetry,
                "runtime_id",
                "runtimeId",
                "execution_runtime_id",
                "id",
            )
            if runtime_id:
                telemetry_cache[runtime_id] = telemetry
                telemetry_by_runtime.setdefault(runtime_id, []).append(telemetry)
        telemetry_list_loaded = True
    except Exception:
        telemetry_cache = {}
        telemetry_by_runtime = {}
    paper_rankings = {
        str(item.get("persona_id") or item.get("id") or "").strip(): item
        for item in _pm12_quarterly_items_shared(
            league_rows if use_trading_scope_league else _pm12_trading_scope_rows(league_rows),
            quarter_window=quarter_window,
            telemetry_cache=telemetry_cache,
        )
        if str(item.get("persona_id") or item.get("id") or "").strip()
    }
    # Enforce the user-private owner policy before rows or population counts.
    visible_records = {
        pid: raw
        for pid, raw in directory.records_by_id.items()
        if _persona_fleet_record_visible_to(raw, viewer_user_id)
    }
    personas = list(visible_records.values())
    canonical_total = len(visible_records)
    catalog_default_total = len(directory.catalog_defaults_by_id)
    classifications = {
        pid: _fleet_cls.persona_classification(raw)
        for pid, raw in visible_records.items()
    }
    for pid, raw in directory.catalog_defaults_by_id.items():
        classifications.setdefault(pid, _fleet_cls.persona_classification(raw, catalog_default=True))
    # Identity/role/provenance/lifecycle filters run before any per-row
    # projection so archived history and out-of-scope rows never pay for it.
    # Population counts describe the whole authorized tenant population.
    population_counts = {
        "by_purpose": {},
        "by_data_scope": {},
        "archived": 0,
        "active": 0,
    }
    scoped_personas: List[Dict[str, Any]] = []
    for persona in personas:
        pid = _persona_id(persona)
        cls = classifications.get(pid) or _fleet_cls.persona_classification(persona)
        is_archived = _persona_record_projected_state(persona) == "retired"
        population_counts["archived" if is_archived else "active"] += 1
        by_p = population_counts["by_purpose"]
        by_p[cls["persona_purpose"]] = by_p.get(cls["persona_purpose"], 0) + 1
        by_d = population_counts["by_data_scope"]
        by_d[cls["data_scope"]] = by_d.get(cls["data_scope"], 0) + 1
        if archived_filter == "exclude" and is_archived:
            continue
        if archived_filter == "only" and not is_archived:
            continue
        if not _fleet_cls.matches_scope(cls, purpose=purpose_filter, data_scope=data_scope_filter):
            continue
        scoped_personas.append(persona)
    all_personas = personas
    personas = scoped_personas
    try:
        routed_strategy_counts = (
            (_routed_strategy_counts_by_persona() if personas else {})
            if use_trading_scope_league
            else (
                {
                    str(r.get("persona_id") or r.get("id") or "").strip(): int(r.get("routed_strategy_count") or 0)
                    for r in league_rows
                    if str(r.get("persona_id") or r.get("id") or "").strip()
                }
                if league_rows
                else (_routed_strategy_counts_by_persona() if personas else {})
            )
        )
        league = _fleet_persona_league_with_defaults()
        bindings = _fleet_capital_bindings(include_market_persona_defaults=True)
        runtimes = _fleet_runtime_bindings(include_market_persona_defaults=True)
        pools = _fleet_capital_pools_with_defaults()
        incidents = _fleet_incidents()
        evolution_decisions = _fleet_evolution_decisions()
        context_defaults = _persona_fleet_context_defaults_by_market(all_personas)
    finally:
        if prefetch_futures or directory_future:
            wait([*prefetch_futures, *directory_future], timeout=2.0)

    league_by_persona = {
        str(item.get("persona_id") or item.get("id") or ""): item
        for item in league
    }
    bindings_by_persona: Dict[str, List[Dict[str, Any]]] = {}
    for binding in bindings:
        persona_id = str(binding.get("persona_id") or "").strip()
        if persona_id:
            bindings_by_persona.setdefault(persona_id, []).append(binding)
    runtime_by_pool = _index_preferred_runtime_bindings_by_pool(runtimes)
    retired_binding_ids_by_runtime: Dict[str, Set[str]] = {}
    retired_capital_binding_ids_by_runtime: Dict[str, Set[str]] = {}
    retired_runtime_ids_by_all: Set[str] = set()
    active_runtime_ids_by_all: Set[str] = set()
    for rt in runtimes:
        if not isinstance(rt, dict):
            continue
        rt_id = str(rt.get("runtime_id") or "").strip()
        if not _persona_fleet_runtime_is_retired_or_terminal(rt):
            if rt_id:
                active_runtime_ids_by_all.add(rt_id)
            continue
        if rt_id:
            retired_runtime_ids_by_all.add(rt_id)
            retired_binding_ids_by_runtime.setdefault(rt_id, set()).update(
                _persona_fleet_runtime_binding_ids(rt)
            )
            retired_capital_binding_ids_by_runtime.setdefault(rt_id, set()).update(
                _persona_fleet_runtime_capital_binding_ids(rt)
            )
    retired_only_runtime_ids_all = retired_runtime_ids_by_all - active_runtime_ids_by_all
    retired_capital_binding_ids_all: Set[str] = set()
    for cb in bindings:
        if isinstance(cb, dict) and _persona_fleet_capital_binding_is_retired_or_revoked(cb):
            retired_capital_binding_ids_all.update(_persona_fleet_capital_binding_ids(cb))
    runtime_by_persona = {
        str(runtime.get("persona_id") or ""): runtime
        for runtime in runtimes
        if str(runtime.get("persona_id") or "").strip()
    }
    runtime_by_runtime_id = {
        str(runtime.get("runtime_id") or "").strip(): runtime
        for runtime in runtimes
        if str(runtime.get("runtime_id") or "").strip()
    }
    runtime_by_binding = {
        candidate: runtime
        for runtime in runtimes
        for candidate in (
            str(runtime.get("binding_id") or "").strip(),
            str(runtime.get("runtime_binding_id") or "").strip(),
            str(runtime.get("persona_capital_binding_id") or "").strip(),
            str(runtime.get("id") or "").strip(),
        )
        if candidate
    }

    cb_persona_by_id = _persona_fleet_capital_binding_owners(bindings)
    cb_pool_by_id = _persona_fleet_capital_binding_pools(bindings)
    (
        runtimes_by_owner,
        runtimes_by_unresolved_cb,
        unowned_runtimes_by_pool,
        owned_pool_claimants,
    ) = _index_runtime_bindings_by_owner_and_pool(
        runtimes, cb_persona_by_id, cb_pool_by_id
    )
    pool_claimants = _persona_fleet_pool_claimants(
        personas=all_personas,
        bindings=bindings,
        bindings_by_persona=bindings_by_persona,
        league_by_persona=league_by_persona,
        owned_pool_claimants=owned_pool_claimants,
        context_defaults=context_defaults,
    )

    def finalize_row(row: Dict[str, Any], persona_id: str, is_retired_persona: bool, persona: Dict[str, Any]) -> None:
        cls = classifications.get(persona_id) or _fleet_cls.persona_classification(persona)
        row.update(
            {
                "persona_purpose": cls["persona_purpose"],
                "data_scope": cls["data_scope"],
                "classification_source": cls["classification_source"],
                "classification_confirmed": cls["classification_confirmed"],
                "archived": is_retired_persona,
            }
        )
        if cls["persona_purpose"] == _fleet_cls.PURPOSE_ADVISORY:
            _persona_fleet_strip_trading_facts(row)
        elif row.get("capital_mode") == "paper":
            paper_ranking = paper_rankings.get(persona_id)
            if paper_ranking:
                paper_rank = _persona_fleet_optional_int(paper_ranking.get("rank"))
                paper_score = _management_number(
                    paper_ranking.get("score") or paper_ranking.get("overall_score")
                )
                row["league_rank"] = paper_rank
                row["leagueRank"] = paper_rank
                row["league_score"] = paper_score
                row["leagueScore"] = paper_score
                row["rank"] = {
                    "league_rank": paper_rank,
                    "league_score": paper_score,
                    "basis": "quarterly_ranking",
                    "period": "quarter",
                    "quarter": quarter_window["quarter"],
                }

    rows: List[Dict[str, Any]] = []
    detail_inputs: Dict[str, Dict[str, Any]] = {}

    def build_cohort_row(persona: Dict[str, Any], *, keep_detail: bool = True) -> Optional[Dict[str, Any]]:
        persona_id = _persona_id(persona)
        if not persona_id:
            return None
        raw_metadata = persona.get("metadata") if isinstance(persona.get("metadata"), dict) else {}
        context_metadata, context_persona = _persona_fleet_context_overlay(
            persona,
            raw_metadata,
            context_defaults,
        )
        is_default = persona_id in ("persona-us-equity", "persona-tw-equity", "persona-crypto")
        if not is_default:
            keys_to_strip = {
                "runtime_id", "runtime_binding_id", "legacy_paper_capital_pool_id", "capital_pool_id", "deployment_stage",
                "target_capital_pool_id", "targetCapitalPoolId", "live_capital_pool_id",
                "paper_ledger_id", "paperLedgerId", "paper_ledger", "paper_benchmark_budget", "paperBenchmarkBudget", "paper_budget",
                "league_rank", "rank", "league_score",
                "review_id", "review_type", "review", "inbox_id", "recommendation", "recommended_governance_action",
                "ooda_stage", "ooda_status", "ooda",
                "risk_flags", "risk_level", "violation_count", "risk",
                "current_work",
                "performance", "metrics", "pnl", "sharpe", "sortino", "max_drawdown", "win_rate", "trading_cost_bps", "stability_score", "human_interventions", "training_improvement_pct"
            }
            context_metadata = {k: v for k, v in context_metadata.items() if k not in keys_to_strip}
        league_entry = league_by_persona.get(persona_id, {})
        binding = _persona_fleet_first_binding_from_index(persona_id, bindings_by_persona)
        pool_id = (
            raw_metadata.get("capital_pool_id")
            or raw_metadata.get("legacy_paper_capital_pool_id")
            or binding.get("capital_pool_id")
            or league_entry.get("capital_pool_id")
            or context_metadata.get("capital_pool_id")
        )
        declared_runtime_id = str(raw_metadata.get("runtime_id") or "").strip()
        declared_runtime_binding_id = str(raw_metadata.get("runtime_binding_id") or "").strip()

        # Resolve all bindings for the persona to match runtimes
        p_bindings = bindings_by_persona.get(persona_id, [])
        p_binding_keys = _persona_fleet_binding_keys(
            p_bindings, binding, raw_metadata, league_entry
        )

        # Resolve ownership before ranking so another persona's binding (or an
        # ambiguous unowned binding on a shared pool) never shadows this
        # persona's binding or leaks into runtime_ids/telemetry.
        all_candidate_runtimes = _persona_fleet_pool_scoped_runtime_candidates(
            persona_id=persona_id,
            pool_id=pool_id,
            p_binding_keys=p_binding_keys,
            runtimes_by_owner=runtimes_by_owner,
            runtimes_by_unresolved_cb=runtimes_by_unresolved_cb,
            unowned_runtimes_by_pool=unowned_runtimes_by_pool,
            pool_claimants=pool_claimants,
            cb_pool_by_id=cb_pool_by_id,
        )
        persona_runtimes = _dedup_persona_candidate_runtime_bindings(all_candidate_runtimes)
        row_retired_binding_ids: Set[str] = set()
        row_retired_capital_binding_ids: Set[str] = set()
        for rt in all_candidate_runtimes:
            if isinstance(rt, dict) and _persona_fleet_runtime_is_retired_or_terminal(rt):
                row_retired_binding_ids.update(_persona_fleet_runtime_binding_ids(rt))
                row_retired_capital_binding_ids.update(
                    _persona_fleet_runtime_capital_binding_ids(rt)
                )
        runtime = _select_preferred_runtime_binding(persona_runtimes) or {}

        binding_ids = {
            str(b.get("id") or b.get("binding_id") or "").strip()
            for b in p_bindings
        }
        if binding:
            binding_ids.add(str(binding.get("id") or binding.get("binding_id") or "").strip())
        binding_ids.discard("")

        capital_pool_ids = {str(pool_id or "").strip()}
        capital_pool_ids.discard("")

        non_terminal_runtimes = [
            rt for rt in persona_runtimes if not _persona_fleet_runtime_is_retired_or_terminal(rt)
        ]
        effective_runtimes = non_terminal_runtimes or persona_runtimes
        runtime_ids = set()
        effective_binding_ids_by_runtime: Dict[str, Set[str]] = {}
        effective_capital_binding_ids_by_runtime: Dict[str, Set[str]] = {}
        effective_pool_ids_by_runtime: Dict[str, Set[str]] = {}
        for rt in effective_runtimes:
            val = str(rt.get("runtime_id") or "").strip()
            if val:
                runtime_ids.add(val)
                effective_binding_ids_by_runtime.setdefault(val, set()).update(
                    _persona_fleet_runtime_binding_ids(rt)
                )
                effective_capital_binding_ids_by_runtime.setdefault(val, set()).update(
                    _persona_fleet_runtime_capital_binding_ids(rt)
                )
                rt_pool = _persona_fleet_runtime_pool_id(rt, cb_pool_by_id)
                if rt_pool:
                    effective_pool_ids_by_runtime.setdefault(val, set()).add(rt_pool)
        if runtime:
            val = str(runtime.get("runtime_id") or "").strip()
            if val:
                runtime_ids.add(val)
                effective_binding_ids_by_runtime.setdefault(val, set()).update(
                    _persona_fleet_runtime_binding_ids(runtime)
                )
                effective_capital_binding_ids_by_runtime.setdefault(val, set()).update(
                    _persona_fleet_runtime_capital_binding_ids(runtime)
                )
                rt_pool = _persona_fleet_runtime_pool_id(runtime, cb_pool_by_id)
                if rt_pool:
                    effective_pool_ids_by_runtime.setdefault(val, set()).add(rt_pool)
        active_persona_cbids = _persona_fleet_active_persona_capital_binding_ids(
            p_bindings, pool_id
        )
        row_retired_runtime_ids = _persona_fleet_retired_runtime_ids(
            persona_id=persona_id,
            p_binding_keys=p_binding_keys,
            all_candidate_runtimes=all_candidate_runtimes,
            effective_runtime_ids=runtime_ids,
            runtimes_by_owner=runtimes_by_owner,
            runtimes_by_unresolved_cb=runtimes_by_unresolved_cb,
            retired_only_runtime_ids_all=retired_only_runtime_ids_all,
        )
        is_retired_persona = _persona_record_projected_state(persona) == "retired"
        active_incidents = (
            []
            if is_retired_persona
            else _persona_fleet_active_incidents_for_row(
                incidents=incidents,
                persona_id=persona_id,
                binding_ids=binding_ids,
                capital_pool_ids=capital_pool_ids,
                runtime_ids=runtime_ids,
            )
        )
        telemetry_summaries = []
        for runtime_id in ([] if is_retired_persona else sorted(runtime_ids)):
            if runtime_id not in telemetry_by_runtime and not telemetry_list_loaded:
                fetched = _get_active_read_store().get_telemetry_summary(runtime_id)
                telemetry_cache[runtime_id] = fetched
                telemetry_by_runtime[runtime_id] = [fetched] if isinstance(fetched, dict) else []
            eff_bids = effective_binding_ids_by_runtime.get(runtime_id, set())
            ret_bids = (
                retired_binding_ids_by_runtime.get(runtime_id, set()) | row_retired_binding_ids
            ) - eff_bids
            eff_cbids = (
                effective_capital_binding_ids_by_runtime.get(runtime_id, set())
                or active_persona_cbids
            )
            ret_cbids = (
                retired_capital_binding_ids_by_runtime.get(runtime_id, set())
                | row_retired_capital_binding_ids
                | retired_capital_binding_ids_all
            ) - eff_cbids
            eff_pools = capital_pool_ids or effective_pool_ids_by_runtime.get(runtime_id, set())
            summary = _select_persona_fleet_telemetry_summary(
                telemetry_by_runtime.get(runtime_id) or (),
                effective_binding_ids=eff_bids,
                retired_binding_ids=ret_bids,
                has_non_retired_runtime=bool(non_terminal_runtimes),
                persona_id=persona_id,
                effective_capital_binding_ids=eff_cbids,
                retired_capital_binding_ids=ret_cbids,
                cb_persona_by_id=cb_persona_by_id,
                effective_pool_ids=eff_pools,
                cb_pool_by_id=cb_pool_by_id,
                retired_runtime_ids=row_retired_runtime_ids,
            )
            if summary:
                telemetry_summaries.append(summary)
        row_kwargs = dict(
            persona=persona,
            league_entry=league_entry,
            binding=binding,
            runtime=runtime,
            active_incidents=active_incidents,
            telemetry_summaries=telemetry_summaries,
            context_metadata=context_metadata,
            context_persona=context_persona,
            snapshot_at=snapshot_at,
            evolution_decisions=evolution_decisions,
            routed_strategies=int(routed_strategy_counts.get(persona_id, 0)),
        )
        capture: Optional[Dict[str, Any]] = {} if keep_detail else None
        row = _project_persona_fleet_cohort_row(**row_kwargs, cohort_capture=capture)
        if row is not None:
            if capture is not None:
                row_kwargs["cohort_capture"] = capture
            finalize_row(row, persona_id, is_retired_persona, persona)
            if keep_detail:
                detail_inputs[persona_id] = row_kwargs
        return row

    for persona in personas:
        cohort_row = build_cohort_row(persona)
        if cohort_row is not None:
            rows.append(cohort_row)

    # Archived-scope count: retired records matching purpose/data_scope are
    # projected with the cheap cohort row only (never the list row) so the
    # same state/health/stage/market/q predicates can describe them even in
    # the ordinary archived=exclude view. When no row filters are active, count
    # matching retired personas directly without projecting cohort rows.
    # A failed read yields None, not 0.
    has_row_filters = bool(
        _persona_fleet_query_filter(state)
        or _persona_fleet_query_filter(health)
        or _persona_fleet_query_filter(deployment_stage)
        or (market_scope and any(t.strip() for t in market_scope.split(",")))
        or str(q or "").strip()
    )
    archived_unfiltered_count: Optional[int] = None
    archived_cohort_rows: Optional[List[Dict[str, Any]]] = None
    if archived_filter == "exclude":
        if not has_row_filters:
            try:
                archived_unfiltered_count = sum(
                    1
                    for persona in all_personas
                    if _persona_record_projected_state(persona) == "retired"
                    and _persona_id(persona)
                    and _fleet_cls.matches_scope(
                        classifications.get(_persona_id(persona)) or _fleet_cls.persona_classification(persona),
                        purpose=purpose_filter,
                        data_scope=data_scope_filter,
                    )
                )
            except Exception:
                archived_unfiltered_count = None
        else:
            try:
                archived_cohort_rows = []
                for persona in all_personas:
                    if _persona_record_projected_state(persona) != "retired":
                        continue
                    cls = classifications.get(_persona_id(persona)) or _fleet_cls.persona_classification(persona)
                    if not _fleet_cls.matches_scope(cls, purpose=purpose_filter, data_scope=data_scope_filter):
                        continue
                    archived_row = build_cohort_row(persona, keep_detail=False)
                    if archived_row is not None:
                        archived_cohort_rows.append(archived_row)
            except Exception:
                archived_cohort_rows = None
    elif archived_filter == "only":
        archived_cohort_rows = rows
    else:
        archived_cohort_rows = [item for item in rows if item.get("archived")]


    rows = sorted(
        rows,
        key=lambda item: (
            -_as_float(item.get("score")),
            str(item.get("persona_id") or ""),
        ),
    )
    available_personas = len(rows)

    def apply_row_filters(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        requested_states = _persona_fleet_query_filter(state)
        if requested_states:
            rows = [
                item for item in rows
                if str(item.get("state") or item.get("status") or "").strip().lower() in requested_states
            ]

        requested_health = _persona_fleet_query_filter(health)
        if requested_health:
            rows = [
                item for item in rows
                if str(item.get("health") or item.get("status") or "").strip().lower() in requested_health
            ]

        requested_stages = _persona_fleet_query_filter(deployment_stage)
        if requested_stages:
            rows = [
                item for item in rows
                if str(item.get("deployment_stage") or item.get("mode") or "").strip().lower() in requested_stages
            ]

        requested_markets = {
            token.strip().upper()
            for token in (market_scope.split(",") if market_scope else [])
            if token.strip()
        }
        if requested_markets:
            rows = [
                item for item in rows
                if requested_markets.intersection({str(scope).upper() for scope in item.get("market_scope") or []})
            ]

        search_text = str(q or "").strip().lower()
        if search_text:
            rows = [
                item for item in rows
                if search_text in " ".join(
                    [
                        str(item.get("persona_id") or ""),
                        str(item.get("name") or ""),
                        str(item.get("owner") or ""),
                        str(item.get("current_work") or ""),
                        " ".join(str(scope) for scope in item.get("market_scope") or []),
                    ]
                ).lower()
            ]

        return rows

    rows = apply_row_filters(rows)
    # Empty cohorts from a failed/unavailable owner read are not a factual zero:
    # reuse the cached persona source state (no extra owner call).
    personas_owner_surface = _composed_dataset_surface_status(
        "personas",
        all_personas,
        snapshot_at=snapshot_at,
        source="composed_market_persona_defaults",
        service_surface_rules=True,
    )
    if archived_filter == "exclude" and not has_row_filters:
        filtered_archived_total: Optional[int] = (
            None
            if archived_unfiltered_count is None or personas_owner_surface.get("status") == "unavailable"
            else archived_unfiltered_count
        )
    else:
        filtered_archived_total = (
            None
            if archived_cohort_rows is None or personas_owner_surface.get("status") == "unavailable"
            else len(apply_row_filters(list(archived_cohort_rows)))
        )

    total_personas = len(rows)
    page_items, next_page_token = _page_slice(rows, page_token, page_size)
    # Expensive row detail runs only for the selected page.
    detailed_items: List[Dict[str, Any]] = []
    for lite_row in page_items:
        lite_id = str(lite_row.get("persona_id") or "")
        kwargs = detail_inputs.get(lite_id)
        full_row = _project_persona_fleet_list_row(**kwargs) if kwargs else None
        if full_row is None:
            detailed_items.append(lite_row)
            continue
        finalize_row(full_row, lite_id, bool(lite_row.get("archived")), kwargs["persona"])
        detailed_items.append(full_row)
    page_items = detailed_items
    pending_human_gate = [
        item
        for item in league
        if item.get("governance_required")
        and str(item.get("recommendation") or "").strip()
    ]
    capital_totals = _capital_pool_totals(pools)
    execution_boundary = {
        "approved_artifacts_only": True,
        "live_capital_side_effects": False,
        "human_gate_required_for_capital_changes": True,
    }
    summary = {
        "available_personas": available_personas,
        "population": {
            "authorized_total": canonical_total,
            "active_total": population_counts["active"],
            "archived_total": population_counts["archived"],
            "by_purpose": population_counts["by_purpose"],
            "by_data_scope": population_counts["by_data_scope"],
        },
        "filtered_archived_total": filtered_archived_total,
        "filters": {
            "purpose": purpose_filter,
            "data_scope": data_scope_filter,
            "archived": archived_filter,
        },
        "total_personas": total_personas,
        "canonical_total": canonical_total,
        "filtered_total": total_personas,
        "catalog_default_total": catalog_default_total,
        "returned_personas": len(page_items),
        "critical_personas": len([item for item in rows if item.get("health") == "critical"]),
        "degraded_personas": len([item for item in rows if item.get("health") == "degraded"]),
        "healthy_personas": len([item for item in rows if item.get("health") == "healthy"]),
        "human_needed_personas": len([item for item in rows if item.get("human_needed")]),
        "governance_required_personas": len([item for item in rows if item.get("governance_required")]),
        "by_deployment_stage": _persona_fleet_count_by(rows, "deployment_stage"),
        "by_capital_mode": _persona_fleet_count_by(rows, "capital_mode"),
        "by_lifecycle_state": _persona_fleet_count_by(rows, "state"),
        "by_market_scope": {
            market: sum(1 for item in rows if market in {str(scope) for scope in item.get("market_scope") or []})
            for market in sorted({str(scope) for item in rows for scope in (item.get("market_scope") or [])})
        },
        "by_data_source_state": _persona_fleet_count_by(
            [
                {"state": (item.get("data_source_summary") or {}).get("state")}
                for item in rows
            ],
            "state",
        ),
        "by_research_stage": _persona_fleet_count_by(
            [
                {"stage": (item.get("research_summary") or {}).get("stage")}
                for item in rows
            ],
            "stage",
        ),
        "capital_summary": {
            "pool_count": capital_totals["pool_count"],
            "total_nav": capital_totals["total_nav"],
            "gross_exposure": capital_totals["gross_exposure"],
            "net_exposure": capital_totals["net_exposure"],
        },
        "human_inbox_summary": {
            "pending_count": len(pending_human_gate),
        },
        "execution_boundary": execution_boundary,
    }
    page_info = {
        "next_page_token": next_page_token,
        "total": total_personas,
        "canonical_total": canonical_total,
        "filtered_total": total_personas,
        "catalog_default_total": catalog_default_total,
        "page_size": page_size,
    }
    runtime_bindings_surface = _composed_dataset_surface_status(
        "runtime_bindings",
        runtimes,
        snapshot_at=snapshot_at,
        source="composed_market_persona_defaults",
        service_surface_rules=True,
    )
    persona_league_surface = _composed_dataset_surface_status(
        "persona_league",
        league,
        snapshot_at=snapshot_at,
        source="composed_market_persona_defaults",
        service_surface_rules=True,
    )
    if (
        persona_league_surface.get("source") == "missing"
        and (paper_rankings or league_rows)
        and personas_owner_surface.get("status") != "unavailable"
        and runtime_bindings_surface.get("status") != "unavailable"
    ):
        persona_league_surface = _aggregate_group_surface(
            "persona_league",
            [personas_owner_surface, runtime_bindings_surface],
            snapshot_at=snapshot_at,
        )
    return {
        "data": {
            "items": page_items,
            "summary": summary,
        },
        "page_info": page_info,
        "meta": {
            "snapshot_at": snapshot_at,
            "surfaces": {
                "persona_fleet": _composed_dataset_surface_status(
                    "persona_fleet",
                    rows,
                    snapshot_at=snapshot_at,
                    source="bff_composed_slim_list",
                    service_surface_rules=True,
                ),
                "personas": _composed_dataset_surface_status(
                    "personas",
                    personas,
                    snapshot_at=snapshot_at,
                    source="composed_market_persona_defaults",
                    service_surface_rules=True,
                ),
                "persona_league": persona_league_surface,
                "capital_pools": _composed_dataset_surface_status(
                    "capital_pools",
                    pools,
                    snapshot_at=snapshot_at,
                    source="composed_market_persona_defaults",
                    service_surface_rules=True,
                ),
                "runtime_bindings": runtime_bindings_surface,
                "ooda_control_room_status": _dataset_surface_status("ooda_packets", snapshot_at=snapshot_at, service_surface_rules=True),
            },
            "related": {
                "persona_league": {"href": "/bff/management/persona-league"},
                "capital_pools": {"href": "/bff/management/capital-pools"},
                "runtime_bindings": {"href": "/bff/management/runtime-bindings"},
                "human_inbox": {"href": "/bff/management/human-inbox"},
                "ooda_status": {"href": "/bff/v5/control-room"},
            },
        },
    }


# --- _capital_pool_totals ---
def _capital_pool_totals(pools: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "pool_count": len(pools),
        "total_nav": sum(_as_float(pool.get("nav") or pool.get("capital_allocation")) for pool in pools),
        "cash": sum(_as_float(pool.get("cash")) for pool in pools),
        "gross_exposure": sum(_as_float(pool.get("gross_exposure")) for pool in pools),
        "net_exposure": sum(_as_float(pool.get("net_exposure")) for pool in pools),
        "realized_pnl": sum(_as_float(pool.get("realized_pnl")) for pool in pools),
        "unrealized_pnl": sum(_as_float(pool.get("unrealized_pnl")) for pool in pools),
        "var_95": max((_as_float(pool.get("var_95")) for pool in pools), default=0.0),
        "drawdown": max((_as_float(pool.get("drawdown")) for pool in pools), default=0.0),
        "slippage_bps": max((_as_float(pool.get("slippage_bps")) for pool in pools), default=0.0),
        "fill_ratio": min((_as_float(pool.get("fill_ratio"), 1.0) for pool in pools), default=1.0),
        "order_reject_rate": max((_as_float(pool.get("order_reject_rate")) for pool in pools), default=0.0),
    }


# --- _persona_league_payload ---
def _persona_league_payload(
    *,
    snapshot_at: str,
    market_scope: Optional[str] = None,
    status: Optional[str] = None,
    page_token: Optional[str] = None,
    page_size: int = 20,
) -> Dict[str, Any]:
    items = _get_active_read_store().list_persona_league(market_scope=market_scope, status=status)
    total = len(items)
    page_items, next_page_token = _page_slice(items, page_token, page_size)
    return {
        "data": {
            "items": page_items,
            "summary": {
                "total": total,
                "returned_count": len(page_items),
            },
        },
        "page_info": {"next_page_token": next_page_token, "total": total},
        "meta": _read_surface_meta(
            "persona_league",
            "persona_league",
            snapshot_at=snapshot_at,
            total=total,
            service_surface_rules=True,
        ),
    }


# --- _BFF_AUTH_STUB_ENV ---
_BFF_AUTH_STUB_ENV = "PANTHEON_BFF_AUTH_STUB"


# --- _BFF_STUB_LEGACY_BARE_TOKENS_ENV ---
_BFF_STUB_LEGACY_BARE_TOKENS_ENV = "PANTHEON_BFF_STUB_LEGACY_BARE_TOKENS"


# --- _BFF_STUB_CAPABILITY_ROLES ---
_BFF_STUB_CAPABILITY_ROLES = frozenset({"admin", "operator"})


# --- _BFF_VALID_AUTH_MODES ---
_BFF_VALID_AUTH_MODES = frozenset({"strict", "permissive"})


# --- _bff_auth_mode ---
def _bff_auth_mode() -> str:
    raw = os.getenv("PANTHEON_BFF_AUTH_MODE", "strict").strip().lower() or "strict"
    if raw not in _BFF_VALID_AUTH_MODES:
        return "strict"
    return raw


# --- _bff_auth_stub_enabled ---
def _bff_auth_stub_enabled() -> bool:
    return bool_from_env(_BFF_AUTH_STUB_ENV) and _bff_auth_mode() != "strict"


# --- _ERROR_CODE_BY_STATUS ---
_ERROR_CODE_BY_STATUS = {
    400: ErrorCode.VALIDATION_FAILED.value,
    401: ErrorCode.AUTH_REQUIRED.value,
    403: ErrorCode.FORBIDDEN.value,
    404: ErrorCode.RESOURCE_NOT_FOUND.value,
    409: ErrorCode.RESOURCE_CONFLICT.value,
    413: ErrorCode.REQUEST_TOO_LARGE.value,
    422: ErrorCode.VALIDATION_FAILED.value,
    428: ErrorCode.PRECONDITION_FAILED.value,
    429: ErrorCode.RATE_LIMITED.value,
    500: ErrorCode.INTERNAL_ERROR.value,
    502: ErrorCode.UPSTREAM_ERROR.value,
    503: ErrorCode.DEPENDENCY_UNAVAILABLE.value,
    504: ErrorCode.UPSTREAM_TIMEOUT.value,
}


# --- _LEGACY_ERROR_CODE_ALIASES ---
_LEGACY_ERROR_CODE_ALIASES = {
    "INVALID_REQUEST": ErrorCode.VALIDATION_FAILED.value,
    "INVALID_PARAMS": ErrorCode.VALIDATION_FAILED.value,
    "MFA_VALIDATION_FAILED": ErrorCode.VALIDATION_FAILED.value,
    "INVALID_TOKEN": ErrorCode.AUTH_REQUIRED.value,
    "AUTH_TOKEN_FORMAT": ErrorCode.AUTH_REQUIRED.value,
    "AUTH_JWT_EXPIRED": ErrorCode.AUTH_EXPIRED.value,
    "INSUFFICIENT_ROLE": ErrorCode.FORBIDDEN.value,
    "PERMISSION_DENIED": ErrorCode.FORBIDDEN.value,
    "CAPABILITY_MISSING": ErrorCode.FORBIDDEN.value,
    "OBJECT_NOT_FOUND": ErrorCode.RESOURCE_NOT_FOUND.value,
    "NOT_FOUND": ErrorCode.RESOURCE_NOT_FOUND.value,
    "INVALID_STATE": ErrorCode.OPERATION_NOT_ALLOWED.value,
    "HIGH_RISK_QUERY_REFUSED": ErrorCode.OPERATION_NOT_ALLOWED.value,
    "CONCURRENT_MODIFICATION": ErrorCode.RESOURCE_CONFLICT.value,
    "STATE_CONFLICT": ErrorCode.RESOURCE_CONFLICT.value,
    "DOWNSTREAM_UNAVAILABLE": ErrorCode.DEPENDENCY_UNAVAILABLE.value,
    "DOWNSTREAM_TIMEOUT": ErrorCode.UPSTREAM_TIMEOUT.value,
    "COMMAND_TIMEOUT": ErrorCode.UPSTREAM_TIMEOUT.value,
    "DOWNSTREAM_ERROR": ErrorCode.UPSTREAM_ERROR.value,
    "PRECONDITION_NOT_MET": ErrorCode.PRECONDITION_FAILED.value,
    "CONFIRM_TOKEN_REQUIRED": ErrorCode.CONFIRMATION_REQUIRED.value,
    "APPROVAL_REQUIRED": ErrorCode.HUMAN_GATE_PENDING.value,
    "TWO_MAN_REQUIRED": ErrorCode.TWO_MAN_SIGNATURE_REQUIRED.value,
    "MFA_REQUIRED": ErrorCode.AUTH_REQUIRED.value,
    "SSE_REPLAY_UNAVAILABLE": ErrorCode.RESOURCE_CONFLICT.value,
}


# --- _status_error_code ---
def _status_error_code(status_code: int) -> str:
    return _ERROR_CODE_BY_STATUS.get(status_code, ErrorCode.VALIDATION_FAILED.value)


# --- _canonical_error_code_value ---
def _canonical_error_code_value(code: Any, *, status_code: Optional[int] = None) -> str:
    raw = str(getattr(code, "value", code) or "").strip()
    if not raw and status_code is not None:
        return _status_error_code(status_code)
    candidate = _LEGACY_ERROR_CODE_ALIASES.get(raw, raw)
    try:
        return ErrorCode(candidate).value
    except ValueError:
        if status_code is not None:
            return _status_error_code(status_code)
        return ErrorCode.INTERNAL_ERROR.value


# --- _pack_d_error_metadata ---
def _pack_d_error_metadata(code: Any, *, status_code: Optional[int] = None) -> Dict[str, Any]:
    code_value = _canonical_error_code_value(code, status_code=status_code)
    behavior = _PACK_D_D21_ERROR_BEHAVIOR.get(
        code_value,
        _PACK_D_D21_ERROR_BEHAVIOR[ErrorCode.INTERNAL_ERROR.value],
    )
    return {
        "code": code_value,
        "i18nKey": f"errors.{code_value}",
        "retryable": behavior["retryable"],
        "userActionable": behavior["userActionable"],
    }


# --- _REQUEST_DRY_RUN_CONTEXT ---
_REQUEST_DRY_RUN_CONTEXT: ContextVar[bool] = ContextVar("request_dry_run_context", default=False)


# --- _auth_and_error_helpers ---
def _extract_identity(
    authorization: Optional[str],
    mfa_token: Optional[str] = None,
    session_cookie: Optional[str] = None,
) -> OperatorIdentity:
    if authorization or session_cookie:
        _owner_read_authorization.set(authorization or f"Bearer {session_cookie}")
    if _bff_auth_stub_enabled():
        if authorization and authorization.startswith("Bearer "):
            raw = authorization[len("Bearer "):].strip()
            if raw.count(".") == 2:
                try:
                    return _extract_identity_jwt(authorization, mfa_token=mfa_token)
                except Exception:
                    pass
        if not authorization and session_cookie:
            try:
                identity = _extract_identity_jwt(f"Bearer {session_cookie}", mfa_token=mfa_token)
                return identity.model_copy(update={"token_kind": "cookie"})
            except Exception:
                pass
        return _extract_identity_stub(authorization)
    # Cookie session: treat cookie value as a bearer token when no Authorization header present.
    if not authorization and session_cookie:
        identity = _extract_identity_jwt(f"Bearer {session_cookie}", mfa_token=mfa_token)
        identity = identity.model_copy(update={"token_kind": "cookie"})
        return identity
    return _extract_identity_jwt(authorization, mfa_token=mfa_token)


def _resolve_session_kind(identity: OperatorIdentity) -> str:
    """Return session_kind: cookie | bearer | stub based on how the identity was established."""
    if identity.token_kind == "stub":
        return "stub"
    if identity.token_kind == "cookie":
        return "cookie"
    return "bearer"


def _extract_identity_stub(authorization: Optional[str]) -> OperatorIdentity:
    """Legacy colon-format stub for PANTHEON_BFF_AUTH_STUB=true only."""
    if not authorization or not authorization.startswith("Bearer "):
        raise _bff_error(
            status_code=401,
            code=ErrorCode.AUTH_REQUIRED,
            message="Missing or invalid Authorization header",
            reason="Token is absent or not a Bearer token",
            suggestion="Re-authenticate and include a valid Bearer token",
        )
    token = authorization[len("Bearer "):].strip()
    if not token:
        raise _bff_error(
            status_code=401,
            code=ErrorCode.AUTH_REQUIRED,
            message="Missing or invalid Authorization header",
            reason="Token is absent or not a Bearer token",
            suggestion="Re-authenticate and include a valid Bearer token",
        )
    if ":" not in token:
        allowed_bare_tokens = set(_env_csv(_BFF_STUB_LEGACY_BARE_TOKENS_ENV))
        if token not in allowed_bare_tokens:
            raise _bff_error(
                status_code=403,
                code=ErrorCode.FORBIDDEN,
                message="Stub bearer token must include explicit roles",
                reason="AUTH_STUB_TOKEN_NO_ROLES",
                suggestion="Use Bearer <operator_id>:<comma_roles> for dev stub auth",
            )
        lowered = token.lower()
        inferred_roles = ["operator"]
        if lowered.startswith("admin_"):
            inferred_roles = ["admin"]
        elif lowered.startswith("analyst_"):
            inferred_roles = ["analyst"]
        elif lowered.startswith("viewer_"):
            inferred_roles = ["viewer"]
        capabilities = _stub_identity_capabilities([], inferred_roles)
        return OperatorIdentity(
            operator_id=token,
            roles=inferred_roles,
            mfa_verified="mfa" in lowered,
            claims={"sub": token, "roles": inferred_roles, "capabilities": capabilities},
            token_kind="stub",
        )
    parts = token.split(":")
    operator_id = parts[0] if parts else "unknown"
    roles = parts[1].split(",") if len(parts) > 1 else ["operator"]

    mfa_verified = False
    tenant_ids = None
    token_capabilities = []

    if len(parts) > 2:
        if parts[2] == "mfa":
            mfa_verified = True
            if len(parts) > 3 and parts[3]:
                token_capabilities = parts[3].split(",")
            if len(parts) > 4 and parts[4]:
                tenant_ids = parts[4].split(",")
        else:
            tenant_ids = parts[2].split(",")
            if len(parts) > 3 and parts[3]:
                token_capabilities = parts[3].split(",")

    capabilities = _stub_identity_capabilities(token_capabilities, roles)
    claims = {"sub": operator_id, "roles": roles, "capabilities": capabilities}
    if tenant_ids:
        claims["tenant_ids"] = tenant_ids
        claims["tenantIds"] = tenant_ids

    return OperatorIdentity(
        operator_id=operator_id,
        roles=roles,
        mfa_verified=mfa_verified,
        claims=claims,
        token_kind="stub",
    )


def _stub_identity_capabilities(
    token_capabilities: List[str],
    roles: List[str],
) -> List[str]:
    normalized_roles = {str(role or "").strip().lower() for role in roles}
    if not normalized_roles.intersection(_BFF_STUB_CAPABILITY_ROLES):
        return []
    return _dedupe_nonblank_strings(
        [
            *token_capabilities,
            *_env_csv("PANTHEON_BFF_STUB_CAPABILITIES"),
        ]
    )


def _with_structured_identity_capabilities(identity: OperatorIdentity) -> OperatorIdentity:
    if identity.token_kind != "structured":
        return identity
    claims = dict(identity.claims or {})
    raw_capabilities = claims.get("capabilities") or claims.get("capability") or []
    if isinstance(raw_capabilities, str):
        token_capabilities = _split_claim_string(raw_capabilities)
    elif isinstance(raw_capabilities, list):
        token_capabilities = [str(cap) for cap in raw_capabilities]
    else:
        token_capabilities = []
    capabilities = _stub_identity_capabilities(token_capabilities, identity.roles)
    if capabilities:
        claims["capabilities"] = capabilities
    else:
        claims.pop("capabilities", None)
        claims.pop("capability", None)
    try:
        return identity.model_copy(update={"claims": claims})
    except AttributeError:
        return OperatorIdentity(
            operator_id=identity.operator_id,
            roles=identity.roles,
            mfa_verified=identity.mfa_verified,
            claims=claims,
            token_kind=identity.token_kind,
        )


def _extract_identity_jwt(
    authorization: Optional[str],
    mfa_token: Optional[str] = None,
) -> OperatorIdentity:
    """JWT/RBAC auth facade for production. Validates issuer, audience, expiry, subject."""
    try:
        from services.runtime_auth_inbound import AuthError, validate_request_auth
    except ImportError:
        from runtime_auth_inbound import AuthError, validate_request_auth  # type: ignore[no-redef]

    bff_env = {
        "PANTHEON_RUNTIME_AUTH_MODE": os.getenv("PANTHEON_BFF_AUTH_MODE", "strict"),
        "PANTHEON_RUNTIME_JWT_SECRET": os.getenv("PANTHEON_BFF_JWT_SECRET", ""),
        "PANTHEON_RUNTIME_JWT_ISSUER": os.getenv("PANTHEON_BFF_JWT_ISSUER", ""),
        "PANTHEON_RUNTIME_JWT_AUDIENCE": os.getenv("PANTHEON_BFF_JWT_AUDIENCE", ""),
        "PANTHEON_RUNTIME_DEFAULT_ROLE": os.getenv("PANTHEON_BFF_DEFAULT_ROLE", "operator"),
        "PANTHEON_RUNTIME_MFA_REQUIRED": os.getenv("PANTHEON_BFF_MFA_REQUIRED", "false"),
        # OIDC/JWKS optional path — active only when JWKS_URI is set.
        "PANTHEON_RUNTIME_JWKS_URI": os.getenv("PANTHEON_BFF_JWKS_URI", ""),
        "PANTHEON_RUNTIME_OIDC_DISCOVERY_URL": os.getenv("PANTHEON_BFF_OIDC_DISCOVERY_URL", ""),
        "PANTHEON_RUNTIME_OIDC_ISSUER": os.getenv("PANTHEON_BFF_OIDC_ISSUER", ""),
        "PANTHEON_RUNTIME_OIDC_AUDIENCE": os.getenv("PANTHEON_BFF_OIDC_AUDIENCE", ""),
        "PANTHEON_RUNTIME_ROLE_CLAIMS": os.getenv("PANTHEON_BFF_ROLE_CLAIMS", ""),
        "PANTHEON_RUNTIME_ROLE_MAP": os.getenv("PANTHEON_BFF_ROLE_MAP", ""),
        "PANTHEON_RUNTIME_ROLE_MAP_MODE": os.getenv("PANTHEON_BFF_ROLE_MAP_MODE", ""),
        "PANTHEON_RUNTIME_MFA_CLAIMS": os.getenv("PANTHEON_BFF_MFA_CLAIMS", ""),
        "PANTHEON_RUNTIME_MFA_VALUES": os.getenv("PANTHEON_BFF_MFA_VALUES", ""),
        "PANTHEON_RUNTIME_REQUIRE_EMAIL_VERIFIED": os.getenv(
            "PANTHEON_BFF_REQUIRE_EMAIL_VERIFIED",
            "false",
        ),
    }
    # External browser JWTs use the configured OIDC/JWKS verifier, while the
    # server-side dev-login exchange deliberately issues a short-lived HS256
    # BFF token.  Select the verifier from the signed token algorithm family so
    # enabling product OIDC does not disable governed CI/dev-login sessions.
    # This is only routing: issuer, audience and signature are still validated
    # by ``validate_request_auth`` before any claim is trusted.
    try:
        raw_token = str(authorization or "").split(None, 1)[1]
        header_segment = raw_token.split(".", 1)[0]
        header_segment += "=" * (-len(header_segment) % 4)
        unverified_alg = str(
            json.loads(base64.urlsafe_b64decode(header_segment).decode("utf-8")).get("alg")
            or ""
        ).upper()
    except Exception:
        unverified_alg = ""
    if unverified_alg == "HS256":
        bff_env["PANTHEON_RUNTIME_JWKS_URI"] = ""
        bff_env["PANTHEON_RUNTIME_OIDC_DISCOVERY_URL"] = ""
        bff_env["PANTHEON_RUNTIME_ROLE_CLAIMS"] = "roles,role"
        bff_env["PANTHEON_RUNTIME_ROLE_MAP"] = ""
        bff_env["PANTHEON_RUNTIME_ROLE_MAP_MODE"] = "passthrough"
        # Server-issued dev-login tokens are not browser identity tokens and do
        # not carry an email address. Keep the browser-only verification policy
        # on the asymmetric GCP Identity Platform path.
        bff_env["PANTHEON_RUNTIME_REQUIRE_EMAIL_VERIFIED"] = "false"

    mfa_required = bff_env["PANTHEON_RUNTIME_MFA_REQUIRED"].lower() == "true"
    try:
        ctx = validate_request_auth(
            authorization=authorization or "",
            mfa_header=mfa_token or "",
            mfa_required=mfa_required,
            env=bff_env,
        )
    except AuthError as exc:
        if exc.status_code == 403:
            code = ErrorCode.FORBIDDEN
        elif exc.code == "AUTH_JWT_EXPIRED":
            code = ErrorCode.AUTH_EXPIRED
        elif exc.code in ("MFA_REQUIRED", "MFA_VALIDATION_FAILED"):
            code = ErrorCode.AUTH_REQUIRED
        else:
            code = ErrorCode.AUTH_REQUIRED
        # Sanitize codes that would leak server config details.
        _opaque_codes = {
            "AUTH_JWT_SECRET_MISSING",
            "JWKS_FETCH_FAILED",
            "JWKS_NO_MATCHING_KEY",
            "JWKS_INVALID_KEY",
            "JWKS_LIBRARY_UNAVAILABLE",
            "OIDC_DISCOVERY_FAILED",
        }
        if exc.code in _opaque_codes:
            effective_status = 401
            effective_message = "JWT bearer token cannot be verified"
            effective_reason = "AUTH_TOKEN_UNVERIFIED"
        else:
            effective_status = exc.status_code
            effective_message = exc.message
            effective_reason = exc.code
        raise _bff_error(
            status_code=effective_status,
            code=code,
            message=effective_message,
            reason=effective_reason,
            suggestion=(
                "Re-authenticate with a valid JWT bearer token"
                if effective_status == 401
                else None
            ),
        )
    if not str(ctx.claims.get("sub") or "").strip():
        raise _bff_error(
            status_code=401,
            code=ErrorCode.AUTH_REQUIRED,
            message="JWT subject claim is required",
            reason="AUTH_JWT_SUBJECT_MISSING",
            suggestion="Re-authenticate with a valid JWT bearer token",
        )
    identity = OperatorIdentity(
        operator_id=ctx.actor_id,
        roles=sorted(ctx.roles),
        mfa_verified=ctx.mfa_verified,
        claims=dict(ctx.claims),
        token_kind=ctx.token_kind,
    )
    return _with_structured_identity_capabilities(identity)


def _bff_error(
    status_code: int,
    code: ErrorCode,
    message: str,
    reason: str,
    precondition_failed: Optional[str] = None,
    suggestion: Optional[str] = None,
    details_extra: Optional[Dict[str, Any]] = None,
    correlation_id: Optional[str] = None,
    foundation_error: Optional[ErrorEnvelope] = None,
    policy_decision: Optional[PolicyDecision] = None,
    audit_action: Optional[AuditAction] = None,
) -> HTTPException:
    metadata = _pack_d_error_metadata(code, status_code=status_code)
    body = BffErrorEnvelope(
        error=BffErrorPayload(
            code=ErrorCode(metadata["code"]),
            i18nKey=metadata["i18nKey"],
            message=message,
            retryable=metadata["retryable"],
            userActionable=metadata["userActionable"],
            details=ErrorDetail(
                reason=reason,
                precondition_failed=precondition_failed,
                suggestion=suggestion,
            ),
        )
    )
    detail = body.model_dump()
    error_payload = detail.get("error") if isinstance(detail.get("error"), dict) else {}
    error_details = error_payload.get("details") if isinstance(error_payload.get("details"), dict) else None
    if error_details is not None:
        if details_extra:
            for key, value in details_extra.items():
                if value is not None:
                    error_details[key] = value
        clean_correlation_id = str(correlation_id or "").strip()
        if clean_correlation_id:
            error_details["correlationId"] = clean_correlation_id
            detail["correlationId"] = clean_correlation_id
    if foundation_error is not None:
        detail["foundation_error"] = foundation_error.to_dict()
    if policy_decision is not None:
        detail["policy_decision"] = policy_decision.to_dict()
    if audit_action is not None:
        detail["audit_action"] = audit_action.to_dict()
    return HTTPException(status_code=status_code, detail=detail)


# --- _deprecation_constants ---
_PATH_DEDUPE_DEPRECATED_SINCE = "2026-05-25T08:40:02Z"
_PATH_DEDUPE_SUNSET_HTTP_DATE = "Mon, 25 May 2026 00:00:00 GMT"


# --- _list_governance_audit_events ---
def _list_governance_audit_events(
    *,
    actor: Optional[str] = None,
    action_types: Optional[List[str]] = None,
    target_type: Optional[str] = None,
    from_ts: Optional[datetime] = None,
    to_ts: Optional[datetime] = None,
    include_command_store: bool = True,
    include_fixture_pack: bool = True,
    include_agora_events: bool = True,
    agora_audit_store: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    events = _get_active_read_store().list_governance_audit_events(
        actor=actor,
        action_types=action_types,
        target_type=target_type,
        from_ts=from_ts,
        to_ts=to_ts,
        include_fixture_pack=include_fixture_pack,
    )
    events_by_id: Dict[str, Dict[str, Any]] = {
        str(event.get("entry_id") or event.get("auditId") or event.get("id") or index): event
        for index, event in enumerate(events)
    }
    if include_agora_events:
        # Agora mutation audits are owned by the dedicated append-only writer,
        # not by the read-only surface ports.  Merge them into the governance
        # audit readback so entity links and post-restart queries remain durable.
        if agora_audit_store is None:
            from ..assistant.management_service import get_agora_audit_store

            agora_audit_store = get_agora_audit_store()
        for event in agora_audit_store.list_agora_audit_events(
            actor=actor,
            action_types=action_types,
            target_type=target_type,
            from_ts=from_ts,
            to_ts=to_ts,
        ):
            if _audit_event_matches(
                event,
                actor=actor,
                action_types=action_types,
                target_type=target_type,
                from_ts=from_ts,
                to_ts=to_ts,
            ):
                events_by_id.setdefault(
                    str(event.get("entry_id") or event.get("auditId") or event.get("id")),
                    event,
                )
    if include_command_store:
        for record in _get_active_command_store()._get_all_commands():
            event = _project_command_record_audit_event(record)
            if not event or not _audit_event_matches(
                event,
                actor=actor,
                action_types=action_types,
                target_type=target_type,
                from_ts=from_ts,
                to_ts=to_ts,
            ):
                continue
            events_by_id.setdefault(str(event.get("entry_id")), event)
    merged = list(events_by_id.values())
    merged.sort(key=lambda event: str(event.get("timestamp") or ""), reverse=True)
    return json.loads(json.dumps(merged))


# --- _pm12_recommendation_snapshot_record ---
def _pm12_recommendation_snapshot_record(snapshot_id: str) -> Dict[str, Any]:
    """Read the evaluator-admitted snapshot from the sole Rankings table."""
    record = _get_ranking_write_owner().get_ranking_snapshot(snapshot_id)
    if not isinstance(record, dict):
        raise _bff_error(
            422,
            ErrorCode.VALIDATION_FAILED,
            "unknown ranking snapshot",
            "The submitted ranking_snapshot_id does not match an evaluator-admitted quarterly ranking snapshot.",
            precondition_failed="ranking_snapshot_id",
        )
    return record


# --- _role_and_me_payload_helpers ---
_READ_ROLES = {"viewer", "view_only", "operator", "approver", "admin", "reviewer"}
_WRITE_ROLES = {"operator", "approver", "admin", "reviewer"}


def _require_read_role(identity: OperatorIdentity) -> None:
    if not _READ_ROLES.intersection(identity.roles):
        raise _bff_error(
            403,
            ErrorCode.FORBIDDEN,
            "Read access requires viewer-level role",
            "Operator does not hold the required role",
            precondition_failed="role_check",
            suggestion="Escalate to a user with viewer, operator, approver, admin, or reviewer role",
        )


def _require_operator_role(identity: OperatorIdentity) -> None:
    if not _WRITE_ROLES.intersection(identity.roles):
        raise _bff_error(
            403,
            ErrorCode.FORBIDDEN,
            "Operator command access requires operator-level role",
            "Operator does not hold the required command role",
            precondition_failed="role_check",
            suggestion="Escalate to a user with operator, approver, admin, or reviewer role",
        )


# Role -> capability mapping (best-effort). In production, prefer capability snapshots
# supplied by the auth service. This map is intentionally conservative.
_ROLE_CAPABILITY_MAP = {
    "admin": list(EVIDENCE_CAPABILITY_MAP.values()),
    "approver": [
        "approval.read",
        "postmortem.read",
        "policy.read",
    ],
    "operator": [
        "runtime.read",
        "risk.incident.read",
        "risk.alert.read",
        "artifact.read",
    ],
    "reviewer": [
        "approval.read",
        "strategy.view",
        "persona.view",
    ],
    "analyst": [
        "metric.read",
        "job.read",
        "audit.read",
    ],
    "viewer": [
        "metric.read",
        "strategy.view",
        "persona.view",
    ],
}


_ENTITY_TYPE_EVIDENCE_KIND: Dict[str, str] = {
    "strategy_spec": "strategy",
    "strategy": "strategy",
    "persona": "persona",
    "deployment_plan": "deployment",
    "deployment": "deployment",
    "runtime": "runtime",
    "runtime_binding": "runtime",
    "alert": "alert",
    "incident": "incident",
    "job": "job",
    "audit": "audit",
    "metric": "metric",
    "policy": "policy",
    "approval": "approval",
    "artifact": "artifact",
    "signal": "signal",
    "journal": "journal",
    "postmortem": "postmortem",
}


def _capabilities_for_identity(identity: OperatorIdentity) -> List[str]:
    """Derive a best-effort capability set from operator roles.

    This is a fallback for deployments where explicit capability claims
    are not provided by upstream auth. It is intentionally permissive for
    admin and conservative for other roles.
    """
    caps: List[str] = []
    for role in identity.roles:
        mapped = _ROLE_CAPABILITY_MAP.get(role)
        if mapped:
            caps.extend(mapped)
    # Deduplicate while preserving order
    seen = set()
    result: List[str] = []
    for c in caps:
        if c not in seen:
            seen.add(c)
            result.append(c)
    return result


def _dedupe_nonblank_strings(values: List[Any]) -> List[str]:
    result: List[str] = []
    seen = set()
    for value in values:
        clean = str(value or "").strip()
        if clean and clean not in seen:
            seen.add(clean)
            result.append(clean)
    return result


def _split_claim_string(value: str) -> List[str]:
    clean = value.strip()
    if not clean:
        return []
    separator_pattern = r"[\s,]+" if "," not in clean else r"\s*,\s*"
    return [part.strip() for part in re.split(separator_pattern, clean) if part.strip()]


def _claim_path_value(claims: Dict[str, Any], path: str) -> Any:
    current: Any = claims
    for part in path.split("."):
        if not isinstance(current, dict):
            return None
        current = current.get(part)
    return current


def _claim_value_as_strings(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return _split_claim_string(value)
    if isinstance(value, dict):
        for key in ("id", "tenant_id", "tenantId", "value", "name"):
            if value.get(key):
                return [str(value[key]).strip()]
        return []
    if isinstance(value, (list, tuple, set)):
        collected: List[Any] = []
        for item in value:
            collected.extend(_claim_value_as_strings(item))
        return _dedupe_nonblank_strings(collected)
    return [str(value).strip()]


def _identity_claim_strings(identity: OperatorIdentity, paths: List[str]) -> List[str]:
    values: List[Any] = []
    claims = identity.claims if isinstance(identity.claims, dict) else {}
    for path in paths:
        values.extend(_claim_value_as_strings(_claim_path_value(claims, path)))
    return _dedupe_nonblank_strings(values)


def _first_nonblank(*values: Any) -> Optional[str]:
    for value in values:
        clean = str(value or "").strip()
        if clean:
            return clean
    return None


def _bff_me_correlation_id(x_correlation_id: Optional[str]) -> str:
    return str(x_correlation_id or "").strip() or str(uuid.uuid4())


def _bff_me_error_with_correlation(exc: HTTPException, correlation_id: str) -> HTTPException:
    headers = dict(exc.headers or {})
    headers["X-Correlation-Id"] = correlation_id
    detail = exc.detail
    if isinstance(detail, dict):
        detail = dict(detail)
        detail["correlationId"] = correlation_id
        error = detail.get("error")
        if isinstance(error, dict):
            error = dict(error)
            details = error.get("details")
            if isinstance(details, dict):
                details = dict(details)
                details["correlationId"] = correlation_id
                error["details"] = details
            detail["error"] = error
    return HTTPException(status_code=exc.status_code, detail=detail, headers=headers)


def _env_csv(name: str) -> List[str]:
    return _dedupe_nonblank_strings(_split_claim_string(os.getenv(name, "")))


def _normalize_locale(raw: Any) -> Optional[str]:
    clean = str(raw or "").strip().replace("_", "-")
    if not clean:
        return None
    if not re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", clean):
        return None
    parts = clean.split("-")
    normalized: List[str] = []
    for idx, part in enumerate(parts):
        if idx == 0:
            normalized.append(part.lower())
        elif len(part) == 2:
            normalized.append(part.upper())
        elif len(part) == 4:
            normalized.append(part.title())
        else:
            normalized.append(part)
    return "-".join(normalized)


def _preferred_locale_from_accept_language(accept_language: Optional[str]) -> Optional[str]:
    for raw_part in str(accept_language or "").split(","):
        locale_part = raw_part.split(";", 1)[0].strip()
        resolved = _normalize_locale(locale_part)
        if resolved:
            return resolved
    return None


def _resolve_bff_me_locale(
    identity: OperatorIdentity,
    *,
    x_locale: Optional[str],
    accept_language: Optional[str],
) -> Dict[str, Any]:
    claim_locale = _first_nonblank(
        *_identity_claim_strings(identity, ["locale", "preferred_locale", "preferredLanguage"])
    )
    default_locale = (
        _normalize_locale(os.getenv("PANTHEON_BFF_DEFAULT_LOCALE"))
        or _normalize_locale(os.getenv("PANTHEON_LOCALE"))
        or "en-US"
    )
    requested = _normalize_locale(x_locale)
    accepted = _preferred_locale_from_accept_language(accept_language)
    resolved = requested or accepted or _normalize_locale(claim_locale) or default_locale
    return {
        "resolved": resolved,
        "requested": requested,
        "accept_language": accepted,
        "default": default_locale,
        "timezone": os.getenv("PANTHEON_TIMEZONE", "UTC"),
    }


def _flag_value(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    clean = str(value or "").strip()
    lowered = clean.lower()
    if lowered in {"1", "true", "yes", "on", "enabled"}:
        return True
    if lowered in {"0", "false", "no", "off", "disabled"}:
        return False
    return clean


def _parse_feature_flags(raw: Any) -> Dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return {str(key): _flag_value(value) for key, value in raw.items() if str(key).strip()}
    if isinstance(raw, (list, tuple, set)):
        return {str(item).strip(): True for item in raw if str(item).strip()}
    clean = str(raw or "").strip()
    if not clean:
        return {}
    if clean.startswith("{"):
        try:
            parsed = json.loads(clean)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            return _parse_feature_flags(parsed)
    flags: Dict[str, Any] = {}
    for part in clean.split(","):
        item = part.strip()
        if not item:
            continue
        if "=" in item:
            key, value = item.split("=", 1)
            flags[key.strip()] = _flag_value(value)
        else:
            flags[item] = True
    return {key: value for key, value in flags.items() if key}


def _bff_me_feature_flags(identity: OperatorIdentity) -> Dict[str, Any]:
    claims = identity.claims if isinstance(identity.claims, dict) else {}
    flags = {
        "executePlansBff": True,
        "sessionAuthMe": True,
    }
    flags.update(_parse_feature_flags(_claim_path_value(claims, "feature_flags")))
    flags.update(_parse_feature_flags(_claim_path_value(claims, "features")))
    flags.update(_parse_feature_flags(os.getenv("PANTHEON_BFF_FEATURE_FLAGS")))
    return flags


def _epoch_claim_seconds(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _epoch_to_iso(value: Any) -> Optional[str]:
    epoch = _epoch_claim_seconds(value)
    if epoch is None:
        clean = str(value or "").strip()
        return clean or None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_rfc3339(value: Any) -> Optional[datetime]:
    """Best-effort RFC3339/ISO-8601 parse; None on empty or unparseable input.

    Mirrors _get_active_read_store()._parse_rfc3339 so callers in this module resolve a defined
    symbol. Returning None (rather than raising) keeps malformed optional time
    filters from surfacing as 500s — an unparseable bound is simply not applied.
    """
    if value in (None, ""):
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def _sem_session_id(identity: OperatorIdentity) -> str:
    claims = identity.claims if isinstance(identity.claims, dict) else {}
    return _first_nonblank(
        claims.get("sid"),
        claims.get("session_id"),
        claims.get("jti"),
        os.getenv("PANTHEON_SESSION_ID"),
        f"bff-session-{identity.operator_id}",
    )


def _bff_me_session_payload(identity: OperatorIdentity, *, checked_at: str) -> Dict[str, Any]:
    claims = identity.claims if isinstance(identity.claims, dict) else {}
    exp = _epoch_claim_seconds(claims.get("exp"))
    now = time.time()
    freshness_seconds = max(0, int(exp - now)) if exp is not None else None
    session_id = _sem_session_id(identity)
    return {
        "id": session_id,
        "authenticated": True,
        "auth_mode": identity.token_kind,
        "session_kind": _resolve_session_kind(identity),
        "fresh": exp is None or exp > now,
        "freshness_seconds_remaining": freshness_seconds,
        "issued_at": _epoch_to_iso(claims.get("iat")),
        "expires_at": _epoch_to_iso(claims.get("exp")),
        "mfa_verified": identity.mfa_verified,
        "checked_at": checked_at,
    }




def _bff_me_user_payload(identity: OperatorIdentity) -> Dict[str, Any]:
    claims = identity.claims if isinstance(identity.claims, dict) else {}
    claim_caps = _identity_claim_strings(
        identity,
        ["capabilities", "permissions", "scp", "scope"],
    )
    capabilities = _dedupe_nonblank_strings([*claim_caps, *_capabilities_for_identity(identity)])
    display_name = _first_nonblank(
        claims.get("name"),
        claims.get("preferred_username"),
        claims.get("email"),
        identity.operator_id,
    )
    return {
        "id": identity.operator_id,
        "operator_id": identity.operator_id,
        "display_name": display_name,
        "roles": identity.roles,
        "capabilities": capabilities,
        "mfa_verified": identity.mfa_verified,
    }


def _bff_me_tenant_payload(
    identity: OperatorIdentity,
    *,
    requested_tenant: Optional[str],
) -> Dict[str, Any]:
    payload = bff_me_tenant_payload(identity, requested_tenant=requested_tenant)
    if not payload["id"]:
        raise _bff_error(
            403,
            ErrorCode.FORBIDDEN,
            "Tenant access denied",
            "Caller has no tenant scope for this private read",
            precondition_failed="tenant_scope",
            suggestion="Re-authenticate with a tenant-scoped token",
        )
    return payload


# --- _read_surface_and_page_helpers ---
def _read_surface_state() -> str:
    return os.getenv("BFF_READ_SURFACE_STATE", "fresh")


def _meta_staleness() -> Optional[Dict[str, Any]]:
    state = _read_surface_state()
    if state == "fresh":
        return None
    return {
        "served_from": "cache",
        "last_known_at": utc_now(),
    }


def _surface_status() -> Dict[str, Any]:
    state = _read_surface_state()
    if state == "fresh":
        return {"status": "ok"}
    if state in {"degraded", "stale"}:
        return {
            "status": "degraded",
            "staleness": _meta_staleness(),
        }
    if state == "unavailable":
        return {
            "status": "unavailable",
            "staleness": _meta_staleness(),
        }
    return {"status": "ok"}


_LEGACY_LOOP_RUN_SOURCE = "legacy_incident_backfill"
_LOOP_RUN_PROJECTION_SCHEMA = "pantheon.loop-run-projection.v1"


def _loop_run_controller_is_formal(metadata: Mapping[str, Any]) -> bool:
    if str(metadata.get("schema_version") or "") != _LOOP_RUN_PROJECTION_SCHEMA:
        return False
    controller = metadata.get("controller")
    if not isinstance(controller, Mapping):
        return False
    return (
        controller.get("accepted_live") is True
        and str(controller.get("status") or "").strip().lower() == "ready"
        and str(controller.get("mode") or "").strip().lower() == "live"
        and str(controller.get("truth_level") or "").strip().lower() == "canonical_live"
    )


def _dataset_surface_status(
    dataset: str,
    *,
    read_store: Optional[Any] = None,
    snapshot_at: Optional[str] = None,
    has_data: Optional[bool] = None,
    missing_message: Optional[str] = None,
    source: Optional[str] = None,
    service_surface_rules: bool = False,
    **kwargs: Any,
) -> Dict[str, Any]:
    if not service_surface_rules:
        # Default (former main.py) rules: the shared dataset formatter, incident
        # source derivation from the incident port, and no staleness for an
        # unavailable source.
        from ..research.routes.common import format_dataset_surface_status

        resolved_store = _get_active_read_store(read_store)
        if source is None:
            src = reusable_read_snapshot(
                ("persona_dataset_source", id(resolved_store), dataset),
                lambda: getattr(resolved_store, "dataset_source", lambda d: "missing")(dataset),
            ) if resolved_store else "missing"
            if dataset == "incidents":
                p = (
                    getattr(getattr(resolved_store, "lifecycle_telemetry_governance", None), "incidents", None)
                    or getattr(resolved_store, "incident_port", None)
                    or getattr(resolved_store, "incidents", None)
                )
                psrc = getattr(p, "dataset_source", lambda: "missing")() if p else "missing"
                source = "unavailable" if (psrc == "unavailable" or getattr(p, "_last_error", False)) else (psrc if src in (None, "typed_store") else src)
            else:
                source = str(src or "missing")
        res = format_dataset_surface_status(
            dataset,
            snapshot_at=snapshot_at,
            has_data=has_data,
            missing_message=missing_message,
            source=source,
            utc_now=utc_now,
            **kwargs,
        )
        if source in ("unavailable", "missing"):
            res.update(status="unavailable", source=source)
        return res
    surface = dict(_surface_status())
    store = _get_active_read_store(read_store)
    if source is None:
        if store is not None:
            if hasattr(store, "dataset_source") and callable(store.dataset_source):
                source = reusable_read_snapshot(
                    ("persona_dataset_source", id(store), dataset),
                    lambda: store.dataset_source(dataset),
                )
            else:
                source = getattr(store, "source", "missing")
        else:
            source = "missing" 
    surface["source"] = source

    if source == "local_snapshot":
        if surface.get("status") == "ok":
            surface["status"] = "degraded"
        surface["note"] = "Served from local BFF snapshot fallback instead of a backend-owned read store."
        surface["staleness"] = {
            "served_from": "local_snapshot",
            "last_known_at": snapshot_at or utc_now(),
        }
    elif source == _LEGACY_LOOP_RUN_SOURCE:
        surface["status"] = "degraded"
        surface["note"] = (
            "Incident-derived loop reconstruction is a legacy backfill view; "
            "it is not canonical lifecycle-projector or live controller truth."
        )
        surface["projection_mode"] = "backfill"
        surface["accepted_live"] = False
        surface["staleness"] = {
            "served_from": _LEGACY_LOOP_RUN_SOURCE,
            "last_known_at": snapshot_at or utc_now(),
        }
    elif source in ("missing", "unavailable"):
        surface["status"] = "unavailable"
        surface.setdefault(
            "staleness",
            {"served_from": "unverifiable" if source == "missing" else source, "last_known_at": snapshot_at or utc_now()},
        )

    if has_data is False:
        if surface.get("status") == "ok":
            surface["status"] = "unavailable"
        if missing_message:
            surface["message"] = missing_message
        surface.setdefault(
            "staleness",
            {"served_from": "unverifiable", "last_known_at": snapshot_at or utc_now()},
        )

    return surface


def _dataset_source_after_read(dataset: str, *, read_store: Optional[Any] = None) -> str:
    """Return source provenance without repeating a completed backend read."""
    store = _get_active_read_store(read_store)
    if store is None:
        return "missing"
    cached_source = getattr(store, "dataset_source_cached", None)
    if callable(cached_source):
        return str(cached_source(dataset) or "missing")
    return str(store.dataset_source(dataset) or "missing")


def _composed_dataset_surface_status(
    dataset: str,
    records: Sequence[Any],
    *,
    read_store: Optional[Any] = None,
    snapshot_at: str,
    source: str,
    service_surface_rules: bool = False,
) -> Dict[str, Any]:
    surface = _dataset_surface_status(
        dataset,
        read_store=read_store,
        snapshot_at=snapshot_at,
        source=_dataset_source_after_read(dataset, read_store=read_store),
        service_surface_rules=service_surface_rules,
    )
    if records and surface.get("source") == "missing":
        return {
            "status": "ok",
            "source": source,
            "note": "Composed from governed market-persona read-model defaults.",
        }
    return surface


def _read_surface_meta(
    dataset: str,
    surface_key: str,
    *,
    read_store: Optional[Any] = None,
    snapshot_at: Optional[str] = None,
    total: Optional[int] = None,
    surface: Optional[Dict[str, Any]] = None,
    has_data: Optional[bool] = None,
    missing_message: Optional[str] = None,
    degraded_reason: Optional[str] = None,
    unavailable_reason: Optional[str] = None,
    service_surface_rules: bool = False,
) -> Dict[str, Any]:
    snapshot_at = snapshot_at or utc_now()
    surface = surface or _dataset_surface_status(
        dataset,
        read_store=read_store,
        snapshot_at=snapshot_at,
        has_data=has_data,
        missing_message=missing_message,
        service_surface_rules=service_surface_rules,
    )
    meta: Dict[str, Any] = {
        "snapshot_at": snapshot_at,
        "surfaces": {
            surface_key: surface,
        },
    }
    if total is not None:
        meta["total"] = total
    staleness = _meta_staleness()
    if staleness is not None:
        meta["staleness"] = staleness
    label = surface_key.replace("_", " ")
    reason = _surface_degradation_reason(
        surface,
        degraded_reason=degraded_reason or f"{label} is degraded and may be stale.",
        unavailable_reason=unavailable_reason or f"{label} is currently unavailable.",
    )
    if reason is not None:
        meta["degradation"] = {"reason": reason}
    return meta


def _raise_if_read_surface_unavailable(
    surface: Dict[str, Any],
    *,
    label: str,
) -> None:
    if surface.get("status") != "unavailable":
        return
    raise _bff_error(
        503,
        ErrorCode.DEPENDENCY_UNAVAILABLE,
        f"{label} read surface unavailable",
        str(surface.get("message") or surface.get("note") or f"{label} downstream read source is unavailable."),
        precondition_failed="read_surface_unavailable",
        suggestion="Verify the owning service URL and health before retrying this read.",
    )


def _composed_surface_status(
    *,
    snapshot_at: Optional[str] = None,
    available: bool = True,
    missing_message: Optional[str] = None,
) -> Dict[str, Any]:
    surface = dict(_surface_status())
    surface["source"] = "bff_composed"
    if not available:
        if surface.get("status") == "ok":
            surface["status"] = "degraded"
        if missing_message:
            surface["message"] = missing_message
        surface.setdefault(
            "staleness",
            {"served_from": "unverifiable", "last_known_at": snapshot_at or utc_now()},
        )

    return surface


def _performance_ranking_source_surface(
    surface: Dict[str, Any],
    *,
    snapshot_at: str,
) -> Dict[str, Any]:
    """Add the cross-center confidence vocabulary without changing global envelopes."""
    normalized = dict(surface)
    source = str(normalized.get("source") or "unknown")
    status = str(normalized.get("status") or "unavailable")
    normalized["observed_time"] = snapshot_at
    normalized["freshness"] = (
        normalized.get("staleness", {}).get("served_from")
        if isinstance(normalized.get("staleness"), dict)
        else None
    ) or source
    normalized["coverage"] = 0.0 if status == "unavailable" or source == "missing" else 1.0
    normalized["missing_bindings"] = status == "unavailable" or source == "missing"
    return normalized


def _extract_ids_from_item(item: Dict[str, Any], keys: List[str]) -> List[str]:
    extracted = []
    # 檢查 root 級別
    for key in keys:
        val = item.get(key)
        if val:
            if isinstance(val, list):
                extracted.extend([str(v).strip() for v in val if v])
            else:
                extracted.append(str(val).strip())
    # 檢查是否含有 id 欄位 (可能正是這個 entity 本身)
    if "id" in item:
        entity_id = str(item["id"]).strip()
        # 看看是否符合特定 prefix 格式，例如 pool-alpha、persona-xxx 等
        for key in keys:
            if key == "persona_id" and "persona" in entity_id:
                extracted.append(entity_id)
            elif key == "capital_pool_id" and "pool" in entity_id:
                extracted.append(entity_id)
    return list(set(extracted))


def _filter_by_common_identifiers(
    items: List[Dict[str, Any]],
    *,
    persona_id: Optional[str] = None,
    persona: Optional[str] = None,
    runtime_id: Optional[str] = None,
    runtime: Optional[str] = None,
    strategy_id: Optional[str] = None,
    strategy: Optional[str] = None,
    capital_pool_id: Optional[str] = None,
    pool: Optional[str] = None,
    sleeve_id: Optional[str] = None,
    sleeve: Optional[str] = None,
    artifact_id: Optional[str] = None,
    artifact: Optional[str] = None,
    broker_id: Optional[str] = None,
    broker: Optional[str] = None,
    stage: Optional[str] = None,
    period: Optional[str] = None,
    as_of: Optional[str] = None,
) -> List[Dict[str, Any]]:
    # 合併 query 參數值
    persona_id = _resolve_param(persona_id)
    persona = _resolve_param(persona)
    runtime_id = _resolve_param(runtime_id)
    runtime = _resolve_param(runtime)
    strategy_id = _resolve_param(strategy_id)
    strategy = _resolve_param(strategy)
    capital_pool_id = _resolve_param(capital_pool_id)
    pool = _resolve_param(pool)
    sleeve_id = _resolve_param(sleeve_id)
    sleeve = _resolve_param(sleeve)
    artifact_id = _resolve_param(artifact_id)
    artifact = _resolve_param(artifact)
    broker_id = _resolve_param(broker_id)
    broker = _resolve_param(broker)
    stage = _resolve_param(stage)
    period = _resolve_param(period)
    as_of = _resolve_param(as_of)

    p_id = persona_id or persona
    r_id = runtime_id or runtime
    s_id = strategy_id or strategy
    cp_id = capital_pool_id or pool
    sl_id = sleeve_id or sleeve
    art_id = artifact_id or artifact
    bk_id = broker_id or broker

    filtered = []
    for item in items:
        # 取出該項目內可能包含的各種 ID
        item_persona_ids = _extract_ids_from_item(item, ["persona_id", "personaId", "persona_ids", "persona"])
        item_runtime_ids = _extract_ids_from_item(item, ["runtime_id", "runtimeId", "runtime_ids", "runtime"])
        item_strategy_ids = _extract_ids_from_item(item, ["strategy_id", "strategyId", "strategy_ids", "strategy"])
        item_pool_ids = _extract_ids_from_item(item, ["capital_pool_id", "capitalPoolId", "capital_pool_ids", "pool_id", "pool_ids", "pool"])
        item_sleeve_ids = _extract_ids_from_item(item, ["sleeve_id", "sleeveId", "sleeve_ids", "sleeve"])
        item_artifact_ids = _extract_ids_from_item(item, ["artifact_id", "artifactId", "artifact_ids", "artifact"])
        item_broker_ids = _extract_ids_from_item(item, ["broker_id", "brokerId", "broker_ids", "broker"])

        # 額外支援在 source_refs, target 或 links 中查找
        source_refs = item.get("source_refs") or {}
        if isinstance(source_refs, dict):
            if "persona_ids" in source_refs:
                item_persona_ids.extend(source_refs["persona_ids"])
            if "runtime_ids" in source_refs:
                item_runtime_ids.extend(source_refs["runtime_ids"])
            if "strategy_ids" in source_refs:
                item_strategy_ids.extend(source_refs["strategy_ids"])
            if "capital_pool_ids" in source_refs:
                item_pool_ids.extend(source_refs["capital_pool_ids"])

        target = item.get("target") or {}
        if isinstance(target, dict):
            t_type = target.get("type")
            t_id = target.get("id")
            if t_type == "persona" and t_id:
                item_persona_ids.append(t_id)

        # 進行匹配 (如果 filter parameter 有給，則 item 的 ID 必須符合)
        if p_id and not any(str(p_id).strip() == str(val).strip() for val in item_persona_ids):
            continue
        if r_id and not any(str(r_id).strip() == str(val).strip() for val in item_runtime_ids):
            continue
        if s_id and not any(str(s_id).strip() == str(val).strip() for val in item_strategy_ids):
            continue
        if cp_id and not any(str(cp_id).strip() == str(val).strip() for val in item_pool_ids):
            continue
        if sl_id and not any(str(sl_id).strip() == str(val).strip() for val in item_sleeve_ids):
            continue
        if art_id and not any(str(art_id).strip() == str(val).strip() for val in item_artifact_ids):
            continue
        if bk_id and not any(str(bk_id).strip() == str(val).strip() for val in item_broker_ids):
            continue

        # stage, period, as_of 匹配
        item_stage = item.get("stage") or item.get("lifecycle_state") or item.get("status")
        if stage and str(item_stage).strip().lower() != str(stage).strip().lower():
            continue

        item_period = item.get("period")
        if period and str(item_period).strip().lower() != str(period).strip().lower():
            continue

        # as_of 可以檢查 meta 或是 item_as_of
        item_as_of = item.get("as_of") or item.get("observed_at") or item.get("collected_at")
        if as_of and str(item_as_of).strip() != str(as_of).strip():
            continue

        filtered.append(item)
    return filtered


_INCIDENT_SEVERITY_MAP = {
    "critical": "sev1",
    "high": "sev1",
    "medium": "sev2",
    "low": "sev3",
    "sev1": "sev1",
    "sev2": "sev2",
    "sev3": "sev3",
}

_KILL_SWITCH_STATUS_MAP = {
    "armed": "armed",
    "off": "armed",
    "normal": "armed",
    "triggered": "triggered",
    "guarded": "triggered",
    "risk_off": "triggered",
    "cooling_down": "cooling_down",
    "cooldown": "cooling_down",
    "paused": "cooling_down",
}

_ACTION_DRAWER_PRIMARY_ALLOWED_ACTIONS = {
    "canPause": True,
    "canRiskOff": True,
    "canLiquidateAll": False,
    "canHardRollback": False,
    "canIssueSafeMode": True,
}


def _incident_home_severity(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    return _INCIDENT_SEVERITY_MAP.get(str(value).strip().lower(), str(value))


def _project_incident_home_item(incident: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "incident_id": incident.get("incident_id"),
        "title": incident.get("title"),
        "severity": _incident_home_severity(incident.get("severity")),
        "status": incident.get("status"),
        "artifact_id": incident.get("artifact_id"),
        "opened_at": incident.get("opened_at") or incident.get("created_at"),
        "resolved_at": incident.get("resolved_at"),
    }


def _project_incident_detail_incident(incident: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "incident_id": incident.get("incident_id"),
        "title": incident.get("title"),
        "severity": _incident_home_severity(incident.get("severity")),
        "status": incident.get("status"),
        "artifact_id": incident.get("artifact_id"),
        "artifact_version": incident.get("artifact_version"),
        "runtime_id": incident.get("runtime_id"),
        "trace_id": incident.get("trace_id"),
        "opened_at": incident.get("opened_at") or incident.get("created_at"),
    }


def _project_affected_binding(
    binding: Dict[str, Any],
    incident: Dict[str, Any],
    runtime_binding: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    raw_stage = (
        incident.get("deployment_stage")
        or binding.get("stage")
        or binding.get("deployment_stage")
        or (runtime_binding or {}).get("deployment_stage")
        or binding.get("allowed_deployment_scope")
    )
    stage = str(raw_stage or "").strip().lower()
    if stage not in {"paper", "live"}:
        stage = "paper"

    return {
        "binding_id": binding.get("id") or binding.get("binding_id"),
        "persona_id": binding.get("persona_id"),
        "capital_pool_id": binding.get("capital_pool_id"),
        "stage": stage,
        "binding_status": binding.get("binding_status") or binding.get("status"),
    }


def _project_affected_bindings(
    incident: Dict[str, Any],
    runtime_binding: Optional[Dict[str, Any]],
) -> tuple[List[Dict[str, Any]], bool]:
    candidate_ids: List[str] = []
    for value in [
        incident.get("persona_capital_binding_id"),
        (runtime_binding or {}).get("persona_capital_binding_id"),
    ]:
        if value in (None, ""):
            continue
        string_value = str(value)
        if string_value not in candidate_ids:
            candidate_ids.append(string_value)

    affected_bindings: List[Dict[str, Any]] = []
    for binding_id in candidate_ids:
        binding = _get_active_read_store().get_binding(binding_id)
        if not binding:
            continue
        affected_bindings.append(
            _project_affected_binding(binding, incident, runtime_binding)
        )

    return affected_bindings, bool(candidate_ids)


def _default_incident_allowed_actions() -> Dict[str, bool]:
    return {
        "canPause": False,
        "canRiskOff": False,
        "canLiquidateAll": False,
        "canHardRollback": False,
        "canIssueSafeMode": False,
        "canOpenActionDrawer": False,
    }


def _derive_incident_allowed_actions(
    identity: OperatorIdentity,
    incident: Dict[str, Any],
) -> Dict[str, bool]:
    actions = _default_incident_allowed_actions()
    incident_status = str(incident.get("status") or "").lower()
    runtime_id = incident.get("runtime_id")
    if incident_status not in {"open", "in_progress"} or not runtime_id:
        return actions

    if not {"operator", "admin"}.intersection(identity.roles):
        return actions

    actions["canPause"] = True
    actions["canRiskOff"] = True
    actions["canIssueSafeMode"] = True
    actions["canOpenActionDrawer"] = True
    return actions


def _decode_page_token(page_token: Optional[str]) -> int:
    if page_token in (None, ""):
        return 0
    try:
        offset = int(page_token)
    except (TypeError, ValueError) as exc:
        raise _bff_error(
            422,
            ErrorCode.VALIDATION_FAILED,
            "Invalid page_token",
            "page_token must be a non-negative integer offset",
        ) from exc
    if offset < 0:
        raise _bff_error(
            422,
            ErrorCode.VALIDATION_FAILED,
            "Invalid page_token",
            "page_token must be a non-negative integer offset",
        )
    return offset


def _page_slice(items: List[Dict[str, Any]], page_token: Optional[str], page_size: int) -> tuple[List[Dict[str, Any]], Optional[str]]:
    start = _decode_page_token(page_token)
    end = start + page_size
    next_page_token = str(end) if end < len(items) else None
    return items[start:end], next_page_token


_RUNTIME_STATE_SORT_FIELDS = {"last_updated_at", "runtime_id", "deployment_stage", "status"}


# --- _management_number_helpers ---
def _management_number(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _management_avg(values: List[float]) -> Optional[float]:
    return round(sum(values) / len(values), 6) if values else None


def _management_count_by(records: List[Dict[str, Any]], field: str) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for record in records:
        value = str(record.get(field) or "unknown").strip() or "unknown"
        counts[value] = counts.get(value, 0) + 1
    return counts


_TRADING_PULSE_DRIFT_BREACH_STATUSES = {"breached", "blocked", "critical", "fail", "failed"}
_TRADING_PULSE_DRIFT_WATCH_STATUSES = {"degraded", "warn", "warning", "watch"}


def _management_json_clone(value: Any) -> Any:
    return json.loads(json.dumps(value))


_MANAGEMENT_CAMEL_KEY_RE = re.compile(r"[A-Z]")


def _management_camel_to_snake_key(value: str) -> str:
    value = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", value)
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value)
    return value.lower()


def _management_prune_camel_aliases(value: Any) -> Any:
    """Keep snake_case when a dict carries both snake_case and camelCase aliases."""
    if isinstance(value, list):
        return [_management_prune_camel_aliases(item) for item in value]
    if not isinstance(value, dict):
        return value
    keys = {key for key in value if isinstance(key, str)}
    pruned: Dict[str, Any] = {}
    for key, nested in value.items():
        if isinstance(key, str) and _MANAGEMENT_CAMEL_KEY_RE.search(key):
            snake_key = _management_camel_to_snake_key(key)
            if snake_key in keys:
                continue
        pruned[key] = _management_prune_camel_aliases(nested)
    return pruned


# --- _management_evidence_public_item ---
def _management_evidence_public_item(item: Dict[str, Any]) -> Dict[str, Any]:
    """One mapping for list, detail and persona surfaces (single owner: management_read_models)."""
    from ..management_read_models.service import _management_evidence_public_item as _one

    return _one(item)


# --- _request_dry_run_requested ---
def _truthy_header(value: Optional[str]) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _request_dry_run_requested(explicit_header: Optional[str] = None) -> bool:
    return _truthy_header(explicit_header) or bool(_REQUEST_DRY_RUN_CONTEXT.get())


def _dry_run_success_response(
    data: Dict[str, Any],
    *,
    status_code: int = 200,
    snapshot_at: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    evidence_kind: Optional[str] = None,
    extra_meta: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
) -> JSONResponse:
    meta: Dict[str, Any] = {
        "snapshot_at": snapshot_at or utc_now(),
        "dryRun": True,
        "durable": False,
        "liveCapitalSideEffects": False,
    }
    if idempotency_key:
        meta["idempotency"] = {
            "key": idempotency_key,
            "idempotencyKey": idempotency_key,
            "replayed": False,
        }
    if evidence_kind:
        meta["evidenceKind"] = evidence_kind
        meta["evidence_kind"] = evidence_kind
    if extra_meta:
        meta.update(extra_meta)
    return JSONResponse(
        status_code=status_code,
        content=jsonable_encoder({"data": data, "meta": meta}),
        headers=headers,
    )


# --- _ppl_alloc_009_paper_capital_context ---
def _ppl_alloc_009_paper_capital_context(
    *,
    persona_id: str,
    ranking_item: Dict[str, Any],
) -> Dict[str, Any]:
    binding_ids = {
        str(value or "").strip()
        for value in ranking_item.get("binding_ids") or []
        if str(value or "").strip()
    }
    bindings = [
        binding
        for binding in _get_active_read_store().list_bindings(
            persona_id=persona_id,
            role="paper_owner",
        )
        if str(binding.get("status") or binding.get("validity") or "").strip().lower()
        in {"active", "ready", "bound"}
        and str(binding.get("allowed_deployment_scope") or "").strip().lower()
        == "paper"
        and not str(binding.get("capital_sleeve_id") or "").strip()
        and (
            not binding_ids
            or str(binding.get("binding_id") or binding.get("id") or "").strip()
            in binding_ids
        )
    ]
    if len(bindings) != 1:
        raise _bff_error(
            422,
            ErrorCode.VALIDATION_FAILED,
            "Paper allocation binding is not authoritative",
            (
                "The ranked Persona must resolve to exactly one active "
                "paper_owner binding with no capital sleeve."
            ),
            precondition_failed="paper_owner_binding",
        )
    binding = bindings[0]
    binding_id = str(binding.get("binding_id") or binding.get("id") or "").strip()
    pool_id = str(binding.get("capital_pool_id") or "").strip()
    pool = _get_active_read_store().get_capital_pool(pool_id)
    metadata = (
        pool.get("metadata")
        if isinstance(pool, dict) and isinstance(pool.get("metadata"), dict)
        else {}
    )
    if (
        not isinstance(pool, dict)
        or str(pool.get("status") or "").strip().lower() != "active"
        or metadata.get("internal") is not True
        or str(metadata.get("execution_context") or "").strip().lower() != "paper"
        or str(metadata.get("persona_id") or "").strip() != persona_id
    ):
        raise _bff_error(
            422,
            ErrorCode.VALIDATION_FAILED,
            "Paper allocation pool is not authoritative",
            (
                "The paper_owner binding must resolve to the active internal "
                "paper pool provisioned for the same Persona."
            ),
            precondition_failed="paper_capital_pool",
        )

    allocations = _get_active_read_store().list_capital_allocations(
        capital_pool_id=pool_id,
        persona_id=persona_id,
    )
    if len(allocations) > 1:
        raise _bff_error(
            409,
            ErrorCode.RESOURCE_CONFLICT,
            "Paper allocation identity is ambiguous",
            "More than one authoritative Capital allocation matched the paper identity.",
            precondition_failed="paper_allocation_identity",
        )
    current_weight = 0.0
    if allocations:
        allocation = allocations[0]
        if (
            str(allocation.get("capital_scope") or "").strip().lower()
            != "paper_ledger"
            or str(allocation.get("binding_id") or "").strip() != binding_id
            or str(allocation.get("capital_sleeve_id") or "").strip()
        ):
            raise _bff_error(
                409,
                ErrorCode.RESOURCE_CONFLICT,
                "Paper allocation identity is inconsistent",
                "The existing Capital allocation does not match the governed paper binding.",
                precondition_failed="paper_allocation_identity",
            )
        try:
            current_weight = float(allocation.get("current_weight") or 0.0)
        except (TypeError, ValueError) as exc:
            raise _bff_error(
                409,
                ErrorCode.RESOURCE_CONFLICT,
                "Paper allocation baseline is invalid",
                "Capital returned a non-numeric paper allocation weight.",
                precondition_failed="paper_allocation_baseline",
            ) from exc

    return {
        "capital_pool_id": pool_id,
        "binding_id": binding_id,
        "current_weight": current_weight,
    }


# --- _strategy_and_persona_overlay_helpers ---
_STRATEGY_BFF_LIFECYCLE_MAP = {
    "draft": "draft",
    "candidate": "review",
    "review": "review",
    "approved": "approved",
    "active": "deployed",
    "deployed": "deployed",
    "paused": "paused",
    "retired": "retired",
    "archived": "retired",
    "paper": "paper_running",
    "paper_running": "paper_running",
    "canary": "canary_running",
    "canary_running": "canary_running",
    "canary_authorized_not_started": "canary_authorized_not_started",
    "live": "live_running",
    "live_running": "live_running",
    "needs_human_approval": "needs_human_approval",
    "rollback_required": "rollback_required",
    "stopped": "stopped",
    "failed": "failed",
    "provisioning": "provisioning",
    "provisioning_failed": "failed",
    # StrategyLifecycleState terminal decisions
    # (services/research/strategy_spec/models.py).
    "rejected": "retired",
    "superseded": "retired",
    # PersonaLifecycleState capability ladder
    # (services/control-plane/persona/persona_registry.py). A ladder stage
    # grants capabilities; it does not say a runtime is running, so each
    # stage projects as itself.
    "research_only": "research_only",
    "consultable": "consultable",
    "paper_owner": "paper_owner",
    "live_owner": "live_owner",
    "frozen": "frozen",
    # Persona administrative status
    # (services/control-plane/persona/persona_registry.schema.json).
    "suspended": "suspended",
}

# Projected Persona states that must never be shown as running, whatever
# runtime, binding or capital stage is attached.
_PERSONA_NON_RUNNING_PROJECTED_STATES = frozenset({"frozen", "suspended", "retired"})

_PERSONA_OPERATIONAL_LIFECYCLE_STATES = frozenset({
    "active",
    "deployed",
    "ready",
    "running",
    "paper",
    "paper_running",
    "paper_owner",
    "canary",
    "canary_running",
    "canary_owner",
    "live",
    "live_running",
    "live_owner",
})


def _is_persona_lifecycle_operational(value: Any) -> bool:
    return str(value or "").strip().lower() in _PERSONA_OPERATIONAL_LIFECYCLE_STATES


_STRATEGY_BFF_RISK_MAP = {
    "info": "info",
    "low": "low",
    "medium": "medium",
    "moderate": "medium",
    "high": "high",
    "critical": "critical",
}

_STRATEGY_PERSONA_BFF_IDEMPOTENCY: Dict[str, Dict[str, Any]] = {}
_STRATEGY_SEED_REPLICATION_BFF_IDEMPOTENCY: Dict[str, Dict[str, Any]] = {}
_STRATEGY_SEED_REVIEW_BFF_IDEMPOTENCY: Dict[str, Dict[str, Any]] = {}
_PERSONA_PROVISIONING_STORE = None
_PERSONA_PROVISIONING_STORE_LOCK = threading.Lock()
_PERSONA_PROVISIONING_RECONCILER_TASK: Optional[asyncio.Task[Any]] = None
_PERSONA_FIRST_EVALUATION_WORKFLOW_ID = "pantheon.persona.first-evaluation"


# --- _normalize_lifecycle_state ---
def _normalize_lifecycle_state(value: Any) -> str:
    text = str(value or "").strip().lower()
    return _STRATEGY_BFF_LIFECYCLE_MAP.get(text, "draft")


# --- _normalize_risk_level ---
def _normalize_risk_level(value: Any) -> str:
    text = str(value or "").strip().lower()
    return _STRATEGY_BFF_RISK_MAP.get(text, "medium")


# --- _persona_fleet_runtime_matches ---
def _persona_fleet_runtime_matches(
    runtime_binding: Dict[str, Any],
    *,
    binding_ids: set[str],
    capital_pool_ids: set[str],
    runtime_refs: set[str],
    persona_id: Optional[str] = None,
    plan_ids: Optional[set[str]] = None,
    plans_by_id: Optional[Mapping[str, Dict[str, Any]]] = None,
) -> bool:
    runtime_ids = {
        str(runtime_binding.get(key) or "").strip()
        for key in ("id", "binding_id", "runtime_binding_id", "runtime_id")
    }
    runtime_ids.discard("")
    if runtime_ids.intersection(runtime_refs):
        return True

    clean_persona_id = str(persona_id or "").strip()
    if clean_persona_id:
        rb_meta = runtime_binding.get("metadata") if isinstance(runtime_binding.get("metadata"), Mapping) else {}
        rb_persona_id = str(runtime_binding.get("persona_id") or rb_meta.get("persona_id") or "").strip()
        if rb_persona_id and rb_persona_id == clean_persona_id:
            return True

    persona_binding_id = str(runtime_binding.get("persona_capital_binding_id") or "").strip()
    if persona_binding_id and persona_binding_id in binding_ids:
        return True

    capital_pool_id = str(runtime_binding.get("capital_pool_id") or "").strip()
    if capital_pool_id and capital_pool_id in capital_pool_ids:
        return True

    plan_id = str(runtime_binding.get("plan_id") or runtime_binding.get("deployment_plan_id") or "").strip()
    if plan_id:
        if plan_ids and plan_id in plan_ids:
            return True
        if not binding_ids and not capital_pool_ids:
            return False
        if plans_by_id is not None:
            plan = plans_by_id.get(plan_id) or {}
        else:
            plan = _get_active_read_store().get_deployment_plan(plan_id) or {}
        plan_binding_ids = {
            str(value).strip()
            for value in (plan.get("binding_ids") or [])
            if str(value).strip()
        }
        if plan_binding_ids.intersection(binding_ids):
            return True
        plan_pool_id = str(plan.get("capital_pool_id") or plan.get("target_pool_id") or "").strip()
        if plan_pool_id and plan_pool_id in capital_pool_ids:
            return True

    return False


# --- _human_inbox_priority_helpers ---
_HUMAN_INBOX_PRIORITY_RANK = {
    "critical": 4,
    "high": 3,
    "medium": 2,
    "low": 1,
    "unknown": 0,
}
_HIQ_BACKLOG_DEFAULT_KINDS = {"hiq_sentinel", "risk_breach"}
_HIQ_BACKLOG_DEFAULT_STATUSES = {"pending", "escalated", "open", "active", "in_progress"}


def _human_inbox_csv_filter(value: Optional[str]) -> Optional[set[str]]:
    if not value:
        return None
    requested = {part.strip().lower() for part in value.split(",") if part.strip()}
    return requested or None


def _human_inbox_priority(value: Any, *, fallback: str = "medium") -> str:
    normalized = str(value or "").strip().lower()
    if normalized in _HUMAN_INBOX_PRIORITY_RANK:
        return normalized
    if normalized in {"sev1", "p0"}:
        return "critical"
    if normalized in {"sev2", "p1"}:
        return "high"
    if normalized in {"sev3", "p2"}:
        return "medium"
    return fallback


# --- _human_inbox_sanitize_promotion_snapshot ---
def _human_inbox_sanitize_promotion_snapshot(
    command: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    if not _human_inbox_trusted_promotion_submission(command):
        return None
    params = command.get("params") if isinstance(command.get("params"), dict) else {}
    recommendation_id = _human_inbox_promotion_recommendation_id(command)
    expected_quarter = str(_promotion_review_quarter_from_id(recommendation_id) or "").upper()
    persona_id = str(params.get("persona_id") or "").strip()
    action_id = str(
        params.get("recommendation_action_id")
        or params.get("recommendationActionId")
        or ""
    ).strip()
    raw_snapshot = params.get("source_recommendation")
    if raw_snapshot is not None and not isinstance(raw_snapshot, dict):
        return None
    raw = raw_snapshot if isinstance(raw_snapshot, dict) else {}

    for snapshot_id in (raw.get("id"), raw.get("recommendation_id")):
        if snapshot_id not in (None, "") and str(snapshot_id).strip() != recommendation_id:
            return None
    snapshot_quarter = str(raw.get("quarter") or expected_quarter).strip().upper()
    snapshot_persona = str(raw.get("persona_id") or persona_id).strip()
    snapshot_action = str(raw.get("action_id") or action_id).strip()
    if (
        snapshot_quarter != expected_quarter
        or snapshot_persona != persona_id
        or snapshot_action != action_id
    ):
        return None
    params_snapshot_id = str(params.get("ranking_snapshot_id") or "").strip()
    raw_snapshot_id = str(raw.get("ranking_snapshot_id") or "").strip()
    if params_snapshot_id and raw_snapshot_id != params_snapshot_id:
        return None

    sanitized: Dict[str, Any] = {}
    for key in _HUMAN_INBOX_PROMOTION_SNAPSHOT_SCALARS:
        value = raw.get(key)
        if value is None or isinstance(value, (dict, list)):
            continue
        sanitized[key] = value
    for key in _HUMAN_INBOX_PROMOTION_SNAPSHOT_STRING_LISTS:
        value = raw.get(key)
        if isinstance(value, list):
            sanitized[key] = [str(item) for item in value if isinstance(item, (str, int, float))]
    for key in ("components", "metrics"):
        value = raw.get(key)
        if isinstance(value, dict):
            sanitized[key] = {
                str(metric): number
                for metric, number in value.items()
                if isinstance(number, (int, float)) and not isinstance(number, bool)
            }

    sanitized.update(
        {
            "id": recommendation_id,
            "recommendation_id": recommendation_id,
            "quarter": expected_quarter,
            "persona_id": persona_id,
            "action_id": action_id,
            "name": sanitized.get("name") or params.get("persona_name") or persona_id,
            "priority": sanitized.get("priority") or params.get("priority") or "high",
            "risk_level": sanitized.get("risk_level") or params.get("risk_level") or "high",
            "rationale": sanitized.get("rationale")
            or params.get("rationale")
            or "Submitted ranking recommendation requires Human Gate review.",
            # Evidence bodies are request-scoped and may contain privileged
            # material. Never replay arbitrary command params onto a read row.
            "evidence_refs": [],
            "evidence_ref_ids": [],
        }
    )
    if params_snapshot_id:
        sanitized["ranking_snapshot_id"] = params_snapshot_id
    review_revision_id = _promotion_review_record_revision_id(command)
    if not review_revision_id:
        return None
    sanitized["review_id"] = review_revision_id
    sanitized["promotion_review_id"] = review_revision_id
    stage_from = str(params.get("stage_from") or sanitized.get("stage") or sanitized.get("state") or "").strip()
    if stage_from:
        sanitized.setdefault("stage", stage_from)
        sanitized.setdefault("state", stage_from)
    expected_path = _promotion_review_stage_path(sanitized)
    for param_key, path_key in (
        ("stage_from", "from_stage"),
        ("stage_to", "target_stage"),
        ("review_kind", "review_kind"),
    ):
        value = str(params.get(param_key) or "").strip()
        if value and value != str(expected_path.get(path_key) or ""):
            return None
    return sanitized


# --- _human_inbox_decision_recommendation_id ---
def _human_inbox_decision_recommendation_id(command: Dict[str, Any]) -> str:
    command_type = str(command.get("type") or "")
    if command_type not in {
        "HumanGateApprove",
        "HumanGateReject",
    }:
        return ""
    target = command.get("target") if isinstance(command.get("target"), dict) else {}
    if target.get("type") != ObjectType.HUMAN_GATE_ITEM.value:
        return ""
    params = command.get("params") if isinstance(command.get("params"), dict) else {}
    raw_target_id = str(target.get("id") or "").strip()
    review_revision_id = _promotion_review_clean_id(raw_target_id)
    if (
        not review_revision_id
        or raw_target_id != _promotion_review_target_id(review_revision_id)
    ):
        return ""
    recommendation_id = str(
        params.get("recommendation_id")
        or params.get("recommendationId")
        or _promotion_review_revision_recommendation_id(review_revision_id)
    ).strip()
    if (
        not recommendation_id
        or _promotion_review_revision_recommendation_id(review_revision_id)
        != recommendation_id
    ):
        return ""
    for key in (
        "human_gate_item_id",
        "humanGateItemId",
        "review_id",
        "reviewId",
        "promotion_review_id",
        "promotionReviewId",
    ):
        alias = params.get(key)
        if (
            alias not in (None, "")
            and _promotion_review_clean_id(alias) != review_revision_id
        ):
            return ""
    for key in ("recommendation_id", "recommendationId"):
        alias = params.get(key)
        if alias not in (None, "") and str(alias).strip() != recommendation_id:
            return ""
    ranking_snapshot_id = str(params.get("ranking_snapshot_id") or "").strip()
    if ranking_snapshot_id:
        if review_revision_id != _promotion_review_revision_id(
            recommendation_id,
            ranking_snapshot_id,
        ):
            return ""
    elif review_revision_id != recommendation_id:
        # A revision-aware decision without its snapshot lineage is unsafe.
        return ""
    return review_revision_id


# --- _human_inbox_decision_projection_from_record ---
def _human_inbox_decision_projection_from_record(command: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if str(command.get("status") or "").strip().lower() in _HUMAN_INBOX_INACTIVE_COMMAND_STATUSES:
        return None
    review_revision_id = _human_inbox_decision_recommendation_id(command)
    if not review_revision_id:
        return None
    params = command.get("params") if isinstance(command.get("params"), dict) else {}
    decision = str(params.get("decision") or "").strip().lower()
    if decision not in _PROMOTION_REVIEW_DECISIONS:
        return None
    command_type = str(command.get("type") or "")
    if command_type == "HumanGateReject" and decision != "reject":
        return None
    if command_type == "HumanGateApprove" and decision not in {
        "approve",
        "approve_with_conditions",
    }:
        return None
    audit = command.get("audit") if isinstance(command.get("audit"), dict) else {}
    projection: Dict[str, Any] = {
        "decision": decision,
        "decision_status": "accepted",
        "command_id": command.get("command_id"),
        "commandId": command.get("command_id"),
        "receipt_id": command.get("command_id"),
        "submitted_at": command.get("submitted_at"),
        "decided_at": command.get("submitted_at"),
        "decided_by": audit.get("operator_id") or audit.get("actor") or audit.get("actor_id"),
        "command_status": command.get("status"),
        "review_id": review_revision_id,
        "promotion_review_id": review_revision_id,
        "recommendation_id": params.get("recommendation_id")
        or params.get("recommendationId")
        or _promotion_review_revision_recommendation_id(
            review_revision_id
        ),
        "ranking_snapshot_id": params.get("ranking_snapshot_id"),
        "live_capital_mutation": False,
        "requires_human_gate_decision": True,
    }
    rationale = params.get("rationale") or params.get("reason") or params.get("rejection_reason") or params.get("memo")
    if rationale not in (None, ""):
        projection["rationale"] = rationale
    if "conditions" in params:
        projection["conditions"] = _management_json_clone(params.get("conditions"))
    return projection


# --- _submitted_promotion_review_record_from_command ---
def _submitted_promotion_review_record_from_command(
    command: Dict[str, Any],
    *,
    decision: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Project one trusted durable submission without rebuilding PM12 reads."""
    recommendation = _human_inbox_sanitize_promotion_snapshot(command)
    if recommendation is None:
        return None
    recommendation_id = str(recommendation["recommendation_id"])
    review_id = _promotion_review_record_revision_id(command)
    if not review_id:
        return None
    return _human_inbox_promotion_review_from_projection(
        recommendation,
        submission=_human_inbox_submission_projection_from_record(command, recommendation_id),
        decision=decision,
    )


# --- _submitted_promotion_review_records ---
def _submitted_promotion_review_records(
    identity: OperatorIdentity,
    *,
    snapshot_at: str,
) -> List[Dict[str, Any]]:
    del identity, snapshot_at  # Projection is identity-stable; evidence is always stripped.
    submissions: Dict[str, Dict[str, Any]] = {}
    decisions: Dict[str, Dict[str, Any]] = {}
    # One command-log read per aggregate, regardless of submitted row count.
    for command in _get_active_command_store()._get_all_commands():
        if command.get("type") == "QuarterlyRankingRecommendationSubmit":
            recommendation = _human_inbox_sanitize_promotion_snapshot(command)
            if recommendation is not None:
                review_id = _promotion_review_record_revision_id(command)
                if review_id:
                    submissions[review_id] = command
            continue
        review_id = _human_inbox_decision_recommendation_id(command)
        decision = _human_inbox_decision_projection_from_record(command)
        if review_id and decision is not None:
            decisions[review_id] = decision

    records: List[Dict[str, Any]] = []
    for review_id, command in submissions.items():
        review = _submitted_promotion_review_record_from_command(
            command,
            decision=decisions.get(review_id),
        )
        if review is not None:
            records.append(review)
    return records


# --- _persona_first_evaluation_readback_timeout_seconds ---
def _persona_first_evaluation_readback_timeout_seconds() -> float:
    raw = os.getenv(
        "PANTHEON_PERSONA_FIRST_EVALUATION_READBACK_TIMEOUT_SECONDS",
        "15",
    ).strip()
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 15.0


# --- _openclaw_agent_reconcile_request ---
def _openclaw_agent_reconcile_request(
    persona: Dict[str, Any],
    *,
    reason: str,
    route_policy: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    persona_id = str(persona.get("persona_id") or persona.get("id") or "").strip()
    request: Dict[str, Any] = {
        "status": "pending",
        "reason": reason,
        "agent_id": persona_id,
        "model_id": f"openclaw/{persona_id}" if persona_id else "",
        "consumer": "scripts/openclaw-sync-persona-agents.py",
    }
    if callable(build_persona_runtime_profile):
        try:
            profile = build_persona_runtime_profile(persona, route_policy=route_policy).to_dict()
        except ValueError as exc:
            log.warning("Validation error in runtime profile generation for %s: %s", persona_id, exc)
            request.update({
                "status": "blocked",
                "blocked_reason": "invalid_persona_runtime_profile_inputs",
                "repair_action": "fix_persona_runtime_profile",
            })
            return request
        except Exception as exc:
            log.warning("Unexpected error generating runtime profile for %s: %s", persona_id, exc)
            request.update({
                "status": "blocked",
                "blocked_reason": "runtime_profile_generation_failed",
                "repair_action": "check_persona_runtime_profile_inputs",
            })
            return request
    else:
        profile = {}
    routing = dict(profile.get("model_routing") or {})
    if routing.get("status") != "ready":
        request.update({
            "status": "blocked",
            "blocked_reason": routing.get("blocked_reason") or routing.get("reason") or "model_routing_degraded",
            "repair_action": "fix_persona_route_policy_or_provider_pool",
        })
    request.update({
        "workspace_ref": profile.get("workspace_ref"),
        "sync_generation": profile.get("sync_generation"),
        "model_routing": routing,
    })
    return request


# --- _persona_provisioning_metadata ---
def _persona_provisioning_metadata(
    record: ProvisioningRecord,
    *,
    ids: Any,
    payload: Mapping[str, Any],
    owner: str,
    archetype: str,
    risk: str,
    mandate: Optional[str],
    strategy_family: Optional[str],
    traits: Optional[Dict[str, Any]],
    lifecycle_state: str,
) -> Dict[str, Any]:
    paper_ledger_id = f"paper-ledger-{ids.token}"
    runtime_binding_id = str(record.references.get("runtime_binding_id") or "").strip()
    runtime_id = str(record.references.get("runtime_id") or "").strip()
    metadata: Dict[str, Any] = {
        "owner": owner,
        "archetype": archetype,
        "risk_level": risk,
        "mandate": mandate,
        "strategy_family": strategy_family,
        "description": payload.get("description"),
        "memo": payload.get("memo"),
        "tenant_id": record.tenant_id,
        "provisioning_idempotency_key": record.idempotency_key,
        "provisioning_request_hash": record.request_hash,
        "provisioning_state": record.state,
        "provisioning_step": record.current_step,
        "initial_mode": "paper",
        "execution_mode": "paper",
        "capital_mode": "paper",
        "paper_ledger_id": paper_ledger_id,
        "paper_ledger": {
            "id": paper_ledger_id,
            "mode": "paper",
            "persona_id": record.persona_id,
            "is_isolated": True,
            "benchmark_budget": payload.get("budget"),
        },
        # Internal canonical paper pool.  Public DTO projection intentionally
        # keeps capitalPoolId empty in paper mode.
        "legacy_paper_capital_pool_id": ids.capital_pool_id,
        "internal_paper_capital_pool_id": ids.capital_pool_id,
        "persona_capital_binding_id": ids.persona_capital_binding_id,
        "registry_id": ids.registry_id,
        "approval_decision_id": ids.approval_decision_id,
        "deployment_plan_id": ids.deployment_plan_id,
        "deployment_saga_id": ids.deployment_saga_id,
        "deployment_stage": "paper",
        "paper_runtime_state": (
            "running"
            if lifecycle_state == "paper_running"
            else "retired" if lifecycle_state == "retired"
            else "failed" if lifecycle_state == "provisioning_failed" else "provisioning"
        ),
        "live_capital_enabled": False,
        "live_write_enabled": False,
        "order_side_effects_allowed": False,
        "capital_side_effects_allowed": False,
        "governance_required": True,
        "recommended_governance_action": "none",
        "data_source_status": payload.get("dataSourceStatus")
        or payload.get("data_source_status")
        or {
            "state": "paper_readback_pending",
            "provider_count": len(payload.get("dataSources") or payload.get("data_sources") or []),
            "provider_status_counts": {},
            "live_ingestion_enabled": False,
            "order_side_effects_allowed": False,
        },
        "data_sources": payload.get("dataSources") or payload.get("data_sources") or [],
        "risk_profile": payload.get("riskProfile")
        or payload.get("risk_profile")
        or {
            "risk_level": risk,
            "max_drawdown": payload.get("maxDrawdown") or payload.get("max_drawdown"),
            "daily_loss_limit": payload.get("dailyLossLimit") or payload.get("daily_loss_limit"),
        },
        "evidence_refs": [
            f"evidence://persona-create/{record.persona_id}/request",
            f"evidence://persona-create/{record.persona_id}/capital-binding",
            f"evidence://persona-create/{record.persona_id}/deployment-saga",
        ],
    }
    if "successRate" in payload and payload.get("successRate") is not None:
        metadata["success_rate"] = float(payload["successRate"])
    elif "success_rate" in payload and payload.get("success_rate") is not None:
        metadata["success_rate"] = float(payload["success_rate"])
    readback_started_at = record.references.get("provisioning_readback_started_at")
    if isinstance(readback_started_at, str) and readback_started_at.strip():
        metadata["provisioning_readback_started_at"] = readback_started_at.strip()
    if runtime_binding_id:
        metadata["runtime_binding_id"] = runtime_binding_id
    if runtime_id:
        metadata["runtime_id"] = runtime_id
    if record.error:
        metadata["provisioning_error"] = deepcopy(record.error)
    else:
        metadata["provisioning_error"] = None
    if isinstance(record.references.get("capital_pool_risk_policy_resolution"), Mapping):
        metadata["risk_policy_resolution"] = deepcopy(dict(record.references["capital_pool_risk_policy_resolution"]))
    owner_dec_req = record.references.get("risk_policy_owner_decision_request") or (
        (record.error or {}).get("owner_decision_request") if isinstance(record.error, Mapping) else None
    )
    if isinstance(owner_dec_req, Mapping):
        owner_dec_copy = deepcopy(dict(owner_dec_req))
        metadata["risk_policy_owner_decision_request"] = owner_dec_copy
        metadata["provisioning_waiting_reason"] = str(
            owner_dec_copy.get("absence_source")
            or owner_dec_copy.get("reason_code")
            or "risk_policy_profile_mapping_unapproved"
        )
        metadata["recommended_governance_action"] = str(
            owner_dec_copy.get("recommended_governance_action")
            or "approve_capital_pool_risk_policy_mapping"
        )
        if "risk_policy_resolution" not in metadata:
            metadata["risk_policy_resolution"] = {
                "resolved": False,
                "status": str(owner_dec_copy.get("resolution_status") or "unresolved_profile_mapping"),
                "reason_code": str(owner_dec_copy.get("reason_code") or "risk_policy_profile_mapping_unapproved"),
                "absence_source": owner_dec_copy.get("absence_source"),
                "owner_decision_request": owner_dec_copy,
            }
    elif isinstance(metadata.get("risk_policy_resolution"), Mapping) and metadata["risk_policy_resolution"].get("resolved") is True:
        metadata["risk_policy_owner_decision_request"] = None
        metadata["provisioning_waiting_reason"] = None
    if record.compensation:
        metadata["provisioning_compensation"] = deepcopy(record.compensation)
    cleanup = record.references.get("first_evaluation_schedule_cleanup")
    if isinstance(cleanup, Mapping) and cleanup.get("registered") is False:
        metadata["first_evaluation_schedule_cleanup"] = deepcopy(dict(cleanup))
    if traits:
        metadata["traits"] = deepcopy(traits)
    declared_scope = _persona_create_declared_data_scope(payload)
    if declared_scope is not None:
        metadata["data_scope"] = declared_scope
    metadata["openclaw_agent_reconcile"] = _openclaw_agent_reconcile_request(
        {
            "id": record.persona_id,
            "persona_id": record.persona_id,
            "name": str(payload.get("name") or record.normalized_name),
            "mandate": mandate or archetype,
            "strategy_family": strategy_family or archetype,
            "lifecycle_state": lifecycle_state,
            "metadata": {
                **metadata,
                "owner": owner,
                "archetype": archetype,
                "risk_level": risk,
            },
        },
        reason="persona_created",
    )
    return metadata


# --- _pm12_constants ---
_PM12_LEAGUE_SCORE_WEIGHTS = {
    "pnl": 0.35,
    "risk": 0.25,
    "execution": 0.25,
    "activity": 0.15,
}
_PM12_LEAGUE_RANKING_CRITERIA = {
    "overall": ("overall_score", "Overall"),
    "pnl": ("pnl_score", "PnL"),
    "risk": ("risk_score", "Risk"),
    "execution": ("execution_score", "Execution"),
    "activity": ("activity_score", "Activity"),
}
_PM12_LEAGUE_MOVER_DIRECTIONS = {"all", "up", "down", "flat", "new"}
_PM12_QUARTERLY_FORMULA_DOC_REF = (
    "docs/deployment/evidence/RANKING-PNL-NORMALISATION-20261112/"
    "operator-decision.md"
)
_PM12_QUARTERLY_FORMULA_GOVERNANCE_REF_ID = (
    "pm12-quarterly-ranking-formula-v2-operator-20261112"
)
_PM12_QUARTERLY_FORMULA_EFFECTIVE_AT = "2026-11-12T00:00:00Z"
_PM12_QUARTER_PATTERN = re.compile(r"^(?P<year>\d{4})-Q(?P<quarter>[1-4])$", re.IGNORECASE)
_PM12_HEATMAP_BUCKET_DELTAS = {
    "hour": timedelta(hours=1),
    "day": timedelta(days=1),
    "week": timedelta(days=7),
}
_PM12_TELEMETRY_HISTORY_KEYS = (
    "history",
    "samples",
    "series",
    "time_series",
    "timeSeries",
    "buckets",
    "time_buckets",
    "timeBuckets",
)
_PM12_QUARTERLY_RECOMMENDATION_ACTION_ORDER = (
    "promote_to_canary_candidate",
    "increase_research_budget",
    "grant_tool_access",
    "reduce_capital_access",
    "require_retraining",
    "freeze_persona",
    "suspend_persona",
    "retire_persona",
)
_PM12_QUARTERLY_RECOMMENDATION_ACTIONS = {
    "promote_to_canary_candidate": {
        "label": "Promote to canary candidate",
        "priority": "high",
        "riskLevel": "medium",
        "risk_level": "medium",
    },
    "increase_research_budget": {
        "label": "Increase research budget",
        "priority": "medium",
        "riskLevel": "low",
        "risk_level": "low",
    },
    "grant_tool_access": {
        "label": "Grant tool access",
        "priority": "medium",
        "riskLevel": "low",
        "risk_level": "low",
    },
    "reduce_capital_access": {
        "label": "Reduce capital access",
        "priority": "high",
        "riskLevel": "high",
        "risk_level": "high",
    },
    "require_retraining": {
        "label": "Require retraining",
        "priority": "medium",
        "riskLevel": "medium",
        "risk_level": "medium",
    },
    "freeze_persona": {
        "label": "Freeze persona",
        "priority": "critical",
        "riskLevel": "critical",
        "risk_level": "critical",
    },
    "suspend_persona": {
        "label": "Suspend persona",
        "priority": "critical",
        "riskLevel": "critical",
        "risk_level": "critical",
    },
    "retire_persona": {
        "label": "Retire persona",
        "priority": "critical",
        "riskLevel": "critical",
        "risk_level": "critical",
    },
}
_PM12_LEAGUE_TIER_DEFINITIONS = [
    {
        "id": "tier-1",
        "tier_id": "tier-1",
        "label": "League Leader",
        "min_score": 85.0,
        "max_score": 100.0,
        "governance_posture": "promotion_candidate",
    },
    {
        "id": "tier-2",
        "tier_id": "tier-2",
        "label": "Production Candidate",
        "min_score": 70.0,
        "max_score": 84.999,
        "governance_posture": "maintain_or_expand_paper",
    },
    {
        "id": "tier-3",
        "tier_id": "tier-3",
        "label": "Observation",
        "min_score": 55.0,
        "max_score": 69.999,
        "governance_posture": "continue_observation",
    },
    {
        "id": "tier-4",
        "tier_id": "tier-4",
        "label": "Incubation",
        "min_score": 0.0,
        "max_score": 54.999,
        "governance_posture": "research_only",
    },
]


# --- _pm12_status_counts ---
def _pm12_status_counts(items: List[Dict[str, Any]]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for item in items:
        status = str(
            item.get("status")
            or item.get("state")
            or item.get("lifecycle_state")
            or "unknown"
        ).strip().lower() or "unknown"
        counts[status] = counts.get(status, 0) + 1
    return counts


# --- _pm12_latest_timestamp ---
def _pm12_latest_timestamp(items: List[Dict[str, Any]], keys: tuple[str, ...]) -> Optional[str]:
    values: List[str] = []
    for item in items:
        for key in keys:
            value = item.get(key)
            if value not in (None, ""):
                values.append(str(value))
                break
    return max(values) if values else None


# --- _pm12_compact_ids ---
def _pm12_compact_ids(items: List[Dict[str, Any]], keys: tuple[str, ...]) -> List[str]:
    values: List[str] = []
    seen = set()
    for item in items:
        for key in keys:
            value = item.get(key)
            if value in (None, ""):
                continue
            text = str(value)
            if text not in seen:
                values.append(text)
                seen.add(text)
            break
    return values


# --- _pm12_memory_items_for_persona ---
def _pm12_memory_items_for_persona(persona_id: str) -> List[Dict[str, Any]]:
    fetcher = getattr(_get_active_read_store(), "list_memory_updates_for_persona", None)
    if not callable(fetcher):
        return []
    items = fetcher(persona_id) or []
    return [dict(item) for item in items if isinstance(item, dict)]


# --- _pm12_record_freshness_issue ---
def _pm12_record_freshness_issue(record: Dict[str, Any]) -> Optional[str]:
    sources = [record]
    metadata = record.get("metadata")
    if isinstance(metadata, dict):
        sources.append(metadata)
    for source in sources:
        if source.get("stale") is True or source.get("is_stale") is True:
            return "stale"
        if source.get("degraded") is True:
            return "degraded"
        for key in (
            "freshness_status",
            "heartbeat_status",
            "data_status",
            "source_status",
            "state",
            "status",
            "connectivity_status",
        ):
            status = str(source.get(key) or "").strip().lower()
            if status in {"stale", "expired", "lagging", "unavailable"}:
                return "stale"
            if status in {
                "degraded",
                "partial",
                "invalid",
                "disconnected",
                "offline",
                "failed",
                "error",
            }:
                return "degraded"
        for key in ("staleness", "freshness"):
            marker = source.get(key)
            if isinstance(marker, str):
                marker_text = marker.strip().lower()
                if marker_text in {"stale", "expired", "lagging"}:
                    return "stale"
                if marker_text in {"degraded", "partial", "invalid"}:
                    return "degraded"
            if not isinstance(marker, dict):
                continue
            marker_status = str(
                marker.get("status")
                or marker.get("state")
                or marker.get("freshness_status")
                or ""
            ).strip().lower()
            marker_reason = str(marker.get("reason") or "").strip().lower()
            if marker_status in {"stale", "expired", "lagging"} or "stale" in marker_reason:
                return "stale"
            if marker_status in {"degraded", "partial", "invalid"}:
                return "degraded"
            age = _management_number(marker.get("age_seconds"))
            threshold = _management_number(marker.get("threshold_seconds"))
            if age is not None and threshold is not None and age > threshold:
                return "stale"
    return None


# --- _pm12_runtime_identity_aliases ---
def _pm12_runtime_identity_aliases(runtime: Dict[str, Any]) -> Set[str]:
    return {
        str(value or "").strip()
        for value in (
            runtime.get("id"),
            runtime.get("runtime_id"),
            runtime.get("runtime_binding_id"),
            runtime.get("binding_id"),
        )
        if str(value or "").strip()
    }


# --- _pm12_session_runtime_aliases ---
def _pm12_session_runtime_aliases(session: Dict[str, Any]) -> Set[str]:
    return {
        str(value or "").strip()
        for value in (
            session.get("runtime_id"),
            session.get("runtime_binding_id"),
            session.get("execution_runtime_id"),
        )
        if str(value or "").strip()
    }


# --- _pm12_runtime_deployment_mode ---
def _pm12_runtime_deployment_mode(runtime: Dict[str, Any]) -> str:
    mode = str(
        runtime.get("deployment_mode")
        or runtime.get("deployment_stage")
        or runtime.get("runtime_kind")
        or ""
    ).strip().lower()
    return {
        "paper_running": "paper",
        "canary_running": "canary",
        "live_running": "live",
    }.get(mode, mode)


# --- _pm12_authoritative_paper_monitoring_sessions ---
def _pm12_authoritative_paper_monitoring_sessions(
    runtime_aliases: Set[str],
    *,
    authoritative_sessions: Optional[Sequence[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    sessions: List[Dict[str, Any]] = []
    for raw_session in (
        authoritative_sessions
        if authoritative_sessions is not None
        else cached_owner_call(
            ("pm12_auth_paper_sessions", id(_get_active_read_store())),
            lambda: _get_active_read_store().list_authoritative_paper_runtime_monitoring_sessions() or [],
        )
    ):
        if not isinstance(raw_session, dict):
            continue
        if (
            str(raw_session.get("session_type") or "").strip().lower()
            != "paper_runtime_monitoring"
        ):
            continue
        if (
            str(raw_session.get("deployment_stage") or "").strip().lower()
            != "paper"
        ):
            continue
        if not _pm12_session_runtime_aliases(raw_session).intersection(
            runtime_aliases
        ):
            continue
        session = dict(raw_session)
        session["session_authority"] = "runtime_manager.paper_fleet_monitoring"
        session["source_dataset"] = "paper_runtime_monitoring_sessions"
        sessions.append(session)
    return sessions


# --- _pm12_runtime_session_resolution ---
def _pm12_runtime_session_resolution(
    persona_id: str,
    runtime: Dict[str, Any],
    *,
    authoritative_sessions: Optional[Sequence[Dict[str, Any]]] = None,
    persona_sessions: Optional[Sequence[Dict[str, Any]]] = None,
) -> tuple[Optional[Dict[str, Any]], str]:
    if not runtime:
        return None, "missing_runtime"
    runtime_aliases = _pm12_runtime_identity_aliases(runtime)
    if _pm12_runtime_deployment_mode(runtime) == "paper":
        # Runtime Manager's paper-fleet monitoring store is the lifecycle owner
        # for paper runtimes. A local/persona session may be useful for display,
        # but it cannot prove that the canonical paper worker joined this exact
        # RuntimeBinding.
        if authoritative_sessions is None:
            authoritative_sessions = cached_owner_call(
                ("pm12_auth_paper_sessions", id(_get_active_read_store())),
                lambda: _get_active_read_store().list_authoritative_paper_runtime_monitoring_sessions() or [],
            )
        sessions = _pm12_authoritative_paper_monitoring_sessions(
            runtime_aliases,
            authoritative_sessions=authoritative_sessions,
        )
        if not sessions and not authoritative_sessions:
            sessions = []
            raw_persona_sessions = (
                persona_sessions
                if persona_sessions is not None
                else (_get_active_read_store().get_sessions_for_persona(persona_id) or [])
            )
            for raw_session in raw_persona_sessions:
                if not isinstance(raw_session, dict):
                    continue
                session = dict(raw_session)
                session.setdefault("session_authority", "persona_session_store")
                sessions.append(session)
        elif not sessions and any(
            isinstance(session, dict)
            and _pm12_session_runtime_aliases(session)
            for session in authoritative_sessions
        ):
            return None, "identity_mismatch"
    else:
        sessions = []
        raw_persona_sessions = (
            persona_sessions
            if persona_sessions is not None
            else (_get_active_read_store().get_sessions_for_persona(persona_id) or [])
        )
        for raw_session in raw_persona_sessions:
            if not isinstance(raw_session, dict):
                continue
            session = dict(raw_session)
            session.setdefault("session_authority", "persona_session_store")
            sessions.append(session)
    matching = [
        session
        for session in sessions
        if _pm12_session_runtime_aliases(session).intersection(runtime_aliases)
    ]
    if not matching:
        if any(_pm12_session_runtime_aliases(session) for session in sessions):
            return None, "identity_mismatch"
        return None, "missing"

    ended = [
        session
        for session in matching
        if session.get("ended_at") not in (None, "")
        or str(session.get("status") or session.get("state") or "").strip().lower()
        in {"ended", "closed", "completed", "stopped", "terminated", "expired"}
    ]
    candidates = [session for session in matching if session not in ended]
    stale = [session for session in candidates if _pm12_record_freshness_issue(session)]
    candidates = [session for session in candidates if session not in stale]
    active = [
        session
        for session in candidates
        if str(session.get("status") or session.get("state") or "").strip().lower()
        in {"active", "running"}
        and session.get("active") is not False
    ]
    if len(active) == 1:
        return active[0], "active"
    if len(active) > 1:
        return None, "identity_mismatch"
    if stale:
        return None, "stale"
    if ended:
        return None, "ended"
    return None, "inactive"


# --- _pm12_persona_session_summary ---
def _pm12_persona_session_summary(
    persona_id: str,
    *,
    persona_sessions: Optional[Sequence[Dict[str, Any]]] = None,
    persona_bindings: Optional[Sequence[Dict[str, Any]]] = None,
    runtime_bindings: Optional[Sequence[Dict[str, Any]]] = None,
    authoritative_sessions: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    raw_sessions = (
        persona_sessions
        if persona_sessions is not None
        else (_get_active_read_store().get_sessions_for_persona(persona_id) or [])
    )
    sessions = [
        dict(session)
        for session in raw_sessions
        if isinstance(session, dict)
    ]
    for session in sessions:
        session.setdefault("session_authority", "persona_session_store")
    raw_bindings = (
        persona_bindings
        if persona_bindings is not None
        else (_get_active_read_store().get_bindings_for_persona(persona_id) or [])
    )
    persona_binding_ids = set(
        _pm12_compact_ids(
            raw_bindings,
            ("persona_capital_binding_id", "binding_id", "id"),
        )
    )
    paper_runtimes = [
        runtime
        for runtime in (
            runtime_bindings
            if runtime_bindings is not None
            else (_get_active_read_store().list_runtime_bindings() or [])
        )
        if _pm12_runtime_deployment_mode(runtime) == "paper"
        and (
            str(runtime.get("persona_id") or "").strip() == persona_id
            or str(runtime.get("persona_capital_binding_id") or "").strip()
            in persona_binding_ids
        )
    ]
    paper_runtime_aliases = {
        alias
        for runtime in paper_runtimes
        for alias in _pm12_runtime_identity_aliases(runtime)
    }
    if paper_runtime_aliases:
        authoritative = _pm12_authoritative_paper_monitoring_sessions(
            paper_runtime_aliases,
            authoritative_sessions=authoritative_sessions,
        )
        if authoritative:
            sessions = [
                session
                for session in sessions
                if not _pm12_session_runtime_aliases(session).intersection(
                    paper_runtime_aliases
                )
            ]
            sessions.extend(authoritative)
    active = [
        session
        for session in sessions
        if str(
            session.get("status") or session.get("state") or ""
        ).strip().lower()
        in {"active", "running"}
        and session.get("ended_at") in (None, "")
        and session.get("active") is not False
        and _pm12_record_freshness_issue(session) is None
    ]
    return {
        "total": len(sessions),
        "active": len(active),
        "last_heartbeat_at": _pm12_latest_timestamp(
            sessions,
            ("last_heartbeat_at", "updated_at", "started_at"),
        ),
        "runtime_ids": _pm12_compact_ids(sessions, ("runtime_id",)),
        "runtime_binding_ids": _pm12_compact_ids(sessions, ("runtime_binding_id",)),
        "pool_scopes": _pm12_compact_ids(sessions, ("pool_scope", "capital_pool_id")),
        "status_counts": _pm12_status_counts(sessions),
    }


# --- _pm12_persona_memory_summary ---
def _pm12_persona_memory_summary(persona_id: str) -> Dict[str, Any]:
    memory = _pm12_memory_items_for_persona(persona_id)
    return {
        "total": len(memory),
        "latest_at": _pm12_latest_timestamp(memory, ("updated_at", "created_at", "recorded_at")),
        "status_counts": _pm12_status_counts(memory),
    }


# --- _pm12_clamp_score ---
def _pm12_clamp_score(value: float) -> float:
    return round(max(0.0, min(100.0, value)), 6)


# --- _pm12_persona_runtime_ids ---
def _pm12_persona_runtime_ids(
    row: Dict[str, Any],
    *,
    telemetry_cache: Optional[Dict[str, Optional[Dict[str, Any]]]] = None,
) -> List[str]:
    if "runtime_resolution" in row:
        if str(row.get("runtime_resolution") or "") != "active":
            return []
        authoritative_ids = [
            *(row.get("runtime_ids") if isinstance(row.get("runtime_ids"), list) else []),
            row.get("runtime_id"),
        ]
        return list(dict.fromkeys(
            str(value or "").strip()
            for value in authoritative_ids
            if str(value or "").strip()
        ))
    bindings = row.get("binding_summary") if isinstance(row.get("binding_summary"), dict) else {}
    sessions = row.get("session_summary") if isinstance(row.get("session_summary"), dict) else {}
    if not sessions:
        sessions = row.get("sessions") if isinstance(row.get("sessions"), dict) else {}
    raw_ids: List[Any] = []
    for source in (bindings, sessions):
        candidate_ids = source.get("runtime_ids") or source.get("runtimeIds") or []
        if isinstance(candidate_ids, list):
            raw_ids.extend(candidate_ids)
    values: List[str] = []
    seen = set()
    for raw_id in raw_ids:
        runtime_id = str(raw_id or "").strip()
        if runtime_id and runtime_id not in seen:
            values.append(runtime_id)
            seen.add(runtime_id)
    if values:
        return values
    # Older fixtures (and a small number of legacy sessions) used the session
    # binding reference as the telemetry key.  Keep that path only when the
    # exact reference has telemetry.  Stale rb-* session aliases therefore do
    # not compete with an authoritative owned execution runtime_id.
    session_binding_ids = (
        sessions.get("runtime_binding_ids")
        or sessions.get("runtimeBindingIds")
        or []
    )
    for raw_id in session_binding_ids if isinstance(session_binding_ids, list) else []:
        runtime_id = str(raw_id or "").strip()
        if runtime_id and runtime_id not in seen:
            if telemetry_cache is not None and runtime_id in telemetry_cache:
                telemetry = telemetry_cache[runtime_id]
            else:
                telemetry = _get_active_read_store().get_telemetry_summary(runtime_id)
                if telemetry_cache is not None:
                    telemetry_cache[runtime_id] = telemetry
            if isinstance(telemetry, dict):
                values.append(runtime_id)
                seen.add(runtime_id)
    return values


# --- _pm12_telemetry_record_timestamp ---
def _pm12_telemetry_record_timestamp(record: Dict[str, Any]) -> Optional[datetime]:
    for key in (
        "collected_at",
        "collectedAt",
        "bucket_start",
        "bucketStart",
        "timestamp",
        "updated_at",
        "updatedAt",
        "created_at",
        "createdAt",
    ):
        parsed = _audit_datetime(record.get(key))
        if parsed is not None:
            return parsed
    return None


# --- _pm12_finite_number ---
def _pm12_finite_number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    parsed = _management_number(value)
    if parsed is None or not math.isfinite(parsed):
        return None
    return parsed


# --- _pm12_telemetry_record_resolution ---
def _pm12_telemetry_record_resolution(
    record: Dict[str, Any],
    expected_runtime_id: str,
) -> str:
    declared_runtime_id = str(
        record.get("runtime_id")
        or record.get("runtimeId")
        or record.get("execution_runtime_id")
        or ""
    ).strip()
    if declared_runtime_id and declared_runtime_id != expected_runtime_id:
        return "identity_mismatch"
    freshness_issue = _pm12_record_freshness_issue(record)
    if freshness_issue is not None:
        return freshness_issue
    return "fresh"


# --- _pm12_telemetry_metrics_from_records ---
def _pm12_telemetry_metrics_from_records(
    runtime_ids: List[str],
    telemetry: List[Dict[str, Any]],
    *,
    quarter_window: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if quarter_window is not None:
        return _pm12_quarter_metrics(runtime_ids, telemetry, quarter_window)
    telemetry = sorted(
        telemetry,
        key=lambda item: _pm12_telemetry_record_timestamp(item) or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )
    pnl_values = [
        value
        for value in (
            _pm12_finite_number(
                _management_first_float(item, "pnl", "summary.total_pnl", "summary.pnl")
            )
            for item in telemetry
        )
        if value is not None
    ]
    drawdown_values = [
        value
        for value in (
            _pm12_finite_number(
                _management_first_float(
                    item,
                    "drawdown",
                    "max_drawdown",
                    "summary.max_drawdown",
                )
            )
            for item in telemetry
        )
        if value is not None
    ]
    slippage_values = [
        value
        for value in (
            _pm12_finite_number(
                _management_first_float(
                    item,
                    "avg_slippage_bps",
                    "summary.avg_slippage_bps",
                    "summary.slippage_bps",
                )
            )
            for item in telemetry
        )
        if value is not None
    ]
    trade_values = [
        value
        for value in (
            _pm12_finite_number(
                _management_first_float(item, "total_trades", "summary.total_trades")
            )
            for item in telemetry
        )
        if value is not None
    ]
    latest_timestamp = _pm12_telemetry_record_timestamp(telemetry[0]) if telemetry else None
    latest_timestamp_iso = _pm12_iso_z(latest_timestamp) if latest_timestamp else None
    telemetry_evidence_refs: List[Dict[str, Any]] = []
    for runtime_id in runtime_ids:
        runtime_records = [
            record
            for record in telemetry
            if str(record.get("runtime_id") or "").strip() == runtime_id
        ]
        if not runtime_records:
            continue
        observed_at = _pm12_latest_timestamp(
            runtime_records,
            (
                "collected_at",
                "collectedAt",
                "bucket_start",
                "bucketStart",
                "timestamp",
                "updated_at",
                "updatedAt",
                "created_at",
                "createdAt",
            ),
        )
        telemetry_evidence_refs.append({
            "ref_id": f"telemetry-summary:{runtime_id}",
            "source_type": "telemetry_summary",
            "runtime_id": runtime_id,
            "observed_at": observed_at,
        })
    return {
        "runtime_ids": runtime_ids,
        "runtime_count": len(runtime_ids),
        "telemetry_coverage_count": len(telemetry),
        "pnl": round(sum(pnl_values), 6) if pnl_values else None,
        "drawdown": max(drawdown_values) if drawdown_values else None,
        **_pm12_fill_rate_metrics(runtime_ids, telemetry),
        "avg_slippage_bps": _management_avg(slippage_values),
        "total_trades": int(sum(trade_values)) if trade_values else 0,
        "latest_telemetry_at": latest_timestamp_iso,
        "telemetry_evidence_refs": telemetry_evidence_refs,
        **_pm12_pnl_return_metrics(runtime_ids, telemetry, quarter_window=quarter_window),
    }


def _pm12_fill_rate_metrics(
    runtime_ids: List[str], records: List[Dict[str, Any]],
    window: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    from services.telemetry.runtime_summary import period_fill_rate

    return period_fill_rate(runtime_ids, records, window)


_PM12_QUARTER_VALUATION_GAP_REASONS = frozenset({
    "invalid_ledger", "invalid_drawdown_series", "marks_unavailable", "missing_market_marks",
})


# Reasons that mean "no quarter series could be built" and not "the quarter
# evidence is contradictory". Only these allow the latest-ledger fallback.
_PM12_QUARTER_SERIES_ABSENT_REASONS = frozenset({
    "missing_quarter_series", "missing_quarter_opening_equity",
}) | _PM12_QUARTER_VALUATION_GAP_REASONS


def _pm12_quarter_ledger_fallback_allowed(
    metrics: Dict[str, Any], ledger_perf: Dict[str, Any], quarter_window: Dict[str, Any],
) -> bool:
    reasons = {part for part in str(metrics.get("pnl_return_reason") or "").split(";") if part}
    if not reasons or not reasons <= _PM12_QUARTER_SERIES_ABSENT_REASONS:
        return False
    as_of = _audit_datetime(ledger_perf.get("as_of"))
    start = _audit_datetime(quarter_window.get("start_at"))
    end = _audit_datetime(quarter_window.get("end_exclusive_at"))
    return bool(as_of and start and end and start <= as_of < end)


def _pm12_record_lineage_binding_ids(record: Dict[str, Any]) -> Set[str]:
    raw = record.get("paper_account_lineage_binding_ids")
    if not isinstance(raw, list):
        return set()
    ids = [item for item in raw if isinstance(item, str) and item.strip()]
    return set(ids) if len(ids) == len(raw) else set()


def _pm12_lineage_normalized_records(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Let order facts from any binding in a verified paper-account lineage count.

    period_fill_rate requires facts to equal the record binding. For a record
    that publishes a lineage whose every fact binding is inside it, drop the
    record binding so the lineage governs; any fact outside the lineage keeps
    the record untouched and so still fails closed.
    """
    out: List[Dict[str, Any]] = []
    for record in records:
        lineage = _pm12_record_lineage_binding_ids(record)
        facts = record.get("order_execution_observations")
        if (lineage and record.get("binding_id") and isinstance(facts, list)
                and all(isinstance(f, dict) and f.get("binding_id") in lineage for f in facts)):
            record = {k: v for k, v in record.items() if k != "binding_id"}
        out.append(record)
    return out


def _pm12_parse_aware_datetime(raw: Any) -> Optional[datetime]:
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None


def _pm12_mark_valuation_identity(raw_marks: Any) -> Any:
    """Reduce mark_refs to a provenance-free valuation set of (symbol, price, as_of)."""
    if raw_marks is None:
        return None
    if not isinstance(raw_marks, list):
        return ("raw", type(raw_marks).__name__, json.dumps(raw_marks, sort_keys=True, default=str))
    normalized: Set[Any] = set()
    for mark in raw_marks:
        if not isinstance(mark, dict):
            normalized.add((1, type(mark).__name__, json.dumps(mark, sort_keys=True, default=str)))
            continue
        raw_symbol = mark.get("symbol")
        symbol_key = (0, raw_symbol) if isinstance(raw_symbol, str) else (1, type(raw_symbol).__name__, repr(raw_symbol))
        raw_price = mark.get("price")
        price_num = _pm12_finite_number(raw_price)
        price_key = (0, float(price_num)) if price_num is not None else (1, type(raw_price).__name__, repr(raw_price))
        raw_as_of = mark.get("as_of")
        as_of_dt = _pm12_parse_aware_datetime(raw_as_of)
        as_of_key = (0, _pm12_iso_z(as_of_dt)) if as_of_dt is not None else (1, type(raw_as_of).__name__, repr(raw_as_of))
        normalized.add((0, symbol_key, price_key, as_of_key))
    return tuple(sorted(normalized))


def _pm12_quarter_sample_valuation_identity(sample: Dict[str, Any]) -> Dict[str, Any]:
    """Compare quarter observations by valuation identity, not mark provenance."""
    identity: Dict[str, Any] = {}
    for key, value in sample.items():
        if key in ("event_id", "mark_refs"):
            continue
        if key in ("pnl", "equity", "initial_cash"):
            num = _pm12_finite_number(value)
            identity[key] = (0, float(num)) if num is not None else (1, type(value).__name__, repr(value))
        elif key == "period_start_at":
            dt = _pm12_parse_aware_datetime(value)
            identity[key] = (0, _pm12_iso_z(dt)) if dt is not None else (1, type(value).__name__, repr(value))
        elif key == "fill_count":
            identity[key] = (isinstance(value, bool), value)
        else:
            identity[key] = value
    if "mark_refs" in sample:
        identity["mark_refs"] = _pm12_mark_valuation_identity(sample.get("mark_refs"))
    return identity


def _pm12_sample_mark_source_refs(sample: Dict[str, Any]) -> List[str]:
    raw_marks = sample.get("mark_refs")
    if not isinstance(raw_marks, list):
        return []
    refs: Set[str] = set()
    for mark in raw_marks:
        if isinstance(mark, dict):
            source_ref = str(mark.get("source_ref") or "").strip()
            if source_ref:
                refs.add(source_ref)
    return sorted(refs)


def _pm12_quarter_sample_sort_key(sample: Dict[str, Any]) -> tuple[tuple[str, ...], str, str]:
    return (
        tuple(_pm12_sample_mark_source_refs(sample)),
        str(sample.get("event_id") or ""),
        json.dumps(sample, sort_keys=True, separators=(",", ":"), default=str),
    )


def _pm12_quarter_metrics(
    runtime_ids: List[str], records: List[Dict[str, Any]], window: Dict[str, Any],
) -> Dict[str, Any]:
    """Reduce retained owner valuations, never latest rolling drawdown or sums.

    Quarter bounds are [start, end) in UTC. Initial funding is usable only
    when the ledger opened in the quarter; older ledgers require an actual
    observation exactly at quarter open. Multiple ledgers must share a grid:
    inventing synchronized marks by carrying values forward is unsafe.
    """
    start = _audit_datetime(window["start_at"])
    end = _audit_datetime(window["end_exclusive_at"])
    days = (end - start).days
    by_runtime: Dict[str, Dict[datetime, Dict[str, Any]]] = {rid: {} for rid in runtime_ids}
    identity_by_point: Dict[str, Dict[datetime, Dict[str, Any]]] = {rid: {} for rid in runtime_ids}
    mark_source_refs_by_point: Dict[str, Dict[datetime, Set[str]]] = {rid: {} for rid in runtime_ids}
    reasons: List[str] = []
    post_close_failures: List[str] = []
    evidence: List[Dict[str, Any]] = []
    covered_days: Set[str] = set()
    valuation_gaps: List[Dict[str, Any]] = []
    lineage_runtimes: Set[str] = set()
    for record in records:
        runtime_id = record.get("runtime_id")
        if runtime_id not in by_runtime:
            continue
        lineage = _pm12_record_lineage_binding_ids(record)
        if lineage:
            lineage_runtimes.add(runtime_id)
        for sample in record.get("quarter_equity_observations") or []:
            if not isinstance(sample, dict):
                reasons.append("malformed_quarter_observation")
                continue
            at = _pm12_parse_aware_datetime(sample.get("as_of"))
            if at is None:
                reasons.append("invalid_observation_timezone")
                continue
            if not start <= at < end:
                continue
            if (sample.get("runtime_id") != runtime_id or not sample.get("binding_id")
                    or (record.get("binding_id") and sample["binding_id"] != record["binding_id"]
                        and sample["binding_id"] not in lineage)):
                reasons.append("quarter_observation_identity_mismatch")
                continue
            if sample.get("status") == "unknown" and sample.get("reason") in _PM12_QUARTER_VALUATION_GAP_REASONS:
                # A failed valuation is a gap in the series, not a verdict on
                # the known samples around it.
                post_close_failures.append(str(sample.get("reason")))
                valuation_gaps.append({"reason": str(sample.get("reason")), "as_of": _pm12_iso_z(at),
                                       "runtime_id": runtime_id, "binding_id": sample.get("binding_id")})
                continue
            covered_days.add(at.date().isoformat())
            values = [_pm12_finite_number(sample.get(key)) for key in ("pnl", "equity", "initial_cash")]
            pnl, equity, capital = values
            if (sample.get("schema_version") != "quarter_equity.v1" or sample.get("status") != "known"
                    or sample.get("valuation_method") != "fill_cash_ledger_mark_to_market"
                    or any(value is None for value in values) or capital <= 0
                    or not math.isclose(equity, capital + pnl, rel_tol=1e-9, abs_tol=1e-6)):
                reasons.append(str(sample.get("reason") or "invalid_quarter_equity"))
                continue
            period_start_dt = _pm12_parse_aware_datetime(sample.get("period_start_at"))
            normalized = {
                **sample,
                "as_of": _pm12_iso_z(at),
                **(
                    {"period_start_at": _pm12_iso_z(period_start_dt)}
                    if period_start_dt is not None
                    else {}
                ),
            }
            valuation_identity = _pm12_quarter_sample_valuation_identity(normalized)
            previous = by_runtime[runtime_id].get(at)
            # Equal valuations at one boundary (same values and same mark
            # symbol/price/as_of, differing only in event_id or mark provenance)
            # collapse deterministically while keeping every mark source_ref.
            # Any real valuation or binding conflict still fails closed.
            if previous is not None:
                if identity_by_point[runtime_id][at] != valuation_identity:
                    reasons.append("ambiguous_quarter_observation")
                else:
                    mark_source_refs_by_point[runtime_id][at].update(
                        _pm12_sample_mark_source_refs(normalized)
                    )
                    if _pm12_quarter_sample_sort_key(normalized) < _pm12_quarter_sample_sort_key(previous):
                        by_runtime[runtime_id][at] = normalized
            else:
                by_runtime[runtime_id][at] = normalized
                identity_by_point[runtime_id][at] = valuation_identity
                mark_source_refs_by_point[runtime_id][at] = set(
                    _pm12_sample_mark_source_refs(normalized)
                )
    observed = sum(bool(samples) for samples in by_runtime.values())
    count = sum(len(samples) for samples in by_runtime.values())
    result: Dict[str, Any] = {
        "runtime_ids": runtime_ids, "runtime_count": len(runtime_ids),
        "telemetry_coverage_count": count, "quarter_window": window,
        "pnl": None, "pnl_return": None, "pnl_capital": None, "pnl_period": None,
        "pnl_unit": "ledger_currency", "pnl_return_unit": "fraction",
        "pnl_return_status": "unknown", "pnl_return_reason": "missing_quarter_series",
        "drawdown": None, "drawdown_status": "unknown", "drawdown_reason": "missing_quarter_series",
        "drawdown_basis": "quarter_maximum_equity_drawdown", "pnl_sources": [],
        "partial_period": False, "partial_period_start_at": None, "partial_period_date": None,
        "currency": None, "portfolio_value": None, "fill_count": None,
        "valuation_failure_reason": post_close_failures[-1] if post_close_failures else None,
        **_pm12_fill_rate_metrics(runtime_ids, _pm12_lineage_normalized_records(records), window),
        "avg_slippage_bps": None, "total_trades": None,
        "latest_telemetry_at": None, "telemetry_evidence_refs": evidence,
        "runtime_coverage": {"observed": observed, "expected": len(runtime_ids),
                             "ratio": observed / len(runtime_ids) if runtime_ids else 0.0},
        "temporal_observation_coverage": {
            "observed_utc_days": len(covered_days), "quarter_utc_days": days,
            "ratio": len(covered_days) / days, "basis": "distinct_utc_days_with_observations",
            "complete_intraday_history_proven": False,
            "valuation_gap_count": len(valuation_gaps),
            "valuation_gaps": valuation_gaps,
        },
        "trading_sample_sufficiency": {"status": "unknown", "total_trades": None,
                                       "reason": "no_trading_sample_threshold_declared"},
    }
    if observed != len(runtime_ids) or not runtime_ids:
        if post_close_failures and observed == 0:
            reasons.append(post_close_failures[-1])
        reasons.append("missing_quarter_series")
    series = []
    sources = []
    partial_starts: List[str] = []
    latest_equities: List[float] = []
    for runtime_id, points in by_runtime.items():
        if not points:
            continue
        ordered = sorted(points.items())
        first, last = ordered[0][1], ordered[-1][1]
        inception = _audit_datetime(first.get("period_start_at"))
        if inception is None or inception > ordered[0][0]:
            reasons.append("missing_quarter_opening_equity")
            continue
        funding_key = (lambda p: (p.get("initial_cash"), p.get("period_start_at"), p.get("currency"))
                       if runtime_id in lineage_runtimes
                       else (p.get("initial_cash"), p.get("period_start_at"), p.get("currency"), p.get("binding_id")))
        if any(funding_key(p) != funding_key(first) for _, p in ordered):
            reasons.append("incompatible_ledger_funding_or_binding")
            continue
        if inception >= start:
            opening_at, opening, opening_pnl, opening_fills = inception, first["initial_cash"], 0.0, 0
            values = [(opening_at, opening), *[(at, p["equity"]) for at, p in ordered]]
            if opening_at > start:
                partial_starts.append(first["as_of"])
        elif ordered[0][0] == start:
            opening_at, opening, opening_pnl, opening_fills = start, first["equity"], first["pnl"], first.get("fill_count")
            values = [(at, p["equity"]) for at, p in ordered]
        else:
            reasons.append("missing_quarter_opening_equity")
            continue
        fills = [p.get("fill_count") for _, p in ordered]
        if (any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in fills)
                or any(b < a for a, b in zip(fills, fills[1:])) or opening <= 0):
            reasons.append("invalid_quarter_equity_or_fill_count")
            continue
        series.append(values)
        latest_equities.append(float(last["equity"]))
        resolved_curr = first.get("currency")
        if not resolved_curr:
            matched_rec = next((r for r in records if r.get("runtime_id") == runtime_id), None)
            if matched_rec is not None:
                resolved_curr, _, _ = _resolve_ledger_pnl_currency(matched_rec, binding_id=first["binding_id"])
        sources.append({"runtime_id": runtime_id, "binding_id": first["binding_id"],
                        "pnl": last["pnl"] - opening_pnl, "capital": opening,
                        "currency": resolved_curr, "start_at": _pm12_iso_z(opening_at),
                        "as_of": last["as_of"], "total_trades": fills[-1] - opening_fills,
                        "capital_source": "owner_quarter_opening_equity",
                        "event_id": last.get("event_id")})
        seen_mark_refs: Set[str] = set()
        for at, p in ordered:
            mark_refs = sorted(mark_source_refs_by_point[runtime_id].get(at) or ())
            ev: Dict[str, Any] = {
                "ref_id": f"telemetry-event:{p.get('event_id')}",
                "source_type": "quarter_equity",
                "runtime_id": runtime_id,
                "observed_at": p["as_of"],
            }
            if mark_refs:
                ev["mark_source_refs"] = mark_refs
            evidence.append(ev)
            for mark_source_ref in mark_refs:
                if mark_source_ref not in seen_mark_refs:
                    seen_mark_refs.add(mark_source_ref)
                    evidence.append({
                        "ref_id": mark_source_ref,
                        "source_type": "quarter_equity_mark",
                        "runtime_id": runtime_id,
                        "observed_at": p["as_of"],
                    })
    if len(series) > 1 and (
        len({tuple(at for at, _ in points) for points in series}) != 1
        or len({s["currency"] for s in sources}) != 1 or not sources[0]["currency"]
    ):
        reasons.append("incompatible_runtime_quarter_series")
    if reasons:
        reason = ";".join(sorted(set(reasons)))
        result.update(pnl_return_reason=reason, drawdown_reason=reason)
        return result
    equities = [sum(points[i][1] for points in series) for i in range(len(series[0]))]
    peak, maximum = equities[0], 0.0
    for equity in equities:
        peak = max(peak, equity)
        maximum = max(maximum, min(1.0, (peak - equity) / peak))
    capital = sum(s["capital"] for s in sources)
    pnl = sum(s["pnl"] for s in sources)
    if not all(math.isfinite(v) for v in (*equities, capital, pnl, pnl / capital)):
        result.update(pnl_return_reason="nonfinite_quarter_equity", drawdown_reason="nonfinite_quarter_equity")
        return result
    trades = sum(s["total_trades"] for s in sources)
    partial_start = min(partial_starts) if partial_starts else None
    result.update({"pnl": pnl, "pnl_capital": capital, "pnl_return": pnl / capital,
                   "pnl_return_status": "known", "pnl_return_reason": None,
                   "drawdown": maximum, "drawdown_status": "known", "drawdown_reason": None,
                   "pnl_sources": sources, "total_trades": trades, "fill_count": trades,
                   "currency": sources[0].get("currency"),
                   "portfolio_value": round(sum(latest_equities), 6) if latest_equities else None,
                   "partial_period": bool(partial_start),
                   "partial_period_start_at": partial_start,
                   "partial_period_date": partial_start[:10] if partial_start else None,
                   "latest_telemetry_at": sources[0]["as_of"],
                   "pnl_period": {"start_at": sources[0]["start_at"], "as_of": sources[0]["as_of"],
                                  "quarter": window["quarter"], "partial_period": bool(partial_start),
                                  "partial_period_start_at": partial_start}})
    result["trading_sample_sufficiency"]["total_trades"] = trades
    for field in ("avg_slippage_bps",):
        per_runtime = []
        for runtime_id in runtime_ids:
            candidates = [(at, value) for record in records if record.get("runtime_id") == runtime_id
                          for at in [_audit_datetime(record.get(f"{field}_at"))]
                          for value in [_pm12_finite_number(record.get(field))]
                          if at is not None and start <= at < end and value is not None]
            if candidates:
                latest_at = max(at for at, _ in candidates)
                values = {value for at, value in candidates if at == latest_at}
                if len(values) == 1:
                    per_runtime.append(values.pop())
        if len(per_runtime) == len(runtime_ids):
            result[field] = _management_avg(per_runtime)
    return result


def _pm12_pnl_return_metrics(
    runtime_ids: List[str],
    records: List[Dict[str, Any]],
    *,
    quarter_window: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Use the latest cumulative PnL/capital tuple per authoritative runtime.

    No historical cumulative sums, metadata budget defaults or invented quarter
    opening equity. A ledger opened within the quarter is a since-inception
    quarter-to-date observation; an older ledger needs a period owner first.
    """
    result: Dict[str, Any] = {
        "pnl_return": None, "pnl_capital": None,
        "pnl_unit": "ledger_currency", "pnl_return_unit": "fraction",
        "pnl_period": None, "pnl_return_status": "unknown",
        "pnl_return_reason": "missing_pnl_capital_or_period", "pnl_sources": [],
    }
    if not runtime_ids:
        return result
    for runtime_id in runtime_ids:
        candidates = [record for record in records if record.get("runtime_id") == runtime_id]
        # PnL's own timestamp must not advance with unrelated heartbeat metrics.
        def pnl_at(record):
            return _audit_datetime(record.get("pnl_at") or record.get("pnl_as_of"))
        candidates = [record for record in candidates if pnl_at(record) is not None]
        if not candidates:
            return result
        latest_at = max(pnl_at(record) for record in candidates)
        latest = [record for record in candidates if pnl_at(record) == latest_at]
        tuples = []
        for record in latest:
            pnl = _pm12_finite_number(record.get("pnl"))
            capital = _pm12_finite_number(record.get("initial_cash"))
            start = _audit_datetime(record.get("pnl_period_start_at"))
            tuples.append((pnl, capital, start, str(record.get("pnl_currency") or "")))
        if any(value != tuples[0] for value in tuples):
            result["pnl_return_reason"] = "ambiguous_pnl_observation"
            return result
        pnl, capital, start, currency = tuples[0]
        if pnl is None or capital is None or capital <= 0 or start is None or start > latest_at:
            return result
        if quarter_window is not None:
            quarter_start = _audit_datetime(quarter_window.get("start_at"))
            quarter_end = _audit_datetime(quarter_window.get("end_exclusive_at"))
            if quarter_start is None or quarter_end is None or not quarter_start <= start <= latest_at < quarter_end:
                result["pnl_return_reason"] = "pnl_period_outside_ranking_quarter"
                return result
        result["pnl_sources"].append({
            "runtime_id": runtime_id, "pnl": pnl, "capital": capital,
            "capital_source": "pnl_snapshot.initial_cash", "currency": currency or None,
            "start_at": _pm12_iso_z(start), "as_of": _pm12_iso_z(latest_at),
            "event_id": latest[0].get("pnl_event_id"),
        })
    sources = result["pnl_sources"]
    # Different windows/currencies cannot form one persona return. In particular,
    # do not add two unlabelled currencies across independent ledgers.
    if len(sources) > 1 and (
        len({(s["start_at"], s["as_of"], s["currency"]) for s in sources}) != 1
        or not sources[0]["currency"]
    ):
        result["pnl_return_reason"] = "incompatible_runtime_pnl_periods_or_currencies"
        return result
    capital = sum(source["capital"] for source in sources)
    pnl = sum(source["pnl"] for source in sources)
    pnl_return = pnl / capital
    if not all(math.isfinite(value) for value in (capital, pnl, pnl_return)):
        return result
    result.update({
        "pnl": pnl, "pnl_capital": capital, "pnl_return": pnl_return,
        "pnl_period": {"start_at": sources[0]["start_at"], "as_of": sources[0]["as_of"],
                       "quarter": quarter_window.get("quarter") if quarter_window else None},
        "pnl_return_status": "known", "pnl_return_reason": None,
    })
    return result


# --- _pm12_persona_telemetry_records ---
def _pm12_persona_telemetry_records(
    row: Dict[str, Any],
    *,
    runtime_ids: Optional[List[str]] = None,
    telemetry_cache: Optional[Dict[str, Optional[Dict[str, Any]]]] = None,
) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    seen = set()
    resolved_runtime_ids = (
        runtime_ids
        if runtime_ids is not None
        else _pm12_persona_runtime_ids(row, telemetry_cache=telemetry_cache)
    )
    for runtime_id in resolved_runtime_ids:
        if telemetry_cache is not None and runtime_id in telemetry_cache:
            summary = telemetry_cache[runtime_id]
        else:
            summary = _get_active_read_store().get_telemetry_summary(runtime_id)
            if telemetry_cache is not None:
                telemetry_cache[runtime_id] = summary
        if not isinstance(summary, dict):
            continue
        if _pm12_telemetry_record_resolution(summary, runtime_id) != "fresh":
            continue
        candidates: List[Dict[str, Any]] = [dict(summary)]
        for key in _PM12_TELEMETRY_HISTORY_KEYS:
            raw_history = summary.get(key)
            if isinstance(raw_history, list):
                candidates.extend(dict(item) for item in raw_history if isinstance(item, dict))
        for candidate in candidates:
            if _pm12_telemetry_record_resolution(candidate, runtime_id) != "fresh":
                continue
            candidate.setdefault("runtime_id", runtime_id)
            dedupe_key = (
                str(candidate.get("runtime_id") or ""),
                json.dumps(candidate, sort_keys=True, default=str),
            )
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            records.append(candidate)
    return records


# --- _pm12_persona_telemetry_metrics ---
def _pm12_persona_telemetry_metrics(
    row: Dict[str, Any],
    *,
    telemetry_cache: Optional[Dict[str, Optional[Dict[str, Any]]]] = None,
    quarter_window: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    telemetry_cache = telemetry_cache if telemetry_cache is not None else {}
    runtime_ids = _pm12_persona_runtime_ids(row, telemetry_cache=telemetry_cache)
    records = [
        record
        for record in _pm12_persona_telemetry_records(
            row,
            runtime_ids=runtime_ids,
            telemetry_cache=telemetry_cache,
        )
        if isinstance(record, dict)
    ]
    metrics = _pm12_telemetry_metrics_from_records(
        runtime_ids,
        records,
        quarter_window=quarter_window,
    )
    resolutions = [
        _pm12_telemetry_record_resolution(summary, runtime_id)
        for runtime_id in runtime_ids
        for summary in [telemetry_cache.get(runtime_id)]
        if isinstance(summary, dict)
    ]
    if records:
        telemetry_resolution = "fresh"
    elif "identity_mismatch" in resolutions:
        telemetry_resolution = "identity_mismatch"
    elif "stale" in resolutions:
        telemetry_resolution = "stale"
    elif "degraded" in resolutions:
        telemetry_resolution = "degraded"
    else:
        telemetry_resolution = "missing"
    metrics["telemetry_resolution"] = telemetry_resolution
    return metrics


# --- _pm12_tier_for_score ---
def _pm12_tier_for_score(score: Optional[float]) -> Dict[str, Any]:
    if score is None:
        return {"id": "unknown", "label": "Unknown", "governance_posture": "insufficient_evidence"}
    for tier in _PM12_LEAGUE_TIER_DEFINITIONS:
        if score >= float(tier["min_score"]):
            return tier
    return _PM12_LEAGUE_TIER_DEFINITIONS[-1]


# --- _pm12_iso_z ---
def _pm12_iso_z(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


# --- _pm12_current_quarter_id ---
def _pm12_current_quarter_id(snapshot_at: str) -> str:
    timestamp = _audit_datetime(snapshot_at) or datetime.now(timezone.utc)
    quarter = ((timestamp.month - 1) // 3) + 1
    return f"{timestamp.year}-Q{quarter}"


# --- _pm12_quarter_window ---
def _pm12_quarter_window(quarter: Optional[str], snapshot_at: str) -> Dict[str, Any]:
    raw_quarter = str(quarter or "").strip().upper() or _pm12_current_quarter_id(snapshot_at)
    match = _PM12_QUARTER_PATTERN.match(raw_quarter)
    if not match:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "invalid_quarter",
                "message": "quarter must use YYYY-Qn format, for example 2026-Q2.",
                "field": "quarter",
            },
        )
    year = int(match.group("year"))
    quarter_number = int(match.group("quarter"))
    start_month = ((quarter_number - 1) * 3) + 1
    start_at = datetime(year, start_month, 1, tzinfo=timezone.utc)
    if quarter_number == 4:
        end_exclusive_at = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end_exclusive_at = datetime(year, start_month + 3, 1, tzinfo=timezone.utc)
    quarter_id = f"{year}-Q{quarter_number}"
    return {
        "quarter": quarter_id,
        "year": year,
        "quarter_number": quarter_number,
        "label": f"{year} Q{quarter_number}",
        "start_at": _pm12_iso_z(start_at),
        "end_exclusive_at": _pm12_iso_z(end_exclusive_at),
        "timezone": "UTC",
    }


# --- _pm12_record_lifecycle_is_active ---
def _pm12_record_lifecycle_is_active(
    record: Dict[str, Any],
    *,
    fields: tuple[str, ...],
    active_values: Set[str],
) -> bool:
    if _pm12_record_freshness_issue(record) is not None:
        return False
    if any(
        record.get(field) not in (None, "")
        for field in ("retired_at", "ended_at", "terminated_at", "deleted_at")
    ):
        return False
    now = datetime.now(timezone.utc)
    effective_from = _audit_datetime(record.get("effective_from"))
    effective_to = _audit_datetime(record.get("effective_to"))
    if effective_from is not None and effective_from > now:
        return False
    if effective_to is not None and effective_to <= now:
        return False
    declared = [
        str(record.get(field) or "").strip().lower()
        for field in fields
        if record.get(field) not in (None, "")
    ]
    return bool(declared) and all(value in active_values for value in declared)


# --- _pm12_binding_runtime_context ---
def _pm12_binding_runtime_context(
    *,
    persona_id: str,
    item: Dict[str, Any],
    bindings: List[Dict[str, Any]],
    runtimes: List[Dict[str, Any]],
) -> tuple[Dict[str, Any], Dict[str, Any], str]:
    metrics = item.get("metrics") if isinstance(item.get("metrics"), dict) else {}
    declared_binding_ids = {
        str(value or "").strip()
        for value in (
            item.get("binding_id"),
            item.get("persona_capital_binding_id"),
            (item.get("capital_binding") or {}).get("id")
            if isinstance(item.get("capital_binding"), dict)
            else None,
        )
        if str(value or "").strip()
    }
    declared_sleeve_id = str(
        item.get("capital_sleeve_id") or item.get("sleeve_id") or ""
    ).strip()
    declared_runtime_ids = {
        str(value or "").strip()
        for value in [
            *(item.get("runtime_ids") if isinstance(item.get("runtime_ids"), list) else []),
            *(metrics.get("runtime_ids") if isinstance(metrics.get("runtime_ids"), list) else []),
            item.get("runtime_id"),
            item.get("runtime_binding_id"),
        ]
        if str(value or "").strip()
    }
    active_bindings = [
        record
        for record in bindings
        if _pm12_record_lifecycle_is_active(
            record,
            fields=("status", "validity"),
            active_values={"active", "ready", "bound"},
        )
    ]
    active_runtimes = [
        record
        for record in runtimes
        if _pm12_record_lifecycle_is_active(
            record,
            fields=("status", "state"),
            active_values={"active", "running", "idle", "paused", "pending_pause"},
        )
    ]
    declared_runtime_records = [
        record
        for record in runtimes
        if str(record.get("runtime_id") or record.get("runtime_binding_id") or record.get("id") or "").strip()
        in declared_runtime_ids
    ]
    declared_runtime_matches = [
        record
        for record in declared_runtime_records
        if _pm12_record_lifecycle_is_active(
            record,
            fields=("status", "state"),
            active_values={"active", "running", "idle", "paused", "pending_pause"},
        )
    ]
    declared_runtime = declared_runtime_matches[0] if len(declared_runtime_matches) == 1 else {}
    declared_runtime_identity_record = (
        declared_runtime
        or (declared_runtime_records[0] if len(declared_runtime_records) == 1 else {})
    )
    declared_runtime_binding_id = str(
        _persona_fleet_record_value(
            declared_runtime_identity_record,
            "persona_capital_binding_id",
            "binding_id",
        )
        or ""
    ).strip()

    all_explicit_matches = [
        record
        for record in bindings
        if {
            str(record.get("id") or "").strip(),
            str(record.get("binding_id") or "").strip(),
            str(record.get("persona_capital_binding_id") or "").strip(),
        }.intersection(declared_binding_ids)
    ]
    if not all_explicit_matches and declared_sleeve_id:
        all_explicit_matches = [
            record
            for record in bindings
            if str(
                _persona_fleet_record_value(
                    record,
                    "capital_sleeve_id",
                    "capitalSleeveId",
                    "sleeve_id",
                    "sleeveId",
                )
                or ""
            ).strip()
            == declared_sleeve_id
        ]
    if not all_explicit_matches and declared_runtime_binding_id:
        all_explicit_matches = [
            record
            for record in bindings
            if declared_runtime_binding_id
            in {
                str(record.get("id") or "").strip(),
                str(record.get("binding_id") or "").strip(),
                str(record.get("persona_capital_binding_id") or "").strip(),
            }
        ]
    explicit_matches = [
        record
        for record in all_explicit_matches
        if _pm12_record_lifecycle_is_active(
            record,
            fields=("status", "validity"),
            active_values={"active", "ready", "bound"},
        )
    ]
    binding_identity_declared = bool(
        declared_binding_ids or declared_sleeve_id or declared_runtime_binding_id
    )
    if len(all_explicit_matches) > 1:
        binding = {}
        binding_resolution = "ambiguous"
    elif len(all_explicit_matches) == 1 and len(explicit_matches) == 1:
        binding = explicit_matches[0]
        binding_resolution = "explicit"
    elif all_explicit_matches:
        binding = {}
        binding_resolution = "inactive"
    elif binding_identity_declared:
        binding = {}
        binding_resolution = "binding_mismatch"
    elif len(active_bindings) == 1:
        binding = active_bindings[0]
        binding_resolution = "single"
    elif active_bindings:
        binding = {}
        binding_resolution = "ambiguous"
    elif bindings:
        binding = {}
        binding_resolution = "inactive"
    else:
        binding = {}
        binding_resolution = "missing"

    selected_binding_ids = {
        str(value or "").strip()
        for record in ([binding] if binding else [])
        for value in (
            record.get("id"),
            record.get("binding_id"),
            record.get("persona_capital_binding_id"),
        )
        if str(value or "").strip()
    }

    if len(declared_runtime_matches) > 1:
        runtime_candidates: List[Dict[str, Any]] = []
        binding_resolution = f"{binding_resolution}_runtime_ambiguous"
    elif declared_runtime:
        runtime_candidates = [declared_runtime]
    elif binding:
        runtime_candidates = [
            record
            for record in active_runtimes
            if str(
                _persona_fleet_record_value(
                    record,
                    "persona_capital_binding_id",
                    "binding_id",
                )
                or ""
            ).strip()
            in selected_binding_ids
        ]
    else:
        runtime_candidates = [
            record
            for record in active_runtimes
            if str(record.get("persona_id") or "").strip() == persona_id
        ]

    if (
        len(declared_runtime_records) > len(declared_runtime_matches)
        and "inactive" not in binding_resolution
    ):
        binding_resolution = f"{binding_resolution}_runtime_inactive"

    persona_runtime_candidates = [
        record
        for record in runtime_candidates
        if not str(record.get("persona_id") or "").strip()
        or str(record.get("persona_id") or "").strip() == persona_id
    ]
    if len(persona_runtime_candidates) == 1:
        runtime = persona_runtime_candidates[0]
    elif persona_runtime_candidates:
        runtime = {}
        if "runtime_ambiguous" not in binding_resolution:
            binding_resolution = f"{binding_resolution}_runtime_ambiguous"
    else:
        runtime = {}

    runtime_binding_id = str(
        _persona_fleet_record_value(
            runtime,
            "persona_capital_binding_id",
            "binding_id",
        )
        or ""
    ).strip()
    if binding and runtime_binding_id and runtime_binding_id not in selected_binding_ids:
        runtime = {}
        binding_resolution = "binding_mismatch"
    elif not binding and runtime_binding_id:
        active_binding_ids = {
            str(value or "").strip()
            for record in active_bindings
            for value in (
                record.get("id"),
                record.get("binding_id"),
                record.get("persona_capital_binding_id"),
            )
            if str(value or "").strip()
        }
        if runtime_binding_id not in active_binding_ids:
            runtime = {}
            binding_resolution = "binding_mismatch"
    if binding and runtime:
        binding_metadata = (
            binding.get("metadata")
            if isinstance(binding.get("metadata"), dict)
            else {}
        )
        allowed_scope = str(
            binding.get("allowed_deployment_scope")
            or binding_metadata.get("allowed_deployment_scope")
            or ""
        ).strip().lower()
        runtime_mode = str(
            runtime.get("deployment_mode") or ""
        ).strip().lower()
        scope_rank = {"paper": 1, "canary": 2, "live": 3}
        if runtime_mode in {"canary", "live"} and allowed_scope not in scope_rank:
            binding_resolution = "binding_mismatch"
        elif (
            allowed_scope in scope_rank
            and runtime_mode in scope_rank
            and scope_rank[runtime_mode] > scope_rank[allowed_scope]
        ):
            binding_resolution = "binding_mismatch"
    return binding, runtime, binding_resolution


# --- _pm12_evidence_ref_key ---
def _pm12_evidence_ref_key(ref: Any) -> str:
    if isinstance(ref, dict):
        for key in ("ref_id", "refId", "id", "source_ref", "route_href"):
            value = str(ref.get(key) or "").strip()
            if value:
                return value
        return json.dumps(ref, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return str(ref or "").strip()


def _pm12_attach_ranking_snapshot(items, *, surface, period):
    """Attach a content identity only; scheduled evaluator admission owns persistence."""
    # Only the identity is attached. Build it from the content digest alone:
    # snapshot_record() additionally rebuilds the content, deep-freezes every
    # item and hashes evidence assertions, then the record is discarded.
    digest = snapshot_content_digest(items, surface=surface, period=period)
    clean_period = re.sub(r"[^a-z0-9]+", "-", str(period or "current").strip().lower()).strip("-")
    snapshot_id = f"ranking-{surface}-{clean_period or 'current'}-{digest[:24]}"
    return ([{**{k: v for k, v in item.items() if k != "_snapshot_evidence_ref_ids"},
              "ranking_snapshot_id": snapshot_id} for item in items], snapshot_id)


# --- _pm12_quarterly_recommendation_item ---
def _pm12_quarterly_recommendation_item(
    item: Dict[str, Any],
    *,
    action_id: str,
    quarter_window: Dict[str, Any],
    evidence_refs: List[Dict[str, Any]],
    saved: Dict[str, Any],
    tenant_id: str = "",
) -> Dict[str, Any]:
    action = _PM12_QUARTERLY_RECOMMENDATION_ACTIONS[action_id]
    persona_id = str(item.get("persona_id") or item.get("personaId") or item.get("id") or "")
    score = _management_number(item.get("overall_score"))
    evidence_sample = list(item.get("evidence_refs") or [])[:5]
    evidence_ref_ids = list(saved.get("evidence_ref_ids") or [])
    recommendation_id = f"pm12-{quarter_window['quarter'].lower()}-{persona_id}-{action_id}"
    review_id = _promotion_review_revision_id(
        recommendation_id,
        item.get("ranking_snapshot_id"),
    )
    human_review_state = _lifecycle_owner_review_state(saved, tenant_id=tenant_id)

    governance = {
        "requires_human_gate_decision": True,
        "destinations": ["human_inbox", "governance_queue"],
        "human_inbox_route": "/bff/management/human-inbox",
        "governance_queue_route": "/api/v1/operator/governance/approval-queue",
        "decision_type": "ApprovalDecision",
        "live_capital_mutation": False,
    }
    return {
        "id": recommendation_id,
        "recommendation_id": recommendation_id,
        "review_id": review_id,
        "promotion_review_id": review_id,
        "quarter": quarter_window["quarter"],
        "quarter_window": quarter_window,
        "persona_id": persona_id,
        "ranking_snapshot_id": item.get("ranking_snapshot_id"),
        "ranking_evidence_ref": (
            f"ranking-snapshot:{item.get('ranking_snapshot_id')}"
            if item.get("ranking_snapshot_id")
            else f"ranking-evidence:{quarter_window['quarter'].lower()}-{persona_id}"
        ),
        "human_review_state": human_review_state,
        "name": item.get("name"),
        "owner": item.get("owner"),
        "archetype": item.get("archetype"),
        "state": item.get("state"),
        "owner_lifecycle_state": item.get("owner_lifecycle_state"),
        "stage": item.get("stage"),
        "deployment_stage": item.get("deployment_stage"),
        "capital_mode": item.get("capital_mode"),
        "capital_scope": item.get("capital_scope"),
        "capital_scope_id": item.get("capital_scope_id"),
        "capital_pool_id": item.get("capital_pool_id"),
        "capital_sleeve_id": item.get("capital_sleeve_id"),
        "paper_ledger_id": item.get("paper_ledger_id"),
        "current_weight": item.get("current_weight"),
        "target_weight": item.get("target_weight"),
        "delta": item.get("delta"),
        "current_weight_source": item.get("current_weight_source"),
        "binding_state": item.get("binding_state"),
        "binding_resolution": item.get("binding_resolution"),
        "runtime_resolution": item.get("runtime_resolution"),
        "session_resolution": item.get("session_resolution"),
        "telemetry_resolution": item.get("telemetry_resolution"),
        "binding_ids": list(item.get("binding_ids") or []),
        "strategy_ids": list(item.get("strategy_ids") or []),
        "runtime_ids": list(item.get("runtime_ids") or []),
        "capital_pool_ids": list(item.get("capital_pool_ids") or []),
        "sleeve_ids": list(item.get("sleeve_ids") or []),
        "artifact_ids": list(item.get("artifact_ids") or []),
        "broker_ids": list(item.get("broker_ids") or []),
        "eligible": item.get("eligible"),
        "exclusion_reason": item.get("exclusion_reason"),
        "exclusion_reasons": list(item.get("exclusion_reasons") or []),
        "exclusion_codes": list(item.get("exclusion_codes") or []),
        "evidence_coverage": item.get("evidence_coverage"),
        "source_confidence": item.get("source_confidence"),
        "risk": item.get("risk"),
        "rank": item.get("rank"),
        "score": score,
        "tier": item.get("tier"),
        "tier_id": item.get("tier_id"),
        "tier_label": item.get("tier_label"),
        "allocation_policy_input": json.loads(
            json.dumps(item.get("allocation_policy_input") or {})
        ),
        "formula_version": item.get("formula_version") or _PM12_LEAGUE_FORMULA_VERSION,
        "action_id": action_id,
        "action_label": action["label"],
        "recommendation_type": "governance_advisory",
        "status": "recommended",
        "priority": action["priority"],
        "risk_level": action["risk_level"],
        "target": {"type": "persona", "id": persona_id},
        "rationale": saved["rationale"],
        "recommendation_source": "persona_evaluator_agent",
        "evaluator_run_id": saved.get("evaluator_run_id"),
        "evaluated_at": saved.get("evaluated_at"),
        "governance_request": saved.get("governance_request"),
        "routing": {k: v for k, v in (saved.get("routing") or {}).items() if k in
                    {"owner", "status", "reason", "ranking_snapshot_id", "rebalance_id"}},
        "panel_memo": saved.get("panel_memo"),
        "mapping_version": saved.get("mapping_version"),
        "rationale_codes": [
            f"tier:{item.get('tier') or 'unknown'}",
            f"action:{action_id}",
            "policy:no_direct_live_capital",
        ],
        "metrics": item.get("metrics") or {},
        "components": item.get("components") or {},
        "evidence_refs": evidence_sample,
        "evidence_ref_ids": evidence_ref_ids,
        "governance": governance,
        "requires_human_gate_decision": True,
        "live_capital_mutation": False,
        "policy": "read_only_governance_advisory",
        "links": {
            "persona": f"/bff/personas/{persona_id}",
            "human_inbox": (
                f"/bff/management/human-inbox/approval:{quote(str(request['decision_id']), safe='')}"
                if human_review_state["status"] == "pending_human_gate"
                and isinstance(request := saved.get("governance_request"), dict)
                else None
            ),
            "owner_decision": (
                f"/api/v1/approval-decisions/{quote(str(request['decision_id']), safe='')}"
                if human_review_state["submit_status"] == "owner_proposed"
                and isinstance(request := saved.get("governance_request"), dict)
                else None
            ),
            "governance_queue": "/api/v1/operator/governance/approval-queue",
        },
    }


# --- _promotion_review_constants ---
_PROMOTION_REVIEW_ACTION_IDS: Set[str] = set(_PM12_QUARTERLY_RECOMMENDATION_ACTION_ORDER)
_PROMOTION_REVIEW_PROMOTION_ACTION_IDS: Set[str] = {"promote_to_canary_candidate"}
_PROMOTION_REVIEW_DECISIONS: Set[str] = {"approve", "approve_with_conditions", "reject"}
_PROMOTION_REVIEW_ID_PREFIX = "promotion-review:"
_PROMOTION_REVIEW_TARGET_PREFIX = "promotion_review:"
_PROMOTION_REVIEW_REVISION_MARKER = "--snapshot-"
_PROMOTION_REVIEW_REVISION_RE = re.compile(
    r"^(?P<recommendation_id>.+)--snapshot-(?P<digest>[0-9a-f]{32})$"
)
_PROMOTION_REVIEW_ID_QUARTER_RE = re.compile(r"pm12-(?P<quarter>\d{4}-q[1-4])-", re.IGNORECASE)


# --- _promotion_review_clean_id ---
def _promotion_review_clean_id(review_id: Any) -> str:
    clean_id = str(review_id or "").strip()
    if clean_id.startswith(_PROMOTION_REVIEW_ID_PREFIX):
        clean_id = clean_id[len(_PROMOTION_REVIEW_ID_PREFIX):]
    if clean_id.startswith(_PROMOTION_REVIEW_TARGET_PREFIX):
        clean_id = clean_id[len(_PROMOTION_REVIEW_TARGET_PREFIX):]
    return clean_id


# --- _promotion_review_target_id ---
def _promotion_review_target_id(review_id: Any) -> str:
    return f"{_PROMOTION_REVIEW_TARGET_PREFIX}{_promotion_review_clean_id(review_id)}"


# --- _promotion_review_revision_id ---
def _promotion_review_revision_id(
    recommendation_id: Any,
    ranking_snapshot_id: Any,
) -> str:
    clean_recommendation_id = _promotion_review_clean_id(recommendation_id)
    clean_snapshot_id = str(ranking_snapshot_id or "").strip()
    if not clean_recommendation_id or not clean_snapshot_id:
        return clean_recommendation_id
    digest = hashlib.sha256(
        f"{clean_recommendation_id}\x00{clean_snapshot_id}".encode("utf-8")
    ).hexdigest()[:32]
    return (
        f"{clean_recommendation_id}"
        f"{_PROMOTION_REVIEW_REVISION_MARKER}{digest}"
    )


# --- _promotion_review_revision_recommendation_id ---
def _promotion_review_revision_recommendation_id(review_id: Any) -> str:
    clean_id = _promotion_review_clean_id(review_id)
    match = _PROMOTION_REVIEW_REVISION_RE.fullmatch(clean_id)
    if match is None:
        return clean_id
    return match.group("recommendation_id")


# --- _promotion_review_record_revision_id ---
def _promotion_review_record_revision_id(command: Dict[str, Any]) -> str:
    params = command.get("params") if isinstance(command.get("params"), dict) else {}
    recommendation_id = _human_inbox_promotion_recommendation_id(command)
    ranking_snapshot_id = str(params.get("ranking_snapshot_id") or "").strip()
    expected_revision_id = _promotion_review_revision_id(
        recommendation_id,
        ranking_snapshot_id,
    )
    asserted_ids = [
        str(params.get(key) or "").strip()
        for key in ("review_id", "promotion_review_id")
        if str(params.get(key) or "").strip()
    ]
    if ranking_snapshot_id:
        if asserted_ids and any(
            _promotion_review_clean_id(asserted_id) != expected_revision_id
            for asserted_id in asserted_ids
        ):
            return ""
        return expected_revision_id
    # Snapshotless legacy records predate revision identities. They remain
    # readable under the stable recommendation id but cannot authorize a
    # snapshot-bound decision or allocation.
    if asserted_ids and any(
        _promotion_review_clean_id(asserted_id) != recommendation_id
        for asserted_id in asserted_ids
    ):
        return ""
    return recommendation_id


# --- _promotion_review_quarter_from_id ---
def _promotion_review_quarter_from_id(review_id: Any) -> Optional[str]:
    match = _PROMOTION_REVIEW_ID_QUARTER_RE.search(_promotion_review_clean_id(review_id))
    if match is None:
        return None
    return match.group("quarter").upper()


# --- _promotion_review_stage_path ---
def _promotion_review_stage_path(recommendation: Dict[str, Any]) -> Dict[str, Any]:
    action_id = str(recommendation.get("action_id") or "").strip()
    stage = str(
        recommendation.get("stage") or recommendation.get("state") or ""
    ).strip().lower()
    if "canary" in stage:
        from_stage = "canary"
    elif "live" in stage:
        from_stage = "live"
    else:
        from_stage = "paper"

    if action_id in _PROMOTION_REVIEW_PROMOTION_ACTION_IDS:
        if from_stage == "canary":
            target_stage = "live_candidate"
            review_kind = "canary_to_live_review"
        elif from_stage == "live":
            target_stage = "live_rebalance_review"
            review_kind = "live_ranking_review"
        else:
            target_stage = "canary_candidate"
            review_kind = "paper_to_canary_review"
    elif action_id in {"reduce_capital_access", "freeze_persona", "suspend_persona", "retire_persona"}:
        target_stage = "risk_containment_review"
        review_kind = "risk_containment_review"
    elif action_id in {"increase_research_budget", "grant_tool_access"}:
        target_stage = "resource_change_review"
        review_kind = "resource_change_review"
    else:
        target_stage = "governance_review"
        review_kind = "ranking_governance_review"

    return {
        "from_stage": from_stage,
        "target_stage": target_stage,
        "review_kind": review_kind,
        "eventual_live_stage": "live",
        "live_requires_separate_human_gate": target_stage != "risk_containment_review",
    }



_HUMAN_INBOX_PROMOTION_PRODUCER = "management_quarterly_ranking_recommendation_submit"
_HUMAN_INBOX_INACTIVE_COMMAND_STATUSES = {
    "canceled",
    "cancelled",
    "expired",
    "failed",
    "timed_out",
    "timeout",
}


def _human_inbox_promotion_recommendation_id(command: Dict[str, Any]) -> str:
    params = command.get("params") if isinstance(command.get("params"), dict) else {}
    target = command.get("target") if isinstance(command.get("target"), dict) else {}
    return str(
        params.get("recommendation_id")
        or params.get("recommendationId")
        or params.get("review_id")
        or params.get("promotion_review_id")
        or target.get("id")
        or ""
    ).strip()


def _human_inbox_trusted_promotion_submission(command: Dict[str, Any]) -> bool:
    if command.get("type") != "QuarterlyRankingRecommendationSubmit":
        return False
    if str(command.get("status") or "").strip().lower() in _HUMAN_INBOX_INACTIVE_COMMAND_STATUSES:
        return False
    params = command.get("params") if isinstance(command.get("params"), dict) else {}
    target = command.get("target") if isinstance(command.get("target"), dict) else {}
    recommendation_id = _human_inbox_promotion_recommendation_id(command)
    review_revision_id = _promotion_review_record_revision_id(command)
    target_id = str(target.get("id") or "").strip()
    if (
        not recommendation_id
        or target.get("type") != ObjectType.RANKING.value
        or not review_revision_id
        or target_id not in {recommendation_id, review_revision_id}
    ):
        return False
    expected_quarter = _promotion_review_quarter_from_id(recommendation_id)
    quarter = str(params.get("quarter") or "").strip().upper()
    persona_id = str(params.get("persona_id") or "").strip()
    action_id = str(
        params.get("recommendation_action_id")
        or params.get("recommendationActionId")
        or ""
    ).strip()
    if not expected_quarter or quarter != expected_quarter or not persona_id:
        return False
    if action_id not in _PROMOTION_REVIEW_ACTION_IDS:
        return False
    ranking_snapshot_id = str(params.get("ranking_snapshot_id") or "").strip()
    if ranking_snapshot_id and review_revision_id != _promotion_review_revision_id(
        recommendation_id,
        ranking_snapshot_id,
    ):
        return False
    for flag in (
        "direct_live_capital_mutation",
        "liveCapitalMutation",
        "live_capital_mutation",
        "runtime_mutation",
    ):
        if params.get(flag) not in (None, False):
            return False

    foundation = command.get("foundation") if isinstance(command.get("foundation"), dict) else {}
    audit = command.get("audit") if isinstance(command.get("audit"), dict) else {}
    audit_foundation = audit.get("foundation") if isinstance(audit.get("foundation"), dict) else {}
    trusted_producer = (
        foundation.get("trusted_evidence_producer")
        or audit.get("trusted_evidence_producer")
        or audit_foundation.get("trusted_evidence_producer")
    )
    if trusted_producer == _HUMAN_INBOX_PROMOTION_PRODUCER:
        return True
    if foundation.get("admission_route"):
        return False
    if not foundation:
        return True
    return (
        params.get("source_type") == "quarterly_ranking_recommendation"
        and params.get("source_record_id") == recommendation_id
        and params.get("audit_event") == "quarterly_ranking.recommendation_submitted"
        and params.get("policy") == "promotion_governance_human_gate_no_direct_live_capital"
    )


# --- _latest_promotion_review_submission ---
def _latest_promotion_review_submission(
    review_id: Any,
    *,
    command_store: Optional[Any] = None,
) -> Optional[Dict[str, Any]]:
    clean_id = _promotion_review_clean_id(review_id)
    store = _get_active_command_store(command_store)
    for record in reversed(store._get_all_commands()):
        if not _human_inbox_trusted_promotion_submission(record):
            continue
        if _promotion_review_record_revision_id(record) == clean_id:
            return record
    return None


# --- _promotion_review_submission_projection ---
def _promotion_review_submission_projection(
    review_id: Any,
    *,
    include_source_recommendation: bool = False,
    command_store: Optional[Any] = None,
) -> Optional[Dict[str, Any]]:
    record = _latest_promotion_review_submission(review_id, command_store=command_store)
    if record is None:
        return None
    params = record.get("params") if isinstance(record.get("params"), dict) else {}
    audit = record.get("audit") if isinstance(record.get("audit"), dict) else {}
    review_revision_id = _promotion_review_record_revision_id(record)
    projection = {
        "submitted": True,
        "submit_status": record.get("status"),
        "command_id": record.get("command_id"),
        "commandId": record.get("command_id"),
        "receipt_id": record.get("command_id"),
        "submitted_at": record.get("submitted_at"),
        "submitted_by": audit.get("operator_id") or audit.get("actor") or audit.get("actor_id"),
        "recommendation_id": params.get("recommendation_id") or params.get("recommendationId"),
        "review_id": review_revision_id,
        "promotion_review_id": review_revision_id,
        "recommendation_action_id": params.get("recommendation_action_id") or params.get("recommendationActionId"),
        "ranking_snapshot_id": params.get("ranking_snapshot_id"),
        "quarter": params.get("quarter"),
        "persona_id": params.get("persona_id"),
        "stage_from": params.get("stage_from"),
        "stage_to": params.get("stage_to"),
        "review_kind": params.get("review_kind"),
        "human_inbox_id": _promotion_review_target_id(review_revision_id),
        "live_capital_mutation": False,
        "requires_human_gate_decision": True,
    }
    if include_source_recommendation and isinstance(params.get("source_recommendation"), dict):
        projection["source_recommendation"] = json.loads(
            json.dumps(params.get("source_recommendation"))
        )
    return projection


# --- _raise_if_promotion_review_direct_mutation_requested ---
def _raise_if_promotion_review_direct_mutation_requested(payload: Dict[str, Any]) -> None:
    mutation_fields = (
        "live_capital_mutation",
        "liveCapitalMutation",
        "liveCapitalSideEffects",
        "runtime_mutation",
        "runtimeMutation",
    )
    for field in mutation_fields:
        if bool(payload.get(field)):
            raise _bff_error(
                422,
                ErrorCode.VALIDATION_FAILED,
                "Promotion review decisions cannot request direct live/runtime mutation",
                f"{field} must be false or omitted; promotion requires a human-gated command receipt only.",
                precondition_failed=field,
                suggestion="Submit the promotion review decision without live/runtime mutation flags.",
            )


# --- _pm12_normalize_mover_direction ---
def _pm12_normalize_mover_direction(direction: Optional[str]) -> str:
    normalized = str(direction or "all").strip().lower() or "all"
    if normalized not in _PM12_LEAGUE_MOVER_DIRECTIONS:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "invalid_direction",
                "message": "direction must be one of all, up, down, flat, or new.",
                "field": "direction",
            },
        )
    return normalized


# --- _read_store_fixture_records ---
def _read_store_fixture_records(dataset: str) -> List[Dict[str, Any]]:
    data = getattr(_get_active_read_store(), "_data", {})
    raw = data.get(dataset) if isinstance(data, dict) else None
    if isinstance(raw, dict):
        return [dict(record) for record in raw.values() if isinstance(record, dict)]
    if isinstance(raw, list):
        return [dict(record) for record in raw if isinstance(record, dict)]
    return []


# --- _tool_fixture_records ---
def _tool_fixture_records() -> List[Dict[str, Any]]:
    store_records = _get_active_read_store().list_tools()
    if store_records:
        return store_records
    return _read_store_fixture_records("tools")


# --- _skill_fixture_records ---
def _skill_fixture_records() -> List[Dict[str, Any]]:
    store_records = _get_active_read_store().list_skills()
    if store_records:
        return store_records
    return _read_store_fixture_records("skills")


# --- _sem_command_response ---
def _sem_command_response(
    *,
    command_type: CommandType,
    target_type: ObjectType,
    target_id: str,
    payload: Dict[str, Any],
    identity: OperatorIdentity,
    idempotency_key: Optional[str],
    status_code: int = 202,
    server_generated_target: bool = False,
    trusted_evidence_producer: Optional[str] = None,
    terminal_on_persist: bool = False,
    authorization: Optional[str] = None,
    dry_run: bool = False,
    command_adapter_service: Optional[Any] = None,
    isolated_adapter: bool = False,
) -> JSONResponse:
    if isolated_adapter:
        # Former personas/service.py behaviour: a request-local adapter built
        # from the active stores, without the composed validators.
        adapter_svc = CommandAdapterService(
            command_store=_get_active_command_store,
            read_surface=_get_active_read_store,
            extract_identity=_extract_identity,
            bff_error=_bff_error,
            utc_now=utc_now,
        )
    else:
        adapter_svc = command_adapter_service or _require_composed_command_adapter_service()
    return adapter_svc.sem_command_response(
        command_type=command_type,
        target_type=target_type,
        target_id=target_id,
        payload=payload,
        identity=identity,
        idempotency_key=idempotency_key,
        status_code=status_code,
        server_generated_target=server_generated_target,
        trusted_evidence_producer=trusted_evidence_producer,
        terminal_on_persist=terminal_on_persist,
        authorization=authorization,
        dry_run=dry_run,
    )


# --- _as_float ---
def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


# --- _management_fleet_ooda_label ---
def _management_fleet_ooda_label(value: Any) -> str:
    stage = str(value or "").strip().lower()
    return {
        "observe": "Observe",
        "oriented": "Orient",
        "orient": "Orient",
        "decided": "Decide",
        "decide": "Decide",
        "acted": "Act",
        "act": "Act",
    }.get(stage, "Observe")


# --- _management_fleet_autonomy ---
def _management_fleet_autonomy(
    *,
    deployment_stage: str,
    governance_required: bool,
    human_needed: bool,
) -> str:
    stage = str(deployment_stage or "").strip().lower()
    if human_needed or governance_required:
        return "supervised"
    if stage == "live":
        return "autonomous"
    return "manual"


# --- _trading_performance_delta ---
def _trading_performance_delta() -> Optional[float]:
    """Return no delta until telemetry defines a canonical trading-return field."""

    return None


# --- _source_health_overlay_helpers ---
# Cache ownership lives on each PersonaService instance (see
# PersonaService._source_ingest_truth_by_connector); there is no module-global
# cache so two service instances never share or clobber each other's state.
_SOURCE_HEALTH_OVERLAY_TTL = 60.0
_SOURCE_PROVIDER_CONNECTOR_CANDIDATES: Dict[str, Tuple[str, ...]] = {
    "finmind": (
        "tw-finmind-datasets",
        "tw-finmind-broker-daily-report",
        "tw-finmind-broker-bulk-parquet",
    ),
    "twse": ("tw-twse-tpex-official-market",),
    "tpex": ("tw-twse-tpex-official-market",),
    "mops": ("tw-mops-official-disclosures",),
    # US research sources (SRCLIVE-005). The Yahoo chart connector was removed:
    # its terms forbid programmatic access, so no ingest path may resolve to it.
    "stooq": ("us-stooq-daily-ohlcv",),
    "sec_edgar": ("us-sec-edgar-filings",),
    "finra": ("us-finra-short-sale",),
    "fred": ("us-fred-macro",),
    "polygon": ("us-polygon-daily-ohlcv",),
    "alphavantage": ("us-alpha-vantage-daily-ohlcv",),
    # Crypto sources (SRCLIVE-003)
    "coingecko": ("crypto-coingecko-spot",),
}


def _source_ingest_truth_by_connector() -> Dict[str, Dict[str, Any]]:
    """Resolve through the active PersonaService instance's own cache.

    This module function exists only so the pre-existing bare-function call
    sites inside this module (which already run inside a PersonaService
    method's context, the same pattern as ``_get_active_read_store``) keep
    working. The single real implementation and its TTL cache live on
    ``PersonaService._source_ingest_truth_by_connector``.
    """

    return _active_persona_service()._source_ingest_truth_by_connector()


def _live_source_health_by_connector() -> Dict[str, Any]:
    return {
        connector_id: payload["health"]
        for connector_id, payload in _source_ingest_truth_by_connector().items()
        if isinstance(payload.get("health"), dict)
    }


def _connector_candidates_for_provider(source: Dict[str, Any]) -> List[str]:
    candidates: List[str] = []
    for key in ("connector_id", "connectorId", "source_id", "sourceId"):
        value = str(source.get(key) or "").strip()
        if value:
            candidates.append(value)
    provider_key = str(source.get("provider_key") or source.get("providerKey") or "").strip().lower()
    candidates.extend(_SOURCE_PROVIDER_CONNECTOR_CANDIDATES.get(provider_key, ()))
    return list(dict.fromkeys(candidates))


def _source_failure_reason(health: Dict[str, Any], connector: Dict[str, Any]) -> Optional[str]:
    metadata = health.get("metadata") if isinstance(health.get("metadata"), dict) else {}
    health_metrics = connector.get("health_metrics") if isinstance(connector.get("health_metrics"), dict) else {}
    state = connector.get("state") if isinstance(connector.get("state"), dict) else {}
    for candidate in (
        metadata.get("source_error"),
        metadata.get("last_failure_error"),
        health_metrics.get("source_error"),
        state.get("last_error"),
    ):
        text = str(candidate or "").strip()
        if text:
            return text
    return None


def _provider_status_from_truth(health: Dict[str, Any], connector: Dict[str, Any]) -> str:
    status = str(health.get("status") or "").strip().lower()
    if status:
        return "read_ok" if status == "ok" else f"source_health_{status}"
    freshness = connector.get("freshness") if isinstance(connector.get("freshness"), dict) else {}
    freshness_status = str(freshness.get("status") or "").strip().lower()
    if freshness_status:
        return f"connector_{freshness_status}"
    return "connector_configured_no_health"


def _source_truth_projection(
    connector_id: str,
    truth: Dict[str, Any],
    *,
    thin: bool = False,
) -> Dict[str, Any]:
    health = truth.get("health") if isinstance(truth.get("health"), dict) else {}
    connector = truth.get("connector") if isinstance(truth.get("connector"), dict) else {}
    schedule = connector.get("schedule") if isinstance(connector.get("schedule"), dict) else {}
    freshness = connector.get("freshness") if isinstance(connector.get("freshness"), dict) else {}
    latest_run = freshness.get("latest_run") if isinstance(freshness.get("latest_run"), dict) else {}
    health_metrics = connector.get("health_metrics") if isinstance(connector.get("health_metrics"), dict) else {}
    status = _provider_status_from_truth(health, connector)
    last_fetch_at = (
        latest_run.get("finished_at")
        or latest_run.get("started_at")
        or health.get("last_failure_at")
        or health.get("last_success_at")
        or freshness.get("last_success_at")
    )
    last_push_at = (
        health.get("last_success_at")
        or health_metrics.get("last_success_at")
        or freshness.get("last_success_at")
    )
    failure_reason = _source_failure_reason(health, connector)
    projection = {
        "schema_version": "bff_source_health_truth.v1",
        "connector_id": connector_id,
        "connectorId": connector_id,
        "health_source": "source_ingest",
        "healthSource": "source_ingest",
        "static_label": False,
        "staticLabel": False,
        "source_health_available": bool(health),
        "sourceHealthAvailable": bool(health),
        "health_status": health.get("status"),
        "healthStatus": health.get("status"),
        "connector_status": connector.get("status"),
        "connectorStatus": connector.get("status"),
        "status": status,
        "last_success_at": health.get("last_success_at"),
        "lastSuccessAt": health.get("last_success_at"),
        "last_failure_at": health.get("last_failure_at"),
        "lastFailureAt": health.get("last_failure_at"),
        "last_fetch_at": last_fetch_at,
        "lastFetchAt": last_fetch_at,
        "last_push_at": last_push_at,
        "lastPushAt": last_push_at,
        "failure_reason": failure_reason,
        "failureReason": failure_reason,
        "latest_watermark": health.get("latest_watermark") or freshness.get("last_watermark"),
        "latestWatermark": health.get("latest_watermark") or freshness.get("last_watermark"),
        "row_count_last_run": health.get("row_count_last_run"),
        "rowCountLastRun": health.get("row_count_last_run"),
        "rejected_count_last_run": health.get("rejected_count_last_run"),
        "rejectedCountLastRun": health.get("rejected_count_last_run"),
    }
    if thin:
        # Scalar status only: callers that never expose the rich connector
        # schedule/freshness/health/usage blobs skip cloning them.
        return projection
    projection.update({
        "connector_schedule": _clone_json_value(schedule),
        "connectorSchedule": _clone_json_value(schedule),
        "connector_freshness": _clone_json_value(freshness),
        "connectorFreshness": _clone_json_value(freshness),
        "source_health": _clone_json_value(health),
        "sourceHealth": _clone_json_value(health),
    })
    if isinstance(truth.get("usage_aggregate_30d"), dict):
        projection["usage_aggregate_30d"] = _clone_json_value(truth["usage_aggregate_30d"])
        projection["usageAggregate30d"] = _clone_json_value(truth["usage_aggregate_30d"])
    if truth.get("recommendation") is not None:
        projection["recommendation"] = _clone_json_value(truth["recommendation"])
    return projection


def _select_source_truth(
    candidate_ids: List[str],
    truth_by_connector: Dict[str, Dict[str, Any]],
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    for connector_id in candidate_ids:
        truth = truth_by_connector.get(connector_id)
        if isinstance(truth, dict) and (truth.get("health") or truth.get("connector")):
            return connector_id, truth
    return None, None


def _source_health_bindings_from_requirements(
    required_data_sources: List[Dict[str, Any]],
    truth_by_connector: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    bindings: List[Dict[str, Any]] = []
    for requirement in required_data_sources:
        if not isinstance(requirement, dict):
            continue
        candidates = [
            str(candidate).strip()
            for candidate in (requirement.get("connector_candidates") or [])
            if str(candidate).strip()
        ]
        connector_id, truth = _select_source_truth(candidates, truth_by_connector)
        binding = {
            "dataset": requirement.get("dataset"),
            "market": requirement.get("market"),
            "cadence": requirement.get("cadence"),
            "source_class": requirement.get("source_class"),
            "sourceClass": requirement.get("source_class"),
            "connector_candidates": candidates,
            "connectorCandidates": candidates,
            "selected_connector_id": connector_id,
            "selectedConnectorId": connector_id,
            "health_source": "source_ingest" if truth else "unbound",
            "healthSource": "source_ingest" if truth else "unbound",
            "source_health_available": bool(truth and truth.get("health")),
            "sourceHealthAvailable": bool(truth and truth.get("health")),
        }
        if truth and connector_id:
            binding.update(_source_truth_projection(connector_id, truth))
        elif str(requirement.get("source_class") or "") == "seed_only":
            binding["health_source"] = "seed_only_not_live_binding"
            binding["healthSource"] = "seed_only_not_live_binding"
        bindings.append(binding)
    return bindings


def _data_source_ok_tone(value: Any) -> bool:
    token = str(value or "").strip().lower()
    return any(marker in token for marker in ("read_ok", "readback_ok", "smoke_ok"))


def _upgrade_all_green_data_source_state(dss: Dict[str, Any]) -> None:
    provider_statuses = dss.get("provider_statuses")
    if not isinstance(provider_statuses, dict) or not provider_statuses:
        return
    if _data_source_ok_tone(dss.get("state")):
        return
    if not all(_data_source_ok_tone(status) for status in provider_statuses.values()):
        return

    provider_count = len(provider_statuses)
    dss["state"] = "live_readback_ok"
    dss["summary"] = (
        f"All declared data-source providers ({provider_count}/{provider_count}) "
        "report readback OK after live source-health overlay."
    )


def _overlay_source_health_truth(
    data_source_status: Any,
    data_sources: Any,
    *,
    required_data_sources: Optional[List[Dict[str, Any]]] = None,
    thin: bool = False,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Resolve through the active PersonaService instance.

    See ``_source_ingest_truth_by_connector`` above: this keeps the existing
    bare-function call sites in this module working while
    ``PersonaService.overlay_source_health_truth`` remains the sole
    implementation and cache owner.
    """

    return _active_persona_service().overlay_source_health_truth(
        data_source_status,
        data_sources,
        required_data_sources=required_data_sources,
        thin=thin,
    )


def _first_binding_for_persona(
    persona_id: str,
    *,
    include_market_persona_defaults: bool = False,
) -> Optional[Dict[str, Any]]:
    read_store = _get_active_read_store()
    if include_market_persona_defaults:
        bindings = read_store.list_bindings(
            persona_id=persona_id,
            include_market_persona_defaults=True,
        )
    else:
        bindings = read_store.get_bindings_for_persona(persona_id)
    if not bindings:
        return None
    active = [
        binding
        for binding in bindings
        if str(binding.get("status") or binding.get("validity") or "").lower()
        in {"active", "ready", "bound"}
    ]
    return active[0] if active else bindings[0]


def _runtime_for_pool(
    pool_id: Optional[str],
    *,
    include_market_persona_defaults: bool = False,
) -> Optional[Dict[str, Any]]:
    if not pool_id:
        return None
    target_pool_id = str(pool_id).strip()
    if not target_pool_id:
        return None
    matches = [
        runtime
        for runtime in (
            _get_active_read_store().list_runtime_bindings(
                include_market_persona_defaults=include_market_persona_defaults,
            )
            or []
        )
        if isinstance(runtime, dict)
        and str(runtime.get("capital_pool_id") or "").strip() == target_pool_id
    ]
    return _select_preferred_runtime_binding(matches)


@request_read_scope()
def _build_persona_health_items_impl(
    snapshot_at: str,
    *,
    include_market_persona_defaults: bool = False,
    league: Optional[Sequence[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Sole implementation of the execution persona-health projection.

    Runs inside the active PersonaService's context (set by
    ``PersonaService.build_persona_health_items``), the same pattern used by
    every other bare-function helper in this module.
    """

    read_store = _get_active_read_store()
    league_items = (
        league
        if league is not None
        else read_store.list_persona_league(
            include_market_persona_defaults=include_market_persona_defaults,
        )
    )
    league_by_persona = {
        str(item.get("persona_id") or item.get("id") or ""): item
        for item in (league_items or [])
    }
    personas_list = list(
        read_store.list_personas(
            include_market_persona_defaults=include_market_persona_defaults,
        )
        or []
    )
    context_defaults = (
        _persona_fleet_context_defaults_by_market(personas_list)
        if include_market_persona_defaults
        else {}
    )
    incidents_list = list(read_store.list_incidents() or [])
    all_decisions = list(read_store.list_evolution_decisions() or [])
    all_telemetry = list(read_store.list_telemetry_summaries() or [])
    all_bindings = list(
        read_store.list_bindings(include_market_persona_defaults=include_market_persona_defaults)
        or []
    )
    bindings_by_persona: Dict[str, List[Dict[str, Any]]] = {}
    for b in all_bindings:
        pid = str(b.get("persona_id") or "").strip()
        if pid:
            bindings_by_persona.setdefault(pid, []).append(b)
    all_runtimes = list(
        read_store.list_runtime_bindings(
            include_market_persona_defaults=include_market_persona_defaults
        )
        or []
    )
    retired_binding_ids_by_runtime: Dict[str, Set[str]] = {}
    retired_capital_binding_ids_by_runtime: Dict[str, Set[str]] = {}
    retired_runtime_ids_by_all: Set[str] = set()
    active_runtime_ids_by_all: Set[str] = set()
    for rt in all_runtimes:
        if not isinstance(rt, dict):
            continue
        rt_id = str(rt.get("runtime_id") or "").strip()
        if not _persona_fleet_runtime_is_retired_or_terminal(rt):
            if rt_id:
                active_runtime_ids_by_all.add(rt_id)
            continue
        if rt_id:
            retired_runtime_ids_by_all.add(rt_id)
            retired_binding_ids_by_runtime.setdefault(rt_id, set()).update(
                _persona_fleet_runtime_binding_ids(rt)
            )
            retired_capital_binding_ids_by_runtime.setdefault(rt_id, set()).update(
                _persona_fleet_runtime_capital_binding_ids(rt)
            )
    retired_only_runtime_ids_all = retired_runtime_ids_by_all - active_runtime_ids_by_all
    retired_capital_binding_ids_all: Set[str] = set()
    for cb in all_bindings:
        if isinstance(cb, dict) and _persona_fleet_capital_binding_is_retired_or_revoked(cb):
            retired_capital_binding_ids_all.update(_persona_fleet_capital_binding_ids(cb))
    cb_persona_by_id = _persona_fleet_capital_binding_owners(all_bindings)
    cb_pool_by_id = _persona_fleet_capital_binding_pools(all_bindings)
    (
        runtimes_by_owner,
        runtimes_by_unresolved_cb,
        unowned_runtimes_by_pool,
        owned_pool_claimants,
    ) = _index_runtime_bindings_by_owner_and_pool(
        all_runtimes, cb_persona_by_id, cb_pool_by_id
    )
    pool_claimants = _persona_fleet_pool_claimants(
        personas=personas_list,
        bindings=all_bindings,
        bindings_by_persona=bindings_by_persona,
        league_by_persona=league_by_persona,
        owned_pool_claimants=owned_pool_claimants,
        context_defaults=context_defaults,
    )
    routed_strategy_counts = _routed_strategy_counts_by_persona() if personas_list else {}
    from ..loop_inventory import project_persona_cycle_health
    packet_reader = getattr(read_store, "list_ooda_packets", None)
    try:
        cycle_packets = list(packet_reader() or []) if callable(packet_reader) else []
    except Exception:
        cycle_packets = []
    items: List[Dict[str, Any]] = []
    for persona in personas_list:
        persona_id = _persona_id(persona)
        if not persona_id:
            continue
        metadata = persona.get("metadata") if isinstance(persona.get("metadata"), dict) else {}
        context_metadata, context_persona = _persona_fleet_context_overlay(
            persona,
            metadata,
            context_defaults,
        )
        is_default = persona_id in ("persona-us-equity", "persona-tw-equity", "persona-crypto")
        if not is_default:
            keys_to_strip = {
                "runtime_id", "runtime_binding_id", "legacy_paper_capital_pool_id", "capital_pool_id", "deployment_stage",
                "target_capital_pool_id", "targetCapitalPoolId", "live_capital_pool_id",
                "paper_ledger_id", "paperLedgerId", "paper_ledger", "paper_benchmark_budget", "paperBenchmarkBudget", "paper_budget",
                "league_rank", "rank", "league_score",
                "review_id", "review_type", "review", "inbox_id", "recommendation", "recommended_governance_action",
                "ooda_stage", "ooda_status", "ooda",
                "risk_flags", "risk_level", "violation_count", "risk",
                "current_work",
                "performance", "metrics", "pnl", "sharpe", "sortino", "max_drawdown", "win_rate", "trading_cost_bps", "stability_score", "human_interventions", "training_improvement_pct"
            }
            context_metadata = {k: v for k, v in context_metadata.items() if k not in keys_to_strip}
        league_entry = league_by_persona.get(persona_id, {})
        league_metrics = (
            league_entry.get("metrics")
            if isinstance(league_entry.get("metrics"), dict)
            else {}
        )
        performance = (
            metadata.get("performance")
            if isinstance(metadata.get("performance"), dict)
            else {}
        )
        metrics = {**performance, **league_metrics}
        binding = _persona_fleet_first_binding_from_index(persona_id, bindings_by_persona) or {}
        pool_id = (
            league_entry.get("capital_pool_id")
            or metadata.get("capital_pool_id")
            or context_metadata.get("capital_pool_id")
            or binding.get("capital_pool_id")
        )
        p_bindings = bindings_by_persona.get(persona_id, [])
        p_binding_keys = _persona_fleet_binding_keys(
            p_bindings, binding, metadata, league_entry
        )
        all_candidate_runtimes = _persona_fleet_pool_scoped_runtime_candidates(
            persona_id=persona_id,
            pool_id=pool_id,
            p_binding_keys=p_binding_keys,
            runtimes_by_owner=runtimes_by_owner,
            runtimes_by_unresolved_cb=runtimes_by_unresolved_cb,
            unowned_runtimes_by_pool=unowned_runtimes_by_pool,
            pool_claimants=pool_claimants,
            cb_pool_by_id=cb_pool_by_id,
        )
        candidate_runtimes = _dedup_persona_candidate_runtime_bindings(all_candidate_runtimes)
        runtime = _select_preferred_runtime_binding(candidate_runtimes) or {}
        non_terminal_candidates = [
            rt for rt in candidate_runtimes if not _persona_fleet_runtime_is_retired_or_terminal(rt)
        ]
        effective_candidates = non_terminal_candidates or ([runtime] if runtime else [])
        effective_runtime_ids: Set[str] = set()
        effective_binding_ids: Set[str] = set()
        effective_capital_binding_ids: Set[str] = set()
        for rt in effective_candidates:
            rt_rid = str(rt.get("runtime_id") or "").strip()
            if rt_rid:
                effective_runtime_ids.add(rt_rid)
            effective_binding_ids.update(_persona_fleet_runtime_binding_ids(rt))
            effective_capital_binding_ids.update(
                _persona_fleet_runtime_capital_binding_ids(rt)
            )
        if runtime:
            rt_rid = str(runtime.get("runtime_id") or "").strip()
            if rt_rid:
                effective_runtime_ids.add(rt_rid)
            effective_binding_ids.update(_persona_fleet_runtime_binding_ids(runtime))
            effective_capital_binding_ids.update(
                _persona_fleet_runtime_capital_binding_ids(runtime)
            )
        if not effective_capital_binding_ids:
            effective_capital_binding_ids = _persona_fleet_active_persona_capital_binding_ids(
                p_bindings, pool_id
            )
        has_non_retired_runtime = bool(non_terminal_candidates) or (
            bool(runtime) and not _persona_fleet_runtime_is_retired_or_terminal(runtime)
        )
        runtime_id = (
            league_entry.get("runtime_id")
            or runtime.get("runtime_id")
            or runtime.get("id")
            or context_metadata.get("runtime_id")
            or context_metadata.get("runtime_binding_id")
            or metadata.get("runtime_binding_id")
        )
        runtime_id_key = str(runtime_id or "").strip()
        if runtime_id_key and (
            not effective_runtime_ids or runtime_id_key not in retired_runtime_ids_by_all
        ):
            effective_runtime_ids.add(runtime_id_key)
        row_retired_binding_ids: Set[str] = set()
        row_retired_capital_binding_ids: Set[str] = set()
        for rt in all_candidate_runtimes:
            if isinstance(rt, dict) and _persona_fleet_runtime_is_retired_or_terminal(rt):
                row_retired_binding_ids.update(_persona_fleet_runtime_binding_ids(rt))
                row_retired_capital_binding_ids.update(
                    _persona_fleet_runtime_capital_binding_ids(rt)
                )
        retired_lookup_rids = effective_runtime_ids | (
            {runtime_id_key} if runtime_id_key else set()
        )
        retired_binding_ids = set(row_retired_binding_ids)
        retired_capital_binding_ids = (
            set(row_retired_capital_binding_ids) | retired_capital_binding_ids_all
        )
        for rid in retired_lookup_rids:
            retired_binding_ids.update(retired_binding_ids_by_runtime.get(rid, set()))
            retired_capital_binding_ids.update(
                retired_capital_binding_ids_by_runtime.get(rid, set())
            )
        retired_binding_ids -= effective_binding_ids
        retired_capital_binding_ids -= effective_capital_binding_ids
        retired_runtime_ids = _persona_fleet_retired_runtime_ids(
            persona_id=persona_id,
            p_binding_keys=p_binding_keys,
            all_candidate_runtimes=all_candidate_runtimes,
            effective_runtime_ids=effective_runtime_ids,
            runtimes_by_owner=runtimes_by_owner,
            runtimes_by_unresolved_cb=runtimes_by_unresolved_cb,
            retired_only_runtime_ids_all=retired_only_runtime_ids_all,
        )
        deployment_stage = (
            league_entry.get("deployment_stage")
            or runtime.get("deployment_stage")
            or runtime.get("deployment_mode")
            or metadata.get("deployment_stage")
            or context_metadata.get("deployment_stage")
            or "none"
        )
        capital_mode = _persona_fleet_capital_mode(
            league_entry=league_entry,
            raw_metadata=metadata,
            binding=binding,
            runtime=runtime,
            deployment_stage=deployment_stage,
        )
        live_pool_id = _persona_fleet_live_capital_pool_id(
            capital_mode=capital_mode,
            pool_id=pool_id,
            league_entry=league_entry,
            raw_metadata=metadata,
            context_metadata=context_metadata,
            binding=binding,
        )
        paper_ledger_id = _persona_fleet_paper_ledger_id(
            persona_id=persona_id,
            capital_mode=capital_mode,
            league_entry=league_entry,
            raw_metadata=metadata,
            context_metadata=context_metadata,
            binding=binding,
            runtime=runtime,
        )
        paper_ledger = _persona_fleet_paper_ledger(
            paper_ledger_id=paper_ledger_id,
            persona_id=persona_id,
            league_entry=league_entry,
            raw_metadata=metadata,
            context_metadata=context_metadata,
        )
        market_scope = list(
            league_entry.get("market_scope")
            or context_metadata.get("market_scope")
            or []
        )
        asset_classes = list(context_metadata.get("asset_classes") or [])
        risk_flags = list(league_entry.get("risk_flags") or context_metadata.get("risk_flags") or [])
        lifecycle_state = str(persona.get("lifecycle_state") or persona.get("status") or "unknown")
        health = _persona_health_status(
            lifecycle_state=lifecycle_state,
            league_entry=league_entry,
            risk_flags=risk_flags,
        )
        score = _as_float(league_entry.get("league_score") or context_metadata.get("league_score"), 75.0)
        routed = int(routed_strategy_counts.get(persona_id, 0))
        open_findings = len(risk_flags) + int(metrics.get("violation_count") or 0)
        drill_target = runtime_id or persona_id
        governance_required = bool(
            league_entry.get("governance_required")
            if "governance_required" in league_entry
            else context_metadata.get("governance_required", True)
        )
        recommendation = (
            league_entry.get("recommendation")
            or context_metadata.get("recommended_governance_action")
            or ""
        )
        persona_status = str(
            metadata.get("persona_status")
            or league_entry.get("status")
            or persona.get("status")
            or lifecycle_state
        )
        # A terminal, frozen or suspended Persona owner record outranks
        # league and metadata status hints, as in the fleet projection.
        persona_record_state = _persona_record_projected_state(persona)
        if persona_record_state in _PERSONA_NON_RUNNING_PROJECTED_STATES:
            persona_status = persona_record_state
        data_source_status = (
            context_metadata.get("data_source_status")
            if isinstance(context_metadata.get("data_source_status"), dict)
            else {}
        )
        data_sources = (
            context_metadata.get("data_sources")
            if isinstance(context_metadata.get("data_sources"), list)
            else []
        )
        required_data_sources = (
            persona.get("required_data_sources")
            if isinstance(persona.get("required_data_sources"), list)
            else []
        )
        if not required_data_sources and isinstance(context_persona.get("required_data_sources"), list):
            required_data_sources = context_persona.get("required_data_sources") or []
        if persona_record_state != "retired":
            data_source_status, data_sources, source_health_bindings = _active_persona_service().overlay_source_health_truth(
                data_source_status,
                data_sources,
                required_data_sources=required_data_sources,
                thin=True,
            )
        else:
            source_health_bindings = []
        data_source_refs = (
            context_metadata.get("data_source_refs")
            if isinstance(context_metadata.get("data_source_refs"), list)
            else []
        )
        research_status = (
            context_metadata.get("research_status")
            if isinstance(context_metadata.get("research_status"), dict)
            else {}
        )
        research_refs = (
            context_metadata.get("research_refs")
            if isinstance(context_metadata.get("research_refs"), list)
            else []
        )
        current_research_projects = (
            context_metadata.get("current_research_projects")
            if isinstance(context_metadata.get("current_research_projects"), list)
            else []
        )
        human_needed = governance_required and str(recommendation).strip().lower() not in {
            "",
            "none",
            "no_change",
        }
        updated_at = (
            league_entry.get("updated_at")
            or persona.get("updated_at")
            or persona.get("last_active_at")
            or snapshot_at
        )
        ooda_stage = league_entry.get("ooda_stage") or context_metadata.get("ooda_stage")

        binding_ids = {str(binding.get("id") or binding.get("binding_id") or "").strip()}
        binding_ids.discard("")
        capital_pool_ids = {str(pool_id or "").strip()}
        capital_pool_ids.discard("")
        runtime_ids = {
            str(runtime.get("runtime_id") or runtime.get("id") or "").strip()
        }
        runtime_ids.discard("")
        active_incidents = _persona_fleet_active_incidents_for_row(
            incidents=incidents_list,
            persona_id=persona_id,
            binding_ids=binding_ids,
            capital_pool_ids=capital_pool_ids,
            runtime_ids=runtime_ids,
        )

        artifact_ids = set()
        if runtime:
            art_id = str(runtime.get("artifact_id") or "").strip()
            if art_id:
                artifact_ids.add(art_id)

        incident_ids = {
            str(incident.get("incident_id") or incident.get("id") or "").strip()
            for incident in active_incidents
            if str(incident.get("incident_id") or incident.get("id") or "").strip()
        }

        effective_pool_ids: Set[str] = set(capital_pool_ids)
        if not effective_pool_ids:
            for rt in (*effective_candidates, runtime):
                if isinstance(rt, dict):
                    rt_pool = _persona_fleet_runtime_pool_id(rt, cb_pool_by_id)
                    if rt_pool:
                        effective_pool_ids.add(rt_pool)
        telemetry_summaries = [
            t
            for t in all_telemetry
            if isinstance(t, dict)
            and (
                persona_id in _persona_fleet_telemetry_persona_ids(t)
                or bool(
                    effective_runtime_ids
                    and (_persona_fleet_telemetry_runtime_ids(t) & effective_runtime_ids)
                )
            )
            and _persona_fleet_telemetry_eligible_for_binding(
                t,
                effective_binding_ids=effective_binding_ids,
                retired_binding_ids=retired_binding_ids,
                has_non_retired_runtime=has_non_retired_runtime,
                persona_id=persona_id,
                effective_capital_binding_ids=effective_capital_binding_ids,
                retired_capital_binding_ids=retired_capital_binding_ids,
                cb_persona_by_id=cb_persona_by_id,
                effective_pool_ids=effective_pool_ids,
                cb_pool_by_id=cb_pool_by_id,
                retired_runtime_ids=retired_runtime_ids,
            )
        ]
        telemetry_rollup = _management_telemetry_rollup(telemetry_summaries)
        telemetry_sharpe_values = [
            value
            for value in (
                _management_first_float(
                    summary,
                    "sharpe",
                    "sharpe_ratio",
                    "summary.sharpe",
                    "summary.sharpe_ratio",
                )
                for summary in telemetry_summaries
            )
            if value is not None
        ]
        telemetry_trade_values = [
            value
            for value in (
                _management_first_float(summary, "total_trades", "summary.total_trades")
                for summary in telemetry_summaries
            )
            if value is not None
        ]
        telemetry_metrics = {
            "pnl": telemetry_rollup.get("total_pnl"),
            "max_drawdown": telemetry_rollup.get("max_drawdown"),
            "fill_rate": telemetry_rollup.get("average_fill_rate"),
            "total_trades": int(sum(telemetry_trade_values)) if telemetry_trade_values else None,
            "sharpe": _management_avg(telemetry_sharpe_values),
        }
        telemetry_has_performance = any(value is not None for value in telemetry_metrics.values())
        is_seed_row = bool(metadata.get("is_market_persona_default") or metadata.get("seed_row"))

        mutation_projection = _persona_fleet_mutation_projection(
            persona_id=persona_id,
            updated_at=updated_at,
            evolution_decisions=all_decisions,
            artifact_ids=artifact_ids,
            incident_ids=incident_ids,
        )

        item = {
            "id": persona_id,
            "persona_id": persona_id,
            "personaId": persona_id,
            **mutation_projection,
            "name": persona.get("name") or persona_id,
            "persona_name": persona.get("name") or persona_id,
            "personaName": persona.get("name") or persona_id,
            "owner": metadata.get("owner")
            or metadata.get("owner_id")
            or persona.get("owner")
            or "pathreon-management",
            "mode": deployment_stage,
            "status": health,
            "health": health,
            "score": score,
            "ooda": _management_fleet_ooda_label(ooda_stage),
            "autonomy": _management_fleet_autonomy(
                deployment_stage=deployment_stage,
                governance_required=governance_required,
                human_needed=human_needed,
            ),
            "perf_delta": _trading_performance_delta(),
            "perfDelta": _trading_performance_delta(),
            "has_trading_telemetry": telemetry_has_performance,
            "hasTradingTelemetry": telemetry_has_performance,
            "is_market_persona_default": is_seed_row,
            "isMarketPersonaDefault": is_seed_row,
            "seed_row": is_seed_row,
            "seedRow": is_seed_row,
            "human_needed": human_needed,
            "humanNeeded": human_needed,
            "last_mutation": str(updated_at)[:10],
            "lastMutation": str(updated_at)[:10],
            "state": persona_status,
            "current_work": context_metadata.get("current_work"),
            "currentWork": context_metadata.get("current_work"),
            "routed_strategies": routed,
            "routedStrategies": routed,
            "open_findings": open_findings,
            "openFindings": open_findings,
            "market_scope": market_scope,
            "marketScope": market_scope,
            "asset_classes": asset_classes,
            "assetClasses": asset_classes,
            "capital_mode": capital_mode,
            "capitalMode": capital_mode,
            "paper_ledger_id": paper_ledger_id,
            "paperLedgerId": paper_ledger_id,
            "paper_ledger": paper_ledger,
            "paperLedger": paper_ledger,
            "legacy_paper_capital_pool_id": pool_id if capital_mode == "paper" else None,
            "legacyPaperCapitalPoolId": pool_id if capital_mode == "paper" else None,
            "capital_pool_id": live_pool_id,
            "capitalPoolId": live_pool_id,
            "runtime_id": runtime_id,
            "runtimeId": runtime_id,
            "deployment_stage": deployment_stage,
            "deploymentStage": deployment_stage,
            "ooda_stage": ooda_stage,
            "oodaStage": ooda_stage,
            "persona_cycle_health": project_persona_cycle_health(persona, cycle_packets),
            "recommendation": recommendation,
            "governance_required": governance_required,
            "governanceRequired": governance_required,
            "data_source_status": json.loads(json.dumps(data_source_status)),
            "dataSourceStatus": json.loads(json.dumps(data_source_status)),
            "data_sources": json.loads(json.dumps(data_sources)),
            "dataSources": json.loads(json.dumps(data_sources)),
            "data_source_refs": json.loads(json.dumps(data_source_refs)),
            "dataSourceRefs": json.loads(json.dumps(data_source_refs)),
            "required_data_sources": json.loads(json.dumps(required_data_sources)),
            "requiredDataSources": json.loads(json.dumps(required_data_sources)),
            "source_health_bindings": json.loads(json.dumps(source_health_bindings)),
            "sourceHealthBindings": json.loads(json.dumps(source_health_bindings)),
            "research_status": json.loads(json.dumps(research_status)),
            "researchStatus": json.loads(json.dumps(research_status)),
            "research_refs": json.loads(json.dumps(research_refs)),
            "researchRefs": json.loads(json.dumps(research_refs)),
            "current_research_projects": json.loads(json.dumps(current_research_projects)),
            "currentResearchProjects": json.loads(json.dumps(current_research_projects)),
            "metrics": {
                "pnl": _as_float(metrics.get("pnl")),
                "sharpe": _as_float(metrics.get("sharpe")),
                "sortino": _as_float(metrics.get("sortino")),
                "max_drawdown": _as_float(metrics.get("max_drawdown")),
                "win_rate": _as_float(metrics.get("win_rate")),
                "trading_cost_bps": _as_float(metrics.get("trading_cost_bps")),
                "stability_score": _as_float(metrics.get("stability_score")),
                "human_interventions": int(metrics.get("human_interventions") or 0),
                "training_improvement_pct": _as_float(metrics.get("training_improvement_pct")),
                "violation_count": int(metrics.get("violation_count") or 0),
            },
            "risk_flags": risk_flags,
            "riskFlags": risk_flags,
            "updated_at": updated_at,
            "drill_down": {
                "kind": "runtime" if runtime_id else "persona",
                "href": f"/management/runtimes/{drill_target}" if runtime_id else f"/personas/{persona_id}",
                "runtime_id": runtime_id,
                "persona_id": persona_id,
            },
            "drillDown": {
                "kind": "runtime" if runtime_id else "persona",
                "href": f"/management/runtimes/{drill_target}" if runtime_id else f"/personas/{persona_id}",
                "runtimeId": runtime_id,
                "personaId": persona_id,
            },
        }
        items.append(item)
    return sorted(
        items,
        key=lambda item: (
            -_as_float(item.get("score")),
            str(item.get("persona_id") or ""),
        ),
    )


# ---------------------------------------------------------------------------
# PersonaService Class
# ---------------------------------------------------------------------------


PAPER_ADVISORY_CAPABILITIES = ("persona_opinion",)
PAPER_ADVISORY_ENVIRONMENT_CEILING = "paper"
PAPER_ADVISORY_ACTOR = "persona_paper_advisory_reconcile"
_PAPER_ADVISORY_LIFECYCLES = frozenset({"paper_running", "paper_only", "paper_owner"})
_PAPER_ADVISORY_EXCLUDED_STATUSES = frozenset({"suspended", "archived", "retired", "frozen"})


class PersonaAdvisoryAdmissionError(RuntimeError):
    """The Persona is not eligible for, or the owner refused, advisory admission."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def paper_advisory_snapshot_id(persona_id: str) -> str:
    return f"cap-advisory-{persona_id}"


def paper_advisory_ineligibility(raw: Mapping[str, Any]) -> str:
    """Return a reason the Persona may not be admitted, or '' when eligible."""

    metadata = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    lifecycle = str(raw.get("lifecycle_state") or "").strip().lower()
    status = str(raw.get("status") or "").strip().lower()
    if lifecycle in {"retired", "suspended", "archived", "frozen", "draft"} or status in _PAPER_ADVISORY_EXCLUDED_STATUSES:
        return "persona_not_active"
    recon = str(metadata.get("provisioning_reconciliation_state") or "").strip().lower()
    # The owner stores a running Paper Persona as research_only plus the
    # reconciled projection in metadata; nothing else is Paper-eligible.
    if lifecycle in _PAPER_ADVISORY_LIFECYCLES or (lifecycle == "research_only" and recon == "paper_running"):
        return ""
    return "persona_not_paper_running"


class PersonaAdvisoryAdmissionPort:
    """Owner-backed, idempotent advisory (persona_opinion only) admission.

    Writes one deterministic capability snapshot receipt and an explicit
    ``paper`` environment ceiling through the Persona owner.  Grants no order,
    capital or runtime authority and never raises a ceiling above ``paper``.
    """

    def __init__(self, *, persona_mutation_port: Any) -> None:
        self._port = persona_mutation_port

    def ensure(self, persona_id: str, raw: Mapping[str, Any], *, generated_at: str) -> Dict[str, Any]:
        reason = paper_advisory_ineligibility(raw)
        if reason:
            raise PersonaAdvisoryAdmissionError(reason)
        upsert = getattr(self._port, "upsert_persona_capability_snapshot", None)
        if not callable(upsert):
            raise PersonaAdvisoryAdmissionError("capability_owner_unavailable")
        metadata = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
        existing_ceiling = str(metadata.get("environment_ceiling") or "").strip().lower()
        if existing_ceiling not in ("", PAPER_ADVISORY_ENVIRONMENT_CEILING, "research", "shadow"):
            raise PersonaAdvisoryAdmissionError("environment_ceiling_exceeds_paper_advisory")
        snapshot_id = paper_advisory_snapshot_id(persona_id)
        try:
            snapshot = upsert(
                snapshot_id=snapshot_id,
                persona_id=persona_id,
                capabilities=list(PAPER_ADVISORY_CAPABILITIES),
                generated_at=generated_at,
                source_refs=["persona_paper_advisory_reconcile"],
                metadata={"scope": "paper_advisory"},
                actor_id=PAPER_ADVISORY_ACTOR,
            )
        except Exception as exc:  # owner conflicts/unavailability surface as precondition
            raise PersonaAdvisoryAdmissionError(f"capability_owner_rejected: {exc}") from exc
        if existing_ceiling != PAPER_ADVISORY_ENVIRONMENT_CEILING or metadata.get("capability_snapshot_id") != snapshot_id:
            updated = self._port.update_persona(
                persona_id,
                metadata={
                    "capability_snapshot_id": snapshot_id,
                    "environment_ceiling": PAPER_ADVISORY_ENVIRONMENT_CEILING,
                },
            )
            if updated is None:
                raise PersonaAdvisoryAdmissionError("persona_not_found_by_owner")
        return {
            "persona_id": persona_id,
            "capability_snapshot_id": snapshot_id,
            "capabilities": list(snapshot.get("capabilities") or PAPER_ADVISORY_CAPABILITIES),
            "environment_ceiling": PAPER_ADVISORY_ENVIRONMENT_CEILING,
        }


class PersonaService:
    """Canonical domain application service for persona operations.

    Note on cohesive size exception (SD4.2A/section D):
    PersonaService intentionally consolidates all persona application use cases,
    including league table composition, quarterly ranking orchestration,
    recommendations, and promotion review decisions, to ensure single-responsibility
    write-owner mediation and transaction boundaries without fragmented mechanical
    sub-service splitting.
    """

    def __init__(
        self,
        *,
        read_store: Optional[Union[ReadSurfacePorts, Callable[[], ReadSurfacePorts]]] = None,
        command_store: Optional[Union[CommandStore, Callable[[], CommandStore]]] = None,
        provisioning_store: Optional[Union[PersonaProvisioningStore, MemoryPersonaProvisioningStore, Callable[[], Any]]] = None,
        write_owner: Optional[Union[PersonaRegistryHttpWritePort, PersonaMutationPort, Callable[[], Any]]] = None,
        ranking_write_owner: Optional[Union[RankingSnapshotReadPort, Callable[[], RankingSnapshotReadPort]]] = None,
        get_read_store: Optional[Callable[[], ReadSurfacePorts]] = None,
        get_command_store: Optional[Callable[[], CommandStore]] = None,
        get_provisioning_store: Optional[Callable[[], Any]] = None,
        get_ranking_write_owner: Optional[Callable[[], RankingSnapshotReadPort]] = None,
        utc_now_fn: Optional[Callable[[], str]] = None,
        bff_error_fn: Optional[Callable[..., HTTPException]] = None,
        snapshot_meta_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        dataset_surface_status_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        raise_if_read_surface_unavailable_fn: Optional[Callable[..., None]] = None,
        source_health_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        resolved_write_owner = write_owner
        if resolved_write_owner is None:
            raise RuntimeError("Required persona write_owner is absent; failing startup closed.")

        resolved_read_store = (
            read_store
            or (get_read_store() if get_read_store is not None else None)
        )
        if resolved_read_store is None:
            raise RuntimeError("Required read_surface/read_store is absent; failing startup closed.")

        resolved_ranking_write_owner = (
            ranking_write_owner
            or (get_ranking_write_owner() if get_ranking_write_owner is not None else None)
        )
        if resolved_ranking_write_owner is None:
            raise RuntimeError("Required ranking_write_owner is absent; failing startup closed.")

        resolved_command_store = (
            command_store
            or (get_command_store() if get_command_store is not None else None)
        )
        if resolved_command_store is None:
            raise RuntimeError("Required command_store is absent; failing startup closed.")

        self._write_owner = resolved_write_owner
        self._read_store = resolved_read_store
        self._ranking_write_owner = resolved_ranking_write_owner
        self._command_store = resolved_command_store
        self._provisioning_store = provisioning_store
        self._get_read_store = lambda: self._read_store
        self._get_command_store = lambda: self._command_store
        self._get_provisioning_store = get_provisioning_store or (lambda: self._provisioning_store or _persona_provisioning_store())
        self._get_ranking_write_owner = lambda: self._ranking_write_owner
        self._utc_now = utc_now_fn or _utc_now_rfc3339
        self._bff_error = bff_error_fn or _bff_error
        self._snapshot_meta = snapshot_meta_fn or _snapshot_meta
        self._dataset_surface_status = dataset_surface_status_fn or self.dataset_surface_status
        self._raise_if_read_surface_unavailable = (
            raise_if_read_surface_unavailable_fn or _raise_if_read_surface_unavailable
        )
        # Instance-owned source-health overlay cache/TTL. Deliberately not a
        # module-global: two PersonaService instances (e.g. in isolated tests)
        # must never share or invalidate each other's cached truth.
        self._source_health_clock = source_health_clock
        self._source_health_cache: Dict[str, Any] = {"at": 0.0, "by_connector": None, "truth_by_connector": None}
        # Single-flight guard: the fleet prefetch worker and the request thread
        # must share one in-flight cold/expired source-truth read.
        self._source_health_read_lock = threading.Lock()

    def get_read_store(self) -> Any:
        return self._get_read_store()

    def get_command_store(self) -> Any:
        return self._get_command_store()

    def get_provisioning_store(self) -> Any:
        return self._get_provisioning_store()

    def get_ranking_write_owner(self) -> Any:
        return self._get_ranking_write_owner()

    def get_write_owner(self) -> Any:
        return self._write_owner

    def read_strategy_pool(
        self,
        persona_id: str,
        tenant_id: str,
        *,
        authorization: Optional[str],
        snapshot_at: str,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Read owner pool observations for an authorized, tenant-scoped persona.

        Detail routes resolve the persona and caller tenant before this use case.
        The existing owner port preserves unavailable sections and version/digest
        checks, using this application's bound cycle read owner.
        """
        return PersonaPoolViewsPort(
            read_store=self.get_read_store(), authorization=authorization,
        ).read(persona_id, tenant_id, snapshot_at=snapshot_at)

    def read_persona_cycle(self, persona_id, tenant_id, *, identity, authorization, snapshot_at,
                           lifecycle_state=None):
        """Compose authorized detail reads from the existing owning services."""
        from .cycle_views import cycle_owner_lifecycle, read_cycle_views
        # The route passes the projected record state; the day check needs the
        # owner's own lifecycle_state (registrar rule), so read the owner record.
        try:
            owner_record = self.get_read_store().get_persona(persona_id)
        except Exception:
            owner_record = None
        if isinstance(owner_record, dict):
            lifecycle_state = cycle_owner_lifecycle(owner_record)
        else:
            lifecycle_state = None
        return read_cycle_views(self.get_read_store(), persona_id, tenant_id, identity,
                                authorization, snapshot_at, lifecycle_state=lifecycle_state)

    def read_persona_cycle_health(self, tenant_id, persona_ids):
        """One controller owner read for the authorized Management page."""
        return _shared_fleet_cycle_health(self.get_read_store(), tenant_id, persona_ids)

    def _source_ingest_truth_by_connector(self) -> Dict[str, Dict[str, Any]]:
        """Sole implementation of the TTL-cached source-ingest truth read.

        Cache state lives on this instance (``self._source_health_cache``),
        not a module global, so runtime/persona/assistant consumers sharing
        this one service instance also share this one cache, while two
        separate PersonaService instances never leak state into each other.
        """

        cache = self._source_health_cache

        def _fresh() -> Optional[Dict[str, Dict[str, Any]]]:
            cached = cache.get("truth_by_connector")
            if cached is not None and (self._source_health_clock() - float(cache.get("at") or 0.0)) < _SOURCE_HEALTH_OVERLAY_TTL:
                return cached
            return None

        hit = _fresh()
        if hit is not None:
            return hit
        with self._source_health_read_lock:
            hit = _fresh()
            if hit is not None:
                return hit
            return self._read_source_ingest_truth_locked(cache)

    def _read_source_ingest_truth_locked(self, cache: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        now = self._source_health_clock()
        read_store = self.get_read_store()
        truth: Dict[str, Dict[str, Any]] = {}
        try:
            registry = read_store.get_source_connector_registry()
            for connector in (registry.get("connectors") or []):
                if not isinstance(connector, dict):
                    continue
                connector_id = str(connector.get("connector_id") or "").strip()
                if connector_id:
                    truth.setdefault(connector_id, {})["connector"] = _clone_json_value(connector)
        except Exception:  # read-only enrichment must never break persona surfaces
            pass

        try:
            snapshot = read_store.get_source_health_usage_snapshot()
            for source in (snapshot.get("sources") or []):
                if not isinstance(source, dict):
                    continue
                health = source.get("health") if isinstance(source.get("health"), dict) else {}
                connector_id = str(health.get("source_id") or "").strip()
                if connector_id:
                    truth.setdefault(connector_id, {})["health"] = _clone_json_value(health)
                    truth[connector_id]["usage_aggregate_30d"] = _clone_json_value(
                        source.get("usage_aggregate_30d") or {}
                    )
                    if source.get("recommendation") is not None:
                        truth[connector_id]["recommendation"] = _clone_json_value(source.get("recommendation"))
        except Exception:  # read-only enrichment must never break persona surfaces
            pass

        cache["at"] = now
        cache["truth_by_connector"] = truth
        cache["by_connector"] = {
            connector_id: payload["health"]
            for connector_id, payload in truth.items()
            if isinstance(payload.get("health"), dict)
        }
        return truth

    def overlay_source_health_truth(
        self,
        data_source_status: Any,
        data_sources: Any,
        *,
        required_data_sources: Optional[List[Dict[str, Any]]] = None,
        thin: bool = False,
    ) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Sole implementation of the source-health overlay projection.

        ``thin=True`` keeps every scalar/status/binding-availability result but
        omits the rich connector health blobs (``connector_health``,
        ``required_source_health``, bindings detail) for list-style callers
        that never expose them; the default rich result is unchanged.

        Within one request read scope, identical inputs resolved against the
        same truth snapshot reuse one computed overlay; every caller still
        receives its own independent copy.
        """

        truth_by_connector = self._source_ingest_truth_by_connector()
        try:
            request_key = (
                "persona_source_health_overlay",
                thin,
                id(self),
                id(truth_by_connector),
                json.dumps(
                    [data_source_status, data_sources, required_data_sources],
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            )
        except (TypeError, ValueError):
            return self._compute_source_health_overlay(
                data_source_status, data_sources, required_data_sources, truth_by_connector, thin
            )
        # The truth snapshot is held in the cached value so its id stays unique.
        _, shared = cached_owner_call(
            request_key,
            lambda: (
                truth_by_connector,
                self._compute_source_health_overlay(
                    data_source_status, data_sources, required_data_sources, truth_by_connector, thin
                ),
            ),
        )
        return _clone_json_value(shared)

    def _compute_source_health_overlay(
        self,
        data_source_status: Any,
        data_sources: Any,
        required_data_sources: Optional[List[Dict[str, Any]]],
        truth_by_connector: Dict[str, Dict[str, Any]],
        thin: bool = False,
    ) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]]]:
        dss = _clone_json_value(data_source_status) if isinstance(data_source_status, dict) else {}
        srcs = _clone_json_value(data_sources) if isinstance(data_sources, list) else []
        provider_statuses = dss.get("provider_statuses")
        if not isinstance(provider_statuses, dict):
            provider_statuses = {}
            dss["provider_statuses"] = provider_statuses

        connector_health: List[Dict[str, Any]] = []
        live_connector_ids: List[str] = []
        static_source_labels: List[str] = []
        for source in srcs:
            if not isinstance(source, dict):
                continue
            provider_key = str(source.get("provider_key") or source.get("providerKey") or "").strip()
            connector_id, truth = _select_source_truth(
                _connector_candidates_for_provider(source),
                truth_by_connector,
            )
            if connector_id and truth:
                projection = _source_truth_projection(connector_id, truth, thin=thin)
                has_live_health = bool(projection.get("source_health_available"))
                original_status = source.get("status")
                original_reason = source.get("reason")
                original_secret_ref = source.get("secret_ref")
                source.update(projection)
                if not has_live_health:
                    # Registry entry present but health-usage-snapshot has no live health;
                    # preserve the honest static defaults so read_unavailable /
                    # credential_unavailable are not silently overwritten.
                    if original_status:
                        source["status"] = original_status
                    if original_reason is not None:
                        source["reason"] = original_reason
                    if original_secret_ref is not None:
                        source["secret_ref"] = original_secret_ref
                elif original_status == "credential_unavailable":
                    # credential_unavailable is only upgraded when source-ingest confirms
                    # health.status=ok.  A degraded/failed health snapshot (e.g. missing
                    # API key reported by source-ingest) must NOT silently flip the status
                    # to source_health_degraded — the operator must see credential_unavailable
                    # with the secret_ref until the key is present and health is green.
                    if str(projection.get("health_status") or "").strip().lower() != "ok":
                        source["status"] = original_status
                        if original_reason is not None:
                            source["reason"] = original_reason
                        if original_secret_ref is not None:
                            source["secret_ref"] = original_secret_ref
                if provider_key:
                    provider_statuses[provider_key] = source["status"]
                if has_live_health:
                    connector_health.append(projection)
                    live_connector_ids.append(connector_id)
            else:
                source.setdefault("health_source", "static_metadata")
                source.setdefault("healthSource", "static_metadata")
                source.setdefault("static_label", True)
                source.setdefault("staticLabel", True)
                if provider_key in _SOURCE_PROVIDER_CONNECTOR_CANDIDATES:
                    static_source_labels.append(provider_key)

        if thin:
            bindings = []
            has_bound_truth = any(
                isinstance(requirement, dict)
                and _select_source_truth(
                    [
                        str(candidate).strip()
                        for candidate in (requirement.get("connector_candidates") or [])
                        if str(candidate).strip()
                    ],
                    truth_by_connector,
                )[1]
                for requirement in (required_data_sources or [])
            )
        else:
            bindings = _source_health_bindings_from_requirements(required_data_sources or [], truth_by_connector)
            has_bound_truth = any(binding.get("health_source") == "source_ingest" for binding in bindings)
        has_live_truth = bool(connector_health) or has_bound_truth
        dss["source_health_source"] = "source_ingest" if has_live_truth else "static_metadata"
        dss["sourceHealthSource"] = dss["source_health_source"]
        dss["live_ingestion_enabled"] = bool(has_live_truth)
        if not thin:
            dss["connector_health"] = _clone_json_value(connector_health)
            dss["connectorHealth"] = _clone_json_value(connector_health)
        dss["live_source_connector_ids"] = list(dict.fromkeys(live_connector_ids))
        dss["liveSourceConnectorIds"] = dss["live_source_connector_ids"]
        dss["static_source_labels"] = sorted(set(static_source_labels))
        dss["staticSourceLabels"] = dss["static_source_labels"]
        if not thin:
            dss["required_source_health"] = _clone_json_value(bindings)
            dss["requiredSourceHealth"] = _clone_json_value(bindings)
        _upgrade_all_green_data_source_state(dss)
        return dss, srcs, bindings

    def build_persona_health_items(
        self,
        snapshot_at: str,
        *,
        include_market_persona_defaults: bool = False,
        league: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        """Sole implementation of the execution persona-health projection.

        Runtime, Persona and Assistant consumers all call this same bound
        method on the one app-scoped PersonaService instance.
        """

        token = _current_persona_service.set(self)
        try:
            return _build_persona_health_items_impl(
                snapshot_at,
                include_market_persona_defaults=include_market_persona_defaults,
                league=league,
            )
        finally:
            _current_persona_service.reset(token)

    def read_surface_meta(
        self,
        dataset: str,
        surface_key: str,
        *,
        snapshot_at: Optional[str] = None,
        total: Optional[int] = None,
        surface: Optional[Dict[str, Any]] = None,
        has_data: Optional[bool] = None,
        missing_message: Optional[str] = None,
        degraded_reason: Optional[str] = None,
        unavailable_reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        token = _current_persona_service.set(self)
        try:
            return _read_surface_meta(
                dataset,
                surface_key,
                read_store=self._read_store,
                snapshot_at=snapshot_at,
                total=total,
                surface=surface,
                has_data=has_data,
                missing_message=missing_message,
                degraded_reason=degraded_reason,
                unavailable_reason=unavailable_reason,
                service_surface_rules=True,
            )
        finally:
            _current_persona_service.reset(token)

    def dataset_surface_status(
        self,
        dataset: str,
        *,
        snapshot_at: Optional[str] = None,
        has_data: Optional[bool] = None,
        missing_message: Optional[str] = None,
        source: Optional[str] = None,
        read_store: Optional[Any] = None,
    ) -> Dict[str, Any]:
        token = _current_persona_service.set(self)
        try:
            return _dataset_surface_status(
                dataset,
                read_store=read_store if read_store is not None else self._read_store,
                snapshot_at=snapshot_at,
                has_data=has_data,
                missing_message=missing_message,
                source=source,
                service_surface_rules=True,
            )
        finally:
            _current_persona_service.reset(token)

    def list_personas(
        self,
        *,
        lifecycle_state: Optional[str] = None,
        mandate: Optional[str] = None,
        strategy_family: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        read_store = self.get_read_store()
        return read_store.list_personas(
            lifecycle_state=lifecycle_state,
            mandate=mandate,
            strategy_family=strategy_family,
        )

    def get_persona(self, persona_id: str) -> Optional[Dict[str, Any]]:
        read_store = self.get_read_store()
        return read_store.get_persona(persona_id)

    def get_bindings_for_persona(self, persona_id: str) -> List[Dict[str, Any]]:
        read_store = self.get_read_store()
        return read_store.get_bindings_for_persona(persona_id) or []

    def get_capability_snapshot_for_persona(self, persona_id: str) -> Optional[Dict[str, Any]]:
        read_store = self.get_read_store()
        return read_store.get_capability_snapshot_for_persona(persona_id)

    def capability_tool_catalog(self, *, include_stored: bool = False) -> List[Dict[str, Any]]:
        """Resolve catalog metadata without exposing the read store to routes."""
        return tool_records(
            self.get_read_store(),
            stored_records=_tool_fixture_records() if include_stored else (),
        )

    def capability_skill_catalog(self) -> List[Dict[str, Any]]:
        return skill_records(stored_records=_skill_fixture_records())

    def get_capital_pool(self, capital_pool_id: Optional[str]) -> Optional[Dict[str, Any]]:
        read_store = self.get_read_store()
        return read_store.get_capital_pool(capital_pool_id) if capital_pool_id else None

    def get_sessions_for_persona(self, persona_id: str) -> List[Dict[str, Any]]:
        read_store = self.get_read_store()
        return read_store.get_sessions_for_persona(persona_id) or []

    def get_teaching_sessions_for_persona(self, persona_id: str) -> List[Dict[str, Any]]:
        read_store = self.get_read_store()
        return read_store.get_teaching_sessions_for_persona(persona_id) or []

    def get_persona_allowed_actions(self, persona_id: str) -> Optional[Dict[str, Any]]:
        read_store = self.get_read_store()
        return read_store.get_persona_allowed_actions(persona_id)

    def list_runtime_bindings(self) -> List[Dict[str, Any]]:
        read_store = self.get_read_store()
        return list(read_store.list_runtime_bindings() or [])

    def list_incidents(self) -> List[Dict[str, Any]]:
        read_store = self.get_read_store()
        return list(read_store.list_incidents() or [])

    def list_evolution_decisions(self) -> List[Dict[str, Any]]:
        read_store = self.get_read_store()
        return list(read_store.list_evolution_decisions() or [])

    def list_deployment_plans(self) -> List[Dict[str, Any]]:
        read_store = self.get_read_store()
        return list(read_store.list_deployment_plans() or [])

    def get_deployment_plan(self, plan_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not plan_id:
            return None
        read_store = self.get_read_store()
        fetcher = getattr(read_store, "get_deployment_plan", None)
        return fetcher(plan_id) if callable(fetcher) else None

    def list_approval_decisions(self) -> List[Dict[str, Any]]:
        read_store = self.get_read_store()
        target_store = getattr(read_store, "_inner", read_store)
        ooda = getattr(target_store, "ooda_management", None)
        rq = getattr(ooda, "review_queue", None)
        reader = getattr(rq, "_approval_decisions_reader", None)
        if (
            callable(reader)
            and getattr(type(target_store), "list_approval_decisions", None) is ReadSurfacePorts.list_approval_decisions
            and "list_approval_decisions" not in getattr(read_store, "__dict__", {})
            and "list_approval_decisions" not in getattr(target_store, "__dict__", {})
            and "list_approval_queue_items" not in getattr(ooda, "__dict__", {})
            and "list_approval_queue_items" not in getattr(rq, "__dict__", {})
        ):
            if not getattr(reader, "_is_request_scoped_review_reader", False) and hasattr(rq, "_wrap_request_scoped_reader"):
                reader = rq._wrap_request_scoped_reader("approval_decisions", reader)
                rq._approval_decisions_reader = reader
            try:
                return [item for item in (reader() or []) if isinstance(item, dict)]
            except Exception:
                if target_store is not read_store:
                    return []
                raise
        return list(read_store.list_approval_decisions() or [])

    def get_approval_decision(self, decision_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not decision_id:
            return None
        read_store = self.get_read_store()
        fetcher = getattr(read_store, "get_approval_decision", None)
        return fetcher(decision_id) if callable(fetcher) else None

    def get_persona_containment(self, persona_id: str) -> Optional[Dict[str, Any]]:
        read_store = self.get_read_store()
        return read_store.get_persona_containment(persona_id)

    def get_route_policy_for_persona(self, persona_id: str) -> Optional[Dict[str, Any]]:
        read_store = self.get_read_store()
        fetcher = getattr(read_store, "get_route_policy_for_persona", None)
        return fetcher(persona_id) if callable(fetcher) else None

    def get_persona_consult_policy(self, persona_id: str) -> Optional[Dict[str, Any]]:
        read_store = self.get_read_store()
        fetcher = getattr(read_store, "get_persona_consult_policy", None)
        return fetcher(persona_id) if callable(fetcher) else None

    def list_consultations_for_persona(self, persona_id: str) -> Optional[List[Dict[str, Any]]]:
        read_store = self.get_read_store()
        fetcher = getattr(read_store, "list_consultations_for_persona", None)
        return fetcher(persona_id) if callable(fetcher) else None

    def list_sessions_for_persona(self, persona_id: str, status: Optional[str] = None) -> List[Dict[str, Any]]:
        read_store = self.get_read_store()
        return read_store.list_sessions_for_persona(persona_id, status=status) or []

    def get_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        read_store = self.get_read_store()
        return read_store.get_session(session_id)

    def get_capability_snapshot(self, snapshot_id: Optional[str]) -> Optional[Dict[str, Any]]:
        read_store = self.get_read_store()
        return read_store.get_capability_snapshot(snapshot_id) if snapshot_id else None

    def list_teaching_sessions_for_persona(self, persona_id: str, status: Optional[str] = None) -> List[Dict[str, Any]]:
        read_store = self.get_read_store()
        return read_store.list_teaching_sessions_for_persona(persona_id, status=status) or []

    def get_persona_league_entry(self, persona_id: str) -> Optional[Dict[str, Any]]:
        read_store = self.get_read_store()
        return read_store.get_persona_league_entry(persona_id)

    @request_read_scope()
    def patch_persona(
        self,
        persona_id: str,
        payload: Dict[str, Any],
        identity: Any,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Execute the PATCH persona command objective and manage persistence and idempotency."""
        resolved_key = _resolve_final_idempotency_key(idempotency_key)
        caller_tenant = str(_bff_me_tenant_payload(identity, requested_tenant=None)["id"])
        raw = self.get_persona(persona_id)
        if not raw:
            directory = _get_persona_directory_snapshot(caller_tenant)
            raw = directory.records_by_id.get(persona_id)
        raw_tenant = _persona_record_tenant_id(raw) if raw else ""
        if raw and (not raw_tenant or raw_tenant != caller_tenant):
            raw = None
        if not raw:
            raise self._bff_error(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                "Persona not found",
                f"Persona {persona_id} does not exist",
            )
        from .risk_changes import paper_pool_id, project_risk_change, key_issued_at_ms

        risk_pool_id = None
        if "risk" in payload:
            try:
                risk_pool_id = paper_pool_id(raw)
            except ValueError as exc:
                raise self._bff_error(409, ErrorCode.PRECONDITION_FAILED, "Paper pool identity conflict", str(exc)) from exc
            if risk_pool_id and payload["risk"] not in ("low", "medium", "high"):
                raise self._bff_error(422, ErrorCode.VALIDATION_FAILED, "Invalid risk tier", "risk must be low, medium or high")
        cache_key = ":".join(
            ("persona-patch", caller_tenant, identity.operator_id, resolved_key)
        )
        request_hash = _stable_json_hash(
            {
                "route": "PATCH /bff/personas/{persona_id}",
                "tenant_id": caller_tenant,
                "operator_id": identity.operator_id,
                "id": persona_id,
                "payload": payload,
            }
        )
        cached = _strategy_persona_idempotency_check(cache_key, request_hash)
        if cached is not None and not risk_pool_id:
            return cached
        snapshot_at = self._utc_now()
        routed = _routed_strategies_for_persona(persona_id)
        base = _project_persona_dto(raw or {"persona_id": persona_id}, routed_strategies=routed)
        for field in (
            "name", "risk",
            "archetype", "routedStrategies", "successRate",
        ):
            if field in payload:
                base[field] = payload[field]
        if "risk" in payload:
            if risk_pool_id:
                issued_at_ms = key_issued_at_ms(resolved_key)
                try:
                    risk_request_id = _stable_json_hash({"tenant": caller_tenant, "persona": persona_id,
                                                         "actor": identity.operator_id, "key": resolved_key})
                    risk_change = _chain_paper_capital_coordinator(caller_tenant).change_paper_risk_profile(
                        tenant_id=caller_tenant, persona_id=persona_id, pool_id=risk_pool_id,
                        profile=payload["risk"],
                        requested_by=identity.operator_id,
                        request_id=risk_request_id,
                        request_hash=request_hash,
                        issued_at_ms=issued_at_ms,
                    )
                except Exception as exc:
                    conflict = getattr(exc, "reason_code", "") in {
                        "paper_risk_change_idempotency_conflict", "paper_risk_change_revision_conflict",
                        "paper_risk_change_key_stale",
                    }
                    raise self._bff_error(409 if conflict else 503,
                                          ErrorCode.PRECONDITION_FAILED if conflict else ErrorCode.DEPENDENCY_UNAVAILABLE,
                                          "Paper risk change unavailable", str(exc)) from exc
                if (not set(payload).intersection({"name", "archetype", "routedStrategies", "successRate"})
                        or cached is not None or risk_change.get("requestId") != risk_request_id):
                    # Risk-only requests need no second Persona write. Cached
                    # or superseded retries must not replay older name/trait
                    # edits while reconciling the latest Capital binding.
                    data = _project_persona_dto(raw, routed_strategies=routed)
                    project_risk_change(data, raw, caller_tenant)
                    return {"data": data, "meta": {"snapshot_at": snapshot_at}}
                # Capital owns the current request. Keep the legacy Persona
                # scalar as creation provenance; stale Persona writes cannot
                # change the latest intent. GET/PATCH project Capital below.
                base["risk"] = _project_persona_dto(raw, routed_strategies=routed).get("risk", "low")
            else:
                base["risk"] = _normalize_risk_level(payload["risk"])
        base["updatedAt"] = snapshot_at
        base["id"] = persona_id
        base["tenantId"] = caller_tenant
        existing_metadata = dict(raw.get("metadata") if isinstance(raw, dict) and isinstance(raw.get("metadata"), dict) else {})
        canonical_lifecycle = str(
            (raw or {}).get("lifecycle_state")
            or (raw or {}).get("state")
            or "draft"
        )
        update_metadata: Dict[str, Any] = {}
        if "successRate" in payload and payload.get("successRate") is not None:
            update_metadata["success_rate"] = float(payload["successRate"])
        elif "success_rate" in payload and payload.get("success_rate") is not None:
            update_metadata["success_rate"] = float(payload["success_rate"])
        update_metadata["openclaw_agent_reconcile"] = _openclaw_agent_reconcile_request(
            {
                "id": persona_id,
                "persona_id": persona_id,
                "name": str(base.get("name") or persona_id),
                "mandate": str(base.get("archetype") or existing_metadata.get("archetype") or "generalist"),
                "strategy_family": str(base.get("archetype") or existing_metadata.get("archetype") or "generalist"),
                "lifecycle_state": canonical_lifecycle,
                "metadata": {
                    **existing_metadata,
                    **update_metadata,
                    "owner": str(existing_metadata.get("owner") or identity.operator_id),
                    "archetype": str(base.get("archetype") or "generalist"),
                    "risk_level": str(base.get("risk") or "low"),
                },
            },
            reason="persona_updated",
        )
        updater = getattr(self._write_owner, "update_persona", None) if self._write_owner is not None else None
        if updater is None or not callable(updater):
            raise self._bff_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Persona write owner unavailable",
                "Cannot mutate persona: canonical write owner is not configured or unavailable",
                precondition_failed="persona_write_owner_unavailable",
                suggestion="Check persona registry service availability or configure write_owner.",
            )
        persona_record = updater(
            persona_id,
            name=str(base.get("name") or persona_id),
            actor_id=str(existing_metadata.get("owner") or identity.operator_id),
            updated_at=snapshot_at,
            archetype=str(base.get("archetype") or "generalist"),
            lifecycle_state=None,
            risk_level=str(base.get("risk") or "low"),
            metadata=update_metadata,
        )
        if persona_record is None:
            raise self._bff_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Persona update failed",
                f"Failed to persist update for persona {persona_id} in canonical write owner",
                precondition_failed="persona_update_persistence_failed",
            )
        routed = _routed_strategies_for_persona(persona_id)
        base = _project_persona_dto(
            persona_record,
            overlay={
                "routedStrategies": int(base.get("routedStrategies") or routed),
                "successRate": _project_recorded_success_rate(
                    payload.get("successRate")
                    if "successRate" in payload
                    else (
                        payload.get("success_rate")
                        if "success_rate" in payload
                        else base.get("successRate")
                    ),
                    (persona_record.get("metadata") or {}).get("success_rate")
                    if isinstance(persona_record, Mapping)
                    else None,
                ),
                "tenantId": caller_tenant,
            },
            routed_strategies=routed,
        )
        result = {"data": deepcopy(base), "meta": {"snapshot_at": snapshot_at}}
        project_risk_change(result["data"], persona_record, caller_tenant)
        _STRATEGY_PERSONA_BFF_IDEMPOTENCY[cache_key] = {
            "request_hash": request_hash,
            "result": deepcopy(result),
        }
        return result

    def ensure_paper_advisory_admission(self, persona_id: str, raw: Dict[str, Any]) -> Dict[str, Any]:
        """Owner-backed persona_opinion-only snapshot + explicit paper ceiling."""
        if self._write_owner is None or not hasattr(self._write_owner, "update_persona"):
            raise PersonaAdvisoryAdmissionError("persona_write_owner_unavailable")
        return PersonaAdvisoryAdmissionPort(persona_mutation_port=self._write_owner).ensure(
            persona_id, raw, generated_at=self._utc_now()
        )

    def persist_terminal_transition(
        self,
        persona_id: str,
        *,
        lifecycle_state: str,
        metadata: Dict[str, Any],
    ) -> bool:
        if self._write_owner is not None and hasattr(self._write_owner, "update_persona"):
            from .reconciliation import PersonaProvisioningReconciliationMutationPort

            mutation_port = PersonaProvisioningReconciliationMutationPort(
                persona_mutation_port=self._write_owner,
            )
            mutation_port.persist_terminal_transition(
                persona_id,
                lifecycle_state=lifecycle_state,
                metadata=metadata,
            )
            return True
        return False

    @request_read_scope()
    def _compose_quarterly_ranking_context(
        self,
        *,
        quarter: Optional[str],
        identity: Any,
        caller_tenant_id: str,
        snapshot_at: Optional[str] = None,
        trading_scope_only: bool = False,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self._utc_now()
        quarter_window = _pm12_quarter_window(quarter, snap)
        evidence_source_out: List[str] = []
        evidence_future = submit_owner_read(
            _PERSONA_FLEET_READ_EXECUTOR,
            lambda: _pm12_public_quarter_evidence_refs(
                identity,
                quarter_window,
                source_out=evidence_source_out,
            ),
        )
        try:
            if (
                trading_scope_only
                and _pm12_borrowed_league_rows is _DEFAULT_PM12_BORROWED_LEAGUE_ROWS
                and _pm12_persona_league_rows_shared is _DEFAULT_PM12_PERSONA_LEAGUE_ROWS_SHARED
                and _pm12_persona_league_rows is _DEFAULT_PM12_PERSONA_LEAGUE_ROWS
            ):
                rows = _pm12_borrowed_league_rows(tenant_id=caller_tenant_id, trading_scope_only=True)
                all_rows = rows
            else:
                all_rows = _pm12_borrowed_league_rows(tenant_id=caller_tenant_id)
                rows = _pm12_trading_scope_rows(all_rows)
            ranked_items = _pm12_quarterly_items_shared(rows, quarter_window=quarter_window)
        except Exception:
            evidence_future.cancel()
            if not evidence_future.cancelled():
                wait([evidence_future], timeout=2.0)
            raise
        (
            public_evidence_refs,
            canonical_evidence_refs,
            redacted_count,
            evidence_dataset_available,
        ) = evidence_future.result()
        ranked_items = _pm12_attach_ranking_evidence(
            ranked_items,
            public_evidence_refs,
            canonical_evidence_refs=canonical_evidence_refs,
        )
        ranked_items, ranking_snapshot_id = _pm12_attach_ranking_snapshot(
            ranked_items,
            surface="quarterly",
            period=quarter_window["quarter"],
        )
        return {
            "snap": snap,
            "quarter_window": quarter_window,
            "all_rows": all_rows,
            "rows": rows,
            "ranked_items": ranked_items,
            "public_evidence_refs": public_evidence_refs,
            "canonical_evidence_refs": canonical_evidence_refs,
            "redacted_count": redacted_count,
            "evidence_dataset_available": evidence_dataset_available,
            "evidence_dataset_source": evidence_source_out[0] if evidence_source_out else None,
            "ranking_snapshot_id": ranking_snapshot_id,
        }

    def get_promotion_reviews(
        self,
        *,
        identity: Any,
        quarter: Optional[str] = None,
        state: Optional[str] = None,
        archetype: Optional[str] = None,
        q: str = "",
        action_id: Optional[str] = None,
        status: Optional[str] = None,
        page_token: Optional[str] = None,
        page_size: int = 20,
        snapshot_at: Optional[str] = None,
        page_slice_fn: Optional[Callable[..., Any]] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self._utc_now()
        slice_fn = page_slice_fn or _page_slice
        reviews, quarter_window, redacted_count, evidence_dataset_available = _promotion_review_items(
            identity,
            snapshot_at=snap,
            quarter=quarter,
            state=state,
            archetype=archetype,
            q=q,
        )
        if action_id:
            clean_action = str(action_id or "").strip()
            if clean_action not in _PROMOTION_REVIEW_ACTION_IDS:
                raise self._bff_error(
                    422,
                    ErrorCode.VALIDATION_FAILED,
                    "action_id is not a promotion review action",
                    f"action_id must be one of {sorted(_PROMOTION_REVIEW_ACTION_IDS)}",
                    precondition_failed="action_id",
                )
            reviews = [item for item in reviews if item.get("action_id") == clean_action]
        if status:
            requested_statuses = {value.strip() for value in str(status).split(",") if value.strip()}
            reviews = [item for item in reviews if str(item.get("status") or "") in requested_statuses]

        total = len(reviews)
        page_items, next_page_token = slice_fn(reviews, page_token, page_size)
        surfaces = _promotion_review_surfaces(
            snapshot_at=snap,
            evidence_dataset_available=evidence_dataset_available,
        )
        summary = {
            "quarter": quarter_window["quarter"],
            "review_count": total,
            "returned_count": len(page_items),
            "pending_count": len([item for item in reviews if item.get("decision_status") == "pending"]),
            "decision_accepted_count": len([item for item in reviews if item.get("status") == "decision_accepted"]),
            "decision_rejected_count": len([item for item in reviews if item.get("status") == "decision_rejected"]),
            "live_capital_mutation_count": 0,
            "requires_human_gate_decision": True,
                "policy": "promotion_governance_human_gate_no_direct_live_capital",
        }
        return {
            "data": {
                "id": f"promotion-reviews-{quarter_window['quarter'].lower()}",
                "quarter": quarter_window["quarter"],
                "quarter_window": quarter_window,
                "items": page_items,
                "summary": summary,
            },
            "page_info": {
                "next_page_token": next_page_token,
                "total": total,
                "page_size": page_size,
            },
            "meta": {
                **self._snapshot_meta(snap),
                "surfaces": surfaces,
                "composition_sources": [
                    "GET /bff/management/quarterly-ranking/recommendations",
                    "GET /bff/management/human-inbox",
                    "GET /api/v1/operator/governance/approval-queue",
                ],
                "redacted_evidence_count": redacted_count,
                "requires_human_gate_decision": True,
                "live_capital_mutation": False,
                "direct_live_capital_mutation": False,
                        "policy": "promotion_governance_human_gate_no_direct_live_capital",
            },
        }

    def get_promotion_review_detail(
        self,
        *,
        identity: Any,
        review_id: str,
        quarter: Optional[str] = None,
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self._utc_now()
        review, quarter_window, redacted_count, evidence_dataset_available = _promotion_review_find(
            identity,
            review_id,
            snapshot_at=snap,
            quarter=quarter,
        )
        if review is None:
            raise self._bff_error(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                "Promotion review not found",
                f"Promotion review {review_id} does not exist",
                precondition_failed="review_id",
            )
        return {
            "data": review,
            "meta": {
                **self._snapshot_meta(snap),
                "quarter": quarter_window["quarter"],
                "surfaces": _promotion_review_surfaces(
                    snapshot_at=snap,
                    evidence_dataset_available=evidence_dataset_available,
                ),
                "redacted_evidence_count": redacted_count,
                "requires_human_gate_decision": True,
                "live_capital_mutation": False,
                "direct_live_capital_mutation": False,
                "policy": "promotion_governance_human_gate_no_direct_live_capital",
            },
        }

    def get_persona_league_movers(
        self,
        *,
        caller_tenant_id: str,
        state: Optional[str] = None,
        archetype: Optional[str] = None,
        q: str = "",
        direction: Optional[str] = None,
        limit: int = 20,
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self._utc_now()
        normalized_direction = _pm12_normalize_mover_direction(direction)
        rows = _pm12_persona_league_rows(state=state, archetype=archetype, q=q, tenant_id=caller_tenant_id)
        movers, summary = _pm12_persona_league_mover_items(
            rows,
            direction=normalized_direction,
            limit=limit,
        )
        source_surfaces = _pm12_persona_league_source_surfaces(snap)
        history_surface = _composed_surface_status(
            snapshot_at=snap,
            available=False,
            missing_message="Historical persona league baseline is unavailable; movers are current-snapshot entries.",
        )
        movers_surface = _aggregate_group_surface(
            "persona_league_movers",
            [*source_surfaces.values(), history_surface],
            snapshot_at=snap,
            unavailable_message="Persona league movers aggregate unavailable.",
            degraded_message="Persona league movers are degraded because one or more source surfaces are degraded.",
        )
        data = {
            "id": "management-persona-league-movers",
            "items": movers,
            "summary": summary,
            "policy": "read_only_governance_advisory",
        }
        return {
            "data": data,
            "page_info": {
                "next_page_token": None,
                "total": summary["mover_count"],
                "page_size": len(movers),
            },
            "meta": {
                "snapshot_at": snap,
                "surfaces": {
                    "persona_league_movers": movers_surface,
                    "persona_league_history": history_surface,
                    **source_surfaces,
                },
                "composition_sources": [
                    "GET /bff/management/persona-league",
                    "GET /bff/management/persona-league/rankings",
                    "GET /bff/management/persona-league/tiers",
                    "GET /bff/personas",
                    "GET /bff/v5/execution/persona-health",
                ],
                "policy": "read_only_governance_advisory",
                "baseline_status": "unavailable",
            },
        }

    def get_persona_league_tiers(
        self,
        *,
        caller_tenant_id: str,
        state: Optional[str] = None,
        archetype: Optional[str] = None,
        q: str = "",
        persona_id: Optional[str] = None,
        persona: Optional[str] = None,
        runtime_id: Optional[str] = None,
        runtime: Optional[str] = None,
        strategy_id: Optional[str] = None,
        strategy: Optional[str] = None,
        capital_pool_id: Optional[str] = None,
        pool: Optional[str] = None,
        sleeve_id: Optional[str] = None,
        sleeve: Optional[str] = None,
        artifact_id: Optional[str] = None,
        artifact: Optional[str] = None,
        broker_id: Optional[str] = None,
        broker: Optional[str] = None,
        stage: Optional[str] = None,
        period: Optional[str] = None,
        as_of: Optional[str] = None,
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self._utc_now()
        rows = _pm12_persona_league_rows(state=state, archetype=archetype, q=q, tenant_id=caller_tenant_id)

        base_items = [_pm12_persona_league_ranking_item(row) for row in rows]
        filtered_items = _filter_by_common_identifiers(
            base_items,
            persona_id=persona_id, persona=persona,
            runtime_id=runtime_id, runtime=runtime,
            strategy_id=strategy_id, strategy=strategy,
            capital_pool_id=capital_pool_id, pool=pool,
            sleeve_id=sleeve_id, sleeve=sleeve,
            artifact_id=artifact_id, artifact=artifact,
            broker_id=broker_id, broker=broker,
            stage=stage, period=period, as_of=as_of,
        )

        tiers, assignments, summary = _pm12_persona_league_tier_payload(
            rows,
            ranking_items=filtered_items,
        )
        source_surfaces = _pm12_persona_league_source_surfaces(snap)
        tiers_surface = _aggregate_group_surface(
            "persona_league_tiers",
            list(source_surfaces.values()),
            snapshot_at=snap,
            unavailable_message="Persona league tiers aggregate unavailable.",
            degraded_message="Persona league tiers are degraded because one or more source surfaces are degraded.",
        )
        return {
            "data": {
                "id": "management-persona-league-tiers",
                "items": tiers,
                "summary": summary,
                "related": {
                    "assignments": assignments,
                },
                "policy": "read_only_governance_advisory",
            },
            "page_info": {"next_page_token": None, "total": len(tiers), "page_size": len(tiers)},
            "meta": {
                "snapshot_at": snap,
                "surfaces": {
                    "persona_league_tiers": tiers_surface,
                    **source_surfaces,
                },
                "composition_sources": [
                    "GET /bff/management/persona-league",
                    "GET /bff/management/persona-league/rankings",
                    "GET /bff/personas",
                    "GET /bff/v5/execution/persona-health",
                ],
                "policy": "read_only_governance_advisory",
            },
        }

    def get_persona_league_heatmap(
        self,
        *,
        caller_tenant_id: str,
        state: Optional[str] = None,
        archetype: Optional[str] = None,
        q: str = "",
        bucket: str = "day",
        bucket_count: int = 7,
        limit: int = 50,
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self._utc_now()
        rows = _pm12_persona_league_rows(state=state, archetype=archetype, q=q, tenant_id=caller_tenant_id)[:limit]
        bucket_key, buckets = _pm12_heatmap_buckets(
            snap,
            bucket=bucket,
            bucket_count=bucket_count,
        )
        heatmap_rows, _, summary = _pm12_persona_league_heatmap_rows(rows, buckets)
        summary = {
            **summary,
            "bucket": bucket_key,
            "returned_persona_count": len(heatmap_rows),
        }
        source_surfaces = _pm12_persona_league_source_surfaces(snap)
        heatmap_surface = _aggregate_group_surface(
            "persona_league_heatmap",
            list(source_surfaces.values()),
            snapshot_at=snap,
            unavailable_message="Persona league heatmap aggregate unavailable.",
            degraded_message="Persona league heatmap is degraded because one or more source surfaces are degraded.",
        )
        data = {
            "id": "persona-league-heatmap",
            "heatmap_id": "persona-league-heatmap",
            "bucket": bucket_key,
            "items": heatmap_rows,
            "buckets": buckets,
            "summary": summary,
            "formula_version": _PM12_LEAGUE_FORMULA_VERSION,
            "basis": "persona_x_time_bucket_composite_score",
        }
        return {
            "data": data,
            "page_info": {
                "next_page_token": None,
                "total": len(heatmap_rows),
                "page_size": len(heatmap_rows),
            },
            "meta": {
                "snapshot_at": snap,
                "surfaces": {
                    "persona_league_heatmap": heatmap_surface,
                    **source_surfaces,
                },
                "composition_sources": [
                    "GET /bff/management/persona-league",
                    "GET /bff/management/persona-league/rankings",
                    "GET /bff/personas",
                    "GET /bff/v5/execution/persona-health",
                ],
                "policy": "read_only_governance_advisory",
            },
        }

    def get_quarterly_ranking_recommendations(
        self,
        *,
        quarter: Optional[str] = None,
        identity: Any,
        caller_tenant_id: str,
        state: Optional[str] = None,
        archetype: Optional[str] = None,
        q: str = "",
        page_token: Optional[str] = None,
        page_size: int = 20,
        persona_id: Optional[str] = None,
        persona: Optional[str] = None,
        runtime_id: Optional[str] = None,
        runtime: Optional[str] = None,
        strategy_id: Optional[str] = None,
        strategy: Optional[str] = None,
        capital_pool_id: Optional[str] = None,
        pool: Optional[str] = None,
        sleeve_id: Optional[str] = None,
        sleeve: Optional[str] = None,
        artifact_id: Optional[str] = None,
        artifact: Optional[str] = None,
        broker_id: Optional[str] = None,
        broker: Optional[str] = None,
        stage: Optional[str] = None,
        period: Optional[str] = None,
        as_of: Optional[str] = None,
        snapshot_at: Optional[str] = None,
        page_slice_fn: Optional[Callable[..., Any]] = None,
    ) -> Dict[str, Any]:
        token = _current_persona_service.set(self)
        try:
            slice_fn = page_slice_fn or _page_slice
            ctx = self._compose_quarterly_ranking_context(
                quarter=quarter,
                identity=identity,
                caller_tenant_id=caller_tenant_id,
                snapshot_at=snapshot_at,
                trading_scope_only=True,
            )
            snap = ctx["snap"]
            ranked_items = ctx["ranked_items"]
            rows = ctx["rows"]
            public_evidence_refs = ctx["public_evidence_refs"]
            quarter_window = ctx["quarter_window"]
            redacted_count = ctx["redacted_count"]
            evidence_dataset_available = ctx["evidence_dataset_available"]
            ranking_snapshot_id = ctx["ranking_snapshot_id"]

            recommendations = _pm12_quarterly_recommendations(
                ranked_items,
                quarter_window=quarter_window,
                evidence_refs=public_evidence_refs,
                tenant_id=caller_tenant_id,
            )

            enriched_recs = _pm12_filter_persona_items(
                recommendations,
                state=state,
                archetype=archetype,
                q=q,
            )
            filtered_recs = _filter_by_common_identifiers(
                enriched_recs,
                persona_id=persona_id, persona=persona,
                runtime_id=runtime_id, runtime=runtime,
                strategy_id=strategy_id, strategy=strategy,
                capital_pool_id=capital_pool_id, pool=pool,
                sleeve_id=sleeve_id, sleeve=sleeve,
                artifact_id=artifact_id, artifact=artifact,
                broker_id=broker_id, broker=broker,
                stage=stage, period=period, as_of=as_of,
            )
            total = len(filtered_recs)
            page_items, next_page_token = slice_fn(filtered_recs, page_token, page_size)

            formula = _pm12_quarter_formula_payload()
            action_counts = {
                action_id: len([item for item in filtered_recs if item.get("action_id") == action_id])
                for action_id in _PM12_QUARTERLY_RECOMMENDATION_ACTION_ORDER
            }
            filtered_persona_ids = {
                str(item.get("persona_id") or "")
                for item in filtered_recs
                if str(item.get("persona_id") or "")
            }
            top_item = next(
                (
                    item
                    for item in ranked_items
                    if str(item.get("persona_id") or "") in filtered_persona_ids
                ),
                None,
            )
            summary = {
                "quarter": quarter_window["quarter"],
                "formula_version": formula["formula_version"],
                "persona_count": len(rows),
                "ranked_count": sum(1 for item in ranked_items if item.get("rank") is not None),
                "recommendation_count": total,
                "returned_count": len(page_items),
                "top_persona_id": (top_item or {}).get("persona_id") if isinstance(top_item, dict) else None,
                "human_gate_decision_count": total,
                "live_capital_mutation_count": 0,
                "evidence_ref_count": len(public_evidence_refs),
                "redacted_evidence_count": redacted_count,
                "by_action": action_counts,
                "allowed_actions": list(_PM12_QUARTERLY_RECOMMENDATION_ACTION_ORDER),
                "basis": formula["basis"],
                "policy": "read_only_governance_advisory",
                "ranking_snapshot_id": ranking_snapshot_id,
            }

            source_surfaces = _pm12_persona_league_source_surfaces(snap, read_store=self._read_store)
            formula_surface = _composed_surface_status(snapshot_at=snap, available=True)
            evidence_surface = _dataset_surface_status(
                "evidence_refs",
                read_store=self._read_store,
                snapshot_at=snap,
                has_data=evidence_dataset_available,
                missing_message="Evidence reference read surface is unavailable.",
                service_surface_rules=True,
            )
            knowledge_surface = _dataset_surface_status(
                "knowledge_evidence",
                read_store=self._read_store,
                snapshot_at=snap,
                has_data=evidence_dataset_available,
                missing_message="Knowledge evidence read surface is unavailable.",
                service_surface_rules=True,
            )
            approval_queue_surface = _dataset_surface_status("approval_queue_items", read_store=self._read_store, snapshot_at=snap, service_surface_rules=True)
            human_gate_surface = _dataset_surface_status("approval_decisions", read_store=self._read_store, snapshot_at=snap, service_surface_rules=True)
            human_inbox_surface = _composed_surface_status(
                snapshot_at=snap,
                available=(
                    approval_queue_surface.get("status") != "unavailable"
                    or human_gate_surface.get("status") != "unavailable"
                ),
                missing_message="Human Inbox and HumanGateDecision read surfaces are unavailable.",
            )
            quarterly_surface = _aggregate_group_surface(
                "quarterly_ranking",
                [*source_surfaces.values(), formula_surface, evidence_surface, knowledge_surface],
                snapshot_at=snap,
                unavailable_message="Quarterly ranking aggregate unavailable.",
                degraded_message="Quarterly ranking is degraded because one or more source surfaces are degraded.",
            )
            recommendations_surface = _aggregate_group_surface(
                "quarterly_ranking_recommendations",
                [
                    quarterly_surface,
                    formula_surface,
                    evidence_surface,
                    knowledge_surface,
                    approval_queue_surface,
                    human_gate_surface,
                    human_inbox_surface,
                ],
                snapshot_at=snap,
                unavailable_message="Quarterly ranking recommendations aggregate unavailable.",
                degraded_message="Quarterly ranking recommendations are degraded because one or more governance source surfaces are degraded.",
            )
            governance_destinations = ["human_inbox", "governance_queue", "human_gate_decision"]
            data = {
                "id": f"pm12-quarterly-ranking-recommendations-{quarter_window['quarter'].lower()}",
                "ranking_snapshot_id": ranking_snapshot_id,
                "quarter": quarter_window["quarter"],
                "quarter_window": quarter_window,
                "formula": formula,
                "items": page_items,
                "evidence_refs": public_evidence_refs,
                "summary": summary,
                "policy": "read_only_governance_advisory",
                "governance_destinations": governance_destinations,
                "allowed_actions": list(_PM12_QUARTERLY_RECOMMENDATION_ACTION_ORDER),
            }
            return {
                "data": data,
                "page_info": {
                    "next_page_token": next_page_token,
                    "total": total,
                    "page_size": page_size,
                },
                "meta": {
                    **self._snapshot_meta(snap),
                    "ranking_snapshot_id": ranking_snapshot_id,
                    "surfaces": {
                        "quarterly_ranking_recommendations": recommendations_surface,
                        "quarterly_ranking": quarterly_surface,
                        "formula": formula_surface,
                        "evidence_refs": evidence_surface,
                        "knowledge_evidence": knowledge_surface,
                        "human_inbox": human_inbox_surface,
                        "governance_queue": approval_queue_surface,
                        "human_gate_decision": human_gate_surface,
                        **source_surfaces,
                    },
                    "composition_sources": [
                        "GET /bff/management/quarterly-ranking",
                        "GET /bff/management/persona-league",
                        "GET /bff/management/persona-league/rankings",
                        "GET /bff/management/persona-league/tiers",
                        "GET /api/v1/knowledge/evidence",
                        "GET /bff/management/human-inbox",
                        "GET /api/v1/operator/governance/approval-queue",
                    ],
                    "policy": "read_only_governance_advisory",
                    "governance_destinations": governance_destinations,
                    "redacted_evidence_count": redacted_count,
                    "live_capital_mutation": False,
                },
            }
        finally:
            _current_persona_service.reset(token)

    @request_read_scope()
    def get_quarterly_countdown(self, *, quarter: Optional[str], caller_tenant_id: str) -> Dict[str, Any]:
        """Count the trading cohort using canonical directory and production eligibility."""
        token = _current_persona_service.set(self)
        try:
            snap = self._utc_now()
            window = _pm12_quarter_window(quarter, snap)
            rows = _pm12_persona_league_rows_impl(
                tenant_id=caller_tenant_id, trading_scope_only=True, canonical_directory_only=True,
                reuse_request_read=True, include_route_policy=False, include_health=False,
                include_allowed_actions=False, routed_strategy_counts={},
            )
            ranked = _pm12_quarterly_ranking_items(rows, quarter_window=window)
            items = [{"persona_id": it["persona_id"], "quarter": it["quarter"],
                      "eligible": it["eligible"]} for it in ranked]
            eligible = sum(it["eligible"] is True for it in items)
            return {"data": {"view": "countdown", "quarter": window["quarter"],
                             "formula_version": _PM12_LEAGUE_FORMULA_VERSION,
                             "eligible_count": eligible, "disqualified_count": len(items) - eligible,
                             "total_count": len(items), "items": items},
                    "meta": {**self._snapshot_meta(snap), "view": "countdown"}}
        finally:
            _current_persona_service.reset(token)

    @read_model_snapshot
    def get_quarterly_ranking(
        self,
        *,
        quarter: Optional[str],
        identity: Any,
        caller_tenant_id: str,
        state: Optional[str] = None,
        archetype: Optional[str] = None,
        q: str = "",
        page_token: Optional[str] = None,
        page_size: int = 20,
        persona_id: Optional[str] = None,
        persona: Optional[str] = None,
        runtime_id: Optional[str] = None,
        runtime: Optional[str] = None,
        strategy_id: Optional[str] = None,
        strategy: Optional[str] = None,
        capital_pool_id: Optional[str] = None,
        pool: Optional[str] = None,
        sleeve_id: Optional[str] = None,
        sleeve: Optional[str] = None,
        artifact_id: Optional[str] = None,
        artifact: Optional[str] = None,
        broker_id: Optional[str] = None,
        broker: Optional[str] = None,
        stage: Optional[str] = None,
        period: Optional[str] = None,
        as_of: Optional[str] = None,
        snapshot_at: Optional[str] = None,
        page_slice_fn: Optional[Callable[..., Any]] = None,
    ) -> Dict[str, Any]:
        token = _current_persona_service.set(self)
        try:
            slice_fn = page_slice_fn or _page_slice
            ctx = self._compose_quarterly_ranking_context(
                quarter=quarter,
                identity=identity,
                caller_tenant_id=caller_tenant_id,
                snapshot_at=snapshot_at,
                trading_scope_only=True,
            )
            snapshot_at = ctx["snap"]
            ranked_items = ctx["ranked_items"]
            quarter_window = ctx["quarter_window"]
            rows = ctx["rows"]
            ranking_snapshot_id = ctx["ranking_snapshot_id"]
            public_evidence_refs = ctx["public_evidence_refs"]
            redacted_count = ctx["redacted_count"]
            evidence_dataset_available = ctx["evidence_dataset_available"]

            # Apply common filters after the immutable full-universe snapshot is built.
            enriched_items = _pm12_filter_persona_items(
                ranked_items,
                state=state,
                archetype=archetype,
                q=q,
            )
            filtered_items = _filter_by_common_identifiers(
                enriched_items,
                persona_id=persona_id, persona=persona,
                runtime_id=runtime_id, runtime=runtime,
                strategy_id=strategy_id, strategy=strategy,
                capital_pool_id=capital_pool_id, pool=pool,
                sleeve_id=sleeve_id, sleeve=sleeve,
                artifact_id=artifact_id, artifact=artifact,
                broker_id=broker_id, broker=broker,
                stage=stage, period=period, as_of=as_of,
            )
            total = len(filtered_items)
            page_items, next_page_token = slice_fn(filtered_items, page_token, page_size)

            formula = _pm12_quarter_formula_payload()
            source_surfaces = _pm12_persona_league_source_surfaces(snapshot_at, read_store=self._read_store)
            formula_surface = _composed_surface_status(snapshot_at=snapshot_at, available=True)
            evidence_dataset_source = ctx.get("evidence_dataset_source")
            evidence_surface = self._dataset_surface_status(
                "evidence_refs",
                read_store=self._read_store,
                snapshot_at=snapshot_at,
                has_data=evidence_dataset_available,
                source=evidence_dataset_source,
                missing_message="Evidence reference read surface is unavailable.",
            )
            knowledge_surface = self._dataset_surface_status(
                "knowledge_evidence",
                read_store=self._read_store,
                snapshot_at=snapshot_at,
                has_data=evidence_dataset_available,
                source=evidence_dataset_source,
                missing_message="Knowledge evidence read surface is unavailable.",
            )
            quarterly_surface = _aggregate_group_surface(
                "quarterly_ranking",
                [*source_surfaces.values(), formula_surface, evidence_surface, knowledge_surface],
                snapshot_at=snapshot_at,
                unavailable_message="Quarterly ranking aggregate unavailable.",
                degraded_message="Quarterly ranking is degraded because one or more source surfaces are degraded.",
            )
            quarterly_surfaces = {
                name: _performance_ranking_source_surface(surface, snapshot_at=snapshot_at)
                for name, surface in {
                    "quarterly_ranking": quarterly_surface,
                    "formula": formula_surface,
                    "evidence_refs": evidence_surface,
                    "knowledge_evidence": knowledge_surface,
                    **source_surfaces,
                }.items()
            }
            carried_rank_items = [item for item in filtered_items if item.get("rank") is not None]
            top_item = next((item for item in carried_rank_items if item.get("rank") == 1), None)
            summary = {
                "quarter": quarter_window["quarter"],
                "formula_version": formula["formula_version"],
                "persona_count": total,
                "ranking_universe_count": len(rows),
                "ranked_count": len(carried_rank_items),
                "returned_count": len(page_items),
                "top_persona_id": (top_item or {}).get("persona_id") if isinstance(top_item, dict) else None,
                "evidence_ref_count": len(public_evidence_refs),
                "redacted_evidence_count": redacted_count,
                "basis": formula["basis"],
                "ranking_snapshot_id": ranking_snapshot_id,
            }
            data = {
                "id": f"pm12-quarterly-ranking-{quarter_window['quarter'].lower()}",
                "ranking_snapshot_id": ranking_snapshot_id,
                "quarter": quarter_window["quarter"],
                "quarter_window": quarter_window,
                "formula": formula,
                "items": page_items,
                "evidence_refs": public_evidence_refs,
                "summary": summary,
            }
            return {
                "data": data,
                "page_info": {
                    "next_page_token": next_page_token,
                    "total": total,
                    "page_size": page_size,
                },
                "meta": {
                    **self._snapshot_meta(snapshot_at),
                    "ranking_snapshot_id": ranking_snapshot_id,
                    "surfaces": quarterly_surfaces,
                    "composition_sources": [
                        "GET /bff/management/persona-league",
                        "GET /bff/management/persona-league/rankings",
                        "GET /bff/management/persona-league/tiers",
                        "GET /api/v1/knowledge/evidence",
                    ],
                    "policy": "read_only_governance_advisory",
                    "redacted_evidence_count": redacted_count,
                },
            }
        finally:
            _current_persona_service.reset(token)

    def get_quarterly_ranking_drilldown(
        self,
        *,
        quarter: Optional[str],
        identity: Any,
        caller_tenant_id: str,
        resolved_persona_id: str,
        correlation_id: str,
        state: Optional[str] = None,
        archetype: Optional[str] = None,
        q: str = "",
        persona: Optional[str] = None,
        runtime_id: Optional[str] = None,
        runtime: Optional[str] = None,
        strategy_id: Optional[str] = None,
        strategy: Optional[str] = None,
        capital_pool_id: Optional[str] = None,
        pool: Optional[str] = None,
        sleeve_id: Optional[str] = None,
        sleeve: Optional[str] = None,
        artifact_id: Optional[str] = None,
        artifact: Optional[str] = None,
        broker_id: Optional[str] = None,
        broker: Optional[str] = None,
        stage: Optional[str] = None,
        period: Optional[str] = None,
        as_of: Optional[str] = None,
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        token = _current_persona_service.set(self)
        try:
            ctx = self._compose_quarterly_ranking_context(
                quarter=quarter,
                identity=identity,
                caller_tenant_id=caller_tenant_id,
                snapshot_at=snapshot_at,
            )
            snapshot_at = ctx["snap"]
            quarter_window = ctx["quarter_window"]
            rows = ctx["rows"]
            ranked_items = ctx["ranked_items"]
            ranking_snapshot_id = ctx["ranking_snapshot_id"]
            redacted_count = ctx["redacted_count"]
            evidence_dataset_available = ctx["evidence_dataset_available"]

            ranking_item = _pm12_quarterly_find_persona_item(ranked_items, resolved_persona_id)
            if ranking_item is None:
                matched_raw = _pm12_quarterly_find_persona_item(ctx.get("all_rows") or [], resolved_persona_id)
                if matched_raw is not None:
                    single_items = _pm12_quarterly_ranking_items(
                        [matched_raw],
                        quarter_window=quarter_window,
                    )
                    single_items = _pm12_attach_ranking_evidence(
                        single_items,
                        ctx.get("public_evidence_refs") or [],
                        canonical_evidence_refs=ctx.get("canonical_evidence_refs"),
                    )
                    if single_items:
                        ranking_item = dict(single_items[0])
                        ranking_item["rank"] = None
                        ranking_item["ranking_snapshot_id"] = ranking_snapshot_id
            if ranking_item is None:
                raise self._bff_error(
                    404,
                    ErrorCode.RESOURCE_NOT_FOUND,
                    "Quarterly ranking persona not found",
                    f"Persona {resolved_persona_id} is not present in the requested quarterly ranking.",
                    precondition_failed="personaId",
                    correlation_id=correlation_id,
                )

            legacy_filtered_results = _pm12_filter_persona_items(
                [ranking_item],
                state=state,
                archetype=archetype,
                q=q,
            )
            filtered_results = _filter_by_common_identifiers(
                legacy_filtered_results,
                persona_id=resolved_persona_id, persona=persona,
                runtime_id=runtime_id, runtime=runtime,
                strategy_id=strategy_id, strategy=strategy,
                capital_pool_id=capital_pool_id, pool=pool,
                sleeve_id=sleeve_id, sleeve=sleeve,
                artifact_id=artifact_id, artifact=artifact,
                broker_id=broker_id, broker=broker,
                stage=stage, period=period, as_of=as_of,
            )
            if not filtered_results:
                raise self._bff_error(
                    404,
                    ErrorCode.RESOURCE_NOT_FOUND,
                    "Quarterly ranking persona not found matching filter criteria",
                    f"Persona {resolved_persona_id} does not match the requested filter criteria.",
                    precondition_failed="personaId",
                    correlation_id=correlation_id,
                )

            ranking_item = filtered_results[0]
            row = _pm12_quarterly_find_persona_row(rows, resolved_persona_id)
            if row is not None and isinstance(row, dict):
                row = dict(row)
                if "route_policy_summary" not in row:
                    row["route_policy_summary"] = _pm12_persona_route_summary(resolved_persona_id)
                if "health_summary" not in row:
                    raw_persona = self.get_persona(resolved_persona_id) or {"persona_id": resolved_persona_id}
                    row["health_summary"] = _pm12_persona_health_summary(
                        raw_persona,
                        row.get("session_summary") or {},
                        row.get("capability_summary") or {},
                    )
            item_evidence_refs = list(ranking_item.get("evidence_refs") or [])
            drilldown = _pm12_quarterly_drilldown_payload(
                item=ranking_item,
                row=row,
                quarter_window=quarter_window,
                ranked_count=sum(1 for item in ranked_items if item.get("rank") is not None),
                evidence_refs=item_evidence_refs,
            )

            source_surfaces = _pm12_persona_league_source_surfaces(snapshot_at, read_store=self._read_store)
            formula_surface = _composed_surface_status(snapshot_at=snapshot_at, available=True)
            evidence_dataset_source = ctx.get("evidence_dataset_source")
            evidence_surface = self._dataset_surface_status(
                "evidence_refs",
                read_store=self._read_store,
                snapshot_at=snapshot_at,
                has_data=evidence_dataset_available,
                source=evidence_dataset_source,
                missing_message="Evidence reference read surface is unavailable.",
            )
            knowledge_surface = self._dataset_surface_status(
                "knowledge_evidence",
                read_store=self._read_store,
                snapshot_at=snapshot_at,
                has_data=evidence_dataset_available,
                source=evidence_dataset_source,
                missing_message="Knowledge evidence read surface is unavailable.",
            )
            quarterly_surface = _aggregate_group_surface(
                "quarterly_ranking",
                [*source_surfaces.values(), formula_surface, evidence_surface, knowledge_surface],
                snapshot_at=snapshot_at,
                unavailable_message="Quarterly ranking aggregate unavailable.",
                degraded_message="Quarterly ranking is degraded because one or more source surfaces are degraded.",
            )
            drilldown_surface = _aggregate_group_surface(
                "quarterly_ranking_drilldown",
                [quarterly_surface, formula_surface, evidence_surface, knowledge_surface, *source_surfaces.values()],
                snapshot_at=snapshot_at,
                unavailable_message="Quarterly ranking drilldown aggregate unavailable.",
                degraded_message="Quarterly ranking drilldown is degraded because one or more source surfaces are degraded.",
            )
            summary = dict(drilldown["summary"])
            summary["redacted_evidence_count"] = redacted_count

            return {
                "data": drilldown,
                "item": ranking_item,
                "ranking_item": ranking_item,
                "contributions": drilldown["contributions"],
                "contribution_breakdown": drilldown["contribution_breakdown"],
                "source_breakdown": drilldown["source_breakdown"],
                "formula": drilldown["formula"],
                "quarter_window": quarter_window,
                "evidence_refs": item_evidence_refs,
                "summary": summary,
                "meta": {
                    **self._snapshot_meta(snapshot_at),
                    "ranking_snapshot_id": ranking_snapshot_id,
                    "correlation_id": correlation_id,
                    "surfaces": {
                        "quarterly_ranking_drilldown": drilldown_surface,
                        "quarterly_ranking": quarterly_surface,
                        "formula": formula_surface,
                        "evidence_refs": evidence_surface,
                        "knowledge_evidence": knowledge_surface,
                        **source_surfaces,
                    },
                    "composition_sources": [
                        "GET /bff/management/quarterly-ranking",
                        "GET /bff/management/quarterly-ranking/drilldown",
                        "GET /api/v1/knowledge/evidence",
                    ],
                    "policy": "read_only_governance_advisory",
                },
            }
        finally:
            _current_persona_service.reset(token)

    @request_read_scope()
    @read_model_snapshot
    def get_persona_league(
        self,
        *,
        caller_tenant_id: str,
        state: Optional[str] = None,
        archetype: Optional[str] = None,
        q: str = "",
        page_token: Optional[str] = None,
        page_size: int = 20,
        snapshot_at: Optional[str] = None,
        page_slice_fn: Optional[Callable[..., Any]] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self._utc_now()
        slice_fn = page_slice_fn or _page_slice
        all_rows = _pm12_borrowed_league_rows(tenant_id=caller_tenant_id)
        trading_rows = _pm12_trading_scope_rows(all_rows)
        _, ranking_basis, ranking_snapshot_id, ranking_by_persona = _pm12_rolling_projection(trading_rows)
        rows = (
            _pm12_filter_persona_items(all_rows, state=state, archetype=archetype, q=q)
            if state or archetype or q.strip() else sorted(
                all_rows,
                key=lambda r: (
                    0 if r.get("trading_scope_admitted") else (1 if r.get("state") != "retired" else 2),
                    str(r.get("name") or r.get("id") or ""),
                ),
            )
        )
        total = len(rows)
        page_items, next_page_token = slice_fn(rows, page_token, page_size)
        _non_trading_defaults = {
            "eligible": False,
            "exclusion_reason": "Outside trading scope",
            "exclusion_reasons": ["Outside trading scope"],
            "exclusion_codes": ["outside_trading_scope"],
            "evidence_coverage": 0.0,
            "evidence_refs": [],
            "source_confidence": "unavailable",
            "ranking_snapshot_id": ranking_snapshot_id,
        }
        page_items = [
            {**row, **{
                field: (
                    ranking_by_persona[str(row.get("persona_id") or "")].get(field)
                    if str(row.get("persona_id") or "") in ranking_by_persona
                    else _non_trading_defaults[field]
                )
                for field in (
                    "eligible", "exclusion_reason", "exclusion_reasons", "exclusion_codes",
                    "evidence_coverage", "evidence_refs", "source_confidence", "ranking_snapshot_id",
                )
            }} for row in page_items
        ]
        import contextvars as _cv

        def _allowed_for(pid_: str) -> Any:
            return _get_active_read_store().get_persona_allowed_actions(pid_)

        _allowed_futures: Dict[int, Any] = {}
        _allowed_pool = None
        _to_fetch = [
            (idx, str(it.get("persona_id") or it.get("id") or ""))
            for idx, it in enumerate(page_items)
            if it.get("state") != "retired"
        ]
        if len(_to_fetch) > 1:
            _allowed_pool = ThreadPoolExecutor(
                max_workers=min(8, len(_to_fetch)), thread_name_prefix="bff-league-allowed"
            )
            for idx, pid_ in _to_fetch:
                _allowed_futures[idx] = _allowed_pool.submit(_cv.copy_context().run, _allowed_for, pid_)
        try:
            for idx, item in enumerate(page_items):
                pid, is_ret = str(item.get("persona_id") or item.get("id") or ""), item.get("state") == "retired"
                item["route_policy_summary"] = _pm12_persona_route_summary(pid, policy={} if is_ret else None)
                item["health_summary"] = _pm12_persona_health_summary({"lifecycle_state": item.get("owner_lifecycle_state") or item.get("state")}, item.get("session_summary") or {}, item.get("capability_summary") or {})
                fut = _allowed_futures.get(idx)
                if is_ret:
                    allowed = {}
                elif fut is not None:
                    allowed = fut.result() or {}
                else:
                    allowed = _allowed_for(pid) or {}
                enabled = sorted(str(k) for k, v in allowed.items() if v)
                item["allowed_action_summary"] = {"count": len(allowed), "enabled_count": len(enabled), "enabled_actions": enabled}
        finally:
            if _allowed_pool is not None:
                _allowed_pool.shutdown(wait=False, cancel_futures=True)
        summary = {
            "persona_count": total,
            "returned_count": len(page_items),
            "ranking_snapshot_id": ranking_snapshot_id,
        }
        persona_surface = self._dataset_surface_status("personas", snapshot_at=snap)
        surfaces = {
            "persona_league": _composed_surface_status(snapshot_at=snap),
            "personas": persona_surface,
            "route_policies": _composed_surface_status(snapshot_at=snap),
            "capability_snapshots": self._dataset_surface_status("capability_snapshots", snapshot_at=snap),
            "persona_bindings": self._dataset_surface_status("persona_bindings", snapshot_at=snap),
            "persona_sessions": self._dataset_surface_status("sessions", snapshot_at=snap),
            "teaching_sessions": self._dataset_surface_status("teaching_sessions", snapshot_at=snap),
            "persona_memory": _composed_surface_status(snapshot_at=snap),
            "persona_health": dict(persona_surface),
        }
        return {
            "data": {
                "id": "management-persona-league",
                "ranking_snapshot_id": ranking_snapshot_id,
                "items": page_items,
                "summary": summary,
            },
            "page_info": {"next_page_token": next_page_token, "total": total},
            "meta": {
                "snapshot_at": snap,
                "ranking_snapshot_id": ranking_snapshot_id,
                "total": total,
                "surfaces": surfaces,
                "composition_sources": [
                    "GET /bff/personas",
                    "GET /bff/personas/{id}/route-policy",
                    "GET /bff/personas/{id}/capabilities",
                    "GET /bff/personas/{id}/activity",
                    "GET /bff/personas/{id}/evaluations",
                    "GET /bff/personas/{id}/memory",
                    "GET /bff/v5/execution/persona-health",
                ],
            },
        }

    @read_model_snapshot
    def get_persona_league_rankings(
        self,
        *,
        caller_tenant_id: str,
        state: Optional[str] = None,
        archetype: Optional[str] = None,
        q: str = "",
        criteria: Optional[str] = None,
        limit: int = 20,
        persona_id: Optional[str] = None,
        persona: Optional[str] = None,
        runtime_id: Optional[str] = None,
        runtime: Optional[str] = None,
        strategy_id: Optional[str] = None,
        strategy: Optional[str] = None,
        capital_pool_id: Optional[str] = None,
        pool: Optional[str] = None,
        sleeve_id: Optional[str] = None,
        sleeve: Optional[str] = None,
        artifact_id: Optional[str] = None,
        artifact: Optional[str] = None,
        broker_id: Optional[str] = None,
        broker: Optional[str] = None,
        stage: Optional[str] = None,
        period: Optional[str] = None,
        as_of: Optional[str] = None,
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self._utc_now()
        # Ranking blocks never read the per-persona route-policy / health /
        # allowed-actions summaries; skipping them removes 2-3 store reads per
        # persona from this read path without changing any ranking field.
        all_rows = _pm12_borrowed_league_rows(tenant_id=caller_tenant_id)
        rows = _pm12_trading_scope_rows(all_rows)

        # Pre-enrich and filter the trading-scope league rows represented as ranking items
        base_items, ranking_snapshot_id = _pm12_rolling_basis(rows)
        enriched_items = _pm12_filter_persona_items(
            base_items,
            state=state,
            archetype=archetype,
            q=q,
        )
        filtered_items = _filter_by_common_identifiers(
            enriched_items,
            persona_id=persona_id, persona=persona,
            runtime_id=runtime_id, runtime=runtime,
            strategy_id=strategy_id, strategy=strategy,
            capital_pool_id=capital_pool_id, pool=pool,
            sleeve_id=sleeve_id, sleeve=sleeve,
            artifact_id=artifact_id, artifact=artifact,
            broker_id=broker_id, broker=broker,
            stage=stage, period=period, as_of=as_of,
        )

        blocks = _pm12_persona_league_rankings(
            rows,
            criteria=criteria,
            limit=limit,
            base_items=filtered_items,
        )
        for block in blocks:
            block["ranking_snapshot_id"] = ranking_snapshot_id
        source_surfaces = _pm12_persona_league_source_surfaces(snap)
        rankings_surface = _aggregate_group_surface(
            "persona_league_rankings",
            list(source_surfaces.values()),
            snapshot_at=snap,
            unavailable_message="Persona league rankings aggregate unavailable.",
            degraded_message="Persona league rankings are degraded because one or more source surfaces are degraded.",
        )
        top_item = (blocks[0].get("items") or [None])[0] if blocks else None
        summary = {
            "persona_count": len(filtered_items),
            "criteria": [block["criteria"] for block in blocks],
            "top_persona_id": (top_item or {}).get("persona_id") if isinstance(top_item, dict) else None,
            "ranking_snapshot_id": ranking_snapshot_id,
        }
        return {
            "data": {
                "id": "management-persona-league-rankings",
                "ranking_snapshot_id": ranking_snapshot_id,
                "items": blocks,
                "summary": summary,
            },
            "page_info": {"next_page_token": None, "total": len(blocks), "page_size": len(blocks)},
            "meta": {
                "snapshot_at": snap,
                "ranking_snapshot_id": ranking_snapshot_id,
                "surfaces": {
                    name: _performance_ranking_source_surface(surface, snapshot_at=snap)
                    for name, surface in {
                        "persona_league_rankings": rankings_surface,
                        **source_surfaces,
                    }.items()
                },
                "composition_sources": [
                    "GET /bff/management/persona-league",
                    "GET /bff/management/persona-league/tiers",
                    "GET /bff/personas",
                    "GET /bff/v5/execution/persona-health",
                ],
            },
        }




