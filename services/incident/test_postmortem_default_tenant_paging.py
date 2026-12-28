"""Read-only visibility of unstamped postmortems in both paging backends."""
from unittest.mock import Mock, call, patch

import pytest

from services.foundation.postgres_json_store import PostgresJsonOwnerStore
from services.incident.incident import IncidentConcurrencyError, IncidentStore, Postmortem
from services.incident.pg_store import PostgresIncidentStore

DEFAULT = "configured-tenant"
OPT_IN = dict(tenant_id=DEFAULT, legacy_default_tenant_id=DEFAULT)


def _record(key, tenant, day, *, infra=False):
    return Postmortem(
        postmortem_id=key, incident_id=f"inc-{key}", tenant_id=tenant,
        title=key, status="draft", created_at=f"2026-12-{day:02}T00:00:00Z",
        binding_id="infra-subject-api" if infra else "binding",
        deployment_plan_id="infra-plan-api" if infra else "plan",
        persona_capital_binding_id="infra-authority-api" if infra else "authority",
        artifact_id="infra-component-api" if infra else "model",
        deployment_stage="paper", capital_pool_id="pool", artifact_version="1",
        runtime_id="runtime", trace_id="trace", root_cause="test",
    )


def _records():
    return [
        _record("own", DEFAULT, 1),
        _record("legacy", None, 2),
        _record("foreign", "other", 3),
        _record("blank", "", 4),
        _record("own-hidden", DEFAULT, 5, infra=True),
        _record("legacy-hidden", None, 6, infra=True),
        _record("foreign-hidden", "other", 7, infra=True),
    ]


def _postgres(records):
    payloads = {pm.postmortem_id: pm.to_dict() for pm in records}
    incidents = Mock(spec=PostgresJsonOwnerStore)
    incidents.select_where.return_value = []
    owner = Mock(spec=PostgresJsonOwnerStore)
    owner.list_all_selected.return_value = [
        tuple(row.get(field) for field in PostgresIncidentStore._PM_INDEX_FIELDS)
        for row in payloads.values()
    ]
    owner.select_where.return_value = list(payloads.values())
    owner.get.side_effect = payloads.get
    with patch("services.incident.pg_store.PostgresJsonOwnerStore", side_effect=[incidents, owner]):
        return PostgresIncidentStore("unused")


@pytest.fixture(params=["memory", "postgres"])
def store(request):
    if request.param == "postgres":
        return _postgres(_records())
    memory = IncidentStore()
    memory._postmortems = {pm.postmortem_id: pm for pm in _records()}
    return memory


def _page(store, **kwargs):
    rows, total, hidden = store.list_postmortem_page(**kwargs)
    return [pm.postmortem_id for pm in rows], total, hidden


def test_strict_and_unscoped_defaults_are_preserved(store):
    assert _page(store, tenant_id=DEFAULT) == (["own"], 1, 1)
    assert _page(store) == (["blank", "foreign", "legacy", "own"], 4, 3)


def test_default_tenant_counts_before_slicing(store):
    assert _page(store, **OPT_IN, limit=1) == (["legacy"], 2, 2)
    assert _page(store, **OPT_IN, offset=1, limit=1) == (["own"], 2, 2)
    assert _page(store, **OPT_IN, offset=2, limit=1) == ([], 2, 2)
    assert _page(store, **OPT_IN, hide_infrastructure=False) == (
        ["legacy-hidden", "own-hidden", "legacy", "own"], 4, 0,
    )


def test_only_the_configured_tenant_can_include_unstamped_rows(store):
    assert _page(store, tenant_id="other", legacy_default_tenant_id=DEFAULT) == (["foreign"], 1, 1)
    assert _page(store, **OPT_IN, incident_id="inc-foreign") == ([], 0, 0)
    assert _page(store, legacy_default_tenant_id=DEFAULT) == ([], 0, 0)
    assert _page(store, tenant_id=" ", legacy_default_tenant_id=" ") == ([], 0, 0)


def test_search_only_matches_visible_tenant_rows(store):
    def matches(row):
        assert row.get("tenant_id") in (None, DEFAULT)
        return "legacy" in row["title"]

    assert _page(store, **OPT_IN, matcher=matches, q_sql_needle="legacy") == (["legacy"], 1, 1)
    if isinstance(store, PostgresIncidentStore):
        store._postmortem_records.select_where.assert_called_once_with(
            "payload::text ILIKE %s", ("%legacy%",)
        )


def test_opt_in_does_not_stamp_or_authorize_a_default_tenant_write_snapshot(store):
    rows, _, _ = store.list_postmortem_page(**OPT_IN, limit=1)
    legacy = rows[0]
    assert legacy.tenant_id is None
    assert store.require_postmortem("legacy").tenant_id is None
    with pytest.raises(IncidentConcurrencyError):
        store.update_postmortem_status(
            "legacy", "review", expected_snapshot={**legacy.to_dict(), "tenant_id": DEFAULT},
        )
    assert store.require_postmortem("legacy") == legacy
    assert _page(store, tenant_id=DEFAULT) == (["own"], 1, 1)


def test_postgres_fetches_only_the_requested_page_above_history_cap():
    count = PostgresIncidentStore.HISTORY_READ_ROW_CAP + 5
    store = _postgres(_record(f"pm-{i:04}", None, 1) for i in range(count))
    owner = store._postmortem_records
    assert _page(store, **OPT_IN, offset=count - 2, limit=2) == (["pm-0001", "pm-0000"], count, 0)
    owner.list_all_selected.assert_called_once_with(store._PM_INDEX_COLUMNS)
    assert "payload ->> 'tenant_id'" in store._PM_INDEX_COLUMNS
    owner.select_where.assert_not_called()
    owner.list_all.assert_not_called()
    assert owner.get.call_args_list == [call("pm-0001"), call("pm-0000")]


def test_postgres_rechecks_ownership_when_loading_the_page():
    store = _postgres([_record("legacy", None, 1)])
    store._postmortem_records.get.side_effect = lambda key: _record(key, "other", 1).to_dict()
    rows, _, _ = store.list_postmortem_page(**OPT_IN, limit=1)
    assert rows == []
