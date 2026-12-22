"""Screens over recorded TWSE data; faults are explicit test-only mutations."""
import copy
import json
from pathlib import Path

import pytest

from services.registry import factor_rule as fr
from services.registry.candidate_pool import (
    MARKET_FEATURE_KEY, build_candidate_pool_snapshot, digest, evaluate_screened_views,
)
from services.registry.strategy_artifact import (
    StrategyArtifactValidationError, evaluate_strategy_view, validate_strategy_artifact,
)
from services.registry.test_factor_rule import _sample_factor_rule_artifact

FIXTURE = Path(__file__).parents[1] / "research/tests/fixtures/candidate_pool_tw_recorded.json"


def recorded_market():
    return json.loads(FIXTURE.read_text())["market"]


def screen_artifact():
    artifact = _sample_factor_rule_artifact()
    artifact["strategy_logic"] = {
        "kind": "factor_rule_v1",
        "inputs": [{"name": "price", "dataset": "tw_price_daily", "field": "close", "availability_lag_days": 0},
                   {"name": "turnover", "dataset": "tw_price_daily", "field": "volume", "availability_lag_days": 0}],
        "signal": {"ref": "price"},
        "entry": {"long_when": {"op": "gt", "args": [{"ref": "signal"}, {"const_param": "entry_z"}]},
                  "short_when": None},
        "exit": {"max_holding_bars": {"const_param": "hold_bars"}, "flat_when": None},
        "strength": {"op": "clip01", "args": [{"ref": "signal"}]},
        "screen": {
            "version": "candidate_screen.v1", "min_size": {"const_param": "pool_min"},
            "eligibility": {"min_history_bars": {"const_param": "pool_history"},
                            "liquidity_window": {"const_param": "pool_window"},
                            "min_median_traded_value": {"const_param": "pool_liquidity"}},
            "steps": [{"kind": "filter", "expression": {"op": "gt", "args": [
                {"ref": "price"}, {"const_param": "entry_z"}]}, "refresh": "daily"},
                {"kind": "rank", "expression": {"ref": "turnover"}, "side": "top",
                 "count": {"const_param": "pool_count"}, "refresh": "daily"}],
        },
    }
    values = {"pool_min": 1, "pool_history": 1, "pool_window": 1, "pool_liquidity": 1,
              "pool_count": 1}
    artifact["parameters"].update(values)
    for key, value in values.items():
        artifact["mutation_surface"]["controls"].append({
            "parameter_key": key, "value_type": "integer", "current_value": value,
            "allowed_range": {"min": 1, "max": 100000000000}, "step": 1,
        })
    return artifact


def test_optional_screen_schema_and_legacy_shape():
    artifact = screen_artifact()
    validate_strategy_artifact(artifact)
    legacy = _sample_factor_rule_artifact()
    assert "screen" not in fr.validate_factor_rule_logic(
        legacy["strategy_logic"], legacy["parameters"], legacy["mutation_surface"])
    assert fr.validate_factor_rule_logic(artifact["strategy_logic"], artifact["parameters"],
                                         artifact["mutation_surface"])["screen"] == artifact["strategy_logic"]["screen"]


def test_ordered_filter_rank_and_bottom_use_current_set():
    artifact, market = screen_artifact(), recorded_market()
    snapshot = build_candidate_pool_snapshot(artifact, market, "2026-09-02")
    assert snapshot["members"] == ["2317.TW"]  # official prior-session volume
    artifact["strategy_logic"]["screen"]["steps"][1]["side"] = "bottom"
    assert build_candidate_pool_snapshot(artifact, market, "2026-09-02")["members"] == ["2330.TW"]
    # Remove the high-price member before ranking: a subsequent bottom cut may
    # never reintroduce a member filtered out by the prefix.
    artifact["strategy_logic"]["screen"]["steps"][0]["expression"]["op"] = "lt"
    artifact["parameters"]["entry_z"] = 1000
    assert build_candidate_pool_snapshot(artifact, market, "2026-09-02")["members"] == ["2317.TW"]


@pytest.mark.parametrize("fault,reason", [
    ("suspended", "suspended"), ("liquidity", "illiquid"),
    ("history", "insufficient_history"), ("missing", "missing_prior_session"),
    ("status", "missing_suspension_status"),
])
def test_boundary_exclusions_are_recorded(fault, reason):
    artifact, market = screen_artifact(), recorded_market()
    rows = market["symbols"]["2330.TW"]["bars"]
    if fault == "suspended":
        rows[0]["suspended"] = True
    elif fault == "liquidity":
        rows[0]["traded_value"] = 0
    elif fault == "history":
        artifact["parameters"]["pool_history"] = 2
    elif fault == "missing":
        rows.pop(0)
    else:
        rows[0].pop("suspended")
    snapshot = build_candidate_pool_snapshot(artifact, market, "2026-09-02")
    assert {r["symbol"]: r["reason"] for r in snapshot["excluded"]}["2330.TW"] == reason


def test_today_and_future_rows_cannot_change_snapshot_or_digest():
    artifact, market = screen_artifact(), recorded_market()
    before = build_candidate_pool_snapshot(artifact, market, "2026-09-02")
    for payload in market["symbols"].values():
        for row in payload["bars"][1:]:
            row.update(close=1e9, volume=1e9, suspended=True)
    assert build_candidate_pool_snapshot(artifact, market, "2026-09-02") == before
    unsigned = {k: v for k, v in before.items() if k != "digest"}
    assert digest(unsigned) == before["digest"]


def test_refresh_is_calendar_anchored_and_no_faster_than_slowest_input():
    artifact, market = screen_artifact(), recorded_market()
    artifact["strategy_logic"]["screen"]["steps"][-1]["refresh"] = "weekly"
    first = build_candidate_pool_snapshot(artifact, market, "2026-09-08")
    second = build_candidate_pool_snapshot(artifact, market, "2026-09-09")
    assert first["members"] == second["members"]
    assert first["steps"] == second["steps"]
    assert first["steps"][-1]["as_of"] == "2026-09-07"
    artifact["strategy_logic"]["inputs"].append({"name": "revenue", "dataset": "tw_monthly_revenue",
                                                   "field": "yoy", "availability_lag_days": 10})
    artifact["strategy_logic"]["screen"]["steps"][-1]["expression"] = {"ref": "revenue"}
    with pytest.raises(fr.FactorRuleValidationError, match="release cadence"):
        fr.validate_factor_rule_logic(artifact["strategy_logic"], artifact["parameters"])


