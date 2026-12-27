"""Service-bound tests for Research Worker Gateway OS sandbox & same-owner MCP facade (P2-B).

Covers:
- MCP JSON-RPC 2.0 handshake (initialize, notifications/initialized, ping, tools/list, tools/describe, tools/call)
  over both HTTP POST /mcp and stdio transport.
- Fail-closed defaults when RESEARCH_WORKER_GATEWAY_STATSMODELS_MCP_ENABLED=false,
  PANTHEON_STATSMODELS_BACKEND!=real, or OS sandbox isolation is unavailable.
- Rejection of deferred OSS workers (qlib, vectorbt, quantlib, finrl, rllib, ray_tune, trl, wandb, openclaw),
  stub/fixture/manual identities, forbidden capabilities (shell/secret/order/capital/RuntimeBinding),
  and forged model identity/sandbox-bypass parameters.
- Real OS sandbox controls (Linux unshare -rn network isolation, rlimits, read-only input staging,
  secret-free env, timeout process-group kill, output byte cap, cancel, and verified workspace cleanup).
- Real isolated statsmodels worker execution (cointegration, var_vecm, filtered-only markov_switching),
  independent deterministic rerun within prespecified tolerances, owner GET readback, tenant-scoped
  idempotency & conflict detection, cross-tenant read/list/cancel denial, and read-only acceptance probe.
"""
from __future__ import annotations

import importlib.util
import io
import json
import math
import os
import shutil
import socket
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional
from unittest import mock

import pytest
from fastapi.testclient import TestClient


SERVICE_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = SERVICE_DIR.parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

from mcp_facade import (  # noqa: E402
    MCP_PROTOCOL_VERSION,
    MCP_SERVER_ID,
    QUANT_DIAGNOSTICS_SCHEMA_DIGEST,
    TOOL_QUANT_DIAGNOSTICS,
    TOOL_QUANT_DIAGNOSTICS_ALIAS,
    TOOL_QUANT_DIAGNOSTICS_VERSION,
    HostInvocationContext,
    probe_research_worker_mcp,
    serve_stdio,
)
from sandbox import (  # noqa: E402
    SandboxLimits,
    SandboxUnavailableError,
    compare_reproducible_results,
    execute_isolated_worker,
    probe_sandbox_isolation,
)

try:
    from services.research import governed_market_dataset as _gmd_mod

    _REAL_SNAPSHOT_MANIFEST_DIGEST = _gmd_mod.snapshot_manifest_digest
    _REAL_VERIFY_SERIES_BOUND_TO_OWNER_BARS = _gmd_mod.verify_series_bound_to_owner_bars
except Exception:  # pragma: no cover - optional pyarrow absent
    _gmd_mod = None
    _REAL_SNAPSHOT_MANIFEST_DIGEST = None
    _REAL_VERIFY_SERIES_BOUND_TO_OWNER_BARS = None


def _load_gateway_module(
    *,
    data_dir: Optional[str] = None,
    statsmodels_mcp_enabled: str = "false",
    statsmodels_backend: str = "",
    auth_token: str = "rwg-test-service-token",
    force_isolation_unavailable: str = "false",
    extra_env: Optional[Dict[str, str]] = None,
):
    env = {
        "RESEARCH_WORKER_GATEWAY_DATA_DIR": data_dir or tempfile.mkdtemp(),
        "RESEARCH_WORKER_GATEWAY_MAX_ACTIVE_JOBS": "4",
        "RESEARCH_WORKER_GATEWAY_ENABLE_PRODUCTION_ADAPTERS": "false",
        "RESEARCH_ORCHESTRATOR_URL": "http://research-orchestrator-svc:8101",
        "PANTHEON_OFFLINE_GATE_ENABLED": "false",
        "PANTHEON_REPO_ROOT": str(REPO_ROOT),
        "RESEARCH_WORKER_GATEWAY_STATSMODELS_MCP_ENABLED": statsmodels_mcp_enabled,
        "PANTHEON_STATSMODELS_BACKEND": statsmodels_backend,
        "RESEARCH_WORKER_GATEWAY_AUTH_TOKEN": auth_token,
        "RESEARCH_WORKER_GATEWAY_FORCE_ISOLATION_UNAVAILABLE": force_isolation_unavailable,
    }
    if extra_env:
        env.update(extra_env)

    # Clear dynamic module caches so store binds to data_dir cleanly.
    sys.modules.pop("store", None)
    sys.path.insert(0, str(SERVICE_DIR))
    try:
        with mock.patch.dict("os.environ", env):
            spec = importlib.util.spec_from_file_location("rwg_p2b_test_main", SERVICE_DIR / "main.py")
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            sys.modules["rwg_p2b_test_main"] = module
            spec.loader.exec_module(module)
            return module, env
    finally:
        sys.modules.pop("store", None)
        try:
            sys.path.remove(str(SERVICE_DIR))
        except ValueError:
            pass


def _governed_cointegrated_args(*, n: int = 80, seed: int = 42, idempotency_key: Optional[str] = None) -> Dict[str, Any]:
    """Deterministic governed numeric input suitable for real Engle-Granger + VAR."""
    import random

    rng = random.Random(7)
    x = 100.0
    xs: list[float] = []
    ys: list[float] = []
    rets: list[float] = []
    prev_x = x
    for idx in range(n):
        step = rng.gauss(0.15, 0.8)
        x = max(20.0, x + step)
        noise = math.sin(idx * 0.3) * 0.25 + rng.gauss(0.0, 0.15)
        y = 1.8 * x + 12.0 + noise
        xs.append(round(x, 6))
        ys.append(round(y, 6))
        rets.append(round((x - prev_x) / max(prev_x, 1.0) * 100.0, 6))
        prev_x = x

    payload: Dict[str, Any] = {
        "worker": "statsmodels",
        "analysis_paths": ["cointegration", "var_vecm"],
        "source_dataset_ref": "daily_bars:gmd-20261124-twse-pair-v1",
        "dataset_manifest_digest": "sha256:" + "a" * 64,
        "snapshot_id": "gmd-20261124-twse-pair-v1",
        "as_of": "2026-11-24T12:00:00Z",
        "price_series": {"2330.TW": xs, "2317.TW": ys},
        "factor_series": {"TAIEX_RET": rets},
        "seed": seed,
        "purpose": "Evaluate TWSE large-cap pair cointegration and VAR lag structure.",
    }
    if idempotency_key is not None:
        payload["idempotency_key"] = idempotency_key
    return payload


def _host_headers(
    *,
    tenant_id: str = "tenant-alpha",
    persona_id: str = "persona-alpha",
    run_ref: str = "run-p2b-001",
    session_key: str = "agent:persona-alpha:openai-user:u1",
    decision_id: str = "gov-dec-p2b-001",
    trace_id: str = "trace-p2b-001",
    auth_token: str = "",
) -> Dict[str, str]:
    hdrs = {
        "X-Pantheon-Tenant-Id": tenant_id,
        "X-Pantheon-Persona-Id": persona_id,
        "X-Pantheon-Run-Ref": run_ref,
        "X-Pantheon-Session-Key": session_key,
        "X-Pantheon-Governance-Decision-Id": decision_id,
        "X-Pantheon-Trace-Id": trace_id,
    }
    if auth_token:
        hdrs["Authorization"] = f"Bearer {auth_token}"
    return hdrs


# ---------------------------------------------------------------------------
# 1. Contract & Fail-Closed MCP Protocol Tests (CI-safe, zero optional deps)
# ---------------------------------------------------------------------------


