"""Contract tests for the research-orchestrator authority adapter."""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
from copy import deepcopy
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient

from services.research.experiment_orchestrator.authority import (
    ResearchAuthorityError,
    ResearchAuthorityHttpClient,
)
from services.research.experiments.models import ExperimentRun, ExperimentTask


SERVICE_DIR = Path(__file__).resolve().parents[1]


def _task() -> ExperimentTask:
    return ExperimentTask(
        task_id="etask-alpha-tenant-a-spec-a",
        tenant_id="tenant-a",
        strategy_spec_id="reg-strategy-spec-a",
        strategy_id="strat-a",
        strategy_spec_version="1.0.0",
        requested_by="alpha-replication-worker",
        task_type="rapid_eval",
        backend_id="replication_gate",
        backend_selection_policy_id="alpha-replication-authoritative-v1",
        dataset_version_id="dataset-a",
        code_version="git:abc123",
        priority="normal",
        status="ready",
        idempotency_key="alpha-task:tenant-a:reg-strategy-spec-a",
        trace_id="trace-alpha-task-a",
        created_at="2026-07-26T10:00:00Z",
    )


def _run(task: ExperimentTask) -> ExperimentRun:
    return ExperimentRun(
        run_id="erun-alpha-tenant-a-spec-a-attempt-1",
        task_id=task.task_id,
        tenant_id=task.tenant_id,
        strategy_spec_id=task.strategy_spec_id,
        strategy_id=task.strategy_id,
        strategy_spec_version=task.strategy_spec_version,
        backend_id="replication_gate",
        runtime_env="research",
        status="completed",
        dataset_version_id=task.dataset_version_id,
        code_version=task.code_version,
        input_manifest_ref="registry://reg-strategy-spec-a",
        output_manifest_ref="research-authority://erun-alpha-tenant-a-spec-a-attempt-1",
        artifact_refs=[],
        trace_id="trace-alpha-run-a",
        created_at="2026-07-26T10:01:00Z",
        started_at="2026-07-26T10:01:00Z",
        finished_at="2026-07-26T10:02:00Z",
        metadata={
            "idempotency_key": "alpha-run:tenant-a:reg-strategy-spec-a:1",
            "production_activation": "disabled",
        },
    )


class FakeResearchServiceTransport:
    def __init__(self) -> None:
        self.tasks: dict[str, dict] = {}
        self.runs: dict[str, dict] = {}
        self.task_ids_by_key: dict[str, str] = {}
        self.run_ids_by_key: dict[str, str] = {}

    def __call__(self, method: str, path: str, body: dict | None):
        if method == "POST" and path == "/api/research-orchestrator/tasks":
            assert body is not None
            key = body["idempotency_key"]
            task_id = self.task_ids_by_key.get(key)
            if task_id:
                return deepcopy(self.tasks[task_id])
            task_id = f"rtask-{len(self.tasks) + 1}"
            record = {
                **deepcopy(body),
                "id": task_id,
                "task_id": task_id,
                "status": "ready",
            }
            self.tasks[task_id] = record
            self.task_ids_by_key[key] = task_id
            return deepcopy(record)

        if method == "GET" and path.startswith("/api/research-orchestrator/tasks/"):
            return deepcopy(self.tasks[path.rsplit("/", 1)[-1]])

        if method == "POST" and path.endswith("/runs") and "/tasks/" in path:
            assert body is not None
            key = body["idempotency_key"]
            run_id = self.run_ids_by_key.get(key)
            if run_id:
                return deepcopy(self.runs[run_id])
            run_id = f"rrun-{len(self.runs) + 1}"
            record = {
                **deepcopy(body),
                "id": run_id,
                "run_id": run_id,
                "task_id": path.split("/tasks/", 1)[1].split("/", 1)[0],
                "status": "queued",
                "production_activation": "disabled",
            }
            self.runs[run_id] = record
            self.run_ids_by_key[key] = run_id
            return deepcopy(record)

        if method == "POST" and path.endswith("/complete"):
            assert body is not None
            run_id = path.split("/runs/", 1)[1].split("/", 1)[0]
            self.runs[run_id]["status"] = body["status"]
            return deepcopy(self.runs[run_id])

        if method == "GET" and path == "/api/research-orchestrator/runs":
            return [deepcopy(record) for record in self.runs.values()]

        if method == "GET" and path.startswith("/api/research-orchestrator/runs/"):
            return deepcopy(self.runs[path.rsplit("/", 1)[-1]])

        raise AssertionError(f"unexpected transport request: {method} {path}")


