"""Unit and integration tests for memory and evaluation lesson governance."""

from __future__ import annotations

import uuid
from pathlib import Path
import pytest

from services.memory.persona_memory_store import PersonaMemoryStore
from services.persona.lesson_governance import (
    LessonGovernanceService,
    RiskReviewStore,
    TradeLessonCandidateError,
    TradeLessonCandidateStore,
    is_paper_only_eligible,
    is_sensitive_change,
    check_evaluation_gates,
    utc_now,
)


@pytest.fixture
def tmp_json_path(tmp_path: Path) -> Path:
    return tmp_path / "candidates.json"


@pytest.fixture
def candidate_store(tmp_json_path: Path) -> TradeLessonCandidateStore:
    return TradeLessonCandidateStore(path=tmp_json_path)


@pytest.fixture
def governance_service(candidate_store: TradeLessonCandidateStore, tmp_path: Path) -> LessonGovernanceService:
    return LessonGovernanceService(candidate_store, RiskReviewStore(tmp_path / "reviews.json"))


def record_approval(service, candidate):
    return service.risk_reviews.record(
        review_id=str(uuid.uuid4()), candidate=candidate, reviewer_persona_id="risk-reviewer", verdict="approve",
    )["review_id"]


@pytest.fixture
def memory_store(tmp_path: Path) -> PersonaMemoryStore:
    return PersonaMemoryStore(path=tmp_path / "persona_memory.json")


def make_valid_candidate(overrides: dict | None = None) -> dict:
    base = {
        "lesson_candidate_id": str(uuid.uuid4()),
        "reflection_id": str(uuid.uuid4()),
        "trade_episode_ids": [str(uuid.uuid4())],
        "persona_id": "persona-macro",
        "scope": "strategy",
        "proposed_change": "Reduce holding period target by 2 hours",
        "confidence": 0.75,
        "review_state": "proposed",
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "expiry": "2099-01-01T00:00:00Z",
        "reflection_version": "v1",
    }
    if overrides:
        base.update(overrides)
    return base


def test_create_and_get_candidate(candidate_store: TradeLessonCandidateStore) -> None:
    data = make_valid_candidate()
    created = candidate_store.create(data)
    assert created["lesson_candidate_id"] == data["lesson_candidate_id"]
    assert created["review_state"] == "proposed"

    retrieved = candidate_store.get(data["lesson_candidate_id"])
    assert retrieved is not None
    assert retrieved["lesson_candidate_id"] == data["lesson_candidate_id"]


def test_schema_validation_failures(candidate_store: TradeLessonCandidateStore) -> None:
    # Missing required field: proposed_change
    invalid = make_valid_candidate()
    del invalid["proposed_change"]
    with pytest.raises(TradeLessonCandidateError, match="Schema validation failed"):
        candidate_store.create(invalid)

    # Invalid enum value for review_state
    invalid_state = make_valid_candidate({"review_state": "invalid_state"})
    with pytest.raises(TradeLessonCandidateError, match="Schema validation failed"):
        candidate_store.create(invalid_state)


def test_lifecycle_submit_review(governance_service: LessonGovernanceService) -> None:
    candidate = make_valid_candidate()
    governance_service.store.create(candidate)

    updated = governance_service.submit_review(candidate["lesson_candidate_id"])
    assert updated["review_state"] == "pending_review"

    # Cannot submit again
    with pytest.raises(TradeLessonCandidateError, match="Cannot submit review"):
        governance_service.submit_review(candidate["lesson_candidate_id"])


def test_lifecycle_decide_reject(governance_service: LessonGovernanceService) -> None:
    candidate = make_valid_candidate()
    governance_service.store.create(candidate)

    decided = governance_service.decide(
        candidate["lesson_candidate_id"],
        action="reject",
        operator_id="op-alice",
        reason="Does not make sense",
        audit_receipt_id=str(uuid.uuid4()),
    )
    assert decided["review_state"] == "rejected"
    assert decided["receipt"]["action"] == "reject"
    assert decided["receipt"]["operator_id"] == "op-alice"


def test_gate_check_pattern_sample_size() -> None:
    candidate = make_valid_candidate({"scope": "strategy", "trade_episode_ids": [str(uuid.uuid4())]})
    # Pattern lesson requires at least 3 supporting episodes
    errors = check_evaluation_gates(candidate, [])
    assert any("at least 3 supporting episodes" in e for e in errors)


def test_gate_check_pattern_cross_regime() -> None:
    episodes = [
        {"trade_episode_id": "ep1", "persona_id": "persona-macro", "regime": "bull_market"},
        {"trade_episode_id": "ep2", "persona_id": "persona-macro", "regime": "bull_market"},
        {"trade_episode_id": "ep3", "persona_id": "persona-macro", "regime": "bull_market"},
    ]
    candidate = make_valid_candidate({
        "scope": "strategy",
        "trade_episode_ids": ["ep1", "ep2", "ep3"],
    })
    errors = check_evaluation_gates(candidate, episodes)
    assert any("at least 2 distinct market regimes" in e for e in errors)

    # Adding distinct regime should pass
    episodes[2]["regime"] = "bear_market"
    errors = check_evaluation_gates(candidate, episodes)
    assert not any("at least 2 distinct market regimes" in e for e in errors)


