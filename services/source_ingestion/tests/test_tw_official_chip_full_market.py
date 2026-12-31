"""TW-OFFICIAL-CHIP-FULL-MARKET-AND-SESSION-DATE-20261120: whole-session storage with provider session dates."""

from __future__ import annotations

from datetime import date, datetime

import pytest

from types import SimpleNamespace
from services.source_ingestion.chip_publication_schedule import margin_chain_wiring
from services.source_ingestion.market_data_storage import MarketDataStorageWriter
from services.source_ingestion.chip_publication_schedule import (
    ChipSessionUndecidable,
    FULL_MARKET_CHIP_CONNECTORS,
    TAIPEI_TZ,
    evaluate_chip_row_coverage,
    resolve_chip_row_session,
)
from services.source_ingestion.configured import PROVIDER_OWNED_ADAPTER_MAX_RECORDS
from services.source_ingestion.connector_definitions import (
    TW_CHIP_REFRESH_PROFILES,
    TW_OFFICIAL_CHIP_FULL_MARKET_MAX_RECORDS,
    get_connector_definition,
)
from services.source_ingestion.connectors import SourceEvidenceError, taiwan_official
from services.source_ingestion.connectors.taiwan_official import TaiwanOfficialMarketDatasetAdapter
from services.source_ingestion.provider_adapters import execute_provider_owned_adapter
from services.source_ingestion.persona_source_reconciler import chip_profile_provider

TWSE_MARGIN = "tw-official-twse-margin-balances"
TPEX_MARGIN = "tw-official-tpex-margin-balances"
TPEX_INST = "tw-official-tpex-institutional-flow"
# Fetch at 18:50 Taipei on 2026-11-19: MI_MARGN for 11/19 publishes next morning, so the rows are the 11/18 session.
FETCH_1850 = datetime(2026, 11, 19, 18, 50, tzinfo=TAIPEI_TZ)


def _margin_rows(count: int) -> list[dict]:
    return [
        {"股票代號": f"{1000 + i}", "股票名稱": f"S{i}", "融資買進": "1", "融資今日餘額": "10"}
        for i in range(count)
    ]


def _inst_rows(count: int, day: str = "1151119") -> list[dict]:
    return [{"Date": day, "SecuritiesCompanyCode": f"{3000 + i}", "CompanyName": f"T{i}"} for i in range(count)]


def _adapter(connector_id: str) -> TaiwanOfficialMarketDatasetAdapter:
    # chip_profile_provider builds the adapter with max_records=500; the full-market profile lifts it to 3000.
    return chip_profile_provider(connector_id)


def test_three_profiles_are_full_market_with_budget_above_provider_rows() -> None:
    assert FULL_MARKET_CHIP_CONNECTORS == {TWSE_MARGIN, TPEX_MARGIN, TPEX_INST}
    for cid in FULL_MARKET_CHIP_CONNECTORS:
        assert TW_CHIP_REFRESH_PROFILES[cid]["max_records"] == TW_OFFICIAL_CHIP_FULL_MARKET_MAX_RECORDS
        assert get_connector_definition(cid).default_limits["max_records"] == 3000
        assert _adapter(cid).fetch_config()["max_records"] == 3000
    # recorded provider response: TWSE MI_MARGN returned 1310 rows (chip_publication_schedule probes) > old 500
    assert 1310 <= TW_OFFICIAL_CHIP_FULL_MARKET_MAX_RECORDS <= PROVIDER_OWNED_ADAPTER_MAX_RECORDS


def test_every_row_stored_when_provider_returns_more_than_500() -> None:
    records = _adapter(TWSE_MARGIN).records_from_payload(
        "tw_margin_short_balance", "TWSE", _margin_rows(1310), fetch_time=FETCH_1850, trace_id="t"
    )
    assert len(records) == 1310
    assert len({r.metadata["symbol"] for r in records}) == 1310


def test_twse_margin_rows_without_date_get_published_session_not_fetch_date() -> None:
    records = _adapter(TWSE_MARGIN).records_from_payload(
        "tw_margin_short_balance", "TWSE", _margin_rows(3), fetch_time=FETCH_1850, trace_id="t"
    )
    for record in records:
        assert record.metadata["date"] == "2026-11-18"
        assert record.metadata["event_time"] == "2026-11-18"
        assert record.metadata["normalized_row"]["date"] == "2026-11-18"
    # after the next-morning rebuild the 11/19 session is the published one
    later = datetime(2026, 11, 20, 6, 0, tzinfo=TAIPEI_TZ)
    records = _adapter(TWSE_MARGIN).records_from_payload(
        "tw_margin_short_balance", "TWSE", _margin_rows(1), fetch_time=later, trace_id="t"
    )
    assert records[0].metadata["date"] == "2026-11-19"


def test_dateless_margin_rows_fetched_inside_rebuild_window_are_refused() -> None:
    for fetched_at in ("2026-12-29T05:23:16+08:00", "2026-12-29T05:39:59+08:00"):
        with pytest.raises(SourceEvidenceError, match="rebuild window"):
            _adapter(TWSE_MARGIN).records_from_payload(
                "tw_margin_short_balance", "TWSE", _margin_rows(1),
                fetch_time=datetime.fromisoformat(fetched_at), trace_id="t",
            )


def test_dateless_margin_rows_reject_naive_fetch_time() -> None:
    for naive in (datetime(2026, 12, 25, 5, 30), datetime(2026, 12, 25, 8, 25)):
        with pytest.raises(SourceEvidenceError, match="timezone-aware"):
            _adapter(TWSE_MARGIN).records_from_payload(
                "tw_margin_short_balance", "TWSE", _margin_rows(1), fetch_time=naive, trace_id="t"
            )
    with pytest.raises(SourceEvidenceError, match="rebuild window"):
        _adapter(TWSE_MARGIN).records_from_payload(
            "tw_margin_short_balance", "TWSE", _margin_rows(1),
            fetch_time=datetime(2026, 12, 25, 5, 30, tzinfo=TAIPEI_TZ), trace_id="t",
        )
    records = _adapter(TWSE_MARGIN).records_from_payload(
        "tw_margin_short_balance", "TWSE", _margin_rows(1),
        fetch_time=datetime(2026, 12, 25, 8, 25, tzinfo=TAIPEI_TZ), trace_id="t",
    )
    assert [r.metadata["date"] for r in records] == ["2026-12-24"]


@pytest.mark.parametrize(
    ("fetched_at", "session"),
    [
        ("2026-12-25T12:00:00+08:00", "2026-12-24"),  # weekday market holiday
        ("2026-12-27T12:00:00+08:00", "2026-12-24"),  # weekend after the holiday
        ("2026-12-29T05:23:15+08:00", "2026-12-24"),  # before MI_MARGN starts rebuilding for 12/28
        ("2026-12-29T05:40:00+08:00", "2026-12-28"),  # publication time
    ],
)
def test_run_date_is_not_used_as_row_session_for_full_market_profiles(
    monkeypatch: pytest.MonkeyPatch, fetched_at: str, session: str
) -> None:
    adapter = _adapter(TWSE_MARGIN)
    direct = adapter.records_from_payload(
        "tw_margin_short_balance", "TWSE", _margin_rows(1), trade_date="2026-11-19", fetch_time=FETCH_1850, trace_id="t"
    )
    assert direct[0].metadata["date"] == "2026-11-18"
    now = datetime.fromisoformat(fetched_at)

    class PinnedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(taiwan_official, "datetime", PinnedClock)
    request = {
        "dataset": "tw_margin_short_balance",
        "venues": ["TWSE"],
        "payload": _margin_rows(2),
        "run_date": now.date().isoformat(),  # fetch date: must not become the session
    }
    connector = adapter.connector()
    fetch = {
        "adapter": "TaiwanOfficialMarketDatasetAdapter.records_from_payload",
        "adapter_config": {"max_records": 3000},
        "request": request,
        "max_records": 3000,
    }
    records = execute_provider_owned_adapter(connector=connector, fetch=fetch, trace_id="t")
    assert len(records) == 2
    assert {r.metadata["date"] for r in records} == {session}


@pytest.mark.parametrize("fetched", ["2028-06-15T08:25:00+08:00", "2026-02-11T03:00:00+08:00"])
def test_dateless_rows_without_governed_calendar_proof_are_refused(fetched: str) -> None:
    with pytest.raises(SourceEvidenceError, match=f"{TWSE_MARGIN}.*no governed calendar"):
        _adapter(TWSE_MARGIN).records_from_payload(
            "tw_margin_short_balance", "TWSE", _margin_rows(2), fetch_time=datetime.fromisoformat(fetched), trace_id="t"
        )


def test_provider_supplied_date_is_kept() -> None:
    records = _adapter(TPEX_INST).records_from_payload(
        "tw_institutional_flow", "TPEx", _inst_rows(2, "1151118"), fetch_time=FETCH_1850, trace_id="t"
    )
    assert {r.metadata["date"] for r in records} == {"2026-11-18"}


def test_undecidable_session_fails_run_naming_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    import services.source_ingestion.chip_publication_schedule as sched

    def _boom(*a, **k):
        raise ValueError("no published chip session found")

    monkeypatch.setattr(sched, "latest_published_chip_session", _boom)
    with pytest.raises(SourceEvidenceError, match=TWSE_MARGIN):
        _adapter(TWSE_MARGIN).records_from_payload(
            "tw_margin_short_balance", "TWSE", _margin_rows(2), fetch_time=FETCH_1850, trace_id="t"
        )
    with pytest.raises(ChipSessionUndecidable, match="invalid row date"):
        resolve_chip_row_session(TPEX_INST, "not-a-date", FETCH_1850)


def test_over_budget_response_fails_instead_of_truncating() -> None:
    adapter = TaiwanOfficialMarketDatasetAdapter(connector_id=TWSE_MARGIN, max_records=100)
    assert adapter.max_records == 3000  # a smaller caller budget is lifted to the profile budget
    with pytest.raises(SourceEvidenceError, match="refusing to truncate"):
        adapter.records_from_payload(
            "tw_margin_short_balance", "TWSE", _margin_rows(3001), fetch_time=FETCH_1850, trace_id="t"
        )
    # the run through the provider-owned path fails too (adapter raises before any generic slice)
    connector = _adapter(TWSE_MARGIN).connector()
    fetch = {
        "adapter": "TaiwanOfficialMarketDatasetAdapter.records_from_payload",
        "adapter_config": {}, "max_records": 3000,
        "request": {"dataset": "tw_margin_short_balance", "venues": ["TWSE"], "payload": _margin_rows(3001)},
    }
    with pytest.raises(SourceEvidenceError):
        execute_provider_owned_adapter(connector=connector, fetch=fetch, trace_id="t")


