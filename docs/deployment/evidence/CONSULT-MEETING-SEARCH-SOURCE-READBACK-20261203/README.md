# Archived Meeting Search-Citation Readback via Authenticated Search

Task: `CONSULT-MEETING-SEARCH-SOURCE-READBACK-20261203` (WP2.3 / RC2).
Owner: `Antigravity`; independent reviewer: `Codex`. Delivery target: `dev`.

## Summary

Completes the `#8377` (`PERSONA-MEETING-ACTION-RETURN-SOURCES-20261203`) chair and ordinary source readback for frozen `search_excerpt` citations within existing permissions and Search infrastructure:

1. **Authenticated exact-identity Search read (`services/search/filters.py`, `services/search/gateway.py`, `services/search/main.py`)**:
   - Adds `POST /api/search/v2/citations/resolve` backed by `SearchGateway.resolve_citation(CitationResolutionRequest, SearchAccessContext)`.
   - Reuses Search's existing JWT authentication (`_authenticate_search_request`, `_SEARCH_READ_ROLES`), caller/tenant/scope verification (`_resolve_search_access_context`), and per-tenant Source evidence point-read port (`get_knowledge_object`, `get_evidence_item`, `get_bundle` — at most 3 indexed point reads per citation; never calls `list_knowledge_objects`, `retrieval_backend.search`, `record_query`, or `index_store.append_snapshot`).
   - Applies Search origin/access/license/sensitivity/role/capital-pool/environment/time/purpose/citation filters across all three evidence layers (`KnowledgeObject`, `EvidenceItem`, `EvidenceBundle`) plus `shared_visibility_only=True` (rejecting non-empty `persona_scope`, non-empty `workspace_scope`, and explicit private metadata).
   - Enforces the existing `include_test_origin` purpose guard (`decision_case_file` always forces `include_test_origin=False`).
   - Collapses missing/deleted/foreign-tenant/private/restricted states into an identical opaque `citation_not_accessible` refusal before checking exact bundle match, avoiding private existence oracles. Separates caller request/policy validation (HTTP 400/403 before touching the repository) from owner reads/deserialization (any repository/model parsing failure returns a fixed sanitized HTTP 503 `search_evidence_repository_unavailable`). Never returns raw source text, URLs, metadata, or exception bodies.

2. **Common CaseFile Search client & consolidated Consultation/Persona readback (`services/knowledge/case_file.py`, `services/consultation/meeting_outputs.py`)**:
   - Adds `search_owner_from_env` and `resolve_search_citation` in `services/knowledge/case_file.py` sharing the exact CaseFile Search constants (`purpose="decision_case_file"`, the 6 `#8373` business `source_types`: `news`, `social`, `paper`, `filing`, `macro`, `internal_note`, `environment="paper"`, and committee `access_scopes`/`license_scopes`/`sensitivity_scopes`).
   - Replaces `#8377`'s unreachable Consultation direct Source Ingestion branch and literal `"public"`-only predicate in `services/consultation/meeting_outputs.py::_archived_search_source` with the consolidated CaseFile Search client.
   - Consultation (`persona_reader=False`) uses its already-configured `PANTHEON_SEARCH_API_URL` + `PANTHEON_SEARCH_SERVICE_TOKEN` (and `_FILE`); Persona (`persona_reader=True`) uses `PERSONA_SEARCH_SERVICE_TOKEN` (and `_FILE`, falling back to `PANTHEON_SEARCH_SERVICE_TOKEN` / `_FILE`). Independent Persona Source Ingestion callers (`PERSONA_SOURCE_INGEST_SERVICE_TOKEN` / `PERSONA_POOL_SOURCE_READ_TOKEN`) remain untouched.
   - Preserves OpenClaw formal consultation deny-all posture, original meeting/tenant/ticket version and digest bindings, and `#8377`'s valid `pool@8`, `pool@14`, and `member_virtual_book` snapshot bindings.