def _load_research_service_module():
    with mock.patch.dict(
        os.environ,
        {
            "RESEARCH_ORCHESTRATOR_DATA_DIR": tempfile.mkdtemp(),
            "RESEARCH_ORCHESTRATOR_MAX_ACTIVE_RUNS": "8",
            "RESEARCH_ORCHESTRATOR_ENABLE_PRODUCTION_ADAPTERS": "false",
            "PANTHEON_OFFLINE_GATE_ENABLED": "false",
        },
    ):
        sys.modules.pop("store", None)
        sys.path.insert(0, str(SERVICE_DIR))
        try:
            spec = importlib.util.spec_from_file_location(
                "l12_alpha_research_authority_main",
                SERVICE_DIR / "main.py",
            )
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            sys.modules["l12_alpha_research_authority_main"] = module
            spec.loader.exec_module(module)
            return module
        finally:
            sys.modules.pop("store", None)
            try:
                sys.path.remove(str(SERVICE_DIR))
            except ValueError:
                pass


class FastApiTransport:
    def __init__(self, client: TestClient) -> None:
        self.client = client

    def __call__(self, method: str, path: str, body: dict | None, *, headers: dict | None = None):
        response = self.client.request(method, path, json=body, headers=headers)
        if response.status_code >= 400:
            raise RuntimeError(f"HTTP {response.status_code}: {response.text}")
        return response.json()


def test_authority_records_and_reads_back_non_stub_domain_task_and_run() -> None:
    transport = FakeResearchServiceTransport()
    client = ResearchAuthorityHttpClient(
        "http://research-authority",
        transport=transport,
    )
    task = _task()
    task_receipt = client.ensure_task(
        task,
        approval_decision_id="approval-a",
        approver="reviewer-a",
        approved_at="2026-07-26T09:00:00Z",
        checksum="sha256:spec-a",
    )
    run_receipt = client.ensure_run(
        task_receipt.authority_task_id,
        _run(task),
        approval_decision_id="approval-a",
    )

    assert task_receipt.task == task
    assert run_receipt.run.backend_id == "replication_gate"
    assert run_receipt.record["adapter"] == "manual"
    assert run_receipt.record["status"] == "completed"
    assert run_receipt.record["production_activation"] == "disabled"
    assert client.list_runs(
        tenant_id="tenant-a",
        strategy_spec_id="reg-strategy-spec-a",
    ) == [run_receipt.run]


def test_real_research_service_boundary_persists_domain_payload_and_readback() -> None:
    module = _load_research_service_module()
    service_client = TestClient(module.app)
    client = ResearchAuthorityHttpClient(
        "http://research-orchestrator.test",
        transport=FastApiTransport(service_client),
        auth_token="alpha-replication-worker:service",
    )
    task = _task()

    task_receipt = client.ensure_task(
        task,
        approval_decision_id="approval-a",
        approver="reviewer-a",
        approved_at="2026-07-26T09:00:00Z",
        checksum="sha256:spec-a",
    )
    run_receipt = client.ensure_run(
        task_receipt.authority_task_id,
        _run(task),
        approval_decision_id="approval-a",
    )

    stored_task = module.store.get_task(task_receipt.authority_task_id)
    stored_run = module.store.get_run(run_receipt.authority_run_id)
    assert stored_task["constraints"]["experiment_task"] == task.to_dict()
    assert stored_run["parameters"]["experiment_run"] == run_receipt.run.to_dict()
    assert stored_run["adapter"] == "manual"
    assert stored_run["status"] == "completed"
    assert stored_run["production_activation"] == "disabled"
    assert len(module.store.list_tasks()) == 1
    assert len(module.store.list_runs()) == 1


