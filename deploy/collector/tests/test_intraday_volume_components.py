"""Offline parsing of the four TWSE non-regular volume reports
(INTRADAY-CLOSE-CAPTURE-ODD-LOT-BASIS-20261225-DEV-2).

Data rows are the 2026-12-22 rows of 2330 and 0050 copied from the public reports; each excerpt's
total row is the sum of the excerpt, not the report's own total.
"""

from __future__ import annotations

import copy
import hashlib
import json

import pytest

from collector_stack import spiders
from collector_stack.config import DEFAULT_POLICY_PATH, CollectorConfigError, load_collector_config
from collector_stack.fetchers import FixtureTransport

DAY = "2026-12-22"
FETCHED = "2026-12-22T10:00:00Z"  # 18:00 Asia/Taipei
SOURCE = "collector-tw-twse-price-history"
CATEGORIES = ("intraday_odd", "afterhours_odd", "afterhours_fixed", "block")

ROWS = {
    "intraday_odd": [
        ["0050", "元大台灣50", "5,535,737", "79,818", "506,098,215", "92.45", "90.55", "92.75", "90.40", "90.50",
         "37,097", "90.55", "15,378"],
        ["2330", "台積電", "1,112,251", "70,892", "2,399,630,835", "2,165.00", "2,145.00", "2,180.00", "2,135.00",
         "2,145.00", "2,935", "2,150.00", "12,661"],
    ],
    "afterhours_odd": [
        ["0050", "元大台灣50", "70,553", "1,150", "6,388,134", "90.55", "90.55", "276,275", "90.60", "262,188"],
        ["2330", "台積電", "21,193", "1,201", "45,564,950", "2,150.00", "2,145.00", "44,262", "2,150.00", "17,252"],
    ],
    "afterhours_fixed": [
        ["0050", "元大台灣50", "194", "105", "17,547,300", "90.45", "2,253", "0"],
        ["2330", "台積電", "27", "22", "57,915,000", "2,145.00", "38", "0"],
    ],
    "block": [
        ["2330", "台積電", "配對交易", price, shares, amount] for price, shares, amount in (
            ("2,218.31", "16,000", "35,492,960"), ("2,198.88", "30,000", "65,966,400"),
            ("2,173.45", "20,000", "43,469,000"), ("2,165.00", "71,000", "153,715,000"),
            ("2,163.00", "20,000", "43,260,000"), ("2,157.58", "11,100", "23,949,138"),
            ("2,157.57", "94,000", "202,811,580"), ("2,157.56", "8,900", "19,202,284"),
            ("2,154.40", "50,000", "107,720,000"), ("2,145.00", "303,000", "649,935,000"),
        )
    ],
}


def report_payload(category: str, rows=None, day: str = DAY) -> dict:
    fields = list(spiders.TWSE_VOLUME_COMPONENT_REPORTS[category][2])
    column = fields.index(spiders.TWSE_VOLUME_COMPONENT_REPORTS[category][3])
    data = copy.deepcopy(ROWS[category] if rows is None else rows)
    total = [""] * len(fields)
    total[:2] = ["總計", ""] if category == "block" else ["\u3000", "合計"]
    total[column] = f"{sum(int(r[column].replace(',', '')) for r in data):,}"
    return {"stat": "OK", "date": day.replace("-", ""), "fields": fields, "data": [*data, total]}


def component_url(category: str, day: str = DAY) -> str:
    return spiders.TWSE_VOLUME_COMPONENT_REPORTS[category][1].format(yyyymmdd=day.replace("-", ""))


def make_spider(payloads: dict):
    policy = load_collector_config(DEFAULT_POLICY_PATH, env={}).get_source(SOURCE)
    transport = FixtureTransport()
    for category, payload in payloads.items():
        transport.register(component_url(category), json.dumps(payload, ensure_ascii=False))
    sleeps: list[float] = []
    spider = spiders.TwseDailyPriceHistorySpider(policy, transport=transport, sleep_fn=sleeps.append)
    return spider, transport, sleeps


def collect(payloads: dict | None = None, **kwargs):
    payloads = payloads or {c: report_payload(c) for c in CATEGORIES}
    spider, _, _ = make_spider(payloads)
    return spider.collect_volume_components(dates=(DAY,), fetched_at=FETCHED, **kwargs)


def _volumes(items) -> dict:
    return {(i.extra_fields["symbol"], i.extra_fields["category"]): (i.extra_fields["volume"], i.extra_fields["unit"])
            for i in items}


