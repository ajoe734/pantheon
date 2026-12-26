from __future__ import annotations

import copy
import importlib.util
from datetime import datetime, timezone
from pathlib import Path

from types import SimpleNamespace

import pytest
from services.deployment.auth import AuthError, authenticate_tenant
from services.governance.test_approval_authority import approval_snapshot, SnapshotApprovalReader

from services.registry.strategy_artifact import (
    BUILTIN_STRATEGY_ARTIFACT_PATHS,
    load_strategy_artifact_registration,
    strategy_artifact_checksum,
)


MODULE_PATH = Path(__file__).with_name("deploy_authority.py")
SPEC = importlib.util.spec_from_file_location("loop_prod_dep_deploy_authority", MODULE_PATH)
assert SPEC and SPEC.loader
authority = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(authority)


def _facts():
    registration = load_strategy_artifact_registration(
        BUILTIN_STRATEGY_ARTIFACT_PATHS[0]
    )
    artifact = registration["strategy_artifact"]
    artifact_id = artifact["artifact_id"]
    approval_id = "approval-loop-prod-dep-001"
    request = {
        "plan_id": "plan-loop-prod-dep-001",
        "plan_status": "approved",
        "target_stage": "paper",
        "artifact_id": artifact_id,
        "artifact_version": artifact["version"],
        "strategy_id": artifact["strategy_id"],
        "approval_decision_id": approval_id,
        "capital_pool_id": "pool-loop-prod-dep-001",
        "sponsor_persona_id": "persona-loop-prod-dep-001",
        "persona_capital_binding_id": "pcb-loop-prod-dep-001",
        "persona_capital_binding_status": "active",
        "allowed_deployment_scope": "paper",
    }
    plan = {
        "plan_id": request["plan_id"],
        "status": request["plan_status"],
        "current_stage": "none",
        "target_stage": request["target_stage"],
        "artifact_id": request["artifact_id"],
        "artifact_version": request["artifact_version"],
        "strategy_id": request["strategy_id"],
        "approval_decision_id": approval_id,
        "capital_pool_id": request["capital_pool_id"],
        "sponsor_persona_id": request["sponsor_persona_id"],
    }
    registry = {
        "entry": {
            "registry_id": artifact_id,
            "artifact_type": "execution_bundle",
            "strategy_id": artifact["strategy_id"],
            "version": artifact["version"],
            "artifact_state": "approved",
            "checksum": strategy_artifact_checksum(artifact),
            "approval_decision_id": approval_id,
            "metadata": {"strategy_artifact": artifact},
        },
        "deployment_stage": "none",
    }
    approval = {
        "decision_id": approval_id,
        "decision_state": "decided",
        "decision": "approved",
        "target_type": "registry_entry",
        "target_id": artifact_id,
        "target_version": artifact["version"],
        "capital_pool_id": "pool-loop-prod-dep-001",
        "persona_id": "persona-loop-prod-dep-001",
        "actor_id": "governance-reviewer",
        "conditions": [],
        "expires_at": "2026-07-15T00:00:00Z",
        "revoked_at": None,
    }
    plan["metadata"] = {"tenant_id": "tenant-unit"}
    approval = approval_snapshot(candidate_digest=registry["entry"]["checksum"], **approval)
    capital_pool = {
        "pool_id": request["capital_pool_id"],
        "status": "active",
        "single_runtime_enforced": True,
    }
    persona_binding = {
        "binding_id": request["persona_capital_binding_id"],
        "persona_id": request["sponsor_persona_id"],
        "capital_pool_id": request["capital_pool_id"],
        "status": "active",
        "allowed_deployment_scope": "paper",
        "effective_from": "2026-07-01T00:00:00Z",
        "effective_to": "2026-08-01T00:00:00Z",
    }
    return request, registry, approval, plan, capital_pool, persona_binding


