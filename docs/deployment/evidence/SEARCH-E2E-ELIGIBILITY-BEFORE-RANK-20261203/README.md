# SEARCH-E2E-ELIGIBILITY-BEFORE-RANK-20261203 Evidence

## Scope & Root Cause Class
- **Register Class:** RC2 Search E2E exclusion / CaseFile source eligibility work package (rows 509–510 of `docs/operations/problem-register.md`, continuing `#8217`, `#8373`, `#8392`, and `MEMORY-KNOWLEDGE-HOSTED-ACCEPTANCE-20261113`).
- **Owner / Reviewer:** `Antigravity2` / `Codex` (independent review).
- **Retained Separation:** `#8392` (`CONSULT-MEETING-SEARCH-SOURCE-READBACK-20261203`) retains its separate archived exact-ID path (`POST /api/search/v2/citations/resolve`) and its own independently tracked hosted chair readback.

## Summary of Source Changes
1. **PostgreSQL Pre-Ranking Eligibility (`services/search/pg_retrieval.py`, `services/search/index_pipeline.py`, `services/search/filters.py`)**
   - `PostgresRetrievalBackend.search` excludes test-origin records in SQL `WHERE` **before** ranking and `LIMIT` across all four ordinary retrieval modes (`keyword`, `full_text`, `semantic`, and both `lexical_raw` / `semantic_raw` CTEs of `hybrid`), using the exact canonical constants imported from `services/search/filters.py` via shared `_test_origin_sql_predicate()` (no second classifier).
   - Works immediately on **previously indexed hosted rows** (matching `metadata` and `content_ref` directly without requiring reindex) and also checks `_index_test_origin` projected from `is_test_origin_record(ko, evidence_item, bundle)` by `_knowledge_object_to_retrieval_record` for upstream-only markers on `EvidenceItem` / `EvidenceBundle`.
   - Excludes unentitled `metadata -> 'entitlement_tags'` rows before ranking so unentitled cohorts (e.g., `news-research`) cannot occupy result slots ahead of entitled sources (`paper-research`).
   - Only `purpose == "l12_e2e_readback"` with explicit `filters.include_test_origin == True` opts in to test-origin rows.
   - Meaningful natural-language wording resembling test records without test provenance is never excluded.

2. **Bounded Upstream Provenance & Entitlement Incremental Invalidation (`services/search/pg_retrieval.py`, `services/search/index_pipeline.py`)**
   - `PostgresRetrievalBackend.indexed_document_eligibility_states()` (RLS-scoped, sharing `_test_origin_sql_predicate()`) reports `(is_active, effective_test_origin, projected_entitlement_tags, license_scope)` for indexed IDs.
   - `IncrementalIndexPipeline` compares canonical `_desired_eligibility_state(ko, repo)` in `_objects_missing_from_backend()` (non-streaming) and Phase C rolling page audit (`_run_streaming()`), and also considers `EvidenceItem` / `EvidenceBundle` timestamps in `_object_effective_time()`.
   - In-place `EvidenceItem` / `EvidenceBundle` provenance or entitlement corrections (including removals with unchanged KO timestamps) refresh on normal incremental runs within existing batch/page/time bounds — no `force_full`, no broad per-request reindex, and zero new storage or checkpoints.

3. **Bounded Refill, Incomplete/Unavailable Propagation & Single Query Receipt (`services/search/gateway.py`, `services/search/main.py`, `services/knowledge/case_file.py`)**
   - `SearchGateway.search` keeps the final authoritative per-source `context.permits(ko, evidence_item, bundle, ...)` check in effect on every backend hit.
   - When post-retrieval `permits()` rejects legacy upstream-only or newly disallowed sources, `SearchGateway.search` runs bounded `exclude_ids` refill (`<=8` rounds, `<=512` excluded IDs, `<=5.0s` deadline) plus clean `top_k` re-rank.
   - When refill stops before exhausting the backend because of time budget, round limit, or excluded-ID cap (including mid-round deadline expiry), `GovernedSearchResponse` conveys `results_incomplete=True` with a closed `incomplete_reason` (`refill_time_budget_exceeded` | `refill_round_limit_reached` | `refill_excluded_id_cap_reached`), preserving any admissible partial results and true exhausted empty semantics (`results_incomplete=False`), bounds, and single `retrieval_query_log` receipt (`_CapturingBackend`).
   - `services/knowledge/case_file.py` `_evidence()` maps `results_incomplete=True` to `truncated=True` and `unavailable=[{"owner": "search_gateway", "reason": "search_incomplete:<closed-code>"}]`, yielding schema-valid `status="unavailable"` (with `reason`) when 0 items were returned or `status="partial"` when admissible partial items exist, flowing into Persona and Consultation formal prompts without leaking hidden counts or metadata.

