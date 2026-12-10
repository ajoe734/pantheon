from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
SERVICE_DIR = Path(__file__).resolve().parents[1]


def _load_main_module():
    name = "training_session_main_test_module"
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, SERVICE_DIR / "main.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_persona_authority_token_fail_closed_and_file_precedence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    main = _load_main_module()

    # Case 1: Neither variable set -> raises PersonaTargetError
    monkeypatch.delenv("TRAINING_SESSION_PERSONA_AUTHORITY_TOKEN", raising=False)
    monkeypatch.delenv("TRAINING_SESSION_PERSONA_AUTHORITY_TOKEN_FILE", raising=False)
    monkeypatch.delenv("PANTHEON_PERSONA_SERVICE_TOKEN", raising=False)
    with pytest.raises(
        main.PersonaTargetError,
        match="TRAINING_SESSION_PERSONA_AUTHORITY_TOKEN is required",
    ):
        main._persona_authority_token()

    # Case 2: PANTHEON_PERSONA_SERVICE_TOKEN alone does NOT satisfy persona authority (no plain token fallback)
    monkeypatch.setenv("PANTHEON_PERSONA_SERVICE_TOKEN", "plain-fallback-token")
    with pytest.raises(
        main.PersonaTargetError,
        match="TRAINING_SESSION_PERSONA_AUTHORITY_TOKEN is required",
    ):
        main._persona_authority_token()
    monkeypatch.delenv("PANTHEON_PERSONA_SERVICE_TOKEN", raising=False)

    # Case 3: Explicit direct TRAINING_SESSION_PERSONA_AUTHORITY_TOKEN set -> returns token
    monkeypatch.setenv("TRAINING_SESSION_PERSONA_AUTHORITY_TOKEN", "direct-authority-token")
    assert main._persona_authority_token() == "direct-authority-token"

    # Case 4: Token file configured via configured_service_token with mode 0600
    with tempfile.NamedTemporaryFile("w+", encoding="utf-8") as handle:
        os.chmod(handle.name, 0o600)
        handle.write("file-based-authority-token\n")
        handle.flush()
        monkeypatch.setenv("TRAINING_SESSION_PERSONA_AUTHORITY_TOKEN_FILE", handle.name)
        assert main._persona_authority_token() == "file-based-authority-token"

    # Case 5: Missing configured token file -> fails closed (no fallback to env)
    monkeypatch.setenv(
        "TRAINING_SESSION_PERSONA_AUTHORITY_TOKEN_FILE",
        "/tmp/nonexistent-persona-authority-token-file",
    )
    with pytest.raises(
        main.PersonaTargetError,
        match="TRAINING_SESSION_PERSONA_AUTHORITY_TOKEN credential unavailable",
    ):
        main._persona_authority_token()

    # Case 6: Unsafe permissions on token file -> fails closed
    with tempfile.NamedTemporaryFile("w+", encoding="utf-8") as handle:
        os.chmod(handle.name, 0o666)
        handle.write("unsafe-perm-token\n")
        handle.flush()
        monkeypatch.setenv("TRAINING_SESSION_PERSONA_AUTHORITY_TOKEN_FILE", handle.name)
        with pytest.raises(
            main.PersonaTargetError,
            match="TRAINING_SESSION_PERSONA_AUTHORITY_TOKEN credential unavailable",
        ):
            main._persona_authority_token()

    # Case 7: Invalid/empty token file -> fails closed
    with tempfile.NamedTemporaryFile("w+", encoding="utf-8") as handle:
        os.chmod(handle.name, 0o600)
        handle.write("   \n")
        handle.flush()
        monkeypatch.setenv("TRAINING_SESSION_PERSONA_AUTHORITY_TOKEN_FILE", handle.name)
        with pytest.raises(
            main.PersonaTargetError,
            match="TRAINING_SESSION_PERSONA_AUTHORITY_TOKEN credential unavailable",
        ):
            main._persona_authority_token()


def test_persona_target_url_rendering(monkeypatch: pytest.MonkeyPatch) -> None:
    main = _load_main_module()

    monkeypatch.setenv(
        "TEST_READBACK_TEMPLATE",
        "http://persona:8002/api/personas/{persona_id}/training-target?tenant={tenant_id}&session={session_id}",
    )
    url = main._persona_target_url(
        "TEST_READBACK_TEMPLATE",
        persona_id="persona-1",
        tenant_id="tenant-dev",
        session_id="session-1",
    )
    assert (
        url
        == "http://persona:8002/api/personas/persona-1/training-target?tenant=tenant-dev&session=session-1"
    )

    # Unset template raises PersonaTargetError
    with pytest.raises(main.PersonaTargetError, match="UNSET_TEMPLATE is required"):
        main._persona_target_url(
            "UNSET_TEMPLATE",
            persona_id="p",
            session_id="s",
        )


