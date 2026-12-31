"""Features are read point-in-time through the governed reader; missing input makes an axis unavailable."""
from __future__ import annotations

import copy

import pandas as pd
import pytest

from services.research.regime import features as F
from services.research.tests.test_regime_research_route import DECISION_TIME, small_config, synthetic_observations

CONFIG = small_config()
OBS, _STATE, _RET = synthetic_observations(1500)


def _without(dataset, field=None):
    return [o for o in OBS if not (o["dataset"] == dataset and (field is None or o["field"] == field))]


@pytest.mark.parametrize("axis", ["volatility", "trend", "risk_appetite"])
@pytest.mark.parametrize("horizon", ["short", "medium"])
def test_axes_build_at_both_horizons(axis, horizon):
    inputs = F.BUILDERS[axis](OBS, decision_time=DECISION_TIME, horizon=horizon, config=CONFIG)
    assert inputs.available, inputs.reason
    assert inputs.frame is not None and not inputs.frame.isna().any().any()
    assert inputs.input_refs and all(r.startswith("feature://") for r in inputs.input_refs)


def test_inputs_are_listed_as_governed_dataset_refs():
    refs = F.build_risk_appetite_inputs(OBS, decision_time=DECISION_TIME, horizon="short", config=CONFIG).input_refs
    for dataset in ("tw_market_institutional_flows", "tw_market_margin_balances", "taifex_market_positions",
                    "taifex_market_put_call", "tw_market_breadth_daily", "tw_index_daily"):
        assert any(f"/{dataset}/" in r for r in refs), dataset


def test_read_goes_through_read_feature_series(monkeypatch):
    calls = []
    real = F.read_feature_series

    def spy(observations, dataset, field, **kw):
        calls.append((dataset, field))
        return real(observations, dataset, field, **kw)

    monkeypatch.setattr(F, "read_feature_series", spy)
    F.build_trend_inputs(OBS, decision_time=DECISION_TIME, horizon="short", config=CONFIG)
    assert ("tw_index_daily", "close") in calls and ("tw_market_breadth_daily", "whole_market_advancers") in calls


def test_observation_not_yet_available_is_invisible():
    late = copy.deepcopy(OBS)
    for o in late:
        if o["dataset"] == "tw_index_daily":
            o["available_time"] = "2031-01-01T00:00:00Z"  # after the decision time
    inputs = F.build_volatility_inputs(late, decision_time=DECISION_TIME, horizon="short", config=CONFIG)
    assert not inputs.available and inputs.reason == "tw_index_daily.close_missing"


@pytest.mark.parametrize("axis,drop,reason_part", [
    ("volatility", ("tw_index_daily", "close"), "tw_index_daily.close_missing"),
    ("trend", ("tw_market_breadth_daily", None), "tw_market_breadth_daily.history_missing"),
    ("risk_appetite", ("taifex_market_put_call", None), "taifex_market_put_call.open_interest_ratio"),
    ("risk_appetite", ("tw_market_margin_balances", None), "tw_market_margin_balances.margin_balance"),
])
def test_missing_input_makes_axis_unavailable_with_reason(axis, drop, reason_part):
    inputs = F.BUILDERS[axis](_without(*drop), decision_time=DECISION_TIME, horizon="short", config=CONFIG)
    assert not inputs.available and inputs.frame is None
    assert reason_part in inputs.reason


def test_short_history_is_unavailable_not_padded():
    inputs = F.build_volatility_inputs(OBS, decision_time=DECISION_TIME, horizon="short",
                                       config=small_config(min_input_sessions=2000))
    assert not inputs.available and inputs.reason == "tw_index_daily.close_history_short:1500<2000"


def test_non_finite_value_fails_the_input_closed():
    bad = copy.deepcopy(OBS)
    next(o for o in bad if o["dataset"] == "tw_index_daily")["value"] = float("nan")
    inputs = F.build_volatility_inputs(bad, decision_time=DECISION_TIME, horizon="short", config=CONFIG)
    assert not inputs.available


def test_features_are_causal():
    """The feature row at session t is unchanged when later observations are removed."""
    full = F.build_trend_inputs(OBS, decision_time=DECISION_TIME, horizon="medium", config=CONFIG).frame
    cut_day = full.index[900].date().isoformat()
    truncated_obs = [o for o in OBS if o["event_time"] <= cut_day]
    part = F.build_trend_inputs(truncated_obs, decision_time=DECISION_TIME, horizon="medium",
                                config=small_config(min_training_years=2.0)).frame
    pd.testing.assert_frame_equal(full.loc[:part.index[-1]], part, check_freq=False)


def test_medium_volatility_uses_non_overlapping_window_returns():
    short = F.build_volatility_inputs(OBS, decision_time=DECISION_TIME, horizon="short", config=CONFIG).frame
    medium = F.build_volatility_inputs(OBS, decision_time=DECISION_TIME, horizon="medium", config=CONFIG).frame
    assert len(short) == 1499 and len(medium) == 1499 // 5


def test_macro_rules_use_monitoring_score_and_leading_index_only():
    c = F.RegimeConfig()
    assert F.macro_state(30, 1.0, c) == "expansion"
    assert F.macro_state(30, -1.0, c) == "slowdown"
    assert F.macro_state(20, 0.0, c) == "slowdown"
    assert F.macro_state(12, 5.0, c) == "contraction"
    sessions, inputs = F.build_macro_inputs(OBS, decision_time=DECISION_TIME, config=c)
    assert inputs.available and {s.state for s in sessions} <= {"expansion", "slowdown", "contraction"}
    _, missing = F.build_macro_inputs(_without("tw_macro_ndc", "leading_index"), decision_time=DECISION_TIME, config=c)
    assert not missing.available and missing.reason == "tw_macro_ndc.history_missing"


