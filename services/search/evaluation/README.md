# Real-query retrieval evaluation

`run_retrieval_eval.py` scores queries that the live Search path recorded in
`retrieval_query_log`, using labels from `retrieval_query_labels` and owner
receipts. It writes to no store and generates no query set. The five-mode
comparison comes from `replay_rankings.py`, which re-ranks the same labelled
batch read-only; without `--replay-contexts` nothing is replayed and no
embedding model is loaded.

```bash
python -m services.search.evaluation.run_retrieval_eval \
  --tenant <tenant> --persona <authorized-persona> [--persona ...] \
  [--replay-contexts <contexts.json> [--evidence-store <evidence.jsonl>]] \
  --report <report.json>
```

`ranx` is pinned in `services/search/requirements.lock`. `--dsn` defaults to
`PANTHEON_SEARCH_POSTGRES_DSN`.

## Labels and scope

A label is a returned source that the deciding owner cited, that a delivered
usefulness outcome marked helpful, or that already exists in
`retrieval_query_labels`. A source that was never returned cannot be labelled.
Persona-private rows are read only under an explicit `--persona` scope with RLS.

## Report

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

Below 150 the report still lists `comparison.missing`. One query ranked by
several modes counts once towards 150.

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

The query log does not keep a request's roles, scopes, entitlements,
environment, purpose, filters or `keyword_terms`, and no receipt records them.
`--replay-contexts` is a JSON object keyed by `query_log_id`; each value states
all of them as recorded for that request:

```json
{"request_id": "", "tenant_id": "", "persona_id": "", "workspace_id": "",
 "role_refs": [], "environment": "", "access_scopes": [], "license_scopes": [],
 "sensitivity_scopes": [], "capital_pool_scopes": [], "entitlements": [],
 "purpose": "", "require_citations": true, "as_of": null, "filters": {},
 "keyword_terms": [], "signature": ""}
```

`signature` is `replay_rankings.sign_context(key, query_text, entry)`: an
HMAC-SHA256 over the query text and every other field, keyed by the secret in
`PANTHEON_REPLAY_CONTEXT_KEY`, which only the party that held the original
request can produce. Without the key, or if a field was edited or the entry
belongs to another query, the context is refused (`access_context_untraceable`).
Time filters (`event_time_*`, `available_time_lte`) must parse or the context is
refused (`access_context_invalid`). All of this is checked before the evidence
file or the database is opened.

Nothing is defaulted or inferred, and the identity fields must match the logged
row. Documents that became
available after `recorded_at` are excluded. If any batch query has a missing or
unusable context, nothing is replayed (`access_context_*` in `missing`).

For each query the authorized evidence objects must all be eligible rows of the
index and be the same document there: evidence item, bundle and source event
must equal the repository's (`candidate_scope_mismatch`). They number at most 2000
(`candidate_scope_exceeds_bound`). Replay ranks the index and evidence as they
are now, not as they were when the request was served.

### Known gaps for real data

- No producer records or signs replay contexts, so a comparison of recorded live
  queries stops at `access_context_unavailable` / `access_context_untraceable`.
- `keyword_fallback` cannot keep `keyword_terms`, so a query that has them makes
  that mode `mode_unavailable` (exit 2, no metrics) rather than ranking without them.
- The streaming Postgres evidence repository refuses to list more than 2000
  objects, so `keyword_fallback` cannot run over a larger corpus
  (`candidate_scope_unavailable`).
- Latency is measured offline around the gateway call. It excludes
  authentication and response handling and is not served latency.

Do not fill these gaps by renaming another mode's rows. A complete comparison
and the keep or switch decision remain with
`RETRIEVAL-MODEL-EVAL-REAL-QUERIES-20261113`, measured on the dev host.
Offline tests are wiring checks, not retrieval-quality or hosted evidence.

### Tests

`services/search/tests/test_retrieval_eval_replay.py` has two kinds of test.
The offline ones use a stand-in for the PostgreSQL backend and check wiring and
admission only. The three `test_pg_*` tests run the real lexical, dense, hybrid
and second-stage rankings, the read-only session and the CLI against a throwaway
container of the image `docker-compose.yml` pins for `retrieval-postgres`
(`PGVECTOR_IMAGE` in `test_index_one_active_row_per_page.py`). The container
carries the `scripts/disposable_container.py` labels, listens on localhost only
and is removed when the module finishes. No DSN is needed and no product
database is touched. They skip only when Docker is unavailable, and a skip is
not a pass. They use fixed test vectors and whitespace tokens, so they say
nothing about retrieval quality. They need `ranx` from
`services/search/requirements.lock`.

## Historical manifest

`retrieval_manifest.json` comes from a withdrawn evaluation built on fixtures and
random-vector distractors. It is not accepted evidence and this runner does not
read it.
