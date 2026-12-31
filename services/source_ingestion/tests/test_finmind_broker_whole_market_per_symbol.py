"""Regression and bounded-runtime acceptance for the current-plan whole-market collector."""
from __future__ import annotations

import io
import json
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from services.source_ingestion import finmind_broker_backfill as fbb
from services.source_ingestion import daily_bars_store as dbs
from services.source_ingestion.connectors import finmind_taiwan as fm

DAY = "2026-11-30"
NOW = datetime(2026, 11, 30, 12, 30, tzinfo=timezone.utc)
TOKEN = "secret-token-full-0123456789"


class Clock:
    def __init__(self):
        self.elapsed = 0.0

    def now(self):
        return NOW + timedelta(seconds=self.elapsed)

    def monotonic(self):
        return self.elapsed

    def sleep(self, seconds):
        self.elapsed += seconds


class Fetcher(fm.FinMindLiveFetcher):
    def __init__(self, *, empty=(), meta=None):
        super().__init__()
        self.calls = []
        self.empty, self.meta = set(empty), meta or {}

    def resolve_token(self):
        return TOKEN

    def fetch_storage_objects_raw(self, *args):
        raise fm.FinMindCredentialError("Your level is sponsor, need sponsorpro")

    def fetch_broker_report(self, symbol, day):
        self.calls.append((symbol, day))
        return {"status": 200, "data": [] if symbol in self.empty else [
            {"stock_id": symbol, "date": day, "securities_trader": "甲", "buy": 1000, "sell": 0},
            {"stock_id": symbol, "date": day, "securities_trader": "乙", "buy": 0, "sell": 1000},
        ]}, {"http_status": 200, **self.meta}


def run(root, fetcher, symbols, clock=None, **kwargs):
    clock = clock or Clock()
    return fbb.run_whole_market_session(market_data_root=root, trade_date=DAY, fetcher=fetcher,
        expected_symbols=set(symbols), now=clock.now, monotonic=clock.monotonic, sleep=clock.sleep, **kwargs)


@pytest.fixture(autouse=True)
def small_market(monkeypatch, tmp_path):
    monkeypatch.setattr(fbb, "MIN_STORED_SYMBOLS", 2)
    monkeypatch.delenv("FINMIND_BROKER_STORAGE_OBJECTS_ENABLED", raising=False)
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "_finmind_budget_root"))


def test_current_plan_never_calls_refused_storage_objects(tmp_path):
    # Only arguments supported on origin/dev: regression is the actual sponsorpro refusal, not a new API.
    result = fbb.run_whole_market_session(market_data_root=tmp_path, trade_date=DAY,
        fetcher=Fetcher(), expected_symbols={"1101", "2330"}, now=lambda: NOW)
    assert result["status"] == "complete"
    assert result["requests_made"] == 2
    assert result["collection_mode"] == "per_symbol"
    assert result["coverage"]["missing_count"] == 0


def test_partial_window_resumes_without_refetching_persisted_symbols_and_prioritizes_paper(tmp_path):
    clock = Clock()
    first = Fetcher()
    result = run(tmp_path, first, {"1101", "2317", "2330"}, clock, max_requests=1, active_symbols=["2330.TW"])
    assert first.calls == [("2330", DAY)] and result["symbols_done"] == 1
    assert result["status"] == "partial" and not result["fresh"] and not result["overdue"]
    path = tmp_path / "progress/tw_broker_whole_market" / f"date={DAY}.json"
    cursor = json.loads(path.read_text())
    assert cursor["attempted_symbols"] == ["2330"]
    assert cursor["first_observed_at"] == NOW.isoformat()
    # The partition commits before the cursor: even a cursor lost to interruption cannot refetch it.
    path.unlink()
    again = Fetcher()
    result = run(tmp_path, again, {"1101", "2317", "2330"})
    assert {s for s, _ in again.calls} == {"1101", "2317"}
    assert result["status"] == "complete" and result["symbols_done"] == 3
    complete = Fetcher()
    assert run(tmp_path, complete, {"1101", "2317", "2330"})["status"] == "already_complete"
    assert complete.calls == []


def test_empty_symbols_rotate_and_retry_but_not_stored_symbols(tmp_path):
    first = Fetcher(empty={"1101"})
    result = run(tmp_path, first, {"1101", "1102", "1103"}, max_requests=2)
    assert result["symbols_done"] == 1 and result["last_empty_at"] == NOW.isoformat()
    second = Fetcher()
    result = run(tmp_path, second, {"1101", "1102", "1103"})
    assert second.calls == [("1103", DAY), ("1101", DAY)]
    assert result["status"] == "complete"


def test_spacing_and_profile_budget_stop_before_http_timeout_and_flush(tmp_path):
    clock, fetcher = Clock(), Fetcher()
    result = run(tmp_path, fetcher, {str(1101 + i) for i in range(1000)}, clock, max_wall_seconds=60)
    assert result["requests_made"] == len(fetcher.calls) < 40
    assert clock.elapsed + fetcher.timeout_seconds + 5 <= 60
    assert clock.elapsed == (len(fetcher.calls) - 1) * fbb.DEFAULT_MIN_INTERVAL_SECONDS
    assert result["symbols_done"] == len(fetcher.calls)


def test_retry_after_and_zero_remaining_stop_without_waiting_out_profile(tmp_path):
    clock, fetcher = Clock(), Fetcher(meta={"retry_after_seconds": 3600, "ratelimit_remaining": 0})
    result = run(tmp_path, fetcher, {"1101", "2330"}, clock)
    assert result["requests_made"] == 1 and result["symbols_done"] == 1
    assert result["stopped_reason"] == "provider_rate_limit_header" and clock.elapsed == 0


def test_shared_rolling_self_limit_survives_restart_and_account_callers_share_cap(tmp_path):
    clock = [10000.0]
    budget = fm.FinMindSharedRequestBudget(tmp_path, clock=lambda: clock[0])
    budget.acquire(broker=True)
    # Seed a near-full durable hour, then exercise actual reservations at both boundaries.
    state = json.loads(budget.path.read_text())
    state["events"] = [[clock[0], 1] for _ in range(2399)]
    budget.path.write_text(json.dumps(state))
    budget.acquire(broker=True)
    with pytest.raises(fm.FinMindQuotaError):
        fm.FinMindSharedRequestBudget(tmp_path, clock=lambda: clock[0]).acquire(broker=True)
    state = json.loads(budget.path.read_text())
    state["events"].extend([[clock[0], 0] for _ in range(3599)])
    budget.path.write_text(json.dumps(state))
    budget.acquire(broker=False)
    with pytest.raises(fm.FinMindQuotaError):
        budget.acquire(broker=False)
    clock[0] += 3601
    budget.acquire(broker=True)
    state = json.loads(budget.path.read_text())
    assert len(state["events"]) == 1 and budget.path.stat().st_size < 200000


def test_concurrent_reservations_never_overdraw_provider_remaining(tmp_path):
    budget = fm.FinMindSharedRequestBudget(tmp_path)
    budget.observe({"ratelimit_remaining": 3})
    def acquire(_):
        try:
            budget.acquire(broker=True)
            return True
        except fm.FinMindQuotaError:
            return False
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(acquire, range(12))) == 3
    assert len(json.loads(budget.path.read_text())["events"]) == 3


@pytest.mark.parametrize("http_code", [400, 200])
def test_provider_plan_message_is_recorded_without_token_tail_or_token(tmp_path, monkeypatch, http_code):
    body = json.dumps({"status": 400, "msg": f'Your level is sponsor, need sponsorpro; token_tail: 6789; {TOKEN}'}).encode()
    monkeypatch.setenv("FINMIND_API_TOKEN", TOKEN)
    def open_url(*args, **kw):
        if http_code == 400:
            raise urllib.error.HTTPError("https://api.finmindtrade.com/api/v4/taiwan_stock_trading_daily_report",
                                         400, "Bad Request", {}, io.BytesIO(body))
        class Response(io.BytesIO):
            status = 200
            headers = {}
        return Response(body)
    monkeypatch.setattr(fm, "open_external_url", open_url)
    result = run(tmp_path, fm.FinMindLiveFetcher(), {"1101", "2330"})
    assert result["status"] == "provider_refused"
    assert result["provider_reason_code"] == "credential_or_plan_rejected"
    assert "Your level is sponsor" in result["provider_msg"]
    text = (tmp_path / "receipts/tw_broker_whole_market" / f"date={DAY}.json").read_text()
    assert all(secret not in text for secret in (TOKEN, "token_tail", "6789"))
    assert len(result["provider_msg"]) <= 300


