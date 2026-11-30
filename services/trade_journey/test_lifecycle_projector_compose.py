import json
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[2]


def test_canonical_lifecycle_projector_is_default_and_owns_both_read_models():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    projector = services["loop-run-projector-scheduler"]
    environment = projector["environment"]

    assert "root" in projector["profiles"]
    assert projector["restart"] == "${LIFECYCLE_PROJECTOR_RESTART_POLICY:-unless-stopped}"
    assert projector["mem_limit"] == "${LIFECYCLE_PROJECTOR_MEMORY_LIMIT:-16g}"
    assert projector["build"]["dockerfile"] == "services/telemetry/Dockerfile"
    assert projector["command"] == [
        "python",
        "-m",
        "services.trade_journey.lifecycle_projector",
        "run",
    ]
    assert environment["TELEMETRY_DB_DSN"].startswith(
        "${TELEMETRY_DB_DSN:-postgresql://"
    )
    assert environment["LIFECYCLE_PROJECTOR_WRITER_BACKEND"] == (
        "${LIFECYCLE_PROJECTOR_WRITER_BACKEND:-shadow}"
    )
    assert environment["LIFECYCLE_PROJECTOR_PROJECTION_DSN"] == (
        "${LIFECYCLE_PROJECTOR_PROJECTION_DSN:-postgresql://pantheon_app:pantheon_app@postgres:5432/pantheon}"
    )
    assert environment["LIFECYCLE_PROJECTOR_PROJECTION_SCHEMA"] == (
        "${LIFECYCLE_PROJECTOR_PROJECTION_SCHEMA:-trade_journey_projection}"
    )
    assert environment["LIFECYCLE_PROJECTOR_POLL_SECONDS"] == "${LIFECYCLE_PROJECTOR_POLL_SECONDS:-1}"
    assert environment["LIFECYCLE_PROJECTOR_BATCH_SIZE"] == "${LIFECYCLE_PROJECTOR_BATCH_SIZE:-500}"
    assert environment["LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS"] == (
        "${LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS:-120}"
    )
    assert "LIFECYCLE_PROJECTION_ROOT" not in environment
    assert "LIFECYCLE_PROJECTOR_GENERATION_RETENTION" not in environment
    assert environment["GIT_SHA"] == "${GIT_SHA:-unknown}"
    assert "bff-data:/data/bff" in projector["volumes"]
    assert projector["depends_on"]["postgres"]["condition"] == "service_healthy"
    assert projector["depends_on"]["telemetry"]["condition"] == "service_healthy"
    assert "operator-bff" not in projector["depends_on"]
    healthcheck = projector["healthcheck"]["test"]
    # AC1 replaces the former Python/DB probe; AC3 preserves its cadence.
    assert healthcheck[0] == "CMD-SHELL"
    assert "LIFECYCLE_PROJECTOR_HEALTH_FILE" in healthcheck[1]
    assert "python" not in healthcheck[1]

    bff = services["operator-bff"]
    bff_environment = bff["environment"]
    assert bff_environment["PANTHEON_BFF_TRADE_JOURNEY_READER_BACKEND"] == (
        "${PANTHEON_BFF_TRADE_JOURNEY_READER_BACKEND:-postgres}"
    )
    assert bff_environment["PANTHEON_BFF_TRADE_JOURNEY_PROJECTION_DSN"] == (
        "${PANTHEON_BFF_TRADE_JOURNEY_PROJECTION_DSN:-postgresql://pantheon_app:pantheon_app@postgres:5432/pantheon}"
    )
    assert bff_environment["PANTHEON_BFF_TRADE_JOURNEY_PROJECTION_SCHEMA"] == (
        "${PANTHEON_BFF_TRADE_JOURNEY_PROJECTION_SCHEMA:-trade_journey_projection}"
    )
    assert bff_environment["PANTHEON_BFF_TRADE_JOURNEY_PAGE_TOKEN_SECRET"] == (
        "${PANTHEON_BFF_TRADE_JOURNEY_PAGE_TOKEN_SECRET:-}"
    )
    assert "PANTHEON_BFF_TRADE_JOURNEY_EVENTS_STORE" not in bff_environment
    assert "PANTHEON_BFF_LOOP_RUN_STORE" not in bff_environment
    assert "LIFECYCLE_PROJECTION_ROOT" not in bff_environment
    assert bff_environment["LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS"] == (
        "${LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS:-120}"
    )
    assert (
        bff["depends_on"]["loop-run-projector-scheduler"]["condition"]
        == "service_started"
    )


def test_legacy_snapshot_projector_can_only_write_backfill_truth():
    projector = (ROOT / "scripts/paper_loop_run_projector.py").read_text(
        encoding="utf-8"
    )
    scheduler = (ROOT / "scripts/loop_run_projector_scheduler.py").read_text(
        encoding="utf-8"
    )
    assert '"projection_mode": "backfill"' in projector
    assert '"accepted_live": False' in projector
    assert '"truth_level": "legacy_snapshot_backfill"' in projector
    assert "PANTHEON_BFF_LOOP_RUN_BACKFILL_STORE" in projector
    assert '"/data/bff/loop_runs_backfill.json"' in projector
    assert "services.trade_journey.lifecycle_projector" in scheduler


