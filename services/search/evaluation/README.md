# Real-query retrieval evaluation

`run_retrieval_eval.py` scores queries that the live Search path recorded in
`retrieval_query_log`, using labels verified against owner receipts.
It writes to no store and generates no query set. The five-mode
comparison comes from `replay_rankings.py`, which re-ranks the same labelled
batch read-only using the signed `replay_context` receipts persisted in
`retrieval_query_log` (or an explicit `--replay-contexts` JSON file); without
signed receipts and `PANTHEON_REPLAY_CONTEXT_KEY`, nothing is replayed and no
embedding model is loaded.

```bash
python -m services.search.evaluation.run_retrieval_eval \
  --tenant <tenant> --persona <authorized-persona> [--persona ...] \
  [--replay-contexts <contexts.json>] [--evidence-store <evidence.jsonl>] \
  --report <report.json>
```

`ranx` is pinned in `services/search/requirements.lock`. `--dsn` defaults to
`PANTHEON_SEARCH_POSTGRES_DSN`.

## Labels and scope

Inventory and evaluation count a source only when the deciding owner cited it
or a verified Memory usefulness receipt marked it `helped`. The tenant, authorized
persona, caller, unique event and exact request must match. The source must
also appear in that request’s results. Retries for the same event are excluded,
including duplicates visible beyond the read limit. A public log row without
the subject persona cannot establish ownership. The request ID must match
the one derived from the caller and event, and any search request ID recorded
in the case file must agree.

Persona outcome receipts and Memory usefulness marks must each carry a
nonempty `decision_id` that exactly matches their map key. The evaluator
also checks that Persona could have generated that ID from the query's
tenant, persona, deciding packet and a decision index.
For a Memory usefulness mark, only the first entry in `evidence_refs`
identifies the deciding packet. Later snapshots cannot fill a missing
or blank first entry.

The log pairs hit IDs with source event IDs by position. A missing value
cannot shift a citation to a neighboring hit. If the two arrays differ in
length, only direct source event matches count. A reference that resolves
to multiple sources disqualifies the request.

The evaluator leaves manual annotations in `retrieval_query_labels` untouched
and never reads them. A signed replay context establishes access for replay.
It cannot establish relevance. Persona-private rows require an explicit
`--persona` scope under RLS.

## Read-only cohort inventory

For `RETRIEVAL-MODEL-EVAL-REAL-QUERIES-20261113`, run this in the authorized
environment before scheduling a five-mode comparison. Use the same tenant,
persona scopes, owner sources and read limits as the intended evaluation.

```bash
python -m services.search.evaluation.run_retrieval_eval --inventory-only \
  --tenant <tenant> --persona <authorized-persona> [--persona ...]
```

The inventory uses the normal RLS read, label recovery, eligibility filters,
query grouping and minimum/diversity gate. It stops before replay and scoring.
It ignores `--replay-contexts` and `--evidence-store` and requires no signing
key. Standard output and an optional `--report` file contain the same aggregate
JSON. Omit `--report` for stdout only.

| Status | Exit | How to interpret the counts |
| --- | --- | --- |
| `inventory` | 0 | The read finished. Zero is a valid result. Check `reasons` even on exit 0. |
| `inventory_partial` | 2 | Only observed counts are shown. The query or owner read was truncated, or an owner source was unavailable. |
| `unavailable` | 2 | The inventory or report write failed. There are no counts to interpret. |

`queries_scanned` counts requests. `qualified_queries` counts distinct eligible
labelled identities, the same denominator as `comparison.batch_queries`.
`required_queries` is currently 150. The reasons include `batch_below_threshold`,
`templated_queries` or `label_mismatch` when applicable.

`recorded_context_queries` counts identities where **every** request in the
group has a nonempty persisted context object. `missing_context_queries` counts
the rest, including mixed groups. Presence alone says nothing about signature
validity, compatible scopes or replayability. The inventory makes no acceptance
or model selection decision. Run the formal command without `--inventory-only`
for signature checks, replay and scoring. Its `keyword_terms` refusals still apply.

## Report

Every formal report carries `task_id=RETRIEVAL-MODEL-EVAL-REAL-QUERIES-20261113`
and `accepted=false`, including refusals and the `report_write_failed` message
on stdout. Exit 0 still requires independent review. The aggregate
`--inventory-only` output omits both fields.