def test_mcp_facade_fail_closed_defaults_and_rejects_deferred_stub_forbidden() -> None:
    module, env = _load_gateway_module(statsmodels_mcp_enabled="false", statsmodels_backend="")
    with mock.patch.dict("os.environ", env):
        client = TestClient(module.app)

        caps = client.get("/api/research-worker-gateway/capabilities").json()
        assert caps["production_activation"] == "disabled"
        assert caps["mcp_facade"]["server_id"] == MCP_SERVER_ID
        assert caps["mcp_facade"]["statsmodels_invocable"] is False
        assert caps["mcp_facade"]["invocable_tools"] == []
        assert caps["mcp_facade"]["stub_workers_exposed"] is False

        # Handshake + ping + tools/list
        init_r = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": MCP_PROTOCOL_VERSION}},
        )
        assert init_r.status_code == 200
        init_body = init_r.json()["result"]
        assert init_body["protocolVersion"] == MCP_PROTOCOL_VERSION
        assert init_body["serverInfo"]["name"] == MCP_SERVER_ID
        assert init_body["_meta"]["production_activation"] == "disabled"
        assert init_body["_meta"]["stub_workers_exposed"] is False

        ping_r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}})
        assert ping_r.status_code == 200
        assert ping_r.json()["result"] == {}

        list_r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}})
        assert list_r.status_code == 200
        assert list_r.json()["result"]["tools"] == []

        # Calling quant_research_run_diagnostics while disabled fails closed.
        call_disabled = client.post(
            "/mcp",
            headers=_host_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": TOOL_QUANT_DIAGNOSTICS, "arguments": _governed_cointegrated_args()},
            },
        ).json()["result"]
        assert call_disabled["isError"] is True
        assert call_disabled["structuredContent"]["reason"] == "research_worker_connector_disabled"

        # Deferred workers rejected with activation_deferred.
        for deferred_name in (
            "qlib",
            "quant_research.run_alpha",
            "vectorbt",
            "backtest.run",
            "quantlib",
            "pricing.run_analytics",
            "finrl",
            "rllib",
            "ray_tune",
            "trl",
            "wandb",
            "openclaw",
        ):
            res = client.post(
                "/mcp",
                headers=_host_headers(),
                json={
                    "jsonrpc": "2.0",
                    "id": f"def-{deferred_name}",
                    "method": "tools/call",
                    "params": {"name": deferred_name, "arguments": {}},
                },
            ).json()["result"]
            assert res["isError"] is True
            assert res["structuredContent"]["reason"] == "activation_deferred", deferred_name

        # Stub/fixture/manual identities rejected with stub_worker_forbidden.
        for stub_name in ("stub", "handoff_only", "manual", "stub_statsmodels", "fixture", "smoke"):
            res = client.post(
                "/mcp",
                headers=_host_headers(),
                json={
                    "jsonrpc": "2.0",
                    "id": f"stub-{stub_name}",
                    "method": "tools/call",
                    "params": {"name": stub_name, "arguments": {}},
                },
            ).json()["result"]
            assert res["isError"] is True
            assert res["structuredContent"]["reason"] == "stub_worker_forbidden", stub_name

        # Shell / secrets / trading / capital / RuntimeBinding rejected with forbidden_capability.
        for forbidden_name in (
            "shell_exec",
            "read_secret",
            "submit_order",
            "broker_trade",
            "capital_allocate",
            "runtime_binding_mutate",
            "lean_dispatch",
            "registry_write",
        ):
            res = client.post(
                "/mcp",
                headers=_host_headers(),
                json={
                    "jsonrpc": "2.0",
                    "id": f"forb-{forbidden_name}",
                    "method": "tools/call",
                    "params": {"name": forbidden_name, "arguments": {}},
                },
            ).json()["result"]
            assert res["isError"] is True
            assert res["structuredContent"]["reason"] == "forbidden_capability", forbidden_name


def test_mcp_facade_fail_closed_when_isolation_unavailable_or_backend_not_real() -> None:
    # 1) Enabled MCP but PANTHEON_STATSMODELS_BACKEND != real -> activation_deferred
    mod_no_real, env_no_real = _load_gateway_module(
        statsmodels_mcp_enabled="true",
        statsmodels_backend="stub",
    )
    with mock.patch.dict("os.environ", env_no_real):
        client = TestClient(mod_no_real.app)
        assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).json()[
            "result"
        ]["tools"] == []
        res = client.post(
            "/mcp",
            headers=_host_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": TOOL_QUANT_DIAGNOSTICS, "arguments": _governed_cointegrated_args()},
            },
        ).json()["result"]
        assert res["isError"] is True
        assert res["structuredContent"]["reason"] == "activation_deferred"

    # 2) Enabled MCP + real backend, but OS sandbox isolation unavailable -> sandbox_isolation_unavailable (503)
    mod_no_iso, env_no_iso = _load_gateway_module(
        statsmodels_mcp_enabled="true",
        statsmodels_backend="real",
        force_isolation_unavailable="true",
    )
    with mock.patch.dict("os.environ", env_no_iso):
        client = TestClient(mod_no_iso.app)
        caps = client.get("/api/research-worker-gateway/capabilities").json()
        assert caps["sandbox_isolation"]["available"] is False
        assert caps["mcp_facade"]["statsmodels_invocable"] is False
        assert caps["mcp_facade"]["reason"] == "sandbox_isolation_unavailable"
        assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).json()[
            "result"
        ]["tools"] == []

        res = client.post(
            "/mcp",
            headers=_host_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": TOOL_QUANT_DIAGNOSTICS, "arguments": _governed_cointegrated_args()},
            },
        ).json()["result"]
        assert res["isError"] is True
        assert res["structuredContent"]["status_code"] == 503
        assert res["structuredContent"]["reason"] == "sandbox_isolation_unavailable"

        # Direct sandbox call also fails closed.
        with pytest.raises(SandboxUnavailableError) as exc_info:
            execute_isolated_worker(
                entrypoint=REPO_ROOT / "services" / "research" / "statsmodels" / "worker.py",
                repo_root=REPO_ROOT,
                job_id="wjob-no-iso",
                input_payload={"price_series": {}, "factor_series": {}},
            )
        assert exc_info.value.code == "sandbox_isolation_unavailable"


def test_mcp_facade_fails_closed_when_unshare_syscall_is_denied_eperm() -> None:
    import subprocess

    mod, env = _load_gateway_module(
        statsmodels_mcp_enabled="true",
        statsmodels_backend="real",
        force_isolation_unavailable="false",
    )
    denied = subprocess.CompletedProcess(
        args=["/usr/bin/unshare", "--user", "--map-current-user", "--net", "true"],
        returncode=1,
        stdout="",
        stderr="unshare: unshare failed: Operation not permitted\n",
    )
    with (
        mock.patch.dict("os.environ", env),
        mock.patch("sandbox.shutil.which", return_value="/usr/bin/unshare"),
        mock.patch("sandbox.os.path.isfile", return_value=True),
        mock.patch("sandbox.subprocess.run", return_value=denied),
    ):
        probe = probe_sandbox_isolation()
        assert probe.available is False
        assert probe.rlimit_isolation is True
        assert probe.network_isolation == "unavailable"
        assert probe.reason.startswith("unshare_netns_denied:")

        client = TestClient(mod.app)
        caps = client.get("/api/research-worker-gateway/capabilities").json()
        assert caps["sandbox_isolation"]["available"] is False
        assert caps["sandbox_isolation"]["rlimit_isolation"] is True
        assert caps["sandbox_isolation"]["reason"].startswith("unshare_netns_denied:")
        assert caps["mcp_facade"]["statsmodels_mcp_enabled"] is True
        assert caps["mcp_facade"]["statsmodels_real_backend_enabled"] is True
        assert caps["mcp_facade"]["statsmodels_invocable"] is False
        assert caps["mcp_facade"]["invocable_tools"] == []
        assert caps["mcp_facade"]["reason"] == "sandbox_isolation_unavailable"

        listed = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).json()
        assert listed["result"]["tools"] == []

        call_sm = client.post(
            "/mcp",
            headers=_host_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": TOOL_QUANT_DIAGNOSTICS, "arguments": _governed_cointegrated_args()},
            },
        ).json()["result"]
        assert call_sm["isError"] is True
        assert call_sm["structuredContent"]["status_code"] == 503
        assert call_sm["structuredContent"]["reason"] == "sandbox_isolation_unavailable"
        assert mod.store.list_jobs() == []

        call_qlib = client.post(
            "/mcp",
            headers=_host_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "qlib", "arguments": {}},
            },
        ).json()["result"]
        assert call_qlib["isError"] is True
        assert call_qlib["structuredContent"]["reason"] == "activation_deferred"

        call_stub = client.post(
            "/mcp",
            headers=_host_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "stub", "arguments": {}},
            },
        ).json()["result"]
        assert call_stub["isError"] is True
        assert call_stub["structuredContent"]["reason"] == "stub_worker_forbidden"


@pytest.fixture
def sandbox_script_dir(tmp_path: Path):
    """Provide a read-only-for-worker directory for temporary test scripts only.

    When pytest runs as root (uid=0), its private tmp_path is mode 0700 so the dropped
    sandbox child (uid=65534) cannot traverse into it to execute test entrypoints.
    Keep tmp_path and all gateway/private data directories private; stage ONLY the
    temporary Python test scripts into a separate 0755 ephemeral dir and remove it
    in teardown.
    """
    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    if not is_root:
        script_dir = tmp_path / "sandbox_scripts"
        script_dir.mkdir(exist_ok=True)
        yield script_dir
        return

    base_tmp = Path("/tmp") if os.access("/tmp", os.X_OK) else Path(tempfile.gettempdir())
    script_dir = Path(tempfile.mkdtemp(prefix="rwg-test-scripts-", dir=str(base_tmp)))
    try:
        os.chmod(script_dir, 0o755)
        yield script_dir
    finally:
        shutil.rmtree(script_dir, ignore_errors=True)


def _write_worker_script(script_dir: Path, name: str, content: str) -> Path:
    path = script_dir / name
    path.write_text(content, encoding="utf-8")
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        os.chmod(path, 0o644)
    return path


