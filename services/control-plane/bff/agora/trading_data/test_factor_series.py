"""factor_series adapter & bounded executor tests (F1/F2/F3/F4, PIT v2, auth cache, concurrency)."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import gc
import json
import os
from pathlib import Path
import sys
import threading
import time
import weakref
from typing import Any, Dict, List, Optional

import jsonschema
import pytest

from services.registry import factor_rule as fr

from . import factor_executor
from .adapters import StrategyPerformanceWidgetAdapter
from .factor_executor import (
    BoundedFactorExecutor,
    CancellationToken,
    FactorExecutionProfile,
    InMemoryFairnessCoordinator,
    inspect_ast_and_cost,
)
from .factor_providers import (
    GovernedFactorDatasetProvider,
    GovernedFactorRuleProvider,
    compute_entitlement_scope_hash,
)
from .factor_series import FactorSeriesWidgetAdapter
from .models import WidgetDataQueryRequest
from .service import TradingDataService

_REPO_ROOT = Path(__file__).resolve().parents[5]
_FIX = json.loads(
    (_REPO_ROOT / "services/registry/tests/fixtures/factor_series_parity.v1.json").read_text()
)
_V2_FIX = json.loads(
    (_REPO_ROOT / "services/registry/tests/fixtures/factor_series_semantics.v2.json").read_text()
)
_DATA_V2_SCHEMA = json.loads(
    (_REPO_ROOT / "services/control-plane/specs/agora/v3_1/data_v2.schema.json").read_text()
)
_RESULT_V2_VALIDATOR = jsonschema.Draft7Validator(
    {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "definitions": _DATA_V2_SCHEMA["definitions"],
        "$ref": "#/definitions/FactorSeriesResultV2",
    }
)

_STAMPS = [p["timestamp"] for p in _FIX["inputs"]["close"]]
_CLOSES = [p["value"] for p in _FIX["inputs"]["close"]]
CUT = "2026-11-12T00:00:00+00:00"
CUT_Z = "2026-11-12T00:00:00Z"

# Shared warm executor for fast deterministic unit tests (closed at module teardown).
_SHARED_EXECUTOR: Optional[BoundedFactorExecutor] = None


@pytest.fixture(scope="module", autouse=True)
def _module_executor():
    global _SHARED_EXECUTOR
    _SHARED_EXECUTOR = BoundedFactorExecutor(
        profile=FactorExecutionProfile(
            max_workers=2,
            aggregate_tenant_max_in_flight=1,
            aggregate_tenant_max_queued=8,
            aggregate_user_max_in_flight=1,
            aggregate_user_max_queued=8,
            max_queue_size=16,
            aggregate_tenant_cost_per_minute=200_000_000,
            aggregate_user_cost_per_minute=200_000_000,
        )
    )
    yield _SHARED_EXECUTOR
    _SHARED_EXECUTOR.shutdown()
    _SHARED_EXECUTOR = None


class Rules:
    def __init__(self, case: Dict[str, Any], *, rule_version: str = "v1") -> None:
        self.case = case
        self.rule_version = rule_version

    def get_rule(self, *, tenant_id: str, user_id: str, rule_ref: str) -> Optional[Dict[str, Any]]:
        if rule_ref == "missing":
            return None
        return {
            "rule_version": self.rule_version,
            "expression": self.case["expression"],
            "parameters": self.case["parameters"],
        }


class Data:
    """Governed test double implementing check_entitlement, get_dataset_metadata, and get_inputs."""

    def __init__(
        self,
        stamps: List[str] = _STAMPS,
        closes: List[Any] = _CLOSES,
        deny: bool = False,
        *,
        inputs: Optional[Dict[str, Any]] = None,
        input_timestamps: Optional[Dict[str, List[str]]] = None,
        available_at: Any = None,
        input_lags: Optional[Dict[str, Any]] = None,
        dataset_version: str = "ds1",
        dataset_digest: Optional[str] = None,
        pit_policy_version: str = "pit.v1",
        calendar_id: str = "TWSE",
        calendar_version: str = "2026.1",
        entitlement_revision: str = "rev-1",
    ) -> None:
        self.s = stamps
        self.c = closes
        self.deny = deny
        self.custom_inputs = inputs
        self.input_timestamps = input_timestamps
        self.available_at = available_at
        self.input_lags = input_lags
        self.dataset_version = dataset_version
        self.dataset_digest = dataset_digest or f"sha256:{dataset_version}"
        self.pit_policy_version = pit_policy_version
        self.calendar_id = calendar_id
        self.calendar_version = calendar_version
        self.entitlement_revision = entitlement_revision
        self.calls: List[Dict[str, Any]] = []
        self.entitlement_calls: List[Dict[str, Any]] = []

    def check_entitlement(self, *, tenant_id: str, user_id: str, dataset_ref: str) -> str:
        self.entitlement_calls.append(
            {"tenant_id": tenant_id, "user_id": user_id, "dataset_ref": dataset_ref}
        )
        if self.deny:
            raise PermissionError(dataset_ref)
        return compute_entitlement_scope_hash(
            tenant_id=tenant_id,
            user_id=user_id,
            dataset_ref=dataset_ref,
            scope_detail={"rev": self.entitlement_revision},
        )

    def get_dataset_metadata(
        self,
        *,
        tenant_id: str,
        user_id: str,
        dataset_ref: str,
        instrument: str,
        frequency: str,
        cutoff: str,
    ) -> Dict[str, Any]:
        self.check_entitlement(tenant_id=tenant_id, user_id=user_id, dataset_ref=dataset_ref)
        return {
            "dataset_version": self.dataset_version,
            "dataset_digest": self.dataset_digest,
            "pit_policy_id": self.pit_policy_version,
            "pit_policy_version": self.pit_policy_version,
            "calendar_id": self.calendar_id,
            "calendar_version": self.calendar_version,
        }

    def get_inputs(self, **kw: Any) -> Dict[str, Any]:
        self.calls.append(kw)
        if self.deny:
            raise PermissionError
        inp = dict(self.custom_inputs) if self.custom_inputs is not None else {"close": self.c}
        lags = (
            dict(self.input_lags)
            if self.input_lags is not None
            else {k: {"lag_value": 0, "lag_unit": "days"} for k in inp}
        )
        avail = list(self.s) if self.available_at is None else self.available_at
        out: Dict[str, Any] = {
            "dataset_version": self.dataset_version,
            "dataset_digest": self.dataset_digest,
            "unit": "price",
            "adjustment": "none",
            "as_of": CUT_Z,
            "calendar_id": self.calendar_id,
            "calendar_version": self.calendar_version,
            "pit_policy_version": self.pit_policy_version,
            "pit_policy_id": self.pit_policy_version,
            "timestamps": self.s,
            "available_at": avail,
            "input_lags": lags,
            "inputs": inp,
        }
        if self.input_timestamps is not None:
            out["input_timestamps"] = self.input_timestamps
        return out


def _req(case: Dict[str, Any], *, tenant_id: str = "t", user_id: str = "u", cutoff: Optional[str] = CUT, **over: Any) -> WidgetDataQueryRequest:
    params: Dict[str, Any] = {
        "rule_ref": "r1",
        "rule_digest": fr.factor_rule_digest(case["expression"], case["parameters"]),
        "evaluator_semantics_version": fr.EVALUATOR_SEMANTICS_V2,
        "dataset_ref": "d",
        "instrument": "X",
        "frequency": "1d",
        "window": {"start": "2026-11-01T00:00:00Z", "end": "2026-11-12T00:00:00Z"},
    }
    params.update(over)
    return WidgetDataQueryRequest(
        tenant_id=tenant_id,
        user_id=user_id,
        widget_type="factor_series",
        cutoff=cutoff,
        params=params,
    )


def _run(
    case_id: str,
    data: Optional[Any] = None,
    req_over: Optional[Dict[str, Any]] = None,
    max_points: int = 5000,
    **adapter_kw: Any,
):
    case = _FIX["cases"][case_id]
    if "executor" not in adapter_kw and "execution_profile" not in adapter_kw and "max_rolling_cost" not in adapter_kw:
        adapter_kw["executor"] = _SHARED_EXECUTOR
    a = FactorSeriesWidgetAdapter(Rules(case), data or Data(), max_points=max_points, **adapter_kw)
    try:
        return case, a.query(_req(case, **(req_over or {})), utc_now=CUT_Z)
    finally:
        a.close()


# Exact v2 warmup_count for v1 parity fixture cases (arithmetic nulls are NOT warmup bars).
_V2_EXACT_WARMUP = {
    "div_zero_denominator_is_null": 0,
    "null_log_nonpositive": 0,
    "real_ts_mean_3": 2,
    "warmup_pct_change_1": 1,
    "warmup_ts_zscore_3": 2,
}


# ---------------------------------------------------------------------------
# 1. Canonical v2 parity, FactorSeriesResultV2 JSON schema, validity_reason,
#    and exact warmup_count (retiring the legacy leading-null heuristic)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case_id", sorted(_FIX["cases"]))
def test_parity_with_frozen_fixture(case_id: str):
    case, r = _run(case_id)
    assert r.status == "ok", r
    d = r.data
    _RESULT_V2_VALIDATOR.validate(d)
    assert d["evaluator_semantics_version"] == fr.EVALUATOR_SEMANTICS_V2
    assert d["missing_value_policy"] == "null"
    assert d["warmup_count"] == _V2_EXACT_WARMUP[case_id]
    assert d["rule_digest"] and d["dataset_version"] == "ds1" and d["frequency"] == "1d"
    for got, exp in zip(d["points"], case["expected_points"]):
        assert got["timestamp"] == exp["timestamp"]
        assert (got["value"] is None) == (exp["value"] is None)
        if exp["value"] is not None:
            assert got["value"] == pytest.approx(exp["value"], abs=1e-9)
            assert got["validity_reason"] is None
        else:
            assert got["validity_reason"] in fr.VALIDITY_REASONS - {None}
    if case["evaluate_factor_expression_last"] is not None:
        assert d["points"][-1]["value"] == pytest.approx(case["evaluate_factor_expression_last"])
    json.dumps(d, allow_nan=False)


@pytest.mark.parametrize("case_id", sorted(_V2_FIX["cases"]))
def test_v2_semantic_target_cases_through_adapter_and_subprocess(case_id: str):
    """SD_FREEZE_DATA_FACTOR.md §6.1 F1-F6, F13 via FactorSeriesWidgetAdapter + subprocess."""
    case = _V2_FIX["cases"][case_id]
    stamps = case["timestamps"]
    avail = (
        {k: list(ts) for k, ts in case["input_timestamps"].items()}
        if "input_timestamps" in case
        else list(stamps)
    )
    d = Data(
        stamps=stamps,
        inputs=case["inputs"],
        input_timestamps=case.get("input_timestamps"),
        available_at=avail,
    )
    a = FactorSeriesWidgetAdapter(Rules(case), d, executor=_SHARED_EXECUTOR)
    r = a.query(_req(case), utc_now=CUT_Z)
    assert r.status == "ok", r
    _RESULT_V2_VALIDATOR.validate(r.data)
    assert r.data["warmup_count"] == case["warmup_count"]
    assert len(r.data["points"]) == len(case["expected_points"])
    for got, exp in zip(r.data["points"], case["expected_points"]):
        assert got["timestamp"] == exp["timestamp"]
        assert got["validity_reason"] == exp["validity_reason"]
        if exp["value"] is None:
            assert got["value"] is None
        else:
            assert got["value"] == pytest.approx(exp["value"], abs=1e-9)


def test_point_cap_enforced():
    _, r = _run("real_ts_mean_3", max_points=5)
    assert r.status == "unavailable" and r.unavailable_reason == "WINDOW_TOO_LARGE"


def test_digest_mismatch_notfound_entitlement_and_bad_request():
    assert _run("real_ts_mean_3", req_over={"rule_digest": "x"})[1].unavailable_reason == "RULE_DIGEST_MISMATCH"
    assert _run("real_ts_mean_3", req_over={"rule_ref": "missing"})[1].unavailable_reason == "RULE_NOT_FOUND"
    assert _run("real_ts_mean_3", data=Data(deny=True))[1].unavailable_reason == "DATASET_NOT_ENTITLED"
    assert _run("real_ts_mean_3", req_over={"frequency": "2d"})[1].unavailable_reason == "INVALID_REQUEST"
    future = {"window": {"start": "2026-11-01T00:00:00Z", "end": "2026-12-01T00:00:00Z"}}
    assert _run("real_ts_mean_3", req_over=future)[1].unavailable_reason == "INVALID_REQUEST"
    # Unsupported evaluator_semantics_version fails closed with EVALUATOR_VERSION_UNSUPPORTED
    assert _run("real_ts_mean_3", req_over={"evaluator_semantics_version": "factor_rule_eval.v999"})[1].unavailable_reason == "EVALUATOR_VERSION_UNSUPPORTED"
    assert _run("real_ts_mean_3", req_over={"evaluator_semantics_version": fr.EVALUATOR_SEMANTICS_V1})[1].unavailable_reason == "EVALUATOR_VERSION_UNSUPPORTED"


def test_insufficient_history_all_null():
    case = _FIX["cases"]["real_ts_mean_3"]
    d = Data(_STAMPS[:2], _CLOSES[:2])
    r = FactorSeriesWidgetAdapter(Rules(case), d, executor=_SHARED_EXECUTOR).query(_req(case), utc_now=CUT_Z)
    assert r.unavailable_reason == "INSUFFICIENT_HISTORY"


def test_requests_warmup_bars_from_owner():
    d = Data()
    _run("real_ts_mean_3", data=d)
    assert d.calls[0]["warmup_bars"] == 2


def test_registered_default_is_fail_closed_and_creates_nothing():
    svc = TradingDataService(is_live_profile=False)
    case = _FIX["cases"]["real_ts_mean_3"]
    r = svc.query_widget_data(_req(case), "t", "u", utc_now=CUT_Z)
    assert r.status == "unavailable" and r.unavailable_reason == "SOURCE_UNAVAILABLE"
    assert {"widget_type": "factor_series", "source_name": "agora.factor.series"} in svc.list_allowlist()


class LimitData(Data):
    """Conformant provider that honors ``limit`` by truncating the window."""

    def get_inputs(self, **kw: Any) -> Dict[str, Any]:
        out = super().get_inputs(**kw)
        n = kw["limit"]
        out["timestamps"] = out["timestamps"][:n]
        out["available_at"] = out["available_at"][:n]
        out["inputs"] = {"close": out["inputs"]["close"][:n]}
        return out


def test_limit_honoring_provider_cannot_hide_over_limit_window():
    _, r = _run("real_ts_mean_3", data=LimitData(), max_points=5)
    assert r.status == "unavailable" and r.unavailable_reason == "WINDOW_TOO_LARGE"


def test_all_null_zero_denominator_with_history_is_ok_and_warmup_zero():
    case, r = _run("div_zero_denominator_is_null")
    assert r.status == "ok"
    assert r.data["warmup_count"] == 0
    assert all(p["value"] is None and p["validity_reason"] == "zero_denominator" for p in r.data["points"])


# ---------------------------------------------------------------------------
# 2. Per-bar PIT visibility (F1 / F8 / F9 / F11 / F12 / F15), retiring the
#    broken next-bar tolerance check
# ---------------------------------------------------------------------------


def test_pit_metadata_missing_or_invalid_fails_closed():
    class NoAvail(Data):
        def get_inputs(self, **kw: Any) -> Dict[str, Any]:
            out = super().get_inputs(**kw)
            out.pop("available_at")
            return out

    class NoPitPolicy(Data):
        def get_inputs(self, **kw: Any) -> Dict[str, Any]:
            out = super().get_inputs(**kw)
            out.pop("pit_policy_version")
            out.pop("pit_policy_id")
            return out

    class NoLags(Data):
        def get_inputs(self, **kw: Any) -> Dict[str, Any]:
            out = super().get_inputs(**kw)
            out.pop("input_lags")
            return out

    class NoCalendar(Data):
        def get_inputs(self, **kw: Any) -> Dict[str, Any]:
            out = super().get_inputs(**kw)
            out.pop("calendar_id")
            return out

    class DupStamps(Data):
        def get_inputs(self, **kw: Any) -> Dict[str, Any]:
            out = super().get_inputs(**kw)
            out["timestamps"] = [out["timestamps"][0]] * len(out["timestamps"])
            return out

    class EarlyAvail(Data):
        def get_inputs(self, **kw: Any) -> Dict[str, Any]:
            out = super().get_inputs(**kw)
            out["available_at"] = ["2000-01-01T00:00:00Z"] * len(out["timestamps"])
            return out

    assert _run("real_ts_mean_3", data=NoAvail())[1].unavailable_reason == "PIT_METADATA_REQUIRED"
    assert _run("real_ts_mean_3", data=NoPitPolicy())[1].unavailable_reason == "PIT_METADATA_REQUIRED"
    assert _run("real_ts_mean_3", data=NoLags())[1].unavailable_reason == "PIT_METADATA_REQUIRED"
    assert _run("real_ts_mean_3", data=NoCalendar())[1].unavailable_reason == "INVALID_TIME_AXIS"
    assert _run("real_ts_mean_3", data=DupStamps())[1].unavailable_reason == "INVALID_TIME_AXIS"
    assert _run("real_ts_mean_3", data=EarlyAvail())[1].unavailable_reason == "PIT_VIOLATION"


def test_per_bar_pit_delayed_availability_and_later_history_eligibility_f8_f9_f15():
    """F1 / F8 / F9 / F15: 5-day lag and delayed observations are NOT rejected by the retired
    next-bar check; instead each bar strictly enforces available_time <= min(t, cutoff) and
    event_time + governed_lag <= min(t, cutoff) without leaking or rewriting earlier bars."""
    axis = [
        "2026-11-02T05:30:00Z",
        "2026-11-03T05:30:00Z",
        "2026-11-04T05:30:00Z",
        "2026-11-05T05:30:00Z",
    ]
    # F8/F15: t0 observation becomes available at t1 (1 day late); lag(x, 1) at t1 sees t0!
    lag_case = {
        "expression": {"op": "lag", "args": [{"ref": "rev"}, {"const_param": "k"}]},
        "parameters": {"k": 1},
    }
    d_f15 = Data(
        stamps=axis,
        inputs={"rev": [10.0, 20.0, 30.0, 40.0]},
        available_at=[
            "2026-11-03T05:30:00Z",  # t0 not available until t1
            "2026-11-03T05:30:00Z",
            "2026-11-04T05:30:00Z",
            "2026-11-05T05:30:00Z",
        ],
        input_lags={"rev": {"lag_value": 0, "lag_unit": "days"}},
    )
    a = FactorSeriesWidgetAdapter(Rules(lag_case), d_f15, executor=_SHARED_EXECUTOR)
    r_lag = a.query(_req(lag_case), utc_now=CUT_Z)
    assert r_lag.status == "ok", r_lag
    _RESULT_V2_VALIDATOR.validate(r_lag.data)
    assert r_lag.data["warmup_count"] == 1
    assert r_lag.data["points"] == [
        {"timestamp": axis[0], "value": None, "validity_reason": "insufficient_history"},
        {"timestamp": axis[1], "value": 10.0, "validity_reason": None},
        {"timestamp": axis[2], "value": 20.0, "validity_reason": None},
        {"timestamp": axis[3], "value": 30.0, "validity_reason": None},
    ]

    # Direct ref at t0 must still be not_yet_available (does not rewrite t0), warmup_count=0
    direct_case = {"expression": {"ref": "rev"}, "parameters": {}}
    a_dir = FactorSeriesWidgetAdapter(Rules(direct_case), d_f15, executor=_SHARED_EXECUTOR)
    r_dir = a_dir.query(_req(direct_case), utc_now=CUT_Z)
    assert r_dir.status == "ok"
    assert r_dir.data["warmup_count"] == 0
    assert r_dir.data["points"][0] == {
        "timestamp": axis[0], "value": None, "validity_reason": "not_yet_available"
    }
    assert r_dir.data["points"][1]["value"] == 20.0

    # F9: 5-day governed lag (previously crashed with PIT_VIOLATION under legacy next-bar filter)
    d_lag5 = Data(
        stamps=_STAMPS,
        inputs={"rev": _CLOSES},
        available_at=list(_STAMPS),
        input_lags={"rev": {"lag_value": 5, "lag_unit": "days", "projection": "latest_as_of"}},
    )
    a_lag5 = FactorSeriesWidgetAdapter(Rules(direct_case), d_lag5, executor=_SHARED_EXECUTOR)
    r_lag5 = a_lag5.query(_req(direct_case), utc_now=CUT_Z)
    assert r_lag5.status == "ok", r_lag5
    _RESULT_V2_VALIDATOR.validate(r_lag5.data)
    # First 5 days (Nov 2..6) cannot see Nov 2 yet (available Nov 7); Nov 9 sees Nov 4 (lag 5d)!
    assert all(p["validity_reason"] == "not_yet_available" for p in r_lag5.data["points"][:5])
    assert r_lag5.data["points"][5]["value"] == 101.0  # Nov 4 value eligible by Nov 9
    assert r_lag5.data["warmup_count"] == 0

    # Future available_at beyond cutoff never leaks: all points remain not_yet_available
    d_future = Data(
        stamps=axis,
        inputs={"rev": [10.0, 20.0, 30.0, 40.0]},
        available_at=["2027-01-01T00:00:00Z"] * len(axis),
        input_lags={"rev": {"lag_value": 0, "lag_unit": "days"}},
    )
    r_fut = FactorSeriesWidgetAdapter(Rules(direct_case), d_future, executor=_SHARED_EXECUTOR).query(
        _req(direct_case), utc_now=CUT_Z
    )
    assert r_fut.status == "ok"
    assert r_fut.data["warmup_count"] == 0
    assert all(p["value"] is None and p["validity_reason"] == "not_yet_available" for p in r_fut.data["points"])


# ---------------------------------------------------------------------------
# 3. P0 F2 Cache Auth Bypass Fix & Immutable 5-Tuple Cache Key
# ---------------------------------------------------------------------------


def test_p0_f2_entitlement_revocation_within_ttl_immediately_denies_and_purges_cache():
    """F2: Revoking a principal's dataset entitlement inside TTL MUST immediately return
    DATASET_NOT_ENTITLED before any cache hit and purge cached entries for that principal."""
    case = _FIX["cases"]["real_ts_mean_3"]
    entitled = {"u1": True, "u2": True}
    read_calls = 0

    def reader(**kw: Any) -> Dict[str, Any]:
        nonlocal read_calls
        read_calls += 1
        return Data(dataset_digest="sha256:snap-1").get_inputs(**kw)

    def meta_fn(**kw: Any) -> Dict[str, Any]:
        return {"dataset_digest": "sha256:snap-1", "pit_policy_id": "pit.v1"}

    dp = GovernedFactorDatasetProvider(
        reader,
        lambda *, tenant_id, user_id, dataset_ref: entitled.get(user_id, False),
        dataset_metadata=meta_fn,
    )
    a = FactorSeriesWidgetAdapter(Rules(case), dp, cache_ttl_seconds=60.0, executor=_SHARED_EXECUTOR)

    # Query 1 by u1 populates cache
    r1 = a.query(_req(case, user_id="u1"), utc_now=CUT_Z)
    assert r1.status == "ok" and read_calls == 1
    assert a.cache_stats()["entries"] == 1

    # Query 2 by u1 hits cache (still entitled)
    r2 = a.query(_req(case, user_id="u1"), utc_now=CUT_Z)
    assert r2.status == "ok" and read_calls == 1
    assert a.cache_stats()["hits"] == 1

    # Query by u2 populates separate principal cache entry
    r_u2 = a.query(_req(case, user_id="u2"), utc_now=CUT_Z)
    assert r_u2.status == "ok" and read_calls == 2
    assert a.cache_stats()["entries"] == 2

    # REVOKE u1 inside TTL!
    entitled["u1"] = False
    r3 = a.query(_req(case, user_id="u1"), utc_now=CUT_Z)
    assert r3.status == "unavailable"
    assert r3.unavailable_reason == "DATASET_NOT_ENTITLED"
    assert read_calls == 2  # reader was NOT called
    # u1's cached entry was purged, while u2's entry remains intact
    stats = a.cache_stats()
    assert stats["purges"] == 1 and stats["entries"] == 1
    assert a.query(_req(case, user_id="u2"), utc_now=CUT_Z).status == "ok"


def test_p0_f2_legacy_provider_without_check_entitlement_cannot_bypass_auth_via_cache():
    """Fail-closed defense in depth: a custom provider without check_entitlement() can never
    serve a revoked principal from cache."""
    case = _FIX["cases"]["real_ts_mean_3"]

    class LegacyOnlyData:
        def __init__(self) -> None:
            self.deny = False

        def get_inputs(self, **kw: Any) -> Dict[str, Any]:
            if self.deny:
                raise PermissionError("revoked")
            return Data().get_inputs(**kw)

    dp = LegacyOnlyData()
    a = FactorSeriesWidgetAdapter(Rules(case), dp, cache_ttl_seconds=60.0, executor=_SHARED_EXECUTOR)
    assert a.query(_req(case), utc_now=CUT_Z).status == "ok"
    dp.deny = True
    denied = a.query(_req(case), utc_now=CUT_Z)
    assert denied.status == "unavailable" and denied.unavailable_reason == "DATASET_NOT_ENTITLED"


def test_cache_key_binds_all_five_immutable_dimensions_and_omitted_cutoff():
    """Verify cache key tuple (dataset_digest, evaluator_semantics_version, pit_policy_id,
    entitlement_scope_hash, canonical_query) differentiates every dimension and omitted cutoff
    never reuses an older cache entry."""
    case = _FIX["cases"]["real_ts_mean_3"]
    d = Data(dataset_digest="sha256:d1", pit_policy_version="pit.v1", entitlement_revision="rev-1")
    a = FactorSeriesWidgetAdapter(
        Rules(case),
        d,
        cache_ttl_seconds=60.0,
        executor=_SHARED_EXECUTOR,
        allowed_semantics_versions=fr.SUPPORTED_EVALUATOR_SEMANTICS_VERSIONS,
    )

    # Baseline query -> miss (calls=1)
    r0 = a.query(_req(case), utc_now=CUT_Z)
    assert r0.status == "ok" and len(d.calls) == 1
    # Exact repeat -> hit (calls=1)
    assert a.query(_req(case), utc_now=CUT_Z).status == "ok" and len(d.calls) == 1

    # 1) dataset_digest changes -> miss (calls=2)
    d.dataset_digest = "sha256:d2"
    r_ds = a.query(_req(case), utc_now=CUT_Z)
    assert r_ds.status == "ok" and len(d.calls) == 2
    assert r_ds.lineage[0].query_hash != r0.lineage[0].query_hash

    # 2) evaluator_semantics_version changes (F14) -> miss (calls=3) & distinct lineage hash
    r_v1 = a.query(_req(case, evaluator_semantics_version=fr.EVALUATOR_SEMANTICS_V1), utc_now=CUT_Z)
    assert r_v1.status == "ok" and len(d.calls) == 3
    assert r_v1.lineage[0].query_hash != r_ds.lineage[0].query_hash

    # 3) pit_policy_id changes -> miss (calls=4)
    d.pit_policy_version = "pit.v2"
    r_pit = a.query(_req(case), utc_now=CUT_Z)
    assert r_pit.status == "ok" and len(d.calls) == 4
    assert r_pit.lineage[0].query_hash != r_ds.lineage[0].query_hash

    # 4) entitlement_scope_hash changes -> miss (calls=5)
    d.entitlement_revision = "rev-2"
    r_ent = a.query(_req(case), utc_now=CUT_Z)
    assert r_ent.status == "ok" and len(d.calls) == 5

    # 5) canonical_query changes (instrument) -> miss (calls=6)
    assert a.query(_req(case, instrument="Y"), utc_now=CUT_Z).status == "ok" and len(d.calls) == 6

    # Inspect actual cache key structure: 5-tuple of non-empty strings
    keys = a.cache_stats()["keys"]
    assert len(keys) == 6
    assert all(isinstance(k, tuple) and len(k) == 5 and all(isinstance(x, str) and x for x in k) for k in keys)

    # Omitted cutoff NEVER reuses cached entry even with identical utc_now
    calls_before = len(d.calls)
    r_omit1 = a.query(_req(case, cutoff=None), utc_now=CUT_Z)
    r_omit2 = a.query(_req(case, cutoff=None), utc_now=CUT_Z)
    assert r_omit1.status == "ok" and r_omit2.status == "ok"
    assert len(d.calls) == calls_before + 2


def test_rate_limit_and_cache_guard():
    case = _FIX["cases"]["real_ts_mean_3"]
    d = Data()
    a = FactorSeriesWidgetAdapter(
        Rules(case), d, rate_limit_per_minute=2, cache_ttl_seconds=60, executor=_SHARED_EXECUTOR
    )
    r1 = a.query(_req(case), utc_now=CUT_Z)
    r2 = a.query(_req(case), utc_now=CUT_Z)
    assert r1.status == r2.status == "ok" and len(d.calls) == 1  # second is cached
    assert len(d.entitlement_calls) >= 2  # entitlement re-checked on EVERY query
    other = _req(case, instrument="Y")
    assert a.query(other, utc_now=CUT_Z).status == "ok"
    third = _req(case, instrument="Z")
    assert a.query(third, utc_now=CUT_Z).unavailable_reason == "RATE_LIMITED"


def test_cache_entry_and_byte_bounds_and_ttl_expiry():
    case = _FIX["cases"]["real_ts_mean_3"]
    t = [0.0]
    d = Data()
    a = FactorSeriesWidgetAdapter(
        Rules(case),
        d,
        cache_ttl_seconds=10.0,
        cache_max_entries=2,
        cache_max_bytes=64 * 1024,
        clock=lambda: t[0],
        executor=_SHARED_EXECUTOR,
    )
    assert a.query(_req(case, instrument="A"), utc_now=CUT_Z).status == "ok"
    assert a.query(_req(case, instrument="B"), utc_now=CUT_Z).status == "ok"
    assert a.query(_req(case, instrument="C"), utc_now=CUT_Z).status == "ok"
    assert a.cache_stats()["entries"] <= 2

    # Advance past TTL -> cache miss forces fresh read
    calls_before = len(d.calls)
    t[0] = 15.0
    assert a.query(_req(case, instrument="C"), utc_now=CUT_Z).status == "ok"
    assert len(d.calls) == calls_before + 1


def test_rate_limit_table_is_pruned_and_capped(monkeypatch):
    from . import factor_series as m

    monkeypatch.setattr(m, "HITS_MAX_KEYS", 3)
    t = [0.0]
    a = FactorSeriesWidgetAdapter(
        Rules(_FIX["cases"]["real_ts_mean_3"]),
        Data(),
        clock=lambda: t[0],
        executor=_SHARED_EXECUTOR,
    )
    assert [a._rate_limited(("t", f"u{i}")) for i in range(3)] == [False] * 3
    assert a._rate_limited(("t", "u9")) is True  # saturated: fail closed
    t[0] = 120.0
    assert a._rate_limited(("t", "u9")) is False and len(a._hits) <= 3


def test_governed_providers_fail_closed_and_entitled():
    rp = GovernedFactorRuleProvider(lambda **kw: None)
    assert rp.get_rule(tenant_id="t", user_id="u", rule_ref="x") is None
    dp = GovernedFactorDatasetProvider(lambda **kw: {"timestamps": []}, lambda **kw: False)
    with pytest.raises(PermissionError):
        dp.check_entitlement(tenant_id="t", user_id="u", dataset_ref="d")
    with pytest.raises(PermissionError):
        dp.get_inputs(tenant_id="t", user_id="u", dataset_ref="d")


def test_governed_providers_fail_closed_on_backend_exceptions():
    def boom(**kw: Any) -> Any:
        raise RuntimeError("down")

    assert GovernedFactorRuleProvider(boom).get_rule(tenant_id="t", user_id="u", rule_ref="x") is None
    with pytest.raises(PermissionError):
        GovernedFactorDatasetProvider(lambda **kw: {}, boom).check_entitlement(
            tenant_id="t", user_id="u", dataset_ref="d"
        )
    with pytest.raises(PermissionError):
        GovernedFactorDatasetProvider(lambda **kw: {}, boom).get_inputs(
            tenant_id="t", user_id="u", dataset_ref="d"
        )
    assert (
        GovernedFactorDatasetProvider(boom, lambda **kw: True).get_inputs(
            tenant_id="t", user_id="u", dataset_ref="d"
        )
        is None
    )


# ---------------------------------------------------------------------------
# 4. Bounded Subprocess Executor: admission budgets, aggregate fairness,
#    queue/provider/exec deadlines, in-flight cancel/terminate/replace,
#    async off-event-loop, and worst-cold concurrency (Acceptance 3 / F4)
# ---------------------------------------------------------------------------


def _make_series(n_bars: int) -> tuple[List[str], List[float], str, str, str]:
    t0 = datetime(2010, 1, 1, 5, 30, tzinfo=timezone.utc)
    stamps = [(t0 + timedelta(days=i)).isoformat().replace("+00:00", "Z") for i in range(n_bars)]
    closes = [100.0 + (i % 97) * 0.5 for i in range(n_bars)]
    return stamps, closes, stamps[0], (t0 + timedelta(days=n_bars)).isoformat().replace("+00:00", "Z"), (
        t0 + timedelta(days=n_bars + 1)
    ).isoformat().replace("+00:00", "Z")


def test_cpu_cost_cap_and_ast_input_byte_budgets():
    case = _FIX["cases"]["real_ts_mean_3"]
    a = FactorSeriesWidgetAdapter(Rules(case), Data(), max_rolling_cost=5)
    try:
        r = a.query(_req(case), utc_now=CUT_Z)
        assert r.unavailable_reason == "COMPUTE_BUDGET_EXCEEDED"
        # Over-budget request rejected BEFORE spawning any subprocess worker
        assert a.executor.stats()["live_worker_count"] == 0
    finally:
        a.close()

    # Input byte budget enforced before enqueueing
    tiny_bytes_profile = FactorExecutionProfile(max_input_bytes=128)
    ex = BoundedFactorExecutor(profile=tiny_bytes_profile)
    try:
        res = ex.execute(
            tenant_id="t1",
            user_id="u1",
            expression=case["expression"],
            inputs={"close": _CLOSES},
            parameters=case["parameters"],
            timestamps=_STAMPS,
            available_at=_STAMPS,
            input_lags={"close": {"lag_value": 0, "lag_unit": "days"}},
            cutoff=CUT_Z,
            pit_policy_version="pit.v1",
            calendar_id="TWSE",
            calendar_version="2026.1",
        )
        assert not res.ok and res.error_code == "COMPUTE_BUDGET_EXCEEDED"
        assert ex.stats()["live_worker_count"] == 0
    finally:
        ex.shutdown()


def test_cost_cap_sums_all_rolling_nodes():
    case = {
        "expression": {
            "op": "add",
            "args": [
                {"op": "ts_mean", "args": [{"ref": "close"}, {"const_param": "w"}]},
                {"op": "ts_std", "args": [{"ref": "close"}, {"const_param": "w"}]},
            ],
        },
        "parameters": {"w": 3},
    }
    n = len(_STAMPS)
    single = fr.rolling_cost(case["expression"]["args"][0], case["parameters"], n)
    a1 = FactorSeriesWidgetAdapter(Rules(case), Data(), max_rolling_cost=2 * single)
    a2 = FactorSeriesWidgetAdapter(Rules(case), Data(), max_rolling_cost=10 * single)
    try:
        assert a1.query(_req(case), utc_now=CUT_Z).unavailable_reason == "COMPUTE_BUDGET_EXCEEDED"
        assert a2.query(_req(case), utc_now=CUT_Z).status == "ok"
    finally:
        a1.close()
        a2.close()


def test_profile_validation_and_replica_partition_fairness():
    # Invalid zero/unbounded bounds fail closed
    with pytest.raises(ValueError):
        FactorExecutionProfile(max_workers=0)
    with pytest.raises(ValueError):
        FactorExecutionProfile(max_input_bytes=0)
    # One tenant cannot consume all workers when max_workers > 1
    with pytest.raises(ValueError):
        FactorExecutionProfile(max_workers=2, aggregate_tenant_max_in_flight=2)
    # Cannot partition aggregate=1 across 2 replicas conservatively
    with pytest.raises(ValueError):
        FactorExecutionProfile(
            replica_count=2,
            fairness_mode="conservative_partition",
            max_workers=2,
            aggregate_tenant_max_in_flight=1,
        )
    # Conservative partition guarantees replica_count * local <= aggregate
    prof = FactorExecutionProfile(
        replica_count=2,
        fairness_mode="conservative_partition",
        max_workers=2,
        aggregate_tenant_max_in_flight=2,
        aggregate_tenant_max_queued=6,
        aggregate_user_max_in_flight=2,
        aggregate_user_max_queued=4,
        aggregate_tenant_cost_per_minute=20_000_000,
        aggregate_user_cost_per_minute=10_000_000,
    )
    assert prof.replica_count * prof.local_tenant_max_in_flight <= prof.aggregate_tenant_max_in_flight
    assert prof.replica_count * prof.local_tenant_max_queued <= prof.aggregate_tenant_max_queued
    assert prof.replica_count * prof.local_tenant_cost_per_minute <= prof.aggregate_tenant_cost_per_minute


def test_subprocess_isolation_and_provider_deadline():
    case = _FIX["cases"]["real_ts_mean_3"]
    # Verify execution runs in a child OS process (different PID from BFF test process)
    res = _SHARED_EXECUTOR.execute(
        tenant_id="t1",
        user_id="u1",
        expression=case["expression"],
        inputs={"close": _CLOSES},
        parameters=case["parameters"],
        timestamps=_STAMPS,
        available_at=_STAMPS,
        input_lags={"close": {"lag_value": 0, "lag_unit": "days"}},
        cutoff=CUT_Z,
        pit_policy_version="pit.v1",
        calendar_id="TWSE",
        calendar_version="2026.1",
    )
    assert res.ok and res.worker_pid is not None and res.worker_pid != os.getpid()

    # Slow dataset provider exceeds provider_deadline_seconds -> COMPUTE_DEADLINE_EXCEEDED
    class SlowData(Data):
        def get_inputs(self, **kw: Any) -> Dict[str, Any]:
            time.sleep(0.35)
            return super().get_inputs(**kw)

    prof = FactorExecutionProfile(provider_deadline_seconds=0.05)
    a = FactorSeriesWidgetAdapter(Rules(case), SlowData(), execution_profile=prof)
    try:
        r = a.query(_req(case), utc_now=CUT_Z)
        assert r.status == "unavailable" and r.unavailable_reason == "COMPUTE_DEADLINE_EXCEEDED"
    finally:
        a.close()


def _heavy_case_and_data(n_bars: int = 2500):
    stamps, closes, start_z, end_z, cut_z = _make_series(n_bars)
    # Compound rolling tree (~300-600ms in subprocess, well under cost cap)
    expr = {
        "op": "add",
        "args": [
            {"op": "ts_rank", "args": [{"ref": "close"}, {"const_param": "w"}]},
            {"op": "ts_corr", "args": [{"ref": "close"}, {"ref": "close"}, {"const_param": "w"}]},
        ],
    }
    params = {"w": 180}
    case = {"expression": expr, "parameters": params}
    return case, stamps, closes, start_z, end_z, cut_z


def test_in_flight_deadline_kills_reaps_and_replaces_worker():
    """Hard execution deadline kills the running OS worker, waits for OS reap before releasing
    admission tokens, and spawns a fresh replacement worker for the next query."""
    case, stamps, closes, _, _, cut_z = _heavy_case_and_data(n_bars=3000)
    light_case = _FIX["cases"]["real_ts_mean_3"]
    prof = FactorExecutionProfile(
        max_workers=1,
        aggregate_tenant_max_in_flight=1,
        aggregate_user_max_in_flight=1,
        max_weighted_cost=20_000_000,
        aggregate_tenant_cost_per_minute=100_000_000,
        aggregate_user_cost_per_minute=100_000_000,
        execution_deadline_seconds=0.04,
        total_deadline_seconds=5.0,
    )
    ex = BoundedFactorExecutor(profile=prof)
    try:
        # Warm up 1 worker first so startup time is not counted against the 40ms execution deadline
        warm = ex.execute(
            tenant_id="t1",
            user_id="u1",
            expression=light_case["expression"],
            inputs={"close": _CLOSES},
            parameters=light_case["parameters"],
            timestamps=_STAMPS,
            available_at=_STAMPS,
            input_lags={"close": {"lag_value": 0, "lag_unit": "days"}},
            cutoff=CUT_Z,
            pit_policy_version="pit.v1",
            calendar_id="TWSE",
            calendar_version="2026.1",
        )
        assert warm.ok and warm.worker_pid is not None
        old_pid = warm.worker_pid

        # Heavy query exceeds 40ms execution deadline -> killed & reaped
        over = ex.execute(
            tenant_id="t1",
            user_id="u1",
            expression=case["expression"],
            inputs={"close": closes},
            parameters=case["parameters"],
            timestamps=stamps,
            available_at=stamps,
            input_lags={"close": {"lag_value": 0, "lag_unit": "days"}},
            cutoff=cut_z,
            pit_policy_version="pit.v1",
            calendar_id="TWSE",
            calendar_version="2026.1",
        )
        assert not over.ok and over.error_code == "COMPUTE_DEADLINE_EXCEEDED"
        assert over.worker_pid == old_pid

        # Prove OS process is actually dead and reaped (no zombie, no leaked in-flight slot)
        with pytest.raises(ProcessLookupError):
            os.kill(old_pid, 0)
        st = ex.stats()
        assert st["terminated_worker_count"] >= 1
        assert st["reaped_worker_count"] >= 1
        assert old_pid in st["reaped_pids"]
        assert st["in_flight_count"] == 0

        # Subsequent light query spawns a fresh replacement worker with a NEW PID
        after = ex.execute(
            tenant_id="t1",
            user_id="u1",
            expression=light_case["expression"],
            inputs={"close": _CLOSES},
            parameters=light_case["parameters"],
            timestamps=_STAMPS,
            available_at=_STAMPS,
            input_lags={"close": {"lag_value": 0, "lag_unit": "days"}},
            cutoff=CUT_Z,
            pit_policy_version="pit.v1",
            calendar_id="TWSE",
            calendar_version="2026.1",
        )
        assert after.ok and after.worker_pid is not None and after.worker_pid != old_pid
    finally:
        ex.shutdown()


def test_in_flight_and_queued_cancellation_terminates_worker_and_releases_bytes():
    """In-flight cancellation kills the OS subprocess and never populates cache; queued
    cancellation removes the job before execution and releases queued_bytes."""
    case, stamps, closes, start_z, end_z, cut_z = _heavy_case_and_data(n_bars=3000)
    light_case = _FIX["cases"]["real_ts_mean_3"]
    prof = FactorExecutionProfile(
        max_workers=1,
        aggregate_tenant_max_in_flight=1,
        aggregate_tenant_max_queued=2,
        aggregate_user_max_in_flight=1,
        aggregate_user_max_queued=2,
        max_weighted_cost=20_000_000,
        aggregate_tenant_cost_per_minute=100_000_000,
        aggregate_user_cost_per_minute=100_000_000,
        execution_deadline_seconds=5.0,
        total_deadline_seconds=8.0,
    )
    ex = BoundedFactorExecutor(profile=prof)
    try:
        # Warm up 1 worker
        warm = ex.execute(
            tenant_id="t1",
            user_id="u1",
            expression=light_case["expression"],
            inputs={"close": _CLOSES},
            parameters=light_case["parameters"],
            timestamps=_STAMPS,
            available_at=_STAMPS,
            input_lags={"close": {"lag_value": 0, "lag_unit": "days"}},
            cutoff=CUT_Z,
            pit_policy_version="pit.v1",
            calendar_id="TWSE",
            calendar_version="2026.1",
        )
        assert warm.ok and warm.worker_pid is not None
        old_pid = warm.worker_pid

        d_heavy = Data(stamps=stamps, closes=closes)
        adapter = FactorSeriesWidgetAdapter(
            Rules(case), d_heavy, cache_ttl_seconds=60.0, executor=ex
        )
        req_heavy = _req(
            case,
            cutoff=cut_z,
            window={"start": start_z, "end": end_z},
        )
        tok1 = CancellationToken()
        tok2 = CancellationToken()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(adapter.query, req_heavy, False, cut_z, cancel_token=tok1)
            # Wait briefly for f1 to enter in-flight, then submit f2 into queue
            deadline_wait = time.monotonic() + 2.0
            while ex.stats()["in_flight_count"] < 1 and time.monotonic() < deadline_wait:
                time.sleep(0.005)
            f2 = pool.submit(adapter.query, req_heavy, False, cut_z, cancel_token=tok2)
            deadline_wait = time.monotonic() + 2.0
            while ex.stats()["queued_count"] < 1 and time.monotonic() < deadline_wait:
                time.sleep(0.005)

            # Cancel queued job first, then cancel in-flight job
            tok2.cancel()
            r2 = f2.result(timeout=5.0)
            tok1.cancel()
            r1 = f1.result(timeout=5.0)

        assert r1.status == "unavailable" and r2.status == "unavailable"
        assert adapter.cache_stats()["entries"] == 0  # cancelled jobs NEVER populate cache
        with pytest.raises(ProcessLookupError):
            os.kill(old_pid, 0)
        st = ex.stats()
        assert st["queued_count"] == 0 and st["queued_bytes"] == 0 and st["in_flight_count"] == 0
        assert st["cancelled_count"] >= 2
        assert st["terminated_worker_count"] >= 1
    finally:
        ex.shutdown()


def test_aggregate_tenant_fairness_queue_expiry_and_multi_replica_coordination():
    """Tenant A flooding heavy requests cannot starve Tenant B; full queue returns COMPUTE_BUSY;
    expired queued job returns COMPUTE_DEADLINE_EXCEEDED and frees queued_bytes; two executors
    sharing one FairnessCoordinator enforce cluster-wide aggregate tenant fairness."""
    case, stamps, closes, _, _, cut_z = _heavy_case_and_data(n_bars=2500)
    light_case = _FIX["cases"]["real_ts_mean_3"]

    # Part A: Single-replica fairness (max_workers=2, per_tenant_max_in_flight=1, max_queued=1)
    prof = FactorExecutionProfile(
        max_workers=2,
        aggregate_tenant_max_in_flight=1,
        aggregate_tenant_max_queued=1,
        aggregate_user_max_in_flight=1,
        aggregate_user_max_queued=1,
        max_queue_size=4,
        max_weighted_cost=20_000_000,
        aggregate_tenant_cost_per_minute=200_000_000,
        aggregate_user_cost_per_minute=200_000_000,
        queue_deadline_seconds=0.5,
        # Generous: fa1 is held in flight (below) while fa2 expires and Tenant B runs.
        execution_deadline_seconds=30.0,
        total_deadline_seconds=40.0,
    )
    ex = BoundedFactorExecutor(profile=prof)
    # Hold fa1's result read so it stays in flight until fa2 has expired, however fast the
    # runner computes the heavy case.
    release_fa1 = threading.Event()
    fa1_thread = threading.local()
    real_read = factor_executor._read_exact_fd

    def _gated_read(*args: Any, **kwargs: Any):
        if getattr(fa1_thread, "held", False):
            release_fa1.wait(timeout=20.0)
        return real_read(*args, **kwargs)

    def _execute_fa1(**kwargs: Any):
        fa1_thread.held = True
        try:
            return ex.execute(**kwargs)
        finally:
            fa1_thread.held = False

    mp = pytest.MonkeyPatch()
    mp.setattr(factor_executor, "_read_exact_fd", _gated_read)
    try:
        # Warm both worker slots so tenant B doesn't pay cold startup during fairness assertion
        for tid in ("tA", "tB"):
            w = ex.execute(
                tenant_id=tid,
                user_id="u1",
                expression=light_case["expression"],
                inputs={"close": _CLOSES},
                parameters=light_case["parameters"],
                timestamps=_STAMPS,
                available_at=_STAMPS,
                input_lags={"close": {"lag_value": 0, "lag_unit": "days"}},
                cutoff=CUT_Z,
                pit_policy_version="pit.v1",
                calendar_id="TWSE",
                calendar_version="2026.1",
            )
            assert w.ok

        with ThreadPoolExecutor(max_workers=4) as pool:
            try:
                # Tenant A starts 1 heavy job (fills its 1 in-flight slot)
                fa1 = pool.submit(
                    _execute_fa1,
                    tenant_id="tA",
                    user_id="u1",
                    expression=case["expression"],
                    inputs={"close": closes},
                    parameters=case["parameters"],
                    timestamps=stamps,
                    available_at=stamps,
                    input_lags={"close": {"lag_value": 0, "lag_unit": "days"}},
                    cutoff=cut_z,
                    pit_policy_version="pit.v1",
                    calendar_id="TWSE",
                    calendar_version="2026.1",
                )
                t_wait = time.monotonic() + 2.0
                while ex.stats()["in_flight_count"] < 1 and time.monotonic() < t_wait:
                    time.sleep(0.005)

                # Tenant A queues a 2nd job (fills its 1 queued slot; will expire after 500ms queue deadline)
                fa2 = pool.submit(
                    ex.execute,
                    tenant_id="tA",
                    user_id="u1",
                    expression=case["expression"],
                    inputs={"close": closes},
                    parameters=case["parameters"],
                    timestamps=stamps,
                    available_at=stamps,
                    input_lags={"close": {"lag_value": 0, "lag_unit": "days"}},
                    cutoff=cut_z,
                    pit_policy_version="pit.v1",
                    calendar_id="TWSE",
                    calendar_version="2026.1",
                )
                t_wait = time.monotonic() + 2.0
                while ex.stats()["queued_count"] < 1 and time.monotonic() < t_wait:
                    time.sleep(0.005)

                # Tenant A's 3rd job is rejected IMMEDIATELY with COMPUTE_BUSY (tenant queue cap)
                ra3 = ex.execute(
                    tenant_id="tA",
                    user_id="u1",
                    expression=light_case["expression"],
                    inputs={"close": _CLOSES},
                    parameters=light_case["parameters"],
                    timestamps=_STAMPS,
                    available_at=_STAMPS,
                    input_lags={"close": {"lag_value": 0, "lag_unit": "days"}},
                    cutoff=CUT_Z,
                    pit_policy_version="pit.v1",
                    calendar_id="TWSE",
                    calendar_version="2026.1",
                )
                assert not ra3.ok and ra3.error_code == "COMPUTE_BUSY"

                # Meanwhile Tenant B executes IMMEDIATELY on the 2nd worker without waiting for Tenant A!
                tb_start = time.monotonic()
                rb = ex.execute(
                    tenant_id="tB",
                    user_id="u2",
                    expression=light_case["expression"],
                    inputs={"close": _CLOSES},
                    parameters=light_case["parameters"],
                    timestamps=_STAMPS,
                    available_at=_STAMPS,
                    input_lags={"close": {"lag_value": 0, "lag_unit": "days"}},
                    cutoff=CUT_Z,
                    pit_policy_version="pit.v1",
                    calendar_id="TWSE",
                    calendar_version="2026.1",
                )
                assert rb.ok and rb.queue_wait_ms < 200.0, f"Tenant B starved: {rb}"

                ra2 = fa2.result(timeout=8.0)
                assert not fa1.done()  # fa2 expired while fa1 still held the tenant slot
                release_fa1.set()
                ra1 = fa1.result(timeout=40.0)
                assert ra1.ok
                assert not ra2.ok and ra2.error_code == "COMPUTE_DEADLINE_EXCEEDED"
            finally:
                release_fa1.set()

        st = ex.stats()
        assert st["queued_count"] == 0 and st["queued_bytes"] == 0 and st["in_flight_count"] == 0
    finally:
        release_fa1.set()
        mp.undo()
        ex.shutdown()

    # Part B: Multi-replica coordinated fairness across 2 distinct executors
    shared = InMemoryFairnessCoordinator()
    coord_prof = FactorExecutionProfile(
        replica_count=2,
        fairness_mode="coordinated",
        max_workers=2,
        aggregate_tenant_max_in_flight=1,
        aggregate_tenant_max_queued=1,
        aggregate_user_max_in_flight=1,
        aggregate_user_max_queued=1,
        max_weighted_cost=20_000_000,
        aggregate_tenant_cost_per_minute=200_000_000,
        aggregate_user_cost_per_minute=200_000_000,
        queue_deadline_seconds=0.5,
    )
    ex1 = BoundedFactorExecutor(profile=coord_prof, fairness=shared)
    ex2 = BoundedFactorExecutor(profile=coord_prof, fairness=shared)
    try:
        # Hold tenant-X in-flight on replica 1; replica 2 sees the aggregate limit and cannot double-run!
        assert shared.try_acquire_queue(
            tenant_id="tX", user_id="u1", weighted_cost=100,
            tenant_max_queued=1, user_max_queued=1,
            tenant_cost_per_minute=1000, user_cost_per_minute=1000, now=1.0,
        )
        assert shared.try_transition_queue_to_in_flight(
            tenant_id="tX", user_id="u1", weighted_cost=100,
            tenant_max_in_flight=1, user_max_in_flight=1,
            tenant_cost_per_minute=1000, user_cost_per_minute=1000, now=1.0,
        )
        # Replica 2 tries to run tX immediately while replica 1 holds the single aggregate slot -> queue expires!
        r_rep2 = ex2.execute(
            tenant_id="tX",
            user_id="u1",
            expression=light_case["expression"],
            inputs={"close": _CLOSES},
            parameters=light_case["parameters"],
            timestamps=_STAMPS,
            available_at=_STAMPS,
            input_lags={"close": {"lag_value": 0, "lag_unit": "days"}},
            cutoff=CUT_Z,
            pit_policy_version="pit.v1",
            calendar_id="TWSE",
            calendar_version="2026.1",
        )
        assert not r_rep2.ok and r_rep2.error_code == "COMPUTE_DEADLINE_EXCEEDED"
        shared.release_in_flight(tenant_id="tX", user_id="u1")
        # Now replica 2 succeeds cleanly
        r_rep2_ok = ex2.execute(
            tenant_id="tX",
            user_id="u1",
            expression=light_case["expression"],
            inputs={"close": _CLOSES},
            parameters=light_case["parameters"],
            timestamps=_STAMPS,
            available_at=_STAMPS,
            input_lags={"close": {"lag_value": 0, "lag_unit": "days"}},
            cutoff=CUT_Z,
            pit_policy_version="pit.v1",
            calendar_id="TWSE",
            calendar_version="2026.1",
        )
        assert r_rep2_ok.ok
    finally:
        ex1.shutdown()
        ex2.shutdown()


def test_worker_restart_frequency_cap_fails_closed():
    """Repeated worker crashes/terminations beyond max_restarts_per_minute fail closed with COMPUTE_BUSY."""
    light_case = _FIX["cases"]["real_ts_mean_3"]
    prof = FactorExecutionProfile(
        max_workers=1,
        aggregate_tenant_max_in_flight=1,
        aggregate_user_max_in_flight=1,
        max_restarts_per_minute=2,
    )
    # Worker command that exits immediately to simulate repeated crashes
    ex = BoundedFactorExecutor(profile=prof, worker_command=["python3", "-c", "import sys; sys.exit(1)"])
    try:
        r1 = ex.execute(
            tenant_id="t1", user_id="u1", expression=light_case["expression"],
            inputs={"close": _CLOSES}, parameters=light_case["parameters"], timestamps=_STAMPS,
            available_at=_STAMPS, input_lags={"close": {"lag_value": 0, "lag_unit": "days"}},
            cutoff=CUT_Z, pit_policy_version="pit.v1", calendar_id="TWSE", calendar_version="2026.1",
        )
        r2 = ex.execute(
            tenant_id="t1", user_id="u1", expression=light_case["expression"],
            inputs={"close": _CLOSES}, parameters=light_case["parameters"], timestamps=_STAMPS,
            available_at=_STAMPS, input_lags={"close": {"lag_value": 0, "lag_unit": "days"}},
            cutoff=CUT_Z, pit_policy_version="pit.v1", calendar_id="TWSE", calendar_version="2026.1",
        )
        r3 = ex.execute(
            tenant_id="t1", user_id="u1", expression=light_case["expression"],
            inputs={"close": _CLOSES}, parameters=light_case["parameters"], timestamps=_STAMPS,
            available_at=_STAMPS, input_lags={"close": {"lag_value": 0, "lag_unit": "days"}},
            cutoff=CUT_Z, pit_policy_version="pit.v1", calendar_id="TWSE", calendar_version="2026.1",
        )
        assert not r1.ok and r1.error_code == "SOURCE_UNAVAILABLE"
        assert not r2.ok and r2.error_code == "SOURCE_UNAVAILABLE"
        assert not r3.ok and r3.error_code == "COMPUTE_BUSY"
        assert ex.stats()["reaped_worker_count"] == 2
        assert ex.stats()["in_flight_count"] == 0
    finally:
        ex.shutdown()


def _light_execution():
    case = _FIX["cases"]["real_ts_mean_3"]
    return dict(
        tenant_id="t", user_id="u", expression=case["expression"], inputs={"close": _CLOSES},
        parameters=case["parameters"], timestamps=_STAMPS, available_at=_STAMPS,
        input_lags={"close": {"lag_value": 0, "lag_unit": "days"}}, cutoff=CUT_Z,
        pit_policy_version="pit.v1", calendar_id="TWSE", calendar_version="2026.1",
    )


def _assert_released(ex, pid=None):
    stats = ex.stats()
    assert (stats["queued_count"], stats["queued_bytes"], stats["in_flight_count"]) == (0, 0, 0)
    assert not any(stats["fairness"].values())
    assert not ex._fairness._tenant_queued_cost and not ex._fairness._user_queued_cost
    if pid is not None:
        assert stats["reaped_pids"].count(pid) == 1
        assert pid not in stats["live_worker_pids"]
        with pytest.raises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)


def test_base_token_cancelled_before_and_during_admission(monkeypatch):
    ex = BoundedFactorExecutor()
    token = CancellationToken()
    token.cancel()
    try:
        assert ex.execute(cancel_token=token, **_light_execution()).cancelled
        token = CancellationToken()
        acquire = ex._fairness.try_acquire_queue

        def cancel_after_acquire(**kwargs):
            assert acquire(**kwargs)
            token.cancel()
            return True

        with monkeypatch.context() as patch:
            patch.setattr(ex._fairness, "try_acquire_queue", cancel_after_acquire)
            # Fail on unsafe synchronous registration before the original
            # callback could wedge the test process on this non-reentrant lock.
            register = token.on_cancel

            def safe_register(callback):
                assert not ex._lock.locked()
                register(callback)

            patch.setattr(token, "on_cancel", safe_register)
            result = ex.execute(cancel_token=token, **_light_execution())
        assert result.cancelled and result.error_code == "COMPUTE_CANCELLED"
        assert ex.stats()["restarted_worker_count"] == 0
        _assert_released(ex)
        assert ex.execute(**_light_execution()).ok
    finally:
        ex.shutdown()


def test_reused_token_does_not_retain_completed_providers_or_executors():
    token = CancellationToken()
    ex = BoundedFactorExecutor()
    ref = weakref.ref(ex)
    try:
        for _ in range(8):
            assert ex.run_provider_call(lambda: 1, cancel_token=token) == ("ok", 1)
            assert ex.execute(cancel_token=token, **_light_execution()).ok
            assert not token._callbacks
    finally:
        ex.shutdown()
    del ex
    gc.collect()
    assert ref() is None


# The child announces readiness but never reads or replies. SIGTERM is
# ignored to exercise the forced kill path. The alarm bounds a broken test.
_STALLED_WORKER = [
    sys.executable, "-c",
    "import os, signal; signal.alarm(12); signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "os.write(1, b'RDY\\n'); signal.pause()",
]


def test_cancel_before_worker_banner_reaps_unregistered_child(monkeypatch):
    token = CancellationToken()
    ex = BoundedFactorExecutor(worker_command=_STALLED_WORKER)
    read = factor_executor._read_exact_fd

    def cancel_on_banner(*args, **kwargs):
        token.cancel()
        return read(*args, **kwargs)

    monkeypatch.setattr(factor_executor, "_read_exact_fd", cancel_on_banner)
    try:
        result = ex.execute(cancel_token=token, **_light_execution())
        assert result.cancelled and result.error_code == "COMPUTE_CANCELLED"
        (pid,) = ex.stats()["reaped_pids"]
        _assert_released(ex, pid)
    finally:
        ex.shutdown()


@pytest.mark.parametrize("entry", ["execute_async", "query_async"])
def test_async_cancel_waits_for_reap_and_releases_once(entry, monkeypatch):
    ex = BoundedFactorExecutor(worker_command=_STALLED_WORKER)
    case = _FIX["cases"]["real_ts_mean_3"]
    adapter = FactorSeriesWidgetAdapter(Rules(case), Data(), executor=ex)
    token = CancellationToken()
    reading, reaping, release = threading.Event(), threading.Event(), threading.Event()
    read = factor_executor._read_exact_fd
    reap = factor_executor._terminate_and_reap

    def observe_read(*args, **kwargs):
        if ex.stats()["live_worker_count"]:  # response read, after startup banner
            reading.set()
        return read(*args, **kwargs)

    def hold_reap(proc, grace):
        reaping.set()
        release.wait(5)
        reap(proc, grace)

    monkeypatch.setattr(factor_executor, "_read_exact_fd", observe_read)
    monkeypatch.setattr(factor_executor, "_terminate_and_reap", hold_reap)

    async def run():
        if entry == "query_async":
            call = adapter.query_async(_req(case), utc_now=CUT_Z, cancel_token=token)
        else:
            call = ex.execute_async(cancel_token=token, **_light_execution())
        task = asyncio.create_task(call)
        try:
            assert await asyncio.to_thread(reading.wait, 5)
            (pid,) = ex.stats()["live_worker_pids"]
            task.cancel()
            assert await asyncio.to_thread(reaping.wait, 3)
            assert token.cancelled and not task.done()
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            assert ex.stats()["in_flight_count"] == 1
            assert ex.stats()["fairness"]["tenant_in_flight"] == {"t": 1}
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=3)
        # Check before asyncio.run shuts down its default executor.
        _assert_released(ex, pid)
        assert ex.stats()["cancelled_count"] == 1
        assert adapter.cache_stats()["entries"] == 0

    try:
        asyncio.run(run())
    finally:
        release.set()
        ex.shutdown()


def test_stalled_input_pipe_honours_deadline_and_reaps():
    ex = BoundedFactorExecutor(
        profile=FactorExecutionProfile(execution_deadline_seconds=0.1),
        worker_command=_STALLED_WORKER,
    )
    try:
        args = _light_execution()
        args["inputs"] = {"close": ["1" * (1536 * 1024)]}
        result = ex.execute(**args)
        assert result.error_code == "COMPUTE_DEADLINE_EXCEEDED"
        assert result.worker_pid is not None and ex.stats()["deadline_exceeded_count"] == 1
        _assert_released(ex, result.worker_pid)
    finally:
        ex.shutdown()


def test_async_cleanup_budget_bounds_wait_and_preserves_cancellation():
    async def run():
        token = CancellationToken()
        started, release = asyncio.Event(), asyncio.Event()

        async def held():
            started.set()
            await release.wait()
            raise RuntimeError("late worker failure")

        profile = FactorExecutionProfile(total_deadline_seconds=0.05, terminate_grace_seconds=0.01)
        work = asyncio.create_task(held())
        task = asyncio.create_task(factor_executor.await_cancellable(work, token, profile=profile))
        try:
            await started.wait()
            task.cancel()
            done, _ = await asyncio.wait([task], timeout=2)
            assert task in done and task.cancelled() and token.cancelled
            assert not work.done()
        finally:
            release.set()
            await asyncio.wait([work, task], timeout=2)
        assert work.done() and not work.cancelled()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["shutdown", "cancel"])
def test_active_and_queued_work_reaps_once(mode, monkeypatch):
    ex = BoundedFactorExecutor(
        profile=FactorExecutionProfile(max_workers=1), worker_command=_STALLED_WORKER,
    )
    queued = threading.Event()
    dispatch = ex._try_dispatch_locked

    def observe_queue(now):
        dispatch(now)
        if ex._queue:
            queued.set()

    monkeypatch.setattr(ex, "_try_dispatch_locked", observe_queue)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            running_token, waiting_token = CancellationToken(), CancellationToken()
            active = pool.submit(ex.execute, cancel_token=running_token, **_light_execution())
            limit = time.monotonic() + 4
            while not ex.stats()["live_worker_pids"] and time.monotonic() < limit:
                time.sleep(0.005)
            (pid,) = ex.stats()["live_worker_pids"]
            waiting = pool.submit(ex.execute, cancel_token=waiting_token, **_light_execution())
            assert queued.wait(1)
            assert ex.stats()["queued_bytes"] > 0
            if mode == "shutdown":
                ex.shutdown()
                assert active.result(timeout=2).error_code == "COMPUTE_BUSY"
                assert waiting.result(timeout=2).error_code == "COMPUTE_BUSY"
            else:
                waiting_token.cancel()
                assert waiting.result(timeout=2).cancelled
                assert ex.stats()["queued_bytes"] == 0
                assert ex.stats()["live_worker_pids"] == [pid]
                running_token.cancel()
                assert active.result(timeout=2).cancelled
                assert ex.stats()["cancelled_count"] == 2
            _assert_released(ex, pid)
        finally:
            ex.shutdown()


def test_async_query_does_not_block_event_loop():
    """Concurrent event-loop ticks continue during a successful evaluation."""
    case, stamps, closes, start_z, end_z, cut_z = _heavy_case_and_data(n_bars=2500)
    prof = FactorExecutionProfile(
        max_workers=2,
        aggregate_tenant_max_in_flight=1,
        max_weighted_cost=20_000_000,
        aggregate_tenant_cost_per_minute=200_000_000,
        aggregate_user_cost_per_minute=200_000_000,
        execution_deadline_seconds=5.0,
        total_deadline_seconds=8.0,
    )
    ex = BoundedFactorExecutor(profile=prof)
    adapter = FactorSeriesWidgetAdapter(
        Rules(case), Data(stamps=stamps, closes=closes), cache_ttl_seconds=0.0, executor=ex
    )
    req = _req(case, cutoff=cut_z, window={"start": start_z, "end": end_z})

    async def _run_async() -> tuple[int, Any]:
        ticks = 0
        stop = False

        async def _ticker() -> None:
            nonlocal ticks
            while not stop:
                ticks += 1
                await asyncio.sleep(0.01)

        tick_task = asyncio.create_task(_ticker())
        resp = await adapter.query_async(req, utc_now=cut_z)
        stop = True
        await tick_task

        return ticks, resp

    try:
        ticks, resp = asyncio.run(_run_async())
        assert resp.status == "ok" and len(resp.data["points"]) == 2500
        assert ticks >= 5, f"Event loop stalled during factor evaluation (only {ticks} ticks)"
        assert ex.stats()["in_flight_count"] == 0
    finally:
        ex.shutdown()


def test_worst_cold_concurrency_and_ordinary_bff_read_isolation():
    """Worst-cold concurrency test (SD §6.2): largest admitted cold 5,000-bar + 503-warmup
    rolling queries across concurrent tenants complete inside budget while ordinary BFF
    StrategyPerformanceWidgetAdapter reads remain fast and unblocked."""
    stamps, closes, _, end_z, cut_z = _make_series(5503)
    start_z = stamps[503]  # 5,000 output bars + 503 warm-up bars
    case = {
        "expression": {"op": "ts_mean", "args": [{"ref": "close"}, {"const_param": "w"}]},
        "parameters": {"w": 504},
    }
    report = inspect_ast_and_cost(case["expression"], case["parameters"], len(stamps))
    assert report.weighted_cost <= FactorExecutionProfile().max_weighted_cost

    prof = FactorExecutionProfile(
        max_workers=2,
        aggregate_tenant_max_in_flight=1,
        aggregate_tenant_max_queued=4,
        aggregate_user_max_in_flight=1,
        aggregate_user_max_queued=4,
        max_queue_size=8,
        aggregate_tenant_cost_per_minute=100_000_000,
        aggregate_user_cost_per_minute=100_000_000,
    )
    ex = BoundedFactorExecutor(profile=prof)
    d = Data(stamps=stamps, closes=closes)
    # cache_ttl_seconds=0 forces 100% cold computations
    adapter = FactorSeriesWidgetAdapter(Rules(case), d, cache_ttl_seconds=0.0, executor=ex)

    class FastPerfProvider:
        def get_strategy_performance(self, tenant_id: str, user_id: str, strategy_id: Any = None):
            return [{"id": "r1", "timestamp": cut_z, "return": 0.05}], cut_z, False

    ordinary = StrategyPerformanceWidgetAdapter(FastPerfProvider())
    ordinary_req = WidgetDataQueryRequest(
        tenant_id="t-ord", user_id="u-ord", widget_type="strategy_performance", cutoff=cut_z, params={}
    )

    try:
        def _run_cold(idx: int):
            req = _req(
                case,
                tenant_id=f"tenant-{idx % 2}",
                user_id=f"user-{idx}",
                cutoff=cut_z,
                instrument=f"SYM-{idx}",
                window={"start": start_z, "end": end_z},
            )
            t0 = time.monotonic()
            resp = adapter.query(req, utc_now=cut_z)
            return resp, (time.monotonic() - t0) * 1000.0

        def _run_ordinary():
            t0 = time.monotonic()
            resp = ordinary.query(ordinary_req, utc_now=cut_z)
            return resp, (time.monotonic() - t0) * 1000.0

        with ThreadPoolExecutor(max_workers=6) as pool:
            cold_futs = [pool.submit(_run_cold, i) for i in range(4)]
            ord_futs = [pool.submit(_run_ordinary) for _ in range(4)]
            cold_results = [f.result(timeout=15.0) for f in cold_futs]
            ord_results = [f.result(timeout=5.0) for f in ord_futs]

        for resp, ms in cold_results:
            assert resp.status == "ok", resp
            assert len(resp.data["points"]) == 5000
            assert resp.data["warmup_count"] == 0  # all 503 warmup bars preceded window.start
            _RESULT_V2_VALIDATOR.validate(resp.data)
            assert ms < 8000.0
        for resp, ms in ord_results:
            assert resp.status == "ok"
            assert ms < 500.0  # ordinary BFF reads unaffected by cold Factor load

        st = ex.stats()
        assert st["completed_count"] == 4
        assert st["queued_count"] == 0 and st["queued_bytes"] == 0 and st["in_flight_count"] == 0
    finally:
        ex.shutdown()


# ---------------------------------------------------------------------------
# 5. End-to-end router wiring + HTTP entitlement revocation within TTL
# ---------------------------------------------------------------------------


def _governed_doc() -> Dict[str, Any]:
    p = _REPO_ROOT / "services/registry/tests/fixtures/factor_series_governed_parity.v1.json"
    return json.loads(p.read_text())


def test_create_agora_router_wires_live_factor_providers_end_to_end():
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient
    from ..router import create_agora_router

    g = _governed_doc()
    ds, rule = g["dataset"], g["rule"]
    seen: Dict[str, Any] = {}
    entitled_flag = {"ok": True}

    def lookup(*, tenant_id: str, user_id: str, rule_ref: str) -> Dict[str, Any]:
        seen["rule"] = (tenant_id, user_id, rule_ref)
        return {k: rule[k] for k in ("rule_version", "expression", "parameters")}

    def reader(*, tenant_id: str, user_id: str, dataset_ref: str, **kw: Any) -> Dict[str, Any]:
        seen["data"] = (tenant_id, user_id, dataset_ref)
        return (
            {k: ds[k] for k in ("dataset_version", "unit", "adjustment", "timestamps", "available_at", "inputs")}
            | {
                "as_of": CUT_Z,
                "calendar_id": "TWSE",
                "calendar_version": "2026.1",
                "pit_policy_version": "pit.v1",
                "input_lags": {"close": {"lag_value": 0, "lag_unit": "days"}},
            }
        )

    app = FastAPI()
    app.include_router(
        create_agora_router(
            extract_identity=lambda a, **_: {"user_id": "u1", "tenant_id": "t1", "roles": ["operator"]},
            require_read_role=lambda _i: None,
            require_write_role=lambda _i: None,
            bff_error=lambda st, _c, m, _r, **_k: HTTPException(st, detail=m),
            utc_now=lambda: CUT_Z,
            sync_servant_agent=lambda _p: {},
            decision_lock_owner=None,
            get_read_store=lambda: None,
            factor_rule_lookup=lookup,
            factor_dataset_reader=reader,
            factor_entitlement_check=lambda **kw: entitled_flag["ok"],
        )
    )
    client = TestClient(app)

    body = {
        "tenant_id": "t1",
        "user_id": "u1",
        "widget_type": "factor_series",
        "cutoff": CUT_Z,
        "params": {
            "rule_ref": "r1",
            "rule_digest": rule["rule_digest"],
            "evaluator_semantics_version": fr.EVALUATOR_SEMANTICS_V2,
            "dataset_ref": ds["dataset_ref"],
            "instrument": "X",
            "frequency": "1d",
            "window": {"start": "2026-11-01T00:00:00Z", "end": "2026-11-12T00:00:00Z"},
        },
    }
    url = "/bff/agora/trading-data/query"
    r = client.post(url, headers={"Authorization": "Bearer x"}, json=body)
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["status"] == "ok", r.text
    _RESULT_V2_VALIDATOR.validate(d["data"])
    got = [p["value"] for p in d["data"]["points"]]
    assert got == [p["value"] for p in g["expected_points"]]
    assert seen["data"] == ("t1", "u1", ds["dataset_ref"])

    # Revoke entitlement within TTL on the SAME live app instance -> immediate DATASET_NOT_ENTITLED!
    entitled_flag["ok"] = False
    denied = client.post(url, headers={"Authorization": "Bearer x"}, json=body)
    assert denied.status_code == 200
    assert denied.json()["data"]["status"] == "denied"
    assert denied.json()["data"]["unavailable_reason"] == "DATASET_NOT_ENTITLED"
