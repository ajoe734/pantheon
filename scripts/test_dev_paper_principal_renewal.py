"""Synthetic rotation and wiring proof, never hosted credentials or approvals."""
import os
from pathlib import Path
import subprocess

import pytest
import yaml

from scripts.issue_dev_paper_principals import (
    CONSUMER_FILES, REFRESH_SECONDS, TTL_SECONDS, healthy_files, refresh_files, revoke_files,
)
from scripts.test_issue_dev_paper_principals import NOW, configured, verify
from services.service_token_file import configured_dev_paper_grant_enabled, configured_service_token


def test_atomic_rotation_keeps_every_consumer_alive_beyond_original_expiry(tmp_path):
    env = configured()
    refresh_files(tmp_path, env, now=NOW)
    previous = {}
    for consumer, variables in CONSUMER_FILES.items():
        for variable in variables:
            path = tmp_path / consumer / variable
            source = {variable + "_FILE": str(path), variable: "stale-env-must-not-win"}
            previous[variable] = configured_service_token(variable, source)
            assert path.stat().st_mode & 0o777 == 0o600
    assert healthy_files(tmp_path, env, now=NOW + 1)
    assert not healthy_files(tmp_path, env, now=NOW + TTL_SECONDS - REFRESH_SECONDS)
    renewed_at = NOW + TTL_SECONDS - REFRESH_SECONDS
    refresh_files(tmp_path, env, now=renewed_at)
    assert healthy_files(tmp_path, env, now=NOW + TTL_SECONDS + 1)
    for consumer, variables in CONSUMER_FILES.items():
        for variable in variables:
            value = configured_service_token(variable, {variable + "_FILE": str(tmp_path / consumer / variable)})
            assert value != previous[variable]
            claims = verify(value, now=NOW + TTL_SECONDS + 1)
            assert claims["exp"] == renewed_at + TTL_SECONDS
    # Refresh does not read/write business ApprovalDecisions or owner DBs.
    assert {p.name for p in tmp_path.iterdir()} == set(CONSUMER_FILES)


def test_unauthorized_renewal_preserves_still_valid_existing_tokens(tmp_path):
    env = configured()
    refresh_files(tmp_path, env, now=NOW)
    old = {p: p.read_bytes() for p in tmp_path.rglob("*_SERVICE_TOKEN")}
    with pytest.raises(ValueError):
        refresh_files(tmp_path, {**env, "PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED": "false"}, now=NOW + 1)
    assert all(p.read_bytes() == data for p, data in old.items())


def test_explicit_withdrawal_denies_captured_principal_and_removes_only_fixed_files(tmp_path):
    from types import SimpleNamespace
    from services.governance.paper_approval_scope import resolve_dev_paper_grant, PaperApprovalDenied
    env = configured()
    refresh_files(tmp_path, env, now=NOW)
    grant_env = {"GOVERNANCE_DEV_PAPER_GRANT_FILE": str(tmp_path / "governance/grant")}
    from services.governance.paper_approval_scope import configured_persona_lifecycle_grant
    from scripts.issue_dev_paper_principals import ENROLLMENT_PROPOSER_SUBJECT
    # The issued grant content carries the explicit paper-ladder widening naming the proposer.
    widening = configured_persona_lifecycle_grant(grant_env)
    assert widening is not None and widening.proposer_subject == ENROLLMENT_PROPOSER_SUBJECT
    unrelated = tmp_path / "governance/unrelated-audit-note"
    unrelated.write_text("keep")
    captured = (tmp_path / "operator-bff/PANTHEON_PERSONA_GOVERNANCE_SERVICE_TOKEN").read_text()
    claims = verify(captured)
    context = SimpleNamespace(actor_id=claims["sub"], claims=claims,
                              roles=frozenset(claims["roles"]), token_kind="jwt")
    owner_env = {**env, **grant_env, "GOVERNANCE_DEV_PAPER_APPROVAL_ENABLED": "true"}
    assert resolve_dev_paper_grant(context, env=owner_env) is not None
    revoked_env = {**env, "PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED": "false"}
    revoke_files(tmp_path, revoked_env)
    assert verify(captured)["sub"] == "pantheon-dev-paper-provisioner"  # JWT expiry alone is insufficient.
    assert not configured_dev_paper_grant_enabled(grant_env)
    with pytest.raises(PaperApprovalDenied):
        resolve_dev_paper_grant(context, env=owner_env)
    assert not healthy_files(tmp_path, env, now=NOW + 1)
    assert not list(tmp_path.rglob("*_SERVICE_TOKEN"))
    assert unrelated.read_text() == "keep"
    revoke_files(tmp_path, revoked_env)  # safe replay
    with pytest.raises(ValueError):
        refresh_files(tmp_path, revoked_env, now=NOW + 2)
    assert not configured_dev_paper_grant_enabled(grant_env)