def test_sandbox_root_privilege_drop_enforces_unprivileged_user_and_readonly_group_perms() -> None:
    import sandbox as sandbox_mod

    call_order: list[tuple[str, Any]] = []
    with (
        mock.patch.object(sandbox_mod.os, "geteuid", return_value=0),
        mock.patch.object(sandbox_mod.os, "setgroups", side_effect=lambda g: call_order.append(("setgroups", list(g)))),
        mock.patch.object(sandbox_mod.os, "setgid", side_effect=lambda g: call_order.append(("setgid", g))),
        mock.patch.object(sandbox_mod.os, "setuid", side_effect=lambda u: call_order.append(("setuid", u))),
    ):
        drop_ids = sandbox_mod._drop_to_unprivileged_if_root()
        assert drop_ids == (65534, 65534)
        assert SandboxLimits().to_dict()["input_mount_mode"] == "read_only_0440_dir_0550"
        sandbox_mod._apply_privilege_drop(drop_ids)
        assert call_order == [("setgroups", []), ("setgid", 65534), ("setuid", 65534)]

    call_order.clear()
    with (
        mock.patch.object(sandbox_mod.os, "geteuid", return_value=1000),
        mock.patch.object(sandbox_mod.os, "setgroups", side_effect=lambda g: call_order.append(("setgroups", list(g)))),
        mock.patch.object(sandbox_mod.os, "setgid", side_effect=lambda g: call_order.append(("setgid", g))),
        mock.patch.object(sandbox_mod.os, "setuid", side_effect=lambda u: call_order.append(("setuid", u))),
    ):
        drop_ids = sandbox_mod._drop_to_unprivileged_if_root()
        assert drop_ids is None
        assert SandboxLimits().to_dict()["input_mount_mode"] == "read_only_0400_dir_0500"
        sandbox_mod._apply_privilege_drop(drop_ids)
        assert call_order == []


