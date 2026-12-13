"""Case-file reader grant for collector_public_web research rows (dev, operator decision 2026-12-07).

Claims are minted by the real dev issuer (scripts/issue_dev_paper_principals.py), never hand-built, and the
rows copy the hosted tenant-dev shapes: license_scope collector_public_web, access_scope research and
metadata.entitlement_tags news-research / social-research (+ collector-research) / macro-research / paper-research.
"""
from __future__ import annotations

import base64
import json
import re
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from scripts import issue_dev_paper_principals as issuer
from services.knowledge.evidence import InMemoryEvidenceRepository
from services.search.main import create_app
from services.search.tests.test_e2e_eligibility_before_rank import _seed_doc

SECRET = "dev-case-file-grant-secret-0123456789abcdef"
TENANT = "tenant-dev"
ROWS = (
    ("news-1", "news", ("news-research",)),
    ("social-1", "social", ("social-research",)),
    ("social-2", "social", ("collector-research", "social-research")),
    ("macro-1", "macro", ("macro-research",)),
    ("paper-1", "paper", ("paper-research",)),
)
BODY = {"redistribution_allowed": False, "attribution_required": True, "attribution": "public web collector"}


def _env() -> dict[str, str]:
    return {
        "PANTHEON_ENV": "dev", "PANTHEON_DEV_BFF_TENANT_ID": TENANT,
        "PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED": "true",
        "PANTHEON_DEV_BFF_JWT_SECRET": SECRET, "PANTHEON_DEV_BFF_JWT_ISSUER": "dev-issuer",
        "PANTHEON_DEV_BFF_JWT_AUDIENCE": "dev-aud",
    }


def _claims(token: str) -> dict[str, Any]:
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PANTHEON_SEARCH_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_SEARCH_JWT_SECRET", SECRET)
    monkeypatch.setenv("PANTHEON_SEARCH_JWT_ISSUER", "dev-issuer")
    monkeypatch.setenv("PANTHEON_SEARCH_JWT_AUDIENCE", "dev-aud")
    monkeypatch.setenv("PANTHEON_SEARCH_BACKEND", "jsonl")
    repo = InMemoryEvidenceRepository()
    for ko_id, source_type, tags in ROWS:
        _seed_doc(
            repo, ko_id=ko_id, bundle_id="b-" + ko_id, tenant_id=TENANT, source_type=source_type,
            license_scope="collector_public_web", entitlement_tags=tags, title="2330 momentum " + source_type,
            body="2330 Taiwan equities daily momentum " + source_type, content_ref="https://example.test/" + ko_id,
            ko_metadata=BODY, bundle_metadata=BODY,
        )
    # Hosted legacy E2E row: archived internal_note, test-origin marker only on the evidence item.
    _seed_doc(
        repo, ko_id="e2e-1", bundle_id="b-e2e-1", tenant_id=TENANT, source_type="internal_note",
        license_scope="internal", content_ref="urn:pantheon:l12-e2e:h12-1", title="2330 momentum e2e",
        body="2330 Taiwan equities daily momentum e2e", item_metadata={"e2e_run_token": "tok-1"},
    )
    app = create_app(
        index_store_path=tmp_path / "i.jsonl", evidence_store_path=tmp_path / "e.jsonl",
        materialize_store_path=tmp_path / "m.jsonl", pipeline_store_path=tmp_path / "p.jsonl",
        evidence_repository=repo,
    )
    with TestClient(app) as test_client:
        yield test_client


def _request(claims: dict[str, Any], *, roles=None, licenses=None, entitlements=None) -> dict[str, Any]:
    return {
        "query": "2330 momentum", "purpose": "decision_case_file", "persona_id": "p1",
        "workspace_id": TENANT, "role_refs": roles or claims["roles"],
        "source_types": ["news", "social", "macro", "paper", "internal_note"], "top_k": 20,
        "retrieval_mode": "keyword",
        "access_context": {
            "actor_ref": claims["sub"], "persona_id": "p1", "workspace_id": TENANT, "tenant_id": TENANT,
            "role_refs": roles or claims["roles"], "environment": "paper",
            "access_scopes": claims["access_scopes"],
            "license_scopes": licenses if licenses is not None else claims.get("license_scopes", ["internal", "open"]),
            "entitlements": entitlements if entitlements is not None else claims.get("entitlements", []),
        },
    }