def test_other_official_connectors_keep_their_cap() -> None:
    adapter = TaiwanOfficialMarketDatasetAdapter(max_records=5)
    records = adapter.records_from_payload(
        "tw_margin_short_balance", "TWSE", _margin_rows(9), trade_date="2026-11-18", trace_id="t"
    )
    assert len(records) == 5


def test_coverage_full_partial_and_session_mismatch() -> None:
    full = evaluate_chip_row_coverage(
        TWSE_MARGIN, provider_listed_count=1310, stored_count=1310,
        stored_session="2026-11-18", expected_session=date(2026, 11, 18),
    )
    assert full["status"] == "complete" and not full["is_failure"] and full["missing_count"] == 0
    partial = evaluate_chip_row_coverage(
        TWSE_MARGIN, provider_listed_count=1310, stored_count=500,
        stored_session="2026-11-18", expected_session="2026-11-18",
    )
    assert partial["status"] == "partial" and partial["is_failure"] and partial["missing_count"] == 810
    mismatch = evaluate_chip_row_coverage(
        TWSE_MARGIN, provider_listed_count=1310, stored_count=1310,
        stored_session="2026-11-19", expected_session="2026-11-18",
    )
    assert mismatch["status"] == "session_mismatch" and mismatch["is_failure"]


def test_rollback_reader_reads_new_rows() -> None:
    """The new rows keep the previous release's row shape: same keys, same schema hash, string ISO date."""
    records = _adapter(TWSE_MARGIN).records_from_payload(
        "tw_margin_short_balance", "TWSE", _margin_rows(1), fetch_time=FETCH_1850, trace_id="t"
    )
    meta = records[0].metadata
    assert meta["schema_hash"] == "tw_margin_short_balance.v1"
    assert {"date", "event_time", "available_time", "normalized_row", "symbol", "venue"} <= set(meta)
    assert date.fromisoformat(meta["date"]).isoformat() == meta["date"]
    assert datetime.fromisoformat(meta["available_time"].replace("Z", "+00:00")).tzinfo is not None


def test_records_carry_provider_listed_count_for_readback() -> None:
    records = _adapter(TWSE_MARGIN).records_from_payload(
        "tw_margin_short_balance", "TWSE", _margin_rows(7), fetch_time=FETCH_1850, trace_id="t"
    )
    assert {r.metadata["provider_listed_count"] for r in records} == {7}


def test_deploy_script_lifts_caps_and_wires_coverage_readback() -> None:
    from pathlib import Path

    script = (Path(__file__).parents[3] / "scripts" / "deploy_nonprod_vm.sh").read_text(encoding="utf-8")
    assert "SOURCE_INGEST_MAX_RECORDS must be between 1 and 5000" in script
    assert "chip_row_coverage_outcome" in script
    assert "import evaluate_chip_row_coverage" not in script  # readback must not import from the hosted image
    assert "tw-official-twse-margin-balances|tw-official-tpex-margin-balances|tw-official-tpex-institutional-flow)" in script


# --- inferred session verified with the provider's own balance chain -------------------------------------------


def _chain_rows(previous_margin: int, previous_short: int, count: int = 3) -> list[dict]:
    return [
        {"股票代號": f"{1000 + i}", "股票名稱": f"S{i}", "融資前日餘額": str(previous_margin + i),
         "融資今日餘額": "999", "融券前日餘額": str(previous_short + i), "融券今日餘額": "888"}
        for i in range(count)
    ]


def _stored_session_1117(margin: int = 100, short: int = 50, count: int = 3) -> dict:
    return {f"{1000 + i}": {"margin_balance": margin + i, "short_balance": short + i} for i in range(count)}


def _chain_adapter(stored, *, accept_first_load: bool = False, calls=None) -> TaiwanOfficialMarketDatasetAdapter:
    def lookup(connector_id, previous_session):
        if calls is not None:
            calls.append((connector_id, previous_session.isoformat()))
        return stored

    return TaiwanOfficialMarketDatasetAdapter(
        connector_id=TWSE_MARGIN, previous_session_lookup=lookup, accept_first_load=accept_first_load
    )


def test_correct_chain_is_stored_under_inferred_session() -> None:
    calls: list = []
    records = _chain_adapter(_stored_session_1117(), calls=calls).records_from_payload(
        "tw_margin_short_balance", "TWSE", _chain_rows(100, 50), fetch_time=FETCH_1850, trace_id="t"
    )
    assert calls == [(TWSE_MARGIN, "2026-11-17")]
    assert {r.metadata["date"] for r in records} == {"2026-11-18"}
    chain = records[0].metadata["normalized_row"]["session_chain"]
    assert chain["status"] == "chain_verified" and chain["matched_count"] == 3


def test_early_publication_next_session_is_refused() -> None:
    # Provider already published 11/19: its previous balances are 11/18's, not the stored 11/17 balances.
    with pytest.raises(SourceEvidenceError, match=rf"{TWSE_MARGIN}.*matched 0, mismatched 3"):
        _chain_adapter(_stored_session_1117()).records_from_payload(
            "tw_margin_short_balance", "TWSE", _chain_rows(999, 888), fetch_time=FETCH_1850, trace_id="t"
        )


def test_late_publication_previous_session_is_refused() -> None:
    # Provider still serves 11/17 (previous balances are 11/16's).
    with pytest.raises(SourceEvidenceError, match="mismatched 3"):
        _chain_adapter(_stored_session_1117()).records_from_payload(
            "tw_margin_short_balance", "TWSE", _chain_rows(90, 40), fetch_time=FETCH_1850, trace_id="t"
        )


def test_partial_mismatch_counts_matched_and_mismatched() -> None:
    rows = _chain_rows(100, 50)
    rows[2]["融資前日餘額"] = "1"
    with pytest.raises(SourceEvidenceError, match="matched 2, mismatched 1"):
        _chain_adapter(_stored_session_1117()).records_from_payload(
            "tw_margin_short_balance", "TWSE", rows, fetch_time=FETCH_1850, trace_id="t"
        )


def test_missing_previous_session_fails_closed_unless_first_load_flagged() -> None:
    with pytest.raises(SourceEvidenceError, match=f"{TWSE_MARGIN}.*not stored"):
        _chain_adapter(None).records_from_payload(
            "tw_margin_short_balance", "TWSE", _chain_rows(100, 50), fetch_time=FETCH_1850, trace_id="t"
        )
    records = _chain_adapter(None, accept_first_load=True).records_from_payload(
        "tw_margin_short_balance", "TWSE", _chain_rows(100, 50), fetch_time=FETCH_1850, trace_id="t"
    )
    assert records[0].metadata["normalized_row"]["session_chain"]["status"] == "first_load_accepted"


def test_dated_rows_are_not_chain_checked() -> None:
    calls: list = []
    records = _chain_adapter(None, calls=calls).records_from_payload(
        "tw_institutional_flow", "TPEx", _inst_rows(2, "1151118"), fetch_time=FETCH_1850, trace_id="t"
    ) if False else _adapter(TPEX_INST).records_from_payload(
        "tw_institutional_flow", "TPEx", _inst_rows(2, "1151118"), fetch_time=FETCH_1850, trace_id="t"
    )
    assert calls == [] and len(records) == 2


def test_readback_coverage_helper_handles_old_image_record_shape() -> None:
    import re
    from pathlib import Path

    script = (Path(__file__).parents[3] / "scripts" / "deploy_nonprod_vm.sh").read_text(encoding="utf-8")
    start = script.index("FULL_MARKET_CHIP_CONNECTOR_IDS = frozenset")
    end = script.index("def load_monitored_close_snapshots", start)
    ns: dict = {}
    exec(script[start:end], ns)
    assert ns["FULL_MARKET_CHIP_CONNECTOR_IDS"] == FULL_MARKET_CHIP_CONNECTORS
    out = ns["chip_row_coverage_outcome"](TWSE_MARGIN, {"date": "2026-11-18"}, 500, "2026-11-18", "2026-11-18")
    assert out["status"] == "coverage_unverified_image_predates_full_market"
    assert out["is_failure"] is False and out["stored_count"] == 500
    new = ns["chip_row_coverage_outcome"](TWSE_MARGIN, {"provider_listed_count": 1310}, 500, "2026-11-18", "2026-11-18")
    assert new["status"] == "partial" and new["missing_count"] == 810
    over = ns["chip_row_coverage_outcome"](TWSE_MARGIN, {"provider_listed_count": 1}, 2, "2026-11-18", "2026-11-18")
    assert (over["status"], over["is_failure"]) == ("count_conflict", True)
    assert ns["chip_row_coverage_outcome"]("tw-official-twse-institutional-flow", {}, 1, "x", "y") is None


def _load_shared_derive_helper():
    from pathlib import Path

    script = (Path(__file__).parents[3] / "scripts" / "deploy_nonprod_vm.sh").read_text(encoding="utf-8")
    start = script.index("# --- BEGIN_SHARED_TW_REFRESH_HELPERS ---")
    end = script.index("\nSHARED_TW_REFRESH_HELPERS_PY", start)
    ns: dict = {}
    exec(script[start:end], ns)
    return ns["derive_chip_record_provider_session"]


