"""Measured provider publication schedule for Taiwan official & TAIFEX chip and contract profiles.

Each of the six governed Taiwan chip refresh profiles in ``TW_CHIP_REFRESH_PROFILES``
and the TAIFEX stock-futures contract refresh (``tw-taifex-futures-options-chip`` with
dataset ``taifex_ssf_contracts``) fetches an unparameterized "current snapshot" endpoint
from TWSE OpenAPI, TPEx OpenAPI, or TAIFEX OpenAPI. None of those endpoints publishes
session ``T`` at the ``13:30`` Asia/Taipei cash close:

- TPEx ``tpex_3insti_daily_trading`` publishes session ``T`` around ``20:00:17`` Taipei
  on day ``T`` (scheduled with a 15-minute margin at ``20:15`` Taipei on ``T``).
- TPEx ``tpex_mainboard_margin_balance`` publishes session ``T`` around ``22:00:07``
  Taipei on day ``T`` (at ``20:00:07`` Taipei its HTTP ``Last-Modified`` header rotates
  while the JSON body still carries ``Date == T-1``; scheduled with a 15-minute margin
  at ``22:15`` Taipei on ``T``).
- TWSE ``MI_MARGN`` publishes session ``T`` in the next-morning OpenAPI rebuild around
  ``05:23:16`` Taipei on ``T+1`` (scheduled with a 17-minute margin at ``05:40`` Taipei
  on ``T+1``).
- TAIFEX ``MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate``,
  ``PutCallRatio``, and ``DailyMarketReportFut`` publish session ``T`` in the
  next-morning OpenAPI rebuild around ``06:36:02``–``06:36:26`` Taipei on ``T+1``
  (scheduled with a 14-minute margin at ``06:50`` Taipei on ``T+1``).
- TAIFEX stock-futures contracts (``tw-taifex-futures-options-chip`` /
  ``taifex_ssf_contracts``) join ``DailyMarketReportFut`` (``06:36:02`` Taipei ``T+1``),
  ``SingleStockFuturesMargining`` (``06:37:00`` Taipei ``T+1``),
  ``SingleStockFuturesETFMargining`` (``06:37:02`` Taipei ``T+1``), and
  ``FinalSettlementPriceSSF`` (``06:39:14`` Taipei ``T+1``); scheduled with an
  11-minute margin after final settlement (13 minutes after margin tables) at ``06:50``
  Taipei on ``T+1``.

Asking these providers for session ``T`` during the afternoon (``14:40``, ``15:40``,
``18:50`` Taipei) guaranteed a session mismatch after stopping the steady collector
controller and recreating ``source-ingest``. By resolving the latest session each
provider has actually published at ``now``, preflight returns ``noop`` (``already_fresh``)
before any container mutation whenever the latest published session is already stored.
"""

from __future__ import annotations

import json
import os
import subprocess
import zlib
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import math
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .connector_definitions import TW_CHIP_REFRESH_PROFILES

TAIPEI_TZ = timezone(timedelta(hours=8))
DEFAULT_MAX_PUBLICATION_DELAY = timedelta(hours=2, minutes=30)

OFFICIAL_CHIP_REFRESH_PROFILES: dict[str, dict[str, Any]] = {
    **{
        connector_id: dict(profile)
        for connector_id, profile in TW_CHIP_REFRESH_PROFILES.items()
        if profile.get("base") != "tw-finmind-fundamentals" and not profile.get("company_profile")
    },
    "tw-taifex-futures-options-chip": {
        "base": "tw-taifex-futures-options-chip",
        "dataset": "taifex_ssf_contracts",
        "schema_hash": "tw_taifex_ssf_contracts.v1",
    },
}


@dataclass(frozen=True)
class ChipPublicationSchedule:
    """Measured publication schedule and bounded delay tolerance for one chip profile."""

    connector_id: str
    dataset: str
    provider: str
    endpoint: str
    earliest_observed_publication_time_taipei: time
    safety_margin_minutes: int
    publication_time_taipei: time
    publication_day_offset: int
    max_publication_delay: timedelta = DEFAULT_MAX_PUBLICATION_DELAY
    body_date_field: str | None = None
    notes: str = ""

    def expected_publication_datetime(self, session_date: date) -> datetime:
        """Return the Taipei datetime when ``session_date`` is scheduled to be published."""
        publish_calendar_day = session_date + timedelta(days=self.publication_day_offset)
        return datetime.combine(publish_calendar_day, self.publication_time_taipei, tzinfo=TAIPEI_TZ)


@dataclass(frozen=True)
class ChipPublicationVerdict:
    """Result of comparing a provider's served session date against the expected published session."""

    connector_id: str
    status: str
    reason: str
    is_failure: bool
    provider_session: str
    expected_session: date
    expected_published_at: datetime
    checked_at: datetime
    delay_seconds: int
    max_delay_seconds: int
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "connector_id": self.connector_id,
            "status": self.status,
            "reason": self.reason,
            "reason_code": self.reason,
            "is_failure": self.is_failure,
            "provider_session": self.provider_session,
            "expected_session": self.expected_session.isoformat(),
            "expected_published_at": self.expected_published_at.isoformat(),
            "checked_at": self.checked_at.isoformat(),
            "delay_seconds": self.delay_seconds,
            "max_delay_seconds": self.max_delay_seconds,
            "detail": self.detail,
        }


CHIP_PUBLICATION_SCHEDULES: dict[str, ChipPublicationSchedule] = {
    "tw-official-twse-margin-balances": ChipPublicationSchedule(
        connector_id="tw-official-twse-margin-balances",
        dataset="tw_margin_short_balance",
        provider="TWSE",
        endpoint="https://openapi.twse.com.tw/v1/exchangeReport/MI_MARGN",
        earliest_observed_publication_time_taipei=time(5, 23, 16),
        safety_margin_minutes=17,
        publication_time_taipei=time(5, 40),
        publication_day_offset=1,
        max_publication_delay=DEFAULT_MAX_PUBLICATION_DELAY,
        body_date_field=None,
        notes=(
            "TWSE OpenAPI MI_MARGN rebuilds overnight at ~05:23 Taipei on calendar day T+1 "
            "(Last-Modified: Tue, 17 Nov 2026 21:23:16 GMT for session 2026-11-17). "
            "Payload rows carry no Date field."
        ),
    ),
    "tw-official-tpex-margin-balances": ChipPublicationSchedule(
        connector_id="tw-official-tpex-margin-balances",
        dataset="tw_margin_short_balance",
        provider="TPEx",
        endpoint="https://www.tpex.org.tw/openapi/v1/tpex_mainboard_margin_balance",
        earliest_observed_publication_time_taipei=time(22, 0, 7),
        safety_margin_minutes=15,
        publication_time_taipei=time(22, 15),
        publication_day_offset=0,
        max_publication_delay=DEFAULT_MAX_PUBLICATION_DELAY,
        body_date_field="Date",
        notes=(
            "At 20:00:07 Taipei (12:00:07 GMT) TPEx updates Last-Modified while the JSON body "
            "still serves Date=T-1 (668 rows on 2026-11-18). The body switches to Date=T "
            "(1151118, 923 rows) at 22:00:07 Taipei (14:00:07 GMT)."
        ),
    ),
    "tw-official-tpex-institutional-flow": ChipPublicationSchedule(
        connector_id="tw-official-tpex-institutional-flow",
        dataset="tw_institutional_flow",
        provider="TPEx",
        endpoint="https://www.tpex.org.tw/openapi/v1/tpex_3insti_daily_trading",
        earliest_observed_publication_time_taipei=time(20, 0, 17),
        safety_margin_minutes=15,
        publication_time_taipei=time(20, 15),
        publication_day_offset=0,
        max_publication_delay=DEFAULT_MAX_PUBLICATION_DELAY,
        body_date_field="Date",
        notes=(
            "TPEx 3insti OpenAPI publishes Date=T (ROC YYYMMDD) in the 20:00 Taipei batch "
            "(Last-Modified: Wed, 18 Nov 2026 12:00:17 GMT with Date=1151118)."
        ),
    ),
    "tw-taifex-institutional-positions": ChipPublicationSchedule(
        connector_id="tw-taifex-institutional-positions",
        dataset="taifex_futures_chip",
        provider="TAIFEX",
        endpoint=(
            "https://openapi.taifex.com.tw/v1/"
            "MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate"
        ),
        earliest_observed_publication_time_taipei=time(6, 36, 26),
        safety_margin_minutes=14,
        publication_time_taipei=time(6, 50),
        publication_day_offset=1,
        max_publication_delay=DEFAULT_MAX_PUBLICATION_DELAY,
        body_date_field="Date",
        notes=(
            "TAIFEX OpenAPI rebuilds all daily futures/options snapshots at ~06:36 Taipei on "
            "calendar day T+1 (Last-Modified: Tue, 17 Nov 2026 22:36:26 GMT; throughout "
            "2026-11-18 up to 22:12 Taipei the endpoint still served Date=20261117)."
        ),
    ),
    "tw-taifex-put-call": ChipPublicationSchedule(
        connector_id="tw-taifex-put-call",
        dataset="taifex_options_chip",
        provider="TAIFEX",
        endpoint="https://openapi.taifex.com.tw/v1/PutCallRatio",
        earliest_observed_publication_time_taipei=time(6, 36, 8),
        safety_margin_minutes=14,
        publication_time_taipei=time(6, 50),
        publication_day_offset=1,
        max_publication_delay=DEFAULT_MAX_PUBLICATION_DELAY,
        body_date_field="Date",
        notes=(
            "TAIFEX OpenAPI PutCallRatio rebuilds at ~06:36:08 Taipei on calendar day T+1 "
            "(Last-Modified: Tue, 17 Nov 2026 22:36:08 GMT; throughout 2026-11-18 up to "
            "22:12 Taipei the endpoint still served Date=20261117)."
        ),
    ),
    "tw-taifex-tx-daily": ChipPublicationSchedule(
        connector_id="tw-taifex-tx-daily",
        dataset="taifex_tx_daily",
        provider="TAIFEX",
        endpoint="https://openapi.taifex.com.tw/v1/DailyMarketReportFut",
        earliest_observed_publication_time_taipei=time(6, 36, 2),
        safety_margin_minutes=14,
        publication_time_taipei=time(6, 50),
        publication_day_offset=1,
        max_publication_delay=DEFAULT_MAX_PUBLICATION_DELAY,
        body_date_field="Date",
        notes=(
            "TAIFEX OpenAPI DailyMarketReportFut rebuilds at ~06:36:02 Taipei on calendar day T+1 "
            "(Last-Modified: Tue, 17 Nov 2026 22:36:02 GMT; throughout 2026-11-18 up to "
            "22:12 Taipei the endpoint still served Date=20261117)."
        ),
    ),
    "tw-taifex-futures-options-chip": ChipPublicationSchedule(
        connector_id="tw-taifex-futures-options-chip",
        dataset="taifex_ssf_contracts",
        provider="TAIFEX",
        endpoint="https://openapi.taifex.com.tw/v1/SingleStockFuturesMargining",
        earliest_observed_publication_time_taipei=time(6, 39, 14),
        safety_margin_minutes=11,
        publication_time_taipei=time(6, 50),
        publication_day_offset=1,
        max_publication_delay=DEFAULT_MAX_PUBLICATION_DELAY,
        body_date_field="Date",
        notes=(
            "TAIFEX OpenAPI rebuilds the stock-futures contract tables in the next-morning batch on "
            "calendar day T+1: DailyMarketReportFut at 06:36:02 Taipei (22:36:02 GMT), "
            "SingleStockFuturesMargining at 06:37:00 Taipei (22:37:00 GMT, Date=20261117, 301 rows), "
            "SingleStockFuturesETFMargining at 06:37:02 Taipei (22:37:02 GMT, Date=20261117, 25 rows), "
            "and FinalSettlementPriceSSF at 06:39:14 Taipei (22:39:14 GMT, 330 rows). "
            "Scheduled at 06:50 Taipei on T+1 (13m margin after margin tables, 11m after final settlement)."
        ),
    ),
}

if set(CHIP_PUBLICATION_SCHEDULES) != set(OFFICIAL_CHIP_REFRESH_PROFILES):
    raise RuntimeError(
        "CHIP_PUBLICATION_SCHEDULES must cover every official/TAIFEX chip and contract refresh profile: "
        f"scheduled={sorted(CHIP_PUBLICATION_SCHEDULES)} != expected={sorted(OFFICIAL_CHIP_REFRESH_PROFILES)}"
    )

