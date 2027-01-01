"""Recorded official Taiwan bars through real backtest and paper entry points."""
import copy
import json

import pytest

from services.registry.test_candidate_pool import FIXTURE, recorded_market, screen_artifact
from services.registry.candidate_pool import MARKET_FEATURE_KEY, build_candidate_pool_snapshot
from services.execution.lean_runtime.paper_signal_producer import CurrentArtifactStrategy, PaperSignalProducer
from services.execution.lean_runtime.pending_signal_store import InMemoryPendingSignalStore
from services.execution.lean_runtime.test_current_artifact_signal import _binding
from services.research.vectorbt.adapter.vectorbt_adapter import (
    BacktestConfig, GovernedVectorbtInputAdapter, PRIMARY_BACKEND, VectorbtBackend,
    _screened_artifact_view_sequence, run_replication_backtest_protocol, run_vectorbt_workflow,
)


def recorded_dataset():
    market = recorded_market()
    records = [{"instrument": symbol, "date": row["event_time"][:10],
                **{k: row[k] for k in ("open", "high", "low", "close", "volume")}}
               for symbol, payload in market["symbols"].items() for row in payload["bars"]]
    return {"dataset_id": "recorded-twse-screen-202609-202610", "strategy_id": "screen-replay",
            "data_frequency": "daily", "source_dataset_refs": market["source_refs"],
            "records": records, "candidate_pool_market": market}


def paper_binding(artifact, market, day, positions=None):
    binding = _binding(artifact, binding_id="rb-screen-recorded", include_market_input=False)
    binding["features"] = {MARKET_FEATURE_KEY: market}
    snapshots = {}
    for symbol, payload in market["symbols"].items():
        bars = [b for b in payload["bars"] if b["event_time"][:10] <= day]
        snapshots[symbol] = {
            "symbol": symbol, "closes": [b["close"] for b in bars], "event_time": day,
            "observed_at": f"{day}T12:00:00Z", "source_ref": market["source_refs"][0],
            **(positions or {}).get(symbol, {}),
        }
    binding["market_inputs"] = snapshots
    return binding


def test_real_vectorbt_entry_and_paper_replay_match_every_bar(monkeypatch):
    monkeypatch.setenv("PANTHEON_VECTORBT_BACKEND", "real")
    artifact = screen_artifact()
    # The pool must also trade the recorded member outside the provisioning list.
    artifact["parameters"]["symbols"] = ["2330.TW"]
    dataset = recorded_dataset()
    prepared = GovernedVectorbtInputAdapter().prepare(dataset)
    sequences = _screened_artifact_view_sequence(prepared, artifact)
    result = run_vectorbt_workflow(dataset, backend=VectorbtBackend(),
                                  config=BacktestConfig(strategy_artifact=artifact))
    assert result.backtest_result.backend == PRIMARY_BACKEND
    snapshots = result.artifact_bundle["candidate_pool_snapshots"]
    assert result.artifact_bundle["survivorship_limited"] is True
    assert len(snapshots) == 39
    assert any("2317.TW" in s["members"] for s in snapshots)

    strategy = CurrentArtifactStrategy()
    positions = {s: {"current_direction": "FLAT", "holding_bars": 0} for s in prepared.instruments}
    exit_count = 0
    for index, day in enumerate(prepared.dates_by_instrument["2330.TW"]):
        for position in positions.values():
            if position["current_direction"] != "FLAT":
                position["holding_bars"] += 1
        binding = paper_binding(artifact, dataset["candidate_pool_market"], day, positions)
        outputs = strategy(binding, f"{day}T12:00:00Z")["portfolio_decisions"]
        assert len(outputs) == 2
        for output in outputs:
            symbol = output["symbol"]
            expected = sequences[symbol][index]
            actual = output["metadata"]["candidate_pool_view"]
            assert actual == {k: v for k, v in expected.items() if k != "candidate_pool_snapshot"}
            assert output["metadata"]["candidate_pool_snapshot"] == expected["candidate_pool_snapshot"]
            assert expected["candidate_pool_snapshot"] == snapshots[index]
            old = positions[symbol]
            positions[symbol] = {"current_direction": actual.get("target_direction", old["current_direction"]),
                                 "holding_bars": actual.get("holding_bars", old["holding_bars"])}
            exit_count += actual.get("exit_reason") == "left_candidate_pool"
    assert exit_count > 0