def _post(client, token: str, path: str, body: dict[str, Any]):
    return client.post(path, json=body, headers={"Authorization": "Bearer " + token})


def _issued(**overrides):
    values = issuer.issue_environment(_env())
    return values["PERSONA_SEARCH_SERVICE_TOKEN"], values


def test_issued_claims_are_exact_and_only_on_the_persona_search_principal():
    token, values = _issued()
    claims = _claims(token)
    assert claims["license_scopes"] == ["internal", "open", "collector_public_web"]
    assert claims["entitlements"] == [
        "news-research", "social-research", "macro-research", "paper-research", "collector-research"]
    for variable, value in values.items():
        # RESEARCH_CASE_FILE_SEARCH_READ_TOKEN: operator decision 2026-12-08 extends the same grant to it.
        if variable in {"PERSONA_SEARCH_SERVICE_TOKEN", "PANTHEON_SEARCH_SERVICE_TOKEN",
                        "RESEARCH_CASE_FILE_SEARCH_READ_TOKEN"}:
            continue
        if value.count(".") == 2:
            other = _claims(value)
            assert "license_scopes" not in other and "entitlements" not in other, variable
    # The env copy handed to consultation-svc is the very same principal.
    assert values["PANTHEON_SEARCH_SERVICE_TOKEN"] == token


def test_granted_identity_ranks_every_hosted_row_shape_and_excludes_e2e(client):
    token, _ = _issued()
    claims = _claims(token)
    ranked = _post(client, token, "/api/search/v2/query", _request(claims))
    assert ranked.status_code == 200, ranked.text
    ids = {row["result_id"] for row in ranked.json()["results"]}
    assert ids == {"news-1", "social-1", "social-2", "macro-1", "paper-1"}
    assert "e2e-1" not in ids
    assert ranked.json()["rejected_by_reason"].get("test_origin") == 1


def test_exact_citation_read_of_news_row_succeeds(client):
    token, _ = _issued()
    claims = _claims(token)
    body = {**_request(claims), "knowledge_object_id": "news-1", "evidence_bundle_id": "b-news-1",
            "source_types": ["news"], "shared_visibility_only": True}
    cite = _post(client, token, "/api/search/v2/citations/resolve", body)
    assert cite.status_code == 200, cite.text
    assert cite.json()["eligible"] is True


def _token_with(**claim_overrides) -> str:
    from services.runtime_auth_inbound import encode_jwt_hs256
    claims = _claims(_issued()[0])
    for key, value in claim_overrides.items():
        if value is None:
            claims.pop(key, None)
        else:
            claims[key] = value
    return encode_jwt_hs256(claims, secret=SECRET)


def test_collector_plus_social_row_needs_both_entitlements(client):
    base = _claims(_issued()[0])
    only_social = _token_with(entitlements=["news-research", "social-research"])
    resp = _post(client, only_social, "/api/search/v2/query", _request(_claims(only_social)))
    ids = {row["result_id"] for row in resp.json()["results"]}
    assert "social-2" not in ids and "social-1" in ids and "news-1" in ids
    only_collector = _token_with(entitlements=["collector-research"])
    resp = _post(client, only_collector, "/api/search/v2/query", _request(_claims(only_collector)))
    assert {row["result_id"] for row in resp.json()["results"]} == set()
    assert base["entitlements"][-1] == "collector-research"