MEASURED_CHIP_PROVIDER_PROBES: tuple[dict[str, Any], ...] = (
    {
        "probe_id": "2026-11-14-morning-post-publication",
        "probed_at_utc": "2026-11-14T03:18:52Z",
        "probed_at_taipei": "2026-11-14T11:18:52+08:00",
        "latest_closed_session": "2026-11-13",
        "observations": {
            "tw-official-twse-margin-balances": {"http_status": 200, "last_modified": "Fri, 13 Nov 2026 21:23:00 GMT", "row_count": 1309, "body_date_raw": None, "resolved_session": "2026-11-13"},
            "tw-official-tpex-margin-balances": {"http_status": 200, "last_modified": "Fri, 13 Nov 2026 14:00:07 GMT", "row_count": 922, "body_date_raw": "1151113", "resolved_session": "2026-11-13"},
            "tw-official-tpex-institutional-flow": {"http_status": 200, "last_modified": "Fri, 13 Nov 2026 12:00:17 GMT", "row_count": 896, "body_date_raw": "1151113", "resolved_session": "2026-11-13"},
            "tw-taifex-institutional-positions": {"http_status": 200, "last_modified": "Fri, 13 Nov 2026 22:36:26 GMT", "row_count": 66, "body_date_raw": "20261113", "resolved_session": "2026-11-13"},
            "tw-taifex-put-call": {"http_status": 200, "last_modified": "Fri, 13 Nov 2026 22:36:08 GMT", "row_count": 21, "body_date_raw": "20261113", "resolved_session": "2026-11-13"},
            "tw-taifex-tx-daily": {"http_status": 200, "last_modified": "Fri, 13 Nov 2026 22:36:02 GMT", "row_count": 2305, "body_date_raw": "20261113", "resolved_session": "2026-11-13"},
            "tw-taifex-futures-options-chip": {"http_status": 200, "last_modified": "Fri, 13 Nov 2026 22:37:00 GMT", "etf_margin_last_modified": "Fri, 13 Nov 2026 22:37:02 GMT", "final_settlement_last_modified": "Fri, 13 Nov 2026 22:39:14 GMT", "row_count": 301, "body_date_raw": "20261113", "resolved_session": "2026-11-13"},
        },
    },
    {
        "probe_id": "2026-11-18-morning-post-overnight-rebuild",
        "probed_at_utc": "2026-11-18T00:26:25Z",
        "probed_at_taipei": "2026-11-18T08:26:25+08:00",
        "latest_closed_session": "2026-11-17",
        "observations": {
            "tw-official-twse-margin-balances": {"http_status": 200, "last_modified": "Tue, 17 Nov 2026 21:23:16 GMT", "last_modified_taipei": "2026-11-18T05:23:16+08:00", "row_count": 1310, "body_date_raw": None, "resolved_session": "2026-11-17"},
            "tw-official-tpex-margin-balances": {"http_status": 200, "last_modified": "Tue, 17 Nov 2026 14:00:07 GMT", "row_count": 922, "body_date_raw": "1151117", "resolved_session": "2026-11-17"},
            "tw-official-tpex-institutional-flow": {"http_status": 200, "last_modified": "Tue, 17 Nov 2026 12:00:17 GMT", "row_count": 896, "body_date_raw": "1151117", "resolved_session": "2026-11-17"},
            "tw-taifex-institutional-positions": {"http_status": 200, "last_modified": "Tue, 17 Nov 2026 22:36:26 GMT", "last_modified_taipei": "2026-11-18T06:36:26+08:00", "row_count": 72, "body_date_raw": "20261117", "resolved_session": "2026-11-17"},
            "tw-taifex-put-call": {"http_status": 200, "last_modified": "Tue, 17 Nov 2026 22:36:08 GMT", "last_modified_taipei": "2026-11-18T06:36:08+08:00", "row_count": 20, "body_date_raw": "20261117", "resolved_session": "2026-11-17"},
            "tw-taifex-tx-daily": {"http_status": 200, "last_modified": "Tue, 17 Nov 2026 22:36:02 GMT", "last_modified_taipei": "2026-11-18T06:36:02+08:00", "row_count": 2342, "body_date_raw": "20261117", "resolved_session": "2026-11-17"},
            "tw-taifex-futures-options-chip": {"http_status": 200, "last_modified": "Tue, 17 Nov 2026 22:37:00 GMT", "last_modified_taipei": "2026-11-18T06:37:00+08:00", "etf_margin_last_modified": "Tue, 17 Nov 2026 22:37:02 GMT", "final_settlement_last_modified": "Tue, 17 Nov 2026 22:39:14 GMT", "row_count": 301, "etf_margin_row_count": 25, "final_settlement_row_count": 330, "body_date_raw": "20261117", "final_settlement_day_raw": "20261021", "resolved_session": "2026-11-17"},
        },
    },
    {
        "probe_id": "2026-11-18-evening-2154-taipei-coordinator",
        "probed_at_utc": "2026-11-18T13:54:33Z",
        "probed_at_taipei": "2026-11-18T21:54:33+08:00",
        "latest_closed_session": "2026-11-18",
        "observations": {
            "tw-official-twse-margin-balances": {"http_status": 200, "last_modified": "Tue, 17 Nov 2026 21:23:16 GMT", "last_modified_taipei": "2026-11-18T05:23:16+08:00", "row_count": 1310, "body_date_raw": None, "resolved_session": "2026-11-17"},
            "tw-official-tpex-margin-balances": {"http_status": 200, "last_modified": "Wed, 18 Nov 2026 12:00:07 GMT", "last_modified_taipei": "2026-11-18T20:00:07+08:00", "row_count": 668, "body_date_raw": "1151117", "resolved_session": "2026-11-17"},
            "tw-official-tpex-institutional-flow": {"http_status": 200, "last_modified": "Wed, 18 Nov 2026 12:00:17 GMT", "last_modified_taipei": "2026-11-18T20:00:17+08:00", "row_count": 899, "body_date_raw": "1151118", "resolved_session": "2026-11-18"},
            "tw-taifex-institutional-positions": {"http_status": 200, "last_modified": "Tue, 17 Nov 2026 22:36:26 GMT", "last_modified_taipei": "2026-11-18T06:36:26+08:00", "row_count": 72, "body_date_raw": "20261117", "resolved_session": "2026-11-17"},
            "tw-taifex-put-call": {"http_status": 200, "last_modified": "Tue, 17 Nov 2026 22:36:08 GMT", "last_modified_taipei": "2026-11-18T06:36:08+08:00", "row_count": 20, "body_date_raw": "20261117", "resolved_session": "2026-11-17"},
            "tw-taifex-tx-daily": {"http_status": 200, "last_modified": "Tue, 17 Nov 2026 22:36:02 GMT", "last_modified_taipei": "2026-11-18T06:36:02+08:00", "row_count": 2342, "body_date_raw": "20261117", "resolved_session": "2026-11-17"},
            "tw-taifex-futures-options-chip": {"http_status": 200, "last_modified": "Tue, 17 Nov 2026 22:37:00 GMT", "last_modified_taipei": "2026-11-18T06:37:00+08:00", "etf_margin_last_modified": "Tue, 17 Nov 2026 22:37:02 GMT", "final_settlement_last_modified": "Tue, 17 Nov 2026 22:39:14 GMT", "row_count": 301, "etf_margin_row_count": 25, "final_settlement_row_count": 330, "body_date_raw": "20261117", "final_settlement_day_raw": "20261021", "resolved_session": "2026-11-17"},
        },
    },
    {
        "probe_id": "2026-11-18-evening-pre-2200-taipei",
        "probed_at_utc": "2026-11-18T13:59:45Z",
        "probed_at_taipei": "2026-11-18T21:59:45+08:00",
        "latest_closed_session": "2026-11-18",
        "observations": {
            "tw-official-twse-margin-balances": {"http_status": 200, "date_header": "Wed, 18 Nov 2026 13:59:45 GMT", "last_modified": "Tue, 17 Nov 2026 21:23:16 GMT", "last_modified_taipei": "2026-11-18T05:23:16+08:00", "row_count": 1310, "body_date_raw": None, "resolved_session": "2026-11-17", "sha256": "115f0e21f7e58d2bd4b1e8ef6f73e9e4c8dc09e8f131f73c76da24d510a29140"},
            "tw-official-tpex-margin-balances": {"http_status": 200, "date_header": "Wed, 18 Nov 2026 13:59:46 GMT", "last_modified": "Wed, 18 Nov 2026 12:00:07 GMT", "last_modified_taipei": "2026-11-18T20:00:07+08:00", "row_count": 668, "body_date_raw": "1151117", "resolved_session": "2026-11-17", "sha256": "c6f000b4011ffdded346367da05c9f1a611e1d4a4c0969be76601a4a55f235cf"},
            "tw-official-tpex-institutional-flow": {"http_status": 200, "date_header": "Wed, 18 Nov 2026 13:59:46 GMT", "last_modified": "Wed, 18 Nov 2026 12:00:17 GMT", "last_modified_taipei": "2026-11-18T20:00:17+08:00", "row_count": 899, "body_date_raw": "1151118", "resolved_session": "2026-11-18", "sha256": "0da8526a5ff567e58d6d71b820d1f77383a38a623645123e244c50dad4026828"},
            "tw-taifex-institutional-positions": {"http_status": 200, "date_header": "Wed, 18 Nov 2026 13:59:47 GMT", "last_modified": "Tue, 17 Nov 2026 22:36:26 GMT", "last_modified_taipei": "2026-11-18T06:36:26+08:00", "row_count": 72, "body_date_raw": "20261117", "resolved_session": "2026-11-17", "sha256": "be8c544b86debbba683ce7195079d6598f614c17a78e67bcba3dc8a316db583a"},
            "tw-taifex-put-call": {"http_status": 200, "date_header": "Wed, 18 Nov 2026 13:59:47 GMT", "last_modified": "Tue, 17 Nov 2026 22:36:08 GMT", "last_modified_taipei": "2026-11-18T06:36:08+08:00", "row_count": 20, "body_date_raw": "20261117", "resolved_session": "2026-11-17", "sha256": "f053b1661d507dd6b235e9d918b5f5c0020816f617ca3a8bbbc169a38513c8eb"},
            "tw-taifex-tx-daily": {"http_status": 200, "date_header": "Wed, 18 Nov 2026 13:59:47 GMT", "last_modified": "Tue, 17 Nov 2026 22:36:02 GMT", "last_modified_taipei": "2026-11-18T06:36:02+08:00", "row_count": 2342, "body_date_raw": "20261117", "resolved_session": "2026-11-17", "sha256": "43343da3fc5dd9f3c3363b81fb4cf16060b0f6e2793de1de0fc4c7bc4c587de3"},
            "tw-taifex-futures-options-chip": {"http_status": 200, "last_modified": "Tue, 17 Nov 2026 22:37:00 GMT", "last_modified_taipei": "2026-11-18T06:37:00+08:00", "etf_margin_last_modified": "Tue, 17 Nov 2026 22:37:02 GMT", "final_settlement_last_modified": "Tue, 17 Nov 2026 22:39:14 GMT", "row_count": 301, "etf_margin_row_count": 25, "final_settlement_row_count": 330, "body_date_raw": "20261117", "final_settlement_day_raw": "20261021", "resolved_session": "2026-11-17", "sha256": "961ddabbd98ba1c70e0f83fb59bad76d0f4c848444c593eb91a4614b9075762d"},
        },
    },
    {
        "probe_id": "2026-11-18-evening-post-2200-taipei",
        "probed_at_utc": "2026-11-18T14:12:52Z",
        "probed_at_taipei": "2026-11-18T22:12:52+08:00",
        "latest_closed_session": "2026-11-18",
        "observations": {
            "tw-official-twse-margin-balances": {"http_status": 200, "date_header": "Wed, 18 Nov 2026 14:12:52 GMT", "last_modified": "Tue, 17 Nov 2026 21:23:16 GMT", "last_modified_taipei": "2026-11-18T05:23:16+08:00", "row_count": 1310, "body_date_raw": None, "resolved_session": "2026-11-17", "sha256": "115f0e21f7e58d2bd4b1e8ef6f73e9e4c8dc09e8f131f73c76da24d510a29140"},
            "tw-official-tpex-margin-balances": {"http_status": 200, "date_header": "Wed, 18 Nov 2026 14:12:53 GMT", "last_modified": "Wed, 18 Nov 2026 14:00:07 GMT", "last_modified_taipei": "2026-11-18T22:00:07+08:00", "row_count": 923, "body_date_raw": "1151118", "resolved_session": "2026-11-18", "sha256": "a1da5bd1bc2f77ac41d15cabb9e551c46c77d70fa957b1edd87487eb490d07d4"},
            "tw-official-tpex-institutional-flow": {"http_status": 200, "date_header": "Wed, 18 Nov 2026 14:12:54 GMT", "last_modified": "Wed, 18 Nov 2026 14:00:18 GMT", "last_modified_taipei": "2026-11-18T22:00:18+08:00", "row_count": 899, "body_date_raw": "1151118", "resolved_session": "2026-11-18", "sha256": "0da8526a5ff567e58d6d71b820d1f77383a38a623645123e244c50dad4026828"},
            "tw-taifex-institutional-positions": {"http_status": 200, "date_header": "Wed, 18 Nov 2026 14:12:54 GMT", "last_modified": "Tue, 17 Nov 2026 22:36:26 GMT", "last_modified_taipei": "2026-11-18T06:36:26+08:00", "row_count": 72, "body_date_raw": "20261117", "resolved_session": "2026-11-17", "sha256": "be8c544b86debbba683ce7195079d6598f614c17a78e67bcba3dc8a316db583a"},
            "tw-taifex-put-call": {"http_status": 200, "date_header": "Wed, 18 Nov 2026 14:12:54 GMT", "last_modified": "Tue, 17 Nov 2026 22:36:08 GMT", "last_modified_taipei": "2026-11-18T06:36:08+08:00", "row_count": 20, "body_date_raw": "20261117", "resolved_session": "2026-11-17", "sha256": "f053b1661d507dd6b235e9d918b5f5c0020816f617ca3a8bbbc169a38513c8eb"},
            "tw-taifex-tx-daily": {"http_status": 200, "date_header": "Wed, 18 Nov 2026 14:12:54 GMT", "last_modified": "Tue, 17 Nov 2026 22:36:02 GMT", "last_modified_taipei": "2026-11-18T06:36:02+08:00", "row_count": 2342, "body_date_raw": "20261117", "resolved_session": "2026-11-17", "sha256": "43343da3fc5dd9f3c3363b81fb4cf16060b0f6e2793de1de0fc4c7bc4c587de3"},
            "tw-taifex-futures-options-chip": {"http_status": 200, "date_header": "Wed, 18 Nov 2026 16:39:26 GMT", "last_modified": "Tue, 17 Nov 2026 22:37:00 GMT", "last_modified_taipei": "2026-11-18T06:37:00+08:00", "etf_margin_last_modified": "Tue, 17 Nov 2026 22:37:02 GMT", "final_settlement_last_modified": "Tue, 17 Nov 2026 22:39:14 GMT", "row_count": 301, "etf_margin_row_count": 25, "final_settlement_row_count": 330, "body_date_raw": "20261117", "final_settlement_day_raw": "20261021", "resolved_session": "2026-11-17", "sha256": "961ddabbd98ba1c70e0f83fb59bad76d0f4c848444c593eb91a4614b9075762d"},
        },
    },
)


def get_chip_publication_schedule(connector_id: str) -> ChipPublicationSchedule:
    """Return the governed publication schedule for ``connector_id``."""
    clean_id = str(connector_id or "").strip()
    if clean_id not in CHIP_PUBLICATION_SCHEDULES:
        raise KeyError(f"unknown chip refresh profile: {clean_id!r}")
    return CHIP_PUBLICATION_SCHEDULES[clean_id]


def expected_chip_publication_datetime(connector_id: str, session_date: date) -> datetime:
    """Return the Taipei datetime at which ``session_date`` is scheduled to be published."""
    schedule = get_chip_publication_schedule(connector_id)
    return schedule.expected_publication_datetime(session_date)


def _resolve_connector_and_now(
    connector_id_or_now: str | datetime,
    now_or_connector_id: datetime | str | None = None,
    *,
    connector_id: str | None = None,
) -> tuple[str, datetime]:
    if isinstance(connector_id_or_now, datetime):
        resolved_now = connector_id_or_now
        resolved_connector = connector_id if connector_id is not None else now_or_connector_id
    else:
        resolved_connector = connector_id_or_now
        resolved_now = now_or_connector_id  # type: ignore[assignment]
    if not isinstance(resolved_connector, str) or not resolved_connector.strip():
        raise ValueError("connector_id is required")
    if not isinstance(resolved_now, datetime) or resolved_now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return resolved_connector.strip(), resolved_now


def is_governed_calendar_session_day(day: date, calendar: Mapping[str, Any] | None) -> bool:
    """Return whether ``day`` is a trading session under a governed Taiwan calendar payload.

    Explicit ``holidays`` are always closed. Explicit ``trading_days`` admit calendar-declared
    Saturday makeup trading sessions; inside ``[coverage_start, coverage_end]``, any date absent
    from a non-empty ``trading_days`` list is closed. Outside coverage (or with no calendar),
    falls back to weekdays only.
    """
    iso = day.isoformat()
    if isinstance(calendar, Mapping):
        if iso in (calendar.get("holidays") or {}):
            return False
        raw_trading = calendar.get("trading_days")
        if raw_trading:
            trading_set = {str(x)[:10] for x in raw_trading if str(x).strip()}
            if iso in trading_set:
                return True
            cov_start = str(calendar.get("coverage_start") or "")[:10]
            cov_end = str(calendar.get("coverage_end") or "")[:10]
            if cov_start and cov_end and cov_start <= iso <= cov_end:
                return False
    return day.weekday() < 5


def make_calendar_session_day(
    holidays: Mapping[str, Any] | Sequence[str],
    trading_days: Sequence[str] = (),
) -> Callable[[date], bool]:
    """Build a session-day predicate from explicit holidays and optional makeup trading days."""
    holiday_set = (
        {str(k)[:10] for k in holidays.keys()}
        if isinstance(holidays, Mapping)
        else {str(x)[:10] for x in holidays}
    )
    trading_set = {str(x)[:10] for x in trading_days if str(x).strip()}

    def _is_session(day: date) -> bool:
        iso = day.isoformat()
        if iso in holiday_set:
            return False
        if iso in trading_set:
            return True
        return day.weekday() < 5

    _is_session.authoritative_weekends = True  # type: ignore[attr-defined]
    return _is_session


def _is_chip_session_day(
    day: date,
    is_session_day: Callable[[date], bool] | None,
    *,
    allow_weekend_sessions: bool = False,
) -> bool:
    if is_session_day is None:
        return day.weekday() < 5
    if allow_weekend_sessions or getattr(is_session_day, "authoritative_weekends", False):
        return bool(is_session_day(day))
    return day.weekday() < 5 and bool(is_session_day(day))


def chip_write_session_error(session: date, acquired: datetime) -> str | None:
    """Why rows of ``session`` cannot have been acquired at ``acquired``: a closed day, or a day not yet closed."""
    if not _is_chip_session_day(session, governed_chip_session_day):
        return f"row date {session.isoformat()!r} is not a trading session day"
    if session > latest_closed_trading_session(acquired):
        return f"session {session.isoformat()!r} had not closed when acquired at {acquired.isoformat()}"
    return None


