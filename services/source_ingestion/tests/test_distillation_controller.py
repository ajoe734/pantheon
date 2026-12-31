"""Tests for the Strategy Distillation supervised loop controller.
"""

from __future__ import annotations

import json
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Any
import copy
from dataclasses import replace
import pytest

from services.source_ingestion.connectors.base import SourceRecord, SourceRecordStatus
from services.source_ingestion.controller_state import ControllerState, ControllerStateError, ControllerStateStore
from services.source_ingestion.distillation_controller import (
    DistillationControllerConfig,
    DistillationControllerError,
    refresh_runtime_identity,
    run_controller_tick,
)
from services.source_ingestion.strategy_seed_store import StrategySpecSeedStore
from services.source_ingestion.distillation_worker import (
    DistillationJobQueue,
    DistillationJobStatus,
    MARKET_SOURCE_SKIP_REASON,
    source_version_digest,
)


class DummyLoopWriter:
    def __init__(self) -> None:
        self.successes = []
        self.ticks = []
        self.failures = []

    async def record_success(self, **kwargs: Any) -> None:
        self.successes.append(kwargs)

    async def record_tick(self, **kwargs: Any) -> None:
        self.ticks.append(kwargs)

    async def record_failure(self, **kwargs: Any) -> None:
        self.failures.append(kwargs)


def _replay_fixture(tmp_path):
    from services.source_ingestion.distillation_worker import (
        DistillationJob, RegistrySyncRequest, _synthesize_evidence_item,
        _synthesize_evidence_bundle,
    )
    from services.source_ingestion.strategy_seed_builder import StrategySpecSeedBuilder

    source = _normalized_source(tenant_id="test")
    digest = source_version_digest(source)
    job = DistillationJob(
        job_id="distill-fixture", source_id=source.source_id, idempotency_key=digest,
        status=DistillationJobStatus.LEASED, source_digest=digest,
        enqueued_at="2026-11-13T00:00:00Z",
    )
    item = _synthesize_evidence_item(source, digest)
    bundle = _synthesize_evidence_bundle(source, item, digest)
    seed = StrategySpecSeedBuilder().build_seed(
        bundle, source_records=[source], evidence_items=[item],
        created_at="2026-11-18T00:00:00Z",
    )
    request = RegistrySyncRequest(source, seed, job, item, bundle, digest)
    config = DistillationControllerConfig(
        database_url="unused", registry_url="http://unused", interval_seconds=60,
        max_ticks=1, state_path=tmp_path / "state", alive_path=None,
        job_queue_path=tmp_path / "queue", seed_store_path=tmp_path / "seeds",
        evidence_store_path=tmp_path / "evidence", source_dirs=[],
    )
    return request, config


def _stored_draft(payload):
    entry = copy.deepcopy(payload)
    entry["artifact_type"] = "strategy_spec"
    entry["metadata"]["strategy_spec"] = entry.pop("strategy_spec")
    return {"entry": entry}


@pytest.mark.parametrize("timestamp", [
    "2026-11-13T15:17:11Z", "2026-11-13T20:31:43Z", "2026-11-13T20:28:30Z",
])
@pytest.mark.parametrize("write_race", [False, True])
def test_registry_replay_recovers_only_retained_creation_time(tmp_path, monkeypatch, timestamp, write_race):
    from services.source_ingestion.distillation_controller import (
        _build_registry_payload, _make_registry_sync, _registry_entry_matches_expected,
        _versioned_registry_id,
    )
    request, config = _replay_fixture(tmp_path)
    registry_id = _versioned_registry_id(request.source, request.job)
    original = _build_registry_payload(
        request=replace(request, seed=replace(request.seed, created_at=timestamp)),
        registry_id=registry_id,
    )
    stored = _stored_draft(original)
    before = copy.deepcopy(stored)
    later = _build_registry_payload(request=request, registry_id=registry_id)
    assert not _registry_entry_matches_expected(stored, later)
    reads = iter([None, stored] if write_race else [stored])
    monkeypatch.setattr("services.source_ingestion.distillation_controller._get_registry_entry", lambda *a: next(reads))
    posts = []
    monkeypatch.setattr("services.source_ingestion.distillation_controller._register_strategy_spec_if_absent", lambda *a: posts.append(a))
    result = _make_registry_sync(config)(request)
    assert result.status == ("synced" if write_race else "already_terminal")
    assert result.checksum == original["checksum"] != later["checksum"]
    assert len(posts) == int(write_race)
    assert stored == before
    assert request.seed.created_at == "2026-11-18T00:00:00Z"


@pytest.mark.parametrize("field", [
    "tenant_id", "source_digest", "source_event_version", "distillation_job_id",
    "checksum", "strategy_id", "producer_run_id", "lineage", "storage_ref",
    "evaluation_summary", "spec_content", "missing_timestamp", "invalid_timestamp",
    "naive_timestamp", "unversioned", "non_draft",
])
def test_registry_replay_rejects_real_conflict(tmp_path, monkeypatch, field):
    from services.source_ingestion.distillation_controller import (
        _build_registry_payload, _make_registry_sync, _versioned_registry_id,
    )
    request, config = _replay_fixture(tmp_path)
    registry_id = _versioned_registry_id(request.source, request.job)
    original = _build_registry_payload(
        request=request, registry_id=registry_id, created_at="2026-11-13T15:17:11Z",
    )
    stored = _stored_draft(original)
    entry = stored["entry"]
    meta = entry["metadata"]
    if field == "tenant_id":
        meta[field] = "other-tenant"
    elif field in {"source_digest", "source_event_version", "distillation_job_id"}:
        meta["distillation"][field] = "different"
    elif field == "spec_content":
        meta["strategy_spec"]["title"] = "different"
    elif field.endswith("timestamp"):
        meta["strategy_spec"]["provenance"]["created_at"] = {
            "missing_timestamp": None, "invalid_timestamp": "invalid",
            "naive_timestamp": "2026-11-13T15:17:11",
        }[field]
    elif field == "unversioned":
        request = replace(request, job=replace(request.job, source_digest=""), version_key=None)
        # Keep the lookup identity consistent with this legacy job.
        entry["registry_id"] = _versioned_registry_id(request.source, request.job)
    elif field == "non_draft":
        entry["artifact_state"] = "candidate"
    else:
        entry[field] = "different"
    before = copy.deepcopy(stored)
    monkeypatch.setattr("services.source_ingestion.distillation_controller._get_registry_entry", lambda *a: stored)
    monkeypatch.setattr("services.source_ingestion.distillation_controller._register_strategy_spec_if_absent", lambda *a: pytest.fail("must not overwrite conflict"))
    with pytest.raises(RuntimeError, match="conflicting"):
        _make_registry_sync(config)(request)
    assert stored == before


def _normalized_source(
    source_id: str = "src-tw-001",
    title: str = "LightGBM TW equity momentum factor paper",
    source_type: str = "internal_note",
    trust_score: float = 0.8,
    **metadata_overrides: Any,
) -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
        connector_id="conn-papers",
        source_type=source_type,
        title=title,
        content_ref=f"https://doi.org/10.1000/{source_id}",
        status="normalized",
        metadata={
            "trust_score": trust_score,
            "access_scope": ["research"],
            "license_scope": "internal",
            "keywords": ["momentum", "lightgbm", "equity"],
            "strategy_seed": {
                "hypothesis": "Dummy hypothesis",
                "asset_class": ["equity"],
                "market_scope": ["Taiwan"],
                "holding_period": "5 days",
                "required_data": ["OHLCV"],
                "backend_hint": "qlib",
                "feature_hints": ["momentum"],
                "label_hints": ["return"],
                "risk_notes": ["none"],
            },
            **metadata_overrides,
        },
    )


def test_distillation_controller_tick_success(tmp_path, monkeypatch) -> None:
    # 1. Setup paths
    evidence_path = tmp_path / "source_evidence.jsonl"
    job_queue_path = tmp_path / "job_queue.jsonl"
    seed_store_path = tmp_path / "seeds.jsonl"
    state_path = tmp_path / "controller_state.json"
    alive_path = tmp_path / "controller_alive"
    
    # Pre-populate source evidence JSONL with a normalized record
    record = _normalized_source("src-note-test-001", tenant_id="test")
    with open(evidence_path, "w", encoding="utf-8") as f:
        f.write(json.dumps({"record_type": "source_record", "payload": record.to_dict()}) + "\n")
        
    config = DistillationControllerConfig(
        database_url="postgresql://test:test@localhost:5432/test",
        registry_url="http://mock-registry:8087",
        interval_seconds=60,
        max_ticks=1,
        state_path=state_path,
        alive_path=alive_path,
        job_queue_path=job_queue_path,
        seed_store_path=seed_store_path,
        evidence_store_path=evidence_path,
        source_dirs=[tmp_path],
    )
    
    state = ControllerState(
        controller_id="test-controller",
        controller_name="test-distillation-controller",
        environment="test",
        tenant_id="test",
        deployment={"git_sha": "test-sha"},
    )
    state_store = ControllerStateStore(state_path)
    state_store.save(state)
    
    writer = DummyLoopWriter()

    # Mock registry HTTP requests. The store is stateful because the sync path
    # only acknowledges a job after a terminal readback of the write.
    registry_queries: list[str] = []
    registry_registrations: list[dict] = []
    registry_store: dict[str, dict] = {}

    def mock_get_registry_entry(url: str, registry_id: str) -> dict | None:
        registry_queries.append(registry_id)
        return registry_store.get(registry_id)

    def mock_register_strategy_spec(url: str, payload: dict) -> dict:
        registry_registrations.append(payload)
        metadata = dict(payload.get("metadata") or {})
        if isinstance(payload.get("strategy_spec"), dict):
            metadata.setdefault("strategy_spec", payload["strategy_spec"])
        entry = {
            **payload,
            "artifact_type": "strategy_spec",
            "artifact_state": "draft",
            "lineage": {
                "parent_registry_ids": None,
                **dict(payload.get("lineage") or {}),
                "source_strategy_spec_id": None,
            },
            "metadata": metadata,
        }
        entry.pop("strategy_spec", None)
        entry.pop("source_digest", None)
        registry_store[payload["registry_id"]] = {"entry": entry}
        return {"entry": entry}

    monkeypatch.setattr("services.source_ingestion.distillation_controller._get_registry_entry", mock_get_registry_entry)
    monkeypatch.setattr("services.source_ingestion.distillation_controller._register_strategy_spec_if_absent", mock_register_strategy_spec)

    # 2. Run tick
    res = run_controller_tick(config=config, state=state, store=state_store, writer=writer)

    # 3. Assertions
    assert res["status"] == "success"
    assert res["reconcile"]["created"] == 1
    assert res["actual"]["synced_count"] == 1

    digest = source_version_digest(record).removeprefix("sha256:")
    expected_registry_id = f"reg-strategy-spec-src-note-test-001-{digest[:12]}"
    # One pre-write probe plus one terminal readback of the same versioned id.
    assert registry_queries == [expected_registry_id, expected_registry_id]
    assert len(registry_registrations) == 1
    assert registry_registrations[0]["registry_id"] == expected_registry_id
    assert registry_registrations[0]["source_digest"] == source_version_digest(record)
    assert len(writer.successes) == 1
    assert writer.successes[0]["loop_id"] == "strategy_distillation"
    assert alive_path.exists()

    # Published fields must project as admissible controller truth.
    import importlib
    from datetime import datetime, timedelta, timezone

    import jsonschema

    published = writer.successes[0]
    now = datetime.now(timezone.utc)
    lease_seconds = published["lease_duration_seconds"]
    assert lease_seconds >= config.interval_seconds + 30
    row = {
        "loop_id": published["loop_id"],
        "tenant_id": state.tenant_id,
        "environment": state.environment,
        "controller_id": state.controller_id,
        "controller_name": state.controller_name,
        "deployment_sha": "test-sha",
        "desired_state_query": None,
        "actual_state_query": None,
        "desired_state": published["desired_state"],
        "downstream_actual_state": published["downstream_actual_state"],
        "last_heartbeat_at": now,
        "last_tick_at": None,
        "last_success_at": now,
        "last_failure_at": None,
        "last_failure_reason": None,
        "last_repair_at": None,
        "last_repair_reason": None,
        "backlog": published["backlog"],
        "lag": None,
        "dlq_count": None,
        "evidence_refs": published["evidence_refs"],
        "truth_level": published["truth_level"],
        "lease_token": "token",
        "lease_expires_at": now + timedelta(seconds=lease_seconds),
        "payload": published["payload"],
    }
    schema = json.loads(
        (Path(__file__).resolve().parents[3] / "schemas" / "loop-controller-record.schema.json").read_text()
    )
    jsonschema.Draft7Validator(schema).validate(json.loads(json.dumps(row, default=lambda v: v.isoformat())))
    projector = importlib.import_module("services.loop-control.projector")
    # Steady state: the next tick is one interval away; the record must stay healthy.
    later = now + timedelta(seconds=config.interval_seconds)
    projected = projector.project_controller_record_to_bff(row, now=later)
    assert projected["desired_state_presence"]["authoritative"] is True
    assert projected["downstream_actual_state"]["authoritative"] is True
    assert projected["evidence_refs"]
    assert projected["controller_health"]["status"] == "healthy"


def test_distillation_controller_tick_processes_pre_admitted_job_without_reenqueue(
    tmp_path, monkeypatch
) -> None:
    """L12-GAP-F02: a job admitted at commit time (the ingest-side event
    admission path) must be picked up and processed by the controller's
    tick without catch_up enqueueing a duplicate job for it."""
    evidence_path = tmp_path / "source_evidence.jsonl"
    job_queue_path = tmp_path / "job_queue.jsonl"
    seed_store_path = tmp_path / "seeds.jsonl"
    state_path = tmp_path / "controller_state.json"
    alive_path = tmp_path / "controller_alive"

    record = _normalized_source("src-note-test-003", tenant_id="test")
    with open(evidence_path, "w", encoding="utf-8") as f:
        f.write(json.dumps({"record_type": "source_record", "payload": record.to_dict()}) + "\n")

    # Simulate the source-ingest side: the normalized SourceRecord commit
    # already admitted its job to the queue, before this tick ever runs.
    pre_admitted = DistillationJobQueue(job_queue_path).enqueue_source_record(record)

    config = DistillationControllerConfig(
        database_url="postgresql://test:test@localhost:5432/test",
        registry_url="http://mock-registry:8087",
        interval_seconds=60,
        max_ticks=1,
        state_path=state_path,
        alive_path=alive_path,
        job_queue_path=job_queue_path,
        seed_store_path=seed_store_path,
        evidence_store_path=evidence_path,
        source_dirs=[tmp_path],
    )

    state = ControllerState(
        controller_id="test-controller",
        controller_name="test-distillation-controller",
        environment="test",
        tenant_id="test",
        deployment={"git_sha": "test-sha"},
    )
    state_store = ControllerStateStore(state_path)
    state_store.save(state)

    writer = DummyLoopWriter()

    registry_store: dict[str, dict] = {}

    def mock_get_registry_entry(url: str, registry_id: str) -> dict | None:
        return registry_store.get(registry_id)

    def mock_register_strategy_spec(url: str, payload: dict) -> dict:
        metadata = dict(payload.get("metadata") or {})
        if isinstance(payload.get("strategy_spec"), dict):
            metadata.setdefault("strategy_spec", payload["strategy_spec"])
        entry = {
            **payload,
            "artifact_type": "strategy_spec",
            "artifact_state": "draft",
            "lineage": {"parent_registry_ids": None, **dict(payload.get("lineage") or {}), "source_strategy_spec_id": None},
            "metadata": metadata,
        }
        entry.pop("strategy_spec", None)
        entry.pop("source_digest", None)
        registry_store[payload["registry_id"]] = {"entry": entry}
        return {"entry": entry}

    monkeypatch.setattr("services.source_ingestion.distillation_controller._get_registry_entry", mock_get_registry_entry)
    monkeypatch.setattr("services.source_ingestion.distillation_controller._register_strategy_spec_if_absent", mock_register_strategy_spec)

    res = run_controller_tick(config=config, state=state, store=state_store, writer=writer)

    assert res["status"] == "success"
    # catch_up's own enqueue step found the job already admitted: nothing new
    # to enqueue, but the pre-admitted job still gets fully processed.
    assert res["reconcile"]["enqueued"] == 0
    assert res["reconcile"]["created"] == 1
    assert res["actual"]["synced_count"] == 1

    processed_job = DistillationJobQueue(job_queue_path).get(record.source_id, source_version_digest(record))
    assert processed_job.job_id == pre_admitted.job_id
    assert processed_job.status == "done"


