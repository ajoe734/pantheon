"""R2: persona-supplied authority is never trusted by the research worker gateway (P2-B)."""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient

SERVICE_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = SERVICE_DIR.parents[1]
TOKEN = "rwg-test-service-token"


def _load(extra_env=None, token=TOKEN):
    env = {
        "RESEARCH_WORKER_GATEWAY_DATA_DIR": tempfile.mkdtemp(),
        "RESEARCH_WORKER_GATEWAY_ENABLE_PRODUCTION_ADAPTERS": "false",
        "RESEARCH_ORCHESTRATOR_URL": "http://research-orchestrator-svc:8101",
        "PANTHEON_OFFLINE_GATE_ENABLED": "false",
        "PANTHEON_REPO_ROOT": str(REPO_ROOT),
        "RESEARCH_WORKER_GATEWAY_AUTH_TOKEN": token,
        **(extra_env or {}),
    }
    sys.modules.pop("store", None)
    sys.path.insert(0, str(SERVICE_DIR))
    try:
        with mock.patch.dict("os.environ", env):
            spec = importlib.util.spec_from_file_location("rwg_r2_test_main", SERVICE_DIR / "main.py")
            module = importlib.util.module_from_spec(spec)
            sys.modules["rwg_r2_test_main"] = module
            spec.loader.exec_module(module)
            return module, env
    finally:
        sys.modules.pop("store", None)
        sys.path.remove(str(SERVICE_DIR))


def _args(**over):
    n = 120
    base = {
        "worker": "statsmodels",
        "analysis_paths": ["cointegration"],
        "source_dataset_ref": "daily_bars:gmd-2026-11-24-" + "b" * 40,
        "dataset_manifest_digest": "sha256:" + "a" * 64,
        "snapshot_id": "gmd-2026-11-24-" + "b" * 40,
        "as_of": "2026-11-25T00:00:00Z",
        "price_series": {"A": [100.0 + i for i in range(n)], "B": [50.0 + i * 0.5 for i in range(n)]},
        "factor_series": {"F": [0.01 * (i % 7) for i in range(n)]},
        "purpose": "r2 forged authority probe",
    }
    base.update(over)
    return base


def _ctx(module, tenant="tenant-a"):
    return module.HostInvocationContext(
        tenant_id=tenant, persona_id="p1", run_ref="run-1", governance_decision_id="gov-1"
    )


def test_unset_token_fails_closed_everywhere() -> None:
    module, env = _load(token="")
    with mock.patch.dict("os.environ", env):
        client = TestClient(module.app)
        client._rwg_no_default_auth = True
        assert client.get("/api/research-worker-gateway/jobs").status_code == 503
        assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 503
        assert client.post("/api/research-worker-gateway/jobs", json={"worker": "qlib", "objective": "x"}).status_code == 503


def test_legacy_unauthenticated_post_jobs_stays_refused() -> None:
    module, env = _load()
    with mock.patch.dict("os.environ", env):
        client = TestClient(module.app)
        client._rwg_no_default_auth = True
        r = client.post("/api/research-worker-gateway/jobs", json={"worker": "qlib", "objective": "x"})
        assert r.status_code == 401


def test_tenant_comes_from_token_claim_not_spoofable_header() -> None:
    module, env = _load(extra_env={"RESEARCH_WORKER_GATEWAY_TENANT_TOKENS": json.dumps({"tenant-a": "tok-a", "tenant-b": "tok-b"})})
    with mock.patch.dict("os.environ", env):
        module.store.put_job({"id": "j1", "job_id": "j1", "worker": "statsmodels", "tenant_id": "tenant-a", "status": "completed",
                              "requested_mode": "r", "dispatch_mode": "isolated_sandbox", "production_activation": "disabled",
                              "events": [], "output_refs": [], "updated_at": "2026-12-07T00:00:00Z"})
        client = TestClient(module.app)
        client._rwg_no_default_auth = True
        # tenant-b token spoofing tenant-a header -> refused
        spoof = {"Authorization": "Bearer tok-b", "X-Pantheon-Tenant-Id": "tenant-a"}
        assert client.get("/api/research-worker-gateway/jobs/j1", headers=spoof).status_code == 403
        # tenant-b token with no header cannot read tenant-a job
        assert client.get("/api/research-worker-gateway/jobs/j1", headers={"Authorization": "Bearer tok-b"}).status_code == 403
        # tenant-a token reads it without any header
        assert client.get("/api/research-worker-gateway/jobs/j1", headers={"Authorization": "Bearer tok-a"}).status_code == 200
        # tenant tokens cannot use legacy service-wide dispatch
        assert client.post("/api/research-worker-gateway/jobs", headers={"Authorization": "Bearer tok-a"},
                           json={"worker": "qlib", "objective": "x"}).status_code == 403


@pytest.mark.parametrize("drop", ["snapshot_id", "dataset_manifest_digest", "as_of"])
def test_inline_series_without_owner_identity_is_not_governed(drop) -> None:
    module, env = _load()
    with mock.patch.dict("os.environ", env):
        args = _args()
        args.pop(drop)
        with pytest.raises(module.McpFacadeRefusal) as exc:
            module._verify_governed_inputs(args)
        assert exc.value.reason == "governed_dataset_unverified"


