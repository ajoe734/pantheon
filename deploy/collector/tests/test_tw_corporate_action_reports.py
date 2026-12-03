"""Official, unmodified TWSE/TPEx captures; synthetic corruption is labelled."""
import hashlib
import json
from pathlib import Path

import pytest

from collector_stack.config import load_collector_config, validate_collector_config, CollectorConfigError
from collector_stack.fetchers import FixtureTransport, FetchAccessBlockedError
from collector_stack.real_parsers import (
    CorporateActionParseError, parse_corporate_action_report,
    parse_twse_etf_split_announcement, parse_twse_par_announcement_ids,
    parse_twse_par_value_announcement, finalize_corporate_action,
)
from collector_stack.spiders import TwCorporateActionSpider

FIXTURES = Path(__file__).resolve().parents[3] / "services/source_ingestion/tests/fixtures/tw_corporate_action"


@pytest.mark.parametrize("name,venue,report,count", [
    ("twse-etf","TWSE","etf",12), ("twse-par-ref","TWSE","par",7),
    ("twse-reduction-ref","TWSE","reduction",39), ("twse-dividend","TWSE","dividend",14),
    ("tpex-etf-ref","TPEx","etf_split",0), ("tpex-rev-ref","TPEx","etf_reverse",0),
    ("tpex-par-ref","TPEx","par",7), ("tpex-reduction-ref","TPEx","reduction",35),
    ("tpex-dividend","TPEx","dividend",6),
])
def test_recorded_reference_report(name, venue, report, count):
    data = json.loads((FIXTURES / f"{name}.json").read_bytes())
    rows = parse_corporate_action_report(data,venue=venue,report=report)
    assert len(rows) == count
    assert all(r["venue"] == venue and r["symbol"] for r in rows)
    if name == "tpex-par-ref":
        assert rows[0]["halt_start"] == "2024-11-28"
        assert rows[0]["quantity_factor"] == 10
        assert rows[0]["price_factor"] == pytest.approx(.1)
    if name == "twse-par-ref":
        # Historical result table does not publish a share ratio/halt start.
        assert rows[0]["quantity_factor"] is None and not rows[0]["adjustment_eligible"]


def test_fixtures_are_exact_recorded_responses():
    for entry in json.loads((FIXTURES / "provenance.json").read_text()):
        body = (FIXTURES / entry["path"]).read_bytes()
        assert hashlib.sha256(body).hexdigest() == entry["sha256"]
        assert entry["status"] == 200


@pytest.mark.parametrize("symbol,ratio,start,end,reference", [
    ("0050",4,"2025-06-11","2025-06-18",47.16),
    ("00631L",22,"2026-03-25","2026-03-31",20.14),
])
def test_archived_etf_notices_prove_ratios_and_halts(symbol,ratio,start,end,reference):
    rows = parse_corporate_action_report(json.loads((FIXTURES / "twse-etf.json").read_bytes()),venue="TWSE",report="etf")
    row = next(r for r in rows if r["symbol"] == symbol)
    row.update(parse_twse_etf_split_announcement((FIXTURES / f"twse-{symbol}-ann.html").read_text(),symbol))
    finalize_corporate_action(row)
    assert (row["quantity_factor"],row["halt_start"],row["resume_date"],row["reference_price"]) == (ratio,start,end,reference)
    assert row["adjustment_eligible"]
    assert row["price_factor"] == pytest.approx(reference / row["previous_close"])


def test_6669_is_stock_dividend_not_unexplained_crash():
    rows = parse_corporate_action_report(json.loads((FIXTURES / "twse-dividend.json").read_bytes()),venue="TWSE",report="dividend")
    row = next(r for r in rows if r["symbol"] == "6669")
    detail = json.loads((FIXTURES / "twse-6669-detail.json").read_bytes())
    assert detail["data"][0][4] == "1,982.8 股"
    row.update(quantity_factor=2.9828,cash_dividend=0)
    finalize_corporate_action(row)
    assert row["action_type"] == "stock_dividend" and row["reference_price"] == 2614.99
    assert row["price_factor"] == pytest.approx(2614.99/7800)
    assert not any(r["symbol"] in {"2317","3665"} for r in rows)


def test_cash_only_never_adjusts_and_mixed_cash_leg_is_neutralized():
    rows = parse_corporate_action_report(json.loads((FIXTURES / "tpex-dividend.json").read_bytes()),venue="TPEx",report="dividend")
    assert all(r["price_factor"] == r["quantity_factor"] == 1 and not r["adjustment_eligible"] for r in rows if r["action_type"] == "cash_dividend")
    # Synthetic combined event: 100 prior close, 2 cash, 10% stock dividend.
    mixed = dict(action_type="stock_dividend",previous_close=100,reference_price=98/1.1,cash_dividend=2,quantity_factor=1.1)
    finalize_corporate_action(mixed)
    assert mixed["price_factor"] == pytest.approx(1/1.1)


