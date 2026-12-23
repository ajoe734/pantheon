"""TPEx daily three-institution page: parsing and the per-date all-market spider.

``OFFICIAL_ROWS`` and ``OFFICIAL_FIELDS`` are copied verbatim from the official page read on
2026-12-22 (see SOURCE_URL). The page had 882 rows; the sample keeps seven and sets
``totalCount`` to match. ``EMPTY_PAGE`` is the complete official answer for Sunday 2026-12-20.
Tests that alter these payloads say so; altered values are not official data.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from collector_stack import cli as cli_mod
from collector_stack import runner as runner_mod
from collector_stack.backfill import run_backfill, trading_dates
from collector_stack.bundle import verify_bundle_directory
from collector_stack.config import (
    DEFAULT_POLICY_PATH,
    CollectorConfigError,
    load_collector_config,
    validate_collector_config,
)
from collector_stack.fetchers import FetchResponse, FixtureTransport, ScraplingHttpFetcher
from collector_stack.real_parsers import TpexInstitutionalParseError
from collector_stack.runner import CLOSE_CAPTURE_SOURCES, CollectorRunner, SourceDisabledError
from collector_stack.spiders import TpexInstitutionalDailySpider, parse_tpex_institutional_payload

BASE = "https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade"
SOURCE_URL = f"{BASE}?type=Daily&sect=EW&date=2026/12/18&response=json"
DAY = "2026-12-18"
SOURCE = TpexInstitutionalDailySpider.source_id
FETCHED = "2026-12-22T19:40:00Z"

OFFICIAL_FIELDS = ["代號", "名稱"] + ["買進股數", "賣出股數", "買賣超股數"] * 7 + ["三大法人買賣超股數合計"]
OFFICIAL_ROWS = [
    ["006201", "元大富櫃50", "78,000", "105,000", "-27,000", "0", "0", "0", "78,000", "105,000", "-27,000", "200,000", "0", "200,000", "0", "0", "0", "197,963", "384,529", "-186,566", "197,963", "384,529", "-186,566", "-13,566"],
    ["00679B", "元大美債20年", "2,671,050", "1,093,000", "1,578,050", "0", "0", "0", "2,671,050", "1,093,000", "1,578,050", "0", "0", "0", "180,000", "0", "180,000", "2,520,000", "4,418,801", "-1,898,801", "2,700,000", "4,418,801", "-1,718,801", "-140,751"],
    ["1815", "富喬", "15,630,262", "18,239,628", "-2,609,366", "0", "0", "0", "15,630,262", "18,239,628", "-2,609,366", "61,000", "1,072,000", "-1,011,000", "128,000", "22,000", "106,000", "560,610", "721,010", "-160,400", "688,610", "743,010", "-54,400", "-3,674,766"],
    ["3081", "聯亞", "2,083,819", "2,876,902", "-793,083", "0", "0", "0", "2,083,819", "2,876,902", "-793,083", "16,000", "59,000", "-43,000", "64,200", "48,075", "16,125", "2,030", "0", "2,030", "66,230", "48,075", "18,155", "-817,928"],
    ["3105", "穩懋", "24,853,548", "17,273,877", "7,579,671", "0", "0", "0", "24,853,548", "17,273,877", "7,579,671", "1,252,000", "0", "1,252,000", "1,113,770", "769,647", "344,123", "489,995", "224,296", "265,699", "1,603,765", "993,943", "609,822", "9,441,493"],
    ["8937", "合騏*", "9,000", "56,000", "-47,000", "0", "0", "0", "9,000", "56,000", "-47,000", "0", "0", "0", "0", "0", "0", "0", "0", "0", "0", "0", "0", "-47,000"],
    ["8942", "森鉅", "134,248", "176,125", "-41,877", "0", "0", "0", "134,248", "176,125", "-41,877", "0", "0", "0", "0", "0", "0", "0", "449", "-449", "0", "449", "-449", "-42,326"],
]
# symbol: (foreign, investment trust, dealer, total), read off the official page by column group
EXPECTED = {
    "006201": (-27000, 200000, -186566, -13566),
    "00679B": (1578050, 0, -1718801, -140751),
    "1815": (-2609366, -1011000, -54400, -3674766),
    "3081": (-793083, -43000, 18155, -817928),
    "3105": (7579671, 1252000, 609822, 9441493),
    "8937": (-47000, 0, 0, -47000),
    "8942": (-41877, 0, -449, -42326),
}
NET_KEYS = ("foreign_net_shares", "investment_trust_net_shares", "dealer_net_shares", "total_institutional_net_shares")


def _page(rows, *, date, roc_date, subtitle):
    return {
        "columnNum": 25,
        "tables": [
            {"title": "三大法人買賣明細資訊", "date": roc_date, "fields": list(OFFICIAL_FIELDS), "data": copy.deepcopy(rows),
             "notes": [], "totalCount": len(rows), "summary": [], "columnNum": 25, "subtitle": subtitle},
            {},
        ],
        "template": "/template/insti/dailyTrade",
        "date": date,
        "stat": "ok",
    }


@pytest.fixture()
def page():
    return _page(OFFICIAL_ROWS, date="20261218", roc_date="115/12/18",
                 subtitle="115年12月18日 三大法人日交易資訊(含普通股、鉅額、零股、綜合帳戶之投信買賣成交量)依股票代碼排序")


EMPTY_PAGE = _page([], date="20261220", roc_date="115/12/20", subtitle="")


def _transport(pages):
    transport = FixtureTransport()
    for day, payload in pages.items():
        url = TpexInstitutionalDailySpider.build_date_url(day)
        body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
        transport.register(url, FetchResponse(requested_url=url, final_url=url, http_status=200, body=body, headers={}))
    return transport


def _spider(pages):
    policy = load_collector_config(DEFAULT_POLICY_PATH, env={}).get_source(SOURCE)
    transport = _transport(pages)
    sleeps = []
    return TpexInstitutionalDailySpider(policy, transport=transport, sleep_fn=sleeps.append), transport, sleeps


# --- parser ---------------------------------------------------------------------------------

def test_every_symbol_is_kept_with_each_investor_column(page):
    rows = parse_tpex_institutional_payload(page, DAY)
    assert {r["symbol"]: tuple(r[k] for k in NET_KEYS) for r in rows} == EXPECTED
    assert {r["foreign_dealer_net_shares"] for r in rows} == {0}
    assert [r["symbol"] for r in rows] == [r[0] for r in OFFICIAL_ROWS]
    assert {(r["dataset"], r["exchange"], r["trade_date"]) for r in rows} == {("tw_institutional_flow", "TPEX", DAY)}
    assert rows[5]["security_name"] == "合騏*"


def test_foreign_net_excludes_foreign_dealer_shares_which_are_kept_apart(page):
    # Altered row: every official row read so far has zero foreign-dealer shares. The page's combined
    # foreign group (-45,000 here) is not stored; its two parts are.
    row = page["tables"][0]["data"][5]
    row[5:8] = ["3,000", "1,000", "2,000"]
    row[8:11] = ["12,000", "57,000", "-45,000"]
    got = parse_tpex_institutional_payload(page, DAY)[5]
    assert (got["foreign_net_shares"], got["foreign_dealer_net_shares"]) == (-47000, 2000)
    assert got["total_institutional_net_shares"] == -47000


def _with_foreign_dealer_trades(page):
    """Altered 3105 row, not official data: a foreign dealer buys 3,000 and sells 1,000.

    The page note says these shares are already in the dealer figures, so the dealer (proprietary),
    dealer and three-institution columns move with them.
    """
    page["tables"][0]["data"][4][5:] = [
        "3,000", "1,000", "2,000",
        "24,856,548", "17,274,877", "7,581,671",
        "1,252,000", "0", "1,252,000",
        "1,116,770", "770,647", "346,123",
        "489,995", "224,296", "265,699",
        "1,606,765", "994,943", "611,822",
        "9,443,493",
    ]
    return page


def test_foreign_trust_and_dealer_add_up_to_the_total_with_foreign_dealer_trades(page):
    got = parse_tpex_institutional_payload(_with_foreign_dealer_trades(page), DAY)[4]
    assert tuple(got[k] for k in NET_KEYS) == (7579671, 1252000, 611822, 9443493)
    assert got["foreign_dealer_net_shares"] == 2000
    assert (got["foreign_net_shares"] + got["investment_trust_net_shares"] + got["dealer_net_shares"]
            == got["total_institutional_net_shares"])


def test_official_empty_page_is_an_empty_list():
    assert parse_tpex_institutional_payload(EMPTY_PAGE, "2026-12-20") == []


@pytest.mark.parametrize("where", ["page", "table", "both"])
def test_page_for_another_date_fails(page, where):
    # The site answers an invalid date with the latest day, so a mismatch must never be relabelled.
    if where in ("page", "both"):
        page["date"] = "20261222"
    if where in ("table", "both"):
        page["tables"][0]["date"] = "115/12/22"
    with pytest.raises(TpexInstitutionalParseError, match="date"):
        parse_tpex_institutional_payload(page, DAY)


def test_empty_page_for_another_date_fails():
    with pytest.raises(TpexInstitutionalParseError, match="date"):
        parse_tpex_institutional_payload(EMPTY_PAGE, DAY)


def _drop_field(p): p["tables"][0]["fields"].pop(4)
def _rename_field(p): p["tables"][0]["fields"][4] = "淨買股數"
def _swap_fields(p):
    f = p["tables"][0]["fields"]
    f[2], f[3] = f[3], f[2]
def _short_row(p): p["tables"][0]["data"][2].pop()
def _mapping_row(p): p["tables"][0]["data"][2] = {"代號": "1815"}
def _blank_cell(p): p["tables"][0]["data"][2][13] = ""
def _dash_cell(p): p["tables"][0]["data"][2][13] = "--"
def _text_cell(p): p["tables"][0]["data"][2][13] = "n/a"
def _bad_symbol(p): p["tables"][0]["data"][2][0] = ""
def _duplicate(p): p["tables"][0]["data"][2][0] = "3081"
def _truncated(p): p["tables"][0]["totalCount"] = 882
def _no_count(p): del p["tables"][0]["totalCount"]
def _no_table(p): p["tables"] = [{}, {}]
def _no_tables(p): del p["tables"]
def _two_tables(p): p["tables"][1] = copy.deepcopy(p["tables"][0])
def _no_data_key(p): del p["tables"][0]["data"]
def _bad_stat(p): p["stat"] = "error"
def _no_date(p): del p["date"]
def _no_table_date(p): del p["tables"][0]["date"]
def _groups_moved(p):  # trust columns placed first: same headers, different meaning
    for r in p["tables"][0]["data"]:
        r[2:14] = r[11:14] + r[2:11]
def _empty_but_counted(p): p["tables"][0]["data"] = []


@pytest.mark.parametrize("change", [
    _drop_field, _rename_field, _swap_fields, _short_row, _mapping_row, _blank_cell, _dash_cell, _text_cell,
    _bad_symbol, _duplicate, _truncated, _no_count, _no_table, _no_tables, _two_tables, _no_data_key, _bad_stat,
    _no_date, _no_table_date, _groups_moved, _empty_but_counted,
], ids=lambda f: f.__name__.strip("_"))
def test_changed_format_fails(page, change):
    change(page)
    with pytest.raises(TpexInstitutionalParseError):
        parse_tpex_institutional_payload(page, DAY)


@pytest.mark.parametrize("payload", [None, [], "ok", {}])
def test_non_page_payload_fails(payload):
    with pytest.raises(TpexInstitutionalParseError):
        parse_tpex_institutional_payload(payload, DAY)


# --- spider ---------------------------------------------------------------------------------

def test_one_request_returns_the_whole_market(page):
    spider, transport, _ = _spider({DAY: page})
    assert isinstance(spider.fetcher, ScraplingHttpFetcher)
    items = spider.collect(dates=[DAY], fetched_at=FETCHED)
    assert [c["url"] for c in transport.calls if "/insti/" in c["url"]] == [SOURCE_URL]
    assert [i.item_id for i in items] == [f"tpex-institutional-{DAY}-{r[0]}" for r in OFFICIAL_ROWS]
    for item in items:
        row = item.to_jsonl_dict()
        assert (row["exchange"], row["trade_date"], row["fetched_at"]) == ("TPEX", DAY, FETCHED)
        assert row["dataset"] == "tw_institutional_flow"
        assert tuple(row[k] for k in NET_KEYS) == tuple(row["metrics"][k] for k in NET_KEYS) == EXPECTED[row["symbol"]]
        assert "available_time" not in row
        raw = json.loads(item.raw_bytes)
        assert raw["data"] == [next(r for r in OFFICIAL_ROWS if r[0] == row["symbol"])]
        assert raw["fields"] == OFFICIAL_FIELDS
    assert spider.no_data_confirmed is False and spider.no_data_dates == []


def test_item_carries_foreign_dealer_shares_apart_from_foreign(page):
    spider, _, _ = _spider({DAY: _with_foreign_dealer_trades(page)})
    item = spider.collect(dates=[DAY], fetched_at=FETCHED)[4]
    for key, value in {**dict(zip(NET_KEYS, (7579671, 1252000, 611822, 9443493))), "foreign_dealer_net_shares": 2000}.items():
        assert item.metrics[key] == item.extra_fields[key] == value
    assert "foreign=7579671, trust=1252000, dealer=611822, total=9443493" in item.text


@pytest.mark.parametrize("fetched,published", [
    (FETCHED, "2026-12-18T08:30:00Z"),
    ("2026-12-18T08:00:00Z", "2026-12-18T08:00:00Z"),
])
def test_published_label_is_never_after_the_fetch(page, fetched, published):
    spider, _, _ = _spider({DAY: page})
    assert {i.published_at for i in spider.collect(dates=[DAY], fetched_at=fetched)} == {published}


def test_no_data_page_is_reported_apart_from_data(page):
    spider, _, sleeps = _spider({DAY: page, "2026-12-20": EMPTY_PAGE})
    assert spider.collect(dates=["2026-12-20"], fetched_at=FETCHED) == []
    assert spider.no_data_confirmed is True and spider.no_data_dates == ["2026-12-20"]
    assert len(spider.collect(dates=[DAY, "2026-12-20"], fetched_at=FETCHED)) == len(OFFICIAL_ROWS)
    assert spider.no_data_confirmed is False and spider.no_data_dates == ["2026-12-20"]
    assert sleeps and set(sleeps) == {5.0}


def test_listing_filter_counts_what_it_skips(page):
    spider, _, _ = _spider({DAY: page})
    assert [i.extra_fields["symbol"] for i in spider.collect(dates=[DAY], symbols_filter=["1815"], fetched_at=FETCHED)] == ["1815"]
    assert spider.skipped_not_listed_count == 6
    assert spider.collect(dates=[DAY], symbols_filter=["9999"], fetched_at=FETCHED) == []
    assert spider.no_data_confirmed is False


def test_failure_clears_an_earlier_no_data_result(page):
    page["date"] = "20261222"
    spider, _, _ = _spider({DAY: page, "2026-12-20": EMPTY_PAGE})
    spider.collect(dates=["2026-12-20"], fetched_at=FETCHED)
    with pytest.raises(TpexInstitutionalParseError):
        spider.collect(dates=[DAY], fetched_at=FETCHED)
    assert spider.no_data_confirmed is False


def test_non_json_answer_fails():
    spider, _, _ = _spider({DAY: b"<html>maintenance</html>"})
    with pytest.raises(TpexInstitutionalParseError):
        spider.collect(dates=[DAY], fetched_at=FETCHED)


def test_date_url_and_default_date(page):
    assert TpexInstitutionalDailySpider.build_date_url("20261218") == SOURCE_URL
    spider, transport, _ = _spider({DAY: page})
    assert len(spider.collect(fetched_at="2026-12-18T12:00:00Z")) == len(OFFICIAL_ROWS)
    assert transport.calls[-1]["url"] == SOURCE_URL


def test_all_securities_section_is_also_a_whole_market_page():
    TpexInstitutionalDailySpider.validate_all_stock_url(SOURCE_URL.replace("sect=EW", "sect=AL"))


@pytest.mark.parametrize("url", [
    SOURCE_URL + "&code=1815",
    SOURCE_URL + "&stkNo=1815",
    SOURCE_URL + "&id=1815",
    SOURCE_URL.replace("sect=EW", "sect=24"),
    SOURCE_URL.replace("sect=EW&", ""),
    SOURCE_URL.replace("type=Daily", "type=Monthly"),
    SOURCE_URL.replace("type=Daily&", ""),
    SOURCE_URL.replace("date=2026/12/18&", ""),
    SOURCE_URL.replace("2026/12/18", "bogus"),
    SOURCE_URL + "&date=2026/12/17",
    SOURCE_URL.replace("/insti/dailyTrade", "/afterTrading/dailyQuotes"),
    SOURCE_URL.replace("www.tpex.org.tw", "example.com"),
])
def test_other_urls_are_refused_before_any_request(url):
    spider, transport, _ = _spider({})
    with pytest.raises(CollectorConfigError):
        spider.collect(urls=[url], fetched_at=FETCHED)
    assert transport.calls == []



# --- registered source: the backfill command ------------------------------------------------

def _dated_page(day, rows=OFFICIAL_ROWS):
    """The official sample rows (or none) relabelled with another date; not official data for that date."""
    year, month, dom = day.split("-")
    return _page(rows, date=day.replace("-", ""), roc_date=f"{int(year) - 1911}/{month}/{dom}", subtitle="")


def many_rows(count):
    """The official sample repeated under made-up codes, each row with a foreign dealer buying 3,000 and selling 1,000
    (also counted in the dealer figures, as the page note says). Not official data."""
    rows = []
    for index in range(count):
        row = [cell.replace(",", "") for cell in OFFICIAL_ROWS[index % len(OFFICIAL_ROWS)]]
        row[0] = f"{1000 + index}"
        for buy in (5, 8, 14, 20):
            for column, added in ((buy, 3000), (buy + 1, 1000), (buy + 2, 2000)):
                row[column] = str(int(row[column]) + added)
        row[23] = str(int(row[23]) + 2000)
        rows.append(row)
    return rows


def _enabled_policy():
    """The committed policy with this source switched on, as the README tells the operator to do."""
    raw = json.loads(DEFAULT_POLICY_PATH.read_text(encoding="utf-8"))
    raw["sources"][SOURCE]["enabled"] = True
    return raw


def _runner(root, hasher, transport):
    return CollectorRunner(validate_collector_config(_enabled_policy(), env={}), root_dir=root, hasher=hasher,
                           transport=transport)


def _bundle_rows(root, day):
    [bundle] = (root / "bundles" / SOURCE).glob(f"*/backfill-{day}")
    manifest = verify_bundle_directory(bundle)
    return manifest, [json.loads(line) for line in (bundle / "items.jsonl").read_text(encoding="utf-8").splitlines()]


def test_source_is_off_by_default_and_never_part_of_the_close_capture(tmp_path, test_hasher):
    config = load_collector_config(DEFAULT_POLICY_PATH, env={})
    assert config.get_source(SOURCE).enabled is False
    assert SOURCE not in CLOSE_CAPTURE_SOURCES
    transport = _transport({})
    runner = CollectorRunner(config, root_dir=tmp_path, hasher=test_hasher, transport=transport)
    with pytest.raises(SourceDisabledError):
        run_backfill(runner, SOURCE, [DAY])
    assert transport.calls == [] and not (tmp_path / "state" / "backfill").exists()


def test_backfill_command_writes_one_complete_bundle_per_date_and_resumes(tmp_path, monkeypatch, capsys):
    # 2026-12-15 is answered with the official empty form, as on an unscheduled closure.
    days = ["2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", DAY]
    transport = _transport({d: _dated_page(d, [] if d == "2026-12-15" else OFFICIAL_ROWS) for d in days[:3]})
    policy, salt = tmp_path / "policy.json", tmp_path / "salt"
    policy.write_text(json.dumps(_enabled_policy()), encoding="utf-8")
    salt.write_bytes(b"host-local-test-salt-9f8e7d6c5b4a3210-never-committed")
    monkeypatch.setattr(runner_mod, "LiveScraplingTransport", lambda: transport)
    root = tmp_path / "data"
    command = ["--policy-file", str(policy), "--root-dir", str(root), "--salt-file", str(salt),
               "backfill", "--source", SOURCE, "--start-date", days[0], "--end-date", DAY]

    # The fourth page is missing: the run stops there and says so.
    assert cli_mod.main(command) == 2
    first = json.loads(capsys.readouterr().out)["result"]
    assert (first["fetched"], first["holidays_confirmed"], first["stopped_at"]) == (2, ["2026-12-15"], "2026-12-17")

    for day in days[3:]:
        url = TpexInstitutionalDailySpider.build_date_url(day)
        transport.register(url, json.dumps(_dated_page(day), ensure_ascii=False).encode())
    before = len(transport.calls)
    assert cli_mod.main(command) == 0
    second = json.loads(capsys.readouterr().out)["result"]
    assert (second["skipped_already_done"], second["fetched"], second["complete"]) == (3, 2, True)
    assert [c["url"] for c in transport.calls[before:]] == [
        TpexInstitutionalDailySpider.build_date_url(d) for d in days[3:]]

    for day in (days[0], days[2], DAY):
        manifest, rows = _bundle_rows(root, day)
        assert manifest["status"] == "complete"
        assert [r["symbol"] for r in rows] == [r[0] for r in OFFICIAL_ROWS]
        assert {(r["trade_date"], r["exchange"]) for r in rows} == {(day, "TPEX")}
        assert {r["symbol"]: tuple(r[k] for k in NET_KEYS) for r in rows} == EXPECTED


def test_whole_history_plan_runs_once_through_the_resume_ledger(tmp_path, test_hasher):
    dates = trading_dates("2024-11-11", "2026-11-13")
    transport = _transport({d: _dated_page(d, OFFICIAL_ROWS[:1]) for d in dates})
    runner, sleeps = _runner(tmp_path, test_hasher, transport), []
    first = run_backfill(runner, SOURCE, dates[:200], sleep_fn=sleeps.append)
    rest = run_backfill(runner, SOURCE, dates, sleep_fn=sleeps.append)
    assert first.complete and rest.complete
    assert (len(first.fetched), len(rest.skipped_already_done), len(rest.fetched)) == (200, 200, 290)
    assert [c["url"] for c in transport.calls] == [TpexInstitutionalDailySpider.build_date_url(d) for d in dates]
    assert set(sleeps) == {5.0} and len(sleeps) == 199 + 289


def test_codes_missing_from_the_current_listing_are_kept(tmp_path, test_hasher):
    fixtures = Path(__file__).resolve().parents[3] / "services/source_ingestion/tests/fixtures/security_listing"
    listing = runner_mod.load_security_listing_module()
    transport = _transport({DAY: _dated_page(DAY)})
    for url, name in ((listing.TWSE_LISTED_URL, "twse_isin_strmode2_excerpt.html"),
                      (listing.TPEX_URL, "tpex_isin_strmode4_excerpt.html")):
        transport.register(url, (fixtures / name).read_text(encoding="utf-8").encode("big5hkscs", errors="replace"))
    runner = _runner(tmp_path, test_hasher, transport)
    assert runner.warrants_mode == "listed_only"
    assert runner.refresh_listing_for_day(DAY, sleep_fn=lambda _s: None)["ok"]
    unlisted = {r[0] for r in OFFICIAL_ROWS} - set(runner.listing_symbols(DAY))
    assert unlisted, "the sample needs codes that the listing does not know"

    assert run_backfill(runner, SOURCE, [DAY]).complete
    _, rows = _bundle_rows(tmp_path, DAY)
    assert [r["symbol"] for r in rows] == [r[0] for r in OFFICIAL_ROWS]
    assert unlisted <= {r["symbol"] for r in rows}


def test_one_run_puts_all_dates_under_one_collection_date_with_every_row(tmp_path, test_hasher):
    days = ["2024-11-11", "2024-11-12", "2026-11-13"]
    transport = _transport({d: _dated_page(d, many_rows(882)) for d in days})
    assert run_backfill(_runner(tmp_path, test_hasher, transport), SOURCE, days, sleep_fn=lambda _s: None).complete
    assert len({p.parent.name for p in (tmp_path / "bundles" / SOURCE).glob("*/backfill-*")}) == 1
    for day in days:
        manifest, rows = _bundle_rows(tmp_path, day)
        assert len(manifest["items"]) == len({r["symbol"] for r in rows}) == 882
        assert {r["trade_date"] for r in rows} == {day}
        for row in rows:
            assert row["foreign_dealer_net_shares"] == 2000
            assert (row["foreign_net_shares"] + row["investment_trust_net_shares"] + row["dealer_net_shares"]
                    == row["total_institutional_net_shares"])