4. **Verified Token License & Source Policy Alignment (`services/search/main.py`, `services/search/filters.py`, `services/knowledge/case_file.py`)**
   - `_resolve_search_access_context` enforces verified JWT ceilings for both `license_scopes` (default baseline `{"internal", "open"}` when absent from JWT) and `entitlements` (default `{}` when absent), rejecting caller-supplied escalation with HTTP 403.
   - `SearchAccessContext.permits()` and PostgreSQL pre-ranking SQL enforce explicit source-owner `entitlement_tags` uniformly across all license categories (Source SD §8.3 / SA-16 §13.1, with no blanket non-collector license exemption; classification metadata such as `tags`, `source_class`, and `official_reference_truth` are distinct from `entitlement_tags`) plus source `license_policy` (`allowed_use` vs `purpose`, `redistribution_allowed=False` / `collector_public_web` internal-research-only and non-external audience, and `attribution_required` + `require_citations`).
   - `services/knowledge/case_file.py` aligns both ranked `_evidence()` (`POST /api/search/v2/query`) and exact `resolve_search_citation()` (`POST /api/search/v2/citations/resolve`) via `_search_caller_grants()` to present the token's own `license_scopes` and `entitlements` while preserving `CASE_FILE_SEARCH_ACCESS_SCOPES` (so under-scoped `access_scopes` tokens still fail with HTTP 403 as required by `#8392`) and keeping legacy/ungranted callers on `["internal", "open"]` and `[]`.
   - `collector_public_web` is never equated with `open`/`public`, no tenant grant is changed, and Q/C's named `strategy_seed_metadata` denial remains honestly reported when ungranted.

## Runtime Budget
- **Zero new recurring jobs, emitters, tables, columns, or persistent writers.**
- Ordinary non-test rows add 0 bytes; test-origin index rows carry `_index_test_origin: true` (~28 bytes on test rows only, disposable projection).
- Refill bounds unchanged: 0 extra queries on the clean common path; at most 8 bounded refill rounds / 512 excluded IDs / 5.0s wall-clock cap on stale/upstream-only legacy rejections.
- `docs/operations/storage-manifest.json` requires no change.

## Read-Only Hosted Verification Entry Point
- Script: `docs/deployment/evidence/SEARCH-E2E-ELIGIBILITY-BEFORE-RANK-20261203/read_hosted_search_eligibility.py`
- Uses read-only RLS transactions (`BEGIN TRANSACTION READ ONLY` + `SET LOCAL ROLE pantheon_retrieval`) and optional zero-write `POST /api/search/v2/citations/resolve`.
- Exports only redacted claim-presentation booleans (zero credentials, content, or raw claim values).
- Never calls raw license-category cohort counts "accessible" or `ok_readonly_verified`: checks full index eligibility (`entitlement_tags`, ACL, audience, test-origin), propagates optional exact-read rejection as `exact_ordinary_citation_rejected` (exit 1), distinguishes `missing_accessible_positive` (with `reader_missing_required_entitlement` / `reader_missing_required_license_scope` / `reader_ineligible_for_acl_or_scope`), `no_post_release_positive_evidence` (with explicit `no_post_release_reason`), `reader_unconfigured`, `reader_ineligible_role_or_audience`, and `failed_e2e_leak_in_receipts`, and preserves pre-`--since`, unbound, and non-ordinary receipt history as informative without crediting it.
- Credits `ok_readonly_verified` only from (1) authenticated Search owner exact eligibility (`owner_exact_ordinary_citation`), or (2) verified post-release ordinary CaseFile receipts (`post_release_ordinary_receipts`) that satisfy an explicit `--since` release boundary AND ordinary CaseFile/meeting/Persona attribution (`caller_decision_type in DECISION_TYPES`, `request_id` matching `case-file-<session_id>`, valid `source_event_id` with null `attribution_missing_reason`, `retrieval_mode == "hybrid"`, non-empty matching `persona_id`, and `workspace_id == tenant_id`, plus optional `--decision-type`, `--source-event-id`, and `--session-id` filters). Omitting `--since` never labels any receipt as post-release.
- Pre-deploy hosted claim-presentation observation on paired Root `47182018543` (FE `c3e036c5a1b462a501679b81a518a51c3c15dd82`, BFF `8090f759484aee1559fc1ffd09168edc09dbe10d`): both live readers' ordinary ranked CaseFile credential selections and Persona's ordinary exact-source credential selection currently present no `license_scopes` or `entitlements` claim (neither `collector_public_web` nor `paper-research`); this observation is kept beside hosted positive/absence acceptance without inferring whole-tenant access or changing grants.

## Delivery States
- **Source:** implemented and locally verified (unit + full search/case_file/source_ingestion connector positive+denied/consultation/persona CI regressions + real PostgreSQL 16 / pgvector 0.8.0 / offline `intfloat/multilingual-e5-large` reproducers for 1/3/8 capacity, collector licence, bounded slow-read incompleteness, P1 bundle correction incremental refresh, P2 probe verdicts, and R3 `verify_real_reader_evidence.py` 12-case receipt-binding & release-boundary proof).
- **Merged / Deployed / Hosted Accepted:** not yet merged, not yet deployed, not yet accepted on hosted dev (pending independent Codex review, merge to `dev`, exact FE/BFF deploy, and post-deploy read-only hosted check).