def test_recorded_ordinary_full_day_halts_are_not_capital_events():
    suspension = json.loads((Path(__file__).parent / "fixtures/tw_suspension_holidays/twse_twtawu_2024_2026.json").read_bytes())
    assert any(str(r[1]).strip() == "2317" and r[3] == "114/07/30" for r in suspension["data"])
    assert any(str(r[1]).strip() == "3665" and r[3] == "115/06/10" for r in suspension["data"])
    actions = []
    for name,report in (("twse-dividend-full","dividend"),("twse-par-ref","par"),
                        ("twse-reduction-ref","reduction"),("twse-etf","etf")):
        actions.extend(parse_corporate_action_report(json.loads((FIXTURES/f"{name}.json").read_bytes()),venue="TWSE",report=report))
    assert not any((r["symbol"],r["effective_date"]) in {("2317","2025-07-30"),("3665","2026-06-10")}
                   and r["action_type"] != "cash_dividend" for r in actions)


def test_changed_or_truncated_tables_fail_closed():
    data = json.loads((FIXTURES / "tpex-par-ref.json").read_bytes())
    data["tables"][0]["totalCount"] += 1
    with pytest.raises(CorporateActionParseError,match="truncated"):
        parse_corporate_action_report(data,venue="TPEx",report="par")
    data = json.loads((FIXTURES / "twse-etf.json").read_bytes())
    data["fields"][4] = "changed-price-column"
    with pytest.raises(CorporateActionParseError,match="column"):
        parse_corporate_action_report(data,venue="TWSE",report="etf")


def test_source_disabled_and_venue_policy_enforced():
    config = load_collector_config(env={})
    source = config.get_source(TwCorporateActionSpider.source_id)
    assert not source.enabled and source.max_connections == 1 and source.min_interval_seconds >= 5
    with pytest.raises(CollectorConfigError):
        source.validate_target_url("https://example.com/prices")
    raw = json.loads((Path(__file__).parents[1]/"fetch-policy.json").read_text())
    raw["sources"][source.source_id]["min_interval_seconds"] = 4.9
    with pytest.raises(CollectorConfigError,match="5.0"):
        validate_collector_config(raw,env={})


def test_first_refusal_stops_without_requesting_another_page():
    policy = load_collector_config(env={}).get_source(TwCorporateActionSpider.source_id)
    transport = FixtureTransport()
    first = TwCorporateActionSpider.report_url("TWSE",TwCorporateActionSpider.REPORTS[0][2],"2024-11-11","2026-12-02")
    transport.register(first,b"refused",http_status=403)
    spider = TwCorporateActionSpider(policy,transport=transport,sleep_fn=lambda _: None)
    with pytest.raises(FetchAccessBlockedError):
        spider.collect(start_date="2024-11-11",end_date="2026-12-02",fetched_at="2026-12-02T12:00:00Z")
    assert len(transport.calls) == 1


def test_backfill_rejects_unbounded_or_future_windows():
    from collector_stack.backfill import run_corporate_action_backfill
    from datetime import datetime, timezone

    class NoRequests:
        def run_source(self,*args,**kwargs):
            raise AssertionError("invalid range must not fetch")

    for first,last in (("2024-11-10","2026-12-02"),("2026-12-02","2026-12-01"),("2024-11-11","2028-01-01")):
        with pytest.raises(ValueError):
            run_corporate_action_backfill(NoRequests(),start_date=first,end_date=last,now=datetime(2026,12,2,12,tzinfo=timezone.utc))


TWSE_PAR_B1_CASES = [
    ("8476", "BF9D9A298D1D11EFAC832D9568472C08", 10.0, 5.0, 2.0, "2024-10-31", "2024-11-08", "2024-11-11", 58.80, 29.40),
    ("4763", "2D588C48527B11F0AC832D9568472C08", 10.0, 1.0, 10.0, "2025-06-19", "2025-06-27", "2025-06-30", 885.00, 88.50),
    ("6919", "C0BD2493555611F0AC832D9568472C08", 5.0, 0.5, 10.0, "2025-07-14", "2025-07-20", "2025-07-21", 1215.00, 121.50),
    ("2327", "802A52346DF311F0AC832D9568472C08", 10.0, 2.5, 4.0, "2025-08-14", "2025-08-22", "2025-08-25", 546.00, 136.50),
    ("8422", "A77058ADAE5711F0AC832D9568472C08", 10.0, 1.0, 10.0, "2025-11-06", "2025-11-14", "2025-11-17", 250.00, 25.00),
    ("7780", "0CD98E55E0AD11F0AC832D9568472C08", 10.0, 1.0, 10.0, "2026-01-09", "2026-01-17", "2026-01-19", 185.00, 18.50),
    ("6949", "A14AFFB3A5B611F19A80005056BE3760", 10.0, 0.5, 20.0, "2026-08-27", "2026-09-04", "2026-09-07", 1490.00, 74.50),
]


