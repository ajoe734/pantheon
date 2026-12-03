"""Official, unmodified TWSE/TPEx captures; synthetic corruption is labelled."""
import hashlib
import json
from pathlib import Path

import pytest

from collector_stack.config import load_collector_config, validate_collector_config, CollectorConfigError
from collector_stack.fetchers import FixtureTransport, FetchAccessBlockedError
from collector_stack.real_parsers import (
    CorporateActionParseError, parse_corporate_action_report,
    parse_twse_etf_split_announcement, finalize_corporate_action,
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
