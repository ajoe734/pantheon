"""Discovery pipeline acceptance (acceptance/discovery_pipeline_day.py, probe acceptance/probes/discovery-pipeline).

The 2026-11-25 fixture is reconstructed from the coordinator's recorded hosted facts (see its
``provenance``); the passing world and the per-stage failures are synthetic and say so.
"""
from __future__ import annotations

import copy
import json
import os
import stat
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from acceptance import discovery_pipeline_day as dpd

ROOT = Path(__file__).resolve().parent
PROBE = ROOT / "probes" / "discovery-pipeline"
FIXTURE = json.loads((ROOT / "fixtures" / "hosted_discovery_pipeline_20261125.json").read_text())
NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)


def ok(source="x"):
    return {"status": "ok", "source": source}


def good_board():
    """Synthetic world in which every stage works; one gate refusal and no strategy passed."""
    return {
        "data": {
            "discovered": [
                {"kind": "hypothesis_card", "source_id": "s1", "title": "TSMC supply chain", "claim": "c",
                 "claim_status": "ok", "since": "2026-11-28T08:00:00Z"},
                {"kind": "research_demand", "demand_id": "rd-1", "since": "2026-11-20T00:00:00Z"},
            ],
            "scaffolded": [
                {"kind": "template_search", "demand_id": "rd-1", "attempt_count": 2,
                 "templates_attempted": 1, "excluded_by_reason": {},
                 "latest_at": "2026-11-28T10:03:00Z", "outcome": "completed",
                 "reason_code": "survivorship_limited", "reason": "survivorship_limited: no attestation"},
            ],
            "replicated": [],
            "document_checked": [],
            "counts": {
                "collected_text_records": {"value": 120, "status": "ok"},
                "hypothesis_cards_today": {"value": 3, "status": "ok"},
                "llm_calls_today": {"value": 40, "status": "ok", "cap": 400, "distinct_sources": 36},
                "templates_registered": {"value": 182, "status": "ok"},
                "templates_evaluated": {"value": 171, "status": "ok"},
                "passes": {"value": 0, "status": "ok"},
            },
            "templates": [{"template_id": "t1", "evaluation": {"evaluation_context": {
                "governed_snapshot_id": "gmd-abc123", "window_end": "2026-11-27"}}}],
            "discovery_summary": {
                "collected_by_source_family": {"news": 120},
                "closed_last_24h": {"by_reason": {}},
                "llm_calls": {
                    "status": "ok",
                    "source": "source_ingestion.l2_extraction_ledger",
                    "scope": "service",
                    "utc_day": "2026-11-28",
                    "calls": 40,
                    "daily_cap": 400,
                    "cap_source": "ledger",
                    "release_switched_at": "2026-11-28T06:00:00Z",
                    "ritual_events_status": "ok",
                    "ritual_events_since_switch": 0,
                    "events_examined_since_switch": 3,
                    "ritual_events_truncated": False,
                    "ritual_events_scan_hit_cap": False,
                    "ritual_events_oldest_scanned_at": "2026-11-28T05:00:00Z",
                    "ritual_event_timestamps": [],
                    "ritual_events_sample_truncated": False,
                },
            },
        },
        "meta": {"surfaces": {k: ok() for k in (
            "alpha_factory", "alpha_factory_templates", "alpha_factory_demands", "alpha_factory_runs",
            "alpha_factory_hypothesis_cards", "alpha_factory_source_records", "alpha_factory_llm_calls")}},
    }


def hosted_shape_template_rows(symbol_count=65):
    """Synthetic 182/171 hosted-shape fixture; >31 KB per evaluated row at 65 symbols.

    Reconstructs the evaluator's real fields, not padded strings. Values are
    synthetic measurements, never hosted evidence. Also used by route/BFF tests.
    """
    from services.registry.alpha_template import alpha_template_registry_id, load_library_templates

    ic = {"1d": 0.123456, "5d": 0.234567, "20d": 0.345678}
    observations = {"1d": 150, "5d": 146, "20d": 131}
    insufficient = dict.fromkeys(ic, False)
    per_symbol = {
        f"{2300 + i}.TWSE": {
            "ic": ic, "hit_rate": 0.54321, "hit_rate_by_horizon": ic,
            "turnover": 0.45678, "turnover_by_horizon": ic,
            "autocorrelation_1d": 0.654321, "valid_bars": 151,
            "observations_by_horizon": observations, "insufficient_by_horizon": insufficient,
        } for i in range(symbol_count)
    }
    decay = {**ic, "ic_change_1d_to_5d": 0.111111, "ic_change_1d_to_20d": 0.222222,
             "abs_ic_decay_1d_to_20d": -0.222222, "decay_ratio_20d_over_1d": 2.8,
             "slope_per_day": 0.011696, "half_life_days": None}
    rows = []
    for template in load_library_templates():
        evaluated = template["scope"] == "time_series"
        row = {k: template.get(k) for k in ("template_id", "name", "family", "scope", "duplicate_of")}
        row.update(registry_id=alpha_template_registry_id(template["template_id"]),
                   status="evaluated" if evaluated else "draft",
                   evaluation_ref="rrun-hosted-shape" if evaluated else None, evaluation=None)
        if evaluated:
            row["evaluation"] = {
                **{k: row[k] for k in ("template_id", "name", "family", "scope", "status", "duplicate_of", "evaluation_ref")},
                "horizons": [1, 5, 20], "per_symbol": per_symbol,
                "per_symbol_ic": dict.fromkeys(per_symbol, ic), "pooled_ic": ic, "mean_symbol_ic": ic,
                "ic_1d": ic["1d"], "ic_5d": ic["5d"], "ic_20d": ic["20d"],
                "hit_rate": 0.54321, "hit_rate_by_horizon": ic,
                "turnover": 0.45678, "turnover_by_horizon": ic, "autocorrelation_1d": 0.654321,
                "valid_observations": 151 * symbol_count,
                "observations_by_horizon": {k: n * symbol_count for k, n in observations.items()},
                "insufficient_by_horizon": insufficient, "min_ic_observations": 30,
                "active_correlations": {}, "max_active_correlation": None,
                "decay": decay, "ic_decay": decay,
                "evaluation_context": {
                    "governed_snapshot_id": "gmd-hosted-shape", "window_start": "2026-05-01",
                    "window_end": "2026-11-27", "symbol_count": symbol_count, "history_depth": 151,
                    "symbol_selection": {"rule": "most_liquid_by_median_traded_value_of_newest_days",
                                         "boundary_symbol_count": 2000, "limit": symbol_count,
                                         "selected_count": symbol_count, "bounded": True},
                    "skipped_cross_sectional_count": 11, "bars_not_usable": 0,
                    "bars_not_point_in_time": 0, "horizons_without_enough_observations": [],
                },
            }
        rows.append(copy.deepcopy(row))
    assert len(rows) == 182 and sum(r["evaluation"] is not None for r in rows) == 171
    return rows


@pytest.mark.parametrize("depth", [151, 300])
def test_discovery_stages_accept_hosted_shape_summary_templates(depth):
    from services.control_plane.bff.research.discovery_projection import project_template_evaluation
    from services.research.alpha_templates import summarize_alpha_template_evaluation

    rows = hosted_shape_template_rows()
    for row in rows:
        if row["evaluation"]:
            row["evaluation"]["evaluation_context"]["history_depth"] = depth
        row["evaluation"] = summarize_alpha_template_evaluation(row["evaluation"])
        row["evaluation_detail"] = "summary"
    board = good_board()
    board["data"]["templates"] = [project_template_evaluation(row) for row in rows]
    report = run(board)
    assert report["verdict"] == "passed"
    assert stage(report, "governed_market_dataset")["values"] == {
        "snapshot_id": "gmd-hosted-shape", "day": "2026-11-27",
    }
    assert stage(report, "templates_evaluated")["values"] == {
        "evaluated": 171, "registered": 182, "newest_evaluation_day": "2026-11-27",
        "governed_snapshot_id": "gmd-hosted-shape", "window_start": "2026-05-01",
        "history_depth": depth, "history_depth_status": "observed",
        "history_depth_samples": 171, "history_depth_missing": 0,
    }
    assert stage(report, "hypothesis_cards")["values"]["cap"] == 400
    rendered = dpd.render(report)
    assert f'"history_depth": {depth}' in rendered
    assert "evaluation_context" not in rendered and "symbol_selection" not in rendered


def good_health():
    return {"data": {"last_success": {"at": "2026-11-28T11:30:00Z"}, "last_failure": None,
                     "downstream_actual_state": {"status": "ready", "authoritative": True,
                                                 "checked_at": "2026-11-28T11:30:00Z",
                                                 "summary": "4204 terminal drafts; 0 dead letters"}}}


def run(board=None, health=None):
    board = good_board() if board is None else board
    health = good_health() if health is None else health
    return dpd.judge(board, health, NOW)


def stage(report, name):
    return next(s for s in report["stages"] if s["stage"] == name)


def count(board, key, **entry):
    board["data"]["counts"][key] = entry


def test_every_stage_is_reported_once_in_order():
    report = run()
    assert [s["stage"] for s in report["stages"]] == list(dpd.STAGES)


def test_working_pipeline_passes_and_says_no_strategy_passed():
    report = run()
    assert report["verdict"] == "passed" and report["failed_stages"] == []
    assert report["strategy_verdict"] == "no strategy passed" and report["strategies_passed"] == 0
    gate = stage(report, "gate_attempts")
    assert gate["status"] == "passed" and gate["values"]["by_reason"] == {"survivorship_limited": 1}
    assert stage(report, "governed_market_dataset")["values"] == {"snapshot_id": "gmd-abc123", "day": "2026-11-27"}
    assert stage(report, "hypothesis_cards")["values"]["cap"] == 400
    assert stage(report, "hypothesis_cards")["values"]["ritual_events_since_switch"] == 0
    assert report["ritual_events_since_switch"] == 0


def test_hosted_2026_11_25_fixture_fails_naming_every_broken_stage():
    now = datetime.fromisoformat(FIXTURE["now"].replace("Z", "+00:00"))
    report = dpd.judge(FIXTURE["board"], FIXTURE["health"], now)
    assert report["verdict"] == "failed"
    assert report["failed_stages"] == list(dpd.STAGES)
    reasons = {s["stage"]: s["reason"] for s in report["stages"]}
    assert reasons["template_search"] == "last_search_attempted_nothing:mandate_universe_missing"
    assert reasons["templates_evaluated"] == "no_template_evaluated"
    assert reasons["governed_market_dataset"] == "no_governed_snapshot_recorded"
    assert reasons["gate_attempts"] == "gate_attempts_without_result"  # the one search attempt was unavailable
    assert reasons["distillation_dead_letters"] == "distillation_state_stale"
    assert reasons["external_records"].startswith("unreadable:collected_text_records")
    assert reasons["hypothesis_cards"].startswith("unreadable:")
    assert reasons["no_fallback_drafts"].startswith("unreadable:alpha_factory_hypothesis_cards")
    assert report["strategy_verdict"] == "no strategy passed"


