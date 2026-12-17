"""Production wiring of the card admission path: environment -> four collaborators, fail closed."""
from __future__ import annotations

import io
import json
import sys
import types
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from services.research.alpha_replication import card_production_wiring as wiring
from services.research.alpha_replication.admission import ReplicationAdmissionStore
from services.research.alpha_replication.card_production_wiring import (
    OwnerCallError,
    build_card_wiring,
    build_dataset_resolver,
    build_demands_provider,
    build_matcher,
    missing_configuration,
)


def _env(tmp_path: Path) -> dict[str, str]:
    env = {
        "PANTHEON_REGISTRY_URL": "http://registry.test", "PANTHEON_GOVERNANCE_URL": "http://gov.test",
        "RESEARCH_API_URL": "http://research.test", "PERSONA_API_URL": "http://persona.test",
        "RESEARCH_GOVERNANCE_PROPOSER_ID": "research-proposer", "RESEARCH_GOVERNANCE_GATE_ID": "paper-gate",
    }
    for name in wiring.REQUIRED_CREDENTIALS:
        path = tmp_path / name
        path.write_text("tok-" + name)
        path.chmod(0o600)
        env[name + "_FILE"] = str(path)
    # The governed market store: only its manifest directory matters at wiring time; no persona authority file.
    (tmp_path / "market_data_store" / "daily_bars" / "_manifest").mkdir(parents=True, exist_ok=True)
    env["GOVERNED_MARKET_STORE_ROOT"] = str(tmp_path / "market_data_store")
    return env


def _build(tmp_path, env):
    return build_card_wiring(data_dir=tmp_path / "data", admission_store=ReplicationAdmissionStore(tmp_path / "data"),
                             env=env)


def test_complete_environment_builds_all_four_collaborators(tmp_path):
    result = _build(tmp_path, _env(tmp_path))
    assert result.enabled and result.reason is None
    assert result.registrar.proposer_id == "research-proposer" and result.registrar.gate_id == "paper-gate"
    assert result.registrar.governance_url == "http://gov.test" and result.registrar.registry_url == "http://registry.test"
    assert callable(result.matcher) and callable(result.demands_provider) and callable(result.dataset_resolver)


@pytest.mark.parametrize("name", list(wiring.REQUIRED_ADDRESSES + wiring.REQUIRED_IDENTITIES
                                      + wiring.REQUIRED_CREDENTIALS))
def test_any_missing_name_disables_the_path_with_a_readable_reason(tmp_path, name):
    env = _env(tmp_path)
    for key in [k for k in env if k == name or k == name + "_FILE"]:
        del env[key]
    result = _build(tmp_path, env)
    assert not result.enabled
    assert result.reason.startswith("card_path_disabled:unconfigured:") and name in result.reason
    assert (result.registrar, result.matcher, result.demands_provider, result.dataset_resolver) == (None,) * 4


def test_unreadable_credential_and_missing_store_are_named(tmp_path):
    env = _env(tmp_path)
    Path(env["RESEARCH_GOVERNANCE_GATE_TOKEN_FILE"]).chmod(0o644)  # unsafe mode is never read
    env["GOVERNED_MARKET_STORE_ROOT"] = str(tmp_path / "absent")
    missing = missing_configuration(env)
    assert "RESEARCH_GOVERNANCE_GATE_TOKEN" in missing and "GOVERNED_MARKET_STORE_ROOT(daily bars store not found)" in missing


def test_wiring_needs_no_persona_authority_file(tmp_path):
    env = _env(tmp_path)
    for name in ("RESEARCH_RETRAIN_CANONICAL_DATASET_PATH", "RESEARCH_RETRAIN_THRESHOLD_POLICY_PATH"):
        assert name not in env
    assert _build(tmp_path, env).enabled


def test_one_identity_for_proposer_and_gate_is_refused(tmp_path):
    env = _env(tmp_path)
    env["RESEARCH_GOVERNANCE_GATE_ID"] = env["RESEARCH_GOVERNANCE_PROPOSER_ID"]
    assert _build(tmp_path, env).reason == "card_path_disabled:proposer_and_gate_principals_must_differ"


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _urlopen(monkeypatch, handler):
    seen = []

    def fake(request, timeout=None):
        seen.append(request)
        return handler(request)

    monkeypatch.setattr(wiring.urllib.request, "urlopen", fake)
    return seen