def make_valid_governance_approval(candidate: dict, overrides: dict | None = None) -> dict:
    decision_id = str(uuid.uuid4())
    base = {
        "decision_id": decision_id,
        "tenant_id": candidate.get("tenant_id") or "tenant-alpha",
        "target_type": "trade_lesson_candidate",
        "target_id": candidate["lesson_candidate_id"],
        "target_version": candidate["reflection_version"],
        "persona_id": candidate["persona_id"],
        "decision_state": "decided",
        "decision": "approved",
        "actor_id": "human-reviewer-1",
        "actor_role": "governance_reviewer",
        "risk_level": "medium",
        "decided_at": utc_now(),
        "expires_at": "2099-01-01T00:00:00Z",
        "recorded_at": utc_now(),
        "authority_status": "authoritative",
        "controller_record_ref": f"governance-controller://approval-{decision_id}",
        "version": 3,
        "event_id": f"evt-{decision_id}",
        "conditions": [],
        "metadata": {
            "subject": {
                "purpose": "trade_lesson_endorsement",
                "lesson_candidate_id": candidate["lesson_candidate_id"],
                "reflection_version": candidate["reflection_version"],
                "persona_id": candidate["persona_id"],
            }
        },
    }
    if overrides:
        base.update(overrides)
    return base


def test_gate_check_sensitive_changes() -> None:
    candidate = make_valid_candidate({
        "scope": "risk",
        "proposed_change": "Change leverage limit from 2x to 3x",
        "tenant_id": "tenant-alpha",
    })
    assert is_sensitive_change(candidate)

    # 1. No receipt -> fails
    errors = check_evaluation_gates(candidate, [])
    assert any("verified Governance approval decision" in e for e in errors)

    # 2. English magic words alone without verified governance approval -> fails
    approval = make_valid_governance_approval(candidate)
    candidate["receipt"] = {
        "operator_id": "op-alice",
        "decided_at": utc_now(),
        "action": "endorse",
        "reason": "Approval app-123 reviewed with deployment plan-456.",
        "audit_receipt_id": approval["decision_id"],
    }
    errors = check_evaluation_gates(candidate, [])
    assert any("verified Governance approval decision" in e for e in errors)

    # 3. Placeholder gov-approval-default -> fails even with an approval dict
    candidate["receipt"]["audit_receipt_id"] = "gov-approval-default"
    errors = check_evaluation_gates(candidate, [], governance_approval=approval)
    assert any("audit_receipt_id" in e for e in errors)

    # 4. Verified Governance approval passes with natural zh-TW and en-US rationale (no magic words)
    candidate["receipt"]["audit_receipt_id"] = approval["decision_id"]
    for rationale in (
        "已確認治理核准紀錄，同意於模擬盤採納此規則調整。",
        "Reviewed and accepted for paper observation.",
    ):
        candidate["receipt"]["reason"] = rationale
        errors = check_evaluation_gates(candidate, [], governance_approval=approval)
        assert not errors, (rationale, errors)

    # 5. Automated gate cannot satisfy human-required sensitive lesson endorsement
    auto_approval = make_valid_governance_approval(
        candidate, {"decision_id": approval["decision_id"], "actor_role": "automated_gate", "risk_level": "low"}
    )
    errors = check_evaluation_gates(candidate, [], governance_approval=auto_approval)
    assert any("unauthorized_actor" in e for e in errors)

    # 6. Wrong version / expired / conditional approval fails closed
    for bad in (
        {"target_version": "v999"},
        {"expires_at": "2000-01-01T00:00:00Z"},
        {"decision": "approved_with_conditions", "conditions": ["pending"]},
        {"target_type": "lesson_gate_check_proposal"},
    ):
        bad_approval = make_valid_governance_approval(candidate, {"decision_id": approval["decision_id"], **bad})
        errors = check_evaluation_gates(candidate, [], governance_approval=bad_approval)
        assert errors, bad


def test_endorse_gated_fail_closed(governance_service: LessonGovernanceService) -> None:
    # Pattern candidate failing sample size and regime checks
    candidate = make_valid_candidate({
        "scope": "strategy",
        "trade_episode_ids": [str(uuid.uuid4())],
    })
    governance_service.store.create(candidate)

    with pytest.raises(TradeLessonCandidateError, match="Endorsement blocked by evaluation gates"):
        governance_service.decide(
            candidate["lesson_candidate_id"],
            action="endorse",
            operator_id="op-alice",
            reason="Approved",
            audit_receipt_id=str(uuid.uuid4()),
            episodes=[],
        )


def test_successful_endorse_and_merge(
    governance_service: LessonGovernanceService,
    memory_store: PersonaMemoryStore,
) -> None:
    episodes = [
        {"trade_episode_id": "ep1", "persona_id": "persona-macro", "tenant_id": "alpha", "regime": "bull_market"},
        {"trade_episode_id": "ep2", "persona_id": "persona-macro", "tenant_id": "alpha", "regime": "bear_market"},
        {"trade_episode_id": "ep3", "persona_id": "persona-macro", "tenant_id": "alpha", "regime": "bull_market"},
    ]
    candidate = make_valid_candidate({
        "scope": "strategy", "tenant_id": "alpha",
        "trade_episode_ids": ["ep1", "ep2", "ep3"],
    })
    governance_service.store.create(candidate)

    # Endorse passes gates
    endorsed = governance_service.decide(
        candidate["lesson_candidate_id"],
        action="endorse",
        operator_id="op-alice",
        reason="Passes all criteria",
        audit_receipt_id=record_approval(governance_service, candidate),
        episodes=episodes,
    )
    assert endorsed["review_state"] == "endorsed"

    # Merge to memory store
    merged = governance_service.merge_to_memory(candidate["lesson_candidate_id"], memory_store, episodes=episodes)
    assert merged["review_state"] == "merged"

    # Verify memory entry exists
    entry_id = f"pmem-lesson-{candidate['lesson_candidate_id']}"
    entry = memory_store.get(entry_id)
    assert entry is not None
    assert entry.persona_id == candidate["persona_id"]
    assert entry.memory_type == "strategy_lesson"
    assert entry.content["structured_payload"]["lesson_candidate_id"] == candidate["lesson_candidate_id"]
    assert entry.content["structured_payload"]["reflection_version"] == "v1"


