# Governance Service — API Contract

Last updated: 2026-07-13
Status: canonical API contract for BP5-SVC-003
Owner: Claude
Reviewer: Codex

---

## Purpose

This document is the authoritative contract for the `services/governance/`
deployable service.  It supersedes any previous ad-hoc governance API
descriptions in L3 supporting docs.

The governance service exposes the **ApprovalDecision** lifecycle as a
first-class deployable HTTP API.  Promotion, deployment-plan creation, and
evolution-decision follow-through flows **must** cite this service instead of
maintaining local approval fallbacks.

It also owns the canonical read models for **FreezeOrder** governance
quarantines and rollback request/outcome records.  Freeze and rollback remain
separate objects: a freeze changes future deployability, while a rollback is
an operational mitigation whose RuntimeBinding effects remain owned by the
Rollback Controller and Runtime Manager.

---

## Service Boundary

| Concern | Owner |
|---|---|
| ApprovalDecision propose / review / decide / revoke | **Governance Service** (this service) |
| Write-authority matrix (who may decide at which risk level) | **Governance Service** |
| Audit log (append-only, append on every state change) | **Governance Service** |
| FreezeOrder quarantine record | **Governance Service** |
| Rollback request/outcome read model | **Governance Service** |
| DeploymentPlan creation | `services/deployment/` (BP5-SVC-004) |
| RuntimeBinding writes | Execution Plane / Runtime Manager |
| EvolutionDecision lifecycle | `services/evolution/` (BP5-SVC-012) |

---

## Routes

### `POST /api/governance/approvals`
Propose a new ApprovalDecision.

**Request body** (`ProposeApprovalRequest`):
```json
{
  "decision_id":    "apv-<optional>",
  "target_type":    "registry_entry | strategy_spec | strategy_workshop | model_artifact | allocation_policy | persona_capital_binding | evolution_proposal",
  "target_id":      "<artifact or object ID>",
  "target_version": "<version string>",
  "risk_level":     "low | medium | high | critical",
  "capital_pool_id": "<optional>",
  "persona_id":      "<optional>"
}
```

**Response** (`201 Created`): `ApprovalDecisionResponse` with `decision_state = "proposed"`.

**Errors**:
- `409 Conflict` — `decision_id` already exists
- `422 Unprocessable Entity` — structural validation failure

**Lesson-derived rule proposals (LESSON-RULE-PROPOSALS-20261113)**: `target_type` may also be
`lesson_gate_check_proposal` (a validation-gate check for the research gate owner) or
`pool_policy_parameter_proposal` (a pool-policy parameter). They are pending decision records only:
approving one never changes a gate, pool policy, execution, risk limit or capital limit; the owning
service applies an approved decision through its own route. Propose-time rules (`422` otherwise):
`risk_level` is `high` or `critical` (so an `automated_gate` cannot decide), `persona_id` is set, and
`subject` carries `proposal_kind` (`gate_check` or `pool_policy`, matching the target type),
`lesson_ids` (comma-joined endorsed lesson ids), `case_file_id` and `proposal_digest`. The persona owner
route `POST /api/personas/{persona_id}/lesson-rule-proposals` is the only producer; harness patches
from the same route go through the existing harness pipeline instead.

**Trade-lesson candidate endorsement approvals (TRADE-LESSON-ORIGINAL-GOVERNANCE-REVIEW-20261203)**:
`target_type` may be `trade_lesson_candidate` for a human-initiated endorsement review of a
qualifying sensitive or canary/live trade lesson candidate (never mislabeled as an already endorsed
rule proposal or strategy asset). It is a pending decision record only: proposing or approving one
never endorses, merges, or deploys anything by itself; Memory re-reads and validates the exact
decided approval before endorsing or merging the candidate. Propose-time rules (`422` otherwise):
`persona_id` is set, `risk_level` is `medium`, `high`, or `critical` (so an `automated_gate` cannot
decide), and any `subject` fields supplied (`purpose=trade_lesson_endorsement`,
`lesson_candidate_id`, `reflection_version`, `persona_id`) must match `target_id`, `target_version`,
and `persona_id`. Operators (`operator`) or `approval_proposer` may propose and read back within
their tenant; authorized human reviewers decide through `/review` and `/decide` under the existing
write-authority matrix.

---

