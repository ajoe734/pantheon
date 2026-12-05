# Original sensitive trade-lesson Governance review & endorsement

Task: `TRADE-LESSON-ORIGINAL-GOVERNANCE-REVIEW-20261203`. Owner: Antigravity.
Independent reviewer: Codex. Existing RC2 WP2.3 original human-only lesson
incident (Qinghe 4 and Chengchuan 5 paper candidates); consumes merged PR #8382
(`BFF-TRADE-LESSON-DECISION-ACTIONS-20261203`, merge `d012459b8`). Source
review/merge is pending. This packet does not claim deployment or hosted
acceptance.

## Summary of changes

1. **Governance target (`services/governance/models.py`,
   `services/control-plane/governance/approval_decision.py`,
   `services/governance/main.py`, `services/governance/contract.md`)**:
   - Added `TargetType.TRADE_LESSON_CANDIDATE = "trade_lesson_candidate"` for
     sensitive/promoted trade lesson endorsement review (distinct from endorsed
     rule proposals and strategy assets).
   - Propose-time rules (`422` otherwise): `persona_id` required,
     `risk_level` in `medium | high | critical` (so `automated_gate` can never
     decide), and any `subject` fields (`purpose=trade_lesson_endorsement`,
     `lesson_candidate_id`, `reflection_version`, `persona_id`) must match
     `target_id`, `target_version`, and `persona_id`.
   - Pure pending decision record only: proposing or approving one never
     endorses, merges, or deploys anything by itself.

   - Added bounded exact-target filtering on `GET /api/governance/approvals`:
     optional `target_id` (multi), `target_version` (multi), `target_ref`
     (`<target_id>@<target_version>` exact pairs), `persona_id`, and `limit`
     (`1..500`), enforced directly in PostgreSQL SQL with
     `X-Pantheon-Approvals-Truncated` and `X-Pantheon-Approvals-Limit` headers.

2. **Language-independent verifiable evaluation gates & owner DeploymentPlan
   verification (`services/persona/lesson_governance.py`)**:
   - Removed English substring magic-word checks (`approval`/`deployment` in
     free-text `reason`). Natural `zh-TW` and `en-US` rationales behave
     identically.
   - Added canonical verifiable owner checks (`requires_governance_approval`,
     `classify_governance_decision`, `select_candidate_governance_decision`,
     `governance_approval_errors`, `extract_deployment_plan_ref`,
     `deployment_plan_approval_errors`, `deployment_plan_errors`) validating
     real tenant, persona, `target_type=trade_lesson_candidate`, exact
     `target_id`/`target_version`, unexpired future `expires_at`, unconditional
     decided `approved` state, authoritative provenance, and genuine human role
     (`governance_reviewer`, `risk_owner`, `governance_committee`).
   - Preserved sample size, cross-regime, and `reflection_version` checks, and
     kept ordinary clean paper decisions free of extra prerequisites.
   - For `canary`/`live` promotion only (never required for paper endorsement):
     removed acceptance of unverified client strings and untyped
     `evidence_refs` (such as `evaluation_result`), and preserved the distinct
     lesson (`trade_lesson_candidate`) and deployment (`registry_entry`)
     Governance approval authorities. Only explicit `deployment_plan_ref`,
     Governance `metadata.deployment_plan_ref`, or genuinely typed
     deployment-plan evidence (`ref_type="deployment_plan"` or
     `ref_type="service_handoff"` with `storage_ref={kind:"deployment_plan",
     owner:"deployment"}`) identifies a plan, which MUST be resolved from the
     real Deployment owner (`GET /api/deployment/plans/{plan_id}`) and verified
     against both:
     - plan owner linkage: tenant, persona, non-`trade_lesson_candidate`
       Registry `artifact_type`/`artifact_id`/`artifact_version`, explicit
       `metadata.lesson_candidate_id` + `metadata.reflection_version` (and
       optional `metadata.lesson_approval_decision_id` / Governance-bound
       Registry refs when declared), target/current stage, approved/executing/
       executed status, non-superseded, unexpired schedule window, and rollback
       linkage; and
     - distinct deployment Governance approval: re-fetched from Governance by
       `DeploymentPlan.approval_decision_id` (must differ from the
       `trade_lesson_candidate` decision ID) and verified as a current,
       unrevoked, unexpired, human-approved `target_type="registry_entry"`
       decision matching `(tenant_id, artifact_id, artifact_version,
       capital_pool_id, persona_id)` and `canary`/`live` `ApprovalUsageContext`
       (both at `/decide` and at `/merge`).