def is_dateless_chip_rebuild_window(
    connector_id: str,
    at_time: datetime,
    *,
    is_session_day: Callable[[date], bool] | None = None,
) -> bool:
    """True when ``at_time`` falls inside a dateless profile's ambiguous overnight rebuild window."""
    if not isinstance(at_time, datetime) or at_time.tzinfo is None:
        raise ValueError("at_time must be timezone-aware")
    schedule = CHIP_PUBLICATION_SCHEDULES.get(str(connector_id or "").strip())
    if schedule is None or schedule.body_date_field is not None:
        return False
    at_t = at_time.astimezone(TAIPEI_TZ)
    candidate_session = at_t.date() - timedelta(days=schedule.publication_day_offset)
    if not _is_chip_session_day(candidate_session, is_session_day):
        return False
    return schedule.earliest_observed_publication_time_taipei <= at_t.time() < schedule.publication_time_taipei


def latest_published_chip_session(
    connector_id_or_now: str | datetime,
    now_or_connector_id: datetime | str | None = None,
    *,
    connector_id: str | None = None,
    is_session_day: Callable[[date], bool] | None = None,
    max_lookback_days: int = 20,
    allow_weekend_sessions: bool = False,
) -> date:
    """Latest trading session whose dataset for ``connector_id`` is already published at ``now``.

    ``now`` must be timezone-aware; the Taipei calendar date/time is derived from it so
    UTC/Taipei date boundaries are handled accurately. Walks back over weekends and
    ``is_session_day`` closures until finding the most recent trading session ``S`` whose
    scheduled publication datetime ``expected_chip_publication_datetime(connector_id, S) <= now``.
    """
    resolved_id, resolved_now = _resolve_connector_and_now(
        connector_id_or_now, now_or_connector_id, connector_id=connector_id
    )
    schedule = get_chip_publication_schedule(resolved_id)
    now_t = resolved_now.astimezone(TAIPEI_TZ)
    cursor = now_t.date()
    for _ in range(max_lookback_days):
        if _is_chip_session_day(cursor, is_session_day, allow_weekend_sessions=allow_weekend_sessions):
            if now_t >= schedule.expected_publication_datetime(cursor):
                return cursor
        cursor -= timedelta(days=1)
    raise ValueError(f"no published chip session found for {resolved_id} within lookback window")


def latest_closed_trading_session(
    now: datetime,
    *,
    is_session_day: Callable[[date], bool] | None = None,
    max_lookback_days: int = 20,
    allow_weekend_sessions: bool = False,
) -> date:
    """Latest Taiwan trading session whose 13:30 Taipei close is at or before ``now``.

    Uses the governed calendar (``governed_chip_session_day``) unless ``is_session_day`` is given.
    """
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    session_day = is_session_day or governed_chip_session_day
    now_t = now.astimezone(TAIPEI_TZ)
    cursor = now_t.date()
    for _ in range(max_lookback_days):
        if _is_chip_session_day(cursor, session_day, allow_weekend_sessions=allow_weekend_sessions):
            if now_t >= datetime(cursor.year, cursor.month, cursor.day, 13, 30, tzinfo=TAIPEI_TZ):
                return cursor
        cursor -= timedelta(days=1)
    raise ValueError("no closed trading session found within lookback window")


def governed_chip_session_day(day: date) -> bool:
    """Use the same governed Taiwan closures as bounded-refresh preflight/proof."""
    from .connectors.taiwan_official import governed_taiwan_calendar_evidence

    evidence = governed_taiwan_calendar_evidence(venue="TWSE", trade_date=day.isoformat())
    return is_governed_calendar_session_day(day, evidence)


governed_chip_session_day.authoritative_weekends = True  # type: ignore[attr-defined]



# SOURCE-TW-SUSPENSION-SAME-DAY-COVERAGE-BEFORE-SEARCH-20261203: Collector bundle connectors whose
# hosted pull is also due at a publication slot, on top of (never instead of) the persisted
# ``interval_seconds`` cadence.  Kept apart from ``CHIP_PUBLICATION_SCHEDULES`` on purpose: these
# connectors carry no session-dated snapshot, so the chip freshness verdict does not apply to them;
# only the due time does.  Today the hosted due time is ``last_success_at + interval_seconds``
# (86400 for this connector: due once per UTC day from about 00:16Z, then continuations while the
# bundle cursor is behind).  Session D's suspension bundle is written by the collector's
# ``capture-close`` tick at 15:00 Taipei (07:00Z; hard total cap of 2 post-close requests per
# trading day across both venues), so the hosted pull is
# additionally due at 15:30 Taipei (07:30Z) on every governed session day whose slot is later than
# the last successful pull.  The rule is code keyed on the connector id and reads the existing
# schedule row unchanged, so the persisted ``connector_schedule`` row needs no hand edit.
COLLECTOR_PUBLICATION_DUE_SCHEDULES: dict[str, ChipPublicationSchedule] = {
    "collector-tw-trading-suspension": ChipPublicationSchedule(
        connector_id="collector-tw-trading-suspension",
        dataset="tw_trading_suspension",
        provider="TWSE",
        endpoint="https://www.twse.com.tw/rwd/zh/afterTrading/TWTAWU",
        earliest_observed_publication_time_taipei=time(15, 0),
        safety_margin_minutes=30,
        publication_time_taipei=time(15, 30),
        publication_day_offset=0,
        max_publication_delay=timedelta(minutes=30),
        body_date_field=None,
        notes=(
            "Collector capture-close asks TWTAWU with endDate = D (and TPEx sprcHis for D's year) at the "
            "15:00 Taipei tick, the existing latest_published_trading_date rule (hard total cap of 2 "
            "post-close requests per trading day, failures included). "
            "Hosted pull slot 15:30 Taipei = 07:30Z, steady controller tick 60 s, so D lands before 07:45Z."
        ),
    ),
}
MAX_PUBLICATION_DUE_LOOKAHEAD_DAYS = 20


def _publication_session_day(day: date, is_session_day: Callable[[date], bool] | None) -> bool:
    if day.weekday() >= 5:
        return False
    if is_session_day is None:
        return True
    try:
        return bool(is_session_day(day))
    except Exception:  # noqa: BLE001 - a calendar lookup failure only costs one extra no-op pull
        return True


def collector_publication_due_at(
    connector_id: str,
    *,
    last_success_at: datetime,
    is_session_day: Callable[[date], bool] | None = governed_chip_session_day,
) -> datetime | None:
    """First publication slot strictly after ``last_success_at`` (UTC), or ``None`` for other connectors.

    The caller takes ``min(last_success_at + interval_seconds, this)`` as the due time, so the slot can
    only make a pull earlier, never suppress the existing cadence.
    """
    schedule = COLLECTOR_PUBLICATION_DUE_SCHEDULES.get(str(connector_id or "").strip())
    if schedule is None:
        return None
    if not isinstance(last_success_at, datetime) or last_success_at.tzinfo is None:
        raise ValueError("last_success_at must be timezone-aware")
    cursor = last_success_at.astimezone(TAIPEI_TZ).date()
    for _ in range(MAX_PUBLICATION_DUE_LOOKAHEAD_DAYS):
        if _publication_session_day(cursor, is_session_day):
            slot = schedule.expected_publication_datetime(cursor)
            if slot > last_success_at:
                return slot.astimezone(timezone.utc)
        cursor += timedelta(days=1)
    return None


def evaluate_chip_record_session(
    connector_id: str, *, record_metadata: Mapping[str, Any], now: datetime,
) -> ChipPublicationVerdict:
    """Judge the stored record's session, never infer it from a receipt/source timestamp.

    The caller binds the record to the latest successful receipt. Missing or invalid
    session dates fail closed through the existing provider-session verdict.
    """
    row = record_metadata.get("normalized_row")
    row = row if isinstance(row, Mapping) else {}
    return evaluate_chip_provider_session(
        connector_id,
        provider_session=record_metadata.get("date") or row.get("date") or record_metadata.get("trade_date"),
        now=now,
        is_session_day=governed_chip_session_day,
    )


def evaluate_chip_provider_session(
    connector_id: str,
    *,
    provider_session: date | str | None,
    now: datetime,
    is_session_day: Callable[[date], bool] | None = None,
    max_lookback_days: int = 20,
    allow_weekend_sessions: bool = False,
) -> ChipPublicationVerdict:
    """Compare the session date served by the provider against the expected published session.

    - When ``provider_session == expected_session``: returns ``status="published"``, ``is_failure=False``.
    - When ``provider_session > expected_session``:
      - If ``provider_session`` is after the Taipei date of ``now``, or equals the Taipei date of ``now``
        before that day's 13:30 close: returns ``status="future_session"``, ``reason="future_session"``,
        ``is_failure=True``.
      - If ``provider_session`` is a trading session day not after the latest closed Taipei date:
        returns ``status="published_early"``, ``reason="published_early"``, ``is_failure=False``.
    - When ``provider_session`` is the immediately preceding trading session (provider still serving it after
      ``expected_session``'s scheduled publication time):
      - If ``now <= expected_published_at + schedule.max_publication_delay``: returns
        ``status="not_yet_published"``, ``reason="not_yet_published"``, ``is_failure=False``.
      - If ``now > expected_published_at + schedule.max_publication_delay``: returns
        ``status="provider_publication_late"``, ``reason="provider_publication_late"``, ``is_failure=True``.
    - Otherwise (missing, malformed, or non-session date): returns ``status="session_mismatch"``,
      ``reason="provider_session_mismatch"``, ``is_failure=True``.
    """
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    schedule = get_chip_publication_schedule(connector_id)
    expected_session = latest_published_chip_session(
        connector_id,
        now,
        is_session_day=is_session_day,
        max_lookback_days=max_lookback_days,
        allow_weekend_sessions=allow_weekend_sessions,
    )
    expected_published_at = schedule.expected_publication_datetime(expected_session)
    now_t = now.astimezone(TAIPEI_TZ)
    delay_seconds = max(0, int((now_t - expected_published_at).total_seconds()))
    max_delay_seconds = int(schedule.max_publication_delay.total_seconds())

    parsed_provider: date | None = None
    if isinstance(provider_session, date) and not isinstance(provider_session, datetime):
        parsed_provider = provider_session
        provider_text = provider_session.isoformat()
    else:
        provider_text = str(provider_session or "").strip()[:10]
        if provider_text:
            try:
                parsed_provider = date.fromisoformat(provider_text)
            except ValueError:
                parsed_provider = None

    expected_text = expected_session.isoformat()
    if parsed_provider == expected_session:
        return ChipPublicationVerdict(
            connector_id=connector_id,
            status="published",
            reason="published",
            is_failure=False,
            provider_session=expected_text,
            expected_session=expected_session,
            expected_published_at=expected_published_at,
            checked_at=now_t,
            delay_seconds=delay_seconds,
            max_delay_seconds=max_delay_seconds,
            detail=(
                f"bounded chip provider session {expected_text!r} == expected {expected_text!r} "
                f"for {connector_id}"
            ),
        )

    if (
        parsed_provider is not None
        and parsed_provider < expected_session
        and parsed_provider == previous_chip_session(
            expected_session, is_session_day=is_session_day, allow_weekend_sessions=allow_weekend_sessions
        )
    ):
        if delay_seconds <= max_delay_seconds:
            return ChipPublicationVerdict(
                connector_id=connector_id,
                status="not_yet_published",
                reason="not_yet_published",
                is_failure=False,
                provider_session=provider_text,
                expected_session=expected_session,
                expected_published_at=expected_published_at,
                checked_at=now_t,
                delay_seconds=delay_seconds,
                max_delay_seconds=max_delay_seconds,
                detail=(
                    f"not_yet_published: bounded chip provider session {provider_text!r} != expected "
                    f"{expected_text!r} for {connector_id} (provider_session={provider_text}, "
                    f"expected_session={expected_text}, expected_published_at={expected_published_at.isoformat()}, "
                    f"delay_seconds={delay_seconds} <= max_delay_seconds={max_delay_seconds})"
                ),
            )
        return ChipPublicationVerdict(
            connector_id=connector_id,
            status="provider_publication_late",
            reason="provider_publication_late",
            is_failure=True,
            provider_session=provider_text,
            expected_session=expected_session,
            expected_published_at=expected_published_at,
            checked_at=now_t,
            delay_seconds=delay_seconds,
            max_delay_seconds=max_delay_seconds,
            detail=(
                f"provider_publication_late: bounded chip provider session {provider_text!r} != requested session "
                f"{expected_text!r} for {connector_id} (provider_session={provider_text}, "
                f"expected_session={expected_text}, expected_published_at={expected_published_at.isoformat()}, "
                f"delay_seconds={delay_seconds} > max_delay_seconds={max_delay_seconds})"
            ),
        )

    if parsed_provider is not None and parsed_provider > expected_session:
        latest_closed_taipei_date = (
            now_t.date() if now_t.time() >= time(13, 30) else now_t.date() - timedelta(days=1)
        )
        if parsed_provider > latest_closed_taipei_date:
            return ChipPublicationVerdict(
                connector_id=connector_id,
                status="future_session",
                reason="future_session",
                is_failure=True,
                provider_session=provider_text,
                expected_session=expected_session,
                expected_published_at=expected_published_at,
                checked_at=now_t,
                delay_seconds=delay_seconds,
                max_delay_seconds=max_delay_seconds,
                detail=(
                    f"future_session: bounded chip provider session {provider_text!r} != requested session "
                    f"{expected_text!r} for {connector_id} (provider_session={provider_text}, "
                    f"expected_session={expected_text}, checked_at={now_t.isoformat()})"
                ),
            )
        if _is_chip_session_day(parsed_provider, is_session_day, allow_weekend_sessions=allow_weekend_sessions):
            return ChipPublicationVerdict(
                connector_id=connector_id,
                status="published_early",
                reason="published_early",
                is_failure=False,
                provider_session=provider_text,
                expected_session=expected_session,
                expected_published_at=expected_published_at,
                checked_at=now_t,
                delay_seconds=0,
                max_delay_seconds=max_delay_seconds,
                detail=(
                    f"published_early: bounded chip provider session {provider_text!r} > scheduled "
                    f"{expected_text!r} for {connector_id} (provider_session={provider_text}, "
                    f"expected_session={expected_text}, checked_at={now_t.isoformat()})"
                ),
            )

    return ChipPublicationVerdict(
        connector_id=connector_id,
        status="session_mismatch",
        reason="provider_session_mismatch",
        is_failure=True,
        provider_session=provider_text,
        expected_session=expected_session,
        expected_published_at=expected_published_at,
        checked_at=now_t,
        delay_seconds=delay_seconds,
        max_delay_seconds=max_delay_seconds,
        detail=(
            f"bounded chip provider session {provider_text!r} != requested session {expected_text!r} "
            f"for {connector_id} (provider_session={provider_text!r}, expected_session={expected_text!r})"
        ),
    )


def _month_end(year: int, month: int) -> date:
    if month == 12:
        return date(year, 12, 31)
    return date(year, month + 1, 1) - timedelta(days=1)


def expected_finmind_fundamental_period_ends(dataset: str, session_date: date) -> tuple[date, ...]:
    """Return the acceptable period-end date(s) for a FinMind fundamental dataset at ``session_date``.

    Compares values of the same kind:
    - ``tw_monthly_revenue`` uses month-end dates (statutory deadline: 10th of next month).
    - ``tw_financial_statement`` / ``tw_quarterly_statements`` uses quarter-end dates
      (statutory deadlines: May 15, Aug 14, Nov 14, Mar 31).
    - ``tw_valuation_bwibbu`` uses the trading session date ``session_date``.
    When ``session_date`` is between a completed period end and its statutory filing deadline,
    both the statutorily due period end and the newly closed period end (if filed early) are accepted.
    """
    from services.source_ingestion.feature_catalogue import statutory_available_date

    if dataset == "tw_valuation_bwibbu":
        return (session_date,)
    if dataset == "tw_monthly_revenue":
        year, month = session_date.year, session_date.month
        latest_closed: date | None = None
        statutory_due: date | None = None
        for _ in range(24):
            year, month = (year - 1, 12) if month == 1 else (year, month - 1)
            candidate = _month_end(year, month)
            if latest_closed is None:
                latest_closed = candidate
            deadline = statutory_available_date("tw_monthly_revenue", candidate)
            if deadline is not None and deadline <= session_date:
                statutory_due = candidate
                break
        if statutory_due is None or latest_closed is None:
            raise ValueError(f"no monthly revenue period end found for session {session_date.isoformat()}")
        return (statutory_due,) if statutory_due == latest_closed else (statutory_due, latest_closed)
    if dataset in ("tw_financial_statement", "tw_quarterly_statements"):
        latest_closed_q: date | None = None
        statutory_due_q: date | None = None
        for yr in (session_date.year, session_date.year - 1, session_date.year - 2):
            for qm, qd in ((12, 31), (9, 30), (6, 30), (3, 31)):
                candidate = date(yr, qm, qd)
                if candidate >= session_date:
                    continue
                if latest_closed_q is None:
                    latest_closed_q = candidate
                deadline = statutory_available_date("tw_quarterly_statements", candidate)
                if deadline is not None and deadline <= session_date:
                    statutory_due_q = candidate
                    break
            if statutory_due_q is not None:
                break
        if statutory_due_q is None or latest_closed_q is None:
            raise ValueError(f"no quarterly statement period end found for session {session_date.isoformat()}")
        return (statutory_due_q,) if statutory_due_q == latest_closed_q else (statutory_due_q, latest_closed_q)
    raise ValueError(f"unknown FinMind fundamental dataset {dataset!r}")