def test_defaults_are_the_design_values_and_proposals_are_listed():
    c = F.RegimeConfig()
    assert dict(c.half_life_sessions) == {"short": 10, "medium": 60}
    assert c.min_training_years == 10.0 and c.refit_sessions == 122 and c.signal_delay_sessions == 1
    assert c.trend_states == 3 and c.risk_appetite_states == 2
    assert any("max_switches_per_year" in p for p in F.PROPOSALS)
    assert c.to_dict()["half_life_sessions"] == {"short": 10, "medium": 60}


# -- physical dataset resolution, NDC filtering, TAIFEX dedup, withheld flow/margin ----------------

import json  # noqa: E402
from pathlib import Path  # noqa: E402

HOSTED_PHYSICAL_DIRS = (
    "tw_index_daily",
    "tw_market_breadth_daily",
    "tw_institutional_flow",
    "tw_margin_short_balance",
    "taifex_futures_chip",
    "taifex_options_chip",
    "tw_macro_series",
)


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")


def _wrap(dataset: str, row: dict, *, available_time: str | None = None, ingest_time: str | None = None) -> dict:
    meta = {
        "dataset": dataset,
        "normalized_dataset": dataset,
        "available_time": available_time or row.get("available_time"),
        "ingest_time": ingest_time or row.get("ingest_time"),
        "normalized_row": row,
    }
    return {"source_id": "test-source", "connector_id": "test-conn", "dataset": dataset, "metadata": meta}


def _taifex_futures_session_rows(day: str, *, ingest_time: str, available_time: str, net_offset: int = 0) -> list[dict]:
    """Real TaifexDerivativesChipAdapter row shape for all 6 TX/MTX investor cells."""
    from services.source_ingestion.connectors.taiwan_official import TaifexDerivativesChipAdapter

    participants = ("外資及陸資", "投信", "自營商")
    payload = []
    for c_idx, contract in enumerate(("TX", "MTX")):
        for p_idx, p in enumerate(participants):
            net = (c_idx + 1) * 1000 + (p_idx + 1) * 100 + net_offset
            payload.append({
                "Date": day.replace("-", ""),
                "ContractCode": contract,
                "Identity": p,
                "TradingVolume(Long)": "10",
                "TradingVolume(Short)": "5",
                "TradingVolume(Net)": "5",
                "OpenInterest(Long)": str(max(net, 0) + 1000),
                "OpenInterest(Short)": str(max(-net, 0) + 1000),
                "OpenInterest(Net)": str(net),
                "available_time": available_time,
                "ingest_time": ingest_time,
            })
    return list(TaifexDerivativesChipAdapter().normalized_rows_from_payload(
        payload, dataset="taifex_futures_chip", contracts=["TX", "MTX"],
    ))


def _taifex_options_session_row(day: str, *, ingest_time: str, available_time: str,
                                vol_ratio: str = "98.66", oi_ratio: str = "57.75") -> dict:
    """Real TaifexDerivativesChipAdapter row shape for TXO put/call."""
    from services.source_ingestion.connectors.taiwan_official import TaifexDerivativesChipAdapter

    payload = [{
        "Date": day.replace("-", ""),
        "ContractCode": "TXO",
        "CallVolume": "10000",
        "PutVolume": "9866",
        "PutCallVolumeRatio%": vol_ratio,
        "CallOI": "20000",
        "PutOI": "11550",
        "PutCallOIRatio%": oi_ratio,
        "available_time": available_time,
        "ingest_time": ingest_time,
    }]
    return TaifexDerivativesChipAdapter().normalized_rows_from_payload(
        payload, dataset="taifex_options_chip", contracts=["TXO"],
    )[0]


def _macro_series_records() -> list[dict]:
    """Real macro_feature_rows output spanning NDC (3 series), CBC, and DGBAS."""
    from services.source_ingestion.connectors.base import SourceRecord
    from services.source_ingestion.connectors.collector_bundle import macro_feature_rows

    source_records = [
        SourceRecord(
            source_id="collector-tw-macro-ndc", connector_id="c-ndc", source_type="macro", title="ndc",
            content_ref="r1", trace_id="t1",
            metadata={
                "series_id": "NDC:6099:MONITORING_SCORE",
                "period_end": "2026-08",
                "value": 34,
                "metrics": {"leading_index": 101.2, "coincident_index": 99.5},
                "available_time": "2026-09-28T08:00:00Z",
                "ingest_time": "2026-09-28T08:00:00Z",
            },
        ),
        SourceRecord(
            source_id="collector-tw-macro-ndc", connector_id="c-ndc", source_type="macro", title="ndc",
            content_ref="r2", trace_id="t2",
            metadata={
                "series_id": "NDC:6099:MONITORING_SCORE",
                "period_end": "2026-09",
                "value": 36,
                "metrics": {"leading_index": 102.0, "coincident_index": 100.1},
                "available_time": "2026-10-29T08:00:00Z",
                "ingest_time": "2026-10-29T08:00:00Z",
            },
        ),
        SourceRecord(
            source_id="collector-tw-macro-cbc", connector_id="c-cbc", source_type="macro", title="cbc",
            content_ref="r3", trace_id="t3",
            metadata={
                "series_id": "CBC:BP01D01:01",
                "period_end": "2026-09-30",
                "value": 31.85,
                "available_time": "2026-10-01T08:00:00Z",
                "ingest_time": "2026-10-01T08:00:00Z",
            },
        ),
        SourceRecord(
            source_id="collector-tw-macro-dgbas", connector_id="c-dgbas", source_type="macro", title="dgbas",
            content_ref="r4", trace_id="t4",
            metadata={
                "series_id": "DGBAS_CPI_TOTAL",
                "period_end": "2026-09",
                "value": 106.1,
                "metrics": {"yoy_pct": 1.8},
                "available_time": "2026-10-10T08:00:00Z",
                "ingest_time": "2026-10-10T08:00:00Z",
            },
        ),
    ]
    rows, rejected = macro_feature_rows(source_records)
    assert not rejected
    return list(rows)