@pytest.mark.parametrize("domain", ["deployment", "registry", "runtime_manager", "paper_registry"])
def test_cached_owner_reader_reads_rotated_file_at_every_get(tmp_path, monkeypatch, domain):
    from types import SimpleNamespace
    from urllib.error import URLError
    from services.governance.approval_authority import configured_approval_reader, ApprovalUnavailable
    from services.governance.paper_approval_scope import configured_paper_registry_reader, PaperCandidateUnavailable
    variable = "GOVERNANCE_REGISTRY_SERVICE_TOKEN" if domain == "paper_registry" else domain.upper() + "_GOVERNANCE_SERVICE_TOKEN"
    consumer = {"deployment": "deployment", "registry": "registry", "runtime_manager": "runtime-manager", "paper_registry": "governance"}[domain]
    env = configured()
    refresh_files(tmp_path, env, now=NOW)
    monkeypatch.setenv(variable + "_FILE", str(tmp_path / consumer / variable))
    monkeypatch.setenv(variable, "old-env-must-not-win")
    if domain == "paper_registry":
        monkeypatch.setenv("GOVERNANCE_REGISTRY_BASE_URL", "http://isolated-owner")
        reader = configured_paper_registry_reader()
        get = reader.get_entry_view
    else:
        reader = configured_approval_reader(domain, base_url="http://isolated-owner")
        get = reader.get
    observed = []

    def disconnected(request, **kwargs):
        observed.append(request.get_header("Authorization"))
        raise URLError("isolated transport deliberately disconnected")

    reader._opener = SimpleNamespace(open=disconnected)
    for issued in [NOW, NOW + REFRESH_SECONDS]:
        refresh_files(tmp_path, env, now=issued)
        with pytest.raises((ApprovalUnavailable, PaperCandidateUnavailable)):
            get("isolated-record")
    assert len(set(observed)) == 2
    assert all("old-env" not in value for value in observed)
    (tmp_path / consumer / variable).unlink()
    with pytest.raises((ApprovalUnavailable, PaperCandidateUnavailable)):
        get("isolated-record")
    assert len(observed) == 2  # missing file prevented any attempted owner request.


@pytest.mark.parametrize("failure", ["missing", "empty", "world-readable", "symlink", "directory", "malformed"])
def test_configured_file_failure_never_uses_environment_fallback(tmp_path, failure):
    path = tmp_path / "credential"
    if failure not in ("missing", "directory"):
        path.write_text("" if failure == "empty" else "invalid token" if failure == "malformed" else "synthetic")
        path.chmod(0o644 if failure == "world-readable" else 0o600)
    if failure == "directory":
        path.mkdir()
    if failure == "symlink":
        path = tmp_path / "link"
        path.symlink_to(tmp_path / "credential")
    with pytest.raises(RuntimeError, match="credential unavailable"):
        configured_service_token("TEST_SERVICE_TOKEN", {"TEST_SERVICE_TOKEN_FILE": str(path), "TEST_SERVICE_TOKEN": "old"})


