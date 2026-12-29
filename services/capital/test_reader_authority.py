"""
Tests for Capital reader authority and runtime-manager read-only access.
Validates:
1. Runtime-manager read of a pool and of bindings admissibility succeeds for its tenant.
2. Runtime-manager mutation is rejected (ACTOR_SERVICE_FORBIDDEN 403).
3. Unlisted service read is rejected (ACTOR_SERVICE_FORBIDDEN 403).
4. Cross-tenant read is rejected (404/403).
5. Isolated run of deploy authority capital pool and admissibility proofs against Capital app
   no longer returns HTTP 400.
"""
from __future__ import annotations

import importlib
import json
import os
import sys
import tempfile
import time
import urllib.error
from pathlib import Path
from typing import Any, Mapping
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from services.runtime_auth_inbound import encode_jwt_hs256


JWT_SECRET = "test-capital-reader-secret-32bytes!!"


@pytest.fixture()
def capital_reader_env():
    tempdir = tempfile.mkdtemp(prefix="capital_reader_test_")
    policy_dir = Path(tempdir) / "risk_policies"
    policy_dir.mkdir(parents=True, exist_ok=True)
    (policy_dir / "risk-main.json").write_text(
        json.dumps(
            {
                "risk_policy_id": "risk-main",
                "version": "1.0",
                "status": "active",
                "allowed_stages": ["paper"],
                "gross_limit": 2.0,
                "net_limit": 2.0,
                "max_leverage": 2.0,
                "max_single_name_weight": 0.5,
                "allowed_asset_classes": ["equity", "future"],
                "metadata": {
                    "tenant_id": "tenant-alpha",
                },
            }
        ),
        encoding="utf-8",
    )
    keys = (
        "CAPITAL_DATA_DIR",
        "CAPITAL_RISK_POLICY_DIR",
        "PANTHEON_GOVERNANCE_DATA_DIR",
        "CAPITAL_STORE_BACKEND",
        "CAPITAL_AUDIT_BACKEND",
        "CAPITAL_AUTH_DISABLED",
        "CAPITAL_AUTH_MODE",
        "CAPITAL_JWT_SECRET",
        "CAPITAL_ALLOWED_CALLER_SERVICES",
        "CAPITAL_ALLOWED_READER_SERVICES",
    )
    backup = {k: os.environ.get(k) for k in keys}
    os.environ.update(
        {
            "CAPITAL_DATA_DIR": tempdir,
            "CAPITAL_RISK_POLICY_DIR": str(policy_dir),
            "PANTHEON_GOVERNANCE_DATA_DIR": tempdir,
            "CAPITAL_STORE_BACKEND": "json",
            "CAPITAL_AUDIT_BACKEND": "jsonl",
            "CAPITAL_AUTH_DISABLED": "false",
            "CAPITAL_AUTH_MODE": "strict",
            "CAPITAL_JWT_SECRET": JWT_SECRET,
            "CAPITAL_ALLOWED_CALLER_SERVICES": "control-plane-bff",
            "CAPITAL_ALLOWED_READER_SERVICES": "control-plane-bff,runtime-manager",
        }
    )
    sys.modules.pop("services.capital.main", None)
    module = importlib.import_module("services.capital.main")
    module = importlib.reload(module)
    from services.capital.risk_policy import load_risk_policy as _load_owner_risk_policy

    module.capital_guard._policy_loader = _load_owner_risk_policy

    client = TestClient(module.app)
    try:
        yield client, module, Path(tempdir)
    finally:
        for k, v in backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        sys.modules.pop("services.capital.main", None)


def _token(
    *,
    service: str,
    tenant_id: str,
    roles: list[str],
    actor_id: str = "actor-1",
) -> str:
    return encode_jwt_hs256(
        {
            "sub": service,
            "service": service,
            "roles": roles,
            "allowed_tenants": [tenant_id],
            "tenant_id": tenant_id,
            "delegated_actor_id": actor_id,
            "exp": int(time.time()) + 3600,
        },
        secret=JWT_SECRET,
    )


