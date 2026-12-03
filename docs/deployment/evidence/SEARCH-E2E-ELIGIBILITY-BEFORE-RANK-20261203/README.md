# SEARCH-E2E-ELIGIBILITY-BEFORE-RANK-20261203 Evidence

## Scope & Root Cause Class
- **Register Class:** RC2 Search E2E exclusion / CaseFile source eligibility work package (rows 509–510 of `docs/operations/problem-register.md`, continuing `#8217`, `#8373`, `#8392`, and `MEMORY-KNOWLEDGE-HOSTED-ACCEPTANCE-20261113`).
- **Owner / Reviewer:** `Antigravity2` / `Codex` (independent review).
- **Retained Separation:** `#8392` (`CONSULT-MEETING-SEARCH-SOURCE-READBACK-20261203`) retains its separate archived exact-ID path (`POST /api/search/v2/citations/resolve`) and its own independently tracked hosted chair readback.

## Summary of Source Changes
1. **PostgreSQL Pre-Ranking Eligibility (`services/search/pg_retrieval.py`, `services/search/index_pipeline.py`, `services/search/filters.py`)**
   - `PostgresRetrievalBackend.search` excludes test-origin records in SQL `WHERE` **before** ranking and `LIMIT` across all four ordinary retrieval modes (`keyword`, `full_text`, `semantic`, and both `lexical_raw` / `semantic_raw` CTEs of `hybrid`), using the exact canonical constants imported from `services/search/filters.py` (no second classifier).
   - Works immediately on **previously indexed hosted rows** (matching `metadata` and `content_ref` directly without requiring reindex) and also checks `_index_test_origin` projected from `is_test_origin_record(ko, evidence_item, bundle)` by `_knowledge_object_to_retrieval_record` for upstream-only markers on `EvidenceItem` / `EvidenceBundle`.
   - Excludes unentitled `metadata -> 'entitlement_tags'` rows before ranking so unentitled cohorts (e.g., `news-research`) cannot occupy result slots ahead of entitled sources (`paper-research`).
   - Only `purpose == "l12_e2e_readback"` with explicit `filters.include_test_origin == True` opts in to test-origin rows.
   - Meaningful natural-language wording resembling test records without test provenance is never excluded.

2. **Bounded Refill & Single Query Receipt (`services/search/gateway.py`, `services/search/main.py`)**
   - `SearchGateway.search` keeps the final authoritative per-source `context.permits(ko, evidence_item, bundle, ...)` check in effect on every backend hit.
   - When post-retrieval `permits()` rejects legacy upstream-only or newly disallowed sources, `SearchGateway.search` runs bounded `exclude_ids` refill (`<=8` rounds, `<=512` excluded IDs, `<=5.0s` deadline) plus a clean `top_k` re-rank pass so eligible hits match eligible-only control ranking and RRF scores.
   - `_CapturingBackend` retains candidates across refill rounds by ID so `_record_served_query` still writes **exactly one** `retrieval_query_log` row containing the exact served IDs in served order.

3. **Verified Token License & Source Policy Alignment (`services/search/main.py`, `services/search/filters.py`, `services/knowledge/case_file.py`)**
   - `_resolve_search_access_context` enforces verified JWT ceilings for both `license_scopes` (default baseline `{"internal", "open"}` when absent from JWT) and `entitlements` (default `{}` when absent), rejecting caller-supplied escalation with HTTP 403.
   - `SearchAccessContext.permits()` enforces `entitlement_tags` (across `EvidenceBundle` and metadata layers) plus source `license_policy` (`allowed_use` vs `purpose`, `redistribution_allowed=False` / `collector_public_web` internal-research-only and non-external audience, and `attribution_required` + `require_citations`).
   - `services/knowledge/case_file.py` aligns both ranked `_evidence()` (`POST /api/search/v2/query`) and exact `resolve_search_citation()` (`POST /api/search/v2/citations/resolve`) via `_search_caller_grants()` so an explicitly granted internal research reader presents its own token's `license_scopes` and `entitlements` while legacy/ungranted callers stay on `["internal", "open"]` and `[]`.
   - `collector_public_web` is never equated with `open`/`public`, no tenant grant is changed, and Q/C's named `strategy_seed_metadata` denial remains honestly reported when ungranted.

## Runtime Budget
- **Zero new recurring jobs, emitters, tables, columns, or persistent writers.**
- Ordinary non-test rows add 0 bytes; test-origin index rows carry `_index_test_origin: true` (~28 bytes on test rows only, disposable projection).
- Refill bounds: 0 extra queries on the clean common path; at most 8 bounded refill rounds / 512 excluded IDs / 5.0s wall-clock cap on stale/upstream-only legacy rejections.
- `docs/operations/storage-manifest.json` requires no change.

## Read-Only Hosted Verification Entry Point
- Script: `docs/deployment/evidence/SEARCH-E2E-ELIGIBILITY-BEFORE-RANK-20261203/read_hosted_search_eligibility.py`
- Uses read-only RLS transactions (`BEGIN TRANSACTION READ ONLY` + `SET LOCAL ROLE pantheon_retrieval`) and optional zero-write `POST /api/search/v2/citations/resolve`.
- Inserts zero hosted evidence, writes zero durable query logs/snapshots, mutates no historical minutes or permissions, and honestly reports `missing_accessible_positive` when hosted tokens/datasets lack `collector_public_web` / `strategy_seed_metadata` grants.

## Delivery States
- **Source:** implemented and locally verified (unit + full regression + real PostgreSQL 16 / pgvector 0.8.0 / offline `intfloat/multilingual-e5-large` reproducers).
- **Merged / Deployed / Hosted Accepted:** not yet merged, not yet deployed, not yet accepted on hosted dev (pending independent Codex review, merge to `dev`, exact FE/BFF deploy, and post-deploy read-only hosted check).