def test_lag_applies_to_screen_and_missing_features_exclude():
    artifact, market = screen_artifact(), recorded_market()
    artifact["strategy_logic"]["inputs"].append({"name": "revenue", "dataset": "tw_monthly_revenue",
                                                   "field": "yoy", "availability_lag_days": 10})
    artifact["strategy_logic"]["screen"]["steps"] = [{"kind": "rank", "expression": {"ref": "revenue"},
        "count": {"const_param": "pool_count"}, "side": "top", "refresh": "monthly"}]
    # Recorded non-price fixture is intentionally absent. It must not fall back
    # to prices, zero, or a previously provisioned list.
    result = build_candidate_pool_snapshot(artifact, market, "2026-10-02")
    assert result["members"] == []
    assert all("missing_input" in e["reason"] for e in result["excluded"])


def test_pool_exit_and_minimum_hold_never_evaluate_excluded_entry():
    artifact, market = screen_artifact(), recorded_market()
    # An invalid entry input on the excluded member must never be accessed.
    market["symbols"]["2330.TW"]["features"]["price"] = [None]
    positions = {"2330.TW": {"current_direction": "LONG", "holding_bars": 1}}
    view = evaluate_screened_views(artifact, market, "2026-09-02", positions=positions)["2330.TW"]
    assert (view["action"], view["target_direction"], view["exit_reason"]) == (
        "SELL", "FLAT", "left_candidate_pool")
    artifact["parameters"]["pool_min"] = 2
    views = evaluate_screened_views(artifact, market, "2026-09-02", positions=positions)
    assert all(v["action"] == "HOLD" and v["strength"] == 0 for v in views.values())


def test_shared_registry_entry_point_fails_closed_without_complete_market():
    artifact = screen_artifact()
    with pytest.raises(StrategyArtifactValidationError, match="candidate_pool_market"):
        evaluate_strategy_view(artifact, [1, 2], symbol="2330.TW", decision_time="2026-09-02")
    market = recorded_market()
    market["scope"] = "provisioned_list"
    with pytest.raises(StrategyArtifactValidationError, match="complete"):
        evaluate_strategy_view(artifact, [1, 2], symbol="2330.TW", decision_time="2026-09-02",
                               features={MARKET_FEATURE_KEY: market})


def test_survivorship_defaults_to_limited_and_filter_identity_changes_digest():
    artifact, market = screen_artifact(), recorded_market()
    first = build_candidate_pool_snapshot(artifact, market, "2026-09-02")
    assert first["survivorship_limited"] is True
    market["includes_delisted"] = market["includes_suspended"] = True  # coverage fault injection
    second = build_candidate_pool_snapshot(artifact, market, "2026-09-02")
    assert second["survivorship_limited"] is False
    artifact["parameters"]["pool_count"] = 2
    third = build_candidate_pool_snapshot(artifact, market, "2026-09-02")
    assert third["digest"] != second["digest"]


def test_uncatalogued_industry_grouping_fails_closed(monkeypatch):
    monkeypatch.delitem(fr._FEATURE_CATALOGUE, ("tw_industry_classification", "industry_code"))
    artifact = screen_artifact()
    artifact["strategy_logic"]["inputs"].append({"name": "industry", "dataset": "tw_industry_classification",
                                                   "field": "industry_code", "availability_lag_days": 0})
    artifact["strategy_logic"]["screen"]["steps"][-1]["group_by"] = {"industry_input": "industry"}
    with pytest.raises(fr.FactorRuleValidationError, match="governed release cadence"):
        fr.validate_factor_rule_logic(artifact["strategy_logic"], artifact["parameters"])


@pytest.mark.parametrize("cadence", ["monthly", "quarterly"])
def test_slow_rank_freezes_the_entire_upstream_prefix(cadence):
    artifact, market = screen_artifact(), recorded_market()
    artifact["strategy_logic"]["screen"]["steps"][-1]["refresh"] = cadence
    first = build_candidate_pool_snapshot(artifact, market, "2026-10-02")
    later = build_candidate_pool_snapshot(artifact, market, "2026-10-21")
    assert first["members"]
    assert first["members"] == later["members"]
    assert first["steps"] == later["steps"]
    assert first["steps"][-1]["as_of"] == "2026-10-01"


def test_declared_release_lag_and_late_publication_are_both_honored():
    artifact, market = screen_artifact(), recorded_market()
    artifact["strategy_logic"]["inputs"][0]["availability_lag_days"] = 3
    artifact["strategy_logic"]["screen"]["steps"] = [{
        "kind": "rank", "expression": {"ref": "price"}, "refresh": "daily",
        "count": {"const_param": "pool_count"}, "side": "top",
    }]
    assert build_candidate_pool_snapshot(artifact, market, "2026-09-02")["members"] == []
    assert build_candidate_pool_snapshot(artifact, market, "2026-09-05")["members"] == ["2330.TW"]
    # Publication-delay fault only; the recorded market values are unchanged.
    for row in market["symbols"]["2330.TW"]["bars"]:
        row["available_time"] = "2026-10-31T18:00:00+08:00"
    assert build_candidate_pool_snapshot(artifact, market, "2026-09-05")["members"] == ["2317.TW"]


def test_industry_group_cuts_with_dated_catalogued_classification(monkeypatch):
    artifact, market = screen_artifact(), recorded_market()
    definition = fr.FeatureDefinition("tw_industry_classification", "industry_code", release_cadence="daily")
    # Inject a catalogue and two classification groups solely to exercise the
    # grouping contract. This is not a dataset registration or hosted proof.
    monkeypatch.setitem(fr._FEATURE_CATALOGUE, (definition.dataset, definition.field), definition)
    artifact["strategy_logic"]["inputs"].append({"name": "industry", "dataset": definition.dataset,
                                                   "field": definition.field, "availability_lag_days": 0})
    artifact["strategy_logic"]["screen"]["steps"][-1]["group_by"] = {"industry_input": "industry"}
    for code, symbol in enumerate(sorted(market["symbols"]), start=1):
        market["symbols"][symbol]["features"]["industry"] = [{
            "event_time": "2026-09-01T13:30:00+08:00", "available_time": "2026-09-01T18:00:00+08:00",
            "value": code,
        }]
    snapshot = build_candidate_pool_snapshot(artifact, market, "2026-09-02")
    assert snapshot["members"] == ["2317.TW", "2330.TW"]
    market["symbols"]["2330.TW"]["features"]["industry"][0]["available_time"] = "2026-09-03"
    assert build_candidate_pool_snapshot(artifact, market, "2026-09-02")["members"] == ["2317.TW"]


