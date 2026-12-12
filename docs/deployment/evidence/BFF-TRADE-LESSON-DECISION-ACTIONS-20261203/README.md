# BFF trade lesson decisions and owner readback

Task: `BFF-TRADE-LESSON-DECISION-ACTIONS-20261203`. Owner: Codex. Independent
reviewer: Claude2. Existing RC2 WP2.3 human-held lesson instance; composes with
`TRADE-LESSON-LOOP-CALLERS-20261115`. Source review/merge is pending. This packet
does not claim deployment or hosted acceptance.

The direct Memory adapter translates exactly `endorsed -> endorse`,
`rejected -> reject`, and `quarantined -> quarantine`. Existing verbs, including
`expire`, continue to reach the existing Memory state machine. The separate
`PANTHEON_TRADE_JOURNAL_COMMAND_OWNER_URL` adapter still receives the original
payload and returns its original receipt, including legacy fields.

Direct commands first read the named candidate with the caller's verified
tenant and authority and reject a different persona, tenant or candidate ID.
Browser session cookies are forwarded as the existing bearer session, without
minting credentials. Memory retains actor checks, Governance authorization,
audited approval and evaluation gates, state transitions and atomic durable
idempotency. The original `facts_snapshot_ref` mapping to `audit_receipt_id`
and optional episode/promotion fields are preserved. The existing default
`gov-approval-default` is a reference, never an approval: the real disposable
owner rejects a sensitive endorsement because no such Governance decision
exists. The BFF now retains that precise denial message and the owner error
code, including `IDEMPOTENCY_CONFLICT`.

## Existing frontend response contract

The shipped frontend calls
`POST /bff/personas/{persona_id}/trade-lessons/{candidate_id}:decide` with
`Idempotency-Key` and each of these JSON shapes (optional
`variance_attribution` is still forwarded to the legacy adapter):

```json
{"reason":"Operator reviewed the evidence","decision":"endorsed"}
{"reason":"Operator reviewed the evidence","decision":"rejected"}
{"reason":"Operator reviewed the evidence","decision":"quarantined"}
```

The direct response is HTTP 202 with the original public `receipt_id`, plus a
`commandId` alias for the existing browser toast. `receipt` is the actual
Memory decision receipt, not the synthetic command ID:

```json
{
  "data": {
    "receipt_id": "lesson-CANDIDATE-ID",
    "commandId": "lesson-CANDIDATE-ID",
    "action": "lesson.decide",
    "persona_id": "PERSONA-ID",
    "resource_id": "CANDIDATE-ID",
    "status": "accepted",
    "review_state": "rejected",
    "receipt": {
      "operator_id": "OPERATOR-ID",
      "decided_at": "OWNER-TIMESTAMP",
      "action": "reject",
      "reason": "Operator reviewed the evidence",
      "audit_receipt_id": "gov-approval-default"
    }
  },
  "meta": {
    "idempotent_replay": false,
    "audit": {"durable": true, "record_ref": "memory:trade-lesson:CANDIDATE-ID:rejected"}
  }
}
```

Identical retries return the original Memory idempotency response and receipt,
even after a later allowed decision or a process restart; only
`meta.idempotent_replay` changes. A malformed/unscoped successful owner response
produces HTTP 503, and retry can confirm an already committed command.

`GET /bff/personas/{persona_id}/trade-reflections` retains `data`, `page_info`
and `meta.source=persona_reflection`. Each
`data[i].lesson_candidates[j]` keeps its snapshot fields and gains:

```json
{
  "lesson_candidate_id": "ORIGINAL-ID-IF-PRESENT",
  "id": "CANONICAL-CANDIDATE-ID",
  "review_state": "rejected",
  "receipt": {"operator_id":"OPERATOR-ID","decided_at":"OWNER-TIMESTAMP","action":"reject","reason":"Recorded decision"},
  "memory_review": {"status":"ok","source":"memory_trade_lessons","reason":null}
}
```

Canonical `lesson_candidate_id` wins over an old alias; old snapshots with only
`id` still join by that ID. Legacy owner receipts without `audit_receipt_id`
are returned unchanged. An undecided owner candidate has `receipt: null`.
Missing candidates have `review_state: unknown`, `receipt: null`,
`memory_review.status: unknown`, reason `candidate_not_found`. Missing,
unreachable, rejecting, malformed, duplicate or wrongly scoped owner responses
give every candidate `review_state: unknown`, `receipt: null` and
`memory_review.status: unavailable` with a reason. Snapshot state/receipt never
masquerades as owner confirmation. A decided sibling does not change any
other sibling.

The parent `data[i].review_state` remains the reflection's own state. Existing
`review_state` filtering still filters Persona reflections. It is not a lesson
state filter. The current frontend consumes candidate IDs/content but gates
all sibling controls on the *parent* reflection state; it does not yet render
these per-candidate state/receipt fields. That remaining frontend presentation
work is a residual, not a claim of completed UI behavior.

## Validation and evidence boundary

