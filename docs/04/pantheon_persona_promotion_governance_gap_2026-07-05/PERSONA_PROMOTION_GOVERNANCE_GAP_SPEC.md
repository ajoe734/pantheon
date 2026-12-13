# Persona Promotion Governance Gap Spec - 2026-07-05

Status: gap spec and execution source of truth
Owner: Codex
Scope: paper-to-canary, canary-to-live, quarterly live ranking, human approval,
recommendation submission, and emergency risk disposal for Persona Fleets.

## Why This Gap Exists

Pantheon already has the PM-12 quarterly ranking read model and advisory
recommendations:

- `GET /bff/management/quarterly-ranking`
- `GET /bff/management/quarterly-ranking/formula`
- `GET /bff/management/quarterly-ranking/recommendations`
- command catalog entry `QuarterlyRankingRecommendationSubmit`

That is not enough for production governance. The current surface can explain
what the model recommends, but the end-to-end management loop is incomplete:

1. Persona creation must enter a runnable `paper_running` state, not a passive
   deployed/draft state that cannot trade in simulation.
2. Ranking/recommendation rows must create persisted promotion reviews, not
   front-end-only local inbox ids.
3. Human approval must be available in Human Inbox / Human Gate with an auditable
   decision result.
4. Approval must not directly mutate live capital. It should authorize the next
   governed deployment/rebalance command.
5. Emergency risk actions must be able to interrupt paper/canary/live operation
   outside the quarterly cycle, but only for containment, not promotion.

## Current-State Audit

Current implemented behavior on the Pantheon BFF side:

- PM-12 quarterly ranking is implemented as a read-only governance advisory
  surface.
- Formula weights are exposed by BFF and traced to governance evidence.
- Recommendations mark `liveCapitalMutation=false` and are intended to route to
  `human_inbox`, `governance_queue`, and `human_gate_decision`.
- `QuarterlyRankingRecommendationSubmit` exists in the BFF v1 command catalog.

Current implemented behavior on the Execute Plans frontend side:

- Persona League and Quarterly Ranking have recommendation buttons.
- Promotion review detail/decision UI exists in Human Gate detail views.
- Frontend paths exist for
  `/bff/management/promotion-reviews/{review_id}/decisions`.

Known production gap:

- Recommendation submission from the frontend still has local-only behavior in
  places and must call a BFF write-gated adapter.
- Dedicated management promotion-review list/detail/decision BFF routes are not
  production-complete.
- There is no single UI path that clearly answers: "paper advanced to canary,
  canary advanced to live, or quarterly live ranking changed only after human
  approval."

## Target Operating Model

Every newly created trading persona starts as `paper_running` once creation is
accepted. It may trade only in paper simulation / broker paper-account mode:

```text
created -> paper_running -> canary_candidate -> canary_running -> live_candidate -> live_running
                         \-> frozen / suspended / retired
```

Paper trading uses a persona-isolated virtual ledger, not a shared real capital
pool. Each `paper_running` persona must expose a `paper_ledger_id` and may carry
a benchmark budget for normalized comparison; `capital_pool_id` is reserved for
an explicit target/live pool or sleeve after human-reviewed canary/live
promotion. Legacy paper pool ids may be retained only as migration trace.

There is no direct paper-to-full-live path.

`paper_running`, `canary_running`, and `live_running` compete in the same
league/ranking model so the fleet can compare new candidates against active
capital owners. Promotion is gated by stage:

- `paper_running` can be recommended for `canary_candidate`.
- `canary_running` can be recommended for `live_candidate`.
- `live_running` can be recommended for capital increase/decrease, demotion,
  freeze, suspend, or retire.

Human approval is required for:

- paper-to-canary promotion;
- canary-to-live promotion;
- quarterly live capital rank changes;
- quarterly demotion/removal when it affects real capital;
- any override of the formula recommendation.

Emergency controls do not wait for quarterly review:

- S1/S2 incident, forced kill, binding mismatch, loader mismatch, unresolved
  reconciliation anomaly, hard risk breach, or drawdown threshold breach can
  trigger immediate containment.
- Containment actions include freeze, reduce capital, suspend, risk-off,
  liquidate, or rollback.
- Emergency actions never promote a persona or increase capital.

## Recommendation Mechanism