def test_future_malformed_price_feature_is_invisible_and_entry_vwap_is_never_synthesized():
    artifact, market = screen_artifact(), recorded_market()
    payload = market["symbols"]["2317.TW"]
    payload["features"]["turnover"] = [{"event_time": row["event_time"],
        "available_time": row["available_time"], "value": row["volume"]} for row in payload["bars"]]
    before = build_candidate_pool_snapshot(artifact, market, "2026-09-02")
    payload["features"]["turnover"][-1]["value"] = None
    assert build_candidate_pool_snapshot(artifact, market, "2026-09-02") == before
    artifact["strategy_logic"]["signal"] = {"ref": "vwap"}
    view = evaluate_screened_views(artifact, market, "2026-09-02")["2317.TW"]
    assert view["action"] == "HOLD"
    assert "missing_dated_input:vwap" in view["hold_reason"]


def test_calendar_catches_a_wholly_stale_feed():
    artifact, market = screen_artifact(), recorded_market()
    for payload in market["symbols"].values():
        payload["bars"] = payload["bars"][:1]
    snapshot = build_candidate_pool_snapshot(artifact, market, "2026-09-04")
    assert snapshot["members"] == []
    assert all(row["reason"] == "missing_prior_session" for row in snapshot["excluded"])


def test_screen_constants_must_remain_governed_mutable_controls():
    artifact = screen_artifact()
    artifact["mutation_surface"]["controls"] = [c for c in artifact["mutation_surface"]["controls"]
                                                  if c["parameter_key"] != "pool_count"]
    with pytest.raises(fr.FactorRuleValidationError, match="pool_count.*mutation_surface.controls"):
        fr.validate_factor_rule_logic(artifact["strategy_logic"], artifact["parameters"], artifact["mutation_surface"])


def test_rule_flat_exit_cannot_open_a_short_or_reconstruct_a_phantom_position():
    artifact, market = screen_artifact(), recorded_market()
    artifact["strategy_logic"]["exit"]["flat_when"] = {"op": "gt", "args": [
        {"ref": "signal"}, {"const_param": "exit_z"}]}
    flat = evaluate_screened_views(artifact, market, "2026-09-02")["2317.TW"]
    assert flat["action"] == "HOLD" and flat["hold_reason"] == "exit_without_position"
    held = evaluate_screened_views(artifact, market, "2026-09-02", positions={
        "2317.TW": {"current_direction": "LONG", "holding_bars": 1}})["2317.TW"]
    assert held["action"] == "SELL" and held["exit_reason"] == "rule_exit"
    assert held["target_direction"] == "FLAT"


@pytest.mark.parametrize("raw,expected", [
    ("00631L.TWSE", "00631L.TW"), ("00679b.tpex", "00679B.TWO"),
    ("2887E.TWSE", "2887E.TW"), ("123456a.two", "123456A.TWO"),
    ("00631.TW", "00631.TW"), ("2330.TWSE", "2330.TW"),
])
def test_lettered_screen_symbol_is_canonical_and_distinct(raw, expected):
    from services.registry.candidate_pool import canonical_symbol

    assert canonical_symbol(raw) == expected
    assert canonical_symbol("00631L.TW") != canonical_symbol("00631.TW")


@pytest.mark.parametrize("raw", [
    "123A.TW", "1234567.TW", "00631LL.TW", "A00631.TW", "0063L1.TW", "00631L.US",
    "00631L", " 00631L.TW", "00631L.TW\n", "００６３１L.TW", None,
])
def test_screen_symbol_rejects_other_shapes(raw):
    from services.registry.candidate_pool import canonical_symbol

    with pytest.raises(fr.FactorRuleValidationError):
        canonical_symbol(raw)


# --- one shared multi-day replay equals the unindexed per-day evaluation ---------------------

from services.registry.candidate_pool import (  # noqa: E402
    ScreenReplay, _market, _member_view, canonical_symbol, replay_screened_views,
)


def reference_screened_views(artifact, market, decision_time, *, positions=None):
    """Independent unindexed per-day evaluation (re-parses every bar); test/evidence parity oracle."""
    snapshot = build_candidate_pool_snapshot(artifact, market, decision_time)
    _, symbols = _market(market)
    positions = {canonical_symbol(s): p for s, p in (positions or {}).items()}
    keys = set(symbols) | positions.keys()
    return {s: _member_view(
        artifact, symbols, snapshot, s, decision_time,
        positions.get(s, {}).get("current_direction"), positions.get(s, {}).get("holding_bars"),
    ) for s in sorted(keys)}

TWSE_DAILY = Path(__file__).parents[1] / "research/tests/fixtures/persona_cycle_twse_daily_recorded.json"


def recorded_year_market(*, days=None, symbols=("2330", "2883", "0050")):
    """Recorded TWSE MI_INDEX bars (487 sessions) as the governed candidate_pool_market.v1."""
    payload = json.loads(TWSE_DAILY.read_text())
    rows = payload["days"][:days] if days else payload["days"]
    number = lambda text: float(text.replace(",", ""))
    market_symbols = {}
    for day in rows:
        for symbol in symbols:
            raw = day["rows"].get(symbol)
            if raw is None or "--" in raw[:4]:
                continue
            o, h, l, c, v = (number(x) for x in raw)
            market_symbols.setdefault(symbol + ".TW", {"dataset": "tw_price_daily", "bars": []})["bars"].append({
                "event_time": day["date"] + "T13:30:00+08:00", "available_time": day["date"] + "T18:00:00+08:00",
                "open": o, "high": h, "low": l, "close": c, "volume": v, "traded_value": c * v, "suspended": False})
    sessions = [d["date"] for d in rows]
    return {"schema_version": "candidate_pool_market.v1", "scope": "all_governed_tw",
            "source_refs": ["recorded:twse:mi_index"], "trading_sessions": sessions,
            "calendar_coverage_through": sessions[-1], "symbols": market_symbols,
            "includes_delisted": True, "includes_suspended": True}


def assert_replay_matches_per_day(artifact, market, days):
    """Every replay day equals the unindexed per-day evaluation given the same holdings."""
    positions = {s: {"current_direction": "FLAT", "holding_bars": 0} for s in market["symbols"]}
    seen = {"days": 0, "held": 0}

    def roll(_day):
        for position in positions.values():
            if position["current_direction"] != "FLAT":
                position["holding_bars"] += 1

    def check(day, views):
        expected = reference_screened_views(artifact, market, day, positions=copy.deepcopy(positions))
        assert views == expected, day
        assert {s: v["candidate_pool_digest"] for s, v in views.items()} == \
               {s: v["candidate_pool_digest"] for s, v in expected.items()}
        seen["days"] += 1
        for symbol, view in views.items():
            positions[symbol] = {"current_direction": view.get("target_direction", positions[symbol]["current_direction"]),
                                 "holding_bars": view.get("holding_bars", positions[symbol]["holding_bars"])}
        seen["held"] += any(p["current_direction"] != "FLAT" for p in positions.values())

    replay_screened_views(artifact, market, days, positions, before_day=roll, after_day=check)
    return seen