def test_hosted_physical_directories_resolve_through_catalogue_mapping(tmp_path):
    from services.source_ingestion.feature_catalogue import normalized_dataset_for
    from services.source_ingestion.market_data_storage import normalized_dataset_base

    root = tmp_path / "market_data_store"
    for d in HOSTED_PHYSICAL_DIRS:
        (root / ("keyed" if d == "tw_market_breadth_daily" else "normalized") / d).mkdir(parents=True)

    # Passing catalogue names directly misses the exact five aliased inputs.
    direct_missing = [d for d in F.REGIME_INPUT_DATASETS if not normalized_dataset_base(root, d).is_dir()]
    assert direct_missing == [
        "tw_market_institutional_flows",
        "tw_market_margin_balances",
        "taifex_market_positions",
        "taifex_market_put_call",
        "tw_macro_ndc",
    ]
    # Resolving via the single catalogue mapping finds all seven hosted directories.
    assert F.missing_input_datasets(root) == []

    # Removing any physical directory still reports the corresponding catalogue name as missing.
    for dataset in F.REGIME_INPUT_DATASETS:
        physical = normalized_dataset_base(root, normalized_dataset_for(dataset))
        physical.rmdir()
        assert F.missing_input_datasets(root) == [dataset]
        physical.mkdir()


def test_macro_ndc_reads_only_three_ndc_series_from_tw_macro_series_pit(tmp_path):
    root = tmp_path / "market_data_store"
    rows = _macro_series_records()
    _write_jsonl(
        root / "normalized" / "tw_macro_series" / "date=2026-10-29" / "run-1.jsonl",
        [_wrap("tw_macro_series", r) for r in rows],
    )
    # Re-fetch of unchanged 2026-08 NDC rows at a later timestamp must keep the earlier available_time.
    refetched = [
        {**r, "available_time": "2026-12-24T08:00:00Z", "ingest_time": "2026-12-24T08:00:00Z"}
        for r in rows if r["series_id"].startswith("ndc_") and r["event_time"] == "2026-08-31"
    ]
    _write_jsonl(
        root / "normalized" / "tw_macro_series" / "date=2026-12-24" / "run-2.jsonl",
        [_wrap("tw_macro_series", r) for r in refetched],
    )
    # Genuine revision of 2026-09 monitoring_score available only on 2026-12-28.
    sept_score = next(r for r in rows if r["series_id"] == "ndc_monitoring_score" and r["event_time"] == "2026-09-30")
    revision = {
        **sept_score, "value": 38.0,
        "available_time": "2026-12-28T08:00:00Z", "ingest_time": "2026-12-28T08:00:00Z",
    }
    _write_jsonl(
        root / "normalized" / "tw_macro_series" / "date=2026-12-28" / "run-3.jsonl",
        [_wrap("tw_macro_series", revision)],
    )

    obs, notes = F.load_governed_observations(root, decision_time="2026-12-23T10:00:00Z")
    ndc_obs = [o for o in obs if o["dataset"] == "tw_macro_ndc"]
    assert {o["entity"] for o in ndc_obs} == {"ndc_monitoring_score", "ndc_leading_index", "ndc_coincident_index"}
    assert {o["field"] for o in ndc_obs} == {"monitoring_score", "leading_index", "coincident_index"}
    assert not any(o["dataset"] in ("tw_macro_cbc", "tw_macro_dgbas") for o in obs)
    # Unchanged re-fetch preserved the original 2026-09-28 available_time (floored to 18:00 Asia/Taipei = 10:00Z).
    aug_score = next(o for o in ndc_obs if o["field"] == "monitoring_score" and o["event_time"] == "2026-08-31")
    assert aug_score["available_time"] == "2026-09-28T10:00:00Z"
    # Revision available on 2026-12-28 is retained at load for input_digest, but invisible at 2026-12-23.
    sept_at_load = [o for o in ndc_obs if o["field"] == "monitoring_score" and o["event_time"] == "2026-09-30"]
    assert [(o["available_time"], o["value"]) for o in sept_at_load] == [
        ("2026-10-29T08:00:00Z", 36.0),
        ("2026-12-28T08:00:00Z", 38.0),
    ]
    sept_series_23 = F.read_series(obs, "tw_macro_ndc", "monitoring_score", decision_time="2026-12-23T10:00:00Z")
    assert float(sept_series_23.loc[pd.Timestamp("2026-09-30")]) == 36.0
    assert notes["tw_macro_ndc"]["rows"] == 10  # 6 initial NDC + 3 refetched + 1 revision (CBC/DGBAS skipped)

    sessions, macro_inputs = F.build_macro_inputs(obs, decision_time="2026-12-23T10:00:00Z")
    assert macro_inputs.available and len(sessions) == 1
    assert sessions[-1].month == "2026-09" and sessions[-1].state == "expansion"
    assert sessions[-1].monitoring_score == 36.0

    # At 2026-12-29 the revision is visible and replaces the earlier value.
    sept_series_29 = F.read_series(obs, "tw_macro_ndc", "monitoring_score", decision_time="2026-12-29T10:00:00Z")
    assert float(sept_series_29.loc[pd.Timestamp("2026-09-30")]) == 38.0
    sessions_later, _ = F.build_macro_inputs(obs, decision_time="2026-12-29T10:00:00Z")
    assert sessions_later[-1].monitoring_score == 38.0