def test_demands_provider_reads_open_demands_with_the_reader_credential(tmp_path, monkeypatch):
    env = _env(tmp_path)
    seen = _urlopen(monkeypatch, lambda r: _Response(json.dumps({"demands": [
        {"demand_id": "d1", "status": "open"}, {"demand_id": "d2", "status": "satisfied"}]}).encode()))
    rows = build_demands_provider(env)("tenant-dev")
    assert [r["demand_id"] for r in rows] == ["d1"]
    request = seen[0]
    assert request.full_url == "http://research.test/api/research/persona-demands?status=open"
    assert request.get_header("Authorization") == "Bearer tok-ALPHA_REPLICATION_RESEARCH_SERVICE_TOKEN"
    assert request.get_header("X-tenant-id") == "tenant-dev"


def test_owner_errors_are_readable_and_never_fall_back(tmp_path, monkeypatch):
    env = _env(tmp_path)

    def deny(request):
        raise urllib.error.HTTPError(request.full_url, 403, "no", {}, io.BytesIO(b'{"detail":"role missing"}'))

    _urlopen(monkeypatch, deny)
    with pytest.raises(OwnerCallError, match="read_open_demands: research returned HTTP 403: role missing") as info:
        build_demands_provider(env)("tenant-dev")
    assert info.value.status == 403
    del env["ALPHA_REPLICATION_RESEARCH_SERVICE_TOKEN_FILE"]
    with pytest.raises(OwnerCallError, match="credential is not configured"):
        build_demands_provider(env)("tenant-dev")


def test_not_found_carries_the_status_the_registrar_reads(tmp_path, monkeypatch):
    env = _env(tmp_path)

    def gone(request):
        raise urllib.error.HTTPError(request.full_url, 404, "nf", {}, io.BytesIO(b"{}"))

    _urlopen(monkeypatch, gone)
    registrar = build_card_wiring(data_dir=tmp_path / "d", admission_store=ReplicationAdmissionStore(tmp_path / "d"),
                                  env=env).registrar
    assert registrar._read_optional(step="s", service="governance", url="http://gov.test/x", tenant_id="t",
                                    token_variable="RESEARCH_GOVERNANCE_PROPOSER_TOKEN") is None


def _matcher_world(monkeypatch, persona, discover, *, snapshot=None):
    """Persona owner reads by step: the persona record, then its capability snapshot (404 when it has none)."""
    reads = []

    def owner_request(**kw):
        reads.append(kw["step"])
        if kw["step"] == "read_capability_snapshot":
            if snapshot is None:
                raise OwnerCallError("read_capability_snapshot: persona returned HTTP 404", status=404)
            return snapshot
        return persona

    monkeypatch.setattr(wiring, "_owner_request", owner_request)
    if discover is not None:
        monkeypatch.setattr(wiring, "_discovery_module", lambda: types.SimpleNamespace(discover_for_demand=discover))
    return reads


def _catalog(*policies):
    """The route policy owner catalog the persona daily cycle reads, holding ``policies``."""
    from services.control_plane.bff.ports.operations_consultation import DomainWorkflowCatalogPort

    return lambda: DomainWorkflowCatalogPort(datasets={"route_policies": list(policies)})


ENTRY = {"registry_id": "reg-1", "strategy_id": "s1", "artifact_state": "candidate",
         "metadata": {"strategy_spec": {"strategy_id": "s1", "metadata": {"card_wiring": {"status": "gate_ready"}}}}}
DEMAND = {"demand_id": "d1", "persona_id": "p1", "tenant_id": "tenant-dev"}
# The stored shape of the three trading personas (persona owner record): the route policy is referenced by id,
# never carried inline, and no capability snapshot is inline.
TRADING_PERSONA = {
    "persona_id": "p1", "tenant_id": "tenant-dev", "name": "Momentum", "mandate": "TW equity momentum",
    "strategy_family": "momentum", "lifecycle_state": "paper_running", "status": "active",
    "route_policy_id": "rp-trading-momentum", "consult_policy_id": "control-plane.default",
    "tool_profile_id": "persona-default", "capability_snapshot_id": None,
    "metadata": {"preferred_markets": ["TWSE listed"], "asset_classes": ["equity"], "holding_period": "1m"},
}


