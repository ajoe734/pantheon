"""Tests for ALPHA-TEMPLATE-EVALUATION-20261110 (Dev Plan §3.5).

Covers:
1. Every time-series AlphaTemplate (171 templates: 158 Qlib Alpha158 + 13 Alpha101)
   evaluates on governed Taiwan data and reports 1d/5d/20d Spearman IC per symbol
   and pooled, plus hit rate, turnover, and IC decay.
2. Strict point-in-time evaluation with a no-look-ahead proof (future bar
   perturbation invariance, prefix truncation equivalence, stepwise parity, and
   availability_lag_days / available_time enforcement).
3. Redundancy correlation against every ``active`` template: correlation > 0.9
   marks ``duplicate_of`` that active template.
4. Results stored as a completed research run in ``ResearchOrchestratorStore`` and
   linked from each template's ``evaluation_ref`` in ``RegistryService`` (both
   direct service API and FastAPI endpoints).
"""
from __future__ import annotations

import copy
import json
import math
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from services.registry.alpha_template import (
    ALPHA_TEMPLATE_METADATA_KEY,
    AlphaTemplateValidationError,
    alpha_template_registry_id,
    ensure_builtin_alpha_templates,
    load_library_templates,
)
from services.registry.split_api import RegistryService
from services.registry.storage import get_store, reset_store
from services.research.alpha_templates import (
    DEFAULT_TAIWAN_SYMBOLS,
    EVALUATION_HORIZONS,
    HORIZON_KEYS,
    TaiwanEvaluationDataError,
    build_taiwan_point_in_time_universe,
    evaluate_alpha_template_library,
    evaluate_single_alpha_template,
    evaluate_template_point_in_time_symbol,
    load_taiwan_evaluation_universe,
    run_alpha_template_evaluation,
)
from services.research.store import ResearchOrchestratorStore


@pytest.fixture(autouse=True)
def _registry_memory_backend(monkeypatch):
    """Explicit opt-in to the in-memory registry store (tests only)."""
    monkeypatch.setenv("REGISTRY_STORE_BACKEND", "memory")


@pytest.fixture(scope="module")
def taiwan_universe():
    return build_taiwan_point_in_time_universe(
        symbols=DEFAULT_TAIWAN_SYMBOLS,
        bar_count=160,
    )


def _write_governed_dir(directory: Path, universe) -> Path:
    """Write bar files shaped like a governed normalized snapshot (loader-path test data)."""
    directory.mkdir(parents=True, exist_ok=True)
    for sym, entry in universe.items():
        (directory / f"{sym}.json").write_text(
            json.dumps({"bars": entry["bars"]}), encoding="utf-8"
        )
    return directory


@pytest.fixture(scope="module")
def full_library_evaluation(taiwan_universe):
    return evaluate_alpha_template_library(universe=taiwan_universe)


def test_every_alpha_template_reports_1d_5d_20d_ic_per_symbol_and_pooled_plus_hit_rate_turnover_decay(
    full_library_evaluation,
):
    """AC 1: Each template evaluation reports IC for 1/5/20d per symbol and pooled + hit rate + turnover + decay."""
    assert full_library_evaluation["symbols"] == sorted(DEFAULT_TAIWAN_SYMBOLS)
    assert full_library_evaluation["horizons"] == list(EVALUATION_HORIZONS)
    # 158 Qlib Alpha158 + 13 Alpha101 time-series = 171 evaluated; 11 Alpha101 cross-sectional skipped
    assert full_library_evaluation["evaluated_count"] == 171
    assert full_library_evaluation["skipped_cross_sectional_count"] == 11

    evaluations = full_library_evaluation["evaluations"]
    assert len(evaluations) == 171

    for tid, ev in evaluations.items():
        assert ev["template_id"] == tid
        assert ev["scope"] == "time_series"
        assert ev["status"] == "evaluated"

        # Pooled IC for 1d, 5d, 20d
        pooled_ic = ev["pooled_ic"]
        assert set(pooled_ic.keys()) == set(HORIZON_KEYS)
        for h_key in HORIZON_KEYS:
            val = pooled_ic[h_key]
            assert isinstance(val, float) and math.isfinite(val)
            assert -1.0 <= val <= 1.0
        assert ev["ic_1d"] == pooled_ic["1d"]
        assert ev["ic_5d"] == pooled_ic["5d"]
        assert ev["ic_20d"] == pooled_ic["20d"]

        # Per-symbol IC for every Taiwan symbol and 1d, 5d, 20d horizon
        per_symbol_ic = ev["per_symbol_ic"]
        assert set(per_symbol_ic.keys()) == set(DEFAULT_TAIWAN_SYMBOLS)
        for sym in DEFAULT_TAIWAN_SYMBOLS:
            sym_ic = per_symbol_ic[sym]
            assert set(sym_ic.keys()) == set(HORIZON_KEYS)
            for h_key in HORIZON_KEYS:
                s_val = sym_ic[h_key]
                assert isinstance(s_val, float) and math.isfinite(s_val)
                assert -1.0 <= s_val <= 1.0
            assert ev["per_symbol"][sym]["ic"] == sym_ic
            assert 0.0 <= ev["per_symbol"][sym]["hit_rate"] <= 1.0
            assert 0.0 <= ev["per_symbol"][sym]["turnover"] <= 1.0
            assert ev["per_symbol"][sym]["valid_bars"] > 50

        # Hit rate
        assert isinstance(ev["hit_rate"], float) and math.isfinite(ev["hit_rate"])
        assert 0.0 <= ev["hit_rate"] <= 1.0
        assert set(ev["hit_rate_by_horizon"].keys()) == set(HORIZON_KEYS)
        for h_key in HORIZON_KEYS:
            assert 0.0 <= ev["hit_rate_by_horizon"][h_key] <= 1.0

        # Turnover
        assert isinstance(ev["turnover"], float) and math.isfinite(ev["turnover"])
        assert 0.0 <= ev["turnover"] <= 1.0
        assert set(ev["turnover_by_horizon"].keys()) == set(HORIZON_KEYS)
        for h_key in HORIZON_KEYS:
            assert 0.0 <= ev["turnover_by_horizon"][h_key] <= 1.0

        # Decay
        decay = ev["decay"]
        assert ev["ic_decay"] == decay
        for req_key in (
            "1d",
            "5d",
            "20d",
            "ic_change_1d_to_5d",
            "ic_change_1d_to_20d",
            "abs_ic_decay_1d_to_20d",
            "decay_ratio_20d_over_1d",
            "slope_per_day",
        ):
            assert req_key in decay
            assert isinstance(decay[req_key], float) and math.isfinite(decay[req_key])