def test_same_identity_without_new_claims_gets_zero(client):
    legacy = _token_with(license_scopes=None, entitlements=None)
    claims = _claims(legacy)
    resp = _post(client, legacy, "/api/search/v2/query", _request(claims))
    assert resp.status_code == 200, resp.text
    ids = {row["result_id"] for row in resp.json()["results"]}
    assert ids.isdisjoint({"news-1", "social-1", "social-2", "macro-1", "paper-1"})


def test_legacy_internal_open_callers_unchanged(client):
    legacy = _token_with(license_scopes=["internal", "open"], entitlements=[])
    resp = _post(client, legacy, "/api/search/v2/query", _request(_claims(legacy)))
    assert resp.status_code == 200
    ids = {row["result_id"] for row in resp.json()["results"]}
    assert not ids & {"news-1", "social-1", "social-2", "macro-1", "paper-1"}


def test_external_audience_role_stays_blocked(client):
    # Route: an external-only principal never reaches ranking even with the granted claims.
    ext = _token_with(roles=["external_participant"])
    resp = _post(client, ext, "/api/search/v2/query", _request(_claims(ext)))
    assert resp.status_code == 403
    # Policy: an external audience role riding on a researcher token is rejected per row.
    mixed = _token_with(roles=["researcher", "external_participant"])
    resp = _post(client, mixed, "/api/search/v2/query", _request(_claims(mixed)))
    if resp.status_code == 200:
        assert resp.json()["results"] == []
    else:
        assert resp.status_code == 403


def test_body_cannot_exceed_verified_token(client):
    legacy = _token_with(license_scopes=None, entitlements=None)
    claims = _claims(legacy)
    greedy = _post(client, legacy, "/api/search/v2/query",
                   _request(claims, licenses=["internal", "open", "collector_public_web"]))
    assert greedy.status_code == 403 and "exceed verified token licenses" in greedy.text
    narrow = _token_with(entitlements=["news-research"])
    over = _post(client, narrow, "/api/search/v2/query",
                 _request(_claims(narrow), entitlements=["news-research", "paper-research"]))
    assert over.status_code == 403 and "exceed verified token entitlements" in over.text


def test_issuance_still_refuses_other_environments():
    for key, value in (("PANTHEON_ENV", "staging"), ("PANTHEON_ENV", "prod"),
                       ("PANTHEON_DEV_BFF_TENANT_ID", "tenant-prod")):
        env = {**_env(), key: value}
        with pytest.raises(ValueError):
            issuer.issue_environment(env)


# ---- Research demand case-file reader (operator decision 2026-12-08, RD-CASE-FILE-SEARCH-GRANT-20261208) ----
RD_VARIABLE = "RESEARCH_CASE_FILE_SEARCH_READ_TOKEN"
HOSTED_ROW_IDS = {"news-1", "social-1", "social-2", "macro-1", "paper-1"}


def _rd_token() -> str:
    return _issued()[1][RD_VARIABLE]


def _rd_with(**claim_overrides) -> str:
    from services.runtime_auth_inbound import encode_jwt_hs256
    claims = _claims(_rd_token())
    for key, value in claim_overrides.items():
        if value is None:
            claims.pop(key, None)
        else:
            claims[key] = value
    return encode_jwt_hs256(claims, secret=SECRET)


def test_rd_reader_claims_match_persona_reader_and_role_is_search_only():
    values = _issued()[1]
    rd, persona = _claims(values[RD_VARIABLE]), _claims(values["PERSONA_SEARCH_SERVICE_TOKEN"])
    assert rd["license_scopes"] == ["internal", "open", "collector_public_web"]
    assert rd["entitlements"] == [
        "news-research", "social-research", "macro-research", "paper-research", "collector-research"]
    assert rd["access_scopes"] == persona["access_scopes"]
    assert rd["roles"] == ["case_file_search_reader"] and rd["sub"] != persona["sub"]
    from services.search import main as search_main
    assert "case_file_search_reader" in search_main._SEARCH_READ_ROLES
    assert "case_file_search_reader" not in search_main._SEARCH_ADMIN_ROLES