def test_taifex_deduplicates_per_entity_by_newest_available_ingest_time_and_withholds_conflicts(tmp_path):
    root = tmp_path / "market_data_store"

    # 2026-12-15: two versions of futures and options; newer ingest_time wins.
    _write_jsonl(
        root / "normalized" / "taifex_futures_chip" / "date=2026-12-15" / "run-1.jsonl",
        [_wrap("taifex_futures_chip", r) for r in _taifex_futures_session_rows(
            "2026-12-15", ingest_time="2026-12-15T16:30:00Z", available_time="2026-12-15T16:30:00Z", net_offset=0)],
    )
    _write_jsonl(
        root / "normalized" / "taifex_futures_chip" / "date=2026-12-16" / "run-2.jsonl",
        [_wrap("taifex_futures_chip", r) for r in _taifex_futures_session_rows(
            "2026-12-15", ingest_time="2026-12-16T08:00:00Z", available_time="2026-12-16T08:00:00Z", net_offset=50)],
    )
    _write_jsonl(
        root / "normalized" / "taifex_options_chip" / "date=2026-12-15" / "run-1.jsonl",
        [_wrap("taifex_options_chip", _taifex_options_session_row(
            "2026-12-15", ingest_time="2026-12-15T16:30:00Z", available_time="2026-12-15T16:30:00Z",
            vol_ratio="90.00", oi_ratio="50.00"))],
    )
    _write_jsonl(
        root / "normalized" / "taifex_options_chip" / "date=2026-12-16" / "run-2.jsonl",
        [_wrap("taifex_options_chip", _taifex_options_session_row(
            "2026-12-15", ingest_time="2026-12-16T08:00:00Z", available_time="2026-12-16T08:00:00Z",
            vol_ratio="98.66", oi_ratio="57.75"))],
    )

    # 2026-12-17: identical duplicate at same ingest_time collapses and completes.
    same_fut = _taifex_futures_session_rows(
        "2026-12-17", ingest_time="2026-12-17T16:30:00Z", available_time="2026-12-17T16:30:00Z")
    _write_jsonl(
        root / "normalized" / "taifex_futures_chip" / "date=2026-12-17" / "run-1.jsonl",
        [_wrap("taifex_futures_chip", r) for r in same_fut + same_fut],
    )
    same_opt = _taifex_options_session_row(
        "2026-12-17", ingest_time="2026-12-17T16:30:00Z", available_time="2026-12-17T16:30:00Z",
        vol_ratio="101.00", oi_ratio="62.00")
    _write_jsonl(
        root / "normalized" / "taifex_options_chip" / "date=2026-12-17" / "run-1.jsonl",
        [_wrap("taifex_options_chip", same_opt), _wrap("taifex_options_chip", same_opt)],
    )

    # 2026-12-18: conflicting values at the exact same ingest_time stay withheld.
    fut_a = _taifex_futures_session_rows(
        "2026-12-18", ingest_time="2026-12-18T16:30:00Z", available_time="2026-12-18T16:30:00Z", net_offset=0)
    fut_b = _taifex_futures_session_rows(
        "2026-12-18", ingest_time="2026-12-18T16:30:00Z", available_time="2026-12-18T16:30:00Z", net_offset=9)
    _write_jsonl(
        root / "normalized" / "taifex_futures_chip" / "date=2026-12-18" / "run-1.jsonl",
        [_wrap("taifex_futures_chip", r) for r in fut_a + fut_b[:1]],
    )
    opt_a = _taifex_options_session_row(
        "2026-12-18", ingest_time="2026-12-18T16:30:00Z", available_time="2026-12-18T16:30:00Z",
        vol_ratio="95.00", oi_ratio="55.00")
    opt_b = _taifex_options_session_row(
        "2026-12-18", ingest_time="2026-12-18T16:30:00Z", available_time="2026-12-18T16:30:00Z",
        vol_ratio="96.00", oi_ratio="55.00")
    _write_jsonl(
        root / "normalized" / "taifex_options_chip" / "date=2026-12-18" / "run-1.jsonl",
        [_wrap("taifex_options_chip", opt_a), _wrap("taifex_options_chip", opt_b)],
    )

    # 2026-12-14: incomplete futures session (5 of 6 cells) stays withheld.
    _write_jsonl(
        root / "normalized" / "taifex_futures_chip" / "date=2026-12-14" / "run-1.jsonl",
        [_wrap("taifex_futures_chip", r) for r in _taifex_futures_session_rows(
            "2026-12-14", ingest_time="2026-12-14T16:30:00Z", available_time="2026-12-14T16:30:00Z")[:-1]],
    )

    # At an earlier decision time (2026-12-15T20:00:00Z) the older version of 2026-12-15 is kept.
    obs_early, _ = F.load_governed_observations(root, decision_time="2026-12-15T20:00:00Z")
    early_fut = {o["field"]: o["value"] for o in obs_early
                 if o["dataset"] == "taifex_market_positions" and o["event_time"] == "2026-12-15"}
    early_opt = {o["field"]: o["value"] for o in obs_early
                 if o["dataset"] == "taifex_market_put_call" and o["event_time"] == "2026-12-15"}
    assert early_fut["tx_foreign_net_open_interest"] == 1100.0
    assert early_opt == {"volume_ratio": 90.0, "open_interest_ratio": 50.0}

    # At 2026-12-19 the corrected 2026-12-15 wins, 2026-12-17 collapses, 2026-12-18 conflicts and 2026-12-14 stay withheld.
    obs_late, notes = F.load_governed_observations(root, decision_time="2026-12-19T00:00:00Z")
    late_fut_20 = {o["field"]: o["value"] for o in obs_late
                   if o["dataset"] == "taifex_market_positions" and o["event_time"] == "2026-12-15"}
    late_opt_20 = {o["field"]: o["value"] for o in obs_late
                   if o["dataset"] == "taifex_market_put_call" and o["event_time"] == "2026-12-15"}
    assert late_fut_20["tx_foreign_net_open_interest"] == 1150.0
    assert late_opt_20 == {"volume_ratio": 98.66, "open_interest_ratio": 57.75}
    assert any(o["dataset"] == "taifex_market_positions" and o["event_time"] == "2026-12-17" for o in obs_late)
    assert any(o["dataset"] == "taifex_market_put_call" and o["event_time"] == "2026-12-17" for o in obs_late)
    assert notes["taifex_market_positions"]["withheld"]["2026-12-18"] == "duplicate_entity_rows"
    assert notes["taifex_market_positions"]["withheld"]["2026-12-14"] == "incomplete_governed_entity_set"
    assert notes["taifex_market_put_call"]["withheld"]["2026-12-18"] == "incomplete_or_duplicate_txo_market_row"