def test_point_in_time_no_look_ahead_proof(taiwan_universe):
    """AC 2: Evaluation uses only point-in-time inputs and proves no look-ahead."""
    library_by_id = {t["template_id"]: t for t in load_library_templates()}
    sample_ids = [
        "qlib_alpha158:KMID",
        "qlib_alpha158:ROC20",
        "qlib_alpha158:MA60",
        "qlib_alpha158:STD30",
        "qlib_alpha158:CORR20",
        "qlib_alpha158:WVMA20",
        "alpha101:#7",
        "alpha101:#46",
    ]
    sym_2330 = taiwan_universe["2330"]
    cutoff_idx = 110
    cutoff_dt = sym_2330["decision_times"][cutoff_idx]

    # 1. Perturb all future bars (t > cutoff_idx) with extreme 10x price and 50x volume shocks
    shocked_2330 = copy.deepcopy(sym_2330)
    for t in range(cutoff_idx + 1, len(shocked_2330["bars"])):
        shocked_2330["bars"][t]["open"] *= 10.0
        shocked_2330["bars"][t]["high"] *= 12.0
        shocked_2330["bars"][t]["low"] *= 8.0
        shocked_2330["bars"][t]["close"] *= 10.5
        shocked_2330["bars"][t]["vwap"] *= 10.2
        shocked_2330["bars"][t]["volume"] *= 50.0
        for field_name in ("open", "high", "low", "close", "vwap", "volume"):
            shocked_2330["features"][field_name][t]["value"] = float(
                shocked_2330["bars"][t][field_name]
            )

    # 2. Truncated dataset containing only bars up to cutoff_idx (inclusive)
    truncated_2330 = {
        "symbol": "2330",
        "dataset": "TWSE_Normalized",
        "decision_times": sym_2330["decision_times"][: cutoff_idx + 1],
        "bars": sym_2330["bars"][: cutoff_idx + 1],
        "features": {
            k: v[: cutoff_idx + 1] for k, v in sym_2330["features"].items()
        },
    }

    for tid in sample_ids:
        tpl = library_by_id[tid]
        res_base = evaluate_template_point_in_time_symbol(tpl, sym_2330, symbol="2330")
        res_shocked = evaluate_template_point_in_time_symbol(
            tpl, shocked_2330, symbol="2330"
        )
        res_truncated = evaluate_template_point_in_time_symbol(
            tpl, truncated_2330, symbol="2330"
        )
        res_stepwise = evaluate_template_point_in_time_symbol(
            tpl, truncated_2330, symbol="2330", strict_stepwise=True
        )

        for t in range(cutoff_idx + 1):
            v_base = res_base["factor_values"][t]
            v_shock = res_shocked["factor_values"][t]
            v_trunc = res_truncated["factor_values"][t]
            v_step = res_stepwise["factor_values"][t]
            if math.isnan(v_base):
                assert math.isnan(v_shock) and math.isnan(v_trunc) and math.isnan(v_step)
            else:
                assert v_base == pytest.approx(v_shock, rel=1e-12, abs=1e-12), (tid, t)
                assert v_base == pytest.approx(v_trunc, rel=1e-12, abs=1e-12), (tid, t)
                assert v_base == pytest.approx(v_step, rel=1e-12, abs=1e-12), (tid, t)

    # 3. Prove availability_lag_days / delayed available_time prevents look-ahead
    lagged_tpl = copy.deepcopy(library_by_id["qlib_alpha158:ROC5"])
    lagged_tpl["template_id"] = "custom:ROC5_lagged"
    lagged_tpl["origin"] = {"library": "custom", "ref": "ROC5_lagged"}
    # Set availability_lag_days = 5 on close
    lagged_tpl["inputs"][0]["availability_lag_days"] = 5

    res_unlagged_trunc = evaluate_template_point_in_time_symbol(
        library_by_id["qlib_alpha158:ROC5"], truncated_2330, symbol="2330"
    )
    res_lagged_at_cutoff = evaluate_template_point_in_time_symbol(
        lagged_tpl,
        sym_2330,
        symbol="2330",
        decision_times=[cutoff_dt],
        strict_stepwise=True,
    )
    # Because close has a 5-calendar-day availability lag, observations in the last
    # 5 calendar days before cutoff_dt are NOT yet available at cutoff_dt.
    # Find the latest bar index whose event_time + 5 days <= cutoff_dt:
    from datetime import datetime, timedelta

    cutoff_dt_obj = datetime.fromisoformat(cutoff_dt.replace("Z", "+00:00"))
    visible_indices = [
        idx
        for idx, dt_s in enumerate(sym_2330["decision_times"])
        if datetime.fromisoformat(dt_s.replace("Z", "+00:00")) + timedelta(days=5)
        <= cutoff_dt_obj
    ]
    latest_visible_idx = visible_indices[-1]
    assert latest_visible_idx < cutoff_idx
    assert res_lagged_at_cutoff["factor_values"][0] == pytest.approx(
        res_unlagged_trunc["factor_values"][latest_visible_idx], rel=1e-12, abs=1e-12
    )


