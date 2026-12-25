from __future__ import annotations

from services.source_ingestion.active_universe import (
    ActiveUniverseMember,
    UniverseTier,
    UniverseTransition,
    active_universe_policy_payload,
    build_active_universe_job_fanout,
    build_active_universe_update_plan,
)
from services.source_ingestion.connector_definitions import get_connector_definition
from services.source_ingestion.source_management_models import DefinitionState


def test_unapproved_taiwan_egress_connectors_are_disabled_by_build() -> None:
    connector_ids = ("tw-yahoo-broker-top15", "tw-yahoo-stock-rss", "tw-anue-news-rss")

    for connector_id in connector_ids:
        definition = get_connector_definition(connector_id)
        assert definition is not None
        assert definition.definition_state == DefinitionState.DISABLED_BY_BUILD
        assert definition.disabled_reason


def test_active_universe_plan_limits_detail_connectors_to_core_and_candidates() -> None:
    plan = build_active_universe_update_plan(
        [
            ActiveUniverseMember(symbol="2330", tier=UniverseTier.CORE, reason="holding"),
            ActiveUniverseMember(symbol="2317", tier=UniverseTier.CANDIDATE, reason="watchlist"),
            ActiveUniverseMember(symbol="6488", tier=UniverseTier.ARCHIVE, reason="removed from research"),
        ]
    )

    broker_update = next(
        update for update in plan["connector_updates"] if update["connector_id"] == "tw-finmind-broker-daily-report"
    )
    dataset_update = next(update for update in plan["connector_updates"] if update["connector_id"] == "tw-finmind-datasets")
    tej_backfill = next(
        update for update in plan["connector_updates"] if update["connector_id"] == "tw-tej-research-datasets"
    )
    official_baseline = next(
        update for update in plan["connector_updates"] if update["connector_id"] == "tw-twse-tpex-official-market"
    )
    mops_events = next(
        update
        for update in plan["connector_updates"]
        if update["connector_id"] == "tw-mops-official-disclosures" and update["dataset"] == "tw_material_events"
    )
    mops_revenue = next(
        update
        for update in plan["connector_updates"]
        if update["connector_id"] == "tw-mops-official-disclosures" and update["dataset"] == "tw_monthly_revenue"
    )
    mops_financials = next(
        update
        for update in plan["connector_updates"]
        if update["connector_id"] == "tw-mops-official-disclosures" and update["dataset"] == "tw_financial_statement"
    )
    tdcc = next(
        update
        for update in plan["connector_updates"]
        if update["connector_id"] == "tw-tdcc-shareholding-distribution"
    )
    taifex_futures = next(
        update
        for update in plan["connector_updates"]
        if update["connector_id"] == "tw-taifex-futures-options-chip" and update["dataset"] == "taifex_futures_chip"
    )
    taifex_options = next(
        update
        for update in plan["connector_updates"]
        if update["connector_id"] == "tw-taifex-futures-options-chip" and update["dataset"] == "taifex_options_chip"
    )

    assert plan["schema_version"] == "active_universe_update_plan.v1"
    assert plan["policy_ref"] == "active_universe_scheduling_policy.v1"
    assert broker_update["symbols"] == ["2330", "2317"]
    assert broker_update["dataset"] == "tw_broker_top"
    assert broker_update["metadata"]["source_dataset"] == "TaiwanStockTradingDailyReport"
    assert dataset_update["symbols"] == ["2330", "2317"]
    assert dataset_update["dataset"] == "tw_daily_price_and_chip"
    disabled_connectors = {"tw-yahoo-stock-rss", "tw-anue-news-rss", "tw-yahoo-broker-top15"}
    assert disabled_connectors.isdisjoint(update["connector_id"] for update in plan["connector_updates"])
    assert "fallback_connector_id" not in broker_update["metadata"]
    assert tej_backfill["symbols"] == ["2330", "2317"]
    assert tej_backfill["metadata"]["purchased_table_allowlist_required"] is True
    assert tej_backfill["metadata"]["run_by_default"] is False
    assert official_baseline["symbols"] == ["2330", "2317", "6488"]
    assert official_baseline["metadata"]["archive_behavior"] == "daily_price_only"
    assert mops_events["symbols"] == ["2330", "2317", "6488"]
    assert mops_events["metadata"]["archive_behavior"] == "material_events_only"
    assert mops_events["metadata"]["normalized_target"] == "tw_material_event"
    assert mops_revenue["symbols"] == ["2330"]
    assert mops_revenue["metadata"]["normalized_target"] == "tw_monthly_revenue"
    assert mops_financials["symbols"] == ["2330"]
    assert mops_financials["metadata"]["restatement_correction_gap_report"] == "mops_restatement_correction_gap_report.v1"
    assert tdcc["symbols"] == ["2330", "2317"]
    assert tdcc["cadence"] == "weekly_after_tdcc_publication"
    assert tdcc["metadata"]["raw_storage_policy"]["compression"] == "gzip"
    assert tdcc["metadata"]["archive_behavior"] == "skip_except_repair_selected"
    assert taifex_futures["symbols"] == []
    assert taifex_futures["metadata"]["symbol_scope"] == "market_context_no_symbol_filter"
    assert taifex_futures["metadata"]["raw_storage_policy"]["retention_days"] == 2555
    assert taifex_options["symbols"] == []
    assert taifex_options["metadata"]["normalized_target"] == "taifex_options_chip"
    assert plan["summary"]["archive_detail_updates_skipped"] == ["6488"]
    assert plan["summary"]["core_count"] == 1
    assert plan["summary"]["candidate_count"] == 1
    assert plan["summary"]["archive_count"] == 1