def test_forged_manifest_digest_and_future_as_of_refused() -> None:
    module, env = _load()
    with mock.patch.dict("os.environ", env):
        module._governed_verifier = lambda a: (_ for _ in ()).throw(
            module.McpFacadeRefusal(403, "governed_dataset_mismatch", "owner mismatch")
        )
        with pytest.raises(module.McpFacadeRefusal) as exc:
            module._verify_governed_inputs(_args())
        assert exc.value.reason == "governed_dataset_mismatch"
        module._governed_verifier = lambda a: None
        with pytest.raises(module.McpFacadeRefusal) as exc:
            module._verify_governed_inputs(_args(as_of="2999-01-01T00:00:00Z"))
        assert exc.value.reason == "as_of_in_future"
        with pytest.raises(module.McpFacadeRefusal) as exc:
            module._verify_governed_inputs(_args(as_of="2026-11-01T00:00:00Z"))
        assert exc.value.reason == "as_of_precedes_snapshot"
        with pytest.raises(module.McpFacadeRefusal) as exc:
            module._verify_governed_inputs(_args(source_dataset_ref="daily_bars:gmd-other"))
        assert exc.value.reason == "governed_dataset_mismatch"


def test_default_verifier_fails_closed_when_owner_unavailable() -> None:
    module, env = _load()
    with mock.patch.dict("os.environ", env):
        with mock.patch.dict(sys.modules, {"services.research.governed_market_dataset": None}):
            with pytest.raises(module.McpFacadeRefusal) as exc:
                module._default_governed_verifier(_args())
        assert exc.value.reason == "governed_dataset_unverifiable"


def test_unexpected_worker_exception_releases_the_job_slot() -> None:
    module, env = _load(extra_env={"RESEARCH_WORKER_GATEWAY_STATSMODELS_MCP_ENABLED": "true",
                                   "PANTHEON_STATSMODELS_BACKEND": "real"})
    with mock.patch.dict("os.environ", env):
        module._governed_verifier = lambda a: None
        module._statsmodels_mcp_readiness = lambda: {"statsmodels_invocable": True, "isolation": {}, "reason": "ok", "detail": ""}
        with mock.patch.object(module, "execute_isolated_worker", side_effect=RuntimeError("boom")):
            from mcp_facade import validate_diagnostics_arguments  # noqa: WPS433
            sys.path.insert(0, str(SERVICE_DIR))
            try:
                validated = validate_diagnostics_arguments(_args())
            finally:
                sys.path.remove(str(SERVICE_DIR))
            with pytest.raises(module.McpFacadeRefusal) as exc:
                module.dispatch_isolated_statsmodels_job(validated, _ctx(module))
        assert exc.value.status_code == 500
        assert all(str(j.get("status")) != "running" for j in module.store.list_jobs())


def test_restart_and_timeout_release_stuck_running_jobs() -> None:
    module, env = _load()
    with mock.patch.dict("os.environ", env):
        for i, ts in enumerate(["2020-01-01T00:00:00Z", module.utc_now()]):
            module.store.put_job({"id": f"s{i}", "job_id": f"s{i}", "worker": "statsmodels", "tenant_id": "t",
                                  "status": "running", "dispatch_mode": "isolated_sandbox", "events": [], "updated_at": ts})
        assert module._release_stuck_isolated_jobs(older_than_seconds=120.0, reason="stuck_job_timeout") == 1
        assert module.store.get_job("s0")["status"] == "failed"
        assert module.store.get_job("s1")["status"] == "running"
        assert module._release_stuck_isolated_jobs(older_than_seconds=None, reason="gateway_restarted") == 1
        assert module.store.get_job("s1")["status"] == "failed"


def test_markov_switching_obs_bounds() -> None:
    sys.path.insert(0, str(SERVICE_DIR))
    try:
        from mcp_facade import McpFacadeRefusal, validate_diagnostics_arguments
    finally:
        sys.path.remove(str(SERVICE_DIR))
    ok = _args(analysis_paths=["markov_switching"])
    assert validate_diagnostics_arguments(ok)["analysis_paths"] == ["markov_switching"]
    for n in (60, 400):
        bad = _args(analysis_paths=["markov_switching"],
                    price_series={"A": [1.0 + i for i in range(n)], "B": [2.0 + i for i in range(n)]},
                    factor_series={"F": [0.1] * n})
        with pytest.raises(McpFacadeRefusal):
            validate_diagnostics_arguments(bad)


def test_as_of_is_compared_to_the_snapshot_day_in_utc() -> None:
    module, env = _load()
    with mock.patch.dict("os.environ", env):
        module._governed_verifier = lambda a: None
        # 2026-11-25T01:00+08:00 is 2026-11-24T17:00Z: not after the snapshot day in UTC.
        with pytest.raises(module.McpFacadeRefusal) as exc:
            module._verify_governed_inputs(_args(as_of="2026-11-25T01:00:00+08:00"))
        assert exc.value.reason == "as_of_precedes_snapshot"
        module._verify_governed_inputs(_args(as_of="2026-11-24T20:00:00-05:00"))  # = 2026-11-25T01:00Z


def test_inline_series_binding_refusals_map_to_403_and_owner_failure_fails_closed() -> None:
    module, env = _load()
    import services.research.governed_market_dataset as gmd

    with mock.patch.dict("os.environ", env):
        for code in ("governed_series_mismatch", "governed_series_unbound"):
            with mock.patch.object(gmd, "verify_series_bound_to_owner_bars",
                                   side_effect=gmd.GovernedMarketDatasetError(code, "x")):
                with pytest.raises(module.McpFacadeRefusal) as exc:
                    module._bind_series_to_owner_bars(_args())
            assert exc.value.reason == code and exc.value.status_code == 403
        with mock.patch.object(gmd, "verify_series_bound_to_owner_bars", side_effect=RuntimeError("down")):
            with pytest.raises(module.McpFacadeRefusal) as exc:
                module._bind_series_to_owner_bars(_args())
        assert exc.value.reason == "governed_dataset_unverifiable"