def test_the_fixture_makes_the_probe_exit_one_naming_the_stages():
    out = dpd.render(dpd.judge(FIXTURE["board"], FIXTURE["health"],
                               datetime.fromisoformat(FIXTURE["now"].replace("Z", "+00:00"))))
    assert "VERDICT failed" in out and "template_search" in out.splitlines()[-1]


# ---- one failing case per stage

def test_no_external_records_fails():
    board = good_board()
    count(board, "collected_text_records", value=0, status="ok")
    assert stage(run(board), "external_records")["reason"] == "no_external_records_last_24h"


def test_cards_over_cap_fails():
    board = good_board()
    board["data"]["counts"]["llm_calls_today"]["value"] = 401
    assert stage(run(board), "hypothesis_cards")["reason"] == "llm_calls_over_cap"


def test_calls_per_distinct_source_is_reported_and_fails_above_1_5():
    board = good_board()
    values = stage(run(board), "hypothesis_cards")["values"]
    assert values["distinct_sources"] == 36 and values["calls_per_source"] == round(40 / 36, 3)
    # Hosted 2026-11-27: 211 answered calls for 78 distinct news sources.
    board["data"]["counts"]["llm_calls_today"].update(value=211, distinct_sources=78)
    over = stage(run(board), "hypothesis_cards")
    assert over["status"] == "failed" and over["reason"] == "llm_calls_per_source_over_limit"
    assert over["values"]["calls_per_source"] == round(211 / 78, 3) and over["values"]["limit"] == 1.5
    board["data"]["counts"]["llm_calls_today"].update(value=60, distinct_sources=40)
    assert stage(run(board), "hypothesis_cards")["status"] == "passed"


def test_calls_without_a_distinct_source_count_are_reported_as_not_measurable():
    board = good_board()
    del board["data"]["counts"]["llm_calls_today"]["distinct_sources"]
    values = stage(run(board), "hypothesis_cards")["values"]
    assert values["calls_per_source"] is None
    assert values["calls_per_source_status"] == "distinct_sources_not_reported"


def test_no_verified_card_names_disabled_extraction():
    board = good_board()
    board["data"]["discovered"] = []
    board["data"]["discovery_summary"]["closed_last_24h"] = {"by_reason": {"l2_extraction_disabled": 90}}
    reason = stage(run(board), "hypothesis_cards")["reason"]
    assert reason == "no_verified_hypothesis_card_last_24h:l2_extraction_disabled=90"


def test_old_card_does_not_count_as_new():
    board = good_board()
    board["data"]["discovered"][0]["since"] = "2026-11-20T08:00:00Z"
    assert stage(run(board), "hypothesis_cards")["status"] == "failed"
    assert stage(run(board), "no_fallback_drafts")["status"] == "passed"  # zero NEW drafts


@pytest.mark.parametrize("checked_at,card_ok,search_ok", [
    ("2026-12-19T11:25:00", True, True),    # Saturday
    ("2026-12-20T11:25:00", True, True),    # Sunday, Dev State Probes #50618630794
    ("2026-12-21T10:16:44", True, True),    # Exactly 24 weekday hours
    ("2026-12-21T10:16:45", False, True),
    ("2026-12-22T10:16:44", False, True),   # Exactly 48 weekday hours
    ("2026-12-22T10:16:45", False, False),
])
def test_friday_discovery_freshness_across_weekend(checked_at, card_ok, search_ok):
    now = datetime.fromisoformat(checked_at).replace(tzinfo=timezone.utc)
    board = good_board()
    # The incident records the search time. The matching card is synthetic.
    board["data"]["discovered"][0]["since"] = "2026-12-18T10:16:44Z"
    board["data"]["scaffolded"][0]["latest_at"] = "2026-12-18T10:16:44Z"
    count(board, "hypothesis_cards_today", status="ok", value=0)
    cards = dpd.stage_hypothesis_cards(board, now)
    search = dpd.stage_template_search(board, now)
    assert (cards["status"], cards["reason"]) == (
        ("passed", "verified_cards_within_cap") if card_ok else ("failed", "no_verified_hypothesis_card_last_24h")
    )
    assert (search["status"], search["reason"]) == (
        ("passed", "last_search_answered") if search_ok else ("failed", "last_search_stale")
    )
    assert dpd.stage_no_fallback_drafts(board, now)["values"]["drafts_last_24h"] == 0


def test_weekend_output_expires_only_after_the_full_weekday_budget():
    board = good_board()
    board["data"]["discovered"][0]["since"] = "2026-12-20T12:00:00Z"
    board["data"]["scaffolded"][0]["latest_at"] = "2026-12-20T12:00:00Z"
    tuesday = datetime(2026, 12, 22, tzinfo=timezone.utc)
    wednesday = tuesday + timedelta(days=1)
    assert dpd.stage_hypothesis_cards(board, tuesday)["status"] == "passed"
    assert dpd.stage_hypothesis_cards(board, tuesday + timedelta(seconds=1))["status"] == "failed"
    assert dpd.stage_template_search(board, wednesday)["status"] == "passed"
    assert dpd.stage_template_search(board, wednesday + timedelta(seconds=1))["status"] == "failed"


def test_weekend_does_not_excuse_missing_cards_or_already_stale_output():
    now = datetime(2026, 12, 20, 11, 25, tzinfo=timezone.utc)
    board = good_board()
    board["data"]["discovered"][0]["since"] = "2026-12-17T23:59:59Z"
    board["data"]["scaffolded"][0]["latest_at"] = "2026-12-16T23:59:59Z"
    assert dpd.stage_hypothesis_cards(board, now)["reason"] == "no_verified_hypothesis_card_last_24h"
    assert dpd.stage_template_search(board, now)["reason"] == "last_search_stale"
    board["data"]["discovered"].pop(0)
    count(board, "hypothesis_cards_today", status="ok", value=0)
    assert dpd.stage_hypothesis_cards(board, now)["reason"] == "no_verified_hypothesis_card_last_24h"


def test_ritual_marked_events_since_release_switch_must_be_zero():
    switched_at = "2026-11-28T06:00:00Z"
    pre_switch_and_genuine = [
        {
            "ts": "2026-11-27T05:15:00Z",
            "outcome": "no_hypothesis",
            "detail": (
                "First-run setup is pending, so I haven't extracted the document yet. "
                "I'd go by Finch, a calm, direct AI assistant 🐦. Does that work for you, and what should I call you?"
            ),
        },
        {
            "ts": "2026-11-28T07:00:00Z",
            "outcome": "no_hypothesis",
            "detail": "The article reports quarterly earnings with no testable market mechanism.",
        },
    ]
    assert dpd.count_ritual_events_since_switch(pre_switch_and_genuine, switched_at) == 0
    passing = dpd.judge(good_board(), good_health(), NOW, ledger_events=pre_switch_and_genuine, switched_at=switched_at)
    assert passing["verdict"] == "passed"
    assert passing["ritual_events_since_switch"] == 0
    assert stage(passing, "hypothesis_cards")["values"]["ritual_events_since_switch"] == 0

    post_switch_ritual = [
        *pre_switch_and_genuine,
        {
            "ts": "2026-11-28T07:30:00Z",
            "outcome": "no_hypothesis",
            "detail": "First-run setup is pending; what should I call you?",
        },
        {
            "ts": "2026-11-28T08:10:00Z",
            "outcome": "no_hypothesis",
            "detail": "請問該怎麼稱呼你？本次工作階段無法安全完成 BOOTSTRAP.md",
        },
    ]
    assert dpd.count_ritual_events_since_switch(post_switch_ritual, switched_at) == 2
    failing = dpd.judge(good_board(), good_health(), NOW, ledger_events=post_switch_ritual, switched_at=switched_at)
    assert failing["verdict"] == "failed" and failing["failed_stages"] == ["hypothesis_cards"]
    assert failing["ritual_events_since_switch"] == 2
    hc = stage(failing, "hypothesis_cards")
    assert hc["status"] == "failed" and hc["reason"] == "ritual_marked_events_since_switch:2"
    assert hc["values"]["ritual_events_since_switch"] == 2

    board_with_summary_events = good_board()
    board_with_summary_events["data"]["discovery_summary"]["switched_at"] = switched_at
    board_with_summary_events["data"]["discovery_summary"]["events"] = post_switch_ritual
    from_board = run(board_with_summary_events)
    assert from_board["verdict"] == "failed"
    assert stage(from_board, "hypothesis_cards")["reason"] == "ritual_marked_events_since_switch:2"


def test_missing_unreadable_or_incomplete_ritual_observation_or_switch_time_fails(monkeypatch):
    monkeypatch.delenv("ACCEPTANCE_RELEASE_SWITCHED_AT", raising=False)

    # Missing observation (neither count nor event list) must fail, never default to 0.
    missing_obs = good_board()
    missing_obs["data"]["discovery_summary"]["llm_calls"] = {
        "status": "ok",
        "release_switched_at": "2026-11-28T06:00:00Z",
    }
    report = run(missing_obs)
    assert report["verdict"] == "failed"
    assert report["ritual_events_since_switch"] is None
    assert stage(report, "hypothesis_cards")["reason"] == "unreadable:ritual_events_since_switch:observation_missing"

    # Missing release switch time must fail.
    missing_switch = good_board()
    del missing_switch["data"]["discovery_summary"]["llm_calls"]["release_switched_at"]
    report = run(missing_switch)
    assert report["verdict"] == "failed"
    assert stage(report, "hypothesis_cards")["reason"] == "unreadable:ritual_events_since_switch:release_switch_time_missing"

    # Invalid release switch time must fail.
    invalid_switch = good_board()
    invalid_switch["data"]["discovery_summary"]["llm_calls"]["release_switched_at"] = "not-a-timestamp"
    report = run(invalid_switch)
    assert report["verdict"] == "failed"
    assert stage(report, "hypothesis_cards")["reason"] == "unreadable:ritual_events_since_switch:release_switch_time_invalid"

    # Truncated ledger event scan must fail.
    truncated_obs = good_board()
    truncated_obs["data"]["discovery_summary"]["llm_calls"]["ritual_events_truncated"] = True
    report = run(truncated_obs)
    assert report["verdict"] == "failed"
    assert stage(report, "hypothesis_cards")["reason"] == "unreadable:ritual_events_since_switch:observation_truncated"

    # Unreadable ritual_events_status must fail.
    unreadable_obs = good_board()
    unreadable_obs["data"]["discovery_summary"]["llm_calls"]["ritual_events_status"] = "unavailable"
    unreadable_obs["data"]["discovery_summary"]["llm_calls"]["ritual_events_reason"] = "extraction_ledger_events_missing"
    report = run(unreadable_obs)
    assert report["verdict"] == "failed"
    assert (
        stage(report, "hypothesis_cards")["reason"]
        == "unreadable:ritual_events_since_switch:extraction_ledger_events_missing"
    )

    # Timestamp list or event list with missing/invalid timestamp must fail.
    bad_ts_list = good_board()
    bad_ts_list["data"]["discovery_summary"]["llm_calls"]["ritual_event_timestamps"] = ["bad-ts"]
    report = run(bad_ts_list)
    assert report["verdict"] == "failed"
    assert (
        stage(report, "hypothesis_cards")["reason"]
        == "unreadable:ritual_events_since_switch:ledger_event_timestamp_invalid"
    )

    bad_event_ts = good_board()
    bad_event_ts["data"]["discovery_summary"]["llm_calls"]["ritual_events"] = [
        {"ts": "bad-ts", "outcome": "no_hypothesis", "detail": "what should I call you?"}
    ]
    report = run(bad_event_ts)
    assert report["verdict"] == "failed"
    assert (
        stage(report, "hypothesis_cards")["reason"]
        == "unreadable:ritual_events_since_switch:ledger_event_timestamp_invalid"
    )


