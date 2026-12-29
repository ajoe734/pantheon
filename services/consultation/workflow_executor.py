"""Supervised durable consultation committee/red-team workflow executor.

The executor is a tenant-scoped reconciler:

* discovers actionable ``ConsultRequest`` records from consultation-svc;
* claims each request through a durable SQLite lease with fencing;
* obtains a real qualified contribution from an authenticated HTTP provider;
* persists each participant/event/evidence/memo/handoff phase idempotently;
* waits for a durable downstream acknowledgement before completing work; and
* moves repeatedly blocked work to a visible DLQ that requires explicit replay.

Consultation remains advisory.  This worker never grants deployment, broker,
capital, or approval authority.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import importlib
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from services.knowledge import case_file as decision_case

from .provider import (
    AgentProvisioningBlocked,
    AgentProvisioningInProgress,
    ContributionBlocked,
    ContributionProviderError,
    HttpContributionProvider,
    QualifiedContribution,
)
from .workflow_state import (
    AUTO_REDRIVE_MAX_PER_ITEM,
    AUTO_REDRIVE_PER_TICK,
    REDRIVE_AUTH,
    REDRIVE_ENSURE,
    StaleWorkflowClaim,
    WorkflowClaim,
    WorkflowStateStore,
    REDRIVE_WAIT,
    redrive_kind,
    REDRIVE_IDEMPOTENT,
    REDRIVE_WRITEBACK,
    WAITED_TICKET_VERIFICATION_UNAVAILABLE_PREFIX,
    is_waited_ticket_verification_unavailable,
    recovery_exhausted,
)


def _build_loop_writer(
    *, dsn: str, tenant_id: str, lease_duration_seconds: int | None = None
) -> Any:
    if not dsn:
        return None
    module = importlib.import_module("services.loop-control")
    deployment_sha = str(
        os.getenv("PANTHEON_DEPLOYMENT_SHA")
        or os.getenv("GIT_SHA")
        or "unknown"
    )
    return module.LoopControllerWriter(
        dsn,
        tenant_id=tenant_id,
        environment=os.getenv("PANTHEON_ENV", "dev"),
        controller_id=os.getenv("CONSULTATION_WORKFLOW_EXECUTOR_ID")
        or f"{CONSUMER_NAME}:{socket.gethostname()}:{os.getpid()}",
        controller_name=CONSUMER_NAME,
        deployment_sha=deployment_sha,
        lease_duration_seconds=lease_duration_seconds,
    )


def build_loop_truth(
    *, result: Mapping[str, Any], health: Mapping[str, Any], checked_at: str
) -> dict[str, Any]:
    """Derive the writer fields from values the tick already read."""

    outcomes = [o for o in result.get("outcomes", []) if isinstance(o, dict)]
    memo_refs = [
        f"consultation://memos/{o['detail'].split('memo=')[1].split(' ')[0]}"
        for o in outcomes
        if o.get("outcome") == "completed" and "memo=" in str(o.get("detail", ""))
    ]
    discovered = int(result.get("requests_discovered") or 0)
    state_counts = result.get("state_counts") or {}
    ok = health.get("status") == "ok"
    return {
        "desired_state": {
            "present": discovered > 0,
            "source": "consultation.workflow_state_store",
            "checked_at": checked_at,
            "summary": f"{discovered} actionable consultation request(s) discovered",
        },
        "downstream_actual_state": {
            "status": "ready" if ok else "degraded",
            "source": "consultation.workflow_state_store",
            "checked_at": checked_at,
            "summary": (
                f"completed={result.get('completed', 0)} "
                f"blocked={result.get('blocked', 0)} "
                f"dead_letter={state_counts.get('dead_letter', 0)}"
            ),
        },
        # The tick observation ref keeps an idle tick admissible evidence.
        "evidence_refs": [
            f"consultation://workflow-ticks/{CONSUMER_NAME}/{checked_at}",
            *memo_refs,
        ],
        "backlog": state_counts.get("in_progress", 0) + state_counts.get("memo_pending", 0),
        "dlq_count": state_counts.get("dead_letter", 0),
    }


def publish_loop_truth(
    writer: Any,
    *,
    loop_id: str,
    result: Mapping[str, Any],
    health: Mapping[str, Any],
    checked_at: str | None = None,
) -> None:
    truth = build_loop_truth(
        result=result, health=health, checked_at=checked_at or _utc_now()
    )
    payload = {"health": dict(health), "result": dict(result)}
    if health.get("status") == "ok":
        asyncio.run(
            writer.record_success(
                loop_id=loop_id,
                summary=f"Processed {result.get('completed', 0)} request(s)",
                payload=payload,
                **truth,
            )
        )
    else:
        asyncio.run(
            writer.record_failure(
                loop_id=loop_id,
                reason=health.get("last_failure_reason") or "workflow degraded",
                payload=payload,
                **truth,
            )
        )



CONSUMER_NAME = "consultation-workflow-executor"
ACTIONABLE_STATUSES = (
    "submitted",
    "assigned",
    "in_progress",
    "memo_pending",
)
COMMITTEE_TYPES = frozenset(
    {
        "strategy_review",
        "capital_pool",
        "execution_risk",
        "incident",
        "persona_policy",
    }
)
REDTEAM_TYPES = frozenset({"redteam", "data_leakage"})


class WorkflowBlocked(RuntimeError):
    """The workflow cannot advance until an external condition is repaired."""


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    value = int(os.getenv(name, str(default)))
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


def _utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _stable_id(prefix: str, tenant_id: str, request_id: str) -> str:
    digest = hashlib.sha256(
        f"{tenant_id}\0{request_id}".encode("utf-8")
    ).hexdigest()[:20]
    return f"{prefix}-{digest}"


@dataclass(frozen=True)
class ExecutorConfig:
    api_url: str
    tenant_id: str
    api_token: str
    provider_url: str
    provider_token: str
    provider_service_actor: str
    handoff_sink_url: str
    handoff_token: str
    worker_id: str
    state_path: str
    database_url: str = ""
    memory_url: str = ""
    evolution_url: str = ""
    lease_seconds: int = 120
    retry_after_seconds: int = 15
    max_blocked_attempts: int = 3
    batch_size: int = 10
    timeout_seconds: float = 180.0

    @classmethod
    def from_env(cls) -> "ExecutorConfig":
        data_dir = str(
            os.getenv("CONSULTATION_DATA_DIR") or "/tmp/pantheon/consultation"
        )
        worker_id = str(
            os.getenv("CONSULTATION_WORKFLOW_EXECUTOR_ID")
            or f"{CONSUMER_NAME}:{socket.gethostname()}:{os.getpid()}"
        )
        return cls(
            api_url=str(
                os.getenv("CONSULTATION_API_URL") or "http://127.0.0.1:8096"
            ).rstrip("/"),
            tenant_id=str(os.getenv("PANTHEON_TENANT_ID") or "default"),
            api_token=str(
                os.getenv("CONSULTATION_API_TOKEN")
                or os.getenv("CONSULTATION_SERVICE_TOKEN")
                or ""
            ),
            provider_url=str(os.getenv("CONSULTATION_PROVIDER_URL") or ""),
            provider_token=str(os.getenv("CONSULTATION_PROVIDER_TOKEN") or ""),
            provider_service_actor=str(
                os.getenv("CONSULTATION_PROVIDER_SERVICE_ACTOR")
                or CONSUMER_NAME
            ),
            handoff_sink_url=str(
                os.getenv("CONSULTATION_HANDOFF_SINK_URL") or ""
            ),
            handoff_token=str(
                os.getenv("CONSULTATION_HANDOFF_TOKEN")
                or os.getenv("CONSULTATION_PROVIDER_TOKEN")
                or ""
            ),
            worker_id=worker_id,
            state_path=str(
                os.getenv("CONSULTATION_WORKFLOW_STATE_PATH")
                or Path(data_dir) / "consult_workflow_state.sqlite3"
            ),
            database_url=str(os.getenv("DATABASE_URL") or ""),
            memory_url=str(
                os.getenv("PANTHEON_MEMORY_API_URL")
                or os.getenv("MEMORY_SVC_URL")
                or ""
            ).rstrip("/"),
            evolution_url=str(
                os.getenv("PANTHEON_EVOLUTION_API_URL")
                or os.getenv("EVOLUTION_URL")
                or ""
            ).rstrip("/"),
            lease_seconds=_env_int(
                "CONSULTATION_WORKFLOW_LEASE_SECONDS", 120, minimum=1
            ),
            retry_after_seconds=_env_int(
                "CONSULTATION_WORKFLOW_RETRY_SECONDS", 15, minimum=0
            ),
            max_blocked_attempts=_env_int(
                "CONSULTATION_WORKFLOW_MAX_BLOCKED_ATTEMPTS", 3, minimum=1
            ),
            batch_size=_env_int(
                "CONSULTATION_WORKFLOW_BATCH_SIZE", 10, minimum=1
            ),
            timeout_seconds=float(
                os.getenv("CONSULTATION_WORKFLOW_EXECUTOR_TIMEOUT_SECONDS", "180")
            ),
        )


def _api_headers(config: ExecutorConfig) -> dict[str, str]:
    headers = {
        "Accept": "application/json",
        "X-Pantheon-Service-Actor": CONSUMER_NAME,
        "X-Pantheon-Tenant-Id": config.tenant_id,
    }
    if config.api_token:
        headers["Authorization"] = f"Bearer {config.api_token}"
    return headers


def _json_request(
    url: str,
    *,
    method: str,
    timeout_seconds: float,
    headers: Mapping[str, str],
    payload: Mapping[str, Any] | None = None,
) -> Any:
    request_headers = dict(headers)
    body = None
    if payload is not None:
        body = json.dumps(
            dict(payload),
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        url,
        data=body,
        headers=request_headers,
        method=method,
    )
    with urllib.request.urlopen(  # noqa: S310 - configured service boundary
        request,
        timeout=timeout_seconds,
    ) as response:
        raw = response.read().decode("utf-8")
    return json.loads(raw) if raw else {}


def _api_get(config: ExecutorConfig, path: str) -> Any:
    return _json_request(
        config.api_url.rstrip("/") + path,
        method="GET",
        timeout_seconds=config.timeout_seconds,
        headers=_api_headers(config),
    )


def _api_post(
    config: ExecutorConfig,
    path: str,
    payload: Mapping[str, Any],
) -> Any:
    return _json_request(
        config.api_url.rstrip("/") + path,
        method="POST",
        timeout_seconds=config.timeout_seconds,
        headers=_api_headers(config),
        payload=payload,
    )


def fetch_pending_requests(config: ExecutorConfig) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for status in ACTIONABLE_STATUSES:
        query = urllib.parse.urlencode({"status": status})
        response = _api_get(config, f"/api/consult/requests?{query}")
        if not isinstance(response, list):
            raise WorkflowBlocked(
                "consultation pending-request response must be an array"
            )
        results.extend(item for item in response if isinstance(item, dict))
    deduped: dict[str, dict[str, Any]] = {}
    for item in results:
        request_id = str(item.get("request_id") or "")
        if request_id:
            deduped[request_id] = item
    return list(deduped.values())


def _request_type_to_role(request_type: str) -> str:
    if request_type in COMMITTEE_TYPES:
        return "primary_reviewer"
    if request_type in REDTEAM_TYPES:
        return "red_team"
    raise WorkflowBlocked(f"unknown request_type={request_type!r}")


def _request_type_to_memo_type(request_type: str) -> str:
    if request_type in REDTEAM_TYPES:
        return "redteam_report"
    if request_type in COMMITTEE_TYPES:
        return "committee_summary"
    raise WorkflowBlocked(f"unknown request_type={request_type!r}")


def _request_type_to_gate(request_type: str) -> str:
    if request_type in REDTEAM_TYPES:
        return f"consultation.redteam.{request_type}.reviewed"
    if request_type in COMMITTEE_TYPES:
        return f"consultation.committee.{request_type}.reviewed"
    raise WorkflowBlocked(f"unknown request_type={request_type!r}")


# Liveness refresh of the executor health file. run_tick installs the callback for
# the duration of one tick; it is only ever called from the executor thread (the
# waiting thread), never from a background thread, so a stuck executor stops
# refreshing and the compose health check turns unhealthy.
_PROGRESS: Callable[[], None] | None = None
_PROGRESS_MIN_INTERVAL_SECONDS = 5.0
_progress_last = [float("-inf")]


def _monotonic() -> float:
    return time.monotonic()


def _touch_progress(force: bool = False) -> None:
    callback = _PROGRESS
    if callback is None:
        return
    now = _monotonic()
    if not force and now - _progress_last[0] < _PROGRESS_MIN_INTERVAL_SECONDS:
        return
    _progress_last[0] = now
    try:
        callback()
    except Exception as exc:  # a failed refresh must never fail the work
        print(f"Warning: liveness refresh failed: {exc}", file=sys.stderr)


def _renew(
    state: WorkflowStateStore,
    claim: WorkflowClaim,
    config: ExecutorConfig,
) -> WorkflowClaim:
    renewed = state.renew(claim, lease_seconds=config.lease_seconds)
    _touch_progress()
    return renewed


def _await_with_lease(
    config: ExecutorConfig,
    renew: Callable[[], Any] | None,
    call: Callable[..., Any],
    *args: Any,
    _budget_seconds: float | None = -1.0,
    **kwargs: Any,
) -> Any:
    """The one wait for every provider call in this file.

    Renews the lease at most every lease_seconds / 3 while the call runs (a stale
    renewal raises and stops the claim) and always joins the call before returning
    or raising. Without a lease (dead-letter probes) only the liveness file is refreshed.

    A call is bounded by its own HTTP timeouts (a provider call makes at most two
    requests, replay read and POST). If it is still running past that budget it is
    stuck: renewing and refreshing stop (the lease lapses, the health file ages out)
    while the call is still joined. ``_budget_seconds=None`` means no budget.
    """
    budget = 2 * config.timeout_seconds if _budget_seconds == -1.0 else _budget_seconds
    started = _monotonic()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(call, *args, **kwargs)
        while True:
            try:
                return future.result(timeout=max(0.05, config.lease_seconds / 3))
            except FutureTimeout:
                if future.done():
                    return future.result()
                if budget is not None and _monotonic() - started > budget:
                    return future.result()  # stuck: join without keeping anything alive
                if renew is not None:
                    renew()
                else:
                    _touch_progress()


def _phase_hook(
    hook: Callable[[str], None] | None,
    phase: str,
) -> None:
    if hook is not None:
        hook(phase)


def _qualified_contribution(
    claim: WorkflowClaim,
    *,
    request: Mapping[str, Any],
    config: ExecutorConfig,
    provider: HttpContributionProvider,
    renew: Callable[[], Any] | None = None,
) -> QualifiedContribution:
    if claim.contribution is not None:
        return QualifiedContribution.from_payload(
            claim.contribution,
            expected_tenant_id=config.tenant_id,
            expected_request_id=claim.request_id,
        )
    return _await_with_lease(
        config, renew, provider.obtain, tenant_id=config.tenant_id, request=request
    )


def _existing_acknowledged_handoff(
    config: ExecutorConfig,
    request_id: str,
) -> tuple[str, str] | None:
    handoffs = _api_get(
        config,
        "/api/consult/handoffs?"
        + urllib.parse.urlencode({"request_id": request_id}),
    )
    if not isinstance(handoffs, list):
        raise WorkflowBlocked("consultation handoff response must be an array")
    for handoff in handoffs:
        if not isinstance(handoff, Mapping):
            continue
        if handoff.get("status") != "acknowledged":
            continue
        memo_ids = handoff.get("memo_ids")
        if isinstance(memo_ids, list) and memo_ids:
            return str(memo_ids[0]), str(handoff.get("handoff_id") or "")
    return None


def _dispatch_handoff(
    config: ExecutorConfig,
    *,
    request: Mapping[str, Any],
    handoff: Mapping[str, Any],
    extra: Mapping[str, Any] | None = None,
) -> str:
    handoff_id = str(handoff.get("handoff_id") or "")
    if not handoff_id:
        raise WorkflowBlocked("persisted handoff response is missing handoff_id")
    if not config.handoff_sink_url:
        raise WorkflowBlocked(
            "CONSULTATION_HANDOFF_SINK_URL is not configured; "
            "downstream acknowledgement is required"
        )
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Idempotency-Key": f"consultation-handoff:{config.tenant_id}:{handoff_id}",
        "X-Pantheon-Service-Actor": CONSUMER_NAME,
        "X-Pantheon-Tenant-Id": config.tenant_id,
    }
    if config.handoff_token:
        headers["Authorization"] = f"Bearer {config.handoff_token}"
    response = _json_request(
        config.handoff_sink_url,
        method="POST",
        timeout_seconds=config.timeout_seconds,
        headers=headers,
        payload={
            "tenant_id": config.tenant_id,
            "request_id": request.get("request_id"),
            "handoff": dict(handoff),
            **(dict(extra) if extra else {}),
        },
    )
    if not isinstance(response, Mapping):
        raise WorkflowBlocked("handoff sink response must be a JSON object")
    if response.get("acknowledged") is not True:
        raise WorkflowBlocked(
            str(response.get("reason") or "handoff sink did not acknowledge")
        )
    if str(response.get("handoff_id") or "") != handoff_id:
        raise WorkflowBlocked("handoff sink acknowledgement identity mismatch")
    return str(response.get("consumer_ref") or "configured-handoff-sink")


def _wait_request_matches(request: Any, tenant: str, mid: str) -> bool:
    if not isinstance(request, Mapping):
        return False
    status = request.get("status")
    return (
        request.get("request_id") == mid
        and request.get("tenant_id") == tenant
        and request.get("consultation_type") == "persona_meeting"
        and status in {"submitted", "assigned", "in_progress", "memo_pending", "published", "failed"}
        and not request.get("canceled_at")
        and (status in {"failed", "published"} or not request.get("completed_at"))
        and ((request.get("metadata") or {}).get("meeting") or {}).get("meeting_id", mid) == mid
    )


def _has_resumed_wait_checkpoint(
    meeting: Any, tenant_id: str, meeting_id: str
) -> bool:
    if not isinstance(meeting, Mapping):
        return False
    wait = meeting.get("wait_state")
    rounds = meeting.get("rounds")
    round_no = meeting.get("round")
    return bool(
        meeting.get("tenant_id") == tenant_id
        and meeting.get("meeting_id") == meeting_id
        and round_no in (2, 3)
        and isinstance(wait, Mapping)
        and wait.get("meeting_id") == meeting_id
        and wait.get("resumed_once") is True
        and wait.get("status") in {"resumed", "timed_out"}
        and isinstance(wait.get("ticket_id"), str)
        and wait["ticket_id"].strip()
        and wait.get("completed_rounds") == [1, 2]
        and isinstance(rounds, list)
        and len(rounds) == round_no
        and all(
            isinstance(r, Mapping)
            and r.get("round") == n
            and isinstance(r.get("positions"), list)
            and r["positions"]
            for n, r in enumerate(rounds, 1)
        )
    )


def _is_continuing_chair_wait(
    request: Any, meeting: Any, tenant_id: str, meeting_id: str
) -> bool:
    return bool(
        isinstance(request, Mapping)
        and _has_resumed_wait_checkpoint(meeting, tenant_id, meeting_id)
        and request.get("status") in {"submitted", "assigned", "in_progress"}
        and not request.get("completed_at")
        and meeting.get("status") == "in_round"
        and not any(meeting.get(k) for k in ("closed_at", "outcome", "action_decision_frozen"))
        and not (meeting.get("synthesis") or {}).get("outcome")
        and not (meeting.get("minutes") or {}).get("memo_id")
    )


def _is_frozen_close_chair_wait(
    request: Any, meeting: Any, tenant_id: str, meeting_id: str
) -> bool:
    if not isinstance(request, Mapping) or not _has_resumed_wait_checkpoint(
        meeting, tenant_id, meeting_id
    ):
        return False
    synthesis = meeting.get("synthesis")
    synth_outcome = synthesis.get("outcome") if isinstance(synthesis, Mapping) else None
    return bool(
        request.get("status") in {"submitted", "assigned", "in_progress", "memo_pending", "published"}
        and not request.get("completed_at")
        and meeting.get("status") == "in_round"
        and meeting.get("action_decision_frozen") is True
        and bool(synth_outcome)
        and meeting.get("outcome") in (None, synth_outcome)
        and not meeting.get("closed_at")
        and not (meeting.get("minutes") or {}).get("memo_id")
    )


def _is_closed_chair_wait_replay(
    request: Any, meeting: Any, tenant_id: str, meeting_id: str
) -> bool:
    if not isinstance(request, Mapping) or not _has_resumed_wait_checkpoint(
        meeting, tenant_id, meeting_id
    ):
        return False
    synthesis = meeting.get("synthesis")
    synth_outcome = synthesis.get("outcome") if isinstance(synthesis, Mapping) else None
    minutes = meeting.get("minutes")
    return bool(
        request.get("status") == "published"
        and meeting.get("status") == "closed"
        and meeting.get("action_decision_frozen") is True
        and bool(meeting.get("closed_at"))
        and bool(synth_outcome)
        and meeting.get("outcome") == synth_outcome
        and isinstance(minutes, Mapping)
        and bool(minutes.get("memo_id"))
    )


def _wait_checkpoint_eligible(
    request: Any, meeting: Any, tenant_id: str, meeting_id: str
) -> bool:
    from .meetings import is_parked_chair_wait

    if not _wait_request_matches(request, tenant_id, meeting_id):
        return False
    if request.get("status") in {"submitted", "assigned", "in_progress", "failed"} and is_parked_chair_wait(
        meeting, tenant_id, meeting_id
    ):
        return True
    return (
        _is_continuing_chair_wait(request, meeting, tenant_id, meeting_id)
        or _is_frozen_close_chair_wait(request, meeting, tenant_id, meeting_id)
        or _is_closed_chair_wait_replay(request, meeting, tenant_id, meeting_id)
    )


def execute_claim(
    *,
    config: ExecutorConfig,
    state: WorkflowStateStore,
    provider: HttpContributionProvider,
    claim: WorkflowClaim,
    phase_hook: Callable[[str], None] | None = None,
) -> dict[str, str]:
    """Execute one fenced claim through durable downstream acknowledgement."""

    request = _api_get(config, f"/api/consult/requests/{claim.request_id}")
    if not isinstance(request, Mapping):
        raise WorkflowBlocked("ConsultRequest response must be an object")
    if str(request.get("tenant_id") or "") != config.tenant_id:
        raise WorkflowBlocked("ConsultRequest tenant does not match worker tenant")

    if claim.phase == "waiting_for_evidence" and not _wait_request_matches(
        request, claim.tenant_id, claim.request_id
    ):
        raise WorkflowBlocked("parked meeting request no longer eligible")

    # A panel or deliberative meeting claim never short-circuits on an acknowledged
    # handoff: memory writeback must also complete idempotently.
    is_panel = isinstance((request.get("metadata") or {}).get("panel"), Mapping)
    is_meeting = (
        str(request.get("consultation_type") or "") == "persona_meeting"
        or str(request.get("request_type") or "") == "persona_meeting"
        or isinstance((request.get("metadata") or {}).get("meeting"), Mapping)
    )
    recovered = (
        None
        if (is_panel or is_meeting)
        else _existing_acknowledged_handoff(config, claim.request_id)
    )
    if recovered is not None:
        memo_id, handoff_id = recovered
        state.complete(claim, memo_id=memo_id, handoff_id=handoff_id)
        return {
            "request_id": claim.request_id,
            "outcome": "completed",
            "detail": f"recovered acknowledged handoff={handoff_id}",
        }

    if is_meeting:
        return _execute_meeting_claim(
            config=config,
            state=state,
            provider=provider,
            claim=claim,
            request=request,
            phase_hook=phase_hook,
        )

    panel = (request.get("metadata") or {}).get("panel")
    if isinstance(panel, Mapping):
        return _execute_panel_claim(
            config=config,
            state=state,
            provider=provider,
            claim=claim,
            request=request,
            panel=panel,
            phase_hook=phase_hook,
        )

    request_type = str(request.get("request_type") or "")
    role = _request_type_to_role(request_type)
    memo_type = _request_type_to_memo_type(request_type)
    target_gate = _request_type_to_gate(request_type)

    contribution = _qualified_contribution(
        claim,
        request=request,
        config=config,
        provider=provider,
        renew=lambda: _renew(state, claim, config),
    )
    contribution_data = contribution.to_dict()
    state.save_progress(
        claim,
        phase="contribution_received",
        contribution=contribution_data,
    )
    _phase_hook(phase_hook, "contribution_received")

    claim = _renew(state, claim, config)
    participant = _api_post(
        config,
        f"/api/consult/requests/{claim.request_id}/participants",
        {
            "participant_type": contribution.participant_type,
            "participant_ref": contribution.participant_ref,
            "role": role,
            "trace_id": str(request.get("trace_id") or _stable_id(
                "trace", config.tenant_id, claim.request_id
            )),
            "initiated_by": {
                "actor_type": "service",
                "actor_id": CONSUMER_NAME,
            },
            "idempotency_key": contribution.contribution_id + ":participant",
        },
    )
    if not isinstance(participant, Mapping) or not participant.get("participant_id"):
        raise WorkflowBlocked("participant assignment was not durably acknowledged")
    state.save_progress(claim, phase="participant_assigned")
    _phase_hook(phase_hook, "participant_assigned")

    claim = _renew(state, claim, config)
    event = _api_post(
        config,
        f"/api/consult/requests/{claim.request_id}/events",
        {
            "request_id": claim.request_id,
            "event_type": contribution.event_type,
            "actor": {
                "actor_type": contribution.author_type,
                "actor_id": contribution.participant_ref,
            },
            "content": contribution.event_content,
            "evidence_refs": [
                str(item["id"]) for item in contribution.evidence
            ],
            "idempotency_key": contribution.contribution_id + ":event",
        },
    )
    if not isinstance(event, Mapping) or not event.get("event_id"):
        raise WorkflowBlocked("participant transcript event was not acknowledged")
    state.save_progress(claim, phase="transcript_recorded")
    _phase_hook(phase_hook, "transcript_recorded")

    for evidence in contribution.evidence:
        claim = _renew(state, claim, config)
        attachment = _api_post(
            config,
            f"/api/consult/requests/{claim.request_id}/evidence",
            {
                "evidence_ref": dict(evidence),
                "attached_by": {
                    "actor_type": contribution.author_type,
                    "actor_id": contribution.participant_ref,
                },
                "trace_id": str(request.get("trace_id")),
                "idempotency_key": (
                    contribution.contribution_id
                    + ":evidence:"
                    + str(evidence["id"])
                ),
            },
        )
        if not isinstance(attachment, Mapping) or not attachment.get("attachment_id"):
            raise WorkflowBlocked("participant evidence was not acknowledged")
    state.save_progress(claim, phase="evidence_recorded")
    _phase_hook(phase_hook, "evidence_recorded")

    claim = _renew(state, claim, config)
    memo = _api_post(
        config,
        "/api/consult/memos",
        {
            "request_id": claim.request_id,
            "memo_type": memo_type,
            "author_type": contribution.author_type,
            "author_ref": contribution.participant_ref,
            "summary": contribution.summary,
            "findings": list(contribution.findings),
            "recommendation": contribution.recommendation,
            "confidence": contribution.confidence,
            "trace_id": str(request.get("trace_id")),
            "idempotency_key": contribution.contribution_id + ":memo",
        },
    )
    if not isinstance(memo, Mapping) or not memo.get("memo_id"):
        raise WorkflowBlocked("participant memo was not acknowledged")
    memo_id = str(memo["memo_id"])
    state.save_progress(claim, phase="memo_submitted", memo_id=memo_id)
    _phase_hook(phase_hook, "memo_submitted")

    claim = _renew(state, claim, config)
    published = _api_post(
        config,
        f"/api/consult/memos/{memo_id}/publish",
        {},
    )
    if not isinstance(published, Mapping) or published.get("status") != "published":
        raise WorkflowBlocked("participant memo publish was not acknowledged")
    state.save_progress(claim, phase="memo_published", memo_id=memo_id)
    _phase_hook(phase_hook, "memo_published")

    claim = _renew(state, claim, config)
    handoff = _api_post(
        config,
        "/api/consult/handoffs",
        {
            "request_id": claim.request_id,
            "target_gate": target_gate,
            "memo_ids": [memo_id],
            "evidence_refs": [
                str(item["id"]) for item in contribution.evidence
            ],
            "trace_id": str(request.get("trace_id")),
            "initiated_by": {
                "actor_type": "service",
                "actor_id": CONSUMER_NAME,
            },
            "idempotency_key": contribution.contribution_id + ":handoff",
        },
    )
    if not isinstance(handoff, Mapping) or not handoff.get("handoff_id"):
        raise WorkflowBlocked("gate handoff was not durably acknowledged")
    handoff_id = str(handoff["handoff_id"])
    state.save_progress(
        claim,
        phase="handoff_persisted",
        memo_id=memo_id,
        handoff_id=handoff_id,
    )
    _phase_hook(phase_hook, "handoff_persisted")

    claim = _renew(state, claim, config)
    consumer_ref = _dispatch_handoff(
        config,
        request=request,
        handoff=handoff,
    )
    acknowledged = _api_post(
        config,
        f"/api/consult/handoffs/{handoff_id}/acknowledge",
        {
            "consumer_ref": consumer_ref,
        },
    )
    if (
        not isinstance(acknowledged, Mapping)
        or acknowledged.get("status") != "acknowledged"
    ):
        raise WorkflowBlocked("handoff acknowledgement was not persisted")
    state.save_progress(
        claim,
        phase="handoff_acknowledged",
        memo_id=memo_id,
        handoff_id=handoff_id,
    )
    _phase_hook(phase_hook, "handoff_acknowledged")

    state.complete(claim, memo_id=memo_id, handoff_id=handoff_id)
    return {
        "request_id": claim.request_id,
        "outcome": "completed",
        "detail": (
            f"memo={memo_id} handoff={handoff_id} acknowledged_by={consumer_ref}"
        ),
    }



# ---------------------------------------------------------------------------
# Persona panel (consult policy): each participant persona answers through its
# own agent independently; one synthesis; no vote; risk veto -> operator.
# ---------------------------------------------------------------------------

PANEL_SOURCE_EVENT = "consultation_closed"
PANEL_WRITE_AUTHORITY = "consultation-svc"


def _persona_triggers() -> Any:
    return importlib.import_module("services.persona.consult_triggers")


def _validated_panel(
    request: Mapping[str, Any], panel: Mapping[str, Any]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Re-derive the policy requirement and refuse an under-staffed panel."""

    triggers = _persona_triggers()
    decision = panel.get("gated_decision")
    if not isinstance(decision, Mapping):
        raise WorkflowBlocked("panel.gated_decision is required")
    if str(decision.get("type") or "") != str(request.get("target_type") or "") or str(
        decision.get("id") or ""
    ) != str(request.get("target_id") or ""):
        raise WorkflowBlocked(
            "panel gated_decision must match the request target_type/target_id"
        )
    initiator = str(panel.get("initiator_persona_id") or "")
    if not initiator or initiator != str(request.get("from_persona_id") or ""):
        raise WorkflowBlocked("panel initiator must be the requesting persona")
    required = triggers.required_consultation(
        str(decision.get("type") or ""),
        str(decision.get("id") or ""),
        initiator_persona_id=initiator,
        touches=panel.get("touches") or (),
    )
    if required is None:
        raise WorkflowBlocked("panel gated_decision type is not a gated decision")
    declared = {
        str(item.get("persona_id")): item
        for item in panel.get("participants") or []
        if isinstance(item, Mapping)
    }
    for item in required.participants:
        if item.persona_id not in declared:
            raise WorkflowBlocked(
                f"panel is missing required participant {item.persona_id} ({item.role})"
            )
    participants = [
        {
            "persona_id": item.persona_id,
            "role": item.role,
            "may_veto": item.may_veto,
        }
        for item in required.participants
    ]
    return participants, dict(decision)