# Controller freshness for slow FinMind fundamentals is decided by publication,
# not by the generic cadence threshold. The stored ``source_timestamp`` of these
# connectors is the statutory publication time of the newest stored period.
FINMIND_FUNDAMENTAL_PUBLICATION_DATASETS = {
    "tw-finmind-monthly-revenue": "tw_monthly_revenue",
    "tw-finmind-quarterly-statements": "tw_quarterly_statements",
}
# Days after a statutory deadline during which the previous period is still accepted.
FINMIND_FUNDAMENTAL_PUBLICATION_GRACE_DAYS = 2


def finmind_fundamental_publication_fresh(
    dataset: str, source_timestamp: datetime, now: datetime
) -> bool:
    """True when the newest stored period is the newest one due as of ``now`` minus grace.

    Uses ``expected_finmind_fundamental_period_ends`` and ``statutory_available_date``;
    fails closed (False) when the schedule cannot be resolved.
    """
    from services.source_ingestion.feature_catalogue import statutory_available_date

    as_of = now.astimezone(TAIPEI_TZ).date() - timedelta(days=FINMIND_FUNDAMENTAL_PUBLICATION_GRACE_DAYS)
    try:
        required_end = min(expected_finmind_fundamental_period_ends(dataset, as_of))
        deadline = statutory_available_date(dataset, required_end)
    except ValueError:
        return False
    if deadline is None:
        return False
    stamp = source_timestamp.astimezone(TAIPEI_TZ).date()
    return stamp >= deadline and finmind_fundamental_stamp_is_statutory(dataset, stamp, now)


def finmind_fundamental_stamp_is_statutory(dataset: str, stamp: date, now: datetime) -> bool:
    """True when ``stamp`` equals the statutory deadline of a closed period (grace window included).

    A stored period's source_timestamp is its statutory publication date, so a future stamp that
    is not exactly such a deadline is not a real closed-period stamp.
    """
    from services.source_ingestion.feature_catalogue import statutory_available_date

    today = now.astimezone(TAIPEI_TZ).date()
    try:
        ends = set(expected_finmind_fundamental_period_ends(dataset, today))
        ends |= set(
            expected_finmind_fundamental_period_ends(
                dataset, today - timedelta(days=FINMIND_FUNDAMENTAL_PUBLICATION_GRACE_DAYS)
            )
        )
    except ValueError:
        return False
    return stamp in {statutory_available_date(dataset, end) for end in ends}


def finmind_fundamental_max_publication_date(dataset: str, now: datetime) -> date | None:
    """Latest statutory timestamp date a stored period may carry at ``now``.

    An early-published period is the newest *closed* period (its statutory deadline may still be
    in the future); a period that has not closed yet is not acceptable. ``None`` when unresolved.
    """
    from services.source_ingestion.feature_catalogue import statutory_available_date

    try:
        latest_closed = max(expected_finmind_fundamental_period_ends(dataset, now.astimezone(TAIPEI_TZ).date()))
    except ValueError:
        return None
    return statutory_available_date(dataset, latest_closed)


__all__ = [
    "FINMIND_FUNDAMENTAL_PUBLICATION_DATASETS",
    "FINMIND_FUNDAMENTAL_PUBLICATION_GRACE_DAYS",
    "finmind_fundamental_publication_fresh",
    "finmind_fundamental_max_publication_date",
    "finmind_fundamental_stamp_is_statutory",
    "CHIP_PUBLICATION_SCHEDULES",
    "ChipPublicationSchedule",
    "ChipPublicationVerdict",
    "DEFAULT_MAX_PUBLICATION_DELAY",
    "MEASURED_CHIP_PROVIDER_PROBES",
    "OFFICIAL_CHIP_REFRESH_PROFILES",
    "COMPANY_PROFILE_CONNECTORS",
    "is_company_profile_connector",
    "company_profile_collected_today",
    "TAIPEI_TZ",
    "evaluate_chip_provider_session",
    "expected_chip_publication_datetime",
    "expected_finmind_fundamental_period_ends",
    "get_chip_publication_schedule",
    "governed_chip_session_day",
    "is_dateless_chip_rebuild_window",
    "is_governed_calendar_session_day",
    "latest_published_chip_session",
    "latest_closed_trading_session",
    "make_calendar_session_day",
    "previous_chip_session",
    "resolve_chip_row_session",
]


# --- TW-OFFICIAL-CHIP-FULL-MARKET-AND-SESSION-DATE-20261120 -------------------------------------------------
# Full-market storage contract (operator decision 2026-11-19; SD_MARKET_DATA_ONE_WRITE_PER_DAY section 6A):
# every listed TWSE/TPEx share and ETF of the session is stored once, keyed
#   tw_margin_short_balance: (symbol, trade_date)
#   tw_institutional_flow:   (symbol, trade_date, investor_class)
# and every row carries its provider session date.

FULL_MARKET_CHIP_CONNECTORS: frozenset[str] = frozenset(
    connector_id
    for connector_id, profile in TW_CHIP_REFRESH_PROFILES.items()
    if profile.get("full_market")
)

FULL_MARKET_CHIP_KEYS: dict[str, tuple[str, ...]] = {
    "tw_margin_short_balance": ("symbol", "trade_date"),
    "tw_institutional_flow": ("symbol", "trade_date", "investor_class"),
}

# Retention of section 6A, used by the runtime-budget evidence. Day size budgets are declared once, in
# ``daily_bars_store.KEYED_DATASETS``.
FULL_MARKET_CHIP_RETENTION_DAYS = 2555


class ChipSessionUndecidable(ValueError):
    """A stored chip row has no provider date and the published-session rule cannot decide one."""


# TW-INDUSTRY-CLASSIFICATION-HOSTED-REFRESH-20261210: company profiles (the official industry code) are not trading
# sessions. They have no publication schedule; freshness is the observation time of the last successful fetch.
COMPANY_PROFILE_CONNECTORS: frozenset[str] = frozenset(
    connector_id
    for connector_id, profile in TW_CHIP_REFRESH_PROFILES.items()
    if profile.get("company_profile")
)


def is_company_profile_connector(connector_id: str) -> bool:
    return str(connector_id or "").strip() in COMPANY_PROFILE_CONNECTORS


def company_profile_collected_today(last_success_at: Any, now: datetime) -> bool:
    """True when the last successful fetch of a company profile is on the Taipei day of ``now``.

    At most one fetch per venue and Taipei day: an already collected day is a noop before any container change.
    Missing or unparseable observation time is "not collected".
    """
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    if isinstance(last_success_at, datetime):
        observed = last_success_at
    else:
        try:
            observed = datetime.fromisoformat(str(last_success_at or "").strip().replace("Z", "+00:00"))
        except ValueError:
            return False
    if observed.tzinfo is None:
        observed = observed.replace(tzinfo=timezone.utc)
    return observed.astimezone(TAIPEI_TZ).date() == now.astimezone(TAIPEI_TZ).date()


def is_full_market_chip_connector(connector_id: str) -> bool:
    return str(connector_id or "").strip() in FULL_MARKET_CHIP_CONNECTORS


def resolve_chip_row_session(
    connector_id: str,
    row_date: Any,
    fetch_time: datetime,
    *,
    is_session_day: Callable[[date], bool] | None = None,
) -> date:
    """Session date of one chip row.

    A provider-supplied row date wins. A row without one (TWSE ``MI_MARGN`` and TPEx margin carry none) gets
    the latest session the profile's schedule has published at the fetch time - the same
    ``latest_published_chip_session`` rule the refresh preflight and readback use. Raises
    ``ChipSessionUndecidable`` naming the profile when no session can be decided, including a dateless
    profile fetched inside its rebuild window; never falls back to the fetch date.
    """
    text = str(row_date or "").strip()
    if text:
        try:
            parsed = date.fromisoformat(text[:10])
        except ValueError as exc:
            raise ChipSessionUndecidable(f"{connector_id}: invalid row date {text!r}") from exc
        if is_session_day is not None and not _is_chip_session_day(parsed, is_session_day):
            raise ChipSessionUndecidable(f"{connector_id}: row date {parsed.isoformat()!r} is not a trading session day")
        return parsed
    try:
        if is_dateless_chip_rebuild_window(connector_id, fetch_time, is_session_day=is_session_day):
            raise ChipSessionUndecidable(
                f"{connector_id}: a row without a date fetched at {fetch_time.isoformat()} falls inside the "
                "ambiguous provider rebuild window"
            )
        return latest_published_chip_session(connector_id, fetch_time, is_session_day=is_session_day)
    except (ValueError, KeyError) as exc:
        raise ChipSessionUndecidable(f"{connector_id}: cannot decide session for a row without a date: {exc}") from exc


def evaluate_chip_row_coverage(
    connector_id: str,
    *,
    provider_listed_count: int,
    stored_count: int,
    stored_session: date | str | None,
    expected_session: date | str,
) -> dict[str, Any]:
    """Compare stored rows of one session with the provider's listed count for that session.

    ``complete`` only when the stored session equals the expected one and every provider row is stored;
    ``partial`` (with ``missing_count``) when fewer are stored; ``session_mismatch`` when the stored rows carry
    another session. Never passes a short or mis-dated run.
    """
    expected = str(expected_session)[:10]
    stored = str(stored_session or "")[:10]
    listed = int(provider_listed_count)
    have = int(stored_count)
    base = {
        "connector_id": connector_id,
        "expected_session": expected,
        "stored_session": stored,
        "provider_listed_count": listed,
        "stored_count": have,
    }
    if stored != expected:
        return {**base, "status": "session_mismatch", "is_failure": True, "missing_count": max(listed - have, 0),
                "detail": f"{connector_id} stored session {stored!r} != expected {expected!r}"}
    missing = max(listed - have, 0)
    if missing:
        return {**base, "status": "partial", "is_failure": True, "missing_count": missing,
                "detail": f"{connector_id} stored {have} of {listed} provider rows; missing {missing}"}
    return {**base, "status": "complete", "is_failure": False, "missing_count": 0,
            "detail": f"{connector_id} stored all {listed} provider rows for {expected}"}


def chip_ssf_scope_error(metadata, active, latest_receipt=None, provenance=None, record_session=None, source_id=""):
    d=lambda x:x if isinstance(x,dict) else {}
    m,row,lr,pv=d(metadata),d(d(metadata).get("normalized_row")),d(latest_receipt),d(provenance)
    b=lambda v:str(v or "").strip().upper().removeprefix("EQ:").strip().split(".")[0]
    w={b(x) for x in active}-{""}
    if not w:return None
    e=lambda msg:f"controller source record {msg} is outside active scope {sorted(w)}"
    rid,prid,st=str(lr.get("ingest_run_id") or "").strip(),str(pv.get("source_ingest_run_id") or "").strip(),lr.get("normalized_count")
    lr_st=str(lr.get("status") or "").strip().lower()
    if (lr_st and lr_st!="completed") or lr.get("typed_failure") is not None:return e(f"bad latest_receipt status={lr_st!r}")
    if not(rid and prid==rid and type(st) is int and st>=1):return e(f"bad normalized_count={st!r} run={rid!r}/{prid!r}")
    def gl(k,fn):
        vs=[fn(s[k]) for s in(m,row) if k in s]
        return(None,e(f"bad/missing {k}")) if not vs or any(v is None for v in vs) or len(vs)>1 and vs[0]!=vs[1] else(vs[0],None)
    bs=lambda r:{b(x) for x in r}-{""} if isinstance(r,(list,tuple)) else None
    sl=lambda r:set(t) if isinstance(r,(list,tuple)) and all(isinstance(x,str) and x.strip() for x in r) and len(t:=[x.strip() for x in r])==len(set(t)) else None
    cs={b(s["underlying_code"]) for s in(m,row) if "underlying_code" in s and b(s["underlying_code"])}
    ms={str(s["snapshot_scope_mode"] or "").strip().lower() for s in(m,row) if "snapshot_scope_mode" in s and str(s["snapshot_scope_mode"] or "").strip()}
    if len(cs)>1 or len(ms)>1:return e(f"conflicting underlying={sorted(cs)} mode={sorted(ms)}")
    c,md=next(iter(cs),""),next(iter(ms),"")
    if md!="scoped":return e(f"underlying {c!r} mode={md!r}")
    sc,er=gl("snapshot_scope",bs)
    if er or not sc or not w<=sc:return er or e(f"snapshot_scope={sorted(sc)}")
    job=d(m.get("ingest_job"))
    if isinstance(m.get("ingest_job"),dict) and bs(job.get("symbols"))!=sc:return e(f"snapshot_scope={sorted(sc)} != job symbols {job.get('symbols')!r}")
    emp,er=gl("snapshot_empty_underlyings",bs)
    if er:return er
    obs,er=gl("snapshot_observed_underlyings",bs) if any("snapshot_observed_underlyings" in s for s in(m,row)) else(sc-emp,None)
    if er or obs!=sc-emp:return er or e(f"observed={sorted(obs)} != scope-empty")
    if any("snapshot_underlyings" in s for s in(m,row)):
        und,er=gl("snapshot_underlyings",bs)
        if er or und!=sc:return er or e(f"snapshot_underlyings={sorted(und)} != scope={sorted(sc)}")
    cids,er=gl("snapshot_contract_ids",sl)
    if er:return er
    rcnt,er=gl("snapshot_record_count",lambda v:v if type(v) is int and v>=1 else None)
    if er or rcnt!=st:return er or e(f"snapshot_record_count {rcnt}!={st}")
    def pd(v):
        try:return v if isinstance(v,str) and len(v)==10 and date.fromisoformat(v).isoformat()==v else None
        except ValueError:return None
    if any("snapshot_absent_contracts" in s for s in(m,row)):
        ab,er=gl("snapshot_absent_contracts",sl)
        held,_=gl("snapshot_contracts",sl)
        named={x.split(":")[1] for x in cids if x.count(":")==2}|(held or set())|{str(s["contract"]).strip() for s in(m,row) if str(s.get("contract") or "").strip()}
        if er or ab&named:return er or e(f"contracts {sorted(ab&named)} are both present and absent")
    bad_identity=_ssf_identity_error(m,row)
    if bad_identity:return e(bad_identity)
    mdi,er=gl("snapshot_market_date",pd)
    rs=record_session.isoformat() if hasattr(record_session,"isoformat") else str(record_session or "").strip()[:10]
    if er or(rs and mdi!=rs) or any(str(s.get(k) or "").strip()[:10] not in("",mdi) for s in(m,row) for k in("date","price_date","as_of_date")):return er or e(f"snapshot_market_date {mdi!r}!={rs!r}")
    if any(str(s.get("date") or "")[:10]!=mdi for s in(m,row)):return e(f"normalized date is missing or differs from {mdi!r}")
    tv=[s["tombstone"] for s in(m,row) if "tombstone" in s]
    kv={str(s["kind"]).strip().lower() for s in(m,row) if "kind" in s and str(s["kind"] or "").strip()}
    if any(type(v) is not bool for v in tv) or len(set(tv))>1 or len(kv)>1:return e(f"bad tombstone={tv!r} kind={sorted(kv)}")
    tb,kd=(tv[0] if tv else None),next(iter(kv),"")
    if(tb is True and kd not in("","stock_future_tombstone")) or(tb is False and kd=="stock_future_tombstone"):return e(f"tombstone={tb!r} kind={kd!r}")
    if(obs&emp) or not((obs|emp)<=sc) or not(w<=(obs|emp)):return e(f"incomplete obs={sorted(obs)} emp={sorted(emp)} scope={sorted(sc)}")
    sp=str(source_id or "").strip().split(":")
    # The writer's id is tw-taifex:taifex_ssf_contracts:<contract>:<month>:<hash>; only a tombstone leaves
    # the contract and month empty.
    if len(sp)!=5 or sp[:2]!=["tw-taifex","taifex_ssf_contracts"] or not sp[4].strip():return e(f"source_id {source_id!r} is not a contract record id")
    named_ct=sp[2:4]
    hc=any(x.strip() for x in named_ct)
    if tb is True or kd=="stock_future_tombstone":
        raw=any(_ssf_raw_rows(m,row,f"raw_{side}_row",side) for side in("market","margin")) or any(set(s["raw_row"])-{"market","margin"} for s in(m,row) if isinstance(s.get("raw_row"),dict))
        if hc or raw or any(str(s.get(k) or "").strip() for s in(m,row) for k in("contract","contract_family","contract_month","contract_id")):return e("tombstone has contract evidence")
        # The keyed writer files an empty set under this name, derived from the scope it covers.
        listed=row.get("snapshot_scope")
        marker="ssf-empty:"+hashlib.sha256(",".join(map(str,listed)).encode()).hexdigest()[:16] if isinstance(listed,(list,tuple)) else ""
        # The record's outer layer names the one underlying of a single-stock scope; the row's own symbol is the key.
        allowed=(None,"",marker,*(sc if len(sc)==1 else ()))
        if row.get("symbol")!=marker or m.get("symbol") not in allowed or any(s.get("symbol_canonical") not in(None,"") for s in(m,row)):
            return e(f"tombstone key {row.get('symbol')!r} does not name scope {listed!r}")
        for s in(m,row):
            if("snapshot_contracts" in s and not(isinstance(s["snapshot_contracts"],(list,tuple)) and not s["snapshot_contracts"])) or("snapshot_contract_underlyings" in s and not(isinstance(s["snapshot_contract_underlyings"],dict) and not s["snapshot_contract_underlyings"])):return e("tombstone non-empty contracts")
        return None if(rcnt==1 and st==1 and not cids and not obs and w<=emp and(not c or(len(sc)==1 and c in sc))) else e("bad tombstone")
    if not(obs and len(cids)==rcnt and c and c in obs):return e(f"u={c!r} obs={sorted(obs)} cids={len(cids)} r={rcnt}")
    parts=[x.split(":") for x in cids]
    from .connectors.taiwan_official import _SSF_CONTRACT_CODE, _SSF_CONTRACT_MONTH
    if any(len(p)!=3 or p[0]!="ssf" or not _SSF_CONTRACT_CODE.match(p[1]) or not _SSF_CONTRACT_MONTH.match(p[2]) or not 1<=int(p[2][4:])<=12 for p in parts):return e("bad cids")
    c_cts={p[1] for p in parts}
    if len(obs)>len(c_cts):return e(f"obs={len(obs)}>ct={len(c_cts)}")
    id_evs={str(s["contract_id"]).strip() for s in(m,row) if str(s.get("contract_id") or "").strip()}|{f"ssf:{str(s['contract']).strip()}:{str(s['contract_month']).strip()}" for s in(m,row) if str(s.get("contract") or "").strip() and str(s.get("contract_month") or "").strip()}
    id_evs.add("ssf:"+":".join(named_ct))
    if len(id_evs)!=1 or next(iter(id_evs)) not in cids:return e(f"cid={sorted(id_evs)}")
    tc=next(iter(id_evs)).split(":")[1]
    # ``contract_id`` is the keyed store's key; no other alias may name something else.
    if row.get("contract_id")!=next(iter(id_evs)) or any(s.get(k) not in(None,"",tc,c,row["contract_id"]) for s in(m,row) for k in("symbol","symbol_canonical")):
        return e(f"keyed identity of {sorted(id_evs)} is missing or contradicted")
    sct,er=gl("snapshot_contracts",sl)
    if er or sct!=c_cts or tc not in sct:return er or e("snapshot_contracts mismatch")
    # Coverage is what the run's contracts are written on, not what the scope claims.
    scu,er=gl("snapshot_contract_underlyings",lambda v:{str(k).strip():b(x) for k,x in v.items()} if isinstance(v,dict) and v and all(isinstance(k,str) and k.strip() and b(x) for k,x in v.items()) else None)
    if er or set(scu)!=c_cts or set(scu.values())!=obs or scu.get(tc)!=c:return er or e("snapshot_contract_underlyings mismatch")
    return None