def test_mcp_facade_rejects_forged_params_missing_host_context_and_auth() -> None:
    module, env = _load_gateway_module(
        statsmodels_mcp_enabled="true",
        statsmodels_backend="real",
        auth_token="rwg-secret-token",
    )
    with mock.patch.dict("os.environ", env):
        client = TestClient(module.app)
        client._rwg_no_default_auth = True

        # Missing bearer token -> 401; wrong token -> 403 on /mcp and all job control/readback routes
        # (even when X-Pantheon-Tenant-Id is spoofed).
        seeded_job_id = "wjob-20261207-auth01"
        module.store.put_job(
            {
                "id": seeded_job_id,
                "job_id": seeded_job_id,
                "worker": "statsmodels",
                "task_id": None,
                "run_id": "run-auth-01",
                "tenant_id": "tenant-alpha",
                "persona_id": "persona-alpha",
                "status": "running",
                "requested_mode": "isolated_research",
                "dispatch_mode": "isolated_sandbox",
                "production_activation": "disabled",
                "events": [],
                "output_refs": [],
                "updated_at": "2026-12-07T00:00:00Z",
            }
        )
        spoofed_tenant = {"X-Pantheon-Tenant-Id": "tenant-alpha"}
        wrong_bearer_with_tenant = {"Authorization": "Bearer wrong", "X-Pantheon-Tenant-Id": "tenant-alpha"}
        valid_bearer_with_tenant = {"Authorization": "Bearer rwg-secret-token", "X-Pantheon-Tenant-Id": "tenant-alpha"}
        valid_bearer_other_tenant = {"Authorization": "Bearer rwg-secret-token", "X-Pantheon-Tenant-Id": "tenant-beta"}

        assert (
            client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}).status_code == 401
        )
        assert (
            client.post(
                "/mcp",
                headers={"Authorization": "Bearer wrong"},
                json={"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}},
            ).status_code
            == 403
        )

        # GET /jobs
        assert client.get("/api/research-worker-gateway/jobs", headers=spoofed_tenant).status_code == 401
        assert client.get("/api/research-worker-gateway/jobs", headers=wrong_bearer_with_tenant).status_code == 403
        r_list_ok = client.get("/api/research-worker-gateway/jobs", headers=valid_bearer_with_tenant)
        assert r_list_ok.status_code == 200
        assert [j["job_id"] for j in r_list_ok.json()] == [seeded_job_id]

        # GET /jobs/{job_id}
        assert client.get(f"/api/research-worker-gateway/jobs/{seeded_job_id}", headers=spoofed_tenant).status_code == 401
        assert (
            client.get(f"/api/research-worker-gateway/jobs/{seeded_job_id}", headers=wrong_bearer_with_tenant).status_code
            == 403
        )
        assert (
            client.get(f"/api/research-worker-gateway/jobs/{seeded_job_id}", headers=valid_bearer_other_tenant).status_code
            == 403
        )
        assert (
            client.get(f"/api/research-worker-gateway/jobs/{seeded_job_id}", headers=valid_bearer_with_tenant).status_code
            == 200
        )

        # GET /jobs/{job_id}/status
        assert (
            client.get(f"/api/research-worker-gateway/jobs/{seeded_job_id}/status", headers=spoofed_tenant).status_code
            == 401
        )
        assert (
            client.get(
                f"/api/research-worker-gateway/jobs/{seeded_job_id}/status", headers=wrong_bearer_with_tenant
            ).status_code
            == 403
        )
        assert (
            client.get(
                f"/api/research-worker-gateway/jobs/{seeded_job_id}/status", headers=valid_bearer_other_tenant
            ).status_code
            == 403
        )
        assert (
            client.get(
                f"/api/research-worker-gateway/jobs/{seeded_job_id}/status", headers=valid_bearer_with_tenant
            ).status_code
            == 200
        )

        # POST /jobs/{job_id}/cancel
        assert (
            client.post(
                f"/api/research-worker-gateway/jobs/{seeded_job_id}/cancel",
                headers=spoofed_tenant,
                json={"reason": "spoofed_cancel"},
            ).status_code
            == 401
        )
        assert (
            client.post(
                f"/api/research-worker-gateway/jobs/{seeded_job_id}/cancel",
                headers=wrong_bearer_with_tenant,
                json={"reason": "wrong_token_cancel"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/api/research-worker-gateway/jobs/{seeded_job_id}/cancel",
                headers=valid_bearer_other_tenant,
                json={"reason": "cross_tenant_cancel"},
            ).status_code
            == 403
        )
        r_cancel_ok = client.post(
            f"/api/research-worker-gateway/jobs/{seeded_job_id}/cancel",
            headers=valid_bearer_with_tenant,
            json={"reason": "authorized_cancel", "actor_id": "operator-auth"},
        )
        assert r_cancel_ok.status_code == 200
        assert r_cancel_ok.json()["status"] == "canceled"
        assert r_cancel_ok.json()["cancel_reason"] == "authorized_cancel"

        # Forged parameters rejected even before worker dispatch.
        for forged_key, forged_val in (
            ("tenant_id", "tenant-other"),
            ("persona_id", "persona-other"),
            ("governance_decision_id", "gov-forged"),
            ("allow_stub", True),
            ("bypass_sandbox", True),
            ("network_access", True),
            ("server_url", "http://169.254.169.254"),
            ("dataset_path", "/etc/passwd"),
        ):
            args = _governed_cointegrated_args()
            args[forged_key] = forged_val
            res = client.post(
                "/mcp",
                headers=_host_headers(auth_token="rwg-secret-token"),
                json={
                    "jsonrpc": "2.0",
                    "id": f"forged-{forged_key}",
                    "method": "tools/call",
                    "params": {"name": TOOL_QUANT_DIAGNOSTICS, "arguments": args},
                },
            ).json()["result"]
            assert res["isError"] is True
            assert res["structuredContent"]["reason"] == "forged_identity_parameter", forged_key

        # Missing host context -> host_context_required (when isolation is available).
        if probe_sandbox_isolation().available:
            res_no_host = client.post(
                "/mcp",
                headers={"Authorization": "Bearer rwg-secret-token"},
                json={
                    "jsonrpc": "2.0",
                    "id": "no-host",
                    "method": "tools/call",
                    "params": {"name": TOOL_QUANT_DIAGNOSTICS, "arguments": _governed_cointegrated_args()},
                },
            ).json()["result"]
            assert res_no_host["isError"] is True
            assert res_no_host["structuredContent"]["reason"] == "host_context_required"


def test_mcp_stdio_transport_handshake_list_and_describe() -> None:
    module, env = _load_gateway_module(statsmodels_mcp_enabled="true", statsmodels_backend="real")
    with mock.patch.dict("os.environ", env):
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": MCP_PROTOCOL_VERSION}},
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/describe", "params": {"name": TOOL_QUANT_DIAGNOSTICS_ALIAS}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/describe", "params": {"name": "qlib"}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/describe", "params": {"name": "stub"}},
        ]
        stdin_buf = io.StringIO("\n".join(json.dumps(r) for r in requests) + "\n")
        stdout_buf = io.StringIO()
        rc = serve_stdio(
            module.mcp_facade,
            host_context=HostInvocationContext(
                tenant_id="tenant-alpha",
                persona_id="persona-alpha",
                run_ref="run-stdio-1",
                governance_decision_id="gov-stdio-1",
            ),
            stdin=stdin_buf,
            stdout=stdout_buf,
        )
        assert rc == 0
        responses = [json.loads(line) for line in stdout_buf.getvalue().splitlines() if line.strip()]
        assert [r["id"] for r in responses] == [1, 2, 3, 4, 5, 6]
        assert responses[0]["result"]["serverInfo"]["name"] == MCP_SERVER_ID
        assert responses[1]["result"] == {}
        desc_sm = responses[3]["result"]
        assert desc_sm["tool"]["name"] == TOOL_QUANT_DIAGNOSTICS
        assert desc_sm["tool"]["_meta"]["schema_digest"] == QUANT_DIAGNOSTICS_SCHEMA_DIGEST
        assert responses[4]["result"]["error"] == "activation_deferred"
        assert responses[5]["result"]["error"] == "stub_worker_forbidden"


# ---------------------------------------------------------------------------
# 2. Real Kernel Sandbox Security Controls (unshare -rn + rlimits + cleanup)
# ---------------------------------------------------------------------------


def test_real_sandbox_denies_outbound_network_readonly_input_secrets_timeout_output_and_cleans_workspace(
    tmp_path: Path,
    sandbox_script_dir: Path,
) -> None:
    probe = probe_sandbox_isolation()
    if not probe.available:
        pytest.skip(f"kernel unshare -rn isolation unavailable in this runner: {probe.reason}")

    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    private_sentinel = tmp_path / "private_sentinel.txt"
    private_sentinel.write_text("private-do-not-read", encoding="utf-8")
    os.chmod(private_sentinel, 0o600)

    # Script 1: verifies outbound network is blocked, input file is read-only, actual modes match
    # limits["input_mount_mode"], private data in tmp_path stays unreadable under root drop, and
    # host secrets are absent.
    probe_script = _write_worker_script(
        sandbox_script_dir,
        "probe_sandbox.py",
        """
import json, os, socket, stat, sys
from pathlib import Path

out = {}
# 1) Outbound public IP & cloud metadata must fail with network unreachable.
for label, target in (("public", ("1.1.1.1", 80)), ("metadata", ("169.254.169.254", 80))):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(1.0)
    try:
        s.connect(target)
        out[label] = "CONNECTED_UNEXPECTEDLY"
    except OSError as exc:
        out[label] = f"blocked:{exc.errno}"
    finally:
        s.close()

# 2) Input file must be read-only and report actual permission bits.
inp = Path(os.environ["TEST_INPUT_PATH"])
out["input_file_mode"] = stat.S_IMODE(inp.stat().st_mode)
out["input_dir_mode"] = stat.S_IMODE(inp.parent.stat().st_mode)
try:
    inp.write_text("tamper", encoding="utf-8")
    out["input_write"] = "WRITABLE_UNEXPECTEDLY"
except PermissionError:
    out["input_write"] = "readonly_ok"

# 3) Private sentinel in pytest tmp_path (checked when outer process drops root -> nobody).
sentinel_path = os.environ.get("TEST_PRIVATE_SENTINEL", "")
if sentinel_path:
    try:
        Path(sentinel_path).read_text(encoding="utf-8")
        out["private_sentinel_read"] = "READ_UNEXPECTEDLY"
    except PermissionError:
        out["private_sentinel_read"] = "denied_eperm"

# 4) Host secrets must not leak into worker env.
out["leaked_secrets"] = [
    k for k in ("DATABASE_URL", "PANTHEON_MEMORY_AUTH_TOKEN", "AWS_SECRET_ACCESS_KEY")
    if k in os.environ
]
out["workspace_dir"] = str(inp.parent.parent)
print(json.dumps(out))
""",
    )

    with mock.patch.dict(
        "os.environ",
        {
            "DATABASE_URL": "postgresql://secret:secret@db/pantheon",
            "PANTHEON_MEMORY_AUTH_TOKEN": "super-secret-mem-token",
            "AWS_SECRET_ACCESS_KEY": "super-secret-aws-key",
        },
    ):
        res = execute_isolated_worker(
            entrypoint=probe_script,
            repo_root=REPO_ROOT,
            job_id="sbx-sec-1",
            input_payload={"governed": True},
            input_env_var="TEST_INPUT_PATH",
            worker_env={"TEST_PRIVATE_SENTINEL": str(private_sentinel)} if is_root else None,
            limits=SandboxLimits(cpu_seconds=10, wall_timeout_seconds=10.0),
        )
    assert res.outcome == "completed", res.stderr
    assert res.workspace_cleaned is True
    body = json.loads(res.stdout)
    assert body["public"].startswith("blocked:"), body
    assert body["metadata"].startswith("blocked:"), body
    assert body["input_write"] == "readonly_ok"
    assert (body["input_file_mode"] & 0o222) == 0, body
    assert (body["input_dir_mode"] & 0o222) == 0, body
    expected_mode = f"read_only_{body['input_file_mode']:04o}_dir_{body['input_dir_mode']:04o}"
    assert res.limits["input_mount_mode"] == expected_mode
    if is_root:
        assert res.limits["input_mount_mode"] == "read_only_0440_dir_0550"
        assert body["private_sentinel_read"] == "denied_eperm"
    else:
        assert res.limits["input_mount_mode"] == "read_only_0400_dir_0500"
    assert body["leaked_secrets"] == []
    assert not Path(body["workspace_dir"]).exists()

    # Script 2: wall-clock timeout kills process group and cleans workspace.
    sleep_script = _write_worker_script(sandbox_script_dir, "sleep_worker.py", "import time; time.sleep(30)\n")
    res_to = execute_isolated_worker(
        entrypoint=sleep_script,
        repo_root=REPO_ROOT,
        job_id="sbx-timeout-1",
        input_payload={"governed": True},
        input_env_var="TEST_INPUT_PATH",
        limits=SandboxLimits(cpu_seconds=10, wall_timeout_seconds=0.8),
    )
    assert res_to.outcome == "timeout"
    assert res_to.error_code == "worker_timeout"
    assert res_to.workspace_cleaned is True

    # Script 3: output cap terminates worker and cleans workspace.
    flood_script = _write_worker_script(
        sandbox_script_dir,
        "flood_worker.py",
        "import sys; sys.stdout.write('X' * 65536); sys.stdout.flush()\n",
    )
    res_out = execute_isolated_worker(
        entrypoint=flood_script,
        repo_root=REPO_ROOT,
        job_id="sbx-output-1",
        input_payload={"governed": True},
        input_env_var="TEST_INPUT_PATH",
        limits=SandboxLimits(cpu_seconds=10, wall_timeout_seconds=10.0, max_output_bytes=4096),
    )
    assert res_out.outcome == "output_limit_exceeded"
    assert res_out.error_code == "output_limit_exceeded"
    assert res_out.workspace_cleaned is True

    # Script 4: cancel_check terminates running worker and cleans workspace.
    cancel_flag = [False]
    timer = threading.Timer(0.25, lambda: cancel_flag.__setitem__(0, True))
    timer.start()
    try:
        res_cancel = execute_isolated_worker(
            entrypoint=sleep_script,
            repo_root=REPO_ROOT,
            job_id="sbx-cancel-1",
            input_payload={"governed": True},
            input_env_var="TEST_INPUT_PATH",
            limits=SandboxLimits(cpu_seconds=10, wall_timeout_seconds=10.0),
            cancel_check=lambda: cancel_flag[0],
        )
    finally:
        timer.cancel()
    assert res_cancel.outcome == "canceled"
    assert res_cancel.error_code == "worker_canceled"
    assert res_cancel.workspace_cleaned is True


# ---------------------------------------------------------------------------
# 3. Real Isolated Statsmodels E2E, Reproducibility, Tenant Isolation & Probe
# ---------------------------------------------------------------------------


def test_real_isolated_statsmodels_mcp_reproducibility_readback_idempotency_and_tenant_isolation(
    tmp_path: Path,
) -> None:
    pytest.importorskip("statsmodels.tsa.stattools")
    probe = probe_sandbox_isolation()
    if not probe.available:
        pytest.skip(f"kernel unshare -rn isolation unavailable in this runner: {probe.reason}")

    data_dir = str(tmp_path / "rwg-data")
    module, env = _load_gateway_module(
        data_dir=data_dir,
        statsmodels_mcp_enabled="true",
        statsmodels_backend="real",
    )
    with mock.patch.dict("os.environ", env):
        client = TestClient(module.app)

        # 1) tools/list exposes ONLY quant_research_run_diagnostics with exact pinned digest.
        listed = client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        ).json()["result"]["tools"]
        assert [t["name"] for t in listed] == [TOOL_QUANT_DIAGNOSTICS]
        meta = listed[0]["_meta"]
        assert meta["server_id"] == MCP_SERVER_ID
        assert meta["tool_version"] == TOOL_QUANT_DIAGNOSTICS_VERSION
        assert meta["schema_digest"] == QUANT_DIAGNOSTICS_SCHEMA_DIGEST
        assert meta["underlying_oss"] == "statsmodels"
        assert meta["production_activation"] == "disabled"
        assert meta["invocable"] is True

        # 2) Run 1 via canonical dot alias (quant_research.run_diagnostics) for Tenant Alpha.
        args_run1 = _governed_cointegrated_args(n=80, seed=42, idempotency_key="idem-p2b-001")
        call1 = client.post(
            "/mcp",
            headers=_host_headers(tenant_id="tenant-alpha", persona_id="persona-alpha", run_ref="run-a1"),
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": TOOL_QUANT_DIAGNOSTICS_ALIAS, "arguments": args_run1},
            },
        ).json()["result"]
        assert call1["isError"] is False, call1
        rec1 = call1["structuredContent"]
        assert rec1["worker"] == "statsmodels"
        assert rec1["real_backend"] is True
        assert rec1["stub"] is False
        assert rec1["workspace_cleaned"] is True
        assert rec1["artifact_state"] == "draft"
        assert rec1["deployment_stage"] == "none"
        assert rec1["governance"]["direct_live_influence"] is False
        assert rec1["result_digest"].startswith("sha256:")
        assert rec1["idempotent_replay"] is False
        assert "cointegration" in rec1["results_summary"]
        assert "var_vecm" in rec1["results_summary"]
        assert "stub" not in rec1["results_summary"]["cointegration"]
        assert rec1["results_summary"]["cointegration"]["cointegrated"] is True
        assert rec1["results_summary"]["cointegration"]["p_value"] < 0.05

        # 3) Idempotent replay for same tenant returns identical job_id without re-execution.
        call1_replay = client.post(
            "/mcp",
            headers=_host_headers(tenant_id="tenant-alpha", persona_id="persona-alpha", run_ref="run-a1"),
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": TOOL_QUANT_DIAGNOSTICS, "arguments": args_run1},
            },
        ).json()["result"]
        assert call1_replay["isError"] is False
        assert call1_replay["structuredContent"]["job_id"] == rec1["job_id"]
        assert call1_replay["structuredContent"]["idempotent_replay"] is True

        # Idempotency conflict when same tenant reuses key with changed seed.
        args_conflict = _governed_cointegrated_args(n=80, seed=99, idempotency_key="idem-p2b-001")
        call_conflict = client.post(
            "/mcp",
            headers=_host_headers(tenant_id="tenant-alpha", persona_id="persona-alpha", run_ref="run-a1"),
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": TOOL_QUANT_DIAGNOSTICS, "arguments": args_conflict},
            },
        ).json()["result"]
        assert call_conflict["isError"] is True
        assert call_conflict["structuredContent"]["status_code"] == 409
        assert call_conflict["structuredContent"]["reason"] == "idempotency_conflict"

        # 4) Independent rerun (Tenant Beta reusing SAME idempotency_key + SAME data/seed)
        # must execute independently (never leaking Tenant Alpha's job) AND reproduce within tolerance!
        call2 = client.post(
            "/mcp",
            headers=_host_headers(tenant_id="tenant-beta", persona_id="persona-beta", run_ref="run-b1"),
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": TOOL_QUANT_DIAGNOSTICS, "arguments": args_run1},
            },
        ).json()["result"]
        assert call2["isError"] is False, call2
        rec2 = call2["structuredContent"]
        assert rec2["job_id"] != rec1["job_id"]
        assert rec2["tenant_id"] == "tenant-beta"
        assert rec2["idempotent_replay"] is False

        cmp = compare_reproducible_results(rec1, rec2, abs_tol=1e-9, rel_tol=1e-7)
        assert cmp["reproducible"] is True, cmp
        assert cmp["exact_result_digest_match"] is True
        assert cmp["max_abs_diff"] == 0.0

        # 5) Owner GET readback succeeds for matching tenant and FAILS CLOSED (403) for cross-tenant or unscoped!
        read_a = client.get(rec1["readback_path"], headers={"X-Pantheon-Tenant-Id": "tenant-alpha"})
        assert read_a.status_code == 200
        assert read_a.json()["result_digest"] == rec1["result_digest"]
        assert read_a.json()["workspace_cleaned"] is True
        assert read_a.json()["real_backend"] is True

        status_a = client.get(f"{rec1['readback_path']}/status", headers={"X-Pantheon-Tenant-Id": "tenant-alpha"})
        assert status_a.status_code == 200
        assert status_a.json()["result_digest"] == rec1["result_digest"]

        # Cross-tenant GET, status, cancel, and unscoped GET must all be refused 403!
        assert client.get(rec1["readback_path"], headers={"X-Pantheon-Tenant-Id": "tenant-beta"}).status_code == 403
        assert client.get(rec1["readback_path"]).status_code == 403
        assert (
            client.get(f"{rec1['readback_path']}/status", headers={"X-Pantheon-Tenant-Id": "tenant-beta"}).status_code
            == 403
        )
        assert (
            client.post(
                f"{rec1['readback_path']}/cancel",
                headers={"X-Pantheon-Tenant-Id": "tenant-beta"},
                json={"reason": "cross_tenant_attempt"},
            ).status_code
            == 403
        )

        # List jobs is strictly tenant-scoped.
        list_a = client.get("/api/research-worker-gateway/jobs", headers={"X-Pantheon-Tenant-Id": "tenant-alpha"}).json()
        assert [j["job_id"] for j in list_a] == [rec1["job_id"]]
        list_b = client.get("/api/research-worker-gateway/jobs", headers={"X-Pantheon-Tenant-Id": "tenant-beta"}).json()
        assert [j["job_id"] for j in list_b] == [rec2["job_id"]]
        # Unscoped list never leaks tenant-scoped isolated jobs.
        list_unscoped = client.get("/api/research-worker-gateway/jobs").json()
        assert list_unscoped == []