def _owner_read(endpoint: Any, owner: str, token_env: str, path: str, *, tenant_id: str) -> Any:
    """One owner GET; a refusal with no credential configured names the missing credential.

    A 401/403 from an owner we hold no bearer for is a configuration gap, not an owner fault: say
    which environment credential is absent instead of the owner's bare "missing Bearer token".
    """
    try:
        return decision_case.http_json(endpoint, path, tenant_id=tenant_id)
    except decision_case.OwnerUnavailable as exc:
        if endpoint is not None and not endpoint.token and exc.reason.startswith(("http_401", "http_403")):
            raise WorkflowBlocked(
                f"panel_case_file: {owner} owner credential missing: {token_env} (or {token_env}_FILE) "
                f"is not configured for consultation-svc ({exc.reason})") from exc
        raise


# The panel case file reads research backtest owner-binding facts with consultation's own issued
# reader (role service, read subject pantheon-dev-consultation-case-file-research-reader). The shared
# PANTHEON_RESEARCH_SERVICE_TOKEN is the persona-pool-cycle viewer, which that route refuses (403).
CASE_FILE_RESEARCH_TOKEN_ENV = "CONSULTATION_CASE_FILE_RESEARCH_READ_TOKEN"
CASE_FILE_TOKEN_KEYS = {"research": CASE_FILE_RESEARCH_TOKEN_ENV}


