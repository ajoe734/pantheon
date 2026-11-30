"""Manual measurement (pytest does not collect bench_*.py): source-ingest cold start against a hosted-shaped evidence table.

    python -m services.source_ingestion.tests.bench_cold_start_evidence_reload DSN SCHEMA SCALE

Fills ``SCHEMA.source_evidence`` in a throwaway PostgreSQL (never the hosted one) with the 2026-11-30 hosted row
count (158971 rows) times SCALE, in the 2026-11-25 hosted type mix (evidence_item 43409, knowledge_object 43409,
source_record 36619, evidence_bundle 8162), then times ``PostgresSourceEvidenceRepository`` construction and the
controller readback warm-up read of source records, and prints one JSON line.
"""
from __future__ import annotations

import json
import resource
import sys
import time

MIX = {"evidence_item": 43409, "knowledge_object": 43409, "source_record": 36619, "evidence_bundle": 8162}
HOSTED_ROWS_20261130 = 158971


def _payload(kind: str, i: int, n: dict[str, int]) -> tuple[str, dict]:
    sid = f"src-{i % n['source_record']:08d}"
    ev = f"ev-{i % n['evidence_item']:08d}"
    eb = f"eb-{i % n['evidence_bundle']:08d}"
    meta = {
        "tenant_id": "pantheon-dev",
        "dataset": "tw_price_daily",
        "symbol": f"{1000 + i % 2000}.TW",
        "source_ingest_run_id": f"ingest-{i // 500:06d}",
        "available_time": "2026-11-27T08:00:00Z",
        "source_dedupe_key": f"dk-{kind}-{i}",
        "evidence_dedupe_key": f"ek-{kind}-{i}",
        "normalized_row": {"date": "2026-11-27", "open": 100.5, "high": 101, "low": 99.5, "close": 100,
                           "volume": 12345, "symbol": f"{1000 + i % 2000}.TW",
                           "symbol_canonical": f"{1000 + i % 2000}.TWSE"},
    }
    if kind == "source_record":
        return sid, {"source_id": sid, "connector_id": f"collector-c{i % 29}", "source_type": "market",
                     "title": f"tw price {i}", "content_ref": f"collector://x/{i}", "status": "normalized",
                     "metadata": meta, "trace_id": f"t-{i}", "created_at": "2026-11-27T08:00:00Z"}
    if kind == "evidence_item":
        eid = f"ev-{i:08d}"
        return eid, {"evidence_item_id": eid, "source_id": sid, "item_type": "market_observation",
                     "content_ref": f"collector://x/{i}", "citation_label": f"c{i}", "body": "x" * 200,
                     "event_time": "2026-11-27T08:00:00Z", "available_time": "2026-11-27T08:00:00Z",
                     "confidence": 1.0, "access_scope": ["public"], "trace_refs": [f"t-{i}"], "metadata": meta}
    if kind == "knowledge_object":
        kid = f"ko-{i:08d}"
        return kid, {"knowledge_object_id": kid, "source_id": sid, "evidence_item_id": ev,
                     "evidence_bundle_id": eb, "title": f"k{i}", "text": "y" * 200,
                     "source_type": "market", "license_scope": "internal", "access_scope": ["public"],
                     "environment_scope": ["dev"], "persona_scope": [], "workspace_scope": [], "keywords": ["tw"],
                     "metadata": meta, "created_at": "2026-11-27T08:00:00Z"}
    bid = f"eb-{i:08d}"
    return bid, {"evidence_bundle_id": bid, "source_ids": [sid], "evidence_item_ids": [ev],
                 "summary": "s" * 100, "citation_refs": [f"c{i}"], "confidence": 1.0, "license_scope": "internal",
                 "access_scope": ["public"], "created_by": "bench", "created_at": "2026-11-27T08:00:00Z",
                 "available_time": "2026-11-27T08:00:00Z", "entitlement_tags": [], "trace_refs": [],
                 "metadata": meta}


def fill(dsn: str, table: str, scale: float) -> dict[str, int]:
    import psycopg

    counts: dict[str, int] = {}
    with psycopg.connect(dsn, autocommit=True) as conn:
        with conn.cursor().copy(f"COPY {table} (record_id, record_type, payload) FROM STDIN") as copy:
            n = {k: int(b * scale * HOSTED_ROWS_20261130 / sum(MIX.values())) for k, b in MIX.items()}
            for kind in ("source_record", "evidence_item", "evidence_bundle", "knowledge_object"):
                for i in range(n[kind]):
                    rid, payload = _payload(kind, i, n)
                    copy.write_row((rid, kind, json.dumps(payload, sort_keys=True)))
                counts[kind] = n[kind]
        conn.execute(f"ANALYZE {table}")
    return counts


def main(argv: list[str]) -> dict:
    import psycopg

    from services.source_ingestion.pg_store import PostgresSourceEvidenceRepository

    dsn, schema, scale = argv[0], argv[1], float(argv[2])
    table = f"{schema}.source_evidence"
    PostgresSourceEvidenceRepository(dsn, table=table)  # bootstrap the empty table
    counts = fill(dsn, table, scale)
    with psycopg.connect(dsn) as conn:
        size = conn.execute("SELECT pg_total_relation_size(%s)", (table,)).fetchone()[0]
    rss0 = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    t0 = time.perf_counter()
    repo = PostgresSourceEvidenceRepository(dsn, table=table, bootstrap=False)
    construct_s = time.perf_counter() - t0
    rss1 = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    result = {"scale": scale, "rows": sum(counts.values()), "rows_by_type": counts, "table_bytes": size,
              "construct_s": round(construct_s, 2), "in_memory_source_records": len(repo._source_records),
              "in_memory_evidence_items": len(repo._evidence_items),
              "maxrss_before_kb": rss0, "maxrss_after_kb": rss1}
    print(json.dumps(result))
    return result


if __name__ == "__main__":
    main(sys.argv[1:])
