"""Unit tests for the governed Taiwan chip publication schedule and delay bounds."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import pytest

from services.source_ingestion.chip_publication_schedule import (
    CHIP_PUBLICATION_SCHEDULES,
    DEFAULT_MAX_PUBLICATION_DELAY,
    MEASURED_CHIP_PROVIDER_PROBES,
    OFFICIAL_CHIP_REFRESH_PROFILES,
    TAIPEI_TZ,
    evaluate_chip_provider_session,
    expected_chip_publication_datetime,
    expected_finmind_fundamental_period_ends,
    get_chip_publication_schedule,
    latest_published_chip_session,
)
from services.source_ingestion.connector_definitions import TW_CHIP_REFRESH_PROFILES
from services.source_ingestion.connectors.taiwan_official import governed_taiwan_calendar_evidence


def _twse_session_day(day: date) -> bool:
    calendar = governed_taiwan_calendar_evidence(venue="TWSE", trade_date=day.isoformat())
    return day.weekday() < 5 and not (calendar and day.isoformat() in (calendar.get("holidays") or {}))


def _taipei_dt(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=TAIPEI_TZ)


def test_schedule_covers_all_six_official_and_taifex_chip_profiles_and_probes() -> None:
    expected_ids = {
        cid for cid, prof in TW_CHIP_REFRESH_PROFILES.items()
        if prof.get("base") != "tw-finmind-fundamentals" and not prof.get("company_profile")
    } | {"tw-taifex-futures-options-chip"}
    assert len(expected_ids) == 7
    assert set(OFFICIAL_CHIP_REFRESH_PROFILES) == expected_ids
    assert set(CHIP_PUBLICATION_SCHEDULES) == expected_ids

    for cid, schedule in CHIP_PUBLICATION_SCHEDULES.items():
        profile = OFFICIAL_CHIP_REFRESH_PROFILES[cid]
        assert schedule.connector_id == cid
        assert schedule.dataset == profile["dataset"]
        assert schedule.endpoint.startswith("https://")
        assert 10 <= schedule.safety_margin_minutes <= 30
        assert schedule.publication_day_offset in {0, 1}
        assert timedelta(minutes=30) <= schedule.max_publication_delay <= DEFAULT_MAX_PUBLICATION_DELAY
        # Scheduled publication time is strictly after earliest observed time on the same publication day.
        earliest_dt = datetime.combine(date(2026, 11, 18), schedule.earliest_observed_publication_time_taipei)
        scheduled_dt = datetime.combine(date(2026, 11, 18), schedule.publication_time_taipei)
        assert scheduled_dt >= earliest_dt + timedelta(minutes=schedule.safety_margin_minutes - 1)

    ssf_schedule = get_chip_publication_schedule("tw-taifex-futures-options-chip")
    assert ssf_schedule.dataset == "taifex_ssf_contracts"
    assert ssf_schedule.provider == "TAIFEX"
    assert ssf_schedule.publication_day_offset == 1
    assert ssf_schedule.publication_time_taipei == time(6, 50)

    assert len(MEASURED_CHIP_PROVIDER_PROBES) >= 5
    probe_ids = {probe["probe_id"] for probe in MEASURED_CHIP_PROVIDER_PROBES}
    assert "2026-11-14-morning-post-publication" in probe_ids
    assert "2026-11-18-evening-2154-taipei-coordinator" in probe_ids
    assert "2026-11-18-evening-pre-2200-taipei" in probe_ids
    assert "2026-11-18-evening-post-2200-taipei" in probe_ids
    for probe in MEASURED_CHIP_PROVIDER_PROBES:
        assert set(probe["observations"]) == expected_ids


def test_naive_datetime_and_unknown_profile_are_rejected() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        latest_published_chip_session(
            "tw-official-twse-margin-balances",
            datetime(2026, 11, 18, 8, 0),
        )
    with pytest.raises(ValueError, match="timezone-aware"):
        evaluate_chip_provider_session(
            "tw-official-twse-margin-balances",
            provider_session="2026-11-17",
            now=datetime(2026, 11, 18, 8, 0),
        )
    with pytest.raises(KeyError, match="unknown chip refresh profile"):
        get_chip_publication_schedule("tw-finmind-valuation")


@pytest.mark.parametrize(
    ("connector_id", "pub_day_offset", "pub_hour", "pub_minute"),
    [
        ("tw-official-twse-margin-balances", 1, 5, 40),
        ("tw-official-tpex-margin-balances", 0, 22, 15),
        ("tw-official-tpex-institutional-flow", 0, 20, 15),
        ("tw-taifex-institutional-positions", 1, 6, 50),
        ("tw-taifex-put-call", 1, 6, 50),
        ("tw-taifex-tx-daily", 1, 6, 50),
        ("tw-taifex-futures-options-chip", 1, 6, 50),
    ],
)
def test_exact_publication_boundary_and_utc_taipei_date_conversion(
    connector_id: str,
    pub_day_offset: int,
    pub_hour: int,
    pub_minute: int,
) -> None:
    session_t = date(2026, 11, 18)  # Wednesday
    session_t_minus_1 = date(2026, 11, 17)  # Tuesday

    pub_dt_taipei = expected_chip_publication_datetime(connector_id, session_t)
    assert pub_dt_taipei == datetime.combine(
        session_t + timedelta(days=pub_day_offset),
        time(pub_hour, pub_minute),
        tzinfo=TAIPEI_TZ,
    )

    one_sec_before_utc = (pub_dt_taipei - timedelta(seconds=1)).astimezone(timezone.utc)
    exact_utc = pub_dt_taipei.astimezone(timezone.utc)
    one_sec_after_utc = (pub_dt_taipei + timedelta(seconds=1)).astimezone(timezone.utc)

    # 1 second before publication: still expects T-1.
    assert (
        latest_published_chip_session(connector_id, one_sec_before_utc, is_session_day=_twse_session_day)
        == session_t_minus_1
    )
    # Also support (now, connector_id=...) calling order.
    assert (
        latest_published_chip_session(one_sec_before_utc, connector_id=connector_id, is_session_day=_twse_session_day)
        == session_t_minus_1
    )
    # At exact publication instant and 1 second after: expects T.
    assert latest_published_chip_session(connector_id, exact_utc, is_session_day=_twse_session_day) == session_t
    assert latest_published_chip_session(connector_id, one_sec_after_utc, is_session_day=_twse_session_day) == session_t


@pytest.mark.parametrize("taipei_hm", [(14, 40), (15, 40), (18, 50)])
@pytest.mark.parametrize("connector_id", tuple(CHIP_PUBLICATION_SCHEDULES))
def test_afternoon_dev_host_timer_dispatches_resolve_to_prior_session_t_minus_1(
    taipei_hm: tuple[int, int],
    connector_id: str,
) -> None:
    """At 14:40, 15:40, and 18:50 Taipei on session T, every chip profile resolves to T-1."""
    now_utc = _taipei_dt(2026, 11, 18, taipei_hm[0], taipei_hm[1]).astimezone(timezone.utc)
    assert latest_published_chip_session(connector_id, now_utc, is_session_day=_twse_session_day) == date(2026, 11, 17)


@pytest.mark.parametrize("taipei_hm", [(7, 30), (8, 30)])
@pytest.mark.parametrize("connector_id", tuple(CHIP_PUBLICATION_SCHEDULES))
def test_morning_dispatches_on_t_plus_1_resolve_to_session_t(
    taipei_hm: tuple[int, int],
    connector_id: str,
) -> None:
    """At 07:30 and 08:30 Taipei on T+1, all six chip profiles have published session T."""
    now_utc = _taipei_dt(2026, 11, 19, taipei_hm[0], taipei_hm[1]).astimezone(timezone.utc)
    assert latest_published_chip_session(connector_id, now_utc, is_session_day=_twse_session_day) == date(2026, 11, 18)


def test_tpex_staggered_evening_window_between_2015_and_2215_taipei() -> None:
    """Between 20:15 and 22:14 Taipei on T, TPEx 3insti has published T while TPEx margin still serves T-1."""
    probe_2159_utc = datetime(2026, 11, 18, 13, 59, 45, tzinfo=timezone.utc)  # 21:59:45 Taipei
    assert (
        latest_published_chip_session(
            "tw-official-tpex-institutional-flow", probe_2159_utc, is_session_day=_twse_session_day
        )
        == date(2026, 11, 18)
    )
    assert (
        latest_published_chip_session(
            "tw-official-tpex-margin-balances", probe_2159_utc, is_session_day=_twse_session_day
        )
        == date(2026, 11, 17)
    )
    for next_morning_cid in (
        "tw-official-twse-margin-balances",
        "tw-taifex-institutional-positions",
        "tw-taifex-put-call",
        "tw-taifex-tx-daily",
        "tw-taifex-futures-options-chip",
    ):
        assert (
            latest_published_chip_session(next_morning_cid, probe_2159_utc, is_session_day=_twse_session_day)
            == date(2026, 11, 17)
        )


@pytest.mark.parametrize("connector_id", tuple(CHIP_PUBLICATION_SCHEDULES))
def test_friday_to_monday_and_evidenced_holidays(connector_id: str) -> None:
    # Friday 2026-11-13 at 18:50 Taipei -> Thursday 2026-11-12 for all 6 profiles.
    fri_afternoon_utc = _taipei_dt(2026, 11, 13, 18, 50).astimezone(timezone.utc)
    assert (
        latest_published_chip_session(connector_id, fri_afternoon_utc, is_session_day=_twse_session_day)
        == date(2026, 11, 12)
    )

    # Saturday 2026-11-14 at 11:18 Taipei (2026-11-14T03:18:52Z probe) -> Friday 2026-11-13 for all 6 profiles.
    sat_morning_utc = datetime(2026, 11, 14, 3, 18, 52, tzinfo=timezone.utc)
    assert (
        latest_published_chip_session(connector_id, sat_morning_utc, is_session_day=_twse_session_day)
        == date(2026, 11, 13)
    )

    # Monday 2026-11-16 at 04:00 Taipei (UTC still Sunday 2026-11-15T20:00:00Z) -> Friday 2026-11-13.
    mon_early_utc = datetime(2026, 11, 15, 20, 0, 0, tzinfo=timezone.utc)
    assert (
        latest_published_chip_session(connector_id, mon_early_utc, is_session_day=_twse_session_day)
        == date(2026, 11, 13)
    )

    # Monday 2026-11-16 at 15:40 Taipei -> still Friday 2026-11-13 (Monday not yet published).
    mon_afternoon_utc = _taipei_dt(2026, 11, 16, 15, 40).astimezone(timezone.utc)
    assert (
        latest_published_chip_session(connector_id, mon_afternoon_utc, is_session_day=_twse_session_day)
        == date(2026, 11, 13)
    )

    # Evidenced holiday: Friday 2026-10-09 (Double Tenth Day observed).
    # On Monday 2026-10-12 at 08:30 Taipei, latest published session is Thursday 2026-10-08.
    after_double_tenth_utc = _taipei_dt(2026, 10, 12, 8, 30).astimezone(timezone.utc)
    assert (
        latest_published_chip_session(connector_id, after_double_tenth_utc, is_session_day=_twse_session_day)
        == date(2026, 10, 8)
    )

    # Evidenced holiday: Friday 2026-10-23 (Retrocession Day compensatory holiday in TWSE calendar).
    # On Monday 2026-10-26 at 08:30 Taipei, latest published session is Thursday 2026-10-22.
    after_retrocession_utc = _taipei_dt(2026, 10, 26, 8, 30).astimezone(timezone.utc)
    assert (
        latest_published_chip_session(connector_id, after_retrocession_utc, is_session_day=_twse_session_day)
        == date(2026, 10, 22)
    )


@pytest.mark.parametrize("connector_id", tuple(CHIP_PUBLICATION_SCHEDULES))
def test_evaluate_chip_provider_session_distinguishes_not_yet_published_from_late(connector_id: str) -> None:
    session_t = date(2026, 11, 18)
    session_t_minus_1 = date(2026, 11, 17)
    pub_dt = expected_chip_publication_datetime(connector_id, session_t)
    schedule = get_chip_publication_schedule(connector_id)

    # 1. Provider serves session T after publication time -> published (ok).
    at_30m = (pub_dt + timedelta(minutes=30)).astimezone(timezone.utc)
    ok_verdict = evaluate_chip_provider_session(
        connector_id,
        provider_session=session_t.isoformat(),
        now=at_30m,
        is_session_day=_twse_session_day,
    )
    assert ok_verdict.status == "published"
    assert ok_verdict.reason == "published"
    assert ok_verdict.is_failure is False
    assert ok_verdict.expected_session == session_t
    assert ok_verdict.provider_session == "2026-11-18"

    # 2. Provider still serves T-1 within max_publication_delay (e.g. +40m and exact +150m bound) -> not_yet_published.
    for delta in (timedelta(minutes=40), schedule.max_publication_delay):
        within_bound = (pub_dt + delta).astimezone(timezone.utc)
        pending = evaluate_chip_provider_session(
            connector_id,
            provider_session=session_t_minus_1.isoformat(),
            now=within_bound,
            is_session_day=_twse_session_day,
        )
        assert pending.status == "not_yet_published"
        assert pending.reason == "not_yet_published"
        assert pending.is_failure is False
        assert pending.provider_session == "2026-11-17"
        assert pending.expected_session == session_t
        assert "2026-11-17" in pending.detail and "2026-11-18" in pending.detail
        assert "not_yet_published" in pending.detail

    # 3. Provider still serves T-1 past max_publication_delay (+150m + 1s) -> provider_publication_late (red failure).
    past_bound = (pub_dt + schedule.max_publication_delay + timedelta(seconds=1)).astimezone(timezone.utc)
    late = evaluate_chip_provider_session(
        connector_id,
        provider_session=session_t_minus_1.isoformat(),
        now=past_bound,
        is_session_day=_twse_session_day,
    )
    assert late.status == "provider_publication_late"
    assert late.reason == "provider_publication_late"
    assert late.is_failure is True
    assert late.provider_session == "2026-11-17"
    assert late.expected_session == session_t
    assert late.delay_seconds == int(schedule.max_publication_delay.total_seconds()) + 1
    assert "provider_publication_late" in late.detail
    assert "2026-11-17" in late.detail and "2026-11-18" in late.detail

    # 4. Missing provider session -> session_mismatch (red failure); unclosed today -> future_session.
    for bad_session in ("", None):
        mismatch = evaluate_chip_provider_session(
            connector_id,
            provider_session=bad_session,
            now=at_30m,
            is_session_day=_twse_session_day,
        )
        assert mismatch.status == "session_mismatch"
        assert mismatch.is_failure is True
        assert "2026-11-18" in mismatch.detail

    future = evaluate_chip_provider_session(
        connector_id,
        provider_session="2026-11-19",
        now=at_30m,
        is_session_day=_twse_session_day,
    )
    assert future.status == "future_session"
    assert future.reason == "future_session"
    assert future.is_failure is True
    assert "2026-11-18" in future.detail


@pytest.mark.parametrize("connector_id", tuple(CHIP_PUBLICATION_SCHEDULES))
def test_evaluate_chip_provider_session_accepts_published_early_and_rejects_future_session(
    connector_id: str,
) -> None:
    # 1. On session day T (2026-11-13) after 13:30 Taipei close (at 13:30:00, 19:00:00 Taipei,
    # and 10 minutes before T's scheduled publication time), scheduled session is T-1 (2026-11-12),
    # so provider serving T (2026-11-13) is published_early.
    pub_t = expected_chip_publication_datetime(connector_id, date(2026, 11, 13))
    for now_t in (
        _taipei_dt(2026, 11, 13, 13, 30, 0),
        _taipei_dt(2026, 11, 13, 19, 0, 0),
        pub_t - timedelta(minutes=10),
    ):
        early = evaluate_chip_provider_session(
            connector_id,
            provider_session="2026-11-13",
            now=now_t.astimezone(timezone.utc),
            is_session_day=_twse_session_day,
        )
        assert early.status == "published_early"
        assert early.reason == "published_early"
        assert early.is_failure is False
        assert early.provider_session == "2026-11-13"
        assert early.expected_session == date(2026, 11, 12)
        assert early.delay_seconds == 0
        assert "published_early" in early.detail

    # 2. On session day T (2026-11-13) BEFORE 13:30 Taipei close (at 10:48:00 and 13:29:59 Taipei),
    # provider serving T (2026-11-13) is future_session and fails.
    for now_t in (
        _taipei_dt(2026, 11, 13, 10, 48, 0),
        _taipei_dt(2026, 11, 13, 13, 29, 59),
    ):
        unclosed = evaluate_chip_provider_session(
            connector_id,
            provider_session="2026-11-13",
            now=now_t.astimezone(timezone.utc),
            is_session_day=_twse_session_day,
        )
        assert unclosed.status == "future_session"
        assert unclosed.reason == "future_session"
        assert unclosed.is_failure is True
        assert unclosed.provider_session == "2026-11-13"
        assert unclosed.expected_session == date(2026, 11, 12)
        assert "requested session '2026-11-12'" in unclosed.detail

    # 3. A session date after the Taipei date of now is future_session even after today's 13:30 close.
    after_today = evaluate_chip_provider_session(
        connector_id,
        provider_session="2026-11-16",
        now=_taipei_dt(2026, 11, 13, 19, 0, 0).astimezone(timezone.utc),
        is_session_day=_twse_session_day,
    )
    assert after_today.status == "future_session"
    assert after_today.reason == "future_session"
    assert after_today.is_failure is True

    # 4. A non-session day (weekend or holiday) newer than expected_session and <= latest closed date
    # is rejected as session_mismatch.
    weekend_early = evaluate_chip_provider_session(
        connector_id,
        provider_session="2026-11-14",  # Saturday
        now=_taipei_dt(2026, 11, 14, 15, 0, 0).astimezone(timezone.utc),
        is_session_day=_twse_session_day,
    )
    assert weekend_early.status == "session_mismatch"
    assert weekend_early.is_failure is True


def test_expected_finmind_fundamental_period_ends_compares_same_kind() -> None:
    # Monthly revenue: after the 10th of the month, only the prior month-end is expected;
    # before the 10th, both the statutorily due month-end and the newly closed prior month-end are accepted.
    assert expected_finmind_fundamental_period_ends("tw_monthly_revenue", date(2026, 11, 17)) == (
        date(2026, 10, 31),
    )
    assert expected_finmind_fundamental_period_ends("tw_monthly_revenue", date(2026, 11, 10)) == (
        date(2026, 10, 31),
    )
    assert expected_finmind_fundamental_period_ends("tw_monthly_revenue", date(2026, 11, 9)) == (
        date(2026, 9, 30),
        date(2026, 10, 31),
    )

    # Quarterly statements: Q3 (2026-09-30) is statutorily due on 2026-11-14.
    assert expected_finmind_fundamental_period_ends("tw_financial_statement", date(2026, 11, 17)) == (
        date(2026, 9, 30),
    )
    assert expected_finmind_fundamental_period_ends("tw_financial_statement", date(2026, 11, 13)) == (
        date(2026, 6, 30),
        date(2026, 9, 30),
    )

    # Valuation is session-granularity.
    assert expected_finmind_fundamental_period_ends("tw_valuation_bwibbu", date(2026, 11, 17)) == (
        date(2026, 11, 17),
    )


# --- SOURCE-TW-SUSPENSION-SAME-DAY-COVERAGE-BEFORE-SEARCH-20261203: hosted publication-due slot -----
from types import SimpleNamespace as _NS_due

from services.source_ingestion.chip_publication_schedule import (
    COLLECTOR_PUBLICATION_DUE_SCHEDULES,
    collector_publication_due_at,
)
from services.source_ingestion.runtime import SourceIngestionRuntime as _Runtime_due

_SUSP = "collector-tw-trading-suspension"
_UTC = timezone.utc


def _z(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _freshness(connector_id: str, last_success: str, now: str) -> dict:
    from services.source_ingestion.scheduler import IngestReceipt

    receipt = IngestReceipt(
        ingest_run_id="r1", connector_id=connector_id, status="completed", trigger_type="scheduled",
        trace_id="due", started_at=last_success, finished_at=last_success, created_at=last_success,
        raw_count=1, normalized_count=1, rejected_count=0, watermark=None,
        source_timestamp=last_success, source_timestamp_status="valid",
    )
    runtime = _Runtime_due.__new__(_Runtime_due)
    runtime.DEFAULT_STALE_THRESHOLD_SECONDS = 86400
    runtime.SOURCE_TIMESTAMP_FUTURE_TOLERANCE_SECONDS = 300
    # the persisted connector_schedule row, unchanged: interval_seconds 86400
    return runtime._connector_freshness_summary_from_snapshot(
        connector_id, connector_metadata={}, schedule=_NS_due(enabled=True, interval_seconds=86400),
        watermark=None, runs=(), receipts=[receipt], now=_z(now),
    )


def test_suspension_publication_slot_is_1530_taipei_on_session_days_only() -> None:
    schedule = COLLECTOR_PUBLICATION_DUE_SCHEDULES[_SUSP]
    assert schedule.publication_time_taipei.isoformat() == "15:30:00" and schedule.publication_day_offset == 0
    assert _SUSP not in CHIP_PUBLICATION_SCHEDULES  # no chip freshness verdict for suspension records
    # Thursday 2026-12-03 after the 00:16Z pull -> 07:30Z the same day
    assert collector_publication_due_at(_SUSP, last_success_at=_z("2026-12-03T00:16:23Z"), is_session_day=None) \
        == _z("2026-12-03T07:30:00Z")
    # after the 07:30Z pull -> Friday 07:30Z; a Friday pull -> Monday (weekend skipped)
    assert collector_publication_due_at(_SUSP, last_success_at=_z("2026-12-03T07:30:41Z"), is_session_day=None) \
        == _z("2026-12-04T07:30:00Z")
    assert collector_publication_due_at(_SUSP, last_success_at=_z("2026-12-04T07:31:00Z"), is_session_day=None) \
        == _z("2026-12-07T07:30:00Z")
    # a governed closure is skipped
    closed = {date(2026, 12, 7)}
    assert collector_publication_due_at(
        _SUSP, last_success_at=_z("2026-12-04T07:31:00Z"), is_session_day=lambda d: d not in closed,
    ) == _z("2026-12-08T07:30:00Z")
    # every other connector keeps its interval-only due time
    for other in ("collector-tw-trading-holidays", "collector-tw-twse-price-history", "tw-official-twse-margin-balances"):
        assert collector_publication_due_at(other, last_success_at=_z("2026-12-03T00:16:23Z")) is None


def test_hosted_suspension_pull_is_due_at_0730z_with_the_unchanged_86400_schedule_row() -> None:
    # observed today: last success 2026-12-03T00:16:23Z, interval 86400 -> next due 2026-12-04T00:16:23Z
    before = _freshness(_SUSP, "2026-12-03T00:16:23Z", "2026-12-03T07:29:00Z")
    assert before["is_due"] is False and before["next_due_at"] == "2026-12-03T07:30:00Z"
    at_slot = _freshness(_SUSP, "2026-12-03T00:16:23Z", "2026-12-03T07:30:00Z")
    assert at_slot["is_due"] is True
    # after the 07:30Z pull the next pull is the next session's slot, earlier than +86400
    after = _freshness(_SUSP, "2026-12-03T07:30:41Z", "2026-12-03T12:00:00Z")
    assert after["is_due"] is False and after["next_due_at"] == "2026-12-04T07:30:00Z"
    # Friday pull: the interval cadence (Saturday 07:31Z) still applies; the slot never suppresses it
    friday = _freshness(_SUSP, "2026-12-04T07:31:00Z", "2026-12-04T08:00:00Z")
    assert friday["next_due_at"] == "2026-12-05T07:31:00Z"


def test_other_collector_connectors_keep_the_interval_due_rule() -> None:
    other = _freshness("collector-tw-trading-holidays", "2026-12-03T00:16:23Z", "2026-12-03T07:30:00Z")
    assert other["is_due"] is False and other["next_due_at"] == "2026-12-04T00:16:23Z"


# TW-OFFICIAL-READBACK-PUBLISHED-SESSION-COVER-20261207
def _utc(y, m, d, h=0, mi=0):
    from datetime import datetime, timezone

    return datetime(y, m, d, h, mi, tzinfo=timezone.utc)


def test_latest_closed_trading_session_monday_morning_is_friday():
    from datetime import date
    from services.source_ingestion.chip_publication_schedule import latest_closed_trading_session

    assert latest_closed_trading_session(_utc(2026, 12, 6, 23, 30), is_session_day=lambda d: True) == date(2026, 12, 4)


def test_latest_closed_trading_session_after_holiday():
    from datetime import date
    from services.source_ingestion.chip_publication_schedule import latest_closed_trading_session

    holiday = date(2026, 12, 8)
    got = latest_closed_trading_session(_utc(2026, 12, 8, 23, 30), is_session_day=lambda d: d != holiday)
    assert got == date(2026, 12, 7)
    got = latest_closed_trading_session(_utc(2026, 12, 9, 1, 0), is_session_day=lambda d: d != holiday)
    assert got == date(2026, 12, 7)


def test_latest_closed_trading_session_tuesday_to_saturday_unchanged():
    from datetime import date
    from services.source_ingestion.chip_publication_schedule import latest_closed_trading_session

    # Wed 2026-12-09 morning -> Tue; Wed after close -> Wed; Saturday -> Fri
    assert latest_closed_trading_session(_utc(2026, 12, 9, 1, 0), is_session_day=lambda d: True) == date(2026, 12, 8)
    assert latest_closed_trading_session(_utc(2026, 12, 9, 6, 0), is_session_day=lambda d: True) == date(2026, 12, 9)
    assert latest_closed_trading_session(_utc(2026, 12, 12, 2, 0), is_session_day=lambda d: True) == date(2026, 12, 11)


def test_finmind_early_published_period_is_fresh_and_missing_required_fails():
    from services.source_ingestion.chip_publication_schedule import finmind_fundamental_publication_fresh

    now = _utc(2026, 12, 7, 10, 50)
    # Nov revenue early-published with statutory timestamp 2026-12-10 (future): newer than required -> fresh
    assert finmind_fundamental_publication_fresh("tw_monthly_revenue", _utc(2026, 12, 10), now)
    # Required Oct period (deadline 2026-11-10) missing: stored timestamp from Sep period -> stale
    assert not finmind_fundamental_publication_fresh("tw_monthly_revenue", _utc(2026, 10, 10), now)


def test_finmind_non_statutory_future_stamps_are_rejected():
    from services.source_ingestion.chip_publication_schedule import finmind_fundamental_publication_fresh

    assert not finmind_fundamental_publication_fresh("tw_monthly_revenue", _utc(2026, 12, 9, 10), _utc(2026, 12, 7, 10, 50))
    assert not finmind_fundamental_publication_fresh("tw_quarterly_statements", _utc(2027, 2, 15, 10), _utc(2027, 1, 5, 10, 50))
    # statutory deadline of the newest closed quarter (Q4 -> 2027-03-31) is not yet closed on 2027-01-05
    assert finmind_fundamental_publication_fresh("tw_quarterly_statements", _utc(2026, 11, 14, 10), _utc(2027, 1, 5, 10, 50))


def test_2027_year_boundary_and_lunar_new_year_session_days() -> None:
    from services.source_ingestion.chip_publication_schedule import governed_chip_session_day, latest_closed_trading_session

    for closed in [date(2027, 1, 1)] + [date(2027, 2, d) for d in (2, 3, 4, 5, 8, 9, 10)]:
        assert governed_chip_session_day(closed) is False, closed
    for session in (date(2026, 12, 31), date(2027, 1, 4), date(2027, 2, 1), date(2027, 2, 11)):
        assert governed_chip_session_day(session) is True, session
    assert latest_closed_trading_session(_taipei_dt(2027, 2, 10, 15, 0)) == date(2027, 2, 1)
    assert latest_closed_trading_session(_taipei_dt(2027, 2, 11, 14, 0)) == date(2027, 2, 11)


# --- TW-CHIP-REFRESH-NONTRADING-DAY-CATCHUP-20261227 -------------------------------------------


@pytest.mark.parametrize("connector_id", tuple(CHIP_PUBLICATION_SCHEDULES))
def test_dec24_through_dec25_holiday_and_weekend_publication_cutoffs(connector_id: str) -> None:
    schedule = get_chip_publication_schedule(connector_id)
    pub_dec24 = expected_chip_publication_datetime(connector_id, date(2026, 12, 24))
    # 1 second before publication: still 2026-12-23 (never 2026-12-24 prematurely).
    assert (
        latest_published_chip_session(
            connector_id,
            (pub_dec24 - timedelta(seconds=1)).astimezone(timezone.utc),
            is_session_day=_twse_session_day,
        )
        == date(2026, 12, 23)
    )
    # At publication, holiday morning (12/25 07:30, 08:25 Taipei), and weekend (12/26, 12/27): 2026-12-24.
    for ts in (
        pub_dec24,
        _taipei_dt(2026, 12, 25, 7, 30),
        _taipei_dt(2026, 12, 25, 8, 25),
        _taipei_dt(2026, 12, 26, 7, 30),
        _taipei_dt(2026, 12, 26, 8, 25),
        _taipei_dt(2026, 12, 27, 20, 0),
    ):
        assert (
            latest_published_chip_session(
                connector_id, ts.astimezone(timezone.utc), is_session_day=_twse_session_day
            )
            == date(2026, 12, 24)
        ), (connector_id, ts.isoformat())
    if schedule.publication_day_offset == 1:
        assert (
            latest_published_chip_session(
                connector_id,
                _taipei_dt(2026, 12, 25, 5, 39, 59).astimezone(timezone.utc),
                is_session_day=_twse_session_day,
            )
            == date(2026, 12, 23)
        )


@pytest.mark.parametrize("connector_id", tuple(CHIP_PUBLICATION_SCHEDULES))
@pytest.mark.parametrize(
    ("expected_session", "check_times"),
    [
        (
            date(2026, 2, 11),
            [_taipei_dt(2026, 2, d, 8, 25) for d in (12, 13, 14, 16, 18, 20, 22)],
        ),
        (
            date(2027, 2, 1),
            [_taipei_dt(2027, 2, d, 8, 25) for d in (2, 3, 5, 6, 8, 10)],
        ),
        (
            date(2026, 10, 22),
            [_taipei_dt(2026, 10, d, 8, 25) for d in (23, 24, 25, 26)],
        ),
    ],
)
def test_multiday_holiday_resolves_to_last_published_trading_session(
    connector_id: str, expected_session: date, check_times: list[datetime]
) -> None:
    from services.source_ingestion.chip_publication_schedule import governed_chip_session_day

    for ts in check_times:
        assert (
            latest_published_chip_session(
                connector_id, ts.astimezone(timezone.utc), is_session_day=governed_chip_session_day
            )
            == expected_session
        ), (connector_id, ts.isoformat())


def test_makeup_workday_non_trading_vs_calendar_declared_saturday_trading() -> None:
    from services.source_ingestion.chip_publication_schedule import (
        governed_chip_session_day,
        is_governed_calendar_session_day,
        latest_closed_trading_session,
        make_calendar_session_day,
        previous_chip_session,
    )

    # 1. Non-trading Saturday makeup workday (not in trading_days): stays closed, never fabricated.
    non_trading_sat = date(2026, 10, 3)
    assert governed_chip_session_day(non_trading_sat) is False
    cal_no_sat = {"coverage_start": "2026-10-01", "coverage_end": "2026-10-05", "holidays": {}, "trading_days": ["2026-10-01", "2026-10-02", "2026-10-05"]}
    assert is_governed_calendar_session_day(non_trading_sat, cal_no_sat) is False
    is_closed_sat = make_calendar_session_day({}, trading_days=("2026-10-01", "2026-10-02", "2026-10-05"))
    assert latest_published_chip_session("tw-official-twse-margin-balances", _taipei_dt(2026, 10, 4, 8, 25), is_session_day=is_closed_sat) == date(2026, 10, 2)
    assert latest_closed_trading_session(_taipei_dt(2026, 10, 3, 15, 0), is_session_day=is_closed_sat) == date(2026, 10, 2)

    # 2. Calendar-declared Saturday trading makeup day (in trading_days): treated as a real session.
    cal_with_sat = {"coverage_start": "2026-10-01", "coverage_end": "2026-10-05", "holidays": {}, "trading_days": ["2026-10-01", "2026-10-02", "2026-10-03", "2026-10-05"]}
    assert is_governed_calendar_session_day(non_trading_sat, cal_with_sat) is True
    is_trading_sat = make_calendar_session_day({}, trading_days=("2026-10-01", "2026-10-02", "2026-10-03", "2026-10-05"))
    assert latest_closed_trading_session(_taipei_dt(2026, 10, 3, 15, 0), is_session_day=is_trading_sat) == non_trading_sat
    assert latest_published_chip_session("tw-official-twse-margin-balances", _taipei_dt(2026, 10, 4, 8, 25), is_session_day=is_trading_sat) == non_trading_sat
    assert previous_chip_session(date(2026, 10, 5), is_session_day=is_trading_sat) == non_trading_sat
    verdict = evaluate_chip_provider_session(
        "tw-official-twse-margin-balances",
        provider_session="2026-10-03",
        now=_taipei_dt(2026, 10, 4, 8, 25).astimezone(timezone.utc),
        is_session_day=is_trading_sat,
    )
    assert verdict.status == "published" and verdict.is_failure is False


def test_dateless_mi_margn_rebuild_window_and_session_basis_guards() -> None:
    from services.source_ingestion.chip_publication_schedule import (
        ChipSessionUndecidable,
        governed_chip_session_day,
        is_dateless_chip_rebuild_window,
        resolve_chip_row_session,
        verify_margin_session_chain,
    )

    twse = "tw-official-twse-margin-balances"
    # Rebuild window on 2026-12-25 morning (after 2026-12-24 trading day): 05:23:16 <= t < 05:40:00 Taipei.
    assert is_dateless_chip_rebuild_window(twse, _taipei_dt(2026, 12, 25, 5, 23, 15), is_session_day=governed_chip_session_day) is False
    assert is_dateless_chip_rebuild_window(twse, _taipei_dt(2026, 12, 25, 5, 23, 16), is_session_day=governed_chip_session_day) is True
    assert is_dateless_chip_rebuild_window(twse, _taipei_dt(2026, 12, 25, 5, 39, 59), is_session_day=governed_chip_session_day) is True
    assert is_dateless_chip_rebuild_window(twse, _taipei_dt(2026, 12, 25, 5, 40, 0), is_session_day=governed_chip_session_day) is False
    # 2026-12-26 morning follows holiday 2026-12-25 (no overnight rebuild).
    assert is_dateless_chip_rebuild_window(twse, _taipei_dt(2026, 12, 26, 5, 30, 0), is_session_day=governed_chip_session_day) is False
    # Dated profiles never trigger the dateless rebuild window.
    assert is_dateless_chip_rebuild_window("tw-official-tpex-margin-balances", _taipei_dt(2026, 12, 25, 5, 30, 0), is_session_day=governed_chip_session_day) is False
    with pytest.raises(ValueError, match="timezone-aware"):
        is_dateless_chip_rebuild_window(twse, datetime(2026, 12, 25, 5, 30))

    # resolve_chip_row_session rejects non-trading row dates when a calendar predicate is supplied.
    for bad in ("2026-12-25", "2026-12-26"):
        with pytest.raises(ChipSessionUndecidable, match="not a trading session day"):
            resolve_chip_row_session(twse, bad, _taipei_dt(2026, 12, 26, 8, 25), is_session_day=governed_chip_session_day)

    # Chain check on 2026-12-24 catchup accepts matching previous balances and rejects stale 2026-12-23 payload.
    stored_1223 = {f"{1000 + i}": {"margin_balance": 200 + i, "short_balance": 10 + i} for i in range(20)}
    good_1224 = [{"symbol": f"{1000 + i}", "margin_previous_balance": 200 + i, "short_previous_balance": 10 + i} for i in range(20)]
    stale_1223 = [{"symbol": f"{1000 + i}", "margin_previous_balance": 150 + i, "short_previous_balance": 5 + i} for i in range(20)]
    assert verify_margin_session_chain(twse, date(2026, 12, 24), good_1224, stored_1223)["status"] == "chain_verified"
    with pytest.raises(ChipSessionUndecidable, match="refusing to store"):
        verify_margin_session_chain(twse, date(2026, 12, 24), stale_1223, stored_1223)


def test_margin_chain_requires_comparable_numeric_evidence() -> None:
    from services.source_ingestion.chip_publication_schedule import ChipSessionUndecidable, verify_margin_session_chain

    twse = "tw-official-twse-margin-balances"
    # 10 overlapping symbols: 9 missing both balances (None) + 1 numeric mismatched -> must NOT count None == None.
    stored_9_none = {f"{1000 + i}": {"margin_balance": None, "short_balance": None} for i in range(10)}
    stored_9_none["1000"] = {"margin_balance": 100, "short_balance": 20}
    rows_9_none_mismatch = [
        {"symbol": f"{1000 + i}", "margin_previous_balance": None, "short_previous_balance": None}
        for i in range(10)
    ]
    rows_9_none_mismatch[0] = {"symbol": "1000", "margin_previous_balance": 999, "short_previous_balance": 20}
    with pytest.raises(ChipSessionUndecidable, match="matched 0, mismatched 1, uncomparable 9"):
        verify_margin_session_chain(twse, date(2026, 12, 24), rows_9_none_mismatch, stored_9_none)

    # 9 missing + 1 numeric matched: 1/10 < 90% threshold -> refused.
    rows_9_none_match = [dict(r) for r in rows_9_none_mismatch]
    rows_9_none_match[0] = {"symbol": "1000", "margin_previous_balance": 100, "short_previous_balance": 20}
    with pytest.raises(ChipSessionUndecidable, match="matched 1, mismatched 0, uncomparable 9"):
        verify_margin_session_chain(twse, date(2026, 12, 24), rows_9_none_match, stored_9_none)

    # All missing 2/2 -> refused.
    stored_2_none = {"2330": {"margin_balance": None, "short_balance": None},
                     "2317": {"margin_balance": None, "short_balance": None}}
    rows_2_none = [{"symbol": "2330", "margin_previous_balance": None, "short_previous_balance": None},
                   {"symbol": "2317", "margin_previous_balance": None, "short_previous_balance": None}]
    with pytest.raises(ChipSessionUndecidable, match="matched 0, mismatched 0, uncomparable 2"):
        verify_margin_session_chain(twse, date(2026, 12, 24), rows_2_none, stored_2_none)

    # Boolean False/True must never be treated as numeric 0/1.
    stored_bool = {"2330": {"margin_balance": 0, "short_balance": 1}}
    rows_bool = [{"symbol": "2330", "margin_previous_balance": False, "short_previous_balance": True}]
    with pytest.raises(ChipSessionUndecidable, match="matched 0, mismatched 0, uncomparable 1"):
        verify_margin_session_chain(twse, date(2026, 12, 24), rows_bool, stored_bool)

    # Legitimate zero balances match and preserve the 90% threshold (9/10 accepted, 8/10 refused).
    stored_10 = {f"{1000 + i}": {"margin_balance": 0 if i < 3 else 100 + i, "short_balance": 0 if i < 5 else 10 + i}
                 for i in range(10)}
    rows_10_9match = [
        {"symbol": f"{1000 + i}",
         "margin_previous_balance": 999 if i == 9 else (0 if i < 3 else 100 + i),
         "short_previous_balance": 0 if i < 5 else 10 + i}
        for i in range(10)
    ]
    res = verify_margin_session_chain(twse, date(2026, 12, 24), rows_10_9match, stored_10)
    assert res["status"] == "chain_verified" and res["matched_count"] == 9 and res["mismatched_count"] == 1
    rows_10_8match = [dict(r) for r in rows_10_9match]
    rows_10_8match[8]["margin_previous_balance"] = 888
    with pytest.raises(ChipSessionUndecidable, match="matched 8, mismatched 2"):
        verify_margin_session_chain(twse, date(2026, 12, 24), rows_10_8match, stored_10)

    # Single-side numeric equal (other side None on both) is accepted; one-sided missing is rejected.
    stored_single = {"2330": {"margin_balance": 100, "short_balance": None}}
    rows_single_ok = [{"symbol": "2330", "margin_previous_balance": 100, "short_previous_balance": None}]
    assert verify_margin_session_chain(twse, date(2026, 12, 24), rows_single_ok, stored_single)["matched_count"] == 1
    stored_both = {"2330": {"margin_balance": 100, "short_balance": 50}}
    rows_one_missing = [{"symbol": "2330", "margin_previous_balance": 100, "short_previous_balance": None}]
    with pytest.raises(ChipSessionUndecidable, match="matched 0, mismatched 1"):
        verify_margin_session_chain(twse, date(2026, 12, 24), rows_one_missing, stored_both)


def test_gap_bridge_requires_comparable_numeric_evidence() -> None:
    from services.source_ingestion.chip_publication_schedule import ChipSessionUndecidable, verify_margin_session_chain

    twse = "tw-official-twse-margin-balances"
    kw = {"compared_session": date(2026, 12, 22), "missing_sessions": (date(2026, 12, 23),)}
    stored_2330 = {"2330": {"margin_balance": 100, "short_balance": 20}}

    # Zero symbol overlap, missing incoming balances, missing stored balances, missing only prev/own -> refused.
    for _label, rows, stored in (
        ("zero_overlap", [{"symbol": "1101", "margin_previous_balance": 10, "short_previous_balance": 1,
                           "margin_balance": 20, "short_balance": 2}], stored_2330),
        ("incoming_none", [{"symbol": "2330", "margin_previous_balance": None, "short_previous_balance": None,
                            "margin_balance": None, "short_balance": None}], stored_2330),
        ("stored_none", [{"symbol": "2330", "margin_previous_balance": 10, "short_previous_balance": 1,
                          "margin_balance": 20, "short_balance": 2}],
         {"2330": {"margin_balance": None, "short_balance": None}}),
        ("missing_prev_only", [{"symbol": "2330", "margin_previous_balance": None, "short_previous_balance": None,
                                "margin_balance": 20, "short_balance": 2}], stored_2330),
        ("missing_own_only", [{"symbol": "2330", "margin_previous_balance": 10, "short_previous_balance": 1,
                               "margin_balance": None, "short_balance": None}], stored_2330),
    ):
        with pytest.raises(ChipSessionUndecidable, match="no comparable numeric"):
            verify_margin_session_chain(twse, date(2026, 12, 24), rows, stored, **kw)

    # 9/10 missing balances -> insufficient comparable numeric balances (< 90%).
    stored_10 = {f"{1000 + i}": {"margin_balance": 100 + i, "short_balance": 10 + i} for i in range(10)}
    rows_9_missing = [
        {"symbol": f"{1000 + i}", "margin_previous_balance": None, "short_previous_balance": None,
         "margin_balance": None, "short_balance": None}
        for i in range(10)
    ]
    rows_9_missing[0] = {"symbol": "1000", "margin_previous_balance": 500, "short_previous_balance": 50,
                         "margin_balance": 600, "short_balance": 60}
    with pytest.raises(ChipSessionUndecidable, match="insufficient comparable numeric"):
        verify_margin_session_chain(twse, date(2026, 12, 24), rows_9_missing, stored_10, **kw)

    # Valid numeric gap bridge including legitimate zero balances succeeds.
    stored_zero = {"2330": {"margin_balance": 0, "short_balance": 0}}
    rows_valid = [{"symbol": "2330", "margin_previous_balance": 50, "short_previous_balance": 0,
                   "margin_balance": 60, "short_balance": 0}]
    bridged = verify_margin_session_chain(twse, date(2026, 12, 24), rows_valid, stored_zero, **kw)
    assert bridged["status"] == "gap_bridged" and bridged["compared_session"] == "2026-12-22"

    # Earlier session and repeated session (including zero balances and dropped short_balance) are refused.
    for match, rows, stored in (
        ("earlier session", [{"symbol": "2330", "margin_previous_balance": 0, "short_previous_balance": 0,
                              "margin_balance": 60, "short_balance": 10}], stored_zero),
        ("repeats the stored session", [{"symbol": "2330", "margin_previous_balance": 50, "short_previous_balance": 5,
                                         "margin_balance": 0, "short_balance": 0}], stored_zero),
        ("repeats the stored session", [{"symbol": "2330", "margin_previous_balance": 50, "short_previous_balance": 5,
                                         "margin_balance": 100, "short_balance": None}], stored_2330),
    ):
        with pytest.raises(ChipSessionUndecidable, match=match):
            verify_margin_session_chain(twse, date(2026, 12, 24), rows, stored, **kw)


def test_margin_gap_bridge_rejects_replay_matching_earlier_anchor() -> None:
    """Codex2 R3 Finding 2: replay of 12/21 (80,90) with 12/22 (90,100) stored and 12/23 missing must fail closed."""
    from services.source_ingestion.chip_publication_schedule import ChipSessionUndecidable, verify_margin_session_chain

    twse = "tw-official-twse-margin-balances"
    stored_1222 = {f"{1000 + i}": {"margin_balance": 100 + i, "short_balance": 50 + i,
                                    "margin_previous_balance": 90 + i, "short_previous_balance": 50 + i} for i in range(20)}
    stored_1221 = {f"{1000 + i}": {"margin_balance": 90 + i, "short_balance": 50 + i,
                                    "margin_previous_balance": 80 + i, "short_previous_balance": 50 + i} for i in range(20)}
    replay_1221 = [{"symbol": f"{1000 + i}", "margin_previous_balance": 80 + i, "margin_balance": 90 + i,
                    "short_previous_balance": 50 + i, "short_balance": 50 + i} for i in range(20)]
    fresh_1224 = [{"symbol": f"{1000 + i}", "margin_previous_balance": 110 + i, "margin_balance": 120 + i,
                   "short_previous_balance": 50 + i, "short_balance": 50 + i} for i in range(20)]
    with pytest.raises(ChipSessionUndecidable, match="predates stored session|repeats stored session"):
        verify_margin_session_chain(
            twse, date(2026, 12, 24), replay_1221, stored_1222,
            compared_session=date(2026, 12, 22), missing_sessions=(date(2026, 12, 23),),
            earlier_sessions=((date(2026, 12, 21), stored_1221),),
        )
    # Also rejected when 12/22 lacks stored previous balances because 12/21 anchor catches the repeat.
    stored_1222_no_prev = {k: {"margin_balance": v["margin_balance"], "short_balance": v["short_balance"]} for k, v in stored_1222.items()}
    with pytest.raises(ChipSessionUndecidable, match="repeats stored session 2026-12-21"):
        verify_margin_session_chain(
            twse, date(2026, 12, 24), replay_1221, stored_1222_no_prev,
            compared_session=date(2026, 12, 22), missing_sessions=(date(2026, 12, 23),),
            earlier_sessions=((date(2026, 12, 21), stored_1221),),
        )
    bridged = verify_margin_session_chain(
        twse, date(2026, 12, 24), fresh_1224, stored_1222,
        compared_session=date(2026, 12, 22), missing_sessions=(date(2026, 12, 23),),
        earlier_sessions=((date(2026, 12, 21), stored_1221),),
    )
    assert bridged["status"] == "gap_bridged"
    assert bridged["compared_sessions"] == ["2026-12-22", "2026-12-21"]