def test_redundancy_correlation_above_0_9_marks_duplicate_of_active_template(
    taiwan_universe,
):
    """AC 3: Templates correlated above 0.9 with an active template are marked duplicate_of that template."""
    library_by_id = {t["template_id"]: copy.deepcopy(t) for t in load_library_templates()}

    # Promote qlib_alpha158:KMID and qlib_alpha158:ROC5 to status="active"
    active_kmid = copy.deepcopy(library_by_id["qlib_alpha158:KMID"])
    active_kmid["status"] = "active"

    active_roc5 = copy.deepcopy(library_by_id["qlib_alpha158:ROC5"])
    active_roc5["status"] = "active"

    # Candidate 1: alpha101:#101 is (close - open) / ((high - low) + 0.001), which is
    # highly correlated (> 0.9) with qlib_alpha158:KMID2; and a scaled clone of KMID
    # has correlation 1.0 > 0.9 with active_kmid.
    cand_kmid_clone = copy.deepcopy(library_by_id["qlib_alpha158:KMID"])
    cand_kmid_clone["template_id"] = "custom:kmid_scaled_clone"
    cand_kmid_clone["origin"] = {"library": "custom", "ref": "kmid_scaled_clone"}
    cand_kmid_clone["status"] = "draft"
    cand_kmid_clone["expression"] = {
        "op": "mul",
        "args": [cand_kmid_clone["expression"], {"const": 2.5}],
    }

    # Candidate 2: monotonic shift of ROC5 -> correlation 1.0 > 0.9 with active_roc5
    cand_roc5_clone = copy.deepcopy(library_by_id["qlib_alpha158:ROC5"])
    cand_roc5_clone["template_id"] = "custom:roc5_shifted"
    cand_roc5_clone["origin"] = {"library": "custom", "ref": "roc5_shifted"}
    cand_roc5_clone["status"] = "draft"
    cand_roc5_clone["expression"] = {
        "op": "add",
        "args": [cand_roc5_clone["expression"], {"const": 0.05}],
    }

    # Candidate 3: uncorrelated volume factor VSTD20 (correlation <= 0.9 with KMID & ROC5)
    cand_vstd20 = copy.deepcopy(library_by_id["qlib_alpha158:VSTD20"])
    cand_vstd20["status"] = "draft"

    batch = evaluate_alpha_template_library(
        [active_kmid, active_roc5, cand_kmid_clone, cand_roc5_clone, cand_vstd20],
        universe=taiwan_universe,
    )

    evals = batch["evaluations"]
    assert evals["custom:kmid_scaled_clone"]["duplicate_of"] == "qlib_alpha158:KMID"
    assert evals["custom:kmid_scaled_clone"]["max_active_correlation"] > 0.99
    assert (
        evals["custom:kmid_scaled_clone"]["active_correlations"]["qlib_alpha158:KMID"]
        > 0.99
    )

    assert evals["custom:roc5_shifted"]["duplicate_of"] == "qlib_alpha158:ROC5"
    assert evals["custom:roc5_shifted"]["max_active_correlation"] > 0.99

    assert evals["qlib_alpha158:VSTD20"]["duplicate_of"] is None
    assert evals["qlib_alpha158:VSTD20"]["max_active_correlation"] < 0.9

    # Active templates themselves are not marked duplicate_of themselves
    assert evals["qlib_alpha158:KMID"]["duplicate_of"] is None
    assert evals["qlib_alpha158:ROC5"]["duplicate_of"] is None