def test_taifex_digest_time_exposes_late_revision_while_preserving_session_eod(tmp_path):
    """With digest_time > decision_time, TAIFEX keeps the session EOD copy and exposes changed
    digest-visible versions while skipping unchanged re-fetches."""
    root = tmp_path / "market_data_store"

    # 2026-12-15: initial version on 12-15, changed revision on 12-17.
    _write_jsonl(
        root / "normalized" / "taifex_futures_chip" / "date=2026-12-15" / "run-1.jsonl",
        [_wrap("taifex_futures_chip", r) for r in _taifex_futures_session_rows(
            "2026-12-15", ingest_time="2026-12-15T16:30:00Z", available_time="2026-12-15T16:30:00Z", net_offset=0)],
    )
    _write_jsonl(
        root / "normalized" / "taifex_futures_chip" / "date=2026-12-17" / "run-2.jsonl",
        [_wrap("taifex_futures_chip", r) for r in _taifex_futures_session_rows(
            "2026-12-15", ingest_time="2026-12-17T08:00:00Z", available_time="2026-12-17T08:00:00Z", net_offset=50)],
    )
    # Unchanged re-fetch of futures at 12-16 must not emit an extra observation.
    _write_jsonl(
        root / "normalized" / "taifex_futures_chip" / "date=2026-12-16" / "run-1b.jsonl",
        [_wrap("taifex_futures_chip", r) for r in _taifex_futures_session_rows(
            "2026-12-15", ingest_time="2026-12-16T08:00:00Z", available_time="2026-12-16T08:00:00Z", net_offset=0)],
    )
    # Options: initial on 12-15, unchanged re-fetch on 12-16, changed revision on 12-17.
    _write_jsonl(
        root / "normalized" / "taifex_options_chip" / "date=2026-12-15" / "run-1.jsonl",
        [_wrap("taifex_options_chip", _taifex_options_session_row(
            "2026-12-15", ingest_time="2026-12-15T16:30:00Z", available_time="2026-12-15T16:30:00Z",
            vol_ratio="90.00", oi_ratio="50.00"))],
    )
    _write_jsonl(
        root / "normalized" / "taifex_options_chip" / "date=2026-12-16" / "run-1b.jsonl",
        [_wrap("taifex_options_chip", _taifex_options_session_row(
            "2026-12-15", ingest_time="2026-12-16T08:00:00Z", available_time="2026-12-16T08:00:00Z",
            vol_ratio="90.00", oi_ratio="50.00"))],
    )
    obs_unchanged, _ = F.load_governed_observations(
        root, decision_time="2026-12-15", digest_time="2026-12-16T12:00:00Z",
        datasets=("taifex_market_put_call",),
    )
    assert len(obs_unchanged) == 2  # only volume_ratio + open_interest_ratio from 12-15 EOD

    _write_jsonl(
        root / "normalized" / "taifex_options_chip" / "date=2026-12-17" / "run-2.jsonl",
        [_wrap("taifex_options_chip", _taifex_options_session_row(
            "2026-12-15", ingest_time="2026-12-17T08:00:00Z", available_time="2026-12-17T08:00:00Z",
            vol_ratio="98.66", oi_ratio="57.75"))],
    )

    obs, _ = F.load_governed_observations(
        root, decision_time="2026-12-15", digest_time="2026-12-19T00:00:00Z",
        datasets=("taifex_market_positions", "taifex_market_put_call"),
    )
    assert float(F.read_series(obs, "taifex_market_positions", "tx_foreign_net_open_interest",
                               decision_time="2026-12-15", entity="TW").iloc[-1]) == 1100.0
    assert float(F.read_series(obs, "taifex_market_positions", "tx_foreign_net_open_interest",
                               decision_time="2026-12-19", entity="TW").iloc[-1]) == 1150.0
    assert float(F.read_series(obs, "taifex_market_put_call", "open_interest_ratio",
                               decision_time="2026-12-15", entity="TW").iloc[-1]) == 50.0
    assert float(F.read_series(obs, "taifex_market_put_call", "open_interest_ratio",
                               decision_time="2026-12-19", entity="TW").iloc[-1]) == 57.75


