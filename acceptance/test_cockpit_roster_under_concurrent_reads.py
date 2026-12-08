"""Probe verdicts and bounded concurrent page reads; no hosted credentials."""
import json
from pathlib import Path
import runpy
import threading
import urllib.error

import pytest

PROBE = Path(__file__).parent / "probes/cockpit-roster-under-concurrent-reads"
probe = runpy.run_path(str(PROBE))


def overview_body():
    """Hosted-shaped GET /bff/management/cockpit?view=overview payload (no runtime_rows)."""
    return {
        "data": {
            "view": "overview",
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
                    {"persona_id": f"p{i}", "runtime_id": f"rt{i}"} for i in range(3)
                ],
                "baseline_comparisons": [],
            },
            "today": {
                "summary": {"persona_count": 3},
                "meta": {"surfaces": {"today": {"status": "ok"}}},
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
                ]
            },
            "portfolio_book_summary": {"totalNav": 301403.22},
        },
        "meta": {
            "view": "overview",
            "surfaces": {"capital_snapshot": {"status": "ok"}},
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
    assert "# acceptance-owner: ACCEPTANCE-COCKPIT-ROSTER-PROBE-LAST-GOOD-20261207" in head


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
    b["data"]["system_health"].update(status="degraded", trading_runtimes_total=None)
    b["data"]["runtime_health"]["groups"][0].update(
        status="degraded", details={"total_runtimes": None}
    )
    b["meta"]["surfaces"]["capital_snapshot"] = {"status": "unavailable"}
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
        b["meta"]["surfaces"]["capital_snapshot"] = {"status": status, "reason": "read_timeout"}
        b["data"]["portfolio_book_summary"] = {"totalNav": None}
        assert probe["check"](b)["passed"]


def test_four_concurrent_gets_five_rounds_twenty_seconds_apart():
    # Each round's four reads must all enter before any can finish. No timing
    # threshold; a broken sequential runner is stopped by the batch watchdog.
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

    assert probe["run"](fetch, clock=lambda: clock[0], sleep=sleep, emit=reports.append) == 0
    assert sleeps == [20.0] * 4
    assert len(called) == 21
    for offset in range(0, 20, 4):
        assert set(called[offset:offset + 4]) == set(probe["PATHS"])
    assert called[20] == probe["DEFAULT_COCKPIT_PATH"]
    parsed = [json.loads(r) for r in reports]
    assert [r["round"] for r in parsed[:5]] == [1, 2, 3, 4, 5]
    assert all(r["read_set"] == "overview" and r["passed"] for r in parsed[:5])
    assert parsed[5]["default_cockpit"] is True and parsed[5]["passed"] is True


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
            assert json.loads(req.data)["client_id"] == "viewer"
            return Response({"access_token": "test-token"})
        assert req.get_header("Authorization") == "Bearer test-token"
        if req.full_url.endswith("/bff/me"):
            return Response({"data": {"tenant_id": "tenant", "allowed_tenants": ["tenant"]}})
        if req.full_url.endswith(probe["OVERVIEW_PATH"]):
            return Response(overview_body())
        if req.full_url.endswith(probe["COUNTDOWN_PATH"]):
            return Response(countdown_body())
        if req.full_url.endswith(probe["DEFAULT_COCKPIT_PATH"]):
            return Response(default_cockpit_body())
        return Response({})

    monkeypatch.setattr(probe["urllib"].request, "urlopen", urlopen)
    assert probe["main"]() == 0
    assert [r.get_method() for r in requests].count("POST") == 1
    assert len(requests) == 7


def test_missing_environment_exits_77(monkeypatch):
    monkeypatch.delenv("ACCEPTANCE_BFF_URL", raising=False)
    assert probe["main"]() == 77


def root_47880246529_round4_body():
    """Overview body shaped like Root 47880246529 round 4 (trading_pulse missed read budget)."""
    snap = "2026-12-07T19:33:00Z"
    pulse_surface = {
        "status": "unavailable",
        "source": "incomplete_read",
        "reason": "read_timeout",
        "snapshot_at": snap,
    }
    b = overview_body()
    b["data"]["snapshot_at"] = snap
    b["meta"]["snapshot_at"] = snap
    b["data"]["incomplete_sections"] = ["trading_pulse"]
    b["meta"]["incomplete_sections"] = ["trading_pulse"]
    b["meta"]["last_good_sections"] = []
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
        "attention": {"status": "ok"},
        "runtime_health": {"status": "ok"},
    })
    return b


