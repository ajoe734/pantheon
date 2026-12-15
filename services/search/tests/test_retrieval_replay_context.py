"""Effective Search conditions through the signed JSON boundary, without a query store."""
from dataclasses import replace
import json

import pytest

from services.search.evaluation import replay_rankings
from services.search.filters import SearchAccessContext, SearchRequest


KEY = b"isolated-replay-test-only"
QUERY = "  營收 growth  "


def _served():
    context = SearchAccessContext(
        tenant_id="tenant-a", persona_id="analyst", workspace_id="desk", actor_ref="caller",
        role_refs=("researcher", "reader"), environment="sandbox",
        access_scopes=("research", "committee"), license_scopes=("internal",),
        sensitivity_scopes=("restricted",), capital_pool_scopes=("pool-a", "pool-b"),
        entitlements=("feed-a",), as_of="2026-01-03T09:00:00+08:00",
    )
    request = SearchRequest(
        request_id="req", query=QUERY, retrieval_mode="hybrid", top_k=23,
        actor_ref=context.actor_ref, persona_id=context.persona_id, workspace_id=context.workspace_id,
        role_refs=context.role_refs, environment=context.environment, purpose="decision_case_file",
        require_citations=False, source_types=[" news ", "note"],
        time_window={"since": "2026-01-01T08:00:00+08:00", "until": "2026-01-02T00:00:00Z"},
        filters={
            "event_time_gte": "2025-01-01T00:00:00Z", "available_time_lte": "2026-01-03T00:00:00Z",
            "asset_class": [" equity "], "strategy_id": " S1 ", "license_scopes": ["internal"],
            "sensitivity": ["restricted"], "capital_pool_scope": ["pool-b"],
            "include_test_origin": True, "shared_visibility_only": True,
        },
        keyword_terms=[" 營收 ", "growth", "營收"],
    )
    return request, context


def test_effective_conditions_survive_json_and_prepare():
    request, context = _served()
    assert request.filters.event_time_gte == "2026-01-01T00:00:00Z"
    assert request.filters.source_types == ("news", "note")
    assert request.filters.include_test_origin is False
    assert request.keyword_terms == ("營收", "growth")

    from services.search.evaluation.replay_context import build_replay_context

    entry = build_replay_context(request, context, signing_key=KEY, query_text=QUERY)
    row = {
        "query_log_id": "log", "request_id": "req", "tenant_id": "tenant-a",
        "persona_id": "analyst", "workspace_id": "desk", "query_text": QUERY,
        "recorded_at": "2026-01-04T00:00:00Z",
    }
    identity = ("tenant-a", "analyst", "desk", QUERY)
    prepared, refusals = replay_rankings.prepare({identity: [row]}, json.loads(json.dumps({"log": entry})), KEY)
    assert refusals == []
    log_id, restored, replay = prepared[identity]
    assert log_id == "log"
    assert restored == replace(context, actor_ref=None)
    assert replay.filters == request.filters
    assert replay.keyword_terms == request.keyword_terms