def test_executable_readonly_mcp_probe_over_real_uvicorn_http(tmp_path: Path) -> None:
    import uvicorn

    data_dir = str(tmp_path / "rwg-probe")
    module, env = _load_gateway_module(
        data_dir=data_dir,
        statsmodels_mcp_enabled="true",
        statsmodels_backend="real",
    )

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    with mock.patch.dict("os.environ", env):
        config = uvicorn.Config(module.app, host="127.0.0.1", port=port, log_level="warning")
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5.0
            while not server.started and time.monotonic() < deadline:
                time.sleep(0.05)
            assert server.started, "uvicorn failed to start"

            expected_invocable = probe_sandbox_isolation().available
            report = probe_research_worker_mcp(
                f"http://127.0.0.1:{port}",
                auth_token=env["RESEARCH_WORKER_GATEWAY_AUTH_TOKEN"],
                expect_invocable=expected_invocable,
            )
            assert report["passed"] is True, report
            assert report["read_only"] is True
            assert report["server_id"] == MCP_SERVER_ID
            assert report["production_activation"] == "disabled"
            assert report["pinned_schema_digest"] == QUANT_DIAGNOSTICS_SCHEMA_DIGEST
            assert report["deferred_qlib_refusal"]["error"] == "activation_deferred"
            assert report["stub_refusal"]["error"] == "stub_worker_forbidden"
            # Verify probe mutated zero jobs in gateway store.
            assert module.store.list_jobs() == []
        finally:
            server.should_exit = True
            thread.join(timeout=5.0)


def test_store_concurrent_updates_are_thread_safe_and_atomic(tmp_path: Path) -> None:
    """Verify ResearchWorkerGatewayStore serializes concurrent writers atomically without JSON corruption."""
    module, _env = _load_gateway_module(data_dir=str(tmp_path / "rwg-store-concurrency"))
    store = module.store
    errors: list[BaseException] = []

    store.put_job(
        {
            "id": "wjob-shared",
            "job_id": "wjob-shared",
            "worker": "statsmodels",
            "status": "running",
            "counter": 0,
            "events": [],
        }
    )

    def _writer(worker_idx: int) -> None:
        try:
            for step in range(15):
                store.put_job(
                    {
                        "id": f"wjob-t{worker_idx}-{step}",
                        "job_id": f"wjob-t{worker_idx}-{step}",
                        "worker": "statsmodels",
                        "status": "running",
                    }
                )
                store.update_job(
                    "wjob-shared",
                    lambda j: {**j, "counter": int(j.get("counter") or 0) + 1},
                )
                _ = store.list_jobs()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_writer, args=(idx,)) for idx in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)

    assert not errors, errors
    shared = store.get_job("wjob-shared")
    assert shared is not None
    assert shared["counter"] == 60
    assert len(store.list_jobs()) == 61
    # Atomic os.replace must leave zero stray .tmp files.
    assert not list((tmp_path / "rwg-store-concurrency").glob("*.tmp"))