def test_distillation_controller_immutable_protection(tmp_path, monkeypatch) -> None:
    # Setup paths
    evidence_path = tmp_path / "source_evidence.jsonl"
    job_queue_path = tmp_path / "job_queue.jsonl"
    seed_store_path = tmp_path / "seeds.jsonl"
    state_path = tmp_path / "controller_state.json"
    alive_path = tmp_path / "controller_alive"
    
    record = _normalized_source("src-note-test-002", tenant_id="test")
    with open(evidence_path, "w", encoding="utf-8") as f:
        f.write(json.dumps({"record_type": "source_record", "payload": record.to_dict()}) + "\n")
        
    config = DistillationControllerConfig(
        database_url="postgresql://test:test@localhost:5432/test",
        registry_url="http://mock-registry:8087",
        interval_seconds=60,
        max_ticks=1,
        state_path=state_path,
        alive_path=alive_path,
        job_queue_path=job_queue_path,
        seed_store_path=seed_store_path,
        evidence_store_path=evidence_path,
        source_dirs=[tmp_path],
    )
    
    state = ControllerState(
        controller_id="test-controller",
        controller_name="test-distillation-controller",
        environment="test",
        tenant_id="test",
        deployment={"git_sha": "test-sha"},
    )
    state_store = ControllerStateStore(state_path)
    state_store.save(state)
    
    writer = DummyLoopWriter()
    
    # Mock registry: report that the entry already exists and is APPROVED (immutable)
    def mock_get_registry_entry(url: str, registry_id: str) -> dict | None:
        return {"entry": {"registry_id": registry_id, "artifact_state": "approved"}}
        
    def mock_register_strategy_spec(url: str, payload: dict) -> dict:
        pytest.fail("Should not write to approved/immutable registry entry!")
        
    monkeypatch.setattr("services.source_ingestion.distillation_controller._get_registry_entry", mock_get_registry_entry)
    monkeypatch.setattr("services.source_ingestion.distillation_controller._register_strategy_spec_if_absent", mock_register_strategy_spec)
    
    # Run tick
    res = run_controller_tick(config=config, state=state, store=state_store, writer=writer)
    
    # Check that it was skipped and not synced
    assert res["status"] == "success"
    assert res["actual"]["synced_count"] == 0
    assert res["actual"]["skipped_immutable_count"] == 1


def test_distillation_does_not_revive_or_rewrite_retired_fallback_draft(tmp_path, monkeypatch) -> None:
    """STRATEGY-FALLBACK-DRAFT-RETIRE-20261125: a retired entry is immutable to distillation.

    The versioned Registry id of a source is stable, so a retired fallback draft is read back as
    ``retired``; distillation neither re-registers nor revives it and no lineage conflict is raised.
    """
    evidence_path = tmp_path / "source_evidence.jsonl"
    state_path = tmp_path / "controller_state.json"
    record = _normalized_source("src-note-test-003", tenant_id="test")
    with open(evidence_path, "w", encoding="utf-8") as f:
        f.write(json.dumps({"record_type": "source_record", "payload": record.to_dict()}) + "\n")
    config = DistillationControllerConfig(
        database_url="postgresql://test:test@localhost:5432/test",
        registry_url="http://mock-registry:8087",
        interval_seconds=60,
        max_ticks=1,
        state_path=state_path,
        alive_path=tmp_path / "controller_alive",
        job_queue_path=tmp_path / "job_queue.jsonl",
        seed_store_path=tmp_path / "seeds.jsonl",
        evidence_store_path=evidence_path,
        source_dirs=[tmp_path],
    )
    state = ControllerState(
        controller_id="test-controller",
        controller_name="test-distillation-controller",
        environment="test",
        tenant_id="test",
        deployment={"git_sha": "test-sha"},
    )
    state_store = ControllerStateStore(state_path)
    state_store.save(state)

    def mock_get_registry_entry(url: str, registry_id: str) -> dict | None:
        # Retired by the maintenance path: content differs from a fresh projection (last_actor, state).
        return {"entry": {
            "registry_id": registry_id,
            "artifact_state": "retired",
            "last_actor": {"actor_id": "registry-maintenance:fallback-draft-retire"},
            "metadata": {"distillation": {"source_id": "other"}},
        }}

    def mock_register_strategy_spec(url: str, payload: dict) -> dict:
        pytest.fail("Must not re-register or revive a retired fallback draft!")

    monkeypatch.setattr("services.source_ingestion.distillation_controller._get_registry_entry", mock_get_registry_entry)
    monkeypatch.setattr("services.source_ingestion.distillation_controller._register_strategy_spec_if_absent", mock_register_strategy_spec)

    res = run_controller_tick(config=config, state=state, store=state_store, writer=DummyLoopWriter())

    assert res["status"] == "success"
    assert res["actual"]["synced_count"] == 0
    assert res["actual"]["skipped_immutable_count"] == 1
    assert res["actual"]["sync_failures_count"] == 0


def test_distillation_registry_http_client_authorization_and_rotation(tmp_path, monkeypatch) -> None:
    from services.source_ingestion.distillation_controller import (
        _get_registry_entry,
        _register_strategy_spec_if_absent,
    )
    from unittest.mock import MagicMock

    token_file = tmp_path / "distillation_token"
    token_file.write_text("token-v1\n", encoding="utf-8")
    token_file.chmod(0o600)

    monkeypatch.setenv("DISTILLATION_REGISTRY_SERVICE_TOKEN_FILE", str(token_file))
    monkeypatch.setenv("DISTILLATION_REGISTRY_SERVICE_TOKEN", "stale-env-token")

    captured_requests = []

    def fake_urlopen(req, timeout=5):
        captured_requests.append(req)
        resp = MagicMock()
        resp.read.return_value = b'{"entry": {"registry_id": "test-id"}}'
        resp.__enter__.return_value = resp
        return resp

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    # 1. GET request with token-v1
    res1 = _get_registry_entry("http://registry:8087", "test-id")
    assert res1 == {"entry": {"registry_id": "test-id"}}
    req1 = captured_requests[-1]
    assert req1.get_method() == "GET"
    assert req1.get_header("Authorization") == "Bearer token-v1"
    assert req1.full_url == "http://registry:8087/api/registry/strategy-specs/test-id"

    # 2. POST request with token-v1
    res2 = _register_strategy_spec_if_absent("http://registry:8087", {"registry_id": "test-id"})
    assert res2 == {"entry": {"registry_id": "test-id"}}
    req2 = captured_requests[-1]
    assert req2.get_method() == "POST"
    assert req2.get_header("Authorization") == "Bearer token-v1"
    assert req2.get_header("Content-type") == "application/json"
    assert req2.full_url == "http://registry:8087/api/registry/strategy-specs"

    # 3. Rotate token in file: next call sees rotated token immediately
    token_file.write_text("token-v2\n", encoding="utf-8")

    _get_registry_entry("http://registry:8087", "test-id")
    req3 = captured_requests[-1]
    assert req3.get_header("Authorization") == "Bearer token-v2"

    _register_strategy_spec_if_absent("http://registry:8087", {"registry_id": "test-id"})
    req4 = captured_requests[-1]
    assert req4.get_header("Authorization") == "Bearer token-v2"


def test_distillation_registry_http_client_missing_blank_and_file_error(tmp_path, monkeypatch) -> None:
    from services.source_ingestion.distillation_controller import (
        _get_registry_entry,
        _register_strategy_spec_if_absent,
    )
    from unittest.mock import MagicMock

    captured_requests = []

    def fake_urlopen(req, timeout=5):
        captured_requests.append(req)
        resp = MagicMock()
        resp.read.return_value = b'{"entry": {"registry_id": "test-id"}}'
        resp.__enter__.return_value = resp
        return resp

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    # 1. Missing / unconfigured: preserves unauthenticated test/local behavior
    monkeypatch.delenv("DISTILLATION_REGISTRY_SERVICE_TOKEN_FILE", raising=False)
    monkeypatch.delenv("DISTILLATION_REGISTRY_SERVICE_TOKEN", raising=False)

    _get_registry_entry("http://registry:8087", "test-id")
    assert captured_requests[-1].get_header("Authorization") is None

    _register_strategy_spec_if_absent("http://registry:8087", {"registry_id": "test-id"})
    assert captured_requests[-1].get_header("Authorization") is None

    # 2. Blank env token: no header
    monkeypatch.setenv("DISTILLATION_REGISTRY_SERVICE_TOKEN", "   ")
    _get_registry_entry("http://registry:8087", "test-id")
    assert captured_requests[-1].get_header("Authorization") is None

    # 3. File error: raises RuntimeError and does not log credentials
    bad_token_file = tmp_path / "bad_token"
    bad_token_file.write_text("secret-value", encoding="utf-8")
    bad_token_file.chmod(0o644)  # Unsafe permission

    monkeypatch.setenv("DISTILLATION_REGISTRY_SERVICE_TOKEN_FILE", str(bad_token_file))

    with pytest.raises(RuntimeError) as exc_info_get:
        _get_registry_entry("http://registry:8087", "test-id")
    assert "Configured service credential unavailable" in str(exc_info_get.value)
    assert "secret-value" not in str(exc_info_get.value)

    with pytest.raises(RuntimeError) as exc_info_post:
        _register_strategy_spec_if_absent("http://registry:8087", {"registry_id": "test-id"})
    assert "Configured service credential unavailable" in str(exc_info_post.value)
    assert "secret-value" not in str(exc_info_post.value)


def test_restart_refreshes_identity_but_preserves_same_scope_progress(monkeypatch):
    monkeypatch.setenv("PANTHEON_TENANT_ID", "tenant-dev")
    monkeypatch.setenv("PANTHEON_ENV", "dev")
    monkeypatch.setenv("GIT_SHA", "new-sha")
    monkeypatch.setenv("IMAGE_DIGEST", "sha256:new-image")
    monkeypatch.setenv("BUILD_TIME", "new-build")
    monkeypatch.setenv("PANTHEON_CONTROLLER_NAME", "new-controller-name")
    state = ControllerState(
        controller_id="old-process", controller_name="old-name", environment="dev",
        tenant_id="tenant-dev", deployment={"git_sha": "old-sha"}, started_at="old-start",
    )
    state.record_success(desired_state={"cursor": 4}, reconcile={}, schedule={}, actual_readback={"done": 3})
    before = state.to_dict()
    assert refresh_runtime_identity(state) is state
    after = state.to_dict()
    assert after["deployment"] == {"git_sha": "new-sha", "image_digest": "sha256:new-image", "build_time": "new-build"}
    assert after["controller_id"] != before["controller_id"]
    assert after["controller_name"] == "new-controller-name"
    assert after["started_at"] != "old-start"
    for key in before.keys() - {"controller_id", "controller_name", "deployment", "started_at", "heartbeat_at"}:
        assert after[key] == before[key], key


@pytest.mark.parametrize("tenant,environment", [("other", "dev"), ("tenant-dev", "prod"), ("other", "prod")])
def test_restart_rejects_foreign_checkpoint_without_mutating_it(monkeypatch, tenant, environment):
    monkeypatch.setenv("PANTHEON_TENANT_ID", "tenant-dev")
    monkeypatch.setenv("PANTHEON_ENV", "dev")
    state = ControllerState(controller_id="old", controller_name="distill", environment=environment, tenant_id=tenant, deployment={"git_sha": "old"})
    before = state.to_dict()
    with pytest.raises(ControllerStateError, match="tenant/environment"):
        refresh_runtime_identity(state)
    assert state.to_dict() == before


@pytest.mark.parametrize("writer_unavailable", [False, True])
def test_failed_tick_publishes_failure_not_reconciled_proof(tmp_path, monkeypatch, writer_unavailable):
    config = DistillationControllerConfig(
        database_url="unused", registry_url="http://unused.invalid", interval_seconds=60, max_ticks=1,
        state_path=tmp_path / "state.json", alive_path=tmp_path / "alive",
        job_queue_path=tmp_path / "queue.sqlite", seed_store_path=tmp_path / "seeds.jsonl",
        evidence_store_path=tmp_path / "evidence.jsonl", source_dirs=[],
    )
    state = ControllerState(controller_id="process", controller_name="distill", environment="dev", tenant_id="tenant-dev", deployment={"git_sha": "current"})
    state.record_success(desired_state={}, reconcile={}, schedule={}, actual_readback={})
    last_success = state.last_success_at
    store = ControllerStateStore(config.state_path)
    writer = DummyLoopWriter()
    monkeypatch.setenv("PANTHEON_LOOP_ID", "L2")

    def fail_read(*args, **kwargs):
        raise ValueError("source repository failed")

    monkeypatch.setattr("services.source_ingestion.distillation_controller.read_source_records_for_tenant", fail_read)
    if writer_unavailable:
        async def fail_write(**kwargs):
            raise OSError("shared writer unavailable")
        monkeypatch.setattr(writer, "record_failure", fail_write)
    with pytest.raises(DistillationControllerError, match="source repository failed") as failure:
        run_controller_tick(config=config, state=state, store=store, writer=writer)
    assert failure.value.stage == "desired_read"
    persisted = store.load()
    assert persisted.last_success_at == last_success
    assert persisted.last_failure_at is not None
    assert persisted.last_failure_stage == "desired_read"
    assert persisted.consecutive_failures == 1
    assert not writer.successes and not writer.ticks
    assert config.alive_path.exists()  # liveness is deliberately not business success
    assert not config.job_queue_path.exists()  # no recovery or replay
    if not writer_unavailable:
        assert len(writer.failures) == 1
        report = writer.failures[0]
        assert report["loop_id"] == "L2"
        assert report["truth_level"] == "scheduled_tick"
        assert report["reason"].startswith("desired_read:")
        assert report["payload"]["error_stage"] == "desired_read"


def test_controller_redrives_transient_dead_letters_after_registry_recovers(tmp_path, monkeypatch) -> None:
    evidence_path = tmp_path / "source_evidence.jsonl"
    job_queue_path = tmp_path / "job_queue.jsonl"
    state_path = tmp_path / "controller_state.json"
    record = _normalized_source("src-note-test-003", tenant_id="test")
    evidence_path.write_text(
        json.dumps({"record_type": "source_record", "payload": record.to_dict()}) + "\n",
        encoding="utf-8",
    )
    config = DistillationControllerConfig(
        database_url="postgresql://test:test@localhost:5432/test",
        registry_url="http://mock-registry:8087",
        interval_seconds=60,
        max_ticks=1,
        state_path=state_path,
        alive_path=tmp_path / "alive",
        job_queue_path=job_queue_path,
        seed_store_path=tmp_path / "seeds.jsonl",
        evidence_store_path=evidence_path,
        source_dirs=[tmp_path],
        max_attempts=1,
    )
    state = ControllerState(
        controller_id="test-controller",
        controller_name="test-distillation-controller",
        environment="test",
        tenant_id="test",
        deployment={"git_sha": "test-sha"},
    )
    store = ControllerStateStore(state_path)
    store.save(state)
    registry = {"up": False, "entries": {}}

    def get_entry(url, registry_id):
        if not registry["up"]:
            raise RuntimeError("Failed to query registry: timed out")
        return registry["entries"].get(registry_id)

    def register(url, payload):
        metadata = dict(payload.get("metadata") or {})
        if isinstance(payload.get("strategy_spec"), dict):
            metadata.setdefault("strategy_spec", payload["strategy_spec"])
        entry = {
            **payload,
            "artifact_type": "strategy_spec",
            "artifact_state": "draft",
            "lineage": {
                "parent_registry_ids": None,
                **dict(payload.get("lineage") or {}),
                "source_strategy_spec_id": None,
            },
            "metadata": metadata,
        }
        entry.pop("strategy_spec", None)
        entry.pop("source_digest", None)
        registry["entries"][payload["registry_id"]] = {"entry": entry}
        return {"entry": entry}

    mod = "services.source_ingestion.distillation_controller"
    monkeypatch.setattr(f"{mod}._get_registry_entry", get_entry)
    monkeypatch.setattr(f"{mod}._register_strategy_spec_if_absent", register)

    # Retry pending: delivery is degraded (a failed tick).
    with pytest.raises(Exception, match="degraded"):
        run_controller_tick(config=config, state=state, store=store, writer=DummyLoopWriter())

    # Retries exhausted: only a dead letter remains, which is working with an
    # unresolved dead letter, not a failed tick; nothing is redriven.
    held = run_controller_tick(config=config, state=state, store=store, writer=DummyLoopWriter())
    assert held["controller_status"] == "working_with_unresolved_dead_letters"

    registry["up"] = True
    res = run_controller_tick(config=config, state=state, store=store, writer=DummyLoopWriter())
    assert res["status"] == "success"
    assert res["actual"]["outbox"]["dead_letter"] == 0
    assert res["actual"]["synced_count"] == 1


def _legacy_raw_refs_digest(source: SourceRecord) -> str:
    import hashlib
    from services.source_ingestion.distillation_worker import _canonical_json

    metadata = dict(source.metadata)
    for volatile_key in ("ingest_run_id", "source_ingest_run_id", "trace_id"):
        metadata.pop(volatile_key, None)
    identity = _canonical_json(
        {
            "source_id": source.source_id,
            "connector_id": source.connector_id,
            "source_type": source.source_type.value,
            "title": source.title,
            "content_ref": source.content_ref,
            "metadata": metadata,
        }
    )
    return "sha256:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()