def replay_cases():
    base = recorded_market()
    days = base["trading_sessions"]
    artifact = screen_artifact()

    def mutated(fn):
        market = copy.deepcopy(base)
        fn(market)
        return market

    def late_revision(market):
        bars = market["symbols"]["2330.TW"]["bars"]
        bars.append({**bars[10], "available_time": "2026-09-16T09:00:00+08:00", "close": bars[10]["close"] * 1.01})

    def late_availability(market):
        market["symbols"]["2317.TW"]["bars"][12]["available_time"] = "2026-09-24T09:00:00+08:00"

    def suspended(market):
        market["symbols"]["2330.TW"]["bars"][20]["suspended"] = True

    def starts_mid_window(market):
        del market["symbols"]["2317.TW"]["bars"][:15]

    cadence = copy.deepcopy(artifact)
    cadence["strategy_logic"]["screen"]["steps"][0]["refresh"] = "monthly"
    cadence["strategy_logic"]["screen"]["steps"][1]["refresh"] = "weekly"
    return [("plain", artifact, base), ("late_revision", artifact, mutated(late_revision)),
            ("late_availability", artifact, mutated(late_availability)),
            ("suspended", artifact, mutated(suspended)), ("starts_mid_window", artifact, mutated(starts_mid_window)),
            ("weekly_monthly", cadence, base), ("weekly_monthly_revision", cadence, mutated(late_revision))], days


@pytest.mark.parametrize("index", range(7))
def test_replay_equals_per_day_evaluation_on_recorded_bars(index):
    cases, days = replay_cases()
    name, artifact, market = cases[index]
    seen = assert_replay_matches_per_day(artifact, market, days)
    assert seen["days"] == len(days)
    if name == "plain":
        assert seen["held"], "the replay must exercise held positions, not only flat"


def test_replay_matches_per_day_over_a_recorded_year_with_the_template_screen_shape():
    market = recorded_year_market(days=140)
    artifact = screen_artifact()
    artifact["parameters"].update(pool_history=60, pool_window=20, pool_liquidity=10_000_000, pool_count=2)
    artifact["parameters"]["entry_z"] = 0.0
    artifact["strategy_logic"]["screen"]["steps"][0]["expression"] = {"op": "gt", "args": [
        {"op": "delta", "args": [{"ref": "price"}, {"const_param": "pool_window"}]}, {"const_param": "entry_z"}]}
    seen = assert_replay_matches_per_day(artifact, market, market["trading_sessions"][50:])
    assert seen["days"] == 90


def test_single_day_entry_points_return_what_the_replay_returns_for_that_day():
    artifact, market = screen_artifact(), recorded_market()
    day = market["trading_sessions"][30]
    positions = {"2317.TW": {"current_direction": "LONG", "holding_bars": 2}}
    replay = ScreenReplay(artifact, market)
    assert replay.views(day, positions=positions) == evaluate_screened_views(artifact, market, day, positions=positions)
    one = replay.view("2317.TW", day, current_direction="LONG", holding_bars=2)
    assert one == evaluate_screened_views(artifact, market, day, positions=positions)["2317.TW"]


def test_replay_parses_each_bar_once_so_parse_calls_do_not_grow_with_days_times_bars(monkeypatch):
    artifact = screen_artifact()
    artifact["parameters"].update(pool_history=60, pool_window=20, pool_liquidity=10_000_000, pool_count=2)
    calls = {"n": 0}
    original = fr._parse_timestamp_utc

    def counted(*args, **kwargs):
        calls["n"] += 1
        return original(*args, **kwargs)

    def count(days):
        market = recorded_year_market(days=days)
        calls["n"] = 0
        monkeypatch.setattr(fr, "_parse_timestamp_utc", counted)
        positions = {s: {"current_direction": "FLAT", "holding_bars": 0} for s in market["symbols"]}
        replay_screened_views(artifact, market, market["trading_sessions"], positions)
        monkeypatch.setattr(fr, "_parse_timestamp_utc", original)
        return calls["n"], sum(len(p["bars"]) for p in market["symbols"].values())

    short, short_bars = count(240)
    long, long_bars = count(480)
    assert 1.9 * short_bars <= long_bars <= 2.1 * short_bars
    assert long <= 2.2 * short, (short, long)
    # A per-day reparse would cost days x bars (~10^5); one parse per bar and decision day is a few per bar.
    assert long < 12 * long_bars, (long, long_bars)


def _revised_year_market(days):
    market = recorded_year_market(days=days)
    bars = market["symbols"]["2330.TW"]["bars"]
    bars.append({**bars[10], "available_time": bars[100]["available_time"], "close": bars[10]["close"] * 1.01})
    return market


def _delayed_year_market(days):
    market = recorded_year_market(days=days)
    bars = market["symbols"]["2330.TW"]["bars"]
    bars[20]["available_time"] = bars[60]["available_time"]
    return market


def _featured_year_market(days):
    market = recorded_year_market(days=days)
    payload = market["symbols"]["2883.TW"]
    payload["features"] = {"unused_extra": [
        {"event_time": b["event_time"], "available_time": b["available_time"], "value": 1.0}
        for b in payload["bars"]]}
    return market


def _featured_read_year_market(days):
    """A feature key the general path reads, so the unchanged fallback (memoised parses) serves it."""
    market = recorded_year_market(days=days)
    payload = market["symbols"]["2883.TW"]
    payload["features"] = {"volume": [
        {"event_time": b["event_time"], "available_time": b["available_time"], "value": b["volume"]}
        for b in payload["bars"]]}
    return market


_BUILDS = [_revised_year_market, _delayed_year_market, _featured_year_market, _featured_read_year_market]