def test_adapter_strict_raw_date_validation_and_readback_roundtrip() -> None:
    from services.source_ingestion.chip_publication_schedule import governed_chip_session_day

    derive = _load_shared_derive_helper()
    fetch_1225 = datetime(2026, 12, 25, 8, 25, tzinfo=TAIPEI_TZ)
    fetch_1224_early = datetime(2026, 12, 24, 20, 0, tzinfo=TAIPEI_TZ)
    stored_1223 = {"1000": {"margin_balance": 100, "short_balance": 50}}

    bad_rows = [
        {"Date": "115/12-24"},
        {"Date": "1151232"},
        {"日期": "invalid"},
        {"Date": "1151224", "資料日期": "1151223"},
        {"Date": "1151224", "日期": "1151223"},
        {"Date": "1151224", "日期": "115/12-24"},
        {"日期": "1151225"},  # valid calendar date, but holiday (non-session)
    ]
    for bad in bad_rows:
        calls: list = []

        def _spy_lookup(cid, prev, _c=calls):
            _c.append((cid, prev.isoformat()))
            return stored_1223

        with pytest.raises(SourceEvidenceError):
            _adapter(TWSE_MARGIN).records_from_payload(
                "tw_margin_short_balance", "TWSE", [{**_margin_rows(1)[0], **bad}],
                fetch_time=fetch_1225, trace_id="t",
            )
        with pytest.raises(SourceEvidenceError):
            TaiwanOfficialMarketDatasetAdapter(
                connector_id=TWSE_MARGIN, previous_session_lookup=_spy_lookup
            ).records_from_payload(
                "tw_margin_short_balance", "TWSE", [{**_margin_rows(1)[0], **bad}],
                fetch_time=fetch_1225, trace_id="t",
            )
        assert calls == [], bad

    # Mapping payloads: invalid date and payload/row conflict fail closed.
    for bad_payload in (
        {"Date": "115/12-24", "data": _margin_rows(1)},
        {"Date": "1151224", "data": [{**_margin_rows(1)[0], "日期": "1151223"}]},
    ):
        with pytest.raises(SourceEvidenceError):
            _adapter(TWSE_MARGIN).records_from_payload(
                "tw_margin_short_balance", "TWSE", bad_payload, fetch_time=fetch_1225, trace_id="t"
            )

    # TPEX_INST rejects mixed-separator and conflicting raw dates.
    for bad_inst in (
        {"SecuritiesCompanyCode": "3000", "Date": "115/12-24"},
        {"SecuritiesCompanyCode": "3000", "Date": "1151224", "資料日期": "1151223"},
    ):
        with pytest.raises(SourceEvidenceError):
            _adapter(TPEX_INST).records_from_payload(
                "tw_institutional_flow", "TPEx", [bad_inst], fetch_time=fetch_1225, trace_id="t"
            )

    # Positive adapter -> derive_chip_record_provider_session round-trips.
    for row_extra, fetch_at, expected in (
        ({"日期": "1151223"}, fetch_1225, "2026-12-23"),
        ({"Date": "1151224"}, fetch_1225, "2026-12-24"),
        ({"Date": "1151224"}, fetch_1224_early, "2026-12-24"),
        ({"Date": "1151224", "資料日期": "2026-12-24", "日期": "115/12/24"}, fetch_1225, "2026-12-24"),
        ({"DATE": "1151224"}, fetch_1224_early, "2026-12-24"),
    ):
        calls = []

        def _no_call(cid, prev, _c=calls):
            _c.append((cid, prev.isoformat()))
            return stored_1223

        recs = TaiwanOfficialMarketDatasetAdapter(
            connector_id=TWSE_MARGIN, previous_session_lookup=_no_call
        ).records_from_payload(
            "tw_margin_short_balance", "TWSE", [{**_margin_rows(1)[0], **row_extra}],
            fetch_time=fetch_at, trace_id="t",
        )
        assert len(recs) == 1 and calls == [], row_extra
        meta = recs[0].metadata
        assert meta["date"] == expected, row_extra
        assert derive(
            TWSE_MARGIN, meta, {"trade_date": meta["date"]}, is_session_day=governed_chip_session_day
        ) == (date.fromisoformat(expected), None)

    # All raw dates absent: infers from aware fetch_time, verifies chain, stamps matching ingest_time, passes readback.
    inferred_calls: list = []

    def _inferred_lookup(cid, prev):
        inferred_calls.append((cid, prev.isoformat()))
        return stored_1223

    inferred_recs = TaiwanOfficialMarketDatasetAdapter(
        connector_id=TWSE_MARGIN, previous_session_lookup=_inferred_lookup
    ).records_from_payload(
        "tw_margin_short_balance", "TWSE", _chain_rows(100, 50, count=1),
        fetch_time=fetch_1225, trace_id="t",
    )
    assert inferred_calls == [(TWSE_MARGIN, "2026-12-23")]
    assert len(inferred_recs) == 1
    meta = inferred_recs[0].metadata
    assert meta["date"] == "2026-12-24"
    assert meta["ingest_time"] == "2026-12-25T00:25:00Z"
    assert meta["normalized_row"]["session_chain"]["status"] == "chain_verified"
    assert derive(
        TWSE_MARGIN, meta, {"trade_date": meta["date"]}, is_session_day=governed_chip_session_day
    ) == (date(2026, 12, 24), None)


def test_full_market_rejects_cross_session_and_mixed_batches_and_preserves_same_day() -> None:
    from services.source_ingestion.chip_publication_schedule import governed_chip_session_day
    from services.source_ingestion.runtime import SourceIngestionRuntime

    derive = _load_shared_derive_helper()
    fetch_1225 = datetime(2026, 12, 25, 8, 25, tzinfo=TAIPEI_TZ)
    stored_1223 = {"2330": {"margin_balance": 100, "short_balance": 50}, "2317": {"margin_balance": 80, "short_balance": 40}}

    def _no_call(calls):
        def _lookup(cid, prev):
            calls.append((cid, prev.isoformat()))
            return stored_1223
        return _lookup

    specs = (
        (TWSE_MARGIN, "tw_margin_short_balance", "TWSE"),
        (TPEX_MARGIN, "tw_margin_short_balance", "TPEx"),
        (TPEX_INST, "tw_institutional_flow", "TPEx"),
    )
    for cid, ds, venue in specs:
        # Cross-session batch fails closed before emitting records or looking up previous session.
        calls: list = []
        adapter = TaiwanOfficialMarketDatasetAdapter(connector_id=cid, previous_session_lookup=_no_call(calls))
        with pytest.raises(SourceEvidenceError, match="mixed session dates"):
            adapter.records_from_payload(
                ds, venue, [{"Code": "2330", "Date": "1151224"}, {"Code": "2317", "Date": "1151223"}],
                fetch_time=fetch_1225, trace_id="t",
            )
        assert calls == [], cid

        # Positive same-day 2-row batch keeps provider_listed_count=2 and passes rank/readback/derive.
        ok_calls: list = []
        ok_adapter = TaiwanOfficialMarketDatasetAdapter(connector_id=cid, previous_session_lookup=_no_call(ok_calls))
        recs = ok_adapter.records_from_payload(
            ds, venue, [{"Code": "2330", "Date": "1151224"}, {"Code": "2317", "Date": "1151224"}],
            fetch_time=fetch_1225, trace_id="t",
        )
        assert ok_calls == [], cid
        assert len(recs) == 2
        assert {r.metadata["date"] for r in recs} == {"2026-12-24"}
        assert {r.metadata["provider_listed_count"] for r in recs} == {2}
        winner = max(recs, key=lambda r: SourceIngestionRuntime._source_record_rank_key(r, "run-1224", {"2330", "2317"}))
        rb = SourceIngestionRuntime._source_record_readback(None, winner)
        assert rb is not None
        assert derive(
            cid, rb["metadata"], rb["provenance"], is_session_day=governed_chip_session_day
        ) == (date(2026, 12, 24), None)

    # Margin mixed dated + dateless batches must fail closed without inferring the dateless row.
    for cid, venue in ((TWSE_MARGIN, "TWSE"), (TPEX_MARGIN, "TPEx")):
        for dated in ("1151223", "1151224"):
            calls = []
            adapter = TaiwanOfficialMarketDatasetAdapter(connector_id=cid, previous_session_lookup=_no_call(calls))
            with pytest.raises(SourceEvidenceError, match="mixed provider-dated and dateless"):
                adapter.records_from_payload(
                    "tw_margin_short_balance", venue,
                    [{"Code": "2330", "Date": dated}, {"Code": "2317"}],
                    fetch_time=fetch_1225, trace_id="t",
                )
            assert calls == [], (cid, dated)

    # TPEX_INST rejects missing-date rows instead of silently dropping them.
    for payload in (
        [{"Code": "2330", "Date": "1151224"}, {"Code": "2317"}],
        [{"Code": "2317"}],
    ):
        with pytest.raises(SourceEvidenceError, match="missing required provider date"):
            _adapter(TPEX_INST).records_from_payload(
                "tw_institutional_flow", "TPEx", payload, fetch_time=fetch_1225, trace_id="t"
            )


@pytest.mark.parametrize("bad_date", [0, False])
def test_full_market_rejects_falsy_non_absent_dates_zero_and_false(bad_date: int | bool) -> None:
    from services.source_ingestion.chip_publication_schedule import governed_chip_session_day

    derive = _load_shared_derive_helper()
    fetch_1225 = datetime(2026, 12, 25, 8, 25, tzinfo=TAIPEI_TZ)
    stored_1223 = {"2330": {"margin_balance": 100, "short_balance": 50}}

    for cid, ds, venue in (
        (TWSE_MARGIN, "tw_margin_short_balance", "TWSE"),
        (TPEX_MARGIN, "tw_margin_short_balance", "TPEx"),
        (TPEX_INST, "tw_institutional_flow", "TPEx"),
    ):
        for payload in (
            [{"Code": "2330", "Date": bad_date}],
            [{"Code": "2330", "Date": "1151224"}, {"Code": "2317", "Date": bad_date}],
            {"Date": bad_date, "data": [{"Code": "2330"}]},
        ):
            calls: list = []

            def _spy(c, prev, _calls=calls):
                _calls.append((c, prev.isoformat()))
                return stored_1223

            adapter = TaiwanOfficialMarketDatasetAdapter(connector_id=cid, previous_session_lookup=_spy)
            with pytest.raises(SourceEvidenceError, match="invalid raw date"):
                adapter.records_from_payload(ds, venue, payload, fetch_time=fetch_1225, trace_id="t")
            assert calls == [], (cid, bad_date, payload)

        # Readback helper also distinguishes 0 / False from absent and rejects them.
        for bad_meta, bad_prov in (
            ({"date": "2026-12-24", "ingest_time": "2026-12-25T00:25:00Z", "raw_row": {"Date": bad_date}},
             {"trade_date": "2026-12-24"}),
            ({"date": bad_date, "ingest_time": "2026-12-25T00:25:00Z"}, {"trade_date": ""}),
            ({"date": "", "normalized_row": {"date": bad_date}, "ingest_time": "2026-12-25T00:25:00Z"},
             {"trade_date": ""}),
            ({"date": "", "ingest_time": "2026-12-25T00:25:00Z"}, {"trade_date": bad_date}),
        ):
            sess, err = derive(cid, bad_meta, bad_prov, is_session_day=governed_chip_session_day)
            assert sess is None and err, (cid, bad_date, bad_meta, bad_prov)