def test_research_run_stored_and_linked_from_template_evaluation_ref(
    tmp_path: Path, taiwan_universe, monkeypatch
):
    """AC 4: Results are stored as a research run and linked from the template evaluation_ref."""
    reset_store()
    registry_service = RegistryService(get_store())
    ensure_builtin_alpha_templates(registry_service)

    # Mark qlib_alpha158:KMID2 as active in the registry before running evaluation
    kmid2_reg_id = alpha_template_registry_id("qlib_alpha158:KMID2")
    kmid2_entry = registry_service.store.get(kmid2_reg_id)
    assert kmid2_entry is not None
    kmid2_meta = copy.deepcopy(dict(kmid2_entry.metadata))
    kmid2_meta[ALPHA_TEMPLATE_METADATA_KEY]["status"] = "active"
    registry_service.update_metadata(
        kmid2_reg_id,
        expected_metadata=kmid2_entry.metadata,
        new_metadata=kmid2_meta,
    )

    data_dir = _write_governed_dir(tmp_path / "twse", taiwan_universe)
    monkeypatch.setenv("PANTHEON_TAIWAN_EVAL_DATA_DIR", str(data_dir))
    research_store = ResearchOrchestratorStore(tmp_path / "research-store")
    subset_ids = [
        "qlib_alpha158:KMID",
        "qlib_alpha158:KMID2",
        "alpha101:#101",  # (close - open) / ((high - low) + 0.001), correlated > 0.99 with KMID2
        "qlib_alpha158:ROC10",
    ]
    result = run_alpha_template_evaluation(
        research_store=research_store,
        registry_service=registry_service,
        template_ids=subset_ids,
        run_id="rrun-alpha-eval-20261110",
        task_id="rtask-alpha-eval-20261110",
    )

    assert result["run_id"] == "rrun-alpha-eval-20261110"
    assert result["status"] == "completed"
    assert result["evaluated_count"] == 4
    # alpha101:#101 is nearly identical to active qlib_alpha158:KMID2 (correlation > 0.99)
    assert result["duplicates_detected"].get("alpha101:#101") == "qlib_alpha158:KMID2"

    # Verify ResearchOrchestratorStore persisted the run, task, artifact, and event
    stored_run = research_store.get_run("rrun-alpha-eval-20261110")
    assert stored_run is not None
    assert stored_run["status"] == "completed"
    assert stored_run["run_type"] == "alpha_template_evaluation"
    prov = stored_run["data_provenance"]
    assert prov["governed"] is True
    assert stored_run["snapshot_id"] == prov["snapshot_id"] == result["snapshot_id"]
    assert set(prov["symbols"]) == set(DEFAULT_TAIWAN_SYMBOLS)
    assert all(len(v["sha256"]) == 64 for v in prov["symbols"].values())
    assert research_store.get_task("rtask-alpha-eval-20261110")["snapshot_id"] == prov["snapshot_id"]
    assert set(stored_run["evaluations"].keys()) == set(subset_ids)

    stored_task = research_store.get_task("rtask-alpha-eval-20261110")
    assert stored_task is not None
    assert stored_task["status"] == "completed"

    stored_artifact = research_store.get_artifact(result["artifact_id"])
    assert stored_artifact is not None
    assert stored_artifact["run_id"] == "rrun-alpha-eval-20261110"

    # Verify each evaluated template in RegistryService has evaluation_ref linked to the research run
    for tid in subset_ids:
        reg_id = alpha_template_registry_id(tid)
        view = registry_service.get(reg_id)
        tmpl_meta = view.entry.metadata[ALPHA_TEMPLATE_METADATA_KEY]
        assert tmpl_meta["evaluation_ref"] == "rrun-alpha-eval-20261110"
        if tid == "qlib_alpha158:KMID2":
            assert tmpl_meta["status"] == "active"
            assert tmpl_meta["duplicate_of"] is None
        elif tid == "alpha101:#101":
            assert tmpl_meta["status"] == "evaluated"
            assert tmpl_meta["duplicate_of"] == "qlib_alpha158:KMID2"
        else:
            assert tmpl_meta["status"] == "evaluated"

    reset_store()


def test_research_orchestrator_http_endpoints_for_alpha_template_evaluation(
    taiwan_universe, tmp_path, monkeypatch
):
    """Verify HTTP routes on services/research/main.py evaluate templates and link evaluation_ref."""
    from services.research.main import app

    reset_store()
    monkeypatch.setenv(
        "PANTHEON_TAIWAN_EVAL_DATA_DIR",
        str(_write_governed_dir(tmp_path / "twse-http", taiwan_universe)),
    )
    with TestClient(app) as client:
        resp = client.post(
            "/api/research-orchestrator/alpha-templates/evaluate",
            json={
                "template_ids": ["qlib_alpha158:KMID", "qlib_alpha158:ROC5", "alpha101:#12"],
                "run_id": "rrun-http-alpha-eval-01",
            },
        )
        assert resp.status_code == 201, resp.text
        payload = resp.json()
        assert payload["run_id"] == "rrun-http-alpha-eval-01"
        assert payload["evaluated_count"] == 3

        detail = client.get(
            "/api/research-orchestrator/alpha-templates/evaluations/qlib_alpha158:KMID"
        )
        assert detail.status_code == 200, detail.text
        detail_json = detail.json()
        assert detail_json["evaluation_ref"] == "rrun-http-alpha-eval-01"
        assert detail_json["status"] == "evaluated"
        assert detail_json["research_run"]["run_id"] == "rrun-http-alpha-eval-01"
        assert set(detail_json["evaluation"]["pooled_ic"].keys()) == {"1d", "5d", "20d"}

        listed = client.get(
            "/api/research-orchestrator/alpha-templates/evaluations",
            params={"status": "evaluated"},
        )
        assert listed.status_code == 200
        assert listed.json()["count"] == 3

    reset_store()


