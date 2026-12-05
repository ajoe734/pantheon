"""Local contract replay of the identity collision in the two December 3 owner receipts."""
import argparse
import json
from pathlib import Path
from services.consultation.meetings import _validate_adopted_actions

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("receipts", type=Path, nargs="?",
                        default=Path(__file__).with_name("qinghe-dec3-two-ticket-requirements.json"))
    args = parser.parse_args()
    data = json.loads(args.receipts.read_text())
    prior, duplicate = data["tickets"]
    tid = prior["ticket_id"]
    origin = duplicate["origin"]
    assert origin["source_action_id"] == tid
    assert prior["review"]["review_source"] == origin["meeting_id"]
    # Isolate identity/routing. The case reference and verification envelope below are
    # local test inputs. The action fields, assignee, review reason and IDs are owner data.
    case_ref = "case:test-observed-history"
    criterion = prior["origin"]["acceptance_criterion"]
    evidence = {"kind": "research_note", "artifact_id": "note-test-replay",
                "tenant_id": "tenant-dev", "checksum": "replay-only"}
    owner = prior["owner"]
    meeting = {"tenant_id": "tenant-dev", "meeting_id": origin["meeting_id"],
               "meeting_series": {"meeting_type": origin["meeting_type"], "subject_ref": origin["subject_ref"]},
               "participant_action_capabilities": [{"persona_id": owner, "status": "allowed",
                   "can_receive_persona_action": True, "allowed_deliverables": ["research_note"]}],
               "prior_actions": [{"action_id": tid, "revision": 1, "state": "submitted",
                   "evidence_available": True, "acceptance_criterion": criterion, "evidence_refs": [evidence]}],
               "prior_action_evidence": [{**evidence, "action_id": tid, "status": "ok"}]}
    action = {**{k: origin[k] for k in ("source_action_id", "deliverable", "acceptance_criterion", "next_review")},
              "assignee": owner, "assignee_kind": "persona", "source_refs": [case_ref]}
    review = {"action_id": tid, "decision": "return", "reason": prior["review"]["reason"],
              "submitted_revision": 1, "acceptance_criterion": criterion, "evidence_refs": [evidence]}
    unrelated = {**action, "source_action_id": "independent-paper-valuation",
                 "deliverable": "Inspect an independent valuation discrepancy",
                 "acceptance_criterion": "Cite the independent valuation and source."}
    samples = {"original_return_only": [], "actual_id_collision": [action],
               "independent_work_with_return": [unrelated], "repeated_new_action": [unrelated, unrelated]}
    output = {}
    for label, items in samples.items():
        adopted, reviews, rejected = _validate_adopted_actions(
            {"outcome": "actions_adopted", "actions":items, "action_reviews":[review]}, meeting, {case_ref})
        output[label] = {"adopted_source_ids": [r["source_action_id"] for r in adopted],
                         "reviewed_ids":[r["action_id"] for r in reviews], "rejections": rejected}
    assert output["actual_id_collision"]["adopted_source_ids"] == []
    assert output["actual_id_collision"]["rejections"] == [{"index": 0,
        "reason": "source_action_id_is_prior_ticket_use_action_reviews"}]
    assert output["actual_id_collision"]["reviewed_ids"] == [tid]
    assert not output["original_return_only"]["adopted_source_ids"]
    assert output["independent_work_with_return"]["adopted_source_ids"] == ["independent-paper-valuation"]
    assert output["repeated_new_action"]["rejections"][0]["reason"] == "duplicate_source_action_id"
    paged = {}
    for status in ("ok", "unavailable", "denied"):
        unloaded = {**meeting, "prior_actions": [], "prior_action_evidence": [],
                    "prior_actions_source": {"status": status, "pages": {
                        "submitted": {"status": status, "has_more": True}}}}
        for typed in (False, True):
            source = ("meeting_action:" if typed else "") + tid
            adopted, reviews, rejected = _validate_adopted_actions(
                {"actions": [{**action, "source_action_id": source}, unrelated],
                 "action_reviews": [review]}, unloaded, {case_ref})
            assert [r["source_action_id"] for r in adopted] == [unrelated["source_action_id"]]
            assert not reviews  # The unseen original cannot be reviewed from an ID alone.
            assert rejected[0] == {"index": 0,
                "reason": "source_action_id_is_unresolved_research_ticket_reference"}
            paged[f"{status}_{'typed' if typed else 'plain'}"] = {
                "adopted_source_ids": [r["source_action_id"] for r in adopted],
                "reviewed_ids": [], "rejections": rejected}
    print(json.dumps({"scope": "local validation replay, no Research write, sample evidence envelope",
                      "historical_production_blob": "ee2f18f9bfa71ef4da0f93c43ec4600881e380b4",
                      "historical_backend": data["release"]["bff"], "cases": output,
                      "unloaded_original_cases": paged}, indent=2))

if __name__ == "__main__":
    main()
