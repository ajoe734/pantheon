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

3. **Read-only acceptance helper (`acceptance/meeting_action_followthrough.py`, `read_hosted_search_readback.py`)**:
   - Adds `check_archived_search_readback` to validate the 6 retained archived fixture citations across both readers (`mtg-4aa14e1dff8715bf` × 3, `mtg-c7bc36c4e4522551` × 3, `mtg-b6daec0bc86b1651` × 0) and an optional ordinary business source without leaking raw text, URLs, or exception bodies, honestly labeling unavailable public sources (`none_available`) without fabricating sources, meetings, or copied tokens.

## Runtime, Read, Timeout, and Storage Budget

- **No new recurring job, timer, daemon, service, catalog, index, table, queue, permission, service principal, or model tool.**
- **Existing owner reads per citation**: at most **3 indexed per-tenant point reads** on Search's existing `PostgresStreamingEvidenceRepository` (`get_knowledge_object`, `get_evidence_item`, `get_bundle` against `source_ingest.source_evidence`). Zero corpus scans, zero ranking queries, zero Search ranking snapshots (`search_index_snapshots` / `search-index.jsonl`), zero `retrieval_query_log` rows, zero evidence writes.
- **Per-invocation limits & timeout**:
  - Count cap: **<= 64 unique** `(tenant_id, knowledge_object_id, evidence_bundle_id, effective_persona_id, persona_reader, principal_digest)` Search exact-citation calls per Observe or independent chair readback invocation (shared in-invocation cache isolates authorization by effective persona and reader/principal without storing raw bearer tokens; released on return).
  - Shared deadline / timeout: `min(10.0, search_timeout_seconds(env))` (default **8.0 s**, clamped **[1.0 s, 10.0 s]** via existing `PANTHEON_CASE_FILE_SEARCH_TIMEOUT_SECONDS`); socket timeout uses remaining deadline; expiration fails closed with `search_source_read_budget_exceeded`.
  - Reply byte cap: **65,536 bytes (64 KiB)** per HTTP reply (`CITATION_RESOLVE_MAX_REPLY_BYTES`); typical receipt ~280 bytes.
- **Cadence & hosted-scale bounds**:
  - Request-driven only on existing daily Persona Observe (`<= 3` enrolled trading personas/day -> `<= 192` Search citation POSTs/day, `<= 576` indexed PG point reads/day, `<= 12 MiB/day` worst-case transfer, typical `<= 64 KiB/day`) and existing Consultation chair readbacks (same `<= 64` reads / `<= 4 MiB` worst-case transfer per invocation).
- **Daily added persistent storage**: **0 bytes/day** (zero persistent files, tables, snapshots, query logs, or caches written; no new cleanup job needed).

## Delivery States (Separated)

- **Source**: Implemented on `task/CONSULT-MEETING-SEARCH-SOURCE-READBACK-20261203` with isolated positive and negative tests through the real installed Search FastAPI app, common CaseFile client, Consultation chair backend, ordinary Persona reader, and acceptance followthrough verifier. Ready for independent review (`Codex`) and `dev` merge.
- **Deployed**: Not yet deployed on hosted dev (awaits independent review, merge to `dev`, and Root dev deployment).
- **Hosted readback**:
  - *Pre-deploy read-only baseline (2026-12-03 17:54–18:20Z, coordinator/operator evidence)*: Search `PostgresStreamingEvidenceRepository` resolved all 3 original `KnowledgeObject`/`EvidenceItem`/`EvidenceBundle` triples in 9 indexed point reads (all 3 `is_test_origin=true`); Consultation CaseFile Search port is configured (`recognized_search_endpoint=true`, `existing_reader_configured=true`); 8,069 `tenant-dev` rows across the 6 business source types have `0` literal `public` index access scopes (quantifying why `#8377`'s literal `public` check could not admit ordinary business evidence).
  - *Post-deploy hosted readback*: Pending deployment of this PR on an exact hosted FE/BFF pair; run `docs/deployment/evidence/CONSULT-MEETING-SEARCH-SOURCE-READBACK-20261203/read_hosted_search_readback.py` read-only inside the deployed `consultation-svc` container against the 6 retained archived references and an existing ordinary business source if one exists (labeling unavailable honestly without artificial sources or copied credentials).

## Problem Register Attachments

Attached in `docs/operations/problem-register.md`:
- WP2.3 row (line 400): attached both `CONSULT-MEETING-SEARCH-SOURCE-READBACK-20261203` (evidence-reader instance) and `TRADE-LESSON-ORIGINAL-GOVERNANCE-REVIEW-20261203` (existing PTJ-005 / WP2.3 sensitive-original-lesson governance work).
- RC2 deployed E2E test-records Search row (line 508): linked `CONSULT-MEETING-SEARCH-SOURCE-READBACK-20261203` as the archived meeting-citation readback follow-up.