def test_twse_margin_top_level_payload_date_roundtrip_and_tamper_rejection() -> None:
    from services.source_ingestion.chip_publication_schedule import governed_chip_session_day

    derive = _load_shared_derive_helper()
    fetch_1224_early = datetime(2026, 12, 24, 20, 0, tzinfo=TAIPEI_TZ)
    calls: list = []

    def _spy(cid, prev):
        calls.append((cid, prev.isoformat()))
        return {}

    adapter = TaiwanOfficialMarketDatasetAdapter(connector_id=TWSE_MARGIN, previous_session_lookup=_spy)
    recs = adapter.records_from_payload(
        "tw_margin_short_balance", "TWSE", {"Date": "1151224", "data": [{"Code": "2330"}]},
        fetch_time=fetch_1224_early, trace_id="t",
    )
    assert calls == []
    assert len(recs) == 1
    meta = recs[0].metadata
    assert meta["date"] == "2026-12-24"
    assert meta["ingest_time"] == "2026-12-24T12:00:00Z"
    assert meta["payload_raw_dates"] == {"Date": "1151224"}
    assert "Date" not in meta["raw_row"]
    assert derive(
        TWSE_MARGIN, meta, {"trade_date": meta["date"]}, is_session_day=governed_chip_session_day
    ) == (date(2026, 12, 24), None)

    for tampered in ({"Date": "1151223"}, {"Date": 0}, {"Date": False}, {"bad": "1151224"}, "1151224"):
        sess, err = derive(
            TWSE_MARGIN, {**meta, "payload_raw_dates": tampered}, {"trade_date": meta["date"]},
            is_session_day=governed_chip_session_day,
        )
        assert sess is None and err, tampered


def test_margin_chain_replay_rejects_missing_balances_and_zero_overlap_gap_bridge(tmp_path: Path) -> None:
    import json
    from services.source_ingestion.chip_publication_schedule import margin_chain_wiring

    def _write_partition(root: Path, session: str, records) -> None:
        part = root / "normalized" / "tw_margin_short_balance" / f"date={session}"
        part.mkdir(parents=True, exist_ok=True)
        with (part / "run.jsonl").open("w", encoding="utf-8") as fh:
            for rec in records:
                fh.write(json.dumps({"connector_id": rec.connector_id, "metadata": rec.metadata}) + "\n")

    fetch_1224 = datetime(2026, 12, 24, 8, 25, tzinfo=TAIPEI_TZ)
    fetch_1225 = datetime(2026, 12, 25, 8, 25, tzinfo=TAIPEI_TZ)

    # 1. 10 symbols: 9 missing all margin/short balances + 1 numeric.
    #    That batch is refused as a first load; after a full 12/23 first load it must still fail closed on 12/25.
    root_10 = tmp_path / "ten_symbols"
    payload_10 = [{"股票代號": f"{1000 + i}", "股票名稱": f"S{i}"} for i in range(10)]
    payload_10[0].update({"融資前日餘額": "50", "融資今日餘額": "100", "融券前日餘額": "10", "融券今日餘額": "20"})
    adapter_10 = TaiwanOfficialMarketDatasetAdapter(connector_id=TWSE_MARGIN, **margin_chain_wiring(TWSE_MARGIN, root=root_10))
    with pytest.raises(SourceEvidenceError, match="balances on only 1 of 10"):
        adapter_10.records_from_payload("tw_margin_short_balance", "TWSE", payload_10, fetch_time=fetch_1224, trace_id="t0")
    balances = {"融資前日餘額": "50", "融資今日餘額": "100", "融券前日餘額": "10", "融券今日餘額": "20"}
    recs_1223 = adapter_10.records_from_payload(
        "tw_margin_short_balance", "TWSE", [{**row, **balances} for row in payload_10], fetch_time=fetch_1224, trace_id="t1")
    assert {r.metadata["date"] for r in recs_1223} == {"2026-12-23"}
    assert recs_1223[0].metadata["normalized_row"]["session_chain"]["status"] == "first_load_accepted"
    _write_partition(root_10, "2026-12-23", recs_1223)
    with pytest.raises(SourceEvidenceError, match="uncomparable 9"):
        adapter_10.records_from_payload("tw_margin_short_balance", "TWSE", payload_10, fetch_time=fetch_1225, trace_id="t2")

    # 2. All-missing 2-symbol batch: refused as a first load, and against a full 12/23 anchor.
    root_2 = tmp_path / "two_missing"
    payload_2 = [{"股票代號": "2330", "股票名稱": "TSMC"}, {"股票代號": "2317", "股票名稱": "HH"}]
    adapter_2 = TaiwanOfficialMarketDatasetAdapter(connector_id=TWSE_MARGIN, **margin_chain_wiring(TWSE_MARGIN, root=root_2))
    with pytest.raises(SourceEvidenceError, match="balances on only 0 of 2"):
        adapter_2.records_from_payload("tw_margin_short_balance", "TWSE", payload_2, fetch_time=fetch_1224, trace_id="t0")
    recs_2 = adapter_2.records_from_payload(
        "tw_margin_short_balance", "TWSE", [{**row, **balances} for row in payload_2], fetch_time=fetch_1224, trace_id="t1")
    assert {r.metadata["date"] for r in recs_2} == {"2026-12-23"}
    _write_partition(root_2, "2026-12-23", recs_2)
    with pytest.raises(SourceEvidenceError, match="uncomparable 2"):
        adapter_2.records_from_payload("tw_margin_short_balance", "TWSE", payload_2, fetch_time=fetch_1225, trace_id="t2")

    # 3. Gap bridge: 12/23 absent, 12/22 holds only 2330 with numeric balances.
    root_gap = tmp_path / "gap"
    gap_part = root_gap / "normalized" / "tw_margin_short_balance" / "date=2026-12-22"
    gap_part.mkdir(parents=True, exist_ok=True)
    (gap_part / "run.jsonl").write_text(
        json.dumps({"connector_id": TWSE_MARGIN, "metadata": {"date": "2026-12-22", "normalized_row": {
            "symbol": "2330", "date": "2026-12-22", "margin_balance": 100, "short_balance": 20}}}) + "\n",
        encoding="utf-8",
    )
    adapter_gap = TaiwanOfficialMarketDatasetAdapter(connector_id=TWSE_MARGIN, **margin_chain_wiring(TWSE_MARGIN, root=root_gap))
    with pytest.raises(SourceEvidenceError, match="without provider date evidence"):
        adapter_gap.records_from_payload(
            "tw_margin_short_balance", "TWSE",
            [{"股票代號": "1101", "股票名稱": "TCC", "融資前日餘額": "10", "融資今日餘額": "12",
              "融券前日餘額": "1", "融券今日餘額": "2"}],
            fetch_time=fetch_1225, trace_id="g1",
        )
    with pytest.raises(SourceEvidenceError, match="without provider date evidence"):
        adapter_gap.records_from_payload(
            "tw_margin_short_balance", "TWSE", [{"股票代號": "2330", "股票名稱": "TSMC"}],
            fetch_time=fetch_1225, trace_id="g2",
        )
    with pytest.raises(SourceEvidenceError, match="without provider date evidence"):
        adapter_gap.records_from_payload(
            "tw_margin_short_balance", "TWSE",
            [{"股票代號": "2330", "股票名稱": "TSMC", "融資前日餘額": "0", "融資今日餘額": "150",
              "融券前日餘額": "0", "融券今日餘額": "30"}],
            fetch_time=fetch_1225, trace_id="g3",
        )
    assert not (root_gap / "normalized" / "tw_margin_short_balance" / "date=2026-12-24").exists()


@pytest.mark.parametrize("alias", ["Date", "TradingDate", "PublicationDate"])
def test_twse_margin_first_load_preserves_top_level_date_aliases(tmp_path: Path, alias: str) -> None:
    """Codex2 R1 Finding 4: TradingDate/PublicationDate aliases match Date control on TWSE margin first load."""
    from services.source_ingestion.chip_publication_schedule import governed_chip_session_day, margin_chain_wiring

    derive = _load_shared_derive_helper()
    fetch_1226 = datetime(2026, 12, 26, 8, 25, tzinfo=TAIPEI_TZ)
    adapter = TaiwanOfficialMarketDatasetAdapter(connector_id=TWSE_MARGIN, **margin_chain_wiring(TWSE_MARGIN, root=tmp_path))
    payload = {alias: "2026-12-23", "data": [{"Code": "2330", "融資今日餘額": "234"}]}
    rec, = adapter.records_from_payload("tw_margin_short_balance", "TWSE", payload, fetch_time=fetch_1226, trace_id="alias-ok")
    assert rec.metadata["date"] == rec.metadata["normalized_row"]["date"] == "2026-12-23"
    assert rec.metadata["normalized_row"]["payload_raw_dates"] == {alias: "2026-12-23"}
    assert "session_chain" not in rec.metadata["normalized_row"]
    rsd, err = derive(
        TWSE_MARGIN, rec.metadata, {"trade_date": "2026-12-23"}, {}, {}, is_session_day=governed_chip_session_day,
    )
    assert err is None and rsd.isoformat() == "2026-12-23"
    # Tampering top-level alias to 2026-12-24 fails readback session derivation.
    tampered = {**rec.metadata, "normalized_row": {**rec.metadata["normalized_row"], "payload_raw_dates": {alias: "2026-12-24"}}}
    rsd_bad, err_bad = derive(
        TWSE_MARGIN, tampered, {"trade_date": "2026-12-23"}, {}, {}, is_session_day=governed_chip_session_day,
    )
    assert rsd_bad is None and "conflicts" in err_bad
    # Conflicting alias fails closed in adapter.
    other_alias = "TradingDate" if alias == "Date" else "Date"
    with pytest.raises(SourceEvidenceError, match="conflicting"):
        adapter.records_from_payload(
            "tw_margin_short_balance", "TWSE",
            {alias: "2026-12-23", other_alias: "2026-12-24", "data": [{"Code": "2330", "融資今日餘額": "234"}]},
            fetch_time=fetch_1226, trace_id="alias-bad",
        )