def _auth_headers(
    tenant_id: str,
    *,
    service: str = "control-plane-bff",
    roles: list[str] | None = None,
    actor_id: str = "actor-1",
) -> dict[str, str]:
    t = _token(
        service=service,
        tenant_id=tenant_id,
        roles=roles or ["capital.admin", "persona.admin", "operator", "approver", "admin"],
        actor_id=actor_id,
    )
    return {
        "Authorization": f"Bearer {t}",
        "X-Pantheon-Service": service,
        "X-Tenant-Id": tenant_id,
    }


def _seed_pool_and_binding(client: TestClient, tenant_id: str = "tenant-alpha"):
    headers = _auth_headers(tenant_id, service="control-plane-bff", actor_id="admin-1")
    # 1. Create pool
    pool_res = client.post(
        "/api/capital-pools",
        json={
            "actor_id": "admin-1",
            "actor_role": "capital.admin",
            "pool_id": "pool-alpha-1",
            "name": "Alpha Pool",
            "owner_id": "fund-alpha",
            "owner_type": "fund",
            "approval_decision_id": "approval-pool-create",
            "risk_policy_ref": "risk-main",
        },
        headers=headers,
    )
    assert pool_res.status_code == 201, pool_res.text

    # 2. Create binding
    bind_res = client.post(
        "/api/bindings",
        json={
            "actor_id": "admin-1",
            "actor_role": "persona.admin",
            "binding_id": "binding-alpha-1",
            "persona_id": "persona-alpha",
            "capital_pool_id": "pool-alpha-1",
            "capital_sleeve_id": "sleeve-1",
            "role": "live_owner",
            "allowed_deployment_scope": "paper",
        },
        headers=headers,
    )
    assert bind_res.status_code == 201, bind_res.text

    # 3. Activate binding
    act_res = client.post(
        "/api/bindings/binding-alpha-1/activate",
        json={
            "actor_id": "admin-1",
            "actor_role": "persona.admin",
            "approval_decision_id": "app-alpha-1",
        },
        headers=headers,
    )
    assert act_res.status_code == 200, act_res.text


def test_runtime_manager_read_pool_and_admissibility_succeeds(capital_reader_env):
    client, module, _ = capital_reader_env
    _seed_pool_and_binding(client, "tenant-alpha")

    rm_headers = _auth_headers(
        "tenant-alpha",
        service="runtime-manager",
        roles=["capital-reader"],
        actor_id="rm-actor",
    )

    # 1. Read capital pool
    res_pool = client.get("/api/capital-pools/pool-alpha-1", headers=rm_headers)
    assert res_pool.status_code == 200, res_pool.text
    pool_data = res_pool.json()
    assert pool_data["pool_id"] == "pool-alpha-1"
    assert pool_data["tenant_id"] == "tenant-alpha"
    assert pool_data["status"] == "active"

    # 2. Read bindings admissibility
    res_admissibility = client.get(
        "/api/bindings/admissibility",
        params={
            "persona_id": "persona-alpha",
            "capital_pool_id": "pool-alpha-1",
            "target_stage": "paper",
        },
        headers=rm_headers,
    )
    assert res_admissibility.status_code == 200, res_admissibility.text
    admissibility_data = res_admissibility.json()
    assert admissibility_data["permitted"] is True
    assert admissibility_data["binding_id"] == "binding-alpha-1"
    assert admissibility_data["capital_pool_id"] == "pool-alpha-1"

    # 3. Read binding by ID
    res_binding = client.get("/api/bindings/binding-alpha-1", headers=rm_headers)
    assert res_binding.status_code == 200, res_binding.text
    assert res_binding.json()["binding_id"] == "binding-alpha-1"