def test_active_universe_plan_accepts_rule_overrides_and_symbol_caps() -> None:
    plan = build_active_universe_update_plan(
        [
            {"symbol": "2330", "tier": "core_universe"},
            {"symbol": "2317", "tier": "candidate_universe"},
        ],
        rules=[
            {
                "connector_id": "tw-yahoo-broker-top15",
                "dataset": "tw_broker_top",
                "eligible_tiers": ["core_universe", "candidate_universe"],
                "cadence": "daily_after_close",
                "priority": 1,
                "max_symbols_per_run": 1,
            }
        ],
    )

    assert plan["connector_updates"][0]["symbols"] == ["2330"]
    assert plan["connector_updates"][0]["symbol_count"] == 1


def test_active_universe_policy_summarizes_archive_baseline_and_detail_skip_rules() -> None:
    policy = active_universe_policy_payload()

    assert policy["schema_version"] == "active_universe_scheduling_policy.v1"
    assert {tier["tier"] for tier in policy["tiers"]} == {
        "core_universe",
        "candidate_universe",
        "archive_universe",
    }
    assert policy["transition_event_schema"]["schema_version"] == "universe_transition.v1"
    assert "tw-finmind-broker-daily-report" not in policy["summary"]["archive_baseline_connector_ids"]
    assert "tw-twse-tpex-official-market" in policy["summary"]["archive_baseline_connector_ids"]
    assert "tw-anue-news-rss" not in policy["summary"]["candidate_detail_connector_ids"]
    assert "tw-tdcc-shareholding-distribution" in policy["summary"]["candidate_detail_connector_ids"]
    assert "tw-taifex-futures-options-chip" in policy["summary"]["candidate_detail_connector_ids"]


def test_active_universe_fanout_keeps_taifex_market_context_unsymbolized() -> None:
    fanout = build_active_universe_job_fanout(
        [
            {"symbol": "2330", "tier": "core_universe"},
            {"symbol": "2317", "tier": "candidate_universe"},
            {"symbol": "6488", "tier": "archive_universe"},
        ],
        run_date="2026-06-10",
    )

    taifex_jobs = [
        job
        for job in fanout["jobs"]
        if job["connector_id"] == "tw-taifex-futures-options-chip"
        and job["dataset"] != "taifex_ssf_contracts"
    ]

    assert {job["dataset"] for job in taifex_jobs} == {"taifex_futures_chip", "taifex_options_chip", "taifex_tx_daily"}
    assert all(job["symbols"] == [] for job in taifex_jobs)
    assert all(job["symbol_count"] == 0 for job in taifex_jobs)
    assert all(job["metadata"]["symbol_scope"] == "market_context_no_symbol_filter" for job in taifex_jobs)


def test_active_universe_fanout_scopes_taifex_ssf_contracts_to_core_underlyings() -> None:
    fanout = build_active_universe_job_fanout(
        [
            {"symbol": "2330.TW", "tier": "core_universe"},
            {"symbol": "2317.TWSE", "tier": "candidate_universe"},
            {"symbol": "6488.TWO", "tier": "archive_universe"},
        ],
        run_date="2026-11-09",
    )

    [job] = [job for job in fanout["jobs"] if job["dataset"] == "taifex_ssf_contracts"]
    ssf_plan = next(
        update for update in fanout["plan"]["connector_updates"] if update["dataset"] == "taifex_ssf_contracts"
    )

    assert job["connector_id"] == "tw-taifex-futures-options-chip"
    assert job["symbols"] == ["2330"]
    assert job["contracts"] == ["2330"]
    assert ssf_plan["symbols"] == ["2330"]
    assert ssf_plan["contracts"] == ["2330"]
    assert job["eligible_tiers"] == ["core_universe"]
    assert job["metadata"]["symbol_scope"] == "active_tw_paper_persona_underlyings"
    assert job["metadata"]["normalized_target"] == "taifex_ssf_contracts"
    assert job["metadata"]["raw_storage_policy"] == {
        "compression": "gzip",
        "retention_days": 2555,
        "partition": "raw/taifex/ssf/date=YYYY-MM-DD/",
    }
    assert job["cadence"] == "daily_after_taifex_publication"


