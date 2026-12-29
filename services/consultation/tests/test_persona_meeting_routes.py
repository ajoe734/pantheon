"""Tests for C1 consultation meeting routes, roster/servant rules, budgets, and client."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Iterator

from fastapi.testclient import TestClient
import pytest

from services.consultation import main as consultation_main
from services.consultation.store import ConsultationStore
from services.consultation.workflow_state import WorkflowStateStore

TENANT = "tenant-routes"
SERVICE_TOKEN = "routes-service-token"


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("CONSULTATION_AUTH_REQUIRED", "true")
    monkeypatch.setenv("CONSULTATION_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("PANTHEON_TENANT_ID", TENANT)
    monkeypatch.setenv("PANTHEON_MEMORY_STORE", str(tmp_path / "inst_mem.json"))
    monkeypatch.setenv("PANTHEON_PERSONA_MEMORY_STORE", str(tmp_path / "persona_mem.json"))
    monkeypatch.setenv("PANTHEON_MEMORY_DATA_DIR", str(tmp_path / "mem_dir"))
    consultation_main.store = ConsultationStore(str(tmp_path / "domain"))
    consultation_main.workflow_state = WorkflowStateStore(tmp_path / "wf.sqlite3")
    consultation_main.meeting_provider = None
    consultation_main.auto_run_meetings = False
    yield TestClient(consultation_main.app)


def _headers(idem_key: str | None = None, tenant: str = TENANT) -> dict[str, str]:
    h = {
        "Authorization": f"Bearer {SERVICE_TOKEN}",
        "X-Pantheon-Tenant-Id": tenant,
        "X-Pantheon-Service-Actor": "test-caller",
    }
    if idem_key:
        h["Idempotency-Key"] = idem_key
    return h


def test_catalogue_lists_six_amended_types_with_mt4_attribution_review(
    client: TestClient,
) -> None:
    resp = client.get("/api/consult/meetings/catalogue", headers=_headers())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) >= {"types", "schedule", "refusals"}
    types = body["types"]
    assert len(types) == 6
    by_code = {t["meeting_type"]: t for t in types}
    assert set(by_code) == {"MT-1", "MT-2", "MT-3", "MT-4", "MT-5", "MT-6"}
    assert by_code["MT-4"]["slug"] == "performance_attribution_review"
    for item in types:
        assert item["enabled"] is True
        assert item["cadence"]
        assert isinstance(item["roster_rule"], dict)
        assert isinstance(item["budget"], dict)


def test_post_meetings_accepts_six_types_refuses_others_and_is_idempotent(
    client: TestClient,
) -> None:
    payload = {
        "meeting_type": "MT-1",
        "topic": "Weekly pool evolution direction",
        "convened_by": {"kind": "persona", "id": "persona-alpha"},
        "participants": ["persona-alpha", "persona-beta", "persona-risk-officer"],
        "evidence_refs": ["facts:pool:alpha-v1"],
    }
    r1 = client.post("/api/consult/meetings", json=payload, headers=_headers("idem-mt1"))
    assert r1.status_code == 202, r1.text
    d1 = r1.json()
    assert d1["status"] == "convened"
    assert d1["meeting_id"].startswith("mtg-")

    # Idempotent replay with same Idempotency-Key and payload
    r2 = client.post("/api/consult/meetings", json=payload, headers=_headers("idem-mt1"))
    assert r2.status_code == 202
    assert r2.json() == d1

    # Conflicting payload with same Idempotency-Key -> 409
    conflict = {**payload, "topic": "Different topic"}
    r_conflict = client.post("/api/consult/meetings", json=conflict, headers=_headers("idem-mt1"))
    assert r_conflict.status_code == 409

    # Retired post_mortem and unknown types are refused with 422
    for bad_type in ("post_mortem", "MT-4_post_mortem", "unknown_meeting_type"):
        bad_resp = client.post(
            "/api/consult/meetings",
            json={**payload, "meeting_type": bad_type},
            headers=_headers(f"idem-{bad_type}"),
        )
        assert bad_resp.status_code == 422, bad_resp.text
        assert bad_resp.json()["reason"] == "unsupported_meeting_type"

    # Also refused on /api/consult/requests when consultation_type=persona_meeting
    req_resp = client.post(
        "/api/consult/requests",
        json={
            "request_type": "persona_policy",
            "requested_by": {"actor_type": "persona", "actor_id": "persona-alpha"},
            "from_persona_id": "persona-alpha",
            "target_type": "post_mortem",
            "target_id": "t-1",
            "consultation_type": "persona_meeting",
            "trace_id": "trace-bad-req",
        },
        headers=_headers(),
    )
    assert req_resp.status_code == 422


def test_private_servant_and_agora_advisor_roster_rules(client: TestClient) -> None:
    # 1. Private servant attends a meeting convened by its owning user
    own_user_resp = client.post(
        "/api/consult/meetings",
        json={
            "meeting_type": "MT-1",
            "topic": "Trader workshop strategy review",
            "convened_by": {"kind": "agora_user", "id": "trader-u1"},
            "participants": [
                {"persona_id": "persona-alpha", "role": "chair", "origin": "institutional"},
                {
                    "persona_id": "agora-servant-u1",
                    "origin": "private_servant",
                    "agora_user_id": "trader-u1",
                },
                {
                    "persona_id": "agora-advisor-macro",
                    "origin": "agora_advisor",
                    "lifecycle_state": "consultable",
                    "environment_ceiling": "paper",
                },
                {"persona_id": "persona-risk-officer", "role": "risk_reviewer"},
            ],
        },
        headers=_headers("idem-servant-own"),
    )
    assert own_user_resp.status_code == 202, own_user_resp.text
    mtg_id = own_user_resp.json()["meeting_id"]
    detail = client.get(f"/api/consult/meetings/{mtg_id}", headers=_headers()).json()
    origins = {p["persona_id"]: p for p in detail["participants"]}
    assert origins["agora-servant-u1"]["origin"] == "private_servant"
    assert origins["agora-servant-u1"]["agora_user_id"] == "trader-u1"
    assert origins["agora-advisor-macro"]["origin"] == "agora_advisor"

    # 2. Private servant attends an MT-4 review whose subject is its own trader (even when convened by persona)
    mt4_own_trader = client.post(
        "/api/consult/meetings",
        json={
            "meeting_type": "MT-4",
            "topic": "Outlier attribution for trader-u1",
            "convened_by": {"kind": "persona", "id": "persona-alpha"},
            "subject_ref": "trader:trader-u1",
            "attribution_record_id": "attr-u1-001",
            "participants": [
                {"persona_id": "persona-alpha", "role": "chair"},
                {
                    "persona_id": "agora-servant-u1",
                    "origin": "private_servant",
                    "agora_user_id": "trader-u1",
                },
                {"persona_id": "persona-risk-officer", "role": "risk_reviewer"},
                {"persona_id": "persona-red-team", "role": "red_team"},
            ],
        },
        headers=_headers("idem-mt4-servant"),
    )
    assert mt4_own_trader.status_code == 202, mt4_own_trader.text

    # 3. Private servant is REFUSED in a meeting convened by another user
    other_user = client.post(
        "/api/consult/meetings",
        json={
            "meeting_type": "MT-1",
            "topic": "Other user workshop",
            "convened_by": {"kind": "agora_user", "id": "trader-u2"},
            "participants": [
                {"persona_id": "persona-alpha", "role": "chair"},
                {
                    "persona_id": "agora-servant-u1",
                    "origin": "private_servant",
                    "agora_user_id": "trader-u1",
                },
            ],
        },
        headers=_headers("idem-servant-other-user"),
    )
    assert other_user.status_code == 422
    assert other_user.json()["reason"] == "private_servant_not_allowed"

    # 4. Private servant is REFUSED in an institutional non-MT-4 meeting
    inst_non_mt4 = client.post(
        "/api/consult/meetings",
        json={
            "meeting_type": "MT-2",
            "topic": "Institutional optimisation",
            "convened_by": {"kind": "persona", "id": "persona-alpha"},
            "participants": [
                {"persona_id": "persona-alpha", "role": "chair"},
                {
                    "persona_id": "agora-servant-u1",
                    "origin": "private_servant",
                    "agora_user_id": "trader-u1",
                },
            ],
        },
        headers=_headers("idem-servant-inst-mt2"),
    )
    assert inst_non_mt4.status_code == 422
    assert inst_non_mt4.json()["reason"] == "private_servant_not_allowed"

    # 5. Private servant is REFUSED in an MT-4 review whose subject is a DIFFERENT trader
    mt4_other_trader = client.post(
        "/api/consult/meetings",
        json={
            "meeting_type": "MT-4",
            "topic": "Outlier attribution for trader-u2",
            "convened_by": {"kind": "persona", "id": "persona-alpha"},
            "subject_ref": "trader:trader-u2",
            "attribution_record_id": "attr-u2-001",
            "participants": [
                {"persona_id": "persona-alpha", "role": "chair"},
                {
                    "persona_id": "agora-servant-u1",
                    "origin": "private_servant",
                    "agora_user_id": "trader-u1",
                },
                {"persona_id": "persona-risk-officer", "role": "risk_reviewer"},
                {"persona_id": "persona-red-team", "role": "red_team"},
            ],
        },
        headers=_headers("idem-mt4-wrong-servant"),
    )
    assert mt4_other_trader.status_code == 422
    assert mt4_other_trader.json()["reason"] == "private_servant_not_allowed"

    # 6. User-private or non-operational Agora advisor is REFUSED
    bad_advisor = client.post(
        "/api/consult/meetings",
        json={
            "meeting_type": "MT-1",
            "topic": "Advisor eligibility check",
            "convened_by": {"kind": "persona", "id": "persona-alpha"},
            "participants": [
                {"persona_id": "persona-alpha", "role": "chair"},
                {
                    "persona_id": "agora-advisor-draft",
                    "origin": "agora_advisor",
                    "lifecycle_state": "draft",
                },
            ],
        },
        headers=_headers("idem-bad-advisor"),
    )
    assert bad_advisor.status_code == 422
    assert bad_advisor.json()["reason"] == "agora_advisor_ineligible"


def test_budgets_and_insufficient_participants_refusals(client: TestClient) -> None:
    # 1. Cross-persona meeting (MT-3) with < 2 trading personas -> insufficient_participants
    insuff = client.post(
        "/api/consult/meetings",
        json={
            "meeting_type": "MT-3",
            "topic": "Strategy ideation with only 1 trading persona",
            "convened_by": {"kind": "persona", "id": "persona-alpha"},
            "participants": [
                {"persona_id": "persona-alpha", "role": "chair"},
                {"persona_id": "persona-red-team", "role": "red_team"},
            ],
        },
        headers=_headers("idem-insuff"),
    )
    assert insuff.status_code == 422
    assert insuff.json()["reason"] == "insufficient_participants"

    # 2. > 5 participants -> participant_budget_exceeded
    too_many = client.post(
        "/api/consult/meetings",
        json={
            "meeting_type": "MT-3",
            "topic": "Too many participants",
            "convened_by": {"kind": "persona", "id": "persona-1"},
            "participants": [f"persona-{i}" for i in range(1, 7)],
        },
        headers=_headers("idem-too-many"),
    )
    assert too_many.status_code == 422
    assert too_many.json()["reason"] == "participant_budget_exceeded"

    # 3. Rounds > 2 without chair new_evidence -> round_budget_exceeded
    bad_rounds = client.post(
        "/api/consult/meetings",
        json={
            "meeting_type": "MT-1",
            "topic": "Too many rounds",
            "convened_by": {"kind": "persona", "id": "persona-alpha"},
            "participants": ["persona-alpha", "persona-beta", "persona-risk-officer"],
            "rounds_requested": 3,
        },
        headers=_headers("idem-bad-rounds"),
    )
    assert bad_rounds.status_code == 422
    assert bad_rounds.json()["reason"] == "round_budget_exceeded"

    # 4. Calls > max_calls_per_meeting -> call_budget_exceeded
    bad_calls = client.post(
        "/api/consult/meetings",
        json={
            "meeting_type": "MT-1",
            "topic": "Too many calls",
            "convened_by": {"kind": "persona", "id": "persona-alpha"},
            "participants": ["persona-alpha", "persona-beta", "persona-risk-officer"],
            "calls_requested": 25,
        },
        headers=_headers("idem-bad-calls"),
    )
    assert bad_calls.status_code == 422
    assert bad_calls.json()["reason"] == "call_budget_exceeded"

    # 5. Weekly persona limit (max 3 meetings per persona per ISO week)
    for idx in range(3):
        ok = client.post(
            "/api/consult/meetings",
            json={
                "meeting_type": "MT-1",
                "topic": f"Weekly meeting #{idx + 1}",
                "convened_by": {"kind": "persona", "id": "persona-weekly-cap"},
                "participants": ["persona-weekly-cap", "persona-risk-officer"],
                "iso_week": "2026-W46",
            },
            headers=_headers(f"idem-wk-{idx}"),
        )
        assert ok.status_code == 202, ok.text

    fourth = client.post(
        "/api/consult/meetings",
        json={
            "meeting_type": "MT-2",
            "topic": "Fourth meeting in same ISO week",
            "convened_by": {"kind": "persona", "id": "persona-weekly-cap"},
            "participants": ["persona-weekly-cap", "persona-risk-officer"],
            "iso_week": "2026-W46",
        },
        headers=_headers("idem-wk-4"),
    )
    assert fourth.status_code == 422
    assert fourth.json()["reason"] == "weekly_persona_budget_exceeded"

    # Verify all refusals are recorded in GET /api/consult/meetings/catalogue
    cat = client.get("/api/consult/meetings/catalogue", headers=_headers()).json()
    reasons = {r["reason"] for r in cat["refusals"]}
    assert {
        "insufficient_participants",
        "participant_budget_exceeded",
        "round_budget_exceeded",
        "call_budget_exceeded",
        "weekly_persona_budget_exceeded",
    } <= reasons

    # Verify unknown meeting_id returns 404
    assert client.get("/api/consult/meetings/mtg-does-not-exist", headers=_headers()).status_code == 404


@pytest.mark.parametrize(
    "meeting_status,work_status,last_error,replay_count,expected",
    [
        ("convened", "dead_letter", "persona agent answer is not valid JSON", 0, 202),
        ("convened", "dead_letter", "consultation agent ensure failed", 3, 202),
        ("convened", "dead_letter", "consultation agent ensure failed", 2, 422),
        ("closed", "completed", None, 3, 422),
        ("in_progress", "pending", None, 3, 422),
        ("in_round", "leased", None, 3, 422),
        ("convened", "blocked", None, 3, 422),
        ("convened", "missing", None, 0, 422),
        ("convened", "unavailable", None, 0, 422),
        ("convened", "unreadable", None, 0, 422),
        ("convened", "dead_letter", "consultation agent ensure failed", "invalid", 422),
        ("refused", "pending", None, 0, 202),
    ],
)
def test_weekly_budget_uses_owner_recovery_state_once_without_rewriting_history(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    meeting_status: str,
    work_status: str,
    last_error: str | None,
    replay_count: Any,
    expected: int,
) -> None:
    store = consultation_main.store
    workflow = consultation_main.workflow_state
    for idx in range(3):
        meeting_id = f"mtg-budget-{idx}"
        store.put_meeting({
            "meeting_id": meeting_id,
            "tenant_id": TENANT,
            "iso_week": "2026-W49",
            "status": meeting_status if idx == 0 else "closed",
            "participants": [{"persona_id": "persona-weekly"}],
        })
        workflow.ensure_request(tenant_id=TENANT, request_id=meeting_id)
    for suffix, tenant, week in [
        ("other-tenant", "tenant-other", "2026-W49"),
        ("other-week", TENANT, "2026-W48"),
    ]:
        store.put_meeting({
            "meeting_id": f"mtg-budget-{suffix}",
            "tenant_id": tenant,
            "iso_week": week,
            "status": "closed",
            "participants": [{"persona_id": "persona-weekly"}],
        })
    original_meetings = store.list_meetings()
    original_work = workflow.list_items(tenant_id=TENANT)
    rows = copy.deepcopy(original_work)
    target = next(row for row in rows if row["request_id"] == "mtg-budget-0")
    target.update(status=work_status, last_error=last_error, replay_count=replay_count)
    if work_status == "missing":
        rows.remove(target)
    supplied_rows = copy.deepcopy(rows)
    reads = []

    def read_items(*, tenant_id: str) -> list[dict[str, Any]]:
        reads.append(tenant_id)
        if work_status == "unreadable":
            raise OSError("workflow state unreadable")
        return rows

    monkeypatch.setattr(workflow, "list_items", read_items)
    if work_status == "unavailable":
        monkeypatch.setattr(consultation_main, "workflow_state", None)
    response = client.post(
        "/api/consult/meetings",
        json={
            "meeting_type": "MT-1",
            "topic": "Fourth weekly meeting",
            "convened_by": {"kind": "persona", "id": "persona-weekly"},
            "participants": ["persona-weekly", "persona-risk-officer"],
            "iso_week": "2026-W49",
        },
        headers=_headers("weekly-recovery"),
    )
    assert response.status_code == expected, response.text
    if expected == 422:
        assert response.json()["reason"] == "weekly_persona_budget_exceeded"
    assert reads == ([] if work_status == "unavailable" else [TENANT])
    assert rows == supplied_rows
    for meeting in original_meetings:
        assert store.get_meeting(meeting["meeting_id"]) == meeting
    for row in original_work:
        assert workflow.get(tenant_id=TENANT, request_id=row["request_id"]) == row


def test_weekly_budget_keeps_risk_and_red_team_exempt(client: TestClient) -> None:
    for idx in range(4):
        persona = f"persona-risk-exempt-{idx}"
        response = client.post(
            "/api/consult/meetings",
            json={
                "meeting_type": "MT-1",
                "topic": "Shared risk and red team participants",
                "convened_by": {"kind": "persona", "id": persona},
                "participants": [persona, "persona-risk-officer", "persona-red-team"],
                "iso_week": "2026-W49",
            },
            headers=_headers(f"risk-exempt-{idx}"),
        )
        assert response.status_code == 202, response.text


def test_operator_review_route_persists_disposition_survives_restart_and_enforces_guards(
    client: TestClient,
    tmp_path: Path,
) -> None:
    # 1. Seed a legacy closed REVIEW meeting (null unreadable_reason, 2 rounds, 0 proposals)
    legacy_review_mtg = {
        "meeting_id": "mtg-2c016da5651a0dc4",
        "tenant_id": TENANT,
        "meeting_type": "MT-1",
        "meeting_code": "MT-1",
        "meeting_slug": "weekly_pool_evolution_review",
        "topic": "Pool evolution review for persona-2448c7053e33ea48da47 (2026-W47)",
        "status": "closed",
        "outcome": "REVIEW",
        "chair_persona_id": "persona-2448c7053e33ea48da47",
        "convened_by": {"kind": "persona", "id": "persona-2448c7053e33ea48da47"},
        "participants": [
            {"persona_id": "persona-2448c7053e33ea48da47", "role": "chair", "origin": "institutional"},
            {"persona_id": "persona-risk-officer", "role": "risk_reviewer", "origin": "institutional"},
        ],
        "round": 2,
        "created_at": "2026-11-20T17:38:10Z",
        "closed_at": "2026-11-20T17:40:52Z",
        "case_file_items": [
            {
                "item_id": "facts:pool:persona-2448c7053e33ea48da47:v1",
                "group": "facts",
                "kind": "pool_snapshot",
                "source_owner": "persona",
                "excerpt": "Pool v1 active member",
            }
        ],
        "rounds": [
            {
                "round": 1,
                "positions": [
                    {
                        "label": "role:chair|style:momentum#1",
                        "persona_id": "persona-2448c7053e33ea48da47",
                        "role": "chair",
                        "stance": "request_more_research",
                        "confidence": 0.62,
                        "citations": ["facts:pool:persona-2448c7053e33ea48da47:v1"],
                    }
                ],
            },
            {
                "round": 2,
                "positions": [
                    {
                        "label": "role:risk_reviewer|style:risk_governance#2",
                        "persona_id": "persona-risk-officer",
                        "role": "risk_reviewer",
                        "stance": "request_more_research",
                        "confidence": 0.74,
                        "citations": ["facts:pool:persona-2448c7053e33ea48da47:v1"],
                    }
                ],
            },
        ],
        "synthesis": {
            "proposals": [],
            "tally": {"voting": False, "binding": False, "by_stance": {"request_more_research": 2}, "mean_confidence": 0.68},
            "dissent_memo_id": "mem-dissent-mtg-2c016da5651a0dc4",
            "outcome": "REVIEW",
            "unreadable_reason": None,
            "summary": "Synthesis empty or unreadable; recorded as REVIEW with no proposal.",
            "voting": False,
        },
        "trace_id": "trace-mtg-2c016da5651a0dc4",
    }
    consultation_main.store.put_meeting(legacy_review_mtg)

    # Also seed a closed non-REVIEW meeting
    non_review_mtg = {
        **legacy_review_mtg,
        "meeting_id": "mtg-proposals-issued-01",
        "outcome": "proposals_issued",
        "synthesis": {
            "proposals": [{"proposal_id": "prop-1", "kind": "research_demand"}],
            "outcome": "proposals_issued",
            "summary": "Issued 1 research demand",
        },
    }
    consultation_main.store.put_meeting(non_review_mtg)

    # 2. Legacy detail exposes cause as 'unknown', operator_review as None, and actual evidence_refs
    pre_detail = client.get("/api/consult/meetings/mtg-2c016da5651a0dc4", headers=_headers()).json()
    assert pre_detail["operator_review"] is None
    assert pre_detail["synthesis_unreadable_reason"] == "unknown"
    assert pre_detail["synthesis"]["unreadable_reason"] == "unknown"
    assert "facts:pool:persona-2448c7053e33ea48da47:v1" in pre_detail["evidence_refs"]
    assert "mem-dissent-mtg-2c016da5651a0dc4" in pre_detail["evidence_refs"]

    # 3. Reject other tenants (404 when meeting not in caller tenant, 403 on payload tenant mismatch)
    assert (
        client.post(
            "/api/consult/meetings/mtg-2c016da5651a0dc4/review",
            json={"note": "Cross-tenant attempt", "reviewed_by": "op-1"},
            headers=_headers(tenant="other-tenant"),
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/consult/meetings/mtg-2c016da5651a0dc4/review",
            json={"note": "Mismatch payload tenant", "reviewed_by": "op-1", "tenant_id": "other-tenant"},
            headers=_headers(),
        ).status_code
        == 403
    )

    # 4. Reject disallowed roles (viewer, trader, persona) and spoofed bff:<operator_id>
    for bad_actor in ("persona:persona-alpha", "bff:viewer", "bff:trader"):
        bad_hdrs = {**_headers(), "X-Pantheon-Service-Actor": bad_actor}
        assert (
            client.post(
                "/api/consult/meetings/mtg-2c016da5651a0dc4/review",
                json={"note": "Disallowed actor"},
                headers=bad_hdrs,
            ).status_code
            == 403
        )
    spoof_hdrs = {**_headers(), "X-Pantheon-Service-Actor": "bff:op-alice"}
    assert (
        client.post(
            "/api/consult/meetings/mtg-2c016da5651a0dc4/review",
            json={"note": "Spoofed reviewer", "reviewed_by": "op-bob"},
            headers=spoof_hdrs,
        ).status_code
        == 403
    )

    # 5. Reject non-REVIEW meetings (409) and empty or >2000-char notes (422)
    op_hdrs = {**_headers("idem-rev-1"), "X-Pantheon-Service-Actor": "bff:op-alice"}
    non_rev_resp = client.post(
        "/api/consult/meetings/mtg-proposals-issued-01/review",
        json={"note": "Cannot review non-REVIEW meeting", "reviewed_by": "op-alice"},
        headers=op_hdrs,
    )
    assert non_rev_resp.status_code == 409
    assert non_rev_resp.json()["reason"] == "meeting_not_in_review"

    assert (
        client.post(
            "/api/consult/meetings/mtg-2c016da5651a0dc4/review",
            json={"note": "   ", "reviewed_by": "op-alice"},
            headers=op_hdrs,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/consult/meetings/mtg-2c016da5651a0dc4/review",
            json={"note": "x" * 2001, "reviewed_by": "op-alice"},
            headers=op_hdrs,
        ).status_code
        == 422
    )

    # 6. Valid operator review persists and records cause='unknown' on legacy data
    note = "Both participants requested more research twice; closed review with zero proposals."
    ok_resp = client.post(
        "/api/consult/meetings/mtg-2c016da5651a0dc4/review",
        json={"note": note, "reviewed_by": "op-alice"},
        headers=op_hdrs,
    )
    assert ok_resp.status_code == 200, ok_resp.text
    reviewed = ok_resp.json()
    assert reviewed["replayed"] is False
    assert reviewed["operator_review"]["status"] == "reviewed"
    assert reviewed["operator_review"]["disposition"] == "closed_no_proposal"
    assert reviewed["operator_review"]["note"] == note
    assert reviewed["operator_review"]["reviewed_by"] == "op-alice"
    assert reviewed["operator_review"]["reviewed_at"]
    assert reviewed["operator_review"]["cause"] == "unknown"
    assert reviewed["outcome"] == "REVIEW"
    assert reviewed["synthesis"]["outcome"] == "REVIEW"
    assert reviewed["synthesis"]["proposals"] == []
    assert reviewed["synthesis"]["summary"] == "Synthesis empty or unreadable; recorded as REVIEW with no proposal."
    assert len(reviewed["rounds"]) == 2

    lifecycle_lines_after_first = len(
        consultation_main.store.lifecycle_log_path.read_text(encoding="utf-8").splitlines()
    )
    audit_events_after_first = len(
        consultation_main.store.list_audit_for_request("mtg-2c016da5651a0dc4")
    )
    assert audit_events_after_first == 1

    # 7. Repeated identical submission returns the exact same disposition and writes 0 new events
    replay_resp = client.post(
        "/api/consult/meetings/mtg-2c016da5651a0dc4/review",
        json={"note": note, "reviewed_by": "op-alice"},
        headers={**_headers("idem-rev-2"), "X-Pantheon-Service-Actor": "bff:op-alice"},
    )
    assert replay_resp.status_code == 200
    replayed = replay_resp.json()
    assert replayed["replayed"] is True
    assert replayed["operator_review"] == reviewed["operator_review"]
    assert (
        len(consultation_main.store.lifecycle_log_path.read_text(encoding="utf-8").splitlines())
        == lifecycle_lines_after_first
    )
    assert len(consultation_main.store.list_audit_for_request("mtg-2c016da5651a0dc4")) == 1

    # 8. Concurrent/conflicting submission by another operator or with a different note returns 409 without overwriting
    conflict_other_op = client.post(
        "/api/consult/meetings/mtg-2c016da5651a0dc4/review",
        json={"note": note, "reviewed_by": "op-bob"},
        headers={**_headers("idem-conflict-op"), "X-Pantheon-Service-Actor": "bff:op-bob"},
    )
    assert conflict_other_op.status_code == 409
    assert conflict_other_op.json()["reason"] == "meeting_already_reviewed"

    conflict_diff_note = client.post(
        "/api/consult/meetings/mtg-2c016da5651a0dc4/review",
        json={"note": "Attempt to overwrite rationale", "reviewed_by": "op-alice"},
        headers=op_hdrs,
    )
    assert conflict_diff_note.status_code == 409
    assert conflict_diff_note.json()["reason"] == "meeting_already_reviewed"

    # 9. Survives process restart (fresh ConsultationStore reload from disk)
    consultation_main.store = ConsultationStore(str(tmp_path / "domain"))
    after_restart = client.get("/api/consult/meetings/mtg-2c016da5651a0dc4", headers=_headers()).json()
    assert after_restart["operator_review"] == reviewed["operator_review"]
    assert after_restart["outcome"] == "REVIEW"
    assert after_restart["synthesis"]["proposals"] == []
    assert len(after_restart["rounds"]) == 2


def test_operator_review_partial_write_failures_restart_concurrency_and_unicode_bounds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setenv("CONSULTATION_AUTH_REQUIRED", "true")
    monkeypatch.setenv("CONSULTATION_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("PANTHEON_TENANT_ID", TENANT)
    data_dir = tmp_path / "domain_recovery"
    consultation_main.store = ConsultationStore(str(data_dir))
    consultation_main.workflow_state = WorkflowStateStore(tmp_path / "wf_recovery.sqlite3")
    consultation_main.meeting_provider = None
    consultation_main.auto_run_meetings = False
    http = TestClient(consultation_main.app, raise_server_exceptions=False)

    def _seed_review_meeting(mid: str) -> None:
        consultation_main.store.put_meeting(
            {
                "meeting_id": mid,
                "tenant_id": TENANT,
                "meeting_type": "MT-1",
                "meeting_code": "MT-1",
                "topic": f"Failure recovery test {mid}",
                "status": "closed",
                "outcome": "REVIEW",
                "chair_persona_id": "persona-2448c7053e33ea48da47",
                "convened_by": {"kind": "persona", "id": "persona-2448c7053e33ea48da47"},
                "participants": [{"persona_id": "persona-2448c7053e33ea48da47", "role": "chair"}],
                "round": 2,
                "case_file_items": [{"item_id": "facts:pool:1", "excerpt": "Pool Sharpe 1.2"}],
                "rounds": [{"round": 1, "positions": []}],
                "synthesis": {
                    "proposals": [],
                    "outcome": "REVIEW",
                    "unreadable_reason": None,
                    "summary": "Synthesis empty or unreadable; recorded as REVIEW with no proposal.",
                },
                "trace_id": f"trace-{mid}",
            }
        )

    def _review_lifecycle_events(mid: str) -> list[dict[str, Any]]:
        import json as _json

        events = []
        for raw_line in consultation_main.store.lifecycle_log_path.read_text(encoding="utf-8").splitlines():
            if not raw_line.strip():
                continue
            ev = _json.loads(raw_line)
            if ev.get("record_type") == "persona_meeting" and ev.get("record_id") == mid:
                op_rev = (ev.get("payload") or {}).get("operator_review")
                if isinstance(op_rev, dict) and op_rev.get("status") == "reviewed":
                    events.append(ev)
        return events

    def _review_outbox_records(mid: str) -> list[Any]:
        out = []
        for rec in consultation_main.store.outbox.load():
            payload = getattr(rec.event, "payload", None) or {}
            if payload.get("record_type") == "persona_meeting" and payload.get("record_id") == mid:
                op_rev = (payload.get("payload") or {}).get("operator_review")
                if isinstance(op_rev, dict) and op_rev.get("status") == "reviewed":
                    out.append(rec)
        return out

    op_alice_hdrs = {**_headers("idem-rec-alice"), "X-Pantheon-Service-Actor": "bff:op-alice"}
    op_bob_hdrs = {**_headers("idem-rec-bob"), "X-Pantheon-Service-Actor": "bff:op-bob"}

    # --- Case 1: Inject one outbox.append OSError ---
    _seed_review_meeting("mtg-fail-outbox-1")
    real_outbox_append = consultation_main.store.outbox.append
    outbox_calls = {"n": 0}

    def _fail_outbox_once(record: Any) -> None:
        outbox_calls["n"] += 1
        if outbox_calls["n"] == 1:
            raise OSError("simulated outbox disk full on first review commit")
        real_outbox_append(record)

    monkeypatch.setattr(consultation_main.store.outbox, "append", _fail_outbox_once)

    r1_outbox = http.post(
        "/api/consult/meetings/mtg-fail-outbox-1/review",
        json={"note": "Outbox recovery rationale", "reviewed_by": "op-alice"},
        headers=op_alice_hdrs,
    )
    assert r1_outbox.status_code == 500
    assert len(_review_lifecycle_events("mtg-fail-outbox-1")) == 1
    first_ts = _review_lifecycle_events("mtg-fail-outbox-1")[0]["payload"]["operator_review"]["reviewed_at"]
    assert len(_review_outbox_records("mtg-fail-outbox-1")) == 0
    assert len(consultation_main.store.list_audit_for_request("mtg-fail-outbox-1")) == 0

    # Conflicting operator during partial state is rejected with 409 and cannot overwrite op-alice
    r_conflict_outbox = http.post(
        "/api/consult/meetings/mtg-fail-outbox-1/review",
        json={"note": "Bob trying to hijack partial review", "reviewed_by": "op-bob"},
        headers=op_bob_hdrs,
    )
    assert r_conflict_outbox.status_code == 409

    # Identical retry recovers outbox + audit without writing a second review lifecycle event
    r2_outbox = http.post(
        "/api/consult/meetings/mtg-fail-outbox-1/review",
        json={"note": "Outbox recovery rationale", "reviewed_by": "op-alice"},
        headers=op_alice_hdrs,
    )
    assert r2_outbox.status_code == 200, r2_outbox.text
    b2_outbox = r2_outbox.json()
    assert b2_outbox["operator_review"]["reviewed_by"] == "op-alice"
    assert b2_outbox["operator_review"]["reviewed_at"] == first_ts
    assert len(_review_lifecycle_events("mtg-fail-outbox-1")) == 1
    assert len(_review_outbox_records("mtg-fail-outbox-1")) == 1
    assert len(consultation_main.store.list_audit_for_request("mtg-fail-outbox-1")) == 1

    monkeypatch.setattr(consultation_main.store.outbox, "append", real_outbox_append)

    # --- Case 2: Inject one append_audit OSError (plus process restart before retry) ---
    _seed_review_meeting("mtg-fail-audit-1")
    real_append_audit = consultation_main.store.append_audit
    audit_calls = {"n": 0}

    def _fail_audit_once(event: Any) -> None:
        audit_calls["n"] += 1
        if audit_calls["n"] == 1:
            raise OSError("simulated audit log I/O failure on first review commit")
        real_append_audit(event)

    monkeypatch.setattr(consultation_main.store, "append_audit", _fail_audit_once)

    r1_audit = http.post(
        "/api/consult/meetings/mtg-fail-audit-1/review",
        json={"note": "Audit recovery rationale", "reviewed_by": "op-alice"},
        headers=op_alice_hdrs,
    )
    assert r1_audit.status_code == 500
    assert len(_review_lifecycle_events("mtg-fail-audit-1")) == 1
    audit_first_ts = _review_lifecycle_events("mtg-fail-audit-1")[0]["payload"]["operator_review"]["reviewed_at"]
    assert len(_review_outbox_records("mtg-fail-audit-1")) == 1
    assert len(consultation_main.store.list_audit_for_request("mtg-fail-audit-1")) == 0

    # Simulate process restart before retry
    consultation_main.store = ConsultationStore(str(data_dir))

    r2_audit = http.post(
        "/api/consult/meetings/mtg-fail-audit-1/review",
        json={"note": "Audit recovery rationale", "reviewed_by": "op-alice"},
        headers=op_alice_hdrs,
    )
    assert r2_audit.status_code == 200, r2_audit.text
    b2_audit = r2_audit.json()
    assert b2_audit["replayed"] is True
    assert b2_audit["operator_review"]["reviewed_by"] == "op-alice"
    assert b2_audit["operator_review"]["reviewed_at"] == audit_first_ts
    assert len(_review_lifecycle_events("mtg-fail-audit-1")) == 1
    assert len(_review_outbox_records("mtg-fail-audit-1")) == 1
    audits = consultation_main.store.list_audit_for_request("mtg-fail-audit-1")
    assert len(audits) == 1
    assert audits[0].action == "meeting_review_recorded"
    assert audits[0].actor_ref.actor_id == "op-alice"

    # --- Case 3: Concurrent identical and conflicting requests ---
    _seed_review_meeting("mtg-concurrent-1")

    def _attempt(idx: int) -> tuple[int, str]:
        is_alice = idx % 2 == 0
        actor = "op-alice" if is_alice else "op-bob"
        note_val = "Concurrent winning review rationale" if is_alice else "Concurrent conflicting rationale"
        resp = http.post(
            "/api/consult/meetings/mtg-concurrent-1/review",
            json={"note": note_val, "reviewed_by": actor},
            headers={**_headers(f"idem-conc-{idx}"), "X-Pantheon-Service-Actor": f"bff:{actor}"},
        )
        return resp.status_code, (resp.json().get("operator_review") or {}).get("reviewed_by", "")

    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(_attempt, range(6)))

    ok_actors = {actor for code, actor in outcomes if code == 200}
    conflict_codes = [code for code, _ in outcomes if code == 409]
    assert len(ok_actors) == 1
    assert len(conflict_codes) == 3
    assert len(_review_lifecycle_events("mtg-concurrent-1")) == 1
    assert len(_review_outbox_records("mtg-concurrent-1")) == 1
    assert len(consultation_main.store.list_audit_for_request("mtg-concurrent-1")) == 1

    # --- Case 4: Unicode 2000-character boundaries (ASCII, Chinese, 4-byte Emoji, and 2001 rejection) ---
    for idx, valid_note in enumerate(
        (
            "a" * 2000,
            "澄" * 2000,
            "📈" * 2000,
        ),
        start=1,
    ):
        mid = f"mtg-unicode-ok-{idx}"
        _seed_review_meeting(mid)
        u_resp = http.post(
            f"/api/consult/meetings/{mid}/review",
            json={"note": valid_note, "reviewed_by": "op-alice"},
            headers=op_alice_hdrs,
        )
        assert u_resp.status_code == 200, (idx, u_resp.text)
        assert u_resp.json()["operator_review"]["note"] == valid_note

    _seed_review_meeting("mtg-unicode-too-long")
    for invalid_note in ("a" * 2001, "澄" * 2001, "📈" * 2001):
        too_long_resp = http.post(
            "/api/consult/meetings/mtg-unicode-too-long/review",
            json={"note": invalid_note, "reviewed_by": "op-alice"},
            headers=op_alice_hdrs,
        )
        assert too_long_resp.status_code == 422
        assert too_long_resp.json()["reason"] == "review_note_too_long"


def test_mt3_with_enrolled_roster_convened_by_persona_is_convened_not_refused(client: TestClient) -> None:
    from services.persona.meeting_triggers import enrolled_roster, RED_TEAM_ENTRY

    ids = ["persona-alpha", "persona-beta", "persona-gamma"]
    resp = client.post(
        "/api/consult/meetings",
        json={
            "meeting_type": "MT-3",
            "topic": "Strategy ideation (enrolled roster)",
            "convened_by": {"kind": "persona", "id": ids[0]},
            "participants": enrolled_roster(ids[0], ids, trading_cap=4, extras=(RED_TEAM_ENTRY,)),
        },
        headers=_headers("idem-mt3-enrolled"),
    )
    assert resp.status_code == 202, resp.text
    assert resp.json().get("status") == "convened", resp.text


@pytest.mark.parametrize('reason,summary,cause,outcome,status,shown', [
    ('Original diagnostic remains open; no baseline evidence was submitted.', None, 'model_output_missing', 'REVIEW', 'closed', True),
    ('', None, 'model_output_missing', 'REVIEW', 'closed', False),
    (None, None, 'model_output_missing', 'REVIEW', 'closed', False),
    ('Synthesis empty or unreadable (model_output_missing); recorded as REVIEW with no proposal.', None, 'model_output_missing', 'REVIEW', 'closed', False),
    ('Reason only', 'Deliberate chair REVIEW', 'model_output_missing', 'REVIEW', 'closed', False),
    ('Reason only', '', 'model_output_missing', 'REVIEW', 'closed', False),
    ('Reason only', None, 'timeout', 'REVIEW', 'closed', False),
    ('Reason only', None, 'model_output_missing', 'completed_no_proposal', 'closed', False),
    ('Reason only', None, 'model_output_missing', 'REVIEW', 'convened', False),
])
def test_historical_placeholder_projects_only_saved_reason_without_mutation(
        client, reason, summary, cause, outcome, status, shown):
    import copy
    placeholder = 'Synthesis empty or unreadable (model_output_missing); recorded as REVIEW with no proposal.'
    if summary is None:
        summary = placeholder
    record = {'meeting_id': 'mtg-history', 'tenant_id': TENANT, 'meeting_type': 'MT-2',
        'status': status, 'outcome': outcome, 'participants': [], 'synthesis_unreadable_reason': cause,
        'synthesis': {'outcome': outcome, 'summary': summary, 'no_action_reason': reason,
                      'unreadable_reason': cause, 'proposals': [], 'actions': [], 'action_reviews': []}}
    consultation_main.store.put_meeting(record)
    before = copy.deepcopy(consultation_main.store.get_meeting('mtg-history'))
    response = client.get('/api/consult/meetings/mtg-history', headers=_headers())
    assert response.status_code == 200, response.text
    detail = response.json()
    expected = placeholder + ' Recorded no-action reason (historical REVIEW unchanged): ' + reason if shown else summary
    assert detail['synthesis']['summary'] == expected
    assert detail['synthesis']['outcome'] == outcome
    assert detail['synthesis_unreadable_reason'] == cause
    assert detail['synthesis']['no_action_reason'] == reason
    assert not detail['synthesis']['proposals'] and not detail['actions']
    assert consultation_main.store.get_meeting('mtg-history') == before
    assert client.get('/api/consult/meetings/mtg-history', headers=_headers(tenant='other')).status_code == 404
    assert client.get('/api/consult/meetings/mtg-history', headers={
        'X-Pantheon-Tenant-Id': TENANT}).status_code in {401, 403}


# --- CONSULT-OPERATOR-MTG-EVIDENCE-REFS-20261202 ----------------------------

_QINGHE_PERSONA_ID = "persona-2448c7053e33ea48da47"
_QINGHE_MEMBER_ARTIFACT_ID = "artifact-persona-paper-06d4775a9b6a8f63b311"
_QINGHE_BINDING_ID = "pcb-persona-paper-06d4775a9b6a8f63b311"
_MTG_4AA1_RECORDED_EVIDENCE_REFS = [
    f"facts:strategy_pool:{_QINGHE_PERSONA_ID}@11",
    f"facts:registry_entry:{_QINGHE_MEMBER_ARTIFACT_ID}",
    f"facts:member_virtual_book:{_QINGHE_MEMBER_ARTIFACT_ID}",
    "evidence:search_excerpt:ko-evi-04275e27f59d0886-15f6d52a7ec6",
    "evidence:search_excerpt:ko-evi-7cc5f89d925599f2-8a53b61dd533",
    "evidence:search_excerpt:ko-evi-1217cd1c8ccc7274-94a73ebc0814",
    "pmem-4ff56598-64ee-5ef4-91af-356b70f5d189",
]
_MTG_B6DA_RECORDED_BROKEN_ITEM_IDS = [
    f"facts:registry_entry:facts:strategy_pool:{_QINGHE_PERSONA_ID}@11",
    f"facts:registry_entry:facts:registry_entry:{_QINGHE_MEMBER_ARTIFACT_ID}",
    f"facts:registry_entry:facts:member_virtual_book:{_QINGHE_MEMBER_ARTIFACT_ID}",
    "facts:registry_entry:evidence:search_excerpt:ko-evi-04275e27f59d0886-15f6d52a7ec6",
    "facts:registry_entry:evidence:search_excerpt:ko-evi-7cc5f89d925599f2-8a53b61dd533",
    "facts:registry_entry:evidence:search_excerpt:ko-evi-1217cd1c8ccc7274-94a73ebc0814",
    "facts:registry_entry:pmem-4ff56598-64ee-5ef4-91af-356b70f5d189",
]


def _install_qinghe_owner_stub(
    monkeypatch: pytest.MonkeyPatch,
    *,
    return_pmem_in_lessons: bool = False,
) -> list[tuple[str, str]]:
    """Wire deterministic owner APIs matching the recorded hosted Qinghe shapes."""
    from services.consultation import meetings as meetings_mod
    from services.knowledge import case_file as cf

    calls: list[tuple[str, str]] = []
    monkeypatch.setenv("PANTHEON_REGISTRY_API_URL", "http://registry.invalid")
    monkeypatch.setenv("PANTHEON_PERSONA_API_URL", "http://persona.invalid")
    monkeypatch.setenv("PANTHEON_TELEMETRY_API_URL", "http://telemetry.invalid")
    monkeypatch.setenv("PANTHEON_MEMORY_API_URL", "http://memory.invalid")
    monkeypatch.setenv("PANTHEON_SEARCH_API_URL", "http://search.invalid")
    monkeypatch.setattr(
        meetings_mod,
        "_fetch_persona_directory",
        lambda _tenant_id: {
            _QINGHE_PERSONA_ID: {
                "persona_id": _QINGHE_PERSONA_ID,
                "status": "active",
                "strategy_family": "close_to_close_momentum",
                "metadata": {"trading": True},
            }
        },
    )

    registry_entry = {
        "registry_id": _QINGHE_MEMBER_ARTIFACT_ID,
        "artifact_type": "execution_bundle",
        "strategy_id": "strategy-persona-06d4775a9b6a8f63b311",
        "version": "1.0.0",
        "artifact_state": "approved",
        "owner_tenant": TENANT,
        "metadata": {
            "market": "TW",
            "tenant_id": TENANT,
            "persona_id": _QINGHE_PERSONA_ID,
            "execution_context": "paper",
            "persona_capital_binding_id": _QINGHE_BINDING_ID,
            "strategy_artifact": {
                "artifact_id": _QINGHE_MEMBER_ARTIFACT_ID,
                "strategy_id": "strategy-persona-06d4775a9b6a8f63b311",
                "version": "1.0.0",
                "strategy_logic": {
                    "kind": "close_to_close_momentum",
                    "positive_action": "BUY",
                    "non_positive_action": "SELL",
                },
                "parameters": {
                    "market": "TW",
                    "symbols": ["2330.TWSE"],
                    "bar_frequency": "1d",
                    "lookback_bars": 2,
                    "momentum_threshold": 0.0,
                },
            },
        },
    }
    pool_doc = {
        "schema_version": "persona_strategy_pool.v1",
        "tenant_id": TENANT,
        "persona_id": _QINGHE_PERSONA_ID,
        "pool_version": 11,
        "change_reason": "paper pool reweight: refused; virtual_book_high_water_history_missing",
        "members": [
            {
                "artifact_ref": _QINGHE_MEMBER_ARTIFACT_ID,
                "stage": "active",
                "risk_weight": 1.0,
            }
        ],
        "decision": {
            "action": "reweight",
            "status": "refused",
            "reasons": ["virtual_book_high_water_history_missing"],
            "health": {
                "demand_reasons": ["health_inputs_unknown"],
                "effective_bets": {
                    "status": "unknown",
                    "value": None,
                    "reason": "health_window_missing_or_invalid",
                },
            },
        },
    }
    telemetry_doc = {
        "summaries": [
            {
                "runtime_id": "rt-persona-paper-06d4775a9b6a8f63b311",
                "tenant_id": TENANT,
                "deployment_stage": "paper",
                "persona_capital_binding_id": _QINGHE_BINDING_ID,
                "member_virtual_books": [
                    {
                        "member_id": _QINGHE_MEMBER_ARTIFACT_ID,
                        "artifact_id": _QINGHE_MEMBER_ARTIFACT_ID,
                        "observation_count": 4,
                        "total_return": 0.012,
                        "max_drawdown": -0.004,
                        "as_of": "2026-11-30T09:00:00+08:00",
                    }
                ],
            }
        ]
    }
    search_doc = {
        "retrieval_mode": "hybrid",
        "results": [
            {
                "result_id": "res-1",
                "relevance_score": 0.5,
                "citations": ["Deployed E2E Taiwan equity mean-reversion hypothesis"],
                "evidence_bundle_id": "evbundle-ingest-33375b32af27-cd936292e16f",
                "matched_items": [
                    {
                        "object_id": "ko-evi-04275e27f59d0886-15f6d52a7ec6",
                        "excerpt": "Controlled research evidence excerpt 1",
                    }
                ],
            },
            {
                "result_id": "res-2",
                "relevance_score": 0.49,
                "citations": ["Deployed E2E Taiwan equity mean-reversion hypothesis"],
                "evidence_bundle_id": "evbundle-ingest-3301673d8257-4eda66b3e981",
                "matched_items": [
                    {
                        "object_id": "ko-evi-7cc5f89d925599f2-8a53b61dd533",
                        "excerpt": "Controlled research evidence excerpt 2",
                    }
                ],
            },
            {
                "result_id": "res-3",
                "relevance_score": 0.48,
                "citations": ["Deployed E2E Taiwan equity mean-reversion hypothesis"],
                "evidence_bundle_id": "evbundle-ingest-f098cf134f2f-621abc7c6e63",
                "matched_items": [
                    {
                        "object_id": "ko-evi-1217cd1c8ccc7274-94a73ebc0814",
                        "excerpt": "Controlled research evidence excerpt 3",
                    }
                ],
            },
        ],
    }

    def _stub_http_json(endpoint: Any, path: str, **kwargs: Any) -> Any:
        method = str(kwargs.get("method") or "GET")
        calls.append((method, path))
        if path == f"/api/registry/entries/{_QINGHE_MEMBER_ARTIFACT_ID}":
            return registry_entry
        if path.startswith("/api/registry/entries/"):
            raise cf.OwnerUnavailable(f"http_404:Registry entry not found: {path.rsplit('/', 1)[-1]}")
        if path == f"/api/personas/{_QINGHE_PERSONA_ID}/strategy-pool":
            return pool_doc
        if path == f"/api/personas/{_QINGHE_PERSONA_ID}/strategy-pool/versions":
            return {"versions": [pool_doc], "refusals": []}
        if path.startswith("/api/registry/strategies/") and path.endswith("/entries"):
            return []
        if path == "/api/telemetry/runtime-summaries":
            return telemetry_doc
        if path == "/api/memory/retrieve":
            params = dict(kwargs.get("params") or [])
            if return_pmem_in_lessons and params.get("scope") == "persona":
                return {
                    "retrieval_mode": "hybrid",
                    "hits": [
                        {
                            "type": "persona",
                            "relevance_score": 0.88,
                            "entry": {
                                "memory_id": "pmem-4ff56598-64ee-5ef4-91af-356b70f5d189",
                                "persona_id": _QINGHE_PERSONA_ID,
                                "relevance_scope": "persona_and_committee",
                                "content": {"summary": "Committee lesson from prior cycle"},
                            },
                        }
                    ],
                }
            return {"retrieval_mode": "hybrid", "hits": []}
        if path == "/api/search/v2/query":
            return search_doc
        raise cf.OwnerUnavailable(f"http_404:{path}")

    monkeypatch.setattr(cf, "http_json", _stub_http_json)
    return calls


@pytest.mark.parametrize("return_pmem_in_lessons", [False, True])
def test_operator_convene_route_resolves_recorded_mtg4aa1_evidence_refs_without_404_registry_items(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    return_pmem_in_lessons: bool,
) -> None:
    calls = _install_qinghe_owner_stub(monkeypatch, return_pmem_in_lessons=return_pmem_in_lessons)

    resp = client.post(
        "/api/consult/meetings",
        json={
            "meeting_type": "MT-2",
            "topic": (
                f"Optimisation review for {_QINGHE_PERSONA_ID}: lessons:4 "
                "(operator re-run after #8096 re-ask fix; prior mtg-4aa14e1dff8715bf dead-lettered)"
            ),
            "convened_by": {"kind": "operator", "id": "pantheon-dev-admin-test"},
            "participants": [_QINGHE_PERSONA_ID, "persona-risk-officer"],
            "evidence_refs": list(_MTG_4AA1_RECORDED_EVIDENCE_REFS),
            "iso_week": "2026-W49",
        },
        headers=_headers(f"idem-op-qinghe-{int(return_pmem_in_lessons)}"),
    )
    assert resp.status_code == 202, resp.text
    meeting_id = resp.json()["meeting_id"]

    detail_resp = client.get(f"/api/consult/meetings/{meeting_id}", headers=_headers())
    assert detail_resp.status_code == 200, detail_resp.text
    detail = detail_resp.json()
    case_items = detail["case_file_items"]
    by_id = {item["item_id"]: item for item in case_items}

    # Strategy pool, member registry entry, member virtual book, and search excerpts are all composed
    assert f"facts:strategy_pool:{_QINGHE_PERSONA_ID}@11" in by_id
    assert by_id[f"facts:strategy_pool:{_QINGHE_PERSONA_ID}@11"]["kind"] == "strategy_pool"

    reg_key = f"facts:registry_entry:{_QINGHE_MEMBER_ARTIFACT_ID}"
    assert reg_key in by_id
    assert by_id[reg_key]["kind"] == "registry_entry"
    assert by_id[reg_key].get("status") != "unavailable"
    assert "close_to_close_momentum" in by_id[reg_key]["excerpt"]

    vbook_key = f"facts:member_virtual_book:{_QINGHE_MEMBER_ARTIFACT_ID}"
    assert vbook_key in by_id
    assert by_id[vbook_key]["kind"] == "member_virtual_book"
    assert by_id[vbook_key]["subject_fields"]["observation_count"] == 4

    for search_id in (
        "evidence:search_excerpt:ko-evi-04275e27f59d0886-15f6d52a7ec6",
        "evidence:search_excerpt:ko-evi-7cc5f89d925599f2-8a53b61dd533",
        "evidence:search_excerpt:ko-evi-1217cd1c8ccc7274-94a73ebc0814",
    ):
        assert search_id in by_id
        assert by_id[search_id]["kind"] == "search_excerpt"

    # None of the 7 refs is stored as a facts:registry_entry item with http_404 or broken mtg-b6da shape
    for item in case_items:
        assert not (item.get("kind") == "registry_entry" and item.get("status") == "unavailable"), item
        assert "http_404" not in str(item.get("unavailable_reason") or ""), item
    for broken_id in _MTG_B6DA_RECORDED_BROKEN_ITEM_IDS:
        assert broken_id not in by_id

    # Each cited ref stays as a citation on its case-file item and remains listed on the meeting record
    for ref in _MTG_4AA1_RECORDED_EVIDENCE_REFS:
        matching_items = [
            it
            for it in case_items
            if ref in (it.get("cited_refs") or []) and ref in (it.get("citations") or [])
        ]
        assert matching_items, f"missing citation for {ref} in {case_items}"
        assert ref in detail["evidence_refs"]

    # Owner reads stayed strictly within existing case-file budgets (only 1 real Registry entry read, 0 404 reads)
    reg_entry_calls = [p for _m, p in calls if p.startswith("/api/registry/entries/")]
    assert reg_entry_calls == [f"/api/registry/entries/{_QINGHE_MEMBER_ARTIFACT_ID}"]
    assert len([p for _m, p in calls if p.endswith("/strategy-pool")]) == 1
    assert len([p for _m, p in calls if p == "/api/telemetry/runtime-summaries"]) == 1
    assert len([p for _m, p in calls if p == "/api/search/v2/query"]) == 1


def test_operator_convene_route_refuses_unrecognised_and_mtg_b6da_corrupted_refs_without_spending_budget(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_qinghe_owner_stub(monkeypatch, return_pmem_in_lessons=False)

    # Seed 2 meetings in 2026-W49 so 1 weekly slot remains (limit=3)
    for idx in range(2):
        consultation_main.store.put_meeting(
            {
                "meeting_id": f"mtg-seed-w49-{idx}",
                "tenant_id": TENANT,
                "iso_week": "2026-W49",
                "status": "closed",
                "participants": [{"persona_id": _QINGHE_PERSONA_ID}],
            }
        )
    before_meetings = copy.deepcopy(consultation_main.store.list_meetings())
    before_refusals = copy.deepcopy(consultation_main.store.list_meeting_refusals())

    # 1. Mix of recognised case-file ref and two unresolvable/unrecognised refs -> 422 naming each bad ref
    bad_resp = client.post(
        "/api/consult/meetings",
        json={
            "meeting_type": "MT-2",
            "topic": f"Optimisation review for {_QINGHE_PERSONA_ID}: lessons:4",
            "convened_by": {"kind": "operator", "id": "pantheon-dev-admin-test"},
            "participants": [_QINGHE_PERSONA_ID, "persona-risk-officer"],
            "evidence_refs": [
                f"facts:strategy_pool:{_QINGHE_PERSONA_ID}@11",
                "unresolvable-registry-id-alpha",
                "bogus:unknown_group:item-99",
            ],
            "iso_week": "2026-W49",
        },
        headers=_headers("idem-op-bad-refs"),
    )
    assert bad_resp.status_code == 422, bad_resp.text
    bad_body = bad_resp.json()
    assert bad_body["reason"].startswith("unresolved_evidence_refs:")
    assert "unresolvable-registry-id-alpha" in bad_body["reason"]
    assert "bogus:unknown_group:item-99" in bad_body["reason"]
    assert "unresolvable-registry-id-alpha" in bad_body["message"]
    assert "bogus:unknown_group:item-99" in bad_body["message"]
    assert f"facts:strategy_pool:{_QINGHE_PERSONA_ID}@11" not in bad_body["reason"]
    assert bad_body["meeting_id"] is None
    assert consultation_main.store.list_meetings() == before_meetings
    assert consultation_main.store.list_meeting_refusals() == before_refusals

    # 2. The 7 corrupted double-wrapped mtg-b6daec0bc86b1651 case_file_items IDs are also refused with 422
    corrupted_resp = client.post(
        "/api/consult/meetings",
        json={
            "meeting_type": "MT-2",
            "topic": f"Optimisation review for {_QINGHE_PERSONA_ID}: lessons:4",
            "convened_by": {"kind": "operator", "id": "pantheon-dev-admin-test"},
            "participants": [_QINGHE_PERSONA_ID, "persona-risk-officer"],
            "evidence_refs": list(_MTG_B6DA_RECORDED_BROKEN_ITEM_IDS),
            "iso_week": "2026-W49",
        },
        headers=_headers("idem-op-corrupted-b6da"),
    )
    assert corrupted_resp.status_code == 422, corrupted_resp.text
    corrupted_body = corrupted_resp.json()
    assert corrupted_body["reason"].startswith("unresolved_evidence_refs:")
    for broken_id in _MTG_B6DA_RECORDED_BROKEN_ITEM_IDS:
        assert broken_id in corrupted_body["reason"]
        assert broken_id in corrupted_body["message"]
    assert corrupted_body["meeting_id"] is None
    assert consultation_main.store.list_meetings() == before_meetings

    # 3. Weekly budget is unchanged: the 3rd valid meeting in 2026-W49 still succeeds
    ok_resp = client.post(
        "/api/consult/meetings",
        json={
            "meeting_type": "MT-2",
            "topic": f"Optimisation review for {_QINGHE_PERSONA_ID}: lessons:4",
            "convened_by": {"kind": "operator", "id": "pantheon-dev-admin-test"},
            "participants": [_QINGHE_PERSONA_ID, "persona-risk-officer"],
            "evidence_refs": list(_MTG_4AA1_RECORDED_EVIDENCE_REFS),
            "iso_week": "2026-W49",
        },
        headers=_headers("idem-op-valid-3rd-slot"),
    )
    assert ok_resp.status_code == 202, ok_resp.text
    assert ok_resp.json()["status"] == "convened"


def test_cycle_empty_evidence_refs_and_operator_bare_registry_id_compose_normally_via_route(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_qinghe_owner_stub(monkeypatch, return_pmem_in_lessons=False)

    # 1. Cycle meeting with empty evidence_refs=[]
    cycle_resp = client.post(
        "/api/consult/meetings",
        json={
            "meeting_type": "MT-2",
            "topic": f"Optimisation review for {_QINGHE_PERSONA_ID}: lessons:5",
            "convened_by": {"kind": "persona", "id": _QINGHE_PERSONA_ID},
            "subject_ref": f"persona:{_QINGHE_PERSONA_ID}",
            "participants": [_QINGHE_PERSONA_ID, "persona-risk-officer"],
            "evidence_refs": [],
            "iso_week": "2026-W50",
        },
        headers=_headers("idem-cycle-empty-refs"),
    )
    assert cycle_resp.status_code == 202, cycle_resp.text
    cycle_detail = client.get(f"/api/consult/meetings/{cycle_resp.json()['meeting_id']}", headers=_headers()).json()
    cycle_kinds = {it["kind"] for it in cycle_detail["case_file_items"]}
    assert {"strategy_pool", "registry_entry", "member_virtual_book", "search_excerpt"} <= cycle_kinds
    assert all("cited_refs" not in it for it in cycle_detail["case_file_items"])

    # 2. Operator meeting with bare Registry artifact id
    bare_resp = client.post(
        "/api/consult/meetings",
        json={
            "meeting_type": "MT-1",
            "topic": f"Pool evolution review for {_QINGHE_PERSONA_ID} (2026-W50)",
            "convened_by": {"kind": "operator", "id": "pantheon-dev-admin-test"},
            "subject_ref": f"persona:{_QINGHE_PERSONA_ID}",
            "participants": [_QINGHE_PERSONA_ID, "persona-risk-officer"],
            "evidence_refs": [_QINGHE_MEMBER_ARTIFACT_ID],
            "iso_week": "2026-W50",
        },
        headers=_headers("idem-op-bare-registry"),
    )
    assert bare_resp.status_code == 202, bare_resp.text
    bare_detail = client.get(f"/api/consult/meetings/{bare_resp.json()['meeting_id']}", headers=_headers()).json()
    bare_by_id = {it["item_id"]: it for it in bare_detail["case_file_items"]}
    reg_item = bare_by_id[f"facts:registry_entry:{_QINGHE_MEMBER_ARTIFACT_ID}"]
    assert reg_item.get("status") != "unavailable"
    assert _QINGHE_MEMBER_ARTIFACT_ID in (reg_item.get("cited_refs") or [])
    assert _QINGHE_MEMBER_ARTIFACT_ID in (reg_item.get("citations") or [])
    assert _QINGHE_MEMBER_ARTIFACT_ID in bare_detail["evidence_refs"]
    assert f"facts:strategy_pool:{_QINGHE_PERSONA_ID}@11" in bare_by_id
    assert f"facts:member_virtual_book:{_QINGHE_MEMBER_ARTIFACT_ID}" in bare_by_id


def test_other_tenant_sync_freeze_changes_nothing(client: TestClient) -> None:
    record = {"meeting_id": "mtg-victim", "tenant_id": TENANT, "meeting_type": "MT-1", "status": "running",
              "chair_persona_id": "chair", "new_evidence": []}
    consultation_main.store.put_meeting(copy.deepcopy(record))
    for body in ({"freeze_evidence": True}, {"meeting": {"tenant_id": "other", "status": "closed"}},
                 {"freeze_evidence": True, "meeting": {"status": "closed"}}):
        resp = client.post("/api/consult/meetings/mtg-victim/sync", json=body,
                           headers=_headers(tenant="other-tenant"))
        assert resp.status_code in (403, 404), resp.text
    assert consultation_main.store.get_meeting("mtg-victim") == record


# --- CONSULT-ORIGINAL-CHAIR-REVIEW-READBACK-20261204 ---

_CHENGCHUAN_PERSONA = "persona-6507750312870d03a241"
_CHENGCHUAN_ORIGIN_MTG = "mtg-9857b34f04dac356"
_CHENGCHUAN_REVIEW_MTG = "mtg-59471efd53feb455"
_CHENGCHUAN_TICKET = "rt-action-2062525f1f69efb40a3dee02571203bc"
_CHENGCHUAN_FOLLOWUP = "rt-action-2bebc64659c5aa1913b5e06bea047e92"
_CHENGCHUAN_MT2_TICKET = "rt-action-ac71eba28b4007b1941a4c4adceab910"
_OTHER_ORIG_TICKET = "rt-action-c8c0934c075a98f5d94f4bf7f44faacd"
_QINGHE_TICKET = "rt-action-978778a2e816de5292558b64c31fb79e"
_HENGYUE_TICKET = "rt-action-16f4b51de06f6629684a6ab4402dbc5a"
_CHENGCHUAN_MT1_SERIES = {"meeting_type": "MT-1", "subject_ref": f"pool:{_CHENGCHUAN_PERSONA}"}
_CHENGCHUAN_MT2_SERIES = {"meeting_type": "MT-2", "subject_ref": f"persona:{_CHENGCHUAN_PERSONA}"}


def _seed_chengchuan_incident_meetings(store: ConsultationStore, *, tenant: str = TENANT) -> None:
    store.put_meeting(
        {
            "meeting_id": _CHENGCHUAN_ORIGIN_MTG,
            "tenant_id": tenant,
            "meeting_type": "MT-1",
            "meeting_series": dict(_CHENGCHUAN_MT1_SERIES),
            "status": "closed",
            "outcome": "actions_adopted",
            "chair_persona_id": _CHENGCHUAN_PERSONA,
            "convened_by": {"kind": "persona", "id": _CHENGCHUAN_PERSONA},
            "participants": [{"persona_id": _CHENGCHUAN_PERSONA, "role": "chair"}],
            "created_at": "2026-11-25T10:00:00Z",
            "closed_at": "2026-11-25T10:05:00Z",
            "prior_actions": [],
            "synthesis": {
                "outcome": "actions_adopted",
                "proposals": [],
                "actions": [
                    {
                        "action_id": _CHENGCHUAN_TICKET,
                        "ticket_id": _CHENGCHUAN_TICKET,
                        "source_action_id": "chair-1",
                        "assignee": _CHENGCHUAN_PERSONA,
                        "assignee_kind": "persona",
                        "deliverable": "research_note",
                        "acceptance_criterion": "Original criterion",
                        "state": "open",
                    }
                ],
                "action_reviews": [],
                "rejected_actions": [],
            },
        }
    )
    store.put_meeting(
        {
            "meeting_id": _CHENGCHUAN_REVIEW_MTG,
            "tenant_id": tenant,
            "meeting_type": "MT-1",
            "meeting_series": dict(_CHENGCHUAN_MT1_SERIES),
            "status": "closed",
            "outcome": "actions_adopted",
            "chair_persona_id": _CHENGCHUAN_PERSONA,
            "convened_by": {"kind": "persona", "id": _CHENGCHUAN_PERSONA},
            "participants": [{"persona_id": _CHENGCHUAN_PERSONA, "role": "chair"}],
            "created_at": "2026-12-03T10:00:00Z",
            "closed_at": "2026-12-03T10:08:00Z",
            "prior_actions": [
                {
                    "action_id": _CHENGCHUAN_TICKET,
                    "ticket_id": _CHENGCHUAN_TICKET,
                    "meeting_id": _CHENGCHUAN_ORIGIN_MTG,
                    "state": "submitted",
                    "revision": 1,
                    "owner": _CHENGCHUAN_PERSONA,
                    "assignee_kind": "persona",
                    "deliverable": "research_note",
                    "acceptance_criterion": "Original criterion",
                }
            ],
            "synthesis": {
                "outcome": "actions_adopted",
                "proposals": [],
                "actions": [
                    {
                        "action_id": _CHENGCHUAN_FOLLOWUP,
                        "ticket_id": _CHENGCHUAN_FOLLOWUP,
                        "source_action_id": "chair-followup",
                        "assignee": _CHENGCHUAN_PERSONA,
                        "assignee_kind": "persona",
                        "deliverable": "research_note",
                        "acceptance_criterion": "Follow-up criterion",
                        "state": "open",
                    }
                ],
                "action_reviews": [],
                "rejected_actions": [
                    {
                        "action_id": _CHENGCHUAN_TICKET,
                        "reason": "invalid_review_criterion_or_evidence",
                        "detail": "criterion_changed",
                    }
                ],
                "dissent_memo_id": "mem-5947-dissent",
            },
        }
    )
    # Historical unsubmitted open rev 0 rejection (mtg-c7bc36c4e4522551): must never match submitted rev 1.
    store.put_meeting(
        {
            "meeting_id": "mtg-c7bc36c4e4522551",
            "tenant_id": tenant,
            "meeting_type": "MT-2",
            "meeting_series": dict(_CHENGCHUAN_MT2_SERIES),
            "status": "closed",
            "outcome": "REVIEW",
            "chair_persona_id": _CHENGCHUAN_PERSONA,
            "created_at": "2026-11-30T10:14:00Z",
            "closed_at": "2026-11-30T10:16:00Z",
            "prior_actions": [
                {
                    "action_id": _CHENGCHUAN_MT2_TICKET,
                    "ticket_id": _CHENGCHUAN_MT2_TICKET,
                    "meeting_id": "mtg-e585f6a827ede4d4",
                    "state": "open",
                    "revision": 0,
                }
            ],
            "synthesis": {
                "outcome": "REVIEW",
                "proposals": [],
                "actions": [],
                "action_reviews": [],
                "rejected_actions": [
                    {
                        "action_id": _CHENGCHUAN_MT2_TICKET,
                        "reason": "invalid_review_criterion_or_evidence",
                    }
                ],
            },
        }
    )
    # Index-only rejected proposal meeting (mtg-b6daec0bc86b1651): must never produce a review failure.
    store.put_meeting(
        {
            "meeting_id": "mtg-b6daec0bc86b1651",
            "tenant_id": tenant,
            "meeting_type": "MT-2",
            "meeting_series": {"meeting_type": "MT-2", "subject_ref": "persona:persona-2448c7053e33ea48da47"},
            "status": "closed",
            "outcome": "completed_no_proposal",
            "chair_persona_id": "persona-2448c7053e33ea48da47",
            "created_at": "2026-12-01T07:00:00Z",
            "closed_at": "2026-12-01T07:10:00Z",
            "prior_actions": [],
            "synthesis": {
                "outcome": "completed_no_proposal",
                "proposals": [],
                "actions": [],
                "action_reviews": [],
                "rejected_actions": [{"index": 0, "reason": "stable_series_unavailable"}],
            },
        }
    )
    # Hengyue recovered meeting (mtg-10c3352ec89c3bfd): kept historical rejected_actions + effective action_reviews.
    store.put_meeting(
        {
            "meeting_id": "mtg-10c3352ec89c3bfd",
            "tenant_id": tenant,
            "meeting_type": "MT-1",
            "meeting_series": {"meeting_type": "MT-1", "subject_ref": "pool:persona-ee7112a829d38b9135ac"},
            "status": "closed",
            "outcome": "completed_no_proposal",
            "chair_persona_id": "persona-ee7112a829d38b9135ac",
            "created_at": "2026-12-01T10:00:00Z",
            "closed_at": "2026-12-01T10:18:00Z",
            "prior_actions": [
                {
                    "action_id": _HENGYUE_TICKET,
                    "ticket_id": _HENGYUE_TICKET,
                    "meeting_id": "mtg-34ee6bcfe9cf8d22",
                    "state": "submitted",
                    "revision": 3,
                }
            ],
            "synthesis": {
                "outcome": "completed_no_proposal",
                "proposals": [],
                "actions": [],
                "action_reviews": [
                    {
                        "action_id": _HENGYUE_TICKET,
                        "decision": "accept",
                        "reason": "Meets original criterion",
                        "submitted_revision": 3,
                    }
                ],
                "rejected_actions": [
                    {
                        "action_id": _HENGYUE_TICKET,
                        "reason": "invalid_review_criterion_or_evidence",
                    }
                ],
            },
        }
    )


def test_failed_chair_review_lookup_and_meeting_detail_readback_real_shape(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from services.consultation import meeting_outputs
    from services.consultation.store import PostgresConsultationStore

    _seed_chengchuan_incident_meetings(consultation_main.store, tenant=TENANT)

    live_state: dict[str, dict[str, Any]] = {
        _CHENGCHUAN_TICKET: {
            "status": "ok",
            "ticket": {
                "action_id": _CHENGCHUAN_TICKET,
                "ticket_id": _CHENGCHUAN_TICKET,
                "meeting_id": _CHENGCHUAN_ORIGIN_MTG,
                "state": "submitted",
                "revision": 1,
                "review_decision": None,
            },
        },
        _CHENGCHUAN_FOLLOWUP: {
            "status": "ok",
            "ticket": {
                "action_id": _CHENGCHUAN_FOLLOWUP,
                "ticket_id": _CHENGCHUAN_FOLLOWUP,
                "meeting_id": _CHENGCHUAN_REVIEW_MTG,
                "state": "submitted",
                "revision": 1,
                "review_decision": None,
            },
        },
    }
    monkeypatch.setattr(
        meeting_outputs,
        "read_action_status",
        lambda tenant, tid, **kw: copy.deepcopy(
            live_state.get(tid, {"status": "unavailable", "reason": "not_seeded"})
        ),
    )

    expected_ref = {
        "action_id": _CHENGCHUAN_TICKET,
        "origin_meeting_id": _CHENGCHUAN_ORIGIN_MTG,
        "reviewing_meeting_id": _CHENGCHUAN_REVIEW_MTG,
        "reviewing_meeting_href": (
            f"/management/meetings/{_CHENGCHUAN_REVIEW_MTG}?action={_CHENGCHUAN_TICKET}"
        ),
        "submitted_revision": 1,
        "reason": "invalid_review_criterion_or_evidence",
        "detail": "criterion_changed",
        "reviewed_at": "2026-12-03T10:08:00Z",
    }

    # 1. Batch lookup matches only the exact submitted revision of Chengchuan's original ticket.
    lookup_resp = client.post(
        "/api/consult/meetings/action-review-failures/lookup",
        json={
            "items": [
                {
                    "action_id": _CHENGCHUAN_TICKET,
                    "origin_meeting_id": _CHENGCHUAN_ORIGIN_MTG,
                    **_CHENGCHUAN_MT1_SERIES,
                    "submitted_revision": 1,
                },
                {
                    "action_id": _CHENGCHUAN_TICKET,
                    "origin_meeting_id": _CHENGCHUAN_ORIGIN_MTG,
                    **_CHENGCHUAN_MT1_SERIES,
                    "submitted_revision": 2,
                },
                {
                    "action_id": _CHENGCHUAN_FOLLOWUP,
                    "origin_meeting_id": _CHENGCHUAN_REVIEW_MTG,
                    **_CHENGCHUAN_MT1_SERIES,
                    "submitted_revision": 1,
                },
                {
                    "action_id": _CHENGCHUAN_MT2_TICKET,
                    "origin_meeting_id": "mtg-e585f6a827ede4d4",
                    **_CHENGCHUAN_MT2_SERIES,
                    "submitted_revision": 1,
                },
                {
                    "action_id": _HENGYUE_TICKET,
                    "origin_meeting_id": "mtg-34ee6bcfe9cf8d22",
                    "meeting_type": "MT-1",
                    "subject_ref": "pool:persona-ee7112a829d38b9135ac",
                    "submitted_revision": 3,
                },
            ]
        },
        headers=_headers(),
    )
    assert lookup_resp.status_code == 200, lookup_resp.text
    assert lookup_resp.json() == {"status": "ok", "checked_count": 5, "items": [expected_ref]}

    # Foreign tenant receives zero matches for the exact same key.
    other_tenant_resp = client.post(
        "/api/consult/meetings/action-review-failures/lookup",
        json={
            "items": [
                {
                    "action_id": _CHENGCHUAN_TICKET,
                    "origin_meeting_id": _CHENGCHUAN_ORIGIN_MTG,
                    **_CHENGCHUAN_MT1_SERIES,
                    "submitted_revision": 1,
                }
            ]
        },
        headers=_headers(tenant="other-tenant"),
    )
    assert other_tenant_resp.status_code == 200
    assert other_tenant_resp.json() == {"status": "ok", "checked_count": 1, "items": []}

    # 2. Original issuing meeting and reviewing meeting both expose the exact same reference.
    origin_detail = client.get(f"/api/consult/meetings/{_CHENGCHUAN_ORIGIN_MTG}", headers=_headers())
    assert origin_detail.status_code == 200, origin_detail.text
    origin_body = origin_detail.json()
    assert origin_body["actions"][0]["last_failed_chair_review"] == expected_ref
    assert origin_body["synthesis"]["actions"][0]["last_failed_chair_review"] == expected_ref
    assert origin_body["prior_action_review_failures"] == []

    review_detail = client.get(f"/api/consult/meetings/{_CHENGCHUAN_REVIEW_MTG}", headers=_headers())
    assert review_detail.status_code == 200, review_detail.text
    review_body = review_detail.json()
    assert review_body["prior_actions"][0]["last_failed_chair_review"] == expected_ref
    assert "last_failed_chair_review" not in review_body["actions"][0]
    assert review_body["prior_action_review_failures"] == [expected_ref]

    # Index-only rejection meeting has 0 review failures while keeping its rejected_actions entry.
    b6da_body = client.get("/api/consult/meetings/mtg-b6daec0bc86b1651", headers=_headers()).json()
    assert b6da_body["prior_action_review_failures"] == []
    assert len(b6da_body["synthesis"]["rejected_actions"]) == 1

    # 3. Older failure followed by new submitted revision (rev 2) or recorded decision -> omitted.
    live_state[_CHENGCHUAN_TICKET]["ticket"]["revision"] = 2
    assert "last_failed_chair_review" not in client.get(
        f"/api/consult/meetings/{_CHENGCHUAN_ORIGIN_MTG}", headers=_headers()
    ).json()["actions"][0]
    assert "last_failed_chair_review" not in client.get(
        f"/api/consult/meetings/{_CHENGCHUAN_REVIEW_MTG}", headers=_headers()
    ).json()["prior_actions"][0]

    live_state[_CHENGCHUAN_TICKET]["ticket"].update(
        state="accepted", revision=2, review_decision={"decision": "accept", "submission_revision": 1}
    )
    assert "last_failed_chair_review" not in client.get(
        f"/api/consult/meetings/{_CHENGCHUAN_ORIGIN_MTG}", headers=_headers()
    ).json()["actions"][0]

    # 4. Research outage on live_owner_status leaves meeting detail 200 and usable without guessing.
    live_state[_CHENGCHUAN_TICKET] = {"status": "unavailable", "reason": "research_owner_unavailable"}
    outage_body = client.get(f"/api/consult/meetings/{_CHENGCHUAN_ORIGIN_MTG}", headers=_headers()).json()
    assert outage_body["actions"][0]["ticket_id"] == _CHENGCHUAN_TICKET
    assert "last_failed_chair_review" not in outage_body["actions"][0]

    # 5. JSONL replay and Postgres reload rebuild the exact same in-memory projection.
    replayed_jsonl = ConsultationStore(str(tmp_path / "domain"))
    assert replayed_jsonl.get_latest_failed_chair_review(
        tenant_id=TENANT,
        action_id=_CHENGCHUAN_TICKET,
        origin_meeting_id=_CHENGCHUAN_ORIGIN_MTG,
        submitted_revision=1,
        **_CHENGCHUAN_MT1_SERIES,
    ) == expected_ref

    raw_events = [
        (json.loads(line),)
        for line in (tmp_path / "domain" / "consult_lifecycle_events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    class _FakePgConn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, _sql, _params=None):
            return self

        def fetchall(self):
            return raw_events

    monkeypatch.setattr(PostgresConsultationStore, "_connect", lambda self: _FakePgConn())
    pg_store = PostgresConsultationStore("postgresql://fake/test", bootstrap=False)
    assert pg_store.get_latest_failed_chair_review(
        tenant_id=TENANT,
        action_id=_CHENGCHUAN_TICKET,
        origin_meeting_id=_CHENGCHUAN_ORIGIN_MTG,
        submitted_revision=1,
        **_CHENGCHUAN_MT1_SERIES,
    ) == expected_ref


def test_failed_chair_review_projection_updates_recovery_ambiguity_and_bounds(
    client: TestClient,
) -> None:
    _seed_chengchuan_incident_meetings(consultation_main.store, tenant=TENANT)
    store = consultation_main.store
    key_kwargs = {
        "tenant_id": TENANT,
        "action_id": _CHENGCHUAN_TICKET,
        "origin_meeting_id": _CHENGCHUAN_ORIGIN_MTG,
        "submitted_revision": 1,
        **_CHENGCHUAN_MT1_SERIES,
    }

    # Newer failed attempt in the same series replaces the older one as latest.
    later = copy.deepcopy(store.get_meeting(_CHENGCHUAN_REVIEW_MTG))
    assert later is not None
    later.update(
        meeting_id="mtg-later-attempt",
        created_at="2026-12-04T10:00:00Z",
        closed_at="2026-12-04T10:09:00Z",
    )
    later["synthesis"]["rejected_actions"] = [
        {
            "action_id": _CHENGCHUAN_TICKET,
            "reason": "invalid_review_criterion_or_evidence",
            "detail": "incomplete_evidence_set",
        }
    ]
    store.put_meeting(later)
    assert store.get_latest_failed_chair_review(**key_kwargs)["reviewing_meeting_id"] == "mtg-later-attempt"

    # Updating the older meeting (e.g. adding operator_review) must NOT overtake the newer meeting.
    older = copy.deepcopy(store.get_meeting(_CHENGCHUAN_REVIEW_MTG))
    assert older is not None
    older["operator_review"] = {
        "status": "reviewed",
        "reviewed_by": "op-1",
        "note": "Checked historical refusal",
        "reviewed_at": "2026-12-04T11:00:00Z",
    }
    store.put_meeting(older)
    assert store.get_latest_failed_chair_review(**key_kwargs)["reviewing_meeting_id"] == "mtg-later-attempt"

    # Recovering the newer meeting (adding effective action_reviews) supersedes the failed attempt.
    recovered = copy.deepcopy(later)
    recovered["synthesis"]["action_reviews"] = [
        {
            "action_id": _CHENGCHUAN_TICKET,
            "decision": "accept",
            "reason": "Recovered review",
            "submitted_revision": 1,
        }
    ]
    store.put_meeting(recovered)
    assert store.get_latest_failed_chair_review(**key_kwargs) is None

    # Ambiguous or malformed bindings never produce a failed-review reference.
    ambiguous_cases = [
        # Missing series
        {
            "meeting_id": "mtg-ambig-no-series",
            "tenant_id": TENANT,
            "status": "closed",
            "closed_at": "2026-12-04T12:00:00Z",
            "prior_actions": [
                {"action_id": "rt-ambig-1", "meeting_id": "mtg-orig-a", "state": "submitted", "revision": 1}
            ],
            "synthesis": {
                "rejected_actions": [
                    {"action_id": "rt-ambig-1", "reason": "invalid_review_criterion_or_evidence", "detail": "criterion_changed"}
                ]
            },
        },
        # Duplicate prior_actions for the same action_id
        {
            "meeting_id": "mtg-ambig-dup-pa",
            "tenant_id": TENANT,
            "status": "closed",
            "meeting_series": dict(_CHENGCHUAN_MT1_SERIES),
            "closed_at": "2026-12-04T12:00:00Z",
            "prior_actions": [
                {"action_id": "rt-ambig-2", "meeting_id": "mtg-orig-a", "state": "submitted", "revision": 1},
                {"action_id": "rt-ambig-2", "meeting_id": "mtg-orig-b", "state": "submitted", "revision": 1},
            ],
            "synthesis": {
                "rejected_actions": [
                    {"action_id": "rt-ambig-2", "reason": "invalid_review_criterion_or_evidence", "detail": "criterion_changed"}
                ]
            },
        },
        # Conflicting rejection details for same action_id in one meeting
        {
            "meeting_id": "mtg-ambig-conflict-detail",
            "tenant_id": TENANT,
            "status": "closed",
            "meeting_series": dict(_CHENGCHUAN_MT1_SERIES),
            "closed_at": "2026-12-04T12:00:00Z",
            "prior_actions": [
                {"action_id": "rt-ambig-3", "meeting_id": "mtg-orig-a", "state": "submitted", "revision": 1}
            ],
            "synthesis": {
                "rejected_actions": [
                    {"action_id": "rt-ambig-3", "reason": "invalid_review_criterion_or_evidence", "detail": "criterion_changed"},
                    {"action_id": "rt-ambig-3", "reason": "invalid_review_criterion_or_evidence", "detail": "evidence_not_verified"},
                ]
            },
        },
        # Non-integer revision
        {
            "meeting_id": "mtg-ambig-bool-rev",
            "tenant_id": TENANT,
            "status": "closed",
            "meeting_series": dict(_CHENGCHUAN_MT1_SERIES),
            "closed_at": "2026-12-04T12:00:00Z",
            "prior_actions": [
                {"action_id": "rt-ambig-4", "meeting_id": "mtg-orig-a", "state": "submitted", "revision": True}
            ],
            "synthesis": {
                "rejected_actions": [
                    {"action_id": "rt-ambig-4", "reason": "invalid_review_criterion_or_evidence", "detail": "criterion_changed"}
                ]
            },
        },
    ]
    for rec in ambiguous_cases:
        store.put_meeting(rec)
    for aid in ("rt-ambig-1", "rt-ambig-2", "rt-ambig-3", "rt-ambig-4"):
        assert store.get_latest_failed_chair_review(
            tenant_id=TENANT,
            action_id=aid,
            origin_meeting_id="mtg-orig-a",
            submitted_revision=1,
            **_CHENGCHUAN_MT1_SERIES,
        ) is None

    # Lookup route rejects non-integer revision and oversized batches (>200).
    bad_rev = client.post(
        "/api/consult/meetings/action-review-failures/lookup",
        json={
            "items": [
                {
                    "action_id": _CHENGCHUAN_TICKET,
                    "origin_meeting_id": _CHENGCHUAN_ORIGIN_MTG,
                    **_CHENGCHUAN_MT1_SERIES,
                    "submitted_revision": True,
                }
            ]
        },
        headers=_headers(),
    )
    assert bad_rev.status_code == 422

    too_many = client.post(
        "/api/consult/meetings/action-review-failures/lookup",
        json={
            "items": [
                {
                    "action_id": f"rt-action-{i}",
                    "origin_meeting_id": _CHENGCHUAN_ORIGIN_MTG,
                    **_CHENGCHUAN_MT1_SERIES,
                    "submitted_revision": 1,
                }
                for i in range(201)
            ]
        },
        headers=_headers(),
    )
    assert too_many.status_code == 422


def test_consultation_client_lookup_failed_chair_reviews_skips_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    from services.consultation.client import ConsultationServiceClient

    calls: list[tuple[str, str]] = []
    client_obj = ConsultationServiceClient(base_url="http://consult.test", tenant_id=TENANT)

    def _fake_request(method, path, payload=None, **kwargs):
        calls.append((method, path))
        return {"status": "ok", "checked_count": len(payload["items"]), "items": []}

    monkeypatch.setattr(client_obj, "_request_json", _fake_request)
    assert client_obj.lookup_failed_chair_reviews([]) == {"status": "ok", "checked_count": 0, "items": []}
    assert calls == []

    resp = client_obj.lookup_failed_chair_reviews(
        [
            {
                "action_id": _CHENGCHUAN_TICKET,
                "origin_meeting_id": _CHENGCHUAN_ORIGIN_MTG,
                **_CHENGCHUAN_MT1_SERIES,
                "submitted_revision": 1,
            }
        ]
    )
    assert resp == {"status": "ok", "checked_count": 1, "items": []}
    assert calls == [("POST", "/api/consult/meetings/action-review-failures/lookup")]


def test_store_get_meeting_failed_chair_reviews_preserves_history_after_subsequent_effective_decision(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import copy
    from services.consultation import main, meeting_outputs

    _seed_chengchuan_incident_meetings(main.store, tenant=TENANT)
    monkeypatch.setattr(
        meeting_outputs,
        "read_action_status",
        lambda tenant, tid, **kw: {
            "status": "ok",
            "ticket": {
                "ticket_id": tid,
                "action_id": tid,
                "meeting_id": _CHENGCHUAN_ORIGIN_MTG if tid == _CHENGCHUAN_TICKET else _CHENGCHUAN_REVIEW_MTG,
                "state": "submitted",
                "revision": 1,
                "review_decision": None,
            },
        },
    )

    own_before = main.store.get_meeting_failed_chair_reviews(
        tenant_id=TENANT,
        meeting_id=_CHENGCHUAN_REVIEW_MTG,
    )
    assert len(own_before) == 1
    assert own_before[0]["reviewing_meeting_id"] == _CHENGCHUAN_REVIEW_MTG
    assert main.store.get_meeting_failed_chair_reviews(
        tenant_id="other-tenant",
        meeting_id=_CHENGCHUAN_REVIEW_MTG,
    ) == []

    later = copy.deepcopy(main.store.get_meeting(_CHENGCHUAN_REVIEW_MTG))
    later.update(
        meeting_id="mtg-later-effective-accept",
        created_at="2026-12-04T10:00:00Z",
        closed_at="2026-12-04T10:08:00Z",
    )
    later["synthesis"].update(
        rejected_actions=[],
        actions=[],
        action_reviews=[
            {
                "action_id": _CHENGCHUAN_TICKET,
                "submitted_revision": 1,
                "decision": "accept",
                "reason": "Meets original criterion.",
            }
        ],
    )
    later["action_review_dispatches"] = [{"action_id": _CHENGCHUAN_TICKET, "state": "dispatch_pending"}]
    main.store.put_meeting(later)

    # Current active failure is cleared across store & detail, while historical record stays on the old meeting.
    assert main.store.get_latest_failed_chair_review(
        tenant_id=TENANT,
        action_id=_CHENGCHUAN_TICKET,
        origin_meeting_id=_CHENGCHUAN_ORIGIN_MTG,
        submitted_revision=1,
        **_CHENGCHUAN_MT1_SERIES,
    ) is None
    assert main.store.get_meeting_failed_chair_reviews(
        tenant_id=TENANT,
        meeting_id=_CHENGCHUAN_REVIEW_MTG,
    ) == own_before
    detail = client.get(f"/api/consult/meetings/{_CHENGCHUAN_REVIEW_MTG}", headers=_headers()).json()
    assert detail["prior_action_review_failures"] == own_before
    prior_row, = [a for a in detail["prior_actions"] if a["action_id"] == _CHENGCHUAN_TICKET]
    assert "last_failed_chair_review" not in prior_row


def test_meeting_routes_wait_state_filters_pagination_isolation_and_zero_external_reads(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.consultation import main, meeting_outputs

    def _forbid_action_read(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("list route must not perform per-row external Research reads")

    monkeypatch.setattr(meeting_outputs, "read_action_status", _forbid_action_read)

    def _make_wait(mid: str, created_at: str, *, tenant: str = TENANT, status: str = "waiting_for_evidence") -> dict[str, Any]:
        return {
            "meeting_id": mid,
            "meeting_type": "MT-1",
            "tenant_id": tenant,
            "topic": f"Wait route {mid}",
            "status": status,
            "chair_persona_id": "persona-alpha",
            "convened_by": {"kind": "persona", "id": "persona-alpha"},
            "participants": [{"persona_id": "persona-alpha", "role": "chair", "origin": "institutional"}],
            "round": 2,
            "rounds": [
                {"round": 1, "positions": [{"persona_id": "persona-alpha", "label": "A", "summary": "r1"}]},
                {"round": 2, "positions": [{"persona_id": "persona-alpha", "label": "A", "summary": "r2"}]},
            ],
            "created_at": created_at,
            "closed_at": created_at if status == "closed" else None,
            "wait_state": {
                "status": "waiting" if status == "waiting_for_evidence" else "resumed",
                "meeting_id": mid,
                "ticket_id": f"rt-{mid}",
                "assignee": "persona-beta",
                "question": f"Supply evidence for {mid}",
                "deadline_at": "2026-12-30T08:00:00Z",
                "completed_rounds": [1, 2],
                "resumed_once": status != "waiting_for_evidence",
                "calls_made": 4,
            },
        }

    main.store.put_meeting(_make_wait("mtg-w-live-1", "2026-12-29T01:00:00Z"))
    main.store.put_meeting(_make_wait("mtg-w-live-2", "2026-12-29T02:00:00Z"))
    main.store.put_meeting(_make_wait("mtg-w-dead", "2026-12-29T03:00:00Z"))
    main.store.put_meeting(_make_wait("mtg-w-closed", "2026-12-29T04:00:00Z", status="closed"))
    main.store.put_meeting(_make_wait("mtg-w-other", "2026-12-29T05:00:00Z", tenant="other-tenant"))

    main.workflow_state.ensure_request(tenant_id=TENANT, request_id="mtg-w-dead")
    for _ in range(3):
        claim = main.workflow_state.claim_next(tenant_id=TENANT, lease_owner="w1", lease_seconds=60)
        assert claim is not None
        main.workflow_state.block(claim, reason="boom", max_blocked_attempts=3, retry_after_seconds=0)

    # Filter waiting_for_evidence hides dead-lettered row and counts it accurately.
    r_p1 = client.get("/api/consult/meetings?status=waiting_for_evidence&limit=1", headers=_headers())
    assert r_p1.status_code == 200, r_p1.text
    p1 = r_p1.json()
    assert [it["meeting_id"] for it in p1["items"]] == ["mtg-w-live-1"]
    assert p1["next_cursor"] == "1"
    assert p1["summary"]["dead_letter_count"] == 1
    assert p1["items"][0]["wait_state"] == {
        "ticket_id": "rt-mtg-w-live-1",
        "assignee": "persona-beta",
        "question": "Supply evidence for mtg-w-live-1",
        "deadline_at": "2026-12-30T08:00:00Z",
    }

    r_p2 = client.get("/api/consult/meetings?status=waiting_for_evidence&limit=1&cursor=1", headers=_headers())
    assert r_p2.status_code == 200
    assert [it["meeting_id"] for it in r_p2.json()["items"]] == ["mtg-w-live-2"]
    assert r_p2.json()["next_cursor"] is None

    # include_failed=true and status=execution_failed never expose wait_state on dead row.
    r_inc = client.get("/api/consult/meetings?status=open&include_failed=true", headers=_headers())
    inc_by_id = {it["meeting_id"]: it for it in r_inc.json()["items"]}
    assert set(inc_by_id.keys()) == {"mtg-w-live-1", "mtg-w-live-2", "mtg-w-dead"}
    assert inc_by_id["mtg-w-dead"]["effective_status"] == "execution_failed"
    assert "wait_state" not in inc_by_id["mtg-w-dead"]

    r_fail = client.get("/api/consult/meetings?status=execution_failed", headers=_headers())
    assert [it["meeting_id"] for it in r_fail.json()["items"]] == ["mtg-w-dead"]
    assert "wait_state" not in r_fail.json()["items"][0]

    # Detail preserves internal execution wait_state for executor recovery.
    r_det = client.get("/api/consult/meetings/mtg-w-live-1", headers=_headers())
    assert r_det.status_code == 200
    det_ws = r_det.json()["wait_state"]
    assert det_ws["resumed_once"] is False and det_ws["completed_rounds"] == [1, 2] and det_ws["calls_made"] == 4

    # Cross-tenant isolation on list and detail.
    r_other_list = client.get("/api/consult/meetings?status=waiting_for_evidence", headers=_headers(tenant="other-tenant"))
    assert [it["meeting_id"] for it in r_other_list.json()["items"]] == ["mtg-w-other"]
    assert client.get("/api/consult/meetings/mtg-w-live-1", headers=_headers(tenant="other-tenant")).status_code == 404