def test_runtime_manager_mutation_is_rejected(capital_reader_env):
    client, module, _ = capital_reader_env
    _seed_pool_and_binding(client, "tenant-alpha")

    rm_headers = _auth_headers(
        "tenant-alpha",
        service="runtime-manager",
        roles=["capital-reader", "capital.admin", "persona.admin"],
        actor_id="rm-actor",
    )

    # POST /api/capital-pools fails: caller service runtime-manager is not authorized for mutations
    res_create_pool = client.post(
        "/api/capital-pools",
        json={
            "actor_id": "rm-actor",
            "actor_role": "capital.admin",
            "pool_id": "pool-forbidden",
            "name": "Forbidden Pool",
            "owner_id": "fund",
            "owner_type": "fund",
            "approval_decision_id": "app",
        },
        headers=rm_headers,
    )
    assert res_create_pool.status_code == 403
    assert res_create_pool.json()["error"]["code"] == "ACTOR_SERVICE_FORBIDDEN"

    # POST /api/bindings fails
    res_create_bind = client.post(
        "/api/bindings",
        json={
            "actor_id": "rm-actor",
            "actor_role": "persona.admin",
            "binding_id": "bind-forbidden",
            "persona_id": "persona-forbidden",
            "capital_pool_id": "pool-alpha-1",
            "role": "live_owner",
            "allowed_deployment_scope": "paper",
        },
        headers=rm_headers,
    )
    assert res_create_bind.status_code == 403
    assert res_create_bind.json()["error"]["code"] == "ACTOR_SERVICE_FORBIDDEN"

    # PATCH status fails
    res_patch = client.patch(
        "/api/capital-pools/pool-alpha-1/status",
        json={"actor_id": "rm-actor", "actor_role": "capital.admin", "status": "suspended"},
        headers=rm_headers,
    )
    assert res_patch.status_code == 403
    assert res_patch.json()["error"]["code"] == "ACTOR_SERVICE_FORBIDDEN"


def test_unlisted_service_read_is_rejected(capital_reader_env):
    client, module, _ = capital_reader_env
    _seed_pool_and_binding(client, "tenant-alpha")

    unlisted_headers = _auth_headers(
        "tenant-alpha",
        service="unlisted-external-service",
        roles=["capital-reader"],
        actor_id="ext-actor",
    )

    res_get_pool = client.get("/api/capital-pools/pool-alpha-1", headers=unlisted_headers)
    assert res_get_pool.status_code == 403
    assert res_get_pool.json()["error"]["code"] == "ACTOR_SERVICE_FORBIDDEN"

    res_get_admissibility = client.get(
        "/api/bindings/admissibility",
        params={
            "persona_id": "persona-alpha",
            "capital_pool_id": "pool-alpha-1",
            "target_stage": "paper",
        },
        headers=unlisted_headers,
    )
    assert res_get_admissibility.status_code == 403
    assert res_get_admissibility.json()["error"]["code"] == "ACTOR_SERVICE_FORBIDDEN"


def test_cross_tenant_read_is_rejected(capital_reader_env):
    client, module, _ = capital_reader_env
    _seed_pool_and_binding(client, "tenant-alpha")

    rm_headers_beta = _auth_headers(
        "tenant-beta",
        service="runtime-manager",
        roles=["capital-reader"],
        actor_id="rm-actor",
    )

    # 1. Tenant beta cannot read tenant alpha's pool (returns 404)
    res_cross_pool = client.get("/api/capital-pools/pool-alpha-1", headers=rm_headers_beta)
    assert res_cross_pool.status_code == 404

    # 2. Tenant beta cannot read tenant alpha's bindings admissibility (returns 404)
    res_cross_admissibility = client.get(
        "/api/bindings/admissibility",
        params={
            "persona_id": "persona-alpha",
            "capital_pool_id": "pool-alpha-1",
            "target_stage": "paper",
        },
        headers=rm_headers_beta,
    )
    assert res_cross_admissibility.status_code == 404

    # 3. Requesting tenant-alpha explicitly when token is bound to tenant-beta fails with 403
    forged_headers = dict(rm_headers_beta, **{"X-Tenant-Id": "tenant-alpha"})
    res_forged = client.get("/api/capital-pools/pool-alpha-1", headers=forged_headers)
    assert res_forged.status_code == 403
    assert res_forged.json()["error"]["code"] == "TENANT_SCOPE_FORBIDDEN"