def test_merge_retry_refuses_an_existing_entry_with_different_content(
    governance_service: LessonGovernanceService, memory_store: PersonaMemoryStore
) -> None:
    candidate = make_valid_candidate({"scope": "execution", "tenant_id": "alpha"})
    cid = candidate["lesson_candidate_id"]
    episodes = [{"trade_episode_id": candidate["trade_episode_ids"][0], "tenant_id": "alpha",
                 "persona_id": candidate["persona_id"]}]
    governance_service.store.create(candidate)
    governance_service.decide(cid, action="endorse", operator_id="op", reason="ok",
                              audit_receipt_id=record_approval(governance_service, candidate))
    governance_service.merge_to_memory(cid, memory_store, episodes=episodes)
    stored = governance_service.store.get(cid)
    governance_service.store.update({**stored, "review_state": "endorsed", "proposed_change": "something else"})
    with pytest.raises(TradeLessonCandidateError, match="different content"):
        governance_service.merge_to_memory(cid, memory_store, episodes=episodes)
    assert governance_service.store.get(cid)["review_state"] == "endorsed"


def test_lineage_version_regex_validation(governance_service: LessonGovernanceService) -> None:
    # Invalid reflection_version (missing 'v' prefix)
    invalid_candidate1 = make_valid_candidate({"reflection_version": "1.0"})
    with pytest.raises(TradeLessonCandidateError, match="Schema validation failed"):
        governance_service.store.create(invalid_candidate1)

    # Invalid reflection_version format (letters in version)
    invalid_candidate2 = make_valid_candidate({"reflection_version": "v1.a"})
    with pytest.raises(TradeLessonCandidateError, match="Schema validation failed"):
        governance_service.store.create(invalid_candidate2)

    # Valid reflection_version (v1.0.0)
    valid_candidate = make_valid_candidate({"reflection_version": "v1.0.0"})
    created = governance_service.store.create(valid_candidate)
    assert created["reflection_version"] == "v1.0.0"


def make_valid_registry_approval(
    candidate: dict,
    *,
    registry_id: str = "reg-strat-lesson-1",
    registry_version: str = "1.2.0",
    capital_pool_id: str = "pool-paper-1",
    overrides: dict | None = None,
) -> dict:
    did = f"apv-reg-{uuid.uuid4().hex[:12]}"
    now = utc_now()
    base = {
        "decision_id": did,
        "tenant_id": candidate.get("tenant_id") or "tenant-alpha",
        "target_type": "registry_entry",
        "target_id": registry_id,
        "target_version": registry_version,
        "persona_id": candidate["persona_id"],
        "capital_pool_id": capital_pool_id,
        "risk_level": "medium",
        "decision_state": "decided",
        "decision": "approved",
        "actor_id": "rev-alice",
        "actor_role": "governance_reviewer",
        "decided_at": now,
        "recorded_at": now,
        "expires_at": "2099-01-01T00:00:00Z",
        "conditions": [],
        "authority_status": "authoritative",
        "controller_record_ref": f"gov-rec-{did}",
        "candidate_digest": "sha256:" + "a" * 64,
        "version": 3,
        "event_id": f"evt-{did}",
    }
    if overrides:
        base.update(overrides)
    return base


def make_valid_deployment_plan(
    candidate: dict,
    deployment_approval: dict,
    *,
    plan_id: str = "plan-canary-1",
    target_stage: str = "canary",
    current_stage: str = "paper",
    lesson_approval_id: str | None = None,
    overrides: dict | None = None,
) -> dict:
    metadata = {
        "tenant_id": candidate.get("tenant_id") or "tenant-alpha",
        "persona_id": candidate["persona_id"],
        "lesson_candidate_id": candidate["lesson_candidate_id"],
        "reflection_version": candidate["reflection_version"],
    }
    if lesson_approval_id:
        metadata["lesson_approval_decision_id"] = lesson_approval_id
    base = {
        "plan_id": plan_id,
        "approval_decision_id": deployment_approval["decision_id"],
        "artifact_id": deployment_approval["target_id"],
        "artifact_version": deployment_approval["target_version"],
        "artifact_type": "model_artifact",
        "strategy_id": "strat-lesson-1",
        "capital_pool_id": deployment_approval.get("capital_pool_id") or "pool-paper-1",
        "current_stage": current_stage,
        "target_stage": target_stage,
        "transition_type": "promote",
        "runtime_action": "replace_binding",
        "status": "approved",
        "created_at": utc_now(),
        "sponsor_persona_id": candidate["persona_id"],
        "scale": {
            "capital_scale_pct": 5.0 if target_stage == "canary" else 100.0,
            "gross_scale_pct": 25.0 if target_stage == "canary" else 100.0,
            "ramp_schedule": [],
        },
        "rollback": {
            "target_artifact_id": "reg-strat-lesson-0",
            "target_version": "1.1.0",
            "action_type": "replace",
        },
        "schedule_window": {
            "start_at": utc_now(),
            "end_at": "2099-01-01T00:00:00Z",
        },
        "metadata": metadata,
    }
    if overrides:
        base.update(overrides)
    return base