def test_actual_live_fetchers_share_ledger_and_respect_application_quota(tmp_path, monkeypatch):
    monkeypatch.setenv("FINMIND_API_TOKEN", TOKEN)
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path))
    calls = []
    def open_url(*args, **kw):
        calls.append(1)
        class Response(io.BytesIO):
            status = 200
            headers = {}
        return Response(b'{"status":402,"msg":"quota exceeded"}')
    monkeypatch.setattr(fm, "open_external_url", open_url)
    with pytest.raises(fm.FinMindQuotaError):
        fm.FinMindLiveFetcher().fetch_broker_report("2330", DAY)
    with pytest.raises(fm.FinMindQuotaError):
        fm.FinMindLiveFetcher().fetch_dataset("TaiwanStockPrice", symbol="2330")
    assert len(calls) == 1


def test_verified_98_percent_coverage_still_requests_every_traded_symbol(tmp_path, monkeypatch):
    monkeypatch.setattr(fbb, "MIN_STORED_SYMBOLS", 1000)
    expected = {str(1101 + i) for i in range(1100)}
    missing = set(sorted(expected)[:22])
    # No real sleeping; exercise >=1000-symbol readback through the existing persisted store.
    fetcher = Fetcher(empty=missing)
    result = fbb.run_whole_market_session(market_data_root=tmp_path, trade_date=DAY, fetcher=fetcher,
        expected_symbols=expected, now=lambda: NOW, monotonic=lambda: 0, sleep=lambda _: None)
    assert len(fetcher.calls) == 1100
    assert result["status"] == "complete" and result["coverage"]["missing_ratio"] == 0.02
    assert result["coverage"]["symbols_with_both_sides"] == 1078
    assert result["rows_by_side"] == {"buy": 1078, "sell": 1078}
    assert result["coverage"]["partition_verified"]


@pytest.mark.parametrize("stamp,allowed", [
    ("2026-11-30T22:00:00+00:00", True), ("2026-11-30T23:10:00+00:00", False),
    ("2026-11-30T23:25:00+00:00", False), ("2026-12-01T00:55:00+00:00", False),
    ("2026-12-01T05:30:00+00:00", True), ("2026-12-01T09:00:00+00:00", True),
])
def test_quiet_window_reserves_restore_budget(stamp, allowed):
    assert fbb.broker_collection_window_open(datetime.fromisoformat(stamp), 480 + 600) is allowed


def test_cursor_pruning_and_old_session_not_hidden_by_new_publication(tmp_path, monkeypatch):
    monkeypatch.setattr(fbb, "CURSOR_RETENTION_SESSIONS", 2)
    for day in ("2026-11-26", "2026-11-27", DAY):
        fbb._save_cursor(fbb._cursor_path(tmp_path, day), {"trade_date": day, "complete": False})
    assert len(list((tmp_path / "progress/tw_broker_whole_market").glob("*.json"))) == 2
    assert fbb.oldest_pending_broker_session(tmp_path, DAY) == "2026-11-27"
    assert fbb.broker_completion_due("2026-11-27").isoformat() == "2026-11-30T09:45:00+00:00"


def test_daily_acceptance_probe_is_read_only_and_never_repairs_or_fetches(tmp_path, monkeypatch):
    expected = {"1101", "2330"}
    assert run(tmp_path, Fetcher(), expected)["status"] == "complete"
    before = {p.relative_to(tmp_path): (p.stat().st_size, p.stat().st_mtime_ns) for p in tmp_path.rglob('*') if p.is_file()}
    def forbidden(*args, **kwargs):
        raise AssertionError("read-only probe attempted mutation or egress")
    monkeypatch.setattr(dbs, "keyed_dataset_store", forbidden)
    monkeypatch.setattr(fm, "open_external_url", forbidden)
    proof = fbb.verify_whole_market_session(tmp_path, DAY, expected_symbols=expected)
    assert proof["passed"] and proof["read_only"] and proof["requests_made"] == 0
    after = {p.relative_to(tmp_path): (p.stat().st_size, p.stat().st_mtime_ns) for p in tmp_path.rglob('*') if p.is_file()}
    assert after == before
    missing = tmp_path / 'absent'
    assert not fbb.verify_whole_market_session(missing, DAY, expected_symbols=expected)["passed"]
    assert not missing.exists()


def test_per_symbol_publication_observations_survive_retry(tmp_path):
    run(tmp_path, Fetcher(empty={"1101"}), {"1101", "2330"})
    clock = Clock()
    clock.elapsed = 3600
    run(tmp_path, Fetcher(), {"1101", "2330"}, clock)
    cursor = json.loads(fbb._cursor_path(tmp_path, DAY).read_text())
    assert cursor["first_observed_unix_by_symbol"] == {"2330": int(NOW.timestamp()) + 1, "1101": int(NOW.timestamp()) + 3600}
    assert cursor["last_empty_unix_by_symbol"]["1101"] == int(NOW.timestamp())


def test_evening_window_explicit_budget_and_manual_default(tmp_path):
    symbols = {str(1101 + i) for i in range(400)}
    default = run(tmp_path / "manual", Fetcher(), symbols)
    evening = run(tmp_path / "evening", Fetcher(), symbols, max_wall_seconds=2400)
    assert default["max_wall_seconds"] == 480
    assert default["status"] == "partial"
    assert evening["max_wall_seconds"] == 2400
    assert evening["status"] == "complete"
    capped = run(tmp_path / "cap", Fetcher(), {"1101", "2330"}, max_wall_seconds=999999)
    assert capped["max_wall_seconds"] == 2400


@pytest.mark.parametrize("complete", [False, True])
def test_prelease_probe_checks_real_persisted_coverage_without_writes(tmp_path, monkeypatch, complete):
    from scripts.tw_refresh_outcome_summary import broker_prelease_python
    from datetime import date
    expected = {"1101", "2330"}
    run(tmp_path, Fetcher(), expected, max_requests=2 if complete else 1)
    monkeypatch.setattr(fm, "latest_published_broker_session", lambda *a, **kw: date.fromisoformat(DAY))
    monkeypatch.setattr(fbb, "traded_share_symbols", lambda *a: expected)
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path))
    monkeypatch.setattr(fm.FinMindLiveFetcher, "fetch_broker_report", lambda *a: pytest.fail("provider request in prelease check"))
    before = {str(p): (p.stat().st_size, p.stat().st_mtime_ns) for p in tmp_path.rglob("*") if p.is_file()}
    with pytest.raises(SystemExit) as result:
        exec(compile(broker_prelease_python(), "<broker-prelease>", "exec"), {})
    assert result.value.code == (0 if complete else 1)
    after = {str(p): (p.stat().st_size, p.stat().st_mtime_ns) for p in tmp_path.rglob("*") if p.is_file()}
    assert before == after


# --- TW-BROKER-PER-SYMBOL-TIMEOUT-CONTINUE-20261210: one transient failure does not end the window ---

class FlakyFetcher(Fetcher):
    """Raises per-request errors from ``plan`` (request number -> exception); a failed request costs 30 s."""

    def __init__(self, clock, plan=None, always=None):
        super().__init__()
        self.clock, self.plan, self.always, self.n = clock, plan or {}, always, 0

    def fetch_broker_report(self, symbol, day):
        self.n += 1
        err = self.always or self.plan.get(self.n)
        if err is not None:
            self.calls.append((symbol, day))
            self.clock.elapsed += self.timeout_seconds
            raise err
        return super().fetch_broker_report(symbol, day)


def test_one_timeout_at_request_3_still_collects_other_199_symbols(tmp_path):
    symbols = {str(1000 + i) for i in range(200)}
    clock = Clock()
    fetcher = FlakyFetcher(clock, {3: fm.FinMindTransientError("FinMind connection error: timed out")})
    result = run(tmp_path, fetcher, symbols, clock, max_wall_seconds=2400, max_requests=2400)
    assert result["symbols_done"] == 200  # the skipped symbol is retried once at the end of the window
    assert result["status"] == "complete"
    assert result["transient_failures"] == 1 and result["transient_skipped"] == 0
    assert result["requests_made"] == 201 and len(fetcher.calls) == 201


