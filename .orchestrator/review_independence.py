"""Shared model-family records and snapshot-only review capacity diagnostics."""
from __future__ import annotations

import re
import sys
from typing import Any, Callable, Iterable, Mapping

# Model families per AGENTS.md "Review Independence". Reviewer must be of a
# different family than the owner whenever another family has capacity.
AGENT_FAMILIES: dict[str, str] = {
    "claude": "claude",
    "claude2": "claude",
    "codex": "codex",
    "codex2": "codex",
    "antigravity": "antigravity",
    "antigravity2": "antigravity",
    "copilot": "copilot",
    "piastra": "piastra",
}
_REVIEW_EXCEPTION_REASON_LIMIT = 120


def agent_family(name: object) -> str | None:
    """Return the model family of an agent name, or None when it has none."""

    key = str(name or "").strip().casefold()
    if key in AGENT_FAMILIES:
        return AGENT_FAMILIES[key]
    # codex1_1 / codex2_3 style lane aliases belong to the codex family.
    if key.startswith("codex"):
        return "codex"
    return None


def build_review_independence_exception(
    *,
    owner: object,
    reviewer: object,
    capacity_evidence: Mapping[str, Any] | None = None,
) -> dict[str, object] | None:
    """Record why a same-family reviewer was used, or None when independent.

    Bounded: at most one entry per other family (four), each reason capped, so
    the record adds well under 1 KiB to one activity event per reassignment.
    """

    owner_family = agent_family(owner)
    reviewer_family = agent_family(reviewer)
    if owner_family is None or reviewer_family is None:
        return None
    if owner_family != reviewer_family:
        return None
    evidence = {
        str(key).strip().casefold(): str(value or "").strip()
        for key, value in (capacity_evidence or {}).items()
    }
    considered = []
    for family in sorted(set(AGENT_FAMILIES.values()) - {owner_family}):
        reason = evidence.get(family) or "evidence_unavailable"
        considered.append(
            {"family": family, "reason": reason[:_REVIEW_EXCEPTION_REASON_LIMIT]}
        )
    return {
        "owner_family": owner_family,
        "reviewer_family": reviewer_family,
        "considered": considered,
    }


def attach_review_independence_exception(
    event: dict[str, Any],
    capacity_evidence: Mapping[str, object] | None = None,
) -> dict[str, Any]:
    """Add the exception record to a canonical reassignment event, if due."""

    exception = build_review_independence_exception(
        owner=event.get("new_owner"),
        reviewer=event.get("new_reviewer"),
        capacity_evidence=capacity_evidence,
    )
    if exception is not None:
        event["review_independence_exception"] = exception
    return event


def review_exception_capacity_evidence(
    config: dict[str, Any],
    owner: str,
    reviewer: str,
    task: dict[str, Any] | None = None,
    *,
    state: dict[str, Any] | None = None,
    load_snapshot: Callable[..., dict[str, Any]],
    terminal_unavailability: Callable[..., str | None],
    can_take_task: Callable[..., bool],
) -> dict[str, str]:
    """Per-family concrete reason for a same-family reviewer pick.

    Only computed when owner and reviewer share a family; best effort and
    bounded (one health lookup per configured agent, once per reassignment).
    Every other family gets concrete diagnostic reasons. Assignment admission
    separately requires terminal reasons, so cannot_take_task and available
    remain diagnostic values rather than grounds for a same-family exception.
    """

    owner_family = agent_family(owner)
    if owner_family is None or owner_family != agent_family(reviewer):
        return {}
    try:
        # Lock-free snapshot: the caller holds the task_state lock, and taking
        # runtime_admission (lower rank) here would violate the lock order.
        if state is None:
            state = load_snapshot(config)
    except Exception as exc:  # noqa: BLE001 - evidence is advisory, never blocks assignment
        error_class = type(exc).__name__
        print(
            f"review independence: review exception capacity evidence unavailable: "
            f"{error_class}: {exc}",
            file=sys.stderr,
        )
        return {
            family: f"evidence_unavailable:{error_class}"
            for family in sorted(set(AGENT_FAMILIES.values()) - {owner_family})
        }
    evidence: dict[str, str] = {}
    for agent_id in sorted(config.get("agents", {}) or {}):
        family = agent_family(agent_id)
        if family is None or family == owner_family:
            continue
        if evidence.get(family, "").startswith("available:"):
            continue
        try:
            reason = terminal_unavailability(config, state, agent_id)
            if not reason and not can_take_task(
                config, agent_id, task, state=state
            ):
                reason = "cannot_take_task"
        except Exception:  # noqa: BLE001
            reason = "health_unreadable"
        entry = f"{agent_id}:{reason}" if reason else f"available:{agent_id}"
        if not reason:
            evidence[family] = entry
        elif family in evidence:
            evidence[family] = f"{evidence[family]}; {entry}"[:300]
        else:
            evidence[family] = entry
    for family in set(AGENT_FAMILIES.values()) - {owner_family}:
        evidence.setdefault(family, "no_agent_configured")
    return evidence


