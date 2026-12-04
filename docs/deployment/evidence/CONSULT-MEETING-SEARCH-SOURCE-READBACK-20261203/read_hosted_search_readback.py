#!/usr/bin/env python3
"""Read-only hosted readback for CONSULT-MEETING-SEARCH-SOURCE-READBACK-20261203.

Run inside the deployed consultation-svc (or persona) container on an exact
hosted FE/BFF pair after deployment. Uses ONLY the container's existing
configured CaseFile Search endpoint and token (no copied credentials, no new
meetings, no Search ranking queries/snapshots, and no evidence writes).

Outputs fixed status/reason codes, counts and IDs only — never raw source text,
URLs, tokens or exception bodies.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from acceptance.meeting_action_followthrough import check_archived_search_readback
from services.consultation.meetings import _screen_formal_case_for_prompts
from services.knowledge.case_file import resolve_search_citation, search_owner_from_env

ARCHIVED_PROVENANCE_PATH = (
    REPO_ROOT
    / "docs/deployment/evidence/PERSONA-MEETING-ACTION-RETURN-SOURCES-20261203/archived-search-provenance.json"
)


def _load_archived_cases() -> list[dict[str, Any]]:
    provenance = json.loads(ARCHIVED_PROVENANCE_PATH.read_text(encoding="utf-8"))
    bundle_by_id = {row["source_id"]: row["archived_bundle"] for row in provenance["owner_receipt"]["rows"]}
    cases: list[dict[str, Any]] = []
    for case in provenance["prior_replay"]["cases"]:
        cases.append({
            "meeting_id": case["meeting"],
            "citations": [
                {"source_id": item["record"], "evidence_bundle_id": bundle_by_id[item["record"]]}
                for item in case["checked"]
            ],
        })
    return cases


def _check_formal_prompt_screening(
    archived_cases: list[dict[str, Any]],
    *,
    tenant_id: str,
    ordinary: dict[str, str] | None,
) -> dict[str, Any]:
    """Read-only in-memory formal prompt screening over retained archived citations.

    Uses Consultation's existing Search principal and bounded shared cache; performs
    zero store writes, zero meeting creations, zero model turns, and zero Search
    ranking queries. Emits fixed status/reason codes, IDs and counts only.
    """
    cache: dict[Any, Any] = {}
    case_reports: list[dict[str, Any]] = []
    all_ok = True
    for case in archived_cases:
        mid = case["meeting_id"]
        fixture_items = [
            {
                "item_id": f"evidence:search_excerpt:{c['source_id']}",
                "group": "evidence",
                "kind": "search_excerpt",
                "source_owner": "search",
                "source_id": c["source_id"],
                "evidence_bundle_id": c["evidence_bundle_id"],
                "excerpt": "retained-archived-placeholder",
                "subject_fields": {},
            }
            for c in case["citations"]
        ]
        items = list(fixture_items)
        if ordinary is not None:
            items.append({
                "item_id": f"evidence:search_excerpt:{ordinary['source_id']}",
                "group": "evidence",
                "kind": "search_excerpt",
                "source_owner": "search",
                "source_id": ordinary["source_id"],
                "evidence_bundle_id": ordinary["evidence_bundle_id"],
                "excerpt": "retained-ordinary-placeholder",
                "subject_fields": {},
            })
        screened_case, screened_items, _elig, blocked, reasons = _screen_formal_case_for_prompts(
            case_file={
                "subject": {"tenant_id": tenant_id, "persona_id": "committee"},
                "groups": {"evidence": {"status": "ok" if items else "empty", "items": items}},
            },
            case_file_items=items,
            meeting={"meeting_id": mid, "tenant_id": tenant_id, "chair_persona_id": "committee"},
            tenant_id=tenant_id,
            search_cache=cache,
            env=os.environ,
        )
        fixture_ids = {c["source_id"] for c in case["citations"]}
        admitted_fixtures = [
            i["source_id"]
            for i in screened_case["groups"]["evidence"]["items"]
            if i.get("source_id") in fixture_ids
        ]
        admitted_fixture_items = [
            i["source_id"] for i in screened_items if i.get("source_id") in fixture_ids
        ]
        ordinary_admitted: bool | None = None
        if ordinary is not None:
            ordinary_admitted = any(
                i.get("source_id") == ordinary["source_id"]
                for i in screened_case["groups"]["evidence"]["items"]
            )
        expected_reasons_ok = (not fixture_ids) or ("test_source_forbidden" in reasons)
        case_ok = (
            len(admitted_fixtures) == 0
            and len(admitted_fixture_items) == 0
            and expected_reasons_ok
            and (ordinary_admitted is not False)
        )
        if not case_ok:
            all_ok = False
        row: dict[str, Any] = {
            "meeting_id": mid,
            "original_fixture_count": len(fixture_ids),
            "admitted_fixture_count": len(admitted_fixtures),
            "blocked_alias_count": len(blocked),
            "withheld_reasons": reasons,
            "evidence_group_status": screened_case["groups"]["evidence"].get("status"),
            "passed": case_ok,
        }
        if ordinary_admitted is not None:
            row["ordinary_admitted"] = ordinary_admitted
        case_reports.append(row)
    return {"passed": all_ok, "cases": case_reports}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", default=os.getenv("PANTHEON_TENANT_ID", "tenant-dev"))
    parser.add_argument("--reader", choices=("consultation_chair", "persona_ordinary"), default="consultation_chair")
    parser.add_argument("--ordinary-source-id", default="", help="Optional existing ordinary KnowledgeObject ID")
    parser.add_argument("--ordinary-bundle-id", default="", help="Optional matching EvidenceBundle ID")
    args = parser.parse_args(argv)

    persona_reader = args.reader == "persona_ordinary"
    endpoint = search_owner_from_env(os.environ, persona_reader=persona_reader)
    ordinary = (
        {"source_id": args.ordinary_source_id.strip(), "evidence_bundle_id": args.ordinary_bundle_id.strip()}
        if args.ordinary_source_id.strip() and args.ordinary_bundle_id.strip()
        else None
    )

    def _evaluate(_reader: str, source_id: str, bundle_id: str) -> dict[str, Any]:
        return resolve_search_citation(
            endpoint,
            knowledge_object_id=source_id,
            evidence_bundle_id=bundle_id,
            tenant_id=args.tenant_id,
            persona_id="committee",
            env=os.environ,
        )

    archived_cases = _load_archived_cases()
    report = check_archived_search_readback(
        _evaluate,
        archived_cases,
        readers=(args.reader,),
        ordinary_candidate=ordinary,
    )
    if args.reader == "consultation_chair":
        formal = _check_formal_prompt_screening(
            archived_cases,
            tenant_id=args.tenant_id,
            ordinary=ordinary,
        )
        report["formal_prompt_screening"] = formal
        report["passed"] = bool(report["passed"] and formal["passed"])
    report["reader_configured"] = bool(endpoint and endpoint.base_url and endpoint.token)
    report["tenant_id"] = args.tenant_id
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
