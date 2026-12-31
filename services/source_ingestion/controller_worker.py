"""Supervised desired-state reconciler and scheduler for source ingestion."""

from __future__ import annotations

import asyncio
import fcntl
import importlib
import json
import os
import re
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence
from uuid import uuid4

from .controller_state import (
    ControllerState,
    ControllerStateError,
    ControllerStateStore,
    parse_utc,
    summarize_actual_readback,
    summarize_schedule,
    utc_now,
)
from .controller_auth import load_controller_token
from .chip_publication_schedule import (
    CHIP_PUBLICATION_SCHEDULES,
    evaluate_chip_record_session,
    FINMIND_FUNDAMENTAL_PUBLICATION_DATASETS,
    finmind_fundamental_publication_fresh,
    is_company_profile_connector,
    latest_closed_trading_session,
)
from .connectors.collector_bundle import (
    COLLECTOR_REQUEST_READ_BUDGET_SECONDS,
    LATEST_CLOSE_PERSISTED_ROWS_PER_PULL,
)
from .connectors.agora_owner import (
    AGORA_PLATFORM_HOLDER_ID,
    AGORA_PLATFORM_SOURCE_CONNECTOR_ID,
    AGORA_PLATFORM_SOURCE_DATASET,
    load_agora_platform_source_desired_state,
)
from .connectors.base import SourceEvidenceError
from .connector_definitions import TW_CHIP_REFRESH_PROFILES


DEFAULT_DESIRED_STATE_PATH = Path(__file__).with_name("default_desired_state.json")
LOOP_ID = "source_ingestion"
NON_TERMINAL_TRUTH_LEVEL = "scheduled_tick"
RECONCILE_ONLY_MODE = "reconcile_only"
RECONCILE_AND_PULL_MODE = "reconcile_and_pull"
CONTROLLER_MODES = frozenset({RECONCILE_ONLY_MODE, RECONCILE_AND_PULL_MODE})
# Continuous loop that pulls only registered Collector bundle connectors on their
# own cadence. Deliberately outside CONTROLLER_MODES: the finite one-shot entry
# (run_controller_once / scheduler_once) must never accept it.
COLLECTOR_STEADY_PULL_MODE = "collector_steady_pull"
STEADY_PULLS_PER_REQUEST = 1
# Server-side bound of one steady run-scheduled request: the Collector read budget, the
# persistence of at most LATEST_CLOSE_PERSISTED_ROWS_PER_PULL rows (hosted: ~9s for 256 rows),
# and the search notify (<=5s). Hosted observed 29-31s, so the RPC timeout carries 2x headroom.
STEADY_PULL_POST_PROCESS_SECONDS_PER_ROW = 0.05
STEADY_PULL_SEARCH_NOTIFY_SECONDS = 5.0
STEADY_PULL_HEADROOM_FACTOR = 2.0
STEADY_PULL_SERVER_BOUND_SECONDS = (
    COLLECTOR_REQUEST_READ_BUDGET_SECONDS
    + LATEST_CLOSE_PERSISTED_ROWS_PER_PULL * STEADY_PULL_POST_PROCESS_SECONDS_PER_ROW
    + STEADY_PULL_SEARCH_NOTIFY_SECONDS
)
STEADY_PULL_RPC_TIMEOUT_SECONDS = STEADY_PULL_SERVER_BOUND_SECONDS * STEADY_PULL_HEADROOM_FACTOR
# Reconcile hosted observed 16-30s; 2x headroom over the slowest observation.
STEADY_RECONCILE_OBSERVED_MAX_SECONDS = 30.0
STEADY_RECONCILE_RPC_TIMEOUT_SECONDS = STEADY_RECONCILE_OBSERVED_MAX_SECONDS * STEADY_PULL_HEADROOM_FACTOR
CONFIGURABLE_CONTROLLER_MODES = CONTROLLER_MODES | {COLLECTOR_STEADY_PULL_MODE}
UNRESOLVED_FRONTIER_STATUSES = frozenset({"queued", "retry", "running"})
MAX_EXPLICIT_FRONTIER_RECOVERY_ITEMS = 100
CADENCE_SOURCE_AGE_LIMIT_SECONDS = {
    "realtime": 300,
    "minutely": 300,
    "hourly": 7200,
    "daily": 864000,
    "weekly": 1209600,
}


class ControllerTickError(RuntimeError):
    def __init__(self, stage: str, message: str, **context: Any) -> None:
        super().__init__(message)
        self.stage = stage
        self.context = context


class LoopControllerWriterLike(Protocol):
    async def record_heartbeat(self, loop_id: str, truth_level: str = "scheduled_tick", **kwargs: Any) -> None: ...
    async def record_tick(self, loop_id: str, truth_level: str = "scheduled_tick", **kwargs: Any) -> None: ...
    async def record_success(self, loop_id: str, truth_level: str = "scheduled_tick", **kwargs: Any) -> None: ...
    async def record_failure(self, loop_id: str, reason: str, truth_level: str = "scheduled_tick", **kwargs: Any) -> None: ...
    async def record_repair(self, loop_id: str, reason: str, truth_level: str = "scheduled_tick", **kwargs: Any) -> None: ...


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    value = int(os.getenv(name, str(default)))
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


def _env_csv(name: str) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            value
            for value in (item.strip() for item in str(os.getenv(name) or "").split(","))
            if value
        )
    )


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value: Any) -> str:
    return sha256(_canonical_json(value).encode("utf-8")).hexdigest()


HTTP_ERROR_DETAIL_LIMIT = 500


def _http_error_detail(exc: urllib.error.HTTPError, *, bearer_token: str | None = None) -> str:
    """The response's reason text, bounded; never a header, never the bearer token.

    A JSON body's ``detail`` is used when present; any other body (not JSON, or JSON
    without ``detail``) is used as text. Reading the body can fail; that is reported, not raised.
    """

    try:
        raw = exc.read(HTTP_ERROR_DETAIL_LIMIT * 8).decode("utf-8", errors="replace")
    except Exception as read_error:  # noqa: BLE001 - diagnosis must not mask the HTTP failure
        return f"<response body unreadable: {type(read_error).__name__}>"
    text = raw.strip()
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    if isinstance(parsed, Mapping) and "detail" in parsed:
        detail = parsed["detail"]
        text = detail if isinstance(detail, str) else _canonical_json(detail)
    if bearer_token:
        text = text.replace(bearer_token, "[redacted]")
    text = " ".join(text.split()) or "<empty response body>"
    return text[:HTTP_ERROR_DETAIL_LIMIT]