PUBLISH_HISTORY_URL_ENV = "PANTHEON_BFF_URL"
CASE_FILE_PUBLISH_HISTORY_TOKEN_ENV = "CONSULTATION_CASE_FILE_PUBLISH_HISTORY_READ_TOKEN"


def _removed_running_member_refs(
    owners: Any, config: ExecutorConfig, persona: str, pool: Mapping[str, Any]
) -> list[str]:
    """Subject of an empty-pool envelope publication: the removed members it takes off the runtime.

    Only owner reads: the persona pool owner's removed members, intersected with the pins of the
    newest confirmed publication (the publish-history owner read). A member removed earlier and
    no longer pinned by the running envelope is not included; nothing comes from the caller.
    """
    removed = [str(m["artifact_ref"]) for m in pool.get("members", [])
               if m.get("stage") == "removed" and m.get("artifact_ref")]
    if not removed:
        return []
    url = os.getenv(PUBLISH_HISTORY_URL_ENV, "").strip().rstrip("/")
    if not url:
        raise WorkflowBlocked(
            f"panel_case_file: publish history owner unconfigured: {PUBLISH_HISTORY_URL_ENV} "
            "is not set for consultation-svc, so the running envelope's members are unknown")
    try:
        token = decision_case.configured_service_token(CASE_FILE_PUBLISH_HISTORY_TOKEN_ENV)
    except RuntimeError:
        token = ""
    history = _owner_read(
        decision_case.OwnerEndpoint(url, token), "publication", CASE_FILE_PUBLISH_HISTORY_TOKEN_ENV,
        f"/bff/personas/{urllib.parse.quote(persona, safe='')}/strategy-pool/publish-history",
        tenant_id=config.tenant_id)
    history = history.get("data", history) if isinstance(history, Mapping) else {}
    confirmed = [e for e in (history.get("published") or {}).values()
                 if isinstance(e, Mapping) and e.get("status") == "published"]
    if not confirmed:
        return []
    running = max(confirmed, key=lambda e: int(e.get("pool_version") or 0))
    pinned = {str(p.get("artifact_ref")) for p in running.get("members") or [] if isinstance(p, Mapping)}
    return [ref for ref in dict.fromkeys(removed) if ref in pinned]


def _trial_admission_candidate_ref(request: Mapping[str, Any]) -> str:
    """The one candidate artifact_ref the request carries (the OODA packet ref is a URI, not a candidate)."""
    refs = list(dict.fromkeys(
        str(r) for r in (request.get("evidence_refs") or []) if r and "://" not in str(r)))
    if len(refs) != 1:
        raise WorkflowBlocked(
            f"panel_case_file: trial admission needs exactly one candidate artifact_ref in "
            f"evidence_refs, found {len(refs)}")
    return refs[0]


def _compose_panel_case_file(
    config: ExecutorConfig, request: Mapping[str, Any], decision: Mapping[str, Any]
) -> dict[str, Any]:
    """Resolve the existing request subject through owners; callers add no fields.

    Canary candidacy targets a persona, so resolve its pool members rather than
    treating the persona or ranking snapshot id as a registry artifact.
    """
    from dataclasses import replace

    owners = decision_case.Owners.from_env(token_keys=CASE_FILE_TOKEN_KEYS)
    if config.memory_url:
        owners = replace(owners, memory=decision_case.OwnerEndpoint(
            config.memory_url, memory_read_identity()[0]))
    persona = str(request["from_persona_id"])
    panel = request["metadata"]["panel"]
    canary = "paper_canary_candidacy" in (panel.get("touches") or [])
    try:
        if decision["type"] == "trial_admission" and not canary:
            refs = [_trial_admission_candidate_ref(request)]
        else:
            pool = _owner_read(
                owners.pool, "persona", "PANTHEON_PERSONA_SERVICE_TOKEN",
                f"/api/personas/{urllib.parse.quote(persona, safe='')}/strategy-pool",
                tenant_id=config.tenant_id)
            refs = [str(m["artifact_ref"]) for m in pool.get("members", [])
                    if m.get("stage") != "removed" and m.get("artifact_ref")]
        if not refs and decision["type"] == "envelope_publication":
            refs = _removed_running_member_refs(owners, config, persona, pool)
            if not refs:
                raise WorkflowBlocked(
                    "panel_case_file: no subject member artifacts: pool has no live member and the "
                    "running envelope holds no removed member")
        if not refs:
            raise WorkflowBlocked("panel_case_file: no subject member artifacts")
        if len(set(refs)) > decision_case.Budgets().max_items_per_group:
            raise WorkflowBlocked("panel_case_file: subject exceeds member budget")
        # Resolve family/spec/backtest context from registry ownership, never a model.
        families: dict[str, list[dict[str, Any]]] = {}
        for ref in dict.fromkeys(refs):
            row = _owner_read(
                owners.registry, "registry", "PANTHEON_REGISTRY_SERVICE_TOKEN",
                f"/api/registry/entries/{urllib.parse.quote(ref, safe='')}",
                tenant_id=config.tenant_id)
            entry = row.get("entry", row)
            if entry.get("registry_id") != ref or not entry.get("strategy_id"):
                raise WorkflowBlocked("panel_case_file: registry subject binding missing")
            if entry.get("owner_tenant", entry.get("tenant_id")) not in (config.tenant_id, "__builtin__"):
                raise WorkflowBlocked("panel_case_file: registry tenant binding mismatch")
            if decision["type"] == "trial_admission" and not canary:
                expected = hashlib.sha256(
                    f"{ref}|{entry.get('checksum') or ''}".encode()).hexdigest()
                if expected != str(decision.get("candidate_digest") or ""):
                    raise WorkflowBlocked(
                        "panel_case_file: trial admission candidate digest mismatch: registry "
                        "entry does not match gated_decision.candidate_digest")
            families.setdefault(str(entry["strategy_id"]), []).append(entry)
        if os.getenv(_READ_FILE_ENV, "").strip():
            _tok, caller_actor, caller_roles = memory_read_identity()
        else:
            # Legacy shared credential: explicit caller context only, never defaulted.
            caller_actor = os.getenv("PANTHEON_MEMORY_ACTOR_ID", "").strip()
            caller_roles = tuple(
                x.strip() for x in os.getenv("PANTHEON_MEMORY_ACTOR_ROLES", "").split(",")
                if x.strip())
        caller = decision_case.Caller(
            actor_id=caller_actor,
            actor_roles=caller_roles,
            session_id=f"consult-{request['request_id']}",
            # The consultation-owned request whose panel decision this is.
            source_event_id=str(request.get("request_id") or ""),
            # Service caller: the shared file may NEVER include private memory.
            persona_id="")
        files = []
        # Resolve the paper binding from persona-owned registry metadata, as
        # the persona cycle does. Never infer it from a name or an unrelated
        # same-tenant runtime. Missing or conflicting bindings stay unavailable.
        bindings = {(e.get("metadata") or {}).get("persona_capital_binding_id")
                    for entries in families.values() for e in entries
                    if (e.get("metadata") or {}).get("persona_id") == persona
                    and e.get("owner_tenant", e.get("tenant_id")) == config.tenant_id}
        binding = next(iter(bindings)) if len(bindings) == 1 else ""
        for family, entries in families.items():
            metadata = [e.get("metadata") or {} for e in entries]
            subject = decision_case.Subject(
                decision_type="trial_admission" if decision["type"] == "trial_admission" else "consult",
                persona_id=persona, tenant_id=config.tenant_id, strategy_family=family,
                persona_capital_binding_id=str(binding or ""),
                member_artifact_refs=tuple(e["registry_id"] for e in entries),
                backtest_run_refs=tuple(dict.fromkeys(
                    run for e in entries for run in ((e.get("lineage") or {}).get("source_run_ids") or []))),
                underlyings=tuple(dict.fromkeys(u for m in metadata for u in m.get("underlyings", []))),
                instrument_class=next((str(m["instrument_class"]) for m in metadata if m.get("instrument_class")), ""))
            files.append(decision_case.compose_case_file(subject, caller, owners))
    except (decision_case.OwnerUnavailable, decision_case.CaseFileError) as exc:
        raise WorkflowBlocked(f"panel_case_file: {exc}") from exc
    case = files[0]
    # Multi-family canary pools use the same bounded library per family. Union
    # the actual owner results, preserving unavailable reasons and item ids.
    budgets = decision_case.Budgets()
    for name in decision_case.GROUPS:
        groups = [f["groups"][name] for f in files]
        items = {i["item_id"]: i for g in groups for i in g["items"]}
        group = case["groups"][name]
        group["items"] = list(items.values())[:budgets.max_items_per_group]
        group["unavailable"] = [u for g in groups for u in g["unavailable"]]
        group["truncated"] = any(g["truncated"] for g in groups) or len(items) > len(group["items"])
        group["status"] = ("partial" if group["unavailable"] else "ok") if group["items"] else (
            "unavailable" if group["unavailable"] else "empty")
        if group["status"] == "unavailable":
            group["reason"] = "; ".join(f"{u['owner']}:{u['reason']}" for u in group["unavailable"])
        else:
            group.pop("reason", None)
    case["subject"]["member_artifact_refs"] = list(dict.fromkeys(refs))
    case["subject"]["strategy_family"] = " ".join(families)
    if len(families) > 1:
        # The joined string is a display label; claims assert one family against this list.
        case["subject"]["strategy_families"] = list(families)
    case["subject"]["underlyings"] = list(dict.fromkeys(u for f in files for u in f["subject"]["underlyings"]))
    case["subject"]["backtest_run_refs"] = list(dict.fromkeys(r for f in files for r in f["subject"]["backtest_run_refs"]))
    while sum(len(i["excerpt"]) for g in case["groups"].values() for i in g["items"]) > budgets.max_total_chars:
        group = max(case["groups"].values(), key=lambda g: len(g["items"]))
        group["items"].pop()
        group["truncated"] = True
    case["lesson_query"] = {
        "query": " ".join([str(decision["type"]).replace("_", " "), str(decision["id"]),
                           str(decision.get("target_version") or ""),
                           *panel.get("touches", []), *[f["lesson_query"]["query"] for f in files]]),
        "tags": list(dict.fromkeys(t for f in files for t in f["lesson_query"]["tags"]))}
    case.pop("case_file_id")
    case.pop("digest")
    digest = hashlib.sha256(json.dumps(case, sort_keys=True, separators=(",", ":"),
                                      ensure_ascii=False, default=str).encode()).hexdigest()
    return {"case_file_id": f"casefile-{digest[:24]}", "digest": digest, **case}