def test_compose_limits_issuer_and_mounts_each_reader_read_only():
    root = Path(__file__).resolve().parents[1]
    compose = yaml.safe_load((root / "docker-compose.yml").read_text())
    services = compose["services"]
    issuer = services["dev-paper-principal-issuer"]
    assert issuer["network_mode"] == "none"
    assert issuer["read_only"] is True and issuer["cap_drop"] == ["ALL"]
    assert issuer["profiles"] == ["dev-paper-principals"]
    assert not issuer.get("privileged") and not issuer.get("ports")
    source_volumes = {v.split(":")[1].split("/")[-1]: v.split(":")[0] for v in issuer["volumes"]}
    # A consumer directory normally carries the name of its one service. The
    # paper capital reader directory is shared by exactly these two services.
    shared_consumers = {"paper-capital-reader": ("paper-signal-producer", "paper-fleet-reconciler"),
                        "paper-registry-reader": ("paper-fleet-reconciler",)}
    for consumer, variables in CONSUMER_FILES.items():
        for service in shared_consumers.get(consumer, (consumer,)):
            mounts = services[service]["volumes"]
            root = "/run/pantheon-registry-read" if consumer == "paper-registry-reader" else "/run/pantheon-principals"
            assert source_volumes[consumer] + ":" + root + ":ro" in mounts
            for variable in variables:
                assert variable + "_FILE" in services[service]["environment"]
    outbox = services["deployment-outbox-consumer"]
    assert source_volumes["deployment"] + ":/run/pantheon-principals:ro" in outbox["volumes"]
    assert outbox["environment"]["RUNTIME_MANAGER_REGISTRY_SERVICE_TOKEN_FILE"] == "${DEPLOYMENT_REGISTRY_SERVICE_TOKEN_FILE:-}"
    assert outbox["environment"]["RUNTIME_MANAGER_GOVERNANCE_SERVICE_TOKEN_FILE"] == "${DEPLOYMENT_GOVERNANCE_SERVICE_TOKEN_FILE:-}"
    assert all("sock" not in v for v in issuer["volumes"])