def test_flow_and_margin_files_are_never_opened_and_recorded_withheld(tmp_path, monkeypatch):
    root = tmp_path / "market_data_store"
    for d in HOSTED_PHYSICAL_DIRS:
        (root / ("keyed" if d == "tw_market_breadth_daily" else "normalized") / d).mkdir(parents=True)
    for tree in ("normalized", "keyed"):
        for physical in ("tw_institutional_flow", "tw_margin_short_balance"):
            poison = root / tree / physical / "date=2026-12-23" / "poison.jsonl"
            poison.parent.mkdir(parents=True, exist_ok=True)
            poison.write_text("{not valid json", encoding="utf-8")

    real_open = Path.open
    opened: list[str] = []

    def spy_open(self, *args, **kwargs):
        text = str(self)
        opened.append(text)
        if "tw_institutional_flow" in text or "tw_margin_short_balance" in text:
            raise AssertionError(f"must never open flow/margin file: {text}")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", spy_open)
    obs, notes = F.load_governed_observations(root)
    assert not any("tw_institutional_flow" in p or "tw_margin_short_balance" in p for p in opened)
    for ds in ("tw_market_institutional_flows", "tw_market_margin_balances"):
        assert notes[ds]["status"] == "withheld"
        assert notes[ds]["reason"] == "full_market_session_rule_not_defined"
        assert notes[ds]["rows"] == 0 and notes[ds]["observations"] == 0
    assert not any(o["dataset"] in ("tw_market_institutional_flows", "tw_market_margin_balances") for o in obs)
    risk = F.build_risk_appetite_inputs(OBS, decision_time=DECISION_TIME, horizon="short", config=CONFIG)
    assert risk.available
    risk_no_flow = F.build_risk_appetite_inputs(
        _without("tw_market_institutional_flows"), decision_time=DECISION_TIME, horizon="short", config=CONFIG)
    assert not risk_no_flow.available and "tw_market_institutional_flows" in risk_no_flow.reason


def test_unchanged_invariants_and_fit_identity():
    import inspect
    from services.source_ingestion.feature_catalogue import market_chip_observations

    assert F.RegimeConfig().min_input_sessions == 500
    assert inspect.signature(market_chip_observations).parameters["record_cap"].default == 500
    assert len(F.RISK_APPETITE_INPUTS) == 6
    base_obs = [o for o in OBS if o["dataset"] not in ("tw_macro_ndc", "taifex_market_positions", "taifex_market_put_call")]
    for axis in ("volatility", "trend"):
        before = F.BUILDERS[axis](base_obs, decision_time=DECISION_TIME, horizon="short", config=CONFIG)
        after = F.BUILDERS[axis](OBS, decision_time=DECISION_TIME, horizon="short", config=CONFIG)
        assert before.input_refs == after.input_refs
        pd.testing.assert_frame_equal(before.frame, after.frame)


def test_tw_index_daily_counts_all_rows_but_emits_only_taiex_close(tmp_path):
    root = tmp_path / "market_data_store"
    rows = [
        {
            "dataset": "tw_index_daily", "date": "2026-12-23", "series_id": F.TAIEX_ENTITY,
            "close": 23000.0, "open": 22950.0, "high": 23050.0, "low": 22900.0,
            "available_time": "2026-12-23T12:20:00Z", "ingest_time": "2026-12-23T12:20:00Z",
        },
        {
            "dataset": "tw_index_daily", "date": "2026-12-23", "series_id": "電子類指數",
            "close": 1200.0, "open": 1190.0,
            "available_time": "2026-12-23T12:20:00Z", "ingest_time": "2026-12-23T12:20:00Z",
        },
    ]
    _write_jsonl(
        root / "normalized" / "tw_index_daily" / "date=2026-12-23" / "run-1.jsonl",
        [_wrap("tw_index_daily", r) for r in rows],
    )
    obs, notes = F.load_governed_observations(root, decision_time="2026-12-24T10:00:00Z")
    assert notes["tw_index_daily"]["rows"] == 2
    assert notes["tw_index_daily"]["observations"] == 1
    assert [(o["dataset"], o["entity"], o["field"], o["value"]) for o in obs] == [
        ("tw_index_daily", F.TAIEX_ENTITY, "close", 23000.0)
    ]