def test_controller_processes_pending_and_dlq_jobs_persisted_under_previous_raw_refs_projection(
    tmp_path, monkeypatch
) -> None:
    import sqlite3
    from services.source_ingestion.distillation_worker import _canonical_json, _stable_job_id

    evidence_path = tmp_path / "source_evidence.jsonl"
    job_queue_path = tmp_path / "job_queue.sqlite3"
    seed_store_path = tmp_path / "seeds.jsonl"
    state_path = tmp_path / "controller_state.json"

    pending_initial = _normalized_source(
        "tw-official:tw_price_daily:TWSE:2330:e4b598d99f084c19",
        tenant_id="test",
        ingest_run_id="ingest-ac0cc7b00496",
        source_ingest_run_id="ingest-ac0cc7b00496",
        raw_storage_refs=[
            {"dataset": "TaiwanStockPrice", "raw_blob_path": "raw/run-1/2330.json", "sha256": "11" * 32}
        ],
    )
    dlq_initial = _normalized_source(
        "tw-official:tw_price_daily:TWSE:2317:aa11bb22cc33dd44",
        tenant_id="test",
        ingest_run_id="ingest-ac0cc7b00496",
        source_ingest_run_id="ingest-ac0cc7b00496",
        raw_storage_refs=[
            {"dataset": "TaiwanStockPrice", "raw_blob_path": "raw/run-1/2317.json", "sha256": "22" * 32}
        ],
    )

    queue = DistillationJobQueue(job_queue_path, default_max_attempts=1)
    pending_legacy_digest = _legacy_raw_refs_digest(pending_initial)
    pending_legacy_job_id = _stable_job_id(pending_initial.source_id, pending_legacy_digest)
    dlq_legacy_digest = _legacy_raw_refs_digest(dlq_initial)
    dlq_legacy_job_id = _stable_job_id(dlq_initial.source_id, dlq_legacy_digest)

    with sqlite3.connect(job_queue_path) as conn:
        for record, digest, job_id, status in (
            (pending_initial, pending_legacy_digest, pending_legacy_job_id, "pending"),
            (dlq_initial, dlq_legacy_digest, dlq_legacy_job_id, "dead_letter"),
        ):
            event_id = f"source-normalized:{record.source_id}:{digest}"
            idempotency_key = f"distill:{record.source_id}:{digest}"
            payload_json = _canonical_json(record.to_dict())
            conn.execute(
                """
                INSERT INTO distillation_source_versions (
                    source_id, source_digest, event_version, payload_json, committed_at
                ) VALUES (?, ?, 'source_record.normalized.v1', ?, 1792481535.0)
                """,
                (record.source_id, digest, payload_json),
            )
            conn.execute(
                """
                INSERT INTO distillation_outbox (
                    job_id, event_id, source_id, source_digest, event_version,
                    idempotency_key, status, enqueued_at, available_at, attempts, max_attempts, updated_at
                ) VALUES (?, ?, ?, ?, 'source_record.normalized.v1', ?, ?, 1792481535.0, 1792481535.0, ?, 1, 1792481535.0)
                """,
                (
                    job_id,
                    event_id,
                    record.source_id,
                    digest,
                    idempotency_key,
                    status,
                    1 if status == "dead_letter" else 0,
                ),
            )
            if status == "dead_letter":
                conn.execute(
                    """
                    INSERT INTO distillation_inbox (
                        event_id, job_id, payload_digest, status, attempts, last_error, updated_at
                    ) VALUES (?, ?, ?, 'dead_letter', 1, 'registry_sync_failed: RuntimeError: Failed to query registry: timed out', 1792481535.0)
                    """,
                    (event_id, job_id, digest),
                )
                conn.execute(
                    """
                    INSERT INTO distillation_dead_letters (
                        job_id, event_id, source_id, source_digest, payload_json, attempts, reason, created_at
                    ) VALUES (?, ?, ?, ?, ?, 1, 'registry_sync_failed: RuntimeError: Failed to query registry: timed out', 1792481535.0)
                    """,
                    (job_id, event_id, record.source_id, digest, payload_json),
                )
        conn.commit()

    # Desired state has re-ingested snapshots with new batch raw_storage_refs
    pending_reingested = _normalized_source(
        pending_initial.source_id,
        tenant_id="test",
        ingest_run_id="ingest-84555a4c38a4",
        source_ingest_run_id="ingest-84555a4c38a4",
        raw_storage_refs=[
            {"dataset": "TaiwanStockPrice", "raw_blob_path": "raw/run-2/2330.json", "sha256": "aa" * 32}
        ],
    )
    dlq_reingested = _normalized_source(
        dlq_initial.source_id,
        tenant_id="test",
        ingest_run_id="ingest-84555a4c38a4",
        source_ingest_run_id="ingest-84555a4c38a4",
        raw_storage_refs=[
            {"dataset": "TaiwanStockPrice", "raw_blob_path": "raw/run-2/2317.json", "sha256": "bb" * 32}
        ],
    )
    evidence_path.write_text(
        "\n".join(
            json.dumps({"record_type": "source_record", "payload": r.to_dict()})
            for r in (pending_reingested, dlq_reingested)
        )
        + "\n",
        encoding="utf-8",
    )

    config = DistillationControllerConfig(
        database_url="postgresql://test:test@localhost:5432/test",
        registry_url="http://mock-registry:8087",
        interval_seconds=60,
        max_ticks=1,
        state_path=state_path,
        alive_path=tmp_path / "alive",
        job_queue_path=job_queue_path,
        seed_store_path=seed_store_path,
        evidence_store_path=evidence_path,
        source_dirs=[tmp_path],
        max_attempts=1,
    )
    state = ControllerState(
        controller_id="test-controller",
        controller_name="test-distillation-controller",
        environment="test",
        tenant_id="test",
        deployment={"git_sha": "test-sha"},
    )
    store = ControllerStateStore(state_path)
    store.save(state)
    registry_entries: dict[str, dict] = {}

    def get_entry(url, registry_id):
        return registry_entries.get(registry_id)

    def register(url, payload):
        metadata = dict(payload.get("metadata") or {})
        if isinstance(payload.get("strategy_spec"), dict):
            metadata.setdefault("strategy_spec", payload["strategy_spec"])
        entry = {
            **payload,
            "artifact_type": "strategy_spec",
            "artifact_state": "draft",
            "lineage": {
                "parent_registry_ids": None,
                **dict(payload.get("lineage") or {}),
                "source_strategy_spec_id": None,
            },
            "metadata": metadata,
        }
        entry.pop("strategy_spec", None)
        entry.pop("source_digest", None)
        registry_entries[payload["registry_id"]] = {"entry": entry}
        return {"entry": entry}

    mod = "services.source_ingestion.distillation_controller"
    monkeypatch.setattr(f"{mod}._get_registry_entry", get_entry)
    monkeypatch.setattr(f"{mod}._register_strategy_spec_if_absent", register)

    res = run_controller_tick(
        config=config, state=state, store=store, writer=DummyLoopWriter(), queue=queue
    )
    assert res["status"] == "success"
    assert res["reconcile"]["enqueued"] == 0
    assert res["reconcile"]["processed"] == 2
    assert res["actual"]["synced_count"] == 2
    assert res["actual"]["outbox"]["dead_letter"] == 0
    assert queue.count() == 2
    assert queue.version_count(pending_initial.source_id) == 1
    assert queue.version_count(dlq_initial.source_id) == 1

    expected_pending_reg_id = (
        f"reg-strategy-spec-{pending_initial.source_id}-"
        f"{pending_legacy_digest.removeprefix('sha256:')[:12]}"
    )
    expected_dlq_reg_id = (
        f"reg-strategy-spec-{dlq_initial.source_id}-"
        f"{dlq_legacy_digest.removeprefix('sha256:')[:12]}"
    )
    assert set(registry_entries) == {expected_pending_reg_id, expected_dlq_reg_id}
    pending_job = queue.get(pending_initial.source_id, pending_legacy_digest)
    dlq_job = queue.get(dlq_initial.source_id, dlq_legacy_digest)
    assert pending_job.job_id == pending_legacy_job_id
    assert pending_job.source_digest == pending_legacy_digest
    assert pending_job.registry_id == expected_pending_reg_id
    assert dlq_job.job_id == dlq_legacy_job_id
    assert dlq_job.source_digest == dlq_legacy_digest
    assert dlq_job.registry_id == expected_dlq_reg_id


def test_build_registry_payload_accepts_previous_raw_refs_digest_and_rejects_tampered_digest(
    tmp_path
) -> None:
    from services.source_ingestion.distillation_controller import (
        _build_registry_payload,
        _versioned_registry_id,
    )
    from services.source_ingestion.distillation_worker import (
        DistillationJob,
        DistillationJobStatus,
        RegistrySyncRequest,
        _stable_job_id,
        _synthesize_evidence_bundle,
        _synthesize_evidence_item,
    )
    from services.source_ingestion.seed_materializer import (
        MaterializationMode,
        SeedMaterializationService,
    )

    source = _normalized_source(
        "tw-official:tw_price_daily:TWSE:2330:e4b598d99f084c19",
        tenant_id="test",
        raw_storage_refs=[
            {"dataset": "TaiwanStockPrice", "raw_blob_path": "raw/run-1/2330.json", "sha256": "11" * 32}
        ],
    )
    legacy_digest = _legacy_raw_refs_digest(source)
    assert legacy_digest != source_version_digest(source)

    item = _synthesize_evidence_item(source, legacy_digest)
    bundle = _synthesize_evidence_bundle(source, item, legacy_digest)
    seed_store = StrategySpecSeedStore(tmp_path / "seeds.jsonl")
    seed = SeedMaterializationService(store=seed_store, created_by="test").materialize(
        bundle,
        source_records=[source],
        evidence_items=[item],
        mode=MaterializationMode.CREATE_IF_ABSENT,
        requested_by="test",
        idempotency_key=f"distill:{source.source_id}:{legacy_digest}",
    ).seed
    job = DistillationJob(
        job_id=_stable_job_id(source.source_id, legacy_digest),
        source_id=source.source_id,
        idempotency_key=f"distill:{source.source_id}:{legacy_digest}",
        status=DistillationJobStatus.LEASED,
        enqueued_at="2026-10-20T07:32:05Z",
        source_digest=legacy_digest,
    )
    registry_id = _versioned_registry_id(source, job)
    payload = _build_registry_payload(
        request=RegistrySyncRequest(
            source=source,
            seed=seed,
            job=job,
            evidence_item=item,
            evidence_bundle=bundle,
            version_key=legacy_digest,
        ),
        registry_id=registry_id,
    )
    assert payload["registry_id"] == registry_id
    assert payload["source_digest"] == legacy_digest
    assert payload["metadata"]["distillation"]["source_digest"] == legacy_digest

    tampered_digest = "sha256:" + ("0" * 64)
    tampered_item = _synthesize_evidence_item(source, tampered_digest)
    tampered_bundle = _synthesize_evidence_bundle(source, tampered_item, tampered_digest)
    tampered_job = DistillationJob(
        job_id=_stable_job_id(source.source_id, tampered_digest),
        source_id=source.source_id,
        idempotency_key=f"distill:{source.source_id}:{tampered_digest}",
        status=DistillationJobStatus.LEASED,
        enqueued_at="2026-10-20T07:32:05Z",
        source_digest=tampered_digest,
    )
    with pytest.raises(RuntimeError, match="Registry sync source digest mismatch"):
        _build_registry_payload(
            request=RegistrySyncRequest(
                source=source,
                seed=seed,
                job=tampered_job,
                evidence_item=tampered_item,
                evidence_bundle=tampered_bundle,
                version_key=tampered_digest,
            ),
            registry_id=_versioned_registry_id(source, tampered_job),
        )


