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
import socket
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


def _load_gateway_module(
    *,
    data_dir: Optional[str] = None,
    statsmodels_mcp_enabled: str = "false",
    statsmodels_backend: str = "",
    auth_token: str = "",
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


def test_mcp_facade_rejects_forged_params_missing_host_context_and_auth() -> None:
    module, env = _load_gateway_module(
        statsmodels_mcp_enabled="true",
        statsmodels_backend="real",
        auth_token="rwg-secret-token",
    )
    with mock.patch.dict("os.environ", env):
        client = TestClient(module.app)

        # Missing bearer token -> 401; wrong token -> 403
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
) -> None:
    probe = probe_sandbox_isolation()
    if not probe.available:
        pytest.skip(f"kernel unshare -rn isolation unavailable in this runner: {probe.reason}")

    # Script 1: verifies outbound network is blocked, input file is read-only, and host secrets are absent.
    probe_script = tmp_path / "probe_sandbox.py"
    probe_script.write_text(
        """
import json, os, socket, sys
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

# 2) Input file must be read-only.
inp = Path(os.environ["TEST_INPUT_PATH"])
try:
    inp.write_text("tamper", encoding="utf-8")
    out["input_write"] = "WRITABLE_UNEXPECTEDLY"
except PermissionError:
    out["input_write"] = "readonly_ok"

# 3) Host secrets must not leak into worker env.
out["leaked_secrets"] = [
    k for k in ("DATABASE_URL", "PANTHEON_MEMORY_AUTH_TOKEN", "AWS_SECRET_ACCESS_KEY")
    if k in os.environ
]
out["workspace_dir"] = str(inp.parent.parent)
print(json.dumps(out))
""",
        encoding="utf-8",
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
            limits=SandboxLimits(cpu_seconds=10, wall_timeout_seconds=10.0),
        )
    assert res.outcome == "completed", res.stderr
    assert res.workspace_cleaned is True
    body = json.loads(res.stdout)
    assert body["public"].startswith("blocked:"), body
    assert body["metadata"].startswith("blocked:"), body
    assert body["input_write"] == "readonly_ok"
    assert body["leaked_secrets"] == []
    assert not Path(body["workspace_dir"]).exists()

    # Script 2: wall-clock timeout kills process group and cleans workspace.
    sleep_script = tmp_path / "sleep_worker.py"
    sleep_script.write_text("import time; time.sleep(30)\n", encoding="utf-8")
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
    flood_script = tmp_path / "flood_worker.py"
    flood_script.write_text("import sys; sys.stdout.write('X' * 65536); sys.stdout.flush()\n", encoding="utf-8")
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