def test_authority_idempotency_converges_duplicate_restart_once() -> None:
    transport = FakeResearchServiceTransport()
    client = ResearchAuthorityHttpClient(
        "http://research-authority",
        transport=transport,
    )
    task = _task()

    first_task = client.ensure_task(
        task,
        approval_decision_id="approval-a",
        approver="reviewer-a",
        approved_at="2026-07-26T09:00:00Z",
        checksum="sha256:spec-a",
    )
    second_task = client.ensure_task(
        task,
        approval_decision_id="approval-a",
        approver="reviewer-a",
        approved_at="2026-07-26T09:00:00Z",
        checksum="sha256:spec-a",
    )
    first_run = client.ensure_run(
        first_task.authority_task_id,
        _run(task),
        approval_decision_id="approval-a",
    )
    second_run = client.ensure_run(
        second_task.authority_task_id,
        _run(task),
        approval_decision_id="approval-a",
    )

    assert first_task.authority_task_id == second_task.authority_task_id
    assert first_run.authority_run_id == second_run.authority_run_id
    assert len(transport.tasks) == 1
    assert len(transport.runs) == 1


def test_authority_rejects_stub_or_tampered_readback() -> None:
    transport = FakeResearchServiceTransport()
    client = ResearchAuthorityHttpClient(
        "http://research-authority",
        transport=transport,
    )
    task = _task()
    receipt = client.ensure_task(
        task,
        approval_decision_id="approval-a",
        approver="reviewer-a",
        approved_at="2026-07-26T09:00:00Z",
        checksum="sha256:spec-a",
    )
    run = _run(task)
    transport.run_ids_by_key[run.metadata["idempotency_key"]] = "rrun-stub"
    transport.runs["rrun-stub"] = {
        "run_id": "rrun-stub",
        "task_id": receipt.authority_task_id,
        "adapter": "stub",
        "status": "completed",
        "production_activation": "disabled",
        "parameters": {
            "record_type": "ExperimentRun",
            "approval_decision_id": "approval-a",
            "producer_backend": "stub",
            "experiment_run": run.to_dict(),
        },
    }

    with pytest.raises(ResearchAuthorityError, match="stub authority runs"):
        client.ensure_run(
            receipt.authority_task_id,
            run,
            approval_decision_id="approval-a",
        )