3. **Memory ↔ Governance & Deployment owner wiring (`services/memory/main.py`)**:
   - Implemented the Pantheon Compose service-family Deployment origin
     resolution contract in `_deployment_base_url()`: explicit Deployment URL
     aliases (`PANTHEON_DEPLOYMENT_API_URL`, `PANTHEON_DEPLOYMENT_SERVICE_URL`,
     `DEPLOYMENT_API_URL`, `DEPLOYMENT_URL`) always take precedence (and an
     explicitly declared empty alias fails closed with
     `503 deployment_owner_unconfigured`); when no Deployment URL alias is
     declared and `_governance_base_url()` resolves the canonical internal
     compose Governance sibling (`http://governance:8082`, from Memory's native
     `docker-compose.yml` `PANTHEON_GOVERNANCE_AUTHZ_URL`), Memory resolves the
     trusted sibling Deployment owner origin `http://deployment:8095` on the
     shared `default` compose network (matching `service_family_contract.md`
     without modifying `docker-compose.yml` or guessing arbitrary hosts).
   - Reused existing Governance origin aliases including
     `PANTHEON_GOVERNANCE_AUTHZ_URL` (the hosted dev origin) and forwarded the
     already authenticated caller's verified JWT through `ApprovalReader` and
     `NoOwnerRedirect` (no new issuer, grant, broad token, or parallel state
     machine).
   - Human-initiated `POST /api/memory/trade-lessons/{id}/submit-review` for a
     qualifying sensitive or canary/live candidate (whether `proposed` or
     pre-existing `pending_review`) queries Governance, reuses existing
     pending/decided work for the exact `(tenant, persona, candidate,
     reflection_version)`, or creates one deterministic pending
     `trade_lesson_candidate` decision (`apv-tlc-...`) with stable idempotency
     and `409`-conflict recovery. No requests are filed automatically for the
     nine live candidates.
   - `decide(action="endorse")` and `merge` strictly verify the exact
     Governance approval (and owner-resolved `DeploymentPlan` via
     `PANTHEON_DEPLOYMENT_API_URL` for `canary`/`live`), eliminate
     `gov-approval-default` as claimed authority, and return distinct actionable
     errors (`governance_owner_unconfigured`, `governance_owner_unavailable`,
     `governance_authorization_denied`, `governance_approval_missing`,
     `governance_approval_pending`, `governance_approval_refused`,
     `governance_approval_expired`, `governance_approval_mismatch`,
     `governance_approval_human_required`, `governance_approval_invalid`,
     `deployment_owner_unconfigured`, `deployment_owner_unavailable`,
     `deployment_authorization_denied`, `deployment_plan_required`,
     `deployment_plan_not_found`, `deployment_plan_invalid`) without mutating
     the candidate.

4. **BFF journal actions and bounded exact-target readback
   (`services/control-plane/bff/trade_journal.py`)**:
   - Eliminated `"gov-approval-default"` from direct Memory forwarding.
   - Forwarded optional structured `approval_decision_id` /
     `governance_decision_id` / `decision_id` / `deployment_plan_ref`.
   - Returned distinct Governance decision reference/status alongside Memory's
     actual action receipt on `:submit-review` and `:decide`.
   - Enriched `GET /bff/personas/{persona_id}/trade-reflections` with bounded
     exact-target Governance lookup scoped at the owner to the displayed page's
     `(persona_id, target_id, target_version, target_ref)` set with
     `limit=256` and a hard 256 KiB response byte cap (1 HTTP call for pages up
     to 64 sensitive candidates; 0 calls for empty or clean-paper-only pages;
     never N+1). Row truncation (`X-Pantheon-Approvals-Truncated: true` or
     `>256` rows) and byte overflow (`>256 KiB`) fail closed as
     `status="unavailable"` (`governance_approvals_row_limit_exceeded` /
     `governance_approvals_response_too_large`), never false `not_requested`.
     Unrelated same-tenant history rows outside the page's exact target set are
     neither retained nor allowed to poison valid displayed candidates, while
     cross-tenant rows still fail closed (`invalid_governance_approval_scope`).