def test_cross_sectional_template_refused_in_single_evaluator(taiwan_universe):
    cs_tpl = next(t for t in load_library_templates() if t["scope"] == "cross_sectional")
    with pytest.raises(AlphaTemplateValidationError, match="refuses cross-sectional"):
        evaluate_single_alpha_template(cs_tpl, universe=taiwan_universe)


# ---- fail-closed governed-data regressions --------------------------------


def _fresh_run_env(tmp_path):
    reset_store()
    registry_service = RegistryService(get_store())
    ensure_builtin_alpha_templates(registry_service)
    return registry_service, ResearchOrchestratorStore(tmp_path / "research-store")


def _assert_nothing_published(registry_service, research_store):
    assert research_store.list_runs() == []
    for view in registry_service.list_all_entries():
        meta = (view.entry.metadata or {}).get(ALPHA_TEMPLATE_METADATA_KEY)
        if meta:
            assert not meta.get("evaluation_ref")


@pytest.mark.parametrize("mode", ["unset", "missing_dir", "empty_dir", "partial", "bad_json", "too_few_bars"])
def test_missing_or_unusable_governed_data_fails_closed(
    tmp_path, monkeypatch, taiwan_universe, mode
):
    registry_service, research_store = _fresh_run_env(tmp_path)
    data_dir = tmp_path / "twse"
    if mode == "unset":
        monkeypatch.delenv("PANTHEON_TAIWAN_EVAL_DATA_DIR", raising=False)
    else:
        if mode == "empty_dir":
            data_dir.mkdir()
        elif mode == "partial":
            _write_governed_dir(
                data_dir, {k: v for k, v in taiwan_universe.items() if k != "2330"}
            )
        elif mode == "bad_json":
            _write_governed_dir(data_dir, taiwan_universe)
            (data_dir / "2330.json").write_text("{not json", encoding="utf-8")
        elif mode == "too_few_bars":
            _write_governed_dir(data_dir, taiwan_universe)
            (data_dir / "2330.json").write_text(
                json.dumps({"bars": taiwan_universe["2330"]["bars"][:10]}), encoding="utf-8"
            )
        monkeypatch.setenv("PANTHEON_TAIWAN_EVAL_DATA_DIR", str(data_dir))

    with pytest.raises(TaiwanEvaluationDataError):
        run_alpha_template_evaluation(
            research_store=research_store,
            registry_service=registry_service,
            template_ids=["qlib_alpha158:KMID"],
        )
    _assert_nothing_published(registry_service, research_store)
    reset_store()


def test_loader_never_falls_back_to_synthetic(tmp_path, monkeypatch):
    monkeypatch.setenv("PANTHEON_TAIWAN_EVAL_DATA_DIR", str(tmp_path / "does-not-exist"))
    with pytest.raises(TaiwanEvaluationDataError):
        load_taiwan_evaluation_universe()


def test_run_refuses_synthetic_fixture_universe(tmp_path, taiwan_universe):
    registry_service, research_store = _fresh_run_env(tmp_path)
    with pytest.raises(TaiwanEvaluationDataError, match="synthetic"):
        run_alpha_template_evaluation(
            research_store=research_store,
            registry_service=registry_service,
            template_ids=["qlib_alpha158:KMID"],
            universe=taiwan_universe,
        )
    _assert_nothing_published(registry_service, research_store)
    reset_store()


def test_run_refuses_synthetic_file_and_unprovenanced_caller_data(tmp_path, monkeypatch, taiwan_universe):
    registry_service, research_store = _fresh_run_env(tmp_path)
    data_dir = _write_governed_dir(tmp_path / "twse", taiwan_universe)
    (data_dir / "2330.json").write_text(
        json.dumps({"source_kind": "synthetic_fixture", "bars": taiwan_universe["2330"]["bars"]}),
        encoding="utf-8",
    )
    monkeypatch.setenv("PANTHEON_TAIWAN_EVAL_DATA_DIR", str(data_dir))
    with pytest.raises(TaiwanEvaluationDataError, match="synthetic"):
        run_alpha_template_evaluation(
            research_store=research_store, registry_service=registry_service,
            template_ids=["qlib_alpha158:KMID"],
        )
    caller = {s: e["bars"] for s, e in taiwan_universe.items()}
    with pytest.raises(TaiwanEvaluationDataError, match="provenance"):
        run_alpha_template_evaluation(
            research_store=research_store, registry_service=registry_service,
            template_ids=["qlib_alpha158:KMID"], universe=caller,
        )
    _assert_nothing_published(registry_service, research_store)
    reset_store()


