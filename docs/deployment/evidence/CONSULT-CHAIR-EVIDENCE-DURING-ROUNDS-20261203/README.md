# CONSULT-CHAIR-EVIDENCE-DURING-ROUNDS-20261203

Scope: isolated repository integration fixture, model doubled. Not a hosted observation.

## Change
- Owner `/sync` (`services/consultation/main.py`) merges chair `new_evidence` already stored by the owner into any whole-record executor write (`merge_owner_chair_evidence`); stored body wins per `item_id`.
- Executor reads the owner record at the round-two boundary (`get_meeting_authoritative`, uncached) before deciding on round three; original opening evidence kept alongside additions.
- Chair evidence endpoint: replay of the same `item_id`+body is a no-op; changed body -> 409 `evidence_identity_conflict`; closed/round-3/synthesized meeting -> 409 `meeting_closed_evidence_not_usable` with the record untouched (late work stays on the Research ticket / next same-series review). Non-chair stays 403.
- Round three honors `max_rounds_with_evidence` and `max_calls_per_meeting`; a late item that does not fit is recorded as `evidence_outcome: not_used`.

## Tests (before -> after)
`test_persona_meetings.py`: 135 passed; `test_persona_meeting_routes.py` + `acceptance/test_meeting_action_followthrough.py`: 155 passed.
New: `test_chair_evidence_during_round_two_reaches_round_three` (round 3 prompts contain the item, no duplicate on replay), `..._after_close_is_refused_and_record_preserved`, `..._identity_conflict_and_non_chair`, `test_owner_sync_never_overwrites_acknowledged_chair_evidence`.

## Pending (separate)
Natural hosted same-meeting return: executable GET-only check = `acceptance/meeting_action_followthrough.py::check_in_round_evidence(fetch, meeting_id, expected_scope=(tenant, type, series))` (pending `in_round_return_not_yet_observed` when absent; preloaded items never pass; fails if round 3 missing, outcome not_used or id not in the frozen cutoff). Handoff to the existing Persona hosted acceptance; no served pair/meeting verified here.

## Round-3 evidence cutoff (follow-up to failed exact-head acceptance on f594d6da1)
- The executor no longer does a separate GET before deciding on round 3. It asks the owner (`POST /sync {"freeze_evidence": true}`), which under the existing command lock records `evidence_cutoff.item_ids` once (idempotent on retry) and returns the record. Round 3 uses exactly that set.
- After the cutoff the chair endpoint answers 409 `evidence_cutoff_passed` (keep on the existing Research ticket / next same-series review) instead of a 200 nobody discussed. Replays of already-stored items stay no-ops. Whole-record syncs preserve the owner-held cutoff.
- Size: one small dict (timestamp + item id list) per meeting; no new writer, queue, or cleanup.
- Tests: `test_chair_evidence_during_synthesis_is_refused_not_silently_acknowledged` plus both positive cases; 169 passed in the two consultation test files (local model double only; hosted in-round observation still pending).


## Writer accounting (changed)
- `freeze_chair_evidence` adds ONE extra full `persona_meeting` lifecycle upsert plus its outbox event per meeting (at the round-2 boundary, idempotent on retry: no second write once `evidence_cutoff` exists). A chair return adds one upsert it already had. Cap: one freeze per meeting; meetings/day = existing MT cadence (<= a handful/day), so +1 upsert and +1 event per meeting/day. Bytes: the record (existing size, unchanged order of magnitude) plus ~100 B cutoff and ~150 B per item (`recorded_at`, `received_after_round`). Cleanup: existing RC3 retention owner of persona_meeting rows; no new store, queue or cleanup.
- Owner sync merges by item identity: original case/evidence-group items and their budget metadata are kept; the stored cutoff always wins over a stale snapshot; tenant is validated before any write.
## Review follow-up (this revision)

- Chair evidence keeps authorized provenance (`source_id`, `ticket_id`, `origin_meeting_id`, `source_context`, visibility markers); private markers and other-tenant items are refused before normalization; provenance is part of replay-conflict comparison.
- The owner-held body is authoritative in `new_evidence`, `case_file_items` and the evidence group; original items are kept.
- The round-3 budget check applies to every contemplated round 3 (not only when no opening evidence exists); round 3 receives the merged `case_file`.
- Existing read-only probe `acceptance/probes/meeting-action-followthrough` accepts optional `ACCEPTANCE_MEETING_ACTION_INROUND=<meeting_id>`. `check_in_round_evidence` reads the operator BFF projection (`case_file_items[].received_after_round`, round 3 positions); owner-only `new_evidence`/`evidence_cutoff` are optional. Preloaded-only or unrelated items stay pending; a missing round 3 is a violation.
- Storage: `docs/operations/storage-manifest.json` `consult_lifecycle_events.jsonl` covers the event-driven upserts (no new cadence).
- Hosted natural in-round observation remains pending; no served-pair claim.

## Review round 2 fixes

- Execution retry: the first run persists `opening_item_ids` (and `opening_evidence_status`) on the meeting. Rounds 1-2 always rebuild their provider request from these immutable opening inputs, so a retry after e.g. a blocked round-3 call replays the same idempotency content; chair evidence that arrived mid-run joins only round 3 (frozen set). No fresh idempotency keys. Size: one id list (~tens of ids) plus one short string per meeting; no new writer or cadence.
- Privacy: chair evidence is refused with `private_memory_forbidden` when the existing `_is_private_meeting_item` predicate matches before normalization (`visibility_scope=private_user`, `is_private`, `kind=persona_private_memory`, etc.), with no write.
- Tests: `test_chair_evidence_round_three_execution_retry_replays_frozen_inputs` (HTTP fixture, one injected ContributionBlocked before first round-3 obtain) and `test_chair_evidence_rejects_private_items_without_writing`; 317 passed across the three acceptance files.
- Hosted natural in-round observation remains pending; no deployed/accepted claim.
