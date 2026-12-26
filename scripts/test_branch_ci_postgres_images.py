"""Branch CI must reach checkout and run its PostgreSQL tests without registry access."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

from scripts.test_ci_docs_only_change import evaluate, run_aggregator, step_name, step_runs

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "branch-ci.yml"
JOBS = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
MIRROR = "public.ecr.aws/docker/library/postgres"
PG_BIN = "/usr/lib/postgresql/16/bin"
PG_JOB = "service-suites-postgres"
PG_START = "Create isolated test databases"
PG_TEST = "Run postgres service tests (parallel per isolated database)"
PG_STOP = "Stop isolated service PostgreSQL"
START = "Start isolated Smoke PostgreSQL"
SOURCE = "Run source ingestion tests"
COMPOSE = "Run compose contract tests"
STOP = "Stop isolated Smoke PostgreSQL"


def _step(job: str, name: str) -> dict:
    return next(step for step in JOBS[job]["steps"] if step.get("name") == name)


def _denied_pulls(job: dict) -> list[str]:
    # The runner tries each service image up to three times before checkout.
    for service in job.get("services", {}).values():
        return [service["image"]] * 3
    return []


@pytest.mark.parametrize("docs_only", ["true", "false", ""])
def test_postgres_suite_reaches_checkout_despite_registry_denial(docs_only: str) -> None:
    job = JOBS[PG_JOB]
    assert job["name"] == "Service suites (postgres)"
    assert "container" not in job and "continue-on-error" not in job
    passed = {"trailers": "success", "generated-files": "success"}
    assert evaluate(job["if"], passed, docs_only) == (docs_only != "true")
    if docs_only == "true":
        return
    image = f"{MIRROR}:16-alpine"
    legacy = dict(job, services={"postgres": {"image": image}})

    def checkout(spec):
        attempts = _denied_pulls(spec)
        return attempts, [] if attempts else [step_name(step) for step in spec["steps"]]

    assert checkout(legacy) == ([image] * 3, [])
    attempts, steps = checkout(job)
    assert attempts == []
    assert steps[0] == "actions/checkout@v6"
    assert steps.index(PG_START) < steps.index(PG_TEST) < steps.index(PG_STOP)
    assert not any(spec.get("services") for spec in JOBS.values())
    assert "postgres:16" not in WORKFLOW.read_text(encoding="utf-8")


@pytest.mark.parametrize("docs_only", ["true", "false", ""])
def test_repeated_registry_denial_cannot_block_checkout_or_reader_guard(docs_only: str) -> None:
    assert _denied_pulls({"services": {"postgres": {"image": f"{MIRROR}:16"}}}) == [f"{MIRROR}:16"] * 3
    job = JOBS["smoke"]
    assert job["name"] == "Smoke acceptance"
    assert "container" not in job and "if" not in job and "continue-on-error" not in job
    assert _denied_pulls(job) == []
    boundary = {}
    ran = []
    for step in job["steps"]:
        if step_runs(step.get("if"), docs_only, boundary):
            ran.append(step_name(step))
            if step.get("id") == "boundary":
                boundary = {"development_tooling_touched": "true", "product_touched": "true"}
    assert ran[0] == "actions/checkout@v6"
    assert "Build-input reader inventory guard" in ran
    for name in (START, SOURCE, COMPOSE, STOP, "Run tooling smoke gate", "Run product or mixed smoke gate"):
        assert (name in ran) == (docs_only != "true")


@pytest.mark.parametrize("failure", ["", "initdb", "pg_ctl", "createdb", "pg_isready", "psql",
                                     "wrong-major", SOURCE, COMPOSE])
def test_smoke_runs_both_consumers_only_after_verified_startup(tmp_path: Path, failure: str) -> None:
    # Execute the workflow shell with isolated binaries. A failing command must
    # escape the step, including psql on the left side of the version pipeline.
    for cmd in ("initdb", "pg_ctl", "createdb", "pg_isready", "psql", "python3", "docker"):
        tool = tmp_path / cmd
        tool.write_text("""#!/bin/bash
cmd=${0##*/}
echo "$cmd $*" >> "$RUNNER_TEMP/calls"
if [[ $cmd == docker ]]; then exit 1; fi
if [[ $cmd == psql ]]; then
  if [[ $FAIL == wrong-major ]]; then echo 17; else echo 16; fi
fi
if [[ $cmd == "$FAIL" || ($cmd == python3 && $STEP == "$FAIL") ]]; then exit 42; fi
""")
        tool.chmod(0o700)
    output = tmp_path / "output"
    for name in (START, SOURCE, COMPOSE, STOP):
        step = _step("smoke", name)
        assert not step.get("continue-on-error")
        env = dict(step["env"], RUNNER_TEMP=str(tmp_path), GITHUB_OUTPUT=str(output),
                   PATH=f"{tmp_path}:/usr/bin:/bin", FAIL=failure, STEP=name)
        if name == STOP:
            assert env["DIR"] == "${{ steps.smoke_pg.outputs.dir }}"
            env["DIR"] = output.read_text().strip().removeprefix("dir=")
        result = subprocess.run(["bash", "-e", "-c", step["run"].replace(PG_BIN, str(tmp_path))],
                                env=env, timeout=10)
        if result.returncode:
            break

    calls = (tmp_path / "calls").read_text().splitlines()
    if failure:
        assert result.returncode == (1 if failure == "wrong-major" else 42)
        assert name == (failure if failure in (SOURCE, COMPOSE) else START)
        failed_cmd = {SOURCE: "python3", COMPOSE: "python3", "wrong-major": "psql"}.get(failure, failure)
        assert calls[-1].split()[0] == failed_cmd
        return

    assert result.returncode == 0
    assert [line.split()[0] for line in calls] == [
        "initdb", "pg_ctl", "createdb", "pg_isready", "psql", "python3", "python3", "pg_ctl"]
    assert "-U pantheon" in calls[0] and "--auth=scram-sha-256" in calls[0]
    assert "-h 127.0.0.1 -p 5432" in calls[1] and calls[1].endswith(" start")
    assert calls[2] == "createdb source_ingest_test"
    assert all("-d source_ingest_test" in line for line in calls[3:5])
    assert "server_version_num" in calls[4]
    assert "ci_source_ingestion_test_shards.py --shards 4" in calls[5]
    assert "test_product_functional_compose_contract.py" in calls[6]
    assert calls[-1].endswith(" stop") and not Path(env["DIR"]).exists()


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