_HEAD_SHA_RE = re.compile(r"^[0-9a-f]{40,64}$")
_MANUAL_EXCEPTION_AUTHORIZED_ACTORS = frozenset({"Human/Ops"})
_MANUAL_EXCEPTION_INVALIDATING_EVENTS = frozenset(
    {
        "reopen",
        "approve",
        "review_approved",
        "done",
        "supersede",
        "superseded",
        "cancel",
        "cancelled",
        "canceled",
        "blocker",
        "start",
    }
)


def _strict_positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _normalized_head_sha(value: Any) -> str:
    raw = str(value or "").strip().lower()
    return raw if _HEAD_SHA_RE.fullmatch(raw) else ""


def _normalized_pr_number(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    raw = str(value or "").strip().lstrip("#")
    return int(raw) if raw.isdigit() and int(raw) > 0 else None


def validate_manual_review_independence_exception(
    exception: Any,
    *,
    owner: object,
    reviewer: object,
) -> dict[str, Any] | None:
    """Validate and normalize an operator-supplied same-family exception record.

    Only caller-supplied exceptions carrying parseable stated evidence and
    non-empty per-family consideration entries qualify. Runtime-snapshot
    records do not qualify as manual exceptions.
    """

    owner_family = agent_family(owner)
    reviewer_family = agent_family(reviewer)
    if owner_family is None or reviewer_family is None or owner_family != reviewer_family:
        return None
    if not isinstance(exception, Mapping):
        return None
    if (
        str(exception.get("owner_family") or "").strip().casefold() != owner_family
        or str(exception.get("reviewer_family") or "").strip().casefold() != reviewer_family
        or str(exception.get("source") or "").strip().casefold() != "caller"
    ):
        return None
    stated_evidence = str(exception.get("stated_evidence") or "").strip()
    if not stated_evidence:
        return None
    stated_pairs: dict[str, str] = {}
    for part in stated_evidence.split(";"):
        family, sep, reason = part.partition("=")
        if sep and family.strip() and reason.strip():
            stated_pairs[family.strip().casefold()] = reason.strip()
    if not stated_pairs:
        return None
    raw_considered = exception.get("considered")
    if not isinstance(raw_considered, list) or not raw_considered:
        return None
    considered: list[dict[str, str]] = []
    for item in raw_considered:
        if not isinstance(item, Mapping):
            return None
        family = str(item.get("family") or "").strip().casefold()
        reason = str(item.get("reason") or "").strip()[:_REVIEW_EXCEPTION_REASON_LIMIT]
        if not family or not reason:
            return None
        considered.append({"family": family, "reason": reason})
    return {
        "owner_family": owner_family,
        "reviewer_family": reviewer_family,
        "considered": considered,
        "source": "caller",
        "stated_evidence": stated_evidence,
    }


def find_audited_manual_reviewer_recovery_exception(
    *,
    task: Mapping[str, Any],
    status: Mapping[str, Any],
    receipt: Mapping[str, Any],
    activity_events: Iterable[Mapping[str, Any]],
    owner: str,
    reviewer: str,
    canonicalize: Callable[[str], str],
    validate_reassignment_event: Callable[[Mapping[str, Any]], Any],
    validate_assign_event: Callable[[Mapping[str, Any]], bool],
    authorized_actors: frozenset[str] = _MANUAL_EXCEPTION_AUTHORIZED_ACTORS,
) -> dict[str, Any] | None:
    """Verify an unchanged-pair lost-lease reviewer continuation against audit.

    Fails closed unless the current review task, pending lost-lease receipt,
    current head, task generation, prior/current identities, and canonical
    activity audit all prove an unrevoked manual exception by an authorized
    actor for this exact owner/reviewer pair and head.
    """

    task_id = str(task.get("id") or "").strip()
    canonical_owner = canonicalize(owner)
    canonical_reviewer = canonicalize(reviewer)
    if (
        not task_id
        or not canonical_owner
        or not canonical_reviewer
        or canonical_owner.casefold() == canonical_reviewer.casefold()
    ):
        return None
    owner_family = agent_family(canonical_owner)
    if owner_family is None or owner_family != agent_family(canonical_reviewer):
        return None

    # Validate current task roles, review lifecycle, and absence of holds.
    if (
        canonicalize(str(task.get("owner") or "")).casefold() != canonical_owner.casefold()
        or canonicalize(str(task.get("reviewer") or "")).casefold() != canonical_reviewer.casefold()
        or str(task.get("status") or "").strip().lower() != "review"
        or task.get("review_decision_intent") not in (None, {}, [])
        or str(task.get("waiting_for") or "").strip()
    ):
        return None
    for blocker in status.get("blockers") or []:
        if not isinstance(blocker, Mapping):
            continue
        if str(blocker.get("task_id") or "").strip() != task_id:
            continue
        if str(blocker.get("status") or "").strip().lower() not in {"resolved", "done", "closed"}:
            return None

    # Validate pending lost-lease reviewer receipt, generation, and identities.
    if not isinstance(receipt, Mapping):
        return None
    receipt_id = str(receipt.get("receipt_id") or "").strip()
    if (
        not receipt_id
        or str(receipt.get("task_id") or "").strip() != task_id
        or str(receipt.get("status") or "").strip().lower() != "pending"
        or str(receipt.get("recovery_role") or "").strip().lower() != "reviewer"
        or str(receipt.get("reason_kind") or "").strip().lower() != "worker_process_missing"
    ):
        return None
    current_generation = _strict_positive_int(task.get("generation"))
    receipt_task_generation = _strict_positive_int(receipt.get("task_generation"))
    fence_generation = _strict_positive_int(receipt.get("fence_generation"))
    if (
        current_generation is None
        or receipt_task_generation is None
        or fence_generation is None
        or fence_generation != current_generation
        or fence_generation != receipt_task_generation + 1
    ):
        return None
    pointer = task.get("worker_recovery")
    if (
        not isinstance(pointer, Mapping)
        or str(pointer.get("receipt_id") or "").strip() != receipt_id
        or str(pointer.get("status") or "").strip().lower() != "pending"
        or _strict_positive_int(pointer.get("task_generation")) != receipt_task_generation
        or _strict_positive_int(pointer.get("fence_generation")) != fence_generation
        or pointer.get("replacement_generation") is not None
    ):
        return None

    previous = receipt.get("previous")
    worker = receipt.get("worker")
    if not isinstance(previous, Mapping) or not isinstance(worker, Mapping):
        return None
    if (
        _strict_positive_int(previous.get("task_generation")) != receipt_task_generation
        or str(previous.get("status") or "").strip().lower() != "review"
        or canonicalize(str(previous.get("owner") or "")).casefold() != canonical_owner.casefold()
        or canonicalize(str(previous.get("reviewer") or "")).casefold()
        != canonical_reviewer.casefold()
        or canonicalize(str(previous.get("agent") or "")).casefold()
        != canonical_reviewer.casefold()
        or canonicalize(str(worker.get("agent") or "")).casefold() != canonical_reviewer.casefold()
    ):
        return None
    worker_logical = str(worker.get("logical_agent_id") or "").strip()
    if worker_logical and canonicalize(worker_logical).casefold() != canonical_reviewer.casefold():
        return None

    # Validate current PR head against frozen receipt continuation source.
    delivery_binding = task.get("delivery_binding")
    continuation = previous.get("continuation")
    source = continuation.get("source") if isinstance(continuation, Mapping) else None
    if not isinstance(delivery_binding, Mapping) or not isinstance(source, Mapping):
        return None
    current_head = _normalized_head_sha(delivery_binding.get("head_sha"))
    receipt_head = _normalized_head_sha(source.get("head_sha"))
    if not current_head or not receipt_head or receipt_head != current_head:
        return None
    if delivery_binding.get("pr") is not None and source.get("pr") is not None:
        current_pr = _normalized_pr_number(delivery_binding.get("pr"))
        receipt_pr = _normalized_pr_number(source.get("pr"))
        if current_pr is None or receipt_pr is None or current_pr != receipt_pr:
            return None
    current_branch = str(delivery_binding.get("head_branch") or "").strip()
    receipt_branch = str(source.get("head_branch") or "").strip()
    if current_branch and receipt_branch and current_branch != receipt_branch:
        return None

    # Walk task-scoped governance events from newest to oldest.
    task_events = [
        event
        for event in activity_events
        if isinstance(event, Mapping) and str(event.get("task_id") or "").strip() == task_id
    ]
    if not task_events:
        return None

    target_generation = receipt_task_generation
    handoffs_after: list[Mapping[str, Any]] = []
    for idx in range(len(task_events) - 1, -1, -1):
        event = task_events[idx]
        event_type = str(event.get("type") or "").strip()
        if event_type in _MANUAL_EXCEPTION_INVALIDATING_EVENTS:
            return None
        if event_type == "handoff":
            handoffs_after.append(event)
            continue
        if event_type == "task_reassigned":
            if handoffs_after:
                return None
            validated = validate_reassignment_event(event)
            if validated is None:
                if not str(event.get("event_id") or "").strip() and (
                    "from_owner" in event or "to_owner" in event
                ):
                    continue
                return None
            if (
                validated.task_id != task_id
                or validated.generation != target_generation
                or canonicalize(validated.new_owner).casefold() != canonical_owner.casefold()
                or canonicalize(validated.new_reviewer).casefold() != canonical_reviewer.casefold()
            ):
                return None
            if validated.actor in authorized_actors:
                manual = validate_manual_review_independence_exception(
                    event.get("review_independence_exception"),
                    owner=canonical_owner,
                    reviewer=canonical_reviewer,
                )
                if manual is None:
                    return None
                for prior in reversed(task_events[:idx]):
                    if str(prior.get("type") or "").strip() != "handoff":
                        continue
                    prior_binding = prior.get("delivery_binding")
                    if isinstance(prior_binding, Mapping) and prior_binding.get("head_sha"):
                        prior_head = _normalized_head_sha(prior_binding.get("head_sha"))
                        if prior_head != current_head:
                            return None
                    break
                return {**manual, "preserved_from_event_id": validated.event_id}
            if validated.actor == "Orchestrator":
                if (
                    canonicalize(validated.old_owner).casefold() != canonical_owner.casefold()
                    or canonicalize(validated.old_reviewer).casefold()
                    != canonical_reviewer.casefold()
                ):
                    return None
                prior_receipt = event.get("worker_recovery_receipt")
                if not isinstance(prior_receipt, Mapping):
                    return None
                prior_fence_gen = _strict_positive_int(prior_receipt.get("fence_generation"))
                prior_task_gen = _strict_positive_int(prior_receipt.get("task_generation"))
                prior_prev = prior_receipt.get("previous")
                prior_cont = (
                    prior_prev.get("continuation") if isinstance(prior_prev, Mapping) else None
                )
                prior_source = (
                    prior_cont.get("source") if isinstance(prior_cont, Mapping) else None
                )
                prior_head = (
                    _normalized_head_sha(prior_source.get("head_sha"))
                    if isinstance(prior_source, Mapping)
                    else ""
                )
                if (
                    str(prior_receipt.get("task_id") or "").strip() != task_id
                    or str(prior_receipt.get("recovery_role") or "").strip().lower() != "reviewer"
                    or str(prior_receipt.get("reason_kind") or "").strip().lower()
                    != "worker_process_missing"
                    or prior_fence_gen is None
                    or prior_task_gen is None
                    or prior_fence_gen != validated.old_generation
                    or prior_fence_gen != prior_task_gen + 1
                    or prior_head != current_head
                    or validate_manual_review_independence_exception(
                        event.get("review_independence_exception"),
                        owner=canonical_owner,
                        reviewer=canonical_reviewer,
                    )
                    is None
                ):
                    return None
                target_generation = prior_task_gen
                continue
            return None
        if event_type == "assign":
            if target_generation != 1 or len(handoffs_after) > 1:
                return None
            if len(handoffs_after) == 1:
                handoff_binding = handoffs_after[0].get("delivery_binding")
                if (
                    not isinstance(handoff_binding, Mapping)
                    or _normalized_head_sha(handoff_binding.get("head_sha")) != current_head
                ):
                    return None
            if not validate_assign_event(event):
                return None
            if (
                str(event.get("agent") or "").strip() not in authorized_actors
                or str(event.get("old_owner") or "").strip()
                or str(event.get("old_reviewer") or "").strip()
                or canonicalize(str(event.get("new_owner") or "")).casefold()
                != canonical_owner.casefold()
                or canonicalize(str(event.get("new_reviewer") or "")).casefold()
                != canonical_reviewer.casefold()
            ):
                return None
            manual = validate_manual_review_independence_exception(
                event.get("review_independence_exception"),
                owner=canonical_owner,
                reviewer=canonical_reviewer,
            )
            if manual is None:
                return None
            return {
                **manual,
                "preserved_from_event_id": str(event.get("event_id") or "").strip(),
            }
    return None