def test_active_universe_fanout_to_taifex_provider_scopes_ssf_and_preserves_chip_datasets() -> None:
    import json
    from pathlib import Path

    from services.source_ingestion.connectors.taiwan_official import TaifexDerivativesChipAdapter
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter

    fixtures = Path(__file__).resolve().parents[2] / "execution" / "lean_runtime" / "fixtures" / "taifex_20261106"
    ssf_payload = {
        name: json.loads((fixtures / f"{name}.json").read_text(encoding="utf-8"))
        for name in (
            "SingleStockFuturesMargining",
            "SingleStockFuturesETFMargining",
            "DailyMarketReportFut",
            "FinalSettlementPriceSSF",
        )
    }
    ssf_payload["stockLists"] = (fixtures / "stockLists.html").read_text(encoding="utf-8")
    futures_payload = [
        {
            "日期": "2026-11-06",
            "契約名稱": "TX",
            "身份別": "foreign_investors",
            "多方交易口數": "15000",
            "空方交易口數": "12000",
            "多空交易口數淨額": "3000",
            "多方未平倉口數": "45000",
            "空方未平倉口數": "50000",
            "多空未平倉口數淨額": "-5000",
        }
    ]
    options_payload = [
        {
            "Date": "1151106",
            "Contract": "TXO",
            "買權成交量": "100000",
            "賣權成交量": "110000",
            "買權未平倉量": "150000",
            "賣權未平倉量": "180000",
            "買賣權未平倉量比率%": "120.00",
        }
    ]

    fanout = build_active_universe_job_fanout(
        [
            {"symbol": "2317.TW", "tier": "core_universe"},
            {"symbol": "2330.TWSE", "tier": "candidate_universe"},
            {"symbol": "0050.TW", "tier": "archive_universe"},
        ],
        run_date="2026-11-09",
    )
    jobs_by_dataset = {
        job["dataset"]: job
        for job in fanout["jobs"]
        if job["connector_id"] == "tw-taifex-futures-options-chip"
    }
    assert set(jobs_by_dataset) == {
        "taifex_futures_chip", "taifex_options_chip", "taifex_ssf_contracts", "taifex_tx_daily",
    }
    assert "contracts" not in jobs_by_dataset["taifex_tx_daily"]
    assert jobs_by_dataset["taifex_tx_daily"]["symbols"] == []
    assert "contracts" not in jobs_by_dataset["taifex_futures_chip"]
    assert "contracts" not in jobs_by_dataset["taifex_options_chip"]
    assert jobs_by_dataset["taifex_ssf_contracts"]["symbols"] == ["2317"]
    assert jobs_by_dataset["taifex_ssf_contracts"]["contracts"] == ["2317"]

    adapter = TaifexDerivativesChipAdapter()
    ssf_records = execute_provider_owned_adapter(
        connector=adapter.connector(),
        fetch={
            "adapter": "TaifexDerivativesChipAdapter.records_from_payload",
            "request": {"payload": ssf_payload},
        },
        trace_id="trace-fanout-ssf",
        job_parameters=jobs_by_dataset["taifex_ssf_contracts"],
    )
    assert ssf_records
    assert {r.metadata["underlying_code"] for r in ssf_records} == {"2317"}
    assert {r.metadata["contract"] for r in ssf_records} == {"DHF"}

    csv_fixture = (
        Path(__file__).resolve().parents[2]
        / "execution"
        / "lean_runtime"
        / "fixtures"
        / "taifex_20261109"
        / "DailyMarketReportFut.csv"
    )
    ssf_csv_payload = {**ssf_payload, "DailyMarketReportFut": csv_fixture.read_bytes()}
    ssf_csv_records = execute_provider_owned_adapter(
        connector=adapter.connector(),
        fetch={
            "adapter": "TaifexDerivativesChipAdapter.records_from_payload",
            "request": {"payload": ssf_csv_payload},
        },
        trace_id="trace-fanout-ssf-csv",
        job_parameters=jobs_by_dataset["taifex_ssf_contracts"],
    )
    assert len(ssf_csv_records) == 2
    assert {r.metadata["underlying_code"] for r in ssf_csv_records} == {"2317"}
    assert {(r.metadata["contract"], r.metadata["contract_month"]) for r in ssf_csv_records} == {
        ("DHF", "202611"),
        ("DHF", "202612"),
    }
    assert not any(r.metadata["normalized_row"].get("tombstone") for r in ssf_csv_records)

    fut_records = execute_provider_owned_adapter(
        connector=adapter.connector(),
        fetch={
            "adapter": "TaifexDerivativesChipAdapter.records_from_payload",
            "request": {"payload": futures_payload},
        },
        trace_id="trace-fanout-fut",
        job_parameters=jobs_by_dataset["taifex_futures_chip"],
    )
    opt_records = execute_provider_owned_adapter(
        connector=adapter.connector(),
        fetch={
            "adapter": "TaifexDerivativesChipAdapter.records_from_payload",
            "request": {"payload": options_payload},
        },
        trace_id="trace-fanout-opt",
        job_parameters=jobs_by_dataset["taifex_options_chip"],
    )
    assert len(fut_records) == 1 and fut_records[0].metadata["dataset"] == "taifex_futures_chip"
    assert len(opt_records) == 1 and opt_records[0].metadata["dataset"] == "taifex_options_chip"