def test_root_47880246529_round4_incomplete_trading_pulse_naming():
    report = probe["check"](root_47880246529_round4_body())
    assert not report["passed"], report
    assert report["failed"] == ["trading_pulse_incomplete_read"], report
    assert "pulse_scope_not_explicit" not in report["failed"]
    assert "system_health_healthy_roster_unverified_or_mismatched" not in report["failed"]
    assert "runtime_health_healthy_roster_unverified_or_mismatched" not in report["failed"]
    assert report["incomplete_sections"] == ["trading_pulse"]
    assert report["cached_sections"] == {}
    assert report["fresh_sections"] == ["today", "attention", "capital_snapshot"]


def cached_overview_body(
    cached_sections=("trading_pulse", "today", "attention"),
    *,
    snapshot_at="2026-12-08T01:05:00Z",
    last_known_at="2026-12-08T01:04:15Z",
):
    """Overview body with selected sections served from the BFF last-good store."""
    b = overview_body()
    b["data"]["snapshot_at"] = snapshot_at
    b["data"]["incomplete_sections"] = []
    b["data"]["attention"] = {
        "summary": {"active_count": 0, "stale_count": 0},
        "meta": {"surfaces": {"attention": {"status": "ok", "source": "bff_composed"}}},
    }
    b["meta"]["snapshot_at"] = snapshot_at
    b["meta"]["incomplete_sections"] = []
    b["meta"]["last_good_sections"] = list(cached_sections)
    b["meta"]["surfaces"].update({
        "management_cockpit": {"status": "degraded", "reason": "read_timeout"},
        "trading_pulse": {"status": "ok", "source": "store"},
        "management_trading_pulse": {"status": "ok", "source": "store"},
        "today": {"status": "ok", "source": "persona_cycle_owner"},
        "attention": {"status": "ok", "source": "bff_composed"},
        "runtime_health": {"status": "ok", "source": "operator_health"},
        "capital_snapshot": {"status": "ok", "source": "portfolio_book_valuation"},
    })
    staleness = {"served_from": "cache", "last_known_at": last_known_at}
    for name in cached_sections:
        surf = {"status": "degraded", "source": "last_good", "staleness": dict(staleness)}
        b["meta"]["surfaces"][name] = dict(surf)
        if name == "trading_pulse":
            b["meta"]["surfaces"]["management_trading_pulse"] = dict(surf)
        elif name in ("today", "attention"):
            b["data"][name]["meta"]["surfaces"][name] = dict(surf)
    return b


@pytest.mark.parametrize("section", ["trading_pulse", "today", "attention", "capital_snapshot"])
@pytest.mark.parametrize("mode", ["incomplete_list", "surface_source"])
def test_each_overview_section_incomplete_read_uses_own_failure_name(section, mode):
    snap = "2026-12-08T01:05:00Z"
    b = cached_overview_body(cached_sections=())
    incomplete_surf = {
        "status": "unavailable",
        "source": "incomplete_read",
        "reason": "read_timeout",
        "snapshot_at": snap,
    }
    if mode == "incomplete_list":
        b["data"]["incomplete_sections"] = [section]
        b["meta"]["incomplete_sections"] = [section]
        if section == "trading_pulse":
            b["data"]["trading_pulse"] = {}
            b["data"]["today"]["meta"]["surfaces"]["today"]["status"] = "unavailable"
        elif section == "today":
            b["data"]["today"] = {"meta": {"surfaces": {"today": {"status": "unavailable", "reason": "read_timeout"}}}}
        elif section == "attention":
            b["data"]["attention"] = {"meta": {"surfaces": {"attention": {"status": "unavailable", "reason": "read_timeout"}}}}
        else:
            b["meta"]["surfaces"]["capital_snapshot"] = {"status": "unavailable", "reason": "read_timeout"}
            b["data"]["portfolio_book_summary"] = {"totalNav": None}
    else:
        if section == "trading_pulse":
            b["data"]["trading_pulse"] = {"meta": {"surfaces": {"management_trading_pulse": dict(incomplete_surf)}}}
            b["data"]["today"]["meta"]["surfaces"]["today"]["status"] = "unavailable"
        elif section == "today":
            b["data"]["today"] = {"meta": {"surfaces": {"today": dict(incomplete_surf)}}}
        elif section == "attention":
            b["data"]["attention"] = {"meta": {"surfaces": {"attention": dict(incomplete_surf)}}}
        else:
            b["meta"]["surfaces"]["capital_snapshot"] = dict(incomplete_surf)
            b["data"]["portfolio_book_summary"] = {"totalNav": None}

    report = probe["check"](b)
    assert not report["passed"], report
    assert report["failed"] == [f"{section}_incomplete_read"], report
    assert "pulse_scope_not_explicit" not in report["failed"]
    assert report["incomplete_sections"] == [section]
    assert section not in report["fresh_sections"]
    assert report["cached_sections"] == {}