PANEL_INTERPRETATION_MAX_CITATIONS = 12


def _interpretation_rejection(record: Any) -> str | None:
    """Every panel answer must state which mode its context came from (fail closed).

    The adapter checks citations against the broker's record of the turn; here the
    record's shape and the count limit are re-checked and nothing is truncated.
    """

    if not isinstance(record, Mapping):
        return "interpretation_missing"
    mode = record.get("mode")
    citations = record.get("citations")
    if not isinstance(citations, list) or any(not isinstance(c, str) or not c for c in citations):
        return "interpretation_citations_malformed"
    if len(citations) > PANEL_INTERPRETATION_MAX_CITATIONS:
        return "interpretation_too_many_citations"
    if mode == "interpretation":
        if not isinstance(record.get("text"), str) or not record["text"].strip() or not record.get("run_ref"):
            return "interpretation_incomplete"
        return None
    if mode == "fallback":
        return None if record.get("reason") else "interpretation_fallback_reason_missing"
    return "interpretation_mode_unknown"


def _subject_value_attributed(asserted: Any, reference: Any) -> bool:
    """True when ``asserted`` is stated by ``reference`` (attribution, not entailment).

    A scalar must equal the reference scalar with the same JSON type (``1`` is not
    ``true``, ``"20"`` is not ``20``).  A collection on the owner side may be cited
    by one of its members or a subset: one underlying of ``underlyings``, one ref of
    ``member_artifact_refs``, some keys of ``parameters``.  Nothing absent from the
    reference is ever attributed.
    """
    if isinstance(reference, list):
        if isinstance(asserted, list):
            return bool(asserted) and all(
                any(_subject_value_attributed(a, r) for r in reference) for a in asserted)
        return any(_subject_value_attributed(asserted, r) for r in reference)
    if isinstance(reference, Mapping):
        return isinstance(asserted, Mapping) and bool(asserted) and all(
            k in reference and _subject_value_attributed(v, reference[k]) for k, v in asserted.items())
    if isinstance(asserted, (list, Mapping)) or asserted is None:
        return False
    if isinstance(asserted, bool) or isinstance(reference, bool):
        return type(asserted) is type(reference) and asserted == reference
    if isinstance(asserted, (int, float)) and isinstance(reference, (int, float)):
        return asserted == reference
    return type(asserted) is type(reference) and asserted == reference


def _subject_field_attributed(field: Any, value: Any, refs: list, items: Mapping[str, Any],
                              subject: Mapping[str, Any]) -> bool:
    for ref in refs:
        fields = items[ref].get("subject_fields") or {}
        if field in fields and _subject_value_attributed(value, fields[field]):
            return True
    if field in subject and _subject_value_attributed(value, subject[field]):
        return True
    # A merged multi-family case keeps a display label in strategy_family and the
    # owner-resolved families in strategy_families; one family is a valid assertion.
    if field == "strategy_family" and isinstance(subject.get("strategy_families"), list):
        return _subject_value_attributed(value, subject["strategy_families"])
    return False


def _detail_value(value: Any, limit: int = 80) -> str:
    text = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def subject_field_contract(case: Mapping[str, Any]) -> dict[str, Any]:
    """Which ``subject_fields`` a participant may assert, derived from the case file.

    Sent beside (not inside) the digest-bound case file so the panel prompt names
    the assertable keys instead of leaving participants to guess them.
    """
    subject = case.get("subject") or {}
    per_item = {
        str(i["item_id"]): sorted(str(k) for k in (i.get("subject_fields") or {}))
        for g in (case.get("groups") or {}).values() for i in g.get("items") or []
        if isinstance(i, Mapping) and i.get("subject_fields")}
    return {
        "optional": True,
        "case_subject_fields": sorted(str(k) for k in subject),
        "cited_item_subject_fields": per_item,
        "rule": ("subject_fields is optional; omit it or use {} when unsure. Each key must be one of "
                 "case_subject_fields or a key listed for an item_id the claim cites in evidence_refs, and "
                 "its value must be copied from that item's subject_fields or the case subject (one member "
                 "of a list, or a subset of an object, is allowed). Any other key or value invalidates the "
                 "whole contribution as claim_subject_mismatch."),
    }


def _case_file_rejection(contribution: QualifiedContribution, case: Mapping[str, Any]) -> str | None:
    """Every claim, summary and finding must cite an existing case item.

    A bare global evidence array is not a citation for an individual claim.
    Subject assertions, when supplied, must match the cited owner's fields or
    the decision subject. This checks attribution, not semantic entailment.
    """
    found = _case_file_rejection_detail(contribution, case)
    return found[0] if found else None


def _case_file_rejection_detail(
    contribution: QualifiedContribution, case: Mapping[str, Any]
) -> tuple[str, str] | None:
    """``(reason, detail)`` for an invalid contribution; detail names what failed."""
    items = {i["item_id"]: i for g in case["groups"].values() for i in g["items"]}
    unknown = [e["id"] for e in contribution.evidence if not isinstance(e["id"], str) or e["id"] not in items]
    if unknown:
        return "evidence_not_in_case_file", f"evidence_id={_detail_value(unknown[0])}"
    attached = {e["id"] for e in contribution.evidence}
    claims = contribution.event_content.get("claims")
    if not isinstance(claims, list) or not claims:
        return "claims_missing", ""
    content = contribution.event_content
    extra = set(content) - {"claims", "summary_evidence_refs", "committee_memory_status", "claim", "evidence_refs",
                            "interpretation"}
    if extra:
        return "unvalidated_claim_fields", f"fields={_detail_value(sorted(extra))}"
    interpretation_problem = _interpretation_rejection(content.get("interpretation"))
    if interpretation_problem:
        return interpretation_problem, ""
    nodes = [*claims, {"claim": contribution.summary, "evidence_refs": content.get("summary_evidence_refs")},
             *contribution.findings]
    # A legacy free claim beside the claims list cannot escape validation.
    if content.get("claim"):
        nodes.append({"claim": content["claim"], "evidence_refs": content.get("evidence_refs")})
    for index, node in enumerate(nodes):
        if not isinstance(node, Mapping) or not str(node.get("claim") or "").strip():
            return "claim_malformed", f"node={index}"
        refs = node.get("evidence_refs")
        if not isinstance(refs, list) or not refs:
            return "claim_uncited", f"node={index}"
        bad = [ref for ref in refs if not isinstance(ref, str) or ref not in items]
        if bad:
            return "case_item_unknown", f"node={index} ref={_detail_value(bad[0])}"
        loose = [ref for ref in refs if ref not in attached]
        if loose:
            return "case_item_not_attached", f"node={index} ref={_detail_value(loose[0])}"
        fields = node.get("subject_fields", {})
        if not isinstance(fields, Mapping):
            return "claim_subject_malformed", f"node={index}"
        for field, value in fields.items():
            if value is None or not _subject_field_attributed(field, value, refs, items, case["subject"]):
                return "claim_subject_mismatch", (
                    f"node={index} field={_detail_value(field)} asserted={_detail_value(value)} "
                    f"cited={_detail_value(refs[:3])}")
    return None


def _panel_contribution(
    *,
    claim: WorkflowClaim,
    state: WorkflowStateStore,
    config: ExecutorConfig,
    provider: HttpContributionProvider,
    request: Mapping[str, Any],
    participant: Mapping[str, Any],
    gathered: dict[str, dict[str, Any]],
) -> QualifiedContribution:
    persona_id = str(participant["persona_id"])
    if persona_id in gathered:
        return QualifiedContribution.from_payload(
            gathered[persona_id],
            expected_tenant_id=config.tenant_id,
            expected_request_id=claim.request_id,
        )
    # Independence: a participant sees the request and its own role only,
    # never another participant's answer.
    ask = dict(request)
    ask["participant"] = {
        "persona_id": persona_id,
        "role": participant["role"],
        "agent": "persona_own_agent",
    }
    if isinstance(request.get("case_file"), Mapping):
        ask["subject_field_contract"] = subject_field_contract(request["case_file"])
    contribution = _await_with_lease(
        config,
        lambda: _renew(state, claim, config),
        provider.obtain,
        tenant_id=config.tenant_id,
        request=ask,
        participant_scope=persona_id,
    )
    if contribution.participant_type != "persona" or (
        contribution.participant_ref != persona_id
    ):
        raise ContributionProviderError(
            f"provider answered as {contribution.participant_ref!r}, "
            f"not the asked persona {persona_id!r}"
        )
    if any(
        item.get("contribution_id") == contribution.contribution_id
        for item in gathered.values()
    ):
        raise ContributionProviderError("provider reused a contribution_id")
    gathered[persona_id] = contribution.to_dict()
    state.save_progress(
        claim,
        phase="panel_contribution_received",
        contribution={"case_file": request["case_file"], "panel_contributions": gathered},
    )
    return contribution


def _synthesize(
    participants: list[dict[str, Any]],
    contributions: list[QualifiedContribution],
) -> tuple[dict[str, Any], str, str, list[dict[str, Any]], float]:
    triggers = _persona_triggers()
    by_persona = {item.participant_ref: item for item in contributions}
    gate = triggers.evaluate_gate(
        participants,
        {pid: item.recommendation for pid, item in by_persona.items()},
    )
    lines = [
        f"{pid} ({next(p['role'] for p in participants if p['persona_id'] == pid)})"
        f" -> {item.recommendation}: {item.summary}"
        for pid, item in by_persona.items()
    ]
    summary = "Panel synthesis (no vote). " + " | ".join(lines)
    if gate.agreements:
        summary += " Agreements: " + "; ".join(gate.agreements) + "."
    if gate.disagreements:
        summary += " Disagreements: " + "; ".join(gate.disagreements) + "."
    summary += (
        " Gate: " + gate.outcome + " - " + "; ".join(gate.reasons) + "."
    )
    findings: list[dict[str, Any]] = []
    for text in gate.disagreements:
        findings.append(
            {
                "severity": "medium",
                "category": "panel_disagreement",
                "claim": "Participants disagree - " + text,
                "evidence_refs": [by_persona[next(iter(by_persona))].evidence[0]["id"]],
                "recommendation": "Operator reads each persona answer before deciding.",
            }
        )
    if gate.vetoed_by:
        risk = by_persona[gate.vetoed_by]
        findings.append(
            {
                "severity": "high",
                "category": "risk_veto",
                "claim": f"Risk persona {gate.vetoed_by} opposed ({risk.recommendation}).",
                "evidence_refs": [risk.evidence[0]["id"]],
                "recommendation": "Do not auto-adopt; route to an operator decision.",
            }
        )
    elif gate.operator_decision_required:
        findings.append(
            {
                "severity": "high",
                "category": "operator_decision",
                "claim": "; ".join(gate.reasons),
                "evidence_refs": [contributions[0].evidence[0]["id"]] if contributions else [],
                "recommendation": "Route to an operator decision.",
            }
        )
    if gate.operator_decision_required:
        recommendation = "escalate"
    elif all(item.recommendation == "approve" for item in contributions):
        recommendation = "approve"
    else:
        recommendation = "approve_with_conditions"
    confidence = min((item.confidence for item in contributions), default=0.0)
    return gate.to_dict(), summary, recommendation, findings, confidence