def test_default_paper_signal_producer_uses_package_safe_module_entrypoint():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    producer = compose["services"]["paper-signal-producer"]
    environment = producer["environment"]

    assert "root" in producer["profiles"]
    assert producer["restart"] == "unless-stopped"
    assert producer["command"] == [
        "python",
        "-m",
        "services.execution.lean_runtime.paper_signal_producer",
    ]
    assert environment["TELEMETRY_DB_DSN"].startswith(
        "${TELEMETRY_DB_DSN:-postgresql://"
    )


def test_lifecycle_projector_capacity_benchmark_is_profile_gated_and_bounded():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    benchmark = services["lifecycle-projector-capacity-benchmark"]

    # LIFECYCLE-PROJ-CAPACITY-001: the benchmark is a distinct, opt-in job. It
    # must never start with the default stack and must never share a writer
    # role with the canonical projector service.
    assert benchmark["profiles"] == ["lifecycle-capacity-benchmark"]
    assert benchmark["restart"] == "no"
    assert benchmark["mem_limit"] == "${LIFECYCLE_PROJECTOR_CAPACITY_MEMORY_LIMIT:-4g}"
    assert benchmark["build"]["dockerfile"] == "services/telemetry/Dockerfile"
    assert benchmark["command"] == [
        "python",
        "-m",
        "services.trade_journey.lifecycle_projector_capacity",
        "--events",
        "${LIFECYCLE_PROJECTOR_CAPACITY_EVENTS:-1000000}",
        "--loop-runs",
        "${LIFECYCLE_PROJECTOR_CAPACITY_LOOP_RUNS:-150000}",
        "--batch-size",
        "${LIFECYCLE_PROJECTOR_CAPACITY_BATCH_SIZE:-500}",
        "--output",
        "/data/bff/lifecycle-capacity/evidence.json",
    ]
    assert benchmark["environment"]["TELEMETRY_DB_DSN"].startswith(
        "${TELEMETRY_DB_DSN:-postgresql://"
    )
    assert benchmark["environment"]["LIFECYCLE_PROJECTOR_PROJECTION_DSN"].startswith(
        "${LIFECYCLE_PROJECTOR_PROJECTION_DSN:-postgresql://"
    )
    assert benchmark["environment"]["LIFECYCLE_PROJECTOR_CAPACITY_SCHEMA"] == (
        "${LIFECYCLE_PROJECTOR_CAPACITY_SCHEMA:-}"
    )
    assert "LIFECYCLE_PROJECTOR_PROJECTION_SCHEMA" not in benchmark["environment"]
    assert "trade_journey_projection" not in json.dumps(benchmark, sort_keys=True)
    assert benchmark["environment"]["LIFECYCLE_CAPACITY_GIT_DIRTY"] == (
        "${LIFECYCLE_CAPACITY_GIT_DIRTY:-unknown}"
    )
    assert benchmark["depends_on"]["postgres"]["condition"] == "service_healthy"
    assert benchmark["depends_on"]["telemetry"]["condition"] == "service_healthy"

    default_services = yaml.safe_load(
        (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    )["services"]
    assert "root" in default_services["loop-run-projector-scheduler"]["profiles"]


def test_hosted_lifecycle_probe_uses_mfa_bound_governed_operator():
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/nonprod-deploy.yml").read_text(encoding="utf-8")
    )
    steps = workflow["jobs"]["deploy-dev"]["steps"]
    probe = next(
        step
        for step in steps
        if step.get("name") == "Dev canonical paper lifecycle hosted probe"
    )

    assert probe["env"]["DEV_BFF_OIDC_CLIENT_ID"] == (
        "${{ vars.DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_ID "
        "|| 'pantheon-dev-operator-a-v1' }}"
    )
    assert probe["env"]["DEV_BFF_OIDC_CLIENT_SECRET"] == (
        "${{ secrets.DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_SECRET }}"
    )
    assert "--expected-login-identity operator_a" in probe["run"]


def test_managed_dev_deploy_forwards_lifecycle_freshness_budget(tmp_path):
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/nonprod-deploy.yml").read_text(encoding="utf-8")
    )
    deploy = next(
        step
        for step in workflow["jobs"]["deploy-dev"]["steps"]
        if step.get("name") == "Deploy dev VM stack under lease"
    )
    assert deploy["env"][
        "DEV_LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS"
    ] == (
        "${{ vars.DEV_LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS || '300' }}"
    )

    script = (ROOT / "scripts/deploy_nonprod_vm.sh").read_text(encoding="utf-8")
    assert (
        'DEV_LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS="'
        '${DEV_LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS:-300}"'
    ) in script
    assert (
        'command_prefix+=" '
        "PANTHEON_DEV_LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS="
        '$(shell_quote "$DEV_LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS")"'
    ) in script

    root_block = script.split("\n  root)", 1)[1].split("\n  bff)", 1)[0]
    bff_block = script.split("\n  bff)", 1)[1].split("\n  exec)", 1)[0]
    compose_override = (
        'LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS="'
        '${PANTHEON_DEV_LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS}"'
    )
    assert root_block.count(compose_override) == 2
    assert 'with_dev_bff_runtime_env "${PANTHEON_DEPLOY_SHA}"' in bff_block
    from scripts.test_dev_environment_lease_deploy_contract import _run_bff_candidate
    result, calls = _run_bff_candidate(tmp_path)
    assert result.returncode == 0, result.stderr
    up = next(row for row in calls if "--force-recreate" in row)
    assert up.endswith("|317")


