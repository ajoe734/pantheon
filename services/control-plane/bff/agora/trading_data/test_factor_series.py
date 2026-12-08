"""factor_series adapter: parity, warm-up/null, caps, side-effect freedom."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from services.registry import factor_rule as fr

from .factor_series import FactorSeriesWidgetAdapter
from .models import WidgetDataQueryRequest
from .service import TradingDataService

_FIX = json.loads(
    (Path(__file__).resolve().parents[4] / "registry/tests/fixtures/factor_series_parity.v1.json").read_text()
)
_STAMPS = [p["timestamp"] for p in _FIX["inputs"]["close"]]
_CLOSES = [p["value"] for p in _FIX["inputs"]["close"]]
CUT = "2026-11-12T00:00:00+00:00"


class Rules:
    def __init__(self, case):
        self.case = case

    def get_rule(self, *, tenant_id, user_id, rule_ref):
        if rule_ref == "missing":
            return None
        return {"rule_version": "v1", "expression": self.case["expression"],
                "parameters": self.case["parameters"]}


class Data:
    def __init__(self, stamps=_STAMPS, closes=_CLOSES, deny=False):
        self.s, self.c, self.deny, self.calls = stamps, closes, deny, []

    def get_inputs(self, **kw):
        self.calls.append(kw)
        if self.deny:
            raise PermissionError
        return {"dataset_version": "ds1", "unit": "price", "adjustment": "none",
                "as_of": CUT, "timestamps": self.s, "available_at": list(self.s), "inputs": {"close": self.c}}


def _req(case, **over):
    params = {
        "rule_ref": "r1",
        "rule_digest": fr.factor_rule_digest(case["expression"], case["parameters"]),
        "dataset_ref": "d", "instrument": "X", "frequency": "1d",
        "window": {"start": "2026-11-01T00:00:00+00:00", "end": "2026-11-12T00:00:00+00:00"},
    }
    params.update(over)
    return WidgetDataQueryRequest(tenant_id="t", user_id="u", widget_type="factor_series",
                                  cutoff=CUT, params=params)


def _run(case_id, data=None, req_over=None, max_points=5000):
    case = _FIX["cases"][case_id]
    a = FactorSeriesWidgetAdapter(Rules(case), data or Data(), max_points=max_points)
    return case, a.query(_req(case, **(req_over or {})), utc_now=CUT)


@pytest.mark.parametrize("case_id", sorted(_FIX["cases"]))
def test_parity_with_frozen_fixture(case_id):
    case, r = _run(case_id)
    if case["warmup_count"] == len(case["expected_points"]):
        assert r.status == "unavailable" and r.unavailable_reason == "INSUFFICIENT_HISTORY"
        return
    assert r.status == "ok"
    d = r.data
    assert d["missing_value_policy"] == "null" and d["warmup_count"] == case["warmup_count"]
    assert d["rule_digest"] and d["dataset_version"] == "ds1" and d["frequency"] == "1d"
    for got, exp in zip(d["points"], case["expected_points"]):
        assert got["timestamp"] == exp["timestamp"]
        assert (got["value"] is None) == (exp["value"] is None)
        if exp["value"] is not None:
            assert got["value"] == pytest.approx(exp["value"], abs=1e-9)
    assert d["points"][-1]["value"] == pytest.approx(case["evaluate_factor_expression_last"])
    json.dumps(d, allow_nan=False)


def test_point_cap_enforced():
    _, r = _run("real_ts_mean_3", max_points=5)
    assert r.status == "unavailable" and r.unavailable_reason == "WINDOW_TOO_LARGE"


def test_digest_mismatch_notfound_entitlement_and_bad_request():
    assert _run("real_ts_mean_3", req_over={"rule_digest": "x"})[1].unavailable_reason == "RULE_DIGEST_MISMATCH"
    assert _run("real_ts_mean_3", req_over={"rule_ref": "missing"})[1].unavailable_reason == "RULE_NOT_FOUND"
    assert _run("real_ts_mean_3", data=Data(deny=True))[1].unavailable_reason == "DATASET_NOT_ENTITLED"
    assert _run("real_ts_mean_3", req_over={"frequency": "2d"})[1].unavailable_reason == "INVALID_REQUEST"
    future = {"window": {"start": "2026-11-01T00:00:00+00:00", "end": "2026-12-01T00:00:00+00:00"}}
    assert _run("real_ts_mean_3", req_over=future)[1].unavailable_reason == "INVALID_REQUEST"


def test_insufficient_history_all_null():
    case = _FIX["cases"]["real_ts_mean_3"]
    d = Data(_STAMPS[:2], _CLOSES[:2])
    r = FactorSeriesWidgetAdapter(Rules(case), d).query(_req(case), utc_now=CUT)
    assert r.unavailable_reason == "INSUFFICIENT_HISTORY"


def test_requests_warmup_bars_from_owner():
    d = Data()
    _run("real_ts_mean_3", data=d)
    assert d.calls[0]["warmup_bars"] == 2


def test_registered_default_is_fail_closed_and_creates_nothing():
    svc = TradingDataService(is_live_profile=False)
    case = _FIX["cases"]["real_ts_mean_3"]
    r = svc.query_widget_data(_req(case), "t", "u", utc_now=CUT)
    assert r.status == "unavailable" and r.unavailable_reason == "SOURCE_UNAVAILABLE"
    assert {"widget_type": "factor_series", "source_name": "agora.factor.series"} in svc.list_allowlist()


class LimitData(Data):
    """Conformant provider that honors ``limit`` by truncating the window."""

    def get_inputs(self, **kw):
        out = super().get_inputs(**kw)
        n = kw["limit"]
        out["timestamps"] = out["timestamps"][:n]
        out["available_at"] = out["available_at"][:n]
        out["inputs"] = {"close": out["inputs"]["close"][:n]}
        return out


def test_limit_honoring_provider_cannot_hide_over_limit_window():
    _, r = _run("real_ts_mean_3", data=LimitData(), max_points=5)
    assert r.status == "unavailable" and r.unavailable_reason == "WINDOW_TOO_LARGE"


def test_pit_violation_missing_or_future_available_at():
    class NoAvail(Data):
        def get_inputs(self, **kw):
            out = super().get_inputs(**kw); out.pop("available_at"); return out

    class Early(Data):
        def get_inputs(self, **kw):
            out = super().get_inputs(**kw)
            out["available_at"] = ["2000-01-01T00:00:00+00:00"] * len(out["timestamps"]); return out

    class Late(Data):
        def get_inputs(self, **kw):
            out = super().get_inputs(**kw)
            out["available_at"] = ["2027-01-01T00:00:00+00:00"] * len(out["timestamps"]); return out

    for d in (NoAvail(), Early(), Late()):
        assert _run("real_ts_mean_3", data=d)[1].unavailable_reason == "PIT_VIOLATION"


def test_rate_limit_and_cache_guard():
    case = _FIX["cases"]["real_ts_mean_3"]
    d = Data()
    a = FactorSeriesWidgetAdapter(Rules(case), d, rate_limit_per_minute=2, cache_ttl_seconds=60)
    r1 = a.query(_req(case), utc_now=CUT); r2 = a.query(_req(case), utc_now=CUT)
    assert r1.status == r2.status == "ok" and len(d.calls) == 1  # second is cached
    other = _req(case, instrument="Y")
    assert a.query(other, utc_now=CUT).status == "ok"
    third = _req(case, instrument="Z")
    assert a.query(third, utc_now=CUT).unavailable_reason == "RATE_LIMITED"


def test_cpu_cost_cap():
    case = _FIX["cases"]["real_ts_mean_3"]
    a = FactorSeriesWidgetAdapter(Rules(case), Data(), max_rolling_cost=5)
    assert a.query(_req(case), utc_now=CUT).unavailable_reason == "COST_CAP_EXCEEDED"


def test_governed_providers_fail_closed_and_entitled():
    from .factor_providers import GovernedFactorDatasetProvider, GovernedFactorRuleProvider
    rp = GovernedFactorRuleProvider(lambda **kw: None)
    assert rp.get_rule(tenant_id="t", user_id="u", rule_ref="x") is None
    dp = GovernedFactorDatasetProvider(lambda **kw: {"timestamps": []}, lambda **kw: False)
    with pytest.raises(PermissionError):
        dp.get_inputs(tenant_id="t", user_id="u", dataset_ref="d")
