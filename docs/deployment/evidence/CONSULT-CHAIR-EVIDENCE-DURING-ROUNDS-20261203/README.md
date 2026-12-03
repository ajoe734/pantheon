# CONSULT-CHAIR-EVIDENCE-DURING-ROUNDS-20261203

Scope: isolated repository integration fixture, model doubled. Not a hosted observation.

## Change
- Owner `/sync` (`services/consultation/main.py`) merges chair `new_evidence` already stored by the owner into any whole-record executor write (`merge_owner_chair_evidence`); stored body wins per `item_id`.
- Executor reads the owner record at the round-two boundary (`get_meeting_authoritative`, uncached) before deciding on round three; original opening evidence kept alongside additions.
- Chair evidence endpoint: replay of the same `item_id`+body is a no-op; changed body -> 409 `evidence_identity_conflict`; closed/round-3/synthesized meeting -> 409 `meeting_closed_evidence_not_usable` with the record untouched (late work stays on the Research ticket / next same-series review). Non-chair stays 403.
- Round three honors `max_rounds_with_evidence` and `max_calls_per_meeting`; a late item that does not fit is recorded as `evidence_outcome: not_used`.
- No writer/event cadence change; items add `recorded_at` and `received_after_round` (one small dict each, count bounded by existing request size).

## Tests (before -> after)
`test_persona_meetings.py`: 135 passed; `test_persona_meeting_routes.py` + `acceptance/test_meeting_action_followthrough.py`: 155 passed.
New: `test_chair_evidence_during_round_two_reaches_round_three` (round 3 prompts contain the item, no duplicate on replay), `..._after_close_is_refused_and_record_preserved`, `..._identity_conflict_and_non_chair`, `test_owner_sync_never_overwrites_acknowledged_chair_evidence`.

## Pending (separate)
Natural hosted same-meeting return: read-only check = `GET /api/consult/meetings/<id>` on a hosted meeting whose `new_evidence[].received_after_round` is 1 and `rounds` includes 3. A preloaded item cannot attest this. Handoff to the existing Persona hosted acceptance; no served pair/meeting verified here.

## Round-3 evidence cutoff (follow-up to failed exact-head acceptance on f594d6da1)
- The executor no longer does a separate GET before deciding on round 3. It asks the owner (`POST /sync {"freeze_evidence": true}`), which under the existing command lock records `evidence_cutoff.item_ids` once (idempotent on retry) and returns the record. Round 3 uses exactly that set.
- After the cutoff the chair endpoint answers 409 `evidence_cutoff_passed` (keep on the existing Research ticket / next same-series review) instead of a 200 nobody discussed. Replays of already-stored items stay no-ops. Whole-record syncs preserve the owner-held cutoff.
- Size: one small dict (timestamp + item id list) per meeting; no new writer, queue, or cleanup.
- Tests: `test_chair_evidence_during_synthesis_is_refused_not_silently_acknowledged` plus both positive cases; 169 passed in the two consultation test files (local model double only; hosted in-round observation still pending).
