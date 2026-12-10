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
EMPTY_TWSE_CAPTURE = "twse-reduction-empty-20260214-20260516.json"


@pytest.mark.parametrize("report", ["etf", "par", "reduction", "dividend"])
def test_recorded_twse_stat_only_is_an_empty_report(report):
    payload = json.loads((FIXTURES / EMPTY_TWSE_CAPTURE).read_bytes())
    assert parse_corporate_action_report(payload, venue="TWSE", report=report) == []
    assert parse_twse_par_announcement_ids(payload, "8476") == []


@pytest.mark.parametrize("stat", ["service unavailable", "no data", "沒有符合條件", "很抱歉，沒有符合條件的資料! "])
def test_other_twse_non_ok_stats_fail_closed(stat):
    with pytest.raises(CorporateActionParseError, match="stat=OK"):
        parse_corporate_action_report({"stat": stat}, venue="TWSE", report="reduction")


@pytest.mark.parametrize("mutation", ["rows", "shape", "columns", "count", "nested", "unknown"])
def test_twse_no_data_never_masks_rows_or_changed_shape(mutation):
    payload = json.loads((FIXTURES / "twse-reduction-ref.json").read_bytes())
    payload["stat"] = json.loads((FIXTURES / EMPTY_TWSE_CAPTURE).read_bytes())["stat"]
    if mutation != "rows":
        payload["data"] = []
    if mutation == "shape":
        payload["data"] = {}
    elif mutation == "columns":
        payload["fields"] = ["changed-column"]
    elif mutation == "count":
        payload["totalCount"] = 1
    elif mutation == "nested":
        payload["tables"] = [{"data": [["hidden-row"]]}]
    elif mutation == "unknown":
        payload = {"stat": payload["stat"], "unexpected": []}
    with pytest.raises(CorporateActionParseError):
        parse_corporate_action_report(payload, venue="TWSE", report="reduction")


def test_no_data_announcement_search_still_validates_tables_and_tpex_is_unchanged():
    empty = json.loads((FIXTURES / EMPTY_TWSE_CAPTURE).read_bytes())
    with pytest.raises(CorporateActionParseError, match="stat=OK"):
        parse_corporate_action_report(empty, venue="TPEx", report="reduction")
    search = json.loads((FIXTURES / "twse-announcement-8476.json").read_bytes())
    search["stat"] = empty["stat"]
    with pytest.raises(CorporateActionParseError):
        parse_twse_par_announcement_ids(search, "8476")
    search["data"] = []
    search["total"] = 0
    assert parse_twse_par_announcement_ids(search, "8476") == []
    search["fields"] = ["changed-column"]
    with pytest.raises(CorporateActionParseError, match="columns"):
        parse_twse_par_announcement_ids(search, "8476")


def _empty_corporate_action_transport(start, end):
    """Synthetic empty tables with recorded schemas, mixed with exact captured no-data bytes."""
    transport = FixtureTransport()
    files = ["twse-etf", "twse-par-ref", "twse-reduction-ref", "twse-dividend-full",
             "tpex-etf-ref", "tpex-rev-ref", "tpex-par-ref", "tpex-reduction-ref", "tpex-dividend-full"]
    for (venue, report, endpoint), name in zip(TwCorporateActionSpider.REPORTS, files):
        url = TwCorporateActionSpider.report_url(venue, endpoint, start, end)
        if venue == "TWSE" and report in {"par", "reduction"}:
            body = (FIXTURES / EMPTY_TWSE_CAPTURE).read_bytes()
        else:
            payload = json.loads((FIXTURES / f"{name}.json").read_bytes())
            table = payload if venue == "TWSE" else payload["tables"][0]
            table["data"] = []
            if "totalCount" in table:
                table["totalCount"] = 0
            for key in ("strDate", "startDate"):
                if key in payload:
                    payload[key] = start.replace("-", "")
            if "endDate" in payload:
                payload["endDate"] = end.replace("-", "")
            if venue == "TPEx":
                payload["date"] = f"{start.replace('-', '')}~{end.replace('-', '')}"
            body = json.dumps(payload, ensure_ascii=False).encode()
        transport.register(url, body)
    transport.register("https://www.twse.com.tw/rwd/zh/split/TWTC9U?response=json",
                       (FIXTURES / EMPTY_TWSE_CAPTURE).read_bytes())
    transport.register("https://www.twse.com.tw/rwd/zh/change/TWTB7U?response=json",
                       json.dumps({"stat": "OK", "fields": ["停止買賣日期", "股票代號", "恢復買賣日期", "變更股票面額換股率"], "data": []}))
    return transport