def test_four_reports_yield_one_item_per_symbol_category_with_source_proof():
    spider, transport, sleeps = make_spider({c: report_payload(c) for c in CATEGORIES})
    items = spider.collect_volume_components(dates=(DAY,), fetched_at=FETCHED)

    assert [c["url"] for c in transport.calls] == [component_url(c) for c in CATEGORIES]
    assert sleeps == [5.0, 5.0, 5.0]
    assert _volumes(items) == {
        ("2330", "intraday_odd"): (1112251, "shares"), ("0050", "intraday_odd"): (5535737, "shares"),
        ("2330", "afterhours_odd"): (21193, "shares"), ("0050", "afterhours_odd"): (70553, "shares"),
        ("2330", "afterhours_fixed"): (27, "lots"), ("0050", "afterhours_fixed"): (194, "lots"),
        # ten block trades are summed; 0050 has no row in the complete block report
        ("2330", "block"): (624000, "shares"), ("0050", "block"): (0, "shares"),
    }
    for item in items:
        category = item.extra_fields["category"]
        sha = hashlib.sha256(json.dumps(report_payload(category), ensure_ascii=False).encode()).hexdigest()
        assert item.extra_fields["response_sha256"] == sha
        assert item.url == item.extra_fields["api_endpoint"] == component_url(category)
        assert item.extra_fields["dataset"] == spiders.VOLUME_COMPONENT_DATASET
        raw = json.loads(item.raw_bytes)
        assert raw["response_sha256"] == sha and raw["report_total_row"]
    assert len({i.item_id for i in items}) == len(items)


def test_committed_policy_limits_component_requests():
    config = load_collector_config(DEFAULT_POLICY_PATH, env={})
    policy = config.get_source(SOURCE)
    assert policy.enabled and policy.respect_robots and policy.robots_decision == "allowed"
    assert policy.max_connections == 1 and policy.min_interval_seconds == 5.0
    assert config.auto_pause_consecutive_blocks == 2
    # validate_target_url matches prefixes. The query delimiter fixes the exact report path.
    assert policy.base_urls == (
        "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX",
        "https://www.twse.com.tw/rwd/zh/afterTrading/TWTC7U?",
        "https://www.twse.com.tw/rwd/zh/afterTrading/TWT53U?",
        "https://www.twse.com.tw/rwd/zh/afterTrading/BFT41U?",
        "https://www.twse.com.tw/rwd/zh/block/BFIAUU?",
    )


@pytest.mark.parametrize("category", CATEGORIES)
def test_only_exact_report_paths_on_the_allowed_host_can_be_requested(category):
    spider, transport, _ = make_spider({})
    url = component_url(category)
    for other in (url.replace("www.twse.com.tw", "other.example"),
                  url.replace("?", "/extra?"), url.replace("?", "extra?"),
                  "https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY"):
        with pytest.raises(CollectorConfigError, match="outside allowed base_urls"):
            spider.fetcher.fetch(other)
    with pytest.raises(CollectorConfigError, match="MI_INDEX"):
        spider.collect(urls=[url], fetched_at=FETCHED)
    assert transport.calls == []


def test_daily_collect_only_requests_mi_index():
    spider, transport, _ = make_spider({})
    transport.register(spider.build_date_url(DAY), json.dumps({"stat": "OK", "date": "20261222", "tables": []}))
    assert spider.collect(dates=(DAY,), fetched_at=FETCHED) == []
    assert [c["url"] for c in transport.calls] == [spider.build_date_url(DAY)]


def test_symbol_absent_from_a_listing_report_gets_no_item_for_it():
    payloads = {c: report_payload(c) for c in CATEGORIES}
    payloads["afterhours_odd"] = report_payload("afterhours_odd", ROWS["afterhours_odd"][:1])
    volumes = _volumes(collect(payloads))
    assert ("2330", "afterhours_odd") not in volumes
    assert ("2330", "intraday_odd") in volumes and ("2330", "block") in volumes


def test_symbols_filter_limits_output():
    assert {i.extra_fields["symbol"] for i in collect(symbols_filter=["2330"])} == {"2330"}


def test_non_thousand_share_trading_unit_is_never_converted():
    rows = copy.deepcopy(ROWS["afterhours_fixed"])
    rows[1][4] = "5,791,500"  # 27 units of 100 shares at 2,145
    payloads = {c: report_payload(c) for c in CATEGORIES}
    payloads["afterhours_fixed"] = report_payload("afterhours_fixed", rows)
    assert _volumes(collect(payloads))[("2330", "afterhours_fixed")] == (27, "unknown")


@pytest.mark.parametrize("category", CATEGORIES)
@pytest.mark.parametrize("break_payload, message", [
    (lambda p: p.update(stat="很抱歉，沒有符合條件的資料!"), "stat=OK"),
    (lambda p: p.update(date="20261221"), "date does not match"),
    (lambda p: p["fields"].reverse(), "changed fields"),
    (lambda p: p["data"].pop(0), "total row does not equal"),
    (lambda p: p["data"].pop(), "total"),
])
def test_bad_report_returns_nothing(category, break_payload, message):
    payloads = {c: report_payload(c) for c in CATEGORIES}
    break_payload(payloads[category])
    with pytest.raises(spiders.TwseVolumeComponentParseError, match=message):
        collect(payloads)


@pytest.mark.parametrize("category", CATEGORIES[:3])
def test_duplicate_symbol_in_a_listing_report_is_refused(category):
    payloads = {c: report_payload(c) for c in CATEGORIES}
    payloads[category] = report_payload(category, [*ROWS[category], ROWS[category][0]])
    with pytest.raises(spiders.TwseVolumeComponentParseError, match="duplicate symbol"):
        collect(payloads)


def test_oversized_report_is_refused():
    payloads = {c: report_payload(c) for c in CATEGORIES}
    payloads["intraday_odd"]["padding"] = "x" * (8 * 1024 * 1024)
    with pytest.raises(spiders.TwseVolumeComponentParseError, match="bounded"):
        collect(payloads)
