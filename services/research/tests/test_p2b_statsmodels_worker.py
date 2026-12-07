"""P2-B tests for strict governed real-backend mode in services/research/statsmodels/worker.py."""
from __future__ import annotations

import importlib.util
import json
import math
import random
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[3]
WORKER_PATH = REPO_ROOT / "services" / "research" / "statsmodels" / "worker.py"


def _load_worker():
    spec = importlib.util.spec_from_file_location("p2b_statsmodels_worker", WORKER_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sample_governed_dataset(n: int = 80) -> dict:
    rng = random.Random(11)
    x = 50.0
    xs, ys, fac = [], [], []
    for i in range(n):
        x = max(10.0, x + rng.gauss(0.1, 0.5))
        y = 2.0 * x + 5.0 + math.sin(i * 0.2) * 0.2 + rng.gauss(0.0, 0.1)
        xs.append(round(x, 6))
        ys.append(round(y, 6))
        fac.append(round(rng.gauss(0.05, 0.8), 6))
    return {
        "price_series": {"2330.TW": xs, "2317.TW": ys},
        "factor_series": {"MACRO_RET": fac},
        "metadata": {
            "governed": True,
            "source_dataset_ref": "daily_bars:gmd-p2b-worker-test",
            "tenant_id": "tenant-alpha",
        },
    }


def test_strict_governed_mode_refuses_sample_fallback_and_stub_even_under_pytest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = _load_worker()
    monkeypatch.setenv("STATSMODELS_STRICT_GOVERNED_INPUT", "1")
    monkeypatch.delenv("STATSMODELS_DATASET_PATH", raising=False)
    monkeypatch.setenv("PANTHEON_STATSMODELS_BACKEND", "real")
    with pytest.raises(Exception, match="strict_governed_dataset_path_required"):
        worker.main()

    ds_file = tmp_path / "ds.json"
    ds_file.write_text(json.dumps(_sample_governed_dataset()), encoding="utf-8")
    monkeypatch.setenv("STATSMODELS_DATASET_PATH", str(ds_file))
    monkeypatch.setenv("PANTHEON_STATSMODELS_BACKEND", "stub")
    with pytest.raises(Exception, match="statsmodels_real_backend_required"):
        worker.main()


def test_strict_governed_real_worker_deterministic_digest_and_no_stub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pytest.importorskip("statsmodels.tsa.stattools")
    worker = _load_worker()
    ds_file = tmp_path / "governed.json"
    ds_file.write_text(json.dumps(_sample_governed_dataset()), encoding="utf-8")

    monkeypatch.setenv("STATSMODELS_STRICT_GOVERNED_INPUT", "1")
    monkeypatch.setenv("STATSMODELS_DATASET_PATH", str(ds_file))
    monkeypatch.setenv("PANTHEON_STATSMODELS_BACKEND", "real")
    monkeypatch.setenv("STATSMODELS_ANALYSIS_PATHS", "cointegration,var_vecm")
    monkeypatch.setenv("STATSMODELS_SEED", "42")

    assert worker.main() == 0
    out1 = json.loads(capsys.readouterr().out)
    assert worker.main() == 0
    out2 = json.loads(capsys.readouterr().out)

    for out in (out1, out2):
        assert out["real_backend"] is True
        assert out["stub"] is False
        assert out["backend"] == "statsmodels_real"
        assert out["artifact_state"] == "draft"
        assert out["deployment_stage"] == "none"
        assert out["governance"]["direct_live_influence"] is False
        assert out["result_digest"].startswith("sha256:")
        assert out["input_digest"].startswith("sha256:")
        assert out["code_digest"].startswith("sha256:")
        assert out["env_digest"].startswith("sha256:")
        assert "stub" not in out["results_summary"]["cointegration"]

    assert out1["artifact_id"] != out2["artifact_id"]
    assert out1["input_digest"] == out2["input_digest"]
    assert out1["result_digest"] == out2["result_digest"]
    assert out1["code_digest"] == out2["code_digest"]
    assert out1["env_digest"] == out2["env_digest"]
    assert out1["results_summary"] == out2["results_summary"]