# Sources whose one response legitimately spans several sessions (TAIFEX PutCallRatio returns about 20 days).
MULTI_SESSION_CHIP_DATASETS = frozenset({"taifex_options_chip"})


def _ssf_raw_rows(meta, row, key, side):
    """Every non-empty raw ``side`` row of a record: its own field and the ``raw_row`` wrapper, at both levels."""
    wrapped = [x["raw_row"] for x in (meta, row) if isinstance(x.get("raw_row"), dict)]
    return [x for x in (meta.get(key), row.get(key), *(w.get(side) for w in wrapped)) if isinstance(x, dict) and x]


def _ssf_identity_error(meta, row):
    """Every stated contract identity field, on both layers, must be usable text that agrees."""
    got = {}
    for key in ("contract", "contract_month", "contract_id", "underlying_code"):
        stated = [x[key] for x in (meta, row) if key in x and x[key] is not None]
        if any(not isinstance(v, str) or (v.strip() and not v.strip().upper().split(".")[0].strip("0"))
               for v in stated) or len({v.strip() for v in stated}) > 1:
            return f"invalid or contradicting {key}: {stated!r}"
        got[key] = stated[0].strip() if stated else ""
    # A tombstone states an empty family; any other stated family is the contract's own prefix.
    families = [x["contract_family"] for x in (meta, row) if x.get("contract_family") not in (None, "")]
    if any(family != got["contract"][:2] for family in families):
        return f"contract_family {families!r} does not name contract {got['contract']!r}"
    if got["contract_id"] and got["contract"] and got["contract_month"] and (
            got["contract_id"] != f"ssf:{got['contract']}:{got['contract_month']}"):
        return f"contract_id {got['contract_id']!r} does not name {got['contract']} {got['contract_month']}"
    return None


def _ssf_raw_rows_error(row, meta, day):
    """The raw rows of one contract record, read with the adapter's own column aliases."""
    from .connectors.taiwan_official import ssf_raw_row_identity

    def stated(key):
        return str(row.get(key) or meta.get(key) or "").strip()

    contract, month, underlying = stated("contract"), stated("contract_month"), stated("underlying_code")
    for key, market in (("raw_market_row", True), ("raw_margin_row", False)):
        raws = _ssf_raw_rows(meta, row, key, "market" if market else "margin")
        if not raws or not contract or not underlying:
            return f"record has no {key} for its contract and underlying"
        for raw in raws:
            try:
                got = ssf_raw_row_identity(raw)
            except ValueError as exc:
                return f"raw row refused: {exc}"
            if market and got["session"] != "一般":
                return "raw market row is not a regular-session row"
            bad = stated_row_date_conflicts((raw,), date.fromisoformat(day))
            if bad:
                return f"raw provider dates {bad} conflict with session {day}"
            if (got["contract"] != contract or got["month"] not in ((month,) if market else ("", month))
                    or got["date"] not in ((day,) if market else ("", day))
                    or got["underlying"] not in (("", underlying) if market else (underlying,))):
                return f"raw row {got!r} != {contract} {month} {day} {underlying}"
    return None


def _raw_session_error(row, meta, day):
    """The stored provider dates (raw row, or the response header for dateless rows) must all be the session."""
    from .connectors.taiwan_official import chip_raw_row_session

    stated = set()
    for holder in (meta, row):
        for key in ("raw_row", "payload_raw_dates"):
            if isinstance(holder.get(key), dict):
                try:
                    stated.add(chip_raw_row_session(holder[key]))
                except ValueError as exc:
                    return f"raw date refused: {exc}"
    stated.discard("")
    return None if stated == {day} else f"raw provider dates {sorted(stated)!r} do not prove session {day}"


def margin_row_value_error(meta: Mapping[str, Any], nrow: Mapping[str, Any], connector_id: str = "") -> str | None:
    """Why the layers of a margin row name another dataset, venue, security or balance than each other.

    Every stated value counts, ``0`` and ``False`` included: a raw balance must be stored in ``nrow``."""
    from .connectors.taiwan_official import _FULL_MARKET_COLUMN_ALIASES, _balance, _is_stated, _squash_key

    fields = ("symbol", "margin_previous_balance", "margin_balance", "short_previous_balance", "short_balance")
    columns = {_squash_key(alias): field for field, aliases in zip(fields, _FULL_MARKET_COLUMN_ALIASES)
               for alias in aliases}
    job = meta.get("ingest_job")
    identities: list[Mapping[str, Any]] = [meta, nrow]
    symbols: list[Any] = []
    balances: list[tuple[str, str, Any]] = []
    for holder in (meta, nrow):
        level = holder.get("raw_row")
        while isinstance(level, Mapping):
            # A raw layer that restates the identity is held to the same rule as the stored layers.
            identities.append(level)
            for key, value in level.items():
                field = columns.get(_squash_key(str(key)))
                if field == "symbol" and _is_stated(value):
                    symbols.append(value)
                elif field not in (None, "symbol"):
                    balances.append((field, str(key), value))
            level = level.get("raw_row")
    declared = [x["dataset"] for x in (*identities, job if isinstance(job, Mapping) else {})
                if _is_stated(x.get("dataset"))]
    if any(value != MARGIN_DATASET for value in declared):
        return f"row declares dataset {declared!r}, not {MARGIN_DATASET!r}"
    expected_venues = {v.upper() for v in TW_CHIP_REFRESH_PROFILES.get(connector_id, {}).get("venues") or ()}
    venues = {str(x["venue"]).strip().upper() for x in identities if _is_stated(x.get("venue"))}
    # The keyed writer files a row under ``symbol_canonical`` first, so it names the security as much as ``symbol``.
    symbols += [x["symbol"] for x in (meta, nrow) if _is_stated(x.get("symbol"))]
    for text in (str(x["symbol_canonical"]).strip().upper() for x in identities
                 if _is_stated(x.get("symbol_canonical"))):
        code, _, suffix = text.partition(".")
        symbols.append(code)
        if suffix:
            venues.add({"TW": "TWSE", "TWO": "TPEX"}.get(suffix, suffix))
    if len(venues) > 1 or (expected_venues and venues - expected_venues):
        return f"row layers name venues {sorted(venues)!r}, not {sorted(expected_venues)!r}"
    # A row stored without any symbol is refused by the anchor rule, which says so.
    if len({str(value).strip().upper() for value in symbols}) > 1:
        return f"row layers name different securities: {symbols!r}"
    for field, key, value in balances:
        try:
            raw = _balance(value)
        except ValueError as exc:
            return f"raw balance refused: {exc}"
        if raw is not None and field not in nrow:
            return f"raw {key!r}={value!r} is missing from the stored {field}"
        for layer in (meta, nrow):
            if field in layer and (isinstance(layer[field], bool) or layer[field] != raw):
                return f"{field} {layer[field]!r} does not match raw {key!r}={value!r}"
    return None


def _margin_row_date_error(connector_id: str, row: Mapping[str, Any], meta: Mapping[str, Any], day: str) -> str | None:
    """A row is dated by the provider's raw date; a chained row whose raw rows state none, by its acquisition time."""
    from .connectors.taiwan_official import margin_raw_balance_error

    for holder in (meta, row):
        problem = margin_raw_balance_error(holder.get("raw_row") or {})
        if problem:
            return f"raw balance refused: {problem}"
    bad = stated_row_date_conflicts((meta, row), date.fromisoformat(day))
    if bad:
        return f"raw provider dates {bad} conflict with session {day}"
    problem = _raw_session_error(row, meta, day)
    chained = any(x.get("session_chain") is not None for x in (meta, row))
    if problem and chained and problem.startswith("raw provider dates []"):
        return dateless_acquisition_error(
            connector_id, [meta.get("ingest_time"), row.get("ingest_time")], date.fromisoformat(day))
    return problem


def _chip_source_id_error(source_id: Any, connector_id: str, dataset: str, meta: Mapping[str, Any],
                          row: Mapping[str, Any]) -> str | None:
    """Why a stored record's id is not the official writer's ``prefix:dataset:...:hash`` for this very row."""
    from .connectors.taiwan_official import _symbol_canonical

    parts = str(source_id or "").strip().split(":")
    official = connector_id.startswith("tw-official-")
    size = 6 if dataset == "taifex_tx_daily" else 5
    bad = f"source_id {source_id!r} does not name this {dataset} record"
    if len(parts) != size or parts[:2] != ["tw-official" if official else "tw-taifex", dataset] or not parts[-1]:
        return bad
    if official:
        venues = {v.upper() for v in TW_CHIP_REFRESH_PROFILES.get(connector_id, {}).get("venues") or ()}
        stated = {str(x["venue"]).strip().upper() for x in (meta, row) if x.get("venue")}
        symbols = {str(x["symbol"]).strip().upper() for x in (meta, row) if x.get("symbol")}
        if parts[2].upper() not in venues or stated - {parts[2].upper()} or symbols - {parts[3].upper()}:
            return bad
        # The keyed writer builds its key from these values as they are, so each must be exactly what it wrote.
        ticker = parts[3].upper()
        canonical = {_symbol_canonical(ticker, parts[2])} | ({ticker} if ticker in ("TWSE", "TPEX") else set())
        for holder in (meta, row):
            for key in ("symbol", "symbol_canonical", "stock_id", "code"):
                if holder.get(key) not in (None, ""):
                    if str(holder[key]) not in (canonical if key == "symbol_canonical" else {ticker}):
                        return f"{bad}: {key} names {holder[key]!r}"
            # The official writer states no investor class; one would move the row to another keyed row.
            if any(holder.get(key) not in (None, "") for key in ("investor_class", "institution", "investor_type")):
                return f"{bad}: states an investor class"
        return _raw_identity_error(meta, row, {"symbol": parts[3].upper()}, bad)
    if size == 6:
        named = {"contract": parts[2], "contract_month": parts[3], "trading_session": parts[4]}
        keys = {"contract_id": {f"taifex:{parts[2]}:{parts[3]}:{parts[4]}"}}
        keys["symbol"] = keys["symbol_canonical"] = {parts[2], *keys["contract_id"]}
        if not row.get("contract_id"):
            return f"{bad}: the stored row has no contract_id"
    else:
        named = {"contract": parts[2], "participant_group": parts[3]}
        keys = {key: {parts[2]} for key in ("contract_id", "symbol", "symbol_canonical")}
    for key, allowed in keys.items():
        if any(str(x[key]) not in allowed for x in (meta, row) if x.get(key) not in (None, "")):
            return f"{bad}: {key} disagrees"
    for key, value in named.items():
        stated = {str(x[key]) for x in (meta, row) if x.get(key)}
        # Put/call rows have no participant group; their writer names them ``ALL``.
        if stated - {value} or (key == "participant_group" and not stated and value != "ALL"):
            return bad
    return _raw_identity_error(meta, row, named, bad)