def test_series_folding_is_read_order_independent_for_reverting_corrections(tmp_path):
    """A@t1 -> B@t2 -> A@t3 must produce the exact same versions regardless of file name order."""
    import itertools

    t1 = "2026-11-01T10:00:00Z"
    t2 = "2026-11-02T10:00:00Z"
    t3 = "2026-11-03T10:00:00Z"

    def _macro_pair(score: float, ts: str) -> list[dict]:
        return [
            _wrap("tw_macro_series", {
                "dataset": "tw_macro_series", "series_id": "ndc_monitoring_score",
                "catalogue_dataset": "tw_macro_ndc", "field": "monitoring_score",
                "event_time": "2026-09-30", "value": score,
                "available_time": ts, "ingest_time": ts,
            }),
            _wrap("tw_macro_series", {
                "dataset": "tw_macro_series", "series_id": "ndc_leading_index",
                "catalogue_dataset": "tw_macro_ndc", "field": "leading_index",
                "event_time": "2026-09-30", "value": 102.0,
                "available_time": ts, "ingest_time": ts,
            }),
            _wrap("tw_macro_series", {
                "dataset": "tw_macro_series", "series_id": "ndc_monitoring_score",
                "catalogue_dataset": "tw_macro_ndc", "field": "monitoring_score",
                "event_time": "2026-08-31", "value": 30.0,
                "available_time": t1, "ingest_time": t1,
            }),
            _wrap("tw_macro_series", {
                "dataset": "tw_macro_series", "series_id": "ndc_leading_index",
                "catalogue_dataset": "tw_macro_ndc", "field": "leading_index",
                "event_time": "2026-08-31", "value": 101.0,
                "available_time": t1, "ingest_time": t1,
            }),
        ]

    def _idx(close: float, ts: str) -> list[dict]:
        return [_wrap("tw_index_daily", {
            "dataset": "tw_index_daily", "date": "2026-09-30", "series_id": F.TAIEX_ENTITY,
            "close": close, "available_time": ts, "ingest_time": ts,
        })]

    def _breadth(adv: float, ts: str) -> list[dict]:
        return [_wrap("tw_market_breadth_daily", {
            "dataset": "tw_market_breadth_daily", "market": "TW", "date": "2026-09-30",
            "whole_market_advancers": adv, "available_time": ts, "ingest_time": ts,
        })]

    macro_versions = [_macro_pair(33.0, t1), _macro_pair(35.0, t2), _macro_pair(33.0, t3)]
    idx_versions = [_idx(23000.0, t1), _idx(23100.0, t2), _idx(23000.0, t3)]
    from services.source_ingestion.daily_bars_store import keyed_dataset_store

    breadth_versions = [_breadth(500.0, t1), _breadth(520.0, t2), _breadth(500.0, t3)]

    baseline_obs = None
    for p_idx, perm in enumerate(itertools.permutations((0, 1, 2))):
        root = tmp_path / f"perm_{p_idx}"
        for f_idx, v_idx in enumerate(perm, start=1):
            fname = f"ingest-{f_idx:03d}.jsonl"
            _write_jsonl(root / "normalized" / "tw_macro_series" / "date=2026-11-01" / fname, macro_versions[v_idx])
            _write_jsonl(root / "normalized" / "tw_index_daily" / "date=2026-11-01" / fname, idx_versions[v_idx])
            keyed_dataset_store(root, "tw_market_breadth_daily").write_records(breadth_versions[v_idx])
        obs, _ = F.load_governed_observations(root)
        if baseline_obs is None:
            baseline_obs = obs
        else:
            assert obs == baseline_obs

        # Reverted value A@t3 must win at late decision times across every file order.
        macro_obs = [
            (o["available_time"], o["value"])
            for o in obs
            if o["dataset"] == "tw_macro_ndc" and o["field"] == "monitoring_score" and o["event_time"] == "2026-09-30"
        ]
        assert macro_obs == [(t1, 33.0), (t2, 35.0), (t3, 33.0)]
        idx_obs = [
            (o["available_time"], o["value"])
            for o in obs
            if o["dataset"] == "tw_index_daily" and o["field"] == "close"
        ]
        assert idx_obs == [(t1, 23000.0), (t2, 23100.0), (t3, 23000.0)]
        breadth_obs = [
            (o["available_time"], o["value"])
            for o in obs
            if o["dataset"] == "tw_market_breadth_daily" and o["field"] == "whole_market_advancers"
        ]
        assert breadth_obs == [(t1, 500.0), (t2, 520.0), (t3, 500.0)]

        # Point-in-time reads reflect A -> B -> A progression for all datasets.
        for decision, expected_macro, expected_idx, expected_b in (
            ("2026-11-01T12:00:00Z", 33.0, 23000.0, 500.0),
            ("2026-11-02T12:00:00Z", 35.0, 23100.0, 520.0),
            ("2026-11-03T12:00:00Z", 33.0, 23000.0, 500.0),
        ):
            sessions, macro_inputs = F.build_macro_inputs(obs, decision_time=decision)
            assert macro_inputs.available and sessions[-1].monitoring_score == expected_macro
            assert float(F.read_series(obs, "tw_index_daily", "close", decision_time=decision, entity=F.TAIEX_ENTITY).iloc[-1]) == expected_idx
            assert float(F.read_series(obs, "tw_market_breadth_daily", "whole_market_advancers", decision_time=decision, entity="TW").iloc[-1]) == expected_b

    # Also verify interleaved/reverse-order distinct available_time versions keep every distinct
    # timestamp in ascending order (for causal input_digest) while folding exact same-timestamp dupes.
    run_root = tmp_path / "runs"
    ts = [f"2026-11-0{i}T10:00:00Z" for i in range(1, 7)]
    runs = [
        (ts[5], 33.0, ts[5]), (ts[1], 33.0, "2026-11-02T09:00:00Z"),
        (ts[1], 33.0, ts[1]), (ts[4], 33.0, ts[4]),
        (ts[3], 35.0, ts[3]), (ts[0], 33.0, ts[0]), (ts[2], 35.0, ts[2]),
    ]
    for idx, (stamp, val, ingest) in enumerate(runs, start=1):
        _write_jsonl(
            run_root / "normalized" / "tw_macro_series" / "date=2026-11-01" / f"ingest-{idx:03d}.jsonl",
            [_wrap("tw_macro_series", {
                "dataset": "tw_macro_series", "series_id": "ndc_monitoring_score",
                "catalogue_dataset": "tw_macro_ndc", "field": "monitoring_score",
                "event_time": "2026-09-30", "value": val,
                "available_time": stamp, "ingest_time": ingest,
            })],
        )
    obs_runs, _ = F.load_governed_observations(run_root)
    assert [(o["available_time"], o["value"], o["ingest_time"]) for o in obs_runs] == [
        (ts[0], 33.0, ts[0]), (ts[1], 33.0, ts[1]), (ts[2], 35.0, ts[2]),
        (ts[3], 35.0, ts[3]), (ts[4], 33.0, ts[4]), (ts[5], 33.0, ts[5]),
    ]