def _memory_headers() -> dict[str, str]:
    from services.runtime_auth import resolve_runtime_manager_auth

    return {
        "Accept": "application/json",
        **resolve_runtime_manager_auth(
            token_env_key="PANTHEON_MEMORY_AUTH_TOKEN",
            token_file_env_key="PANTHEON_MEMORY_AUTH_TOKEN_FILE",
            default_token="",
        ).headers(),
    }


_READ_FILE_ENV = "CONSULTATION_MEMORY_READ_TOKEN_FILE"
_READ_ACTOR_DEFAULT = "pantheon-dev-consultation-memory-reader"


def memory_read_identity() -> tuple[str, str, tuple[str, ...]]:
    """(bearer token, actor_id, actor_roles) for memory reads; roles never empty.

    The issued read principal wins when its file is configured: actor id and
    roles then describe that credential (memory-svc requires actor_id to equal
    the token identity and roles to be a subset of the token roles). Without it
    the legacy shared credential and PANTHEON_MEMORY_ACTOR_* apply. The token is
    never logged or returned in any error text.
    """
    from services.runtime_auth import resolve_runtime_manager_auth

    def _csv(raw: str) -> tuple[str, ...]:
        return tuple(x.strip() for x in raw.split(",") if x.strip())

    if os.getenv(_READ_FILE_ENV, "").strip():
        auth = resolve_runtime_manager_auth(
            token_env_key="CONSULTATION_MEMORY_READ_TOKEN",
            token_file_env_key=_READ_FILE_ENV, default_token="")
        actor = os.getenv("PANTHEON_MEMORY_READ_ACTOR_ID", "").strip() or _READ_ACTOR_DEFAULT
        roles = _csv(os.getenv("PANTHEON_MEMORY_READ_ACTOR_ROLES", "")) or ("consultation_session",)
        return auth.token, actor, roles
    auth = resolve_runtime_manager_auth(
        token_env_key="PANTHEON_MEMORY_AUTH_TOKEN",
        token_file_env_key="PANTHEON_MEMORY_AUTH_TOKEN_FILE", default_token="")
    actor = os.getenv("PANTHEON_MEMORY_ACTOR_ID", "").strip() or "consultation-svc"
    roles = _csv(os.getenv("PANTHEON_MEMORY_ACTOR_ROLES", "")) or ("consultation_session",)
    return auth.token, actor, roles


def _write_panel_memory(
    config: ExecutorConfig,
    *,
    request: Mapping[str, Any],
    panel: Mapping[str, Any],
    decision: Mapping[str, Any],
    participants: list[dict[str, Any]],
    gate: Mapping[str, Any],
    memo_id: str,
    summary: str,
    confidence: float,
    evidence_ids: list[str],
) -> Mapping[str, Any]:
    """Write initiator-memory outcome + institutional cross-persona observation.

    One idempotent Learn-feedback writeback: the source event id is the
    consultation request, so a retry replays instead of duplicating.
    """

    if not config.memory_url:
        raise WorkflowBlocked(
            "PANTHEON_MEMORY_API_URL is not configured; "
            "consultation outcome memory writeback is required"
        )
    initiator = str(panel["initiator_persona_id"])
    others = [p["persona_id"] for p in participants if p["persona_id"] != initiator]
    outcome = (
        "operator decision required" if gate.get("operator_decision_required")
        else "adopt eligible"
    )
    payload = {
        "tenant_id": config.tenant_id,
        "source_event_type": PANEL_SOURCE_EVENT,
        "source_event_id": f"consultation:{request.get('request_id')}",
        "write_authority": PANEL_WRITE_AUTHORITY,
        "sponsor_persona_id": initiator,
        "contributing_persona_ids": [initiator],
        "summary": (
            f"Consultation on {decision.get('type')} {decision.get('id')}: "
            f"{outcome}. Panel: {', '.join([initiator, *others])}."
        ),
        "headline": f"Consultation outcome: {decision.get('type')} {decision.get('id')}",
        "body": summary,
        "memo_id": memo_id,
        "outcome": gate.get("outcome"),
        "evidence_refs": [f"consultation://memos/{memo_id}", *evidence_ids],
        "confidence": confidence,
        "trace_id": str(request.get("trace_id") or ""),
        "tags": ["consult_panel", str(decision.get("type")), *[f"panel:{p}" for p in others]],
    }
    response = _json_request(
        config.memory_url + "/api/memory/writebacks/learn-feedback",
        method="POST",
        timeout_seconds=config.timeout_seconds,
        headers=_memory_headers(),
        payload=payload,
    )
    if not isinstance(response, Mapping):
        raise WorkflowBlocked("memory writeback response must be a JSON object")
    return response


def _probe(config: ExecutorConfig, base: str, label: str) -> None:
    try:
        _json_request(
            base + "/health",
            method="GET",
            timeout_seconds=config.timeout_seconds,
            headers={"Accept": "application/json"},
        )
    except Exception as exc:
        raise WorkflowBlocked(f"{label} address is not reachable: {_error_detail(exc)}") from exc


def _execute_panel_claim(
    *,
    config: ExecutorConfig,
    state: WorkflowStateStore,
    provider: HttpContributionProvider,
    claim: WorkflowClaim,
    request: Mapping[str, Any],
    panel: Mapping[str, Any],
    phase_hook: Callable[[str], None] | None,
) -> dict[str, str]:
    participants, decision = _validated_panel(request, panel)
    try:
        def _renew_panel() -> None:
            nonlocal claim
            claim = _renew(state, claim, config)

        _await_with_lease(
            config, _renew_panel, provider.ensure_agents, tenant_id=config.tenant_id,
            persona_ids=[p["persona_id"] for p in participants])
    except AgentProvisioningInProgress:
        raise
    except ContributionProviderError as exc:
        _api_post(config, f"/api/consult/requests/{claim.request_id}/events", {
            "request_id": claim.request_id, "event_type": "panel_agent_provisioning_blocked",
            "actor": {"actor_type": "service", "actor_id": CONSUMER_NAME},
            "content": {"reason": str(exc), "gated_decision": decision},
            "idempotency_key": f"{claim.request_id}:agents-blocked:{hashlib.sha256(str(exc).encode()).hexdigest()[:16]}"})
        raise AgentProvisioningBlocked(str(exc)) from exc
    trace_id = str(
        request.get("trace_id") or _stable_id("trace", config.tenant_id, claim.request_id)
    )
    if decision.get("type") == "harness_patch":
        if not config.evolution_url:
            raise WorkflowBlocked(
                "PANTHEON_EVOLUTION_API_URL is not configured for a harness patch panel"
            )
        _probe(config, config.evolution_url, "evolution")

    saved = claim.contribution or {}
    case = saved.get("case_file")
    if not isinstance(case, Mapping):
        try:
            # Owner reads are sequential inside the knowledge library. Keep the
            # durable lease alive during a slow composition and always join it.
            case = _await_with_lease(
                config, _renew_panel, _compose_panel_case_file, config, request, decision,
                _budget_seconds=None)
        except WorkflowBlocked as exc:
            _api_post(config, f"/api/consult/requests/{claim.request_id}/events", {
                "request_id": claim.request_id, "event_type": "panel_case_file_unavailable",
                "actor": {"actor_type": "service", "actor_id": CONSUMER_NAME},
                "content": {"reason": str(exc), "gated_decision": decision},
                "idempotency_key": f"{claim.request_id}:case-unavailable:{hashlib.sha256(str(exc).encode()).hexdigest()[:16]}"})
            raise
        state.save_progress(claim, phase="case_file_composed", contribution={"case_file": case})
    case_binding = {"case_file_id": case["case_file_id"], "digest": case["digest"],
                    "request_id": claim.request_id, "gated_decision": decision,
                    "initiator_persona_id": panel["initiator_persona_id"]}
    request = {**request, "case_file": case, "case_file_binding": case_binding}
    recorded = _api_post(config, f"/api/consult/requests/{claim.request_id}/events", {
        "request_id": claim.request_id, "event_type": "panel_case_file_attached",
        "actor": {"actor_type": "service", "actor_id": CONSUMER_NAME},
        "content": {**case_binding, "case_file": case},
        "idempotency_key": f"{claim.request_id}:case-file"})
    if not isinstance(recorded, Mapping) or not recorded.get("event_id"):
        raise WorkflowBlocked("panel case file was not durably acknowledged")

    gathered: dict[str, dict[str, Any]] = {}
    if isinstance(claim.contribution, Mapping):
        gathered = {
            str(k): dict(v)
            for k, v in (claim.contribution.get("panel_contributions") or {}).items()
        }
    contributions: list[QualifiedContribution] = []
    rejected: list[dict[str, Any]] = []
    for participant in participants:
        claim = _renew(state, claim, config)
        contribution = _panel_contribution(
                claim=claim,
                state=state,
                config=config,
                provider=provider,
                request=request,
                participant=participant,
                gathered=gathered,
            )
        found = _case_file_rejection_detail(contribution, case)
        if found:
            reason, detail = found
            invalid = {"persona_id": participant["persona_id"], "contribution_id": contribution.contribution_id,
                       "reason": reason, "detail": detail, **case_binding}
            rejected.append(invalid)
            event = _api_post(config, f"/api/consult/requests/{claim.request_id}/events", {
                "request_id": claim.request_id, "event_type": "panel_contribution_rejected",
                "actor": {"actor_type": "service", "actor_id": CONSUMER_NAME},
                "content": invalid, "idempotency_key": contribution.contribution_id + ":rejected"})
            if not isinstance(event, Mapping) or not event.get("event_id"):
                raise WorkflowBlocked("panel rejection was not durably acknowledged")
        else:
            contributions.append(contribution)
    _phase_hook(phase_hook, "panel_contributions_received")

    service_actor = {"actor_type": "service", "actor_id": CONSUMER_NAME}
    all_evidence: list[str] = []
    for contribution in contributions:
        participant = next(p for p in participants if p["persona_id"] == contribution.participant_ref)
        claim = _renew(state, claim, config)
        base = contribution.contribution_id
        assigned = _api_post(
            config,
            f"/api/consult/requests/{claim.request_id}/participants",
            {
                "participant_type": "persona",
                "participant_ref": contribution.participant_ref,
                "role": participant["role"],
                "trace_id": trace_id,
                "initiated_by": service_actor,
                "idempotency_key": base + ":participant",
            },
        )
        if not isinstance(assigned, Mapping) or not assigned.get("participant_id"):
            raise WorkflowBlocked("panel participant assignment was not acknowledged")
        actor = {
            "actor_type": "persona",
            "actor_id": contribution.participant_ref,
        }
        event = _api_post(
            config,
            f"/api/consult/requests/{claim.request_id}/events",
            {
                "request_id": claim.request_id,
                "event_type": contribution.event_type,
                "actor": actor,
                "content": {
                    **contribution.event_content,
                    "recommendation": contribution.recommendation,
                    "role": participant["role"],
                    **case_binding,
                },
                "evidence_refs": [str(i["id"]) for i in contribution.evidence],
                "idempotency_key": base + ":event",
            },
        )
        if not isinstance(event, Mapping) or not event.get("event_id"):
            raise WorkflowBlocked("panel transcript event was not acknowledged")
        for evidence in contribution.evidence:
            attachment = _api_post(
                config,
                f"/api/consult/requests/{claim.request_id}/evidence",
                {
                    "evidence_ref": dict(evidence),
                    "attached_by": actor,
                    "trace_id": trace_id,
                    "idempotency_key": base + ":evidence:" + str(evidence["id"]),
                },
            )
            if not isinstance(attachment, Mapping) or not attachment.get("attachment_id"):
                raise WorkflowBlocked("panel evidence was not acknowledged")
            all_evidence.append(str(evidence["id"]))
    state.save_progress(claim, phase="panel_recorded")
    _phase_hook(phase_hook, "panel_recorded")

    gate, summary, recommendation, findings, confidence = _synthesize(
        participants, contributions
    )
    # SQLite serializes the snapshot with sorted object keys. Use stable list
    # ordering too, so replayed synthesis events/memos retain identical payloads.
    missing = sorted(f"{name}/{u['owner']}: {u['reason']}" for name, group in case["groups"].items()
                     for u in group["unavailable"] if not u.get("expected"))
    if missing:
        gate["outcome"] = "operator_decision"
        gate["operator_decision_required"] = True
        gate["reasons"] = [*gate["reasons"], *missing]
        recommendation = "escalate"
        summary += " Case-file sources unavailable; operator decision required: " + "; ".join(missing) + "."
    summary += f" Case file: {case['case_file_id']} digest={case['digest']}."
    if rejected:
        summary += " Invalid contributions excluded: " + "; ".join(
            f"{r['persona_id']}: {r['reason']}" + (f" ({r['detail']})" if r.get("detail") else "")
            for r in rejected) + "."
    synth_ref = f"consult-panel:{claim.request_id}"
    synth_key = _stable_id("panel-synthesis", config.tenant_id, claim.request_id)
    claim = _renew(state, claim, config)
    assigned = _api_post(
        config,
        f"/api/consult/requests/{claim.request_id}/participants",
        {
            "participant_type": "committee",
            "participant_ref": synth_ref,
            "role": "observer",
            "trace_id": trace_id,
            "initiated_by": service_actor,
            "idempotency_key": synth_key + ":participant",
        },
    )
    if not isinstance(assigned, Mapping) or not assigned.get("participant_id"):
        raise WorkflowBlocked("panel synthesis participant was not acknowledged")
    synth_event = _api_post(
        config,
        f"/api/consult/requests/{claim.request_id}/events",
        {
            "request_id": claim.request_id,
            "event_type": "panel_synthesis",
            "actor": {"actor_type": "committee", "actor_id": synth_ref},
            "content": {"voting": False, "gate": gate, "gated_decision": decision,
                        **case_binding, "rejected_contributions": rejected},
            "evidence_refs": all_evidence,
            "idempotency_key": synth_key + ":event",
        },
    )
    if not isinstance(synth_event, Mapping) or not synth_event.get("event_id"):
        raise WorkflowBlocked("panel synthesis event was not acknowledged")
    memo = _api_post(
        config,
        "/api/consult/memos",
        {
            "request_id": claim.request_id,
            "memo_type": "committee_summary",
            "author_type": "committee",
            "author_ref": synth_ref,
            "summary": summary,
            "findings": findings,
            "recommendation": recommendation,
            "confidence": confidence,
            "trace_id": trace_id,
            "idempotency_key": synth_key + ":memo",
        },
    )
    if not isinstance(memo, Mapping) or not memo.get("memo_id"):
        raise WorkflowBlocked("panel synthesis memo was not acknowledged")
    memo_id = str(memo["memo_id"])
    state.save_progress(claim, phase="memo_submitted", memo_id=memo_id)
    claim = _renew(state, claim, config)
    published = _api_post(config, f"/api/consult/memos/{memo_id}/publish", {})
    if not isinstance(published, Mapping) or published.get("status") != "published":
        raise WorkflowBlocked("panel synthesis memo publish was not acknowledged")
    state.save_progress(claim, phase="memo_published", memo_id=memo_id)
    _phase_hook(phase_hook, "memo_published")

    # Fail-closed hold first: persist and dispatch the gate handoff (which
    # installs the operator-decision hold at the decision owner) before any
    # asynchronous memory write, so a memory outage cannot leave a published
    # veto without a hold.
    claim = _renew(state, claim, config)
    memo_ref = f"consultation://memos/{memo_id}"
    handoff = _api_post(
        config,
        "/api/consult/handoffs",
        {
            "request_id": claim.request_id,
            "target_gate": f"consultation.panel.{decision['type']}.reviewed",
            "memo_ids": [memo_id],
            "evidence_refs": [memo_ref, *all_evidence],
            "trace_id": trace_id,
            "initiated_by": service_actor,
            "idempotency_key": synth_key + ":handoff",
        },
    )
    if not isinstance(handoff, Mapping) or not handoff.get("handoff_id"):
        raise WorkflowBlocked("panel gate handoff was not durably acknowledged")
    handoff_id = str(handoff["handoff_id"])
    state.save_progress(
        claim, phase="handoff_persisted", memo_id=memo_id, handoff_id=handoff_id
    )
    claim = _renew(state, claim, config)
    if handoff.get("status") == "acknowledged":
        # A memory-only retry must not resend a handoff whose mutable status
        # and sent_at now differ from the sink's original idempotent payload.
        consumer_ref = "persisted-acknowledgement"
        acknowledged = handoff
    else:
        consumer_ref = _dispatch_handoff(
            config,
            request=request,
            handoff=handoff,
            extra={
                "gated_decision": decision,
                "gate": gate,
                "memo_evidence_ref": memo_ref,
            },
        )
        acknowledged = _api_post(
            config,
            f"/api/consult/handoffs/{handoff_id}/acknowledge",
            {"consumer_ref": consumer_ref},
        )
    if not isinstance(acknowledged, Mapping) or acknowledged.get("status") != "acknowledged":
        raise WorkflowBlocked("panel handoff acknowledgement was not persisted")
    state.save_progress(
        claim, phase="handoff_acknowledged", memo_id=memo_id, handoff_id=handoff_id
    )
    _phase_hook(phase_hook, "handoff_acknowledged")

    claim = _renew(state, claim, config)
    _write_panel_memory(
        config,
        request=request,
        panel=panel,
        decision=decision,
        participants=participants,
        gate=gate,
        memo_id=memo_id,
        summary=summary,
        confidence=confidence,
        evidence_ids=all_evidence,
    )
    state.save_progress(claim, phase="memory_written", memo_id=memo_id)
    _phase_hook(phase_hook, "memory_written")

    state.complete(claim, memo_id=memo_id, handoff_id=handoff_id)
    return {
        "request_id": claim.request_id,
        "outcome": "completed",
        "detail": (
            f"memo={memo_id} handoff={handoff_id} acknowledged_by={consumer_ref} "
            f"gate={gate['outcome']}"
        ),
    }