def test_controller_tick_with_only_market_sources_skips_registry_and_records_healthy_success(
    tmp_path, monkeypatch
) -> None:
    import importlib
    import jsonschema
    from services.source_ingestion.distillation_controller import (
        RegistrySyncRequest,
        _make_registry_sync,
    )
    from services.source_ingestion.distillation_worker import (
        DistillationJob,
        _stable_job_id,
        _synthesize_evidence_bundle,
        _synthesize_evidence_item,
    )
    from services.source_ingestion.seed_materializer import (
        MaterializationMode,
        SeedMaterializationService,
    )

    source_dir = tmp_path / "sources"
    source_dir.mkdir()
    evidence_path = tmp_path / "evidence.jsonl"
    market_sources = [
        _normalized_source(
            "tw-official:tw_price_daily:TWSE:2330:e4b598d99f084c19",
            title="TWSE 2330 daily price bar",
            source_type="market",
            tenant_id="test",
            symbol="2330",
        ),
        _normalized_source(
            "tw-official:tw_price_daily:TWSE:2317:99aabbccddeeff00",
            title="TWSE 2317 daily price bar",
            source_type="market",
            tenant_id="test",
            symbol="2317",
        ),
    ]
    with evidence_path.open("w", encoding="utf-8") as fh:
        for src in market_sources:
            fh.write(json.dumps({"record_type": "source_record", "payload": src.to_dict()}) + "\n")

    state_path = tmp_path / "state.json"
    config = DistillationControllerConfig(
        database_url="postgresql://fake",
        registry_url="http://fake-registry",
        interval_seconds=60,
        max_ticks=1,
        state_path=state_path,
        alive_path=tmp_path / "alive",
        job_queue_path=tmp_path / "jobs.jsonl",
        seed_store_path=tmp_path / "seeds.jsonl",
        evidence_store_path=evidence_path,
        source_dirs=[source_dir],
    )
    state = ControllerState(
        controller_id="test-controller",
        controller_name="test-distillation-controller",
        environment="test",
        tenant_id="test",
        deployment={"git_sha": "test-sha"},
    )
    state_store = ControllerStateStore(state_path)
    state_store.save(state)
    writer = DummyLoopWriter()

    registry_reads: list[str] = []
    registry_writes: list[dict[str, Any]] = []

    def forbidden_get_entry(url: str, registry_id: str) -> dict | None:
        registry_reads.append(registry_id)
        pytest.fail(f"Registry read must not occur for market source: {registry_id}")

    def forbidden_register(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        registry_writes.append(payload)
        pytest.fail(f"Registry write must not occur for market source: {payload.get('registry_id')}")

    mod = "services.source_ingestion.distillation_controller"
    monkeypatch.setattr(f"{mod}._get_registry_entry", forbidden_get_entry)
    monkeypatch.setattr(f"{mod}._register_strategy_spec_if_absent", forbidden_register)

    # Also verify direct _make_registry_sync guard makes zero HTTP calls for market sources.
    direct_sync = _make_registry_sync(config)
    m0 = market_sources[0]
    m0_digest = source_version_digest(m0)
    m0_item = _synthesize_evidence_item(m0, m0_digest)
    m0_bundle = _synthesize_evidence_bundle(m0, m0_item, m0_digest)
    temp_seeds = StrategySpecSeedStore(tmp_path / "direct_seeds.jsonl")
    m0_seed = SeedMaterializationService(store=temp_seeds, created_by="test").materialize(
        m0_bundle,
        source_records=[m0],
        evidence_items=[m0_item],
        mode=MaterializationMode.CREATE_IF_ABSENT,
        requested_by="test",
        idempotency_key=f"distill:{m0.source_id}:{m0_digest}",
    ).seed
    direct_res = direct_sync(
        RegistrySyncRequest(
            source=m0,
            seed=m0_seed,
            job=DistillationJob(
                job_id=_stable_job_id(m0.source_id, m0_digest),
                source_id=m0.source_id,
                idempotency_key=f"distill:{m0.source_id}:{m0_digest}",
                status=DistillationJobStatus.LEASED,
                enqueued_at="2026-11-06T00:00:00Z",
                source_digest=m0_digest,
            ),
            evidence_item=m0_item,
            evidence_bundle=m0_bundle,
            version_key=m0_digest,
        )
    )
    assert direct_res.status == "skipped"
    assert direct_res.reason == MARKET_SOURCE_SKIP_REASON
    assert direct_res.registry_id == ""

    res = run_controller_tick(config=config, state=state, store=state_store, writer=writer)
    assert res["status"] == "success"
    assert registry_reads == []
    assert registry_writes == []
    assert res["reconcile"]["enqueued"] == 2
    assert res["reconcile"]["processed"] == 2
    assert res["reconcile"]["created"] == 0
    assert res["reconcile"]["skipped"] == 2
    assert res["reconcile"]["failed"] == 0
    assert res["reconcile"]["registry_synced"] == 0
    assert res["actual"]["synced_count"] == 0
    assert res["actual"]["sync_failures_count"] == 0
    assert res["actual"]["pending_dead_letter_count"] == 0
    assert res["actual"]["terminal_drafts"] == []

    # Seeds are still materialized locally for market sources.
    seed_store = StrategySpecSeedStore(config.seed_store_path)
    assert len(seed_store.list_all()) == 2

    queue = DistillationJobQueue(config.job_queue_path)
    for src in market_sources:
        job = queue.get(src.source_id, source_version_digest(src))
        assert job is not None
        assert job.status == DistillationJobStatus.SKIPPED
        assert job.skip_reason == MARKET_SOURCE_SKIP_REASON
        assert job.registry_id is None
        assert job.attempts == 1
    assert queue.list_dead_letters() == []

    # LoopControllerWriter received healthy desired & downstream status and 0 terminal drafts in summary.
    assert len(writer.successes) == 1
    assert len(writer.failures) == 0
    recorded = writer.successes[0]
    assert recorded["desired_state"]["present"] is True
    assert recorded["desired_state"]["source"] == "source-ingest.normalized_source_records"
    assert recorded["desired_state"]["summary"] == "2 eligible normalized source records"
    assert recorded["downstream_actual_state"]["status"] == "ready"
    assert recorded["downstream_actual_state"]["source"] == "registry.distillation_job_queue"
    assert recorded["downstream_actual_state"]["summary"] == "0 terminal drafts; 0 dead letters"

    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    lease_seconds = recorded["lease_duration_seconds"]
    row = {
        "loop_id": recorded["loop_id"],
        "tenant_id": state.tenant_id,
        "environment": state.environment,
        "controller_id": state.controller_id,
        "controller_name": state.controller_name,
        "deployment_sha": "test-sha",
        "desired_state_query": None,
        "actual_state_query": None,
        "desired_state": recorded["desired_state"],
        "downstream_actual_state": recorded["downstream_actual_state"],
        "last_heartbeat_at": now,
        "last_tick_at": None,
        "last_success_at": now,
        "last_failure_at": None,
        "last_failure_reason": None,
        "last_repair_at": None,
        "last_repair_reason": None,
        "backlog": recorded["backlog"],
        "lag": None,
        "dlq_count": None,
        "evidence_refs": recorded["evidence_refs"],
        "truth_level": recorded["truth_level"],
        "lease_token": "token",
        "lease_expires_at": now + timedelta(seconds=lease_seconds),
        "payload": recorded["payload"],
    }
    schema = json.loads(
        (Path(__file__).resolve().parents[3] / "schemas" / "loop-controller-record.schema.json").read_text(
            encoding="utf-8"
        )
    )
    jsonschema.Draft7Validator(schema).validate(
        json.loads(json.dumps(row, default=lambda v: v.isoformat()))
    )
    projector = importlib.import_module("services.loop-control.projector")
    projected = projector.project_controller_record_to_bff(
        row,
        now=now + timedelta(seconds=config.interval_seconds),
    )
    assert projected["desired_state_presence"]["authoritative"] is True
    assert projected["downstream_actual_state"]["authoritative"] is True
    assert projected["controller_health"]["status"] == "healthy"


def test_controller_tick_internal_note_syncs_while_market_skips_and_approved_row_is_untouched(
    tmp_path, monkeypatch
) -> None:
    import copy

    source_dir = tmp_path / "sources"
    source_dir.mkdir()
    approved_registry_id = (
        "reg-strategy-spec-tw-official:tw_price_daily:TWSE:2330:e4b598d99f084c19-da7cb8297afb"
    )
    approved_entry = {
        "registry_id": approved_registry_id,
        "artifact_kind": "StrategySpec",
        "artifact_state": "approved",
        "status": "ACTIVE",
        "strategy_id": "strat-tw-2330-approved",
        "version": "1.0.0",
        "checksum": "chk-approved-2330",
        "payload": {
            "registry_id": approved_registry_id,
            "strategy_id": "strat-tw-2330-approved",
            "version": "1.0.0",
            "checksum": "chk-approved-2330",
            "status": "ACTIVE",
        },
    }

    historical_market = _normalized_source(
        "tw-official:tw_price_daily:TWSE:2330:e4b598d99f084c19",
        title="TWSE 2330 historical bar",
        source_type="market",
        tenant_id="test",
        ingest_run_id="ingest-run-old",
        raw_storage_refs=[
            {"dataset": "TaiwanStockPrice", "raw_blob_path": "raw/old/2330.json", "sha256": "11" * 32}
        ],
    )
    new_market = _normalized_source(
        "tw-official:tw_price_daily:TWSE:2454:1122334455667788",
        title="TWSE 2454 daily bar",
        source_type="market",
        tenant_id="test",
        ingest_run_id="ingest-run-new",
    )
    note_source = _normalized_source(
        "internal-note:desk:semi-cycle-20261106",
        title="Semiconductor inventory inflection note",
        source_type="internal_note",
        tenant_id="test",
    )

    queue_path = tmp_path / "jobs.jsonl"
    queue = DistillationJobQueue(queue_path)
    hist_digest = source_version_digest(historical_market)
    enqueued_hist = queue.enqueue_source_record(historical_market, requested_by="legacy", enqueued_at=1000.0)
    claimed_hist = queue.claim_due(worker_id="legacy", lease_seconds=30.0, now=1000.0)
    assert len(claimed_hist) == 1
    queue.mark_done(
        claimed_hist[0].job_id,
        seed_id="seed-legacy-2330",
        registry_id=approved_registry_id,
        strategy_id="strat-tw-2330-approved",
        version="1.0.0",
        checksum="chk-approved-2330",
        processed_at=1001.0,
        claim_token=claimed_hist[0].lease_token,
    )

    # Replay the historical market source with a newer ingest_run_id alongside a new market bar and an internal_note.
    replayed_historical_market = _normalized_source(
        "tw-official:tw_price_daily:TWSE:2330:e4b598d99f084c19",
        title="TWSE 2330 historical bar",
        source_type="market",
        tenant_id="test",
        ingest_run_id="ingest-run-replayed",
        raw_storage_refs=[
            {"dataset": "TaiwanStockPrice", "raw_blob_path": "raw/new/2330.json", "sha256": "22" * 32}
        ],
    )
    evidence_path = tmp_path / "evidence.jsonl"
    with evidence_path.open("w", encoding="utf-8") as fh:
        for src in (replayed_historical_market, new_market, note_source):
            fh.write(json.dumps({"record_type": "source_record", "payload": src.to_dict()}) + "\n")

    registry_entries: dict[str, dict[str, Any]] = {
        approved_registry_id: copy.deepcopy(approved_entry),
    }
    registry_reads: list[str] = []
    registry_writes: list[str] = []

    def get_entry(url: str, registry_id: str) -> dict[str, Any] | None:
        registry_reads.append(registry_id)
        entry = registry_entries.get(registry_id)
        return {"entry": copy.deepcopy(entry)} if entry is not None else None

    def register(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        reg_id = payload["registry_id"]
        registry_writes.append(reg_id)
        metadata = dict(payload.get("metadata") or {})
        if isinstance(payload.get("strategy_spec"), dict):
            metadata.setdefault("strategy_spec", payload["strategy_spec"])
        entry = {
            **copy.deepcopy(payload),
            "artifact_type": "strategy_spec",
            "artifact_state": "draft",
            "lineage": {
                "parent_registry_ids": None,
                **dict(payload.get("lineage") or {}),
                "source_strategy_spec_id": None,
            },
            "metadata": metadata,
        }
        entry.pop("strategy_spec", None)
        entry.pop("source_digest", None)
        registry_entries[reg_id] = entry
        return {"entry": copy.deepcopy(entry)}

    mod = "services.source_ingestion.distillation_controller"
    monkeypatch.setattr(f"{mod}._get_registry_entry", get_entry)
    monkeypatch.setattr(f"{mod}._register_strategy_spec_if_absent", register)

    state_path = tmp_path / "state.json"
    config = DistillationControllerConfig(
        database_url="postgresql://fake",
        registry_url="http://fake-registry",
        interval_seconds=60,
        max_ticks=1,
        state_path=state_path,
        alive_path=tmp_path / "alive",
        job_queue_path=queue_path,
        seed_store_path=tmp_path / "seeds.jsonl",
        evidence_store_path=evidence_path,
        source_dirs=[source_dir],
    )
    state = ControllerState(
        controller_id="test-controller",
        controller_name="test-distillation-controller",
        environment="test",
        tenant_id="test",
        deployment={"git_sha": "test-sha"},
    )
    store = ControllerStateStore(state_path)
    store.save(state)
    writer = DummyLoopWriter()

    res = run_controller_tick(config=config, state=state, store=store, writer=writer, queue=queue)
    assert res["status"] == "success"
    assert res["reconcile"]["enqueued"] == 2
    assert res["reconcile"]["processed"] == 2
    assert res["reconcile"]["created"] == 1
    assert res["reconcile"]["skipped"] == 1
    assert res["reconcile"]["failed"] == 0
    assert res["reconcile"]["registry_synced"] == 1

    note_digest = source_version_digest(note_source)
    expected_note_reg_id = (
        f"reg-strategy-spec-{note_source.source_id}-{note_digest.removeprefix('sha256:')[:12]}"
    )
    assert registry_writes == [expected_note_reg_id]
    assert set(registry_reads) == {expected_note_reg_id}

    # Approved row in Registry is completely untouched.
    assert registry_entries[approved_registry_id] == approved_entry

    # Historical market job stayed terminal (DONE) and did not fail; new market job is SKIPPED.
    hist_job = queue.get(historical_market.source_id, hist_digest)
    assert hist_job is not None
    assert hist_job.status == DistillationJobStatus.DONE
    assert hist_job.registry_id == approved_registry_id

    new_market_job = queue.get(new_market.source_id, source_version_digest(new_market))
    assert new_market_job is not None
    assert new_market_job.status == DistillationJobStatus.SKIPPED
    assert new_market_job.skip_reason == MARKET_SOURCE_SKIP_REASON
    assert new_market_job.registry_id is None





def test_card_dataset_binding_from_env_is_reference_only_and_fail_closed() -> None:
    """HYPOTHESIS-CARD-GOVERNED-BINDING-20261125: an unconfigured or non-governed binding fails closed with a
    readable reason; a fixed symbol list is neither required nor read."""
    from services.source_ingestion.distillation_controller import card_binding_status, card_dataset_binding_from_env

    assert card_dataset_binding_from_env({}) is None
    assert card_binding_status({}) == {
        "status": "unconfigured", "dataset_id": None,
        "reason": "card_binding_unconfigured:PANTHEON_L2_CARD_DATASET_ID is not set"}
    # The old persona-dataset fallback and symbol list no longer bind anything.
    legacy = {"PERSONA_POOL_SOURCE_DATASET_ID": "dataset:x", "PANTHEON_L2_CARD_SYMBOLS": "2330.TW, 2317.TW"}
    assert card_dataset_binding_from_env(legacy) is None
    refused = card_binding_status({"PANTHEON_L2_CARD_DATASET_ID": "dataset:x"})
    assert refused["status"] == "unconfigured"
    assert refused["reason"].startswith("card_binding_not_governed_market:PANTHEON_L2_CARD_DATASET_ID='dataset:x'")
    for governed in ("governed-market:tw-daily", "tw_price_daily", "gmd-2026-10-30-" + "a" * 40):
        assert card_binding_status({"PANTHEON_L2_CARD_DATASET_ID": governed})["status"] == "bound"


def test_card_binding_resolves_the_governed_boundary_once_per_day_and_fails_closed_without_store(tmp_path) -> None:
    pytest.importorskip("pyarrow")
    from datetime import date, timedelta

    from services.research.tests.test_governed_market_dataset import row
    from services.source_ingestion import distillation_controller as controller
    from services.source_ingestion.corporate_action_reader import persist_verified_actions
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    as_of = datetime(2026, 11, 25, 6, 0, tzinfo=timezone.utc)
    store = DailyBarsStore(tmp_path / "store")
    persist_verified_actions(tmp_path / "store", [])
    days, day = [], date(2026, 11, 24)
    while len(days) < 70:
        if day.weekday() < 5:
            days.append(day.isoformat())
        day -= timedelta(days=1)
    for i, d in enumerate(sorted(days)):
        # 2412 is illiquid (excluded by the boundary); 2330 and 2317 pass.
        store.write_day(d, [row(s, d, 100.0 + i, traded_value=(100.0 if s == "2412.TW" else 9_000_000.0))
                            for s in ("2330.TW", "2317.TW", "2412.TW")], ingest_run_id=f"r-{d}")
    env = {"PANTHEON_L2_CARD_DATASET_ID": "governed-market:tw-daily", "GOVERNED_MARKET_STORE_ROOT": str(tmp_path / "store")}
    controller._BINDING_CACHE.clear()
    binding = controller.card_dataset_binding_from_env(env, as_of=as_of)
    assert binding["symbols"] == ["2317.TW", "2330.TW"] and binding["scope"] == "all_governed_tw"
    assert binding["dataset_id"].startswith("gmd-2026-11-24-") and "records" not in binding
    assert binding["source_dataset_refs"] == [f"daily_bars:{binding['dataset_id']}"]
    # Same job time -> same snapshot (replay-stable); today's late bars are never part of an earlier binding.
    store.write_day("2026-11-25", [row(s, "2026-11-25", 200.0) for s in ("2330.TW", "2317.TW")], ingest_run_id="late")
    controller._BINDING_CACHE.clear()
    assert controller.card_dataset_binding_from_env(env, as_of=as_of) == binding
    # A pinned snapshot is reproduced exactly.
    pinned = {**env, "PANTHEON_L2_CARD_DATASET_ID": binding["dataset_id"]}
    assert controller.card_dataset_binding_from_env(pinned, as_of=as_of)["dataset_id"] == binding["dataset_id"]
    # Stale store relative to the job, and a missing store: fail closed with the store's reason; an unavailable
    # result is kept only for the retry window, so a recovered store binds on the next attempt after it.
    stale = controller.resolve_card_dataset_binding(as_of=as_of + timedelta(days=30), env=env)
    assert stale["status"] == "unavailable" and "daily_bars_store_stale" in stale["reason"]
    missing = controller.resolve_card_dataset_binding(
        as_of=as_of, env={**env, "GOVERNED_MARKET_STORE_ROOT": str(tmp_path / "absent")})
    assert missing["status"] == "unavailable" and "daily_bars_store_missing" in missing["reason"]
    assert controller.card_dataset_binding_from_env(
        {**env, "GOVERNED_MARKET_STORE_ROOT": str(tmp_path / "absent")}, as_of=as_of) is None
    assert len(controller._BINDING_CACHE) <= controller._BINDING_CACHE_ENTRIES
    recovered_root = tmp_path / "absent"
    import shutil

    shutil.copytree(tmp_path / "store", recovered_root)
    absent_env = {**env, "GOVERNED_MARKET_STORE_ROOT": str(recovered_root)}
    assert controller.resolve_card_dataset_binding(as_of=as_of, env=absent_env)["status"] == "unavailable"  # window
    for value in controller._BINDING_CACHE.values():  # the retry window passes
        if "_retry_after" in value:
            value["_retry_after"] = 0.0
    assert controller.resolve_card_dataset_binding(as_of=as_of, env=absent_env)["status"] == "bound"


AUTH_401_REASON = "registry_sync_failed: HTTPError: HTTP Error 401: Unauthorized"


def _hosted_shape_auth_dead_letters(tmp_path):
    """260 unresolved 401 dead letters: 153 latest of their source (15 of them
    with a dead-lettered older version), 92 older with a done newer version."""
    import sqlite3

    queue = DistillationJobQueue(tmp_path / "job_queue.jsonl", default_max_attempts=3)
    records = []

    def dead(job):
        with sqlite3.connect(queue.path) as conn:
            event_id = conn.execute(
                "SELECT event_id FROM distillation_outbox WHERE job_id=?", (job.job_id,)
            ).fetchone()[0]
            conn.execute(
                "UPDATE distillation_outbox SET status='dead_letter', attempts=3, last_error=?, processed_at=1 WHERE job_id=?",
                (AUTH_401_REASON, job.job_id),
            )
            conn.execute(
                "INSERT INTO distillation_dead_letters (job_id, event_id, source_id, source_digest, payload_json,"
                " attempts, reason, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (job.job_id, event_id, job.source_id, job.source_digest, "{}", 3, AUTH_401_REASON, 1.0),
            )

    for i in range(138):  # latest only
        rec = _normalized_source(f"only-{i}", tenant_id="test")
        records.append(rec)
        dead(queue.enqueue_source_record(rec, enqueued_at=100.0))
    for i in range(15):  # older + newer both dead-lettered
        old = _normalized_source(f"both-{i}", title="v1", tenant_id="test")
        new = _normalized_source(f"both-{i}", title="v2", tenant_id="test")
        records.append(new)
        dead(queue.enqueue_source_record(old, enqueued_at=100.0))
        dead(queue.enqueue_source_record(new, enqueued_at=200.0))
    for i in range(92):  # older dead, newer already delivered
        old = _normalized_source(f"done-{i}", title="v1", tenant_id="test")
        new = _normalized_source(f"done-{i}", title="v2", tenant_id="test")
        records.append(new)
        dead(queue.enqueue_source_record(old, enqueued_at=100.0))
        newjob = queue.enqueue_source_record(new, enqueued_at=200.0)
        with sqlite3.connect(queue.path) as conn:
            conn.execute("UPDATE distillation_outbox SET status='done' WHERE job_id=?", (newjob.job_id,))
    assert queue.dead_letter_count() == 260
    return queue, records


def test_controller_converges_hosted_shape_auth_dead_letters(tmp_path, monkeypatch) -> None:
    queue, records = _hosted_shape_auth_dead_letters(tmp_path)
    evidence_path = tmp_path / "source_evidence.jsonl"
    evidence_path.write_text(
        "".join(json.dumps({"record_type": "source_record", "payload": r.to_dict()}) + "\n" for r in records),
        encoding="utf-8",
    )
    state_path = tmp_path / "controller_state.json"
    config = DistillationControllerConfig(
        database_url="postgresql://test:test@localhost:5432/test",
        registry_url="http://mock-registry:8087",
        interval_seconds=60,
        max_ticks=1,
        state_path=state_path,
        alive_path=tmp_path / "alive",
        job_queue_path=tmp_path / "job_queue.jsonl",
        seed_store_path=tmp_path / "seeds.jsonl",
        evidence_store_path=evidence_path,
        source_dirs=[tmp_path],
        max_attempts=3,
    )
    state = ControllerState(
        controller_id="test-controller",
        controller_name="test-distillation-controller",
        environment="test",
        tenant_id="test",
        deployment={"git_sha": "test-sha"},
    )
    store = ControllerStateStore(state_path)
    store.save(state)
    registry = {"auth": False, "entries": {}, "gets": 0, "posts": 0, "posted_titles": []}

    def get_entry(url, registry_id):
        import urllib.error

        registry["gets"] += 1
        if not registry["auth"]:
            raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, None)
        return registry["entries"].get(registry_id)

    def register(url, payload):
        registry["posts"] += 1
        registry["posted_titles"].append((payload.get("metadata") or {}).get("source_title"))
        metadata = dict(payload.get("metadata") or {})
        if isinstance(payload.get("strategy_spec"), dict):
            metadata.setdefault("strategy_spec", payload["strategy_spec"])
        entry = {
            **payload,
            "artifact_type": "strategy_spec",
            "artifact_state": "draft",
            "lineage": {
                "parent_registry_ids": None,
                **dict(payload.get("lineage") or {}),
                "source_strategy_spec_id": None,
            },
            "metadata": metadata,
        }
        entry.pop("strategy_spec", None)
        entry.pop("source_digest", None)
        registry["entries"][payload["registry_id"]] = {"entry": entry}
        return {"entry": entry}

    mod = "services.source_ingestion.distillation_controller"
    monkeypatch.setattr(f"{mod}._get_registry_entry", get_entry)
    monkeypatch.setattr(f"{mod}._register_strategy_spec_if_absent", register)

    # Credential still rejected: nothing is redriven, no write reaches the Registry.
    held = run_controller_tick(config=config, state=state, store=store, writer=DummyLoopWriter())
    assert held["controller_status"] == "working_with_unresolved_dead_letters"
    assert queue.dead_letter_count() == 260
    assert registry["posts"] == 0

    registry["auth"] = True
    registry["gets"] = 0
    ticks = 0
    per_tick_calls = []
    size_before = (tmp_path / "job_queue.jsonl").stat().st_size
    res = None
    while ticks < 10:
        ticks += 1
        before = registry["gets"] + registry["posts"]
        try:
            res = run_controller_tick(config=config, state=state, store=store, writer=DummyLoopWriter())
        except Exception:
            res = None
        per_tick_calls.append(registry["gets"] + registry["posts"] - before)
        if res is not None and res["status"] == "success" and not queue.dead_letter_count():
            break
    assert res is not None and res["status"] == "success", per_tick_calls
    assert queue.dead_letter_count() == 0
    assert queue.metrics()["dead_letter"] == 0
    # 153 latest versions delivered exactly once; the 107 stale versions never written.
    assert registry["posts"] == 153
    assert max(per_tick_calls) <= 1 + 3 * 100  # probe + (get, post, readback) per job, 100-job catch_up
    print("HOSTED_SHAPE ticks", ticks, "calls_per_tick", per_tick_calls, "posts", registry["posts"],
          "size_before", size_before, "size_after", (tmp_path / "job_queue.jsonl").stat().st_size)


def test_controller_does_not_redrive_auth_dead_letters_while_probe_rejected(tmp_path, monkeypatch) -> None:
    queue, records = _hosted_shape_auth_dead_letters(tmp_path)
    mod = "services.source_ingestion.distillation_controller"

    def rejected(url, registry_id):
        import urllib.error

        raise urllib.error.HTTPError(url, 403, "Forbidden", {}, None)

    monkeypatch.setattr(f"{mod}._get_registry_entry", rejected)
    evidence_path = tmp_path / "source_evidence.jsonl"
    evidence_path.write_text("", encoding="utf-8")
    state_path = tmp_path / "controller_state.json"
    config = DistillationControllerConfig(
        database_url="postgresql://test:test@localhost:5432/test",
        registry_url="http://mock-registry:8087",
        interval_seconds=60, max_ticks=1, state_path=state_path,
        alive_path=tmp_path / "alive", job_queue_path=tmp_path / "job_queue.jsonl",
        seed_store_path=tmp_path / "seeds.jsonl", evidence_store_path=evidence_path,
        source_dirs=[tmp_path], max_attempts=3,
    )
    state = ControllerState(
        controller_id="c", controller_name="n", environment="test", tenant_id="test",
        deployment={"git_sha": "x"},
    )
    store = ControllerStateStore(state_path)
    store.save(state)
    held = run_controller_tick(config=config, state=state, store=store, writer=DummyLoopWriter())
    assert held["controller_status"] == "working_with_unresolved_dead_letters"
    assert queue.dead_letter_count() == 260


def test_controller_bounded_admission_and_truthful_total_across_ticks(tmp_path, monkeypatch):
    from services.source_ingestion.distillation_worker import RegistrySyncResult

    monkeypatch.setenv("SOURCE_INGEST_EVIDENCE_BACKEND", "jsonl")
    evidence_path = tmp_path / "source_evidence.jsonl"
    sources = [_normalized_source(f"source-{i}", tenant_id="test") for i in range(205)]
    sources.extend([
        _normalized_source("foreign", tenant_id="other"),
        _normalized_source("market", tenant_id="test", source_type="market", collector_market_bundle=True),
    ])
    evidence_path.write_text("".join(json.dumps({"record_type": "source_record", "payload": s.to_dict()}) + "\n"
                                     for s in sources))
    config = DistillationControllerConfig(
        database_url="postgresql://unused/test", registry_url="http://unused", interval_seconds=60,
        max_ticks=1, state_path=tmp_path / "state.json", alive_path=tmp_path / "alive",
        job_queue_path=tmp_path / "queue.sqlite3", seed_store_path=tmp_path / "seeds.jsonl",
        evidence_store_path=evidence_path, source_dirs=[],
    )
    state = ControllerState(controller_id="test-controller", controller_name="distillation",
                            environment="test", tenant_id="test", deployment={"git_sha": "test-sha"})
    writer = DummyLoopWriter()
    monkeypatch.setattr("services.source_ingestion.distillation_controller._make_registry_sync",
                        lambda _: lambda request: RegistrySyncResult(registry_id=f"reg-{request.source.source_id}",
                                                                    status="synced"))
    queue = DistillationJobQueue(config.job_queue_path)
    for size in (100, 100, 5, 0):
        result = run_controller_tick(config=config, state=state, store=ControllerStateStore(config.state_path),
                                     writer=writer, queue=queue)
        assert result["status"] == "success"
        assert result["reconcile"]["enqueued"] == size
        assert result["reconcile"]["processed"] == size
        assert len(result["desired"]["eligible_source_ids"]) == size
        assert result["desired"]["eligible_source_count"] == 205
        assert result["desired"]["eligible_source_ids_scope"] == "admission_batch"
        assert writer.successes[-1]["desired_state"]["present"] is True
        assert "205 eligible" in writer.successes[-1]["desired_state"]["summary"]
    assert len(queue.list_all()) == 205
    assert config.alive_path.exists()


def test_lease_expired_dead_letters_wait_for_normal_work_and_status_is_truthful(
    tmp_path, monkeypatch
) -> None:
    from services.source_ingestion import distillation_controller as ctl

    evidence_path = tmp_path / "source_evidence.jsonl"
    evidence_path.write_text("", encoding="utf-8")
    state_path = tmp_path / "controller_state.json"
    config = DistillationControllerConfig(
        database_url="postgresql://test:test@localhost:5432/test",
        registry_url="http://mock-registry:8087",
        interval_seconds=60, max_ticks=1, state_path=state_path,
        alive_path=tmp_path / "alive", job_queue_path=tmp_path / "job_queue.jsonl",
        seed_store_path=tmp_path / "seeds.jsonl", evidence_store_path=evidence_path,
        source_dirs=[tmp_path], max_attempts=3,
    )
    ctl._NORMAL_WORK_SEEN.clear()
    queue = DistillationJobQueue(config.job_queue_path)
    queue.enqueue_source_record(_normalized_source("src-oom-1", tenant_id="test"))
    job = queue.claim_due(worker_id="w", lease_seconds=30, limit=1, tenant_id="test")[0]
    queue.begin_job(job, lease_seconds=30)
    queue.mark_retry_or_dead_letter(
        job, error="lease_expired_repeatedly: 5 lease expiries",
        base_delay_seconds=0, permanent=True,
    )
    state = ControllerState(
        controller_id="c", controller_name="n", environment="test", tenant_id="test",
        deployment={"git_sha": "x"},
    )
    store = ControllerStateStore(state_path)
    store.save(state)
    monkeypatch.setattr(
        "services.source_ingestion.distillation_controller._get_registry_entry",
        lambda url, registry_id: (_ for _ in ()).throw(RuntimeError("registry down")),
    )

    # No normal work yet in this process: the dead letter is kept, the tick
    # is working-with-dead-letters (not failed), health file and marker agree.
    first = run_controller_tick(
        config=config, state=state, store=store, writer=DummyLoopWriter(), queue=queue,
    )
    assert first["controller_status"] == "working_with_unresolved_dead_letters"
    assert first["reconcile"]["lease_expired_redriven"] == 0
    assert queue.dead_letter_count() == 1
    assert state.consecutive_failures == 0 and state.last_failure_stage is None
    assert config.alive_path.read_text().splitlines()[1] == "working_with_unresolved_dead_letters"

    # After normal work completed in this process, it is redriven (bounded).
    ctl._NORMAL_WORK_SEEN[str(config.job_queue_path)] = True
    second = run_controller_tick(
        config=config, state=state, store=store, writer=DummyLoopWriter(), queue=queue,
    )
    assert second["reconcile"]["lease_expired_redriven"] == 1
    assert queue.dead_letter_count() == 0
    import sqlite3
    with sqlite3.connect(config.job_queue_path) as conn:
        assert conn.execute("SELECT redrive_count FROM distillation_dead_letters").fetchone()[0] == 1


@pytest.mark.parametrize("delivery_failure", [False, True])
def test_tick_with_only_extraction_tick_budget_deferrals_is_working(
    tmp_path, monkeypatch, delivery_failure
) -> None:
    """L2-HYPOTHESIS-CARD-ADAPTER-SCHEMA-CONTRACT-20261126: planned
    ``extraction_tick_budget`` deferrals are not Registry delivery retries;
    a real delivery retry_wait still fails the tick on registry_sync."""
    from services.source_ingestion import distillation_controller as ctl
    from services.source_ingestion.distillation_worker import DEFERRAL_EXTRACTION_TICK_BUDGET

    evidence_path = tmp_path / "source_evidence.jsonl"
    evidence_path.write_text("", encoding="utf-8")
    state_path = tmp_path / "controller_state.json"
    config = DistillationControllerConfig(
        database_url="postgresql://test:test@localhost:5432/test",
        registry_url="http://mock-registry:8087",
        interval_seconds=60, max_ticks=1, state_path=state_path,
        alive_path=tmp_path / "alive", job_queue_path=tmp_path / "job_queue.sqlite3",
        seed_store_path=tmp_path / "seeds.jsonl", evidence_store_path=evidence_path,
        source_dirs=[tmp_path], max_attempts=3,
    )
    ctl._NORMAL_WORK_SEEN.clear()
    queue = DistillationJobQueue(config.job_queue_path)
    for index in range(3):
        queue.enqueue_source_record(_normalized_source(f"src-tick-{index}", tenant_id="test"))
    jobs = queue.claim_due(worker_id="w", lease_seconds=30, limit=3, tenant_id="test")
    future = 4_000_000_000.0  # not due during this tick
    for job in jobs:
        queue.begin_job(job, lease_seconds=30)
    for job in jobs[:2]:
        queue.defer_budget(job, now=future, reason=DEFERRAL_EXTRACTION_TICK_BUDGET, next_window=False)
    if delivery_failure:
        queue.mark_retry_or_dead_letter(
            jobs[2], error="registry_sync_failed: RuntimeError: timed out",
            base_delay_seconds=10_000_000_000, permanent=False,
        )
    else:
        queue.defer_budget(jobs[2], now=future, reason=DEFERRAL_EXTRACTION_TICK_BUDGET, next_window=False)
    state = ControllerState(
        controller_id="c", controller_name="n", environment="test", tenant_id="test",
        deployment={"git_sha": "x"},
    )
    store = ControllerStateStore(state_path)
    store.save(state)

    if delivery_failure:
        with pytest.raises(DistillationControllerError) as failure:
            run_controller_tick(config=config, state=state, store=store, writer=DummyLoopWriter(), queue=queue)
        assert failure.value.stage == "registry_sync"
        return
    result = run_controller_tick(config=config, state=state, store=store, writer=DummyLoopWriter(), queue=queue)
    assert result["status"] == "success"
    assert result["controller_status"] == "working"
    assert queue.metrics()["deferred"] == queue.metrics()["retry_wait"] == 3
    assert state.consecutive_failures == 0 and state.last_failure_stage is None


class _UnavailableExtractor:
    """Extractor whose model call timed out (hosted: OPENCLAW_RESPONSES_TIMEOUT)."""

    call_deadline_seconds = 1.0

    class ledger:  # noqa: N801 - mirrors HypothesisExtractor.ledger
        @staticmethod
        def summary() -> dict[str, Any]:
            return {}

    def extract(self, source, *, digest="", reuse_answers=True):
        from services.source_ingestion.hypothesis_card import ExtractionOutcome

        return ExtractionOutcome("unavailable", detail="timeout: OPENCLAW_RESPONSES_TIMEOUT")


@pytest.mark.parametrize("registry_failure", [False, True])
def test_extraction_provider_failure_is_not_registry_sync_failure(
    tmp_path, monkeypatch, registry_failure
) -> None:
    """L2-HYPOTHESIS-CARD-TOKEN-BUDGET-AND-USAGE-20261126: an extraction call
    that did not answer was returned as ``failed`` and counted in
    ``run_result.failed``, so the tick failed on ``registry_sync`` although the
    Registry was never called. It is now ``extraction_retried``; a real
    Registry delivery failure in the same tick shape still fails the tick."""
    from services.source_ingestion import distillation_controller as ctl
    from services.source_ingestion.distillation_worker import (
        EXTRACTION_UNAVAILABLE_MARKER,
        RegistrySyncRequest,
    )

    evidence_path = tmp_path / "source_evidence.jsonl"
    evidence_path.write_text("", encoding="utf-8")
    state_path = tmp_path / "controller_state.json"
    config = DistillationControllerConfig(
        database_url="postgresql://test:test@localhost:5432/test",
        registry_url="http://mock-registry:8087",
        interval_seconds=60, max_ticks=1, state_path=state_path,
        alive_path=tmp_path / "alive", job_queue_path=tmp_path / "job_queue.sqlite3",
        seed_store_path=tmp_path / "seeds.jsonl", evidence_store_path=evidence_path,
        source_dirs=[tmp_path], max_attempts=3,
    )
    ctl._NORMAL_WORK_SEEN.clear()
    queue = DistillationJobQueue(config.job_queue_path)
    registry_calls: list[str] = []

    def failing_registry(request: RegistrySyncRequest):
        registry_calls.append(request.job.job_id)
        raise RuntimeError("registry timed out")

    if registry_failure:
        queue.enqueue_source_record(_normalized_source("src-reg-fail", tenant_id="test"))
    else:
        queue.enqueue_source_record(_normalized_source("src-news-timeout", source_type="news", tenant_id="test"))
    original = ctl.make_distillation_worker

    def make_worker(**kwargs):
        kwargs["hypothesis_extractor"] = _UnavailableExtractor()
        kwargs["registry_sync"] = failing_registry
        return original(**kwargs)

    monkeypatch.setattr(ctl, "make_distillation_worker", make_worker)
    state = ControllerState(
        controller_id="c", controller_name="n", environment="test", tenant_id="test",
        deployment={"git_sha": "x"},
    )
    store = ControllerStateStore(state_path)
    store.save(state)

    if registry_failure:
        with pytest.raises(DistillationControllerError) as failure:
            run_controller_tick(config=config, state=state, store=store, writer=DummyLoopWriter(), queue=queue)
        assert failure.value.stage == "registry_sync"
        assert registry_calls  # the Registry really was called and failed
        assert queue.metrics()["extraction_retry"] == 0
        return

    result = run_controller_tick(config=config, state=state, store=store, writer=DummyLoopWriter(), queue=queue)
    assert registry_calls == []
    assert result["status"] == "success"
    assert result["reconcile"]["failed"] == 0
    assert result["reconcile"]["extraction_retried"] == 1
    metrics = queue.metrics()
    assert metrics["retry_wait"] == metrics["extraction_retry"] == 1
    assert state.consecutive_failures == 0 and state.last_failure_stage is None
    with queue._connect() as connection:
        (last_error,) = connection.execute(
            "SELECT last_error FROM distillation_outbox WHERE status = 'retry_wait'"
        ).fetchone()
    assert last_error.startswith(EXTRACTION_UNAVAILABLE_MARKER)


def test_controller_and_discovery_probe_report_only_actionable_dead_letters_and_reattempt_defect_backlog(
    tmp_path, monkeypatch
) -> None:
    """DISTILLATION-FIXED-CAUSE-REATTEMPT-20261126: 59 superseded dead letters
    are resolved on tick 1 so the controller and discovery probe report only
    the 1 still-actionable extraction-unavailable dead letter while the
    extractor is failing, then 0 once the extractor answers and consumes the
    defect-closed backlog behind fresh work."""
    import sqlite3
    import time
    from acceptance.discovery_pipeline_day import stage_distillation_dead_letters
    from services.source_ingestion import distillation_controller as ctl
    from services.source_ingestion.hypothesis_card import (
        ExtractionLedger,
        ExtractionOutcome,
    )
    from services.source_ingestion.distillation_worker import RegistrySyncResult

    evidence_path = tmp_path / "source_evidence.jsonl"
    evidence_path.write_text("", encoding="utf-8")
    state_path = tmp_path / "controller_state.json"
    config = DistillationControllerConfig(
        database_url="postgresql://test:test@localhost:5432/test",
        registry_url="http://mock-registry:8087",
        interval_seconds=60,
        max_ticks=1,
        state_path=state_path,
        alive_path=tmp_path / "alive",
        job_queue_path=tmp_path / "job_queue.sqlite3",
        seed_store_path=tmp_path / "seeds.jsonl",
        evidence_store_path=evidence_path,
        source_dirs=[tmp_path],
        max_attempts=3,
    )
    ctl._NORMAL_WORK_SEEN.clear()
    queue = DistillationJobQueue(config.job_queue_path)

    anyof_reason = (
        'hypothesis_extraction_failed: invalid_schema: '
        '{"error_code":"OPENCLAW_TOOL_ARGS_SCHEMA_MISMATCH",'
        '"message":"unsupported schema keyword(s) [\'anyOf\']"}'
    )
    budget_reason = (
        "hypothesis_extraction_failed: budget_breach: "
        "Usage exceeded limits: input 3 > 8000 or output 1820 > 1000"
    )
    timeout_reason = "hypothesis_extraction_unavailable: timeout: OPENCLAW_RESPONSES_TIMEOUT"
    lease_reason = "lease_expired_repeatedly: 5 lease expiries"

    base_ts = time.time() - 3600.0

    def force_dl(job, reason: str):
        with sqlite3.connect(queue.path) as conn:
            event_id = conn.execute(
                "SELECT event_id FROM distillation_outbox WHERE job_id=?", (job.job_id,)
            ).fetchone()[0]
            conn.execute(
                "UPDATE distillation_outbox SET status='dead_letter', attempts=3, last_error=?, processed_at=? WHERE job_id=?",
                (reason, base_ts + 100.0, job.job_id),
            )
            conn.execute(
                "INSERT INTO distillation_dead_letters (job_id, event_id, source_id, source_digest, payload_json,"
                " attempts, reason, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (job.job_id, event_id, job.source_id, job.source_digest, "{}", 3, reason, base_ts + 100.0),
            )

    def add_pair(prefix: str, count: int, dl_reason: str, newer_status: str, newer_skip: str | None = None):
        for idx in range(count):
            sid = f"{prefix}-{idx}"
            old_job = queue.enqueue_source_record(
                _normalized_source(sid, title="v1", source_type="news", tenant_id="test"), enqueued_at=base_ts + 100.0
            )
            force_dl(old_job, dl_reason)
            new_job = queue.enqueue_source_record(
                _normalized_source(sid, title="v2", source_type="news", tenant_id="test"), enqueued_at=base_ts + 200.0
            )
            with sqlite3.connect(queue.path) as conn:
                conn.execute(
                    "UPDATE distillation_outbox SET status=?, skip_reason=?, processed_at=? WHERE job_id=?",
                    (newer_status, newer_skip, base_ts + 200.0, new_job.job_id),
                )

    add_pair("timeout-anyof", 44, timeout_reason, "skipped", anyof_reason)
    add_pair("timeout-disabled", 8, timeout_reason, "skipped", "l2_extraction_disabled")
    add_pair("lease-done", 6, lease_reason, "done", None)
    add_pair("lease-irrel", 1, lease_reason, "skipped", "l2_irrelevant: no_finance_signal")
    newest_dl = queue.enqueue_source_record(
        _normalized_source("timeout-newest", title="v1", source_type="news", tenant_id="test"), enqueued_at=base_ts + 300.0
    )
    force_dl(newest_dl, timeout_reason)
    budget_job = queue.enqueue_source_record(
        _normalized_source("budget-closed", title="v1", source_type="news", tenant_id="test"), enqueued_at=base_ts + 250.0
    )
    with sqlite3.connect(queue.path) as conn:
        conn.execute(
            "UPDATE distillation_outbox SET status='skipped', skip_reason=?, processed_at=? WHERE job_id=?",
            (budget_reason, base_ts + 250.0, budget_job.job_id),
        )
    assert queue.dead_letter_count() == 60

    # The hosted citation backlog already spent the old boolean on an earlier
    # repair and demand ranking replaced its marker. This is not a new source.
    from services.source_ingestion.tests.test_distillation_worker import CITATION_DEFECT_REASON, LIVE_ANYOF_REASON
    citation_jobs = [queue.enqueue_source_record(
        _normalized_source(f"legacy-citation-{i}", source_type="news", tenant_id="test"),
        enqueued_at=base_ts + 260 + i,
    ) for i in range(29)]
    live_job = queue.enqueue_source_record(
        _normalized_source("live-schema", source_type="news", tenant_id="test"), enqueued_at=base_ts + 290,
    )
    with sqlite3.connect(queue.path) as conn:
        for job in citation_jobs:
            conn.execute("""UPDATE distillation_outbox SET status='skipped',skip_reason=?,
                         defect_reattempted=1,priority_reason='open_demand',processed_at=? WHERE job_id=?""",
                         (CITATION_DEFECT_REASON, base_ts + 300, job.job_id))
        conn.execute("UPDATE distillation_outbox SET status='skipped',skip_reason=? WHERE job_id=?",
                     (LIVE_ANYOF_REASON, live_job.job_id))

    ledger = ExtractionLedger(tmp_path / "l2_ledger.sqlite", daily_cap=400)
    extractor_state = {"fail": True, "order": []}

    class _ControllableExtractor:
        call_deadline_seconds = 1.0

        def __init__(self, ldg: ExtractionLedger) -> None:
            self.ledger = ldg

        def extract(self, source, *, digest="", reuse_answers=True):
            assert self.ledger.reserve_attempt(source.source_id, digest) == "reserved"
            extractor_state["order"].append(source.source_id)
            if extractor_state["fail"]:
                self.ledger.note_call_failure(source.source_id, digest, "timeout", "timeout")
                return ExtractionOutcome("unavailable", detail="timeout: OPENCLAW_RESPONSES_TIMEOUT")
            if source.source_id == "budget-closed":
                self.ledger.record(source.source_id, "no_hypothesis", "model_abstained")
                return ExtractionOutcome("no_hypothesis", detail="model_abstained")
            card = {
                "claim": f"Hypothesis for {source.source_id}",
                "mechanism": "Revenue momentum",
                "signal_inputs": ["monthly_revenue_yoy"],
                "rule_sketch": "rank by monthly_revenue_yoy",
                "horizon": "1m",
                "universe": "TWSE",
                "direction": "long",
                "conditions": [],
                "cited_spans": [{"source_record_id": source.source_id, "start": 0, "end": 4, "exact_text": "test"}],
                "testability": "testable",
                "origin": "news",
            }
            self.ledger.record(source.source_id, "card", "testable")
            return ExtractionOutcome("card", card=card)

    original_make = ctl.make_distillation_worker

    def make_worker(**kwargs):
        kwargs["hypothesis_extractor"] = _ControllableExtractor(ledger)
        kwargs["registry_sync"] = lambda req: RegistrySyncResult(
            registry_id=f"reg-{req.source.source_id}", status="synced"
        )
        return original_make(**kwargs)

    monkeypatch.setattr(ctl, "make_distillation_worker", make_worker)
    state = ControllerState(
        controller_id="c", controller_name="n", environment="test", tenant_id="test",
        deployment={"git_sha": "x"},
    )
    store = ControllerStateStore(state_path)
    store.save(state)
    writer = DummyLoopWriter()

    def probe_verdict() -> dict[str, Any]:
        last = writer.successes[-1]
        now_dt = datetime.fromisoformat(last["downstream_actual_state"]["checked_at"].replace("Z", "+00:00"))
        health = {
            "data": {
                "downstream_actual_state": {**last["downstream_actual_state"], "authoritative": True},
                "last_success": {"observed_at": last["downstream_actual_state"]["checked_at"]},
            }
        }
        return stage_distillation_dead_letters(health, now_dt)

    # Tick 1: extractor still failing. The 59 superseded dead letters resolve;
    # only the 1 newest-version extraction-unavailable dead letter remains actionable.
    tick1 = run_controller_tick(config=config, state=state, store=store, writer=writer, queue=queue)
    assert tick1["status"] == "success"
    assert tick1["controller_status"] == "working_with_unresolved_dead_letters"
    assert tick1["reconcile"]["superseded_dead_letters_resolved"] == 59
    assert tick1["actual"]["pending_dead_letter_count"] == 1
    assert queue.dead_letter_count() == 1
    assert len(queue.list_dead_letters(include_payload=False, include_resolved=True)) == 60
    verdict1 = probe_verdict()
    assert verdict1["status"] == "failed"
    assert verdict1["reason"] == "unresolved_dead_letters"
    assert verdict1["values"]["unresolved"] == 1

    # Tick 2: extractor answers, and a fresh relevant record arrives.
    # Fresh record runs first, then the 1 actionable dead letter, then the 45 defect-closed records.
    extractor_state["fail"] = False
    extractor_state["order"].clear()
    queue.enqueue_source_record(
        _normalized_source("fresh-news-1", title="fresh", source_type="news", tenant_id="test"),
        enqueued_at=base_ts + 400.0,
    )
    tick2 = run_controller_tick(config=config, state=state, store=store, writer=writer, queue=queue)
    assert tick2["status"] == "success"
    assert tick2["controller_status"] == "working"
    assert tick2["actual"]["pending_dead_letter_count"] == 0
    assert queue.dead_letter_count() == 0
    assert extractor_state["order"][0] == "fresh-news-1"
    assert "timeout-newest" in extractor_state["order"]
    assert "budget-closed" in extractor_state["order"]
    assert len(extractor_state["order"]) == 1 + 1 + 44 + 1 + 29 + 1
    assert extractor_state["order"].count("live-schema") == 1
    assert queue.get("live-schema").status == "done"
    assert queue.get("live-schema").defect_reattempts.keys() == {"model_answer_shape_retry"}
    for job in citation_jobs:
        assert queue.get(job.source_id).defect_reattempts.keys() == {"citation_verbatim_offsets_untrusted"}
    verdict2 = probe_verdict()
    assert verdict2["status"] == "passed"
    assert verdict2["reason"] == "no_unresolved_dead_letters"
    assert verdict2["values"]["unresolved"] == 0

    # Tick 3: nothing re-attempted a second time.
    extractor_state["order"].clear()
    tick3 = run_controller_tick(config=config, state=state, store=store, writer=writer, queue=queue)
    assert tick3["status"] == "success"
    assert extractor_state["order"] == []



@pytest.mark.parametrize("bad_history", [False, True])
def test_per_fix_hosted_probe_reads_durable_history_and_limits_without_writes(tmp_path, monkeypatch, capsys, bad_history):
    import sqlite3
    import hashlib
    from services.source_ingestion import hypothesis_card as hc
    from services.source_ingestion.distillation_worker import _FIX_HISTORY_PREFIX
    from services.source_ingestion.tests.test_distillation_worker import CITATION_DEFECT_REASON

    queue = DistillationJobQueue(tmp_path / "queue.sqlite")
    ledger = hc.ExtractionLedger(tmp_path / "ledger.sqlite")
    monkeypatch.setattr(hc, "_today", lambda: "2026-11-30")
    jobs = [queue.enqueue_source_record(_normalized_source(sid), enqueued_at=100)
            for sid in ("retry", "limit")]
    with sqlite3.connect(queue.path) as c:
        c.execute("UPDATE distillation_outbox SET status='skipped',skip_reason=?,defect_reattempted=1,priority_reason='open_demand'", (CITATION_DEFECT_REASON,))
    for day in ("2026-11-29", "2026-11-30"):
        for _ in range(3):
            assert ledger.reserve_attempt("limit", day=day) == hc.RESERVED
    start = datetime(2026, 11, 30, tzinfo=timezone.utc).timestamp()
    assert queue.reattempt_fixed_defect_records(requested_by="ctl", ledger=ledger, now=start+10) == [jobs[0].job_id]
    with sqlite3.connect(ledger._path) as c:
        c.execute("INSERT INTO events(ts,source_id,outcome,detail) VALUES(?,?,?,?)",
                  ("2026-11-30T00:00:11Z", "retry", "card", "testable; reanchored_spans=1"))
    if bad_history:
        # A map with duplicate keys must fail closed, not silently hide a
        # second selection under the same code in acceptance evidence.
        duplicate = _FIX_HISTORY_PREFIX + '{"fixes":{"citation_verbatim_offsets_untrusted":1,"citation_verbatim_offsets_untrusted":2},"priority":null}'
        with sqlite3.connect(queue.path) as c:
            c.execute("UPDATE distillation_outbox SET priority_reason=? WHERE job_id=?", (duplicate,jobs[0].job_id))
    evidence = Path(__file__).resolve().parents[3] / "docs/deployment/evidence/DISTILLATION-REATTEMPT-ONCE-PER-FIX-20261130/evidence.json"
    script = json.loads(evidence.read_text())["hosted_acceptance"]["read_only_python"]
    for key, value in dict(QUEUE_DB=str(queue.path),L2_LEDGER=str(ledger._path),SWITCH_AT="2026-11-30T00:00:00Z",END_AT="2026-11-30T01:00:00Z").items():
        monkeypatch.setenv(key,value)
    before = {p:hashlib.sha256(p.read_bytes()).hexdigest() for p in (queue.path,Path(ledger._path))}
    context = {"BASELINE_CITATION_JOBS":[j.job_id for j in jobs]}
    if bad_history:
        with pytest.raises(AssertionError, match="duplicate fix/history key"):
            exec(script,context)
    else:
        exec(script,context)
        result = json.loads(capsys.readouterr().out)
        assert result["rows_reopened_per_fix"] == {"citation_verbatim_offsets_untrusted":1}
        assert result["citation_cards_by_testability"] == {"testable":1}
        assert result["baseline_not_reopened_by_limit"] == {"record_total_limit_6":1}
        assert result["duplicate_fix_keys"] == 0
        assert result["live_schema_mismatches_reopened_as_adapter_anyof"] == []
        assert result["source_invariants_passed"]
    assert {p:hashlib.sha256(p.read_bytes()).hexdigest() for p in before} == before


@pytest.mark.parametrize("duplicate", [False, True])
def test_answer_shape_hosted_probe_counts_outcomes_and_fails_duplicate(tmp_path, monkeypatch, capsys, duplicate):
    import sqlite3
    from services.source_ingestion.hypothesis_card import ExtractionLedger
    from services.source_ingestion.distillation_worker import _record_fix
    queue = DistillationJobQueue(tmp_path / "q.sqlite")
    ledger = ExtractionLedger(tmp_path / "l.sqlite")
    job = queue.enqueue_source_record(_normalized_source("shape-probe"), enqueued_at=100)
    start = datetime(2026, 11, 28, tzinfo=timezone.utc)
    with sqlite3.connect(queue.path) as c:
        c.execute("INSERT INTO release_switch(singleton,deployment_sha,switched_at) VALUES(1,'tested',?)", (start.isoformat(),))
        c.execute("UPDATE distillation_outbox SET status='skipped',priority_reason=?",
                  (_record_fix(None, "model_answer_shape_retry", start.timestamp()+10),))
    with sqlite3.connect(ledger._path) as c:
        for _ in range(2 if duplicate else 1):
            c.execute("INSERT INTO events(ts,source_id,outcome,detail) VALUES(?,?,?,?)", (
                "2026-11-28T00:00:11Z", job.source_id, "card",
                f"model_answer_shape_retry:{job.job_id}: needs_data; reanchored_spans=0"))
    evidence = Path(__file__).resolve().parents[3] / "docs/deployment/evidence/L2-CARD-ANSWER-SHAPE-RETRY-ONCE-20261130/evidence.json"
    script = json.loads(evidence.read_text())["hosted_acceptance"]["read_only_python"]
    monkeypatch.setattr("sys.argv", ["probe", "--queue", str(queue.path), "--ledger", str(ledger._path),
                                    "--start", start.isoformat(), "--expected-sha", "tested"])
    with pytest.raises(SystemExit) as exc:
        exec(compile(script, "answer-shape-hosted-probe", "exec"), {"__name__": "__main__"})
    result = json.loads(capsys.readouterr().out)
    assert exc.value.code == (1 if duplicate else 0)
    assert result["accepted"] is not duplicate
    assert result["retry_outcomes"] == {"card:needs_data": 2 if duplicate else 1}
    assert bool(result["rows_retried_twice"]) is duplicate


@pytest.mark.parametrize("partial", [False, True])
def test_controller_confirms_admission_cache_only_after_catch_up(tmp_path, monkeypatch, partial):
    from services.source_ingestion import distillation_controller as ctl
    from services.source_ingestion.distillation_worker import RegistrySyncResult

    config = DistillationControllerConfig(
        database_url="postgresql://unused/test", registry_url="http://unused", interval_seconds=60,
        max_ticks=1, state_path=tmp_path / "state.json", alive_path=tmp_path / "alive",
        job_queue_path=tmp_path / "queue.sqlite3", seed_store_path=tmp_path / "seeds.jsonl",
        evidence_store_path=tmp_path / "unused", source_dirs=[],
    )
    source = _normalized_source("new-source", tenant_id="test")
    reads = []

    def read(**kwargs):
        cache = kwargs["admission_cache"]
        assert cache is config.source_admission_cache
        reads.append(dict(cache.checked))
        kwargs["summary"].update(source_read_partial=partial, eligible_source_count=1234)
        if cache.checked:
            return []
        cache.pending = {7: "fingerprint"}
        return [source]

    monkeypatch.setattr(ctl, "read_source_records_for_tenant", read)
    monkeypatch.setattr(ctl, "_make_registry_sync", lambda _: lambda request: RegistrySyncResult(
        registry_id=f"reg-{request.source.source_id}", status="synced"))
    factory = ctl.make_distillation_worker
    fail = True

    def make_worker(**kwargs):
        nonlocal fail
        if fail:
            fail = False

            class FailedWorker:
                def catch_up(self, *_args, **_kwargs):
                    raise RuntimeError("admission failed before commit")

            return FailedWorker()
        return factory(**kwargs)

    monkeypatch.setattr(ctl, "make_distillation_worker", make_worker)
    state = ControllerState(controller_id="test-controller", controller_name="distillation",
                            environment="test", tenant_id="test", deployment={"git_sha": "test"})
    queue = DistillationJobQueue(config.job_queue_path)

    def tick():
        return run_controller_tick(config=config, state=state, store=ControllerStateStore(config.state_path),
                                   writer=DummyLoopWriter(), queue=queue)

    with pytest.raises(DistillationControllerError, match="admission failed before commit"):
        tick()
    assert config.source_admission_cache.checked == {}
    result = tick()
    assert result["status"] == "success"
    assert result["desired"]["source_read_partial"] is partial
    assert result["desired"]["eligible_source_count"] == 1234
    assert config.source_admission_cache.checked == {7: "fingerprint"}
    assert tick()["status"] == "success"
    assert reads == [{}, {}, {7: "fingerprint"}]
    # A separately constructed controller config (process restart) starts cold.
    assert ctl.config_from_env().source_admission_cache.checked == {}


@pytest.mark.parametrize("as_of", [
    datetime(2026, 11, 25, 6, 0, tzinfo=timezone.utc),
    datetime(2026, 11, 25, 23, 59, tzinfo=timezone.utc),
    datetime(2026, 11, 26, 0, 30, tzinfo=timezone.utc),
    datetime(2026, 11, 26, 8, 0, tzinfo=timezone(timedelta(hours=9))),
])
def test_card_binding_end_day_is_the_shared_settled_rule(tmp_path, as_of) -> None:
    """TEMPLATE-SEARCH-WINDOW-ENDS-PREVIOUS-DAY-20261203: the card binding resolves the same end day as before
    (UTC date of as_of minus one day), now from governed_market_dataset.settled_end_day."""
    pytest.importorskip("pyarrow")
    from datetime import date

    from services.research import governed_market_dataset as governed
    from services.research.tests.test_governed_market_dataset import row
    from services.source_ingestion import distillation_controller as controller
    from services.source_ingestion.corporate_action_reader import persist_verified_actions
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    before = (as_of.astimezone(timezone.utc).date() - timedelta(days=1)).isoformat()
    assert governed.settled_end_day(as_of) == before
    store = DailyBarsStore(tmp_path / "store")
    days, day = [], date(2026, 11, 26)
    while len(days) < 70:
        if day.weekday() < 5:
            days.append(day.isoformat())
        day -= timedelta(days=1)
    for i, d in enumerate(sorted(days)):
        store.write_day(d, [row(s, d, 100.0 + i) for s in ("2330.TW", "2317.TW")], ingest_run_id=f"r-{d}")
    persist_verified_actions(tmp_path / "store", [])
    env = {"PANTHEON_L2_CARD_DATASET_ID": "governed-market:tw-daily",
           "GOVERNED_MARKET_STORE_ROOT": str(tmp_path / "store")}
    controller._BINDING_CACHE.clear()
    binding = controller.resolve_card_dataset_binding(as_of=as_of, env=env)
    assert binding["status"] == "bound"
    assert binding["market_boundary"]["window_end"] == max(d for d in days if d <= before)
    assert binding["dataset_id"].startswith("gmd-" + binding["market_boundary"]["window_end"] + "-")
    controller._BINDING_CACHE.clear()


def test_card_binding_records_price_adjustment_refreshes_on_new_action_and_fails_closed(tmp_path) -> None:
    pytest.importorskip("pyarrow")
    from services.research.tests.test_governed_market_dataset import NOW, build_store
    from services.source_ingestion import distillation_controller as controller
    from services.source_ingestion.corporate_action_reader import action_id, persist_verified_actions
    from services.source_ingestion.price_adjustment import PRICE_ADJUSTMENT_MODE

    store_dir = tmp_path / "store"
    ds = build_store(store_dir, days=70, symbols=("0050.TW", "2330.TW"), seed_corporate_actions=False)
    env = {"PANTHEON_L2_CARD_DATASET_ID": "governed-market:tw-daily", "GOVERNED_MARKET_STORE_ROOT": str(store_dir)}
    controller._BINDING_CACHE.clear()
    # Missing corporate-action index fails closed.
    unavailable = controller.resolve_card_dataset_binding(as_of=NOW, env=env)
    assert unavailable["status"] == "unavailable"
    assert "corporate_action_reader_unavailable" in unavailable["reason"]

    # Seed empty index -> bound with empty applied_actions.
    persist_verified_actions(store_dir, [])
    controller._BINDING_CACHE.clear()
    first = controller.resolve_card_dataset_binding(as_of=NOW, env=env)
    assert first["status"] == "bound"
    assert first["price_adjustment"]["mode"] == PRICE_ADJUSTMENT_MODE
    assert first["price_adjustment"]["applied_actions"] == []

    # New action lands the same day -> binding cache refreshes automatically without manual clear.
    act = {
        "dataset": "tw_corporate_action",
        "action_id": action_id("TWSE", "0050", "split", ds[-5]),
        "venue": "TWSE", "symbol": "0050", "action_type": "split", "effective_date": ds[-5],
        "price_factor": 0.25, "quantity_factor": 4.0, "adjustment_eligible": True,
        "available_time": f"{ds[-6]}T12:00:00Z",
    }
    persist_verified_actions(store_dir, [act])
    refreshed = controller.resolve_card_dataset_binding(as_of=NOW, env=env)
    assert refreshed["status"] == "bound"
    assert [a["action_id"] for a in refreshed["price_adjustment"]["applied_actions"]] == [act["action_id"]]
    assert refreshed["price_adjustment"]["digest"] != first["price_adjustment"]["digest"]


def test_controller_cold_tick_221s_read_plus_282s_rest_stays_within_300s_health_window(
    tmp_path, monkeypatch
) -> None:
    """DISTILLATION-COLD-TICK-BOUND-20261204: reproduce Root 47239745390's exact 504.2195 s
    unbounded cold tick (221.5272 s cold change-xid read of 66,452 rows + 282.6923 s downstream
    reconcile across 100 jobs) through normal production source/queue/controller entry points.
    Every cold slice and the subsequent warm tick stay well inside the existing 300 s health window."""
    import sys
    from types import SimpleNamespace
    from services.source_ingestion import distillation_controller as ctl
    from services.source_ingestion.distillation_worker import RegistrySyncResult
    from services.source_ingestion.hypothesis_card import ExtractionOutcome

    # Observed Root 47239745390 counts:
    # 66,452 total source rows = 56,942 already admitted + 36 new eligible + 9,474 ineligible.
    total_rows = 66_452
    already_admitted_end = 56_942
    new_eligible_end = 56_978  # 36 new eligible rows (56,943..56,978)
    per_batch_seconds = 221.5272 / 665.0
    clock_state = {"now": 10_000.0}

    def clock() -> float:
        return clock_state["now"]

    class _FakeCursor:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return list(self._rows)

    def make_payload(append_id: int) -> dict[str, Any]:
        if append_id <= already_admitted_end:
            return {
                "source_id": f"src-old-{append_id}",
                "connector_id": "conn",
                "source_type": "news",
                "title": "Existing",
                "content_ref": f"ref://old-{append_id}",
                "status": "normalized",
                "metadata": {"tenant_id": "test"},
            }
        if append_id <= new_eligible_end:
            return {
                "source_id": f"src-new-{append_id - already_admitted_end:02d}",
                "connector_id": "conn",
                "source_type": "news",
                "title": "Fresh",
                "content_ref": f"ref://new-{append_id}",
                "status": "normalized",
                "metadata": {"tenant_id": "test"},
            }
        return {
            "source_id": f"src-market-{append_id}",
            "connector_id": "conn",
            "source_type": "market",
            "title": "Market Bundle",
            "content_ref": f"ref://mkt-{append_id}",
            "status": "normalized",
            "metadata": {"tenant_id": "test", "collector_market_bundle": True},
        }

    class _HostedColdPgConn:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, params=()):
            if sql.startswith("SET"):
                return _FakeCursor([])
            if sql.startswith("SELECT pg_snapshot_xmin"):
                clock_state["now"] += 0.001
                return _FakeCursor([("500",)])
            if sql.startswith("WITH batch"):
                after, page_size, tenant = params
                assert tenant == "test"
                clock_state["now"] += 0.02
                start = max(1, int(after) + 1)
                end = min(total_rows, start + int(page_size) - 1)
                return _FakeCursor([(i, "1", True) for i in range(start, end + 1)])
            if sql.startswith("SELECT append_id, change_xid::text"):
                clock_state["now"] += 0.002
                return _FakeCursor([])
            if sql.startswith("SELECT append_id FROM"):
                clock_state["now"] += 0.002
                return _FakeCursor([(i,) for i in params[1] if 1 <= i <= total_rows])
            if sql.startswith("SELECT payload"):
                ids = list(params[1])
                clock_state["now"] += per_batch_seconds * (len(ids) / 100.0)
                return _FakeCursor([(make_payload(i), i, f"fp-{i}", "1") for i in ids])
            raise AssertionError(f"Unexpected SQL: {sql}")

    monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(connect=lambda *_a, **_kw: _HostedColdPgConn()))
    monkeypatch.setenv("SOURCE_INGEST_EVIDENCE_BACKEND", "postgres")
    monkeypatch.setenv("SOURCE_INGEST_EVIDENCE_DSN", "postgresql://unused/test")

    state_path = tmp_path / "controller_state.json"
    alive_path = tmp_path / "distill_controller_alive"
    config = DistillationControllerConfig(
        database_url="postgresql://unused/test",
        registry_url="http://mock-registry:8087",
        interval_seconds=60,
        max_ticks=1,
        state_path=state_path,
        alive_path=alive_path,
        job_queue_path=tmp_path / "job_queue.sqlite3",
        seed_store_path=tmp_path / "seeds.jsonl",
        evidence_store_path=tmp_path / "unused.jsonl",
        source_dirs=[tmp_path],
        health_max_age_seconds=300,
    )
    ctl._NORMAL_WORK_SEEN.clear()
    ctl._HARD_FAILURES.clear()
    queue = DistillationJobQueue(config.job_queue_path)
    # Seed 64 already-pending news jobs (together with 36 newly admitted -> 100 jobs total).
    for idx in range(64):
        queue.enqueue_source_record(
            _normalized_source(f"pre-pending-{idx:02d}", source_type="news", tenant_id="test"),
        )
    # Fast receipt check for the 56,942 historically admitted rows without writing 56k SQLite rows.
    orig_queue_get = queue.get

    def fast_queue_get(source_id: str, source_digest: str | None = None):
        if source_id.startswith("src-old-"):
            return SimpleNamespace(source_id=source_id, source_digest=source_digest)
        return orig_queue_get(source_id, source_digest)

    monkeypatch.setattr(queue, "get", fast_queue_get)

    # Unbounded downstream workload matching Root 47239745390's 282.6923 s rest:
    # 2 x 90s extraction retries + 2 x 45s skips + 96 x 0.132211458s defer churn = 282.6923 s.
    extractor_calls: list[str] = []
    extractor_mode = {"warm": False}

    class _Root57Extractor:
        call_deadline_seconds = 90.0

        class ledger:  # noqa: N801
            @staticmethod
            def summary() -> dict[str, Any]:
                return {}

        def extract(self, source, *, digest="", reuse_answers=True):
            extractor_calls.append(source.source_id)
            if extractor_mode["warm"]:
                clock_state["now"] += 1.0
                return ExtractionOutcome("no_hypothesis", detail="warm_abstained")
            # First two calls are slow timeouts (90s each); next two are slow skips (45s each).
            if len(extractor_calls) % 2 == 1:
                clock_state["now"] += 90.0
                return ExtractionOutcome("unavailable", detail="timeout: OPENCLAW_RESPONSES_TIMEOUT")
            clock_state["now"] += 45.0
            return ExtractionOutcome("no_hypothesis", detail="slow_abstained")

    orig_make_worker = ctl.make_distillation_worker

    def make_worker(**kwargs):
        kwargs["hypothesis_extractor"] = _Root57Extractor()
        kwargs["registry_sync"] = lambda req: RegistrySyncResult(
            registry_id=f"reg-{req.source.source_id}", status="synced"
        )
        return orig_make_worker(**kwargs)

    monkeypatch.setattr(ctl, "make_distillation_worker", make_worker)

    state = ControllerState(
        controller_id="c-cold", controller_name="strategy-distillation-controller",
        environment="dev", tenant_id="test", deployment={"git_sha": "test-sha"},
    )
    store = ControllerStateStore(state_path)
    store.save(state)
    writer = DummyLoopWriter()

    cold_results = []
    for _ in range(8):
        res = run_controller_tick(
            config=config, state=state, store=store, writer=writer, queue=queue, monotonic=clock,
        )
        cold_results.append(res)
        # Every cold tick stays strictly inside the 210s whole-tick budget and 300s health window.
        assert res["status"] == "success"
        assert res["tick_wall_seconds"] < 210.0
        assert res["tick_wall_seconds"] + config.interval_seconds < config.health_max_age_seconds
        assert alive_path.exists()
        assert queue.metrics()["leased"] == 0
        # Simulate normal scheduler sleep between ticks.
        clock_state["now"] += float(config.interval_seconds)
        if res["desired"]["source_eligibility_complete"]:
            break

    # Tick 1 bounded cold read (~60s) + bounded downstream (1 call, 90s -> ~150s vs 504.22s!).
    tick1 = cold_results[0]
    assert tick1["desired"]["source_read_partial"] is True
    assert tick1["desired"]["source_read_deadline_reached"] is True
    assert tick1["desired"]["source_read_seconds"] < 62.0
    assert tick1["desired"]["source_payloads_decoded"] > 15_000
    assert tick1["desired"]["source_pending_reads"] > 40_000
    assert tick1["reconcile"]["tick_deadline_reached"] is True
    assert tick1["reconcile"]["extraction_retried"] == 1
    assert tick1["reconcile"]["deferred"] == 1  # Not 96!

    # Cold baseline finishes across ticks with exact hosted-shape counts and all 36 new rows admitted.
    last_cold = cold_results[-1]
    assert last_cold["desired"]["source_eligibility_complete"] is True
    assert last_cold["desired"]["source_pending_reads"] == 0
    assert last_cold["desired"]["eligible_source_count"] == 56_978
    assert sum(r["reconcile"]["enqueued"] for r in cold_results) == 36

    # Warm tick after cold catch-up: 0 decoded payloads, fast source read, normal warm reconcile.
    extractor_mode["warm"] = True
    warm = run_controller_tick(
        config=config, state=state, store=store, writer=writer, queue=queue, monotonic=clock,
    )
    assert warm["status"] == "success"
    assert warm["desired"]["source_payloads_decoded"] == 0
    assert warm["desired"]["source_read_partial"] is False
    assert warm["desired"]["source_read_deadline_reached"] is False
    assert warm["desired"]["source_read_seconds"] < 0.5
    assert warm["reconcile"]["skipped"] > 0
    assert warm["tick_wall_seconds"] < 210.0


