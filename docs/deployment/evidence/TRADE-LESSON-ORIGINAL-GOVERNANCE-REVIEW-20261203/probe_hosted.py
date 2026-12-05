#!/usr/bin/env python3
"""Read-only (GET-only) verification of the nine original human-held lessons and Governance state.

PANTHEON_BFF_TOKEN must be an existing legitimate operator session. No login,
token minting, governance proposal/approval, candidate mutation or local writes.
Exit 0: readback matches independent Memory and Governance state on exact pair;
1: failed; 77: intentionally not run (identity-only or no operator session).
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BFF = "https://api.dev.mvl-cap.tw"
FE = "https://app.dev.mvl-cap.tw"
TARGETS = [
    ("persona-6507750312870d03a241", "ooda-persona-dfc47af9d05548f74c45aaa59605a5b9233c69a520cc1822773fa9814e51502e", 5),
    ("persona-2448c7053e33ea48da47", "ooda-persona-54f2ae985f46dc513b003e9d2936cd48aecf117a7adbdbd047088cc9f63a9226", 4),
]
VALID_GOV_STATUSES = {
    "not_requested", "pending", "approved", "rejected", "expired", "revoked", "superseded", "conditional",
}


def get(url, token=None):
    headers = {"Accept": "application/json"}
    if token:
        assert url.startswith(BFF + "/"), "credentials restricted to the configured BFF"
        headers.update({"Authorization": token if token.startswith("Bearer ") else "Bearer " + token,
                        "X-Tenant-Id": "tenant-dev"})
    with urlopen(Request(url, headers=headers, method="GET"), timeout=15) as response:
        raw = response.read(8 * 1024 * 1024 + 1)
        assert len(raw) <= 8 * 1024 * 1024, "probe response exceeded 8 MiB"
        return json.loads(raw)


def pair():
    manifest = get(FE + "/deployment.json")
    version = get(BFF + "/bff/version")
    return {
        "frontend_sha": manifest["frontendSha"],
        "expected_bff": manifest["bffCommit"],
        "served_bff": version["source_commit_sha"],
        "root_run": (manifest.get("releaseAdmission", {}).get("controller") or {}).get("runId")
        or manifest.get("integrationGateRunId"),
    }


def unwrap(body):
    return body.get("data", body)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--identity-only", action="store_true", help="capture public release identity; exits 77")
    parser.add_argument("--expect-bff-commit", help="require this exact hosted BFF commit")
    args = parser.parse_args()
    report = {"at": datetime.now(timezone.utc).isoformat(), "method": "GET only", "rows": [], "status": "not_run"}
    try:
        before = report["release"] = pair()
        assert before["expected_bff"] == before["served_bff"], "manifest/BFF pair mismatch"
        if args.expect_bff_commit:
            assert before["served_bff"] == args.expect_bff_commit, "expected change is not served"
        token = os.getenv("PANTHEON_BFF_TOKEN", "").strip()
        if args.identity_only or not token:
            report["reason"] = "identity_only" if args.identity_only else "legitimate_operator_session_not_supplied"
            return 77
        for persona, packet_id, expected_count in TARGETS:
            packet = unwrap(get(BFF + "/bff/ooda/packets/" + packet_id, token))
            packet = packet.get("packet") or packet
            cycle = packet["persona_cycle"]
            assert packet["packet_id"] == packet_id
            assert cycle["observe_bundle"]["persona_id"] == persona
            assert cycle["observe_bundle"]["tenant_id"] == "tenant-dev"
            original_ids = {
                item["lesson_candidate_id"]
                for item in cycle["lesson_governance"]["results"]
                if item.get("reason") == "human_endorsement_required"
            }
            assert len(original_ids) == expected_count, "original candidate identity set changed"
            memory = unwrap(get(BFF + "/bff/agora/memory?" + urlencode({"persona_id": persona, "scope": "both"}), token))
            owner = {
                c["lesson_candidate_id"]: c
                for c in memory["lesson_candidates"]
                if c.get("persona_id") == persona and c.get("lesson_candidate_id") in original_ids
            }
            assert set(owner) == original_ids, "independent Memory projection is incomplete"
            found, cursor = {}, 0
            for _ in range(8):
                page = get(BFF + f"/bff/personas/{persona}/trade-reflections?" + urlencode({"limit": 100, "cursor": cursor}), token)
                for reflection in page["data"]:
                    for candidate in reflection["lesson_candidates"]:
                        cid = candidate.get("id")
                        if cid in original_ids:
                            assert candidate.get("review_state") == owner[cid]["review_state"], "candidate state differs from Memory"
                            assert candidate.get("memory_review", {}).get("status") == "ok", "Memory owner confirmation unavailable"
                            assert candidate.get("receipt") == owner[cid].get("receipt"), "owner receipt differs"
                            gov = candidate.get("governance_review")
                            assert isinstance(gov, dict), "governance_review missing"
                            assert gov.get("required") is True, "sensitive candidate must require governance"
                            assert gov.get("source") == "governance_approvals", "unexpected governance source"
                            assert gov.get("target_type") == "trade_lesson_candidate", "unexpected governance target_type"
                            assert gov.get("target_id") == cid, "governance target_id mismatch"
                            assert gov.get("status") in VALID_GOV_STATUSES, f"unexpected governance status: {gov.get('status')}"
                            assert gov.get("endorsement_ready") is (gov.get("status") == "approved"), "endorsement_ready mismatch"
                            found[cid] = {
                                "candidate_id": cid,
                                "review_state": candidate["review_state"],
                                "receipt_present": candidate.get("receipt") is not None,
                                "governance_status": gov["status"],
                                "governance_decision_id": gov.get("decision_id"),
                                "endorsement_ready": gov["endorsement_ready"],
                            }
                next_cursor = page["page_info"]["next_cursor"]
                if next_cursor is None:
                    break
                assert isinstance(next_cursor, int) and next_cursor > cursor, "invalid cursor"
                cursor = next_cursor
            assert next_cursor is None, "reflection scan exceeded 8-page bound"
            assert set(found) == original_ids, "original candidate absent from ordinary page"
            report["rows"].append({
                "persona_id": persona,
                "original_candidates": expected_count,
                "candidates": [found[cid] for cid in sorted(found)],
            })
        assert pair() == before, "release changed during check"
        report["status"] = "passed"
        return 0
    except HTTPError as exc:
        report.update(status="failed", reason=f"owner_http_{exc.code}")
        return 1
    except (URLError, OSError, ValueError, KeyError, TypeError, AssertionError) as exc:
        report.update(status="failed", reason=str(exc) if isinstance(exc, AssertionError) else type(exc).__name__)
        return 1
    finally:
        print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    raise SystemExit(main())
