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
| 5 acceptance | `acceptance/persona_day.py::classify_meeting_origin` | three tests in `acceptance/test_persona_day.py` |

## Persistent size (acceptance 5)
- `observe.lesson_endorsement_waiting`: at most 691 bytes (8 ids, 20 pending), only when a prior governed result has pending candidates.
- `meeting_actions.superseded_duplicates`: 165 bytes per verified duplicate; `superseded_duplicate_ids` 76 bytes on the original row. Absent otherwise.
- Case file: each Search item carries `subject_fields.search_query` (the query actually sent) only when a question drove it; the case-file schema, body keys and digest are unchanged for questionless consumers.
- No new writes, no new hosted jobs, no change to caps or cadence. Candidate links reuse the already-produced governed result (no second governance write, no extra owner read).

## Not proven (accurate status)
- 0 model opening receipts exist in the baseline (25 packets, 20 proposal lists, nine other openings); none are claimed here.
- Whether a real model now proposes with `question` and cited items, the Search queries on hosted, Qinghe's resubmission of `rt-action-978778a2e816de5292558b64c31fb79e`, and later decision use await fresh events (`PERSONA-CYCLE-RECONNECT-HOSTED-ACCEPTANCE-20261112`).
- The historical open duplicate `rt-action-5ee04f8ab2ab649d87a377035cdac83e` is left untouched; its disposition stays with the Research owner.