def _admissibility(capital_pool, persona_binding):
    return {
        "persona_id": persona_binding["persona_id"],
        "capital_pool_id": persona_binding["capital_pool_id"],
        "target_stage": "paper",
        "permitted": True,
        "pool_status": capital_pool["status"],
        "single_runtime_enforced": capital_pool["single_runtime_enforced"],
        "binding_id": persona_binding["binding_id"],
        "binding_status": persona_binding["status"],
        "allowed_deployment_scope": persona_binding["allowed_deployment_scope"],
    }


def _fetcher(
    registry,
    approval,
    plan,
    capital_pool,
    persona_binding,
    *,
    capital_admissibility=None,
):
    admissibility = capital_admissibility or _admissibility(
        capital_pool, persona_binding
    )

    def fetch(url: str, _timeout: float):
        if "/api/deployment/" in url:
            return plan
        if "/api/registry/" in url:
            return registry
        if "/api/governance/" in url:
            return approval
        if "/api/capital-pools/" in url:
            return capital_pool
        if "/api/bindings/admissibility" in url:
            return admissibility
        if "/api/bindings/" in url:
            return persona_binding
        raise AssertionError(url)

    return fetch


def _verify(
    request,
    registry,
    approval,
    plan,
    capital_pool,
    persona_binding,
    *,
    capital_admissibility=None,
):
    return authority.verify_deploy_authorities(
        request,
        deployment_base_url="http://deployment:8095",
        registry_base_url="http://registry:8087",
        governance_base_url="http://governance:8082",
        capital_base_url="http://capital:8092",
        approval_reader=SnapshotApprovalReader(approval),
        registry_fetch_json=lambda url, timeout: registry,
        capital_fetch_json=_fetcher(
            registry,
            approval,
            plan,
            capital_pool,
            persona_binding,
            capital_admissibility=capital_admissibility,
        ),
        fetch_json=_fetcher(
            registry,
            approval,
            plan,
            capital_pool,
            persona_binding,
            capital_admissibility=capital_admissibility,
        ),
        now=datetime(2026, 7, 14, 12, 0, tzinfo=timezone.utc),
    )


def test_exact_authoritative_registry_and_approval_are_admitted():
    request, registry, approval, plan, capital_pool, persona_binding = _facts()

    report = _verify(request, registry, approval, plan, capital_pool, persona_binding)

    assert report["status"] == "passed"
    assert report["authority"] == "canonical_deployment_registry_governance_capital"
    assert report["artifact_id"] == request["artifact_id"]
    assert report["approval_decision_id"] == request["approval_decision_id"]
    assert report["registry_entry_sha256"].startswith("sha256:")
    assert report["approval_decision_sha256"].startswith("sha256:")


def test_plan_authority_digest_ignores_only_runtime_projection_fields():
    _, _, _, plan, _, _ = _facts()
    plan.update(
        {
            "current_stage": "none",
            "binding_id": None,
            "metadata": {"source_task_id": "LOOP-PROD-DEP-001"},
            "rollback": {
                "target_artifact_id": "artifact-fallback",
                "target_version": "0.9.0",
                "action_type": "replace",
            },
        }
    )
    advanced = copy.deepcopy(plan)
    advanced.update(
        {
            "status": "executing",
            "binding_id": "rb-response-loss",
        }
    )
    advanced["metadata"]["runtime_lifecycle"] = {
        "binding_id": "rb-response-loss",
        "runtime_id": "rt-response-loss",
    }

    assert authority._canonical_digest(plan) != authority._canonical_digest(advanced)
    assert authority._canonical_digest(
        authority._deployment_plan_authority_view(plan)
    ) == authority._canonical_digest(
        authority._deployment_plan_authority_view(advanced)
    )

    advanced["current_stage"] = "paper"
    assert authority._canonical_digest(
        authority._deployment_plan_authority_view(plan)
    ) != authority._canonical_digest(
        authority._deployment_plan_authority_view(advanced)
    )
    advanced["current_stage"] = "none"

    advanced["rollback"]["target_version"] = "0.8.0"
    assert authority._canonical_digest(
        authority._deployment_plan_authority_view(plan)
    ) != authority._canonical_digest(
        authority._deployment_plan_authority_view(advanced)
    )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("current_stage", None, "current_stage"),
        ("metadata", [], "metadata must be an object"),
        (
            "metadata",
            {"runtime_lifecycle": []},
            "runtime_lifecycle must be an object",
        ),
    ],
)
def test_plan_runtime_projection_shape_is_fail_closed(field, value, message):
    request, registry, approval, plan, capital_pool, persona_binding = _facts()
    plan[field] = value

    with pytest.raises(authority.DeployAuthorityError, match=message):
        _verify(
            request,
            registry,
            approval,
            plan,
            capital_pool,
            persona_binding,
        )