**Exposure bias.** Each complete or incomplete comparison includes
`comparison.label_bias`. Only sources the original request returned can earn
a label through an owner citation or a verified `helped` mark. A source that
only appears during replay has unknown relevance and earns no credit, even
if it would have helped. Recall@10 and nDCG@10 can therefore favor modes
that reproduce the served ranking. Replaying the same queries across all
five modes does not remove this bias.

| Field | Meaning |
| --- | --- |
| `group_diagnostics` | recall@10, nDCG@10 and p95 per (model, logged mode). Each group covers its own queries, so groups are not comparable with each other. |
| `replay` | per query and mode: `ranker_version`, model name and revision, measured latency, returned source ids, candidate count and time boundary. No query text. |
| `comparison.status` | `complete` or `incomplete`; never `complete` when scoring is refused or fails (`scoring_unavailable` in `missing`) |
| `comparison.missing` | reason, mode, affected query count and up to 20 `query_log_id`s |
| `comparison.metrics` | one row per mode, filled only when `complete` |

| `status` | Exit | Meaning |
| --- | --- | --- |
| `comparison_complete_pending_independent_review` | 0 | all five modes covered the same batch |
| `comparison_incomplete` | 2 | diagnostics only |
| `unavailable` | 2 | fewer than 150 labelled queries, templated set, or the run failed (see `reason`) |

Below 150 distinct eligible labelled queries (or when the qualified set looks
templated or synthetic), `run_retrieval_eval.py` stops **before** calling
`replay_batch`, so no ranking backend, evidence store read, or `ranx` evaluation
runs; the report preserves `label_recovery`, `comparison.batch_queries`, and
`comparison.missing` (`batch_below_threshold` and `scoring_unavailable`) with
exit code `2` and `status=unavailable`. One query ranked by several modes counts
once towards 150.

## Complete comparison

The batch is every live, in-scope, non-synthetic query with a label. A query is
identified by tenant, persona, workspace and exact query text, and is ranked
once per mode. Logged rankings are never comparison candidates. The comparison
is complete only if every mode ranked every batch query, all logged requests of
a query carry the same labels, every ranking has a measured latency, `dense`,
`hybrid` and `hybrid_rerank` name one embedding model, the batch has at least
150 queries and the log read was not truncated by `--max-queries`.

| Comparison mode | `ranker_version` | Replayed through |
| --- | --- | --- |
| `keyword_fallback` | `keyword-v1` | `SearchGateway` without a backend (`KeywordRetriever` over the evidence repository) |
| `lexical` | `postgres-fts-v1` | `PostgresRetrievalBackend` `full_text` |
| `dense` | `postgres-pgvector-v1` | `PostgresRetrievalBackend` `semantic` |
| `hybrid` | `postgres-hybrid-rrf-v1` | `PostgresRetrievalBackend` `hybrid` |
| `hybrid_rerank` | `hybrid-bm25-rerank-v1` | top 50 of `hybrid`, reordered |

`hybrid-bm25-rerank-v1` is Okapi BM25 (`FullTextRetriever`, k1 1.2, b 0.75) over
the jieba-segmented query and document text. Term statistics come from the 50
first-stage candidates, single-character tokens are ignored, and ties and
non-matching candidates keep their first-stage order. It is not a neural
reranker. The pinned `bge-reranker-v2-m3` belongs to the Hindsight image only;
it is not packaged with Search.

Replay calls the gateway with no snapshot store on read-only database sessions
and never calls the HTTP query path, so no query is logged.

### Replay contexts

`retrieval_query_log` keeps a nullable `replay_context` JSONB column bounded to
`MAX_REPLAY_CONTEXT_BYTES = 8192` bytes (enforced in both `replay_context.py`
and `chk_retrieval_query_log_replay_context_bounded`). At serving time,
`_record_served_query` passes the resolved `SearchAccessContext`, the normalized
`SearchRequest`, and raw `body.query` into `PostgresRetrievalBackend.record_query`.
When `PANTHEON_REPLAY_CONTEXT_KEY` is configured, `record_query` generates the
row's `query_log_id`, calls `build_replay_context`, and inserts both the log row
and signed `replay_context` in the same `INSERT` transaction while preserving
`pantheon_retrieval`'s `SELECT, INSERT` privileges and RLS policies. When the
key is unset (or on historical rows), `replay_context` stays `NULL` and normal
search serving succeeds without writing receipts.

