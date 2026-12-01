# MEETING-ACTION-REVIEW-EVIDENCE-BINDING-20261201

RC2 WP2.3 repair for MEETING-ACTION-ADOPTION-AND-REVIEW-20261123.

## Incident (reproduced)

On 2026-12-01 the W49 衡岳 MT-1 qualified chair (`persona-ee7112a829d38b9135ac`) of
`tenant-dev / mtg-10c3352ec89c3bfd` explicitly accepted original ticket
`rt-action-16f4b51de06f6629684a6ab4402dbc5a` at submitted revision 3:

- `decision=accept`, criterion byte-equal to the frozen snapshot and ticket
- `evidence_refs=[{"artifact_id": "note-action-035ada7c5703b7e094ccde58d46069f2"},
  {"item_id": "meeting_action:rt-action-16f4b51de06f6629684a6ab4402dbc5a"}]`
- the only submitted evidence is that note, Research digest
  `80cde747e5b5beafaf37d76089ce3688e18130462385d7276e9686e07648e083`, read `ok`

`_validate_adopted_actions` compared the model's citation list to Research's whole
trusted envelope (`refs != expected`), so the review became
`rejected_actions=[{action_id, reason: invalid_review_criterion_or_evidence}]` and
nothing reached Research. The provider schema accepted any object (`"items": {"type": "object"}`),
so the provider and validator never agreed on a citation contract.
Source inputs: `original-w49-chair-accept-not-recorded.json` and
`hengyue-actual-chair-review-20261201.json` (coordinator acceptance evidence dir).
`test_real_incident_chair_accept_binds_to_trusted_submitted_evidence` replays that exact
chair output through the real `read_meeting_actions` read model and validator.

## Repair (normal path)

`services/consultation/meetings.py::bind_review_evidence` binds the chair's explicit
structured review to the frozen trusted owner snapshot:

- every submitted artifact must be identified exactly once, by Research's full envelope
  or by `artifact_id` plus any subset of `kind/tenant_id/checksum`; each supplied field
  must equal the owner's value
- `meeting_action:<same ticket>` is accepted only as corroboration, at most once, never alone
- rejected (with a named `detail`): missing/empty/unbounded refs, alien or extra artifacts,
  another ticket's context item, duplicate refs, mismatched kind/checksum/tenant,
  unsupported keys, an ambiguous or foreign-tenant snapshot, evidence that was not read
  `ok` at the same digest in this meeting, omitted/unavailable evidence, a ticket not at
  its submitted revision (or a mismatching optional `submitted_revision`), a missing or
  non-`accept`/`return` disposition, a missing reason, a changed criterion, and any ticket
  reviewed more than once in one chair turn (every review of it is rejected, in any order,
  before owner dispatch). Nothing is derived from prose.
- the stored review keeps Research's trusted envelopes (not the model's shape) plus
  `submitted_revision`; original full-envelope callers produce the same envelopes.
- `review_meeting_actions` also rejects a Research receipt whose
  `review_decision.submission_revision` differs from the frozen revision.
- The provider contract (`MEETING_SYNTHESIS_EVENT_CONTENT_SCHEMA.action_reviews`) now
  describes the same two citation forms and an optional integer `submitted_revision`; the
  chair prompt asks for every evidence `artifact_id` read. Advisory paper boundaries are
  unchanged. The two-round chair, Research CAS/idempotency, replay and tenant isolation are
  unchanged.

## Recovery of the closed original (no new decision)

There is no normal retry for this case: a closed meeting's retry only re-dispatches
`synthesis.action_reviews`, which is empty. The genuine decision survives only as the
provider's immutable completed synthesis turn in the adapter replay store (keyed by
`consultation-provider:sha256(tenant\0meeting\0<chair>:synthesis)`).

Added, on existing owner mechanisms:

- adapter `POST /api/openclaw-adapter/consultation/contributions/replay`: service-token,
  service-actor and tenant-header checked; derives the key itself from tenant/meeting/scope;
  returns only a `completed` row; read-only (no claim, no release, no model turn).
- `services/consultation/provider.py::HttpContributionProvider.read_completed` on the existing
  normal client: uses the one shared `provider_idempotency_key` (also used by `obtain` and by
  the adapter replay lookup; byte-for-byte pinned for scoped and legacy unscoped keys), verifies
  the adapter receipt and the qualified contribution identity, and returns the replay key and
  SHA-256 of the stored response as the source. The recovery script constructs this same client;
  there is no second client or key derivation.
- `meetings.recover_filtered_chair_review` (preview/apply): on every call re-checks tenant,
  closed frozen meeting, chair, contribution identity (tenant/meeting/persona/chair),
  outcome equality with the frozen synthesis, the unique explicit review for this ticket,
  the same `bind_review_evidence` validation against the frozen snapshot, the expected
  revision and digest, the historical filtered rejection, and the live Research ticket
  (still `submitted` at revision 3 with identical evidence, or already accepted by this
  same meeting/revision). These checks may read the executor's HTTP detail view, which is
  a display projection (participant summaries, live owner status, derived causes), so that
  read is never written back. Apply sends only the recovered review and one bounded
  `action_review_recoveries` record (source, revision, digests, the historical rejection;
  max 8) to the existing `POST /api/consult/meetings/{id}/sync` route as
  `{"action_review_recovery": ...}`. The Consultation owner
  (`meetings.apply_action_review_recovery`, under its command lock) re-reads its stored
  frozen record, re-validates the review against that snapshot and the filtered history,
  and merges only `synthesis.action_reviews`, `action_review_recoveries` and
  `action_review_dispatches` for this ticket; a different stored disposition or a review
  that no longer binds returns 409 unchanged. The decision is then recorded via
  `review_meeting_actions` for this ticket only - the same ledger key
  `meeting-action-review:<tenant>:<meeting>:<ticket>` and Research CAS/idempotent command
  as a normal close - and the receipt is merged the same way (a `recorded` receipt is never
  downgraded). `synthesis.rejected_actions`, other tickets, participants, evidence and the
  operator disposition stay byte-equal; `test_meeting_action_review_recovery_http.py`
  proves this over the real authenticated detail and /sync handlers, including retry and
  four concurrent applies (one Research event, one merge).
