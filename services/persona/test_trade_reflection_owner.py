from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from services.persona.write_owner import (
    CreatePersonaRequest,
    PersistentPersonaOwner,
    create_app,
)
from services.runtime_auth_inbound import encode_jwt_hs256

JWT_SECRET = "persona-reflection-test-secret"


def _auth_header(tenant_id: str = "tenant-1", roles: list[str] | None = None) -> dict[str, str]:
    token = encode_jwt_hs256(
        {
            "sub": "test-operator",
            "roles": roles or ["operator", "admin", "persona.admin"],
            "tenant_id": tenant_id,
            "exp": 4102444800,
        },
        secret=JWT_SECRET,
    )
    return {"Authorization": f"Bearer {token}"}


class MockReflectionProvider:
    name = "mock-openclaw"
    model = "mock-model-v1"

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls = 0

    def reflect(self, *, facts: dict[str, Any], trigger: str) -> dict[str, Any]:
        self.calls += 1
        if self.fail:
            raise RuntimeError("provider unavailable")
        return {
            "expected_vs_actual": {"thesis": "supported", "entry_quality": "good"},
            "attribution": "process",
            "counterfactuals": [{"alternative_action": "wait", "estimated_impact": "higher", "assumptions": "same"}],
            "lesson_candidates": [{"scope": "strategy", "proposed_change": "fine tune", "confidence": 0.8}],
            "mistakes": [],
            "what_worked": ["timing"],
            "unknowns": [],
            "followups": [],
        }


