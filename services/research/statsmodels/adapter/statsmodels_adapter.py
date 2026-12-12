"""
Governed statsmodels adapter for Pantheon Research Plane.

Governance invariants:
- All inputs must pass GovernedStatsmodelsInputAdapter before reaching a backend.
- The stub backend exists for unit tests only. No production entry point can reach it: with no
  explicit backend the workflow uses the real backend when PANTHEON_STATSMODELS_BACKEND=real and
  otherwise fails closed; the stub is accepted only under test (PANTHEON_STATSMODELS_TEST_STUB=1
  or pytest), see resolve_backend.
- The real Markov-switching path reports filtered marginal probabilities only (never smoothed).
- Outputs are always non-executable research artifacts at artifact_state=draft.
"""

from __future__ import annotations

import os
import uuid
import datetime
import math
from dataclasses import dataclass, field
from typing import Any

# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class StatsmodelsWorkflowError(Exception):
    """Raised when governance validation or backend execution fails."""


# ---------------------------------------------------------------------------
# Input schema
# ---------------------------------------------------------------------------


@dataclass
class GovernedDataset:
    """Minimal governed time-series dataset admitted by the input adapter."""

    price_series: dict[str, list[float]]  # ≥2 series required
    factor_series: dict[str, list[float]]  # ≥1 series required
    metadata: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Input adapter
# ---------------------------------------------------------------------------


class GovernedStatsmodelsInputAdapter:
    """Validates incoming datasets against Research Plane governance rules."""

    MIN_PRICE_SERIES = 2
    MIN_FACTOR_SERIES = 1
    MIN_OBSERVATIONS = 10
    REQUIRED_METADATA_GOVERNED = True

    def validate(self, dataset: GovernedDataset) -> GovernedDataset:
        if not isinstance(dataset, GovernedDataset):
            raise StatsmodelsWorkflowError(
                "Input must be a GovernedDataset; raw pandas frames are not a governed interface."
            )

        if len(dataset.price_series) < self.MIN_PRICE_SERIES:
            raise StatsmodelsWorkflowError(
                f"At least {self.MIN_PRICE_SERIES} price series required for cointegration; "
                f"got {len(dataset.price_series)}."
            )

        if len(dataset.factor_series) < self.MIN_FACTOR_SERIES:
            raise StatsmodelsWorkflowError(
                f"At least {self.MIN_FACTOR_SERIES} factor/macro series required; "
                f"got {len(dataset.factor_series)}."
            )

        if dataset.metadata.get("governed") is not self.REQUIRED_METADATA_GOVERNED:
            raise StatsmodelsWorkflowError(
                "Dataset metadata must declare governed historical inputs with metadata.governed=True."
            )

        all_series = {**dataset.price_series, **dataset.factor_series}
        expected_length: int | None = None
        for name, values in all_series.items():
            if not isinstance(values, list):
                raise StatsmodelsWorkflowError(
                    f"Series '{name}' must be a list of numeric observations."
                )

            if len(values) < self.MIN_OBSERVATIONS:
                raise StatsmodelsWorkflowError(
                    f"Series '{name}' has only {len(values)} observations; "
                    f"minimum is {self.MIN_OBSERVATIONS}."
                )

            if expected_length is None:
                expected_length = len(values)
            elif len(values) != expected_length:
                raise StatsmodelsWorkflowError(
                    f"Series '{name}' is misaligned with the governed dataset; "
                    f"expected {expected_length} observations, got {len(values)}."
                )

            for index, value in enumerate(values):
                if not isinstance(value, (int, float)):
                    raise StatsmodelsWorkflowError(
                        f"Series '{name}' must contain numeric observations only; "
                        f"found {type(value).__name__} at position {index}."
                    )
                if not math.isfinite(float(value)):
                    raise StatsmodelsWorkflowError(
                        f"Series '{name}' contains non-finite observations; "
                        f"found {value!r} at position {index}."
                    )

        return dataset


# ---------------------------------------------------------------------------
# Output envelope
# ---------------------------------------------------------------------------