def test_isolated_run_deploy_authority_against_capital_app(capital_reader_env, monkeypatch):
    """
    Proves that a local isolated run of the deploy authority capital pool and
    admissibility proofs against the Capital app succeeds and no longer returns HTTP 400.
    """
    client, module, _ = capital_reader_env
    _seed_pool_and_binding(client, "tenant-alpha")

    # Load both as service-local modules so pytest isolates their shared
    # DeployAuthorityError class together across test files.
    services_dir = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(services_dir / "runtime-manager"))
    monkeypatch.syspath_prepend(str(services_dir / "deployment"))
    import deploy_authority as deploy_auth
    import outbox_consumer_worker as worker

    rm_token = _token(
        service="runtime-manager",
        tenant_id="tenant-alpha",
        roles=["capital-reader"],
        actor_id="rm-deploy-verifier",
    )
    monkeypatch.setenv("RUNTIME_MANAGER_CAPITAL_SERVICE_TOKEN", rm_token)
    monkeypatch.setenv("PANTHEON_DEPLOYMENT_TENANT_ID", "tenant-alpha")

    # Custom fetcher simulating deploy authority HTTP client calling Capital app TestClient
    def client_fetch(url: str, timeout: float, headers: Mapping[str, str] | None = None) -> Mapping[str, Any]:
        path_and_query = url.split("http://capital:8092", 1)[-1]
        response = client.get(path_and_query, headers=dict(headers or {}))
        if response.status_code >= 400:
            raise deploy_auth.DeployAuthorityError(f"HTTP {response.status_code}: {response.text}")
        return response.json()

    # Monkeypatch _fetch_json in deploy_authority
    monkeypatch.setattr(deploy_auth, "_fetch_json", client_fetch)

    # 1. Prove that without capital headers (raw unauthenticated fetch), Capital returns HTTP 400
    with pytest.raises(deploy_auth.DeployAuthorityError) as unauth_err:
        client_fetch("http://capital:8092/api/capital-pools/pool-alpha-1", 5.0, headers={})
    assert "HTTP 400" in str(unauth_err.value)

    # 2. Prove that with _capital_request_headers(), capital proofs against Capital app SUCCEED (no 400)
    capital_headers = deploy_auth._capital_request_headers("tenant-alpha")
    pool_proof = client_fetch("http://capital:8092/api/capital-pools/pool-alpha-1", 5.0, headers=capital_headers)
    assert pool_proof["pool_id"] == "pool-alpha-1"
    assert pool_proof["status"] == "active"

    admissibility_proof = client_fetch(
        "http://capital:8092/api/bindings/admissibility?persona_id=persona-alpha&capital_pool_id=pool-alpha-1&target_stage=paper",
        5.0,
        headers=capital_headers,
    )
    assert admissibility_proof["permitted"] is True
    assert admissibility_proof["binding_id"] == "binding-alpha-1"

    binding_proof = client_fetch(
        "http://capital:8092/api/bindings/binding-alpha-1",
        5.0,
        headers=capital_headers,
    )
    assert binding_proof["binding_id"] == "binding-alpha-1"
    assert binding_proof["status"] == "active"

    # 3. Regression: Invoke full verify_deploy_authorities through the real caller transport
    # (services/deployment/outbox_consumer_worker._fetch_authority_json) against the Capital app.
    monkeypatch.setenv("PANTHEON_CAPITAL_API_URL", "http://capital:8092")
    monkeypatch.setenv("DEPLOYMENT_API_URL", "http://deployment:8095")
    monkeypatch.setenv("PANTHEON_DEPLOYMENT_JWT_SECRET", "isolated-capital-plan-fixture")
    monkeypatch.setenv("PANTHEON_DEPLOYMENT_JWT_ISSUER", "isolated-issuer")
    monkeypatch.setenv("PANTHEON_DEPLOYMENT_JWT_AUDIENCE", "isolated-deployment")

    from services.registry.strategy_artifact import (
        BUILTIN_STRATEGY_ARTIFACT_PATHS,
        load_strategy_artifact_registration,
        strategy_artifact_checksum,
    )
    from services.governance.test_approval_authority import (
        SnapshotApprovalReader,
        approval_snapshot,
    )

    registration = load_strategy_artifact_registration(
        BUILTIN_STRATEGY_ARTIFACT_PATHS[0]
    )
    artifact = registration["strategy_artifact"]
    artifact_id = artifact["artifact_id"]

    def real_caller_open(self, req, *args, **kwargs):
        full_url = req.full_url
        if "http://capital:8092" in full_url:
            path_and_query = full_url.split("http://capital:8092", 1)[-1]
            response = client.get(path_and_query, headers=dict(req.headers))
            if response.status_code >= 400:
                raise urllib.error.HTTPError(
                    full_url, response.status_code, response.text, dict(response.headers), None
                )
            resp = MagicMock()
            resp.read.return_value = response.content
            resp.__enter__.return_value = resp
            return resp
        elif "http://deployment:8095" in full_url:
            plan_payload = {
                "plan_id": "plan-alpha-1",
                "status": "approved",
                "current_stage": "none",
                "target_stage": "paper",
                "artifact_id": artifact_id,
                "artifact_version": artifact["version"],
                "strategy_id": artifact["strategy_id"],
                "approval_decision_id": "appr-alpha-1",
                "capital_pool_id": "pool-alpha-1",
                "sponsor_persona_id": "persona-alpha",
                "persona_capital_binding_id": "binding-alpha-1",
                "persona_capital_binding_status": "active",
                "allowed_deployment_scope": "paper",
                "checksum": "checksum-alpha",
                "transition_type": "activate",
                "runtime_action": "start",
                "runtime_lifecycle": {"state": "active"},
                "scale": {"capital_scale_pct": 0.0},
                "rollback": {},
                "metadata": {"tenant_id": "tenant-alpha"},
            }
            resp = MagicMock()
            resp.read.return_value = json.dumps(plan_payload).encode("utf-8")
            resp.__enter__.return_value = resp
            return resp
        raise AssertionError(f"unexpected url: {full_url}")

    with patch("urllib.request.OpenerDirector.open", real_caller_open):
        # A) Prove that without capital token, the real caller transport returns HTTP 401/400
        with monkeypatch.context() as m:
            m.delenv("RUNTIME_MANAGER_CAPITAL_SERVICE_TOKEN", raising=False)
            m.delenv("DEPLOYMENT_CAPITAL_SERVICE_TOKEN", raising=False)
            with pytest.raises(deploy_auth.DeployAuthorityError) as caller_unauth_err:
                worker._fetch_authority_json("http://capital:8092/api/capital-pools/pool-alpha-1", 5.0)
            assert any(code in str(caller_unauth_err.value) for code in ("HTTP 400", "HTTP 401"))

        # B) Prove that with the scoped token, full verify_deploy_authorities passes
        registry_payload = {
            "entry": {
                "registry_id": artifact_id,
                "artifact_type": "execution_bundle",
                "strategy_id": artifact["strategy_id"],
                "version": artifact["version"],
                "artifact_state": "approved",
                "checksum": strategy_artifact_checksum(artifact),
                "approval_decision_id": "appr-alpha-1",
                "metadata": {"strategy_artifact": artifact},
            },
            "deployment_stage": "none",
        }

        approval_evidence = approval_snapshot(
            candidate_digest=registry_payload["entry"]["checksum"],
            decision_id="appr-alpha-1",
            decision_state="decided",
            decision="approved",
            target_type="registry_entry",
            target_id=artifact_id,
            target_version=artifact["version"],
            capital_pool_id="pool-alpha-1",
            persona_id="persona-alpha",
            tenant_id="tenant-alpha",
            actor_id="governance-reviewer",
            conditions=[],
            expires_at="2099-01-01T00:00:00Z",
            revoked_at=None,
        )
        from services.capital.risk_policy import load_risk_policy, risk_policy_digest

        owner_policy = load_risk_policy("risk-main")
        pool_activation_evidence = approval_snapshot(
            decision_id="approval-pool-create",
            decision_state="decided",
            decision="approved",
            target_type="capital_pool_activation",
            target_id="pool-alpha-1",
            target_version=pool_proof["approval_digest"],
            tenant_id="tenant-alpha",
            owner_user_id="proposer-1",
            actor_id="governance-reviewer",
            conditions=[],
            expires_at="2099-01-01T00:00:00Z",
            revoked_at=None,
            metadata={
                "subject": {
                    "pool_id": "pool-alpha-1",
                    "risk_direction": "increase",
                    "risk_policy_id": "risk-main",
                    "risk_policy_version": str(owner_policy["version"]),
                    "risk_policy_digest": risk_policy_digest(owner_policy),
                    "requested_risk": "low",
                },
                "approvals": [
                    {"actor_id": "reviewer-1", "actor_role": "governance_reviewer"},
                    {"actor_id": "reviewer-2", "actor_role": "governance_reviewer"},
                ],
            },
        )
        decisions_by_id = {
            "appr-alpha-1": approval_evidence,
            "approval-pool-create": pool_activation_evidence,
            "apv-capital-pool-pool-alpha-1": {
                **pool_activation_evidence,
                "decision_id": "apv-capital-pool-pool-alpha-1",
            },
        }
        approval_reader = SnapshotApprovalReader(decisions_by_id["appr-alpha-1"])
        orig_get = approval_reader.get

        def _get_decision(decision_id: str):
            snap = decisions_by_id.get(decision_id)
            if snap is not None:
                return SnapshotApprovalReader(snap).get(decision_id)
            return orig_get(decision_id)

        approval_reader.get = _get_decision  # type: ignore[method-assign]

        authority_report = deploy_auth.verify_deploy_authorities(
            request={
                "plan_id": "plan-alpha-1",
                "plan_status": "approved",
                "target_stage": "paper",
                "artifact_id": artifact_id,
                "artifact_version": artifact["version"],
                "strategy_id": artifact["strategy_id"],
                "approval_decision_id": "appr-alpha-1",
                "capital_pool_id": "pool-alpha-1",
                "sponsor_persona_id": "persona-alpha",
                "persona_capital_binding_id": "binding-alpha-1",
                "persona_capital_binding_status": "active",
                "allowed_deployment_scope": "paper",
            },
            deployment_base_url="http://deployment:8095",
            registry_base_url="http://registry:8087",
            governance_base_url="http://governance:8082",
            capital_base_url="http://capital:8092",
            approval_reader=approval_reader,
            registry_fetch_json=lambda url, timeout: registry_payload,
            fetch_json=worker._fetch_authority_json,
        )
        assert authority_report["status"] == "passed"
        assert authority_report["capital_pool_id"] == "pool-alpha-1"
        assert authority_report["sponsor_persona_id"] == "persona-alpha"
        assert authority_report["persona_capital_binding_id"] == "binding-alpha-1"
        assert authority_report["capital_pool_sha256"].startswith("sha256:")
        assert authority_report["capital_admissibility_sha256"].startswith("sha256:")
        assert authority_report["persona_capital_binding_sha256"].startswith("sha256:")

        # C) Prove fail-closed missing-ref behavior when the referenced owner policy is missing
        with monkeypatch.context() as m:
            empty_policy_dir = Path(os.environ["CAPITAL_DATA_DIR"]) / "empty_risk_policies"
            empty_policy_dir.mkdir(parents=True, exist_ok=True)
            m.setenv("CAPITAL_RISK_POLICY_DIR", str(empty_policy_dir))
            with pytest.raises(deploy_auth.DeployAuthorityError, match="risk_policy_missing"):
                deploy_auth.verify_deploy_authorities(
                    request={
                        "plan_id": "plan-alpha-1",
                        "plan_status": "approved",
                        "target_stage": "paper",
                        "artifact_id": artifact_id,
                        "artifact_version": artifact["version"],
                        "strategy_id": artifact["strategy_id"],
                        "approval_decision_id": "appr-alpha-1",
                        "capital_pool_id": "pool-alpha-1",
                        "sponsor_persona_id": "persona-alpha",
                        "persona_capital_binding_id": "binding-alpha-1",
                        "persona_capital_binding_status": "active",
                        "allowed_deployment_scope": "paper",
                    },
                    deployment_base_url="http://deployment:8095",
                    registry_base_url="http://registry:8087",
                    governance_base_url="http://governance:8082",
                    capital_base_url="http://capital:8092",
                    approval_reader=approval_reader,
                    registry_fetch_json=lambda url, timeout: registry_payload,
                    fetch_json=worker._fetch_authority_json,
                )