def test_paper_persists_pool_even_on_hold_day_and_rewritten_pool_keeps_same_bar_decision_id():
    artifact, market = screen_artifact(), recorded_market()
    artifact["parameters"]["pool_min"] = 2  # rank keeps one, so everyone must HOLD
    for control in artifact["mutation_surface"]["controls"]:
        control["current_value"] = artifact["parameters"][control["parameter_key"]]
    binding = paper_binding(artifact, market, "2026-09-02")
    store = InMemoryPendingSignalStore()
    producer = PaperSignalProducer(store_for=lambda _: store, strategy=CurrentArtifactStrategy())
    producer.produce(binding, "2026-09-02T12:00:00Z")
    assert producer.degraded_bindings == {}
    before = CurrentArtifactStrategy()(binding, "2026-09-02T12:00:00Z")["portfolio_decisions"]
    snapshot = before[0]["metadata"]["candidate_pool_snapshot"]
    assert all(o["action"] == "HOLD" for o in before)
    assert store.get_decision_record(f"candidate-pool-{binding['binding_id']}-{snapshot['digest']}") == snapshot
    # Fault injection rewrites yesterday's stored bar (marking 2317.TW suspended)
    # while keeping artifact and decision bar fixed; under the same-bar identity
    # contract this remains the same decision per symbol while metadata records
    # the changed pool snapshot and digest.
    changed = copy.deepcopy(binding)
    changed["features"][MARKET_FEATURE_KEY]["symbols"]["2317.TW"]["bars"][0]["suspended"] = True
    after = CurrentArtifactStrategy()(changed, "2026-09-02T12:00:00Z")["portfolio_decisions"]
    expected_changed_snapshot = build_candidate_pool_snapshot(
        artifact, changed["features"][MARKET_FEATURE_KEY], "2026-09-02"
    )
    before_by_symbol = {o["symbol"]: o for o in before}
    after_by_symbol = {o["symbol"]: o for o in after}
    assert before_by_symbol.keys() == after_by_symbol.keys() == {"2317.TW", "2330.TW"}
    assert all(o["action"] == "HOLD" for o in after)
    assert snapshot["digest"] != expected_changed_snapshot["digest"]
    assert expected_changed_snapshot["members"] == ["2330.TW"]
    assert {"symbol": "2317.TW", "reason": "suspended"} in expected_changed_snapshot["excluded"]
    for symbol in before_by_symbol:
        assert before_by_symbol[symbol]["decision_id"] == after_by_symbol[symbol]["decision_id"]
        after_meta = after_by_symbol[symbol]["metadata"]
        assert after_meta["candidate_pool_snapshot"] == expected_changed_snapshot
        assert after_meta["candidate_pool_snapshot"]["digest"] != (
            before_by_symbol[symbol]["metadata"]["candidate_pool_snapshot"]["digest"]
        )
        assert after_meta["candidate_pool_digest"] == expected_changed_snapshot["digest"]


def test_survivorship_limited_history_cannot_enter_replication_admission():
    result = run_replication_backtest_protocol(recorded_dataset(), screen_artifact())
    assert result["status"] == "survivorship_limited"
    assert result["survivorship_limited"] is True


def test_lettered_dataset_through_template_card_envelope_and_paper(tmp_path, monkeypatch):
    """Synthetic symbol variants of recorded OHLCV, through the real shared screen entry points."""
    from services.registry.candidate_pool import _market, canonical_symbol, evaluate_screened_views
    from services.registry.portfolio_envelope import build_portfolio_envelope, evaluate_portfolio_bar
    from services.research.template_demand_search import market_from_dataset

    monkeypatch.setenv("PANTHEON_VECTORBT_BACKEND", "real")
    base = recorded_market()
    variants = ("00631L.TWSE", "00631.TW", "00679B.TPEX", "2887E.TWSE", "2330.TW")
    bars = next(iter(base["symbols"].values()))["bars"]
    records = [{"instrument": symbol, "date": b["event_time"][:10],
                **{k: b[k] for k in ("open", "high", "low", "close", "volume", "traded_value", "available_time")}}
               for symbol in variants for b in bars]
    dataset = {"dataset_id": "synthetic-lettered-recorded-bars", "strategy_id": "lettered-screen",
               "source_dataset_refs": base["source_refs"], "data_frequency": "daily", "records": records}
    market = market_from_dataset(dataset, root=tmp_path)
    dataset["candidate_pool_market"] = market
    expected = {canonical_symbol(s) for s in variants}
    assert set(_market(market)[1]) == expected and len(expected) == 5
    artifact = screen_artifact()
    artifact["parameters"]["symbols"] = sorted(expected)
    artifact["parameters"]["pool_count"] = len(expected)
    for control in artifact["mutation_surface"]["controls"]:
        control["current_value"] = artifact["parameters"][control["parameter_key"]]
    result = run_vectorbt_workflow(dataset, backend=VectorbtBackend(),
                                  config=BacktestConfig(strategy_artifact=artifact))
    assert result.backtest_result.backend == PRIMARY_BACKEND
    assert result.artifact_bundle["candidate_pool_snapshots"]
    # The card gate parses every symbol before the genuine missing-coverage refusal. No fake attestation.
    gate = run_replication_backtest_protocol(dataset, artifact)
    assert gate["status"] == "survivorship_limited"
    assert "coverage" in gate["reason"]
    day = market["trading_sessions"][-1]
    direct = evaluate_screened_views(artifact, market, day)
    assert set(direct) == expected
    portfolio = build_portfolio_envelope(artifact_id="lettered-envelope", strategy_id="lettered",
        version="1.0.0", members=[{"member_id": "screen", "artifact": artifact, "risk_weight": 1}])
    binding = paper_binding(artifact, market, day)
    envelope_views = evaluate_portfolio_bar(portfolio, binding["market_inputs"], market=market)
    assert set(envelope_views) == expected
    decisions = CurrentArtifactStrategy()(binding, day + "T12:00:00Z")["portfolio_decisions"]
    assert {o["symbol"] for o in decisions} == expected
    for output in decisions:
        assert output["metadata"]["candidate_pool_view"] == {
            k: v for k, v in direct[output["symbol"]].items() if k != "candidate_pool_snapshot"}
    store = InMemoryPendingSignalStore()
    producer = PaperSignalProducer(store_for=lambda _: store, strategy=CurrentArtifactStrategy())
    producer.produce(binding, day + "T12:00:00Z")
    assert producer.degraded_bindings == {}
    snapshot = decisions[0]["metadata"]["candidate_pool_snapshot"]
    assert store.get_decision_record(f"candidate-pool-{binding['binding_id']}-{snapshot['digest']}") == snapshot