def test_timeout_without_budget_for_retry_leaves_symbol_pending(tmp_path):
    clock = Clock()
    fetcher = FlakyFetcher(clock, {1: fm.FinMindTransientError("timed out")})
    result = run(tmp_path, fetcher, {"1101", "1102", "1103"}, clock, max_requests=3)
    assert result["status"] == "partial" and result["status"] != "provider_refused"
    assert result["symbols_done"] == 2 and result["transient_failures"] == 1
    assert result["transient_skipped"] == 1 and result["symbols_pending"] == 1
    cursor = json.loads((tmp_path / "progress/tw_broker_whole_market" / f"date={DAY}.json").read_text())
    assert "1101" not in cursor["attempted_symbols"]
    nxt = Fetcher()
    assert run(tmp_path, nxt, {"1101", "1102", "1103"})["status"] == "complete"
    assert [s for s, _ in nxt.calls] == ["1101"]


def test_outage_from_first_request_stops_at_the_bound(tmp_path):
    clock = Clock()
    fetcher = FlakyFetcher(clock, always=fm.FinMindTransientError("FinMind connection error: timed out"))
    result = run(tmp_path, fetcher, {str(1000 + i) for i in range(200)}, clock, max_wall_seconds=2400)
    bound = fbb.WHOLE_MARKET_MAX_CONSECUTIVE_TRANSIENT
    assert len(fetcher.calls) == bound == result["requests_made"] == result["transient_failures"]
    assert result["stopped_reason"] == "provider_transient_outage" and result["status"] == "partial"
    assert clock.elapsed == bound * 30 + (bound - 1) * fbb.DEFAULT_MIN_INTERVAL_SECONDS  # 156 s
    assert result["symbols_done"] == 0


@pytest.mark.parametrize("error,code", [
    (fm.FinMindCredentialError("HTTP 401", quota_meta={"http_status": 401}), "credential_or_plan_rejected"),
    (fm.FinMindCredentialError("HTTP 403", quota_meta={"http_status": 403}), "credential_or_plan_rejected"),
    (fm.FinMindQuotaError("HTTP 402", quota_meta={"http_status": 402}), "quota_exhausted"),
    (fm.FinMindQuotaError("HTTP 429", quota_meta={"http_status": 429}), "quota_exhausted"),
])
def test_credential_and_quota_refusals_still_stop_at_once(tmp_path, error, code):
    clock = Clock()
    fetcher = FlakyFetcher(clock, {1: error})
    result = run(tmp_path, fetcher, {"1101", "1102"}, clock)
    assert result["status"] == "provider_refused" and result["provider_reason_code"] == code
    assert len(fetcher.calls) == 1


def _real_fetcher_raising(monkeypatch, exc):
    def boom(*args, **kwargs):
        raise exc
    monkeypatch.setattr(fm, "open_external_url", boom)
    return Fetcher()


@pytest.mark.parametrize("exc", [
    urllib.error.URLError(TimeoutError("timed out")),                 # connect timeout
    TimeoutError("The read operation timed out"),                     # read timeout outside URLError
    ConnectionResetError(104, "Connection reset by peer"),
    urllib.error.HTTPError("http://x", 503, "unavailable", {}, io.BytesIO(b"{}")),
])
def test_transport_failures_classify_as_transient(monkeypatch, exc):
    fetcher = _real_fetcher_raising(monkeypatch, exc)
    with pytest.raises(fm.FinMindTransientError):
        fetcher._get_raw("https://api.finmindtrade.com/api/v4/data", token=TOKEN)


@pytest.mark.parametrize("code,cls", [(401, fm.FinMindCredentialError), (403, fm.FinMindCredentialError),
                                      (402, fm.FinMindQuotaError), (429, fm.FinMindQuotaError)])
def test_refusal_http_codes_are_not_transient(monkeypatch, code, cls):
    fetcher = _real_fetcher_raising(monkeypatch,
        urllib.error.HTTPError("http://x", code, "no", {}, io.BytesIO(b"{}")))
    with pytest.raises(cls) as caught:
        fetcher._get_raw("https://api.finmindtrade.com/api/v4/data", token=TOKEN)
    assert not isinstance(caught.value, fm.FinMindTransientError)


@pytest.mark.parametrize(
    ("case", "expected_rc", "expected_day", "expected_passed"),
    [
        ("sat_missing", 1, "2026-10-03", False),
        ("sat_complete", 0, "2026-10-03", True),
        ("older_partial", 1, "2026-10-02", False),
    ],
)
def test_prelease_probe_uses_governed_saturday_session_and_oldest_pending(
    tmp_path, monkeypatch, capsys, case, expected_rc, expected_day, expected_passed
):
    from scripts.tw_refresh_outcome_summary import broker_prelease_python
    from services.source_ingestion.chip_publication_schedule import make_calendar_session_day
    from services.source_ingestion.connectors import taiwan_official

    test_cal = {
        "coverage_start": "2026-10-01",
        "coverage_end": "2026-10-06",
        "holidays": {"2026-10-05": "test_holiday"},
        "trading_days": ["2026-10-01", "2026-10-02", "2026-10-03", "2026-10-06"],
    }
    expected = {"1101", "2330"}
    pinned_now = datetime(2026, 10, 5, 11, 30, tzinfo=timezone.utc)
    fri_reqs = 1 if case == "older_partial" else 2
    fbb.run_whole_market_session(
        market_data_root=tmp_path, trade_date="2026-10-02", fetcher=Fetcher(),
        expected_symbols=expected, now=lambda: datetime(2026, 10, 2, 12, 0, tzinfo=timezone.utc),
        monotonic=Clock().monotonic, sleep=Clock().sleep, max_requests=fri_reqs,
    )
    if case in ("sat_complete", "older_partial"):
        fbb.run_whole_market_session(
            market_data_root=tmp_path, trade_date="2026-10-03", fetcher=Fetcher(),
            is_session_day=make_calendar_session_day(test_cal["holidays"], test_cal["trading_days"]),
            expected_symbols=expected, now=lambda: datetime(2026, 10, 3, 12, 0, tzinfo=timezone.utc),
            monotonic=Clock().monotonic, sleep=Clock().sleep, max_requests=2,
        )

    real_latest = fm.latest_published_broker_session

    def _pinned_latest(_now, *, is_session_day=None, max_lookback_days=20):
        return real_latest(pinned_now, is_session_day=is_session_day, max_lookback_days=max_lookback_days)

    monkeypatch.setattr(taiwan_official, "governed_taiwan_calendar_evidence", lambda venue="TWSE", trade_date="": test_cal)
    monkeypatch.setattr(fm, "latest_published_broker_session", _pinned_latest)
    monkeypatch.setattr(fbb, "traded_share_symbols", lambda *a: expected)
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path))
    monkeypatch.setattr(fm.FinMindLiveFetcher, "fetch_broker_report", lambda *a: pytest.fail("provider request in prelease check"))

    before = {str(p): (p.stat().st_size, p.stat().st_mtime_ns) for p in tmp_path.rglob("*") if p.is_file()}
    capsys.readouterr()
    with pytest.raises(SystemExit) as result:
        exec(compile(broker_prelease_python(), "<broker-prelease>", "exec"), {})
    out = json.loads(capsys.readouterr().out.strip())
    assert result.value.code == expected_rc, out
    assert out["trade_date"] == expected_day and out["passed"] is expected_passed, out
    after = {str(p): (p.stat().st_size, p.stat().st_mtime_ns) for p in tmp_path.rglob("*") if p.is_file()}
    assert before == after


def test_whole_market_rejects_missing_or_stale_row_dates(tmp_path):
    """Codex2 R1 Finding 5: broker whole-market path must not treat missing/stale date rows as today's data."""
    class MissingDateFetcher(fm.FinMindLiveFetcher):
        def __init__(self, row_date):
            super().__init__()
            self.row_date = row_date
            self.calls = []

        def resolve_token(self):
            return TOKEN

        def fetch_broker_report(self, symbol, day):
            self.calls.append((symbol, day))
            buy_row = {"stock_id": symbol, "securities_trader": "甲", "buy": 1000, "sell": 0}
            sell_row = {"stock_id": symbol, "securities_trader": "乙", "buy": 0, "sell": 1000}
            if self.row_date is not None:
                buy_row["date"] = sell_row["date"] = self.row_date
            return {"status": 200, "data": [buy_row, sell_row]}, {"http_status": 200}

    for bad_date in (None, "2026-11-27"):
        root = tmp_path / ("missing" if bad_date is None else "stale")
        f1 = MissingDateFetcher(bad_date)
        r1 = run(root, f1, {"1101", "2330"}, max_requests=2)
        assert r1["status"] == "partial" and r1["symbols_done"] == 0, (bad_date, r1)
        f2 = MissingDateFetcher(bad_date)
        r2 = run(root, f2, {"1101", "2330"}, max_requests=2)
        assert r2["status"] != "already_complete" and len(f2.calls) == 2, (bad_date, r2)