def _build_artifact_bundle(
    *,
    analysis_path: str,
    results: dict[str, Any],
    framework: str = "statsmodels",
) -> dict[str, Any]:
    artifact_id = str(uuid.uuid4())
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )

    return {
        "artifact_id": artifact_id,
        "artifact_family": "regime_report",
        "framework": framework,
        "analysis_path": analysis_path,
        "produced_at": now,
        "results_summary": results,
        "governance": {
            "direct_live_influence": False,
            "lean_consumption": "research_only_not_direct_action",
            "write_boundary": "research_plane_only",
        },
        "registry_entry": {
            "artifact_type": "research_report",
            "artifact_state": "draft",
            "deployment_summary": {
                "current_stage": "none",
            },
        },
    }


# ---------------------------------------------------------------------------
# Stub backend (CI-safe, deterministic)
# ---------------------------------------------------------------------------


class StubStatsmodelsBackend:
    """Deterministic backend for CI and default local runs.

    Returns pre-cooked results with no external data dependency.
    """

    def run_cointegration(self, dataset: GovernedDataset) -> dict[str, Any]:
        series_names = list(dataset.price_series.keys())
        return {
            "test": "engle_granger",
            "pairs_tested": [(series_names[0], series_names[1])],
            "cointegrated": True,
            "p_value": 0.02,
            "stub": True,
        }

    def run_var_vecm(self, dataset: GovernedDataset) -> dict[str, Any]:
        return {
            "model": "VAR",
            "lag_order": 2,
            "n_equations": len(dataset.price_series),
            "aic": -1234.56,
            "stub": True,
        }

    def run_markov_switching(self, dataset: GovernedDataset) -> dict[str, Any]:
        n = len(next(iter(dataset.factor_series.values())))
        return {
            "model": "MarkovRegression",
            "n_regimes": 2,
            "regime_labels": [0 if i % 2 == 0 else 1 for i in range(n)],
            "filtered_marginal_probabilities": [[0.9, 0.1] if i % 2 == 0 else [0.1, 0.9] for i in range(n)],
            "stub": True,
        }


# ---------------------------------------------------------------------------
# Real backend (requires PANTHEON_STATSMODELS_BACKEND=real)
# ---------------------------------------------------------------------------


def _load_real_statsmodels() -> None:
    """Make ``import statsmodels`` mean the library, not ``services/research/statsmodels``.

    Where the regime package is not importable (the isolated statsmodels image) the plain import
    is used unchanged.
    """
    try:
        from services.research.regime import real_statsmodels
    except ImportError:
        return
    real_statsmodels()


class StatsmodelsBackend:
    """Real backend wrapping statsmodels for governed research use."""

    def run_cointegration(self, dataset: GovernedDataset) -> dict[str, Any]:
        import numpy as np

        _load_real_statsmodels()
        from statsmodels.tsa.stattools import coint

        series = list(dataset.price_series.values())
        names = list(dataset.price_series.keys())
        y0 = np.array(series[0])
        y1 = np.array(series[1])
        t_stat, p_value, crit_values = coint(y0, y1)
        return {
            "test": "engle_granger",
            "pairs_tested": [(names[0], names[1])],
            "cointegrated": bool(p_value < 0.05),
            "p_value": float(p_value),
            "t_stat": float(t_stat),
            "crit_values": {k: float(v) for k, v in zip(["1%", "5%", "10%"], crit_values)},
        }

    def run_var_vecm(self, dataset: GovernedDataset) -> dict[str, Any]:
        import numpy as np
        import pandas as pd

        _load_real_statsmodels()
        from statsmodels.tsa.api import VAR

        data = pd.DataFrame(dataset.price_series)
        model = VAR(data)
        results = model.fit(maxlags=4, ic="aic")
        return {
            "model": "VAR",
            "lag_order": int(results.k_ar),
            "n_equations": int(results.neqs),
            "aic": float(results.aic),
        }

    def run_markov_switching(self, dataset: GovernedDataset) -> dict[str, Any]:
        """Two-state switching-variance model reported from filtered probabilities only.

        Per session: state, probability vector, transition matrix, expected durations and
        sessions in the current state. Smoothed probabilities use later observations and are
        never read, so they cannot label a decision date.
        """
        import pandas as pd

        from services.research.regime.models import RegimeModelError, fit_volatility

        series_name = next(iter(dataset.factor_series))
        values = list(dataset.factor_series[series_name])
        dates = dataset.metadata.get("session_dates")
        have_dates = bool(dates) and len(dates) == len(values)
        # Without caller-attested session dates the index is only a positional placeholder; it is
        # never reported (labels below become obs_<n>), so no invented calendar date leaks out.
        index = pd.Index(pd.to_datetime(dates)) if have_dates else pd.date_range(
            "2000-01-03", periods=len(values), freq="B")
        frame = pd.DataFrame({"return_pct": [float(v) for v in values]}, index=index)
        try:
            model = fit_volatility(frame, horizon="short")
            sessions = model.infer(frame)
        except RegimeModelError as exc:
            raise StatsmodelsWorkflowError(f"markov_switching_unavailable:{exc}") from exc
        labels = list(model.labels)
        return {
            "model": "MarkovRegression",
            "n_regimes": 2,
            "inference": "filtered_only",
            "state_labels": labels,
            "regime_labels": [labels.index(s.state) for s in sessions],
            "filtered_marginal_probabilities": [[s.probabilities[label] for label in labels] for s in sessions],
            "transition_matrix": model.transition_matrix,
            "expected_durations": model.expected_durations(),
            "sessions": [
                ({**s.to_dict()} if have_dates else {**s.to_dict(), "session": f"obs_{i}", "last_switch_session": None})
                for i, s in enumerate(sessions)
            ],
        }