class _HttpMeetingStoreProxy:
    """HTTP-backed store proxy so workflow_executor updates consultation-svc over its API."""

    def __init__(self, config: ExecutorConfig, meeting_id: str, trace_id: str) -> None:
        self.config = config
        self.meeting_id = meeting_id
        self.trace_id = trace_id
        self._cached_meeting: dict[str, Any] | None = None
        self._loaded_snapshot: dict[str, Any] | None = None
        self._attached_ids: set[str] = set()

    def get_meeting(self, meeting_id: str) -> dict[str, Any] | None:
        if self._cached_meeting is not None and self._cached_meeting.get("meeting_id") == meeting_id:
            return dict(self._cached_meeting)
        resp = _api_get(self.config, f"/api/consult/meetings/{meeting_id}")
        if isinstance(resp, Mapping):
            meeting = dict(resp)
            # The detail route adds display-only live owner progress and failed chair
            # review enrichment to the frozen snapshot. Round inputs must be built from
            # the stored snapshot alone, or a resumed round no longer matches its receipts.
            _detail_only_action_keys = ("live_owner_status", "last_failed_chair_review")
            meeting["prior_actions"] = [
                {k: v for k, v in a.items() if k not in _detail_only_action_keys}
                if isinstance(a, Mapping) else a
                for a in meeting.get("prior_actions") or []
            ]
            for key in ("actions", "in_round_actions"):
                if not isinstance(meeting.get(key), list):
                    continue
                meeting[key] = [
                    {k: v for k, v in a.items() if k not in _detail_only_action_keys}
                    if isinstance(a, Mapping) else a
                    for a in meeting[key]
                ]
            if isinstance(meeting.get("synthesis"), Mapping) and isinstance(meeting["synthesis"].get("actions"), list):
                synth_copy = dict(meeting["synthesis"])
                synth_copy["actions"] = [
                    {k: v for k, v in a.items() if k not in _detail_only_action_keys}
                    if isinstance(a, Mapping) else a
                    for a in synth_copy["actions"]
                ]
                meeting["synthesis"] = synth_copy
            meeting.pop("chair_review_readback", None)
            meeting.pop("prior_action_review_failures", None)
            self._cached_meeting = meeting
            if self._loaded_snapshot is None:
                self._loaded_snapshot = copy.deepcopy(meeting)
            return dict(meeting)
        return None

    def unchanged_since_load(self, meeting: Mapping[str, Any]) -> bool:
        """True when the run left the meeting identical to the first owner read.

        The detail view embeds volatile execution_state, so syncing an unchanged
        projection back would append a full lifecycle snapshot on every wait poll.
        """
        return self._loaded_snapshot is not None and dict(meeting) == self._loaded_snapshot

    def freeze_evidence(self, meeting_id: str) -> dict[str, Any] | None:
        """Ask the owner to freeze the evidence set at the cutoff and return its record."""
        self._cached_meeting = None
        resp = _api_post(self.config, f"/api/consult/meetings/{meeting_id}/sync",
                         {"freeze_evidence": True})
        meeting = resp.get("meeting") if isinstance(resp, Mapping) else None
        return dict(meeting) if isinstance(meeting, Mapping) else None

    def put_meeting(self, meeting: Mapping[str, Any]) -> None:
        self._cached_meeting = dict(meeting)
        _api_post(
            self.config,
            f"/api/consult/meetings/{self.meeting_id}/sync",
            {"meeting": dict(meeting)},
        )

    def sync_action_review_recovery(self, update: Mapping[str, Any]) -> Any:
        """Send only a recovered chair review; the owner merges it into its stored record."""
        from .meetings import ReviewRecoveryRefused
        self._cached_meeting = None  # the owner record changes; never write back a stale projection
        try:
            return _api_post(self.config, f"/api/consult/meetings/{self.meeting_id}/sync",
                             {"action_review_recovery": dict(update)})
        except urllib.error.HTTPError as exc:
            if exc.code != 409:
                raise
            try:
                reason = json.loads(exc.read().decode("utf-8")).get("reason")
            except Exception:  # noqa: BLE001 - refusal body is advisory
                reason = None
            raise ReviewRecoveryRefused("owner_refused:" + str(reason or "conflict")) from exc

    def put_meeting_schedule(self, schedule_entry: Mapping[str, Any]) -> None:
        _api_post(
            self.config,
            f"/api/consult/meetings/{self.meeting_id}/sync",
            {"schedules": [dict(schedule_entry)]},
        )

    def put_meeting_refusal(self, refusal: Mapping[str, Any]) -> None:
        _api_post(
            self.config,
            f"/api/consult/meetings/{self.meeting_id}/sync",
            {"refusals": [dict(refusal)]},
        )

    def put_participant(self, participant: Any) -> None:
        _api_post(
            self.config,
            f"/api/consult/requests/{participant.request_id}/participants",
            {
                "participant_type": participant.participant_type.value,
                "participant_ref": participant.participant_ref,
                "role": participant.role.value,
                "trace_id": self.trace_id,
                "initiated_by": {"actor_type": "service", "actor_id": CONSUMER_NAME},
                "idempotency_key": participant.participant_id,
            },
        )

    def get_transcript(self, request_id: str) -> Any:
        return None

    def add_transcript_event(self, request_id: str, event: Any) -> None:
        _api_post(
            self.config,
            f"/api/consult/requests/{request_id}/events",
            {
                "request_id": request_id,
                "event_type": event.event_type,
                "actor": {
                    "actor_type": event.actor.actor_type,
                    "actor_id": event.actor.actor_id,
                },
                "content": dict(event.content),
                "evidence_refs": list(event.evidence_refs),
                "idempotency_key": event.event_id,
            },
        )

    def get_evidence_attachment(self, attachment_id: str) -> Any:
        return True if attachment_id in self._attached_ids else None

    def put_evidence_attachment(self, attachment: Any) -> None:
        self._attached_ids.add(str(attachment.attachment_id))
        _api_post(
            self.config,
            f"/api/consult/requests/{attachment.request_id}/evidence",
            {
                "evidence_ref": attachment.evidence_ref.model_dump(mode="json"),
                "attached_by": {
                    "actor_type": attachment.attached_by.actor_type,
                    "actor_id": attachment.attached_by.actor_id,
                },
                "trace_id": attachment.trace_id,
                "idempotency_key": attachment.attachment_id,
            },
        )

    def put_memo(self, memo: Any) -> dict[str, Any]:
        payload = {
            "request_id": memo.request_id,
            "memo_type": memo.memo_type.value,
            "author_type": memo.author_type.value,
            "author_ref": memo.author_ref,
            "summary": memo.summary,
            "findings": [f.model_dump(mode="json") for f in memo.findings],
            "recommendation": memo.recommendation.value,
            "confidence": memo.confidence,
            "trace_id": memo.trace_id,
            "idempotency_key": memo.memo_id,
        }
        try:
            submitted = _api_post(self.config, "/api/consult/memos", payload)
        except urllib.error.HTTPError as exc:
            if exc.code != 409:
                raise
            # A retried step re-synthesized different text under the same stable key.
            # The memo already recorded for this request is the record: reuse, never re-create.
            query = urllib.parse.urlencode({"request_id": memo.request_id})
            existing = next(
                (
                    row for row in (_api_get(self.config, f"/api/consult/memos?{query}") or [])
                    if isinstance(row, Mapping)
                    and row.get("memo_type") == payload["memo_type"]
                    and row.get("author_ref") == payload["author_ref"]
                ),
                None,
            )
            if existing is None or not existing.get("memo_id"):
                raise
            submitted = existing
        memo_id = str(submitted["memo_id"])
        published = _api_post(
            self.config,
            f"/api/consult/memos/{memo_id}/publish",
            {},
        )
        return dict(published) if isinstance(published, Mapping) else {"memo_id": memo_id}

    def get_request(self, request_id: str) -> Any:
        return None

    def put_request(self, request_obj: Any) -> None:
        pass


