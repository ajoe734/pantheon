"""Effective Search conditions through the signed JSON boundary, without a query store."""
from dataclasses import replace
import json

import pytest

from services.search.evaluation import replay_rankings
from services.search.evaluation.replay_context import ReplayContextError, build_replay_context, sign_context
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


IDENTITY = ("tenant-a", "analyst", "desk", QUERY)


def _row():
    return {
        "query_log_id": "log", "request_id": "req", "tenant_id": "tenant-a",
        "persona_id": "analyst", "workspace_id": "desk", "query_text": QUERY,
        "recorded_at": "2026-01-04T00:00:00Z",
    }


@pytest.mark.parametrize("as_of,expected", [
    ("2026-01-03T09:00:00+08:00", "2026-01-03T01:00:00Z"),
    ("2026-01-05T00:00:00Z", "2026-01-04T00:00:00Z"),
    (None, "2026-01-04T00:00:00Z"),
])
def test_effective_conditions_survive_json_and_prepare(as_of, expected):
    request, context = _served()
    assert request.filters.event_time_gte == "2026-01-01T00:00:00Z"
    assert request.filters.source_types == ("news", "note")
    assert request.filters.include_test_origin is False
    assert request.keyword_terms == ("營收", "growth")

    context = replace(context, as_of=as_of)
    entry = build_replay_context(request, context, query_log_id="log", signing_key=KEY, query_text=QUERY)
    assert entry["query_log_id"] == "log"
    assert entry["filters"] == request.filters.to_dict()
    assert entry["as_of"] == context.as_of
    assert entry["signature"] == replay_rankings.sign_context(KEY, QUERY, entry)
    assert QUERY not in json.dumps(entry, ensure_ascii=False)
    prepared, refusals = replay_rankings.prepare({IDENTITY: [_row()]}, json.loads(json.dumps({"log": entry})), KEY)
    assert refusals == []
    log_id, restored, replay = prepared[IDENTITY]
    assert log_id == "log"
    # actor_ref is checked for consistency at capture but is not a replay permission.
    assert restored == replace(context, actor_ref=None, as_of=expected)
    for field in ("request_id", "query", "persona_id", "workspace_id", "role_refs", "environment",
                  "purpose", "require_citations", "source_types", "filters", "keyword_terms"):
        assert getattr(replay, field) == getattr(request, field), field
    assert replay.top_k == replay_rankings.METRIC_DEPTH


def test_two_different_access_contexts_for_one_query_refuse_the_group():
    request, context = _served()
    entries = {
        "log": build_replay_context(request, context, query_log_id="log", signing_key=KEY, query_text=QUERY),
        "other": build_replay_context(
            request, replace(context, entitlements=()), query_log_id="other", signing_key=KEY, query_text=QUERY
        ),
    }
    rows = [_row(), {**_row(), "query_log_id": "other"}]
    prepared, refusals = replay_rankings.prepare({IDENTITY: rows}, entries, KEY)
    assert prepared == {}
    assert [r["reason"] for r in refusals] == ["access_context_conflict"]


@pytest.mark.parametrize("change", [
    {"actor_ref": "other"}, {"persona_id": "other"}, {"workspace_id": "other"},
    {"role_refs": ("other",)}, {"environment": "other"},
])
def test_conflicting_request_and_resolved_context_are_not_signed(change):
    request, context = _served()
    with pytest.raises(ReplayContextError, match="access_context_mismatch"):
        build_replay_context(replace(request, **change), context, query_log_id="log", signing_key=KEY)


@pytest.mark.parametrize("change", [
    {"structured_alpha": {}},
    {"retrieval_mode": "structured_alpha", "structured_alpha": {"rule": {}}},
    {"request_id": " "}, {"purpose": ""}, {"require_citations": 1},
    {"filters": {"available_time_lte": "invalid"}},
])
def test_unrepresentable_request_is_not_signed(change):
    request, context = _served()
    with pytest.raises(ReplayContextError, match="access_context_invalid"):
        build_replay_context(replace(request, **change), context, query_log_id="log", signing_key=KEY)


def test_bad_cutoff_missing_identity_wrong_query_or_absent_key_is_not_signed():
    request, context = _served()
    with pytest.raises(ReplayContextError, match="access_context_invalid"):
        build_replay_context(request, replace(context, as_of="yesterday"), query_log_id="log", signing_key=KEY)
    with pytest.raises(ReplayContextError, match="access_context_invalid"):
        build_replay_context(
            replace(request, persona_id=None), replace(context, persona_id=None), query_log_id="log", signing_key=KEY
        )
    for bad_log_id in ("", "   ", " log", "log ", None, 123):
        with pytest.raises(ReplayContextError, match="access_context_invalid"):
            build_replay_context(request, context, query_log_id=bad_log_id, signing_key=KEY)  # type: ignore[arg-type]
    with pytest.raises(ReplayContextError, match="access_context_mismatch"):
        build_replay_context(request, context, query_log_id="log", signing_key=KEY, query_text="another query")
    with pytest.raises(ReplayContextError, match="access_context_untraceable"):
        build_replay_context(request, context, query_log_id="log", signing_key=b"")


