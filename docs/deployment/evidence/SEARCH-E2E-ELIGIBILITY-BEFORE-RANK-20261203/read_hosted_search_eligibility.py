#!/usr/bin/env python3
"""Read-only hosted verification entry point for SEARCH-E2E-ELIGIBILITY-BEFORE-RANK-20261203.

Run inside a deployed Search / Consultation / Persona container on an exact
hosted FE/BFF pair after deployment. Never inserts hosted evidence, never
mutates historical minutes or permissions, and never writes durable
retrieval_query_log rows or Search ranking snapshots.

Outputs fixed status/reason codes, aggregate counts, and opaque IDs only —
never raw source text, URLs, bearer tokens, or upstream exception bodies.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from services.knowledge.case_file import (
    CASE_FILE_SEARCH_SOURCE_TYPES,
    _search_caller_grants,
    resolve_search_citation,
    search_owner_from_env,
)
from services.search.filters import (
    E2E_CONNECTOR_ID_PREFIXES,
    E2E_CONTENT_REF_PREFIXES,
    E2E_DATA_ORIGINS,
    E2E_METADATA_KEYS,
    E2E_PROVIDER_MARKER,
    INDEX_TEST_ORIGIN_METADATA_KEY,
)

ARCHIVED_E2E_IDS = (
    "ko-evi-7cc5f89d925599f2-8a53b61dd533",
    "ko-evi-04275e27f59d0886-15f6d52a7ec6",
    "ko-evi-1217cd1c8ccc7274-94a73ebc0814",
)


def _inspect_postgres_readonly(dsn: str, tenant_id: str, limit: int) -> dict[str, Any]:
    """Read-only RLS inspection of existing index cohorts and natural query receipts."""
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(dsn, row_factory=dict_row, connect_timeout=5, options="-c statement_timeout=10000") as conn:
        with conn.cursor() as cur:
            cur.execute("BEGIN TRANSACTION READ ONLY")
            cur.execute("SET LOCAL ROLE pantheon_retrieval")
            cur.execute("SELECT set_config('pantheon.current_tenant', %s, true)", (tenant_id,))
            cur.execute("SELECT set_config('pantheon.current_persona', '', true)")

            cur.execute(
                """
                SELECT source_type,
                       license_scope,
                       COUNT(*) AS active_rows,
                       COUNT(*) FILTER (
                           WHERE (
                               COALESCE((metadata -> %(index_test_origin_key)s::text) = 'true'::jsonb, FALSE)
                               OR EXISTS (
                                   SELECT 1 FROM unnest(%(e2e_connector_id_prefixes)s::text[]) AS p
                                   WHERE starts_with(btrim(COALESCE(metadata ->> 'connector_id', '')), p)
                               )
                               OR EXISTS (
                                   SELECT 1 FROM unnest(%(e2e_content_ref_prefixes)s::text[]) AS p
                                   WHERE starts_with(btrim(COALESCE(metadata ->> 'content_ref', '')), p)
                                      OR starts_with(btrim(COALESCE(metadata ->> 'canonical_url', '')), p)
                                      OR starts_with(COALESCE(content_ref, ''), p)
                               )
                               OR EXISTS (
                                   SELECT 1 FROM unnest(%(e2e_metadata_keys)s::text[]) AS k
                                   WHERE metadata ? k
                                     AND metadata -> k IS NOT NULL
                                     AND metadata -> k NOT IN ('null'::jsonb, 'false'::jsonb, '""'::jsonb, '0'::jsonb, '[]'::jsonb, '{}'::jsonb)
                               )
                               OR strpos(lower(COALESCE(metadata ->> 'provider', '')), %(e2e_provider_marker)s::text) > 0
                               OR COALESCE((metadata -> 'is_test') = 'true'::jsonb, FALSE)
                               OR COALESCE((metadata -> 'test_only') = 'true'::jsonb, FALSE)
                               OR lower(btrim(COALESCE(metadata ->> 'data_origin', ''))) = ANY(%(e2e_data_origins)s::text[])
                           )
                       ) AS excluded_test_origin_rows
                FROM search_retrieval_index
                WHERE is_active = TRUE
                  AND tenant_id = %(tenant_id)s::text
                  AND record_kind = 'knowledge_object'
                  AND source_type = ANY(%(source_types)s::text[])
                GROUP BY source_type, license_scope
                ORDER BY source_type, license_scope
                """,
                {
                    "tenant_id": tenant_id,
                    "source_types": list(CASE_FILE_SEARCH_SOURCE_TYPES),
                    "index_test_origin_key": INDEX_TEST_ORIGIN_METADATA_KEY,
                    "e2e_connector_id_prefixes": list(E2E_CONNECTOR_ID_PREFIXES),
                    "e2e_content_ref_prefixes": list(E2E_CONTENT_REF_PREFIXES),
                    "e2e_metadata_keys": list(E2E_METADATA_KEYS),
                    "e2e_provider_marker": E2E_PROVIDER_MARKER,
                    "e2e_data_origins": sorted(E2E_DATA_ORIGINS),
                },
            )
            cohort_rows = [dict(r) for r in cur.fetchall()]

            cur.execute(
                """
                SELECT request_id, retrieval_mode, caller_decision_type,
                       source_event_id, returned_ids, recorded_at
                FROM retrieval_query_log
                WHERE tenant_id = %s
                ORDER BY recorded_at DESC
                LIMIT %s
                """,
                (tenant_id, limit),
            )
            log_rows = cur.fetchall()
            cur.execute("ROLLBACK")

    archived_set = set(ARCHIVED_E2E_IDS)
    receipts = []
    e2e_leaks = 0
    for row in log_rows:
        returned = list(row.get("returned_ids") or [])
        leaked = sorted(archived_set.intersection(returned))
        if leaked:
            e2e_leaks += len(leaked)
        receipts.append(
            {
                "request_id": row.get("request_id"),
                "retrieval_mode": row.get("retrieval_mode"),
                "caller_decision_type": row.get("caller_decision_type"),
                "source_event_id": row.get("source_event_id"),
                "returned_count": len(returned),
                "archived_e2e_leaks": leaked,
                "recorded_at": row["recorded_at"].isoformat() if hasattr(row.get("recorded_at"), "isoformat") else str(row.get("recorded_at") or ""),
            }
        )

    return {
        "cohorts": cohort_rows,
        "recent_query_receipts_checked": len(receipts),
        "archived_e2e_leak_count": e2e_leaks,
        "recent_query_receipts": receipts,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", default=os.getenv("PANTHEON_TENANT_ID", "tenant-dev"))
    parser.add_argument("--reader", choices=("consultation_chair", "persona_ordinary"), default="consultation_chair")
    parser.add_argument("--dsn", default=os.getenv("PANTHEON_SEARCH_POSTGRES_DSN") or os.getenv("SEARCH_POSTGRES_DSN") or "")
    parser.add_argument("--receipt-limit", type=int, default=20)
    parser.add_argument("--ordinary-source-id", default="", help="Optional existing ordinary KnowledgeObject ID for exact citation check")
    parser.add_argument("--ordinary-bundle-id", default="", help="Optional matching EvidenceBundle ID")
    args = parser.parse_args(argv)

    persona_reader = args.reader == "persona_ordinary"
    endpoint = search_owner_from_env(os.environ, persona_reader=persona_reader)
    access_scopes, license_scopes, entitlements = _search_caller_grants(endpoint)

    report: dict[str, Any] = {
        "task_id": "SEARCH-E2E-ELIGIBILITY-BEFORE-RANK-20261203",
        "checked_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "tenant_id": args.tenant_id,
        "reader": args.reader,
        "reader_configured": bool(endpoint and endpoint.base_url and endpoint.token),
        "reader_presented_grants": {
            "access_scopes": access_scopes,
            "license_scopes": license_scopes,
            "entitlements": entitlements,
        },
        "writes_performed": 0,
        "synthetic_queries_logged": 0,
    }

    if args.dsn.strip():
        pg_info = _inspect_postgres_readonly(args.dsn.strip(), args.tenant_id, max(1, min(args.receipt_limit, 100)))
        report["postgres_readonly"] = pg_info
        granted_lic_set = set(license_scopes)
        accessible_non_test = sum(
            int(row["active_rows"]) - int(row["excluded_test_origin_rows"])
            for row in pg_info["cohorts"]
            if row["license_scope"] in granted_lic_set
        )
        ungranted_non_test = sum(
            int(row["active_rows"]) - int(row["excluded_test_origin_rows"])
            for row in pg_info["cohorts"]
            if row["license_scope"] not in granted_lic_set
        )
        report["accessible_non_test_row_count"] = accessible_non_test
        report["ungranted_license_non_test_row_count"] = ungranted_non_test
        if pg_info["archived_e2e_leak_count"] > 0:
            report["status"] = "failed_e2e_leak_in_receipts"
        elif accessible_non_test == 0:
            report["status"] = "missing_accessible_positive"
            report["missing_positive_reason"] = (
                "indexed_non_test_rows_require_ungranted_license_or_entitlement"
                if ungranted_non_test > 0
                else "no_non_test_rows_indexed_for_case_file_source_types"
            )
        else:
            report["status"] = "ok_readonly_verified"
    else:
        report["postgres_readonly"] = {"status": "skipped_no_dsn"}
        report["status"] = "missing_postgres_dsn"

    if args.ordinary_source_id.strip() and args.ordinary_bundle_id.strip():
        try:
            report["exact_ordinary_citation"] = resolve_search_citation(
                endpoint,
                knowledge_object_id=args.ordinary_source_id.strip(),
                evidence_bundle_id=args.ordinary_bundle_id.strip(),
                tenant_id=args.tenant_id,
                persona_id="committee",
                env=os.environ,
            )
        except ValueError as exc:
            report["exact_ordinary_citation"] = {"eligible": False, "reason": str(exc)}

    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["status"] in ("ok_readonly_verified", "missing_accessible_positive") else 1


if __name__ == "__main__":
    raise SystemExit(main())