def test_real_uvicorn_http_midflight_cancel_preserves_metadata_and_cleans_workspace(
    tmp_path: Path,
    sandbox_script_dir: Path,
) -> None:
    """Real uvicorn HTTP mid-flight POST /jobs/{job_id}/cancel against both /mcp and /isolated-jobs.

    Proves:
    - /mcp and /isolated-jobs offload blocking worker execution off the asyncio event loop so live
      HTTP GET /jobs and POST /jobs/{job_id}/cancel respond immediately without deadlocking.
    - Unauthenticated / wrong-token / cross-tenant cancel attempts are refused (401/403) while running.
    - Authorized mid-flight cancel kills the isolated worker, cleans the ephemeral workspace on disk
      (workspace_cleaned=true), and preserves cancel_reason and operator job_canceled event in worker_jobs.json.
    """
    import urllib.error
    import urllib.request
    import uvicorn

    probe = probe_sandbox_isolation()
    if not probe.available:
        pytest.skip(f"kernel unshare -rn isolation unavailable in this runner: {probe.reason}")

    # Slow sandboxed worker that emits its ephemeral workspace path then sleeps for 30s.
    slow_worker = _write_worker_script(
        sandbox_script_dir,
        "slow_isolated_worker.py",
        """
import os, sys, time
from pathlib import Path

workspace_dir = str(Path(os.environ["STATSMODELS_DATASET_PATH"]).parent.parent)
sys.stdout.write(f"WORKSPACE_DIR={workspace_dir}\\n")
sys.stdout.flush()
time.sleep(30.0)
""",
    )

    auth_token = "rwg-live-cancel-token"
    data_dir = str(tmp_path / "rwg-live-cancel")
    module, env = _load_gateway_module(
        data_dir=data_dir,
        statsmodels_mcp_enabled="true",
        statsmodels_backend="real",
        auth_token=auth_token,
    )

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    base_url = f"http://127.0.0.1:{port}"

    def _http_json(
        method: str,
        path: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        body: Optional[Dict[str, Any]] = None,
        timeout: float = 10.0,
    ) -> tuple[int, Dict[str, Any] | list[Any]]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req_headers = dict(headers or {})
        if data is not None:
            req_headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(f"{base_url}{path}", data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                parsed_err = json.loads(raw)
            except json.JSONDecodeError:
                parsed_err = {"raw": raw}
            return exc.code, parsed_err

    patched_registry = {**module.WORKER_REGISTRY, "statsmodels": {**module.WORKER_REGISTRY["statsmodels"], "entrypoint": str(slow_worker)}}

    with mock.patch.dict("os.environ", env), mock.patch.dict(module.WORKER_REGISTRY, patched_registry):
        config = uvicorn.Config(module.app, host="127.0.0.1", port=port, log_level="warning")
        server = uvicorn.Server(config)
        server_thread = threading.Thread(target=server.run, daemon=True)
        server_thread.start()
        try:
            deadline = time.monotonic() + 5.0
            while not server.started and time.monotonic() < deadline:
                time.sleep(0.05)
            assert server.started, "uvicorn failed to start"

            auth_tenant_a = {
                "Authorization": f"Bearer {auth_token}",
                "X-Pantheon-Tenant-Id": "tenant-alpha",
            }
            auth_tenant_b = {
                "Authorization": f"Bearer {auth_token}",
                "X-Pantheon-Tenant-Id": "tenant-beta",
            }

            def _wait_running_job(seen_ids: set[str]) -> Dict[str, Any]:
                poll_deadline = time.monotonic() + 5.0
                while time.monotonic() < poll_deadline:
                    status_code, listed = _http_json(
                        "GET",
                        "/api/research-worker-gateway/jobs?status=running",
                        headers=auth_tenant_a,
                        timeout=3.0,
                    )
                    assert status_code == 200
                    assert isinstance(listed, list)
                    for item in listed:
                        if item["job_id"] not in seen_ids:
                            return item
                    time.sleep(0.05)
                raise AssertionError("Timed out waiting for running isolated job (event loop may be blocked)")

            def _extract_workspace_dir(stdout_text: Optional[str]) -> Optional[Path]:
                for line in str(stdout_text or "").splitlines():
                    if line.startswith("WORKSPACE_DIR="):
                        return Path(line.split("=", 1)[1].strip())
                return None

            # --- Case 1: Mid-flight cancel of live HTTP POST /mcp ---
            mcp_result: Dict[str, Any] = {}

            def _call_mcp() -> None:
                code, payload = _http_json(
                    "POST",
                    "/mcp",
                    headers=_host_headers(
                        tenant_id="tenant-alpha",
                        persona_id="persona-alpha",
                        run_ref="run-cancel-mcp",
                        auth_token=auth_token,
                    ),
                    body={
                        "jsonrpc": "2.0",
                        "id": "cancel-mcp-1",
                        "method": "tools/call",
                        "params": {
                            "name": TOOL_QUANT_DIAGNOSTICS,
                            "arguments": _governed_cointegrated_args(idempotency_key="idem-live-cancel-mcp"),
                        },
                    },
                    timeout=15.0,
                )
                mcp_result["status_code"] = code
                mcp_result["payload"] = payload

            mcp_thread = threading.Thread(target=_call_mcp, daemon=True)
            mcp_thread.start()

            running_mcp = _wait_running_job(set())
            job_id_mcp = running_mcp["job_id"]
            # Give worker a moment to write its workspace marker line before canceling.
            time.sleep(0.15)

            # Negative auth & cross-tenant cancel checks while job is actively running.
            code_no_auth, _ = _http_json(
                "POST",
                f"/api/research-worker-gateway/jobs/{job_id_mcp}/cancel",
                headers={"X-Pantheon-Tenant-Id": "tenant-alpha"},
                body={"reason": "unauth_cancel"},
                timeout=3.0,
            )
            assert code_no_auth == 401
            code_bad_auth, _ = _http_json(
                "POST",
                f"/api/research-worker-gateway/jobs/{job_id_mcp}/cancel",
                headers={"Authorization": "Bearer wrong", "X-Pantheon-Tenant-Id": "tenant-alpha"},
                body={"reason": "bad_auth_cancel"},
                timeout=3.0,
            )
            assert code_bad_auth == 403
            code_cross_tenant, _ = _http_json(
                "POST",
                f"/api/research-worker-gateway/jobs/{job_id_mcp}/cancel",
                headers=auth_tenant_b,
                body={"reason": "cross_tenant_cancel"},
                timeout=3.0,
            )
            assert code_cross_tenant == 403

            # Authorized mid-flight cancel must be answered while the 30 s worker is still running:
            # the request's own 3 s socket timeout (not asserted) fails the test if the cancel
            # waits for the worker instead of killing it.
            code_cancel, cancel_body = _http_json(
                "POST",
                f"/api/research-worker-gateway/jobs/{job_id_mcp}/cancel",
                headers=auth_tenant_a,
                body={"reason": "operator_midflight_mcp_cancel", "actor_id": "operator-live-1"},
                timeout=3.0,
            )
            assert code_cancel == 200, cancel_body
            assert isinstance(cancel_body, dict)
            assert cancel_body["status"] == "canceled"
            assert cancel_body["cancel_reason"] == "operator_midflight_mcp_cancel"

            mcp_thread.join(timeout=6.0)
            assert not mcp_thread.is_alive(), "/mcp call did not terminate promptly after cancel"
            assert mcp_result["status_code"] == 200
            rpc_res = mcp_result["payload"]["result"]
            assert rpc_res["isError"] is True
            assert rpc_res["structuredContent"]["status_code"] == 409
            assert rpc_res["structuredContent"]["reason"] == "worker_canceled"
            assert rpc_res["structuredContent"]["workspace_cleaned"] is True
            assert rpc_res["structuredContent"]["cancel_reason"] == "operator_midflight_mcp_cancel"

            # Owner GET readback & /status must preserve cancel_reason, events, and workspace_cleaned=true.
            code_rb, rb_job = _http_json(
                "GET",
                f"/api/research-worker-gateway/jobs/{job_id_mcp}",
                headers=auth_tenant_a,
                timeout=3.0,
            )
            assert code_rb == 200 and isinstance(rb_job, dict)
            assert rb_job["status"] == "canceled"
            assert rb_job["cancel_reason"] == "operator_midflight_mcp_cancel"
            assert rb_job["workspace_cleaned"] is True
            ws_mcp = _extract_workspace_dir(rb_job.get("stdout"))
            if ws_mcp is not None:
                assert not ws_mcp.exists(), f"ephemeral workspace was not cleaned: {ws_mcp}"
            ev_types = [e["event_type"] for e in rb_job["events"]]
            assert ev_types == ["isolated_job_dispatched", "job_canceled", "isolated_worker_canceled"], rb_job["events"]
            assert rb_job["events"][1]["actor"] == "operator-live-1"
            assert rb_job["events"][1]["summary"] == "operator_midflight_mcp_cancel"
            assert [e["sequence_number"] for e in rb_job["events"]] == [1, 2, 3]
            assert len({e["event_id"] for e in rb_job["events"]}) == 3

            code_st, st_job = _http_json(
                "GET",
                f"/api/research-worker-gateway/jobs/{job_id_mcp}/status",
                headers=auth_tenant_a,
                timeout=3.0,
            )
            assert code_st == 200 and isinstance(st_job, dict)
            assert st_job["status"] == "canceled"
            assert st_job["cancel_reason"] == "operator_midflight_mcp_cancel"
            assert st_job["workspace_cleaned"] is True

            # --- Case 2: Mid-flight cancel of live HTTP POST /api/research-worker-gateway/isolated-jobs ---
            iso_result: Dict[str, Any] = {}

            def _call_isolated_jobs() -> None:
                code, payload = _http_json(
                    "POST",
                    "/api/research-worker-gateway/isolated-jobs",
                    headers=_host_headers(
                        tenant_id="tenant-alpha",
                        persona_id="persona-alpha",
                        run_ref="run-cancel-iso",
                        auth_token=auth_token,
                    ),
                    body=_governed_cointegrated_args(idempotency_key="idem-live-cancel-iso"),
                    timeout=15.0,
                )
                iso_result["status_code"] = code
                iso_result["payload"] = payload

            iso_thread = threading.Thread(target=_call_isolated_jobs, daemon=True)
            iso_thread.start()

            running_iso = _wait_running_job({job_id_mcp})
            job_id_iso = running_iso["job_id"]
            time.sleep(0.15)

            code_cancel_iso, cancel_iso_body = _http_json(
                "POST",
                f"/api/research-worker-gateway/jobs/{job_id_iso}/cancel",
                headers=auth_tenant_a,
                body={"reason": "operator_midflight_iso_cancel", "actor_id": "operator-live-2"},
                timeout=3.0,
            )
            assert code_cancel_iso == 200 and isinstance(cancel_iso_body, dict)
            assert cancel_iso_body["cancel_reason"] == "operator_midflight_iso_cancel"

            iso_thread.join(timeout=6.0)
            assert not iso_thread.is_alive(), "/isolated-jobs call did not terminate promptly after cancel"
            assert iso_result["status_code"] == 409
            assert iso_result["payload"]["detail"]["reason"] == "worker_canceled"
            assert iso_result["payload"]["detail"]["workspace_cleaned"] is True
            assert iso_result["payload"]["detail"]["cancel_reason"] == "operator_midflight_iso_cancel"

            code_rb2, rb_iso = _http_json(
                "GET",
                f"/api/research-worker-gateway/jobs/{job_id_iso}",
                headers=auth_tenant_a,
                timeout=3.0,
            )
            assert code_rb2 == 200 and isinstance(rb_iso, dict)
            assert rb_iso["status"] == "canceled"
            assert rb_iso["cancel_reason"] == "operator_midflight_iso_cancel"
            assert rb_iso["workspace_cleaned"] is True
            ws_iso = _extract_workspace_dir(rb_iso.get("stdout"))
            if ws_iso is not None:
                assert not ws_iso.exists(), f"ephemeral workspace was not cleaned: {ws_iso}"
            assert [e["event_type"] for e in rb_iso["events"]] == [
                "isolated_job_dispatched",
                "job_canceled",
                "isolated_worker_canceled",
            ]
        finally:
            server.should_exit = True
            server_thread.join(timeout=5.0)


def test_worker_store_caps_jobs_and_outputs_and_keeps_active_jobs(tmp_path) -> None:
    from store import ResearchWorkerGatewayStore  # noqa: E402

    gateway_store = ResearchWorkerGatewayStore(tmp_path)
    gateway_store.max_jobs = 3
    gateway_store.max_outputs = 3
    gateway_store.put_job({"job_id": "j0", "status": "running", "created_at": "2026-01-01T00:00:00Z"})
    for i in range(1, 6):
        gateway_store.put_job({"job_id": f"j{i}", "status": "completed", "created_at": f"2026-01-0{i + 1}T00:00:00Z"})
        gateway_store.put_output({"output_id": f"o{i}", "job_id": f"j{i}", "created_at": f"2026-01-0{i + 1}T00:00:00Z"})
    job_ids = {job["job_id"] for job in gateway_store.list_jobs()}
    assert len(job_ids) == 3
    assert "j0" in job_ids  # active job never pruned
    assert "j5" in job_ids and "j1" not in job_ids
    output_ids = {o["output_id"] for o in gateway_store.list_outputs()}
    assert output_ids <= {"o4", "o5"} and "o5" in output_ids


def test_worker_store_update_job_prunes_when_running_jobs_turn_terminal(tmp_path) -> None:
    from store import ResearchWorkerGatewayStore  # noqa: E402

    gateway_store = ResearchWorkerGatewayStore(tmp_path)
    gateway_store.max_jobs = 2
    gateway_store.max_outputs = 10
    for i in range(4):  # running jobs are never pruned on put
        gateway_store.put_job({"job_id": f"j{i}", "status": "running", "created_at": f"2026-01-0{i + 1}T00:00:00Z"})
        gateway_store.put_output({"output_id": f"o{i}", "job_id": f"j{i}", "created_at": f"2026-01-0{i + 1}T00:00:00Z"})
    assert len(gateway_store.list_jobs()) == 4
    for i in range(4):
        gateway_store.update_job(f"j{i}", lambda job: {**job, "status": "completed"})
    job_ids = {job["job_id"] for job in gateway_store.list_jobs()}
    assert len(job_ids) == 2 and job_ids == {"j2", "j3"}
    assert {o["output_id"] for o in gateway_store.list_outputs()} == {"o2", "o3"}


def _build_real_governed_store_and_args(
    store_root: Path,
    *,
    days: int = 120,
    end: str = "2026-11-24",
    seed: int = 42,
) -> tuple[str, str, Dict[str, Any]]:
    import random
    from datetime import date, datetime, timedelta, timezone

    from services.source_ingestion import daily_bars_store as dbs
    from services.source_ingestion.corporate_action_reader import persist_verified_actions
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    assert _gmd_mod is not None and _REAL_SNAPSHOT_MANIFEST_DIGEST is not None

    trade_days: list[str] = []
    cursor = date.fromisoformat(end)
    while len(trade_days) < days:
        if cursor.weekday() < 5:
            trade_days.append(cursor.isoformat())
        cursor -= timedelta(days=1)
    trade_days.sort()

    rng = random.Random(7)
    x = 100.0
    closes_2330: list[float] = []
    closes_2317: list[float] = []
    for idx in range(days):
        x = max(20.0, x + rng.gauss(0.15, 0.8))
        noise = math.sin(idx * 0.3) * 0.25 + rng.gauss(0.0, 0.15)
        y = 1.8 * x + 12.0 + noise
        closes_2330.append(round(x, 6))
        closes_2317.append(round(y, 6))

    store = DailyBarsStore(store_root)
    for idx, day in enumerate(trade_days):
        avail = datetime.fromisoformat(day + "T11:00:00+00:00")
        rows = []
        for sym, close_val in (("2330.TW", closes_2330[idx]), ("2317.TW", closes_2317[idx])):
            ohlcv = {
                "open": close_val,
                "high": round(close_val + 1.0, 6),
                "low": round(close_val - 1.0, 6),
                "close": close_val,
                "volume": 1000.0,
                "adjusted": False,
                "traded_value": 9_000_000.0,
                "available_time": avail,
                "trading_status": "traded",
            }
            content_hash = dbs._sha({k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in ohlcv.items()})
            rows.append(
                {
                    "market": "TW",
                    "symbol": sym,
                    "trade_date": day,
                    **ohlcv,
                    "source_id": "s",
                    "ingest_run_id": f"r-{day}",
                    "lineage_ref": "r",
                    "content_hash": content_hash,
                }
            )
        store.write_day(day, rows, ingest_run_id=f"r-{day}")
    persist_verified_actions(store_root, [])

    now_dt = datetime(2026, 11, 25, 6, 0, tzinfo=timezone.utc)
    boundary = _gmd_mod.build_market_boundary(store_root, now=now_dt)
    digest = _REAL_SNAPSHOT_MANIFEST_DIGEST(boundary.snapshot_id, root=store_root)
    assert digest is not None

    returns_2330 = [0.0] + [closes_2330[i] / closes_2330[i - 1] - 1.0 for i in range(1, len(closes_2330))]
    args: Dict[str, Any] = {
        "worker": "statsmodels",
        "analysis_paths": ["cointegration", "var_vecm", "markov_switching"],
        "source_dataset_ref": f"daily_bars:{boundary.snapshot_id}",
        "dataset_manifest_digest": digest,
        "snapshot_id": boundary.snapshot_id,
        "as_of": "2026-11-25T12:00:00Z",
        "price_series": {"2330.TW": closes_2330, "2317.TW": closes_2317},
        "factor_series": {"2330_RET": returns_2330},
        "seed": seed,
        "purpose": "Unstubbed governed verifier check against real DailyBarsStore snapshot.",
    }
    return boundary.snapshot_id, digest, args


def test_unstubbed_governed_verifier_fails_closed_without_market_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("pyarrow")
    assert _gmd_mod is not None
    assert _REAL_SNAPSHOT_MANIFEST_DIGEST is not None and _REAL_SNAPSHOT_MANIFEST_DIGEST.__name__ == "snapshot_manifest_digest"
    assert (
        _REAL_VERIFY_SERIES_BOUND_TO_OWNER_BARS is not None
        and _REAL_VERIFY_SERIES_BOUND_TO_OWNER_BARS.__name__ == "verify_series_bound_to_owner_bars"
    )
    monkeypatch.setattr(_gmd_mod, "snapshot_manifest_digest", _REAL_SNAPSHOT_MANIFEST_DIGEST)
    monkeypatch.setattr(_gmd_mod, "verify_series_bound_to_owner_bars", _REAL_VERIFY_SERIES_BOUND_TO_OWNER_BARS)

    _snapshot_id, _digest, args = _build_real_governed_store_and_args(tmp_path / "seed_store")
    missing_store = tmp_path / "missing_store"
    module, env = _load_gateway_module(
        data_dir=str(tmp_path / "rwg-missing-store"),
        statsmodels_mcp_enabled="true",
        statsmodels_backend="real",
        extra_env={"GOVERNED_MARKET_STORE_ROOT": str(missing_store)},
    )
    assert module._governed_verifier is module._default_governed_verifier

    import contextlib

    from sandbox import IsolationProbeResult

    fake_probe = IsolationProbeResult(
        available=True,
        network_isolation="linux_unshare_unprivileged_user_netns",
        rlimit_isolation=True,
        unshare_path="/usr/bin/unshare",
        reason="ok",
    )
    probe_ctx = (
        mock.patch.object(module, "probe_sandbox_isolation", return_value=fake_probe)
        if not probe_sandbox_isolation().available
        else contextlib.nullcontext()
    )
    with mock.patch.dict("os.environ", env), probe_ctx:
        client = TestClient(module.app)
        listed = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).json()[
            "result"
        ]["tools"]
        assert [t["name"] for t in listed] == [TOOL_QUANT_DIAGNOSTICS]

        resp = client.post(
            "/mcp",
            headers=_host_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": TOOL_QUANT_DIAGNOSTICS, "arguments": args},
            },
        ).json()["result"]
        assert resp["isError"] is True
        assert resp["structuredContent"]["status_code"] == 503
        assert resp["structuredContent"]["reason"] == "governed_dataset_unverifiable"
        assert module.store.list_jobs() == []