@pytest.mark.parametrize("change,reason", [
    ({"filters": {}}, "access_context_untraceable"),
    ({"entitlements": ["more"]}, "access_context_untraceable"),
    ({"keyword_terms": []}, "access_context_untraceable"),
    ({"signature": "修改"}, "access_context_untraceable"),
    ({"as_of": None}, "access_context_untraceable"),
    ({"workspace_id": "other"}, "access_context_mismatch"),
    ({"query_log_id": "other"}, "access_context_mismatch"),
])
def test_modified_entry_stops_entire_batch_before_reads(change, reason):
    request, context = _served()
    first = replace(request, request_id="first", query="first")
    entries = {
        "first": build_replay_context(first, context, query_log_id="first", signing_key=KEY),
        "log": build_replay_context(request, context, query_log_id="log", signing_key=KEY, query_text=QUERY),
    }
    entries["log"].update(change)
    batch = {
        (*IDENTITY[:3], "first"): [{**_row(), "request_id": "first", "query_log_id": "first", "query_text": "first"}],
        IDENTITY: [_row()],
    }
    ranked, refusals = replay_rankings.replay(
        batch, entries, backend=None, repository=None, modes=["dense"], signing_key=KEY,
    )
    assert ranked == {}
    assert [(r["reason"], r["query_log_ids"]) for r in refusals] == [(reason, ["log"])]


@pytest.mark.parametrize("change", [
    {"filters": {"shared_visibility_only": 1}},
    {"filters": {"source_types": "news"}},
    {"filters": {"event_time_lte": "tomorrow"}},
    {"keyword_terms": ["x" * 65]},
])
def test_signed_invalid_conditions_return_a_refusal(change):
    entry = build_replay_context(*_served(), query_log_id="log", signing_key=KEY, query_text=QUERY)
    entry.update(change)
    entry["signature"] = sign_context(KEY, QUERY, entry)
    prepared, refusals = replay_rankings.prepare({IDENTITY: [_row()]}, {"log": entry}, KEY)
    assert prepared == {}
    assert [r["reason"] for r in refusals] == ["access_context_invalid"]


def test_legacy_entry_without_query_log_id_is_refused():
    # Legacy #8942 vector lacking query_log_id must be rejected with no compatibility fallback.
    entry = {
        "request_id": "req", "tenant_id": "tenant-a", "persona_id": "analyst", "workspace_id": "desk",
        "role_refs": ["researcher"], "environment": "paper", "access_scopes": ["public"],
        "license_scopes": ["internal", "open"], "sensitivity_scopes": ["public", "internal"],
        "capital_pool_scopes": [], "entitlements": [], "purpose": "research", "require_citations": True,
        "as_of": None, "filters": {}, "keyword_terms": [],
        "signature": "e0797584d4f6ea6e9ad827ff7b6240cc1378a7ca375bf7d7542b3d5964e10294",
    }
    prepared, refusals = replay_rankings.prepare({IDENTITY: [_row()]}, {"log": entry}, KEY)
    assert prepared == {}
    assert [r["reason"] for r in refusals] == ["access_context_invalid"]


def test_signed_entry_with_query_log_id_and_empty_filters_is_readable():
    entry = {
        "query_log_id": "log",
        "request_id": "req", "tenant_id": "tenant-a", "persona_id": "analyst", "workspace_id": "desk",
        "role_refs": ["researcher"], "environment": "paper", "access_scopes": ["public"],
        "license_scopes": ["internal", "open"], "sensitivity_scopes": ["public", "internal"],
        "capital_pool_scopes": [], "entitlements": [], "purpose": "research", "require_citations": True,
        "as_of": None, "filters": {}, "keyword_terms": [],
    }
    entry["signature"] = sign_context(KEY, QUERY, entry)
    prepared, refusals = replay_rankings.prepare({IDENTITY: [_row()]}, {"log": entry}, KEY)
    assert refusals == []
    assert prepared[IDENTITY][0] == "log"
    assert prepared[IDENTITY][2].query == QUERY.strip()


@pytest.mark.parametrize("missing", ["query_log_id", "request_id", "tenant_id", "persona_id", "workspace_id",
                                     "recorded_at", "query_text"])
def test_incomplete_log_row_cannot_supply_defaults(missing):
    entry = build_replay_context(*_served(), query_log_id="log", signing_key=KEY, query_text=QUERY)
    row = _row()
    del row[missing]
    prepared, refusals = replay_rankings.prepare({IDENTITY: [row]}, {"log": entry}, KEY)
    assert prepared == {}
    assert len(refusals) == 1


def test_batch_cannot_relabel_a_verified_request():
    entry = build_replay_context(*_served(), query_log_id="log", signing_key=KEY, query_text=QUERY)
    other = ("other-tenant", *IDENTITY[1:])
    prepared, refusals = replay_rankings.prepare({other: [_row()]}, {"log": entry}, KEY)
    assert prepared == {}
    assert [r["reason"] for r in refusals] == ["access_context_mismatch"]