def test_promotion_gates_fail_closed(governance_service: LessonGovernanceService) -> None:
    # Set up episodes
    episodes = [
        {"trade_episode_id": "ep1", "persona_id": "persona-macro", "tenant_id": "tenant-alpha", "regime": "bull_market"},
        {"trade_episode_id": "ep2", "persona_id": "persona-macro", "tenant_id": "tenant-alpha", "regime": "bear_market"},
        {"trade_episode_id": "ep3", "persona_id": "persona-macro", "tenant_id": "tenant-alpha", "regime": "bull_market"},
    ]
    candidate = make_valid_candidate({
        "scope": "strategy",
        "tenant_id": "tenant-alpha",
        "trade_episode_ids": ["ep1", "ep2", "ep3"],
        "target_env": "paper",
        "promotion_stage": "proposed",
    })
    governance_service.store.create(candidate)

    approval = make_valid_governance_approval(candidate)
    registry_approval = make_valid_registry_approval(candidate)
    canary_plan = make_valid_deployment_plan(
        candidate, registry_approval, plan_id="plan-canary-1", target_stage="canary", current_stage="paper"
    )
    live_plan = make_valid_deployment_plan(
        candidate,
        registry_approval,
        plan_id="plan-live-1",
        target_stage="live",
        current_stage="canary",
        lesson_approval_id=approval["decision_id"],
    )

    # Promoting directly to live from paper must FAIL CLOSED
    with pytest.raises(TradeLessonCandidateError, match="Promotion to live is blocked"):
        governance_service.decide(
            candidate["lesson_candidate_id"],
            action="endorse",
            operator_id="op-alice",
            reason="Approved directly to live",
            audit_receipt_id=approval["decision_id"],
            target_env="live",
            episodes=episodes,
            governance_approval=approval,
            deployment_plan_ref="plan-live-1",
            deployment_plan=live_plan,
            deployment_approval=registry_approval,
        )

    # Promoting to canary without verified owner DeploymentPlan must FAIL CLOSED:
    # (a) English magic words only, (b) bare client string deployment_plan_ref="does-not-exist",
    # (c) unrelated Governance evidence_refs such as evaluation_result/unrelated-evaluation-only.
    approval_with_unrelated_ref = make_valid_governance_approval(
        candidate,
        {
            "decision_id": approval["decision_id"],
            "evidence_refs": [
                {"ref_type": "evaluation_result", "ref_id": "unrelated-evaluation-only"},
                {"ref_type": "evaluator_result", "ref_id": "eval-only-1"},
            ],
        },
    )
    for gov_arg, ref_arg in (
        (approval, None),
        (approval, "does-not-exist"),
        (approval_with_unrelated_ref, None),
    ):
        with pytest.raises(TradeLessonCandidateError, match="verified DeploymentPlan"):
            governance_service.decide(
                candidate["lesson_candidate_id"],
                action="endorse",
                operator_id="op-alice",
                reason="Approval app-1 with deployment plan-1",
                audit_receipt_id=approval["decision_id"],
                target_env="canary",
                episodes=episodes,
                governance_approval=gov_arg,
                deployment_plan_ref=ref_arg,
            )
        assert governance_service.store.get(candidate["lesson_candidate_id"])["target_env"] == "paper"
        assert governance_service.store.get(candidate["lesson_candidate_id"])["promotion_stage"] == "proposed"

    # Missing deployment_approval or conflating the lesson decision with the deployment approval fails closed.
    for dep_approval_arg in (None, approval):
        with pytest.raises(TradeLessonCandidateError, match="Endorsement blocked by evaluation gates"):
            governance_service.decide(
                candidate["lesson_candidate_id"],
                action="endorse",
                operator_id="op-alice",
                reason="已核對部署計畫。",
                audit_receipt_id=approval["decision_id"],
                target_env="canary",
                episodes=episodes,
                governance_approval=approval,
                deployment_plan_ref="plan-canary-1",
                deployment_plan=canary_plan,
                deployment_approval=dep_approval_arg,
            )
        assert governance_service.store.get(candidate["lesson_candidate_id"])["promotion_stage"] == "proposed"

    # Wrong tenant / persona / candidate / version / stage / approval / status / stale / missing rollback /
    # invented trade_lesson_candidate artifact_type / missing metadata links fail closed.
    for bad_overrides in (
        {"metadata": {**canary_plan["metadata"], "tenant_id": "tenant-other"}},
        {"sponsor_persona_id": "persona-other", "metadata": {**canary_plan["metadata"], "persona_id": "persona-other"}},
        {"metadata": {**canary_plan["metadata"], "lesson_candidate_id": "other-cand"}},
        {"metadata": {**canary_plan["metadata"], "reflection_version": "v999"}},
        {"metadata": {"tenant_id": "tenant-alpha", "persona_id": "persona-macro"}},
        {"metadata": {**canary_plan["metadata"], "lesson_approval_decision_id": "apv-wrong-lesson"}},
        {"artifact_type": "trade_lesson_candidate"},
        {"target_stage": "paper"},
        {"current_stage": "live"},
        {"approval_decision_id": approval["decision_id"]},
        {"approval_decision_id": "apv-other-decision"},
        {"status": "draft"},
        {"status": "rejected"},
        {"status": "aborted"},
        {"superseded_by": "plan-newer"},
        {"schedule_window": {"start_at": "2020-01-01T00:00:00Z", "end_at": "2020-01-02T00:00:00Z"}},
        {"rollback": None},
    ):
        bad_plan = make_valid_deployment_plan(candidate, registry_approval, plan_id="plan-canary-1", overrides=bad_overrides)
        with pytest.raises(TradeLessonCandidateError, match="Endorsement blocked by evaluation gates"):
            governance_service.decide(
                candidate["lesson_candidate_id"],
                action="endorse",
                operator_id="op-alice",
                reason="已核對部署計畫。",
                audit_receipt_id=approval["decision_id"],
                target_env="canary",
                episodes=episodes,
                governance_approval=approval,
                deployment_plan_ref="plan-canary-1",
                deployment_plan=bad_plan,
                deployment_approval=registry_approval,
            )
        assert governance_service.store.get(candidate["lesson_candidate_id"])["promotion_stage"] == "proposed"

    # Invalid / revoked / expired / paper-scoped / automated_gate / mismatched registry_entry approval fails closed.
    for bad_dep_overrides in (
        {"target_type": "trade_lesson_candidate"},
        {"target_id": "reg-other"},
        {"target_version": "9.9.9"},
        {"tenant_id": "tenant-other"},
        {"persona_id": "persona-other"},
        {"capital_pool_id": "pool-other"},
        {"revoked_at": utc_now(), "decision_state": "revoked"},
        {"expires_at": "2000-01-01T00:00:00Z"},
        {"actor_role": "automated_gate", "risk_level": "low"},
        {
            "authorization_scope": {
                "environment": "dev",
                "allowed_target_stages": ["paper"],
                "max_capital_scale_pct": 0,
            }
        },
    ):
        bad_dep_approval = make_valid_registry_approval(
            candidate, overrides={"decision_id": registry_approval["decision_id"], **bad_dep_overrides}
        )
        with pytest.raises(TradeLessonCandidateError, match="Endorsement blocked by evaluation gates"):
            governance_service.decide(
                candidate["lesson_candidate_id"],
                action="endorse",
                operator_id="op-alice",
                reason="已核對部署計畫。",
                audit_receipt_id=approval["decision_id"],
                target_env="canary",
                episodes=episodes,
                governance_approval=approval,
                deployment_plan_ref="plan-canary-1",
                deployment_plan=canary_plan,
                deployment_approval=bad_dep_approval,
            )
        assert governance_service.store.get(candidate["lesson_candidate_id"])["promotion_stage"] == "proposed"

    # Typed Governance service_handoff deployment_plan evidence extracts plan ref and rejects mismatched client ref.
    typed_approval = make_valid_governance_approval(
        candidate,
        {
            "decision_id": approval["decision_id"],
            "evidence_refs": [
                {
                    "ref_type": "service_handoff",
                    "ref_id": "plan-canary-1",
                    "storage_ref": {"kind": "deployment_plan", "owner": "deployment"},
                }
            ],
        },
    )
    with pytest.raises(TradeLessonCandidateError, match="does not match Governance-bound deployment plan"):
        governance_service.decide(
            candidate["lesson_candidate_id"],
            action="endorse",
            operator_id="op-alice",
            reason="已核對部署計畫。",
            audit_receipt_id=approval["decision_id"],
            target_env="canary",
            episodes=episodes,
            governance_approval=typed_approval,
            deployment_plan_ref="plan-different",
            deployment_plan=canary_plan,
            deployment_approval=registry_approval,
        )

    # Promoting to canary with distinct verified lesson approval + verified owner DeploymentPlan + distinct
    # verified registry_entry Governance approval passes in zh-TW.
    endorsed_canary = governance_service.decide(
        candidate["lesson_candidate_id"],
        action="endorse",
        operator_id="op-alice",
        reason="已完成核對，核准進入金絲雀階段。",
        audit_receipt_id=approval["decision_id"],
        target_env="canary",
        episodes=episodes,
        governance_approval=typed_approval,
        deployment_plan=canary_plan,
        deployment_approval=registry_approval,
    )
    assert endorsed_canary["target_env"] == "canary"
    assert endorsed_canary["promotion_stage"] == "canary_approved"

    # Promoting to live from canary_approved must PASS with verified distinct approvals + verified owner live plan
    endorsed_live = governance_service.decide(
        candidate["lesson_candidate_id"],
        action="endorse",
        operator_id="op-alice",
        reason="已核對部署計畫，核准進入正式環境。",
        audit_receipt_id=approval["decision_id"],
        target_env="live",
        episodes=episodes,
        governance_approval=approval,
        deployment_plan_ref="plan-live-1",
        deployment_plan=live_plan,
        deployment_approval=registry_approval,
    )
    assert endorsed_live["target_env"] == "live"
    assert endorsed_live["promotion_stage"] == "live_approved"