def test_matcher_runs_the_existing_scorer_on_the_one_spec(tmp_path, monkeypatch):
    calls = []

    def discover(persona, demand, **kw):
        calls.append((persona, demand, kw))
        return {"matches": [{"matched_object_id": "x"}]}

    _matcher_world(monkeypatch, {"persona_id": "p1", "capability_snapshot": {"k": 1}}, discover)
    assert build_matcher(_env(tmp_path), catalog_factory=_catalog())(ENTRY, DEMAND) is True
    persona, demand, kw = calls[0]
    # no policy referenced: scored with the daily cycle's empty constraint ({}), the inline snapshot wins
    assert demand == {**DEMAND, "missing_datasets": []} and kw["capability_snapshot"] == {"k": 1} and kw["route_policy"] == {}
    spec = kw["strategy_specs"][0]
    assert spec["strategy_spec_registry_id"] == "reg-1" and spec["lifecycle_state"] == "candidate"
    _matcher_world(monkeypatch, {"persona_id": "p1"}, lambda *a, **k: {"matches": []})
    assert build_matcher(_env(tmp_path), catalog_factory=_catalog())(ENTRY, DEMAND) is False


@pytest.mark.parametrize("required,fits", [([], True), (["tw_monthly_revenue"], False)])
def test_matcher_keeps_data_needs_out_of_the_candidate_filter(tmp_path, monkeypatch, required, fits):
    """Real scorer: a research-only data need excludes nothing; a required dataset gap still filters."""
    from services.persona.test_persona_demand_discovery import _registry_view

    entry = _registry_view("s1", "reg-1", "momentum", deps=("ohlcv",))["entry"]
    persona = {**TRADING_PERSONA, "route_policy_id": None, "lifecycle_state": "active",
               "required_data_sources": required}
    _matcher_world(monkeypatch, persona, None)
    match = build_matcher(_env(tmp_path), catalog_factory=_catalog())
    missing = required + ["tw_tdcc_holders"]
    demand = {**DEMAND, "missing_datasets": missing, "evidence_ref": "ooda://p#data_need=tw_tdcc_holders"}
    assert match(entry, {**DEMAND, "missing_datasets": required}) is fits
    assert match(entry, demand) is fits
    assert demand["missing_datasets"] == missing  # the research demand itself is untouched


def test_matcher_keeps_the_required_gap_an_older_demand_was_opened_with(tmp_path, monkeypatch):
    """The persona's requirement was later cleared; the open demand still lacks that dataset and still filters."""
    from services.persona.test_persona_demand_discovery import _registry_view

    entry = _registry_view("s1", "reg-1", "momentum", deps=("ohlcv",))["entry"]
    persona = {**TRADING_PERSONA, "route_policy_id": None, "lifecycle_state": "active", "required_data_sources": []}
    _matcher_world(monkeypatch, persona, None)
    match = build_matcher(_env(tmp_path), catalog_factory=_catalog())
    assert match(entry, {**DEMAND, "missing_datasets": ["tw_monthly_revenue"]}) is False
    # only what the compiler recorded as its own addition is dropped
    assert match(entry, {**DEMAND, "missing_datasets": ["tw_monthly_revenue", "x"],
                         "evidence_ref": "ooda://p#data_need=x"}) is False


def test_matcher_resolves_a_referenced_route_policy_and_snapshot_from_their_owners(tmp_path, monkeypatch):
    """Acceptance 2: the trading persona's referenced policy is selected from the owner catalog by its own id
    (a stale persona-scoped row is ignored) and its snapshot is read from the persona owner."""
    calls = []
    reads = _matcher_world(monkeypatch, TRADING_PERSONA, lambda p, d, **kw: calls.append(kw) or {"matches": [1]},
                           snapshot={"snapshot_id": "cap-1", "persona_id": "p1", "effective_tools": ["read"]})
    policy = {"policy_id": "rp-trading-momentum", "blocked_backends": ["qlib"]}
    stale = {"policy_id": "rp-old", "persona_id": "p1"}
    assert build_matcher(_env(tmp_path), catalog_factory=_catalog(stale, policy))(ENTRY, DEMAND) is True
    assert calls[0]["route_policy"] == policy
    assert calls[0]["capability_snapshot"]["snapshot_id"] == "cap-1"
    assert reads == ["read_persona", "read_capability_snapshot"]