def test_http_endpoint_fails_closed_without_governed_data(monkeypatch):
    from services.research.main import app

    reset_store()
    monkeypatch.delenv("PANTHEON_TAIWAN_EVAL_DATA_DIR", raising=False)
    with TestClient(app) as client:
        resp = client.post(
            "/api/research-orchestrator/alpha-templates/evaluate",
            json={"template_ids": ["qlib_alpha158:KMID"], "run_id": "rrun-http-failclosed"},
        )
        assert resp.status_code == 422, resp.text
        listed = client.get("/api/research-orchestrator/alpha-templates/evaluations", params={"status": "evaluated"})
        assert listed.json()["count"] == 0
    reset_store()


def _forged_governed_universe(taiwan_universe, provenance):
    forged = copy.deepcopy(taiwan_universe)
    for entry in forged.values():
        entry["source_kind"] = "governed_normalized_file"
        entry["provenance"] = dict(provenance)
    return forged


@pytest.mark.parametrize(
    "provenance",
    [{}, {"source_kind": "governed_normalized_file"},
     {"source_kind": "governed_normalized_file", "path": "/nonexistent/2330.json", "sha256": "0" * 64}],
)
def test_run_rejects_forged_governed_file_label(tmp_path, taiwan_universe, provenance):
    registry_service, research_store = _fresh_run_env(tmp_path)
    forged = _forged_governed_universe(taiwan_universe, provenance)
    with pytest.raises(TaiwanEvaluationDataError):
        run_alpha_template_evaluation(
            research_store=None, registry_service=registry_service,
            template_ids=["qlib_alpha158:KMID"], universe=forged,
        )
    with pytest.raises(TaiwanEvaluationDataError):
        run_alpha_template_evaluation(
            research_store=research_store, registry_service=registry_service,
            template_ids=["qlib_alpha158:KMID"], universe=forged,
        )
    _assert_nothing_published(registry_service, research_store)
    reset_store()


def test_run_rejects_governed_label_with_wrong_sha(tmp_path, taiwan_universe):
    registry_service, research_store = _fresh_run_env(tmp_path)
    data_dir = _write_governed_dir(tmp_path / "twse", taiwan_universe)
    universe = load_taiwan_evaluation_universe(normalized_data_dir=data_dir)
    for entry in universe.values():
        entry["provenance"]["sha256"] = "f" * 64
    with pytest.raises(TaiwanEvaluationDataError, match="sha256"):
        run_alpha_template_evaluation(
            research_store=research_store, registry_service=registry_service,
            template_ids=["qlib_alpha158:KMID"], universe=universe,
        )
    _assert_nothing_published(registry_service, research_store)
    reset_store()


def test_http_rejects_forged_governed_market_data(monkeypatch, taiwan_universe):
    from services.research.main import app

    reset_store()
    monkeypatch.delenv("PANTHEON_TAIWAN_EVAL_DATA_DIR", raising=False)
    forged = {
        s: {"bars": e["bars"], "source_kind": "governed_normalized_file", "provenance": {}}
        for s, e in taiwan_universe.items()
    }
    with TestClient(app) as client:
        resp = client.post(
            "/api/research-orchestrator/alpha-templates/evaluate",
            json={"template_ids": ["qlib_alpha158:KMID"], "run_id": "rrun-http-forged", "market_data": forged},
        )
        assert resp.status_code == 422, resp.text
        listed = client.get("/api/research-orchestrator/alpha-templates/evaluations", params={"status": "evaluated"})
        assert listed.json()["count"] == 0
    reset_store()


# -- ALPHA-TEMPLATE-READ-FAST-20261126: built-in library ensured once, off the request path --------------------


def _wait_builtin(service, statuses=("ok", "failed"), timeout=30.0):
    import time

    from services.registry.alpha_template import builtin_alpha_template_status

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = builtin_alpha_template_status(service)
        if state["status"] in statuses:
            return state
        time.sleep(0.02)
    raise AssertionError(f"builtin ensure did not settle: {builtin_alpha_template_status(service)}")