@pytest.mark.parametrize("target_stage", ["canary", "live"])
def test_new_nonpaper_binding_is_rejected_before_any_authority_read(target_stage):
    request, *_ = _facts()
    request["target_stage"] = target_stage

    with pytest.raises(authority.DeployAuthorityError, match="paper only"):
        authority.verify_deploy_authorities(
            request,
            deployment_base_url="http://deployment:8095",
            registry_base_url="http://registry:8087",
            governance_base_url="http://governance:8082",
            capital_base_url="http://capital:8092",
            fetch_json=lambda *_: pytest.fail("authority read must not run"),
        )


def test_candidate_or_unapproved_registry_entry_is_rejected():
    request, registry, approval, plan, capital_pool, persona_binding = _facts()
    registry["entry"]["artifact_state"] = "candidate"

    with pytest.raises(authority.DeployAuthorityError, match="artifact_state"):
        _verify(request, registry, approval, plan, capital_pool, persona_binding)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("plan_id", "other-plan"),
        ("status", "executing"),
        ("artifact_version", "9.9.9"),
        ("capital_pool_id", "other-pool"),
    ],
)
def test_deployment_plan_readback_must_match_the_requested_target(field, value):
    request, registry, approval, plan, capital_pool, persona_binding = _facts()
    plan[field] = value

    with pytest.raises(
        authority.DeployAuthorityError, match="deployment authority mismatch"
    ):
        _verify(request, registry, approval, plan, capital_pool, persona_binding)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("artifact_id", "other-artifact"),
        ("version", "9.9.9"),
        ("strategy_id", "other-strategy"),
    ],
)
def test_embedded_strategy_artifact_identity_must_match_registry_target(field, value):
    request, registry, approval, plan, capital_pool, persona_binding = _facts()
    registry["entry"]["metadata"]["strategy_artifact"][field] = value

    with pytest.raises(
        authority.DeployAuthorityError,
        match="embedded StrategyArtifact identity mismatch",
    ):
        _verify(request, registry, approval, plan, capital_pool, persona_binding)


def test_forged_loader_boolean_cannot_hide_artifact_checksum_mismatch():
    request, registry, approval, plan, capital_pool, persona_binding = _facts()
    request["loader_checks_passed"] = True
    registry["entry"]["checksum"] = "sha256:" + "0" * 64

    with pytest.raises(authority.DeployAuthorityError, match="checksum mismatch"):
        _verify(request, registry, approval, plan, capital_pool, persona_binding)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("capital_pool_id", "other-pool"),
        ("persona_id", "other-persona"),
        ("target_version", "9.9.9"),
        ("decision_state", "under_review"),
        ("decision", "rejected"),
    ],
)
def test_governance_proof_must_be_exactly_target_bound(field, value):
    request, registry, approval, plan, capital_pool, persona_binding = _facts()
    approval[field] = value

    with pytest.raises(authority.DeployAuthorityError, match="governance authority mismatch"):
        _verify(request, registry, approval, plan, capital_pool, persona_binding)


