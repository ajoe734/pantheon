# Real-query retrieval evaluation

`run_retrieval_eval.py` scores queries that the live Search path recorded in
`retrieval_query_log`. It reads the log, `retrieval_query_labels` and owner
receipts only. It does not replay queries, run a ranker, load an embedding
model, write to any store or generate a query set.

```bash
python -m services.search.evaluation.run_retrieval_eval \
  --tenant <tenant> --persona <authorized-persona> [--persona ...] \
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

The five modes are `keyword_fallback`, `lexical`, `dense`, `hybrid` and
`hybrid_rerank`. A query is identified by tenant, persona, workspace and exact
query text. Requests that are not live, not in the authorized scope or synthetic
are ignored; `label_recovery` counts them. An eligible request without a label
still counts, and shows as a `label_mismatch` against a labelled one. The batch
is every such query with a label in any mode. It is
complete only if each mode has exactly one sample for every batch query, all
samples of a query carry the same labels, every sample has a measured latency,
`dense`, `hybrid` and `hybrid_rerank` name one embedding model, the batch has at
least 150 queries and the log read was not truncated by `--max-queries`.

A mode is decided by the ranking implementation, not by the mode name:

| Comparison mode | Ranker | Recorded in the query log |
| --- | --- | --- |
| `keyword_fallback` | `keyword-v1` (gateway, no Postgres backend) | no |
| `lexical` | `postgres-fts-v1` | `full_text` and `keyword` (same SQL) |
| `dense` | `postgres-pgvector-v1` | `semantic` |
| `hybrid` | `postgres-hybrid-rrf-v1` | `hybrid` |
| `hybrid_rerank` | none implemented | no |

**So the query log alone cannot produce a complete comparison today.** Missing:

- `keyword_fallback` rankings are not logged.
- No reranker exists.
- The log does not keep the access context or filters of a request, so this
  runner cannot reproduce the other modes for a recorded query.

Do not fill these gaps by renaming another mode's rows. A complete comparison
and the keep or switch decision remain with
`RETRIEVAL-MODEL-EVAL-REAL-QUERIES-20261113`, measured on the dev host.
Offline tests are wiring checks, not retrieval-quality or hosted evidence.

## Historical manifest

`retrieval_manifest.json` comes from a withdrawn evaluation built on fixtures and
random-vector distractors. It is not accepted evidence and this runner does not
read it.