def test_daily_seven_day_empty_run_completes_and_keeps_all_capture_hashes(tmp_path, test_hasher):
    from datetime import datetime, timezone
    from collector_stack.runner import CollectorRunner

    transport = _empty_corporate_action_transport("2026-11-20", "2026-11-26")
    runner = CollectorRunner(load_collector_config(env={}), root_dir=tmp_path,
                             hasher=test_hasher, transport=transport)
    now = datetime(2026, 11, 26, 12, tzinfo=timezone.utc)
    # No explicit range: exercise the actual daily seven-day default.
    outcome = runner.run_source(TwCorporateActionSpider.source_id, run_id="empty-daily",
                                allow_disabled=True, started_at=now, finished_at=now)
    assert outcome.status == "complete"
    assert outcome.bundle.manifest.get("reason") is None
    rows = [json.loads(line) for line in outcome.bundle.items_path.read_text().splitlines()]
    assert len(rows) == len(transport.calls) == 11
    assert all(row["dataset"] == "tw_corporate_action_capture" for row in rows)
    recorded_sha = hashlib.sha256((FIXTURES / EMPTY_TWSE_CAPTURE).read_bytes()).hexdigest()
    for row in rows:
        assert (row["coverage_start"], row["coverage_end"]) == ("2026-11-20", "2026-11-26")
        if row["report"] in {"TWSE:par", "TWSE:reduction", "TWSE:etf:preview"}:
            assert row["response_sha256"] == recorded_sha
    raw_bodies = [p.read_bytes() for p in (outcome.bundle.bundle_dir / "raw").iterdir()]
    assert (FIXTURES / EMPTY_TWSE_CAPTURE).read_bytes() in raw_bodies


@pytest.mark.parametrize("resume_day", [3, 4])
def test_history_resume_preserves_original_partial_bundle_bytes(tmp_path, test_hasher, resume_day):
    from datetime import datetime, timezone
    from collector_stack.backfill import run_corporate_action_backfill
    from collector_stack.runner import CollectorRunner

    start, end = "2026-02-14", "2026-05-16"
    transport = _empty_corporate_action_transport(start, end)
    reduction_url = TwCorporateActionSpider.report_url("TWSE", TwCorporateActionSpider.REPORTS[2][2], start, end)
    transport.register(reduction_url, '{"stat":"service unavailable"}')
    runner = CollectorRunner(load_collector_config(env={}), root_dir=tmp_path,
                             hasher=test_hasher, transport=transport)
    kwargs = dict(start_date=start, end_date=end, allow_disabled=True)
    failed = run_corporate_action_backfill(runner, now=datetime(2026, 12, 3, 12, tzinfo=timezone.utc), **kwargs)
    assert failed["stopped_reason"] == "parse_failed"
    original_id = "capital-history-2026-02-14-2026-05-16"
    original = tmp_path / "bundles" / TwCorporateActionSpider.source_id / "2026-12-03" / original_id
    before = {str(p.relative_to(original)): p.read_bytes() for p in original.rglob("*") if p.is_file()}
    transport.register(reduction_url, (FIXTURES / EMPTY_TWSE_CAPTURE).read_bytes())
    resumed = run_corporate_action_backfill(runner, now=datetime(2026, 12, resume_day, 12, tzinfo=timezone.utc), **kwargs)
    assert resumed["complete"] is True
    assert resumed["run_id"].startswith(original_id + "-resume-")
    new_bundle = tmp_path / "bundles" / TwCorporateActionSpider.source_id / f"2026-12-{resume_day:02d}" / resumed["run_id"]
    assert new_bundle.is_dir()
    assert json.loads((new_bundle / "manifest.json").read_text())["status"] == "complete"
    assert {str(p.relative_to(original)): p.read_bytes() for p in original.rglob("*") if p.is_file()} == before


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
    entries = json.loads((FIXTURES / "provenance.json").read_text())
    for entry in entries:
        body = (FIXTURES / entry["path"]).read_bytes()
        assert hashlib.sha256(body).hexdigest() == entry["sha256"]
        assert entry["status"] == 200
    by_path = {entry["path"]: entry for entry in entries}
    for symbol, *_rest in TWSE_ETF_TWELVE_CASES:
        entry = by_path[f"twse-{symbol}-ann.html"]
        assert entry["url"].startswith("https://www.twse.com.tw/zh/ETFortune/announcement?")
        assert f"fund={symbol}" in entry["url"]
        assert entry["fetched_at"]