3. **Formal meeting prompt & citation screening (`services/consultation/meetings.py`) — `DEC03_FORMAL_SHARED_ARCHIVE_SOURCE` follow-up after `#8392` (`1980373579`)**:
   - Consumes the exact same authenticated common Search citation check (`_archived_search_source` -> `resolve_search_citation`) before outbound formal participant/chair prompts and effective citation validation in `execute_persona_meeting`, covering both saved/restarted (`stored_resume`) and explicitly supplied (`supplied_at_open`) shared Search evidence across all case-file groups, top-level items, and `case_file_items`.
   - Screens late chair evidence recorded via `record_chair_new_evidence` (preserving `evidence_bundle_id` in `_EVIDENCE_PROVENANCE_KEYS` and `_evidence_body` conflict checks) before Round 3 and Chair Synthesis; merges owner-acknowledged late evidence cleanly on local `ConsultationStore` as well as HTTP `/sync`, withholds ineligible late Search items (recording `evidence_outcome: not_used` when zero eligible late items survive), and refreshes only the per-phase Search deadline after Rounds 1–2 LLM turns while keeping all cached opening verdicts and the shared `<= 64` unique-read cap.
   - Blocks all exposed aliases of withheld Search items (`item_id`, `id`, `source_id`, `evidence:search_excerpt:<source_id>`, `evidence_bundle_id`, and secondary `cited_refs`/`citations` without ever allowing a withheld Search item to block an eligible Search item or non-Search fact), validates `citations`, `claims`, `summary_evidence_refs`, and round `proposals[*].citations`, filters disallowed citations out of `anonymise_round_positions` (`prior_round_positions`), skips blocked Search IDs on evidence attachments and dissent fallback, and preserves original stored `meeting["case_file"]`, `digest`, `case_file_items`, valid ordinary citations even with test-resembling wording, prompt idempotency/replay fingerprints, and fail-closed denied/unavailable semantics.

4. **Read-only acceptance helper (`acceptance/meeting_action_followthrough.py`, `read_hosted_search_readback.py`)**:
   - Adds `check_archived_search_readback` to validate the 6 retained archived fixture citations across both readers (`mtg-4aa14e1dff8715bf` × 3, `mtg-c7bc36c4e4522551` × 3, `mtg-b6daec0bc86b1651` × 0) and an optional ordinary business source without leaking raw text, URLs, or exception bodies, honestly labeling unavailable public sources (`none_available`) without fabricating sources, meetings, or copied tokens.
   - Extends `read_hosted_search_readback.py` (`consultation_chair` reader) with an in-memory, read-only `_check_formal_prompt_screening` check over the retained archived cases (zero store writes, zero meetings, zero model calls, zero Search ranking queries).

## Runtime, Read, Timeout, and Storage Budget

- **No new recurring job, timer, daemon, service, catalog, index, table, queue, permission, service principal, broker, migration, or model tool.**
- **Existing owner reads per citation**: at most **3 indexed per-tenant point reads** on Search's existing `PostgresStreamingEvidenceRepository` (`get_knowledge_object`, `get_evidence_item`, `get_bundle` against `source_ingest.source_evidence`). Zero corpus scans, zero ranking queries, zero Search ranking snapshots (`search_index_snapshots` / `search-index.jsonl`), zero `retrieval_query_log` rows, zero evidence writes.
- **Per-invocation limits & timeout**:
  - Count cap: **<= 64 unique** `(tenant_id, knowledge_object_id, evidence_bundle_id, effective_persona_id, persona_reader, principal_digest)` Search exact-citation calls per Observe, independent chair readback, or formal `execute_persona_meeting` invocation (shared in-invocation cache isolates authorization by effective persona and reader/principal without storing raw bearer tokens; released on return).
  - Shared deadline / timeout: `min(10.0, search_timeout_seconds(env))` (default **8.0 s**, clamped **[1.0 s, 10.0 s]** via existing `PANTHEON_CASE_FILE_SEARCH_TIMEOUT_SECONDS`) per screening phase (opening / Round-3 late evidence); socket timeout uses remaining deadline; expiration fails closed with `search_source_read_budget_exceeded`.
  - Reply byte cap: **65,536 bytes (64 KiB)** per HTTP reply (`CITATION_RESOLVE_MAX_REPLY_BYTES`); typical receipt ~280 bytes.