### `GET /api/governance/approvals`
List decisions.  Supports filters: `target_type`, `target_id` (single, comma-separated,
or repeated, up to 256), `target_version` (single, comma-separated, or repeated, up to 256),
`target_ref` (repeated `<target_id>@<target_version>` exact pair filter, up to 256),
`persona_id`, `decision_state`, `decision_id`, `risk_level`, and optional bounded row cap
`limit` (`1..500`).  Returns most-recent first.  When `limit` is supplied, the owner enforces
the cap in SQL and sets `X-Pantheon-Approvals-Limit` and `X-Pantheon-Approvals-Truncated`
(`true` or `false`) so bounded readers never mistake truncation for absence of decisions.
Without `limit`, returns every matching decision of the target, including expired, rejected,
revoked and superseded ones (history is never deleted).  Consumers that bound a candidate
read count only current decisions; see `approval_authority.bound_candidate_history`.

---

### `GET /api/governance/approvals/latest-approved`
Return the most-recent `decided` + `approved` decision for a target.

**Query params**: `target_type`, `target_id` (both required).

**Response**: `ApprovalDecisionResponse` or `null` (HTTP 200 either way).

This is the primary read path for downstream services that need to verify
canonical approval before creating a `DeploymentPlan` or executing an
evolution follow-through.

---

### `GET /api/governance/approvals/{decision_id}`
Retrieve a single decision by ID.

**Errors**: `404 Not Found`

---

### `GET /api/governance/freeze-orders`
List canonical FreezeOrder records.  Supports exact-match `status` and
`scope` filters and returns most-recent records first.  A healthy empty store
returns `200 []`.

Dev/local storage is `GOVERNANCE_DATA_DIR/freeze_orders.json`.  Enforced
Postgres posture uses `governance.freeze_orders` by default.

### `GET /api/governance/freeze-orders/{freeze_order_id}`
Retrieve one FreezeOrder record.  Returns `404` when it does not exist.

### `POST /api/governance/freeze-orders`
Record or update a canonical FreezeOrder record with audit fields.

**Request body**:
```json
{
  "freeze_order_id": "freeze-123",
  "status": "active",
  "scope": "persona",
  "target_id": "persona-alpha",
  "actor": "admin",
  "identity": "op-user",
  "source_command_id": "cmd-123",
  "reason": "Evolution sweep freeze."
}
```

### `GET /api/governance/rollbacks`
List canonical rollback request/outcome records.  Supports exact-match
`runtime_id`, `action_type`, and `status` filters and returns most-recent
records first.  A healthy empty store returns `200 []`.

This surface is an audit/read model.  It does not give governance authority
to modify RuntimeBinding or position lineage; those writes remain with the
Rollback Controller and Runtime Manager.

Dev/local storage is `GOVERNANCE_DATA_DIR/rollbacks.json`.  Enforced Postgres
posture uses `governance.rollbacks` by default.

### `GET /api/governance/rollbacks/{rollback_id}`
Retrieve one rollback record.  Returns `404` when it does not exist.

### `POST /api/governance/rollbacks`
Record or update a canonical Rollback record with audit fields.

**Request body**:
```json
{
  "rollback_id": "rollback-123",
  "runtime_id": "runtime-alpha",
  "action_type": "replace",
  "status": "completed",
  "actor": "reviewer",
  "identity": "op-user",
  "source_command_id": "cmd-123"
}
```

---

### `POST /api/governance/approvals/{decision_id}/review`
Accept review: `proposed → under_review`.

**Request body** (`AcceptReviewRequest`):
```json
{
  "actor_role": "<ActorRole>",
  "actor_id":   "<actor identifier>"
}
```

**Authorization**: `actor_role` must be permitted for the decision's
`risk_level` per the write-authority matrix.

**Errors**: `400 Bad Request` — wrong state or unauthorized role.

---

### `POST /api/governance/approvals/{decision_id}/decide`
Record outcome: `under_review → decided`.

**Request body** (`DecideRequest`):
```json
{
  "actor_role":     "<ActorRole>",
  "outcome":       "approved | rejected | approved_with_conditions",
  "rationale":     "<required>",
  "actor_id":      "<required actor identifier>",
  "conditions":    ["<required when outcome = approved_with_conditions>"],
  "evidence_refs": [{"ref_type": "...", "ref_id": "...", "storage_ref": {...}}]
}
```

**Authorization**: `actor_role` must be permitted for the decision's
`risk_level` per the write-authority matrix.