TWSE_ETF_TWELVE_CASES = [
    ("00632R", "reverse_split", "0.14285714", 0.14285714, "2024-12-04", "2024-12-10", "2024-12-11", 3.28, 22.96),
    ("00676R", "reverse_split", "0.16666667", 0.16666667, "2025-02-12", "2025-02-18", "2025-02-19", 2.04, 12.23),
    ("00663L", "split", "7", 7.0, "2025-06-04", "2025-06-10", "2025-06-11", 170.15, 24.30),
    ("0050", "split", "4", 4.0, "2025-06-11", "2025-06-17", "2025-06-18", 188.65, 47.16),
    ("00673R", "reverse_split", "0.25", 0.25, "2025-10-15", "2025-10-21", "2025-10-22", 7.02, 28.08),
    ("00706L", "reverse_split", "0.25", 0.25, "2025-10-15", "2025-10-21", "2025-10-22", 5.54, 22.16),
    ("0052", "split", "7", 7.0, "2025-11-19", "2025-11-25", "2025-11-26", 245.30, 35.04),
    ("00715L", "reverse_split", "0.5", 0.5, "2025-12-03", "2025-12-09", "2025-12-10", 10.43, 20.86),
    ("00631L", "split", "22", 22.0, "2026-03-25", "2026-03-30", "2026-03-31", 443.15, 20.14),
    ("00674R", "reverse_split", "0.2", 0.2, "2026-04-15", "2026-04-21", "2026-04-22", 5.18, 25.90),
    ("00685L", "split", "24", 24.0, "2026-07-01", "2026-07-06", "2026-07-07", 306.00, 12.75),
    ("00662", "split", "5", 5.0, "2026-11-11", "2026-11-16", "2026-11-17", 117.80, 23.56),
]


@pytest.mark.parametrize(
    "symbol,expected_type,ratio_str,ratio,halt_start,halt_end,resume,prev_close,reference",
    TWSE_ETF_TWELVE_CASES,
)
def test_archived_etf_notices_prove_ratios_and_halts(
    symbol, expected_type, ratio_str, ratio, halt_start, halt_end, resume, prev_close, reference
):
    prov = {entry["path"]: entry for entry in json.loads((FIXTURES / "provenance.json").read_text())}
    rows = parse_corporate_action_report(json.loads((FIXTURES / "twse-etf.json").read_bytes()), venue="TWSE", report="etf")
    assert len(rows) == 12
    row = next(r for r in rows if r["symbol"] == symbol and r["effective_date"] == resume)
    if symbol == "00631L":
        assert row["action_type"] == "unclassified"
    else:
        assert row["action_type"] == expected_type
    fname = f"twse-{symbol}-ann.html"
    detail = parse_twse_etf_split_announcement(
        (FIXTURES / fname).read_text(encoding="utf-8"),
        symbol,
        notice_url=prov[fname]["url"],
    )
    row.update(detail)
    finalize_corporate_action(row)
    assert row["action_type"] == expected_type
    assert row["ratio_as_published"] == ratio_str
    assert (row["quantity_factor"], row["halt_start"], row["halt_end_inclusive"], row["resume_date"]) == (
        pytest.approx(ratio), halt_start, halt_end, resume,
    )
    assert (row["previous_close"], row["reference_price"]) == (pytest.approx(prev_close), pytest.approx(reference))
    assert row["adjustment_eligible"] is True
    assert row["price_factor"] == pytest.approx(reference / prev_close)
    # TWSE ETF tick size: 0.01 below 50 TWD, 0.05 at or above 50 TWD.
    tick = 0.01 if reference < 50.0 else 0.05
    assert abs(reference - (prev_close / row["quantity_factor"])) <= tick
    assert abs((reference / prev_close) - (1.0 / row["quantity_factor"])) <= (tick / prev_close) + 1e-12


def test_etf_notice_parser_fails_closed_on_missing_or_contradictory_fields():
    prov = {entry["path"]: entry for entry in json.loads((FIXTURES / "provenance.json").read_text())}
    raw_00632r = (FIXTURES / "twse-00632R-ann.html").read_text(encoding="utf-8")
    url_00632r = prov["twse-00632R-ann.html"]["url"]

    # Missing ratio fails closed.
    no_ratio = raw_00632r.replace("反分割比率（反分割後受益權單位數/反分割前受益權單位數）：0.14285714", "比率略")
    with pytest.raises(CorporateActionParseError, match="ratio/halt/resume"):
        parse_twse_etf_split_announcement(no_ratio, "00632R", notice_url=url_00632r)

    # Missing halt period fails closed.
    no_halt = raw_00632r.replace("受益憑證停止交易期間：113年12月4日至113年12月10日", "停止交易略")
    with pytest.raises(CorporateActionParseError, match="ratio/halt/resume"):
        parse_twse_etf_split_announcement(no_halt, "00632R", notice_url=url_00632r)

    # Missing resume date fails closed.
    no_resume = raw_00632r.replace("新受益憑證上市(櫃)買賣日：113年12月11日", "恢復買賣略")
    with pytest.raises(CorporateActionParseError, match="ratio/halt/resume"):
        parse_twse_etf_split_announcement(no_resume, "00632R", notice_url=url_00632r)

    # Missing explicit split/reverse-split declaration fails closed.
    no_kind = raw_00632r.replace("辦理受益憑證：反分割", "辦理受益憑證：待定")
    with pytest.raises(CorporateActionParseError, match="split/reverse-split type"):
        parse_twse_etf_split_announcement(no_kind, "00632R", notice_url=url_00632r)

    # Contradictory unit ratio fails closed.
    bad_unit = raw_00632r.replace("= 1：7", "= 1：5")
    with pytest.raises(CorporateActionParseError, match="unit ratio conflicts"):
        parse_twse_etf_split_announcement(bad_unit, "00632R", notice_url=url_00632r)

    # Wrong symbol fails closed.
    with pytest.raises(CorporateActionParseError, match="not a split-reference-price announcement"):
        parse_twse_etf_split_announcement(raw_00632r, "0050")

    # 00676R omits its code in body text: fails closed without official notice_url binding fund=00676R.
    raw_00676r = (FIXTURES / "twse-00676R-ann.html").read_text(encoding="utf-8")
    with pytest.raises(CorporateActionParseError, match="not a split-reference-price announcement"):
        parse_twse_etf_split_announcement(raw_00676r, "00676R")
    with pytest.raises(CorporateActionParseError, match="does not match symbol"):
        parse_twse_etf_split_announcement(
            raw_00676r, "00676R", notice_url="https://www.twse.com.tw/zh/ETFortune/announcement?fund=00632R&type=other"
        )
    with pytest.raises(CorporateActionParseError, match="official TWSE host"):
        parse_twse_etf_split_announcement(
            raw_00676r, "00676R", notice_url="https://example.invalid/zh/ETFortune/announcement?fund=00676R&type=other"
        )