def test_controller_tick_defense_in_depth_on_source_overrun_and_real_health_transitions(
    tmp_path, monkeypatch
) -> None:
    """DISTILLATION-COLD-TICK-BOUND-20261204: even if a source reader overruns to 221.5272 s,
    downstream work and optional maintenance defer cleanly instead of stacking 282.6923 s;
    genuine hard failures still stop refreshing the alive marker after max_consecutive_failed_ticks."""
    from services.source_ingestion import distillation_controller as ctl
    from services.source_ingestion.distillation_worker import RegistrySyncResult

    state_path = tmp_path / "state.json"
    alive_path = tmp_path / "alive"
    config = DistillationControllerConfig(
        database_url="postgresql://unused/test",
        registry_url="http://mock-registry:8087",
        interval_seconds=60,
        max_ticks=1,
        state_path=state_path,
        alive_path=alive_path,
        job_queue_path=tmp_path / "queue.sqlite3",
        seed_store_path=tmp_path / "seeds.jsonl",
        evidence_store_path=tmp_path / "unused.jsonl",
        source_dirs=[tmp_path],
        max_consecutive_failed_ticks=2,
        health_max_age_seconds=300,
    )
    ctl._NORMAL_WORK_SEEN.clear()
    ctl._HARD_FAILURES.clear()
    queue = DistillationJobQueue(config.job_queue_path)
    queue.enqueue_source_record(_normalized_source("existing-1", tenant_id="test"))
    clock_state = {"now": 500.0}
    new_source = _normalized_source("overrun-batch-1", tenant_id="test")
    sync_calls: list[str] = []
    mode = {"behavior": "overrun"}

    def fake_read(**kwargs):
        cache = kwargs["admission_cache"]
        if mode["behavior"] == "overrun":
            clock_state["now"] += 221.5272
            cache.pending = {1: "fp-1"}
            kwargs["summary"].update(
                source_read_partial=True,
                source_read_seconds=221.5272,
                eligible_source_count=1,
            )
            return [new_source]
        if mode["behavior"] == "fail":
            raise RuntimeError("postgres unreachable")
        kwargs["summary"].update(source_read_partial=False, source_read_seconds=0.05, eligible_source_count=1)
        return []

    monkeypatch.setattr(ctl, "read_source_records_for_tenant", fake_read)
    monkeypatch.setattr(
        ctl,
        "_make_registry_sync",
        lambda _: lambda req: (
            sync_calls.append(req.source.source_id)
            or RegistrySyncResult(registry_id=f"reg-{req.source.source_id}", status="synced")
        ),
    )

    prune_calls = 0
    orig_prune = queue.prune

    def tracked_prune(**kwargs):
        nonlocal prune_calls
        prune_calls += 1
        return orig_prune(**kwargs)

    monkeypatch.setattr(queue, "prune", tracked_prune)

    state = ControllerState(
        controller_id="c-def", controller_name="distillation",
        environment="dev", tenant_id="test", deployment={"git_sha": "sha"},
    )
    store = ControllerStateStore(state_path)
    store.save(state)
    writer = DummyLoopWriter()

    # Defense-in-depth: 221.5272s read overrun still admits returned batch and confirms cache,
    # defers downstream processing + prune, and finishes at 221.5272s (< 300s).
    res = run_controller_tick(
        config=config, state=state, store=store, writer=writer, queue=queue,
        monotonic=lambda: clock_state["now"],
    )
    assert res["status"] == "success"
    assert res["tick_wall_seconds"] == pytest.approx(221.5272)
    assert res["reconcile"]["enqueued"] == 1
    assert res["reconcile"]["processed"] == 0
    assert res["reconcile"]["tick_deadline_reached"] is True
    assert res["reconcile"]["maintenance_deferred"] is True
    assert sync_calls == []
    assert prune_calls == 0
    assert config.source_admission_cache.checked == {1: "fp-1"}
    assert queue.metrics()["pending"] == 2
    assert queue.metrics()["leased"] == 0
    assert alive_path.exists()

    # Real health transitions: consecutive hard failures stop refreshing the alive marker.
    mode["behavior"] = "fail"
    alive_path.write_text("stale-before-failures\nworking\n", encoding="utf-8")
    with pytest.raises(DistillationControllerError) as err1:
        run_controller_tick(
            config=config, state=state, store=store, writer=writer, queue=queue,
            monotonic=lambda: clock_state["now"],
        )
    assert err1.value.stage == "desired_read"
    assert "not_working" in alive_path.read_text(encoding="utf-8")  # 1st failure < max(2)

    alive_path.write_text("marker-frozen-on-2nd-failure\nnot_working\n", encoding="utf-8")
    with pytest.raises(DistillationControllerError) as err2:
        run_controller_tick(
            config=config, state=state, store=store, writer=writer, queue=queue,
            monotonic=lambda: clock_state["now"],
        )
    assert err2.value.stage == "desired_read"
    # 2nd consecutive hard failure reaches max_consecutive_failed_ticks=2 -> marker NOT refreshed.
    assert alive_path.read_text(encoding="utf-8").startswith("marker-frozen-on-2nd-failure")

    # Genuine recovery tick processes the 2 queued jobs, runs prune, and refreshes alive marker.
    mode["behavior"] = "ok"
    recovered = run_controller_tick(
        config=config, state=state, store=store, writer=writer, queue=queue,
        monotonic=lambda: clock_state["now"],
    )
    assert recovered["status"] == "success"
    assert recovered["reconcile"]["registry_synced"] == 2
    assert prune_calls == 1
    assert "working" in alive_path.read_text(encoding="utf-8")
    assert not alive_path.read_text(encoding="utf-8").startswith("marker-frozen-on-2nd-failure")