## Exact contract for `FE-TRADE-LESSON-DECISION-READBACK-20261203`

No new UI endpoints were added. Existing routes carry the exact fields below:

### 1. `POST /bff/personas/{persona_id}/trade-lessons/{lesson_id}:submit-review`

Request body (unchanged): `{"reason": "<non-empty zh-TW/en-US text>"}` with
`Idempotency-Key`.

Response (`202 Accepted`):
```json
{
  "data": {
    "receipt_id": "lesson-<CANDIDATE-ID>",
    "commandId": "lesson-<CANDIDATE-ID>",
    "action": "lesson.submit_review",
    "persona_id": "<PERSONA-ID>",
    "resource_id": "<CANDIDATE-ID>",
    "status": "accepted",
    "review_state": "pending_review",
    "receipt": null,
    "governance_decision_id": "apv-tlc-<32-hex>",
    "governance_decision": {
      "required": true,
      "status": "pending",
      "source": "governance_approvals",
      "decision_id": "apv-tlc-<32-hex>",
      "decision_state": "proposed",
      "decision": null,
      "target_type": "trade_lesson_candidate",
      "target_id": "<CANDIDATE-ID>",
      "target_version": "v1",
      "risk_level": "medium",
      "actor_id": null,
      "actor_role": null,
      "created_at": "<ISO-8601>",
      "decided_at": null,
      "expires_at": "<ISO-8601>",
      "version": 1,
      "endorsement_ready": false,
      "reused": false,
      "reason": null
    }
  },
  "meta": {
    "idempotent_replay": false,
    "audit": {
      "durable": true,
      "record_ref": "memory:trade-lesson:<CANDIDATE-ID>:pending_review",
      "governance_decision_id": "apv-tlc-<32-hex>"
    }
  }
}
```

### 2. `POST /bff/personas/{persona_id}/trade-lessons/{lesson_id}:decide`

Request body:
```json
{
  "reason": "<non-empty natural zh-TW or en-US rationale>",
  "decision": "endorsed | rejected | quarantined | endorse | reject | quarantine | expire",
  "approval_decision_id": "<optional; auto-resolved from Governance when omitted>",
  "deployment_plan_ref": "<required only for target_env canary/live>"
}
```

Response (`202 Accepted`):
- `data.receipt` is Memory's distinct persisted decision receipt
  (`operator_id`, `decided_at`, `action`, `reason`, `audit_receipt_id`, where
  `audit_receipt_id` equals the real Governance `decision_id` for sensitive
  endorsement or a unique Memory receipt UUID for ordinary actions — never
  `gov-approval-default`).
- For sensitive/promoted endorsement, `data.governance_decision` and
  `data.governance_decision_id` carry the verified Governance approval summary,
  and `meta.audit.governance_decision_id` carries the linked decision ID.
- Actionable denial codes (`403` / `503`):
  `governance_approval_missing`, `governance_approval_pending`,
  `governance_approval_refused`, `governance_approval_expired`,
  `governance_approval_mismatch`, `governance_approval_human_required`,
  `governance_approval_invalid`, `governance_authorization_denied`,
  `governance_owner_unconfigured`, `governance_owner_unavailable`.

### 3. `GET /bff/personas/{persona_id}/trade-reflections`