@pytest.mark.parametrize("build", _BUILDS)
def test_replay_parse_calls_stay_linear_for_revised_delayed_and_feature_bearing_payloads(monkeypatch, build):
    artifact = screen_artifact()
    artifact["parameters"].update(pool_history=60, pool_window=20, pool_liquidity=10_000_000, pool_count=2)
    calls = {"n": 0}
    original = fr._parse_timestamp_utc

    def counted(*args, **kwargs):
        calls["n"] += 1
        return original(*args, **kwargs)

    def count(days):
        market = build(days)
        calls["n"] = 0
        monkeypatch.setattr(fr, "_parse_timestamp_utc", counted)
        positions = {}
        replay_screened_views(artifact, market, market["trading_sessions"], positions)
        monkeypatch.setattr(fr, "_parse_timestamp_utc", original)
        return calls["n"]

    short, long = count(240), count(480)
    # Linear in bars plus linear in evaluated days (the first 60 days have no eligible members, so
    # 480 days evaluate 420 vs 180): about 2.3x. A per-day reparse of history grows about 3.7x.
    assert long <= 2.5 * short, (short, long)


@pytest.mark.parametrize("build", _BUILDS)
def test_replay_matches_per_day_for_revised_delayed_and_feature_bearing_payloads(build):
    artifact = screen_artifact()
    artifact["parameters"].update(pool_history=60, pool_window=20, pool_liquidity=10_000_000, pool_count=2)
    market = build(150)
    seen = assert_replay_matches_per_day(artifact, market, market["trading_sessions"][50:])
    assert seen["days"] == 100


def test_replay_mixed_bar_columns_preserves_missing_input_exclusion_and_matches_per_day():
    artifact = screen_artifact()
    artifact["strategy_logic"]["inputs"].append(
        {"name": "volume", "dataset": "tw_price_daily", "field": "volume", "availability_lag_days": 0}
    )
    artifact["strategy_logic"]["screen"]["steps"][0]["expression"] = {"ref": "volume"}
    market = recorded_market()
    del market["symbols"]["2317.TW"]["bars"][0]["volume"]
    views = evaluate_screened_views(artifact, market, "2026-09-02")
    ref = reference_screened_views(artifact, market, "2026-09-02")
    assert views == ref
    assert "2317.TW" not in views["2317.TW"]["candidate_pool_snapshot"]["members"]
    seen = assert_replay_matches_per_day(artifact, market, market["trading_sessions"][20:])
    assert seen["days"] == len(market["trading_sessions"]) - 20


def test_filer_boundary_precedes_industry_neutralization_and_preserves_legacy_pool():
    from services.registry.candidate_pool import ScreenReplay

    artifact, market = screen_artifact(), recorded_market()
    logic = artifact["strategy_logic"]
    logic["inputs"] += [
        {"name": "industry", "dataset": "tw_industry_classification", "field": "industry_code", "availability_lag_days": 0},
        {"name": "growth", "dataset": "tw_monthly_revenue", "field": "yoy", "availability_lag_days": 10},
    ]
    logic["screen"]["steps"] = [{
        "kind": "filter", "refresh": "monthly", "group_by": {"industry_input": "industry"},
        "expression": {"op": "industry_neutralize", "args": [{"ref": "growth"}]},
    }]
    market["symbols"]["0050.TW"] = copy.deepcopy(market["symbols"]["2330.TW"])
    for symbol, growth in (("2317.TW", 8), ("2330.TW", 12)):
        stamp = {"event_time": "2026-07-31", "available_time": "2026-08-15T08:00:00Z"}
        market["symbols"][symbol]["features"] = {
            "tw_industry_classification.industry_code": [{**stamp, "value": 10}],
            "tw_monthly_revenue.yoy": [{**stamp, "value": growth}],
        }
    # A persona market without a listing projection keeps the strict complete-group rule.
    assert build_candidate_pool_snapshot(artifact, market, "2026-10-02")["data_status"] == "needs_data"
    market["fundamental_universe"] = {
        "listing_date": "2026-10-02", "filers": ["2317.TW", "2330.TW"],
        "non_filers": ["0050.TW"], "unknown_symbols": [],
    }
    for replay in (None, ScreenReplay(artifact, market)):
        snapshot = build_candidate_pool_snapshot(artifact, market, "2026-10-02", replay=replay)
        assert snapshot["data_status"] == "ok"
        assert snapshot["steps"][0]["scores"] == {"2317.TW": -2, "2330.TW": 2}
        assert snapshot["members"] == ["2330.TW"]
        assert {"symbol": "0050.TW", "reason": "fundamentals_non_filer"} in snapshot["excluded"]


def test_dated_input_features_strips_unfiltered_keys_and_malformed_future_or_lagged_rows():
    from datetime import datetime, timezone
    from services.registry.candidate_pool import _dated_input_features, _features

    cutoff = datetime(2026, 5, 16, 10, tzinfo=timezone.utc)
    bars = [{"event_time": "2026-05-15T13:30:00+08:00", "available_time": "2026-05-15T18:00:00+08:00", "close": 101.0}]
    raw_features = {
        "tw_quarterly_statements.eps": [
            {"event_time": "2026-03-31", "available_time": "2026-05-16T09:00:00Z", "value": 2.5},
            # Future malformed row under the qualified key must be hidden before numeric validation.
            {"event_time": "2026-06-30", "available_time": "2026-08-15T09:00:00Z", "value": "bad"},
        ],
        "tw_monthly_revenue:yoy": [
            {"event_time": "2026-04-30", "available_time": "2026-05-05T09:00:00Z", "value": 12.0},
            # Lag-invisible malformed row: available_time <= cutoff, but event_time + 10d > cutoff.
            {"event_time": "2026-05-10", "available_time": "2026-05-11T09:00:00Z", "value": None},
        ],
        "tw_industry_classification": {
            "industry_code": [
                {"event_time": "2026-04-30", "available_time": "2026-05-01T09:00:00Z", "value": 10.0},
                {"event_time": "2026-06-01", "available_time": "2026-06-02T09:00:00Z", "value": None},
            ],
        },
        "unrelated_raw_key": [{"event_time": "2026-03-31", "available_time": "2026-05-01T09:00:00Z", "value": 99.0}],
    }
    specs = [
        {"name": "close", "dataset": "tw_quarterly_statements", "field": "eps", "availability_lag_days": 45},
        {"name": "rev_yoy", "dataset": "tw_monthly_revenue", "field": "yoy", "availability_lag_days": 10},
        {"name": "ind", "dataset": "tw_industry_classification", "field": "industry_code", "availability_lag_days": 0},
    ]
    features, closes = _features({"features": raw_features}, cutoff, bars)
    dated = _dated_input_features(specs, features, cutoff)
    # Raw unfiltered keys are never copied onto dated.
    assert "tw_monthly_revenue:yoy" not in dated
    assert "tw_industry_classification" not in dated
    assert "unrelated_raw_key" not in dated
    # Non-price input named "close" never overwrites the daily close bar series.
    assert dated["close"] == [
        {"event_time": "2026-05-15T13:30:00+08:00", "available_time": "2026-05-15T18:00:00+08:00", "value": 101.0}
    ]
    assert [r["value"] for r in dated["tw_quarterly_statements.eps"]] == [2.5]
    assert [r["value"] for r in dated["tw_monthly_revenue.yoy"]] == [12.0]
    assert [r["value"] for r in dated["tw_industry_classification.industry_code"]] == [10.0]
    env = fr.resolve_point_in_time_inputs({"inputs": specs}, closes, features=dated, decision_time=cutoff)
    assert env["close"] == (2.5,)
    assert env["rev_yoy"] == (12.0,)
    assert env["ind"] == (10.0,)