def test_tick_budgets_continuous_across_supported_intervals_and_health_windows(tmp_path) -> None:
    """DISTILLATION-COLD-TICK-BOUND-20261204: _tick_budgets must taper smoothly across
    supported intervals (including 240 -> 241 at health=300) without any upward jump."""
    from services.source_ingestion.distillation_controller import _tick_budgets

    def make_cfg(health: int, interval: int) -> DistillationControllerConfig:
        return DistillationControllerConfig(
            database_url="postgresql://unused/test",
            registry_url="http://mock-registry:8087",
            interval_seconds=interval,
            max_ticks=1,
            state_path=tmp_path / "state.json",
            alive_path=tmp_path / "alive",
            job_queue_path=tmp_path / "queue.sqlite3",
            seed_store_path=tmp_path / "seeds.jsonl",
            evidence_store_path=tmp_path / "unused.jsonl",
            source_dirs=[tmp_path],
            health_max_age_seconds=health,
        )

    # Exact default budget and exact 240 -> 241 boundary with health=300.
    assert _tick_budgets(make_cfg(300, 60)) == (210.0, 60.0)
    w240, s240 = _tick_budgets(make_cfg(300, 240))
    w241, s241 = _tick_budgets(make_cfg(300, 241))
    assert (w240, s240) == (30.0, 10.5)
    assert (w241, s241) == (29.0, pytest.approx(10.15))
    assert w241 <= w240 and s241 <= s240
    assert 241 + w241 <= 300.0

    # Sweep across supported and over-window intervals for multiple health windows.
    for health in (10, 30, 60, 120, 300, 600):
        prev_whole = float("inf")
        prev_source = float("inf")
        for interval in range(1, health + 61):
            whole, source = _tick_budgets(make_cfg(health, interval))
            assert 1.0 <= source <= whole
            assert whole <= prev_whole, f"discontinuity at health={health}, interval={interval}: {prev_whole} -> {whole}"
            assert source <= prev_source, f"source jump at health={health}, interval={interval}: {prev_source} -> {source}"
            if interval < health:
                assert interval + whole <= health, f"interval+whole exceeded health at health={health}, interval={interval}"
            prev_whole, prev_source = whole, source