def _raw_identity_error(meta: Mapping[str, Any], row: Mapping[str, Any], named: Mapping[str, str], bad: str) -> str | None:
    """Every raw layer that states a part of the id must state the same one, read with the writer's own columns."""
    from .connectors import taiwan_official as official

    tx = "trading_session" in named
    columns = {
        "symbol": (official._FULL_MARKET_SYMBOL_COLUMNS, str.upper),
        "contract": (("Contract", "契約名稱", "商品名稱", "商品代號", "契約代號", "contract", "ContractCode"),
                     str.upper if tx else lambda v: official._TAIFEX_CONTRACT_ALIASES.get(v, v)),
        "contract_month": (("ContractMonth(Week)",), str),
        "trading_session": (("TradingSession",), lambda v: official._TX_DAILY_SESSIONS.get(v, v)),
        "participant_group": (("身分別", "身份別", "ParticipantGroup", "participant_group", "Identity", "Item"), str),
    }
    for holder in (meta, row):
        level = holder.get("raw_row")
        while isinstance(level, Mapping):
            for key, value in named.items():
                names, canonical = columns[key]
                if any(official._is_stated(level.get(name)) and canonical(str(level[name]).strip()) != value
                       for name in names):
                    return f"{bad}: raw {key} disagrees"
            level = level.get("raw_row")
    return None


def margin_session_chain_error(chain: Any, connector_id: str, day: str) -> str | None:
    """Why a stored ``session_chain`` does not prove that a margin row belongs to session ``day``."""
    bad = f"invalid session_chain evidence: {chain!r}"
    if not (isinstance(chain, Mapping) and chain.get("connector_id") == connector_id
            and str(chain.get("session") or "") == day):
        return bad
    status, matched, mismatched = chain.get("status"), chain.get("matched_count"), chain.get("mismatched_count")
    if type(matched) is not int or type(mismatched) is not int:
        return bad
    if status == "chain_verified":
        ok = matched > 0 and mismatched >= 0 and matched >= MARGIN_CHAIN_MIN_MATCH_RATIO * (matched + mismatched)
    elif status == "first_load_accepted":
        ok = chain.get("first_load_accepted") is True and matched == mismatched == 0
    else:
        ok = False
    return None if ok else bad


def margin_chain_claim_error(chain: Mapping[str, Any], rows: int, without_previous: int, without_current: int) -> str | None:
    """Why a batch of ``rows`` stored rows cannot carry ``chain``: the write gates restated for readback and lookups."""
    matched = chain.get("matched_count", 0)
    compared = matched + chain.get("mismatched_count", 0)
    if compared > rows:
        return f"session_chain compares {compared} rows in a batch of {rows}"
    if chain.get("status") != "first_load_accepted":
        uncomparable = without_previous
        if chain.get("connector_id") == "tw-official-twse-margin-balances":
            if "uncomparable_count" in chain:
                # Today's balances cannot tell us which pairs were blank against yesterday's anchor.
                uncomparable = chain["uncomparable_count"]
                if type(uncomparable) is not int or not 0 <= uncomparable <= rows - compared:
                    return f"invalid session_chain uncomparable_count: {uncomparable!r}"
            else:
                # Legacy TWSE chains counted equal empty pairs as matches.
                blank = max(0, compared - (rows - without_previous))
                matched -= blank
                compared -= blank
                uncomparable = max(0, without_previous - blank - without_current)
        elif compared > rows - without_previous:
            return f"session_chain compares {compared} rows but only {rows - without_previous} carry a previous balance"
        if matched <= 0 or matched < MARGIN_CHAIN_MIN_MATCH_RATIO * (compared + uncomparable):
            return (f"session_chain matched {matched} of {compared} compared and {uncomparable} "
                    "uncomparable rows, below the write gate")
    if rows - without_current < MARGIN_CHAIN_MIN_MATCH_RATIO * rows:
        return f"session_chain batch has current balances on only {rows - without_current} of {rows} rows"
    return None


def _lacks_balances(row: Mapping[str, Any], *keys: str) -> bool:
    return all(_numeric_balance(row.get(key)) is None for key in keys)


def _refuse_impossible_chain_claims(connector_id: str, session: date,
                                    chained: Mapping[str, tuple[Mapping[str, Any], Mapping[str, Any]]]) -> None:
    """``chained``: symbol -> (chain, normalized_row) of every chained row of one stored session."""
    values = [nrow for _, nrow in chained.values()]
    without_previous = sum(_lacks_balances(n, "margin_previous_balance", "short_previous_balance") for n in values)
    without_current = sum(_lacks_balances(n, "margin_balance", "short_balance") for n in values)
    for chain, _ in chained.values():
        problem = margin_chain_claim_error(chain, len(values), without_previous, without_current)
        if problem:
            raise ChipSessionUndecidable(
                f"{connector_id}: previous session {session.isoformat()} holds invalid session_chain evidence: {problem}"
            )


def _keyed_receipt_error(refs, dataset, run_id, day, count, content):
    """One receipt's keyed-writer proof; ``content`` carries what each partition generation held across receipts."""
    # No refusal is not proof: the writer must say this run's rows are in this partition, and the partition
    # must be able to hold them (a shared partition may hold more).
    said = [r for r in refs.get("keyed_receipts") or () if isinstance(r, dict) and r.get("dataset") == dataset]
    here = [r for r in said if r.get("partition") == day]
    # Entries dropped by the receipt size bound carry only a status count: a dropped failure still counts, and a
    # single-session dataset has no second partition to drop.
    omitted = refs.get("keyed_receipts_omitted")
    if omitted is not None and (
            not isinstance(omitted, dict) or set(omitted) - {"written", "unchanged"}
            or (omitted and dataset not in MULTI_SESSION_CHIP_DATASETS)):
        return f"keyed receipts omitted {omitted!r} leave the write unproven"
    # One writer answer per partition: a repeated one contradicts the other, whatever it claims.
    if (not here or type(count) is not int or len({r.get("partition") for r in said}) != len(said)
            or (dataset not in MULTI_SESSION_CHIP_DATASETS and len(here) != len(said))
            or any(r.get("status") not in ("written", "unchanged") or r.get("ingest_run_id") != run_id
                   or type(r.get("generation")) is not int or r["generation"] < 1
                   or not str(r.get("content_digest") or "").strip() for r in said)
            or any(r.get("run_key_count") != count or type(r.get("stored_row_count")) is not int
                   or r["stored_row_count"] < count for r in here)):
        return f"keyed store does not prove {count} rows in partition {day}: {said!r}"
    for r in said:
        held = (r["content_digest"], r.get("stored_row_count"), r.get("run_key_count"))
        if content.setdefault((r.get("partition"), r["generation"]), held) != held:
            return f"receipts disagree on partition {r.get('partition')} generation {r['generation']}"
    return None


def _refused_rows_error(label, state, count):
    """A run that refused rows, or whose row counts disagree with what it stored, is not complete."""
    if state.get("rejected_count") not in (None, 0) or state.get("raw_count") not in (None, count):
        return (f"{label} raw_count={state.get('raw_count')!r} rejected_count={state.get('rejected_count')!r} "
                f"contradict {count!r} stored rows")
    return None


def chip_receipt_storage_error(connector_id, dataset, receipts, run_id, session, count, metadata=None, latest_run=None,
                               freshness=None, record=None):
    # What the run really stored: its own successful receipts, the keyed writer's proof and run/partition/date/count
    # refs. Preflight and terminal share this verdict; receipt order never decides it.
    from .daily_bars_store import KEYED_DATASETS
    from .market_data_storage import keyed_datasets_write_mode

    ssf = connector_id == "tw-taifex-futures-options-chip"
    e = lambda msg: f"{connector_id} storage evidence for run {run_id!r}: {msg}"
    found = [r for r in receipts or () if isinstance(r, dict) and r.get("ingest_run_id") == run_id and r.get("connector_id") == connector_id]
    if not found or any(not isinstance(r.get("storage_refs"), dict) or not r["storage_refs"] for r in found):
        return e("receipt has no storage manifest")
    # Every receipt of the run must agree: a later success does not erase a failure or a different count.
    for receipt in found:
        manifest = receipt["storage_refs"]
        refused = [r for r in manifest.get("keyed_rejections") or ()
                   if not isinstance(r, dict) or r.get("dataset") == dataset]
        if refused:
            return e(f"keyed partition refused {refused!r}")
        if receipt.get("status") != "completed" or receipt.get("typed_failure") is not None:
            return e(f"receipt status={receipt.get('status')!r} is not a successful run")
        if not receipt.get("source_timestamp") or receipt.get("source_timestamp_status") != "valid":
            return e(f"receipt source_timestamp={receipt.get('source_timestamp')!r} "
                     f"status={receipt.get('source_timestamp_status')!r} is not valid provider time")
        if manifest.get("ingest_run_id") != run_id or receipt.get("normalized_count") != count:
            return e(f"manifest run={manifest.get('ingest_run_id')!r} receipt count="
                     f"{receipt.get('normalized_count')!r} != {count!r}")
        problem = _refused_rows_error("receipt", receipt, count)
        if problem:
            return e(problem)
    if record is not None and record.get("status") not in (None, "", "normalized", "valid"):
        return e(f"latest_source_record status={record.get('status')!r}")
    if record is not None:
        for key, wanted in (("connector_id", connector_id), ("dataset", dataset)):
            if record.get(key) not in (None, "", wanted):
                return e(f"latest_source_record {key}={record.get(key)!r} is not {wanted!r}")
        bad = stated_row_date_conflicts(
            ({k: v for k, v in record.items() if k != "metadata"},), date.fromisoformat(str(session)[:10]))
        if bad:
            return e(f"latest_source_record dates {bad} are not session {str(session)[:10]}")
    if freshness is not None:
        state = freshness if isinstance(freshness, dict) else {}
        latest = state.get("latest_receipt") if isinstance(state.get("latest_receipt"), dict) else {}
        if state.get("source_timestamp_status") != "valid":
            return e(f"freshness source_timestamp_status={state.get('source_timestamp_status')!r} != 'valid'")
        if (latest.get("ingest_run_id") != run_id or latest.get("status") not in (None, "", "completed")
                or latest.get("typed_failure") is not None
                or latest.get("source_timestamp_status") not in (None, "valid")
                or type(latest.get("normalized_count")) is not int or latest["normalized_count"] != count):
            return e(f"latest_receipt {latest.get('ingest_run_id')!r}/{latest.get('status')!r}/"
                     f"{latest.get('normalized_count')!r}/{latest.get('source_timestamp_status')!r} "
                     "is not this successful run")
        problem = _refused_rows_error("latest_receipt", latest, count)
        if problem:
            return e(problem)
    run = latest_run if isinstance(latest_run, dict) else {}
    if run.get("ingest_run_id") != run_id or run.get("normalized_count") != count or run.get("status") != "completed":
        return e(f"latest_run {run.get('ingest_run_id')!r}/{run.get('normalized_count')!r}/{run.get('status')!r} disagrees")
    problem = _refused_rows_error("latest_run", run, count)
    if problem:
        return e(problem)
    meta = metadata if isinstance(metadata, dict) else {}
    row = meta.get("normalized_row") if isinstance(meta.get("normalized_row"), dict) else {}
    if any(x.get("source_ingest_run_id") not in (None, run_id) for x in (meta, row)):
        return e("record names another source_ingest_run_id")
    day = str(session)[:10]
    job = meta.get("ingest_job") if isinstance(meta.get("ingest_job"), dict) else {}
    declared = [x["dataset"] for x in (meta, row, job) if x.get("dataset") not in (None, "")]
    if any(value != dataset for value in declared):
        return e(f"record declares dataset {declared!r}, not {dataset!r}")
    schema = "tw_taifex_ssf_contracts.v1" if ssf else TW_CHIP_REFRESH_PROFILES.get(connector_id, {}).get("schema_hash")
    provenance = record.get("provenance") if isinstance(record, dict) else None
    stated = [x["schema_hash"] for x in (meta, row, provenance)
              if isinstance(x, dict) and x.get("schema_hash") not in (None, "")]
    if schema and any(value != schema for value in stated):
        return e(f"record declares schema_hash {stated!r}, not {schema!r}")
    if ssf:
        bad = stated_row_date_conflicts((meta, row), date.fromisoformat(day))
        if bad:
            return e(f"raw provider dates {bad} conflict with session {day}")
    if connector_id == "tw-finmind-broker-daily-report":
        from .connectors.finmind_taiwan import broker_stated_date_conflicts

        bad = broker_stated_date_conflicts((meta, row), day)
        if bad:
            return e(f"record trade dates {bad} are not session {day}")
        stated = {str(x.get(k) or "").strip()[:10] for x in (meta, row, provenance) if isinstance(x, dict)
                  for k in ("date", "trade_date")} - {"", day}
        if stated:
            return e(f"record trade dates {sorted(stated)!r} are not session {day}")
        if record is not None:
            from .connectors.finmind_taiwan import broker_record_identity_error

            problem = broker_record_identity_error({**record, "metadata": meta}, day)
            if problem:
                return e(problem)
    mode = keyed_datasets_write_mode()
    if mode != "run_files" and dataset in KEYED_DATASETS:
        content: dict[tuple, tuple] = {}
        for receipt in found:
            problem = _keyed_receipt_error(receipt["storage_refs"], dataset, run_id, day, count, content)
            if problem:
                return e(problem)
    # A plain scheduled run of a single-endpoint source carries no session date: its job is absent or names only the
    # dataset. A fanout job (always the case for SSF) carries the schedule day, which is not the provider's data day:
    # an early publication is one session ahead of it.
    plain = not ssf and ("ingest_job" not in meta or meta["ingest_job"] == {"dataset": dataset})
    if not plain:
        try:
            scheduled_day = date.fromisoformat(str(job.get("run_date") or ""))
            if scheduled_day < previous_chip_session(date.fromisoformat(day), is_session_day=governed_chip_session_day):
                raise ValueError("older")
            # The broker report is requested by its job day, so no early publication puts it a day ahead.
            if connector_id == "tw-finmind-broker-daily-report" and scheduled_day.isoformat() != day:
                raise ValueError("other session")
            if not _is_chip_session_day(scheduled_day, governed_chip_session_day):
                raise ValueError("closed")
            # A run cannot have been scheduled for a day after the one it finished on.
            for receipt in found:
                finished = str(receipt.get("finished_at") or receipt.get("created_at") or "").replace("Z", "+00:00")
                if scheduled_day > datetime.fromisoformat(finished).astimezone(TAIPEI_TZ).date():
                    raise ValueError("future")
        except ValueError:
            return e(f"ingest_job.run_date {job.get('run_date')!r} does not fit session {day} and its receipt time")
    if ssf and not (row.get("tombstone") or meta.get("tombstone")):
        problem = _ssf_raw_rows_error(row, meta, day)
        if problem:
            return e(problem)
    schedule = CHIP_PUBLICATION_SCHEDULES.get(connector_id)
    # Every row is proven by the provider's raw date; only a margin row without one may use its balance chain.
    chains = [x["session_chain"] for x in (meta, row) if x.get("session_chain") is not None]
    margin = connector_id in margin_chain_connector_ids()
    if any(chain != chains[0] for chain in chains):
        return e(f"session_chain layers contradict each other: {chains!r}")
    for chain in chains:
        problem = margin_session_chain_error(chain, connector_id, day) if margin else "session_chain on a non-margin source"
        if problem:
            return e(problem)
    if margin:
        problem = margin_row_value_error(meta, row, connector_id)
        if problem:
            return e(problem)
        if chains:
            problem = margin_chain_claim_error(
                chains[0], count, _lacks_balances(row, "margin_previous_balance", "short_previous_balance"),
                _lacks_balances(row, "margin_balance", "short_balance"))
            if problem:
                return e(problem)
            # One record cannot show what its batch lacks; where the rows are readable, judge all of them.
            from .daily_bars_store import DailyBarsError

            try:
                if _stored_margin_rows(None, date.fromisoformat(day)):
                    stored_margin_session_lookup()(connector_id, date.fromisoformat(day))
            except (ChipSessionUndecidable, DailyBarsError, OSError, ValueError) as exc:
                return e(f"stored batch of session {day} is refused: {exc}")
    if record is not None and not ssf and connector_id != "tw-finmind-broker-daily-report" and schedule is not None:
        problem = _chip_source_id_error(record.get("source_id"), connector_id, dataset, meta, row)
        if problem:
            return e(problem)
    if not ssf and connector_id != "tw-finmind-broker-daily-report" and schedule is not None:
        dated = any(isinstance(x.get(k), dict) and x[k] for x in (meta, row) for k in ("raw_row", "payload_raw_dates"))
        # Rows stored before sessions were stamped carry an empty date and no chain; only TWSE margin ever did.
        # Their session is still checked against the acquisition time by the record-date rule.
        legacy = margin and schedule.body_date_field is None and not (meta.get("date") or row.get("date"))
        problem = _margin_row_date_error(connector_id, row, meta, day) if dated or chains or not legacy else None
        if problem:
            return e(problem)
    # Under keyed_only the keyed store is the only store of this dataset; its receipts were proven above.
    if not (mode == "keyed_only" and dataset in KEYED_DATASETS):
        for receipt in found:
            problem = _chip_run_file_error(
                e, dataset, receipt["storage_refs"], run_id, day, count, meta, require_record_raw=ssf)
            if problem:
                return problem
    # A receipt is history: what it claims has to be readable now.
    problem = _probe_stored_contract(connector_id, dataset, run_id, day, count)
    return e(problem) if problem else None