**Errors**: `400 Bad Request` — wrong state, unauthorized role, missing conditions, etc.

Nonempty `conditions` require `outcome=approved_with_conditions`; `approved`
and `rejected` cannot carry conditions. Conditional outcomes require at least
one condition, and every condition must contain non-whitespace text. Invalid
combinations return 400 without persisting a decision change, receipt or audit
event. Conditional decisions retain their terms on exact readback and replay;
they cannot authorize downstream use through the shared approval reader.

Proposal `target_id`, `target_version`, and any explicit `decision_id` must
contain non-whitespace text (422 otherwise). Owner validation also runs before
decision, receipt and audit writes; rejection rolls back the entire command,
including its temporary receipt reservation. A corrected command may therefore
reuse the rejected command's idempotency key.

---

### `POST /api/governance/approvals/{decision_id}/revoke`
Revoke a decided decision.

**Request body** (`RevokeRequest`):
```json
{
  "actor_role": "risk_owner | governance_committee",
  "actor_id":   "<actor identifier>"
}
```

**Authorization**: only `risk_owner` and `governance_committee` may revoke.

**Errors**: `400 Bad Request` — wrong state or unauthorized role.

---

### `GET /api/governance/write-authority`
Return the write-authority matrix as a structured response.

**Response** (`WriteAuthorityResponse`):
```json
{
  "matrix": [
    {"risk_level": "low",      "authorized_roles": ["governance_reviewer", "automated_gate"], "revoke_roles": [...]},
    {"risk_level": "medium",   "authorized_roles": ["governance_reviewer", "risk_owner"],     "revoke_roles": [...]},
    {"risk_level": "high",     "authorized_roles": ["risk_owner", "governance_committee"],    "revoke_roles": [...]},
    {"risk_level": "critical", "authorized_roles": ["governance_committee"],                  "revoke_roles": [...]}
  ],
  "description": "..."
}
```

---

### `GET /api/governance/audit`
Return recent audit events.  Filtered by `decision_id` if provided.
Returns most-recent first.  Default `limit = 100`, max `1000`.

---

### `GET /health`
Liveness probe.  Returns `{"status": "ok", "service": "governance"}`.

---

## ApprovalDecision State Machine

```
proposed → under_review → decided → [revoked | superseded]
                        → canceled  (future)
```

Where `decided` carries a `decision` outcome of
`approved | rejected | approved_with_conditions`.

State transitions enforced by the service:
- `proposed → under_review` via `/review`
- `under_review → decided` via `/decide`
- `decided → revoked` via `/revoke`

---

## Write-Authority Matrix

| Risk level | Authorized roles (decide) | Revoke roles |
|---|---|---|
| `low`      | governance_reviewer, automated_gate  | risk_owner, governance_committee |
| `medium`   | governance_reviewer, risk_owner      | risk_owner, governance_committee |
| `high`     | risk_owner, governance_committee     | risk_owner, governance_committee |
| `critical` | governance_committee                 | risk_owner, governance_committee |

Source: `services/governance/write_authority.py`.
Platform-layer mirror: `services/control-plane/governance/approval_decision.py` (OWNER_MATRIX).

---

## Audit Events

Every state transition appends a JSON event to `$GOVERNANCE_DATA_DIR/audit.jsonl`
and (when `GCP_PROJECT_ID` is set) to Firestore collection `governance_audit`.

| Event type | When |
|---|---|
| `approval_decision_created`      | Decision proposed |
| `approval_decision_state_changed`| Review accepted |
| `approval_decision_decided`      | Outcome recorded |
| `approval_decision_revoked`      | Decision revoked |

---

## Storage

Dev/local posture stores each owned dataset in a separate JSON file under
`GOVERNANCE_DATA_DIR`:

| Dataset | JSON store | Postgres owner table |
|---|---|---|
| Approval decisions | `approval_decisions.json` | `governance.approval_decisions` |
| Freeze orders | `freeze_orders.json` | `governance.freeze_orders` |
| Rollback request/outcome records | `rollbacks.json` | `governance.rollbacks` |

`GOVERNANCE_STORE_BACKEND=json|postgres` selects the persistence posture for
all three datasets.  Postgres uses `GOVERNANCE_STORE_DSN` or `DATABASE_URL`;
the two new table names may be overridden with
`GOVERNANCE_FREEZE_ORDER_STORE_TABLE` and `GOVERNANCE_ROLLBACK_STORE_TABLE`.
The JSON files remain the dev rollback path, not a BFF-owned source of truth.

