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
    assert "# acceptance-owner: ACCEPTANCE-COCKPIT-ROSTER-PROBE-OVERVIEW-READS-20261206" in head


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