def test_whole_market_rejects_suffix_date_alias_conflict_and_wrong_symbol(tmp_path):
    """Codex2 R2 Finding 4: reject trailing date garbage, date/mdate conflict, wrong symbol, and mixed batches."""
    class BadBatchFetcher(fm.FinMindLiveFetcher):
        def __init__(self, rows):
            super().__init__()
            self.rows = rows
            self.calls = []

        def resolve_token(self):
            return TOKEN

        def fetch_broker_report(self, symbol, day):
            self.calls.append((symbol, day))
            return {"status": 200, "data": self.rows}, {"http_status": 200}

    cases = [
        ("trailing_garbage", [{"stock_id": "2330", "date": f"{DAY}wrong", "securities_trader": "甲", "buy": 10, "sell": 0}]),
        ("alias_conflict", [{"stock_id": "2330", "date": DAY, "mdate": "2026-11-27", "securities_trader": "甲", "buy": 10, "sell": 0}]),
        ("wrong_symbol", [{"stock_id": "2317", "date": DAY, "securities_trader": "甲", "buy": 10, "sell": 0}]),
        ("mixed_corrupt", [
            {"stock_id": "2330", "date": DAY, "securities_trader": "甲", "buy": 10, "sell": 0},
            {"stock_id": "2330", "date": f"{DAY}wrong", "securities_trader": "乙", "buy": 0, "sell": 10},
        ]),
    ]
    for label, rows in cases:
        root = tmp_path / label
        f = BadBatchFetcher(rows)
        res = run(root, f, {"2330", "1101"}, max_requests=1, active_symbols=["2330.TW"])
        assert res["status"] == "partial" and res["symbols_done"] == 0, (label, res)


def test_storage_objects_parquet_rejects_bad_dates_alias_conflicts_and_mixed_rows(tmp_path):
    """Codex2 R3 Finding 5: real pyarrow 1000-symbol two-sided Parquet validates raw table before grouping."""
    import io
    import pyarrow as pa
    import pyarrow.parquet as pq

    syms = [f"{1100 + i}" for i in range(1000)]

    def _build_parquet(
        *,
        date_val: str = "2026-12-24",
        bad_last_date: str | None = None,
        mdate_col: bool = False,
        mdate_conflict: bool = False,
        data_id_col: bool = False,
        data_id_conflict: bool = False,
    ) -> bytes:
        n = len(syms) * 2
        stock_ids = [s for s in syms for _ in range(2)]
        dates = [date_val] * n
        if bad_last_date is not None:
            dates[-1] = bad_last_date
        cols: dict[str, Any] = {
            "date": dates,
            "stock_id": stock_ids,
            "securities_trader_id": ["B1", "B2"] * len(syms),
            "securities_trader": ["甲", "乙"] * len(syms),
            "buy": [1000, 0] * len(syms),
            "sell": [0, 1000] * len(syms),
        }
        if mdate_col:
            mdates = [date_val] * n
            if mdate_conflict:
                mdates[0] = "2026-12-23"
            cols["mdate"] = mdates
        if data_id_col:
            dids = list(stock_ids)
            if data_id_conflict:
                dids[0] = "9999"
            cols["data_id"] = dids
        buf = io.BytesIO()
        pq.write_table(pa.table(cols), buf)
        return buf.getvalue()

    class _ParquetFetcher(fm.FinMindLiveFetcher):
        def __init__(self, body: bytes):
            super().__init__()
            self.body = body
            self.calls = 0

        def resolve_token(self):
            return TOKEN

        def fetch_storage_objects_raw(self, dataset: str, trade_date: str):
            self.calls += 1
            return self.body, {"http_status": 200}

    expected = set(syms)
    bad_cases = (
        ("junk_date", _build_parquet(date_val="2026-12-24junk")),
        ("mdate_conflict", _build_parquet(mdate_col=True, mdate_conflict=True)),
        ("data_id_conflict", _build_parquet(data_id_col=True, data_id_conflict=True)),
        ("mixed_1223", _build_parquet(bad_last_date="2026-12-23")),
    )
    for label, raw_pq in bad_cases:
        root = tmp_path / label
        f1 = _ParquetFetcher(raw_pq)
        r1 = fbb.run_whole_market_session(
            market_data_root=root, trade_date="2026-12-24", fetcher=f1,
            expected_symbols=expected, storage_objects_enabled=True,
        )
        assert r1["status"] == "provider_refused", (label, r1)
        assert r1.get("partition_row_count", 0) == 0
        f2 = _ParquetFetcher(raw_pq)
        r2 = fbb.run_whole_market_session(
            market_data_root=root, trade_date="2026-12-24", fetcher=f2,
            expected_symbols=expected, storage_objects_enabled=True,
        )
        assert r2["status"] != "already_complete" and f2.calls == 1, (label, r2)

    # Valid 1000-symbol two-sided Parquet still writes 2000 rows and reports complete.
    ok_root = tmp_path / "valid_1000"
    ok_pq = _build_parquet(date_val="2026-12-24", mdate_col=True, data_id_col=True)
    ok_res = fbb.run_whole_market_session(
        market_data_root=ok_root, trade_date="2026-12-24", fetcher=_ParquetFetcher(ok_pq),
        expected_symbols=expected, storage_objects_enabled=True,
    )
    assert ok_res["status"] == "complete" and ok_res["rows"] == 2000, ok_res


def test_broker_row_without_a_stock_code_is_not_completion_evidence() -> None:
    from services.source_ingestion.connectors.finmind_taiwan import validate_broker_row_identity

    row = {"date": "2026-12-24", "buy": 1000, "sell": 1000}
    assert validate_broker_row_identity(row, expected_symbol="2330", expected_trade_date="2026-12-24") is None
    assert validate_broker_row_identity({**row, "stock_id": "2330"}, expected_symbol="2330") == ("2026-12-24", "2330")


class _RawBody(fm.FinMindLiveFetcher):
    """Real request building and JSON parsing; only the wire bytes are injected."""

    def __init__(self, duplicated):
        super().__init__()
        self.duplicated, self.calls = duplicated, 0

    def resolve_token(self):
        return TOKEN

    def _get_raw(self, url, *, token, max_bytes=None):
        self.calls += 1
        symbol = url.split("data_id=")[1].split("&")[0]
        fields = {"stock_id": ('"9999"', f'"{symbol}"'), "date": ('"2026-12-23"', '"2026-12-24"')}
        rows = []
        for buy, sell, trader in ((1000, 0, "a"), (0, 1000, "b")):
            parts = [f'"securities_trader": "{trader}"', f'"buy": {buy}', f'"sell": {sell}']
            for key, (other, wanted) in fields.items():
                stated = {None: (wanted,), "target_last": (other, wanted), "target_first": (wanted, other)}
                values = stated[self.duplicated[1] if self.duplicated and self.duplicated[0] == key else None]
                parts += [f'"{key}": {value}' for value in values]
            rows.append("{" + ", ".join(parts) + "}")
        return ('{"status": 200, "data": [' + ", ".join(rows) + "]}").encode(), {"http_status": 200}