RECORDED_TWT49U_DETAILS = {
    ("1312A", "20260611"): "twse-1312A-20260611-detail.json",
    ("8112A", "20260706"): "twse-8112A-20260706-detail.json",
    ("1312", "20260611"): "twse-1312-20260611-detail.json",
    ("3717", "20260528"): "twse-3717-20260528-detail.json",
}


def _detail_row(name, symbol, effective):
    from collector_stack.real_parsers import corporate_action_table, parse_twse_stock_dividend_detail
    fields, values = corporate_action_table(json.loads((FIXTURES / name).read_bytes()), "TWSE")
    return parse_twse_stock_dividend_detail(dict(zip(fields, values[0])), symbol, effective)


def test_preferred_share_detail_layout_is_read_from_published_labels():
    one = _detail_row("twse-1312A-20260611-detail.json", "1312A", "2026-06-11")
    assert one["ratio_as_published"] == "0 股" and one["quantity_factor"] == 1.0
    assert one["cash_dividend"] == 0 and one["rights"] is True
    assert one["rights_subscription_per_thousand_as_published"] == "284.04 股"
    assert one["subscription_price_as_published"] == "14 元／股"
    two = _detail_row("twse-8112A-20260706-detail.json", "8112A", "2026-07-06")
    assert two["cash_dividend"] == 2.025 and two["rights"] is True
    assert two["rights_subscription_per_thousand_as_published"] == "57.94 股"
    assert two["subscription_price_as_published"] == "66 元／股"


@pytest.mark.parametrize("name,symbol,effective", [("twse-1312-20260611-detail.json", "1312", "2026-06-11"),
                                                   ("twse-3717-20260528-detail.json", "3717", "2026-05-28")])
def test_common_share_detail_layout_keeps_rights_result(name, symbol, effective):
    got = _detail_row(name, symbol, effective)
    assert got["ratio_as_published"] == "0 股" and got["quantity_factor"] == 1.0
    assert got["cash_dividend"] == 0 and got["rights"] is True
    assert not any(k.startswith(("rights_subscription", "subscription_price")) for k in got)


def test_unknown_detail_layout_fails_closed_naming_symbol_date_and_label():
    from collector_stack.real_parsers import CorporateActionParseError, parse_twse_stock_dividend_detail
    with pytest.raises(CorporateActionParseError, match=r"9999A 2026-07-06.*missing label"):
        parse_twse_stock_dividend_detail({"(每股配發現金股利)除息": "0 元／股", "Z. 其他": "1 股"}, "9999A", "2026-07-06")
    partial = {"(每股配發現金股利)除息": "0 元／股", "F. 按特別股股東持股比例每千股無償配股": "0 股"}
    with pytest.raises(CorporateActionParseError, match=r"9999A 2026-07-06.*G\. 按特別股"):
        parse_twse_stock_dividend_detail(partial, "9999A", "2026-07-06")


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


def test_corporate_action_history_windows_split_and_bounds():
    from datetime import date, timedelta
    from collector_stack.backfill import CORPORATE_ACTION_MAX_WINDOW_DAYS, corporate_action_history_windows

    assert CORPORATE_ACTION_MAX_WINDOW_DAYS == 92
    windows = corporate_action_history_windows("2024-11-11", "2026-12-03")
    assert len(windows) == 9
    assert windows[0] == ("2024-11-11", "2025-02-10")
    assert windows[-1] == ("2026-11-17", "2026-12-03")
    for idx, (ws, we) in enumerate(windows):
        ds, de = date.fromisoformat(ws), date.fromisoformat(we)
        assert 1 <= (de - ds).days + 1 <= 92
        if idx > 0:
            prev_end = date.fromisoformat(windows[idx - 1][1])
            assert ds == prev_end + timedelta(days=1)

    with pytest.raises(ValueError, match="max_window_days"):
        corporate_action_history_windows("2024-11-11", "2026-12-03", max_window_days=93)
    with pytest.raises(ValueError, match="max_window_days"):
        corporate_action_history_windows("2024-11-11", "2026-12-03", max_window_days=0)