def test_matcher_never_scores_a_referenced_policy_without_its_constraints(tmp_path, monkeypatch):
    scored = []
    discover = lambda *a, **k: scored.append(1) or {"matches": [1]}  # noqa: E731
    # Production default: the owner catalog holds no route policy, so a referenced one is unavailable.
    _matcher_world(monkeypatch, TRADING_PERSONA, discover)
    with pytest.raises(OwnerCallError, match="route_policy_unavailable:rp-trading-momentum"):
        build_matcher(_env(tmp_path))(ENTRY, DEMAND)
    with pytest.raises(OwnerCallError, match="route_policy_unavailable:rp-trading-momentum"):
        build_matcher(_env(tmp_path), catalog_factory=_catalog({"policy_id": "rp-other"}))(ENTRY, DEMAND)
    # An unreadable catalog is never an empty one.
    def broken():
        raise ConnectionError("catalog down")
    with pytest.raises(OwnerCallError, match="read_route_policies: route policy owner unavailable"):
        build_matcher(_env(tmp_path), catalog_factory=broken)(ENTRY, DEMAND)
    # A referenced capability snapshot the persona owner does not return fails closed too.
    _matcher_world(monkeypatch, {**TRADING_PERSONA, "capability_snapshot_id": "cap-9"}, discover)
    policy = {"policy_id": "rp-trading-momentum"}
    with pytest.raises(OwnerCallError, match="capability_snapshot_unavailable:cap-9"):
        build_matcher(_env(tmp_path), catalog_factory=_catalog(policy))(ENTRY, DEMAND)
    assert scored == []


class _DailyCycleSurface:
    """The owner read surface of the persona daily cycle (BFF read owner), holding the same owner facts."""

    def __init__(self, policies, snapshot):
        self.policies, self.snapshot = list(policies), snapshot

    def list_route_policies(self):
        return list(self.policies)

    def get_capability_snapshot_for_persona(self, persona_id):
        return self.snapshot


def _outcome(call):
    try:
        return call()
    except Exception as exc:  # noqa: BLE001 - compare the fail-closed reason
        return ("raised", str(exc).split(": ")[-1])


@pytest.mark.parametrize("persona_extra, policies, snapshot", [
    ({}, [{"policy_id": "rp-old", "persona_id": "p1"}, {"policy_id": "rp-trading-momentum", "blocked_backends": ["qlib"]}],
     {"snapshot_id": "cap-1", "persona_id": "p1"}),
    ({}, [{"id": "rp-trading-momentum", "k": 1}], None),
    ({}, [], None),  # production today: the catalog holds no policy
    ({}, [{"policy_id": "rp-other"}], None),
    ({"capability_snapshot_id": "cap-9"}, [{"policy_id": "rp-trading-momentum"}], None),
    ({"route_policy": {"policy_id": "inline"}, "capability_snapshot": {"inline": True}}, [], None),
])
def test_matcher_resolves_exactly_as_the_persona_daily_cycle(tmp_path, monkeypatch, persona_extra, policies, snapshot):
    """Acceptance 2 parity: the real persona lifespan's daily discovery loader (services/control-plane/persona/
    main.py ``_route_policy`` / ``_capability_snapshot``) and the card matcher resolve the same owner facts to the
    same constraints, or fail closed with the same reason."""
    from services.control_plane.bff.ports.operations_consultation import DomainWorkflowCatalogPort
    from services.persona.test_persona_demand_discovery import _boot_lifespan

    persona = {**TRADING_PERSONA, **persona_extra}
    ports = _boot_lifespan(monkeypatch, tmp_path, _DailyCycleSurface(policies, snapshot))
    daily = _outcome(lambda: ports.discovery_loader(persona))
    if isinstance(daily, dict):
        daily = (daily["route_policy"], daily["capability_snapshot"])

    seen = []
    _matcher_world(monkeypatch, persona, lambda p, d, **kw: seen.append(kw) or {"matches": []}, snapshot=snapshot)
    catalog = lambda: DomainWorkflowCatalogPort(datasets={"route_policies": policies})  # noqa: E731
    card = _outcome(lambda: build_matcher(_env(tmp_path), catalog_factory=catalog)(ENTRY, DEMAND))
    if card is False:
        card = (seen[0]["route_policy"], seen[0]["capability_snapshot"])
    assert card == daily