# Set by the host-side preflight and terminal verifier, which cannot read the source-ingest data volume themselves.
CHIP_STORE_SERVICE_ENV = "TW_CHIP_STORE_SERVICE"
_STORE_PROBE_SCRIPT = (
    "import json, sys\n"
    "from services.source_ingestion.chip_publication_schedule import chip_stored_contract_error\n"
    "print(json.dumps(chip_stored_contract_error(**json.load(sys.stdin))))\n"
)


def _probe_stored_contract(connector_id: str, dataset: str, run_id: str, day: str, count: int) -> str | None:
    """``chip_stored_contract_error`` run where the stored data is; an unreadable answer is never a pass."""
    args = {"connector_id": connector_id, "dataset": dataset, "run_id": run_id, "day": day, "count": count}
    service = os.environ.get(CHIP_STORE_SERVICE_ENV, "").strip()
    if not service:
        return chip_stored_contract_error(**args)

    def docker(*command: str, stdin: str | None = None) -> str:
        done = subprocess.run(["docker", *command], input=stdin, capture_output=True, text=True, timeout=60, check=True)
        return done.stdout.strip().splitlines()[-1]

    # Looked up only here: a run whose evidence already fails never touches the container.
    try:
        container = docker("compose", "-p", "pantheon", "-f", "docker-compose.yml", "ps", "-q", service)
        answer = json.loads(docker("exec", "-i", container, "python3", "-c", _STORE_PROBE_SCRIPT,
                                   stdin=json.dumps(args)))
    except (OSError, subprocess.SubprocessError, ValueError, IndexError) as exc:
        return f"stored data probe failed: {type(exc).__name__}"
    return answer if answer is None or isinstance(answer, str) else "stored data probe returned no verdict"


def _stored_chip_row_proves(row: Mapping[str, Any], connector_id: str, dataset: str, day: str) -> bool:
    """One persisted row of this source that states only session ``day`` and names what its own id names."""
    if row.get("connector_id") != connector_id:
        return False
    meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
    nrow = meta.get("normalized_row") if isinstance(meta.get("normalized_row"), Mapping) else {}
    outer = {key: value for key, value in row.items() if key != "metadata"}
    if connector_id == "tw-finmind-broker-daily-report":
        from .connectors.finmind_taiwan import broker_stored_row_error

        return broker_stored_row_error(row, day) is None
    if stated_row_date_conflicts((outer, meta, nrow), date.fromisoformat(day)):
        return False
    if connector_id == "tw-taifex-futures-options-chip" or row.get("source_id") in (None, ""):
        return True  # SSF scope and raw rows are judged on the run's own record and receipts
    return _chip_source_id_error(row.get("source_id"), connector_id, dataset, meta, nrow) is None


def chip_stored_contract_error(*, connector_id: str, dataset: str, run_id: str, day: str, count: int,
                               root: str | Path | None = None) -> str | None:
    """Why the current stores no longer hold the ``count`` rows run ``run_id`` claims for session ``day``.

    Read-only. A shared keyed partition may hold more than this run wrote; fewer provable rows are a loss."""
    from .daily_bars_store import KEYED_DATASETS, DailyBarsError, KeyedDatasetStore
    from .market_data_storage import _iter_normalized_rows, keyed_datasets_write_mode, normalized_dataset_base

    base = Path(root) if root is not None else _margin_store_root()
    mode = keyed_datasets_write_mode()

    def proven(rows) -> int:
        return len({str(row.get("source_id") or index) for index, row in enumerate(rows)
                    if _stored_chip_row_proves(row, connector_id, dataset, day)})

    try:
        if mode != "run_files" and dataset in KEYED_DATASETS:
            if connector_id == "tw-finmind-broker-daily-report":
                from .finmind_broker_backfill import _broker_read_store

                store = _broker_read_store(base)
            else:
                store = KeyedDatasetStore(base, KEYED_DATASETS[dataset])
            check = store.verify_partition(day)
            if not check.get("verified"):
                return f"stored keyed partition {day} of {dataset} does not verify: {check.get('reason')}"
            held = proven(store.records(day))
            if held < count:
                return f"stored keyed partition {day} of {dataset} proves {held} of the {count} claimed rows"
        if not (mode == "keyed_only" and dataset in KEYED_DATASETS):
            tree = normalized_dataset_base(base, dataset)
            files = [path for path in sorted(tree.glob("date=*/*.jsonl*")) if path.name.split(".")[0] == run_id]
            mine = [path for path in files if path.parent.name == f"date={day}"]
            held = proven([row for path in mine for row in _iter_normalized_rows(path)])
            if dataset in MULTI_SESSION_CHIP_DATASETS:
                others = sum(len(list(_iter_normalized_rows(path))) for path in files if path not in mine)
                complete = held > 0 and held + others >= count
            else:
                complete = held >= count
            if not complete:
                return f"stored run files of {dataset} session {day} prove {held} of the {count} claimed rows"
    except (DailyBarsError, OSError, EOFError, ValueError, zlib.error) as exc:
        return f"stored data of {dataset} session {day} is unreadable: {type(exc).__name__}"
    return None


def _chip_run_file_error(e, dataset, refs, run_id, day, count, meta, *, require_record_raw):
    """Run-file refs of the run: every partition is this run's, the session is present and the rows add up."""
    compact = "compact_schema" in refs
    multi = dataset in MULTI_SESSION_CHIP_DATASETS
    if refs.get("unlisted_ref_count"):
        return e("manifest has unlisted refs")
    # Stated totals must agree with the lists they total.
    summary = refs.get("summary") if isinstance(refs.get("summary"), dict) else {}
    ref_counts = refs.get("ref_counts") if isinstance(refs.get("ref_counts"), dict) else {}
    for label in ("raw", "normalized"):
        if compact:
            groups = [x for x in (refs.get("stores") or {}).get(label) or () if isinstance(x, dict)]
            inline = list((refs.get("inline_refs") or {}).get(label) or ())
            everything, total = groups + inline, sum(x.get("count") or 0 for x in groups) + len(inline)
        else:
            everything = list(refs.get(f"{label}_refs") or ())
            total = len(everything)
        for stated, actual in (
            (ref_counts.get(label), total), (summary.get(f"{label}_ref_count"), total),
            (summary.get("normalized_row_count") if label == "normalized" else None,
             sum(x.get("row_count") or 0 for x in everything if isinstance(x, dict))),
        ):
            if stated is not None and stated != actual:
                return e(f"stated {label} count {stated!r} != listed {actual!r}")
    checked = []
    # The record lists each partition of the run; a compact receipt only groups them, so it goes first.
    if require_record_raw or "raw_storage_refs" in meta or (multi and compact):
        checked.append(("record raw", meta.get("raw_storage_refs")))
    for label in ("raw", "normalized"):
        if compact:
            entries = list((refs.get("stores") or {}).get(label) or ()) + list((refs.get("inline_refs") or {}).get(label) or ())
        else:
            entries = refs.get(f"{label}_refs")
        checked.append((label, entries))
    def is_day(text):
        try:
            return date.fromisoformat(text).isoformat() == text
        except ValueError:
            return False

    partitions = None  # {date: rows} as the first explicit list states them
    for label, entries in checked:
        rows, listed = 0, {}
        tree = "normalized" if label == "normalized" else "raw"
        mine = [x for x in entries or () if isinstance(x, dict) and x.get("dataset") == dataset]
        for x in mine:
            grouped = "uri_pattern" in x
            first = str(x.get("first_date" if grouped else "date"))
            last = str(x.get("last_date" if grouped else "date"))
            uri = str(x.get("uri") or x.get("uri_pattern") or "").replace("{date}", first)
            # A multi-session run lists one partition per session; only a grouped range must span the target day.
            in_range = is_day(first) and is_day(last) and (
                first == last == day if not multi else first <= day <= last if grouped else True)
            if (not in_range or (grouped and not multi and x.get("count") != 1) or f"/{dataset}/date={first}/" not in uri or f"/{tree}/" not in uri
                    or uri.rsplit("/", 1)[-1].split(".")[0] != run_id or type(x.get("row_count")) is not int):
                return e(f"{label} ref is not this run's {day} partition: {x!r}")
            rows += x["row_count"]
            if not grouped:
                listed[first] = listed.get(first, 0) + x["row_count"]
        if not mine or rows != count:
            return e(f"{label} refs hold {rows} rows, expected {count}")
        # One run writes one file per partition, so a partition listed twice is not additional rows.
        uris = [str(x.get("uri") or x.get("uri_pattern")) for x in mine]
        if len(set(uris)) != len(uris) or (not multi and len(mine) != 1):
            return e(f"{label} refs list a partition more than once: {uris!r}")
        if not multi:
            continue
        if any("uri_pattern" in x for x in mine):
            group = mine[0]
            if (partitions is None or len(mine) != 1 or group.get("count") != len(partitions)
                    or (group.get("first_date"), group.get("last_date")) != (min(partitions), max(partitions))):
                return e(f"{label} group {mine!r} disagrees with the record's partitions")
            continue
        if (len(listed) != len(mine) or day not in listed or min(listed.values()) < 1
                or (partitions is not None and listed != partitions)):
            return e(f"{label} partitions {sorted(listed)!r} lack session {day} or disagree")
        partitions = listed
    return None


def previous_chip_session(
    session: date,
    *,
    is_session_day: Callable[[date], bool] | None = None,
    allow_weekend_sessions: bool = False,
) -> date:
    """The session directly before ``session`` (weekday-only when no calendar is given)."""
    cursor = session - timedelta(days=1)
    for _ in range(20):
        if _is_chip_session_day(cursor, is_session_day, allow_weekend_sessions=allow_weekend_sessions):
            return cursor
        cursor -= timedelta(days=1)
    raise ChipSessionUndecidable(f"no session found before {session.isoformat()}")


# Hosted read-only measurements of stored TWSE margin rows. Right sessions: 498/498 and 500/500 (2026-11-20 sample),
# 1272 of 1311 = 97.0% (2026-11-24; the exchange revised the previous balance of 39 symbols) and 1304 of 1311 = 99.5%
# (2026-11-23). Wrong sessions: 102 of 500 = 20%, 186 of 1311 = 14.2%, 185 of 1311 = 14.1% (13.5 to 14.2% on the
# full market). The earlier 99% rule came from a 500-row sample and refused the correct 11/24 session, so the
# threshold sits between the two populations (0.97 and above accepted, 0.20 and below refused).
MARGIN_CHAIN_MIN_MATCH_RATIO = 0.90
MARGIN_CHAIN_MAX_MISMATCH_SYMBOLS = 10
MARGIN_CHAIN_GAP_LOOKBACK_SESSIONS = 10
MARGIN_DATASET = "tw_margin_short_balance"


def margin_chain_connector_ids() -> tuple[str, ...]:
    return tuple(c for c, p in TW_CHIP_REFRESH_PROFILES.items() if p.get("dataset") == MARGIN_DATASET)


def _margin_store_root() -> Path:
    import os

    explicit = os.environ.get("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT")
    if explicit:
        return Path(explicit)
    return Path(os.environ.get("SOURCE_INGEST_DATA_DIR", "/data/source-ingest")) / "market_data_store"


def stated_row_date_conflicts(holders: Sequence[Any], session: date, extra: Sequence[Any] = (), *,
                              also_keys: frozenset[str] = frozenset(), parse: Callable[[Any], date | None] | None = None,
                              ) -> list[str]:
    """Every date a row states, on any layer, that is not ``session``. Write, preflight, readback and the
    next-day chain share this one rule."""
    from .connectors.taiwan_official import _CHIP_RAW_DATE_SQUASHED_KEYS, _parse_strict_tw_date, _squash_key

    keys = _CHIP_RAW_DATE_SQUASHED_KEYS | {"asofdate", "pricedate"} | also_keys
    parse = parse or _parse_strict_tw_date
    values, broken = list(extra), []
    pending = list(holders)
    while pending:  # every layer with every raw_row and payload_raw_dates level under it
        source = pending.pop()
        if source is None or (isinstance(source, str) and not source.strip()):
            continue
        if not isinstance(source, Mapping):
            broken.append(source)
            continue
        for key, value in source.items():
            name = _squash_key(str(key))
            if name in keys:
                values.append(value)
            elif name == "eventtime":
                day = _taipei_day(value)
                if day and _parse_strict_tw_date(day) != session:
                    broken.append(f"event_time {day}")
        pending += [source.get("raw_row"), source.get("payload_raw_dates")]
    # Only None and blank text are absent: 0 or False is a broken date, never an undated row.
    return sorted({str(v) for v in values if v is not None and str(v).strip() and parse(v) != session}
                  | {str(v) for v in broken})


def _stored_row_is_of_session(connector_id: str, row: Mapping[str, Any], meta: Mapping[str, Any],
                              nrow: Mapping[str, Any], session: date) -> bool:
    """True for a row dated ``session``, False for an undated legacy row; a contradicting or broken date fails closed."""
    chains = [x["session_chain"] for x in (meta, nrow) if x.get("session_chain") is not None]
    if any(chain != chains[0] for chain in chains):
        raise ChipSessionUndecidable(
            f"{connector_id}: stored margin partition {session.isoformat()} holds a row whose session_chain "
            "layers contradict each other (conflict)"
        )
    stated = [chain.get("session") for chain in chains[:1] if isinstance(chain, Mapping)]
    outer = {key: value for key, value in row.items() if key != "metadata"}
    bad = stated_row_date_conflicts((outer, meta, nrow), session, stated)
    if bad:
        raise ChipSessionUndecidable(
            f"{connector_id}: stored margin partition {session.isoformat()} holds a row dated {bad} (conflict)"
        )
    # Rows stored before PR 7655 carry date ''; any other date they hold was checked above.
    problem = margin_row_value_error(meta, nrow, connector_id)
    if problem:
        raise ChipSessionUndecidable(
            f"{connector_id}: stored margin partition {session.isoformat()} holds an inconsistent row: {problem}"
        )
    dated = any(str(v or "").strip() for v in (meta.get("date"), nrow.get("date")))
    if dated or chains:
        if row.get("dataset") not in (None, "", MARGIN_DATASET):
            problem = f"stored dataset {row.get('dataset')!r} is not {MARGIN_DATASET!r}"
        elif row.get("source_id") not in (None, ""):
            problem = _chip_source_id_error(row.get("source_id"), connector_id, MARGIN_DATASET, meta, nrow)
        else:
            problem = None
        if problem:
            raise ChipSessionUndecidable(
                f"{connector_id}: stored margin partition {session.isoformat()} holds an inconsistent row: {problem}"
            )
    return dated


def _taipei_day(value: Any) -> str:
    """Taipei calendar day of a stored ``event_time``; text that is not a date or a timestamp is returned as is."""
    text = "" if value is None else str(value).strip()
    if len(text) <= 10:
        return text
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if parsed.tzinfo is None or (parsed.hour, parsed.minute, parsed.second) == (0, 0, 0):
        return parsed.date().isoformat()  # midnight stamps name the session itself (``<date>T00:00:00Z``)
    return parsed.astimezone(timezone(timedelta(hours=8))).date().isoformat()


