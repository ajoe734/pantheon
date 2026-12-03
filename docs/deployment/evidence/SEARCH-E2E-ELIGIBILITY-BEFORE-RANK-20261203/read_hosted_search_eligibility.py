#!/usr/bin/env python3
"""Read-only hosted verification entry point for SEARCH-E2E-ELIGIBILITY-BEFORE-RANK-20261203.

Runs inside a deployed Search / Consultation / Persona container on an exact hosted FE/BFF pair.
Zero writes, zero synthetic query logs/snapshots, no raw text/URLs/tokens/claim-values exported.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from services.knowledge.case_file import (
    CASE_FILE_SEARCH_ENVIRONMENT, CASE_FILE_SEARCH_SENSITIVITY_SCOPES, CASE_FILE_SEARCH_SOURCE_TYPES,
    DECISION_TYPES, _claim_strings, _search_caller_grants, _search_token_claims,
    resolve_search_citation, search_owner_from_env, source_event_ref,
)
from services.search.filters import COLLECTOR_RESEARCH_LICENSE_SCOPE, _is_external_audience_role
from services.search.pg_retrieval import _test_origin_sql_params, _test_origin_sql_predicate

ARCHIVED_E2E_IDS = (
    "ko-evi-7cc5f89d925599f2-8a53b61dd533",
    "ko-evi-04275e27f59d0886-15f6d52a7ec6",
    "ko-evi-1217cd1c8ccc7274-94a73ebc0814",
)
_SEARCH_READ_ROLES = frozenset({"researcher", "operator", "admin", "system", "analyst"})


def _parse_iso_utc(raw: str) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt).astimezone(timezone.utc)


def _redacted_claim_presentation(
    claims: dict[str, Any], *, effective_licenses: list[str], effective_entitlements: list[str], effective_roles: list[str],
) -> dict[str, Any]:
    """Boolean-only claim presentation observation (never exports claim values or credentials)."""
    exp, expired = claims.get("exp"), False
    if exp is not None:
        try:
            expired = float(exp) <= time.time()
        except (TypeError, ValueError):
            expired = True
    raw_access = claims.get("access_scopes") if claims.get("access_scopes") is not None else claims.get("scope")
    raw_roles = claims.get("roles") if claims.get("roles") is not None else claims.get("role")
    role_set = {r.strip().lower() for r in effective_roles if str(r).strip()}
    return {
        "access_scopes_claim_present": raw_access is not None,
        "license_scopes_claim_present": claims.get("license_scopes") is not None,
        "entitlements_claim_present": claims.get("entitlements") is not None,
        "roles_claim_present": raw_roles is not None,
        "collector_public_web_presented": COLLECTOR_RESEARCH_LICENSE_SCOPE in effective_licenses,
        "paper_research_presented": "paper-research" in effective_entitlements,
        "search_read_role_present": bool(role_set & _SEARCH_READ_ROLES),
        "external_audience_role_present": any(_is_external_audience_role(r) for r in effective_roles),
        "reader_expired": expired,
    }


def _ordinary_receipt_binding_issues(
    row: dict[str, Any], *, tenant_id: str, persona_id: str | None,
    decision_type: str | None = None, source_event_id: str | None = None, expected_request_id: str | None = None,
) -> list[str]:
    """Validate that a receipt comes from an ordinary attributed CaseFile/meeting/Persona query."""
    issues: list[str] = []
    if row.get("origin") not in (None, "live_request"):
        issues.append("non_live_request_origin")
    decision = str(row.get("caller_decision_type") or "").strip()
    if decision not in DECISION_TYPES:
        issues.append("non_ordinary_decision_type")
    elif decision_type and decision != decision_type:
        issues.append("decision_type_mismatch")
    req_id = str(row.get("request_id") or "").strip()
    if not req_id.startswith("case-file-") or len(req_id) <= 10 or any(c.isspace() for c in req_id):
        issues.append("non_case_file_request_id")
    elif expected_request_id and req_id != expected_request_id:
        issues.append("session_id_mismatch")
    src_evt = source_event_ref(row.get("source_event_id"))
    if src_evt is None or str(row.get("attribution_missing_reason") or "").strip():
        issues.append("missing_source_event_attribution")
    elif source_event_id and src_evt != source_event_id:
        issues.append("source_event_id_mismatch")
    if str(row.get("retrieval_mode") or "").strip() != "hybrid":
        issues.append("non_ordinary_retrieval_mode")
    row_persona = str(row.get("persona_id") or "").strip()
    if not row_persona:
        issues.append("missing_persona_id")
    elif persona_id and row_persona != persona_id:
        issues.append("persona_mismatch")
    if str(row.get("workspace_id") or "").strip() != tenant_id:
        issues.append("workspace_mismatch")
    return issues


def _classify_query_receipts(
    log_rows: list[dict[str, Any]], returned_status: dict[str, dict[str, bool]], *,
    tenant_id: str, persona_id: str | None, since_dt: datetime | None,
    decision_type: str | None = None, source_event_id: str | None = None, expected_request_id: str | None = None,
) -> dict[str, Any]:
    """Classify receipts against an explicit release boundary and ordinary CaseFile identity."""
    archived_set = set(ARCHIVED_E2E_IDS)
    receipts: list[dict[str, Any]] = []
    hist_cnt = unbound_cnt = post_cnt = post_ord = post_non_ord = post_pos = post_leaks = hist_leaks = 0
    for row in log_rows:
        returned = [str(rid) for rid in (row.get("returned_ids") or ()) if str(rid).strip()]
        rec_at, rec_dt = row.get("recorded_at"), None
        if isinstance(rec_at, datetime):
            rec_dt = (rec_at.replace(tzinfo=timezone.utc) if rec_at.tzinfo is None else rec_at).astimezone(timezone.utc)
        elif rec_at:
            try:
                rec_dt = _parse_iso_utc(str(rec_at))
            except ValueError:
                rec_dt = None
        in_post = since_dt is not None and rec_dt is not None and rec_dt >= since_dt
        leaked = sorted({rid for rid in returned if rid in archived_set or returned_status.get(rid, {}).get("is_test_origin", False)})
        eligible_ids = [rid for rid in returned if rid not in leaked and returned_status.get(rid, {}).get("matches_reader_index_policy", False)]
        binding_issues = _ordinary_receipt_binding_issues(
            row, tenant_id=tenant_id, persona_id=persona_id, decision_type=decision_type,
            source_event_id=source_event_id, expected_request_id=expected_request_id,
        )
        ordinary_bound, credited = not binding_issues, False
        if in_post:
            post_cnt += 1
            post_leaks += len(leaked)
            if ordinary_bound:
                post_ord += 1
                if returned and not leaked and eligible_ids:
                    post_pos += 1
                    credited = True
            else:
                post_non_ord += 1
        else:
            unbound_cnt += 1 if since_dt is None else 0
            hist_cnt += 0 if since_dt is None else 1
            hist_leaks += len(leaked)
        receipts.append({
            "request_id": row.get("request_id"), "persona_id": row.get("persona_id"),
            "workspace_id": row.get("workspace_id"), "retrieval_mode": row.get("retrieval_mode"),
            "caller_decision_type": row.get("caller_decision_type"), "source_event_id": row.get("source_event_id"),
            "attribution_missing_reason": row.get("attribution_missing_reason"),
            "in_post_release_window": in_post, "ordinary_case_file_bound": ordinary_bound,
            "ordinary_binding_issues": binding_issues, "credited_as_post_release_ordinary_positive": credited,
            "returned_count": len(returned), "eligible_returned_count": len(eligible_ids),
            "test_origin_leaks": leaked,
            "recorded_at": rec_dt.isoformat().replace("+00:00", "Z") if rec_dt else str(rec_at or ""),
        })
    return {
        "release_boundary_supplied": since_dt is not None, "recent_query_receipts_checked": len(receipts),
        "historical_receipts_checked": hist_cnt, "unbound_release_boundary_receipts_checked": unbound_cnt,
        "historical_e2e_leak_count": hist_leaks, "post_release_receipts_checked": post_cnt,
        "post_release_ordinary_receipts_checked": post_ord, "post_release_non_ordinary_receipts_checked": post_non_ord,
        "post_release_ordinary_positive_receipts": post_pos, "post_release_e2e_leak_count": post_leaks,
        "recent_query_receipts": receipts,
    }


def _inspect_postgres_readonly(
    dsn: str, *, tenant_id: str, persona_id: str | None, access_scopes: list[str], license_scopes: list[str],
    entitlements: list[str], role_refs: list[str], external_audience: bool, limit: int, since_dt: datetime | None,
    decision_type: str | None = None, source_event_id: str | None = None, expected_request_id: str | None = None,
) -> dict[str, Any]:
    """Read-only RLS inspection of index candidate cohorts and natural query receipts."""
    import psycopg
    from psycopg.rows import dict_row

    test_pred = _test_origin_sql_predicate()
    entitlement_pred = (
        "(license_scope <> %(collector_license)s::text "
        "OR NOT (metadata ? 'entitlement_tags') OR jsonb_typeof(metadata -> 'entitlement_tags') <> 'array' "
        "OR jsonb_array_length(metadata -> 'entitlement_tags') = 0 OR ("
        "ARRAY(SELECT btrim(v) FROM jsonb_array_elements_text(metadata -> 'entitlement_tags') AS v WHERE btrim(v) <> '') "
        "<@ %(entitlements)s::text[]))"
    )
    acl_pred = (
        "((%(environment)s::text = ANY(environment_scope) OR environment_scope = '{}') "
        "AND ('public' = ANY(access_scope) OR access_scope && %(allowed_access_scopes)s::text[]) "
        "AND (sensitivity = ANY(%(sensitivity_scopes)s::text[])) "
        "AND (persona_id IS NULL OR (%(persona_id)s::text IS NOT NULL AND persona_id = %(persona_id)s::text)) "
        "AND (workspace_id IS NULL OR workspace_id = %(tenant_id)s::text) "
        "AND (cardinality(role_scope) = 0 OR role_scope && %(role_refs)s::text[]) "
        "AND (available_time IS NULL OR available_time <= NOW()) "
        "AND NOT (%(external_audience)s::boolean AND (license_scope = %(collector_license)s::text "
        "OR COALESCE((metadata -> 'redistribution_allowed') = 'false'::jsonb, FALSE) "
        "OR COALESCE((metadata -> 'license_policy' -> 'redistribution_allowed') = 'false'::jsonb, FALSE))))"
    )
    license_pred = "(license_scope = ANY(%(license_scopes)s::text[]))"
    common_params: dict[str, Any] = {
        "tenant_id": tenant_id, "persona_id": persona_id,
        "source_types": list(CASE_FILE_SEARCH_SOURCE_TYPES), "environment": CASE_FILE_SEARCH_ENVIRONMENT,
        "allowed_access_scopes": list(access_scopes), "sensitivity_scopes": list(CASE_FILE_SEARCH_SENSITIVITY_SCOPES),
        "license_scopes": list(license_scopes), "entitlements": list(entitlements), "role_refs": list(role_refs),
        "external_audience": bool(external_audience), "collector_license": COLLECTOR_RESEARCH_LICENSE_SCOPE,
        **_test_origin_sql_params(),
    }

    with psycopg.connect(dsn, row_factory=dict_row, connect_timeout=5, options="-c statement_timeout=10000") as conn:
        with conn.cursor() as cur:
            cur.execute("BEGIN TRANSACTION READ ONLY")
            cur.execute("SET LOCAL ROLE pantheon_retrieval")
            cur.execute("SELECT set_config('pantheon.current_tenant', %s, true)", (tenant_id,))
            cur.execute("SELECT set_config('pantheon.current_persona', %s, true)", (persona_id or "",))
            cur.execute(
                f"""SELECT source_type, license_scope, COUNT(*) AS active_rows,
                       COUNT(*) FILTER (WHERE ({test_pred})) AS excluded_test_origin_rows,
                       COUNT(*) FILTER (WHERE NOT ({test_pred}) AND {license_pred} AND {entitlement_pred} AND {acl_pred}) AS index_candidate_non_test_rows,
                       COUNT(*) FILTER (WHERE NOT ({test_pred}) AND NOT {license_pred}) AS blocked_by_license_rows,
                       COUNT(*) FILTER (WHERE NOT ({test_pred}) AND {license_pred} AND NOT {entitlement_pred}) AS blocked_by_entitlement_rows,
                       COUNT(*) FILTER (WHERE NOT ({test_pred}) AND {license_pred} AND {entitlement_pred} AND NOT {acl_pred}) AS blocked_by_other_acl_rows
                FROM search_retrieval_index
                WHERE is_active = TRUE AND tenant_id = %(tenant_id)s::text
                  AND record_kind = 'knowledge_object' AND source_type = ANY(%(source_types)s::text[])
                GROUP BY source_type, license_scope ORDER BY source_type, license_scope""",
                common_params,
            )
            cohort_rows = [dict(r) for r in cur.fetchall()]
            log_sql = (
                "SELECT request_id, persona_id, workspace_id, retrieval_mode, caller_decision_type, "
                "source_event_id, attribution_missing_reason, returned_ids, origin, recorded_at "
                "FROM retrieval_query_log WHERE tenant_id = %s"
            )
            log_params: list[Any] = [tenant_id]
            if persona_id:
                log_sql += " AND (persona_id = %s OR persona_id IS NULL)"
                log_params.append(persona_id)
            cur.execute(log_sql + " ORDER BY recorded_at DESC LIMIT %s", tuple([*log_params, limit]))
            log_rows = [dict(r) for r in cur.fetchall()]
            all_returned_ids = sorted({str(rid) for r in log_rows for rid in (r.get("returned_ids") or ()) if str(rid).strip()})
            returned_status: dict[str, dict[str, bool]] = {}
            if all_returned_ids:
                cur.execute(
                    f"""SELECT id, ({test_pred}) AS is_test_origin,
                           (is_active = TRUE AND record_kind = 'knowledge_object' AND source_type = ANY(%(source_types)s::text[])
                            AND NOT ({test_pred}) AND {license_pred} AND {entitlement_pred} AND {acl_pred}) AS matches_reader_index_policy
                    FROM search_retrieval_index
                    WHERE tenant_id = %(tenant_id)s::text AND id = ANY(%(returned_ids)s::text[])""",
                    {**common_params, "returned_ids": all_returned_ids},
                )
                for row in cur.fetchall():
                    returned_status[str(row["id"])] = {
                        "is_test_origin": bool(row["is_test_origin"]),
                        "matches_reader_index_policy": bool(row["matches_reader_index_policy"]),
                    }
            cur.execute("ROLLBACK")

    receipt_summary = _classify_query_receipts(
        log_rows, returned_status, tenant_id=tenant_id, persona_id=persona_id, since_dt=since_dt,
        decision_type=decision_type, source_event_id=source_event_id, expected_request_id=expected_request_id,
    )
    return {"cohorts": cohort_rows, **receipt_summary}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", default=os.getenv("PANTHEON_TENANT_ID", "tenant-dev"))
    parser.add_argument("--reader", choices=("consultation_chair", "persona_ordinary"), default="consultation_chair")
    parser.add_argument("--persona-id", default="", help="Optional subject persona_id for RLS and exact citation check")
    parser.add_argument("--dsn", default=os.getenv("PANTHEON_SEARCH_POSTGRES_DSN") or os.getenv("SEARCH_POSTGRES_DSN") or "")
    parser.add_argument("--receipt-limit", type=int, default=20)
    parser.add_argument("--since", default="", help="ISO-8601 release timestamp cutoff required to credit receipts as post-release")
    parser.add_argument("--decision-type", default="", choices=("", *sorted(DECISION_TYPES)), help="Optional ordinary CaseFile decision_type filter")
    parser.add_argument("--source-event-id", default="", help="Optional durable source_event_id filter for ordinary receipts")
    parser.add_argument("--session-id", default="", help="Optional CaseFile session_id (or case-file-<id>) filter for ordinary receipts")
    parser.add_argument("--ordinary-source-id", default="", help="Optional existing ordinary KnowledgeObject ID")
    parser.add_argument("--ordinary-bundle-id", default="", help="Optional matching EvidenceBundle ID")
    args = parser.parse_args(argv)

    since_dt = _parse_iso_utc(args.since) if args.since.strip() else None
    persona_id, decision_type = args.persona_id.strip() or None, args.decision_type.strip() or None
    source_event_id, raw_session = args.source_event_id.strip() or None, args.session_id.strip()
    expected_request_id = (raw_session if raw_session.startswith("case-file-") else f"case-file-{raw_session}") if raw_session else None
    endpoint = search_owner_from_env(os.environ, persona_reader=(args.reader == "persona_ordinary"))
    reader_configured = bool(endpoint and endpoint.base_url and endpoint.token)

    claims = _search_token_claims(endpoint) if reader_configured else {}
    access_scopes, license_scopes, entitlements = _search_caller_grants(endpoint)
    raw_access = claims.get("access_scopes") if claims.get("access_scopes") is not None else claims.get("scope")
    effective_access = [s for s in access_scopes if s in set(_claim_strings(raw_access))] if raw_access is not None else list(access_scopes)
    raw_roles = claims.get("roles") if claims.get("roles") is not None else claims.get("role")
    effective_roles = _claim_strings(raw_roles) if raw_roles is not None else (["researcher"] if not reader_configured else [])
    claim_presentation = _redacted_claim_presentation(
        claims, effective_licenses=license_scopes, effective_entitlements=entitlements, effective_roles=effective_roles
    )

    report: dict[str, Any] = {
        "task_id": "SEARCH-E2E-ELIGIBILITY-BEFORE-RANK-20261203",
        "checked_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "tenant_id": args.tenant_id, "persona_id": persona_id, "reader": args.reader,
        "reader_configured": reader_configured, "reader_claim_presentation": claim_presentation,
        "since": since_dt.isoformat().replace("+00:00", "Z") if since_dt else None,
        "receipt_binding_filters": {
            "decision_type": decision_type, "source_event_id": source_event_id, "expected_request_id": expected_request_id,
        },
        "index_eligibility_note": (
            "Index cohort candidate counts reflect SQL pre-ranking predicates only and never establish Search "
            "owner eligibility without an authenticated exact check or verified post-release ordinary CaseFile receipt."
        ),
        "writes_performed": 0, "synthetic_queries_logged": 0,
    }

    exact_requested = bool(args.ordinary_source_id.strip() or args.ordinary_bundle_id.strip())
    exact_verified = False
    if exact_requested:
        try:
            exact_result = resolve_search_citation(
                endpoint, knowledge_object_id=args.ordinary_source_id.strip(),
                evidence_bundle_id=args.ordinary_bundle_id.strip(), tenant_id=args.tenant_id,
                persona_id=persona_id or "committee", env=os.environ,
            )
            report["exact_ordinary_citation"] = exact_result
            exact_verified = exact_result.get("eligible") is True
        except ValueError as exc:
            report["exact_ordinary_citation"] = {"eligible": False, "reason": str(exc)}

    pg_info: dict[str, Any] | None = None
    index_candidates = blocked_license = blocked_entitlement = blocked_acl = 0
    if args.dsn.strip():
        pg_info = _inspect_postgres_readonly(
            args.dsn.strip(), tenant_id=args.tenant_id, persona_id=persona_id, access_scopes=effective_access,
            license_scopes=license_scopes, entitlements=entitlements, role_refs=effective_roles,
            external_audience=claim_presentation["external_audience_role_present"],
            limit=max(1, min(args.receipt_limit, 100)), since_dt=since_dt,
            decision_type=decision_type, source_event_id=source_event_id, expected_request_id=expected_request_id,
        )
        report["postgres_readonly"] = pg_info
        index_candidates = sum(int(r["index_candidate_non_test_rows"]) for r in pg_info["cohorts"])
        blocked_license = sum(int(r["blocked_by_license_rows"]) for r in pg_info["cohorts"])
        blocked_entitlement = sum(int(r["blocked_by_entitlement_rows"]) for r in pg_info["cohorts"])
        blocked_acl = sum(int(r["blocked_by_other_acl_rows"]) for r in pg_info["cohorts"])
        report["index_candidate_non_test_row_count"] = index_candidates
        report["blocked_by_license_row_count"] = blocked_license
        report["blocked_by_entitlement_row_count"] = blocked_entitlement
        report["blocked_by_other_acl_row_count"] = blocked_acl
    else:
        report["postgres_readonly"] = {"status": "skipped_no_dsn"}

    if pg_info is not None and pg_info["post_release_e2e_leak_count"] > 0:
        report["status"] = "failed_e2e_leak_in_receipts"
    elif exact_requested and not exact_verified:
        report["status"] = "exact_ordinary_citation_rejected"
    elif reader_configured and (
        claim_presentation["reader_expired"] or claim_presentation["external_audience_role_present"]
        or not claim_presentation["search_read_role_present"]
    ):
        report["status"] = "reader_ineligible_role_or_audience"
    elif exact_verified:
        report["status"] = "ok_readonly_verified"
        report["verification_basis"] = (
            "owner_exact_and_post_release_receipts"
            if (pg_info is not None and pg_info["post_release_ordinary_positive_receipts"] > 0)
            else "owner_exact_ordinary_citation"
        )
    elif pg_info is None:
        report["status"] = "missing_postgres_dsn"
    elif index_candidates == 0:
        report["status"] = "missing_accessible_positive"
        report["missing_positive_reason"] = (
            "reader_missing_required_entitlement" if blocked_entitlement > 0
            else "reader_missing_required_license_scope" if blocked_license > 0
            else "reader_ineligible_for_acl_or_scope" if blocked_acl > 0
            else "no_non_test_rows_indexed_for_case_file_source_types"
        )
    elif not reader_configured:
        report["status"] = "reader_unconfigured"
    elif pg_info["post_release_ordinary_positive_receipts"] > 0:
        report["status"] = "ok_readonly_verified"
        report["verification_basis"] = "post_release_ordinary_receipts"
    else:
        report["status"] = "no_post_release_positive_evidence"
        report["no_post_release_reason"] = (
            "release_boundary_since_not_supplied" if since_dt is None
            else "only_non_ordinary_or_unbound_post_release_receipts"
            if pg_info["post_release_non_ordinary_receipts_checked"] > 0 and pg_info["post_release_ordinary_receipts_checked"] == 0
            else "no_eligible_hits_in_post_release_ordinary_receipts"
            if pg_info["post_release_ordinary_receipts_checked"] > 0
            else "only_pre_release_receipts_observed" if pg_info["historical_receipts_checked"] > 0
            else "no_post_release_ordinary_receipts_observed"
        )

    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["status"] in ("ok_readonly_verified", "missing_accessible_positive", "no_post_release_positive_evidence") else 1


if __name__ == "__main__":
    raise SystemExit(main())