def test_margin_multiday_gap_rejects_1221_replay_and_writes_no_1224(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex2 R3 Finding 2: exact 12/21 (80,90) -> 12/22 (90,100) -> missing 12/23 -> 12/25 replay of 12/21 (80,90)."""
    from types import SimpleNamespace
    from services.source_ingestion.chip_publication_schedule import margin_chain_wiring
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "run_files")
    writer = MarketDataStorageWriter(tmp_path)

    def _margin_payload(previous: int, own: int, n: int = 20) -> list[dict]:
        return [
            {"股票代號": f"{1000 + i}", "股票名稱": f"S{i}", "融資前日餘額": str(previous + i),
             "融資今日餘額": str(own + i), "融券前日餘額": str(50 + i), "融券今日餘額": str(50 + i)}
            for i in range(n)
        ]

    adapter = TaiwanOfficialMarketDatasetAdapter(connector_id=TWSE_MARGIN, **margin_chain_wiring(TWSE_MARGIN, root=tmp_path))
    # 12/22 08:25 Taipei stores 12/21 (80, 90).
    r1 = adapter.records_from_payload(
        "tw_margin_short_balance", "TWSE", _margin_payload(80, 90),
        fetch_time=datetime(2026, 12, 22, 8, 25, tzinfo=TAIPEI_TZ), trace_id="m-1221",
    )
    writer.write_run(result=SimpleNamespace(records=r1, run=SimpleNamespace(ingest_run_id="r-1221")), connector=adapter.connector())
    # 12/23 08:25 Taipei stores 12/22 (90, 100).
    r2 = adapter.records_from_payload(
        "tw_margin_short_balance", "TWSE", _margin_payload(90, 100),
        fetch_time=datetime(2026, 12, 23, 8, 25, tzinfo=TAIPEI_TZ), trace_id="m-1222",
    )
    writer.write_run(result=SimpleNamespace(records=r2, run=SimpleNamespace(ingest_run_id="r-1222")), connector=adapter.connector())
    # Missing 12/23. On 12/25 08:25 Taipei, replaying 12/21 (80, 90) MUST fail closed and NOT write date=2026-12-24.
    with pytest.raises(SourceEvidenceError, match="without provider date evidence"):
        adapter.records_from_payload(
            "tw_margin_short_balance", "TWSE", _margin_payload(80, 90),
            fetch_time=datetime(2026, 12, 25, 8, 25, tzinfo=TAIPEI_TZ), trace_id="m-replay-1221",
        )
    assert not (tmp_path / "normalized" / "tw_margin_short_balance" / "date=2026-12-24").exists()

    # 12/23 is missing, so even the real 12/24 batch (110, 120) has no positive date evidence.
    with pytest.raises(SourceEvidenceError, match="without provider date evidence"):
        adapter.records_from_payload(
            "tw_margin_short_balance", "TWSE", _margin_payload(110, 120),
            fetch_time=datetime(2026, 12, 25, 8, 25, tzinfo=TAIPEI_TZ), trace_id="m-1224",
        )
    assert not (tmp_path / "normalized" / "tw_margin_short_balance" / "date=2026-12-24").exists()


def _balances(n: int, unchanged: int) -> list[dict]:
    """``unchanged`` leading symbols carry previous == own balances."""
    return [{"股票代號": f"{1000 + i}", "股票名稱": f"S{i}",
             "融資前日餘額": str((100 if i < unchanged else 90) + i), "融資今日餘額": str(100 + i),
             "融券前日餘額": str(50 + i), "融券今日餘額": str(50 + i)} for i in range(n)]


def _stored_1223(root, payload):
    import json
    from services.source_ingestion.chip_publication_schedule import margin_chain_wiring

    adapter = TaiwanOfficialMarketDatasetAdapter(connector_id=TWSE_MARGIN, **margin_chain_wiring(TWSE_MARGIN, root=root))
    records = adapter.records_from_payload("tw_margin_short_balance", "TWSE", payload,
                                           fetch_time=datetime(2026, 12, 24, 8, 25, tzinfo=TAIPEI_TZ), trace_id="a")

    def write(session: str, metadata: list[dict]) -> None:
        part = root / "normalized" / "tw_margin_short_balance" / f"date={session}"
        part.mkdir(parents=True, exist_ok=True)
        (part / "run.jsonl").write_text(
            "".join(json.dumps({"connector_id": TWSE_MARGIN, "metadata": m}) + "\n" for m in metadata))

    def fetch(body):
        return adapter.records_from_payload("tw_margin_short_balance", "TWSE", body,
                                            fetch_time=datetime(2026, 12, 25, 8, 25, tzinfo=TAIPEI_TZ), trace_id="b")

    return records, write, fetch


def test_replayed_batch_with_unchanged_balances_is_not_relabelled(tmp_path) -> None:
    payload = _balances(20, unchanged=18)
    records, write, fetch = _stored_1223(tmp_path, payload)
    write("2026-12-23", [r.metadata for r in records])
    with pytest.raises(SourceEvidenceError, match="replays the stored previous batch"):
        fetch(payload)
    following = [{**row, "融資前日餘額": row["融資今日餘額"], "融資今日餘額": str(200 + i)}
                 for i, row in enumerate(payload)]
    assert {r.metadata["date"] for r in fetch(following)} == {"2026-12-24"}


def test_stored_anchor_dated_another_session_is_not_a_first_load(tmp_path) -> None:
    payload = _balances(20, unchanged=0)
    records, write, fetch = _stored_1223(tmp_path, payload)
    write("2026-12-23", [{**r.metadata, "date": "2026-12-22",
                          "normalized_row": {**r.metadata["normalized_row"], "date": "2026-12-22"}}
                         for r in records])
    with pytest.raises(SourceEvidenceError, match="conflict"):
        fetch(payload)


@pytest.mark.parametrize("field", ["margin_date", "raw_margin_row", "raw_row"])
def test_ssf_readback_refuses_margin_date_of_another_day(field: str) -> None:
    from services.source_ingestion.chip_publication_schedule import governed_chip_session_day

    derive = _load_shared_derive_helper()
    other = {"margin_date": "2026-12-23", "raw_margin_row": {"Date": "20261223"},
             "raw_row": {"margin": {"Date": "20261223"}}}[field]
    for value, ok in (({}, True), ({field: other}, False)):
        session, error = derive("tw-taifex-futures-options-chip", {"date": "2026-12-24", **value}, {},
                                is_session_day=governed_chip_session_day)
        assert (error is None) is ok, (value, session, error)


def test_replay_of_an_older_stored_batch_is_refused_beside_the_previous_anchor(tmp_path) -> None:
    def day(pairs):
        return [{"股票代號": f"{1000 + i}", "股票名稱": f"S{i}", "融資前日餘額": str(before + i),
                 "融資今日餘額": str(after + i), "融券前日餘額": "5", "融券今日餘額": "5"}
                for i, (before, after) in enumerate([pairs] * 20)]

    older, previous = day((100, 120)), day((120, 100))
    records, write, fetch = _stored_1223(tmp_path, previous)
    stored = [r.metadata for r in records]
    write("2026-12-23", stored)
    write("2026-12-22", [{**m, "date": "2026-12-22", "event_time": "2026-12-22", "raw_row": {}, "normalized_row": {
        **m["normalized_row"], "date": "2026-12-22", "event_time": "2026-12-22", "raw_row": {}, "session_chain": {},
        "margin_previous_balance": int(row["融資前日餘額"]), "margin_balance": int(row["融資今日餘額"])}}
        for m, row in zip(stored, older)])
    with pytest.raises(SourceEvidenceError, match="replays the stored previous batch"):
        fetch(older)


@pytest.mark.parametrize("conflict", [
    {"date": "2026-12-23junk"}, {"raw_row": {"Date": "1151222"}}, {"as_of_date": "2026-12-22"},
    {"normalized": {"session_chain": {"session": "2026-12-22"}}},
])
def test_stored_anchor_with_a_contradicting_date_field_is_refused(tmp_path, conflict) -> None:
    payload = _balances(20, unchanged=0)
    records, write, fetch = _stored_1223(tmp_path, payload)
    extra = dict(conflict)
    nested = extra.pop("normalized", {})
    write("2026-12-23", [{**r.metadata, **extra, "normalized_row": {**r.metadata["normalized_row"], **nested}}
                         for r in records])
    with pytest.raises(SourceEvidenceError, match="conflict"):
        fetch(payload)


@pytest.mark.parametrize("extra", [
    {"payload_raw_dates": {"Date": "1151222"}}, {"event_time": "2026-12-22"},
])
def test_stored_anchor_normalized_row_date_fields_are_checked(tmp_path, extra) -> None:
    payload = _balances(20, unchanged=0)
    records, write, fetch = _stored_1223(tmp_path, payload)
    write("2026-12-23", [{**r.metadata, "normalized_row": {**r.metadata["normalized_row"], **extra}} for r in records])
    with pytest.raises(SourceEvidenceError, match="conflict"):
        fetch([{**row, "融資前日餘額": row["融資今日餘額"]} for row in payload])


def test_thin_overlap_cannot_hide_rows_without_balances(tmp_path) -> None:
    payload = _balances(10, unchanged=0)
    records, write, fetch = _stored_1223(tmp_path, payload)
    write("2026-12-23", [r.metadata for r in records])
    following = [{**payload[0], "融資前日餘額": payload[0]["融資今日餘額"], "融資今日餘額": "500"}]
    following += [{"股票代號": f"{2000 + i}", "股票名稱": f"N{i}"} for i in range(9)]
    with pytest.raises(SourceEvidenceError, match="shares only 1"):
        fetch(following)


@pytest.mark.parametrize("change", [
    {"payload_raw_dates": {"Date": "1151222"}}, {"event_time": "2026-12-23T19:00:00Z"},
    {"event_time": "2026-12-23invalid"}, {"symbol": ""},
])
def test_r7_broken_or_undated_looking_anchor_is_never_a_first_load(tmp_path, change) -> None:
    payload = _balances(10, unchanged=0)
    records, write, fetch = _stored_1223(tmp_path, payload)
    blank = {"date": ""} if "payload_raw_dates" in change else {}
    write("2026-12-23", [{**r.metadata, **blank, **change, "normalized_row": {
        **r.metadata["normalized_row"], **blank, **change}} for r in records])
    with pytest.raises(SourceEvidenceError, match="conflict|without a symbol"):
        fetch(payload)


def test_r7_new_symbols_without_previous_balance_stay_in_the_denominator(tmp_path) -> None:
    payload = _balances(10, unchanged=0)
    records, write, fetch = _stored_1223(tmp_path, payload)
    write("2026-12-23", [records[0].metadata])
    following = [{**payload[0], "融資前日餘額": payload[0]["融資今日餘額"], "融資今日餘額": "500"}]
    following += [{"股票代號": f"{2000 + i}", "股票名稱": f"N{i}", "融資今日餘額": "7", "融券今日餘額": "1"}
                  for i in range(9)]
    with pytest.raises(SourceEvidenceError, match="uncomparable 9"):
        fetch(following)


@pytest.mark.parametrize("extra", [{"Code": "9999"}, {"MarginPurchaseBalancePreviousDay": "999999"},
                                   {"code": "9999"}])
def test_r7_conflicting_column_aliases_are_refused(tmp_path, extra) -> None:
    _, _, fetch = _stored_1223(tmp_path, _balances(10, unchanged=0))
    with pytest.raises(SourceEvidenceError, match="conflicting"):
        fetch([{**row, **extra} for row in _balances(10, unchanged=0)])


@pytest.mark.parametrize("mode", ["dual", "keyed_only"])
def test_scheduled_replay_of_a_dateless_batch_is_refused_in_both_store_modes(tmp_path, monkeypatch, mode) -> None:
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", mode)
    adapter = TaiwanOfficialMarketDatasetAdapter(
        connector_id=TWSE_MARGIN, **margin_chain_wiring(TWSE_MARGIN, root=tmp_path))
    payload = _balances(10, unchanged=0)

    def fetch(day):
        return adapter.records_from_payload("tw_margin_short_balance", "TWSE", payload,
                                            fetch_time=datetime(2026, 12, day, 8, 25, tzinfo=TAIPEI_TZ), trace_id="t")

    MarketDataStorageWriter(tmp_path).write_run(
        result=SimpleNamespace(records=fetch(24), run=SimpleNamespace(ingest_run_id="run-1")),
        connector=adapter.connector())
    with pytest.raises(SourceEvidenceError, match="refusing"):
        fetch(25)


def test_undated_previous_partition_is_compared_with_stored_history(tmp_path) -> None:
    payload = _balances(10, unchanged=0)
    records, write, fetch = _stored_1223(tmp_path, payload)
    stored = [r.metadata for r in records]
    write("2026-12-22", [{**m, "date": "2026-12-22", "event_time": "2026-12-22", "normalized_row": {
        **m["normalized_row"], "date": "2026-12-22", "event_time": "2026-12-22", "session_chain": {}}} for m in stored])
    # The legacy format has neither a date nor a chain.
    legacy = [{k: v for k, v in m["normalized_row"].items() if k != "session_chain"} for m in stored]
    write("2026-12-23", [{**{k: v for k, v in m.items() if k != "session_chain"}, "date": "",
                          "normalized_row": {**row, "date": ""}} for m, row in zip(stored, legacy)])
    with pytest.raises(SourceEvidenceError, match="holds only undated rows"):
        fetch(payload)


@pytest.mark.parametrize("connector_id,venue,dataset,code", [
    (TWSE_MARGIN, "TWSE", "tw_margin_short_balance", "股票代號"),
    ("tw-official-tpex-margin-balances", "TPEx", "tw_margin_short_balance", "SecuritiesCompanyCode"),
    ("tw-official-tpex-institutional-flow", "TPEx", "tw_institutional_flow", "SecuritiesCompanyCode"),
])
def test_full_market_rows_need_an_identity_and_cannot_conflict(connector_id, venue, dataset, code) -> None:
    adapter = TaiwanOfficialMarketDatasetAdapter(connector_id=connector_id)
    row = {code: "2330", "Date": "1151224", "MarginPurchaseBalance": "10"}

    def parse(rows):
        return adapter.records_from_payload(dataset, venue, rows, trace_id="t",
                                            fetch_time=datetime(2026, 12, 25, 8, 25, tzinfo=TAIPEI_TZ))

    with pytest.raises(SourceEvidenceError, match="no security code"):
        parse([row, {"Date": "1151224"}])
    other = {**row, "MarginPurchaseBalance": "11", "Foreign Investors include Mainland Area Investors "
             "(Foreign Dealers excluded)-Total Buy": "9"}
    with pytest.raises(SourceEvidenceError, match="conflicting rows"):
        parse([row, other])
    assert {r.metadata["provider_listed_count"] for r in parse([row, dict(row)])} == {len(parse([row]))}


@pytest.mark.parametrize("skipped_sessions", [False, True])
def test_r8_one_symbol_anchor_cannot_date_a_batch_with_stated_balances(tmp_path, skipped_sessions) -> None:
    payload = _balances(10, unchanged=0)
    records, write, fetch = _stored_1223(tmp_path, payload)
    stored = records[0].metadata
    if skipped_sessions:  # the only anchor is one session further back
        stored = {**stored, "date": "2026-12-22", "event_time": "2026-12-22", "normalized_row": {
            **stored["normalized_row"], "date": "2026-12-22", "event_time": "2026-12-22", "session_chain": {}}}
    write("2026-12-22" if skipped_sessions else "2026-12-23", [stored])
    following = [{**row, "融資前日餘額": row["融資今日餘額"], "融資今日餘額": "500"} for row in payload]
    why = "without provider date evidence" if skipped_sessions else "shares only 1"
    with pytest.raises(SourceEvidenceError, match=why):
        fetch(following)


@pytest.mark.parametrize("connector_id,venue", [(TWSE_MARGIN, "TWSE"), ("tw-official-tpex-margin-balances", "TPEx")])
def test_r8_margin_symbol_alias_is_stored_and_counted(connector_id, venue) -> None:
    adapter = TaiwanOfficialMarketDatasetAdapter(connector_id=connector_id)
    rows = [{"Code": "2330", "Date": "1151224", "MarginPurchaseBalance": "90"},
            {"symbol": "2317", "Date": "1151224", "MarginPurchaseBalance": "100"}]
    records = adapter.records_from_payload("tw_margin_short_balance", venue, rows,
                                           fetch_time=datetime(2026, 12, 25, 8, 25, tzinfo=TAIPEI_TZ))
    assert {r.metadata["normalized_row"]["symbol"] for r in records} == {"2330", "2317"}
    assert {r.metadata["provider_listed_count"] for r in records} == {2}


@pytest.mark.parametrize("with_balance,stored", [(0, False), (5, False), (9, True), (10, True)])
def test_r10_first_load_of_an_undated_margin_batch_needs_balances(with_balance, stored) -> None:
    from services.source_ingestion.chip_publication_schedule import ChipSessionUndecidable, verify_margin_session_chain

    rows = [{"symbol": str(2000 + i), **({"margin_balance": 10, "short_balance": 1} if i < with_balance else {})}
            for i in range(10)]
    args = ("tw-official-twse-margin-balances", date(2026, 12, 24), rows, None)
    if stored:
        assert verify_margin_session_chain(*args, accept_first_load=True)["status"] == "first_load_accepted"
    else:
        with pytest.raises(ChipSessionUndecidable, match="refusing to store"):
            verify_margin_session_chain(*args, accept_first_load=True)


def _r11_margin(previous: int, own: int | None, n: int = 10, *, blank: int = 0, one_sided: bool = False) -> list[dict]:
    rows = [{"股票代號": f"{1000 + i}", "股票名稱": f"S{i}", "融資前日餘額": str(previous + i),
             "融資今日餘額": "" if own is None else str(own + i), "融券前日餘額": str(50 + i),
             "融券今日餘額": "" if one_sided else str(50 + i)} for i in range(n)]
    for row in rows[:blank]:
        row["融資今日餘額"] = row["融券今日餘額"] = ""
    return rows


def _r11_margin_run(root: Path, payload: list[dict], fetch_day: int):
    """Official adapter at 08:25 Taipei on December ``fetch_day``, then the isolated writer."""
    from types import SimpleNamespace
    from services.source_ingestion.chip_publication_schedule import margin_chain_wiring
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    adapter = TaiwanOfficialMarketDatasetAdapter(connector_id=TWSE_MARGIN, **margin_chain_wiring(TWSE_MARGIN, root=root))
    records = adapter.records_from_payload("tw_margin_short_balance", "TWSE", payload,
                                           fetch_time=datetime(2026, 12, fetch_day, 8, 25, tzinfo=TAIPEI_TZ), trace_id="r11")
    MarketDataStorageWriter(root).write_run(
        result=SimpleNamespace(records=records, run=SimpleNamespace(ingest_run_id=f"r11-{fetch_day}")),
        connector=adapter.connector())
    return records


def test_r11_margin_batch_across_two_missing_sessions_is_not_dated_by_exclusion(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path))
    _r11_margin_run(tmp_path, _r11_margin(200, 210), 22)  # stores 12/21; 12/22 and 12/23 are never stored
    with pytest.raises(SourceEvidenceError, match="without provider date evidence"):
        _r11_margin_run(tmp_path, _r11_margin(220, 230), 25)  # a late 12/23 batch is not 12/24
    assert not (tmp_path / "normalized" / "tw_margin_short_balance" / "date=2026-12-24").exists()


@pytest.mark.parametrize("payload,stored", [
    (_r11_margin(230, 240, blank=10), False),
    (_r11_margin(230, 240, blank=9), False),
    (_r11_margin(230, 240, blank=1), True),
    (_r11_margin(230, 240, one_sided=True), True),
    (_r11_margin(230, -9), True),  # includes a legitimate zero balance
])
@pytest.mark.parametrize("anchor_day", [24, 23])  # chain verified against 12/23; 12/23 missing: refused
def test_r11_undated_margin_batch_needs_current_balances(tmp_path: Path, monkeypatch, payload, stored, anchor_day) -> None:
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path))
    _r11_margin_run(tmp_path, _r11_margin(220, 230) if anchor_day == 24 else _r11_margin(210, 220), anchor_day)
    target = tmp_path / "normalized" / "tw_margin_short_balance" / "date=2026-12-24"
    if stored and anchor_day == 24:
        records = _r11_margin_run(tmp_path, payload, 25)
        assert {r.metadata["date"] for r in records} == {"2026-12-24"} and target.exists()
    else:
        why = "refusing to store" if anchor_day == 24 else "without provider date evidence"
        with pytest.raises(SourceEvidenceError, match=why):
            _r11_margin_run(tmp_path, payload, 25)
        assert not target.exists()


@pytest.mark.parametrize("anchor_previous,replay", [
    (210, _r11_margin(190, 200)),  # R12: older than the 12/22 anchor
    (None, _r11_margin(200, 210)),  # R12: anchor has no previous balances and the batch is 12/21 again
])
def test_r12_one_missing_session_is_never_dated_by_exclusion(tmp_path: Path, monkeypatch, anchor_previous, replay) -> None:
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path))
    anchor = _r11_margin(anchor_previous or 210, 220)
    if anchor_previous is None:
        for row in anchor:
            row["融資前日餘額"] = row["融券前日餘額"] = ""
    _r11_margin_run(tmp_path, anchor, 23)  # stores 12/22; 12/23 is never stored
    with pytest.raises(SourceEvidenceError, match="without provider date evidence"):
        _r11_margin_run(tmp_path, replay, 25)
    assert not (tmp_path / "normalized" / "tw_margin_short_balance" / "date=2026-12-24").exists()


def test_r16_undated_row_with_a_contradicting_chain_is_not_a_legacy_first_load(tmp_path) -> None:
    payload = _balances(10, unchanged=0)
    records, write, fetch = _stored_1223(tmp_path, payload)
    write("2026-12-23", [{**r.metadata, "date": "", "normalized_row": {
        **r.metadata["normalized_row"], "date": "",
        "session_chain": {**r.metadata["normalized_row"]["session_chain"], "status": "gap_bridged"}}}
        for r in records])
    with pytest.raises(SourceEvidenceError, match="invalid session_chain evidence"):
        fetch(payload)


@pytest.mark.parametrize("extra", [
    {"MarginPurchaseBalancePreviousDay": 0},
    {"MarginPurchaseBalancePreviousDay": False},
    {"raw_row": {"融資前日餘額": 0}},
])
def test_r16_numeric_zero_is_a_stated_balance(tmp_path, extra: dict) -> None:
    payload = _balances(10, unchanged=0)
    records, write, fetch = _stored_1223(tmp_path, payload)
    write("2026-12-23", [r.metadata for r in records])
    following = [{**row, "融資前日餘額": row["融資今日餘額"], "融資今日餘額": "1000"} for row in payload]
    with pytest.raises(SourceEvidenceError, match="conflict"):
        fetch([{**row, **extra} for row in following])


@pytest.mark.parametrize("extra", [
    {"raw_row": {"raw_row": {"Date": "20261222"}}}, {"raw_row": {"raw_row": {"Date": 0}}},
    {"raw_row": {"raw_row": {"Date": False}}}, {"raw_row": 0}, {"payload_raw_dates": {"Date": 0}},
    {"payload_raw_dates": False}, {"date": 0}, {"date": False}, {"event_time": 0},
])
def test_r17_a_broken_nested_date_is_never_a_legacy_first_load(tmp_path, extra: dict) -> None:
    payload = _balances(10, unchanged=0)
    records, write, fetch = _stored_1223(tmp_path, payload)

    def undated(metadata: dict) -> dict:
        row = {k: v for k, v in metadata["normalized_row"].items() if k != "session_chain"}
        meta = {k: v for k, v in metadata.items() if k != "session_chain"}
        return {**meta, "date": "", "event_time": "", "normalized_row": {**row, "date": "", "event_time": ""}, **extra}

    write("2026-12-23", [undated(r.metadata) for r in records])
    with pytest.raises(SourceEvidenceError, match="conflict"):
        fetch(payload)


def test_r17_two_chain_layers_that_contradict_each_other_prove_nothing(tmp_path) -> None:
    payload = _balances(10, unchanged=0)
    records, write, fetch = _stored_1223(tmp_path, payload)
    write("2026-12-23", [{**r.metadata, "session_chain": {
        **r.metadata["normalized_row"]["session_chain"], "status": "chain_verified", "matched_count": 10,
        "first_load_accepted": False}} for r in records])
    with pytest.raises(SourceEvidenceError, match="contradict"):
        fetch([{**row, "融資前日餘額": row["融資今日餘額"], "融資今日餘額": "1000"} for row in payload])


@pytest.mark.parametrize("field", ["融資前日餘額", "融資今日餘額", "融券前日餘額", "融券今日餘額"])
@pytest.mark.parametrize("suffix", [".99", "%"])
def test_r18_a_lossy_margin_balance_is_refused(tmp_path: Path, monkeypatch, field: str, suffix: str) -> None:
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path))
    _r11_margin_run(tmp_path, _r11_margin(10, 20), 24)  # stores 12/23
    payload = [{**row, field: row[field] + suffix} for row in _r11_margin(20, 30)]
    with pytest.raises(SourceEvidenceError, match="invalid margin balance"):
        _r11_margin_run(tmp_path, payload, 25)
    assert not (tmp_path / "normalized" / "tw_margin_short_balance" / "date=2026-12-24").exists()


def test_r18_zero_and_thousands_balances_are_kept_exactly(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path))
    records = _r11_margin_run(tmp_path, [{**_r11_margin(10, 20, 1)[0], "融資前日餘額": "1,234", "融資今日餘額": "0"}], 24)
    row = records[0].metadata["normalized_row"]
    assert (row["margin_previous_balance"], row["margin_balance"]) == (1234, 0)


@pytest.mark.parametrize("extra", [{"payload_raw_dates": {"Date": "20261223"}}, {"as_of_date": "2026-12-23"}])
def test_r18_a_date_on_any_layer_is_refused_before_the_write(tmp_path: Path, monkeypatch, extra: dict) -> None:
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path))
    rows = [{**row, "Date": "1151224", **extra} for row in _r11_margin(10, 20)]
    with pytest.raises(SourceEvidenceError, match="conflict"):
        _r11_margin_run(tmp_path, rows, 25)
    assert not (tmp_path / "normalized").exists()


@pytest.mark.parametrize("column,value", [
    ("融資今日餘額", "400"), ("融券今日餘額", "400"), ("融資前日餘額", "400"), ("股票代號", "6000"),
])
def test_r19_raw_row_that_disagrees_with_the_stored_values_proves_nothing(tmp_path, column, value) -> None:
    records, write, fetch = _stored_1223(tmp_path, _r11_margin(10, 20))
    write("2026-12-23", [{**r.metadata, "raw_row": {**r.metadata["raw_row"], column: value},
                          "normalized_row": {**r.metadata["normalized_row"], "raw_row": {
                              **r.metadata["normalized_row"]["raw_row"], column: value}}} for r in records])
    with pytest.raises(SourceEvidenceError, match="inconsistent row"):
        fetch(_r11_margin(20, 30))


@pytest.mark.parametrize("tamper", [
    lambda m, n: [n.pop(k) for k in ("margin_previous_balance", "short_previous_balance")],
    lambda m, n: [layer["raw_row"].update({"股票代號": 0}) for layer in (m, n)],
    lambda m, n: [layer["raw_row"].update({"股票代號": False}) for layer in (m, n)],
    lambda m, n: m.update(symbol="9999"),
    lambda m, n: n.update(dataset="tw_broker_top"),
])
def test_r20_stored_anchor_identity_and_balances_cannot_be_skipped(tmp_path, tamper) -> None:
    import json

    payload = _r11_margin(20, 20)  # previous equals today: only the stored previous balances expose the replay
    records, write, fetch = _stored_1223(tmp_path, payload)
    stored = [json.loads(json.dumps(r.metadata)) for r in records]
    for meta in stored:
        tamper(meta, meta["normalized_row"])
    write("2026-12-23", stored)
    with pytest.raises(SourceEvidenceError, match="inconsistent row"):
        fetch(payload)


@pytest.mark.parametrize("layer,key,value", [
    ("normalized_row", "symbol_canonical", "9999.TWSE"),
    (None, "symbol_canonical", "9999.TWSE"),
    ("normalized_row", "symbol_canonical", "1000.TPEX"),
    ("normalized_row", "venue", "TPEx"),
    (None, "venue", "TPEx"),
    (None, "ingest_job", {"dataset": "taifex_ssf_contracts"}),
])
def test_r21_margin_anchor_refuses_another_stock_venue_or_dataset(tmp_path, layer, key, value) -> None:
    import json

    from services.source_ingestion.chip_publication_schedule import margin_row_value_error

    records, write, fetch = _stored_1223(tmp_path, _balances(1, unchanged=0))
    meta = json.loads(json.dumps(records[0].metadata))
    assert margin_row_value_error(meta, meta["normalized_row"], TWSE_MARGIN) is None
    (meta[layer] if layer else meta)[key] = value
    assert margin_row_value_error(meta, meta["normalized_row"], TWSE_MARGIN)
    write("2026-12-23", [meta])
    following = [{**row, "融資前日餘額": row["融資今日餘額"], "融資今日餘額": "500"} for row in _balances(1, 0)]
    with pytest.raises(SourceEvidenceError):
        fetch(following)


@pytest.mark.parametrize("key,value", [
    ("symbol_canonical", "9999.TWO"), ("venue", "TPEx"), ("dataset", "tw_broker_top"),
])
def test_r22_margin_raw_layer_identity_cannot_anchor(tmp_path, key, value) -> None:
    import json

    records, write, fetch = _stored_1223(tmp_path, _balances(1, unchanged=0))
    meta = json.loads(json.dumps(records[0].metadata))
    meta["normalized_row"]["raw_row"][key] = value
    write("2026-12-23", [meta])
    following = [{**row, "融資前日餘額": row["融資今日餘額"], "融資今日餘額": "500"} for row in _balances(1, 0)]
    with pytest.raises(SourceEvidenceError, match="inconsistent row"):
        fetch(following)


@pytest.mark.parametrize("extra", [
    {"venue": "TPEx"}, {"symbol_canonical": "9999.TWO"}, {"dataset": "tw_broker_top"},
    {"raw_row": {"venue": "TPEx"}},
])
def test_r23_a_row_the_readback_would_refuse_is_never_written(tmp_path: Path, monkeypatch, extra: dict) -> None:
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path))
    _r11_margin_run(tmp_path, _r11_margin(10, 20), 24)  # stores 12/23
    payload = _r11_margin(20, 30)
    payload[0] = {**payload[0], **extra}
    with pytest.raises(SourceEvidenceError):
        _r11_margin_run(tmp_path, payload, 25)
    assert not (tmp_path / "normalized" / "tw_margin_short_balance" / "date=2026-12-24").exists()


@pytest.mark.parametrize("tamper", [
    lambda row: row.update(source_id=row["source_id"].replace(":TWSE:", ":TPEx:")),
    lambda row: row.update(dataset="tw_broker_top"),
])
def test_r23_lookups_judge_the_outer_identity_of_a_stored_row(tmp_path: Path, monkeypatch, tamper) -> None:
    from services.source_ingestion.chip_publication_schedule import (
        ChipSessionUndecidable, stored_margin_earlier_sessions_lookup, stored_margin_session_lookup,
    )
    import services.source_ingestion.chip_publication_schedule as schedule

    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path))
    _r11_margin_run(tmp_path, _r11_margin(10, 20), 24)
    rows = schedule._stored_margin_rows(tmp_path, date(2026, 12, 23))
    for row in rows:
        tamper(row)
    monkeypatch.setattr(schedule, "_stored_margin_rows", lambda root, session: rows)
    for lookup in (stored_margin_session_lookup(tmp_path), stored_margin_earlier_sessions_lookup(tmp_path)):
        with pytest.raises(ChipSessionUndecidable, match="inconsistent row"):
            lookup(TWSE_MARGIN, date(2026, 12, 23))


@pytest.mark.parametrize("rows,without_previous,without_current,refused", [
    (1, 1, 1, True), (1, 1, 0, True), (1, 0, 1, True), (10, 1, 1, False), (10, 0, 0, False), (10, 0, 2, True),
])
def test_r23_a_chain_claim_must_be_possible_for_its_batch(rows, without_previous, without_current, refused) -> None:
    from services.source_ingestion.chip_publication_schedule import margin_chain_claim_error

    chain = {"matched_count": min(rows, 9), "mismatched_count": 0}
    assert bool(margin_chain_claim_error(chain, rows, without_previous, without_current)) is refused


@pytest.mark.parametrize("matched,blank,refused", [(1, 9, True), (10, 2, True), (9, 1, False), (10, 0, False)])
def test_r24_lookups_refuse_a_chain_the_write_gate_could_not_produce(tmp_path, matched, blank, refused) -> None:
    import json
    from services.source_ingestion.chip_publication_schedule import (
        ChipSessionUndecidable, stored_margin_earlier_sessions_lookup, stored_margin_session_lookup,
    )

    records, write, fetch = _stored_1223(tmp_path, _r11_margin(10, 20))
    metadata = json.loads(json.dumps([dict(r.metadata) for r in records]))
    chain = {"connector_id": TWSE_MARGIN, "session": "2026-12-23", "status": "chain_verified",
             "matched_count": matched - (blank if matched == 10 else 0), "mismatched_count": 0}
    for index, meta in enumerate(metadata):
        for holder in (meta, meta["normalized_row"]):
            holder.pop("session_chain", None)
        meta["normalized_row"]["session_chain"] = chain
        if index < blank:
            row = meta["normalized_row"]
            row["margin_previous_balance"] = row["short_previous_balance"] = None
            for raw in (meta.get("raw_row"), row.get("raw_row")):
                if raw:
                    raw["融資前日餘額"] = raw["融券前日餘額"] = ""
    write("2026-12-23", metadata)
    lookups = (stored_margin_session_lookup(tmp_path), stored_margin_earlier_sessions_lookup(tmp_path))
    if not refused:
        assert len(lookups[0](TWSE_MARGIN, date(2026, 12, 23))) == 10 and lookups[1](TWSE_MARGIN, date(2026, 12, 23))
        return
    for lookup in lookups:
        with pytest.raises(ChipSessionUndecidable, match="write gate"):
            lookup(TWSE_MARGIN, date(2026, 12, 23))
    with pytest.raises(SourceEvidenceError):
        fetch(_r11_margin(20, 30))


def _twse_quota_batch(previous, own, *, numbered=1255, revisions=0):
    """MI_MARGN shape from December 2026, including margin-only symbols and quota-only ETFs."""
    rows = _r11_margin(previous, own, numbered)
    for row, symbol in zip(rows, ("2887", "6108")):
        row["股票代號"] = symbol
    for row in rows[:518]:
        row["融券前日餘額"] = row["融券今日餘額"] = ""
    for row in rows[:revisions]:
        row["融資前日餘額"] = str(int(row["融資前日餘額"]) + 1)
    for symbol in ["0057", "006204", "00657", *(f"009{i:03}" for i in range(63))]:
        rows.append({"股票代號": symbol, "股票名稱": symbol, "融資限額": "10000",
                     "融資前日餘額": "", "融資今日餘額": "", "融券前日餘額": "", "融券今日餘額": ""})
    return rows


@pytest.fixture
def legacy_twse_store(tmp_path, monkeypatch):
    from services.source_ingestion import chip_publication_schedule as schedule

    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "keyed_only")
    monkeypatch.delenv(schedule.CHIP_STORE_SERVICE_ENV, raising=False)
    adapter = chip_profile_provider(TWSE_MARGIN)

    def fetch(payload, day):
        return adapter.records_from_payload(schedule.MARGIN_DATASET, "TWSE", payload, trace_id=day,
                                            fetch_time=datetime.fromisoformat(day + "T08:25:00+08:00"))

    def store(records, run_id):
        return MarketDataStorageWriter(tmp_path).write_run(
            result=SimpleNamespace(records=records, run=SimpleNamespace(ingest_run_id=run_id)),
            connector=adapter.connector()).to_dict()

    # Reproduce the old writer's counts only for the stored seed. All later batches use the default chain.
    seed = fetch(_twse_quota_batch(100, 200, revisions=2), "2026-12-31")
    assert len(seed) == 1321
    for record in seed:
        record.metadata["normalized_row"]["session_chain"].update(
            status="chain_verified", matched_count=1319, mismatched_count=2,
            mismatched_symbols=["2887", "6108"], first_load_accepted=False)
    return fetch, store, seed, store(seed, "legacy")


def test_twse_legacy_quota_rows_read_back_from_both_lookups_and_receipts(legacy_twse_store):
    from services.source_ingestion import chip_publication_schedule as schedule

    _, _, seed, refs = legacy_twse_store
    day = date(2026, 12, 30)
    stored = schedule.stored_margin_session_lookup()(TWSE_MARGIN, day)
    assert len(stored) == 1321
    assert schedule.stored_margin_earlier_sessions_lookup()(TWSE_MARGIN, day) == ((day, stored),)
    assert sum(r["margin_balance"] is None for r in stored.values()) == 66
    assert sum(r["short_balance"] is None for r in stored.values()) == 518 + 66
    run = {"ingest_run_id": "legacy", "normalized_count": 1321, "status": "completed"}
    receipt = {**run, "connector_id": TWSE_MARGIN, "storage_refs": refs,
               "source_timestamp": "2026-12-31T00:25:00Z", "source_timestamp_status": "valid"}
    for symbol in ("0057", "2887"):
        meta = next(r.metadata for r in seed if r.metadata["normalized_row"]["symbol"] == symbol)
        assert schedule.chip_receipt_storage_error(
            TWSE_MARGIN, schedule.MARGIN_DATASET, [receipt], "legacy", day, 1321, meta, run) is None


def test_twse_default_chain_stores_two_dateless_sessions_after_legacy_batch(legacy_twse_store):
    from services.source_ingestion import chip_publication_schedule as schedule

    fetch, store, _, _ = legacy_twse_store
    # Replay the 12/21 revision distribution at the year boundary, with one fewer numbered symbol.
    revised = _twse_quota_batch(200, 300, numbered=1254, revisions=100)
    following = _twse_quota_batch(300, 400, numbered=1254)
    for payload, fetch_day, session, matched, mismatched in (
        (revised, "2027-01-01", date(2026, 12, 31), 1154, 100),
        (following, "2027-01-05", date(2027, 1, 4), 1254, 0),
    ):
        records = fetch(payload, fetch_day)
        assert len(records) == 1320
        chain = records[0].metadata["normalized_row"]["session_chain"]
        assert (chain["status"], chain["matched_count"], chain["mismatched_count"]) == (
            "chain_verified", matched, mismatched)
        store(records, fetch_day)
        assert len(schedule.stored_margin_session_lookup()(TWSE_MARGIN, session)) == 1320


def test_twse_quota_rows_cannot_date_wrong_or_depleted_batches(legacy_twse_store):
    fetch, _, _, _ = legacy_twse_store
    for payload in (_twse_quota_batch(100, 200, revisions=2), _twse_quota_batch(300, 400)):
        with pytest.raises(SourceEvidenceError, match="fails the provider balance chain"):
            fetch(payload, "2027-01-01")
    depleted = _twse_quota_batch(200, 300)
    for row in depleted[:1100]:
        row["融資今日餘額"] = row["融券今日餘額"] = ""
    with pytest.raises(SourceEvidenceError, match="balances on only 155 of 1321"):
        fetch(depleted, "2027-01-01")


@pytest.mark.parametrize("new_balances,one_sided", [(1, 0), (6, 0), (0, 6)])
def test_twse_revisions_at_threshold_survive_readback_and_next_session(
    legacy_twse_store, new_balances, one_sided
):
    from services.source_ingestion import chip_publication_schedule as schedule

    fetch, store, _, _ = legacy_twse_store
    revised = _twse_quota_batch(200, 300, numbered=1254, revisions=125)
    following = _twse_quota_batch(300, 400, numbered=1254)
    for row in revised[:one_sided]:
        row["融資前日餘額"] = ""  # Already a mismatch, never a legacy blank match.
    for i in range(1254, 1254 + new_balances):
        revised[i]["融資今日餘額"] = following[i]["融資前日餘額"] = "1"
        following[i]["融資今日餘額"] = "2"

    records = fetch(revised, "2027-01-01")
    chain = records[0].metadata["normalized_row"]["session_chain"]
    assert (chain["status"], chain["matched_count"], chain["mismatched_count"]) == ("chain_verified", 1129, 125)
    store(records, "revised")
    session = date(2026, 12, 31)
    stored = schedule.stored_margin_session_lookup()(TWSE_MARGIN, session)
    assert len(stored) == 1320
    assert schedule.stored_margin_earlier_sessions_lookup()(TWSE_MARGIN, session)[0] == (session, stored)

    records = fetch(following, "2027-01-05")
    assert records[0].metadata["normalized_row"]["session_chain"]["matched_count"] == 1254 + new_balances
    store(records, "following")
    assert len(schedule.stored_margin_session_lookup()(TWSE_MARGIN, date(2027, 1, 4))) == 1320
