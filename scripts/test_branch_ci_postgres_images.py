"""Branch CI PostgreSQL service containers.

Both come from the Amazon ECR Public copy of the Docker Official Images:
anonymous pulls of docker.io/library/postgres are rate limited on the shared
runners and failed "Initialize containers" (DEV-FIX-D855C1DF71D28867).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "branch-ci.yml"
JOBS = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
MIRROR = "public.ecr.aws/docker/library/postgres"

EXPECTED = {
    "smoke": (
        "Smoke acceptance",
        f"{MIRROR}:16",
        {"POSTGRES_USER": "pantheon", "POSTGRES_PASSWORD": "pantheon", "POSTGRES_DB": "source_ingest_test"},
        '"pg_isready -U pantheon -d source_ingest_test"',
    ),
    "service-suites-postgres": (
        "Service suites (postgres)",
        f"{MIRROR}:16-alpine",
        {"POSTGRES_HOST_AUTH_METHOD": "trust", "POSTGRES_DB": "gov_approval_test"},
        "pg_isready",
    ),
}


def _step(job: str, name: str) -> dict:
    return next(step for step in JOBS[job]["steps"] if step.get("name") == name)


@pytest.mark.parametrize("job_id", EXPECTED)
def test_service_container_image_and_initialization(job_id: str) -> None:
    name, image, env, health_cmd = EXPECTED[job_id]
    job = JOBS[job_id]
    assert job["name"] == name
    assert "continue-on-error" not in job
    assert job["services"] == {
        "postgres": {
            "image": image,
            "env": env,
            "ports": ["5432:5432"],
            "options": f"--health-cmd {health_cmd} --health-interval 5s "
            "--health-timeout 5s --health-retries 10",
        }
    }


def test_no_job_pulls_a_postgres_service_from_docker_hub() -> None:
    images = [
        service["image"]
        for job in JOBS.values()
        for service in job.get("services", {}).values()
    ]
    assert sorted(images) == [f"{MIRROR}:16", f"{MIRROR}:16-alpine"]


def test_postgres_suites_still_create_databases_and_run() -> None:
    create = _step("service-suites-postgres", "Create isolated test databases")["run"]
    for database in ("consultation_test", "trade_journey_test", "trade_journey_rankings_test"):
        assert f"CREATE DATABASE {database}" in create
    run = _step("service-suites-postgres", "Run postgres service tests (parallel per isolated database)")["run"]
    for suite in ("consultation", "deployment", "governance", "trade_journey"):
        assert f"python3 -m pytest -q -p no:cacheprovider services/{suite} " in run
    assert run.rstrip().endswith('exit "$rc"')


@pytest.mark.parametrize(("result", "exit_code"), [("success", 0), ("failure", 1), ("cancelled", 1), ("skipped", 1)])
def test_required_service_suites_check_propagates_the_postgres_result(result: str, exit_code: int) -> None:
    gate = JOBS["service-suites"]
    assert gate["name"] == "Service suites"
    assert gate["if"] == "${{ always() }}"
    assert "service-suites-postgres" in gate["needs"]
    step = _step("service-suites", "Require every leg to succeed")
    assert "${{ needs.service-suites-postgres.result }}" in step["env"]["LEG_RESULTS"]
    completed = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        env={**os.environ, "LEG_RESULTS": f"success {result}", "DOCS_ONLY": ""},
        capture_output=True,
        check=False,
    )
    assert completed.returncode == exit_code


def test_signal_fixture_uses_the_service_container_instead_of_pulling_again() -> None:
    run = _step("service-suites-postgres", "Run postgres service tests (parallel per isolated database)")["run"]
    trade_journey = run[run.index('TMPDIR="$RUNNER_TEMP/pg-tmp/trade_journey"'):]
    assert "PROBE_TEST_POSTGRES_DSN=postgresql://postgres@127.0.0.1:5432/trade_journey_test " in trade_journey