def test_promotion_stage_governance_bypass_repro(governance_service: LessonGovernanceService) -> None:
    # Repro/Regression test for promotion_stage bypass vulnerability
    episodes = [
        {"trade_episode_id": "ep1", "persona_id": "persona-macro", "regime": "bull_market"},
        {"trade_episode_id": "ep2", "persona_id": "persona-macro", "regime": "bear_market"},
        {"trade_episode_id": "ep3", "persona_id": "persona-macro", "regime": "bull_market"},
    ]
    candidate = make_valid_candidate({
        "scope": "strategy",
        "trade_episode_ids": ["ep1", "ep2", "ep3"],
        "target_env": "paper",
        "promotion_stage": "proposed",
    })
    governance_service.store.create(candidate)

    # 1. Attempting to endorse target_env=paper with promotion_stage=canary_approved
    # should be rejected because promotion_stage must match target_env.
    with pytest.raises(TradeLessonCandidateError, match="Invalid promotion_stage"):
        governance_service.decide(
            candidate["lesson_candidate_id"],
            action="endorse",
            operator_id="op-alice",
            reason="Bypass attempt step 1",
            audit_receipt_id=str(uuid.uuid4()),
            target_env="paper",
            promotion_stage="canary_approved",
            episodes=episodes,
        )

    # 2. Check that the candidate's stage is still "proposed" and target_env is still "paper"
    curr = governance_service.store.get(candidate["lesson_candidate_id"])
    assert curr["target_env"] == "paper"
    assert curr["promotion_stage"] == "proposed"

    # 3. Attempting to promote directly to live (bypassing canary) from paper/proposed
    # should fail even if caller-controlled promotion_stage is attempted.
    with pytest.raises(TradeLessonCandidateError, match="Promotion to live is blocked"):
        governance_service.decide(
            candidate["lesson_candidate_id"],
            action="endorse",
            operator_id="op-alice",
            reason="Bypass attempt step 2",
            audit_receipt_id=str(uuid.uuid4()),
            target_env="live",
            promotion_stage="live_approved",
            episodes=episodes,
        )