def test_expired_or_revoked_approval_is_rejected():
    request, registry, approval, plan, capital_pool, persona_binding = _facts()
    expired = copy.deepcopy(approval)
    expired["expires_at"] = "2026-07-14T11:59:59Z"
    with pytest.raises(authority.DeployAuthorityError, match="expired"):
        _verify(request, registry, expired, plan, capital_pool, persona_binding)

    revoked = copy.deepcopy(approval)
    revoked["revoked_at"] = "2026-07-14T11:00:00Z"
    with pytest.raises(authority.DeployAuthorityError, match="revoked"):
        _verify(request, registry, revoked, plan, capital_pool, persona_binding)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("binding_id", "other-binding"),
        ("permitted", False),
        ("binding_status", "paused"),
        ("allowed_deployment_scope", "none"),
    ],
)
def test_capital_admissibility_must_match_the_exact_persona_binding(field, value):
    request, registry, approval, plan, capital_pool, persona_binding = _facts()
    capital_admissibility = _admissibility(capital_pool, persona_binding)
    capital_admissibility[field] = value

    with pytest.raises(
        authority.DeployAuthorityError,
        match="capital admissibility authority mismatch",
    ):
        _verify(
            request,
            registry,
            approval,
            plan,
            capital_pool,
            persona_binding,
            capital_admissibility=capital_admissibility,
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("binding_id", "other-binding"),
        ("persona_id", "other-persona"),
        ("capital_pool_id", "other-pool"),
        ("status", "paused"),
        ("allowed_deployment_scope", "none"),
    ],
)
def test_persona_capital_binding_readback_must_match_exactly(field, value):
    request, registry, approval, plan, capital_pool, persona_binding = _facts()
    capital_admissibility = _admissibility(capital_pool, persona_binding)
    persona_binding[field] = value

    with pytest.raises(
        authority.DeployAuthorityError, match="capital binding authority mismatch"
    ):
        _verify(
            request,
            registry,
            approval,
            plan,
            capital_pool,
            persona_binding,
            capital_admissibility=capital_admissibility,
        )


@pytest.mark.parametrize(
    ("status_code", "expected_type"),
    [
        (408, authority.DeployAuthorityUnavailableError),
        (425, authority.DeployAuthorityUnavailableError),
        (404, authority.DeployAuthorityError),
    ],
)
def test_http_authority_failures_distinguish_retryable_from_rejected(
    monkeypatch, status_code, expected_type
):
    def fail_read(request, *, timeout):
        raise authority.HTTPError(
            request.full_url,
            status_code,
            "test authority response",
            hdrs=None,
            fp=None,
        )

    monkeypatch.setattr(authority, "build_opener", lambda *_: SimpleNamespace(open=fail_read))

    with pytest.raises(expected_type) as raised:
        authority._fetch_json("http://authority.test/resource", 1.0)

    assert type(raised.value) is expected_type


def test_deployment_authority_read_sends_service_token_and_tenant(monkeypatch):
    captured = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return b'{"plan_id":"plan-authenticated"}'

    def read(request, *, timeout):
        captured["request"] = request
        captured["timeout"] = timeout
        return Response()

    monkeypatch.setenv("PANTHEON_DEPLOYMENT_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_DEPLOYMENT_JWT_SECRET", "plan-fixture")
    monkeypatch.setenv("PANTHEON_DEPLOYMENT_JWT_ISSUER", "plan-issuer")
    monkeypatch.setenv("PANTHEON_DEPLOYMENT_JWT_AUDIENCE", "plan-api")
    monkeypatch.setenv("PANTHEON_RUNTIME_JWT_AUDIENCE", "runtime-api")
    monkeypatch.setenv("PANTHEON_DEPLOYMENT_SERVICE_TOKEN", "runtime:service")
    monkeypatch.setenv("PANTHEON_DEPLOYMENT_TENANT_ID", "tenant-runtime")
    monkeypatch.setattr(authority, "build_opener", lambda *_: SimpleNamespace(open=read))

    headers = authority._deployment_request_headers()
    result = authority._fetch_json(
        "http://deployment:8095/api/deployment/plans/plan-authenticated",
        2.0,
        headers=headers,
    )

    assert result == {"plan_id": "plan-authenticated"}
    assert captured["timeout"] == 2.0
    credentials = dict(
        authorization=captured["request"].get_header("Authorization"),
        tenant_id="tenant-runtime", service_prefix="DEPLOYMENT",
    )
    identity = authenticate_tenant(**credentials)
    assert identity.actor_id == "runtime-manager"
    assert identity.roles == {"service"}
    assert identity.auth.claims["tenant_id"] == "tenant-runtime"
    with pytest.raises(AuthError) as forbidden:
        authenticate_tenant(**credentials, required_roles=["deployment_consumer"])
    assert forbidden.value.status_code == 403
    assert captured["request"].get_header("X-tenant-id") == "tenant-runtime"


