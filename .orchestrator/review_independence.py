"""Shared model-family records and snapshot-only review capacity diagnostics."""
from __future__ import annotations

import sys
from typing import Any, Callable, Mapping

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