def test_matcher_fails_closed_without_the_persona(tmp_path, monkeypatch):
    _matcher_world(monkeypatch, {"persona_id": "other"}, lambda *a, **k: {"matches": [1]})
    with pytest.raises(OwnerCallError, match="no exact record"):
        build_matcher(_env(tmp_path), catalog_factory=_catalog())(ENTRY, DEMAND)


def test_production_route_policy_catalog_is_the_daily_cycle_catalog():
    from services.control_plane.bff.ports.operations_consultation import DomainWorkflowCatalogPort

    catalog = wiring.route_policy_catalog()
    assert isinstance(catalog, DomainWorkflowCatalogPort)
    assert catalog.dataset_source("route_policies") == "missing" and catalog.list_route_policies() == []


def test_dataset_resolver_serves_the_governed_market_and_fails_closed(tmp_path):
    from datetime import datetime, timezone
    from services.research import governed_market_dataset as gmd
    from services.research.tests.test_governed_market_dataset import NOW, build_store

    build_store(tmp_path / "market_data_store", days=70)  # default policy: 60 bars minimum
    env = _env(tmp_path)
    resolve = build_dataset_resolver(env, now=lambda: NOW)
    resolved = resolve({"dataset_id": wiring.GOVERNED_MARKET_DATASET_ID, "symbols": ["2330.TW"]})
    assert resolved["dataset_id"] == wiring.GOVERNED_MARKET_DATASET_ID and resolved["records"]
    assert resolved["snapshot_id"].startswith("gmd-") and "candidate_pool_market" not in resolved  # symbol binding
    assert resolved["source_dataset_refs"] == ["daily_bars:" + resolved["snapshot_id"]]
    # a pinned snapshot id is reproduced and keeps its own id
    pinned = resolve({"dataset_id": resolved["snapshot_id"], "symbols": ["2330.TW"]})
    assert pinned["dataset_id"] == resolved["snapshot_id"]
    # not a governed market id, a symbol outside the boundary, a stale store: each raises a readable reason
    with pytest.raises(gmd.GovernedMarketDatasetError, match="dataset_id_not_governed_market"):
        resolve({"dataset_id": "persona-candidate-ds", "symbols": ["2330.TW"]})
    with pytest.raises(gmd.GovernedMarketDatasetError, match="symbols_not_in_store"):
        resolve({"dataset_id": wiring.GOVERNED_MARKET_DATASET_ID, "symbols": ["0000"]})
    late = build_dataset_resolver(env, now=lambda: datetime(2026, 12, 25, tzinfo=timezone.utc))
    with pytest.raises(gmd.GovernedMarketDatasetError, match="daily_bars_store_stale"):
        late({"dataset_id": wiring.GOVERNED_MARKET_DATASET_ID, "symbols": ["2330.TW"]})