def test_bff_only_deploy_rebuilds_its_lifecycle_projector_only(tmp_path):
    script = (ROOT / "scripts/deploy_nonprod_vm.sh").read_text(encoding="utf-8")
    bff_block = script.split("\n  bff)", 1)[1].split("\n  exec)", 1)[0]

    compose_up = (
        "run_dev_candidate_compose "
        "up -d --force-recreate --no-deps operator-bff agora-interaction-worker loop-run-projector-scheduler"
    )
    assert bff_block.count(compose_up) == 1
    assert "runtime-manager" not in compose_up
    assert "paper-fleet" not in compose_up
    from scripts.test_dev_environment_lease_deploy_contract import _run_bff_candidate
    result, calls = _run_bff_candidate(tmp_path)
    assert result.returncode == 0, result.stderr
    up = next(row for row in calls if "--force-recreate" in row)
    assert up.split("--no-deps ", 1)[1].split("|", 1)[0] == (
        "operator-bff agora-interaction-worker loop-run-projector-scheduler"
    )
    assert "-f /isolated/sealed-images.json" in up


def test_rendered_compose_operator_bff_readiness_with_postgres_reader(
    monkeypatch,
    tmp_path: Path,
) -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    projector_env = services["loop-run-projector-scheduler"]["environment"]
    bff_env = services["operator-bff"]["environment"]

    # loop-run-projector-scheduler defines LIFECYCLE_PROJECTOR_WRITER_BACKEND
    assert "LIFECYCLE_PROJECTOR_WRITER_BACKEND" in projector_env
    assert projector_env["LIFECYCLE_PROJECTOR_WRITER_BACKEND"] == (
        "${LIFECYCLE_PROJECTOR_WRITER_BACKEND:-shadow}"
    )

    # operator-bff in docker-compose.yml post-cutover default is postgres
    assert bff_env["PANTHEON_BFF_TRADE_JOURNEY_READER_BACKEND"] == (
        "${PANTHEON_BFF_TRADE_JOURNEY_READER_BACKEND:-postgres}"
    )

    import sys
    from datetime import datetime, timezone
    from fastapi.testclient import TestClient

    bff_dir = str(ROOT / "services" / "control-plane" / "bff")
    if bff_dir not in sys.path:
        sys.path.insert(0, bff_dir)
    import main as bff_main  # noqa: E402

    monkeypatch.setenv("PANTHEON_RUNTIME_MANAGER_URL", "http://runtime-manager:8081")
    monkeypatch.setenv("PANTHEON_GOVERNANCE_APPROVAL_API_URL", "http://governance:8082")
    monkeypatch.setenv("PANTHEON_DEPLOYMENT_API_URL", "http://deployment:8095")
    monkeypatch.setenv("PANTHEON_BFF_TRADE_JOURNEY_READER_BACKEND", "postgres")
    monkeypatch.delenv("LIFECYCLE_PROJECTOR_WRITER_BACKEND", raising=False)
    monkeypatch.setenv("PANTHEON_BFF_TRADE_JOURNEY_HEALTH_ENVIRONMENT", "paper")
    monkeypatch.setenv("GIT_SHA", "rendered-sha")
    monkeypatch.setenv("LIFECYCLE_PROJECTION_ROOT", str(tmp_path))

    controller = {
        "controller_id": "canonical-lifecycle-projector",
        "checkpoint": 100,
        "source_high_watermark": 100,
        "backlog": 0,
        "generation": 1,
        "deployment_sha": "rendered-sha",
        "mode": "live",
        "status": "ready",
        "accepted_live": True,
        "last_poll_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "last_error": None,
        "quarantine_count": 0,
    }

    class Reader:
        def controller_freshness(self, **kwargs):
            return dict(controller)

    monkeypatch.setattr(
        bff_main.read_store,
        "trade_journey_projection_reader",
        lambda: Reader(),
    )

    client = TestClient(bff_main.app)
    res = client.get("/readyz")
    assert res.status_code == 200, res.text
    dep = res.json()["dependencies"]["lifecycle_projector"]
    assert dep["ready"] is True
    assert dep["reader_backend"] == "postgres"
    assert dep["writer_backend"] == "postgres"
    assert dep["reasons"] == []
