from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import inspect
import os
import re
import uuid
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Tuple

from fastapi import APIRouter, Body, Header, HTTPException, Query, status

from services.control_plane.bff.core.owner_reads import ReadSnapshots, selected_tenant

try:
    from services.source_ingestion.connector_definitions import calculate_source_allowed_actions
except ImportError:  # pragma: no cover
    try:
        from connector_definitions import calculate_source_allowed_actions  # type: ignore[no-redef]
    except ImportError:  # pragma: no cover
        def calculate_source_allowed_actions(*args: Any, **kwargs: Any) -> Dict[str, Any]:  # type: ignore[misc]
            raise RuntimeError("Source action policy is unavailable")

from services.control_plane.bff.research import discovery_projection
from services.control_plane.bff.source_management_client import SourceManagementClient, SourceManagementClientError
from services.source_ingestion.source_management_models import assert_no_raw_secrets
from .contracts import (
    ActionCommandRequest,
    ChangeScheduleRequest,
    CreateDataSourceRequest,
    DataSourceCatalogEnvelope,
    DataSourceDetailEnvelope,
    DataSourceReceiptsEnvelope,
    DataSourceRunsEnvelope,
    DataSourcesEnvelope,
    ReplaceDataSourceRequest,
    RetireDataSourceRequest,
    SourceCommandReceiptEnvelope,
)


_SECRET_KEYWORDS = frozenset({
    "api_key",
    "apikey",
    "secret",
    "password",
    "token",
    "auth_token",
    "private_key",
    "secret_key",
    "secret_value",
})

EMPTY_V2_STORE_FALLBACK_REASON = (
    "v2 source management store is empty (zero instances); "
    "serving source-ingest connector registry as degraded legacy_projection."
)

BFF_SOURCE_COMMANDS_FLAG = "PANTHEON_BFF_SOURCE_MANAGEMENT_COMMANDS_ENABLED"
SOURCE_COMMANDS_DISABLED_REASON = "source_management_commands_disabled"
SOURCE_COMMANDS_DISABLED_MESSAGE = (
    f"Source management commands are disabled: set {BFF_SOURCE_COMMANDS_FLAG}=1 to enable data source writes."
)


_DATA_SOURCES_SUMMARY_CACHE_TTL_SECONDS = 30.0
_DATA_SOURCES_SUMMARY_CACHE = ReadSnapshots(
    entries=16,
    bytes_limit=2 * 1024 * 1024,
    ttl=_DATA_SOURCES_SUMMARY_CACHE_TTL_SECONDS,
)
_DEGRADED_HEALTH_RE = re.compile(r"degrad|fail|unavail|error|stale|unhealthy|down|offline", re.IGNORECASE)
_SOURCE_OBSERVATION_UNAVAILABLE_REASON = "source_observation_unavailable"
# Marker the Source owner writes into observed.reasons for an unoffered Collector source.
_COLLECTOR_OFFERING_MARKER = "source:collector_offering"


def clear_data_sources_summary_cache() -> None:
    """Clear the bounded in-process data-sources summary cache."""
    _DATA_SOURCES_SUMMARY_CACHE.clear()


def _is_explicit_false_is_real(value: Any) -> bool:
    if value is False:
        return True
    if isinstance(value, str):
        return value.strip().lower() == "false"
    return False


def _has_non_empty_fixture(value: Any) -> bool:
    if value is None or value is False:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return bool(value)