def test_deployment_authority_auth_configuration_fails_closed_when_partial(monkeypatch):
    monkeypatch.setenv("PANTHEON_DEPLOYMENT_SERVICE_TOKEN", "runtime:service")
    monkeypatch.delenv("PANTHEON_DEPLOYMENT_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("PANTHEON_DEPLOYMENT_TENANT_ID", raising=False)

    with pytest.raises(
        authority.DeployAuthorityUnavailableError,
        match="PANTHEON_DEPLOYMENT_TENANT_ID is required",
    ):
        authority._deployment_request_headers()


def test_missing_authority_urls_fail_closed():
    request, *_ = _facts()

    with pytest.raises(authority.DeployAuthorityError, match="URLs are required"):
        authority.verify_deploy_authorities(
            request,
            deployment_base_url="",
            registry_base_url="",
            governance_base_url="",
            capital_base_url="",
        )


def test_capital_authority_read_sends_service_token_and_tenant(monkeypatch):
    monkeypatch.setenv("RUNTIME_MANAGER_CAPITAL_SERVICE_TOKEN", "cap-token-123")
    monkeypatch.setenv("PANTHEON_DEPLOYMENT_TENANT_ID", "tenant-dev")

    headers = authority._capital_request_headers()
    assert headers["Authorization"] == "Bearer cap-token-123"
    assert headers["X-Pantheon-Service"] == "runtime-manager"
    assert headers["X-Tenant-Id"] == "tenant-dev"

    headers_explicit = authority._capital_request_headers("tenant-explicit")
    assert headers_explicit["X-Tenant-Id"] == "tenant-explicit"


def test_capital_authority_auth_fails_closed_when_missing(monkeypatch):
    monkeypatch.delenv("RUNTIME_MANAGER_CAPITAL_SERVICE_TOKEN", raising=False)
    monkeypatch.delenv("RUNTIME_MANAGER_CAPITAL_SERVICE_TOKEN_FILE", raising=False)
    monkeypatch.delenv("PANTHEON_CAPITAL_SERVICE_TOKEN", raising=False)
    monkeypatch.delenv("PANTHEON_DEPLOYMENT_SERVICE_TOKEN", raising=False)

    with pytest.raises(
        authority.DeployAuthorityUnavailableError,
        match="Capital scoped read principal required",
    ):
        authority._capital_request_headers()


def test_capital_reads_never_borrow_the_deployment_principal(monkeypatch):
    for name in (
        "RUNTIME_MANAGER_CAPITAL_SERVICE_TOKEN",
        "RUNTIME_MANAGER_CAPITAL_SERVICE_TOKEN_FILE",
        "DEPLOYMENT_CAPITAL_SERVICE_TOKEN",
        "DEPLOYMENT_CAPITAL_SERVICE_TOKEN_FILE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PANTHEON_DEPLOYMENT_SERVICE_TOKEN", "deployment-writer-token")
    monkeypatch.setenv("PANTHEON_CAPITAL_SERVICE_TOKEN", "unscoped-capital-token")

    with pytest.raises(
        authority.DeployAuthorityUnavailableError,
        match="Capital scoped read principal required",
    ):
        authority._capital_request_headers("tenant-dev")


def test_verify_deploy_authorities_enforces_bound_pool_risk_policy_and_fleet_desired_state(monkeypatch):
    valid_policy = {
        "risk_policy_id": "paper-inline-policy:persona-loop-prod-dep-001",
        "version": "1.0",
        "status": "active",
        "allowed_stages": ["paper"],
        "gross_limit": 2.0,
        "net_limit": 2.0,
        "max_leverage": 2.0,
        "allowed_asset_classes": ["equity", "future"],
    }
    request, registry, approval, plan, capital_pool, persona_binding = _facts()
    capital_pool["metadata"] = {
        "tenant_id": "tenant-unit",
        "source": "persona_provisioning_coordinator",
        "risk_policy": dict(valid_policy),
    }
    report = authority.verify_deploy_authorities(
        request,
        deployment_base_url="http://deployment.local",
        registry_base_url="http://registry.local",
        governance_base_url="http://governance.local",
        capital_base_url="http://capital.local",
        fetch_json=_fetcher(registry, approval, plan, capital_pool, persona_binding),
        registry_fetch_json=_fetcher(registry, approval, plan, capital_pool, persona_binding),
        capital_fetch_json=_fetcher(registry, approval, plan, capital_pool, persona_binding),
        approval_reader=SnapshotApprovalReader(approval),
        now=datetime(2026, 7, 10, tzinfo=timezone.utc),
    )
    assert report["status"] == "passed"

    for bad_meta, expected_code in [
        ({"source": "persona_provisioning_coordinator"}, "risk_policy_missing"),
        ({"risk_policy": {}}, "risk_policy_invalid"),
        ({"risk_policy": {**valid_policy, "gross_limit": -1.0}}, "risk_policy_invalid_limit"),
        ({"risk_policy": {**valid_policy, "status": "retired"}}, "risk_policy_inactive"),
        ({"risk_policy": {**valid_policy, "allowed_stages": ["live"]}}, "risk_policy_stage_not_allowed"),
        ({"risk_policy": {**valid_policy, "tenant_id": "tenant-foreign"}}, "risk_policy_wrong_tenant"),
        ({"risk_policy": {**valid_policy, "expires_at": "2026-07-01T00:00:00Z"}}, "risk_policy_stale"),
        ({"risk_policy": {**valid_policy, "risk_policy_id": "rp-pool-loop-prod-dep-001"}}, "risk_policy_profile_mapping_unapproved"),
        ({"requested_risk_profile": "low", "risk_policy": dict(valid_policy)}, "risk_policy_profile_mapping_unapproved"),
    ]:
        bad_pool = {**capital_pool, "metadata": {"tenant_id": "tenant-unit", **bad_meta}}
        with pytest.raises(authority.DeployAuthorityError, match=expected_code):
            authority.verify_deploy_authorities(
                request,
                deployment_base_url="http://deployment.local",
                registry_base_url="http://registry.local",
                governance_base_url="http://governance.local",
                capital_base_url="http://capital.local",
                fetch_json=_fetcher(registry, approval, plan, bad_pool, persona_binding),
                registry_fetch_json=_fetcher(registry, approval, plan, bad_pool, persona_binding),
                capital_fetch_json=_fetcher(registry, approval, plan, bad_pool, persona_binding),
                approval_reader=SnapshotApprovalReader(approval),
                now=datetime(2026, 7, 10, tzinfo=timezone.utc),
            )

    # Also verify fleet_desired_state excludes bindings with invalid/missing/wrong-tenant risk_policy
    import sys

    fds_path = Path(__file__).with_name("fleet_desired_state.py")
    fds_spec = importlib.util.spec_from_file_location("rm_fleet_desired_state", fds_path)
    assert fds_spec and fds_spec.loader
    fds = importlib.util.module_from_spec(fds_spec)
    sys.modules[fds_spec.name] = fds
    fds_spec.loader.exec_module(fds)

    base_binding = {
        "binding_id": "rb-paper-1",
        "runtime_id": "rt-paper-1",
        "capital_pool_id": "pool-loop-prod-dep-001",
        "deployment_mode": "paper",
        "status": "active",
        "plan_id": "plan-1",
        "artifact_id": "art-1",
        "artifact_version": "1.0.0",
        "persona_capital_binding_id": "pcb-1",
        "effective_at": "2026-07-10T00:00:00Z",
        "metadata": {
            "tenant_id": "tenant-unit",
            "strategy_id": "strat-1",
            "symbol": "2330.TW",
            "object_store": {
                "openclaw/registry/strat-1/1.0.0/metadata.json": {"checksum": "sha256:abc"},
            },
            "market_data_policy": {"owner": "source-ingest"},
            "risk_policy": dict(valid_policy),
        },
    }
    state_ok = fds.build_fleet_desired_state([base_binding], include_excluded=False) if False else fds.build_fleet_desired_state([base_binding])
    assert state_ok.active_count == 1
    bad_rb = copy.deepcopy(base_binding)
    bad_rb["metadata"]["risk_policy"] = {**valid_policy, "tenant_id": "tenant-foreign"}
    state_bad = fds.build_fleet_desired_state([bad_rb])
    assert state_bad.active_count == 0
    assert state_bad.excluded[0].exclusion_reason == "non_executable_risk_policy_wrong_tenant"

    unmapped_rb = copy.deepcopy(base_binding)
    unmapped_rb["metadata"]["risk_policy"] = {**valid_policy, "risk_policy_id": "rp-pool-loop-prod-dep-001"}
    state_unmapped = fds.build_fleet_desired_state([unmapped_rb])
    assert state_unmapped.active_count == 0
    assert state_unmapped.excluded[0].exclusion_reason == "non_executable_risk_policy_profile_mapping_unapproved"

    # Once canonical ApprovalEvidence for the default baseline profile mapping exists and is
    # referenced on the RuntimeBinding metadata (with matching approval_digest), fleet projection
    # preserves and verifies those references and admits the binding as desired.
    from services.capital.risk_policy import risk_policy_digest as _rp_digest
    from services.governance import approval_authority as _gov_auth

    approved_baseline_policy = {**valid_policy, "risk_policy_id": "rp-pool-loop-prod-dep-001", "version": "1.0"}
    pool_mapping_approval = approval_snapshot(
        decision_id="apv-fleet-baseline-low-001",
        tenant_id="tenant-unit",
        target_type="capital_pool_activation",
        target_id="pool-loop-prod-dep-001",
        target_version="pool-digest-fleet-001",
        owner_user_id="proposer-1",
        risk_level="low",
        decided_at="2026-07-09T00:00:00Z",
        recorded_at="2026-07-09T00:00:00Z",
        expires_at="2099-07-11T00:00:00Z",
        metadata={
            "subject": {
                "pool_id": "pool-loop-prod-dep-001",
                "risk_direction": "increase",
                "requested_risk": "low",
                "risk_policy_id": "rp-pool-loop-prod-dep-001",
                "risk_policy_version": "1.0",
                "risk_policy_digest": _rp_digest(approved_baseline_policy),
            },
            "approvals": [
                {"actor_id": "reviewer-1", "actor_role": "governance_reviewer"},
                {"actor_id": "reviewer-2", "actor_role": "governance_reviewer"},
            ],
        },
    )
    approved_rb = copy.deepcopy(base_binding)
    approved_rb["metadata"].update(
        {
            "requested_risk_profile": "low",
            "require_approved_profile_mapping": True,
            "profile_mapping_approval_id": "apv-fleet-baseline-low-001",
            "approval_digest": "pool-digest-fleet-001",
            "risk_policy": approved_baseline_policy,
        }
    )
    fleet_reader = SnapshotApprovalReader(pool_mapping_approval)
    monkeypatch.setattr(_gov_auth, "configured_approval_reader", lambda domain="runtime_manager", **kw: fleet_reader)
    state_approved = fds.build_fleet_desired_state([approved_rb])
    assert state_approved.active_count == 1
    assert state_approved.excluded_count == 0

    # Mismatched approval_digest on the binding fails closed during fleet projection
    wrong_digest_rb = copy.deepcopy(approved_rb)
    wrong_digest_rb["metadata"]["approval_digest"] = "wrong-pool-digest"
    state_wrong_digest = fds.build_fleet_desired_state([wrong_digest_rb])
    assert state_wrong_digest.active_count == 0
    assert state_wrong_digest.excluded[0].exclusion_reason == "non_executable_risk_policy_profile_mapping_unapproved"


def test_verify_deploy_authorities_enforces_ref_only_risk_policies_for_missing_stale_wrong_tenant_and_valid(
    monkeypatch,
) -> None:
    from services.capital import risk_policy as rp_mod
    from services.capital.risk_policy import RiskPolicyLoadError

    request, registry, approval, plan, capital_pool, persona_binding = _facts()
    base_ref_only_pool = {
        **capital_pool,
        "tenant_id": "tenant-unit",
        "metadata": {"tenant_id": "tenant-unit"},
    }
    assert "risk_policy" not in base_ref_only_pool
    assert "risk_policy" not in base_ref_only_pool["metadata"]

    policies_by_ref = {
        "rp-valid-ref-only": {
            "risk_policy_id": "rp-valid-ref-only",
            "version": "2.0",
            "status": "active",
            "allowed_stages": ["paper"],
            "gross_limit": 1.25,
            "net_limit": 1.0,
            "max_leverage": 1.25,
            "metadata": {"tenant_id": "tenant-unit"},
        },
        "rp-stale-status-ref-only": {
            "risk_policy_id": "rp-stale-status-ref-only",
            "version": "1.0",
            "status": "stale",
            "allowed_stages": ["paper"],
            "gross_limit": 1.0,
            "metadata": {"tenant_id": "tenant-unit"},
        },
        "rp-stale-expired-ref-only": {
            "risk_policy_id": "rp-stale-expired-ref-only",
            "version": "1.0",
            "status": "active",
            "allowed_stages": ["paper"],
            "gross_limit": 1.0,
            "expires_at": "2026-07-01T00:00:00Z",
            "metadata": {"tenant_id": "tenant-unit"},
        },
        "rp-wrong-tenant-ref-only": {
            "risk_policy_id": "rp-wrong-tenant-ref-only",
            "version": "1.0",
            "status": "active",
            "allowed_stages": ["paper"],
            "gross_limit": 1.0,
            "metadata": {"tenant_id": "tenant-foreign"},
        },
    }
    loader_calls: list[str] = []

    def fake_load_risk_policy(ref: str):
        loader_calls.append(ref)
        if ref not in policies_by_ref:
            raise RiskPolicyLoadError(f"Risk policy file not found for ref={ref!r}")
        return dict(policies_by_ref[ref])

    monkeypatch.setattr(rp_mod, "load_risk_policy", fake_load_risk_policy)

    # 1. Valid ref-only policy calls loader and passes
    valid_pool = {**base_ref_only_pool, "risk_policy_ref": "rp-valid-ref-only"}
    report = _verify(request, registry, approval, plan, valid_pool, persona_binding)
    assert report["status"] == "passed"
    assert "rp-valid-ref-only" in loader_calls

    # 2. Missing, stale, and wrong-tenant ref-only policies call loader and fail closed
    for ref_name, expected_code in [
        ("rp-missing-ref-only-review", "risk_policy_missing"),
        ("rp-stale-status-ref-only", "risk_policy_stale"),
        ("rp-stale-expired-ref-only", "risk_policy_stale"),
        ("rp-wrong-tenant-ref-only", "risk_policy_wrong_tenant"),
    ]:
        before_calls = len(loader_calls)
        bad_ref_pool = {**base_ref_only_pool, "risk_policy_ref": ref_name}
        with pytest.raises(authority.DeployAuthorityError, match=expected_code):
            _verify(request, registry, approval, plan, bad_ref_pool, persona_binding)
        assert len(loader_calls) > before_calls
        assert loader_calls[-1] == ref_name
