"""Hosted stimulus for LOOP-PROD-TEL-002 canonical paper lifecycle proof.

The stimulus does not write telemetry directly.  It discovers an active paper
RuntimeBinding, enqueues one identity-complete signal onto that binding's
pending Redis queue, waits for the existing paper runtime to emit a
``position_snapshot``, and then triggers scheduled reconciliation so the
read-only hosted probe can prove the committed aggregate.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
import os
import re
from pathlib import Path
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.error
import urllib.request

from services.execution.lean_runtime.paper_signal_producer import BoundedPaperStrategy
from services.execution.lean_runtime.pending_signal_store import (
    RedisPendingSignalStore,
    binding_queue_key,
)
from services.execution.lean_runtime.signal_producer import DecisionSignalProducer
from services.runtime_auth import resolve_runtime_manager_auth
from services.trade_journey.hosted_lifecycle_probe import (
    PAPER_GATE_REJECTION_REASONS,
    _atomic_write_json,
)
from services.trade_journey.telemetry_rows import decode_event_payload


SCHEMA_VERSION = "pantheon.loop-prod-tel-002-hosted-stimulus.v1"
TASK_ID = "LOOP-PROD-TEL-002"
_REQUIRED_BINDING_FIELDS = (
    "binding_id",
    "runtime_id",
    "capital_pool_id",
    "artifact_id",
    "artifact_version",
    "persona_capital_binding_id",
)

JsonGetter = Callable[..., Mapping[str, Any]]
JsonPoster = Callable[..., Mapping[str, Any]]
StoreFactory = Callable[[Mapping[str, Any]], Any]
Sleeper = Callable[[float], None]
Clock = Callable[[], float]
NowFactory = Callable[[], str]
CommittedIdentityGetter = Callable[..., Mapping[str, Any] | None]


class StimulusError(RuntimeError):
    """A redaction-safe, fail-closed stimulus rejection."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        timed_out: bool = False,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.safe_message = message
        self.timed_out = timed_out
        self.safe_details = dict(details or {})


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def _headers(token: str | None = None, tenant_id: str | None = None) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if tenant_id:
        headers["X-Tenant-Id"] = tenant_id
    return headers


def _urlopen_json(request: urllib.request.Request, timeout: float) -> Mapping[str, Any]:
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            payload = json.loads(response.read())
            if not isinstance(payload, Mapping):
                raise ValueError("HTTP JSON response must be an object")
            return payload
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise StimulusError(
                "outbound_auth_rejected",
                f"outbound request was rejected with HTTP {int(exc.code)}",
                details={"http_status": int(exc.code)},
            ) from exc
        raise


def _http_get_json(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 10.0,
) -> Mapping[str, Any]:
    request = urllib.request.Request(
        url,
        headers=dict(headers or {"Accept": "application/json"}),
        method="GET",
    )
    return _urlopen_json(request, timeout)


def _http_post_json(
    url: str,
    payload: Mapping[str, Any],
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 10.0,
) -> Mapping[str, Any]:
    request_headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        **dict(headers or {}),
    }
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, separators=(",", ":"), sort_keys=True).encode(
            "utf-8"
        ),
        headers=request_headers,
        method="POST",
    )
    return _urlopen_json(request, timeout)


def _http_error(code: str, message: str, exc: BaseException) -> StimulusError:
    error = StimulusError(code, message)
    error.__cause__ = exc
    return error


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _parse_utc(value: Any) -> datetime | None:
    raw = _clean(value)
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _safe_queue_depth(store: Any) -> int | None:
    queue_depth = getattr(store, "queue_depth", None)
    if not callable(queue_depth):
        return None
    try:
        return int(queue_depth())
    except Exception:  # noqa: BLE001 - diagnostics must not mask the root error
        return None


def _safe_receipt_details(receipt: Mapping[str, Any]) -> dict[str, Any]:
    details: dict[str, Any] = {}
    for key in (
        "binding_id",
        "event_id",
        "status",
        "terminal",
        "retryable",
        "outcome",
        "attempt_count",
        "reason",
        "http_status",
        "error",
    ):
        value = receipt.get(key)
        if value not in (None, "", [], {}):
            details[key] = value
    return details