def test_evaluator_viewer_token_read_pool_and_admissibility_succeeds(capital_reader_env):
    """
    Validates that original evaluator token (viewer role, service=pantheon-dev-persona-evaluator-bff-reader)
    forwarded through control-plane-bff succeeds for GET pool and bindings admissibility on its tenant.
    """
    client, module, _ = capital_reader_env
    _seed_pool_and_binding(client, "tenant-alpha")

    evaluator_token = encode_jwt_hs256(
        {
            "sub": "pantheon-dev-persona-evaluator-bff-reader",
            "service": "pantheon-dev-persona-evaluator-bff-reader",
            "roles": ["viewer"],
            "allowed_tenants": ["tenant-alpha"],
            "tenant_id": "tenant-alpha",
            "scope": "pantheon:dev-owner-read",
            "exp": int(time.time()) + 3600,
        },
        secret=JWT_SECRET,
    )
    evaluator_headers = {
        "Authorization": f"Bearer {evaluator_token}",
        "X-Pantheon-Service": "control-plane-bff",
        "X-Tenant-Id": "tenant-alpha",
    }

    # 1. Read capital pool succeeds
    res_pool = client.get("/api/capital-pools/pool-alpha-1", headers=evaluator_headers)
    assert res_pool.status_code == 200, res_pool.text
    pool_data = res_pool.json()
    assert pool_data["pool_id"] == "pool-alpha-1"
    assert pool_data["tenant_id"] == "tenant-alpha"
    assert pool_data["status"] == "active"

    # 2. Read bindings admissibility succeeds
    res_admissibility = client.get(
        "/api/bindings/admissibility",
        params={
            "persona_id": "persona-alpha",
            "capital_pool_id": "pool-alpha-1",
            "target_stage": "paper",
        },
        headers=evaluator_headers,
    )
    assert res_admissibility.status_code == 200, res_admissibility.text
    admissibility_data = res_admissibility.json()
    assert admissibility_data["permitted"] is True
    assert admissibility_data["binding_id"] == "binding-alpha-1"

    # 3. Read binding by ID succeeds
    res_binding = client.get("/api/bindings/binding-alpha-1", headers=evaluator_headers)
    assert res_binding.status_code == 200, res_binding.text
    assert res_binding.json()["binding_id"] == "binding-alpha-1"

    # 4. Cross-tenant read is rejected
    cross_headers = dict(evaluator_headers, **{"X-Tenant-Id": "tenant-beta"})
    res_cross = client.get("/api/capital-pools/pool-alpha-1", headers=cross_headers)
    assert res_cross.status_code == 403
    assert res_cross.json()["error"]["code"] == "TENANT_SCOPE_FORBIDDEN"