def _fundamental_replay_fixture(variant: str, *, days: int = 140):
    artifact = screen_artifact()
    artifact["parameters"].update(pool_history=60, pool_window=20, pool_liquidity=10_000_000, pool_count=2)
    logic = artifact["strategy_logic"]
    logic["inputs"] = [
        {"name": "price", "dataset": "tw_price_daily", "field": "close", "availability_lag_days": 0},
        {"name": "rev_yoy", "dataset": "tw_monthly_revenue", "field": "yoy", "availability_lag_days": 10},
        {"name": "eps_val", "dataset": "tw_quarterly_statements", "field": "eps", "availability_lag_days": 45},
    ]
    if variant == "industry_neutralize":
        logic["inputs"].append(
            {"name": "industry", "dataset": "tw_industry_classification", "field": "industry_code", "availability_lag_days": 0}
        )
        logic["screen"]["steps"] = [{
            "kind": "filter", "refresh": "monthly", "group_by": {"industry_input": "industry"},
            "expression": {"op": "industry_neutralize", "args": [{"ref": "rev_yoy"}]},
        }]
    else:
        logic["screen"]["steps"] = [
            {"kind": "filter", "refresh": "monthly",
             "expression": {"op": "gt", "args": [{"ref": "rev_yoy"}, {"const_param": "entry_z"}]}},
        ]
    logic["signal"] = {"op": "add", "args": [{"ref": "rev_yoy"}, {"ref": "eps_val"}]}
    market = recorded_year_market(days=days, symbols=("2330", "2883"))
    sessions = market["trading_sessions"]
    months = sorted({d[:7] for d in sessions})
    for idx, sym in enumerate(("2330.TW", "2883.TW")):
        rev_rows = []
        eps_rows = []
        for m_idx, ym in enumerate(months):
            yr, mo = map(int, ym.split("-"))
            ev = f"{yr}-{mo:02d}-01"
            av = f"{yr}-{mo:02d}-15T09:00:00Z"
            val = float((m_idx + 1) * (1.0 if idx == 0 else -0.5))
            if variant == "delayed" and sym == "2883.TW" and m_idx == 2:
                av = f"{yr}-{mo:02d}-28T09:00:00Z"
            rev_rows.append({"event_time": ev, "available_time": av, "value": val})
            if variant == "revised" and m_idx == 1:
                ny, nm = (yr + 1, 1) if mo == 12 else (yr, mo + 1)
                rev_rows.append({
                    "event_time": ev,
                    "available_time": f"{ny}-{nm:02d}-05T09:00:00Z",
                    "ingest_time": f"{ny}-{nm:02d}-05T10:00:00Z",
                    "value": val + 50.0,
                })
            eps_rows.append({"event_time": ev, "available_time": av, "value": float(2.0 + m_idx * 0.25)})
        if variant == "malformed_future":
            rev_rows.append({"event_time": "2027-01-31", "available_time": "2027-02-10T09:00:00Z", "value": "bad"})
        elif variant == "malformed_visible":
            rev_rows.append({"event_time": sessions[5], "available_time": sessions[15] + "T09:00:00Z", "value": None})
        feats = {
            "tw_monthly_revenue.yoy": rev_rows,
            "tw_quarterly_statements.eps": eps_rows,
        }
        if variant == "industry_neutralize":
            feats["tw_industry_classification.industry_code"] = [
                {"event_time": sessions[0], "available_time": sessions[0] + "T09:00:00Z", "value": 10.0}
            ]
        market["symbols"][sym]["features"] = feats
    return artifact, market


@pytest.mark.parametrize("variant", [
    "clean", "revised", "delayed", "malformed_future", "malformed_visible", "industry_neutralize",
])
def test_replay_step_env_supports_fundamentals_and_matches_per_day(variant):
    artifact, market = _fundamental_replay_fixture(variant)
    replay = ScreenReplay(artifact, market)
    sessions = market["trading_sessions"]
    cutoff = fr._parse_timestamp_utc(sessions[-1], is_decision_time=True)
    if variant != "malformed_visible":
        env = replay.step_env(
            replay.parsed_market()[1]["2330.TW"],
            artifact["strategy_logic"]["inputs"],
            cutoff,
        )
        assert env is not None
        assert "rev_yoy" in env and "eps_val" in env
    seen = assert_replay_matches_per_day(artifact, market, sessions[60:])
    assert seen["days"] == len(sessions) - 60


def test_fundamentals_replay_parse_calls_stay_linear(monkeypatch):
    def count(days):
        artifact, base = _fundamental_replay_fixture("clean", days=days)
        calls = {"n": 0}
        original = fr._parse_timestamp_utc

        def counted_parse(*args, **kwargs):
            calls["n"] += 1
            return original(*args, **kwargs)

        monkeypatch.setattr(fr, "_parse_timestamp_utc", counted_parse)
        try:
            replay_screened_views(artifact, base, base["trading_sessions"][60:], {})
        finally:
            monkeypatch.setattr(fr, "_parse_timestamp_utc", original)
        return calls["n"], sum(len(p["bars"]) for p in base["symbols"].values())

    # Compare 240 vs 480 sessions (evaluated days 180 -> 420 = 2.33x), matching existing replay scaling tests.
    short, short_bars = count(240)
    long, long_bars = count(480)
    assert 1.9 * short_bars <= long_bars <= 2.1 * short_bars
    assert long <= 2.5 * short, (short, long)
    assert long < 12 * long_bars, (long, long_bars)