def test_incomplete_pulse_still_requires_positive_health_totals():
    b = root_47880246529_round4_body()
    b["data"]["system_health"]["trading_runtimes_total"] = 0
    b["data"]["runtime_health"]["groups"][0]["details"]["total_runtimes"] = 0
    report = probe["check"](b)
    assert not report["passed"]
    assert "trading_pulse_incomplete_read" in report["failed"]
    assert "system_health_healthy_roster_unverified_or_mismatched" in report["failed"]
    assert "runtime_health_healthy_roster_unverified_or_mismatched" in report["failed"]


def test_cached_sections_within_age_limit_pass_with_age_reported():
    b = cached_overview_body(
        cached_sections=("trading_pulse", "today", "attention"),
        snapshot_at="2026-12-08T01:05:00Z",
        last_known_at="2026-12-08T01:00:00Z",  # exact 300 s boundary
    )
    report = probe["check"](b)
    assert report["passed"], report
    assert report["failed"] == []
    assert report["fresh_sections"] == ["capital_snapshot"]
    assert report["cached_sections"] == {"trading_pulse": 300.0, "today": 300.0, "attention": 300.0}
    assert report["incomplete_sections"] == []

    # Cached capital_snapshot with real data state (pnlToday unavailable, totalNav numeric) also passes.
    b_cap = cached_overview_body(
        cached_sections=("capital_snapshot",),
        snapshot_at="2026-12-08T01:05:00Z",
        last_known_at="2026-12-08T01:04:30Z",
    )
    b_cap["data"]["portfolio_book_summary"]["unavailable_reasons"] = {
        "pnlToday": "no_current_session_valuation",
    }
    report_cap = probe["check"](b_cap)
    assert report_cap["passed"], report_cap
    assert report_cap["cached_sections"] == {"capital_snapshot": 30.0}
    assert report_cap["fresh_sections"] == ["trading_pulse", "today", "attention"]


def test_cached_section_older_than_limit_or_future_timestamp_fails():
    # 301 s > default 300 s fails.
    stale = cached_overview_body(
        cached_sections=("trading_pulse",),
        snapshot_at="2026-12-08T01:05:01Z",
        last_known_at="2026-12-08T01:00:00Z",
    )
    report = probe["check"](stale)
    assert not report["passed"]
    assert "trading_pulse_last_good_age_exceeded" in report["failed"]
    assert report["cached_sections"] == {"trading_pulse": 301.0}

    # Custom max_age_seconds override (e.g. 60 s).
    b60 = cached_overview_body(
        cached_sections=("today",),
        snapshot_at="2026-12-08T01:01:01Z",
        last_known_at="2026-12-08T01:00:00Z",
    )
    assert probe["check"](b60, max_age_seconds=300)["passed"]
    rep60 = probe["check"](b60, max_age_seconds=60)
    assert not rep60["passed"] and "today_last_good_age_exceeded" in rep60["failed"]

    # last_known_at later than snapshot_at fails.
    future = cached_overview_body(
        cached_sections=("attention",),
        snapshot_at="2026-12-08T01:00:00Z",
        last_known_at="2026-12-08T01:00:05Z",
    )
    rep_future = probe["check"](future)
    assert not rep_future["passed"]
    assert "attention_last_good_future_timestamp" in rep_future["failed"]

    # Missing/unparseable timestamp fails.
    bad_ts = cached_overview_body(cached_sections=("capital_snapshot",))
    bad_ts["meta"]["surfaces"]["capital_snapshot"]["staleness"]["last_known_at"] = "not-a-timestamp"
    rep_ts = probe["check"](bad_ts)
    assert not rep_ts["passed"]
    assert "capital_snapshot_last_good_timestamp_invalid" in rep_ts["failed"]