def test_evaluator_viewer_token_mutation_is_rejected(capital_reader_env):
    """
    Validates that evaluator viewer token attempting any mutation is denied with 403.
    Service mismatch (pantheon-dev-persona-evaluator-bff-reader != control-plane-bff on mutation)
    and viewer role lack of mutation privilege prevent write effects.
    """
    client, module, _ = capital_reader_env
    _seed_pool_and_binding(client, "tenant-alpha")

    evaluator_token = encode_jwt_hs256(
        {
            "sub": "pantheon-dev-persona-evaluator-bff-reader",
            "service": "pantheon-dev-persona-evaluator-bff-reader",
            "roles": ["viewer"],
            "allowed_tenants": ["tenant-alpha"],
            "tenant_id": "tenant-alpha",
            "scope": "pantheon:dev-owner-read",
            "exp": int(time.time()) + 3600,
        },
        secret=JWT_SECRET,
    )
    evaluator_headers = {
        "Authorization": f"Bearer {evaluator_token}",
        "X-Pantheon-Service": "control-plane-bff",
        "X-Tenant-Id": "tenant-alpha",
    }

    # POST /api/capital-pools is rejected
    res_post_pool = client.post(
        "/api/capital-pools",
        json={
            "actor_id": "pantheon-dev-persona-evaluator-bff-reader",
            "actor_role": "viewer",
            "pool_id": "pool-evaluator-forbidden",
            "name": "Forbidden Pool",
            "owner_id": "fund",
            "owner_type": "fund",
            "approval_decision_id": "app",
        },
        headers=evaluator_headers,
    )
    assert res_post_pool.status_code == 403
    assert res_post_pool.json()["error"]["code"] == "ACTOR_SERVICE_MISMATCH"

    # POST /api/bindings is rejected
    res_post_bind = client.post(
        "/api/bindings",
        json={
            "actor_id": "pantheon-dev-persona-evaluator-bff-reader",
            "actor_role": "viewer",
            "binding_id": "bind-evaluator-forbidden",
            "persona_id": "persona-evaluator",
            "capital_pool_id": "pool-alpha-1",
            "role": "live_owner",
            "allowed_deployment_scope": "paper",
        },
        headers=evaluator_headers,
    )
    assert res_post_bind.status_code == 403
    assert res_post_bind.json()["error"]["code"] == "ACTOR_SERVICE_MISMATCH"