def _request_json(
    url: str,
    *,
    method: str = "GET",
    payload: Mapping[str, Any] | None = None,
    bearer_token: str | None = None,
    timeout_seconds: float = 30.0,
    allow_list: bool = False,
) -> Any:
    body = _canonical_json(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        raise ControllerTickError(
            "controller",
            f"HTTPError: {exc}: {_http_error_detail(exc, bearer_token=bearer_token)}",
            http_status=exc.code,
        ) from exc
    parsed = json.loads(raw) if raw else {}
    if allow_list:
        if not isinstance(parsed, (dict, list)):
            raise ControllerTickError("http_contract", f"expected JSON object or list from {url}")
    else:
        if not isinstance(parsed, dict):
            raise ControllerTickError("http_contract", f"expected JSON object from {url}")
    return parsed


def run_schedule_tick(
    *,
    api_url: str,
    max_concurrency: int,
    timeout_seconds: float = 30.0,
    force_connector_ids: Sequence[str] | None = None,
    exclusive_connector_ids: Sequence[str] | None = None,
    controller_token: str | None = None,
) -> dict[str, Any]:
    payload = {
        "max_concurrency": max_concurrency,
        "force_connector_ids": sorted(set(force_connector_ids or ())),
        "exclusive_connector_ids": sorted(set(exclusive_connector_ids or ())),
    }
    return _request_json(
        api_url.rstrip("/") + "/api/source-ingest/run-scheduled",
        method="POST",
        payload=payload,
        bearer_token=controller_token,
        timeout_seconds=timeout_seconds,
    )


_RETENTION_LAST_DAY: dict[str, str] = {}


def run_retention_sweep(*, api_url: str, controller_token: str | None, timeout_seconds: float = 30.0,
                        today: str | None = None) -> dict[str, Any]:
    """SOURCE-RETENTION-SWEEPER-20261118-R2: the sweeper rides the existing controller tick (no second scheduler).

    Called at most once per Taipei day from here (and once per trading day by the sweeper itself); a failure is
    returned as data and never fails the tick. Dry run unless the service has the named setting."""
    from datetime import timedelta

    day = today or datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    if _RETENTION_LAST_DAY.get(api_url) == day:
        return {"called": False, "reason": "already_called_today"}
    try:
        result = _request_json(
            api_url.rstrip("/") + "/api/source-ingest/retention/run",
            method="POST", payload={}, bearer_token=controller_token, timeout_seconds=timeout_seconds,
        )
    except Exception as exc:  # noqa: BLE001 - retention must never fail the ingest tick
        return {"called": True, "ok": False, "reason": f"{type(exc).__name__}: {exc}"[:200]}
    _RETENTION_LAST_DAY[api_url] = day
    return {"called": True, "ok": True, "ran": bool(result.get("ran")), "status": result.get("status") or result.get("reason"),
            "mode": result.get("mode")}


def _load_bearer_token() -> str | None:
    token_file = str(os.getenv("SOURCE_INGEST_DESIRED_STATE_BEARER_TOKEN_FILE") or "").strip()
    if token_file:
        try:
            token = Path(token_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ControllerTickError("desired_state_auth", "desired-state bearer token file is unreadable") from exc
        if not token:
            raise ControllerTickError("desired_state_auth", "desired-state bearer token file is empty")
        return token
    return str(os.getenv("SOURCE_INGEST_DESIRED_STATE_BEARER_TOKEN") or "").strip() or None


def _normalize_persona(raw: Mapping[str, Any]) -> dict[str, Any]:
    persona = dict(raw)
    if not persona.get("persona_id") and persona.get("id"):
        persona["persona_id"] = persona["id"]
    persona_id = str(persona.get("persona_id") or "").strip()
    if not persona_id:
        raise ControllerTickError("desired_state_validate", "persona desired state is missing persona_id")
    if "required_data_sources" not in persona:
        raise ControllerTickError(
            "desired_state_validate",
            f"persona {persona_id} must explicitly contain required_data_sources",
        )
    requirements = persona["required_data_sources"]
    if not isinstance(requirements, list):
        raise ControllerTickError(
            "desired_state_validate",
            f"persona {persona_id} required_data_sources must be a list",
        )
    normalized_requirements: list[dict[str, Any]] = []
    seen_requirements: set[str] = set()
    for index, requirement in enumerate(requirements):
        if not isinstance(requirement, Mapping):
            raise ControllerTickError(
                "desired_state_validate",
                f"persona {persona_id} required_data_sources[{index}] must be an object",
            )
        normalized = dict(requirement)
        key = _canonical_json(normalized)
        if key in seen_requirements:
            raise ControllerTickError(
                "desired_state_validate",
                f"persona {persona_id} contains a duplicate data requirement",
            )
        seen_requirements.add(key)
        normalized_requirements.append(normalized)
    persona["required_data_sources"] = normalized_requirements
    return persona


def _personas_from_payload(payload: Any) -> tuple[dict[str, Any], ...]:
    candidates: Any = payload
    if isinstance(payload, Mapping):
        for key in ("personas", "data", "items"):
            if isinstance(payload.get(key), list):
                candidates = payload[key]
                break
    if not isinstance(candidates, list):
        raise ControllerTickError("desired_state_validate", "desired-state payload must contain a persona list")
    personas_list: list[dict[str, Any]] = []
    seen_persona_ids: set[str] = set()
    for index, item in enumerate(candidates):
        if not isinstance(item, Mapping):
            raise ControllerTickError(
                "desired_state_validate",
                f"desired-state personas[{index}] must be an object",
            )
        persona = _normalize_persona(item)
        persona_id = str(persona["persona_id"])
        # Only the deployment's platform_sources may bind the internal owner adapter.
        if persona_id.strip() == AGORA_PLATFORM_HOLDER_ID:
            raise ControllerTickError("desired_state_validate", "reserved Agora platform holder")
        for req in persona["required_data_sources"]:
            candidates = req.get("connector_candidates", [])
            if not isinstance(candidates, list):
                raise ControllerTickError("desired_state_validate", "connector_candidates must be a list")
            if (str(req.get("dataset")).strip().lower() == AGORA_PLATFORM_SOURCE_DATASET
                    or any(str(c).strip() == AGORA_PLATFORM_SOURCE_CONNECTOR_ID for c in candidates)):
                raise ControllerTickError("desired_state_validate", "Agora platform binding is deployment-only")
        if persona_id in seen_persona_ids:
            raise ControllerTickError("desired_state_validate", f"duplicate persona_id in desired state: {persona_id}")
        seen_persona_ids.add(persona_id)
        personas_list.append(persona)
    personas = tuple(personas_list)
    return personas


DEPLOYMENT_REQUIREMENT_HOLDER_ID = "persona-source-ingest-public-market"


def _is_active_persona(persona: Mapping[str, Any]) -> bool:
    lifecycle = str(persona.get("lifecycle_state") or persona.get("state") or "").strip().lower()
    status = str(persona.get("status") or "active").strip().lower()
    return lifecycle != "retired" and status not in {"retired", "archived"}


def _is_requirement_held(req: Mapping[str, Any], held_reqs: Sequence[Mapping[str, Any]]) -> bool:
    req_market = str(req.get("market") or "").strip().upper()
    req_dataset = str(req.get("dataset") or "").strip().lower()
    req_cadence = str(req.get("cadence") or "").strip().lower()
    req_class = str(req.get("source_class") or "").strip().lower()
    req_cands = {str(c).strip() for c in (req.get("connector_candidates") or [])}
    req_gates = {str(g).strip() for g in (req.get("policy_gates") or [])}
    for h in held_reqs:
        if (
            str(h.get("market") or "").strip().upper() == req_market
            and str(h.get("dataset") or "").strip().lower() == req_dataset
            and str(h.get("cadence") or "").strip().lower() == req_cadence
            and str(h.get("source_class") or "").strip().lower() == req_class
        ):
            h_cands = [str(c).strip() for c in (h.get("connector_candidates") or [])]
            if h_cands and all(c in req_cands for c in h_cands):
                if req_gates.issubset({str(g).strip() for g in (h.get("policy_gates") or [])}):
                    return True
    return False


def load_desired_state(*, timeout_seconds: float = 30.0) -> tuple[tuple[dict[str, Any], ...], dict[str, Any]]:
    configured_path = str(os.getenv("SOURCE_INGEST_DESIRED_STATE_PATH") or "").strip()
    path = Path(configured_path) if configured_path else DEFAULT_DESIRED_STATE_PATH
    try:
        static_payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ControllerTickError("desired_state_read", f"desired-state file is unreadable: {path}") from exc
    static_authority = str(static_payload.get("authority") or f"file://{path}") if isinstance(static_payload, Mapping) else f"file://{path}"
    platform_sources = ()
    if isinstance(static_payload, Mapping) and "platform_sources" in static_payload:
        try:
            platform_sources = tuple(load_agora_platform_source_desired_state(payload=static_payload))
        except SourceEvidenceError as exc:
            raise ControllerTickError("desired_state_validate", "invalid platform_sources declaration") from exc
        if not any(key in static_payload for key in ("personas", "data", "items")):
            static_payload = []
    default_personas = _personas_from_payload(static_payload)

    url = str(os.getenv("SOURCE_INGEST_DESIRED_STATE_URL") or "").strip()
    if url:
        try:
            owner_payload = _request_json(
                url,
                bearer_token=_load_bearer_token(),
                timeout_seconds=timeout_seconds,
                allow_list=True,
            )
            if isinstance(owner_payload, Mapping) and "platform_sources" in owner_payload:
                raise ControllerTickError("desired_state_validate", "platform_sources is deployment-only")
            owner_personas = _personas_from_payload(owner_payload)
        except ControllerTickError as exc:
            raise ControllerTickError("persona_owner_read", f"persona owner read failed: {exc}") from exc
        except Exception as exc:
            raise ControllerTickError("persona_owner_read", f"persona owner read failed: {exc}") from exc

        active_personas = [p for p in owner_personas if _is_active_persona(p)]
        combined: list[dict[str, Any]] = [dict(p) for p in default_personas]
        if not combined and any(
            str(req.get("source_class")).strip().lower() == "live_pull"
            for p in active_personas for req in p["required_data_sources"]
        ):
            combined.append({"persona_id": DEPLOYMENT_REQUIREMENT_HOLDER_ID, "required_data_sources": []})
        holder_idx = next(
            (i for i, p in enumerate(combined) if str(p.get("persona_id")) == DEPLOYMENT_REQUIREMENT_HOLDER_ID),
            0 if combined else None,
        )
        if holder_idx is not None:
            holder = dict(combined[holder_idx])
            holder_reqs = [dict(r) for r in (holder.get("required_data_sources") or [])]
            for p in active_personas:
                for req in (p.get("required_data_sources") or []):
                    if not isinstance(req, Mapping):
                        continue
                    if str(req.get("source_class") or "").strip().lower() != "live_pull":
                        continue
                    if not _is_requirement_held(req, holder_reqs):
                        holder_reqs.append(dict(req))
            holder["required_data_sources"] = holder_reqs
            combined[holder_idx] = holder
        personas = tuple(combined)
        authority = url.split("?", 1)[0]
        transport = "https" if url.startswith("https://") else "internal_http"
    else:
        personas = default_personas
        authority = static_authority
        transport = "deployment_file"

    # Append only after the owner merge. The platform holder must never be
    # selected as a fallback for a public requirement, even in a platform-only file.
    personas += platform_sources
    return personas, {
        "authority": authority,
        "transport": transport,
        "sha256": _digest(list(personas)),
        "persona_count": len(personas),
        "requirement_count": sum(len(persona.get("required_data_sources") or []) for persona in personas),
        "read_at": utc_now(),
    }


def reconcile_desired_state(
    *,
    api_url: str,
    personas: Sequence[Mapping[str, Any]],
    desired_state_sha256: str | None = None,
    source_authority: str | None = None,
    controller_token: str,
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    expected_sha256 = desired_state_sha256 or _digest(list(personas))
    response = _request_json(
        api_url.rstrip("/") + "/api/source-ingest/persona-source-provisioning/reconcile",
        method="POST",
        payload={
            "personas": list(personas),
            "authoritative_snapshot": True,
            "desired_state_sha256": expected_sha256,
            "source_authority": source_authority,
            "dry_run": False,
        },
        bearer_token=controller_token,
        timeout_seconds=timeout_seconds,
    )
    summary = response.get("summary")
    if not isinstance(summary, Mapping):
        raise ControllerTickError("reconcile_contract", "reconcile response is missing summary", reconcile=response)
    if response.get("desired_state_sha256") != expected_sha256:
        raise ControllerTickError(
            "reconcile_contract",
            "reconcile response desired-state digest does not match the admitted snapshot",
            reconcile=response,
        )
    if not isinstance(response.get("pre_readback"), Mapping) or not isinstance(response.get("post_readback"), Mapping):
        raise ControllerTickError(
            "reconcile_contract",
            "reconcile response is missing authoritative pre/post readback",
            reconcile=response,
        )
    conflicts = int(summary.get("conflicts") or 0)
    unsupported = int(summary.get("unsupported") or 0)
    if conflicts or unsupported:
        raise ControllerTickError(
            "reconcile",
            f"desired-state reconcile failed closed: conflicts={conflicts} unsupported={unsupported}",
            reconcile=response,
        )
    accepted_snapshot = response.get("accepted_requirement_snapshot")
    post_snapshot = response.get("post_readback", {}).get("requirement_snapshot")
    if (
        not isinstance(accepted_snapshot, Mapping)
        or accepted_snapshot.get("desired_state_sha256") != expected_sha256
        or accepted_snapshot.get("authoritative") is not True
        or not isinstance(post_snapshot, Mapping)
        or post_snapshot.get("sequence") != accepted_snapshot.get("sequence")
        or post_snapshot.get("desired_state_sha256") != expected_sha256
    ):
        raise ControllerTickError(
            "reconcile_contract",
            "reconcile response did not durably accept the authoritative requirement snapshot",
            reconcile=response,
        )
    requirement_count = sum(
        len(persona.get("required_data_sources") or [])
        for persona in personas
        if isinstance(persona, Mapping)
    )
    live_binding_count = sum(
        1
        for persona in personas
        if isinstance(persona, Mapping)
        for requirement in (persona.get("required_data_sources") or [])
        if isinstance(requirement, Mapping) and requirement.get("source_class") in {"live_pull", "live_push"}
    )
    if requirement_count and not live_binding_count:
        raise ControllerTickError(
            "reconcile",
            "authoritative desired state contains no live source binding; seed-only state is not terminal proof",
            reconcile=response,
        )
    return response


def _connector_ids(reconcile: Mapping[str, Any]) -> list[str]:
    values: set[str] = set()
    for result in reconcile.get("results") or []:
        if not isinstance(result, Mapping):
            continue
        for action in result.get("actions") or []:
            if isinstance(action, Mapping) and action.get("connector_id") and action.get("status") != "skipped":
                values.add(str(action["connector_id"]))
    return sorted(values)


def _mutated_connector_ids(reconcile: Mapping[str, Any]) -> list[str]:
    values: set[str] = set()
    for result in reconcile.get("results") or []:
        if not isinstance(result, Mapping):
            continue
        for action in result.get("actions") or []:
            if (
                isinstance(action, Mapping)
                and action.get("connector_id")
                and action.get("status") == "mutated"
            ):
                values.add(str(action["connector_id"]))
    return sorted(values)


def read_actual_state(*, api_url: str, timeout_seconds: float = 30.0) -> dict[str, Any]:
    return _request_json(
        api_url.rstrip("/") + "/api/source-ingest/controller/readback",
        timeout_seconds=timeout_seconds,
    )


def read_actual_state_with_fetch_bindings(*, api_url: str, timeout_seconds: float = 30.0) -> dict[str, Any]:
    """Controller readback plus each connector's persisted fetch mode/adapter from the registry.

    The controller readback omits the fetch config; the registry entry's fetch_policy is the
    existing read-only view of it. A connector absent from the registry gets no binding and
    therefore can never be admitted to a steady Collector pull.
    """

    actual = read_actual_state(api_url=api_url, timeout_seconds=timeout_seconds)
    registry = _request_json(api_url.rstrip("/") + "/api/source-ingest/registry", timeout_seconds=timeout_seconds)
    policies = {
        str(entry.get("connector_id") or ""): entry.get("fetch_policy")
        for entry in (registry.get("connectors") if isinstance(registry, Mapping) else None) or []
        if isinstance(entry, Mapping)
    }
    for item in actual.get("connectors") or []:
        if not isinstance(item, dict):
            continue
        policy = policies.get(str(item.get("connector_id") or ""))
        if isinstance(policy, Mapping):
            item["fetch_binding"] = {
                "mode": str(policy.get("mode") or ""),
                "adapter": str(policy.get("adapter") or ""),
            }
    return actual


def read_frontier_state(*, api_url: str, timeout_seconds: float = 30.0) -> tuple[dict[str, Any], ...]:
    """Read the authoritative crawl frontier without mutating it."""

    response = _request_json(
        api_url.rstrip("/") + "/api/source-ingest/frontier",
        timeout_seconds=timeout_seconds,
    )
    frontier = response.get("frontier")
    if not isinstance(frontier, list) or any(not isinstance(item, Mapping) for item in frontier):
        raise ControllerTickError(
            "frontier_recovery",
            "authoritative frontier response is malformed",
        )
    return tuple(dict(item) for item in frontier)


def recover_explicit_frontier(
    *,
    api_url: str,
    recovery_connector_ids: Sequence[str],
    allowed_pending_connector_ids: Sequence[str] = (),
    controller_token: str,
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    """Converge only an explicitly authorized authoritative frontier slice.

    Recovery never deletes frontier data and never widens a provider request:
    each already-persisted item is re-run through the normal scheduler with an
    exact one-connector exclusive allow-list. Any running, unclassified, or
    nonterminal item fails the controller tick closed.
    """

    recovery_ids = {
        str(connector_id).strip()
        for connector_id in recovery_connector_ids
        if str(connector_id).strip()
    }
    allowed_pending_ids = {
        str(connector_id).strip()
        for connector_id in allowed_pending_connector_ids
        if str(connector_id).strip()
    }
    if not recovery_ids:
        return {
            "status": "not_requested",
            "requested_connector_count": 0,
            "recovered_item_count": 0,
        }

    before = read_frontier_state(api_url=api_url, timeout_seconds=timeout_seconds)
    unresolved = [item for item in before if item.get("status") in UNRESOLVED_FRONTIER_STATUSES]
    running = [item for item in unresolved if item.get("status") == "running"]
    if running:
        raise ControllerTickError(
            "frontier_recovery",
            f"authoritative frontier has {len(running)} running item(s); refusing concurrent recovery",
            frontier_recovery={"running_count": len(running)},
        )

    unexpected = sorted(
        {
            str(item.get("connector_id") or "")
            for item in unresolved
            if str(item.get("connector_id") or "") not in recovery_ids | allowed_pending_ids
        }
    )
    if unexpected:
        raise ControllerTickError(
            "frontier_recovery",
            "authoritative frontier contains unresolved connectors outside the explicit recovery boundary: "
            + ", ".join(unexpected),
            frontier_recovery={"unexpected_connector_ids": unexpected},
        )

    targets = [
        item
        for item in unresolved
        if str(item.get("connector_id") or "") in recovery_ids
    ]
    if len(targets) > MAX_EXPLICIT_FRONTIER_RECOVERY_ITEMS:
        raise ControllerTickError(
            "frontier_recovery",
            f"explicit frontier recovery exceeds the {MAX_EXPLICIT_FRONTIER_RECOVERY_ITEMS}-item bound",
            frontier_recovery={"target_count": len(targets)},
        )
    invalid_targets = [
        item
        for item in targets
        if not str(item.get("frontier_id") or "")
        or not str(item.get("connector_id") or "")
        or item.get("status") not in {"queued", "retry"}
    ]
    if invalid_targets:
        raise ControllerTickError(
            "frontier_recovery",
            "explicit frontier recovery contains malformed or non-claimable items",
            frontier_recovery={"invalid_target_count": len(invalid_targets)},
        )

    before_projection = [
        {
            key: item.get(key)
            for key in (
                "frontier_id",
                "connector_id",
                "status",
                "attempts",
                "max_attempts",
                "available_at",
                "updated_at",
                "last_error",
            )
        }
        for item in targets
    ]
    receipts: list[dict[str, Any]] = []
    for target in targets:
        connector_id = str(target["connector_id"])
        frontier_id = str(target["frontier_id"])
        response = run_schedule_tick(
            api_url=api_url,
            max_concurrency=1,
            timeout_seconds=timeout_seconds,
            force_connector_ids=[connector_id],
            exclusive_connector_ids=[connector_id],
            controller_token=controller_token,
        )
        summary = response.get("summary")
        failed = response.get("failed")
        ran = response.get("ran")
        matching = [
            item
            for item in (ran if isinstance(ran, list) else [])
            if isinstance(item, Mapping)
            and item.get("connector_id") == connector_id
            and isinstance(item.get("frontier"), Mapping)
            and item["frontier"].get("frontier_id") == frontier_id
        ]
        if (
            not isinstance(summary, Mapping)
            or not isinstance(failed, list)
            or failed
            or int(summary.get("total_failed") or 0) != 0
            or int(summary.get("total_ran") or 0) != 1
            or len(matching) != 1
            or matching[0]["frontier"].get("status") != "done"
            or not isinstance(matching[0].get("run"), Mapping)
            or matching[0]["run"].get("status") != "completed"
        ):
            raise ControllerTickError(
                "frontier_recovery",
                f"explicit frontier recovery did not terminalize {frontier_id} for {connector_id}",
                frontier_recovery={
                    "connector_id": connector_id,
                    "frontier_id": frontier_id,
                    "schedule_summary": dict(summary) if isinstance(summary, Mapping) else None,
                    "failed": failed if isinstance(failed, list) else None,
                },
            )
        receipts.append(
            {
                "connector_id": connector_id,
                "frontier_id": frontier_id,
                "ingest_run_id": matching[0]["run"].get("ingest_run_id"),
            }
        )

    after = read_frontier_state(api_url=api_url, timeout_seconds=timeout_seconds)
    remaining = [
        item
        for item in after
        if item.get("status") in UNRESOLVED_FRONTIER_STATUSES
        and str(item.get("connector_id") or "") in recovery_ids
    ]
    unexpected_after = sorted(
        {
            str(item.get("connector_id") or "")
            for item in after
            if item.get("status") in UNRESOLVED_FRONTIER_STATUSES
            and str(item.get("connector_id") or "") not in allowed_pending_ids
        }
    )
    if remaining or unexpected_after:
        raise ControllerTickError(
            "frontier_recovery",
            "authoritative frontier did not converge inside the explicit recovery boundary",
            frontier_recovery={
                "remaining_count": len(remaining),
                "unexpected_connector_ids": unexpected_after,
            },
        )

    return {
        "status": "converged",
        "requested_connector_count": len(recovery_ids),
        "recovered_item_count": len(receipts),
        "before_sha256": _digest(before_projection),
        "receipts_sha256": _digest(receipts),
        "receipts": receipts,
    }


def _trusted_unresolved_dlq_count(actual: Mapping[str, Any]) -> int | None:
    expected_statuses = {
        "pending",
        "replayed",
        "duplicate_skipped",
        "replay_failed",
        "schema_rejected",
    }
    status_counts = actual.get("dlq_status_counts")
    pending_count = actual.get("pending_dlq_count")
    unresolved_count = actual.get("unresolved_dlq_count")
    total_count = actual.get("dlq_count")
    if (
        not isinstance(status_counts, Mapping)
        or set(status_counts) != expected_statuses
        or any(type(value) is not int or value < 0 for value in status_counts.values())
        or type(pending_count) is not int
        or type(unresolved_count) is not int
        or type(total_count) is not int
        or pending_count < 0
        or unresolved_count < 0
        or total_count < 0
        or status_counts["pending"] != pending_count
        or sum(status_counts.values()) != total_count
        or unresolved_count
        != sum(status_counts[status] for status in ("pending", "replay_failed", "schema_rejected"))
    ):
        return None
    return unresolved_count


def _collector_cover_event_time(trade_date: str) -> datetime:
    # Same event-time stamp the collector connector gives a market row without a publish time.
    day = datetime.fromisoformat(trade_date)
    return datetime(day.year, day.month, day.day, 6, 30, tzinfo=timezone.utc)


# Collector same-day close cover lands ~12:1xZ (after the 05:30Z close); prior session holds before.
COLLECTOR_CLOSE_CAPTURE_LAG_SECONDS = 7 * 3600


def _collector_cover_session_close(trade_date: str) -> datetime:
    day = datetime.fromisoformat(trade_date)
    return datetime(day.year, day.month, day.day, 5, 30, tzinfo=timezone.utc)  # 13:30 Asia/Taipei


def _collector_cover_calendar_evidence(
    collector_close_cover: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Governed TWSE calendar proof bound to a verified cover carrying a TWSE close.

    TWSE calendar proof is never relabelled as TPEx proof; it is only used when
    judging a verified two-venue collector cover that itself contains an admitted
    ``collector-tw-twse-price-history`` close for ``trade_date``.
    """
    lineage = collector_close_cover.get("lineage")
    trade_date = str(collector_close_cover.get("trade_date") or "").strip()
    if not trade_date or not isinstance(lineage, Sequence):
        return None
    if not any(
        isinstance(entry, Mapping)
        and entry.get("collector_source_id") == "collector-tw-twse-price-history"
        and str(entry.get("trade_date") or "").strip() == trade_date
        for entry in lineage
    ):
        return None
    from .connectors.taiwan_official import governed_taiwan_calendar_evidence

    return governed_taiwan_calendar_evidence(venue="TWSE", trade_date=trade_date)


def _iso_date_after(run_date: str, session_date: Any) -> bool:
    from datetime import date as _date

    if session_date is None:
        return False
    try:
        return _date.fromisoformat(run_date) > session_date
    except ValueError:
        return False


from .chip_publication_schedule import (
    CHIP_PUBLICATION_SCHEDULES,
    governed_chip_session_day as _governed_chip_session_day,
    latest_published_chip_session,
)

_TAIWAN_SESSION_CONNECTOR_IDS = frozenset(
    {"tw-finmind-broker-daily-report", "tw-twse-tpex-official-market", *CHIP_PUBLICATION_SCHEDULES}
)


def _latest_eligible_session(connector_id: str, now: datetime | None) -> Any:
    """Latest published chip/broker session or closed (TWSE official 13:30) Taipei session.

    None for connectors without governed Taiwan session eligibility: nothing is deferred."""
    if connector_id not in _TAIWAN_SESSION_CONNECTOR_IDS:
        return None
    from datetime import time as _time, timedelta

    from .connectors.finmind_taiwan import latest_published_broker_session

    current = now or datetime.now(timezone.utc)
    if connector_id == "tw-finmind-broker-daily-report":
        return latest_published_broker_session(current, is_session_day=_governed_chip_session_day)
    if connector_id in CHIP_PUBLICATION_SCHEDULES:
        return latest_published_chip_session(connector_id, current, is_session_day=_governed_chip_session_day)
    taipei = current.astimezone(timezone(timedelta(hours=8)))
    cursor = taipei.date() if taipei.time() >= _time(13, 30) else taipei.date() - timedelta(days=1)
    for _ in range(20):
        if _governed_chip_session_day(cursor):
            break
        cursor -= timedelta(days=1)
    return cursor


def scoped_unresolved_dlq_by_connector(
    actual: Mapping[str, Any], connector_ids: Sequence[str]
) -> dict[str, int]:
    """Unresolved (pending+replay_failed+schema_rejected) DLQ counts for selected connectors."""
    wanted = {str(c).strip() for c in connector_ids if str(c).strip()}
    by_connector = actual.get("dlq_status_counts_by_connector")
    result: dict[str, int] = {connector_id: 0 for connector_id in sorted(wanted)}
    if not isinstance(by_connector, Mapping):
        return result
    for connector_id, counts in by_connector.items():
        if connector_id not in wanted or not isinstance(counts, Mapping):
            continue
        result[connector_id] = sum(
            int(counts.get(status) or 0) for status in ("pending", "replay_failed", "schema_rejected")
        )
    return result


def _trusted_dlq_connector_counts(actual: Mapping[str, Any]) -> bool:
    """Only consistent, attributed counts may be subtracted from terminal DLQ counts."""
    if _trusted_unresolved_dlq_count(actual) is None:
        return False
    by_connector = actual.get("dlq_status_counts_by_connector")
    status_counts = actual["dlq_status_counts"]
    known_connector_ids = {
        item.get("connector_id")
        for item in actual.get("connectors") or []
        if isinstance(item, Mapping) and item.get("configured") is True
    }
    return isinstance(by_connector, Mapping) and not (
        any(
            not isinstance(connector_id, str)
            or not connector_id.strip()
            or connector_id not in known_connector_ids
            or not isinstance(counts, Mapping)
            or set(counts) != set(status_counts)
            or any(type(count) is not int or count < 0 for count in counts.values())
            or sum(counts.values()) < 1
            for connector_id, counts in by_connector.items()
        )
        or any(
            sum(counts[status] for counts in by_connector.values()) != status_counts[status]
            for status in status_counts
        )
    )


def preexisting_dlq_backlog(
    pre_actual: Mapping[str, Any], connector_ids: Sequence[str]
) -> dict[str, Any]:
    """Unresolved backlog that existed before this tick, per selected connector, with its oldest age.

    One entry per selected connector that has a backlog, so the readback added per run is bounded
    by the selected scope. The age is measured at the pre-tick readback; it is None when the source
    readback does not carry the oldest rejection time.
    """
    counts = scoped_unresolved_dlq_by_connector(pre_actual, connector_ids)
    oldest_map = pre_actual.get("dlq_oldest_unresolved_at_by_connector")
    oldest_map = oldest_map if isinstance(oldest_map, Mapping) else {}
    captured_at = parse_utc(str(pre_actual.get("captured_at") or ""))
    by_connector: dict[str, dict[str, Any]] = {}
    for connector_id, count in counts.items():
        if not count:
            continue
        oldest_raw = oldest_map.get(connector_id)
        oldest = parse_utc(oldest_raw) if isinstance(oldest_raw, str) else None
        by_connector[connector_id] = {
            "unresolved_count": count,
            "oldest_rejected_at": oldest_raw if oldest is not None else None,
            "oldest_age_seconds": (
                max(0, int((captured_at - oldest).total_seconds()))
                if oldest is not None and captured_at is not None
                else None
            ),
        }
    return {"count": sum(item["unresolved_count"] for item in by_connector.values()), "by_connector": by_connector}


def _agora_pull_completed(freshness: Mapping[str, Any]) -> bool:
    """An hourly poll of an event stream can succeed without a recent event."""
    run = freshness.get("latest_run")
    receipt = freshness.get("latest_receipt")
    return (
        isinstance(run, Mapping) and isinstance(receipt, Mapping)
        and receipt.get("connector_id") == AGORA_PLATFORM_SOURCE_CONNECTOR_ID
        and receipt.get("status") == run.get("status") == "completed"
        and bool(run.get("ingest_run_id"))
        and receipt.get("ingest_run_id") == run["ingest_run_id"]
        and receipt.get("finished_at") == freshness.get("last_success_at")
        and bool(receipt.get("finished_at"))
        and receipt.get("rejected_count") == run.get("rejected_count") == 0
        and receipt.get("normalized_count") == run.get("normalized_count")
        and receipt.get("raw_count") == run.get("raw_count") == run.get("normalized_count")
        and type(run.get("raw_count")) is int and run["raw_count"] >= 0
    )


def _strict_iso_date(value: Any, *, field: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        raise ValueError(f"invalid {field}: {value!r}")
    date.fromisoformat(text)
    return text


def _extract_ran_frontier_runs(
    schedule: Mapping[str, Any] | None,
    exclusive_connector_ids: Sequence[str] = (),
) -> list[dict[str, str]]:
    if not isinstance(schedule, Mapping):
        return []
    excl_filter = {str(cid).strip() for cid in exclusive_connector_ids if str(cid).strip()}
    out: list[dict[str, str]] = []
    for item in schedule.get("ran") or []:
        if not isinstance(item, Mapping):
            continue
        cid = str(item.get("connector_id") or "").strip()
        if excl_filter and cid not in excl_filter:
            continue
        fr = item.get("frontier") if isinstance(item.get("frontier"), Mapping) else {}
        jp = fr.get("job_parameters") if isinstance(fr.get("job_parameters"), Mapping) else {}
        run_obj = item.get("run") if isinstance(item.get("run"), Mapping) else {}
        rcp_obj = item.get("receipt") if isinstance(item.get("receipt"), Mapping) else {}
        run_id = str(run_obj.get("ingest_run_id") or "").strip()
        rcp_id = str(rcp_obj.get("ingest_run_id") or "").strip()
        out.append({
            "connector_id": cid,
            "frontier_id": str(fr.get("frontier_id") or "").strip(),
            "run_date": str(jp.get("run_date") or "").strip(),
            "ingest_run_id": run_id or rcp_id,
        })
    return out


def _validate_expected_frontier_queue_head(
    *,
    frontier_items: Sequence[Mapping[str, Any]],
    exclusive_connector_ids: Sequence[str],
    expected_frontier_ids: Sequence[str],
    expected_run_date: str,
    max_concurrency: int,
    now_dt: datetime,
) -> None:
    """Fail closed before scheduling if the next claimed frontier job does not match the prepared job."""
    scope = {str(cid).strip() for cid in exclusive_connector_ids if str(cid).strip()}
    exp_fids = {str(fid).strip() for fid in expected_frontier_ids if str(fid).strip()}
    try:
        exp_rd = _strict_iso_date(expected_run_date, field="expected_run_date")
    except ValueError as exc:
        raise ControllerTickError("pre_schedule_frontier", str(exc)) from exc
    if not exp_fids and not exp_rd:
        return

    def _matches(item: Mapping[str, Any]) -> str | None:
        fid = str(item.get("frontier_id") or "").strip()
        jp = item.get("job_parameters") if isinstance(item.get("job_parameters"), Mapping) else {}
        rd = str(jp.get("run_date") or "").strip()
        if exp_fids and fid not in exp_fids:
            return f"frontier {fid!r} not in expected {sorted(exp_fids)!r}"
        if exp_rd and rd != exp_rd:
            return f"frontier {fid!r} run_date {rd!r} != expected {exp_rd!r}"
        return None

    # A running item past this age is recovered by the schedule tick itself (recover_stale_running),
    # so it is judged as the retry it becomes and no longer as an active job.
    stale_after = max(1, int(os.getenv("SOURCE_INGEST_FRONTIER_RUNNING_TIMEOUT_SECONDS", "300")))
    due: list[Mapping[str, Any]] = []
    recoverable: list[Mapping[str, Any]] = []
    for item in frontier_items:
        if not isinstance(item, Mapping):
            continue
        cid = str(item.get("connector_id") or "").strip()
        if scope and cid not in scope:
            continue
        status = str(item.get("status") or "").strip()
        jp = item.get("job_parameters") if isinstance(item.get("job_parameters"), Mapping) else {}
        # The scheduler's own job carries no run_date. Unless it was selected, the tick may finish or fail it
        # and leave the dated job queued; only a live running one keeps its exclusion (checked below).
        undated = not str(jp.get("run_date") or "").strip() and str(item.get("frontier_id") or "").strip() not in exp_fids
        if status == "running":
            updated = parse_utc(str(item.get("updated_at") or ""))
            if updated is not None and (now_dt - updated).total_seconds() >= stale_after:
                if undated:
                    continue
                attempts_left = int(item.get("attempts") or 0) < int(item.get("max_attempts") or 0)
                # An exhausted item reaches the tick only when it is the prepared one, so the tick can fail it.
                if attempts_left or str(item.get("frontier_id") or "").strip() in exp_fids:
                    recoverable.append(item)
                continue
            err = _matches(item)
            if err:
                raise ControllerTickError("pre_schedule_frontier", f"running {err}")
        elif status in {"queued", "retry"} and not undated:
            av_raw = str(item.get("available_at") or "").strip()
            if av_raw:
                av_dt = parse_utc(av_raw)
                if av_dt is not None and av_dt > now_dt:
                    continue
            due.append(item)

    due.sort(key=lambda item: (str(item.get("available_at") or item.get("created_at") or ""), str(item.get("frontier_id") or "")))
    next_claim = (due + recoverable)[: max(1, int(max_concurrency))]
    if not next_claim:
        raise ControllerTickError(
            "pre_schedule_frontier",
            f"no due frontier item available for expected_frontier_ids={sorted(exp_fids)!r} expected_run_date={exp_rd!r}",
        )
    for item in next_claim:
        err = _matches(item)
        if err:
            raise ControllerTickError("pre_schedule_frontier", f"next claimable {err}")


def _unchanged_industry_list_proven(
    connector_id: str, item: Mapping[str, Any], record: Mapping[str, Any], *, tenant_id: str,
) -> bool:
    """A record of an earlier run stands for the latest run only for a proven unchanged industry list.

    Source health, run status and source age are judged by the caller and are not relaxed here.
    """
    if not is_company_profile_connector(connector_id):
        return False

    def mapping(value: Any) -> Mapping[str, Any]:
        return value if isinstance(value, Mapping) else {}

    venue = str(TW_CHIP_REFRESH_PROFILES[connector_id]["venues"][0]).upper()
    freshness = mapping(item.get("freshness"))
    run_id = mapping(freshness.get("latest_run")).get("ingest_run_id")
    receipt = mapping(freshness.get("latest_receipt"))
    proof = mapping(item.get("retained_list_proof"))
    health_refs = mapping(mapping(mapping(item.get("source_health")).get("metadata")).get("storage_refs"))
    provenance = mapping(record.get("provenance"))
    count = proof.get("retained_company_count")
    return bool(
        run_id
        and receipt.get("ingest_run_id") == run_id
        and receipt.get("connector_id") == connector_id
        and receipt.get("status") == "completed"
        and receipt.get("rejected_count") == 0
        and isinstance(count, int)
        and count > 0
        and receipt.get("raw_count") == count
        and receipt.get("normalized_count") == count
        and proof.get("ingest_run_id") == run_id
        and proof.get("unchanged_venues") == [venue]
        and mapping(health_refs.get("summary")).get("unchanged_company_profile_venues") == [venue]
        and proof.get("retained_record_listed") is True
        and proof.get("retained_run_attested") is True
        and proof.get("retained_run_id")
        and provenance.get("source_ingest_run_id") == proof.get("retained_run_id")
        and str(provenance.get("venue") or "").upper() == venue
        and provenance.get("dataset") == "tw_industry_classification"
        and tenant_id
        and provenance.get("tenant_id") == tenant_id
    )


def _validate_terminal_readback(
    *,
    reconcile: Mapping[str, Any],
    schedule: Mapping[str, Any],
    actual: Mapping[str, Any],
    expected_controller_id: str,
    expected_sequence_no: int,
    expected_deployment: Mapping[str, Any],
    expected_exclusive_connector_ids: Sequence[str] = (),
    collector_connector_ids: Sequence[str] = (),
    now: datetime | None = None,
    frontier_items: Sequence[Mapping[str, Any]] = (),
    session_selected_at: datetime | None = None,
    expected_frontier_ids: Sequence[str] = (),
    expected_run_date: str = "",
    pre_unresolved_dlq_by_connector: Mapping[str, int] | None = None,
) -> int:
    collector_ids = {str(item).strip() for item in collector_connector_ids if str(item).strip()}
    if actual.get("schema_version") != "source_ingest_controller_readback.v1":
        raise ControllerTickError(
            "actual_readback",
            "authoritative source readback schema is missing or unsupported",
            reconcile=reconcile,
            schedule=schedule,
            actual_readback=actual,
        )
    now_dt = now or datetime.now(timezone.utc)
    if session_selected_at is not None and (
        session_selected_at.tzinfo is None or session_selected_at.utcoffset() is None
    ):
        raise ControllerTickError(
            "actual_readback",
            "session_selected_at must be timezone-aware",
            reconcile=reconcile,
            schedule=schedule,
            actual_readback=actual,
        )
    chip_eval_now = min(now_dt, session_selected_at) if session_selected_at is not None else now_dt
    captured_at = parse_utc(str(actual.get("captured_at") or ""))
    if captured_at is None or (now_dt - captured_at).total_seconds() > 300:
        raise ControllerTickError(
            "actual_readback",
            "authoritative source readback is stale",
            reconcile=reconcile,
            schedule=schedule,
            actual_readback=actual,
        )
    controller_state = actual.get("controller_state")
    deployment = controller_state.get("deployment") if isinstance(controller_state, Mapping) else None
    identity_fields = ("git_sha", "image_digest", "build_time", "deployment_id", "runtime_instance_id")
    if (
        not isinstance(controller_state, Mapping)
        or controller_state.get("controller_id") != expected_controller_id
        or int(controller_state.get("sequence_no") or -1) != expected_sequence_no
        or not isinstance(deployment, Mapping)
        or deployment.get("identity_complete") is not True
        or any(str(deployment.get(field) or "").strip() in {"", "unknown", "unresolved", "local-dev"} for field in identity_fields)
        or any(deployment.get(field) != expected_deployment.get(field) for field in identity_fields)
    ):
        raise ControllerTickError(
            "actual_readback",
            "controller deployment identity is missing from authoritative readback",
            reconcile=reconcile,
            schedule=schedule,
            actual_readback=actual,
        )
    requirement_snapshot = actual.get("requirement_snapshot")
    if (
        not isinstance(requirement_snapshot, Mapping)
        or requirement_snapshot.get("desired_state_sha256") != reconcile.get("desired_state_sha256")
        or requirement_snapshot.get("authoritative") is not True
    ):
        raise ControllerTickError(
            "actual_readback",
            "authoritative requirement snapshot is missing or contradicted by actual readback",
            reconcile=reconcile,
            schedule=schedule,
            actual_readback=actual,
        )
    schedule_summary = schedule.get("summary")
    if not isinstance(schedule_summary, Mapping):
        raise ControllerTickError("schedule_contract", "scheduled tick response is missing summary", schedule=schedule)
    failed = int(schedule_summary.get("total_failed") or 0)
    if failed:
        raise ControllerTickError(
            "schedule",
            f"scheduled source tick reported {failed} failed connector(s)",
            reconcile=reconcile,
            schedule=schedule,
            actual_readback=actual,
        )
    exp_fids_set = {str(fid).strip() for fid in expected_frontier_ids if str(fid).strip()}
    try:
        exp_rd_str = _strict_iso_date(expected_run_date, field="expected_run_date")
    except ValueError as exc:
        raise ControllerTickError(
            "schedule_contract",
            str(exc),
            reconcile=reconcile,
            schedule=schedule,
            actual_readback=actual,
        ) from exc
    ran_run_ids_by_connector: dict[str, set[str]] = {}
    if exp_fids_set or exp_rd_str:
        excl_filter = {str(cid).strip() for cid in expected_exclusive_connector_ids if str(cid).strip()}
        ran_items = [
            item
            for item in (schedule.get("ran") or [])
            if isinstance(item, Mapping)
            and (not excl_filter or str(item.get("connector_id") or "").strip() in excl_filter)
        ]
        if not ran_items:
            raise ControllerTickError(
                "schedule_contract",
                "scheduled tick ran no matching frontier item for expected selection",
                reconcile=reconcile,
                schedule=schedule,
                actual_readback=actual,
            )
        for item in ran_items:
            cid = str(item.get("connector_id") or "").strip()
            fr = item.get("frontier") if isinstance(item.get("frontier"), Mapping) else {}
            fid = str(fr.get("frontier_id") or "").strip()
            jp = fr.get("job_parameters") if isinstance(fr.get("job_parameters"), Mapping) else {}
            rd = str(jp.get("run_date") or "").strip()
            if not fid:
                raise ControllerTickError(
                    "schedule_contract",
                    f"scheduled tick ran frontier item missing frontier_id for {cid!r}",
                    reconcile=reconcile,
                    schedule=schedule,
                    actual_readback=actual,
                )
            if exp_fids_set and fid not in exp_fids_set:
                raise ControllerTickError(
                    "schedule_contract",
                    f"scheduled tick claimed frontier {fid!r} outside expected {sorted(exp_fids_set)!r}",
                    reconcile=reconcile,
                    schedule=schedule,
                    actual_readback=actual,
                )
            if exp_rd_str and rd != exp_rd_str:
                raise ControllerTickError(
                    "schedule_contract",
                    f"scheduled tick claimed frontier {fid!r} run_date {rd!r} != expected {exp_rd_str!r}",
                    reconcile=reconcile,
                    schedule=schedule,
                    actual_readback=actual,
                )
            run_obj = item.get("run") if isinstance(item.get("run"), Mapping) else {}
            rcp_obj = item.get("receipt") if isinstance(item.get("receipt"), Mapping) else {}
            run_id = str(run_obj.get("ingest_run_id") or "").strip()
            rcp_id = str(rcp_obj.get("ingest_run_id") or "").strip()
            if not (run_id or rcp_id):
                raise ControllerTickError(
                    "schedule_contract",
                    f"scheduled tick ran frontier {fid!r} missing ingest_run_id on run/receipt",
                    reconcile=reconcile,
                    schedule=schedule,
                    actual_readback=actual,
                )
            if run_id and rcp_id and run_id != rcp_id:
                raise ControllerTickError(
                    "schedule_contract",
                    f"scheduled tick ran frontier {fid!r} run/receipt ingest_run_id mismatch ({run_id!r} != {rcp_id!r})",
                    reconcile=reconcile,
                    schedule=schedule,
                    actual_readback=actual,
                )
            if "status" in run_obj and run_obj.get("status") != "completed":
                raise ControllerTickError(
                    "schedule_contract",
                    f"scheduled tick ran frontier {fid!r} with non-completed run status {run_obj.get('status')!r}",
                    reconcile=reconcile,
                    schedule=schedule,
                    actual_readback=actual,
                )
            if rcp_obj and ("status" in rcp_obj or "typed_failure" in rcp_obj):
                if rcp_obj.get("status") != "completed" or rcp_obj.get("typed_failure") is not None:
                    raise ControllerTickError(
                        "schedule_contract",
                        f"scheduled tick ran frontier {fid!r} with invalid receipt status={rcp_obj.get('status')!r} typed_failure={rcp_obj.get('typed_failure')!r}",
                        reconcile=reconcile,
                        schedule=schedule,
                        actual_readback=actual,
                    )
            eff_run_id = run_id or rcp_id
            ran_run_ids_by_connector.setdefault(cid, set()).add(eff_run_id)
    pending_dlq_count = actual.get("pending_dlq_count")
    if type(pending_dlq_count) is not int or pending_dlq_count < 0:
        raise ControllerTickError(
            "actual_readback",
            "authoritative source readback is missing a valid pending_dlq_count",
            reconcile=reconcile,
            schedule=schedule,
            actual_readback=actual,
        )
    dlq_count = actual.get("dlq_count")
    unresolved_dlq_count = actual.get("unresolved_dlq_count")
    dlq_status_counts = actual.get("dlq_status_counts")
    expected_dlq_statuses = {
        "pending",
        "replayed",
        "duplicate_skipped",
        "replay_failed",
        "schema_rejected",
    }
    if (
        type(dlq_count) is not int
        or dlq_count < pending_dlq_count
        or not isinstance(dlq_status_counts, Mapping)
        or set(dlq_status_counts) != expected_dlq_statuses
        or type(dlq_status_counts.get("pending")) is not int
        or dlq_status_counts.get("pending") != pending_dlq_count
        or any(type(value) is not int or value < 0 for value in dlq_status_counts.values())
        or sum(dlq_status_counts.values()) != dlq_count
        or type(unresolved_dlq_count) is not int
        or unresolved_dlq_count < pending_dlq_count
        or unresolved_dlq_count
        != sum(
            dlq_status_counts[status]
            for status in ("pending", "replay_failed", "schema_rejected")
        )
    ):
        raise ControllerTickError(
            "actual_readback",
            "authoritative source readback has contradictory dead-letter counts",
            reconcile=reconcile,
            schedule=schedule,
            actual_readback=actual,
        )
    exclusive_connector_ids = {
        str(connector_id).strip()
        for connector_id in expected_exclusive_connector_ids
        if str(connector_id).strip()
    }
    validated_unresolved_dlq_count = unresolved_dlq_count
    if exclusive_connector_ids:
        exclusive_count = schedule_summary.get("exclusive_connector_count")
        if type(exclusive_count) is not int or exclusive_count != len(exclusive_connector_ids):
            raise ControllerTickError(
                "schedule_contract",
                "scheduled tick response contradicts the exclusive connector scope",
                reconcile=reconcile,
                schedule=schedule,
                actual_readback=actual,
            )
        by_connector = actual.get("dlq_status_counts_by_connector")
        if not _trusted_dlq_connector_counts(actual):
            raise ControllerTickError(
                "actual_readback",
                "authoritative source readback has missing, unknown or contradictory scoped dead-letter counts",
                reconcile=reconcile,
                schedule=schedule,
                actual_readback=actual,
            )
        validated_unresolved_dlq_count = sum(
            counts[status]
            for connector_id, counts in by_connector.items()
            if connector_id in exclusive_connector_ids
            for status in ("pending", "replay_failed", "schema_rejected")
        )
    new_unresolved_dlq_count = validated_unresolved_dlq_count
    if exclusive_connector_ids and pre_unresolved_dlq_by_connector is not None:
        # Steady pull and bounded refresh: only entries this tick added fail it; the older
        # backlog is reported in the accepted readback, not fatal.
        post_by_connector = scoped_unresolved_dlq_by_connector(actual, exclusive_connector_ids)
        new_unresolved_dlq_count = sum(
            max(0, count - int(pre_unresolved_dlq_by_connector.get(connector_id, 0)))
            for connector_id, count in post_by_connector.items()
        )
    if new_unresolved_dlq_count:
        raise ControllerTickError(
            "actual_readback",
            f"authoritative source readback has {new_unresolved_dlq_count} "
            + ("new " if pre_unresolved_dlq_by_connector is not None else "")
            + "unresolved dead-letter entrie(s)"
            + (" in selected connector scope" if exclusive_connector_ids else ""),
            reconcile=reconcile,
            schedule=schedule,
            actual_readback=actual,
        )
    frontier_backlog = actual.get("frontier_backlog")
    if type(frontier_backlog) is not int or frontier_backlog < 0:
        raise ControllerTickError(
            "actual_readback",
            "authoritative source readback is missing a valid frontier_backlog",
            reconcile=reconcile,
            schedule=schedule,
            actual_readback=actual,
        )
    frontier_backlog_by_connector = actual.get("frontier_backlog_by_connector")
    if (
        not isinstance(frontier_backlog_by_connector, Mapping)
        or any(
            not isinstance(connector_id, str)
            or not connector_id.strip()
            or type(count) is not int
            or count < 1
            for connector_id, count in frontier_backlog_by_connector.items()
        )
        or sum(frontier_backlog_by_connector.values()) != frontier_backlog
    ):
        raise ControllerTickError(
            "actual_readback",
            "authoritative source readback has contradictory frontier counts",
            reconcile=reconcile,
            schedule=schedule,
            actual_readback=actual,
        )
    validated_frontier_backlog = (
        sum(frontier_backlog_by_connector.get(connector_id, 0) for connector_id in exclusive_connector_ids)
        if exclusive_connector_ids
        else frontier_backlog
    )
    if validated_frontier_backlog and exclusive_connector_ids and frontier_items:
        # Reconcile the aggregate against the unique per-connector frontier items
        # read separately; any disagreement (e.g. a concurrent enqueue) fails closed.
        # Only queued, never-attempted work for a session after the latest
        # closed/published one is deferred (visible, not proof for that session);
        # every other unresolved item still counts.
        unique: dict[str, Mapping[str, Any]] = {}
        for item in frontier_items:
            connector_id = str(item.get("connector_id") or "")
            if connector_id in exclusive_connector_ids and item.get("status") in {"queued", "retry", "running"}:
                frontier_id = item.get("frontier_id")
                if not isinstance(frontier_id, str) or not frontier_id or frontier_id in unique:
                    raise ControllerTickError(
                        "actual_readback",
                        "authoritative frontier items are malformed or duplicated",
                        reconcile=reconcile,
                        schedule=schedule,
                        actual_readback=actual,
                    )
                unique[frontier_id] = item
        per_connector: dict[str, int] = {}
        for item in unique.values():
            per_connector[str(item["connector_id"])] = per_connector.get(str(item["connector_id"]), 0) + 1
        if per_connector != {
            connector_id: frontier_backlog_by_connector[connector_id]
            for connector_id in exclusive_connector_ids
            if connector_id in frontier_backlog_by_connector
        }:
            raise ControllerTickError(
                "actual_readback",
                "authoritative frontier items contradict the readback frontier counts",
                reconcile=reconcile,
                schedule=schedule,
                actual_readback=actual,
            )
        validated_frontier_backlog = sum(
            1
            for item in unique.values()
            if not (
                item.get("status") == "queued"
                and item.get("attempts") == 0
                and not item.get("last_error")
                and _iso_date_after(
                    str((item.get("job_parameters") or {}).get("run_date") or ""),
                    # Bind to the session selected at refresh start (same as the
                    # preparation step) so crossing a close does not retarget it.
                    _latest_eligible_session(
                        str(item["connector_id"]),
                        min(now_dt, session_selected_at) if session_selected_at else now_dt,
                    ),
                )
            )
        )
    if validated_frontier_backlog:
        scope = "selected connector scope" if exclusive_connector_ids else "global scope"
        raise ControllerTickError(
            "actual_readback",
            f"authoritative source readback has {validated_frontier_backlog} unresolved frontier item(s) in {scope}",
            reconcile=reconcile,
            schedule=schedule,
            actual_readback=actual,
        )
    wanted_requirements: dict[str, list[dict[str, Any]]] = {}
    for result in reconcile.get("results") or []:
        if not isinstance(result, Mapping):
            continue
        for action in result.get("actions") or []:
            if not isinstance(action, Mapping) or not action.get("connector_id") or action.get("status") == "skipped":
                continue
            wanted_requirements.setdefault(str(action["connector_id"]), []).append(dict(action))
    wanted = set(wanted_requirements)
    if exclusive_connector_ids:
        # An exclusive tick pulls only the selected connector(s); unselected
        # connectors were not refreshed, so their freshness cannot be proven
        # (or required) here. The selected connectors must be reconciled.
        unreconciled = sorted(exclusive_connector_ids - wanted)
        if unreconciled:
            raise ControllerTickError(
                "actual_readback",
                "terminal source readback failed closed: "
                + ", ".join(f"{connector_id}:exclusive_connector_not_reconciled" for connector_id in unreconciled),
                reconcile=reconcile,
                schedule=schedule,
                actual_readback=actual,
            )
        wanted &= exclusive_connector_ids
    actual_connectors = {
        str(item.get("connector_id")): item
        for item in actual.get("connectors") or []
        if isinstance(item, Mapping) and item.get("connector_id")
    }
    missing = sorted(wanted - set(actual_connectors))
    if missing:
        raise ControllerTickError(
            "actual_readback",
            f"authoritative connector readback is missing: {', '.join(missing)}",
            reconcile=reconcile,
            schedule=schedule,
            actual_readback=actual,
        )
    invalid: list[str] = []
    # TW-SAME-DAY-CLOSE-VIA-COLLECTOR: a session covered by an admitted collector close (both
    # exchanges, complete lineage) counts as fresh for the official market connector, whose own
    # OpenAPI rows for that session only publish the next morning.
    from .tw_close_reconcile import covered_collector_close_session

    collector_close_cover = covered_collector_close_session(list(actual_connectors.values()))
    for connector_id in sorted(wanted):
        item = actual_connectors[connector_id]
        schedule_readback = item.get("schedule") if isinstance(item.get("schedule"), Mapping) else {}
        desired_state = item.get("desired_state") if isinstance(item.get("desired_state"), Mapping) else {}
        source_class = str(desired_state.get("source_class") or "")
        policy_gates = {
            str(gate)
            for gate in (desired_state.get("policy_gates") or [])
            if str(gate)
        }
        gate_results = (
            desired_state.get("policy_gate_results")
            if isinstance(desired_state.get("policy_gate_results"), Mapping)
            else {}
        )
        expected_datasets = {str(action.get("dataset") or "") for action in wanted_requirements[connector_id]}
        # A registered Collector bundle connector is a pre-existing custom connector: it carries
        # no persona-derived desired_state and its records carry bundle (not direct-provider)
        # provenance, so it is validated against its own run/PIT/tenant truth below.
        is_collector = connector_id in collector_ids
        if not item.get("configured"):
            invalid.append(f"{connector_id}:connector_missing")
        if not is_collector and str(desired_state.get("dataset") or "") not in expected_datasets:
            invalid.append(f"{connector_id}:desired_dataset_mismatch")
        for gate in sorted(policy_gates):
            result = gate_results.get(gate) if isinstance(gate_results, Mapping) else None
            if not isinstance(result, Mapping) or result.get("passed") is not True:
                invalid.append(f"{connector_id}:policy_gate_not_admitted[{gate}]")
        if source_class != "live_push" and not schedule_readback.get("enabled"):
            invalid.append(f"{connector_id}:schedule_inactive")
        if source_class != "live_push":
            record = item.get("latest_source_record")
            health = item.get("source_health")
            freshness = item.get("freshness") if isinstance(item.get("freshness"), Mapping) else {}
            collector_cover_applies = (
                connector_id == "tw-twse-tpex-official-market"
                and collector_close_cover is not None
                and now_dt >= _collector_cover_session_close(collector_close_cover["trade_date"])
            )
            accepted_freshness = {"fresh", "not_yet_published"} if connector_id in CHIP_PUBLICATION_SCHEDULES else {"fresh"}
            is_agora = connector_id == AGORA_PLATFORM_SOURCE_CONNECTOR_ID
            empty_poll = False
            if is_agora:
                if not _agora_pull_completed(freshness):
                    invalid.append(f"{connector_id}:unverified_poll")
                else:
                    accepted_freshness.add("stale")  # Run cadence is checked below, independent of event age.
                    empty_poll = freshness["latest_receipt"]["raw_count"] == 0
            freshness_status = freshness.get("status")
            if (
                freshness_status not in accepted_freshness
                and not is_collector
                and not collector_cover_applies
                and connector_id in CHIP_PUBLICATION_SCHEDULES
                and session_selected_at is not None
                and freshness_status in {"stale", "provider_publication_late"}
                and freshness.get("source_timestamp_status") == "valid"
                and freshness.get("schedule_enabled") is not False
                and isinstance(freshness.get("chip_publication"), Mapping)
                and freshness["chip_publication"].get("status") in {"provider_publication_late", "provider_session_stale"}
                and isinstance(record, Mapping)
            ):
                _lr_f = freshness.get("latest_run")
                _lrcp_f = freshness.get("latest_receipt")
                _prov_f = record.get("provenance") if isinstance(record.get("provenance"), Mapping) else {}
                _lr_id_f = str(_lr_f.get("ingest_run_id") or "").strip() if isinstance(_lr_f, Mapping) else ""
                _run_ok_f = (
                    isinstance(_lr_f, Mapping)
                    and _lr_f.get("status") == "completed"
                    and bool(_lr_id_f)
                    and _prov_f.get("source_ingest_run_id") == _lr_id_f
                )
                _rcp_ok_f = _lrcp_f is None or (
                    isinstance(_lrcp_f, Mapping)
                    and _lrcp_f.get("status") == "completed"
                    and _lrcp_f.get("typed_failure") is None
                    and _lrcp_f.get("ingest_run_id") == _lr_id_f
                )
                if _run_ok_f and _rcp_ok_f:
                    _meta_f = dict(record.get("metadata")) if isinstance(record.get("metadata"), Mapping) else {}
                    _meta_f.setdefault("trade_date", _prov_f.get("trade_date"))
                    _sel_verdict = evaluate_chip_record_session(connector_id, record_metadata=_meta_f, now=chip_eval_now)
                    if not _sel_verdict.is_failure:
                        freshness_status = (
                            "not_yet_published" if _sel_verdict.status == "not_yet_published" else "fresh"
                        )
            if freshness_status not in accepted_freshness and not is_collector and not collector_cover_applies:
                invalid.append(f"{connector_id}:freshness_not_accepted")
            staleness_seconds = freshness.get("staleness_seconds")
            interval_seconds = int(schedule_readback.get("interval_seconds") or 0)
            if collector_cover_applies:
                # TW-SAME-DAY-CLOSE-CADENCE: the official row for a collector-covered session
                # publishes only next morning, so its own staleness is the prior session's age.
                # Age the cover by the oldest verified per-venue completed receipt instead
                # (every venue receipt must not be in the future).
                # EACH venue receipt must be <= now: min() alone lets one past receipt mask a future one.
                cover_ids = {entry["collector_source_id"] for entry in collector_close_cover["lineage"]}
                venue_receipts = [
                    parse_utc(str((actual_connectors[cid].get("latest_source_record_receipt") or {}).get("finished_at") or ""))
                    for cid in cover_ids
                    if cid in actual_connectors
                ]
                if len(venue_receipts) == len(cover_ids) and all(r is not None and r <= now_dt for r in venue_receipts):
                    # Judge the cover by the governed trading calendar, not its receipt age:
                    # a Friday cover is current on Monday morning and after an exchange holiday.
                    # The collector close lands COLLECTOR_CLOSE_CAPTURE_LAG_SECONDS after the
                    # 13:30 close, so judge against the latest session whose cover is due, and
                    # never accept a cover newer than the latest closed session.
                    try:
                        cover_day = date.fromisoformat(str(collector_close_cover["trade_date"])[:10])
                        expected_day = latest_closed_trading_session(
                            now_dt - timedelta(seconds=COLLECTOR_CLOSE_CAPTURE_LAG_SECONDS)
                        )
                        cover_current = expected_day <= cover_day <= latest_closed_trading_session(now_dt)
                    except ValueError:
                        cover_current = False
                    if cover_current:
                        staleness_seconds = 0
            if staleness_seconds is None or interval_seconds <= 0 or int(staleness_seconds) > interval_seconds:
                invalid.append(f"{connector_id}:freshness_outside_cadence")
            if empty_poll and record is None:
                pass  # A completed zero-row poll has no source ID to attest.
            elif not isinstance(record, Mapping) or record.get("status") != "normalized":
                invalid.append(f"{connector_id}:normalized_record_missing")
            else:
                if record.get("connector_id") != connector_id:
                    invalid.append(f"{connector_id}:record_connector_mismatch")
                if not record.get("source_id") or not record.get("content_ref") or not record.get("trace_id"):
                    invalid.append(f"{connector_id}:record_identity_incomplete")
                provenance = record.get("provenance") if isinstance(record.get("provenance"), Mapping) else {}
                required_provenance = (
                    {"available_time", "event_time", "access_scope", "license_scope", "source_ingest_run_id", "tenant_id"}
                    if is_collector
                    else {
                        "provider",
                        "dataset",
                        "available_time",
                        "api_endpoint",
                        "access_scope",
                        "license_scope",
                        "schema_hash",
                        "source_ingest_run_id",
                    }
                )
                missing_provenance = sorted(key for key in required_provenance if provenance.get(key) in (None, "", []))
                if missing_provenance:
                    invalid.append(f"{connector_id}:provenance_missing[{','.join(missing_provenance)}]")
                if is_agora:
                    tenant = controller_state.get("tenant_id")
                    receipt = item.get("latest_source_record_receipt")
                    if (not tenant or provenance.get("tenant_id") != tenant
                            or not str(record.get("source_id")).startswith(f"agora:{tenant}:")
                            or provenance.get("dataset") != AGORA_PLATFORM_SOURCE_DATASET
                            or not isinstance(receipt, Mapping) or receipt.get("status") != "completed"
                            or receipt.get("connector_id") != connector_id
                            or receipt.get("ingest_run_id") != provenance.get("source_ingest_run_id")):
                        invalid.append(f"{connector_id}:unverified_agora_record")
                elif is_collector:
                    connector_meta = (
                        item.get("connector", {}).get("metadata")
                        if isinstance(item.get("connector"), Mapping)
                        else None
                    )
                    connector_meta = connector_meta if isinstance(connector_meta, Mapping) else {}
                    record_meta = record.get("metadata") if isinstance(record.get("metadata"), Mapping) else {}
                    collector_meta = (
                        record_meta.get("collector") if isinstance(record_meta.get("collector"), Mapping) else {}
                    )
                    from .persona_source_reconciler import RECONCILIATION_METADATA_KEY

                    expected_tenant = connector_meta.get("tenant_id")
                    reconciliation = connector_meta.get(RECONCILIATION_METADATA_KEY)
                    if not expected_tenant and isinstance(reconciliation, Mapping) and isinstance(
                        controller_state, Mapping
                    ):
                        # A controller-provisioned Collector connector carries no tenant of its own:
                        # the runtime stamps its records with the controller's tenant.
                        expected_tenant = controller_state.get("tenant_id")
                    if not expected_tenant or provenance.get("tenant_id") != expected_tenant:
                        invalid.append(f"{connector_id}:record_tenant_mismatch")
                    from .connector_definitions import get_connector_definition

                    # The definition id is not always the Collector's source id
                    # (strategy-seed-paper-corpus is served as collector-papers).
                    definition = get_connector_definition(str(connector_meta.get("definition_id") or ""))
                    expected_source_id = (
                        (definition.metadata.get("collector") or {}).get("source_id") if definition else None
                    ) or connector_meta.get("definition_id")
                    if collector_meta.get("source_id") != expected_source_id:
                        invalid.append(f"{connector_id}:record_collector_definition_mismatch")
                    if collector_meta.get("bundle_status") != "complete":
                        invalid.append(f"{connector_id}:collector_bundle_incomplete")
                elif str(provenance.get("dataset") or "") not in expected_datasets:
                    invalid.append(f"{connector_id}:record_dataset_mismatch")
                available_at = None
                try:
                    available_at = parse_utc(str(provenance.get("available_time") or ""))
                except ControllerStateError:
                    pass
                cadence = str(desired_state.get("cadence") or "")
                max_source_age = (
                    86400
                    if "require_freshness_within_1d" in policy_gates
                    else CADENCE_SOURCE_AGE_LIMIT_SECONDS.get(cadence)
                )
                is_tw = connector_id == "tw-twse-tpex-official-market"
                if is_agora:
                    if available_at is None or (available_at - now_dt).total_seconds() > 300:
                        invalid.append(f"{connector_id}:invalid_event_availability")
                elif is_collector:
                    # PIT: availability must be valid and not in the future; run freshness is
                    # enforced by the cadence/run/health checks (bundle age is host-defined).
                    if available_at is None or (available_at - now_dt).total_seconds() > 300:
                        invalid.append(f"{connector_id}:source_data_stale[collector_pit_invalid]")
                elif is_tw:
                    eval_now_dt = now or captured_at or now_dt
                    source_id_str = str(record.get("source_id") or "")
                    if not source_id_str.startswith("tw-official:"):
                        invalid.append(f"{connector_id}:source_data_stale[market_input_non_official_lineage]")
                    refresh_receipt_dt = None
                    try:
                        if freshness.get("last_success_at"):
                            refresh_receipt_dt = parse_utc(str(freshness["last_success_at"]))
                    except ControllerStateError:
                        pass

                    cal_ev = (
                        record.get("metadata", {}).get("calendar_evidence")
                        if isinstance(record.get("metadata"), Mapping)
                        else None
                    )
                    if cal_ev is None and isinstance(provenance, Mapping):
                        cal_ev = provenance.get("calendar_evidence")
                    lineage = {
                        "connector_ids": [connector_id],
                        "source_ids": [str(record.get("source_id") or "")],
                    }
                    if available_at is None:
                        invalid.append(f"{connector_id}:source_data_stale[market_input_invalid]")
                    else:
                        from services.execution.market_snapshot_admission import (
                            MAX_TW_REFRESH_RECEIPT_AGE_SECONDS,
                            evaluate_taiwan_market_freshness,
                        )

                        tw_ok, tw_reason, _tw_detail = evaluate_taiwan_market_freshness(
                            event_time_dt=available_at,
                            now_dt=eval_now_dt,
                            refresh_receipt_dt=refresh_receipt_dt,
                            lineage=lineage,
                            max_refresh_age_seconds=max_source_age or 86400,
                            calendar_evidence=cal_ev,
                        )
                        if not tw_ok and collector_cover_applies:
                            cover_eligible_reason = (
                                tw_reason == "market_input_stale"
                                or (
                                    cal_ev is None
                                    and (
                                        tw_reason == "market_input_calendar_unverifiable"
                                        or (
                                            tw_reason == "market_input_stale_refresh"
                                            and refresh_receipt_dt is not None
                                            and refresh_receipt_dt
                                            >= _collector_cover_session_close(
                                                collector_close_cover["trade_date"]
                                            )
                                            and (eval_now_dt - refresh_receipt_dt).total_seconds()
                                            <= MAX_TW_REFRESH_RECEIPT_AGE_SECONDS
                                        )
                                    )
                                )
                            )
                            if cover_eligible_reason:
                                cover_cal_ev = (
                                    cal_ev
                                    if cal_ev is not None
                                    else _collector_cover_calendar_evidence(collector_close_cover)
                                )
                                cover_ok, _cover_reason, _cover_detail = (
                                    evaluate_taiwan_market_freshness(
                                        event_time_dt=_collector_cover_event_time(
                                            collector_close_cover["trade_date"]
                                        ),
                                        now_dt=eval_now_dt,
                                        refresh_receipt_dt=collector_close_cover["receipt_at"],
                                        lineage={
                                            **lineage,
                                            "collector_close": collector_close_cover["lineage"],
                                        },
                                        max_refresh_age_seconds=max_source_age or 86400,
                                        calendar_evidence=cover_cal_ev,
                                    )
                                )
                                if cover_ok:
                                    tw_ok, tw_reason, _tw_detail = True, None, None
                        if not tw_ok:
                            reason_tag = f"[{tw_reason}]" if tw_reason else ""
                            tag_entry = f"{connector_id}:source_data_stale{reason_tag}"
                            if tag_entry not in invalid:
                                invalid.append(tag_entry)
                elif connector_id in CHIP_PUBLICATION_SCHEDULES:
                    # Recompute from the receipt-bound stored session; never trust
                    # a caller-supplied fresh label or the provider timestamp's age.
                    record_meta = record.get("metadata")
                    record_meta = dict(record_meta) if isinstance(record_meta, Mapping) else {}
                    record_meta.setdefault("trade_date", provenance.get("trade_date"))
                    chip_verdict = evaluate_chip_record_session(
                        connector_id, record_metadata=record_meta, now=chip_eval_now,
                    )
                    if chip_verdict.is_failure:
                        invalid.append(f"{connector_id}:source_data_stale[{chip_verdict.reason}]")
                elif connector_id in FINMIND_FUNDAMENTAL_PUBLICATION_DATASETS:
                    # Slow FinMind fundamentals: age is decided by the statutory publication
                    # schedule (same rule as runtime freshness), not the generic cadence limit.
                    if (
                        # An early-published newer period carries a future statutory timestamp;
                        # that is fresh, so only an implausibly far-future stamp is rejected.
                        available_at is None
                        or not finmind_fundamental_publication_fresh(
                            FINMIND_FUNDAMENTAL_PUBLICATION_DATASETS[connector_id],
                            available_at,
                            now_dt,
                        )
                    ):
                        invalid.append(f"{connector_id}:source_data_stale")
                else:
                    if (
                        available_at is None
                        or max_source_age is None
                        or (now_dt - available_at).total_seconds() > max_source_age
                        or (available_at - now_dt).total_seconds() > 300
                    ):
                        invalid.append(f"{connector_id}:source_data_stale")
            connector_payload = item.get("connector") if isinstance(item.get("connector"), Mapping) else {}
            if "no_live_capital" in policy_gates and connector_payload.get("auth_type") == "broker_ref":
                invalid.append(f"{connector_id}:no_live_capital_gate_failed")
            if "public-source-only" in policy_gates and (
                connector_payload.get("auth_type") != "none" or connector_payload.get("secret_ref_id")
            ):
                invalid.append(f"{connector_id}:public_source_gate_failed")
            if not isinstance(health, Mapping) or health.get("status") != "ok":
                invalid.append(f"{connector_id}:source_health_not_ok")
            else:
                if health.get("source_id") != connector_id or not health.get("last_success_at"):
                    invalid.append(f"{connector_id}:source_health_identity_incomplete")
                health_metadata = health.get("metadata") if isinstance(health.get("metadata"), Mapping) else {}
                latest_run = freshness.get("latest_run") if isinstance(freshness.get("latest_run"), Mapping) else {}
                if latest_run.get("status") != "completed":
                    invalid.append(f"{connector_id}:latest_run_not_completed")
                if connector_id in ran_run_ids_by_connector:
                    allowed_runs = ran_run_ids_by_connector[connector_id]
                    lr_id = str(latest_run.get("ingest_run_id") or "").strip()
                    lrcp = freshness.get("latest_receipt") if isinstance(freshness.get("latest_receipt"), Mapping) else None
                    lrcp_id = str(lrcp.get("ingest_run_id") or "").strip() if lrcp is not None else ""
                    if lr_id not in allowed_runs:
                        invalid.append(f"{connector_id}:latest_run_not_in_scheduled_ran")
                    if lrcp is not None and (lrcp_id not in allowed_runs or lrcp_id != lr_id):
                        invalid.append(f"{connector_id}:latest_receipt_not_in_scheduled_ran")
                if health_metadata.get("last_ingest_run_id") != latest_run.get("ingest_run_id"):
                    invalid.append(f"{connector_id}:health_run_mismatch")
                if isinstance(record, Mapping):
                    provenance = record.get("provenance") if isinstance(record.get("provenance"), Mapping) else {}
                    if provenance.get("source_ingest_run_id") != latest_run.get("ingest_run_id"):
                        # A retained collector close may predate a later healthy backfill run.
                        # It is accepted only when its OWN run is attested by a completed
                        # receipt (covered_collector_close_session verified that); the
                        # current-run completed/health checks above still apply.
                        retained_close_attested = (
                            is_collector
                            and collector_close_cover is not None
                            and any(
                                entry.get("collector_source_id") == connector_id
                                for entry in collector_close_cover["lineage"]
                            )
                        )
                        unchanged_list_proven = _unchanged_industry_list_proven(
                            connector_id, item, record,
                            tenant_id=str(controller_state.get("tenant_id") or ""),
                        )
                        if not retained_close_attested and not empty_poll and not unchanged_list_proven:
                            invalid.append(f"{connector_id}:record_run_mismatch")
    if invalid:
        raise ControllerTickError(
            "actual_readback",
            "terminal source readback failed closed: " + ", ".join(invalid),
            reconcile=reconcile,
            schedule=schedule,
            actual_readback=actual,
        )
    return validated_frontier_backlog


def _validate_due_state_readback(
    *,
    reconcile: Mapping[str, Any],
    pre_actual: Mapping[str, Any],
    actual: Mapping[str, Any],
    expected_controller_id: str,
    expected_sequence_no: int,
    expected_deployment: Mapping[str, Any],
    collector_connector_ids: Sequence[str] = (),
) -> None:
    """Accept connector/schedule convergence without claiming provider proof.

    This is the always-safe half of the source loop.  It proves that admitted
    persona requirements became configured connectors and enabled schedules,
    while also proving that the reconciliation tick did not enqueue work,
    execute a provider, or append SourceRecords.  Provider execution remains a
    separate, explicitly governed bounded operation.
    """

    if actual.get("schema_version") != "source_ingest_controller_readback.v1":
        raise ControllerTickError(
            "actual_readback",
            "authoritative source readback schema is missing or unsupported",
            reconcile=reconcile,
            actual_readback=actual,
        )
    captured_at = parse_utc(str(actual.get("captured_at") or ""))
    if captured_at is None or (datetime.now(timezone.utc) - captured_at).total_seconds() > 300:
        raise ControllerTickError(
            "actual_readback",
            "authoritative source readback is stale",
            reconcile=reconcile,
            actual_readback=actual,
        )
    controller_state = actual.get("controller_state")
    deployment = controller_state.get("deployment") if isinstance(controller_state, Mapping) else None
    identity_fields = ("git_sha", "image_digest", "build_time", "deployment_id", "runtime_instance_id")
    if (
        not isinstance(controller_state, Mapping)
        or controller_state.get("controller_id") != expected_controller_id
        or int(controller_state.get("sequence_no") or -1) != expected_sequence_no
        or not isinstance(deployment, Mapping)
        or deployment.get("identity_complete") is not True
        or any(str(deployment.get(field) or "").strip() in {"", "unknown", "unresolved", "local-dev"} for field in identity_fields)
        or any(deployment.get(field) != expected_deployment.get(field) for field in identity_fields)
    ):
        raise ControllerTickError(
            "actual_readback",
            "controller deployment identity is missing from authoritative readback",
            reconcile=reconcile,
            actual_readback=actual,
        )
    requirement_snapshot = actual.get("requirement_snapshot")
    if (
        not isinstance(requirement_snapshot, Mapping)
        or requirement_snapshot.get("desired_state_sha256") != reconcile.get("desired_state_sha256")
        or requirement_snapshot.get("authoritative") is not True
    ):
        raise ControllerTickError(
            "actual_readback",
            "authoritative requirement snapshot is missing or contradicted by actual readback",
            reconcile=reconcile,
            actual_readback=actual,
        )

    immutable_execution_counts = ("source_record_count", "dlq_count", "frontier_backlog")
    changed_execution_counts = [
        field
        for field in immutable_execution_counts
        if type(pre_actual.get(field)) is not int
        or type(actual.get(field)) is not int
        or pre_actual.get(field) != actual.get(field)
    ]
    if changed_execution_counts:
        raise ControllerTickError(
            "provider_boundary",
            "reconcile-only tick changed provider execution state: " + ", ".join(changed_execution_counts),
            reconcile=reconcile,
            actual_readback=actual,
        )

    wanted_requirements: dict[str, list[dict[str, Any]]] = {}
    for result in reconcile.get("results") or []:
        if not isinstance(result, Mapping):
            continue
        for action in result.get("actions") or []:
            if not isinstance(action, Mapping) or not action.get("connector_id") or action.get("status") == "skipped":
                continue
            wanted_requirements.setdefault(str(action["connector_id"]), []).append(dict(action))
    actual_connectors = {
        str(item.get("connector_id")): item
        for item in actual.get("connectors") or []
        if isinstance(item, Mapping) and item.get("connector_id")
    }
    invalid: list[str] = []
    collector_ids = {str(item).strip() for item in collector_connector_ids if str(item).strip()}
    for connector_id, requirements in sorted(wanted_requirements.items()):
        item = actual_connectors.get(connector_id)
        if item is None:
            invalid.append(f"{connector_id}:connector_missing")
            continue
        desired_state = item.get("desired_state") if isinstance(item.get("desired_state"), Mapping) else {}
        schedule = item.get("schedule") if isinstance(item.get("schedule"), Mapping) else {}
        expected_datasets = {str(action.get("dataset") or "") for action in requirements}
        if item.get("configured") is not True:
            invalid.append(f"{connector_id}:connector_unconfigured")
        if connector_id not in collector_ids and str(desired_state.get("dataset") or "") not in expected_datasets:
            invalid.append(f"{connector_id}:desired_dataset_mismatch")
        source_class = str(desired_state.get("source_class") or "")
        if source_class != "live_push" and (
            schedule.get("enabled") is not True or int(schedule.get("interval_seconds") or 0) <= 0
        ):
            invalid.append(f"{connector_id}:schedule_inactive")
        gate_results = (
            desired_state.get("policy_gate_results")
            if isinstance(desired_state.get("policy_gate_results"), Mapping)
            else {}
        )
        for gate in desired_state.get("policy_gates") or []:
            result = gate_results.get(str(gate)) if isinstance(gate_results, Mapping) else None
            if not isinstance(result, Mapping) or result.get("passed") is not True:
                invalid.append(f"{connector_id}:policy_gate_not_admitted[{gate}]")
    if invalid:
        raise ControllerTickError(
            "actual_readback",
            "due-state reconciliation failed closed: " + ", ".join(invalid),
            reconcile=reconcile,
            actual_readback=actual,
        )


def _fetch_binds_collector_adapter(item: Mapping[str, Any]) -> bool:
    """The persisted fetch config must be the Collector bundle provider-owned adapter.

    A matching definition_id alone is not enough: a connector whose effective fetch
    mode/adapter is anything else (e.g. a direct provider adapter) is never a steady pull.
    """

    from .connectors.collector_bundle import COLLECTOR_BUNDLE_ADAPTER_TOKEN

    binding = item.get("fetch_binding") if isinstance(item.get("fetch_binding"), Mapping) else {}
    return (
        binding.get("mode") == "provider_owned_adapter"
        and binding.get("adapter") == COLLECTOR_BUNDLE_ADAPTER_TOKEN
    )


def registered_collector_connector_ids(actual: Mapping[str, Any], reconcile: Mapping[str, Any]) -> list[str]:
    """Reconciled, configured connectors whose registered definition is the Collector bundle adapter."""

    from .connector_definitions import deployed_connector_definitions
    from .connectors.collector_bundle import COLLECTOR_BUNDLE_ADAPTER_TOKEN

    collector_definitions = {
        definition_id
        for definition_id, definition in deployed_connector_definitions().items()
        if definition.adapter_token == COLLECTOR_BUNDLE_ADAPTER_TOKEN
    }
    reconciled = set(_connector_ids(reconcile))
    found: list[str] = []
    for item in actual.get("connectors") or []:
        if not isinstance(item, Mapping) or item.get("configured") is not True:
            continue
        connector_id = str(item.get("connector_id") or "")
        connector = item.get("connector") if isinstance(item.get("connector"), Mapping) else {}
        metadata = connector.get("metadata") if isinstance(connector.get("metadata"), Mapping) else {}
        if (
            connector_id in reconciled
            and str(metadata.get("definition_id") or "") in collector_definitions
            and _fetch_binds_collector_adapter(item)
        ):
            found.append(connector_id)
    return sorted(found)


CONTINUATION_PAUSE_SECONDS = 1


def _collector_continuation_pending(item: Mapping[str, Any], freshness: Mapping[str, Any]) -> bool:
    """Market delivery is partial: the last pull succeeded, persisted, and said more remains.

    Only the latest persisted pull's outcome counts (a failed fetch or failed run replaces or
    outranks it), so a failing source falls back to its normal cadence instead of retrying hot.
    """

    state = item.get("fetch_state") if isinstance(item.get("fetch_state"), Mapping) else {}
    outcome = state.get("collector_outcome") if isinstance(state.get("collector_outcome"), Mapping) else {}
    observed = outcome.get("observed") if isinstance(outcome.get("observed"), Mapping) else {}
    latest_run = freshness.get("latest_run") if isinstance(freshness.get("latest_run"), Mapping) else {}
    last_success = _attempt_sort_key(freshness.get("last_success_at"))
    last_failure = _attempt_sort_key(freshness.get("last_failure_at"))
    return (
        observed.get("continuation_pending") is True
        and not state.get("last_error")
        and not (last_failure and last_failure > last_success)
        and latest_run.get("status") == "completed"
        and freshness.get("status") not in {"degraded", "disabled", "unscheduled"}
    )


def select_collector_pull_connectors(
    actual: Mapping[str, Any], reconcile: Mapping[str, Any]
) -> list[str]:
    """Pick enabled, scheduled, currently due connectors whose registered definition is the Collector bundle adapter.

    The scheduler forces every exclusively selected connector, so cadence is applied here:
    a connector whose readback freshness is not due is left out and nothing is pulled for it.

    Selection uses the connector's registered definition (adapter token), never the
    connector-id name, and only connectors the current desired-state reconcile admitted.
    """

    from .connector_definitions import deployed_connector_definitions
    from .connectors.collector_bundle import COLLECTOR_BUNDLE_ADAPTER_TOKEN

    collector_definitions = {
        definition_id
        for definition_id, definition in deployed_connector_definitions().items()
        if definition.adapter_token == COLLECTOR_BUNDLE_ADAPTER_TOKEN
    }
    reconciled = set(_connector_ids(reconcile))
    selected: set[str] = set()
    for item in actual.get("connectors") or []:
        if not isinstance(item, Mapping) or item.get("configured") is not True:
            continue
        connector_id = str(item.get("connector_id") or "")
        if connector_id not in reconciled:
            continue
        connector = item.get("connector") if isinstance(item.get("connector"), Mapping) else {}
        metadata = connector.get("metadata") if isinstance(connector.get("metadata"), Mapping) else {}
        if str(metadata.get("definition_id") or "") not in collector_definitions:
            continue
        if not _fetch_binds_collector_adapter(item):
            continue
        if (item.get("collector_offering") or {}).get("offered") is False:
            continue
        if str(connector.get("status") or "") != "enabled":
            continue
        schedule = item.get("schedule") if isinstance(item.get("schedule"), Mapping) else {}
        if schedule.get("enabled") is not True or int(schedule.get("interval_seconds") or 0) <= 0:
            continue
        freshness = item.get("freshness") if isinstance(item.get("freshness"), Mapping) else {}
        if freshness.get("is_due") is not True and not _collector_continuation_pending(item, freshness):
            continue
        selected.add(connector_id)
    return sorted(selected)


def _attempt_sort_key(value: Any) -> str:
    parsed = parse_utc(str(value)) if value else None
    return parsed.isoformat() if parsed is not None else ""


def limit_collector_pull_batch(actual: Mapping[str, Any], selected: Sequence[str], *, limit: int) -> list[str]:
    """Bound one steady tick to what the scheduler can claim (its max concurrency).

    The scheduler claims at most ``limit`` exclusively selected connectors per tick and reports the
    rest as failed, so more due Collector sources than slots must be spread over ticks. Healthy
    ``tw_price_daily`` connectors with a newest session pending (due or continuing) share the top
    priority tier ahead of other due Collector connectors; within each tier, the least recently
    attempted sources go first (latest of last success and last failure from the readback). That
    lets two venues with pending newest sessions alternate tick by tick (and gives a newly due
    venue its first pull within two ticks while the other venue is continuing), keeps a single
    continuing venue ahead of non-price backlog, and rotates failing sources behind the others.
    """

    from .connector_definitions import deployed_connector_definitions

    definitions = deployed_connector_definitions()
    last_attempt: dict[str, str] = {}
    newest_pending: set[str] = set()
    for item in actual.get("connectors") or []:
        if isinstance(item, Mapping):
            freshness = item.get("freshness") if isinstance(item.get("freshness"), Mapping) else {}
            last_success = _attempt_sort_key(freshness.get("last_success_at"))
            last_failure = _attempt_sort_key(freshness.get("last_failure_at"))
            attempts = [last_success, last_failure]
            cid = str(item.get("connector_id") or "")
            last_attempt[cid] = max(attempts)
            connector = item.get("connector") or {}
            definition = definitions.get(str((connector.get("metadata") or {}).get("definition_id") or ""))
            collector = (definition.metadata.get("collector") or {}) if definition else {}
            state = item.get("fetch_state") if isinstance(item.get("fetch_state"), Mapping) else {}
            source_health = item.get("source_health") if isinstance(item.get("source_health"), Mapping) else {}
            outcome = state.get("collector_outcome") if isinstance(state.get("collector_outcome"), Mapping) else {}
            observed = outcome.get("observed") if isinstance(outcome.get("observed"), Mapping) else {}
            latest_run = freshness.get("latest_run") if isinstance(freshness.get("latest_run"), Mapping) else {}
            latest_receipt = (
                freshness.get("latest_receipt") if isinstance(freshness.get("latest_receipt"), Mapping) else {}
            )
            last_attempt_failed = (
                bool(last_failure and last_failure > last_success)
                or bool(state.get("last_error"))
                or bool(source_health.get("last_error"))
                or int(source_health.get("consecutive_failures") or 0) > 0
                or (bool(latest_run.get("status")) and latest_run.get("status") != "completed")
                or (bool(latest_receipt.get("status")) and latest_receipt.get("status") != "completed")
            )
            continuing = _collector_continuation_pending(item, freshness) and not last_attempt_failed
            if (collector.get("dataset") == "tw_price_daily"
                    and not last_attempt_failed
                    and ((freshness.get("is_due") is True
                          and not (continuing and observed.get("newest_session_pending") is False))
                         or (continuing and observed.get("newest_session_pending") is not False))):
                newest_pending.add(cid)
    ranked = sorted(selected, key=lambda connector_id: (connector_id not in newest_pending,
                                                       last_attempt.get(connector_id, ""), connector_id))
    return sorted(ranked[: max(int(limit), 1)])


def build_loop_writer(*, dsn: str, state: ControllerState) -> LoopControllerWriterLike:
    if not dsn:
        raise ControllerTickError("controller_store", "DATABASE_URL is required for durable controller truth")
    module = importlib.import_module("services.loop-control")
    return module.LoopControllerWriter(
        dsn,
        tenant_id=state.tenant_id,
        environment=state.environment,
        controller_id=state.controller_id,
        controller_name=state.controller_name,
        deployment_sha=str(state.deployment.get("git_sha") or "unknown"),
    )


def _async(call: Any) -> Any:
    return asyncio.run(call)


@dataclass(frozen=True)
class ControllerConfig:
    api_url: str
    database_url: str
    interval_seconds: int
    max_concurrency: int
    max_ticks: int
    state_path: Path
    alive_path: Path | None
    timeout_seconds: float
    lease_seconds: int
    truth_level: str
    controller_token: str
    mode: str = RECONCILE_AND_PULL_MODE
    force_connector_ids: tuple[str, ...] = ()
    exclusive_connector_ids: tuple[str, ...] = ()
    frontier_recovery_connector_ids: tuple[str, ...] = ()
    session_selected_at: datetime | None = None
    expected_frontier_ids: tuple[str, ...] = ()
    expected_run_date: str = ""


def _env_session_selected_at() -> datetime | None:
    raw = str(os.getenv("SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT") or "").strip()
    if not raw:
        return None
    parsed = parse_utc(raw)
    if parsed is None or parsed > datetime.now(timezone.utc):
        raise ValueError("SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT must be an aware, non-future timestamp")
    return parsed


def config_from_env() -> ControllerConfig:
    interval = _env_int("SOURCE_INGEST_CONTROLLER_INTERVAL_SECONDS", 60, minimum=1)
    alive = str(os.getenv("SOURCE_INGEST_CONTROLLER_ALIVE_PATH") or "").strip()
    mode = str(os.getenv("SOURCE_INGEST_CONTROLLER_MODE") or RECONCILE_ONLY_MODE).strip()
    if mode not in CONFIGURABLE_CONTROLLER_MODES:
        raise ValueError("SOURCE_INGEST_CONTROLLER_MODE is invalid")
    default_truth = (
        "reconciled_live_proof" if mode == RECONCILE_AND_PULL_MODE else NON_TERMINAL_TRUTH_LEVEL
    )
    truth_level = str(os.getenv("SOURCE_INGEST_CONTROLLER_TRUTH_LEVEL") or default_truth).strip()
    if truth_level not in {"scheduled_tick", "reconciled_live_proof"}:
        raise ValueError("SOURCE_INGEST_CONTROLLER_TRUTH_LEVEL is invalid")
    if mode == RECONCILE_ONLY_MODE and truth_level != NON_TERMINAL_TRUTH_LEVEL:
        raise ValueError("reconcile_only mode must use scheduled_tick truth")
    if mode == COLLECTOR_STEADY_PULL_MODE and truth_level != NON_TERMINAL_TRUTH_LEVEL:
        raise ValueError("collector_steady_pull mode must use scheduled_tick truth")
    max_ticks = _env_int("SOURCE_INGEST_CONTROLLER_MAX_TICKS", 0, minimum=0)
    force_connector_ids = _env_csv("SOURCE_INGEST_CONTROLLER_FORCE_CONNECTOR_IDS")
    exclusive_connector_ids = _env_csv("SOURCE_INGEST_CONTROLLER_EXCLUSIVE_CONNECTOR_IDS")
    frontier_recovery_connector_ids = _env_csv(
        "SOURCE_INGEST_CONTROLLER_FRONTIER_RECOVERY_CONNECTOR_IDS"
    )
    if mode == RECONCILE_AND_PULL_MODE and not 1 <= max_ticks <= 24:
        raise ValueError("reconcile_and_pull mode requires SOURCE_INGEST_CONTROLLER_MAX_TICKS between 1 and 24")
    if mode == RECONCILE_AND_PULL_MODE and not exclusive_connector_ids:
        raise ValueError("reconcile_and_pull mode requires explicitly selected connector IDs (exclusive_connector_ids)")
    if len(frontier_recovery_connector_ids) > MAX_EXPLICIT_FRONTIER_RECOVERY_ITEMS:
        raise ValueError(
            "SOURCE_INGEST_CONTROLLER_FRONTIER_RECOVERY_CONNECTOR_IDS exceeds the explicit recovery bound"
        )
    if mode == COLLECTOR_STEADY_PULL_MODE and (
        max_ticks != 0
        or force_connector_ids
        or exclusive_connector_ids
        or frontier_recovery_connector_ids
    ):
        raise ValueError(
            "collector_steady_pull mode is unbounded and selects connectors itself; "
            "it must not set max ticks, force, exclusive or recovery connector IDs"
        )
    if mode == RECONCILE_ONLY_MODE and (
        force_connector_ids or exclusive_connector_ids or frontier_recovery_connector_ids
    ):
        raise ValueError("reconcile_only mode must not select provider connector execution")
    return ControllerConfig(
        api_url=str(os.getenv("SOURCE_INGEST_API_URL") or "http://127.0.0.1:8097"),
        database_url=str(os.getenv("DATABASE_URL") or ""),
        interval_seconds=interval,
        max_concurrency=_env_int("SOURCE_INGEST_SCHEDULER_MAX_CONCURRENCY", 2, minimum=1),
        max_ticks=max_ticks,
        state_path=Path(os.getenv("SOURCE_INGEST_CONTROLLER_STATE_PATH") or "/tmp/pantheon/source-ingest/controller_state.json"),
        alive_path=Path(alive) if alive else None,
        timeout_seconds=float(os.getenv("SOURCE_INGEST_CONTROLLER_TIMEOUT_SECONDS") or "30"),
        lease_seconds=_env_int("SOURCE_INGEST_CONTROLLER_LEASE_SECONDS", interval * 2, minimum=interval),
        truth_level=truth_level,
        controller_token=load_controller_token(
            token_path=os.getenv("SOURCE_INGEST_CONTROLLER_TOKEN_FILE")
            or "/data/source-ingest/controller_token",
            create=False,
        ),
        mode=mode,
        force_connector_ids=force_connector_ids,
        exclusive_connector_ids=exclusive_connector_ids,
        frontier_recovery_connector_ids=frontier_recovery_connector_ids,
        session_selected_at=_env_session_selected_at(),
        expected_frontier_ids=_env_csv("SOURCE_INGEST_BOUNDED_FRONTIER_IDS"),
        expected_run_date=_strict_iso_date(
            os.getenv("SOURCE_INGEST_BOUNDED_RUN_DATE") or "",
            field="SOURCE_INGEST_BOUNDED_RUN_DATE",
        ),
    )


def compute_request_fingerprint(
    *,
    mode: str,
    exclusive_connector_ids: Sequence[str] = (),
    force_connector_ids: Sequence[str] = (),
    frontier_recovery_connector_ids: Sequence[str] = (),
    api_url: str = "",
    truth_level: str = "",
    max_concurrency: int = 2,
) -> str:
    """Compute a canonical SHA256 digest of request parameters."""
    payload = {
        "api_url": str(api_url).rstrip("/"),
        "exclusive_connector_ids": sorted(set(str(c).strip() for c in (exclusive_connector_ids or ()) if str(c).strip())),
        "force_connector_ids": sorted(set(str(c).strip() for c in (force_connector_ids or ()) if str(c).strip())),
        "frontier_recovery_connector_ids": sorted(
            set(
                str(c).strip()
                for c in (frontier_recovery_connector_ids or ())
                if str(c).strip()
            )
        ),
        "max_concurrency": int(max_concurrency),
        "mode": str(mode),
        "truth_level": str(truth_level),
    }
    return _digest(payload)


def run_controller_once(
    *,
    operation_key: str | None = None,
    config: ControllerConfig | None = None,
    mode: str = RECONCILE_AND_PULL_MODE,
    exclusive_connector_ids: Sequence[str] | None = None,
    force_connector_ids: Sequence[str] | None = None,
    frontier_recovery_connector_ids: Sequence[str] | None = None,
    api_url: str | None = None,
    state_path: Path | str | None = None,
    controller_token: str | None = None,
    database_url: str | None = None,
    timeout_seconds: float = 30.0,
    max_concurrency: int = 2,
    truth_level: str | None = None,
    writer: LoopControllerWriterLike | None = None,
) -> dict[str, Any]:
    """Execute exactly one bounded controller tick and return terminal readback summary."""
    if config is None:
        if mode not in CONTROLLER_MODES:
            raise ValueError(f"invalid controller mode: {mode}")
        resolved_truth = truth_level or (
            NON_TERMINAL_TRUTH_LEVEL if mode == RECONCILE_ONLY_MODE else "reconciled_live_proof"
        )
        if resolved_truth not in {"scheduled_tick", "reconciled_live_proof"}:
            raise ValueError("invalid truth_level")
        if mode == RECONCILE_ONLY_MODE and resolved_truth != NON_TERMINAL_TRUTH_LEVEL:
            raise ValueError("reconcile_only mode must use scheduled_tick truth")
        exclusive_tuple = tuple(
            dict.fromkeys(str(c).strip() for c in (exclusive_connector_ids or ()) if str(c).strip())
        )
        force_tuple = tuple(
            dict.fromkeys(str(c).strip() for c in (force_connector_ids or ()) if str(c).strip())
        )
        recovery_tuple = tuple(
            dict.fromkeys(
                str(c).strip()
                for c in (frontier_recovery_connector_ids or ())
                if str(c).strip()
            )
        )
        if mode == RECONCILE_AND_PULL_MODE and not exclusive_tuple:
            raise ValueError("reconcile_and_pull mode requires explicitly selected connector IDs (exclusive_connector_ids)")
        if len(recovery_tuple) > MAX_EXPLICIT_FRONTIER_RECOVERY_ITEMS:
            raise ValueError("frontier recovery connector IDs exceed the explicit recovery bound")
        if mode == RECONCILE_ONLY_MODE and (exclusive_tuple or force_tuple or recovery_tuple):
            raise ValueError("reconcile_only mode must not select provider connector execution")
        resolved_state_path = (
            Path(state_path)
            if state_path
            else Path(
                os.getenv("SOURCE_INGEST_CONTROLLER_STATE_PATH")
                or "/tmp/pantheon/source-ingest/controller_state.json"
            )
        )
        resolved_api_url = str(api_url or os.getenv("SOURCE_INGEST_API_URL") or "http://127.0.0.1:8097")
        resolved_db_url = str(database_url if database_url is not None else (os.getenv("DATABASE_URL") or ""))
        resolved_token = (
            controller_token
            if controller_token is not None
            else load_controller_token(
                token_path=os.getenv("SOURCE_INGEST_CONTROLLER_TOKEN_FILE")
                or "/data/source-ingest/controller_token",
                create=False,
            )
        )
        config = ControllerConfig(
            api_url=resolved_api_url,
            database_url=resolved_db_url,
            interval_seconds=60,
            max_concurrency=max(1, min(4, int(max_concurrency))),
            max_ticks=1,
            state_path=resolved_state_path,
            alive_path=None,
            timeout_seconds=float(timeout_seconds),
            lease_seconds=120,
            truth_level=resolved_truth,
            controller_token=resolved_token,
            mode=mode,
            force_connector_ids=force_tuple,
            exclusive_connector_ids=exclusive_tuple,
            frontier_recovery_connector_ids=recovery_tuple,
        )
    else:
        if config.mode == RECONCILE_AND_PULL_MODE and not config.exclusive_connector_ids:
            raise ValueError("reconcile_and_pull mode requires explicitly selected connector IDs (exclusive_connector_ids)")
        if len(config.frontier_recovery_connector_ids) > MAX_EXPLICIT_FRONTIER_RECOVERY_ITEMS:
            raise ValueError("frontier recovery connector IDs exceed the explicit recovery bound")
        if config.mode == RECONCILE_ONLY_MODE and config.frontier_recovery_connector_ids:
            raise ValueError("reconcile_only mode must not select provider connector execution")

    lock_path = config.state_path.with_name(f"{config.state_path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    request_fingerprint = compute_request_fingerprint(
        mode=config.mode,
        exclusive_connector_ids=config.exclusive_connector_ids,
        force_connector_ids=config.force_connector_ids,
        frontier_recovery_connector_ids=config.frontier_recovery_connector_ids,
        api_url=config.api_url,
        truth_level=config.truth_level,
        max_concurrency=config.max_concurrency,
    )

    with open(lock_path, "a+", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        try:
            store = ControllerStateStore(config.state_path)
            loaded_state = store.load()
            state = refresh_runtime_identity(loaded_state) if loaded_state is not None else _new_state()

            resolved_op_key = (
                str(operation_key).strip()
                if operation_key is not None
                else (str(os.getenv("SOURCE_INGEST_CONTROLLER_OPERATION_KEY") or "").strip() or None)
            )

            if resolved_op_key and resolved_op_key in state.recent_operations:
                cached_op = dict(state.recent_operations[resolved_op_key])
                cached_fingerprint = str(cached_op.get("request_fingerprint") or "")
                if cached_fingerprint and cached_fingerprint != request_fingerprint:
                    raise ControllerTickError(
                        "operation_key_conflict",
                        f"operation key '{resolved_op_key}' already executed with different request parameters "
                        f"(cached fingerprint {cached_fingerprint} != current {request_fingerprint})",
                        cached_fingerprint=cached_fingerprint,
                        current_fingerprint=request_fingerprint,
                    )
                if not cached_fingerprint and cached_op.get("mode") and cached_op.get("mode") != config.mode:
                    raise ControllerTickError(
                        "operation_key_conflict",
                        f"operation key '{resolved_op_key}' already executed with different mode "
                        f"(cached mode {cached_op.get('mode')} != current {config.mode})",
                    )
                actual = read_actual_state(api_url=config.api_url, timeout_seconds=config.timeout_seconds)
                replayed_result = dict(cached_op.get("result") or {})
                replayed_result["status"] = "ok"
                replayed_result["controller_mode"] = config.mode
                replayed_result["provider_egress_attempted"] = False
                replayed_result["state_sequence_no"] = state.sequence_no
                replayed_result["operation_key"] = resolved_op_key
                replayed_result["request_fingerprint"] = request_fingerprint
                replayed_result["replayed"] = True
                replayed_result["deduplicated"] = True
                replayed_result["actual_readback"] = summarize_actual_readback(actual)
                return replayed_result

            store.save(state)
            active_writer = writer if writer is not None else build_loop_writer(dsn=config.database_url, state=state)
            result = run_controller_tick(config=config, state=state, store=store, writer=active_writer)
            result["replayed"] = False
            result["deduplicated"] = False
            if resolved_op_key:
                result["operation_key"] = resolved_op_key
                result["request_fingerprint"] = request_fingerprint
                state.record_operation(
                    resolved_op_key,
                    {
                        "executed_at": utc_now(),
                        "sequence_no": state.sequence_no,
                        "mode": config.mode,
                        "request_fingerprint": request_fingerprint,
                        "result": result,
                    },
                )
                store.save(state)
            return result
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


def _runtime_deployment() -> dict[str, Any]:
    runtime_instance_id = socket.gethostname()
    git_sha = str(os.getenv("GIT_SHA") or "unknown")
    package_root = Path(__file__).parent
    artifact_paths = sorted(package_root.rglob("*.py")) + [
        package_root / "requirements.txt",
        DEFAULT_DESIRED_STATE_PATH,
        package_root.parent / "control-plane" / "persona" / "required_data_sources.schema.json",
    ]
    artifact_hasher = sha256()
    for path in artifact_paths:
        artifact_hasher.update(str(path.relative_to(package_root.parent)).encode("utf-8"))
        artifact_hasher.update(path.read_bytes())
    artifact_digest = "application-sha256:" + artifact_hasher.hexdigest()
    image_digest = str(os.getenv("IMAGE_DIGEST") or artifact_digest)
    artifact_mtime = max(path.stat().st_mtime for path in artifact_paths)
    build_time = str(
        os.getenv("BUILD_TIME")
        or datetime.fromtimestamp(artifact_mtime, tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )
    return {
        "git_sha": git_sha,
        "image_digest": image_digest,
        "build_time": build_time,
        "deployment_id": str(
            os.getenv("SOURCE_INGEST_DEPLOYMENT_ID")
            or f"container:{runtime_instance_id}"
        ),
        "runtime_instance_id": runtime_instance_id,
        "identity_observed_at": utc_now(),
        "identity_complete": (
            git_sha not in {"", "unknown", "local-dev"}
            and image_digest not in {"", "unknown", "unresolved"}
        ),
    }


def _runtime_controller_id() -> str:
    base = str(os.getenv("PANTHEON_CONTROLLER_ID") or f"source-ingestion-{socket.gethostname()}")
    generation = str(os.getenv("SOURCE_INGEST_CONTROLLER_GENERATION_ID") or uuid4().hex[:12])
    return f"{base}:{generation}"


def _controller_tenant_id() -> str:
    return str(os.getenv("PANTHEON_TENANT_ID") or os.getenv("PANTHEON_BFF_TENANT_ID") or "default")


def _new_state() -> ControllerState:
    return ControllerState(
        controller_id=_runtime_controller_id(),
        controller_name=str(os.getenv("PANTHEON_CONTROLLER_NAME") or "source-ingestion-controller"),
        environment=str(os.getenv("PANTHEON_ENV") or "dev"),
        tenant_id=_controller_tenant_id(),
        deployment=_runtime_deployment(),
    )


def refresh_runtime_identity(state: ControllerState) -> ControllerState:
    """Fence a restarted process and refresh exact deployment identity."""

    environment = str(os.getenv("PANTHEON_ENV") or "dev")
    tenant_id = _controller_tenant_id()
    if state.environment != environment or state.tenant_id != tenant_id:
        raise ControllerStateError(
            "persisted controller state tenant/environment does not match this runtime"
        )
    state.controller_id = _runtime_controller_id()
    state.controller_name = str(os.getenv("PANTHEON_CONTROLLER_NAME") or "source-ingestion-controller")
    state.deployment = _runtime_deployment()
    state.started_at = utc_now()
    return state


def _write_alive(path: Path | None) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temp.write_text(utc_now(), encoding="utf-8")
    os.replace(temp, path)


def _controller_lease_seconds(config: ControllerConfig) -> int:
    """Every write holds exactly the configured lease (default 2x interval).

    The isolated harness and the deploy script wait this configured lease
    before handing the controller loop to another process, so a write must not
    fence longer. timeout_seconds is a per-request timeout, not a tick length:
    the bounded Taiwan pull runs with timeout 1800 and lease 10.
    """
    return int(config.lease_seconds)


def _controller_truth_fields(
    *,
    state: ControllerState,
    desired_meta: Mapping[str, Any],
    pre_actual: Mapping[str, Any],
    observed_at: str,
) -> dict[str, Any]:
    """Derive record desired/actual state from values this tick already read."""
    persona_count = int(desired_meta.get("persona_count") or 0)
    authority = str(desired_meta.get("authority") or "source-ingest.desired_state")
    actual_source = "source-ingest.controller_readback"
    unresolved = pre_actual.get("unresolved_dlq_count")
    return {
        "desired_state": {
            "present": persona_count > 0,
            "source": authority,
            "checked_at": str(desired_meta.get("read_at") or observed_at),
            "summary": (
                f"{persona_count} personas, "
                f"{int(desired_meta.get('requirement_count') or 0)} data requirements"
            ),
            "sources": [authority],
        },
        "downstream_actual_state": {
            "status": "ready" if pre_actual.get("connectors") is not None else "unknown",
            "source": actual_source,
            "checked_at": str(pre_actual.get("captured_at") or observed_at),
            "summary": (
                f"{int(pre_actual.get('connector_count') or 0)} connectors, "
                f"{int(pre_actual.get('source_record_count') or 0)} source records, "
                f"{unresolved if isinstance(unresolved, int) else 'unknown'} unresolved DLQ"
            ),
            "sources": [actual_source],
        },
        "evidence_refs": [
            f"source-ingest-controller:{state.controller_id}:tick:{state.sequence_no}",
        ],
    }


def run_controller_tick(
    *,
    config: ControllerConfig,
    state: ControllerState,
    store: ControllerStateStore,
    writer: LoopControllerWriterLike,
) -> dict[str, Any]:
    desired_meta: dict[str, Any] = {}
    reconcile: dict[str, Any] = {}
    schedule: dict[str, Any] = {}
    frontier_recovery: dict[str, Any] = {}
    pre_actual: dict[str, Any] = {}
    actual: dict[str, Any] = {}
    truth_fields: dict[str, Any] = {}
    lease_seconds = _controller_lease_seconds(config)
    validated_frontier_backlog = 0
    had_failures = state.consecutive_failures > 0
    state.record_tick_started()
    store.save(state)
    try:
        pre_actual = read_actual_state(api_url=config.api_url, timeout_seconds=config.timeout_seconds)
        personas, desired_meta = load_desired_state(timeout_seconds=config.timeout_seconds)
        truth_fields = _controller_truth_fields(
            state=state, desired_meta=desired_meta, pre_actual=pre_actual, observed_at=utc_now()
        )
        lease_seconds = _controller_lease_seconds(config)
        _async(
            writer.record_heartbeat(
                LOOP_ID,
                NON_TERMINAL_TRUTH_LEVEL,
                desired_state_query="persona/data requirement snapshot",
                actual_state_query=config.api_url.rstrip("/") + "/api/source-ingest/controller/readback",
                lease_duration_seconds=lease_seconds,
                payload={"deployment": state.deployment, "state_sequence_no": state.sequence_no},
                **truth_fields,
            )
        )
        _async(
            writer.record_tick(
                LOOP_ID,
                NON_TERMINAL_TRUTH_LEVEL,
                lease_duration_seconds=lease_seconds,
                payload={"state_sequence_no": state.sequence_no},
                **truth_fields,
            )
        )
        reconcile = reconcile_desired_state(
            api_url=config.api_url,
            personas=personas,
            desired_state_sha256=str(desired_meta["sha256"]),
            source_authority=str(desired_meta["authority"]),
            controller_token=config.controller_token,
            timeout_seconds=(
                max(config.timeout_seconds, STEADY_RECONCILE_RPC_TIMEOUT_SECONDS)
                if config.mode == COLLECTOR_STEADY_PULL_MODE
                else config.timeout_seconds
            ),
        )
        steady_pull_ids: list[str] = []
        if config.mode == COLLECTOR_STEADY_PULL_MODE:
            steady_actual = read_actual_state_with_fetch_bindings(
                api_url=config.api_url, timeout_seconds=config.timeout_seconds
            )
            steady_pull_ids = limit_collector_pull_batch(
                steady_actual,
                select_collector_pull_connectors(steady_actual, reconcile),
                # Claimed connectors run serially inside ONE scheduler HTTP request, so a steady
                # tick carries exactly one Collector pull (bounded by its own read budget);
                # the rest stay due for following ticks.
                limit=STEADY_PULLS_PER_REQUEST,
            )
        provider_egress_attempted = config.mode == RECONCILE_AND_PULL_MODE or bool(steady_pull_ids)
        if config.mode == RECONCILE_ONLY_MODE or (
            config.mode == COLLECTOR_STEADY_PULL_MODE and not steady_pull_ids
        ):
            schedule = {
                "mode": config.mode,
                "provider_egress_attempted": False,
                "summary": {
                    "total_reconciled_connectors": len(_connector_ids(reconcile)),
                    "total_provider_pulls": 0,
                },
            }
            actual = (
                read_actual_state_with_fetch_bindings(api_url=config.api_url, timeout_seconds=config.timeout_seconds)
                if config.mode == COLLECTOR_STEADY_PULL_MODE
                else read_actual_state(api_url=config.api_url, timeout_seconds=config.timeout_seconds)
            )
            _validate_due_state_readback(
                reconcile=reconcile,
                pre_actual=pre_actual,
                actual=actual,
                expected_controller_id=state.controller_id,
                expected_sequence_no=state.sequence_no,
                expected_deployment=state.deployment,
                collector_connector_ids=(
                    registered_collector_connector_ids(actual, reconcile)
                    if config.mode == COLLECTOR_STEADY_PULL_MODE
                    else ()
                ),
            )
        else:
            steady = config.mode == COLLECTOR_STEADY_PULL_MODE
            exclusive_connector_ids = steady_pull_ids if steady else sorted(set(config.exclusive_connector_ids))
            # The pre/post rule needs a pre-tick map that agrees with the pre-tick totals; otherwise
            # every unresolved entry in scope fails the tick, as before.
            pre_steady_dlq_trusted = _trusted_dlq_connector_counts(pre_actual)
            pre_steady_dlq = (
                scoped_unresolved_dlq_by_connector(pre_actual, exclusive_connector_ids)
                if pre_steady_dlq_trusted else {}
            )
            frontier_recovery = recover_explicit_frontier(
                api_url=config.api_url,
                recovery_connector_ids=config.frontier_recovery_connector_ids,
                allowed_pending_connector_ids=exclusive_connector_ids,
                controller_token=config.controller_token,
                timeout_seconds=config.timeout_seconds,
            )
            forced_connector_ids = (
                []
                if steady
                else exclusive_connector_ids
                if exclusive_connector_ids
                else sorted(set(_mutated_connector_ids(reconcile)) | set(config.force_connector_ids))
            )
            if not steady and (config.expected_frontier_ids or config.expected_run_date):
                pre_frontier_items = read_frontier_state(
                    api_url=config.api_url, timeout_seconds=config.timeout_seconds
                )
                _validate_expected_frontier_queue_head(
                    frontier_items=pre_frontier_items,
                    exclusive_connector_ids=exclusive_connector_ids,
                    expected_frontier_ids=config.expected_frontier_ids,
                    expected_run_date=config.expected_run_date,
                    max_concurrency=config.max_concurrency,
                    now_dt=datetime.now(timezone.utc),
                )
            schedule = run_schedule_tick(
                api_url=config.api_url,
                max_concurrency=STEADY_PULLS_PER_REQUEST if steady else config.max_concurrency,
                timeout_seconds=(
                    max(config.timeout_seconds, STEADY_PULL_RPC_TIMEOUT_SECONDS)
                    if steady
                    else config.timeout_seconds
                ),
                force_connector_ids=forced_connector_ids,
                exclusive_connector_ids=exclusive_connector_ids,
                controller_token=config.controller_token,
            )
            actual = read_actual_state(api_url=config.api_url, timeout_seconds=config.timeout_seconds)
            validated_frontier_backlog = _validate_terminal_readback(
                reconcile=reconcile,
                schedule=schedule,
                actual=actual,
                expected_controller_id=state.controller_id,
                expected_sequence_no=state.sequence_no,
                expected_deployment=state.deployment,
                expected_exclusive_connector_ids=exclusive_connector_ids,
                collector_connector_ids=steady_pull_ids if steady else (),
                session_selected_at=None if steady else config.session_selected_at,
                expected_frontier_ids=() if steady else config.expected_frontier_ids,
                expected_run_date="" if steady else config.expected_run_date,
                pre_unresolved_dlq_by_connector=pre_steady_dlq if pre_steady_dlq_trusted else None,
                frontier_items=(
                    read_frontier_state(api_url=config.api_url, timeout_seconds=config.timeout_seconds)
                    if exclusive_connector_ids
                    and any(
                        (actual.get("frontier_backlog_by_connector") or {}).get(connector_id)
                        for connector_id in exclusive_connector_ids
                    )
                    else ()
                ),
            )
        wanted_connector_ids = set(_connector_ids(reconcile))
        evidence_refs = [
            str(item.get("latest_source_record", {}).get("source_id"))
            for item in actual.get("connectors") or []
            if (
                isinstance(item, Mapping)
                and str(item.get("connector_id") or "") in wanted_connector_ids
                and isinstance(item.get("latest_source_record"), Mapping)
            )
        ]
        accepted_actual = summarize_actual_readback(actual)
        accepted_actual["pre_captured_at"] = pre_actual.get("captured_at")
        accepted_actual["validated_frontier_backlog"] = validated_frontier_backlog
        if provider_egress_attempted:
            accepted_actual["pre_existing_unresolved_dlq_by_connector"] = {
                k: v for k, v in pre_steady_dlq.items() if v
            }
            accepted_actual["pre_existing_unresolved_dlq_count"] = sum(pre_steady_dlq.values())
            accepted_actual["pre_existing_unresolved_dlq_backlog"] = preexisting_dlq_backlog(
                pre_actual if pre_steady_dlq_trusted else {}, exclusive_connector_ids
            )
        accepted_actual["validated_frontier_connector_ids"] = sorted(
            set(config.exclusive_connector_ids) | set(steady_pull_ids)
        )
        _async(
            writer.record_success(
                LOOP_ID,
                config.truth_level,
                summary=(
                    "desired connector and schedule state reconciled; provider egress not attempted"
                    if not provider_egress_attempted
                    else "desired state reconciled; scheduled ingestion terminal readback accepted"
                ),
                backlog=validated_frontier_backlog,
                lag=int(actual.get("max_lag_seconds") or 0),
                dlq_count=int(actual.get("unresolved_dlq_count") or 0),
                desired_state=truth_fields["desired_state"],
                downstream_actual_state=truth_fields["downstream_actual_state"],
                lease_duration_seconds=lease_seconds,
                evidence_refs=truth_fields["evidence_refs"]
                + [ref for ref in evidence_refs if ref and ref != "None"],
                payload={
                    "controller_mode": config.mode,
                    "provider_egress_attempted": provider_egress_attempted,
                    "desired_state": desired_meta,
                    "reconcile_summary": reconcile.get("summary"),
                    "frontier_recovery": frontier_recovery,
                    "schedule_summary": schedule.get("summary"),
                    "actual_readback": accepted_actual,
                },
            )
        )
        if had_failures:
            _async(
                writer.record_repair(
                    LOOP_ID,
                    "controller recovered after explicit failed/degraded tick",
                    config.truth_level,
                    desired_state=truth_fields["desired_state"],
                    downstream_actual_state=truth_fields["downstream_actual_state"],
                    lease_duration_seconds=lease_seconds,
                    evidence_refs=truth_fields["evidence_refs"]
                    + [ref for ref in evidence_refs if ref and ref != "None"],
                )
            )
        state.record_success(
            desired_state=desired_meta,
            reconcile={"summary": reconcile.get("summary"), "connector_ids": sorted(wanted_connector_ids)},
            schedule={
                "mode": config.mode,
                "provider_egress_attempted": provider_egress_attempted,
                "frontier_recovery": frontier_recovery,
                "summary": schedule.get("summary"),
            },
            actual_readback=accepted_actual,
        )
        store.save(state)
        retention = run_retention_sweep(
            api_url=config.api_url, controller_token=config.controller_token, timeout_seconds=config.timeout_seconds)
        continuation_pending = False
        if config.mode == COLLECTOR_STEADY_PULL_MODE and steady_pull_ids:
            # A pull just persisted: pending newest-session or ordered history rows
            # continue on the next bounded tick instead of idling a full cadence.
            # Terminal readback already contains the persisted outcome. Reuse it
            # with the registry bindings admitted earlier in this same tick;
            # another full readback/registry pair repeats host status and growing
            # evidence scans after every 15-second pull.
            bindings = {item["connector_id"]: item.get("fetch_binding")
                        for item in steady_actual.get("connectors") or [] if isinstance(item, Mapping)}
            continuation_actual = {**actual, "connectors": [
                {**item, "fetch_binding": bindings.get(item.get("connector_id"))}
                for item in actual.get("connectors") or [] if isinstance(item, Mapping)
            ]}
            continuation_pending = bool(select_collector_pull_connectors(continuation_actual, reconcile))
        return {
            "status": "ok",
            # Older unresolved dead letters of the selected scope: reported, not fatal (bounded per scope).
            **(
                {"pre_existing_unresolved_dlq_backlog": accepted_actual["pre_existing_unresolved_dlq_backlog"]}
                if "pre_existing_unresolved_dlq_backlog" in accepted_actual
                else {}
            ),
            "continuation_pending": continuation_pending,
            "controller_mode": config.mode,
            "provider_egress_attempted": provider_egress_attempted,
            "state_sequence_no": state.sequence_no,
            "desired_state": desired_meta,
            "reconcile_summary": reconcile.get("summary"),
            "frontier_recovery": frontier_recovery,
            "schedule_summary": schedule.get("summary"),
            "ran_frontier_runs": _extract_ran_frontier_runs(schedule, exclusive_connector_ids if provider_egress_attempted else ()),
            "ran_ingest_run_ids": [
                entry["ingest_run_id"]
                for entry in _extract_ran_frontier_runs(schedule, exclusive_connector_ids if provider_egress_attempted else ())
                if entry["ingest_run_id"]
            ],
            "actual_readback": state.actual_readback,
            "retention": retention,
        }
    except Exception as exc:
        error = exc if isinstance(exc, ControllerTickError) else ControllerTickError("controller", f"{type(exc).__name__}: {exc}")
        context = error.context
        state.record_failure(
            stage=error.stage,
            reason=str(error),
            desired_state=desired_meta or None,
            reconcile=(context.get("reconcile") or reconcile or None),
            schedule=(context.get("schedule") or schedule or None),
            actual_readback=(context.get("actual_readback") or actual or None),
        )
        store.save(state)
        try:
            _async(
                writer.record_failure(
                    LOOP_ID,
                    f"{error.stage}: {error}",
                    NON_TERMINAL_TRUTH_LEVEL,
                    dlq_count=_trusted_unresolved_dlq_count(actual),
                    lease_duration_seconds=lease_seconds,
                    payload={
                        "failure_stage": error.stage,
                        "state_sequence_no": state.sequence_no,
                        "desired_state": desired_meta,
                    },
                )
            )
        except Exception:
            # The original failure (including lease/store rejection) remains in
            # the checksummed local state and must not be replaced by logging.
            pass
        raise error
    finally:
        _write_alive(config.alive_path)


def next_tick_sleep_seconds(
    *,
    tick: int,
    startup_missed_ticks: int,
    interval_seconds: int,
    continuation_pending: bool = False,
    last_tick_failed: bool = False,
) -> int:
    """Return the sleep duration after ``tick`` before ``tick + 1``.

    When ``startup_missed_ticks > 1``, at most one immediate catch-up tick
    (``tick == 1``, dispatched at startup with zero initial delay) runs
    immediately; remaining missed ticks (``tick < startup_missed_ticks``) and
    any tick after a failure pace at the full normal cadence
    (``interval_seconds``) rather than back-to-back or at the 1-second
    continuation pause.
    """
    cadence = max(1, int(interval_seconds))
    if last_tick_failed:
        return cadence
    if int(startup_missed_ticks) > 1 and int(tick) < int(startup_missed_ticks):
        return cadence
    if continuation_pending:
        return min(cadence, CONTINUATION_PAUSE_SECONDS)
    return cadence


def run_controller_loop(
    *,
    config: ControllerConfig | None = None,
    store: ControllerStateStore | None = None,
    writer: LoopControlWriter | None = None,
    tick_fn: Any = None,
    sleep_fn: Any = None,
) -> int:
    resolved_config = config if config is not None else config_from_env()
    resolved_store = store if store is not None else ControllerStateStore(resolved_config.state_path)
    loaded_state = resolved_store.load()
    state = refresh_runtime_identity(loaded_state) if loaded_state is not None else _new_state()
    startup_missed = state.record_startup_missed(interval_seconds=resolved_config.interval_seconds)
    resolved_store.save(state)
    print(
        _canonical_json(
            {
                "event": "startup",
                "controller_id": state.controller_id,
                "deployment": state.deployment,
                "startup_missed_ticks": startup_missed,
                "state_sequence_no": state.sequence_no,
            }
        ),
        flush=True,
    )
    resolved_writer = (
        writer
        if writer is not None
        else build_loop_writer(dsn=resolved_config.database_url, state=state)
    )
    tick = 0
    last_tick_failed = False
    while True:
        tick += 1
        continuation_pending = False
        active_tick_fn = tick_fn if tick_fn is not None else run_controller_tick
        active_sleep_fn = sleep_fn if sleep_fn is not None else time.sleep
        try:
            result = active_tick_fn(config=resolved_config, state=state, store=resolved_store, writer=resolved_writer)
            last_tick_failed = False
            continuation_pending = result.get("continuation_pending") is True
            print(_canonical_json({"tick": tick, **result}), flush=True)
        except Exception as exc:
            last_tick_failed = True
            context = getattr(exc, "context", None)
            schedule = context.get("schedule") if isinstance(context, Mapping) else None
            failed_connectors = summarize_schedule(schedule)["failed"] if isinstance(schedule, Mapping) else []
            ran_frontier_runs = _extract_ran_frontier_runs(schedule, resolved_config.exclusive_connector_ids) if isinstance(schedule, Mapping) else []
            ran_ingest_run_ids = [entry["ingest_run_id"] for entry in ran_frontier_runs if entry["ingest_run_id"]]
            print(
                _canonical_json(
                    {
                        "tick": tick,
                        "status": "failed",
                        "stage": getattr(exc, "stage", "controller"),
                        "error": f"{type(exc).__name__}: {exc}",
                        "state_sequence_no": state.sequence_no,
                        **({"failed_connectors": failed_connectors} if failed_connectors else {}),
                        **({"ran_frontier_runs": ran_frontier_runs} if ran_frontier_runs else {}),
                        **({"ran_ingest_run_ids": ran_ingest_run_ids} if ran_ingest_run_ids else {}),
                    }
                ),
                flush=True,
            )
        if resolved_config.max_ticks and tick >= resolved_config.max_ticks:
            return 1 if last_tick_failed else 0
        sleep_seconds = next_tick_sleep_seconds(
            tick=tick,
            startup_missed_ticks=startup_missed,
            interval_seconds=resolved_config.interval_seconds,
            continuation_pending=continuation_pending,
            last_tick_failed=last_tick_failed,
        )
        active_sleep_fn(sleep_seconds)


def main() -> int:
    return run_controller_loop()


if __name__ == "__main__":  # pragma: no cover - exercised through compose and smoke tests.
    raise SystemExit(main())
