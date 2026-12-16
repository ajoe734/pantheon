"""Authoritative Pantheon task lifecycle.

Every canonical task-status writer must ask :func:`transition` for the target
state.  Callers may add command-specific authorization and evidence gates, but
they must not maintain another status ladder or assign a status directly.

Dispatch eligibility is deliberately kept as a pure query over the same state
vocabulary.  It does not mutate tasks and it is not a second lifecycle.
"""
from __future__ import annotations

import enum
import hashlib
import json
from datetime import datetime, timezone
from dataclasses import dataclass
from typing import Mapping


class TaskState(enum.Enum):
    TODO = "todo"
    IN_PROGRESS = "in_progress"
    REVIEW = "review"
    REVIEW_APPROVED = "review_approved"
    DONE = "done"
    BLOCKED = "blocked"


class TaskAction(enum.Enum):
    START = "start"
    PROGRESS = "progress"
    HANDOFF = "handoff"
    APPROVE = "approve"
    REOPEN = "reopen"
    RESUME_INTEGRATION = "resume_integration"
    # Restores the original reviewer/owner pair of an exact-head approval from
    # an audited assignment chain; the lifecycle state does not change.
    RESTORE_APPROVED_ASSIGNMENT = "restore_approved_assignment"
    DONE = "done"
    BLOCK = "block"
    SUPERSEDE = "supersede"
    RECONCILE_DONE = "reconcile_done"
    RECONCILE_COLLISION = "reconcile_collision"


class DispatchReason(enum.Enum):
    REVIEW_READY = 0
    OWNED_FINALIZE = 1
    OWNED_IN_PROGRESS = 2
    OWNED_READY = 3


class TransitionError(ValueError):
    """The requested action is not legal from the task's current state."""


_HEX = frozenset("0123456789abcdef")


def _is_hex(value: object, length: int) -> bool:
    text = str(value or "").strip().lower()
    return len(text) == length and set(text) <= _HEX


def delivery_contract_payload(task: Mapping[str, object]) -> dict[str, object]:
    """Return the immutable artifact contract frozen by a review handoff.

    Deliberately excludes ``generation``: it is an assignment epoch that
    advances on owner/reviewer reassignment, not a signal that the reviewed
    artifacts/acceptance changed, so it must not affect contract identity.
    """

    def normalized_list(value: object) -> list[str]:
        if not isinstance(value, list):
            return []
        return sorted({str(item).strip() for item in value if str(item).strip()})

    return {
        "task_id": str(task.get("id") or "").strip(),
        "repository_id": str(
            task.get("repository_id") or task.get("target_repo") or ""
        ).strip(),
        "artifacts": normalized_list(task.get("artifacts")),
        "required_artifacts": normalized_list(task.get("required_artifacts")),
        "acceptance": normalized_list(task.get("acceptance")),
    }


def _canonical_json_sha256(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    ).hexdigest()


def delivery_binding_is_current(task: Mapping[str, object]) -> bool:
    """Return whether a review task still has its handoff-bound delivery.

    GitHub proof remains an approval/closeout concern.  Dispatch only needs to
    reject a review row that has no immutable subject to inspect.
    """

    binding = task.get("delivery_binding")
    if not isinstance(binding, Mapping):
        return False
    kind = str(binding.get("kind") or "").strip()
    if kind == "pull_request":
        raw_pr = str(binding.get("pr") or "").strip().lstrip("#")
        manifest = binding.get("evidence_manifest")
        return (
            raw_pr.isdigit()
            and int(raw_pr) > 0
            and _is_hex(binding.get("head_sha"), 40)
            and bool(str(binding.get("head_branch") or "").strip())
            and bool(str(binding.get("base") or "").strip())
            and _is_hex(binding.get("base_sha"), 40)
            and str(binding.get("required_merge_method") or "").strip().upper()
            == "MERGE"
            and isinstance(manifest, Mapping)
            and bool(str(manifest.get("path") or "").strip())
            and _is_hex(manifest.get("blob_sha"), 40)
        )
    if kind == "artifact_contract":
        contract = delivery_contract_payload(task)
        return (
            str(binding.get("task_id") or "") == contract["task_id"]
            and _is_hex(binding.get("contract_sha256"), 64)
            and str(binding.get("contract_sha256")) == _canonical_json_sha256(contract)
        )
    return False