def _iter_connector_metadata_maps(*containers: Optional[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    """Collect stored connector metadata mappings from v2/legacy source containers."""
    maps: List[Mapping[str, Any]] = []

    def _collect(container: Optional[Mapping[str, Any]], *, recurse_nested: bool = True) -> None:
        if not isinstance(container, Mapping):
            return
        cc = container.get("connector_config")
        if isinstance(cc, Mapping):
            pub = cc.get("public")
            if isinstance(pub, Mapping):
                cm = pub.get("connector_metadata")
                if isinstance(cm, Mapping):
                    maps.append(cm)
            cm_direct = cc.get("connector_metadata")
            if isinstance(cm_direct, Mapping):
                maps.append(cm_direct)
        cm_top = container.get("connector_metadata")
        if isinstance(cm_top, Mapping):
            maps.append(cm_top)
        meta = container.get("metadata")
        if isinstance(meta, Mapping):
            maps.append(meta)
        if recurse_nested:
            for nested_key in ("desired", "instance"):
                nested = container.get(nested_key)
                if isinstance(nested, Mapping):
                    _collect(nested, recurse_nested=False)

    for container in containers:
        _collect(container, recurse_nested=True)
    return maps


def _has_embedded_connector_metadata(inst: Mapping[str, Any]) -> bool:
    """Return True when a v2 list row already carries connector metadata fields."""
    if isinstance(inst.get("connector_metadata"), Mapping):
        return True
    cc = inst.get("connector_config")
    if isinstance(cc, Mapping):
        if isinstance(cc.get("connector_metadata"), Mapping):
            return True
        pub = cc.get("public")
        if isinstance(pub, Mapping) and isinstance(pub.get("connector_metadata"), Mapping):
            return True
    return False


def is_test_connector_metadata(metadata: Optional[Mapping[str, Any]]) -> bool:
    """Return True iff connector metadata marks `is_real` false or a non-empty `fixture` value.

    Reads only these stored metadata markers; never matches on provider name or connector ID.
    """
    if not isinstance(metadata, Mapping):
        return False
    return _is_explicit_false_is_real(metadata.get("is_real")) or _has_non_empty_fixture(metadata.get("fixture"))


def _is_excluded_test_connector(*containers: Optional[Mapping[str, Any]]) -> bool:
    """Return True if any stored connector metadata block marks this connector as a test/fixture source."""
    return any(is_test_connector_metadata(meta) for meta in _iter_connector_metadata_maps(*containers))


def _has_authoritative_observed(raw: Any) -> bool:
    """Return True iff ``raw`` is an owner-supplied observed state mapping with a real health_state."""
    if not isinstance(raw, Mapping) or not raw:
        return False
    health_state = raw.get("health_state")
    if isinstance(health_state, str):
        cleaned = health_state.strip()
        return bool(cleaned) and cleaned.lower() != "unavailable"
    return False


def _unavailable_observed_state() -> Dict[str, Any]:
    """Explicit unavailable observation when the owner detail read fails or omits observed state."""
    return {
        "effective_lifecycle": None,
        "health_state": "unavailable",
        "freshness": None,
        "reasons": [_SOURCE_OBSERVATION_UNAVAILABLE_REASON],
        "observed_at": None,
    }


def _unavailable_allowed_actions() -> Dict[str, Any]:
    """Fail-closed action matrix when authoritative observed state is unavailable."""
    return {
        "canValidate": False,
        "canCanary": False,
        "canEnable": False,
        "canDisable": False,
        "canDegrade": False,
        "canResume": False,
        "canChangeSchedule": False,
        "canReplace": False,
        "canRetire": False,
        "blockedReasons": [_SOURCE_OBSERVATION_UNAVAILABLE_REASON],
    }


def _partial_observation_unavailable_reason(unavailable_count: int, total_count: int) -> str:
    return (
        f"Source observation unavailable for {unavailable_count} of {total_count} "
        f"data source(s)."
    )


def _extract_collector_pause_reasons(observed: Mapping[str, Any]) -> List[str]:
    """Extract real upstream Collector pause reasons supplied by the Source owner."""
    if not isinstance(observed, Mapping):
        return []
    found: List[str] = []

    def _add(val: Any) -> None:
        if val in (None, ""):
            return
        text = str(val).strip()
        if text and text not in found:
            found.append(text)

    raw_reasons = observed.get("reasons")
    if isinstance(raw_reasons, (list, tuple)):
        for entry in raw_reasons:
            if isinstance(entry, Mapping):
                msg = entry.get("reason") or entry.get("message") or entry.get("code")
                if msg not in (None, ""):
                    text = str(msg).strip()
                    lower = text.lower()
                    if "collector_source_paused" in lower or "collector_bundle_paused" in lower:
                        _add(text)
            elif entry not in (None, ""):
                text = str(entry).strip()
                lower = text.lower()
                if lower.startswith("collector_source_paused") or lower.startswith("collector_bundle_paused"):
                    _add(text)

    for key in ("paused_reason", "pause_reason"):
        raw = observed.get(key)
        if raw not in (None, ""):
            text = str(raw).strip()
            if text and not any(text in existing for existing in found):
                _add(f"collector_source_paused:{text}" if not text.lower().startswith("collector_") else text)

    raw_pause_list = observed.get("pause_reasons")
    if isinstance(raw_pause_list, (list, tuple)):
        for entry in raw_pause_list:
            if entry not in (None, ""):
                text = str(entry).strip()
                if text and not any(text in existing for existing in found):
                    _add(text)

    last_run = observed.get("last_run")
    if isinstance(last_run, Mapping):
        lr_reason = last_run.get("paused_reason") or last_run.get("pause_reason")
        if lr_reason not in (None, ""):
            text = str(lr_reason).strip()
            if text and not any(text in existing for existing in found):
                _add(f"collector_source_paused:{text}" if not text.lower().startswith("collector_") else text)
        elif str(last_run.get("collector_status") or "").strip().lower() == "paused" and not found:
            _add("collector_source_paused")

    return found


def _project_collector_offering(observed: Mapping[str, Any]) -> Dict[str, Any]:
    """Collector offering state as recorded by the Source owner in the observed snapshot.

    ``offered`` stays ``None`` when the owner recorded no offering verdict.
    """
    last_run = observed.get("last_run")
    last_run = last_run if isinstance(last_run, Mapping) else {}
    reasons = [r for r in observed.get("reasons") or [] if isinstance(r, str) and r]
    offered = last_run.get("collector_offered")
    if not isinstance(offered, bool):
        offered = False if _COLLECTOR_OFFERING_MARKER in reasons else None
    reason = last_run.get("paused_reason") or last_run.get("offering_reason")
    if not reason and offered is False:
        reason = _unoffered_reason_label(observed)
    return {
        "offered": offered,
        "reason": str(reason) if reason else None,
        "collector_status": str(last_run.get("collector_status") or "") or None,
    }


def _unoffered_reason_label(observed: Mapping[str, Any]) -> str:
    """The owner's primary ``collector_*`` reason for a source that is not offered."""
    for entry in observed.get("reasons") or []:
        if isinstance(entry, str) and entry.startswith("collector_"):
            return entry
    last_run = observed.get("last_run")
    last_run = last_run if isinstance(last_run, Mapping) else {}
    host_reason = last_run.get("paused_reason") or last_run.get("offering_reason")
    return f"collector_not_offered:{host_reason}" if host_reason else "collector_not_offered"


def _parse_timestamp(value: Any) -> Optional[datetime]:
    """Parse an ISO timestamp or ``<iso>#<suffix>`` collector cursor as UTC."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.split("#", 1)[0].strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _project_record_freshness(observed: Mapping[str, Any], as_of: str) -> Any:
    """Owner freshness plus record/ingestion times and an age measured from the newest of them.

    The owner's ``age_seconds`` is measured from the source timestamp and frozen at write time,
    so it overstates the age once later records have been ingested.  ``status`` and ``stale``
    remain the owner's verdict.  Without any usable timestamp the owner mapping is unchanged.
    """
    freshness = observed.get("freshness")
    now = _parse_timestamp(as_of)
    if not isinstance(freshness, Mapping) or now is None:
        return freshness
    last_run = observed.get("last_run")
    last_run = last_run if isinstance(last_run, Mapping) else {}

    def _latest(*values: Any) -> Optional[Tuple[datetime, str]]:
        found = [(parsed, str(value)) for value in values if (parsed := _parse_timestamp(value)) and parsed <= now]
        return max(found) if found else None

    record = _latest(*(freshness.get(key) for key in ("last_record_at", "source_timestamp", "cursor", "watermark")))
    completed_at = last_run.get("completed_at")
    success_at = freshness.get("last_success_at")
    run_completed = str(last_run.get("status") or "").lower() == "completed"
    # A run that delivered no rows is not an ingestion of records.
    if run_completed and last_run.get("row_count") == 0:
        if _parse_timestamp(success_at) == _parse_timestamp(completed_at):
            success_at = None
        completed_at = None
    ingested = _latest(
        freshness.get("last_ingested_at"), success_at, completed_at if run_completed else None
    )

    if not (record or ingested):
        return freshness

    result = dict(freshness)
    result["last_record_at"] = record[1].split("#", 1)[0] if record else None
    result["last_ingested_at"] = ingested[1] if ingested else None
    newest = max(entry[0] for entry in (record, ingested) if entry)
    result["age_seconds"] = int((now - newest).total_seconds())
    return result


def _readable_dataset_names(datasets: Any) -> List[Any]:
    """Dataset entries as readable names; an entry without a name is kept as supplied."""
    names: List[Any] = []
    for entry in [datasets] if isinstance(datasets, (str, Mapping)) else datasets or []:
        if isinstance(entry, Mapping):
            entry = next(
                (entry[key] for key in ("name", "dataset_id", "dataset", "id") if entry.get(key)),
                entry,
            )
        names.append(entry)
    return names


def _project_source_health(
    desired: Mapping[str, Any],
    observed: Mapping[str, Any],
    *,
    observation_unavailable: bool = False,
) -> Dict[str, Any]:
    """Shared health projection reusing ``discovery_projection.project_source_health``.

    Keeps unavailable owner observations distinct from observed health, surfaces
    owner-supplied Collector pause reasons, and preserves operator desired lifecycle.
    """
    base = discovery_projection.project_source_health(desired, observed)
    if observation_unavailable:
        base["health_state"] = "unavailable"
        base["effective_lifecycle"] = None
        base["paused"] = False
        base["pause_reasons"] = None
        base["freshness"] = None
        base["last_run"] = None
        base["dlq_unresolved_count"] = None
        base["collector_offering"] = _project_collector_offering({})
        return base

    collector_pause_reasons = _extract_collector_pause_reasons(observed)
    if collector_pause_reasons:
        base["paused"] = True
        existing_pause = list(base.get("pause_reasons") or [])
        merged = list(collector_pause_reasons)
        for reason in existing_pause:
            if reason not in merged:
                merged.append(reason)
        base["pause_reasons"] = merged

    offering = _project_collector_offering(observed)
    base["collector_offering"] = offering
    # An unoffered source never reads as healthy; ``paused`` keeps its lifecycle/pause meaning.
    if offering["offered"] is False and str(base.get("health_state") or "unknown").lower() in {"healthy", "ok", "unknown"}:
        base["health_state"] = "degraded"
    return base


def _project_source_views(
    desired: Mapping[str, Any],
    observed: Mapping[str, Any],
    *,
    observation_unavailable: bool,
    as_of: str,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """``(lineage health, observed DTO)`` shared by the full list and the detail route."""
    health = _project_source_health(desired, observed, observation_unavailable=observation_unavailable)
    observed_view = {**observed, "collector_offering": health["collector_offering"]}
    if not observation_unavailable:
        if isinstance(observed.get("freshness"), Mapping):
            freshness = _project_record_freshness(observed, as_of)
            health["freshness"] = freshness
            observed_view["freshness"] = freshness
        if health["collector_offering"]["offered"] is False:
            observed_view["health_state"] = health["health_state"]
    return health, observed_view


def _extract_freshness_label(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    if isinstance(raw, Mapping):
        for key in ("status", "state", "label"):
            val = raw.get(key)
            if val not in (None, ""):
                return str(val)
        if raw.get("stale") is True:
            return "stale"
        return None
    text = str(raw).strip()
    return text or None


def _extract_reason_label(observed: Mapping[str, Any], inst: Mapping[str, Any]) -> Optional[str]:
    collector_pause_reasons = _extract_collector_pause_reasons(observed)
    if collector_pause_reasons:
        return collector_pause_reasons[0]
    for source_map in (observed, inst):
        raw_reason = source_map.get("reason")
        if raw_reason not in (None, ""):
            return str(raw_reason)
        raw_reasons = source_map.get("reasons")
        if isinstance(raw_reasons, (list, tuple)):
            for entry in raw_reasons:
                if isinstance(entry, Mapping):
                    msg = entry.get("reason") or entry.get("message") or entry.get("code")
                    if msg not in (None, ""):
                        return str(msg)
                elif entry not in (None, ""):
                    return str(entry)
    return None


def _project_v2_source_summary_item(
    inst: Mapping[str, Any],
    observed: Mapping[str, Any],
    *,
    desired: Optional[Mapping[str, Any]] = None,
    observation_unavailable: bool = False,
) -> Dict[str, Any]:
    inst_id = str(inst.get("data_source_id") or inst.get("source_instance_id") or inst.get("connector_id") or "")
    name = str(
        inst.get("display_name")
        or inst.get("name")
        or inst.get("connector_id")
        or inst.get("provider")
        or inst_id
    )
    if observation_unavailable:
        return {
            "id": inst_id,
            "name": name,
            "status": "unavailable",
            "observed_at": None,
            "freshness": None,
            "reason": _SOURCE_OBSERVATION_UNAVAILABLE_REASON,
        }
    health = _project_source_health(desired or {}, observed, observation_unavailable=False)
    status_val = str(
        health.get("health_state")
        or observed.get("health_state")
        or observed.get("effective_lifecycle")
        or "unknown"
    )
    last_run = health.get("last_run")
    last_run_at = (
        last_run.get("completed_at") or last_run.get("started_at")
        if isinstance(last_run, Mapping)
        else None
    )
    observed_at_raw = (
        observed.get("observed_at")
        or observed.get("last_run_at")
        or last_run_at
        or inst.get("observed_at")
        or inst.get("last_heartbeat_at")
        or inst.get("updated_at")
    )
    observed_at = str(observed_at_raw) if observed_at_raw not in (None, "") else None
    freshness = _extract_freshness_label(
        health.get("freshness") if health.get("freshness") is not None else inst.get("freshness")
    )
    pause_reasons = health.get("pause_reasons")
    collector_pause_reasons = _extract_collector_pause_reasons(observed)
    if collector_pause_reasons:
        reason: Optional[str] = collector_pause_reasons[0]
    elif isinstance(pause_reasons, list) and pause_reasons:
        reason = str(pause_reasons[0])
    else:
        reason = _extract_reason_label(observed, inst)
    return {
        "id": inst_id,
        "name": name,
        "status": status_val,
        "observed_at": observed_at,
        "freshness": freshness,
        "reason": reason,
    }


def _project_legacy_source_summary_item(row: Mapping[str, Any]) -> Dict[str, Any]:
    inst_id = str(row.get("connector_id") or row.get("source_instance_id") or row.get("id") or "")
    name = str(row.get("display_name") or row.get("name") or row.get("provider") or inst_id)
    status_val = str(row.get("health") or row.get("health_state") or row.get("status") or row.get("state") or "unknown")
    observed_at_raw = row.get("observed_at") or row.get("last_heartbeat_at") or row.get("updated_at")
    observed_at = str(observed_at_raw) if observed_at_raw not in (None, "") else None
    freshness = _extract_freshness_label(row.get("freshness"))
    reason = _extract_reason_label({}, row)
    return {
        "id": inst_id,
        "name": name,
        "status": status_val,
        "observed_at": observed_at,
        "freshness": freshness,
        "reason": reason,
    }


def _summarize_source_summary_items(items: List[Dict[str, Any]]) -> Tuple[int, Optional[str]]:
    degraded = 0
    latest_observed: Optional[str] = None
    for item in items:
        st = str(item.get("status") or "")
        if _DEGRADED_HEALTH_RE.search(st):
            degraded += 1
        obs = item.get("observed_at")
        if isinstance(obs, str) and obs and (latest_observed is None or obs > latest_observed):
            latest_observed = obs
    return degraded, latest_observed


def bff_source_commands_enabled() -> bool:
    """Fail-closed switch, read per request: only the exact value ``1`` enables writes."""
    return os.environ.get(BFF_SOURCE_COMMANDS_FLAG) == "1"


def _apply_commands_disabled_to_actions(actions: Dict[str, Any]) -> Dict[str, Any]:
    """While the switch is off, report every source action as not allowed with a named reason."""
    if bff_source_commands_enabled():
        return actions
    blocked = {k: False for k, v in actions.items() if k.startswith("can")}
    reasons = [BFF_SOURCE_COMMANDS_FLAG + "=0"] + [r for r in (actions.get("blockedReasons") or []) if r]
    return {**actions, **blocked, "blockedReasons": reasons}


_LEGACY_PROJECTION_FORBIDDEN_KEYS = frozenset({
    "allowed_actions",
    "allowedActions",
    "persona_fleet_status",
    "personaFleetStatus",
    "inferred_persona_fleet_status",
    "inferredPersonaFleetStatus",
    "persona_status",
    "personaStatus",
    "fleet_status",
    "fleetStatus",
})


def _sanitize_legacy_projection_row(row: Any) -> Any:
    """Strip v2 command-action and inferred persona fleet status fields from legacy projection rows."""
    if not isinstance(row, dict):
        return redact_sensitive_values(row)
    cleaned = {k: v for k, v in row.items() if k not in _LEGACY_PROJECTION_FORBIDDEN_KEYS}
    return redact_sensitive_values(cleaned)


def redact_sensitive_values(obj: Any) -> Any:
    """Recursively redact any secret material in responses/logs."""
    if isinstance(obj, dict):
        res: Dict[str, Any] = {}
        for k, v in obj.items():
            k_lower = str(k).lower()
            if any(kw in k_lower for kw in _SECRET_KEYWORDS) and isinstance(v, str):
                if not (v.startswith("env://") or v.startswith("vault://") or v.startswith("ref://") or v == ""):
                    res[k] = "[REDACTED]"
                else:
                    res[k] = v
            else:
                res[k] = redact_sensitive_values(v)
        return res
    elif isinstance(obj, list):
        return [redact_sensitive_values(item) for item in obj]
    elif isinstance(obj, tuple):
        return tuple(redact_sensitive_values(item) for item in obj)
    return obj


def _default_require_operator_role(identity: Any) -> None:
    roles = set()
    if isinstance(identity, dict):
        roles = set(identity.get("roles") or [])
        actor_type = str(identity.get("actor_type") or "")
        if actor_type in ("operator", "admin", "service", "system", "controller"):
            return
    elif hasattr(identity, "roles"):
        roles = set(identity.roles or [])
    elif hasattr(identity, "role"):
        roles = {str(identity.role)}

    allowed = {"operator", "admin", "service", "system", "controller"}
    if not (roles & allowed):
        raise HTTPException(
            status_code=403,
            detail={
                "error": {
                    "code": "FORBIDDEN",
                    "message": "Operator or Admin role required for data source management mutations",
                    "details": {"reason": "insufficient_role", "roles": list(roles)},
                }
            },
        )


def _default_bff_error(
    status_code: int,
    code: Any,
    message: str,
    reason: str,
    details_extra: Optional[Dict[str, Any]] = None,
    **kwargs: Any,
) -> HTTPException:
    code_str = code.value if hasattr(code, "value") else str(code)
    detail: Dict[str, Any] = {
        "error": {
            "code": code_str,
            "message": message,
            "details": {
                "reason": reason,
                **(details_extra or {}),
            },
        }
    }
    return HTTPException(status_code=status_code, detail=detail)


def _listed_source_state(response: Mapping[str, Any], instance_id: str) -> Optional[Mapping[str, Any]]:
    states = response.get("states")
    state = states.get(instance_id) if isinstance(states, Mapping) else None
    if isinstance(state, Mapping) and all(
        key in state and (state[key] is None or isinstance(state[key], Mapping))
        for key in ("desired", "observed")
    ):
        return state
    return None


def create_datasources_router(
    *,
    read_surface: Optional[Any] = None,
    get_read_store: Optional[Callable] = None,
    extract_identity: Callable,
    require_read_role: Callable,
    snapshot_meta: Callable,
    utc_now: Callable,
    read_source_connector_registry: Optional[Callable[[Any], Awaitable[Dict[str, Any]]]] = None,
    get_source_management_client: Optional[Callable[[], SourceManagementClient]] = None,
    require_operator_role: Optional[Callable[[Any], None]] = None,
    bff_error: Optional[Callable[..., HTTPException]] = None,
) -> APIRouter:
    """Factory for BFF data-source management routes (SD-SRCM-03)."""
    router = APIRouter()

    _resolve_store = (lambda: read_surface) if read_surface is not None else (get_read_store or (lambda: None))
    _client_getter = get_source_management_client or (lambda: SourceManagementClient())
    _operator_role_check = require_operator_role or _default_require_operator_role
    _error_handler = bff_error or _default_bff_error

    def _map_client_error(exc: SourceManagementClientError) -> HTTPException:
        status_code = exc.status_code if exc.status_code in {400, 403, 404, 409, 412, 503} else (503 if exc.status_code in {0, 504} else 500)
        code = "INTERNAL_ERROR"
        reason = "upstream_error"
        details_extra: Dict[str, Any] = {}

        if status_code == 404:
            code = "RESOURCE_NOT_FOUND"
            reason = "resource_not_found"
        elif status_code == 409:
            if "STALE_REVISION" in exc.message or "STALE_REVISION" in exc.error_code:
                code = "STALE_REVISION"
                reason = "stale_revision"
            else:
                code = "RESOURCE_CONFLICT"
                reason = "resource_conflict"
        elif status_code == 412:
            code = "PRECONDITION_FAILED"
            reason = "precondition_failed"
        elif status_code == 403:
            code = "FORBIDDEN"
            reason = "forbidden"
        elif status_code == 400:
            if exc.payload.get("detail", {}).get("code") == "adapter_not_supported" or "adapter_not_supported" in exc.message:
                code = "VALIDATION_FAILED"
                reason = "adapter_not_supported"
                dev_need = exc.payload.get("detail", {}).get("development_need")
                if dev_need:
                    details_extra["development_need"] = dev_need
            else:
                code = "VALIDATION_FAILED"
                reason = "invalid_argument"
        elif status_code == 503:
            code = "DEPENDENCY_UNAVAILABLE"
            reason = "dependency_unavailable"

        return _error_handler(
            status_code=status_code,
            code=code,
            message=exc.message,
            reason=reason,
            details_extra=details_extra,
        )

    # -------------------------------------------------------------------------
    # READ ROUTES (SD-SRCM-03 §5.2)
    # -------------------------------------------------------------------------

    async def _build_data_sources_summary_response(
        *,
        page_token: Optional[str],
        page_size: int,
        source_kind: Optional[str],
        lifecycle_state: Optional[str],
        authorization: Optional[str],
    ) -> Dict[str, Any]:
        identity = extract_identity(authorization)
        require_read_role(identity)

        snapshot_at = utc_now()
        client = _client_getter()
        store = _resolve_store()
        caller_digest = hashlib.sha256(str(authorization or "").encode("utf-8")).digest()
        tenant_scope = selected_tenant.get()
        client_scope = (
            (type(client).__qualname__, getattr(client, "_base_url", None), bool(client.configured))
            if type(client) is SourceManagementClient
            else (type(client).__qualname__, id(client), bool(client.configured))
        )
        store_scope = id(store) if store is not None else None
        cache_key = (
            "data_sources_summary",
            caller_digest,
            tenant_scope,
            client_scope,
            store_scope,
            source_kind or "",
            lifecycle_state or "",
        )

        def _fetch_v2_summary_sync() -> Optional[Tuple[str, Dict[str, Any]]]:
            if not client.configured:
                return None
            try:
                sources_resp = client.list_sources(source_kind=source_kind, lifecycle_state=lifecycle_state, include_state=True)
                v2_sources = list(sources_resp.get("sources") or [])
            except Exception:
                return None
            if len(v2_sources) == 0:
                return ("empty_v2", {})

            def _read_one(inst: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], bool]:
                if _is_excluded_test_connector(inst):
                    return (None, False)
                inst_id = str(inst.get("data_source_id") or inst.get("source_instance_id") or "")
                embedded_obs = inst.get("observed")
                embedded_desired = inst.get("desired")
                has_embedded_obs = _has_authoritative_observed(embedded_obs)
                observation_unavailable = False
                listed_state = _listed_source_state(sources_resp, inst_id)
                if listed_state is not None:
                    desired = listed_state["desired"] or {}
                    if _has_authoritative_observed(listed_state["observed"]):
                        observed = listed_state["observed"]
                    else:
                        observed = _unavailable_observed_state()
                        observation_unavailable = True
                    source_detail = inst
                elif has_embedded_obs and (
                    isinstance(embedded_desired, Mapping)
                    or _has_embedded_connector_metadata(inst)
                ):
                    observed: Mapping[str, Any] = embedded_obs
                    desired: Mapping[str, Any] = embedded_desired if isinstance(embedded_desired, Mapping) else {}
                    source_detail: Mapping[str, Any] = inst
                else:
                    try:
                        detail_resp = client.get_source(inst_id)
                        detail_obs = detail_resp.get("observed")
                        if has_embedded_obs:
                            observed = embedded_obs
                        elif _has_authoritative_observed(detail_obs):
                            observed = detail_obs
                        else:
                            observed = _unavailable_observed_state()
                            observation_unavailable = True
                        desired = (
                            embedded_desired
                            if isinstance(embedded_desired, Mapping)
                            else (detail_resp.get("desired") or {})
                        )
                        source_detail = (
                            detail_resp.get("source")
                            if isinstance(detail_resp.get("source"), Mapping)
                            else inst
                        )
                    except Exception:
                        if has_embedded_obs:
                            observed = embedded_obs
                        else:
                            observed = _unavailable_observed_state()
                            observation_unavailable = True
                        desired = embedded_desired if isinstance(embedded_desired, Mapping) else {}
                        source_detail = inst
                if _is_excluded_test_connector(inst, desired, source_detail):
                    return (None, False)
                return (
                    _project_v2_source_summary_item(
                        inst,
                        observed,
                        desired=desired,
                        observation_unavailable=observation_unavailable,
                    ),
                    observation_unavailable,
                )

            if len(v2_sources) > 1:
                with ThreadPoolExecutor(max_workers=min(6, len(v2_sources))) as pool:
                    projected_results = list(pool.map(_read_one, v2_sources))
            else:
                projected_results = [_read_one(inst) for inst in v2_sources]
            summary_items = [item for item, _ in projected_results if item is not None]
            unavailable_observations = sum(
                1 for item, unavail in projected_results if item is not None and unavail
            )
            excluded_test_items = len(v2_sources) - len(summary_items)
            if unavailable_observations > 0:
                partial_reason = _partial_observation_unavailable_reason(
                    unavailable_observations,
                    len(summary_items),
                )
                return (
                    "unavailable",
                    {
                        "items": summary_items,
                        "excluded_test_items": excluded_test_items,
                        "status": "degraded",
                        "source": "service_client",
                        "reason": partial_reason,
                        "snapshot_at": snapshot_at,
                    },
                )
            return (
                "ok",
                {
                    "items": summary_items,
                    "excluded_test_items": excluded_test_items,
                    "status": "ok",
                    "source": "service_client",
                    "reason": None,
                    "snapshot_at": snapshot_at,
                },
            )

        def _load_summary_sync() -> Tuple[str, Dict[str, Any]]:
            v2_result = _fetch_v2_summary_sync()
            if v2_result is not None and v2_result[0] == "ok":
                return v2_result
            if (
                v2_result is not None
                and v2_result[0] == "unavailable"
                and v2_result[1].get("items") is not None
            ):
                return v2_result
            v2_store_empty = v2_result is not None and v2_result[0] == "empty_v2"
            if read_source_connector_registry is None:
                if store is None:
                    registry: Dict[str, Any] = {"source": "missing", "connectors": []}
                else:
                    try:
                        registry = store.get_source_connector_registry()
                    except Exception:
                        registry = {"source": "unavailable", "connectors": []}
                return _project_registry_summary(registry, v2_store_empty=v2_store_empty)
            return ("unavailable", {"_needs_async_registry": True, "v2_store_empty": v2_store_empty})

        def _project_registry_summary(
            registry: Dict[str, Any], *, v2_store_empty: bool
        ) -> Tuple[str, Dict[str, Any]]:
            src = str(registry.get("source") or "missing")
            raw_items = [row for row in (registry.get("connectors") or []) if isinstance(row, Mapping)]
            summary_items: List[Dict[str, Any]] = []
            excluded_test_items = 0
            for row in raw_items:
                if _is_excluded_test_connector(row):
                    excluded_test_items += 1
                    continue
                summary_items.append(_project_legacy_source_summary_item(row))
            is_empty_v2_legacy = (
                v2_store_empty
                and src not in ("missing", "unavailable")
                and len(raw_items) > 0
            )
            if src in ("missing", "unavailable"):
                return (
                    "unavailable",
                    {
                        "items": [],
                        "excluded_test_items": 0,
                        "status": "unavailable",
                        "source": src,
                        "reason": registry.get("reason") or "management data sources are currently unavailable.",
                        "snapshot_at": snapshot_at,
                    },
                )
            if is_empty_v2_legacy:
                surface_state = "degraded"
                effective_source = "legacy_projection"
                reason = str(registry.get("reason") or EMPTY_V2_STORE_FALLBACK_REASON)
            else:
                surface_state = "ok" if (summary_items or excluded_test_items > 0) else "degraded"
                effective_source = src
                reason = str(registry.get("reason")) if registry.get("reason") else None
            return (
                "ok",
                {
                    "items": summary_items,
                    "excluded_test_items": excluded_test_items,
                    "status": surface_state,
                    "source": effective_source,
                    "reason": reason,
                    "snapshot_at": snapshot_at,
                },
            )

        status_tag, cached_body = await asyncio.to_thread(
            _DATA_SOURCES_SUMMARY_CACHE.read, cache_key, _load_summary_sync
        )
        if status_tag == "unavailable" and cached_body.get("_needs_async_registry"):
            try:
                reg_res = read_source_connector_registry(store)
                registry = await reg_res if inspect.isawaitable(reg_res) else reg_res
            except Exception:
                registry = {"source": "unavailable", "connectors": []}
            if not isinstance(registry, Mapping):
                registry = {"source": "unavailable", "connectors": []}
            status_tag, cached_body = _project_registry_summary(
                registry, v2_store_empty=bool(cached_body.get("v2_store_empty"))
            )
            if status_tag == "ok":
                await asyncio.to_thread(
                    _DATA_SOURCES_SUMMARY_CACHE.read,
                    cache_key,
                    lambda: (status_tag, cached_body),
                )

        all_items: List[Dict[str, Any]] = list(cached_body.get("items") or [])
        excluded_test_items = int(cached_body.get("excluded_test_items") or 0)
        surface_state = str(cached_body.get("status") or "unavailable")
        effective_source = str(cached_body.get("source") or "missing")
        reason = cached_body.get("reason")
        cached_snap = str(cached_body.get("snapshot_at") or snapshot_at)

        start = 0
        if page_token:
            try:
                start = int(page_token)
            except (TypeError, ValueError):
                start = 0
        page_items = all_items[start : start + page_size]
        next_page_token = str(start + page_size) if start + page_size < len(all_items) else None
        degraded_count, latest_observed = _summarize_source_summary_items(all_items)

        surface: Dict[str, Any] = {
            "status": surface_state,
            "source": effective_source,
        }
        if reason:
            surface["reason"] = reason
            if surface_state == "degraded":
                surface["message"] = reason
        if surface_state == "unavailable":
            surface["message"] = "Source-ingest registry is unavailable or unconfigured."
            surface["staleness"] = {
                "served_from": "unverifiable" if effective_source == "missing" else effective_source,
                "last_known_at": cached_snap,
            }

        meta: Dict[str, Any] = {
            **snapshot_meta(cached_snap),
            "source_commands_enabled": bff_source_commands_enabled(),
            "view": "summary",
            "status": surface_state,
            "source": effective_source,
            "surfaces": {
                "data_sources": surface,
            },
        }
        if reason and surface_state in ("degraded", "unavailable"):
            meta["degradation"] = {"reason": reason}
            if surface_state == "degraded":
                meta["reason"] = reason

        summary_obj: Dict[str, Any] = {
            "total_items": len(all_items),
            "returned_items": len(page_items),
            "degraded_items": degraded_count,
            "excluded_test_items": excluded_test_items,
            "observed_at": latest_observed,
            "status": surface_state,
            "source": effective_source,
        }
        data_obj: Dict[str, Any] = {
            "id": "management-data-sources-summary",
            "items": page_items,
            "summary": summary_obj,
            "status": surface_state,
            "source": effective_source,
        }
        if reason and surface_state == "degraded":
            summary_obj["reason"] = reason
            data_obj["reason"] = reason

        return {
            "data": data_obj,
            "page_info": {
                "next_page_token": next_page_token,
                "total": len(all_items),
                "page_size": page_size,
                "returned": len(page_items),
                "has_more": next_page_token is not None,
            },
            "meta": meta,
        }

    @router.get(
        "/bff/management/data-sources/summary",
        response_model=DataSourcesEnvelope,
        response_model_exclude={"items"},
    )
    async def bff_management_data_sources_summary(
        page_token: Optional[str] = Query(default=None),
        page_size: int = Query(default=50, ge=1, le=200),
        source_kind: Optional[str] = Query(default=None),
        lifecycle_state: Optional[str] = Query(default=None),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """Compact summary view of data sources for the Control Room card (bounded 30 s cache)."""
        return await _build_data_sources_summary_response(
            page_token=page_token,
            page_size=page_size,
            source_kind=source_kind,
            lifecycle_state=lifecycle_state,
            authorization=authorization,
        )

    @router.get(
        "/bff/management/data-sources",
        response_model=DataSourcesEnvelope,
        response_model_exclude={"items"},
    )
    async def bff_management_data_sources(
        page_token: Optional[str] = Query(default=None),
        page_size: int = Query(default=50, ge=1, le=200),
        source_kind: Optional[str] = Query(default=None),
        lifecycle_state: Optional[str] = Query(default=None),
        view: Optional[str] = Query(default=None),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """BFF BFFGAP-DATASOURCES: Canonical Data-source registry and instances.

        Returns v2 rows when available, and an explicit degraded legacy projection
        during migration when v2 is empty or unconfigured. Pass ``view=summary``
        for the compact Control Room card projection backed by a bounded 30 s
        single-flight in-process cache.
        """
        if str(view or "").strip().lower() == "summary":
            return await _build_data_sources_summary_response(
                page_token=page_token,
                page_size=page_size,
                source_kind=source_kind,
                lifecycle_state=lifecycle_state,
                authorization=authorization,
            )
        identity = extract_identity(authorization)
        require_read_role(identity)

        snapshot_at = utc_now()
        client = _client_getter()

        v2_sources: Optional[List[Dict[str, Any]]] = None
        definitions_map: Dict[str, Dict[str, Any]] = {}
        client_error = None

        if client.configured:
            try:
                sources_resp = client.list_sources(source_kind=source_kind, lifecycle_state=lifecycle_state, include_state=True)
                v2_sources = list(sources_resp.get("sources") or [])
                if len(v2_sources) > 0:
                    def_resp = client.list_connector_definitions()
                    for d in def_resp.get("definitions") or []:
                        if isinstance(d, dict) and d.get("definition_id"):
                            definitions_map[d["definition_id"]] = d
            except SourceManagementClientError as exc:
                client_error = exc
                v2_sources = None

        v2_store_empty = v2_sources is not None and len(v2_sources) == 0 and client_error is None

        # If v2 sources are available and non-empty
        if v2_sources is not None and len(v2_sources) > 0:
            composed_items: List[Dict[str, Any]] = []
            unavailable_observations = 0
            for inst in v2_sources:
                inst_id = str(inst.get("data_source_id") or inst.get("source_instance_id") or "")
                def_id = str(inst.get("definition_id") or "")
                defn = definitions_map.get(def_id, {
                    "definition_id": def_id,
                    "provider": inst.get("provider", "unknown"),
                    "definition_state": "supported",
                    "deployment_sha": "sha256-current",
                })

                # Fetch desired & observed for this instance
                embedded_obs = inst.get("observed")
                has_embedded_obs = _has_authoritative_observed(embedded_obs)
                observation_unavailable = False
                try:
                    listed_state = _listed_source_state(sources_resp, inst_id)
                    detail_resp = listed_state if listed_state is not None else client.get_source(inst_id)
                    desired = (
                        detail_resp.get("desired")
                        if isinstance(detail_resp.get("desired"), Mapping)
                        else (inst.get("desired") if isinstance(inst.get("desired"), Mapping) else {})
                    )
                    detail_obs = detail_resp.get("observed")
                    if _has_authoritative_observed(detail_obs):
                        observed = dict(detail_obs)
                    elif has_embedded_obs:
                        observed = dict(embedded_obs)
                    else:
                        observed = _unavailable_observed_state()
                        observation_unavailable = True
                except Exception:
                    desired = (
                        dict(inst["desired"])
                        if isinstance(inst.get("desired"), Mapping) and inst.get("desired")
                        else {
                            "desired_lifecycle": inst.get("lifecycle_state", "configured_disabled"),
                            "revision": inst.get("revision", 1),
                        }
                    )
                    if has_embedded_obs:
                        observed = dict(embedded_obs)
                    else:
                        observed = _unavailable_observed_state()
                        observation_unavailable = True

                if observation_unavailable:
                    unavailable_observations += 1
                    allowed_actions = _apply_commands_disabled_to_actions(_unavailable_allowed_actions())
                else:
                    allowed_actions = _apply_commands_disabled_to_actions(
                        calculate_source_allowed_actions(defn, inst, desired, observed)
                    )
                health, observed_view = _project_source_views(
                    desired,
                    observed,
                    observation_unavailable=observation_unavailable,
                    as_of=snapshot_at,
                )
                dto = {
                    "schema_version": "management_data_source.v2",
                    "source_instance_id": inst_id,
                    "connector_id": inst.get("connector_id") or inst_id,
                    "provider": inst.get("provider"),
                    "source_class": inst.get("source_class"),
                    "definition": defn,
                    "instance": inst,
                    "desired": desired,
                    "observed": observed_view,
                    "allowed_actions": allowed_actions,
                    "allowedActions": allowed_actions,
                    "lineage_summary": {
                        "datasets": _readable_dataset_names(inst.get("datasets")),
                        "markets": inst.get("markets") or [],
                        "health": health,
                        "attribution": discovery_projection.attribution_block(
                            inst.get("provider"), defn.get("provider"), inst.get("datasets")
                        ),
                    },
                }
                composed_items.append(redact_sensitive_values(dto))

            start = 0
            if page_token:
                try:
                    start = int(page_token)
                except (TypeError, ValueError):
                    start = 0
            page_items = composed_items[start : start + page_size]
            next_page_token = str(start + page_size) if start + page_size < len(composed_items) else None

            if unavailable_observations > 0:
                surface_state = "degraded"
                partial_reason = _partial_observation_unavailable_reason(
                    unavailable_observations,
                    len(composed_items),
                )
            else:
                surface_state = "ok"
                partial_reason = None

            surface: Dict[str, Any] = {
                "status": surface_state,
                "source": "service_client",
            }
            if partial_reason:
                surface["reason"] = partial_reason
                surface["message"] = partial_reason
            meta: Dict[str, Any] = {
                **snapshot_meta(snapshot_at),
                "source_commands_enabled": bff_source_commands_enabled(),
                "status": surface_state,
                "source": "service_client",
                "surfaces": {
                    "data_sources": surface,
                },
            }
            if partial_reason:
                meta["reason"] = partial_reason
                meta["degradation"] = {"reason": partial_reason}
            summary_payload: Dict[str, Any] = {
                "total_items": len(composed_items),
                "returned_items": len(page_items),
                "status": surface_state,
                "source": "service_client",
            }
            data_payload: Dict[str, Any] = {
                "id": "management-data-sources",
                "items": page_items,
                "summary": summary_payload,
                "status": surface_state,
                "source": "service_client",
            }
            if partial_reason:
                summary_payload["reason"] = partial_reason
                data_payload["reason"] = partial_reason
            return {
                "data": data_payload,
                "page_info": {
                    "next_page_token": next_page_token,
                    "total": len(composed_items),
                    "page_size": page_size,
                    "returned": len(page_items),
                    "has_more": next_page_token is not None,
                },
                "meta": meta,
            }

        # Fallback to legacy read store registry during migration
        store = _resolve_store()
        if read_source_connector_registry is None:
            if store is None:
                registry: Dict[str, Any] = {"source": "missing", "connectors": []}
            else:
                registry = store.get_source_connector_registry()
        else:
            registry = await read_source_connector_registry(store)

        source: str = str(registry.get("source") or "missing")
        raw_items: List[Dict[str, Any]] = list(registry.get("connectors") or [])
        items: List[Dict[str, Any]] = [_sanitize_legacy_projection_row(item) for item in raw_items]
        for _row in items:
            if isinstance(_row, dict) and "attribution" not in _row:
                _attr = discovery_projection.attribution_block(_row)
                if _attr is not None:  # legacy rows keep their exact key set otherwise
                    _row["attribution"] = _attr

        is_empty_v2_legacy_projection = (
            v2_store_empty
            and source not in ("missing", "unavailable")
            and len(items) > 0
        )

        if source in ("missing", "unavailable"):
            surface_state = "unavailable"
            effective_source = source
        elif is_empty_v2_legacy_projection:
            surface_state = "degraded"
            effective_source = "legacy_projection"
        else:
            surface_state = "ok" if items else "degraded"
            effective_source = source

        surface: Dict[str, Any] = {
            "status": surface_state,
            "source": effective_source,
        }
        if is_empty_v2_legacy_projection:
            empty_store_reason = str(registry.get("reason") or EMPTY_V2_STORE_FALLBACK_REASON)
            surface["reason"] = empty_store_reason
            surface["message"] = empty_store_reason
        else:
            if registry.get("reason"):
                surface["reason"] = registry["reason"]
            if surface_state == "unavailable":
                surface["message"] = "Source-ingest registry is unavailable or unconfigured."
                surface["staleness"] = {
                    "served_from": "unverifiable" if source == "missing" else source,
                    "last_known_at": snapshot_at,
                }
            elif surface_state == "degraded":
                surface["message"] = "Source-ingest registry is readable but currently empty."

        meta = {
            **snapshot_meta(snapshot_at),
            "source_commands_enabled": bff_source_commands_enabled(),
            "status": surface_state,
            "source": effective_source,
            "surfaces": {
                "data_sources": surface,
            },
        }
        if is_empty_v2_legacy_projection:
            empty_store_reason = str(registry.get("reason") or EMPTY_V2_STORE_FALLBACK_REASON)
            meta["reason"] = empty_store_reason
            meta["degradation"] = {
                "reason": empty_store_reason,
            }
        elif surface_state == "unavailable":
            meta["degradation"] = {
                "reason": registry.get("reason") or "management data sources are currently unavailable.",
            }

        start = 0
        if page_token:
            try:
                start = int(page_token)
            except (TypeError, ValueError):
                start = 0
        page_items = items[start : start + page_size]
        next_page_token = str(start + page_size) if start + page_size < len(items) else None

        if source in ("missing", "unavailable"):
            return {
                "data": {
                    "id": "management-data-sources",
                    "items": [],
                    "summary": {
                        "total_items": 0,
                        "returned_items": 0,
                        "status": "unavailable",
                        "source": source,
                    },
                    "status": "unavailable",
                    "source": source,
                },
                "page_info": {
                    "next_page_token": None,
                    "total": 0,
                    "page_size": page_size,
                    "returned": 0,
                    "has_more": False,
                },
                "meta": meta,
            }

        summary: Dict[str, Any] = {
            "total_items": len(items),
            "returned_items": len(page_items),
            "status": surface_state,
            "source": effective_source,
        }
        data: Dict[str, Any] = {
            "id": "management-data-sources",
            "items": page_items,
            "summary": summary,
            "status": surface_state,
            "source": effective_source,
        }
        if is_empty_v2_legacy_projection:
            empty_store_reason = str(registry.get("reason") or EMPTY_V2_STORE_FALLBACK_REASON)
            summary["reason"] = empty_store_reason
            data["reason"] = empty_store_reason
        if registry.get("policy_registry") is not None:
            data["policy_registry"] = registry["policy_registry"]
        if registry.get("financial_data_source_catalog") is not None:
            data["financial_data_source_catalog"] = registry["financial_data_source_catalog"]
        if registry.get("active_universe_policy") is not None:
            data["active_universe_policy"] = registry["active_universe_policy"]
        provider_examples = list(registry.get("provider_examples") or [])
        if provider_examples:
            data["provider_examples"] = provider_examples

        return {
            "data": data,
            "page_info": {
                "next_page_token": next_page_token,
                "total": len(items),
                "page_size": page_size,
                "returned": len(page_items),
                "has_more": next_page_token is not None,
            },
            "meta": meta,
        }

    @router.get(
        "/bff/management/data-sources/catalog",
        response_model=DataSourceCatalogEnvelope,
    )
    def bff_management_data_sources_catalog(
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """GET /bff/management/data-sources/catalog: Deployed connector definitions catalog."""
        identity = extract_identity(authorization)
        require_read_role(identity)

        snapshot_at = utc_now()
        client = _client_getter()
        store = _resolve_store()

        try:
            defs_resp = client.list_connector_definitions()
            definitions = list(defs_resp.get("definitions") or [])
            source_state = "ok"
            source_name = "service_client"
        except SourceManagementClientError as exc:
            definitions = []
            source_state = "unavailable"
            source_name = "unavailable"

        # Also grab policy registry & financial catalog from read_store if available
        policy_registry = None
        financial_catalog = None
        try:
            reg = store.get_source_connector_registry()
            policy_registry = reg.get("policy_registry")
            financial_catalog = reg.get("financial_data_source_catalog")
        except Exception:
            pass

        data = {
            "id": "data-sources-catalog",
            "definitions": redact_sensitive_values(definitions),
            "count": len(definitions),
            "status": source_state,
            "source": source_name,
            "policy_registry": policy_registry,
            "financial_data_source_catalog": financial_catalog,
        }

        meta = {
            **snapshot_meta(snapshot_at),
            "status": source_state,
            "source": source_name,
            "surfaces": {
                "data_source_catalog": {
                    "status": source_state,
                    "source": source_name,
                }
            },
        }
        if source_state == "unavailable":
            meta["degradation"] = {"reason": "Connector definitions catalog is currently unavailable."}

        return {"data": data, "meta": meta}

    @router.get(
        "/bff/management/data-sources/{source_instance_id}",
        response_model=DataSourceDetailEnvelope,
    )
    def bff_management_data_source_detail(
        source_instance_id: str,
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """GET /bff/management/data-sources/{source_instance_id}: Single source instance detail DTO."""
        identity = extract_identity(authorization)
        require_read_role(identity)

        snapshot_at = utc_now()
        client = _client_getter()

        try:
            source_resp = client.get_source(source_instance_id)
        except SourceManagementClientError as exc:
            raise _map_client_error(exc)

        instance = source_resp.get("source") or {}
        desired = source_resp.get("desired") or {}
        raw_observed = source_resp.get("observed")
        observation_unavailable = not _has_authoritative_observed(raw_observed)
        observed = dict(raw_observed) if not observation_unavailable else _unavailable_observed_state()

        def_id = str(desired.get("definition_id") or instance.get("definition_id") or "")
        defn: Dict[str, Any] = {}
        if def_id:
            try:
                def_resp = client.get_connector_definition(def_id)
                defn = def_resp.get("definition") or {}
            except Exception:
                defn = {
                    "definition_id": def_id,
                    "provider": instance.get("provider", "unknown"),
                    "definition_state": "supported",
                    "deployment_sha": "sha256-current",
                }

        if observation_unavailable:
            allowed_actions = _apply_commands_disabled_to_actions(_unavailable_allowed_actions())
            detail_status = "degraded"
            detail_reason: Optional[str] = _SOURCE_OBSERVATION_UNAVAILABLE_REASON
        else:
            allowed_actions = _apply_commands_disabled_to_actions(
                calculate_source_allowed_actions(defn, instance, desired, observed)
            )
            detail_status = "ok"
            detail_reason = None

        health, observed_view = _project_source_views(
            desired,
            observed,
            observation_unavailable=observation_unavailable,
            as_of=snapshot_at,
        )

        lineage_summary = redact_sensitive_values({
            "datasets": _readable_dataset_names(instance.get("datasets")),
            "markets": instance.get("markets") or [],
            "universe_policy_ref": desired.get("universe_policy_ref") or instance.get("universe_policy_ref"),
            "health": health,
            "attribution": discovery_projection.attribution_block(
                instance.get("provider"), defn.get("provider"), instance.get("datasets")
            ),
        })
        data: Dict[str, Any] = {
            "id": f"source-detail-{source_instance_id}",
            "source_instance_id": source_instance_id,
            "definition": redact_sensitive_values(defn),
            "instance": redact_sensitive_values(instance),
            "desired": redact_sensitive_values(desired),
            "observed": redact_sensitive_values(observed_view),
            "allowed_actions": allowed_actions,
            "allowedActions": allowed_actions,
            "lineage_summary": lineage_summary,
            "status": detail_status,
            "source": "service_client",
        }
        detail_surface: Dict[str, Any] = {
            "status": detail_status,
            "source": "service_client",
        }
        if detail_reason:
            data["reason"] = detail_reason
            detail_surface["reason"] = detail_reason
            detail_surface["message"] = detail_reason

        meta: Dict[str, Any] = {
            **snapshot_meta(snapshot_at),
            "status": detail_status,
            "source": "service_client",
            "surfaces": {
                "data_source_detail": detail_surface,
            },
        }
        if detail_reason:
            meta["reason"] = detail_reason
            meta["degradation"] = {"reason": detail_reason}
        return {"data": data, "meta": meta}

    @router.get(
        "/bff/management/data-sources/{source_instance_id}/runs",
        response_model=DataSourceRunsEnvelope,
    )
    def bff_management_data_source_runs(
        source_instance_id: str,
        limit: int = Query(default=50, ge=1, le=200),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """GET /bff/management/data-sources/{source_instance_id}/runs: Recent runs and canaries."""
        identity = extract_identity(authorization)
        require_read_role(identity)

        snapshot_at = utc_now()
        client = _client_getter()

        try:
            obs_resp = client.list_source_observations(source_instance_id, limit=limit)
            observations = list(obs_resp.get("observations") or [])
        except SourceManagementClientError as exc:
            raise _map_client_error(exc)

        try:
            can_resp = client.list_source_canaries(source_instance_id, limit=limit)
            canaries = list(can_resp.get("canaries") or [])
        except SourceManagementClientError as exc:
            canaries = []

        data = {
            "id": f"source-runs-{source_instance_id}",
            "source_instance_id": source_instance_id,
            "observations": redact_sensitive_values(observations),
            "canaries": redact_sensitive_values(canaries),
            "status": "ok",
            "source": "service_client",
        }
        meta = {
            **snapshot_meta(snapshot_at),
            "status": "ok",
            "source": "service_client",
            "surfaces": {
                "data_source_runs": {
                    "status": "ok",
                    "source": "service_client",
                }
            },
        }
        return {"data": data, "meta": meta}

    @router.get(
        "/bff/management/data-sources/{source_instance_id}/receipts",
        response_model=DataSourceReceiptsEnvelope,
    )
    def bff_management_data_source_receipts(
        source_instance_id: str,
        limit: int = Query(default=50, ge=1, le=200),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """GET /bff/management/data-sources/{source_instance_id}/receipts: Immutable command receipts."""
        identity = extract_identity(authorization)
        require_read_role(identity)

        snapshot_at = utc_now()
        client = _client_getter()

        try:
            resp = client.list_source_receipts(source_instance_id, limit=limit)
            receipts = list(resp.get("receipts") or [])
        except SourceManagementClientError as exc:
            raise _map_client_error(exc)

        data = {
            "id": f"source-receipts-{source_instance_id}",
            "source_instance_id": source_instance_id,
            "receipts": redact_sensitive_values(receipts),
            "count": len(receipts),
            "status": "ok",
            "source": "service_client",
        }
        meta = {
            **snapshot_meta(snapshot_at),
            "status": "ok",
            "source": "service_client",
            "surfaces": {
                "data_source_receipts": {
                    "status": "ok",
                    "source": "service_client",
                }
            },
        }
        return {"data": data, "meta": meta}

    @router.get(
        "/bff/management/source-commands/{receipt_id}",
        response_model=SourceCommandReceiptEnvelope,
    )
    def bff_management_source_command_receipt(
        receipt_id: str,
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """GET /bff/management/source-commands/{receipt_id}: Command receipt status."""
        identity = extract_identity(authorization)
        require_read_role(identity)

        snapshot_at = utc_now()
        client = _client_getter()

        try:
            resp = client.get_command_receipt(receipt_id)
            receipt = resp.get("receipt") or resp
        except SourceManagementClientError as exc:
            raise _map_client_error(exc)

        data = {
            "id": f"command-receipt-{receipt_id}",
            "receipt_id": receipt_id,
            "receipt": redact_sensitive_values(receipt),
            "status": "ok",
            "source": "service_client",
        }
        meta = {
            **snapshot_meta(snapshot_at),
            "status": "ok",
            "source": "service_client",
            "surfaces": {
                "source_commands": {
                    "status": "ok",
                    "source": "service_client",
                }
            },
        }
        return {"data": data, "meta": meta}

    # -------------------------------------------------------------------------
    # COMMAND HELPER & WRITE ROUTES (SD-SRCM-03 §5.2 & §5.3)
    # -------------------------------------------------------------------------

    def _execute_bff_source_command(
        *,
        command_type: str,
        source_instance_id: str,
        expected_revision: Optional[int],
        reason: str,
        confirmation: Optional[bool] = False,
        parameters: Dict[str, Any],
        trace_id: Optional[str] = None,
        idempotency_key: Optional[str],
        authorization: Optional[str],
    ) -> Dict[str, Any]:
        # 1. RBAC
        identity = extract_identity(authorization)
        _operator_role_check(identity)

        # 1b. Kill switch (fail-closed, read per request) before anything reaches source-ingest
        if not bff_source_commands_enabled():
            raise _error_handler(
                status_code=503,
                code="DEPENDENCY_UNAVAILABLE",
                message=SOURCE_COMMANDS_DISABLED_MESSAGE,
                reason=SOURCE_COMMANDS_DISABLED_REASON,
                details_extra={"switch": BFF_SOURCE_COMMANDS_FLAG},
            )

        # 2. Idempotency key check
        clean_idempotency_key = str(idempotency_key or "").strip()
        if not clean_idempotency_key:
            raise _error_handler(
                status_code=400,
                code="VALIDATION_FAILED",
                message="Idempotency-Key header is required for source management commands",
                reason="missing_idempotency_key",
            )

        # 3. Reason check
        clean_reason = str(reason or "").strip()
        if not clean_reason:
            raise _error_handler(
                status_code=400,
                code="VALIDATION_FAILED",
                message="reason must not be empty",
                reason="missing_reason",
            )

        # 4. Confirmation check for enable, replace, retire
        if command_type in ("enable", "replace", "retire") and confirmation is not True:
            raise _error_handler(
                status_code=412,
                code="PRECONDITION_FAILED",
                message=f"Explicit confirmation is required for command '{command_type}'",
                reason="confirmation_required",
            )

        # 5. Expected revision check
        if command_type != "create":
            if expected_revision is None or expected_revision < 1:
                raise _error_handler(
                    status_code=400,
                    code="VALIDATION_FAILED",
                    message="expectedRevision is required and must be >= 1",
                    reason="missing_expected_revision",
                )

        # 6. Inline secret check
        try:
            assert_no_raw_secrets(parameters)
        except ValueError as exc:
            raise _error_handler(
                status_code=400,
                code="VALIDATION_FAILED",
                message=str(exc),
                reason="raw_secret_forbidden",
            )

        # 7. Check allowedActions & stale revision on instance before executing
        client = _client_getter()
        if not client.configured:
            raise _error_handler(
                status_code=503,
                code="DEPENDENCY_UNAVAILABLE",
                message="Source ingest service is not configured",
                reason="service_not_configured",
            )

        if command_type != "create":
            try:
                source_data = client.get_source(source_instance_id)
            except SourceManagementClientError as exc:
                raise _map_client_error(exc)

            inst = source_data.get("source") or {}
            des = source_data.get("desired") or {}
            obs = source_data.get("observed") or {}
            curr_rev = inst.get("revision") or des.get("revision") or 1
            if expected_revision is not None and expected_revision != curr_rev:
                raise _error_handler(
                    status_code=409,
                    code="STALE_REVISION",
                    message=f"STALE_REVISION: Expected revision {expected_revision} != current revision {curr_rev}",
                    reason="stale_revision",
                )

            def_id = str(des.get("definition_id") or inst.get("definition_id") or "")
            defn: Dict[str, Any] = {}
            if def_id:
                try:
                    def_resp = client.get_connector_definition(def_id)
                    defn = def_resp.get("definition") or {}
                except Exception:
                    pass

            actions = calculate_source_allowed_actions(defn, inst, des, obs)
            action_map = {
                "validate": "canValidate",
                "canary": "canCanary",
                "enable": "canEnable",
                "disable": "canDisable",
                "degrade": "canDegrade",
                "resume": "canResume",
                "change_schedule": "canChangeSchedule",
                "replace": "canReplace",
                "retire": "canRetire",
            }
            flag = action_map.get(command_type)
            if flag and not actions.get(flag):
                reasons = ", ".join(actions.get("blockedReasons") or []) or "action not permitted by current lifecycle"
                raise _error_handler(
                    status_code=412,
                    code="PRECONDITION_FAILED",
                    message=f"PRECONDITION_FAILED: Command '{command_type}' is not allowed for source {source_instance_id}: {reasons}",
                    reason="action_not_allowed",
                    details_extra={"blocked_reasons": actions.get("blockedReasons") or []},
                )

        # 8. Dispatch command to source-ingest service with service authentication
        actor_id = str(
            getattr(identity, "operator_id", None)
            or getattr(identity, "user_id", None)
            or (identity.get("actor_id") if isinstance(identity, dict) else "operator")
        )
        actor_roles = list(
            getattr(identity, "roles", None)
            or (identity.get("roles") if isinstance(identity, dict) else ["operator"])
        )

        cmd_payload = {
            "command_id": f"srcmd-{uuid.uuid4().hex[:12]}",
            "idempotency_key": clean_idempotency_key,
            "command_type": command_type,
            "source_instance_id": source_instance_id,
            "expected_revision": expected_revision,
            "actor": {
                "actor_id": actor_id,
                "actor_type": "operator",
                "roles": actor_roles,
            },
            "reason": clean_reason,
            "parameters": parameters,
            "trace_id": trace_id,
        }

        try:
            res = client.execute_command(cmd_payload, idempotency_key=clean_idempotency_key)
        except SourceManagementClientError as exc:
            raise _map_client_error(exc)

        _DATA_SOURCES_SUMMARY_CACHE.clear()

        receipt = res.get("receipt") or res
        receipt_redacted = redact_sensitive_values(receipt)
        receipt_id = receipt_redacted.get("receipt_id") or "unknown"
        snapshot_at = utc_now()

        return {
            "data": {
                "id": f"command-receipt-{receipt_id}",
                "receipt_id": receipt_id,
                "receipt": receipt_redacted,
                "status": "ok",
                "source": "service_client",
            },
            "meta": {
                **snapshot_meta(snapshot_at),
                "status": "ok",
                "source": "service_client",
                "surfaces": {
                    "source_commands": {
                        "status": "ok",
                        "source": "service_client",
                    }
                },
            },
        }

    @router.post(
        "/bff/management/data-sources",
        status_code=status.HTTP_202_ACCEPTED,
        response_model=SourceCommandReceiptEnvelope,
    )
    def bff_create_data_source(
        body: CreateDataSourceRequest = Body(...),
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """POST /bff/management/data-sources: Create a new configured_disabled data source."""
        params = body.model_dump(by_alias=False, exclude_none=True)
        source_instance_id = str(params.pop("source_instance_id"))
        reason = str(params.pop("reason", "Operator create data source"))
        trace_id = params.pop("trace_id", None)

        return _execute_bff_source_command(
            command_type="create",
            source_instance_id=source_instance_id,
            expected_revision=None,
            reason=reason,
            parameters=params,
            trace_id=trace_id,
            idempotency_key=idempotency_key,
            authorization=authorization,
        )

    @router.post(
        "/bff/management/data-sources/{source_instance_id}/actions/validate",
        status_code=status.HTTP_202_ACCEPTED,
        response_model=SourceCommandReceiptEnvelope,
    )
    def bff_validate_data_source(
        source_instance_id: str,
        body: ActionCommandRequest = Body(...),
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """POST /bff/management/data-sources/{source_instance_id}/actions/validate"""
        return _execute_bff_source_command(
            command_type="validate",
            source_instance_id=source_instance_id,
            expected_revision=body.expected_revision,
            reason=body.reason,
            parameters=body.parameters or {},
            trace_id=body.trace_id,
            idempotency_key=idempotency_key,
            authorization=authorization,
        )

    @router.post(
        "/bff/management/data-sources/{source_instance_id}/actions/canary",
        status_code=status.HTTP_202_ACCEPTED,
        response_model=SourceCommandReceiptEnvelope,
    )
    def bff_canary_data_source(
        source_instance_id: str,
        body: ActionCommandRequest = Body(...),
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """POST /bff/management/data-sources/{source_instance_id}/actions/canary"""
        return _execute_bff_source_command(
            command_type="canary",
            source_instance_id=source_instance_id,
            expected_revision=body.expected_revision,
            reason=body.reason,
            parameters=body.parameters or {},
            trace_id=body.trace_id,
            idempotency_key=idempotency_key,
            authorization=authorization,
        )

    @router.post(
        "/bff/management/data-sources/{source_instance_id}/actions/enable",
        status_code=status.HTTP_202_ACCEPTED,
        response_model=SourceCommandReceiptEnvelope,
    )
    def bff_enable_data_source(
        source_instance_id: str,
        body: ActionCommandRequest = Body(...),
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """POST /bff/management/data-sources/{source_instance_id}/actions/enable"""
        return _execute_bff_source_command(
            command_type="enable",
            source_instance_id=source_instance_id,
            expected_revision=body.expected_revision,
            reason=body.reason,
            confirmation=body.confirmation,
            parameters=body.parameters or {},
            trace_id=body.trace_id,
            idempotency_key=idempotency_key,
            authorization=authorization,
        )

    @router.post(
        "/bff/management/data-sources/{source_instance_id}/actions/disable",
        status_code=status.HTTP_202_ACCEPTED,
        response_model=SourceCommandReceiptEnvelope,
    )
    def bff_disable_data_source(
        source_instance_id: str,
        body: ActionCommandRequest = Body(...),
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """POST /bff/management/data-sources/{source_instance_id}/actions/disable"""
        return _execute_bff_source_command(
            command_type="disable",
            source_instance_id=source_instance_id,
            expected_revision=body.expected_revision,
            reason=body.reason,
            parameters=body.parameters or {},
            trace_id=body.trace_id,
            idempotency_key=idempotency_key,
            authorization=authorization,
        )

    @router.post(
        "/bff/management/data-sources/{source_instance_id}/actions/degrade",
        status_code=status.HTTP_202_ACCEPTED,
        response_model=SourceCommandReceiptEnvelope,
    )
    def bff_degrade_data_source(
        source_instance_id: str,
        body: ActionCommandRequest = Body(...),
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """POST /bff/management/data-sources/{source_instance_id}/actions/degrade"""
        return _execute_bff_source_command(
            command_type="degrade",
            source_instance_id=source_instance_id,
            expected_revision=body.expected_revision,
            reason=body.reason,
            parameters=body.parameters or {},
            trace_id=body.trace_id,
            idempotency_key=idempotency_key,
            authorization=authorization,
        )

    @router.post(
        "/bff/management/data-sources/{source_instance_id}/actions/resume",
        status_code=status.HTTP_202_ACCEPTED,
        response_model=SourceCommandReceiptEnvelope,
    )
    def bff_resume_data_source(
        source_instance_id: str,
        body: ActionCommandRequest = Body(...),
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """POST /bff/management/data-sources/{source_instance_id}/actions/resume"""
        return _execute_bff_source_command(
            command_type="resume",
            source_instance_id=source_instance_id,
            expected_revision=body.expected_revision,
            reason=body.reason,
            parameters=body.parameters or {},
            trace_id=body.trace_id,
            idempotency_key=idempotency_key,
            authorization=authorization,
        )

    @router.put(
        "/bff/management/data-sources/{source_instance_id}/schedule",
        status_code=status.HTTP_202_ACCEPTED,
        response_model=SourceCommandReceiptEnvelope,
    )
    def bff_change_schedule_data_source(
        source_instance_id: str,
        body: ChangeScheduleRequest = Body(...),
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """PUT /bff/management/data-sources/{source_instance_id}/schedule"""
        return _execute_bff_source_command(
            command_type="change_schedule",
            source_instance_id=source_instance_id,
            expected_revision=body.expected_revision,
            reason=body.reason,
            parameters={"schedule": body.schedule},
            trace_id=body.trace_id,
            idempotency_key=idempotency_key,
            authorization=authorization,
        )

    @router.post(
        "/bff/management/data-sources/{source_instance_id}/actions/replace",
        status_code=status.HTTP_202_ACCEPTED,
        response_model=SourceCommandReceiptEnvelope,
    )
    def bff_replace_data_source(
        source_instance_id: str,
        body: ReplaceDataSourceRequest = Body(...),
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """POST /bff/management/data-sources/{source_instance_id}/actions/replace"""
        return _execute_bff_source_command(
            command_type="replace",
            source_instance_id=source_instance_id,
            expected_revision=body.expected_revision,
            reason=body.reason,
            confirmation=body.confirmation,
            parameters={"replacement_source_id": body.replacement_source_id},
            trace_id=body.trace_id,
            idempotency_key=idempotency_key,
            authorization=authorization,
        )

    @router.post(
        "/bff/management/data-sources/{source_instance_id}/actions/retire",
        status_code=status.HTTP_202_ACCEPTED,
        response_model=SourceCommandReceiptEnvelope,
    )
    def bff_retire_data_source(
        source_instance_id: str,
        body: RetireDataSourceRequest = Body(...),
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """POST /bff/management/data-sources/{source_instance_id}/actions/retire"""
        return _execute_bff_source_command(
            command_type="retire",
            source_instance_id=source_instance_id,
            expected_revision=body.expected_revision,
            reason=body.reason,
            confirmation=body.confirmation,
            parameters={},
            trace_id=body.trace_id,
            idempotency_key=idempotency_key,
            authorization=authorization,
        )

    return router