def test_create_candidate_fail_closed_canary_live(candidate_store: TradeLessonCandidateStore) -> None:
    # 1. Reject target_env="canary"
    invalid_canary = make_valid_candidate({"target_env": "canary"})
    with pytest.raises(TradeLessonCandidateError, match="Cannot create candidate with target_env 'canary'"):
        candidate_store.create(invalid_canary)

    # 2. Reject target_env="live"
    invalid_live = make_valid_candidate({"target_env": "live"})
    with pytest.raises(TradeLessonCandidateError, match="Cannot create candidate with target_env 'live'"):
        candidate_store.create(invalid_live)

    # 3. Reject promotion_stage="canary_approved"
    invalid_stage = make_valid_candidate({"promotion_stage": "canary_approved"})
    with pytest.raises(TradeLessonCandidateError, match="Cannot create candidate with promotion_stage 'canary_approved'"):
        candidate_store.create(invalid_stage)


def test_unconfigured_memory_registration_fails_closed_and_persists_nothing(tmp_path, monkeypatch) -> None:
    from services.persona import test_trade_reflection_owner as reflection_tests

    monkeypatch.delenv("PANTHEON_MEMORY_API_URL", raising=False)
    client, owner, _ = reflection_tests._setup_app(str(tmp_path), monkeypatch, provider=_LessonCandidateProvider())
    response = client.post(
        "/api/personas/p-alpha/trade-reflections/ep-1:retry",
        json={"reason": "no memory"},
        headers={**reflection_tests._auth_header("tenant-1"), "Idempotency-Key": "k-unconfigured"},
    )
    assert response.status_code == 503
    assert not (owner.get("p-alpha").metadata or {}).get("trade_reflections")


class _LessonCandidateProvider:
    name = "mock"
    model = "mock-v1"

    def reflect(self, *, facts, trigger):
        return {
            "expected_vs_actual": {"thesis": "supported", "entry_quality": "good"}, "attribution": "process",
            "counterfactuals": [{"alternative_action": "wait", "estimated_impact": "higher", "assumptions": "same"}],
            "lesson_candidates": [{"scope": "execution", "proposed_change": "enter on pullbacks", "confidence": 0.8}],
            "mistakes": [], "what_worked": [], "unknowns": [], "followups": [],
        }


@pytest.mark.parametrize(
    "scope,change",
    [
        ("capital allocation", "Increase position size from 1% to 10% of account equity"),
        ("strategy", "Increase position size from 1% to 10% of account equity"),
        ("strategy/capital", "enter on pullbacks"),
        ("unknown_scope", "enter on pullbacks"),
        ("", "enter on pullbacks"),
        ("Risk", "enter on pullbacks"),
    ],
)
def test_paper_shortcut_fails_closed_for_capital_and_unknown_scope(scope: str, change: str) -> None:
    candidate = make_valid_candidate({"scope": scope, "proposed_change": change})
    assert not is_paper_only_eligible(candidate)
    assert is_sensitive_change(candidate)


def test_paper_shortcut_allows_explicit_paper_only_scope() -> None:
    candidate = make_valid_candidate({"scope": " Strategy ", "proposed_change": "enter on pullbacks"})
    assert is_paper_only_eligible(candidate)


def test_supporting_episode_minimum_matches_the_evaluation_gates():
    from services.persona.lesson_governance import supporting_episode_minimum
    assert [supporting_episode_minimum({"scope": s}) for s in ("strategy", " Regime ", "PATTERN", "execution")] == [3, 3, 3, 1]