def test_whole_market_binding_gets_the_unattested_pool_market_of_the_same_bars(tmp_path):
    """HYPOTHESIS-CARD-GOVERNED-BINDING-20261125: a card bound to the whole governed boundary gets the screen's
    ``candidate_pool_market`` from the same stored bars, without a survivorship attestation (the gate refuses it
    as ``survivorship_limited`` until the source owner attests coverage)."""
    from services.research.tests.test_governed_market_dataset import NOW, build_store

    build_store(tmp_path / "market_data_store", days=70)
    resolve = build_dataset_resolver(_env(tmp_path), now=lambda: NOW)
    plain = resolve({"dataset_id": wiring.GOVERNED_MARKET_DATASET_ID, "symbols": ["2330.TW", "2317.TW"]})
    pinned = plain["snapshot_id"]
    # exactly what conversion writes for a card bound by the distillation controller (no scope key)
    bound = resolve({"dataset_id": pinned, "symbols": ["2317.TW", "2330.TW"],
                     "binding": "governed_reference", "source_dataset_refs": [f"daily_bars:{pinned}"]})
    market = bound["candidate_pool_market"]
    assert bound["dataset_id"] == pinned and sorted(market["symbols"]) == ["2317.TW", "2330.TW"]
    assert market["scope"] == "all_governed_tw" and market["source_refs"] == [f"daily_bars:{pinned}"]
    assert market["includes_delisted"] is False and market["includes_suspended"] is False
    # a legacy symbol binding by logical id keeps the old shape (no pool market added)
    legacy = resolve({"dataset_id": wiring.GOVERNED_MARKET_DATASET_ID, "symbols": ["2330.TW"],
                      "binding": "governed_reference"})
    assert "candidate_pool_market" not in legacy


@pytest.mark.parametrize('flag', [True, False])
def test_card_uses_shared_owner_read_for_exact_sessions_and_configured_root(tmp_path, monkeypatch, flag):
    from services.research import template_demand_search as consumer
    from services.research.tests.test_governed_market_dataset import NOW, build_store
    from services.research.tests.test_template_demand_search import _owner_window

    build_store(tmp_path / 'market_data_store', days=70)
    env = _env(tmp_path)
    # A process default must never override the card wiring's explicit source root.
    monkeypatch.setenv('GOVERNED_MARKET_STORE_ROOT', str(tmp_path / 'wrong-store'))
    calls = []
    def attest(root, sessions, *, symbols=None):
        calls.append((root, list(sessions), symbols))
        return _owner_window(sessions, flag=flag)
    monkeypatch.setattr(consumer, 'attest_daily_bars_window', attest)
    resolve = build_dataset_resolver(env, now=lambda: NOW)
    plain = resolve({'dataset_id': wiring.GOVERNED_MARKET_DATASET_ID, 'symbols': ['2330.TW', '2317.TW']})
    bound = resolve({'dataset_id': plain['snapshot_id'], 'symbols': ['2330.TW', '2317.TW'],
                     'binding': 'governed_reference',
                     'source_dataset_refs': [f"daily_bars:{plain['snapshot_id']}"]})
    market = bound['candidate_pool_market']
    # Only this dataset's symbols: an unprojected call materialises every non-traded code of the whole market.
    assert calls == [(Path(env['GOVERNED_MARKET_STORE_ROOT']), market['trading_sessions'], sorted(market['symbols']))]
    assert market['includes_delisted'] is market['includes_suspended'] is flag
    assert market['survivorship_attestation'] == _owner_window(calls[0][1], flag=flag)


def test_gate_resolver_reads_non_traded_status_only_for_its_dataset_symbols(tmp_path, monkeypatch):
    """RC3-ALPHA-REPLICATION-TICK-MEMORY-20261212: the card gate's own read, the one every readiness check and
    evaluation makes, never asks the source owner for the whole market's non-traded codes."""
    from services.research import governed_market_dataset as gmd
    from services.research import template_demand_search as consumer
    from services.research.tests.test_template_demand_search import _owner_window, _settled_market

    days = _settled_market(tmp_path / 'market_data_store', '2026-12-09')
    calls = []

    def attest(root, sessions, *, symbols=None):
        calls.append(symbols)
        return _owner_window(list(sessions), flag=True)

    monkeypatch.setattr(consumer, 'attest_daily_bars_window', attest)
    as_of = datetime.fromisoformat(days[-1] + 'T06:00:00+00:00') + timedelta(days=1)
    resolved = wiring.build_gate_dataset_resolver(_env(tmp_path), now=lambda: as_of)(
        {'dataset_id': wiring.GOVERNED_MARKET_DATASET_ID, 'scope': wiring.WHOLE_MARKET_SCOPE})
    symbols = sorted(resolved['candidate_pool_market']['symbols'])
    assert symbols and calls == [symbols]