def test_taifex_ssf_contracts_selects_only_active_tw_paper_persona_underlyings_and_excludes_research_live_inactive() -> None:
    members = [
        {"symbol": "2330.TWSE", "tier": "core_universe", "mode": "paper", "status": "active", "reason": "paper-active"},
        {"symbol": "2317.TWSE", "tier": "core_universe", "mode": "research", "reason": "research-only"},
        {"symbol": "0050.TW", "tier": "core_universe", "mode": "live", "reason": "live"},
        {"symbol": "2454.TW", "tier": "core_universe", "mode": "paper", "status": "inactive", "reason": "paused"},
        {"symbol": "2881.TW", "tier": "core_universe", "metadata": {"personas": [{"mode": "research", "status": "active"}]}},
        {"symbol": "2308.TW", "tier": "candidate_universe", "mode": "paper", "status": "active"},
    ]

    plan = build_active_universe_update_plan(members)
    fanout = build_active_universe_job_fanout(members, run_date="2026-11-09")

    ssf_update = next(u for u in plan["connector_updates"] if u["dataset"] == "taifex_ssf_contracts")
    assert ssf_update["symbols"] == ["2330"]
    assert ssf_update["contracts"] == ["2330"]

    taifex_jobs = {
        job["dataset"]: job
        for job in fanout["jobs"]
        if job["connector_id"] == "tw-taifex-futures-options-chip"
    }
    assert set(taifex_jobs) == {
        "taifex_futures_chip", "taifex_options_chip", "taifex_ssf_contracts", "taifex_tx_daily",
    }
    assert taifex_jobs["taifex_ssf_contracts"]["symbols"] == ["2330"]
    assert taifex_jobs["taifex_ssf_contracts"]["contracts"] == ["2330"]
    assert taifex_jobs["taifex_futures_chip"]["symbols"] == []
    assert "contracts" not in taifex_jobs["taifex_futures_chip"]
    assert taifex_jobs["taifex_options_chip"]["symbols"] == []
    assert "contracts" not in taifex_jobs["taifex_options_chip"]


def test_taifex_ssf_contracts_resolves_governed_persona_and_binding_inputs() -> None:
    bare_core_members = [
        {"symbol": "2330.TW", "tier": "core_universe"},
        {"symbol": "2317.TWSE", "tier": "core_universe"},
        {"symbol": "0050.TW", "tier": "core_universe"},
        {"symbol": "2454.TW", "tier": "core_universe"},
    ]
    personas = [
        {"persona_id": "qinghe-2330", "symbol": "2330.TWSE", "market": "TW", "mode": "paper", "status": "active"},
        {"persona_id": "research-2317", "symbol": "2317.TWSE", "market": "TW", "mode": "research", "status": "active"},
        {"persona_id": "live-0050", "symbol": "0050.TWSE", "market": "TW", "mode": "live", "status": "active"},
        {"persona_id": "inactive-2454", "symbol": "2454.TW", "market": "TW", "mode": "paper", "status": "inactive"},
        {"persona_id": "us-paper", "symbol": "AAPL", "market": "US", "mode": "paper", "status": "active"},
    ]

    fanout = build_active_universe_job_fanout(
        bare_core_members,
        run_date="2026-11-09",
        personas=personas,
    )
    [ssf_job] = [j for j in fanout["jobs"] if j["dataset"] == "taifex_ssf_contracts"]
    assert ssf_job["symbols"] == ["2330"]
    assert ssf_job["contracts"] == ["2330"]

    # When all core members are non-paper or inactive, no taifex_ssf_contracts job is emitted,
    # while both TAIFEX market-context chip rules still emit their unsymbolized jobs.
    non_paper_fanout = build_active_universe_job_fanout(
        [
            {"symbol": "2317.TWSE", "tier": "core_universe", "mode": "research"},
            {"symbol": "0050.TW", "tier": "core_universe", "mode": "live"},
            {"symbol": "2330.TW", "tier": "core_universe", "mode": "paper", "status": "retired"},
        ],
        run_date="2026-11-09",
    )
    assert [j for j in non_paper_fanout["jobs"] if j["dataset"] == "taifex_ssf_contracts"] == []
    chip_datasets = {
        j["dataset"] for j in non_paper_fanout["jobs"] if j["connector_id"] == "tw-taifex-futures-options-chip"
    }
    assert chip_datasets == {"taifex_futures_chip", "taifex_options_chip", "taifex_tx_daily"}