@pytest.mark.parametrize("input_order", [("rev_a", "rev_b"), ("rev_b", "rev_a")])
def test_alias_only_sibling_inputs_never_cross_backfill_or_diverge_by_order_or_replay(input_order):
    def make_artifact(step_expr, signal_expr):
        artifact = screen_artifact()
        artifact["parameters"]["entry_z"] = 0.0
        for control in artifact["mutation_surface"]["controls"]:
            if control["parameter_key"] == "entry_z":
                control["current_value"] = 0.0
                control["allowed_range"]["min"] = min(control["allowed_range"]["min"], 0.0)
        specs = {
            "rev_a": {"name": "rev_a", "dataset": "tw_monthly_revenue", "field": "yoy", "availability_lag_days": 10},
            "rev_b": {"name": "rev_b", "dataset": "tw_monthly_revenue", "field": "yoy", "availability_lag_days": 10},
        }
        artifact["strategy_logic"]["inputs"] = [
            *artifact["strategy_logic"]["inputs"],
            specs[input_order[0]],
            specs[input_order[1]],
        ]
        artifact["strategy_logic"]["screen"]["steps"] = [
            {"kind": "filter", "refresh": "monthly", "expression": step_expr},
        ]
        artifact["strategy_logic"]["signal"] = signal_expr
        fr.validate_factor_rule_logic(
            artifact["strategy_logic"], artifact["parameters"], artifact["mutation_surface"],
        )
        return artifact

    # Subcase A: rev_a invisible at 2026-10-02 (monthly anchor 2026-10-01), rev_b visible.
    art_add = make_artifact(
        {"op": "gt", "args": [{"op": "add", "args": [{"ref": "rev_a"}, {"ref": "rev_b"}]}, {"const_param": "entry_z"}]},
        {"op": "add", "args": [{"ref": "rev_a"}, {"ref": "rev_b"}]},
    )
    market_a = recorded_market()
    for sym in ("2317.TW", "2330.TW"):
        market_a["symbols"][sym]["features"] = {
            "rev_a": [{"event_time": "2026-09-30", "available_time": "2026-10-10T10:00:00Z", "value": 12.0}],
            "rev_b": [{"event_time": "2026-08-31", "available_time": "2026-09-10T10:00:00Z", "value": 10.0}],
        }
    rev_only_logic = {
        "inputs": [i for i in art_add["strategy_logic"]["inputs"] if i["name"] in {"rev_a", "rev_b"}],
    }
    with pytest.raises(fr.FactorRuleValidationError, match="rev_a.*no visible observations"):
        fr.resolve_point_in_time_inputs(
            rev_only_logic, None,
            features=market_a["symbols"]["2330.TW"]["features"],
            decision_time="2026-10-01",
        )
    snap_ref = build_candidate_pool_snapshot(art_add, market_a, "2026-10-02", replay=None)
    snap_rep = build_candidate_pool_snapshot(art_add, market_a, "2026-10-02", replay=ScreenReplay(art_add, market_a))
    assert snap_ref == snap_rep
    assert snap_ref["members"] == []
    excl_a = {r["symbol"]: r["reason"] for r in snap_ref["excluded"]}
    assert "rev_a" in excl_a["2317.TW"] and "rev_a" in excl_a["2330.TW"]

    # Subcase B: rev_a completely absent (only rev_b supplied).
    market_b = recorded_market()
    for sym in ("2317.TW", "2330.TW"):
        market_b["symbols"][sym]["features"] = {
            "rev_b": [{"event_time": "2026-08-31", "available_time": "2026-09-10T10:00:00Z", "value": 10.0}],
        }
    snap_b_ref = build_candidate_pool_snapshot(art_add, market_b, "2026-10-02", replay=None)
    snap_b_rep = build_candidate_pool_snapshot(art_add, market_b, "2026-10-02", replay=ScreenReplay(art_add, market_b))
    assert snap_b_ref == snap_b_rep
    assert snap_b_ref["members"] == []
    excl_b = {r["symbol"]: r["reason"] for r in snap_b_ref["excluded"]}
    assert "missing_dated_input:rev_a" in excl_b["2317.TW"]
    assert "missing_dated_input:rev_a" in excl_b["2330.TW"]

    # Subcase C: both aliases visible with distinct values; gt(rev_a, rev_b) and member signal sub(rev_a, rev_b).
    art_cmp = make_artifact(
        {"op": "gt", "args": [{"ref": "rev_a"}, {"ref": "rev_b"}]},
        {"op": "sub", "args": [{"ref": "rev_a"}, {"ref": "rev_b"}]},
    )
    market_c = recorded_market()
    for sym, rev_a_val in (("2317.TW", 8.0), ("2330.TW", 12.0)):
        market_c["symbols"][sym]["features"] = {
            "rev_a": [{"event_time": "2026-08-31", "available_time": "2026-09-10T10:00:00Z", "value": rev_a_val}],
            "rev_b": [{"event_time": "2026-08-31", "available_time": "2026-09-10T10:00:00Z", "value": 10.0}],
        }
    replay_c = ScreenReplay(art_cmp, market_c)
    cutoff = fr._parse_timestamp_utc("2026-10-01", is_decision_time=True)
    assert replay_c.step_env(
        replay_c.parsed_market()[1]["2330.TW"], art_cmp["strategy_logic"]["inputs"], cutoff,
    ) is not None
    snap_c_ref = build_candidate_pool_snapshot(art_cmp, market_c, "2026-10-02", replay=None)
    snap_c_rep = build_candidate_pool_snapshot(art_cmp, market_c, "2026-10-02", replay=replay_c)
    assert snap_c_ref == snap_c_rep
    assert snap_c_ref["members"] == ["2330.TW"]
    assert snap_c_ref["steps"][0]["scores"] == {"2317.TW": 0.0, "2330.TW": 1.0}
    assert evaluate_screened_views(art_cmp, market_c, "2026-10-02") == reference_screened_views(
        art_cmp, market_c, "2026-10-02",
    )