@pytest.mark.parametrize("prefix", ["/api/research", "/api/research-orchestrator"])
def test_list_is_summary_detail_is_full_and_symbol_growth_is_bounded(monkeypatch, prefix):
    from types import SimpleNamespace
    from urllib.parse import quote

    from acceptance.test_discovery_pipeline_day import hosted_shape_template_rows
    from services.research import main

    def run_shape(symbol_count):
        rows = hosted_shape_template_rows(symbol_count)
        # A future symbol-sized field at any structured boundary stays detail-only.
        for row in rows:
            ev = row["evaluation"]
            if ev:
                symbols = list(ev["per_symbol"])
                ev["symbols"] = symbols
                ev["future_symbol_statistics"] = dict.fromkeys(symbols, 0.5)
                ev["future_scalar_metric"] = 0.789
                ev["evaluation_context"]["symbols"] = symbols
                ev["evaluation_context"]["symbol_selection"]["symbols"] = symbols
                ev["pooled_ic"] = {**ev["pooled_ic"], "future_symbol_statistics": dict.fromkeys(symbols, 0.5)}
                ev["intraday"] = {"horizons": [1, 5, 15, 30], "horizon_unit": "bars",
                                   "pooled_ic": {"1b": 0.2}, "per_symbol_ic": ev["per_symbol_ic"],
                                   "source_snapshot": {"snapshot_id": "minute-snap", "symbols": symbols}}
        entries = {r["registry_id"]: SimpleNamespace(registry_id=r["registry_id"], metadata={
            ALPHA_TEMPLATE_METADATA_KEY: {k: r[k] for k in (
                "template_id", "name", "family", "scope", "status", "evaluation_ref", "duplicate_of")},
            "alpha_template_evaluation": r["evaluation"],
        }) for r in rows}
        store = SimpleNamespace(get=entries.get, list_by_artifact_type=lambda _: list(entries.values()))
        service = SimpleNamespace(store=store, _to_view=lambda e: SimpleNamespace(entry=e))
        monkeypatch.setattr(main, "RegistryService", lambda _: service)
        monkeypatch.setattr(main, "get_registry_store", lambda: store)
        monkeypatch.setattr(main, "schedule_builtin_alpha_templates_ensure", lambda _: {"status": "ok"})
        client = TestClient(main.app)
        response = client.get(prefix + "/alpha-templates/evaluations")
        assert response.status_code == 200
        body = response.json()
        assert body["count"] == 182
        evaluated = [r for r in body["items"] if r["evaluation"]]
        assert len(evaluated) == 171
        first = evaluated[0]
        assert first["evaluation_detail"] == "summary"
        assert first["evaluation_detail_path"].endswith(quote(first["template_id"], safe=""))
        detail = client.get(prefix + "/alpha-templates/evaluations/" + quote(first["template_id"], safe=""))
        assert detail.status_code == 200
        full = next(r["evaluation"] for r in rows if r["template_id"] == first["template_id"])
        assert detail.json()["evaluation"] == full
        assert len(full["per_symbol"]) == symbol_count
        for key, value in full.items():
            if value is None or isinstance(value, (str, int, float, bool)):
                assert first["evaluation"][key] == value
        for key in ("decay", "ic_decay", "hit_rate_by_horizon", "observations_by_horizon"):
            assert first["evaluation"][key] == full[key]
        for row in evaluated:
            ev = row["evaluation"]
            assert not {"per_symbol", "per_symbol_ic", "symbols", "future_symbol_statistics"} & ev.keys()
            assert set(ev["pooled_ic"]) == set(HORIZON_KEYS)
            assert "symbols" not in ev["evaluation_context"]
            assert "symbols" not in ev["evaluation_context"]["symbol_selection"]
            assert "per_symbol_ic" not in ev["intraday"]
            assert ev["intraday"]["source_snapshot"] == {"snapshot_id": "minute-snap"}
            assert ev["evaluation_context"]["governed_snapshot_id"] == "gmd-hosted-shape"
            assert ev["horizons"] == [1, 5, 20]
        # Also preserve list filters and null evaluations for draft templates.
        assert client.get(prefix + "/alpha-templates/evaluations?status=draft").json()["count"] == 11
        return len(response.content)

    small, large = run_shape(5), run_shape(120)
    # Counts change a few scalar digits; symbol maps/lists would add megabytes.
    assert large < small + 4096


