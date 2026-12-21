"""K2: newest-first resumable backfill, 4,500/h limiter, coverage (SD §4)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from services.source_ingestion.connectors.finmind_taiwan import (
    FinMindCredentialError,
    FinMindQuotaError,
    KBarHourlyBudget,
)
from services.source_ingestion.intraday_backfill import (
    DEFAULT_HISTORY_DAYS,
    DEFAULT_UNIVERSE_SIZE,
    coverage_report,
    governed_trading_days,
    run_backfill,
)
from services.source_ingestion.intraday_store import IntradayStore

GB = 1024**3
DAYS = [date(2026, 11, 10), date(2026, 11, 9), date(2026, 11, 6)]  # intentionally any order


def _rows(symbol, day, n=271, close=100.0):
    start = datetime.fromisoformat(f"{day}T09:00:00")
    return [{"date": day, "minute": (start + timedelta(minutes=i)).strftime("%H:%M:%S"), "stock_id": symbol,
             "open": 100.0, "high": 101.0, "low": 99.0, "close": close, "volume": 5} for i in range(n)]


class FakeFetcher:
    def __init__(self, *, fail=None, empty=(), rows=None):
        self.calls = []
        self.fail = fail or {}
        self.empty = set(empty)
        self.rows = rows or {}

    def fetch_kbar(self, symbol, day):
        self.calls.append((symbol, day))
        if (symbol, day) in self.fail:
            raise self.fail[(symbol, day)]
        if (symbol, day) in self.empty:
            data = []
        else:
            data = self.rows.get((symbol, day)) or _rows(symbol, day)
        return {"data": data}, {"fetched_at": f"{day}T08:30:00Z", "request_url": "https://x?token=SECRET"}


def _store(tmp_path, free=1000 * GB):
    return IntradayStore(tmp_path, usage_fn=lambda p: SimpleNamespace(free=free))


def _run(store, fetcher, symbols=("2330", "2317"), **kw):
    kw.setdefault("budget", KBarHourlyBudget(4500, clock=lambda: 0))
    kw.setdefault("trading_days", DAYS)
    return run_backfill(store, fetcher, list(symbols), end_date=date(2026, 11, 10),
                        is_trading_day=lambda d: True, **kw)


def test_defaults_match_contract():
    assert DEFAULT_UNIVERSE_SIZE == 200 and DEFAULT_HISTORY_DAYS == 730
    assert KBarHourlyBudget().limit == 4500


def test_newest_first_complete_271_bar_sessions_and_raw_persisted(tmp_path):
    store, fetcher = _store(tmp_path), FakeFetcher()
    report = _run(store, fetcher)
    assert report.status == "completed" and report.requests == 6 and report.written == 6
    assert [d for _, d in fetcher.calls] == ["2026-11-10"] * 2 + ["2026-11-09"] * 2 + ["2026-11-06"] * 2
    assert len(store.read_rows("2330", "2026-11-10")) == 271
    raw = store.raw_path("2330", "2026-11-10")
    assert raw.exists()
    assert "SECRET" not in raw.read_bytes().decode("latin1")


def test_rerun_is_noop_zero_requests(tmp_path):
    store = _store(tmp_path)
    _run(store, FakeFetcher())
    again = FakeFetcher()
    report = _run(store, again)
    assert again.calls == [] and report.requests == 0 and report.skipped_already_complete == 6


def test_resume_after_max_requests_continues_oldest_side(tmp_path):
    store = _store(tmp_path)
    first = _run(store, FakeFetcher(), max_requests=3)
    assert first.status == "max_requests_reached" and first.requests == 3
    second_fetcher = FakeFetcher()
    second = _run(store, second_fetcher)
    assert second.status == "completed" and len(second_fetcher.calls) == 3
    assert ("2330", "2026-11-10") not in second_fetcher.calls or ("2317", "2026-11-10") not in second_fetcher.calls


def test_hourly_limit_stops_and_reports_resume(tmp_path):
    store, fetcher = _store(tmp_path), FakeFetcher()
    report = _run(store, fetcher, budget=KBarHourlyBudget(4, clock=lambda: 0))
    assert report.status == "budget_exhausted" and len(fetcher.calls) == 4
    assert report.resume_after_seconds > 0 and report.budget["limit_per_hour"] == 4


def test_quota_402_stops_without_retry(tmp_path):
    store = _store(tmp_path)
    fetcher = FakeFetcher(fail={("2317", "2026-11-10"): FinMindQuotaError("402")})
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    report = _run(store, fetcher, budget=budget)
    assert report.status == "quota_402" and len(fetcher.calls) == 2 and report.resume_after_seconds > 0
    assert budget.snapshot()["blocked_by_402"]
    assert _run(store, fetcher, budget=budget).status == "budget_exhausted"  # same hour: no retry


def test_credential_error_stops_immediately_no_data(tmp_path):
    store = _store(tmp_path)
    fetcher = FakeFetcher(fail={("2330", "2026-11-10"): FinMindCredentialError("no token")})
    report = _run(store, fetcher)
    assert report.status == "credential_error" and len(fetcher.calls) == 1
    assert store.read_manifest("2026-11-10") is None


def test_disk_guard_refuses_to_start(tmp_path):
    fetcher = FakeFetcher()
    report = _run(_store(tmp_path, free=1 * GB), fetcher)
    assert report.status == "disk_budget_exhausted" and fetcher.calls == []
    assert report.detail["required_free_bytes"] >= 20 * GB


def test_disk_guard_stops_mid_run(tmp_path):
    state = {"free": 1000 * GB}
    store = IntradayStore(tmp_path, usage_fn=lambda p: SimpleNamespace(free=state["free"]))

    class Draining(FakeFetcher):
        def fetch_kbar(self, symbol, day):
            if len(self.calls) == 2:
                state["free"] = 1 * GB
            return super().fetch_kbar(symbol, day)

    fetcher = Draining()
    report = _run(store, fetcher)
    assert report.status == "disk_budget_exhausted" and len(fetcher.calls) == 3  # stops before the next request


def test_disk_drop_during_first_fetch_stops_before_any_write(tmp_path):
    state = {"free": 1000 * GB}
    store = IntradayStore(tmp_path, usage_fn=lambda p: SimpleNamespace(free=state["free"]))

    class Draining(FakeFetcher):
        def fetch_kbar(self, symbol, day):
            state["free"] = 1 * GB
            return super().fetch_kbar(symbol, day)

    fetcher = Draining()
    report = _run(store, fetcher)
    assert report.status == "disk_budget_exhausted" and len(fetcher.calls) == 1
    assert store.read_manifest("2026-11-10") is None


def test_default_budget_is_shared_kbar_budget_across_runs(tmp_path, monkeypatch):
    from services.source_ingestion.connectors import finmind_taiwan as fm
    shared = KBarHourlyBudget(4500, clock=lambda: 0)
    monkeypatch.setattr(fm, "_SHARED_KBAR_BUDGET", shared)
    store = _store(tmp_path)
    fetcher = FakeFetcher(fail={("2317", "2026-11-10"): FinMindQuotaError("402")})
    first = _run(store, fetcher, budget=None)
    assert first.status == "quota_402" and shared.snapshot()["blocked_by_402"]
    n = len(fetcher.calls)
    second = _run(store, fetcher, budget=None)
    assert second.status == "budget_exhausted" and len(fetcher.calls) == n


def test_conflicting_duplicate_and_unsupported_session_are_quarantined(tmp_path):
    store = _store(tmp_path)
    dup = _rows("2330", "2026-11-10", n=3) + [{**_rows("2330", "2026-11-10", n=1)[0], "close": 55.0}]
    late = _rows("2317", "2026-11-10") + [{**_rows("2317", "2026-11-10", n=1)[0], "minute": "13:33:00"}]
    fetcher = FakeFetcher(rows={("2330", "2026-11-10"): dup, ("2317", "2026-11-10"): late})
    report = _run(store, fetcher, trading_days=[date(2026, 11, 10)])
    assert report.quarantined == 2
    assert store.quarantine_path("2330", "2026-11-10").exists()
    assert store.quarantine_path("2317", "2026-11-10").exists()
    assert store.read_rows("2330", "2026-11-10") == []


def test_non_trading_day_empty_and_short_day_not_padded(tmp_path):
    store = _store(tmp_path)
    fetcher = FakeFetcher(empty={("2330", "2026-11-10")}, rows={("2317", "2026-11-10"): _rows("2317", "2026-11-10", n=50)})
    holiday = lambda d: d != date(2026, 11, 9)
    run_backfill(store, fetcher, ["2330", "2317"], end_date=date(2026, 11, 10), trading_days=DAYS[:2],
                 is_trading_day=holiday, budget=KBarHourlyBudget(4500, clock=lambda: 0))
    assert store.symbol_day_status("2330", "2026-11-10") == "provider_empty"
    assert len(store.read_rows("2317", "2026-11-10")) == 50  # no fabricated bars
    assert store.symbol_day_status("2330", "2026-11-09") == "non_trading_day"


def test_universe_cap(tmp_path):
    with pytest.raises(ValueError):
        _run(_store(tmp_path), FakeFetcher(), symbols=[str(i) for i in range(201)])


def test_coverage_reports_actual_history_and_gaps(tmp_path):
    store = _store(tmp_path)
    fetcher = FakeFetcher(empty={("2330", "2026-11-09")})
    _run(store, fetcher, max_requests=5)  # 2317 on the oldest day not fetched
    cov = coverage_report(store, ["2330", "2317"], end_date=date(2026, 11, 10), trading_days=DAYS)
    a, b = cov["symbols"]["2330"], cov["symbols"]["2317"]
    assert a["covered_days"] == 2 and a["provider_empty_days"] == ["2026-11-09"] and a["missing_count"] == 0
    assert a["newest_covered"] == "2026-11-10" and a["oldest_covered"] == "2026-11-06"
    assert b["covered_days"] == 2 and b["missing_days"] == ["2026-11-06"]


def test_governed_calendar_excludes_weekend_and_holiday():
    days = governed_trading_days(date(2026, 10, 5), date(2026, 10, 12))
    isos = [d.isoformat() for d in days]
    assert isos == sorted(isos, reverse=True)
    assert "2026-10-10" not in isos and "2026-10-09" not in isos  # Sat / governed closure


def test_post_close_session_runs_single_session_only_and_normalizes_symbols(tmp_path):
    import json
    from datetime import timezone
    from services.source_ingestion.intraday_backfill import normalize_kbar_symbol, run_post_close_session
    from services.source_ingestion.intraday_reconcile import read_reconciled_rows
    from services.source_ingestion.requirement_state import LatestMarketSnapshotStore

    assert normalize_kbar_symbol("2330.TWSE") == "2330"
    assert normalize_kbar_symbol("2317.TW") == "2317"
    assert normalize_kbar_symbol("6488.TWO") == "6488"

    day = "2026-11-10"
    off_dir = tmp_path / "official" / "normalized" / "tw_price_daily" / f"date={day}"
    off_dir.mkdir(parents=True)
    for sym in ("2330", "2317"):
        body = {
            "symbol": sym, "symbol_canonical": f"{sym}.TWSE", "date": day, "market": "TWSE",
            "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0,
            "volume": 271 * 5 * 1000, "available_time": f"{day}T06:30:00Z",
        }
        with (off_dir / "official.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"metadata": {"body": json.dumps(body)}}) + "\n")

    store = _store(tmp_path / "intraday")
    snap = LatestMarketSnapshotStore(tmp_path / "snap.jsonl")
    fetcher = FakeFetcher()
    now = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    res = run_post_close_session(
        store=store,
        fetcher=fetcher,
        symbols=["2330.TWSE", "2317.TW", "2330"],
        session_date=day,
        official_daily_root=tmp_path / "official",
        snapshot_store=snap,
        budget=KBarHourlyBudget(4500, clock=lambda: 0),
        clock=lambda: now,
    )
    # Single post-close session only (2 calls, never a 730-day historical backfill).
    assert fetcher.calls == [("2330", day), ("2317", day)]
    assert res.status == "reconciled"
    assert res.symbols == ("2330", "2317")
    assert res.reconciliation_outcomes == {"2330": "pass", "2317": "pass"}
    assert res.projection["projected_symbol_days"] == 2
    assert len(read_reconciled_rows(store, "2330", day)) == 271
    assert snap.get("2330", "tw_price_1m") is not None
    assert snap.get("2330") is None  # daily snapshot untouched


def test_post_close_session_enforces_calendar_caps_and_hostile_failures(tmp_path):
    from services.source_ingestion.connectors.base import SourceEvidenceError
    from services.source_ingestion.connectors.finmind_taiwan import FinMindFetchError
    from services.source_ingestion.intraday_backfill import run_post_close_session
    from services.source_ingestion.intraday_store import DiskBudgetExhausted

    day = "2026-11-10"
    # 1. Governed non-trading day (holiday / weekend) cannot be reopened -> 0 provider calls
    for closed_day in ("2026-11-08", "2026-10-09"):
        fetcher = FakeFetcher()
        res = run_post_close_session(
            store=_store(tmp_path / f"closed-{closed_day}"),
            fetcher=fetcher,
            symbols=["2330"],
            session_date=closed_day,
            official_daily_root=tmp_path / "official",
            budget=KBarHourlyBudget(4500, clock=lambda: 0),
            is_trading_day=lambda _: True,  # governed closure must still win
        )
        assert res.status == "non_trading_day" and fetcher.calls == []

    # 2. Universe cap > 200 rejected before any provider call
    fetcher = FakeFetcher()
    with pytest.raises(SourceEvidenceError, match="exceeds max_symbols=200"):
        run_post_close_session(
            store=_store(tmp_path / "cap"),
            fetcher=fetcher,
            symbols=[f"{1000 + i}" for i in range(201)],
            session_date=day,
            official_daily_root=tmp_path / "official",
            budget=KBarHourlyBudget(4500, clock=lambda: 0),
        )
    assert fetcher.calls == []

    # 3. max_records_per_symbol_day < 271 fails closed without writing or truncating
    cap_store = _store(tmp_path / "maxrec")
    with pytest.raises(SourceEvidenceError, match=r"complete symbol-day.*required=271.*allowed=100"):
        run_post_close_session(
            store=cap_store,
            fetcher=FakeFetcher(),
            symbols=["2330"],
            session_date=day,
            official_daily_root=tmp_path / "official",
            budget=KBarHourlyBudget(4500, clock=lambda: 0),
            max_records_per_symbol_day=100,
        )
    assert cap_store.read_manifest(day) is None

    # 4. Disk guard raises DiskBudgetExhausted with 0 calls
    disk_fetcher = FakeFetcher()
    with pytest.raises(DiskBudgetExhausted):
        run_post_close_session(
            store=_store(tmp_path / "lowdisk", free=1 * GB),
            fetcher=disk_fetcher,
            symbols=["2330"],
            session_date=day,
            official_daily_root=tmp_path / "official",
            budget=KBarHourlyBudget(4500, clock=lambda: 0),
        )
    assert disk_fetcher.calls == []

    # 5. Quota 402 raises FinMindQuotaError and blocks same-hour retry
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    q_fetcher = FakeFetcher(fail={("2330", day): FinMindQuotaError("402")})
    with pytest.raises(FinMindQuotaError, match="quota_402"):
        run_post_close_session(
            store=_store(tmp_path / "q402"),
            fetcher=q_fetcher,
            symbols=["2330"],
            session_date=day,
            official_daily_root=tmp_path / "official",
            budget=budget,
        )
    assert len(q_fetcher.calls) == 1
    with pytest.raises(FinMindQuotaError, match="budget_exhausted"):
        run_post_close_session(
            store=_store(tmp_path / "q402"),
            fetcher=q_fetcher,
            symbols=["2330"],
            session_date=day,
            official_daily_root=tmp_path / "official",
            budget=budget,
        )
    assert len(q_fetcher.calls) == 1  # zero retry in the same hour

    # 6. Single-symbol provider error (e.g. HTTP 403 unlicensed) fails closed instead of succeeding empty
    err_fetcher = FakeFetcher(fail={("2330", day): FinMindFetchError("HTTP 403")})
    with pytest.raises(FinMindFetchError):
        run_post_close_session(
            store=_store(tmp_path / "err403"),
            fetcher=err_fetcher,
            symbols=["2330"],
            session_date=day,
            official_daily_root=tmp_path / "official",
            budget=KBarHourlyBudget(4500, clock=lambda: 0),
        )

    # 7. Credential error raises FinMindCredentialError with 0 store writes
    cred_store = _store(tmp_path / "cred")
    with pytest.raises(FinMindCredentialError):
        run_post_close_session(
            store=cred_store,
            fetcher=FakeFetcher(fail={("2330", day): FinMindCredentialError("no token")}),
            symbols=["2330"],
            session_date=day,
            official_daily_root=tmp_path / "official",
            budget=KBarHourlyBudget(4500, clock=lambda: 0),
        )
    assert cred_store.read_manifest(day) is None


def test_post_close_session_gates_prepublication_and_keeps_same_day_empty_non_terminal(tmp_path):
    import json
    from datetime import timezone
    from zoneinfo import ZoneInfo
    from services.source_ingestion.intraday_backfill import kbar_publication_time, run_post_close_session
    from services.source_ingestion.intraday_reconcile import read_reconciled_rows
    from services.source_ingestion.requirement_state import LatestMarketSnapshotStore

    day = "2026-11-10"
    taipei = ZoneInfo("Asia/Taipei")
    assert kbar_publication_time(date(2026, 11, 10)) == datetime(2026, 11, 10, 15, 50, tzinfo=taipei)

    off_dir = tmp_path / "official" / "normalized" / "tw_price_daily" / f"date={day}"
    off_dir.mkdir(parents=True)
    body = {
        "symbol": "2330", "symbol_canonical": "2330.TWSE", "date": day, "market": "TWSE",
        "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0,
        "volume": 271 * 5 * 1000, "available_time": f"{day}T06:30:00Z",
    }
    (off_dir / "official.jsonl").write_text(json.dumps({"metadata": {"body": json.dumps(body)}}) + "\n", encoding="utf-8")

    store = _store(tmp_path / "intraday")
    snap = LatestMarketSnapshotStore(tmp_path / "snap.jsonl")
    budget = KBarHourlyBudget(4500, clock=lambda: 0)

    # 1. Pre-publication at 10:00 Taipei: 0 provider calls, 0 store writes, never terminal
    early_fetcher = FakeFetcher(empty={("2330", day)})
    res_10 = run_post_close_session(
        store=store,
        fetcher=early_fetcher,
        symbols=["2330"],
        session_date=day,
        official_daily_root=tmp_path / "official",
        snapshot_store=snap,
        budget=budget,
        clock=lambda: datetime(2026, 11, 10, 10, 0, tzinfo=taipei),
    )
    assert res_10.status == "not_yet_published"
    assert early_fetcher.calls == []
    assert store.read_manifest(day) is None
    assert not store.is_symbol_day_complete("2330", day)
    assert snap.get("2330", "tw_price_1m") is None

    # 2. Same-day delayed empty at 15:55 Taipei: 1 call, NOT persisted as terminal provider_empty
    delayed_fetcher = FakeFetcher(empty={("2330", day)})
    res_1555 = run_post_close_session(
        store=store,
        fetcher=delayed_fetcher,
        symbols=["2330"],
        session_date=day,
        official_daily_root=tmp_path / "official",
        snapshot_store=snap,
        budget=budget,
        clock=lambda: datetime(2026, 11, 10, 15, 55, tzinfo=taipei),
    )
    assert res_1555.status == "provider_empty"
    assert delayed_fetcher.calls == [("2330", day)]
    assert res_1555.backfill.provider_empty == 1
    assert store.read_manifest(day) is None
    assert not store.is_symbol_day_complete("2330", day)

    # 3. Same store at 17:00 Taipei with now-available 271-bar fixture: fetches, reconciles pass, projects
    live_fetcher = FakeFetcher()
    res_1700 = run_post_close_session(
        store=store,
        fetcher=live_fetcher,
        symbols=["2330"],
        session_date=day,
        official_daily_root=tmp_path / "official",
        snapshot_store=snap,
        budget=budget,
        clock=lambda: datetime(2026, 11, 10, 17, 0, tzinfo=taipei),
    )
    assert res_1700.status == "reconciled"
    assert live_fetcher.calls == [("2330", day)]
    assert res_1700.reconciliation_outcomes == {"2330": "pass"}
    assert len(read_reconciled_rows(store, "2330", day)) == 271
    assert snap.get("2330", "tw_price_1m") is not None

    # 4. Next-day empty: pre-15:50 fetched_at stays non-terminal; post-publication fetched_at persists provider_empty
    class StampedEmptyFetcher:
        def __init__(self, fetched_at: str):
            self.fetched_at = fetched_at
            self.calls: list[tuple[str, str]] = []

        def fetch_kbar(self, symbol: str, d: str):
            self.calls.append((symbol, d))
            return {"data": []}, {"fetched_at": self.fetched_at}

    next_day_store = _store(tmp_path / "next_day")
    pre_stamp = StampedEmptyFetcher("2026-11-10T02:00:00Z")  # 10:00 Taipei (pre-publication)
    run_post_close_session(
        store=next_day_store,
        fetcher=pre_stamp,
        symbols=["2330"],
        session_date=day,
        official_daily_root=tmp_path / "official",
        budget=KBarHourlyBudget(4500, clock=lambda: 0),
        clock=lambda: datetime(2026, 11, 11, 1, 0, tzinfo=timezone.utc),
    )
    assert not next_day_store.is_symbol_day_complete("2330", day)

    post_stamp = StampedEmptyFetcher("2026-11-11T01:00:00Z")
    run_post_close_session(
        store=next_day_store,
        fetcher=post_stamp,
        symbols=["2330"],
        session_date=day,
        official_daily_root=tmp_path / "official",
        budget=KBarHourlyBudget(4500, clock=lambda: 0),
        clock=lambda: datetime(2026, 11, 11, 1, 0, tzinfo=timezone.utc),
    )
    assert next_day_store.symbol_day_status("2330", day) == "provider_empty"
    assert next_day_store.is_symbol_day_complete("2330", day)


def test_credential_refusal_accounting_preserves_request_sent_and_safe_metadata(tmp_path, monkeypatch):
    import json
    from datetime import timezone
    from services.source_ingestion.connectors.finmind_taiwan import FinMindLiveFetcher
    from services.source_ingestion.intraday_backfill import run_post_close_session

    day = "2026-11-10"
    now = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)

    # 1. Missing token via FinMindLiveFetcher in run_backfill: 0 calls, 0 requests, 0 budget used, request_sent=False
    monkeypatch.delenv("FINMIND_API_TOKEN", raising=False)
    live_missing = FinMindLiveFetcher()
    budget_missing = KBarHourlyBudget(4500, clock=lambda: 0)
    rep_missing = run_backfill(
        _store(tmp_path / "missing_bf"),
        live_missing,
        ["2330", "2317"],
        end_date=date(2026, 11, 10),
        trading_days=[date(2026, 11, 10)],
        is_trading_day=lambda d: True,
        budget=budget_missing,
    )
    assert rep_missing.status == "credential_error"
    assert rep_missing.requests == 0
    assert rep_missing.budget["used_this_hour"] == 0
    assert rep_missing.detail["request_sent"] is False

    # 2. Missing token via FinMindLiveFetcher in run_post_close_session: request_sent=False, 0 requests/budget
    budget_missing_pc = KBarHourlyBudget(4500, clock=lambda: 0)
    with pytest.raises(FinMindCredentialError) as missing_exc_info:
        run_post_close_session(
            store=_store(tmp_path / "missing_pc"),
            fetcher=live_missing,
            symbols=["2330", "2317"],
            session_date=day,
            official_daily_root=tmp_path / "official",
            budget=budget_missing_pc,
            clock=lambda: now,
        )
    missing_exc = missing_exc_info.value
    assert missing_exc.request_sent is False
    assert missing_exc.intraday_outcome["request_sent"] is False
    assert missing_exc.intraday_outcome["backfill"]["status"] == "credential_error"
    assert missing_exc.intraday_outcome["backfill"]["requests"] == 0
    assert missing_exc.intraday_outcome["budget"]["used_this_hour"] == 0

    # 3. Synthetic pre-request FinMindCredentialError(request_sent=False): 0 requests counted
    pre_req_fetcher = FakeFetcher(
        fail={("2330", day): FinMindCredentialError("pre-request missing token", request_sent=False)}
    )
    rep_pre = run_backfill(
        _store(tmp_path / "pre_req"),
        pre_req_fetcher,
        ["2330", "2317"],
        end_date=date(2026, 11, 10),
        trading_days=[date(2026, 11, 10)],
        is_trading_day=lambda d: True,
        budget=KBarHourlyBudget(4500, clock=lambda: 0),
    )
    assert rep_pre.status == "credential_error"
    assert rep_pre.requests == 0
    assert rep_pre.detail["request_sent"] is False

    # 4. Real-shaped app-level 403 parsed via FinMindLiveFetcher.parse_json_payload:
    #    counted once, stops immediately (no 2nd symbol), preserves request_sent=True and safe metadata, redacts token
    secret_token = "finmind-secret-tok-999"
    monkeypatch.setenv("FINMIND_API_TOKEN", secret_token)
    calls: list[tuple[str, str]] = []

    def fake_fetch_kbar_403(self, symbol: str, d: str):
        calls.append((symbol, d))
        raw = json.dumps(
            {"status": 403, "msg": f"Your level is not permitted token_tail=tok999 {secret_token}"}
        ).encode("utf-8")
        return self.parse_json_payload(
            raw,
            {
                "http_status": 200,
                "ratelimit_remaining": 4499,
                "request_url": f"https://api.finmindtrade.com/api/v4/data?token={secret_token}",
            },
        )

    monkeypatch.setattr(FinMindLiveFetcher, "fetch_kbar", fake_fetch_kbar_403)
    budget_403 = KBarHourlyBudget(4500, clock=lambda: 0)
    store_403 = _store(tmp_path / "sent_403")
    with pytest.raises(FinMindCredentialError) as sent_exc_info:
        run_post_close_session(
            store=store_403,
            fetcher=FinMindLiveFetcher(),
            symbols=["2330", "2317"],
            session_date=day,
            official_daily_root=tmp_path / "official",
            budget=budget_403,
            clock=lambda: now,
        )
    assert calls == [("2330", day)]  # stopped immediately, never requested 2317
    assert store_403.read_manifest(day) is None
    sent_exc = sent_exc_info.value
    assert sent_exc.request_sent is True
    assert "Your level is not permitted" in sent_exc.provider_msg
    assert secret_token not in str(sent_exc) and secret_token not in sent_exc.provider_msg
    assert "tok999" not in str(sent_exc) and "tok999" not in sent_exc.provider_msg
    assert sent_exc.quota_meta == {"http_status": 200, "ratelimit_remaining": 4499}
    assert "request_url" not in sent_exc.quota_meta
    outcome = sent_exc.intraday_outcome
    assert outcome["status"] == "failed"
    assert outcome["error_type"] == "FinMindCredentialError"
    assert outcome["request_sent"] is True
    assert "Your level is not permitted" in outcome["provider_msg"]
    assert outcome["quota_meta"] == {"http_status": 200, "ratelimit_remaining": 4499}
    assert outcome["backfill"]["status"] == "credential_error"
    assert outcome["backfill"]["requests"] == 1
    assert outcome["budget"]["used_this_hour"] == 1
    assert secret_token not in json.dumps(outcome)
    assert "tok999" not in json.dumps(outcome)


@pytest.mark.parametrize("mode", ["daily_bars", "run_files"])
def test_post_close_bounds_official_read_to_three_symbols_one_day(tmp_path, monkeypatch, mode):
    import json
    from datetime import timezone

    from services.source_ingestion import daily_bars_reader, intraday_backfill
    from services.source_ingestion.daily_bars_store import DailyBarsStore
    from services.source_ingestion.intraday_reconcile import OfficialDaily

    if mode == "daily_bars":
        pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", mode)
    root = tmp_path / "official"
    day = "2026-11-10"
    wanted = ["2330", "6488", "2317"]
    for d in ("2026-11-09", day, "2026-11-11"):
        bars = [dict(symbol=s, open=100, high=101, low=99, close=100, volume=271 * 5 * 1000)
                for s in ("2330.TWSE", "6488.TPEX", "2317", "9999.TW")]
        if mode == "daily_bars":
            DailyBarsStore(root).write_day(d, [
                dict(bar, market="TW", trade_date=d, source_id="s", lineage_ref="run",
                     content_hash=f"{d}-{bar['symbol']}", adjusted=False) for bar in bars
            ], ingest_run_id="run")
        else:
            # A single write partition can hold several trade dates.
            path = root / "normalized/tw_price_daily/date=2026-11-12/run.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                for bar in bars:
                    print(json.dumps(dict(bar, date=d, available_time=d)), file=handle)

    full = OfficialDaily.from_snapshot(root)
    assert len(full._rows) == 12
    reads = []

    class RecordingReader(daily_bars_reader.DailyBarsReader):
        def list_symbols(self, *args, **kwargs):
            pytest.fail("post-close enumerated the stored universe")

        def _read_one_date(self, trade_date, symbols, columns=None):
            reads.append((trade_date, symbols))
            return super()._read_one_date(trade_date, symbols, columns)

    monkeypatch.setattr(daily_bars_reader, "DailyBarsReader", RecordingReader)
    reconcile = intraday_backfill.reconcile_day

    def check_session(store, official, *args, **kwargs):
        assert official.dates_present == {day}
        assert official._rows == {(s, day): full.rows_for(s, day) for s in wanted}
        return reconcile(store, official, *args, **kwargs)

    monkeypatch.setattr(intraday_backfill, "reconcile_day", check_session)
    fetcher = FakeFetcher()
    result = intraday_backfill.run_post_close_session(
        store=_store(tmp_path / "minutes"), fetcher=fetcher, symbols=["2330.TW", "6488.TWO", "2317.TWSE"],
        session_date=date.fromisoformat(day), official_daily_root=root,
        budget=KBarHourlyBudget(4500, clock=lambda: 0),
        clock=lambda: datetime(2026, 11, 10, 9, tzinfo=timezone.utc),
    )
    assert fetcher.calls == [(s, day) for s in wanted]
    assert result.reconciliation_outcomes == {s: "pass" for s in wanted}
    forms = sorted(f for s in wanted for f in daily_bars_reader.symbol_forms(s))
    assert reads == ([(day, forms)] if mode == "daily_bars" else [])