@pytest.mark.parametrize("duplicated", [
    None, ("stock_id", "target_last"), ("stock_id", "target_first"), ("date", "target_last"), ("date", "target_first"),
])
def test_r10_duplicate_json_keys_are_never_stored_as_a_complete_market(tmp_path, monkeypatch, duplicated):
    monkeypatch.setattr(fbb, "MIN_STORED_SYMBOLS", 1000)
    now, symbols = datetime(2026, 12, 26, 12, 25, tzinfo=timezone.utc), {str(2000 + i) for i in range(1000)}
    clock = Clock()

    def collect(fetcher):
        return fbb.run_whole_market_session(
            market_data_root=tmp_path, trade_date="2026-12-24", fetcher=fetcher, expected_symbols=symbols,
            now=lambda: now, monotonic=clock.monotonic, sleep=clock.sleep, max_wall_seconds=2400)

    first = _RawBody(duplicated)
    result = collect(first)
    again = _RawBody(duplicated)
    second = collect(again)
    probe = fbb.verify_whole_market_session(tmp_path, "2026-12-24", expected_symbols=symbols)
    if duplicated is None:
        assert (result["status"], result["rows"], first.calls) == ("complete", 2000, 1000), result
        assert (second["status"], again.calls) == ("already_complete", 0), second
        assert probe["passed"], probe
    else:
        assert result["status"] != "complete" and result.get("partition_row_count", 0) == 0, result
        assert second["status"] != "already_complete" and not probe["passed"], (second, probe)
        assert 0 < first.calls <= 1000, first.calls


class _NestedBody(_RawBody):
    """The R10 wire body with an extra envelope field or nested ``raw_row``."""

    def __init__(self, envelope=None, nested=None):
        super().__init__(None)
        self.envelope, self.nested = envelope, nested

    def _get_raw(self, url, *, token, max_bytes=None):
        raw, meta = super()._get_raw(url, token=token, max_bytes=max_bytes)
        body = json.loads(raw)
        symbol = body["data"][0]["stock_id"]
        fill = lambda extra: {k: symbol if v == "same" else v for k, v in extra.items()}
        body.update(fill(self.envelope or {}))
        if self.nested:
            for row in body["data"]:
                row["raw_row"] = fill(self.nested)
        return json.dumps(body).encode(), meta


@pytest.mark.parametrize("kwargs,accepted", [
    ({"envelope": {"trade_date": "2026-12-24", "stock_id": "same"}}, True),
    ({"nested": {"date": "2026-12-24", "stock_id": "same"}}, True),
    ({"envelope": {"trade_date": "2026-12-23"}}, False),
    ({"envelope": {"stock_id": "9999"}}, False),
    ({"nested": {"date": "2026-12-23"}}, False),
    ({"nested": {"stock_id": "9999"}}, False),
    ({"nested": {"as_of_date": "2026-12-23"}}, False),
    ({"nested": {"event_time": "2026-12-23"}}, False),
    ({"nested": {"as_of_date": "2026-12-24"}}, True),
])
def test_r11_broker_outer_and_inner_identity_must_agree(tmp_path, monkeypatch, kwargs, accepted):
    monkeypatch.setattr(fbb, "MIN_STORED_SYMBOLS", 1000)
    now, symbols = datetime(2026, 12, 26, 12, 25, tzinfo=timezone.utc), {str(2000 + i) for i in range(1000)}
    clock = Clock()
    result = fbb.run_whole_market_session(
        market_data_root=tmp_path, trade_date="2026-12-24", fetcher=_NestedBody(**kwargs), expected_symbols=symbols,
        now=lambda: now, monotonic=clock.monotonic, sleep=clock.sleep, max_wall_seconds=2400)
    probe = fbb.verify_whole_market_session(tmp_path, "2026-12-24", expected_symbols=symbols)
    if accepted:
        assert (result["status"], result["rows"]) == ("complete", 2000), result
        assert probe["passed"], probe
    else:
        assert result["status"] != "complete" and result.get("partition_row_count", 0) == 0, result
        assert not probe["passed"], probe


def _enveloped(rows, shape):
    return {"data.results": {"data": {"results": rows}}, "results": {"results": rows},
            "items": {"items": rows}}[shape]


@pytest.mark.parametrize("shape", ["data.results", "results", "items"])
def test_every_adapter_envelope_form_stores_the_symbol(tmp_path, shape):
    class Enveloped(Fetcher):
        def fetch_broker_report(self, symbol, day):
            payload, meta = super().fetch_broker_report(symbol, day)
            return ({"status": 200, **_enveloped(payload["data"], shape)} if symbol == "1101" else payload), meta

    assert run(tmp_path, Enveloped(), {"1101", "2330"})["status"] == "complete"
    store = dbs.keyed_dataset_store(tmp_path, "tw_broker_top")
    assert "1101" in json.dumps(store.records(DAY))


@pytest.mark.parametrize("payload,done", [
    ({"data": {"results": []}}, True),
    ({"items": []}, True),
    ({"data": [], "results": [{"stock_id": "1101", "date": DAY}]}, False),
    ({"data": [], "rows": [{"stock_id": "1101"}]}, False),
])
def test_only_a_truly_empty_envelope_is_an_attempted_symbol(tmp_path, payload, done):
    class Empty(Fetcher):
        def fetch_broker_report(self, symbol, day):
            found, meta = super().fetch_broker_report(symbol, day)
            return ({"status": 200, **payload} if symbol == "1101" else found), meta

    result = run(tmp_path, Empty(), {"1101", "1102", "2330"})
    assert result["symbols_pending"] == (0 if done else 1)


@pytest.mark.parametrize("body", [{"status": 200, "error": "upstream unavailable"},
                                  {"status": 200, "date": 0, "data": []}])
def test_r14_error_body_leaves_the_symbol_pending_and_retried(tmp_path, monkeypatch, body):
    monkeypatch.setattr(fbb, "MIN_STORED_SYMBOLS", 1000)
    now, symbols = datetime(2026, 12, 26, 12, 25, tzinfo=timezone.utc), {str(2000 + i) for i in range(1001)}
    clock = Clock()

    class Errored(_RawBody):
        def _get_raw(self, url, *, token, max_bytes=None):
            raw, meta = super()._get_raw(url, token=token, max_bytes=max_bytes)
            if "data_id=2000&" in url:
                raw = json.dumps(body).encode()
            return raw, meta

    def collect(fetcher):
        return fbb.run_whole_market_session(
            market_data_root=tmp_path, trade_date="2026-12-24", fetcher=fetcher, expected_symbols=symbols,
            now=lambda: now, monotonic=clock.monotonic, sleep=clock.sleep, max_wall_seconds=2400)

    result = collect(Errored(None))
    again = Errored(None)
    second = collect(again)
    assert result["status"] != "complete" and result["symbols_pending"] == 1, result
    assert second["status"] != "already_complete" and again.calls > 0, second
    assert not fbb.verify_whole_market_session(tmp_path, "2026-12-24", expected_symbols=symbols)["passed"]


def test_r14_adapter_refuses_two_filled_containers():
    rows = [{"date": "2026-12-24", "stock_id": "2330", "securities_trader": "a", "buy": 1000, "sell": 0}]
    other = [{**rows[0], "date": "2026-12-23", "stock_id": "9999"}]
    adapter = fm.FinMindTaiwanBrokerDailyReportAdapter()
    kwargs = {"symbol": "2330", "trade_date": "2026-12-24"}
    assert adapter.records_from_daily_report_payload({"status": 200, "data": rows}, **kwargs)
    assert not adapter.records_from_daily_report_payload({"status": 200, "data": rows, "items": other}, **kwargs)


@pytest.mark.parametrize("raw_row", [
    {"status": 500, "error": "upstream unavailable"},
    {"data": [{"stock_id": "2000", "date": "2026-12-24"}]},
    "upstream unavailable",
])
def test_nested_wrapper_errors_are_never_an_empty_day(raw_row):
    assert fm.broker_payload_rows({"status": 200, "data": [], "raw_row": raw_row}) is None
    row = {"stock_id": "2000", "date": "2026-12-24", "raw_row": raw_row}
    assert fm.validate_broker_row_identity(row, expected_trade_date="2026-12-24") is None


def test_parquet_nested_wrapper_is_judged_before_aggregation_drops_it():
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    import io

    from services.source_ingestion import finmind_broker_backfill as backfill

    def body(wrapper):
        sink = io.BytesIO()
        pq.write_table(pa.Table.from_pylist([{
            "date": "2026-06-08", "stock_id": "2000", "securities_trader": "a", "securities_trader_id": "1",
            "price": 10.0, "buy": 1000, "sell": 0, "raw_row": wrapper}]), sink)
        return sink.getvalue()

    with pytest.raises(backfill.FinMindFetchError, match="nested row"):
        backfill.aggregate_branch_rows(body({"date": "2026-06-05", "stock_id": "9999"}),
                                                 expected_trade_date="2026-06-08")


