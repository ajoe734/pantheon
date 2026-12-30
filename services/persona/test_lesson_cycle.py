"""LessonCycle against scripted owner transports. The real-owner path is in tests/test_trade_lesson_loop_integration.py."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from services.persona.consult_triggers import RISK_PERSONA_ID
from services.persona.lesson_cycle import MAX_MERGES_PER_CYCLE, MAX_REVIEWS_PER_CYCLE, LessonCycle, lesson_summary
from services.persona.persona_cycle_controller import CaseFileProposal, CaseFileTurnOutput, pending_lesson_count

PERSONA = {"persona_id": "p-alpha", "tenant_id": "tenant-a"}
NOW = datetime(2026, 11, 15, tzinfo=timezone.utc)
ENV = {"PANTHEON_MEMORY_API_URL": "http://memory.test", "PERSONA_JWT_SECRET": "unit-secret",
       "PANTHEON_PERSONA_SERVICE_TOKEN": "persona-token", "PERSONA_API_URL": "http://persona.test"}


@pytest.fixture(autouse=True)
def _service_secret(monkeypatch):
    monkeypatch.setenv("PERSONA_JWT_SECRET", ENV["PERSONA_JWT_SECRET"])


def candidate(n=1, **over):
    return {"lesson_candidate_id": f"lc-{n}", "persona_id": "p-alpha", "tenant_id": "tenant-a", "scope": "execution",
            "proposed_change": "enter on pullbacks", "confidence": 0.7, "review_state": "proposed",
            "created_at": f"2026-11-14T00:00:0{n}Z", "expiry": "2099-01-01T00:00:00Z", "target_env": "paper",
            "trade_episode_ids": ["e1", "e2"], **over}


class Memory:
    def __init__(self, candidates, endorse=(200, {"review_state": "merged"})):
        self.candidates, self.endorse, self.calls = candidates, endorse, []

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url.removeprefix("http://memory.test"), headers, body))
        if method == "GET":
            state = url.split("review_state=")[1]
            return 200, {"candidates": [c for c in self.candidates if c["review_state"] == state]}
        if url.endswith("/risk-review"):
            return 201, {"review_id": "rv-" + url.split("/")[-2], "verdict": body["verdict"]}
        return self.endorse


def risk(verdict="approve", status="completed", decision=None):
    asked = []

    def turn(persona_id, prompt):
        asked.append((persona_id, prompt))
        return SimpleNamespace(status=status, persona_id=persona_id,
                               decision=decision if decision is not None else json.dumps({"verdict": verdict, "reason": "ok"}))
    turn.asked = asked
    return turn


def cycle(memory, turn, **kw):
    return LessonCycle(turn_runner=turn, http=memory, env=ENV, now=lambda: NOW, **kw)


def test_eligible_paper_candidate_is_reviewed_by_the_risk_persona_then_endorsed_with_service_identities():
    memory, turn = Memory([candidate()]), risk()
    result = cycle(memory, turn).govern(PERSONA)["results"][0]
    assert result["status"] == "merged" and result["review_id"] == "rv-lc-1"
    assert [p for p, _ in turn.asked] == [RISK_PERSONA_ID]
    review, endorse = [c for c in memory.calls if c[0] == "POST"]
    assert review[1].endswith("/risk-review") and review[3] == {"verdict": "approve"}
    assert endorse[1].endswith("/paper-endorse") and endorse[3] == {"risk_review": {"review_id": "rv-lc-1"}}
    assert "episodes" not in endorse[3]  # supporting episodes are never supplied by the caller
    import base64
    claims = lambda h: json.loads(base64.urlsafe_b64decode(h["Authorization"].split(".")[1] + "=="))
    assert claims(review[2])["sub"] == RISK_PERSONA_ID and set(claims(review[2])["roles"]) == {"memory-writer", "risk"}
    assert claims(endorse[2])["roles"] == ["persona-svc"] and claims(endorse[2])["tenant_id"] == "tenant-a"


@pytest.mark.parametrize("over,reason", [
    ({"scope": "risk"}, "human_endorsement_required"),
    ({"proposed_change": "raise the position limit"}, "human_endorsement_required"),
    ({"target_env": "canary"}, "human_endorsement_required"),
    ({"expiry": "2000-01-01T00:00:00Z"}, "candidate_expired"),
    ({"trade_episode_ids": []}, "insufficient_supporting_episodes"),
    ({"scope": "pattern", "trade_episode_ids": ["e1", "e2"]}, "insufficient_supporting_episodes"),
    ({"persona_id": "p-other"}, "foreign_candidate"),
])
def test_ineligible_candidates_buy_no_risk_turn_and_touch_nothing(over, reason):
    memory, turn = Memory([candidate(**over)]), risk()
    result = cycle(memory, turn).govern(PERSONA)["results"][0]
    assert result["reason"] == reason and not turn.asked
    assert [c for c in memory.calls if c[0] == "POST"] == []


def test_rejection_is_recorded_and_never_endorsed():
    memory = Memory([candidate()])
    result = cycle(memory, risk("reject")).govern(PERSONA)["results"][0]
    assert result["status"] == "rejected" and all(not c[1].endswith("/paper-endorse") for c in memory.calls)


@pytest.mark.parametrize("turn", [risk(status="error"), risk(decision="approve everything"),
                                  risk(decision=json.dumps({"verdict": "maybe", "reason": "x"}))])
def test_unavailable_or_invalid_risk_answer_changes_nothing(turn):
    memory = Memory([candidate()])
    result = cycle(memory, turn).govern(PERSONA)["results"][0]
    assert result["status"] == "risk_review_unavailable" and [c for c in memory.calls if c[0] == "POST"] == []


def test_owner_refusal_is_recorded_readably():
    memory = Memory([candidate()], endorse=(422, {"detail": {"error": "paper_endorse_failed", "message": "gates failed"}}))
    result = cycle(memory, risk()).govern(PERSONA)["results"][0]
    assert result["status"] == "endorse_refused" and "gates failed" in result["reason"]


def test_review_budget_and_unconfigured_memory():
    memory, turn = Memory([candidate(n) for n in range(1, MAX_REVIEWS_PER_CYCLE + 3)]), risk()
    results = cycle(memory, turn).govern(PERSONA)["results"]
    assert len(turn.asked) == MAX_REVIEWS_PER_CYCLE
    assert [r["status"] for r in results].count("deferred") == 2
    out = LessonCycle(turn_runner=risk(), env={}, http=memory).govern(PERSONA)
    assert out["status"] == "unavailable" and out["reason"] == "memory_owner_unavailable:RuntimeError"


class Registrar:
    configured = True

    def __init__(self):
        self.sent = []

    def register(self, candidates, authorization):
        self.sent.append((candidates, authorization))
        return {"registered": [c["lesson_candidate_id"] for c in candidates[:1]],
                "already_registered": [c["lesson_candidate_id"] for c in candidates[1:]]}


def test_memory_candidates_are_staged_as_proposed_paper_lesson_candidates_only():
    registrar = Registrar()
    output = SimpleNamespace(memory_candidates=[
        {"scope": "pattern", "proposed_change": "wait for the second confirmation", "confidence": 0.6},
        {"scope": "execution", "proposed_change": "avoid the open", "confidence": 1},
        {"summary": "no scope or confidence"}])
    rows = cycle(Memory([]), risk(), registrar=registrar).stage(PERSONA, "packet-1", output)
    assert [r["status"] for r in rows] == ["registered", "already_registered", "not_staged"]
    sent, authorization = registrar.sent[0]
    assert authorization is None  # the registrar mints the tenant-bound service identity
    assert all(c["review_state"] == "proposed" and c["target_env"] == "paper" and c["trade_episode_ids"] == []
               and c["tenant_id"] == "tenant-a" and c["persona_id"] == "p-alpha" for c in sent)
    again = cycle(Memory([]), risk(), registrar=Registrar()).stage(PERSONA, "packet-1", output)
    assert again[0]["lesson_candidate_id"] == rows[0]["lesson_candidate_id"]  # replay keys on the content


def test_stage_without_memory_records_the_reason():
    registrar = Registrar()
    registrar.configured = False
    rows = cycle(Memory([]), risk(), registrar=registrar).stage(
        PERSONA, "p", SimpleNamespace(memory_candidates=[{"scope": "pattern", "proposed_change": "x", "confidence": 0.5}]))
    assert rows[0]["status"] == "not_staged" and rows[0]["reason"].startswith("registration_unavailable")


def _case(source_ids):
    return {"case_file_id": "casefile-1", "groups": {"lessons": {"items": [
        {"item_id": f"lessons:persona:{s}", "source_id": s} for s in source_ids]}}}


def _output(*proposals):
    return CaseFileTurnOutput(orient="o", proposals=list(proposals))


def _proposal(kind="harness_patch", items=(), **parameters):
    return CaseFileProposal(kind=kind, reason="r", evidence_refs=[], parameters=parameters,
                            case_file_item_ids=list(items), none_applicable_reason=None if items else "none")


def test_convert_posts_only_lessons_the_case_file_cites_to_the_owner_route(monkeypatch):
    sent = []

    def http(method, url, headers, body):
        sent.append((method, url, headers, body))
        return 201, {"status": "harness_proposed", "proposal_id": "lrp-1", "kind": "harness_patch"}

    rule = {"kind": "harness_patch", "expected_effect": "fewer weak entries", "spec": {
        "session_id": "s", "base_version": 1, "patch_type": "threshold", "rollback_target": 1,
        "proposed_change": {"cycle_thresholds": {"minimum_evidence_count": 4, "minimum_confidence": 0.9}}}}
    case = _case(["pmem-lesson-lc-1", "pmem-memory-other"])
    out = _output(_proposal(items=["lessons:persona:pmem-lesson-lc-1"], lesson_rule=rule),
                  _proposal(items=["lessons:persona:pmem-memory-other"], lesson_rule=rule),
                  _proposal(items=["lessons:persona:pmem-lesson-lc-1"]),
                  _proposal(kind="no_action"))
    rows = LessonCycle(turn_runner=risk(), http=http, env=ENV).convert(PERSONA, out, {}, case)
    assert [r["status"] for r in rows] == ["harness_proposed", "not_converted"] and rows[0]["lesson_ids"] == ["lc-1"]
    assert rows[1]["reason"] == "lesson_rule_spec_missing"
    method, url, headers, body = sent[0]
    assert url == "http://persona.test/api/personas/p-alpha/lesson-rule-proposals" and method == "POST"
    assert headers == {"Authorization": "Bearer persona-token", "X-Tenant-Id": "tenant-a"}
    assert body["lesson_ids"] == ["lc-1"] and body["case_file"]["case_file_id"] == "casefile-1"


def test_convert_refusal_and_missing_credential_are_recorded():
    rule = {"kind": "gate_check", "expected_effect": "e", "spec": {"gate": "g", "check_name": "c", "description": "d"}}
    out = _output(_proposal(items=["lessons:persona:pmem-lesson-lc-1"], lesson_rule=rule))
    case = _case(["pmem-lesson-lc-1"])
    refused = LessonCycle(turn_runner=risk(), env=ENV, http=lambda *a: (422, {"detail": {"reason": "lesson_not_endorsed:lc-1"}}))
    assert "lesson_not_endorsed:lc-1" in refused.convert(PERSONA, out, {}, case)[0]["reason"]
    bare = LessonCycle(turn_runner=risk(), env={}, http=lambda *a: (_ for _ in ()).throw(AssertionError("no call")))
    assert bare.convert(PERSONA, out, {}, case)[0]["reason"] == "persona_owner_credential_unconfigured"


def test_summary_makes_blocked_steps_visible():
    summary = lesson_summary({"lesson_governance": {"status": "completed", "results": [
        {"status": "merged"}, {"status": "rejected"}, {"status": "endorse_refused"}]},
        "lesson_staging": [{"status": "registered"}], "lesson_rules": [{"proposal_id": "lrp-1"}]})
    assert summary == {"governance": "completed", "governance_reason": None, "merged": 1, "rejected": 1,
                       "blocked": 1, "staged": 1, "rule_proposals": 1,
                       "endorsed_merged": 0, "endorsed_waiting": 0, "endorsed_waiting_reasons": []}


def _endorsed(n=1, **over):
    return candidate(n, review_state="endorsed", scope="Runtime reconciliation", reflection_version="v1",
                     receipt={"action": "endorse", "audit_receipt_id": "decision-1"}, **over)


MISSING_REVIEW = (422, {"detail": {"error": "merge_failed", "message": "risk_review_missing: no review"}})


@pytest.mark.parametrize("verdict,expected", [
    ("approve", ["merge", "risk-review", "merge"]),
    ("reject", ["merge", "risk-review"]),
])
def test_endorsed_review_never_reendorses_or_loops_even_if_retry_still_lacks_evidence(verdict, expected):
    memory, turn = Memory([_endorsed()], endorse=MISSING_REVIEW), risk(verdict)
    result, = cycle(memory, turn).govern(PERSONA)["results"]
    assert [pid for pid, _ in turn.asked] == [RISK_PERSONA_ID]
    posts = [(path.split("/")[-1], body) for method, path, _, body in memory.calls if method == "POST"]
    assert [route for route, _ in posts] == expected
    assert posts[1][1] == {"verdict": verdict}
    assert result["step"] == "merge" and result["review_id"] == "rv-lc-1"
    if verdict == "approve":
        assert result["status"] == "merge_waiting" and "risk_review_missing" in result["reason"]
    else:
        assert result["status"] == "rejected" and result["reason"] == "ok"


@pytest.mark.parametrize("code,error,message", [
    (503, "merge_failed", "risk_review_missing"),
    (422, "governance_approval_missing", "risk_review_missing"),
    (422, "merge_failed", "supporting_episodes_missing"),
    (422, "merge_failed", "risk_review_invalid: risk_review_missing"),
    (422, "merge_failed", "risk_review_missing_other"),
    (422, "merge_failed", None),
])
def test_only_the_specific_missing_review_error_allows_a_risk_turn(code, error, message):
    memory = Memory([_endorsed()], endorse=(code, {"detail": {"error": error, "message": message}}))
    turn = risk()
    result, = cycle(memory, turn).govern(PERSONA)["results"]
    assert result["status"] == "merge_waiting" and not turn.asked
    assert [path.split("/")[-1] for method, path, *_ in memory.calls if method == "POST"] == ["merge"]


@pytest.mark.parametrize("reply", [(403, {}), (201, {}), (201, {"review_id": "r", "verdict": "reject"})])
def test_endorsed_approval_requires_a_recorded_verdict_before_retry(reply):
    memory = Memory([_endorsed()], endorse=MISSING_REVIEW)

    def http(method, url, headers, body):
        response = memory(method, url, headers, body)
        return reply if url.endswith("/risk-review") else response

    result, = cycle(http, risk()).govern(PERSONA)["results"]
    assert result["status"] == "risk_review_not_recorded"
    assert [path.split("/")[-1] for method, path, *_ in memory.calls if method == "POST"] == ["merge", "risk-review"]


def test_endorsed_and_proposed_share_the_same_risk_budget():
    proposed = [candidate(i) for i in range(MAX_REVIEWS_PER_CYCLE - 1)]
    memory = Memory([*proposed, _endorsed(7), _endorsed(8), candidate(9)], endorse=MISSING_REVIEW)
    turn = risk("reject")
    governance = cycle(memory, turn).govern(PERSONA)
    assert len(turn.asked) == MAX_REVIEWS_PER_CYCLE
    reviewed, waiting, deferred = governance["results"][-3:]
    assert reviewed["status"] == "rejected" and reviewed["review_id"] == "rv-lc-7"
    assert waiting["status"] == "merge_waiting" and waiting["reason"] == "review_budget_exhausted"
    assert deferred["status"] == "deferred" and deferred["reason"] == "review_budget_exhausted"
    assert pending_lesson_count(governance) == 1


def test_approved_retries_count_towards_the_merge_cap(monkeypatch):
    monkeypatch.setattr("services.persona.lesson_cycle.MAX_MERGES_PER_CYCLE", 3)
    memory, turn = Memory([_endorsed(1), _endorsed(2), _endorsed(3)], endorse=MISSING_REVIEW), risk()
    _, last, deferred = cycle(memory, turn).govern(PERSONA)["results"]
    assert len(turn.asked) == 2
    assert len([path for _, path, *_ in memory.calls if path.endswith("/merge")]) == 3
    assert last["reason"] == deferred["reason"] == "merge_budget_exhausted"
    assert last["review_id"] == "rv-lc-2" and "review_id" not in deferred


def test_endorsed_paper_lesson_is_merged_by_the_owner_route_with_a_read_only_approval_role():
    memory, turn = Memory([_endorsed()], endorse=(200, {**_endorsed(), "review_state": "merged"})), risk()
    governance = cycle(memory, turn).govern(PERSONA)
    assert governance["results"] == [{"lesson_candidate_id": "lc-1", "step": "merge", "status": "merged"}]
    (_method, path, headers, body), = [c for c in memory.calls if c[0] == "POST"]
    assert path == "/api/memory/trade-lessons/lc-1/merge" and body is None and not turn.asked
    import base64
    claims = json.loads(base64.urlsafe_b64decode(headers["Authorization"].split(".")[1] + "=="))
    assert claims["roles"] == ["persona-svc", "approval_reader"] and claims["tenant_id"] == "tenant-a"
    summary = lesson_summary({"lesson_governance": governance})
    assert summary["endorsed_merged"] == 1 and summary["endorsed_waiting"] == 0
    assert pending_lesson_count(governance) == 0  # endorsed lessons are not waiting for endorsement


@pytest.mark.parametrize("over,reason", [
    ({"expiry": "2000-01-01T00:00:00Z"}, "candidate_expired"),
    ({"target_env": "canary"}, "not_paper_target"),
    ({"target_env": "live"}, "not_paper_target"),
])
def test_expired_canary_and_live_endorsed_lessons_are_never_sent_to_merge(over, reason):
    memory, turn = Memory([_endorsed(**over)]), risk()
    governance = cycle(memory, turn).govern(PERSONA)
    assert not turn.asked
    assert [c for c in memory.calls if c[0] == "POST"] == []
    summary = lesson_summary({"lesson_governance": governance})
    assert summary["endorsed_waiting_reasons"] == [{"lesson_candidate_id": "lc-1", "reason": reason}]
    assert pending_lesson_count(governance) == 0


def test_merge_refusal_is_counted_with_its_reason_and_the_pass_is_bounded():
    refusal = (403, {"detail": {"error": "governance_approval_refused", "message": "revoked"}})
    memory = Memory([_endorsed(n) for n in range(MAX_MERGES_PER_CYCLE + 2)], endorse=refusal)
    summary = lesson_summary({"lesson_governance": cycle(memory, risk()).govern(PERSONA)})
    assert len([c for c in memory.calls if c[0] == "POST"]) == MAX_MERGES_PER_CYCLE
    assert summary["endorsed_merged"] == 0 and summary["endorsed_waiting"] == MAX_MERGES_PER_CYCLE + 2
    assert len(summary["endorsed_waiting_reasons"]) == 8
    assert "governance_approval_refused: revoked" in summary["endorsed_waiting_reasons"][0]["reason"]


def test_memory_candidate_format_uses_single_scope_label_constant():
    from services.persona.lesson_cycle import MEMORY_CANDIDATE_FORMAT
    from services.persona.trade_reflection_pipeline import LESSON_SCOPE_LABELS

    assert f'"scope": one of {"|".join(LESSON_SCOPE_LABELS)}' in MEMORY_CANDIDATE_FORMAT


@pytest.mark.parametrize(
    "over",
    [
        {"scope": "risk"},
        {"scope": "policy"},
        {"scope": "execution"},
        {"scope": "Paper-trade performance attribution"},
        {"scope": "execution", "proposed_change": "adjust position sizing"},
        {"target_env": "canary"},
    ],
)
def test_expired_candidates_report_candidate_expired_before_eligibility(over):
    memory, turn = Memory([candidate(expiry="2000-01-01T00:00:00Z", **over)]), risk()
    result = cycle(memory, turn).govern(PERSONA)["results"][0]
    assert result == {"lesson_candidate_id": "lc-1", "status": "skipped", "reason": "candidate_expired"}
    assert not turn.asked
    assert [c for c in memory.calls if c[0] == "POST"] == []


def test_expired_foreign_candidate_still_reports_foreign_candidate():
    memory, turn = Memory([candidate(persona_id="p-other", expiry="2000-01-01T00:00:00Z")]), risk()
    result = cycle(memory, turn).govern(PERSONA)["results"][0]
    assert result == {"lesson_candidate_id": "lc-1", "status": "skipped", "reason": "foreign_candidate"}
    assert not turn.asked
    assert [c for c in memory.calls if c[0] == "POST"] == []


def test_hosted_15_candidate_snapshot_separates_11_expired_from_4_live_human_waiting():
    from services.persona.persona_cycle_controller import lesson_endorsement_waiting

    hosted_now = datetime(2026, 12, 24, 0, 0, 0, tzinfo=timezone.utc)
    scopes = [
        "Paper-trade performance attribution",
        "Scheduled paper-trade review",
        "Runtime reconciliation",
        "Paper-trade evidence",
        "pre-trade governance",
        "position sizing",
        "post-trade telemetry",
        "exit attribution",
        "scheduled_pattern/exit auditability",
    ]
    rows = []
    # 9 of 2026-11-16 (expired 2026-12-16)
    for idx, scope in enumerate(scopes, start=1):
        rows.append(
            candidate(
                idx,
                scope=scope,
                created_at=f"2026-11-16T00:00:{idx:02d}Z",
                expiry="2026-12-16T00:00:00Z",
            )
        )
    # 2 of 2026-11-23 (expired 2026-12-23)
    for idx in (10, 11):
        rows.append(
            candidate(
                idx,
                scope=scopes[idx % len(scopes)],
                created_at=f"2026-11-23T00:00:{idx:02d}Z",
                expiry="2026-12-23T00:00:00Z",
            )
        )
    # 2 of 2026-12-07 (live until 2027-01-06)
    for idx in (12, 13):
        rows.append(
            candidate(
                idx,
                scope=scopes[idx % len(scopes)],
                created_at=f"2026-12-07T00:00:{idx:02d}Z",
                expiry="2027-01-06T00:00:00Z",
            )
        )
    # 2 of 2026-12-17 (live until 2027-01-16)
    for idx in (14, 15):
        rows.append(
            candidate(
                idx,
                scope=scopes[idx % len(scopes)],
                created_at=f"2026-12-17T00:00:{idx:02d}Z",
                expiry="2027-01-16T00:00:00Z",
            )
        )

    memory, turn = Memory(rows), risk()
    governed = LessonCycle(turn_runner=turn, http=memory, env=ENV, now=lambda: hosted_now).govern(PERSONA)
    by_id = {r["lesson_candidate_id"]: r for r in governed["results"]}
    expired_ids = {f"lc-{i}" for i in range(1, 12)}
    live_ids = {f"lc-{i}" for i in range(12, 16)}

    assert all(by_id[cid]["status"] == "skipped" and by_id[cid]["reason"] == "candidate_expired" for cid in expired_ids)
    assert all(by_id[cid]["status"] == "skipped" and by_id[cid]["reason"] == "human_endorsement_required" for cid in live_ids)
    assert not turn.asked
    assert [c for c in memory.calls if c[0] == "POST"] == []

    waiting = lesson_endorsement_waiting(governed, "pkt-1")
    assert waiting is not None
    assert waiting["human_endorsement_required_count"] == 4
    assert set(waiting["human_endorsement_candidate_ids"]) == live_ids
    assert expired_ids.isdisjoint(waiting["human_endorsement_candidate_ids"])

@pytest.mark.parametrize("field", ["lesson_candidate_id", "tenant_id", "persona_id", "reflection_version",
                                   "receipt", "target_env"])
def test_merge_response_must_identify_the_original_endorsement(field):
    response = {**_endorsed(), "review_state": "merged", field: "other"}
    memory, turn = Memory([_endorsed()], endorse=(200, response)), risk()
    result, = cycle(memory, turn).govern(PERSONA)["results"]
    assert result["status"] == "merge_waiting"
    assert result["reason"] == "merge_response_mismatch:" + field
    assert not turn.asked