def test_mi_overlap_revision_and_registry_cache(tmp_path, monkeypatch):
    from datetime import datetime, timedelta

    from services.source_ingestion.daily_bars_store import keyed_dataset_store
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter
    from services.source_ingestion.tests.test_collector_bundle_connector import (
        _BREADTH,
        _MiReplay,
        _mi_adapter,
        _mi_intake,
    )

    days = [(datetime(2026, 11, 14) + timedelta(days=i)).date().isoformat() for i in range(26)]
    writer = MarketDataStorageWriter(tmp_path)
    adapter = _mi_adapter(tmp_path, _MiReplay(days, daily=days))
    cursor = None
    for i in range(4):
        pull, _ = _mi_intake(adapter, writer, cursor, f"daily-{i}")
        cursor = pull.next_cursor
        if pull.complete:
            break
    store = keyed_dataset_store(tmp_path, _BREADTH)
    assert store.partitions() == days
    history = ["2012-01-02", "2026-11-13", *days]
    backfill = _mi_adapter(tmp_path, _MiReplay(history))
    _mi_intake(backfill, writer, run="history")
    assert store.partitions() == history
    poison = tmp_path / "normalized" / _BREADTH / "poison.jsonl"
    poison.write_text("invalid JSON")
    cache = F.NormalizedFileCache()
    reads = []
    original = F._file_inputs

    def count(path, *args):
        reads.append(path)
        yield from original(path, *args)

    monkeypatch.setattr(F, "_file_inputs", count)

    def load():
        obs, notes = F.load_governed_observations(tmp_path, datasets=[_BREADTH], file_cache=cache)
        assert len(obs) == notes[_BREADTH]["rows"] * 14
        return [(o["available_time"], o["value"]) for o in obs if o["field"] == "whole_market_advancers"]

    expected = [(d + "T06:30:00Z", 10250) for d in history]
    assert load() == expected and len(reads) == len(history)
    reads.clear()
    assert load() == expected and not reads
    # A real daily panel with a correction remains visible only from the later capture.
    correction = _MiReplay([days[-1]], daily=[days[-1]], correction=True)
    _mi_intake(_mi_adapter(tmp_path, correction), writer, run="correction")
    assert load() == expected + [("2026-12-30T07:00:00Z", 10251)] and len(reads) == 1
    reads.clear()
    _mi_intake(backfill, writer, run="history-repeat")
    assert load() == expected + [("2026-12-30T07:00:00Z", 10251)] and not reads


def test_cache_limits_deletion_and_failed_parse(tmp_path, monkeypatch):
    import gzip

    cache = F.NormalizedFileCache()
    monkeypatch.setattr(cache, "MAX_FILES", 1)
    base = tmp_path / "normalized" / "tw_macro_series"
    rows = [_wrap("tw_macro_series", row) for row in _macro_series_records()]
    first = base / "a.jsonl"
    second = base / "b.jsonl.gz"
    _write_jsonl(first, rows)
    with gzip.open(second, "wt", encoding="utf-8") as stream:
        stream.write(first.read_text(encoding="utf-8"))

    def check():
        assert F.load_governed_observations(tmp_path, file_cache=cache) == F.load_governed_observations(tmp_path)
        assert cache._bytes <= cache.MAX_BYTES and cache._count <= cache.MAX_FILES

    check()
    assert list(cache._files["tw_macro_ndc"]) == [str(first)]
    first.unlink()
    check()
    assert list(cache._files["tw_macro_ndc"]) == [str(second)]
    with gzip.open(second, "at", encoding="utf-8") as stream:
        stream.write("invalid ndc_ JSON\n")
    for _ in range(2):
        with pytest.raises(json.JSONDecodeError):
            F.load_governed_observations(tmp_path, file_cache=cache)
        assert cache._count == cache._bytes == 0
    second.unlink()
    _write_jsonl(first, rows)
    monkeypatch.setattr(cache, "MAX_BYTES", 1024)
    check()
    assert cache._count == cache._bytes == 0


def test_cache_keeps_errors_and_rechecks_taifex_cutoffs(tmp_path):
    cache = F.NormalizedFileCache()
    day = "2026-12-15"
    for offset, ts in enumerate(("2026-12-15T16:30:00Z", "2026-12-16T07:00:00Z")):
        rows = _taifex_futures_session_rows(day, available_time=ts, ingest_time=ts, net_offset=offset)
        _write_jsonl(tmp_path / "normalized" / "taifex_futures_chip" / f"run-{offset}.jsonl",
                     [_wrap("taifex_futures_chip", row) for row in rows])
    malformed = dict(dataset="tw_index_daily", date=day, series_id=F.TAIEX_ENTITY, close=23000.0)
    _write_jsonl(tmp_path / "normalized" / "tw_index_daily" / "missing-ingest.jsonl",
                 [_wrap("tw_index_daily", malformed)])
    for cutoff in ("2026-12-16", "2026-12-14", "2026-12-15"):
        args = dict(decision_time=cutoff, digest_time="2026-12-16")
        expected, notes = F.load_governed_observations(tmp_path, **args)
        assert "no ingest_time" in notes["tw_index_daily"]["error"]
        assert F.load_governed_observations(tmp_path, file_cache=cache, **args) == (expected, notes)