def test_fixture_ohlcv_is_parsed_from_recorded_official_rows():
    fixture = json.loads(FIXTURE.read_text())
    official = {}
    for recording in fixture["provenance"]["recordings"]:
        assert recording["url"].startswith("https://www.twse.com.tw/")
        code = recording["url"].split("stockNo=")[1]
        for row in recording["rows"]:
            year, month, day = map(int, row[0].split("/"))
            key = (code + ".TW", f"{year + 1911}-{month:02d}-{day:02d}")
            official[key] = [float(row[i].replace(",", "")) for i in (3, 4, 5, 6, 1, 2)]
    for symbol, payload in fixture["market"]["symbols"].items():
        for bar in payload["bars"]:
            assert [bar[k] for k in ("open", "high", "low", "close", "volume", "traded_value")] == official[
                symbol, bar["event_time"][:10]]


@pytest.mark.parametrize('delisted,suspended,missing', [
    (True, True, ()), (False, True, ('includes_delisted',)),
    (True, False, ('includes_suspended',)),
    (False, False, ('includes_delisted', 'includes_suspended')),
    (1, 'true', ('includes_delisted', 'includes_suspended')),
    (None, True, ('includes_delisted',)),
])
def test_shared_coverage_predicate_preserves_the_pool_snapshot_rule(delisted, suspended, missing):
    from services.registry.candidate_pool import (
        build_candidate_pool_snapshot, market_survivorship_attested, missing_survivorship_attestations,
    )
    market = recorded_market()
    market.update(includes_delisted=delisted, includes_suspended=suspended)
    assert missing_survivorship_attestations(market) == missing
    assert market_survivorship_attested(market) is (not missing)
    artifact = screen_artifact()
    snapshot = build_candidate_pool_snapshot(artifact, market, '2026-10-22')
    assert snapshot['survivorship_limited'] is bool(missing)


def test_monthly_rank_paper_matches_backtest_with_extra_low_turnover_names():
    from services.research.tests.test_template_demand_search import _rank_context, _rank_compile, entries

    context = _rank_context(size=60)
    dataset = context["dataset"]
    market = dataset["candidate_pool_market"]
    template = entries("qlib_alpha158:VMA10")[0]["entry"]["metadata"]["alpha_template"]
    artifact = _rank_compile(context, template)
    prepared = GovernedVectorbtInputAdapter().prepare({**dataset, "strategy_id": artifact["strategy_id"]})
    views = _screened_artifact_view_sequence(prepared, artifact)
    symbol = prepared.instruments[0]
    snapshots = [v["candidate_pool_snapshot"] for v in views[symbol]]
    refreshes = [s for i, s in enumerate(snapshots) if s["members"] and
                 s["members"] != snapshots[i - 1]["members"]]
    assert len(refreshes) >= 2
    expanded = copy.deepcopy(market)
    # One name fails eligibility. The other clears the daily floor, so only
    # the monthly liquidity rank can keep it out of the formula competition.
    for code, turnover in (("9001.TW", 1_000_000), ("9002.TW", 20_000_000)):
        payload = copy.deepcopy(market["symbols"][symbol])
        for bar in payload["bars"]:
            bar["volume"] = int(turnover / bar["close"])
            bar["traded_value"] = bar["volume"] * bar["close"]
        expanded["symbols"][code] = payload

    for expected in refreshes:
        day = expected["as_of"]
        for source in (market, expanded):
            decisions = CurrentArtifactStrategy()(paper_binding(artifact, source, day),
                                                  day + "T12:00:00Z")["portfolio_decisions"]
            actual = decisions[0]["metadata"]["candidate_pool_snapshot"]
            assert len(actual["members"]) == 10
            assert actual["members"] == expected["members"]
            assert {o["symbol"] for o in decisions if o["action"] == "BUY"} == set(expected["members"])
            if source is market:
                assert actual == expected
            else:
                assert actual["steps"][0]["members"] == context["universe"]
                assert "9002.TW" in actual["steps"][0]["scores"]
                assert "9001.TW" not in actual["steps"][0]["scores"]
                assert actual["steps"][1] == expected["steps"][1]