def _execute_meeting_claim(
    *,
    config: ExecutorConfig,
    state: WorkflowStateStore,
    provider: HttpContributionProvider,
    claim: WorkflowClaim,
    request: Mapping[str, Any],
    phase_hook: Callable[[str], None] | None,
) -> dict[str, str]:
    from .meetings import MeetingRefusedError, execute_persona_meeting

    nonlocal_claim = claim

    def _renew_cb() -> None:
        nonlocal nonlocal_claim
        nonlocal_claim = _renew(state, nonlocal_claim, config)

    def _provider_call(call: Callable[..., Any], **kwargs: Any) -> Any:
        # Keep the fenced claim alive while OpenClaw is working. Always join
        # the bounded provider call, including on a renewal failure; no work
        # may keep running after this claim has returned to the executor.
        return _await_with_lease(config, _renew_cb, call, **kwargs)

    class LeaseRenewingProvider:
        def ensure_agents(self, **kwargs: Any) -> Any:
            return _provider_call(provider.ensure_agents, **kwargs)

        def obtain(self, **kwargs: Any) -> Any:
            return _provider_call(provider.obtain, **kwargs)

    trace_id = str(
        request.get("trace_id") or _stable_id("trace", config.tenant_id, claim.request_id)
    )
    proxy_store = _HttpMeetingStoreProxy(config, claim.request_id, trace_id)
    if claim.phase == "waiting_for_evidence":
        meeting = proxy_store.get_meeting(claim.request_id)
        # The owner may have persisted resume, Round 3, frozen close, or closed replay just before a crash.
        if not _wait_checkpoint_eligible(request, meeting, claim.tenant_id, claim.request_id):
            raise WorkflowBlocked("parked meeting checkpoint no longer eligible")
        if request.get("status") == "failed":
            _renew_cb()
            # The previous release recorded exhaustion on the request. Only the
            # current fenced redrive may clear that projection on the owner.
            _api_post(config, f"/api/consult/meetings/{claim.request_id}/sync", {
                "resume_wait": claim.lease_token,
            })
            _EXHAUSTION_RECORDED.discard((claim.tenant_id, claim.request_id))
    try:
        completed_meeting = execute_persona_meeting(
            store=proxy_store,
            meeting_id=claim.request_id,
            tenant_id=config.tenant_id,
            provider=LeaseRenewingProvider(),
            memory_url=config.memory_url,
            renew_lease=_renew_cb,
        )
    except MeetingRefusedError as exc:
        _api_post(
            config,
            f"/api/consult/meetings/{claim.request_id}/sync",
            {
                "request_status": "failed",
                "completed_at": _utc_now(),
            },
        )
        state.complete(nonlocal_claim, memo_id=f"refused:{exc.reason}", handoff_id="none")
        return {
            "request_id": claim.request_id,
            "outcome": "completed",
            "detail": f"meeting_refused={exc.reason}",
        }

    if completed_meeting.get("status") == "waiting_for_evidence":
        if not proxy_store.unchanged_since_load(completed_meeting):
            _api_post(
                config,
                f"/api/consult/meetings/{claim.request_id}/sync",
                {
                    "meeting": completed_meeting,
                },
            )
        wait_state = completed_meeting.get("wait_state") if isinstance(completed_meeting.get("wait_state"), Mapping) else {}
        now_ts = time.time()
        deadline_ts = now_ts + max(1.0, float(config.retry_after_seconds))
        raw_deadline = str(wait_state.get("deadline_at") or "").strip()
        if raw_deadline:
            try:
                parsed_dt = datetime.fromisoformat(raw_deadline.replace("Z", "+00:00"))
                deadline_ts = parsed_dt.timestamp()
            except ValueError:
                pass
        if deadline_ts <= now_ts:
            next_check_at = now_ts
        else:
            next_check_at = min(deadline_ts, now_ts + max(1.0, float(config.retry_after_seconds)))
        state.park_waiting(nonlocal_claim, available_at=next_check_at, phase="waiting_for_evidence")
        _phase_hook(phase_hook, "waiting_for_evidence")
        return {
            "request_id": claim.request_id,
            "outcome": "waiting",
            "detail": (
                f"waiting_for_evidence ticket={wait_state.get('ticket_id') or 'none'} "
                f"deadline={raw_deadline or 'unspecified'}"
            ),
        }

    _api_post(
        config,
        f"/api/consult/meetings/{claim.request_id}/sync",
        {
            "meeting": completed_meeting,
            "request_status": "published",
            "completed_at": completed_meeting.get("closed_at") or _utc_now(),
        },
    )
    memo_id = str((completed_meeting.get("minutes") or {}).get("memo_id") or f"mem-{claim.request_id}")
    dissent_id = str((completed_meeting.get("synthesis") or {}).get("dissent_memo_id") or "none")
    state.save_progress(nonlocal_claim, phase="meeting_completed", memo_id=memo_id)
    _phase_hook(phase_hook, "meeting_completed")
    state.complete(nonlocal_claim, memo_id=memo_id, handoff_id=dissent_id)
    return {
        "request_id": claim.request_id,
        "outcome": "completed",
        "detail": (
            f"memo={memo_id} dissent={dissent_id} "
            f"outcome={completed_meeting.get('outcome')}"
        ),
    }


def _error_detail(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        return f"http_error={exc.code} {exc.reason} url={exc.url}"
    return str(exc)


# Request ids whose exhausted recovery was already recorded on the request.
_EXHAUSTION_RECORDED: set[tuple[str, str]] = set()


def _probe_case_file_credentials(config: ExecutorConfig) -> None:
    """Persona and registry owner reads with the executor's own credentials.

    A 404 on the probe id is an answer; 401/403, 5xx or no transport is not.
    """
    from dataclasses import replace

    owners = decision_case.Owners.from_env(token_keys=CASE_FILE_TOKEN_KEYS)
    if config.memory_url:
        owners = replace(owners, memory=decision_case.OwnerEndpoint(
            config.memory_url, memory_read_identity()[0]))
    for endpoint, path in (
        (owners.pool, "/api/personas/consult-redrive-probe/strategy-pool"),
        (owners.registry, "/api/registry/entries/consult-redrive-probe"),
    ):
        try:
            decision_case.http_json(endpoint, path, tenant_id=config.tenant_id)
        except decision_case.OwnerUnavailable as exc:
            if exc.reason.startswith(("http_404", "http_400", "http_422")):
                continue
            raise


WRITEBACK_PROBE_INTERVAL_SECONDS = 900.0
# (tenant, memory_url) -> (checked monotonic seconds, error text or "" when healthy)
_WRITEBACK_PROBE_CACHE: dict[tuple[str, str], tuple[float, str]] = {}


def _writeback_probe_interval() -> float:
    raw = os.getenv("CONSULTATION_WRITEBACK_PROBE_INTERVAL_SECONDS", "").strip()
    try:
        return max(float(raw), 0.0) if raw else WRITEBACK_PROBE_INTERVAL_SECONDS
    except ValueError:
        return WRITEBACK_PROBE_INTERVAL_SECONDS


def _probe_writeback_identity(config: ExecutorConfig) -> None:
    """Authenticate to the memory writeback with the consultation write identity.

    The payload names write_authority consultation-svc and the executor tenant,
    so it passes memory-svc's identity, authority and tenant checks, and is then
    rejected by validation (400/422, no source_event_*) so nothing is written.
    401/403, 5xx or no transport fails. The request is made at most once per
    probe interval; between probes the last answer is returned without a request.
    """
    if not config.memory_url:
        raise WorkflowBlocked("memory writeback address is not configured")
    key = (config.tenant_id, config.memory_url)
    now = time.monotonic()
    cached = _WRITEBACK_PROBE_CACHE.get(key)
    if cached is not None and now - cached[0] < _writeback_probe_interval():
        if cached[1]:
            raise WorkflowBlocked(cached[1])
        return
    try:
        _json_request(
            config.memory_url + "/api/memory/writebacks/learn-feedback",
            method="POST",
            timeout_seconds=config.timeout_seconds,
            headers=_memory_headers(),
            payload={"write_authority": "consultation-svc", "tenant_id": config.tenant_id},
        )
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 404, 409, 422):
            _WRITEBACK_PROBE_CACHE[key] = (now, "")
            return
        _WRITEBACK_PROBE_CACHE[key] = (now, _error_detail(exc)[:300])
        raise
    except Exception as exc:
        _WRITEBACK_PROBE_CACHE[key] = (now, _error_detail(exc)[:300])
        raise
    # A 2xx would mean a write happened; still an answer from the identity check.
    _WRITEBACK_PROBE_CACHE[key] = (now, "")


def _request_persona_ids(config: ExecutorConfig, request_id: str) -> list[str]:
    request = _api_get(config, f"/api/consult/requests/{request_id}")
    metadata = (request.get("metadata") or {}) if isinstance(request, Mapping) else {}
    found: list[str] = []
    panel = metadata.get("panel") or {}
    meeting = metadata.get("meeting") or {}
    for group in (panel.get("participants"), meeting.get("participants")):
        for item in group or []:
            if isinstance(item, Mapping):
                value = item.get("persona_id") or item.get("id")
            else:
                value = item
            if value:
                found.append(str(value))
    if not found:
        meeting_row = _api_get(config, f"/api/consult/meetings/{request_id}")
        for item in (meeting_row or {}).get("participants") or []:
            value = item.get("persona_id") or item.get("id") if isinstance(item, Mapping) else item
            if value:
                found.append(str(value))
    if not found and isinstance(request, Mapping) and request.get("from_persona_id"):
        found.append(str(request["from_persona_id"]))
    return list(dict.fromkeys(found))[:1]


def _probe_ensure_route(
    config: ExecutorConfig, provider: HttpContributionProvider, request_id: str
) -> None:
    persona_ids = _request_persona_ids(config, request_id)
    if not persona_ids:
        raise WorkflowBlocked("ensure probe has no persona to reconcile")
    _await_with_lease(
        config, None, provider.ensure_agents,
        tenant_id=config.tenant_id, persona_ids=persona_ids)


def _record_recovery_exhausted(
    config: ExecutorConfig,
    row: Mapping[str, Any],
    *,
    request: Any = None,
    meeting: Any = None,
) -> None:
    """Name the failure on the request itself so readers stop treating it as pending."""
    request_id = str(row["request_id"])
    key = (config.tenant_id, request_id)
    if key in _EXHAUSTION_RECORDED:
        return
    if request is None:
        try:
            request = _api_get(config, f"/api/consult/requests/{request_id}")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                _EXHAUSTION_RECORDED.add(key)
                return
            raise
    meeting_closed = (
        isinstance(meeting, Mapping)
        and (meeting.get("status") == "closed" or bool((meeting.get("minutes") or {}).get("memo_id")))
    ) or str(row.get("last_error") or "") == "wait_recovery_ineligible:meeting_closed"
    if (
        isinstance(request, Mapping)
        and request.get("tenant_id", config.tenant_id) == config.tenant_id
        and request.get("request_id", request_id) == request_id
        and str(request.get("status") or "") not in ("failed", "published", "cancelled")
        and not request.get("canceled_at")
        and not meeting_closed
    ):
        reason = str(row.get("last_error") or "")[:300]
        try:
            _api_post(config, f"/api/consult/requests/{request_id}/events", {
                "request_id": request_id, "event_type": "workflow_recovery_exhausted",
                "actor": {"actor_type": "service", "actor_id": CONSUMER_NAME},
                "content": {"reason": reason, "redrive_count": int(row.get("replay_count") or 0)},
                "idempotency_key": f"{request_id}:recovery-exhausted"})
        except Exception:  # the status below is the contract; the event is advisory
            pass
        _api_post(config, f"/api/consult/meetings/{request_id}/sync", {
            "request_status": "failed", "completed_at": _utc_now()})
    _EXHAUSTION_RECORDED.add(key)