@pytest.mark.parametrize("symbol,detail_id,old_par,new_par,qty,halt_start,halt_end,resume,prev_close,ref_price", TWSE_PAR_B1_CASES)
def test_twse_par_value_official_announcements_resolve_all_seven_rows(
    symbol, detail_id, old_par, new_par, qty, halt_start, halt_end, resume, prev_close, ref_price
):
    ann = json.loads((FIXTURES / f"twse-announcement-{symbol}.json").read_bytes())
    candidates = parse_twse_par_announcement_ids(ann, symbol)
    assert candidates and candidates[0]["id"] == detail_id
    if symbol == "6949":
        # Unrelated transfer-agent notice must not be returned as a par-value candidate.
        assert all(c["id"] != "96D4C1118FAD11F19A80005056BE3760" for c in candidates)

    notice = json.loads((FIXTURES / f"twse-notice-{symbol}.json").read_bytes())
    parsed = parse_twse_par_value_announcement(notice, symbol)
    assert parsed["old_par_value"] == pytest.approx(old_par)
    assert parsed["new_par_value"] == pytest.approx(new_par)
    assert parsed["quantity_factor"] == pytest.approx(qty)
    assert (parsed["halt_start"], parsed["halt_end_inclusive"], parsed["resume_date"]) == (halt_start, halt_end, resume)
    assert parsed["official_notice_no"] and parsed["official_notice_date"]

    rows = parse_corporate_action_report(json.loads((FIXTURES / "twse-par-ref.json").read_bytes()), venue="TWSE", report="par")
    row = next(r for r in rows if r["symbol"] == symbol and r["effective_date"] == resume)
    row.update(parsed)
    finalize_corporate_action(row)
    assert (row["previous_close"], row["reference_price"]) == (pytest.approx(prev_close), pytest.approx(ref_price))
    assert row["price_factor"] == pytest.approx(ref_price / prev_close)
    assert row["quantity_factor"] == pytest.approx(qty)
    assert row["adjustment_eligible"] is True


def test_twse_par_announcement_never_substitutes_register_closure_or_bad_clauses():
    # Synthetic mutation: remove market suspension clause while keeping shareholder-register closure.
    raw = json.loads((FIXTURES / "twse-notice-8476.json").read_bytes())
    no_market_stop = json.loads(json.dumps(raw))
    no_market_stop["data"][0][5] = no_market_stop["data"][0][5].replace(
        "三、停止股票市場買賣日期：民國113年10月31日起至113年11月8日止。\n", ""
    )
    assert "停止股東名簿記載變更起迄日期" in no_market_stop["data"][0][5]
    with pytest.raises(CorporateActionParseError, match="market trading suspension"):
        parse_twse_par_value_announcement(no_market_stop, "8476")

    # Wrong symbol must fail closed.
    with pytest.raises(CorporateActionParseError, match="does not match symbol"):
        parse_twse_par_value_announcement(raw, "2330")

    # Conflicting face values must fail closed.
    conflicting = json.loads(json.dumps(raw))
    conflicting["data"][0][5] = conflicting["data"][0][5].replace("變更為新臺幣5元", "變更為新臺幣2元", 1)
    with pytest.raises(CorporateActionParseError, match="conflicting face values"):
        parse_twse_par_value_announcement(conflicting, "8476")

    # Truncated announcement search must fail closed.
    ann = json.loads((FIXTURES / "twse-announcement-4763.json").read_bytes())
    ann["total"] = 99
    with pytest.raises(CorporateActionParseError, match="truncated"):
        parse_twse_par_announcement_ids(ann, "4763")