def test_active_universe_fanout_routes_crypto_symbols_to_coingecko() -> None:
    fanout = build_active_universe_job_fanout(
        [
            {"symbol": "btc", "market": "CRYPTO", "tier": "core_universe"},
            {"symbol": "eth", "market": "CRYPTO", "tier": "candidate_universe"},
        ],
        run_date="2026-06-10",
    )

    job = next(job for job in fanout["jobs"] if job["connector_id"] == "crypto-coingecko-spot")

    assert job["dataset"] == "crypto_spot_ohlc_and_price"
    assert job["market"] == "CRYPTO"
    assert job["symbols"] == ["BTC", "ETH"]
    assert job["metadata"]["provider_owned_adapter"] == "CoinGeckoSpotMarketAdapter.records_from_payload"
    assert job["metadata"]["symbol_id_mapping"]["BTC"] == "bitcoin"


def test_active_universe_fanout_never_routes_us_symbols_to_yahoo() -> None:
    """The Yahoo chart connector was removed; no fanout may schedule it."""
    fanout = build_active_universe_job_fanout(
        [
            {"symbol": "AAPL", "market": "US", "tier": "core_universe"},
            {"symbol": "MSFT", "market": "US", "tier": "candidate_universe"},
            {"symbol": "IBM", "market": "US", "tier": "archive_universe"},
        ],
        run_date="2026-06-10",
    )

    connector_ids = {job["connector_id"] for job in fanout["jobs"]}
    assert "us-yahoo-daily-ohlcv" not in connector_ids
    assert "us-sec-edgar-filings" in connector_ids


def test_universe_transition_records_required_tier_change_fields() -> None:
    transition = UniverseTransition(
        symbol="2330",
        market="tw",
        from_tier=UniverseTier.CANDIDATE,
        to_tier=UniverseTier.CORE,
        reason="promoted by research queue",
        triggered_by="actor:research-orchestrator",
        effective_at="2026-06-09T09:00:00Z",
    )

    assert transition.to_dict() == {
        "symbol": "2330",
        "market": "TW",
        "from_tier": "candidate_universe",
        "to_tier": "core_universe",
        "reason": "promoted by research queue",
        "triggered_by": "actor:research-orchestrator",
        "effective_at": "2026-06-09T09:00:00Z",
        "metadata": {},
    }


def test_intraday_kbar_fanout_enforces_200_symbol_cap_and_single_session_metadata() -> None:
    from services.source_ingestion.active_universe import (
        INTRADAY_MINUTE_CONNECTOR_ID,
        INTRADAY_MINUTE_JOB_CLASS,
        INTRADAY_MINUTE_MAX_SYMBOLS_PER_SESSION,
        INTRADAY_MINUTE_RECONCILER,
        INTRADAY_MINUTE_RUNNER,
        is_intraday_minute_store_job,
    )

    members = [
        {"symbol": f"{1000 + i}", "tier": "core_universe" if i < 100 else "candidate_universe"}
        for i in range(205)
    ]
    members.append({"symbol": "9999", "tier": "archive_universe"})

    fanout = build_active_universe_job_fanout(members, run_date="2026-11-10")
    kbar_jobs = [job for job in fanout["jobs"] if job["connector_id"] == INTRADAY_MINUTE_CONNECTOR_ID]

    assert len(kbar_jobs) == 1
    job = kbar_jobs[0]
    assert job["dataset"] == "tw_price_1m"
    assert job["symbol_count"] == INTRADAY_MINUTE_MAX_SYMBOLS_PER_SESSION == 200
    assert len(job["symbols"]) == 200
    assert "9999" not in job["symbols"]
    assert job["metadata"]["job_class"] == INTRADAY_MINUTE_JOB_CLASS
    assert job["metadata"]["runner"] == INTRADAY_MINUTE_RUNNER
    assert job["metadata"]["reconciler"] == INTRADAY_MINUTE_RECONCILER
    assert job["metadata"]["session_scope"] == "single_session_post_close"
    assert job["metadata"]["hourly_request_limit"] == 4500
    assert job["metadata"]["daily_snapshot_projection"] == "excluded"
    assert is_intraday_minute_store_job(INTRADAY_MINUTE_CONNECTOR_ID, job) is True
    assert is_intraday_minute_store_job(INTRADAY_MINUTE_CONNECTOR_ID, {"payload": {"data": []}}) is False
    assert is_intraday_minute_store_job("tw-twse-tpex-official-market", {"dataset": "tw_price_daily"}) is False

    cap_skips = [
        item for item in fanout["skipped"]
        if item.get("connector_id") == INTRADAY_MINUTE_CONNECTOR_ID and item.get("reason") == "universe-cap-exceeded"
    ]
    assert [item["symbol"] for item in cap_skips] == [f"{1200 + i}" for i in range(5)]