_R16_ROW_FAULTS = [
    {"status": 500, "error": "upstream unavailable"}, {"msg": "upstream unavailable"}, {"errors": ["x"]},
    {"data": [{"stock_id": "9999", "date": "2026-06-05"}]}, {"results": [{"stock_id": "9999"}]}, {"items": []},
]


@pytest.mark.parametrize("fault", _R16_ROW_FAULTS)
def test_r16_a_broker_row_with_an_error_or_its_own_rows_leaves_the_symbol_pending(tmp_path, fault):
    class Errored(Fetcher):
        def fetch_broker_report(self, symbol, day):
            payload, meta = super().fetch_broker_report(symbol, day)
            if symbol == "2330":
                payload["data"][0].update(fault)
            return payload, meta

    result = run(tmp_path, Errored(), {"1101", "2330"})
    assert result["status"] != "complete" and result["symbols_pending"] == 1, result
    again = Errored()
    assert run(tmp_path, again, {"1101", "2330"})["status"] != "already_complete" and again.calls


@pytest.mark.parametrize("column,value", [
    ("status", 500), ("error", "upstream unavailable"), ("data", [{"stock_id": "9999"}]),
])
def test_r16_parquet_row_errors_are_judged_before_aggregation_drops_them(column, value):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    import io

    sink = io.BytesIO()
    pq.write_table(pa.Table.from_pylist([{
        "date": "2026-06-08", "stock_id": "2000", "securities_trader": "a", "securities_trader_id": "1",
        "price": 10.0, "buy": 1000, "sell": 0, column: value}]), sink)
    with pytest.raises(fbb.FinMindFetchError, match="error or container column"):
        fbb.aggregate_branch_rows(sink.getvalue(), expected_trade_date="2026-06-08")


_R17_ROW = {"date": "2026-12-24", "stock_id": "2330", "securities_trader": "a", "buy": 1000, "sell": 0}


@pytest.mark.parametrize("body", [
    *({"status": 200, key: value, "data": []} for key in ("date", "trade_date", "data_id", "stock_id")
      for value in (0, False)),
    {"status": 200, "data": [], "raw_row": {"date": 0}},
    *({"status": 200, **extra, "data": [_R17_ROW]} for extra in (
        {"trade_date": 0}, {"date": False}, {"raw_row": {"date": 0}}, {"data_id": 0})),
    *({"status": 200, "data": [{**_R17_ROW, **extra}]} for extra in (
        {"data_id": 0}, {"data_id": False}, {"symbol": "0"}, {"raw_row": {"data_id": 0}},
        {"trade_date": 0}, {"raw_row": {"msg": 0}})),
])
def test_r17_zero_or_false_identity_is_a_broken_value_not_a_missing_one(body):
    assert not fm.FinMindTaiwanBrokerDailyReportAdapter().records_from_daily_report_payload(
        body, symbol="2330", trade_date="2026-12-24")
    rows = fm.broker_payload_rows(body)
    refused = fm.broker_envelope_conflicts(body, symbol="2330", trade_date="2026-12-24") or rows is None or (
        bool(rows) and any(fm.validate_broker_row_identity(
            r, expected_symbol="2330", expected_trade_date="2026-12-24") is None for r in rows))
    assert refused


@pytest.mark.parametrize("column", ["data_id", "stock_code"])
def test_r17_parquet_zero_symbol_alias_is_refused(column):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    import io

    sink = io.BytesIO()
    pq.write_table(pa.Table.from_pylist([{**_R17_ROW, "securities_trader_id": "1", "price": 10.0, column: 0}]), sink)
    with pytest.raises(fbb.FinMindFetchError, match="symbol"):
        fbb.aggregate_branch_rows(sink.getvalue(), expected_trade_date="2026-12-24")


@pytest.mark.parametrize("value", [False, True])
def test_r18_parquet_boolean_symbol_is_refused_before_the_string_cast(value):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    buffer = io.BytesIO()
    pq.write_table(pa.table({"date": ["2026-12-24"], "stock_id": [value], "securities_trader_id": ["1001"],
                             "buy": [1], "sell": [0]}), buffer)
    with pytest.raises(fbb.FinMindFetchError, match="invalid symbol"):
        fbb.aggregate_branch_rows(buffer.getvalue(), expected_trade_date="2026-12-24")


@pytest.mark.parametrize("body,complete,latest,pending", [
    ("2026-12-24", False, "2026-12-28", "2026-12-24"),
    ("2026-12-20", False, "2026-12-28", "2026-12-24"),  # a body naming a Sunday never becomes the target
    ("2026-12-23", True, "2026-12-28", "2026-12-24"),  # "complete" for another session proves nothing
    ("2026-12-24", True, "2026-12-28", "2026-12-28"),
])
def test_r18_pending_session_is_named_by_its_cursor_file(tmp_path, body, complete, latest, pending):
    path = fbb._cursor_path(tmp_path, "2026-12-24")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"trade_date": body, "complete": complete}))
    assert fbb.oldest_pending_broker_session(tmp_path, latest) == pending


@pytest.mark.parametrize("damaged", ["cursor", "receipt"])
def test_r19_evidence_naming_another_session_is_rebuilt_without_requests(tmp_path, monkeypatch, damaged):
    monkeypatch.setattr(fbb, "MIN_STORED_SYMBOLS", 1000)
    now, symbols = datetime(2026, 12, 26, 12, 25, tzinfo=timezone.utc), {str(2000 + i) for i in range(1000)}
    clock = Clock()

    def collect(fetcher, bulk=False):
        return fbb.run_whole_market_session(
            market_data_root=tmp_path, trade_date="2026-12-24", fetcher=fetcher, expected_symbols=symbols,
            now=lambda: now, monotonic=clock.monotonic, sleep=clock.sleep, max_wall_seconds=2400,
            storage_objects_enabled=bulk)

    assert collect(_RawBody(None))["status"] == "complete"
    path = (fbb._cursor_path if damaged == "cursor" else fbb._receipt_path)(tmp_path, "2026-12-24")
    body = json.loads(path.read_text())
    path.write_text(json.dumps({**body, "trade_date": "2026-12-23"}))
    for _ in range(2):
        again = _RawBody(None)
        result = collect(again, bulk=damaged == "receipt")
        assert (result["status"], result["trade_date"], again.calls) == ("already_complete", "2026-12-24", 0)
    if damaged == "cursor":
        assert fbb.verify_whole_market_session(tmp_path, "2026-12-24", expected_symbols=symbols)["passed"]
    else:
        assert fbb.read_whole_market_receipt(tmp_path, "2026-12-24")["trade_date"] == "2026-12-24"


@pytest.mark.parametrize("column,value,accepted", [
    ("as_of_date", "2026-12-23", False), ("event_time", "2026-12-23T00:00:00Z", False),
    ("price_date", "2026-12-23", False), ("資料日期", "2026-12-23", False),
    ("as_of_date", "2026-12-24", True), ("event_time", "2026-12-24T00:00:00Z", True),
])
def test_r20_parquet_checks_every_date_column_the_readback_reads(column, value, accepted):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    import io

    row = {"stock_id": "2330", "date": "2026-12-24", "securities_trader": "A", "buy": 1, "sell": 0, column: value}
    sink = io.BytesIO()
    pq.write_table(pa.Table.from_pylist([row]), sink)
    if accepted:
        assert fbb.aggregate_branch_rows(sink.getvalue(), expected_trade_date="2026-12-24")
    else:
        with pytest.raises(fbb.FinMindFetchError, match="dates"):
            fbb.aggregate_branch_rows(sink.getvalue(), expected_trade_date="2026-12-24")


@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.parametrize("day,why", [
    ("2026-12-25", "not a trading session"),
    ("2026-12-26", "not a trading session"),
    ("2026-12-29", "not yet published"),
    ("2026/12/24", "invalid trade date"),
])
def test_r21_a_date_without_a_broker_report_costs_no_request_and_is_never_complete(
    tmp_path, bulk: bool, day: str, why: str
) -> None:
    now = datetime(2026, 12, 28, 13, 0, tzinfo=timezone.utc)  # 21:00 Taipei
    receipt = fbb.run_whole_market_session(
        market_data_root=tmp_path, trade_date=day, fetcher=object(), expected_symbols={"2330"},
        storage_objects_enabled=bulk, now=lambda: now)

    assert (receipt["status"], receipt["requests_made"]) == ("failed", 0) and why in receipt["reason"]
    assert not list(tmp_path.rglob("*"))
    if day != "2026/12/24":
        proof = fbb.verify_whole_market_session(tmp_path, day, expected_symbols={"2330"}, now=now)
        assert proof["passed"] is False and why in proof["reason"]