def _stub_allowed() -> bool:
    """The stub is test-only: an explicit switch, or running under pytest. Production sets neither."""
    return os.environ.get("PANTHEON_STATSMODELS_TEST_STUB") == "1" or bool(os.environ.get("PYTEST_CURRENT_TEST"))


def resolve_backend(
    backend: "StubStatsmodelsBackend | StatsmodelsBackend | None",
) -> "StubStatsmodelsBackend | StatsmodelsBackend":
    """Pick the backend for a workflow call; the stub is never a production default.

    No backend given: the real one when ``PANTHEON_STATSMODELS_BACKEND=real``; under a test
    (``PANTHEON_STATSMODELS_TEST_STUB=1`` or pytest) the stub; otherwise fail closed, because
    there is no governed data without a real backend. An explicit stub is accepted only under
    the same test conditions, so no production entry point (container worker, experiment
    dispatch, persona OSS harness) can return its placeholder regimes.
    """
    if backend is None:
        if os.environ.get("PANTHEON_STATSMODELS_BACKEND", "").lower() == "real":
            return StatsmodelsBackend()
        if _stub_allowed():
            return StubStatsmodelsBackend()
        raise StatsmodelsWorkflowError(
            "statsmodels_backend_not_enabled: set PANTHEON_STATSMODELS_BACKEND=real; "
            "no placeholder result is produced")
    if isinstance(backend, StubStatsmodelsBackend) and not _stub_allowed():
        raise StatsmodelsWorkflowError("stub_backend_not_allowed_outside_tests")
    return backend


# ---------------------------------------------------------------------------
# Governed workflow entry point
# ---------------------------------------------------------------------------


def run_statsmodels_workflow(
    dataset: GovernedDataset,
    *,
    analysis_paths: list[str] | None = None,
    backend: StubStatsmodelsBackend | StatsmodelsBackend | None = None,
) -> dict[str, Any]:
    """Governed entry point: input adapter → backend → normalized artifact.

    Fails closed unless a real backend is enabled (PANTHEON_STATSMODELS_BACKEND=real).
    """
    backend = resolve_backend(backend)

    adapter = GovernedStatsmodelsInputAdapter()
    validated = adapter.validate(dataset)

    paths = analysis_paths or ["cointegration", "var_vecm", "markov_switching"]
    results: dict[str, Any] = {}

    if "cointegration" in paths:
        results["cointegration"] = backend.run_cointegration(validated)
    if "var_vecm" in paths:
        results["var_vecm"] = backend.run_var_vecm(validated)
    if "markov_switching" in paths:
        results["markov_switching"] = backend.run_markov_switching(validated)

    analysis_label = "+".join(paths)
    return _build_artifact_bundle(analysis_path=analysis_label, results=results)