def test_active_universe_schedule_preserves_missing_disabled_and_auth_boundaries_for_kbar(tmp_path, monkeypatch) -> None:
    import json
    from pathlib import Path
    from fastapi.testclient import TestClient

    from services.source_ingestion.connectors.base import ConnectorStatus
    from services.source_ingestion.connectors.finmind_taiwan import FinMindTaiwanKBarAdapter
    from services.source_ingestion.main import create_app
    from services.source_ingestion.runtime import SourceIngestionRuntime

    # Default live desired state remains unchanged (tw-finmind-kbar-1m is not activated by default).
    desired = json.loads(
        (Path(__file__).resolve().parents[1] / "default_desired_state.json").read_text(encoding="utf-8")
    )
    desired_connectors = {
        cid
        for persona in desired.get("personas", [])
        for req in persona.get("required_data_sources", [])
        for cid in req.get("connector_candidates", [])
    }
    assert "tw-finmind-kbar-1m" not in desired_connectors

    monkeypatch.setenv("SOURCE_INGEST_STARTUP_STAGE_LOG", "0")
    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "market"))
    rt = SourceIngestionRuntime(data_dir=tmp_path / "data")
    client = TestClient(create_app(rt))

    # 1. Missing connector config -> skipped connector-config-missing
    r_missing = client.post(
        "/api/source-ingest/active-universe/schedule",
        json={"run_date": "2026-11-10", "members": [{"symbol": "2330", "tier": "core_universe"}], "enqueue": True},
    )
    assert r_missing.status_code == 200, r_missing.text
    body_missing = r_missing.json()
    assert any(
        s.get("connector_id") == "tw-finmind-kbar-1m" and s.get("reason") == "connector-config-missing"
        for s in body_missing["skipped"]
    )
    assert body_missing["enqueued"] == []

    # 2. Disabled connector -> skipped connector-disabled
    adapter = FinMindTaiwanKBarAdapter()
    raw_fetch = dict(adapter.fetch_config())
    fetch_cfg = {k: raw_fetch[k] for k in ("mode", "adapter", "max_records", "adapter_config", "request") if k in raw_fetch}
    disabled_conn = adapter.connector()
    from dataclasses import replace
    rt.connector_store.upsert_config(replace(disabled_conn, status=ConnectorStatus.DISABLED), fetch_cfg)
    r_disabled = client.post(
        "/api/source-ingest/active-universe/schedule",
        json={"run_date": "2026-11-10", "members": [{"symbol": "2330", "tier": "core_universe"}], "enqueue": True},
    )
    assert r_disabled.status_code == 200
    assert any(
        s.get("connector_id") == "tw-finmind-kbar-1m" and s.get("reason") == "connector-disabled"
        for s in r_disabled.json()["skipped"]
    )

    # 3. Controller-owned connector without authorization -> rejected 401
    managed_conn = replace(
        adapter.connector(),
        metadata={
            **dict(adapter.connector().metadata),
            "persona_source_reconciliation": {"managed_by": "persona_source_provisioning_reconciler"},
        },
    )
    rt.connector_store.upsert_config(managed_conn, fetch_cfg)
    r_unauth = client.post(
        "/api/source-ingest/active-universe/schedule",
        json={"run_date": "2026-11-10", "members": [{"symbol": "2330", "tier": "core_universe"}], "enqueue": True},
    )
    assert r_unauth.status_code == 401

    # 4. Authorized controller-owned schedule -> enqueues one single-attempt frontier item
    r_auth = client.post(
        "/api/source-ingest/active-universe/schedule",
        json={"run_date": "2026-11-10", "members": [{"symbol": "2330", "tier": "core_universe"}], "enqueue": True},
        headers={"Authorization": f"Bearer {rt.controller_token}"},
    )
    assert r_auth.status_code == 200, r_auth.text
    enq = [item for item in r_auth.json()["enqueued"] if item["connector_id"] == "tw-finmind-kbar-1m"]
    assert len(enq) == 1
    assert enq[0]["max_attempts"] == 1
    assert enq[0]["trigger_type"] == "active_universe_scheduled"