def test_unstubbed_governed_verifier_real_store_positive_and_negative_suite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("pyarrow")
    pytest.importorskip("statsmodels.tsa.stattools")
    probe = probe_sandbox_isolation()
    if not probe.available:
        pytest.skip(f"kernel unshare -rn isolation unavailable in this runner: {probe.reason}")

    assert _gmd_mod is not None
    assert _REAL_SNAPSHOT_MANIFEST_DIGEST is not None and _REAL_SNAPSHOT_MANIFEST_DIGEST.__name__ == "snapshot_manifest_digest"
    assert (
        _REAL_VERIFY_SERIES_BOUND_TO_OWNER_BARS is not None
        and _REAL_VERIFY_SERIES_BOUND_TO_OWNER_BARS.__name__ == "verify_series_bound_to_owner_bars"
    )
    monkeypatch.setattr(_gmd_mod, "snapshot_manifest_digest", _REAL_SNAPSHOT_MANIFEST_DIGEST)
    monkeypatch.setattr(_gmd_mod, "verify_series_bound_to_owner_bars", _REAL_VERIFY_SERIES_BOUND_TO_OWNER_BARS)

    store_root = tmp_path / "market_data_store"
    _snapshot_id, digest, args = _build_real_governed_store_and_args(store_root)
    module, env = _load_gateway_module(
        data_dir=str(tmp_path / "rwg-real-store"),
        statsmodels_mcp_enabled="true",
        statsmodels_backend="real",
        extra_env={"GOVERNED_MARKET_STORE_ROOT": str(store_root)},
    )
    assert module._governed_verifier is module._default_governed_verifier

    with mock.patch.dict("os.environ", env):
        client = TestClient(module.app)

        # Positive: real unstubbed manifest digest + owner-bar series binding + isolated statsmodels 0.15.0.
        pos = client.post(
            "/mcp",
            headers=_host_headers(tenant_id="tenant-alpha", persona_id="persona-alpha", run_ref="run-real-1"),
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": TOOL_QUANT_DIAGNOSTICS, "arguments": args},
            },
        ).json()["result"]
        assert pos["isError"] is False, pos
        rec = pos["structuredContent"]
        assert rec["status"] == "completed"
        assert rec["real_backend"] is True
        assert rec["stub"] is False
        assert rec["workspace_cleaned"] is True
        assert rec["versions"].get("statsmodels")
        assert {"cointegration", "var_vecm", "markov_switching"}.issubset(rec["results_summary"].keys())

        assert client.get(rec["readback_path"], headers={"X-Pantheon-Tenant-Id": "tenant-alpha"}).status_code == 200
        assert client.get(rec["readback_path"], headers={"X-Pantheon-Tenant-Id": "tenant-beta"}).status_code == 403
        assert client.get(rec["readback_path"]).status_code == 403
        assert len(module.store.list_jobs()) == 1

        # Negative 1: wrong manifest digest.
        bad_digest_args = {**args, "dataset_manifest_digest": "sha256:" + ("0" if digest[-1] != "0" else "1") * 64}
        neg_digest = client.post(
            "/mcp",
            headers=_host_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": TOOL_QUANT_DIAGNOSTICS, "arguments": bad_digest_args},
            },
        ).json()["result"]
        assert neg_digest["isError"] is True
        assert neg_digest["structuredContent"]["status_code"] == 403
        assert neg_digest["structuredContent"]["reason"] == "governed_dataset_mismatch"

        # Negative 2: tampered price_series value with valid snapshot_id and digest.
        tampered_2330 = list(args["price_series"]["2330.TW"])
        tampered_2330[-1] = round(tampered_2330[-1] + 5.0, 6)
        bad_price_args = {**args, "price_series": {**args["price_series"], "2330.TW": tampered_2330}}
        neg_price = client.post(
            "/mcp",
            headers=_host_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": TOOL_QUANT_DIAGNOSTICS, "arguments": bad_price_args},
            },
        ).json()["result"]
        assert neg_price["isError"] is True
        assert neg_price["structuredContent"]["status_code"] == 403
        assert neg_price["structuredContent"]["reason"] == "governed_series_mismatch"

        # Negative 3: unbound factor_series.
        bad_factor_args = {**args, "factor_series": {"2330_RET": [0.05] * len(args["factor_series"]["2330_RET"])}}
        neg_factor = client.post(
            "/mcp",
            headers=_host_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": TOOL_QUANT_DIAGNOSTICS, "arguments": bad_factor_args},
            },
        ).json()["result"]
        assert neg_factor["isError"] is True
        assert neg_factor["structuredContent"]["status_code"] == 403
        assert neg_factor["structuredContent"]["reason"] == "governed_series_unbound"

        # Negative 4: missing governance decision header.
        neg_headers = _host_headers()
        neg_headers.pop("X-Pantheon-Governance-Decision-Id")
        neg_dec = client.post(
            "/mcp",
            headers=neg_headers,
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": TOOL_QUANT_DIAGNOSTICS, "arguments": args},
            },
        ).json()["result"]
        assert neg_dec["isError"] is True
        assert neg_dec["structuredContent"]["status_code"] == 403
        assert neg_dec["structuredContent"]["reason"] == "host_context_required"

        # Negative 5: deferred qlib.
        neg_qlib = client.post(
            "/mcp",
            headers=_host_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "qlib", "arguments": {}},
            },
        ).json()["result"]
        assert neg_qlib["isError"] is True
        assert neg_qlib["structuredContent"]["status_code"] == 403
        assert neg_qlib["structuredContent"]["reason"] == "activation_deferred"

        assert len(module.store.list_jobs()) == 1