def test_exact_predecessor_without_issuer_keeps_restore_compatibility(tmp_path):
    root = Path(__file__).resolve().parents[1]
    source = (root / "scripts/deploy_nonprod_vm.sh").read_text()
    function = source.split("prepare_dev_paper_principals() {", 1)[1].split("\nstart_dev_paper_principal_issuer()", 1)[0]
    script = "info() { :; }\nprepare_dev_paper_principals() {" + function
    script += "\nprepare_dev_paper_principals\n[[ $DEV_PAPER_PRINCIPALS_SUPPORTED == false ]]\n"
    result = subprocess.run(["bash", "-eu", "-c", script], cwd=tmp_path, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("component,adopted,expected", [("root", True, 1), ("root", False, 0), ("bff", True, 0)])
def test_old_full_owner_downgrade_is_blocked_but_exact_bff_restore_is_allowed(tmp_path, component, adopted, expected):
    root = Path(__file__).resolve().parents[1]
    source = (root / "scripts/deploy_nonprod_vm.sh").read_text()
    function = source.split("prepare_dev_paper_principals() {", 1)[1].split("\nstart_dev_paper_principal_issuer()", 1)[0]
    # Stub only the read-only fixed-volume existence check, never actual Docker.
    script = f"info() {{ :; }}\ndocker() {{ return {0 if adopted else 1}; }}\n"
    script += "prepare_dev_paper_principals() {" + function + "\nprepare_dev_paper_principals\n"
    result = subprocess.run(["bash", "-eu", "-c", script], cwd=tmp_path,
                            env={**os.environ, "PANTHEON_DEPLOY_COMPONENT": component},
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == expected, result.stderr


def test_distillation_and_alpha_replication_worker_rotation_and_revocation(tmp_path) -> None:
    env = configured()
    refresh_files(tmp_path, env, now=NOW)

    distill_file = tmp_path / "strategy-distillation-worker" / "DISTILLATION_REGISTRY_SERVICE_TOKEN"
    alpha_file = tmp_path / "alpha-replication-worker" / "ALPHA_REPLICATION_REGISTRY_SERVICE_TOKEN"

    assert distill_file.exists() and distill_file.stat().st_mode & 0o777 == 0o600
    assert alpha_file.exists() and alpha_file.stat().st_mode & 0o777 == 0o600

    token_distill_1 = configured_service_token("DISTILLATION_REGISTRY_SERVICE_TOKEN", {"DISTILLATION_REGISTRY_SERVICE_TOKEN_FILE": str(distill_file)})
    token_alpha_1 = configured_service_token("ALPHA_REPLICATION_REGISTRY_SERVICE_TOKEN", {"ALPHA_REPLICATION_REGISTRY_SERVICE_TOKEN_FILE": str(alpha_file)})

    claims_distill = verify(token_distill_1)
    assert claims_distill["sub"] == "pantheon-dev-distillation-registry-writer"
    assert claims_distill["roles"] == ["registry-writer"]
    assert claims_distill["scope"] == "pantheon:dev-owner-write"
    assert claims_distill["tenant_id"] == "tenant-dev"

    claims_alpha = verify(token_alpha_1)
    assert claims_alpha["sub"] == "pantheon-dev-alpha-replication-registry-reader"
    assert claims_alpha["roles"] == ["registry-reader"]
    assert claims_alpha["scope"] == "pantheon:dev-owner-read"
    assert claims_alpha["tenant_id"] == "tenant-dev"

    # Rotation: refresh writes new credentials with next timestamp
    refresh_files(tmp_path, env, now=NOW + REFRESH_SECONDS)
    token_distill_2 = configured_service_token("DISTILLATION_REGISTRY_SERVICE_TOKEN", {"DISTILLATION_REGISTRY_SERVICE_TOKEN_FILE": str(distill_file)})
    token_alpha_2 = configured_service_token("ALPHA_REPLICATION_REGISTRY_SERVICE_TOKEN", {"ALPHA_REPLICATION_REGISTRY_SERVICE_TOKEN_FILE": str(alpha_file)})

    assert token_distill_2 != token_distill_1
    assert token_alpha_2 != token_alpha_1

    # Revocation removes credential files and fails closed
    revoked_env = {**env, "PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED": "false"}
    revoke_files(tmp_path, revoked_env)

    assert not distill_file.exists()
    assert not alpha_file.exists()

    with pytest.raises(RuntimeError):
        configured_service_token("DISTILLATION_REGISTRY_SERVICE_TOKEN", {"DISTILLATION_REGISTRY_SERVICE_TOKEN_FILE": str(distill_file)})

    with pytest.raises(RuntimeError):
        configured_service_token("ALPHA_REPLICATION_REGISTRY_SERVICE_TOKEN", {"ALPHA_REPLICATION_REGISTRY_SERVICE_TOKEN_FILE": str(alpha_file)})


def test_evolution_owner_read_files_rotate_and_are_removed_on_withdrawal(tmp_path):
    env = configured()
    names = ("EVOLUTION_REGISTRY_SERVICE_TOKEN", "EVOLUTION_PERSONA_SERVICE_TOKEN")
    refresh_files(tmp_path, env, now=NOW)
    before = {n: (tmp_path / "evolution" / n).read_text() for n in names}
    refresh_files(tmp_path, env, now=NOW + REFRESH_SECONDS)
    for name in names:
        renewed = (tmp_path / "evolution" / name).read_text()
        assert renewed != before[name]
        assert verify(renewed, now=NOW + REFRESH_SECONDS + 1)["sub"].startswith("pantheon-dev-evolution-")
    revoke_files(tmp_path, {**env, "PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED": "false"})
    assert not any((tmp_path / "evolution" / n).exists() for n in names)


def test_paper_capital_reader_directory_is_issued_renewed_and_capital_only(tmp_path):
    consumer = "paper-capital-reader"
    assert CONSUMER_FILES[consumer] == ("DEPLOYMENT_CAPITAL_SERVICE_TOKEN",)
    deployment = set(CONSUMER_FILES["deployment"])
    assert deployment - set(CONSUMER_FILES[consumer])  # deployment keeps governance/registry
    env = configured()
    refresh_files(tmp_path, env, now=NOW)
    directory = tmp_path / consumer
    assert sorted(p.name for p in directory.iterdir()) == ["DEPLOYMENT_CAPITAL_SERVICE_TOKEN"]
    assert CONSUMER_FILES["paper-registry-reader"] == ("PAPER_RUNTIME_REGISTRY_READ_TOKEN",)
    registry = verify((tmp_path / "paper-registry-reader" / "PAPER_RUNTIME_REGISTRY_READ_TOKEN").read_text())
    assert registry["roles"] == ["registry-reader"] and registry["sub"] == "pantheon-dev-paper-runtime-registry-reader"
    assert registry["allowed_tenants"] == ["tenant-dev"]
    path = directory / "DEPLOYMENT_CAPITAL_SERVICE_TOKEN"
    first = configured_service_token("DEPLOYMENT_CAPITAL_SERVICE_TOKEN", {"DEPLOYMENT_CAPITAL_SERVICE_TOKEN_FILE": str(path)})
    claims = verify(first)
    assert claims["sub"] == "runtime-manager" and claims["roles"] == ["capital-reader"]
    assert 0 < claims["exp"] - claims["iat"] <= TTL_SECONDS
    assert path.stat().st_mode & 0o777 == 0o600
    # Same renewal headroom rule as every other consumer: inside the window it is unhealthy.
    assert healthy_files(tmp_path, env, now=NOW + 1)
    assert not healthy_files(tmp_path, env, now=NOW + TTL_SECONDS - REFRESH_SECONDS)
    renewed_at = NOW + TTL_SECONDS - REFRESH_SECONDS
    refresh_files(tmp_path, env, now=renewed_at)
    second = configured_service_token("DEPLOYMENT_CAPITAL_SERVICE_TOKEN", {"DEPLOYMENT_CAPITAL_SERVICE_TOKEN_FILE": str(path)})
    assert second != first
    assert verify(second, now=NOW + TTL_SECONDS + 1)["exp"] == renewed_at + TTL_SECONDS
    assert healthy_files(tmp_path, env, now=NOW + TTL_SECONDS + 1)
    # Withdrawal removes only the fixed file in this directory.
    revoke_files(tmp_path, {**env, "PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED": "false"})
    assert not path.exists()


def test_governance_binding_reader_files_rotate_and_are_removed_on_withdrawal(tmp_path):
    env = configured()
    names = ("GOVERNANCE_CAPITAL_SERVICE_TOKEN", "GOVERNANCE_RUNTIME_MANAGER_SERVICE_TOKEN")
    refresh_files(tmp_path, env, now=NOW)
    before = {n: (tmp_path / "governance" / n).read_text() for n in names}
    assert healthy_files(tmp_path, env, now=NOW + 1)
    refresh_files(tmp_path, env, now=NOW + REFRESH_SECONDS)
    for name in names:
        renewed = (tmp_path / "governance" / name).read_text()
        assert renewed != before[name]
        assert verify(renewed, now=NOW + REFRESH_SECONDS + 1)["sub"].startswith("pantheon-dev-governance-")
        assert configured_service_token(name, {name + "_FILE": str(tmp_path / "governance" / name)}) == renewed
    revoke_files(tmp_path, {**env, "PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED": "false"})
    assert not any((tmp_path / "governance" / n).exists() for n in names)
    assert (tmp_path / "governance" / "grant").read_text() == "revoked"


def test_search_reader_grant_claims_are_checked_by_healthy_files_and_reach_consultation(tmp_path):
    import base64
    import json as _json
    from scripts.issue_dev_paper_principals import SEARCH_ENTITLEMENTS, SEARCH_LICENSE_SCOPES, issue_environment
    env = configured()
    refresh_files(tmp_path, env, now=NOW)
    variable = "PERSONA_SEARCH_SERVICE_TOKEN"
    claims_of = lambda path: _json.loads(base64.urlsafe_b64decode(
        path.read_text().split(".")[1] + "=="))
    # Both consumers (persona daily cycle, consultation-svc meetings) get the same granted claims.
    for consumer in ("persona", "consultation-svc"):
        claims = claims_of(tmp_path / consumer / variable)
        assert claims["license_scopes"] == SEARCH_LICENSE_SCOPES and claims["entitlements"] == SEARCH_ENTITLEMENTS
    assert healthy_files(tmp_path, env, now=NOW + 1)
    # A file issued before the grant (no claims) is not healthy, so the next pass reissues it.
    values = issue_environment(env, now=NOW)
    legacy = issue_environment(env, now=NOW)  # fresh token, then strip the grant claims by re-signing
    import hashlib, hmac
    secret = env["PANTHEON_DEV_BFF_JWT_SECRET"].strip().encode()
    header, payload, _ = values[variable].split(".")
    decoded = _json.loads(base64.urlsafe_b64decode(payload + "=="))
    decoded.pop("license_scopes"); decoded.pop("entitlements")
    enc = lambda raw: base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    new_payload = enc(_json.dumps(decoded, sort_keys=True, separators=(",", ":")).encode())
    sig = enc(hmac.new(secret, (header + "." + new_payload).encode(), hashlib.sha256).digest())
    path = tmp_path / "consultation-svc" / variable
    path.write_text(header + "." + new_payload + "." + sig)
    path.chmod(0o600)
    assert not healthy_files(tmp_path, env, now=NOW + 1)
    refresh_files(tmp_path, env, now=NOW + 2)
    assert healthy_files(tmp_path, env, now=NOW + 3)
    assert legacy  # keep the fresh issuance referenced


def test_consultation_svc_search_token_is_the_rotating_file_not_the_env_value():
    compose = yaml.safe_load(Path("docker-compose.yml").read_text())
    environment = compose["services"]["consultation-svc"]["environment"]
    assert environment["PANTHEON_SEARCH_SERVICE_TOKEN_FILE"].endswith("/run/pantheon-principals/PERSONA_SEARCH_SERVICE_TOKEN}")
    assert environment["PERSONA_SEARCH_SERVICE_TOKEN_FILE"].endswith("/run/pantheon-principals/PERSONA_SEARCH_SERVICE_TOKEN}")
    # configured_service_token prefers the file over the deploy-written env value.
    assert "dev-paper-consultation-tokens:/run/pantheon-principals:ro" in compose["services"]["consultation-svc"]["volumes"]


def test_research_orchestrator_governance_token_files_issue_rotate_and_withdraw(tmp_path):
    """TEMPLATE-PASS-GOVERNANCE-WIRING-20261210: issue, renewal and withdrawal cover the orchestrator's two governance files."""
    env = configured()
    names = ("RESEARCH_GOVERNANCE_PROPOSER_TOKEN", "RESEARCH_GOVERNANCE_GATE_TOKEN")
    refresh_files(tmp_path, env, now=NOW)
    before = {}
    for name in names:
        orch_path = tmp_path / "research-orchestrator-svc" / name
        alpha_path = tmp_path / "alpha-replication-worker" / name
        assert orch_path.exists() and orch_path.stat().st_mode & 0o777 == 0o600
        tok = configured_service_token(name, {name + "_FILE": str(orch_path), name: "stale-env-must-not-win"})
        before[name] = tok
        orch_claims = verify(tok)
        alpha_claims = verify(alpha_path.read_text())
        # Same dev-paper subjects, roles and scopes alpha-replication-worker already uses.
        for key in ("sub", "service", "roles", "scope", "tenant_id", "allowed_tenants"):
            assert orch_claims[key] == alpha_claims[key]

    assert healthy_files(tmp_path, env, now=NOW + 1)
    assert not healthy_files(tmp_path, env, now=NOW + TTL_SECONDS - REFRESH_SECONDS)
    renewed_at = NOW + TTL_SECONDS - REFRESH_SECONDS
    refresh_files(tmp_path, env, now=renewed_at)
    assert healthy_files(tmp_path, env, now=NOW + TTL_SECONDS + 1)
    for name in names:
        orch_path = tmp_path / "research-orchestrator-svc" / name
        renewed = configured_service_token(name, {name + "_FILE": str(orch_path)})
        assert renewed != before[name]
        assert verify(renewed, now=NOW + TTL_SECONDS + 1)["exp"] == renewed_at + TTL_SECONDS

    # Withdrawal removes both files and request-time reads fail closed.
    revoke_files(tmp_path, {**env, "PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED": "false"})
    for name in names:
        orch_path = tmp_path / "research-orchestrator-svc" / name
        assert not orch_path.exists()
        with pytest.raises(RuntimeError, match="credential unavailable"):
            configured_service_token(name, {name + "_FILE": str(orch_path), name: "stale-env-must-not-win"})