def test_cached_section_without_staleness_marker_or_degraded_status_fails():
    # Listed in meta.last_good_sections without staleness dict.
    b = cached_overview_body(cached_sections=("trading_pulse",))
    b["meta"]["surfaces"]["trading_pulse"].pop("staleness")
    report = probe["check"](b)
    assert not report["passed"]
    assert "trading_pulse_last_good_marker_invalid" in report["failed"]

    # Listed in meta.last_good_sections with status="ok" instead of "degraded".
    b_ok = cached_overview_body(cached_sections=("today",))
    b_ok["meta"]["surfaces"]["today"]["status"] = "ok"
    report_ok = probe["check"](b_ok)
    assert not report_ok["passed"]
    assert "today_last_good_marker_invalid" in report_ok["failed"]

    # Listed in meta.last_good_sections with served_from != "cache".
    b_src = cached_overview_body(cached_sections=("capital_snapshot",))
    b_src["meta"]["surfaces"]["capital_snapshot"]["staleness"]["served_from"] = "memory"
    report_src = probe["check"](b_src)
    assert not report_src["passed"]
    assert "capital_snapshot_last_good_marker_invalid" in report_src["failed"]

    # Carries cache staleness marker without being listed in meta.last_good_sections.
    b_unlisted = cached_overview_body(cached_sections=("attention",))
    b_unlisted["meta"]["last_good_sections"] = []
    report_unlisted = probe["check"](b_unlisted)
    assert not report_unlisted["passed"]
    assert "attention_last_good_unlisted" in report_unlisted["failed"]


def test_wrong_data_rules_apply_to_cached_content():
    # Cached trading_pulse with empty verified roster fails.
    b_pulse = cached_overview_body(cached_sections=("trading_pulse",))
    b_pulse["data"]["trading_pulse"]["summary"]["operator_scope"].update(
        persona_count=0, runtime_count=0, verified_runtime_count=0,
    )
    b_pulse["data"]["trading_pulse"]["rankings"] = []
    rep_pulse = probe["check"](b_pulse)
    assert not rep_pulse["passed"]
    assert "pulse_verified_roster_invalid_or_empty" in rep_pulse["failed"]

    # Cached today with wrong persona_count fails even though surface status is "degraded".
    b_today = cached_overview_body(cached_sections=("today",))
    b_today["data"]["today"]["summary"]["persona_count"] = 0
    rep_today = probe["check"](b_today)
    assert not rep_today["passed"]
    assert "today_healthy_roster_unverified_or_mismatched" in rep_today["failed"]

    # Cached capital_snapshot with non-numeric totalNav fails even though surface status is "degraded".
    b_cap = cached_overview_body(cached_sections=("capital_snapshot",))
    b_cap["data"]["portfolio_book_summary"]["totalNav"] = None
    rep_cap = probe["check"](b_cap)
    assert not rep_cap["passed"]
    assert "capital_snapshot_total_nav_not_numeric" in rep_cap["failed"]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: b["meta"]["last_good_sections"].append("runtime_health"),
        lambda b: b["meta"]["last_good_sections"].append("system_health"),
        lambda b: b["meta"]["surfaces"]["runtime_health"].__setitem__(
            "staleness", {"served_from": "cache", "last_known_at": "2026-12-08T01:04:00Z"},
        ),
        lambda b: b["meta"]["surfaces"].__setitem__(
            "system_health",
            {"status": "degraded", "staleness": {"served_from": "cache", "last_known_at": "2026-12-08T01:04:00Z"}},
        ),
        lambda b: b["meta"]["surfaces"].__setitem__(
            "health_status",
            {"status": "degraded", "staleness": {"served_from": "cache", "last_known_at": "2026-12-08T01:04:00Z"}},
        ),
        lambda b: b["data"]["runtime_health"]["groups"][0].__setitem__(
            "staleness", {"served_from": "cache", "last_known_at": "2026-12-08T01:04:00Z"},
        ),
        lambda b: b["data"]["system_health"].__setitem__(
            "staleness", {"served_from": "cache", "last_known_at": "2026-12-08T01:04:00Z"},
        ),
    ],
)
def test_health_served_from_cache_is_a_defect(mutate):
    b = cached_overview_body(cached_sections=())
    mutate(b)
    report = probe["check"](b)
    assert not report["passed"]
    assert "health_served_from_cache" in report["failed"]

    # Even in round 1 (cold round), health_served_from_cache fails with exit 1.
    def fetch(path):
        if path == probe["OVERVIEW_PATH"]:
            return b
        if path == probe["COUNTDOWN_PATH"]:
            return countdown_body()
        if path == probe["DEFAULT_COCKPIT_PATH"]:
            return default_cockpit_body()
        return {}

    assert probe["run"](fetch, rounds=1, emit=lambda _: None) == 1