def _anchor_symbol(connector_id: str, meta: Mapping[str, Any], nrow: Mapping[str, Any], session: date) -> str:
    symbol = str(nrow.get("symbol") or meta.get("symbol") or "").strip().upper()
    if not symbol:
        raise ChipSessionUndecidable(
            f"{connector_id}: stored margin partition {session.isoformat()} holds a dated row without a symbol"
        )
    return symbol


def _stored_margin_rows(root: str | Path | None, session: date) -> list[Mapping[str, Any]]:
    """Stored margin rows of one session: the run files and the keyed partition (keyed_only writes only the latter)."""
    from .daily_bars_store import keyed_dataset_store
    from .market_data_storage import _iter_normalized_rows

    base = Path(root) if root is not None else _margin_store_root()
    part = base / "normalized" / MARGIN_DATASET / f"date={session.isoformat()}"
    rows: list[Mapping[str, Any]] = []
    for path in sorted(part.glob("*.jsonl*")) if part.is_dir() else ():
        rows.extend(_iter_normalized_rows(path))
    keyed = keyed_dataset_store(base, MARGIN_DATASET)
    return rows + (keyed.records(session.isoformat()) if keyed is not None else [])


def _has_margin_store(root: str | Path | None) -> bool:
    from .daily_bars_store import keyed_dataset_store

    base = Path(root) if root is not None else _margin_store_root()
    keyed = keyed_dataset_store(base, MARGIN_DATASET)
    return (base / "normalized" / MARGIN_DATASET).is_dir() or bool(keyed is not None and keyed.partitions())


def dateless_acquisition_error(connector_id: str, acquired: Sequence[Any], day: date,
                               is_session_day: Callable[[date], bool] | None = governed_chip_session_day) -> str | None:
    """Why the acquisition times of a row without a provider date do not prove it belongs to session ``day``."""
    stated = [str(value).strip() for value in acquired if str(value or "").strip()]
    if not stated:
        return f"date {day.isoformat()!r} is missing acquisition time"
    for text in stated:
        try:
            at = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if at.utcoffset() is None:
                raise ValueError("naive")
            rebuilding = is_dateless_chip_rebuild_window(connector_id, at, is_session_day=is_session_day)
            published = None if rebuilding else latest_published_chip_session(
                connector_id, at, is_session_day=is_session_day)
        except ValueError:
            published = None
        if published != day:
            return f"date {day.isoformat()!r} mismatches acquisition time {text!r}"
    return None


def stored_margin_session_lookup(root: str | Path | None = None) -> Callable[[str, date], dict[str, dict[str, Any]] | None]:
    """Bounded read of one connector's stored margin rows for one session.

    Reads only ``normalized/tw_margin_short_balance/date=<session>/`` (the session-keyed partition written since
    PR 7655) and keeps the rows of ``connector_id`` whose recorded session equals that session. Returns
    ``{symbol: {margin_balance, short_balance}}``; ``None`` when the partition holds only rows stored before PR 7655
    (fetch-date partitions, date '') so the first load can be accepted explicitly; raises ``ChipSessionUndecidable``
    when the partition does not exist although the dataset has stored rows (a gap), which fails closed.
    """

    def lookup(connector_id: str, session: date) -> dict[str, dict[str, Any]] | None:
        rows = _stored_margin_rows(root, session)
        if not rows and not _has_margin_store(root):
            return None  # nothing was ever stored for the dataset: the governed first load of a fresh store
        if not rows:
            raise ChipSessionUndecidable(
                f"{connector_id}: previous session {session.isoformat()} has no stored margin partition (gap); "
                "refusing to accept it as a first load"
            )
        out: dict[str, dict[str, Any]] = {}
        unproven: set[str] = set()
        saw_connector = False
        chained: dict[str, tuple[Mapping[str, Any], Mapping[str, Any]]] = {}
        for row in rows:
            if row.get("connector_id") != connector_id:
                continue
            saw_connector = True
            meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
            nrow = meta.get("normalized_row") if isinstance(meta.get("normalized_row"), Mapping) else {}
            chains = [x["session_chain"] for x in (meta, nrow) if x.get("session_chain") is not None]
            dated = _stored_row_is_of_session(connector_id, row, meta, nrow, session)
            if not dated and not chains:
                continue  # stored before sessions were stamped: neither a date nor a chain
            symbol = _anchor_symbol(connector_id, meta, nrow, session)
            # The next batch is dated only by a row the readback would prove. A wrong chain refutes the row even
            # when a raw date is present, and a chained row without a stamped date is not the legacy format.
            day = session.isoformat()
            if (not dated or _margin_row_date_error(connector_id, nrow, meta, day)
                    or any(margin_session_chain_error(c, connector_id, day) for c in chains)):
                unproven.add(symbol)
                continue
            if chains:
                chained[symbol] = (chains[0], nrow)
            out[symbol] = {key: nrow.get(key) for key in ("margin_balance", "short_balance")}
            out[symbol].update(
                {key: nrow[key] for key in ("margin_previous_balance", "short_previous_balance") if key in nrow}
            )
        _refuse_impossible_chain_claims(connector_id, session, chained)
        if unproven - set(out):
            raise ChipSessionUndecidable(
                f"{connector_id}: previous session {session.isoformat()} holds {len(unproven - set(out))} row(s) "
                "with invalid session_chain evidence or no provider date"
            )
        if out:
            return out
        if saw_connector:
            return None  # only pre-7655 rows (date '') under a fetch-date partition: governed first load
        raise ChipSessionUndecidable(
            f"{connector_id}: previous session {session.isoformat()} has no stored rows for this connector (gap)"
        )

    return lookup


def stored_margin_earlier_sessions_lookup(
    root: str | Path | None = None,
) -> Callable[..., tuple[tuple[date, dict[str, dict[str, Any]]], ...]]:
    """All stored sessions of one connector within ``max_sessions`` backwards from ``start``, newest first."""
    def lookup(connector_id: str, start: date, *, is_session_day: Callable[[date], bool] | None = None,
               max_sessions: int = MARGIN_CHAIN_GAP_LOOKBACK_SESSIONS):
        session = start
        found: list[tuple[date, dict[str, dict[str, Any]]]] = []
        for index in range(max_sessions):
            if index:
                session = previous_chip_session(session, is_session_day=is_session_day)
            out: dict[str, dict[str, Any]] = {}
            chained: dict[str, tuple[Mapping[str, Any], Mapping[str, Any]]] = {}
            for row in _stored_margin_rows(root, session):
                if row.get("connector_id") != connector_id:
                    continue
                meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
                nrow = meta.get("normalized_row") if isinstance(meta.get("normalized_row"), Mapping) else {}
                if not _stored_row_is_of_session(connector_id, row, meta, nrow, session):
                    continue
                symbol = _anchor_symbol(connector_id, meta, nrow, session)
                chain = meta.get("session_chain") or nrow.get("session_chain")
                # A wrong chain proves nothing here either way; a well-formed one must be possible for its batch.
                if chain is not None and not margin_session_chain_error(chain, connector_id, session.isoformat()):
                    chained[symbol] = (chain, nrow)
                entry: dict[str, Any] = {
                    "margin_balance": nrow.get("margin_balance"),
                    "short_balance": nrow.get("short_balance"),
                }
                if "margin_previous_balance" in nrow or "short_previous_balance" in nrow:
                    entry["margin_previous_balance"] = nrow.get("margin_previous_balance")
                    entry["short_previous_balance"] = nrow.get("short_previous_balance")
                out[symbol] = entry
            _refuse_impossible_chain_claims(connector_id, session, chained)
            if out:
                found.append((session, out))
        return tuple(found)

    return lookup


def margin_chain_wiring(connector_id: str, *, root: str | Path | None = None) -> dict[str, Any]:
    """Adapter kwargs that wire the chain check for a margin connector; empty for every other connector."""
    if connector_id not in margin_chain_connector_ids():
        return {}
    lookup = stored_margin_session_lookup(root)
    lookup.earlier_sessions_lookup = stored_margin_earlier_sessions_lookup(root)  # type: ignore[attr-defined]
    return {"previous_session_lookup": lookup, "accept_first_load": True}


def _numeric_balance(value: Any) -> int | float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    return None


def _compare_balance_pair(
    row: Mapping[str, Any],
    prev: Mapping[str, Any],
    margin_key: str,
    short_key: str,
    *,
    strict_one_sided: bool,
) -> bool | None:
    rm = _numeric_balance(row.get(margin_key))
    pm = _numeric_balance(prev.get("margin_balance"))
    rs = _numeric_balance(row.get(short_key))
    ps = _numeric_balance(prev.get("short_balance"))
    m_both = rm is not None and pm is not None
    s_both = rs is not None and ps is not None
    if not m_both and not s_both:
        return None
    if strict_one_sided and ((rm is None) != (pm is None) or (rs is None) != (ps is None)):
        return False
    return (not m_both or rm == pm) and (not s_both or rs == ps)


# Listed symbols barely change between sessions, so a batch that shares few symbols with its anchor proves nothing.
MARGIN_CHAIN_MIN_OVERLAP_RATIO = 0.50


def _refuse_thin_overlap(label: str, rows: Sequence[Mapping[str, Any]], stored: Mapping[str, Any]) -> int:
    """Refuse a batch sharing too few symbols with ``stored``; return the outside rows carrying no previous balance."""
    symbols = [str(row.get("symbol") or "").strip().upper() for row in rows]
    shared = sum(1 for symbol in symbols if symbol in stored)
    keys = ("margin_previous_balance", "short_previous_balance")
    unnumbered = sum(1 for symbol, row in zip(symbols, rows)
                     if symbol not in stored and all(_numeric_balance(row.get(key)) is None for key in keys))
    # Rows outside the anchor that state a previous balance cannot be checked at all: an anchor holding only a few
    # of the batch's symbols must not date the rest.
    numbered_outside = len(rows) - shared - unnumbered
    if 0 < shared and (shared < MARGIN_CHAIN_MIN_OVERLAP_RATIO * min(len(rows), len(stored))
                       or shared < MARGIN_CHAIN_MIN_OVERLAP_RATIO * (shared + numbered_outside)):
        raise ChipSessionUndecidable(
            f"{label} shares only {shared} of {len(rows)} payload / {len(stored)} stored symbols; refusing to store"
        )
    return unnumbered


def verify_margin_session_chain(
    connector_id: str,
    inferred_session: date,
    rows: Sequence[Mapping[str, Any]],
    stored_previous: Mapping[str, Mapping[str, Any]] | None,
    *,
    accept_first_load: bool = False,
    earlier_sessions: Sequence[tuple[date, Mapping[str, Mapping[str, Any]]]] = (),
) -> dict[str, Any]:
    """Verify an inferred margin session with the provider's own balance chain.

    For every symbol in both the payload and the stored session before ``inferred_session``, the payload's
    ``margin_previous_balance`` / ``short_previous_balance`` (前日餘額) must equal that stored session's
    ``margin_balance`` / ``short_balance``. A mismatch (early publication stores the next session under the
    previous key, late publication repeats the previous session) or a missing previous session fails closed with
    ``ChipSessionUndecidable`` naming the profile and the matched/mismatched counts. A first-ever load (no stored
    previous session) is accepted only with ``accept_first_load`` and is then recorded in the returned evidence.
    """
    if not stored_previous:
        if accept_first_load:
            refuse_unbalanced_margin_batch(connector_id, inferred_session, rows, first_load=True)
            return {"connector_id": connector_id, "session": inferred_session.isoformat(), "status": "first_load_accepted",
                    "matched_count": 0, "mismatched_count": 0, "first_load_accepted": True}
        raise ChipSessionUndecidable(
            f"{connector_id}: previous session of {inferred_session.isoformat()} is not stored; cannot verify the "
            "inferred session (matched 0, mismatched 0); first load needs an explicit accept_first_load flag"
        )
    matched = mismatched = 0
    uncomparable = _refuse_thin_overlap(
        f"{connector_id}: inferred session {inferred_session.isoformat()}", rows, stored_previous
    )
    blank_pairs = one_sided = 0
    mismatched_symbols: list[str] = []
    for row in rows:
        symbol = str(row.get("symbol") or "").strip().upper()
        prev = stored_previous.get(symbol)
        if prev is None:
            continue
        verdict = _compare_balance_pair(
            row, prev, "margin_previous_balance", "short_previous_balance", strict_one_sided=True
        )
        if verdict is None:
            values = (row.get("margin_previous_balance"), row.get("short_previous_balance"),
                      prev.get("margin_balance"), prev.get("short_balance"))
            if connector_id != "tw-official-twse-margin-balances" or any(
                v is not None and _numeric_balance(v) is None for v in values
            ):
                uncomparable += 1
                continue
            if all(v is None for v in values):
                blank_pairs += 1
                continue
            # No common numeric field, but at least one side has a balance: a mismatch.
            one_sided += 1
        if verdict:
            matched += 1
        else:
            mismatched += 1
            if len(mismatched_symbols) < MARGIN_CHAIN_MAX_MISMATCH_SYMBOLS:
                mismatched_symbols.append(symbol)
    total = matched + mismatched + uncomparable
    # Even a perfect match on a handful of numbers cannot rescue a depleted stored anchor.
    sparse_anchor = len(stored_previous) - blank_pairs < MARGIN_CHAIN_MIN_MATCH_RATIO * len(stored_previous)
    if sparse_anchor or not matched or matched < MARGIN_CHAIN_MIN_MATCH_RATIO * total:
        missing = uncomparable + blank_pairs
        uncomparable_note = f", uncomparable {missing}" if missing else ""
        if one_sided:
            uncomparable_note += f", mismatches include uncomparable {one_sided} one-sided pairs"
        raise ChipSessionUndecidable(
            f"{connector_id}: inferred session {inferred_session.isoformat()} fails the provider balance chain "
            f"(matched {matched}, mismatched {mismatched}{uncomparable_note}; need at least {MARGIN_CHAIN_MIN_MATCH_RATIO:.0%}); "
            "refusing to store"
        )
    for anchor in (stored_previous, *(stored for _, stored in earlier_sessions)):
        _refuse_replayed_batch(connector_id, inferred_session, rows, anchor)
    chain = {"connector_id": connector_id, "session": inferred_session.isoformat(), "status": "chain_verified",
             "matched_count": matched, "mismatched_count": mismatched, "first_load_accepted": False,
             "mismatched_symbols": mismatched_symbols}
    if connector_id == "tw-official-twse-margin-balances":
        chain["uncomparable_count"] = uncomparable
    return chain


def refuse_unbalanced_margin_batch(
    connector_id: str, inferred_session: date, rows: Sequence[Mapping[str, Any]], *, first_load: bool = False
) -> None:
    """Refuse an undated batch without current balances: the next session's chain could not be checked against it."""
    numbered = sum(
        1 for row in rows
        if any(_numeric_balance(row.get(key)) is not None for key in ("margin_balance", "short_balance"))
    )
    if not numbered or numbered < MARGIN_CHAIN_MIN_MATCH_RATIO * len(rows):
        raise ChipSessionUndecidable(
            f"{connector_id}: {'first load of ' if first_load else ''}{inferred_session.isoformat()} has balances on "
            f"only {numbered} of {len(rows)} rows; refusing to store an undated batch"
        )


def _refuse_replayed_batch(
    connector_id: str,
    inferred_session: date,
    rows: Sequence[Mapping[str, Any]],
    stored: Mapping[str, Mapping[str, Any]],
) -> None:
    """Refuse a batch whose own and previous balances both repeat the stored session."""
    keys = ("margin_balance", "short_balance", "margin_previous_balance", "short_previous_balance")
    compared = repeated = 0
    for row in rows:
        prev = stored.get(str(row.get("symbol") or "").strip().upper())
        if prev is None or all(_numeric_balance(prev.get(k)) is None for k in keys[2:]):
            continue
        compared += 1
        repeated += all(_numeric_balance(row.get(k)) == _numeric_balance(prev.get(k)) for k in keys)
    if compared and repeated >= MARGIN_CHAIN_MIN_MATCH_RATIO * compared:
        raise ChipSessionUndecidable(
            f"{connector_id}: inferred session {inferred_session.isoformat()} replays the stored previous batch "
            f"({repeated} of {compared} symbols identical); refusing to store"
        )