def _build_two_year_sliced_transport() -> tuple[FixtureTransport, dict[str, int]]:
    """Build an offline FixtureTransport slicing all 9 recorded reports and real ETF archive offsets."""
    from urllib.parse import parse_qs, urlsplit
    from collector_stack.fetchers import FetchResponse
    from collector_stack.real_parsers import corporate_action_date

    prov = {entry["path"]: entry for entry in json.loads((FIXTURES / "provenance.json").read_text())}
    report_files = {
        "/rwd/zh/split/TWTCAU": ("TWSE", "twse-etf.json", 0),
        "/rwd/zh/change/TWTB8U": ("TWSE", "twse-par-ref.json", 0),
        "/rwd/zh/reducation/TWTAUU": ("TWSE", "twse-reduction-ref.json", 0),
        "/rwd/zh/exRight/TWT49U": ("TWSE", "twse-dividend-full.json", 0),
        "/www/zh-tw/bulletin/etfSplitRslt": ("TPEx", "tpex-etf-ref.json", 0),
        "/www/zh-tw/bulletin/etfRvsRslt": ("TPEx", "tpex-rev-ref.json", 0),
        "/www/zh-tw/bulletin/pvChgRslt": ("TPEx", "tpex-par-ref.json", 0),
        "/www/zh-tw/bulletin/revivt": ("TPEx", "tpex-reduction-ref.json", 0),
        "/www/zh-tw/bulletin/exDailyQ": ("TPEx", "tpex-dividend-full.json", 0),
    }
    loaded_reports = {
        path: (venue, json.loads((FIXTURES / fname).read_bytes()), col)
        for path, (venue, fname, col) in report_files.items()
    }
    # Real TWSE ETF archive pages measured 2026-12-03 (newest-to-oldest, 10 links/page).
    etf_archive_offsets = {
        "00662": (4, "20261116", "公告富邦NASDAQ-100基金(00662)分割後單位數及每受益權單位參考價。"),
        "00685L": (14, "20260706", "群益臺灣加權正2(00685L)辦理分割後單位數及每受益權單位參考價。"),
        "00674R": (21, "20260421", "元大S&P黃金反1(00674R)反分割後單位數及每受益權單位參考價。"),
        "00631L": (23, "20260330", "元大台灣50正2(00631L)分割後單位數及每受益權單位參考價。"),
        "00715L": (29, "20251209", "期街口布蘭特正2(00715L)反分割後單位數及每受益權單位參考價。"),
        "0052": (30, "20251125", "富邦科技(0052)分割後單位數及每受益權單位參考價。"),
        "00673R": (32, "20251021", "期元大S&P原油反1(00673R)反分割後單位數及每受益權單位參考價。"),
        "00706L": (32, "20251021", "期元大S&P日圓正2(00706L)反分割後單位數及每受益權單位參考價。"),
        "0050": (40, "20250617", "元大台灣50(0050)分割後單位數及每受益權單位參考價。"),
        "00663L": (40, "20250610", "國泰臺灣加權正2(00663L)分割後單位數及每受益權單位參考價。"),
        "00676R": (53, "20250218", "富邦臺灣加權單日反向一倍基金反分割後單位數及每受益權單位參考價。"),
        "00632R": (55, "20241210", "元大台灣50反1(00632R)反分割後單位數及每受益權單位參考價。"),
    }
    by_page: dict[int, list[tuple[str, str, str]]] = {}
    notice_bodies: dict[str, bytes] = {}
    for sym, (pg, ymd, title) in etf_archive_offsets.items():
        fname = f"twse-{sym}-ann.html"
        full_url = prov[fname]["url"]
        rel_href = urlsplit(full_url).path + "?" + urlsplit(full_url).query
        by_page.setdefault(pg, []).append((rel_href, title, ymd))
        notice_bodies[full_url] = (FIXTURES / fname).read_bytes()

    par_searches = {
        TwCorporateActionSpider.par_announcement_search_url(sym, resume): (FIXTURES / f"twse-announcement-{sym}.json").read_bytes()
        for sym, _did, *_mid, resume, _p, _r in TWSE_PAR_B1_CASES
    }
    par_details = {
        TwCorporateActionSpider.par_announcement_detail_url(did): (FIXTURES / f"twse-notice-{sym}.json").read_bytes()
        for sym, did, *_rest in TWSE_PAR_B1_CASES
    }
    red_detail_template = json.loads((FIXTURES / "twse-reduction-detail-json.json").read_bytes())
    div_detail_template = json.loads((FIXTURES / "twse-6669-detail.json").read_bytes())
    empty_twtc9u = json.dumps({"stat": "OK", "fields": ["停止買賣日期", "恢復買賣日期", "ETF代號", "分割(反分割)比率"], "data": []}).encode()
    empty_twtb7u = json.dumps({"stat": "OK", "fields": ["停止買賣日期", "股票代號", "名稱", "恢復買賣日期", "變更股票面額換股率"], "data": []}).encode()
    list_pad = "<!--" + ("x" * 29000) + "-->"  # match measured ~31.5 KiB real archive page size

    stats = {"requests": 0, "response_bytes": 0}

    def handle(url: str) -> FetchResponse:
        parsed = urlsplit(url)
        qs = parse_qs(parsed.query)
        body: bytes
        if url in notice_bodies:
            body = notice_bodies[url]
        elif url in par_searches:
            body = par_searches[url]
        elif url in par_details:
            body = par_details[url]
        elif parsed.path == "/rwd/zh/split/TWTC9U":
            body = empty_twtc9u
        elif parsed.path == "/rwd/zh/change/TWTB7U":
            body = empty_twtb7u
        elif parsed.path == "/zh/ETFortune/announcementList":
            pg = int(qs["offset"][0]) // 10
            entries = list(by_page.get(pg, ()))
            # Monotonic filler date for pages without target notices so archive walks realistically.
            filler_ymd = "20241001" if pg >= 59 else (entries[-1][2] if entries else "20261203")
            while len(entries) < 10:
                entries.append((f"/zh/ETFortune/announcement?company=A00001&date={filler_ymd}&seq={len(entries)+1}&fund=ZZZZ&type=other", "一般重大訊息公告", filler_ymd))
            anchors = "\n".join(f'<a href="{href.replace("&", "&amp;")}">{title}</a>' for href, title, _ in entries)
            body = f"<html><body>{anchors}{list_pad}</body></html>".encode("utf-8")
        elif parsed.path == "/rwd/zh/reducation/TWTAVUDetail":
            sym = qs["STK_NO"][0]
            payload = json.loads(json.dumps(red_detail_template))
            payload["data"][0][0] = sym
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        elif parsed.path == "/rwd/zh/exRight/TWT49UDetail":
            sym = qs["STK_NO"][0]
            recorded = RECORDED_TWT49U_DETAILS.get((sym, qs["T1"][0]))
            if recorded:
                body = (FIXTURES / recorded).read_bytes()
            else:
                payload = json.loads(json.dumps(div_detail_template))
                payload["data"][0][0] = sym
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        elif parsed.path in loaded_reports:
            venue, raw_payload, date_col = loaded_reports[parsed.path]
            start_iso = corporate_action_date(qs["startDate"][0])
            end_iso = corporate_action_date(qs["endDate"][0])
            payload = json.loads(json.dumps(raw_payload))
            if venue == "TWSE":
                payload["data"] = [r for r in payload["data"] if start_iso <= corporate_action_date(str(r[date_col])) <= end_iso]
                if "startDate" in payload:
                    payload["startDate"] = start_iso.replace("-", "")
                if "strDate" in payload:
                    payload["strDate"] = start_iso.replace("-", "")
                if "endDate" in payload:
                    payload["endDate"] = end_iso.replace("-", "")
            else:
                tbl = payload["tables"][0]
                tbl["data"] = [r for r in tbl["data"] if start_iso <= corporate_action_date(str(r[date_col])) <= end_iso]
                tbl["totalCount"] = len(tbl["data"])
                payload["date"] = f"{start_iso.replace('-', '')}~{end_iso.replace('-', '')}"
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        else:
            raise AssertionError(f"unexpected URL in offline windowed history test: {url}")
        stats["requests"] += 1
        stats["response_bytes"] += len(body)
        return FetchResponse(requested_url=url, final_url=url, http_status=200, body=body, headers={})

    transport = FixtureTransport()
    transport.register("https://www.twse.com.tw/", handle)
    transport.register("https://www.tpex.org.tw/", handle)
    return transport, stats


