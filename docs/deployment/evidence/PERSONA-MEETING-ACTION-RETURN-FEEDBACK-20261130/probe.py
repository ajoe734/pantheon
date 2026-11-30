#!/usr/bin/env python3
"""Read-only consistency probe for original-ticket Research/cycle JSON snapshots.

No network, credentials or writes. Snapshot provenance must be established by
the caller; a local fixture result is not evidence of hosted deployment.
"""
import argparse
import json


def verify(ticket, packet):
    tid, owner = ticket["ticket_id"], ticket["owner"]
    assert ticket["tenant_id"] == packet["tenant_id"]
    cycle = packet["persona_cycle"]
    rows = cycle["observe_bundle"]["meeting_actions"]
    row, = [r for r in rows["runnable"] if r["ticket_id"] == tid]
    assert row["action_id"] == tid and row["owner"] == row["accountable_persona_id"] == owner
    assert row["state"] == "returned" and row["accepted"] is False
    assert row["acceptance_criterion"] == ticket["meeting_action"]["acceptance_criterion"]
    review = row["review_decision"]
    assert review["decision"] == "return" and review["reason"].strip()
    assert review["reviewed_by"] != owner and review["review_source"].strip()
    assert row["revision"] == review["submission_revision"] + 1
    returned, = [e for e in ticket["lifecycle_history"]
                 if e.get("revision") == row["revision"] and e.get("action") == "return"]
    assert returned["review_decision"] == review
    prior = row["prior_submission"]
    assert prior["status"] == "returned_prior_work" and prior["revision"] == review["submission_revision"]
    refs = lambda items: [(r["kind"], r["artifact_id"], r["checksum"]) for r in items]
    assert refs(prior["evidence_refs"]) == refs(returned["evidence_refs"])
    case = cycle["case_files"][cycle["case_file"]["case_file_id"]]
    anchor = f"facts:meeting_action_ticket:{tid}"
    fact, = [i for i in case["groups"]["facts"]["items"] if i["item_id"] == anchor]
    assert fact["subject_fields"]["review_decision"] == review
    assert fact["subject_fields"]["prior_submission"] == prior
    assert refs(fact["evidence_refs"]) == refs(row["evidence_refs"])
    decision, = [d for d in cycle["decisions"] if d.get("ticket_id") == tid]
    assert decision["status"] == "submitted" and decision["delivered_by"] == owner
    assert anchor in decision["cited_case_file_item_ids"]
    corrected, = [e for e in ticket["lifecycle_history"] if e.get("action") == "submit"
                   and e.get("revision") == decision["revision"]]
    assert corrected["revision"] > returned["revision"] and corrected["accountable_owner"] == owner
    assert refs(corrected["evidence_refs"]) != refs(returned["evidence_refs"])
    return {"status": "passed", "scope": "provided_owner_and_cycle_snapshots",
            "ticket_id": tid, "returned_revision": returned["revision"],
            "corrected_revision": corrected["revision"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ticket", required=True, help="Research detail JSON, after the corrected submission")
    parser.add_argument("--packet", required=True, help="ordinary cycle packet JSON for that correction")
    args = parser.parse_args()
    with open(args.ticket) as stream:
        ticket = json.load(stream)
    with open(args.packet) as stream:
        packet = json.load(stream)
    print(json.dumps(verify(ticket, packet)))