def test_bounded_scan_earlier_switch_override_requires_proven_coverage(tmp_path, monkeypatch):
    import sqlite3
    from services.source_ingestion import discovery_summary as ds
    from services.source_ingestion.distillation_worker import DistillationJobQueue
    from services.source_ingestion.hypothesis_card import ExtractionLedger

    for key in ("GIT_SHA", "PANTHEON_DEPLOYMENT_SHA", "PANTHEON_DEPLOY_SHA", "BFF_COMMIT",
                "PANTHEON_RELEASE_SWITCHED_AT", "ACCEPTANCE_RELEASE_SWITCHED_AT"):
        monkeypatch.delenv(key, raising=False)

    now_epoch = NOW.timestamp()
    queue = DistillationJobQueue(tmp_path / "distill_job_queue.jsonl", now=lambda: now_epoch)
    ledger_path = tmp_path / "l2_extraction_ledger.sqlite"
    ledger = ExtractionLedger(ledger_path, daily_cap=400, now=lambda: now_epoch)
    assert ledger.reserve_call("s1", "d1")

    with sqlite3.connect(ledger_path) as conn:
        for ts, sid, detail in (
            ("2026-11-28T07:00:00Z", "s-bad-07", "First-run setup is pending; what should I call you?"),
            ("2026-11-28T08:00:00Z", "s-ok-08", "Quarterly revenue report with no testable mechanism."),
            ("2026-11-28T09:00:00Z", "s-ok-09", "Monthly sales summary with no testable mechanism."),
            ("2026-11-28T10:00:00Z", "s-ok-10", "Earnings call transcript with no testable mechanism."),
        ):
            conn.execute(
                "INSERT INTO events(ts, source_id, outcome, detail, usage) VALUES(?,?,?,?,?)",
                (ts, sid, "no_hypothesis", detail, None),
            )

    monkeypatch.setattr(ds, "LEDGER_EVENT_SCAN_CAP", 2)
    summary_bounded = ds.read_discovery_summary(
        queue_path=queue.path,
        tenant_id="tenant-dev",
        ledger_path=ledger_path,
        now=now_epoch,
        release_switched_at="2026-11-28T11:00:00Z",
    )
    llm_bounded = summary_bounded["llm_calls"]
    assert llm_bounded["ritual_event_timestamps"] == []
    assert "ritual_events" not in llm_bounded
    assert llm_bounded["ritual_events_truncated"] is False
    assert llm_bounded["ritual_events_scan_hit_cap"] is True
    assert llm_bounded["ritual_events_oldest_scanned_at"] == "2026-11-28T09:00:00Z"

    board_bounded = good_board()
    board_bounded["data"]["discovery_summary"]["llm_calls"] = llm_bounded

    # Producer cutoff 11:00 is covered (oldest scanned 09:00 < 11:00) and passes.
    rep_11 = dpd.judge(board_bounded, good_health(), NOW)
    assert rep_11["verdict"] == "passed"
    assert rep_11["ritual_events_since_switch"] == 0

    # Overriding cutoff to 06:00 (earlier than oldest scanned 09:00 when scan hit cap=2) must fail unavailable,
    # never falsely pass with count=0.
    rep_06 = dpd.judge(board_bounded, good_health(), NOW, switched_at="2026-11-28T06:00:00Z")
    assert rep_06["verdict"] == "failed"
    assert rep_06["ritual_events_since_switch"] is None
    assert stage(rep_06, "hypothesis_cards")["reason"] == "unreadable:ritual_events_since_switch:observation_truncated"

    # Without ritual_events_scan_hit_cap metadata, an earlier switch override also fails closed.
    board_no_cap_meta = copy.deepcopy(board_bounded)
    del board_no_cap_meta["data"]["discovery_summary"]["llm_calls"]["ritual_events_scan_hit_cap"]
    rep_no_meta = dpd.judge(board_no_cap_meta, good_health(), NOW, switched_at="2026-11-28T06:00:00Z")
    assert rep_no_meta["verdict"] == "failed"
    assert rep_no_meta["ritual_events_since_switch"] is None
    assert (
        stage(rep_no_meta, "hypothesis_cards")["reason"]
        == "unreadable:ritual_events_since_switch:observation_missing_for_switch_override"
    )

    # With scan cap >= total rows (scan_hit_cap=False), overriding cutoff to 06:00 has proven full-ledger
    # coverage and catches the 07:00 ritual event without exposing any source_id or detail.
    monkeypatch.setattr(ds, "LEDGER_EVENT_SCAN_CAP", 10)
    summary_full = ds.read_discovery_summary(
        queue_path=queue.path,
        tenant_id="tenant-dev",
        ledger_path=ledger_path,
        now=now_epoch,
        release_switched_at="2026-11-28T11:00:00Z",
    )
    assert summary_full["llm_calls"]["ritual_event_timestamps"] == ["2026-11-28T07:00:00Z"]
    assert "ritual_events" not in summary_full["llm_calls"]
    assert "s-bad-07" not in json.dumps(summary_full)
    board_full = good_board()
    board_full["data"]["discovery_summary"]["llm_calls"] = summary_full["llm_calls"]
    rep_full_06 = dpd.judge(board_full, good_health(), NOW, switched_at="2026-11-28T06:00:00Z")
    assert rep_full_06["verdict"] == "failed"
    assert rep_full_06["ritual_events_since_switch"] == 1
    assert stage(rep_full_06, "hypothesis_cards")["reason"] == "ritual_marked_events_since_switch:1"