def _setup_app(
    td: str,
    monkeypatch: pytest.MonkeyPatch,
    provider: Any = None,
    telemetry_data: dict[str, Any] | None = None,
) -> tuple[TestClient, PersistentPersonaOwner, Path]:
    monkeypatch.setenv("PERSONA_AUTH_MODE", "strict")
    monkeypatch.setenv("PERSONA_JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("PANTHEON_PERSONA_SERVICE_TOKEN", "persona-svc-token")

    store_path = Path(td) / "personas.json"
    owner = PersistentPersonaOwner.from_json_path(store_path)
    owner.create(
        CreatePersonaRequest(
            actor_id="test-operator",
            persona_id="p-alpha",
            name="Alpha Persona",
            mandate="Alpha Mandate",
            tenant_id="tenant-1",
        )
    )

    def fetcher(ep_id: str, tenant_id: str | None, auth: str | None) -> dict[str, Any] | None:
        if telemetry_data and ep_id in telemetry_data:
            return telemetry_data[ep_id]
        if ep_id == "ep-1":
            return {
                "trade_episode_id": "ep-1",
                "persona_id": "p-alpha",
                "tenant_id": "tenant-1",
                "status": "closed",
                "realized_pnl": 100.0,
            }
        return None

    app = create_app(
        owner=owner,
        reflection_provider=provider or MockReflectionProvider(),
        telemetry_fetcher=fetcher,
    )
    return TestClient(app), owner, store_path


def test_reflection_retry_happy_path_and_durable_readback(monkeypatch: pytest.MonkeyPatch) -> None:
    with tempfile.TemporaryDirectory() as td:
        client, owner, store_path = _setup_app(td, monkeypatch)
        headers = {**_auth_header("tenant-1"), "Idempotency-Key": "idemp-1"}
        body = {"reason": "manual review of trade"}
        resp = client.post("/api/personas/p-alpha/trade-journal/ep-1/reflection:retry", headers=headers, json=body)
        assert resp.status_code == 202
        data = resp.json()["data"]
        assert data["action"] == "reflection.retry"
        assert data["persona_id"] == "p-alpha"
        assert data["resource_id"] == "ep-1"
        assert data["status"] == "accepted"
        assert "facts_snapshot_ref" in data
        assert "reflection_id" in data

        readback = client.get("/api/personas/p-alpha/trade-reflections", headers=_auth_header("tenant-1"))
        assert readback.status_code == 200
        reflections = readback.json()["data"]
        assert len(reflections) == 1
        assert reflections[0]["trade_episode_id"] == "ep-1"
        assert reflections[0]["attribution"] == "process"

        # Fresh process reads back from same store path
        fresh_owner = PersistentPersonaOwner.from_json_path(store_path)
        fresh_app = create_app(owner=fresh_owner)
        fresh_client = TestClient(fresh_app)
        fresh_readback = fresh_client.get("/api/personas/p-alpha/trade-reflections", headers=_auth_header("tenant-1"))
        assert fresh_readback.status_code == 200
        assert len(fresh_readback.json()["data"]) == 1


def test_reflection_retry_idempotency_and_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    with tempfile.TemporaryDirectory() as td:
        client, _, _ = _setup_app(td, monkeypatch)
        headers = {**_auth_header("tenant-1"), "Idempotency-Key": "idemp-same"}
        body = {"reason": "initial review"}
        first = client.post("/api/personas/p-alpha/trade-journal/ep-1/reflection:retry", headers=headers, json=body)
        assert first.status_code == 202

        # Replay with same key and same payload returns same receipt
        replay = client.post("/api/personas/p-alpha/trade-journal/ep-1/reflection:retry", headers=headers, json=body)
        assert replay.status_code == 202
        assert replay.json()["data"]["receipt_id"] == first.json()["data"]["receipt_id"]
        assert replay.json()["meta"]["idempotent_replay"] is True

        # Replay with same key but different reason causes 409 conflict
        conflict = client.post("/api/personas/p-alpha/trade-journal/ep-1/reflection:retry", headers=headers, json={"reason": "changed reason"})
        assert conflict.status_code == 409


def test_facts_snapshot_ref_mismatch_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    with tempfile.TemporaryDirectory() as td:
        client, _, _ = _setup_app(td, monkeypatch)
        headers = {**_auth_header("tenant-1"), "Idempotency-Key": "idemp-mismatch"}
        body = {"reason": "review", "facts_snapshot_ref": "facts://sha256/fake-hash"}
        resp = client.post("/api/personas/p-alpha/trade-journal/ep-1/reflection:retry", headers=headers, json=body)
        assert resp.status_code == 409


def test_missing_episode_and_cross_persona_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    with tempfile.TemporaryDirectory() as td:
        telemetry = {
            "ep-other": {
                "trade_episode_id": "ep-other",
                "persona_id": "p-other",
                "tenant_id": "tenant-1",
            }
        }
        client, _, _ = _setup_app(td, monkeypatch, telemetry_data=telemetry)
        headers = {**_auth_header("tenant-1"), "Idempotency-Key": "idemp-missing"}
        missing = client.post("/api/personas/p-alpha/trade-journal/ep-nonexistent/reflection:retry", headers=headers, json={"reason": "r"})
        assert missing.status_code == 404

        other = client.post("/api/personas/p-alpha/trade-journal/ep-other/reflection:retry", headers=headers, json={"reason": "r"})
        assert other.status_code == 403


def test_cross_tenant_denial(monkeypatch: pytest.MonkeyPatch) -> None:
    with tempfile.TemporaryDirectory() as td:
        client, _, _ = _setup_app(td, monkeypatch)
        # Foreign tenant caller token
        headers = {**_auth_header("tenant-foreign"), "Idempotency-Key": "idemp-foreign"}
        resp = client.post("/api/personas/p-alpha/trade-journal/ep-1/reflection:retry", headers=headers, json={"reason": "r"})
        assert resp.status_code == 403


def test_provider_failure_zero_effects(monkeypatch: pytest.MonkeyPatch) -> None:
    with tempfile.TemporaryDirectory() as td:
        failing_provider = MockReflectionProvider(fail=True)
        client, owner, _ = _setup_app(td, monkeypatch, provider=failing_provider)
        headers = {**_auth_header("tenant-1"), "Idempotency-Key": "idemp-fail"}
        resp = client.post("/api/personas/p-alpha/trade-journal/ep-1/reflection:retry", headers=headers, json={"reason": "r"})
        assert resp.status_code == 503

        # Assert no reflection or idempotency entry persisted on failure
        persona = owner.get("p-alpha")
        assert not (persona.metadata or {}).get("trade_reflections")
        assert not (persona.metadata or {}).get("trade_reflection_idempotency")


def test_exact_nonempty_tenant_and_unauthenticated_denials(monkeypatch: pytest.MonkeyPatch) -> None:
    with tempfile.TemporaryDirectory() as td:
        mock_prov = MockReflectionProvider()
        client, owner, _ = _setup_app(td, monkeypatch, provider=mock_prov)

        # 1. Valid operator JWT without tenant returns 403 on POST retry before provider effect
        no_tenant_tok = encode_jwt_hs256({"sub": "op", "roles": ["operator", "admin"], "exp": 4102444800}, secret=JWT_SECRET)
        resp_post = client.post("/api/personas/p-alpha/trade-journal/ep-1/reflection:retry", headers={"Authorization": f"Bearer {no_tenant_tok}", "Idempotency-Key": "k-no-tenant"}, json={"reason": "test"})
        assert resp_post.status_code == 403
        assert mock_prov.calls == 0
        assert not (owner.get("p-alpha").metadata or {}).get("trade_reflections")

        # 2. Valid operator JWT without tenant returns 403 on GET readback
        resp_get = client.get("/api/personas/p-alpha/trade-reflections", headers={"Authorization": f"Bearer {no_tenant_tok}"})
        assert resp_get.status_code == 403

        # 3. Unauthenticated GET returns 401
        resp_unauth = client.get("/api/personas/p-alpha/trade-reflections")
        assert resp_unauth.status_code == 401


def test_concurrent_cas_no_lost_updates(monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor
    with tempfile.TemporaryDirectory() as td:
        telemetry = {
            "ep-1": {"trade_episode_id": "ep-1", "persona_id": "p-alpha", "tenant_id": "tenant-1", "status": "closed"},
            "ep-2": {"trade_episode_id": "ep-2", "persona_id": "p-alpha", "tenant_id": "tenant-1", "status": "closed"},
        }
        client, owner, _ = _setup_app(td, monkeypatch, telemetry_data=telemetry)

        # Interleaved concurrent requests for distinct episodes
        def _call(ep_and_key):
            ep, key = ep_and_key
            headers = {**_auth_header("tenant-1"), "Idempotency-Key": key}
            return client.post(f"/api/personas/p-alpha/trade-journal/{ep}/reflection:retry", headers=headers, json={"reason": f"retry {ep}"})

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(_call, [("ep-1", "k-1"), ("ep-2", "k-2")]))

        assert all(r.status_code == 202 for r in results)

        # Both reflections must survive in metadata
        persona = owner.get("p-alpha")
        stored_refs = (persona.metadata or {}).get("trade_reflections", [])
        stored_episodes = {r["trade_episode_id"] for r in stored_refs}
        assert stored_episodes == {"ep-1", "ep-2"}

        # Both idempotency entries must survive
        stored_idemp = (persona.metadata or {}).get("trade_reflection_idempotency", {})
        assert "k-1" in stored_idemp
        assert "k-2" in stored_idemp


def test_signed_missing_tenant_denies_before_owner_read(monkeypatch: pytest.MonkeyPatch) -> None:
    with tempfile.TemporaryDirectory() as td:
        counts = {"read": 0, "fetch": 0}
        client, owner, _ = _setup_app(td, monkeypatch)
        orig_get = owner.get
        def counted_get(pid):
            counts["read"] += 1
            return orig_get(pid)
        monkeypatch.setattr(owner, "get", counted_get)

        no_tenant_tok = encode_jwt_hs256({"sub": "op", "roles": ["operator"], "exp": 4102444800}, secret=JWT_SECRET)
        headers = {"Authorization": f"Bearer {no_tenant_tok}", "Idempotency-Key": "k-noten"}

        # POST retry denial before any owner.get
        resp_post = client.post("/api/personas/p-alpha/trade-journal/ep-1/reflection:retry", headers=headers, json={"reason": "test"})
        assert resp_post.status_code == 403
        assert counts["read"] == 0

        # GET readback denial before any owner.get
        resp_get = client.get("/api/personas/p-alpha/trade-reflections", headers={"Authorization": f"Bearer {no_tenant_tok}"})
        assert resp_get.status_code == 403
        assert counts["read"] == 0


def test_concurrent_same_key_atomic_claim_single_provider_call(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    class BlockingProvider:
        name = "blocking-provider"
        model = "v1"
        def __init__(self):
            self.calls = 0
            self.started = threading.Event()
            self.release = threading.Event()
            self.lock = threading.Lock()
        def reflect(self, *, facts, trigger):
            with self.lock:
                self.calls += 1
            self.started.set()
            assert self.release.wait(5), "timed out"
            return {"expected_vs_actual": {}, "attribution": "a", "counterfactuals": [], "lesson_candidates": []}

    with tempfile.TemporaryDirectory() as td:
        prov = BlockingProvider()
        client, _, _ = _setup_app(td, monkeypatch, provider=prov)
        headers = {**_auth_header("tenant-1"), "Idempotency-Key": "k-concurrent-atomic"}

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(client.post, "/api/personas/p-alpha/trade-journal/ep-1/reflection:retry", headers=headers, json={"reason": "conc"})
            assert prov.started.wait(5)
            f2 = pool.submit(client.post, "/api/personas/p-alpha/trade-journal/ep-1/reflection:retry", headers=headers, json={"reason": "conc"})
            prov.release.set()
            r1, r2 = f1.result(10), f2.result(10)

        assert prov.calls == 1
        assert all(r.status_code in (202, 409) for r in (r1, r2))
        receipts = [r.json()["data"]["receipt_id"] for r in (r1, r2) if r.status_code == 202]
        assert len(set(receipts)) == 1



class _FakeResp:
    def __init__(self, output: dict[str, Any]) -> None:
        self._body = json.dumps({"data": {"output": {"structured_data": output}}}).encode("utf-8")

    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def read(self) -> bytes:
        return self._body


def _patch_transport(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    from services.persona import write_owner

    sent: list[Any] = []
    output = MockReflectionProvider().reflect(facts={}, trigger="t")

    def fake_urlopen(req: Any, timeout: float = 0) -> _FakeResp:
        sent.append(req)
        return _FakeResp(output)

    monkeypatch.setattr(write_owner, "urlopen", fake_urlopen)
    return sent


def test_openclaw_provider_sends_adapter_token_not_persona_token(monkeypatch: pytest.MonkeyPatch) -> None:
    from services.persona.write_owner import OpenClawReflectionProvider

    monkeypatch.setenv("PANTHEON_PERSONA_SERVICE_TOKEN", "persona-svc-token")
    monkeypatch.setenv("PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN", "adapter-svc-token")
    sent = _patch_transport(monkeypatch)
    provider = OpenClawReflectionProvider(adapter_url="http://adapter:8104")
    assert provider.reflect(facts={"a": 1}, trigger="ep-1")["attribution"] == "process"
    assert sent[0].get_header("X-pantheon-service-token") == "adapter-svc-token"
    assert sent[0].full_url.endswith("/api/openclaw-adapter/assistant/providers/openclaw/structured")


def test_openclaw_provider_missing_adapter_token_fails_without_persona_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    from services.persona.write_owner import OpenClawReflectionProvider

    monkeypatch.setenv("PANTHEON_PERSONA_SERVICE_TOKEN", "persona-svc-token")
    monkeypatch.setenv("PERSONA_SERVICE_TOKEN", "persona-svc-token")
    monkeypatch.delenv("PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN", raising=False)
    sent = _patch_transport(monkeypatch)
    provider = OpenClawReflectionProvider(adapter_url="http://adapter:8104")
    with pytest.raises(RuntimeError, match="adapter service token"):
        provider.reflect(facts={}, trigger="ep-1")
    assert sent == []


def test_openclaw_provider_explicit_token_injection(monkeypatch: pytest.MonkeyPatch) -> None:
    from services.persona.write_owner import OpenClawReflectionProvider

    monkeypatch.delenv("PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN", raising=False)
    sent = _patch_transport(monkeypatch)
    OpenClawReflectionProvider(adapter_url="http://adapter:8104", token="explicit").reflect(facts={}, trigger="ep-1")
    assert sent[0].get_header("X-pantheon-service-token") == "explicit"


def test_openclaw_provider_timeout_covers_adapter_budget_and_surfaces_failures_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from services.persona import write_owner
    from services.persona.write_owner import OpenClawReflectionProvider

    monkeypatch.setenv("PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN", "adapter-svc-token")
    output = MockReflectionProvider().reflect(facts={}, trigger="t")
    timeouts: list[float] = []

    def ok_urlopen(req: Any, timeout: float = 0) -> _FakeResp:
        timeouts.append(timeout)
        return _FakeResp(output)

    monkeypatch.setattr(write_owner, "urlopen", ok_urlopen)
    provider = OpenClawReflectionProvider(adapter_url="http://adapter:8104")
    assert provider.reflect(facts={}, trigger="ep-1") == output
    # Adapter CLI cap is 170s and the evaluator outer allowance is 180s; a 25s provider turn must fit.
    assert timeouts == [170] and 25 < timeouts[0] <= 180

    calls: list[Any] = []

    def timeout_urlopen(req: Any, timeout: float = 0) -> _FakeResp:
        calls.append(req)
        raise TimeoutError("timed out")

    monkeypatch.setattr(write_owner, "urlopen", timeout_urlopen)
    with pytest.raises(RuntimeError, match="OpenClaw reflection provider failed: timed out"):
        provider.reflect(facts={}, trigger="ep-1")
    assert len(calls) == 1

    bad_calls: list[Any] = []

    def bad_shape_urlopen(req: Any, timeout: float = 0) -> Any:
        bad_calls.append(req)
        resp = _FakeResp({})
        resp._body = b'{"data": {}}'
        return resp

    monkeypatch.setattr(write_owner, "urlopen", bad_shape_urlopen)
    with pytest.raises(RuntimeError, match="OpenClaw reflection provider failed"):
        provider.reflect(facts={}, trigger="ep-1")
    assert len(bad_calls) == 1


def test_openclaw_provider_request_schema_is_the_canonical_slice(monkeypatch: pytest.MonkeyPatch) -> None:
    from services.persona.trade_reflection_pipeline import provider_extraction_schema
    from services.persona.write_owner import OpenClawReflectionProvider

    sent = _patch_transport(monkeypatch)
    OpenClawReflectionProvider(adapter_url="http://adapter:8104", token="explicit").reflect(facts={}, trigger="ep-1")
    assert json.loads(sent[0].data)["extraction_schema"] == provider_extraction_schema()


def test_openclaw_provider_request_body_includes_every_scope_label_and_meaning(monkeypatch: pytest.MonkeyPatch) -> None:
    from services.persona.trade_reflection_pipeline import (
        LESSON_SCOPE_DESCRIPTIONS,
        LESSON_SCOPE_LABELS,
        provider_extraction_schema,
    )
    from services.persona.write_owner import OpenClawReflectionProvider

    sent = _patch_transport(monkeypatch)
    OpenClawReflectionProvider(adapter_url="http://adapter:8104", token="explicit").reflect(
        facts={"episode": "ep-1"}, trigger="episode_closed"
    )
    body = json.loads(sent[0].data)
    schema = body["extraction_schema"]
    assert schema == provider_extraction_schema()
    lesson_props = schema["properties"]["lesson_candidates"]["items"]["properties"]
    assert lesson_props["scope"]["enum"] == list(LESSON_SCOPE_LABELS)
    serialized_schema = json.dumps(schema, ensure_ascii=False)
    for label in LESSON_SCOPE_LABELS:
        assert label in lesson_props["scope"]["description"]
        assert LESSON_SCOPE_DESCRIPTIONS[label] in lesson_props["scope"]["description"]
        assert label in serialized_schema
        assert LESSON_SCOPE_DESCRIPTIONS[label] in serialized_schema
    assert "proposed_change" in lesson_props["proposed_change"]["description"]
    assert "topic belongs in proposed_change" in lesson_props["proposed_change"]["description"].lower()


def test_stored_free_text_reflection_loads_unchanged_and_bad_new_scope_fails_without_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import uuid

    legacy_row = {
        "reflection_id": str(uuid.uuid4()),
        "trade_episode_id": str(uuid.uuid4()),
        "persona_id": "p-alpha",
        "reflection_version": 1,
        "trigger": "episode_closed",
        "facts_snapshot_ref": "facts://sha256/legacy",
        "facts_snapshot_hash": "sha256:legacy",
        "expected_vs_actual": {
            "thesis": "held",
            "entry_quality": None,
            "exit_quality": None,
            "sizing": None,
            "timing": None,
            "risk_adherence": None,
        },
        "counterfactuals": [],
        "attribution": "process",
        "mistakes": [],
        "what_worked": [],
        "unknowns": [],
        "followups": [],
        "lesson_candidates": [
            {
                "lesson_candidate_id": str(uuid.uuid4()),
                "scope": "Paper-trade performance attribution",
                "proposed_change": "Review exit attribution",
                "supporting_episode_ids": [str(uuid.uuid4())],
                "confidence": 0.6,
                "expiry": "2026-12-16T00:00:00Z",
            }
        ],
        "model": "mock-model-v1",
        "provider": "mock-openclaw",
        "prompt_template": "persona-trade-reflection-v1",
        "version": "1.0.0",
        "generated_at": "2026-11-16T00:00:00Z",
        "evidence_coverage": "complete",
        "review_state": "proposed",
    }

    class BadScopeProvider:
        name = "mock-openclaw"
        model = "mock-model-v1"

        def reflect(self, *, facts: dict[str, Any], trigger: str) -> dict[str, Any]:
            return {
                "expected_vs_actual": {"thesis": "supported"},
                "attribution": "process",
                "counterfactuals": [],
                "lesson_candidates": [
                    {"scope": "Paper-trade performance attribution", "proposed_change": "bad", "confidence": 0.5}
                ],
                "mistakes": [],
                "what_worked": [],
                "unknowns": [],
                "followups": [],
            }

    with tempfile.TemporaryDirectory() as td:
        client, owner, _ = _setup_app(td, monkeypatch, provider=BadScopeProvider())
        ok, _ = owner.try_metadata_cas(
            "p-alpha",
            guard=lambda cur: True,
            metadata_updates=lambda cur: {"trade_reflections": [legacy_row]},
            actor_id="fixture",
        )
        assert ok

        readback = client.get("/api/personas/p-alpha/trade-reflections", headers=_auth_header("tenant-1"))
        assert readback.status_code == 200
        assert readback.json()["data"] == [legacy_row]

        retry = client.post(
            "/api/personas/p-alpha/trade-journal/ep-1/reflection:retry",
            headers={**_auth_header("tenant-1"), "Idempotency-Key": "k-bad-scope"},
            json={"reason": "test bad scope"},
        )
        assert retry.status_code == 503
        after = client.get("/api/personas/p-alpha/trade-reflections", headers=_auth_header("tenant-1"))
        assert after.json()["data"] == [legacy_row]


class _StubLessonRegistrar:
    """Test double for the memory service lesson registry (these tests do not exercise registration)."""
    configured = True

    def register(self, candidates, authorization):
        return {"registered": [c["lesson_candidate_id"] for c in candidates], "already_registered": []}


@pytest.fixture(autouse=True)
def _stub_lesson_registrar(monkeypatch):
    import services.persona.write_owner as write_owner
    monkeypatch.setattr(write_owner, "MemoryLessonRegistrar", _StubLessonRegistrar)