The PM-12 ranking formula remains the source for quarterly recommendations.
Current BFF weights are:

| Component | Weight |
|---|---:|
| PnL | 0.35 |
| Risk | 0.25 |
| Execution | 0.25 |
| Activity | 0.15 |

Recommendation mapping:

| Condition | Advisory action |
|---|---|
| overall >= 85, risk >= 70, execution >= 65 | `promote_to_canary_candidate`, plus research/tool budget recommendations |
| overall >= 70, risk >= 60 | increase research/tool access |
| risk < 55 | reduce capital access |
| execution < 55 or activity < 45 | require retraining |
| overall < 55 | require retraining and reduce capital access |
| overall < 45 | freeze persona |
| overall < 35 | suspend persona |
| overall < 25 | retire persona |

The scheduled evaluator applies every matching row of this table, including
overlapping lifecycle advice. All four ranking scores must be finite numbers
in [0, 100]; absent metrics produce no recommendation and a persisted reason.
The agent may explain the fixed actions but cannot select, omit, or add them.
An unavailable rationale provider leaves the factual rule explanation intact.

Evidence admission and the paper population (EVALUATOR-LEDGER-RANKING-ADMISSION-20261201):

- A ranked, eligible row is admitted on its binding-owned ledger valuation even
  when runtime monitoring is missing (`telemetry_resolution` missing or row health
  degraded). A row with no evidence ref, or ranked-but-unusable evidence, produces
  no recommendation and a persisted per-row reason in `skipped_rows`; the other
  rows of the same snapshot still produce theirs. A row whose four metrics are
  invalid is skipped the same way. The run is degraded as a whole only when the
  ranking read fails, the snapshot is not admitted, a surface is unavailable, or
  no row is left to evaluate.
- The paper population (`paper_persona_ids`, owner routing aside, and the
  quarter-close `nomination_rule`) is an owner-lifecycle `paper_owner` trading
  persona whose paper binding is not retired, whether the binding is running or
  paused by the fleet reconciler's automatic market-input admission
  (`market_input_*`, e.g. `market_input_stale`). The momentary binding status
  alone never decides it. Retired, probe and non-trading rows stay out. An
  operator pause (`operator_requested_pause`) still counts as paper and is
  recorded per row as `paper_population_basis: operator_pause`.

Owner routing (PM12-RECOMMENDATION-ROUTING-20261112):

- Research/tool advice creates a draft `tool_profile` harness patch against the
  active base and the recorded persona session. It references ranking evidence,
  preserves the existing tool ceiling, and requests review under the paper cap;
  this scheduler never activates the patch or grants a permission.
- Retraining selects the active pool member with the lowest recorded virtual
  book Sharpe (artifact ID breaks ties). All active members need dated,
  checksum-bound books; tenant, binding, runtime and approved registry identity
  must match. The existing Evolution pool-member proposal contract receives a
  paper retrain request, not an immediate training execution.
- Reduction advice is attached as `recommendation_inputs` to the persona's
  pool-health provenance in the existing closed-quarter paper allocation input.
  Capital recomputes targets from the admitted snapshot under its existing
  policy; a recommendation does not supply a target weight or authorize real
  capital. No configured paper pool leaves a recorded pending route.
- Freeze/suspend/retire remain operator lifecycle proposals. Suspend targets
  the owner's `frozen` state because there is no separate suspended owner state.
  Unsupported current-state transitions remain unsubmitted with a reason.
- Canary candidacy retains the unique rank-one, closed-quarter sample and
  identity checks, and additionally must pass this table's 85/70/65 thresholds.
  Before operator submission, the existing `trial_admission` panel requires
  both risk and red-team personas for the `paper_canary_candidacy` scope.
  The published committee memo and their sourced conclusions are bound to the
  exact snapshot, included in proposal evidence and content digest, and
  projected in promotion-review readback. Pending/missing memos prevent submission.

Owner HTTP requests are persisted before POST and retried with their original
identity and content after an unknown outcome. Existing owner credentials are
required; missing owner configuration is a recorded hold, never an authority
fallback. Source verification and runtime credential readiness are separate.

Stage-aware interpretation:

- For `paper_running`, `promote_to_canary_candidate` opens a
  paper-to-canary review.
