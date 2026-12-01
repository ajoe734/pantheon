"""Offline acceptance for shared exchange gates and bounded late close retries."""
import json
import multiprocessing
import time
from datetime import date, timedelta
from pathlib import Path

import pytest

from collector_stack.config import DEFAULT_POLICY_PATH, load_collector_config
from collector_stack.fetchers import FetchResponse, PolicyEnforcedFetcher
from collector_stack.runner import CLOSE_CAPTURE_SOURCES, _mark, capture_same_day_close
from test_spiders_and_pollers import _runner, _taipei, _transport


def _request_worker(directory, source_id, url, start, events):
    class Transport:
        def request(self, target, **kwargs):
            events.put(time.monotonic())
            return FetchResponse(target, target, 200, b"{}")

    # Event.wait uses the OS clock even though the offline suite replaces time.sleep.
    # Restore real waiting in these children to test actual flock spacing.
    time.sleep = multiprocessing.Event().wait
    policy = load_collector_config(DEFAULT_POLICY_PATH, env={}).get_source(source_id)
    fetcher = PolicyEnforcedFetcher(policy, transport=Transport())
    fetcher.request_gate_dir = directory
    start.wait(5)
    fetcher.fetch(url)


@pytest.mark.parametrize("source_id,url,interval", [
    ("collector-tw-twse-price-history", "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX", 5.0),
    ("collector-tw-tpex-price-history", "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes", 5.0),
    ("collector-paper-arxiv", "https://export.arxiv.org/api/query", 3.0),
])
def test_separate_processes_share_host_spacing(tmp_path, source_id, url, interval):
    ctx = multiprocessing.get_context("fork")
    start, events = ctx.Event(), ctx.Queue()
    # Different TWSE source units must use the same gate, not a per-source key.
    second = "collector-tw-twse-index-breadth" if "twse-price" in source_id else source_id
    workers = [ctx.Process(target=_request_worker, args=(tmp_path, sid, url, start, events))
               for sid in (source_id, second)]
    for worker in workers:
        worker.start()
    start.set()
    try:
        for worker in workers:
            worker.join(12)
            assert worker.exitcode == 0
        stamps = sorted(events.get(timeout=1) for _ in workers)
        assert stamps[1] - stamps[0] >= interval
        files = list(tmp_path.glob("*.gate"))
        assert len(files) == 1 and files[0].stat().st_size == 50
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join(5)
        events.close()


def test_late_missing_twse_retries_and_captured_tpex_is_skipped(tmp_path, test_hasher):
    published = {"twse": False, "tpex": True}
    transport, calls = _transport(published)
    runner = _runner(tmp_path, test_hasher, transport)
    capture_same_day_close(runner, now=_taipei("14:40"), sleep_fn=lambda _: None)
    published["twse"] = True
    result = capture_same_day_close(runner, now=_taipei("17:20"), sleep_fn=lambda _: None)
    assert result.sources == dict(zip(CLOSE_CAPTURE_SOURCES, ["captured", "already_captured"]))
    assert len(calls) == 3
    for path in (tmp_path / "status.json", tmp_path / "bundles/status.json"):
        snapshot = json.loads(path.read_text())["close_capture"][CLOSE_CAPTURE_SOURCES[0]]
        assert snapshot == {
            "trade_date": "2026-11-12", "state": "captured", "attempt_count": 2,
            "last_reason": None, "first_failure_at": "2026-11-12T06:40:00Z",
            "last_attempt_at": "2026-11-12T09:20:00Z",
        }
    # Ordinary source publication retains the close-capture view.
    runner.bundle_writer.update_host_status(source_id="other", status="complete",
        last_run_at="2026-11-12T10:00:00Z", last_run_id="other")
    assert json.loads((tmp_path / "status.json").read_text())["close_capture"][CLOSE_CAPTURE_SOURCES[0]] == snapshot


@pytest.mark.parametrize("final_delay_seconds", [4, 65, 299])
def test_late_slots_survive_jitter_and_final_start_delay(tmp_path, test_hasher, final_delay_seconds):
    transport, calls = _transport({"twse": False, "tpex": True})
    runner = _runner(tmp_path, test_hasher, transport)
    # Every scheduled slot must run even when its process starts earlier relative
    # to the calendar than the previous process (elapsed < 20 minutes).
    for index in range(19):
        delay = final_delay_seconds if index == 18 else (6 if index % 2 == 0 else 4)
        now = _taipei("17:00") + timedelta(minutes=20 * index, seconds=delay)
        result = capture_same_day_close(runner, now=now, sleep_fn=lambda _: None)
        assert result.sources[CLOSE_CAPTURE_SOURCES[0]].startswith("retry:")
        assert result.sources[CLOSE_CAPTURE_SOURCES[0]] != "retry:late_cooldown"
        assert len(calls) == index + 2  # each TWSE slot plus the first TPEx success
        if index < 18:
            duplicate = capture_same_day_close(runner, now=now + timedelta(minutes=10), sleep_fn=lambda _: None)
            assert duplicate.sources[CLOSE_CAPTURE_SOURCES[0]] == "retry:late_cooldown"
        else:
            duplicate = capture_same_day_close(runner, now=now, sleep_fn=lambda _: None)
            assert duplicate.sources[CLOSE_CAPTURE_SOURCES[0]] == "retry:late_cooldown"
        assert len(calls) == index + 2
    for path in (tmp_path / "status.json", tmp_path / "bundles/status.json"):
        snapshot = json.loads(path.read_text())["close_capture"][CLOSE_CAPTURE_SOURCES[0]]
        assert snapshot["state"] == "gave_up" and snapshot["attempt_count"] == 19
        assert snapshot["last_reason"].startswith("retry:")
        assert snapshot["first_failure_at"] == "2026-11-12T09:00:06Z"
        assert snapshot["last_attempt_at"] == now.strftime("%Y-%m-%dT%H:%M:%SZ")
    for tick in ("23:05", "23:20"):
        result = capture_same_day_close(runner, now=_taipei(tick), sleep_fn=lambda _: None)
        assert result.state == "outside_window" and len(calls) == 20