def test_active_universe_plan_expands_only_finmind_fundamentals_and_preserves_others(tmp_path) -> None:
    from services.source_ingestion.active_universe import (
        DEFAULT_SOURCE_UPDATE_RULES,
        parse_finmind_fundamental_cursor,
        serialize_finmind_fundamental_cursor,
    )

    # Without market_data_storage_root, plan is completely unchanged and has no gate_coverage keys.
    members = [
        {"symbol": "2330.TW", "tier": "core_universe"},
        {"symbol": "2317.TWSE", "tier": "candidate_universe"},
        {"symbol": "6488.TWO", "tier": "archive_universe"},
    ]
    baseline = build_active_universe_update_plan(members)
    assert all("gate_coverage" not in entry for entry in baseline["connector_updates"])

    # With missing root, only the two FinMind fundamental connectors carry fallback gate_coverage.
    with_missing = build_active_universe_update_plan(
        members,
        market_data_storage_root=tmp_path / "missing_root",
        run_date="2026-12-22",
    )
    by_key = {(e["connector_id"], e["dataset"]): e for e in with_missing["connector_updates"]}
    base_by_key = {(e["connector_id"], e["dataset"]): e for e in baseline["connector_updates"]}
    expanded = {
        ("tw-finmind-monthly-revenue", "tw_monthly_revenue"),
        ("tw-finmind-quarterly-statements", "tw_financial_statement"),
    }
    for key, entry in by_key.items():
        if key in expanded:
            assert entry["gate_coverage"]["status"] == "fallback_active_only"
            assert entry["symbols"] == ["2330.TW", "2317.TWSE"]
        else:
            assert entry == base_by_key[key]

    # Active symbols exceeding rule batch cap are preserved across the same number of batches.
    many_members = [{"symbol": f"{2300 + i}.TWSE", "tier": "core_universe"} for i in range(15)]
    monthly_rule = next(r for r in DEFAULT_SOURCE_UPDATE_RULES if r.connector_id == "tw-finmind-monthly-revenue")
    fan_base = build_active_universe_job_fanout(many_members, rules=[monthly_rule], run_date="2026-12-22")
    fan_missing = build_active_universe_job_fanout(
        many_members,
        rules=[monthly_rule],
        run_date="2026-12-22",
        market_data_storage_root=tmp_path / "missing_root",
    )
    assert len(fan_missing["jobs"]) == len(fan_base["jobs"]) == 2
    assert [s for j in fan_missing["jobs"] for s in j["symbols"]] == [m["symbol"] for m in many_members]
    assert all(j["gate_coverage"]["reason"] == "active_exceeds_rule_batch_cap" for j in fan_missing["jobs"])

    # Cursor parse/serialize is tolerant of None/legacy strings and bounds size while keeping target members.
    assert parse_finmind_fundamental_cursor(None)["backfilled"] == []
    assert parse_finmind_fundamental_cursor("legacy-plain-wm")["backfilled"] == []
    raw = serialize_finmind_fundamental_cursor(
        {"v": 1, "start": "2022-01", "backfilled": ["1101.TW", "2330.TW", "2317.TWSE"], "maint_after": "2317.TWSE"},
        target_universe=["2330.TW"],
        max_backfilled=2,
    )
    parsed = parse_finmind_fundamental_cursor(raw)
    assert "2330.TWSE" in parsed["backfilled"]
    assert len(parsed["backfilled"]) == 2
    assert parsed["maint_after"] == "2317.TWSE"
    assert parsed["incomplete"] == {}

    # Incomplete entries survive round-trip, are dropped once backfilled, and honor max_incomplete cap.
    raw_inc = serialize_finmind_fundamental_cursor(
        {
            "v": 1,
            "start": "2022-01",
            "backfilled": ["2330.TWSE"],
            "incomplete": {
                "2330.TW": {"attempts": 2, "last_attempt_date": "2026-12-22", "reason": "no_rows"},
                "2454.TW": {
                    "attempts": 3,
                    "last_attempt_date": "2026-12-22",
                    "deferred_until": "2027-01-21",
                    "reason": "no_rows",
                },
                "2881.TWSE": {"attempts": 1, "last_attempt_date": "2026-12-20", "reason": "fetch_error"},
                "1101.TWSE": {"attempts": 1, "last_attempt_date": "2026-12-21", "reason": "no_rows"},
            },
        },
        target_universe=["2330.TWSE", "2454.TWSE"],
        max_incomplete=2,
    )
    parsed_inc = parse_finmind_fundamental_cursor(raw_inc)
    assert "2330.TWSE" not in parsed_inc["incomplete"]
    assert set(parsed_inc["incomplete"].keys()) == {"2454.TWSE", "1101.TWSE"}
    assert parsed_inc["incomplete"]["2454.TWSE"]["deferred_until"] == "2027-01-21"