def delivery_binding_digest(task: Mapping[str, object]) -> str | None:
    """Return the immutable delivery identity used by dispatch keys."""

    if not delivery_binding_is_current(task):
        return None
    binding = task.get("delivery_binding")
    assert isinstance(binding, Mapping)
    return _canonical_json_sha256(dict(binding))


@dataclass(frozen=True)
class AssignmentTransition:
    old_owner: str
    old_reviewer: str
    new_owner: str
    new_reviewer: str
    actor: str
    reason: str


@dataclass(frozen=True)
class ValidatedAssignmentActivityEvent:
    """Normalized reassignment audit event accepted by the canonical contract."""

    event_id: str
    timestamp: str
    actor: str
    task_id: str
    old_owner: str
    new_owner: str
    old_reviewer: str
    new_reviewer: str
    old_generation: int | None
    generation: int | None
    message: str
    legacy_ungenerated: bool

    def as_dict(self) -> dict[str, object]:
        event: dict[str, object] = {
            "event_id": self.event_id,
            "ts": self.timestamp,
            "agent": self.actor,
            "type": "task_reassigned",
            "task_id": self.task_id,
            "old_owner": self.old_owner,
            "new_owner": self.new_owner,
            "old_reviewer": self.old_reviewer,
            "new_reviewer": self.new_reviewer,
            "message": self.message,
        }
        if self.old_generation is not None and self.generation is not None:
            event["old_generation"] = self.old_generation
            event["generation"] = self.generation
        return event


def assignment_transition(
    current_owner: object,
    current_reviewer: object,
    new_owner: object,
    new_reviewer: object,
    *,
    actor: object,
    reason: object,
    expected_owner: object | None = None,
    expected_reviewer: object | None = None,
) -> AssignmentTransition:
    """Validate the sole current-assignment transition.

    Catalog provenance is intentionally absent: it fixes the original packet,
    scope, and evidence, not the current runtime owner/reviewer.
    """

    old_owner = str(current_owner or "").strip()
    old_reviewer = str(current_reviewer or "").strip()
    target_owner = str(new_owner or "").strip()
    target_reviewer = str(new_reviewer or "").strip()
    transition_actor = str(actor or "").strip()
    transition_reason = str(reason or "").strip()
    if transition_actor not in {"Human/Ops", "Orchestrator"}:
        raise TransitionError("assignment actor is not authorized")
    if not target_owner or not target_reviewer:
        raise TransitionError("assignment owner and reviewer are required")
    if target_owner.casefold() == target_reviewer.casefold():
        raise TransitionError("assignment owner and reviewer must be independent")
    if not transition_reason:
        raise TransitionError("assignment reason is required")
    if expected_owner is not None and old_owner != str(expected_owner).strip():
        raise TransitionError("assignment owner compare-and-swap mismatch")
    if expected_reviewer is not None and old_reviewer != str(expected_reviewer).strip():
        raise TransitionError("assignment reviewer compare-and-swap mismatch")
    return AssignmentTransition(
        old_owner=old_owner,
        old_reviewer=old_reviewer,
        new_owner=target_owner,
        new_reviewer=target_reviewer,
        actor=transition_actor,
        reason=transition_reason,
    )