def test_cold_round_1_incomplete_reports_and_does_not_fail_while_rounds_2_to_5_fail():
    # Round 1 cold incomplete -> printed as cold_round_incomplete, exit 0 when rounds 2-5 pass (cached or fresh).
    round_bodies = [
        root_47880246529_round4_body(),
        cached_overview_body(
            cached_sections=("trading_pulse", "today", "attention"),
            snapshot_at="2026-12-08T01:05:20Z",
            last_known_at="2026-12-08T01:05:00Z",
        ),
        cached_overview_body(cached_sections=()),
    ]
    overview_idx = [0]
    reports = []

    def fetch_ok(path):
        if path == probe["OVERVIEW_PATH"]:
            idx = overview_idx[0]
            overview_idx[0] += 1
            return round_bodies[idx]
        if path == probe["COUNTDOWN_PATH"]:
            return countdown_body()
        if path == probe["DEFAULT_COCKPIT_PATH"]:
            return default_cockpit_body()
        return {}

    clock = [0.0]

    def sleep(seconds):
        clock[0] += seconds

    code = probe["run"](fetch_ok, rounds=3, clock=lambda: clock[0], sleep=sleep, emit=reports.append)
    assert code == 0
    parsed = [json.loads(line) for line in reports]
    assert parsed[0]["round"] == 1
    assert parsed[0]["passed"] is True
    assert parsed[0]["failed"] == []
    assert parsed[0]["cold_round_incomplete"] == ["trading_pulse_incomplete_read"]
    assert parsed[0]["incomplete_sections"] == ["trading_pulse"]
    assert parsed[0]["fresh_sections"] == ["today", "attention", "capital_snapshot"]
    assert parsed[0]["cached_sections"] == {}

    assert parsed[1]["round"] == 2
    assert parsed[1]["passed"] is True
    assert "cold_round_incomplete" not in parsed[1]
    assert parsed[1]["fresh_sections"] == ["capital_snapshot"]
    assert parsed[1]["cached_sections"] == {"trading_pulse": 20.0, "today": 20.0, "attention": 20.0}
    assert parsed[1]["incomplete_sections"] == []

    assert parsed[2]["round"] == 3
    assert parsed[2]["passed"] is True
    assert parsed[2]["fresh_sections"] == ["trading_pulse", "today", "attention", "capital_snapshot"]
    assert parsed[2]["cached_sections"] == {}
    assert parsed[2]["incomplete_sections"] == []

    # Round 2 incomplete MUST fail (exit 1) and must not be marked cold_round_incomplete.
    round_bodies_fail = [cached_overview_body(cached_sections=()), root_47880246529_round4_body()]
    overview_idx[0] = 0
    reports_fail = []

    def fetch_fail(path):
        if path == probe["OVERVIEW_PATH"]:
            idx = overview_idx[0]
            overview_idx[0] += 1
            return round_bodies_fail[idx]
        if path == probe["COUNTDOWN_PATH"]:
            return countdown_body()
        if path == probe["DEFAULT_COCKPIT_PATH"]:
            return default_cockpit_body()
        return {}

    code_fail = probe["run"](fetch_fail, rounds=2, clock=lambda: 0.0, sleep=lambda _: None, emit=reports_fail.append)
    assert code_fail == 1
    r2 = json.loads(reports_fail[1])
    assert r2["round"] == 2 and r2["passed"] is False
    assert r2["failed"] == ["trading_pulse_incomplete_read"]
    assert "cold_round_incomplete" not in r2

    # Cold round 1 incomplete still fails (exit 1) when paired with a real wrong-data defect.
    bad_r1 = root_47880246529_round4_body()
    bad_r1["data"]["system_health"]["trading_runtimes_total"] = 0
    reports_bad_r1 = []
    assert probe["run"](
        lambda p: bad_r1 if p == probe["OVERVIEW_PATH"] else (
            countdown_body() if p == probe["COUNTDOWN_PATH"] else (
                default_cockpit_body() if p == probe["DEFAULT_COCKPIT_PATH"] else {}
            )
        ),
        rounds=1,
        emit=reports_bad_r1.append,
    ) == 1
    r1_bad = json.loads(reports_bad_r1[0])
    assert r1_bad["cold_round_incomplete"] == ["trading_pulse_incomplete_read"]
    assert r1_bad["failed"] == ["system_health_healthy_roster_unverified_or_mismatched"]

    # Cold round 1 incomplete preserves exit 77 on transport failure.
    assert probe["run"](
        lambda p: root_47880246529_round4_body() if p == probe["OVERVIEW_PATH"] else (
            (_ for _ in ()).throw(probe["Unverifiable"]("http_503"))
            if p == "/bff/management/shell-summary" else (
                countdown_body() if p == probe["COUNTDOWN_PATH"] else (
                    default_cockpit_body() if p == probe["DEFAULT_COCKPIT_PATH"] else {}
                )
            )
        ),
        rounds=1,
        emit=lambda _: None,
    ) == 77