@pytest.mark.parametrize("recovers", [False, True])
def test_delayed_final_tick_can_capture_or_publish_gave_up(tmp_path, test_hasher, recovers):
    published = {"twse": False, "tpex": True}
    transport, calls = _transport(published)
    runner = _runner(tmp_path, test_hasher, transport)
    capture_same_day_close(runner, now=_taipei("22:40"), sleep_fn=lambda _: None)
    published["twse"] = recovers
    result = capture_same_day_close(runner, now=_taipei("23:01"), sleep_fn=lambda _: None)
    assert result.state == "attempted" and len(calls) == 3
    snapshot = runner.state_store.close_capture_status()[CLOSE_CAPTURE_SOURCES[0]]
    assert snapshot["state"] == ("captured" if recovers else "gave_up")
    assert snapshot["attempt_count"] == 2


def test_normal_day_remains_one_request_per_venue(tmp_path, test_hasher):
    transport, calls = _transport({"twse": True, "tpex": True})
    runner = _runner(tmp_path, test_hasher, transport)
    for tick in ("14:40", "17:20", "23:00"):
        capture_same_day_close(runner, now=_taipei(tick), sleep_fn=lambda _: None)
    assert len(calls) == 2
    assert all(s["state"] == "captured" and s["attempt_count"] == 1
               for s in runner.state_store.close_capture_status().values())


def test_close_ledger_prunes_oldest_dates_on_write(tmp_path):
    path = tmp_path / "ledger.json"
    days = [(date(2024, 1, 1) + timedelta(days=i)).isoformat() for i in range(420)]
    path.write_text(json.dumps({"completed": {day: {"run_id": "old"} for day in days}}))
    _mark(path, "2026-12-01", "new")
    completed = json.loads(path.read_text())["completed"]
    assert len(completed) == 400
    assert min(completed) == days[21]
    assert completed["2026-12-01"] == {"run_id": "new"}


def test_timer_has_twenty_minute_late_ticks_through_2300():
    timer = (Path(__file__).parents[1] / "systemd/pantheon-collector-close.timer").read_text()
    assert "OnCalendar=Mon..Fri *-*-* 17..22:00/20:00 Asia/Taipei" in timer
    assert "OnCalendar=Mon..Fri *-*-* 23:00:00 Asia/Taipei" in timer


def test_runner_wires_every_exchange_and_composite_arxiv_to_one_gate(tmp_path, test_hasher):
    transport, _ = _transport({"twse": True, "tpex": True})
    runner = _runner(tmp_path, test_hasher, transport)
    from collector_stack.runner import _fetchers
    expected = tmp_path / "state/request-gates"
    for sid in (*CLOSE_CAPTURE_SOURCES, "collector-tw-trading-suspension",
                "collector-tw-twse-index-breadth", "collector-tw-twse-taiex-history",
                "collector-tw-twse-t86", "collector-paper-arxiv", "collector-papers"):
        collector = runner.build_collector(runner.config.get_source(sid))
        assert all(fetcher.request_gate_dir == expected for fetcher in _fetchers(collector))


def test_connection_reset_remains_retryable_and_does_not_become_429(tmp_path, test_hasher):
    transport, _ = _transport({"twse": True, "tpex": True})
    def reset(url):
        raise ConnectionResetError(104, "connection reset by peer")
    transport.register("https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX", reset)
    runner = _runner(tmp_path, test_hasher, transport)
    capture_same_day_close(runner, now=_taipei("17:20"), sleep_fn=lambda _: None)
    state = runner.state_store.get_source_state(CLOSE_CAPTURE_SOURCES[0])
    assert not state.paused and state.retry_at is None
    snapshot = runner.state_store.close_capture_status()[CLOSE_CAPTURE_SOURCES[0]]
    assert snapshot["state"] == "retrying" and snapshot["last_reason"].startswith("retry:")


def test_failed_request_still_reserves_shared_cooldown(tmp_path, monkeypatch):
    policy = load_collector_config(DEFAULT_POLICY_PATH, env={}).get_source(CLOSE_CAPTURE_SOURCES[0])
    class RefusingTransport:
        def request(self, url, **kwargs):
            raise ConnectionResetError(104, "connection reset by peer")
    sleeps = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    for _ in range(2):
        fetcher = PolicyEnforcedFetcher(policy, transport=RefusingTransport())
        fetcher.request_gate_dir = tmp_path
        with pytest.raises(ConnectionResetError):
            fetcher.fetch("https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX")
    assert len(sleeps) == 1 and 4.9 < sleeps[0] <= 5.0