By default (`--replay-contexts` omitted), `run_retrieval_eval.py` reads
`row["replay_context"]` from the RLS-filtered `retrieval_query_log` rows; when
`--replay-contexts` is supplied, it reads that external JSON object keyed by
`query_log_id` instead (no fallback between the two). Each entry states all
serving conditions:

```json
{"query_log_id": "", "request_id": "", "tenant_id": "", "persona_id": "", "workspace_id": "",
 "role_refs": [], "environment": "", "access_scopes": [], "license_scopes": [],
 "sensitivity_scopes": [], "capital_pool_scopes": [], "entitlements": [],
 "purpose": "", "require_citations": true, "as_of": null, "filters": {},
 "keyword_terms": [], "signature": ""}
```

At serving time, with the resolved `SearchAccessContext`, the exact
`SearchRequest` passed to the gateway, and the pre-generated `query_log_id` for
`record_query`, the in-memory conversion is

```python
from services.search.evaluation.replay_context import build_replay_context

entry = build_replay_context(
    request, context, query_log_id=query_log_id, signing_key=key, query_text=body.query
)
```

The caller supplies `query_log_id` (non-empty, unpadded string) and a nonempty
byte key. The helper performs no I/O and refuses entries exceeding 8192 bytes
(`access_context_oversized`). Supply
the exact text that will go to `record_query` because the log retains outer
whitespace and `SearchRequest.query` strips it. Omitting `query_text` signs
`request.query`. A different effective query, conflicting request and access
identities, or a structured alpha request raises `ReplayContextError`.

The entry contains the effective `SearchFilters.to_dict()` after source type,
time window and purpose normalization. The gateway uses these filters for
eligibility. Replay checks the actor for consistency at capture and retains the
resolved roles and scopes. The wire format excludes actor and trace metadata.
Comparison modes set their own retrieval mode and depth. The original query
text stays in the log and participates in the signature.

`replay_context.sign_context` (also exported by `replay_rankings`) computes
HMAC-SHA256 over the exact query text and all other entry fields (including
`query_log_id`). The evaluator
reads the verification key from `PANTHEON_REPLAY_CONTEXT_KEY`. A missing key
or a signature mismatch yields `access_context_untraceable`.
Time filters (`event_time_*`, `available_time_lte`) must parse or the context is
refused (`access_context_invalid`). Duplicate `query_log_id` keys in `--replay-contexts`
or duplicate `query_log_id` rows in the batch yield `access_context_duplicate`
before any ranking backend or evidence store is opened; duplicate nested JSON
keys inside an entry yield `access_context_invalid`. All of this is checked
before the evidence file or retrieval backend is opened for ranking.

All top-level fields (including `query_log_id`) are required; legacy entries
without `query_log_id` are refused (`access_context_invalid`) with no
compatibility fallback or historical backfill. Each entry's `query_log_id`,
`request_id`, `tenant_id`, `persona_id`, and `workspace_id` must match both
the outer JSON key and the logged row (`access_context_mismatch` on mismatch or
misplacement). Two rows sharing identical query text and `request_id` but
distinct `query_log_id`s keep distinct signed receipts; consistent multi-row
groups still choose the row with the earliest effective `as_of` (bounded by
`recorded_at`, or `recorded_at` alone when `as_of` is null), while conflicting
scopes across rows of one query still refuse the group (`access_context_conflict`).
If any batch query has a missing, duplicate, mismatched or unusable context,
nothing is replayed (`access_context_*` in `missing`).

For each query the authorized evidence objects are discovered through bounded
cursor pagination (`pg_store.fetch_knowledge_object_page` with a fixed
`max_append_id` scan boundary and strictly increasing `append_id` cursor when
using the streaming Postgres repository) and filtered with `context.permits` and
tenant ownership checks before counting. Authorized objects must all be eligible
rows of the index and be the same document there: evidence item, bundle and
source event must equal the repository's (`candidate_scope_mismatch`). They
number at most 2000 (`candidate_scope_exceeds_bound`), never sampled or
truncated. `keyword_fallback` and `hybrid_rerank` read only that bounded
verified candidate view (`_BoundedEvidenceView`) rather than re-listing the
evidence repository. Replay ranks the index and evidence as they are now, not as
they were when the request was served.

