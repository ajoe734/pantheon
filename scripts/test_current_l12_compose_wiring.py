"""Focused acceptance for the current twelve-loop Compose owner wiring.

This suite is intentionally structural: component tasks own runtime behavior,
while this task owns the single root ``docker-compose.yml`` composition.  The
tests verify that default rendering activates the canonical controllers, uses
credentials accepted by the existing authority contracts, and points health
monitoring at real service routes instead of guessed paths.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

from services.runtime_auth_inbound import validate_request_auth


ROOT = Path(__file__).resolve().parents[1]
COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
SERVICES = COMPOSE["services"]


def _default(interpolation: str) -> str:
    """Return the default from one required ``${NAME:-default}`` expression."""

    assert interpolation.startswith("${") and interpolation.endswith("}")
    _name, separator, value = interpolation[2:-1].partition(":-")
    assert separator == ":-"
    return value


def _env(service: str) -> dict[str, str]:
    environment = SERVICES[service].get("environment") or {}
    assert isinstance(environment, dict)
    return environment


def test_source_controller_is_the_single_default_durable_owner() -> None:
    owner = SERVICES["source-ingest-scheduler"]

    assert set(owner.get("profiles", [])) == {"root", "workers"}
    assert (
        owner["restart"]
        == "${SOURCE_INGEST_CONTROLLER_RESTART_POLICY:-unless-stopped}"
    )
    assert owner["stop_grace_period"] == "30s"
    assert owner["command"] == [
        "python",
        "-m",
        "services.source_ingestion.controller_worker",
    ]
    assert (
        owner["environment"]["SOURCE_INGEST_CONTROLLER_MODE"]
        == "${SOURCE_INGEST_CONTROLLER_MODE:-reconcile_only}"
    )
    assert (
        owner["environment"]["SOURCE_INGEST_CONTROLLER_TRUTH_LEVEL"]
        == "${SOURCE_INGEST_CONTROLLER_TRUTH_LEVEL:-scheduled_tick}"
    )
    assert (
        owner["environment"]["SOURCE_INGEST_CONTROLLER_MAX_TICKS"]
        == "${SOURCE_INGEST_CONTROLLER_MAX_TICKS:-0}"
    )

    matching_commands = [
        name
        for name, service in SERVICES.items()
        if service.get("command") == owner["command"]
    ]
    assert matching_commands == ["source-ingest-scheduler"]

    # A bounded run remains an explicit override of this same service:
    # docker compose run --rm -e SOURCE_INGEST_CONTROLLER_MAX_TICKS=1 ...
    assert "SOURCE_INGEST_CONTROLLER_MAX_TICKS" in owner["environment"]


def test_teaching_worker_and_agora_service_boundaries_are_exact() -> None:
    teaching_api = _env("training-session-svc")
    teaching_worker = _env("training-session-preview-worker")
    # No published fixture token: the worker reads the issuer-written principal file.
    assert "TRAINING_SESSION_WORKER_TOKEN" not in teaching_worker
    assert _default(teaching_worker["TRAINING_SESSION_WORKER_TOKEN_FILE"]) == (
        "/run/pantheon-principals/TRAINING_SESSION_WORKER_TOKEN"
    )
    assert teaching_api["TRAINING_SESSION_JWT_SECRET"] == (
        "${TRAINING_SESSION_JWT_SECRET:-${PANTHEON_BFF_JWT_SECRET:-${PANTHEON_DEV_BFF_JWT_SECRET:-}}}"
    )
    assert teaching_worker["TRAINING_SESSION_WORKER_SERVICE_ID"] == (
        "training-session-preview-worker"
    )

    policy_api = _env("policy-learning-svc")
    policy_worker = _env("policy-learning-shadow-eval-scheduler")
    assert policy_worker["POLICY_LEARNING_SERVICE_TOKEN"] == policy_api[
        "POLICY_LEARNING_SERVICE_TOKEN"
    ]
    assert _default(policy_worker["POLICY_LEARNING_SERVICE_TOKEN"]) == (
        "pantheon-local-policy-learning-service"
    )
    bff = _env("operator-bff")
    assert policy_worker["AGORA_HANDOFF_SERVICE_TOKEN"] == bff[
        "AGORA_HANDOFF_SERVICE_TOKEN"
    ]
    assert policy_worker["AGORA_HANDOFF_SERVICE_TOKEN"] != policy_worker[
        "POLICY_LEARNING_SERVICE_TOKEN"
    ]
    assert bff["AGORA_HANDOFF_ALLOWED_SERVICE_ACTOR"] == (
        "policy-learning-agora-handoff-drainer"
    )
    assert bff["AGORA_HANDOFF_SERVICE_TENANTS"] == (
        "${AGORA_HANDOFF_SERVICE_TENANTS:-${POLICY_LEARNING_AGORA_TENANT_ID:-${PANTHEON_BFF_TENANT_ID:-pantheon-local}}}"
    )
    assert policy_worker["AGORA_BFF_URL"] == "http://operator-bff:8001"
    assert policy_worker["RESEARCH_SERVICE_URL"] == (
        "http://research-orchestrator-svc:8101"
    )


def test_consultation_provider_and_functional_health_are_explicit() -> None:
    consultation = SERVICES["consultation-svc"]
    consultation_env = _env("consultation-svc")
    adapter_env = _env("openclaw-gateway-adapter")

    assert consultation_env["CONSULTATION_PROVIDER_URL"] == (
        "http://openclaw-gateway-adapter:8104"
        "/api/openclaw-adapter/consultation/contributions"
    )
    assert consultation_env["CONSULTATION_PROVIDER_TOKEN"] == adapter_env[
        "CONSULTATION_PROVIDER_TOKEN"
    ]
    assert consultation_env["CONSULTATION_PROVIDER_SERVICE_ACTOR"] == (
        adapter_env["CONSULTATION_PROVIDER_ALLOWED_SERVICE_ACTOR"]
    )
    assert consultation_env["CONSULTATION_PROVIDER_SERVICE_ACTOR"] == (
        "consultation-workflow-executor"
    )
    assert consultation["depends_on"]["openclaw-gateway-adapter"]["condition"] == (
        "service_healthy"
    )
    governance_env = _env("governance")
    assert consultation["depends_on"]["governance"]["condition"] == (
        "service_healthy"
    )
    assert consultation_env["CONSULTATION_HANDOFF_SINK_URL"] == (
        "http://governance:8082/api/governance/consultation-handoffs"
    )
    assert consultation_env["CONSULTATION_HANDOFF_TOKEN"] == governance_env[
        "CONSULTATION_HANDOFF_TOKEN"
    ]
    assert governance_env["CONSULTATION_HANDOFF_ALLOWED_SERVICE_ACTOR"] == (
        "consultation-workflow-executor"
    )

    healthcheck = " ".join(consultation["healthcheck"]["test"])
    assert "CONSULTATION_WORKFLOW_EXECUTOR_HEALTH_FILE" in healthcheck
    assert "readyz" in healthcheck
    assert "90" in healthcheck
    # Functional health is not a container-health condition.
    assert "functional_health" not in healthcheck
    assert "blocked_count" not in healthcheck
    assert "dead_letter_count" not in healthcheck


def _jwt_fallback(key: str, field: str) -> str:
    return (
        "${" + key + ":-${PANTHEON_BFF_JWT_" + field
        + ":-${PANTHEON_DEV_BFF_JWT_" + field + ":-}}}"
    )


def test_runtime_clients_share_strict_verifier_settings() -> None:
    runtime = _env("runtime-manager")
    assert runtime["PANTHEON_RUNTIME_AUTH_MODE"] == "${PANTHEON_RUNTIME_AUTH_MODE:-strict}"
    clients = (
        "openclaw-gateway-adapter", "telemetry", "incidents", "postmortems",
        "operator-bff", "capital", "deployment-outbox-consumer", "paper-fleet-reconciler",
        "paper-signal-producer", "reconciliation-drift-svc", "reconciliation-drift-consumer",
        "smoke-stack", "monitor-agent",
    )
    for caller in clients:
        env = _env(caller)
        assert "PANTHEON_RUNTIME_MANAGER_TOKEN" not in env, caller
        for field in ("SECRET", "ISSUER", "AUDIENCE"):
            key = f"PANTHEON_RUNTIME_JWT_{field}"
            assert env[key] == runtime[key] == _jwt_fallback(key, field), caller
    for caller in ("paper-fleet-reconciler", "paper-signal-producer"):
        env = _env(caller)
        assert _default(env["PANTHEON_RUNTIME_MANAGER_ACTOR_ID"]) == caller
        assert _default(env["PANTHEON_RUNTIME_MANAGER_ROLES"]) == "operator"
        assert _default(env["PANTHEON_RUNTIME_MANAGER_TOKEN_FILE"]) == ""


def test_exec_runtime_clients_use_execution_signing_settings() -> None:
    services = yaml.safe_load((ROOT / "docker-compose.exec.yml").read_text())["services"]
    runtime = services["runtime-manager"]["environment"]
    assert runtime["PANTHEON_RUNTIME_AUTH_MODE"] == "${PANTHEON_RUNTIME_AUTH_MODE:-strict}"
    for caller in ("broker-adapter", "exchange-adapter", "pantheon-paper-runtime", "pantheon-lean-live"):
        env = services[caller]["environment"]
        assert "PANTHEON_RUNTIME_MANAGER_TOKEN" not in env
        for field in ("SECRET", "ISSUER", "AUDIENCE"):
            key = f"PANTHEON_RUNTIME_JWT_{field}"
            assert env[key] == runtime[key] == "${" + key + ":-}"


def test_deployment_capital_and_evolution_use_component_contracts() -> None:
    deployment = SERVICES["deployment-outbox-consumer"]
    assert _env("deployment")["PANTHEON_DEPLOYMENT_AUTH_MODE"] == (
        "${PANTHEON_DEPLOYMENT_AUTH_MODE:-strict}"
    )
    for caller in ("runtime-manager", "deployment-outbox-consumer"):
        env = _env(caller)
        assert "PANTHEON_DEPLOYMENT_SERVICE_TOKEN" not in env
        assert env["PANTHEON_DEPLOYMENT_TENANT_ID"]
        for field in ("SECRET", "ISSUER", "AUDIENCE"):
            key = f"PANTHEON_DEPLOYMENT_JWT_{field}"
            assert env[key] == _env("deployment")[key] == _jwt_fallback(key, field)
    assert deployment["healthcheck"]["test"] == [
        "CMD",
        "python",
        "-m",
        "services.deployment.outbox_consumer_worker",
        "healthcheck",
    ]

    assert _env("paper-signal-producer")["PAPER_SIGNAL_STRATEGY"] == (
        "${PAPER_SIGNAL_STRATEGY:-artifact}"
    )
    bff = _env("operator-bff")
    postmortems = _env("postmortems")
    evolution = _env("evolution")
    assert bff["EVOLUTION_AUTH_TOKEN"] == evolution["EVOLUTION_AUTH_TOKEN"]
    assert postmortems["EVOLUTION_AUTH_TOKEN"] == evolution["EVOLUTION_AUTH_TOKEN"]
    assert postmortems["EVOLUTION_DEFAULT_TENANT_ID"] == (
        "${EVOLUTION_DEFAULT_TENANT_ID:-${PANTHEON_DEV_BFF_TENANT_ID:-pantheon-default}}"
    )


def test_bff_health_registry_uses_real_typed_paths_and_telemetry_identity() -> None:
    bff = _env("operator-bff")
    telemetry = _env("telemetry")
    targets = json.loads(bff["PANTHEON_BFF_HEALTH_TARGETS_JSON"])

    assert len(targets) == len({item["name"] for item in targets})
    assert all(item["health_path"].startswith("/") for item in targets)
    assert all(item["component_kind"] for item in targets)
    target_map = {item["name"]: item for item in targets}
    assert target_map["source-ingest"]["health_path"] == "/readyz"
    assert target_map["training-session"]["health_path"] == "/readyz"
    assert target_map["consultation"]["health_path"] == "/readyz"
    assert target_map["deployment"]["health_path"] == "/readyz"
    assert target_map["policy-learning"]["health_path"] == "/readyz"
    assert target_map["evolution"]["health_path"] == "/readyz"
    assert target_map["openclaw-gateway-adapter"]["health_path"] == "/readyz"

    producer = bff["PANTHEON_BFF_HEALTH_PRODUCER"]
    assert telemetry["PANTHEON_TELEMETRY_INFRA_PRODUCERS"] == (
        "${PANTHEON_TELEMETRY_INFRA_PRODUCERS:-control-plane-bff}"
    )
    assert telemetry["PANTHEON_TELEMETRY_JWT_SECRET"] == (
        "${PANTHEON_TELEMETRY_JWT_SECRET:-${PANTHEON_DEV_BFF_JWT_SECRET:-}}"
    )
    assert "PANTHEON_BFF_HEALTH_TELEMETRY_JWT" not in bff  # no published fixture token
    assert _default(bff["PANTHEON_BFF_HEALTH_TELEMETRY_JWT_FILE"]) == (
        "/run/pantheon-principals/PANTHEON_BFF_HEALTH_TELEMETRY_JWT"
    )
    assert bff["PANTHEON_BFF_HEALTH_TENANT_ID"] == (
        "${PANTHEON_BFF_HEALTH_TENANT_ID:-${PANTHEON_DEV_BFF_TENANT_ID:-tenant-dev}}"
    )


def _verifier_secret(interpolation: str, env: dict[str, str]) -> str:
    """Resolve a compose ``${A:-${B:-}}`` verifier chain against ``env``."""

    names = re.findall(r"\$\{([A-Z0-9_]+)", interpolation)
    for name in names:
        if env.get(name):
            return env[name]
    return ""


def test_every_compose_consumer_token_verifies_against_compose_resolved_chain() -> None:
    from scripts import issue_dev_paper_principals as issuer

    secret = "synthetic-compose-chain-signer-" * 2
    env = {
        "PANTHEON_ENV": "dev", "PANTHEON_DEV_BFF_TENANT_ID": "tenant-dev",
        "PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED": "true",
        "PANTHEON_DEV_BFF_JWT_SECRET": secret,
        "PANTHEON_DEV_BFF_JWT_ISSUER": "wiring-issuer",
        "PANTHEON_DEV_BFF_JWT_AUDIENCE": "wiring-audience",
    }
    issued = issuer.issue_environment(env)
    telemetry = _env("telemetry")
    training = _env("training-session-svc")
    bff = _env("operator-bff")
    producer = bff["PANTHEON_BFF_HEALTH_PRODUCER"]

    # Telemetry verifies with the compose-resolved chain, not a literal secret.
    telemetry_secret = _verifier_secret(telemetry["PANTHEON_TELEMETRY_JWT_SECRET"], env)
    assert telemetry_secret == secret
    health_token = issued[_default(bff["PANTHEON_BFF_HEALTH_TELEMETRY_JWT_FILE"]).rsplit("/", 1)[1]]
    context = validate_request_auth(
        authorization=f"Bearer {health_token}",
        required_roles=("service",),
        env={"PANTHEON_RUNTIME_AUTH_MODE": "strict", "PANTHEON_RUNTIME_JWT_SECRET": telemetry_secret},
    )
    assert context.claims["allowed_tenants"] == [env["PANTHEON_DEV_BFF_TENANT_ID"]]
    assert context.claims["allowed_producers"] == [producer]

    # Training owner verifies the worker principal with its compose-resolved chain.
    training_secret = _verifier_secret(training["TRAINING_SESSION_JWT_SECRET"], env)
    assert training_secret == secret
    worker_token = issued["TRAINING_SESSION_WORKER_TOKEN"]
    worker = validate_request_auth(
        authorization=f"Bearer {worker_token}",
        required_roles=("training-service",),
        env={"PANTHEON_RUNTIME_AUTH_MODE": "strict", "PANTHEON_RUNTIME_JWT_SECRET": training_secret},
    )
    assert worker.actor_id == "training-session-preview-worker"

    # A token signed with a removed literal never verifies against the resolved chain.
    from services.runtime_auth_inbound import AuthError, encode_jwt_hs256

    stale = encode_jwt_hs256(
        {"sub": "control-plane-bff-health-monitor", "roles": ["service"],
         "allowed_tenants": ["tenant-dev"], "allowed_producers": [producer]},
        secret="pantheon-local-telemetry-jwt-secret",
    )
    try:
        validate_request_auth(
            authorization=f"Bearer {stale}",
            required_roles=("service",),
            env={"PANTHEON_RUNTIME_AUTH_MODE": "strict", "PANTHEON_RUNTIME_JWT_SECRET": telemetry_secret},
        )
    except AuthError:
        pass
    else:
        raise AssertionError("pre-fix fixture signer must not verify")


def test_default_owner_services_are_not_hidden_behind_profiles() -> None:
    canonical_default_owners = {
        "source-ingest-scheduler",
        "strategy-distillation-worker",
        "alpha-replication-worker",
        "training-session-preview-worker",
        "policy-learning-shadow-eval-scheduler",
        "consultation-svc",
        "deployment-outbox-consumer",
        "paper-signal-producer",
        "reconciliation-drift-scheduler",
        "evolution-dispatch-worker",
        "evolution-daily-sweep-scheduler",
        "evolution-threshold-sweep-producer",
        "loop-run-projector-scheduler",
    }

    assert canonical_default_owners <= SERVICES.keys()
    assert {
        name for name in canonical_default_owners if "root" not in SERVICES[name].get("profiles", [])
    } == set()
    assert {
        name for name in canonical_default_owners
        if set(SERVICES[name].get("profiles", [])) & {
            "dormant-smoke",
            "openclaw-activation-ready-e2e",
            "lifecycle-capacity-benchmark",
        }
    } == set()


def test_benchmark_opt_in_is_preserved_and_static_paper_runtime_retired() -> None:
    benchmark = SERVICES["lifecycle-projector-capacity-benchmark"]
    assert benchmark.get("profiles") == ["lifecycle-capacity-benchmark"]

    assert "pantheon-paper-runtime" not in SERVICES

    projector = SERVICES["source-ingest-agora-projector"]
    assert set(projector.get("profiles", [])) == {"source-ingest-scheduler", "workers"}
    assert projector["depends_on"]["source-ingest-scheduler"]["condition"] == "service_healthy"
    assert _default(_env("source-ingest-agora-projector")["AGORA_PROJECTOR_SERVICE_JWT_FILE"]) == (
        "/run/pantheon-principals/AGORA_PROJECTOR_SERVICE_JWT"
    )
    assert (
        "dev-paper-agora-projector-tokens:/run/pantheon-principals:ro"
        in projector["volumes"]
    )
    assert (
        "dev-paper-agora-projector-tokens:/issued/source-ingest-agora-projector"
        in SERVICES["dev-paper-principal-issuer"]["volumes"]
    )

    exec_compose = yaml.safe_load((ROOT / "docker-compose.exec.yml").read_text(encoding="utf-8"))
    lean_live = exec_compose["services"]["pantheon-lean-live"]
    assert lean_live.get("profiles") == ["live"]


def test_paper_producer_and_reconciler_mount_taifex_ssf_dataset_read_only() -> None:
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    writer_dir = (
        MarketDataStorageWriter(Path("/data/source-ingest/market_data_store")).root
        / "normalized"
        / "taifex_ssf_contracts"
    )
    for svc in ("paper-signal-producer", "paper-fleet-reconciler"):
        volumes = SERVICES[svc].get("volumes") or []
        assert "source-ingest-data:/data/source-ingest:ro" in volumes
        env = _env(svc)
        assert env.get("PANTHEON_TAIFEX_SSF_NORMALIZED_ROOT") == "/data/source-ingest/market_data_store"
        assert Path(env["PANTHEON_TAIFEX_SSF_NORMALIZED_ROOT"]) / "normalized/taifex_ssf_contracts" == writer_dir
        assert env.get("INTRADAY_STORE_ROOT") == (
            "${INTRADAY_STORE_ROOT:-/data/source-ingest}"
        )
        assert env.get("SOURCE_INGEST_STORE_ROOT") == (
            "${SOURCE_INGEST_STORE_ROOT:-/data/source-ingest}"
        )


def test_persona_cycle_and_quarterly_paper_allocation_owner_ports_are_wired() -> None:
    persona_env = _env("persona")
    assert persona_env["PANTHEON_RESEARCH_API_URL"] == (
        "${PANTHEON_RESEARCH_API_URL:-http://research-orchestrator-svc:8101}"
    )
    assert persona_env["MEMORY_API_URL"] == (
        "${MEMORY_API_URL:-http://memory:8086}"
    )
    assert persona_env["PANTHEON_REGISTRY_API_URL"] == (
        "${PANTHEON_REGISTRY_API_URL:-http://registry:8087}"
    )
    assert persona_env["PANTHEON_EVOLUTION_API_URL"] == (
        "${PANTHEON_EVOLUTION_API_URL:-http://evolution:8093}"
    )
    assert persona_env["PANTHEON_CONSULTATION_SERVICE_URL"] == (
        "${PANTHEON_CONSULTATION_SERVICE_URL:-http://consultation-svc:8096}"
    )
    assert persona_env["PANTHEON_GOVERNANCE_API_URL"] == (
        "${PANTHEON_GOVERNANCE_API_URL:-http://governance:8082}"
    )
    assert persona_env["PANTHEON_SEARCH_API_URL"] == (
        "${PANTHEON_SEARCH_API_URL:-http://search-svc:8098}"
    )
    assert _default(persona_env["PERSONA_RESEARCH_SERVICE_TOKEN_FILE"]) == (
        "/run/pantheon-principals/PERSONA_RESEARCH_SERVICE_TOKEN"
    )
    assert _default(persona_env["PERSONA_MEMORY_SERVICE_TOKEN_FILE"]) == (
        "/run/pantheon-principals/PERSONA_MEMORY_SERVICE_TOKEN"
    )
    assert _default(persona_env["PERSONA_REGISTRY_SERVICE_TOKEN_FILE"]) == (
        "/run/pantheon-principals/PERSONA_REGISTRY_SERVICE_TOKEN"
    )
    assert persona_env["EVOLUTION_AUTH_TOKEN"] == (
        "${EVOLUTION_AUTH_TOKEN:-pantheon-local-evolution-service}"
    )
    assert persona_env["CONSULTATION_SERVICE_TOKEN"] == (
        "${CONSULTATION_SERVICE_TOKEN:-pantheon-local-consultation-service}"
    )
    assert _default(persona_env["LESSON_RULE_PROPOSER_TOKEN_FILE"]) == (
        "/run/pantheon-principals/LESSON_RULE_PROPOSER_TOKEN"
    )
    assert _default(persona_env["PERSONA_SEARCH_SERVICE_TOKEN_FILE"]) == (
        "/run/pantheon-principals/PERSONA_SEARCH_SERVICE_TOKEN"
    )

    research_env = _env("research-orchestrator-svc")
    assert research_env["RESEARCH_RETRAIN_CANONICAL_DATASET_PATH"] == (
        "${RESEARCH_RETRAIN_CANONICAL_DATASET_PATH:-/data/bff/persona-pool-dataset-authority/canonical-dataset-version.json}"
    )
    assert research_env["RESEARCH_RETRAIN_THRESHOLD_POLICY_PATH"] == (
        "${RESEARCH_RETRAIN_THRESHOLD_POLICY_PATH:-/workspace/services/training-session/threshold_policy.json}"
    )

    evaluator_env = _env("persona-evaluator-agent")
    assert evaluator_env["PERSONA_EVALUATOR_PAPER_POOL_ID"] == (
        "${PERSONA_EVALUATOR_PAPER_POOL_ID:-${PANTHEON_PAPER_POOL_ID:-pool-paper-default}}"
    )

    sweep_env = _env("evolution-daily-sweep-scheduler")
    assert sweep_env["EVOLUTION_AUTO_CONSUMER_ENABLED"] == (
        "${EVOLUTION_AUTO_CONSUMER_ENABLED:-false}"
    )
    assert _default(sweep_env["AUTO_CONSUMER_GATE_TOKEN_FILE"]) == (
        "/run/pantheon-principals/AUTO_CONSUMER_GATE_TOKEN"
    )




def test_hindsight_recall_reranker_is_model_free() -> None:
    """Observe/consult recalls must not pay a 5-10 s neural rerank on two CPU threads."""

    assert _env("hindsight")["HINDSIGHT_API_RERANKER_PROVIDER"] == "rrf"
    memory = _env("memory")
    assert _default(memory["PANTHEON_MEMORY_HINDSIGHT_RECALL_CONCURRENCY"]) == "1"