@pytest.mark.parametrize("day", ["2026-12-24", "2026-12-28"])
def test_r21_a_published_trading_date_is_accepted(day: str) -> None:
    assert fbb.broker_trade_date_error(day, datetime(2026, 12, 28, 13, 0, tzinfo=timezone.utc)) is None


@pytest.mark.parametrize("field", ["source_id_date", "connector_id", "event_time"])
def test_r23_stored_identity_conflict_is_not_complete_and_is_fetched_again(tmp_path, monkeypatch, field):
    owner = fm.FinMindTaiwanBrokerDailyReportAdapter
    real, tampered = owner.compact_keyed_records, []

    def tamper_first(self, *args, **kwargs):
        records = real(self, *args, **kwargs)
        if not tampered:
            buy = next(r for r in records if ":buy:" in r["source_id"])
            if field == "source_id_date":
                buy["source_id"] = buy["source_id"].replace(DAY, "2026-11-27")
            elif field == "connector_id":
                buy["connector_id"] = "tw-other"
            else:
                buy["metadata"]["event_time"] = "2026-11-27T00:00:00+08:00"
            tampered.append(buy)
        return records

    monkeypatch.setattr(owner, "compact_keyed_records", tamper_first)
    result = run(tmp_path, Fetcher(), {"1101", "2330"})
    assert tampered and result["status"] != "complete", result
    check = fbb.verify_whole_market_session(tmp_path, DAY, expected_symbols={"1101", "2330"}, now=NOW)
    assert not check["passed"] and check["coverage"]["identity_conflict_count"] == 1, check
    again = Fetcher()
    repaired = run(tmp_path, again, {"1101", "2330"})
    assert repaired["status"] == "complete" and len(again.calls) == 1, repaired
    check = fbb.verify_whole_market_session(tmp_path, DAY, expected_symbols={"1101", "2330"}, now=NOW)
    assert check["passed"] and check["coverage"]["identity_conflict_count"] == 0, check
    last = Fetcher()
    assert run(tmp_path, last, {"1101", "2330"})["status"] == "already_complete" and not last.calls


def _swap_symbols(records):
    for record in records:
        row = record["metadata"]["normalized_row"]
        row["symbol_canonical"] = {"1101": "2330", "2330": "1101"}[row["symbol"]]


def _extra_alias(records):
    for record in records:
        if record["metadata"]["normalized_row"]["symbol"] == "1101":
            record["metadata"]["normalized_row"]["stock_id"] = "2330"


def _wrong_rank(records):
    record = next(r for r in records if ":buy:" in r["source_id"])
    record["source_id"] = record["source_id"].rsplit(":", 1)[0] + ":9999"


@pytest.mark.parametrize("tamper", [_swap_symbols, _extra_alias, _wrong_rank])
def test_r24_stored_key_must_be_the_one_the_id_names(tmp_path, tamper):
    from services.source_ingestion.daily_bars_store import keyed_dataset_store

    symbols = {"1101", "2330"}
    assert run(tmp_path, Fetcher(), symbols)["status"] == "complete"
    store = keyed_dataset_store(tmp_path, "tw_broker_top")
    records = store.records(DAY)
    tamper(records)
    store.delete_partition(DAY)
    store.write_records(records, ingest_run_id="tampered")
    check = fbb.verify_whole_market_session(tmp_path, DAY, expected_symbols=symbols, now=NOW)
    assert not check["passed"] and check["coverage"]["identity_conflict_count"], check
    again = Fetcher()
    assert run(tmp_path, again, symbols)["status"] == "complete" and again.calls
    assert fbb.verify_whole_market_session(tmp_path, DAY, expected_symbols=symbols, now=NOW)["passed"]
    last = Fetcher()
    assert run(tmp_path, last, symbols)["status"] == "already_complete" and not last.calls


def test_r25_padded_partition_keeps_every_committed_row_until_complete(tmp_path, monkeypatch):
    monkeypatch.setattr(fbb, "MIN_STORED_SYMBOLS", 1000)
    symbols = {str(1101 + i) for i in range(1001)}
    clock = Clock()
    for _ in range(5):
        run(tmp_path, Fetcher(), symbols, clock, max_requests=250)
    part, = (tmp_path / "keyed" / "tw_broker_top" / f"date={DAY}").iterdir()
    part.write_bytes(part.read_bytes() + b"\0")  # same content, a size the manifest no longer proves
    again = Fetcher()
    result = run(tmp_path, again, symbols)
    assert result["status"] == "already_complete" and not again.calls, result
    assert result["partition_row_count"] == 2002 and result["coverage"]["missing_count"] == 0


def test_r25_unrecoverable_partition_refetches_every_lost_symbol(tmp_path, monkeypatch):
    monkeypatch.setattr(fbb, "MIN_STORED_SYMBOLS", 2)
    symbols = {str(1101 + i) for i in range(101)}
    assert run(tmp_path, Fetcher(), symbols)["status"] == "complete"
    part, = (tmp_path / "keyed" / "tw_broker_top" / f"date={DAY}").iterdir()
    damaged = part.read_bytes()[:40]
    part.write_bytes(damaged)
    kept = tmp_path / "keyed" / "tw_broker_top" / fbb.DAMAGED_DIR / f"date={DAY}"
    first = Fetcher()
    partial = run(tmp_path, first, symbols, max_requests=100)
    assert partial["status"] == "partial" and (kept / part.name).read_bytes() == damaged, partial
    rest = Fetcher()
    done = run(tmp_path, rest, symbols)
    assert done["status"] == "complete" and done["coverage"]["missing_count"] == 0, done
    assert {s for s, _ in first.calls + rest.calls} == symbols and not kept.exists()
    last = Fetcher()
    assert run(tmp_path, last, symbols)["status"] == "already_complete" and not last.calls


def _r25_buy(records):
    return next(r for r in records if r["source_id"].startswith("finmind-broker-top:1101:") and ":buy:" in r["source_id"])


def _r25_alias(value):
    def tamper(records):
        _r25_buy(records)["metadata"]["normalized_row"]["symbol_canonical"] = value
    return tamper


def _r25_rank(value):
    def tamper(records):
        record = _r25_buy(records)
        record["source_id"] = record["source_id"].rsplit(":", 1)[0] + f":{value}"
    return tamper


def _r25_dataset(records):
    _r25_buy(records)["metadata"]["dataset"] = "tw_other"


def _r25_side(records):
    record = _r25_buy(records)
    record["source_id"] = record["source_id"].replace(":buy:", ":ask:")
    record["metadata"]["normalized_row"]["side"] = "ask"


def _r25_both_suffixed(records):
    for record in records:
        if record["source_id"].startswith("finmind-broker-top:1101:"):
            record["source_id"] = record["source_id"].replace(":1101:", ":1101.TW:")
            record["metadata"]["normalized_row"]["symbol"] = "1101.TW"


@pytest.mark.parametrize("tamper", [
    _r25_alias("1101.TW"), _r25_alias("  "), _r25_rank("X"), _r25_rank("1.0"), _r25_rank("Z" * 16),
    _r25_dataset, _r25_side, _r25_both_suffixed,
])
def test_r25_stored_row_the_writer_would_not_key_is_replaced(tmp_path, tamper):
    from services.source_ingestion.daily_bars_store import keyed_dataset_store

    symbols = {"1101", "2330"}
    assert run(tmp_path, Fetcher(), symbols)["status"] == "complete"
    store = keyed_dataset_store(tmp_path, "tw_broker_top")
    records = store.records(DAY)
    tamper(records)
    store.delete_partition(DAY)
    store.write_records(records, ingest_run_id="tampered")
    assert not fbb.verify_whole_market_session(tmp_path, DAY, expected_symbols=symbols, now=NOW)["passed"]
    again = Fetcher()
    repaired = run(tmp_path, again, symbols)
    assert repaired["status"] == "complete" and [s for s, _ in again.calls] == ["1101"], repaired
    assert repaired["partition_row_count"] == 4
    last = Fetcher()
    assert run(tmp_path, last, symbols)["status"] == "already_complete" and not last.calls