- **Cadence & hosted-scale bounds**:
  - Request-driven only on existing daily Persona Observe (`<= 3` enrolled trading personas/day -> `<= 192` Search citation POSTs/day, `<= 576` indexed PG point reads/day, `<= 12 MiB/day` worst-case transfer, typical `<= 64 KiB/day`) and existing Consultation chair readbacks / formal meetings (weekly MT-1 / lesson-driven MT-2 / on-demand; same `<= 64` unique reads / `<= 4 MiB` worst-case transfer per invocation, typical `<= 4` reads / `<= 2 KiB` per meeting).
- **Daily added persistent storage**: **0 bytes/day** (zero persistent files, tables, snapshots, query logs, or caches written; no new cleanup job needed).

## Delivery States (Separated)

- **Source**:
  - Prior `#8392` (exact Codex-reviewed `ebf6edb1c566a55dba52f6cdad51f94a3781bb19`): **merged** into `dev` as `1980373579c5047e79420c9ab0b63f5dc6b92bdd`.
  - Formal-path follow-up (`DEC03_FORMAL_SHARED_ARCHIVE_SOURCE`, `services/consultation/meetings.py` + isolated formal/late-chair/fault/budget tests + updated read-only hosted script + register entries): implemented on `task/CONSULT-MEETING-SEARCH-SOURCE-READBACK-20261203` from `68a5c8c172` and locally verified (including the external `test_archived_formal_prompt.py` reproducer moving from 4 failed/2 passed to 6 passed/0 failed). Ready for independent review (`Codex`) and `dev` merge.
- **Deployed**: Not yet deployed on hosted dev (Root `47182018543` serves BFF `8090f759484aee1559fc1ffd09168edc09dbe10d`, pre-`#8392`; awaits independent review, merge to `dev`, and Root dev deployment).
- **Hosted readback**:
  - *Pre-deploy read-only baselines (2026-12-03 17:54–21:40Z, coordinator/operator evidence)*:
    - Search `PostgresStreamingEvidenceRepository` resolved all 3 original `KnowledgeObject`/`EvidenceItem`/`EvidenceBundle` triples in 9 indexed point reads (all 3 `is_test_origin=true`); Consultation CaseFile Search port is configured (`recognized_search_endpoint=true`, `existing_reader_configured=true`); 8,069 `tenant-dev` rows across the 6 business source types have `0` literal `public` index access scopes (quantifying why `#8377`'s literal `public` check could not admit ordinary business evidence).
    - Root `47182018543` (`hosted-historical-formal-positions.json`, 2026-12-03 21:40Z GET-only): Qinghe `mtg-4aa14e1dff8715bf` (`in_round`, `dead_letter`) holds 3 historical opening fixture IDs and 1 saved round-1 position explicitly citing `ko-evi-04275e27f59d0886-15f6d52a7ec6`; Chengchuan `mtg-c7bc36c4e4522551` holds 3 opening entries with 0 exact citations in 4 stored positions; Qinghe reopen `mtg-b6daec0bc86b1651` holds 0.
  - *Post-deploy hosted readback*: Pending deployment of both `#8392` and this formal-path PR on an exact hosted FE/BFF pair; run `docs/deployment/evidence/CONSULT-MEETING-SEARCH-SOURCE-READBACK-20261203/read_hosted_search_readback.py` read-only inside the deployed `consultation-svc` container against the 6 retained archived references (both direct citation readback and in-memory formal prompt screening) and an existing ordinary business source if one exists (labeling unavailable honestly without artificial sources or copied credentials).

## Problem Register Attachments

Attached in `docs/operations/problem-register.md`:
- WP2.3 row (line 401): attached `CONSULT-MEETING-SEARCH-SOURCE-READBACK-20261203` (both `#8392` evidence-reader merge and `DEC03_FORMAL_SHARED_ARCHIVE_SOURCE` formal-path instance) and `TRADE-LESSON-ORIGINAL-GOVERNANCE-REVIEW-20261203` (existing PTJ-005 / WP2.3 sensitive-original-lesson governance work).
- RC2 deployed E2E test-records Search row (line 509): linked `CONSULT-MEETING-SEARCH-SOURCE-READBACK-20261203` including both `#8392` and the `DEC03_FORMAL_SHARED_ARCHIVE_SOURCE` formal-path follow-up.
