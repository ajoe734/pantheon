#!/usr/bin/env python3
"""Canonical review-before-merge gate for Pantheon task PRs.

Every task PR helper (`task_finalize.sh`, `safe_pr.sh`, `auto_integrator.py`)
asks this module one question before it hands merge authority to GitHub:

    may `task/<TASK-ID>` merge into the delivery branch right now?

The answer is derived from canonical task state only -- the task row in
`ai-status.json` under the bound status root plus an immutable acceptance
record in the activity audit. Normally that is a `review_approved` record
from the assigned independent reviewer. The only distinct path is an explicit,
exact-head `operator_accepted` record created by the local Human/Ops command:
it has its own immutable operator proof and is never relabeled as reviewer
evidence. Nothing in the PR itself, no label, and no helper flag can open the
gate.

Failure modes fail closed.  A missing task row, an unreadable status root, an
ambiguous PR selection, an unknown head, an unparseable timestamp, a reviewer
identity that does not match the canonical row, an invalid operator proof, or
a head that moved after acceptance all resolve to "do not merge, do not enable
auto-merge".

Two policies exist:

``review_before_merge``
    The default and the only policy available to a task whose canonical
    contract assigns an independent reviewer.  Merge authority is withheld
    until the exact assigned reviewer has approved the exact PR head.

``merge_then_review``
    Preserved for the pre-existing integration paths that are explicitly
    declared as merge-then-review *and* whose canonical contract permits it
    (no independent reviewer is required for the task).  A declaration alone
    never downgrades a task that requires independent review.

The 2026-07-26 premature merges of PRs #4212, #4213 and #4214 are the
regression this module exists to prevent: three task PRs were opened with
`gh pr merge --auto --merge` and landed in `dev` one to two minutes later,
before any reviewer had looked at them.  #4212 was independently rejected
eight minutes *after* it was already merged.

Seven further live regressions from the same evening extend the contract:

* #4217 landed by a plain `gh pr merge` with `autoMergeRequest=null`; the
  gate therefore cannot be an auto-merge-only guard.
* #4222 enabled auto-merge and completed 67 seconds later; the reviewer's
  rejection arrived twenty minutes after the merge.
* #4225 first attempted a premature auto-merge enable, then landed as a
  direct merge by the owner's own GitHub credential while Human/Ops had
  posted exact-head do-not-merge notes.
* #4226 was the third unreviewed merge on that one task branch.
* #4227 shows why an auto-merge *request* is the hazard rather than the
  merge call: auto-merge was enabled at 23:10:54Z, the head then moved at
  23:13:21Z, and GitHub merged the newer, never-reviewed head at 23:14:41Z.
  Its payload was docs-only, which does not waive review-before-merge.
* #4230 merged with every required check green and `reviewDecision` empty:
  green CI is not canonical reviewer approval.

Nothing on the PR side unlocks the gate: a GitHub approving review, the
identity that pressed merge or enabled auto-merge, green CI, and any risk
or payload claim recorded on the task row are all ignored.  Every Pantheon
agent pushes through one GitHub account, so GitHub-side identity cannot
distinguish an owner from a reviewer at all.

An approval is structurally bound to what it approved.  `scripts/ai_status.py`
records the reviewed PR number, head sha, head branch and expected base inside
the immutable `review_approved` audit event, and this module compares those
exact identities against the PR standing now.  A timestamp comparison alone was
not enough: approving head `bbbb...` and then replacing the PR head with an
*older* commit `cccc...` -- committed before the approval, so "not newer than
the approval" still held -- opened the gate for a head no reviewer ever saw.
An acceptance that carries no binding is unusable, not permissive.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import quote


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".orchestrator"))

import common as orchestrator_common  # noqa: E402

STATUS_ROOT_ENV = "PANTHEON_STATUS_ROOT"
DEFAULT_DEV_BRANCH = "dev"
DEFAULT_TASK_PREFIX = "task/"

POLICY_REVIEW_BEFORE_MERGE = "review_before_merge"
POLICY_MERGE_THEN_REVIEW = "merge_then_review"

#: Canonical statuses in which an approval record can be binding.
APPROVED_STATUSES = {"review_approved", "done"}
#: Events that revoke a previously recorded approval.  `reopen` is the
#: canonical rejection path, `blocker` re-opens the delivery question, and
#: `assign` rebinds owner/reviewer identity after the fact.
REVOCATION_EVENT_TYPES = {"reopen", "blocker", "assign"}
APPROVAL_EVENT_TYPE = "review_approved"
OPERATOR_ACCEPTANCE_EVENT_TYPE = "operator_accepted"
APPROVAL_KIND_REVIEWER = "independent_review"
APPROVAL_KIND_OPERATOR = "operator_exact_head"
OPERATOR_ACCEPTANCE_KEY = "operator_acceptance"
OPERATOR_ACCEPTANCE_DECISION = "operator-accept"
OPERATOR_ACCEPTANCE_PROOF_PREFIX = "refs/tags/pantheon-review/operator-accept/"
INTEGRATION_RESUME_EVENT_TYPE = "integration_resumed"
#: A `note` is normally commentary, but PRs #4225 and #4222 were merged while
#: exact-head "do not merge" / "changes required" notes stood in the audit.
#: Only explicit merge/review instructions revoke approval. Generic diagnostic
#: words (rejected/revert) are not decisions: e.g. an owner closeout command
#: rejected by a metadata gate must not silently revoke the review. Formal
#: rejection remains the typed `reopen` transition.
REVOCATION_NOTE_TYPES = {"note"}
REVOCATION_NOTE_MARKERS = (
    "do not merge",
    "do-not-merge",
    "changes required",
    "changes-required",
    "changes requested",
)

#: Claims an owner may record on a task row that describe how risky or how
#: small a delivery is.  They are read only so the gate can say out loud that
#: it ignored them; none of them waives independent review.
WAIVER_CLAIM_KEYS = (
    "risk",
    "risk_level",
    "payload",
    "payload_class",
    "low_risk",
    "docs_only",
    "evidence_only",
    "review_waived",
    "skip_review",
    "no_review_required",
)

ACTIVITY_LOG_NAME = "ai-activity-log.jsonl"
ACTIVITY_ARCHIVE_SUBDIR = Path("archive") / "logs"
ACTIVITY_LEGACY_ARCHIVE_SUBDIR = Path(".orchestrator") / "logs" / "activity-log-archive"

OID_RE = re.compile(r"^[0-9a-f]{40}$")
REPOSITORY_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
#: Key carrying the reviewed PR identity on a `review_approved` audit event and
#: on the canonical task row.  `scripts/ai_status.py::command_approve` writes
#: it; nothing else may.
APPROVAL_BINDING_KEY = "review_binding"
#: Approval events are recorded by the same wrapper that stamps the task row,
#: so a small amount of clock skew between the two is tolerable; anything
#: beyond this is treated as a non-credible timestamp.
CLOCK_SKEW_SECONDS = 120


class TaskReviewGateError(RuntimeError):
    """Raised only for caller mistakes; policy problems become decisions."""


# --------------------------------------------------------------------------
# canonical identity helpers
# --------------------------------------------------------------------------


def normalize_agent(value: Any) -> str:
    """Case-fold an agent name for identity comparison without renaming it."""

    return str(value or "").strip().casefold()


def normalize_status(value: Any) -> str:
    return str(value or "").strip().lower()


def parse_timestamp(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def resolve_status_root(explicit: Path | str | None = None) -> Path:
    if explicit is not None:
        return Path(explicit)
    raw = str(os.environ.get(STATUS_ROOT_ENV) or "").strip()
    if raw:
        return Path(raw)
    return ROOT


# --------------------------------------------------------------------------
# canonical task contract
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskContract:
    """The merge-relevant slice of one canonical task row."""

    task_id: str
    source: str  # active | archive | missing | unreadable
    owner: str = ""
    reviewer: str = ""
    status: str = ""
    policy: str = POLICY_REVIEW_BEFORE_MERGE
    declared_policy: str = ""
    declaration_honored: bool = False
    declaration_detail: str = ""
    declared_head_sha: str = ""
    declared_head_branch: str = ""
    ignored_waiver_claims: tuple[str, ...] = ()

    @property
    def requires_independent_review(self) -> bool:
        reviewer = normalize_agent(self.reviewer)
        return bool(reviewer) and reviewer != normalize_agent(self.owner)

    @property
    def gated(self) -> bool:
        return self.policy == POLICY_REVIEW_BEFORE_MERGE

    def as_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "source": self.source,
            "owner": self.owner,
            "reviewer": self.reviewer,
            "status": self.status,
            "policy": self.policy,
            "declared_policy": self.declared_policy,
            "declaration_honored": self.declaration_honored,
            "declaration_detail": self.declaration_detail,
            "declared_head_sha": self.declared_head_sha,
            "declared_head_branch": self.declared_head_branch,
            "requires_independent_review": self.requires_independent_review,
            "ignored_waiver_claims": list(self.ignored_waiver_claims),
        }


def _declared_policy(task: Mapping[str, Any]) -> str:
    """Read an explicit merge policy declaration from the canonical row."""

    for key in ("merge_policy", "review_merge_policy", "integration_policy"):
        raw = task.get(key)
        if raw is None:
            continue
        text = str(raw).strip().lower().replace("-", "_")
        if text:
            return text
    return ""


def _ignored_waiver_claims(task: Mapping[str, Any]) -> tuple[str, ...]:
    """List risk/payload claims on the row so the gate can say it ignored them.

    PR #4227 was defended after the fact as "docs/evidence only, live swap
    still blocked".  That may all be true and it still does not waive
    review-before-merge, so these keys are surfaced as diagnostics and are
    never consulted when resolving the policy.
    """

    found: list[str] = []
    for key in WAIVER_CLAIM_KEYS:
        if key not in task:
            continue
        value = task.get(key)
        if value is None or value is False or str(value).strip() == "":
            continue
        found.append(f"{key}={value}")
    return tuple(found)


def _declared_delivery_binding(task: Mapping[str, Any]) -> tuple[str, str]:
    """Resolve the canonical exact-head contract in authority order.

    ``delivery_binding`` is frozen by ``ai_status.py handoff`` and validated
    again when the reviewer approves it.  ``review_binding`` is the resulting
    task-row proof.  The older ``github`` field is only packet provenance and
    may still identify a superseded PR, so it is a compatibility fallback for
    tasks that predate frozen delivery bindings.

    A malformed or artifact-only delivery binding must fail closed instead of
    silently falling through to legacy GitHub metadata.
    """

    delivery = task.get("delivery_binding")
    if isinstance(delivery, Mapping):
        kind = str(delivery.get("kind") or "").strip()
        if kind != "pull_request":
            return f"invalid-delivery-binding:{kind or 'missing-kind'}", ""
        head_sha = str(delivery.get("head_sha") or "").strip().lower()
        head_branch = str(delivery.get("head_branch") or "").strip()
        return head_sha or "invalid-delivery-binding:missing-head", head_branch

    review = task.get("review_binding")
    if isinstance(review, Mapping):
        head_sha = str(review.get("head_sha") or "").strip().lower()
        head_branch = str(review.get("head_branch") or "").strip()
        return head_sha or "invalid-review-binding:missing-head", head_branch

    legacy = task.get("github")
    if not isinstance(legacy, Mapping):
        return "", ""
    head_sha = str(legacy.get("head_sha") or "").strip().lower()
    head_branch = str(legacy.get("head_branch") or "").strip()
    return head_sha, head_branch


def contract_from_task_row(
    task: Mapping[str, Any],
    *,
    source: str = "active",
) -> TaskContract:
    """Resolve the merge policy that the canonical contract permits."""

    task_id = str(task.get("id") or "").strip()
    owner = str(task.get("owner") or "").strip()
    reviewer = str(task.get("reviewer") or "").strip()
    status = normalize_status(task.get("status"))
    declared = _declared_policy(task)
    head_sha, head_branch = _declared_delivery_binding(task)
    waiver_claims = _ignored_waiver_claims(task)

    policy = POLICY_REVIEW_BEFORE_MERGE
    honored = False
    detail = ""
    independent = bool(normalize_agent(reviewer)) and normalize_agent(reviewer) != normalize_agent(owner)

    if declared == POLICY_MERGE_THEN_REVIEW:
        if independent:
            detail = (
                f"task {task_id or '?'} declares merge_then_review but its canonical "
                f"contract assigns independent reviewer {reviewer!r} against owner "
                f"{owner!r}; the declaration is not honored"
            )
        else:
            policy = POLICY_MERGE_THEN_REVIEW
            honored = True
            detail = (
                f"task {task_id or '?'} declares merge_then_review and its canonical "
                "contract requires no independent review"
            )
    elif declared and declared != POLICY_REVIEW_BEFORE_MERGE:
        detail = f"unknown declared merge policy {declared!r}; defaulting to review_before_merge"

    if waiver_claims and policy == POLICY_REVIEW_BEFORE_MERGE:
        claims = ", ".join(waiver_claims)
        note = f"ignored risk/payload claims on {task_id or '?'}: {claims}"
        detail = f"{detail}; {note}" if detail else note

    return TaskContract(
        task_id=task_id,
        source=source,
        owner=owner,
        reviewer=reviewer,
        status=status,
        policy=policy,
        declared_policy=declared,
        declaration_honored=honored,
        declaration_detail=detail,
        declared_head_sha=head_sha,
        declared_head_branch=head_branch,
        ignored_waiver_claims=waiver_claims,
    )


def _load_json(path: Path) -> Any:
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return None
    return json.loads(text)


def canonical_archive_task_path(root: Path, task_id: str) -> Path:
    """Match ``task_archive.archive_task_path`` without importing its runtime.

    The archive writer preserves task-id case and percent-escapes every
    character except ``-_.``.  The merge gate is intentionally self-contained,
    but its lookup must use that exact filename contract.
    """

    slug = quote(task_id, safe="-_.")
    return root / "ai-task-archive" / "tasks" / f"{slug}.json"


def load_task_contract(
    task_id: str,
    *,
    status_root: Path | str | None = None,
    state: Mapping[str, Any] | None = None,
) -> TaskContract:
    """Read one task row from canonical state, failing closed when absent."""

    task_id = str(task_id or "").strip()
    if not task_id:
        raise TaskReviewGateError("task id is required")
    root = resolve_status_root(status_root)

    if state is None:
        status_file = root / "ai-status.json"
        try:
            state = _load_json(status_file)
        except (OSError, json.JSONDecodeError):
            return TaskContract(task_id=task_id, source="unreadable")
    if not isinstance(state, Mapping):
        return TaskContract(task_id=task_id, source="unreadable")

    tasks = state.get("tasks")
    if isinstance(tasks, list):
        for raw in tasks:
            if isinstance(raw, Mapping) and str(raw.get("id") or "").strip() == task_id:
                return contract_from_task_row(raw, source="active")

    archive = canonical_archive_task_path(root, task_id)
    if archive.is_file():
        try:
            record = _load_json(archive)
        except (OSError, json.JSONDecodeError):
            return TaskContract(task_id=task_id, source="unreadable")
        if isinstance(record, Mapping):
            archived = record.get("task")
            if isinstance(archived, Mapping):
                return contract_from_task_row(archived, source="archive")

    return TaskContract(task_id=task_id, source="missing")


# --------------------------------------------------------------------------
# canonical approval record
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ApprovalRecord:
    """The last exact-head acceptance audit event and any later revocation."""

    task_id: str
    authority: str = APPROVAL_KIND_REVIEWER
    reviewer: str = ""
    approved_at: datetime | None = None
    approved_at_text: str = ""
    message: str = ""
    revoked_by: str = ""
    revoked_at_text: str = ""
    revocation_type: str = ""
    non_resumable_revocation: bool = False
    scan_error: str = ""
    approved_pr_number: int | None = None
    approved_head_sha: str = ""
    approved_head_branch: str = ""
    approved_base_branch: str = ""
    binding_error: str = ""

    @property
    def present(self) -> bool:
        return self.approved_at is not None

    @property
    def revoked(self) -> bool:
        return bool(self.revocation_type)

    @property
    def is_operator_acceptance(self) -> bool:
        """True only for the separately-audited Human/Ops acceptance path."""

        return self.authority == APPROVAL_KIND_OPERATOR

    @property
    def binding_present(self) -> bool:
        """True only when the approval names the PR, head, and base it covers.

        A free-text approval message is not a binding: the reviewer may have
        typed the head into it, but nothing compares it and nothing stops the
        head from being replaced afterwards.
        """

        return bool(
            self.approved_pr_number is not None
            and self.approved_head_sha
            and self.approved_base_branch
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "authority": self.authority,
            "reviewer": self.reviewer,
            "approved_at": self.approved_at_text,
            "revoked_by": self.revoked_by,
            "revoked_at": self.revoked_at_text,
            "revocation_type": self.revocation_type,
            "scan_error": self.scan_error,
            "approved_pr_number": self.approved_pr_number,
            "approved_head_sha": self.approved_head_sha,
            "approved_head_branch": self.approved_head_branch,
            "approved_base_branch": self.approved_base_branch,
            "binding_present": self.binding_present,
            "binding_error": self.binding_error,
        }


def normalize_pr_number(value: Any) -> int | None:
    """Read a PR number from canonical evidence or a GitHub payload."""

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    text = str(value or "").strip().lstrip("#")
    if not text.isdigit():
        return None
    number = int(text)
    return number if number > 0 else None


def parse_approval_binding(event: Mapping[str, Any]) -> tuple[dict[str, Any], str]:
    """Extract the reviewed PR identity recorded on an approval event.

    Returns ``({}, "")`` for a legacy approval that carries no binding at all,
    and ``({}, "<problem>")`` when a binding is present but unusable.  Both
    resolve to "do not merge"; they are distinguished so the operator is told
    whether to re-approve or to repair a corrupted audit line.
    """

    raw = event.get(APPROVAL_BINDING_KEY)
    if raw is None:
        return {}, ""
    if not isinstance(raw, Mapping):
        return {}, f"{APPROVAL_BINDING_KEY} is not an object"

    head_sha = str(raw.get("head_sha") or "").strip().lower()
    if not head_sha:
        return {}, f"{APPROVAL_BINDING_KEY} carries no head_sha"
    if not OID_RE.match(head_sha):
        return {}, f"{APPROVAL_BINDING_KEY}.head_sha {head_sha!r} is not a 40-hex oid"

    pr_number = normalize_pr_number(raw.get("pr"))
    if pr_number is None:
        return {}, f"{APPROVAL_BINDING_KEY} carries no usable pr number"

    base_branch = str(raw.get("base") or "").strip()
    if not base_branch:
        return {}, f"{APPROVAL_BINDING_KEY} carries no expected base branch"

    return (
        {
            "pr": pr_number,
            "head_sha": head_sha,
            "head_branch": str(raw.get("head_branch") or "").strip(),
            "base": base_branch,
        },
        "",
    )


def validate_operator_acceptance_event(
    event: Mapping[str, Any],
    binding: Mapping[str, Any],
) -> str:
    """Validate the local shape of a distinct Human/Ops acceptance event.

    The status command already validates and publishes this evidence before
    writing the audit event. The merge gate repeats the structural checks so an
    arbitrary `operator_accepted` log line cannot stand in for independent
    review. This remains separate from reviewer evidence: its result is
    reported as operator acceptance, never as a reviewer approval.
    """

    if str(event.get("agent") or "").strip() != "Human/Ops":
        return "operator_accepted event was not recorded by Human/Ops"
    evidence = event.get(OPERATOR_ACCEPTANCE_KEY)
    if not isinstance(evidence, Mapping):
        return "operator_accepted event carries no operator_acceptance object"

    repository = str(evidence.get("repository") or "").strip()
    if not REPOSITORY_RE.fullmatch(repository):
        return "operator acceptance carries an invalid repository"
    if str(evidence.get("decision") or "").strip() != OPERATOR_ACCEPTANCE_DECISION:
        return "operator acceptance carries an invalid decision"
    if str(evidence.get("actor") or "").strip() != "Human/Ops":
        return "operator acceptance actor is not Human/Ops"
    if str(evidence.get("mode") or "").strip() != APPROVAL_KIND_OPERATOR:
        return "operator acceptance carries an invalid mode"

    evidence_pr = normalize_pr_number(evidence.get("pr"))
    if evidence_pr != binding.get("pr"):
        return "operator acceptance PR does not match its review binding"
    evidence_head = str(evidence.get("head_sha") or "").strip().lower()
    if not OID_RE.match(evidence_head) or evidence_head != binding.get("head_sha"):
        return "operator acceptance head does not match its review binding"
    for field in ("head_branch", "base"):
        if str(evidence.get(field) or "").strip() != str(binding.get(field) or "").strip():
            return f"operator acceptance {field} does not match its review binding"
    expected_proof = f"{OPERATOR_ACCEPTANCE_PROOF_PREFIX}{evidence_head}"
    if str(evidence.get("operator_acceptance_proof_ref") or "").strip() != expected_proof:
        return "operator acceptance proof ref does not match its exact head"

    frozen_base_sha = str(evidence.get("frozen_base_sha") or "").strip().lower()
    current_base_sha = str(evidence.get("current_base_sha") or "").strip().lower()
    if bool(frozen_base_sha) != bool(current_base_sha):
        return "operator acceptance base evidence is incomplete"
    if frozen_base_sha and (
        not OID_RE.match(frozen_base_sha) or not OID_RE.match(current_base_sha)
    ):
        return "operator acceptance base evidence is not a commit oid"
    return ""


_NEGATED_MARKER_PREFIX_RE = re.compile(
    r"\b(?:no|not|without|nothing)\s+"
    r"(?:(?:source|review|code|further|any|marked)[\s/]+)*$"
)
_CLAUSE_BREAK_RE = re.compile(r"[\r\n;|!?]|\.(?=\s|$)")
_CLAUSE_CONJUNCTION_BREAK_RE = re.compile(
    r"(?:^|[\s,])(?:but|however|so|therefore|yet|instead|otherwise)\b"
)
_DIRECTIVE_INTRO_RE = re.compile(
    r"\b(?:hold|holds|verdict|decision|instruction|directive|action|actions|"
    r"blocker|blockers|finding|findings|issue|issues|status|failed|fails|"
    r"failing|failure|broken|broke|missing|misses|incomplete|cannot|can't|"
    r"must|should|please|said|wrote|posted|added|requested|required)\s*:"
    r"|\b(?:failed|fails|failing|broken|broke|cannot|can't|must|should|please|"
    r"hold|holds|block|blocks|blocked|blocking|refuse|refuses|refused)\b"
)
_IMPERATIVE_HOLD_VERB_RE = re.compile(
    r"\b(?:apply|applies|applied|applying|reapply|re-apply|"
    r"keep|keeps|kept|keeping|set|sets|setting|"
    r"retain|retains|retained|retaining|leave|leaves|left|leaving|"
    r"maintain|maintains|maintained|maintaining|"
    r"enforce|enforces|enforced|enforcing|"
    r"put|puts|putting|place|places|placed|placing|"
    r"mark|marks|marked|marking|flag|flags|flagged|flagging|"
    r"tag|tags|tagged|tagging|assign|assigns|assigned|assigning|"
    r"attach|attaches|attached|attaching|impose|imposes|imposed|imposing|"
    r"restore|restores|restored|restoring|"
    r"reinstate|reinstates|reinstated|reinstating|"
    r"treat|treats|treated|treating|raise|raises|raised|raising|"
    r"issue|issues|issued|issuing|post|posts|posted|posting|"
    r"require|requires|requiring|need|needs|needed|needing|"
    r"request|requests|requesting|"
    r"pending|wait|waits|waited|waiting|await|awaits|awaited|awaiting|"
    r"stop|stops|stopped|stopping|pause|pauses|paused|pausing|"
    r"freeze|freezes|froze|frozen|freezing|defer|defers|deferred|deferring|"
    r"reject|rejects|rejected|rejecting)\b"
)
_MARKER_ADD_VERB_RE = re.compile(r"\b(?:add|adds|added|adding)\b")
_LIVE_TARGET_RE = re.compile(
    r"\b(?:pr|pull\s+request)\s*#?\d+\b"
    r"|\bhead\s+[0-9a-f]{7,40}\b"
    r"|\b(?:this|that|current|live)\s+"
    r"(?:pr|pull\s+request|head|branch|commit|delivery|merge|patch|task)\b"
    r"|\b(?:on|to|for|against)\s+"
    r"(?:(?:this|that|the|current|live)\s+)?(?:pr|pull\s+request|head|branch|commit)\b"
)
_HOLD_CONDITION_RE = re.compile(
    r"\b(?:until|unless|pending|waiting|awaiting|block|blocks|blocked|blocking|"
    r"refuse|refuses|refused|cannot|can't|should|please|"
    r"verdict|decision|instruction|directive|"
    r"failed|fails|failing|failure|broken|broke|missing|misses|"
    r"incomplete|defect|bug|drift|stale|unreviewed|unverified|untested|"
    r"yet|now|immediately|in\s+effect|effective|"
    r"(?:remains?|stays?|is|are)\s+active|"
    r"(?:applies|applied)\s+to|before\s+merg\w*|while\s+waiting|"
    r"hold|holds|holding|stop|stopping|pause|paused|freeze|frozen)\b"
    r"|\bmust\s+(?!not\s+revoke\b)"
    r"|\bwithout\s+(?!a\s+(?:recent(?:-event)?\s+)?cap\b)"
)
_COMMENTARY_NOUN_CORE = (
    r"(?:scenario|case|marker|token|phrase|literal|fixture|example|"
    r"regression|predicate|classifier|handling|parity|replay|"
    r"test\s+(?:case|scenario))s?"
)
_QUOTED_METALINGUISTIC_NOUN_RE = re.compile(
    rf"^\s*(?:(?:test|held|revocation|rejection|audit|review)\s+)*"
    rf"(?:{_COMMENTARY_NOUN_CORE}|(?:test|check|event|outcome|path)s?)\b"
)
_UNQUOTED_METALINGUISTIC_NOUN_RE = re.compile(
    rf"^\s+(?:(?:test|held|revocation|rejection|audit|review)\s+)*"
    rf"{_COMMENTARY_NOUN_CORE}\b"
)
_UNQUOTED_TEST_NOUN_RE = re.compile(
    r"^\s+tests?\b(?!\s+(?:pr|pull|head|branch|commit)\b)"
)
_BENIGN_SUBJECT_DET = (
    r"(?:the|a|an|this|that|these|those|our|its|their|each|every|any|all|both)"
)
_BENIGN_SUBJECT_MOD = (
    r"(?:prior|previous|existing|original|recorded|sanitized|copied|actual|"
    r"latest|recent|new|added|dev|development|read-only|focused|bounded|"
    r"rotated|rotation|parity|unit|regression|integration|smoke|audit|"
    r"activity|review|test|tests|commentary|supported|revocation|rejection|"
    r"held|quoted|unquoted|sample|example|synthetic|"
    r"\d{1,2}:\d{2}(?::\d{2})?z?)"
)
_BENIGN_PLURAL_HEAD = (
    r"(?:tests|checks|notes|events|entries|logs|replays|summaries|descriptions|"
    r"fixtures|suites|lists|classifiers|predicates|gates|scripts|reports|"
    r"messages|clauses|cases|scenarios|markers|regressions)"
)
_BENIGN_SUBJECT_HEAD = (
    r"(?:tests|test|checks|check|notes|note|events|event|entries|entry|"
    r"logs|log|replays|replay|parity|summaries|summary|descriptions|description|"
    r"commentary|fixtures|fixture|suites|suite|lists|list|classifiers|classifier|"
    r"predicates|predicate|gates|gate|scripts|script|evidence|reports|report|"
    r"messages|message|clauses|clause|cases|case|scenarios|scenario|"
    r"markers|marker|regressions|regression)"
)
_SAFE_STANDALONE_SUBJECT = (
    r"(?:tests|checks|notes|events|entries|logs|replays|summaries|descriptions|"
    r"fixtures|suites|lists|classifiers|predicates|cases|scenarios|markers|"
    r"regressions|regression|commentary|evidence|parity)"
)
_BENIGN_SUBJECT_NP = (
    rf"(?:{_BENIGN_SUBJECT_DET}\s+(?:{_BENIGN_SUBJECT_MOD}\s+)*{_BENIGN_SUBJECT_HEAD}"
    rf"|(?:{_BENIGN_SUBJECT_MOD}\s+)+{_BENIGN_SUBJECT_HEAD}"
    rf"|{_SAFE_STANDALONE_SUBJECT})"
)
_BENIGN_PLURAL_SUBJECT_NP = (
    rf"(?:{_BENIGN_SUBJECT_DET}\s+(?:{_BENIGN_SUBJECT_MOD}\s+)*{_BENIGN_PLURAL_HEAD}"
    rf"|(?:{_BENIGN_SUBJECT_MOD}\s+)*{_BENIGN_PLURAL_HEAD})"
)
_BENIGN_SUBJECT_NP_RE = re.compile(rf"^\s*{_BENIGN_SUBJECT_NP}\s*$")
_BENIGN_PLURAL_SUBJECT_NP_RE = re.compile(rf"^\s*{_BENIGN_PLURAL_SUBJECT_NP}\s*$")
_BENIGN_HEADING_LEAD_RE = re.compile(
    rf"^\s*(?:(?:{_BENIGN_SUBJECT_DET}|{_BENIGN_SUBJECT_MOD})\s+)*$"
)
_SUBJECT_PREFIX_RE = re.compile(
    r"^\s*(?:(?:the|a|an|each|every|any|such|quoted|unquoted|sample|example|"
    r"synthetic|test)\s+)*$"
)
_PAST_DESCRIPTIVE_VERB = (
    r"(?:quoted|mentioned|matched|copied|listed|covered|tested|verified|"
    r"replayed|checked|handled|classified|contained|parsed|included|"
    r"described|exercised|validated|simulated|distinguished|enumerated|demonstrated)"
)
_SINGULAR_DESCRIPTIVE_VERB = (
    r"(?:quotes|mentions|matches|copies|lists|covers|tests|"
    r"verifies|replays|checks|handles|classifies|contains|"
    r"parses|includes|describes|exercises|validates|simulates|"
    r"distinguishes|enumerates|demonstrates|"
    r"saw\s+(?:a\s+|the\s+)?false\s+positive\s+on|"
    r"hit\s+(?:a\s+|the\s+)?false\s+positive\s+on|"
    r"reproduc(?:es|ed)\s+(?:a\s+|the\s+)?false\s+positive\s+on)"
)
_PLURAL_DESCRIPTIVE_VERB = (
    r"(?:quote|mention|match|copy|list|cover|test|"
    r"verify|replay|check|handle|classify|contain|"
    r"parse|include|describe|exercise|validate|simulate|"
    r"distinguish|enumerate|demonstrate|"
    r"reproduce\s+(?:a\s+|the\s+)?false\s+positive\s+on)"
)
_DESCRIPTIVE_PARTICIPLE = (
    r"(?:quoting|mentioning|matching|copying|listing|covering|testing|"
    r"verifying|replaying|checking|handling|classifying|containing|"
    r"parsing|including|describing|exercising|validating|simulating|"
    r"distinguishing|enumerating|demonstrating)"
)
_DESCRIPTIVE_PARTICIPLE_BRIDGE = (
    rf"(?:\s+{_BENIGN_SUBJECT_NP}\s+{_DESCRIPTIVE_PARTICIPLE})?"
)
_OBJECT_ACTION_CORE = (
    rf"(?:{_BENIGN_SUBJECT_NP}\s+(?:{_PAST_DESCRIPTIVE_VERB}|{_SINGULAR_DESCRIPTIVE_VERB})"
    rf"|{_BENIGN_PLURAL_SUBJECT_NP}\s+{_PLURAL_DESCRIPTIVE_VERB}"
    rf"|{_PAST_DESCRIPTIVE_VERB}){_DESCRIPTIVE_PARTICIPLE_BRIDGE}"
)
_OBJECT_DET_OPT = (
    r"(?:\s+(?:for|on|of|about|with))?(?:\s+(?:the|a|an|any|some|each))?"
)
_QUOTED_COMPACT_ITEM = r"""(?:["'`][a-z0-9_/\s-]{1,40}["'`])"""
_PRIOR_QUOTED_SERIES = (
    rf"(?:{_QUOTED_COMPACT_ITEM}\s*"
    rf"(?:,\s*(?:(?:and|or|then)\s+)?|/\s*|\b(?:and|or|then)\s+))+"
)
_OBJECT_UNQUOTED_PREFIX_RE = re.compile(
    rf"^\s*{_OBJECT_ACTION_CORE}{_OBJECT_DET_OPT}\s+$"
)
_OBJECT_QUOTED_PREFIX_RE = re.compile(
    rf"^\s*{_OBJECT_ACTION_CORE}"
    rf"(?:{_OBJECT_DET_OPT}\s+{_PRIOR_QUOTED_SERIES}|{_OBJECT_DET_OPT}\s+)\s*$"
)
_LOG_RECORDED_PREFIX_RE = re.compile(
    r"^\s*(?:the\s+|a\s+)?(?:audit|activity|test)\s+log\s+recorded\s+(?:a|an|the)\s+$"
)
_TEST_ADD_PREFIX_RE = re.compile(
    rf"^\s*(?:{_BENIGN_SUBJECT_NP}\s+)?(?:added|adds|adding)\s+(?:a|an|the)\s+$"
)
_SAFE_LOCATION_SCOPE_MODIFIER = (
    r"(?:"
    r"(?:in|inside)\s+(?:(?:the|a|an)\s+)?"
    r"(?:(?:prior|existing|copied|recorded|sanitized)\s+)?"
    r"(?:test\s+(?:fixture|fixtures|list|lists|descriptions?|suite|suites|summary|summaries|cases?|scenarios?)|"
    r"unit\s+tests?|regression\s+tests?|tests|"
    r"commentary(?:\s+notes?)?|"
    r"review\s+(?:test\s+)?summary|"
    r"audit\s+replay|replay)"
    r"|across\s+(?:(?:log|audit|activity)\s+)?rotations?"
    r"|for\s+(?:(?:the|a|an)\s+)?"
    r"(?:log\s+rotation|audit\s+replay|rotation\s+parity|test\s+coverage|"
    r"regression\s+tests?|unit\s+tests?)"
    r"|from\s+(?:the\s+)?(?:blocker|test\s+(?:summary|fixture|suite|list)|"
    r"prior\s+review\s+summary|commentary)"
    r"|without\s+a\s+(?:recent(?:-event)?\s+)?cap"
    r")"
)
_TEST_FIXTURE_LOCATION_RE = re.compile(
    r"^\s*(?:in|inside)\s+(?:(?:the|a|an)\s+)?"
    r"(?:test\s+(?:fixture|fixtures|suite|suites|cases?|scenarios?|list|lists|descriptions?)|"
    r"unit\s+tests?|regression\s+tests?|tests)\s*$"
)
_SAFE_SUBJECT_PREDICATE_RE = re.compile(
    rf"^\s*(?:{_SAFE_LOCATION_SCOPE_MODIFIER}\s+)*"
    r"(?:"
    r"(?:match(?:es|ed)?|trigger(?:s|ed)?)\s+(?:a\s+|an\s+|the\s+)?"
    r"(?:commentary|test|benign|negated)"
    r"(?:\s+(?:note|notes|case|cases|clause|clauses|fixture|fixtures|entry|entries|mention|mentions))?"
    r"|(?:stays?|remains?|is|are)\s+non-resumable"
    r"|(?:must|should|does|do|will|cannot)\s+not\s+revoke(?:\s+(?:approval|the\s+approval|merge))?"
    r"|(?:passed|passes|passing|succeeded|succeeds|is\s+passing|are\s+passing)"
    r")"
    rf"(?:\s+{_SAFE_LOCATION_SCOPE_MODIFIER})*\s*$"
)
_SAFE_OBJECT_SUFFIX_RE = re.compile(
    rf"^\s*(?:{_SAFE_LOCATION_SCOPE_MODIFIER}(?:\s+{_SAFE_LOCATION_SCOPE_MODIFIER})*)?\s*$"
)
_TRAILING_QUOTED_SERIES = (
    rf"(?:\s*(?:,\s*(?:(?:and|or|then)\s+)?|/\s*|\b(?:and|or|then)\s+){_QUOTED_COMPACT_ITEM})+"
    rf"(?:\s+(?:(?:test|held|revocation|rejection|audit|review)\s+)*"
    rf"(?:{_COMMENTARY_NOUN_CORE}|(?:test|check|event|outcome|path)s?))?"
)
_SAFE_QUOTED_OBJECT_SUFFIX_RE = re.compile(
    rf"^\s*(?:{_TRAILING_QUOTED_SERIES})?"
    rf"(?:\s*{_SAFE_LOCATION_SCOPE_MODIFIER})*\s*$"
)
_EXPLANATORY_LIST_HEADING_RE = re.compile(
    r"\b(?:test|replay|rotation|parity|regression|audit|covered|supported|"
    r"tested|revocation|rejection|held)\s+"
    r"(?:scenario|case|event|state|transition|marker|token|phrase|outcome|path)s?\s*:"
    r"|\b(?:scenario|case|marker|token|phrase|literal|example|event|state|"
    r"test|fixture|outcome|path)s?\s+(?:such\s+as|like|including)\b"
)
_EXPLANATORY_LIST_PAST_VERB_RE = re.compile(rf"^{_PAST_DESCRIPTIVE_VERB}$")
_EXPLANATORY_LIST_SINGULAR_VERB_RE = re.compile(rf"^{_SINGULAR_DESCRIPTIVE_VERB}$")
_EXPLANATORY_LIST_PARTICIPLE_RE = re.compile(rf"^{_DESCRIPTIVE_PARTICIPLE}$")
_EXPLANATORY_LIST_PARTICIPLE_BASE_RE = re.compile(
    rf"^\s*(?:{_BENIGN_SUBJECT_NP}\s+(?:{_PAST_DESCRIPTIVE_VERB}|{_SINGULAR_DESCRIPTIVE_VERB})"
    rf"|{_BENIGN_PLURAL_SUBJECT_NP}\s+{_PLURAL_DESCRIPTIVE_VERB}"
    rf"|{_PAST_DESCRIPTIVE_VERB})\s+{_BENIGN_SUBJECT_NP}\s+$"
)
_EXPLANATORY_LIST_INTRO_RE = re.compile(
    r"(?:"
    + _EXPLANATORY_LIST_HEADING_RE.pattern
    + r"|\b(?:cover(?:s|ed|ing)?|test(?:s|ed|ing)?|verif(?:y|ies|ied|ying)|"
    r"replay(?:s|ed|ing)?|exercis(?:e|es|ed|ing)|validat(?:e|es|ed|ing)|"
    r"handl(?:e|es|ed|ing)|classif(?:y|ies|ied|ying)|includ(?:e|es|ed|ing)|"
    r"list(?:s|ed|ing)?|mention(?:s|ed|ing)?|match(?:es|ed|ing)?|"
    r"distinguish(?:es|ed|ing)?|simulat(?:e|es|ed|ing)|"
    r"demonstrat(?:e|es|ed|ing)|enumerat(?:e|es|ed|ing)|describ(?:e|es|ed|ing)|"
    r"check(?:s|ed|ing)?)\b)"
)
_LIST_SEP_RE = re.compile(
    r"\s*(?:,\s*(?:(?:and|or|then)\b)?|/|\b(?:and|or|then)\b)\s*"
)
_LIST_LEADING_SEP_RE = re.compile(
    r"^\s*(?:,\s*(?:(?:and|or|then)\b\s*)?|/\s*|\b(?:and|or|then)\b\s+)(.+)$"
)
_LIST_ITEM_RE = re.compile(r"^[a-z0-9_-]+(?:\s+[a-z0-9_-]+){0,2}$")
_LIST_HEAD_NOUN_RE = re.compile(
    r"^(?:scenario|case|event|state|transition|marker|token|phrase|"
    r"literal|example|outcome|path|test|check|parity|handling|replay|"
    r"regression|fixture|note|entry|entries)s?$"
)
_EXPLANATORY_LIST_TRAILING_SCOPE_RE = re.compile(
    r"\s+(?:"
    r"without\s+a\s+(?:recent(?:-event)?\s+)?cap"
    r"|across\s+(?:(?:log|audit|activity)\s+)?rotations?"
    r"|in\s+(?:the\s+)?(?:test\s+(?:fixture|fixtures|suite|descriptions?|summary)|"
    r"unit\s+tests?|regression\s+tests?|tests|commentary|audit\s+replay|replay)"
    r"|for\s+(?:log\s+rotation|audit\s+replay|rotation\s+parity|test\s+coverage)"
    r"|(?:must|should|does|do|will|cannot)\s+not\s+revoke(?:\s+approval)?"
    r"|(?:stays?|remains?|is|are)\s+non-resumable"
    r")\s*$"
)
_FORBIDDEN_LIST_GAP_WORD_RE = re.compile(
    r"\b(?:found|saw|hit|has|have|had|is|are|was|were|did|does|will|would|"
    r"failed|fails|failing|failure|broke|broken|missing|misses|need|needs|"
    r"needed|must|should|cannot|can't|hold|holds|holding|held|stop|stops|"
    r"stopped|wait|waits|waiting|await|awaits|awaiting|pending|"
    r"block|blocks|blocked|blocking|bug|defect|error|problem|drift|stale|"
    r"mismatch|untested|unreviewed|unverified|incomplete|please|because|"
    r"until|unless|before|after|while|during|when|if|since|given|due|"
    r"without|yet|now|immediately|still|again|first|later|"
    r"apply|applies|applied|keep|keeps|kept|set|sets|retain|retains|"
    r"leave|leaves|left|maintain|enforce|put|place|mark|flag|tag|add|added|"
    r"impose|restore|reinstate|treat|raise|issue|post|reject|rejects|rejected|"
    r"fix|fixes|fixed|revert|reverts|reverted|pause|paused|freeze|frozen|defer|"
    r"follow|follows|followed|following|honor|honors|honored|honoring|"
    r"obey|obeys|obeyed|obeying|respect|respects|respected|respecting|"
    r"heed|heeds|heeded|heeding|comply|complies|complied|complying|"
    r"uphold|upholds|upheld|upholding|adhere|adheres|adhered|adhering|"
    r"observe|observes|observed|observing|binding|mandatory|obligatory|"
    r"govern|governs|governing|stand|stands|standing|"
    r"pr|pull|head|branch|commit|this|that|it|here|active|effective|"
    r"the|a|an|your|our|their|my)\b"
)


def _clause_bounds(text: str, start: int, end: int) -> tuple[str, str]:
    clause_start = 0
    for match in _CLAUSE_BREAK_RE.finditer(text, 0, start):
        clause_start = match.end()
    for match in _CLAUSE_CONJUNCTION_BREAK_RE.finditer(text, clause_start, start):
        clause_start = match.end()

    clause_end = len(text)
    break_after = _CLAUSE_BREAK_RE.search(text, end)
    if break_after is not None:
        clause_end = break_after.start()
    return text[clause_start:start], text[end:clause_end]


def _has_directive_clause_signals(
    prefix: str,
    suffix: str,
    *,
    forbid_add_verb: bool = True,
) -> bool:
    if _DIRECTIVE_INTRO_RE.search(prefix):
        return True
    if _IMPERATIVE_HOLD_VERB_RE.search(prefix) or _IMPERATIVE_HOLD_VERB_RE.search(suffix):
        return True
    if forbid_add_verb and (
        _MARKER_ADD_VERB_RE.search(prefix) or _MARKER_ADD_VERB_RE.search(suffix)
    ):
        return True
    if _LIVE_TARGET_RE.search(prefix) or _LIVE_TARGET_RE.search(suffix):
        return True
    if _HOLD_CONDITION_RE.search(suffix):
        return True
    return False


def _is_verified_quotation(prefix: str, suffix: str) -> bool:
    if not prefix or prefix[-1] not in ('"', "'", "`"):
        return False
    quote_char = prefix[-1]
    before_quote = prefix[:-1]
    if re.search(r":\s*$", before_quote):
        return False

    has_noun = False
    if suffix.startswith(quote_char):
        after_quote = suffix[1:]
        noun_match = _QUOTED_METALINGUISTIC_NOUN_RE.match(after_quote)
        if noun_match is not None:
            has_noun = True
            after_noun = after_quote[noun_match.end() :]
        else:
            after_noun = after_quote
    else:
        inner = re.match(
            rf"^\s+(?:(?:test|held|revocation|rejection|audit|review)\s+)*"
            rf"(?:{_COMMENTARY_NOUN_CORE}|tests?){re.escape(quote_char)}",
            suffix,
        )
        if inner is None:
            return False
        has_noun = True
        after_quote = suffix[inner.end() :]
        after_noun = after_quote

    if re.match(r"^\s*:", after_quote) or re.match(r"^\s*:", after_noun):
        return False
    if _has_directive_clause_signals(before_quote, after_quote):
        return False
    if (
        has_noun
        and _SUBJECT_PREFIX_RE.fullmatch(before_quote)
        and _SAFE_SUBJECT_PREDICATE_RE.fullmatch(after_noun)
    ):
        return True
    if (
        _OBJECT_QUOTED_PREFIX_RE.fullmatch(before_quote)
        and _SAFE_QUOTED_OBJECT_SUFFIX_RE.fullmatch(after_noun)
    ):
        return True
    if (
        has_noun
        and _LOG_RECORDED_PREFIX_RE.fullmatch(before_quote)
        and _TEST_FIXTURE_LOCATION_RE.fullmatch(after_noun)
    ):
        return True
    return False


def _is_test_or_marker_description(prefix: str, marker: str, suffix: str) -> bool:
    if re.search(r":\s*$", prefix):
        return False
    noun_match = _UNQUOTED_METALINGUISTIC_NOUN_RE.match(suffix)
    if noun_match is not None:
        after_noun = suffix[noun_match.end() :]
        if re.match(r"^\s*:", after_noun):
            return False
        if _has_directive_clause_signals(prefix, after_noun, forbid_add_verb=True):
            return False
        if _SUBJECT_PREFIX_RE.fullmatch(prefix) and _SAFE_SUBJECT_PREDICATE_RE.fullmatch(
            after_noun
        ):
            return True
        return bool(
            _OBJECT_UNQUOTED_PREFIX_RE.fullmatch(prefix)
            and _SAFE_OBJECT_SUFFIX_RE.fullmatch(after_noun)
        )

    test_match = _UNQUOTED_TEST_NOUN_RE.match(suffix)
    if test_match is not None:
        after_noun = suffix[test_match.end() :]
        if re.match(r"^\s*:", after_noun):
            return False
        if _has_directive_clause_signals(prefix, after_noun, forbid_add_verb=False):
            return False
        if _SUBJECT_PREFIX_RE.fullmatch(prefix) and _SAFE_SUBJECT_PREDICATE_RE.fullmatch(
            after_noun
        ):
            return True
        return bool(
            (
                _OBJECT_UNQUOTED_PREFIX_RE.fullmatch(prefix)
                or _TEST_ADD_PREFIX_RE.fullmatch(prefix)
            )
            and _SAFE_OBJECT_SUFFIX_RE.fullmatch(after_noun)
        )
    return False


def _validate_explanatory_list_intro(before_intro: str, intro_text: str) -> bool:
    """Positively validate the clause prefix preceding an explanatory list introducer."""
    if _EXPLANATORY_LIST_HEADING_RE.fullmatch(intro_text) is not None:
        return bool(_BENIGN_HEADING_LEAD_RE.fullmatch(before_intro))
    if _EXPLANATORY_LIST_PAST_VERB_RE.fullmatch(intro_text) is not None:
        return not before_intro.strip() or bool(
            _BENIGN_SUBJECT_NP_RE.fullmatch(before_intro)
        )
    if _EXPLANATORY_LIST_PARTICIPLE_RE.fullmatch(intro_text) is not None:
        return bool(_EXPLANATORY_LIST_PARTICIPLE_BASE_RE.fullmatch(before_intro))
    if _EXPLANATORY_LIST_SINGULAR_VERB_RE.fullmatch(intro_text) is not None:
        return bool(_BENIGN_SUBJECT_NP_RE.fullmatch(before_intro))
    return bool(_BENIGN_PLURAL_SUBJECT_NP_RE.fullmatch(before_intro))


def _validate_explanatory_list_suffix(suffix: str) -> tuple[bool, bool]:
    """Validate the full remaining clause suffix after a list-item marker.

    Returns ``(valid, suffix_has_separator)``. Any trailing text that is not a
    compact benign list continuation, a single list head noun, or a narrowly
    verified descriptive scope phrase fails closed so a real trailing directive
    cannot hide behind an earlier enumeration.
    """
    if re.match(r"^\s*:", suffix):
        return False, False
    if _LIVE_TARGET_RE.search(suffix) or _HOLD_CONDITION_RE.search(suffix):
        return False, False

    remaining = suffix
    while True:
        stripped = _EXPLANATORY_LIST_TRAILING_SCOPE_RE.sub("", remaining)
        if stripped == remaining:
            break
        remaining = stripped

    if not remaining.strip():
        return True, False

    head_noun_match = re.match(r"^\s+([a-z0-9_-]+)\s*$", remaining)
    if head_noun_match is not None and _LIST_HEAD_NOUN_RE.fullmatch(
        head_noun_match.group(1)
    ):
        return True, False

    sep_match = _LIST_LEADING_SEP_RE.match(remaining)
    if sep_match is None:
        return False, False

    rest = sep_match.group(1).strip()
    if not rest or re.search(r"(?:,|/|\b(?:and|or|then)\b)\s*$", rest):
        return False, False

    items = [part.strip() for part in _LIST_SEP_RE.split(rest) if part.strip()]
    if not items:
        return False, False
    for item in items:
        item_core = re.sub(r"^(?:the|a|an)\s+", "", item)
        if not _LIST_ITEM_RE.match(item_core) or _FORBIDDEN_LIST_GAP_WORD_RE.search(
            item_core
        ):
            return False, False
    return True, True


def _is_explanatory_list_item(prefix: str, marker: str, suffix: str) -> bool:
    if _DIRECTIVE_INTRO_RE.search(prefix) or _IMPERATIVE_HOLD_VERB_RE.search(prefix):
        return False
    if _MARKER_ADD_VERB_RE.search(prefix) or _LIVE_TARGET_RE.search(prefix):
        return False

    intro = None
    for match in _EXPLANATORY_LIST_INTRO_RE.finditer(prefix):
        intro = match
    if intro is None:
        return False
    if not _validate_explanatory_list_intro(prefix[: intro.start()], intro.group(0)):
        return False

    gap = prefix[intro.end() :]
    if ":" in gap or re.search(r"\b(?:and|or)\b[^,/]+,", gap):
        return False

    gap_trimmed = re.sub(
        r"^\s*(?:(?:the|a|an|both|all|for|of|on|any|only)\s+)+",
        "",
        gap,
    ).strip()
    gap_has_sep = bool(_LIST_SEP_RE.search(gap))
    items: list[str] = []
    if gap_trimmed:
        items = [part.strip() for part in _LIST_SEP_RE.split(gap_trimmed) if part.strip()]
        if not items:
            return False
        for item in items:
            item_core = re.sub(r"^(?:the|a|an)\s+", "", item)
            if not _LIST_ITEM_RE.match(item_core) or _FORBIDDEN_LIST_GAP_WORD_RE.search(
                item_core
            ):
                return False

    suffix_valid, suffix_has_sep = _validate_explanatory_list_suffix(suffix)
    if not suffix_valid:
        return False
    if not (gap_has_sep or suffix_has_sep):
        return False

    if "-" not in marker:
        has_suffix_comma = bool(re.match(r"^\s*,", suffix))
        is_heading = _EXPLANATORY_LIST_HEADING_RE.fullmatch(intro.group(0)) is not None
        has_coordinated_prefix = bool(
            "," in gap
            and len(items) >= 2
            and re.search(r"(?:,\s*|\s+)(?:and|or|then)\s+$", gap)
        )
        if not (has_suffix_comma or is_heading or has_coordinated_prefix):
            return False
    return True


def _is_rejection_note(message: Any) -> bool:
    """True for an instruction, excluding negated or commentary marker mentions.

    Inspect each marker occurrence independently so mixed notes carrying an
    actual instruction alongside benign prose still revoke. A marker is
    excused only when locally negated (the `not` inside `do not merge` is
    never in the prefix) or when the entire local clause—both prefix and
    remaining suffix—positively validates as (1) a verified quotation with
    descriptive subject/verb or subject/predicate framing, (2) a verified
    descriptive test/marker noun phrase, or (3) a compact item inside an
    explanatory/test enumeration. Unknown imperatives, binding assertions,
    live PR/head targets, hold conditions, and ambiguous notes stay
    conservative and revoke. This interpretation happens on read, including
    for existing audit rows.
    """

    text = str(message or "").lower()
    for marker in REVOCATION_NOTE_MARKERS:
        for match in re.finditer(re.escape(marker), text):
            start, end = match.start(), match.end()
            if _NEGATED_MARKER_PREFIX_RE.search(text[:start]):
                continue
            prefix, suffix = _clause_bounds(text, start, end)
            if _is_verified_quotation(prefix, suffix):
                continue
            if _is_test_or_marker_description(prefix, marker, suffix):
                continue
            if _is_explanatory_list_item(prefix, marker, suffix):
                continue
            return True
    return False


# Clock-step slack when reading only the activity since a PR head's commit.
HEAD_ACTIVITY_SLACK_SECONDS = 3600


def load_approval_record(
    task_id: str,
    *,
    status_root: Path | str | None = None,
    events: Iterable[Mapping[str, Any]] | None = None,
    not_before: datetime | None = None,
) -> ApprovalRecord:
    """Find the newest approval for ``task_id`` and any later revocation.

    ``events`` lets fixtures inject an ordered audit slice; production callers
    read the bound status root's activity audit (active tail plus rotated
    archives) so a rotation cannot silently erase an approval. Without
    ``not_before``, replay uses the full validated activity-snapshot pipeline
    scoped to ``task_id`` so all sources are validated while only that task's
    payloads are spooled. With ``not_before`` (the PR head's commit time; an
    older approval is rejected as predating the head anyway) only activity
    since then is read, so the integrator does not revalidate the whole audit
    history per candidate.
    """

    task_id = str(task_id or "").strip()
    if not task_id:
        raise TaskReviewGateError("task id is required")

    if events is None:
        root = resolve_status_root(status_root)
        log_path = root / ACTIVITY_LOG_NAME
        if not log_path.is_file():
            return ApprovalRecord(task_id=task_id, scan_error="activity audit is unavailable")
        try:
            rows = (
                orchestrator_common.stream_logical_activity(
                    log_path,
                    task_id=task_id,
                )
                if not_before is None
                else orchestrator_common.recent_logical_activity(
                    log_path,
                    not_before=not_before.timestamp() - HEAD_ACTIVITY_SLACK_SECONDS,
                )
            )
            events = [
                event
                for event, _source, _line_number in rows
                if str(event.get("task_id") or "").strip() == task_id
            ]
        except RuntimeError as exc:
            return ApprovalRecord(task_id=task_id, scan_error=str(exc))

    approval: ApprovalRecord | None = None
    revocation: tuple[str, str, str] | None = None
    non_resumable_revocation_seen = False
    for event in events:
        if not isinstance(event, Mapping):
            continue
        if str(event.get("task_id") or "").strip() != task_id:
            continue
        event_type = str(event.get("type") or "").strip()
        timestamp_text = str(event.get("ts") or "").strip()
        if event_type in {APPROVAL_EVENT_TYPE, OPERATOR_ACCEPTANCE_EVENT_TYPE}:
            approved_at = parse_timestamp(timestamp_text)
            binding, binding_error = parse_approval_binding(event)
            authority = (
                APPROVAL_KIND_OPERATOR
                if event_type == OPERATOR_ACCEPTANCE_EVENT_TYPE
                else APPROVAL_KIND_REVIEWER
            )
            if not binding_error and authority == APPROVAL_KIND_OPERATOR:
                binding_error = validate_operator_acceptance_event(event, binding)
            approval = ApprovalRecord(
                task_id=task_id,
                authority=authority,
                reviewer=str(event.get("agent") or "").strip(),
                approved_at=approved_at,
                approved_at_text=timestamp_text,
                message=str(event.get("message") or ""),
                approved_pr_number=binding.get("pr"),
                approved_head_sha=str(binding.get("head_sha") or ""),
                approved_head_branch=str(binding.get("head_branch") or ""),
                approved_base_branch=str(binding.get("base") or ""),
                binding_error=binding_error,
            )
            revocation = None
            non_resumable_revocation_seen = False
            continue
        if approval is None:
            continue
        if event_type in REVOCATION_EVENT_TYPES:
            revocation = (
                str(event.get("agent") or "").strip(),
                timestamp_text,
                event_type,
            )
            if event_type != "blocker":
                non_resumable_revocation_seen = True
            continue
        if event_type in REVOCATION_NOTE_TYPES and _is_rejection_note(event.get("message")):
            revocation = (
                str(event.get("agent") or "").strip(),
                timestamp_text,
                f"{event_type}:do_not_merge",
            )
            non_resumable_revocation_seen = True
            continue
        if (
            event_type == INTEGRATION_RESUME_EVENT_TYPE
            and revocation is not None
            and revocation[2] == "blocker"
            and not non_resumable_revocation_seen
            and str(event.get("agent") or "").strip() == "Human/Ops"
            and str(event.get("operator_mode") or "").strip() == "local_human_ops"
        ):
            # A worker-side integration-environment blocker does not invalidate
            # the reviewed head. Human/Ops may clear only that revocation after
            # command_resume_integration has revalidated the immutable PR,
            # review, and GitHub bridge bindings. Reviewer reopen/rejection,
            # reassignment, and do-not-merge notes remain non-resumable.
            revocation = None

    if approval is None:
        return ApprovalRecord(task_id=task_id)
    if revocation is None:
        return approval
    return ApprovalRecord(
        task_id=approval.task_id,
        authority=approval.authority,
        reviewer=approval.reviewer,
        approved_at=approval.approved_at,
        approved_at_text=approval.approved_at_text,
        message=approval.message,
        revoked_by=revocation[0],
        revoked_at_text=revocation[1],
        revocation_type=revocation[2],
        non_resumable_revocation=non_resumable_revocation_seen,
        approved_pr_number=approval.approved_pr_number,
        approved_head_sha=approval.approved_head_sha,
        approved_head_branch=approval.approved_head_branch,
        approved_base_branch=approval.approved_base_branch,
        binding_error=approval.binding_error,
    )


def integration_resume_error(task: Mapping[str, Any], approval: ApprovalRecord) -> str:
    """Validate recovery with the same audit decision used by the merge gate.

    Recovery can clear an environment blocker, never a reviewer rejection,
    assignment change, explicit hold, unreadable audit, or different delivery.
    This is not a merge grant; the integrator still evaluates the live PR.
    """
    if approval.scan_error or not approval.present or approval.binding_error:
        return "exact approval audit is missing or unreadable"
    if approval.non_resumable_revocation or (
        approval.revoked and approval.revocation_type != "blocker"
    ):
        return "approval was revoked by a non-resumable decision"
    binding = task.get("review_binding")
    if not isinstance(binding, Mapping):
        return "exact review binding is missing"
    if any(binding.get(key) != value for key, value in {
        "pr": approval.approved_pr_number, "head_sha": approval.approved_head_sha,
        "head_branch": approval.approved_head_branch, "base": approval.approved_base_branch,
    }.items()):
        return "approval audit differs from the frozen review binding"
    expected_actor = "Human/Ops" if approval.is_operator_acceptance else str(task.get("reviewer") or "")
    if not expected_actor or approval.reviewer.casefold() != expected_actor.casefold():
        return "approval actor differs from the current acceptance authority"
    return ""


# --------------------------------------------------------------------------
# gate decision
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class GateDecision:
    task_id: str
    policy: str
    allow_merge: bool
    allow_auto_merge: bool
    reason: str
    detail: str
    head_oid: str = ""
    approved_at: str = ""
    revoke_auto_merge: bool = False
    contract: dict[str, Any] = field(default_factory=dict)
    approval: dict[str, Any] = field(default_factory=dict)
    auto_merge_request: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "policy": self.policy,
            "allow_merge": self.allow_merge,
            "allow_auto_merge": self.allow_auto_merge,
            "reason": self.reason,
            "detail": self.detail,
            "head_oid": self.head_oid,
            "approved_at": self.approved_at,
            "revoke_auto_merge": self.revoke_auto_merge,
            "contract": self.contract,
            "approval": self.approval,
            "auto_merge_request": self.auto_merge_request,
        }


def _blocked(
    contract: TaskContract,
    approval: ApprovalRecord | None,
    reason: str,
    detail: str,
    *,
    head_oid: str = "",
    revoke_auto_merge: bool = True,
    auto_merge_request: Mapping[str, Any] | None = None,
) -> GateDecision:
    return GateDecision(
        task_id=contract.task_id,
        policy=contract.policy,
        allow_merge=False,
        allow_auto_merge=False,
        reason=reason,
        detail=detail,
        head_oid=head_oid,
        approved_at=approval.approved_at_text if approval else "",
        revoke_auto_merge=revoke_auto_merge,
        contract=contract.as_dict(),
        approval=approval.as_dict() if approval else {},
        auto_merge_request=dict(auto_merge_request or {}),
    )


def pr_head_oid(pr: Mapping[str, Any]) -> str:
    return str(pr.get("headRefOid") or "").strip().lower()


def pr_auto_merge_summary(
    pr: Mapping[str, Any] | None,
    head_committed_at: datetime | None = None,
) -> dict[str, Any]:
    """Describe any pending auto-merge request, including a carried-over one.

    GitHub keeps an auto-merge request alive across a head change: PR #4227
    enabled auto-merge at 23:10:54Z, the head moved at 23:13:21Z, and the
    newer head merged at 23:14:41Z.  ``outlived_head`` records exactly that
    shape so a gated PR can refuse it instead of inheriting merge authority
    granted for a commit that no longer exists.
    """

    request = (pr or {}).get("autoMergeRequest")
    if not request:
        return {"present": False, "enabled_at": "", "enabled_by": "", "outlived_head": False}
    enabled_at_text = ""
    enabled_by = ""
    if isinstance(request, Mapping):
        enabled_at_text = str(request.get("enabledAt") or "").strip()
        enabler = request.get("enabledBy")
        if isinstance(enabler, Mapping):
            enabled_by = str(enabler.get("login") or "").strip()
        elif enabler:
            enabled_by = str(enabler).strip()
    enabled_at = parse_timestamp(enabled_at_text)
    outlived = bool(
        head_committed_at is not None
        and enabled_at is not None
        and enabled_at < head_committed_at
    )
    return {
        "present": True,
        "enabled_at": enabled_at_text,
        "enabled_by": enabled_by,
        "outlived_head": outlived,
    }


def pr_head_committed_at(pr: Mapping[str, Any]) -> tuple[datetime | None, str]:
    """Return the newest commit date on the PR head, plus a diagnostic."""

    commits = pr.get("commits")
    if not isinstance(commits, list) or not commits:
        return None, "PR payload carries no commit history"
    newest: datetime | None = None
    for item in commits:
        if not isinstance(item, Mapping):
            return None, "PR commit history contains a malformed entry"
        stamp = parse_timestamp(item.get("committedDate") or item.get("authoredDate"))
        if stamp is None:
            return None, "PR commit history contains an unparseable commit date"
        if newest is None or stamp > newest:
            newest = stamp
    return newest, ""


def evaluate_gate(
    contract: TaskContract,
    approval: ApprovalRecord | None,
    pr: Mapping[str, Any] | None,
    *,
    dev_branch: str = DEFAULT_DEV_BRANCH,
    task_branch_prefix: str = DEFAULT_TASK_PREFIX,
    now: datetime | None = None,
) -> GateDecision:
    """Decide whether this exact PR head may merge under this contract."""

    if contract.policy == POLICY_MERGE_THEN_REVIEW:
        return GateDecision(
            task_id=contract.task_id,
            policy=contract.policy,
            allow_merge=True,
            allow_auto_merge=True,
            reason="merge_then_review_permitted",
            detail=contract.declaration_detail
            or "canonical contract permits the declared merge-then-review policy",
            head_oid=pr_head_oid(pr) if pr else "",
            contract=contract.as_dict(),
            approval=approval.as_dict() if approval else {},
            auto_merge_request=pr_auto_merge_summary(pr),
        )

    # Every gated failure below must also revoke a pending auto-merge request,
    # so resolve it once up front and carry it on every decision.
    head_committed_at, commit_problem = pr_head_committed_at(pr) if pr else (None, "no PR payload")
    auto_merge = pr_auto_merge_summary(pr, head_committed_at)
    block = partial(_blocked, auto_merge_request=auto_merge)

    if contract.source in {"missing", "unreadable"}:
        return block(
            contract,
            approval,
            "task_state_unavailable",
            f"canonical task state for {contract.task_id} is {contract.source}; refusing to merge",
        )

    if not contract.requires_independent_review:
        return block(
            contract,
            approval,
            "no_independent_reviewer",
            f"{contract.task_id} has no independent reviewer distinct from owner "
            f"{contract.owner!r}; the review-before-merge gate cannot be satisfied",
        )

    if pr is None:
        return block(
            contract,
            approval,
            "pr_missing",
            f"no PR payload was supplied for {contract.task_id}",
        )

    canonical_branch = f"{task_branch_prefix}{contract.task_id}"
    pr_head_branch = str(pr.get("headRefName") or "").strip()
    # A rewritten replacement branch `<canonical>-vN` is accepted only as the
    # PR's own head; the declared/approved branch must still bind that same head.
    if pr_head_branch != canonical_branch and re.fullmatch(
        re.escape(canonical_branch) + r"-v[0-9]+", pr_head_branch
    ) is None:
        return block(
            contract,
            approval,
            "head_branch_mismatch",
            f"PR head {pr_head_branch!r} is not the exact task branch {canonical_branch!r} "
            f"or a {canonical_branch}-vN replacement",
        )
    expected_branch = pr_head_branch
    if contract.declared_head_branch and contract.declared_head_branch != expected_branch:
        return block(
            contract,
            approval,
            "declared_head_branch_mismatch",
            f"{contract.task_id} declares head branch {contract.declared_head_branch!r} "
            f"but the PR head branch is {expected_branch!r}",
        )
    if str(pr.get("baseRefName") or "").strip() != dev_branch:
        return block(
            contract,
            approval,
            "base_branch_mismatch",
            f"PR base {str(pr.get('baseRefName') or '')!r} is not the expected base {dev_branch!r}",
        )
    if bool(pr.get("isDraft")):
        return block(contract, approval, "pr_is_draft", "PR is a draft")

    head_oid = pr_head_oid(pr)
    if not OID_RE.match(head_oid):
        return block(
            contract,
            approval,
            "pr_head_unknown",
            "PR payload does not carry a resolvable 40-hex head oid; refusing an unbound merge",
        )
    if contract.declared_head_sha and contract.declared_head_sha != head_oid:
        return block(
            contract,
            approval,
            "declared_head_sha_mismatch",
            f"{contract.task_id} declares exact head {contract.declared_head_sha} "
            f"but the PR head is {head_oid}",
            head_oid=head_oid,
        )

    if contract.status not in APPROVED_STATUSES:
        return block(
            contract,
            approval,
            "review_not_approved",
            f"{contract.task_id} is {contract.status or 'unknown'}; "
            f"reviewer {contract.reviewer} has not approved this delivery",
            head_oid=head_oid,
        )

    if approval is None or not approval.present:
        detail = f"no exact-head acceptance audit record exists for {contract.task_id}"
        if approval is not None and approval.scan_error:
            detail = f"{detail} ({approval.scan_error})"
        return block(contract, approval, "approval_record_missing", detail, head_oid=head_oid)
    if approval.scan_error:
        return block(
            contract,
            approval,
            "approval_audit_unreadable",
            f"activity audit could not be read for {contract.task_id}: {approval.scan_error}",
            head_oid=head_oid,
        )
    if (
        not approval.is_operator_acceptance
        and normalize_agent(approval.reviewer) != normalize_agent(contract.reviewer)
    ):
        return block(
            contract,
            approval,
            "approval_reviewer_mismatch",
            f"approval was recorded by {approval.reviewer!r} but the canonical reviewer "
            f"for {contract.task_id} is {contract.reviewer!r}",
            head_oid=head_oid,
        )
    if approval.revoked:
        return block(
            contract,
            approval,
            "approval_revoked",
            f"approval at {approval.approved_at_text} was revoked by a "
            f"{approval.revocation_type} from {approval.revoked_by!r} at {approval.revoked_at_text}",
            head_oid=head_oid,
        )

    # The acceptance must name what it accepted. Timestamps alone cannot tell an
    # unchanged head from a head that was swapped for an older commit, so the
    # recorded PR identity is compared exactly before anything else is trusted.
    if approval.binding_error:
        return block(
            contract,
            approval,
            "approval_binding_unusable",
            f"the {'operator_accepted' if approval.is_operator_acceptance else 'review_approved'} "
            f"record for {contract.task_id} carries an unusable "
            f"binding: {approval.binding_error}",
            head_oid=head_oid,
        )
    if not approval.binding_present:
        return block(
            contract,
            approval,
            "approval_head_binding_missing",
            f"the {'operator_accepted' if approval.is_operator_acceptance else 'review_approved'} "
            f"record for {contract.task_id} names no PR, head sha, and base branch; "
            "an unbound acceptance cannot prove which commit was accepted",
            head_oid=head_oid,
        )
    if approval.approved_head_sha != head_oid:
        acceptance_actor = (
            "Human/Ops operator acceptance"
            if approval.is_operator_acceptance
            else f"reviewer {contract.reviewer}"
        )
        return block(
            contract,
            approval,
            "approval_head_mismatch",
            f"{acceptance_actor} covers head {approval.approved_head_sha} but the PR "
            f"head is {head_oid}; this exact commit was never accepted",
            head_oid=head_oid,
        )
    pr_number = normalize_pr_number(pr.get("number"))
    if pr_number != approval.approved_pr_number:
        return block(
            contract,
            approval,
            "approval_pr_mismatch",
            f"approval covers PR #{approval.approved_pr_number} but this decision is "
            f"about PR #{pr_number if pr_number is not None else pr.get('number')!r}",
            head_oid=head_oid,
        )
    if approval.approved_base_branch != str(pr.get("baseRefName") or "").strip():
        return block(
            contract,
            approval,
            "approval_base_mismatch",
            f"approval expects base {approval.approved_base_branch!r} but the PR "
            f"targets {str(pr.get('baseRefName') or '')!r}",
            head_oid=head_oid,
        )
    if approval.approved_head_branch and approval.approved_head_branch != expected_branch:
        return block(
            contract,
            approval,
            "approval_head_branch_mismatch",
            f"approval covers head branch {approval.approved_head_branch!r} but the "
            f"canonical task branch is {expected_branch!r}",
            head_oid=head_oid,
        )

    if str(pr.get("state") or "").strip().upper() == "MERGED":
        merged_at = parse_timestamp(pr.get("mergedAt"))
        if merged_at is None:
            return block(
                contract,
                approval,
                "merge_timestamp_unknown",
                "PR reports MERGED without a parseable mergedAt; cannot prove the "
                "merge followed the approval",
                head_oid=head_oid,
            )
        if merged_at < approval.approved_at:  # type: ignore[operator]
            return block(
                contract,
                approval,
                "merged_before_approval",
                f"PR merged at {pr.get('mergedAt')} before the approval at "
                f"{approval.approved_at_text}; the delivery was never reviewed before landing",
                head_oid=head_oid,
            )

    if head_committed_at is None:
        return block(
            contract,
            approval,
            "pr_head_timestamp_unknown",
            f"{commit_problem}; cannot prove the approval covers head {head_oid}",
            head_oid=head_oid,
        )

    approved_at = approval.approved_at
    assert approved_at is not None  # guarded by approval.present
    if head_committed_at > approved_at:
        return block(
            contract,
            approval,
            "head_changed_after_approval",
            f"head {head_oid} was committed at {head_committed_at.isoformat()} after the "
            f"approval at {approval.approved_at_text}; the exact reviewed head no longer exists",
            head_oid=head_oid,
        )

    reference = now or datetime.now(timezone.utc)
    if (approved_at - reference).total_seconds() > CLOCK_SKEW_SECONDS:
        return block(
            contract,
            approval,
            "approval_timestamp_not_credible",
            f"approval timestamp {approval.approved_at_text} is in the future relative to {reference.isoformat()}",
            head_oid=head_oid,
        )

    if auto_merge["outlived_head"]:
        # PR #4227's shape: merge authority granted for an older commit is
        # still armed against the head standing now.  Approval of this head
        # does not retroactively legitimise that request.
        return block(
            contract,
            approval,
            "auto_merge_request_outlived_head",
            f"an auto-merge request enabled at {auto_merge['enabled_at']} predates head "
            f"{head_oid} committed at {head_committed_at.isoformat()}; GitHub would land a "
            "head that the request never covered. Revoke it and merge the exact head",
            head_oid=head_oid,
        )

    return GateDecision(
        task_id=contract.task_id,
        policy=contract.policy,
        allow_merge=True,
        allow_auto_merge=False,
        reason=(
            "exact_head_operator_accepted"
            if approval.is_operator_acceptance
            else "exact_head_approved"
        ),
        detail=(
            (
                f"Human/Ops recorded a distinct operator exact-head acceptance for "
                f"{contract.task_id} at {approval.approved_at_text}, bound to "
                f"PR #{approval.approved_pr_number} head {approval.approved_head_sha} "
                f"onto {approval.approved_base_branch}; that is exactly the head "
                "standing now"
            )
            if approval.is_operator_acceptance
            else (
                f"reviewer {contract.reviewer} approved {contract.task_id} at "
                f"{approval.approved_at_text}, bound to PR #{approval.approved_pr_number} "
                f"head {approval.approved_head_sha} onto {approval.approved_base_branch}; "
                "that is exactly the head standing now"
            )
        ),
        head_oid=head_oid,
        approved_at=approval.approved_at_text,
        # A gated task never merges through `--auto`, so even on the approved
        # path any standing auto-merge request is revoked before the exact-head
        # merge rather than left armed for the next push.
        revoke_auto_merge=bool(auto_merge["present"]),
        contract=contract.as_dict(),
        approval=approval.as_dict(),
        auto_merge_request=auto_merge,
    )


def gate_for_task(
    task_id: str,
    pr: Mapping[str, Any] | None,
    *,
    status_root: Path | str | None = None,
    dev_branch: str = DEFAULT_DEV_BRANCH,
    task_branch_prefix: str = DEFAULT_TASK_PREFIX,
    state: Mapping[str, Any] | None = None,
    events: Iterable[Mapping[str, Any]] | None = None,
    now: datetime | None = None,
) -> GateDecision:
    contract = load_task_contract(task_id, status_root=status_root, state=state)
    approval = None
    if contract.policy == POLICY_REVIEW_BEFORE_MERGE:
        approval = load_approval_record(
            task_id,
            status_root=status_root,
            events=events,
            not_before=pr_head_committed_at(pr)[0] if pr else None,
        )
    return evaluate_gate(
        contract,
        approval,
        pr,
        dev_branch=dev_branch,
        task_branch_prefix=task_branch_prefix,
        now=now,
    )


def select_open_pr(prs: Sequence[Mapping[str, Any]]) -> tuple[Mapping[str, Any] | None, str]:
    """Pick the single open PR for a task branch, or refuse the ambiguity."""

    candidates = [item for item in prs if isinstance(item, Mapping)]
    if not candidates:
        return None, "no_pr"
    if len(candidates) > 1:
        numbers = ", ".join(f"#{item.get('number')}" for item in candidates)
        return None, f"ambiguous_prs:{numbers}"
    return candidates[0], ""


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _read_pr_payload(source: str) -> Mapping[str, Any]:
    if source == "-":
        text = sys.stdin.read()
    else:
        text = Path(source).read_text(encoding="utf-8")
    payload = json.loads(text)
    if isinstance(payload, list):
        selected, problem = select_open_pr(payload)
        if problem:
            raise TaskReviewGateError(f"cannot select a single PR: {problem}")
        payload = selected
    if not isinstance(payload, Mapping):
        raise TaskReviewGateError("PR payload must be a JSON object")
    return payload


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Canonical review-before-merge gate for Pantheon task PRs.",
    )
    parser.add_argument("--status-root", type=Path, default=None)
    parser.add_argument("--dev-branch", default=DEFAULT_DEV_BRANCH)
    parser.add_argument("--task-branch-prefix", default=DEFAULT_TASK_PREFIX)
    parser.add_argument("--json", action="store_true", help="Emit the full decision as JSON.")
    sub = parser.add_subparsers(dest="command", required=True)

    policy = sub.add_parser("policy", help="Print the merge policy for a task.")
    policy.add_argument("task_id")
    policy.add_argument("--json", dest="json_after", action="store_const", const=True, default=None)

    check = sub.add_parser("check", help="Decide whether an exact PR head may merge.")
    check.add_argument("task_id")
    check.add_argument("--pr-json", required=True, help="Path to `gh pr view --json ...` output, or - for stdin.")
    check.add_argument("--json", dest="json_after", action="store_const", const=True, default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    # `--json` is accepted on either side of the subcommand.
    args.json = bool(args.json or getattr(args, "json_after", None))

    if args.command == "policy":
        try:
            contract = load_task_contract(args.task_id, status_root=args.status_root)
        except TaskReviewGateError as exc:
            # Fail closed: an unusable invocation must not unlock auto-merge.
            print(POLICY_REVIEW_BEFORE_MERGE)
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(contract.as_dict(), indent=2, sort_keys=True))
        else:
            print(contract.policy)
            if contract.declaration_detail:
                print(f"note: {contract.declaration_detail}", file=sys.stderr)
        return 0

    try:
        pr = _read_pr_payload(args.pr_json)
    except (OSError, json.JSONDecodeError, TaskReviewGateError) as exc:
        print(json.dumps({"allow_merge": False, "reason": "pr_payload_unreadable", "detail": str(exc)}))
        return 2

    decision = gate_for_task(
        args.task_id,
        pr,
        status_root=args.status_root,
        dev_branch=args.dev_branch,
        task_branch_prefix=args.task_branch_prefix,
    )
    if args.json:
        print(json.dumps(decision.as_dict(), indent=2, sort_keys=True))
    else:
        verdict = "allow" if decision.allow_merge else "block"
        print(f"{verdict} {decision.task_id} policy={decision.policy} reason={decision.reason}")
        print(f"  {decision.detail}")
    return 0 if decision.allow_merge else 1


if __name__ == "__main__":
    raise SystemExit(main())