Each `data[i].lesson_candidates[j]` retains `id`, `lesson_candidate_id`,
`review_state`, `receipt`, and `memory_review` from PR #8382, and adds
`reflection_version`, `target_env`, and `governance_review`:
```json
"governance_review": {
  "required": true,
  "status": "not_requested | pending | approved | rejected | expired | revoked | superseded | conditional | unauthorized_actor | not_required | unconfigured | unauthorized | unavailable | unknown",
  "source": "governance_approvals",
  "decision_id": "apv-tlc-<32-hex> | null",
  "decision_state": "proposed | under_review | decided | revoked | superseded | null",
  "decision": "approved | rejected | approved_with_conditions | null",
  "target_type": "trade_lesson_candidate",
  "target_id": "<CANDIDATE-ID>",
  "target_version": "v1",
  "risk_level": "medium | high | critical | null",
  "actor_id": "<REVIEWER-ID | null>",
  "actor_role": "governance_reviewer | risk_owner | governance_committee | null",
  "created_at": "<ISO-8601 | null>",
  "decided_at": "<ISO-8601 | null>",
  "expires_at": "<ISO-8601 | null>",
  "version": 3,
  "endorsement_ready": true,
  "reason": null
}
```

FE can link directly to the Governance approval view via
`governance_review.decision_id` (and `data.governance_decision_id` from
`:submit-review`) and resume the exact candidate after reload without any
per-row Governance queries.

## Runtime budget

- **Cadence**: 100% explicit human/operator request driven; zero timers,
  recurring jobs, dispatchers, queues, or new persistent writers.
- **Bounded reads per reflection page**: at most 1 scoped Memory list + bounded
  exact-target Governance lookup
  (`GET /api/governance/approvals?target_type=trade_lesson_candidate&persona_id=...&target_id=...&target_version=...&target_ref=...&limit=256`,
  1 HTTP call for up to 64 distinct sensitive candidates on a page, hard 256-row
  and 256 KiB byte bounds, 0 Governance calls for empty or clean-paper-only
  pages; never per-row scans; overflow fails closed as `unavailable`, never
  false `not_requested`).
- **Per-candidate storage using present owners**:
  - Existing Governance Postgres tables (`governance.approval_decisions`,
    `governance.approval_decisions_receipts`, `governance.audit_events`): at
    most 1 pending decision (~1.1 KB), 1 receipt (~1.4 KB), and 1 audit event
    (~0.4 KB) per `(tenant, persona, candidate, reflection_version)` when a
    human explicitly submits review; retries and concurrent requests add 0
    rows. For the 9 live candidates, 0 rows are created automatically (~26 KB
    total if a human explicitly submits all 9).
  - Existing Memory JSON store (`trade_lesson_candidates.json`): in-place
    candidate `review_state`/`receipt` updates plus 1 idempotency entry (~1.0
    KB) per distinct command key; identical replay adds 0 rows.
- **Daily growth, bounds and retention**: 0 B/day without human actions;
  $\approx 3\text{ KB}\times H$ in Governance plus $\approx 1\text{ KB}\times
  H$ in Memory for $H$ unique human submissions/decisions per day. Retention
  and audit immutability follow the existing Governance and Memory owners (no
  new writer registration required).

## Hosted acceptance & residual findings

Run the read-only hosted check after deployment on an exact paired FE/BFF
release with an existing legitimate operator session:
```bash
timeout 360 python3 docs/deployment/evidence/TRADE-LESSON-ORIGINAL-GOVERNANCE-REVIEW-20261203/probe_hosted.py \
  --expect-bff-commit <exact-hosted-bff-sha>
```

Residual findings for coordinator disposition:
1. **RC6 (`FE-TRADE-LESSON-DECISION-READBACK-20261203`)**: Consume
   `governance_review`, `governance_decision`, `governance_decision_id`, and
   actionable Governance denial codes in `execute-plans` to link approvals and
   resume candidates across reloads.
2. **RC3 WP3.1 (storage owner)**: Existing Memory/Governance list endpoints are
   unpaginated and lack a global retention/cleanup cap; inherited budget limit
   stays attached to RC3 WP3.1.
3. **RC1 (hosted ops)**: Hosted acceptance remains `not_accepted` until this
   change is merged, deployed as an exact FE/BFF pair, and verified read-only
   via `probe_hosted.py`. Zero hosted writes were performed.