def test_compose_wires_persona_target_templates() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    training = compose["services"]["training-session-svc"]
    env = training["environment"]

    assert env["TRAINING_SESSION_PERSONA_READBACK_URL_TEMPLATE"] == (
        "${TRAINING_SESSION_PERSONA_READBACK_URL_TEMPLATE:-http://persona:8002/api/personas/{persona_id}/training-target}"
    )
    assert env["TRAINING_SESSION_PERSONA_TARGET_WRITE_URL_TEMPLATE"] == (
        "${TRAINING_SESSION_PERSONA_TARGET_WRITE_URL_TEMPLATE:-http://persona:8002/api/personas/{persona_id}/training-target}"
    )
    assert env["TRAINING_SESSION_PERSONA_TARGET_READBACK_URL_TEMPLATE"] == (
        "${TRAINING_SESSION_PERSONA_TARGET_READBACK_URL_TEMPLATE:-http://persona:8002/api/personas/{persona_id}/training-target}"
    )
    assert env["TRAINING_SESSION_APPROVAL_READBACK_URL_TEMPLATE"] == (
        "${TRAINING_SESSION_APPROVAL_READBACK_URL_TEMPLATE:-http://governance:8082/api/governance/approvals/{approval_decision_ref}}"
    )
    assert "TRAINING_SESSION_PERSONA_AUTHORITY_TOKEN" not in env
    assert env["TRAINING_SESSION_PERSONA_AUTHORITY_TOKEN_FILE"] == (
        "${TRAINING_SESSION_PERSONA_AUTHORITY_TOKEN_FILE:-"
        "/run/pantheon-principals/TRAINING_SESSION_PERSONA_AUTHORITY_TOKEN}"
    )


from fastapi.testclient import TestClient  # noqa: E402
from test_http_service import _load_service_module  # noqa: E402


def _test_tenant(module) -> str:
    client = TestClient(module.app)
    created = client.post("/api/training/sessions", json={
        "persona_id": "persona-alpha", "objective": "tenant probe", "actor_id": "operator-1",
        "created_at": "2026-04-28T18:00:00Z"})
    assert created.status_code == 201, created.text
    return created.json()["tenant_id"]


def _seed_preview_jobs(module, monkeypatch, jobs):
    tenant = _test_tenant(module)
    monkeypatch.setattr(module.store, "list_preview_jobs", lambda: [{"tenant_id": tenant, **j} for j in jobs])


def _pj(n: int, **extra):
    return {"job_id": f"pj-{n:03d}", "session_id": "s-1" if n % 2 else "s-2", "status": "queued",
            "requested_at": f"2026-12-01T00:{n // 60:02d}:{n % 60:02d}Z", **extra}


def test_preview_jobs_paged_newest_first_stable_under_inserts(monkeypatch) -> None:
    module = _load_service_module()
    client = TestClient(module.app)
    jobs = [_pj(n) for n in range(10)]
    jobs.append(_pj(3, job_id="pj-003b"))  # same requested_at as pj-003: id tie-break
    _seed_preview_jobs(module, monkeypatch, jobs)

    first = client.get("/api/training/preview-jobs", params={"page_size": 4}).json()
    ids = [j["job_id"] for j in first["jobs"]]
    assert ids == ["pj-009", "pj-008", "pj-007", "pj-006"]
    assert first["page_info"]["total"] == 11
    token = first["page_info"]["next_page_token"]
    assert token

    # New (newer) jobs are inserted between page reads.
    _seed_preview_jobs(module, monkeypatch, jobs + [_pj(50), _pj(51)])
    seen = list(ids)
    while token:
        page = client.get("/api/training/preview-jobs", params={"page_size": 4, "page_token": token}).json()
        seen.extend(j["job_id"] for j in page["jobs"])
        token = page["page_info"]["next_page_token"]
    assert seen == ["pj-009", "pj-008", "pj-007", "pj-006", "pj-005", "pj-004",
                    "pj-003b", "pj-003", "pj-002", "pj-001", "pj-000"]


def test_preview_jobs_paged_filters_apply_before_paging_and_cap(monkeypatch) -> None:
    module = _load_service_module()
    client = TestClient(module.app)
    jobs = [_pj(n, status="completed" if n % 3 == 0 else "queued") for n in range(12)]
    _seed_preview_jobs(module, monkeypatch, jobs)
    body = client.get("/api/training/preview-jobs",
                      params={"page_size": 2, "session_id": "s-1", "status": "queued,failed"}).json()
    assert body["page_info"]["total"] == 4  # odd n, not multiple of 3: 1,5,7,11
    assert [j["job_id"] for j in body["jobs"]] == ["pj-011", "pj-007"]
    assert client.get("/api/training/preview-jobs", params={"page_size": 201}).status_code == 422
    assert client.get("/api/training/preview-jobs", params={"page_token": "!!"}).status_code == 400


def test_preview_jobs_legacy_callers_unchanged(monkeypatch) -> None:
    module = _load_service_module()
    client = TestClient(module.app)
    _seed_preview_jobs(module, monkeypatch, [_pj(n) for n in (5, 1, 3)])
    legacy = client.get("/api/training/preview-jobs").json()
    assert [j["job_id"] for j in legacy] == ["pj-001", "pj-003", "pj-005"]  # bare list, oldest first
    by_session = client.get("/api/training/preview-jobs", params={"session_id": "s-1"}).json()
    assert isinstance(by_session, list) and len(by_session) == 3
    claimable = client.get("/api/training/preview-jobs", params={"status": "claimable"}).json()
    assert [j["job_id"] for j in claimable] == ["pj-001", "pj-003", "pj-005"]
    assert [j["job_id"] for j in client.get("/api/training/preview-jobs", params={"limit": 2}).json()] == ["pj-001", "pj-003"]
