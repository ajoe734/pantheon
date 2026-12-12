"""Research demand case file reads Search with its own read-only principal (operator decision 2026-12-08).

The token is minted by the real dev issuer and written to a file the way the hosted container receives it.
Search itself is faked at the HTTP-call seam; the Search-side behaviour is proven in
services/search/tests/test_case_file_collector_grant.py with the same issued claims.
"""
from __future__ import annotations

import base64
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from scripts import issue_dev_paper_principals as issuer
from services.knowledge import case_file as cf
from services.research.alpha_replication.evolution_executor import compose_member_case_file
from services.research.research_demand import ResearchDemandStore

VARIABLE = "RESEARCH_CASE_FILE_SEARCH_READ_TOKEN"
DEFAULT_KEY = "PANTHEON_SEARCH_SERVICE_TOKEN"
T0 = datetime(2026, 12, 8, 14, tzinfo=timezone.utc)
BODY = {"persona_id": "persona-2448c7053e33ea48da47", "mandate": "momentum", "missing_datasets": ["tw-margin"],
        "tried_families": ["momentum"], "short_measure": "gross_utilisation", "pool_version": 2}
# Real hosted row shape: a collector_public_web news excerpt (no test origin).
HOSTED_NEWS = {"retrieval_mode": "hybrid", "results": [{
    "result_id": "news-1", "relevance_score": .8, "citations": ["src-news-1"], "evidence_bundle_id": "b-news-1",
    "matched_items": [{"object_id": "news-1", "excerpt": "2330 Taiwan equities daily momentum news"}]}]}


def _claims(token: str) -> dict:
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


@pytest.fixture()
def search_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    values = issuer.issue_environment({
        "PANTHEON_ENV": "dev", "PANTHEON_DEV_BFF_TENANT_ID": "tenant-dev",
        "PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED": "true",
        "PANTHEON_DEV_BFF_JWT_SECRET": "dev-rd-case-file-secret-0123456789abcdef",
        "PANTHEON_DEV_BFF_JWT_ISSUER": "dev-issuer", "PANTHEON_DEV_BFF_JWT_AUDIENCE": "dev-aud"})
    path = tmp_path / VARIABLE
    path.write_text(values[VARIABLE])
    path.chmod(0o600)  # the hosted principal files are private (0600)
    for key in ("PANTHEON_REGISTRY_API_URL", "PANTHEON_RESEARCH_API_URL", "PANTHEON_PERSONA_API_URL",
                "PANTHEON_TELEMETRY_API_URL", "PANTHEON_MEMORY_API_URL", DEFAULT_KEY, DEFAULT_KEY + "_FILE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PANTHEON_SEARCH_API_URL", "http://search-svc:8098")
    monkeypatch.setenv(VARIABLE + "_FILE", str(path))
    monkeypatch.setenv("RESEARCH_CASE_FILE_ACTOR_ID", issuer.CASE_FILE_MEMORY_SUBJECT)
    monkeypatch.setenv("RESEARCH_CASE_FILE_ACTOR_ROLES", issuer.CASE_FILE_ACTOR_ROLES)
    calls: list[dict] = []

    def fake_http_json(endpoint, path, *, tenant_id, method="GET", body=None, params=None, timeout=15.0):
        if path.endswith("/instruments"):
            # A demand has no strategy artifacts: the underlying comes from the persona record (hosted shape).
            return {"persona_id": BODY["persona_id"], "instruments": ["2330.TWSE"]}
        if path != "/api/search/v2/query":
            raise cf.OwnerUnavailable("owner_unconfigured")
        calls.append({"token": endpoint.token if endpoint else None, "body": body})
        return HOSTED_NEWS

    monkeypatch.setattr(cf, "http_json", fake_http_json)
    return calls, values[VARIABLE]


def test_demand_case_file_presents_the_new_reader_and_cites_a_search_excerpt(tmp_path, search_calls):
    calls, issued = search_calls
    demand = ResearchDemandStore(tmp_path / "d.json", now=lambda: T0).open("tenant-dev", BODY)
    assert len(calls) == 1 and calls[0]["token"] == issued
    claims = _claims(calls[0]["token"])
    assert claims["roles"] == ["case_file_search_reader"]
    body = calls[0]["body"]
    assert body["request_id"] == "case-file-" + demand["demand_id"] and body["purpose"] == "decision_case_file"
    assert body["actor_ref"] == issuer.CASE_FILE_SEARCH_SUBJECT and body["role_refs"] == ["case_file_search_reader"]
    access = body["access_context"]
    assert access["license_scopes"] == ["internal", "open", "collector_public_web"]
    assert access["entitlements"] == ["news-research", "social-research", "macro-research", "paper-research",
                                      "collector-research"]
    items = demand["case_file"]["groups"]["evidence"]["items"]
    assert [i["kind"] for i in items] == ["search_excerpt"] and items[0]["source_id"] == "news-1"
    assert "evidence:search_excerpt:news-1" in demand["retrieval_influence"]["metadata"]["cited_item_ids"]


def test_without_the_file_the_demand_keeps_the_default_credential_path(tmp_path, search_calls, monkeypatch):
    calls, _ = search_calls
    monkeypatch.delenv(VARIABLE + "_FILE")
    monkeypatch.setenv(DEFAULT_KEY, "default-search-credential")
    ResearchDemandStore(tmp_path / "d.json", now=lambda: T0).open("tenant-dev", BODY)
    assert calls[0]["token"] == "default-search-credential"


def test_evolution_executor_case_file_still_sends_no_search_credential(search_calls):
    calls, _ = search_calls
    parent = {"strategy_id": "momentum", "parameters": {"symbols": ["2330"], "instrument_class": "equity"}}
    try:
        compose_member_case_file(parent, params={"pool_member": {"persona_id": "persona-1"}},
                                 tenant_id="tenant-dev", decision_id="dec-1", parent_registry_ref="reg-1")
    except Exception:  # other owners are unconfigured here; only the Search call matters
        pass
    assert calls, "the executor composition must still reach Search"
    assert all(call["token"] in ("", None) for call in calls)
    assert all(call["body"]["access_context"]["license_scopes"] == ["internal", "open"] for call in calls)
    assert all(call["body"]["access_context"]["entitlements"] == [] for call in calls)