def test_authority_rejects_exploratory_mutation_and_stub_run_and_verifies_artifact_readback() -> None:
    module = _load_research_service_module()
    service_client = TestClient(module.app)
    client = ResearchAuthorityHttpClient(
        "http://research-orchestrator.test",
        transport=FastApiTransport(service_client),
        auth_token="alpha-replication-worker:service",
    )

    # 1. Exploratory task cannot enter formal Experiment Authority.
    exploratory_task = ExperimentTask.from_dict(
        {
            **_task().to_dict(),
            "task_id": "etask-exploratory-reject",
            "idempotency_key": "exploratory-reject-key",
            "metadata": {"research_mode": "exploratory"},
        }
    )
    with pytest.raises(ResearchAuthorityError) as exc_exp:
        client.ensure_task(
            exploratory_task,
            approval_decision_id="approval-a",
            approver="reviewer-a",
            approved_at="2026-07-26T09:00:00Z",
            checksum="sha256:" + "a" * 64,
        )
    assert exc_exp.value.reason == "exploratory_cannot_enter_formal_experiment"

    # 2. Forbidden mutation directive rejected fail-closed.
    mut_task = ExperimentTask.from_dict(
        {
            **_task().to_dict(),
            "task_id": "etask-mutation-reject",
            "idempotency_key": "mutation-reject-key",
            "metadata": {"promote_to_paper": True},
        }
    )
    with pytest.raises(ResearchAuthorityError) as exc_mut:
        client.ensure_task(
            mut_task,
            approval_decision_id="approval-a",
            approver="reviewer-a",
            approved_at="2026-07-26T09:00:00Z",
            checksum="sha256:" + "a" * 64,
        )
    assert exc_mut.value.reason == "forbidden_capability"

    # 3. Valid formal task + run + artifact GET readback + tenant isolation.
    task = _task()
    task_receipt = client.ensure_task(
        task,
        approval_decision_id="approval-a",
        approver="reviewer-a",
        approved_at="2026-07-26T09:00:00Z",
        checksum="sha256:spec-a",
    )
    stub_run = ExperimentRun.from_dict(
        {
            **_run(task).to_dict(),
            "run_id": "erun-stub-rejected",
            "backend_id": "stub_backtest",
        }
    )
    with pytest.raises(ResearchAuthorityError) as exc_stub:
        client.ensure_run(
            task_receipt.authority_task_id,
            stub_run,
            approval_decision_id="approval-a",
        )
    assert exc_stub.value.reason == "stub_worker_forbidden"

    run_receipt = client.ensure_run(
        task_receipt.authority_task_id,
        _run(task),
        approval_decision_id="approval-a",
    )
    art_receipt = client.ensure_artifact(
        run_receipt.authority_run_id,
        artifact_type="backtest_result",
        artifact_family="vectorbt_backtest",
        title="Authoritative backtest artifact",
        storage_ref={"backend": "object_store", "path": "research/vectorbt/strat-a/1.0.0/artifact.json"},
        checksum="sha256:" + "f" * 64,
        idempotency_key="art-idem-a",
        tenant_id="tenant-a",
        metadata={"real_backend": True, "stub": False},
    )
    assert art_receipt.checksum == "sha256:" + "f" * 64
    assert art_receipt.record["artifact_state"] == "draft"
    assert art_receipt.record["deployment_stage"] == "none"

    with pytest.raises(ResearchAuthorityError) as exc_iso:
        client.get_run_artifacts(run_receipt.authority_run_id, tenant_id="tenant-b")
    assert exc_iso.value.reason == "tenant_isolation_denied"

    # 4. P3-A legacy run readback without owner_measurement returns explicit unknown/pending fields.
    from services.research.experiment_orchestrator.persona_research_workflow import (
        extract_authority_run_measurement,
    )

    legacy_meas = extract_authority_run_measurement(
        authority=client,
        tenant_id="tenant-a",
        authority_run_id=run_receipt.authority_run_id,
        persona_id="persona-a",
    )
    assert legacy_meas["legacy_run_without_measurement"] is True
    assert legacy_meas["owner_measurement"]["cost"]["amount"] == "unknown"
    assert legacy_meas["owner_measurement"]["cost"]["is_estimated"] is True
    assert legacy_meas["owner_measurement"]["timing"]["monotonic_duration_ms"] == "unknown"
    assert legacy_meas["owner_measurement"]["reproducibility"]["status"] == "unavailable"