def test_windowed_two_year_history_runs_under_caps_and_resolves_all_twelve_etfs(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from collector_stack.backfill import run_corporate_action_backfill
    from collector_stack.fetchers import PolicyEnforcedFetcher
    from collector_stack.privacy import AuthorHasher
    from collector_stack.runner import CollectorRunner

    monkeypatch.setattr(PolicyEnforcedFetcher, "_sleep_between_requests", lambda self: None, raising=False)
    monkeypatch.setattr("collector_stack.fetchers.time.sleep", lambda _: None)

    transport, stats = _build_two_year_sliced_transport()
    config = load_collector_config(env={})
    runner = CollectorRunner(config, root_dir=tmp_path, hasher=AuthorHasher(b"test-salt-bytes-0123456789abcdef"), transport=transport)

    per_window_metrics: list[dict[str, int | str]] = []
    orig_run_source = runner.run_source

    def metered_run_source(source_id, **kwargs):
        req_before, bytes_before = stats["requests"], stats["response_bytes"]
        outcome = orig_run_source(source_id, **kwargs)
        per_window_metrics.append({
            "run_id": kwargs["run_id"],
            "requests": stats["requests"] - req_before,
            "response_bytes": stats["response_bytes"] - bytes_before,
        })
        return outcome

    monkeypatch.setattr(runner, "run_source", metered_run_source)
    result = run_corporate_action_backfill(
        runner,
        start_date="2024-11-11",
        end_date="2026-12-03",
        allow_disabled=True,
        now=datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc),
    )

    assert result["complete"] is True
    assert result["windows_planned"] == 9
    assert result["windows_completed"] == 9
    assert result["stopped_window"] is None
    assert len(per_window_metrics) == 9
    for metric in per_window_metrics:
        assert 11 <= metric["requests"] <= 1024
        assert metric["response_bytes"] <= 64 * 1024 * 1024

    # One verified bundle per window, covering all 12 ETFs and all 7 TWSE par-value rows.
    bundle_dirs = sorted((tmp_path / "bundles" / TwCorporateActionSpider.source_id / "2026-12-03").iterdir())
    assert [p.name for p in bundle_dirs] == [w["run_id"] for w in result["windows"]]
    resolved_etfs: dict[tuple[str, str], dict] = {}
    resolved_pars: dict[tuple[str, str], dict] = {}
    for bdir in bundle_dirs:
        manifest = json.loads((bdir / "manifest.json").read_text())
        assert manifest["status"] == "complete"
        for line in (bdir / "items.jsonl").read_text().splitlines():
            row = json.loads(line)
            if row.get("dataset") != "tw_corporate_action" or row.get("venue") != "TWSE":
                continue
            if row["action_type"] in {"split", "reverse_split"}:
                resolved_etfs[(row["symbol"], row["effective_date"])] = row
            elif row["action_type"] == "par_value_change":
                resolved_pars[(row["symbol"], row["effective_date"])] = row

    assert len(resolved_etfs) == 12
    for sym, expected_type, _rstr, ratio, hstart, hend, resume, _prev, _ref in TWSE_ETF_TWELVE_CASES:
        row = resolved_etfs[(sym, resume)]
        assert row["action_type"] == expected_type
        assert row["quantity_factor"] == pytest.approx(ratio)
        assert (row["halt_start"], row["halt_end_inclusive"], row["resume_date"]) == (hstart, hend, resume)
        assert row["adjustment_eligible"] is True
    assert len(resolved_pars) == 7
    assert all(r["adjustment_eligible"] is True for r in resolved_pars.values())