def test_episode_context_tags_use_only_the_candidates_own_journal_episodes():
    from services.persona.lesson_governance import episode_context_tags
    cand = {"trade_episode_ids": ["e1", "e2"], "tenant_id": "t", "persona_id": "p"}
    own = {"tenant_id": "t", "persona_id": "p"}
    episodes = [{"trade_episode_id": "e1", "strategy_id": "Trend", "instrument_id": "2330.TW", **own},
                {"trade_episode_id": "e2", "strategy_id": "trend", "instrument_id": "0050.TW", **own},
                {"trade_episode_id": "e3", "strategy_id": "carry", "instrument_id": "2882.TW", **own},
                {"trade_episode_id": "e1", "strategy_id": "foreign", "instrument_id": "9999.TW", "tenant_id": "x", "persona_id": "p"}]
    assert episode_context_tags(cand, episodes) == ["family:trend", "underlying:2330", "underlying:0050"]
    assert episode_context_tags(cand, [{"trade_episode_id": "e1", **own}]) == []  # nothing is invented


def test_service_identity_minting_is_tenant_bound_and_fails_closed(monkeypatch):
    import base64, json
    from services.persona.lesson_governance import mint_memory_service_authorization
    monkeypatch.delenv("PERSONA_JWT_SECRET", raising=False)
    monkeypatch.delenv("PANTHEON_BFF_JWT_SECRET", raising=False)
    with pytest.raises(RuntimeError):
        mint_memory_service_authorization("t", roles=("risk",), service="x")
    monkeypatch.setenv("PERSONA_JWT_SECRET", "s")
    with pytest.raises(RuntimeError):
        mint_memory_service_authorization("", roles=("risk",), service="x")
    token = mint_memory_service_authorization("t", roles=("risk",), service="x", subject="who")
    claims = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "=="))
    assert claims["sub"] == "who" and claims["tenant_id"] == "t" and claims["allowed_tenants"] == ["t"] and claims["roles"] == ["risk"]
    assert claims["exp"] - claims["iat"] == 120


REAL_HOSTED_FREE_TEXT_SCOPES = (
    "Paper-trade performance attribution",
    "Scheduled paper-trade review",
    "Runtime reconciliation",
    "Paper-trade evidence",
    "pre-trade governance",
    "position sizing",
    "post-trade telemetry",
    "exit attribution",
    "scheduled_pattern/exit auditability",
)


def test_eligibility_constants_remain_unchanged():
    from services.persona.lesson_governance import (
        HUMAN_APPROVAL_ROLES,
        MIN_PATTERN_EPISODES,
        PAPER_ONLY_SCOPES,
        PATTERN_SCOPES,
        _SENSITIVE_KEYWORDS,
    )

    assert PAPER_ONLY_SCOPES == frozenset({"strategy", "regime", "pattern", "execution"})
    assert PATTERN_SCOPES == frozenset({"strategy", "regime", "pattern"})
    assert MIN_PATTERN_EPISODES == 3
    assert HUMAN_APPROVAL_ROLES == frozenset({"governance_reviewer", "risk_owner", "governance_committee"})
    for word in ("policy", "risk", "capital", "live", "leverage", "limit", "sizing", "stop loss", "position size"):
        assert word in _SENSITIVE_KEYWORDS


@pytest.mark.parametrize("scope", ("risk", "policy"))
def test_risk_and_policy_scopes_always_require_human_approval(scope: str):
    cand = make_valid_candidate({"scope": scope, "proposed_change": "keep cleaner journal notes"})
    assert not is_paper_only_eligible(cand)
    assert is_sensitive_change(cand)


@pytest.mark.parametrize("scope", ("strategy", "regime", "pattern", "execution"))
@pytest.mark.parametrize("word", ("sizing", "leverage", "stop loss", "risk", "policy", "capital", "live"))
def test_sensitive_wording_forces_human_approval_even_on_paper_scopes(scope: str, word: str):
    clean = make_valid_candidate({"scope": scope, "proposed_change": "wait for opening spread normalization"})
    assert is_paper_only_eligible(clean)
    sensitive = make_valid_candidate({"scope": scope, "proposed_change": f"adjust {word} after opening"})
    assert not is_paper_only_eligible(sensitive)
    assert is_sensitive_change(sensitive)


def test_real_hosted_free_text_scopes_reload_without_rewrite_and_stay_human_only(tmp_json_path: Path):
    store = TradeLessonCandidateStore(path=tmp_json_path)
    created = []
    for scope in REAL_HOSTED_FREE_TEXT_SCOPES:
        cand = make_valid_candidate({"scope": scope, "proposed_change": "review note"})
        store.create(cand)
        created.append(cand)
        assert not is_paper_only_eligible(cand)
        assert is_sensitive_change(cand)

    reloaded = TradeLessonCandidateStore(path=tmp_json_path)
    for cand in created:
        row = reloaded.get(cand["lesson_candidate_id"])
        assert row is not None
        assert row["scope"] == cand["scope"]
        assert not is_paper_only_eligible(row)


@pytest.fixture
def endorsed_paper(governance_service):
    service = governance_service
    candidate = service.store.create(make_valid_candidate({"scope": "execution", "tenant_id": "alpha"}))
    cid = candidate["lesson_candidate_id"]
    review_id = record_approval(service, candidate)
    endorsed = service.decide(cid, action="endorse", operator_id="operator", reason="reviewed",
                              audit_receipt_id=review_id)
    episode = {"trade_episode_id": candidate["trade_episode_ids"][0], "tenant_id": "alpha",
               "persona_id": candidate["persona_id"], "strategy_id": "trend", "instrument_id": "XYZ"}
    return endorsed, [episode]