def test_controller_warm_tick_slow_downstream_319s_stays_within_health_window(
    tmp_path, monkeypatch
) -> None:
    """DISTILLATION-COLD-TICK-BOUND-20261204: reproduce Root 57 restored worker aa8311b5587a's
    warm tick (0.105 s source read + 319.3 s unbounded downstream across 100 pending jobs)
    and verify the shared whole-tick deadline keeps warm ticks inside the 300 s health window."""
    from services.source_ingestion import distillation_controller as ctl
    from services.source_ingestion.distillation_worker import RegistrySyncResult
    from services.source_ingestion.hypothesis_card import ExtractionOutcome

    clock_state = {"now": 20_000.0}

    def clock() -> float:
        return clock_state["now"]

    config = DistillationControllerConfig(
        database_url="postgresql://unused/test",
        registry_url="http://mock-registry:8087",
        interval_seconds=60,
        max_ticks=1,
        state_path=tmp_path / "state.json",
        alive_path=tmp_path / "alive",
        job_queue_path=tmp_path / "queue.sqlite3",
        seed_store_path=tmp_path / "seeds.jsonl",
        evidence_store_path=tmp_path / "unused.jsonl",
        source_dirs=[tmp_path],
        health_max_age_seconds=300,
    )
    ctl._NORMAL_WORK_SEEN.clear()
    ctl._HARD_FAILURES.clear()
    queue = DistillationJobQueue(config.job_queue_path)
    for idx in range(100):
        queue.enqueue_source_record(
            _normalized_source(f"warm-src-{idx:03d}", source_type="news", tenant_id="test"),
        )

    def warm_read(**kwargs):
        clock_state["now"] += 0.105
        kwargs["summary"].update(
            source_read_partial=False,
            source_read_deadline_reached=False,
            source_scan_complete=True,
            source_payloads_decoded=0,
            source_read_seconds=0.105,
            eligible_source_count=56_984,
        )
        return []

    monkeypatch.setattr(ctl, "read_source_records_for_tenant", warm_read)

    # Simulate aa8311b5587a tick 4: 7 abstentions (~10s each = 70s) + 90s timeout (= 160s),
    # then a 2nd 90s timeout would overshoot 210s whole-tick budget (+ 91-job defer churn = 319s).
    calls = {"n": 0}

    class _WarmSlowExtractor:
        call_deadline_seconds = 90.0

        class ledger:  # noqa: N801
            @staticmethod
            def summary() -> dict[str, Any]:
                return {}

        def extract(self, source, *, digest="", reuse_answers=True):
            calls["n"] += 1
            if calls["n"] <= 7:
                clock_state["now"] += 10.0
                return ExtractionOutcome("no_hypothesis", detail="warm_abstained")
            clock_state["now"] += 90.0
            return ExtractionOutcome("unavailable", detail="timeout: OPENCLAW_RESPONSES_TIMEOUT")

    orig_make_worker = ctl.make_distillation_worker

    def make_worker(**kwargs):
        kwargs["hypothesis_extractor"] = _WarmSlowExtractor()
        kwargs["registry_sync"] = lambda req: RegistrySyncResult(
            registry_id=f"reg-{req.source.source_id}", status="synced"
        )
        return orig_make_worker(**kwargs)

    monkeypatch.setattr(ctl, "make_distillation_worker", make_worker)

    state = ControllerState(
        controller_id="c-warm", controller_name="strategy-distillation-controller",
        environment="dev", tenant_id="test", deployment={"git_sha": "sha"},
    )
    store = ControllerStateStore(config.state_path)
    store.save(state)
    writer = DummyLoopWriter()

    res = run_controller_tick(
        config=config, state=state, store=store, writer=writer, queue=queue, monotonic=clock,
    )
    assert res["status"] == "success"
    assert res["desired"]["source_read_seconds"] < 0.308
    assert res["tick_wall_seconds"] < 210.0
    assert res["tick_wall_seconds"] + config.interval_seconds < config.health_max_age_seconds
    assert res["reconcile"]["skipped"] == 7
    assert res["reconcile"]["extraction_retried"] == 1
    assert res["reconcile"]["deferred"] == 1
    assert res["reconcile"]["processed"] == 9  # Stopped immediately instead of 91-job defer churn
    assert queue.metrics()["leased"] == 0
    assert config.alive_path.exists()