def _safe_worker_details(worker: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(worker, Mapping):
        return {}
    details: dict[str, Any] = {}
    for key in (
        "binding_id",
        "runtime_id",
        "capital_pool_id",
        "status",
        "started_at",
        "last_heartbeat_at",
        "heartbeat_status",
        "restart_count",
        "last_exit_code",
        "last_error",
    ):
        value = worker.get(key)
        if value not in (None, "", [], {}):
            details[key] = value
    return details


def _safe_identity_details(identity: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(identity, Mapping):
        return {}
    details: dict[str, Any] = {}
    for key in (
        "event_id",
        "event_type",
        "created_at",
        "binding_id",
        "runtime_id",
        "capital_pool_id",
        "run_id",
        "signal_id",
        "sequence_no",
        "source_mode",
        "environment",
        "execution_mode",
        "deployment_stage",
    ):
        value = identity.get(key)
        if value not in (None, "", [], {}):
            details[key] = value
    return details


def _row_time(value: Any) -> str:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return _clean(value)


def _committed_lifecycle_identity_from_row(row: Mapping[str, Any]) -> dict[str, Any]:
    event = decode_event_payload(row.get("payload"))
    metadata = event.get("metadata") if isinstance(event.get("metadata"), Mapping) else {}
    return {
        "event_id": _clean(row.get("event_id") or event.get("event_id")),
        "event_type": _clean(row.get("event_type") or event.get("event_type")),
        "created_at": _row_time(row.get("created_at") or event.get("created_at")),
        "binding_id": _clean(
            event.get("binding_id")
            or event.get("runtime_binding_id")
            or metadata.get("binding_id")
            or metadata.get("runtime_binding_id")
        ),
        "runtime_id": _clean(event.get("runtime_id") or metadata.get("runtime_id")),
        "capital_pool_id": _clean(
            event.get("capital_pool_id") or metadata.get("capital_pool_id")
        ),
        "run_id": _clean(event.get("run_id") or metadata.get("run_id")),
        "signal_id": _clean(event.get("signal_id") or metadata.get("signal_id")),
        "sequence_no": event.get("sequence_no") or metadata.get("sequence_no"),
        "source_mode": _clean(event.get("source_mode") or metadata.get("source_mode")),
        "environment": _clean(
            event.get("environment")
            or event.get("deployment_stage")
            or metadata.get("environment")
        ),
        "execution_mode": _clean(
            event.get("execution_mode") or metadata.get("execution_mode")
        ),
        "deployment_stage": _clean(
            event.get("deployment_stage")
            or event.get("environment")
            or metadata.get("deployment_stage")
            or metadata.get("environment")
        ),
        "reason": _clean(metadata.get("reason") or event.get("reason")),
        "metadata": dict(metadata),
    }


def _is_sell_without_holdings_identity(identity: Mapping[str, Any]) -> bool:
    if _clean(identity.get("event_type")) != "order_rejection":
        return False
    metadata = identity.get("metadata") if isinstance(identity.get("metadata"), Mapping) else {}
    reason = _clean(identity.get("reason") or metadata.get("reason"))
    return reason == "sell_without_holdings"


# Static, code-owned reason constants (never request data), so safe to inline.
_GATE_REASON_SQL_LIST = ", ".join(
    "'" + reason.replace("'", "''") + "'" for reason in sorted(PAPER_GATE_REJECTION_REASONS)
)


def _is_nonfill_terminal_identity(identity: Mapping[str, Any]) -> bool:
    """A journey-ending event that never fills: a gate rejection or a recorded no trade."""
    event_type = _clean(identity.get("event_type"))
    metadata = identity.get("metadata") if isinstance(identity.get("metadata"), Mapping) else {}
    if event_type == "order_rejection":
        reason = _clean(identity.get("reason") or metadata.get("reason"))
        return reason in PAPER_GATE_REJECTION_REASONS
    if event_type == "paper_order_simulated":
        return bool(_clean(metadata.get("noop_reason"))) or (
            _clean(metadata.get("decision_status")) == "no_order"
        )
    return False


def _identity_is_target_position(
    identity: Mapping[str, Any],
    *,
    binding: Mapping[str, Any],
    run_id: str,
    require_identity_binding: bool,
) -> bool:
    binding_id = _clean(binding.get("binding_id"))
    runtime_id = _clean(binding.get("runtime_id"))
    sequence_no = identity.get("sequence_no")
    if isinstance(sequence_no, bool) or not isinstance(sequence_no, int):
        return False
    if require_identity_binding:
        if _clean(identity.get("binding_id")) != binding_id:
            return False
        if runtime_id and _clean(identity.get("runtime_id")) != runtime_id:
            return False
    event_type = _clean(identity.get("event_type"))
    is_valid_terminal = (
        (event_type == "position_snapshot" and sequence_no >= 5)
        or (_is_nonfill_terminal_identity(identity) and sequence_no >= 3)
    )
    return (
        _clean(identity.get("run_id")) == run_id
        and is_valid_terminal
        and _clean(identity.get("environment")).lower() == "paper"
        and _clean(identity.get("execution_mode")).lower() == "paper"
        and _clean(identity.get("deployment_stage")).lower() == "paper"
        and _clean(identity.get("source_mode")).lower() == "live"
    )


def fetch_committed_lifecycle_identity(
    telemetry_db_dsn: str,
    *,
    binding: Mapping[str, Any],
    run_id: str,
) -> Mapping[str, Any] | None:
    """Read the exact stimulus terminal lifecycle event from committed telemetry."""
    binding_id = _clean(binding.get("binding_id"))
    runtime_id = _clean(binding.get("runtime_id"))
    if not _clean(telemetry_db_dsn) or not binding_id or not run_id:
        return None

    async def _query() -> Mapping[str, Any] | None:
        try:
            import asyncpg  # type: ignore[import]

            conn = await asyncpg.connect(telemetry_db_dsn)
            try:
                row = await conn.fetchrow(
                    f"""
                    SELECT ingested_seq, ingested_at, event_id, event_type, created_at, payload
                    FROM telemetry_events
                    WHERE (
                        event_type = 'position_snapshot'
                        OR (
                          event_type = 'order_rejection'
                          AND (
                            payload::jsonb -> 'metadata' ->> 'reason' IN ({_GATE_REASON_SQL_LIST})
                            OR payload::jsonb ->> 'reason' IN ({_GATE_REASON_SQL_LIST})
                          )
                        )
                        OR (
                          event_type = 'paper_order_simulated'
                          AND (
                            COALESCE(payload::jsonb -> 'metadata' ->> 'noop_reason', '') <> ''
                            OR payload::jsonb -> 'metadata' ->> 'decision_status' = 'no_order'
                          )
                        )
                      )
                      AND (
                        payload::jsonb ->> 'run_id' = $1
                        OR payload::jsonb -> 'metadata' ->> 'run_id' = $1
                      )
                      AND (
                        payload::jsonb ->> 'binding_id' = $2
                        OR payload::jsonb ->> 'runtime_binding_id' = $2
                        OR payload::jsonb -> 'metadata' ->> 'binding_id' = $2
                        OR payload::jsonb -> 'metadata' ->> 'runtime_binding_id' = $2
                      )
                      AND (
                        $3::text = ''
                        OR payload::jsonb ->> 'runtime_id' = $3
                        OR payload::jsonb -> 'metadata' ->> 'runtime_id' = $3
                      )
                    ORDER BY ingested_seq DESC
                    LIMIT 1
                    """,
                    run_id,
                    binding_id,
                    runtime_id,
                )
            finally:
                await conn.close()
        except Exception as exc:  # noqa: BLE001 - never expose DSN or row content
            raise StimulusError(
                "telemetry_committed_query_failed",
                "committed telemetry lifecycle query failed",
            ) from exc
        if row is None:
            return None
        try:
            identity = _committed_lifecycle_identity_from_row(dict(row))
        except ValueError as exc:
            raise StimulusError(
                "telemetry_committed_payload_invalid",
                "committed telemetry lifecycle payload could not be decoded",
            ) from exc
        if _identity_is_target_position(
            identity,
            binding=binding,
            run_id=run_id,
            require_identity_binding=True,
        ):
            return identity
        return None

    return asyncio.run(_query())


def _is_ambiguous_reconciliation_receipt(receipt: Mapping[str, Any]) -> bool:
    status = _clean(receipt.get("status"))
    outcome = _clean(receipt.get("outcome"))
    if status == "ambiguous_timeout":
        return True
    if status != "retryable_error":
        return False
    if outcome == "ambiguous":
        return True
    return receipt.get("http_status") is None and bool(receipt.get("retryable"))


def fetch_active_paper_bindings(
    runtime_manager_url: str,
    token: str | None,
    *,
    http_get_json: JsonGetter = _http_get_json,
) -> list[dict[str, Any]]:
    url = (
        runtime_manager_url.rstrip("/")
        + "/api/runtime-fleet/desired-state?stage=paper"
    )
    try:
        auth = resolve_runtime_manager_auth(token=token, env={
            **os.environ,
            "PANTHEON_RUNTIME_MANAGER_TOKEN": "",
            "PANTHEON_RUNTIME_MANAGER_TOKEN_FILE": "",
            "PANTHEON_RUNTIME_MANAGER_ACTOR_ID": "hosted-lifecycle-stimulus",
            "PANTHEON_RUNTIME_MANAGER_ROLES": "operator",
        })
        if token is None and (
            auth.source != "jwt_mint" or not auth.tenant_id
            or auth.tenant_id == "*" or "," in auth.tenant_id
        ):
            raise ValueError("Runtime JWT signing configuration and tenant are required")
        headers = {**_headers(tenant_id=auth.tenant_id), **auth.headers()}
        payload = http_get_json(url, headers=headers, timeout=10.0)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise _http_error(
            "runtime_manager_unavailable",
            "runtime-manager desired-state query failed",
            exc,
        )
    bindings = payload.get("bindings")
    if not isinstance(bindings, list):
        raise StimulusError(
            "runtime_manager_response_invalid",
            "runtime-manager desired-state response was malformed",
        )
    return [dict(item) for item in bindings if isinstance(item, Mapping)]


def fetch_running_paper_workers(
    paper_fleet_reconciler_url: str,
    *,
    http_get_json: JsonGetter = _http_get_json,
) -> list[dict[str, Any]]:
    url = paper_fleet_reconciler_url.rstrip("/") + "/api/fleet/state"
    try:
        payload = http_get_json(url, timeout=10.0)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise _http_error(
            "paper_fleet_reconciler_unavailable",
            "paper fleet reconciler state query failed",
            exc,
        )
    workers = payload.get("workers")
    if not isinstance(workers, list):
        raise StimulusError(
            "paper_fleet_reconciler_response_invalid",
            "paper fleet reconciler state response was malformed",
        )
    return [dict(item) for item in workers if isinstance(item, Mapping)]


def _binding_stage(binding: Mapping[str, Any]) -> str:
    metadata = binding.get("metadata") if isinstance(binding.get("metadata"), Mapping) else {}
    return _clean(
        binding.get("deployment_mode")
        or binding.get("deployment_stage")
        or binding.get("environment")
        or metadata.get("environment")
    ).lower()


def _running_worker_by_binding(
    workers: Sequence[Mapping[str, Any]],
) -> dict[str, Mapping[str, Any]]:
    running: dict[str, Mapping[str, Any]] = {}
    for worker in workers:
        binding_id = _clean(worker.get("binding_id"))
        if not binding_id:
            continue
        if _clean(worker.get("status")).lower() != "running":
            continue
        running[binding_id] = worker
    return running


def _worker_matches_binding(
    worker: Mapping[str, Any] | None,
    binding: Mapping[str, Any],
) -> bool:
    if worker is None:
        return False
    if _clean(worker.get("status")).lower() != "running":
        return False
    if _clean(worker.get("binding_id")) != _clean(binding.get("binding_id")):
        return False
    if _clean(worker.get("runtime_id")) != _clean(binding.get("runtime_id")):
        return False
    if _clean(worker.get("capital_pool_id")) != _clean(binding.get("capital_pool_id")):
        return False
    return True


def _fresh_worker_heartbeat(
    worker: Mapping[str, Any],
    *,
    max_age_seconds: float,
) -> bool:
    heartbeat_at = _parse_utc(worker.get("last_heartbeat_at"))
    if heartbeat_at is None:
        return False
    started_at = _parse_utc(worker.get("started_at"))
    if started_at is not None and (heartbeat_at - started_at).total_seconds() < -5:
        return False
    age_seconds = (datetime.now(timezone.utc) - heartbeat_at).total_seconds()
    if age_seconds < -30:
        return False
    return age_seconds <= max(1.0, float(max_age_seconds))


def _matching_worker_for_binding(
    workers: Sequence[Mapping[str, Any]],
    binding: Mapping[str, Any],
) -> Mapping[str, Any] | None:
    running_by_binding = _running_worker_by_binding(workers)
    worker = running_by_binding.get(_clean(binding.get("binding_id")))
    if _worker_matches_binding(worker, binding):
        return worker
    return None


def select_active_paper_binding(
    bindings: Sequence[Mapping[str, Any]],
    *,
    running_workers: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    running_by_binding = (
        _running_worker_by_binding(running_workers)
        if running_workers is not None
        else None
    )
    active_paper_binding_seen = False
    for binding in bindings:
        if _clean(binding.get("status")).lower() != "active":
            continue
        if _binding_stage(binding) != "paper":
            continue
        active_paper_binding_seen = True
        if any(not _clean(binding.get(field)) for field in _REQUIRED_BINDING_FIELDS):
            continue
        if running_by_binding is not None:
            worker = running_by_binding.get(_clean(binding.get("binding_id")))
            if not _worker_matches_binding(worker, binding):
                continue
        return dict(binding)
    if active_paper_binding_seen and running_by_binding is not None:
        raise StimulusError(
            "no_running_paper_worker",
            "no active paper binding had a running paper runtime worker",
        )
    raise StimulusError(
        "no_active_paper_binding",
        "no active paper binding with complete lifecycle identity was available",
    )


def wait_for_ready_paper_worker(
    *,
    paper_fleet_reconciler_url: str,
    binding: Mapping[str, Any],
    timeout_seconds: float,
    poll_seconds: float,
    heartbeat_max_age_seconds: float,
    initial_workers: Sequence[Mapping[str, Any]] | None = None,
    http_get_json: JsonGetter = _http_get_json,
    sleeper: Sleeper = time.sleep,
    monotonic: Clock = time.monotonic,
) -> Mapping[str, Any]:
    deadline = monotonic() + max(0.0, timeout_seconds)
    workers_to_check = list(initial_workers or [])
    last_worker: Mapping[str, Any] | None = None
    while True:
        if workers_to_check:
            workers = workers_to_check
            workers_to_check = []
        else:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise StimulusError(
                    "paper_worker_not_ready",
                    "paper runtime worker did not publish a fresh heartbeat before stimulus",
                    timed_out=True,
                    details={
                        "binding_id": _clean(binding.get("binding_id")),
                        "runtime_id": _clean(binding.get("runtime_id")),
                        "last_worker": _safe_worker_details(last_worker),
                    },
                )
            workers = fetch_running_paper_workers(
                paper_fleet_reconciler_url,
                http_get_json=http_get_json,
            )
        worker = _matching_worker_for_binding(workers, binding)
        if worker is not None:
            last_worker = worker
            if _fresh_worker_heartbeat(
                worker,
                max_age_seconds=heartbeat_max_age_seconds,
            ):
                return dict(worker)
        sleeper(min(max(0.05, poll_seconds), max(0.0, deadline - monotonic())))


def _default_store_factory(signal_store_url: str) -> StoreFactory:
    if not _clean(signal_store_url):
        raise StimulusError(
            "signal_store_not_configured",
            "SIGNAL_STORE_URL is required to enqueue paper stimulus",
        )

    def store_for(binding: Mapping[str, Any]) -> RedisPendingSignalStore:
        binding_id = _clean(binding.get("binding_id"))
        return RedisPendingSignalStore(
            signal_store_url,
            queue_key=binding_queue_key(binding_id),
        )

    return store_for


def enqueue_stimulus_signal(
    binding: Mapping[str, Any],
    *,
    now_iso: str,
    store_factory: StoreFactory,
    quantity: float = 7.0,
    symbol: str = "AAPL.US",
) -> dict[str, Any]:
    decision = BoundedPaperStrategy(quantity=quantity, symbol=symbol)(binding, now_iso)
    store = store_factory(binding)
    try:
        batch = DecisionSignalProducer(store).produce(
            decision,
            now_iso=now_iso,
            strategy_id=_clean(decision.get("strategy_id")) or None,
            source_worker="loop-prod-tel-002-hosted-stimulus",
            binding_id=_clean(binding.get("binding_id")),
            runtime_id=_clean(binding.get("runtime_id")),
            run_id=_clean(decision.get("run_id")),
        )
    except Exception as exc:  # noqa: BLE001 - never expose Redis/payload details
        raise StimulusError(
            "signal_enqueue_failed",
            "paper stimulus signal enqueue failed",
        ) from exc
    if batch.count < 1:
        raise StimulusError(
            "signal_enqueue_failed",
            "paper stimulus did not enqueue a signal",
        )
    signal_ids = [_clean(signal.get("signal_id")) for signal in batch.signals]
    return {
        "run_id": _clean(decision.get("run_id")),
        "signal_ids": [value for value in signal_ids if value],
        "signal_count": batch.count,
        "queue_key": binding_queue_key(_clean(binding.get("binding_id"))),
    }


def _summaries(payload: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = payload.get("summaries")
    if not isinstance(raw, list):
        raise StimulusError(
            "telemetry_response_invalid",
            "telemetry runtime summaries response was malformed",
        )
    return [item for item in raw if isinstance(item, Mapping)]


def _matching_lifecycle_identity(
    summaries: Sequence[Mapping[str, Any]],
    *,
    binding: Mapping[str, Any],
    run_id: str,
) -> tuple[Mapping[str, Any], Mapping[str, Any]] | None:
    binding_id = _clean(binding.get("binding_id"))
    runtime_id = _clean(binding.get("runtime_id"))
    for summary in summaries:
        if _clean(summary.get("binding_id") or summary.get("runtime_binding_id")) != binding_id:
            continue
        if runtime_id and _clean(summary.get("runtime_id")) != runtime_id:
            continue
        identity = summary.get("last_lifecycle_identity")
        if not isinstance(identity, Mapping):
            continue
        if _identity_is_target_position(
            identity,
            binding=binding,
            run_id=run_id,
            require_identity_binding=False,
        ):
            return summary, identity
    return None


def _latest_lifecycle_identity_for_binding(
    summaries: Sequence[Mapping[str, Any]],
    *,
    binding: Mapping[str, Any],
) -> Mapping[str, Any] | None:
    binding_id = _clean(binding.get("binding_id"))
    runtime_id = _clean(binding.get("runtime_id"))
    for summary in summaries:
        if _clean(summary.get("binding_id") or summary.get("runtime_binding_id")) != binding_id:
            continue
        if runtime_id and _clean(summary.get("runtime_id")) != runtime_id:
            continue
        identity = summary.get("last_lifecycle_identity")
        if isinstance(identity, Mapping):
            return identity
    return None


def wait_for_lifecycle_summary(
    *,
    telemetry_url: str,
    binding: Mapping[str, Any],
    run_id: str,
    timeout_seconds: float,
    poll_seconds: float,
    telemetry_db_dsn: str | None = None,
    headers: Mapping[str, str] | None = None,
    http_get_json: JsonGetter = _http_get_json,
    committed_identity_getter: CommittedIdentityGetter = fetch_committed_lifecycle_identity,
    sleeper: Sleeper = time.sleep,
    monotonic: Clock = time.monotonic,
) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    endpoint = telemetry_url.rstrip("/") + "/api/telemetry/runtime-summaries"
    deadline = monotonic() + max(0.0, timeout_seconds)
    last_identity: Mapping[str, Any] | None = None
    summary_seen = False
    committed_dsn = _clean(telemetry_db_dsn)
    while True:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise StimulusError(
                "lifecycle_signal_timeout",
                "paper runtime did not publish the stimulus lifecycle snapshot before the deadline",
                timed_out=True,
                details={
                    "binding_id": _clean(binding.get("binding_id")),
                    "runtime_id": _clean(binding.get("runtime_id")),
                    "run_id": run_id,
                    "summary_seen": summary_seen,
                    "last_lifecycle_identity": _safe_identity_details(last_identity),
                    "committed_telemetry_checked": bool(committed_dsn),
                },
            )
        if committed_dsn:
            identity = committed_identity_getter(
                committed_dsn,
                binding=binding,
                run_id=run_id,
            )
            if identity is not None:
                return {"source": "telemetry_events"}, identity
        try:
            payload = http_get_json(
                endpoint, headers=headers, timeout=min(10.0, remaining)
            )
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            if committed_dsn:
                sleeper(min(max(0.05, poll_seconds), max(0.0, deadline - monotonic())))
                continue
            raise _http_error(
                "telemetry_unavailable",
                "telemetry runtime summaries query failed",
                exc,
            )
        summaries = _summaries(payload)
        latest = _latest_lifecycle_identity_for_binding(
            summaries,
            binding=binding,
        )
        if latest is not None:
            last_identity = latest
            summary_seen = True
        match = _matching_lifecycle_identity(
            summaries,
            binding=binding,
            run_id=run_id,
        )
        if match is not None:
            summary, identity = match
            confirmation = dict(summary)
            confirmation.setdefault("source", "runtime_summaries")
            return confirmation, identity
        sleeper(min(max(0.05, poll_seconds), max(0.0, deadline - monotonic())))


def trigger_reconciliation(
    *,
    reconciliation_url: str,
    binding_id: str,
    tick_id: str,
    timeout_seconds: float = 60.0,
    allow_timeout: bool = False,
    headers: Mapping[str, str] | None = None,
    http_post_json: JsonPoster = _http_post_json,
) -> Mapping[str, Any]:
    endpoint = (
        reconciliation_url.rstrip()
        .rstrip("/")
        + "/api/reconciliation-drift/scheduled-reconcile"
    )
    try:
        payload = http_post_json(
            endpoint,
            {
                "tick_id": tick_id,
                "binding_id": binding_id,
                "dispatch_incidents": False,
                "lifecycle_only": True,
            },
            headers=headers,
            timeout=timeout_seconds,
        )
    except urllib.error.HTTPError as exc:
        raise _http_error(
            "reconciliation_http_error",
            f"scheduled reconciliation returned HTTP {int(exc.code)}",
            exc,
        )
    except TimeoutError as exc:
        if allow_timeout:
            return {
                "binding_id": binding_id,
                "event_id": None,
                "status": "ambiguous_timeout",
                "terminal": False,
                "retryable": True,
                "timed_out": True,
            }
        raise _http_error(
            "reconciliation_timeout",
            "scheduled reconciliation request timed out",
            exc,
        )
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise _http_error(
            "reconciliation_unavailable",
            "scheduled reconciliation request failed",
            exc,
        )
    results = payload.get("lifecycle_append_results")
    owner_status = re.sub(
        r"[^a-z0-9_]", "_", _clean(payload.get("failure_code") or payload.get("status")).lower()
    )[:48]
    if not isinstance(results, list) and owner_status and _clean(payload.get("detail")):
        raise StimulusError(
            f"reconciliation_owner_{owner_status}",
            "scheduled reconciliation owner reported a non-success status",
            details={"owner_status": owner_status},
        )
    if not isinstance(results, list):
        raise StimulusError(
            "reconciliation_response_invalid",
            "scheduled reconciliation response was malformed",
        )
    for receipt in results:
        if not isinstance(receipt, Mapping):
            continue
        if _clean(receipt.get("binding_id")) != binding_id:
            continue
        if _clean(receipt.get("status")) == "accepted" and _clean(receipt.get("event_id")):
            return dict(receipt)
        if _clean(receipt.get("status")) in {"skipped", "noop"} and _clean(
            receipt.get("reason")
        ) in {"lifecycle_noop_order_closed", "sell_without_holdings"}:
            return dict(receipt)
        if allow_timeout and _is_ambiguous_reconciliation_receipt(receipt):
            ambiguous_receipt = dict(receipt)
            ambiguous_receipt["ambiguous"] = True
            return ambiguous_receipt
        raise StimulusError(
            "reconciliation_append_not_accepted",
            "scheduled reconciliation did not accept a lifecycle append for the stimulus binding",
            details={"reconciliation_receipt": _safe_receipt_details(receipt)},
        )
    raise StimulusError(
        "reconciliation_append_not_accepted",
        "scheduled reconciliation did not return a lifecycle receipt for the stimulus binding",
    )


def run_stimulus(
    *,
    runtime_manager_url: str,
    runtime_manager_token: str | None,
    paper_fleet_reconciler_url: str,
    telemetry_url: str,
    reconciliation_url: str,
    signal_store_url: str,
    timeout_seconds: float,
    poll_seconds: float,
    worker_ready_timeout_seconds: float = 120.0,
    worker_heartbeat_max_age_seconds: float = 120.0,
    reconciliation_timeout_seconds: float = 60.0,
    allow_ambiguous_reconciliation: bool = False,
    telemetry_db_dsn: str | None = None,
    telemetry_token: str | None = None,
    reconciliation_token: str | None = None,
    tenant_id: str | None = None,
    quantity: float = 7.0,
    symbol: str = "AAPL.US",
    http_get_json: JsonGetter = _http_get_json,
    http_post_json: JsonPoster = _http_post_json,
    committed_identity_getter: CommittedIdentityGetter = fetch_committed_lifecycle_identity,
    store_factory: StoreFactory | None = None,
    sleeper: Sleeper = time.sleep,
    monotonic: Clock = time.monotonic,
    now_factory: NowFactory = _utc_now,
) -> dict[str, Any]:
    bindings = fetch_active_paper_bindings(
        runtime_manager_url,
        runtime_manager_token,
        http_get_json=http_get_json,
    )
    workers = fetch_running_paper_workers(
        paper_fleet_reconciler_url,
        http_get_json=http_get_json,
    )
    binding = select_active_paper_binding(
        bindings,
        running_workers=workers,
    )
    if store_factory is None:
        store_factory = _default_store_factory(signal_store_url)
    ready_worker = wait_for_ready_paper_worker(
        paper_fleet_reconciler_url=paper_fleet_reconciler_url,
        binding=binding,
        timeout_seconds=worker_ready_timeout_seconds,
        poll_seconds=poll_seconds,
        heartbeat_max_age_seconds=worker_heartbeat_max_age_seconds,
        initial_workers=workers,
        http_get_json=http_get_json,
        sleeper=sleeper,
        monotonic=monotonic,
    )
    store = store_factory(binding)
    now_iso = now_factory()
    enqueued = enqueue_stimulus_signal(
        binding,
        now_iso=now_iso,
        store_factory=lambda _binding: store,
        quantity=quantity,
        symbol=symbol,
    )
    try:
        confirmation, identity = wait_for_lifecycle_summary(
            telemetry_url=telemetry_url,
            binding=binding,
            run_id=enqueued["run_id"],
            timeout_seconds=timeout_seconds,
            poll_seconds=poll_seconds,
            telemetry_db_dsn=telemetry_db_dsn,
            headers=_headers(telemetry_token, tenant_id),
            http_get_json=http_get_json,
            committed_identity_getter=committed_identity_getter,
            sleeper=sleeper,
            monotonic=monotonic,
        )
    except StimulusError as exc:
        if exc.code == "lifecycle_signal_timeout":
            details = dict(exc.safe_details)
            details.update(
                {
                    "worker": _safe_worker_details(ready_worker),
                    "queue_key": enqueued["queue_key"],
                    "signal_count": enqueued["signal_count"],
                }
            )
            queue_depth = _safe_queue_depth(store)
            if queue_depth is not None:
                details["queue_depth_after_timeout"] = queue_depth
            raise StimulusError(
                exc.code,
                exc.safe_message,
                timed_out=exc.timed_out,
                details=details,
            ) from exc
        raise
    tick_id = f"loop-prod-tel-002-{enqueued['run_id']}"
    if _is_nonfill_terminal_identity(identity):
        # Nothing was submitted or filled, so there is no order to reconcile.
        receipt: Mapping[str, Any] = {
            "binding_id": _clean(binding.get("binding_id")),
            "event_id": "",
            "status": (
                "skipped_sell_without_holdings"
                if _is_sell_without_holdings_identity(identity)
                else "skipped_nonfill_terminal"
            ),
            "terminal_event_type": _clean(identity.get("event_type")),
        }
    else:
        receipt = trigger_reconciliation(
            reconciliation_url=reconciliation_url,
            binding_id=_clean(binding.get("binding_id")),
            tick_id=tick_id,
            timeout_seconds=reconciliation_timeout_seconds,
            allow_timeout=allow_ambiguous_reconciliation,
            headers=_headers(reconciliation_token, tenant_id),
            http_post_json=http_post_json,
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "task_id": TASK_ID,
        "outcome": "passed",
        "observed_at": _utc_now(),
        "stimulus": {
            "binding_id": _clean(binding.get("binding_id")),
            "runtime_id": _clean(binding.get("runtime_id")),
            "run_id": enqueued["run_id"],
            "signal_ids": enqueued["signal_ids"],
            "signal_count": enqueued["signal_count"],
            "queue_key": enqueued["queue_key"],
            "queue_depth_after_enqueue": _safe_queue_depth(store),
            "lifecycle_summary_event_id": _clean(identity.get("event_id")),
            "lifecycle_sequence_no": identity.get("sequence_no"),
            "lifecycle_confirmation_source": _clean(confirmation.get("source")),
            "tick_id": tick_id,
            "reconciliation_event_id": _clean(receipt.get("event_id")),
            "reconciliation_status": _clean(receipt.get("status")),
            "reconciliation_ambiguous": bool(
                receipt.get("timed_out") or receipt.get("ambiguous")
            ),
        },
        "redaction": {
            "tokens_included": False,
            "credentials_included": False,
            "response_payloads_included": False,
        },
    }


def _failure_artifact(
    *,
    code: str,
    message: str,
    timed_out: bool = False,
    details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    failure: dict[str, Any] = {"code": code, "message": message}
    if timed_out:
        failure["timed_out"] = True
    if details:
        failure["details"] = dict(details)
    return {
        "schema_version": SCHEMA_VERSION,
        "task_id": TASK_ID,
        "outcome": "failed",
        "observed_at": _utc_now(),
        "failure": failure,
        "redaction": {
            "tokens_included": False,
            "credentials_included": False,
            "response_payloads_included": False,
        },
    }


def execute(
    *,
    output: Path | None = None,
    **kwargs: Any,
) -> tuple[int, dict[str, Any]]:
    try:
        artifact = run_stimulus(**kwargs)
        code = 0
    except StimulusError as exc:
        artifact = _failure_artifact(
            code=exc.code,
            message=exc.safe_message,
            timed_out=exc.timed_out,
            details=exc.safe_details,
        )
        code = 1
    except Exception:  # noqa: BLE001 - keep unexpected failures redacted
        artifact = _failure_artifact(
            code="unexpected_stimulus_error",
            message="hosted lifecycle stimulus failed unexpectedly",
        )
        code = 1
    if output is not None:
        _atomic_write_json(output, artifact)
    return code, artifact


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--timeout-seconds", "--timeout", dest="timeout", type=float, default=180.0)
    parser.add_argument("--poll-seconds", "--poll", dest="poll", type=float, default=5.0)
    parser.add_argument("--worker-ready-timeout-seconds", type=float, default=120.0)
    parser.add_argument("--worker-heartbeat-max-age-seconds", type=float, default=120.0)
    parser.add_argument("--reconciliation-timeout-seconds", type=float, default=60.0)
    parser.add_argument(
        "--allow-ambiguous-reconciliation",
        action="store_true",
        help=(
            "Continue to the read-only proof if scheduled reconciliation has "
            "ambiguous timeout or response-loss evidence."
        ),
    )
    parser.add_argument(
        "--runtime-manager-url",
        default=os.getenv("PANTHEON_RUNTIME_MANAGER_URL", "http://runtime-manager:8081"),
    )
    parser.add_argument(
        "--telemetry-url",
        default=os.getenv(
            "PANTHEON_TELEMETRY_URL",
            os.getenv("PANTHEON_TELEMETRY_API_URL", "http://telemetry:8083"),
        ),
    )
    parser.add_argument(
        "--paper-fleet-reconciler-url",
        default=os.getenv(
            "PANTHEON_PAPER_FLEET_RECONCILER_URL",
            "http://paper-fleet-reconciler:8011",
        ),
    )
    parser.add_argument(
        "--reconciliation-url",
        default=os.getenv("RECONCILIATION_DRIFT_URL", "http://reconciliation-drift-svc:8102"),
    )
    parser.add_argument("--signal-store-url", default=os.getenv("SIGNAL_STORE_URL", ""))
    parser.add_argument(
        "--telemetry-db-dsn",
        default=os.getenv("TELEMETRY_DB_DSN", ""),
        help="Optional committed telemetry DSN used for exact run-id confirmation.",
    )
    parser.add_argument("--quantity", type=float, default=7.0)
    parser.add_argument("--symbol", default="AAPL.US")
    args = parser.parse_args(argv)

    code, artifact = execute(
        output=args.output,
        runtime_manager_url=args.runtime_manager_url,
        runtime_manager_token=None,
        paper_fleet_reconciler_url=args.paper_fleet_reconciler_url,
        telemetry_url=args.telemetry_url,
        reconciliation_url=args.reconciliation_url,
        signal_store_url=args.signal_store_url,
        timeout_seconds=args.timeout,
        poll_seconds=args.poll,
        worker_ready_timeout_seconds=args.worker_ready_timeout_seconds,
        worker_heartbeat_max_age_seconds=args.worker_heartbeat_max_age_seconds,
        reconciliation_timeout_seconds=args.reconciliation_timeout_seconds,
        allow_ambiguous_reconciliation=args.allow_ambiguous_reconciliation,
        telemetry_db_dsn=args.telemetry_db_dsn.strip() or None,
        telemetry_token=os.getenv("PANTHEON_TELEMETRY_SERVICE_TOKEN", "").strip() or None,
        reconciliation_token=os.getenv("RECONCILIATION_DRIFT_AUTH_TOKEN", "").strip() or None,
        tenant_id=os.getenv("PANTHEON_TENANT_ID", "").strip() or None,
        quantity=args.quantity,
        symbol=args.symbol,
    )
    print(json.dumps(artifact, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