def test_twse_par_spider_collects_all_seven_historical_rows_with_authoritative_provenance(monkeypatch):
    config = load_collector_config(env={})
    policy = config.get_source(TwCorporateActionSpider.source_id)
    # Policy admits the two bounded official announcement routes and rejects sibling paths.
    policy.validate_target_url(TwCorporateActionSpider.par_announcement_search_url("8476", "2024-11-11"))
    policy.validate_target_url(TwCorporateActionSpider.par_announcement_detail_url("BF9D9A298D1D11EFAC832D9568472C08"))
    with pytest.raises(CollectorConfigError):
        policy.validate_target_url("https://www.twse.com.tw/rwd/zh/announcement/announcement_other?id=1")

    par_report = next(r for r in TwCorporateActionSpider.REPORTS if r[:2] == ("TWSE", "par"))
    monkeypatch.setattr(TwCorporateActionSpider, "REPORTS", (par_report,))
    transport = FixtureTransport()
    par_bytes = (FIXTURES / "twse-par-ref.json").read_bytes()
    par_url = TwCorporateActionSpider.report_url("TWSE", par_report[2], "2024-11-11", "2026-12-02")
    transport.register(par_url, par_bytes)
    # Empty previews force all 7 rows (including 6949) through official TWSE公文公告 archive resolution.
    empty_twtc9u = json.dumps({"stat": "OK", "fields": ["停止買賣日期", "恢復買賣日期", "ETF代號", "分割(反分割)比率"], "data": []}).encode()
    empty_twtb7u = json.dumps({"stat": "OK", "fields": ["停止買賣日期", "股票代號", "名稱", "恢復買賣日期", "變更股票面額換股率"], "data": []}).encode()
    transport.register("https://www.twse.com.tw/rwd/zh/split/TWTC9U?response=json", empty_twtc9u)
    transport.register("https://www.twse.com.tw/rwd/zh/change/TWTB7U?response=json", empty_twtb7u)

    expected_shas = {"twse-par-ref": hashlib.sha256(par_bytes).hexdigest()}
    for symbol, detail_id, *_rest in TWSE_PAR_B1_CASES:
        resume = _rest[5]
        ann_bytes = (FIXTURES / f"twse-announcement-{symbol}.json").read_bytes()
        notice_bytes = (FIXTURES / f"twse-notice-{symbol}.json").read_bytes()
        expected_shas[f"ann-{symbol}"] = hashlib.sha256(ann_bytes).hexdigest()
        expected_shas[f"notice-{symbol}"] = hashlib.sha256(notice_bytes).hexdigest()
        transport.register(TwCorporateActionSpider.par_announcement_search_url(symbol, resume), ann_bytes)
        transport.register(TwCorporateActionSpider.par_announcement_detail_url(detail_id), notice_bytes)

    spider = TwCorporateActionSpider(policy, transport=transport, sleep_fn=lambda _: None)
    items = spider.collect(start_date="2024-11-11", end_date="2026-12-02", fetched_at="2026-12-03T00:45:00Z")
    actions = {i.extra_fields["symbol"]: i.extra_fields for i in items if i.extra_fields["dataset"] == "tw_corporate_action"}
    captures = [i for i in items if i.extra_fields["dataset"] == "tw_corporate_action_capture"]
    assert len(actions) == 7
    assert len(captures) == 17  # 1 TWTB8U + 2 previews + 7 searches + 7 notices

    for symbol, detail_id, old_par, new_par, qty, halt_start, halt_end, resume, prev_close, ref_price in TWSE_PAR_B1_CASES:
        row = actions[symbol]
        assert row["action_id"] == f"TWSE:{symbol}:par_value_change:{resume}"
        assert row["old_par_value"] == pytest.approx(old_par)
        assert row["new_par_value"] == pytest.approx(new_par)
        assert row["quantity_factor"] == pytest.approx(qty)
        assert row["previous_close"] == pytest.approx(prev_close)
        assert row["reference_price"] == pytest.approx(ref_price)
        assert row["price_factor"] == pytest.approx(ref_price / prev_close)
        assert (row["halt_start"], row["halt_end_inclusive"], row["resume_date"]) == (halt_start, halt_end, resume)
        assert row["official_notice_id"] == detail_id
        assert row["adjustment_eligible"] is True
        prov_shas = [p["response_sha256"] for p in row["provenance"]]
        assert prov_shas == [expected_shas["twse-par-ref"], expected_shas[f"ann-{symbol}"], expected_shas[f"notice-{symbol}"]]
        assert "announcement/announcement?" in row["provenance"][1]["endpoint"]
        assert f"id={detail_id}" in row["provenance"][2]["endpoint"]

    # Missing official letter fails closed rather than emitting an invented ratio/halt.
    missing_transport = FixtureTransport()
    missing_transport.register(par_url, par_bytes)
    missing_transport.register("https://www.twse.com.tw/rwd/zh/split/TWTC9U?response=json", empty_twtc9u)
    missing_transport.register("https://www.twse.com.tw/rwd/zh/change/TWTB7U?response=json", empty_twtb7u)
    missing_transport.register(
        TwCorporateActionSpider.par_announcement_search_url("8476", "2024-11-11"),
        json.dumps({"stat": "ok", "title": "公告查詢結果", "fields": ["項次", "發文日期", "發文字號", "主旨", "id"], "data": [], "total": 0}).encode(),
    )
    failing_spider = TwCorporateActionSpider(policy, transport=missing_transport, sleep_fn=lambda _: None)
    with pytest.raises(CorporateActionParseError, match="missing official TWSE par-value announcement"):
        failing_spider.collect(start_date="2024-11-11", end_date="2026-12-02", fetched_at="2026-12-03T00:45:00Z")