def _assignment_activity_event_digest(
    *,
    task_id: str,
    timestamp: str,
    old_owner: str,
    new_owner: str,
    old_reviewer: str,
    new_reviewer: str,
    old_generation: int | None,
    generation: int | None,
    message: str,
) -> str:
    generation_binding = ""
    if old_generation is not None and generation is not None:
        generation_binding = f"{old_generation}\0{generation}\0"
    payload = (
        f"{task_id}\0{timestamp}\0"
        f"{old_owner}\0{new_owner}\0"
        f"{old_reviewer}\0{new_reviewer}\0"
        f"{generation_binding}{message}"
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_assignment_activity_event(
    *,
    task_id: object,
    timestamp: object,
    assignment: AssignmentTransition,
    old_generation: object,
    new_generation: object,
) -> dict[str, object]:
    """Build the one canonical reassignment audit shape for both writers.

    Authorization differs between Human/Ops and the bounded Orchestrator
    reconciler, but neither should independently invent event fields or the
    generation-bound digest used by closeout/recovery readers.
    """

    normalized_task_id = str(task_id or "").strip()
    normalized_timestamp = str(timestamp or "").strip()
    normalized_message = assignment.reason
    if (
        assignment.actor not in {"Orchestrator", "Human/Ops"}
        or not assignment.new_owner
        or not assignment.new_reviewer
        or not normalized_message
    ):
        raise TransitionError("assignment event transition is invalid")
    if isinstance(old_generation, bool) or isinstance(new_generation, bool):
        raise TransitionError("assignment event generation is invalid")
    try:
        previous_generation = int(old_generation)
        current_generation = int(new_generation)
    except (TypeError, ValueError) as exc:
        raise TransitionError("assignment event generation is invalid") from exc
    if (
        not normalized_task_id
        or not normalized_timestamp
        or not normalized_message
        or previous_generation < 1
        or current_generation != previous_generation + 1
    ):
        raise TransitionError("assignment event is not generation-bound")
    digest = _assignment_activity_event_digest(
        task_id=normalized_task_id,
        timestamp=normalized_timestamp,
        old_owner=assignment.old_owner,
        new_owner=assignment.new_owner,
        old_reviewer=assignment.old_reviewer,
        new_reviewer=assignment.new_reviewer,
        old_generation=previous_generation,
        generation=current_generation,
        message=normalized_message,
    )
    prefix = (
        "supervisor-task-reassigned-"
        if assignment.actor == "Orchestrator"
        else "human-ops-task-reassigned-"
    )
    return {
        "event_id": prefix + digest,
        "ts": normalized_timestamp,
        "agent": assignment.actor,
        "type": "task_reassigned",
        "task_id": normalized_task_id,
        "old_owner": assignment.old_owner,
        "new_owner": assignment.new_owner,
        "old_reviewer": assignment.old_reviewer,
        "new_reviewer": assignment.new_reviewer,
        "old_generation": previous_generation,
        "generation": current_generation,
        "message": normalized_message,
    }


def validate_assignment_activity_event(
    event: Mapping[str, object],
) -> ValidatedAssignmentActivityEvent | None:
    """Return a normalized canonical reassignment event, or reject it.

    New Orchestrator and Human/Ops events are generation-bound and use their
    actor-specific canonical prefixes. Historical Orchestrator events without
    generation fields remain readable under both previously emitted
    supervisor prefixes; new writes never use that legacy form.
    """

    if str(event.get("type") or "") != "task_reassigned":
        return None
    actor = str(event.get("agent") or "")
    if actor not in {"Orchestrator", "Human/Ops"}:
        return None

    event_id = str(event.get("event_id") or "")
    timestamp = str(event.get("ts") or "")
    task_id = str(event.get("task_id") or "")
    old_owner = str(event.get("old_owner") or "")
    new_owner = str(event.get("new_owner") or "")
    old_reviewer = str(event.get("old_reviewer") or "")
    new_reviewer = str(event.get("new_reviewer") or "")
    message = str(event.get("message") or "")
    if not event_id or not timestamp or not task_id or not new_owner or not new_reviewer:
        return None
    if not message:
        return None

    raw_old_generation = event.get("old_generation")
    raw_generation = event.get("generation")
    legacy_ungenerated = raw_old_generation is None and raw_generation is None
    if legacy_ungenerated:
        if actor != "Orchestrator":
            return None
        previous_generation = None
        current_generation = None
    else:
        if (
            not isinstance(raw_old_generation, int)
            or isinstance(raw_old_generation, bool)
            or not isinstance(raw_generation, int)
            or isinstance(raw_generation, bool)
            or raw_old_generation < 1
            or raw_generation != raw_old_generation + 1
        ):
            return None
        previous_generation = raw_old_generation
        current_generation = raw_generation

    digest = _assignment_activity_event_digest(
        task_id=task_id,
        timestamp=timestamp,
        old_owner=old_owner,
        new_owner=new_owner,
        old_reviewer=old_reviewer,
        new_reviewer=new_reviewer,
        old_generation=previous_generation,
        generation=current_generation,
        message=message,
    )
    if actor == "Orchestrator":
        accepted_ids = {
            f"supervisor-task-reassigned-{digest}",
            f"supervisor-reassign-{digest}",
        }
    else:
        accepted_ids = {f"human-ops-task-reassigned-{digest}"}
    if event_id not in accepted_ids:
        return None

    return ValidatedAssignmentActivityEvent(
        event_id=event_id,
        timestamp=timestamp,
        actor=actor,
        task_id=task_id,
        old_owner=old_owner,
        new_owner=new_owner,
        old_reviewer=old_reviewer,
        new_reviewer=new_reviewer,
        old_generation=previous_generation,
        generation=current_generation,
        message=message,
        legacy_ungenerated=legacy_ungenerated,
    )


# A write, a new ruling or a consumed delivery supersedes an approval.
# Telemetry and instructions do not change the reviewed identity.
_SUPERSEDING_EVENTS = {
    "assign", "start", "progress", "handoff", "reopen", "review_rejected",
    "review_reopened", "changes_requested", "operator_accept", "done", "supersede",
}
_APPROVAL_FACTS = {
    "status", "owner", "reviewer", "generation", "target_repo", "branch",
    "delivery_binding", "review_binding", "github_review_bridge", "integration_receipt",
    "operator_acceptance", "review_file", "candidate_sha", "approved_head", "merge_sha",
}


def _restoration_observation_gaps(
    before: list[Mapping[str, object]], after: list[Mapping[str, object]]
) -> list[str]:
    """Name the post-approval observations whose own proof is missing.

    A lease observation must name the exact process generation of a run started
    before the approval and be followed by that run's release.  A plan revision
    must be the supervisor's, rewrite only ``next`` and match its digest.  A
    run started after the approval is a second writer.
    """

    def run_of(event: Mapping[str, object]) -> tuple[str, str]:
        return (
            str(event.get("worker_run_id") or "").strip(),
            str(event.get("process_generation") or "").strip(),
        )

    started = dict(
        run_of(e) for e in before
        if e.get("type") == "worker_started" and e.get("agent") == "Orchestrator"
    )
    released: set[str] = set()
    problems: list[str] = []
    for event in reversed(after):
        kind = str(event.get("type") or "")
        trusted = event.get("agent") == "Orchestrator"
        run, generation = run_of(event)
        refused = f"post-approval {kind} event by {event.get('agent')!r}"
        if kind == "worker_started":
            problems.append(refused)
        elif kind in {"worker_completed", "worker_superseded"}:
            if trusted and run and generation in {"", started.get(run)}:
                released.add(run)
        elif kind in {"worker_governance_lease_termination_deferred", "worker_governance_lease_preserved"}:
            if not (trusted and run and generation and generation == started.get(run)):
                problems.append(refused)
            elif run not in released:
                problems.append(f"release of the worker lease observed for run {run}")
        elif kind == "supervisor_plan_revised":
            changes = event.get("changes")
            payload = {key: value for key, value in event.items() if key != "event_id"}
            if (
                not trusted
                or not isinstance(changes, Mapping)
                or set(changes) != {"next"}
                or ("event_id" in event
                    and event["event_id"] != "ai-status-event-" + _canonical_json_sha256(payload))
            ):
                problems.append(refused)
    return problems


@dataclass(frozen=True)
class ApprovedAssignmentRestoration:
    """Provable original binding of an approval plus the hops that left it."""

    original_owner: str
    original_reviewer: str
    original_generation: int
    current_owner: str
    current_reviewer: str
    current_generation: int
    hop_event_ids: tuple[str, ...]
    approval_ts: str
    approval_actor: str

    def evidence(self) -> dict[str, object]:
        return {
            "approval_ts": self.approval_ts,
            "approval_actor": self.approval_actor,
            "original_owner": self.original_owner,
            "original_reviewer": self.original_reviewer,
            "original_generation": self.original_generation,
            "hop_event_ids": list(self.hop_event_ids),
        }


def _restoration_ts(value: object) -> "datetime | None":
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def plan_approved_assignment_restoration(
    task_id: object,
    events: object,
    *,
    current_owner: object,
    current_reviewer: object,
    current_generation: object,
    handoffs: object = (),
) -> ApprovedAssignmentRestoration:
    """Prove the owner/reviewer pair an approval was granted under.

    ``events`` is the ordered audit history of one task.  Nothing here consults
    the current names as evidence: the original pair is read from the first
    canonical reassignment that left the approval, then corroborated by the
    assignment that preceded the approval and by the original finalize
    handoff.  Every gap is collected so a refusal lists all missing evidence.
    The function is pure: it never mutates its inputs.
    """

    tid = str(task_id or "").strip()
    owner_now = str(current_owner or "").strip()
    reviewer_now = str(current_reviewer or "").strip()
    problems: list[str] = []
    if isinstance(current_generation, bool) or not isinstance(current_generation, int) or current_generation < 1:
        raise TransitionError("approved assignment restoration: current generation is invalid")
    rows = [e for e in (events or []) if isinstance(e, Mapping) and str(e.get("task_id") or "").strip() == tid]
    approval_index = max(
        (i for i, e in enumerate(rows) if e.get("type") == "review_approved"),
        default=None,
    )
    if approval_index is None:
        raise TransitionError(
            "approved assignment restoration refused; missing: independent review_approved audit event"
        )
    approval = rows[approval_index]
    approval_actor = str(approval.get("agent") or "").strip()
    approval_ts = str(approval.get("ts") or "").strip()
    if not approval_actor or not approval_ts:
        problems.append("approval event actor/timestamp")

    before = rows[:approval_index]
    after = rows[approval_index + 1 :]

    hops: list[ValidatedAssignmentActivityEvent] = []
    problems.extend(_restoration_observation_gaps(before, after))
    for event in after:
        kind = str(event.get("type") or "")
        if kind != "task_reassigned":
            changes = event.get("changes")
            if kind in _SUPERSEDING_EVENTS or (
                isinstance(changes, Mapping) and not _APPROVAL_FACTS.isdisjoint(changes)
            ):
                problems.append(f"post-approval {kind} event by {event.get('agent')!r}")
            continue
        validated = validate_assignment_activity_event(event)
        if validated is None:
            # Narrative lines use from_owner/to_owner; a digest-bearing shape
            # that fails validation is a tampered or foreign hop.
            if "new_owner" in event or "new_reviewer" in event or "old_owner" in event:
                problems.append("non-canonical task_reassigned event in the chain")
            continue
        if validated.legacy_ungenerated:
            problems.append("legacy ungenerated reassignment in the chain")
            continue
        hops.append(validated)
    if not hops:
        problems.append("no canonical reassignment after the approval")

    original_owner = original_reviewer = ""
    original_generation = 0
    if hops:
        first = hops[0]
        original_owner, original_reviewer = first.old_owner, first.old_reviewer
        original_generation = int(first.old_generation or 0)
        if original_reviewer.casefold() != approval_actor.casefold():
            problems.append("first reassignment does not leave the approving reviewer")
        if not original_owner or original_owner.casefold() == original_reviewer.casefold():
            problems.append("original owner/reviewer are not independent")
        cursor = (first.old_owner, first.old_reviewer, first.old_generation)
        approval_dt = _restoration_ts(approval_ts)
        first_dt = _restoration_ts(first.timestamp)
        if approval_dt is None or first_dt is None or first_dt < approval_dt:
            problems.append("first reassignment is not after the approval")
        last_ts = None
        for hop in hops:
            if (hop.old_owner, hop.old_reviewer, hop.old_generation) != cursor:
                problems.append("reassignment chain has a gap or fork")
                break
            if hop.task_id != tid:
                problems.append("reassignment chain names another task")
                break
            if last_ts is not None and (_restoration_ts(hop.timestamp) is None or _restoration_ts(hop.timestamp) <= _restoration_ts(last_ts)):
                problems.append("reassignment chain ordering is ambiguous")
                break
            last_ts = hop.timestamp
            cursor = (hop.new_owner, hop.new_reviewer, hop.generation)
        else:
            if (
                cursor[0].casefold() != owner_now.casefold()
                or cursor[1].casefold() != reviewer_now.casefold()
                or cursor[2] != current_generation
            ):
                problems.append("chain end does not explain the canonical owner/reviewer/generation")
        if (
            owner_now.casefold() == original_owner.casefold()
            and reviewer_now.casefold() == original_reviewer.casefold()
        ):
            problems.append("assignment already equals the approved pair")

        # The assignment that preceded the approval must name the same pair.
        prior = None
        for event in before:
            kind = str(event.get("type") or "")
            if kind == "task_reassigned":
                v = validate_assignment_activity_event(event)
                if v is not None:
                    prior = (v.new_owner, v.new_reviewer)
            elif kind == "assign" and event.get("new_owner") and event.get("new_reviewer"):
                prior = (str(event["new_owner"]), str(event["new_reviewer"]))
        if prior is None:
            problems.append("assignment event preceding the approval")
        elif (prior[0].casefold(), prior[1].casefold()) != (
            original_owner.casefold(), original_reviewer.casefold()
        ):
            problems.append("pre-approval assignment differs from the pair left by the first hop")

        # The finalize handoff is written by the approval itself, so it can be
        # neither older than the approval nor newer than the first hop that
        # superseded it; an earlier completed reopen handoff cannot stand in.
        original_handoff = any(
            isinstance(h, Mapping)
            and str(h.get("task_id") or "") == tid
            and str(h.get("to") or "").casefold() == original_owner.casefold()
            and str(h.get("from") or "").casefold() == approval_actor.casefold()
            and str(h.get("status") or "") == "done"
            and _restoration_ts(h.get("created_at")) is not None
            and _restoration_ts(approval_ts) is not None
            and _restoration_ts(approval_ts)
            <= _restoration_ts(h.get("created_at"))
            <= _restoration_ts(first.timestamp)
            for h in (handoffs or ())
        )
        if not original_handoff:
            problems.append("completed original finalize handoff")

    if problems:
        raise TransitionError(
            "approved assignment restoration refused; missing or inconsistent: "
            + "; ".join(dict.fromkeys(problems))
        )
    return ApprovedAssignmentRestoration(
        original_owner=original_owner,
        original_reviewer=original_reviewer,
        original_generation=original_generation,
        current_owner=owner_now,
        current_reviewer=reviewer_now,
        current_generation=current_generation,
        hop_event_ids=tuple(h.event_id for h in hops),
        approval_ts=approval_ts,
        approval_actor=approval_actor,
    )


# The one lifecycle table used by canonical commands.  Self-transitions are
# present only for commands that update progress without changing lifecycle.
_COMMAND_TRANSITIONS: dict[tuple[TaskState, TaskAction], TaskState] = {
    (TaskState.TODO, TaskAction.START): TaskState.IN_PROGRESS,
    (TaskState.IN_PROGRESS, TaskAction.PROGRESS): TaskState.IN_PROGRESS,
    (TaskState.IN_PROGRESS, TaskAction.HANDOFF): TaskState.REVIEW,
    (TaskState.REVIEW, TaskAction.APPROVE): TaskState.REVIEW_APPROVED,
    (TaskState.REVIEW, TaskAction.REOPEN): TaskState.IN_PROGRESS,
    (TaskState.REVIEW_APPROVED, TaskAction.REOPEN): TaskState.IN_PROGRESS,
    (TaskState.BLOCKED, TaskAction.REOPEN): TaskState.IN_PROGRESS,
    # Historical facts never constitute completion of a reused active scope.
    (TaskState.BLOCKED, TaskAction.RECONCILE_COLLISION): TaskState.BLOCKED,
    # A reviewed PR can be blocked by the integration environment itself
    # (for example, a read-only worker mount that cannot take the serialized
    # integrator lock). This deliberately does not reopen implementation: it
    # restores the prior reviewed state only through the Human/Ops command
    # which proves the exact delivery and review bindings still agree.
    (TaskState.BLOCKED, TaskAction.RESUME_INTEGRATION): TaskState.REVIEW_APPROVED,
    (TaskState.REVIEW_APPROVED, TaskAction.DONE): TaskState.DONE,
    (TaskState.REVIEW_APPROVED, TaskAction.RESTORE_APPROVED_ASSIGNMENT): TaskState.REVIEW_APPROVED,
}

for _state in (
    TaskState.TODO,
    TaskState.IN_PROGRESS,
    TaskState.REVIEW,
    TaskState.REVIEW_APPROVED,
    TaskState.BLOCKED,
):
    _COMMAND_TRANSITIONS[(_state, TaskAction.BLOCK)] = TaskState.BLOCKED

for _state in (
    TaskState.TODO,
    TaskState.IN_PROGRESS,
    TaskState.REVIEW,
    TaskState.REVIEW_APPROVED,
    TaskState.BLOCKED,
):
    _COMMAND_TRANSITIONS[(_state, TaskAction.SUPERSEDE)] = TaskState.DONE
    _COMMAND_TRANSITIONS[(_state, TaskAction.RECONCILE_DONE)] = TaskState.DONE


def coerce_state(status: object) -> TaskState | None:
    """Best-effort map a raw status string to a :class:`TaskState`."""

    try:
        return TaskState(str(status or "").strip().lower())
    except ValueError:
        return None


def coerce_action(action: object) -> TaskAction | None:
    """Best-effort map a raw action string to a :class:`TaskAction`."""

    try:
        return TaskAction(str(action or "").strip().lower())
    except ValueError:
        return None


def transition(status: object, action: object) -> TaskState:
    """Return the sole legal target for ``status --action-->``.

    Unknown states/actions and illegal pairs fail closed with one stable error
    type so CLI, event projection, and scheduler adapters do not grow their own
    transition tables.
    """

    current = coerce_state(status)
    requested = coerce_action(action)
    if current is None:
        raise TransitionError(f"unknown task state {status!r}")
    if requested is None:
        raise TransitionError(f"unknown task action {action!r}")
    target = _COMMAND_TRANSITIONS.get((current, requested))
    if target is None:
        raise TransitionError(
            f"illegal task transition: {current.value} --{requested.value}-->"
        )
    return target


# Append-only projection events used these verbs before command names became
# authoritative.  This is a read/replay compatibility view generated from the
# same lifecycle authority, not a fallback validator used by canonical writes.
TRANSITIONS: dict[tuple[TaskState, str], TaskState] = {
    (TaskState.TODO, "dispatch"): transition(TaskState.TODO.value, TaskAction.START.value),
    (TaskState.IN_PROGRESS, "submit"): transition(TaskState.IN_PROGRESS.value, TaskAction.HANDOFF.value),
    (TaskState.REVIEW, "approve"): transition(TaskState.REVIEW.value, TaskAction.APPROVE.value),
    (TaskState.REVIEW, "reject"): transition(TaskState.REVIEW.value, TaskAction.REOPEN.value),
    (TaskState.REVIEW_APPROVED, "finalize"): transition(TaskState.REVIEW_APPROVED.value, TaskAction.DONE.value),
    (TaskState.IN_PROGRESS, "block"): transition(TaskState.IN_PROGRESS.value, TaskAction.BLOCK.value),
    # Historical projections represented unblock as blocked -> todo.  Runtime
    # canonical reopen now resumes in_progress and never consults this adapter.
    (TaskState.BLOCKED, "unblock"): TaskState.TODO,
}


def dispatch_reason(
    status: object,
    *,
    is_owner: bool,
    is_reviewer: bool,
    deps_satisfied: bool,
) -> DispatchReason | None:
    """Return why this task is dispatchable to the supplied actor, if at all."""

    current = coerce_state(status)
    if current is TaskState.REVIEW and is_reviewer:
        return DispatchReason.REVIEW_READY
    if current is TaskState.REVIEW_APPROVED and is_owner:
        return DispatchReason.OWNED_FINALIZE
    if current is TaskState.IN_PROGRESS and is_owner and deps_satisfied:
        return DispatchReason.OWNED_IN_PROGRESS
    if current is TaskState.TODO and is_owner and deps_satisfied:
        return DispatchReason.OWNED_READY
    return None