def test_e2e_check_and_main_with_real_queue_ledger_and_discovery_summary(tmp_path, server, monkeypatch, capsys):
    import sqlite3
    from services.source_ingestion.connectors.base import SourceRecord
    from services.source_ingestion.discovery_summary import read_discovery_summary
    from services.source_ingestion.distillation_worker import DistillationJobQueue
    from services.source_ingestion.hypothesis_card import ExtractionLedger

    now_epoch = NOW.timestamp()
    switch_iso = "2026-11-28T06:00:00Z"
    queue_path = tmp_path / "distill_job_queue.jsonl"
    ledger_path = tmp_path / "l2_extraction_ledger.sqlite"
    queue = DistillationJobQueue(queue_path, now=lambda: now_epoch)
    ledger = ExtractionLedger(ledger_path, daily_cap=400)

    def make_source(sid: str) -> SourceRecord:
        return SourceRecord(
            source_id=sid,
            connector_id="conn",
            source_type="news",
            title=f"TSMC supply chain {sid}",
            content_ref=f"https://example.test/{sid}",
            status="normalized",
            metadata={"tenant_id": "tenant-dev", "body": "台積電月營收創高"},
        )

    # 1. Carded record + pre-switch ritual event + post-switch genuine abstention -> check/main must PASS.
    assert ledger.reserve_call("s-card", "d-card")
    job_card = queue.enqueue_source_record(make_source("s-card"), enqueued_at=now_epoch - 3600)
    queue.mark_done(job_card.job_id, seed_id="seed-s-card", processed_at=now_epoch - 1800)
    ledger.put_card("s-card", job_card.source_digest, {"claim": "Monthly revenue surprise drifts", "testability": "testable"})

    with sqlite3.connect(ledger_path) as conn:
        conn.execute(
            "INSERT INTO events(ts, source_id, outcome, detail, usage) VALUES(?,?,?,?,?)",
            (
                "2026-11-28T05:00:00Z",
                "s-pre-ritual",
                "no_hypothesis",
                "First-run setup is still open; what should I call you?",
                None,
            ),
        )
        conn.execute(
            "INSERT INTO events(ts, source_id, outcome, detail, usage) VALUES(?,?,?,?,?)",
            (
                "2026-11-28T07:00:00Z",
                "s-post-genuine",
                "no_hypothesis",
                "Quarterly revenue report states no testable market mechanism.",
                None,
            ),
        )

    def project_board_from_summary(summary: dict) -> dict:
        board = good_board()
        collected = summary["collected_text_records"]
        closed = summary["closed_text_records"]
        cards = summary["hypothesis_cards"]
        llm = summary["llm_calls"]
        board["data"]["counts"]["collected_text_records"] = {"value": collected["last_24h"]["total"], "status": "ok"}
        board["data"]["counts"]["hypothesis_cards_today"] = {"value": cards["today"], "status": "ok"}
        board["data"]["counts"]["llm_calls_today"] = {
            "value": llm["calls"],
            "status": llm["status"],
            "cap": llm["daily_cap"],
            "scope": llm["scope"],
        }
        board["data"]["discovered"] = [
            {
                "kind": "hypothesis_card",
                "source_id": c["source_id"],
                "title": c["title"],
                "claim": c["claim"],
                "claim_status": c["claim_status"],
                "since": c["carded_at"],
            }
            for c in cards["newest"]
        ] + [d for d in board["data"]["discovered"] if d.get("kind") == "research_demand"]
        board["data"]["discovery_summary"] = {
            "window": summary.get("window"),
            "collected_by_source_family": collected["last_24h"]["by_source_family"],
            "closed_last_24h": closed["last_24h"],
            "closed_total": closed["total"],
            "llm_calls": llm,
            "bounds": summary.get("bounds"),
        }
        return board

    summary_clean = read_discovery_summary(
        queue_path=queue_path,
        tenant_id="tenant-dev",
        ledger_path=ledger_path,
        now=now_epoch,
        release_switched_at=switch_iso,
    )
    assert summary_clean["llm_calls"]["ritual_events_since_switch"] == 0
    Handler.board = project_board_from_summary(summary_clean)
    Handler.health = good_health()

    for key, value in {
        "ACCEPTANCE_BFF_URL": server,
        "ACCEPTANCE_VIEWER_CLIENT_ID": "viewer",
        "ACCEPTANCE_VIEWER_CLIENT_SECRET": "client-SECRET-VALUE",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("ACCEPTANCE_RELEASE_SWITCHED_AT", raising=False)

    assert dpd.main(now=NOW) == 0
    out_clean = capsys.readouterr().out
    assert "VERDICT passed" in out_clean
    assert '"ritual_events_since_switch": 0' in out_clean

    # 2. Post-switch ritual failure (outbox collapses reason to hypothesis_extraction_failed) -> check/main must FAIL.
    assert ledger.reserve_call("s-post-ritual", "d-post-ritual")
    job_ritual = queue.enqueue_source_record(make_source("s-post-ritual"), enqueued_at=now_epoch - 1200)
    queue.mark_skipped(
        job_ritual.job_id,
        reason="hypothesis_extraction_failed: openclaw_workspace_first_run_ritual: 請問該怎麼稱呼你？",
        processed_at=now_epoch - 900,
    )
    with sqlite3.connect(ledger_path) as conn:
        conn.execute(
            "INSERT INTO events(ts, source_id, outcome, detail, usage) VALUES(?,?,?,?,?)",
            (
                "2026-11-28T08:30:00Z",
                "s-post-ritual",
                "failed",
                "openclaw_workspace_first_run_ritual: 請問該怎麼稱呼你？",
                None,
            ),
        )

    summary_contaminated = read_discovery_summary(
        queue_path=queue_path,
        tenant_id="tenant-dev",
        ledger_path=ledger_path,
        now=now_epoch,
        release_switched_at=switch_iso,
    )
    assert summary_contaminated["closed_text_records"]["last_24h"]["by_reason"] == {"hypothesis_extraction_failed": 1}
    assert summary_contaminated["llm_calls"]["ritual_events_since_switch"] == 1
    Handler.board = project_board_from_summary(summary_contaminated)

    assert dpd.main(now=NOW) == 1
    out_contaminated = capsys.readouterr().out
    assert "VERDICT failed failed=hypothesis_cards" in out_contaminated
    assert "reason=ritual_marked_events_since_switch:1" in out_contaminated
    assert '"ritual_events_since_switch": 1' in out_contaminated

    # 3. Missing release switch input (even with controller started_at present after the 08:30Z event)
    #    must fail closed with release_switch_time_missing rather than guessing started_at or import time.
    for key in ("GIT_SHA", "PANTHEON_DEPLOYMENT_SHA", "PANTHEON_DEPLOY_SHA", "BFF_COMMIT",
                "PANTHEON_RELEASE_SWITCHED_AT", "ACCEPTANCE_RELEASE_SWITCHED_AT"):
        monkeypatch.delenv(key, raising=False)
    (tmp_path / "distill_controller_state.json").write_text(
        json.dumps({"started_at": "2026-11-28T10:00:00Z"}), encoding="utf-8"
    )
    summary_no_switch = read_discovery_summary(
        queue_path=queue_path,
        tenant_id="tenant-dev",
        ledger_path=ledger_path,
        now=now_epoch,
    )
    assert summary_no_switch["llm_calls"]["ritual_events_status"] == "unavailable"
    assert summary_no_switch["llm_calls"]["ritual_events_reason"] == "release_switch_time_missing"
    Handler.board = project_board_from_summary(summary_no_switch)
    assert dpd.main(now=NOW) == 1
    out_no_switch = capsys.readouterr().out
    assert "VERDICT failed failed=hypothesis_cards" in out_no_switch
    assert "reason=unreadable:ritual_events_since_switch:release_switch_time_missing" in out_no_switch

    # 4. Same-release restart: release SHA switched at 06:00Z, restarted at 10:00Z on the same SHA.
    release_sha = "7a9674ea259bbac883e42f3ee217b3e8f68170fe"
    queue.record_release_switch(deployment_sha=release_sha, switched_at=switch_iso)
    ledger.record_release_switch(deployment_sha=release_sha, switched_at=switch_iso)
    (tmp_path / "distill_controller_state.json").write_text(
        json.dumps({"deployment": {"git_sha": release_sha}, "started_at": "2026-11-28T10:00:00Z"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_SHA", release_sha)
    DistillationJobQueue(queue_path, now=lambda: now_epoch)
    ExtractionLedger(ledger_path, daily_cap=400, now=lambda: now_epoch)
    monkeypatch.delenv("GIT_SHA", raising=False)
    summary_restarted = read_discovery_summary(
        queue_path=queue_path,
        tenant_id="tenant-dev",
        ledger_path=ledger_path,
        now=now_epoch,
    )
    assert summary_restarted["llm_calls"]["release_switched_at"] == switch_iso
    assert summary_restarted["llm_calls"]["ritual_events_since_switch"] == 1
    Handler.board = project_board_from_summary(summary_restarted)
    assert dpd.main(now=NOW) == 1
    out_restarted = capsys.readouterr().out
    assert "reason=ritual_marked_events_since_switch:1" in out_restarted


@pytest.mark.parametrize("card", [
    {"title": "Evidence suggests: a lottery", "claim_status": "ok"},
    {"title": "A drink-driving report", "claim_status": "card_not_in_ledger"},
    {"title": "A report", "claim": "Evidence suggests: x", "claim_status": "ok"},
])
def test_fallback_draft_fails(card):
    board = good_board()
    board["data"]["discovered"].append({"kind": "hypothesis_card", "source_id": "s2",
                                        "since": "2026-11-28T09:00:00Z", **card})
    result = stage(run(board), "no_fallback_drafts")
    assert result["status"] == "failed" and result["reason"] == "external_text_drafts_without_verified_card"
    assert result["values"]["count"] == 1


def test_draft_with_unavailable_ledger_is_not_verifiable():
    board = good_board()
    board["data"]["discovered"][0]["claim_status"] = "ledger_unavailable"
    assert stage(run(board), "no_fallback_drafts")["reason"] == "drafts_not_verifiable:ledger_unavailable"


def test_governed_dataset_missing_stale_or_not_governed():
    board = good_board()
    board["data"]["templates"] = [{"template_id": "t1", "evaluation": None}]
    assert stage(run(board), "governed_market_dataset")["reason"] == "no_governed_snapshot_recorded"
    board = good_board()
    board["data"]["templates"][0]["evaluation"]["evaluation_context"]["window_end"] = "2026-11-01"
    assert stage(run(board), "governed_market_dataset")["reason"] == "governed_snapshot_stale"
    board = good_board()
    board["data"]["templates"][0]["evaluation"]["evaluation_context"]["governed_snapshot_id"] = "persona-pool-1"
    assert stage(run(board), "governed_market_dataset")["reason"] == "snapshot_not_governed_market"


def test_template_search_unavailable_fails_but_refusals_pass():
    board = good_board()
    board["data"]["scaffolded"][0].update(outcome="failed", reason_code="mandate_universe_missing",
                                          reason="template_search_unavailable:ValueError:mandate_universe_missing")
    assert stage(run(board), "template_search")["status"] == "failed"
    for code in ("survivorship_limited", "below_threshold"):
        board = good_board()
        board["data"]["scaffolded"][0].update(reason_code=code, reason=code)
        assert stage(run(board), "template_search")["status"] == "passed"


def test_template_search_stale_not_due_and_never_searched():
    board = good_board()
    board["data"]["scaffolded"][0]["latest_at"] = "2026-11-20T10:00:00Z"
    assert stage(run(board), "template_search")["reason"] == "last_search_stale"
    board = good_board()
    board["data"]["scaffolded"] = []
    assert stage(run(board), "template_search")["reason"] == "open_demands_never_searched"
    board["data"]["discovered"][1]["since"] = "2026-11-28T06:00:00Z"
    assert stage(run(board), "template_search")["status"] == "not_due"
    board["data"]["discovered"] = [board["data"]["discovered"][0]]
    assert stage(run(board), "template_search") == dpd._stage("template_search", "not_due", "no_open_demand")


def test_no_template_evaluated_and_stale_evaluation_fail():
    board = good_board()
    count(board, "templates_evaluated", value=0, status="ok")
    assert stage(run(board), "templates_evaluated")["reason"] == "no_template_evaluated"
    board = good_board()
    board["data"]["templates"][0]["evaluation"]["evaluation_context"]["window_end"] = "2026-11-01"
    assert stage(run(board), "templates_evaluated")["reason"] == "evaluation_stale"


@pytest.mark.parametrize("invalid", [None, "151", 151.0, True, False, 0, -1, [151], {"bars": 300}])
def test_invalid_history_depth_counts_as_missing_without_changing_verdict(invalid):
    board = good_board()
    context = board["data"]["templates"][0]["evaluation"]["evaluation_context"]
    context.update(history_depth=invalid, symbol_count=300, window_start="2026-05-01")
    report = run(board)
    assert report["verdict"] == "passed"
    values = stage(report, "templates_evaluated")["values"]
    assert values["history_depth"] is None and values["history_depth_status"] == "missing"
    assert values["history_depth_samples"] == 0 and values["history_depth_missing"] == 1


@pytest.mark.parametrize("depth", [None, 151, 300])
def test_history_depth_uses_only_latest_context_without_backfill(depth):
    board = good_board()
    rows = board["data"]["templates"]
    context = rows[0]["evaluation"]["evaluation_context"]
    if depth is not None:
        context["history_depth"] = depth
    for end, snapshot in (("2026-11-26", "gmd-abc123"), ("2026-11-26", "gmd-other"),
                          ("bad-date", "gmd-other"), ("2026-11-28", "")):
        rows.append({"evaluation": {"evaluation_context": {
            "governed_snapshot_id": snapshot, "window_end": end, "history_depth": 999,
        }}})
    result = dpd.stage_templates_evaluated(board, NOW)
    assert result["status"] == "passed"
    values = result["values"]
    assert values["newest_evaluation_day"] == "2026-11-27"
    assert values["governed_snapshot_id"] == "gmd-abc123"
    assert values["history_depth"] == depth
    assert values["history_depth_status"] == ("missing" if depth is None else "observed")
    assert values["history_depth_samples"] == (0 if depth is None else 1)
    assert values["history_depth_missing"] == (1 if depth is None else 0)


@pytest.mark.parametrize("change,status,samples,missing", [
    ({"history_depth": None}, "partial", 1, 1),
    ({"history_depth": 300}, "inconsistent", 2, 0),
    ({"governed_snapshot_id": "gmd-other"}, "ambiguous_snapshot", 0, 0),
    ({"window_start": "2026-05-02"}, "ambiguous_window", 0, 0),
])
def test_history_depth_never_combines_ambiguous_evidence(change, status, samples, missing):
    board = good_board()
    rows = board["data"]["templates"]
    context = rows[0]["evaluation"]["evaluation_context"]
    context.update(window_start="2026-05-01", history_depth=151)
    rows.append({"template_id": "t2", "evaluation": {"evaluation_context": {**context, **change}}})
    report = run(board)
    rows.reverse()
    assert report == run(board)
    assert report["verdict"] == "passed"
    values = stage(report, "templates_evaluated")["values"]
    assert values["history_depth"] is None and values["history_depth_status"] == status
    assert values["history_depth_samples"] == samples and values["history_depth_missing"] == missing
    if samples:
        assert values["history_depth_min"] == 151
        assert values["history_depth_max"] == (300 if status == "inconsistent" else 151)
    else:
        assert "history_depth_min" not in values and "history_depth_max" not in values


@pytest.mark.parametrize("change,status", [
    ({"governed_snapshot_id": "persona-pool-1"}, "unavailable"),
    ({"window_end": "invalid"}, "unavailable"),
    ({"window_start": "invalid"}, "invalid_window"),
    ({"window_start": "2026-11-28"}, "invalid_window"),
])
def test_history_depth_requires_a_governed_window(change, status):
    board = good_board()
    context = board["data"]["templates"][0]["evaluation"]["evaluation_context"]
    context.update(history_depth=300, **change)
    values = stage(run(board), "templates_evaluated")["values"]
    assert values["history_depth"] is None and values["history_depth_status"] == status
    assert values["history_depth_samples"] == 0


def test_gate_counts_by_reason_and_passes():
    board = good_board()
    recent = "2026-11-27T01:00:00Z"
    board["data"]["replicated"] = [{"id": "a", "created_at": recent}]
    board["data"]["document_checked"] = [{"id": "b", "document_check_reason": "no_passing_gate_result", "created_at": recent},
                                         {"id": "c", "document_check_reason": "retired", "created_at": recent},
                                         {"id": "old", "document_check_reason": "retired", "created_at": "2026-10-01T00:00:00Z"}]
    count(board, "passes", value=1, status="ok")
    gate = stage(run(board), "gate_attempts")
    assert gate["status"] == "passed"
    assert gate["values"]["by_reason"] == {"passed": 1, "no_passing_gate_result": 1, "retired": 1, "survivorship_limited": 1}
    assert gate["reason"] == "gate_answered:1_strategy(ies)_passed"


def test_gate_with_only_errors_or_nothing_fails():
    board = good_board()
    board["data"]["scaffolded"][0].update(outcome="failed", reason_code="mandate_universe_missing", reason="unavailable")
    gate = stage(run(board), "gate_attempts")
    assert gate["status"] == "failed" and gate["reason"] == "gate_attempts_without_result"
    board["data"]["scaffolded"] = []
    assert stage(run(board), "gate_attempts")["reason"] == "no_gate_result_in_window"


def test_dead_letters_unresolved_stale_unobserved_and_unparseable_fail():
    health = good_health()
    health["data"]["downstream_actual_state"]["summary"] = "4204 terminal drafts; 142 unresolved dead letters (working_with_unresolved_dead_letters)"
    result = stage(run(health=health), "distillation_dead_letters")
    assert result["reason"] == "unresolved_dead_letters" and result["values"]["unresolved"] == 142
    health = good_health()
    health["data"]["downstream_actual_state"]["checked_at"] = "2026-11-27T00:00:00Z"
    assert stage(run(health=health), "distillation_dead_letters")["reason"] == "distillation_state_stale"
    health = good_health()
    health["data"]["downstream_actual_state"]["authoritative"] = False
    assert stage(run(health=health), "distillation_dead_letters")["reason"] == "distillation_state_unobserved"
    health = good_health()
    health["data"]["downstream_actual_state"]["summary"] = "something else"
    assert stage(run(health=health), "distillation_dead_letters")["reason"] == "dead_letter_count_not_reported"


# ---- a stage that cannot be read is failed with its reason, never skipped or passed

def test_unreadable_routes_fail_every_stage_they_feed():
    report = dpd.judge(dpd.ReadFailed("http_503"), dpd.ReadFailed("http_403"), NOW)
    assert report["failed_stages"] == list(dpd.STAGES)
    assert all(s["status"] == "failed" for s in report["stages"])
    assert stage(report, "template_search")["reason"] == "unreadable:alpha_factory:http_503"
    assert stage(report, "distillation_dead_letters")["reason"] == "unreadable:loop_health:http_403"


@pytest.mark.parametrize("surface", ["alpha_factory", "alpha_factory_runs", "alpha_factory_templates",
                                     "alpha_factory_hypothesis_cards", "alpha_factory_demands"])
def test_unavailable_surface_never_passes_the_stages_that_need_it(surface):
    board = good_board()
    board["meta"]["surfaces"][surface] = {"status": "unavailable", "reason": "owner_read_failed"}
    report = run(board)
    needing = {"alpha_factory": set(dpd.STAGES) - {"distillation_dead_letters"},
               "alpha_factory_runs": {"template_search", "gate_attempts"},
               "alpha_factory_templates": {"governed_market_dataset"},
               "alpha_factory_hypothesis_cards": {"hypothesis_cards", "no_fallback_drafts"},
               "alpha_factory_demands": {"template_search"}}[surface]
    assert needing <= set(report["failed_stages"])
    assert all("unreadable" in stage(report, n)["reason"] or stage(report, n)["reason"].startswith("unreadable") for n in needing)


def test_unavailable_count_is_failed_not_zero():
    board = good_board()
    count(board, "templates_evaluated", value=None, status="unavailable", reason="templates_read_failed")
    assert stage(run(board), "templates_evaluated")["reason"] == "unreadable:templates_evaluated:templates_read_failed"
    assert stage(run(dict(board, data=None)), "external_records")["status"] == "failed"


def test_invalid_payloads_fail():
    assert run(board=[], health=[])["verdict"] == "failed"
    assert stage(run(health={"data": {}}), "distillation_dead_letters")["reason"] == "loop_health_payload_invalid"


def test_check_reads_exactly_two_routes_with_get_only():
    seen = []

    def fetch(path):
        seen.append(path)
        if "alpha-factory" in path:
            raise dpd.ReadFailed("http_500")
        return good_health()

    report = dpd.check(fetch, NOW)
    assert seen == [dpd.ALPHA_FACTORY, dpd.DISTILLATION_HEALTH]
    assert report["failed_stages"] == list(dpd.STAGES)[:-1]


# ---- the executable probe against a local server

class Handler(BaseHTTPRequestHandler):
    board = good_board()
    health = good_health()
    methods = []

    def log_message(self, *args):
        pass

    def _send(self, status, body):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        Handler.methods.append(("POST", self.path))
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self._send(200, {"access_token": "tok-SECRET-VALUE"}) if self.path == "/bff/auth/dev-login" else self._send(404, {})

    def do_GET(self):
        Handler.methods.append(("GET", self.path))
        assert self.headers.get("Authorization") == "Bearer tok-SECRET-VALUE"
        if self.path.startswith("/bff/alpha-factory"):
            self._send(200, Handler.board)
        elif self.path.startswith("/bff/v5/loop-health/strategy_distillation"):
            self._send(200, Handler.health)
        else:
            self._send(404, {})


@pytest.fixture()
def server():
    Handler.board, Handler.health, Handler.methods = good_board(), good_health(), []
    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def exec_probe(url, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith("ACCEPTANCE_")}
    env.update({"ACCEPTANCE_BFF_URL": url, "ACCEPTANCE_VIEWER_CLIENT_ID": "viewer",
                "ACCEPTANCE_VIEWER_CLIENT_SECRET": "client-SECRET-VALUE"}, **extra)
    return subprocess.run([sys.executable, str(PROBE)], env=env, capture_output=True, text=True, timeout=60)


def test_probe_is_an_executable_release_probe_with_an_owner():
    assert PROBE.stat().st_mode & stat.S_IXUSR
    assert "# acceptance-owner: DISCOVERY-PIPELINE-ACCEPTANCE-PROBE-20261125" in PROBE.read_text().splitlines()[:20][1]


def test_probe_skips_naming_missing_variables():
    env = {k: v for k, v in os.environ.items() if not k.startswith("ACCEPTANCE_")}
    done = subprocess.run([sys.executable, str(PROBE)], env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 77 and "ACCEPTANCE_BFF_URL" in done.stdout


def fresh_world(now_utc):
    """Date the synthetic board and loop health for a real-clock probe subprocess."""
    iso = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    today_str = now_utc.strftime("%Y-%m-%d")
    switch_iso = iso(now_utc - timedelta(hours=3))
    recent_iso = iso(now_utc - timedelta(hours=1))

    live_board = good_board()
    live_board["data"]["discovered"][0]["since"] = recent_iso
    live_board["data"]["discovered"][1]["since"] = iso(now_utc - timedelta(days=5))
    live_board["data"]["scaffolded"][0]["latest_at"] = recent_iso
    live_board["data"]["templates"][0]["evaluation"]["evaluation_context"].update(
        window_end=today_str, history_depth=300,
    )
    live_board["data"]["discovery_summary"]["llm_calls"].update(
        utc_day=today_str,
        release_switched_at=switch_iso,
        ritual_events_oldest_scanned_at=iso(now_utc - timedelta(hours=4)),
    )
    live_health = good_health()
    live_health["data"]["last_success"]["at"] = recent_iso
    live_health["data"]["downstream_actual_state"]["checked_at"] = recent_iso
    return live_board, live_health


def test_probe_runs_in_clean_stdlib_only_interpreter_without_site_packages(server):
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("ACCEPTANCE_") and k not in ("PYTHONPATH", "PYTHONHOME")
    }
    skip_done = subprocess.run(
        [sys.executable, "-S", str(PROBE)],
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert skip_done.returncode == 77, skip_done.stdout + skip_done.stderr
    assert "ACCEPTANCE_BFF_URL" in skip_done.stdout
    assert "ModuleNotFoundError" not in (skip_done.stdout + skip_done.stderr)

    live_board, live_health = fresh_world(datetime.now(timezone.utc))
    recent_iso = live_health["data"]["last_success"]["at"]
    Handler.board = live_board
    Handler.health = live_health
    run_env = {
        **clean_env,
        "ACCEPTANCE_BFF_URL": server,
        "ACCEPTANCE_VIEWER_CLIENT_ID": "viewer",
        "ACCEPTANCE_VIEWER_CLIENT_SECRET": "client-SECRET-VALUE",
    }
    pass_done = subprocess.run(
        [sys.executable, "-S", str(PROBE)],
        env=run_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert pass_done.returncode == 0, pass_done.stdout + pass_done.stderr
    assert "VERDICT passed" in pass_done.stdout
    assert '"history_depth": 300' in pass_done.stdout
    assert '"ritual_events_since_switch": 0' in pass_done.stdout

    ritual_board = copy.deepcopy(live_board)
    ritual_board["data"]["discovery_summary"]["llm_calls"]["ritual_events_since_switch"] = 1
    ritual_board["data"]["discovery_summary"]["llm_calls"]["ritual_event_timestamps"] = [recent_iso]
    Handler.board = ritual_board
    fail_done = subprocess.run(
        [sys.executable, "-S", str(PROBE)],
        env=run_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert fail_done.returncode == 1, fail_done.stdout + fail_done.stderr
    assert "VERDICT failed failed=hypothesis_cards" in fail_done.stdout
    assert "reason=ritual_marked_events_since_switch:1" in fail_done.stdout


def stale_world(now_utc):
    """Date every timestamp and date in the normal wire shapes 31 days back."""
    board, health = good_board(), good_health()
    stale_at = now_utc - timedelta(days=31)
    stale = stale_at.strftime("%Y-%m-%dT%H:%M:%SZ")
    stale_day = stale_at.strftime("%Y-%m-%d")
    for item in board["data"]["discovered"]:
        item["since"] = stale
    board["data"]["scaffolded"][0]["latest_at"] = stale
    board["data"]["templates"][0]["evaluation"]["evaluation_context"]["window_end"] = stale_day
    board["data"]["discovery_summary"]["llm_calls"].update(
        utc_day=stale_day, release_switched_at=stale,
        ritual_events_oldest_scanned_at=stale,
    )
    health["data"]["last_success"]["at"] = stale
    health["data"]["downstream_actual_state"]["checked_at"] = stale
    return board, health


def test_stale_world_fails_at_the_original_clock_window_and_real_now():
    real_now = datetime.now(timezone.utc)
    moments = [NOW, NOW.replace(hour=10), NOW.replace(hour=17, minute=34), real_now]
    # Keep one world stale at every checkpoint, even when this test is run
    # more than 31 days after the historical failure window.
    board, health = stale_world(min(moments))
    for moment in moments:
        report = dpd.judge(board, health, moment)
        assert report["verdict"] == "failed", (moment, report)
        for name, reason in (
            ("template_search", "last_search_stale"),
            ("governed_market_dataset", "governed_snapshot_stale"),
            ("templates_evaluated", "evaluation_stale"),
            ("distillation_dead_letters", "distillation_state_stale"),
        ):
            result = stage(report, name)
            assert result["status"] == "failed" and result["reason"] == reason, (moment, result)


def test_probe_fails_on_a_dated_world_get_only_and_never_prints_secrets(server):
    # The subprocess uses the real UTC clock; all served dates are 31 days
    # before test time, independently of the fixed NOW used by other tests.
    Handler.board, Handler.health = stale_world(datetime.now(timezone.utc))
    done = exec_probe(server)
    out = done.stdout + done.stderr
    assert done.returncode == 1 and "VERDICT failed" in out
    assert "tok-SECRET-VALUE" not in out and "client-SECRET-VALUE" not in out
    assert [m for m in Handler.methods if m[0] == "POST"] == [("POST", "/bff/auth/dev-login")]
    assert [m[1] for m in Handler.methods if m[0] == "GET"] == [dpd.ALPHA_FACTORY, dpd.DISTILLATION_HEALTH]


def test_probe_main_passes_a_working_world(server, monkeypatch, capsys):
    for key, value in {"ACCEPTANCE_BFF_URL": server, "ACCEPTANCE_VIEWER_CLIENT_ID": "viewer",
                       "ACCEPTANCE_VIEWER_CLIENT_SECRET": "client-SECRET-VALUE"}.items():
        monkeypatch.setenv(key, value)
    assert dpd.main(now=NOW) == 0
    out = capsys.readouterr().out
    assert "VERDICT passed" in out and "STRATEGIES no strategy passed" in out


def test_probe_login_and_read_failures_exit_one(server, monkeypatch, capsys):
    monkeypatch.setenv("ACCEPTANCE_BFF_URL", server)
    monkeypatch.setenv("ACCEPTANCE_VIEWER_CLIENT_ID", "viewer")
    monkeypatch.setenv("ACCEPTANCE_VIEWER_CLIENT_SECRET", "client-SECRET-VALUE")
    Handler.board = None
    Handler.health = None
    assert dpd.main(now=NOW) == 1
    monkeypatch.setenv("ACCEPTANCE_BFF_URL", "http://127.0.0.1:1")
    assert dpd.main(now=NOW) == 1
    assert "auth_failed:request_failed" in capsys.readouterr().out


def test_both_routes_the_probe_reads_are_get_routes_of_the_real_bff_application():
    os.environ.setdefault("RANKING_STORE_DSN", "postgresql://test:test@localhost:5432/test")
    os.environ.setdefault("RANKING_STORE_BOOTSTRAP", "0")
    from services.control_plane.bff import main as bff_main
    from services.control_plane.bff.test_normalized_route_uniqueness import scan_fastapi_routes

    registered = {e.raw_path for e in scan_fastapi_routes(bff_main.app) if e.method == "GET"}
    assert dpd.ALPHA_FACTORY.split("?")[0] in registered
    assert dpd.DISTILLATION_HEALTH.rsplit("/", 1)[0] + "/{loop_id}" in registered


def test_probe_reports_unsent_separately_from_spend():
    board = good_board()
    board["data"]["discovery_summary"]["llm_calls"]["unsent_calls"] = 96
    values = stage(run(board), "hypothesis_cards")["values"]
    assert values["calls_today"] == 40
    assert values["unsent_calls_today"] == 96
    assert values["cap"] == 400
    del board["data"]["discovery_summary"]["llm_calls"]["unsent_calls"]
    assert stage(run(board), "hypothesis_cards")["values"]["unsent_calls_today"] is None


@pytest.mark.parametrize('integrity_reason', ['template_checksum_mismatch', 'template_tenant_mismatch'])
@pytest.mark.parametrize('attempted', [0, 1])
def test_hosted_20261127_empty_search_cannot_pass_search_or_gate(integrity_reason, attempted):
    """Rebuild the two real demands that the old probe incorrectly passed on 11/27."""
    board = good_board()
    board['data']['scaffolded'] = [
        {'kind': 'template_search', 'demand_id': demand_id, 'attempt_count': 4,
         'latest_run_id': run_id, 'latest_at': at, 'outcome': 'completed',
         'reason': 'search_completed', 'reason_code': 'search_completed',
         'templates_attempted': attempted, 'excluded_by_reason': {integrity_reason: 171}}
        for demand_id, run_id, at in (
            ('rd-796e24e24bf2055d3c42', 'rrun-20261127-032', '2026-11-27T10:07:59Z'),
            ('rd-975bb89106f1c696a680', 'matching-second-run', '2026-11-27T10:11:48Z'))]
    report = run(board)
    search = stage(report, 'template_search')
    gate = stage(report, 'gate_attempts')
    assert search['values']['templates_attempted'] == attempted
    assert search['values']['excluded_by_reason'] == {integrity_reason: 171}
    if attempted:
        assert search['status'] == gate['status'] == 'passed'
        assert gate['values']['working_results'] == 2
    else:
        assert search['reason'] == 'last_search_attempted_nothing'
        assert search['status'] == gate['status'] == 'failed'
        assert gate['values']['working_results'] == 0
        # The new typed unavailable response must retain the same explicit failure.
        board['data']['scaffolded'][-1].update(
            outcome='failed', reason='template_search_unavailable:template_integrity_mismatch:171',
            reason_code='template_search_unavailable')
        assert stage(run(board), 'template_search')['reason'] == 'last_search_attempted_nothing'


@pytest.mark.parametrize("earlier_attempt", [False, True])
@pytest.mark.parametrize("code, owner_reason, expected_code", [
    ("market_evaluation_over_memory", "market_evaluation_over_memory:346726400+257949696:402653184",
     "market_evaluation_over_memory"),
    ("market_evaluation_over_limit", "market_evaluation_over_limit:1001:1000", "market_evaluation_over_limit"),
    ("dataset_unavailable", "dataset_unavailable:missing_snapshot", "dataset_unavailable"),
    ("template_search_unavailable", "template_search_unavailable:owner_offline", "template_search_unavailable"),
    ("template_search_unavailable",
     'template_search_unavailable:survivorship_unattested:delisted;delisted.reasons=["survivorship_read_busy"]',
     "template_search_unavailable"),
    ("template_search_unavailable",
     'template_search_unavailable:survivorship_unattested:delisted;delisted.reasons=["survivorship_read_timeout"]',
     "template_search_unavailable"),
    (None, "market_evaluation_over_memory:346726400+257949696:402653184", "market_evaluation_over_memory"),
    (None, None, "reason_not_recorded"),
    (None, "search_completed", "search_completed"),
])
def test_zero_attempt_refusal_preserves_owner_reason_even_with_earlier_attempts(
        earlier_attempt, code, owner_reason, expected_code):
    board = good_board()
    latest = copy.deepcopy(board["data"]["scaffolded"][0])
    latest.update(latest_at="2026-11-28T23:13:00Z", templates_attempted=0,
                  reason_code=code, reason=owner_reason, excluded_by_reason={})
    board["data"]["scaffolded"] = (board["data"]["scaffolded"] if earlier_attempt else []) + [latest]
    # Evaluate the 23:13Z hosted incident at its observation time; keep NOW unchanged.
    now = NOW.replace(hour=23, minute=14)
    search = dpd.stage_template_search(board, now)
    gate = dpd.stage_gate_attempts(board, now)
    assert search["status"] == "failed"
    assert search["reason"] == "last_search_attempted_nothing:" + expected_code
    assert search["values"]["templates_attempted"] == 0
    assert search["values"]["excluded_by_reason"] == {}
    assert search["values"]["owner_reason"] == owner_reason
    assert search["values"]["reason_code"] == code
    assert gate["values"]["working_results"] == int(earlier_attempt)
    assert gate["status"] == ("passed" if earlier_attempt else "failed")


@pytest.mark.parametrize("earlier_case, expected", [
    ("working", "passed"), ("absent", "failed"), ("other_demand", "failed"),
    ("outside_window", "failed"), ("zero_attempts", "failed"),
    ("unavailable", "failed"), ("unfinished", "failed"), ("same_time", "failed"),
    ("missing_demand", "failed"), ("window_boundary", "passed"),
])
def test_zero_attempt_completed_search_requires_earlier_working_result_for_same_demand(earlier_case, expected):
    board = good_board()
    earlier = board["data"]["scaffolded"][0]
    latest = copy.deepcopy(earlier)
    latest.update(latest_at="2026-11-28T11:00:00Z", templates_attempted=0,
                  reason_code="search_completed", reason="search_completed")
    if earlier_case == "other_demand":
        earlier["demand_id"] = "rd-other"
    elif earlier_case == "outside_window":
        earlier["latest_at"] = dpd._iso(NOW - dpd.GATE_WINDOW - timedelta(seconds=1))
    elif earlier_case == "window_boundary":
        earlier["latest_at"] = dpd._iso(NOW - dpd.GATE_WINDOW)
    elif earlier_case == "zero_attempts":
        earlier["templates_attempted"] = 0
    elif earlier_case == "unavailable":
        earlier.update(reason_code="dataset_unavailable", reason="dataset_unavailable", outcome="failed")
    elif earlier_case == "unfinished":
        earlier.update(reason_code=None, reason=None, outcome="running")
    elif earlier_case == "same_time":
        earlier["latest_at"] = latest["latest_at"]
    elif earlier_case == "missing_demand":
        earlier["demand_id"] = latest["demand_id"] = None
    board["data"]["scaffolded"] = ([] if earlier_case == "absent" else [earlier]) + [latest]
    search = dpd.stage_template_search(board, NOW)
    gate = dpd.stage_gate_attempts(board, NOW)
    assert search["status"] == expected
    if expected == "passed":
        assert gate["status"] == "passed"
        assert gate["values"]["working_results"] == 1
        assert gate["values"]["by_reason"] == {"last_search_attempted_nothing": 1, "survivorship_limited": 1}
    else:
        assert search["reason"] == "last_search_attempted_nothing:search_completed"


@pytest.mark.parametrize("extraction_ratio, expected", [(1.0, "passed"), (1.5, "passed"), (1.6, "failed")])
def test_card_ratio_uses_owner_extraction_step(extraction_ratio, expected):
    board = good_board()
    board["data"]["counts"]["llm_calls_today"].update(value=200, distinct_sources=100)
    board["data"]["discovery_summary"]["llm_calls"].update(
        extraction_calls=int(extraction_ratio * 100), compile_calls=200 - int(extraction_ratio * 100),
        extraction_calls_per_source=extraction_ratio)
    result = stage(run(board), "hypothesis_cards")
    assert result["status"] == expected
    values = result["values"]
    assert values["calls_today"] == 200 and values["calls_per_source"] == 2.0
    assert values["compile_calls"] == 200 - int(extraction_ratio * 100)
    assert values["extraction_calls_per_source"] == extraction_ratio
    assert values["calls_per_source_basis"] == "extraction"
    if expected == "failed":
        assert result["reason"] == "llm_calls_per_source_over_limit"


@pytest.mark.parametrize("ratio", ["missing", None, "1.0", True, float("nan"), float("inf"), -1])
def test_missing_or_unreadable_split_keeps_1128_total_failure(ratio):
    board = good_board()
    board["data"]["counts"]["llm_calls_today"].update(value=400, distinct_sources=207)
    if ratio != "missing":
        board["data"]["discovery_summary"]["llm_calls"]["extraction_calls_per_source"] = ratio
    result = stage(run(board), "hypothesis_cards")
    assert result["status"] == "failed" and result["reason"] == "llm_calls_per_source_over_limit"
    assert result["values"]["calls_per_source"] == 1.932
    assert result["values"]["calls_per_source_basis"] == "total"
    assert result["values"]["extraction_calls_per_source"] is None


def test_canceled_template_search_reports_run_canceled_and_missing_reason_stays_unrecorded():
    from services.control_plane.bff.console_gap.alpha_factory import _search_items

    hosted_reason = "Stop this Dev paper attempt after two confirmed 3 GiB Research memory kills"
    # 1. Typed cancel field on latest run -> last_search_attempted_nothing:run_canceled.
    board = good_board()
    board["data"]["scaffolded"] = [
        {
            "kind": "template_search",
            "demand_id": "rd-1",
            "attempt_count": 1,
            "templates_attempted": 0,
            "excluded_by_reason": {},
            "latest_run_id": "rrun-20261203-052",
            "latest_at": "2026-11-28T10:03:00Z",
            "outcome": "canceled",
            "reason_code": "run_canceled",
            "reason": f"run_canceled: {hosted_reason}",
        }
    ]
    res = dpd.stage_template_search(board, NOW)
    assert res["status"] == "failed"
    assert res["reason"] == "last_search_attempted_nothing:run_canceled"
    assert res["values"]["reason_code"] == "run_canceled"
    assert res["values"]["owner_reason"] == f"run_canceled: {hosted_reason}"

    # 2. Legacy event-only canceled run (rrun-20261203-051) projected by alpha_factory -> run_canceled.
    legacy_run = {
        "run_id": "rrun-20261203-051",
        "tenant_id": "tenant-dev",
        "status": "canceled",
        "created_at": "2026-11-28T10:00:00Z",
        "updated_at": "2026-11-28T10:05:00Z",
        "cancellation_fence": "2026-11-28T10:05:00Z",
        "rejection": None,
        "parameters": {"action_type": "template_search", "demand_id": "rd-1", "persona_id": "persona-a"},
        "events": [
            {"event_type": "run_queued", "summary": "Template search queued."},
            {"event_type": "run_canceled", "summary": hosted_reason, "actor": "operator"},
        ],
    }
    legacy_items = _search_items([{"demand_id": "rd-1", "persona_id": "persona-a"}], [legacy_run], {})
    board_legacy = good_board()
    board_legacy["data"]["scaffolded"] = legacy_items
    res_legacy = dpd.stage_template_search(board_legacy, NOW)
    assert res_legacy["status"] == "failed"
    assert res_legacy["reason"] == "last_search_attempted_nothing:run_canceled"
    assert res_legacy["values"]["reason_code"] == "run_canceled"
    assert hosted_reason in str(res_legacy["values"]["owner_reason"])

    # 3. A run with no recorded reason (or whitespace-only reason_code) still reports reason_not_recorded.
    for blank_code in (None, "", "   "):
        board_empty = good_board()
        board_empty["data"]["scaffolded"] = [
            {
                "kind": "template_search",
                "demand_id": "rd-1",
                "attempt_count": 1,
                "templates_attempted": 0,
                "excluded_by_reason": {},
                "latest_run_id": "rrun-no-reason",
                "latest_at": "2026-11-28T10:03:00Z",
                "outcome": "canceled",
                "reason_code": blank_code,
                "reason": None,
            }
        ]
        res_empty = dpd.stage_template_search(board_empty, NOW)
        assert res_empty["status"] == "failed"
        assert res_empty["reason"] == "last_search_attempted_nothing:reason_not_recorded"


def test_hosted_50673380577_shape_and_2000_char_tail_preserves_failed_stages():
    """Exact Sunday 2026-12-20T20:06:46Z state probe 50673380577 shape (served b6f50fa84b)."""
    now = datetime(2026, 12, 20, 20, 6, 46, tzinfo=timezone.utc)
    board = good_board()
    board["data"]["discovered"] = [
        {"kind": "research_demand", "demand_id": "rd-274954370399a74a80d6", "since": "2026-12-10T10:00:00Z"},
    ]
    board["data"]["scaffolded"] = [
        {
            "kind": "template_search",
            "demand_id": "rd-274954370399a74a80d6",
            "attempt_count": 73,
            "templates_attempted": 1,
            "excluded_by_reason": {},
            "latest_at": "2026-12-18T10:16:44Z",
            "outcome": "completed",
            "reason_code": "run_budget_exhausted",
            "reason": "run_budget_exhausted",
        },
        *[
            {
                "kind": "template_search",
                "demand_id": f"rd-other-{i}",
                "attempt_count": 1,
                "templates_attempted": 1,
                "excluded_by_reason": {},
                "latest_at": "2026-12-18T09:00:00Z",
                "outcome": "completed",
                "reason_code": "search_completed",
                "reason": "search_completed",
            }
            for i in range(4)
        ],
    ]
    board["data"]["templates"] = [
        {
            "template_id": "t1",
            "evaluation": {
                "evaluation_context": {
                    "governed_snapshot_id": "gmd-2026-12-18-f2defd1f285f4b7b5c7af322b51e82fdac5102e3",
                    "window_start": "2024-11-11",
                    "window_end": "2026-12-18",
                    "history_depth": 513,
                }
            },
        }
    ]
    board["data"]["counts"] = {
        "collected_text_records": {"value": 120, "status": "ok"},
        "hypothesis_cards_today": {"value": 0, "status": "ok"},
        "llm_calls_today": {"value": 64, "status": "ok", "cap": 400, "distinct_sources": 43},
        "templates_registered": {"value": 182, "status": "ok"},
        "templates_evaluated": {"value": 171, "status": "ok"},
        "passes": {"value": 0, "status": "ok"},
    }
    closed_reasons = {
        "hypothesis_needs_data": 1,
        "hypothesis_not_expressible": 6,
        "l2_admission_denied": 3,
        "l2_irrelevant": 48,
        "no_hypothesis": 132,
        "superseded_by_newer_version": 1,
    }
    board["data"]["discovery_summary"] = {
        "collected_by_source_family": {"news": 120},
        "closed_last_24h": {"by_reason": closed_reasons},
        "llm_calls": {
            "status": "ok",
            "calls": 64,
            "daily_cap": 400,
            "compile_calls": 7,
            "extraction_calls_per_source": 1.326,
            "unsent_calls": 1,
            "release_switched_at": "2026-12-20T19:36:35Z",
            "ritual_events_status": "ok",
            "ritual_events_since_switch": 0,
            "ritual_events_truncated": False,
            "ritual_events_scan_hit_cap": False,
            "ritual_events_oldest_scanned_at": "2026-12-20T19:00:00Z",
            "ritual_event_timestamps": [],
            "ritual_events_sample_truncated": False,
        },
    }
    health = {
        "data": {
            "last_success": {"at": "2026-12-20T20:06:46Z"},
            "last_failure": None,
            "downstream_actual_state": {
                "status": "ready",
                "authoritative": True,
                "checked_at": "2026-12-20T20:06:46Z",
                "summary": "4204 terminal drafts; 0 dead letters",
            },
        }
    }

    report = dpd.judge(board, health, now)
    assert report["verdict"] == "failed"
    assert report["failed_stages"] == ["hypothesis_cards"]
    assert stage(report, "template_search")["status"] == "passed"
    assert stage(report, "gate_attempts")["status"] == "passed"
    assert stage(report, "gate_attempts")["values"]["verdict"] == "no strategy passed"
    assert stage(report, "gate_attempts")["values"]["passes"] == 0
    assert stage(report, "hypothesis_cards")["reason"] == "no_verified_hypothesis_card_last_24h"
    assert stage(report, "hypothesis_cards")["values"]["verified_last_24h"] == 0

    rendered = dpd.render(report)
    tail = rendered[-2000:]
    assert "FAILED_STAGE hypothesis_cards reason=no_verified_hypothesis_card_last_24h" in tail
    assert '"hypothesis_needs_data":1' in tail
    assert '"hypothesis_not_expressible":6' in tail
    assert "STRATEGIES no strategy passed" in tail
    assert "VERDICT failed failed=hypothesis_cards" in tail

    # Passing report stays unchanged (no FAILED_STAGE lines emitted).
    passing_rendered = dpd.render(run())
    assert "FAILED_STAGE" not in passing_rendered

    # All-8-failed fixture keeps every FAILED_STAGE line plus VERDICT inside the 2000-char tail.
    from scripts import dev_acceptance_stage

    fixture_now = datetime.fromisoformat(FIXTURE["now"].replace("Z", "+00:00"))
    fixture_report = dpd.judge(FIXTURE["board"], FIXTURE["health"], fixture_now)
    fixture_rendered = dpd.render(fixture_report)
    fixture_tail = dev_acceptance_stage._clip(
        json.dumps(fixture_report, sort_keys=True, ensure_ascii=False) + "\n" + fixture_rendered + "\n"
    )
    for name in dpd.STAGES:
        assert f"FAILED_STAGE {name} " in fixture_tail
    assert "VERDICT failed" in fixture_tail

    # Also verify dev_acceptance_stage._clip on the 50673380577 full stdout.
    clipped_5067 = dev_acceptance_stage._clip(
        json.dumps(report, sort_keys=True, ensure_ascii=False) + "\n" + rendered + "\n"
    )
    assert "FAILED_STAGE hypothesis_cards reason=no_verified_hypothesis_card_last_24h" in clipped_5067
    assert "STRATEGIES no strategy passed" in clipped_5067
    assert "VERDICT failed failed=hypothesis_cards" in clipped_5067


def test_all_eight_failed_stages_with_long_fields_survive_dev_acceptance_clip():
    """AC4 regression: 8 failing stages with long errors/IDs/reasons never clip any FAILED_STAGE."""
    from scripts import dev_acceptance_stage

    board = good_board()
    health = good_health()
    # 1. external_records: collected_text_records unavailable with 82-char read error.
    board["data"]["counts"]["collected_text_records"] = {
        "value": None,
        "status": "unavailable",
        "reason": "owner_read_failed:" + "r" * 64,
    }
    # 2. hypothesis_cards + 3. no_fallback_drafts: claim_missing with long source_id.
    board["data"]["discovered"][0].update(
        claim_status="claim_missing",
        source_id="src-" + "a" * 80,
    )
    # 4. governed_market_dataset + 6. templates_evaluated: stale gmd snapshot with long ID.
    board["data"]["templates"][0]["evaluation"]["evaluation_context"].update(
        governed_snapshot_id="gmd-2026-10-01-" + "f" * 40,
        window_end="2026-10-01",
    )
    # 5. template_search + 7. gate_attempts: templates_attempted=0 + 80-char BFF reason_code.
    board["data"]["scaffolded"][0].update(
        templates_attempted=0,
        outcome="failed",
        reason_code="x" * 80,
        reason="x" * 80 + ":detail",
    )
    # 8. distillation_dead_letters: unresolved dead letters with long last_failure.
    health["data"]["downstream_actual_state"]["summary"] = "4204 terminal drafts; 142 unresolved dead letters"
    health["data"]["last_failure"] = {
        "at": "2026-11-28T11:25:00Z",
        "reason": "distillation_worker_failed:" + "e" * 60,
    }

    report = dpd.judge(board, health, NOW)
    assert report["failed_stages"] == list(dpd.STAGES)

    rendered = dpd.render(report)
    tail_from_first = rendered[rendered.index("FAILED_STAGE "):]
    assert len(tail_from_first) <= dev_acceptance_stage.DETAIL_LIMIT, len(tail_from_first)

    clipped = dev_acceptance_stage._clip(
        json.dumps(report, sort_keys=True, ensure_ascii=False) + "\n" + rendered + "\n"
    )
    for name in dpd.STAGES:
        assert f"FAILED_STAGE {name} " in clipped, f"missing {name} in:\n{clipped}"
    assert "STRATEGIES no strategy passed" in clipped
    assert f"VERDICT failed failed={','.join(dpd.STAGES)}" in clipped


def test_real_compiler_refetch_supersession_and_friday_sunday_monday_freshness(tmp_path, monkeypatch):
    """Deterministic P08 check: deferred refetch supersession, no duplicate cards, weekend freshness, outcomes."""
    import time
    from services.source_ingestion import hypothesis_card
    from services.source_ingestion.discovery_summary import read_discovery_summary
    from services.source_ingestion.tests.test_hypothesis_compiler import _proposal
    from services.source_ingestion.tests.test_hypothesis_extraction import (
        BODY,
        _card,
        _compiler_queue_worker,
        _process_each,
        _source,
    )

    friday = datetime(2026, 12, 18, 10, 16, 44, tzinfo=timezone.utc)
    clock = [friday.timestamp()]
    monkeypatch.setattr(hypothesis_card, "_today", lambda: time.strftime("%Y-%m-%d", time.gmtime(clock[0])))
    switch_iso = "2026-12-18T06:00:00Z"

    span_b = "Stocks with higher average revenue growth outperform over the next month"
    revised_b = BODY + " " + span_b + "."
    answers = iter([
        {"is_abstained": False, "hypothesis_card": _card(sid="s-fresh", testability="testable")},
        _proposal(),
        {"is_abstained": False, "hypothesis_card": _card(sid="s-refetch", testability="testable")},
        _proposal(op="ts_rank"),
        {"is_abstained": False, "hypothesis_card": _card(
            text=revised_b, span=span_b, claim=span_b, sid="s-refetch",
            rule_sketch="rank by mean monthly revenue growth", testability="testable",
        )},
        _proposal(op="ts_mean"),
    ])

    def transport(payload):
        return {"output": {"structured_data": next(answers)}}

    worker, queue, store, ledger, compiler, _ = _compiler_queue_worker(tmp_path, transport, clock=clock)

    def version(n: int, body: str, sid: str = "s-refetch"):
        return _source(sid=sid, tenant_id="tenant-dev", body=body, content_sha256=f"sha256:{n:064x}")

    # Clean Friday source for real freshness replay (1 extraction + 1 compile -> extraction_calls_per_source == 1.0).
    fresh_job, = _process_each(worker, queue, version(10, BODY, sid="s-fresh"))
    assert fresh_job.status == "done", fresh_job.skip_reason
    summary_fri = read_discovery_summary(
        queue_path=queue.path, ledger_path=tmp_path / "l.sqlite",
        tenant_id="tenant-dev", now=friday.timestamp(), release_switched_at=switch_iso,
    )
    assert summary_fri["hypothesis_cards"]["newest"][0]["claim_status"] == "ok"

    # Helper to project real queue/ledger summary into discovery-pipeline board shape.
    def board_at(moment: datetime, *, summary: dict) -> dict:
        board = good_board()
        collected = summary["collected_text_records"]
        closed = summary["closed_text_records"]
        cards = summary["hypothesis_cards"]
        llm = summary["llm_calls"]
        board["data"]["counts"]["collected_text_records"] = {"value": max(1, collected["last_24h"]["total"]), "status": "ok"}
        board["data"]["counts"]["hypothesis_cards_today"] = {"value": cards["today"], "status": "ok"}
        board["data"]["counts"]["llm_calls_today"] = {
            "value": llm["calls"],
            "status": llm["status"],
            "cap": llm["daily_cap"],
            "distinct_sources": 1 if llm["calls"] else 0,
        }
        board["data"]["discovered"] = [
            {
                "kind": "hypothesis_card",
                "source_id": c["source_id"],
                "title": c["title"],
                "claim": c["claim"],
                "claim_status": c["claim_status"],
                "since": c["carded_at"],
            }
            for c in cards["newest"]
        ] + [d for d in board["data"]["discovered"] if d.get("kind") == "research_demand"]
        board["data"]["discovery_summary"] = {
            "collected_by_source_family": collected["last_24h"]["by_source_family"],
            "closed_last_24h": closed["last_24h"],
            "llm_calls": {
                **llm,
                "release_switched_at": switch_iso,
                "ritual_events_status": "ok",
                "ritual_events_since_switch": 0,
                "ritual_events_truncated": False,
                "ritual_events_scan_hit_cap": False,
                "ritual_events_oldest_scanned_at": "2026-12-18T05:00:00Z",
                "ritual_event_timestamps": [],
                "ritual_events_sample_truncated": False,
            },
        }
        return board

    # Friday -> Saturday -> Sunday -> Monday 10:16:44Z (pass) -> Monday 10:16:45Z (fail) freshness for clean card.
    for checked_at, expected in (
        ("2026-12-19T12:00:00Z", "passed"),
        ("2026-12-20T20:06:46Z", "passed"),
        ("2026-12-21T10:16:44Z", "passed"),
        ("2026-12-21T10:16:45Z", "failed"),
    ):
        moment = datetime.fromisoformat(checked_at.replace("Z", "+00:00"))
        hc = dpd.stage_hypothesis_cards(board_at(moment, summary=summary_fri), moment)
        assert hc["status"] == expected, (checked_at, hc)

    # Deferred refetch & supersession on s-refetch: A delivered, B extracted and deferred at the 3-call/source cap.
    job_a, job_b = _process_each(worker, queue, version(1, BODY), version(2, revised_b))
    assert job_a.status == "done", job_a.skip_reason
    assert job_b.status == "retry_wait" and job_b.skip_reason.startswith("attempts_deferred:")
    assert len(store.list_all()) == 2 and len(compiler.store.drafts()) == 2

    # Refetch B on next day (Saturday): supersedes deferred B, is NOT skipped as duplicate of A, compiles to 1 new rule+seed.
    clock[0] = (friday + timedelta(seconds=86401)).timestamp()
    replacement, = _process_each(worker, queue, version(3, revised_b))
    assert queue.get("s-refetch", job_b.source_digest).skip_reason.startswith("superseded_by_newer_version:")
    assert replacement.status == "done", replacement.skip_reason
    assert len(compiler.store.drafts()) == 3
    assert len(store.list_all()) == 3

    # Retrying/re-enqueuing A and B produces zero duplicate cards, rules, or seeds.
    retry_b, retry_a = _process_each(worker, queue, version(4, revised_b), version(5, BODY))
    assert retry_b.status == "skipped" and retry_a.status == "skipped"
    assert len(compiler.store.drafts()) == 3
    assert len(store.list_all()) == 3
    summary_after = read_discovery_summary(
        queue_path=queue.path, ledger_path=tmp_path / "l.sqlite",
        tenant_id="tenant-dev", now=clock[0], release_switched_at=switch_iso,
    )
    assert summary_after["hypothesis_cards"]["total"] == 3
    assert summary_after["hypothesis_cards"]["newest"][0]["claim_status"] == "ok"

    # Distinct discovery outcomes without loosening gates:
    # (a) needs_data / not_expressible / no_hypothesis closures alone fail hypothesis_cards, pass no_fallback_drafts.
    empty_cards_board = good_board()
    empty_cards_board["data"]["discovered"] = [d for d in empty_cards_board["data"]["discovered"] if d["kind"] != "hypothesis_card"]
    empty_cards_board["data"]["counts"]["hypothesis_cards_today"] = {"value": 0, "status": "ok"}
    empty_cards_board["data"]["discovery_summary"]["closed_last_24h"] = {
        "by_reason": {"hypothesis_needs_data": 2, "hypothesis_not_expressible": 3, "no_hypothesis": 5},
    }
    assert stage(run(empty_cards_board), "hypothesis_cards")["reason"] == "no_verified_hypothesis_card_last_24h"
    assert stage(run(empty_cards_board), "no_fallback_drafts")["status"] == "passed"

    # (b) Working search refusals & budget exhaustion pass with "no strategy passed"; unavailable timeout fails.
    for code in ("survivorship_limited", "below_threshold", "run_budget_exhausted"):
        b = good_board()
        b["data"]["scaffolded"][0].update(templates_attempted=1, outcome="completed", reason_code=code, reason=code)
        assert stage(run(b), "template_search")["status"] == "passed"
        gate = stage(run(b), "gate_attempts")
        assert gate["status"] == "passed" and gate["values"]["verdict"] == "no strategy passed"
    timeout_board = good_board()
    timeout_board["data"]["scaffolded"][0].update(
        templates_attempted=0, outcome="failed",
        reason_code="template_search_unavailable", reason="template_search_unavailable:TimeoutError:search_timeout",
    )
    assert stage(run(timeout_board), "template_search")["reason"] == "last_search_attempted_nothing:template_search_unavailable"