def recover_dead_letters(
    *,
    config: ExecutorConfig,
    state: WorkflowStateStore,
    provider: HttpContributionProvider,
) -> dict[str, Any]:
    """Redrive dead letters whose cause is fixed, bounded, once probes answer.

    Per tick: at most ``AUTO_REDRIVE_PER_TICK`` items redriven, one probe per
    reason class (one persona + one registry read for auth; one adapter ensure
    call for ensure), nothing when there is no recoverable dead letter. An item
    redriven ``AUTO_REDRIVE_MAX_PER_ITEM`` times stays dead_letter with its
    reason and is named failed on its request. Parked waits share that cap
    and probe at most AUTO_REDRIVE_PER_TICK request/detail pairs per tick.
    """
    summary: dict[str, Any] = {"redriven": [], "exhausted": [], "probe_failed": [], "errors": []}
    rows = state.list_items(tenant_id=config.tenant_id, status="dead_letter")
    candidates: dict[str, list[dict[str, Any]]] = {
        REDRIVE_AUTH: [], REDRIVE_ENSURE: [], REDRIVE_WRITEBACK: [], REDRIVE_IDEMPOTENT: []}
    waits = []
    for row in rows:
        kind = redrive_kind(row)
        _touch_progress()
        if recovery_exhausted(row):
            try:
                _record_recovery_exhausted(config, row)
                summary["exhausted"].append(str(row["request_id"]))
            except Exception as exc:
                summary["errors"].append(
                    f"request_id={row['request_id']} exhausted_record={_error_detail(exc)}")
        elif kind == REDRIVE_WAIT:
            waits.append(row)
        elif kind is not None:
            candidates[kind].append(row)
    healthy: dict[str, bool] = {}
    for kind, items in candidates.items():
        if not items:
            continue
        try:
            if kind == REDRIVE_AUTH:
                _probe_case_file_credentials(config)
            elif kind == REDRIVE_WRITEBACK:
                _probe_writeback_identity(config)
            elif kind == REDRIVE_IDEMPOTENT:
                pass  # retry is idempotent by recorded step keys; nothing to probe
            else:
                _probe_ensure_route(config, provider, str(items[0]["request_id"]))
            healthy[kind] = True
        except Exception as exc:
            healthy[kind] = False
            summary["probe_failed"].append(f"{kind}: {_error_detail(exc)}"[:300])
        _touch_progress()
    budget = AUTO_REDRIVE_PER_TICK
    if waits:
        # Probe the actual owner paths before consuming a replay. Rotate so an
        # invalid/closed row cannot starve later waits or grow a retry queue.
        for _ in range(min(budget, len(waits))):
            row = waits[state.wait_probe_offset % len(waits)]
            state.wait_probe_offset = (state.wait_probe_offset + 1) % len(waits)
            mid = str(row["request_id"])
            _touch_progress()
            request: Any = None
            meeting: Any = None
            ineligible_reason: str | None = None
            try:
                request = _api_get(config, f"/api/consult/requests/{mid}")
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    ineligible_reason = "wait_recovery_ineligible:request_not_found"
                else:
                    summary["probe_failed"].append(f"{REDRIVE_WAIT}: {_error_detail(exc)}"[:300])
                    continue
            except Exception as exc:
                summary["probe_failed"].append(f"{REDRIVE_WAIT}: {_error_detail(exc)}"[:300])
                continue
            if ineligible_reason is None and not _wait_request_matches(request, config.tenant_id, mid):
                ineligible_reason = "wait_recovery_ineligible:request_ineligible"
            elif ineligible_reason is None:
                try:
                    meeting = _api_get(config, f"/api/consult/meetings/{mid}")
                except urllib.error.HTTPError as exc:
                    if exc.code == 404:
                        ineligible_reason = "wait_recovery_ineligible:meeting_not_found"
                    else:
                        summary["probe_failed"].append(f"{REDRIVE_WAIT}: {_error_detail(exc)}"[:300])
                        continue
                except Exception as exc:
                    summary["probe_failed"].append(f"{REDRIVE_WAIT}: {_error_detail(exc)}"[:300])
                    continue
                if ineligible_reason is None and not _wait_checkpoint_eligible(
                    request, meeting, config.tenant_id, mid
                ):
                    if isinstance(meeting, Mapping) and (
                        meeting.get("status") == "closed"
                        or bool((meeting.get("minutes") or {}).get("memo_id"))
                    ):
                        ineligible_reason = "wait_recovery_ineligible:meeting_closed"
                    else:
                        ineligible_reason = "wait_recovery_ineligible:checkpoint_ineligible"
            if ineligible_reason is not None:
                if state.exhaust_dead_letter(
                    tenant_id=config.tenant_id,
                    request_id=mid,
                    reason=ineligible_reason,
                    expected_epoch=row["lease_epoch"],
                ):
                    try:
                        _record_recovery_exhausted(
                            config,
                            {**row, "last_error": ineligible_reason},
                            request=request,
                            meeting=meeting,
                        )
                    except Exception as exc:
                        summary["errors"].append(
                            f"request_id={mid} exhausted_record={_error_detail(exc)}"
                        )
                    summary["exhausted"].append(mid)
                continue
            if is_waited_ticket_verification_unavailable(row.get("last_error")):
                from .meetings import _is_transient_waited_ticket_error, is_parked_chair_wait

                if is_parked_chair_wait(meeting, config.tenant_id, mid):
                    waited_tid = str((meeting.get("wait_state") or {}).get("ticket_id") or "").strip()
                    if waited_tid:
                        from .meeting_outputs import read_same_meeting_waited_ticket

                        try:
                            waited_read = read_same_meeting_waited_ticket(meeting, waited_tid)
                        except Exception as exc:
                            summary["probe_failed"].append(
                                f"{REDRIVE_WAIT}: {_error_detail(exc)}"[:300]
                            )
                            continue
                        _touch_progress()
                        if _is_transient_waited_ticket_error(waited_read):
                            reason = str((waited_read or {}).get("reason") or "unavailable").strip()
                            summary["probe_failed"].append(
                                f"{REDRIVE_WAIT}: {WAITED_TICKET_VERIFICATION_UNAVAILABLE_PREFIX}{reason}"[:300]
                            )
                            continue
            if state.redrive_dead_letter(
                tenant_id=config.tenant_id, request_id=mid, expected_epoch=row["lease_epoch"],
            ):
                summary["redriven"].append(mid)
                budget -= 1
    for kind, items in candidates.items():
        if not healthy.get(kind):
            continue
        for row in items:
            if budget <= 0:
                break
            if state.redrive_dead_letter(
                tenant_id=config.tenant_id,
                request_id=str(row["request_id"]),
                max_redrives=AUTO_REDRIVE_MAX_PER_ITEM,
            ):
                summary["redriven"].append(str(row["request_id"]))
                budget -= 1
    return summary


def run_tick(
    *,
    config: ExecutorConfig | None = None,
    state: WorkflowStateStore | None = None,
    provider: HttpContributionProvider | None = None,
    progress: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Discover, claim, and process a bounded batch of consultation work.

    ``progress`` refreshes liveness only (file age / progress timestamp); it is
    called on lease renewals, between claims and between dead-letter probes.
    """
    global _PROGRESS
    previous = _PROGRESS
    _PROGRESS = progress
    _progress_last[0] = float("-inf")
    try:
        return _run_tick(config=config, state=state, provider=provider)
    finally:
        _PROGRESS = previous


def _run_tick(
    *,
    config: ExecutorConfig | None,
    state: WorkflowStateStore | None,
    provider: HttpContributionProvider | None,
) -> dict[str, Any]:

    config = config or ExecutorConfig.from_env()
    state = state or WorkflowStateStore(config.state_path)
    provider = provider or HttpContributionProvider(
        endpoint=config.provider_url,
        bearer_token=config.provider_token,
        service_actor=config.provider_service_actor,
        timeout_seconds=config.timeout_seconds,
    )
    errors: list[str] = []
    outcomes: list[dict[str, str]] = []
    discovered = 0
    try:
        requests = fetch_pending_requests(config)
        discovered = len(requests)
        for request in requests:
            request_id = str(request.get("request_id") or "")
            tenant_id = str(request.get("tenant_id") or "")
            if tenant_id != config.tenant_id:
                errors.append(
                    f"request_id={request_id} tenant_mismatch={tenant_id!r}"
                )
                continue
            state.ensure_request(
                tenant_id=config.tenant_id,
                request_id=request_id,
            )
    except Exception as exc:  # discovery failure must not hide durable backlog
        errors.append(f"discovery_error={_error_detail(exc)}")

    recovery: dict[str, Any] = {}
    try:
        recovery = recover_dead_letters(config=config, state=state, provider=provider)
        errors.extend(recovery.get("errors") or [])
    except Exception as exc:  # recovery must never block the normal queue
        errors.append(f"dead_letter_recovery_error={_error_detail(exc)}")

    for _ in range(config.batch_size):
        _touch_progress()
        claim = state.claim_next(
            tenant_id=config.tenant_id,
            lease_owner=config.worker_id,
            lease_seconds=config.lease_seconds,
        )
        if claim is None:
            break
        try:
            outcome = execute_claim(
                config=config,
                state=state,
                provider=provider,
                claim=claim,
            )
            outcomes.append(outcome)
        except StaleWorkflowClaim as exc:
            errors.append(
                f"request_id={claim.request_id} stale_claim={_error_detail(exc)}"
            )
        except (ContributionBlocked, ContributionProviderError, WorkflowBlocked) as exc:
            reason = _error_detail(exc)
            try:
                terminal_status = state.block(
                    claim,
                    reason=reason,
                    max_blocked_attempts=(max(config.max_blocked_attempts, claim.blocked_count + 2)
                                          if isinstance(exc, AgentProvisioningBlocked)
                                          else config.max_blocked_attempts),
                    retry_after_seconds=config.retry_after_seconds,
                )
            except StaleWorkflowClaim as stale:
                errors.append(
                    f"request_id={claim.request_id} stale_claim={stale}"
                )
                continue
            outcomes.append(
                {
                    "request_id": claim.request_id,
                    "outcome": terminal_status,
                    "detail": reason,
                }
            )
        except Exception as exc:  # transport/validation failures are bounded
            reason = _error_detail(exc)
            try:
                terminal_status = state.block(
                    claim,
                    reason=reason,
                    max_blocked_attempts=config.max_blocked_attempts,
                    retry_after_seconds=config.retry_after_seconds,
                )
            except StaleWorkflowClaim as stale:
                errors.append(
                    f"request_id={claim.request_id} stale_claim={stale}"
                )
                continue
            outcomes.append(
                {
                    "request_id": claim.request_id,
                    "outcome": terminal_status,
                    "detail": reason,
                }
            )
            errors.append(f"request_id={claim.request_id} error={reason}")

    counts = state.counts(tenant_id=config.tenant_id)
    return {
        "tenant_id": config.tenant_id,
        "requests_discovered": discovered,
        "completed": sum(
            item["outcome"] == "completed" for item in outcomes
        ),
        "waiting": sum(item["outcome"] == "waiting" for item in outcomes),
        "blocked": sum(item["outcome"] == "blocked" for item in outcomes),
        "dead_lettered": sum(
            item["outcome"] == "dead_letter" for item in outcomes
        ),
        "errors": errors,
        "outcomes": outcomes,
        "recovery": {k: v for k, v in recovery.items() if k != "errors"},
        "state_counts": counts,
    }


def _write_health(path: str, state: Mapping[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    payload = json.dumps(dict(state), indent=2, sort_keys=True) + "\n"
    with temporary.open("w", encoding="utf-8") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, target)


def initial_health_state(config: ExecutorConfig) -> dict[str, Any]:
    """Return the executor-owned health record consumed by compose wiring."""

    return {
        "consumer_name": CONSUMER_NAME,
        "worker_id": config.worker_id,
        "tenant_id": config.tenant_id,
        "status": "starting",
        "ticks": 0,
        "last_tick_at": None,
        "last_success_at": None,
        "last_failure_at": None,
        "last_failure_reason": None,
        "total_completed": 0,
        "total_dead_lettered": 0,
        "functional_health": {
            "ready": False,
            "blocked_count": 0,
            "dead_letter_count": 0,
            "last_success_at": None,
        },
    }


def update_functional_health(
    health: dict[str, Any],
    result: Mapping[str, Any],
    *,
    observed_at: str | None = None,
) -> dict[str, Any]:
    """Apply one tick without allowing process liveness to mask blocked work."""

    timestamp = observed_at or _utc_now()
    raw_counts = result.get("state_counts")
    counts = dict(raw_counts) if isinstance(raw_counts, Mapping) else {}
    blocked_count = int(counts.get("blocked") or 0)
    dead_letter_count = int(counts.get("dead_letter") or 0)
    errors = [str(item) for item in (result.get("errors") or []) if str(item)]

    health["ticks"] = int(health.get("ticks") or 0) + 1
    health["last_tick_at"] = timestamp
    health["total_completed"] = int(health.get("total_completed") or 0) + int(
        result.get("completed") or 0
    )
    health["total_dead_lettered"] = int(
        health.get("total_dead_lettered") or 0
    ) + int(result.get("dead_lettered") or 0)
    health["state_counts"] = counts

    failures = list(errors)
    if blocked_count:
        failures.append(f"{blocked_count} blocked item(s)")
    if dead_letter_count:
        failures.append(f"{dead_letter_count} dead-letter item(s)")

    if failures:
        health["status"] = "degraded"
        health["last_failure_at"] = timestamp
        health["last_failure_reason"] = "; ".join(failures)
    else:
        health["status"] = "ok"
        health["last_success_at"] = timestamp
        health["last_failure_reason"] = None

    health["functional_health"] = {
        "ready": health["status"] == "ok" and health["last_success_at"] is not None,
        "blocked_count": blocked_count,
        "dead_letter_count": dead_letter_count,
        "last_success_at": health["last_success_at"],
    }
    return health


def main() -> int:
    config = ExecutorConfig.from_env()
    state = WorkflowStateStore(config.state_path)
    provider = HttpContributionProvider(
        endpoint=config.provider_url,
        bearer_token=config.provider_token,
        service_actor=config.provider_service_actor,
        timeout_seconds=config.timeout_seconds,
    )
    interval_seconds = _env_int(
        "CONSULTATION_WORKFLOW_EXECUTOR_INTERVAL_SECONDS",
        15,
        minimum=1,
    )
    max_ticks = _env_int(
        "CONSULTATION_WORKFLOW_EXECUTOR_MAX_TICKS",
        0,
        minimum=0,
    )
    health_file = str(
        os.getenv("CONSULTATION_WORKFLOW_EXECUTOR_HEALTH_FILE")
        or Path(config.state_path).with_name("workflow-health.json")
    )
    replay_ids = [
        value.strip()
        for value in str(
            os.getenv("CONSULTATION_WORKFLOW_REPLAY_DLQ_REQUESTS") or ""
        ).split(",")
        if value.strip()
    ]
    for request_id in replay_ids:
        state.replay_dead_letter(
            tenant_id=config.tenant_id,
            request_id=request_id,
        )

    # The lease must outlive the gap between ticks plus one tick's timeout.
    writer = _build_loop_writer(
        dsn=config.database_url,
        tenant_id=config.tenant_id,
        lease_duration_seconds=int(interval_seconds + config.timeout_seconds) + 1,
    )
    loop_id = os.getenv("PANTHEON_LOOP_ID") or "consultation"

    health = initial_health_state(config)

    def _progress() -> None:
        # Refresh only: the record of the last ended tick is re-written unchanged
        # (status / last_success_at are never advanced) plus a progress timestamp.
        _write_health(
            health_file,
            {**health, "progress_at": _utc_now(), "tick_in_progress": True},
        )
        if writer is not None:
            asyncio.run(writer.record_heartbeat(loop_id))

    tick = 0
    while True:
        tick += 1
        result = run_tick(
            config=config, state=state, provider=provider, progress=_progress
        )
        update_functional_health(health, result)
        _write_health(health_file, health)
        if writer is not None:
            try:
                publish_loop_truth(
                    writer, loop_id=loop_id, result=result, health=health
                )
            except Exception as exc:
                print(f"Warning: failed to write to LoopControllerWriter: {exc}", file=sys.stderr)
        print(
            json.dumps(
                {"tick": tick, "health": health, "result": result},
                sort_keys=True,
            ),
            flush=True,
        )
        if max_ticks and tick >= max_ticks:
            return 0
        time.sleep(interval_seconds)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