def test_forwarded_user_jwt_mutation_service_mismatch_denied(capital_reader_env):
    """
    Validates that:
    1. An arbitrary user JWT (sub='operator-alice', no service claim matching control-plane-bff)
       cannot set X-Pantheon-Service: control-plane-bff on mutations; it is rejected with ACTOR_SERVICE_MISMATCH.
    2. A token with an explicit mismatched service claim is rejected with ACTOR_SERVICE_MISMATCH.
    """
    client, module, _ = capital_reader_env
    _seed_pool_and_binding(client, "tenant-alpha")

    # 1. Ordinary user JWT without service claim matching control-plane-bff is rejected for mutations
    user_token = encode_jwt_hs256(
        {
            "sub": "operator-alice",
            "roles": ["operator", "capital.admin"],
            "allowed_tenants": ["tenant-alpha"],
            "tenant_id": "tenant-alpha",
            "exp": int(time.time()) + 3600,
        },
        secret=JWT_SECRET,
    )
    user_headers = {
        "Authorization": f"Bearer {user_token}",
        "X-Pantheon-Service": "control-plane-bff",
        "X-Tenant-Id": "tenant-alpha",
    }

    res_user_pool = client.post(
        "/api/capital-pools",
        json={
            "actor_id": "operator-alice",
            "actor_role": "capital.admin",
            "pool_id": "pool-alice-1",
            "name": "Alice Pool",
            "owner_id": "fund-alice",
            "owner_type": "fund",
            "approval_decision_id": "appr-alice",
            "risk_policy_ref": "risk-alice",
        },
        headers=user_headers,
    )
    assert res_user_pool.status_code == 403
    assert res_user_pool.json()["error"]["code"] == "ACTOR_SERVICE_MISMATCH"

    # 2. Service JWT with explicit mismatched service claim
    mismatched_service_token = encode_jwt_hs256(
        {
            "sub": "rogue-service",
            "service": "rogue-service",
            "roles": ["operator", "capital.admin"],
            "allowed_tenants": ["tenant-alpha"],
            "tenant_id": "tenant-alpha",
            "exp": int(time.time()) + 3600,
        },
        secret=JWT_SECRET,
    )
    mismatched_headers = {
        "Authorization": f"Bearer {mismatched_service_token}",
        "X-Pantheon-Service": "control-plane-bff",
        "X-Tenant-Id": "tenant-alpha",
    }
    res_mismatched = client.post(
        "/api/capital-pools",
        json={
            "actor_id": "rogue-service",
            "actor_role": "capital.admin",
            "pool_id": "pool-rogue-1",
            "name": "Rogue Pool",
            "owner_id": "fund-rogue",
            "owner_type": "fund",
            "approval_decision_id": "appr-rogue",
        },
        headers=mismatched_headers,
    )
    assert res_mismatched.status_code == 403
    assert res_mismatched.json()["error"]["code"] == "ACTOR_SERVICE_MISMATCH"