def test_r25_adapter_hash_form_is_an_accepted_identity(tmp_path):
    adapter = fm.FinMindTaiwanBrokerDailyReportAdapter()
    record, = adapter.records_from_daily_report_payload(
        [{"stock_id": "1101", "date": DAY, "securities_trader": "甲", "buy": 1000, "sell": 0}])
    from services.source_ingestion.market_data_storage import _compact_keyed_record

    stored = _compact_keyed_record(record, "tw_broker_top")
    assert fm.broker_stored_row_error(stored, DAY) is None


@pytest.mark.parametrize("sent,counted", [(False, 0), (True, 1)])
def test_r25_whole_day_route_counts_only_requests_that_left(tmp_path, sent, counted):
    class Refusing(Fetcher):
        def fetch_storage_objects_raw(self, *args):
            raise fm.FinMindQuotaError("quota", request_sent=sent)

    receipt = fbb.run_whole_market_session(market_data_root=tmp_path, trade_date=DAY, fetcher=Refusing(),
        expected_symbols={"1101"}, storage_objects_enabled=True, now=lambda: NOW)
    assert receipt["requests_made"] == counted, receipt


# --- TW-BROKER-PER-SYMBOL-REJECTED-AS-EMPTY-20261231: a refused answer is not an empty publication ---

def _row(symbol, **changes):
    return {"stock_id": symbol, "date": DAY, "securities_trader": "甲", "buy": 1000, "sell": 0, **changes}


def _two_sided(symbol):
    return [_row(symbol), _row(symbol, securities_trader="乙", buy=0, sell=1000)]


class ShapedFetcher(Fetcher):
    """Answers the symbols in ``shapes`` with the given body; the others get a valid two-sided report."""

    def __init__(self, shapes):
        super().__init__()
        self.shapes = shapes

    def fetch_broker_report(self, symbol, day):
        payload, meta = super().fetch_broker_report(symbol, day)
        if symbol in self.shapes:
            payload = self.shapes[symbol](symbol)
        return payload, meta


REFUSED_SHAPES = {
    "no_container": ("unreadable", lambda s: {"status": 200}),
    "extra_field": ("unreadable", lambda s: {"status": 200, "extra": 1, "data": _two_sided(s)}),
    "error_field": ("unreadable", lambda s: {"status": 200, "error": "x", "data": []}),
    "error_status": ("unreadable", lambda s: {"status": 500, "data": []}),
    "two_containers": ("unreadable", lambda s: {"data": _two_sided(s), "results": _two_sided(s)}),
    "wrong_date": ("identity_rejected", lambda s: {"data": [_row(s, date="2026-11-27")]}),
    "wrong_symbol": ("identity_rejected", lambda s: {"data": _two_sided("9999")}),
    "no_symbol": ("identity_rejected", lambda s: {"data": [{k: v for k, v in _row(s).items() if k != "stock_id"}]}),
    "empty_for_other_date": ("identity_rejected", lambda s: {"date": "2026-11-27", "data": []}),
    "partly_invalid": ("identity_rejected", lambda s: {"data": [*_two_sided(s), _row(s, date="2026-11-27")]}),
    "no_broker_name": ("unranked", lambda s: {"data": [_row(s, securities_trader="")]}),
    "no_net_side": ("unranked", lambda s: {"data": [_row(s, sell=1000)]}),
}


def _cursor(root):
    return json.loads(fbb._cursor_path(root, DAY).read_text())


@pytest.mark.parametrize("case", REFUSED_SHAPES)
def test_refused_answer_stays_pending_without_an_empty_observation(tmp_path, case):
    kind, shape = REFUSED_SHAPES[case]
    symbols = {"1101", "1102", "2330"}
    result = run(tmp_path, ShapedFetcher({"1101": shape}), symbols)
    assert result["response_outcomes"] == {
        "stored": 2, "not_written": 0, "empty": 0, "unreadable": 0, "identity_rejected": 0, "unranked": 0, kind: 1}
    assert result["status"] == "partial" and result["stopped_reason"] == "window_exhausted"
    assert result["symbols_done"] == 2 and result["symbols_pending"] == 1
    assert result["last_empty_at"] is None
    cursor = _cursor(tmp_path)
    assert cursor["attempted_symbols"] == ["1102", "2330"] and not cursor["complete"]
    assert not cursor.get("last_empty_unix_by_symbol")
    # A restart asks only for the refused symbol; the stored peers are neither refetched nor duplicated.
    again = Fetcher()
    result = run(tmp_path, again, symbols)
    assert again.calls == [("1101", DAY)] and result["status"] == "complete"
    assert result["rows_by_side"] == {"buy": 3, "sell": 3} and result["partition_row_count"] == 6
    assert result["response_outcomes"]["stored"] == 1


def test_refused_retry_keeps_the_earlier_legitimate_empty_observation(tmp_path):
    symbols = {"1101", "2330"}
    first = run(tmp_path, Fetcher(empty={"1101"}), symbols)
    assert first["response_outcomes"]["empty"] == 1 and first["last_empty_at"] == NOW.isoformat()
    observed = _cursor(tmp_path)["last_empty_unix_by_symbol"]
    clock = Clock()
    clock.elapsed = 3600
    result = run(tmp_path, ShapedFetcher({"1101": REFUSED_SHAPES["extra_field"][1]}), symbols, clock)
    assert result["response_outcomes"]["unreadable"] == 1 and result["response_outcomes"]["empty"] == 0
    assert result["last_empty_at"] == NOW.isoformat()
    assert _cursor(tmp_path)["last_empty_unix_by_symbol"] == observed


def _failing_writes(monkeypatch, failing):
    """Raise OSError on the numbered keyed writes (1-based) in ``failing``."""
    cls = fbb._broker_store_class()
    real, calls = cls.write_records, []

    def write(self, records, **kwargs):
        calls.append(1)
        if len(calls) in failing:
            raise OSError("disk full")
        return real(self, records, **kwargs)

    monkeypatch.setattr(cls, "write_records", write)
    monkeypatch.setattr(fbb, "_broker_store_class", lambda: cls)


def _written(result):
    return result["response_outcomes"]["stored"], result["response_outcomes"]["not_written"]


@pytest.mark.parametrize("count,failing,first,rows,refetched", [
    (2, {1, 2}, (0, 2), 0, 2),        # every write of the window fails
    (101, {2}, (100, 1), 200, 1),     # only the last batch fails
    (101, {1}, (100, 0), 200, 1),     # the first batch fails once and its retry writes it, counted once
])
def test_stored_counts_only_symbols_the_checkpoint_wrote(
        tmp_path, monkeypatch, count, failing, first, rows, refetched):
    symbols = {str(1000 + i) for i in range(count)}
    with monkeypatch.context() as patch:
        _failing_writes(patch, failing)
        result = run(tmp_path, Fetcher(), symbols)
    assert result["status"] == "failed" and _written(result) == first
    assert result["partition_row_count"] == rows
    assert fbb.read_whole_market_receipt(tmp_path, DAY)["response_outcomes"] == result["response_outcomes"]
    again = Fetcher()
    result = run(tmp_path, again, symbols)
    assert len(again.calls) == refetched and _written(result) == (refetched, 0)
    assert result["status"] == "complete" and result["partition_row_count"] == 2 * count


def test_a_cursor_failure_after_the_write_does_not_count_the_batch_twice(tmp_path, monkeypatch):
    real, calls = fbb._save_cursor, []

    def save(path, cursor):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("disk full")
        real(path, cursor)

    monkeypatch.setattr(fbb, "_save_cursor", save)
    result = run(tmp_path, Fetcher(), {str(1000 + i) for i in range(101)})
    assert result["status"] == "failed" and _written(result) == (100, 0)


def test_rows_kept_out_of_a_preserved_partition_are_not_reported_stored(tmp_path):
    symbols = {"1101", "2330"}
    assert _written(run(tmp_path, Fetcher(), symbols)) == (2, 0)
    store = fbb._broker_top_store(tmp_path)
    manifest = store.read_manifest(DAY)
    store._write_manifest_atomic(DAY, {**manifest, "key_version": "older"})
    result = run(tmp_path, Fetcher(), symbols)
    assert _written(result) == (0, 2) and result["partition_row_count"] == 0