def test_rd_reader_ranks_hosted_row_shapes_cites_news_and_excludes_e2e(client):
    token = _rd_token()
    claims = _claims(token)
    ranked = _post(client, token, "/api/search/v2/query", _request(claims))
    assert ranked.status_code == 200, ranked.text
    ids = {row["result_id"] for row in ranked.json()["results"]}
    assert ids == HOSTED_ROW_IDS and "e2e-1" not in ids
    assert ranked.json()["rejected_by_reason"].get("test_origin") == 1
    cite = _post(client, token, "/api/search/v2/citations/resolve",
                 {**_request(claims), "knowledge_object_id": "news-1", "evidence_bundle_id": "b-news-1",
                  "source_types": ["news"], "shared_visibility_only": True})
    assert cite.status_code == 200, cite.text
    assert cite.json()["eligible"] is True


def test_rd_reader_collector_plus_social_row_needs_both(client):
    only_social = _rd_with(entitlements=["news-research", "social-research"])
    resp = _post(client, only_social, "/api/search/v2/query", _request(_claims(only_social)))
    ids = {row["result_id"] for row in resp.json()["results"]}
    assert "social-2" not in ids and {"social-1", "news-1"} <= ids


def test_rd_reader_without_new_claims_gets_zero_and_external_role_stays_blocked(client):
    legacy = _rd_with(license_scopes=None, entitlements=None)
    resp = _post(client, legacy, "/api/search/v2/query", _request(_claims(legacy)))
    assert resp.status_code == 200, resp.text
    assert not {row["result_id"] for row in resp.json()["results"]} & HOSTED_ROW_IDS
    ext = _rd_with(roles=["external_participant"])
    assert _post(client, ext, "/api/search/v2/query", _request(_claims(ext))).status_code == 403
    mixed = _rd_with(roles=["case_file_search_reader", "external_participant"])
    resp = _post(client, mixed, "/api/search/v2/query", _request(_claims(mixed)))
    assert resp.status_code in {200, 403}
    if resp.status_code == 200:
        assert resp.json()["results"] == []


def test_rd_reader_is_refused_by_every_search_admin_route():
    import re
    from services.search import main as search_main
    source = Path(search_main.__file__).read_text()
    # Every route guarded by the admin role list must reject the new role; the role is in no admin list.
    assert source.count("required_roles=_SEARCH_ADMIN_ROLES") >= 4
    assert "case_file_search_reader" not in re.findall(r"_SEARCH_ADMIN_ROLES = \(([^)]*)\)", source)[0]


def test_rd_reader_is_refused_by_admin_routes_over_http(client):
    token = _rd_token()
    headers = {"Authorization": "Bearer " + token}
    routes = [("POST", "/api/search/index/refresh", {}),
              ("POST", "/api/search/index/source-completions", {"ingest_run_id": "run-1"}),
              ("POST", "/api/search/index/reload", {}),
              ("POST", "/api/search/index/materialize", {})]
    registered = {(m, getattr(r, "path", "")) for r in client.app.routes for m in (getattr(r, "methods", None) or ())}
    for method, path, body in routes:
        assert (method, path) in registered, (method, path)
        resp = client.request(method, path, json=body, headers=headers)
        assert resp.status_code == 403, (method, path, resp.status_code)


def test_rd_reader_is_refused_by_memory_write_route(monkeypatch):
    from services.memory import main as memory_main
    assert "case_file_search_reader" not in memory_main._MEMORY_WRITE_ROLES
    from services.runtime_auth_inbound import AuthContext  # noqa: F401  (import guards the shared auth module)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", SECRET)
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_ISSUER", "dev-issuer")
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_AUDIENCE", "dev-aud")
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as err:
        memory_main._authenticate_memory_request(
            "Bearer " + _rd_token(), required_roles=memory_main._MEMORY_WRITE_ROLES, require_jwt=True)
    assert err.value.status_code == 403