def test_pinned_binding_reapplies_pinned_action_version_and_legacy_binding_uses_snapshot_cutoff(tmp_path):
    """Acceptance 3: pinned binding reproduces exact pinned action versions, fails closed if a pinned
    version disappears, never silently re-adjusts with newer actions; a legacy binding without
    price_adjustment resolves with actions available at its snapshot's cutoff and records that it did."""
    import copy
    import math
    import sqlite3
    from datetime import datetime, timezone
    from services.research import governed_market_dataset as gmd
    from services.research.tests.test_governed_market_dataset import NOW, build_store
    from services.source_ingestion import corporate_action_reader as ca_reader
    from services.source_ingestion import distillation_controller as controller
    from services.source_ingestion.corporate_action_reader import action_id, persist_verified_actions

    store_dir = tmp_path / "market_data_store"
    ds = build_store(store_dir, days=70, symbols=("0050.TW", "2330.TW"))
    split_day = ds[-10]
    v1 = {
        "dataset": "tw_corporate_action",
        "action_id": action_id("TWSE", "0050", "split", split_day),
        "venue": "TWSE", "symbol": "0050", "action_type": "split", "effective_date": split_day,
        "price_factor": 0.25, "quantity_factor": 4.0, "adjustment_eligible": True,
        "available_time": f"{ds[-11]}T12:00:00Z",
    }
    persist_verified_actions(store_dir, [v1])
    env = {**_env(tmp_path), "PANTHEON_L2_CARD_DATASET_ID": "governed-market:tw-daily"}
    controller._BINDING_CACHE.clear()
    binding = controller.card_dataset_binding_from_env(env, as_of=NOW)
    assert binding is not None and binding["price_adjustment"]["applied_actions"][0]["version"] == 1

    # Later correction (v2) + a brand-new action on 2330 arrive after the binding was pinned.
    v2 = copy.deepcopy(v1)
    v2.update(available_time="2026-11-26T12:00:00Z", price_factor=0.30)
    new_2330 = {
        "dataset": "tw_corporate_action",
        "action_id": action_id("TWSE", "2330", "split", ds[-5]),
        "venue": "TWSE", "symbol": "2330", "action_type": "split", "effective_date": ds[-5],
        "price_factor": 0.5, "quantity_factor": 2.0, "adjustment_eligible": True,
        "available_time": "2026-11-26T12:00:00Z",
    }
    persist_verified_actions(store_dir, [v2, new_2330])

    # Re-resolving pinned binding on a later day re-applies v1 ONLY (never v2 or new_2330).
    later = datetime(2026, 11, 28, 0, 0, tzinfo=timezone.utc)
    resolve = build_dataset_resolver(env, now=lambda: later)
    resolved = resolve({**binding, "binding": "governed_reference"})
    assert resolved["price_adjustment"]["resolution"] == "pinned"
    assert [a["action_id"] for a in resolved["price_adjustment"]["applied_actions"]] == [v1["action_id"]]
    assert resolved["price_adjustment"]["applied_actions"][0]["version"] == 1
    assert resolved["price_adjustment"]["digest"] == binding["price_adjustment"]["digest"]
    pre_0050 = next(r for r in resolved["records"] if r["instrument"] == "0050.TW" and r["date"] == ds[0])
    assert math.isclose(pre_0050["close"], 100.0 * 0.25, rel_tol=1e-12)
    pre_2330 = next(r for r in resolved["records"] if r["instrument"] == "2330.TW" and r["date"] == ds[0])
    assert math.isclose(pre_2330["close"], 100.0, rel_tol=1e-12)  # new_2330 NOT applied

    # Legacy binding (no price_adjustment block) resolves with actions available at snapshot cutoff (ds[-1]),
    # so it gets v1 (available before snapshot end) and NOT v2/new_2330 (available 2026-11-26), and records it!
    legacy_binding = {k: v for k, v in binding.items() if k != "price_adjustment"}
    legacy_binding["binding"] = "governed_reference"
    legacy_resolved = resolve(legacy_binding)
    assert legacy_resolved["price_adjustment"]["resolution"] == "legacy_binding_snapshot_cutoff"
    assert [a["action_id"] for a in legacy_resolved["price_adjustment"]["applied_actions"]] == [v1["action_id"]]
    assert legacy_resolved["price_adjustment"]["applied_actions"][0]["version"] == 1

    # If the pinned action version can no longer be read, re-resolution fails closed with a named reason.
    with sqlite3.connect(ca_reader._path(store_dir)) as conn:
        conn.execute("DELETE FROM revisions WHERE seq = 1")
    with pytest.raises(gmd.GovernedMarketDatasetError) as exc:
        resolve({**binding, "binding": "governed_reference"})
    assert exc.value.code == "pinned_price_adjustment_unavailable"


