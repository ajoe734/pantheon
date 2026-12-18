"""As-of checks for the two discovery stages fed by daily_bars trade dates."""
from datetime import datetime, timedelta, timezone
import json

import pytest

from acceptance import discovery_pipeline_day as dpd
from acceptance.test_discovery_pipeline_day import (
    NOW, Handler, exec_probe, fresh_world, good_board, good_health, server, stage,
)


def board_for(end):
    board = good_board()
    board["data"]["templates"][0]["evaluation"]["evaluation_context"].update(
        window_end=end, history_depth=300, window_start="2026-05-01",
    )
    return board


def assert_future(report):
    assert report["verdict"] == "failed"
    assert report["failed_stages"] == ["governed_market_dataset", "templates_evaluated"]
    assert stage(report, "governed_market_dataset")["reason"] == "governed_snapshot_future"
    evaluation = stage(report, "templates_evaluated")
    assert evaluation["reason"] == "evaluation_future"
    values = evaluation["values"]
    assert values["history_depth_status"] == "unavailable"
    assert values["history_depth"] is values["governed_snapshot_id"] is values["window_start"] is None
    assert values["history_depth_samples"] == values["history_depth_missing"] == 0
    assert "history_depth_min" not in values and "history_depth_max" not in values


@pytest.mark.parametrize("end", ["2026-11-27", "2026-11-28"])
def test_current_and_previous_days_keep_their_depth(end):
    report = dpd.judge(board_for(end), good_health(), NOW)
    assert report["verdict"] == "passed"
    assert stage(report, "templates_evaluated")["values"]["history_depth"] == 300


@pytest.mark.parametrize("mixed", [False, True])
def test_future_window_fails_without_observing_or_backfilling_depth(mixed):
    board = board_for("2026-11-29")
    rows = board["data"]["templates"]
    rows[0]["evaluation"]["evaluation_context"]["history_depth"] = 999
    if mixed:
        rows.append({"template_id": "t2", "evaluation": {"evaluation_context": {
            "governed_snapshot_id": "gmd-current", "window_end": "2026-11-28", "history_depth": 151,
        }}})
    report = dpd.judge(board, good_health(), NOW)
    assert_future(report)
    rows.reverse()
    assert dpd.judge(board, good_health(), NOW) == report


def test_trade_date_rolls_at_taipei_midnight_independent_of_observer_offset():
    board = board_for("2026-11-29")
    midnight = NOW.replace(hour=16)
    for zone in (timezone.utc, timezone(timedelta(hours=-7)), timezone(timedelta(hours=10))):
        now = midnight.astimezone(zone)
        before = now - timedelta(microseconds=1)
        assert dpd.stage_governed_market_dataset(board, before)["reason"] == "governed_snapshot_future"
        assert dpd.stage_templates_evaluated(board, before)["reason"] == "evaluation_future"
        assert dpd.stage_governed_market_dataset(board, now)["status"] == "passed"
        assert dpd.stage_templates_evaluated(board, now)["values"]["history_depth"] == 300


@pytest.mark.parametrize("check,days,reason", [
    (dpd.stage_governed_market_dataset, 10, "governed_snapshot_stale"),
    (dpd.stage_templates_evaluated, 14, "evaluation_stale"),
])
def test_stale_limits_still_include_exact_boundary(check, days, reason):
    now = NOW.replace(hour=0)
    board = board_for((now - timedelta(days=days)).date().isoformat())
    assert check(board, now)["status"] == "passed"
    assert check(board, now + timedelta(microseconds=1))["reason"] == reason


def test_timestamp_cannot_substitute_for_a_trade_date():
    board = board_for("2026-11-29T00:00:00+14:00")
    assert dpd.stage_governed_market_dataset(board, NOW)["reason"] == "no_governed_snapshot_recorded"
    assert dpd.stage_templates_evaluated(board, NOW)["reason"] == "evaluation_without_governed_context"


def test_release_probe_future_window_exit_and_report(server):
    now = datetime.now(timezone.utc)
    Handler.board, Handler.health = fresh_world(now)
    good = exec_probe(server)
    assert good.returncode == 0, good.stdout + good.stderr
    assert json.loads(good.stdout.splitlines()[0])["verdict"] == "passed"

    context = Handler.board["data"]["templates"][0]["evaluation"]["evaluation_context"]
    context.update(window_end=(now.date() + timedelta(days=2)).isoformat(), history_depth=999)
    bad = exec_probe(server)
    assert bad.returncode == 1, bad.stdout + bad.stderr
    assert_future(json.loads(bad.stdout.splitlines()[0]))
    assert "999" not in bad.stdout
    assert Handler.methods == [
        ("POST", "/bff/auth/dev-login"), ("GET", dpd.ALPHA_FACTORY), ("GET", dpd.DISTILLATION_HEALTH),
    ] * 2