def test_feature_cursor_breaks_equal_availability_and_ingest_ties_by_original_row_order():
    def make_artifact(step):
        artifact = screen_artifact()
        artifact["parameters"]["entry_z"] = 0.0
        artifact["parameters"]["pool_count"] = 2
        for control in artifact["mutation_surface"]["controls"]:
            if control["parameter_key"] == "entry_z":
                control["current_value"] = 0.0
                control["allowed_range"]["min"] = min(control["allowed_range"]["min"], 0.0)
        artifact["strategy_logic"]["inputs"].append(
            {"name": "rev", "dataset": "tw_monthly_revenue", "field": "yoy", "availability_lag_days": 10},
        )
        artifact["strategy_logic"]["screen"]["steps"] = [step]
        artifact["strategy_logic"]["signal"] = {"ref": "rev"}
        fr.validate_factor_rule_logic(
            artifact["strategy_logic"], artifact["parameters"], artifact["mutation_surface"],
        )
        return artifact

    # Subcase A: exact tie repro on 2026-10-02 with filter gt(rev, entry_z).
    art_filter = make_artifact({
        "kind": "filter", "refresh": "monthly",
        "expression": {"op": "gt", "args": [{"ref": "rev"}, {"const_param": "entry_z"}]},
    })
    market_a = recorded_market()
    for sym in ("2317.TW", "2330.TW"):
        market_a["symbols"][sym]["features"] = {
            "tw_monthly_revenue.yoy": [
                {"event_time": "2026-08-31", "available_time": "2026-09-10T10:00:00Z", "availability_lag_days": 20, "value": 12.0},
                {"event_time": "2026-08-31", "available_time": "2026-09-10T10:00:00Z", "availability_lag_days": 10, "value": -10.0},
            ],
        }
    replay_a = ScreenReplay(art_filter, market_a)
    cutoff_a = fr._parse_timestamp_utc("2026-10-01", is_decision_time=True)
    assert replay_a.step_env(
        replay_a.parsed_market()[1]["2330.TW"], art_filter["strategy_logic"]["inputs"], cutoff_a,
    ) is not None
    snap_a_ref = build_candidate_pool_snapshot(art_filter, market_a, "2026-10-02", replay=None)
    snap_a_rep = build_candidate_pool_snapshot(art_filter, market_a, "2026-10-02", replay=replay_a)
    assert snap_a_ref == snap_a_rep
    assert snap_a_ref["members"] == []
    assert snap_a_ref["steps"][0]["scores"] == {"2317.TW": 0.0, "2330.TW": 0.0}

    # Subcase B: cross-cutoff parity across both row orders and cursor forward/backward reset.
    row_lag20 = {"event_time": "2025-03-20", "available_time": "2025-03-31T10:00:00Z", "availability_lag_days": 20, "value": 12.0}
    row_lag10 = {"event_time": "2025-03-20", "available_time": "2025-03-31T10:00:00Z", "availability_lag_days": 10, "value": -10.0}
    art_rank = make_artifact({
        "kind": "rank", "refresh": "monthly", "side": "top",
        "count": {"const_param": "pool_count"}, "expression": {"ref": "rev"},
    })
    for rows, expected_may_score, expected_may_members in (
        ([row_lag20, row_lag10], -10.0, []),
        ([row_lag10, row_lag20], 12.0, ["2330.TW", "2883.TW"]),
    ):
        market_b = recorded_year_market(days=140, symbols=("2330", "2883"))
        for sym in ("2330.TW", "2883.TW"):
            market_b["symbols"][sym]["features"] = {"tw_monthly_revenue.yoy": copy.deepcopy(rows)}
        for art, check_filter in ((art_rank, False), (art_filter, True)):
            replay_b = ScreenReplay(art, market_b)
            # Forward (2025-04-02 -> 2025-05-02) then backward (2025-04-02) triggers _FeatureCursor._reset.
            for day in ("2025-04-02", "2025-05-02", "2025-04-02"):
                ref = build_candidate_pool_snapshot(art, market_b, day, replay=None)
                rep = build_candidate_pool_snapshot(art, market_b, day, replay=replay_b)
                assert ref == rep, (day, check_filter)
                if not check_filter:
                    expected_score = -10.0 if day == "2025-04-02" else expected_may_score
                    assert ref["steps"][0]["scores"] == {"2330.TW": expected_score, "2883.TW": expected_score}
                else:
                    expected_members = [] if day == "2025-04-02" else expected_may_members
                    assert ref["members"] == expected_members


# --- one evaluation's replays share the position-independent work ------------------------------

from services.registry.candidate_pool import screen_reuse_scope  # noqa: E402


def _replay_window(artifact, market, days, collect):
    positions = {s: {"current_direction": "FLAT", "holding_bars": 0} for s in market["symbols"]}

    def roll(_day):
        for position in positions.values():
            if position["current_direction"] != "FLAT":
                position["holding_bars"] += 1

    def after(day, views):
        collect.append((day, copy.deepcopy(views)))
        for symbol, view in views.items():
            positions[symbol] = {"current_direction": view.get("target_direction", positions[symbol]["current_direction"]),
                                 "holding_bars": view.get("holding_bars", positions[symbol]["holding_bars"])}

    replay_screened_views(artifact, market, days, positions, before_day=roll, after_day=after)


def test_replay_validates_each_distinct_artifact_once(monkeypatch):
    artifact, market = screen_artifact(), recorded_market()
    calls = {"n": 0}
    original = fr.validate_factor_rule_logic

    def counted(*args, **kwargs):
        calls["n"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(fr, "validate_factor_rule_logic", counted)
    _replay_window(artifact, market, market["trading_sessions"], [])
    # the screened artifact once, its screen-free member artifact once (per dataset): never per symbol or session
    assert calls["n"] <= 2, calls


def test_windows_inside_a_reuse_scope_equal_unscoped_replays_and_reuse_the_work(monkeypatch):
    artifact, market = screen_artifact(), recorded_market()
    days = market["trading_sessions"]
    windows = [days, days[:25], days[25:], days[10:30]]
    expected = []
    for window in windows:
        out = []
        _replay_window(artifact, copy.deepcopy(market), window, out)
        expected.append(out)

    rules = {"n": 0}
    original_prefix = fr.RuleEvalReuse.last_bar

    def counted_last_bar(self, key, compute):
        def counting():
            rules["n"] += 1
            return compute()
        return original_prefix(self, key, counting)

    monkeypatch.setattr(fr.RuleEvalReuse, "last_bar", counted_last_bar)
    scoped = []
    with screen_reuse_scope():
        for window in windows:
            out = []
            _replay_window(artifact, copy.deepcopy(market), window, out)  # equal, not identical, market
            scoped.append(out)
    assert scoped == expected
    # each (symbol, session) rule evaluation ran at most once across all four windows
    assert rules["n"] <= len(market["symbols"]) * len(days)
    assert rules["n"] < sum(len(w) for w in windows) * len(market["symbols"])


def test_reuse_scope_is_released_and_never_crosses_different_inputs():
    artifact, market = screen_artifact(), recorded_market()
    days = market["trading_sessions"][:30]
    with screen_reuse_scope():
        first = []
        _replay_window(artifact, market, days, first)
        other = copy.deepcopy(market)
        other["symbols"]["2330.TW"]["bars"][5]["close"] *= 3  # different market content: no reuse
        changed = []
        _replay_window(artifact, other, days, changed)
    fresh = []
    _replay_window(artifact, other, days, fresh)
    assert changed == fresh
    from services.registry import candidate_pool as cp
    assert cp._REUSE_SCOPE.get() is None