- For `canary_running`, the same high-score eligibility opens a
  canary-to-live review only if canary sample and incident thresholds pass.
- For `live_running`, ranking recommendations produce capital reallocation,
  demotion, or retention reviews; they do not bypass human approval.

## Promotion Gates

Paper-to-canary follows `PAPER_CANARY_LIVE_POLICY.md`:

- at least 20 trading days, or 10 sessions plus 200 paper orders;
- no unresolved S1/S2 incident;
- loader/runtime integrity issues = 0;
- reconciliation mismatch rate < 1%;
- governance mismatch = 0;
- max drawdown <= 1.2x research expectation;
- slippage deviation < 25%;
- turnover <= 110% strategy limit;
- risk policy breach count = 0;
- rollback target exists;
- Risk Owner reviewed;
- Operator assigned.

Canary-to-live follows `PAPER_CANARY_LIVE_POLICY.md`:

- at least 10 trading days, or 50 real orders;
- no unresolved S1, forced kill, governance mismatch, loader mismatch, or
  binding mismatch;
- realized slippage degradation <= 20%;
- reject rate < 0.5%;
- fill rate >= 90% where applicable;
- exposure tracking error inside strategy tolerance;
- canary max drawdown < 50% of pool kill threshold;
- no hard risk breach;
- no unresolved reconciliation anomaly;
- Reviewer, Risk Owner, and Operator approvals.

## Approval Flow

Production flow:

```text
Quarterly Ranking / Persona League
  -> Recommendation row
  -> Submit recommendation
  -> BFF creates/returns Promotion Review
  -> Human Inbox / Human Gate detail
  -> approve | approve_with_conditions | reject
  -> audit event + idempotent decision receipt
  -> downstream governed deployment/rebalance command
```

Approval semantics:

- `approve`: reviewer accepts the recommendation as-is.
- `approve_with_conditions`: reviewer accepts with explicit constraints,
  expiry, or capital cap.
- `reject`: reviewer blocks the recommendation and must provide rationale.

Decision invariants:

- Submission and approval are auditable.
- Repeated idempotency keys return stable decisions.
- Approver/admin role is required for decisions.
- Operator may submit recommendations but cannot unilaterally approve live
  capital changes.
- Approval creates authorization for the next governed command; it does not
  directly place orders or mutate capital allocations.

## Required Product Surfaces

BFF:

- Persona list/detail/fleet rows must expose `paper_ledger_id` for paper
  personas and keep `capital_pool_id` empty unless a real target/live pool is
  explicitly under review.
- `POST /bff/management/quarterly-ranking/recommendations/{recommendation_id}/submit`
  or equivalent BFF adapter to submit the recommendation into governance.
- `GET /bff/management/promotion-reviews`
- `GET /bff/management/promotion-reviews/{review_id}`
- `POST /bff/management/promotion-reviews/{review_id}/decisions`

Frontend:

- Persona League and Quarterly Ranking must call the BFF submit adapter.
- Successful submit must navigate or deep-link to the returned Human Inbox /
  Promotion Review item.
- Human Gate detail must show recommendation, gate evidence, stage target,
  required approvals, and decision history.
- Local-only deterministic inbox ids are allowed only when BFF real writes are
  disabled and must be visibly reported as disabled/local.

## Production Acceptance

This gap is complete only when:

1. BFF contract tests cover recommendation submit and promotion review
   list/detail/decision.
2. Frontend unit/component tests cover submit success, disabled write mode,
   decision approve, decision approve-with-conditions, and decision reject.
3. Hosted dev smoke proves a recommendation can be submitted and opened in
   Human Inbox / Human Gate.
4. Hosted dev smoke proves approval produces an auditable decision receipt.
5. No test or UI copy claims live capital changed at recommendation submit time.
6. Both Pantheon and Execute Plans PRs are merged to their dev targets.
7. The final closeout records PR numbers, merge SHAs, validation commands, and
   any residual risk.

## Execution Packet

Fleet execution tasks live at:

- `docs/bff/execution-tasks/2026-07-05-persona-promotion-governance-gap/INDEX.md`

Dispatch command:

```sh
python3 scripts/dispatch_persona_promotion_governance_2026-07-05.py
python3 scripts/ai_status.py sync
```