def test_controller_reserves_time_for_skip_blocks_and_their_expiry(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from services.source_ingestion import distillation_controller as controller
    from services.source_ingestion import distillation_worker as storage

    monkeypatch.setattr(storage, "COMPACT_AFTER_PRUNED_BYTES", 1)
    config = SimpleNamespace(terminal_retention_seconds=7*86400, dead_letter_retention_seconds=30*86400)
    clock = [1_000_000.]
    queue = DistillationJobQueue(tmp_path / "controller", now=lambda: clock[0])
    src = _normalized_source(source_type="market", tenant_id="t")
    job = queue.enqueue_source_record(src)
    queue.mark_skipped(job.job_id, reason=MARKET_SOURCE_SKIP_REASON)
    clock[0] += 86401
    assert controller._prune_due(queue, config)
    assert controller._maintenance_reserve_seconds(queue, 210, config) > 0
    result = {}
    assert not controller._maintain_queue(queue, config, result, 30., lambda: 0.)
    assert result["pruned"]["folded"] == 1
    assert not controller._prune_due(queue, config)
    assert queue.source_for_job(job).to_dict() == src.to_dict()
    clock[0] += 6*86400
    assert controller._prune_due(queue, config)
    result = {}
    assert not controller._maintain_queue(queue, config, result, 30., lambda: 0.)
    assert result["pruned"]["payloads"] == 1
    assert not controller._prune_due(queue, config)
    assert queue.source_for_job(job) is None
    assert queue.enqueue_source_record(src).status == "skipped"


def test_replay_of_a_daily_card_draft_written_without_bar_frequency_is_already_terminal(tmp_path, monkeypatch):
    """The daily writer stored symbols but no bar_frequency; a write-then-lost-ack retry must still match it."""
    from services.research.strategy_spec.test_conversion import _CARD, _rule
    from services.source_ingestion import distillation_controller as controller

    request, config = _replay_fixture(tmp_path)
    seed = request.seed
    request = replace(request, seed=replace(
        seed, metadata={**seed.metadata, "hypothesis_card": {**_CARD, "factor_rule_v1": _rule()}}))
    binding = {
        "dataset_id": "gmd-2026-11-12-aaaaaaaaaaaa", "source_dataset_refs": ["daily_bars:2026-11-12"],
        "symbols": ["2330.TW", "2317.TW"], "scope": "all_governed_tw", "bar_frequency": "1d",
        "market_boundary": {"bound_symbols": 2}, "price_adjustment": {"status": "adjusted"},
    }
    monkeypatch.setattr(controller, "card_dataset_binding_from_env", lambda **kw: copy.deepcopy(binding))
    stored = _stored_draft(controller._build_registry_payload(
        request=request, registry_id=controller._versioned_registry_id(request.source, request.job)))
    metadata = stored["entry"]["metadata"]["strategy_spec"]["metadata"]
    assert metadata["card_wiring"]["status"] == "gate_ready"
    # Exactly the keys the previous daily writer stored.
    assert set(metadata["backtest_dataset"]) == {
        "dataset_id", "source_dataset_refs", "binding", "symbols", "scope", "market_boundary", "price_adjustment"}
    monkeypatch.setattr(controller, "_get_registry_entry", lambda *a: stored)
    monkeypatch.setattr(controller, "_register_strategy_spec_if_absent", lambda *a: pytest.fail("no write"))
    assert controller._make_registry_sync(config)(request).status == "already_terminal"