def test_recorded_window_six_no_reductions_completes_with_other_official_events(tmp_path, test_hasher):
    from datetime import datetime, timezone
    from collector_stack.backfill import run_corporate_action_backfill
    from collector_stack.runner import CollectorRunner

    transport, stats = _build_two_year_sliced_transport()
    start, end = "2026-02-14", "2026-05-16"
    url = TwCorporateActionSpider.report_url("TWSE", TwCorporateActionSpider.REPORTS[2][2], start, end)
    raw = (FIXTURES / EMPTY_TWSE_CAPTURE).read_bytes()
    transport.register(url, raw)
    runner = CollectorRunner(load_collector_config(env={}), root_dir=tmp_path,
                             hasher=test_hasher, transport=transport)
    result = run_corporate_action_backfill(runner, start_date=start, end_date=end,
                                          allow_disabled=True,
                                          now=datetime(2026, 12, 3, 12, tzinfo=timezone.utc))
    assert result["complete"] is True
    bundle = tmp_path / "bundles" / TwCorporateActionSpider.source_id / "2026-12-03" / result["run_id"]
    rows = [json.loads(line) for line in (bundle / "items.jsonl").read_text().splitlines()]
    captures = [row for row in rows if row["dataset"] == "tw_corporate_action_capture" and row["report"] == "TWSE:reduction"]
    assert len(captures) == 1 and captures[0]["response_sha256"] == hashlib.sha256(raw).hexdigest()
    actions = [row for row in rows if row["dataset"] == "tw_corporate_action"]
    assert not any(row["venue"] == "TWSE" and row["action_type"] == "capital_reduction" for row in actions)
    assert {(row["symbol"], row["effective_date"]) for row in actions if row["venue"] == "TWSE" and row["action_type"] in {"split", "reverse_split"}} == {
        ("00631L", "2026-03-31"), ("00674R", "2026-04-22"),
    }
    assert len(transport.calls) <= 1024 and stats["response_bytes"] + len(raw) <= 64 * 1024 * 1024