def test_build_active_universe_job_fanout_reports_phase_timing() -> None:
    fanout = build_active_universe_job_fanout(
        [
            {"symbol": "2330.TW", "tier": "core_universe"},
            {"symbol": "2317.TWSE", "tier": "candidate_universe"},
        ],
        run_date="2026-12-23",
    )
    timing = fanout["phase_timing"]
    for key in ("total_ms", "plan_ms", "gate_ranking_ms"):
        assert isinstance(timing[key], float)
        assert timing[key] >= 0.0
    assert timing["ranking_cache_state"] == "not_applicable"
    assert timing["ranking_cache_hit"] is None
    assert timing["gate_ranking_fingerprint_ms"] is None
    rules_ms = timing["fanout_rules_ms"]
    assert len(rules_ms) == len(fanout["plan"]["rules"])
    for row in rules_ms:
        assert set(row) == {"connector_id", "dataset", "elapsed_ms", "job_count"}
        assert isinstance(row["elapsed_ms"], float)
        assert row["elapsed_ms"] >= 0.0


def test_filter_source_update_rules_and_fanout_connector_scoping(tmp_path: Path, monkeypatch) -> None:
    from services.source_ingestion import active_universe as au

    members = [
        {"symbol": "2330.TW", "tier": "core_universe"},
        {"symbol": "2317.TWSE", "tier": "candidate_universe"},
    ]
    filtered = au.filter_source_update_rules(
        au.DEFAULT_SOURCE_UPDATE_RULES,
        connector_ids=["tw-finmind-valuation,tw-finmind-monthly-revenue", " tw-finmind-valuation "],
    )
    assert [(r.connector_id, r.dataset) for r in filtered] == [
        ("tw-finmind-monthly-revenue", "tw_monthly_revenue"),
        ("tw-finmind-valuation", "tw_valuation_bwibbu"),
    ]

    def _forbid_ranker(*_args, **_kwargs):
        raise AssertionError("non-gate connector fanout must not call gate universe ranker")

    monkeypatch.setattr(au, "resolve_finmind_gate_filer_universe", _forbid_ranker)
    fanout = build_active_universe_job_fanout(
        members,
        rules=au.DEFAULT_SOURCE_UPDATE_RULES,
        connector_ids=["tw-finmind-valuation"],
        run_date="2026-12-23",
        market_data_storage_root=tmp_path / "unused_root",
    )
    assert [(j["connector_id"], j["dataset"]) for j in fanout["jobs"]] == [
        ("tw-finmind-valuation", "tw_valuation_bwibbu")
    ]
    assert len(fanout["phase_timing"]["fanout_rules_ms"]) == 1
    assert fanout["phase_timing"]["ranking_cache_state"] == "not_applicable"
    assert fanout["phase_timing"]["ranking_cache_hit"] is None


def test_build_active_universe_job_fanout_computes_gate_rotation_once_per_rule(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from services.source_ingestion import active_universe as au

    calls: list[tuple[str, str]] = []
    real_plan = au._plan_finmind_gate_rotation

    def _counting_plan(**kwargs):
        rule = kwargs["rule"]
        calls.append((rule.connector_id, rule.dataset))
        return real_plan(**kwargs)

    monkeypatch.setattr(au, "_plan_finmind_gate_rotation", _counting_plan)
    gate_rules = [
        r
        for r in au.DEFAULT_SOURCE_UPDATE_RULES
        if au.FINMIND_GATE_FUNDAMENTAL_CONNECTOR_DATASETS.get(r.connector_id) == r.dataset
    ]
    fanout = build_active_universe_job_fanout(
        [{"symbol": "2330.TW", "tier": "core_universe"}],
        rules=gate_rules,
        run_date="2026-12-23",
        market_data_storage_root=tmp_path / "missing_root",
    )
    assert calls == [
        ("tw-finmind-monthly-revenue", "tw_monthly_revenue"),
        ("tw-finmind-quarterly-statements", "tw_financial_statement"),
    ]
    plan_by_key = {(u["connector_id"], u["dataset"]): u for u in fanout["plan"]["connector_updates"]}
    for job in fanout["jobs"]:
        update = plan_by_key[(job["connector_id"], job["dataset"])]
        assert job["gate_coverage"] == update["gate_coverage"]
        assert job["symbols"] == update["symbols"]
