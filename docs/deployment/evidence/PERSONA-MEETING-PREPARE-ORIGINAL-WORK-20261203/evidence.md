# PERSONA-MEETING-PREPARE-ORIGINAL-WORK-20261203

Scope: source-level proof through the actual controller / trigger / case-file / owner-reader entry points
(Research HTTP and Search are contract stubs). No hosted mutation, no hosted model event, no deployment claimed.

## What changed and where
| Acceptance | Owner file | Proof |
|---|---|---|
| 1 prompt | `integrations/openclaw/persona_ooda_runtime.py` | `test_brokered_prompt_teaches_original_work_and_consult_request_fields_without_quota` |
| 2 refs + query | `services/persona/meeting_triggers.py`, `services/consultation/meetings.py`, `services/knowledge/case_file.py`  | `test_consult_request_forwards_question_and_only_permitted_public_refs`, `test_same_strategy_two_questions_issue_distinct_search_queries` |
| 3 MT-2 | `meeting_triggers.py`, `persona_cycle_controller.py` | `test_mt2_*` (links, same-set-next-week, new-candidate-equal-count, week fallback), `test_prior_governed_lessons_*` |
| 4 duplicate | `persona_cycle_controller.py::_resolve_historical_duplicate` | `test_open_duplicate_resolves_*`, `test_original_listed_first_*`, `test_unverified_citation_*`, `test_prose_source_action_id_*`, `test_unavailable_original_*` |
| 5 acceptance | `acceptance/persona_day.py::classify_meeting_origin`, `meeting_origins` (read-only entry via `run(meeting_ids=)` / `ACCEPTANCE_MEETING_IDS`) | `acceptance/test_persona_day.py` (consult_request join, citation delivery vs relevance, known E2E excerpt, scope/question mismatch) |

## Owner recheck of b97f71e9d (second round)
- Duplicate identity: read from the original's owner lifecycle history (a `return` event whose `review_source` is the duplicate's meeting), not its current state. While runnable the original is the actionable work; once resubmitted, waiting for input or accepted the duplicate is `covered` (never runnable, `superseded_duplicates[].original_state`), and unrelated/unverified citations stay independent. Tests: `test_duplicate_stays_covered_after_the_original_moves_on`, `test_history_without_this_meetings_return_*`, and the real-owner `test_historical_duplicate_follows_the_real_owner_through_resubmit_and_accept` (skips without an isolated PostgreSQL DSN; not run in this worker).
- MT-2 identity: candidate id + status + governance reason; receipts recorded before the identity existed are aliased through the same tenant/persona packet's retained governance and the same trigger, so the first new-version cycle does not reopen the obligation, dead-letter recovery still reads the earlier meeting, and a changed reason or id opens. Tests: `test_mt2_same_unresolved_obligation_recorded_before_the_upgrade_is_not_reopened`, `test_mt2_changed_reason_or_candidate_*`, `test_mt2_preupgrade_dead_lettered_opening_is_still_recovered`.
- Search query on empty/unavailable: `groups.evidence.search_query` / `search_request_id` (the bounded request sent), question-driven calls only; added only for the meeting composer (`record_search_request=True`); the default case-file output and its schema are unchanged. Tests: `test_empty_and_unavailable_search_keep_the_query_actually_sent`, `test_meeting_case_file_and_operator_readback_keep_the_actual_search_query` (formal composer + meeting detail readback).
- Origin classifier: now has a read-only entry point; requires a matching `consult_request` proposal; `citation_delivered` is separate from `cites_relevant_evidence`, which stays `null` (unproven) unless question, scope, sourced item and question-bearing retrieval all line up. No keyword judgement, quota or writer.
- Chair-produced ticket subject (Gateway schema/prompt, consultation validation) is carried on this PR; its scope against execute-plans #1179 is unconfirmed and left to the owner/chair decision. No status change implied.

## Persistent size (acceptance 5)
- `observe.lesson_endorsement_waiting`: at most 691 bytes (8 ids, 20 pending), only when a prior governed result has pending candidates.
- `meeting_actions.superseded_duplicates`: 165 bytes per verified duplicate; `superseded_duplicate_ids` 76 bytes on the original row. Absent otherwise.
- Case file: each Search item carries `subject_fields.search_query` (the query actually sent) only when a question drove it; the case-file schema, body keys and digest are unchanged for questionless consumers.
- No new writes, no new hosted jobs, no change to caps or cadence. Candidate links reuse the already-produced governed result (no second governance write, no extra owner read).

## Not proven (accurate status)
- 0 model opening receipts exist in the baseline (25 packets, 20 proposal lists, nine other openings); none are claimed here.
- Whether a real model now proposes with `question` and cited items, the Search queries on hosted, Qinghe's resubmission of `rt-action-978778a2e816de5292558b64c31fb79e`, and later decision use await fresh events (`PERSONA-CYCLE-RECONNECT-HOSTED-ACCEPTANCE-20261112`).
- The historical open duplicate `rt-action-5ee04f8ab2ab649d87a377035cdac83e` is left untouched; its disposition stays with the Research owner.

## Operator BFF retention (third round)
- `services/control-plane/bff/meetings/client.py::_shape_evidence_search` projects `evidence_search` (status, bounded query, request_ref, result_count, bounded unavailable reasons) from the stored `groups.evidence` through the existing `shape_meeting_detail`. No second endpoint, no hit rows added, raw `case_file` not exposed.
- Test: `test_operator_detail_keeps_actual_search_query_and_request_ref[hit|empty|unavailable]` through both real operator detail routes (`services/control-plane/bff/tests/test_meetings_views.py`; 43 passed).
- Relevance remains unproven without an attributable model/chair or Research-owner evaluation (aa9ae5f3a).

## Same registered proposal positive (PR8349 follow-up)
- The positive no longer reads a never-produced `meeting.evidence_assessments`. `acceptance/persona_day.py::classify_meeting_origin` reads the Persona's own recorded consult_request `parameters.evidence_assessments` ({item_id, role support|comparator|unresolved, summary}), matched to the same cited item that reached the meeting, the same question and the matched opening receipt. `unresolved` is not a relevance claim.
- Excluded: test-origin items, and operator `evidence_search.status` of empty/unavailable. No second judge, score, store, service or model call; the ordinary prompt teaches the optional field only.
- Tests: `acceptance/test_persona_day.py`, `integrations/openclaw/test_persona_ooda_runtime.py` (99 passed); persona controller/trigger suites 182 passed.
- Still unproven: a real hosted model proposal carrying these assessments; observational until fresh events.

## PR8349 direct owner fact replay (head after 1130af556)
`classify_meeting_origin` now judges each assessed shared item on its own origin. A search excerpt still needs its own
usable source/citations, the question in its retrieval query and an ok Search outcome. A versioned owner fact
(`source_id` containing `@`, `retrieval_mode=owner_read`) is validated on the owner read; empty/unavailable Search
only describes Search. The public query is read from `evidence_search.query`. Unassessed, unresolved, other-item,
test-origin, unversioned and non-owner-read controls remain unproven. Replay of the five-case reproducer:
`direct-owner-fact-replay.json` (direct fact True, searched article True, unassessed None, unresolved None, direct fact
with Search unavailable True). Local stand-in owners; no hosted opening, no live model claimed.
Tests: acceptance/test_persona_day.py + test_meeting_action_followthrough.py 193 passed.