- A later edit, a different or conflicting prior disposition, a changed digest/revision,
  another chair's/meeting's/tenant's contribution, or a missing historical rejection
  refuses without mutation.

### Hosted command (coordinator, after managed deployment of this change)

Run inside the existing `consultation-svc` container (it hosts the Consultation API and
the workflow executor, with the executor's Research credentials, provider token and
meeting-output ledger):

```bash
ARGS="--tenant tenant-dev --meeting mtg-10c3352ec89c3bfd \
  --ticket rt-action-16f4b51de06f6629684a6ab4402dbc5a \
  --chair persona-ee7112a829d38b9135ac --expected-revision 3 \
  --evidence-checksum 80cde747e5b5beafaf37d76089ce3688e18130462385d7276e9686e07648e083"
docker compose exec -T consultation-svc python scripts/recover_meeting_action_review.py preview $ARGS
docker compose exec -T consultation-svc python scripts/recover_meeting_action_review.py apply   $ARGS
docker compose exec -T consultation-svc python scripts/recover_meeting_action_review.py probe   $ARGS
```

Exit codes: `0` ok, `1` probe postcondition not met, `2` executor tenant mismatch,
`3` refused (named reason, nothing mutated), `4` applied but Research receipt still
`retry_pending` (re-run `apply`; same idempotent command).

`probe` is read-only and returns `ok=true` only when the Research ticket shows
`review_source=mtg-10c3352ec89c3bfd`, `submission_revision=3`, evidence checksums equal
to the digest, and the meeting shows the recovery record, a `recorded` dispatch receipt
and the retained historical rejection. The existing
`acceptance/meeting_action_followthrough.py` independent-acceptance check binds the same
fields (review_source = W49 meeting, submission_revision, submit evidence refs) and needs
no change.

## Recoverability (AC4)

- Research ticket: normal `accept` event with `review_decision{decision, reason,
  review_source, reviewed_by=consultation-svc, reviewed_at, submission_revision=3}` and the
  event's `evidence_refs` carrying the checksum.
- W49 meeting: `synthesis.action_reviews[0]` (trusted envelope + `submitted_revision`),
  `action_review_dispatches[0].owner_receipt`, `action_review_recoveries[0].source`.
- Next natural Persona case file: the existing `persona_cycle_controller` verified-results
  lane reads the accepted ticket and verifies ticket/tenant/digest; unchanged.
- A distinct later Persona decision citing the approved result is not claimed: the
  existing probe keeps `subsequent_persona_decision_using_reviewed_result:<ticket>` pending
  until a natural decision cites it. No decision is forced.

## Bounds and cadence

Measured from the real chair output (649-byte reason, 641-byte criterion):

| record | bytes | count |
| --- | --- | --- |
| bound review in `synthesis.action_reviews` | 1654 (+25 vs. pre-change shape for `submitted_revision`) | at most 8/meeting (unchanged) |
| rejection `detail` field | about 45 per rejected review | at most 8/meeting |
| `action_review_recoveries` entry | 698 | one (this genuine recovery); cap 8/meeting |
| dispatch receipt | review + owner snapshot (snapshot cap 8192, unchanged) | one per review (unchanged) |
| Research ticket | one normal accept event | history cap 256 / 262144 bytes unchanged |

Unchanged: 8 actions and 8 refs per review, 8 evidence refs per snapshot, read-model
budgets, ledger key format, cleanup. The validator is pure and adds no requests; the
replay endpoint is called only by the one-shot CLI, so periodic traffic does not change.
No new recurring writer, meeting, Council, dispatcher, pool or trade change.

## Residuals

- The scripted Research boundary in tests mirrors the owner's CAS/idempotency/accept
  semantics. The real Research owner suite (`services/research/tests/test_meeting_action_tickets.py`)
  needs an isolated Postgres DSN that the worker host lacks; the coordinator has
  independently verified the local cross-owner Research evidence, so it is not an open residual.
- The hosted recovery needs this change deployed to both `consultation-svc` and
  `openclaw-gateway-adapter`. The coordinator runs preview, apply and probe as above.
- The adapter replay row has to still exist at the hosted path
  (`/root/.openclaw/pantheon-consultation-provider.sqlite3`). If it is missing, `preview`
  exits 3 with `provider_replay_unavailable` and nothing is mutated.
- Source overlap with merged #8096/#8126: #8096 changed the same adapter file
  (`consultation_provider.py` answer-format re-ask) and is already in this branch's base;
  this change edits only the review schema/prompt, the replay store and a new route there.
  #8126 (BFF owner writes) shares no files.