def test_windowed_history_stops_at_first_incomplete_window_with_range(tmp_path, capsys, monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    import collector_stack.backfill as backfill_mod
    from collector_stack.backfill import corporate_action_main, run_corporate_action_backfill
    from collector_stack.fetchers import FetchResponse

    calls: list[tuple[str, str, str]] = []

    class PartialOnSecondWindow:
        def run_source(self, source_id, *, run_id, collect_kwargs, **kwargs):
            ws, we = collect_kwargs["start_date"], collect_kwargs["end_date"]
            calls.append((run_id, ws, we))
            if len(calls) == 1:
                return SimpleNamespace(run_id=run_id, status="complete", bundle=SimpleNamespace(manifest={"reason": None}))
            return SimpleNamespace(run_id=run_id, status="partial", bundle=SimpleNamespace(manifest={"reason": "parse_failed"}))

    res = run_corporate_action_backfill(
        PartialOnSecondWindow(),
        start_date="2024-11-11",
        end_date="2026-12-03",
        now=datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc),
    )
    assert len(calls) == 2  # stopped immediately; windows 3..9 never attempted
    assert res["complete"] is False
    assert res["windows_planned"] == 9
    assert res["windows_completed"] == 1
    assert res["stopped_reason"] == "parse_failed"
    assert res["stopped_window"] == {
        "start_date": "2025-02-11",
        "end_date": "2025-05-13",
        "run_id": "capital-history-2025-02-11-2025-05-13",
    }

    # Blocked exception on window 2 also stops and reports its window range.
    blocked_calls: list[str] = []

    class BlockedOnSecondWindow:
        def run_source(self, source_id, *, run_id, collect_kwargs, **kwargs):
            blocked_calls.append(run_id)
            if len(blocked_calls) == 1:
                return SimpleNamespace(run_id=run_id, status="complete", bundle=SimpleNamespace(manifest={"reason": None}))
            raise FetchAccessBlockedError(
                "http_429",
                FetchResponse(requested_url="https://www.twse.com.tw/rwd/zh/exRight/TWT49U", final_url="https://www.twse.com.tw/rwd/zh/exRight/TWT49U", http_status=429, body=b""),
            )

    blocked = run_corporate_action_backfill(
        BlockedOnSecondWindow(),
        start_date="2024-11-11",
        end_date="2026-12-03",
        now=datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc),
    )
    assert len(blocked_calls) == 2
    assert blocked["complete"] is False
    assert blocked["windows_completed"] == 1
    assert "http_429" in blocked["stopped_reason"]
    assert blocked["stopped_window"] == {
        "start_date": "2025-02-11",
        "end_date": "2025-05-13",
        "run_id": "capital-history-2025-02-11-2025-05-13",
    }

    # CLI exit code and JSON output on incomplete window (enabled policy, no live network).
    salt = tmp_path / "hmac.salt"
    salt.write_text("0123456789abcdef0123456789abcdef\n", encoding="utf-8")
    policy_raw = json.loads((Path(__file__).parents[1] / "fetch-policy.json").read_text(encoding="utf-8"))
    policy_raw["sources"][TwCorporateActionSpider.source_id]["enabled"] = True
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(json.dumps(policy_raw), encoding="utf-8")

    calls.clear()
    monkeypatch.setattr(backfill_mod, "CollectorRunner", lambda *a, **kw: PartialOnSecondWindow())
    rc = corporate_action_main([
        "--root", str(tmp_path),
        "--policy", str(policy_path),
        "--salt-file", str(salt),
        "--start-date", "2024-11-11",
        "--end-date", "2026-12-03",
    ])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["complete"] is False
    assert out["stopped_window"] == {
        "start_date": "2025-02-11",
        "end_date": "2025-05-13",
        "run_id": "capital-history-2025-02-11-2025-05-13",
    }


def test_recorded_window_seven_with_preferred_shares_completes(tmp_path, test_hasher):
    from datetime import datetime, timezone
    from collector_stack.backfill import run_corporate_action_backfill
    from collector_stack.runner import CollectorRunner

    transport, stats = _build_two_year_sliced_transport()
    start, end = "2026-05-17", "2026-08-16"
    runner = CollectorRunner(load_collector_config(env={}), root_dir=tmp_path,
                             hasher=test_hasher, transport=transport)
    result = run_corporate_action_backfill(runner, start_date=start, end_date=end, allow_disabled=True,
                                          now=datetime(2026, 12, 3, 12, tzinfo=timezone.utc))
    assert result["complete"] is True
    bundle = tmp_path / "bundles" / TwCorporateActionSpider.source_id / "2026-12-03" / result["run_id"]
    rows = [json.loads(line) for line in (bundle / "items.jsonl").read_text().splitlines()]
    actions = {(r["symbol"], r["effective_date"]): r for r in rows
               if r["dataset"] == "tw_corporate_action" and r["venue"] == "TWSE"}
    for key, cash in ((("1312A", "2026-06-11"), 0), (("8112A", "2026-07-06"), 2.025)):
        assert actions[key]["action_type"] == "rights_issue"
        assert actions[key]["ratio_as_published"] == "0 股" and actions[key]["quantity_factor"] == 1.0
        assert actions[key]["cash_dividend"] == cash
    assert actions[("1312", "2026-06-11")]["action_type"] == "rights_issue"
    assert len(transport.calls) <= 1024 and stats["response_bytes"] <= 64 * 1024 * 1024
