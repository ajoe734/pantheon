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

    report = check_archived_search_readback(
        _evaluate,
        _load_archived_cases(),
        readers=(args.reader,),
        ordinary_candidate=ordinary,
    )
    report["reader_configured"] = bool(endpoint and endpoint.base_url and endpoint.token)
    report["tenant_id"] = args.tenant_id
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
