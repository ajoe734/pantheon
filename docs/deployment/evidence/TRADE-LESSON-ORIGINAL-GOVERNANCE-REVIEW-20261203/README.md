# Original sensitive trade-lesson Governance review & endorsement

Task: `TRADE-LESSON-ORIGINAL-GOVERNANCE-REVIEW-20261203`. Owner: Antigravity.
Independent reviewer: Codex. Existing RC2 WP2.3 original human-only lesson
incident (Qinghe 4 and Chengchuan 5 paper candidates); consumes merged PR #8382
(`BFF-TRADE-LESSON-DECISION-ACTIONS-20261203`, merge `d012459b8`). Functional
source delivery merged to `dev` via PR #8389 (exact Codex-approved head
`6d3f6380b5176bf1717fa36e3959f4ef9dfb935d`, merge
`68a5c8c172b89b60a11e9d5fc6ab3fae1e7fb949`, `2026-12-03T21:32:18Z`), and
read-only hosted acceptance passed on `2026-12-08T13:19:03Z` on exact Dev pair
`FE 1f228445b71639d45729e6420c54a040d8726f6b` +
`BFF 468294c346e43efaa19beb8d00b2954da4873487` (Dev Root `48039381445`,
0 hosted writes). This evidence-only closeout PR records the hosted proof under
`docs/deployment/evidence/TRADE-LESSON-ORIGINAL-GOVERNANCE-REVIEW-20261203/`
with zero product or test code changes and is pending independent Codex review
before final `done` closeout.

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

### Hosted read-only acceptance receipt (`2026-12-08T13:19:03Z`)

- **Canonical tracks**:
  - `functional`: `done` (`2026-12-03T21:36:14Z`, PR #8389 exact Codex-approved
    head `6d3f6380b5176bf1717fa36e3959f4ef9dfb935d`, merge
    `68a5c8c172b89b60a11e9d5fc6ab3fae1e7fb949`).
  - `hosted`: `done` (`2026-12-08T13:21:15Z`, recorded by `Human/Ops`).
- **Served Dev release pair (bookend identical before and after probe)**:
  - Dev Root run: [`48039381445`](https://github.com/ajoe734/pantheon/actions/runs/48039381445)
  - Integration gate run: [`48050598380`](https://github.com/ajoe734/execute-plans/actions/runs/48050598380)
  - Pair ID: `dc0ad8c7e3e80fce056b56aa7db5ed1f79876c12a75507add3d9f1f4724f2f35`
  - Frontend SHA (`ajoe734/execute-plans`): `1f228445b71639d45729e6420c54a040d8726f6b`
  - BFF SHA (`ajoe734/pantheon`): `468294c346e43efaa19beb8d00b2954da4873487`
    (image `sha256:be83e0497f77bcfaea19dc3fcdca08293bb755e93206ab2433e9a984ce5d364c`,
    built `2026-12-08T10:47:09Z`; `git merge-base --is-ancestor` verified for
    both PR #8389 merge `68a5c8c172b89b60a11e9d5fc6ab3fae1e7fb949` and approved
    head `6d3f6380b5176bf1717fa36e3959f4ef9dfb935d`).
- **Probe result**: Official read-only (`GET only`)
  `docs/deployment/evidence/TRADE-LESSON-ORIGINAL-GOVERNANCE-REVIEW-20261203/probe_hosted.py`
  exited `0` with `status="passed"` at `2026-12-08T13:19:03.888105+00:00`
  (0 hosted writes, 0 automatic Governance proposals filed).
  - Exact readback saved at
    `/home/chloe_ong_dev_cctech_support_com/code/pantheon-artifacts/TRADE-LESSON-HOSTED-ACCEPTANCE-20261208/backend-probe-hosted-readback.json`
    and committed verbatim at
    `docs/deployment/evidence/TRADE-LESSON-ORIGINAL-GOVERNANCE-REVIEW-20261203/hosted-probe-readback.json`
    (SHA-256 `fd8e1e538583285b3fb8dabafeb82a4f2f970590cbb0eb073b30167ee3233bf1`).
  - All 9 original `tenant-dev` candidates matched independent Memory and
    Governance state (`review_state="proposed"`, `receipt_present=false`,
    `governance_status="not_requested"`, `governance_decision_id=null`,
    `endorsement_ready=false`):
    - `persona-6507750312870d03a241` (5):
      `04bb1caa-c074-496e-ba15-1dfac47201d5`,
      `4150a6d6-c6bf-42ef-8bad-a1a2f678ffc7`,
      `51dc4653-f5b9-4549-923d-70ee0ab3f1f1`,
      `5297cf82-77c6-481d-9627-0fcef0a6423f`,
      `b931d813-c4d1-4fb9-8e7e-801f14c1c973`.
    - `persona-2448c7053e33ea48da47` (4):
      `0a2121e9-a9c8-4ac6-8450-d84fbeeb4d0f`,
      `3bbdf2e9-2c4b-4ca7-afc8-6a32d42d23da`,
      `851b15ae-f49c-4ce6-8437-eb4941a2123d`,
      `afd6f770-7b2c-4fe2-a32b-ee748b0cb3ce`.

Re-run command (read-only, requires an existing legitimate operator session):
```bash
timeout 360 python3 docs/deployment/evidence/TRADE-LESSON-ORIGINAL-GOVERNANCE-REVIEW-20261203/probe_hosted.py \
  --expect-bff-commit <exact-hosted-bff-sha>
```

### Residual findings disposition

1. **RC6 (`FE-TRADE-LESSON-DECISION-READBACK-20261203`) — satisfied in paired
   FE task**: `execute-plans` PRs #1188/#1189 merged and passed read-only hosted
   browser readback on the same Dev pair (`FE 1f228445b` + `BFF 468294c34`,
   Root `48039381445`, summary SHA-256
   `c439ee44f121bee266e27652f29f9bf5f0d92faf4e7acc3326a531c076543e39`,
   `2026-12-08T13:22:25Z`).
2. **RC3 WP3.1 (storage owner) — retained**: Existing Memory/Governance list
   endpoints are unpaginated and lack a global retention/cleanup cap; inherited
   budget limit stays attached to RC3 WP3.1.
3. **RC1 (hosted ops) — satisfied (`2026-12-08T13:19:03Z`)**: PR #8389 is
   deployed and verified read-only via `probe_hosted.py` on exact Dev pair
   `FE 1f228445b` + `BFF 468294c34` (Root `48039381445`, exit 0, 0 writes).