`validation.log` records the final local commands and terminal results. The
real mounted BFF and real disposable Memory/Persona routes/stores verify all
three browser payloads, valid owner verbs, actual sensitive denial, access
guards, conflicts, durable retries, per-candidate scope, missing/failed reads,
legacy receipts, and a separate interpreter restarting both owners and BFF.
Only HTTP transport is replaced; production stores/candidates are untouched.
The provider double used in the older reflection-generation test remains
explicitly synthetic.

The original focused suite had three reproducible failures before this patch.
`baseline.log` records that run, loading the original `trade_journal.py` from
Git. Fixtures now provide the adapter token, known zero fees, and required
`expected_vs_actual` map. The older router-only test also supplies its actual
Persona owner existence lookup rather than assuming a mounted PersonaService;
the mounted-owner suite retains the real access/visibility composition.

The three `historical-*.json` files are copies of the task-supplied **read-only
pre-change** evidence at 16:58-17:00Z on December 3 (Root 47120806065, frontend
`eac1960aed795b79984425f20b51e761230a4e48`, BFF
`9a9694fa87e0456eefedd2c674b80a0afbee919d`). They establish five Chengchuan and
four Qinghe original proposed candidates with controls, direct routing, and
the vocabulary mismatch. They do not exercise this patch. The attempted
current public hosted check is separately recorded in `hosted-public-check.json`.

Run the GET-only check after deployment using an existing legitimate operator
session (read its token from a secure file/environment; do not print it):

```bash
timeout 360 python3 docs/deployment/evidence/BFF-TRADE-LESSON-DECISION-ACTIONS-20261203/probe_hosted.py \
  --expect-bff-commit <exact-hosted-bff-sha>
```

It reads `PANTHEON_BFF_TOKEN`, the two original daily packets, the independent
Memory review surface and ordinary reflection pages. It verifies exact original
IDs, states and receipts without POSTing, approving, submitting or deciding
anything. At most 24 public GETs (four release identity reads plus two packets,
two Memory review reads and sixteen reflection pages); each read has a 15 s
socket timeout and an 8 MiB response cap. Use the outer timeout for a wall
clock bound. Exit 0 means passed; 1 means failed; 77 means intentionally not
run/missing operator session. `--identity-only` cannot establish acceptance.

## Runtime budget

Commands remain operator driven, with no timer, emitter, service, queue,
persistent BFF cache or writer added. Each direct lesson command adds exactly
one scoped candidate GET before the existing owner POST. Each reflection
request adds zero Memory calls for an empty candidate page or unconfigured
owner, otherwise exactly **one** tenant-authenticated
`GET /api/memory/trade-lessons?persona_id=...`, independent of the number of
reflection rows/candidates; no retries or per-candidate GETs. Tests cover zero,
one and 100 reflection rows and an exhausted page. Existing page size is
1-100 (default 20); the current original candidate set has nine candidates
across the two personas. The existing Persona directory/privacy check and
Persona reflection read remain in place.

The existing Memory list is unpaginated, so response bytes/candidate count
are not capped by this change. Do not mistake the one-call limit for a byte
or owner-store-size limit. Transient join data is freed after the request;
new persistent storage growth is **0 B/day**, with no new cleanup mechanism.

The existing Memory writer continues to overwrite one current candidate
receipt and retain one complete original response/content per new idempotency
key in `trade_lesson_candidates.json`, using its existing file lock and atomic
replacement. Identical retries add zero records. In the disposable seven-row,
four-command fixture, compact receipt JSON measured 176-180 bytes and each
idempotency entry 875-886 bytes; these are measured fixture sizes, not hosted
upper bounds. At C new operator commands/day the existing store gains C
idempotency responses plus in-place receipt changes; actual hosted C and
payload sizes are operator/data dependent. The existing writer has no verified
global byte/count/age cap or automatic receipt cleanup. No writer registration
changes are needed because that writer is unchanged. Its retention/cap gap
and unpaginated list bound remain RC3 WP3.1 residuals for the storage owner.

## Residual findings for coordinator disposition

1. RC6 / frontend owner: `PersonaTradeJournalTab.tsx` gates every sibling's
   buttons on `ref.review_state` and its DTO has no candidate state/receipt
   fields. The BFF now supplies the exact per-candidate fields, but frontend
   presentation and control gating need the existing execute-plans owner.
   Sensitive endorsement still requires actual owner evidence; no authorization
   is manufactured to make its button succeed.
2. RC3 WP3.1 / storage owner: existing Memory candidate/idempotency retention
   has no global cap/cleanup and the scoped list has no pagination/byte cap.
   This patch adds no writer. Keep this inherited budget limitation attached
   to the storage class.
3. RC1 / Release and hosted operations owner: public FE manifest answered 200
   but public BFF `/bff/version` answered 502 at 17:24:50Z on December 3.
   The probe failed with `owner_http_502`; no authenticated current candidate
   check ran, and this worker has no hosted operator token. Hosted operations
   must establish recovery and exact served identity before running the
   provided read-only candidate check. No hosted rescue/deploy was attempted.