def test_list_read_import_does_not_load_numerical_runtime():
    import subprocess
    import sys

    result = subprocess.run([sys.executable, "-c", """
import sys
from services.research.alpha_templates import list_alpha_template_views, summarize_alpha_template_evaluation
assert callable(list_alpha_template_views)
assert summarize_alpha_template_evaluation(None) is None
assert 'services.research.alpha_templates.evaluator' not in sys.modules
assert 'numpy' not in sys.modules and 'pandas' not in sys.modules
"""], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_read_routes_never_reregister_builtin_library_per_request(monkeypatch):
    import services.registry.alpha_template as at
    from services.research.main import app

    reset_store()
    at.reset_builtin_alpha_template_state()
    calls = {"n": 0}
    real = at.ensure_builtin_alpha_templates

    def counting(service):
        calls["n"] += 1
        return real(service)

    monkeypatch.setattr(at, "ensure_builtin_alpha_templates", counting)
    client = TestClient(app)  # no startup hook: the first read schedules the ensure off the request path
    first = client.get("/api/research-orchestrator/alpha-templates/evaluations")
    assert first.status_code == 200
    assert first.json()["builtin_library"]["status"] in {"pending", "running", "ok"}
    state = _wait_builtin(RegistryService(get_store()))
    assert state["status"] == "ok" and state["template_count"] == len(load_library_templates())
    for _ in range(5):
        body = client.get("/api/research/alpha-templates/evaluations").json()
        assert body["count"] == len(load_library_templates())
        assert body["builtin_library"]["status"] == "ok"
        assert body["builtin_library"]["library_digest"] == at.alpha_template_library_digest()
        detail = client.get("/api/research/alpha-templates/evaluations/qlib_alpha158:KMID")
        assert detail.status_code == 200 and detail.json()["builtin_library"]["status"] == "ok"
    assert calls["n"] == 1
    # A new store (e.g. another registry) is ensured again; the same store never is.
    reset_store()
    client.get("/api/research/alpha-templates/evaluations")
    _wait_builtin(RegistryService(get_store()))
    assert calls["n"] == 2
    at.reset_builtin_alpha_template_state()
    reset_store()


def test_builtin_library_failure_is_visible_not_silent(monkeypatch):
    import services.registry.alpha_template as at
    from services.research.main import app

    reset_store()
    at.reset_builtin_alpha_template_state()

    def broken(service):
        raise AlphaTemplateValidationError("built-in AlphaTemplate id collision: atpl-test")

    monkeypatch.setattr(at, "ensure_builtin_alpha_templates", broken)
    client = TestClient(app)
    client.get("/api/research/alpha-templates/evaluations")
    _wait_builtin(RegistryService(get_store()))
    listed = client.get("/api/research/alpha-templates/evaluations").json()
    assert listed["builtin_library"]["status"] == "failed"
    assert "id collision" in listed["builtin_library"]["error"]
    detail = client.get("/api/research/alpha-templates/evaluations/qlib_alpha158:KMID")
    assert detail.status_code == 503
    assert detail.json()["detail"]["builtin_library"]["status"] == "failed"
    # The synchronous evaluate path still raises the failure instead of silently evaluating nothing.
    with pytest.raises(AlphaTemplateValidationError):
        at.ensure_builtin_alpha_templates_once(RegistryService(get_store()))
    at.reset_builtin_alpha_template_state()
    reset_store()


def test_library_digest_change_reensures(monkeypatch):
    import services.registry.alpha_template as at

    reset_store()
    at.reset_builtin_alpha_template_state()
    service = RegistryService(get_store())
    calls = {"n": 0}
    real = at.ensure_builtin_alpha_templates

    def counting(svc):
        calls["n"] += 1
        return real(svc)

    monkeypatch.setattr(at, "ensure_builtin_alpha_templates", counting)
    at.ensure_builtin_alpha_templates_once(service)
    at.ensure_builtin_alpha_templates_once(service)
    assert calls["n"] == 1
    monkeypatch.setattr(at, "alpha_template_library_digest", lambda files=at.ALPHA_TEMPLATE_LIBRARY_FILES: "changed")
    at.ensure_builtin_alpha_templates_once(service)
    assert calls["n"] == 2
    at.reset_builtin_alpha_template_state()
    reset_store()


def test_weekly_template_evaluation_daily_bars_reader_applies_split_adjustment_and_fails_closed(
    tmp_path, monkeypatch
):
    """Acceptance 2 & 3: evaluator._read_daily_bars_rows / load_tw_price_daily_snapshot applies
    shared split adjustment continuously and fails closed when the corporate-action reader fails."""
    pytest.importorskip("pyarrow")
    from services.research.alpha_templates.evaluator import (
        _read_daily_bars_rows,
        load_tw_price_daily_snapshot,
    )
    from services.research.tests.test_governed_market_dataset import store_from_records
    from services.source_ingestion.corporate_action_reader import persist_verified_actions

    fixture = json.loads(
        (Path(__file__).parent / "fixtures" / "price_adjustment" / "recorded_tw_events.json").read_text(encoding="utf-8")
    )
    store_from_records(tmp_path, fixture["bars"], seed_corporate_actions=False)
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")

    with pytest.raises(TaiwanEvaluationDataError, match="corporate_action_reader_unavailable"):
        _read_daily_bars_rows(tmp_path, symbols=["0050.TW"])

    persist_verified_actions(tmp_path, fixture["actions"])
    rows = _read_daily_bars_rows(tmp_path, symbols=["0050.TW", "2330.TW"])
    assert math.isclose(rows[("0050.TW", "2025-06-10")]["close"], 47.16, rel_tol=1e-9)
    assert math.isclose(rows[("0050.TW", "2025-06-18")]["close"], 47.57, rel_tol=1e-9)
    raw_pre_0050 = next(r for r in fixture["bars"] if r["instrument"] == "0050.TW" and r["date"] == "2025-06-10")
    assert math.isclose(rows[("0050.TW", "2025-06-10")]["volume"], raw_pre_0050["volume"] * 4.0, rel_tol=1e-12)
    assert math.isclose(rows[("0050.TW", "2025-06-10")]["value"], raw_pre_0050["close"] * raw_pre_0050["volume"], rel_tol=1e-9)

    uni = load_tw_price_daily_snapshot(tmp_path, symbols=["0050.TW", "2330.TW"], min_bars=5)
    assert "price_adjustment" in uni["0050.TW"]["provenance"]
    assert uni["0050.TW"]["provenance"]["price_adjustment"]["applied_actions"][0]["action_id"] == "TWSE:0050:split:2025-06-18"
    by_day = {dt[:10]: px for dt, px in zip(uni["0050.TW"]["decision_times"], uni["0050.TW"]["closes"])}
    # Consecutive jump across the 0050 1-for-4 split (2025-06-10 -> 2025-06-18) is +0.87%, not -75%.
    assert abs((by_day["2025-06-18"] - by_day["2025-06-10"]) / by_day["2025-06-10"]) < 0.02