### Known gaps for real data

- Live hosted serving has not yet configured `PANTHEON_REPLAY_CONTEXT_KEY` or
  measured real hosted `retrieval_query_log` row cadence, size, and retention;
  until the parent task (`RETRIEVAL-MODEL-EVAL-REAL-QUERIES-20261113`) verifies
  hosted storage capacity and key provisioning, live `replay_context` remains
  `NULL` and historical rows without receipts are never reconstructed or
  backfilled.
- `keyword_fallback` cannot keep `keyword_terms`, so a query that has them makes
  that mode `mode_unavailable` (exit 2, no metrics) rather than ranking without them.
- Although the raw streaming Postgres evidence repository may hold more than
  2000 objects, each query's *authorized* candidate scope remains bounded at
  `MAX_CANDIDATES = 2000`; queries with more than 2000 authorized objects are
  still refused (`candidate_scope_exceeds_bound`), never sampled.
- Latency is measured offline around the gateway call. It excludes
  authentication and response handling and is not served latency.

Do not fill these gaps by renaming another mode's rows. A complete comparison
and the keep or switch decision remain with
`RETRIEVAL-MODEL-EVAL-REAL-QUERIES-20261113`, measured on the dev host.
Offline tests are wiring checks, not retrieval-quality or hosted evidence.

### Tests

`services/search/tests/test_retrieval_eval_report_identity.py` checks the
formal CLI's task ID, acceptance flag and bias disclosure using isolated
owner citations. It covers complete and incomplete comparisons, missing DSN,
failed report writes and the separate inventory format.

`services/search/tests/test_retrieval_replay_context.py` checks the domain
objects, signed JSON, `query_log_id` requirement, the existing `prepare` entry
point and batch refusal using an isolated test key.

`services/search/tests/test_retrieval_replay_log_identity.py` checks strict
duplicate JSON key refusal (`replay_batch` and CLI), duplicate batch row refusal,
per-row `query_log_id` consistency across outer key / entry / row / HMAC, legacy
format rejection, and multi-row same-text/same-request distinction.

`services/search/tests/test_retrieval_eval_minimum_cohort.py` checks that the
formal CLI (`main`) enforces the 150-query minimum cohort and non-templated
authenticity gate (`validate_qualified_cohort`, shared with `score`) **before**
calling `replay_batch`, opening `ReplayReadOnlyBackend` or the evidence
repository, or invoking `ranx` evaluation, while preserving `label_recovery` and
`comparison.missing` diagnostics at 0, 1, and 149 queries (including cross-mode
and same-mode duplicate rows, unlabelled/unauthorized/synthetic/non-live
padding, templated 150-query cohorts, label conflicts, and cohort truncation)
and allowing qualified 150-query cohorts to enter the five-mode flow.

`services/search/tests/test_retrieval_eval_replay.py` has two kinds of test.
The offline ones use a stand-in for the PostgreSQL backend and check wiring and
admission only. The eight `test_pg_*` tests run the real lexical, dense, hybrid
and second-stage rankings, the read-only session and the CLI against a throwaway
container of the image `docker-compose.yml` pins for `retrieval-postgres`
(`PGVECTOR_IMAGE` in `test_index_one_active_row_per_page.py`). The container
carries the `scripts/disposable_container.py` labels, listens on localhost only
and is removed when the module finishes. No DSN is needed and no product
database is touched. They skip only when Docker is unavailable, and a skip is
not a pass. They use fixed test vectors and whitespace tokens, so they say
nothing about retrieval quality. They need `ranx` from
`services/search/requirements.lock`.

`services/search/tests/test_retrieval_replay_streaming.py` tests bounded
streaming pagination (over 2000 raw objects with a small authorized set, exact
page boundaries, fixed scan boundary, strict cursor monotonicity, memory bound,
>2000 authorized refusal, tenant/legacy isolation and small-corpus parity) both
offline and against real `PostgresStreamingEvidenceRepository` + `pgvector` on
the same disposable container fixture. Offline and disposable-PostgreSQL runs
verify wiring and isolation only; they are not hosted retrieval-quality evidence.

## Historical manifest

`retrieval_manifest.json` comes from a withdrawn evaluation built on fixtures and
random-vector distractors. It is not accepted evidence and this runner does not
read it.