def _mint_strict_jwt(secret: str, *, sub: str, tenant_id: str, roles: list[str], iss: str, aud: str) -> str:
    import base64
    import hashlib
    import hmac
    import json
    import time

    now = int(time.time())
    enc = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=")
    head = enc(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = enc(
        json.dumps(
            {
                "sub": sub,
                "service": sub,
                "tenant_id": tenant_id,
                "allowed_tenants": [tenant_id],
                "roles": roles,
                "scope": "pantheon:dev-owner-read",
                "iss": iss,
                "aud": aud,
                "iat": now - 5,
                "nbf": now - 5,
                "exp": now + 3600,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    )
    sig = enc(hmac.new(secret.encode(), head + b"." + body, hashlib.sha256).digest())
    return (head + b"." + body + b"." + sig).decode("ascii")


def test_authority_strict_mode_reads_token_file_and_fails_closed_without_placeholder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "strict-authority-test-secret-" * 2
    iss, aud = "authority-issuer", "authority-audience"
    monkeypatch.setenv("PANTHEON_RESEARCH_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", secret)
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_ISSUER", iss)
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_AUDIENCE", aud)
    for var in (
        "ALPHA_REPLICATION_RESEARCH_SERVICE_TOKEN",
        "ALPHA_REPLICATION_RESEARCH_SERVICE_TOKEN_FILE",
        "RESEARCH_AUTHORITY_READ_TOKEN",
        "RESEARCH_AUTHORITY_READ_TOKEN_FILE",
        "PANTHEON_RESEARCH_SERVICE_TOKEN",
        "PANTHEON_RESEARCH_SERVICE_TOKEN_FILE",
        "RESEARCH_SERVICE_TOKEN",
        "RESEARCH_SERVICE_TOKEN_FILE",
        "PANTHEON_TENANT_ID",
        "PANTHEON_BFF_TENANT_ID",
    ):
        monkeypatch.delenv(var, raising=False)

    module = _load_research_service_module()
    service_client = TestClient(module.app)
    seen_auth: list[str | None] = []

    def _recording_transport(method: str, path: str, body: dict | None, *, headers: dict | None = None):
        seen_auth.append((headers or {}).get("Authorization"))
        response = service_client.request(method, path, json=body, headers=headers)
        if response.status_code >= 400:
            raise ResearchAuthorityError(
                f"research authority {method} {path} returned HTTP {response.status_code}: {response.text}"
            )
        return response.json()

    # 1. No credential configured -> no Authorization placeholder sent, strict 401.
    bare_client = ResearchAuthorityHttpClient("http://research.test", transport=_recording_transport)
    with pytest.raises(ResearchAuthorityError, match="HTTP 401"):
        bare_client.list_runs(tenant_id="tenant-a")
    assert seen_auth[-1] is None

    # 2. Missing or unsafe *_TOKEN_FILE fails closed with research_auth_credential_unavailable.
    missing_file = tmp_path / "missing-token"
    monkeypatch.setenv("ALPHA_REPLICATION_RESEARCH_SERVICE_TOKEN_FILE", str(missing_file))
    with pytest.raises(ResearchAuthorityError) as exc_missing:
        bare_client.list_runs(tenant_id="tenant-a")
    assert exc_missing.value.reason == "research_auth_credential_unavailable"

    insecure_file = tmp_path / "insecure-token"
    insecure_file.write_text("x", encoding="utf-8")
    insecure_file.chmod(0o644)
    monkeypatch.setenv("ALPHA_REPLICATION_RESEARCH_SERVICE_TOKEN_FILE", str(insecure_file))
    with pytest.raises(ResearchAuthorityError) as exc_mode:
        bare_client.list_runs(tenant_id="tenant-a")
    assert exc_mode.value.reason == "research_auth_credential_unavailable"

    # 3. Mode-0600 HS256 JWT token file authenticates ensure_run/get_run/list_runs in strict mode.
    jwt_token = _mint_strict_jwt(
        secret, sub="alpha-replication-reader", tenant_id="tenant-a", roles=["viewer"], iss=iss, aud=aud
    )
    token_file = tmp_path / "ALPHA_REPLICATION_RESEARCH_SERVICE_TOKEN"
    token_file.write_text(jwt_token, encoding="utf-8")
    token_file.chmod(0o600)
    monkeypatch.setenv("ALPHA_REPLICATION_RESEARCH_SERVICE_TOKEN_FILE", str(token_file))

    monkeypatch.setenv("PANTHEON_TENANT_ID", "tenant-a")
    client = ResearchAuthorityHttpClient("http://research.test", transport=_recording_transport)
    task = _task()
    task_receipt = client.ensure_task(
        task,
        approval_decision_id="approval-a",
        approver="reviewer-a",
        approved_at="2026-07-26T09:00:00Z",
        checksum="sha256:spec-a",
    )
    run_receipt = client.ensure_run(task_receipt.authority_task_id, _run(task), approval_decision_id="approval-a")
    # tenant_id=None resolves X-Tenant-Id from PANTHEON_TENANT_ID (or self._tenant_id)
    assert client.list_runs(tenant_id=None, strategy_spec_id="reg-strategy-spec-a") == [run_receipt.run]
    assert client.get_run(run_receipt.authority_run_id, tenant_id=None)["run_id"] == run_receipt.authority_run_id

    # Cross-tenant read denied
    with pytest.raises(ResearchAuthorityError) as exc_cross:
        client.get_run(run_receipt.authority_run_id, tenant_id="tenant-b")
    assert exc_cross.value.reason == "tenant_isolation_denied"