@pytest.mark.parametrize("changes", [
    None, {"action": "reject"}, {"operator_id": " "}, {"reason": ""}, {"decided_at": "yesterday"},
    {"decided_at": "2099-01-01T00:00:00Z"}, {"audit_receipt_id": ""}, {"audit_receipt_id": "gov-approval-default"},
    {"audit_receipt_id": "other-review"},
])
def test_merge_requires_original_endorsement(governance_service, memory_store, endorsed_paper, changes):
    original, episodes = endorsed_paper
    cid = original["lesson_candidate_id"]
    receipt = {**original["receipt"], **changes} if changes else None
    before = governance_service.store.update({**original, "receipt": receipt})
    with pytest.raises(TradeLessonCandidateError, match="endorsement receipt|risk_review"):
        governance_service.merge_to_memory(cid, memory_store, episodes=episodes)
    assert governance_service.store.get(cid) == before
    assert memory_store.get("pmem-lesson-" + cid) is None


@pytest.mark.parametrize("changes", [
    {"reviewer_persona_id": "persona-macro"}, {"reviewer_persona_id": "operator"}, {"reviewer_persona_id": ""},
    {"reviewer_role": "operator"}, {"verdict": "reject"}, {"tenant_id": "other"},
    {"reflection_version": "v2"}, {"lesson_candidate_id": "other"}, {"review_id": "other"},
    {"recorded_at": "invalid"}, {"recorded_at": "2099-01-01T00:00:00Z"},
])
def test_merge_rechecks_the_persisted_risk_review(governance_service, memory_store, endorsed_paper, monkeypatch, changes):
    original, episodes = endorsed_paper
    cid = original["lesson_candidate_id"]
    review_id = original["receipt"]["audit_receipt_id"]
    reviews = governance_service.risk_reviews
    row = reviews.get(review_id)
    monkeypatch.setattr(reviews, "_read", lambda: {review_id: {**row, **changes}})
    with pytest.raises(TradeLessonCandidateError, match="risk_review"):
        governance_service.merge_to_memory(cid, memory_store, episodes=episodes)
    assert governance_service.store.get(cid) == original
    assert memory_store.get("pmem-lesson-" + cid) is None


def test_direct_merge_cannot_skip_evidence_or_apply_a_stale_snapshot(governance_service, memory_store, endorsed_paper):
    original, episodes = endorsed_paper
    cid = original["lesson_candidate_id"]
    with pytest.raises(TradeLessonCandidateError, match="supporting episodes"):
        governance_service.merge_to_memory(cid, memory_store)
    with pytest.raises(TradeLessonCandidateError, match="risk_review"):
        LessonGovernanceService(governance_service.store).merge_to_memory(cid, memory_store, episodes=episodes)
    changed = governance_service.store.update({**original, "scope": "risk"})
    with pytest.raises(TradeLessonCandidateError, match="changed during merge"):
        governance_service.merge_to_memory(cid, memory_store, episodes=episodes, expected_candidate=original)
    with pytest.raises(TradeLessonCandidateError, match="Governance approval"):
        governance_service.merge_to_memory(cid, memory_store, episodes=episodes)
    assert governance_service.store.get(cid) == changed
    assert memory_store.get("pmem-lesson-" + cid) is None


@pytest.mark.parametrize("field", ["receipt", "reflection_id", "tags", "tenant_id", "persona_id", "source_event_id",
                                   "summary", "trade_episode_ids", "confidence", "target_env", "promotion_stage"])
def test_recovery_refuses_a_different_partial_write(governance_service, memory_store, endorsed_paper, field, monkeypatch):
    from dataclasses import replace

    original, episodes = endorsed_paper
    cid = original["lesson_candidate_id"]
    governance_service.merge_to_memory(cid, memory_store, episodes=episodes)
    before = governance_service.store.update(original)
    existing = memory_store.get("pmem-lesson-" + cid)
    if field in ("tenant_id", "persona_id", "source_event_id"):
        existing = replace(existing, **{field: "other"})
    elif field in ("summary", "tags"):
        existing.content[field] = "other"
    else:
        existing.content["structured_payload"][field] = "other"
    monkeypatch.setattr(memory_store, "get", lambda _: existing)
    with pytest.raises(TradeLessonCandidateError, match="different content"):
        governance_service.merge_to_memory(cid, memory_store, episodes=episodes)
    assert governance_service.store.get(cid) == before


def test_unreadable_risk_store_cannot_authorize_a_merge(governance_service, memory_store, endorsed_paper, tmp_path):
    original, episodes = endorsed_paper
    cid = original["lesson_candidate_id"]
    (tmp_path / "reviews.json").write_text("{", encoding="utf-8")
    with pytest.raises(TradeLessonCandidateError, match="risk_review_unavailable"):
        governance_service.merge_to_memory(cid, memory_store, episodes=episodes)
    assert governance_service.store.get(cid) == original
    assert memory_store.get("pmem-lesson-" + cid) is None


def test_concurrent_replays_share_one_write(endorsed_paper, tmp_json_path, tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    original, episodes = endorsed_paper
    cid = original["lesson_candidate_id"]
    writes = []
    create = PersonaMemoryStore.create

    def record(store, entry):
        writes.append(entry.memory_id)
        return create(store, entry)

    monkeypatch.setattr(PersonaMemoryStore, "create", record)

    def merge(_):
        service = LessonGovernanceService(TradeLessonCandidateStore(tmp_json_path), RiskReviewStore(tmp_path / "reviews.json"))
        return service.merge_to_memory(
            cid, lambda: PersonaMemoryStore(tmp_path / "memory.json"), expected_candidate=original, episodes=episodes,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(merge, range(2))
    assert first == second and first["review_state"] == "merged"
    assert writes == ["pmem-lesson-" + cid]
