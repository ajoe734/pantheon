"""Probe verdicts and bounded concurrent page reads; no hosted credentials."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import runpy
import threading
import urllib.error

import pytest

PROBE = Path(__file__).parent / "probes/cockpit-roster-under-concurrent-reads"
probe = runpy.run_path(str(PROBE))

FIXED_NOW = datetime(2026, 12, 9, 3, 30, 5, tzinfo=timezone.utc)


def _iso(dt):
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def overview_body(
    *,
    status="current",
    built_at=None,
    refresh_after_seconds=28.0,
    age_seconds=2.0,
    section_built_at=None,
    section_errors=None,
):
    """Hosted-shaped GET /bff/management/cockpit?view=overview read-model payload."""
    if built_at is None:
        built_at = _iso(datetime.now(timezone.utc) - timedelta(seconds=2))
    sec_built = section_built_at if section_built_at is not None else {}
    sec_errs = section_errors if section_errors is not None else {}

    def surf(name, base):
        out = dict(base)
        out["built_at"] = sec_built[name] if name in sec_built else built_at
        if name in sec_errs:
            out["last_refresh_error"] = dict(sec_errs[name])
        return out

    tp_surf = surf("trading_pulse", {"status": "ok", "source": "bff_composed", "snapshot_at": built_at})
    today_surf = surf("today", {"status": "ok", "source": "persona_cycle_owner", "snapshot_at": built_at})
    att_surf = surf("attention", {"status": "ok", "source": "bff_composed", "snapshot_at": built_at})
    cap_surf = surf("capital_snapshot", {"status": "ok", "source": "portfolio_book_valuation", "snapshot_at": built_at})
    rt_surf = surf("runtime_health", {"status": "ok", "source": "bff_composed", "snapshot_at": built_at})

    # Real hosted cash-only paper books: last_fill_at (2026-12-03 / 2026-12-07) apart from as_of.
    fill_times = ("2026-12-03T23:36:20Z", "2026-12-07T23:35:59Z", "2026-12-07T23:35:59Z")
    read_model = {
        "built_at": built_at,
        "age_seconds": age_seconds,
        "status": status,
        "refresh_after_seconds": refresh_after_seconds,
        "key": {"tenant_id": "tenant-dev", "roles": ["read_only"], "view": "overview"},
    }
    if sec_errs:
        read_model["section_errors"] = {k: dict(v) for k, v in sec_errs.items()}

    return {
        "data": {
            "id": "management-cockpit",
            "view": "overview",
            "snapshot_at": built_at,
            "incomplete_sections": [],
            "trading_pulse": {
                "id": "trading-pulse",
                "summary": {
                    "operator_scope": {
                        "status": "verified",
                        "persona_count": 3,
                        "runtime_count": 3,
                        "verified_runtime_count": 3,
                    }
                },
                "rankings": [
                    {
                        "persona_id": f"p{i}",
                        "runtime_id": f"rt{i}",
                        "as_of": built_at,
                        "last_fill_at": fill_times[i],
                    }
                    for i in range(3)
                ],
                "baseline_comparisons": [],
            },
            "today": {
                "summary": {"persona_count": 3},
                "meta": {"surfaces": {"today": dict(today_surf)}},
            },
            "attention": {
                "summary": {"total_count": 8, "active_count": 4, "stale_count": 4, "read_only": True},
                "meta": {"surfaces": {"attention": dict(att_surf)}},
            },
            "system_health": {
                "status": "ok",
                "trading_runtimes_running": 3,
                "trading_runtimes_total": 3,
            },
            "runtime_health": {
                "groups": [
                    {
                        "group_id": "runtime",
                        "status": "ok",
                        "details": {"total_runtimes": 3},
                    }
                ],
                "meta": {"surfaces": {"health_status": dict(rt_surf)}},
            },
            "portfolio_book_summary": {
                "totalNav": 301403.22,
                "totalCash": 301403.22,
                "grossExposure": 0.0,
                "pnlToday": None,
                "total_pnl": 1403.22,
                "currency": "TWD",
                "as_of": built_at,
                "last_fill_at": "2026-12-07T23:35:59Z",
                "persona_breakdown": [],
                "unavailable_reasons": {"pnlToday": "no_current_session_valuation"},
            },
        },
        "meta": {
            "view": "overview",
            "snapshot_at": built_at,
            "incomplete_sections": [],
            "read_model": read_model,
            "surfaces": {
                "management_cockpit": {"status": "ok", "source": "bff_composed", "snapshot_at": built_at},
                "trading_pulse": dict(tp_surf),
                "management_trading_pulse": dict(tp_surf),
                "today": dict(today_surf),
                "attention": dict(att_surf),
                "capital_snapshot": dict(cap_surf),
                "runtime_health": dict(rt_surf),
            },
        },
    }


def building_overview_body(snapshot_at="2026-12-09T03:30:05Z"):
    """Exact CockpitReadModel._building() + compose_management_cockpit_sections(view='overview') shape."""
    unavail = {
        "status": "unavailable",
        "source": "incomplete_read",
        "reason": "read_model_building",
        "snapshot_at": snapshot_at,
    }
    return {
        "data": {
            "id": "management-cockpit",
            "view": "overview",
            "snapshot_at": snapshot_at,
            "incomplete_sections": [
                "runtime_health",
                "trading_pulse",
                "today",
                "attention",
                "capital_snapshot",
            ],
            "runtime_health": {"meta": {"surfaces": {"health_status": dict(unavail)}}},
            "system_health": {
                "status": "unavailable",
                "summary": "System status unavailable.",
                "trading_runtimes_running": None,
                "trading_runtimes_total": None,
                "trading_runtimes_paused": None,
                "session_state": None,
                "active_attention_count": None,
                "stale_attention_count": None,
                "kill_switch_status": None,
            },
            "today": {"meta": {"surfaces": {"today": dict(unavail)}}},
            "attention": {"meta": {"surfaces": {"attention": dict(unavail)}}},
            "trading_pulse": {"meta": {"surfaces": {"management_trading_pulse": dict(unavail)}}},
            "portfolio_book_summary": {
                "totalNav": None,
                "totalCash": None,
                "grossExposure": None,
                "pnlToday": None,
                "total_pnl": None,
                "currency": None,
                "as_of": None,
                "last_fill_at": None,
                "persona_breakdown": [],
                "unavailable_reasons": {"capital_snapshot": "read_model_building"},
            },
        },
        "meta": {
            "view": "overview",
            "snapshot_at": snapshot_at,
            "incomplete_sections": [
                "runtime_health",
                "trading_pulse",
                "today",
                "attention",
                "capital_snapshot",
            ],
            "read_model": {
                "built_at": None,
                "age_seconds": None,
                "status": "building",
                "refresh_after_seconds": 0.0,
            },
            "surfaces": {
                "management_cockpit": {"status": "unavailable", "source": "missing", "snapshot_at": snapshot_at},
                "runtime_health": dict(unavail),
                "today": dict(unavail),
                "attention": dict(unavail),
                "trading_pulse": dict(unavail),
                "management_trading_pulse": dict(unavail),
                "capital_snapshot": dict(unavail),
            },
        },
    }


def countdown_body():
    return {
        "data": {
            "view": "countdown",
            "quarter": "2026Q4",
            "formula_version": "pm12-return-on-capital-v2",
            "eligible_count": 3,
            "disqualified_count": 0,
            "total_count": 3,
            "items": [
                {"persona_id": f"p{i}", "quarter": "2026Q4", "eligible": True}
                for i in range(3)
            ],
        },
        "meta": {"view": "countdown"},
    }


def default_cockpit_body():
    return {
        "data": {
            "trading_pulse": {
                "runtime_rows": [{"persona_id": f"p{i}", "runtime_id": f"rt{i}"} for i in range(3)],
                "rankings": [{"persona_id": f"p{i}", "runtime_id": f"rt{i}"} for i in range(3)],
                "summary": {
                    "operator_scope": {
                        "status": "verified",
                        "persona_count": 3,
                        "runtime_count": 3,
                        "verified_runtime_count": 3,
                    }
                },
            },
            "today": {
                "summary": {"persona_count": 3},
                "meta": {"surfaces": {"today": {"status": "ok"}}},
            },
            "system_health": {"status": "ok", "trading_runtimes_total": 3},
            "runtime_health": {
                "groups": [
                    {
                        "group_id": "runtime",
                        "status": "ok",
                        "details": {"total_runtimes": 3},
                    }
                ]
            },
        },
        "meta": {"surfaces": {"management_cockpit": {"status": "ok"}}},
    }


def body():
    return overview_body()


def test_hosted_shaped_overview_body_passes_check():
    report = probe["check"](overview_body())
    assert report["passed"], report
    assert report["cold"] is False
    assert report["read_model_status"] == "current"
    assert report["cockpit_view"] == "overview"
    assert report["cockpit_meta_view"] == "overview"
    assert report["capital_status"] == "ok"
    assert report["capital_total_nav"] == 301403.22
    assert report["roster_personas"] == 3
    assert report["roster_runtimes"] == 3
    assert report["rankings_count"] == 3


def test_paths_and_owner_header_match_overview_contract():
    assert probe["PATHS"] == (
        "/bff/management/cockpit?view=overview",
        "/bff/management/quarterly-ranking?view=countdown",
        "/bff/management/shell-summary",
        "/bff/management/data-sources/summary?page_size=200",
    )
    head = "\n".join(PROBE.read_text(encoding="utf-8").splitlines()[:20])
    assert "# acceptance-owner: ACCEPTANCE-COCKPIT-READ-MODEL-20261209" in head


def test_successful_roster_and_explicit_directory_unavailability():
    assert probe["check"](body())["passed"]
    b = body()
    b["data"]["trading_pulse"] = {
        "summary": {
            "operator_scope": {
                "status": "unavailable",
                "reason": "persona_directory_unavailable",
            }
        }
    }
    b["data"]["today"]["summary"]["persona_count"] = 0
    b["data"]["today"]["meta"]["surfaces"]["today"]["status"] = "unavailable"
    b["meta"]["surfaces"]["today"]["status"] = "unavailable"
    b["data"]["system_health"].update(status="degraded", trading_runtimes_total=None)
    b["data"]["runtime_health"]["groups"][0].update(
        status="degraded", details={"total_runtimes": None}
    )
    b["meta"]["surfaces"]["capital_snapshot"] = {
        "status": "unavailable",
        "reason": "persona_directory_unavailable",
        "built_at": None,
    }
    b["data"]["portfolio_book_summary"] = {"totalNav": None}
    assert probe["check"](b)["passed"]


@pytest.mark.parametrize("section", ["today", "system_health", "runtime_health"])
@pytest.mark.parametrize("total", [0, 175, None])
def test_each_healthy_section_rejects_false_counts(section, total):
    b = body()
    if section == "today":
        b["data"][section]["summary"]["persona_count"] = total
    elif section == "system_health":
        b["data"][section]["trading_runtimes_total"] = total
    else:
        b["data"][section]["groups"][0]["details"]["total_runtimes"] = total
    report = probe["check"](b)
    assert not report["passed"]
    assert f"{section}_healthy_roster_unverified_or_mismatched" in report["failed"]


def test_original_hosted_failure_shape_is_a_defect():
    b = body()
    b["data"]["trading_pulse"] = {
        "summary": {"operator_scope": {"status": "partial", "verified_runtime_count": 0}}
    }
    b["data"]["today"]["summary"]["persona_count"] = 0
    b["data"]["system_health"]["trading_runtimes_total"] = 175
    assert not probe["check"](b)["passed"]


def test_verified_zero_cannot_hide_healthy_empty_page():
    b = body()
    b["data"]["trading_pulse"] = {
        "rankings": [],
        "summary": {
            "operator_scope": {
                "status": "verified",
                "persona_count": 0,
                "runtime_count": 0,
                "verified_runtime_count": 0,
            }
        },
    }
    report = probe["check"](b)
    assert not report["passed"]
    assert "pulse_verified_roster_invalid_or_empty" in report["failed"]


def test_roster_scope_and_rankings_rules():
    # Fewer rankings than runtime_count is allowed when every row is valid.
    b = overview_body()
    b["data"]["trading_pulse"]["rankings"] = b["data"]["trading_pulse"]["rankings"][:2]
    assert probe["check"](b)["passed"]

    # Multiple runtimes for one persona (persona_count=2, runtime_count=3) matches today=2 and runtime=3.
    b = overview_body()
    b["data"]["trading_pulse"]["summary"]["operator_scope"]["persona_count"] = 2
    b["data"]["today"]["summary"]["persona_count"] = 2
    b["data"]["trading_pulse"]["rankings"][1]["persona_id"] = "p0"
    assert probe["check"](b)["passed"]

    # Mismatched verified_runtime_count fails.
    b = overview_body()
    b["data"]["trading_pulse"]["summary"]["operator_scope"]["verified_runtime_count"] = 2
    report = probe["check"](b)
    assert not report["passed"] and "pulse_verified_roster_invalid_or_empty" in report["failed"]

    # Missing persona_id in rankings fails.
    b = overview_body()
    b["data"]["trading_pulse"]["rankings"][0] = {"runtime_id": "rt0"}
    report = probe["check"](b)
    assert not report["passed"] and "pulse_verified_roster_invalid_or_empty" in report["failed"]

    # Missing runtime_id in rankings fails.
    b = overview_body()
    b["data"]["trading_pulse"]["rankings"][0] = {"persona_id": "p0"}
    report = probe["check"](b)
    assert not report["passed"] and "pulse_verified_roster_invalid_or_empty" in report["failed"]

    # Duplicate runtime_id across rankings fails.
    b = overview_body()
    b["data"]["trading_pulse"]["rankings"][1]["runtime_id"] = "rt0"
    report = probe["check"](b)
    assert not report["passed"] and "pulse_verified_roster_invalid_or_empty" in report["failed"]

    # More rankings than runtime_count fails.
    b = overview_body()
    b["data"]["trading_pulse"]["rankings"].append({"persona_id": "p3", "runtime_id": "rt3"})
    report = probe["check"](b)
    assert not report["passed"] and "pulse_verified_roster_invalid_or_empty" in report["failed"]

    # Missing rankings key on overview fails.
    b = overview_body()
    del b["data"]["trading_pulse"]["rankings"]
    report = probe["check"](b)
    assert not report["passed"] and "pulse_verified_roster_invalid_or_empty" in report["failed"]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: b["data"].pop("view"),
        lambda b: b["meta"].pop("view"),
        lambda b: b["data"].__setitem__("view", "full"),
        lambda b: b["meta"].__setitem__("view", "full"),
    ],
)
def test_missing_or_wrong_overview_view_marker_fails(mutate):
    b = overview_body()
    mutate(b)
    report = probe["check"](b)
    assert not report["passed"]
    assert "cockpit_view_not_overview" in report["failed"]

    def fetch(path):
        if path == probe["OVERVIEW_PATH"]:
            return b
        if path == probe["COUNTDOWN_PATH"]:
            return countdown_body()
        if path == probe["DEFAULT_COCKPIT_PATH"]:
            return default_cockpit_body()
        return {}

    assert probe["run"](fetch, rounds=1, emit=lambda _: None) == 1


@pytest.mark.parametrize(
    "mutate",
    [
        lambda c: c["data"].pop("view"),
        lambda c: c["meta"].pop("view"),
        lambda c: c["data"].__setitem__("view", "full"),
        lambda c: c["meta"].__setitem__("view", "full"),
    ],
)
def test_missing_or_wrong_countdown_view_marker_fails(mutate):
    c = countdown_body()
    mutate(c)
    report = probe["check_countdown"](c)
    assert not report["passed"]
    assert "countdown_view_not_countdown" in report["failed"]

    def fetch(path):
        if path == probe["OVERVIEW_PATH"]:
            return overview_body()
        if path == probe["COUNTDOWN_PATH"]:
            return c
        if path == probe["DEFAULT_COCKPIT_PATH"]:
            return default_cockpit_body()
        return {}

    reports = []
    assert probe["run"](fetch, rounds=1, emit=reports.append) == 1
    assert "countdown_view_not_countdown" in json.loads(reports[0])["failed"]


@pytest.mark.parametrize("bad_nav", [None, "301403.22", True, False, float("nan"), float("inf")])
def test_capital_snapshot_ok_requires_numeric_total_nav(bad_nav):
    b = overview_body()
    b["data"]["portfolio_book_summary"]["totalNav"] = bad_nav
    report = probe["check"](b)
    assert not report["passed"]
    assert "capital_snapshot_total_nav_not_numeric" in report["failed"]


def test_capital_snapshot_requires_explicit_status():
    b = overview_body()
    b["meta"]["surfaces"].pop("capital_snapshot")
    report = probe["check"](b)
    assert not report["passed"]
    assert "capital_snapshot_availability_not_explicit" in report["failed"]

    for status in ("unavailable", "partial", "degraded"):
        b = overview_body()
        b["meta"]["surfaces"]["capital_snapshot"] = {"status": status, "reason": "capital_read_error"}
        b["data"]["portfolio_book_summary"] = {"totalNav": None}
        assert probe["check"](b)["passed"]

    # Under the read model contract, unavailable with read_timeout must fail.
    b_timeout = overview_body()
    b_timeout["meta"]["surfaces"]["capital_snapshot"] = {"status": "unavailable", "reason": "read_timeout"}
    b_timeout["data"]["portfolio_book_summary"] = {"totalNav": None}
    rep_timeout = probe["check"](b_timeout)
    assert not rep_timeout["passed"]
    assert "capital_snapshot_unavailable_read_timeout" in rep_timeout["failed"]


def test_four_concurrent_gets_five_rounds_twenty_seconds_apart():
    # Each round's four reads must all enter before any can finish.
    barrier = threading.Barrier(4)
    lock = threading.Lock()
    called, reports, sleeps = [], [], []
    clock = [0.0]

    def fetch(path):
        with lock:
            called.append(path)
        if path != probe["DEFAULT_COCKPIT_PATH"]:
            barrier.wait()
        if path == probe["OVERVIEW_PATH"]:
            return overview_body()
        if path == probe["COUNTDOWN_PATH"]:
            return countdown_body()
        if path == probe["DEFAULT_COCKPIT_PATH"]:
            return default_cockpit_body()
        return {}

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    assert probe["run"](
        fetch,
        fetch_second_login=lambda: overview_body(),
        clock=lambda: clock[0],
        sleep=sleep,
        emit=reports.append,
    ) == 0
    assert sleeps == [20.0] * 4
    assert len(called) == 21
    for offset in range(0, 20, 4):
        assert set(called[offset:offset + 4]) == set(probe["PATHS"])
    assert called[20] == probe["DEFAULT_COCKPIT_PATH"]
    parsed = [json.loads(r) for r in reports]
    assert [r["round"] for r in parsed[:5]] == [1, 2, 3, 4, 5]
    assert all(r["read_set"] == "overview" and r["passed"] for r in parsed[:5])
    for r in parsed[:5]:
        assert set(r["wall_times"].keys()) == set(probe["PATHS"])
        assert isinstance(r["overview_wall_seconds"], (int, float))
    assert parsed[5]["second_login"] is True and parsed[5]["passed"] is True
    assert parsed[6]["default_cockpit"] is True and parsed[6]["passed"] is True


@pytest.mark.parametrize("rounds", [0, 6, -1, True])
def test_round_count_is_bounded(rounds):
    with pytest.raises(probe["Unverifiable"]):
        probe["run"](lambda _: {}, rounds=rounds)


def test_transport_unverifiable_does_not_mask_a_cockpit_defect():
    def fetch(path):
        if path == probe["OVERVIEW_PATH"]:
            b = body()
            b["data"]["today"]["summary"]["persona_count"] = 0
            return b
        raise probe["Unverifiable"]("http_503")

    assert probe["run"](fetch, rounds=1, emit=lambda _: None) == 1

    # Transport failure on overview must not mask a countdown view-marker defect either.
    def fetch_countdown_defect(path):
        if path == probe["COUNTDOWN_PATH"]:
            return {"data": {"items": []}, "meta": {}}
        raise probe["Unverifiable"]("http_503")

    assert probe["run"](fetch_countdown_defect, rounds=1, emit=lambda _: None) == 1
    assert probe["run"](lambda _: (_ for _ in ()).throw(OSError()), rounds=1, emit=lambda _: None) == 77


@pytest.mark.parametrize(
    "mutate,expected_failure",
    [
        (lambda d: d["data"]["today"]["summary"].__setitem__("persona_count", 0),
         "today_healthy_roster_unverified_or_mismatched"),
        (lambda d: d["data"]["system_health"].__setitem__("trading_runtimes_total", 175),
         "system_health_healthy_roster_unverified_or_mismatched"),
        (lambda d: d["data"]["runtime_health"]["groups"][0]["details"].__setitem__("total_runtimes", 0),
         "runtime_health_healthy_roster_unverified_or_mismatched"),
        (lambda d: d["data"]["trading_pulse"]["summary"]["operator_scope"].update(
            persona_count=0, runtime_count=0, verified_runtime_count=0),
         "pulse_verified_roster_invalid_or_empty"),
        (lambda d: (
            d["data"]["trading_pulse"].__setitem__(
                "summary", {"operator_scope": {"status": "partial", "verified_runtime_count": 0}}
            ),
            d["data"]["system_health"].__setitem__("trading_runtimes_total", 175),
        ), "system_health_healthy_roster_unverified_or_mismatched"),
    ],
)
def test_default_cockpit_wrong_data_is_a_defect(mutate, expected_failure):
    bad_default = default_cockpit_body()
    mutate(bad_default)

    def fetch(path):
        if path == probe["OVERVIEW_PATH"]:
            return overview_body()
        if path == probe["COUNTDOWN_PATH"]:
            return countdown_body()
        if path == probe["DEFAULT_COCKPIT_PATH"]:
            return bad_default
        return {}

    reports = []
    assert probe["run"](fetch, rounds=1, emit=reports.append) == 1
    default_line = json.loads(reports[-1])
    assert default_line["default_cockpit"] is True
    assert default_line["passed"] is False
    assert expected_failure in default_line["failed"]


def test_default_cockpit_unavailable_or_timeout_does_not_change_exit_code():
    def run_with_default(default_fn, *, shell_error=None, overview_defect=False):
        reports = []

        def fetch(path):
            if path == probe["OVERVIEW_PATH"]:
                b = overview_body()
                if overview_defect:
                    b["data"]["today"]["summary"]["persona_count"] = 0
                return b
            if path == probe["COUNTDOWN_PATH"]:
                return countdown_body()
            if path == probe["DEFAULT_COCKPIT_PATH"]:
                return default_fn()
            if shell_error is not None and path == "/bff/management/shell-summary":
                raise shell_error
            return {}

        code = probe["run"](fetch, rounds=1, emit=reports.append)
        return code, json.loads(reports[-1])

    # Transport timeout and HTTP unavailability do not fail passing rounds.
    code, line = run_with_default(lambda: (_ for _ in ()).throw(TimeoutError("timed out")))
    assert code == 0
    assert line["default_cockpit"] is True and line["cockpit_status"] == "unavailable"
    assert line["cockpit_reason"] == "read_timeout"

    code, line = run_with_default(
        lambda: (_ for _ in ()).throw(urllib.error.URLError(TimeoutError("timed out")))
    )
    assert code == 0 and line["cockpit_reason"] == "read_timeout"

    code, line = run_with_default(lambda: (_ for _ in ()).throw(probe["Unverifiable"]("http_504")))
    assert code == 0 and line["cockpit_status"] == "unavailable" and line["cockpit_reason"] == "http_504"

    # BFF read_timeout degraded default cockpit (empty sections) does not change exit code.
    degraded_empty = {
        "data": {"id": "management-cockpit", "trading_pulse": {}, "runtime_health": {}},
        "meta": {"surfaces": {"management_cockpit": {"status": "degraded", "reason": "read_timeout"}}},
    }
    code, line = run_with_default(lambda: degraded_empty)
    assert code == 0 and line["default_cockpit"] is True
    assert line["cockpit_status"] == "degraded" and line["cockpit_reason"] == "read_timeout"

    # Partial read_timeout default cockpit where fast sections completed with real positive counts.
    degraded_partial = {
        "data": {
            "incomplete_sections": ["trading_pulse", "today", "attention"],
            "trading_pulse": {},
            "system_health": {"status": "ok", "trading_runtimes_total": 3},
            "runtime_health": {"groups": [{"group_id": "runtime", "status": "ok", "details": {"total_runtimes": 3}}]},
        },
        "meta": {
            "incomplete_sections": ["trading_pulse", "today", "attention"],
            "surfaces": {
                "management_cockpit": {"status": "degraded", "reason": "read_timeout"},
                "trading_pulse": {"status": "unavailable", "reason": "read_timeout"},
            },
        },
    }
    code, line = run_with_default(lambda: degraded_partial)
    assert code == 0 and line["passed"] is True

    # Even on a read_timeout default cockpit, status=ok with zero personas is still wrong data (exit 1).
    degraded_wrong_zero = {
        "data": {
            "incomplete_sections": ["trading_pulse"],
            "trading_pulse": {},
            "today": {"summary": {"persona_count": 0}, "meta": {"surfaces": {"today": {"status": "ok"}}}},
        },
        "meta": {"surfaces": {"management_cockpit": {"status": "degraded", "reason": "read_timeout"}}},
    }
    code, line = run_with_default(lambda: degraded_wrong_zero)
    assert code == 1 and "today_healthy_roster_unverified_or_mismatched" in line["failed"]

    # Default cockpit timeout preserves 77 from an unverifiable round and 1 from a round defect.
    code, _ = run_with_default(
        lambda: (_ for _ in ()).throw(TimeoutError("timed out")),
        shell_error=probe["Unverifiable"]("http_503"),
    )
    assert code == 77
    code, _ = run_with_default(
        lambda: (_ for _ in ()).throw(TimeoutError("timed out")),
        overview_defect=True,
    )
    assert code == 1


def test_main_uses_stage_viewer_and_only_login_writes(monkeypatch):
    requests = []
    login_count = [0]
    env = {
        "ACCEPTANCE_BFF_URL": "https://stage.invalid",
        "ACCEPTANCE_VIEWER_CLIENT_ID": "viewer",
        "ACCEPTANCE_VIEWER_CLIENT_SECRET": "test-only",
        "ACCEPTANCE_COCKPIT_ROUNDS": "1",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    class Response:
        def __init__(self, data):
            self.data = data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, limit):
            assert limit == 5 * 1024 * 1024 + 1
            return json.dumps(self.data).encode()

    def urlopen(req, *, timeout):
        requests.append(req)
        assert timeout == 30
        if req.full_url.endswith("/dev-login"):
            login_count[0] += 1
            assert json.loads(req.data)["client_id"] == "viewer"
            return Response({"access_token": f"test-token-{login_count[0]}"})
        if req.full_url.endswith("/bff/me"):
            assert req.get_header("Authorization") == "Bearer test-token-1"
            return Response({"data": {"tenant_id": "tenant", "allowed_tenants": ["tenant"]}})
        if req.full_url.endswith(probe["OVERVIEW_PATH"]):
            return Response(overview_body())
        if req.full_url.endswith(probe["COUNTDOWN_PATH"]):
            return Response(countdown_body())
        if req.full_url.endswith(probe["DEFAULT_COCKPIT_PATH"]):
            assert req.get_header("Authorization") == "Bearer test-token-1"
            return Response(default_cockpit_body())
        return Response({})

    monkeypatch.setattr(probe["urllib"].request, "urlopen", urlopen)
    assert probe["main"]() == 0
    assert [r.get_method() for r in requests].count("POST") == 2
    assert len(requests) == 9
    second_overview_reqs = [
        r for r in requests
        if r.full_url.endswith(probe["OVERVIEW_PATH"]) and r.get_header("Authorization") == "Bearer test-token-2"
    ]
    assert len(second_overview_reqs) == 1


def test_missing_environment_exits_77(monkeypatch):
    monkeypatch.delenv("ACCEPTANCE_BFF_URL", raising=False)
    assert probe["main"]() == 77


# --- Read model rules (ACCEPTANCE-COCKPIT-READ-MODEL-20261209) ----------------


def root_47880246529_round4_body():
    """Overview body shaped like Root 47880246529 round 4 (trading_pulse read_timeout)."""
    snap = _iso(FIXED_NOW - timedelta(seconds=2))
    pulse_surface = {
        "status": "unavailable",
        "source": "incomplete_read",
        "reason": "read_timeout",
        "snapshot_at": snap,
    }
    b = overview_body(built_at=snap)
    b["data"]["incomplete_sections"] = ["trading_pulse"]
    b["meta"]["incomplete_sections"] = ["trading_pulse"]
    b["data"]["trading_pulse"] = {"meta": {"surfaces": {"management_trading_pulse": dict(pulse_surface)}}}
    b["data"]["today"] = {
        "summary": {"persona_count": 0},
        "meta": {"surfaces": {"today": {"status": "unavailable", "reason": "trading_pulse_unavailable"}}},
    }
    b["meta"]["surfaces"].update({
        "management_cockpit": {"status": "degraded", "reason": "read_timeout"},
        "trading_pulse": dict(pulse_surface),
        "management_trading_pulse": dict(pulse_surface),
        "today": {"status": "unavailable", "reason": "trading_pulse_unavailable"},
    })
    return b


def test_root_47880246529_round4_read_timeout_fails():
    report = probe["check"](root_47880246529_round4_body(), now=FIXED_NOW)
    assert not report["passed"], report
    assert "trading_pulse_unavailable_read_timeout" in report["failed"]
    assert "management_cockpit_read_timeout" in report["failed"]
    assert "pulse_scope_not_explicit" not in report["failed"]
    assert "system_health_healthy_roster_unverified_or_mismatched" not in report["failed"]
    assert "runtime_health_healthy_roster_unverified_or_mismatched" not in report["failed"]


def test_incomplete_pulse_still_requires_positive_health_totals():
    b = root_47880246529_round4_body()
    b["data"]["system_health"]["trading_runtimes_total"] = 0
    b["data"]["runtime_health"]["groups"][0]["details"]["total_runtimes"] = 0
    report = probe["check"](b, now=FIXED_NOW)
    assert not report["passed"]
    assert "trading_pulse_unavailable_read_timeout" in report["failed"]
    assert "system_health_healthy_roster_unverified_or_mismatched" in report["failed"]
    assert "runtime_health_healthy_roster_unverified_or_mismatched" in report["failed"]


@pytest.mark.parametrize("section", ["trading_pulse", "today", "attention", "capital_snapshot", "runtime_health"])
@pytest.mark.parametrize("reason", ["read_model_building", "read_timeout"])
def test_each_overview_section_forbidden_unavailable_reason_fails(section, reason):
    snap = _iso(FIXED_NOW - timedelta(seconds=2))
    b = overview_body(built_at=snap)
    unavail = {"status": "unavailable", "source": "incomplete_read", "reason": reason, "snapshot_at": snap}
    if section == "trading_pulse":
        b["meta"]["surfaces"]["trading_pulse"] = dict(unavail)
        b["meta"]["surfaces"]["management_trading_pulse"] = dict(unavail)
        b["data"]["trading_pulse"] = {"meta": {"surfaces": {"management_trading_pulse": dict(unavail)}}}
        b["data"]["today"]["meta"]["surfaces"]["today"]["status"] = "unavailable"
        b["meta"]["surfaces"]["today"]["status"] = "unavailable"
    elif section == "today":
        b["meta"]["surfaces"]["today"] = dict(unavail)
        b["data"]["today"] = {"meta": {"surfaces": {"today": dict(unavail)}}}
    elif section == "attention":
        b["meta"]["surfaces"]["attention"] = dict(unavail)
        b["data"]["attention"] = {"meta": {"surfaces": {"attention": dict(unavail)}}}
    elif section == "capital_snapshot":
        b["meta"]["surfaces"]["capital_snapshot"] = dict(unavail)
        b["data"]["portfolio_book_summary"] = {
            "totalNav": None,
            "unavailable_reasons": {"capital_snapshot": reason},
        }
    else:
        b["meta"]["surfaces"]["runtime_health"] = dict(unavail)
        b["data"]["runtime_health"] = {"meta": {"surfaces": {"health_status": dict(unavail)}}}
        b["data"]["system_health"]["trading_runtimes_total"] = None

    report = probe["check"](b, now=FIXED_NOW)
    assert not report["passed"], report
    assert f"{section}_unavailable_{reason}" in report["failed"]


@pytest.mark.parametrize(
    "sec_key",
    ["trading_pulse", "today", "attention", "portfolio_book_summary", "system_health", "runtime_health"],
)
def test_missing_overview_data_section_fails(sec_key):
    b = overview_body(built_at=_iso(FIXED_NOW - timedelta(seconds=2)))
    b["data"].pop(sec_key)
    report = probe["check"](b, now=FIXED_NOW)
    assert not report["passed"]
    assert f"{sec_key}_section_missing" in report["failed"]


def test_building_round_1_reported_as_cold_while_round_2_fails():
    snap1 = _iso(FIXED_NOW)
    built2 = _iso(FIXED_NOW + timedelta(seconds=18))
    built3 = _iso(FIXED_NOW + timedelta(seconds=18))
    round_bodies = [
        building_overview_body(snapshot_at=snap1),
        overview_body(status="current", built_at=built2, refresh_after_seconds=28.0, age_seconds=2.0),
        overview_body(status="refreshing", built_at=built3, refresh_after_seconds=0.0, age_seconds=22.0),
    ]
    round_clocks = [
        FIXED_NOW,
        FIXED_NOW + timedelta(seconds=20),
        FIXED_NOW + timedelta(seconds=40),
        FIXED_NOW + timedelta(seconds=41),
    ]
    idx = [0]
    utc_idx = [0]
    reports = []

    def fetch(path):
        if path == probe["OVERVIEW_PATH"]:
            i = idx[0]
            idx[0] += 1
            return round_bodies[i]
        if path == probe["COUNTDOWN_PATH"]:
            return countdown_body()
        if path == probe["DEFAULT_COCKPIT_PATH"]:
            return default_cockpit_body()
        return {}

    def next_utc():
        i = utc_idx[0]
        utc_idx[0] += 1
        return round_clocks[min(i, len(round_clocks) - 1)]

    clock = [0.0]

    def sleep(seconds):
        clock[0] += seconds

    code = probe["run"](
        fetch,
        fetch_second_login=lambda: overview_body(
            status="current",
            built_at=_iso(FIXED_NOW + timedelta(seconds=40)),
            refresh_after_seconds=29.0,
            age_seconds=1.0,
        ),
        rounds=3,
        clock=lambda: clock[0],
        utc_now=next_utc,
        sleep=sleep,
        emit=reports.append,
    )
    assert code == 0, reports
    parsed = [json.loads(line) for line in reports]
    assert parsed[0]["round"] == 1
    assert parsed[0]["passed"] is True
    assert parsed[0]["cold"] is True
    assert parsed[0]["read_model_status"] == "building"
    assert parsed[0]["failed"] == []

    assert parsed[1]["round"] == 2
    assert parsed[1]["passed"] is True
    assert parsed[1]["cold"] is False
    assert parsed[1]["read_model_status"] == "current"

    assert parsed[2]["round"] == 3
    assert parsed[2]["passed"] is True
    assert parsed[2]["cold"] is False
    assert parsed[2]["read_model_status"] == "refreshing"

    assert parsed[3]["second_login"] is True and parsed[3]["passed"] is True

    # Round 2 answering building MUST fail (exit 1) and must not be reported as cold.
    idx[0] = 0
    r2_fail_bodies = [
        overview_body(status="current", built_at=_iso(FIXED_NOW - timedelta(seconds=2))),
        building_overview_body(snapshot_at=_iso(FIXED_NOW + timedelta(seconds=20))),
    ]
    reports_fail = []

    def fetch_r2_building(path):
        if path == probe["OVERVIEW_PATH"]:
            i = idx[0]
            idx[0] += 1
            return r2_fail_bodies[i]
        if path == probe["COUNTDOWN_PATH"]:
            return countdown_body()
        if path == probe["DEFAULT_COCKPIT_PATH"]:
            return default_cockpit_body()
        return {}

    code_fail = probe["run"](
        fetch_r2_building,
        rounds=2,
        clock=lambda: 0.0,
        utc_now=lambda: FIXED_NOW,
        sleep=lambda _: None,
        emit=reports_fail.append,
    )
    assert code_fail == 1
    r2 = json.loads(reports_fail[1])
    assert r2["round"] == 2 and r2["passed"] is False and r2["cold"] is False
    assert "read_model_status_building" in r2["failed"]
    assert "trading_pulse_unavailable_read_model_building" in r2["failed"]

    # Round 1 building with read_timeout or wrong data still fails (exit 1).
    bad_r1 = building_overview_body(snapshot_at=snap1)
    bad_r1["data"]["system_health"].update(status="ok", trading_runtimes_total=0)
    rep_bad = probe["check"](bad_r1, allow_building=True, now=FIXED_NOW)
    assert not rep_bad["passed"]
    assert "system_health_healthy_roster_unverified_or_mismatched" in rep_bad["failed"]

    bad_r1_timeout = building_overview_body(snapshot_at=snap1)
    bad_r1_timeout["meta"]["surfaces"]["trading_pulse"]["reason"] = "read_timeout"
    rep_timeout = probe["check"](bad_r1_timeout, allow_building=True, now=FIXED_NOW)
    assert not rep_timeout["passed"]
    assert "trading_pulse_unavailable_read_timeout" in rep_timeout["failed"]


@pytest.mark.parametrize("status,passes", [("unavailable", True), ("ok", False)])
def test_building_answer_must_not_report_system_health_ok(status, passes):
    building = building_overview_body(snapshot_at=_iso(FIXED_NOW))
    building["data"]["system_health"]["status"] = status
    report = probe["check"](building, allow_building=True, now=FIXED_NOW)
    assert report["cold"] is True
    assert report["system_health_status"] == status
    assert report["passed"] is passes, report
    assert report["failed"] == ([] if passes else ["system_health_ok_while_building"])

    def fetch(path):
        if path == probe["OVERVIEW_PATH"]:
            return building
        if path == probe["COUNTDOWN_PATH"]:
            return countdown_body()
        if path == probe["DEFAULT_COCKPIT_PATH"]:
            return default_cockpit_body()
        return {}

    assert probe["run"](fetch, rounds=1, utc_now=lambda: FIXED_NOW, emit=lambda _: None) == (0 if passes else 1)


def test_warm_and_refreshing_reads_and_built_at_skew_and_age_bounds():
    # Warm current read at exact +5s skew boundary passes.
    warm_plus5 = overview_body(
        status="current",
        built_at=_iso(FIXED_NOW + timedelta(seconds=5)),
        refresh_after_seconds=30.0,
        age_seconds=0.0,
    )
    assert probe["check"](warm_plus5, now=FIXED_NOW)["passed"]

    # built_at at +6s ahead of probe clock fails.
    warm_plus6 = overview_body(
        status="current",
        built_at=_iso(FIXED_NOW + timedelta(seconds=6)),
        refresh_after_seconds=30.0,
        age_seconds=0.0,
    )
    rep_future = probe["check"](warm_plus6, now=FIXED_NOW)
    assert not rep_future["passed"]
    assert "read_model_built_at_in_future" in rep_future["failed"]

    # Refreshing read (refresh_after=0.0): exact 60.0s age passes; 61.0s fails.
    refresh_ok = overview_body(
        status="refreshing",
        built_at=_iso(FIXED_NOW - timedelta(seconds=60)),
        refresh_after_seconds=0.0,
        age_seconds=60.0,
    )
    rep_ref_ok = probe["check"](refresh_ok, now=FIXED_NOW)
    assert rep_ref_ok["passed"], rep_ref_ok
    assert rep_ref_ok["read_model_status"] == "refreshing"
    assert rep_ref_ok["read_model_age_seconds"] == 60.0

    refresh_stale = overview_body(
        status="refreshing",
        built_at=_iso(FIXED_NOW - timedelta(seconds=61)),
        refresh_after_seconds=0.0,
        age_seconds=61.0,
    )
    rep_ref_stale = probe["check"](refresh_stale, now=FIXED_NOW)
    assert not rep_ref_stale["passed"]
    assert "read_model_age_exceeded" in rep_ref_stale["failed"]

    # Current read with refresh_after=25.0: age 85s passes; age 86s fails.
    cur_ok = overview_body(
        status="current",
        built_at=_iso(FIXED_NOW - timedelta(seconds=85)),
        refresh_after_seconds=25.0,
        age_seconds=85.0,
    )
    assert probe["check"](cur_ok, now=FIXED_NOW)["passed"]
    cur_stale = overview_body(
        status="current",
        built_at=_iso(FIXED_NOW - timedelta(seconds=86)),
        refresh_after_seconds=25.0,
        age_seconds=86.0,
    )
    rep_cur_stale = probe["check"](cur_stale, now=FIXED_NOW)
    assert not rep_cur_stale["passed"]
    assert "read_model_age_exceeded" in rep_cur_stale["failed"]

    # Missing read_model, invalid status, invalid built_at, negative refresh_after fail.
    no_rm = overview_body(built_at=_iso(FIXED_NOW))
    no_rm["meta"].pop("read_model")
    assert "read_model_missing" in probe["check"](no_rm, now=FIXED_NOW)["failed"]

    bad_status = overview_body(status="stale", built_at=_iso(FIXED_NOW))
    assert "read_model_status_invalid" in probe["check"](bad_status, now=FIXED_NOW)["failed"]

    bad_built = overview_body(built_at=_iso(FIXED_NOW))
    bad_built["meta"]["read_model"]["built_at"] = "not-a-ts"
    assert "read_model_built_at_invalid" in probe["check"](bad_built, now=FIXED_NOW)["failed"]

    bad_refresh = overview_body(built_at=_iso(FIXED_NOW), refresh_after_seconds=-1.0)
    assert "read_model_refresh_after_invalid" in probe["check"](bad_refresh, now=FIXED_NOW)["failed"]


@pytest.mark.parametrize("section", ["trading_pulse", "today", "attention", "capital_snapshot", "runtime_health"])
def test_section_built_at_after_read_model_or_invalid_fails(section):
    rm_built = _iso(FIXED_NOW - timedelta(seconds=10))
    later = _iso(FIXED_NOW - timedelta(seconds=9))
    b = overview_body(built_at=rm_built, section_built_at={section: later})
    report = probe["check"](b, now=FIXED_NOW)
    assert not report["passed"]
    assert f"{section}_built_at_after_read_model" in report["failed"]

    b_bad = overview_body(built_at=rm_built, section_built_at={section: "bad-timestamp"})
    rep_bad = probe["check"](b_bad, now=FIXED_NOW)
    assert not rep_bad["passed"]
    assert f"{section}_built_at_invalid" in rep_bad["failed"]


def test_section_refresh_error_younger_passes_and_older_than_10_minutes_fails():
    rm_built = _iso(FIXED_NOW - timedelta(seconds=2))
    err_at = _iso(FIXED_NOW - timedelta(seconds=2))

    # Younger than 10 minutes (5 min and exact 10 min = 600s boundary): printed with reason and passes.
    young_built = _iso(FIXED_NOW - timedelta(seconds=300))
    b_young = overview_body(
        built_at=rm_built,
        section_built_at={"trading_pulse": young_built, "today": young_built},
        section_errors={
            "trading_pulse": {"at": err_at, "reason": "section_error"},
            "today": {"at": err_at, "reason": "dependency_unavailable"},
        },
    )
    rep_young = probe["check"](b_young, now=FIXED_NOW)
    assert rep_young["passed"], rep_young
    assert rep_young["failed"] == []
    assert rep_young["section_refresh_errors"]["trading_pulse"]["reason"] == "section_error"
    assert rep_young["section_refresh_errors"]["trading_pulse"]["age_seconds"] == 300.0
    assert rep_young["section_refresh_errors"]["today"]["reason"] == "dependency_unavailable"

    exact_10m_built = _iso(FIXED_NOW - timedelta(seconds=600))
    b_exact = overview_body(
        built_at=rm_built,
        section_built_at={"capital_snapshot": exact_10m_built},
        section_errors={"capital_snapshot": {"at": err_at, "reason": "capital_read_error"}},
    )
    rep_exact = probe["check"](b_exact, now=FIXED_NOW)
    assert rep_exact["passed"], rep_exact
    assert rep_exact["section_refresh_errors"]["capital_snapshot"]["reason"] == "capital_read_error"
    assert rep_exact["section_refresh_errors"]["capital_snapshot"]["age_seconds"] == 600.0

    # Older than 10 minutes (601s): printed with reason AND fails the round.
    old_built = _iso(FIXED_NOW - timedelta(seconds=601))
    b_old = overview_body(
        built_at=rm_built,
        section_built_at={"trading_pulse": old_built},
        section_errors={"trading_pulse": {"at": err_at, "reason": "build_deadline_exceeded"}},
    )
    rep_old = probe["check"](b_old, now=FIXED_NOW)
    assert not rep_old["passed"]
    assert rep_old["failed"] == ["trading_pulse_refresh_error_stale"]
    assert rep_old["section_refresh_errors"]["trading_pulse"]["reason"] == "build_deadline_exceeded"
    assert rep_old["section_refresh_errors"]["trading_pulse"]["age_seconds"] == 601.0

    # Wrong-data rules still apply to a kept section with a young last_refresh_error.
    b_wrong = overview_body(
        built_at=rm_built,
        section_built_at={"today": young_built},
        section_errors={"today": {"at": err_at, "reason": "dependency_unavailable"}},
    )
    b_wrong["data"]["today"]["summary"]["persona_count"] = 0
    rep_wrong = probe["check"](b_wrong, now=FIXED_NOW)
    assert not rep_wrong["passed"]
    assert "today_healthy_roster_unverified_or_mismatched" in rep_wrong["failed"]
    assert rep_wrong["section_refresh_errors"]["today"]["reason"] == "dependency_unavailable"


def test_slow_overview_reads_and_wall_times_in_rounds_2_to_5():
    def run_with_overview_latencies(latencies_by_round):
        lock = threading.Lock()
        round_num = [0]
        seen_in_round = [0]
        thread_clocks = {}
        reports = []

        def fake_clock():
            tid = threading.get_ident()
            with lock:
                return thread_clocks.get(tid, 0.0)

        def fetch(path):
            tid = threading.get_ident()
            with lock:
                if path != probe["DEFAULT_COCKPIT_PATH"]:
                    if seen_in_round[0] % len(probe["PATHS"]) == 0:
                        round_num[0] += 1
                    seen_in_round[0] += 1
                    r = round_num[0]
                    delay = latencies_by_round[r - 1] if path == probe["OVERVIEW_PATH"] else 0.1
                    thread_clocks[tid] = thread_clocks.get(tid, 0.0) + delay
            if path == probe["OVERVIEW_PATH"]:
                return overview_body(built_at=_iso(FIXED_NOW - timedelta(seconds=2)))
            if path == probe["COUNTDOWN_PATH"]:
                return countdown_body()
            if path == probe["DEFAULT_COCKPIT_PATH"]:
                return default_cockpit_body()
            return {}

        code = probe["run"](
            fetch,
            fetch_second_login=lambda: overview_body(built_at=_iso(FIXED_NOW - timedelta(seconds=2))),
            rounds=5,
            clock=fake_clock,
            utc_now=lambda: FIXED_NOW,
            sleep=lambda _: None,
            emit=reports.append,
        )
        return code, [json.loads(line) for line in reports]

    # Slow round 1 (8.0s cold build) + exact 1.5s boundary on rounds 2..5 passes.
    code, parsed = run_with_overview_latencies([8.0, 1.5, 0.2, 0.3, 0.4])
    assert code == 0, parsed
    assert parsed[0]["overview_wall_seconds"] == 8.0
    assert "overview_slow" not in parsed[0]
    assert parsed[1]["overview_wall_seconds"] == 1.5
    assert parsed[1]["overview_slow"] is False
    for r in parsed[:5]:
        assert set(r["wall_times"].keys()) == set(probe["PATHS"])

    # Exactly 1 slow round among rounds 2..5 (round 3 = 1.8s) is reported and passes.
    code, parsed = run_with_overview_latencies([2.5, 0.3, 1.8, 0.2, 0.4])
    assert code == 0, parsed
    assert parsed[2]["round"] == 3
    assert parsed[2]["overview_slow"] is True
    assert parsed[2]["slow_rounds"] == [3]
    assert parsed[2]["passed"] is True

    # 2 slow rounds among rounds 2..5 (round 2 = 1.8s, round 4 = 1.6s) fails (exit 1).
    code, parsed = run_with_overview_latencies([0.4, 1.8, 0.2, 1.6, 0.3])
    assert code == 1, parsed
    assert parsed[1]["round"] == 2 and parsed[1]["overview_slow"] is True and parsed[1]["passed"] is True
    assert parsed[3]["round"] == 4 and parsed[3]["overview_slow"] is True and parsed[3]["passed"] is False
    assert parsed[3]["slow_rounds"] == [2, 4]
    assert "overview_slow_rounds_exceeded" in parsed[3]["failed"]


def test_second_login_answering_building_fails_and_warm_passes(monkeypatch):
    def fetch(path):
        if path == probe["OVERVIEW_PATH"]:
            return overview_body(built_at=_iso(FIXED_NOW - timedelta(seconds=2)))
        if path == probe["COUNTDOWN_PATH"]:
            return countdown_body()
        if path == probe["DEFAULT_COCKPIT_PATH"]:
            return default_cockpit_body()
        return {}

    # Second login returning building fails with exit 1.
    reports = []
    code = probe["run"](
        fetch,
        fetch_second_login=lambda: building_overview_body(snapshot_at=_iso(FIXED_NOW)),
        rounds=2,
        clock=lambda: 0.0,
        utc_now=lambda: FIXED_NOW,
        sleep=lambda _: None,
        emit=reports.append,
    )
    assert code == 1, reports
    second = json.loads(reports[2])
    assert second["second_login"] is True
    assert second["passed"] is False
    assert second["cold"] is False
    assert second["read_model_status"] == "building"
    assert "read_model_status_building" in second["failed"]

    # Second login transport error exits 77 when rounds passed.
    reports_err = []
    code_err = probe["run"](
        fetch,
        fetch_second_login=lambda: (_ for _ in ()).throw(probe["Unverifiable"]("http_503")),
        rounds=1,
        clock=lambda: 0.0,
        utc_now=lambda: FIXED_NOW,
        sleep=lambda _: None,
        emit=reports_err.append,
    )
    assert code_err == 77
    assert json.loads(reports_err[1])["second_login"] is True
    assert json.loads(reports_err[1])["unverifiable"] == "http_503"

    # main() end-to-end: second login returning building exits 1.
    env = {
        "ACCEPTANCE_BFF_URL": "https://stage.invalid",
        "ACCEPTANCE_VIEWER_CLIENT_ID": "viewer",
        "ACCEPTANCE_VIEWER_CLIENT_SECRET": "test-only",
        "ACCEPTANCE_COCKPIT_ROUNDS": "1",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    login_num = [0]

    class Response:
        def __init__(self, data):
            self.data = data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, limit):
            return json.dumps(self.data).encode()

    def urlopen(req, *, timeout):
        if req.full_url.endswith("/dev-login"):
            login_num[0] += 1
            return Response({"access_token": f"tok-{login_num[0]}"})
        if req.full_url.endswith("/bff/me"):
            return Response({"data": {"tenant_id": "tenant", "allowed_tenants": ["tenant"]}})
        if req.full_url.endswith(probe["OVERVIEW_PATH"]):
            if req.get_header("Authorization") == "Bearer tok-2":
                return Response(building_overview_body(snapshot_at=_iso(datetime.now(timezone.utc))))
            return Response(overview_body())
        if req.full_url.endswith(probe["COUNTDOWN_PATH"]):
            return Response(countdown_body())
        if req.full_url.endswith(probe["DEFAULT_COCKPIT_PATH"]):
            return Response(default_cockpit_body())
        return Response({})

    monkeypatch.setattr(probe["urllib"].request, "urlopen", urlopen)
    assert probe["main"]() == 1