def test_main_honors_max_age_env_and_rejects_invalid(monkeypatch):
    env = {
        "ACCEPTANCE_BFF_URL": "https://stage.invalid",
        "ACCEPTANCE_VIEWER_CLIENT_ID": "viewer",
        "ACCEPTANCE_VIEWER_CLIENT_SECRET": "test-only",
        "ACCEPTANCE_COCKPIT_ROUNDS": "1",
        "ACCEPTANCE_COCKPIT_MAX_AGE_SECONDS": "60",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    stale_for_60 = cached_overview_body(
        cached_sections=("trading_pulse",),
        snapshot_at="2026-12-08T01:02:00Z",
        last_known_at="2026-12-08T01:00:30Z",  # 90 s > 60 s
    )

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
            return Response({"access_token": "test-token"})
        if req.full_url.endswith("/bff/me"):
            return Response({"data": {"tenant_id": "tenant", "allowed_tenants": ["tenant"]}})
        if req.full_url.endswith(probe["OVERVIEW_PATH"]):
            return Response(stale_for_60)
        if req.full_url.endswith(probe["COUNTDOWN_PATH"]):
            return Response(countdown_body())
        if req.full_url.endswith(probe["DEFAULT_COCKPIT_PATH"]):
            return Response(default_cockpit_body())
        return Response({})

    monkeypatch.setattr(probe["urllib"].request, "urlopen", urlopen)
    assert probe["main"]() == 1

    monkeypatch.setenv("ACCEPTANCE_COCKPIT_MAX_AGE_SECONDS", "120")
    assert probe["main"]() == 0

    monkeypatch.setenv("ACCEPTANCE_COCKPIT_MAX_AGE_SECONDS", "-5")
    assert probe["main"]() == 77