def _write_marker(root: Path, version: str) -> None:
    (root / ".research_store_version.json").write_text(json.dumps({"store_version_id": version}), encoding="utf-8")


@pytest.mark.parametrize("version", ["v-one", "v-two", None])
def test_resolved_dataset_records_carry_the_store_version_actually_read(tmp_path, version):
    """RESEARCH-STORE-PINNED-READ-CACHE-20261217-DEV: same data under different version markers keeps the gmd id
    and the values; the version field is the one read from the configured store root."""
    import socket

    from services.research.tests.test_governed_market_dataset import NOW, build_store

    root = tmp_path / "market_data_store"
    build_store(root, days=70)
    if version:
        _write_marker(root, version)
    expected = version or "working:" + socket.gethostname()
    resolve = build_dataset_resolver(_env(tmp_path), now=lambda: NOW)
    plain = resolve({"dataset_id": wiring.GOVERNED_MARKET_DATASET_ID, "symbols": ["2330.TW", "2317.TW"]})
    pinned = resolve({"dataset_id": plain["snapshot_id"], "symbols": ["2330.TW", "2317.TW"]})
    whole = resolve({"dataset_id": plain["snapshot_id"], "symbols": ["2317.TW", "2330.TW"], "scope": wiring.WHOLE_MARKET_SCOPE})
    for resolved in (plain, pinned, whole):
        assert resolved["store_version_id"] == expected
        assert resolved["snapshot_id"] == plain["snapshot_id"]
    assert plain["records"] == pinned["records"]


def test_gate_dataset_keeps_the_store_version_next_to_compiled_dataset_ref(tmp_path, monkeypatch):
    from services.research import template_demand_search as consumer
    from services.research.tests.test_template_demand_search import _owner_window, _settled_market

    seen = {}
    for name in ("one", "two"):
        base = tmp_path / name
        base.mkdir()
        days = _settled_market(base / "market_data_store", "2026-12-09")
        _write_marker(base / "market_data_store", "v-" + name)
        monkeypatch.setattr(consumer, "attest_daily_bars_window",
                            lambda root, sessions, *, symbols=None: _owner_window(list(sessions), flag=True))
        as_of = datetime.fromisoformat(days[-1] + "T06:00:00+00:00") + timedelta(days=1)
        seen[name] = wiring.build_gate_dataset_resolver(_env(base), now=lambda: as_of)(
            {"dataset_id": wiring.GOVERNED_MARKET_DATASET_ID, "scope": wiring.WHOLE_MARKET_SCOPE})
    for name, resolved in seen.items():
        assert resolved["store_version_id"] == "v-" + name
        assert resolved["compiled_dataset_ref"] == wiring.GOVERNED_MARKET_DATASET_ID
    assert seen["one"]["dataset_id"] == seen["two"]["dataset_id"]
    assert seen["one"]["records"] == seen["two"]["records"]


def test_unreadable_marker_stops_the_card_resolvers(tmp_path):
    from services.research import governed_market_dataset as gmd
    from services.research.tests.test_governed_market_dataset import NOW, build_store

    root = tmp_path / "market_data_store"
    build_store(root, days=70)
    (root / ".research_store_version.json").write_text("{broken", encoding="utf-8")
    with pytest.raises(gmd.GovernedMarketDatasetError, match="store_version_marker_invalid"):
        build_dataset_resolver(_env(tmp_path), now=lambda: NOW)(
            {"dataset_id": wiring.GOVERNED_MARKET_DATASET_ID, "symbols": ["2330.TW"]})