---

## Acceptance Criteria (BP5-SVC-003)

- [x] Approval objects are proposed, reviewed, decided, and revoked through
      one canonical HTTP API (`services/governance/main.py`)
- [x] Decision writes are enforced by the write-authority matrix; unauthorized
      roles receive HTTP 400
- [x] Every state transition is recorded in the append-only audit log
- [x] Downstream services (deployment planner, evolution controller) can call
      `GET /api/governance/approvals/latest-approved` as the single approval
      read path instead of maintaining local fallbacks
- [x] Unit tests cover the full lifecycle, authorization enforcement, revoke,
      and audit log growth (`test_governance_api.py`)
- [x] HTTP smoke test verifies all routes against a live server (`smoke_test.py`)

---

## Related L1 Policy Documents

- `BINDING_AND_DEPLOYMENT_SEMANTICS.md` — approval as prerequisite for DeploymentPlan
- `EVOLUTION_REVIEW_AND_THRESHOLDS.md` — approval authority by risk level and evolution type

---

## Dependencies

None.  `BP5-SVC-003` is a root task and does not depend on other Phase 5
service tasks.

Downstream tasks that depend on this service being complete:
- `BP5-SVC-004` — DeploymentPlan planner (cites approval_decision_id)
- `BP5-SVC-005` — Deployment orchestration saga
- `BP5-SVC-012` — EvolutionDecision governance read path
- `BP5-SVC-015` — BFF snapshot/fallback removal
- `BP5-WB-003`  — Governance Workbench packetization

## First-release approval authority (GOV-APPROVAL-AUTHORITY-PREREQUISITE-001)

All mounted `/api/governance/approvals` propose/review/decide/revoke and
GET/list/latest-approved operations verify JWTs through `runtime_auth_inbound`.
Configure the Governance-specific JWT secret or existing JWKS/OIDC settings,
expected issuer and audience. The verified `sub`, `tenant_id`, roles and finite
future `exp` are mandatory. Generic BFF/runtime credentials and asserted body or
header roles are not approval authority. A scoped `approval_reader` can read;
`approval_proposer` or an ordinary authenticated `operator` can propose a complete
pending proposal for its own tenant and `owner_user_id` and read it back; `operator`
never decides. Decision/revocation roles use the single matrix
in `write_authority.py`, including low-risk `automated_gate`. `decide` on a
`proposed` decision performs `accept_review` then the vote inside the same
`execute_command` callback/CAS (no separate `/review` hop); a proposer cannot vote
its own action target and a multi-vote target stays `under_review` until enough
distinct deciders approve. Human promotion
MFA and distinct-actor gates remain separately enforced.

Each mutation requires `Idempotency-Key` and integer `expected_version` (0 for
proposal, then the last exact GET's version). Proposal `owner_user_id` and
`tenant_id`, and command `actor_id`/`actor_role`, must match verified claims.
Unknown or other-tenant IDs return 404. Reusing a key with different content,
a stale base or competing decision returns 409. Additional body authority fields
are rejected. PostgreSQL decision, original scoped receipt and audit event commit
in one foundation transaction; audit/receipt/commit failure returns 503 and rolls
back all three. Retrying returns the original version, event ID, time and body,
even if later commands changed the current decision. There is no separate
ApprovalDecision event bus/outbox publisher; its canonical audit is atomic.

`approval_authority.ApprovalReader` is the common read-only exact-ID transport.
It rejects redirects, non-JSON, malformed/unavailable responses and ID mismatch.
`ApprovalEvidence.require_valid` requires unconditional decided approval,
authorized actor/risk, owner provenance, no revocation/supersession, and a valid
future expiry. Consumers bind tenant, target type/ID/version and applicable
candidate/proof digests on every new use. GET can return a revoked decision for
truthful diagnostics; latest-approved filters through the same validity policy.

Overlay handoff: propose with the canonical Registry ID, `target_type=registry_entry`,
its exact version/checksum as `candidate_digest`, a finite `expires_at`, and the
verified tenant/owner. Review and decide using their returned versions and
independently authorized principals. Pass only `decision_id` to Registry advance,
with candidate base state/version/updated_at and a scoped command key. Read back
Registry's immutable artifact/checksum and `approval_evidence`. Persona training
targets instead use `target_type=persona_training_target`, Persona ID, generation
as a string version, session ID, candidate digest and proof digest;
`approval_decision_ref` is the exact decision ID. This contract enables the
existing Overlay owner to connect after accepted delivery; it is not hosted or
provider/MFA authorization.

## Current Approval Policy Scope and Known Integration Gaps (BFF-HUMAN-GATE-TESTS-POLICY-20261006)

By local operator decision (2026-10-06), existing governance approval semantics remain unchanged. The current policy scope, live guarantees, and known BFF integration gaps are recorded here for contractual truth:

### 1. Current Approval Policy Scope

- **Proposer self-decision blocking**:
  Proposer self-decision (`decider must not be the proposer`, verified by comparing the effective actor ID against `owner_user_id` in `approval_decision.py` ~406-408) is enforced **only** for the 6 listed subject-bound targets in `services/governance/approval_targets.py` (`SUBJECT_FIELDS`):
  1. `rebalance_apply`
  2. `capital_pool_activation`
  3. `capital_binding_activation`
  4. `persona_lifecycle_transition`
  5. `evolution_execute`
  6. `paper_canary_candidacy` (record-only nomination added 2026-11-12)
  Non-action target types (such as general artifacts, registry entries, or review objects) do not enforce proposer self-decision blocking at the governance decision layer.

- **Multi-decider requirements**:
  Two distinct deciders (`required_deciders` in `approval_targets.py` ~60-65 and `approval_decision.py` ~421) are required **only** for capital or rebalance action targets where `subject.risk_direction == "increase"`:
  - `capital_pool_activation` (with `risk_direction == "increase"`)
  - `capital_binding_activation` (with `risk_direction == "increase"`)
  - `rebalance_apply` (with `risk_direction == "increase"`)
  All other approval targets and risk directions require only a single authorized decider.

- **Decision Expiration (`expires_at`)**:
  In the generic governance decision API (`approval_decision.py` ~441), `expires_at` is supplied directly by the decider in `DecideRequest`. Generic governance does not enforce a server-side cap on `expires_at`; only dev paper approvals are capped at 24 hours (`PAPER_APPROVAL_MAX_TTL = timedelta(hours=24)` in `services/governance/paper_approval_scope.py` ~319).

- **Paper capital operations bypass of owner approval and separation of duties**:
  Capital operations classified as paper (`is_paper_operation` in `services/capital/capital_guard.py` ~218-224, introduced by commit `1dc7c6093` / task `CAPITAL-GUARD-KERNEL-001`) return early after the optional pool risk policy check (`_require_risk_policy`, evaluated only when `pool.risk_policy_ref` is set), skipping safe mode (`_require_safe_mode`) and approval (`_require_approval`). As a result, no owner approval and no separation between proposer and approver is enforced for paper operations.
  - In `services/capital/capital_guard.py` (~218-224), `is_paper_operation` verifies that the operation belongs to a paper execution context (`capital_pool_activation`, `capital_binding_activation`, or `rebalance_apply`); once satisfied, owner approval is bypassed entirely.
  - In `services/capital/main.py` (~1268-1273), paper allocation policy evaluation (`evaluate_allocation_policy`) requires the caller to hold the operator role, requires the paper environment (`lineage.paper_environment_allowed`), and requires `promotion_review_id` to be non-empty; none of these three checks is an owner approval or a distinct-actor check.
  - In BFF, commit `eedff5c20` (`eedff5c200f23d30421776683bf199ea3939ba1e`, task `BFF-CAPITAL-FORWARD-002`, 2026-10-01) deleted `paper_simulation_authority` and `PAPER_SIMULATION_APPROVAL_APPLY_NOT_DISTINCT` checks in `services/control-plane/bff/command_adapters/preconditions.py` and placed `CommandType.APPROVED_APPLY` under `owner_verifies_approval`, delegating approval validation to the Capital owner service.
  Per the 2026-10-06 operator decision (re-affirmed by the 2026-10-08 operator instruction), this approval policy stays as is: this behavior is intentionally preserved unchanged, its contractual scope is documented here, and no two-man or self-approval rules are enforced for paper operations.

### 2. Known BFF Integration Gaps (Revoke)

- **Self-revoke check field mismatch**:
  BFF's precondition check for human gate anti-self-approval (`services/control_plane/bff/command_adapters/preconditions.py` ~149-159) reads requester identifiers only from `_HUMAN_GATE_REQUESTER_FIELDS` (`requester_id`, `requesterId`, `requested_by`, `requestedBy`, `submitted_by`, `submittedBy`, `created_by`, `createdBy`, `created_by_id`). However, governance approval records carry the proposer identity in `owner_user_id`. Because `owner_user_id` is omitted from `_HUMAN_GATE_REQUESTER_FIELDS`, a proposer submitting a revoke command for their own governance approval in BFF bypasses the BFF self-revoke check and receives HTTP 202 instead of HTTP 403 `HUMAN_GATE_SELF_APPROVAL_FORBIDDEN`.

- **Revoke route namespace mismatch**:
  BFF's governance command adapter (`services/control_plane/bff/command_adapters/governance_adapter.py` ~167) forwards revoke commands by sending `POST` to `/api/governance/human-gates/{target_gate_id}/revoke` (under the deprecated `human-gates` namespace). The canonical governance approval revoke route hosted by the Governance service is `POST /api/governance/approvals/{decision_id}/revoke` (`services/governance/main.py` ~1588).


## Paper → canary candidacy (PAPER-CANARY-PROMOTION-PROPOSAL-20261112)

`paper_canary_candidacy` is a record-only target. The evaluator proposes it at
quarter close; the existing Human Inbox shows a pending approval and
`POST /bff/approvals/{decision_id}/decide` records the human decision. It needs
one authorized decider distinct from the proposer. The subject binds
`persona_id`, `from_stage=paper`, `to_stage=canary_candidate`, `quarter`,
`ranking_snapshot_id`, and `proposal_content_digest` (SHA256), with the factual
rule summary and optional agent rationale. Target ID, target version and digest
must match the subject even at proposal admission.

The producer persists its full request before submission. Decision identity and
idempotency key bind tenant + quarter, independent of agent text or a later
snapshot, so retry, catch-up, rejection and restart cannot create a second
proposal for that quarter. Content drift on replay fails closed.

No lifecycle, Capital, rebalance or runtime consumer accepts this target.
Approval grants candidacy only and rejection records the refusal. Real-capital
canary entry remains a separate future delivery after production opens.

## Paper-ladder persona lifecycle grant (GOVERNANCE-PAPER-GRANT-PERSONA-LIFECYCLE-20261115)

Operator decision 2026-11-15 (transcript
`/home/chloe_ong_dev_cctech_support_com/.claude/projects/-home-chloe-ong-dev-cctech-support-com-code-pantheon/b1134a03-3943-4f96-86d7-19e3d4aab6a5.jsonl`
line 11873, 10:25:40.843Z, uuid `6a795cd3-bb88-461f-9d9b-441be81526a7`, answer 「paper 自動核准」):
the dedicated dev paper automated gate (`pantheon-dev-paper-provisioner`) may review and decide
`persona_lifecycle_transition` decisions for exactly `research_only → consultable` and
`consultable → paper_owner`.

* **Explicit grant content.** Only a mounted `GOVERNANCE_DEV_PAPER_GRANT_FILE` whose whole content is
  `enabled;persona_lifecycle=paper_ladder;proposer=<subject>` widens the grant. Plain `enabled` and an unmounted
  grant behave exactly as before (the gate still denies every lifecycle decision); a malformed content, an
  unsafe file or the gate's own subject as proposer disables the principal (fail closed).
* **Every review/decide rechecks** (inside the owner CAS): environment is `dev` (paper), tenant, low risk,
  the decision owner equals the named proposer and differs from the gate, the subject names the persona and one
  of the two transitions, expiry is within 24h, and the persona has exactly one active paper capital binding
  (Capital `GET /api/bindings`) and exactly one active paper runtime binding (Runtime Manager
  `GET /api/runtime-bindings`) with matching persona, tenant, pool and binding identities. Owner reads use
  `GOVERNANCE_CAPITAL_BASE_URL`/`GOVERNANCE_CAPITAL_SERVICE_TOKEN[_FILE]` and
  `GOVERNANCE_RUNTIME_MANAGER_BASE_URL`/`GOVERNANCE_RUNTIME_MANAGER_SERVICE_TOKEN[_FILE]`; an unreadable owner is
  `503`, a missing or inconsistent binding is `403` with a readable reason. No role bypass exists.
* **Evidence.** The decision record carries an `audit_log_entry` evidence ref whose `ref_id` is the grant id
  (`dev-paper-grant:persona-lifecycle-paper-ladder:<digest>`) and whose note lists the verified capital binding,
  pool, runtime binding and deployment plan. The decision is stamped with the exact dev paper
  `authorization_scope`, so a consumer must present the paper usage context.
* **Limit.** The paper ladder only. `live_owner`, canary, live, `frozen`, `retired` and every other transition stay
  with the operator; registry, capital, canary and live behaviour of the existing grant is unchanged.

### Paper pool risk-policy widening (PAPER-RISK-POLICY-GATE-PER-PLAN-20261124)

Operator decision P-4 (「paper 自動核准」) applied to pool risk policy. The grant content may add
`;risk_policy=paper_pool;risk_proposer=<subject>` (a half pair, another value or the gate's own subject widens
nothing and disables the principal). When present the gate may review and decide a `capital_pool_activation`
proposal owned by the named proposer: dev only, tenant, low risk, pool identity consistent, expiry within 24h,
stamped with the dev paper `authorization_scope` (paper, capital scale 0). Approval additionally requires the
proposal subject to carry a risk-officer draft (policy and provenance) whose gross, net, leverage, single-name and
cash-reserve limits are finite, positive and inside the operator outer bounds (`PANTHEON_PAPER_RISK_PROFILE_BOUNDS`,
default `low`: gross_limit <= 2.0 and max_leverage <= 2.0 (operator decision 2026-11-07), single name <= 0.20 and cash reserve >= 0.10 (operator decision 2026-11-23); a `gross_limit` or `max_leverage` above its bound is refused naming field, value and bound; the Capital default and this mirror are identical); otherwise `422` names the failing field and only a
rejection can be recorded. The gate alone is a complete decider for a paper pool activation whatever its
`risk_direction`; any other decider set keeps the two-distinct-decider rule, so canary and live are unchanged.
The absent clause means no widening.

**Subject value type (PAPER-RISK-PROPOSAL-GOVERNANCE-CONTRACT-20261124).** `ProposeApprovalRequest.subject` is
`Dict[str, Any]`, widened from `Dict[str, str]` because the risk-policy proposal carries nested objects
(`risk_comparison`, `risk_officer_draft`); with string-only values every such proposal failed `422` on hosted dev.
Required subject fields (`approval_targets.SUBJECT_FIELDS`) must still be non-empty strings, so action-bound targets
are not loosened; stored string-only subjects (v1.0 proposals) read back unchanged. The paper gate is confined to
`risk_level=low` decisions: the three stored v1.0 proposals (`risk_level=medium`, no draft) answer `403` to the
gate's review and stay `proposed`; they are closed by the close-only route below (PAPER-RISK-SUPERSEDED-PROPOSAL-CLOSE-20261125),
never by a gate decision.

### `POST /api/governance/approvals/{decision_id}/close-superseded` (PAPER-RISK-SUPERSEDED-PROPOSAL-CLOSE-20261125)

Close-only authority for the paper automated gate (grant clause `risk_policy=paper_pool`). Body: `actor_role`
(`automated_gate`), `actor_id` (the verified subject), `expected_version`; no outcome, reason or superseding id is
accepted (`422`). Governance reads its own records and closes only when all hold: dev environment; the target is an
open (`proposed`/`under_review`) `capital_pool_activation` in the gate's tenant, proposed by the named risk proposer,
with `target_id == capital_pool_id` and no stage marker other than paper; and a decision on the same tenant and
pool is `decided` + `approved`, unconditional, unexpired, not revoked or superseded, decided by the gate with the
dev paper scope, owned by the same proposer, carrying a risk-officer draft with provenance, created after the
target and binding a different policy digest. Any failure is `403` (`409` when the target is not open); the route can
never approve, never touches a decided decision (so never the decision bound to the pool), and never changes limits,
bounds, TTL or who may approve. Result: `decision_state=superseded`, `superseded_by=<superseding decision id>`,
`rationale` names that id, `actor_id`/`actor_role` are the gate, existing votes (`metadata.approvals`) are kept
unchanged and nothing is deleted. The audit event is the generic `approval_decision_state_changed` (actor = the gate; the command carries `close_superseded`). The
coordinator calls it on repair/redraft/renewal and in the hourly reconcile pass (`renew_paper_risk_policy_approval`),
reporting a failed close without raising it.
